"""Memory the process has finished with is handed back to the machine.

Hosting cost, 6 Dec 2026 (product owner: "when you will look into it"). Measured that day on
the two running copies of the worker, hour by hour: each starts near 0.2 GB, climbs with page
work (0.42 to 0.75 GB in the evening run of 5 Dec) and never comes down again. Both sat at
0.67 and 0.79 GB through the whole night of 5 Dec with nothing to do, and fell to 0.2 GB only
when a deploy restarted them. Memory is billed by the GB for every minute it is held.

The cause, reproduced on this stack (Python 3.12, pypdf, ten threads splitting PDFs): when the
work is over Python has freed the memory, but the C allocator keeps the freed pages for the
process instead of returning them. After such a burst Python held 7 MB in use while the process
still held 3.3 GB; one ``malloc_trim`` call returned it in about 0.1 s.

``release_every`` runs in its own thread: when the process has grown since it last looked, it
collects garbage and asks the allocator to return what is free. It only ever returns memory
nothing is using, so no work is affected. Each time it logs what the process held before and
after and what is still in use, so a real leak (memory still in use, not merely kept) would
show in the same lines. On a platform without glibc's ``malloc_trim`` it does nothing.
"""
from __future__ import annotations

import ctypes
import gc
import os
import re
import sys
import threading
import time
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


def _seconds() -> float:
    try:
        return float(os.environ.get("MEMORY_RELEASE_SECONDS", "300"))
    except ValueError:
        return 300.0


def _growth_mb() -> float:
    try:
        return float(os.environ.get("MEMORY_RELEASE_GROWTH_MB", "50"))
    except ValueError:
        return 50.0


def _look_seconds() -> float:
    try:
        return float(os.environ.get("MEMORY_LOOK_SECONDS", "1800"))
    except ValueError:
        return 1800.0


def held_mb() -> float | None:
    """What the process holds now (resident memory), in MB; None where it cannot be read."""
    try:
        with open("/proc/self/status", encoding="ascii") as status:
            for line in status:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


class _MallInfo2(ctypes.Structure):
    _fields_ = [(name, ctypes.c_size_t) for name in (
        "arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks", "fsmblks", "uordblks", "fordblks", "keepcost")]


def _allocator() -> ctypes.CDLL | None:
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim  # noqa: B018 - glibc only: absent elsewhere
    except (OSError, AttributeError):
        return None
    return libc


def _in_use_mb(libc: ctypes.CDLL) -> float | None:
    """What the main heap still has in use, in MB (not what it merely keeps); None if unknown."""
    try:
        libc.mallinfo2.restype = _MallInfo2
        info = libc.mallinfo2()
    except (AttributeError, OSError):
        return None
    return (info.uordblks + info.hblkhd) / 1e6


def _heap_totals(libc: ctypes.CDLL) -> dict[str, float]:
    """What the C allocator holds across all its arenas, from its own report (``malloc_info``):
    how many arenas, how much it has taken from the machine, how much of that is free but kept,
    and how much is mapped apart. Empty where the report cannot be had.

    Added 7 Dec 2026: after a full working day a release returned 0.9 GB in all, yet each copy
    of the worker still ended the day at 0.5 GB while the main arena had 60 MB in use. The main
    arena is one of many; this says where the rest is: in use in the other arenas, free but
    scattered, or outside the C allocator altogether (Python's own small-object arenas).
    """
    path = f"/tmp/malloc-info-{os.getpid()}.xml"
    try:
        libc.fopen.restype = ctypes.c_void_p
        libc.fopen.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
        libc.fclose.argtypes = [ctypes.c_void_p]
        libc.malloc_info.argtypes = [ctypes.c_int, ctypes.c_void_p]
        handle = libc.fopen(path.encode(), b"w")
        if not handle:
            return {}
        try:
            libc.malloc_info(0, handle)
        finally:
            libc.fclose(handle)
        with open(path, encoding="ascii", errors="replace") as report:
            text = report.read()
        os.remove(path)
    except (AttributeError, OSError):
        return {}
    return heap_totals_from(text)


def heap_totals_from(report: str) -> dict[str, float]:
    """The totals at the end of a ``malloc_info`` report, in MB."""
    arenas = report.count("<heap nr=")
    tail = report.rsplit("</heap>", 1)[-1]

    def size(pattern: str) -> float | None:
        found = re.search(pattern, tail)
        return int(found.group(1)) / 1e6 if found else None

    taken = size(r'<system type="current" size="(\d+)"')
    fast = size(r'<total type="fast" count="\d+" size="(\d+)"')
    rest = size(r'<total type="rest" count="\d+" size="(\d+)"')
    mapped = size(r'<total type="mmap" count="\d+" size="(\d+)"')
    if taken is None:
        return {}
    free = (fast or 0.0) + (rest or 0.0)
    return {
        "arenas": float(arenas),
        "c_taken_mb": round(taken, 1),
        "c_free_kept_mb": round(free, 1),
        "c_in_use_mb": round(taken - free, 1),
        "c_mapped_mb": round(mapped or 0.0, 1),
    }


def release(reason: str, *, libc: ctypes.CDLL | None = None, collect: bool = True) -> dict[str, float] | None:
    """Collect garbage and return freed memory to the machine. Returns what was held before and
    after (MB), or None where the platform cannot do it. Never raises."""
    libc = libc or _allocator()
    if libc is None:
        return None
    before = held_mb()
    started = time.perf_counter()
    try:
        if collect:
            gc.collect()  # holds the interpreter: where requests are served it is left out
        collected = time.perf_counter()
        libc.malloc_trim(0)  # a C call: other threads carry on meanwhile
    except Exception:  # noqa: BLE001 - housekeeping must never take the process down
        return None
    ended = time.perf_counter()
    after = held_mb()
    result = {
        "held_before_mb": round(before or 0.0, 1),
        "held_after_mb": round(after or 0.0, 1),
        "took_ms": round((ended - started) * 1000, 1),
        "gc_ms": round((collected - started) * 1000, 1),
        "trim_ms": round((ended - collected) * 1000, 1),
    }
    in_use = _in_use_mb(libc)
    if in_use is not None:
        result["in_use_mb"] = round(in_use, 1)
    result.update(_heap_totals(libc))
    result["python_blocks"] = float(sys.getallocatedblocks())
    result["threads"] = float(threading.active_count())
    logger.info("memory_released", reason=reason, **result)
    return result


def due(held: float | None, floor: float | None, since: float, *, every: float, growth: float) -> bool:
    """Is a release worth doing: the process has grown by ``growth`` MB over what it held right
    after the last release, and ``every`` seconds have passed since."""
    if every <= 0 or held is None:
        return False
    return since >= every and (floor is None or held - floor >= growth)


_M_ARENA_MAX = -8  # glibc malloc.h


def limit_arenas(libc: ctypes.CDLL | None = None) -> bool:
    """Keep the C allocator to MEMORY_ARENAS arenas (2 unless set; 0 leaves it alone). Call
    once, at the start of the process, before the threads that do the work exist.

    7 Dec 2026, after a full working day with releases on: each release returned memory (0.9 GB
    in all on the worker), yet each copy still ended the day at 0.5 GB with about 60 MB in use
    in the main arena, and the API at 0.58 GB with 91 MB. By default the allocator gives the
    threads their own arenas (ten work threads here, up to a hundred request threads in the
    API), and what is freed inside those is not returned by a trim. Reproduced: the same burst
    of PDF splitting in ten threads, then a trim, left the process at 632 MB with the default
    arenas and at 55 MB with two. Fewer arenas means threads share them; Python takes one lock
    for most of its work already, so that costs nothing that can be measured here.
    """
    try:
        wanted = int(os.environ.get("MEMORY_ARENAS", "2"))
    except ValueError:
        wanted = 2
    if wanted <= 0:
        return False
    libc = libc or _allocator()
    if libc is None:
        return False
    try:
        done = bool(libc.mallopt(_M_ARENA_MAX, wanted))
    except Exception:  # noqa: BLE001 - housekeeping must never take the process down
        return False
    logger.info("memory_arenas_limited", arenas=wanted, accepted=done)
    return done


# ---- caches kept for one job, emptied when the job is long over (9 Dec 2026) ----
#
# Product owner, 9 Dec 2026 ("apply 5"). The API's memory steps up once in the day and stays
# up: on 8 Dec it held 1.40 million Python objects at 11:00 and 2.06 million at noon, and still
# did at midnight. The step is one upload: a DMS report at 11:41 compared its rows' customer
# names with the Journeys', and uc03_p2_names keeps every comparison (up to 262,144 pairs) so
# that the same pair is not worked out twice within the upload. Nothing let go of them after.
#
# A cache registered here is emptied when it holds more than MEMORY_IDLE_CACHE_ENTRIES answers
# and nobody has asked it anything for MEMORY_IDLE_CACHE_SECONDS. It fills again, exactly as it
# does after a restart, the next time it is needed; while it is in use it is never touched.
_idle_caches: list[Any] = []
_idle_seen: dict[int, tuple[int, float]] = {}


def _idle_cache_seconds() -> float:
    try:
        return float(os.environ.get("MEMORY_IDLE_CACHE_SECONDS", "600"))
    except ValueError:
        return 600.0


def _idle_cache_entries() -> int:
    try:
        return int(os.environ.get("MEMORY_IDLE_CACHE_ENTRIES", "20000"))
    except ValueError:
        return 20000


def empty_when_idle(*caches: Any) -> None:
    """Register functions wrapped by ``functools.lru_cache`` to be emptied once idle."""
    for cache in caches:
        if cache not in _idle_caches:
            _idle_caches.append(cache)


def empty_idle_caches(now: float | None = None) -> int:
    """Empty each registered cache that is large and has not been asked anything for the idle
    time; returns how many answers were let go. Called once a minute by ``release_every``."""
    now = time.monotonic() if now is None else now
    idle, large = _idle_cache_seconds(), _idle_cache_entries()
    if idle <= 0:
        return 0
    dropped = 0
    for cache in _idle_caches:
        info = cache.cache_info()
        uses = int(info.hits) + int(info.misses)
        seen = _idle_seen.get(id(cache))
        if seen is None or seen[0] != uses:
            _idle_seen[id(cache)] = (uses, now)  # asked since the last look: in use
            continue
        if int(info.currsize) > large and now - seen[1] >= idle:
            cache.cache_clear()
            _idle_seen[id(cache)] = (0, now)  # cache_clear zeroes its counters too
            dropped += int(info.currsize)
            logger.info("memory_idle_cache_emptied", cache=getattr(cache, "__name__", "cache"),
                        entries=int(info.currsize), idle_seconds=round(now - seen[1]))
    return dropped


def release_every(stop: threading.Event, collect: bool = True) -> None:
    """Look once a minute; release when ``due``, and at least every MEMORY_LOOK_SECONDS so the
    figures are logged through a slow day too. Ends when ``stop`` is set."""
    every, growth, look = _seconds(), _growth_mb(), _look_seconds()
    libc = _allocator()
    if every <= 0 or libc is None:
        logger.info("memory_release_off", supported=libc is not None, seconds=every)
        return
    floor: float | None = held_mb()
    last = time.monotonic()
    while not stop.wait(60):
        try:
            emptied = empty_idle_caches() > 0
            since = time.monotonic() - last
            grown = due(held_mb(), floor, since, every=every, growth=growth)
            if emptied or grown or (look > 0 and since >= look):
                result = release("cache" if emptied else "grown" if grown else "look", libc=libc, collect=collect)
                floor = result["held_after_mb"] if result else held_mb()
                last = time.monotonic()
        except Exception:
            logger.warning("memory_release_failed", exc_info=True)
            last = time.monotonic()


def start(stop: threading.Event, *, collect: bool = True) -> threading.Thread:
    """``collect=False`` where requests are served: a full garbage collection holds the
    interpreter (measured 7 Dec on the API: a release took 345-569 ms, nine of eighteen over
    half a second), and the allocator's own return of free memory does not."""
    thread = threading.Thread(target=release_every, args=(stop, collect), name="memory-release", daemon=True)
    thread.start()
    return thread


__all__ = ["due", "heap_totals_from", "held_mb", "limit_arenas", "release", "release_every", "start"]
