"""Read-only: the figures a dealer principal's review rests on, for the Project and for each
dealership on its own, as the Dealer principal reports build them. Figures and dealership /
outlet / model / insurer / item names only: consultants, agents, customers, vehicles and file
references are left out. Never writes."""
from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime

from sqlalchemy import create_engine, text

from audit_core import uc03_p2_principal_insights as principal
from audit_core.db import set_tenant_context

engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})

DROP = {"consultants", "outsideAgents", "vehicles", "oldest", "journeys", "journeyId", "reference", "consultant",
        "agent", "names", "notes", "how", "scope", "key", "code", "codes", "pins", "map", "kycMap", "districts"}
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
    """Rows about people, as figures only: no name, no key, no label."""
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


def j(label, value):
    print(f"## {label} = " + json.dumps(value, default=str, sort_keys=True), flush=True)


with engine.connect() as c:
    tenants = c.execute(text("SELECT p.tenant_id, p.project_name FROM auditcore.projects p ORDER BY p.project_name")).all()
now = datetime.now(UTC)
for tenant_id, name in tenants:
    with engine.connect() as c:
        set_tenant_context(c, tenant_id)
        n = c.execute(text("SELECT count(*) FROM auditcore.journeys WHERE tenant_id=:t"), {"t": tenant_id}).scalar_one()
        if n < 200:
            continue
        print(f"\n===== {name}", flush=True)
        first = principal.build_report(c, tenant_id=tenant_id, report="deliveries", actor_id="verify", admin=True, now=now)
        scopes = [(None, "network")] + [(d["dealerId"], d["dealer"]) for d in first["scope"]["dealers"]]
        j("period", {"from": first.get("period"), "asOf": now.isoformat()})
        for dealer_id, label in scopes:
            for report in REPORTS:
                body = principal.build_report(c, tenant_id=tenant_id, report=report, actor_id="verify", admin=True,
                                              now=now, dealer_id=dealer_id)
                if report in ("insurance", "addons", "accessories"):
                    j(f"{label} | {report} people", people(body.get("consultants") or []))
                if report == "accessories":
                    drill = body.get("drill") or {}
                    body["drillModels"] = [{"label": g["label"], "deliveries": g["deliveries"], "value": g["value"],
                                            "items": [{"label": i["label"], "fitPercent": i["fitPercent"], "perUnit": i["perUnit"]}
                                                      for i in g["items"][:6]]} for g in (drill.get("models") or [])[:8]]
                    body.pop("drill", None)
                j(f"{label} | {report}", clean(body))
            body = principal.build_report(c, tenant_id=tenant_id, report="consultants", actor_id="verify", admin=True,
                                          now=now, dealer_id=dealer_id)
            j(f"{label} | consultants", {"basis": body.get("basis"), "network": clean(body.get("network")),
                                          "people": people(body.get("consultants") or [])})
print("done", flush=True)
