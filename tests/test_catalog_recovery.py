import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from unittest.mock import AsyncMock
from types import SimpleNamespace as NS

from catalog_recovery import preserve_archive, source_policy
from edge_sync import EdgeClient


class CatalogRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'archive.json'
        self.folder = dict(id='original', title='Folder 1', state='complete',
                           items=[dict(kind='document', file_id='original-media')])
        raw = json.dumps(dict(format=1, generation=dict(bot_id=123, expected=1),
                              folders=[self.folder])).encode()
        self.path.write_bytes(raw)
        env = patch.dict(os.environ, SERVING_ARCHIVE=str(self.path),
                         SERVING_ARCHIVE_SHA256=hashlib.sha256(raw).hexdigest())
        env.start()
        self.addCleanup(env.stop)

    def test_empty_transfer_database_preserves_original_folder_and_media(self):
        data = dict(folders=[], favorites=[], subscribers=[])
        self.assertEqual(preserve_archive(data)['folders'], [self.folder])
        self.assertEqual(data['folders'], [])

    def test_new_folder_is_added_without_replacing_archive_or_preferences(self):
        new = dict(id='new', title='Folder 2', items=[])
        data = dict(folders=[new], favorites=[dict(owner=1, job='original')])
        result = preserve_archive(data)
        self.assertEqual(result['folders'], [self.folder, new])
        self.assertEqual(result['favorites'], data['favorites'])

    def test_same_title_is_not_treated_as_proof_of_same_source(self):
        with self.assertRaisesRegex(ValueError, 'source link'):
            preserve_archive(dict(folders=[dict(id='unverified', title='Folder 1')]))

    def test_reconstructed_folder_cannot_drop_original_media(self):
        with self.assertRaisesRegex(ValueError, 'missing archived media'):
            preserve_archive(dict(folders=[dict(self.folder, items=[])]))

    def test_missing_or_modified_archive_never_publishes_partial_catalog(self):
        self.path.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'integrity'):
            preserve_archive(dict(folders=[]))
        self.path.unlink()
        with self.assertRaises(FileNotFoundError):
            preserve_archive(dict(folders=[]))

    def test_archive_from_another_bot_is_rejected_before_remote_writes(self):
        data = preserve_archive(dict(folders=[]))
        client = EdgeClient('https://example.com', 'test-token')
        with patch.object(client, 'call') as call:
            with self.assertRaisesRegex(ValueError, 'different bot'):
                client.publish(data, 456)
            call.assert_not_called()

    def test_recovery_policy_rejects_a_modified_file(self):
        with patch.dict(os.environ, RECOVERY_SOURCES=str(self.path), RECOVERY_SOURCES_SHA256='0'*64):
            with self.assertRaisesRegex(ValueError, 'policy integrity'):
                source_policy()


class SourceRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_and_unverified_same_title_are_not_dispatched(self):
        from collect_links import dispatch
        from collector_state import Ledger
        from core import Store
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            index = root / 'index.sqlite3'
            store = Store(index)
            store.db.close()
            ledger = Ledger(root / 'collector.sqlite3')
            self.addCleanup(ledger.db.close)
            known = 'https://t.me/epan?start=Known'
            ledger.add('epan', 'a', 'Known folder', known)
            ledger.add('epan', 'b', 'Archived title', 'https://t.me/epan?start=Unknown')
            policy = dict(links={known:dict(job='old', published=True)}, titles=['Archived title'])
            client = NS(send_message=AsyncMock())
            with patch('collect_links.source_policy', return_value=policy):
                self.assertFalse(await dispatch(client, 'bot', ledger, index, 1, {'epan'}, root))
            client.send_message.assert_not_awaited()
            self.assertEqual(ledger.summary(), {'ignored': 1, 'review': 1})

    async def test_manual_fetch_does_not_recreate_a_historical_job(self):
        from bridge import Bridge
        from telegram.ext import ApplicationHandlerStop
        bot = NS(owners={1}, blocked=False, allowed={'epan'})
        update = NS(effective_chat=NS(type='private'), effective_user=NS(id=1),
                    message=NS(text='/fetch https://t.me/epan?start=Old', reply_text=AsyncMock()))
        policy = dict(links={'https://t.me/epan?start=Old':dict(job='original', published=True)})
        with patch('catalog_recovery.source_policy', return_value=policy):
            with self.assertRaises(ApplicationHandlerStop):
                await Bridge.fetch(bot, update, None)
        self.assertIn('/start', update.message.reply_text.await_args.args[0])
