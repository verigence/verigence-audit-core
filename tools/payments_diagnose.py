"""Read-only snapshot for the insurance change (#986): the stored insurance decision of the
bookings with a PC confirmation, the open insurance tasks and findings, the work queue. Counts
only; no customer details, no references."""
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
    stored = c.execute(text("""
        SELECT 'PC ' || CASE WHEN upper(r.insurance_source)='INHOUSE' THEN 'INHOUSE' ELSE 'SELF' END
               || ' / stored: ' || COALESCE(k.insurance_type, '?') || ' by ' || COALESCE(k.insurance_decided_by, '?') AS what,
               count(*) AS n
        FROM auditcore.insurance_records r
        LEFT JOIN auditcore.journey_classifications k ON k.tenant_id=r.tenant_id AND k.journey_id=r.journey_id
        WHERE r.tenant_id=:t AND r.insurance_source IS NOT NULL GROUP BY 1"""), {"t": T}).all()
    print("Diagnose bookings with a PC confirmation, stored decision:", j({k: n for k, n in stored}))
    whole = c.execute(text("""
        SELECT COALESCE(insurance_type, '?') || ' by ' || COALESCE(insurance_decided_by, '?') AS what, count(*)
        FROM auditcore.journey_classifications WHERE tenant_id=:t GROUP BY 1"""), {"t": T}).all()
    print("Diagnose every booking, stored decision:", j({k: n for k, n in whole}))
    set_aside = c.execute(text("""
        SELECT count(*) FROM auditcore.journey_classifications
        WHERE tenant_id=:t AND insurance_basis LIKE '%is set aside: the documents decide%'"""), {"t": T}).scalar_one()
    print("Diagnose stored decisions saying a PC confirmation is set aside:", set_aside)
    tasks = c.execute(text("""
        SELECT COALESCE(source_code, task_type) AS what, count(*) FROM auditcore.p2_tasks
        WHERE tenant_id=:t AND task_status NOT IN ('VERIFIED_COMPLETE', 'CANCELLED', 'FAILED', 'DEAD_LETTER')
          AND (task_type='INSURANCE_SOURCE_CONFIRM' OR source_code IN ('SELF_INSURANCE_DECLARED', 'DEAL_UNDERCHARGED', 'EXCESS_DISCOUNT'))
        GROUP BY 1"""), {"t": T}).all()
    print("Diagnose open tasks:", j({k: n for k, n in tasks}))
    controls = c.execute(text("""
        SELECT control_code || ' ' || control_status, count(*) FROM auditcore.p2_control_state
        WHERE tenant_id=:t AND control_code IN ('SELF_INSURANCE_DECLARED', 'DEAL_UNDERCHARGED') GROUP BY 1"""), {"t": T}).all()
    print("Diagnose check states:", j({k: n for k, n in controls}))
    queue = c.execute(text("""
        SELECT work_type || ' ' || work_status, count(*) FROM auditcore.p2_work_queue
        WHERE tenant_id=:t AND work_status IN ('PENDING', 'CLAIMED', 'RETRY_WAIT') GROUP BY 1"""), {"t": T}).all()
    print("Diagnose work waiting in the queue:", j({k: n for k, n in queue}))
