import asyncio
import io
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from telethon import types
from core import Store
from delivery import WholeDelivery
from streaming_worker import Worker, command, probe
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
        self.assertEqual(self.db.execute('select count(*) from streaming_videos').fetchone()[0],1)
        self.assertIs(playable(self.db,original),original)
        self.db.execute("update streaming_videos set state='ready',playable_id='stream',width=32,height=24,duration=4")
        result=playable(self.db,original)
        self.assertEqual((result['kind'],result['file_id'],result['supports_streaming']),('video','stream',True))
        self.assertEqual((original['kind'],original['file_id']),('document','original'))

    def test_restart_never_resends_unknown_upload_or_source_send(self):
        seed(self.db,[dict(file_id=x,kind='video',file_size=8) for x in ('upload','download','spent')])
        self.db.execute("update streaming_videos set state='uploading' where original_id='upload'")
        self.db.execute("update streaming_videos set state='working' where original_id='download'")
        self.db.execute("update streaming_videos set attempts=3 where original_id='spent'")
        self.db.commit();recover(self.db)
        self.assertEqual(dict(self.db.execute('select original_id,state from streaming_videos')),
                         dict(upload='review',download='queued',spent='failed'))


class StreamingWorker(unittest.IsolatedAsyncioTestCase):
    async def test_one_success_removes_all_local_media_after_durable_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            project=Path(directory);root=project/'data';root.mkdir()
            (project/'.env').write_text('DATA_DIR='+str(root)+'\nRELAY_USER_ID=7\nOWNER_IDS=7\n')
            worker=Worker(project)
            seed(worker.db,[dict(file_id='original',kind='document',source_name='clip.mp4',file_size=6)])
            row=dict(worker.db.execute('select * from streaming_videos').fetchone())
            bot=NS(send_document=AsyncMock(return_value=NS(message_id=101)),delete_message=AsyncMock())
            attribute=types.DocumentAttributeVideo(duration=1,w=32,h=24,supports_streaming=True)
            client=NS(get_messages=AsyncMock(return_value=NS(document=True,file=NS(size=6))),
                      send_file=AsyncMock(return_value=NS(id=102,document=NS(attributes=[attribute]))))
            async def download(client,message,stream,**kw):
                self.assertEqual(kw['workers'],2);stream.write(b'source')
            async def convert(args,*a):
                Path(args[-1]).write_bytes(b'\0\0\0\x08moov\0\0\0\x08mdat')
            info=dict(copy=True,duration=1,width=32,height=24)
            with patch('streaming_worker.download_file',side_effect=download), \
                 patch('streaming_worker.probe',AsyncMock(return_value=info)), \
                 patch('streaming_worker.command',side_effect=convert), \
                 patch('streaming_worker.upload_file',AsyncMock(return_value='uploaded')), \
                 patch('streaming_worker.utils.pack_bot_file_id',return_value='playable'):
                await worker.process(bot,client,row)
            saved=worker.db.execute('select * from streaming_videos').fetchone()
            self.assertEqual((saved['state'],saved['original_id'],saved['playable_id']),('ready','original','playable'))
            self.assertEqual(list(worker.spool.iterdir()),[])
            self.assertEqual(bot.delete_message.await_count,2)
            self.assertEqual(bot.send_document.await_args.args,(7,'original'))
            worker.db.close()

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'ffmpeg not installed')
    async def test_actual_remux_and_transcode_keep_duration_and_faststart_without_upscaling(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            for codec in ('libx264','mpeg4'):
                source=root/(codec+'.mp4');target=root/(codec+'-play.mp4')
                await command(['ffmpeg','-nostdin','-v','error','-y','-f','lavfi','-i',
                               'color=c=blue:s=32x24:r=10:d=0.6','-c:v',codec,'-threads','1',str(source)],30)
                info=await probe(source)
                await command(ffmpeg_command(source,target,info,source.stat().st_size),30)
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
            store.db.execute("update streaming_videos set state='ready',playable_id='stream',width=32,height=24,duration=4")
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
