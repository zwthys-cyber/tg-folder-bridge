import time
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from core import Store
from playback_policy import next_video, paused, report, resources, reuse
from streaming_worker import Worker
from video_streaming import ffmpeg_command, probe_info, seed


class SmartPlayback(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store=Store(Path(folder.name)/'db')
        self.db=self.store.db
        self.addCleanup(self.db.close)
        for i in range(3):
            key=str(i)
            self.store.create(key,7,key)
            self.store.add_file(key,(1,i),NS(chat_id=7,message_id=i),key,'video')
            self.store.update(key,'complete',1)
            seed(self.db,[dict(kind='video',file_id=key,file_size=50)],i)
        self.db.execute('DELETE FROM playback_new')

    def test_priority_and_expiry(self):
        def pick(at=100000):return next_video(self.db,at)['original_id']
        self.assertEqual(pick(),'2')
        self.db.execute("INSERT INTO playback_new VALUES('0',99990)")
        self.assertEqual(pick(),'0')
        self.db.execute("INSERT INTO folder_visits VALUES(7,'1',99999)")
        self.assertEqual(pick(),'1')
        self.db.execute("INSERT INTO playback_requests VALUES('2',99990)")
        self.assertEqual(pick(),'2')
        self.assertEqual(pick(104000),'0')
        self.db.execute("UPDATE playback_cache SET state='review' WHERE original_id='0'")
        self.assertEqual(pick(104000),'2')

    def test_only_ready_verified_identity_can_be_reused(self):
        def row(i):return dict(self.db.execute('SELECT * FROM playback_cache WHERE original_id=?',(str(i),)).fetchone())
        self.assertFalse(reuse(self.db,row(0),'a','hash'))
        self.assertFalse(reuse(self.db,row(1),'a'))
        self.db.execute("UPDATE playback_cache SET state='ready',playable_id='verified' WHERE original_id='0'")
        self.assertFalse(reuse(self.db,row(1),'a'))
        self.db.execute("UPDATE playback_identity SET mode='native' WHERE original_id='0'")
        self.assertTrue(reuse(self.db,row(1),'a'))
        self.assertTrue(reuse(self.db,row(2),'b','hash'))
        self.assertEqual(row(2)['playable_id'],'verified')
        self.assertIn('重复复用 2',report(self.db))
        self.assertFalse(paused(self.db))

    def test_new_folder_refresh(self):
        worker=Worker.__new__(Worker)
        worker.db=self.db
        worker.store=self.store
        self.store.update('1','complete',1)
        worker.refresh_new()
        self.assertEqual(next_video(self.db, time.time())['original_id'],'1')

    def test_pressure_and_independent_codecs(self):
        self.assertEqual(resources(900*1024**2,0)[0],0)
        self.assertEqual(resources(2**31,3),(1,20))
        self.assertEqual(resources(2**31,0),(2,3))
        for video,audio,expected in [('h264','mp3',('copy','aac')),('hevc','aac',('libx264','copy'))]:
            info=probe_info(json.dumps(dict(format=dict(duration=4),streams=[
                dict(codec_type='video',codec_name=video,width=32,height=32,pix_fmt='yuv420p'),
                dict(codec_type='audio',codec_name=audio)])))
            if video!='h264':
                with self.assertRaisesRegex(ValueError,'OriginalOnly'):
                    ffmpeg_command('a','b',info,200)
                continue
            args=ffmpeg_command('a','b',info,200,threads=2)
            self.assertEqual((args[args.index('-c:v')+1],args[args.index('-c:a')+1]),expected)
