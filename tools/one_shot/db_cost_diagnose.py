"""Read-only: what keeps the database busy and awake (product owner 2026-12-02, hosting cost).

Prints (counts only, no customer data): who is connected, which statements run most often and return
most rows over a 60 second sample, what waits in the worker's queues (the reason the worker
does not rest at night), and the biggest tables. Never writes.

    DATABASE_URL=... python tools/one_shot/db_cost_diagnose.py
"""
from __future__ import annotations

import os
import time

import psycopg
from psycopg.rows import dict_row

ACTIVE_PAGE = ("QUEUED", "PREPARING_PAGE", "DI_UPLOAD_PREPARING", "DI_UPLOADING", "DI_FINALIZING",
               "CLASSIFYING", "EXTRACTING", "SYNCING_TO_AUDIT_CORE", "RETRY_WAIT")


def show(title: str, rows: list[dict]) -> None:
    print(f"\n===== {title} ({len(rows)})")
    for row in rows:
        print(" | ".join(f"{k}={' '.join(str(v).split())}" for k, v in row.items()))


def q(conn, sql: str, params=None) -> list[dict]:
    try:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SELECT set_config('app.platform_super_admin', 'true', true)")
            return conn.execute(sql, params).fetchall()
    except Exception as exc:  # noqa: BLE001 - one section failing must not hide the others
        return [{"error": f"{type(exc).__name__}: {str(exc)[:300]}"}]


def tenant_q(conn, tenant_id: str, sql: str, params: dict) -> list[dict]:
    try:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
            return conn.execute(sql, {**params, "tenant_id": tenant_id}).fetchall()
    except Exception as exc:  # noqa: BLE001
        return [{"error": f"{type(exc).__name__}: {str(exc)[:300]}"}]


STATEMENTS = """
    SELECT s.queryid::text AS queryid, r.rolname AS role, s.calls, s.rows,
           round(s.total_exec_time::numeric) AS total_ms, left(s.query, 260) AS query
    FROM public.pg_stat_statements s LEFT JOIN pg_roles r ON r.oid = s.userid
"""


TABLE_READS = """
    SELECT schemaname || '.' || relname AS t, seq_scan, seq_tup_read, COALESCE(idx_scan, 0) AS idx_scan, n_live_tup
    FROM pg_stat_user_tables
"""
BLOCKS = """
    SELECT s.queryid::text || COALESCE(r.rolname, '') AS k, r.rolname AS role, s.calls,
           s.shared_blks_hit + s.shared_blks_read AS blks, round(s.total_exec_time::numeric) AS ms,
           left(s.query, 420) AS query
    FROM public.pg_stat_statements s LEFT JOIN pg_roles r ON r.oid = s.userid
"""


def main() -> None:
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(url, autocommit=True, row_factory=dict_row,
                         options="-c statement_timeout=60000") as conn:
        show("now", q(conn, "SELECT now() AS utc, current_user AS role, "
                            "(SELECT setting FROM pg_settings WHERE name='max_connections') AS max_connections"))
        show("connections by role / application / state", q(conn, """
            SELECT usename AS role, application_name AS app, state, count(*) AS connections,
                   max(now() - state_change) AS longest_in_state
            FROM pg_stat_activity WHERE backend_type = 'client backend'
            GROUP BY 1, 2, 3 ORDER BY connections DESC"""))
        show("database totals", q(conn, """
            SELECT datname, numbackends, xact_commit, tup_returned, tup_fetched, stats_reset
            FROM pg_stat_database WHERE datname = current_database()"""))

        tables_before = {r["t"]: r for r in q(conn, TABLE_READS) if "t" in r}
        blocks_before = {r["k"]: r for r in q(conn, BLOCKS) if "k" in r}
        before = {r["queryid"] + str(r.get("role")): r for r in q(conn, STATEMENTS) if "queryid" in r}
        db_before = q(conn, "SELECT xact_commit, tup_returned FROM pg_stat_database WHERE datname=current_database()")
        time.sleep(int(os.environ.get('SAMPLE_SECONDS', '60')))
        after = [r for r in q(conn, STATEMENTS)]
        tables_delta = []
        for r in q(conn, TABLE_READS):
            b = tables_before.get(r.get("t"))
            if b and (r["seq_scan"] - b["seq_scan"] or r["idx_scan"] - b["idx_scan"]):
                tables_delta.append({"table": r["t"], "seq_scans": r["seq_scan"] - b["seq_scan"],
                                     "rows_read_by_seq_scan": r["seq_tup_read"] - b["seq_tup_read"],
                                     "idx_scans": r["idx_scan"] - b["idx_scan"], "live_rows": r["n_live_tup"]})
        show("sample: tables read by sequential scan", sorted(tables_delta, key=lambda d: -d["rows_read_by_seq_scan"])[:20])
        blocks_delta = []
        for r in q(conn, BLOCKS):
            b = blocks_before.get(r.get("k"), {"calls": 0, "blks": 0, "ms": 0})
            if r["calls"] - b["calls"] > 0:
                blocks_delta.append({"blocks": r["blks"] - b["blks"], "calls": r["calls"] - b["calls"],
                                     "ms": r["ms"] - b["ms"], "role": r["role"], "query": r["query"]})
        show("sample: statements touching most blocks", sorted(blocks_delta, key=lambda d: -d["blocks"])[:20])
        db_after = q(conn, "SELECT xact_commit, tup_returned FROM pg_stat_database WHERE datname=current_database()")
        if after and "error" in after[0]:
            show("pg_stat_statements", after)
        else:
            delta = []
            for r in after:
                b = before.get(r["queryid"] + str(r.get("role")), {"calls": 0, "rows": 0, "total_ms": 0})
                calls = r["calls"] - b["calls"]
                if calls > 0:
                    delta.append({"calls_per_min": calls, "rows_per_min": r["rows"] - b["rows"],
                                  "ms_per_min": r["total_ms"] - b["total_ms"], "role": r["role"],
                                  "query": r["query"]})
            if db_before and db_after and "error" not in db_before[0]:
                print(f"\n===== 60 second sample: transactions={db_after[0]['xact_commit'] - db_before[0]['xact_commit']} "
                      f"rows_read={db_after[0]['tup_returned'] - db_before[0]['tup_returned']} "
                      f"statements={sum(d['calls_per_min'] for d in delta)} distinct={len(delta)}")
            show("last 60 s: most calls", sorted(delta, key=lambda d: -d["calls_per_min"])[:45])
            show("last 60 s: most rows returned", sorted(delta, key=lambda d: -d["rows_per_min"])[:15])
            show("last 60 s: most time", sorted(delta, key=lambda d: -d["ms_per_min"])[:15])
            show("since reset: totals by role", q(conn, """
                SELECT r.rolname AS role, sum(s.calls)::bigint AS calls, sum(s.rows)::bigint AS rows,
                       round(sum(s.total_exec_time)::numeric / 1000) AS seconds, count(*) AS distinct_statements
                FROM public.pg_stat_statements s LEFT JOIN pg_roles r ON r.oid = s.userid
                GROUP BY 1 ORDER BY calls DESC"""))
            show("statistics since", q(conn, "SELECT stats_reset, dealloc FROM public.pg_stat_statements_info"))
            app = [r for r in after if r.get("role") != "cloud_admin"]
            total_calls = sum(r["calls"] for r in app) or 1
            show("since reset: most calls (application and tools)", [
                {"calls": r["calls"], "share_pct": round(100 * r["calls"] / total_calls, 1), "rows": r["rows"],
                 "seconds": round(r["total_ms"] / 1000), "role": r["role"], "query": r["query"]}
                for r in sorted(app, key=lambda d: -d["calls"])[:45]])
            show("since reset: most rows returned",
                 sorted(after, key=lambda d: -d["rows"])[:15])
            show("since reset: most time", sorted(after, key=lambda d: -d["total_ms"])[:15])

        show("worker jobs pending or running", q(conn, """
            SELECT *
            FROM auditcore.p2_worker_jobs WHERE status IN ('PENDING','RUNNING') LIMIT 20"""))
        tenants = [r["tenant_id"] for r in q(conn, "SELECT DISTINCT tenant_id FROM auditcore.projects "
                                                   "WHERE project_status='ACTIVE'") if "tenant_id" in r]
        print(f"\nactive Projects: {len(tenants)}")
        for tenant_id in tenants:
            show(f"{tenant_id}: work queue not finished", tenant_q(conn, tenant_id, """
                SELECT work_id, journey_id, work_type, work_status, attempt_count, created_at_utc,
                       updated_at_utc, next_attempt_at_utc, lease_expires_at_utc, left(last_error, 160) AS last_error
                FROM auditcore.p2_work_queue
                WHERE tenant_id=%(tenant_id)s AND work_status IN ('PENDING','RETRY_WAIT','CLAIMED','PROCESSING')
                ORDER BY created_at_utc LIMIT 25""", {}))
            show(f"{tenant_id}: pages still 'being read', by state", tenant_q(conn, tenant_id, """
                SELECT queue_status, count(*) AS pages, min(created_at_utc) AS oldest_created,
                       min(updated_at_utc) AS oldest_updated, max(updated_at_utc) AS newest_updated,
                       max(attempt_count) AS max_attempts
                FROM auditcore.p2_document_queue
                WHERE tenant_id=%(tenant_id)s AND queue_status = ANY(%(active)s)
                GROUP BY 1 ORDER BY pages DESC""", {"active": list(ACTIVE_PAGE)}))
            show(f"{tenant_id}: oldest pages still 'being read'", tenant_q(conn, tenant_id, """
                SELECT queue_id, journey_id, page_number, queue_status, attempt_count, di_document_id,
                       created_at_utc, updated_at_utc, next_attempt_at_utc, left(last_error, 160) AS last_error
                FROM auditcore.p2_document_queue
                WHERE tenant_id=%(tenant_id)s AND queue_status = ANY(%(active)s)
                ORDER BY created_at_utc LIMIT 15""", {"active": list(ACTIVE_PAGE)}))
            show(f"{tenant_id}: work finished in the last 24 h, by type", tenant_q(conn, tenant_id, """
                SELECT work_type, work_status, count(*) AS items, sum(attempt_count) AS attempts
                FROM auditcore.p2_work_queue
                WHERE tenant_id=%(tenant_id)s AND updated_at_utc > now() - interval '24 hours'
                GROUP BY 1, 2 ORDER BY items DESC LIMIT 25""", {}))

        # Why the pages that never settle are not copied: who else holds their document.
        for tenant_id in tenants:
            show(f"{tenant_id}: stuck syncing pages -- evidence and values held, by journey", tenant_q(conn, tenant_id, """
                SELECT q.queue_id, q.journey_id AS page_journey, q.di_document_id,
                       e.journey_id AS evidence_journey, e.association_status, e.document_type_key,
                       e.linked_at_utc, (e.journey_id = q.journey_id) AS same_journey,
                       (SELECT j.audit_state FROM auditcore.journeys j
                         WHERE j.tenant_id=e.tenant_id AND j.journey_id=e.journey_id) AS evidence_journey_state,
                       (SELECT j.created_at_utc FROM auditcore.journeys j
                         WHERE j.tenant_id=e.tenant_id AND j.journey_id=e.journey_id) AS evidence_journey_created,
                       (SELECT count(*) FROM auditcore.journey_document_extracted_fields f
                         WHERE f.tenant_id=q.tenant_id AND f.di_document_id=q.di_document_id
                           AND f.journey_id=q.journey_id) AS values_on_page_journey,
                       (SELECT count(*) FROM auditcore.journey_document_extracted_fields f
                         WHERE f.tenant_id=q.tenant_id AND f.di_document_id=q.di_document_id
                           AND f.journey_id<>q.journey_id) AS values_elsewhere
                FROM auditcore.p2_document_queue q
                LEFT JOIN auditcore.evidence e ON e.tenant_id=q.tenant_id AND e.di_document_id=q.di_document_id
                WHERE q.tenant_id=%(tenant_id)s AND q.queue_status='SYNCING_TO_AUDIT_CORE'
                  AND q.updated_at_utc < now() - interval '2 hours'
                ORDER BY q.created_at_utc LIMIT 30""", {}))
            show(f"{tenant_id}: journeys of the stuck pages", tenant_q(conn, tenant_id, """
                SELECT j.journey_id, j.audit_state, j.created_at_utc, j.updated_at_utc,
                       (SELECT count(*) FROM auditcore.p2_document_queue x
                         WHERE x.tenant_id=j.tenant_id AND x.journey_id=j.journey_id) AS pages,
                       (SELECT count(*) FROM auditcore.p2_upload_batches b
                         WHERE b.tenant_id=j.tenant_id AND b.journey_id=j.journey_id) AS files
                FROM auditcore.journeys j
                WHERE j.tenant_id=%(tenant_id)s AND j.journey_id IN (
                    SELECT q.journey_id FROM auditcore.p2_document_queue q
                    WHERE q.tenant_id=%(tenant_id)s AND q.queue_status='SYNCING_TO_AUDIT_CORE'
                      AND q.updated_at_utc < now() - interval '2 hours')""", {}))
            show(f"{tenant_id}: reconcile reschedules, last 7 days", tenant_q(conn, tenant_id, """
                SELECT work_type, work_status, count(*) AS items, min(created_at_utc) AS oldest
                FROM auditcore.p2_work_queue
                WHERE tenant_id=%(tenant_id)s AND work_status IN ('PENDING','RETRY_WAIT')
                GROUP BY 1, 2""", {}))
        # The copy whose documents were carried but which was never deleted: what its delete said.
        for tenant_id in tenants:
            show(f"{tenant_id}: same-file alerts of journeys still holding carried documents", tenant_q(conn, tenant_id, """
                SELECT a.subject_journey_id, a.related_journey_id, a.alert_kind, a.alert_status, a.outcome,
                       left(a.payload->>'keptReason', 200) AS kept_reason,
                       a.payload->'carriedDocuments' AS carried, a.payload->'carryDocuments' AS to_carry,
                       a.created_at_utc, a.updated_at_utc, a.published_at_utc
                FROM auditcore.p2_tenant_alerts a
                WHERE a.tenant_id=%(tenant_id)s AND a.subject_journey_id IN (
                    SELECT DISTINCT e.journey_id FROM auditcore.p2_document_queue q
                    JOIN auditcore.evidence e ON e.tenant_id=q.tenant_id AND e.di_document_id=q.di_document_id
                    WHERE q.tenant_id=%(tenant_id)s AND q.queue_status='SYNCING_TO_AUDIT_CORE'
                      AND q.updated_at_utc < now() - interval '2 hours' AND e.journey_id<>q.journey_id)""", {}))
            show(f"{tenant_id}: work items of those journeys", tenant_q(conn, tenant_id, """
                SELECT w.journey_id, w.work_type, w.work_status, w.attempt_count, w.created_at_utc, w.updated_at_utc,
                       w.next_attempt_at_utc, left(w.last_error, 220) AS last_error
                FROM auditcore.p2_work_queue w
                WHERE w.tenant_id=%(tenant_id)s AND w.journey_id IN (
                    SELECT DISTINCT e.journey_id FROM auditcore.p2_document_queue q
                    JOIN auditcore.evidence e ON e.tenant_id=q.tenant_id AND e.di_document_id=q.di_document_id
                    WHERE q.tenant_id=%(tenant_id)s AND q.queue_status='SYNCING_TO_AUDIT_CORE'
                      AND q.updated_at_utc < now() - interval '2 hours' AND e.journey_id<>q.journey_id)
                ORDER BY w.updated_at_utc DESC LIMIT 25""", {}))
            show(f"{tenant_id}: pages of those journeys by state", tenant_q(conn, tenant_id, """
                SELECT x.journey_id, x.queue_status, x.unit_kind, count(*) AS pages, max(x.updated_at_utc) AS last_moved
                FROM auditcore.p2_document_queue x
                WHERE x.tenant_id=%(tenant_id)s AND x.journey_id IN (
                    SELECT DISTINCT e.journey_id FROM auditcore.p2_document_queue q
                    JOIN auditcore.evidence e ON e.tenant_id=q.tenant_id AND e.di_document_id=q.di_document_id
                    WHERE q.tenant_id=%(tenant_id)s AND q.queue_status='SYNCING_TO_AUDIT_CORE'
                      AND q.updated_at_utc < now() - interval '2 hours' AND e.journey_id<>q.journey_id)
                GROUP BY 1, 2, 3 ORDER BY pages DESC""", {}))
            show(f"{tenant_id}: how many other carried pages wait the same way (any age)", tenant_q(conn, tenant_id, """
                SELECT count(*) AS pages, count(DISTINCT q.journey_id) AS bookings, min(q.created_at_utc) AS oldest
                FROM auditcore.p2_document_queue q
                JOIN auditcore.evidence e ON e.tenant_id=q.tenant_id AND e.di_document_id=q.di_document_id
                WHERE q.tenant_id=%(tenant_id)s AND q.queue_status = ANY(%(active)s) AND e.journey_id<>q.journey_id""",
                {"active": list(ACTIVE_PAGE)}))
        show("biggest tables", q(conn, """
            SELECT n.nspname || '.' || c.relname AS table_name,
                   pg_size_pretty(pg_total_relation_size(c.oid)) AS total,
                   pg_size_pretty(pg_relation_size(c.oid)) AS heap,
                   pg_size_pretty(pg_total_relation_size(c.oid) - pg_relation_size(c.oid)
                                  - pg_indexes_size(c.oid)) AS toast,
                   c.reltuples::bigint AS rows
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind = 'r' AND n.nspname NOT IN ('pg_catalog','information_schema')
            ORDER BY pg_total_relation_size(c.oid) DESC LIMIT 20"""))
        show("tables read most (rows read by sequential scans)", q(conn, """
            SELECT schemaname || '.' || relname AS table_name, seq_scan, seq_tup_read, idx_scan, idx_tup_fetch,
                   n_live_tup, n_dead_tup
            FROM pg_stat_user_tables ORDER BY seq_tup_read DESC LIMIT 20"""))


if __name__ == "__main__":
    main()
