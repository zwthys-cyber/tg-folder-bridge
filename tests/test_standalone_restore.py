import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from core import Store
from deploy.restore_serving_catalog import restore
from notifications import Notifications


class StandaloneRestoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.edge = root / 'edge.sqlite3'
        self.index = root / 'index.sqlite3'
        db = sqlite3.connect(self.edge)
        db.executescript('''
            CREATE TABLE config(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE generations(id TEXT PRIMARY KEY,bot_id INTEGER,expected INTEGER);
            CREATE TABLE folders(generation TEXT,id TEXT,ordinal INTEGER,payload TEXT);
            CREATE TABLE favorites(owner INTEGER,job TEXT);
            CREATE TABLE subscribers(owner INTEGER,enabled INTEGER);
            CREATE TABLE notice_seen(job TEXT);
            CREATE TABLE events(id TEXT PRIMARY KEY,state TEXT);
            CREATE TABLE panels(chat INTEGER,message INTEGER,stats INTEGER);
            CREATE TABLE views(chat INTEGER,origin INTEGER,event TEXT);
            INSERT INTO config VALUES('active','generation');
            INSERT INTO generations VALUES('generation',123,1);
            INSERT INTO favorites VALUES(7,'original');
            INSERT INTO subscribers VALUES(7,1);
            INSERT INTO notice_seen VALUES('original');
            INSERT INTO events VALUES('old-send','uncertain');
            INSERT INTO panels VALUES(7,10,9);
            INSERT INTO views VALUES(7,11,'old-send');
        ''')
        folder = dict(id='original', title='Folder 1', state='complete', cover='cover-id',
                      items=[dict(kind='document', source_kind='photo', file_id='saved-original',
                                  name='photo.heic', file_size=1024, caption='original-caption')])
        db.execute('INSERT INTO folders VALUES(?,?,?,?)', ('generation', 'original', 0, json.dumps(folder)))
        db.commit()
        db.close()

    def test_catalog_preferences_and_delivery_receipts_work_without_source_ids(self):
        store = Store(self.index)
        for job, title in [('new', 'Folder 2'), ('unverified-copy', 'Folder 1')]:
            store.create(job, 7, 'https://t.me/epan?start=' + job)
            store.set_title(job, title)
            store.add_file(job, (100, 1), type('Message', (), dict(chat_id=7, message_id=1))(), job, 'document')
            store.update(job, 'complete', 1)
        store.db.close()
        report = restore(self.edge, self.index, 123)
        self.assertEqual(report['held_same_title_jobs'], 1)
        self.assertEqual(report['unresolved_legacy_events'], 1)
        store = Store(self.index)
        self.addCleanup(lambda: store.db.close())
        self.assertEqual({r['id'] for r in store.catalog()}, {'original', 'new'})
        self.assertEqual(store.get('original')['cover_file_id'], 'cover-id')
        item, = store.files('original')
        self.assertEqual(item['file_id'], 'saved-original')
        self.assertEqual(item['source_name'], 'photo.heic')
        self.assertEqual(item['source_kind'], 'photo')
        self.assertEqual(item['source_chat'], 'archive:original')
        self.assertEqual(store.db.execute('SELECT count(*) FROM source_entries WHERE job=?', ('original',)).fetchone()[0], 0)
        self.assertEqual(store.resource_stats(), dict(folders=2, messages=4, photos=1, videos=0))
        self.assertEqual([r['id'] for r in store.favorite_catalog(7)], ['original'])
        self.assertEqual([r['id'] for r in store.search_catalog('Folder 1', 8)], ['original'])
        self.assertTrue(store.db.execute('SELECT enabled FROM subscribers WHERE owner=7').fetchone()[0])
        progress = store.start_view(7, 'original')
        progress.record([item])
        self.assertEqual(progress.received_count([item]), 1)
        self.assertEqual(store.db.execute('SELECT count(*) FROM notice_queue').fetchone()[0], 0)
        self.assertEqual(store.catalog_panel_stats(7,10),9)
        self.assertTrue(store.db.execute('SELECT 1 FROM retired_menus WHERE chat=7 AND message=11').fetchone())
        notices = Notifications()
        notices.store = store
        notices.publish_ready()
        self.assertEqual([r['job'] for r in store.db.execute('SELECT job FROM notice_queue')], ['new'])
        store.db.close()
        self.assertEqual(restore(self.edge, self.index, 123)['published_media'], 1)
        store.db = sqlite3.connect(self.index)
        self.assertEqual(store.db.execute('SELECT count(*) FROM files WHERE job=?', ('original',)).fetchone()[0], 1)

    def test_wrong_bot_cannot_create_a_local_database(self):
        with self.assertRaisesRegex(ValueError, 'identity mismatch'):
            restore(self.edge, self.index, 456)
        self.assertFalse(self.index.exists())

    def test_running_transfers_are_rejected_without_mutating_their_state(self):
        store = Store(self.index)
        store.create('active', 7, 'link')
        store.update('active', 'running', 10)
        with self.assertRaisesRegex(RuntimeError, 'active transfers'):
            restore(self.edge, self.index, 123)
        self.assertEqual(store.get('active')['state'], 'running')
        store.db.close()

    def test_incomplete_local_job_cannot_overwrite_published_media(self):
        store = Store(self.index)
        store.create('original', 7, 'link')
        store.update('original', 'complete', 1)
        store.db.close()
        with self.assertRaisesRegex(ValueError, 'missing published media'):
            restore(self.edge, self.index, 123)
        db = sqlite3.connect(self.index)
        self.assertEqual(db.execute('SELECT count(*) FROM archived_jobs').fetchone()[0], 0)
        db.close()


class LegacyCallbackTests(unittest.TestCase):
    def test_old_buttons_use_native_handlers_without_mutating_original_update(self):
        from types import SimpleNamespace as NS
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        from legacy_callbacks import native_data, adapted_update
        markup=InlineKeyboardMarkup([[InlineKeyboardButton('收藏',callback_data='fav:original')]])
        update=NS(callback_query=NS(data='open:original',message=NS(reply_markup=markup)))
        converted=adapted_update(update,native_data(update.callback_query.data))
        self.assertEqual(converted.callback_query.data,'bridge_open:original:1')
        self.assertEqual(converted.callback_query.message.reply_markup.inline_keyboard[0][0].callback_data,'bridge_fav:original')
        self.assertEqual(update.callback_query.data,'open:original')
        self.assertIsNone(native_data('received:old:uncertain:event'))
