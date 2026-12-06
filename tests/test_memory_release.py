"""Memory the work has finished with goes back to the machine (hosting cost, 6 Dec 2026)."""
from __future__ import annotations

import threading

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
                        lambda reason, libc=None: released.append(reason) or {"held_after_mb": 200.0})
    memory_release.release_every(Stop())  # type: ignore[arg-type]
    assert released == ["grown", "grown"]
