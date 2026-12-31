import asyncio
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

from core import Store
from delivery import WholeDelivery
from streaming_worker import command, probe
from video_streaming import (candidate, ensure_schema, faststart, ffmpeg_command,
                             playable, recover, seed)


class StreamingIndex(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row
        ensure_schema(self.db)

    def tearDown(self):
        self.db.close()

    def test_source_video_detection_dedup_and_unready_original_fallback(self):
        original=dict(file_id='original',kind='document',source_name='clip.MKV',file_size=8)
        self.assertTrue(candidate(original))
        self.assertFalse(candidate(dict(kind='document',source_name='image.jpg')))
        seed(self.db,[original,original],5)
        self.assertEqual(self.db.execute('select count(*) from playback_cache').fetchone()[0],1)
        self.assertIs(playable(self.db,original),original)
        self.db.execute("update playback_cache set state='ready',playable_id='stream',width=32,height=24,duration=4")
        self.assertIs(playable(self.db,original),original)
        self.db.execute("INSERT INTO playback_identity(original_id,mode) VALUES('original','transcode')")
        self.assertIs(playable(self.db,original),original)
        self.db.execute("UPDATE playback_identity SET mode='remux'")
        result=playable(self.db,original)
        self.assertEqual((result['kind'],result['file_id'],result['supports_streaming']),('video','stream',True))
        self.assertEqual((original['kind'],original['file_id']),('document','original'))

    def test_restart_never_resends_unknown_upload_or_source_send(self):
        seed(self.db,[dict(file_id=x,kind='video',file_size=8) for x in ('upload','download','spent')])
        self.db.execute("update playback_cache set state='uploading' where original_id='upload'")
        self.db.execute("update playback_cache set state='working' where original_id='download'")
        self.db.execute("update playback_cache set attempts=3 where original_id='spent'")
        self.db.commit();recover(self.db)
        self.assertEqual(dict(self.db.execute('select original_id,state from playback_cache')),
                         dict(upload='review',download='queued',spent='failed'))


class StreamingWorker(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'ffmpeg not installed')
    async def test_remux_identical_video_and_reject_transcoding(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            for codec in ('libx264','mpeg4'):
                source=root/(codec+'.mp4');target=root/(codec+'-play.mp4')
                await command(['ffmpeg','-nostdin','-v','error','-y','-f','lavfi','-i',
                               'color=c=blue:s=32x24:r=10:d=0.6','-c:v',codec,'-threads','1',str(source)],30)
                info=await probe(source)
                if codec!='libx264':
                    with self.assertRaisesRegex(ValueError,'OriginalOnly'):
                        ffmpeg_command(source,target,info,source.stat().st_size)
                    continue
                await command(ffmpeg_command(source,target,info,source.stat().st_size),30)
                async def video_hash(path):
                    return await command(['ffmpeg','-v','error','-i',str(path),'-map','0:v:0','-c:v','copy','-f','hash','-'])
                self.assertEqual(await video_hash(source),await video_hash(target))
                output=await probe(target)
                self.assertTrue(output['copy']);self.assertTrue(faststart(target))
                self.assertEqual((output['width'],output['height']),(32,24))
                self.assertAlmostEqual(output['duration'],info['duration'],delta=.1)

    async def test_delivery_resolves_before_batching_and_preserves_receipt_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory)/'index.sqlite3');store.create('job',7,'link');store.update('job','complete',3)
            items=[dict(job='job',source_chat=1,source_message=i,file_id=str(i),kind='document',file_size=8) for i in range(3)]
            for item in items:store.add_file('job',(1,item['source_message']),NS(chat_id=7,message_id=1),item['file_id'],'document')
            seed(store.db,[dict(items[1],source_kind='video')])
            store.db.execute("update playback_cache set state='ready',playable_id='stream',width=32,height=24,duration=4")
            store.db.execute("INSERT INTO playback_identity(original_id,mode) SELECT original_id,'remux' FROM playback_cache")
            store.db.commit()
            class Runtime(WholeDelivery):
                def can_view(self,job,uid):return True
            app=Runtime();app.store=store
            bot=NS(send_message=AsyncMock(),send_document=AsyncMock(),send_video=AsyncMock(),send_media_group=AsyncMock())
            app.app=NS(bot=bot);app.wait_delivery_budget=AsyncMock()
            await app.queue_whole_folder(bot,7,store.get('job'),42)
            row=dict(store.db.execute('select * from deliveries').fetchone())
            await app.execute_delivery(row)
            self.assertEqual(bot.send_document.await_count,2)
            self.assertEqual(bot.send_video.await_args.kwargs['video'],'stream')
            self.assertTrue(bot.send_video.await_args.kwargs['supports_streaming'])
            self.assertEqual(store.view(row['id'],7).received_count(json.loads(row['plan'])),3)
            self.assertEqual([x['file_id'] for x in store.files('job')],['0','1','2'])
            store.db.close()

    async def test_rejected_album_falls_back_once_but_timeout_does_not(self):
        from telegram.error import BadRequest, TimedOut
        for error in (BadRequest('wrong file identifier'),TimedOut()):
            with tempfile.TemporaryDirectory() as directory:
                store=Store(Path(directory)/'index.sqlite3')
                store.create('job',7,'link')
                store.update('job','complete',2)
                for i in range(2):
                    store.add_file('job',(1,i),NS(chat_id=7,message_id=1),str(i),'document')
                    seed(store.db,[dict(kind='document',file_id=str(i),source_kind='video',file_size=10)])
                with store.db:
                    store.db.execute("update playback_cache set state='ready',playable_id='v'||original_id,duration=3")
                    store.db.execute("INSERT INTO playback_identity(original_id,mode) SELECT original_id,'remux' FROM playback_cache")
                class Runtime(WholeDelivery):
                    def can_view(self,job,uid):return True
                app=Runtime()
                app.store=store
                bot=NS(send_message=AsyncMock(),send_media_group=AsyncMock(side_effect=[error,[]]))
                app.app=NS(bot=bot)
                app.wait_delivery_budget=AsyncMock()
                await app.queue_whole_folder(bot,7,store.get('job'),42)
                row=dict(store.db.execute('select * from deliveries').fetchone())
                await app.execute_delivery(row)
                if isinstance(error,BadRequest):
                    self.assertEqual([x.media for x in bot.send_media_group.await_args.kwargs['media']],['0','1'])
                    self.assertEqual(app.delivery(row['id'])['state'],'complete')
                else:
                    self.assertEqual(bot.send_media_group.await_count,1)
                    self.assertEqual(app.delivery(row['id'])['state'],'uncertain')
                store.db.close()
