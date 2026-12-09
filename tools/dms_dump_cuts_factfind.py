"""Read-only: like-for-like cuts of the DMS booking dump (stage by booking month, enquiry type,
purchase type, order bank by model family, how bookings spread over consultants and managers,
tehsil reach) and Utkal's delivery checklist by location. Counts, dealership / outlet / model
family names only; consultants and managers are counted, never named. Never writes."""
from __future__ import annotations

import json
import os
import statistics
from collections import defaultdict

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context

engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})

KEY = ("coalesce(nullif(upper(btrim(r.booking_number)), ''), nullif(upper(btrim(r.chassis)), ''), "
       "CAST(r.dump_id AS text) || '-' || CAST(r.row_no AS text))")
LATEST = f"""
    WITH latest AS (
      SELECT DISTINCT ON (r.dealer_id, r.dump_kind, {KEY})
             r.dealer_id, r.dump_kind, r.raw, r.event_date, r.journey_id,
             to_char(date_trunc('month', r.event_date), 'YYYY-MM') AS month,
             upper(btrim(coalesce(r.raw ->> 'BOOKING STAGE', ''))) AS stage
      FROM auditcore.p2_dms_dump_rows r
      JOIN auditcore.p2_dms_dumps u ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id AND u.status = 'ACTIVE'
      WHERE r.tenant_id = :t
      ORDER BY r.dealer_id, r.dump_kind, {KEY}, u.business_date DESC, u.uploaded_at_utc DESC, r.row_no)
"""
FROM = "FROM latest l JOIN auditcore.dealers d ON d.tenant_id = :t AND d.dealer_id = l.dealer_id"
INV = "count(*) FILTER (WHERE l.stage = 'INVOICED')"


def j(label, value):
    print(f"## {label}: " + json.dumps(value, default=str, sort_keys=True), flush=True)


def rows(c, sql, **p):
    return [dict(r._mapping) for r in c.execute(text(sql), p)]


def cut(c, t, field, where="l.month = '2026-11'"):
    return [(r["dealer_name"], r["v"], r["n"], r["inv"]) for r in rows(c, LATEST + f"""
        SELECT d.dealer_name, upper(btrim(coalesce(l.raw ->> '{field}', ''))) AS v, count(*) AS n, {INV} AS inv
        {FROM} WHERE l.dump_kind = 'BOOKING' AND {where} GROUP BY 1, 2 ORDER BY 1, 3 DESC""", t=t)]


def spread(per: list[tuple[int, int]]) -> dict:
    """How bookings spread over people: per = (bookings, invoiced) for each person."""
    per = sorted(per, reverse=True)
    n = len(per)
    total = sum(b for b, _ in per) or 1
    top = per[: max(1, round(n * 0.2))]
    low = per[n // 2:]
    return {"people": n, "bookings": total, "median": statistics.median([b for b, _ in per]) if per else 0,
            "max": per[0][0] if per else 0, "top20pctShare": round(100 * sum(b for b, _ in top) / total, 1),
            "top20pctInvoiced": round(100 * sum(i for _, i in top) / (sum(b for b, _ in top) or 1), 1),
            "bottomHalfShare": round(100 * sum(b for b, _ in low) / total, 1),
            "bottomHalfInvoiced": round(100 * sum(i for _, i in low) / (sum(b for b, _ in low) or 1), 1),
            "with1or2": sum(1 for b, _ in per if b <= 2)}


with engine.connect() as c:
    tenants = c.execute(text("SELECT p.tenant_id, p.project_name FROM auditcore.projects p ORDER BY p.project_name")).all()

for tenant_id, name in tenants:
    with engine.connect() as c:
        set_tenant_context(c, tenant_id)
        n = c.execute(text("SELECT count(*) FROM auditcore.p2_dms_dump_rows WHERE tenant_id = :t"), {"t": tenant_id}).scalar_one()
        if not n:
            continue
        print(f"\n===== {name}", flush=True)
        t = tenant_id
        j("booking stage by dealership and booking month", [(r["dealer_name"], r["month"], r["stage"], r["n"]) for r in rows(c, LATEST + f"""
            SELECT d.dealer_name, l.month, l.stage, count(*) AS n {FROM}
            WHERE l.dump_kind = 'BOOKING' GROUP BY 1, 2, 3 ORDER BY 1, 2, 4 DESC""", t=t)])
        for field in ("ENQUIRY TYPE", "ENQUIRY SOURCE", "PURCHASE TYPE", "FINANCE ARRANGED BY", "DEALER LOCATION"):
            j(f"November bookings by {field} (dealership, value, bookings, invoiced)", cut(c, t, field))
        fam = rows(c, LATEST + f"""
            SELECT d.dealer_name, upper(btrim(coalesce(l.raw ->> 'PRODUCT FAMILY', ''))) AS family,
                   count(*) FILTER (WHERE l.stage IN ('BOOKED', 'ALLOTED')) AS open, {INV} AS invoiced,
                   count(*) FILTER (WHERE l.stage = 'INVOICED' AND l.month = '2026-11') AS invoiced_of_nov_bookings,
                   count(*) FILTER (WHERE l.month = '2026-11') AS nov_bookings,
                   count(*) FILTER (WHERE l.stage LIKE 'CANCEL%') AS cancelling
            {FROM} WHERE l.dump_kind = 'BOOKING' GROUP BY 1, 2 ORDER BY 1, 3 DESC""", t=t)
        j("order bank by model family (dealership, family, open, invoiced, Nov bookings, of them invoiced, cancelling)",
          [(r["dealer_name"], r["family"], r["open"], r["invoiced"], r["nov_bookings"], r["invoiced_of_nov_bookings"], r["cancelling"]) for r in fam])
        for who, field in (("consultants", "SALES CONSULTANT"), ("managers", "SALES MANAGER")):
            per = defaultdict(list)
            for r in rows(c, LATEST + f"""
                    SELECT d.dealer_name, upper(btrim(coalesce(l.raw ->> '{field}', ''))) AS who, count(*) AS n, {INV} AS inv
                    {FROM} WHERE l.dump_kind = 'BOOKING' AND l.month = '2026-11' GROUP BY 1, 2""", t=t):
                if r["who"]:
                    per[r["dealer_name"]].append((r["n"], r["inv"]))
            j(f"November bookings spread over {who}", {dealer: spread(v) for dealer, v in per.items()})
            if who == "managers":
                j("November bookings per manager team (bookings, invoiced %), largest first, no names",
                  {dealer: [(b, round(100 * i / b, 1)) for b, i in sorted(v, reverse=True)] for dealer, v in per.items()})
        j("tehsil reach of November bookings", rows(c, LATEST + f"""
            SELECT dealer_name, count(*) AS tehsils, sum(n) AS bookings,
                   sum(n) FILTER (WHERE rk <= 10) AS in_top10_tehsils, count(*) FILTER (WHERE n = 1) AS tehsils_with_one
            FROM (SELECT d.dealer_name, upper(btrim(l.raw ->> 'CUSTOMER TEHSIL')) AS tehsil, count(*) AS n,
                         row_number() OVER (PARTITION BY d.dealer_name ORDER BY count(*) DESC) AS rk
                  {FROM} WHERE l.dump_kind = 'BOOKING' AND l.month = '2026-11' AND btrim(coalesce(l.raw ->> 'CUSTOMER TEHSIL', '')) <> ''
                  GROUP BY 1, 2) x GROUP BY 1 ORDER BY 1""", t=t))
        j("districts where more than one dealership booked in November (district, bookings by dealership)", [
            (r["district"], r["by_dealer"]) for r in rows(c, LATEST + f"""
            SELECT district, jsonb_object_agg(dealer_name, n) AS by_dealer, sum(n) AS total
            FROM (SELECT upper(btrim(l.raw ->> 'CUSTOMER DISTRICT')) AS district, d.dealer_name, count(*) AS n
                  {FROM} WHERE l.dump_kind = 'BOOKING' AND l.month = '2026-11' AND btrim(coalesce(l.raw ->> 'CUSTOMER DISTRICT', '')) <> ''
                  GROUP BY 1, 2) x GROUP BY 1 HAVING count(*) > 1 ORDER BY 3 DESC LIMIT 14""", t=t)])
        j("delivery checklist by location (Utkal's register: location, deliveries, google rating yes, delight mail yes, docket signed yes)", [
            (r["loc"], r["n"], r["g"], r["m"], r["s"]) for r in rows(c, LATEST + f"""
            SELECT upper(btrim(coalesce(l.raw ->> 'LOCATION', ''))) AS loc, count(*) AS n,
                   count(*) FILTER (WHERE upper(btrim(l.raw ->> 'GOOGLE RATINGS')) = 'YES') AS g,
                   count(*) FILTER (WHERE upper(btrim(l.raw ->> 'DELIGHT MAIL')) = 'YES') AS m,
                   count(*) FILTER (WHERE upper(btrim(l.raw ->> 'DOCKET SIGN')) = 'YES') AS s
            {FROM} WHERE l.dump_kind = 'DELIVERY' AND l.raw ? 'GOOGLE RATINGS' GROUP BY 1 ORDER BY 2 DESC""", t=t)])
print("done", flush=True)
