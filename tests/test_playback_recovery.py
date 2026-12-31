import sqlite3
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from playback_recovery import install, begin, reconcile, error_code
from video_streaming import ensure_schema, recover, seed
from streaming_worker import Worker


class Recovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        ensure_schema(self.db)
        install(self.db)
        seed(self.db,[dict(kind='video',file_size=8,file_id='a')])
        self.client = NS(get_messages=AsyncMock())

    def row(self):
        return dict(self.db.execute('select * from playback_cache').fetchone())

    def message(self,marker):
        return NS(id=77,chat_id=7,is_private=True,out=True,document=NS(size=8),
                  raw_text=marker,date=datetime.now(timezone.utc))

    async def test_resume_after_unique_match_without_resending(self):
        self.db.execute("INSERT INTO playback_identity(original_id,mode) VALUES('a','remux')")
        marker=begin(self.db,'a','playable',8,dict(width=24,height=32,duration=4))
        recover(self.db)
        msg=self.message(marker)
        self.client.get_messages.return_value=[None,msg]
        await reconcile(self.db,self.client,7,80)
        row=self.row()
        self.assertEqual((row['state'],row['upload_message'],row['duration']),('queued',77,4))
        worker=Worker.__new__(Worker)
        worker.db=self.db
        worker.owner=7
        worker.finish=AsyncMock()
        self.client.get_messages.return_value=msg
        await worker.process(None,self.client,row)
        worker.finish.assert_awaited_once()
        self.assertEqual(self.db.execute('select count(*) from playback_intents').fetchone()[0],0)

    async def test_no_guess_on_missing_duplicate_or_wrong_peer(self):
        marker=begin(self.db,'a','source',8)
        self.db.execute("update playback_cache set state='review'")
        msg=self.message(marker)
        other=self.message(marker)
        other.chat_id=8
        for messages in ([],[other],[msg,msg],[msg]):
            self.client.get_messages.return_value=messages
            await reconcile(self.db,self.client,7,80)
            self.assertEqual(self.row()['state'],'review')
        self.assertEqual(self.client.get_messages.await_count,3)

    async def test_source_and_interrupted_verification(self):
        marker=begin(self.db,'a','source',8)
        self.db.execute("update playback_cache set state='review'")
        self.client.get_messages.return_value=[self.message(marker)]
        await reconcile(self.db,self.client,7,80)
        self.assertEqual(self.row()['stage_message'],77)
        self.db.execute("update playback_cache set state='verifying'")
        recover(self.db)
        self.assertEqual(self.row()['state'],'review')
        self.assertEqual(error_code(ValueError('secret')),'ValueError')
        self.assertEqual(error_code(ValueError('StreamFlagMissing')),'StreamFlagMissing')
