"""DELETED_BY_MISTAKE: a booking the system deleted as a duplicate, and should not have, is asked
for again from the PC who uploaded it (2026-12-05).

A system deletion removes the journey, its pages in storage and its documents in Document
Intelligence (uc03_p2_journey_delete); the deletion record keeps the booking's details only. So
a booking deleted by mistake cannot be put back by the system: its file has to be uploaded once
more. Until now that was left to someone to tell the PC. Five such bookings stood on
5 Dec 2026 (ADI-RD-261029-015, ADI-RD-261124-007, ADI-RD-261124-008, ADI-SJ-261030-002,
UTK-JI-261026-008); four of them are bookings in the dealership's own register (the DMS booking
dump) that no journey carries.

For each deleted journey reference it is given (``reports``; none, nothing is done) the job:

- finds the system's completed deletion of that reference and the booking number it kept;
- does nothing when a journey on file carries that booking number (the booking is back), or
  when the journey kept at the deletion carries it (then the two were one booking);
- says what the dealership's register knows of the number (``inRegister``);
- raises one Task Manager task to the PC who uploaded the booking, at its outlet: which booking
  to upload again and why. One task per deletion, however often the job runs.

The task is the system's to close (``close_when_back``): the same-file check, which reads every
journey's booking numbers as its pages are read, closes it when a journey carries the number.
An Executive or Super Admin can cancel it (a booking cancelled at the dealership since).

What keeps the upload from being deleted again is the rule, not this job: two booking numbers
the register lists are two bookings (uc03_p2_same_file.known_two_bookings), and two sales told
apart by their papers are not joined on a receipt (two_sales_on_paper).

Started as worker job ``DELETED_BY_MISTAKE``. A DRY RUN unless the tag ends with "-commit". The
job row and the log carry references and booking numbers only -- no customer name.
"""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import Engine, text
from sqlalchemy.engine import Connection

from audit_core.db import set_tenant_context

logger = structlog.get_logger(__name__)

JOB = "DELETED_BY_MISTAKE"
TASK_TYPE = "BOOKING_DELETED_BY_MISTAKE"
SOURCE_TYPE = "JOURNEY_DELETION"
# Time for the PC to find the file and upload it.
_DUE = timedelta(days=3)
# A booking number as a form and the register both print it: at least this many digits.
_DIGITS = 7
_OPEN = ("READY", "IN_PROGRESS", "RETURNED")

_DELETION_SQL = """
    SELECT d.deletion_id, d.journey_id, d.journey_reference, d.customer_name, d.vehicle, d.model_name,
           d.booking_reference, d.dealer_id, d.outlet_id, d.outlet_name, d.pc_actor_id, d.pc_name,
           d.completed_at_utc, d.kept_journey_id, d.kept_journey_reference, d.deleted_by_role, d.deletion_kind
    FROM auditcore.p2_journey_deletions d
    WHERE d.tenant_id = :t AND d.journey_reference = :r AND d.deletion_status = 'COMPLETED'
    ORDER BY d.completed_at_utc DESC LIMIT 1
"""
# The journeys on file whose booking form, docket or any other paper prints that booking number.
_CARRIED_BY_SQL = """
    SELECT DISTINCT j.journey_id, j.journey_reference
    FROM auditcore.journey_document_extracted_fields f
    JOIN auditcore.evidence e
      ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id AND e.di_document_id = f.di_document_id
     AND e.association_status = 'ACTIVE'
    JOIN auditcore.journeys j ON j.tenant_id = f.tenant_id AND j.journey_id = f.journey_id
    WHERE f.tenant_id = :t AND f.field_key = 'booking_reference_number'
      AND regexp_replace(f.effective_value #>> '{}', '[^0-9]', '', 'g') = :digits
    ORDER BY j.journey_reference
"""
_REGISTER_SQL = """
    SELECT EXISTS (
        SELECT 1 FROM auditcore.p2_dms_dump_rows r
        WHERE r.tenant_id = :t AND r.dump_kind = 'BOOKING' AND r.dealer_id = :dealer
          AND regexp_replace(COALESCE(r.booking_number, ''), '[^0-9]', '', 'g') = :digits)
"""


def _digits(value: Any) -> str:
    """The number in a booking reference: its longest run of digits."""
    return max(re.findall(r"[0-9]+", str(value or "")), key=len, default="")


def _json(value: Any) -> str:
    return json.dumps(value, default=str, separators=(",", ":"))


def _look(connection: Connection, tenant_id: str, reference: str) -> dict[str, Any]:
    """What stands for one deleted journey reference: ASK (the PC is to be asked), or why not."""
    row = connection.execute(text(_DELETION_SQL), {"t": tenant_id, "r": reference}).mappings().one_or_none()
    if row is None:
        return {"deleted": reference, "outcome": "NOT_FOUND"}
    item: dict[str, Any] = {"deleted": reference, "bookingNumber": row["booking_reference"],
                            "kept": row["kept_journey_reference"], "deletedOn": row["completed_at_utc"].date().isoformat()}
    digits = _digits(row["booking_reference"])
    if str(row["deleted_by_role"] or "").upper() != "SYSTEM":
        return {**item, "outcome": "SKIPPED", "why": "deleted by a person, not by the system"}
    if len(digits) < _DIGITS:
        return {**item, "outcome": "SKIPPED", "why": "the deletion record kept no booking number"}
    carried = connection.execute(text(_CARRIED_BY_SQL), {"t": tenant_id, "digits": digits}).mappings().all()
    if any(str(c["journey_id"]) == str(row["kept_journey_id"]) for c in carried):
        return {**item, "outcome": "SKIPPED", "why": "the booking kept carries this booking number: one booking"}
    item["inRegister"] = bool(connection.execute(
        text(_REGISTER_SQL), {"t": tenant_id, "dealer": row["dealer_id"], "digits": digits}).scalar_one())
    if carried:
        return {**item, "outcome": "BACK", "as": [str(c["journey_reference"]) for c in carried]}
    return {**item, "outcome": "ASK", "row": dict(row), "digits": digits}


def _ask(connection: Connection, tenant_id: str, item: dict[str, Any], *, tag: str, now: datetime) -> bool:
    """Raise the PC's task for this deletion. False when it stands already."""
    from audit_core.task_manager import _event, _insert_task

    row = item["row"]
    kept = row["kept_journey_reference"]
    register = (" The dealership's booking register lists it as a booking of its own."
                if item.get("inRegister") else "")
    what = ", ".join(str(v) for v in (row["customer_name"], row["vehicle"] or row["model_name"]) if v)
    on = row["completed_at_utc"].strftime("%d %b %Y")
    task_id = _insert_task(connection, tenant_id=tenant_id, values={
        "scope": "OUTLET", "dealer_id": str(row["dealer_id"]) if row["dealer_id"] else None,
        "outlet_id": str(row["outlet_id"]) if row["outlet_id"] else None,
        "task_type": TASK_TYPE, "origin": "SYSTEM", "source_type": SOURCE_TYPE,
        "source_code": str(row["deletion_id"]), "dedupe_key": f"deleted-by-mistake:{row['deletion_id']}",
        "title": f"Upload again: booking {row['booking_reference']}" + (f" ({row['customer_name']})"
                                                                         if row["customer_name"] else ""),
        "description": (
            f"The system deleted your booking {row['journey_reference']} on {on}"
            + (f" as a duplicate of {kept}" if kept else "")
            + f". That was the system's mistake: it is a booking of its own.{register} Its pages are no longer "
            f"on file, so its file has to be uploaded once more: {what + ', ' if what else ''}booking number "
            f"{row['booking_reference']}. Upload it as a new booking. This task closes by itself when a booking "
            "with that booking number is on file."),
        "priority": "HIGH",
        "reference": {"deletedReference": row["journey_reference"], "deletionId": str(row["deletion_id"]),
                      "bookingNumber": row["booking_reference"], "bookingDigits": item["digits"],
                      "keptReference": kept, "keptJourneyId": str(row["kept_journey_id"] or "") or None,
                      "deletedOn": row["completed_at_utc"].date().isoformat(), "outletName": row["outlet_name"],
                      "inRegister": item.get("inRegister")},
        "assigned_role": "PC", "assigned_actor": str(row["pc_actor_id"]) if row["pc_actor_id"] else None,
        "assigned_name": row["pc_name"], "raised_by": "SYSTEM", "raised_role": "SYSTEM", "raised_name": "System",
        "protocol": "SYSTEM_VERIFIED", "expected_close_minutes": int(_DUE.total_seconds() // 60), "due": now + _DUE,
    })
    if task_id is None:
        return False
    _event(connection, tenant_id=tenant_id, task_id=task_id, event_type="RAISED", caller=None,
           details={"by": "SYSTEM", "job": tag, "deletedReference": row["journey_reference"]})
    return True


def close_when_back(connection: Connection, *, tenant_id: str, journey_id: UUID, journey_reference: str | None,
                    booking_numbers: frozenset[str] | set[str]) -> int:
    """Close the tasks asking for a booking deleted by mistake whose booking number this journey
    carries: the booking is on file again. Never the journey that was kept at that deletion.
    Called where a journey's booking numbers are read (the same-file check); never raises."""
    digits = sorted({d for number in booking_numbers if len(d := _digits(number)) >= _DIGITS})
    if not digits:
        return 0
    try:
        with connection.begin_nested():
            from audit_core.task_manager import _event

            rows = connection.execute(
                text("""
                    UPDATE auditcore.p2_tasks t
                    SET task_status = 'VERIFIED_COMPLETE', verified_at_utc = now(), action_completed_at_utc = now(),
                        completion_result = t.completion_result || CAST(:result AS jsonb), updated_at_utc = now()
                    WHERE t.tenant_id = :t AND t.task_type = :type AND t.task_status = ANY(:open)
                      AND t.reference ->> 'bookingDigits' = ANY(:digits)
                      AND COALESCE(t.reference ->> 'keptJourneyId', '') <> :journey
                    RETURNING t.task_id
                """),
                {"t": tenant_id, "type": TASK_TYPE, "open": list(_OPEN), "digits": digits, "journey": str(journey_id),
                 "result": _json({"outcome": "DONE", "journeyId": str(journey_id),
                                  "journeyReference": journey_reference})},
            ).scalars().all()
            for task_id in rows:
                _event(connection, tenant_id=tenant_id, task_id=task_id, event_type="COMPLETED", caller=None,
                       details={"by": "SYSTEM", "journeyReference": journey_reference})
            return len(rows)
    except Exception:
        logger.warning("deleted_by_mistake_close_failed", tenant_id=tenant_id, journey_id=str(journey_id),
                       exc_info=True)
        return 0


def _shown(item: dict[str, Any], outcome: str | None = None) -> dict[str, Any]:
    return {k: v for k, v in {**item, "outcome": outcome or item["outcome"]}.items() if k not in ("row", "digits")}


def run_deleted_by_mistake(engine: Engine, tag: str, reports: list[str] | None) -> dict[str, Any]:
    """DELETED_BY_MISTAKE for ``tag`` (``<tenant_id>:<label>``, "-commit" to act) and the deleted
    journey references in ``reports``."""
    tenant_id, _, label = str(tag).partition(":")
    if not tenant_id or not label:
        raise ValueError(f"expected <tenant_id>:<label>, got {tag!r}")
    commit = label.endswith("-commit")
    now = datetime.now(UTC)
    references = sorted({r.strip() for r in (reports or []) if r and r.strip()})
    totals = {"commit": commit, "given": len(references), "would_ask": 0, "asked": 0, "already_asked": 0,
              "back": 0, "skipped": 0, "not_found": 0, "failed": 0}
    items: list[dict[str, Any]] = []
    for reference in references:
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                item = _look(connection, tenant_id, reference)
                outcome = item["outcome"]
                if outcome == "ASK":
                    if not commit:
                        outcome = "WOULD_ASK"
                    else:
                        outcome = "ASKED" if _ask(connection, tenant_id, item, tag=tag, now=now) else "ALREADY_ASKED"
        except Exception as exc:
            totals["failed"] += 1
            items.append({"deleted": reference, "outcome": "FAILED", "why": f"{type(exc).__name__}: {exc}"[:300]})
            logger.warning("deleted_by_mistake_failed", tenant_id=tenant_id, tag=tag, reference=reference,
                           exc_info=True)
            continue
        totals[{"WOULD_ASK": "would_ask", "ASKED": "asked", "ALREADY_ASKED": "already_asked", "BACK": "back",
                "SKIPPED": "skipped", "NOT_FOUND": "not_found"}[outcome]] += 1
        items.append(_shown(item, outcome))
        logger.info("deleted_by_mistake_item", tenant_id=tenant_id, tag=tag, **_shown(item, outcome))
    logger.info("deleted_by_mistake_finished", tenant_id=tenant_id, tag=tag, **totals)
    return {**totals, "items": items}


__all__ = ["JOB", "TASK_TYPE", "close_when_back", "run_deleted_by_mistake"]
