"""One-shot, READ ONLY (1 Dec 2026): the NDC copies whose rows do not meet a total they print,
by booking prefix -- which total fails, by how much, and whether the gap equals one row of the
form (a row the total leaves out or counts twice). Counts and form row labels only; no names."""
from __future__ import annotations

import os
from collections import Counter, defaultdict
from decimal import Decimal

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import (
    _discount_detail_rows,
    _label,
    _side_amount,
    line_rows,
)
from audit_core.uc03_statement_totals import statement_differences

T = os.environ["TENANT_ID"]


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=180000"})
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        rows = c.execute(text("""
            SELECT j.journey_reference, f.di_document_id, f.field_key, f.effective_value,
                   (f.is_modified OR f.modified_value IS NOT NULL) AS changed
            FROM auditcore.journey_document_extracted_fields f
            JOIN auditcore.journeys j ON j.tenant_id=f.tenant_id AND j.journey_id=f.journey_id
            WHERE f.tenant_id=:t AND f.source_document_type_key='customer_ledger'
              AND EXISTS (SELECT 1 FROM auditcore.evidence e WHERE e.tenant_id=f.tenant_id AND e.journey_id=f.journey_id
                          AND e.di_document_id=f.di_document_id AND e.association_status='ACTIVE')
            ORDER BY f.updated_at_utc"""), {"t": T}).mappings().all()
    docs: dict[str, dict] = defaultdict(lambda: {"ref": None, "fields": {}, "changed": False})
    for r in rows:
        d = docs[str(r["di_document_id"])]
        d["ref"] = r["journey_reference"]
        d["fields"][r["field_key"]] = r["effective_value"]
        d["changed"] = d["changed"] or bool(r["changed"])
    stats: dict[str, Counter] = defaultdict(Counter)
    which: dict[str, Counter] = defaultdict(Counter)
    equals: dict[str, Counter] = defaultdict(Counter)
    sizes: dict[str, list] = defaultdict(list)
    for d in docs.values():
        prefix = str(d["ref"])[:6]
        fields = {k: v for k, v in d["fields"].items() if v not in (None, "", "null")}
        lines = [*line_rows(fields.get("line_items")), *_discount_detail_rows(fields)]
        fields["line_items"] = lines
        try:
            differences = statement_differences(fields)
        except Exception:  # noqa: BLE001
            stats[prefix]["error"] += 1
            continue
        if differences is None:
            stats[prefix]["not_judged"] += 1
            continue
        if not differences:
            stats[prefix]["adds_up"] += 1
            continue
        stats[prefix]["short"] += 1
        if d["changed"]:
            stats[prefix]["short_and_corrected_by_a_person"] += 1
        which[prefix][" + ".join(sorted(str(x["total"]) for x in differences))] += 1
        gap = max((abs(Decimal(str(x["difference"]))) for x in differences), default=Decimal(0))
        sizes[prefix].append(gap)
        amounts = defaultdict(list)
        for row in lines:
            side = _side_amount(row)
            if side and side[1]:
                amounts[_label(row.get("particulars_raw"))].append(abs(Decimal(str(side[1]))))
        hit = [label for label, values in amounts.items() for x in differences
               if any(abs(v - abs(Decimal(str(x["difference"])))) <= 1 for v in values)]
        equals[prefix]["gap equals one row: " + (sorted(set(hit))[0][:40] if hit else "no single row")] += 1
    for prefix in sorted(stats, key=lambda p: -stats[p]["short"]):
        s = stats[prefix]
        if s["short"] < 5:
            continue
        gaps = sorted(sizes[prefix])
        print("==", prefix, dict(s), "| median gap", gaps[len(gaps) // 2], "| <=1000:", sum(1 for g in gaps if g <= 1000),
              "| 1k-10k:", sum(1 for g in gaps if 1000 < g <= 10000), "| >10k:", sum(1 for g in gaps if g > 10000))
        print("   totals not met:", which[prefix].most_common(5))
        print("   ", [(k, v) for k, v in equals[prefix].most_common(8) if v >= 2])
    total = Counter()
    for s in stats.values():
        total.update(s)
    print("ALL", dict(total))


if __name__ == "__main__":
    main()
