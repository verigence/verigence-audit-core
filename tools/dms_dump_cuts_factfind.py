"""Read-only: what the audit side holds per dealership that the Dealer principal view does not
show yet: observation severity and its reasons, receipts found in the bank, cash, and the DMS
delivery register against the files in Verigence. Counts, amounts and dealership names only.
Never writes."""
from __future__ import annotations

import json
import os

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context

engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})


def j(label, value):
    print(f"## {label} = " + json.dumps(value, default=str, sort_keys=True), flush=True)


def rows(c, sql, **p):
    return [dict(r._mapping) for r in c.execute(text(sql), p)]


with engine.connect() as c:
    tenants = c.execute(text("SELECT p.tenant_id, p.project_name FROM auditcore.projects p ORDER BY p.project_name")).all()

for tenant_id, name in tenants:
    with engine.connect() as c:
        set_tenant_context(c, tenant_id)
        n = c.execute(text("SELECT count(*) FROM auditcore.p2_dms_dump_rows WHERE tenant_id = :t"), {"t": tenant_id}).scalar_one()
        if not n:
            continue
        t = tenant_id
        print(f"\n===== {name}", flush=True)
        j("journeys by dealership", rows(c, """
            SELECT d.dealer_name, count(*) AS journeys FROM auditcore.journeys jn
            JOIN auditcore.dealers d ON d.tenant_id = jn.tenant_id AND d.dealer_id = jn.dealer_id
            WHERE jn.tenant_id = :t GROUP BY 1 ORDER BY 1""", t=t))
        j("observation severity by dealership", rows(c, """
            SELECT d.dealer_name, COALESCE(s.override_severity, s.system_severity) AS severity, count(*) AS journeys,
                   count(*) FILTER (WHERE s.override_severity IS NOT NULL) AS set_by_a_person
            FROM auditcore.p2_observation_severity s
            JOIN auditcore.journeys jn ON jn.tenant_id = s.tenant_id AND jn.journey_id = s.journey_id
            JOIN auditcore.dealers d ON d.tenant_id = jn.tenant_id AND d.dealer_id = jn.dealer_id
            WHERE s.tenant_id = :t AND COALESCE(s.override_severity, s.system_severity) IS NOT NULL
            GROUP BY 1, 2 ORDER BY 1, 2""", t=t))
        j("system reasons by dealership (code, journeys)", rows(c, """
            SELECT d.dealer_name, r ->> 'code' AS code, r ->> 'severity' AS severity, count(DISTINCT s.journey_id) AS journeys
            FROM auditcore.p2_observation_severity s
            JOIN auditcore.journeys jn ON jn.tenant_id = s.tenant_id AND jn.journey_id = s.journey_id
            JOIN auditcore.dealers d ON d.tenant_id = jn.tenant_id AND d.dealer_id = jn.dealer_id,
                 jsonb_array_elements(s.system_reasons) r
            WHERE s.tenant_id = :t AND s.system_severity IS NOT NULL GROUP BY 1, 2, 3 ORDER BY 1, 4 DESC""", t=t))
        j("bank status by dealership (journeys, non-cash receipts Rs, found in bank Rs, left Rs, cash Rs)", rows(c, """
            SELECT d.dealer_name, b.status, count(*) AS journeys, round(sum(b.bank_receipts)) AS bank_receipts,
                   round(sum(b.verified)) AS verified, round(sum(b.left_to_verify)) AS left_to_verify, round(sum(b.cash)) AS cash
            FROM auditcore.p2_journey_bank_status b
            JOIN auditcore.dealers d ON d.tenant_id = b.tenant_id AND d.dealer_id = b.dealer_id
            WHERE b.tenant_id = :t GROUP BY 1, 2 ORDER BY 1, 2""", t=t))
        j("bank statements loaded", rows(c, """
            SELECT d.dealer_name, count(*) AS statements FROM auditcore.p2_bank_statements s
            JOIN auditcore.dealers d ON d.tenant_id = s.tenant_id AND d.dealer_id = s.dealer_id
            WHERE s.tenant_id = :t GROUP BY 1 ORDER BY 1""", t=t))
        j("cash by size on journeys with cash (dealership, journeys, of them cash Rs 2 lakh or more, total cash Rs)", rows(c, """
            SELECT d.dealer_name, count(*) AS journeys, count(*) FILTER (WHERE b.cash >= 200000) AS two_lakh_or_more,
                   round(sum(b.cash)) AS cash
            FROM auditcore.p2_journey_bank_status b
            JOIN auditcore.dealers d ON d.tenant_id = b.tenant_id AND d.dealer_id = b.dealer_id
            WHERE b.tenant_id = :t AND b.cash > 0 GROUP BY 1 ORDER BY 1""", t=t))
print("done", flush=True)
