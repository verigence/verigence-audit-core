"""Read-only: today's heaviest statements (by pages touched), each with its full text as the
database stores it (values already replaced by $n) and the plan the database would use for it
(EXPLAIN (GENERIC_PLAN): nothing is executed). Then the indexes on the tables they read.

Prints no row values: statement texts carry only $n placeholders, plans carry only names.
"""
from __future__ import annotations

import os
import re

import psycopg
from psycopg.rows import dict_row

TABLES = ("p2_upload_batches", "p2_bulk_files", "p2_bulk_uploads", "audit_findings", "journey_stage_states",
          "p2_task_events", "p2_journey_runtime", "business_assignments", "p2_user_activity_daily", "p2_gate_passes")
QUOTED = re.compile(r"'[^']*'")
SEEN_BEFORE = re.compile(r"WITH ranked AS|SELECT DISTINCT ON \(v\.journey_id\)|SELECT actor_id, display_name|WITH found AS|SELECT e\.di_document_id, e\.document_type_key")
# How version 18 stores some statements: "CAST($2 AS uuid)" is kept as "$7($2 AS uuid)", an interval
# value as "interval $4", and EXTRACT's field as "$5". Put back to something the planner accepts.
CAST_KEPT = re.compile(r"\$(\d+)\(\$\d+ AS ([a-z ]+(?:\[\])?)\)")
INTERVAL_KEPT = re.compile(r"interval \$(\d+)")
EXTRACT_KEPT = re.compile(r"EXTRACT\(\$\d+ FROM")
SCAN = re.compile(r"Seq Scan|Index Scan|Index Only Scan|Bitmap|Filter|Index Cond|SubPlan|InitPlan|CTE|Hash|Sort|Aggregate|Loop|Append|Limit|Function Scan")


def plannable(statement: str) -> str:
    statement = CAST_KEPT.sub(lambda m: f"CAST(${m.group(1)} AS {m.group(2)})", statement)
    statement = INTERVAL_KEPT.sub(lambda m: f"CAST(${m.group(1)} AS interval)", statement)
    return EXTRACT_KEPT.sub("EXTRACT(epoch FROM", statement)


def main() -> None:
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        print(conn.execute("SHOW server_version").fetchone())
        rows = conn.execute("""
            SELECT r.rolname AS role, s.calls, round(s.mean_exec_time::numeric, 1) AS mean_ms, round(s.total_exec_time / 1000) AS total_s,
                   round(s.max_exec_time::numeric) AS max_ms, round(s.stddev_exec_time::numeric) AS stddev_ms,
                   round(s.rows::numeric / GREATEST(s.calls, 1), 1) AS rows_per_call,
                   round((s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1024 / GREATEST(s.calls, 1), 1) AS mb_per_call,
                   round((s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1048576, 1) AS gb_touched,
                   s.query
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            WHERE s.query !~* '^(explain|show|set|begin|commit|vacuum|analyze|create|alter)'
              AND s.query !~* 'pg_stat_statements' AND r.rolname = 'audit_core_runtime'
            ORDER BY s.total_exec_time DESC LIMIT 14  -- 10 Dec 15:55 IST""").fetchall()
        print("now running:", [tuple(r.values()) for r in conn.execute("""
            SELECT usename, state, coalesce(wait_event_type, '-') AS wait, count(*) AS n,
                   round(max(extract(epoch FROM now() - query_start))) AS longest_s
            FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()
            GROUP BY 1, 2, 3 ORDER BY 4 DESC""").fetchall()])
        print("since:", conn.execute("SELECT pg_postmaster_start_time() AS started, now() AS now").fetchone())
        print("all statements of that role:", conn.execute("""
            SELECT count(*) AS statements, sum(s.calls) AS calls, round(sum(s.total_exec_time) / 1000) AS total_s,
                   round(sum(s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1048576) AS gb_touched
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid WHERE r.rolname = 'audit_core_runtime'""").fetchone())
        for n, row in enumerate(rows, start=1):
            statement = row["query"]
            print(f"\n===== {n}. role={row['role']} calls={row['calls']} mean_ms={row['mean_ms']} "
                  f"mb_per_call={row['mb_per_call']} gb_touched={row['gb_touched']} chars={len(statement)}")
            print(f"total_s={row['total_s']}")
            if True:
                print(QUOTED.sub("'<v>'", " ".join(statement.split()))[:260])
                print(f"max_ms={row['max_ms']} stddev_ms={row['stddev_ms']} rows_per_call={row['rows_per_call']}")
                continue
            else:
                print(QUOTED.sub("'<v>'", " ".join(plannable(statement).split()))[:9000])
            try:
                with conn.transaction():
                    conn.execute("SET TRANSACTION READ ONLY")
                    conn.execute(f'SET LOCAL ROLE "{row["role"]}"')
                    plan = [r["QUERY PLAN"] for r in conn.execute("EXPLAIN (GENERIC_PLAN, COSTS ON) " + plannable(statement)).fetchall()]
                print("--- plan")
                for line in [x for x in plan if SCAN.search(x)][:150]:
                    print(QUOTED.sub("'<v>'", line)[:260])
            except Exception as exc:  # noqa: BLE001 - one statement failing must not hide the others
                print(f"plan not available: {type(exc).__name__}: {QUOTED.sub('<v>', str(exc))[:200]}")
        print("\n===== the look for Projects with ready work")
        for row in conn.execute("""
            SELECT p.proname, pg_get_functiondef(p.oid) AS body FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'auditcore' AND p.proname = 'p2_tenants_with_ready_work'""").fetchall():
            print(QUOTED.sub("'<v>'", row["body"])[:3000])
        print("\n===== indexes on the tables these read")
        for row in conn.execute("""
            SELECT c.relname AS tbl, i.relname AS idx, round(pg_relation_size(i.oid) / 1048576.0, 1) AS mb,
                   s.idx_scan, pg_get_indexdef(i.oid) AS definition
            FROM pg_index x JOIN pg_class c ON c.oid = x.indrelid JOIN pg_class i ON i.oid = x.indexrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_stat_user_indexes s ON s.indexrelid = i.oid
            WHERE n.nspname = 'auditcore' AND c.relname = ANY(%s) ORDER BY c.relname, i.relname""", (list(TABLES),)).fetchall():
            definition = row["definition"].split(" USING ", 1)[-1]
            print(f"{row['tbl']} | {row['idx']} | {row['mb']} MB | scans={row['idx_scan']} | {QUOTED.sub('<v>', definition)[:260]}")
        print("\n===== those tables")
        for row in conn.execute("""
            SELECT relname, round(pg_relation_size(relid) / 1048576.0) AS heap_mb,
                   round(pg_indexes_size(relid) / 1048576.0) AS indexes_mb, n_live_tup, seq_scan, seq_tup_read, idx_scan
            FROM pg_stat_user_tables WHERE schemaname = 'auditcore' AND relname = ANY(%s) ORDER BY 2 DESC""", (list(TABLES),)).fetchall():
            print(" | ".join(f"{k}={v}" for k, v in row.items()))


if __name__ == "__main__":
    main()
# 11 Dec 09:25 IST idle
