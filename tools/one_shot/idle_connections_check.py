"""Read-only: who holds connections to the database while nobody is working, and for how long
they have sat idle. Prints counts and seconds only: no address, no statement text, no data."""
from __future__ import annotations

import json
import os

import psycopg


def main() -> None:
    url = json.loads(os.environ["API_VARS"]).get("DATABASE_URL", "").replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, connect_timeout=10) as conn:
        def show(title: str, sql: str) -> None:
            print(f"\n===== {title}")
            cur = conn.execute(sql)
            names = [d.name for d in cur.description]
            for row in cur.fetchall():
                print(" | ".join(f"{n}={v}" for n, v in zip(names, row)))

        show("settings", """
            SELECT current_setting('max_connections') AS max_connections,
                   current_setting('shared_buffers') AS shared_buffers,
                   current_setting('work_mem') AS work_mem,
                   (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend') AS client_backends,
                   (SELECT count(*) FROM pg_stat_activity) AS all_processes,
                   now() AS now_utc""")
        show("processes by kind", """
            SELECT backend_type, count(*) AS n FROM pg_stat_activity GROUP BY 1 ORDER BY 2 DESC""")
        show("client connections by login and state", """
            SELECT usename, state, count(*) AS n, count(DISTINCT client_addr) AS machines,
                   round(min(extract(epoch FROM now()-state_change))) AS idle_s_min,
                   round(percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM now()-state_change))) AS idle_s_median,
                   round(max(extract(epoch FROM now()-state_change))) AS idle_s_max,
                   round(max(extract(epoch FROM now()-backend_start))) AS oldest_s
              FROM pg_stat_activity WHERE backend_type='client backend' AND pid <> pg_backend_pid()
             GROUP BY 1, 2 ORDER BY 3 DESC""")
        show("client connections by machine (numbered, no address)", """
            SELECT usename, dense_rank() OVER (ORDER BY client_addr) AS machine, count(*) AS n,
                   count(*) FILTER (WHERE extract(epoch FROM now()-state_change) > 60) AS idle_over_1_min,
                   count(*) FILTER (WHERE extract(epoch FROM now()-state_change) > 600) AS idle_over_10_min,
                   round(min(extract(epoch FROM now()-backend_start))) AS youngest_s,
                   round(max(extract(epoch FROM now()-backend_start))) AS oldest_s,
                   max(application_name) AS app
              FROM pg_stat_activity WHERE backend_type='client backend' AND pid <> pg_backend_pid()
             GROUP BY usename, client_addr ORDER BY 3 DESC""")
        show("this fresh session's own memory (MB)", """
            SELECT round(sum(total_bytes)/1048576.0, 1) AS total_mb, round(sum(used_bytes)/1048576.0, 1) AS used_mb
              FROM pg_backend_memory_contexts""")
        show("working set (MB)", """
            SELECT neon.approximate_working_set_size_seconds(60)*8/1024 AS last_1_min,
                   neon.approximate_working_set_size_seconds(900)*8/1024 AS last_15_min,
                   neon.approximate_working_set_size_seconds(3600)*8/1024 AS last_60_min""")
        show("extensions", "SELECT extname, extversion FROM pg_extension ORDER BY 1")


if __name__ == "__main__":
    main()
