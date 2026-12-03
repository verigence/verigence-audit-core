"""Read-only: where the duplicate checks' database reads go (3 Dec 2026).

The two lookups a booking's duplicate check makes (uc03_duplicate_booking_detection, copied
from dev) are run with made-up values under EXPLAIN (ANALYZE, BUFFERS) on the main Project:
the plan shows how many rows and pages each part reads. Made-up values match nobody, and the
plan is what any real check pays. Counts only; nothing is written.
"""
from __future__ import annotations

import os
import re

import psycopg
from psycopg.rows import dict_row

SPEC = {'sharing': '\n    SELECT k.journey_id\n    FROM auditcore.journey_document_extracted_fields k\n    WHERE k.tenant_id = :tenant_id AND k.journey_id <> :journey_id\n      AND k.effective_value IS NOT NULL\n      AND k.field_key = \'pan_number\' AND regexp_replace((k.effective_value #>> \'{}\'), \'[^0-9]\', \'\', \'g\') = CAST(:pan_digits AS text)\n    UNION\n\n    SELECT k.journey_id\n    FROM auditcore.journey_document_extracted_fields k\n    WHERE k.tenant_id = :tenant_id AND k.journey_id <> :journey_id\n      AND k.effective_value IS NOT NULL\n      AND k.field_key = \'aadhaar_number\' AND regexp_replace((k.effective_value #>> \'{}\'), \'[^0-9]\', \'\', \'g\') = CAST(:aadhaar AS text)\n    UNION\n\n    SELECT k.journey_id\n    FROM auditcore.journey_document_extracted_fields k\n    WHERE k.tenant_id = :tenant_id AND k.journey_id <> :journey_id\n      AND k.effective_value IS NOT NULL\n      AND k.field_key = \'customer_phone\' AND right(regexp_replace((k.effective_value #>> \'{}\'), \'[^0-9]\', \'\', \'g\'), 10) = CAST(:mobile AS text)\n    UNION\n\n    SELECT k.journey_id\n    FROM auditcore.journey_document_extracted_fields k\n    WHERE k.tenant_id = :tenant_id AND k.journey_id <> :journey_id\n      AND k.effective_value IS NOT NULL\n      AND k.field_key IN (\'aadhaar_relationship_name\', \'pan_relationship_name\', \'pan_father_name\') AND upper((k.effective_value #>> \'{}\') COLLATE "C") LIKE CAST(:surname_like AS text)\n    UNION\n\n    SELECT k.journey_id\n    FROM auditcore.journey_document_extracted_fields k\n    WHERE k.tenant_id = :tenant_id AND k.journey_id <> :journey_id\n      AND k.effective_value IS NOT NULL\n      AND k.field_key IN (\'aadhaar_name\', \'pan_name\', \'customer_name\') AND upper((k.effective_value #>> \'{}\') COLLATE "C") LIKE CAST(:relative_surname_like AS text)\n    UNION\n\n    SELECT k.journey_id\n    FROM auditcore.journey_document_extracted_fields k\n    WHERE k.tenant_id = :tenant_id AND k.journey_id <> :journey_id\n      AND k.effective_value IS NOT NULL\n      AND k.field_key = \'address_pincode\' AND regexp_replace((k.effective_value #>> \'{}\'), \'[^0-9]\', \'\', \'g\') = CAST(:pincode AS text)\n      AND EXISTS (\n          SELECT 1 FROM auditcore.journey_document_extracted_fields n\n          WHERE n.tenant_id = k.tenant_id AND n.journey_id = k.journey_id\n            AND n.field_key IN (\'aadhaar_name\', \'pan_name\', \'customer_name\') AND n.effective_value IS NOT NULL\n            AND upper((n.effective_value #>> \'{}\') COLLATE "C") LIKE CAST(:surname_like AS text))\n    UNION\n\n    SELECT k.journey_id\n    FROM auditcore.journey_document_extracted_fields k\n    WHERE k.tenant_id = :tenant_id AND k.journey_id <> :journey_id\n      AND k.effective_value IS NOT NULL\n      AND k.field_key IN (\'pan_number\', \'aadhaar_number\', \'customer_phone\', \'address_pincode\') AND (jsonb_typeof(k.effective_value) IN (\'object\', \'array\') OR (jsonb_typeof(k.effective_value) = \'number\' AND strpos((k.effective_value #>> \'{}\'), \'.\') > 0) OR octet_length((k.effective_value #>> \'{}\')) <> char_length((k.effective_value #>> \'{}\')))', 'numbers': "SELECT DISTINCT v.journey_id, v.kind, v.number, v.amount, v.payer\n    FROM (\n        SELECT f.journey_id, j.dealer_id, 'B' AS kind, upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) AS number,\n               \n           (SELECT a.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields a\n             WHERE a.tenant_id = f.tenant_id AND a.journey_id = f.journey_id\n               AND a.di_document_id = f.di_document_id AND a.field_key = 'amount_paid'\n               AND a.effective_value IS NOT NULL AND a.effective_value <> 'null'::jsonb\n             ORDER BY a.confidence_score DESC NULLS LAST, a.updated_at_utc DESC LIMIT 1) AS amount,\n           (SELECT d.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields d\n             WHERE d.tenant_id = f.tenant_id AND d.journey_id = f.journey_id\n               AND d.di_document_id = f.di_document_id AND d.field_key = 'customer_name'\n               AND d.effective_value IS NOT NULL AND d.effective_value <> 'null'::jsonb\n             ORDER BY d.confidence_score DESC NULLS LAST, d.updated_at_utc DESC LIMIT 1) AS payer\n        FROM auditcore.journey_document_extracted_fields f\n        JOIN auditcore.evidence e\n          ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id AND e.di_document_id = f.di_document_id\n         AND e.association_status = 'ACTIVE'\n        JOIN auditcore.journeys j ON j.tenant_id = f.tenant_id AND j.journey_id = f.journey_id\n        WHERE f.tenant_id = :tenant_id AND f.journey_id <> :journey_id\n          AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb\n          AND f.field_key IN ('booking_reference_number') AND upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) = ANY(:bookings)\n          AND e.document_type_key IN ('booking_docket', 'booking_form')\n          AND NOT EXISTS (\n                      SELECT 1 FROM auditcore.evidence fe\n                      WHERE fe.tenant_id = f.tenant_id AND fe.journey_id = f.journey_id\n                        AND fe.di_document_id = f.di_document_id AND fe.association_status = 'FOREIGN')\n                  AND NOT EXISTS (\n                      SELECT 1 FROM auditcore.p2_document_queue fq\n                      JOIN auditcore.p2_upload_batches fb\n                        ON fb.tenant_id = fq.tenant_id AND fb.batch_id = fq.batch_id\n                      WHERE fq.tenant_id = f.tenant_id AND fq.journey_id = f.journey_id\n                        AND fq.di_document_id = f.di_document_id AND fb.identity_enforced_at_utc IS NOT NULL)\n                  AND NOT EXISTS (\n                      SELECT 1 FROM auditcore.evidence ve\n                      WHERE ve.tenant_id = f.tenant_id AND ve.journey_id = f.journey_id\n                        AND ve.di_document_id = f.di_document_id AND ve.association_status = 'VOIDED'\n                        AND ve.void_reason IN ('P2_DOCUMENT_VOIDED', 'DI_DOCUMENT_NOT_FOUND')\n                        AND NOT EXISTS (\n                            SELECT 1 FROM auditcore.evidence ae\n                            WHERE ae.tenant_id = f.tenant_id AND ae.journey_id = f.journey_id\n                              AND ae.di_document_id = f.di_document_id AND ae.association_status = 'ACTIVE'))\n        UNION ALL\n        SELECT f.journey_id, j.dealer_id, 'R' AS kind, upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) AS number,\n               \n           (SELECT a.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields a\n             WHERE a.tenant_id = f.tenant_id AND a.journey_id = f.journey_id\n               AND a.di_document_id = f.di_document_id AND a.field_key = 'amount_paid'\n               AND a.effective_value IS NOT NULL AND a.effective_value <> 'null'::jsonb\n             ORDER BY a.confidence_score DESC NULLS LAST, a.updated_at_utc DESC LIMIT 1) AS amount,\n           (SELECT d.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields d\n             WHERE d.tenant_id = f.tenant_id AND d.journey_id = f.journey_id\n               AND d.di_document_id = f.di_document_id AND d.field_key = 'customer_name'\n               AND d.effective_value IS NOT NULL AND d.effective_value <> 'null'::jsonb\n             ORDER BY d.confidence_score DESC NULLS LAST, d.updated_at_utc DESC LIMIT 1) AS payer\n        FROM auditcore.journey_document_extracted_fields f\n        JOIN auditcore.evidence e\n          ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id AND e.di_document_id = f.di_document_id\n         AND e.association_status = 'ACTIVE'\n        JOIN auditcore.journeys j ON j.tenant_id = f.tenant_id AND j.journey_id = f.journey_id\n        WHERE f.tenant_id = :tenant_id AND f.journey_id <> :journey_id\n          AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb\n          AND f.field_key IN ('receipt_number') AND upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) = ANY(:receipts)\n          AND e.document_type_key IN ('dealer_receipt', 'payment_receipt')\n          AND NOT EXISTS (\n                      SELECT 1 FROM auditcore.evidence fe\n                      WHERE fe.tenant_id = f.tenant_id AND fe.journey_id = f.journey_id\n                        AND fe.di_document_id = f.di_document_id AND fe.association_status = 'FOREIGN')\n                  AND NOT EXISTS (\n                      SELECT 1 FROM auditcore.p2_document_queue fq\n                      JOIN auditcore.p2_upload_batches fb\n                        ON fb.tenant_id = fq.tenant_id AND fb.batch_id = fq.batch_id\n                      WHERE fq.tenant_id = f.tenant_id AND fq.journey_id = f.journey_id\n                        AND fq.di_document_id = f.di_document_id AND fb.identity_enforced_at_utc IS NOT NULL)\n                  AND NOT EXISTS (\n                      SELECT 1 FROM auditcore.evidence ve\n                      WHERE ve.tenant_id = f.tenant_id AND ve.journey_id = f.journey_id\n                        AND ve.di_document_id = f.di_document_id AND ve.association_status = 'VOIDED'\n                        AND ve.void_reason IN ('P2_DOCUMENT_VOIDED', 'DI_DOCUMENT_NOT_FOUND')\n                        AND NOT EXISTS (\n                            SELECT 1 FROM auditcore.evidence ae\n                            WHERE ae.tenant_id = f.tenant_id AND ae.journey_id = f.journey_id\n                              AND ae.di_document_id = f.di_document_id AND ae.association_status = 'ACTIVE'))\n        UNION ALL\n        SELECT f.journey_id, j.dealer_id, 'C' AS kind, upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) AS number,\n               \n           (SELECT a.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields a\n             WHERE a.tenant_id = f.tenant_id AND a.journey_id = f.journey_id\n               AND a.di_document_id = f.di_document_id AND a.field_key = 'amount_paid'\n               AND a.effective_value IS NOT NULL AND a.effective_value <> 'null'::jsonb\n             ORDER BY a.confidence_score DESC NULLS LAST, a.updated_at_utc DESC LIMIT 1) AS amount,\n           (SELECT d.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields d\n             WHERE d.tenant_id = f.tenant_id AND d.journey_id = f.journey_id\n               AND d.di_document_id = f.di_document_id AND d.field_key = 'customer_name'\n               AND d.effective_value IS NOT NULL AND d.effective_value <> 'null'::jsonb\n             ORDER BY d.confidence_score DESC NULLS LAST, d.updated_at_utc DESC LIMIT 1) AS payer\n        FROM auditcore.journey_document_extracted_fields f\n        JOIN auditcore.evidence e\n          ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id AND e.di_document_id = f.di_document_id\n         AND e.association_status = 'ACTIVE'\n        JOIN auditcore.journeys j ON j.tenant_id = f.tenant_id AND j.journey_id = f.journey_id\n        WHERE f.tenant_id = :tenant_id AND f.journey_id <> :journey_id\n          AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb\n          AND f.field_key IN ('chassis_number', 'vin_number') AND right(upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')), 8) = ANY(:chassis)\n          AND e.document_type_key IN ('customer_invoice_dms', 'tax_invoice_tally', 'insurance_cover', 'vehicle_rc', 'rto_challan')\n          AND NOT EXISTS (\n                      SELECT 1 FROM auditcore.evidence fe\n                      WHERE fe.tenant_id = f.tenant_id AND fe.journey_id = f.journey_id\n                        AND fe.di_document_id = f.di_document_id AND fe.association_status = 'FOREIGN')\n                  AND NOT EXISTS (\n                      SELECT 1 FROM auditcore.p2_document_queue fq\n                      JOIN auditcore.p2_upload_batches fb\n                        ON fb.tenant_id = fq.tenant_id AND fb.batch_id = fq.batch_id\n                      WHERE fq.tenant_id = f.tenant_id AND fq.journey_id = f.journey_id\n                        AND fq.di_document_id = f.di_document_id AND fb.identity_enforced_at_utc IS NOT NULL)\n                  AND NOT EXISTS (\n                      SELECT 1 FROM auditcore.evidence ve\n                      WHERE ve.tenant_id = f.tenant_id AND ve.journey_id = f.journey_id\n                        AND ve.di_document_id = f.di_document_id AND ve.association_status = 'VOIDED'\n                        AND ve.void_reason IN ('P2_DOCUMENT_VOIDED', 'DI_DOCUMENT_NOT_FOUND')\n                        AND NOT EXISTS (\n                            SELECT 1 FROM auditcore.evidence ae\n                            WHERE ae.tenant_id = f.tenant_id AND ae.journey_id = f.journey_id\n                              AND ae.di_document_id = f.di_document_id AND ae.association_status = 'ACTIVE'))\n    ) v\n    WHERE v.kind = 'C' OR v.dealer_id IS NOT DISTINCT FROM :dealer_id\n"}
PARAM = re.compile(r"(?<![:\w]):([a-z_]+)\b")
MASK = re.compile(r"'[^']*'")


def explain(conn, tenant: str, title: str, sql: str, params: dict) -> None:
    print(f"\n===== {title}")
    try:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant,))
            cur = psycopg.ClientCursor(conn)
            cur.execute("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) " + PARAM.sub(r"%(\1)s", sql), params)
            for row in cur.fetchall():
                line = next(iter(row.values())) if isinstance(row, dict) else row[0]
                if re.search(r"Scan |Execution Time|^  Buffers", line) and "never executed" not in line:
                    line = re.sub(r"\(cost=[^)]*\) ", "", line)
                    print(MASK.sub("<v>", line)[:170])
    except Exception as exc:  # noqa: BLE001
        print(f"not available: {type(exc).__name__}: {str(exc)[:300]}")


def main() -> None:
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        with conn.transaction():
            conn.execute("SELECT set_config('app.platform_super_admin', 'true', true)")
            tenants = [r["tenant_id"] for r in conn.execute(
                "SELECT DISTINCT tenant_id FROM auditcore.projects WHERE project_status='ACTIVE'").fetchall()]
        best, pick = 0, None
        for t in tenants:
            with conn.transaction():
                conn.execute("SELECT set_config('app.tenant_id', %s, true)", (t,))
                row = conn.execute("SELECT count(*) AS n, (array_agg(journey_id ORDER BY created_at_utc DESC))[1] AS j, "
                                   "(array_agg(dealer_id ORDER BY created_at_utc DESC))[1] AS d "
                                   "FROM auditcore.journeys WHERE tenant_id=%s", (t,)).fetchone()
            if row["n"] > best:
                best, pick = row["n"], (t, row["j"], row["d"])
        tenant, journey, dealer = pick
        print(f"Project with {best} bookings")
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant,))
            pass
        # Real bookings' own values as the check would pass them (read here, never printed).
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant,))
            samples = conn.execute("""
                WITH recent AS (
                    SELECT j.journey_id, j.dealer_id FROM auditcore.journeys j
                    WHERE j.tenant_id = %(t)s AND EXISTS (
                        SELECT 1 FROM auditcore.journey_document_extracted_fields f
                        WHERE f.tenant_id = j.tenant_id AND f.journey_id = j.journey_id AND f.field_key = 'pan_number')
                    ORDER BY j.created_at_utc DESC LIMIT 6)
                SELECT r.journey_id, r.dealer_id,
                       (SELECT regexp_replace(f.effective_value #>> '{}', '[^0-9]', '', 'g') FROM auditcore.journey_document_extracted_fields f
                         WHERE f.tenant_id = %(t)s AND f.journey_id = r.journey_id AND f.field_key = 'pan_number' LIMIT 1) AS pan_digits,
                       (SELECT regexp_replace(f.effective_value #>> '{}', '[^0-9]', '', 'g') FROM auditcore.journey_document_extracted_fields f
                         WHERE f.tenant_id = %(t)s AND f.journey_id = r.journey_id AND f.field_key = 'aadhaar_number' LIMIT 1) AS aadhaar,
                       (SELECT right(regexp_replace(f.effective_value #>> '{}', '[^0-9]', '', 'g'), 10) FROM auditcore.journey_document_extracted_fields f
                         WHERE f.tenant_id = %(t)s AND f.journey_id = r.journey_id AND f.field_key = 'customer_phone' LIMIT 1) AS mobile,
                       (SELECT regexp_replace(f.effective_value #>> '{}', '[^0-9]', '', 'g') FROM auditcore.journey_document_extracted_fields f
                         WHERE f.tenant_id = %(t)s AND f.journey_id = r.journey_id AND f.field_key = 'address_pincode' LIMIT 1) AS pincode,
                       (SELECT upper((regexp_match(f.effective_value #>> '{}', '([A-Za-z]+)[^A-Za-z]*$'))[1]) FROM auditcore.journey_document_extracted_fields f
                         WHERE f.tenant_id = %(t)s AND f.journey_id = r.journey_id AND f.field_key IN ('pan_name', 'aadhaar_name', 'customer_name') LIMIT 1) AS surname,
                       (SELECT upper((regexp_match(f.effective_value #>> '{}', '([A-Za-z]+)[^A-Za-z]*$'))[1]) FROM auditcore.journey_document_extracted_fields f
                         WHERE f.tenant_id = %(t)s AND f.journey_id = r.journey_id AND f.field_key IN ('pan_father_name', 'aadhaar_relationship_name') LIMIT 1) AS relative,
                       ARRAY(SELECT DISTINCT upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) FROM auditcore.journey_document_extracted_fields f
                         WHERE f.tenant_id = %(t)s AND f.journey_id = r.journey_id AND f.field_key = 'booking_reference_number' AND f.effective_value IS NOT NULL) AS bookings,
                       ARRAY(SELECT DISTINCT upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) FROM auditcore.journey_document_extracted_fields f
                         WHERE f.tenant_id = %(t)s AND f.journey_id = r.journey_id AND f.field_key = 'receipt_number' AND f.effective_value IS NOT NULL) AS receipts,
                       ARRAY(SELECT DISTINCT right(upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')), 8) FROM auditcore.journey_document_extracted_fields f
                         WHERE f.tenant_id = %(t)s AND f.journey_id = r.journey_id AND f.field_key IN ('chassis_number', 'vin_number') AND f.effective_value IS NOT NULL) AS chassis
                FROM recent r""", {"t": tenant}).fetchall()
        for n, sample in enumerate(samples, start=1):
            shape = (f"surname of {len(sample['surname'] or '')} letters, relative's of {len(sample['relative'] or '')}, "
                     f"{len(sample['bookings'])} booking numbers, {len(sample['receipts'])} receipts, {len(sample['chassis'])} chassis")
            explain(conn, tenant, f"real booking {n}: same customer lookup ({shape})", SPEC["sharing"], {
                "tenant_id": tenant, "journey_id": sample["journey_id"], "pan_digits": sample["pan_digits"] or None,
                "aadhaar": sample["aadhaar"] or None, "mobile": sample["mobile"] or None, "pincode": sample["pincode"] or None,
                "surname_like": f"%{sample['surname']}%" if sample["surname"] else None,
                "relative_surname_like": f"%{sample['relative']}%" if sample["relative"] else None})
            explain(conn, tenant, f"real booking {n}: same number lookup", SPEC["numbers"], {
                "tenant_id": tenant, "journey_id": sample["journey_id"], "dealer_id": sample["dealer_id"],
                "chassis": sample["chassis"], "bookings": sample["bookings"], "receipts": sample["receipts"]})
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            print("\n===== the six indexes of migration 0269")
            for r in conn.execute("""
                    SELECT c.relname AS index, i.indisvalid AS valid, i.indisready AS ready,
                           pg_size_pretty(pg_relation_size(c.oid)) AS size, s.idx_scan AS scans
                    FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    LEFT JOIN pg_stat_user_indexes s ON s.indexrelid = c.oid
                    WHERE n.nspname = 'auditcore' AND c.relname LIKE 'ix_jdef_%%' ORDER BY 1""").fetchall():
                print(" | ".join(f"{k}={v}" for k, v in r.items()))
        explain(conn, tenant, "same customer lookup (PAN, Aadhaar, mobile, surname, pincode) -- NEW statement", SPEC["sharing"], {
            "tenant_id": tenant, "journey_id": journey, "pan_digits": "0000", "aadhaar": "000000000000",
            "mobile": "0000000000", "pincode": "000000", "surname_like": "%ZZQXZZ%", "relative_surname_like": "%ZZQXZZ%"})
        explain(conn, tenant, "same customer lookup -- NEW statement, a common surname", SPEC["sharing"], {
            "tenant_id": tenant, "journey_id": journey, "pan_digits": "0000", "aadhaar": "000000000000",
            "mobile": "0000000000", "pincode": "751001", "surname_like": "%SAHOO%", "relative_surname_like": "%SAHOO%"})
        explain(conn, tenant, "same number lookup (booking number, receipt, chassis) -- NEW statement", SPEC["numbers"], {
            "tenant_id": tenant, "journey_id": journey, "dealer_id": dealer,
            "chassis": ["ZZQXZZ00"], "bookings": ["ZZQXZZ000"], "receipts": ["ZZQXZZ000"]})


if __name__ == "__main__":
    main()
