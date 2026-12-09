"""Read-only: which columns the uploaded dumps (DMS booking / delivery, insurance, scheme) carry,
how filled each is, and the categories of the low-cardinality ones. Column headers, counts and
category values only; no customer, staff or agent names, no numbers that identify a person.
Never writes."""
from __future__ import annotations

import json
import os
import re

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context

engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})

PEOPLE = re.compile(r"consult|exec|manag|leader|dse|salesm|employ|staff|user|mobile|phone|email|address|cust|pan\b|gst|aadh|"
                    r"contact|father|agent|person|owner|driver|created|modified|updated|name|\btl\b|\brm\b|\bsm\b|remark|comment|"
                    r"number|\bno\b|\bid\b|chassis|vin|engine|otf|pin", re.IGNORECASE)
HARD = re.compile(r"mobile|phone|email|address|remark|comment|number|\bno\b|\bid\b|chassis|vin|engine|otf", re.IGNORECASE)
SAFE_END = re.compile(r"(type|status|source|category|segment|fuel|mode|reason|stage|flag|model|variant|colou?r|location|"
                      r"branch|outlet|financier|bank|insurer|scheme|channel)\s*$", re.IGNORECASE)
DATE = re.compile(r"date|\bdt\b|\bon\b", re.IGNORECASE)
BAD_VALUE = re.compile(r"\d{6,}|@")


def j(label, value):
    print(f"## {label}: " + json.dumps(value, default=str, sort_keys=True), flush=True)


def values_ok(key: str) -> bool:
    if HARD.search(key):
        return False
    if SAFE_END.search(key) and not re.search(r"consult|exec|manag|leader|employ|staff|user|agent|person|created|modified|updated", key, re.IGNORECASE):
        return True
    return not PEOPLE.search(key)


LATEST = """
    WITH latest AS (
      SELECT DISTINCT ON (r.dealer_id, r.dump_kind,
                          coalesce(nullif(upper(btrim(r.booking_number)), ''), nullif(upper(btrim(r.chassis)), ''),
                                   CAST(r.dump_id AS text) || '-' || CAST(r.row_no AS text)))
             r.dealer_id, r.dump_kind, r.raw, r.event_date, r.journey_id
      FROM auditcore.p2_dms_dump_rows r
      JOIN auditcore.p2_dms_dumps u ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id AND u.status = 'ACTIVE'
      WHERE r.tenant_id = :t
      ORDER BY r.dealer_id, r.dump_kind,
               coalesce(nullif(upper(btrim(r.booking_number)), ''), nullif(upper(btrim(r.chassis)), ''),
                        CAST(r.dump_id AS text) || '-' || CAST(r.row_no AS text)),
               u.business_date DESC, u.uploaded_at_utc DESC, r.row_no)
"""


def rows(c, sql, **p):
    return [dict(r._mapping) for r in c.execute(text(sql), p)]


with engine.connect() as c:
    tenants = c.execute(text("SELECT p.tenant_id, p.project_name FROM auditcore.projects p ORDER BY p.project_name")).all()
    cols = rows(c, """SELECT table_name, column_name, data_type FROM information_schema.columns
                      WHERE table_schema = 'auditcore' AND table_name IN
                        ('p2_dms_dumps','p2_dms_dump_rows','p2_insurance_dumps','p2_insurance_dump_rows','p2_scheme_dumps','p2_scheme_dump_rows')
                      ORDER BY table_name, ordinal_position""")
    table_cols: dict[str, list[str]] = {}
    for r in cols:
        table_cols.setdefault(r["table_name"], []).append(f'{r["column_name"]}:{r["data_type"]}')
    j("table columns", table_cols)

for tenant_id, name in tenants:
    with engine.connect() as c:
        set_tenant_context(c, tenant_id)
        n = c.execute(text("SELECT count(*) FROM auditcore.p2_dms_dump_rows WHERE tenant_id = :t"), {"t": tenant_id}).scalar_one()
        if not n:
            continue
        print(f"\n===== {name}: {n} dump rows", flush=True)
        j("dumps", rows(c, """
            SELECT d.dealer_name, u.dump_kind, u.status, count(*) AS dumps, min(u.business_date) AS first_day, max(u.business_date) AS last_day
            FROM auditcore.p2_dms_dumps u JOIN auditcore.dealers d ON d.tenant_id = u.tenant_id AND d.dealer_id = u.dealer_id
            WHERE u.tenant_id = :t GROUP BY 1, 2, 3 ORDER BY 1, 2, 3""", t=tenant_id))
        j("records (each booking / vehicle once, newest dump)", rows(c, LATEST + """
            SELECT d.dealer_name, l.dump_kind, count(*) AS records, min(l.event_date) AS first_event, max(l.event_date) AS last_event,
                   count(l.journey_id) AS matched_to_journey,
                   to_char(date_trunc('month', l.event_date), 'YYYY-MM') AS month
            FROM latest l JOIN auditcore.dealers d ON d.tenant_id = :t AND d.dealer_id = l.dealer_id
            GROUP BY d.dealer_name, l.dump_kind, to_char(date_trunc('month', l.event_date), 'YYYY-MM') ORDER BY 1, 2, 7""", t=tenant_id))
        keys = rows(c, LATEST + """
            SELECT d.dealer_name, l.dump_kind, k.key,
                   count(*) FILTER (WHERE btrim(coalesce(k.value, '')) <> '') AS filled,
                   count(DISTINCT k.value) FILTER (WHERE btrim(coalesce(k.value, '')) <> '') AS distinct_values,
                   count(*) AS records
            FROM latest l JOIN auditcore.dealers d ON d.tenant_id = :t AND d.dealer_id = l.dealer_id,
                 jsonb_each_text(l.raw) k
            GROUP BY 1, 2, 3 ORDER BY 1, 2, 3""", t=tenant_id)
        by_group: dict[tuple[str, str], list[dict]] = {}
        for r in keys:
            by_group.setdefault((r["dealer_name"], r["dump_kind"]), []).append(r)
        for (dealer, kind), group in by_group.items():
            j(f"columns {dealer} / {kind}", [(r["key"], r["filled"], r["distinct_values"], r["records"]) for r in group])
        show = sorted({r["key"] for r in keys if 0 < r["distinct_values"] <= 40 and values_ok(r["key"])})
        dates = sorted({r["key"] for r in keys if DATE.search(r["key"]) and not HARD.search(r["key"])})
        if show:
            vals = rows(c, LATEST + """
                SELECT d.dealer_name, l.dump_kind, k.key, upper(btrim(k.value)) AS value, count(*) AS records,
                       count(l.journey_id) AS matched
                FROM latest l JOIN auditcore.dealers d ON d.tenant_id = :t AND d.dealer_id = l.dealer_id,
                     jsonb_each_text(l.raw) k
                WHERE k.key = ANY(:keys) AND btrim(coalesce(k.value, '')) <> ''
                GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 5 DESC""", t=tenant_id, keys=show)
            out: dict[str, dict[str, list]] = {}
            for r in vals:
                if BAD_VALUE.search(r["value"]) or len(r["value"]) > 60:
                    continue
                out.setdefault(f'{r["dealer_name"]} / {r["dump_kind"]}', {}).setdefault(r["key"], []).append((r["value"], r["records"]))
            for group, body in out.items():
                j(f"categories {group}", {k: v[:40] for k, v in body.items()})
        if dates:
            j("date columns (earliest and latest text as written)", rows(c, LATEST + """
                SELECT d.dealer_name, l.dump_kind, k.key, min(k.value) AS low, max(k.value) AS high
                FROM latest l JOIN auditcore.dealers d ON d.tenant_id = :t AND d.dealer_id = l.dealer_id,
                     jsonb_each_text(l.raw) k
                WHERE k.key = ANY(:keys) AND btrim(coalesce(k.value, '')) <> '' GROUP BY 1, 2, 3 ORDER BY 1, 2, 3""", t=tenant_id, keys=dates))
        for table in ("p2_insurance_dump_rows", "p2_scheme_dump_rows"):
            try:
                total = c.execute(text(f"SELECT count(*) FROM auditcore.{table} WHERE tenant_id = :t"), {"t": tenant_id}).scalar_one()
                j(f"{table} rows", total)
                if total and any(col.startswith("raw:") for col in table_cols.get(table, [])):
                    j(f"{table} columns", [(r["key"], r["filled"], r["distinct_values"]) for r in rows(c, f"""
                        SELECT k.key, count(*) FILTER (WHERE btrim(coalesce(k.value, '')) <> '') AS filled,
                               count(DISTINCT k.value) FILTER (WHERE btrim(coalesce(k.value, '')) <> '') AS distinct_values
                        FROM auditcore.{table} r, jsonb_each_text(r.raw) k WHERE r.tenant_id = :t GROUP BY 1 ORDER BY 1""", t=tenant_id)])
            except Exception as exc:  # noqa: BLE001 - a fact-find reports what it could not read
                c.rollback()
                set_tenant_context(c, tenant_id)
                j(f"{table} not read", type(exc).__name__)
print("done", flush=True)
