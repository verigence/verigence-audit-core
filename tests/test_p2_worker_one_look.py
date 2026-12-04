"""The worker asks once which Projects have work waiting, then claims only there (4 Dec 2026).

Found live that day: the worker asked every live Project for work about once a second, each in
a transaction of its own -- 121,275 looks in six hours at four Projects of which one had work,
and with their wrappers a third of every call the application sent to the database (which is
what Railway bills as egress). The one look (migration 0272) names the Projects with an item
that could be taken now; a Project it does not name has nothing to claim."""
from __future__ import annotations

from uuid import uuid4

import pytest
from conftest import delete_tenant_data
from p2_support import create_p2_journey, database_engine
from sqlalchemy import text

from audit_core import uc03_p2_worker as worker
from audit_core.db import set_tenant_context


@pytest.fixture
def projects(monkeypatch):
    engine = database_engine()
    made = [create_p2_journey(engine, prefix=f"look{n}") for n in range(3)]
    monkeypatch.setattr(worker, "_active_tenants", lambda _engine: [j.tenant_id for j in made])
    monkeypatch.setattr(worker, "_maybe_sweep", lambda *_a, **_k: None)
    monkeypatch.setenv("SHARED_READ_SECONDS", "0")
    try:
        yield engine, made
    finally:
        worker._inflight.clear()
        for j in made:
            delete_tenant_data(engine, j.tenant_id)
        engine.dispose()


def _enqueue(journey, work_type: str = "DOCUMENT_INGEST") -> str:
    key = f"test:{uuid4().hex}"
    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        worker._enqueue(c, tenant_id=journey.tenant_id, journey_id=journey.journey_id, work_type=work_type,
                        work_key=key, payload={}, correlation_id=None)
    return key


def _set(journey, key: str, sql: str) -> None:
    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        c.execute(text(f"UPDATE auditcore.p2_work_queue SET {sql} WHERE tenant_id = :t AND work_key = :k"),
                  {"t": journey.tenant_id, "k": key})


def _ready(engine) -> set[str]:
    return worker._tenants_with_ready_work(engine) or set()


def test_the_look_names_the_projects_with_work_that_could_be_taken_now(projects):
    engine, (a, b, c) = projects
    mine = {a.tenant_id, b.tenant_id, c.tenant_id}
    assert not _ready(engine) & mine                      # nothing queued anywhere
    key = _enqueue(a)
    assert _ready(engine) & mine == {a.tenant_id}         # due and waiting
    _set(a, key, "next_attempt_at_utc = now() + interval '10 minutes'")
    assert not _ready(engine) & mine                      # not before later
    _set(a, key, "work_status = 'RETRY_WAIT', next_attempt_at_utc = now() - interval '1 second'")
    assert _ready(engine) & mine == {a.tenant_id}         # a retry whose wait is over
    _set(a, key, "work_status = 'PROCESSING', lease_token = gen_random_uuid(), "
                 "lease_expires_at_utc = now() + interval '5 minutes'")
    assert not _ready(engine) & mine                      # a worker has it
    _set(a, key, "lease_expires_at_utc = now() - interval '1 second'")
    assert _ready(engine) & mine == {a.tenant_id}         # that worker died: to be taken again
    _set(a, key, "work_status = 'COMPLETED', lease_token = NULL, lease_expires_at_utc = NULL")
    other = _enqueue(b)
    assert _ready(engine) & mine == {b.tenant_id}         # done work is not waiting; another Project's is
    del other


def test_a_project_the_look_does_not_name_has_nothing_to_claim(projects):
    """The look is the claim's own condition without its ordering: whatever the claim would
    take is in a Project the look names."""
    engine, (a, b, c) = projects
    waiting = _enqueue(a)
    later = _enqueue(b)
    _set(b, later, "next_attempt_at_utc = now() + interval '10 minutes'")
    held = _enqueue(c)
    _set(c, held, "work_status = 'CLAIMED', lease_token = gen_random_uuid(), "
                  "lease_expires_at_utc = now() + interval '5 minutes'")
    ready = _ready(engine)
    for journey in (a, b, c):
        claimed = worker._claim_for_tenant(engine, journey.tenant_id, 10)
        if journey.tenant_id not in ready:
            assert claimed == []
        else:
            assert [w.work_key for w in claimed] == [waiting]
    assert ready & {a.tenant_id, b.tenant_id, c.tenant_id} == {a.tenant_id}


def test_the_worker_claims_only_where_the_look_found_work(projects, monkeypatch):
    engine, (_a, b, _c) = projects
    key = _enqueue(b)
    asked: list[str] = []
    real = worker._claim_for_tenant
    monkeypatch.setattr(worker, "_claim_for_tenant",
                        lambda e, tenant_id, limit: asked.append(tenant_id) or real(e, tenant_id, limit))
    claimed = worker._claim_free_slots(engine, 4)
    assert asked == [b.tenant_id] and [w.work_key for w in claimed] == [key]
    # Nothing waiting any more: no Project is asked at all.
    asked.clear()
    assert worker._claim_free_slots(engine, 4) == [] and asked == []
    # No free slot: nothing is asked, not even the look.
    monkeypatch.setattr(worker, "_tenants_with_ready_work", lambda _e: pytest.fail("looked with no slot free"))
    assert worker._claim_free_slots(engine, 0) == []


def test_when_the_look_cannot_be_made_every_project_is_asked_as_before(projects, monkeypatch):
    engine, (a, b, c) = projects
    key = _enqueue(c)
    monkeypatch.setattr(worker, "_READY_WORK_SQL", text("SELECT auditcore.no_such_function()"))
    worker._ready_look_warned.clear()
    assert worker._tenants_with_ready_work(engine) is None
    asked: list[str] = []
    real = worker._claim_for_tenant
    monkeypatch.setattr(worker, "_claim_for_tenant",
                        lambda e, tenant_id, limit: asked.append(tenant_id) or real(e, tenant_id, limit))
    claimed = worker._claim_free_slots(engine, 4)
    assert sorted(asked) == sorted(j.tenant_id for j in (a, b, c)) and [w.work_key for w in claimed] == [key]


def test_the_look_is_one_call_and_answers_the_applications_role_across_projects(projects):
    engine, (a, b, _c) = projects
    _enqueue(a)
    sent: list[str] = []
    from sqlalchemy import event

    @event.listens_for(engine, "before_cursor_execute")
    def count(conn, cursor, statement, parameters, context, executemany):
        sent.append(statement)

    try:
        assert a.tenant_id in (worker._tenants_with_ready_work(engine) or set())
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(sent) == 1 and "p2_tenants_with_ready_work" in sent[0]
    with engine.connect() as connection:
        has_role = connection.execute(text("SELECT 1 FROM pg_roles WHERE rolname = 'audit_core_runtime'")).first()
        if has_role is None:
            pytest.skip("the application's role is not in this database")
        connection.execute(text("SET LOCAL ROLE audit_core_runtime"))
        # In no Project: the queue itself shows this role nothing, the look names the Project.
        assert connection.execute(text("SELECT count(*) FROM auditcore.p2_work_queue")).scalar_one() == 0
        named = set(connection.execute(text("SELECT auditcore.p2_tenants_with_ready_work()")).scalars())
        assert a.tenant_id in named and b.tenant_id not in named
