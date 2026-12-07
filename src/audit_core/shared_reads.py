"""One read shared for a short while, instead of the same read for each person and each booking.

Product owner 3 Dec 2026 (hosting cost): "we need to do some caching.. every time fetching the
data from DB for each login is not going to help". Measured on the live database that morning,
in the first hour of the day:

- the upload summary every tracker, My Work and My Day reads (uc03_p2_upload_kind.upload_days)
  was worked out from scratch for each screen of each person: 1.7 s and 3.7 GB of pages a call,
  a fifth of all the database time the application used;
- the minimum booking amount of the Project was read 5,841 times, once per booking checked, and
  the list of live Projects 4,903 times, once per look for work.

``shared(key, compute)`` gives the answer worked out within the last SHARED_READ_SECONDS (60 by
default) when there is one, and works it out once when there is not -- people asking at the
same moment wait for that one read rather than each starting their own. What is shared is the
same for everyone who may ask under that key (the key carries the Project and whatever else
the answer depends on); the cost is that a figure can be up to that many seconds old.

It lives in this process: the API and each worker keep their own. Nothing is shared when
SHARED_READ_SECONDS is 0 (the test suite: a test changes a value and reads it again at once).
"""
from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Hashable

_MAX_ENTRIES = 512
_lock = threading.Lock()
_entries: dict[Hashable, tuple[float, object]] = {}
_in_flight: dict[Hashable, threading.Lock] = {}


def shared_seconds() -> float:
    try:
        return float(os.environ.get("SHARED_READ_SECONDS", "60"))
    except ValueError:
        return 60.0


def shared[T](key: Hashable, compute: Callable[[], T], *, seconds: float | None = None) -> T:
    """The answer under ``key`` if one was worked out in the last ``seconds``; else ``compute()``
    once, kept for that long. The caller must not change what it is given (copy it first)."""
    keep = shared_seconds() if seconds is None else seconds
    if keep <= 0:
        return compute()
    with _lock:
        held = _entries.get(key)
        if held is not None and held[0] > time.monotonic():
            return held[1]  # type: ignore[return-value]
        flight = _in_flight.setdefault(key, threading.Lock())
    with flight:
        with _lock:
            held = _entries.get(key)
            if held is not None and held[0] > time.monotonic():
                return held[1]  # type: ignore[return-value]
        value = compute()  # an error is the caller's: nothing is kept, the next caller reads again
        with _lock:
            now = time.monotonic()
            # What has run out is dropped at every store, not only when the table is full: an
            # answer kept for 60 seconds was otherwise held until 512 others had been stored,
            # for hours on a key nobody asked again (7 Dec 2026: the API's memory climbed all
            # day; a read kept per person and per date range is exactly such a key).
            for old in [k for k, (until, _) in _entries.items() if until <= now]:
                del _entries[old]
            _entries[key] = (now + keep, value)
            _in_flight.pop(key, None)
            while len(_entries) > _MAX_ENTRIES:
                del _entries[min(_entries, key=lambda k: _entries[k][0])]
        return value


def forget(prefix: Hashable | None = None) -> None:
    """Drop what is held: everything, or the keys that are ``prefix`` or tuples starting with it
    (after a change made in this process that must show at once)."""
    with _lock:
        if prefix is None:
            _entries.clear()
            return
        for key in [k for k in _entries if k == prefix or (isinstance(k, tuple) and k and k[0] == prefix)]:
            del _entries[key]


__all__ = ["forget", "shared", "shared_seconds"]
