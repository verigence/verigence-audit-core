"""0271_copied_page_events_index -- a carried page's copy event is found by its upload (2026-12-03).

Product owner 3 Dec 2026 (hosting cost). The upload summary every tracker, My Work and My Day
reads (uc03_p2_upload_kind.upload_days) asks, for each Journey and day uploaded to, whether the
day's first file was carried from a bulk or Drive file read on a Journey of its own: the copy's
activity event (DOCUMENT_COPIED_FROM_DUPLICATE, on that upload) names it. The only index that
reaches those events is the one on the Journey, so every activity event of the Journey was read
to find the one or none that matters -- measured on the live database for 35 days of uploads:
4,083 lookups, 3.9 of the 4.6 GB of pages the read still touched after 0258 and the change of
3 Dec, and the reason most of the 343 MB activity table stays in the database's memory.

The index holds the copy events only (a few thousand of 0.9 million rows), by Journey and
upload, as ix_p2_activity_events_page_marks (0219) does for swept and removed pages. Built
CONCURRENTLY; nothing a statement returns changes.
"""
from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0271_copied_page_events_index"
down_revision = "0270_duplicate_lookup_functions"
branch_labels = None
depends_on = None

_NAME = "ix_p2_activity_events_copied"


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
            "ON auditcore.p2_activity_events (tenant_id, journey_id, subject_id) "
            "WHERE event_type = 'DOCUMENT_COPIED_FROM_DUPLICATE'")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS auditcore.{_NAME}")
