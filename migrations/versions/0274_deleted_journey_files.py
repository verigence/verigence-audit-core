"""0274_deleted_journey_files -- a system deletion keeps the booking's uploaded files for a time (2026-12-05).

Product owner 5 Dec 2026, "pls fix the wrong delete": five bookings the system had deleted as
duplicates were separate bookings, and could not be put back -- a deletion removed the
journey's pages from storage and from Document Intelligence at once, and the record kept the
booking's details only. Each had to be asked for again from its PC.

From this migration a deletion the system makes (uc03_p2_journey_delete.system_delete_journey)
first copies every file uploaded to the journey to a place of its own in storage, and lists
the copies here. DELETION_UNDO (uc03_deletion_undo) opens the booking again from them. The
copies are removed after ``keep_until_utc`` (30 days unless set otherwise).

- p2_deleted_journey_files: one row per uploaded file kept, under its deletion.
- p2_journey_deletions.restored_journey_id / restored_at_utc: the booking opened again from
  the kept files. The same-file check reads it: a booking restored after a deletion is not the
  booking that was kept then (uc03_p2_same_file.declared_apart).

Row security as p2_file_moves: a Project reads and writes its own rows; the runtime never
deletes them.
"""
from __future__ import annotations

from alembic import op

revision = "0274_deleted_journey_files"
down_revision = "0273_dms_booking_number_index"
branch_labels = None
depends_on = None

_RUNTIME_ROLE = "audit_core_runtime"
_TABLE = "p2_deleted_journey_files"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS auditcore.{_TABLE} (
            tenant_id             varchar(128) NOT NULL,
            deletion_id           uuid         NOT NULL,
            file_no               integer      NOT NULL,
            object_key            text         NOT NULL,
            original_filename     varchar(500) NOT NULL,
            content_type          varchar(160),
            size_bytes            bigint       NOT NULL CHECK (size_bytes >= 0),
            sha256                varchar(64),
            uploaded_by_actor_id  varchar(160),
            uploaded_at_utc       timestamptz,
            kept_at_utc           timestamptz  NOT NULL DEFAULT now(),
            keep_until_utc        timestamptz  NOT NULL,
            removed_at_utc        timestamptz,
            PRIMARY KEY (tenant_id, deletion_id, file_no)
        )
        """
    )
    op.execute(
        f"CREATE INDEX IF NOT EXISTS ix_{_TABLE}_due ON auditcore.{_TABLE} (tenant_id, keep_until_utc) "
        "WHERE removed_at_utc IS NULL"
    )
    op.execute(f"ALTER TABLE auditcore.{_TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE auditcore.{_TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{_TABLE} ON auditcore.{_TABLE}")
    op.execute(
        f"CREATE POLICY tenant_isolation_{_TABLE} ON auditcore.{_TABLE} "
        "USING (tenant_id = auditcore.current_tenant_id()) "
        "WITH CHECK (tenant_id = auditcore.current_tenant_id())"
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON auditcore.{_TABLE} TO {_RUNTIME_ROLE}")
    op.execute(f"REVOKE DELETE ON auditcore.{_TABLE} FROM {_RUNTIME_ROLE}")
    op.execute("ALTER TABLE auditcore.p2_journey_deletions "
               "ADD COLUMN IF NOT EXISTS restored_journey_id uuid, "
               "ADD COLUMN IF NOT EXISTS restored_at_utc timestamptz")
    op.execute("CREATE INDEX IF NOT EXISTS ix_p2_journey_deletions_restored ON auditcore.p2_journey_deletions "
               "(tenant_id, restored_journey_id) WHERE restored_journey_id IS NOT NULL")
    # The runtime may update named columns of the deletion record only (0158): these two as well.
    op.execute("GRANT UPDATE (restored_journey_id, restored_at_utc) ON auditcore.p2_journey_deletions "
               f"TO {_RUNTIME_ROLE}")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS auditcore.ix_p2_journey_deletions_restored")
    op.execute("ALTER TABLE auditcore.p2_journey_deletions "
               "DROP COLUMN IF EXISTS restored_journey_id, DROP COLUMN IF EXISTS restored_at_utc")
    op.execute(f"DROP TABLE IF EXISTS auditcore.{_TABLE}")
