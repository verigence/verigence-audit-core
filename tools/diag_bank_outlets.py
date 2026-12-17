"""Read-only: the outlets of the dealership whose Axis October statement missed a credit (2026-12-17).

Prints each outlet (name, code, city, status), how many Journeys and October receipts it holds,
and how many bank statements are tagged to it. The two outlets in the RCA are marked: be4f3853
(the statement's) and 211cb580 (the receipt's Journey). READ ONLY transaction.
"""
from __future__ import annotations

import os
import sys

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context

DEALER = "ef015acc-c845-4e0a-92ea-c1e82bf13f87"
MARK = {"be4f3853": "<- statement 86dcf57c", "211cb580": "<- receipt's journey aecd879e"}


def main(url: str, tenant: str) -> int:
    engine = create_engine(url, connect_args={"options": "-c statement_timeout=120000"})
    with engine.connect() as cx:
        cx.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(cx, tenant)
        rows = cx.execute(text("""
            SELECT o.*,
              (SELECT count(*) FROM auditcore.journeys j WHERE j.tenant_id = o.tenant_id AND j.outlet_id = o.outlet_id) AS journeys,
              (SELECT count(*) FROM auditcore.payments p JOIN auditcore.journeys j
                 ON j.tenant_id = p.tenant_id AND j.journey_id = p.journey_id
               WHERE j.tenant_id = o.tenant_id AND j.outlet_id = o.outlet_id
                 AND p.receipt_date BETWEEN '2026-10-01' AND '2026-10-31') AS oct_receipts,
              (SELECT count(*) FROM auditcore.p2_bank_statements s WHERE s.tenant_id = o.tenant_id
                 AND s.outlet_id = o.outlet_id AND s.status = 'ACTIVE') AS statements
            FROM auditcore.dealer_outlets o
            WHERE o.tenant_id = :t AND o.dealer_id = CAST(:d AS uuid)
            ORDER BY o.outlet_name
        """), {"t": tenant, "d": DEALER}).mappings().all()
        cols = sorted(rows[0].keys()) if rows else []
        print("dealer_outlets columns:", ", ".join(c for c in cols if c not in ("tenant_id",)))
        for r in rows:
            sid = str(r["outlet_id"])[:8]
            print(f"  {sid} name={r.get('outlet_name')!r} code={r.get('outlet_code')!r} city={r.get('city')!r} "
                  f"status={r.get('status')} created={r.get('created_at_utc')} journeys={r['journeys']} "
                  f"oct_receipts={r['oct_receipts']} active_statements={r['statements']} {MARK.get(sid, '')}")
        n = cx.execute(text("SELECT count(*) FROM auditcore.p2_bank_statements WHERE tenant_id = :t "
                            "AND dealer_id = CAST(:d AS uuid) AND status = 'ACTIVE' AND outlet_id IS NULL"),
                       {"t": tenant, "d": DEALER}).scalar()
        print(f"active statements at dealership level (no outlet): {n}")
    return 0


if __name__ == "__main__":
    target = os.environ.get("DIAG_DATABASE_URL", "")
    tenant = os.environ.get("DIAG_TENANT", "")
    if not target or not tenant:
        sys.exit("DIAG_DATABASE_URL and DIAG_TENANT are required")
    for prefix in ("postgresql://", "postgres://"):
        if target.startswith(prefix):
            target = "postgresql+psycopg://" + target[len(prefix):]
    sys.exit(main(target, tenant))
