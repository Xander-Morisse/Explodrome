import time
from collections import OrderedDict


class Cache:
    """Keeps the most recently used values in memory for a limited time."""

    def __init__(self, max_entries: int, seconds: float):
        self._max = max_entries
        self._seconds = seconds
        self._entries: OrderedDict = OrderedDict()

    def get(self, key, default=None):
        entry = self._entries.get(key)
        if entry is None:
            return default
        expires, value = entry
        if expires < time.monotonic():
            del self._entries[key]
            return default
        self._entries.move_to_end(key)
        return value

    def put(self, key, value) -> None:
        self._entries[key] = (time.monotonic() + self._seconds, value)
        self._entries.move_to_end(key)
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)
