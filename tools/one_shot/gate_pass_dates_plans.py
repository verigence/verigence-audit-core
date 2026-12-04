"""Read-only: the gate pass dates read of My Day (daily_duty_checkers.check_vehicle_photos), as it
is and as two lookups driven from the papers on file, run as the application's role under
EXPLAIN ANALYZE. Prints counts, pages and whether both return the same rows -- never a value."""
from __future__ import annotations

import os
import re
from collections import defaultdict

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context

NOW = """
    WITH dated AS (
        SELECT DISTINCT ON (f.journey_id, f.di_document_id) f.journey_id, j.outlet_id::text AS outlet_id,
               f.effective_value #>> '{}' AS v
        FROM auditcore.journey_document_extracted_fields f
        JOIN auditcore.journeys j
          ON j.tenant_id = f.tenant_id AND j.journey_id = f.journey_id
         AND j.outlet_id = ANY(CAST(:o AS uuid[]))
        JOIN auditcore.evidence e
          ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id
         AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE'
        WHERE f.tenant_id = :t AND f.field_key = 'delivery_date'
          AND COALESCE(e.document_type_key, f.source_document_type_key) = 'gate_pass'
        ORDER BY f.journey_id, f.di_document_id, f.source_fact_version DESC NULLS LAST,
                 f.updated_at_utc DESC
    )
    SELECT DISTINCT journey_id::text AS journey_id, outlet_id, v FROM dated
    WHERE v ~ '^\\d{4}-\\d{2}-\\d{2}$' AND v BETWEEN :a AND :b
"""

DATED = "found AS (\n        SELECT f.journey_id, f.di_document_id, f.effective_value #>> '{}' AS v,\n               f.source_fact_version, f.updated_at_utc\n        FROM auditcore.evidence e\n        JOIN auditcore.journey_document_extracted_fields f\n          ON f.tenant_id = e.tenant_id AND f.journey_id = e.journey_id\n         AND f.di_document_id = e.di_document_id AND f.field_key = 'delivery_date'\n        WHERE e.tenant_id = :t AND e.association_status = 'ACTIVE' AND e.document_type_key = 'gate_pass'\n        UNION ALL\n        SELECT f.journey_id, f.di_document_id, f.effective_value #>> '{}' AS v,\n               f.source_fact_version, f.updated_at_utc\n        FROM auditcore.evidence e\n        JOIN auditcore.journey_document_extracted_fields f\n          ON f.tenant_id = e.tenant_id AND f.journey_id = e.journey_id\n         AND f.di_document_id = e.di_document_id AND f.field_key = 'delivery_date'\n        WHERE e.tenant_id = :t AND e.association_status = 'ACTIVE' AND e.document_type_key IS NULL AND f.source_document_type_key = 'gate_pass'\n    ), dated AS (\n        SELECT DISTINCT ON (journey_id, di_document_id) journey_id, v\n        FROM found\n        ORDER BY journey_id, di_document_id, source_fact_version DESC NULLS LAST, updated_at_utc DESC\n    )\n"
BY_PAPER = "WITH " + DATED + """
    SELECT DISTINCT d.journey_id::text AS journey_id, j.outlet_id::text AS outlet_id, d.v
    FROM dated d
    JOIN auditcore.journeys j
      ON j.tenant_id = :t AND j.journey_id = d.journey_id AND j.outlet_id = ANY(CAST(:o AS uuid[]))
    WHERE d.v ~ '^\\d{4}-\\d{2}-\\d{2}$' AND d.v BETWEEN :a AND :b
"""
REGISTER_TAIL = """
    SELECT CAST(d.v AS date) AS day, j.outlet_id, COUNT(DISTINCT d.journey_id) AS n
    FROM dated d
    JOIN auditcore.journeys j ON j.tenant_id = :t AND j.journey_id = d.journey_id
    WHERE d.v ~ '^\\d{4}-\\d{2}-\\d{2}$' AND j.outlet_id = ANY(CAST(:o AS uuid[]))
      AND CAST(d.v AS date) BETWEEN CAST(:a AS date) AND CAST(:b AS date)
    GROUP BY 1, 2
"""
REGISTER_NOW = """
    WITH dated AS (
        SELECT DISTINCT ON (f.journey_id, f.di_document_id) f.journey_id, f.effective_value #>> '{}' AS v
        FROM auditcore.journey_document_extracted_fields f
        JOIN auditcore.evidence e
          ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id
         AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE'
        WHERE f.tenant_id = :t AND f.field_key = 'delivery_date'
          AND COALESCE(e.document_type_key, f.source_document_type_key) = 'gate_pass'
        ORDER BY f.journey_id, f.di_document_id, f.source_fact_version DESC NULLS LAST, f.updated_at_utc DESC
    )""" + REGISTER_TAIL
REGISTER_BY_PAPER = "WITH " + DATED + REGISTER_TAIL

SCAN = re.compile(r"(Seq Scan|Index Only Scan|Index Scan|Bitmap Index Scan|Bitmap Heap Scan)"
                  r"(?: using (\S+))?(?: on (\S+))?.*?actual rows=([\d.]+) loops=(\d+)")
PAGES = re.compile(r"(?:hit|read)=(\d+)")


def report(c, title: str, sql: str, params: dict) -> None:
    plan = [str(r[0]) for r in c.execute(text("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) " + sql), params).all()]
    ms = next((float(m.group(1)) for line in plan if (m := re.search(r"Execution Time: ([\d.]+)", line))), 0.0)
    top = next((sum(int(x) for x in PAGES.findall(line.split("temp")[0])) for line in plan if line.strip().startswith("Buffers")), 0)
    by: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
    for n, line in enumerate(plan):
        m = SCAN.search(line)
        if not m:
            continue
        pages = 0
        for later in plan[n + 1:n + 12]:
            if "->" in later:
                break
            if later.strip().startswith("Buffers"):
                pages = sum(int(x) for x in PAGES.findall(later.split("temp")[0]))
                break
        key = f"{m.group(1)} {m.group(2) or m.group(3)}" + (f" on {m.group(3)}" if m.group(2) and m.group(3) else "")
        by[key][0] += pages
        by[key][1] += float(m.group(4)) * int(m.group(5))
        by[key][2] += int(m.group(5))
    print(f"\n===== {title}: {ms:.0f} ms, {top * 8 / 1024:.0f} MB of pages touched")
    for key, (pages, rows, loops) in sorted(by.items(), key=lambda kv: -kv[1][0])[:8]:
        print(f"  {pages * 8 / 1024:7.1f} MB | rows={rows:.0f} | times={loops:.0f} | {key}")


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
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        c.execute(text("SET LOCAL ROLE audit_core_runtime"))
        set_tenant_context(c, tenant)
        counts = c.execute(text("""
            SELECT (SELECT count(*) FROM auditcore.evidence WHERE tenant_id = :t) AS papers,
                   (SELECT count(*) FROM auditcore.evidence WHERE tenant_id = :t AND association_status = 'ACTIVE') AS on_file,
                   (SELECT count(*) FROM auditcore.evidence WHERE tenant_id = :t AND association_status = 'ACTIVE'
                       AND document_type_key = 'gate_pass') AS gate_passes,
                   (SELECT count(*) FROM auditcore.evidence WHERE tenant_id = :t AND association_status = 'ACTIVE'
                       AND document_type_key IS NULL) AS kind_not_set,
                   (SELECT count(*) FROM auditcore.journey_document_extracted_fields WHERE tenant_id = :t
                       AND field_key = 'delivery_date') AS delivery_dates,
                   (SELECT count(*) FROM auditcore.journey_document_extracted_fields WHERE tenant_id = :t
                       AND field_key = 'delivery_date' AND source_document_type_key = 'gate_pass') AS of_gate_pass_by_source"""),
            {"t": tenant}).mappings().one()
        print("counts:", " | ".join(f"{k}={v}" for k, v in counts.items()))
        outlets = [str(o) for o in c.execute(text(
            "SELECT DISTINCT outlet_id FROM auditcore.journeys WHERE tenant_id = :t AND outlet_id IS NOT NULL"), {"t": tenant}).scalars()]
        today = c.execute(text("SELECT (now() AT TIME ZONE 'Asia/Kolkata')::date")).scalar_one()
        for label, o, a, b in (("every outlet, today", outlets, today, today),
                               ("every outlet, last 31 days", outlets, today.fromordinal(today.toordinal() - 30), today),
                               ("one outlet, today", outlets[:1], today, today)):
            params = {"t": tenant, "o": o, "a": a.isoformat(), "b": b.isoformat()}
            before = sorted(tuple(r) for r in c.execute(text(NOW), params).all())
            after = sorted(tuple(r) for r in c.execute(text(BY_PAPER), params).all())
            print(f"\n{label}: {len(o)} outlets | rows as it is={len(before)} | by paper={len(after)} | same rows={before == after}")
            report(c, f"as it is ({label})", NOW, params)
            report(c, f"by paper ({label})", BY_PAPER, params)
            r_before = sorted(tuple(r) for r in c.execute(text(REGISTER_NOW), params).all())
            r_after = sorted(tuple(r) for r in c.execute(text(REGISTER_BY_PAPER), params).all())
            print(f"gate register count, {label}: rows as it is={len(r_before)} | by paper={len(r_after)} | same rows={r_before == r_after}")
            report(c, f"register as it is ({label})", REGISTER_NOW, params)
            report(c, f"register by paper ({label})", REGISTER_BY_PAPER, params)


if __name__ == "__main__":
    main()
