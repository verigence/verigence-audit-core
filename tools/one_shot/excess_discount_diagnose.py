"""One-shot, READ ONLY (30 Nov 2026): for the named bookings, each discount line's verdict as
the code gives it today (given, entitled, variance, reason) and the rows stored for the Excess
discount list. Booking references and amounts only; no names."""
from __future__ import annotations

import os

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_discount_variance import discount_variance_rows
from audit_core.uc03_p2_journey360 import deal
from audit_core.uc03_statement_totals import charges_in_doubt

T = os.environ["TENANT_ID"]
REFS = [r.strip() for r in os.environ["REFS"].split(",") if r.strip()]


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=180000"})
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        counts = c.execute(text("""
            SELECT x->>'status' AS status, count(*) AS rows, count(DISTINCT r.journey_id) AS bookings
            FROM auditcore.p2_journey_runtime r, jsonb_array_elements(r.discount_variance) x
            WHERE r.tenant_id=:t AND jsonb_typeof(r.discount_variance)='array' GROUP BY 1 ORDER BY 2 DESC"""), {"t": T}).all()
        print("STORED LIST BY STATUS", [(a, b, d) for a, b, d in counts])
        for ref in REFS:
            row = c.execute(text("""
                SELECT j.journey_id, r.discount_variance FROM auditcore.journeys j
                LEFT JOIN auditcore.p2_journey_runtime r ON r.tenant_id=j.tenant_id AND r.journey_id=j.journey_id
                WHERE j.tenant_id=:t AND j.journey_reference=:r"""), {"t": T, "r": ref}).first()
            if row is None:
                print("==", ref, "NOT FOUND")
                continue
            view = deal(c, tenant_id=T, journey_id=row[0])
            stored = sorted((str(x.get("key")), str(x.get("status")), str(x.get("variance")))
                            for x in (row[1] or []) if isinstance(x, dict) and x.get("status") not in (None, "WITHIN", "NOT_GIVEN"))
            computed = sorted((str(x.get("key")), str(x.get("status")), str(x.get("variance")))
                              for x in discount_variance_rows(view, charges_in_doubt(c, tenant_id=T, journey_id=row[0]))
                              if x.get("status") not in (None, "WITHIN", "NOT_GIVEN"))
            print("==", ref, "| STORED == COMPUTED" if stored == computed else "| STORED DIFFERS")
            print("   stored  ", stored)
            print("   computed", computed)
            for d in view.get("discounts") or []:
                v = d.get("verdict") or {}
                if v.get("status") in (None, "NOT_GIVEN"):
                    continue
                print("   LINE", d.get("key"), "| current", d.get("current"), "|", v.get("status"), "| given", v.get("given"),
                      "| entitled", v.get("entitled"), "| variance", v.get("variance"), "|", v.get("reason"))
                print("        sources", [(s.get("documentType"), s.get("amount")) for s in d.get("sources") or []])
            for g in view.get("categories") or []:
                for r in g.get("components") or []:
                    if r.get("key") in ("accessories_cost", "additional_warranty_amount", "extended_warranty_amount"):
                        print("   CHARGE", r.get("key"), "| current", r.get("current"), "| standard", r.get("standard"))


if __name__ == "__main__":
    main()
