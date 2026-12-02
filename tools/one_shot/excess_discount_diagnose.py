"""One-shot, READ ONLY (2 Dec 2026): three reader gaps on the NDC's discounts, measured across
every NDC copy before any change -- (1) rows of the discount box naming the same benefit with
different amounts, and whether the box's printed total proves their sum; (2) rows the reader
leaves out whose label names a discount; (3) a discount box emptied while the copy prints a
discount figure. Plus the discount fields of three bookings. Row labels and amounts only."""
from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from decimal import Decimal

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import (
    _amount,
    _discount_detail_rows,
    _label,
    _side_amount,
    discount_named,
    line_rows,
    read_statement,
)
from audit_core.uc03_statement_totals import statement_differences

T = os.environ["TENANT_ID"]
REFS = [r.strip() for r in os.environ["REFS"].split(",") if r.strip()]
DISCOUNT_WORD = re.compile(r"DISC|SCHEME|OFFER|BONUS|LOYAL|CORPORATE|BENEFIT|LESS", re.IGNORECASE)
BOX_FIELDS = ("discount_details", "discount_details_total", "discount_value")
TOTAL_FIELDS = ("total_cost", "gross_value", "net_value", "total_receipts", "balance_amount")


def clean(fields):
    return {k: v for k, v in fields.items() if v not in (None, "", "null")}


def box(fields):
    """(benefit, amount) of every row of the box, and the total the copy prints for it."""
    raw = fields.get("discount_details")
    rows = line_rows(raw) if raw not in (None, "", "null") else []
    out = []
    for d in rows:
        label, amount = _label(d.get("label") or d.get("name")), _amount(d.get("amount"))
        if label and amount:
            out.append((discount_named(label, boxed=True) or label, abs(amount)))
    printed = next((p for k in ("discount_details_total", "discount_value") if (p := _amount(fields.get(k)))), None)
    return out, printed


def gap(fields):
    f = dict(fields)
    f["line_items"] = [*line_rows(f.get("line_items")), *_discount_detail_rows(f)]
    try:
        d = statement_differences(f)
    except Exception:  # noqa: BLE001
        return "error"
    return None if d is None else [(x["total"], str(x["difference"])) for x in d]


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=180000"})
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        rows = c.execute(text("""
            SELECT j.journey_reference, f.di_document_id, f.field_key, f.extracted_value, f.effective_value,
                   (f.is_modified OR f.modified_value IS NOT NULL) AS changed, f.modified_by_actor_id::text AS actor
            FROM auditcore.journey_document_extracted_fields f
            JOIN auditcore.journeys j ON j.tenant_id=f.tenant_id AND j.journey_id=f.journey_id
            WHERE f.tenant_id=:t AND f.source_document_type_key='customer_ledger'
              AND EXISTS (SELECT 1 FROM auditcore.evidence e WHERE e.tenant_id=f.tenant_id AND e.journey_id=f.journey_id
                          AND e.di_document_id=f.di_document_id AND e.association_status='ACTIVE')
            ORDER BY f.updated_at_utc"""), {"t": T}).mappings().all()
    docs: dict[str, dict] = defaultdict(lambda: {"ref": None, "read": {}, "used": {}, "changed": {}})
    for r in rows:
        d = docs[str(r["di_document_id"])]
        d["ref"] = r["journey_reference"]
        d["read"][r["field_key"]], d["used"][r["field_key"]] = r["extracted_value"], r["effective_value"]
        if r["changed"]:
            d["changed"][r["field_key"]] = "SYSTEM" if str(r["actor"]).upper().startswith("SYSTEM") else "PERSON"
    stats, left, examples = Counter(), Counter(), defaultdict(list)
    for doc_id, d in docs.items():
        for name in ("used", "read"):
            if name == "read" and d["read"].get("discount_details") == d["used"].get("discount_details"):
                continue
            fields = clean(d[name])
            rows_, printed = box(fields)
            by = defaultdict(set)
            for benefit, amount in rows_:
                by[benefit].add(amount)
            if any(len(v) > 1 for v in by.values()):
                total = sum(a for _, a in rows_)
                proved = printed is not None and abs(printed - total) <= 1
                stats[f"{name}: box has one benefit on two rows with different amounts"] += 1
                stats[f"{name}:   box total printed"] += printed is not None
                stats[f"{name}:   box total equals the rows' sum"] += proved
                if len(examples[name + "-samebenefit"]) < 12:
                    examples[name + "-samebenefit"].append((d["ref"], doc_id[:8], rows_, str(printed), "proved" if proved else "not proved",
                                                            d["changed"].get("discount_details")))
        fields = clean(d["used"])
        lines = [*line_rows(fields.get("line_items")), *_discount_detail_rows(fields)]
        try:
            read = read_statement(lines)
        except Exception:  # noqa: BLE001
            stats["reader error"] += 1
            continue
        for u in read.unmapped:
            label = str(u.get("label"))
            if DISCOUNT_WORD.search(label):
                left[re.sub(r"\d+", "#", _label(label))[:50]] += 1
                if re.fullmatch(r"(LESS[ :.-]*)?DISC(OUNT)?S?\.?", _label(label)) and len(examples["bare"]) < 12:
                    examples["bare"].append((d["ref"], doc_id[:8], label, str(u.get("amount"))))
        raw = d["used"].get("discount_details")
        emptied = raw is not None and str(raw).strip() in ("[]", "{}") or raw == []
        printed = next((p for k in ("discount_details_total", "discount_value") if (p := _amount(fields.get(k)))), None)
        if emptied:
            stats["box emptied ([])"] += 1
            stats["box emptied and the copy prints a discount figure"] += printed is not None
            stats["box emptied, figure printed, reader counts no discount"] += printed is not None and not read.discounts
            if printed is not None and not read.discounts and len(examples["emptied"]) < 12:
                examples["emptied"].append((d["ref"], doc_id[:8], str(printed), d["changed"].get("discount_details")))
    print("COPIES", len(docs))
    for k, v in sorted(stats.items()):
        print("  ", k, v)
    for k, v in examples.items():
        print("EXAMPLES", k)
        for e in v:
            print("    ", e)
    print("LEFT OUT ROWS NAMING A DISCOUNT (label, copies):", left.most_common(40))
    for doc_id, d in docs.items():
        if d["ref"] not in REFS:
            continue
        print("==", d["ref"], doc_id[:8], "changed fields:", d["changed"])
        for k in (*BOX_FIELDS, *TOTAL_FIELDS):
            a, b = d["read"].get(k), d["used"].get(k)
            if a is not None or b is not None:
                print("   ", k, "| read:", json.dumps(a, default=str)[:260], "| used:", json.dumps(b, default=str)[:260])
        for name in ("read", "used"):
            fields = clean(d[name])
            lines = [*line_rows(fields.get("line_items")), *_discount_detail_rows(fields)]
            credits = [(_label(r.get("particulars_raw")), str(s[1])) for r in lines
                       if (s := _side_amount(r)) and DISCOUNT_WORD.search(_label(r.get("particulars_raw")) or "")]
            try:
                read = read_statement(lines)
                print("   ", name, "| rows", len(lines), "| discount-like rows", credits, "| discounts", {k: str(v) for k, v in read.discounts.items()},
                      "| conflicts", [(x["key"], [str(a) for a in x["amounts"]]) for x in read.conflicts],
                      "| receipts", str(read.receipts), "| gap", gap(fields))
            except Exception as exc:  # noqa: BLE001
                print("   ", name, "error", type(exc).__name__)
    _ = Decimal


if __name__ == "__main__":
    main()
