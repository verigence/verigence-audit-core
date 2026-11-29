"""Read-only snapshot: the money gate's stored states, the deliveries short of the NDC, the files
closed, and the open tasks the change touches. Counts only; no customer details, no references."""
from __future__ import annotations

import json
import os

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context

T = "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572"
engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})


def j(value):
    return json.dumps(value, default=str, sort_keys=True)


with engine.connect() as c:
    c.execute(text("SET TRANSACTION READ ONLY"))
    set_tenant_context(c, T)
    print("Diagnose snapshot at:", c.execute(text("SELECT to_char(now() AT TIME ZONE 'Asia/Kolkata', 'DD Mon HH24:MI')")).scalar_one(), "IST")
    states = c.execute(text("""
        SELECT COALESCE(g.details->>'state', '?') AS state, count(*) AS n
        FROM auditcore.p2_stage_gate_state g
        WHERE g.tenant_id=:t AND g.stage_code='DELIVERY' AND g.gate_key='MONEY_EQUALS_BILLED'
          AND COALESCE(g.details->>'state', '') <> 'NOT_A_DELIVERY'
        GROUP BY 1"""), {"t": T}).all()
    print("Diagnose money gate states:", j({s: n for s, n in states}))
    short = c.execute(text("""
        SELECT split_part(d.dealer_name, ' ', 1) AS dealer, count(*) AS n,
               count(*) FILTER (WHERE g.details ? 'statementDiscountsAfterNet') AS x
        FROM auditcore.p2_stage_gate_state g
        JOIN auditcore.journeys j ON j.tenant_id=g.tenant_id AND j.journey_id=g.journey_id
        JOIN auditcore.dealers d ON d.tenant_id=j.tenant_id AND d.dealer_id=j.dealer_id
        WHERE g.tenant_id=:t AND g.stage_code='DELIVERY' AND g.gate_key='MONEY_EQUALS_BILLED'
          AND g.details->>'state' IN ('FAIL', 'SKIPPED') AND g.details ? 'difference'
          AND CAST(g.details->>'difference' AS numeric) <= -100
        GROUP BY 1"""), {"t": T}).all()
    print("Diagnose deliveries short by Rs 100 or more:", j({d: n for d, n, _ in short}), "total", sum(n for _, n, _ in short))
    closed = c.execute(text("""
        SELECT count(*) AS all_time,
               count(*) FILTER (WHERE (s.business_completed_at_utc AT TIME ZONE 'Asia/Kolkata') >= DATE '2026-11-01') AS november,
               count(*) FILTER (WHERE s.business_completed_at_utc >= now() - interval '6 hours') AS last_6_hours
        FROM auditcore.journey_stage_states s
        WHERE s.tenant_id=:t AND s.stage_code='DELIVERY' AND s.business_completed_at_utc IS NOT NULL"""), {"t": T}).mappings().one()
    print("Diagnose delivery files closed:", j(dict(closed)))
    tasks = c.execute(text("""
        SELECT task_type, count(*) AS n FROM auditcore.p2_tasks
        WHERE tenant_id=:t AND task_status NOT IN ('VERIFIED_COMPLETE', 'CANCELLED', 'FAILED', 'DEAD_LETTER')
          AND task_type IN ('PAYMENT_RECEIPT_MISSING', 'STATEMENT_ROWS_DO_NOT_ADD_UP', 'FINDING_REMEDIATION', 'DELIVERY_REVIEW')
        GROUP BY 1"""), {"t": T}).all()
    print("Diagnose open tasks:", j({k: n for k, n in tasks}))
    findings = c.execute(text("""
        SELECT count(*) FROM auditcore.p2_tasks
        WHERE tenant_id=:t AND task_status NOT IN ('VERIFIED_COMPLETE', 'CANCELLED', 'FAILED', 'DEAD_LETTER')
          AND title ILIKE '%Receipts do not equal the account statement%'"""), {"t": T}).scalar_one()
    print("Diagnose open 'Receipts do not equal the account statement' tasks:", findings)
    queue = c.execute(text("""
        SELECT work_type || ' ' || work_status, count(*) FROM auditcore.p2_work_queue
        WHERE tenant_id=:t AND work_type IN ('STAGE_RECOMPUTE', 'CONTROL_EVALUATE') AND updated_at_utc >= now() - interval '3 hours'
        GROUP BY 1"""), {"t": T}).all()
    print("Diagnose work queue, last 3 hours:", j({k: n for k, n in queue}))
    fresh = c.execute(text("""
        SELECT count(*) FILTER (WHERE g.evaluated_at_utc >= TIMESTAMPTZ '2026-11-29 14:35+00') AS judged_since_deploy,
               count(*) FILTER (WHERE g.details->>'reason' LIKE '%less the discounts it gives after it%') AS net_value_less_discounts_after_it,
               count(*) FILTER (WHERE g.details->>'reason' LIKE '%less the discounts it gives after it%'
                                AND COALESCE(CAST(g.details->>'passed' AS boolean), false)) AS of_which_pass
        FROM auditcore.p2_stage_gate_state g
        WHERE g.tenant_id=:t AND g.stage_code='DELIVERY' AND g.gate_key='MONEY_EQUALS_BILLED'
          AND COALESCE(g.details->>'state', '') <> 'NOT_A_DELIVERY'"""), {"t": T}).mappings().one()
    print("Diagnose money gate judged with the new rule:", j(dict(fresh)))
    control = c.execute(text("""
        SELECT control_status, count(*) FROM auditcore.p2_control_state
        WHERE tenant_id=:t AND control_code='RECEIPTS_EQUAL_INVOICES' GROUP BY 1"""), {"t": T}).all()
    print("Diagnose RECEIPTS_EQUAL_INVOICES check states:", j({k: n for k, n in control}))
    open_tasks = c.execute(text("""
        SELECT count(*) FROM auditcore.p2_tasks
        WHERE tenant_id=:t AND source_code='RECEIPTS_EQUAL_INVOICES'
          AND task_status NOT IN ('VERIFIED_COMPLETE', 'CANCELLED', 'FAILED', 'DEAD_LETTER')"""), {"t": T}).scalar_one()
    print("Diagnose open tasks of the RECEIPTS_EQUAL_INVOICES check:", open_tasks)
