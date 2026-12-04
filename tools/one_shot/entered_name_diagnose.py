"""Read only: how many journeys carry a relative's name (S/O, D/O, W/O or a PAN's father's name)
as the entered name, the file identity's customer, or an Aadhaar holder name. Counts plus
journey references and names only. Never writes."""
import os
import sys

import psycopg

TENANT = "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572"  # Mahindra Orissa, the live Project
RELATIVES = """
  SELECT f.journey_id, lower(btrim(f.effective_value #>> '{}')) AS rel
  FROM auditcore.journey_document_extracted_fields f
  WHERE f.tenant_id=%(t)s AND f.field_key IN ('aadhaar_relationship_name','pan_father_name','pan_relationship_name')
    AND btrim(coalesce(f.effective_value #>> '{}','')) <> ''
"""
QUERIES = {
    "Aadhaar reads whose holder name = its own S/O-D/O-W/O name": """
      SELECT j.journey_reference, n.effective_value #>> '{}', e.association_status
      FROM auditcore.journey_document_extracted_fields n
      JOIN auditcore.journey_document_extracted_fields r ON r.tenant_id=n.tenant_id AND r.journey_id=n.journey_id
       AND r.di_document_id=n.di_document_id AND r.field_key='aadhaar_relationship_name'
      JOIN auditcore.evidence e ON e.tenant_id=n.tenant_id AND e.journey_id=n.journey_id AND e.di_document_id=n.di_document_id
      JOIN auditcore.journeys j ON j.tenant_id=n.tenant_id AND j.journey_id=n.journey_id
      WHERE n.tenant_id=%(t)s AND n.field_key='aadhaar_name'
        AND lower(btrim(n.effective_value #>> '{}')) = lower(btrim(r.effective_value #>> '{}'))
        AND btrim(coalesce(n.effective_value #>> '{}','')) <> ''""",
    "Entered name is a relative's name and differs from the verified KYC name": f"""
      SELECT DISTINCT j.journey_reference, c.display_name, c.legal_name
      FROM auditcore.journeys j JOIN auditcore.customers c ON c.tenant_id=j.tenant_id AND c.customer_id=j.customer_id
      JOIN ({RELATIVES}) r ON r.journey_id=j.journey_id AND r.rel = lower(btrim(c.display_name))
      WHERE j.tenant_id=%(t)s AND c.legal_name_status='VERIFIED'
        AND lower(btrim(c.display_name)) <> lower(btrim(c.legal_name))""",
    "File identity's customer is a relative's name and differs from the verified KYC name": f"""
      SELECT DISTINCT j.journey_reference, fi.customer_name, c.legal_name
      FROM auditcore.journeys j JOIN auditcore.customers c ON c.tenant_id=j.tenant_id AND c.customer_id=j.customer_id
      JOIN auditcore.p2_journey_file_identity fi ON fi.tenant_id=j.tenant_id AND fi.journey_id=j.journey_id
      JOIN ({RELATIVES}) r ON r.journey_id=j.journey_id AND r.rel = lower(btrim(fi.customer_name))
      WHERE j.tenant_id=%(t)s AND c.legal_name_status='VERIFIED'
        AND lower(btrim(fi.customer_name)) <> lower(btrim(c.legal_name))""",
    "Entered name differs from the verified KYC name (any cause, not masked)": """
      SELECT j.journey_reference, c.display_name, c.legal_name
      FROM auditcore.journeys j JOIN auditcore.customers c ON c.tenant_id=j.tenant_id AND c.customer_id=j.customer_id
      WHERE j.tenant_id=%(t)s AND c.legal_name_status='VERIFIED' AND c.display_name <> j.journey_id::text
        AND position('X' in upper(c.legal_name))=0
        AND lower(regexp_replace(c.display_name,'\\s+',' ','g')) <> lower(regexp_replace(c.legal_name,'\\s+',' ','g'))""",
}


def main(url):
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("SET default_transaction_read_only = on")
        for title, sql in QUERIES.items():
            rows = c.execute(sql, {"t": TENANT}).fetchall()
            print(f"\n===== {title}: {len(rows)}")
            for r in rows[:40]:
                print(" | ".join(str(x) for x in r))
    return 0


if __name__ == "__main__":
    target = os.environ.get("DATABASE_URL", "")
    for p in ("postgresql+psycopg://", "postgresql+asyncpg://"):
        target = target.replace(p, "postgresql://", 1)
    sys.exit(main(target) if target else "DATABASE_URL is required")
