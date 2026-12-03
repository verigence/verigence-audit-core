"""0269_duplicate_lookup_indexes -- a booking's duplicate check finds the matching values, it does not read the Project (2026-12-03).

Hosting cost, product owner 3 Dec 2026. Every check of a booking asked the values table for
the other bookings that share its PAN, Aadhaar, mobile, surname, pincode, booking number,
receipt number or chassis. Nothing let Postgres go to a value: it fetched every name, mobile
and number row of the Project -- about 60,000 rows spread over most pages of the table, 0.3 s
and 0.55 s for the two lookups on the live database -- to keep the handful that matched.
On the morning of 3 Dec these two lookups were about half of all the database time the
application used.

The indexes below hold exactly what the lookups compare (uc03_duplicate_booking_detection:
the digits of a number, the last ten digits of a mobile, a name in capitals, a booking or
receipt number with its punctuation removed, the last eight characters of a chassis), only
for the fields they are asked about. tests/test_duplicate_lookup_indexes.py checks that each
lookup is answered from its index and returns what the old statement returned.

Built CONCURRENTLY, outside the migration's transaction: the values table is written to all
day and a plain CREATE INDEX would hold those writes for the length of each build.
"""
from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0269_duplicate_lookup_indexes"
down_revision = "0268_grid_without_carry"
branch_labels = None
depends_on = None

_TABLE = "auditcore.journey_document_extracted_fields"
_TEXT = "(effective_value #>> '{}')"
_DIGITS = f"regexp_replace({_TEXT}, '[^0-9]', '', 'g')"
_ALNUM = f"upper(regexp_replace({_TEXT}, '[^A-Za-z0-9]', '', 'g'))"
_UPPER = f'upper({_TEXT} COLLATE "C")'
_ODD = (f"(jsonb_typeof(effective_value) IN ('object', 'array') "
        f"OR (jsonb_typeof(effective_value) = 'number' AND strpos({_TEXT}, '.') > 0) "
        f"OR octet_length({_TEXT}) <> char_length({_TEXT}))")

# name -> (what follows "ON <table>", the rows it holds)
INDEXES: dict[str, tuple[str, str]] = {
    "ix_jdef_identity_digits": (
        f"USING btree (tenant_id, field_key, ({_DIGITS}))",
        "effective_value IS NOT NULL AND field_key IN ('pan_number', 'aadhaar_number', 'address_pincode')"),
    "ix_jdef_phone_tail": (
        f"USING btree (tenant_id, (right({_DIGITS}, 10)))",
        "effective_value IS NOT NULL AND field_key = 'customer_phone'"),
    "ix_jdef_person_names_trgm": (
        f"USING gin (({_UPPER}) {{trgm}})",
        ("effective_value IS NOT NULL AND field_key IN ('aadhaar_name', 'pan_name', 'customer_name', "
         "'aadhaar_relationship_name', 'pan_relationship_name', 'pan_father_name')")),
    "ix_jdef_identity_odd_values": (
        "USING btree (tenant_id, journey_id)",
        ("effective_value IS NOT NULL AND field_key IN ('pan_number', 'aadhaar_number', 'customer_phone', "
         f"'address_pincode') AND {_ODD}")),
    "ix_jdef_booking_receipt_number": (
        f"USING btree (tenant_id, field_key, ({_ALNUM}))",
        "effective_value IS NOT NULL AND field_key IN ('booking_reference_number', 'receipt_number')"),
    "ix_jdef_chassis_tail": (
        f"USING btree (tenant_id, (right({_ALNUM}, 8)))",
        "effective_value IS NOT NULL AND field_key IN ('chassis_number', 'vin_number')"),
}


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    bind = op.get_bind()
    trgm = bind.execute(text(
        "SELECT quote_ident(n.nspname) || '.gin_trgm_ops' FROM pg_opclass c "
        "JOIN pg_namespace n ON n.oid = c.opcnamespace WHERE c.opcname = 'gin_trgm_ops' LIMIT 1")).scalar_one()
    with op.get_context().autocommit_block():
        for name, (shape, rows) in INDEXES.items():
            # A build cut short leaves an index Postgres will not use, under the name: remove it first.
            broken = bind.execute(text(
                "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'auditcore' AND c.relname = :name AND NOT i.indisvalid"), {"name": name}).first()
            if broken is not None:
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS auditcore.{name}")
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {_TABLE} "
                       f"{shape.replace('{trgm}', trgm)} WHERE {rows}")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name in INDEXES:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS auditcore.{name}")
