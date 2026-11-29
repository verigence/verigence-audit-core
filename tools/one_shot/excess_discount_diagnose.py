"""One-shot, READ ONLY (29 Nov 2026): the rows of one booking's NDC copies, and, across the
Project, the NDCs that print their discount as one unnamed figure. No customer name printed."""
from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from decimal import Decimal
from uuid import UUID

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import (
    KIND_FORM, _amount, combine_statements, line_rows, load_ledger_documents, read_statement, statement_kind,
)
from audit_core.uc03_p2_journey360 import deal
from audit_core.uc03_statement_totals import statement_sums

T = os.environ["TENANT_ID"]
JOURNEYS = ["f08ec616-ef8a-4312-940c-ac732d8a4bd2"]
PAYMENT = re.compile(r"receiv|receipt|\bby\b|from|a/c|chq|cheque|upi|neft|rtgs|imps|cash|bank|financ|d/o|loan|m/s|mr\b|mrs\b", re.I)
PRINTED = ("total_cost", "gross_value", "discount_value", "discount_details_total", "discount_details", "net_value",
           "total_receipts", "balance_amount", "total_debited", "total_credited", "closing_balance")


def j(v):
    return json.dumps(v, default=str, ensure_ascii=False)


def bare_figure(value):
    """discount_details read as one figure (not a list of label/amount rows)."""
    if value in (None, "", "null") or line_rows(value):
        return None
    amount = _amount(value)
    return amount if amount is not None and amount > 0 else None


def printed_discount(fields):
    for key in ("discount_value", "discount_details_total"):
        amount = _amount(fields.get(key))
        if amount is not None and amount > 0:
            return amount, key
    amount = bare_figure(fields.get("discount_details"))
    return (amount, "discount_details (one figure)") if amount is not None else (None, None)


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=120000"})
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        for jid in JOURNEYS:
            documents = load_ledger_documents(c, tenant_id=T, journey_id=UUID(jid))
            print("NDC COPIES", len(documents))
            forms = []
            for d in documents:
                rows = line_rows(d["fields"].get("line_items"))
                kind = statement_kind(rows)
                print("\nCOPY", str(d["documentId"])[:8], "linked", d["linkedAtUtc"], "kind", kind, "rows", len(rows))
                print("  PRINTED", j({k: d["fields"].get(k) for k in PRINTED if d["fields"].get(k) is not None}))
                for r in rows:
                    label = str(r.get("particulars_raw") or "")
                    shown = "<payment row>" if PAYMENT.search(label) else label[:60]
                    print("   ROW", shown, "| dr", r.get("debit_amount"), "| cr", r.get("credit_amount"),
                          "| detail" if r.get("discount_detail") else "")
                sums = statement_sums(d["fields"])
                print("  SUMS", j({k: sums.get(k) for k in ("kind", "charges", "components", "discounts", "oldVehicle",
                                                            "receipts", "received", "financer", "printedTotalRow",
                                                            "unmapped", "debitColumn", "creditColumn")}))
                if kind == KIND_FORM:
                    forms.append((d, rows))
            statement, copies = combine_statements(forms)
            if statement is not None:
                print("\nCOMBINED components", j(statement.components), "discounts", j(statement.discounts),
                      "primary", str(copies.primary["documentId"])[:8])
            view = deal(c, tenant_id=T, journey_id=UUID(jid))
            for g in view.get("categories") or []:
                for r in g.get("components") or []:
                    if r.get("current") is not None or r.get("standard") is not None:
                        print("  DEAL", r["key"], "std", r.get("standard"), "billed", r.get("billed"), "cur", r.get("current"),
                              "flags", r.get("flags"), "src", [(s.get("documentType"), s.get("amount")) for s in r.get("sources") or []])
            print("  PAID", j((view.get("summary") or {}).get("paid")), "payable", (view.get("summary") or {}).get("payable"),
                  "balance", j((view.get("summary") or {}).get("balance")))

        # ---- Project: NDCs that print their discount as one unnamed figure ----
        print("\n" + "#" * 100)
        rows = c.execute(text("""
            SELECT e.journey_id, j.journey_reference, e.di_document_id, f.field_key, f.effective_value
            FROM auditcore.evidence e
            JOIN auditcore.journeys j ON j.tenant_id=e.tenant_id AND j.journey_id=e.journey_id
            JOIN auditcore.journey_document_extracted_fields f
              ON f.tenant_id=e.tenant_id AND f.journey_id=e.journey_id AND f.di_document_id=e.di_document_id
            WHERE e.tenant_id=:t AND e.association_status='ACTIVE' AND e.document_type_key='customer_ledger'
              AND f.field_key IN ('line_items','discount_details','discount_value','discount_details_total')
            ORDER BY e.journey_id, e.di_document_id, f.field_key, f.source_fact_version"""), {"t": T}).all()
        docs: dict[tuple, dict] = {}
        for journey_id, ref, doc_id, key, value in rows:
            d = docs.setdefault((journey_id, ref, doc_id), {})
            if value not in (None, "", "null"):
                d[key] = value
        per_journey: dict[tuple, list] = defaultdict(list)
        for (journey_id, ref, _doc), fields in docs.items():
            per_journey[(journey_id, ref)].append(fields)
        counts: Counter = Counter()
        examples: dict[str, list] = defaultdict(list)

        def note(kind, ref, detail=""):
            counts[kind] += 1
            if len(examples[kind]) < 15:
                examples[kind].append(f"{ref} {detail}")

        for (journey_id, ref), copies_ in per_journey.items():
            forms_ = []
            for fields in copies_:
                lines = line_rows(fields.get("line_items"))
                if statement_kind(lines) == KIND_FORM:
                    forms_.append(fields)
            if not forms_:
                continue
            counts["journeys with an NDC form read"] += 1
            reads = [(f, read_statement(line_rows(f.get("line_items")))) for f in forms_]
            named = any(r.discounts for _, r in reads) or any(
                line_rows(f.get("discount_details")) for f in forms_)
            totals = [printed_discount(f) for f in forms_]
            totals = [t for t in totals if t[0] is not None]
            if any(bare_figure(f.get("discount_details")) is not None for f in forms_):
                note("copies read discount_details as one figure", ref,
                     str([str(bare_figure(f.get('discount_details'))) for f in forms_]))
            if totals and not named:
                note("NDC prints a discount total and no named discount row is read (dropped today)", ref,
                     f"{totals[0][0]} from {totals[0][1]}")
            elif totals and named:
                best = max(sum(r.discounts.values(), Decimal(0)) for _, r in reads)
                if all(abs(t[0] - best) > 100 for t in totals):
                    note("NDC prints a discount total; its named rows give another sum", ref,
                         f"printed {totals[0][0]} rows {best}")
        for kind in sorted(counts):
            print(f"\n{kind}: {counts[kind]}")
            for example in examples[kind]:
                print("   ", example)


if __name__ == "__main__":
    main()
