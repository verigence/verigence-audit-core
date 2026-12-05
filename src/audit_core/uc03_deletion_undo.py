"""DELETION_UNDO: a booking the system deleted is opened again from the copies of its uploaded
files (2026-12-05).

Product owner 5 Dec 2026, "pls fix the wrong delete". A deletion the system makes keeps a copy
of every file uploaded to the journey for a time (uc03_p2_journey_delete.keep_uploaded_files,
``p2_deleted_journey_files``). For each deleted journey reference it is given (``reports``;
none, nothing is done) this job:

- finds the system's completed deletion of that reference and the copies still kept for that
  journey (under this deletion or an earlier attempt of it);
- opens a booking for the PC who had uploaded it, at its outlet, the one way a booking is
  opened (uc03_p2_api.start_p2_journey), and gives it back its reference. The booking is
  opened today and says so: the day it was first created and the day it was deleted are in its
  history (BOOKING_RESTORED), not written back over its dates;
- uploads each kept file to it, byte for byte, under the person who had uploaded it: split and
  read like any upload (the pages are read once more -- the readings went with the deletion);
- writes on the deletion record which booking it is now (``restored_journey_id``).

A booking restored this way is, by that decision, not the booking that was kept when it was
deleted: the same-file check never deletes or joins the two again
(uc03_p2_same_file.declared_apart).

Nothing to do, with the reason: no such deletion; deleted by a person (a Team Lead's or
Reviewer's own deletion keeps no copy); no copy kept (deleted before 5 Dec 2026, or the keeping
time has passed -- then DELETED_BY_MISTAKE asks the PC for the file); no PC on the record.

Started as worker job ``DELETION_UNDO``. A DRY RUN unless the tag ends with "-commit".
Repeatable: the booking is opened once, each file is uploaded once. The job row and the log
carry references and counts only.
"""
from __future__ import annotations

from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

import structlog
from sqlalchemy import Engine, text
from sqlalchemy.engine import Connection

from audit_core.db import set_tenant_context

logger = structlog.get_logger(__name__)

JOB = "DELETION_UNDO"
ACTOR = "SYSTEM:DELETION_UNDO"
EVENT = "BOOKING_RESTORED"

_DELETION_SQL = """
    SELECT d.deletion_id, d.journey_id, d.journey_reference, d.outlet_id, d.pc_actor_id, d.pc_name,
           d.completed_at_utc, d.journey_created_at_utc, d.kept_journey_reference, d.deleted_by_role,
           d.restored_journey_id,
           (SELECT j.journey_reference FROM auditcore.journeys j
            WHERE j.tenant_id = d.tenant_id AND j.journey_id = d.restored_journey_id) AS restored_reference
    FROM auditcore.p2_journey_deletions d
    WHERE d.tenant_id = :t AND d.journey_reference = :r AND d.deletion_status = 'COMPLETED'
    ORDER BY d.completed_at_utc DESC LIMIT 1
"""
# The copies kept for that journey: under this deletion, or an earlier attempt of it.
_FILES_SQL = """
    SELECT f.deletion_id, f.file_no, f.object_key, f.original_filename, f.content_type, f.size_bytes, f.sha256,
           f.uploaded_by_actor_id
    FROM auditcore.p2_deleted_journey_files f
    JOIN auditcore.p2_journey_deletions d ON d.tenant_id = f.tenant_id AND d.deletion_id = f.deletion_id
    WHERE f.tenant_id = :t AND d.journey_id = :j AND f.removed_at_utc IS NULL
    ORDER BY f.uploaded_at_utc NULLS LAST, f.deletion_id, f.file_no
"""


def _look(connection: Connection, tenant_id: str, reference: str) -> dict[str, Any]:
    row = connection.execute(text(_DELETION_SQL), {"t": tenant_id, "r": reference}).mappings().one_or_none()
    if row is None:
        return {"deleted": reference, "outcome": "NOT_FOUND"}
    item: dict[str, Any] = {"deleted": reference, "kept": row["kept_journey_reference"],
                            "deletedOn": row["completed_at_utc"].date().isoformat()}
    if str(row["deleted_by_role"] or "").upper() != "SYSTEM":
        return {**item, "outcome": "SKIPPED", "why": "deleted by a person: no copy of its files is kept"}
    files, seen = [], set()
    for f in connection.execute(text(_FILES_SQL), {"t": tenant_id, "j": row["journey_id"]}).mappings().all():
        # One copy of a file: an attempt continued later kept it under each attempt.
        same = (f["original_filename"], f["size_bytes"], f["sha256"])
        if f["sha256"] and same in seen:
            continue
        seen.add(same)
        files.append(dict(f))
    item["files"] = len(files)
    if row["restored_journey_id"] is not None and row["restored_reference"] is not None:
        return {**item, "outcome": "RESTORE", "row": dict(row), "kept_files": files,
                "as": row["restored_reference"]}
    if not files:
        return {**item, "outcome": "SKIPPED",
                "why": "no copy of its files is kept (deleted before copies were kept, or their time has passed)"}
    if not row["pc_actor_id"] or not row["outlet_id"]:
        return {**item, "outcome": "SKIPPED", "why": "the deletion record names no PC or outlet to open it for"}
    return {**item, "outcome": "RESTORE", "row": dict(row), "kept_files": files}


def _open(connection: Connection, tenant_id: str, row: dict[str, Any], *, tag: str) -> UUID:
    """The booking, opened again once for this deletion, with its reference back."""
    from audit_core.uc03_p2_api import start_p2_journey
    from audit_core.uc03_p2_runtime import record_activity

    if row["restored_journey_id"] is not None:
        return UUID(str(row["restored_journey_id"]))
    first = row["journey_created_at_utc"]
    details = {"restoredFrom": row["journey_reference"], "deletionId": str(row["deletion_id"]),
               "firstCreatedOn": first.date().isoformat() if first else None,
               "deletedOn": row["completed_at_utc"].date().isoformat(), "keptThen": row["kept_journey_reference"],
               "by": "Verigence", "job": tag}
    opened = start_p2_journey(
        connection, tenant_id=tenant_id, actor_id=str(row["pc_actor_id"]), outlet_id=UUID(str(row["outlet_id"])),
        customer_name=None, created_by_name=row["pc_name"], idempotency_key=f"deletion-undo:{row['deletion_id']}",
        started_details=details,
    )
    journey_id = UUID(str(opened["journeyId"]))
    # Its own reference back, where no booking has taken it since (a deleted journey's number
    # is never given out again: uc03_p2_api._assign_readable_reference).
    connection.execute(
        text("""
            UPDATE auditcore.journeys j
            SET journey_reference = :r
            WHERE j.tenant_id = :t AND j.journey_id = :j
              AND NOT EXISTS (SELECT 1 FROM auditcore.journeys o WHERE o.tenant_id = j.tenant_id
                              AND o.journey_reference = :r AND o.journey_id <> j.journey_id)
        """),
        {"t": tenant_id, "j": journey_id, "r": row["journey_reference"]},
    )
    connection.execute(
        text("UPDATE auditcore.p2_journey_deletions SET restored_journey_id = :j, restored_at_utc = now() "
             "WHERE tenant_id = :t AND deletion_id = :d"),
        {"t": tenant_id, "j": journey_id, "d": row["deletion_id"]},
    )
    record_activity(
        connection, tenant_id=tenant_id, journey_id=journey_id, event_type=EVENT, subject_type="JOURNEY",
        subject_id=str(journey_id),
        details={**details, "why": "The system had deleted this booking as a duplicate; it is a booking of its own. "
                                   "Opened again from the copies of its uploaded files; its pages are read once more."},
        correlation_id=f"deletion-undo:{row['deletion_id']}",
    )
    return journey_id


def _upload(engine: Engine, tenant_id: str, journey_id: UUID, row: dict[str, Any], file: dict[str, Any], *,
            tag: str) -> bool:
    """One kept file, byte for byte, uploaded to the booking. False when it is there already."""
    from audit_core.uc03_p2_object_keys import original_key, upload_labels
    from audit_core.uc03_p2_runtime import enqueue_work, record_activity
    from audit_core.uc03_p2_storage import get_p2_document_storage

    batch_id = uuid5(NAMESPACE_URL, f"verigence:p2-deletion-undo:{file['deletion_id']}:{file['file_no']}")
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        if connection.execute(
                text("SELECT 1 FROM auditcore.p2_upload_batches WHERE tenant_id=:t AND batch_id=:b"),
                {"t": tenant_id, "b": batch_id}).scalar_one_or_none():
            return False
        labels = upload_labels(connection, tenant_id=tenant_id, journey_id=journey_id)
    storage = get_p2_document_storage()
    payload = storage.get_object(str(file["object_key"]))
    content_type = file["content_type"] or "application/octet-stream"
    key = original_key(tenant_id, journey_id, batch_id, filename=file["original_filename"], outlet_name=labels[0],
                       pc_name=labels[1], customer_name=labels[2])
    storage.put_object(key, payload, content_type=content_type)
    uploader = str(file["uploaded_by_actor_id"] or row["pc_actor_id"])
    correlation = f"deletion-undo:{file['deletion_id']}:{file['file_no']}"
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        inserted = connection.execute(
            text(
                """
                INSERT INTO auditcore.p2_upload_batches (
                    tenant_id, batch_id, journey_id, client_upload_id, original_filename, content_type, size_bytes,
                    sha256, page_count, original_object_key, batch_status, uploaded_by_actor_id, correlation_id
                ) VALUES (:t, :b, :j, :client, :name, :ct, :size, :sha, 0, :key, 'UPLOADED', :by, :correlation)
                ON CONFLICT DO NOTHING RETURNING batch_id
                """
            ),
            {"t": tenant_id, "b": batch_id, "j": journey_id,
             "client": f"deletion-undo-{file['deletion_id']}-{file['file_no']}",
             "name": str(file["original_filename"])[:250], "ct": content_type, "size": len(payload),
             "sha": file["sha256"], "key": key, "by": uploader, "correlation": correlation},
        ).scalar_one_or_none()
        if inserted is None:
            return False
        enqueue_work(
            connection, tenant_id=tenant_id, journey_id=journey_id, work_type="SPLIT_BATCH", work_key=str(batch_id),
            payload={"batchId": str(batch_id), "uploadedBy": uploader, "uploadedByRole": "PC"},
            correlation_id=correlation,
        )
        record_activity(
            connection, tenant_id=tenant_id, journey_id=journey_id, event_type="UPLOAD_ACCEPTED",
            subject_type="UPLOAD_BATCH", subject_id=str(batch_id),
            details={"filename": file["original_filename"], "sizeBytes": len(payload), "by": "DELETION_UNDO",
                     "restoredFrom": row["journey_reference"], "job": tag},
            correlation_id=correlation,
        )
    return True


def _shown(item: dict[str, Any], outcome: str) -> dict[str, Any]:
    return {k: v for k, v in {**item, "outcome": outcome}.items() if k not in ("row", "kept_files")}


def run_deletion_undo(engine: Engine, tag: str, reports: list[str] | None) -> dict[str, Any]:
    """DELETION_UNDO for ``tag`` (``<tenant_id>:<label>``, "-commit" to act) and the deleted
    journey references in ``reports``."""
    tenant_id, _, label = str(tag).partition(":")
    if not tenant_id or not label:
        raise ValueError(f"expected <tenant_id>:<label>, got {tag!r}")
    commit = label.endswith("-commit")
    references = sorted({r.strip() for r in (reports or []) if r and r.strip()})
    totals = {"commit": commit, "given": len(references), "would_restore": 0, "restored": 0, "already_restored": 0,
              "files_uploaded": 0, "skipped": 0, "not_found": 0, "failed": 0}
    items: list[dict[str, Any]] = []
    for reference in references:
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                item = _look(connection, tenant_id, reference)
                outcome = item["outcome"]
                journey_id = None
                if outcome == "RESTORE" and commit:
                    journey_id = _open(connection, tenant_id, item["row"], tag=tag)
            if outcome == "RESTORE":
                if not commit:
                    outcome = "ALREADY_RESTORED" if item.get("as") else "WOULD_RESTORE"
                else:
                    uploaded = sum(_upload(engine, tenant_id, journey_id, item["row"], file, tag=tag)
                                   for file in item["kept_files"])
                    totals["files_uploaded"] += uploaded
                    item["filesUploaded"] = uploaded
                    outcome = "ALREADY_RESTORED" if item.get("as") and not uploaded else "RESTORED"
                    with engine.begin() as connection:
                        set_tenant_context(connection, tenant_id)
                        item["as"] = connection.execute(
                            text("SELECT journey_reference FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
                            {"t": tenant_id, "j": journey_id}).scalar_one()
        except Exception as exc:
            totals["failed"] += 1
            items.append({"deleted": reference, "outcome": "FAILED", "why": f"{type(exc).__name__}: {exc}"[:300]})
            logger.warning("deletion_undo_failed", tenant_id=tenant_id, tag=tag, reference=reference, exc_info=True)
            continue
        totals[{"WOULD_RESTORE": "would_restore", "RESTORED": "restored", "ALREADY_RESTORED": "already_restored",
                "SKIPPED": "skipped", "NOT_FOUND": "not_found"}[outcome]] += 1
        items.append(_shown(item, outcome))
        logger.info("deletion_undo_item", tenant_id=tenant_id, tag=tag, **_shown(item, outcome))
    logger.info("deletion_undo_finished", tenant_id=tenant_id, tag=tag, **totals)
    return {**totals, "items": items}


__all__ = ["EVENT", "JOB", "run_deletion_undo"]
