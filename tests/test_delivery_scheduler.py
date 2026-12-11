import asyncio
import contextlib
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telegram.error import RetryAfter
from telegram.ext import ApplicationHandlerStop
from core import Store
from delivery import WholeDelivery
from delivery_pacing import DeliveryPacer


class Runtime(WholeDelivery):
    def can_view(self, job, uid):
        return bool(job and job['state'] == 'complete')


class DeliverySchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.app = Runtime()
        self.app.search_sessions = {}
        self.app.store = Store(Path(self.directory.name) / 'index.sqlite3')
        self.app.store.create('job', 7, 'link')
        self.app.store.add_file('job', (1, 1), NS(chat_id=7, message_id=1), 'file', 'document')
        self.app.store.update('job', 'complete', 1)
        self.bot = NS(send_message=AsyncMock(), send_document=AsyncMock(), edit_message_reply_markup=AsyncMock())
        self.app.app = NS(bot=self.bot)
        self.app.wait_delivery_budget = AsyncMock()
        self.loop = None

    async def asyncTearDown(self):
        if self.loop:
            self.loop.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.loop
        self.app.store.db.close()
        self.directory.cleanup()

    async def enqueue(self, owner, origin=1):
        await self.app.queue_whole_folder(self.bot, owner, self.app.store.get('job'), origin)
        row = self.app.store.db.execute('SELECT * FROM deliveries WHERE owner=? ORDER BY rowid DESC LIMIT 1', (owner,)).fetchone()
        return dict(row)

    async def wait(self, event):
        await asyncio.wait_for(event.wait(), 5)

    async def test_new_user_starts_while_another_users_large_delivery_is_blocked(self):
        started = {7: asyncio.Event(), 8: asyncio.Event()}
        release = asyncio.Event()
        async def execute(row):
            started[row['owner']].set()
            if row['owner'] == 7:
                await release.wait()
            self.app.delivery_state(row['id'], 'complete')
        self.app.execute_delivery = execute
        self.loop = asyncio.create_task(self.app.delivery_loop())
        await self.enqueue(7)
        await self.wait(started[7])
        await self.enqueue(8)
        await self.wait(started[8])
        self.assertFalse(release.is_set())

    async def test_parallel_work_is_bounded(self):
        self.app.delivery_concurrency = lambda: 2
        started = {uid: asyncio.Event() for uid in (7, 8, 9)}
        release = {uid: asyncio.Event() for uid in (7, 8, 9)}
        async def execute(row):
            owner = row['owner']
            started[owner].set()
            await release[owner].wait()
            self.app.delivery_state(row['id'], 'complete')
        self.app.execute_delivery = execute
        for uid in started:
            await self.enqueue(uid)
        self.loop = asyncio.create_task(self.app.delivery_loop())
        await self.wait(started[7]); await self.wait(started[8])
        self.assertFalse(started[9].is_set())
        release[7].set()
        await self.wait(started[9])

    async def test_same_owner_backlog_remains_serial_and_recovers_on_completion(self):
        first = await self.enqueue(7)
        progress = self.app.store.start_view(7, 'job')
        with self.app.store.db:
            self.app.store.db.execute('INSERT INTO deliveries(id,owner,job,origin,state,plan) VALUES(?,?,?,?,?,?)',
                                      (progress.id, 7, 'job', 2, 'queued', first['plan']))
        first_started, second_started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def execute(row):
            if row['id'] == first['id']:
                first_started.set()
                await release.wait()
            else:
                second_started.set()
            self.app.delivery_state(row['id'], 'complete')
        self.app.execute_delivery = execute
        self.loop = asyncio.create_task(self.app.delivery_loop())
        await self.wait(first_started)
        self.assertFalse(second_started.is_set())
        self.assertEqual(self.app.delivery(progress.id)['state'], 'queued')
        release.set()
        await self.wait(second_started)

    async def test_shutdown_keeps_in_flight_media_uncertain_and_collects_children(self):
        entered = asyncio.Event()
        async def send(**kwargs):
            entered.set()
            await asyncio.Event().wait()
        self.bot.send_document.side_effect = send
        row = await self.enqueue(7)
        self.loop = asyncio.create_task(self.app.delivery_loop())
        await self.wait(entered)
        self.loop.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.loop
        saved = self.app.delivery(row['id'])
        self.assertEqual(saved['state'], 'uncertain')
        self.assertEqual(json.loads(saved['pending'])['kind'], 'media')
        self.assertEqual(self.app.store.view(row['id'],7).received_count(json.loads(row['plan'])), 0)

    async def test_shutdown_during_budget_wait_is_safe_to_resume(self):
        entered = asyncio.Event()
        async def budget(owner, intent):
            if intent['kind'] == 'media':
                entered.set()
                await asyncio.Event().wait()
        self.app.wait_delivery_budget.side_effect = budget
        row = await self.enqueue(7)
        self.loop = asyncio.create_task(self.app.delivery_loop())
        await self.wait(entered)
        self.loop.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.loop
        saved = self.app.delivery(row['id'])
        self.assertEqual(saved['state'], 'queued')
        self.assertFalse(saved['pending'])
        self.bot.send_document.assert_not_awaited()

    async def test_rate_limited_user_does_not_block_another_users_delivery(self):
        limited, finished = asyncio.Event(), asyncio.Event()
        async def send(**kwargs):
            if kwargs['chat_id'] == 7:
                limited.set()
                raise RetryAfter(60)
        async def message(chat_id, text, **kwargs):
            if chat_id == 8 and '文件夹内容发送完成' in text:
                finished.set()
        self.bot.send_document.side_effect = send
        self.bot.send_message.side_effect = message
        row = await self.enqueue(7)
        self.loop = asyncio.create_task(self.app.delivery_loop())
        await self.wait(limited)
        await self.enqueue(8)
        await self.wait(finished)
        self.assertEqual(self.app.delivery(row['id'])['state'], 'running')
        self.assertFalse(self.app.delivery(row['id'])['pending'])

    async def test_click_can_enqueue_before_callback_acknowledgement_finishes(self):
        from bridge import Bridge
        queued, release = asyncio.Event(), asyncio.Event()
        async def acknowledge():
            await release.wait()
        async def enqueue(*args):
            queued.set()
            return True
        self.app.queue_whole_folder = enqueue
        query = NS(data='bridge_view:job:1',answer=acknowledge,message=NS(message_id=33))
        update = NS(callback_query=query,effective_chat=NS(type='private',id=7),effective_user=NS(id=7))
        async def invoke():
            with self.assertRaises(ApplicationHandlerStop):
                await Bridge.catalog_callback(self.app,update,NS(bot=self.bot))
        task = asyncio.create_task(invoke())
        try:
            await self.wait(queued)
            self.assertFalse(task.done())
        finally:
            release.set()
            await task

    async def test_opening_a_folder_keeps_its_originating_catalog_page(self):
        from bridge import Bridge
        self.app.show_folder_card = AsyncMock()
        self.app.dismiss_catalog = AsyncMock(return_value=True)
        message = NS(message_id=88,text='📁 文件夹列表\n\n共 120 个文件夹（第 7/12 页）',reply_markup=None)
        query = NS(data='bridge_open:job:1',answer=AsyncMock(),message=message)
        update = NS(callback_query=query,effective_chat=NS(type='private',id=7),effective_user=NS(id=7))
        with self.assertRaises(ApplicationHandlerStop):
            await Bridge.catalog_callback(self.app,update,NS(bot=self.bot))
        self.assertEqual(self.app.show_folder_card.await_args.kwargs['return_to'],'bridge_catalog:7')


class DeliveryPacingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 0.0
        self.waits = []
        async def sleep(delay):
            self.waits.append(delay)
            self.now += delay
        self.pacer = DeliveryPacer(clock=lambda: self.now, sleep=sleep)

    async def test_network_time_counts_toward_batch_interval_and_footer_has_no_tail_delay(self):
        await self.pacer.acquire(7, dict(kind='media',items=[{}]*10))
        self.now += .8
        await self.pacer.acquire(7, dict(kind='media',items=[{}]*10))
        self.assertAlmostEqual(self.waits[0], .2)
        await self.pacer.acquire(7, dict(kind='footer'))
        self.assertEqual(len(self.waits), 1)

    async def test_album_cost_is_charged_per_media_across_users(self):
        await self.pacer.acquire(7, dict(kind='media',items=[{}]*10))
        await self.pacer.acquire(8, dict(kind='media',items=[{}]*10))
        self.assertEqual(self.waits, [])
        await self.pacer.acquire(9, dict(kind='media',items=[{}]*10))
        self.assertEqual(self.waits, [1.0])
