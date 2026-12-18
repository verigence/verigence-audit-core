"""Read-only: why Aditya Motors' October bank statements show 0 receipts / 0 journeys verified
(product owner 2026-12-18). Prints statements, reconcile jobs, gateway (UPI) reports and the
October receipts the matcher would pick. READ ONLY. Public log: short ids, dates, counts only."""
from __future__ import annotations

import json
import os
import sys

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context


def main(url: str, tenant: str) -> int:
    engine = create_engine(url, connect_args={"options": "-c statement_timeout=120000"})
    with engine.connect() as cx:
        cx.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(cx, tenant)
        t = {"t": tenant}
        dealers = cx.execute(text("SELECT dealer_id, dealer_name FROM auditcore.dealers WHERE tenant_id=:t AND dealer_name ILIKE 'Aditya%'"), t).mappings().all()
        for d in dealers:
            p = {"t": tenant, "d": d["dealer_id"]}
            print("=" * 78)
            print(f"dealer {str(d['dealer_id'])[:8]} {d['dealer_name']}")
            for s in cx.execute(text("""SELECT statement_id, bank_name, right(account_number,4) acct, outlet_id, period_from, period_to,
                                               status, reading_check, credit_count, counts, uploaded_at_utc, reconciled_at_utc
                                        FROM auditcore.p2_bank_statements WHERE tenant_id=:t AND dealer_id=:d
                                        ORDER BY uploaded_at_utc"""), p).mappings():
                c = s["counts"] or {}
                keys = {k: c.get(k) for k in ("receipts", "matched", "notFound", "outsideDates", "cash", "journeys", "journeysVerified", "credits", "creditsMatched")}
                print(f"  stmt {str(s['statement_id'])[:8]} {s['bank_name']} ..{s['acct']} outlet={'ALL' if not s['outlet_id'] else str(s['outlet_id'])[:8]} "
                      f"{s['period_from']}..{s['period_to']} {s['status']} credits={s['credit_count']} uploaded={s['uploaded_at_utc']:%m-%d %H:%M} "
                      f"reconciled={s['reconciled_at_utc'] and format(s['reconciled_at_utc'], '%m-%d %H:%M')} counts={json.dumps(keys) if c else '{} (empty)'}")
            for s in cx.execute(text("""SELECT x.statement_id, x.outcome, count(*) n FROM auditcore.p2_bank_statement_txns x
                                        JOIN auditcore.p2_bank_statements s ON s.tenant_id=x.tenant_id AND s.statement_id=x.statement_id
                                        WHERE s.tenant_id=:t AND s.dealer_id=:d AND s.status='ACTIVE' AND x.amount > 0
                                        GROUP BY 1,2 ORDER BY 1,2"""), p).mappings():
                print(f"    txns {str(s['statement_id'])[:8]} outcome={s['outcome']} n={s['n']}")
            for g in cx.execute(text("""SELECT report_id, gateway, period_from, period_to, payment_count, new_count, uploaded_at_utc
                                        FROM auditcore.p2_gateway_reports WHERE tenant_id=:t AND dealer_id=:d ORDER BY uploaded_at_utc"""), p).mappings():
                print(f"  gateway {str(g['report_id'])[:8]} {g['gateway']} {g['period_from']}..{g['period_to']} payments={g['payment_count']} new={g['new_count']} uploaded={g['uploaded_at_utc']:%m-%d %H:%M}")
            for j in cx.execute(text("""SELECT job_id, status, requested_by, requested_at_utc, started_at_utc, finished_at_utc, left(detail, 300) detail
                                        FROM auditcore.p2_worker_jobs WHERE job_kind='BANK_RECONCILE' AND tag LIKE :pre
                                          AND CAST(:d AS text) = ANY(reports) AND requested_at_utc > now() - interval '3 days'
                                        ORDER BY requested_at_utc"""), {"pre": f"{tenant}:%", "d": str(d["dealer_id"])}).mappings():
                f = lambda v: v and format(v, '%m-%d %H:%M:%S')
                print(f"  job {str(j['job_id'])[:8]} {j['status']} by={j['requested_by']} req={f(j['requested_at_utc'])} start={f(j['started_at_utc'])} end={f(j['finished_at_utc'])} detail={j['detail']}")
            r = cx.execute(text("""
                SELECT count(*) all_pay,
                       count(*) FILTER (WHERE p.status_source='EVIDENCE') evid,
                       count(*) FILTER (WHERE p.status_source='EVIDENCE' AND e.association_status='ACTIVE') evid_active,
                       count(DISTINCT p.journey_id) FILTER (WHERE p.status_source='EVIDENCE' AND e.association_status='ACTIVE') journeys
                FROM auditcore.payments p
                JOIN auditcore.journeys j ON j.tenant_id=p.tenant_id AND j.journey_id=p.journey_id
                LEFT JOIN auditcore.evidence e ON e.tenant_id=p.tenant_id AND e.journey_id=p.journey_id AND e.di_document_id=p.source_di_document_id
                WHERE p.tenant_id=:t AND j.dealer_id=:d AND p.amount > 0
                  AND COALESCE(p.receipt_date, p.payment_reference_date, (p.payment_at_utc AT TIME ZONE 'Asia/Kolkata')::date)
                      BETWEEN DATE '2026-10-01' AND DATE '2026-10-31'"""), p).mappings().first()
            print(f"  October receipts: payments={r['all_pay']} evidence={r['evid']} evidence_on_file={r['evid_active']} journeys={r['journeys']}")
            for m in cx.execute(text("""SELECT outcome, count(*) n, count(*) FILTER (WHERE receipt_date BETWEEN DATE '2026-10-01' AND DATE '2026-10-31') oct
                                        FROM auditcore.p2_bank_receipt_matches WHERE tenant_id=:t AND dealer_id=:d AND is_current
                                        GROUP BY 1 ORDER BY 1"""), p).mappings():
                print(f"  current matches outcome={m['outcome']} n={m['n']} october={m['oct']}")
        print("=" * 78)
        for j in cx.execute(text("""SELECT status, count(*) n, max(requested_at_utc) last_req, max(finished_at_utc) last_end
                                    FROM auditcore.p2_worker_jobs WHERE job_kind='BANK_RECONCILE' AND requested_at_utc > now() - interval '3 days'
                                    GROUP BY 1"""), t).mappings():
            print(f"all BANK_RECONCILE jobs 3d: {j['status']} n={j['n']} last_req={j['last_req']} last_end={j['last_end']}")
        for j in cx.execute(text("""SELECT job_kind, status, count(*) n FROM auditcore.p2_worker_jobs
                                    WHERE requested_at_utc > now() - interval '1 day' GROUP BY 1,2 ORDER BY 1,2""")).mappings():
            print(f"worker jobs 1d: {j['job_kind']} {j['status']} n={j['n']}")
        cx.rollback()
    return 0


if __name__ == "__main__":
    target = os.environ["DIAG_DATABASE_URL"]
    for prefix in ("postgresql://", "postgres://"):
        if target.startswith(prefix):
            target = "postgresql+psycopg://" + target[len(prefix):]
    sys.exit(main(target, os.environ["DIAG_TENANT"]))
