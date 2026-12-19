"""One-off (product owner 2026-12-19): no bank statement data before 1 Sep 2026 is kept,
and every statement names its account. Utkal Mahindra's two statements with no account
(SBI, 21 Jul - 17 Dec 2026, uploaded 17 Dec: two different accounts, the second replaced the
first) are retired -- the thirteen named exports replace them -- and every statement row dated
before 1 Sep 2026 is deleted. Then Utkal's receipts are reconciled again (one worker job).
Public log: counts only."""
from __future__ import annotations

import os
import sys
import time

from sqlalchemy import create_engine, text

KEPT_FROM = "2026-09-01"


def main(url: str, tenant: str) -> int:
    engine = create_engine(url, connect_args={"options": "-c statement_timeout=120000"})
    with engine.begin() as cx:
        dealer = cx.execute(text("SELECT dealer_id FROM auditcore.dealers WHERE tenant_id=:t AND dealer_name ILIKE 'Utkal%'"),
                            {"t": tenant}).scalars().all()
        assert len(dealer) == 1, dealer
        d = dealer[0]
        for r in cx.execute(text("""SELECT bank_name, account_number, status, period_from, period_to, credit_count,
                                           uploaded_at_utc FROM auditcore.p2_bank_statements
                                    WHERE tenant_id=:t AND dealer_id=:d ORDER BY status, uploaded_at_utc"""),
                            {"t": tenant, "d": d}).mappings():
            a = r["account_number"] or "(none)"
            print(f"  before: {r['status']:10} {str(r['bank_name'])[:20]:20} {a if not a.isdigit() else '...' + a[-4:]:14} "
                  f"{r['period_from']}..{r['period_to']} cr={r['credit_count']} up={r['uploaded_at_utc']:%m-%d %H:%M}")
        retired = cx.execute(text("""UPDATE auditcore.p2_bank_statements SET status='SUPERSEDED'
                                     WHERE tenant_id=:t AND dealer_id=:d AND status='ACTIVE' AND account_number IS NULL
                                     RETURNING statement_id"""), {"t": tenant, "d": d}).scalars().all()
        print(f"Utkal statements with no account retired: {len(retired)}")
        deleted = cx.execute(text("DELETE FROM auditcore.p2_bank_statement_txns WHERE tenant_id=:t AND txn_date < CAST(:k AS date)"),
                             {"t": tenant, "k": KEPT_FROM}).rowcount
        print(f"statement rows before 1 Sep 2026 deleted: {deleted}")
        left = cx.execute(text("SELECT count(*) FROM auditcore.p2_bank_statement_txns WHERE tenant_id=:t AND txn_date < CAST(:k AS date)"),
                          {"t": tenant, "k": KEPT_FROM}).scalar()
        print(f"rows before 1 Sep 2026 left: {left}")
        job = str(cx.execute(text("INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by) "
                                  "VALUES ('BANK_RECONCILE', :tag, :r, 'keep-from-sep-2026-12-19') RETURNING job_id"),
                             {"tag": f"{tenant}:keep-from-sep-2026-12-19", "r": [str(d)]}).scalar_one())
    deadline = time.monotonic() + 15 * 60
    while True:
        with engine.begin() as cx:
            j = cx.execute(text("SELECT status, started_at_utc, finished_at_utc FROM auditcore.p2_worker_jobs WHERE job_id=CAST(:j AS uuid)"),
                           {"j": job}).mappings().one()
        if j["status"] in ("DONE", "FAILED") or time.monotonic() > deadline:
            break
        time.sleep(15)
    print(f"reconcile job {j['status']} started={j['started_at_utc']} finished={j['finished_at_utc']}")
    with engine.connect() as cx:
        for r in cx.execute(text("""SELECT bank_name, account_number, period_from, period_to, credit_count, counts
                                    FROM auditcore.p2_bank_statements s JOIN auditcore.dealers dd
                                      ON dd.tenant_id=s.tenant_id AND dd.dealer_id=s.dealer_id
                                    WHERE s.tenant_id=:t AND dd.dealer_name ILIKE 'Utkal%' AND s.status='ACTIVE'
                                    ORDER BY bank_name, account_number"""), {"t": tenant}).mappings():
            c = r["counts"] or {}
            a = r["account_number"] or "(none)"
            print(f"  after: {str(r['bank_name'])[:20]:20} {a if not a.isdigit() else '...' + a[-4:]:14} {r['period_from']}..{r['period_to']} "
                  f"cr={r['credit_count']} receipts={c.get('receipts')} matched={c.get('matched')} notFound={c.get('notFound')} "
                  f"journeys={c.get('journeys')} verified={c.get('journeysVerified')}")
    return 0 if j["status"] == "DONE" else 1


if __name__ == "__main__":
    target = os.environ["DIAG_DATABASE_URL"]
    for prefix in ("postgresql://", "postgres://"):
        if target.startswith(prefix):
            target = "postgresql+psycopg://" + target[len(prefix):]
    sys.exit(main(target, os.environ["DIAG_TENANT"]))
