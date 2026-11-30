"""One-shot, READ ONLY (30 Nov 2026): NDC copies where the reader found the same line twice
with different amounts and so dropped both ("conflict") -- how many, on which lines, and
whether the form's printed totals are met when the two are added. No names."""
from __future__ import annotations

import os
from collections import Counter, defaultdict
from decimal import Decimal

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import KIND_FORM, _amount, _discount_detail_rows, line_rows, read_statement, statement_kind
from audit_core.uc03_statement_totals import ADDS_UP_TOLERANCE, statement_differences

T = os.environ["TENANT_ID"]


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=180000"})
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        rows = c.execute(text("""
            SELECT f.di_document_id, j.journey_reference, f.field_key, f.effective_value
            FROM auditcore.journey_document_extracted_fields f
            JOIN auditcore.journeys j ON j.tenant_id=f.tenant_id AND j.journey_id=f.journey_id
            JOIN auditcore.evidence e ON e.tenant_id=f.tenant_id AND e.journey_id=f.journey_id
                 AND e.di_document_id=f.di_document_id AND e.association_status='ACTIVE'
            WHERE f.tenant_id=:t AND f.source_document_type_key='customer_ledger'"""), {"t": T}).all()
        docs: dict[str, dict] = defaultdict(lambda: {"ref": None, "fields": {}})
        for doc, ref, key, value in rows:
            docs[str(doc)]["ref"] = ref
            if value not in (None, "", "null"):
                docs[str(doc)]["fields"][key] = value
        counts: Counter = Counter()
        by_line: Counter = Counter()
        examples: dict[str, list] = defaultdict(list)
        for d in docs.values():
            fields = dict(d["fields"])
            lines = line_rows(fields.get("line_items"))
            if statement_kind(lines) != KIND_FORM:
                continue
            details = _discount_detail_rows(fields)
            box_labels = Counter(str(r.get("particulars_raw")) for r in details)
            if details:
                fields["line_items"] = [*lines, *details]
            read = read_statement(line_rows(fields.get("line_items")))
            counts["NDC forms"] += 1
            if not read.conflicts:
                continue
            counts["forms with a line dropped as a conflict"] += 1
            for conflict in read.conflicts:
                by_line[f"{conflict['kind']} {conflict['key']}"] += 1
            discount_conflicts = [x for x in read.conflicts if x["kind"] == "DISCOUNT"]
            if not discount_conflicts:
                continue
            counts["forms with a DISCOUNT line dropped as a conflict"] += 1
            dropped = sum((sum(x["amounts"], Decimal(0)) for x in discount_conflicts), Decimal(0))
            in_box = any(n > 1 for n in box_labels.values())
            if in_box:
                counts["  of them: the same label twice inside the Discount Details box"] += 1
            diffs = statement_differences(fields)
            if diffs is None:
                kind = "form prints no total to check"
            elif not diffs:
                kind = "adds up even with the rows dropped"
            else:
                receipts_gap = next((x["difference"] for x in diffs if x["total"] == "Total Receipts"), None)
                net_gap = next((x["difference"] for x in diffs if x["total"] == "Net Value"), None)
                met = any(g is not None and abs(abs(g) - dropped) <= ADDS_UP_TOLERANCE for g in (receipts_gap, net_gap))
                kind = ("ADDING the dropped rows meets the form's printed total exactly" if met
                        else "does not add up, and adding the dropped rows does not meet a total")
            counts["  -> " + kind] += 1
            if len(examples[kind]) < 10 or d["ref"] == "UTK-PP-261023-008":
                examples[kind].append(f"{d['ref']} dropped {[(x['key'], [str(a) for a in x['amounts']]) for x in discount_conflicts]} "
                                      f"gaps {[(x['total'], str(x['difference'])) for x in (diffs or [])]} box={in_box}")
        for key, n in counts.items():
            print(n, key)
        print("LINES DROPPED AS CONFLICTS", dict(by_line.most_common(14)))
        for kind, items in examples.items():
            print("\n" + kind)
            for item in items:
                print("    ", item[:300])


if __name__ == "__main__":
    main()
