"""Read-only: every dealership's bank statements on file (bank, account label, period,
status, credits) and rows dated before 1 Sep 2026 (product owner 2026-12-19). Public log:
account labels as stored are last 4 characters only; counts and dates."""
from __future__ import annotations

import os
import sys

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context


def main(url: str, tenant: str) -> int:
    engine = create_engine(url, connect_args={"options": "-c statement_timeout=120000"})
    with engine.connect() as cx:
        cx.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(cx, tenant)
        for r in cx.execute(text("""
                SELECT d.dealer_name, s.bank_name, s.account_number, s.status, s.outlet_id IS NULL AS all_outlets,
                       s.period_from, s.period_to, s.credit_count, s.file_name, s.uploaded_at_utc
                FROM auditcore.p2_bank_statements s JOIN auditcore.dealers d ON d.tenant_id=s.tenant_id AND d.dealer_id=s.dealer_id
                WHERE s.tenant_id=:t ORDER BY d.dealer_name, s.status, s.bank_name, s.account_number, s.period_from"""),
                {"t": tenant}).mappings():
            acct = r["account_number"] or ""
            label = acct if not acct.isdigit() else "..." + acct[-4:]
            fname = (r["file_name"] or "")
            print(f"{r['dealer_name'][:18]:18} {r['status']:10} {str(r['bank_name'])[:20]:20} acct={label:14} "
                  f"{'ALL' if r['all_outlets'] else 'OUT'} {r['period_from']}..{r['period_to']} cr={r['credit_count']} "
                  f"file_ext={fname.rsplit('.', 1)[-1] if '.' in fname else '-'} up={r['uploaded_at_utc']:%m-%d}")
        for r in cx.execute(text("""
                SELECT d.dealer_name, s.status, count(*) n, min(x.txn_date) first
                FROM auditcore.p2_bank_statement_txns x
                JOIN auditcore.p2_bank_statements s ON s.tenant_id=x.tenant_id AND s.statement_id=x.statement_id
                JOIN auditcore.dealers d ON d.tenant_id=s.tenant_id AND d.dealer_id=s.dealer_id
                WHERE x.tenant_id=:t AND x.txn_date < DATE '2026-09-01' GROUP BY 1,2 ORDER BY 1,2"""), {"t": tenant}).mappings():
            print(f"rows before 1 Sep 2026: {r['dealer_name']} {r['status']} n={r['n']} first={r['first']}")
        for r in cx.execute(text("SELECT dealer_id, dealer_name FROM auditcore.dealers WHERE tenant_id=:t ORDER BY 2"), {"t": tenant}).mappings():
            print(f"dealer {str(r['dealer_id'])[:8]} {r['dealer_name']}")
        cx.rollback()
    return 0


if __name__ == "__main__":
    target = os.environ["DIAG_DATABASE_URL"]
    for prefix in ("postgresql://", "postgres://"):
        if target.startswith(prefix):
            target = "postgresql+psycopg://" + target[len(prefix):]
    sys.exit(main(target, os.environ["DIAG_TENANT"]))
