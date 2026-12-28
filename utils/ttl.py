import time


class TTLSet:
    """A tiny set of ids whose members expire on their own.

    Used for "the bot is waiting for this user to type an amount" flags, so a user
    who wandered off never gets their next unrelated message swallowed.
    """

    def __init__(self, ttl_seconds: float = 180.0):
        self.ttl = ttl_seconds
        self._items: dict[int, float] = {}

    def add(self, key: int) -> None:
        now = time.monotonic()
        self.discard(key)
        while self._items:
            oldest = next(iter(self._items))
            if self._items[oldest] > now:
                break
            self.discard(oldest)
        self._items[key] = now + self.ttl

    def discard(self, key: int) -> None:
        self._items.pop(key, None)

    def __contains__(self, key: int) -> bool:
        expiry = self._items.get(key)
        if expiry is None:
            return False
        if expiry < time.monotonic():
            self._items.pop(key, None)
            return False
        return True
