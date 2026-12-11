import io
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

from PIL import Image
from bridge import Bridge
from core import Store


class TwoPreviewCardTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_previews_cache_separately_and_keep_primary_cover_and_return_page(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory)/'index.sqlite3')
            store.create('job',7,'link')
            store.update('job','complete',2)
            store.set_cover('job','old-first-cover')
            runtime=NS(store=store)
            stream=io.BytesIO();Image.new('RGB',(32,48),'blue').save(stream,'PNG')
            original=stream.getvalue()
            async def download(buffer,**kwargs):buffer.write(original)
            remote=NS(file_size=len(original),download_to_memory=AsyncMock(side_effect=download))
            first=NS(photo=[NS(file_id='cached-first')])
            second=NS(photo=[NS(file_id='cached-second')])
            bot=NS(get_file=AsyncMock(return_value=remote),
                   send_photo=AsyncMock(side_effect=[first,second,first,second]),send_message=AsyncMock())
            items=[dict(kind='document',source_kind='photo',file_id='source-first',file_size=len(original)),
                   dict(kind='document',source_kind='photo',file_id='source-second',file_size=len(original))]
            await Bridge.show_folder_card(runtime,bot,7,store.get('job'),items,'bridge_catalog:7')
            calls=bot.send_photo.await_args_list
            self.assertEqual(len(calls),2)
            self.assertEqual(calls[0].kwargs['photo'],'old-first-cover')
            self.assertNotIn('caption',calls[0].kwargs)
            self.assertIsInstance(calls[1].kwargs['photo'],bytes)
            self.assertIn('图片数：2 张',calls[1].kwargs['caption'])
            self.assertEqual(calls[1].kwargs['reply_markup'].inline_keyboard[-1][0].callback_data,'bridge_catalog:7')
            self.assertEqual(store.cached_covers('job'),{'source-first':'cached-first','source-second':'cached-second'})
            self.assertEqual(store.get('job')['cover_file_id'],'cached-first')
            await Bridge.show_folder_card(runtime,bot,7,store.get('job'),items,'bridge_catalog:7')
            self.assertEqual([c.kwargs['photo'] for c in bot.send_photo.await_args_list[2:]],['cached-first','cached-second'])
            bot.get_file.assert_awaited_once_with('source-second',read_timeout=60)
            self.assertEqual(stream.getvalue(),original)
            bot.send_message.assert_not_awaited()
            store.db.close()

    async def test_no_images_still_provides_a_text_card(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory)/'index.sqlite3')
            store.create('job',7,'link');store.update('job','complete',1)
            bot=NS(send_photo=AsyncMock(),send_message=AsyncMock())
            await Bridge.show_folder_card(NS(store=store),bot,7,store.get('job'),[dict(kind='video',file_id='video')])
            bot.send_photo.assert_not_awaited();bot.send_message.assert_awaited_once()
            store.db.close()
