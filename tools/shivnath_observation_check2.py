"""Read-only, second pass of the Shivnath observation check (product owner 2026-12-14):
Shivnath's insurance dump rows (OD %), its DMS booking/delivery dump rows, and every Journey
of the Project (all dealers) with its customer names, for cross-dealer duplicates."""
from __future__ import annotations

import base64
import gzip
import json
import os
import sys

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context

TENANT = os.environ["CHECK_TENANT"]
DEALER = "f3e7147f-7d96-4198-bfa3-33459a98d670"  # Shivnath Motors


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
        out["insuranceRows"] = [dict(r) for r in c.execute(text("""
            SELECT u.period_month, u.status, r.row_no, r.policy_number, r.policy_date, r.insurer, r.insured_name, r.mobile,
                   r.vin, r.model, r.variant, r.segment, r.plan_type, r.od_years, r.od_discount_pct, r.idv,
                   r.net_od_premium, r.misp_code, r.location, r.journey_id, r.match_basis, r.raw
            FROM auditcore.p2_insurance_dump_rows r
            JOIN auditcore.p2_insurance_dumps u ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id
            WHERE r.tenant_id = :t AND r.dealer_id = CAST(:d AS uuid)
            ORDER BY u.period_month, r.row_no"""), {"t": TENANT, "d": DEALER}).mappings()]
        out["dmsRows"] = [dict(r) for r in c.execute(text("""
            SELECT DISTINCT ON (r.dump_kind, coalesce(r.dms_booking_number, r.booking_number, ''), r.customer_name, r.chassis)
                   r.dump_kind, u.uploaded_at_utc, r.outlet_label, r.event_date, r.booking_number, r.dms_booking_number,
                   r.customer_name, r.mobile, r.chassis, r.model, r.variant, r.consultant, r.journey_id, r.match_basis,
                   r.outcome
            FROM auditcore.p2_dms_dump_rows r
            JOIN auditcore.p2_dms_dumps u ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id
            WHERE r.tenant_id = :t AND r.dealer_id = CAST(:d AS uuid)
            ORDER BY r.dump_kind, coalesce(r.dms_booking_number, r.booking_number, ''), r.customer_name, r.chassis,
                     u.uploaded_at_utc DESC"""), {"t": TENANT, "d": DEALER}).mappings()]
        out["allJourneys"] = [dict(r) for r in c.execute(text("""
            SELECT j.journey_id, j.journey_reference, d.dealer_name, o.outlet_name, c.legal_name, c.display_name,
                   (SELECT array_agg(DISTINCT btrim(f.effective_value #>> '{}'))
                      FROM auditcore.journey_document_extracted_fields f
                     WHERE f.tenant_id = j.tenant_id AND f.journey_id = j.journey_id
                       AND f.field_key = 'customer_name' AND jsonb_typeof(f.effective_value) = 'string') AS read_names,
                   jp.model_name_snapshot AS model, jp.variant_name_snapshot AS variant,
                   COALESCE(bk.booking_confirm_date, bk.booking_confirmed_at_utc::date) AS booking_date,
                   bk.business_status, dl.actual_delivered_at::date AS delivery_date
            FROM auditcore.journeys j
            JOIN auditcore.dealers d ON d.tenant_id = j.tenant_id AND d.dealer_id = j.dealer_id
            LEFT JOIN auditcore.dealer_outlets o
              ON o.tenant_id = j.tenant_id AND o.dealer_id = j.dealer_id AND o.outlet_id = j.outlet_id
            LEFT JOIN auditcore.customers c ON c.tenant_id = j.tenant_id AND c.customer_id = j.customer_id
            LEFT JOIN auditcore.journey_products jp ON jp.tenant_id = j.tenant_id AND jp.journey_id = j.journey_id
            LEFT JOIN auditcore.journey_stage_states bk
              ON bk.tenant_id = j.tenant_id AND bk.journey_id = j.journey_id AND bk.stage_code = 'BOOKING'
            LEFT JOIN auditcore.deliveries dl ON dl.tenant_id = j.tenant_id AND dl.journey_id = j.journey_id
            WHERE j.tenant_id = :t"""), {"t": TENANT}).mappings()]
    blob = base64.b64encode(gzip.compress(json.dumps(out, default=str).encode())).decode()
    for i in range(0, len(blob), 60000):
        print(f"B64CHUNK {i // 60000:04d} {blob[i:i + 60000]}")
    print({k: len(v) for k, v in out.items()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
