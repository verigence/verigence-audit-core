"""BULK_JOIN_UNDO (2026-12-03): the pages of several sales carried into one booking by a bulk
join are taken back out and the drop's files read again, a journey per sale. Real Postgres;
storage, Document Intelligence and Security are doubles (test_p2_bulk_upload)."""
from __future__ import annotations

from uuid import UUID, uuid4

import test_p2_bulk_upload as bu
from p2_support import add_evidence
from sqlalchemy import text
from test_p2_bulk_upload import _di_moves_read_documents, s  # noqa: F401  (fixtures)

from audit_core.db import set_tenant_context
from audit_core.uc03_bulk_join_undo import run_bulk_join_undo


def _sql(s, statement: str, **params):  # noqa: F811
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        result = c.execute(text(statement), {"t": s.journey.tenant_id, **params})
        return [dict(r) for r in result.mappings().all()] if result.returns_rows else []


def _reference(s, journey_id) -> str:  # noqa: F811
    return _sql(s, "SELECT journey_reference FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j",
                j=journey_id)[0]["journey_reference"]


def _joined(s, names: dict[str, bytes]) -> dict:  # noqa: F811
    """The state the 2 Dec drop left: the files read on ONE journey (as the drop grouped them
    then), that journey joined to the customer's booking -- same booking number -- its invoice
    and insurance pages carried there and read, the carried docket having replaced the
    booking's own; the read journey deleted."""
    booking = s.journey
    bu._identity(booking, otf="B-13000111")
    bulk_id = bu._drop(s, names)
    _sql(s, "UPDATE auditcore.p2_bulk_files SET group_key='stem:asha travels' WHERE tenant_id=:t AND bulk_id=:b",
         b=bulk_id)
    bu._run_upload(s, bulk_id)
    read_id = bu._files(s, bulk_id)[0]["journey_id"]
    assert {f["journey_id"] for f in bu._files(s, bulk_id)} == {read_id}
    read_ref = _reference(s, read_id)
    read_on = bu._read(s, read_id, shas=[uuid4().hex, uuid4().hex],
                       kinds=["tax_invoice_tally", "insurance_cover"])
    bu._identity(read_on, otf="B-13000111")
    assert bu._settle(s, bulk_id)["settled"] == {"ADDED_TO_BOOKING": 1}
    assert not bu._exists(s, read_id)
    carried = _sql(s, "SELECT q.queue_id, q.batch_id, q.di_document_id FROM auditcore.p2_upload_batches b "
                      "JOIN auditcore.p2_document_queue q ON q.tenant_id=b.tenant_id AND q.batch_id=b.batch_id "
                      "WHERE b.tenant_id=:t AND b.journey_id=:j AND b.client_upload_id LIKE 'dup-merge-%' "
                      "ORDER BY b.original_filename", j=booking.journey_id)
    assert len(carried) == 2
    # The carried pages as the booking's reconcile leaves them: read, their documents in use.
    requirement = _sql(s, "INSERT INTO auditcore.journey_document_requirements (tenant_id, journey_id, "
                          "requirement_key, document_type_key, process_area, requirement_level) "
                          "VALUES (:t, :j, 'booking_form', 'booking_form', 'BOOKING', 'REQUIRED') "
                          "RETURNING journey_document_requirement_id",
                       j=booking.journey_id)[0]["journey_document_requirement_id"]
    for unit, kind in zip(carried, ("tax_invoice_tally", "booking_form"), strict=True):
        _sql(s, "UPDATE auditcore.p2_document_queue SET queue_status='READY' WHERE tenant_id=:t AND queue_id=:q",
             q=unit["queue_id"])
        _sql(s, "INSERT INTO auditcore.document_capture_v2_documents (tenant_id, journey_id, stage_code, "
                "di_document_id, client_upload_id, capture_status, created_by_actor_id) "
                "VALUES (:t, :j, 'BOOKING', :d, :c, 'CLASSIFIED', :a) ON CONFLICT DO NOTHING",
             j=booking.journey_id, d=unit["di_document_id"], c=f"cap-{uuid4().hex}", a=booking.actor_id)
        add_evidence(booking, di_document_id=UUID(str(unit["di_document_id"])), document_type_key=kind, chassis=None)
    # The carried docket replaced the booking's own.
    _sql(s, "UPDATE auditcore.evidence SET journey_document_requirement_id=:r WHERE tenant_id=:t AND journey_id=:j "
            "AND document_type_key='booking_form'", r=requirement, j=booking.journey_id)
    _sql(s, "UPDATE auditcore.evidence SET association_status='SUPERSEDED', void_reason='REPLACED_BY_NEWER_UPLOAD', "
            "voided_at_utc=now() WHERE tenant_id=:t AND journey_id=:j AND document_type_key='booking_form' "
            "AND di_document_id <> :d", j=booking.journey_id, d=carried[1]["di_document_id"])
    return {"bulk_id": bulk_id, "read_ref": read_ref, "booking_ref": _reference(s, booking.journey_id),
            "carried": carried}


def _documents(s) -> dict[str, list[str]]:  # noqa: F811
    out: dict[str, list[str]] = {}
    for row in _sql(s, "SELECT document_type_key, association_status FROM auditcore.evidence WHERE tenant_id=:t "
                       "AND journey_id=:j ORDER BY document_type_key, association_status", j=s.journey.journey_id):
        out.setdefault(row["document_type_key"], []).append(row["association_status"])
    return out


def test_pages_of_two_sales_carried_into_one_booking_are_taken_out_and_the_files_read_again(s):  # noqa: F811
    case = _joined(s, {"ASHA TRAVELS-3518.pdf": b"%PDF vehicle one", "ASHA TRAVELS-3834.pdf": b"%PDF vehicle two"})
    entry = f"{case['booking_ref']}<{case['read_ref']}"
    tenant = s.journey.tenant_id
    before = _documents(s)
    assert before["booking_form"] == ["ACTIVE", "SUPERSEDED"] and before["tax_invoice_tally"] == ["ACTIVE"]

    # A dry run says what it would do and changes nothing.
    dry = run_bulk_join_undo(s.journey.engine, f"{tenant}:undo", [entry])["bookings"][entry]
    assert dry == {"carriedFiles": 2, "carriedPagesOnTheBooking": 2, "documentsInUse": 2, "documentsSetAside": 0,
                   "ownCopiesToRestore": ["booking_form"], "filesToReadAgain": 2, "commit": False}
    assert _documents(s) == before
    assert {f["outcome"] for f in bu._files(s, case["bulk_id"])} == {"ADDED_TO_BOOKING"}

    done = run_bulk_join_undo(s.journey.engine, f"{tenant}:undo-commit", [entry])["bookings"][entry]
    assert done["documentsVoided"] == 2 and done["ownCopiesRestored"] == ["booking_form"]
    after = _documents(s)
    # The carried invoice and docket are off the booking; its own docket is the one in use again.
    assert after["tax_invoice_tally"] == ["VOIDED"]
    assert after["booking_form"] == ["ACTIVE", "VOIDED"]
    assert after["pan_card"] == before["pan_card"]
    restored = _sql(s, "SELECT di_document_id FROM auditcore.evidence WHERE tenant_id=:t AND journey_id=:j "
                       "AND document_type_key='booking_form' AND association_status='ACTIVE'", j=s.journey.journey_id)
    assert restored[0]["di_document_id"] != case["carried"][1]["di_document_id"]
    units = _sql(s, "SELECT queue_status FROM auditcore.p2_document_queue WHERE tenant_id=:t "
                    "AND queue_id = ANY(CAST(:q AS uuid[]))", q=[u["queue_id"] for u in case["carried"]])
    assert {u["queue_status"] for u in units} == {"CANCELLED"}
    # The files wait to be read again; the drop is open for its job, and the job is asked for.
    files = bu._files(s, case["bulk_id"])
    assert {(f["outcome"], f["group_key"], f["journey_id"], f["placed_journey_id"]) for f in files} == {
        ("PENDING", None, None, None)}
    with s.journey.engine.begin() as c:
        status = c.execute(text("SELECT status FROM auditcore.p2_bulk_uploads WHERE bulk_id=:b"),
                           {"b": case["bulk_id"]}).scalar_one()
        jobs = c.execute(text("SELECT count(*) FROM auditcore.p2_worker_jobs WHERE job_kind='BULK_UPLOAD' "
                              "AND tag=:tag AND status='PENDING'"), {"tag": f"{tenant}:{case['bulk_id']}"}).scalar_one()
    assert status == "SUBMITTED" and jobs == 1

    # The job, as the worker runs it: a journey per sale now.
    assert bu._run_upload(s, case["bulk_id"])["groups"] == 2
    files = {f["original_filename"]: f for f in bu._files(s, case["bulk_id"])}
    assert files["ASHA TRAVELS-3518.pdf"]["group_key"] == "stem:asha travels#3518"
    assert files["ASHA TRAVELS-3518.pdf"]["journey_id"] != files["ASHA TRAVELS-3834.pdf"]["journey_id"]
    assert s.journey.journey_id not in {f["journey_id"] for f in files.values()}

    # Nothing is done twice.
    again = run_bulk_join_undo(s.journey.engine, f"{tenant}:undo-commit", [entry])["bookings"][entry]
    assert again == {"skipped": "nothing left to undo"}
    assert _documents(s) == after
    with s.journey.engine.begin() as c:
        c.execute(text("DELETE FROM auditcore.p2_worker_jobs WHERE tag LIKE :tag"), {"tag": f"{tenant}:%"})


def test_a_join_of_one_sale_is_left_as_it_is(s):  # noqa: F811
    """A delivery file joined to its booking is what the drop is for: only a join of two sales
    or more is undone."""
    case = _joined(s, {"ASHA TRAVELS-3518.pdf": b"%PDF the delivery file", "Asha Travels KYC.pdf": b"%PDF its kyc"})
    entry = f"{case['booking_ref']}<{case['read_ref']}"
    before = _documents(s)
    out = run_bulk_join_undo(s.journey.engine, f"{s.journey.tenant_id}:undo-commit",
                             [entry, f"{case['booking_ref']}<NOPE-1", "NOPE-2<NOPE-1"])["bookings"]
    assert out[entry] == {"skipped": "the files joined carry one number: one sale, nothing to undo"}
    assert out[f"{case['booking_ref']}<NOPE-1"] == {
        "skipped": "no completed bulk join of that journey into this booking"}
    assert out["NOPE-2<NOPE-1"] == {"skipped": "no such booking"}
    assert _documents(s) == before
    assert {f["outcome"] for f in bu._files(s, case["bulk_id"])} == {"ADDED_TO_BOOKING"}
