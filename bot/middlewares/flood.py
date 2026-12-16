import time
from collections import deque
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import Message

from config.settings import settings


class MessageFloodMiddleware(BaseMiddleware):
    """Silently ignore a user who sends more than `limit` messages within `window` seconds.

    Admins and Telegram payment confirmations are never throttled: dropping a
    successful_payment message would lose a paid order.
    """

    def __init__(self, limit: int = 8, window: float = 10.0):
        self.limit = limit
        self.window = window
        self._hits: dict[int, deque] = {}

    async def __call__(self, handler: Callable[[Message, dict], Awaitable[Any]],
                       event: Message, data: dict) -> Any:
        user = event.from_user
        if user is None or event.successful_payment or user.id in settings.admins:
            return await handler(event, data)
        now = time.monotonic()
        hits = self._hits.setdefault(user.id, deque())
        while hits and now - hits[0] > self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return None
        hits.append(now)
        if len(self._hits) > 5000:  # bound memory
            self._hits = {uid: q for uid, q in self._hits.items() if q and now - q[-1] <= self.window}
        return await handler(event, data)
