"""Read-only: what holds the Neon compute size up when the database is not busy (3 Dec 2026).

Counts and sizes only; no customer data. Never writes.
"""
from __future__ import annotations

import os

import psycopg
from psycopg.rows import dict_row


def show(conn, title: str, sql: str) -> None:
    print(f"\n===== {title}")
    try:
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            for row in conn.execute(sql).fetchall():
                print(" | ".join(f"{k}={v}" for k, v in row.items()))
    except Exception as exc:  # noqa: BLE001 - one section failing must not hide the others
        print(f"not available: {type(exc).__name__}: {str(exc)[:200]}")


def main() -> None:
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        show(conn, "memory settings", """
            SELECT name, setting, unit FROM pg_settings
            WHERE name IN ('shared_buffers','max_connections','work_mem','maintenance_work_mem',
                           'neon.file_cache_size_limit','neon.max_file_cache_size','effective_cache_size')
            ORDER BY name""")
        show(conn, "connections by role, application and state", """
            SELECT usename AS role, COALESCE(NULLIF(application_name, ''), '-') AS app, state, count(*) AS n,
                   round(avg(extract(epoch FROM now() - backend_start)) / 60) AS avg_age_min,
                   round(avg(extract(epoch FROM now() - state_change))) AS avg_idle_s,
                   count(DISTINCT client_addr) AS clients
            FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()
            GROUP BY 1, 2, 3 ORDER BY n DESC""")
        show(conn, "connections by client address (which service holds them)", """
            SELECT usename AS role, md5(host(client_addr))::text AS client, count(*) AS n,
                   count(*) FILTER (WHERE state = 'idle') AS idle,
                   count(*) FILTER (WHERE state = 'idle' AND state_change < now() - interval '5 minutes') AS idle_over_5_min
            FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()
            GROUP BY 1, 2 ORDER BY n DESC LIMIT 20""")
        show(conn, "where the neon functions live", """
            SELECT n.nspname AS schema, p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE p.proname LIKE 'approximate_working_set%' OR p.proname LIKE '%lfc%' OR p.proname LIKE 'local_cache%'
            ORDER BY 1, 2""")
        schema = None
        try:
            row = conn.execute("SELECT n.nspname AS s FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                               "WHERE p.proname = 'approximate_working_set_size_seconds' LIMIT 1").fetchone()
            schema = row["s"] if row else None
        except Exception:  # noqa: BLE001
            schema = None
        if schema:
            show(conn, "working set the autoscaler sizes for (MB)", f"""
                SELECT round({schema}.approximate_working_set_size_seconds(60) * 8 / 1024.0) AS last_1_min,
                       round({schema}.approximate_working_set_size_seconds(300) * 8 / 1024.0) AS last_5_min,
                       round({schema}.approximate_working_set_size_seconds(900) * 8 / 1024.0) AS last_15_min,
                       round({schema}.approximate_working_set_size_seconds(3600) * 8 / 1024.0) AS last_60_min""")
            show(conn, "local file cache", f"SELECT * FROM {schema}.neon_lfc_stats")
        show(conn, "tables read most from outside the buffer cache", """
            SELECT relname, pg_size_pretty(pg_total_relation_size(relid)) AS size, seq_scan, idx_scan,
                   pg_size_pretty(heap_blks_read * 8192) AS heap_read, pg_size_pretty(idx_blks_read * 8192) AS index_read
            FROM pg_statio_user_tables JOIN pg_stat_user_tables USING (relid, relname, schemaname)
            ORDER BY heap_blks_read + idx_blks_read DESC LIMIT 12""")
        show(conn, "installed extensions", "SELECT extname, extversion FROM pg_extension ORDER BY 1")
        show(conn, "database size and cache hit", """
            SELECT pg_size_pretty(pg_database_size(current_database())) AS size,
                   round(100.0 * blks_hit / NULLIF(blks_hit + blks_read, 0), 2) AS buffer_hit_pct,
                   blks_read, blks_hit, stats_reset FROM pg_stat_database WHERE datname = current_database()""")


if __name__ == "__main__":
    main()
