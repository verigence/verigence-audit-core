"""BULK_JOIN_UNDO: the pages of several sales carried into one booking are taken back out, and
the drop's files are read again as bookings of their own (2026-12-03).

Until 2 Dec 2026 a bulk drop read one customer's files on one journey whatever numbers their
names carried (uc03_p2_bulk_upload.group_key, since fixed). Where that journey was then joined
to the customer's existing booking, the pages the booking lacked were carried into it
(uc03_duplicate_merge) and the read journey was deleted: the booking now holds the invoices,
insurance and ledgers of several vehicles, and its own booking docket was replaced by another
sale's. ADI-RD-261103-005 holds four vehicles' pages, ADI-RD-261026-018 two. The PC cannot
repair it: uploading the same files again is refused as "already uploaded".

For each ``reports`` entry ``<BOOKING_REF><<READ_REF>`` (the booking, and the read journey that
was joined into it), where the join carried the files of two sales or more:

1. every page carried from that read journey is taken off the booking the way a person removes
   a page or deletes a document (uc03_p2_page_removal.take_page_off_journey, void_p2_document):
   its document is voided, its unit cancelled, the stored file kept;
2. a copy of the booking's own that a carried page had replaced becomes the active one again
   (uc03_p2_copy_restore, the PC's "Restore");
3. the drop's files that were read on that journey are set back to waiting and the drop's
   BULK_UPLOAD job is asked for: each file is now read on a journey of its own number and
   settled as any drop is -- joined to the booking it is known to be of, or kept as a booking
   of its own.

Safeguards
- Only a join recorded as completed into that booking (p2_journey_deletions, BULK_JOIN), and
  only when its files carry two different numbers in their names: a join of one sale is left.
- Only batches the carry made (``dup-merge-...``, named "... from <READ_REF> - ..."): nothing a
  person uploaded to the booking is touched, before or after the carry.
- Nothing while a carried page is still being read, or once the booking's review is complete.
- One booking is one transaction; the next entry is not affected by a failure.
- Idempotent: a second run finds no carried page left on the booking and no file to set back.
- A DRY RUN unless the tag (``<tenant_id>:<label>``) ends with "-commit". What it found and
  did is returned (kept on the job row) and logged: counts and document types only.

The files are read by Document Intelligence once more (the read journey and its readings were
deleted with the join); that is the cost of the repair, once.
"""
from __future__ import annotations

from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import Connection, Engine, text

from audit_core.db import set_tenant_context

logger = structlog.get_logger(__name__)

JOB = "BULK_JOIN_UNDO"
ACTOR = "SYSTEM:BULK_JOIN_UNDO"
EVENT = "BULK_JOIN_UNDONE"
# A carried page that is still on its way through reading: wait for it.
_SETTLED = ("READY", "SUPPORTING", "NEEDS_REVIEW", "FAILED", "DEAD_LETTER", "CANCELLED", "MERGED")


def _parse(entry: str) -> tuple[str, str]:
    booking, _, read = str(entry).partition("<")
    if not booking.strip() or not read.strip():
        raise ValueError(f"expected <BOOKING_REF><<READ_REF>, got {entry!r}")
    return booking.strip(), read.strip()


def _found(connection: Connection, tenant_id: str, booking_ref: str, read_ref: str) -> dict[str, Any]:
    """What the join left: the booking, the read journey's id, the drop's files, the carried
    batches and their units -- or ``{"skipped": why}``."""
    from audit_core.uc03_p2_bulk_upload import sale_numbers

    booking = connection.execute(
        text("SELECT journey_id, journey_reference, review_completed_at_utc FROM auditcore.journeys "
             "WHERE tenant_id=:t AND journey_reference=:r FOR UPDATE"),
        {"t": tenant_id, "r": booking_ref},
    ).mappings().one_or_none()
    if booking is None:
        return {"skipped": "no such booking"}
    if booking["review_completed_at_utc"] is not None:
        return {"skipped": "the booking's review is complete"}
    read_id = connection.execute(
        text("SELECT journey_id FROM auditcore.p2_journey_deletions WHERE tenant_id=:t AND journey_reference=:r "
             "AND deletion_kind='BULK_JOIN' AND deletion_status='COMPLETED' AND kept_journey_id=:k "
             "ORDER BY requested_at_utc DESC LIMIT 1"),
        {"t": tenant_id, "r": read_ref, "k": booking["journey_id"]},
    ).scalar_one_or_none()
    if read_id is None:
        return {"skipped": "no completed bulk join of that journey into this booking"}
    batches = [dict(r) for r in connection.execute(
        text("SELECT batch_id, created_at_utc FROM auditcore.p2_upload_batches WHERE tenant_id=:t AND journey_id=:j "
             "AND client_upload_id LIKE 'dup-merge-%' AND original_filename LIKE :name ORDER BY created_at_utc"),
        {"t": tenant_id, "j": booking["journey_id"], "name": f"% from {read_ref} - %"},
    ).mappings().all()]
    batch_ids = [b["batch_id"] for b in batches]
    units = [dict(r) for r in connection.execute(
        text("SELECT queue_id, batch_id, journey_id, page_number, page_numbers, unit_kind, di_document_id, "
             "       queue_status, merged_into_queue_id "
             "FROM auditcore.p2_document_queue WHERE tenant_id=:t AND batch_id = ANY(CAST(:b AS uuid[])) "
             "ORDER BY created_at_utc, queue_id"),
        {"t": tenant_id, "b": batch_ids},
    ).mappings().all()] if batch_ids else []
    files = [dict(r) for r in connection.execute(
        text("SELECT file_id, bulk_id, original_filename, outcome FROM auditcore.p2_bulk_files WHERE tenant_id=:t "
             "AND journey_id=:read AND placed_journey_id=:k AND outcome='ADDED_TO_BOOKING' ORDER BY original_filename"),
        {"t": tenant_id, "read": read_id, "k": booking["journey_id"]},
    ).mappings().all()]
    live = [u for u in units if u["queue_status"] != "CANCELLED"]
    if not live and not files:
        return {"skipped": "nothing left to undo"}
    # The reason to undo: the files joined were two sales or more. With the files already set
    # back (a run cut short after its first half), the carried pages left are finished.
    if files and max((len(n) for n in sale_numbers(f["original_filename"] for f in files).values()), default=0) < 2:
        return {"skipped": "the files joined carry one number: one sale, nothing to undo"}
    if any(u["queue_status"] not in _SETTLED for u in units):
        return {"skipped": "a carried page is still being read"}
    return {"booking": dict(booking), "read_id": read_id, "batches": batches, "units": units, "files": files}


def _own_copies_replaced(connection: Connection, tenant_id: str, journey_id: UUID,
                         carried_documents: list[Any], since: Any) -> list[dict[str, Any]]:
    """The booking's own documents a carried page replaced: superseded as "replaced by a newer
    upload" since the carry began, not themselves carried, where the document now active for
    that requirement (if any) is a carried one. The newest per requirement."""
    rows = connection.execute(
        text(
            """
            SELECT DISTINCT ON (COALESCE(CAST(e.journey_document_requirement_id AS text), e.document_type_key))
                   e.evidence_id, e.journey_document_requirement_id, e.document_type_key
            FROM auditcore.evidence e
            WHERE e.tenant_id=:t AND e.journey_id=:j AND e.association_status='SUPERSEDED'
              AND e.void_reason='REPLACED_BY_NEWER_UPLOAD' AND e.voided_at_utc >= :since
              AND NOT (e.di_document_id = ANY(CAST(:carried AS uuid[])))
              AND NOT EXISTS (
                  SELECT 1 FROM auditcore.evidence a
                  WHERE a.tenant_id=e.tenant_id AND a.journey_id=e.journey_id
                    AND a.journey_document_requirement_id IS NOT DISTINCT FROM e.journey_document_requirement_id
                    AND (e.journey_document_requirement_id IS NOT NULL OR a.document_type_key=e.document_type_key)
                    AND a.association_status='ACTIVE'
                    AND NOT (a.di_document_id = ANY(CAST(:carried AS uuid[]))))
            ORDER BY COALESCE(CAST(e.journey_document_requirement_id AS text), e.document_type_key),
                     e.linked_at_utc DESC, e.evidence_id
            """
        ),
        {"t": tenant_id, "j": journey_id, "carried": carried_documents, "since": since},
    ).mappings().all()
    return [dict(r) for r in rows]


def _undo(connection: Connection, tenant_id: str, booking_ref: str, read_ref: str, *, commit: bool,
          tag: str) -> dict[str, Any]:
    from audit_core.uc03_p2_bulk_upload import request_job
    from audit_core.uc03_p2_copy_restore import restore_superseded_copy
    from audit_core.uc03_p2_page_removal import take_page_off_journey
    from audit_core.uc03_p2_runtime import note_facts_changed, record_activity
    from audit_core.uc03_p2_worker import _refresh_batch_status

    found = _found(connection, tenant_id, booking_ref, read_ref)
    if "skipped" in found:
        return found
    journey_id: UUID = found["booking"]["journey_id"]
    units, batches, files = found["units"], found["batches"], found["files"]
    documents = [u["di_document_id"] for u in units if u["di_document_id"] is not None]
    counts = dict(connection.execute(
        text("SELECT count(*) FILTER (WHERE association_status='ACTIVE') AS active, "
             "       count(*) FILTER (WHERE association_status='SUPERSEDED') AS superseded "
             "FROM auditcore.evidence WHERE tenant_id=:t AND journey_id=:j "
             "AND di_document_id = ANY(CAST(:d AS uuid[]))"),
        {"t": tenant_id, "j": journey_id, "d": documents},
    ).mappings().one())
    restores = (_own_copies_replaced(connection, tenant_id, journey_id, documents, batches[0]["created_at_utc"])
                if batches else [])
    result: dict[str, Any] = {
        "carriedFiles": len(batches), "carriedPagesOnTheBooking": sum(u["queue_status"] != "CANCELLED" for u in units),
        "documentsInUse": int(counts["active"]), "documentsSetAside": int(counts["superseded"]),
        "ownCopiesToRestore": sorted(str(r["document_type_key"]) for r in restores),
        "filesToReadAgain": len(files), "commit": commit,
    }
    if not commit:
        return result

    reason = (f"Carried from {read_ref} by mistake: its files were several sales read on one journey. "
              "Taken back out; the files are read again as bookings of their own.")
    voided = 0
    for unit in units:
        if unit["queue_status"] == "CANCELLED":
            continue
        # A page inside a document put together from pages leaves with that document.
        if unit["merged_into_queue_id"] is not None or unit["di_document_id"] is None:
            continue
        voided += int(take_page_off_journey(
            connection, tenant_id=tenant_id, journey_id=journey_id, unit=unit, actor_id=ACTOR,
            activity_type=EVENT, status_reason=reason, correlation_id=tag,
            activity_details={"queueId": str(unit["queue_id"]), "batchId": str(unit["batch_id"]),
                              "carriedFrom": read_ref, "by": ACTOR}))
    # Whatever of the carried documents is left in any state: none stays in use, none stays a
    # copy to bring back, no unit stays on the booking.
    connection.execute(
        text("UPDATE auditcore.document_capture_v2_documents SET capture_status='SUPERSEDED', updated_at_utc=now() "
             "WHERE tenant_id=:t AND journey_id=:j AND di_document_id = ANY(CAST(:d AS uuid[])) "
             "AND capture_status <> 'SUPERSEDED'"),
        {"t": tenant_id, "j": journey_id, "d": documents},
    )
    connection.execute(
        text("UPDATE auditcore.p2_document_queue SET queue_status='CANCELLED', status_reason=:reason, "
             "updated_at_utc=now() WHERE tenant_id=:t AND batch_id = ANY(CAST(:b AS uuid[])) "
             "AND queue_status <> 'CANCELLED'"),
        {"t": tenant_id, "b": [b["batch_id"] for b in batches], "reason": reason},
    )
    connection.execute(
        text("UPDATE auditcore.evidence SET association_status='VOIDED', void_reason='BULK_JOIN_UNDONE', "
             "voided_by_actor_id=:actor, voided_at_utc=now() WHERE tenant_id=:t AND journey_id=:j "
             "AND di_document_id = ANY(CAST(:d AS uuid[])) AND association_status IN ('ACTIVE', 'SUPERSEDED')"),
        {"t": tenant_id, "j": journey_id, "d": documents, "actor": ACTOR},
    )
    for batch in batches:
        _refresh_batch_status(connection, tenant_id, batch["batch_id"])
    restored = []
    for copy in restores:
        restore_superseded_copy(connection, tenant_id=tenant_id, journey_id=journey_id, evidence_id=copy["evidence_id"],
                                actor_id=ACTOR, correlation_id=tag, details={"via": EVENT, "carriedFrom": read_ref})
        restored.append(str(copy["document_type_key"]))
    if files:
        connection.execute(
            text("UPDATE auditcore.p2_bulk_files SET outcome='PENDING', group_key=NULL, journey_id=NULL, "
                 "placed_journey_id=NULL, placed_reference=NULL, "
                 "detail='Read again as a booking of its own: it was joined with another sale', updated_at_utc=now() "
                 "WHERE tenant_id=:t AND file_id = ANY(CAST(:f AS uuid[]))"),
            {"t": tenant_id, "f": [f["file_id"] for f in files]},
        )
        for bulk_id in sorted({str(f["bulk_id"]) for f in files}):
            connection.execute(
                text("UPDATE auditcore.p2_bulk_uploads SET status='SUBMITTED', finished_at_utc=NULL, "
                     "updated_at_utc=now() WHERE tenant_id=:t AND bulk_id=:b AND status IN ('DONE', 'FAILED')"),
                {"t": tenant_id, "b": bulk_id},
            )
            request_job(connection, kind="BULK_UPLOAD", tenant_id=tenant_id, bulk_id=bulk_id, by=ACTOR)
    note_facts_changed(connection, tenant_id=tenant_id, journey_id=journey_id, reason=EVENT, correlation_id=tag)
    record_activity(connection, tenant_id=tenant_id, journey_id=journey_id, event_type=EVENT,
                    subject_type="JOURNEY", subject_id=str(journey_id), correlation_id=tag,
                    details={"carriedFrom": read_ref, "carriedFiles": len(batches), "documentsVoided": voided,
                             "ownCopiesRestored": restored, "filesReadAgain": len(files), "by": ACTOR})
    result.update({"documentsVoided": voided, "ownCopiesRestored": restored})
    return result


def run_bulk_join_undo(engine: Engine, tag: str, reports: list[str] | None = None) -> dict[str, Any]:
    """BULK_JOIN_UNDO for ``tag`` (``<tenant_id>:<label>``, "-commit" to act) and the
    ``reports`` entries ``<BOOKING_REF><<READ_REF>``. None, nothing is done."""
    tenant_id, _, label = str(tag).partition(":")
    if not tenant_id or not label:
        raise ValueError(f"expected <tenant_id>:<label>, got {tag!r}")
    commit = label.endswith("-commit")
    out: dict[str, Any] = {"commit": commit, "bookings": {}}
    for entry in reports or []:
        booking_ref, read_ref = _parse(entry)
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                item = _undo(connection, tenant_id, booking_ref, read_ref, commit=commit, tag=tag)
        except Exception as exc:  # one booking never stops the next
            logger.exception("bulk_join_undo_failed", tag=tag, booking=booking_ref, read_journey=read_ref)
            item = {"failed": type(exc).__name__}
        out["bookings"][entry] = item
        logger.info("bulk_join_undo_item", tag=tag, booking=booking_ref, read_journey=read_ref, **item)
    return out
