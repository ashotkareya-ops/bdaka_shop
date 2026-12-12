import time
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery


class CallbackThrottlingMiddleware(BaseMiddleware):
    """Drop a repeated tap on the same button within a short window.

    Stops double-clicks on "Pay" from creating two orders/invoices. Different
    buttons are never delayed, so normal navigation stays instant.
    """

    def __init__(self, window: float = 1.2):
        self.window = window
        self._last: dict[tuple[int, str], float] = {}

    async def __call__(self, handler: Callable[[CallbackQuery, dict], Awaitable[Any]],
                       event: CallbackQuery, data: dict) -> Any:
        now = time.monotonic()
        key = (event.from_user.id, event.data or "")
        last = self._last.get(key)
        if last is not None and now - last < self.window:
            await event.answer()
            return None
        self._last[key] = now
        if len(self._last) > 5000:  # keep memory bounded
            self._last = {k: t for k, t in self._last.items() if now - t < self.window}
        return await handler(event, data)
