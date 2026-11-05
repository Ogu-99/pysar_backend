"""Synchronize access to bounded resource caches.

Each dictionary keeps its most recently accessed entry last. Bookkeeping holds a shared lock because playback and timing
can use the same archive concurrently. Parsing and decoding run outside the lock.
"""

import threading
from typing import TypeVar

_caching = threading.Lock()
_Kept = TypeVar("_Kept")


def _take(cached: dict[int, _Kept], key: int) -> _Kept | None:
    with _caching:
        found = cached.pop(key, None)
        if found is not None:
            cached[key] = found

        return found


def _put(cached: dict[int, _Kept], key: int, kept: _Kept, most: int) -> None:
    with _caching:
        cached[key] = kept
        while len(cached) > most:
            del cached[next(iter(cached))]
