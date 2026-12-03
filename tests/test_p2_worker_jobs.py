"""One-off worker jobs as rows, so starting one never restarts the worker
(restart review 2026-10-27). Real Postgres."""
from __future__ import annotations

from p2_support import database_engine
from sqlalchemy import text

from audit_core import uc03_p2_worker as worker
from audit_core.db import set_platform_super_admin_context


def _jobs(engine, *rows):
    with engine.begin() as c:
        set_platform_super_admin_context(c)
        c.execute(text("DELETE FROM auditcore.p2_worker_jobs"))
        for kind, tag in rows:
            c.execute(text("INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports) "
                           "VALUES (:k, :t, ARRAY['receipts_failing_detail'])"), {"k": kind, "t": tag})


def _status(engine):
    with engine.begin() as c:
        set_platform_super_admin_context(c)
        return dict(c.execute(text("SELECT job_kind, status FROM auditcore.p2_worker_jobs")).all())


def test_pending_jobs_are_claimed_once_and_run(monkeypatch):
    engine = database_engine()
    ran = []
    real = worker._one_shot_target

    def fake(kind, engine_, tag, reports):
        if kind == "STATEMENT_REREAD":
            return (lambda *a: ran.append((kind, tag, reports))), ()
        return real(kind, engine_, tag, reports)

    monkeypatch.setattr(worker, "_one_shot_target", fake)
    try:
        _jobs(engine, ("STATEMENT_REREAD", "statement-1027-dry"), ("NO_SUCH_JOB", "x"))
        claimed = worker.claim_worker_jobs(engine)
        assert {j["job_kind"] for j in claimed} == {"STATEMENT_REREAD", "NO_SUCH_JOB"}
        assert worker.claim_worker_jobs(engine) == []  # a job is taken once
        for job in claimed:
            worker._run_job(engine, job)
        assert ran == [("STATEMENT_REREAD", "statement-1027-dry", ["receipts_failing_detail"])]
        assert _status(engine) == {"STATEMENT_REREAD": "DONE", "NO_SUCH_JOB": "FAILED"}
    finally:
        with engine.begin() as c:
            set_platform_super_admin_context(c)
            c.execute(text("DELETE FROM auditcore.p2_worker_jobs"))
        engine.dispose()


def test_a_job_whose_worker_stopped_is_taken_again_or_closed():
    """2026-11-14: a deploy restarted the worker while a PC's drop was being placed; the row
    stayed RUNNING for ever. A stopped heartbeat now gives a resumable job (a drop, a settle, a
    Drive run) back to PENDING, up to three attempts; any other job is closed as interrupted."""
    engine = database_engine()
    try:
        _jobs(engine, ("BULK_UPLOAD", "t:drop"), ("BOOKING_REBUILD", "t:x-commit"), ("DRIVE_RUN", "t:alive"))
        with engine.begin() as c:
            set_platform_super_admin_context(c)
            c.execute(text("UPDATE auditcore.p2_worker_jobs SET status='RUNNING', attempts=1, worker_id='gone:1', "
                           "started_at_utc=now()-interval '20 minutes', heartbeat_at_utc=now()-interval '10 minutes' "
                           "WHERE tag IN ('t:drop','t:x-commit')"))
            c.execute(text("UPDATE auditcore.p2_worker_jobs SET status='RUNNING', attempts=1, worker_id='here:1', "
                           "started_at_utc=now()-interval '20 minutes', heartbeat_at_utc=now() WHERE tag='t:alive'"))
        assert worker.reclaim_stalled_jobs(engine) == {"resumed": 1, "closed": 1}
        assert _status(engine) == {"BULK_UPLOAD": "PENDING", "BOOKING_REBUILD": "FAILED", "DRIVE_RUN": "RUNNING"}
        # Out of attempts: closed too, never taken a fourth time.
        with engine.begin() as c:
            set_platform_super_admin_context(c)
            c.execute(text("UPDATE auditcore.p2_worker_jobs SET status='RUNNING', attempts=3, "
                           "started_at_utc=now()-interval '20 minutes', heartbeat_at_utc=now()-interval '10 minutes' "
                           "WHERE tag='t:drop'"))
        assert worker.reclaim_stalled_jobs(engine) == {"resumed": 0, "closed": 1}
        # Past its time limit with a live heartbeat: still running, left to finish -- two copies
        # side by side would have the second submit the bulk the first is filling (2026-11-20).
        with engine.begin() as c:
            set_platform_super_admin_context(c)
            c.execute(text("UPDATE auditcore.p2_worker_jobs SET started_at_utc=now()-interval '2 hours' "
                           "WHERE tag='t:alive'"))
        assert worker.reclaim_stalled_jobs(engine) == {"resumed": 0, "closed": 0}
        assert _status(engine)["DRIVE_RUN"] == "RUNNING"
        # Past the hard limit while still beating: hung, taken again.
        with engine.begin() as c:
            set_platform_super_admin_context(c)
            c.execute(text("UPDATE auditcore.p2_worker_jobs SET started_at_utc=now()-interval '7 hours' "
                           "WHERE tag='t:alive'"))
        assert worker.reclaim_stalled_jobs(engine) == {"resumed": 1, "closed": 0}
        claimed = worker.claim_worker_jobs(engine)
        assert [j["job_kind"] for j in claimed] == ["DRIVE_RUN"]
    finally:
        with engine.begin() as c:
            set_platform_super_admin_context(c)
            c.execute(text("DELETE FROM auditcore.p2_worker_jobs"))
        engine.dispose()


# ── one kind and label runs once at a time (2 Dec 2026) ──


def _mark(engine, sql, **params):
    with engine.begin() as c:
        set_platform_super_admin_context(c)
        c.execute(text(sql), params)


def _add(engine, kind, tag, *, minutes_ago=0):
    _mark(engine, "INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, requested_at_utc) "
                  "VALUES (:k, :t, now() - make_interval(mins => :m))", k=kind, t=tag, m=minutes_ago)


def _by_status(engine, tag):
    with engine.begin() as c:
        set_platform_super_admin_context(c)
        return sorted(c.execute(text("SELECT status FROM auditcore.p2_worker_jobs WHERE tag = :t"),
                                {"t": tag}).scalars().all())


def test_a_settle_asked_for_while_one_runs_waits_until_that_one_has_finished():
    """Found live 2 Dec 2026: a drop's settle was asked for again while it ran, the other
    worker took the new request and both settled the same drop side by side -- each carried
    the same pages and deleted the same read booking, and one of them failed at the last step."""
    engine = database_engine()
    try:
        _jobs(engine, ("BULK_SETTLE", "t:drop-1"))
        first = worker.claim_worker_jobs(engine)
        assert [(j["job_kind"], j["tag"]) for j in first] == [("BULK_SETTLE", "t:drop-1")]
        # A booking of the drop finishes its checks and asks for the settle again; another
        # drop's settle and another kind of job with the same label are asked for too.
        _add(engine, "BULK_SETTLE", "t:drop-1")
        _add(engine, "BULK_SETTLE", "t:drop-2")
        _add(engine, "BULK_UPLOAD", "t:drop-1")
        second = worker.claim_worker_jobs(engine)
        assert sorted((j["job_kind"], j["tag"]) for j in second) == [
            ("BULK_SETTLE", "t:drop-2"), ("BULK_UPLOAD", "t:drop-1")]
        assert _by_status(engine, "t:drop-1").count("PENDING") == 1
        assert worker.claim_worker_jobs(engine) == []  # still running: still waiting
        # The running settle finishes: the waiting one is taken at the next look.
        _mark(engine, "UPDATE auditcore.p2_worker_jobs SET status='DONE', finished_at_utc=now() "
                      "WHERE job_id = CAST(:id AS uuid)", id=str(first[0]["job_id"]))
        third = worker.claim_worker_jobs(engine)
        assert [(j["job_kind"], j["tag"]) for j in third] == [("BULK_SETTLE", "t:drop-1")]
    finally:
        _mark(engine, "DELETE FROM auditcore.p2_worker_jobs")
        engine.dispose()


def test_of_several_waiting_for_one_label_one_is_taken_and_the_oldest_first():
    engine = database_engine()
    try:
        _mark(engine, "DELETE FROM auditcore.p2_worker_jobs")
        _add(engine, "RULES_RERUN", "t:label", minutes_ago=5)
        _add(engine, "RULES_RERUN", "t:label", minutes_ago=1)
        _add(engine, "RULES_RERUN", "t:other")
        with engine.begin() as c:
            set_platform_super_admin_context(c)
            oldest = str(c.execute(text("SELECT job_id FROM auditcore.p2_worker_jobs WHERE tag='t:label' "
                                        "ORDER BY requested_at_utc LIMIT 1")).scalar_one())
        claimed = worker.claim_worker_jobs(engine)
        assert sorted(j["tag"] for j in claimed) == ["t:label", "t:other"]
        assert oldest in {str(j["job_id"]) for j in claimed}
        assert _by_status(engine, "t:label") == ["PENDING", "RUNNING"]
    finally:
        _mark(engine, "DELETE FROM auditcore.p2_worker_jobs")
        engine.dispose()


def test_a_copy_whose_worker_stopped_does_not_hold_the_waiting_one_back():
    """A run whose heartbeat has stopped (a restart) is not running: the waiting request is
    not kept waiting behind it."""
    engine = database_engine()
    try:
        _jobs(engine, ("BULK_SETTLE", "t:drop-9"))
        assert len(worker.claim_worker_jobs(engine)) == 1
        _mark(engine, "UPDATE auditcore.p2_worker_jobs SET worker_id='gone:1', "
                      "started_at_utc=now()-interval '20 minutes', heartbeat_at_utc=now()-interval '10 minutes'")
        _add(engine, "BULK_SETTLE", "t:drop-9")
        claimed = worker.claim_worker_jobs(engine)
        assert [(j["job_kind"], j["tag"]) for j in claimed] == [("BULK_SETTLE", "t:drop-9")]
    finally:
        _mark(engine, "DELETE FROM auditcore.p2_worker_jobs")
        engine.dispose()


# ── a one-off job started by its variable: once per label, on one worker (2 Dec 2026) ──

def _rows(engine):
    with engine.begin() as c:
        set_platform_super_admin_context(c)
        return [dict(r) for r in c.execute(text(
            "SELECT job_kind, tag, status, requested_by, detail FROM auditcore.p2_worker_jobs "
            "ORDER BY requested_at_utc, started_at_utc")).mappings().all()]


def _clear(engine):
    with engine.begin() as c:
        set_platform_super_admin_context(c)
        c.execute(text("DELETE FROM auditcore.p2_worker_jobs"))
    engine.dispose()


def test_a_job_started_by_its_variable_runs_once_per_label(monkeypatch):
    # Found live: two dry runs left set on the worker (the account statement rebuild and the
    # statement re-read) ran after every deploy on both workers, about 37 minutes each time.
    engine = database_engine()
    ran = []
    monkeypatch.setattr(worker, "_one_shot_target",
                        lambda kind, engine_, tag, reports: ((lambda *a: ran.append((kind, tag)) or {"journeys": 3}), ()))
    try:
        _jobs(engine)
        assert worker.run_one_shot_once(engine, "ACCOUNT_STATEMENT", "t:statement-dry") == "DONE"
        # the next start of the worker, and the other replica: not again
        assert worker.run_one_shot_once(engine, "ACCOUNT_STATEMENT", "t:statement-dry") == "ALREADY_DONE"
        assert worker.run_one_shot_once(engine, "ACCOUNT_STATEMENT", "t:statement-dry") == "ALREADY_DONE"
        assert ran == [("ACCOUNT_STATEMENT", "t:statement-dry")]
        # what it returned is kept on its row, like a job asked for from the Jobs page
        assert _rows(engine) == [{"job_kind": "ACCOUNT_STATEMENT", "tag": "t:statement-dry", "status": "DONE",
                                  "requested_by": "worker-variable", "detail": '{"journeys": 3}'}]
        # a new label is a new run; another job under the same label is its own
        assert worker.run_one_shot_once(engine, "ACCOUNT_STATEMENT", "t:statement-commit") == "DONE"
        assert worker.run_one_shot_once(engine, "STATEMENT_REREAD", "t:statement-dry") == "DONE"
        assert len(ran) == 3
    finally:
        _clear(engine)


def test_while_one_worker_runs_it_the_other_leaves_it_alone_and_an_interrupted_run_starts_again(monkeypatch):
    engine = database_engine()
    ran = []
    monkeypatch.setattr(worker, "_one_shot_target",
                        lambda kind, engine_, tag, reports: ((lambda *a: ran.append(tag)), ()))
    try:
        _jobs(engine)
        assert worker.claim_one_shot(engine, "ACCOUNT_STATEMENT", "t:x")[0] == "CLAIMED"  # the first worker
        assert worker.run_one_shot_once(engine, "ACCOUNT_STATEMENT", "t:x", look_again=False) == "RUNNING_ELSEWHERE"
        assert ran == []
        # the first worker is replaced by a deploy part-way: its heartbeat stops, the row is closed
        # as interrupted, and the next start runs the job (as it did before)
        with engine.begin() as c:
            set_platform_super_admin_context(c)
            c.execute(text("UPDATE auditcore.p2_worker_jobs SET started_at_utc=now()-interval '20 minutes', "
                           "heartbeat_at_utc=now()-interval '10 minutes'"))
        assert worker.reclaim_stalled_jobs(engine) == {"resumed": 0, "closed": 1}
        assert worker.run_one_shot_once(engine, "ACCOUNT_STATEMENT", "t:x") == "DONE"
        assert ran == ["t:x"]
        assert [r["status"] for r in _rows(engine)] == ["FAILED", "DONE"]
        # even before the reclaim ran: a stopped heartbeat is not "running"
        with engine.begin() as c:
            set_platform_super_admin_context(c)
            c.execute(text("DELETE FROM auditcore.p2_worker_jobs"))
            c.execute(text("INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, status, started_at_utc, heartbeat_at_utc) "
                           "VALUES ('ACCOUNT_STATEMENT', 't:y', 'RUNNING', now()-interval '20 minutes', "
                           "now()-interval '10 minutes')"))
        assert worker.run_one_shot_once(engine, "ACCOUNT_STATEMENT", "t:y") == "DONE"
    finally:
        _clear(engine)


def test_a_run_that_fails_is_not_done_and_is_tried_at_the_next_start(monkeypatch):
    engine = database_engine()
    calls = []

    def target(*_a):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("storage unreachable")

    monkeypatch.setattr(worker, "_one_shot_target", lambda kind, engine_, tag, reports: (target, ()))
    try:
        _jobs(engine)
        assert worker.run_one_shot_once(engine, "PAGE_RESEND", "t:resend-commit") == "FAILED"
        assert worker.run_one_shot_once(engine, "PAGE_RESEND", "t:resend-commit") == "DONE"
        assert worker.run_one_shot_once(engine, "PAGE_RESEND", "t:resend-commit") == "ALREADY_DONE"
        assert len(calls) == 2
        assert [r["status"] for r in _rows(engine)] == ["FAILED", "DONE"]
    finally:
        _clear(engine)


def test_the_master_reload_and_the_sku_run_keep_their_own_record(monkeypatch):
    # They record a label per Project themselves and are meant to be started again under the
    # same label (a Project a commit run rolled back is loaded at the next start).
    engine = database_engine()
    ran = []
    monkeypatch.setattr(worker, "_one_shot_target",
                        lambda kind, engine_, tag, reports: ((lambda *a: ran.append(kind)), ()))
    try:
        _jobs(engine)
        for _ in range(2):
            assert worker.run_one_shot_once(engine, "MASTER_RELOAD", "t:december-commit") == "RAN"
            assert worker.run_one_shot_once(engine, "SKU_RUN", "t:unresolved-1") == "RAN"
        assert ran == ["MASTER_RELOAD", "SKU_RUN"] * 2
        assert _rows(engine) == []
    finally:
        _clear(engine)


class _Waits:
    """Stands in for the worker's stop event: each wait is a moment in which something happens."""

    def __init__(self, *happenings):
        self.happenings = list(happenings)
        self.waited: list[float] = []

    def wait(self, seconds):
        self.waited.append(seconds)
        if not self.happenings:
            return True  # the worker is stopping
        self.happenings.pop(0)()
        return False


def test_a_run_cut_short_moments_ago_is_taken_up_once_it_is_known_to_be_gone(monkeypatch):
    # Found live 2 Dec 2026: the replica running the account statement job restarted 24 minutes
    # into it; three seconds later its new start found the old row still "running" and left the
    # job alone, and nothing ran it until the next start.
    engine = database_engine()
    ran = []
    monkeypatch.setattr(worker, "_one_shot_target",
                        lambda kind, engine_, tag, reports: ((lambda *a: ran.append(tag)), ()))

    def heartbeat_goes_stale():
        with engine.begin() as c:
            set_platform_super_admin_context(c)
            c.execute(text("UPDATE auditcore.p2_worker_jobs SET heartbeat_at_utc=now()-interval '10 minutes' "
                           "WHERE status='RUNNING'"))

    waits = _Waits(lambda: None, heartbeat_goes_stale)  # still beating at the first look, gone at the second
    monkeypatch.setattr(worker, "_stopping", waits)
    try:
        _jobs(engine)
        assert worker.claim_one_shot(engine, "ACCOUNT_STATEMENT", "t:x")[0] == "CLAIMED"  # the run that was cut short
        assert worker.run_one_shot_once(engine, "ACCOUNT_STATEMENT", "t:x") == "DONE"
        assert ran == ["t:x"]
        assert waits.waited == [worker._ONE_SHOT_LOOK_AGAIN_SECONDS] * 2
    finally:
        _clear(engine)


def test_with_the_other_worker_really_running_it_the_look_ends_when_that_run_is_done(monkeypatch):
    engine = database_engine()
    ran = []
    monkeypatch.setattr(worker, "_one_shot_target",
                        lambda kind, engine_, tag, reports: ((lambda *a: ran.append(tag)), ()))

    def the_other_worker_finishes():
        with engine.begin() as c:
            set_platform_super_admin_context(c)
            c.execute(text("UPDATE auditcore.p2_worker_jobs SET status='DONE', finished_at_utc=now()"))

    monkeypatch.setattr(worker, "_stopping", _Waits(the_other_worker_finishes))
    try:
        _jobs(engine)
        assert worker.claim_one_shot(engine, "ACCOUNT_STATEMENT", "t:x")[0] == "CLAIMED"
        assert worker.run_one_shot_once(engine, "ACCOUNT_STATEMENT", "t:x") == "ALREADY_DONE"
        assert ran == []
        # and a worker that is stopping does not wait
        _jobs(engine)
        monkeypatch.setattr(worker, "_stopping", _Waits())
        assert worker.claim_one_shot(engine, "ACCOUNT_STATEMENT", "t:y")[0] == "CLAIMED"
        assert worker.run_one_shot_once(engine, "ACCOUNT_STATEMENT", "t:y") == "RUNNING_ELSEWHERE"
    finally:
        _clear(engine)
