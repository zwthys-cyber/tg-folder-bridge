import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard
from catalog_context import origin_target, safe_return_target
from catalog_ui import send_folder_card
from core import Store


class CatalogContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_folder_card_returns_to_the_actual_list_page(self):
        for prefix, target in [('📁 文件夹列表','bridge_catalog:7'),('⭐ 我的收藏','bridge_favorites:7')]:
            message=NS(text=prefix+'\n\n共 120 个文件夹（第 7/12 页）',reply_markup=None)
            found=origin_target(message)
            self.assertEqual(found,target)
            bot=NS(send_message=AsyncMock())
            await send_folder_card(bot,7,dict(id='job',title='Folder'),[],return_to=found)
            keys=bot.send_message.await_args.kwargs['reply_markup']
            self.assertEqual(keys.inline_keyboard[-1][0].callback_data,target)
            # Opening the details again from a completion message keeps context.
            self.assertEqual(origin_target(NS(text='发送完成',reply_markup=keys)),target)

    async def test_search_page_and_single_page_search_keep_the_owner_session(self):
        markup=Keyboard([[Button('跳转',callback_data='bridge_jump:bridge_search:token')]])
        message=NS(text='搜索：query\n\n📁 文件夹列表\n共 50 个文件夹（第 3/5 页）',reply_markup=markup)
        self.assertEqual(origin_target(message),'bridge_search:token:3')
        message=NS(text='搜索：query\n\n📁 文件夹列表\n共 2 个文件夹（第 1/1 页）',reply_markup=None)
        self.assertEqual(origin_target(message,7,{'token':(7,'query')}),'bridge_search:token:1')
        self.assertEqual(origin_target(message,8,{'token':(7,'query')}),'bridge_catalog:1')

    async def test_two_independent_cards_do_not_share_a_global_last_page(self):
        def card(page):
            return NS(text=None,caption='Folder details',reply_markup=Keyboard([
                [Button('文件夹列表',callback_data=f'bridge_catalog:{page}')]]))
        first, second=card(4),card(12)
        self.assertEqual(origin_target(first),'bridge_catalog:4')
        self.assertEqual(origin_target(second),'bridge_catalog:12')
        self.assertEqual(origin_target(first),'bridge_catalog:4')
        self.assertEqual(safe_return_target('bridge_notice:off'),'bridge_catalog:1')

    async def test_existing_delivery_records_get_a_safe_default_without_plan_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'index.sqlite3'
            db=sqlite3.connect(path)
            db.execute("CREATE TABLE deliveries(id TEXT PRIMARY KEY,owner INTEGER,job TEXT,origin INTEGER,state TEXT,plan TEXT,pending TEXT DEFAULT '',error TEXT DEFAULT '',UNIQUE(owner,job,origin))")
            db.execute("INSERT INTO deliveries(id,owner,job,origin,state,plan) VALUES('old',7,'job',1,'complete','[]')")
            db.commit();db.close()
            store=Store(path)
            row=store.db.execute("SELECT plan,state,return_to FROM deliveries WHERE id='old'").fetchone()
            self.assertEqual(tuple(row),('[]','complete','bridge_catalog:1'))
            store.db.close()
