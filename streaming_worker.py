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
from telegram import Bot
from telegram.error import BadRequest, RetryAfter
from telethon import TelegramClient, types, utils
from telethon.sessions import MemorySession
from core import Store
from fast_download import download_file
from fast_upload import upload_file
from transport_recovery import rate_wait
from video_streaming import (MAX_UPLOAD, ensure_schema, faststart, ffmpeg_command,
                             probe_info, recover, seed, status)


async def command(args, timeout=21600):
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
    return probe_info(await command(['ffprobe', '-v', 'error', '-show_streams',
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
            self.db.execute('UPDATE streaming_videos SET '+','.join(k+'=?' for k in fields)+' WHERE original_id=?',
                            (*fields.values(), original))

    def seed(self):
        for job in self.store.catalog():
            seed(self.db, self.store.files(job['id']))

    async def cleanup(self, bot, row):
        for field in ('stage_message', 'upload_message'):
            if row[field]:
                try:
                    await bot.delete_message(self.owner, row[field])
                except Exception:
                    continue
                self.update(row['original_id'], **{field: None})

    async def process(self, bot, client, row):
        original = row['original_id']
        self.update(original, state='working', attempts=row['attempts']+1, error='')
        digest = hashlib.sha256(original.encode()).hexdigest()[:20]
        # Exactly one input and one output; this context cleans both on success,
        # failure and cancellation. Stale directories from a killed process are
        # removed at startup while holding the exclusive worker lock.
        with tempfile.TemporaryDirectory(prefix='video-'+digest+'-', dir=self.spool) as directory:
            source = Path(directory)/'source.bin'; target = Path(directory)/'playable.mp4'
            if row['stage_message']:
                message = await client.get_messages(self.owner, ids=row['stage_message'])
            else:
                self.update(original, state='staging')
                if row['original_kind'] not in {'video','document','animation'}:
                    raise ValueError('UnsupportedVideoSourceType')
                reply = await getattr(bot,'send_'+row['original_kind'])(self.owner, original,
                    caption='stream-source:'+digest, disable_notification=True, read_timeout=120)
                row['stage_message'] = reply.message_id
                self.update(original, state='working', stage_message=reply.message_id)
                message = await client.get_messages(self.owner, ids=reply.message_id)
            if not message or not message.document or message.file.size != row['size']:
                raise ValueError('StagedSourceMismatch')
            print('streaming phase=download bytes='+str(row['size']), flush=True)
            with source.open('wb') as output:
                await download_file(client, message, output, workers=2)
            if source.stat().st_size != row['size']:
                raise ValueError('IncompleteSourceDownload')
            info = await probe(source)
            print('streaming phase='+('remux' if info['copy'] and row['size'] <= MAX_UPLOAD else 'transcode'),flush=True)
            try:
                await command(ffmpeg_command(source, target, info, row['size']))
            except ValueError:
                if not info['copy'] or row['size'] > MAX_UPLOAD:
                    raise
                await command(ffmpeg_command(source, target, info, row['size'], force_transcode=True))
            output = await probe(target)
            if (not output['copy'] or not faststart(target) or target.stat().st_size > MAX_UPLOAD
                    or abs(output['duration']-info['duration']) > max(2, info['duration']*.01)):
                raise ValueError('PlayableCopyValidationFailed')
            # Source can be removed now: the original is still retained in Telegram.
            source.unlink()
            print('streaming phase=upload bytes='+str(target.stat().st_size),flush=True)
            uploaded = await upload_file(client, target, lambda *_: None, workers=2)
            self.update(original, state='uploading')
            sent = await client.send_file(self.owner, uploaded, caption='stream-playable:'+digest,
                silent=True, force_document=False, supports_streaming=True,
                attributes=[types.DocumentAttributeFilename('playable.mp4'),
                    types.DocumentAttributeVideo(duration=output['duration'],w=output['width'],
                                                 h=output['height'],supports_streaming=True)])
            attribute = next((a for a in sent.document.attributes if isinstance(a, types.DocumentAttributeVideo)),None) if sent.document else None
            if not attribute or not attribute.supports_streaming:
                raise ValueError('PlayableUploadReceiptInvalid')
            file_id = utils.pack_bot_file_id(sent.document)
            if not file_id:
                raise ValueError('PlayableReferenceMissing')
            self.update(original,state='ready',playable_id=file_id,width=output['width'],
                        height=output['height'],duration=output['duration'],upload_message=sent.id)
            target.unlink()
            row['upload_message'] = sent.id
            await self.cleanup(bot,row)
        print('streaming ready '+json.dumps(status(self.db)),flush=True)

    async def run(self, limit=0):
        from bot_api_config import endpoint
        os.environ.update({k:v for k,v in self.config.items() if v is not None and k=='BOT_API_BASE'})
        base = endpoint()
        lock = (self.root/'streaming.lock').open('w')
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        try:
            recover(self.db)
            with self.db:
                self.db.execute("UPDATE streaming_videos SET state='review',error='SourceSendReceiptUnknown' WHERE state='staging'")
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
                    completed=0;last_seed=time.monotonic()
                    while True:
                        cooldown=self.db.execute("SELECT value FROM streaming_control WHERE key='cooldown'").fetchone()
                        if cooldown and cooldown[0]>time.time():
                            await asyncio.sleep(min(30,cooldown[0]-time.time()));continue
                        if time.monotonic()-last_seed>600:
                            self.seed();last_seed=time.monotonic()
                        row=self.db.execute("SELECT * FROM streaming_videos WHERE state='queued' AND next_at<=? AND attempts<3 ORDER BY priority DESC,size LIMIT 1",(time.time(),)).fetchone()
                        if row is None:
                            if limit:
                                return
                            await asyncio.sleep(30);continue
                        row=dict(row)
                        free=shutil.disk_usage(self.spool).free
                        if memory_available()<900*1024**2 or free<max(10*1024**3,row['size']*2+3*1024**3):
                            print('streaming waiting for memory/disk reserve',flush=True)
                            await asyncio.sleep(30);continue
                        try:
                            await self.process(bot,client,row)
                            completed+=1
                            if limit and completed>=limit:
                                return
                        except Exception as error:
                            current=self.db.execute('SELECT * FROM streaming_videos WHERE original_id=?',(row['original_id'],)).fetchone()
                            wait=rate_wait(error,0)
                            if isinstance(error,RetryAfter):
                                delay=error.retry_after
                                wait=delay.total_seconds() if hasattr(delay,'total_seconds') else float(delay)
                            if current['state']=='ready':
                                # Cleanup failures do not invalidate a committed receipt.
                                continue
                            unknown=current['state'] in {'staging','uploading'} and wait is None and not isinstance(error,BadRequest)
                            state='review' if unknown else ('failed' if current['attempts']>=3 else 'queued')
                            self.update(row['original_id'],state=state,error=type(error).__name__,
                                        next_at=time.time()+max(300,wait or 0))
                            print('streaming '+state+' '+type(error).__name__,flush=True)
                            if wait is not None:
                                with self.db:
                                    self.db.execute("INSERT OR REPLACE INTO streaming_control VALUES('cooldown',?)",(time.time()+wait+1,))
                        await asyncio.sleep(2)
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
