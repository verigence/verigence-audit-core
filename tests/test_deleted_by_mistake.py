"""DELETED_BY_MISTAKE: a booking the system deleted as a duplicate by mistake is asked for again
from the PC who uploaded it, and the task closes when the booking is on file (2026-12-05)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from conftest import delete_tenant_data
from p2_support import (
    P2Journey,
    add_evidence,
    add_extracted_field,
    create_p2_journey,
    database_engine,
)
from sqlalchemy import text

from audit_core.db import set_tenant_context
from audit_core.uc03_deleted_by_mistake import (
    TASK_TYPE,
    close_when_back,
    run_deleted_by_mistake,
)
from audit_core.uc03_p2_same_file import sync_same_file_detection

DELETED, KEPT_NUMBER, NUMBER = "ADI-XX-261029-015", "B-13351932", "B-13351970"


@pytest.fixture
def kept():
    """The booking kept at the deletion: it carries its own booking number."""
    engine = database_engine()
    journey = create_p2_journey(engine, prefix="mistake")
    _form(journey, KEPT_NUMBER)
    try:
        yield journey
    finally:
        delete_tenant_data(engine, journey.tenant_id)
        engine.dispose()


def _sql(journey: P2Journey, statement: str, **params) -> list[dict]:
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        result = connection.execute(text(statement), {"t": journey.tenant_id, **params})
        return [dict(r) for r in result.mappings().all()] if result.returns_rows else []


def _another(base: P2Journey, reference: str) -> P2Journey:
    """Another journey of the same outlet."""
    [customer] = _sql(base, "INSERT INTO auditcore.customers (tenant_id, dealer_id, outlet_id, customer_type_code, "
                            "display_name) VALUES (:t, :d, :o, 'INDIVIDUAL', 'P2 Customer') RETURNING customer_id",
                      d=base.dealer_id, o=base.outlet_id)
    [journey] = _sql(base, "INSERT INTO auditcore.journeys (tenant_id, dealer_id, outlet_id, customer_id, "
                           "journey_reference) VALUES (:t, :d, :o, :c, :r) RETURNING journey_id",
                     d=base.dealer_id, o=base.outlet_id, c=customer["customer_id"], r=reference)
    return P2Journey(engine=base.engine, tenant_id=base.tenant_id, journey_id=UUID(str(journey["journey_id"])),
                     actor_id=base.actor_id, dealer_id=base.dealer_id, outlet_id=base.outlet_id,
                     customer_id=UUID(str(customer["customer_id"])))


def _form(journey: P2Journey, number: str) -> None:
    form = uuid4()
    add_evidence(journey, di_document_id=form, document_type_key="booking_form")
    add_extracted_field(journey, di_document_id=form, field_key="booking_reference_number", value=number)
    add_extracted_field(journey, di_document_id=form, field_key="customer_phone", value="98765 43210")


def _deleted(kept: P2Journey, *, reference: str = DELETED, number: str | None = NUMBER, role: str = "SYSTEM") -> UUID:
    deletion_id = uuid4()
    _sql(kept, "INSERT INTO auditcore.p2_journey_deletions (deletion_id, tenant_id, journey_id, journey_reference, "
               "customer_name, dealer_id, dealer_name, outlet_id, outlet_name, pc_actor_id, pc_name, vehicle, "
               "current_stage, journey_created_at_utc, document_count, reason, deleted_by_actor_id, deleted_by_role, "
               "deletion_status, completed_at_utc, deletion_kind, booking_reference, model_name, kept_journey_id, "
               "kept_journey_reference) VALUES (:id, :t, :j, :r, 'ASHA TRAVELS', :d, 'Dealer', :o, 'Outlet', :pc, "
               "'Ravi PC', 'MAXX HD', 'BOOKING_DOCUMENT_UPLOAD', :created, 9, 'Duplicate booking', :role, :role, "
               "'COMPLETED', :done, 'SAME_FILE', :n, 'MAXX HD', :kept, 'KEPT-REF')",
         id=deletion_id, j=uuid4(), r=reference, d=kept.dealer_id, o=kept.outlet_id, pc=kept.actor_id,
         created=datetime.now(UTC) - timedelta(days=30), done=datetime.now(UTC) - timedelta(days=18), role=role,
         n=number, kept=kept.journey_id)
    return deletion_id


def _tasks(kept: P2Journey) -> list[dict]:
    return _sql(kept, "SELECT task_id, task_status, title, description, assigned_actor_id, assigned_role_code, "
                      "scope_kind, outlet_id, completion_protocol, priority, due_at_utc, reference, completion_result "
                      "FROM auditcore.p2_tasks WHERE tenant_id=:t AND task_type=:type ORDER BY created_at_utc",
                type=TASK_TYPE)


def _run(kept: P2Journey, *references: str, commit: bool = False) -> dict:
    return run_deleted_by_mistake(kept.engine, f"{kept.tenant_id}:look{'-commit' if commit else ''}", list(references))


def test_the_pc_who_uploaded_the_booking_is_asked_for_its_file_once(kept):
    deletion_id = _deleted(kept)
    look = _run(kept, DELETED)
    assert (look["would_ask"], look["asked"]) == (1, 0) and not _tasks(kept)
    assert look["items"] == [{"deleted": DELETED, "bookingNumber": NUMBER, "kept": "KEPT-REF", "inRegister": False,
                              "deletedOn": look["items"][0]["deletedOn"], "outcome": "WOULD_ASK"}]

    out = _run(kept, DELETED, commit=True)
    assert (out["asked"], out["failed"]) == (1, 0)
    [task] = _tasks(kept)
    assert task["task_status"] == "READY" and task["completion_protocol"] == "SYSTEM_VERIFIED"
    assert (task["assigned_actor_id"], task["assigned_role_code"], task["scope_kind"]) == (kept.actor_id, "PC", "OUTLET")
    assert str(task["outlet_id"]) == str(kept.outlet_id) and task["priority"] == "HIGH" and task["due_at_utc"]
    assert task["title"] == f"Upload again: booking {NUMBER} (ASHA TRAVELS)"
    assert DELETED in task["description"] and "KEPT-REF" in task["description"] and NUMBER in task["description"]
    assert task["reference"]["deletionId"] == str(deletion_id) and task["reference"]["bookingDigits"] == "13351970"

    again = _run(kept, DELETED, commit=True)
    assert (again["asked"], again["already_asked"]) == (0, 1) and len(_tasks(kept)) == 1


def test_the_register_is_named_when_it_lists_the_booking(kept):
    _deleted(kept)
    dump_id = uuid4()
    _sql(kept, "INSERT INTO auditcore.p2_dms_dumps (tenant_id, dump_id, dump_kind, dealer_id, business_date, "
               "period_month, file_name, file_format, row_count, uploaded_by) "
               "VALUES (:t, :id, 'BOOKING', :d, '2026-11-28', '2026-11-01', 'Booking.xlsx', 'DMS', 1, 'u')",
         id=dump_id, d=kept.dealer_id)
    _sql(kept, "INSERT INTO auditcore.p2_dms_dump_rows (tenant_id, dump_id, row_no, dump_kind, dealer_id, "
               "booking_number, outcome) VALUES (:t, :id, 1, 'BOOKING', :d, :n, 'MISSING')",
         id=dump_id, d=kept.dealer_id, n=NUMBER)
    assert _run(kept, DELETED)["items"][0]["inRegister"] is True
    _run(kept, DELETED, commit=True)
    assert "booking register lists it" in _tasks(kept)[0]["description"]


def test_nothing_is_asked_where_the_deletion_was_no_mistake_or_cannot_be_named(kept):
    _deleted(kept, reference="SAME-OTF", number=KEPT_NUMBER)       # the kept booking carries that number
    _deleted(kept, reference="NO-NUMBER", number=None)
    _deleted(kept, reference="BY-A-PERSON", role="TL")
    out = _run(kept, "SAME-OTF", "NO-NUMBER", "BY-A-PERSON", "NEVER-DELETED", commit=True)
    assert (out["skipped"], out["not_found"], out["asked"]) == (3, 1, 0) and not _tasks(kept)
    why = {i["deleted"]: i.get("why") for i in out["items"]}
    assert why["SAME-OTF"] == "the booking kept carries this booking number: one booking"
    assert why["NO-NUMBER"] == "the deletion record kept no booking number"
    assert why["BY-A-PERSON"] == "deleted by a person, not by the system"


def test_the_task_closes_by_itself_when_the_booking_is_on_file_again(kept):
    _deleted(kept)
    _run(kept, DELETED, commit=True)
    # The kept booking is read again: it does not carry the number, and nothing closes on it.
    with kept.engine.begin() as connection:
        set_tenant_context(connection, kept.tenant_id)
        sync_same_file_detection(connection, tenant_id=kept.tenant_id, journey_id=kept.journey_id, correlation_id="t")
        assert close_when_back(connection, tenant_id=kept.tenant_id, journey_id=kept.journey_id,
                               journey_reference="KEPT-REF", booking_numbers={NUMBER}) == 0   # never the kept one
    assert _tasks(kept)[0]["task_status"] == "READY"

    back = _another(kept, "BACK-REF")
    _form(back, "B 13351970")
    with kept.engine.begin() as connection:
        set_tenant_context(connection, kept.tenant_id)
        sync_same_file_detection(connection, tenant_id=kept.tenant_id, journey_id=back.journey_id, correlation_id="t")
    [task] = _tasks(kept)
    assert task["task_status"] == "VERIFIED_COMPLETE"
    assert task["completion_result"]["outcome"] == "DONE"
    assert task["completion_result"]["journeyId"] == str(back.journey_id)
    events = _sql(kept, "SELECT event_type FROM auditcore.p2_task_events WHERE tenant_id=:t AND task_id=:id "
                        "ORDER BY created_at_utc", id=task["task_id"])
    assert [e["event_type"] for e in events] == ["RAISED", "COMPLETED"]
    # Asked for again afterwards: the booking is back, nothing is raised.
    out = _run(kept, DELETED, commit=True)
    assert (out["back"], out["asked"]) == (1, 0) and out["items"][0]["as"]
