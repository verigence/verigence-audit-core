"""Memory the work has finished with goes back to the machine (hosting cost, 6 Dec 2026)."""
from __future__ import annotations

import threading

import pytest

from audit_core import memory_release


def test_a_release_is_due_once_the_process_has_grown_and_time_has_passed():
    assert memory_release.due(700.0, 200.0, 301.0, every=300.0, growth=50.0) is True


def test_no_release_while_the_process_has_not_grown():
    assert memory_release.due(230.0, 200.0, 4000.0, every=300.0, growth=50.0) is False


def test_no_release_before_the_time_has_passed():
    assert memory_release.due(900.0, 200.0, 120.0, every=300.0, growth=50.0) is False


def test_no_release_when_it_is_switched_off_or_memory_cannot_be_read():
    assert memory_release.due(900.0, 200.0, 4000.0, every=0.0, growth=50.0) is False
    assert memory_release.due(None, 200.0, 4000.0, every=300.0, growth=50.0) is False


class _Allocator:
    def __init__(self) -> None:
        self.trimmed: list[int] = []

    def malloc_trim(self, pad: int) -> int:
        self.trimmed.append(pad)
        return 1


def test_a_release_asks_the_allocator_to_return_what_is_free_and_says_what_was_held(monkeypatch):
    said: list[dict] = []
    monkeypatch.setattr(memory_release.logger, "info", lambda event, **fields: said.append({"event": event, **fields}))
    held = iter([812.4, 231.0])
    monkeypatch.setattr(memory_release, "held_mb", lambda: next(held))
    allocator = _Allocator()

    result = memory_release.release("grown", libc=allocator)

    assert allocator.trimmed == [0]
    assert result is not None and result["held_before_mb"] == 812.4 and result["held_after_mb"] == 231.0
    assert said[0]["event"] == "memory_released" and said[0]["reason"] == "grown"
    assert said[0]["held_before_mb"] == 812.4 and said[0]["held_after_mb"] == 231.0


def test_where_the_platform_cannot_do_it_nothing_happens(monkeypatch):
    monkeypatch.setattr(memory_release, "_allocator", lambda: None)
    assert memory_release.release("grown") is None


def test_an_allocator_that_fails_never_takes_the_process_down():
    class Broken:
        def malloc_trim(self, pad: int) -> int:
            raise OSError("no")

    assert memory_release.release("grown", libc=Broken()) is None


def test_on_this_machine_a_release_runs_and_reports_real_numbers():
    result = memory_release.release("test")
    if result is None:  # not glibc: nothing to check
        return
    assert result["held_before_mb"] > 0 and result["held_after_mb"] > 0 and result["took_ms"] >= 0


def test_the_thread_ends_at_once_when_switched_off(monkeypatch):
    monkeypatch.setenv("MEMORY_RELEASE_SECONDS", "0")
    stop = threading.Event()
    thread = memory_release.start(stop)
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_the_thread_releases_when_due_and_ends_when_told(monkeypatch):
    released: list[str] = []

    class Stop:
        """A stop flag whose wait returns at once: two looks, then stop."""
        looks = 0

        def wait(self, seconds: float) -> bool:
            Stop.looks += 1
            return Stop.looks > 2

    monkeypatch.setattr(memory_release, "_allocator", lambda: _Allocator())
    monkeypatch.setattr(memory_release, "held_mb", lambda: 500.0)
    monkeypatch.setattr(memory_release, "due", lambda *a, **k: True)
    monkeypatch.setattr(memory_release, "release",
                        lambda reason, libc=None, collect=True: released.append(reason) or {"held_after_mb": 200.0})
    memory_release.release_every(Stop())  # type: ignore[arg-type]
    assert released == ["grown", "grown"]


REPORT = """<malloc version="1">
<heap nr="0">
<total type="fast" count="3" size="240"/>
<total type="rest" count="10" size="9000000"/>
<system type="current" size="50000000"/>
</heap>
<heap nr="1">
<total type="fast" count="0" size="0"/>
<total type="rest" count="40" size="70000000"/>
<system type="current" size="120000000"/>
</heap>
<total type="fast" count="3" size="1000000"/>
<total type="rest" count="50" size="79000000"/>
<total type="mmap" count="2" size="16000000"/>
<system type="current" size="170000000"/>
<system type="max" size="400000000"/>
<aspace type="total" size="170000000"/>
</malloc>
"""


def test_the_allocators_report_is_read_across_all_its_arenas():
    totals = memory_release.heap_totals_from(REPORT)
    assert totals == {"arenas": 2.0, "c_taken_mb": 170.0, "c_free_kept_mb": 80.0, "c_in_use_mb": 90.0,
                      "c_mapped_mb": 16.0}


def test_a_report_that_cannot_be_read_gives_nothing():
    assert memory_release.heap_totals_from("") == {}


def test_a_release_says_how_long_collecting_and_returning_each_took(monkeypatch):
    said: list[dict] = []
    monkeypatch.setattr(memory_release.logger, "info", lambda event, **fields: said.append(fields))
    monkeypatch.setattr(memory_release, "_heap_totals", lambda libc: {"arenas": 3.0, "c_in_use_mb": 90.0})
    result = memory_release.release("look", libc=_Allocator())
    assert result is not None and {"gc_ms", "trim_ms", "took_ms", "python_blocks", "threads"} <= set(result)
    assert said[0]["arenas"] == 3.0 and said[0]["c_in_use_mb"] == 90.0


def test_where_requests_are_served_no_full_collection_is_run(monkeypatch):
    collected: list[int] = []
    monkeypatch.setattr(memory_release.gc, "collect", lambda: collected.append(1))
    monkeypatch.setattr(memory_release, "_heap_totals", lambda libc: {})
    allocator = _Allocator()
    memory_release.release("grown", libc=allocator, collect=False)
    assert collected == [] and allocator.trimmed == [0]
    memory_release.release("grown", libc=allocator, collect=True)
    assert collected == [1]


def test_on_this_machine_the_allocators_own_report_is_read():
    libc = memory_release._allocator()
    if libc is None:  # not glibc
        return
    totals = memory_release._heap_totals(libc)
    assert totals and totals["arenas"] >= 1 and totals["c_taken_mb"] > 0


def test_the_thread_looks_even_when_nothing_has_grown(monkeypatch):
    reasons: list[str] = []

    class Stop:
        looks = 0

        def wait(self, seconds: float) -> bool:
            Stop.looks += 1
            return Stop.looks > 1

    monkeypatch.setenv("MEMORY_LOOK_SECONDS", "0.000001")
    monkeypatch.setattr(memory_release, "_allocator", lambda: _Allocator())
    monkeypatch.setattr(memory_release, "held_mb", lambda: 200.0)
    monkeypatch.setattr(memory_release, "due", lambda *a, **k: False)
    monkeypatch.setattr(memory_release, "release",
                        lambda reason, libc=None, collect=True: reasons.append(reason) or {"held_after_mb": 200.0})
    memory_release.release_every(Stop())  # type: ignore[arg-type]
    assert reasons == ["look"]


class _Tunable(_Allocator):
    def __init__(self) -> None:
        super().__init__()
        self.options: list[tuple[int, int]] = []

    def mallopt(self, option: int, value: int) -> int:
        self.options.append((option, value))
        return 1


def test_the_allocator_is_kept_to_two_arenas_unless_set_otherwise(monkeypatch):
    monkeypatch.delenv("MEMORY_ARENAS", raising=False)
    allocator = _Tunable()
    assert memory_release.limit_arenas(allocator) is True
    assert allocator.options == [(-8, 2)]
    monkeypatch.setenv("MEMORY_ARENAS", "4")
    memory_release.limit_arenas(allocator)
    assert allocator.options[-1] == (-8, 4)


def test_arenas_are_left_alone_when_switched_off_or_unsupported(monkeypatch):
    allocator = _Tunable()
    monkeypatch.setenv("MEMORY_ARENAS", "0")
    assert memory_release.limit_arenas(allocator) is False and allocator.options == []
    monkeypatch.delenv("MEMORY_ARENAS")
    monkeypatch.setattr(memory_release, "_allocator", lambda: None)
    assert memory_release.limit_arenas() is False


def test_an_allocator_that_refuses_the_setting_never_takes_the_process_down():
    class Refuses:
        def mallopt(self, option: int, value: int) -> int:
            raise OSError("no")

    assert memory_release.limit_arenas(Refuses()) is False


# ---- caches emptied once idle (9 Dec 2026) ----

def _cache(entries: int):
    from functools import lru_cache

    @lru_cache(maxsize=1_000_000)
    def answer(n: int) -> int:
        return n * 2

    for n in range(entries):
        answer(n)
    return answer


@pytest.fixture
def idle_caches(monkeypatch):
    monkeypatch.setattr(memory_release, "_idle_caches", [])
    monkeypatch.setattr(memory_release, "_idle_seen", {})
    monkeypatch.setenv("MEMORY_IDLE_CACHE_SECONDS", "600")
    monkeypatch.setenv("MEMORY_IDLE_CACHE_ENTRIES", "100")


def test_a_large_cache_nobody_asks_is_emptied_after_the_idle_time(idle_caches):
    cache = _cache(500)
    memory_release.empty_when_idle(cache)
    assert memory_release.empty_idle_caches(now=0.0) == 0      # first look: only noted
    assert memory_release.empty_idle_caches(now=599.0) == 0    # not idle long enough yet
    assert cache.cache_info().currsize == 500
    assert memory_release.empty_idle_caches(now=600.0) == 500
    assert cache.cache_info().currsize == 0
    assert cache(7) == 14                                      # it fills again when needed
    assert memory_release.empty_idle_caches(now=1300.0) == 0


def test_a_cache_in_use_is_never_touched(idle_caches):
    cache = _cache(500)
    memory_release.empty_when_idle(cache)
    for minute in range(0, 3000, 60):
        cache(minute % 500)                                    # asked once a minute, an answer it has
        assert memory_release.empty_idle_caches(now=float(minute)) == 0
    assert cache.cache_info().currsize == 500
    # ...and from the moment the asking stops, the idle time starts
    assert memory_release.empty_idle_caches(now=3000.0) == 0
    assert memory_release.empty_idle_caches(now=3500.0) == 0
    assert memory_release.empty_idle_caches(now=3600.0) == 500


def test_a_small_cache_is_left_alone_and_zero_idle_time_switches_it_off(idle_caches, monkeypatch):
    small, large = _cache(100), _cache(500)
    memory_release.empty_when_idle(small, large, large)
    assert memory_release._idle_caches == [small, large]       # registered once
    memory_release.empty_idle_caches(now=0.0)
    assert memory_release.empty_idle_caches(now=10_000.0) == 500
    assert small.cache_info().currsize == 100
    monkeypatch.setenv("MEMORY_IDLE_CACHE_SECONDS", "0")
    again = _cache(500)
    memory_release.empty_when_idle(again)
    memory_release.empty_idle_caches(now=20_000.0)
    assert memory_release.empty_idle_caches(now=90_000.0) == 0
    assert again.cache_info().currsize == 500


def test_the_name_comparisons_are_registered():
    from audit_core import uc03_p2_names

    assert uc03_p2_names._same_person in memory_release._idle_caches
    assert uc03_p2_names._sound_key in memory_release._idle_caches
    assert uc03_p2_names.same_person("RASMI RANJAN SAHOO", "RASMIRANJAN SAHU") is True
