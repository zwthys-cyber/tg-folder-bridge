"""Prepare public two-image cards serially using one private staging message."""
import asyncio
import fcntl
import json
import os
import re
import sqlite3
import time
from itertools import islice
from pathlib import Path

from dotenv import dotenv_values
from telegram import Bot, InputMediaPhoto
from telegram.error import RetryAfter, BadRequest
from core import Store
from folder_cover import image_sources, image_cover, horizontal_image_cover


def pair(items):
    return tuple(x['file_id'] for x in islice(image_sources(items), 2))


def queue(store, retry):
    counts = dict(store.db.execute('SELECT job,count(*) FROM view_sessions GROUP BY job'))
    rows = store.catalog()
    def number(job):
        match = re.search(r'(\d+)\s*$', job.get('title') or '')
        return int(match[1]) if match else 0
    rows.sort(key=number, reverse=True)
    newest = {row['id'] for row in rows[:20]}
    rows.sort(key=lambda j: (j['id'] in newest, counts.get(j['id'], 0)), reverse=True)
    for job in rows:
        key = job['id']
        if retry.get(key, 0) > time.time():
            continue
        items = store.files(key)
        ids = pair(items)
        if len(ids) == 2 and not store.cached_preview_pair(key, *ids):
            yield job, items, ids


def available():
    for line in Path('/proc/meminfo').read_text().splitlines():
        if line.startswith('MemAvailable:'):
            return int(line.split()[1]) >= 800 * 1024
    return False


async def warm(store, bot, owner, state, save, limit):
    retry = state.setdefault('retry', {})
    done = 0
    if state.get('until', 0) > time.time():
        return
    if state.get('sending'):
        raise RuntimeError('Unconfirmed staging message, check relay chat')
    async def remove():
        if state.get('mid'):
            try:
                await bot.delete_message(owner, state['mid'])
            except BadRequest as exc:
                if 'message to delete not found' not in str(exc).lower():
                    raise
            state.pop('mid')
            save()
    await remove()
    try:
        for job, items, ids in queue(store, retry):
            if not available() or done >= limit:
                break
            key = job['id']
            try:
                cached = store.cached_covers(key)
                covers = []
                for item in islice(image_sources(items), 2):
                    source = item['file_id']
                    photo = cached.get(source) or await image_cover(bot, [item])
                    covers.append((source, photo))
                data = await horizontal_image_cover(bot, covers)
                if store.cached_preview_pair(key, *ids):
                    continue
                if 'mid' not in state:
                    state['sending'] = True
                    save()
                    reply = await bot.send_photo(owner, data, disable_notification=True,
                                                 caption='目录预览缓存中，本批结束后自动清理')
                    state['mid'] = reply.message_id
                    state.pop('sending')
                    save()
                else:
                    reply = await bot.edit_message_media(chat_id=owner, message_id=state['mid'],
                        media=InputMediaPhoto(data, caption='目录预览缓存中，本批结束后自动清理'))
                if pair(store.files(key)) == ids and not store.cached_preview_pair(key, *ids):
                    store.cache_preview_pair(key, *ids, reply.photo[-1].file_id)
                    done += 1
                    retry.pop(key, None)
                    state['last_success'] = time.time()
                    save()
                    print('prepared', done, flush=True)
                del data, covers
            except RetryAfter:
                state.pop('sending', None)
                raise
            except Exception as exc:
                if isinstance(exc, BadRequest):
                    state.pop('sending', None)
                retry[key] = time.time() + 21600
                save()
                print('deferred', type(exc).__name__, flush=True)
                if state.get('sending') or isinstance(exc, BadRequest) or len(retry) >= 100:
                    break
            if done >= limit:
                break
            await asyncio.sleep(4)
    finally:
        await remove()


async def main():
    os.umask(0o077)
    config = dotenv_values('.env')
    root = Path(config['DATA_DIR'])
    owner = int(config['RELAY_USER_ID'])
    if owner not in {int(x) for x in config['OWNER_IDS'].split(',') if x.strip()}:
        raise ValueError('Invalid staging owner')
    with (root/'preview-warm.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = root/'preview-warm.json'
        state = json.loads(path.read_text()) if path.exists() else {}
        def save():
            tmp = path.with_suffix('.tmp')
            tmp.write_text(json.dumps(state))
            tmp.replace(path)
        store = Store.__new__(Store)
        store.db = sqlite3.connect(root/'index.sqlite3', timeout=10)
        store.db.row_factory = sqlite3.Row
        try:
            async with Bot(config['BOT_TOKEN']) as bot:
                await warm(store, bot, owner, state, save, int(os.getenv('PREVIEW_LIMIT', '40')))
        except RetryAfter as exc:
            delay = exc.retry_after
            state['until'] = time.time() + (delay.total_seconds() if hasattr(delay,'total_seconds') else delay) + 2
            save()
        finally:
            store.db.close()


if __name__ == '__main__':
    asyncio.run(main())
