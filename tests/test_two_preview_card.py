import io
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

from PIL import Image
from bridge import Bridge
from core import Store
from folder_cover import horizontal_cover


class TwoPreviewCardTests(unittest.IsolatedAsyncioTestCase):
    async def test_horizontal_pair_uses_one_photo_and_caches_without_replacing_source_covers(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory)/'index.sqlite3')
            store.create('job',7,'link')
            store.update('job','complete',2)
            store.set_cover('job','old-first-cover')
            store.cache_cover('job','source-first','cached-first')
            store.cache_cover('job','source-second','cached-second')
            runtime=NS(store=store)
            stream=io.BytesIO();Image.new('RGB',(32,48),'blue').save(stream,'PNG')
            original=stream.getvalue()
            async def download(buffer,**kwargs):buffer.write(original)
            remote=NS(file_size=len(original),download_to_memory=AsyncMock(side_effect=download))
            first=NS(photo=[NS(file_id='combined')])
            second=NS(photo=[NS(file_id='combined-new-reference')])
            bot=NS(get_file=AsyncMock(return_value=remote),
                   send_photo=AsyncMock(side_effect=[first,second]),send_message=AsyncMock())
            items=[dict(kind='document',source_kind='photo',file_id='source-first',file_size=len(original)),
                   dict(kind='document',source_kind='photo',file_id='source-second',file_size=len(original))]
            await Bridge.show_folder_card(runtime,bot,7,store.get('job'),items,'bridge_catalog:7')
            calls=bot.send_photo.await_args_list
            self.assertEqual(len(calls),1)
            self.assertIsInstance(calls[0].kwargs['photo'],bytes)
            self.assertIn('图片数：2 张',calls[0].kwargs['caption'])
            self.assertEqual(calls[0].kwargs['reply_markup'].inline_keyboard[-1][0].callback_data,'bridge_catalog:7')
            self.assertEqual(store.cached_covers('job'),{'source-first':'cached-first','source-second':'cached-second'})
            self.assertEqual(store.get('job')['cover_file_id'],'old-first-cover')
            self.assertEqual(store.cached_preview_pair('job','source-first','source-second'),'combined')
            await Bridge.show_folder_card(runtime,bot,7,store.get('job'),items,'bridge_catalog:7')
            self.assertEqual(bot.send_photo.await_args_list[1].kwargs['photo'],'combined')
            self.assertEqual(bot.get_file.await_count,2)
            self.assertEqual({c.args[0] for c in bot.get_file.await_args_list},{'cached-first','cached-second'})
            self.assertIsNone(store.cached_preview_pair('job','source-second','source-first'))
            self.assertEqual(stream.getvalue(),original)
            bot.send_message.assert_not_awaited()
            store.db.close()

    async def test_pair_is_horizontal_and_preserves_both_full_images(self):
        red=io.BytesIO();blue=io.BytesIO()
        Image.new('RGB',(20,40),'red').save(red,'PNG')
        Image.new('RGB',(40,20),'blue').save(blue,'PNG')
        result=horizontal_cover(red.getvalue(),blue.getvalue())
        with Image.open(io.BytesIO(result)) as image:
            self.assertEqual(image.size,(58,20))
            left=image.getpixel((2,10));right=image.getpixel((55,10))
            self.assertGreater(left[0],220);self.assertLess(left[2],30)
            self.assertGreater(right[2],220);self.assertLess(right[0],30)

    async def test_no_images_still_provides_a_text_card(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory)/'index.sqlite3')
            store.create('job',7,'link');store.update('job','complete',1)
            bot=NS(send_photo=AsyncMock(),send_message=AsyncMock())
            await Bridge.show_folder_card(NS(store=store),bot,7,store.get('job'),[dict(kind='video',file_id='video')])
            bot.send_photo.assert_not_awaited();bot.send_message.assert_awaited_once()
            store.db.close()

    async def test_cold_controls_before_render_and_retired_card_stays_closed(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory)/'index.sqlite3')
            store.create('job',7,'link')
            store.update('job','complete',2)
            tasks=[]
            runtime=Bridge.__new__(Bridge)
            runtime.store=store
            runtime.app=NS(create_task=tasks.append)
            runtime.can_view=lambda *args:True
            bot=NS(send_message=AsyncMock(side_effect=lambda **kw:NS(message_id=42,reply_markup=kw['reply_markup'])),
                   edit_message_media=AsyncMock(return_value=NS(photo=[NS(file_id='cached')])))
            items=[dict(kind='photo',file_id=x) for x in ('one','two')]
            with patch('bridge.horizontal_image_cover',new_callable=AsyncMock,return_value=b'preview') as render:
                await runtime.show_folder_card(bot,7,store.get('job'),items,'bridge_catalog:8')
                bot.send_message.assert_awaited_once()
                render.assert_not_awaited()
                await tasks.pop()
                self.assertEqual(store.cached_preview_pair('job','one','two'),'cached')
                keys=bot.edit_message_media.await_args.kwargs['reply_markup']
                self.assertEqual(keys.inline_keyboard[-1][0].callback_data,'bridge_catalog:8')
                store.db.execute('INSERT INTO retired_menus VALUES(7,42)')
                await runtime.finish_preview(bot,7,store.get('job'),items,('one','two'),NS(message_id=42))
                bot.edit_message_media.assert_awaited_once()
            store.db.close()
