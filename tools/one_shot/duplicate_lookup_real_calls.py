"""Read-only: the two duplicate lookups exactly as the application calls them, on the bookings
checked most recently (3 Dec 2026). For each call: time, pages touched, and the busiest steps
of the plan. Values are never printed -- only how many there are and how long.

Needs the application's code installed (pip install ./dev).
"""
from __future__ import annotations

import os
import re

from sqlalchemy import create_engine, event, text

from audit_core import uc03_duplicate_booking_detection as dbd
from audit_core.db import set_tenant_context

QUOTED = re.compile(r"'[^']*'")


def shape(params: dict) -> str:
    out = []
    for key, value in sorted(params.items()):
        if key in ("tenant_id", "journey_id", "dealer_id"):
            continue
        if value is None:
            out.append(f"{key}=none")
        elif isinstance(value, (list, tuple)):
            out.append(f"{key}={len(value)}x{'/'.join(str(len(str(v))) for v in value[:6])}")
        else:
            out.append(f"{key}={len(str(value).strip('%'))}ch")
    return " ".join(out)


def main() -> None:
    url = os.environ["DATABASE_URL"]
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            url = "postgresql+psycopg://" + url[len(prefix):]
    engine = create_engine(url)
    seen: list[tuple[str, dict]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001, ARG001
        head = " ".join(statement.split())[:80]
        if "auditcore.duplicate_sharing_journeys(" in head + statement[:400] or (
                "auditcore.duplicate_shared_numbers(" in statement[:600]) or (
                head.startswith("SELECT k.journey_id FROM auditcore.journey_document_extracted_fields k")) or (
                head.startswith("SELECT DISTINCT v.journey_id, v.kind, v.number")):
            seen.append((statement, dict(parameters)))

    with engine.connect() as c:
        c.execute(text("SELECT set_config('app.platform_super_admin', 'true', false)"))
        tenant = c.execute(text("SELECT tenant_id FROM auditcore.journeys GROUP BY 1 ORDER BY count(*) DESC LIMIT 1")).scalar_one()
        c.commit()
    with engine.connect() as c:
        print("roles:", [dict(r._mapping) for r in c.execute(text(
            "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname IN ('neondb_owner', 'audit_core_runtime', "
            "'di_runtime') OR rolname = current_user"))])
        print("values table:", dict(c.execute(text(
            "SELECT relrowsecurity, relforcerowsecurity, pg_get_userbyid(relowner) AS owner FROM pg_class "
            "WHERE oid = 'auditcore.journey_document_extracted_fields'::regclass")).one()._mapping))
        c.commit()
    for role in (None, "audit_core_runtime"):
        measure(engine, seen, tenant, role)


def measure(engine, seen, tenant, role) -> None:
    print(f"\n===== as {role or 'the connecting role'}")
    totals = {"customer": [], "number": []}
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        if role:
            c.execute(text(f"SET LOCAL ROLE {role}"))
        set_tenant_context(c, tenant)
        journeys = c.execute(text("""
            SELECT journey_id FROM auditcore.rule_executions
            WHERE tenant_id = :t AND evaluated_at_utc > now() - interval '4 hours'
            GROUP BY journey_id ORDER BY max(evaluated_at_utc) DESC LIMIT 14"""), {"t": tenant}).scalars().all()
        print(f"{len(journeys)} bookings checked most recently")
        for n, journey in enumerate(journeys, start=1):
            seen.clear()
            try:
                signals = dbd._identity_signals(c, tenant_id=tenant, journey_id=journey)
                if signals is not None:
                    dbd._sharing_journey_ids(c, tenant_id=tenant, journey_id=journey, signals=signals)
                own = dbd._booking_numbers(c, tenant_id=tenant, journey_id=journey)
                dbd.shared_numbers(c, tenant_id=tenant, journey_id=journey, own=own)
            except Exception as exc:  # noqa: BLE001
                print(f"booking {n}: not run: {type(exc).__name__}: {str(exc)[:160]}")
                continue
            for statement, params in list(seen):
                kind = "number" if ("v.kind" in statement[:120] or "duplicate_shared_numbers" in statement) else "customer"
                plan = [r[0] for r in c.exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) " + statement, params).all()]
                ms = next((float(m.group(1)) for line in plan if (m := re.search(r"Execution Time: ([\d.]+)", line))), 0.0)
                pages = next((sum(int(x) for x in re.findall(r"(?:hit|read)=(\d+)", line)) for line in plan
                              if line.strip().startswith("Buffers")), 0)
                totals[kind].append(ms)
                busy = []
                for line in plan:
                    m = re.search(r"(Seq Scan|Index Scan|Index Only Scan|Bitmap Index Scan|Bitmap Heap Scan)[^(]*?(?:using |on )(\S+).*actual rows=([\d.]+) loops=(\d+)", line)
                    if m and float(m.group(3)) * int(m.group(4)) >= 1000:
                        busy.append(f"{m.group(1)} {m.group(2)} rows={float(m.group(3)) * int(m.group(4)):.0f}")
                print(f"booking {n} {kind}: {ms:.1f} ms, {pages * 8 / 1024:.0f} MB touched | {shape(params)}"
                      + (" | " + "; ".join(QUOTED.sub("<v>", b) for b in busy[:5]) if busy else ""))
    for kind, values in totals.items():
        if values:
            values.sort()
            print(f"same {kind} lookup: {len(values)} calls, mean {sum(values) / len(values):.1f} ms, "
                  f"median {values[len(values) // 2]:.1f} ms, worst {values[-1]:.1f} ms")


if __name__ == "__main__":
    main()
