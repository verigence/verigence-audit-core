"""One-shot, READ ONLY (30 Nov 2026): on one booking's NDC copies, what Document Intelligence
read and what a person then changed, for the totals and the discount fields. No names."""
from __future__ import annotations

import json
import os

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context

T = os.environ["TENANT_ID"]
J = "f08ec616-ef8a-4312-940c-ac732d8a4bd2"
KEYS = ("discount_details", "discount_details_total", "discount_value", "total_cost", "gross_value", "net_value",
        "total_receipts", "balance_amount", "total_debited", "total_credited", "closing_balance")


def j(v):
    s = json.dumps(v, default=str, ensure_ascii=False)
    return s[:500]


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        for doc_type in ("customer_ledger", "tax_invoice_tally"):
            rows = c.execute(text("""
                SELECT di_document_id, field_key, extracted_value, modified_value, effective_value, is_modified, updated_at_utc
                FROM auditcore.journey_document_extracted_fields
                WHERE tenant_id=:t AND journey_id=:j AND source_document_type_key=:d
                  AND (field_key = ANY(:keys) OR field_key ILIKE '%discount%' OR is_modified OR modified_value IS NOT NULL)
                ORDER BY di_document_id, field_key"""), {"t": T, "j": J, "d": doc_type, "keys": list(KEYS)}).all()
            for doc, key, extracted, modified, effective, is_modified, at in rows:
                if any(p in key.lower() for p in ("name", "mobile", "phone", "pan", "address", "email", "gstin")):
                    continue
                print(doc_type, str(doc)[:8], key, "| DI read:", j(extracted), "| person:", j(modified), "| used:", j(effective),
                      "| modified" if is_modified else "", str(at)[:16])
        print("TASKS", [tuple(r) for r in c.execute(text("""
            SELECT source_code, task_status, assigned_role_code, left(title, 80), created_at_utc::date, updated_at_utc::date
            FROM auditcore.p2_tasks WHERE tenant_id=:t AND journey_id=:j ORDER BY created_at_utc"""), {"t": T, "j": J})])
        print("PROJECT: NDC copies with a field a person changed:", c.execute(text("""
            SELECT count(DISTINCT di_document_id) FROM auditcore.journey_document_extracted_fields
            WHERE tenant_id=:t AND source_document_type_key='customer_ledger' AND (is_modified OR modified_value IS NOT NULL)"""),
            {"t": T}).scalar_one(), "| by field", [tuple(r) for r in c.execute(text("""
            SELECT field_key, count(*) FROM auditcore.journey_document_extracted_fields
            WHERE tenant_id=:t AND source_document_type_key='customer_ledger' AND (is_modified OR modified_value IS NOT NULL)
            GROUP BY 1 ORDER BY 2 DESC LIMIT 12"""), {"t": T})])


if __name__ == "__main__":
    main()
