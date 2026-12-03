"""VEHICLE_PAPER_MOVE (2026-12-03): a paper of one vehicle scanned into the file of another
vehicle is moved to its own vehicle's booking by the system.

Live 3 Dec 2026, ADI-BO-261203-009 and ADI-BO-261203-010: one customer's two vehicles, each
booking with its own invoice (chassis ...T1K94012 and ...T5K44202). Page 6 of the second
vehicle's file is the RTO receipt of the first vehicle. The duplicate check found the chassis on
both bookings and gave the Team Lead a task. Product owner, 3 Dec: the Team Lead is not to move
it -- the system is (and 2026-11-17: PCs' filing can't be relied on; it is for the system to
handle).

What is moved
A paper is moved only when all of this holds (``uc03_duplicate_booking_detection.other_vehicle_paper``
finds the pair; the rest is checked here):
- the booking holding it (the holder) has its own vehicle: its vehicle invoice prints one chassis;
- the paper -- an insurance cover, an RC or an RTO receipt, in use on the holder -- prints another
  chassis, which is the one chassis on the vehicle invoice of one other booking of the same
  dealership (the owner);
- the two chassis are clearly two vehicles: more than ``_MISREAD_EDITS`` characters apart. Stock
  of one dealership runs in near-consecutive chassis numbers, so a chassis one or two characters
  from the holder's own can be the holder's own paper misread: that stays with the Team Lead
  (the finding says which paper);
- the holder's own chassis is on at least as many of its vehicle papers (invoice, insurance, RC,
  RTO receipt) as the other chassis is: when more of its papers print the other chassis, it is
  not clear which paper is the stray one, and the Team Lead decides;
- the paper is not in the holder's customer's name while the owner is another customer: an
  insurance cover or RC naming this booking's customer for another customer's invoiced vehicle
  is not a filing slip but something for the Team Lead to look at (the finding stays);
- neither booking is cancelled, a duplicate or review-complete, and the paper's page is read.

How
- The stored page goes to the owner as an upload of its own, byte for byte, and is read there
  like any upload (uc03_duplicate_merge._copy_unit). It is read once more, on purpose: a
  document's reading belongs to one booking only (evidence is unique per Document Intelligence
  document), and the holder keeps its record of the page, voided -- so the reading cannot be
  moved as it is when a whole duplicate booking is deleted. When the owner already holds that
  kind of paper printing the same chassis, nothing is added there.
- The page is then taken off the holder (uc03_p2_page_removal.take_page_off_journey): its
  document is voided there, never deleted; the stored file is not touched.
- Both bookings' histories say what moved, from where, to where and why; both bookings' checks
  run again, so the finding closes by itself and the holder shows the paper it now lacks.
- Idempotent: the upload on the owner is fixed per page, and a page already off the holder is
  not found again.

Worker job ``VEHICLE_PAPER_MOVE``: tag ``<tenant_id>:<label>``; reports the references of the
bookings to look at (as holder or as owner), or none for every booking whose files show more than
one vehicle. A DRY RUN (what it would move, nothing changed) unless the label ends with
"-commit". The duplicate check asks for it by itself for the booking it has just found holding
such a paper (``request_move``); that job runs with no dry run before it
(uc03_p2_worker.dry_run_missing): nobody is there to read one, and what it may do is fixed above.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import Connection, Engine, text

from audit_core.db import set_tenant_context

logger = structlog.get_logger(__name__)

JOB = "VEHICLE_PAPER_MOVE"
ACTOR = "SYSTEM:VEHICLE_PAPER_MOVE"
EVENT = "VEHICLE_PAPER_MOVED"
PLANNER = "p2-worker:vehicle-paper"
_LABEL = "vehicle-paper-"
# A chassis this close to the holder's own can be the holder's own paper misread.
_MISREAD_EDITS = 2
_REASK_MINUTES = 30
_PAPER_NAMES = {"rto_challan": "RTO receipt", "insurance_cover": "insurance cover", "vehicle_rc": "RC"}

_HOLDER_UNITS_SQL = """
    SELECT DISTINCT ON (q.queue_id) e.evidence_id, e.document_type_key, q.queue_id, q.batch_id, q.unit_kind,
           q.page_number, q.page_numbers, q.page_object_key, q.di_document_id, b.original_filename,
           b.content_type, b.uploaded_by_actor_id
    FROM auditcore.evidence e
    JOIN auditcore.journey_document_extracted_fields f
      ON f.tenant_id = e.tenant_id AND f.journey_id = e.journey_id AND f.di_document_id = e.di_document_id
     AND f.field_key IN ('chassis_number', 'vin_number')
     AND right(upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')), :tail) = :chassis
    JOIN auditcore.p2_document_queue q
      ON q.tenant_id = e.tenant_id AND q.journey_id = e.journey_id AND q.di_document_id = e.di_document_id
    JOIN auditcore.p2_upload_batches b ON b.tenant_id = q.tenant_id AND b.batch_id = q.batch_id
    WHERE e.tenant_id = :t AND e.journey_id = :j AND e.association_status = 'ACTIVE'
      AND e.document_type_key = ANY(:kinds)
      AND q.queue_status IN ('READY', 'NEEDS_REVIEW', 'SUPPORTING') AND q.page_object_key IS NOT NULL
    ORDER BY q.queue_id, q.updated_at_utc DESC
"""
_SUPPORT_SQL = """
    SELECT right(upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')), :tail) AS chassis,
           count(DISTINCT e.evidence_id) AS papers
    FROM auditcore.evidence e
    JOIN auditcore.journey_document_extracted_fields f
      ON f.tenant_id = e.tenant_id AND f.journey_id = e.journey_id AND f.di_document_id = e.di_document_id
     AND f.field_key IN ('chassis_number', 'vin_number')
     AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
    WHERE e.tenant_id = :t AND e.journey_id = :j AND e.association_status = 'ACTIVE'
      AND e.document_type_key IN ('customer_invoice_dms', 'tax_invoice_tally', 'insurance_cover', 'vehicle_rc',
                                  'rto_challan')
    GROUP BY 1
"""
# The person a paper names (an RTO receipt names none that is read).
_PAPER_NAME_SQL = """
    SELECT f.effective_value #>> '{}'
    FROM auditcore.journey_document_extracted_fields f
    WHERE f.tenant_id = :t AND f.journey_id = :j AND f.di_document_id = :d
      AND f.field_key IN ('insured_name', 'owner_name')
      AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
    LIMIT 1
"""
_CUSTOMER_SQL = """
    SELECT customer_name FROM auditcore.p2_journey_file_identity WHERE tenant_id = :t AND journey_id = :j
"""
_OWNER_HOLDS_SQL = """
    SELECT EXISTS (
        SELECT 1 FROM auditcore.evidence e
        JOIN auditcore.journey_document_extracted_fields f
          ON f.tenant_id = e.tenant_id AND f.journey_id = e.journey_id AND f.di_document_id = e.di_document_id
         AND f.field_key IN ('chassis_number', 'vin_number')
         AND right(upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')), :tail) = :chassis
        WHERE e.tenant_id = :t AND e.journey_id = :j AND e.association_status = 'ACTIVE'
          AND e.document_type_key = :kind)
"""
_JOURNEY_SQL = """
    SELECT j.journey_id, j.journey_reference, j.created_by_actor_id, j.dealer_id,
           (j.review_completed_at_utc IS NOT NULL
            OR EXISTS (SELECT 1 FROM auditcore.journey_stage_states s
                       WHERE s.tenant_id = j.tenant_id AND s.journey_id = j.journey_id AND s.stage_code = 'BOOKING'
                         AND s.business_status IN ('BOOKING_CANCELLED', 'DUPLICATE_BOOKING'))) AS settled
    FROM auditcore.journeys j
    WHERE j.tenant_id = :t AND (j.journey_id = :j OR j.journey_reference = :r)
"""


def move_tag(tenant_id: str, journey_reference: str) -> str:
    """The job the duplicate check asks for, for one booking."""
    return f"{tenant_id}:{_LABEL}{journey_reference}-commit"


def is_system_move_tag(tag: Any) -> bool:
    """A job the duplicate check itself asked for (``move_tag``): it runs with no dry run
    before it (uc03_p2_worker.dry_run_missing)."""
    _, sep, label = str(tag or "").partition(":")
    return bool(sep) and label.startswith(_LABEL) and label.endswith("-commit")


def _parse(tag: str) -> tuple[str, str, bool]:
    tenant_id, sep, label = (tag or "").strip().partition(":")
    if not sep or not tenant_id.strip() or not label.strip():
        raise ValueError(f"{JOB}: tag must be '<tenant_id>:<label>' (label ending -commit to move)")
    return tenant_id.strip(), label.strip(), label.strip().endswith("-commit")


def _journey(connection: Connection, tenant_id: str, *, journey_id: UUID | None = None,
             reference: str | None = None) -> dict[str, Any] | None:
    row = connection.execute(text(_JOURNEY_SQL), {"t": tenant_id, "j": journey_id, "r": reference}).mappings().first()
    return dict(row) if row else None


def _pairs(connection: Connection, tenant_id: str, journey_id: UUID) -> list[tuple[UUID, str]]:
    """The other bookings of the dealership that carry one of this booking's chassis, each with
    that chassis (its last characters, as the duplicate check compares them)."""
    from audit_core.uc03_duplicate_booking_detection import (
        _CHASSIS_TAIL,
        _SHARED_NUMBERS_SQL,
        _booking_numbers,
        _usable_number,
    )

    own = _booking_numbers(connection, tenant_id=tenant_id, journey_id=journey_id)
    if not own["C"]:
        return []
    dealer_id = connection.execute(
        text("SELECT dealer_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
        {"t": tenant_id, "j": journey_id},
    ).scalar_one_or_none()
    rows = connection.execute(
        text(_SHARED_NUMBERS_SQL),
        {"tenant_id": tenant_id, "journey_id": journey_id, "dealer_id": dealer_id, "chassis": sorted(own["C"]),
         "bookings": [], "receipts": []},
    ).mappings().all()
    out: set[tuple[UUID, str]] = set()
    for row in rows:
        number = str(row["number"] or "")
        if row["kind"] == "C" and _usable_number("C", number):
            out.add((UUID(str(row["journey_id"])), number[-_CHASSIS_TAIL:]))
    return sorted(out, key=lambda p: (str(p[0]), p[1]))


def plan(connection: Connection, *, tenant_id: str, journey_id: UUID) -> list[dict[str, Any]]:
    """The papers to move for this booking, as holder or as owner: each with its holder, its
    owner, the chassis, the page and what to do -- MOVE, TAKE_OFF (the owner already holds that
    paper of that chassis) or SKIP with why. Nothing is changed."""
    from audit_core.uc03_duplicate_booking_detection import (
        _CHASSIS_TAIL,
        other_vehicle_paper,
    )
    from audit_core.uc03_p2_file_identity import _edits, names_match

    items: list[dict[str, Any]] = []
    seen: set[UUID] = set()
    for other_id, chassis in _pairs(connection, tenant_id, journey_id):
        found = other_vehicle_paper(connection, tenant_id=tenant_id, journey_id=journey_id,
                                    other_journey_id=other_id, chassis=chassis)
        if not found:
            continue
        holder = _journey(connection, tenant_id, journey_id=found["holder"])
        owner = _journey(connection, tenant_id, journey_id=found["owner"])
        if holder is None or owner is None:
            continue
        why = None
        if holder["settled"] or owner["settled"]:
            why = "a booking of the two is cancelled, a duplicate or review-complete"
        elif _edits(chassis, str(found["holderChassis"]), _MISREAD_EDITS + 1) <= _MISREAD_EDITS:
            why = (f"chassis ...{chassis} is {_MISREAD_EDITS} characters or fewer from the holder's own "
                   f"(...{found['holderChassis']}): it can be the holder's own paper misread")
        else:
            support = {str(r["chassis"]): int(r["papers"]) for r in connection.execute(
                text(_SUPPORT_SQL), {"t": tenant_id, "j": holder["journey_id"], "tail": _CHASSIS_TAIL},
            ).mappings().all()}
            if support.get(chassis, 0) > support.get(str(found["holderChassis"]), 0):
                why = (f"more of the holder's vehicle papers print ...{chassis} ({support.get(chassis, 0)}) than "
                       f"its own ...{found['holderChassis']} ({support.get(str(found['holderChassis']), 0)}): "
                       "not clear which paper is the stray one")
        units = connection.execute(
            text(_HOLDER_UNITS_SQL),
            {"t": tenant_id, "j": holder["journey_id"], "kinds": list(found["papers"]), "tail": _CHASSIS_TAIL,
             "chassis": chassis},
        ).mappings().all()
        customers = [connection.execute(text(_CUSTOMER_SQL), {"t": tenant_id, "j": j["journey_id"]}).scalar_one_or_none()
                     for j in (holder, owner)]
        for unit in units:
            if unit["queue_id"] in seen:
                continue
            seen.add(unit["queue_id"])
            item = {"holder": holder, "owner": owner, "chassis": chassis, "holderChassis": found["holderChassis"],
                    "unit": dict(unit), "kind": str(unit["document_type_key"]),
                    "pages": [int(p) for p in (unit["page_numbers"] or [unit["page_number"]])]}
            named = None if why else connection.execute(
                text(_PAPER_NAME_SQL), {"t": tenant_id, "j": holder["journey_id"], "d": unit["di_document_id"]},
            ).scalar_one_or_none()
            if (named and customers[0] and not names_match(customers[0], customers[1])
                    and names_match(named, customers[0]) and not names_match(named, customers[1])):
                item.update(action="SKIP", why="the paper is in the holder's customer's name and the vehicle is "
                                               "another customer's: not a filing slip")
            elif why:
                item.update(action="SKIP", why=why)
            elif connection.execute(
                    text(_OWNER_HOLDS_SQL), {"t": tenant_id, "j": owner["journey_id"], "tail": _CHASSIS_TAIL,
                                             "chassis": chassis, "kind": unit["document_type_key"]}).scalar_one():
                item.update(action="TAKE_OFF", why="the owner already holds that paper of that chassis")
            else:
                item.update(action="MOVE")
            items.append(item)
    return items


def _shown(item: dict[str, Any], outcome: str) -> dict[str, Any]:
    """References, the paper's kind, pages and chassis ends only: never a name or a file's name."""
    return {"holder": item["holder"]["journey_reference"], "owner": item["owner"]["journey_reference"],
            "paper": item["kind"], "pages": item["pages"], "chassis": f"...{item['chassis']}",
            "holderChassis": f"...{item['holderChassis']}", "outcome": outcome,
            **({"why": item["why"]} if item.get("why") else {})}


def _carry_out(engine: Engine, tenant_id: str, item: dict[str, Any], *, tag: str, now: datetime) -> str:
    """Move one paper (or only take it off the holder). MOVED or TAKEN_OFF."""
    from audit_core.uc03_duplicate_merge import _copy_unit
    from audit_core.uc03_p2_page_removal import take_page_off_journey
    from audit_core.uc03_p2_runtime import note_facts_changed

    holder, owner, unit = item["holder"], item["owner"], item["unit"]
    paper = _PAPER_NAMES.get(item["kind"], item["kind"].replace("_", " "))
    why = (f"The {paper} of chassis ...{item['chassis']} was filed on {holder['journey_reference']}, whose own "
           f"vehicle is ...{item['holderChassis']}: moved to the booking of that vehicle")
    outcome = "TAKEN_OFF"
    if item["action"] == "MOVE":
        # Under the person who put the page in (product owner 2026-11-24), as a carried page is.
        target = {**owner, "created_by_actor_id": unit.get("uploaded_by_actor_id") or owner["created_by_actor_id"]}
        source = {"journey_id": holder["journey_id"], "journey_reference": holder["journey_reference"]}
        _copy_unit(engine, tenant_id, target, source, unit, tag=tag, now=now, why=why)  # the same upload on a retry
        outcome = "MOVED"
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        take_page_off_journey(
            connection, tenant_id=tenant_id, journey_id=holder["journey_id"], unit=unit, actor_id=ACTOR,
            activity_type=EVENT,
            activity_details={"documentType": item["kind"], "pages": item["pages"],
                              "from": holder["journey_reference"], "to": owner["journey_reference"],
                              "chassis": f"...{item['chassis']}", "by": "Verigence", "why": why, "job": tag,
                              "addedToOwner": item["action"] == "MOVE"},
            status_reason=(f"Moved to {owner['journey_reference']}: the {paper} of that booking's vehicle "
                           f"(chassis ...{item['chassis']}), not this one's"),
            correlation_id=f"p2-vehicle-paper:{unit['queue_id']}",
        )
        for journey in (holder, owner):
            note_facts_changed(connection, tenant_id=tenant_id, journey_id=journey["journey_id"], reason=EVENT)
    logger.info("p2_vehicle_paper_moved", tenant_id=tenant_id, tag=tag, **_shown(item, outcome))
    return outcome


def request_move(connection: Connection, *, tenant_id: str, holder_journey_id: UUID) -> bool:
    """From the duplicate check, on finding a booking that holds a paper of another booking's
    vehicle: ask for the move, for that booking only, when there is a paper this job would move
    (``plan``) and no such job waits, runs or was asked for in the last ``_REASK_MINUTES``.
    Never raises: the check that calls it must not fail on it."""
    try:
        with connection.begin_nested():
            movable = [i for i in plan(connection, tenant_id=tenant_id, journey_id=holder_journey_id)
                       if i["action"] != "SKIP" and str(i["holder"]["journey_id"]) == str(holder_journey_id)]
            if not movable:
                return False
            reference = str(movable[0]["holder"]["journey_reference"])
            asked = connection.execute(
                text(
                    """
                    INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by)
                    SELECT CAST(:k AS varchar), CAST(:tag AS varchar), CAST(:reports AS text[]), CAST(:by AS varchar)
                    WHERE NOT EXISTS (
                        SELECT 1 FROM auditcore.p2_worker_jobs
                        WHERE job_kind = CAST(:k AS varchar) AND tag = CAST(:tag AS varchar)
                          AND (status IN ('PENDING', 'RUNNING')
                               OR requested_at_utc > now() - make_interval(mins => :reask)))
                    RETURNING job_id
                    """
                ),
                {"k": JOB, "tag": move_tag(tenant_id, reference), "reports": [reference], "by": PLANNER,
                 "reask": _REASK_MINUTES},
            ).scalar_one_or_none()
        if asked:
            logger.info("p2_vehicle_paper_move_asked", tenant_id=tenant_id, journey_reference=reference,
                        papers=len(movable))
        return bool(asked)
    except Exception:
        logger.warning("p2_vehicle_paper_move_not_asked", tenant_id=tenant_id, journey_id=str(holder_journey_id),
                       exc_info=True)
        return False


def run_vehicle_paper_move(engine: Engine, tag: str, reports: list[str]) -> dict[str, Any]:
    tenant_id, _label, commit = _parse(tag)
    references = [str(r).strip() for r in reports or [] if str(r).strip()]
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        if references:
            rows = connection.execute(
                text("SELECT journey_id, journey_reference FROM auditcore.journeys WHERE tenant_id=:t "
                     "AND journey_reference = ANY(:r) ORDER BY journey_reference"),
                {"t": tenant_id, "r": references},
            ).mappings().all()
        else:
            # Every booking whose files show more than one vehicle (the file identity check).
            rows = connection.execute(
                text("SELECT j.journey_id, j.journey_reference FROM auditcore.p2_journey_file_identity i "
                     "JOIN auditcore.journeys j ON j.tenant_id=i.tenant_id AND j.journey_id=i.journey_id "
                     "WHERE i.tenant_id=:t AND i.checks @> CAST(:check AS jsonb) ORDER BY j.journey_reference"),
                {"t": tenant_id, "check": '[{"check": "MULTIPLE_VEHICLES"}]'},
            ).mappings().all()
    now = datetime.now(UTC)
    items: list[dict[str, Any]] = []
    totals = {"bookings": len(rows), "would_move": 0, "would_take_off": 0, "moved": 0, "taken_off": 0,
              "skipped": 0, "failed": 0}
    done: set[str] = set()
    for row in rows:
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                planned = plan(connection, tenant_id=tenant_id, journey_id=UUID(str(row["journey_id"])))
        except Exception:
            totals["failed"] += 1
            logger.warning("vehicle_paper_move_plan_failed", tag=tag, reference=row["journey_reference"],
                           exc_info=True)
            continue
        for item in planned:
            key = str(item["unit"]["queue_id"])
            if key in done:
                continue
            done.add(key)
            if item["action"] == "SKIP":
                totals["skipped"] += 1
                items.append(_shown(item, "SKIPPED"))
            elif not commit:
                totals["would_move" if item["action"] == "MOVE" else "would_take_off"] += 1
                items.append(_shown(item, "WOULD_MOVE" if item["action"] == "MOVE" else "WOULD_TAKE_OFF"))
            else:
                try:
                    outcome = _carry_out(engine, tenant_id, item, tag=tag, now=now)
                    totals["taken_off" if outcome == "TAKEN_OFF" else "moved"] += 1
                    items.append(_shown(item, outcome))
                except Exception as exc:  # one paper never stops the others
                    totals["failed"] += 1
                    items.append({**_shown(item, "FAILED"), "why": f"{type(exc).__name__}: {exc}"[:300]})
                    logger.warning("vehicle_paper_move_failed", tag=tag, **_shown(item, "FAILED"), exc_info=True)
    found = {str(r["journey_reference"]) for r in rows}
    result = {"commit": commit, **totals, "notFound": [r for r in references if r not in found], "items": items}
    logger.info("vehicle_paper_move_finished", tag=tag, tenant_id=tenant_id, commit=commit, **totals)
    return result


__all__ = ["JOB", "PLANNER", "is_system_move_tag", "move_tag", "plan", "request_move", "run_vehicle_paper_move"]
