"""Bound retrieval bursts without adding a fixed delay after successful sends."""
import asyncio
from collections import deque
import time


class DeliveryPacer:
    def __init__(self, *, clock=time.monotonic, sleep=asyncio.sleep,
                 messages_per_second=25, media_interval=1.0):
        self.clock, self.sleep = clock, sleep
        self.limit, self.interval = messages_per_second, media_interval
        self.history = deque()
        self.next_media = {}
        self.lock = asyncio.Lock()

    async def acquire(self, owner, intent):
        media = intent['kind'] == 'media'
        cost = len(intent['items']) if media else 1
        if not 1 <= cost <= self.limit:
            raise ValueError('Invalid delivery batch cost')
        while True:
            async with self.lock:
                now = self.clock()
                while self.history and self.history[0][0] <= now - 1:
                    self.history.popleft()
                self.next_media = {uid: at for uid, at in self.next_media.items() if at > now}
                delay = max(0.0, self.next_media.get(owner, now) - now) if media else 0.0
                total = sum(weight for _, weight in self.history)
                if total + cost > self.limit:
                    for at, weight in self.history:
                        total -= weight
                        if total + cost <= self.limit:
                            delay = max(delay, at + 1 - now)
                            break
                if delay <= 0:
                    self.history.append((now, cost))
                    if media:
                        self.next_media[owner] = now + self.interval
                    return
            # A chat waiting for its next batch never holds a global lock.
            await self.sleep(delay)
