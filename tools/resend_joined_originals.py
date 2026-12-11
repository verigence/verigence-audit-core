"""One-shot (2026-12-11): the original file of a read journey that a join deleted, sent again from
its kept copy to the booking it joined, so the pages the join could not carry -- pages refused
as blurred or faded and swept at day end -- are read there. Pages already on the booking are
recognised by their scan fingerprint at the split and not read again (uc03_p2_worker._split_batch).

Live, 11 Dec: ADI-BM-261201-018 joined ADI-BO-261113-039 (RAKESH KUMAR DASH) with 10 read pages;
its 13 refused pages, the gate pass of 9 Nov among them, were deleted with it.

JOINED_REFERENCES: the deleted read journeys, comma separated. APPLY unset: a dry run.
Prints references and file names only."""
from __future__ import annotations

import os
import sys
from datetime import UTC, datetime

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_p2_our_side_reupload import _send, new_batch_id

TENANT = os.environ.get("RESEND_TENANT", "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572")


def main() -> int:
    apply = os.environ.get("APPLY", "").strip() in ("1", "true", "yes")
    refs = [r.strip() for r in os.environ.get("JOINED_REFERENCES", "").split(",") if r.strip()]
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.begin() as connection:
        set_tenant_context(connection, TENANT)
        rows = [dict(r) for r in connection.execute(text(
            """
            SELECT d.journey_reference, d.kept_journey_id AS journey_id, d.kept_journey_reference,
                   f.original_filename, f.content_type, f.size_bytes, f.object_key AS original_object_key,
                   f.uploaded_by_actor_id, split_part(f.object_key, '/', 4) AS kept_name
            FROM auditcore.p2_journey_deletions d
            JOIN auditcore.p2_deleted_journey_files f ON f.tenant_id = d.tenant_id AND f.deletion_id = d.deletion_id
            JOIN auditcore.journeys k ON k.tenant_id = d.tenant_id AND k.journey_id = d.kept_journey_id
            WHERE d.tenant_id = :t AND d.journey_reference = ANY(:refs) AND d.deletion_status = 'COMPLETED'
              AND d.deletion_kind IN ('BULK_JOIN', 'SAME_FILE') AND d.restored_journey_id IS NULL
              AND f.removed_at_utc IS NULL AND f.object_key IS NOT NULL
              AND f.original_filename NOT LIKE '% from %-%-% - %'
            ORDER BY d.journey_reference, f.file_no
            """), {"t": TENANT, "refs": refs}).mappings().all()]
    print(f"RESEND-JOINED found={len(rows)} for {len(refs)} reference(s) apply={apply}")
    now = datetime.now(UTC)
    for row in rows:
        # The kept copy is named <file_no>-<batch_id>: the original upload's batch.
        row["batch_id"] = row["kept_name"].split("-", 1)[1]
        row["never_split"] = False
        with engine.begin() as connection:
            set_tenant_context(connection, TENANT)
            sent = connection.execute(text("SELECT 1 FROM auditcore.p2_upload_batches WHERE tenant_id=:t AND batch_id=:b"),
                                      {"t": TENANT, "b": new_batch_id(row["batch_id"])}).first()
        what = "already sent again" if sent else ("SENT" if apply else "WOULD_SEND")
        if apply and not sent:
            _send(engine, TENANT, row, tag=f"{TENANT}:resend-joined-2026-12-11-commit", now=now)
        print(f"RESEND-JOINED {what} {row['journey_reference']} -> {row['kept_journey_reference']}: "
              f"{row['original_filename']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
