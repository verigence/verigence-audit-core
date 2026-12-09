"""0276_vehicle_number_index -- "is this Journey a delivery" finds the VIN, it does not walk the Journey's values (2026-12-09).

Hosting cost, product owner 9 Dec 2026. A Journey is a delivery when a VIN or chassis number
of its own vehicle is on file (uc03_delivery_start.DELIVERY_STARTED_SQL). The Journey list and
its counts ask that of every Journey of the Project on every call, and so do the upload
summary and the Analytics facts. Nothing held the two fields by Journey: each question walked
all of the Journey's values in the (Journey, document, field) index to find its one or two VIN
rows. Measured on live, 9 Dec, for one call of the Journey counts with no filter: 419 MB of
that index's and the table's pages touched (of 854 MB for the whole statement) and 270 of its
700 ms, about a thousand times a day; the upload summary did the same 435 times. It is the
largest single reason the database kept that 211 MB index in memory, and the database is
sized by the memory it has used in the last hour.

The index below holds exactly those rows -- the VIN and chassis values, by Journey -- with the
document and its type beside them, so the question goes straight to them. Nothing in the
statements changes and nothing in what they return. The value itself is not kept in the index
(a misread value can be any length, and an index row has a size limit).

Built CONCURRENTLY, outside the migration's transaction, as 0269's.
"""
from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0276_vehicle_number_index"
down_revision = "0275_same_file_lookup_functions"
branch_labels = None
depends_on = None

NAME = "ix_extracted_fields_vehicle_number"
_TABLE = "auditcore.journey_document_extracted_fields"


def upgrade() -> None:
    bind = op.get_bind()
    with op.get_context().autocommit_block():
        # A build cut short leaves an index Postgres will not use, under the name: remove it first.
        broken = bind.execute(text(
            "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'auditcore' AND c.relname = :name AND NOT i.indisvalid"), {"name": NAME}).first()
        if broken is not None:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS auditcore.{NAME}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {NAME} ON {_TABLE} "
            "USING btree (tenant_id, journey_id) INCLUDE (di_document_id, source_document_type_key) "
            "WHERE field_key IN ('vin_number', 'chassis_number')")
    op.execute(f"ANALYZE {_TABLE}")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS auditcore.{NAME}")
