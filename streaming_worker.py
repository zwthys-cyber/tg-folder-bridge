"""Single-file, resource-bounded background preparation of Telegram playable copies.

Uses a separate bot MTProto connection; never consumes getUpdates or the relay
session. Temporary messages go only to the configured relay owner and are deleted
after a durable playback receipt. No source file_id is overwritten.
"""
import argparse
import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

from dotenv import dotenv_values
from telegram import Bot, InputMediaVideo
from telegram.error import BadRequest, RetryAfter
from telethon import TelegramClient, types, utils
from telethon.sessions import MemorySession
from core import Store
from content_identity import raw_digest
from playback_policy import next_video, paused, resources, reuse
from playback_recovery import install, begin, acknowledge, reconcile, error_code
from fast_download import download_file
from fast_upload import upload_file
from transport_recovery import rate_wait
from video_streaming import (MAX_UPLOAD, ensure_schema, faststart, ffmpeg_command,
                             probe_info, recover, seed, status)


async def command(args, timeout=21600):
    if args[0]=='ffmpeg':
        from imageio_ffmpeg import get_ffmpeg_exe
        args=[get_ffmpeg_exe(),*args[1:]]
    process = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                   stderr=asyncio.subprocess.DEVNULL)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout)
        if process.returncode:
            raise ValueError('MediaToolFailed')
        return output
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def probe(path):
    return probe_info(await command(['ffprobe', '-v', 'error', '-protocol_whitelist','file','-show_streams',
                                    '-show_format', '-of', 'json', str(path)], 60))


def memory_available():
    for line in Path('/proc/meminfo').read_text().splitlines():
        if line.startswith('MemAvailable:'):
            return int(line.split()[1])*1024
    return 0


class Worker:
    def __init__(self, project):
        self.config = dotenv_values(project / '.env')
        self.root = Path(self.config.get('DATA_DIR', 'data'))
        if not self.root.is_absolute():
            self.root = project / self.root
        # Store.__init__ performs bridge recovery; this independent worker must not.
        self.store = Store.__new__(Store)
        self.db = sqlite3.connect(self.root/'index.sqlite3', timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA busy_timeout=30000')
        self.store.db = self.db
        ensure_schema(self.db)
        install(self.db)
        self.db.commit()
        self.owner = int(self.config['RELAY_USER_ID'])
        owners = {int(x) for x in self.config['OWNER_IDS'].split(',') if x.strip()}
        if self.owner not in owners:
            raise ValueError('Staging chat must be an authorized relay owner')
        self.spool = self.root/'streaming-spool'
        self.spool.mkdir(mode=0o700, exist_ok=True)

    def update(self, original, **fields):
        fields['updated'] = time.time()
        with self.db:
            self.db.execute('UPDATE playback_cache SET '+','.join(k+'=?' for k in fields)+' WHERE original_id=?',
                            (*fields.values(), original))

    def seed(self):
        pilot = os.getenv('PLAYBACK_PILOT_JOB')
        recent = dict(self.db.execute('SELECT job,max(at) FROM folder_visits GROUP BY job'))
        popular = dict(self.db.execute('SELECT job,count(*) FROM view_sessions GROUP BY job'))
        pending = dict(self.db.execute("SELECT original_id,priority FROM playback_cache WHERE state='queued'"))
        known = {r[0] for r in self.db.execute("SELECT original_id FROM playback_cache")}
        for n, job in enumerate(self.store._catalog_rows()):
            key = job['id']
            if pilot and key != pilot:
                continue
            rank = recent.get(key,0)+popular.get(key,0)*3600
            if n < 20:
                rank = 10**11+self.db.execute('SELECT rowid FROM jobs WHERE id=?',(key,)).fetchone()[0]
            items = [x for x in self.store.files(key) if x['file_id'] not in known
                     or pending.get(x['file_id'],float('inf')) < rank]
            if items:
                seed(self.db, items, rank)
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='streaming_videos'").fetchone():
            with self.db:
                self.db.execute("""UPDATE playback_cache SET state='review',error='LegacyUnknown'
                    WHERE state='queued' AND original_id IN (SELECT original_id FROM streaming_videos
                    WHERE state IN ('review','uploading','staging'))""")

    def refresh_new(self):
        for key,touched in self.db.execute('SELECT job,touched FROM playback_new WHERE touched>0').fetchall():
            if self.db.execute("SELECT 1 FROM jobs WHERE id=? AND state='complete' AND catalog_hidden=0",(key,)).fetchone():
                seed(self.db,self.store.files(key),10**11+touched)
            with self.db:
                self.db.execute('UPDATE playback_new SET touched=? WHERE job=? AND touched=?',(-touched,key,touched))

    async def native(self,bot,client,row,message,source):
        doc=message.document
        if row['original_kind']!='video' or doc.mime_type!='video/mp4' or not any(
                isinstance(a,types.DocumentAttributeVideo) and a.supports_streaming for a in doc.attributes):
            return False
        self.phase='header'
        try:
            with source.open('wb') as out:
                async for part in client.iter_download(doc,request_size=512*1024,limit=4):
                    out.write(part)
            if not faststart(source):return False
            info=await probe(source)
            if not info['copy']:return False
        except (ValueError,KeyError,RuntimeError,TimeoutError):
            return False
        finally:
            source.unlink(missing_ok=True)
        original=row['original_id']
        self.update(original,state='verifying')
        try:
            ref=await self.verify(bot,client,original,doc)
        except (BadRequest,ValueError):
            self.update(original,state='working')
            return False
        self.update(original,state='ready',playable_id=ref,width=info['width'],height=info['height'],duration=info['duration'])
        self.mode(original,'native')
        return True

    def mode(self,original,name):
        with self.db:
            self.db.execute('UPDATE playback_identity SET mode=? WHERE original_id=?',(name,original))
        print('streaming selected mode='+name,flush=True)

    async def verify(self, bot, client, packed, document):
        ids = []
        try:
            self.phase = 'single'
            one = await bot.send_video(self.owner, packed, supports_streaming=True, disable_notification=True, read_timeout=60, connect_timeout=20)
            ids.append(one.message_id)
            if not one.video or one.video.mime_type != 'video/mp4':
                raise ValueError('SingleVideoRejected')
            ref = one.video.file_id
            self.phase = 'album'
            album = await bot.send_media_group(self.owner,
                [InputMediaVideo(ref, supports_streaming=True) for _ in range(2)], disable_notification=True, read_timeout=60, connect_timeout=20)
            ids.extend(m.message_id for m in album)
            if len(album)!=2 or any(not m.video or m.video.file_unique_id!=one.video.file_unique_id for m in album):
                raise ValueError('AlbumRejected')
            self.phase = 'verify'
            messages = await client.get_messages(self.owner, ids=ids)
            if len(messages)!=3 or any(not m or not m.document or m.document.id!=document.id or
                    not any(isinstance(a,types.DocumentAttributeVideo) and a.supports_streaming
                            for a in m.document.attributes) for m in messages):
                raise ValueError('StreamFlagMissing')
            return ref
        finally:
            if ids:
                with contextlib.suppress(Exception):
                    await bot.delete_messages(self.owner,ids)

    async def cleanup(self, bot, row):
        for field in ('stage_message', 'upload_message'):
            if row[field]:
                try:
                    await bot.delete_message(self.owner, row[field])
                except Exception:
                    continue
                self.update(row['original_id'], **{field: None})

    async def finish(self, bot, client, original, sent, output):
        self.phase = 'receipt'
        if not sent or not sent.document:
            raise ValueError('MissingUploadReceipt')
        attribute = next((a for a in sent.document.attributes if isinstance(a, types.DocumentAttributeVideo)),None) if sent.document else None
        if not attribute or not attribute.supports_streaming:
            raise ValueError('PlayableUploadReceiptInvalid')
        file_id = utils.pack_bot_file_id(sent.document)
        if not file_id:
            raise ValueError('PlayableReferenceMissing')
        self.update(original,state='verifying')
        file_id = await self.verify(bot,client,file_id,sent.document)
        self.update(original,state='ready',playable_id=file_id,width=output['width'],
                    height=output['height'],duration=output['duration'],upload_message=sent.id)

    async def process(self, bot, client, row):
        self.phase = 'source'

        original = row['original_id']
        self.update(original, state='working', attempts=row['attempts']+1, error='')
        if row['upload_message']:
            if not self.db.execute("SELECT 1 FROM playback_identity WHERE original_id=? AND mode IN ('remux','audio')",(original,)).fetchone():
                self.update(original,state='original',error='UnverifiedQuality')
                return
            self.phase = 'resume_upload'
            sent = await client.get_messages(self.owner,ids=row['upload_message'])
            await self.finish(bot,client,original,sent,row)
            return
        digest = hashlib.sha256(original.encode()).hexdigest()[:20]
        # Exactly one input and one output; this context cleans both on success,
        # failure and cancellation. Stale directories from a killed process are
        # removed at startup while holding the exclusive worker lock.
        with tempfile.TemporaryDirectory(prefix='video-'+digest+'-', dir=self.spool) as directory:
            source = Path(directory)/'source.bin'; target = Path(directory)/'playable.mp4'
            if row['stage_message']:
                message = await client.get_messages(self.owner, ids=row['stage_message'])
            else:
                marker = begin(self.db,original,'source',row['size'])
                if row['original_kind'] not in {'video','document','animation'}:
                    raise ValueError('UnsupportedVideoSourceType')
                reply = await getattr(bot,'send_'+row['original_kind'])(self.owner, original,
                    caption=marker, disable_notification=True, read_timeout=120, connect_timeout=20)
                row['stage_message'] = reply.message_id
                acknowledge(self.db,original,'source',reply.message_id)
                try:
                    await reconcile(self.db,client,self.owner,reply.message_id)
                except Exception as exc:
                    print('streaming reconciliation '+error_code(exc),flush=True)
                self.phase = 'read_source'
                message = await client.get_messages(self.owner, ids=reply.message_id)
            if not message or not message.document or message.file.size != row['size']:
                raise ValueError('StagedSourceMismatch')
            doc=str(message.document.id)
            if reuse(self.db,row,doc):
                print('streaming completed mode=duplicate',flush=True)
                return
            if await self.native(bot,client,row,message,source):
                return
            self.phase = 'download'
            print('streaming phase=download bytes='+str(row['size']), flush=True)
            with source.open('wb') as output:
                await download_file(client, message, output, workers=2)
            if source.stat().st_size != row['size']:
                raise ValueError('IncompleteSourceDownload')
            if reuse(self.db,row,doc,await asyncio.to_thread(raw_digest,source)):
                print('streaming completed mode=duplicate',flush=True)
                return
            self.phase = 'probe'
            info = await probe(source)
            if not info['video_copy'] or row['size']>MAX_UPLOAD:
                self.update(original,state='original',error='OriginalOnly')
                return
            mode='remux' if info['audio_copy'] else 'audio'
            self.phase=mode
            print('streaming phase='+mode+' video=copy',flush=True)
            try:
                await command(ffmpeg_command(source,target,info,row['size']))
                self.phase = 'validate'
                output = await probe(target)
                if (not output['copy'] or not faststart(target) or target.stat().st_size > MAX_UPLOAD
                        or (info['width'],info['height']) != (output['width'],output['height'])
                        or abs(output['duration']-info['duration']) > max(2, info['duration']*.01)):
                    raise ValueError('PlayableCopyValidationFailed')
            except ValueError:
                self.update(original,state='original',error='CopyUnavailable')
                return
            # Source can be removed now: the original is still retained in Telegram.
            self.phase = 'seek'
            frame = await command(['ffmpeg','-nostdin','-v','error','-threads','1','-ss',
                str(output['duration']*.5),'-i',str(target),'-frames:v','1','-f','framemd5','-'],120)
            if not any(line.startswith(b'0,') for line in frame.splitlines()):
                raise ValueError('SeekFailed')
            source.unlink()
            print('streaming phase=upload bytes='+str(target.stat().st_size),flush=True)
            self.phase = 'upload_bytes'
            uploaded = await upload_file(client, target, lambda *_: None, workers=2)
            self.phase = 'send_upload'
            self.mode(original,mode)
            marker = begin(self.db,original,'playable',target.stat().st_size,output)
            sent = await client.send_file(self.owner, uploaded, caption=marker,
                silent=True, force_document=False, supports_streaming=True,
                attributes=[types.DocumentAttributeFilename('playable.mp4'),
                    types.DocumentAttributeVideo(duration=output['duration'],w=output['width'],
                                                 h=output['height'],supports_streaming=True)])
            row['upload_message'] = sent.id
            acknowledge(self.db, original, 'playable', sent.id)
            await self.finish(bot,client,original,sent,output)
            target.unlink()
            row['upload_message'] = sent.id

        print('streaming ready '+json.dumps(status(self.db)),flush=True)

    async def monitor(self,task):
        while not task.done():
            done,_=await asyncio.wait([task],timeout=15)
            if not done:
                with self.db:
                    self.db.executemany('INSERT OR REPLACE INTO playback_control VALUES(?,?)',
                        [('heartbeat',time.time()),('free_mb',memory_available()//1024**2),('threads',self.threads)])

    async def run(self, limit=0):
        from bot_api_config import endpoint
        os.environ.update({k:v for k,v in self.config.items() if v is not None and k=='BOT_API_BASE'})
        base = endpoint()
        lock = (self.root/'streaming.lock').open('w')
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        try:
            if os.getenv('PLAYBACK_PILOT_JOB') and self.db.execute(
                    "SELECT 1 FROM playback_cache WHERE state='queued'").fetchone():
                raise RuntimeError('PilotRequiresEmptyQueue')
            recover(self.db)
            with self.db:
                self.db.execute("UPDATE playback_cache SET state='review',error='SourceSendReceiptUnknown' WHERE state='staging'")
            for directory in self.spool.glob('video-*'):
                if directory.is_dir() and not directory.is_symlink():
                    shutil.rmtree(directory)
            self.seed()
            print('streaming queue '+json.dumps(status(self.db)),flush=True)
            client = TelegramClient(MemorySession(),int(self.config['API_ID']),self.config['API_HASH'],
                                    receive_updates=False,flood_sleep_threshold=0)
            try:
                await client.start(bot_token=self.config['BOT_TOKEN'])
                async with Bot(self.config['BOT_TOKEN'],base_url=base+'/bot',base_file_url=base+'/file/bot',
                               local_mode=(base.startswith('http://127.'))) as bot:
                    if (await client.get_me()).id != (await bot.get_me()).id:
                        raise ValueError('BotIdentityMismatch')
                    for stale in self.db.execute("SELECT * FROM playback_cache WHERE state IN ('ready','failed','original') AND (stage_message IS NOT NULL OR upload_message IS NOT NULL)").fetchall():
                        await self.cleanup(bot,dict(stale))
                    completed=0;failures=0;last_seed=time.monotonic()
                    while True:
                        available=memory_available()
                        self.threads,delay=resources(available,os.getloadavg()[0])
                        with self.db:
                            self.db.executemany('INSERT OR REPLACE INTO playback_control VALUES(?,?)',
                                [('heartbeat',time.time()),('free_mb',available//1024**2),('threads',self.threads)])
                        if paused(self.db) or not self.threads:
                            await asyncio.sleep(10)
                            continue
                        cooldown=self.db.execute("SELECT value FROM playback_control WHERE key='cooldown'").fetchone()
                        if cooldown and cooldown[0]>time.time():
                            await asyncio.sleep(min(30,cooldown[0]-time.time()));continue
                        if time.monotonic()-last_seed>600:
                            self.seed();last_seed=time.monotonic()
                        self.refresh_new()
                        row=next_video(self.db,time.time())
                        if row is None:
                            if limit:
                                return
                            await asyncio.sleep(30);continue
                        row=dict(row)
                        free=shutil.disk_usage(self.spool).free
                        if self.db.execute("SELECT 1 FROM deliveries WHERE state IN ('queued','running','stopping') LIMIT 1").fetchone():
                            await asyncio.sleep(15)
                            continue
                        if memory_available()<1024**3 or free<max(10*1024**3,row['size']*2+3*1024**3):
                            print('streaming waiting for memory/disk reserve',flush=True)
                            await asyncio.sleep(30);continue
                        try:
                            task=asyncio.create_task(self.process(bot,client,row))
                            try:
                                await self.monitor(task)
                                await task
                            finally:
                                if not task.done():
                                    task.cancel()
                                    await asyncio.gather(task,return_exceptions=True)
                            failures=0
                            completed+=1
                            if limit and completed>=limit:
                                return
                        except Exception as error:
                            current=self.db.execute('SELECT * FROM playback_cache WHERE original_id=?',(row['original_id'],)).fetchone()
                            wait=rate_wait(error,0)
                            if isinstance(error,RetryAfter):
                                delay=error.retry_after
                                wait=delay.total_seconds() if hasattr(delay,'total_seconds') else float(delay)
                            if current['state']=='ready':
                                # Cleanup failures do not invalidate a committed receipt.
                                continue
                            unknown=current['state'] in {'staging','uploading'} and wait is None and not isinstance(error,BadRequest)
                            if current['state']=='verifying' and wait is None and not isinstance(error,BadRequest):
                                unknown=True
                            if not unknown:
                                with self.db:
                                    self.db.execute('DELETE FROM playback_intents WHERE original_id=?',(row['original_id'],))
                            state='review' if unknown else ('failed' if current['attempts']>=3 else 'queued')
                            self.update(row['original_id'],state=state,error=self.phase+':'+error_code(error),
                                        next_at=time.time()+max(300,wait or 0))
                            print('streaming '+state+' phase='+self.phase+' error='+error_code(error)+' attempt='+str(current['attempts']),flush=True)
                            if wait is not None:
                                with self.db:
                                    self.db.execute("INSERT OR REPLACE INTO playback_control VALUES('cooldown',?)",(time.time()+wait+1,))
                            failures+=1
                            if limit:
                                raise RuntimeError(type(error).__name__) from None
                            if failures>=3:
                                await asyncio.sleep(900)
                                failures=0
                        finally:
                            result=self.db.execute('SELECT state FROM playback_cache WHERE original_id=?',(row['original_id'],)).fetchone()
                            if result[0] in ('ready','failed','original'):
                                await self.cleanup(bot,row)
                        await asyncio.sleep(20 if failures else delay)
            finally:
                await client.disconnect()
        finally:
            self.db.close();lock.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project',type=Path,default=Path(__file__).parent)
    parser.add_argument('--limit',type=int,default=0,help='Stop after this many successful copies; 0 runs continuously')
    args=parser.parse_args()
    os.umask(0o077)
    asyncio.run(Worker(args.project).run(args.limit))


if __name__=='__main__':
    main()
