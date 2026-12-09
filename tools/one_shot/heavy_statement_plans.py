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

TABLES = ("journey_document_extracted_fields", "p2_tasks", "p2_work_queue", "p2_document_queue",
          "journey_documents", "journeys", "evidence", "invoice_review_values", "p2_activity_events")
QUOTED = re.compile(r"'[^']*'")


def main() -> None:
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn:
        print(conn.execute("SHOW server_version").fetchone())
        rows = conn.execute("""
            SELECT r.rolname AS role, s.calls, round(s.mean_exec_time::numeric, 1) AS mean_ms,
                   round((s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1024 / GREATEST(s.calls, 1), 1) AS mb_per_call,
                   round((s.shared_blks_read + s.shared_blks_hit) * 8.0 / 1048576, 1) AS gb_touched,
                   s.query
            FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            WHERE s.query !~* '^(explain|show|set|begin|commit|vacuum|analyze|create|alter)'
              AND s.query !~* 'pg_stat_statements'
            ORDER BY s.shared_blks_read + s.shared_blks_hit DESC LIMIT 22""").fetchall()
        for n, row in enumerate(rows, start=1):
            statement = row["query"]
            print(f"\n===== {n}. role={row['role']} calls={row['calls']} mean_ms={row['mean_ms']} "
                  f"mb_per_call={row['mb_per_call']} gb_touched={row['gb_touched']} chars={len(statement)}")
            print(QUOTED.sub("'<v>'", " ".join(statement.split()))[:2600])
            try:
                with conn.transaction():
                    conn.execute("SET TRANSACTION READ ONLY")
                    conn.execute(f'SET LOCAL ROLE "{row["role"]}"')
                    plan = [r["QUERY PLAN"] for r in conn.execute("EXPLAIN (GENERIC_PLAN, COSTS ON) " + statement).fetchall()]
                print("--- plan")
                for line in plan[:70]:
                    print(QUOTED.sub("'<v>'", line)[:230])
            except Exception as exc:  # noqa: BLE001 - one statement failing must not hide the others
                print(f"plan not available: {type(exc).__name__}: {QUOTED.sub('<v>', str(exc))[:200]}")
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
