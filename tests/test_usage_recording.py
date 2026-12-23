"""Time on Verigence recorded and counted right (product owner 2026-12-23: "you are not able to capture some
people usage"). Real Postgres through the HTTP routes, except the pure rules."""
from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from conftest import delete_tenant_data
from fastapi.testclient import TestClient
from p2_support import AllowAllAuthorization, create_p2_journey, database_engine
from sqlalchemy import text

from audit_core import sleep_window
from audit_core.db import set_tenant_context
from audit_core.dependencies import (
    HumanAdminRequest,
    get_human_principal,
    require_super_admin_request,
)
from audit_core.engagement_reports import build_engagement, person_day, recording_gaps
from audit_core.main import app
from audit_core.security import HumanPrincipal
from audit_core.security_authorization import get_security_authorization_client
from audit_core.security_integration import SecurityAdminContext
from audit_core.task_manager import ist_today
from audit_core.uc03_p2_object_keys import IST
from audit_core.usage_minutes import OUTSIDE_PROJECT, active_minutes_by_day, day_usage


def _states(**runs: tuple[int, int]) -> str:
    out = ["."] * 1440
    for state, (first, last) in runs.items():
        out[first:last] = [state] * (last - first)
    return "".join(out)


def test_each_real_minute_counts_once_whatever_the_devices() -> None:
    office = {"client_kind": "WEB", "active_seconds": 7200, "minute_states": _states(A=(600, 720))}
    app_too = {"client_kind": "ANDROID", "active_seconds": 3600, "minute_states": _states(A=(630, 690))}
    both = day_usage([office, app_too])
    assert both["activeMinutes"] == 120  # was 180
    assert both["activeMinutesBySource"] == {"WEB": 120, "ANDROID": 60}
    assert both["hourlyActiveMinutes"][10:12] == [60, 60]
    # A day from before the minute record keeps its counters.
    old = day_usage([{"client_kind": "WEB", "active_seconds": 3000, "idle_seconds": 600}, app_too])
    assert (old["activeMinutes"], old["idleMinutes"]) == (110, 10)


def test_sessions_of_two_devices_at_once_are_one_stretch() -> None:
    def span(a: str, b: str) -> dict[str, str]:
        return {"start": f"2026-12-22T{a}:00+00:00", "end": f"2026-12-22T{b}:00+00:00"}
    rows = [{"sessions": [span("11:06", "11:15"), span("14:00", "14:10")]}, {"sessions": [span("11:08", "11:37")]}]
    assert [(s.hour, e.minute) for s, e in day_usage(rows)["sessions"]] == [(11, 37), (14, 10)]


def test_a_day_whose_time_cannot_be_right_is_named() -> None:
    day = date(2026, 12, 22)
    work = {"filesUploaded": 3, "journeysStarted": 0, "taskActions": 0, "tasksCompleted": 0, "reviewsDone": 0,
            "tasksClosed": 0}
    cells = {"none": {day: {**work, "activeMinutes": 0}}, "stopped": {day: {**work, "activeMinutes": 90}},
             "fine": {day: {**work, "activeMinutes": 90}}, "away": {day: {**dict.fromkeys(work, 0), "activeMinutes": 0}}}
    minutes = {("none", day): [700], ("stopped", day): [700, 1000], ("fine", day): [700]}
    detail = {(who, day): {"lastActive": "12:00"} for who in ("stopped", "fine")}
    assert recording_gaps(cells, minutes, detail) == {
        "none": [{"day": "2026-12-22", "kind": "NO_TIME", "lastActive": None, "lastWork": "11:40"}],
        "stopped": [{"day": "2026-12-22", "kind": "STOPPED_EARLY", "lastActive": "12:00", "lastWork": "16:40"}]}


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(sleep_window, "WINDOW", None)
    engine = database_engine()
    journey = create_p2_journey(engine, prefix="usage")
    outsider = f"usage-out-{uuid4().hex[:8]}"
    acting = {"subject": journey.actor_id}
    app.dependency_overrides[get_human_principal] = lambda: HumanPrincipal(subject=acting["subject"])
    app.dependency_overrides[get_security_authorization_client] = lambda: AllowAllAuthorization()
    app.dependency_overrides[require_super_admin_request] = lambda: HumanAdminRequest(
        user_id="super-admin-1", bearer_token="t",
        admin_context=SecurityAdminContext(user_id="super-admin-1", is_super_admin=True, admin_scopes=()))
    try:
        yield SimpleNamespace(engine=engine, tenant=journey.tenant_id, pc=journey.actor_id, outsider=outsider,
                              acting=acting, client=TestClient(app, raise_server_exceptions=False))
    finally:
        app.dependency_overrides.clear()
        delete_tenant_data(engine, journey.tenant_id)
        with engine.begin() as c:
            set_tenant_context(c, OUTSIDE_PROJECT)
            c.execute(text("DELETE FROM auditcore.p2_user_activity_daily WHERE tenant_id = :t AND actor_id = :a"),
                      {"t": OUTSIDE_PROJECT, "a": outsider})


def _send(s, day: date, states: str, *, visits: list[tuple[int, str]] = (), url: str | None = None, **more) -> dict:
    at = datetime.combine(day, time(0), IST).astimezone(UTC)
    got = s.client.post(url or f"/p2/v1/tenants/{s.tenant}/activity", json={
        "date": day.isoformat(), "clientKind": "WEB", "minuteStates": states,
        "activeSeconds": 60 * sum(states.count(c) for c in "AK"), "idleSeconds": 60 * states.count("I"),
        "backgroundSeconds": 0,
        "visits": [{"at": (at + timedelta(minutes=m)).isoformat(), "screen": name} for m, name in visits], **more})
    assert got.status_code == 202, got.text
    return got.json()


def test_sends_with_only_the_new_screens_and_two_computers_add_up(setup) -> None:
    s, day = setup, ist_today() - timedelta(days=3)  # a laptop shut since then
    assert _send(s, day, _states(A=(600, 720)), visits=[(600, "Tasks"), (610, "Dashboard")])["recorded"]
    # The same computer later sends only what is new; a second computer in the evening is the same kind of client.
    _send(s, day, _states(A=(600, 720)), visits=[(700, "Tasks")])
    _send(s, day, _states(A=(1080, 1170), I=(1170, 1180)), visits=[(1080, "Dashboard")])
    with s.engine.begin() as c:
        set_tenant_context(c, s.tenant)
        one = person_day(c, tenant_id=s.tenant, actor_id=s.pc, day=day)
        assert active_minutes_by_day(c, tenant_id=s.tenant, first=day, last=day) == [
            {"actor": s.pc, "day": day, "n": 210}]
        stored = c.execute(text("SELECT active_seconds FROM auditcore.p2_user_activity_daily WHERE tenant_id = :t "
                                "AND actor_id = :a"), {"t": s.tenant, "a": s.pc}).scalar_one()
        report = build_engagement(c, tenant_id=s.tenant, start_day=day, end_day=day)
    assert (one["activeMinutes"], one["idleMinutes"], len(one["screens"])) == (210, 10, 4)  # was 120
    assert stored == 210 * 60
    assert next(p for p in report["people"] if p["actorId"] == s.pc)["totals"]["activeMinutes"] == 210
    assert _send(s, ist_today() - timedelta(days=8), _states(A=(600, 610)))["recorded"] is False


def test_a_person_with_no_assignment_or_no_project_is_recorded_too(setup) -> None:
    s, day = setup, ist_today() - timedelta(days=1)
    s.acting["subject"] = s.outsider
    assert _send(s, day, _states(A=(600, 630)), displayName="No Role")["recorded"] is True
    assert _send(s, day, _states(A=(700, 745)), url="/p2/v1/me/activity", displayName="No Role",
                 visits=[(700, "Hr › Attendance")])["recorded"] is True

    def seen(tenant: str) -> dict:
        got = s.client.get(f"/v1/admin/tenants/{tenant}/task-manager/engagement",
                           params={"from": day.isoformat(), "to": day.isoformat()})
        assert got.status_code == 200, got.text
        return next(p for p in got.json()["people"] if p["actorId"] == s.outsider)

    assert seen(s.tenant)["totals"]["activeMinutes"] == 30 and seen(s.tenant)["activeInProject"] is False
    assert seen(OUTSIDE_PROJECT)["totals"]["activeMinutes"] == 45
    one = s.client.get(f"/v1/admin/tenants/{OUTSIDE_PROJECT}/task-manager/engagement/person-day",
                       params={"actorId": s.outsider, "day": day.isoformat()}).json()
    assert one["minutesByScreen"] == [{"screen": "Hr › Attendance", "activeMinutes": 45}]
    # It opens nothing else of the Task Manager.
    assert s.client.get(f"/v1/admin/tenants/{OUTSIDE_PROJECT}/task-manager/tasks").status_code == 404
