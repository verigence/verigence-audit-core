"""One-shot, READ ONLY (30 Nov 2026, product owner: "do you think the cases which are having
issues, re-read of NDC helps"). Across the Project: the NDC copies whose rows do not add up to
a total they print (which total, how far, which can be read again), what earlier re-reads of
such copies achieved, and how far the NDC's own arithmetic already gives the missing figure.
No customer name printed."""
from __future__ import annotations

import json
import os
from collections import Counter, defaultdict
from decimal import Decimal

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import _amount, line_rows, read_statement
from audit_core.uc03_statement_reread import statement_items
from audit_core.uc03_statement_totals import statement_differences

T = os.environ["TENANT_ID"]
NAMED = {"UTK-PP-261023-008"}


def j(v):
    return json.dumps(v, default=str, ensure_ascii=False)


def bucket(amount: Decimal) -> str:
    a = abs(amount)
    return "up to Rs 1,000" if a <= 1000 else "Rs 1,000 to 10,000" if a <= 10000 else "Rs 10,000 to 1 lakh" if a <= 100000 else "above Rs 1 lakh"


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=180000"})
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        # ---- earlier re-reads of NDC copies, by run
        rereads = c.execute(text("""
            SELECT details->>'by' AS run, subject_id AS queue_id, journey_id, created_at_utc
            FROM auditcore.p2_activity_events
            WHERE tenant_id=:t AND event_type='PAGE_RESYNC_REQUESTED' AND details->>'reason'='STATEMENT_REREAD'
            ORDER BY created_at_utc"""), {"t": T}).all()
        by_run: dict[str, list] = defaultdict(list)
        for run, queue_id, _journey, at in rereads:
            by_run[str(run)].append((str(queue_id), at))
        print("EARLIER RE-READ RUNS")
        for run, items_ in by_run.items():
            print("  ", run, len(items_), "copies", str(min(a for _, a in items_))[:16], "to", str(max(a for _, a in items_))[:16])
        reread_times = Counter(q for items_ in by_run.values() for q, _ in items_)
        addsup_runs = {q: run for run, items_ in by_run.items() if "addsup" in run and "csaddsup" not in run for q, _ in items_}

        items = statement_items(c, T, adds_up=True)
        print("\nNDC COPIES (customer_ledger)", len(items), "on", len({i["journeyId"] for i in items}), "bookings")
        print("BY DECISION", j(Counter(i["decision"] for i in items)))
        print("ADDS UP", j(Counter(str(i["addsUp"]) for i in items)))
        off = [i for i in items if i["addsUp"] is False]
        print("DO NOT ADD UP", len(off), "copies on", len({i["journeyId"] for i in off}), "bookings; by dealer",
              j(Counter(str(i["journeyReference"])[:3] for i in off)), "| all judged by dealer",
              j(Counter(str(i["journeyReference"])[:3] for i in items if i["addsUp"] is not None)))
        print("  of them, can be read again:", j(Counter(i["decision"] for i in off)))
        print("  of them, already read again before:", sum(1 for i in off if reread_times.get(str(i["queueId"]))),
              "| times", j(Counter(reread_times.get(str(i["queueId"]), 0) for i in off)))
        # What became of the copies an earlier "adds up" re-read read again
        seen = {str(i["queueId"]): i for i in items}
        outcome = Counter()
        for queue_id in addsup_runs:
            item = seen.get(queue_id)
            outcome["no longer on file" if item is None else "adds up now" if item["addsUp"] else
                    "still does not add up" if item["addsUp"] is False else "not judged"] += 1
        print("EARLIER 'ADDS UP' RE-READS:", len(addsup_runs), "copies ->", j(outcome))

        # ---- which total fails, how far, and does the form's own arithmetic give the gap
        docs = c.execute(text("""
            SELECT f.journey_id, f.di_document_id, f.field_key, f.effective_value
            FROM auditcore.journey_document_extracted_fields f
            WHERE f.tenant_id=:t AND f.source_document_type_key='customer_ledger'"""), {"t": T}).all()
        fields_of: dict[str, dict] = defaultdict(dict)
        for _journey, doc, key, value in docs:
            if value not in (None, "", "null"):
                fields_of[str(doc)][key] = value
        which = Counter()
        size = Counter()
        pattern = Counter()
        examples: dict[str, list] = defaultdict(list)
        booking_state: dict[str, list] = defaultdict(list)
        for i in items:
            booking_state[str(i["journeyReference"])].append(i["addsUp"])
        for i in off:
            fields = dict(fields_of.get(str(i["diDocumentId"]), {}))
            details = fields.get("discount_details")
            rows = line_rows(fields.get("line_items"))
            if isinstance(details, list):
                fields["line_items"] = [*rows, *[r for r in details if isinstance(r, dict)]]
            diffs = statement_differences(fields) or []
            read = read_statement(line_rows(fields.get("line_items")))
            totals = tuple(sorted(d["total"] for d in diffs))
            which[" + ".join(totals) or "(none with raw fields)"] += 1
            worst = max((abs(d["difference"]) for d in diffs), default=Decimal(0))
            size[bucket(worst)] += 1
            receipts_gap = next((d["difference"] for d in diffs if d["total"] == "Total Receipts"), None)
            charges_gap = next((d["difference"] for d in diffs if d["total"] in ("Total Cost", "Gross Value", "Net Value")), None)
            box = _amount(details) if not isinstance(details, (list, dict)) else None
            named = sum(read.discounts.values(), Decimal(0))
            if receipts_gap is not None and charges_gap is None and receipts_gap > 0:
                kind = "only Total Receipts is short: charges add up, a discount / credit of the gap is not read as a row"
            elif receipts_gap is not None and charges_gap is None:
                kind = "only Total Receipts is over: a receipt row read too high or twice"
            elif charges_gap is not None and receipts_gap is None:
                kind = "only the charges total is off: a charge row misread or missing"
            else:
                kind = "both charges and receipts are off"
            pattern[kind] += 1
            if len(examples[kind]) < 6 or i["journeyReference"] in NAMED:
                examples[kind].append(f"{i['journeyReference']} {[(d['total'], str(d['printed']), str(d['rows'])) for d in diffs]} "
                                      f"named discounts {named} box {box} decision {i['decision']} reread {reread_times.get(str(i['queueId']), 0)}x")
        print("\nWHICH PRINTED TOTAL THE ROWS MISS", j(which))
        print("HOW FAR (largest gap of the copy)", j(size))
        for kind, n in pattern.most_common():
            print(f"\nPATTERN {n}: {kind}")
            for example in examples[kind]:
                print("    ", example[:330])
        # A booking with two copies where one adds up and the other does not: reading varies between copies.
        mixed = sum(1 for states in booking_state.values() if True in states and False in states)
        all_off = sum(1 for states in booking_state.values() if False in states and True not in states)
        print("\nBOOKINGS: a copy adds up and another does not:", mixed, "| no copy adds up:", all_off,
              "| bookings with 2+ copies:", sum(1 for s in booking_state.values() if len(s) > 1))


if __name__ == "__main__":
    main()
