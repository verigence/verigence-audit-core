"""One-shot, READ ONLY (2 Dec 2026): what the reader change on branch claude/ndc-reader-same-rows
would do on live, before it is merged -- (a) copies with a line read twice that the form's
totals settle; (b) copies whose discount is printed as one row; (c) how the adding-up of every
copy moves; (d) the dry run of the value-in-use judgment. Row labels and amounts only."""
from __future__ import annotations

import os
import re
from collections import Counter, defaultdict

from audit_core.uc03_statement_reading_in_use import copies_not_on_the_reading
from sqlalchemy import create_engine, text

import audit_core.uc03_account_statement as reader
from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import (
    _discount_detail_rows,
    _label,
    _side_amount,
    line_rows,
    read_statement,
)
from audit_core.uc03_statement_misreads import repair_comma_misreads
from audit_core.uc03_statement_totals import statement_differences

T = os.environ["TENANT_ID"]
NEVER = re.compile(r"(?!)")


def before(fields):
    """The copy as it was read before the change: no line settled, no one-row discount."""
    kept = reader.ONE_FIGURE_DISCOUNT
    reader.ONE_FIGURE_DISCOUNT = NEVER
    try:
        f = {k: v for k, v in fields.items() if v not in (None, "", "null")}
        details = _discount_detail_rows(f)
        if details:
            f["line_items"] = [*line_rows(f.get("line_items")), *details]
        f, _ = repair_comma_misreads(f)
        return statement_differences(f), read_statement(line_rows(f.get("line_items")))
    finally:
        reader.ONE_FIGURE_DISCOUNT = kept


def state(differences):
    return "not judged" if differences is None else "adds up" if not differences else "does not add up"


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=180000"})
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        rows = c.execute(text("""
            SELECT j.journey_reference, f.di_document_id, f.field_key, f.effective_value
            FROM auditcore.journey_document_extracted_fields f
            JOIN auditcore.journeys j ON j.tenant_id=f.tenant_id AND j.journey_id=f.journey_id
            WHERE f.tenant_id=:t AND f.source_document_type_key='customer_ledger'
              AND EXISTS (SELECT 1 FROM auditcore.evidence e WHERE e.tenant_id=f.tenant_id AND e.journey_id=f.journey_id
                          AND e.di_document_id=f.di_document_id AND e.association_status='ACTIVE')
            ORDER BY f.field_key, f.source_fact_version"""), {"t": T}).mappings().all()
        items = copies_not_on_the_reading(c, T)
    docs: dict[str, dict] = defaultdict(lambda: {"ref": None, "fields": {}})
    for r in rows:
        docs[str(r["di_document_id"])]["ref"] = r["journey_reference"]
        docs[str(r["di_document_id"])]["fields"][r["field_key"]] = r["effective_value"]
    moved, counts = Counter(), Counter()
    for doc_id, d in docs.items():
        try:
            old_differences, old_read = before(d["fields"])
            fields, settled, _ = reader.as_the_deal_reads(d["fields"])
            new_differences = statement_differences(fields)
            new_read = read_statement(line_rows(fields.get("line_items")))
        except Exception as exc:  # noqa: BLE001
            counts["error " + type(exc).__name__] += 1
            continue
        if old_read.kind != reader.KIND_FORM:
            continue
        counts["NDC forms"] += 1
        if old_read.conflicts:
            counts["forms with a line read twice"] += 1
        if settled:
            counts["  settled by the form's totals"] += 1
            print("SETTLED", d["ref"], doc_id[:8], [(s["key"], [str(a) for a in s["amounts"]], s["way"], str(s["amount"])) for s in settled])
        one = [(_label(r.get("particulars_raw")), str(s[1])) for r in line_rows(fields.get("line_items"))
               if reader.ONE_FIGURE_DISCOUNT.fullmatch(_label(r.get("particulars_raw")) or "") and (s := _side_amount(r))]
        if one:
            counts["forms with a discount printed as one row"] += 1
            named = bool(new_read.discounts)
            counts["  of them naming other discounts too (the row stays a summary)"] += named
            total_old = None
            kept = reader.ONE_FIGURE_DISCOUNT
            reader.ONE_FIGURE_DISCOUNT = NEVER
            try:
                total_old = reader._unnamed_discount_total(fields)
            finally:
                reader.ONE_FIGURE_DISCOUNT = kept
            total_new = reader._unnamed_discount_total(fields)
            if not named and total_old != total_new:
                counts["  of them now giving the NDC's discount where none was counted"] += 1
                print("ONE ROW", d["ref"], doc_id[:8], one, "| discount of no printed type:", str(total_old), "->", str(total_new),
                      "|", state(old_differences), "->", state(new_differences))
        a, b = state(old_differences), state(new_differences)
        if a != b:
            moved[f"{a} -> {b}"] += 1
            if len([1 for k in moved if k]) and moved[f"{a} -> {b}"] <= 12:
                print("ADDING UP", d["ref"], doc_id[:8], a, "->", b)
        if new_read.discounts != old_read.discounts:
            counts["forms whose discounts read differently"] += 1
    print("COUNTS", dict(counts))
    print("ADDING UP MOVED", dict(moved))
    decisions = Counter(i["decision"] for i in items)
    print("VALUE IN USE NOT THE READING, NOT A PERSON'S:", len(items), dict(decisions))
    for i in sorted(items, key=lambda x: (x["decision"], x["journeyReference"])):
        print("  ", i["decision"], i["journeyReference"], str(i["diDocumentId"])[:8], i["stage"], "fields", i["fields"],
              "| person's fields untouched", i["correctedByAPerson"], "| gap in use", str(i["gapInUse"]), "-> with the reading", str(i["gapWithTheReading"]))


if __name__ == "__main__":
    main()
