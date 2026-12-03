"""Read-only: what one uploaded file costs in checks and database work (3 Dec 2026).

Product owner: the office works 10:30 to 19:00 and document upload is the primary work.
Counts only; no customer data. Never writes.
"""
from __future__ import annotations

import os

import psycopg
from psycopg.rows import dict_row


def show(conn, tenant: str | None, title: str, sql: str, params: dict | None = None) -> None:
    print(f"\n===== {title}")
    try:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            if tenant is None:
                conn.execute("SELECT set_config('app.platform_super_admin', 'true', true)")
            else:
                conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant,))
            for row in conn.execute(sql, {**(params or {}), "t": tenant}).fetchall():
                print(" | ".join(f"{k}={v}" for k, v in row.items()))
    except Exception as exc:  # noqa: BLE001
        print(f"not available: {type(exc).__name__}: {str(exc)[:200]}")


def main() -> None:
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        with conn.transaction():
            conn.execute("SELECT set_config('app.platform_super_admin', 'true', true)")
            tenants = [r["tenant_id"] for r in conn.execute(
                "SELECT DISTINCT tenant_id FROM auditcore.projects WHERE project_status='ACTIVE'").fetchall()]
        for t in tenants:
            with conn.transaction():
                conn.execute("SELECT set_config('app.tenant_id', %s, true)", (t,))
                n = conn.execute("SELECT count(*) AS n FROM auditcore.p2_upload_batches WHERE tenant_id=%s "
                                 "AND created_at_utc > now() - interval '3 days'", (t,)).fetchone()["n"]
            if not n:
                continue
            show(conn, t, f"{t}: files uploaded by hour of day (IST), last 7 days", """
                SELECT extract(hour FROM created_at_utc AT TIME ZONE 'Asia/Kolkata')::int AS hour_ist,
                       count(*) AS files, COALESCE(sum(page_count), 0) AS pages, count(DISTINCT journey_id) AS bookings,
                       count(DISTINCT uploaded_by_actor_id) AS people
                FROM auditcore.p2_upload_batches
                WHERE tenant_id=%(t)s AND created_at_utc > now() - interval '7 days' AND batch_status <> 'AWAITING_UPLOAD'
                GROUP BY 1 ORDER BY 1""")
            show(conn, t, f"{t}: checks run by hour of day (IST), last 7 days", """
                SELECT extract(hour FROM evaluated_at_utc AT TIME ZONE 'Asia/Kolkata')::int AS hour_ist,
                       count(*) AS checks_run, count(DISTINCT journey_id) AS bookings
                FROM auditcore.rule_executions
                WHERE tenant_id=%(t)s AND evaluated_at_utc > now() - interval '7 days'
                GROUP BY 1 ORDER BY 1""")
            show(conn, t, f"{t}: yesterday (2 Dec IST) -- uploads against the work they set off", """
                WITH day AS (SELECT TIMESTAMPTZ '2026-12-01 18:30+00' AS a, TIMESTAMPTZ '2026-12-02 18:30+00' AS b),
                up AS (SELECT count(*) AS files, COALESCE(sum(page_count), 0) AS pages, count(DISTINCT journey_id) AS bookings
                       FROM auditcore.p2_upload_batches, day
                       WHERE tenant_id=%(t)s AND created_at_utc >= a AND created_at_utc < b AND batch_status <> 'AWAITING_UPLOAD'),
                ex AS (SELECT count(*) AS checks_run, count(DISTINCT journey_id) AS bookings_checked,
                              count(DISTINCT rule_code) AS different_checks,
                              count(DISTINCT (journey_id, correlation_id)) AS check_rounds
                       FROM auditcore.rule_executions, day
                       WHERE tenant_id=%(t)s AND evaluated_at_utc >= a AND evaluated_at_utc < b)
                SELECT up.files, up.pages, up.bookings AS bookings_uploaded_to, ex.checks_run, ex.bookings_checked,
                       ex.different_checks, ex.check_rounds,
                       round(ex.checks_run::numeric / NULLIF(up.files, 0)) AS checks_per_file,
                       round(ex.check_rounds::numeric / NULLIF(up.files, 0), 1) AS rounds_per_file
                FROM up, ex""")
            show(conn, t, f"{t}: yesterday -- how many times one booking was checked, for bookings uploaded to that day", """
                WITH day AS (SELECT TIMESTAMPTZ '2026-12-01 18:30+00' AS a, TIMESTAMPTZ '2026-12-02 18:30+00' AS b),
                up AS (SELECT journey_id, count(*) AS files, COALESCE(sum(page_count), 0) AS pages
                       FROM auditcore.p2_upload_batches, day
                       WHERE tenant_id=%(t)s AND created_at_utc >= a AND created_at_utc < b AND batch_status <> 'AWAITING_UPLOAD'
                       GROUP BY 1),
                ex AS (SELECT e.journey_id, count(*) AS checks_run, count(DISTINCT e.rule_code) AS different_checks,
                              max(per.n) AS most_runs_of_one_check
                       FROM auditcore.rule_executions e
                       JOIN (SELECT journey_id, rule_code, count(*) AS n FROM auditcore.rule_executions, day
                             WHERE tenant_id=%(t)s AND evaluated_at_utc >= a AND evaluated_at_utc < b GROUP BY 1, 2) per
                         ON per.journey_id = e.journey_id AND per.rule_code = e.rule_code, day
                       WHERE e.tenant_id=%(t)s AND e.evaluated_at_utc >= a AND e.evaluated_at_utc < b GROUP BY 1)
                SELECT count(*) AS bookings, round(avg(up.files), 1) AS files_each, round(avg(up.pages), 1) AS pages_each,
                       round(avg(ex.checks_run)) AS checks_run_each, round(avg(ex.different_checks)) AS different_checks_each,
                       round(avg(ex.most_runs_of_one_check), 1) AS times_the_same_check_ran,
                       max(ex.most_runs_of_one_check) AS worst
                FROM up JOIN ex USING (journey_id)""")
            show(conn, t, f"{t}: yesterday -- checks run on bookings nobody uploaded to that day", """
                WITH day AS (SELECT TIMESTAMPTZ '2026-12-01 18:30+00' AS a, TIMESTAMPTZ '2026-12-02 18:30+00' AS b)
                SELECT e.triggering_event, count(*) AS checks_run, count(DISTINCT e.journey_id) AS bookings
                FROM auditcore.rule_executions e, day
                WHERE e.tenant_id=%(t)s AND e.evaluated_at_utc >= a AND e.evaluated_at_utc < b
                  AND NOT EXISTS (SELECT 1 FROM auditcore.p2_upload_batches ub WHERE ub.tenant_id=e.tenant_id
                                  AND ub.journey_id=e.journey_id AND ub.created_at_utc >= a AND ub.created_at_utc < b)
                GROUP BY 1 ORDER BY 2 DESC LIMIT 12""")
            show(conn, t, f"{t}: yesterday -- work items by type (rows touched that day; runs = claims over their life)", """
                SELECT work_type, count(*) AS items, sum(claim_count) AS runs, count(DISTINCT journey_id) AS bookings
                FROM auditcore.p2_work_queue
                WHERE tenant_id=%(t)s AND updated_at_utc >= '2026-12-01 18:30+00' AND updated_at_utc < '2026-12-02 18:30+00'
                GROUP BY 1 ORDER BY 3 DESC""")


if __name__ == "__main__":
    main()
