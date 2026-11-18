"""In-process event bus feeding the dashboard's Server-Sent Events stream.

`publish()` is safe to call from worker threads: events are handed to the
asyncio loop with `call_soon_threadsafe`. Everything published here is also
persisted in SQLite by the caller, so the dashboard can rebuild state after a
restart — the bus only carries live notifications.
"""
from __future__ import annotations

import asyncio
import json
import threading
from typing import Any


class EventBus:
    def __init__(self, max_queue: int = 1000):
        self._subscribers: set[asyncio.Queue] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()
        self._max_queue = max_queue

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=self._max_queue)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def _deliver(self, payload: str) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:  # slow client: drop oldest
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except Exception:
                    pass

    def publish(self, event_type: str, **data: Any) -> None:
        payload = json.dumps({"type": event_type, **data}, default=str)
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._deliver(payload)
        else:
            try:
                loop.call_soon_threadsafe(self._deliver, payload)
            except RuntimeError:
                pass


bus = EventBus()
