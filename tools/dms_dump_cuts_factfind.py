"""Read-only: how many customers (by mobile) hold DMS bookings at more than one dealership, and
how those bookings ended; and customers with several bookings at one dealership. Counts and
dealership names only; no mobile, name or booking number is printed. Never writes."""
from __future__ import annotations

import json
import os
from collections import Counter, defaultdict

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context

engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})

SQL = """
    WITH latest AS (
      SELECT DISTINCT ON (r.dealer_id, upper(btrim(r.booking_number)))
             r.dealer_id, right(regexp_replace(coalesce(r.mobile, ''), '[^0-9]', '', 'g'), 10) AS mobile,
             upper(btrim(coalesce(r.raw ->> 'BOOKING STAGE', ''))) AS stage,
             upper(btrim(coalesce(r.raw ->> 'PRODUCT FAMILY', ''))) AS family,
             upper(btrim(coalesce(r.raw ->> 'PURCHASE TYPE', ''))) AS purchase, r.event_date
      FROM auditcore.p2_dms_dump_rows r
      JOIN auditcore.p2_dms_dumps u ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id AND u.status = 'ACTIVE'
      WHERE r.tenant_id = :t AND r.dump_kind = 'BOOKING' AND btrim(coalesce(r.booking_number, '')) <> ''
        AND r.event_date >= DATE '2026-11-01'
      ORDER BY r.dealer_id, upper(btrim(r.booking_number)), u.business_date DESC, u.uploaded_at_utc DESC, r.row_no)
    SELECT d.dealer_name, l.mobile, l.stage, l.family, l.purchase, l.event_date
    FROM latest l JOIN auditcore.dealers d ON d.tenant_id = :t AND d.dealer_id = l.dealer_id
    WHERE length(l.mobile) = 10
"""


def j(label, value):
    print(f"## {label} = " + json.dumps(value, default=str, sort_keys=True), flush=True)


with engine.connect() as c:
    tenants = c.execute(text("SELECT p.tenant_id, p.project_name FROM auditcore.projects p ORDER BY p.project_name")).all()

for tenant_id, name in tenants:
    with engine.connect() as c:
        set_tenant_context(c, tenant_id)
        rows = [dict(r._mapping) for r in c.execute(text(SQL), {"t": tenant_id})]
        if not rows:
            continue
        print(f"\n===== {name}", flush=True)
        by_mobile = defaultdict(list)
        for r in rows:
            by_mobile[r["mobile"]].append(r)
        by_mobile = {m: v for m, v in by_mobile.items() if len(v) <= 8}  # a number on many bookings is a desk phone, not a customer
        j("bookings since 1 Nov with a mobile, customers", (sum(len(v) for v in by_mobile.values()), len(by_mobile)))
        cross = {m: v for m, v in by_mobile.items() if len({r["dealer_name"] for r in v}) > 1}
        pairs, ended, same_family, gap = Counter(), Counter(), 0, Counter()
        won = Counter()
        for v in cross.values():
            dealers = sorted({r["dealer_name"] for r in v})
            pairs[" + ".join(dealers)] += 1
            invoiced = {r["dealer_name"] for r in v if r["stage"] == "INVOICED"}
            ended["invoiced at one" if len(invoiced) == 1 else "invoiced at more than one" if invoiced else "none invoiced yet"] += 1
            for dealer in invoiced:
                won[dealer] += 1
            if len({r["family"] for r in v}) < len(v):
                same_family += 1
            days = abs((max(r["event_date"] for r in v) - min(r["event_date"] for r in v)).days)
            gap["same day" if days == 0 else "within 7 days" if days <= 7 else "8 days or more"] += 1
        j("customers booked at more than one dealership", {"customers": len(cross), "bookings": sum(len(v) for v in cross.values()),
          "pairs": pairs, "ended": ended, "invoicedAt": won, "sameModelFamily": same_family, "daysBetweenBookings": gap,
          "cancelling": sum(1 for v in cross.values() for r in v if r["stage"].startswith("CANCEL"))})
        multi = defaultdict(Counter)
        for v in by_mobile.values():
            per = Counter(r["dealer_name"] for r in v)
            for dealer, n in per.items():
                if n > 1:
                    multi[dealer]["customers"] += 1
                    multi[dealer]["bookings"] += n
                    multi[dealer]["invoiced"] += sum(1 for r in v if r["dealer_name"] == dealer and r["stage"] == "INVOICED")
                    multi[dealer]["additionalBuy"] += sum(1 for r in v if r["dealer_name"] == dealer and r["purchase"] == "ADDITIONAL BUY")
        j("customers with more than one booking at the same dealership", multi)
print("done", flush=True)
