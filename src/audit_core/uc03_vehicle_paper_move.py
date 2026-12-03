"""VEHICLE_PAPER_MOVE (2026-12-03): a paper of one vehicle scanned into the file of another
vehicle is moved to its own vehicle's booking by the system.

Live 3 Dec 2026, ADI-BO-261203-009 and ADI-BO-261203-010: one customer's two vehicles, each
booking with its own invoice (chassis ...T1K94012 and ...T5K44202). Page 6 of the second
vehicle's file is the RTO receipt of the first vehicle. The duplicate check found the chassis on
both bookings and gave the Team Lead a task. Product owner, 3 Dec: the Team Lead is not to move
it -- the system is (and 2026-11-17: PCs' filing can't be relied on; it is for the system to
handle).

What is moved
A paper is moved only when all of this holds:
- the booking holding it (the holder) has its own vehicle: its vehicle invoice prints one chassis;
- the paper -- an insurance cover, RC, RTO receipt, gate pass, accessory invoice, Form 21,
  delivery order or bank approval letter in use on the holder (never an invoice, never the
  ledger, which can list several cars) -- prints another chassis, which is the one chassis on
  the vehicle invoice of one other booking of the same dealership (the owner);
- the two chassis are clearly two vehicles: more than ``_MISREAD_EDITS`` characters apart. Stock
  of one dealership runs in near-consecutive chassis numbers, so a chassis one or two characters
  from the holder's own can be the holder's own paper misread. Measured on the live Project,
  3 Dec 2026: of 182 chassis readings that differ from their booking's invoice, 176 are on no
  other booking at all -- misreads -- and are never touched;
- the holder's own chassis is on at least as many of its vehicle papers as the other chassis is:
  when more of its papers print the other chassis, it is not clear which paper is the stray one;
- the paper is not in the holder's customer's name while the owner is another customer. Live:
  UTK-SA-261031-005 holds a bank approval letter in its own customer's name for a chassis
  invoiced to another customer -- not a page in the wrong file but a paper for the wrong
  vehicle, which the Team Lead must see; and UTK-JP-261031-005 holds an accessory invoice in the
  owner's customer's name -- a stray page, moved;
- neither booking is cancelled, a duplicate or review-complete, and the paper's page is read.
Whatever is not moved stays as it is, with the reason on the job row.

How
- The stored page goes to the owner as an upload of its own, byte for byte, and is read there
  like any upload (uc03_duplicate_merge._copy_unit). It is read once more, on purpose: a
  document's reading belongs to one booking only (evidence is unique per Document Intelligence
  document), and the holder keeps its record of the page, voided -- so the reading cannot be
  moved as it is when a whole duplicate booking is deleted.
- Nothing is added to the owner only when it already holds that very paper: the same page (its
  fingerprint), or a paper of the same kind and chassis carrying the same number of its own --
  what tells one paper of a kind from another of the same vehicle (``_PAPER_IDENTITY``: the
  invoice, policy, receipt, delivery order or sanction letter number, a gate pass's delivery
  date) -- and none that differs. The same kind and chassis alone is not the same paper:
  a vehicle has several accessory invoices and several RTO receipts. Found 3 Dec 2026 on the
  dry run for UTK-JP-261031-005 (an accessory invoice of another number and amount than the one
  its owner holds), and checking back, UTK-RM-261103-005: its RTO receipt had been taken off
  that afternoon as "the owner already holds it", while the owner held another receipt of that
  vehicle (another number, date and amount). Where nothing tells, the paper is moved: moving is
  never a loss, taking off can be.
- A page this job took off a booking without adding it to the owner, which the owner does not
  hold, is carried to the owner (CARRY): the wrong take-off above is put right by the same job.
- A scan a person confirmed as good on the holder stays confirmed on the owner
  (uc03_p2_worker.carried_scan_confirmed). A page carried before that rule and refused for
  its scan on the owner is read again there as confirmed (READ_AGAIN) -- live 3 Dec 2026: the
  RTO receipt carried to UTK-RM-261125-002 was refused as blurred, the same bytes a person had
  confirmed and the reader had read on UTK-RM-261103-005 that morning.
- The page is then taken off the holder (uc03_p2_page_removal.take_page_off_journey): its
  document is voided there, never deleted; the stored file is not touched.
- Both bookings' histories say what moved, from where, to where and why; both bookings' checks
  run again, so the finding closes by itself and the holder shows the paper it now lacks.
- Idempotent: the upload on the owner is fixed per page (a page carried once is not carried
  again, also not after someone removes it there), and a page already off the holder is not
  taken off again.

Worker job ``VEHICLE_PAPER_MOVE``: tag ``<tenant_id>:<label>``; reports the references of the
bookings to look at (as holder or as owner), or none for every booking whose files show more than
one vehicle. A DRY RUN (what it would move, nothing changed) unless the label ends with
"-commit". The system asks for it by itself (``request_move``) for the booking holding such a
paper: from the duplicate check, which sees an insurance cover, RC or RTO receipt from either
booking's side, and from the holder's own file identity recompute when its files show more than
one vehicle (every kind of paper above). That job runs with no dry run before it
(uc03_p2_worker.dry_run_missing): nobody is there to read one, and what it may do is fixed above.
A paper of another kind whose owner's invoice arrives after the holder was last looked at waits
for the holder's next recompute.
"""
from __future__ import annotations

import re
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
_PAPER_NAMES = {"rto_challan": "RTO receipt", "insurance_cover": "insurance cover", "vehicle_rc": "RC",
                "gate_pass": "gate pass", "accessory_invoice_dms": "accessory invoice",
                "accessory_invoice_tally": "accessory invoice", "form_21": "Form 21",
                "delivery_order_cover": "delivery order", "bank_approval_letter": "bank approval letter"}
# The papers of a sold vehicle that can be moved: never an invoice (it says whose vehicle it is)
# and never the ledger (it can list several cars).
PAPERS = tuple(_PAPER_NAMES)
_INVOICES = ("customer_invoice_dms", "tax_invoice_tally")

_HOLDER_UNITS_SQL = """
    SELECT DISTINCT ON (q.queue_id) e.evidence_id, e.document_type_key, q.queue_id, q.batch_id, q.unit_kind,
           q.page_number, q.page_numbers, q.page_object_key, q.page_sha256, q.di_document_id, b.original_filename,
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
      AND e.document_type_key = ANY(:kinds)
    GROUP BY 1
"""
# The person a paper names (an RTO receipt names none that is read).
_PAPER_NAME_SQL = """
    SELECT f.effective_value #>> '{}'
    FROM auditcore.journey_document_extracted_fields f
    WHERE f.tenant_id = :t AND f.journey_id = :j AND f.di_document_id = :d
      AND f.field_key IN ('insured_name', 'owner_name', 'finance_applicant_name', 'buyer_name', 'customer_name')
      AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
    LIMIT 1
"""
_CUSTOMER_SQL = """
    SELECT customer_name FROM auditcore.p2_journey_file_identity WHERE tenant_id = :t AND journey_id = :j
"""
# What tells one paper of a kind from another of the same vehicle (the field keys read on the
# live Project's papers, 3 Dec 2026). Never the registration number on a paper that a vehicle
# has several of: it names the vehicle, as the chassis does, not the paper.
_PAPER_IDENTITY: dict[str, tuple[str, ...]] = {
    "accessory_invoice_dms": ("invoice_number",),
    "accessory_invoice_tally": ("invoice_number",),
    "insurance_cover": ("policy_number",),
    "rto_challan": ("receipt_number",),
    "gate_pass": ("delivery_date", "receipt_number"),
    "delivery_order_cover": ("delivery_order_number",),
    "form_21": ("certificate_number", "invoice_number"),
    "vehicle_rc": ("vehicle_registration_number", "registration_date"),
    "bank_approval_letter": ("finance_sanction_letter_number", "finance_application_number"),
}
# Two numbers printed as one ("OR2D.../OR2611...", an RTO receipt): each part long enough to
# be a number of its own. A policy number's own strokes ("2311/1234/00") are not parts.
_PART_LENGTH = 10
# Letters a reading takes for digits and back. Live: one accessory invoice of UTK-JP-261101-001 is
# read "C1R27A00000154" on one reading and "CIR27A00000154" on another. Numbers that run in
# sequence differ in their digits, never only in these.
_LOOK_ALIKE = str.maketrans("OIL", "011")
# The owner's papers -- in use, or (:ever) any it has or had: each with its page's fingerprint and
# whether it prints the chassis.
_OWNER_PAPERS_SQL = """
    SELECT e.di_document_id, e.document_type_key,
           (SELECT q.page_sha256 FROM auditcore.p2_document_queue q
            WHERE q.tenant_id = e.tenant_id AND q.journey_id = e.journey_id
              AND q.di_document_id = e.di_document_id
            ORDER BY q.updated_at_utc DESC LIMIT 1) AS page_sha256,
           EXISTS (SELECT 1 FROM auditcore.journey_document_extracted_fields f
                   WHERE f.tenant_id = e.tenant_id AND f.journey_id = e.journey_id
                     AND f.di_document_id = e.di_document_id AND f.field_key IN ('chassis_number', 'vin_number')
                     AND right(upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')), :tail)
                         = :chassis) AS same_chassis
    FROM auditcore.evidence e
    WHERE e.tenant_id = :t AND e.journey_id = :j AND (:ever OR e.association_status = 'ACTIVE')
"""
_FIELDS_SQL = """
    SELECT f.di_document_id, f.field_key, f.effective_value #>> '{}' AS value
    FROM auditcore.journey_document_extracted_fields f
    WHERE f.tenant_id = :t AND f.journey_id = :j AND f.di_document_id = ANY(:documents)
      AND f.field_key = ANY(:keys)
"""
# The pages this job took off a booking: by the last thing this job did with each page --
# added to the owner or not -- and whether a person confirmed its scan as good here.
_TAKEN_OFF_SQL = """
    SELECT DISTINCT ON (q.queue_id) q.queue_id, q.batch_id, q.unit_kind, q.page_number, q.page_numbers,
           q.page_object_key, q.page_sha256, q.di_document_id, b.original_filename, b.content_type,
           b.uploaded_by_actor_id, a.details ->> 'documentType' AS document_type_key,
           a.details ->> 'to' AS owner_reference, a.details ->> 'chassis' AS chassis,
           a.details ->> 'addedToOwner' AS added, q.quality_confirmed AS scan_confirmed
    FROM auditcore.p2_activity_events a
    JOIN auditcore.p2_document_queue q
      ON q.tenant_id = a.tenant_id AND q.journey_id = a.journey_id AND q.queue_id::text = a.subject_id
     AND q.queue_status = 'CANCELLED' AND q.page_object_key IS NOT NULL
    JOIN auditcore.p2_upload_batches b ON b.tenant_id = q.tenant_id AND b.batch_id = q.batch_id
    WHERE a.tenant_id = :t AND a.journey_id = :j AND a.event_type = :event
    ORDER BY q.queue_id, a.event_id DESC
"""
# The carried page on the owner, refused for its scan (also once the day-end sweep cleared it).
_REFUSED_SQL = """
    SELECT q.queue_id FROM auditcore.p2_document_queue q
    WHERE q.tenant_id = :t AND q.journey_id = :j AND q.batch_id = :b AND NOT q.quality_confirmed
      AND q.last_error LIKE 'DI\\_QUALITY\\_%' AND (q.queue_status IN ('FAILED', 'DEAD_LETTER') OR {swept})
    ORDER BY q.page_number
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


_TAILS_SQL = """
    SELECT DISTINCT e.document_type_key AS kind,
           right(upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')), :tail) AS chassis
    FROM auditcore.evidence e
    JOIN auditcore.journey_document_extracted_fields f
      ON f.tenant_id = e.tenant_id AND f.journey_id = e.journey_id AND f.di_document_id = e.di_document_id
     AND f.field_key IN ('chassis_number', 'vin_number')
     AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
    WHERE e.tenant_id = :t AND e.journey_id = :j AND e.association_status = 'ACTIVE'
      AND e.document_type_key = ANY(:kinds)
"""


def _tails(connection: Connection, tenant_id: str, journey_id: UUID) -> tuple[set[str], set[str]]:
    """(the chassis on the booking's vehicle invoices, the chassis on its other vehicle papers),
    by their last characters as the duplicate check compares them."""
    from audit_core.uc03_duplicate_booking_detection import (
        _CHASSIS_TAIL,
        _usable_number,
    )

    invoices: set[str] = set()
    papers: set[str] = set()
    for row in connection.execute(
            text(_TAILS_SQL), {"t": tenant_id, "j": journey_id, "tail": _CHASSIS_TAIL,
                               "kinds": [*_INVOICES, *PAPERS]}).mappings().all():
        chassis = str(row["chassis"] or "")
        if len(chassis) == _CHASSIS_TAIL and _usable_number("C", chassis):
            (invoices if row["kind"] in _INVOICES else papers).add(chassis)
    return invoices, papers


def _pairs(connection: Connection, tenant_id: str, journey_id: UUID) -> list[tuple[UUID, UUID, str]]:
    """(holder, owner, chassis) for this booking with each other booking of the dealership that
    carries one of its chassis on a vehicle invoice, insurance cover, RC or RTO receipt (the
    indexed lookup of the duplicate check, migration 0270): this booking as the holder of a
    paper of that booking's vehicle, or as the owner of a paper that booking holds."""
    from audit_core.uc03_duplicate_booking_detection import (
        _CHASSIS_TAIL,
        _SHARED_NUMBERS_SQL,
    )

    invoices, papers = _tails(connection, tenant_id, journey_id)
    if len(invoices) != 1:
        return []  # no vehicle of its own by its invoice: nothing can be told
    own = next(iter(invoices))
    dealer_id = connection.execute(
        text("SELECT dealer_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
        {"t": tenant_id, "j": journey_id},
    ).scalar_one_or_none()
    rows = connection.execute(
        text(_SHARED_NUMBERS_SQL),
        {"tenant_id": tenant_id, "journey_id": journey_id, "dealer_id": dealer_id,
         "chassis": sorted({own} | papers), "bookings": [], "receipts": []},
    ).mappings().all()
    out: set[tuple[UUID, UUID, str]] = set()
    for row in rows:
        chassis = str(row["number"] or "")[-_CHASSIS_TAIL:]
        other = UUID(str(row["journey_id"]))
        if row["kind"] != "C":
            continue
        if chassis == own:
            out.add((other, journey_id, chassis))      # that booking may hold a paper of this vehicle
        elif chassis in papers:
            out.add((journey_id, other, chassis))      # this booking holds a paper of that chassis
    return sorted(out, key=lambda p: (str(p[0]), str(p[1]), p[2]))


def _number(value: Any) -> frozenset[str]:
    """A printed number as compared: letters and digits only, look-alike letters as their digits;
    two long numbers printed as one are two numbers."""
    parts = [re.sub(r"[^A-Za-z0-9]", "", part).upper().translate(_LOOK_ALIKE)
             for part in re.split(r"[/,;|]", str(value or ""))]
    parts = [part for part in parts if part]
    if len(parts) > 1 and all(len(part) >= _PART_LENGTH for part in parts):
        return frozenset(parts)
    whole = "".join(parts)
    return frozenset({whole}) if whole else frozenset()


def _value(key: str, value: Any) -> frozenset[str]:
    """A date as its day whatever way it is printed ("13-Nov-2026", "2026-11-13"); a number as
    ``_number``."""
    if key.endswith("_date"):
        from audit_core.uc03_p2_dms_dumps import parse_date

        day = parse_date(value)
        if day is not None:
            return frozenset({day.isoformat()})
    return _number(value)


def same_paper(kind: str, one: dict[str, Any], other: dict[str, Any]) -> bool:
    """Two readings of one paper: of what tells a paper of this kind from another of the same
    vehicle (``_PAPER_IDENTITY``), something is read on both and the same, and nothing read on
    both differs. With nothing read on both, not known to be the same paper."""
    same = False
    for key in _PAPER_IDENTITY.get(kind, ()):
        left, right = _value(key, one.get(key)), _value(key, other.get(key))
        if not left or not right:
            continue
        if not left & right:
            return False
        same = True
    return same


def _fields(connection: Connection, tenant_id: str, journey_id: UUID, documents: list[Any],
            kind: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {str(d): {} for d in documents}
    keys = list(_PAPER_IDENTITY.get(kind, ()))
    if not documents or not keys:
        return out
    for row in connection.execute(
            text(_FIELDS_SQL), {"t": tenant_id, "j": journey_id, "documents": documents, "keys": keys}).mappings().all():
        if row["value"]:
            out[str(row["di_document_id"])][str(row["field_key"])] = row["value"]
    return out


def owner_holds(connection: Connection, *, tenant_id: str, holder_id: UUID, owner_id: UUID, chassis: str,
                unit: dict[str, Any], ever: bool = False) -> bool:
    """Whether the owner has this very paper in use (``ever``: has or had it, so a paper someone
    removed there is not brought back): the same page, or a paper of its kind and chassis that
    reads as the same paper (``same_paper``)."""
    from audit_core.uc03_duplicate_booking_detection import _CHASSIS_TAIL

    kind = str(unit["document_type_key"])
    papers = connection.execute(
        text(_OWNER_PAPERS_SQL),
        {"t": tenant_id, "j": owner_id, "tail": _CHASSIS_TAIL, "chassis": chassis, "ever": ever},
    ).mappings().all()
    if unit.get("page_sha256") and any(p["page_sha256"] == unit["page_sha256"] for p in papers):
        return True
    candidates = [p["di_document_id"] for p in papers if p["document_type_key"] == kind and p["same_chassis"]]
    if not candidates or unit.get("di_document_id") is None:
        return False
    mine = _fields(connection, tenant_id, holder_id, [unit["di_document_id"]], kind)[str(unit["di_document_id"])]
    theirs = _fields(connection, tenant_id, owner_id, candidates, kind)
    return any(same_paper(kind, mine, fields) for fields in theirs.values())


def _taken_off(connection: Connection, tenant_id: str, holder: dict[str, Any]) -> list[dict[str, Any]]:
    """What is still to do for the pages this job took off ``holder``:
    CARRY -- taken off without being added to the owner, which neither holds nor held the paper
    and to which it was never carried;
    READ_AGAIN -- carried to the owner and refused there for its scan, which a person had
    confirmed as good on the holder."""
    from audit_core.uc03_duplicate_booking_detection import _CHASSIS_TAIL
    from audit_core.uc03_duplicate_merge import new_batch_id
    from audit_core.uc03_p2_runtime import swept_pending_sql

    items: list[dict[str, Any]] = []
    for row in connection.execute(
            text(_TAKEN_OFF_SQL), {"t": tenant_id, "j": holder["journey_id"], "event": EVENT}).mappings().all():
        unit = dict(row)
        added, scan_confirmed = unit.pop("added") == "true", bool(unit.pop("scan_confirmed"))
        chassis = str(unit.pop("chassis") or "").lstrip(".")[-_CHASSIS_TAIL:]
        owner = _journey(connection, tenant_id, reference=unit.pop("owner_reference"))
        if owner is None or owner["settled"] or owner["dealer_id"] != holder["dealer_id"]:
            continue
        if _tails(connection, tenant_id, owner["journey_id"])[0] != {chassis}:
            continue  # the vehicle is no longer the owner's by its invoice
        holder_invoices, _ = _tails(connection, tenant_id, holder["journey_id"])
        item = {"holder": holder, "owner": owner, "chassis": chassis,
                "holderChassis": next(iter(holder_invoices)) if len(holder_invoices) == 1 else "",
                "unit": unit, "kind": str(unit["document_type_key"]),
                "pages": [int(n) for n in (unit["page_numbers"] or [unit["page_number"]])]}
        batch_id = new_batch_id(unit["queue_id"], owner["journey_id"])
        carried = connection.execute(
            text("SELECT 1 FROM auditcore.p2_upload_batches WHERE tenant_id=:t AND batch_id=:b"),
            {"t": tenant_id, "b": batch_id},
        ).scalar_one_or_none()
        if carried:
            refused = connection.execute(
                text(_REFUSED_SQL.format(swept=swept_pending_sql("q"))),
                {"t": tenant_id, "j": owner["journey_id"], "b": batch_id},
            ).scalars().all() if scan_confirmed else []
            for queue_id in refused:
                items.append({**item, "unit": {**unit, "queue_id": queue_id}, "action": "READ_AGAIN",
                              "why": "refused for its scan on the owner; a person had confirmed this scan as "
                                     "good on the holder"})
            continue
        if added or owner_holds(connection, tenant_id=tenant_id, holder_id=holder["journey_id"],
                                owner_id=owner["journey_id"], chassis=chassis, unit=unit, ever=True):
            continue
        items.append({**item, "action": "CARRY",
                      "why": "taken off this booking earlier without being added to the owner, "
                             "which does not hold this paper"})
    return items


def plan(connection: Connection, *, tenant_id: str, journey_id: UUID) -> list[dict[str, Any]]:
    """The papers to move for this booking, as holder or as owner: each with its holder, its
    owner, the chassis, the page and what to do -- MOVE, TAKE_OFF (the owner already holds this
    very paper), CARRY (taken off this booking earlier, the owner does not hold it), READ_AGAIN
    (carried and refused for a scan a person had confirmed) or SKIP with why. Nothing is changed."""
    from audit_core.uc03_duplicate_booking_detection import _CHASSIS_TAIL
    from audit_core.uc03_p2_file_identity import _edits, names_match

    items: list[dict[str, Any]] = []
    seen: set[UUID] = set()
    for holder_id, owner_id, chassis in _pairs(connection, tenant_id, UUID(str(journey_id))):
        holder_invoices, _ = _tails(connection, tenant_id, holder_id)
        owner_invoices, _ = _tails(connection, tenant_id, owner_id)
        # Each has one vehicle of its own by its invoice, the two differ, and the chassis is the owner's.
        if len(holder_invoices) != 1 or owner_invoices != {chassis} or holder_invoices == owner_invoices:
            continue
        holder_chassis = next(iter(holder_invoices))
        holder = _journey(connection, tenant_id, journey_id=holder_id)
        owner = _journey(connection, tenant_id, journey_id=owner_id)
        if holder is None or owner is None or holder["dealer_id"] != owner["dealer_id"]:
            continue
        units = connection.execute(
            text(_HOLDER_UNITS_SQL),
            {"t": tenant_id, "j": holder_id, "kinds": list(PAPERS), "tail": _CHASSIS_TAIL, "chassis": chassis},
        ).mappings().all()
        if not units:
            continue
        why = None
        if holder["settled"] or owner["settled"]:
            why = "a booking of the two is cancelled, a duplicate or review-complete"
        elif _edits(chassis, holder_chassis, _MISREAD_EDITS + 1) <= _MISREAD_EDITS:
            why = (f"chassis ...{chassis} is {_MISREAD_EDITS} characters or fewer from the holder's own "
                   f"(...{holder_chassis}): it can be the holder's own paper misread")
        else:
            support = {str(r["chassis"]): int(r["papers"]) for r in connection.execute(
                text(_SUPPORT_SQL), {"t": tenant_id, "j": holder_id, "tail": _CHASSIS_TAIL,
                                     "kinds": [*_INVOICES, *PAPERS]}).mappings().all()}
            if support.get(chassis, 0) > support.get(holder_chassis, 0):
                why = (f"more of the holder's vehicle papers print ...{chassis} ({support.get(chassis, 0)}) than "
                       f"its own ...{holder_chassis} ({support.get(holder_chassis, 0)}): "
                       "not clear which paper is the stray one")
        customers = [connection.execute(text(_CUSTOMER_SQL), {"t": tenant_id, "j": j}).scalar_one_or_none()
                     for j in (holder_id, owner_id)]
        for unit in units:
            if unit["queue_id"] in seen:
                continue
            seen.add(unit["queue_id"])
            item = {"holder": holder, "owner": owner, "chassis": chassis, "holderChassis": holder_chassis,
                    "unit": dict(unit), "kind": str(unit["document_type_key"]),
                    "pages": [int(p) for p in (unit["page_numbers"] or [unit["page_number"]])]}
            named = None if why else connection.execute(
                text(_PAPER_NAME_SQL), {"t": tenant_id, "j": holder_id, "d": unit["di_document_id"]},
            ).scalar_one_or_none()
            if (named and customers[0] and not names_match(customers[0], customers[1])
                    and names_match(named, customers[0]) and not names_match(named, customers[1])):
                item.update(action="SKIP", why="the paper is in the holder's customer's name and the vehicle is "
                                               "another customer's: not a filing slip")
            elif why:
                item.update(action="SKIP", why=why)
            elif owner_holds(connection, tenant_id=tenant_id, holder_id=holder_id, owner_id=owner_id,
                             chassis=chassis, unit=dict(unit)):
                item.update(action="TAKE_OFF", why="the owner already holds this very paper")
            else:
                item.update(action="MOVE")
            items.append(item)
    me = _journey(connection, tenant_id, journey_id=UUID(str(journey_id)))
    if me is not None and not me["settled"]:
        items.extend(i for i in _taken_off(connection, tenant_id, me) if i["unit"]["queue_id"] not in seen)
    return items


def _shown(item: dict[str, Any], outcome: str) -> dict[str, Any]:
    """References, the paper's kind, pages and chassis ends only: never a name or a file's name."""
    return {"holder": item["holder"]["journey_reference"], "owner": item["owner"]["journey_reference"],
            "paper": item["kind"], "pages": item["pages"], "chassis": f"...{item['chassis']}",
            "holderChassis": f"...{item['holderChassis']}" if item["holderChassis"] else None, "outcome": outcome,
            **({"why": item["why"]} if item.get("why") else {})}


def _carry_out(engine: Engine, tenant_id: str, item: dict[str, Any], *, tag: str, now: datetime) -> str:
    """Move one paper (or only take it off the holder). MOVED or TAKEN_OFF."""
    from audit_core.uc03_duplicate_merge import _copy_unit
    from audit_core.uc03_p2_page_removal import take_page_off_journey
    from audit_core.uc03_p2_runtime import note_facts_changed, record_activity

    holder, owner, unit = item["holder"], item["owner"], item["unit"]
    paper = _PAPER_NAMES.get(item["kind"], item["kind"].replace("_", " "))
    own = f", whose own vehicle is ...{item['holderChassis']}" if item["holderChassis"] else ""
    why = (f"The {paper} of chassis ...{item['chassis']} was filed on {holder['journey_reference']}{own}: "
           "moved to the booking of that vehicle")
    if item["action"] == "READ_AGAIN":
        # As "Send again" on a page refused for its scan does (uc03_p2_api.send_page_again): read
        # from its stored file, the scan confirmed -- here by the person who confirmed it on the holder.
        from audit_core.uc03_p2_api import _page_unit, _send_page_again

        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            refused = _page_unit(connection, tenant_id=tenant_id, journey_id=owner["journey_id"],
                                 queue_id=UUID(str(unit["queue_id"])))
            if not str(refused.get("last_error") or "").startswith("DI_QUALITY_"):
                raise RuntimeError("the page changed since it was listed")
            _send_page_again(
                connection, tenant_id=tenant_id, journey_id=owner["journey_id"], unit=refused, template=None,
                di_type=None, actor_id=ACTOR, role=f"the person who confirmed this scan on {holder['journey_reference']}",
                swept=True, event_type="PAGE_SENT_AGAIN_QUALITY_CONFIRMED", override_reason=None,
                correlation_id=f"p2-vehicle-paper:{unit['queue_id']}", quality_confirmed=True)
        logger.info("p2_vehicle_paper_moved", tenant_id=tenant_id, tag=tag, **_shown(item, "READ_AGAIN"))
        return "READ_AGAIN"
    outcome = "TAKEN_OFF"
    if item["action"] in ("MOVE", "CARRY"):
        # Under the person who put the page in (product owner 2026-11-24), as a carried page is.
        target = {**owner, "created_by_actor_id": unit.get("uploaded_by_actor_id") or owner["created_by_actor_id"]}
        source = {"journey_id": holder["journey_id"], "journey_reference": holder["journey_reference"]}
        _copy_unit(engine, tenant_id, target, source, unit, tag=tag, now=now, why=why)  # the same upload on a retry
        outcome = "MOVED"
    if item["action"] == "CARRY":
        # Already off the holder: only the owner's facts change.
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            record_activity(
                connection, tenant_id=tenant_id, journey_id=holder["journey_id"], event_type=EVENT,
                subject_type="DOCUMENT_PAGE", subject_id=str(unit["queue_id"]),
                details={"documentType": item["kind"], "pages": item["pages"], "from": holder["journey_reference"],
                         "to": owner["journey_reference"], "chassis": f"...{item['chassis']}", "by": "Verigence",
                         "why": f"{why}. It was taken off this booking earlier; the owner did not hold it",
                         "job": tag, "addedToOwner": True},
                correlation_id=f"p2-vehicle-paper:{unit['queue_id']}",
            )
            note_facts_changed(connection, tenant_id=tenant_id, journey_id=owner["journey_id"], reason=EVENT)
        logger.info("p2_vehicle_paper_moved", tenant_id=tenant_id, tag=tag, **_shown(item, "CARRIED"))
        return "CARRIED"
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
        # The holder's files are looked at again now, so "more than one vehicle" comes off it
        # (the owner's are when the page is read there).
        from audit_core.uc03_p2_file_identity import apply_file_identity

        apply_file_identity(connection, tenant_id=tenant_id, journey_id=holder["journey_id"])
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
    totals = {"bookings": len(rows), "would_move": 0, "would_take_off": 0, "would_carry": 0,
              "would_read_again": 0, "moved": 0, "taken_off": 0, "carried": 0, "read_again": 0, "skipped": 0,
              "failed": 0}
    would = {"MOVE": "would_move", "TAKE_OFF": "would_take_off", "CARRY": "would_carry",
             "READ_AGAIN": "would_read_again"}
    did = {"MOVED": "moved", "TAKEN_OFF": "taken_off", "CARRIED": "carried", "READ_AGAIN": "read_again"}
    looked_again: set[str] = set()   # holders whose files this run already looked at again
    done: set[str] = set()
    for row in rows:
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                planned = plan(connection, tenant_id=tenant_id, journey_id=UUID(str(row["journey_id"])))
        except Exception as exc:
            totals["failed"] += 1
            items.append({"booking": row["journey_reference"], "outcome": "FAILED", "step": "plan",
                          "why": f"{type(exc).__name__}: {exc}"[:300]})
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
                totals[would[item["action"]]] += 1
                items.append(_shown(item, would[item["action"]].upper()))
            else:
                try:
                    outcome = _carry_out(engine, tenant_id, item, tag=tag, now=now)
                    totals[did[outcome]] += 1
                    items.append(_shown(item, outcome))
                    if outcome in ("MOVED", "TAKEN_OFF"):
                        looked_again.add(str(item["holder"]["journey_reference"]))
                except Exception as exc:  # one paper never stops the others
                    totals["failed"] += 1
                    items.append({**_shown(item, "FAILED"), "why": f"{type(exc).__name__}: {exc}"[:300]})
                    logger.warning("vehicle_paper_move_failed", tag=tag, **_shown(item, "FAILED"), exc_info=True)
    if commit:
        # Each booking looked at has its files looked at again: a "more than one vehicle" flag
        # left by a page that is no longer on it comes off. Not a holder whose page this run just
        # moved or took off: its files were looked at with the move, and its own recompute is
        # queued -- live 3 Dec 2026, a second look here waited on that recompute of
        # UTK-JP-261031-005 until the statement timeout and was counted as a failure with no
        # reason on the job row.
        from audit_core.uc03_p2_file_identity import apply_file_identity

        for row in rows:
            if str(row["journey_reference"]) in looked_again:
                continue
            try:
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    apply_file_identity(connection, tenant_id=tenant_id, journey_id=UUID(str(row["journey_id"])))
            except Exception as exc:
                totals["failed"] += 1
                items.append({"booking": row["journey_reference"], "outcome": "FAILED", "step": "look again",
                              "why": f"{type(exc).__name__}: {exc}"[:300]})
                logger.warning("vehicle_paper_move_recompute_failed", tag=tag, reference=row["journey_reference"],
                               exc_info=True)
    found = {str(r["journey_reference"]) for r in rows}
    result = {"commit": commit, **totals, "notFound": [r for r in references if r not in found], "items": items}
    logger.info("vehicle_paper_move_finished", tag=tag, tenant_id=tenant_id, commit=commit, **totals)
    return result


__all__ = ["JOB", "PLANNER", "is_system_move_tag", "move_tag", "owner_holds", "plan", "request_move",
           "run_vehicle_paper_move", "same_paper"]
