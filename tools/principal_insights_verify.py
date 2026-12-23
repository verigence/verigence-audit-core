"""Read-only, throwaway branch: in-house vs outside insurance COUNTS per outlet since 2026-11-01.
Dealership / outlet names and totals only; no customer, vehicle, policy or agent details. Never writes."""
import json, os
from collections import defaultdict
from datetime import UTC, date, datetime
from sqlalchemy import create_engine, text
from audit_core import uc03_p2_insights as ins, uc03_p2_principal_insights as p
from audit_core.db import set_tenant_context

T = "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572"
START = date(2026, 11, 1)
engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000 -c default_transaction_read_only=on"})
now = datetime.now(UTC)
with engine.connect() as c:
    set_tenant_context(c, T)
    print("PROJECT", c.execute(text("SELECT project_name FROM auditcore.projects WHERE tenant_id=:t"), {"t": T}).scalar())
    facts = ins.load_facts(c, tenant_id=T)
    p.load_extras(c, tenant_id=T, facts=facts, today=now.date(), dms=p.dms_bookings(c, tenant_id=T))
    rep = p.build_report(c, tenant_id=T, report="insurance", actor_id="verify", admin=True, now=now, first=START)
dl = [f for f in facts if f["delivered"]]
g = defaultdict(lambda: defaultdict(float))
for f in dl:
    d = f["deliveryDate"]
    if not d or d < START:
        continue
    x = g[(f["dealer"], f["outlet"], d.strftime("%Y-%m"))]
    k = ins.placement(f["channel"])
    x[k] += 1
    if f["statement"]:
        x[k + "_ndc"] += 1
    prem = p._premium(f)
    if prem:
        x[k + "_prem"] += prem
        x[k + "_premn"] += 1
    if d > now.date():
        x["future"] += 1
for k, v in sorted(g.items()):
    print("ROW " + json.dumps([*k, {a: round(b) for a, b in v.items()}]))
print("ALLDELIV", len(dl), "UNDATED", sum(1 for f in dl if not f["deliveryDate"]))
n = rep["network"]
print("CHECK " + json.dumps({"basis": rep["basis"], **{k: n[k] for k in ("deals", "inhouse", "outside", "noPolicy", "inhousePremium")}}))
print("DONE", now.isoformat())
