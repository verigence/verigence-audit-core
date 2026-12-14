"""Read-only: Shivnath Motors observation summary (JBR, 22 rows) against Verigence.

Product owner 2026-12-14: "confirm if our verigence records say the same.. and do we see
any other additional excess discounts, or insurance extra OD". Reads only; writes nothing.

Out: shivnath_check.json (every Shivnath journey with its names, Excess discount rows,
price variance and tasks; the Excess discount list; the insurance dump OD-over-limit
reports for every month a Shivnath dump exists).
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import sys
from datetime import date

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_discount_variance import discount_variance_report
from audit_core.uc03_p2_insurance_dumps import build_insurance_report

TENANT = os.environ["CHECK_TENANT"]

JOURNEYS_SQL = """
    SELECT j.journey_id, j.journey_reference, j.dealer_id, j.outlet_id, o.outlet_name,
           j.created_by_display_name AS pc_name, j.created_at_utc,
           c.legal_name, c.display_name,
           (SELECT array_agg(DISTINCT btrim(f.effective_value #>> '{}'))
              FROM auditcore.journey_document_extracted_fields f
             WHERE f.tenant_id = j.tenant_id AND f.journey_id = j.journey_id
               AND f.field_key = 'customer_name' AND jsonb_typeof(f.effective_value) = 'string') AS read_names,
           COALESCE(bk.booking_confirm_date, bk.booking_confirmed_at_utc::date) AS booking_date,
           bk.business_status AS booking_status, bk.closure_disposition,
           dl.actual_delivered_at::date AS delivery_date,
           jp.model_name_snapshot AS model, jp.variant_name_snapshot AS variant,
           jc.deal_type, jc.insurance_type, jc.insurance_decided_by,
           r.discount_variance, r.price_variance,
           r.price_variance_fact_version IS NOT DISTINCT FROM r.fact_version AS variance_current
    FROM auditcore.journeys j
    LEFT JOIN auditcore.customers c ON c.tenant_id = j.tenant_id AND c.customer_id = j.customer_id
    LEFT JOIN auditcore.dealer_outlets o
      ON o.tenant_id = j.tenant_id AND o.dealer_id = j.dealer_id AND o.outlet_id = j.outlet_id
    LEFT JOIN auditcore.journey_products jp ON jp.tenant_id = j.tenant_id AND jp.journey_id = j.journey_id
    LEFT JOIN auditcore.journey_classifications jc ON jc.tenant_id = j.tenant_id AND jc.journey_id = j.journey_id
    LEFT JOIN auditcore.journey_stage_states bk
      ON bk.tenant_id = j.tenant_id AND bk.journey_id = j.journey_id AND bk.stage_code = 'BOOKING'
    LEFT JOIN auditcore.deliveries dl ON dl.tenant_id = j.tenant_id AND dl.journey_id = j.journey_id
    LEFT JOIN auditcore.p2_journey_runtime r ON r.tenant_id = j.tenant_id AND r.journey_id = j.journey_id
    WHERE j.tenant_id = :t AND j.dealer_id = CAST(:d AS uuid)
"""

TASKS_SQL = """
    SELECT journey_id, task_type, category, source_type, source_code, title, task_status, severity,
           created_at_utc
    FROM auditcore.p2_tasks WHERE tenant_id = :t AND journey_id = ANY(CAST(:ids AS uuid[]))
    ORDER BY created_at_utc
"""


def main() -> int:
    url = os.environ.get("DATABASE_URL", "")
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            url = "postgresql+psycopg://" + url[len(prefix):]
    engine = create_engine(url, connect_args={"options": "-c statement_timeout=120000"})
    out: dict = {}
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, TENANT)
        dealers = [dict(r) for r in c.execute(text(
            "SELECT dealer_id, dealer_name FROM auditcore.dealers WHERE tenant_id = :t"), {"t": TENANT}).mappings()]
        out["dealers"] = dealers
        shiv = [d for d in dealers if "shivnath" in str(d["dealer_name"]).lower()]
        if len(shiv) != 1:
            print(f"::error::Shivnath dealers found: {shiv}")
            out["error"] = "dealer"
            json.dump(out, open("shivnath_check.json", "w"), default=str, indent=1)
            return 1
        did = str(shiv[0]["dealer_id"])
        out["dealer"] = shiv[0]
        journeys = [dict(r) for r in c.execute(text(JOURNEYS_SQL), {"t": TENANT, "d": did}).mappings()]
        ids = [str(j["journey_id"]) for j in journeys]
        tasks = [dict(r) for r in c.execute(text(TASKS_SQL), {"t": TENANT, "ids": ids}).mappings()] if ids else []
        by_j: dict[str, list] = {}
        for t in tasks:
            by_j.setdefault(str(t["journey_id"]), []).append(t)
        for j in journeys:
            j["tasks"] = by_j.get(str(j["journey_id"]), [])
        out["journeys"] = journeys
        out["excess"] = discount_variance_report(c, tenant_id=TENANT, dealer_id=shiv[0]["dealer_id"], limit=5000)
        dumps = [dict(r) for r in c.execute(text("""
            SELECT dump_id, dealer_id, period_month, status, file_name, row_count, duplicate_count, matched_count,
                   uploaded_at_utc FROM auditcore.p2_insurance_dumps WHERE tenant_id = :t ORDER BY period_month"""),
            {"t": TENANT}).mappings()]
        out["insuranceDumps"] = dumps
        months = sorted({d["period_month"] for d in dumps if str(d["dealer_id"]) == did and d["status"] == "ACTIVE"})
        out["insurance"] = {}
        for m in months:
            first = m if isinstance(m, date) else date.fromisoformat(str(m)[:10])
            out["insurance"][first.isoformat()] = build_insurance_report(
                c, tenant_id=TENANT, dealers=[{"dealerId": did, "dealerName": shiv[0]["dealer_name"]}], first=first)
        out["gridRows"] = [dict(r) for r in c.execute(text(
            "SELECT period_month, dealer_id, limit_kind, segment, tenure, model, pct FROM auditcore.p2_od_discount_limits "
            "WHERE tenant_id = :t ORDER BY period_month, limit_kind DESC, segment, tenure, model"), {"t": TENANT}).mappings()]
    json.dump(out, open("shivnath_check.json", "w"), default=str, indent=1)
    blob = base64.b64encode(gzip.compress(json.dumps(out, default=str).encode())).decode()
    for i in range(0, len(blob), 60000):
        print(f"B64CHUNK {i // 60000:04d} {blob[i:i + 60000]}")
    ex = out["excess"]
    print(f"dealer {out['dealer']}; journeys {len(out['journeys'])}; tasks {len(tasks)}; "
          f"excess rows {len(ex['items'])} counts {ex['counts']} pending {ex['notYetCalculated']}; "
          f"insurance months {list(out['insurance'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
