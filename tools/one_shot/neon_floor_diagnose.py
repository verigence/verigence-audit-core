"""Read-only: what holds the Neon compute size up when the database is not busy (3 Dec 2026).

Counts and sizes only; no customer data. Never writes.
"""
from __future__ import annotations

import os
import time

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


TABLES = ('journey_document_extracted_fields', 'document_field_values', 'p2_tasks', 'p2_activity_events',
          'extracted_facts', 'p2_document_queue', 'p2_work_queue', 'evidence', 'invoice_review_values',
          'p2_dms_dump_rows', 'p2_upload_batches', 'rule_executions')


def scans(conn) -> dict[str, dict]:
    with conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        return {r["relname"]: r for r in conn.execute("""
            SELECT s.relname, s.seq_scan, s.seq_tup_read, s.idx_scan, io.heap_blks_read, io.heap_blks_hit,
                   pg_relation_size(s.relid) AS heap_bytes
            FROM pg_stat_user_tables s JOIN pg_statio_user_tables io USING (relid)
            WHERE s.schemaname = 'auditcore'""").fetchall()}


def scan_sample(conn, seconds: int) -> None:
    before = scans(conn)
    time.sleep(seconds)
    after = scans(conn)
    rows = []
    for name, b in after.items():
        a = before.get(name)
        if not a:
            continue
        d = {k: (b[k] or 0) - (a[k] or 0) for k in ("seq_scan", "seq_tup_read", "idx_scan", "heap_blks_read", "heap_blks_hit")}
        if d["seq_scan"] or d["heap_blks_read"]:
            rows.append((name, d, b["heap_bytes"]))
    print(f"\n===== {seconds} second sample: full-table reads and reads from outside the buffer cache")
    for name, d, size in sorted(rows, key=lambda r: -(r[1]["seq_scan"] * r[2] + r[1]["heap_blks_read"] * 8192))[:22]:
        print(f"{name}: table={size / 1e6:.0f}MB full_scans={d['seq_scan']} rows_read_by_them={d['seq_tup_read']} "
              f"index_scans={d['idx_scan']} read_outside_buffers={d['heap_blks_read'] * 8192 / 1e6:.0f}MB "
              f"read_in_buffers={d['heap_blks_hit'] * 8192 / 1e6:.0f}MB")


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


def part_two() -> None:
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        scan_sample(conn, int(os.environ.get("SAMPLE_SECONDS", "150")))
        show(conn, "since 27 Nov: statements that read most from outside the buffer cache", """
            SELECT calls, round(total_exec_time / 1000) AS total_s, round(mean_exec_time::numeric, 1) AS mean_ms,
                   pg_size_pretty(shared_blks_read * 8192) AS read_outside, pg_size_pretty(shared_blks_hit * 8192) AS read_in_buffers,
                   round((shared_blks_read + shared_blks_hit) * 8.0 / 1024 / GREATEST(calls, 1), 1) AS mb_per_call, rows,
                   left(regexp_replace(query, '\\s+', ' ', 'g'), 330) AS statement
            FROM public.pg_stat_statements
            ORDER BY shared_blks_read DESC LIMIT 14""")
        show(conn, "since 27 Nov: statements that take most database time", """
            SELECT calls, round(total_exec_time / 1000) AS total_s, round(mean_exec_time::numeric, 1) AS mean_ms,
                   round((shared_blks_read + shared_blks_hit) * 8.0 / 1024 / GREATEST(calls, 1), 1) AS mb_per_call, rows,
                   left(regexp_replace(query, '\\s+', ' ', 'g'), 330) AS statement
            FROM public.pg_stat_statements
            ORDER BY total_exec_time DESC LIMIT 14""")
        show(conn, "indexes on the most-read tables", f"""
            SELECT tablename, indexname, regexp_replace(indexdef, '^.* USING ', '') AS definition
            FROM pg_indexes WHERE schemaname = 'auditcore' AND tablename IN {TABLES[:5]!r}
            ORDER BY 1, 2""")


def part_three() -> None:
    """Who runs the whole-dealership reads: by database role, and what the worker ran since it woke."""
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        show(conn, "the whole-dealership reads, by role that ran them (since the database last started)", """
            SELECT r.rolname AS role, s.calls, round(s.total_exec_time / 1000) AS total_s,
                   round((s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1024 / GREATEST(s.calls, 1)) AS mb_per_call,
                   s.rows / GREATEST(s.calls, 1) AS rows_per_call,
                   left(regexp_replace(s.query, '\\s+', ' ', 'g'), 90) AS statement
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            WHERE (s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1024 / GREATEST(s.calls, 1) > 150
            ORDER BY (s.shared_blks_read + s.shared_blks_hit) DESC LIMIT 25""")
        show(conn, "all statements by role (since the database last started)", """
            SELECT r.rolname AS role, sum(s.calls) AS calls, round(sum(s.total_exec_time) / 1000) AS total_s,
                   pg_size_pretty(sum(s.shared_blks_read + s.shared_blks_hit) * 8192) AS pages_read
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid GROUP BY 1 ORDER BY 3 DESC""")
        try:
            with conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                conn.execute("SELECT set_config('app.platform_super_admin', 'true', true)")
                print("\n===== worker jobs since 02:20 UTC today")
                for r in conn.execute("""
                        SELECT job_kind, status, count(*) AS jobs, min(started_at_utc) AS first, max(finished_at_utc) AS last,
                               round(sum(extract(epoch FROM (COALESCE(finished_at_utc, now()) - started_at_utc)))) AS seconds
                        FROM auditcore.p2_worker_jobs WHERE requested_at_utc > '2026-12-03 02:20+00' OR status = 'RUNNING'
                        GROUP BY 1, 2 ORDER BY 6 DESC NULLS LAST""").fetchall():
                    print(" | ".join(f"{k}={v}" for k, v in r.items()))
        except Exception as exc:  # noqa: BLE001
            print(f"not available: {type(exc).__name__}: {str(exc)[:200]}")


def part_four() -> None:
    """What the application itself asks the database again and again (3 Dec 2026)."""
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        show(conn, "statistics cover", "SELECT now() AS now_utc, (SELECT min(backend_start) FROM pg_stat_activity) AS oldest_backend")
        base = """
            SELECT s.calls, round(s.total_exec_time / 1000) AS total_s, round(s.mean_exec_time::numeric, 1) AS mean_ms,
                   s.rows / GREATEST(s.calls, 1) AS rows_per_call,
                   round((s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1024 / GREATEST(s.calls, 1), 1) AS mb_per_call,
                   left(regexp_replace(s.query, '\\s+', ' ', 'g'), 420) AS statement
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            WHERE r.rolname = 'audit_core_runtime'
              AND s.query !~* '^(begin|commit|rollback|set |select set_config|show )'
        """
        show(conn, "application: statements taking most database time", base + " ORDER BY s.total_exec_time DESC LIMIT 40")
        show(conn, "application: statements called most", base + " ORDER BY s.calls DESC LIMIT 28")
        show(conn, "application: totals", """
            SELECT sum(s.calls) AS calls, round(sum(s.total_exec_time) / 1000) AS total_s,
                   sum(s.calls) FILTER (WHERE s.query ~* '^(begin|commit|rollback|select set_config)') AS wrapper_calls
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid WHERE r.rolname = 'audit_core_runtime'""")


def part_five() -> None:
    """The duplicate lookups in real use: the statements before migration 0269 and after."""
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        show(conn, "duplicate lookups as the application ran them (old and new statements)", """
            SELECT CASE WHEN s.query ~ 'duplicate_shar' THEN 'function (0270)' WHEN s.query ~ 'UNION' THEN 'indexes (0269)' ELSE 'before' END AS statement,
                   CASE WHEN s.query ~ 'AS kind|v\\.kind|duplicate_shared_numbers' THEN 'same number' ELSE 'same customer' END AS lookup,
                   s.calls, round((s.total_exec_time / 1000)::numeric, 1) AS total_s, round(s.mean_exec_time::numeric, 1) AS mean_ms,
                   round(s.min_exec_time::numeric, 1) AS best_ms, round(s.max_exec_time::numeric) AS worst_ms, round(s.stddev_exec_time::numeric) AS spread_ms, s.plans, round(s.mean_plan_time::numeric, 1) AS mean_plan_ms,
                   round((s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1024 / GREATEST(s.calls, 1), 1) AS mb_per_call,
                   s.rows / GREATEST(s.calls, 1) AS rows_per_call
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            WHERE r.rolname = 'audit_core_runtime'
              AND (s.query ~ '^\\s*SELECT DISTINCT v\\.journey_id, v\\.kind, v\\.number'
                   OR s.query ~ '^\\s*SELECT k\\.journey_id\\s+FROM auditcore\\.journey_document_extracted_fields k'
                   OR s.query ~ 'auditcore\\.duplicate_shar(ing_journeys|ed_numbers)\\(')
            ORDER BY 2, 1""")
        show(conn, "application totals now", """
            SELECT now() AS now_utc, sum(s.calls) AS calls, round(sum(s.total_exec_time) / 1000) AS total_s
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid WHERE r.rolname = 'audit_core_runtime'""")


def part_six() -> None:
    """What fills the local file cache, by table and index (3 Dec 2026). Sizes only."""
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        show(conn, "working set the autoscaler sizes for (MB)", """
            SELECT now() AS now_utc, round(public.approximate_working_set_size_seconds(60) * 8 / 1024.0) AS last_1_min,
                   round(public.approximate_working_set_size_seconds(300) * 8 / 1024.0) AS last_5_min,
                   round(public.approximate_working_set_size_seconds(900) * 8 / 1024.0) AS last_15_min,
                   round(public.approximate_working_set_size_seconds(3600) * 8 / 1024.0) AS last_60_min""")
        show(conn, "local file cache by table and index (MB held, top 30)", """
            SELECT COALESCE(n.nspname || '.' || c.relname, 'other ' || l.relfilenode::text) AS relation,
                   CASE c.relkind WHEN 'r' THEN 'table' WHEN 'i' THEN 'index' WHEN 't' THEN 'toast' ELSE COALESCE(c.relkind::text, '?') END AS kind,
                   round(count(*) * 8 / 1024.0) AS cached_mb,
                   round(pg_relation_size(c.oid) / 1048576.0) AS size_mb,
                   round(sum(l.accesscount) / GREATEST(count(*), 1)::numeric, 1) AS mean_uses
            FROM public.local_cache l
            LEFT JOIN pg_class c ON c.relfilenode = l.relfilenode
            LEFT JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE l.reldatabase IN (0, (SELECT oid FROM pg_database WHERE datname = current_database()))
            GROUP BY 1, 2, c.oid ORDER BY count(*) DESC LIMIT 30""")
        show(conn, "local file cache in all", "SELECT round(count(*) * 8 / 1024.0) AS cached_mb, count(DISTINCT relfilenode) AS relations FROM public.local_cache")
        show(conn, "connections", """
            SELECT usename AS role, count(*) AS n, count(*) FILTER (WHERE state = 'idle' AND state_change < now() - interval '5 minutes') AS idle_over_5_min
            FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid() GROUP BY 1 ORDER BY 2 DESC""")


def part_seven() -> None:
    """Who reads whole tables: full scans by table, and statements by pages touched, any role."""
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        show(conn, "tables by rows read in full scans (since the database woke)", """
            SELECT schemaname || '.' || relname AS relation, seq_scan, seq_tup_read, idx_scan,
                   round(pg_relation_size(relid) / 1048576.0) AS size_mb, n_live_tup, n_dead_tup, last_seq_scan
            FROM pg_stat_user_tables ORDER BY seq_scan * pg_relation_size(relid) DESC LIMIT 16""")
        show(conn, "statements by pages touched, any role (top 26)", """
            SELECT r.rolname AS role, s.calls, round(s.total_exec_time / 1000) AS total_s, round(s.mean_exec_time::numeric, 1) AS mean_ms,
                   round((s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1048576) AS gb_touched,
                   round((s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1024 / GREATEST(s.calls, 1), 1) AS mb_per_call,
                   round(s.shared_blks_read * 8.0 / 1024) AS mb_from_outside,
                   left(regexp_replace(s.query, '\\s+', ' ', 'g'), 300) AS statement
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            ORDER BY s.shared_blks_read + s.shared_blks_hit DESC LIMIT 26""")
        show(conn, "statements naming the activity events or the DI field values, by pages touched", """
            SELECT r.rolname AS role, s.calls, round(s.mean_exec_time::numeric, 1) AS mean_ms,
                   round((s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1024 / GREATEST(s.calls, 1), 1) AS mb_per_call,
                   left(regexp_replace(s.query, '\\s+', ' ', 'g'), 300) AS statement
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            WHERE s.query ~* 'p2_activity_events|document_field_values'
              AND (s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1024 / GREATEST(s.calls, 1) > 20
            ORDER BY s.shared_blks_read + s.shared_blks_hit DESC LIMIT 16""")
        show(conn, "sizes: tables with dead rows or bloat signs", """
            SELECT schemaname || '.' || relname AS relation, round(pg_relation_size(relid) / 1048576.0) AS size_mb,
                   n_live_tup, n_dead_tup, round(pg_relation_size(relid) / GREATEST(n_live_tup, 1)::numeric) AS bytes_per_row,
                   last_autovacuum
            FROM pg_stat_user_tables WHERE relname IN ('p2_work_queue', 'p2_tasks', 'p2_document_queue', 'p2_activity_events',
                   'journey_document_extracted_fields', 'document_field_values', 'p2_control_state')""")


def part_eight() -> None:
    """Document Intelligence: what its deletes and reads scan in full, and which indexes exist."""
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        show(conn, "foreign keys whose child columns no index starts with (child table over 2 MB)", """
            SELECT c.conrelid::regclass::text AS child, c.confrelid::regclass::text AS parent, c.conname,
                   (SELECT string_agg(a.attname, ',' ORDER BY k.ord) FROM unnest(c.conkey) WITH ORDINALITY k(attnum, ord)
                    JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum) AS child_columns,
                   c.confdeltype AS on_delete, round(pg_relation_size(c.conrelid) / 1048576.0) AS child_mb
            FROM pg_constraint c
            WHERE c.contype = 'f' AND c.connamespace IN (SELECT oid FROM pg_namespace WHERE nspname IN ('docintel', 'auditcore'))
              AND pg_relation_size(c.conrelid) > 2 * 1048576
              AND NOT EXISTS (
                  SELECT 1 FROM pg_index i WHERE i.indrelid = c.conrelid AND i.indisvalid AND i.indpred IS NULL
                    AND (SELECT array_agg(x ORDER BY x) FROM unnest((i.indkey::int2[])[0:cardinality(c.conkey) - 1]) x)
                        = (SELECT array_agg(x ORDER BY x) FROM unnest(c.conkey) x))
            ORDER BY pg_relation_size(c.conrelid) DESC LIMIT 40""")
        show(conn, "indexes on the Document Intelligence tables its deletes name", """
            SELECT tablename, indexname, regexp_replace(indexdef, '^.* USING ', '') AS definition
            FROM pg_indexes WHERE schemaname = 'docintel'
              AND tablename IN ('extracted_facts', 'document_field_values', 'documents', 'document_artifacts',
                                'processor_invocations', 'processing_runs', 'validation_results', 'document_classifications')
            ORDER BY 1, 2""")
        show(conn, "Document Intelligence statements by pages touched (top 18)", """
            SELECT s.calls, round(s.total_exec_time / 1000) AS total_s, round(s.mean_exec_time::numeric, 1) AS mean_ms,
                   round((s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1024 / GREATEST(s.calls, 1), 1) AS mb_per_call,
                   round((s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1048576) AS gb_touched,
                   left(regexp_replace(s.query, '\\s+', ' ', 'g'), 260) AS statement
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            WHERE r.rolname = 'di_runtime' ORDER BY s.shared_blks_read + s.shared_blks_hit DESC LIMIT 18""")
        show(conn, "Document Intelligence totals", """
            SELECT sum(s.calls) AS calls, round(sum(s.total_exec_time) / 1000) AS total_s
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid WHERE r.rolname = 'di_runtime'""")
        show(conn, "full scans of Document Intelligence tables", """
            SELECT relname, seq_scan, seq_tup_read, idx_scan, round(pg_relation_size(relid) / 1048576.0) AS size_mb, last_seq_scan
            FROM pg_stat_user_tables WHERE schemaname = 'docintel' ORDER BY seq_tup_read DESC LIMIT 12""")
        show(conn, "row security on Document Intelligence tables", """
            SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'docintel' AND c.relkind = 'r' AND c.relname IN ('extracted_facts', 'document_field_values', 'documents')""")


def part_nine() -> None:
    """The work queue the worker polls: how many rows by state, and its indexes (counts only)."""
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        try:
            with conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                conn.execute("SELECT set_config('app.platform_super_admin', 'true', true)")
                print("\n===== work queue rows by state")
                for r in conn.execute("""
                        SELECT work_status, count(*) AS n,
                               count(*) FILTER (WHERE next_attempt_at_utc > now()) AS not_before_later,
                               count(*) FILTER (WHERE next_attempt_at_utc > now() + interval '1 hour') AS later_than_an_hour,
                               count(DISTINCT work_type) AS kinds, min(queued_at_utc)::date AS oldest
                        FROM auditcore.p2_work_queue GROUP BY 1 ORDER BY 2 DESC""").fetchall():
                    print(" | ".join(f"{k}={v}" for k, v in r.items()))
                print("\n===== waiting or running work by kind")
                for r in conn.execute("""
                        SELECT work_type, work_status, count(*) AS n,
                               count(*) FILTER (WHERE next_attempt_at_utc > now()) AS not_before_later
                        FROM auditcore.p2_work_queue WHERE work_status IN ('PENDING', 'RETRY_WAIT', 'CLAIMED', 'PROCESSING')
                        GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 14""").fetchall():
                    print(" | ".join(f"{k}={v}" for k, v in r.items()))
        except Exception as exc:  # noqa: BLE001
            print(f"not available: {type(exc).__name__}: {str(exc)[:200]}")
        show(conn, "indexes on the work queue", """
            SELECT indexname, regexp_replace(indexdef, '^.* USING ', '') AS definition,
                   pg_size_pretty(pg_relation_size((schemaname || '.' || indexname)::regclass)) AS size
            FROM pg_indexes WHERE schemaname = 'auditcore' AND tablename = 'p2_work_queue' ORDER BY 1""")


def part_ten() -> None:
    """After #1023: the dump reads, the names read and the upload summary, each statement text on its own."""
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        show(conn, "dump reads, names and upload summary by statement text and role", """
            SELECT r.rolname AS role,
                   CASE WHEN s.query ~ 'people_names' THEN 'names of people'
                        WHEN s.query ~ '^\\s*WITH up AS' THEN 'upload summary' || CASE WHEN s.query ~ 'UNION ALL' THEN ' (by index)' ELSE ' (before)' END
                        WHEN s.query ~ 'DISTINCT ON \\(f\\.journey_id, f\\.di_document_id, f\\.field_key\\)' THEN 'dump field copies'
                        WHEN s.query ~ 'DISTINCT ON \\(f\\.journey_id, f\\.di_document_id\\)\\s+CAST' THEN 'dump date copies'
                        ELSE 'newer dump dates' END
                     || CASE WHEN s.query ~ 'p2_dms|source_canonical_field_id' THEN CASE WHEN s.query ~ 'uuid\\[\\]' THEN ' (by id)' ELSE ' (as text)' END ELSE '' END AS statement,
                   s.calls, round(s.total_exec_time / 1000) AS total_s, round(s.mean_exec_time::numeric, 1) AS mean_ms,
                   round((s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1024 / GREATEST(s.calls, 1), 1) AS mb_per_call
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            WHERE s.query ~ 'FROM auditcore\\.people_names\\s+WHERE actor_id IN' OR s.query ~ '^\\s*WITH up AS'
               OR (s.query ~ 'DISTINCT ON \\(f\\.journey_id, f\\.di_document_id' AND s.query ~ 'source_canonical_field_id, f\\.source_fact_version')
               OR s.query ~ 'SELECT DISTINCT CAST\\(r\\.journey_id AS text\\) AS journey_id\\s+FROM auditcore\\.p2_dms_dump_rows'
            ORDER BY 2, 1, 3 DESC""")
        show(conn, "totals by role", """
            SELECT r.rolname AS role, now() AS now_utc, sum(s.calls) AS calls, round(sum(s.total_exec_time) / 1000) AS total_s
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid GROUP BY 1 ORDER BY 4 DESC LIMIT 4""")


def part_eleven() -> None:
    """After verigence-di 0071: its indexes, valid or not, and the migration recorded."""
    names = ["ix_document_field_values_document_fact", "ix_validation_results_document", "ix_document_classifications_document",
             "ix_document_artifacts_document_run", "ix_extracted_facts_run", "ix_extracted_facts_invocation",
             "ix_processor_invocations_run", "ix_validation_results_run", "ix_document_classifications_run",
             "ix_processing_runs_job", "ix_documents_duplicate_of", "ix_documents_replaces", "ix_documents_replaced_by",
             "ix_entity_links_document", "ix_integration_intake_events_document", "ix_document_field_values_verification",
             "ix_backout_jobs_job", "ix_processing_jobs_live", "ix_document_capture_v2_classification_live"]
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        rows = conn.execute("""
            SELECT c.relname AS name, i.indisvalid AS valid, i.indisready AS ready,
                   pg_size_pretty(pg_relation_size(c.oid)) AS size
            FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'docintel' AND c.relname = ANY(%s) ORDER BY 1""", (names,)).fetchall()
        print(f"\n===== Document Intelligence 0071 indexes: {len(rows)} of {len(names)} present, "
              f"{sum(1 for r in rows if r['valid'] and r['ready'])} valid")
        for r in rows:
            print(" | ".join(f"{k}={v}" for k, v in r.items()))
        print("missing:", sorted(set(names) - {r["name"] for r in rows}))
        try:
            print("migration recorded:", conn.execute("SELECT version_num FROM docintel.alembic_version").fetchall())
        except Exception as exc:  # noqa: BLE001
            print("migration table:", type(exc).__name__, str(exc)[:120])
        show(conn, "copy-event index of Audit Core 0271", """
            SELECT c.relname AS name, i.indisvalid AS valid, pg_size_pretty(pg_relation_size(c.oid)) AS size
            FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = 'ix_p2_activity_events_copied'""")


def part_twelve() -> None:
    """Evening idle: what touches pages when nobody is working. Two readings of the statement
    statistics five minutes apart; pages touched in between, by statement and role."""
    import time

    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    snap = """
        SELECT r.rolname AS role, s.queryid, s.calls, s.total_exec_time AS ms,
               s.shared_blks_hit + s.shared_blks_read AS pages, s.shared_blks_read AS from_outside,
               left(regexp_replace(s.query, '\\s+', ' ', 'g'), 210) AS statement
        FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid"""
    ws = """SELECT now() AS now_utc, round(public.approximate_working_set_size_seconds(60) * 8 / 1024.0) AS last_1_min,
                   round(public.approximate_working_set_size_seconds(300) * 8 / 1024.0) AS last_5_min,
                   round(public.approximate_working_set_size_seconds(900) * 8 / 1024.0) AS last_15_min,
                   round(public.approximate_working_set_size_seconds(3600) * 8 / 1024.0) AS last_60_min"""
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        show(conn, "working set at the start (MB)", ws)
        show(conn, "memory settings", """
            SELECT name, setting, unit FROM pg_settings
            WHERE name IN ('shared_buffers', 'neon.file_cache_size_limit', 'neon.max_file_cache_size', 'max_connections')""")
        show(conn, "connections by role", """
            SELECT usename AS role, count(*) AS n, count(*) FILTER (WHERE state = 'active') AS active,
                   count(*) FILTER (WHERE state = 'idle' AND state_change < now() - interval '5 minutes') AS idle_over_5_min
            FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid() GROUP BY 1 ORDER BY 2 DESC""")
        first = {(r["role"], r["queryid"]): r for r in conn.execute(snap).fetchall()}
        t0 = time.time()
    time.sleep(300)
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        second = conn.execute(snap).fetchall()
        seconds = time.time() - t0
        rows = []
        for r in second:
            a = first.get((r["role"], r["queryid"]))
            pages = r["pages"] - (a["pages"] if a else 0)
            calls = r["calls"] - (a["calls"] if a else 0)
            if calls > 0 and pages >= 0:
                rows.append((pages, calls, r["ms"] - (a["ms"] if a else 0), r["from_outside"] - (a["from_outside"] if a else 0), r))
        total_pages = sum(x[0] for x in rows)
        print(f"\n===== pages touched in {seconds:.0f} s of idle evening, by statement (all roles): "
              f"{total_pages * 8 / 1024:.0f} MB touched, {sum(x[1] for x in rows)} calls, {sum(x[2] for x in rows) / 1000:.1f} s")
        by_role: dict[str, list[float]] = {}
        for pages, calls, ms, outside, r in rows:
            b = by_role.setdefault(r["role"], [0, 0, 0.0])
            b[0] += pages; b[1] += calls; b[2] += ms
        for role, (pages, calls, ms) in sorted(by_role.items(), key=lambda kv: -kv[1][0]):
            print(f"role={role} | mb_touched={pages * 8 / 1024:.0f} | calls={calls} | seconds={ms / 1000:.1f}")
        print("\n===== top statements by pages touched in the interval")
        for pages, calls, ms, outside, r in sorted(rows, key=lambda x: -x[0])[:28]:
            print(f"{pages * 8 / 1024:8.0f} MB | calls={calls} | mb_per_call={pages * 8 / 1024 / calls:.1f} | from_outside_mb={outside * 8 / 1024:.0f} "
                  f"| ms={ms:.0f} | {r['role']} | {r['statement']}")
        show(conn, "working set at the end (MB)", ws)
        show(conn, "local file cache by table and index (MB held, top 16)", """
            SELECT COALESCE(n.nspname || '.' || c.relname, 'other') AS relation,
                   round(count(*) * 8 / 1024.0) AS cached_mb, round(pg_relation_size(c.oid) / 1048576.0) AS size_mb
            FROM public.local_cache l LEFT JOIN pg_class c ON c.relfilenode = l.relfilenode
            LEFT JOIN pg_namespace n ON n.oid = c.relnamespace
            GROUP BY 1, c.oid ORDER BY count(*) DESC LIMIT 16""")
        show(conn, "Document Intelligence deletes since the database woke", """
            SELECT s.calls, round(s.mean_exec_time::numeric, 1) AS mean_ms,
                   round((s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1024 / GREATEST(s.calls, 1), 1) AS mb_per_call,
                   left(regexp_replace(s.query, '\\s+', ' ', 'g'), 90) AS statement
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            WHERE r.rolname = 'di_runtime' AND s.query ~ '^DELETE FROM docintel\\.(extracted_facts|documents|document_field_values|processor_invocations|processing_runs)'
            ORDER BY s.calls DESC""")


def part_thirteen() -> None:
    """Who holds the connections (4 Dec 2026): by role, application and client, counts only.
    A client address is shown as a short hash, to tell processes apart without naming them."""
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        show(conn, "connections by role", """
            SELECT usename AS role, count(*) AS n, count(*) FILTER (WHERE state = 'active') AS active,
                   count(*) FILTER (WHERE state LIKE 'idle in transaction%') AS in_transaction,
                   count(*) FILTER (WHERE state = 'idle' AND state_change < now() - interval '1 minute') AS idle_over_1_min,
                   count(*) FILTER (WHERE state = 'idle' AND state_change < now() - interval '5 minutes') AS idle_over_5_min,
                   count(*) FILTER (WHERE state = 'idle' AND state_change < now() - interval '30 minutes') AS idle_over_30_min,
                   count(DISTINCT client_addr) AS clients,
                   round(avg(extract(epoch FROM now() - backend_start)) / 60) AS mean_age_min,
                   round(max(extract(epoch FROM now() - backend_start)) / 60) AS oldest_min
            FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid() GROUP BY 1 ORDER BY 2 DESC""")
        show(conn, "connections by role, application and client", """
            SELECT usename AS role, COALESCE(NULLIF(application_name, ''), '(none)') AS application,
                   left(md5(COALESCE(host(client_addr), 'local')), 6) AS client, count(*) AS n,
                   count(*) FILTER (WHERE state = 'active') AS active,
                   count(*) FILTER (WHERE state = 'idle' AND state_change < now() - interval '5 minutes') AS idle_over_5_min,
                   round(min(extract(epoch FROM now() - state_change))) AS freshest_s,
                   round(max(extract(epoch FROM now() - backend_start)) / 60) AS oldest_min
            FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()
            GROUP BY 1, 2, 3 ORDER BY 1, 4 DESC""")
        show(conn, "what the longest-idle connections last ran (statement heads, no values)", """
            SELECT usename AS role, count(*) AS n, left(regexp_replace(query, '\\s+', ' ', 'g'), 70) AS last_statement
            FROM pg_stat_activity
            WHERE backend_type = 'client backend' AND pid <> pg_backend_pid() AND state = 'idle'
              AND state_change < now() - interval '5 minutes'
            GROUP BY 1, 3 ORDER BY 2 DESC LIMIT 12""")
        show(conn, "working set and compute size", """
            SELECT now() AS now_utc, round(public.approximate_working_set_size_seconds(300) * 8 / 1024.0) AS last_5_min_mb,
                   round(public.approximate_working_set_size_seconds(3600) * 8 / 1024.0) AS last_60_min_mb,
                   current_setting('neon.file_cache_size_limit') AS cache_limit,
                   current_setting('shared_buffers') AS shared_buffers, current_setting('max_connections') AS max_connections,
                   current_setting('work_mem') AS work_mem""")
        try:
            show(conn, "processors now (neon_utils)", "SELECT public.num_cpus() AS cpus")
        except Exception as exc:  # noqa: BLE001
            print("processors now: not available:", type(exc).__name__, str(exc)[:100])


def part_fourteen() -> None:
    """Egress (4 Dec 2026): what the services send to the database. Railway bills what a service
    sends out; to Neon that is the text of every statement and its values. Statement text sent =
    calls x length of the statement (when it is not prepared); values written show as WAL bytes."""
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        show(conn, "statement text sent since the database woke, by role", """
            SELECT r.rolname AS role, now() AS now_utc, sum(s.calls) AS calls,
                   round(sum(s.calls * octet_length(s.query)) / 1048576.0) AS text_mb_if_sent_each_time,
                   round(sum(s.calls * octet_length(s.query)) / GREATEST(sum(s.calls), 1)) AS mean_text_bytes,
                   round(sum(s.wal_bytes) / 1048576.0) AS wal_mb,
                   round(sum(s.rows) / 1000.0) AS rows_thousand
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid GROUP BY 1 ORDER BY 4 DESC LIMIT 5""")
        show(conn, "application statements by text sent (calls x length), top 24", """
            SELECT s.calls, octet_length(s.query) AS text_bytes,
                   round(s.calls * octet_length(s.query) / 1048576.0) AS text_mb,
                   round(s.wal_bytes / 1048576.0) AS wal_mb, round(s.wal_bytes / GREATEST(s.calls, 1)) AS wal_bytes_per_call,
                   round(s.rows / GREATEST(s.calls, 1)::numeric, 1) AS rows_per_call,
                   left(regexp_replace(s.query, '\\s+', ' ', 'g'), 150) AS statement
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            WHERE r.rolname = 'audit_core_runtime' ORDER BY s.calls * octet_length(s.query) DESC LIMIT 24""")
        show(conn, "application statements by values written (WAL), top 12", """
            SELECT s.calls, round(s.wal_bytes / 1048576.0) AS wal_mb, round(s.wal_bytes / GREATEST(s.calls, 1)) AS wal_bytes_per_call,
                   left(regexp_replace(s.query, '\\s+', ' ', 'g'), 150) AS statement
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            WHERE r.rolname = 'audit_core_runtime' ORDER BY s.wal_bytes DESC LIMIT 12""")
        show(conn, "Document Intelligence statements by text sent, top 10", """
            SELECT s.calls, octet_length(s.query) AS text_bytes, round(s.calls * octet_length(s.query) / 1048576.0) AS text_mb,
                   round(s.wal_bytes / 1048576.0) AS wal_mb,
                   left(regexp_replace(s.query, '\\s+', ' ', 'g'), 130) AS statement
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            WHERE r.rolname = 'di_runtime' ORDER BY s.calls * octet_length(s.query) DESC LIMIT 10""")
        show(conn, "prepared statements held by this kind of connection", "SELECT count(*) AS mine FROM pg_prepared_statements")


def part_fifteen() -> None:
    """The worker's look for work (4 Dec 2026): how many Projects it looks at, how often, and the
    queue's indexes. Counts only."""
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        with conn.transaction():
            conn.execute("SELECT set_config('app.platform_super_admin', 'true', true)")
            r = conn.execute("""
                SELECT count(DISTINCT tenant_id) FILTER (WHERE project_status = 'ACTIVE') AS live_projects,
                       count(DISTINCT tenant_id) AS projects FROM auditcore.projects""").fetchone()
            print("\n===== Projects the worker looks at:", " | ".join(f"{k}={v}" for k, v in r.items()))
            for r in conn.execute("""
                    SELECT dense_rank() OVER (ORDER BY count(*) DESC, tenant_id) AS project_no, count(*) AS queue_rows,
                           count(*) FILTER (WHERE work_status IN ('PENDING','RETRY_WAIT','CLAIMED','PROCESSING')) AS waiting_or_running,
                           count(*) FILTER (WHERE queued_at_utc > now() - interval '24 hours') AS queued_last_24h
                    FROM auditcore.p2_work_queue GROUP BY tenant_id ORDER BY 2 DESC""").fetchall():
                print(" | ".join(f"{k}={v}" for k, v in r.items()))
        show(conn, "the look for work and its wrappers since the database woke (application role)", """
            SELECT CASE WHEN s.query ~ 'p2_tenants_with_ready_work' THEN 'one look for every Project'
                        WHEN s.query ~ '^\\s*WITH inflight AS' THEN 'look for work'
                        WHEN s.query ~* '^\\s*BEGIN' THEN 'BEGIN' WHEN s.query ~* '^\\s*COMMIT' THEN 'COMMIT'
                        WHEN s.query ~* '^\\s*ROLLBACK' THEN 'ROLLBACK'
                        WHEN s.query ~ 'set_config' THEN 'set_config' ELSE 'everything else' END AS kind,
                   sum(s.calls) AS calls, round(sum(s.total_exec_time) / 1000) AS total_s,
                   round(sum(s.shared_blks_hit + s.shared_blks_read) * 8.0 / 1048576) AS gb_touched
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            WHERE r.rolname = 'audit_core_runtime' GROUP BY 1 ORDER BY 2 DESC""")
        show(conn, "seconds since the database woke", "SELECT round(extract(epoch FROM now() - pg_postmaster_start_time())) AS s, now() AS now_utc")
        with conn.transaction():
            conn.execute("SELECT set_config('app.platform_super_admin', 'true', true)")
            r = conn.execute("""
                SELECT count(*) FILTER (WHERE work_status IN ('PENDING','RETRY_WAIT')
                                          AND COALESCE(next_attempt_at_utc, queued_at_utc) <= now()) AS due_now,
                       count(*) FILTER (WHERE work_status IN ('PENDING','RETRY_WAIT')
                                          AND COALESCE(next_attempt_at_utc, queued_at_utc) <= now() - interval '1 minute') AS due_over_a_minute,
                       count(*) FILTER (WHERE work_status IN ('CLAIMED','PROCESSING')) AS running,
                       count(*) FILTER (WHERE work_status = 'COMPLETED' AND updated_at_utc > now() - interval '10 minutes') AS completed_last_10_min,
                       count(*) FILTER (WHERE queued_at_utc > now() - interval '10 minutes') AS queued_last_10_min
                FROM auditcore.p2_work_queue""").fetchone()
            print("\n===== is work picked up:", " | ".join(f"{k}={v}" for k, v in r.items()))
            try:
                print("the one look names:", len(conn.execute("SELECT auditcore.p2_tenants_with_ready_work()").fetchall()), "Projects")
            except Exception as exc:  # noqa: BLE001
                print("the one look: not available:", type(exc).__name__, str(exc)[:120])
        show(conn, "indexes on the work queue", """
            SELECT indexname, regexp_replace(indexdef, '^.* USING ', '') AS definition,
                   pg_size_pretty(pg_relation_size((schemaname || '.' || indexname)::regclass)) AS size
            FROM pg_indexes WHERE schemaname = 'auditcore' AND tablename = 'p2_work_queue' ORDER BY 1""")
        show(conn, "row security on the work queue", """
            SELECT polname, pg_get_expr(polqual, polrelid) AS using_expr FROM pg_policy
            WHERE polrelid = 'auditcore.p2_work_queue'::regclass""")


if __name__ == "__main__":
    part_seven()  # 10 Dec 15:55 IST
    part_nine()
    part_six()
# 9 Dec, evening: the day's statements by pages touched, the work queue, and the working set
# 11 Dec 09:25 IST idle
