"""One-shot, READ ONLY (29 Nov 2026): named bookings as the code under test judges them --
each discount line's verdict, the Deal's tag, the Audit Summary's conclusion, the list rows,
and what the Deal charges for accessories / extended warranty. No customer name printed."""
from __future__ import annotations

import json
import os

from sqlalchemy import create_engine, text

from audit_core import uc03_discount_given as dg
from audit_core.db import set_tenant_context
from audit_core.uc03_discount_variance import discount_variance_rows
from audit_core.uc03_masters_alignment import ENTITLEMENT_UNKNOWN_RESULTS
from audit_core.uc03_p2_audit_summary import conclude_benefit
from audit_core.uc03_p2_journey360 import deal

T = os.environ["TENANT_ID"]
REFS = [r for r in os.environ.get("REFS", "").split(",") if r]


def j(v):
    return json.dumps(v, default=str, ensure_ascii=False)


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=120000"})
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        rows = c.execute(text("""
            SELECT j.journey_id, j.journey_reference, r.discount_variance,
                   EXISTS (SELECT 1 FROM auditcore.p2_verified_bookings v WHERE v.tenant_id=j.tenant_id AND v.journey_id=j.journey_id) AS verified
            FROM auditcore.journeys j LEFT JOIN auditcore.p2_journey_runtime r ON r.tenant_id=j.tenant_id AND r.journey_id=j.journey_id
            WHERE j.tenant_id=:t AND j.journey_reference = ANY(:refs) ORDER BY j.journey_reference"""),
                         {"t": T, "refs": REFS}).all()
        for journey_id, ref, stored, verified in rows:
            print("\n" + "=" * 100)
            print("BOOKING", ref, "verified" if verified else "")
            view = deal(c, tenant_id=T, journey_id=journey_id)
            summary = view.get("summary") or {}
            print("NET", j({"payable": summary.get("payable"), "net": summary.get("net"), "discounts": summary.get("discounts"),
                            "variance": (summary.get("variance") or {}).get("currentVsStandard"),
                            "ndcInDoubt": summary.get("ndcInDoubt")}))
            print("CHARGED IN KIND", j(dg.charged_in_kind(view)))
            for g in view.get("categories") or []:
                for r in g.get("components") or []:
                    if r.get("key") in ("accessories_cost", "additional_warranty_amount", "extended_warranty_amount"):
                        print("  CHARGE", r["key"], j({k: r.get(k) for k in ("standard", "billed", "current", "notTaken", "excluded", "partOf", "ndcNote", "freeSplit", "flags")}),
                              [(s.get("documentType"), s.get("amount")) for s in r.get("sources") or []])
            for row in view.get("discounts") or []:
                verdict = row.get("verdict") or {}
                if verdict.get("status") in ("NOT_GIVEN",) and row.get("entitled") in (None, "0"):
                    continue
                concluded = conclude_benefit(row, unknown_results=ENTITLEMENT_UNKNOWN_RESULTS)
                print("  LINE", row.get("key"), j({"entitled": row.get("entitled"), "billed": row.get("billed"), "current": row.get("current"),
                                                    "eligibility": row.get("eligibility"), "flags": row.get("flags"), "variance": row.get("variance"),
                                                    "verdict": verdict, "summary": concluded.get("conclusion"),
                                                    "summaryReason": concluded.get("reason"),
                                                    "sources": [(s.get("documentType"), s.get("amount")) for s in row.get("sources") or []]}))
            print("LIST NOW", j([{k: r.get(k) for k in ("key", "status", "entitled", "invoice", "variance", "reason")} for r in discount_variance_rows(view)]))
            print("LIST STORED", j([{k: r.get(k) for k in ("key", "status", "entitled", "invoice", "variance")} for r in stored or []]))


def stored_counts() -> None:
    """How the stored Excess discount list stands across the Project."""
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        rows = c.execute(text("""
            SELECT i->>'key', i->>'status', count(*),
                   count(*) FILTER (WHERE i->>'reason' ILIKE 'cash above the scheme%'),
                   max(r.updated_at_utc)
            FROM auditcore.p2_journey_runtime r, jsonb_array_elements(COALESCE(r.discount_variance, '[]'::jsonb)) i
            WHERE r.tenant_id=:t GROUP BY 1, 2 ORDER BY 2, 1"""), {"t": T}).all()
        print("\nSTORED LIST, PROJECT")
        for key, status, n, kit, at in rows:
            print("  ", status, key, n, "| cash above the cash offer:", kit, "| last stored", str(at)[:16])
        print("STORED IN THE LAST 12 HOURS:", c.execute(text("""
            SELECT count(*) FROM auditcore.p2_journey_runtime WHERE tenant_id=:t AND discount_variance IS NOT NULL
              AND updated_at_utc > now() - interval '12 hours'"""), {"t": T}).scalar_one())


if __name__ == "__main__":
    stored_counts()
    main()
