"""Read-only: builds every Dealer principal report (uc03_p2_principal_insights) for each Project
with deliveries, as an administrator reads it, and prints headline figures to check against the
Journeys. Counts, dealership / outlet / model names only; no customer or staff names. Never writes."""
from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime

from sqlalchemy import create_engine, text

from audit_core import uc03_p2_principal_insights as principal
from audit_core.db import set_tenant_context

engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})


def j(label, value):
    print(f"## {label}: " + json.dumps(value, default=str, sort_keys=True), flush=True)


def head(report, b):
    if report == "deliveries":
        return {"basis": b["basis"], "network": b["network"], "months": b["months"],
                "dealers": [(r["label"], r["deliveries"], r["inscope"], r["outscope"], r["openBookings"]) for r in b["dealers"]],
                "models": [(r["label"], r["deliveries"], r["openBookings"]) for r in b["models"][:8]],
                "customerTypes": b["customerTypes"], "bands": b["daysToDeliverBands"]}
    if report == "products":
        return {"basis": b["basis"], "perDelivery": b["network"]["perDelivery"],
                "network": {k: (c["count"], c["percent"], c["perDelivery"]) for k, c in b["network"]["products"].items()},
                "dealers": [(r["label"], r["deals"], r["perDelivery"], {k: c["percent"] for k, c in r["products"].items()}) for r in b["dealers"]],
                "channels": [(c["label"], c["deals"]) for c in b["insuranceChannels"]]}
    if report == "discount":
        def side(s):
            return (s["deliveries"], s["perCar"], s["givenPercent"], s["excess"], s["excessDeals"], s["excessPerCar"])
        return {"basis": b["basis"], "network": {k: side(b["network"][k]) for k in ("inscope", "outscope", "all")},
                "gap": b["network"]["perCarGap"],
                "models": [(r["label"], side(r["inscope"]), side(r["outscope"]), r["perCarGap"]) for r in b["models"][:12]],
                "dealers": [(r["label"], side(r["inscope"]), side(r["outscope"]), r["perCarGap"]) for r in b["dealers"]],
                "ageBands": [(x["band"], x["deliveries"], x["perCar"], x["excessPerCar"]) for x in b["ageBands"]],
                "byDiscount": [(k["label"], k["inscope"], k["outscope"]) for k in b["byDiscount"]]}
    if report == "insurance":
        n = b["network"]
        return {"basis": b["basis"], "network": n, "statementCheck": b["statementCheck"],
                "dealers": [(r["label"], r["deals"], r["inhousePercent"], r["expectedPercent"], r["gapPolicies"], r["lostPremium"]) for r in b["dealers"]],
                "outlets worst gap": sorted(((r["label"], r["deals"], r["inhousePercent"], r["expectedPercent"], r["gapPolicies"]) for r in b["outlets"]), key=lambda x: x[4])[:5],
                "models": [(r["label"], r["deals"], r["inhousePercent"], r["inhouseRate"], r["outsideRate"]) for r in b["models"][:8]],
                "customerTypes": [(r["label"], r["deals"], r["inhousePercent"]) for r in b["customerTypes"]],
                "priceBands": [(r["label"], r["deals"], r["inhousePercent"]) for r in b["priceBands"]],
                "months": [(r["label"], r["deals"], r["inhousePercent"]) for r in b["months"]],
                "consultants": len(b["consultants"]), "districts": len(b["districts"]),
                "insurers": [(i["insurer"], i["inhouse"], i["outside"]) for i in b["insurers"][:8]],
                "covers": [(c["cover"], c["inhousePercent"], c["outsidePercent"]) for c in b["covers"][:6]]}
    if report == "accessories":
        return {"basis": b["basis"], "network": b["network"], "valueBands": b["valueBands"], "discount": b["discount"],
                "invoices": b["invoices"],
                "dealers": [(r["label"], r["deals"], r["attachPercent"], r["perDelivery"], r["expectedPerDelivery"], r["gap"]) for r in b["dealers"]],
                "outlets worst gap": sorted(((r["label"], r["deals"], r["perDelivery"], r["expectedPerDelivery"], r["gap"]) for r in b["outlets"]), key=lambda x: x[4])[:5],
                "models": [(r["label"], r["deals"], r["attachPercent"], r["perDelivery"], r["percentOfPrice"]) for r in b["models"][:8]],
                "consultants": len(b["consultants"]), "items": (b["items"]["journeysWithInvoice"], b["items"]["itemsSeen"], len(b["items"]["items"]))}
    if report == "buyers":
        return {"basis": b["basis"], "network": {k: v for k, v in b["network"].items() if k != "topModels"},
                "groups": [(g["group"], g["deliveries"], g["sharePercent"], g["commercialPercent"], g["typicalExShowroom"], g["financedPercent"],
                            g["inhouseInsurancePercent"], g["accessoriesPerDelivery"], g["discountPerCar"], g["topModels"][:3]) for g in b["groups"]],
                "models": [(r["label"], r["deliveries"], r["typicalAge"], r["under36Percent"], r["over45Percent"], r["femalePercent"]) for r in b["models"][:10]],
                "dealers": [(r["label"], r["deliveries"], r["typicalAge"], r["bands"]) for r in b["dealers"]],
                "genders": [(g["gender"], g["deliveries"], g["typicalAge"], g["commercialPercent"], g["typicalExShowroom"], g["accessoriesPerDelivery"], g["topModels"][:3]) for g in b["genders"]]}
    if report == "consultants":
        rows = b["consultants"]
        return {"basis": b["basis"], "network": {k: v for k, v in b["network"].items() if k != "products"},
                "listed": len(rows), "deliveriesListed": sum(r["deliveries"] for r in rows),
                "top (dealer, deliveries, perCar, index, excess, accessories, charged)": [
                    (r["dealer"], r["deliveries"], r["perCar"], r["index"], r["excess"], r["accessoriesPerDelivery"],
                     r["chargedPerDelivery"]) for r in rows[:10]],
                "indexRange": (min((r["index"] for r in rows if r["index"] is not None), default=None),
                               max((r["index"] for r in rows if r["index"] is not None), default=None))}
    if report == "stock":
        def blk(x):
            return (x["measured"], x["averageAge"], x["typicalAge"], x["old"], x["oldPercent"], x["veryOld"], x["oldPerCar"], x["freshPerCar"])
        return {"basis": b["basis"], "network": blk(b["network"]), "bands": b["network"]["bands"],
                "dealers": [(r["label"], blk(r)) for r in b["dealers"]],
                "models": [(r["label"], blk(r)) for r in b["models"][:10]],
                "discountByAge": [(x["band"], x["deliveries"], x["perCar"]) for x in b["discountByAge"]],
                "madeMonths": b["madeMonths"], "oldest": len(b["oldest"]),
                "oldestAges": [o["ageDays"] for o in b["oldest"][:8]]}
    if report == "outreach":
        return {"basis": b["basis"], "districts": [(r["label"], r["bookings"], r["invoiced"], r["byDealer"]) for r in b["districts"][:10]],
                "pins": len(b["pins"]), "topPins": [(r["label"], r["district"], r["bookings"]) for r in b["pins"][:6]],
                "sources": [(r["label"], r["bookings"], r["invoicedPercent"]) for r in b["sources"]],
                "enquiryTypes": [(r["label"], r["bookings"]) for r in b["enquiryTypes"]],
                "purchaseTypes": [(r["label"], r["bookings"]) for r in b["purchaseTypes"]],
                "financeBy": [(r["label"], r["bookings"]) for r in b["financeBy"]],
                "fuels": [(r["label"], r["bookings"]) for r in b["fuels"]],
                "kycMap": {"cells": len(b["kycMap"]["cells"]), "placed": b["kycMap"]["placed"], "noFile": b["kycMap"]["noFile"],
                           "noPin": b["kycMap"]["noPin"], "offMap": b["kycMap"]["offMap"],
                           "bookingsInCells": sum(c["journeys"] for c in b["kycMap"]["cells"])},
                "dmsBookingsInCells": sum(c["journeys"] for c in b["map"]["cells"]),
                "map": {"cells": len(b["map"]["cells"]), "offMap": b["map"]["offMap"], "outlets": len(b["map"]["outlets"]),
                        "outletsWithPin": sum(1 for o in b["map"]["outlets"] if o["pin"]),
                        "boundaries": [x["key"] for x in b["map"]["boundaries"]]}}
    growth, territory = b.get("growth"), b.get("territory")
    return {"growth": None if not growth else {
                "through": growth["through"],
                "segments": [(g["segment"], g["ytd"], g["recent"], g["marketYoyPercent"], g["homeYoyPercent"], g["sharePoints"],
                              [(m["maker"], m["units"], m["yoyPercent"], m["sharePercent"], m["sharePoints"]) for m in g["makers"]],
                              g["electric"]) for g in growth["segments"]],
                "dealers": [(d["dealer"], d["months"], d["units"], d["verigence"], d["register"], d["measured"],
                             d["sharePercent"], d["changes"], d["monthToDate"], d["segments"])
                            for d in [*growth["dealers"], *([growth["all"]] if growth["all"] else [])]]},
            "territory": None if not territory else {
                "month": territory["month"], "coverage": territory["coverage"], "state": territory["state"],
                "districts": [(d["district"], d["pv"]["home"], d["pv"]["sharePercent"], d["pv"]["sharePoints"],
                               d["cv"]["home"], d["cv"]["sharePercent"], d["cv"]["sharePoints"], d["monthHome"],
                               d["deliveries"], d["shareOfHomePercent"], [(x["dealer"], x["deliveries"]) for x in d["dealers"]])
                              for d in territory["districts"]]},
            "basis": b["basis"], "months": b["months"], "home": b["home"], "dealers": b["dealers"],
            "state": [(x["segment"], x["home"], x["dealerships"], x["dealershipsSharePercent"],
                       [(r["dealer"], r["units"][-2:], r["sharePercent"][-2:]) for r in x["dealers"]])
                      for x in (b["state"] or {}).get("segments", [])],
            "industry": [(i["segment"], i["total"], [(m["maker"], m["units"]) for m in i["makers"][:4]]) for i in b["industry"]]}


with engine.connect() as c:
    tenants = c.execute(text("SELECT p.tenant_id, p.project_name FROM auditcore.projects p ORDER BY p.project_name")).all()
now = datetime.now(UTC)
for tenant_id, name in tenants:
    with engine.connect() as c:
        set_tenant_context(c, tenant_id)
        n = c.execute(text("SELECT count(*) FROM auditcore.journeys WHERE tenant_id=:t"), {"t": tenant_id}).scalar_one()
        if n < 200:
            continue
        print(f"\n==================== {name} ({n} journeys)", flush=True)
        for report in principal.REPORTS:
            t0 = time.time()
            body = principal.build_report(c, tenant_id=tenant_id, report=report, actor_id="verify", admin=True, now=now)
            size = len(json.dumps(body, default=str))
            j(f"{report} [{round(time.time() - t0, 1)}s, {size // 1024} KB]", head(report, body))
        # A month's filter, and one dealership's: the totals must add up.
        first, last = now.date().replace(day=1), now.date()
        # The older Sales analytics reports count a delivery the same way (uc03_p2_delivery_facts).
        from audit_core import uc03_p2_insights as insights
        old = insights.sales_report(insights.load_facts(c, tenant_id=tenant_id))
        j("sales analytics network", {k: old["network"].get(k) for k in ("journeys", "delivered", "deliveryStarted")})
        month = principal.build_report(c, tenant_id=tenant_id, report="deliveries", actor_id="verify", admin=True, first=first, last=last, now=now)
        j("deliveries this month", {"network": month["network"]["deliveries"], "open": month["network"]["openBookings"],
                                    "dealers": [(r["label"], r["deliveries"], r["openBookings"]) for r in month["dealers"]],
                                    "period": month["period"]})
print("PRINCIPAL_INSIGHTS_VERIFY=DONE")
