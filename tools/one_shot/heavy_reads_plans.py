"""Read-only: where the pages go in the application's heaviest remaining reads (3 Dec 2026):
the upload summary, the bookings list and its counts, the names of people, and the identity
reads of the duplicate check. Each runs as the application's own role under EXPLAIN ANALYZE;
what is printed is pages per table or index and row counts -- never a value.

Needs the application's code installed (pip install ./dev).
"""
from __future__ import annotations

import os
import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import create_engine, event, text

from audit_core import uc03_duplicate_booking_detection as dbd
from audit_core import uc03_p2_journey_views as views
from audit_core.db import set_tenant_context
from audit_core.task_manager import known_names
from audit_core.uc03_p2_upload_kind import upload_days

SCAN = re.compile(r"(Seq Scan|Index Only Scan|Index Scan|Bitmap Index Scan|Bitmap Heap Scan|CTE Scan|Function Scan)"
                  r"(?: using (\S+))?(?: on (\S+))?.*?actual rows=([\d.]+) loops=(\d+)")
PAGES = re.compile(r"(?:hit|read)=(\d+)")


def main() -> None:
    url = os.environ["DATABASE_URL"]
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            url = "postgresql+psycopg://" + url[len(prefix):]
    engine = create_engine(url)
    seen: list[tuple[str, dict]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, executemany):
        if not statement.lstrip().upper().startswith("EXPLAIN"):
            seen.append((statement, dict(parameters) if isinstance(parameters, dict) else {}))

    with engine.connect() as c:
        c.execute(text("SELECT set_config('app.platform_super_admin', 'true', false)"))
        tenant = c.execute(text("SELECT tenant_id FROM auditcore.journeys GROUP BY 1 ORDER BY count(*) DESC LIMIT 1")).scalar_one()
        c.commit()

    for role in ("audit_core_runtime",):
        print(f"\n\n########## as {role or 'the connecting role (row security bypassed)'}")
        with engine.connect() as c:
            c.execute(text("SET TRANSACTION READ ONLY"))
            if role:
                c.execute(text(f"SET LOCAL ROLE {role}"))
            set_tenant_context(c, tenant)
            now = datetime.now(UTC)
            month_start = datetime(now.year, now.month, 1, tzinfo=UTC) - timedelta(hours=5, minutes=30)

            # 1. the upload summary: this month so far, today, the last 35 days
            for title, start in (("upload summary, this month", month_start),
                                 ("upload summary, today", now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=5, minutes=30)),
                                 ("upload summary, 35 days", now - timedelta(days=35))):
                seen.clear()
                try:
                    rows = upload_days(c, tenant_id=tenant, start=start, end=now, tz="Asia/Kolkata")
                except Exception as exc:  # noqa: BLE001
                    print(f"{title}: not run: {type(exc).__name__}: {str(exc)[:160]}")
                    c.rollback()
                    continue
                for statement, params in list(seen)[:1]:
                    print(f"\n{title}: {len(rows)} rows")
                    plan_of(c, title, statement, params)
            if role is None or os.environ.get("UPLOAD_ONLY", "yes") == "yes":
                continue

            # 2. the bookings list's counts, for a Team Lead / PM (whole Project) and for a PC
            actors = {r[0]: r[1] for r in c.execute(text("""
                SELECT role, actor FROM (
                    SELECT upper(ba.business_role_code) AS role, ba.security_actor_id AS actor,
                           row_number() OVER (PARTITION BY upper(ba.business_role_code) ORDER BY count(*) DESC) AS n
                    FROM auditcore.business_assignments ba WHERE ba.tenant_id = :t AND ba.assignment_status = 'ACTIVE'
                    GROUP BY 1, 2) x WHERE n = 1"""), {"t": tenant}).all()}
            print("\nroles with an active person:", sorted(actors))
            for role_code in ("PC", "TL", "PM"):
                actor = actors.get(role_code)
                if not actor:
                    continue
                base = {"tenant_id": tenant, "actor_id": actor, **views.scope_params(search=None),
                        "month": None, "month_basis": None, "date_floor": date(1900, 1, 1), "timezone": "Asia/Kolkata"}
                this_month = {**base, "month": f"{now.year:04d}-{now.month:02d}", "month_basis": "business"}
                plan_named(c, f"list counts with breakdown, {role_code}, no month", views.COUNTS_WITH_BREAKDOWN_SQL, base)
                plan_named(c, f"list counts, {role_code}, this month", views.COUNTS_SQL, this_month)
                where, order = views.view_sql("all")
                page = ("WITH " + views.SCOPED_SQL + f", page AS (SELECT s.journey_id FROM scoped s WHERE {where} "
                        f"ORDER BY {order} LIMIT 50 OFFSET 0) SELECT count(*) FROM page")
                plan_named(c, f"list page (the scoped set only), {role_code}", page, base)

            if os.environ.get("ONLY_FIRST_TWO", "yes") == "yes":
                continue
            # 3. the names of people
            seen.clear()
            known_names(c, tenant_id=tenant)
            for statement, params in list(seen)[:1]:
                plan_of(c, "names of people", statement, params)

            # 4. the identity reads of the duplicate check, on the bookings checked most recently
            journeys = c.execute(text("""
                SELECT journey_id FROM auditcore.rule_executions
                WHERE tenant_id = :t AND evaluated_at_utc > now() - interval '4 hours'
                GROUP BY journey_id ORDER BY max(evaluated_at_utc) DESC LIMIT 5"""), {"t": tenant}).scalars().all()
            for n, journey in enumerate(journeys, start=1):
                try:
                    signals = dbd._identity_signals(c, tenant_id=tenant, journey_id=journey)
                    if signals is None:
                        print(f"booking {n}: nothing identifying on file")
                        continue
                    ids = dbd._sharing_journey_ids(c, tenant_id=tenant, journey_id=journey, signals=signals)
                    seen.clear()
                    dbd._signals_of_journeys(c, tenant_id=tenant, journey_ids=ids)
                except Exception as exc:  # noqa: BLE001
                    print(f"booking {n}: not run: {type(exc).__name__}: {str(exc)[:160]}")
                    c.rollback()
                    break
                print(f"\nbooking {n}: {len(ids)} bookings share something with it")
                for k, (statement, params) in enumerate(list(seen)[:2]):
                    plan_of(c, f"booking {n} {'identity values' if k == 0 else 'buyer GSTIN'} of those bookings", statement, params)


def plan_of(c, title: str, statement: str, params: dict) -> None:
    """A statement as the driver was given it (pyformat), under EXPLAIN."""
    try:
        plan = [str(r[0]) for r in c.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) " + statement, params).all()]
    except Exception as exc:  # noqa: BLE001
        print(f"\n===== {title}: not run: {type(exc).__name__}: {str(exc)[:200]}")
        return
    report(title, plan)


def plan_named(c, title: str, sql: str, params: dict) -> None:
    try:
        plan = [str(r[0]) for r in c.execute(text("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) " + sql), params).all()]
    except Exception as exc:  # noqa: BLE001
        print(f"\n===== {title}: not run: {type(exc).__name__}: {str(exc)[:200]}")
        return
    report(title, plan)


def report(title: str, plan: list[str]) -> None:
    ms = next((float(m.group(1)) for line in plan if (m := re.search(r"Execution Time: ([\d.]+)", line))), 0.0)
    top = next((sum(int(x) for x in PAGES.findall(line.split("temp")[0])) for line in plan if line.strip().startswith("Buffers")), 0)
    by: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    for n, line in enumerate(plan):
        m = SCAN.search(line)
        if not m or m.group(1) in ("CTE Scan", "Function Scan"):
            continue
        kind, index, relation, rows, loops = m.group(1), m.group(2), m.group(3), float(m.group(4)), int(m.group(5))
        pages = 0
        for later in plan[n + 1:n + 12]:  # the node's own lines, up to the next node
            if "->" in later or later.strip().startswith(("SubPlan", "InitPlan", "CTE ", "Planning", "Execution")):
                break
            if later.strip().startswith("Buffers"):
                pages = sum(int(x) for x in PAGES.findall(later.split("temp")[0]))
                break
        key = f"{kind} {index or relation or '?'}" + (f" on {relation}" if index and relation else "")
        by[key][0] += pages
        by[key][1] += rows * loops
        by[key][2] += loops
    print(f"\n===== {title}: {ms:.0f} ms, {top * 8 / 1024:.0f} MB of pages touched")
    if title == "upload summary, 35 days" and os.environ.get("FULL_PLAN", "yes") == "yes":
        for line in plan:  # the plan itself, every literal masked
            print("    " + re.sub(r"'[^']*'", "<v>", line)[:230])
    for key, (pages, rows, loops) in sorted(by.items(), key=lambda kv: -kv[1][0])[:12]:
        if pages * 8 / 1024 >= 1 or rows >= 5000:
            print(f"  {pages * 8 / 1024:7.0f} MB | rows={rows:.0f} | times={loops:.0f} | {key}")


if __name__ == "__main__":
    main()
# after #1025
# after #1031
