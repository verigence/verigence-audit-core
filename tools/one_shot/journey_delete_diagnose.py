"""Read-only: why a duplicate copy's deletion fails and what it leaves behind (2 Dec 2026).

Counts only; no customer data (no names, numbers or references are selected). Never writes.

    DATABASE_URL=... python tools/one_shot/journey_delete_diagnose.py
"""
from __future__ import annotations

import os
import re

import psycopg
from psycopg.rows import dict_row

WATCHED = "ea8e46b0-648f-4fad-b4d4-d7480429591c"  # the 27 Nov duplicate copy never deleted
_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def mask(value: object) -> str:
    text = _ID.sub("<id>", " ".join(str(value).split()))
    text = re.sub(r"'[^']*'", "'<text>'", text)
    return re.sub(r"\d{6,}", "#", text)[:260]


def show(title: str, rows: list[dict]) -> None:
    print(f"\n===== {title} ({len(rows)})")
    for row in rows:
        print(" | ".join(f"{k}={mask(v)}" for k, v in row.items()))


def tenant_q(conn, tenant_id: str, sql: str, params: dict | None = None) -> list[dict]:
    try:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))
            return conn.execute(sql, {**(params or {}), "tenant_id": tenant_id}).fetchall()
    except Exception as exc:  # noqa: BLE001 - one section failing must not hide the others
        return [{"error": f"{type(exc).__name__}: {str(exc)[:300]}"}]


def admin_q(conn, sql: str, params: dict | None = None) -> list[dict]:
    try:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SELECT set_config('app.platform_super_admin', 'true', true)")
            return conn.execute(sql, params or {}).fetchall()
    except Exception as exc:  # noqa: BLE001
        return [{"error": f"{type(exc).__name__}: {str(exc)[:300]}"}]


def main() -> None:
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        show("settings", admin_q(conn, "SELECT current_user AS role, current_setting('statement_timeout') AS statement_timeout, "
                                       "current_setting('lock_timeout') AS lock_timeout"))
        show("worker jobs, last 3 days, by kind and status", admin_q(conn, """
            SELECT job_kind, status, count(*) AS jobs, count(DISTINCT tag) AS labels,
                   round(avg(extract(epoch FROM (COALESCE(finished_at_utc, now()) - started_at_utc)))) AS avg_seconds
            FROM auditcore.p2_worker_jobs WHERE requested_at_utc > now() - interval '3 days'
            GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 30"""))
        show("worker jobs of one kind and label that ran at the same time, last 7 days", admin_q(conn, """
            SELECT a.job_kind, count(*) AS overlapping_pairs, count(DISTINCT a.tag) AS labels,
                   count(*) FILTER (WHERE a.worker_id <> b.worker_id) AS on_two_workers,
                   min(a.started_at_utc) AS first, max(a.started_at_utc) AS last
            FROM auditcore.p2_worker_jobs a
            JOIN auditcore.p2_worker_jobs b
              ON b.job_kind = a.job_kind AND b.tag = a.tag AND b.job_id > a.job_id
             AND b.started_at_utc < COALESCE(a.finished_at_utc, now())
             AND a.started_at_utc < COALESCE(b.finished_at_utc, now())
            WHERE a.requested_at_utc > now() - interval '7 days' AND a.started_at_utc IS NOT NULL
              AND b.started_at_utc IS NOT NULL
            GROUP BY 1 ORDER BY 2 DESC"""))
        tenants = [r["tenant_id"] for r in admin_q(conn, "SELECT DISTINCT tenant_id FROM auditcore.projects "
                                                         "WHERE project_status='ACTIVE'") if "tenant_id" in r]
        print(f"\nactive Projects: {len(tenants)}")
        for t in tenants:
            rows = tenant_q(conn, t, "SELECT count(*) AS n FROM auditcore.p2_journey_deletions WHERE tenant_id=%(tenant_id)s "
                                     "AND requested_at_utc > now() - interval '14 days'")
            if not rows or not rows[0].get("n"):
                continue
            show(f"{t}: deletion attempts, last 14 days, by day (IST), who, kind, status", tenant_q(conn, t, """
                SELECT (requested_at_utc AT TIME ZONE 'Asia/Kolkata')::date AS day, deleted_by_role AS who,
                       COALESCE(deletion_kind, '-') AS kind, deletion_status AS status, count(*) AS attempts,
                       count(DISTINCT journey_id) AS journeys
                FROM auditcore.p2_journey_deletions
                WHERE tenant_id=%(tenant_id)s AND requested_at_utc > now() - interval '14 days'
                GROUP BY 1, 2, 3, 4 ORDER BY 1 DESC, 5 DESC LIMIT 80"""))
            show(f"{t}: failed attempts, last 14 days, by reason recorded", tenant_q(conn, t, """
                SELECT COALESCE(deletion_kind, '-') AS kind, failure_detail, count(*) AS attempts,
                       count(DISTINCT journey_id) AS journeys
                FROM auditcore.p2_journey_deletions
                WHERE tenant_id=%(tenant_id)s AND requested_at_utc > now() - interval '14 days'
                  AND deletion_status='FAILED'
                GROUP BY 1, 2 ORDER BY 3 DESC"""))
            show(f"{t}: attempts on one journey started within 2 minutes of each other, last 14 days", tenant_q(conn, t, """
                SELECT COALESCE(a.deletion_kind, '-') AS kind, count(*) AS close_pairs,
                       count(DISTINCT a.journey_id) AS journeys
                FROM auditcore.p2_journey_deletions a
                JOIN auditcore.p2_journey_deletions b
                  ON b.tenant_id=a.tenant_id AND b.journey_id=a.journey_id AND b.deletion_id <> a.deletion_id
                 AND b.requested_at_utc > a.requested_at_utc
                 AND b.requested_at_utc < a.requested_at_utc + interval '2 minutes'
                WHERE a.tenant_id=%(tenant_id)s AND a.requested_at_utc > now() - interval '14 days'
                GROUP BY 1 ORDER BY 2 DESC"""))
            show(f"{t}: journeys a system deletion began on that are still there (all time)", tenant_q(conn, t, """
                WITH d AS (
                    SELECT journey_id, COALESCE(max(deletion_kind), '-') AS kind, count(*) AS attempts,
                           count(*) FILTER (WHERE deletion_status='FAILED') AS failed,
                           count(*) FILTER (WHERE deletion_status='STARTED') AS started,
                           max(di_documents_deleted) AS di_gone, max(r2_objects_deleted) AS files_gone,
                           min(requested_at_utc) AS first_try, max(requested_at_utc) AS last_try
                    FROM auditcore.p2_journey_deletions
                    WHERE tenant_id=%(tenant_id)s AND deleted_by_role='SYSTEM'
                    GROUP BY 1
                    HAVING NOT bool_or(deletion_status='COMPLETED')
                )
                SELECT d.kind, count(*) AS journeys, sum(d.attempts) AS attempts, sum(d.failed) AS failed,
                       sum(d.started) AS left_started,
                       count(*) FILTER (WHERE d.di_gone > 0 OR d.files_gone > 0) AS documents_or_files_already_removed,
                       min(d.first_try) AS oldest, max(d.last_try) AS newest
                FROM d JOIN auditcore.journeys j ON j.tenant_id=%(tenant_id)s AND j.journey_id=d.journey_id
                GROUP BY 1 ORDER BY 2 DESC"""))
            show(f"{t}: the 27 Nov copy -- its deletion attempts", tenant_q(conn, t, """
                SELECT deleted_by_role AS who, COALESCE(deletion_kind, '-') AS kind, deletion_status AS status,
                       requested_at_utc, completed_at_utc, document_count, di_documents_deleted, r2_objects_deleted,
                       failure_detail, left(correlation_id, 16) AS correlation
                FROM auditcore.p2_journey_deletions
                WHERE tenant_id=%(tenant_id)s AND journey_id=%(j)s ORDER BY requested_at_utc""", {"j": WATCHED}))
            show(f"{t}: the 27 Nov copy -- its work items", tenant_q(conn, t, """
                SELECT work_type, work_status, attempt_count, claim_count, created_at_utc, updated_at_utc,
                       left(COALESCE(last_error, ''), 200) AS last_error
                FROM auditcore.p2_work_queue
                WHERE tenant_id=%(tenant_id)s AND journey_id=%(j)s ORDER BY updated_at_utc DESC LIMIT 15""", {"j": WATCHED}))
            show(f"{t}: the 27 Nov copy -- bulk upload files", tenant_q(conn, t, """
                SELECT outcome, count(*) AS files, min(created_at_utc) AS first, max(updated_at_utc) AS last,
                       (placed_journey_id = journey_id) AS placed_on_itself,
                       regexp_replace(regexp_replace(max(detail), '[A-Z]{2,}[-/][A-Za-z0-9/-]+', '<ref>', 'g'),
                                      '[0-9]{4,}', '#', 'g') AS detail
                FROM auditcore.p2_bulk_files WHERE tenant_id=%(tenant_id)s AND journey_id=%(j)s
                GROUP BY 1, placed_journey_id, journey_id""", {"j": WATCHED}))
            show(f"{t}: the 27 Nov copy -- same-file alerts and carried pages", tenant_q(conn, t, """
                SELECT 'pages still on the copy' AS what, count(*) AS n, min(q.created_at_utc) AS first,
                       max(q.updated_at_utc) AS last, string_agg(DISTINCT q.queue_status, ',') AS states
                FROM auditcore.p2_document_queue q WHERE q.tenant_id=%(tenant_id)s AND q.journey_id=%(j)s
                UNION ALL
                SELECT 'evidence still on the copy', count(*), min(e.linked_at_utc), max(e.linked_at_utc), NULL
                FROM auditcore.evidence e WHERE e.tenant_id=%(tenant_id)s AND e.journey_id=%(j)s
                UNION ALL
                SELECT 'pages elsewhere whose evidence is on the copy', count(*), min(q.created_at_utc),
                       max(q.updated_at_utc), string_agg(DISTINCT q.queue_status, ',')
                FROM auditcore.p2_document_queue q
                JOIN auditcore.evidence e ON e.tenant_id=q.tenant_id AND e.di_document_id=q.di_document_id
                WHERE q.tenant_id=%(tenant_id)s AND e.journey_id=%(j)s AND q.journey_id <> %(j)s""", {"j": WATCHED}))
            show(f"{t}: bulk settle runs of the copy's drop on 27 Nov", tenant_q(conn, t, """
                SELECT w.status, w.worker_id, w.started_at_utc, w.finished_at_utc
                FROM auditcore.p2_worker_jobs w
                WHERE w.job_kind='BULK_SETTLE' AND w.tag = %(tenant_id)s || ':' || (
                        SELECT bulk_id::text FROM auditcore.p2_bulk_files
                        WHERE tenant_id=%(tenant_id)s AND journey_id=%(j)s LIMIT 1)
                  AND w.started_at_utc BETWEEN '2026-11-27 06:40+00' AND '2026-11-27 07:10+00'
                ORDER BY w.started_at_utc LIMIT 40""", {"j": WATCHED}))


if __name__ == "__main__":
    main()
