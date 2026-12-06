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
import threading
import time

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


def release(reason: str, *, libc: ctypes.CDLL | None = None) -> dict[str, float] | None:
    """Collect garbage and return freed memory to the machine. Returns what was held before and
    after (MB), or None where the platform cannot do it. Never raises."""
    libc = libc or _allocator()
    if libc is None:
        return None
    before = held_mb()
    started = time.perf_counter()
    try:
        gc.collect()
        libc.malloc_trim(0)
    except Exception:  # noqa: BLE001 - housekeeping must never take the process down
        return None
    after = held_mb()
    result = {
        "held_before_mb": round(before or 0.0, 1),
        "held_after_mb": round(after or 0.0, 1),
        "took_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    in_use = _in_use_mb(libc)
    if in_use is not None:
        result["in_use_mb"] = round(in_use, 1)
    logger.info("memory_released", reason=reason, **result)
    return result


def due(held: float | None, floor: float | None, since: float, *, every: float, growth: float) -> bool:
    """Is a release worth doing: the process has grown by ``growth`` MB over what it held right
    after the last release, and ``every`` seconds have passed since."""
    if every <= 0 or held is None:
        return False
    return since >= every and (floor is None or held - floor >= growth)


def release_every(stop: threading.Event) -> None:
    """Look once a minute; release when ``due``. Ends when ``stop`` is set."""
    every, growth = _seconds(), _growth_mb()
    libc = _allocator()
    if every <= 0 or libc is None:
        logger.info("memory_release_off", supported=libc is not None, seconds=every)
        return
    floor: float | None = held_mb()
    last = time.monotonic()
    while not stop.wait(60):
        try:
            if due(held_mb(), floor, time.monotonic() - last, every=every, growth=growth):
                result = release("grown", libc=libc)
                floor = result["held_after_mb"] if result else held_mb()
                last = time.monotonic()
        except Exception:
            logger.warning("memory_release_failed", exc_info=True)
            last = time.monotonic()


def start(stop: threading.Event) -> threading.Thread:
    thread = threading.Thread(target=release_every, args=(stop,), name="memory-release", daemon=True)
    thread.start()
    return thread


__all__ = ["due", "held_mb", "release", "release_every", "start"]
