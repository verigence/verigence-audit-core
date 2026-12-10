"""Read-only: the Journey list's counts statement exactly as the application builds it, run
under EXPLAIN ANALYZE for the filter combinations the screens send, as the application's own
role. For each: time, pages touched and the busiest steps of the plan (names only, no values).

Why (9 Dec 2026): GET journeys:counts answered HTTP 500 97 times on 8 Dec, each after 10 s
("canceling statement due to statement timeout"), and the statement is the second heaviest
reader of the database's pages.

Needs the application's code installed (pip install ./dev).
"""
from __future__ import annotations

import os
import re
from datetime import UTC, date, datetime

import psycopg
from sqlalchemy import create_engine, text
from sqlalchemy.dialects import postgresql

from audit_core import uc03_p2_journey_views as views
from audit_core.db import set_tenant_context

QUOTED = re.compile(r"'[^']*'")
NODE = re.compile(r"(Seq Scan|Index Scan|Index Only Scan|Bitmap Index Scan|Bitmap Heap Scan|CTE Scan|Function Scan)"
                  r"[^(]*?(?:using (\S+) on (\S+)|on (\S+)).*actual time=[\d.]+\.\.([\d.]+) rows=([\d.]+) loops=(\d+)")
STEP = re.compile(r"->\s+([A-Za-z ]+?)\s+(?:on |using |\(|$)")


def explain(c, label: str, sql: str, params: dict) -> None:
    try:
        with c.begin_nested():
            plan = [r[0] for r in c.execute(text("EXPLAIN (ANALYZE, BUFFERS, TIMING ON) " + sql), params).all()]
    except Exception as exc:  # noqa: BLE001 - one combination failing must not hide the others
        print(f"{label}: not run: {type(exc).__name__}: {QUOTED.sub('<v>', str(exc))[:160]}")
        return
    ms = next((float(m.group(1)) for line in plan if (m := re.search(r"Execution Time: ([\d.]+)", line))), 0.0)
    plan_ms = next((float(m.group(1)) for line in plan if (m := re.search(r"Planning Time: ([\d.]+)", line))), 0.0)
    pages = next((sum(int(x) for x in re.findall(r"(?:hit|read)=(\d+)", line)) for line in plan
                  if line.strip().startswith("Buffers")), 0)
    print(f"\n{label}: {ms:.0f} ms (planning {plan_ms:.0f} ms), {pages * 8 / 1024:.0f} MB touched")
    busy: dict[str, list[float]] = {}
    for i, line in enumerate(plan):
        m = NODE.search(line)
        if not m:
            continue
        name = f"{m.group(1)} {m.group(2) or ''} on {m.group(3) or m.group(4)}".replace("  ", " ")
        loops = int(m.group(7))
        buffers = ""
        for following in plan[i + 1:i + 12]:
            if "->" in following or "SubPlan" in following or "InitPlan" in following:
                break
            if "Buffers:" in following:
                buffers = following
                break
        mb = sum(int(x) for x in re.findall(r"shared hit=(\d+)", buffers) + re.findall(r" read=(\d+)", buffers)) * 8 / 1024
        cell = busy.setdefault(name, [0.0, 0.0, 0.0, 0.0])
        cell[0] += float(m.group(5)) * loops
        cell[1] += float(m.group(6)) * loops
        cell[2] += loops
        cell[3] += mb
    for name, (took, rows, loops, mb) in sorted(busy.items(), key=lambda kv: -kv[1][3])[:12]:
        print(QUOTED.sub("<v>", f"  {name}: {mb:.0f} MB, {took:.0f} ms, rows={rows:.0f}, loops={loops:.0f}"))
    hashed = sum(1 for line in plan if "hashed SubPlan" in line)
    if hashed:
        print(f"  hashed subplans: {hashed}")


def main() -> None:
    url = os.environ["DATABASE_URL"]
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            url = "postgresql+psycopg://" + url[len(prefix):]
    engine = create_engine(url)
    with engine.connect() as c:
        c.execute(text("SELECT set_config('app.platform_super_admin', 'true', false)"))
        tenant = c.execute(text("SELECT tenant_id FROM auditcore.journeys GROUP BY 1 ORDER BY count(*) DESC LIMIT 1")).scalar_one()
        c.commit()
    today = datetime.now(UTC).date()
    month = today.strftime("%Y-%m")
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        c.execute(text("SET LOCAL statement_timeout = '90s'"))
        c.execute(text("SET LOCAL ROLE audit_core_runtime"))
        set_tenant_context(c, tenant)
        timezone = c.execute(text("SELECT COALESCE(timezone_name, 'Asia/Kolkata') FROM auditcore.projects WHERE tenant_id = :t"),
                             {"t": tenant}).scalar_one()
        actors = c.execute(text("""
            SELECT ba.security_actor_id, bool_or(ba.dealer_id IS NULL) AS whole, count(*) AS assignments
            FROM auditcore.business_assignments ba
            WHERE ba.tenant_id = :t AND ba.assignment_status = 'ACTIVE' AND ba.effective_from <= now()
              AND (ba.effective_to IS NULL OR ba.effective_to >= now())
            GROUP BY 1 ORDER BY 2 DESC, 3 DESC"""), {"t": tenant}).all()
        wide = actors[0][0]
        narrow = next((a[0] for a in reversed(actors) if not a[1]), wide)
        print(f"people with a current assignment: {len(actors)}; whole Project: {sum(1 for a in actors if a[1])}")
        print("vehicle-number index:", [tuple(r) for r in c.execute(text(
            "SELECT c.relname, i.indisvalid, round(pg_relation_size(c.oid) / 1048576.0, 2) AS mb, "
            "(SELECT reltuples::bigint FROM pg_class WHERE oid = c.oid) AS entries FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = 'ix_extracted_fields_vehicle_number'")).all()])
        base = {"tenant_id": tenant, "date_floor": date(2026, 1, 1), "timezone": timezone, "month": None, "month_basis": None}
        try:
            from audit_core.uc03_p2_dates import programme_date_floor
            base["date_floor"] = programme_date_floor() or date(1900, 1, 1)
        except Exception:  # noqa: BLE001
            base["date_floor"] = date(1900, 1, 1)
        # 10 Dec 06:15 UTC: under office load, while journeys:counts is timing out.
        combos = [
            ("no filter", {}, {}),
            ("this month, business dates", {}, {"month": month, "month_basis": "business"}),
            ("deliveries only", {"kind": "delivery"}, {}),
        ]
        # 10 Dec 2026: the application's driver prepares a statement once it has run five times on
        # a connection, and Postgres may then keep ONE plan for every set of filters (a "generic"
        # plan) instead of planning for the filters at hand. EXPLAIN alone always plans for the
        # filters, so the statement is prepared here and executed under each mode.
        compiled = text(views.COUNTS_SQL).compile(dialect=postgresql.dialect(paramstyle="numeric_dollar"))
        names = list(compiled.positiontup)
        raw = c.connection.driver_connection

        def kind_of(value) -> str:
            if isinstance(value, bool):
                return "boolean"
            if isinstance(value, int):
                return "bigint"
            if isinstance(value, date):
                return "date"
            if isinstance(value, list):
                return "text[]"
            return "unknown"

        for who, actor in (("whole-Project person", wide), ("outlet person", narrow)):
            print(f"\n==================== {who}")
            for label, scope, extra in combos:
                params = {**base, "actor_id": actor, **views.scope_params(
                    search=scope.get("search"), kind=scope.get("kind"), severity=scope.get("severity"),
                    date_from=scope.get("date_from"), date_to=scope.get("date_to")), **extra}
                values = [params[name] for name in names]
                try:
                    with c.begin_nested():
                        raw.execute("DEALLOCATE ALL")
                        raw.execute(f"PREPARE counts_q ({', '.join(kind_of(v) for v in values)}) AS " + str(compiled))
                        call = psycopg.ClientCursor(raw).mogrify(
                            "EXECUTE counts_q (" + ", ".join(["%s"] * len(values)) + ")", values)
                        for mode in ("force_custom_plan", "force_generic_plan"):
                            raw.execute(f"SET LOCAL plan_cache_mode = {mode}")
                            plan = [r[0] for r in raw.execute("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) " + call).fetchall()]
                            ms = next((float(m.group(1)) for line in plan if (m := re.search(r"Execution Time: ([\d.]+)", line))), 0.0)
                            pages = next((sum(int(x) for x in re.findall(r"(?:hit|read)=(\d+)", line)) for line in plan
                                          if line.strip().startswith("Buffers")), 0)
                            seq = sorted({m.group(1) for line in plan if (m := re.search(r"Seq Scan on (\S+)", line))})
                            hashed = sum(1 for line in plan if "hashed SubPlan" in line)
                            print(f"counts | {label} | {mode}: {ms:.0f} ms, {pages * 8 / 1024:.0f} MB touched, "
                                  f"hashed subplans {hashed}, tables read whole: {seq}")
                except Exception as exc:  # noqa: BLE001
                    print(f"counts | {label}: not run: {type(exc).__name__}: {QUOTED.sub('<v>', str(exc))[:300]}")
        print("\nplan_cache_mode of the database:", c.execute(text("SELECT reset_val FROM pg_settings WHERE name = 'plan_cache_mode'")).scalar_one())
        try:
            with c.begin_nested():
                c.execute(text("RESET ROLE"))
                for r in c.execute(text("""
                    SELECT s.calls, s.generic_plan_calls, s.custom_plan_calls, round(s.mean_exec_time) AS mean_ms,
                           round(s.max_exec_time) AS max_ms, left(regexp_replace(s.query, '\\s+', ' ', 'g'), 60) AS starts
                    FROM public.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
                    WHERE r.rolname = 'audit_core_runtime' ORDER BY s.total_exec_time DESC LIMIT 12""")).all():
                    print("calls", r[0], "generic", r[1], "custom", r[2], "mean_ms", r[3], "max_ms", r[4], "|", r[5])
        except Exception as exc:  # noqa: BLE001
            print(f"plan counters not available: {type(exc).__name__}: {str(exc)[:160]}")

if __name__ == "__main__":
    main()
