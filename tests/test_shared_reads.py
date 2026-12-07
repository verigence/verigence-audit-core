"""One read shared for a short while (audit_core.shared_reads, product owner 3 Dec 2026)."""

import threading
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from audit_core import shared_reads
from audit_core.shared_reads import forget, shared


@pytest.fixture(autouse=True)
def _clean():
    forget()
    yield
    forget()


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


def _counted(value):
    calls = []

    def compute():
        calls.append(1)
        return value() if callable(value) else value

    return calls, compute


def test_the_suite_shares_nothing_unless_a_test_turns_it_on() -> None:
    calls, compute = _counted("answer")
    assert shared("k", compute) == "answer" and shared("k", compute) == "answer"
    assert len(calls) == 2  # tests/conftest.py: SHARED_READ_SECONDS=0


def test_a_second_ask_within_the_minute_is_answered_from_the_first(monkeypatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(shared_reads.time, "monotonic", clock.monotonic)
    monkeypatch.setenv("SHARED_READ_SECONDS", "60")
    calls, compute = _counted(lambda: ["row"])
    first = shared(("summary", "project-1"), compute)
    clock.now += 59
    assert shared(("summary", "project-1"), compute) is first
    assert len(calls) == 1
    clock.now += 2  # past the minute: read again
    assert shared(("summary", "project-1"), compute) == ["row"]
    assert len(calls) == 2


def test_another_project_or_person_gets_its_own_answer(monkeypatch) -> None:
    monkeypatch.setenv("SHARED_READ_SECONDS", "60")
    assert shared(("summary", "project-1", None), lambda: "one") == "one"
    assert shared(("summary", "project-2", None), lambda: "two") == "two"
    assert shared(("summary", "project-1", "pc-7"), lambda: "hers") == "hers"
    assert shared(("summary", "project-1", None), lambda: "never read") == "one"


def test_people_asking_at_the_same_moment_wait_for_one_read(monkeypatch) -> None:
    monkeypatch.setenv("SHARED_READ_SECONDS", "60")
    started, release, calls, answers = threading.Event(), threading.Event(), [], []

    def slow():
        calls.append(1)
        started.set()
        release.wait(5)
        return "read once"

    threads = [threading.Thread(target=lambda: answers.append(shared("busy", slow))) for _ in range(6)]
    for thread in threads:
        thread.start()
    assert started.wait(5)
    release.set()
    for thread in threads:
        thread.join(5)
    assert answers == ["read once"] * 6 and len(calls) == 1


def test_a_read_that_fails_is_not_kept(monkeypatch) -> None:
    monkeypatch.setenv("SHARED_READ_SECONDS", "60")

    def broken():
        raise RuntimeError("database away")

    with pytest.raises(RuntimeError):
        shared("k", broken)
    assert shared("k", lambda: "back") == "back"


def test_forget_drops_one_kind_or_everything(monkeypatch) -> None:
    monkeypatch.setenv("SHARED_READ_SECONDS", "60")
    shared(("amount", "p1"), lambda: 1)
    shared(("other", "p1"), lambda: 2)
    forget("amount")
    assert shared(("amount", "p1"), lambda: 10) == 10
    assert shared(("other", "p1"), lambda: 20) == 2
    forget()
    assert shared(("other", "p1"), lambda: 20) == 20


def test_it_does_not_grow_without_end(monkeypatch) -> None:
    monkeypatch.setenv("SHARED_READ_SECONDS", "60")
    for n in range(shared_reads._MAX_ENTRIES + 50):
        shared(("k", n), lambda: "value")
    assert len(shared_reads._entries) <= shared_reads._MAX_ENTRIES


class _Result:
    def __init__(self, rows, scalar=None):
        self._rows, self._scalar = rows, scalar

    def mappings(self):
        return self

    def all(self):
        return self._rows

    def __iter__(self):
        return iter(self._rows)

    def scalar_one_or_none(self):
        return self._scalar


class _Connection:
    def __init__(self, rows=(), scalar=None):
        self.rows, self.scalar, self.statements = list(rows), scalar, 0

    def execute(self, *_args, **_kwargs):
        self.statements += 1
        return _Result(self.rows, self.scalar)


def test_the_upload_summary_is_read_once_for_everyone_asking_for_the_same_days(monkeypatch) -> None:
    """Found live 3 Dec 2026: My Day's upload duty, the Project Tracker and the team screens
    each read the Project's every upload for themselves -- 1.7 s and 3.7 GB of pages a call."""
    from audit_core.uc03_p2_upload_kind import upload_days

    monkeypatch.setenv("SHARED_READ_SECONDS", "60")
    connection = _Connection([{"journey_id": "j1", "person": "pc-1", "kind": "booking", "files": 2}])
    window = {"tenant_id": "p1", "start": datetime(2026, 12, 1, tzinfo=UTC), "end": datetime(2026, 12, 4, tzinfo=UTC),
              "tz": "Asia/Kolkata"}
    first = upload_days(connection, **window)
    again = upload_days(_Connection([{"journey_id": "never read"}]), **window)
    assert again == first and connection.statements == 1
    # Each caller has its own copy: one changing its rows does not change another's.
    first[0]["files"] = 99
    assert upload_days(connection, **window)[0]["files"] == 2
    # One person's own uploads, another Project and other days are their own reads.
    upload_days(connection, **window, actor_id="pc-1")
    upload_days(connection, **{**window, "tenant_id": "p2"})
    upload_days(connection, **{**window, "end": datetime(2026, 12, 5, tzinfo=UTC)})
    assert connection.statements == 4


def test_the_peoples_names_are_read_once_a_minute_not_once_per_screen(monkeypatch) -> None:
    """Found live 3 Dec 2026: 4,068 reads in under five hours, each going through every Journey,
    gate pass and task of the Project for the names on them (71 MB of pages a read)."""
    from audit_core.task_manager import known_names

    monkeypatch.setenv("SHARED_READ_SECONDS", "60")
    connection = _Connection([{"actor_id": "pc-1", "display_name": "Asha", "rank": 2},
                              {"actor_id": "pc-1", "display_name": "Asha Rani Das", "rank": 0},
                              {"actor_id": "tl-1", "display_name": " Bikash ", "rank": 1}])
    first = known_names(connection, tenant_id="p1")
    assert first == {"pc-1": "Asha Rani Das", "tl-1": "Bikash"}
    assert known_names(_Connection([{"actor_id": "x", "display_name": "never read", "rank": 0}]), tenant_id="p1") == first
    assert connection.statements == 1
    # Each caller has its own copy, and another Project its own read.
    first["pc-1"] = "changed by a caller"
    assert known_names(connection, tenant_id="p1")["pc-1"] == "Asha Rani Das"
    known_names(connection, tenant_id="p2")
    assert connection.statements == 2


def test_the_minimum_booking_amount_is_read_once_a_minute_not_once_per_booking(monkeypatch) -> None:
    from audit_core.uc03_booking_confirmation_rules import _minimum_booking_amount

    monkeypatch.setenv("SHARED_READ_SECONDS", "60")
    connection = _Connection(scalar="21000")
    for _ in range(50):
        assert _minimum_booking_amount(connection, tenant_id="p1") == Decimal(21000)
    assert connection.statements == 1
    assert _minimum_booking_amount(_Connection(scalar="11000"), tenant_id="p2") == Decimal(11000)


def test_the_worker_reads_the_live_projects_once_a_minute(monkeypatch) -> None:
    import audit_core.uc03_p2_worker as worker

    monkeypatch.setenv("SHARED_READ_SECONDS", "60")
    reads = []
    monkeypatch.setattr(worker, "_active_tenants", lambda engine: reads.append(1) or ["p1", "p2", "p3"])
    monkeypatch.setattr(worker, "_maybe_sweep", lambda engine, tenant_id: None)
    looked: list[str] = []
    monkeypatch.setattr(worker, "_claim_for_tenant", lambda engine, tenant_id, limit: looked.append(tenant_id) or [])
    for _ in range(20):
        assert worker._claim_free_slots(object(), 4) == []
    assert len(reads) == 1
    assert sorted(set(looked)) == ["p1", "p2", "p3"] and len(looked) == 60  # every Project, every look


def test_an_answer_that_has_run_out_is_dropped_at_the_next_store_not_kept_for_hours(monkeypatch) -> None:
    """7 Dec 2026: an answer kept for 60 seconds stayed in memory until 512 others had been
    stored, for hours on a key nobody asked again (a read kept per person and date range)."""
    clock = _Clock()
    monkeypatch.setattr(shared_reads.time, "monotonic", clock.monotonic)
    monkeypatch.setenv("SHARED_READ_SECONDS", "60")
    for person in range(5):
        shared(("summary", "project-1", person), lambda: ["row"] * 1000)
    assert len(shared_reads._entries) == 5
    clock.now += 61
    shared(("summary", "project-1", "someone else"), lambda: ["row"])
    assert list(shared_reads._entries) == [("summary", "project-1", "someone else")]


def test_an_answer_still_within_its_minute_is_kept_when_another_is_stored(monkeypatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(shared_reads.time, "monotonic", clock.monotonic)
    monkeypatch.setenv("SHARED_READ_SECONDS", "60")
    calls, compute = _counted(lambda: ["row"])
    shared("a", compute)
    clock.now += 30
    shared("b", lambda: ["other"])
    assert shared("a", compute) == ["row"] and len(calls) == 1
