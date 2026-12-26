import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from core import Store
from preview_warm import warm


class WarmTests(IsolatedAsyncioTestCase):
    async def test_reuse_cleanup_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Store(Path(tmp)/'db')
            for key in ('a','b'):
                store.create(key,7,key)
                for i in (1,2):
                    store.add_file(key,(1,i),NS(chat_id=7,message_id=i),key+str(i),'photo')
                store.update(key,'complete',2)
            bot=NS(send_photo=AsyncMock(return_value=NS(message_id=55,photo=[NS(file_id='one')])),
                   edit_message_media=AsyncMock(return_value=NS(photo=[NS(file_id='two')])),
                   delete_message=AsyncMock())
            state={}
            with patch('preview_warm.available',return_value=True), patch(
                    'preview_warm.horizontal_image_cover',AsyncMock(return_value=b'photo')), patch(
                    'preview_warm.asyncio.sleep',AsyncMock()):
                for _ in range(2):
                    await warm(store,bot,7,state,lambda:None,2)
            bot.send_photo.assert_awaited_once()
            bot.edit_message_media.assert_awaited_once()
            bot.delete_message.assert_awaited_once_with(7,55)
            self.assertNotIn('mid',state)
            self.assertEqual({store.cached_preview_pair(k,k+'1',k+'2') for k in ('a','b')},{'one','two'})
            store.db.close()
