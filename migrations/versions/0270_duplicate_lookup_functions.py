"""0270_duplicate_lookup_functions -- the duplicate lookups reach their indexes under row security (2026-12-03).

Migration 0269 built indexes on exactly what a booking's duplicate check compares. Run by
hand on the live database the two lookups then took 0.2 to 16 ms (from 291 and 552 ms). Run
by the application they still took 130 and 118 ms.

The difference is the role. The application's role (audit_core_runtime) is under row level
security on the values table, and under row security Postgres will not use a comparison as
an index condition unless every function in it is marked leakproof -- ``regexp_replace``,
``upper`` and ``LIKE`` are not. It applies the Project filter first and the comparison after,
to every name, mobile and number row of the Project, exactly as before the indexes existed.
Measured on live, the same 14 calls: 3.9 ms and 0.2 ms as the owning role, 130 ms and 118 ms
as audit_core_runtime.

So the two lookups are functions that run with their owner's rights (the migration role,
which row security does not hold back) and keep the Project themselves: each answers only
for the Project the session is in (``auditcore.current_tenant_id()``) -- no rows for any other,
as row security has it -- and every table in them is read by that Project. That is the same separation row security gives, with
the comparison free to use its index. The statements inside are the ones of
uc03_duplicate_booking_detection as merged with 0269, word for word;
tests/test_duplicate_lookup_indexes.py holds them to what the lookups returned before.

To change what a lookup compares, replace its function in a new migration (and its index in
0269's list, if the compared expression changes).
"""
from __future__ import annotations

from alembic import op

revision = "0270_duplicate_lookup_functions"
down_revision = "0269_duplicate_lookup_indexes"
branch_labels = None
depends_on = None

_RUNTIME_ROLE = "audit_core_runtime"
# Whose rows may be read: the session's Project, as row security has it. A caller that row
# security does not hold back anyway (the owning role with no SET ROLE: migrations, the
# read-only tools) reads as it always could; anyone else asking for another Project than the
# session's -- or with none set -- gets no rows, which is what row security gave them.
_DECLARE = """
DECLARE
    v_role text := NULLIF(NULLIF(current_setting('role', true), ''), 'none');
    v_unrestricted boolean;"""
_GUARD = """
    IF p_tenant_id IS NULL THEN
        RETURN;
    END IF;
    IF p_tenant_id IS DISTINCT FROM auditcore.current_tenant_id()::text THEN
        SELECT r.rolsuper OR r.rolbypassrls INTO v_unrestricted
        FROM pg_catalog.pg_roles r WHERE r.rolname = COALESCE(v_role, session_user);
        IF NOT COALESCE(v_unrestricted, false) THEN
            RETURN;
        END IF;
    END IF;"""

_SHARING = """
CREATE OR REPLACE FUNCTION auditcore.duplicate_sharing_journeys(
    p_tenant_id text, p_journey_id uuid, p_pan_digits text, p_aadhaar text, p_mobile text,
    p_pincode text, p_surname_like text, p_relative_surname_like text)
RETURNS SETOF uuid
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, auditcore
AS $function$""" + _DECLARE + """
BEGIN""" + _GUARD + """
    RETURN QUERY
    SELECT k.journey_id
    FROM auditcore.journey_document_extracted_fields k
    WHERE k.tenant_id = p_tenant_id AND k.journey_id <> p_journey_id
      AND k.effective_value IS NOT NULL
      AND k.field_key = 'pan_number' AND regexp_replace((k.effective_value #>> '{}'), '[^0-9]', '', 'g') = CAST(p_pan_digits AS text)
    UNION

    SELECT k.journey_id
    FROM auditcore.journey_document_extracted_fields k
    WHERE k.tenant_id = p_tenant_id AND k.journey_id <> p_journey_id
      AND k.effective_value IS NOT NULL
      AND k.field_key = 'aadhaar_number' AND regexp_replace((k.effective_value #>> '{}'), '[^0-9]', '', 'g') = CAST(p_aadhaar AS text)
    UNION

    SELECT k.journey_id
    FROM auditcore.journey_document_extracted_fields k
    WHERE k.tenant_id = p_tenant_id AND k.journey_id <> p_journey_id
      AND k.effective_value IS NOT NULL
      AND k.field_key = 'customer_phone' AND right(regexp_replace((k.effective_value #>> '{}'), '[^0-9]', '', 'g'), 10) = CAST(p_mobile AS text)
    UNION

    SELECT k.journey_id
    FROM auditcore.journey_document_extracted_fields k
    WHERE k.tenant_id = p_tenant_id AND k.journey_id <> p_journey_id
      AND k.effective_value IS NOT NULL
      AND k.field_key IN ('aadhaar_relationship_name', 'pan_relationship_name', 'pan_father_name') AND upper((k.effective_value #>> '{}') COLLATE "C") LIKE CAST(p_surname_like AS text)
    UNION

    SELECT k.journey_id
    FROM auditcore.journey_document_extracted_fields k
    WHERE k.tenant_id = p_tenant_id AND k.journey_id <> p_journey_id
      AND k.effective_value IS NOT NULL
      AND k.field_key IN ('aadhaar_name', 'pan_name', 'customer_name') AND upper((k.effective_value #>> '{}') COLLATE "C") LIKE CAST(p_relative_surname_like AS text)
    UNION

    SELECT k.journey_id
    FROM auditcore.journey_document_extracted_fields k
    WHERE k.tenant_id = p_tenant_id AND k.journey_id <> p_journey_id
      AND k.effective_value IS NOT NULL
      AND k.field_key = 'address_pincode' AND regexp_replace((k.effective_value #>> '{}'), '[^0-9]', '', 'g') = CAST(p_pincode AS text)
      AND EXISTS (
          SELECT 1 FROM auditcore.journey_document_extracted_fields n
          WHERE n.tenant_id = k.tenant_id AND n.journey_id = k.journey_id
            AND n.field_key IN ('aadhaar_name', 'pan_name', 'customer_name') AND n.effective_value IS NOT NULL
            AND upper((n.effective_value #>> '{}') COLLATE "C") LIKE CAST(p_surname_like AS text))
    UNION

    SELECT k.journey_id
    FROM auditcore.journey_document_extracted_fields k
    WHERE k.tenant_id = p_tenant_id AND k.journey_id <> p_journey_id
      AND k.effective_value IS NOT NULL
      AND k.field_key IN ('pan_number', 'aadhaar_number', 'customer_phone', 'address_pincode') AND (jsonb_typeof(k.effective_value) IN ('object', 'array') OR (jsonb_typeof(k.effective_value) = 'number' AND strpos((k.effective_value #>> '{}'), '.') > 0) OR octet_length((k.effective_value #>> '{}')) <> char_length((k.effective_value #>> '{}')));
END
$function$
"""

_NUMBERS = """
CREATE OR REPLACE FUNCTION auditcore.duplicate_shared_numbers(
    p_tenant_id text, p_journey_id uuid, p_dealer_id uuid, p_bookings text[], p_receipts text[], p_chassis text[])
RETURNS TABLE (o_journey_id uuid, o_kind text, o_number text, o_amount text, o_payer text)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, auditcore
AS $function$""" + _DECLARE + """
BEGIN""" + _GUARD + """
    RETURN QUERY
SELECT DISTINCT v.journey_id, v.kind, v.number, v.amount, v.payer
    FROM (
        SELECT f.journey_id, j.dealer_id, 'B' AS kind, upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) AS number,

           (SELECT a.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields a
             WHERE a.tenant_id = f.tenant_id AND a.journey_id = f.journey_id
               AND a.di_document_id = f.di_document_id AND a.field_key = 'amount_paid'
               AND a.effective_value IS NOT NULL AND a.effective_value <> 'null'::jsonb
             ORDER BY a.confidence_score DESC NULLS LAST, a.updated_at_utc DESC LIMIT 1) AS amount,
           (SELECT d.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields d
             WHERE d.tenant_id = f.tenant_id AND d.journey_id = f.journey_id
               AND d.di_document_id = f.di_document_id AND d.field_key = 'customer_name'
               AND d.effective_value IS NOT NULL AND d.effective_value <> 'null'::jsonb
             ORDER BY d.confidence_score DESC NULLS LAST, d.updated_at_utc DESC LIMIT 1) AS payer
        FROM auditcore.journey_document_extracted_fields f
        JOIN auditcore.evidence e
          ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id AND e.di_document_id = f.di_document_id
         AND e.association_status = 'ACTIVE'
        JOIN auditcore.journeys j ON j.tenant_id = f.tenant_id AND j.journey_id = f.journey_id
        WHERE f.tenant_id = p_tenant_id AND f.journey_id <> p_journey_id
          AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
          AND f.field_key IN ('booking_reference_number') AND upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) = ANY(p_bookings)
          AND e.document_type_key IN ('booking_docket', 'booking_form')
          AND NOT EXISTS (
                      SELECT 1 FROM auditcore.evidence fe
                      WHERE fe.tenant_id = f.tenant_id AND fe.journey_id = f.journey_id
                        AND fe.di_document_id = f.di_document_id AND fe.association_status = 'FOREIGN')
                  AND NOT EXISTS (
                      SELECT 1 FROM auditcore.p2_document_queue fq
                      JOIN auditcore.p2_upload_batches fb
                        ON fb.tenant_id = fq.tenant_id AND fb.batch_id = fq.batch_id
                      WHERE fq.tenant_id = f.tenant_id AND fq.journey_id = f.journey_id
                        AND fq.di_document_id = f.di_document_id AND fb.identity_enforced_at_utc IS NOT NULL)
                  AND NOT EXISTS (
                      SELECT 1 FROM auditcore.evidence ve
                      WHERE ve.tenant_id = f.tenant_id AND ve.journey_id = f.journey_id
                        AND ve.di_document_id = f.di_document_id AND ve.association_status = 'VOIDED'
                        AND ve.void_reason IN ('P2_DOCUMENT_VOIDED', 'DI_DOCUMENT_NOT_FOUND')
                        AND NOT EXISTS (
                            SELECT 1 FROM auditcore.evidence ae
                            WHERE ae.tenant_id = f.tenant_id AND ae.journey_id = f.journey_id
                              AND ae.di_document_id = f.di_document_id AND ae.association_status = 'ACTIVE'))
        UNION ALL
        SELECT f.journey_id, j.dealer_id, 'R' AS kind, upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) AS number,

           (SELECT a.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields a
             WHERE a.tenant_id = f.tenant_id AND a.journey_id = f.journey_id
               AND a.di_document_id = f.di_document_id AND a.field_key = 'amount_paid'
               AND a.effective_value IS NOT NULL AND a.effective_value <> 'null'::jsonb
             ORDER BY a.confidence_score DESC NULLS LAST, a.updated_at_utc DESC LIMIT 1) AS amount,
           (SELECT d.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields d
             WHERE d.tenant_id = f.tenant_id AND d.journey_id = f.journey_id
               AND d.di_document_id = f.di_document_id AND d.field_key = 'customer_name'
               AND d.effective_value IS NOT NULL AND d.effective_value <> 'null'::jsonb
             ORDER BY d.confidence_score DESC NULLS LAST, d.updated_at_utc DESC LIMIT 1) AS payer
        FROM auditcore.journey_document_extracted_fields f
        JOIN auditcore.evidence e
          ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id AND e.di_document_id = f.di_document_id
         AND e.association_status = 'ACTIVE'
        JOIN auditcore.journeys j ON j.tenant_id = f.tenant_id AND j.journey_id = f.journey_id
        WHERE f.tenant_id = p_tenant_id AND f.journey_id <> p_journey_id
          AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
          AND f.field_key IN ('receipt_number') AND upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) = ANY(p_receipts)
          AND e.document_type_key IN ('dealer_receipt', 'payment_receipt')
          AND NOT EXISTS (
                      SELECT 1 FROM auditcore.evidence fe
                      WHERE fe.tenant_id = f.tenant_id AND fe.journey_id = f.journey_id
                        AND fe.di_document_id = f.di_document_id AND fe.association_status = 'FOREIGN')
                  AND NOT EXISTS (
                      SELECT 1 FROM auditcore.p2_document_queue fq
                      JOIN auditcore.p2_upload_batches fb
                        ON fb.tenant_id = fq.tenant_id AND fb.batch_id = fq.batch_id
                      WHERE fq.tenant_id = f.tenant_id AND fq.journey_id = f.journey_id
                        AND fq.di_document_id = f.di_document_id AND fb.identity_enforced_at_utc IS NOT NULL)
                  AND NOT EXISTS (
                      SELECT 1 FROM auditcore.evidence ve
                      WHERE ve.tenant_id = f.tenant_id AND ve.journey_id = f.journey_id
                        AND ve.di_document_id = f.di_document_id AND ve.association_status = 'VOIDED'
                        AND ve.void_reason IN ('P2_DOCUMENT_VOIDED', 'DI_DOCUMENT_NOT_FOUND')
                        AND NOT EXISTS (
                            SELECT 1 FROM auditcore.evidence ae
                            WHERE ae.tenant_id = f.tenant_id AND ae.journey_id = f.journey_id
                              AND ae.di_document_id = f.di_document_id AND ae.association_status = 'ACTIVE'))
        UNION ALL
        SELECT f.journey_id, j.dealer_id, 'C' AS kind, upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) AS number,

           (SELECT a.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields a
             WHERE a.tenant_id = f.tenant_id AND a.journey_id = f.journey_id
               AND a.di_document_id = f.di_document_id AND a.field_key = 'amount_paid'
               AND a.effective_value IS NOT NULL AND a.effective_value <> 'null'::jsonb
             ORDER BY a.confidence_score DESC NULLS LAST, a.updated_at_utc DESC LIMIT 1) AS amount,
           (SELECT d.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields d
             WHERE d.tenant_id = f.tenant_id AND d.journey_id = f.journey_id
               AND d.di_document_id = f.di_document_id AND d.field_key = 'customer_name'
               AND d.effective_value IS NOT NULL AND d.effective_value <> 'null'::jsonb
             ORDER BY d.confidence_score DESC NULLS LAST, d.updated_at_utc DESC LIMIT 1) AS payer
        FROM auditcore.journey_document_extracted_fields f
        JOIN auditcore.evidence e
          ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id AND e.di_document_id = f.di_document_id
         AND e.association_status = 'ACTIVE'
        JOIN auditcore.journeys j ON j.tenant_id = f.tenant_id AND j.journey_id = f.journey_id
        WHERE f.tenant_id = p_tenant_id AND f.journey_id <> p_journey_id
          AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
          AND f.field_key IN ('chassis_number', 'vin_number') AND right(upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')), 8) = ANY(p_chassis)
          AND e.document_type_key IN ('customer_invoice_dms', 'tax_invoice_tally', 'insurance_cover', 'vehicle_rc', 'rto_challan')
          AND NOT EXISTS (
                      SELECT 1 FROM auditcore.evidence fe
                      WHERE fe.tenant_id = f.tenant_id AND fe.journey_id = f.journey_id
                        AND fe.di_document_id = f.di_document_id AND fe.association_status = 'FOREIGN')
                  AND NOT EXISTS (
                      SELECT 1 FROM auditcore.p2_document_queue fq
                      JOIN auditcore.p2_upload_batches fb
                        ON fb.tenant_id = fq.tenant_id AND fb.batch_id = fq.batch_id
                      WHERE fq.tenant_id = f.tenant_id AND fq.journey_id = f.journey_id
                        AND fq.di_document_id = f.di_document_id AND fb.identity_enforced_at_utc IS NOT NULL)
                  AND NOT EXISTS (
                      SELECT 1 FROM auditcore.evidence ve
                      WHERE ve.tenant_id = f.tenant_id AND ve.journey_id = f.journey_id
                        AND ve.di_document_id = f.di_document_id AND ve.association_status = 'VOIDED'
                        AND ve.void_reason IN ('P2_DOCUMENT_VOIDED', 'DI_DOCUMENT_NOT_FOUND')
                        AND NOT EXISTS (
                            SELECT 1 FROM auditcore.evidence ae
                            WHERE ae.tenant_id = f.tenant_id AND ae.journey_id = f.journey_id
                              AND ae.di_document_id = f.di_document_id AND ae.association_status = 'ACTIVE'))
    ) v
    WHERE v.kind = 'C' OR v.dealer_id IS NOT DISTINCT FROM p_dealer_id;
END
$function$
"""

_SIGNATURES = (
    "auditcore.duplicate_sharing_journeys(text, uuid, text, text, text, text, text, text)",
    "auditcore.duplicate_shared_numbers(text, uuid, uuid, text[], text[], text[])",
)


def upgrade() -> None:
    op.execute(_SHARING)
    op.execute(_NUMBERS)
    for signature in _SIGNATURES:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{_RUNTIME_ROLE}') THEN
                    GRANT EXECUTE ON FUNCTION {signature} TO {_RUNTIME_ROLE};
                END IF;
            END
            $$
        """)
    # The indexes of 0269 hold expressions: the planner has statistics for them only after an
    # ANALYZE of the table that follows their build (0.7 s on the live table).
    op.execute("ANALYZE auditcore.journey_document_extracted_fields")


def downgrade() -> None:
    for signature in _SIGNATURES:
        op.execute(f"DROP FUNCTION IF EXISTS {signature}")
