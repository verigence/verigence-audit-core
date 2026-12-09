"""Read-only, after migration 0275 is live: the three lookups as they were (the statements kept
word for word in tests/test_same_file_lookup_functions.py) against the functions that replaced
them, on the live Project, as the application's own role. For each: do they return the same
rows, and what does each cost. Prints counts, milliseconds and MB only.

Needs the application's code and its tests (checked out in ./dev) and pip install ./dev.
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys

from sqlalchemy import create_engine, text

from audit_core import uc03_duplicate_booking_detection as dbd
from audit_core import uc03_p2_same_file as same_file
from audit_core.db import set_tenant_context

spec = importlib.util.spec_from_file_location("old", "dev/tests/test_same_file_lookup_functions.py")
old = importlib.util.module_from_spec(spec)
sys.modules["old"] = old
spec.loader.exec_module(old)


def cost(c, sql: str, params: dict) -> tuple[float, float]:
    plan = [r[0] for r in c.execute(text("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) " + sql), params).all()]
    ms = next((float(m.group(1)) for line in plan if (m := re.search(r"Execution Time: ([\d.]+)", line))), 0.0)
    pages = next((sum(int(x) for x in re.findall(r"(?:hit|read)=(\d+)", line)) for line in plan
                  if line.strip().startswith("Buffers")), 0)
    return ms, pages * 8 / 1024


def main() -> None:
    url = os.environ["DATABASE_URL"]
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            url = "postgresql+psycopg://" + url[len(prefix):]
    engine = create_engine(url)
    with engine.connect() as c:
        c.execute(text("SELECT set_config('app.platform_super_admin', 'true', false)"))
        tenant = c.execute(text("SELECT tenant_id FROM auditcore.journeys GROUP BY 1 ORDER BY count(*) DESC LIMIT 1")).scalar_one()
        print("indexes:", [tuple(r) for r in c.execute(text(
            "SELECT c.relname, i.indisvalid, round(pg_relation_size(c.oid) / 1048576.0, 1) FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname IN ('ix_extracted_fields_customer_gstin_clean', "
            "'ix_extracted_fields_dealership_gstin_holder', 'ix_invoice_review_values_seller_holder', "
            "'ix_extracted_fields_vehicle_number')")).all()])
        c.commit()
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        c.execute(text("SET LOCAL statement_timeout = '120s'"))
        c.execute(text("SET LOCAL ROLE audit_core_runtime"))
        set_tenant_context(c, tenant)
        journeys = c.execute(text(
            "SELECT journey_id FROM auditcore.journeys WHERE tenant_id = :t ORDER BY updated_at_utc DESC LIMIT 120"),
            {"t": tenant}).scalars().all()
        identities = same_file._identities(c, tenant_id=tenant, journey_ids=list(journeys))
        totals = {"customer": [0, 0, 0.0, 0.0, 0.0, 0.0, 0], "sale": [0, 0, 0.0, 0.0, 0.0, 0.0, 0]}
        for journey in journeys:
            me = identities.get(journey)
            if me is None:
                continue
            dealer = str(me.dealer_id) if me.dealer_id else None
            if not me.nameless:
                params = {"tenant_id": tenant, "journey_id": journey, "pan": ",".join(sorted(same_file._all_pans(me))) or None,
                          "aadhaar": ",".join(sorted(same_file._all_aadhaars(me))) or None, "mobile": me.mobile,
                          "gstin": me.gstin, "dealer_id": dealer}
                compare(c, totals["customer"], old._OLD_SAME_CUSTOMER_SQL, same_file._SAME_CUSTOMER_SQL, params, params)
            if me.dealer_id and (me.receipt_keys or me.chassis):
                params = {"tenant_id": tenant, "journey_id": journey, "dealer_id": dealer,
                          "receipts": sorted({key.split("|")[0] for key in me.receipt_keys}), "chassis": sorted(me.chassis)}
                compare(c, totals["sale"], old._OLD_SAME_SALE_NUMBERS_SQL, same_file._SAME_SALE_NUMBERS_SQL,
                        {**params, "tail": 8}, params)
        for name, (asked, same, old_ms, new_ms, old_mb, new_mb, rows) in totals.items():
            if asked:
                print(f"same-file {name} lookup: {asked} bookings asked, {same} with the same answer, "
                      f"{asked - same} different; rows found in all {rows}; "
                      f"before {old_ms / asked:.1f} ms and {old_mb / asked:.1f} MB a call, "
                      f"now {new_ms / asked:.1f} ms and {new_mb / asked:.2f} MB")
        every_old = "SELECT g.journey_id, g.buyer_gstin FROM (" + old._OLD_BUYER_GSTIN_SQL + ") g"
        every_new = "SELECT g.journey_id, g.buyer_gstin FROM (" + dbd._BUYER_GSTIN_SQL + ") g"
        before = sorted((str(r[0]), r[1]) for r in c.execute(text(every_old), {"tenant_id": tenant}).all())
        now = sorted((str(r[0]), r[1]) for r in c.execute(text(every_new), {"tenant_id": tenant}).all())
        invoices = c.execute(text("SELECT count(*) FROM auditcore.invoice_review_values WHERE tenant_id = :t "
                                  "AND buyer_gstin IS NOT NULL"), {"t": tenant}).scalar_one()
        print(f"customer GSTINs of the whole Project: before {len(before)}, now {len(now)}, "
              f"the same list: {before == now}; invoices with a buyer GSTIN: {invoices}")
        with_gstin = [j for j, _g in now][:40] or [str(j) for j in journeys[:40]]
        one_old = "SELECT g.buyer_gstin FROM (" + old._OLD_BUYER_GSTIN_SQL + ") g WHERE g.journey_id = :journey_id"
        one_new = "SELECT g.buyer_gstin FROM (" + dbd._BUYER_GSTIN_SQL + ") g WHERE g.journey_id = :journey_id"
        sums = [0.0, 0.0, 0.0, 0.0]
        for journey in with_gstin:
            params = {"tenant_id": tenant, "journey_id": journey}
            a, b = cost(c, one_old, params), cost(c, one_new, params)
            sums = [sums[0] + a[0], sums[1] + a[1], sums[2] + b[0], sums[3] + b[1]]
        n = len(with_gstin)
        print(f"one booking's customer GSTIN ({n} bookings): before {sums[0] / n:.1f} ms and {sums[1] / n:.1f} MB a call, "
              f"now {sums[2] / n:.1f} ms and {sums[3] / n:.2f} MB")


def compare(c, total: list, old_sql: str, new_sql: str, old_params: dict, new_params: dict) -> None:
    before = set(c.execute(text(old_sql), old_params).scalars().all())
    now = set(c.execute(text(new_sql), new_params).scalars().all())
    a, b = cost(c, old_sql, old_params), cost(c, new_sql, new_params)
    total[0] += 1
    total[1] += before == now
    total[2] += a[0]
    total[3] += b[0]
    total[4] += a[1]
    total[5] += b[1]
    total[6] += len(now)


if __name__ == "__main__":
    main()
