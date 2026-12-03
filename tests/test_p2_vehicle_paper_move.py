"""VEHICLE_PAPER_MOVE (2026-12-03): a paper of one vehicle scanned into another vehicle's file is
moved to its own vehicle's booking by the system. Real Postgres; storage, Document Intelligence
and Security are doubles (test_p2_bulk_upload). Invented chassis only."""
from __future__ import annotations

from uuid import UUID, uuid4

import test_p2_bulk_upload as bu
from p2_support import P2Journey, add_evidence, add_page
from sqlalchemy import text
from test_p2_bulk_upload import s  # noqa: F401  (fixture)

from audit_core import uc03_p2_worker
from audit_core.db import set_tenant_context
from audit_core.uc03_vehicle_paper_move import (
    JOB,
    PLANNER,
    is_system_move_tag,
    move_tag,
    run_vehicle_paper_move,
)

FIRST, SECOND = "MA1ZZ2ZXT6K11844", "MA1ZZ2ZXT6K22895"   # clearly two vehicles
SIBLING = "MA1ZZ2ZXT6K11846"                              # one character from FIRST


def _sql(s, statement: str, **params):  # noqa: F811
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        result = c.execute(text(statement), {"t": s.journey.tenant_id, **params})
        return [dict(r) for r in result.mappings().all()] if result.returns_rows else []


def _reference(s, journey_id) -> str:  # noqa: F811
    return _sql(s, "SELECT journey_reference FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j",
                j=journey_id)[0]["journey_reference"]


def _paper(s, journey: P2Journey, kind: str, chassis: str | None) -> UUID:  # noqa: F811
    """One page of the journey's file, read as ``kind`` printing ``chassis``. Its unit."""
    batch, queue, document = add_page(journey, status="READY")
    _sql(s, "UPDATE auditcore.p2_upload_batches SET batch_status='COMPLETED', identity_status='BELONGS' "
            "WHERE tenant_id=:t AND batch_id=:b", b=batch)
    _sql(s, "UPDATE auditcore.p2_document_queue SET unit_kind='PAGE', page_numbers=ARRAY[1] "
            "WHERE tenant_id=:t AND queue_id=:q", q=queue)
    add_evidence(journey, di_document_id=document, document_type_key=kind, chassis=chassis)
    return queue


def _two_vehicles(s, *, paper_chassis: str = FIRST, second: str = SECOND) -> dict:  # noqa: F811
    """One customer's two bookings, each with its own vehicle invoice; the RTO receipt printing
    ``paper_chassis`` is on the second vehicle's booking."""
    owner = s.journey
    _paper(s, owner, "customer_invoice_dms", FIRST)
    bulk_id = bu._drop(s, {"ASHA TRAVELS-3695.pdf": b"%PDF second vehicle"})
    bu._run_upload(s, bulk_id)
    holder = P2Journey(**{**owner.__dict__, "journey_id": bu._files(s, bulk_id)[0]["journey_id"]})
    _paper(s, holder, "customer_invoice_dms", second)
    unit = _paper(s, holder, "rto_challan", paper_chassis)
    return {"owner": owner, "holder": holder, "unit": unit, "owner_ref": _reference(s, owner.journey_id),
            "holder_ref": _reference(s, holder.journey_id)}


def _documents(s, journey: P2Journey) -> dict[str, list[str]]:  # noqa: F811
    out: dict[str, list[str]] = {}
    for row in _sql(s, "SELECT document_type_key, association_status FROM auditcore.evidence WHERE tenant_id=:t "
                       "AND journey_id=:j ORDER BY document_type_key, association_status", j=journey.journey_id):
        out.setdefault(row["document_type_key"], []).append(row["association_status"])
    return out


def _carried(s, journey: P2Journey) -> list[dict]:  # noqa: F811
    return _sql(s, "SELECT batch_id, original_filename, batch_status, uploaded_by_actor_id FROM "
                   "auditcore.p2_upload_batches WHERE tenant_id=:t AND journey_id=:j "
                   "AND client_upload_id LIKE 'dup-merge-%'", j=journey.journey_id)


def test_a_paper_of_the_other_vehicle_is_moved_to_its_own_booking(s):  # noqa: F811
    """Live 3 Dec 2026, ADI-BO-261203-009 and -010: page 6 of the second vehicle's file is the RTO
    receipt of the first vehicle."""
    case = _two_vehicles(s)
    tenant = s.journey.tenant_id

    dry = run_vehicle_paper_move(s.journey.engine, f"{tenant}:look", [case["holder_ref"]])
    assert (dry["commit"], dry["would_move"], dry["moved"], dry["failed"]) == (False, 1, 0, 0)
    assert dry["items"] == [{"holder": case["holder_ref"], "owner": case["owner_ref"], "paper": "rto_challan",
                             "pages": [1], "chassis": "...T6K11844", "holderChassis": "...T6K22895",
                             "outcome": "WOULD_MOVE"}]
    assert _documents(s, case["holder"])["rto_challan"] == ["ACTIVE"] and not _carried(s, case["owner"])

    # Found from the owner's side too, and moved once.
    done = run_vehicle_paper_move(s.journey.engine, f"{tenant}:look-commit", [case["owner_ref"], case["holder_ref"]])
    assert (done["moved"], done["taken_off"], done["skipped"], done["failed"]) == (1, 0, 0, 0)
    # On the owner: the stored page as an upload of its own, to be split and read there.
    [upload] = _carried(s, case["owner"])
    assert upload["original_filename"].startswith(f"rto_challan from {case['holder_ref']} - ")
    assert upload["batch_status"] == "UPLOADED" and upload["uploaded_by_actor_id"] == case["holder"].actor_id
    work = _sql(s, "SELECT work_type FROM auditcore.p2_work_queue WHERE tenant_id=:t AND journey_id=:j "
                   "AND work_key=:k", j=case["owner"].journey_id, k=str(upload["batch_id"]))
    assert [w["work_type"] for w in work] == ["SPLIT_BATCH"]
    # Off the holder: voided, not deleted; its own invoice untouched.
    after = _documents(s, case["holder"])
    assert after["rto_challan"] == ["VOIDED"] and after["customer_invoice_dms"] == ["ACTIVE"]
    unit = _sql(s, "SELECT queue_status, status_reason FROM auditcore.p2_document_queue WHERE tenant_id=:t "
                   "AND queue_id=:q", q=case["unit"])[0]
    assert unit["queue_status"] == "CANCELLED" and case["owner_ref"] in unit["status_reason"]
    events = _sql(s, "SELECT journey_id, event_type FROM auditcore.p2_activity_events WHERE tenant_id=:t "
                     "AND event_type IN ('VEHICLE_PAPER_MOVED', 'DOCUMENT_COPIED_FROM_DUPLICATE')")
    assert {(e["journey_id"], e["event_type"]) for e in events} == {
        (case["holder"].journey_id, "VEHICLE_PAPER_MOVED"),
        (case["owner"].journey_id, "DOCUMENT_COPIED_FROM_DUPLICATE")}

    # Again: nothing left to move.
    again = run_vehicle_paper_move(s.journey.engine, f"{tenant}:look-commit", [case["holder_ref"]])
    assert (again["moved"], again["taken_off"], again["skipped"], again["failed"]) == (0, 0, 0, 0)
    assert len(_carried(s, case["owner"])) == 1


def test_a_chassis_one_character_from_the_holders_own_is_left_to_the_team_lead(s):  # noqa: F811
    """Stock runs in near-consecutive chassis numbers: a chassis a character or two from the
    holder's own can be the holder's own paper misread."""
    case = _two_vehicles(s, second=SIBLING)
    out = run_vehicle_paper_move(s.journey.engine, f"{s.journey.tenant_id}:look-commit", [case["holder_ref"]])
    assert (out["moved"], out["taken_off"], out["skipped"]) == (0, 0, 1)
    assert "misread" in out["items"][0]["why"]
    assert _documents(s, case["holder"])["rto_challan"] == ["ACTIVE"] and not _carried(s, case["owner"])


def test_when_more_of_the_holders_papers_print_the_other_chassis_the_team_lead_decides(s):  # noqa: F811
    """Its invoice says one vehicle, its insurance and RTO receipt another: which is the stray?"""
    case = _two_vehicles(s)
    _paper(s, case["holder"], "insurance_cover", FIRST)
    out = run_vehicle_paper_move(s.journey.engine, f"{s.journey.tenant_id}:look-commit", [case["holder_ref"]])
    assert (out["moved"], out["taken_off"], out["skipped"]) == (0, 0, 2)
    assert all("not clear which paper is the stray one" in i["why"] for i in out["items"])
    assert _documents(s, case["holder"])["rto_challan"] == ["ACTIVE"] and not _carried(s, case["owner"])


def _customer(s, journey: P2Journey, name: str) -> None:  # noqa: F811
    _sql(s, "INSERT INTO auditcore.p2_journey_file_identity (tenant_id, journey_id, customer_name) "
            "VALUES (:t, :j, :n) ON CONFLICT (tenant_id, journey_id) DO UPDATE SET customer_name=EXCLUDED.customer_name",
         j=journey.journey_id, n=name)


def _named_insurance(s, journey: P2Journey, chassis: str, insured: str) -> None:  # noqa: F811
    from p2_support import add_extracted_field

    unit = _paper(s, journey, "insurance_cover", chassis)
    document = _sql(s, "SELECT di_document_id FROM auditcore.p2_document_queue WHERE tenant_id=:t AND queue_id=:q",
                    q=unit)[0]["di_document_id"]
    add_extracted_field(journey, di_document_id=document, field_key="insured_name", value=insured,
                        document_type="insurance_cover")


def test_a_paper_in_the_holders_customers_name_for_another_customers_vehicle_is_not_moved(s):  # noqa: F811
    """An insurance cover naming this booking's customer for a vehicle invoiced to another
    customer is not a filing slip: the Team Lead looks at it."""
    case = _two_vehicles(s, paper_chassis=SECOND)  # the RTO receipt is the holder's own this time
    _customer(s, case["holder"], "ASHA DAS")
    _customer(s, case["owner"], "RAVI KUMAR NAYAK")
    _named_insurance(s, case["holder"], FIRST, "MRS ASHA DAS")
    out = run_vehicle_paper_move(s.journey.engine, f"{s.journey.tenant_id}:look-commit", [case["holder_ref"]])
    assert (out["moved"], out["skipped"]) == (0, 1) and "not a filing slip" in out["items"][0]["why"]
    assert _documents(s, case["holder"])["insurance_cover"] == ["ACTIVE"] and not _carried(s, case["owner"])


def test_a_paper_in_the_owners_name_filed_with_another_customer_is_moved(s):  # noqa: F811
    case = _two_vehicles(s, paper_chassis=SECOND)
    _customer(s, case["holder"], "ASHA DAS")
    _customer(s, case["owner"], "RAVI KUMAR NAYAK")
    _named_insurance(s, case["holder"], FIRST, "RAVI KUMAR NAYAK")
    out = run_vehicle_paper_move(s.journey.engine, f"{s.journey.tenant_id}:look-commit", [case["holder_ref"]])
    assert (out["moved"], out["skipped"]) == (1, 0)
    assert _documents(s, case["holder"])["insurance_cover"] == ["VOIDED"] and len(_carried(s, case["owner"])) == 1


def test_when_the_owner_already_holds_that_paper_it_is_only_taken_off_the_holder(s):  # noqa: F811
    case = _two_vehicles(s)
    _paper(s, case["owner"], "rto_challan", FIRST)
    out = run_vehicle_paper_move(s.journey.engine, f"{s.journey.tenant_id}:look-commit", [case["holder_ref"]])
    assert (out["moved"], out["taken_off"]) == (0, 1)
    assert _documents(s, case["holder"])["rto_challan"] == ["VOIDED"] and not _carried(s, case["owner"])
    assert _documents(s, case["owner"])["rto_challan"] == ["ACTIVE"]


def test_a_review_complete_booking_is_not_changed(s):  # noqa: F811
    case = _two_vehicles(s)
    _sql(s, "UPDATE auditcore.journeys SET review_completed_at_utc=now() WHERE tenant_id=:t AND journey_id=:j",
         j=case["holder"].journey_id)
    out = run_vehicle_paper_move(s.journey.engine, f"{s.journey.tenant_id}:look-commit", [case["holder_ref"]])
    assert (out["moved"], out["skipped"]) == (0, 1) and "review-complete" in out["items"][0]["why"]
    assert _documents(s, case["holder"])["rto_challan"] == ["ACTIVE"]


def test_the_duplicate_check_asks_for_the_move_and_that_job_needs_no_dry_run(s):  # noqa: F811
    from audit_core.uc03_duplicate_booking_detection import (
        sync_duplicate_booking_detection,
    )

    case = _two_vehicles(s)
    tenant = s.journey.tenant_id
    for journey in (case["holder"], case["owner"], case["holder"]):
        with s.journey.engine.begin() as c:
            set_tenant_context(c, tenant)
            sync_duplicate_booking_detection(c, tenant_id=tenant, journey_id=journey.journey_id,
                                             correlation_id=f"test-{uuid4().hex}")
    with s.journey.engine.begin() as c:
        jobs = [dict(r) for r in c.execute(text("SELECT job_kind, tag, reports, requested_by, status FROM "
                                                "auditcore.p2_worker_jobs WHERE tag LIKE :p AND job_kind=:k"),
                                           {"p": f"{tenant}:%", "k": JOB}).mappings().all()]
        # Asked once, for the holder, however often the check runs.
        assert [(j["job_kind"], j["tag"], list(j["reports"]), j["requested_by"], j["status"]) for j in jobs] == [
            (JOB, move_tag(tenant, case["holder_ref"]), [case["holder_ref"]], PLANNER, "PENDING")]
        assert is_system_move_tag(jobs[0]["tag"])
        assert uc03_p2_worker.dry_run_missing(c, jobs[0]) is None
        # A run a person starts still needs its dry run.
        assert not is_system_move_tag(f"{tenant}:scan-commit")
        assert uc03_p2_worker.dry_run_missing(c, {"job_kind": JOB, "tag": f"{tenant}:scan-commit"})
    out = run_vehicle_paper_move(s.journey.engine, jobs[0]["tag"], list(jobs[0]["reports"]))
    assert (out["commit"], out["moved"]) == (True, 1)
    assert _documents(s, case["holder"])["rto_challan"] == ["VOIDED"]
