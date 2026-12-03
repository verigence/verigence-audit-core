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
    _carry_out,
    is_system_move_tag,
    move_tag,
    plan,
    run_vehicle_paper_move,
    same_paper,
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


def _named(s, journey: P2Journey, kind: str, chassis: str, field: str, name: str) -> None:  # noqa: F811
    from p2_support import add_extracted_field

    unit = _paper(s, journey, kind, chassis)
    document = _sql(s, "SELECT di_document_id FROM auditcore.p2_document_queue WHERE tenant_id=:t AND queue_id=:q",
                    q=unit)[0]["di_document_id"]
    add_extracted_field(journey, di_document_id=document, field_key=field, value=name, document_type=kind)


def _named_insurance(s, journey: P2Journey, chassis: str, insured: str) -> None:  # noqa: F811
    _named(s, journey, "insurance_cover", chassis, "insured_name", insured)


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


def test_every_kind_of_vehicle_paper_is_handled_and_a_misread_is_left_alone(s):  # noqa: F811
    """Live 3 Dec 2026: a neighbour's gate pass the neighbour also holds (ADI-RD-261112-017), an
    accessory invoice in the other customer's name (UTK-JP-261031-005), a bank approval letter in
    this customer's own name for another customer's vehicle (UTK-SA-261031-005) -- and 176 of 182
    odd chassis readings that are on no other booking: misreads."""
    case = _two_vehicles(s, paper_chassis=SECOND)       # its RTO receipt is its own
    holder, owner = case["holder"], case["owner"]
    _customer(s, holder, "ASHA DAS")
    _customer(s, owner, "RAVI KUMAR NAYAK")
    for kind in ("insurance_cover", "vehicle_rc"):        # most of its papers are its own vehicle's
        _paper(s, holder, kind, SECOND)
    for journey in (owner, holder):                                                   # the owner holds this very one
        _field(s, _paper(s, journey, "gate_pass", FIRST), journey, "gate_pass", "delivery_date", "2026-10-19")
    _named(s, holder, "accessory_invoice_dms", FIRST, "buyer_name", "RAVI KUMAR NAYAK")  # the owner's, a stray page
    _named(s, holder, "bank_approval_letter", FIRST, "finance_applicant_name", "ASHA DAS")  # not a filing slip
    _paper(s, holder, "form_21", "MA1ZZ2ZXT6K2289S")                                  # its own, one character misread
    _paper(s, holder, "delivery_order_cover", "MA1ZZ2ZXT6Q90417")                     # on no other booking
    out = run_vehicle_paper_move(s.journey.engine, f"{s.journey.tenant_id}:look-commit", [case["holder_ref"]])
    assert {(i["paper"], i["outcome"]) for i in out["items"]} == {
        ("gate_pass", "TAKEN_OFF"), ("accessory_invoice_dms", "MOVED"), ("bank_approval_letter", "SKIPPED")}
    assert (out["moved"], out["taken_off"], out["skipped"], out["failed"]) == (1, 1, 1, 0)
    after = _documents(s, holder)
    assert after["gate_pass"] == ["VOIDED"] and after["accessory_invoice_dms"] == ["VOIDED"]
    assert after["bank_approval_letter"] == ["ACTIVE"]
    assert after["form_21"] == ["ACTIVE"] and after["delivery_order_cover"] == ["ACTIVE"]
    assert after["customer_invoice_dms"] == ["ACTIVE"] and after["rto_challan"] == ["ACTIVE"]
    assert after["insurance_cover"] == ["ACTIVE"] and after["vehicle_rc"] == ["ACTIVE"]
    assert [u["original_filename"].split(" from ")[0] for u in _carried(s, owner)] == ["accessory_invoice_dms"]


def test_a_booking_with_no_invoice_of_its_own_is_never_a_holder_or_an_owner(s):  # noqa: F811
    """Whose vehicle a booking is, only its invoice says."""
    owner = s.journey
    _paper(s, owner, "insurance_cover", FIRST)           # no invoice on it yet
    bulk_id = bu._drop(s, {"ASHA TRAVELS-3695.pdf": b"%PDF second vehicle"})
    bu._run_upload(s, bulk_id)
    holder = P2Journey(**{**owner.__dict__, "journey_id": bu._files(s, bulk_id)[0]["journey_id"]})
    _paper(s, holder, "customer_invoice_dms", SECOND)
    _paper(s, holder, "rto_challan", FIRST)
    out = run_vehicle_paper_move(s.journey.engine, f"{s.journey.tenant_id}:look-commit",
                                 [_reference(s, holder.journey_id), _reference(s, owner.journey_id)])
    assert out["items"] == [] and _documents(s, holder)["rto_challan"] == ["ACTIVE"]


def test_the_holders_own_recompute_asks_for_the_move_when_its_files_show_two_vehicles(s, monkeypatch):  # noqa: F811
    from audit_core.uc03_p2_file_identity import apply_file_identity

    monkeypatch.setenv("P2_FILE_IDENTITY_ENFORCE", "1")
    case = _two_vehicles(s, paper_chassis=SECOND)
    _paper(s, case["holder"], "gate_pass", FIRST)        # a kind the duplicate check does not look at
    bu._identity(case["holder"])                         # its customer is known: its files are judged
    tenant = s.journey.tenant_id
    for _ in range(2):
        with s.journey.engine.begin() as c:
            set_tenant_context(c, tenant)
            summary = apply_file_identity(c, tenant_id=tenant, journey_id=case["holder"].journey_id)
    jobs = _sql(s, "SELECT tag, reports, requested_by FROM auditcore.p2_worker_jobs WHERE job_kind=:k "
                   "AND tag LIKE :p", k=JOB, p=f"{tenant}:%")
    assert [(j["tag"], list(j["reports"]), j["requested_by"]) for j in jobs] == [
        (move_tag(tenant, case["holder_ref"]), [case["holder_ref"]], PLANNER)]   # asked once
    assert summary["vehicle_paper_move_asked"] is False                          # not again within the half hour
    checks = "SELECT checks FROM auditcore.p2_journey_file_identity WHERE tenant_id=:t AND journey_id=:j"
    assert [c["check"] for c in _sql(s, checks, j=case["holder"].journey_id)[0]["checks"]] == ["MULTIPLE_VEHICLES"]
    out = run_vehicle_paper_move(s.journey.engine, jobs[0]["tag"], list(jobs[0]["reports"]))
    assert [(i["paper"], i["outcome"]) for i in out["items"]] == [("gate_pass", "MOVED")]
    # The page is off the booking: its files show one vehicle again.
    assert _sql(s, checks, j=case["holder"].journey_id)[0]["checks"] == []


def _field(s, unit: UUID, journey: P2Journey, kind: str, key: str, value: str) -> None:  # noqa: F811
    from p2_support import add_extracted_field

    document = _sql(s, "SELECT di_document_id FROM auditcore.p2_document_queue WHERE tenant_id=:t AND queue_id=:q",
                    q=unit)[0]["di_document_id"]
    add_extracted_field(journey, di_document_id=document, field_key=key, value=value, document_type=kind)


def test_when_the_owner_already_holds_this_very_paper_it_is_only_taken_off_the_holder(s):  # noqa: F811
    """Live: UTK-RM-261103-005 and UTK-RM-261125-002 both held the RTO receipt of one
    registration number."""
    case = _two_vehicles(s)
    _field(s, case["unit"], case["holder"], "rto_challan", "receipt_number", "OR2D261100009591/OR26112666096905")
    owners = _paper(s, case["owner"], "rto_challan", FIRST)
    _field(s, owners, case["owner"], "rto_challan", "receipt_number", "OR26112666096905 / OR2D261100009591")
    out = run_vehicle_paper_move(s.journey.engine, f"{s.journey.tenant_id}:look-commit", [case["holder_ref"]])
    assert (out["moved"], out["taken_off"]) == (0, 1)
    assert _documents(s, case["holder"])["rto_challan"] == ["VOIDED"] and not _carried(s, case["owner"])
    assert _documents(s, case["owner"])["rto_challan"] == ["ACTIVE"]


def test_the_same_page_on_both_bookings_is_only_taken_off_the_holder(s):  # noqa: F811
    """Live: UTK-SB-261128-004 and -005 hold the one gate pass page, byte for byte."""
    case = _two_vehicles(s)
    owners = _paper(s, case["owner"], "rto_challan", FIRST)
    _sql(s, "UPDATE auditcore.p2_document_queue SET page_sha256=(SELECT page_sha256 FROM auditcore.p2_document_queue "
            "WHERE tenant_id=:t AND queue_id=:h) WHERE tenant_id=:t AND queue_id=:o", h=case["unit"], o=owners)
    out = run_vehicle_paper_move(s.journey.engine, f"{s.journey.tenant_id}:look-commit", [case["holder_ref"]])
    assert (out["moved"], out["taken_off"]) == (0, 1) and not _carried(s, case["owner"])


def test_another_paper_of_that_kind_for_the_same_vehicle_is_moved_not_dropped(s):  # noqa: F811
    """Live, found on the dry run of 3 Dec 2026: UTK-JP-261031-005 holds an accessory invoice of
    the owner's vehicle that the owner does not hold -- another number, another amount -- while
    the owner holds its own accessory invoice. The same kind and chassis is not the same paper."""
    case = _two_vehicles(s, paper_chassis=SECOND)
    for kind in ("insurance_cover",):
        _paper(s, case["holder"], kind, SECOND)
    stray = _paper(s, case["holder"], "accessory_invoice_dms", FIRST)
    _field(s, stray, case["holder"], "accessory_invoice_dms", "invoice_number", "C1R27A00000149")
    owners = _paper(s, case["owner"], "accessory_invoice_dms", FIRST)
    _field(s, owners, case["owner"], "accessory_invoice_dms", "invoice_number", "C1R27A00000154")
    out = run_vehicle_paper_move(s.journey.engine, f"{s.journey.tenant_id}:look-commit", [case["holder_ref"]])
    assert (out["moved"], out["taken_off"]) == (1, 0)
    assert [u["original_filename"].split(" from ")[0] for u in _carried(s, case["owner"])] == ["accessory_invoice_dms"]
    # Nothing known to tell them apart or together (no number on either): moved, never dropped.
    again = _two_more = _paper(s, case["holder"], "gate_pass", FIRST)
    _paper(s, case["owner"], "gate_pass", FIRST)
    out = run_vehicle_paper_move(s.journey.engine, f"{s.journey.tenant_id}:look-commit", [case["holder_ref"]])
    assert (out["moved"], out["taken_off"]) == (1, 0) and again == _two_more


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


def test_the_same_paper_is_told_by_its_own_number_or_date_not_by_its_kind():
    # One RTO receipt read twice: its two numbers in either order, with or without spaces.
    assert same_paper("rto_challan", {"receipt_number": "OR2D261100009591/OR26112666096905"},
                      {"receipt_number": "OR26112666096905 / OR2D261100009591"})
    # Two receipts of one vehicle (live UTK-RM-261103-005 and its owner: other numbers).
    assert not same_paper("rto_challan", {"receipt_number": "OR261118P2889820/OR261118W5889937"},
                          {"receipt_number": "OR26111182388247 / OR9D261100001596"})
    # A registration number names the vehicle, not the receipt: it tells nothing.
    assert not same_paper("rto_challan", {"registration_number": "OD02DX3461"}, {"registration_number": "OD02DX3461"})
    # A policy number's own strokes are not separate numbers.
    assert same_paper("insurance_cover", {"policy_number": "2311/20451/00/000"}, {"policy_number": "2311 20451 00 000"})
    assert not same_paper("insurance_cover", {"policy_number": "2311/20451/00/000"},
                          {"policy_number": "2311/99872/00/000"})
    # A gate pass by its delivery day, however the day is printed.
    assert same_paper("gate_pass", {"delivery_date": "19-Oct-2026"}, {"delivery_date": "2026-10-19"})
    assert not same_paper("gate_pass", {"delivery_date": "19-Oct-2026"}, {"delivery_date": "2026-10-20"})
    # Something the same and something that differs: not the same paper. Nothing read: not known.
    assert not same_paper("form_21", {"certificate_number": "C1", "invoice_number": "INV7"},
                          {"certificate_number": "C2", "invoice_number": "INV7"})
    assert not same_paper("accessory_invoice_dms", {}, {"invoice_number": "C1R27A00000154"})
    # One invoice read with a letter for a digit is the same invoice; the next invoice is not.
    assert same_paper("accessory_invoice_dms", {"invoice_number": "CIR27A00000154"},
                      {"invoice_number": "C1R27A00000154"})
    assert not same_paper("accessory_invoice_dms", {"invoice_number": "C1R27A00000154"},
                          {"invoice_number": "C1R27A00000155"})


def test_a_page_taken_off_while_the_owner_held_another_paper_is_carried_to_the_owner(s):  # noqa: F811
    """Live 3 Dec 2026: the RTO receipt of the owner's vehicle was taken off UTK-RM-261103-005 as
    "the owner already holds it" -- by kind and chassis -- while the owner held another receipt
    of that vehicle. The job puts it right: the page goes to the owner, once."""
    case = _two_vehicles(s)
    _field(s, case["unit"], case["holder"], "rto_challan", "receipt_number", "OR261118P2889820/OR261118W5889937")
    owners = _paper(s, case["owner"], "rto_challan", FIRST)
    _field(s, owners, case["owner"], "rto_challan", "receipt_number", "OR26111182388247 / OR9D261100001596")
    engine, tenant = s.journey.engine, s.journey.tenant_id
    with engine.begin() as c:
        set_tenant_context(c, tenant)
        item = next(i for i in plan(c, tenant_id=tenant, journey_id=case["holder"].journey_id))
    assert item["action"] == "MOVE"
    from datetime import UTC, datetime

    _carry_out(engine, tenant, {**item, "action": "TAKE_OFF"}, tag=f"{tenant}:then", now=datetime.now(UTC))  # as it was
    assert _documents(s, case["holder"])["rto_challan"] == ["VOIDED"] and not _carried(s, case["owner"])

    look = run_vehicle_paper_move(engine, f"{tenant}:look", [case["holder_ref"]])
    assert look["would_carry"] == 1 and not _carried(s, case["owner"])
    out = run_vehicle_paper_move(engine, f"{tenant}:look-commit", [case["holder_ref"]])
    assert (out["carried"], out["moved"], out["taken_off"], out["failed"]) == (1, 0, 0, 0)
    assert len(_carried(s, case["owner"])) == 1
    again = run_vehicle_paper_move(engine, f"{tenant}:look-commit", [case["holder_ref"]])
    assert (again["carried"], again["would_carry"]) == (0, 0) and len(_carried(s, case["owner"])) == 1


def test_a_page_rightly_taken_off_is_not_carried_also_after_the_owners_copy_is_removed(s):  # noqa: F811
    case = _two_vehicles(s)
    _field(s, case["unit"], case["holder"], "rto_challan", "receipt_number", "OR2D261100009591/OR26112666096905")
    owners = _paper(s, case["owner"], "rto_challan", FIRST)
    _field(s, owners, case["owner"], "rto_challan", "receipt_number", "OR2D261100009591/OR26112666096905")
    engine, tenant = s.journey.engine, s.journey.tenant_id
    out = run_vehicle_paper_move(engine, f"{tenant}:look-commit", [case["holder_ref"]])
    assert (out["taken_off"], out["carried"]) == (1, 0)
    _sql(s, "UPDATE auditcore.evidence SET association_status='VOIDED' WHERE tenant_id=:t AND journey_id=:j "
            "AND document_type_key='rto_challan'", j=case["owner"].journey_id)             # someone removed it there
    out = run_vehicle_paper_move(engine, f"{tenant}:look-commit", [case["holder_ref"]])
    assert (out["carried"], out["moved"]) == (0, 0) and not _carried(s, case["owner"])


def _refuse_on(s, journey: P2Journey, batch_id) -> UUID:  # noqa: F811
    """The carried upload's page, split and refused by the reader for its scan."""
    queue_id = uuid4()
    _sql(s, "INSERT INTO auditcore.p2_document_queue (tenant_id, queue_id, batch_id, journey_id, page_number, "
            "page_numbers, page_sha256, page_object_key, client_upload_id, queue_status, last_error, unit_kind) "
            "VALUES (:t, :q, :b, :j, 1, ARRAY[1], :sha, :key, :client, 'FAILED', 'DI_QUALITY_IMAGE_BLUR_SCORE', 'PAGE')",
         q=queue_id, b=batch_id, j=journey.journey_id, sha=uuid4().hex, key=f"p2/{batch_id}/page-1.pdf",
         client=f"p2-{batch_id}-1")
    return queue_id


def test_a_carried_page_refused_for_a_scan_a_person_confirmed_is_read_again_as_confirmed(s):  # noqa: F811
    """Live 3 Dec 2026: the RTO receipt carried to UTK-RM-261125-002 was refused as blurred -- the
    bytes a person had confirmed, and the reader had read, on UTK-RM-261103-005 that morning."""
    case = _two_vehicles(s)
    engine, tenant = s.journey.engine, s.journey.tenant_id
    _sql(s, "UPDATE auditcore.p2_document_queue SET quality_confirmed=true WHERE tenant_id=:t AND queue_id=:q",
         q=case["unit"])
    out = run_vehicle_paper_move(engine, f"{tenant}:look-commit", [case["holder_ref"]])
    assert out["moved"] == 1
    carried = _carried(s, case["owner"])[0]["batch_id"]
    refused = _refuse_on(s, case["owner"], carried)

    look = run_vehicle_paper_move(engine, f"{tenant}:look", [case["holder_ref"]])
    assert (look["would_read_again"], look["would_move"], look["would_carry"]) == (1, 0, 0)
    out = run_vehicle_paper_move(engine, f"{tenant}:look-commit", [case["holder_ref"]])
    assert (out["read_again"], out["failed"]) == (1, 0), out
    units = {str(u["queue_id"]): u for u in _sql(
        s, "SELECT queue_id, queue_status, last_error, quality_confirmed, unit_kind FROM auditcore.p2_document_queue "
           "WHERE tenant_id=:t AND batch_id=:b", b=carried)}
    assert (units[str(refused)]["queue_status"], units[str(refused)]["last_error"]) == ("CANCELLED", "SUPERSEDED_PAGE")
    again = [u for q, u in units.items() if q != str(refused)]
    assert len(again) == 1 and again[0]["queue_status"] == "QUEUED" and again[0]["quality_confirmed"] is True
    # Once: nothing more to do.
    out = run_vehicle_paper_move(engine, f"{tenant}:look-commit", [case["holder_ref"]])
    assert (out["read_again"], out["would_read_again"], out["failed"]) == (0, 0, 0)


def test_a_carried_page_refused_for_its_scan_stays_with_the_pc_when_no_one_confirmed_it(s):  # noqa: F811
    case = _two_vehicles(s)
    engine, tenant = s.journey.engine, s.journey.tenant_id
    assert run_vehicle_paper_move(engine, f"{tenant}:look-commit", [case["holder_ref"]])["moved"] == 1
    _refuse_on(s, case["owner"], _carried(s, case["owner"])[0]["batch_id"])
    out = run_vehicle_paper_move(engine, f"{tenant}:look-commit", [case["holder_ref"]])
    assert (out["read_again"], out["would_read_again"]) == (0, 0)


def test_a_failure_is_named_on_the_job_row(s, monkeypatch):  # noqa: F811
    """Live 3 Dec 2026: the job row said "failed: 1" and nothing else."""
    from audit_core import uc03_p2_file_identity

    case = _two_vehicles(s, paper_chassis=SECOND)          # nothing to move: only the look again
    engine, tenant = s.journey.engine, s.journey.tenant_id

    def boom(*args, **kwargs):
        raise RuntimeError("canceling statement due to statement timeout")

    monkeypatch.setattr(uc03_p2_file_identity, "apply_file_identity", boom)
    out = run_vehicle_paper_move(engine, f"{tenant}:look-commit", [case["holder_ref"]])
    assert out["failed"] == 1
    assert out["items"] == [{"booking": case["holder_ref"], "outcome": "FAILED", "step": "look again",
                             "why": "RuntimeError: canceling statement due to statement timeout"}]
