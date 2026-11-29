"""One-shot, READ ONLY (29 Nov 2026, product owner: "excess discount tab is showing wrong data;
discounts shown at one place but audit summary it is not"). For the named bookings and then for
the whole Project: what the Deal sheet, the Audit Summary and the Excess Discount list each say
about every discount line, and where they part. No customer name is printed."""
from __future__ import annotations

import json
import os
import time
from collections import Counter, defaultdict
from decimal import Decimal
from uuid import UUID

from sqlalchemy import create_engine, text

from audit_core import uc03_discount_given as dg
from audit_core.db import set_tenant_context
from audit_core.uc03_discount_variance import discount_variance_rows
from audit_core.uc03_masters_alignment import ENTITLEMENT_UNKNOWN_RESULTS
from audit_core.uc03_p2_audit_summary import billed_figure, conclude_benefit
from audit_core.uc03_p2_journey360 import deal
from audit_core.uc03_statement_totals import charges_in_doubt

T = os.environ["TENANT_ID"]
IDS = ["f08ec616-ef8a-4312-940c-ac732d8a4bd2", "7d10ff25-058e-455e-b627-ca6e7082b770"]
NAMES = {"SUDHAKAR": "%SUDHAKAR%SAHOO%", "SANTOSH": "%SANTOSH%PANI%"}
BUDGET = float(os.environ.get("SCAN_SECONDS", "780"))
PRIVATE = ("name", "mobile", "phone", "pan", "aadha", "address", "email", "gstin", "father", "dob")


def j(value):
    return json.dumps(value, default=str, ensure_ascii=False)


def line(row):
    keep = ("key", "label", "entitled", "potential", "eligibility", "booking", "billed", "current", "currentSource",
            "billedFrom", "variance", "flags", "sameAs", "inPrice", "fromStatement", "ledgerPosted", "opted",
            "takenAsGiven", "inStandard", "evidenceStatus")
    out = {k: row.get(k) for k in keep if row.get(k) not in (None, [], {}, False)}
    out["sources"] = [{k: s.get(k) for k in ("documentType", "document", "amount", "counted", "checks") if s.get(k) is not None}
                      for s in row.get("sources") or []]
    grid = row.get("grid") or {}
    if grid:
        out["grid"] = {k: grid.get(k) for k in ("tier", "tiers", "insuranceNotInhouse", "line") if grid.get(k) is not None}
    if row.get("scheme"):
        out["scheme"] = {k: (row["scheme"] or {}).get(k) for k in ("code", "name", "category", "version")}
    return out


def judged(view, in_doubt):
    """Per discount line: Deal flag, Audit Summary conclusion, Excess list status."""
    discounts = view.get("discounts") or []
    assessed = {id(i["row"]): i for i in dg.assess(discounts, in_doubt)}
    out = []
    for row in discounts:
        summary = conclude_benefit(row, unknown_results=ENTITLEMENT_UNKNOWN_RESULTS)
        item = assessed.get(id(row))
        printed, printed_on = billed_figure(row)
        out.append({
            "key": row.get("key"), "entitled": row.get("entitled"), "billed": row.get("billed"),
            "current": row.get("current"), "printed": None if printed is None else str(printed), "printedOn": printed_on,
            "dealFlags": row.get("flags") or [],
            "summary": summary.get("conclusion"), "summaryReason": summary.get("reason"),
            "summaryDiff": summary.get("difference"),
            "list": None if item is None else item["status"],
            "listVariance": None if item is None or item.get("variance") is None else str(item["variance"]),
            "listReason": None if item is None else item.get("reason"),
            "schemeAvailed": None if item is None else item.get("schemeAvailed"),
        })
    return out


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=120000"})
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        targets: dict[str, str] = {}
        for jid in IDS:
            row = c.execute(text("SELECT journey_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
                            {"t": T, "j": jid}).first()
            targets[jid] = "screenshot" if row else "screenshot (NOT IN THIS PROJECT)"
        for tag, pattern in NAMES.items():
            for row in c.execute(text("""
                SELECT DISTINCT j.journey_id FROM auditcore.journeys j
                LEFT JOIN auditcore.customers cu ON cu.tenant_id=j.tenant_id AND cu.customer_id=j.customer_id
                WHERE j.tenant_id=:t AND (cu.legal_name ILIKE :p OR cu.display_name ILIKE :p OR EXISTS (
                    SELECT 1 FROM auditcore.journey_document_extracted_fields f
                    WHERE f.tenant_id=j.tenant_id AND f.journey_id=j.journey_id AND f.field_key='customer_name'
                      AND jsonb_typeof(f.effective_value)='string' AND (f.effective_value #>> '{}') ILIKE :p))"""),
                                 {"t": T, "p": pattern}):
                jid = str(row[0])
                targets[jid] = (targets.get(jid, "") + " " + tag).strip()
        print("TARGETS", j(targets))

        for jid, tag in targets.items():
            if "NOT IN" in tag:
                continue
            print("\n" + "=" * 110)
            head = c.execute(text("""
                SELECT j.journey_reference, d.dealer_name, o.outlet_name, jp.model_name_snapshot, jp.variant_name_snapshot,
                       jc.deal_type, j.review_completed_at_utc IS NOT NULL AS reviewed,
                       r.fact_version, r.price_variance_fact_version, r.price_variance, r.discount_variance, r.updated_at_utc,
                       COALESCE(bk.booking_confirm_date, bk.booking_confirmed_at_utc::date) AS booking_date,
                       bk.business_status, bk.closure_disposition, dl.actual_delivered_at::date AS delivery_date
                FROM auditcore.journeys j
                LEFT JOIN auditcore.p2_journey_runtime r ON r.tenant_id=j.tenant_id AND r.journey_id=j.journey_id
                LEFT JOIN auditcore.dealers d ON d.tenant_id=j.tenant_id AND d.dealer_id=j.dealer_id
                LEFT JOIN auditcore.dealer_outlets o ON o.tenant_id=j.tenant_id AND o.dealer_id=j.dealer_id AND o.outlet_id=j.outlet_id
                LEFT JOIN auditcore.journey_products jp ON jp.tenant_id=j.tenant_id AND jp.journey_id=j.journey_id
                LEFT JOIN auditcore.journey_classifications jc ON jc.tenant_id=j.tenant_id AND jc.journey_id=j.journey_id
                LEFT JOIN auditcore.journey_stage_states bk ON bk.tenant_id=j.tenant_id AND bk.journey_id=j.journey_id AND bk.stage_code='BOOKING'
                LEFT JOIN auditcore.deliveries dl ON dl.tenant_id=j.tenant_id AND dl.journey_id=j.journey_id
                WHERE j.tenant_id=:t AND j.journey_id=:j"""), {"t": T, "j": jid}).mappings().first()
            print("JOURNEY", jid, tag, j({k: v for k, v in dict(head).items() if k != "discount_variance"}))
            print("STORED LIST ROWS", j([{k: r.get(k) for k in ("key", "status", "entitled", "invoice", "variance", "reason", "givenDocument")}
                                         for r in head["discount_variance"] or []]) if head["discount_variance"] is not None else "NULL")
            print("DOCS ON FILE", j([tuple(r) for r in c.execute(text("""
                SELECT document_type_key, count(*) FROM auditcore.evidence WHERE tenant_id=:t AND journey_id=:j
                  AND association_status='ACTIVE' GROUP BY 1 ORDER BY 1"""), {"t": T, "j": jid})]))
            print("TASKS", j([tuple(r) for r in c.execute(text("""
                SELECT source_code, task_status, assigned_role_code, left(title, 90), created_at_utc::date
                FROM auditcore.p2_tasks WHERE tenant_id=:t AND journey_id=:j
                  AND (source_code ILIKE '%DISCOUNT%' OR source_code ILIKE '%STATEMENT%' OR source_code ILIKE '%NDC%'
                       OR title ILIKE '%discount%' OR title ILIKE '%NDC%')
                ORDER BY created_at_utc"""), {"t": T, "j": jid})]))
            fields = c.execute(text("""
                SELECT source_document_type_key, field_key, effective_value FROM auditcore.journey_document_extracted_fields
                WHERE tenant_id=:t AND journey_id=:j
                  AND (field_key ILIKE '%discount%' OR field_key ILIKE '%offer%' OR field_key ILIKE '%scheme%'
                       OR field_key ILIKE '%bonus%' OR field_key ILIKE '%total%' OR field_key ILIKE '%net%'
                       OR field_key ILIKE '%ex_showroom%' OR field_key ILIKE '%rows%' OR field_key ILIKE '%lines%')
                ORDER BY 1, 2"""), {"t": T, "j": jid}).all()
            for doc_type, key, value in fields:
                if any(p in key.lower() for p in PRIVATE):
                    continue
                shown = j(value)
                print("  READ", doc_type, key, shown[:700] + ("..." if len(shown) > 700 else ""))
            try:
                with c.begin_nested():
                    view = deal(c, tenant_id=T, journey_id=UUID(jid))
                    in_doubt = charges_in_doubt(c, tenant_id=T, journey_id=UUID(jid))
            except Exception as exc:  # noqa: BLE001
                print("DEAL FAILED", repr(exc)[:400])
                continue
            summary = view.get("summary") or {}
            print("DEAL SUMMARY", j({k: summary.get(k) for k in ("billedSource", "payable", "gross", "discounts", "variance",
                                                                 "deliveryStarted", "vehicleInvoiceOnFile", "statementNotRead")}))
            print("NDC IN DOUBT", j(in_doubt), "| standards known:", dg.standards_known(view))
            for row in view.get("discounts") or []:
                print("  LINE", j(line(row)))
            for item in judged(view, in_doubt):
                print("  JUDGED", j(item))
            print("FRESH LIST ROWS", j([{k: r.get(k) for k in ("key", "status", "entitled", "invoice", "variance", "reason")}
                                        for r in discount_variance_rows(view, in_doubt)]))

        # ---- the whole Project: where the three part ----
        print("\n" + "#" * 110)
        rows = c.execute(text("""
            SELECT r.journey_id, j.journey_reference, r.discount_variance,
                   r.price_variance_fact_version IS DISTINCT FROM r.fact_version AS stale
            FROM auditcore.p2_journey_runtime r
            JOIN auditcore.journeys j ON j.tenant_id=r.tenant_id AND j.journey_id=r.journey_id
            WHERE r.tenant_id=:t AND NOT EXISTS (
                SELECT 1 FROM auditcore.journey_stage_states bs WHERE bs.tenant_id=j.tenant_id AND bs.journey_id=j.journey_id
                  AND bs.stage_code='BOOKING' AND (bs.business_status IN ('BOOKING_CANCELLED','DUPLICATE_BOOKING')
                       OR bs.closure_disposition='NO_DELIVERY'))
            ORDER BY r.updated_at_utc DESC"""), {"t": T}).all()
        print("PROJECT journeys:", len(rows), "| stale cache:", sum(1 for r in rows if r[3]),
              "| never calculated:", sum(1 for r in rows if r[2] is None))
        stored_status = Counter(i.get("status") for r in rows for i in (r[2] or []) if isinstance(i, dict))
        print("STORED LIST by status", j(stored_status))
        counts: Counter = Counter()
        money: dict[str, Decimal] = defaultdict(Decimal)
        examples: dict[str, list[str]] = defaultdict(list)

        def note(kind, ref, detail, amount=None):
            counts[kind] += 1
            if amount is not None:
                money[kind] += amount
            if len(examples[kind]) < 12:
                examples[kind].append(f"{ref} {detail}")

        started, scanned, failed = time.monotonic(), 0, 0
        for journey_id, ref, stored, _stale in rows:
            if time.monotonic() - started > BUDGET:
                break
            try:
                with c.begin_nested():
                    view = deal(c, tenant_id=T, journey_id=journey_id)
                    in_doubt = charges_in_doubt(c, tenant_id=T, journey_id=journey_id)
            except Exception:  # noqa: BLE001
                failed += 1
                continue
            scanned += 1
            fresh = discount_variance_rows(view, in_doubt)
            f_over = sorted((r["key"], r["variance"]) for r in fresh if r["status"] == dg.OVER)
            s_over = sorted((r.get("key"), r.get("variance")) for r in stored or [] if isinstance(r, dict) and r.get("status") == dg.OVER)
            if f_over != s_over:
                note("A. stored list differs from what the code gives now", ref, f"stored={s_over} now={f_over}")
            on_list = {r["key"]: r["status"] for r in fresh}
            if not dg.standards_known(view) and any(dg.has_figure(r) for r in view.get("discounts") or []):
                note("F. discounts on file but no standard price (model not resolved): nothing listed", ref, "")
            for item in judged(view, in_doubt):
                ent = Decimal(item["entitled"]) if item["entitled"] is not None else None
                printed = Decimal(item["printed"]) if item["printed"] is not None else None
                if item["current"] is None and printed is not None and printed > 0:
                    flags = ",".join(f for f in item["dealFlags"] if f in ("NOT_ON_STATEMENT", "INVOICES_DISAGREE")) or "set aside"
                    over = printed - (ent or Decimal(0))
                    if over > 100:
                        note("B. printed on a document, shown on the Deal, NOT counted, above the entitlement", ref,
                             f"{item['key']} printed {printed} on {item['printedOn']} vs entitled {ent} [{flags}]", over)
                    else:
                        note("B2. printed on a document, NOT counted, within the entitlement", ref, item["key"])
                if item["summary"] == "EXCEPTION" and (item["summaryReason"] or "").startswith("Given more") \
                        and on_list.get(item["key"]) != dg.OVER:
                    note(f"C. Audit Summary says given more than entitled; list says {on_list.get(item['key']) or item['list'] or 'nothing'}",
                         ref, f"{item['key']} diff {item['summaryDiff']} {item['listReason'] or ''}"[:160])
                if "OVER_ENTITLEMENT" in item["dealFlags"] and on_list.get(item["key"]) != dg.OVER:
                    note(f"D. Deal tag 'More than entitled'; list says {on_list.get(item['key']) or item['list'] or 'nothing'}",
                         ref, f"{item['key']} billed {item['billed']} vs entitled {item['entitled']}")
                if on_list.get(item["key"]) == dg.OVER and item["summary"] != "EXCEPTION":
                    note(f"E. on the list as excess; Audit Summary says {item['summary']}", ref,
                         f"{item['key']} {item['summaryReason'] or ''}"[:160])
        print(f"SCANNED {scanned} of {len(rows)} (failed {failed}) in {time.monotonic() - started:.0f}s")
        for kind in sorted(counts):
            print(f"\n{kind}: {counts[kind]}" + (f" | rupees above entitlement: {money[kind]:,.0f}" if kind in money else ""))
            for example in examples[kind]:
                print("   ", example)


if __name__ == "__main__":
    main()
