"""Read-only: the figures a dealer principal's monthly review rests on, for the Project and for each
dealership on its own, for one month and the month before, as the Dealer principal reports build
them. Figures and dealership / outlet / model / insurer / item / district / PIN-code names only:
consultants, agents, customers, vehicles and file references are left out. Never writes."""
from __future__ import annotations

import gzip
import json
import os
import re
from datetime import UTC, date, datetime

from sqlalchemy import create_engine, text

from audit_core import uc03_p2_principal_insights as principal
from audit_core.db import set_tenant_context

engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})

MONTH = (date(2026, 11, 1), date(2026, 11, 30))
BEFORE = (date(2026, 10, 1), date(2026, 10, 31))
DROP = {"consultants", "outsideAgents", "vehicles", "oldest", "journeys", "journeyId", "reference", "consultant",
        "agent", "names", "notes", "how", "scope", "key", "code", "codes", "pins", "map", "kycMap", "districts", "drill"}
IDENT = re.compile(r"\d{6,}|\b[A-HJ-NPR-Z0-9]{17}\b")
REPORTS = ("deliveries", "products", "addons", "insurance", "accessories", "discount", "stock", "buyers")


def clean(value):
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items() if k not in DROP}
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, str) and IDENT.search(value):
        return None
    return value


def people(rows):
    out = []
    for r in rows:
        row = {}
        for k, v in r.items():
            if k in ("consultant", "key", "label", "names", "dealer", "parent"):
                continue
            if isinstance(v, dict):
                row[k] = {a: b for a, b in v.items() if not isinstance(b, (dict, list, str))}
            elif not isinstance(v, (list, str)):
                row[k] = v
        out.append(row)
    return out


def places(rows, limit):
    """District or PIN rows: the place, how many, and the share invoiced."""
    return [{k: v for k, v in r.items() if k not in ("key", "byDealer", "outlets") and not isinstance(v, (dict, list))}
            for r in rows[:limit]]


def j(label, value):
    print(f"## {label} = " + json.dumps(value, default=str, sort_keys=True, separators=(",", ":")), flush=True)


def thin(ring, cap=160):
    step = max(1, len(ring) // cap)
    pts = [[round(x, 3), round(y, 3)] for x, y in (p[:2] for p in ring[::step])]
    if pts and pts[0] != pts[-1]:
        pts.append(pts[0])
    return pts


with engine.connect() as c:
    tenants = c.execute(text("SELECT p.tenant_id, p.project_name FROM auditcore.projects p ORDER BY p.project_name")).all()
    for row in c.execute(text("SELECT boundary_key, content_gzip FROM auditcore.geo_boundary_master WHERE boundary_type = 'DISTRICT'")):
        doc = json.loads(gzip.decompress(bytes(row.content_gzip)))
        shapes = []
        for f in doc.get("features", []):
            g = f.get("geometry") or {}
            polys = g.get("coordinates", []) if g.get("type") == "MultiPolygon" else [g.get("coordinates", [])]
            rings = [thin(poly[0]) for poly in polys if poly and len(poly[0]) >= 12]
            shapes.append({"props": {k: v for k, v in (f.get("properties") or {}).items() if isinstance(v, (str, int, float))},
                           "rings": rings})
        j(f"district outlines {row.boundary_key}", shapes)

now = datetime.now(UTC)
for tenant_id, name in tenants:
    with engine.connect() as c:
        set_tenant_context(c, tenant_id)
        n = c.execute(text("SELECT count(*) FROM auditcore.journeys WHERE tenant_id=:t"), {"t": tenant_id}).scalar_one()
        if n < 200:
            continue
        print(f"\n===== {name}", flush=True)

        def build(report, dealer_id, period, connection=c, tenant=tenant_id):
            return principal.build_report(connection, tenant_id=tenant, report=report, actor_id="verify", admin=True,
                                          now=now, dealer_id=dealer_id, first=period[0], last=period[1])

        first = build("deliveries", None, MONTH)
        scopes = [(None, "network")] + [(d["dealerId"], d["dealer"]) for d in first["scope"]["dealers"]]
        j("month", {"first": MONTH[0], "last": MONTH[1], "asOf": now.isoformat()})
        for dealer_id, label in scopes:
            for report in REPORTS:
                body = build(report, dealer_id, MONTH)
                if report in ("insurance", "addons", "accessories"):
                    j(f"{label} | {report} people", people(body.get("consultants") or []))
                if report == "insurance":
                    agents = body.get("outsideAgents") or []
                    named = sorted((a["policies"] for a in agents if a.get("key") != "none"), reverse=True)
                    j(f"{label} | insurance agents", {
                        "noAgent": next((a["policies"] for a in agents if a.get("key") == "none"), 0),
                        "namedAgents": len(named), "namedPolicies": sum(named), "top5": sum(named[:5]), "largest": named[:5]})
                if report == "accessories":
                    drill = body.get("drill") or {}
                    body["drillModels"] = [{"label": g["label"], "deliveries": g["deliveries"], "value": g["value"],
                                            "items": [{"label": i["label"], "fitPercent": i["fitPercent"], "perUnit": i["perUnit"]}
                                                      for i in g["items"][:6]]} for g in (drill.get("models") or [])[:8]]
                j(f"{label} | {report}", clean(body))
                before = build(report, dealer_id, BEFORE)
                j(f"{label} | {report} | before", clean(before.get("network")))
            body = build("consultants", dealer_id, MONTH)
            j(f"{label} | consultants", {"basis": body.get("basis"), "network": clean(body.get("network")),
                                          "people": people(body.get("consultants") or [])})
            reach = build("outreach", dealer_id, MONTH)
            d = reach.get("deliveries") or {}
            j(f"{label} | presence", {
                "bookings": {"basis": reach.get("basis"), "districts": places(reach.get("districts") or [], 30),
                             "pins": places(reach.get("pins") or [], 15),
                             "sources": places(reach.get("sources") or [], 12), "enquiryTypes": places(reach.get("enquiryTypes") or [], 6),
                             "purchaseTypes": places(reach.get("purchaseTypes") or [], 6)},
                "deliveries": {"basis": d.get("basis"),
                               "kyc": {k: v for k, v in (d.get("kycMap") or {}).items() if not isinstance(v, (list, dict))},
                               "districts": places((d.get("kycMap") or {}).get("districts") or [], 30),
                               "pins": places((d.get("kycMap") or {}).get("pins") or [], 15),
                               "dmsDistricts": places(d.get("districts") or [], 30)}})
        j("open DMS bookings by age (dealership, model family, days since booking band, bookings)", [
            (r.dealer_name, r.family, r.band, r.n) for r in c.execute(text("""
            WITH latest AS (
              SELECT DISTINCT ON (r.dealer_id, upper(btrim(r.booking_number)))
                     r.dealer_id, r.event_date, u.business_date,
                     upper(btrim(coalesce(r.raw ->> 'BOOKING STAGE', ''))) AS stage,
                     upper(btrim(coalesce(r.raw ->> 'PRODUCT FAMILY', ''))) AS family
              FROM auditcore.p2_dms_dump_rows r
              JOIN auditcore.p2_dms_dumps u ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id AND u.status = 'ACTIVE'
              WHERE r.tenant_id = :t AND r.dump_kind = 'BOOKING' AND btrim(coalesce(r.booking_number, '')) <> ''
              ORDER BY r.dealer_id, upper(btrim(r.booking_number)), u.business_date DESC, u.uploaded_at_utc DESC, r.row_no)
            SELECT d.dealer_name, l.family,
                   CASE WHEN l.business_date - l.event_date <= 15 THEN '0-15'
                        WHEN l.business_date - l.event_date <= 30 THEN '16-30'
                        WHEN l.business_date - l.event_date <= 45 THEN '31-45' ELSE '46+' END AS band, count(*) AS n
            FROM latest l JOIN auditcore.dealers d ON d.tenant_id = :t AND d.dealer_id = l.dealer_id
            WHERE l.stage IN ('BOOKED', 'ALLOTED') AND l.event_date IS NOT NULL GROUP BY 1, 2, 3 ORDER BY 1, 2, 3"""), {"t": tenant_id})])
print("done", flush=True)
