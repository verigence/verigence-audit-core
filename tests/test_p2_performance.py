"""Performance view (product owner 2026-11-13): each person's day against their usual and their peers."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import test_p2_project_tracker as tt
import test_uc03_p2_gate_pass as gate_pass_tests
from p2_support import add_batch_pages
from sqlalchemy import text

from audit_core import uc03_p2_performance as perf
from audit_core.db import set_tenant_context
from audit_core.uc03_p2_object_keys import IST

setup = gate_pass_tests.setup


def _chassis(s, journey) -> None:
    """The vehicle's chassis on a delivery paper of ``journey``: what makes it a delivery
    (product owner 2026-11-21, uc03_delivery_start). A page filed under the delivery of a
    Journey with none is no new delivery (2026-11-26)."""
    document = uuid4()
    tt._exec(s, "INSERT INTO auditcore.evidence (tenant_id, journey_id, customer_id, di_subject_id, di_document_id, "
                "document_type_key, evidence_purpose, process_area, association_status) "
                "SELECT tenant_id, journey_id, customer_id, :subject, :d, 'tax_invoice_dms', 'JOURNEY_DOCUMENT', 'DELIVERY', "
                "'ACTIVE' FROM auditcore.journeys WHERE tenant_id = :t AND journey_id = :j",
             j=str(journey), subject=str(uuid4()), d=str(document))
    tt._exec(s, "INSERT INTO auditcore.journey_document_extracted_fields (tenant_id, journey_id, di_document_id, "
                "field_key, stage_code, source_document_type_key, extracted_value, effective_value) "
                "VALUES (:t, :j, :d, 'chassis_number', 'DELIVERY', 'tax_invoice_dms', CAST(:v AS jsonb), CAST(:v AS jsonb))",
             j=str(journey), d=str(document), v=f'"MA1{uuid4().hex[:14].upper()}"')


def _build(s, actor: str, *, own: bool = False, admin: bool = False, day: date | None = None,
           section: str | None = None):
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        return perf.build_performance(connection, tenant_id=s.journey.tenant_id, actor_id=actor,
                                      day=day or datetime.now(IST).date(), own=own, admin=admin, use_cache=False,
                                      section=section)


def _uploads(s, actor: str, journey: str, files: int, at: datetime | None = None):
    for _ in range(files):
        batch, _rows = add_batch_pages(
            SimpleNamespace(**{**s.journey.__dict__, "journey_id": journey, "actor_id": actor}),
            [("booking_form", "READY")])
        if at is not None:
            tt._exec(s, "UPDATE auditcore.p2_upload_batches SET created_at_utc=:at WHERE tenant_id=:t AND batch_id=:b",
                     at=at, b=batch)


def test_standing_against_the_peer_median():
    assert perf.standing(10, None) is None
    assert perf.standing(10, 10) == "with" and perf.standing(10.5, 10) == "with"
    assert perf.standing(14, 10) == "above" and perf.standing(6, 10) == "below"
    # Fewer rejected pages is better.
    assert perf.standing(1, 6, lower_is_better=True) == "above"
    assert perf.standing(9, 6, lower_is_better=True) == "below"


def test_each_person_against_their_usual_and_their_peers(setup):
    s = setup
    outlet = str(s.journey.outlet_id)
    me = s.journey.actor_id
    others = [f"pc-{uuid4().hex[:6]}" for _ in range(2)]
    for other in others:
        tt._role(s, other, "PC", dealer=s.journey.dealer_id, outlet=s.journey.outlet_id)
    journeys = {a: tt._journey(s, outlet, a) for a in (me, *others)}
    _uploads(s, me, journeys[me], 6)
    _uploads(s, others[0], journeys[others[0]], 2)
    _uploads(s, others[1], journeys[others[1]], 3)
    # Two days ago I uploaded two files: my usual.
    _uploads(s, me, journeys[me], 2, at=datetime.now(UTC) - timedelta(days=2))
    tl = f"tl-{uuid4().hex[:6]}"
    tt._role(s, tl, "TL")
    report = _build(s, tl)
    assert report["own"] is False and len(report["days"]) == perf.DEFAULT_DAYS
    people = {p["actorId"]: p for p in report["people"]}
    assert {me, *others, tl} <= set(people)
    mine = people[me]
    assert mine["today"]["filesUploaded"] == 6 and mine["series"]["filesUploaded"][-1] == 6
    assert mine["series"]["filesUploaded"][-3] == 2
    assert mine["standing"]["filesUploaded"] == "above"            # the median of 6, 2 and 3 is 3
    assert people[others[0]]["standing"]["filesUploaded"] == "below"
    assert people[others[1]]["standing"]["filesUploaded"] == "with"
    assert report["peers"]["PC"]["median"]["filesUploaded"] == 3 and report["peers"]["PC"]["activeToday"] == 3
    assert mine["usual"]["filesUploaded"] is not None and mine["usual"]["filesUploaded"] < 6
    # Someone who did nothing today is not ranked against the others.
    assert people[tl]["activeToday"] is False and people[tl]["standing"]["tasksClosed"] is None
    # Cash register is named, not set up yet.
    assert report["plannedDuties"] == [{"title": "Cash register", "frequency": "DAILY"}]


def test_a_pc_reads_their_own_row_and_an_unnamed_peer_median(setup):
    s = setup
    other = f"pc-{uuid4().hex[:6]}"
    tt._role(s, other, "PC", dealer=s.journey.dealer_id, outlet=s.journey.outlet_id)
    _uploads(s, other, tt._journey(s, str(s.journey.outlet_id), other), 4)
    add_batch_pages(s.journey, [("booking_form", "READY")])
    perf.clear_cache()
    body = s.client.get(f"/p2/v1/tenants/{s.journey.tenant_id}/reports/performance")
    assert body.status_code == 200, body.text
    report = body.json()
    assert report["own"] is True
    assert [p["actorId"] for p in report["people"]] == [s.journey.actor_id]
    assert other not in body.text                                   # nobody else is named
    assert report["peers"]["PC"]["median"]["filesUploaded"] == 2.5   # 4 and 1
    assert report["people"][0]["standing"]["filesUploaded"] == "below"


def test_duties_come_from_the_recurring_schedules(setup):
    s = setup
    today = datetime.now(IST).date()
    schedule = tt._gate_schedule(s, today - timedelta(days=10))
    now = datetime.now(UTC)
    tt._task(s, role="PC", actor=s.journey.actor_id, scope="OUTLET", outlet=str(s.journey.outlet_id),
             schedule=schedule, occurrence=today, status="VERIFIED_COMPLETE", created=now - timedelta(hours=3),
             done=now - timedelta(hours=1), due=now + timedelta(hours=5))
    tt._task(s, role="PC", actor=s.journey.actor_id, scope="OUTLET", outlet=str(s.journey.outlet_id),
             schedule=schedule, occurrence=today - timedelta(days=1), status="READY",
             created=now - timedelta(days=1, hours=3), due=now - timedelta(hours=2))
    tl = f"tl-{uuid4().hex[:6]}"
    tt._role(s, tl, "TL")
    report = _build(s, tl)
    mine = next(p for p in report["people"] if p["actorId"] == s.journey.actor_id)
    assert mine["dutiesToday"][schedule] == {"due": 1, "onTime": 1, "late": 0, "notDone": 0, "pending": 0}
    assert mine["dutiesWindow"][schedule]["due"] == 2 and mine["dutiesWindow"][schedule]["notDone"] == 1
    assert [x["scheduleId"] for x in report["schedules"]] == [schedule]


def test_a_team_lead_reads_only_the_people_of_their_outlets(setup):
    s = setup
    second = tt._second_outlet(s)
    elsewhere = f"pc-{uuid4().hex[:6]}"
    tt._role(s, elsewhere, "PC", dealer=s.journey.dealer_id, outlet=second)
    # A Team Lead of another dealership's outlet only.
    dealer2 = str(tt._exec(s, "INSERT INTO auditcore.dealers (tenant_id, dealer_code, dealer_name) "
                              "VALUES (:t, :c, 'Other') RETURNING dealer_id", c=f"D2-{uuid4().hex[:6]}").scalar_one())
    outlet2 = str(tt._exec(s, "INSERT INTO auditcore.dealer_outlets (tenant_id, dealer_id, outlet_code, outlet_name) "
                              "VALUES (:t, :d, :c, 'Far') RETURNING outlet_id",
                           d=dealer2, c=f"O-{uuid4().hex[:6]}").scalar_one())
    narrow = f"tl-{uuid4().hex[:6]}"
    tt._role(s, narrow, "TL", dealer=dealer2, outlet=outlet2)
    ids = {p["actorId"] for p in _build(s, narrow)["people"]}
    assert narrow in ids and elsewhere not in ids and s.journey.actor_id not in ids


# --------------------------------------------------------------------------- SuperAdmin settings

def _clear_settings(s):
    with s.journey.engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM platform_ops.performance_settings")


def test_a_super_admin_chooses_what_each_role_sees(setup):
    from fastapi.testclient import TestClient

    from audit_core.dependencies import HumanAdminRequest, require_super_admin_request
    from audit_core.main import app
    from audit_core.security_integration import SecurityAdminContext

    s = setup
    _clear_settings(s)
    add_batch_pages(s.journey, [("booking_form", "READY")])
    tl, pm = f"tl-{uuid4().hex[:6]}", f"pm-{uuid4().hex[:6]}"
    tt._role(s, tl, "TL")
    tt._role(s, pm, "PM")
    app.dependency_overrides[require_super_admin_request] = lambda: HumanAdminRequest(
        user_id="sa-1", bearer_token="t",
        admin_context=SecurityAdminContext(user_id="sa-1", is_super_admin=True, admin_scopes=()))
    try:
        admin = TestClient(app, raise_server_exceptions=False)
        page = admin.get("/v1/admin/performance-settings")
        assert page.status_code == 200, page.text
        assert page.json()["roles"] == ["PC", "REVIEWER", "TL", "PM", "EXECUTIVE"]
        assert all(all(item["shown"].values()) for item in page.json()["items"])
        assert {"pending", "flow", "trend", "efficiency", "duties", "activeMinutes"} <= {
            i["key"] for i in page.json()["items"]}
        assert admin.put("/v1/admin/performance-settings", json={"shown": {"TL:nonsense": False}}).status_code == 422
        changed = admin.put("/v1/admin/performance-settings",
                            json={"shown": {"TL:activeMinutes": False, "TL:efficiency": False, "TL:pending": False}})
        assert changed.status_code == 200, changed.text
        by_key = {i["key"]: i["shown"] for i in changed.json()["items"]}
        assert by_key["efficiency"]["TL"] is False and by_key["efficiency"]["PM"] is True
        # The Team Lead no longer gets them; the PM still does.
        for_tl, for_pm = _build(s, tl), _build(s, pm)
        assert "activeMinutes" not in [m["key"] for m in for_tl["measures"]]
        assert "efficiency" not in for_tl and "pending" not in for_tl
        assert [x["key"] for x in for_tl["sections"]] == ["dms", "flow", "uploads", "quality", "tasks", "trend", "duties"]
        assert "activeMinutes" in [m["key"] for m in for_pm["measures"]]
        assert "efficiency" in for_pm and "pending" in for_pm
        mine = next(p for p in for_tl["people"] if p["actorId"] == s.journey.actor_id)
        assert "activeMinutes" not in mine["today"]
    finally:
        app.dependency_overrides.pop(require_super_admin_request, None)
        _clear_settings(s)


def test_journeys_closed_by_a_reviewer_count_on_the_reviewer(setup):
    s = setup
    reviewer, tl = f"rv-{uuid4().hex[:6]}", f"tl-{uuid4().hex[:6]}"
    tt._role(s, reviewer, "REVIEWER", dealer=s.journey.dealer_id, outlet=s.journey.outlet_id)
    tt._role(s, tl, "TL")
    for _ in range(2):
        tt._closure(s, tt._journey(s, str(s.journey.outlet_id), s.journey.actor_id), by=reviewer)
    report = _build(s, tl)
    assert "journeysClosed" in [m["key"] for m in report["measures"]]
    people = {p["actorId"]: p for p in report["people"]}
    assert people[reviewer]["today"]["journeysClosed"] == 2 and people[reviewer]["today"]["reviews"] == 0


def test_outlet_and_dealership_views_and_who_reads_whom(setup):
    s = setup
    outlet = str(s.journey.outlet_id)
    second = tt._second_outlet(s)
    other = f"pc-{uuid4().hex[:6]}"
    tt._role(s, other, "PC", dealer=s.journey.dealer_id, outlet=second)
    _uploads(s, s.journey.actor_id, tt._journey(s, outlet, s.journey.actor_id), 5)
    _uploads(s, other, tt._journey(s, second, other), 1)
    reviewer, tl, tl2, pm = (f"{r}-{uuid4().hex[:6]}" for r in ("rv", "tl", "tl", "pm"))
    tt._role(s, reviewer, "REVIEWER", dealer=s.journey.dealer_id, outlet=s.journey.outlet_id)
    tt._role(s, tl, "TL")
    tt._role(s, tl2, "TL")
    tt._role(s, pm, "PM")
    report = _build(s, tl)
    by_id = {o["outletId"]: o for o in report["outlets"]}
    assert by_id[outlet]["today"]["filesUploaded"] == 5 and by_id[second]["today"]["filesUploaded"] == 1
    assert by_id[outlet]["standing"]["filesUploaded"] == "above" and by_id[second]["standing"]["filesUploaded"] == "below"
    [dealer] = [d for d in report["dealers"] if d["dealerId"] == str(s.journey.dealer_id)]
    assert dealer["today"]["filesUploaded"] == 6 and dealer["outlets"] == 2
    assert "activeMinutes" not in [m["key"] for m in report["unitMeasures"]]
    # A Team Lead reads PCs and Reviewers, not the other Team Leads; a PM reads the Team Leads too.
    seen = {p["actorId"] for p in report["people"]}
    assert {s.journey.actor_id, other, reviewer, tl} <= seen and tl2 not in seen and pm not in seen
    seen_by_pm = {p["actorId"] for p in _build(s, pm)["people"]}
    assert {tl, tl2, reviewer} <= seen_by_pm
    mine = next(p for p in report["people"] if p["actorId"] == s.journey.actor_id)
    assert mine["outletIds"] == [outlet]
    # A PC's own view carries no outlets or dealerships.
    own = _build(s, s.journey.actor_id, own=True)
    assert own["outlets"] == [] and own["dealers"] == []


def test_pending_work_efficiency_delinquencies_and_bookings_deliveries(setup):
    s = setup
    outlet = str(s.journey.outlet_id)
    me = s.journey.actor_id
    today = datetime.now(IST).date()
    now = datetime.now(UTC)
    # Two delivery files of mine, uploaded today and five days ago; and a booking today.
    gate_pass_tests._delivery_file(s, journeys=2, pages=2)
    _uploads(s, me, tt._journey(s, outlet, me), 1)
    old = tt._journey(s, outlet, me)
    batch, _rows = add_batch_pages(SimpleNamespace(**{**s.journey.__dict__, "journey_id": old}), [("gate_pass", "READY")])
    _chassis(s, old)
    tt._exec(s, "UPDATE auditcore.p2_document_queue SET business_stage='DELIVERY', created_at_utc=:at "
                "WHERE tenant_id=:t AND batch_id=:b", at=now - timedelta(days=5), b=batch)
    tt._exec(s, "UPDATE auditcore.p2_upload_batches SET created_at_utc=:at WHERE tenant_id=:t AND batch_id=:b",
             at=now - timedelta(days=5), b=batch)
    # Tasks: one open and overdue, one closed in time.
    tt._task(s, role="PC", journey=old, actor=me, created=now - timedelta(days=2), due=now - timedelta(days=1))
    done = tt._task(s, role="PC", journey=old, actor=me, status="VERIFIED_COMPLETE", created=now - timedelta(hours=5),
                    done=now - timedelta(hours=1), due=now + timedelta(hours=3))
    tt._exec(s, "UPDATE auditcore.p2_tasks SET completed_by_actor_id=:a WHERE tenant_id=:t AND task_id=:id", a=me, id=done)
    # A duty missed yesterday.
    schedule = tt._gate_schedule(s, today - timedelta(days=10))
    tt._task(s, role="PC", actor=me, scope="OUTLET", outlet=outlet, schedule=schedule,
             occurrence=today - timedelta(days=1), status="READY", created=now - timedelta(days=1, hours=3),
             due=now - timedelta(hours=2))
    tl = f"tl-{uuid4().hex[:6]}"
    tt._role(s, tl, "TL")
    report = _build(s, tl)
    assert [x["key"] for x in report["sections"]] == ["dms", "pending", "flow", "uploads", "quality", "tasks", "trend",
                                                      "efficiency", "duties"]

    pending = next(p for p in report["pending"]["people"] if p["actorId"] == me)["counts"]
    assert pending["deliveryFilesOpen"][2] == 1                       # the one uploaded five days ago
    assert sum(pending["tasksOpen"]) >= 1 and sum(pending["tasksOverdue"]) >= 1
    at_outlet = next(o for o in report["pending"]["outlets"] if o["outletId"] == outlet)["counts"]
    assert at_outlet["deliveryFilesOpen"][2] == 1

    eff = next(e for e in report["efficiency"]["people"] if e["actorId"] == me)
    # The overdue open task is late; the one closed before its due time is in time; the duty is a duty.
    assert eff["deliveryStarted"] >= 1 and eff["tasksWithDue"] == 2 and eff["tasksInTimeShare"] == 50
    assert eff["firstTimeRight"] == 100 and eff["journeysPerDay"] is not None

    line = next(x for x in report["delinquency"]["lines"] if x["actorId"] == me)
    assert line["notDone"] == 1 and line["missedDates"] == [(today - timedelta(days=1)).isoformat()]

    flow = next(o for o in report["flow"]["outlets"] if o["outletId"] == outlet)["days"]
    assert flow[today.isoformat()]["deliveries"] == 2 and flow[today.isoformat()]["bookings"] == 1

    # Tasks: new in the period, closed, and open / overdue now.
    mine = next(p for p in report["tasks"]["people"] if p["actorId"] == me)
    assert sum(mine["raised"]) >= 2 and mine["open"] >= 1 and mine["overdue"] >= 1

    # Only the tab that is open is read and sent.
    only = _build(s, tl, section="tasks")
    assert "tasks" in only and "pending" not in only and "flow" not in only

    # A PC's own view: their own pending work and delinquencies, no outlets.
    own = _build(s, me, own=True)
    assert own["pending"]["outlets"] == [] and [p["actorId"] for p in own["pending"]["people"]] == [me]
    assert "flow" not in own


def test_backlog_counts_unreconciled_payments_and_a_date_range_is_accepted(setup):
    s = setup
    tt._exec(s, """
        INSERT INTO auditcore.audit_findings (tenant_id, journey_id, finding_type_code, severity, finding_status, title,
          description, created_by_actor_id, stage_code, rule_key)
        VALUES (:t, :j, 'PAYMENT_UNVERIFIED', 'MEDIUM', 'OPEN', 'Payment not matched', 'x', 'system', 'DELIVERY', :k)
    """, j=s.journey.journey_id, k=f"PAYMENT_BANK_UNMATCHED:{uuid4()}")
    tl = f"tl-{uuid4().hex[:6]}"
    tt._role(s, tl, "TL")
    report = _build(s, tl, section="pending")
    at_outlet = next(o for o in report["pending"]["outlets"] if o["outletId"] == str(s.journey.outlet_id))["counts"]
    assert sum(at_outlet["paymentsNotReconciled"]) == 1
    assert "paymentsNotReconciled" in [k["key"] for k in report["pending"]["kinds"]]
    s.acting["subject"] = tl
    today = datetime.now(IST).date()
    url = f"/p2/v1/tenants/{s.journey.tenant_id}/reports/performance"
    body = s.client.get(url, params={"from": (today - timedelta(days=2)).isoformat(), "date": today.isoformat(),
                                     "section": "flow"})
    assert body.status_code == 200, body.text
    assert len(body.json()["days"]) == 3 and "flow" in body.json() and "pending" not in body.json()
    assert s.client.get(url, params={"from": (today + timedelta(days=1)).isoformat()}).status_code == 422


def test_how_the_upload_options_are_used(setup):
    s = setup
    add_batch_pages(s.journey, [("booking_form", "READY")])
    bulk, _ = add_batch_pages(s.journey, [("booking_form", "READY")])
    drive, _ = add_batch_pages(s.journey, [("booking_form", "READY")])
    tt._bulk_source(s, bulk, "WEB")
    tt._bulk_source(s, drive, "DRIVE")
    tl = f"tl-{uuid4().hex[:6]}"
    tt._role(s, tl, "TL")
    report = _build(s, tl, section="uploads")
    mine = next(p for p in report["uploads"]["people"] if p["actorId"] == s.journey.actor_id)
    assert (sum(mine["direct"]), sum(mine["bulk"]), sum(mine["drive"])) == (1, 1, 1)
    at_outlet = next(o for o in report["uploads"]["outlets"] if o["outletId"] == str(s.journey.outlet_id))
    assert sum(at_outlet["drive"]) == 1


def test_duplicates_and_errors_by_upload_channel(setup):
    """Each PC's files per channel with that channel's duplicates and files with errors (2026-11-14)."""
    s = setup
    _ok, _ = add_batch_pages(s.journey, [("booking_form", "READY")])                       # direct, clean
    _bad_direct, _rows = add_batch_pages(s.journey, [("booking_form", "FAILED"), ("booking_form", "READY")])
    bulk, _ = add_batch_pages(s.journey, [("booking_form", "READY")])
    drive, drive_rows = add_batch_pages(s.journey, [("booking_form", "CANCELLED")])
    tt._exec(s, "UPDATE auditcore.p2_document_queue SET last_error='DI_QUALITY_IMAGE_BLUR_SCORE' "
                "WHERE tenant_id=:t AND queue_id=:q", q=drive_rows[0]["queue_id"])
    tt._bulk_source(s, bulk, "WEB")
    tt._bulk_source(s, drive, "DRIVE")
    # A bulk file set aside as an exact copy, and one that failed before it was read.
    bulk_id = tt._exec(s, "SELECT bulk_id FROM auditcore.p2_bulk_files WHERE tenant_id=:t AND batch_id=:b",
                       b=bulk).scalar_one()
    for outcome in ("EXACT_DUPLICATE", "FAILED"):
        tt._exec(s, """
            INSERT INTO auditcore.p2_bulk_files (tenant_id, bulk_id, original_filename, content_type, size_bytes,
              object_key, upload_status, outcome)
            VALUES (:t, :b, 'y.pdf', 'application/pdf', 1, :k, 'UPLOADED', :o)
        """, b=bulk_id, k=f"bulk/{uuid4()}", o=outcome)
    tl = f"tl-{uuid4().hex[:6]}"
    tt._role(s, tl, "TL")
    report = _build(s, tl, section="uploads")
    mine = next(p for p in report["uploads"]["people"] if p["actorId"] == s.journey.actor_id)
    assert (sum(mine["direct"]), sum(mine["bulk"]), sum(mine["drive"])) == (2, 1, 1)
    assert mine["duplicates"] == {"direct": 0, "bulk": 1, "drive": 0}
    assert mine["errors"] == {"direct": 1, "bulk": 1, "drive": 1}
    at_outlet = next(o for o in report["uploads"]["outlets"] if o["outletId"] == str(s.journey.outlet_id))
    assert at_outlet["errors"]["direct"] == 1 and at_outlet["duplicates"]["bulk"] == 1


def test_duplicates_and_quality_issues(setup):
    s = setup
    _batch, rows = add_batch_pages(s.journey, [("booking_form", "FAILED"), ("booking_form", "FAILED"),
                                               ("booking_form", "CANCELLED"), ("booking_form", "READY")])
    for row, code in zip(rows, ("DI_QUALITY_IMAGE_BLUR_SCORE", "DI_QUALITY_IMAGE_CONTRAST", "DUPLICATE_PAGE"),
                         strict=False):
        tt._exec(s, "UPDATE auditcore.p2_document_queue SET last_error=:c WHERE tenant_id=:t AND queue_id=:q",
                 c=code, q=row["queue_id"])
    tl = f"tl-{uuid4().hex[:6]}"
    tt._role(s, tl, "TL")
    report = _build(s, tl, section="quality")
    mine = next(p for p in report["quality"]["people"] if p["actorId"] == s.journey.actor_id)
    assert (mine["blurred"], mine["faded"], mine["duplicatePages"], mine["pagesUploaded"]) == (1, 1, 1, 4)
    at_outlet = next(o for o in report["quality"]["outlets"] if o["outletId"] == str(s.journey.outlet_id))
    assert at_outlet["blurred"] == 1 and at_outlet["pagesUploaded"] == 4


def _hide(s, *keys: str):
    with s.journey.engine.begin() as connection:
        for key in keys:
            connection.exec_driver_sql(
                "INSERT INTO platform_ops.performance_settings (item_key, shown, updated_by) VALUES (%s, false, 'sa-1') "
                "ON CONFLICT (item_key) DO UPDATE SET shown = false", (key,))


def test_the_dashboard_of_each_role(setup):
    """A PC and a Reviewer read their own work; a TL the team, a PM the Team Leads too; a
    SuperAdmin shows or hides each widget per role."""
    s = setup
    _clear_settings(s)
    outlet = str(s.journey.outlet_id)
    me = s.journey.actor_id
    today = datetime.now(IST).date()
    now = datetime.now(UTC)
    gate_pass_tests._delivery_file(s, journeys=2, pages=2)                  # two deliveries of mine today
    _uploads(s, me, tt._journey(s, outlet, me), 1)                           # and a booking
    old = tt._journey(s, outlet, me)
    batch, _rows = add_batch_pages(SimpleNamespace(**{**s.journey.__dict__, "journey_id": old}), [("gate_pass", "READY")])
    _chassis(s, old)
    tt._exec(s, "UPDATE auditcore.p2_document_queue SET business_stage='DELIVERY', created_at_utc=:at "
                "WHERE tenant_id=:t AND batch_id=:b", at=now - timedelta(days=5), b=batch)
    tt._exec(s, "UPDATE auditcore.p2_upload_batches SET created_at_utc=:at WHERE tenant_id=:t AND batch_id=:b",
             at=now - timedelta(days=5), b=batch)
    tt._task(s, role="PC", journey=old, actor=me, created=now - timedelta(days=6), due=now - timedelta(days=5))
    schedule = tt._gate_schedule(s, today - timedelta(days=10))
    tt._task(s, role="PC", actor=me, scope="OUTLET", outlet=outlet, schedule=schedule,
             occurrence=today - timedelta(days=1), status="READY", created=now - timedelta(days=1, hours=3),
             due=now - timedelta(hours=2))
    reviewer, tl, pm = (f"{r}-{uuid4().hex[:6]}" for r in ("rv", "tl", "pm"))
    tt._role(s, reviewer, "REVIEWER", dealer=s.journey.dealer_id, outlet=s.journey.outlet_id)
    tt._role(s, tl, "TL")
    tt._role(s, pm, "PM")
    tt._closure(s, tt._journey(s, outlet, me), by=reviewer)
    yesterday = (today - timedelta(days=1)).isoformat()
    try:
        # ---- the PC: what I did, what waits for me, my duty day by day
        mine = _build(s, me, own=True, section="dashboard")
        assert "people" not in mine and "pending" not in mine          # one lean answer
        board = mine["dashboard"]
        assert board["view"] == "PC" and board["title"] == "My dashboard"
        tiles = {t["key"]: t for t in board["kpis"]["tiles"]}
        assert tiles["bookings"]["value"] == 1 and tiles["deliveries"]["value"] == 3
        waiting = {k["key"]: k for k in board["pending"]["kinds"]}
        assert waiting["deliveryFilesOpen"]["buckets"][2] == 1 and waiting["tasksOverdue"]["buckets"][2] == 1
        assert "awaitingReview" not in waiting
        [duty] = board["duties"]["rows"]
        assert duty["notDone"] == 1 and next(d for d in duty["days"] if d["date"] == yesterday)["notDone"] == 1
        assert [p["title"] for p in board["duties"]["planned"]] == [d["title"] for d in perf.PLANNED_DUTIES]
        assert sum(board["trend"]["series"][1]["data"]) == 3 and "scorecards" not in board and "attention" not in board
        # My efficiency: the average of the shares there is something to measure for.
        parts = {x["key"]: x["value"] for x in board["efficiency"]["mine"]["parts"]}
        # The task overdue since five days, still open, is late (2026-11-14: it used to be left out,
        # which read as 100% in time).
        assert parts["firstTime"] == 100 and parts["dutiesOnTime"] == 0 and parts["inTime"] == 0
        have = [v for v in parts.values() if v is not None]
        assert board["efficiency"]["mine"]["score"] == round(sum(have) / len(have))

        # ---- the Reviewer: my reviews, what waits at my outlets
        theirs = _build(s, reviewer, own=True, section="dashboard")["dashboard"]
        assert theirs["view"] == "REVIEWER"
        assert {t["key"]: t["value"] for t in theirs["kpis"]["tiles"]}["closed"] == 1
        assert [k["key"] for k in theirs["pending"]["kinds"]] == ["awaitingReview", "awaitingDecision"]
        assert theirs["pending"]["kinds"][1]["total"] == 1             # my closure is with the TL / PM
        # What comes in at the outlets I review: channels, failures and duplicates.
        assert sum(theirs["channels"].values()) >= 4 and theirs["quality"]["pagesUploaded"] > 0
        assert "toReupload" in theirs["quality"]

        # ---- the Team Lead: the team, by name
        team = _build(s, tl, section="dashboard")["dashboard"]
        assert team["view"] == "TEAM"
        tiles = {t["key"]: t for t in team["kpis"]["tiles"]}
        assert tiles["bookings"]["value"] >= 1 and tiles["deliveries"]["value"] >= 3
        assert tiles["journeysClosed"]["value"] == 1                    # the Reviewer's closure
        assert {k["key"] for k in team["pending"]["kinds"]} >= {"deliveryFilesOpen", "awaitingReview", "paymentsNotReconciled"}
        cards = {c["key"]: c for c in team["scorecards"]}
        assert {"pcs", "reviewers", "outlets"} <= set(cards) and "leads" not in cards
        row = next(r for r in cards["pcs"]["rows"] if r["id"] == me)
        # Open tasks: every open task, the two overdue ones among them (product owner 2026-11-24: the
        # total, not only those past their due time).
        assert row["values"]["deliveries"] == 3 and row["values"]["openTasks"] >= 2 and row["values"]["dutiesMissed"] == 1
        assert len(row["spark"]) == len(team["days"])
        assert next(r for r in cards["reviewers"]["rows"] if r["id"] == reviewer)["values"]["closed"] == 1
        # The backlog of each PC and outlet, and each PC's efficiency.
        backlog_cards = {c["key"]: c for c in team["pending"]["cards"]}
        mine_waiting = next(r for r in backlog_cards["pcs"]["rows"] if r["id"] == me)["values"]
        assert mine_waiting["deliveryFilesOpen"] >= 1 and mine_waiting["tasksOverdue"] == 2 and mine_waiting["old"] >= 2
        at_outlet = next(r for r in backlog_cards["outlets"]["rows"] if r["id"] == outlet)["values"]
        assert at_outlet["deliveryFilesOpen"] >= 1 and at_outlet["awaitingDecision"] == 1 and "awaitingReview" in at_outlet
        score_row = next(r for r in team["efficiency"]["card"]["rows"] if r["id"] == me)
        assert score_row["values"]["score"] == board["efficiency"]["mine"]["score"] and team["efficiency"]["note"]
        # The Reviewers are in the TL's backlog and efficiency too (product owner 2026-11-14: "why no
        # reviewer is being shown in reports to TL").
        assert "reviewers" in backlog_cards
        assert any(r["id"] == reviewer for r in backlog_cards["reviewers"]["rows"])
        eff_cards = {c["key"]: c for c in team["efficiency"]["cards"]}
        assert set(eff_cards) == {"efficiency", "reviewers"}
        rev = next(r for r in eff_cards["reviewers"]["rows"] if r["id"] == reviewer)["values"]
        assert rev["closed"] == 1 and "inTime" in rev and "waitingOld" in rev
        assert any("Duty missed" in line["text"] for line in team["attention"]["lines"])
        assert team["duties"]["rows"][0]["missedBy"][0]["dates"] == [yesterday]
        assert sum(team["tasks"]["raised"]) >= 2 and team["tasks"]["overdue"] >= 1
        assert set(team["channels"]) == {"direct", "bulk", "drive"} and team["quality"]["pagesUploaded"] > 0

        # ---- a PM also reads the Team Leads
        assert "leads" in {c["key"] for c in _build(s, pm, section="dashboard")["dashboard"]["scorecards"]}
        s.acting["subject"] = tl
        over_http = s.client.get(f"/p2/v1/tenants/{s.journey.tenant_id}/reports/performance", params={"section": "dashboard"})
        assert over_http.status_code == 200, over_http.text
        assert over_http.json()["dashboard"]["view"] == "TEAM" and over_http.json()["sections"]

        # ---- the SuperAdmin hides widgets and measures per role
        _hide(s, "PC:w.pending", "PC:w.duties", "TL:w.team", "TL:w.attention", "TL:w.efficiency", "PM:activeMinutes")
        mine = _build(s, me, own=True, section="dashboard")["dashboard"]
        assert "pending" not in mine and "duties" not in mine and "kpis" in mine
        assert "pending" not in mine["widgets"] and "trend" in mine["widgets"]
        team = _build(s, tl, section="dashboard")["dashboard"]
        assert "scorecards" not in team and "attention" not in team and "efficiency" not in team and "pending" in team
        for_pm = _build(s, pm, section="dashboard")["dashboard"]
        pcs = next(c for c in for_pm["scorecards"] if c["key"] == "pcs")
        assert "hours" not in [c["key"] for c in pcs["columns"]] and "attention" in for_pm
    finally:
        _clear_settings(s)


def test_tasks_in_time_count_every_task_due_and_its_owner(setup):
    """Product owner 2026-11-14: "how you calculated 100% tasks closed on time". A task counts for its
    owner when its due time passed in the period: the Journey's PC for a PC task (no closer is recorded
    when a task closes by verification), the Reviewer of the outlet for an open Reviewer task, a CRM
    as a Reviewer. Closed late or still open is late."""
    s = setup
    outlet = str(s.journey.outlet_id)
    me = s.journey.actor_id
    now = datetime.now(UTC)
    journey = tt._journey(s, outlet, me)
    reviewer, crm, tl = (f"{r}-{uuid4().hex[:6]}" for r in ("rv", "crm", "tl"))
    tt._role(s, reviewer, "REVIEWER", dealer=s.journey.dealer_id, outlet=s.journey.outlet_id)
    tt._role(s, crm, "CRM", dealer=s.journey.dealer_id)
    tt._role(s, tl, "TL")
    # PC tasks, none with a closer recorded: closed in time, closed late, open past due.
    tt._task(s, role="PC", journey=journey, status="VERIFIED_COMPLETE", created=now - timedelta(days=2),
             done=now - timedelta(days=1, hours=2), due=now - timedelta(days=1))
    tt._task(s, role="PC", journey=journey, status="VERIFIED_COMPLETE", created=now - timedelta(days=3),
             done=now - timedelta(days=1), due=now - timedelta(days=2))
    tt._task(s, role="PC", journey=journey, created=now - timedelta(days=3), due=now - timedelta(days=2))
    tt._task(s, role="PC", journey=journey, status="CANCELLED", created=now - timedelta(days=3), due=now - timedelta(days=2))
    # A Reviewer task open past due: the Reviewer's and the CRM's of that outlet.
    tt._task(s, role="REVIEWER", journey=journey, created=now - timedelta(days=2), due=now - timedelta(days=1))
    report = _build(s, tl)
    eff = {e["actorId"]: e for e in report["efficiency"]["people"]}
    assert eff[me]["tasksWithDue"] == 3 and eff[me]["tasksInTime"] == 1 and eff[me]["tasksInTimeShare"] == 33
    board = _build(s, tl, section="dashboard")["dashboard"]
    rev_card = next(c for c in board["efficiency"]["cards"] if c["key"] == "reviewers")
    rows = {r["id"]: r["values"] for r in rev_card["rows"]}
    assert rows[reviewer]["inTime"] == 0 and rows[crm]["inTime"] == 0     # the CRM is read as a Reviewer


def test_new_bookings_new_deliveries_and_journeys_updated(setup):
    """Product owner 2026-11-23: a booking is a new Journey, a delivery a new delivery; documents
    added to a Journey on any other day count as Journeys updated -- in every view."""
    from audit_core.uc03_p2_my_work import build_pc_work
    from audit_core.uc03_p2_upload_kind import upload_days

    s = setup
    outlet = str(s.journey.outlet_id)
    me = s.journey.actor_id
    now = datetime.now(UTC)
    today = datetime.now(IST).date()
    earlier = now - timedelta(days=3)

    def delivery_page(journey, at):
        batch, _rows = add_batch_pages(SimpleNamespace(**{**s.journey.__dict__, "journey_id": journey}),
                                       [("gate_pass", "READY")])
        tt._exec(s, "UPDATE auditcore.p2_document_queue SET business_stage='DELIVERY' WHERE tenant_id=:t AND batch_id=:b",
                 b=batch)
        tt._exec(s, "UPDATE auditcore.p2_upload_batches SET created_at_utc=:at WHERE tenant_id=:t AND batch_id=:b",
                 at=at, b=batch)
        _chassis(s, journey)

    new = tt._journey(s, outlet, me)                         # booked today: a new booking
    _uploads(s, me, new, 2)
    topped = tt._journey(s, outlet, me)                      # booked three days ago, a page added today
    tt._exec(s, "UPDATE auditcore.journeys SET created_at_utc=:at WHERE tenant_id=:t AND journey_id=:j",
             at=earlier, j=topped)
    _uploads(s, me, topped, 1, at=earlier)
    _uploads(s, me, topped, 3)
    delivered = tt._journey(s, outlet, me)                   # booked earlier, delivery file today
    tt._exec(s, "UPDATE auditcore.journeys SET created_at_utc=:at WHERE tenant_id=:t AND journey_id=:j",
             at=earlier, j=delivered)
    _uploads(s, me, delivered, 1, at=earlier)
    delivery_page(delivered, now)
    again = tt._journey(s, outlet, me)                       # delivered three days ago, another delivery page today
    tt._exec(s, "UPDATE auditcore.journeys SET created_at_utc=:at WHERE tenant_id=:t AND journey_id=:j",
             at=earlier, j=again)
    delivery_page(again, earlier)
    delivery_page(again, now)
    # The same file sent again and dropped on arrival: no upload, but a duplicate.
    batch, _rows = add_batch_pages(SimpleNamespace(**{**s.journey.__dict__, "journey_id": topped}), [("pan", "READY")])
    tt._exec(s, "UPDATE auditcore.p2_upload_batches SET batch_status='CANCELLED', page_count=0, sha256='abc' "
                "WHERE tenant_id=:t AND batch_id=:b", b=batch)

    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        start = datetime.combine(today, datetime.min.time(), IST)
        days = upload_days(connection, tenant_id=s.journey.tenant_id, start=start, end=start + timedelta(days=1),
                           tz="Asia/Kolkata", actor_id=me)
        kinds = {d["journey_id"]: d["kind"] for d in days}
        work = build_pc_work(connection, tenant_id=s.journey.tenant_id, actor_id=me, start=today, end=today, now=now)
    assert kinds[new] == "booking" and kinds[topped] == "updated"
    assert kinds[delivered] == "delivery" and kinds[again] == "updated"
    assert work["totals"]["bookingsUploaded"] == 1 and work["totals"]["deliveriesUpdated"] == 1
    assert work["totals"]["journeysUpdated"] == 2

    tl = f"tl-{uuid4().hex[:6]}"
    tt._role(s, tl, "TL")
    report = _build(s, tl)
    flow = next(o for o in report["flow"]["outlets"] if o["outletId"] == outlet)["days"][today.isoformat()]
    assert (flow["bookings"], flow["deliveries"], flow["updated"]) == (1, 1, 2)
    mine = next(p for p in report["uploads"]["people"] if p["actorId"] == me)
    assert mine["duplicates"]["direct"] == 1


def test_a_page_filed_under_the_delivery_of_a_booking_is_no_new_delivery(setup):
    """Product owner 2026-11-26 ("these numbers ... differ massively from DMS report and
    individual tracker report"): a Journey is a delivery by the one delivery rule -- its own
    vehicle's VIN / chassis on file (2026-11-21) -- and until then a booking. The tracker counted
    a new delivery on the first day any page was filed under the delivery: live, November showed
    1,412 new deliveries against 831 Journeys that were deliveries at all."""
    from audit_core.uc03_p2_upload_kind import upload_days

    s = setup
    outlet = str(s.journey.outlet_id)
    me = s.journey.actor_id
    now = datetime.now(UTC)
    today = datetime.now(IST).date()
    earlier = now - timedelta(days=3)

    def page_under_delivery(journey):
        batch, _rows = add_batch_pages(SimpleNamespace(**{**s.journey.__dict__, "journey_id": journey}),
                                       [("bank_approval_letter", "READY")])
        tt._exec(s, "UPDATE auditcore.p2_document_queue SET business_stage='DELIVERY' WHERE tenant_id=:t AND batch_id=:b",
                 b=batch)

    def kinds():
        with s.journey.engine.begin() as connection:
            set_tenant_context(connection, s.journey.tenant_id)
            start = datetime.combine(today, datetime.min.time(), IST)
            return {d["journey_id"]: d["kind"] for d in upload_days(
                connection, tenant_id=s.journey.tenant_id, start=start, end=start + timedelta(days=1),
                tz="Asia/Kolkata", actor_id=me)}

    fresh = tt._journey(s, outlet, me)                       # booked today, a loan letter filed under the delivery
    page_under_delivery(fresh)
    booked = tt._journey(s, outlet, me)                      # booked three days ago, the same today
    tt._exec(s, "UPDATE auditcore.journeys SET created_at_utc=:at WHERE tenant_id=:t AND journey_id=:j",
             at=earlier, j=booked)
    _uploads(s, me, booked, 1, at=earlier)
    page_under_delivery(booked)
    found = kinds()
    assert found[fresh] == "booking" and found[booked] == "updated"
    # The vehicle's chassis comes on file: from then each is a delivery, new on that day.
    _chassis(s, fresh)
    _chassis(s, booked)
    found = kinds()
    assert found[fresh] == "delivery" and found[booked] == "delivery"


def test_new_journeys_and_updates_by_channel_and_every_pcs_day(setup):
    """Product owner 2026-11-23: the channel table shows new Journeys and updates to existing
    Journeys; the engagement report and the PCs' day window read the same rules, so they tally
    with the Project Tracker. (The figures are compared before and after: the set-up has its own.)"""
    from audit_core.engagement_reports import build_engagement
    from audit_core.uc03_p2_pc_day import build_pc_day

    s = setup
    outlet = str(s.journey.outlet_id)
    me = s.journey.actor_id
    today = datetime.now(IST).date()
    earlier = datetime.now(UTC) - timedelta(days=3)
    tl = f"tl-{uuid4().hex[:6]}"
    tt._role(s, tl, "TL")

    def figures() -> dict:
        report = _build(s, tl, section="uploads")
        mine = next((p for p in report["uploads"]["people"] if p["actorId"] == me), None)
        with s.journey.engine.begin() as connection:
            set_tenant_context(connection, s.journey.tenant_id)
            engagement = build_engagement(connection, tenant_id=s.journey.tenant_id, start_day=today, end_day=today)
            lead = build_pc_day(connection, tenant_id=s.journey.tenant_id, actor_id=tl, day=today, admin=False,
                                show_activity=False, use_cache=False)
            superadmin = build_pc_day(connection, tenant_id=s.journey.tenant_id, actor_id="admin", day=today,
                                      admin=True, show_activity=True, use_cache=False)
        t = next((p for p in engagement["people"] if p["actorId"] == me), {"totals": {}})["totals"]
        row = next(r for r in lead["people"] if r["actorId"] == me)
        out = {f"{c}.{k}": sum(mine["journeys"][c][k]) if mine else 0
               for c in ("direct", "bulk", "drive") for k in ("new", "updated")}
        out.update({f"files.{c}": sum(mine[c]) if mine else 0 for c in ("direct", "bulk", "drive")})
        out.update({f"eng.{k}": t.get(k, 0) for k in ("newBookings", "newDeliveries", "journeysUpdated",
                                                      "filesUploaded")})
        out.update({f"day.{k}": v for k, v in row["journeys"].items()})
        out.update({f"dayfiles.{k}": v for k, v in row["files"].items()})
        out["row"], out["lead"], out["admin_row"] = row, lead, next(r for r in superadmin["people"] if r["actorId"] == me)
        return out

    before = figures()
    direct_new = tt._journey(s, outlet, me)                  # a new booking, two files on its own
    _uploads(s, me, direct_new, 2)
    bulk_new = tt._journey(s, outlet, me)                    # a new booking from a folder upload
    batch, _ = add_batch_pages(SimpleNamespace(**{**s.journey.__dict__, "journey_id": bulk_new}),
                               [("booking_form", "READY")])
    tt._bulk_source(s, batch, "WEB")
    topped = tt._journey(s, outlet, me)                      # booked earlier, a Drive file today: an update
    tt._exec(s, "UPDATE auditcore.journeys SET created_at_utc=:at WHERE tenant_id=:t AND journey_id=:j",
             at=earlier, j=topped)
    _uploads(s, me, topped, 1, at=earlier)
    batch, _ = add_batch_pages(SimpleNamespace(**{**s.journey.__dict__, "journey_id": topped}),
                               [("pan", "READY")])
    tt._bulk_source(s, batch, "DRIVE")
    after = figures()

    def grew(key: str) -> int:
        return after[key] - before[key]

    # The Tracker's section covers the 14 days to today: the Journey booked three days ago is a new
    # booking there (direct), and today's Drive file an update. Each Journey once a day, under the
    # channel of its first file; files stay files.
    assert (grew("direct.new"), grew("direct.updated")) == (2, 0)
    assert (grew("bulk.new"), grew("bulk.updated")) == (1, 0)
    assert (grew("drive.new"), grew("drive.updated")) == (0, 1)
    assert (grew("files.direct"), grew("files.bulk"), grew("files.drive")) == (3, 1, 1)
    # The day itself in the engagement report and the PCs' day window: the same Journeys and files.
    assert (grew("eng.newBookings"), grew("eng.newDeliveries"), grew("eng.journeysUpdated")) == (2, 0, 1)
    assert grew("eng.filesUploaded") == 4
    assert (grew("day.bookings"), grew("day.deliveries"), grew("day.updated")) == (2, 0, 1)
    assert (grew("dayfiles.direct"), grew("dayfiles.bulk"), grew("dayfiles.drive"), grew("dayfiles.total")) == (2, 1, 1, 4)
    assert (after["day.bookings"], after["day.updated"]) == (after["eng.newBookings"], after["eng.journeysUpdated"])
    row = after["row"]
    assert row["seen"] and row["didWork"] and any(o["outletId"] == outlet for o in row["outlets"])
    # Time on Verigence: Executive and Superadmin only.
    assert "activity" not in row and after["lead"]["showsActivity"] is False
    assert "activity" in after["admin_row"] and after["admin_row"]["journeys"] == row["journeys"]


def test_duty_days_missed_come_from_the_daily_duties(setup):
    """Product owner 2026-11-23: "duty days missed are not being populated" -- since 19 Nov the PCs'
    duties are the daily duties, not the Task Manager's recurring tasks; the Tracker reads them, with
    the Daily duties board's rule, for every PC mapped to the outlet."""
    s = setup
    me = s.journey.actor_id
    today = datetime.now(IST).date()
    old_day, late_day = today - timedelta(days=6), today - timedelta(days=2)
    duty = str(tt._exec(s, """
        INSERT INTO auditcore.p2_duties (tenant_id, title, mandatory, effective_from)
        VALUES (:t, 'Cash ledger', false, :d) RETURNING duty_id
    """, d=old_day).scalar_one())

    def item(day, *, carry: int, done_on=None):
        tt._exec(s, """
            INSERT INTO auditcore.p2_duty_items (tenant_id, duty_id, dealer_id, outlet_id, duty_date, for_date, title,
              mandatory, close_mode, carry_days, status, done_on)
            VALUES (:t, :duty, :dealer, :o, :day, :day, 'Cash ledger', false, 'TICK', :carry, :st, :done)
        """, duty=duty, dealer=s.journey.dealer_id, o=s.journey.outlet_id, day=day, carry=carry,
                 st="DONE" if done_on else "PENDING", done=done_on)

    item(old_day, carry=1)                         # never done, carry days over: missed
    item(late_day, carry=5, done_on=today)         # done two days late
    item(today, carry=5, done_on=today)            # done the same day
    # Not done yesterday, still inside its carry days: missed all the same (product owner
    # 2026-11-24: "duty days missed is for sure wrong" -- it waited for the carry days to end).
    yesterday = today - timedelta(days=1)
    item(yesterday, carry=5)
    # Not received from the dealership: not a miss.
    received_day = today - timedelta(days=3)
    item(received_day, carry=5)
    tt._exec(s, """
        INSERT INTO auditcore.p2_duty_reasons (tenant_id, item_id, on_date, actor_id, category, side)
        SELECT tenant_id, item_id, duty_date, 'pc', 'NOT_RECEIVED', 'DEALERSHIP' FROM auditcore.p2_duty_items
        WHERE tenant_id = :t AND duty_id = :duty AND duty_date = :day
    """, duty=duty, day=received_day)
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        data = perf._aggregate(connection, tenant_id=s.journey.tenant_id, first=old_day, last=today,
                               tz="Asia/Kolkata", now=datetime.now(UTC))
    mine = data["duties"][me][duty]
    assert mine[old_day.isoformat()]["notDone"] == 1
    assert mine[late_day.isoformat()]["late"] == 1
    assert mine[today.isoformat()]["onTime"] == 1
    assert mine[yesterday.isoformat()]["notDone"] == 1
    assert mine[received_day.isoformat()]["notDone"] == 0
    assert data["outlet_duties"][str(s.journey.outlet_id)][duty][old_day.isoformat()]["notDone"] == 1
    assert any(x["scheduleId"] == duty and x["title"] == "Cash ledger" for x in data["schedules"])

    tl = f"tl-{uuid4().hex[:6]}"
    tt._role(s, tl, "TL")
    report = _build(s, tl, section="dashboard")
    pcs = next(c for c in report["dashboard"]["scorecards"] if c["key"] == "pcs")
    row = next(r for r in pcs["rows"] if r["id"] == me)
    assert row["values"]["dutiesMissed"] == 2  # the old day and yesterday


def test_a_drive_file_joined_to_another_pcs_booking_counts_for_its_pc_as_drive(setup):
    """Product owner 2026-11-24: Bodhisundar's Drive file of 23 Nov for Swagatika Rout was read on
    a Journey of its own and its pages carried to the booking Radhakanta Das made in October; it
    counted as Radhakanta's direct delivery and was missing from Bodhisundar's day. A carried
    page counts under the person who put it in and by the channel of the file it came from."""
    from audit_core.uc03_p2_upload_kind import upload_days

    s = setup
    outlet = str(s.journey.outlet_id)
    me = s.journey.actor_id
    now = datetime.now(UTC)
    today = datetime.now(IST).date()
    booking = tt._journey(s, outlet, "other-pc")             # booked earlier by another PC
    tt._exec(s, "UPDATE auditcore.journeys SET created_at_utc=:at WHERE tenant_id=:t AND journey_id=:j",
             at=now - timedelta(days=20), j=booking)
    _uploads(s, "other-pc", booking, 1, at=now - timedelta(days=20))
    # The Drive file, read on its own Journey (since deleted), its page carried to the booking.
    read_journey = str(uuid4())
    bulk = tt._exec(s, "INSERT INTO auditcore.p2_bulk_uploads (tenant_id, dealer_id, outlet_id, uploaded_by_actor_id, "
                       "uploaded_by_name, folder, status, source) VALUES (:t, :d, :o, :a, 'Me', 'f', 'DONE', 'DRIVE') "
                       "RETURNING bulk_id", d=s.journey.dealer_id, o=outlet, a=me).scalar_one()
    tt._exec(s, "INSERT INTO auditcore.p2_bulk_files (tenant_id, bulk_id, original_filename, content_type, object_key, "
                "upload_status, outcome, journey_id, placed_journey_id) VALUES (:t, :b, 'Delivery File.pdf', "
                "'application/pdf', 'k', 'UPLOADED', 'ADDED_TO_BOOKING', :r, :j)", b=bulk, r=read_journey, j=booking)
    batch, _rows = add_batch_pages(SimpleNamespace(**{**s.journey.__dict__, "journey_id": booking, "actor_id": me}),
                                   [("gate_pass", "READY")])
    tt._exec(s, "UPDATE auditcore.p2_document_queue SET business_stage='DELIVERY' WHERE tenant_id=:t AND batch_id=:b",
             b=batch)
    _chassis(s, booking)
    tt._exec(s, "INSERT INTO auditcore.p2_activity_events (tenant_id, journey_id, event_type, subject_type, subject_id, "
                "details) VALUES (:t, :j, 'DOCUMENT_COPIED_FROM_DUPLICATE', 'UPLOAD_BATCH', :b, CAST(:d AS jsonb))",
             j=booking, b=str(batch), d=f'{{"job": "same-file:{read_journey}"}}')

    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        start = datetime.combine(today, datetime.min.time(), IST)
        days = {d["journey_id"]: d for d in upload_days(
            connection, tenant_id=s.journey.tenant_id, start=start, end=start + timedelta(days=1),
            tz="Asia/Kolkata", actor_id=me)}
    assert days[booking]["kind"] == "delivery" and days[booking]["channel"] == "drive"


def test_the_upload_summary_finds_a_bulk_file_through_its_indexes(setup):
    """Found live 3 Dec 2026: asked as one condition ("this upload's file OR a file read on that
    Journey") neither index on the bulk files could be used, and every bulk file of the Project
    was read once for each row of the answer -- 4,083 times for a 35-day summary, 8.3 of the
    8.7 GB of pages it touched. Asked one after the other, each lookup has its index and the
    answer is the same."""
    from audit_core import uc03_p2_upload_kind as uk

    s = setup
    outlet = str(s.journey.outlet_id)
    me = s.journey.actor_id
    as_before = uk._SQL.rsplit("LEFT JOIN LATERAL (", 1)[0] + """LEFT JOIN LATERAL (
        SELECT CASE WHEN bool_or(bu.source = 'DRIVE') THEN 'drive' ELSE 'bulk' END AS channel
        FROM auditcore.p2_bulk_files bf
        JOIN auditcore.p2_bulk_uploads bu ON bu.tenant_id = bf.tenant_id AND bu.bulk_id = bf.bulk_id
        WHERE bf.tenant_id = :t
          AND (bf.batch_id = up.first_batch
               OR bf.journey_id IN (
                   SELECT CAST(substr(a.details->>'job', 11) AS uuid)
                   FROM auditcore.p2_activity_events a
                   WHERE a.tenant_id = :t AND a.journey_id = up.journey_id
                     AND a.subject_id = CAST(up.first_batch AS text)
                     AND a.event_type = 'DOCUMENT_COPIED_FROM_DUPLICATE'
                     AND a.details->>'job' ~ '^same-file:[0-9a-fA-F-]{36}$'))
        HAVING count(*) > 0
    ) c ON true
    """
    assert as_before != uk._SQL

    def bulk(source: str) -> str:
        return tt._exec(s, "INSERT INTO auditcore.p2_bulk_uploads (tenant_id, dealer_id, outlet_id, "
                           "uploaded_by_actor_id, uploaded_by_name, folder, status, source) "
                           "VALUES (:t, :d, :o, :a, 'Me', 'f', 'DONE', :src) RETURNING bulk_id",
                        d=s.journey.dealer_id, o=outlet, a=me, src=source).scalar_one()

    # One Journey uploaded to directly, one whose file came in a bulk upload (found by its
    # upload), one with a page carried from a Drive file read on a Journey of its own.
    direct, by_bulk, carried = (tt._journey(s, outlet, me) for _ in range(3))
    for journey in (direct, by_bulk, carried):
        _uploads(s, me, journey, 1)
    tt._exec(s, "INSERT INTO auditcore.p2_bulk_files (tenant_id, bulk_id, original_filename, content_type, object_key, "
                "upload_status, outcome, journey_id, batch_id) SELECT CAST(:t AS varchar), CAST(:b AS uuid), 'Booking.pdf', "
                "'application/pdf', 'k1', "
                "'UPLOADED', 'NEW_BOOKING', CAST(:j AS uuid), batch_id FROM auditcore.p2_upload_batches "
                "WHERE tenant_id = CAST(:t AS varchar) AND journey_id = CAST(:j AS uuid) LIMIT 1", b=bulk("UPLOAD"),
             j=by_bulk)
    read_journey = str(uuid4())
    tt._exec(s, "INSERT INTO auditcore.p2_bulk_files (tenant_id, bulk_id, original_filename, content_type, object_key, "
                "upload_status, outcome, journey_id, placed_journey_id) VALUES (:t, :b, 'Delivery.pdf', "
                "'application/pdf', 'k2', 'UPLOADED', 'ADDED_TO_BOOKING', :r, :j)", b=bulk("DRIVE"), r=read_journey,
             j=carried)
    tt._exec(s, "INSERT INTO auditcore.p2_activity_events (tenant_id, journey_id, event_type, subject_type, subject_id, "
                "details) SELECT CAST(:t AS varchar), CAST(:j AS uuid), 'DOCUMENT_COPIED_FROM_DUPLICATE', 'UPLOAD_BATCH', "
                "CAST(batch_id AS text), "
                "CAST(:d AS jsonb) FROM auditcore.p2_upload_batches WHERE tenant_id = CAST(:t AS varchar) "
                "AND journey_id = CAST(:j AS uuid) LIMIT 1",
             j=carried, d=f'{{"job": "same-file:{read_journey}"}}')

    now = datetime.now(UTC)
    window = {"t": s.journey.tenant_id, "s": now - timedelta(days=2), "e": now + timedelta(days=1),
              "tz": "Asia/Kolkata", "me": None}
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)

        def rows(sql: str) -> list[tuple[str, ...]]:
            return sorted(tuple(str(v) for v in r) for r in connection.execute(text(sql), window).all())

        answer = rows(uk._SQL)
        assert answer == rows(as_before)
        channel = {r[0]: r[6] for r in answer}
        assert (channel[direct], channel[by_bulk], channel[carried]) == ("direct", "bulk", "drive")

        # The same with a Project's worth of bulk files and a busy Journey's worth of activity
        # events on file, when the planner has every reason to use the indexes (the bulk file of
        # an upload by the upload; the copy event of a carried page by its Journey and upload,
        # migration 0271).
        connection.execute(text("""
            INSERT INTO auditcore.p2_bulk_files (tenant_id, bulk_id, original_filename, content_type, object_key,
                                                 upload_status, outcome, journey_id)
            SELECT CAST(:t AS varchar), CAST(:b AS uuid), 'File ' || g || '.pdf', 'application/pdf', 'many-' || g,
                   'UPLOADED', 'NEW_BOOKING', gen_random_uuid()
            FROM generate_series(1, 3000) g"""), {"t": s.journey.tenant_id, "b": bulk("UPLOAD")})
        connection.execute(text("""
            INSERT INTO auditcore.p2_activity_events (tenant_id, journey_id, event_type, subject_type, subject_id, details)
            SELECT CAST(:t AS varchar), CAST(:j AS uuid), 'PAGE_READ', 'PAGE', 'page-' || g, '{}'::jsonb
            FROM generate_series(1, 4000) g"""), {"t": s.journey.tenant_id, "j": carried})
        connection.execute(text("ANALYZE auditcore.p2_bulk_files"))
        connection.execute(text("ANALYZE auditcore.p2_activity_events"))
        assert rows(uk._SQL) == answer == rows(as_before)
        # Both indexes are there for the planner to use. Which plan it then picks is not asserted
        # here: on a test database that choice changed from one check run to the next (3 Dec
        # 2026); the pages each lookup touches are measured on the live database instead.
        usable = {r[0] for r in connection.execute(text(
            "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE i.indisvalid AND c.relname IN ('ix_p2_bulk_files_batch', 'ix_p2_bulk_files_journey', "
            "'ix_p2_activity_events_copied')")).all()}
        assert usable == {"ix_p2_bulk_files_batch", "ix_p2_bulk_files_journey", "ix_p2_activity_events_copied"}
