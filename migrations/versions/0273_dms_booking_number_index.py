"""0273_dms_booking_number_index -- a booking number is found in the dealership's register (2026-12-05).

The same-file check asks the DMS booking dump whether the booking numbers read on two files are
bookings the dealership itself lists (uc03_p2_same_file._register_bookings): one look per check,
by the digits of the number. The dump rows had no index on the number (21,754 rows on the live
Project on 5 Dec 2026, growing with every day's dump), so each look would read them all.

The index holds the booking rows only, by Project and the number's digits -- the expression the
look uses. Built CONCURRENTLY; nothing a statement returns changes.
"""
from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0273_dms_booking_number_index"
down_revision = "0272_ready_work_look"
branch_labels = None
depends_on = None

_NAME = "ix_p2_dms_dump_rows_booking_digits"


def upgrade() -> None:
    bind = op.get_bind()
    with op.get_context().autocommit_block():
        # A build cut short leaves an index Postgres will not use, under the name: remove it first.
        broken = bind.execute(text(
            "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'auditcore' AND c.relname = :name AND NOT i.indisvalid"), {"name": _NAME}).first()
        if broken is not None:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS auditcore.{_NAME}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_NAME} "
            "ON auditcore.p2_dms_dump_rows "
            "(tenant_id, (regexp_replace(COALESCE(booking_number, ''), '[^0-9]', '', 'g'))) "
            "WHERE dump_kind = 'BOOKING'")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS auditcore.{_NAME}")
