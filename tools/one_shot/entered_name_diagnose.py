"""Read only: where one journey's entered name and KYC name came from.

Prints the customer row, the journey's documents, the name fields read from each, and the
name events. Identity numbers, mobiles and addresses are masked. Never writes."""
import json
import os
import re
import sys

import psycopg
from psycopg.rows import dict_row

REF = os.environ.get("JOURNEY_REF", "UTK-SB-261204-006")
NAMEISH = re.compile(r"name|relation|father|guardian|s_o|care_of|insured|buyer|applicant", re.I)
SECRET = re.compile(r"aadhaar_number|pan_number|mobile|phone|address|email|dob|birth|vid", re.I)


def show(value):
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text[:160]


def mask(key, value):
    text = show(value)
    if SECRET.search(key):
        return re.sub(r"[A-Za-z0-9]", "x", text[:-4]) + text[-4:] if len(text) > 4 else "xxxx"
    return text


def main(url):
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as c:
        c.execute("SET default_transaction_read_only = on")
        j = c.execute("SELECT j.tenant_id, j.journey_id, j.customer_id, j.created_at_utc FROM auditcore.journeys j "
                      "WHERE j.journey_reference=%s", (REF,)).fetchall()
        print("===== journey", [{k: str(v) for k, v in r.items()} for r in j])
        if not j:
            return 1
        t, jid, cid = j[0]["tenant_id"], j[0]["journey_id"], j[0]["customer_id"]
        cust = c.execute("SELECT display_name, legal_name, legal_name_status, legal_name_source_evidence_id, "
                         "legal_name_verified_by_actor_id, legal_name_verified_at_utc, created_at_utc, updated_at_utc "
                         "FROM auditcore.customers WHERE tenant_id=%s AND customer_id=%s", (t, cid)).fetchone()
        print("===== customer", {k: str(v) for k, v in cust.items()})
        fi = c.execute("SELECT to_jsonb(fi) AS r FROM auditcore.p2_journey_file_identity fi "
                       "WHERE tenant_id=%s AND journey_id=%s", (t, jid)).fetchone()
        print("===== file identity", fi and {k: v for k, v in fi["r"].items() if "name" in k or "status" in k})
        ev = c.execute("SELECT to_jsonb(e) AS r FROM auditcore.evidence e WHERE tenant_id=%s AND journey_id=%s "
                       "ORDER BY linked_at_utc", (t, jid)).fetchall()
        print("===== evidence")
        keep = ("evidence_id", "di_document_id", "document_type_key", "association_status", "identity_check_status",
                "void_reason", "linked_at_utc", "page_number", "page_numbers", "source_page", "process_area",
                "supersedes_evidence_id", "original_file_name", "file_name")
        for r in ev:
            print({k: r["r"].get(k) for k in keep if k in r["r"]})
        print("===== extracted fields (name-like; identity numbers masked)")
        rows = c.execute(
            "SELECT e.document_type_key, e.association_status, e.evidence_id, f.di_document_id, f.field_key, "
            "f.extracted_value, f.modified_value, f.confidence_score, f.source_fact_version, f.created_at_utc "
            "FROM auditcore.journey_document_extracted_fields f JOIN auditcore.evidence e "
            "ON e.tenant_id=f.tenant_id AND e.journey_id=f.journey_id AND e.di_document_id=f.di_document_id "
            "WHERE f.tenant_id=%s AND f.journey_id=%s ORDER BY e.linked_at_utc, f.di_document_id, f.field_key, "
            "f.source_fact_version", (t, jid)).fetchall()
        for r in rows:
            kyc = r["document_type_key"] in ("pan_card", "aadhaar", "customer_kyc", "gst_certificate")
            if kyc or NAMEISH.search(r["field_key"]):
                print(f"{r['document_type_key']}|{r['association_status']}|ev={str(r['evidence_id'])[:8]}|"
                      f"{r['field_key']}|v{r['source_fact_version']}|{r['created_at_utc']}|"
                      f"read={mask(r['field_key'], r['extracted_value'])}|"
                      f"modified={mask(r['field_key'], r['modified_value'])}|conf={r['confidence_score']}")
        print("===== name events")
        for r in c.execute("SELECT event_type, details, created_at_utc FROM auditcore.p2_activity_events "
                           "WHERE tenant_id=%s AND journey_id=%s AND (event_type ILIKE '%%NAME%%' OR "
                           "event_type ILIKE '%%IDENTITY%%' OR event_type ILIKE '%%KYC%%') ORDER BY event_id",
                           (t, jid)).fetchall():
            print(r["created_at_utc"], r["event_type"], show(r["details"]))
        print("===== upload batches")
        for r in c.execute("SELECT to_jsonb(b) AS r FROM auditcore.p2_upload_batches b WHERE tenant_id=%s "
                           "AND journey_id=%s", (t, jid)).fetchall():
            print({k: v for k, v in r["r"].items() if "identity" in k or k in ("created_at_utc", "batch_id")})
    return 0


if __name__ == "__main__":
    target = os.environ.get("DATABASE_URL", "")
    if not target:
        sys.exit("DATABASE_URL is required")
    for p in ("postgresql+psycopg://", "postgresql+asyncpg://"):
        target = target.replace(p, "postgresql://", 1)
    sys.exit(main(target))
