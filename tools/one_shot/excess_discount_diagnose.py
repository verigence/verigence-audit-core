"""One-shot, READ ONLY (30 Nov 2026): the NDC copies a person corrected -- did the reading add
up to the form's printed totals before the correction, and does it after? No names."""
from __future__ import annotations

import os
from collections import Counter, defaultdict
from decimal import Decimal

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import line_rows
from audit_core.uc03_statement_totals import reading_error

T = os.environ["TENANT_ID"]
MONEY = ("line_items", "discount_details", "discount_details_total", "discount_value", "total_cost", "gross_value",
         "net_value", "total_receipts", "balance_amount")


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=180000"})
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        rows = c.execute(text("""
            SELECT f.di_document_id, j.journey_reference, f.field_key, f.extracted_value, f.effective_value,
                   (f.is_modified OR f.modified_value IS NOT NULL) AS changed
            FROM auditcore.journey_document_extracted_fields f
            JOIN auditcore.journeys j ON j.tenant_id=f.tenant_id AND j.journey_id=f.journey_id
            JOIN auditcore.evidence e ON e.tenant_id=f.tenant_id AND e.journey_id=f.journey_id
                 AND e.di_document_id=f.di_document_id AND e.association_status='ACTIVE'
            WHERE f.tenant_id=:t AND f.source_document_type_key='customer_ledger'"""), {"t": T}).all()
        docs: dict[str, dict] = defaultdict(lambda: {"ref": None, "di": {}, "used": {}, "changed": []})
        for doc, ref, key, extracted, effective, changed in rows:
            d = docs[str(doc)]
            d["ref"] = ref
            d["di"][key] = extracted
            d["used"][key] = effective
            if changed and key in MONEY:
                d["changed"].append(key)
        counts: Counter = Counter()
        fields_changed: dict[str, Counter] = defaultdict(Counter)
        examples: dict[str, list] = defaultdict(list)
        scalar_rows = Counter()
        for d in docs.values():
            if not d["changed"]:
                continue
            for key in ("line_items", "discount_details"):
                if key in d["changed"] and line_rows(d["di"].get(key)) and not line_rows(d["used"].get(key)):
                    scalar_rows[key] += 1
                    if len(examples["rows replaced by a single value: " + key]) < 8:
                        examples["rows replaced by a single value: " + key].append(str(d["ref"]))
            before, after = reading_error(d["di"]), reading_error(d["used"])
            if before is None and after is None:
                kind = "not judged before or after"
            elif before is None:
                kind = "not judged before; " + ("adds up after" if after == 0 else "does not add up after")
            elif after is None:
                kind = "judged before, not judged after"
            elif before == 0 and after == 0:
                kind = "added up before and after"
            elif before == 0 and after > 0:
                kind = "ADDED UP as read; DOES NOT after the correction"
            elif before > 0 and after == 0:
                kind = "did not add up as read; the correction made it add up"
            elif after < before:
                kind = "does not add up either way; closer after the correction"
            elif after > before:
                kind = "does not add up either way; further after the correction"
            else:
                kind = "does not add up either way; same distance"
            counts[kind] += 1
            for key in d["changed"]:
                fields_changed[kind][key] += 1
            if len(examples[kind]) < 10:
                examples[kind].append(f"{d['ref']} changed {sorted(set(d['changed']))} gap {before} -> {after}")
        print("NDC COPIES WITH A MONEY FIELD CORRECTED BY A PERSON:", sum(counts.values()))
        for kind, n in counts.most_common():
            print(f"\n{n}: {kind} | fields {dict(fields_changed[kind])}")
            for example in examples[kind]:
                print("    ", example)
        print("\nROWS REPLACED BY A SINGLE VALUE", dict(scalar_rows))
        for kind in [k for k in examples if k.startswith("rows replaced")]:
            print("  ", kind, examples[kind])


if __name__ == "__main__":
    main()
