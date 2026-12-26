import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from core import Store
from personal_catalog import PersonalCatalog, remember
from catalog_context import origin_target


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.app=PersonalCatalog()
        self.store=self.app.store=Store(Path(self.tmp.name)/'db')
        for i in range(1,54):
            key=str(i)
            self.store.create(key,7,'link'+key)
            self.store.update(key,'complete',1)
            self.store.db.execute('UPDATE jobs SET title=? WHERE id=?',('目录'+key,key))
            self.store.add_file(key,(1,i),NS(chat_id=7,message_id=i),key,'document')
    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_history_private_limited_and_sorted(self):
        for i in range(1,54):remember(self.store,7,str(i))
        remember(self.store,7,'6')
        key=self.app.new_list(7,'recent')
        rows=self.app.personal_rows(7,key)
        self.assertEqual(len(rows),50)
        self.assertEqual(rows[0]['id'],'6')
        with self.assertRaises(ValueError):self.app.personal_rows(8,key)
        self.assertFalse(self.app.personal_rows(8,self.app.new_list(8,'recent')))
        self.assertFalse(self.app.personal_rows(7,self.app.new_list(7,'new')))
        self.assertEqual(len(self.app.personal_rows(8,self.app.new_list(8,'new'))),53)

    def test_next_page_and_filter_context(self):
        key=self.app.new_list(7,'asc')
        text,keys=self.app.panel_text(7,key,2)
        self.assertEqual(origin_target(NS(text=text,reply_markup=keys)),key+':2')
        self.assertEqual(self.app.neighbors(7,'10',key+':1')[-1].callback_data,'bridge_open:11:1:2')
        self.assertIn('目录11',text)
        self.assertIn('GB',self.app.panel_text(7,self.app.new_list(7,'size'))[0])
        self.assertTrue(all(len(b.callback_data.encode())<=64 for line in keys.inline_keyboard for b in line))

    def test_complete_and_favorite_marks_are_private(self):
        self.store.favorite(7,'53',True)
        with self.store.db:
            self.store.db.execute("INSERT INTO deliveries(id,owner,job,state) VALUES('x',7,'52','complete')")
        a=self.app.panel_text(7)[0]
        b=self.app.panel_text(8)[0]
        self.assertIn('⭐ 目录53',a)
        self.assertIn('✅ 目录52',a)
        self.assertNotIn('✅ 目录52',b)
        remaining=self.app.personal_rows(7,self.app.new_list(7,'missing'))
        self.assertNotIn('52',[r['id'] for r in remaining])
