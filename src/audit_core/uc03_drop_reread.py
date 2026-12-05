"""DROP_REREAD: the files of a deleted booking that came in through a bulk or Drive drop are read
again from the drop's own copies (2026-12-05).

A booking deleted -- by the system or by a person -- loses its pages in storage. When its files
came in through a drop (the web's bulk upload or the Google Drive intake), the drop kept its own
copy of each file (``p2_bulk_files.object_key``, under p2-bulk/...), which a journey deletion
does not touch. So such a booking can be read again without asking anyone for the file.

5 Dec 2026: two customers' Drive folders typed with one booking number were grouped into one
booking (ADI-SJ-261204-005, 55 documents), which a Reviewer deleted as
"Multiple files uploaded". The grouping is fixed (uc03_p2_drive_intake.number_in_doubt); this
job reads the two delivery files again, each by the fixed rule.

For each deleted journey reference it is given (``reports``; none, nothing is done):

- the latest completed deletion of that reference;
- the drop's files read or placed on that journey, whose copy is still in storage;
- nothing when the journey kept at a system deletion carries the deleted booking number (the two
  were one booking), or when no such file is left;
- with "-commit": each file is put back in its drop to be read -- a Drive file grouped by its
  customer folder as the intake groups it now, with the folder's number only where it names
  that customer's booking (``folder_number``); a web file by its name -- and the drop's reading
  job is asked for. The usual rules then decide: the customer's open booking takes the file, or
  a new booking is opened. The Drive folders that pointed at the deleted booking are cleared, and
  their vehicle photos wait for the new booking: the next Drive run takes them again.

A DRY RUN unless the tag ends with "-commit". Repeatable: a file already put back to be read, or
read since, is not put back again. The job row and the log carry references and counts only.
"""
from __future__ import annotations

import re
from typing import Any

import structlog
from sqlalchemy import Engine, text
from sqlalchemy.engine import Connection

from audit_core.db import set_tenant_context

logger = structlog.get_logger(__name__)

JOB = "DROP_REREAD"
ACTOR = "SYSTEM:DROP_REREAD"
_PLACED = ("READING", "NEW_BOOKING", "ADDED_TO_BOOKING", "KEPT_FOR_REVIEW")
_DIGITS = 7

_DELETION_SQL = """
    SELECT d.deletion_id, d.journey_id, d.journey_reference, d.booking_reference, d.kept_journey_id,
           d.kept_journey_reference, d.deleted_by_role, d.completed_at_utc
    FROM auditcore.p2_journey_deletions d
    WHERE d.tenant_id = :t AND d.journey_reference = :r AND d.deletion_status = 'COMPLETED'
    ORDER BY d.completed_at_utc DESC LIMIT 1
"""
_FILES_SQL = """
    SELECT b.file_id, b.bulk_id, b.original_filename, b.object_key, b.outcome, u.source,
           df.customer_folder_id, df.outlet_id, df.file_row_id
    FROM auditcore.p2_bulk_files b
    JOIN auditcore.p2_bulk_uploads u ON u.tenant_id = b.tenant_id AND u.bulk_id = b.bulk_id
    LEFT JOIN auditcore.p2_drive_files df ON df.tenant_id = b.tenant_id AND df.bulk_file_id = b.file_id
    WHERE b.tenant_id = :t AND (b.journey_id = :j OR b.placed_journey_id = :j) AND b.outcome = ANY(:placed)
    ORDER BY b.created_at_utc, b.original_filename
"""
_KEPT_CARRIES_SQL = """
    SELECT EXISTS (
        SELECT 1 FROM auditcore.journey_document_extracted_fields f
        JOIN auditcore.evidence e ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id
         AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE'
        WHERE f.tenant_id = :t AND f.journey_id = :j AND f.field_key = 'booking_reference_number'
          AND regexp_replace(f.effective_value #>> '{}', '[^0-9]', '', 'g') = :digits)
"""


def _digits(value: Any) -> str:
    return max(re.findall(r"[0-9]+", str(value or "")), key=len, default="")


def _in_storage(storage: Any, keys: list[str]) -> set[str]:
    """Which of these objects are in storage: each folder listed once."""
    found: set[str] = set()
    for folder in sorted({k.rsplit("/", 1)[0] + "/" for k in keys if "/" in k}):
        found |= set(storage.list_keys(folder))
    return {k for k in keys if k in found}


def _look(connection: Connection, tenant_id: str, reference: str, storage: Any) -> dict[str, Any]:
    row = connection.execute(text(_DELETION_SQL), {"t": tenant_id, "r": reference}).mappings().one_or_none()
    if row is None:
        return {"deleted": reference, "outcome": "NOT_FOUND"}
    item: dict[str, Any] = {"deleted": reference, "deletedBy": row["deleted_by_role"],
                            "deletedOn": row["completed_at_utc"].date().isoformat()}
    digits = _digits(row["booking_reference"])
    if (str(row["deleted_by_role"] or "").upper() == "SYSTEM" and row["kept_journey_id"] and len(digits) >= _DIGITS
            and connection.execute(text(_KEPT_CARRIES_SQL), {"t": tenant_id, "j": row["kept_journey_id"],
                                                             "digits": digits}).scalar_one()):
        return {**item, "outcome": "SKIPPED", "why": f"the booking kept, {row['kept_journey_reference']}, carries "
                                                     "this booking number: one booking"}
    files = [dict(f) for f in connection.execute(
        text(_FILES_SQL), {"t": tenant_id, "j": row["journey_id"], "placed": list(_PLACED)}).mappings().all()]
    present = _in_storage(storage, [str(f["object_key"]) for f in files if f["object_key"]])
    kept = [f for f in files if str(f["object_key"]) in present]
    item.update(files=len(kept), missing=len(files) - len(kept),
                drive=sum(1 for f in kept if f["customer_folder_id"]))
    if not kept:
        return {**item, "outcome": "SKIPPED", "why": "no file of a drop is left for it"
                + (" (the drop's copies are gone)" if files else " (its files did not come in through a drop)")}
    return {**item, "outcome": "REREAD", "journey_id": row["journey_id"], "kept_files": kept}


def _put_back(connection: Connection, tenant_id: str, item: dict[str, Any], *, tag: str) -> int:
    """Each file back in its drop to be read by the rules of today; the drops asked to read."""
    from audit_core.uc03_p2_bulk_upload import request_job
    from audit_core.uc03_p2_drive_intake import (
        _folder,
        _group_key,
        folder_number,
        number_in_doubt,
    )

    reason = (f"Read again: the booking it was read on, {item['deleted']}, was deleted; the drop's own copy is read "
              "by today's rules")
    for file in item["kept_files"]:
        group, number = None, None
        if file["customer_folder_id"]:
            folder = _folder(connection, tenant_id, file["customer_folder_id"])
            group = _group_key(file, folder, in_doubt=number_in_doubt(connection, tenant_id, folder))
            number = folder_number(connection, tenant_id, folder)
        connection.execute(
            text("UPDATE auditcore.p2_bulk_files SET outcome='PENDING', group_key=:g, booking_number=:n, journey_id=NULL, "
                 "batch_id=NULL, placed_journey_id=NULL, placed_reference=NULL, target_journey_id=NULL, detail=:d, "
                 "updated_at_utc=now() WHERE tenant_id=:t AND file_id=:f"),
            {"t": tenant_id, "f": file["file_id"], "g": group, "n": number, "d": reason},
        )
    folders = sorted({str(f["customer_folder_id"]) for f in item["kept_files"] if f["customer_folder_id"]})
    if folders:
        # The folders learn their booking again from the reading (uc03_p2_drive_intake.settle).
        connection.execute(
            text("UPDATE auditcore.p2_drive_folders SET journey_id=NULL, updated_at_utc=now() "
                 "WHERE tenant_id=:t AND drive_folder_id = ANY(:f) AND journey_id=:j"),
            {"t": tenant_id, "f": folders, "j": item["journey_id"]},
        )
        connection.execute(
            text("UPDATE auditcore.p2_drive_files SET journey_id=NULL, updated_at_utc=now() "
                 "WHERE tenant_id=:t AND customer_folder_id = ANY(:f) AND journey_id=:j AND lane <> 'PHOTO'"),
            {"t": tenant_id, "f": folders, "j": item["journey_id"]},
        )
        # Its vehicle photos went with the booking; they are still in Drive and wait for the new one.
        connection.execute(
            text("UPDATE auditcore.p2_drive_files SET file_status='WAITING', journey_id=NULL, photo_id=NULL, "
                 "taken_at_utc=NULL, detail=:d, updated_at_utc=now() "
                 "WHERE tenant_id=:t AND customer_folder_id = ANY(:f) AND journey_id=:j AND lane='PHOTO' "
                 "AND gone_from_drive_at_utc IS NULL"),
            {"t": tenant_id, "f": folders, "j": item["journey_id"],
             "d": "Waits for the customer's booking again: the one it was on was deleted"},
        )
    for bulk_id in sorted({str(f["bulk_id"]) for f in item["kept_files"]}):
        connection.execute(
            text("UPDATE auditcore.p2_bulk_uploads SET status='SUBMITTED', finished_at_utc=NULL, updated_at_utc=now() "
                 "WHERE tenant_id=:t AND bulk_id=:b AND status IN ('DONE', 'FAILED')"),
            {"t": tenant_id, "b": bulk_id},
        )
        request_job(connection, kind="BULK_UPLOAD", tenant_id=tenant_id, bulk_id=bulk_id, by=ACTOR)
    logger.info("drop_reread_put_back", tenant_id=tenant_id, tag=tag, deleted=item["deleted"],
                files=len(item["kept_files"]), folders=len(folders))
    return len(item["kept_files"])


def _shown(item: dict[str, Any], outcome: str) -> dict[str, Any]:
    return {k: v for k, v in {**item, "outcome": outcome}.items() if k not in ("kept_files", "journey_id")}


def run_drop_reread(engine: Engine, tag: str, reports: list[str] | None) -> dict[str, Any]:
    """DROP_REREAD for ``tag`` (``<tenant_id>:<label>``, "-commit" to act) and the deleted journey
    references in ``reports``."""
    from audit_core.uc03_p2_storage import get_p2_document_storage

    tenant_id, _, label = str(tag).partition(":")
    if not tenant_id or not label:
        raise ValueError(f"expected <tenant_id>:<label>, got {tag!r}")
    commit = label.endswith("-commit")
    storage = get_p2_document_storage()
    references = sorted({r.strip() for r in (reports or []) if r and r.strip()})
    totals = {"commit": commit, "given": len(references), "would_reread": 0, "reread": 0, "files": 0,
              "skipped": 0, "not_found": 0, "failed": 0}
    items: list[dict[str, Any]] = []
    for reference in references:
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                item = _look(connection, tenant_id, reference, storage)
                outcome = item["outcome"]
                if outcome == "REREAD":
                    if commit:
                        totals["files"] += _put_back(connection, tenant_id, item, tag=tag)
                    else:
                        outcome = "WOULD_REREAD"
        except Exception as exc:
            totals["failed"] += 1
            items.append({"deleted": reference, "outcome": "FAILED", "why": f"{type(exc).__name__}: {exc}"[:300]})
            logger.warning("drop_reread_failed", tenant_id=tenant_id, tag=tag, reference=reference, exc_info=True)
            continue
        totals[{"WOULD_REREAD": "would_reread", "REREAD": "reread", "SKIPPED": "skipped",
                "NOT_FOUND": "not_found"}[outcome]] += 1
        items.append(_shown(item, outcome))
        logger.info("drop_reread_item", tenant_id=tenant_id, tag=tag, **_shown(item, outcome))
    logger.info("drop_reread_finished", tenant_id=tenant_id, tag=tag, **totals)
    return {**totals, "items": items}


__all__ = ["JOB", "run_drop_reread"]
