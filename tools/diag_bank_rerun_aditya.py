"""Queue one BANK_RECONCILE job for Aditya Motors (what an upload queues), wait for the worker,
then print the current statements' counts (product owner 2026-12-18: merge and verify).
Writes one p2_worker_jobs row only. Public log: short ids, dates, counts only."""
from __future__ import annotations

import json
import os
import sys
import time

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context

DEALER = "ef015acc-c845-4e0a-92ea-c1e82bf13f87"


def main(url: str, tenant: str) -> int:
    engine = create_engine(url, connect_args={"options": "-c statement_timeout=120000"})
    with engine.begin() as cx:
        job = str(cx.execute(text("INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by) "
                                  "VALUES ('BANK_RECONCILE', :tag, :r, 'rerun-2026-12-18') RETURNING job_id"),
                             {"tag": f"{tenant}:aditya-rerun-2026-12-18", "r": [DEALER]}).scalar_one())
    print("queued job", job[:8])
    deadline = time.monotonic() + 25 * 60
    while True:
        with engine.begin() as cx:
            j = cx.execute(text("SELECT status, started_at_utc, finished_at_utc, left(detail, 300) d FROM auditcore.p2_worker_jobs "
                                "WHERE job_id = CAST(:j AS uuid)"), {"j": job}).mappings().one()
        if j["status"] in ("DONE", "FAILED") or time.monotonic() > deadline:
            break
        time.sleep(15)
    print(f"job {j['status']} started={j['started_at_utc']} finished={j['finished_at_utc']} detail={j['d']}")
    with engine.connect() as cx:
        cx.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(cx, tenant)
        for s in cx.execute(text("""SELECT statement_id, bank_name, right(account_number,4) acct, outlet_id, period_from, period_to,
                                           credit_count, counts, reconciled_at_utc FROM auditcore.p2_bank_statements
                                    WHERE tenant_id=:t AND dealer_id=CAST(:d AS uuid) AND status='ACTIVE' ORDER BY period_from, uploaded_at_utc"""),
                            {"t": tenant, "d": DEALER}).mappings():
            c = s["counts"] or {}
            print(f"  {str(s['statement_id'])[:8]} {s['bank_name']} ..{s['acct']} {'ALL' if not s['outlet_id'] else str(s['outlet_id'])[:8]} "
                  f"{s['period_from']}..{s['period_to']} credits={s['credit_count']} reconciled={s['reconciled_at_utc']} "
                  f"counts={json.dumps(c, sort_keys=True)}")
        cx.rollback()
    return 0 if j["status"] == "DONE" else 1


if __name__ == "__main__":
    target = os.environ["DIAG_DATABASE_URL"]
    for prefix in ("postgresql://", "postgres://"):
        if target.startswith(prefix):
            target = "postgresql+psycopg://" + target[len(prefix):]
    sys.exit(main(target, os.environ["DIAG_TENANT"]))
