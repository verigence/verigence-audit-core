"""Live data checks after every DEV deploy (product owner 2026-11-20, after Utkal's delivery
sheets of 19-20 Nov lost every booking date on upload and August bookings showed Inscope: "how
come we are introducing so many bugs").

Each check is a rule the stored data must keep, read only, on the live database. A broken rule
fails the job with what broke and a few examples; nothing is changed. Tests prove the code on the
rows they are given; these prove it on the files the dealerships actually upload.

    python tools/live_data_checks.py            # DATABASE_URL or LIVE_CHECKS_DATABASE_URL
"""
from __future__ import annotations

import os
import sys

import psycopg

# Rows of dumps still in use: a superseded upload is history, not what the screens show.
_ACTIVE = """
    FROM auditcore.p2_dms_dump_rows r
    JOIN auditcore.p2_dms_dumps u ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id
    WHERE u.status = 'ACTIVE'
"""

# A name as compared: trimmed, single-spaced, any case.
def _norm(column: str) -> str:
    return f"lower(regexp_replace(btrim({column}), '\\s+', ' ', 'g'))"


# The relatives the booking's KYC prints (S/O, D/O, W/O, a PAN's father's name), any copy.
_RELATIVES = """
    SELECT 1 FROM auditcore.journey_document_extracted_fields f
    WHERE f.tenant_id = j.tenant_id AND f.journey_id = j.journey_id
      AND f.field_key IN ('aadhaar_relationship_name', 'pan_father_name', 'pan_relationship_name')
"""
_CUSTOMER = """
    FROM auditcore.journeys j
    JOIN auditcore.customers c ON c.tenant_id = j.tenant_id AND c.customer_id = j.customer_id
"""

# (name, what must hold, SQL selecting the rows that break it: file, row, detail). The name
# checks show the booking and the field, never the customer's name: the logs are public.
CHECKS: list[tuple[str, str, str]] = [
    (
        "kyc-name-not-its-own-relative",
        ("A booking's KYC name is never the relative printed on the same KYC page (product owner 2026-12-04, "
         "UTK-SB-261204-006: the father's name read as the Aadhaar holder)."),
        f"""SELECT j.journey_reference, 'KYC name', 'a relative on the same page' {_CUSTOMER}
            WHERE c.legal_name_status = 'VERIFIED' AND EXISTS (
                SELECT 1 FROM auditcore.evidence e
                JOIN auditcore.journey_document_extracted_fields f
                  ON f.tenant_id = e.tenant_id AND f.journey_id = e.journey_id AND f.di_document_id = e.di_document_id
                WHERE e.tenant_id = c.tenant_id AND e.evidence_id = c.legal_name_source_evidence_id
                  AND f.field_key IN ('aadhaar_relationship_name', 'pan_father_name', 'pan_relationship_name')
                  AND {_norm("f.effective_value #>> '{}'")} = {_norm("c.legal_name")})
              -- unless the booking's own papers name that person (the relative was misread)
              AND NOT EXISTS (
                SELECT 1 FROM auditcore.evidence e
                JOIN auditcore.journey_document_extracted_fields f
                  ON f.tenant_id = e.tenant_id AND f.journey_id = e.journey_id AND f.di_document_id = e.di_document_id
                WHERE e.tenant_id = j.tenant_id AND e.journey_id = j.journey_id AND e.association_status = 'ACTIVE'
                  AND f.field_key IN ('customer_name', 'buyer_name', 'insured_name')
                  AND replace({_norm("f.effective_value #>> '{}'")}, ' ', '')
                      LIKE '%' || replace({_norm("c.legal_name")}, ' ', '') || '%')""",
    ),
    (
        "entered-name-not-a-relative",
        ("A booking's entered name is not a relative printed on its KYC while the KYC names the customer "
         "otherwise (product owner 2026-12-04, UTK-SB-261204-006: the father's name kept as the entered name)."),
        f"""SELECT j.journey_reference, 'entered name', 'a relative on the KYC' {_CUSTOMER}
            WHERE c.legal_name_status = 'VERIFIED' AND position('XX' in upper(c.legal_name)) = 0
              AND {_norm("c.display_name")} <> {_norm("c.legal_name")}
              AND EXISTS ({_RELATIVES} AND {_norm("f.effective_value #>> '{}'")} = {_norm("c.display_name")})""",
    ),
    (
        "file-identity-customer-not-a-relative",
        ("File identity does not name a booking's customer by a relative printed on its KYC while the KYC "
         "names the customer otherwise (product owner 2026-12-04, UTK-SB-261204-006)."),
        f"""SELECT j.journey_reference, 'file identity', 'a relative on the KYC' {_CUSTOMER}
            JOIN auditcore.p2_journey_file_identity fi ON fi.tenant_id = j.tenant_id AND fi.journey_id = j.journey_id
            WHERE c.legal_name_status = 'VERIFIED' AND position('XX' in upper(c.legal_name)) = 0
              AND {_norm("fi.customer_name")} <> {_norm("c.legal_name")}
              AND EXISTS ({_RELATIVES} AND {_norm("f.effective_value #>> '{}'")} = {_norm("fi.customer_name")})
              -- A relative the booking's own papers name (the docket, a receipt in the husband's
              -- or father's name, a proprietor's GST certificate) is a party of the sale, not a
              -- misread: who buys, and whether the trade name or the owner, are other rules.
              AND NOT EXISTS (
                SELECT 1 FROM auditcore.evidence e
                JOIN auditcore.journey_document_extracted_fields f
                  ON f.tenant_id = e.tenant_id AND f.journey_id = e.journey_id AND f.di_document_id = e.di_document_id
                WHERE e.tenant_id = j.tenant_id AND e.journey_id = j.journey_id AND e.association_status = 'ACTIVE'
                  AND f.field_key IN ('customer_name', 'buyer_name', 'insured_name',
                                      'organisation_legal_name', 'legal_name')
                  AND replace({_norm("f.effective_value #>> '{}'")}, ' ', '')
                      LIKE '%' || replace({_norm("fi.customer_name")}, ' ', '') || '%')""",
    ),
    (
        "delivery-booking-date-read",
        "A delivery row whose sheet prints a BOOKING DATE has it stored (it decides Inscope / Outscope).",
        f"""SELECT u.file_name, r.row_no, r.raw->>'BOOKING DATE' {_ACTIVE}
            AND r.dump_kind = 'DELIVERY' AND r.booking_date IS NULL
            AND coalesce(r.raw->>'BOOKING DATE', '') ~ '^\\d{{4}}-\\d{{2}}-\\d{{2}}'""",
    ),
    (
        "delivery-booked-before-sep-not-inscope",
        "A delivery booked before 1 Sep 2026 is not Inscope (product owner 2026-11-11 / 2026-11-19).",
        f"""SELECT u.file_name, r.row_no, r.booking_date::text {_ACTIVE}
            AND r.dump_kind = 'DELIVERY' AND r.deal_type = 'INSCOPE' AND r.booking_date < DATE '2026-09-01'""",
    ),
    (
        "delivery-chassis-read",
        "A delivery row whose sheet prints a chassis number has it stored (deliveries match on it).",
        f"""SELECT u.file_name, r.row_no, coalesce(r.raw->>'CHASSIS NO', r.raw->>'CHASSIS NUMBER', r.raw->>'VIN') {_ACTIVE}
            AND r.dump_kind = 'DELIVERY' AND coalesce(r.chassis, '') = ''
            AND coalesce(r.raw->>'CHASSIS NO', r.raw->>'CHASSIS NUMBER', r.raw->>'VIN', '') <> ''""",
    ),
    (
        "dump-row-date-read",
        "Every dump row has its booking / delivery date (the DMS date decides the report's day).",
        f"""SELECT u.file_name, r.row_no, r.dump_kind {_ACTIVE} AND r.event_date IS NULL""",
    ),
    (
        "dump-row-customer-read",
        "Every dump row has its customer name (PCs search and claim intimations by it).",
        f"""SELECT u.file_name, r.row_no, r.dump_kind {_ACTIVE} AND coalesce(r.customer_name, '') = ''
            AND coalesce(r.raw->>'CUSTOMER NAME', '') <> ''""",
    ),
]


def run(url: str) -> int:
    broken = 0
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute("SET default_transaction_read_only = on")
        for name, rule, sql in CHECKS:
            count = connection.execute(f"SELECT count(*) FROM ({sql}) x").fetchone()[0]
            if not count:
                print(f"PASS {name}")
                continue
            broken += 1
            examples = connection.execute(f"{sql} LIMIT 5").fetchall()
            shown = "; ".join(f"{f} row {n}: {d}" for f, n, d in examples)
            print(f"::error title=Live data check {name}::{count} row(s) break it. {rule} e.g. {shown}")
    return 1 if broken else 0


if __name__ == "__main__":
    target = os.environ.get("LIVE_CHECKS_DATABASE_URL") or os.environ.get("DATABASE_URL", "")
    if not target:
        sys.exit("LIVE_CHECKS_DATABASE_URL or DATABASE_URL is required")
    sys.exit(run(target.replace("postgresql+psycopg://", "postgresql://", 1)))
