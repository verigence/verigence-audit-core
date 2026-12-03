"""One-off re-load of the Mahindra price masters (2026-10-21).

The live September books were loaded with dates typed by hand that do not
match the sheets (the 03 Sep book from 02 Sep, the 07 Sep EV additions from
03 Sep, no book for 01 Sep, no October book). Published versions cannot be
changed or hidden, and a RETIRED one still answers for its dates, so the
fix is to publish the right file again on each wrong date: the later upload
on a date wins. The re-review of PR 468 validated five uploads that give the
right book on every day:

  01Sep consolidated @ 2026-09-01   the OEM book for 1-2 Sep
  01Sep consolidated @ 2026-09-02   supersedes the 03 Sep book typed 02 Sep
  03Sep consolidated @ 2026-09-03   supersedes the EV versions typed 03 Sep
  02 Nos Added EV    @ 2026-09-07   the two additions from 7 Sep
  October            @ 2026-10-03   October from 3 Oct

The live 08 Sep and 19 Sep versions (the 03 Sep book plus the additions,
then plus Veero LNT) are already right and are not touched.

Run by the worker when AUDIT_CORE_MASTER_RELOAD_TAG is set. A tag containing
"-schemes" re-loads the scheme masters instead (``SCHEME_RELOAD_PLAN``,
review of PR 472); "-grids" loads only the two dealer discount grids
(``GRID_PLAN``) and "-octcarry" completes the October book with September's
prices for the variants it no longer lists (2026-11-01). Once per tag and
tenant (a durable claim in auditcore.oem_master_reload_runs). A DRY RUN
unless the tag ends with "-commit": every check is run and logged and the
transaction is rolled back. Per Mahindra tenant, ONE transaction: the five
ingests, an oem_master_uploads row for each (with the file stored where the
upload route stores it, when storage is configured), then the checks; any
failed check rolls everything back and is logged.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import Connection, Engine, text

from audit_core.db import set_platform_super_admin_context, set_tenant_context
from audit_core.oem_master_parsers import parse_price_list
from audit_core.oem_price_masters import (
    _master_content_type,
    _master_object_key,
    find_book_sku,
    ingest_price_list,
)
from audit_core.price_lists import OEM_NATIVE_PRICE_LIST_CODE, find_effective_price_plan

logger = structlog.get_logger(__name__)

DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "oem_masters" / "mahindra"
RELOAD_PLAN: tuple[tuple[str, date], ...] = (
    ("2026-09/Mahindra_Consolidated_Price_List_01Sep2026.xlsx", date(2026, 9, 1)),
    ("2026-09/Mahindra_Consolidated_Price_List_01Sep2026.xlsx", date(2026, 9, 2)),
    ("2026-09/Mahindra_Consolidated_Price_List_03Sep2026.xlsx", date(2026, 9, 3)),
    ("2026-09/02 Nos Added EV PRICE -07th Sept'26.xlsx", date(2026, 9, 7)),
    ("2026-10/Mahindra_Consolidated_Price_List_Oct2026.xlsx", date(2026, 10, 3)),
)
# SKUs in the book in force on each date after the re-load (the live-history
# harness and the re-review: 323 / 323 / 317 / 319 / 319 / 333 / 327). The 08
# and 19 Sep books are the live versions the plan does not touch: on those
# dates the check is "the same version, unchanged, still in force", and its
# count is printed (19 Sep depends on the live Veero sheet: 333 in the
# harness with a 26-row stand-in).
EXPECTED_SKUS: dict[date, int | None] = {
    date(2026, 9, 1): 323,
    date(2026, 9, 2): 323,
    date(2026, 9, 3): 317,
    date(2026, 9, 7): 319,
    date(2026, 9, 8): 319,
    date(2026, 9, 19): None,
    # 327 printed + 29 September SKUs October does not print: since the
    # standing rule of 2 Nov 2026 the ingest itself keeps them (what the
    # "-octcarry" job did for the live October book on 1 Nov).
    date(2026, 10, 3): 356,
}
UNTOUCHED_DATES = (date(2026, 9, 8), date(2026, 9, 19))
SPOT_PRICES = (
    ("MAXX CITY", "MAXX CITY 1.5 LX BS6.2", date(2026, 9, 15), Decimal("839501.15")),
    ("MAXX CITY", "MAXX CITY 1.5 LX BS6.2", date(2026, 10, 15), Decimal("852000.62")),
)


def mahindra_tenants(engine: Engine) -> list[str]:
    with engine.begin() as connection:
        set_platform_super_admin_context(connection)
        return list(connection.execute(text(
            """
            SELECT p.tenant_id FROM auditcore.projects p JOIN auditcore.oems o ON o.oem_id = p.oem_id
            WHERE o.oem_code = 'MAHINDRA' AND p.project_status = 'ACTIVE'
              AND p.audit_type = 'SALES'  -- a service audit has no sales masters (2026-11-05)
            ORDER BY p.tenant_id
            """
        )).scalars().all())


def _book(connection: Connection, tenant_id: str, on: date) -> tuple[dict[str, Any] | None, set[UUID]]:
    plan, items = _book_items(connection, tenant_id, on)
    return plan, {sku for sku, _, _ in items}


def _book_items(connection: Connection, tenant_id: str, on: date) -> tuple[dict[str, Any] | None, set[tuple]]:
    """The version in force on the date and its (sku, component, amount) rows."""
    plan = find_effective_price_plan(connection, tenant_id=tenant_id, effective_on=on)
    if plan is None:
        return None, set()
    items = {tuple(r) for r in connection.execute(text(
        "SELECT product_sku_id, component_key, standard_amount FROM auditcore.price_list_items "
        "WHERE tenant_id = :t AND price_list_version_id = :v"
    ), {"t": tenant_id, "v": plan["price_list_version_id"]}).all()}
    return plan, items


def _priced_on_some_date(connection: Connection, tenant_id: str) -> set[UUID]:
    """Every SKU in a version that is in force on at least one date: the
    highest version of each effective date of the OEM's own book."""
    return set(connection.execute(text(
        """
        WITH top AS (
            SELECT DISTINCT ON (v.effective_from) v.price_list_version_id
            FROM auditcore.price_list_versions v
            JOIN auditcore.price_lists pl ON pl.tenant_id = v.tenant_id AND pl.price_list_id = v.price_list_id
            WHERE v.tenant_id = :t AND pl.price_list_code = :code AND v.lifecycle_status IN ('PUBLISHED', 'RETIRED')
            ORDER BY v.effective_from, v.version_no DESC
        )
        SELECT DISTINCT i.product_sku_id FROM auditcore.price_list_items i JOIN top USING (price_list_version_id)
        WHERE i.tenant_id = :t
        """
    ), {"t": tenant_id, "code": OEM_NATIVE_PRICE_LIST_CODE}).scalars())


def _claim(engine: Engine, tag: str, tenant_id: str, mode: str) -> bool:
    with engine.begin() as connection:
        return connection.execute(text(
            "INSERT INTO auditcore.oem_master_reload_runs (reload_tag, tenant_id, mode) VALUES (:g, :t, :m) "
            "ON CONFLICT DO NOTHING RETURNING tenant_id"
        ), {"g": tag, "t": tenant_id, "m": mode}).first() is not None


def _finish(engine: Engine, tag: str, tenant_id: str, status: str, summary: dict[str, Any]) -> None:
    with engine.begin() as connection:
        connection.execute(text(
            "UPDATE auditcore.oem_master_reload_runs SET status = :s, summary = CAST(:j AS jsonb), finished_at_utc = now() "
            "WHERE reload_tag = :g AND tenant_id = :t"
        ), {"s": status, "j": json.dumps(summary, default=str), "g": tag, "t": tenant_id})


def reload_tenant(connection: Connection, *, tenant_id: str, tag: str, store: bool) -> dict[str, Any]:
    """The five ingests and every check, on one open transaction. Returns
    {"checks": [...], "passed": bool, "uploads": [...]}; the caller commits
    or rolls back. ``store`` puts each file in object storage (commit runs)."""
    set_platform_super_admin_context(connection)
    set_tenant_context(connection, tenant_id)
    project = connection.execute(text(
        "SELECT p.oem_id, o.oem_code FROM auditcore.projects p JOIN auditcore.oems o ON o.oem_id = p.oem_id "
        "WHERE p.tenant_id = :t"), {"t": tenant_id}).mappings().one()
    actor = f"worker:{tag}"[:160]
    before = {d: _book_items(connection, tenant_id, d) for d in EXPECTED_SKUS}
    priced_before = _priced_on_some_date(connection, tenant_id)

    uploads: list[dict[str, Any]] = []
    conflicts: list[str] = []
    for relative, on in RELOAD_PLAN:
        path = DATA_DIR / relative
        content = path.read_bytes()
        parsed = parse_price_list(content, filename=path.name)
        stats: dict[str, Any] = {}
        upload_id = connection.execute(text(
            """
            INSERT INTO auditcore.oem_master_uploads (
                tenant_id, oem_code, master_kind, source_filename, source_sha256, effective_from, status,
                row_counts, preview, uploaded_by_actor_id
            ) VALUES (:t, :oem, 'PRICE_LIST', :name, :sha, :eff, 'STAGED', CAST(:rows AS jsonb),
                      CAST(:preview AS jsonb), :actor) RETURNING upload_id
            """
        ), {"t": tenant_id, "oem": project["oem_code"], "name": path.name, "sha": hashlib.sha256(content).hexdigest(),
            "eff": on, "rows": json.dumps({"priceRows": len(parsed.price_rows), **parsed.meta}, default=str),
            "preview": json.dumps({"reloadTag": tag, "warnings": parsed.warnings}), "actor": actor}).scalar_one()
        version_id, _ = ingest_price_list(connection, tenant_id=tenant_id, oem_id=project["oem_id"], effective_from=on,
                                          parsed=parsed, actor_id=actor, stats=stats)
        conflicts += stats.get("modelIdentityConflicts", [])
        stored = None
        if store:
            key = _master_object_key(tenant_id=tenant_id, oem_code=project["oem_code"], master_kind="PRICE_LIST",
                                     effective_from=on, upload_id=upload_id, filename=path.name)
            try:
                from audit_core.uc03_p2_storage import get_p2_document_storage

                get_p2_document_storage().put_object(key, content, content_type=_master_content_type(path.name))
                stored = key
            except Exception as exc:  # noqa: BLE001 - the figures are published; the file is noted as not stored
                logger.warning("oem_master_reload_file_not_stored", tenant_id=tenant_id, file=path.name,
                               error=exc.__class__.__name__)
        connection.execute(text(
            """
            UPDATE auditcore.oem_master_uploads
            SET status = 'PUBLISHED', published_at_utc = now(), price_list_version_id = :v, source_object_key = :key,
                row_counts = row_counts || CAST(:stats AS jsonb)
            WHERE tenant_id = :t AND upload_id = :u
            """
        ), {"v": version_id, "key": stored, "stats": json.dumps(stats, default=str), "t": tenant_id, "u": upload_id})
        uploads.append({"file": path.name, "effectiveFrom": on, "uploadId": upload_id, "stored": stored is not None,
                        "uploaded": stats.get("uploaded"), "carriedForward": stats.get("carriedForward"),
                        "withdrawn": stats.get("withdrawn")})

    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, expected: Any, actual: Any) -> None:
        checks.append({"check": name, "ok": bool(ok), "expected": expected, "actual": actual})

    for on, expected in EXPECTED_SKUS.items():
        plan, items = _book_items(connection, tenant_id, on)
        skus = {sku for sku, _, _ in items}
        if on in UNTOUCHED_DATES and before[on][0] is not None and before[on][0]["effective_from"] > date(2026, 9, 7):
            # Every price row the same (a re-derived copy of the version, if
            # any, carries the same rows).
            was_plan, was_items = before[on]
            check(f"book on {on}: the live book, every price row unchanged", items == was_items,
                  f"{len({s_ for s_, _, _ in was_items})} SKUs from {was_plan['effective_from']}",
                  f"{len(skus)} SKUs from {plan['effective_from'] if plan else '-'}"
                  + ("" if items == was_items else f", {len(items ^ was_items)} rows differ"))
            if expected is not None:
                check(f"SKUs in force on {on}", len(skus) == expected, expected, len(skus))
            continue
        if expected is None:  # no live version from that date: the 7 Sep book carries on
            expected = EXPECTED_SKUS[date(2026, 9, 7)]
        check(f"SKUs in force on {on}", len(skus) == expected, expected, len(skus))
    for model, variant, on, price in SPOT_PRICES:
        found = find_book_sku(connection, tenant_id=tenant_id, model_text=model, variant_text=variant, effective_on=on)
        actual = Decimal(str(found["sku"]["ex_showroom"])) if found["sku"] else found["reason"]
        check(f"{variant} ex-showroom on {on}", actual == price, str(price), str(actual))
    priced_after = _priced_on_some_date(connection, tenant_id)
    lost = priced_before - priced_after
    check("every SKU priced on some date before is priced on some date after", not lost, 0, len(lost))
    check("model identity conflicts", not conflicts, 0, conflicts or 0)
    for row in checks:
        logger.info("oem_master_reload_check", tenant_id=tenant_id, tag=tag, **{k: str(v) for k, v in row.items()})
    return {"checks": checks, "passed": all(c["ok"] for c in checks), "uploads": uploads,
            "booksAfter": {str(d): len(_book(connection, tenant_id, d)[1]) for d in sorted(EXPECTED_SKUS)}}


# ── the scheme masters (2026-10-21; the review of PR 472) ─────────────────────
# A tag containing "-schemes" runs this plan instead of the price books (which
# are already re-loaded): the bulletins, the corporate policy and the dealer
# grid, in order, with the dates the documents print. The live September
# schemes were loaded on 08 Sep and the August grid on 05 Sep by the old
# ingestion (rows stored model-wide for variants nothing resolved, the grid
# lines for 3XO / 7XO / MAXX / XUV400 with no model). A version answers from
# its date, so each file is published on its own date AND again on every
# date a live version of its kind was loaded inside its validity: the later
# upload on a date wins, and its tombstones withdraw the old schemes the
# re-upload no longer names.
SCHEME_RELOAD_PLAN: tuple[tuple[str, str, date, date | None], ...] = (
    ("CONSUMER_SCHEME", "2026-09/Consumer Scheme Bhubaneswar RO_Sep'26.pdf", date(2026, 9, 3), date(2026, 9, 30)),
    ("EXCHANGE_SCHEME", "2026-09/Exchange scheme Sept'26 - Bhubaneswar.pdf", date(2026, 9, 3), date(2026, 9, 30)),
    ("CORPORATE_POLICY", "2026-09/260903 Sept'26 Corporate Privilege Policy Mahindra PV and CV.xlsx",
     date(2026, 9, 3), date(2026, 9, 30)),
    ("CONSUMER_SCHEME", "2026-10/Consumer Scheme Bhubaneswar RO_Oct'26.pdf", date(2026, 10, 3), date(2026, 10, 31)),
    ("EXCHANGE_SCHEME", "2026-10/Exchange scheme Oct'26 - B'newar_Raipur_Patna_Guwa.pdf",
     date(2026, 10, 3), date(2026, 10, 31)),
    ("CORPORATE_POLICY", "2026-10/261003 Oct'26 Corporate Privilege Policy Mahindra PV and CV.xlsx",
     date(2026, 10, 3), date(2026, 10, 31)),
)
# The dates printed above are checked against each document; a file listed
# here is in force to the date given instead. Product owner, 5 Nov 2026:
# November has no new consumer, exchange or corporate bulletin -- October's
# stand for November. Superseded for the consumer bulletin on 21 Nov 2026:
# the "Monthly Consumer Scheme Bulletin Nov'26" (w.e.f. 4 Nov) exists and is
# loaded by the "-novconsumer" job below, so from 4 Nov November's consumer
# schemes answer, not October's. Do not re-run "-schemes" without first
# taking that into account (its October-equals-November check now fails).
SCHEME_VALID_TO: dict[str, date] = {
    "2026-10/Consumer Scheme Bhubaneswar RO_Oct'26.pdf": date(2026, 11, 30),
    "2026-10/Exchange scheme Oct'26 - B'newar_Raipur_Patna_Guwa.pdf": date(2026, 11, 30),
    "2026-10/261003 Oct'26 Corporate Privilege Policy Mahindra PV and CV.xlsx": date(2026, 11, 30),
}
# (The dealer discount grids left this plan on 5 Nov 2026: they load by
# their own "-grids" / "-month" jobs, and November's grid stands from 4 Nov.)
SCHEME_CHECK_DATES = (date(2026, 9, 15), date(2026, 10, 15), date(2026, 11, 10))
# October's benefits must answer on this November date for every SKU on sale.
SCHEME_CARRY_CHECK = (date(2026, 10, 15), date(2026, 11, 10))
# Models with at least one scheme row applied (consumer, exchange, scrappage,
# welcome, corporate) on each check date, from the dry run on the live-shaped
# copy; a re-load that applies to fewer models fails.
EXPECTED_MODELS_WITH_SCHEMES: dict[date, int] = {date(2026, 9, 15): 16, date(2026, 10, 15): 16,
                                                 date(2026, 11, 10): 16}
SCHEME_SPOT_CHECKS = (
    # Utkal's deal: XUV 3XO AX5 PM MT, the September cash offer.
    ("XUV 3XO", "AX5 PM MT", date(2026, 9, 15), "CASH_DISCOUNT", Decimal(30000)),
)
_KIND_CATEGORIES = {
    "CONSUMER_SCHEME": ("CONSUMER",),
    "EXCHANGE_SCHEME": ("EXCHANGE", "SCRAPPAGE", "WELCOME"),
    "CORPORATE_POLICY": ("CORPORATE",),
}


def _shadow_dates(connection: Connection, tenant_id: str, kind: str, on: date, until: date | None) -> list[date]:
    """The dates after ``on`` (up to ``until``) a live version of this kind was
    loaded on, before this re-load: the file is published again on each."""
    if kind == "DISCOUNT_GRID":
        rows = connection.execute(text(
            "SELECT DISTINCT effective_from FROM auditcore.dealer_discount_grid_versions WHERE tenant_id = :t "
            "AND lifecycle_status IN ('PUBLISHED', 'RETIRED') AND effective_from > :on "
            "AND (CAST(:until AS date) IS NULL OR effective_from < :until) ORDER BY 1"
        ), {"t": tenant_id, "on": on, "until": until}).scalars().all()
    else:
        rows = connection.execute(text(
            """
            SELECT DISTINCT v.effective_from FROM auditcore.discount_scheme_versions v
            JOIN auditcore.discount_schemes s ON s.tenant_id = v.tenant_id AND s.discount_scheme_id = v.discount_scheme_id
            WHERE v.tenant_id = :t AND v.lifecycle_status = 'PUBLISHED' AND s.scheme_category = ANY(:cats)
              AND v.effective_from > :on AND (CAST(:until AS date) IS NULL OR v.effective_from <= :until)
            ORDER BY 1
            """
        ), {"t": tenant_id, "on": on, "until": until, "cats": list(_KIND_CATEGORIES[kind])}).scalars().all()
    return list(rows)


def _standing_rows(connection: Connection, tenant_id: str, on: date) -> list[dict[str, Any]]:
    """Every eligibility row of the scheme versions standing on the date."""
    return [dict(r) for r in connection.execute(text(
        """
        WITH started AS (
            SELECT DISTINCT ON (v.discount_scheme_id) v.discount_scheme_id, v.discount_scheme_version_id, v.effective_to
            FROM auditcore.discount_scheme_versions v
            WHERE v.tenant_id = :t AND v.lifecycle_status = 'PUBLISHED' AND v.effective_from <= :on
            ORDER BY v.discount_scheme_id, v.effective_from DESC, v.created_at_utc DESC
        )
        SELECT pm.model_name, e.variant_id, e.criteria, ds.scheme_code, ds.scheme_name
        FROM started s
        JOIN auditcore.discount_schemes ds
          ON ds.tenant_id = :t AND ds.discount_scheme_id = s.discount_scheme_id
        JOIN auditcore.discount_scheme_eligibility e
          ON e.tenant_id = :t AND e.discount_scheme_version_id = s.discount_scheme_version_id
        JOIN auditcore.product_models pm ON pm.model_id = e.model_id
        WHERE (s.effective_to IS NULL OR s.effective_to >= :on)
          AND EXISTS (SELECT 1 FROM auditcore.discount_scheme_benefits b
                      WHERE b.tenant_id = :t AND b.discount_scheme_version_id = s.discount_scheme_version_id)
        """
    ), {"t": tenant_id, "on": on}).mappings().all()]


def reload_schemes_tenant(connection: Connection, *, tenant_id: str, tag: str, store: bool) -> dict[str, Any]:
    """The scheme plan and every check, on one open transaction (the caller
    commits or rolls back), like ``reload_tenant``."""
    from audit_core.oem_master_parsers import parse_master
    from audit_core.oem_price_masters import (
        grid_lines_unbound_to_books,
        ingest_corporate_policy,
        ingest_discount_document,
        ingest_discount_grid,
    )
    from audit_core.uc03_deal_reconciliation import _applicable_benefits

    set_platform_super_admin_context(connection)
    set_tenant_context(connection, tenant_id)
    project = connection.execute(text(
        "SELECT p.oem_id, o.oem_code FROM auditcore.projects p JOIN auditcore.oems o ON o.oem_id = p.oem_id "
        "WHERE p.tenant_id = :t"), {"t": tenant_id}).mappings().one()
    actor = f"worker:{tag}"[:160]
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, expected: Any, actual: Any) -> None:
        checks.append({"check": name, "ok": bool(ok), "expected": expected, "actual": actual})

    grid_dates = [on for kind, _, on, _ in SCHEME_RELOAD_PLAN if kind == "DISCOUNT_GRID"]
    planned: list[tuple[str, Path, date, date | None]] = []
    printed_to: dict[Path, date | None] = {}
    for kind, relative, on, until in SCHEME_RELOAD_PLAN:
        printed_to[DATA_DIR / relative] = until
        valid_to = SCHEME_VALID_TO.get(relative, until)
        shadow_until = valid_to if kind != "DISCOUNT_GRID" else next((d for d in grid_dates if d > on), None)
        for when in [on, *_shadow_dates(connection, tenant_id, kind, on, shadow_until)]:
            planned.append((kind, DATA_DIR / relative, when, valid_to))

    uploads: list[dict[str, Any]] = []
    grid_versions: list[tuple[date, Any]] = []
    for kind, path, on, until in planned:
        content = path.read_bytes()
        parsed = parse_master(kind, content, filename=path.name)
        plan_from = next(d for k, r, d, _ in SCHEME_RELOAD_PLAN if DATA_DIR / r == path)
        if on == plan_from:
            check(f"{path.name}: the dates the document prints", parsed.effective_from_hint == on
                  and (kind == "DISCOUNT_GRID" or parsed.effective_to_hint == printed_to[path]),
                  f"{on} to {printed_to[path]}", f"{parsed.effective_from_hint} to {parsed.effective_to_hint}")
        upload_id = connection.execute(text(
            """
            INSERT INTO auditcore.oem_master_uploads (
                tenant_id, oem_code, master_kind, source_filename, source_sha256, effective_from, status,
                row_counts, preview, uploaded_by_actor_id
            ) VALUES (:t, :oem, :kind, :name, :sha, :eff, 'STAGED', CAST(:rows AS jsonb), CAST(:preview AS jsonb), :actor)
            RETURNING upload_id
            """
        ), {"t": tenant_id, "oem": project["oem_code"], "kind": kind, "name": path.name,
            "sha": hashlib.sha256(content).hexdigest(), "eff": on,
            "rows": json.dumps({"discountRows": len(parsed.discount_rows), "corporateRows": len(parsed.corporate_benefits),
                                "gridRows": len(parsed.grid_rows)}),
            "preview": json.dumps({"reloadTag": tag, "warnings": parsed.warnings[:50]}), "actor": actor}).scalar_one()
        common = {"tenant_id": tenant_id, "oem_id": project["oem_id"], "oem_code": project["oem_code"],
                  "effective_from": on, "parsed": parsed, "actor_id": actor}
        if kind == "DISCOUNT_GRID":
            summary = ingest_discount_grid(connection, upload_id=upload_id, **common)
            grid_versions.append((on, summary["gridVersionId"]))
        elif kind == "CORPORATE_POLICY":
            summary = ingest_corporate_policy(connection, upload_id=upload_id, effective_to=until, **common)
        else:
            summary = ingest_discount_document(connection, master_kind=kind, effective_to=until, **common)
        stored = None
        if store:
            key = _master_object_key(tenant_id=tenant_id, oem_code=project["oem_code"], master_kind=kind,
                                     effective_from=on, upload_id=upload_id, filename=path.name)
            try:
                from audit_core.uc03_p2_storage import get_p2_document_storage

                get_p2_document_storage().put_object(key, content, content_type=_master_content_type(path.name))
                stored = key
            except Exception as exc:  # noqa: BLE001 - the figures are published; the file is noted as not stored
                logger.warning("oem_master_reload_file_not_stored", tenant_id=tenant_id, file=path.name,
                               error=exc.__class__.__name__)
        connection.execute(text(
            "UPDATE auditcore.oem_master_uploads SET status = 'PUBLISHED', published_at_utc = now(), "
            "source_object_key = :key, discount_scheme_summary = CAST(:summary AS jsonb) "
            "WHERE tenant_id = :t AND upload_id = :u"
        ), {"key": stored, "summary": json.dumps(summary, default=str), "t": tenant_id, "u": upload_id})
        uploads.append({"file": path.name, "kind": kind, "effectiveFrom": on, "effectiveTo": until,
                        "uploadId": upload_id, "stored": stored is not None,
                        "published": summary.get("published"), "tombstoned": summary.get("tombstoned"),
                        "unresolved": len(summary.get("unresolved") or []),
                        "unresolvedVariants": len(summary.get("unresolvedVariants") or []),
                        "gridResolved": summary.get("resolved")})

    # A grid line must be bound to a model of every book the grid is used with
    # (the October grid, dated 1 Oct, named the new Scorpio N, which only the
    # book of 3 Oct prices; review of PR 472).
    for on, grid_version_id in grid_versions:
        gaps = grid_lines_unbound_to_books(connection, tenant_id=tenant_id, oem_id=project["oem_id"],
                                           oem_code=project["oem_code"], grid_version_id=grid_version_id)
        check(f"discount grid of {on}: every line bound to a model of the books it is used with", not gaps, [], gaps)

    applied: dict[str, dict[str, int]] = {}
    for on in SCHEME_CHECK_DATES:
        rows = _standing_rows(connection, tenant_id, on)
        per_model: dict[str, int] = {}
        model_wide_unresolved = 0
        for row in rows:
            criteria = row["criteria"] or {}
            if row["variant_id"] is None and criteria.get("scope") != "UNRESOLVED" and criteria.get(
                    "unresolvedVariantTexts"):
                model_wide_unresolved += 1
                # The check reports a count; the rows say which schemes and variant texts they are.
                logger.info("oem_master_reload_model_wide_unresolved_row", tenant_id=tenant_id, tag=tag,
                            on=str(on), model=row["model_name"], scheme_code=row["scheme_code"],
                            scheme_name=row["scheme_name"],
                            unresolved_variant_texts=str(criteria.get("unresolvedVariantTexts")),
                            criteria=str(criteria))
            if criteria.get("scope") == "UNRESOLVED":
                continue
            per_model[row["model_name"]] = per_model.get(row["model_name"], 0) + 1
        applied[str(on)] = dict(sorted(per_model.items()))
        check(f"model-wide rows of unresolved variants applied on {on}", model_wide_unresolved == 0, 0,
              model_wide_unresolved)
        check(f"models with a scheme applied on {on}", len(per_model) >= EXPECTED_MODELS_WITH_SCHEMES[on],
              f">= {EXPECTED_MODELS_WITH_SCHEMES[on]}", len(per_model))
    for model, variant, on, key, amount in SCHEME_SPOT_CHECKS:
        found = find_book_sku(connection, tenant_id=tenant_id, model_text=model, variant_text=variant, effective_on=on)
        actual: Any = found["reason"]
        if found["sku"]:
            sku = connection.execute(text("SELECT model_id, variant_id FROM auditcore.product_skus "
                                          "WHERE product_sku_id = :s"), {"s": found["sku"]["product_sku_id"]}).one()
            benefits = _applicable_benefits(connection, tenant_id=tenant_id, model_id=sku[0], variant_id=sku[1],
                                            effective_on=on, basis="INDIVIDUAL", variant_name=variant)
            actual = next((Decimal(str(b["amount_value"])) for b in benefits if b["canonical_key"] == key), None)
        check(f"{model} {variant} {key} on {on}", actual == amount, str(amount), str(actual))
    # October's bulletins stand for November (product owner, 5 Nov 2026):
    # every SKU on sale on the November date gets the benefits it got in
    # October, scheme for scheme.
    october, november = SCHEME_CARRY_CHECK
    differ: list[dict[str, Any]] = []
    plan_on = find_effective_price_plan(connection, tenant_id=tenant_id, effective_on=november)
    skus = connection.execute(text(
        """
        SELECT DISTINCT s.product_sku_id, s.model_id, s.variant_id, pv.variant_name
        FROM auditcore.price_list_items i JOIN auditcore.product_skus s ON s.product_sku_id = i.product_sku_id
        JOIN auditcore.product_variants pv ON pv.variant_id = s.variant_id
        WHERE i.tenant_id = :t AND i.price_list_version_id = :v AND NOT (i.metadata ? 'carriedReason')
        """
    ), {"t": tenant_id, "v": plan_on["price_list_version_id"]}).all() if plan_on else []
    def got(on: date, sku_id: Any, model_id: Any, variant_id: Any, variant_name: str) -> list[tuple[str, str]]:
        return sorted((str(b["canonical_key"]), str(b["amount_value"])) for b in _applicable_benefits(
            connection, tenant_id=tenant_id, model_id=model_id, variant_id=variant_id, effective_on=on,
            basis="INDIVIDUAL", variant_name=variant_name, product_sku_id=sku_id))

    for sku_id, model_id, variant_id, variant_name in skus:
        before = got(october, sku_id, model_id, variant_id, variant_name)
        after = got(november, sku_id, model_id, variant_id, variant_name)
        if before != after:
            differ.append({"variant": variant_name, "october": before, "november": after})
    check(f"every SKU on sale on {november} gets the benefits it got on {october} ({len(skus)} SKUs)",
          bool(skus) and not differ, [], differ[:30])

    def scheme_rows(on: date) -> set[tuple[str, str, str]]:
        return {(str(r["scheme_code"]), str(r["model_name"]), str(r["variant_id"]))
                for r in _standing_rows(connection, tenant_id, on)}

    october_rows, november_rows = scheme_rows(october), scheme_rows(november)
    check(f"every scheme row standing on {october} (consumer, exchange, corporate) stands on {november}",
          bool(october_rows) and october_rows == november_rows, len(october_rows),
          {"same": len(october_rows & november_rows), "onlyOctober": sorted(october_rows - november_rows)[:20],
           "onlyNovember": sorted(november_rows - october_rows)[:20]})
    for row in checks:
        logger.info("oem_master_reload_check", tenant_id=tenant_id, tag=tag, **{k: str(v) for k, v in row.items()})
    return {"checks": checks, "passed": all(c["ok"] for c in checks), "uploads": uploads, "appliedPerModel": applied}


# ── the two dealer discount grids only (2026-11-01) ────────────────────────────
# A tag containing "-grids" loads the dealer discount grids of the scheme plan
# and nothing else: the September grid (the "Aug 2026" file, which prints
# "Effective 1st Sep 2026") on 1 Sep and again on 5 Sep, the date the live
# grid was typed with (the later upload on a date wins), and the October grid
# on 1 Oct. The bulletins stay as they are: their re-load still fails its
# "model-wide rows of unresolved variants" check, and the grids do not
# depend on them. The October grid is loaded first so that each September
# grid is read only against the September books (a grid line is bound to the
# models of the books in force until the next grid starts).
GRID_PLAN: tuple[tuple[str, date], ...] = (
    ("2026-10/Odisha PV & CV Discount Grid-1 Oct 2026.xlsx", date(2026, 10, 1)),
    ("2026-09/Odisha PV & CV Discount Grid-1 Aug 2026.xlsx", date(2026, 9, 1)),
)
GRID_CHECK_DATES = (date(2026, 9, 15), date(2026, 10, 15))
# What the grid gives a model on each check date, as the two files print it
# (model name in the book -> (line, in scope, agreed buffer or tiers, out of
# territory)). September: one buffer; SCORPIO N Old out of scope. October:
# three tiers (no in-house insurance / with insurance / with EW), +5K out of
# territory.
GRID_SPOT_CHECKS: tuple[tuple[date, str, str | None, str, bool, Any, Decimal | None], ...] = (
    (date(2026, 9, 15), "XUV3XO", "AX5 PM MT", "3XO", True, Decimal("7000.00"), Decimal("3000.00")),
    (date(2026, 9, 15), "SCORPIO N", None, "SCORPIO N Old", False, None, None),
    (date(2026, 9, 15), "NEW SCORPIO N", None, "SCORPIO N New", True, Decimal("0.00"), Decimal("0.00")),
    (date(2026, 9, 15), "PICK UP", "BOL CAMPER 2WD BS6.2 - Refresh", "Camper", True, Decimal("0.00"), Decimal("3000.00")),
    (date(2026, 9, 15), "MAXX HD", "MAXX HD 2.0L SXi AC - BS6.2", "MAXX HD 2.0", True, Decimal("0.00"), Decimal("3000.00")),
    (date(2026, 10, 15), "XUV3XO", "AX5 PM MT", "XUV 3XO", True,
     {"BASE": "5000.00", "WITH_INSURANCE": "7000.00", "WITH_EW_INSURANCE": "10000.00"}, Decimal("5000.00")),
    (date(2026, 10, 15), "NEW SCORPIO N", None, "SCORPIO-N", True,
     {"BASE": "0.00", "WITH_INSURANCE": "0.00", "WITH_EW_INSURANCE": "5000.00"}, Decimal("5000.00")),
    (date(2026, 10, 15), "VEERO", None, "Veero", True,
     {"BASE": "7000.00", "WITH_INSURANCE": "10000.00", "WITH_EW_INSURANCE": "10000.00"}, Decimal("5000.00")),
    # 2026-11-02, product owner: what the October grid does not cover is
    # September's -- XUV400 (no October line), the old Scorpio N (sold in
    # October from the September series) -- and a line covers the OEM's
    # variant lines of its model: "BE6" the BE 6 SPORTEQ, "BOLERO NEO" the
    # Bolero Neo Plus.
    (date(2026, 10, 15), "XUV400", None, "XUV400 EV", True, Decimal("5000.00"), Decimal("3000.00")),
    (date(2026, 10, 15), "SCORPIO N", None, "SCORPIO N Old", False, None, None),
    (date(2026, 9, 15), "BE6 SPORTEQ", None, "BE6", True, Decimal("5000.00"), Decimal("3000.00")),
    (date(2026, 10, 15), "BE6 SPORTEQ", None, "BE6", True,
     {"BASE": "0.00", "WITH_INSURANCE": "0.00", "WITH_EW_INSURANCE": "5000.00"}, Decimal("5000.00")),
    (date(2026, 9, 15), "BOLERO NEO PLUS", "P10 BS6.2", "BOLERO NEO", True, Decimal("5000.00"), Decimal("3000.00")),
    (date(2026, 10, 15), "BOLERO NEO PLUS", "P10 BS6.2", "BOLERO NEO", True,
     {"BASE": "5000.00", "WITH_INSURANCE": "5000.00", "WITH_EW_INSURANCE": "7000.00"}, Decimal("5000.00")),
)


def grid_by_model(connection: Connection, tenant_id: str, on: date) -> list[dict[str, Any]]:
    """For every model the book in force on the date prices: the grid line it
    gets that day (``grid_row_for_model``, the deal check's own lookup), or
    none. The table the product owner reviews."""
    from audit_core.oem_price_masters import grid_row_for_model

    plan = find_effective_price_plan(connection, tenant_id=tenant_id, effective_on=on)
    if plan is None:
        return []
    out: list[dict[str, Any]] = []
    for model_id, model_name in connection.execute(text(
        """
        SELECT DISTINCT pm.model_id, pm.model_name FROM auditcore.price_list_items i
        JOIN auditcore.product_skus s ON s.product_sku_id = i.product_sku_id
        JOIN auditcore.product_models pm ON pm.model_id = s.model_id
        WHERE i.tenant_id = :t AND i.price_list_version_id = :v ORDER BY pm.model_name
        """
    ), {"t": tenant_id, "v": plan["price_list_version_id"]}).all():
        row = grid_row_for_model(connection, tenant_id=tenant_id, model_id=model_id, effective_on=on)
        raw = (row or {}).get("raw") or {}
        raw = raw if isinstance(raw, dict) else json.loads(raw)
        out.append({
            "model": model_name, "line": (row or {}).get("model_alias"),
            "gridVersionNo": (row or {}).get("version_no"), "inScope": (row or {}).get("in_scope"),
            "agreedBuffer": str(row["agreed_buffer_amount"]) if row and row.get("agreed_buffer_amount") is not None else None,
            "tiers": raw.get("tiers"),
            "outOfTerritory": str(row["out_of_territory_amount"]) if row and row.get("out_of_territory_amount") is not None else None,
            "bookingProtectionDays": (row or {}).get("booking_protection_days"),
            "fromPreviousGrid": bool((row or {}).get("carriedFromPreviousGrid")),
        })
    return out


def reload_grids_tenant(connection: Connection, *, tenant_id: str, tag: str, store: bool) -> dict[str, Any]:
    """The two grids and their checks, on one open transaction (the caller
    commits or rolls back), like ``reload_schemes_tenant``."""
    from audit_core.oem_master_parsers import parse_master
    from audit_core.oem_price_masters import (
        grid_lines_unbound_to_books,
        grid_row_for_model,
        ingest_discount_grid,
    )

    set_platform_super_admin_context(connection)
    set_tenant_context(connection, tenant_id)
    project = connection.execute(text(
        "SELECT p.oem_id, o.oem_code FROM auditcore.projects p JOIN auditcore.oems o ON o.oem_id = p.oem_id "
        "WHERE p.tenant_id = :t"), {"t": tenant_id}).mappings().one()
    actor = f"worker:{tag}"[:160]
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, expected: Any, actual: Any) -> None:
        checks.append({"check": name, "ok": bool(ok), "expected": expected, "actual": actual})

    starts = sorted(on for _, on in GRID_PLAN)
    planned: list[tuple[Path, date, date]] = []
    for relative, on in GRID_PLAN:
        until = next((d for d in starts if d > on), None)
        for when in [on, *_shadow_dates(connection, tenant_id, "DISCOUNT_GRID", on, until)]:
            planned.append((DATA_DIR / relative, when, on))
    uploads: list[dict[str, Any]] = []
    versions: list[tuple[date, Any]] = []
    for path, on, printed_from in planned:
        content = path.read_bytes()
        parsed = parse_master("DISCOUNT_GRID", content, filename=path.name)
        if on == printed_from:
            check(f"{path.name}: the date the document prints", parsed.effective_from_hint == on, str(on),
                  str(parsed.effective_from_hint))
        upload_id = connection.execute(text(
            """
            INSERT INTO auditcore.oem_master_uploads (
                tenant_id, oem_code, master_kind, source_filename, source_sha256, effective_from, status,
                row_counts, preview, uploaded_by_actor_id
            ) VALUES (:t, :oem, 'DISCOUNT_GRID', :name, :sha, :eff, 'STAGED', CAST(:rows AS jsonb),
                      CAST(:preview AS jsonb), :actor) RETURNING upload_id
            """
        ), {"t": tenant_id, "oem": project["oem_code"], "name": path.name, "sha": hashlib.sha256(content).hexdigest(),
            "eff": on, "rows": json.dumps({"gridRows": len(parsed.grid_rows)}),
            "preview": json.dumps({"reloadTag": tag, "warnings": parsed.warnings[:50]}), "actor": actor}).scalar_one()
        summary = ingest_discount_grid(connection, tenant_id=tenant_id, oem_id=project["oem_id"],
                                       oem_code=project["oem_code"], effective_from=on, parsed=parsed,
                                       upload_id=upload_id, actor_id=actor)
        versions.append((on, summary["gridVersionId"]))
        stored = None
        if store:
            key = _master_object_key(tenant_id=tenant_id, oem_code=project["oem_code"], master_kind="DISCOUNT_GRID",
                                     effective_from=on, upload_id=upload_id, filename=path.name)
            try:
                from audit_core.uc03_p2_storage import get_p2_document_storage

                get_p2_document_storage().put_object(key, content, content_type=_master_content_type(path.name))
                stored = key
            except Exception as exc:  # noqa: BLE001 - the figures are published; the file is noted as not stored
                logger.warning("oem_master_reload_file_not_stored", tenant_id=tenant_id, file=path.name,
                               error=exc.__class__.__name__)
        connection.execute(text(
            "UPDATE auditcore.oem_master_uploads SET status = 'PUBLISHED', published_at_utc = now(), "
            "source_object_key = :key, discount_scheme_summary = CAST(:summary AS jsonb) "
            "WHERE tenant_id = :t AND upload_id = :u"
        ), {"key": stored, "summary": json.dumps(summary, default=str), "t": tenant_id, "u": upload_id})
        uploads.append({"file": path.name, "effectiveFrom": on, "uploadId": upload_id, "stored": stored is not None,
                        "published": summary.get("published"), "resolved": summary.get("resolved"),
                        "unresolved": summary.get("unresolved")})
        check(f"{path.name} @{on}: every line names a model", not summary.get("unresolved"), [],
              summary.get("unresolved"))

    for on, grid_version_id in versions:
        gaps = grid_lines_unbound_to_books(connection, tenant_id=tenant_id, oem_id=project["oem_id"],
                                           oem_code=project["oem_code"], grid_version_id=grid_version_id)
        check(f"discount grid of {on}: every line bound to a model of the books it is used with", not gaps, [], gaps)
        bound = connection.execute(text(
            "SELECT r.model_alias, pm.model_name FROM auditcore.dealer_discount_grid_rows r "
            "JOIN auditcore.product_models pm ON pm.model_id = r.model_id "
            "WHERE r.tenant_id = :t AND r.grid_version_id = :v"), {"t": tenant_id, "v": grid_version_id}).all()
        # The September lines for the two Scorpio N are the two models the September book sells:
        # "SCORPIO N" (the series the October list no longer prints) and "NEW SCORPIO N".
        for alias, model in (("SCORPIO N Old", "SCORPIO N"), ("SCORPIO N New", "NEW SCORPIO N")):
            names = sorted({m for a, m in bound if a == alias})
            if on < date(2026, 10, 1):
                check(f"grid of {on}: '{alias}' is the September book's {model}", names == [model], [model], names)
        if on >= date(2026, 10, 1):
            names = sorted({m for a, m in bound if a == "SCORPIO-N"})
            check(f"grid of {on}: 'SCORPIO-N' is the new Scorpio N only", names == ["NEW SCORPIO N"],
                  ["NEW SCORPIO N"], names)

    by_month = {str(on): grid_by_model(connection, tenant_id, on) for on in GRID_CHECK_DATES}
    for on in GRID_CHECK_DATES:
        for row in by_month[str(on)]:
            logger.info("oem_grid_line_for_model", tenant_id=tenant_id, tag=tag, on=str(on),
                        **{k: str(v) for k, v in row.items()})
    for on, model, variant, alias, in_scope, amount, oot in GRID_SPOT_CHECKS:
        model_id = connection.execute(text(
            "SELECT model_id FROM auditcore.product_models WHERE oem_id = :o AND model_name = :m"),
            {"o": project["oem_id"], "m": model}).scalar_one_or_none()
        row = grid_row_for_model(connection, tenant_id=tenant_id, model_id=model_id, effective_on=on,
                                 variant_name=variant) if model_id else None
        raw = (row or {}).get("raw") or {}
        raw = raw if isinstance(raw, dict) else json.loads(raw)
        got_amount = raw.get("tiers") if isinstance(amount, dict) else (row or {}).get("agreed_buffer_amount")
        actual = ((row or {}).get("model_alias"), (row or {}).get("in_scope"), got_amount,
                  (row or {}).get("out_of_territory_amount"))
        check(f"{model} {variant or ''} on {on}: the grid line", actual == (alias, in_scope, amount, oot),
              str((alias, in_scope, amount, oot)), str(actual))
    for row in checks:
        logger.info("oem_master_reload_check", tenant_id=tenant_id, tag=tag, **{k: str(v) for k, v in row.items()})
    return {"checks": checks, "passed": all(c["ok"] for c in checks), "uploads": uploads, "gridByModel": by_month}


# ── October: the variants its list no longer prints (2026-11-01) ──────────────
# Product owner, 1 Nov: "the model which are not available in Oct, for them
# pls get the price of September". The October consolidated list is a complete
# book (2026-10-20 rule), so a variant it does not print had no price from
# 3 Oct and an October deal on one had no standard. The October book is
# published again on 3 Oct: every October row as it is, plus each SKU the
# September book in force on 2 Oct prices and October does not, at its
# September figures (every component), marked as carried. A variant October
# prints keeps October's price.
#
# Every SKU the September book in force on 2 Oct prices and October does not
# is carried (32 live: the 24 old-series Scorpio N under the September model
# "SCORPIO N", BE 6 One x2, BE 6 SPORTEQ THREE x2, four Veero) -- product
# owner, 1 Nov: "old scorpio to be priced at sep price". A carried row is
# priced, not on sale (``carriedReason``; a dealer sheet's version marks the
# rest of the book it carries with ``carriedForwardFrom`` alone, and those rows
# are on sale): October prints the NEW Scorpio
# N with the old series' names ("Z8 S D AT 2WD 7 STR BS6.2 - N" is Rs
# 19,17,500 old in September and Rs 19,98,995 new in October), so the SKU
# resolver and the book lookup read the words against the rows October prints
# first and reach a carried row only when they fit nothing October sells (an
# old-only variant: "Z8 L ... ADAS", "Z8 G AT"), and a book's "models on sale"
# -- which a scheme or grid wording names -- leave carried rows out. The dry
# run proves it on the live data: every October spelling and every document
# reading on file names the same SKU as before, or (words that named nothing)
# a carried one. An automatic pre-2026-10-20 pin on a carried variant still
# asks the PC to set the SKU (``sync_sku_in_price_master_task``): the two
# October bookings set to an old-series Scorpio N print the new car's October
# price (UTK-SA-261020-003: 22,35,147, the new Z8T D AT 2WD).
OCTOBER_FROM = date(2026, 10, 3)
OCTOBER_CHECK_DATE = date(2026, 10, 15)
OCTOBER_EXPECTED_CARRIED = 32
OCTOBER_SPOT_PRICES = (
    # October's own price stands for a variant it prints, under either spelling ...
    ("MAXX CITY", "MAXX CITY 1.5 LX BS6.2", Decimal("852000.62")),
    ("SCORPIO N", "Z8 S D AT 2WD 7 STR BS6.2 - N", Decimal("1998995.45")),
    ("SCORPIO-N", "Z8 S D AT 2WD 7 STR BS6.2 - N", Decimal("1998995.45")),
    # ... and September's for the ones it does not.
    ("SCORPIO N", "Z8 L D AT 2WD 7 STR BS6.2 - N - ADAS", Decimal("2276499.58")),
    ("SCORPIO N", "Z8 G AT 2WD 7 STR BS6.2 - N", Decimal("2026499.58")),
    ("VEERO", "1.5XXL CBC V2", Decimal("824500.12")),
    ("BE 6", "BE 6 One B59 R18 C11", Decimal("1965000.45")),
    ("BE6 SPORTEQ", "BE 6 SPORTEQ THREE B79 R19 C11", Decimal("2470000.00")),
)


def _readings_named(
    connection: Connection, *, tenant_id: str, old_version: UUID, new_version: UUID,
    printed: list[tuple[str, str]],
) -> dict[str, Any]:
    """What the SKU resolver names on the old and the new book: every
    spelling the October list prints (and "SCORPIO N" for its "SCORPIO-N"),
    and every booking-form / vehicle-invoice reading on file. Returns the
    readings whose answer changed: ``changed`` (an answer that was a SKU or a
    shortlist and is now something else -- must be none) and ``nowCarried``
    (words that named nothing on sale and now name a carried SKU)."""
    from audit_core.uc03_model_resolution import (
        _booking_readings,
        _identify,
        _journey_registration,
        _oem_code_for_tenant,
        _oem_model_aliases,
        _sku_rows_for_version,
        _vehicle_invoice_readings,
    )

    aliases = _oem_model_aliases(connection, oem_code=_oem_code_for_tenant(connection, tenant_id=tenant_id) or "")
    before = _sku_rows_for_version(connection, tenant_id=tenant_id, price_list_version_id=old_version)
    after = _sku_rows_for_version(connection, tenant_id=tenant_id, price_list_version_id=new_version)
    readings: list[tuple[str, dict[str, Any], str | None]] = [
        (f"printed {model} | {variant}", {"model": model, "variant": variant}, None) for model, variant in printed]
    for (journey_id, reference) in connection.execute(text(
        "SELECT journey_id, journey_reference FROM auditcore.journeys WHERE tenant_id = :t ORDER BY 2"),
            {"t": tenant_id}).all():
        registration = _journey_registration(connection, tenant_id=tenant_id, journey_id=journey_id)["category"]
        for reading in [*_booking_readings(connection, tenant_id=tenant_id, journey_id=journey_id),
                        *_vehicle_invoice_readings(connection, tenant_id=tenant_id, journey_id=journey_id)]:
            readings.append((f"{reference} {reading.get('documentType') or reading.get('source')}", reading,
                             registration))

    def answer(rows: list[dict[str, Any]], reading: dict[str, Any], registration: str | None) -> tuple:
        result = _identify(rows, reading, aliases=aliases, registration=registration)
        return (result.status, str(result.row["sku_code"]) if result.row else None,
                tuple(sorted(str(c["sku_code"]) for c in result.candidates or [])))

    changed: list[dict[str, Any]] = []
    now_carried: list[dict[str, Any]] = []
    for label, reading, registration in readings:
        old, new = answer(before, reading, registration), answer(after, reading, registration)
        if old == new:
            continue
        entry = {"reading": label, "words": " ".join(str(v) for v in (reading.get("model"), reading.get("variant")) if v),
                 "before": f"{old[0]} {old[1] or ''}".strip(), "after": f"{new[0]} {new[1] or ''}".strip()}
        if old[0] in ("NO_MATCH", "NO_MODEL", "UNRECOGNISED_WORD") and new[0] == "IDENTIFIED":
            now_carried.append(entry)
        else:
            changed.append(entry)
    return {"readings": len(readings), "changed": changed, "nowCarried": now_carried}


def complete_october_tenant(connection: Connection, *, tenant_id: str, tag: str, store: bool) -> dict[str, Any]:
    """Re-publish the 3 Oct book with September's figures for the SKUs October
    does not print, and check it; on one open transaction (the caller commits
    or rolls back). Idempotent: nothing left to carry, nothing published."""
    del store  # no file: the rows come from the two published books
    from audit_core.oem_price_masters import _models_in_book, _standing_items
    from audit_core.price_lists import (
        create_price_list_version,
        publish_price_list_version,
    )
    from audit_core.uc03_sku_candidates import sweep_price_master_tasks

    set_platform_super_admin_context(connection)
    set_tenant_context(connection, tenant_id)
    actor = f"worker:{tag}"[:160]
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, expected: Any, actual: Any) -> None:
        checks.append({"check": name, "ok": bool(ok), "expected": expected, "actual": actual})

    price_list_id = connection.execute(text(
        "SELECT price_list_id FROM auditcore.price_lists WHERE tenant_id = :t AND price_list_code = :code"
    ), {"t": tenant_id, "code": OEM_NATIVE_PRICE_LIST_CODE}).scalar_one_or_none()
    if price_list_id is None:
        check("the tenant has the OEM's price list", False, OEM_NATIVE_PRICE_LIST_CODE, None)
        return {"checks": checks, "passed": False, "carried": []}
    october_version, october = _standing_items(connection, tenant_id=tenant_id, price_list_id=price_list_id,
                                               effective_from=OCTOBER_FROM)
    september_version, september = _standing_items(connection, tenant_id=tenant_id, price_list_id=price_list_id,
                                                   effective_from=OCTOBER_FROM - timedelta(days=1))
    october_on = connection.execute(text(
        "SELECT effective_from FROM auditcore.price_list_versions WHERE price_list_version_id = :v"
    ), {"v": october_version}).scalar_one_or_none() if october_version else None
    if october_on != OCTOBER_FROM or september_version is None:
        check("an October book from 3 Oct and a September book before it", False, str(OCTOBER_FROM), str(october_on))
        return {"checks": checks, "passed": False, "carried": []}

    names = {r[0]: (r[1], r[2], r[3]) for r in connection.execute(text(
        """
        SELECT s.product_sku_id, m.model_name, v.variant_name, s.model_id FROM auditcore.product_skus s
        JOIN auditcore.product_models m ON m.model_id = s.model_id
        JOIN auditcore.product_variants v ON v.variant_id = s.variant_id
        WHERE s.product_sku_id = ANY(:skus)
        """
    ), {"skus": list({sku for sku, _ in {**october, **september}})}).all()}
    october_skus = {sku for sku, _ in october}
    carry_skus = sorted({sku for sku, _ in september if sku not in october_skus}, key=lambda s: names[s][:2])
    carry = {key: row for key, row in september.items() if key[0] in set(carry_skus)}
    carried = [{"model": names[sku][0], "variant": names[sku][1],
                "septemberExShowroom": str(september[(sku, "EX_SHOWROOM")]["standard_amount"])
                if (sku, "EX_SHOWROOM") in september else None} for sku in carry_skus]
    for row in carried:
        logger.info("oem_october_carry_item", tenant_id=tenant_id, tag=tag, **row)
    if not carry:
        check("every September SKU is priced from 3 Oct", True, 0, 0)
        return {"checks": checks, "passed": True, "carried": []}
    printed = sorted({(str(m), str(v)) for m, v in connection.execute(text(
        "SELECT metadata -> 'printedAs' ->> 'model', metadata -> 'printedAs' ->> 'variant' "
        "FROM auditcore.price_list_items WHERE tenant_id = :t AND price_list_version_id = :v "
        "AND component_key = 'EX_SHOWROOM' AND metadata ? 'printedAs'"), {"t": tenant_id, "v": october_version}).all()})
    printed += [("SCORPIO N", v) for m, v in printed if m.upper() == "SCORPIO-N"]

    version_no = int(connection.execute(text(
        "SELECT COALESCE(MAX(version_no), 0) + 1 FROM auditcore.price_list_versions "
        "WHERE tenant_id = :t AND price_list_id = :p"), {"t": tenant_id, "p": price_list_id}).scalar_one())
    new_version = create_price_list_version(connection, tenant_id=tenant_id, price_list_id=price_list_id,
                                            version_no=version_no, effective_from=OCTOBER_FROM, actor_id=actor)
    reason = json.dumps({"carriedForwardFrom": str(september_version),
                         "carriedReason": "not in the October list: September's price (product owner, 1 Nov 2026)"})
    connection.execute(text(
        """
        INSERT INTO auditcore.price_list_items (
            tenant_id, price_list_version_id, product_sku_id, component_key, standard_amount, tax_inclusive,
            metadata, price_since)
        SELECT tenant_id, :new, product_sku_id, component_key, standard_amount, tax_inclusive, metadata, price_since
        FROM auditcore.price_list_items WHERE tenant_id = :t AND price_list_version_id = :oct
        UNION ALL
        SELECT tenant_id, :new, product_sku_id, component_key, standard_amount, tax_inclusive,
               metadata || CAST(:reason AS jsonb), price_since
        FROM auditcore.price_list_items WHERE tenant_id = :t AND price_list_version_id = :sep
          AND product_sku_id = ANY(:skus)
        """
    ), {"new": new_version, "t": tenant_id, "oct": october_version, "sep": september_version,
        "skus": carry_skus, "reason": reason})
    publish_price_list_version(connection, tenant_id=tenant_id, price_list_version_id=new_version, actor_id=actor)

    plan, items = _book_items(connection, tenant_id, OCTOBER_CHECK_DATE)
    check(f"the new book is the one in force on {OCTOBER_CHECK_DATE}",
          plan is not None and plan["price_list_version_id"] == new_version, str(new_version),
          str(plan["price_list_version_id"]) if plan else None)
    in_force = {(sku, component): amount for sku, component, amount in items}
    check("every October row unchanged", len(october) > 0 and all(
        in_force.get(key) == row["standard_amount"] for key, row in october.items()), len(october),
        sum(1 for key, row in october.items() if in_force.get(key) == row["standard_amount"]))
    check("every carried row at its September figure", all(
        in_force.get(key) == row["standard_amount"] for key, row in carry.items()), len(carry),
        sum(1 for key, row in carry.items() if in_force.get(key) == row["standard_amount"]))
    check("rows in the new book", len(in_force) == len(october) + len(carry), len(october) + len(carry), len(in_force))
    check("SKUs carried", len(carry_skus) == OCTOBER_EXPECTED_CARRIED, OCTOBER_EXPECTED_CARRIED, len(carry_skus))
    on_sale = _models_in_book(connection, tenant_id=tenant_id, effective_on=OCTOBER_CHECK_DATE) or set()
    october_models = {names[sku][2] for sku in october_skus}
    check("the models on sale (what a scheme or grid wording names) are October's", on_sale == october_models,
          len(october_models), len(on_sale))
    for model, variant, amount in OCTOBER_SPOT_PRICES:
        found = find_book_sku(connection, tenant_id=tenant_id, model_text=model, variant_text=variant,
                              effective_on=OCTOBER_CHECK_DATE)
        price = in_force.get((found["sku"]["product_sku_id"], "EX_SHOWROOM")) if found["sku"] else None
        check(f"{model} {variant} ex-showroom on {OCTOBER_CHECK_DATE}", price == amount, str(amount),
              str(price) if price is not None else found["reason"])
    named = _readings_named(connection, tenant_id=tenant_id, old_version=october_version, new_version=new_version,
                            printed=printed)
    check(f"the resolver names the same SKU as before for every reading ({named['readings']})",
          not named["changed"], [], named["changed"][:40])
    for row in named["nowCarried"]:
        logger.info("oem_october_reading_now_carried", tenant_id=tenant_id, tag=tag, **row)
    swept = sweep_price_master_tasks(connection, tenant_id=tenant_id)
    open_tasks = [dict(r) for r in connection.execute(text(
        """
        SELECT j.journey_reference, t.task_type, t.reference ->> 'skuCode' AS sku
        FROM auditcore.p2_tasks t JOIN auditcore.journeys j ON j.journey_id = t.journey_id
        WHERE t.tenant_id = :t AND t.task_type IN ('SKU_NOT_IN_PRICE_MASTER', 'PRICE_MASTER_NOT_IN_FORCE')
          AND t.task_status IN ('READY', 'IN_PROGRESS', 'RETURNED', 'ACTION_COMPLETED', 'VERIFYING')
        ORDER BY 1
        """
    ), {"t": tenant_id}).mappings().all()]
    for row in checks:
        logger.info("oem_master_reload_check", tenant_id=tenant_id, tag=tag, **{k: str(v) for k, v in row.items()})
    return {"checks": checks, "passed": all(c["ok"] for c in checks), "carried": carried,
            "newVersionId": str(new_version), "versionNo": version_no, "journeysRechecked": swept,
            "readingsChecked": named["readings"], "readingsNowCarried": named["nowCarried"],
            "priceMasterTasksOpen": open_tasks}


# ── a month's masters (2026-11-05) ────────────────────────────────────────────
# A tag containing "-month" loads ``MONTH_PLAN``: the month's consolidated
# price book and dealer discount grid, both effective ``MONTH_FROM``, through
# the same ingest the SuperAdmin upload uses, with the checks below; a dry run
# unless the tag ends with "-commit". Next month only the plan and its spot
# checks change.
#
# November 2026 (product owner, 5 Nov: "upload the new price masters effective
# from 04th Nov 2026"; consumer and corporate discounts stay October's). The
# book is the dealer's "PV & CV Price List Nov'26" and "EV Price List Nov'26"
# consolidated in the October book's layout and model spellings. What it does
# not print keeps the October book's figure, not on sale (standing rule, 2 Nov:
# the old-series Scorpio N, BE 6 One, BE 6 SPORTEQ THREE, four Veero); its one
# old-series Scorpio N row ("SCORPIO N D old") is loaded as printed under the
# old model's own SKU; "SCORPIO N" on a November document still names the new
# Scorpio N (the SKU resolver's successor-first rule). The grid ("Odisha PV & CV Discount Grid-4 Nov 2026 Updated") has
# the October figures under new spellings ("3XO", "Thar OG", "BE6 - New", ...)
# and CV OD caps of 75%; a model it does not cover (XUV400, the old Scorpio N)
# takes the line its last grid gave it.
MONTH_FROM = date(2026, 11, 4)
MONTH_PRICE_FILE = "2026-11/Mahindra_Consolidated_Price_List_04Nov2026.xlsx"
MONTH_GRID_FILE = "2026-11/Odisha PV & CV Discount Grid-4 Nov 2026 Updated.xlsx"
MONTH_CHECK_DATE = date(2026, 11, 10)
MONTH_PRINTED_SKUS = 328
MONTH_SPOT_PRICES: tuple[tuple[str, str, date, Decimal], ...] = (
    # November's own figures ...
    ("XUV 7XO", "AX DSL MT 7 STR", MONTH_CHECK_DATE, Decimal("1536498.97")),
    ("SCORPIO-N", "Z8 S D AT 2WD 7 STR BS6.2 - Refresh", MONTH_CHECK_DATE, Decimal("1998996.00")),
    # ... under October's spelling and the booking form's "SCORPIO N": the new car
    ("SCORPIO N", "Z8 S D AT 2WD 7 STR BS6.2 - N", MONTH_CHECK_DATE, Decimal("1998996.00")),
    ("SCORPION", "Z8 S D AT 2WD 7 STR BS6.2 - N", MONTH_CHECK_DATE, Decimal("1998996.00")),
    # the old-series row November prints, at November's figure, under its own SKU
    ("SCORPIO N", "Z8 L D AT 2WD 7 STR BS6.2 - N - ADAS", MONTH_CHECK_DATE, Decimal("2276500.23")),
    # what November does not print: October's figure
    ("SCORPIO N", "Z8 G AT 2WD 7 STR BS6.2 - N", MONTH_CHECK_DATE, Decimal("2026499.58")),
    ("BE 6", "BE 6 One B59 R18 C11", MONTH_CHECK_DATE, Decimal("1965000.45")),
    ("VEERO", "1.5XXL CBC V2", MONTH_CHECK_DATE, Decimal("824500.12")),
    # the day before: still the October book
    ("MAXX CITY", "MAXX CITY 1.5 LX BS6.2", date(2026, 11, 3), Decimal("852000.62")),
)
_TIERS_0_0_5K = {"BASE": "0.00", "WITH_INSURANCE": "0.00", "WITH_EW_INSURANCE": "5000.00"}
MONTH_GRID_SPOT_CHECKS: tuple[tuple[str, str | None, str, bool, Any, bool], ...] = (
    # (model, variant, line, in scope, tiers, from an earlier grid)
    ("XUV3XO", "AX5 PM MT", "3XO", True, {"BASE": "5000.00", "WITH_INSURANCE": "7000.00", "WITH_EW_INSURANCE": "10000.00"},
     False),
    ("NEW THAR 2WD & 4WD", None, "Thar OG", True, {"BASE": "0.00", "WITH_INSURANCE": "5000.00",
                                                   "WITH_EW_INSURANCE": "5000.00"}, False),
    ("NEW SCORPIO N", None, "SCORPIO N New", True, _TIERS_0_0_5K, False),
    ("BE 6", None, "BE6 - New", True, _TIERS_0_0_5K, False),
    ("BE6 SPORTEQ", None, "BE6 - New", True, _TIERS_0_0_5K, False),
    ("BOLERO NEO PLUS", "P10 BS6.2", "BOLERO NEO", True, {"BASE": "5000.00", "WITH_INSURANCE": "5000.00",
                                                          "WITH_EW_INSURANCE": "7000.00"}, False),
    ("MAXX CITY", None, "MAXX", True, {"BASE": "5000.00", "WITH_INSURANCE": "7000.00", "WITH_EW_INSURANCE": "7000.00"},
     False),
    ("MAXX HD", "MAXX HD 2.0L SXi AC - BS6.2", "MAXX HD 2.0", True,
     {"BASE": "0.00", "WITH_INSURANCE": "0.00", "WITH_EW_INSURANCE": "0.00"}, False),
    ("PICK UP", "BOL CAMPER 2WD BS6.2 - Refresh", "Camper", True,
     {"BASE": "0.00", "WITH_INSURANCE": "0.00", "WITH_EW_INSURANCE": "0.00"}, False),
    # not in the November grid: the line the last grid gave
    ("XUV400", None, "XUV400 EV", True, None, True),
    ("SCORPIO N", None, "SCORPIO N Old", False, None, True),
)


def _store_master_file(*, tenant_id: str, oem_code: str, kind: str, on: date, upload_id: UUID, path: Path,
                       content: bytes) -> str | None:
    key = _master_object_key(tenant_id=tenant_id, oem_code=oem_code, master_kind=kind, effective_from=on,
                             upload_id=upload_id, filename=path.name)
    try:
        from audit_core.uc03_p2_storage import get_p2_document_storage

        get_p2_document_storage().put_object(key, content, content_type=_master_content_type(path.name))
        return key
    except Exception as exc:  # noqa: BLE001 - the figures are published; the file is noted as not stored
        logger.warning("oem_master_reload_file_not_stored", tenant_id=tenant_id, file=path.name,
                       error=exc.__class__.__name__)
        return None


def load_month_tenant(connection: Connection, *, tenant_id: str, tag: str, store: bool) -> dict[str, Any]:
    """The month's price book and grid, and every check, on one open
    transaction (the caller commits or rolls back)."""
    from audit_core.oem_master_parsers import parse_master
    from audit_core.oem_price_masters import (
        _models_in_book,
        grid_lines_unbound_to_books,
        grid_row_for_model,
        grid_version_for_date,
        ingest_discount_grid,
    )

    set_platform_super_admin_context(connection)
    set_tenant_context(connection, tenant_id)
    project = connection.execute(text(
        "SELECT p.oem_id, o.oem_code FROM auditcore.projects p JOIN auditcore.oems o ON o.oem_id = p.oem_id "
        "WHERE p.tenant_id = :t"), {"t": tenant_id}).mappings().one()
    actor = f"worker:{tag}"[:160]
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, expected: Any, actual: Any) -> None:
        checks.append({"check": name, "ok": bool(ok), "expected": expected, "actual": actual})

    def sku_count() -> int:
        return int(connection.execute(text(
            "SELECT count(*) FROM auditcore.product_skus s JOIN auditcore.product_models m ON m.model_id = s.model_id "
            "WHERE m.oem_id = :o"), {"o": project["oem_id"]}).scalar_one())

    eve = MONTH_FROM - timedelta(days=1)
    eve_before = _book_items(connection, tenant_id, eve)
    standing_plan, standing_items = _book_items(connection, tenant_id, MONTH_FROM)
    grid_eve_before = grid_version_for_date(connection, tenant_id=tenant_id, effective_on=eve)
    skus_before = sku_count()
    uploads: list[dict[str, Any]] = []

    # 1) the price book
    path = DATA_DIR / MONTH_PRICE_FILE
    content = path.read_bytes()
    parsed = parse_price_list(content, filename=path.name)
    check(f"{path.name}: the date the book prints", parsed.effective_from_hint == MONTH_FROM, str(MONTH_FROM),
          str(parsed.effective_from_hint))
    check(f"{path.name}: every row reconciles", not parsed.errors, [], parsed.errors[:20])
    check(f"{path.name}: rows", len(parsed.price_rows) == MONTH_PRINTED_SKUS, MONTH_PRINTED_SKUS, len(parsed.price_rows))
    stats: dict[str, Any] = {}
    upload_id = connection.execute(text(
        """
        INSERT INTO auditcore.oem_master_uploads (
            tenant_id, oem_code, master_kind, source_filename, source_sha256, effective_from, status,
            row_counts, preview, uploaded_by_actor_id
        ) VALUES (:t, :oem, 'PRICE_LIST', :name, :sha, :eff, 'STAGED', CAST(:rows AS jsonb),
                  CAST(:preview AS jsonb), :actor) RETURNING upload_id
        """
    ), {"t": tenant_id, "oem": project["oem_code"], "name": path.name, "sha": hashlib.sha256(content).hexdigest(),
        "eff": MONTH_FROM, "rows": json.dumps({"priceRows": len(parsed.price_rows), **parsed.meta}, default=str),
        "preview": json.dumps({"reloadTag": tag, "warnings": parsed.warnings}), "actor": actor}).scalar_one()
    version_id, sku_by_code = ingest_price_list(connection, tenant_id=tenant_id, oem_id=project["oem_id"],
                                                effective_from=MONTH_FROM, parsed=parsed, actor_id=actor, stats=stats)
    stored = _store_master_file(tenant_id=tenant_id, oem_code=project["oem_code"], kind="PRICE_LIST", on=MONTH_FROM,
                                upload_id=upload_id, path=path, content=content) if store else None
    connection.execute(text(
        """
        UPDATE auditcore.oem_master_uploads
        SET status = 'PUBLISHED', published_at_utc = now(), price_list_version_id = :v, source_object_key = :key,
            row_counts = row_counts || CAST(:stats AS jsonb)
        WHERE tenant_id = :t AND upload_id = :u
        """
    ), {"v": version_id, "key": stored, "stats": json.dumps(stats, default=str), "t": tenant_id, "u": upload_id})
    uploads.append({"file": path.name, "effectiveFrom": MONTH_FROM, "uploadId": upload_id, "stored": stored is not None,
                    **{k: stats.get(k) for k in ("uploaded", "changed", "unchanged", "carriedForward",
                                                 "carriedNotOnSale", "oldSeriesNotOnSale", "journeysRechecked")}})

    plan, items = _book_items(connection, tenant_id, MONTH_CHECK_DATE)
    check(f"the new book is the one in force on {MONTH_FROM} and {MONTH_CHECK_DATE}",
          plan is not None and plan["price_list_version_id"] == version_id
          and (_book_items(connection, tenant_id, MONTH_FROM)[0] or {}).get("price_list_version_id") == version_id,
          str(version_id), str(plan["price_list_version_id"]) if plan else None)
    eve_after = _book_items(connection, tenant_id, eve)
    check(f"the book in force on {eve} unchanged", eve_after[1] == eve_before[1] and (
        (eve_after[0] or {}).get("price_list_version_id") == (eve_before[0] or {}).get("price_list_version_id")),
        len(eve_before[1]), len(eve_after[1]))
    printed = set(sku_by_code.values())
    new_skus = {sku for sku, _, _ in items}
    standing_skus = {sku for sku, _, _ in standing_items}
    check("the new book prices every SKU the October book did, plus what November prints",
          new_skus == printed | standing_skus, len(printed | standing_skus), len(new_skus))
    in_force = {(sku, component): amount for sku, component, amount in items}
    kept = {(sku, component): amount for sku, component, amount in standing_items if sku not in printed}
    check("every SKU November does not print at its October figure",
          all(in_force.get(key) == amount for key, amount in kept.items()), len(kept),
          sum(1 for key, amount in kept.items() if in_force.get(key) == amount))
    check("SKUs minted (every November row is a vehicle already known)", sku_count() == skus_before, 0,
          sku_count() - skus_before)
    check("model identity conflicts", not stats.get("modelIdentityConflicts"), 0,
          stats.get("modelIdentityConflicts") or 0)
    names = {row[0]: row[1] for row in connection.execute(text(
        "SELECT pm.model_id, pm.model_name FROM auditcore.product_models pm WHERE pm.oem_id = :o"),
        {"o": project["oem_id"]}).all()}
    on_sale = {names.get(m) for m in (_models_in_book(connection, tenant_id=tenant_id, effective_on=MONTH_CHECK_DATE)
                                      or set())}
    old_row = connection.execute(text(
        "SELECT pm.model_name, i.metadata ? 'carriedReason' FROM auditcore.price_list_items i "
        "JOIN auditcore.product_skus s ON s.product_sku_id = i.product_sku_id "
        "JOIN auditcore.product_models pm ON pm.model_id = s.model_id "
        "WHERE i.tenant_id = :t AND i.price_list_version_id = :v AND i.component_key = 'EX_SHOWROOM' "
        "AND i.metadata -> 'printedAs' ->> 'model' = 'SCORPIO N' AND NOT (i.metadata ? 'carriedForwardFrom')"),
        {"t": tenant_id, "v": version_id}).all()
    check("the old-series Scorpio N row is loaded as printed, under the old model's own SKU",
          [tuple(r) for r in old_row] == [("SCORPIO N", False)], [("SCORPIO N", False)], [tuple(r) for r in old_row])
    for model, variant, on, amount in MONTH_SPOT_PRICES:
        found = find_book_sku(connection, tenant_id=tenant_id, model_text=model, variant_text=variant, effective_on=on)
        actual = Decimal(str(found["sku"]["ex_showroom"])) if found["sku"] else found["reason"]
        check(f"{model} {variant} ex-showroom on {on}", actual == amount, str(amount), str(actual))
    if standing_plan is not None:
        october_printed = sorted({(str(m), str(v)) for m, v in connection.execute(text(
            "SELECT metadata -> 'printedAs' ->> 'model', metadata -> 'printedAs' ->> 'variant' "
            "FROM auditcore.price_list_items WHERE tenant_id = :t AND price_list_version_id = :v "
            "AND component_key = 'EX_SHOWROOM' AND metadata ? 'printedAs' AND NOT (metadata ? 'carriedReason')"),
            {"t": tenant_id, "v": standing_plan["price_list_version_id"]}).all()})
        october_printed += [("SCORPIO N", v) for m, v in october_printed if m.upper() == "SCORPIO-N"]
        named = _readings_named(connection, tenant_id=tenant_id, old_version=standing_plan["price_list_version_id"],
                                new_version=version_id, printed=october_printed)
        check(f"the SKU resolver names the same SKU on both books for every reading ({named['readings']})",
              not named["changed"], [], named["changed"][:40])
        for row in named["nowCarried"]:
            logger.info("oem_month_reading_now_named", tenant_id=tenant_id, tag=tag, **row)

    # 2) the dealer discount grid
    path = DATA_DIR / MONTH_GRID_FILE
    content = path.read_bytes()
    grid = parse_master("DISCOUNT_GRID", content, filename=path.name)
    check(f"{path.name}: the date the grid prints", grid.effective_from_hint == MONTH_FROM, str(MONTH_FROM),
          str(grid.effective_from_hint))
    check(f"{path.name}: read without errors", not grid.errors, [], grid.errors[:20])
    upload_id = connection.execute(text(
        """
        INSERT INTO auditcore.oem_master_uploads (
            tenant_id, oem_code, master_kind, source_filename, source_sha256, effective_from, status,
            row_counts, preview, uploaded_by_actor_id
        ) VALUES (:t, :oem, 'DISCOUNT_GRID', :name, :sha, :eff, 'STAGED', CAST(:rows AS jsonb),
                  CAST(:preview AS jsonb), :actor) RETURNING upload_id
        """
    ), {"t": tenant_id, "oem": project["oem_code"], "name": path.name, "sha": hashlib.sha256(content).hexdigest(),
        "eff": MONTH_FROM, "rows": json.dumps({"gridRows": len(grid.grid_rows)}),
        "preview": json.dumps({"reloadTag": tag, "warnings": grid.warnings[:50]}), "actor": actor}).scalar_one()
    summary = ingest_discount_grid(connection, tenant_id=tenant_id, oem_id=project["oem_id"],
                                   oem_code=project["oem_code"], effective_from=MONTH_FROM, parsed=grid,
                                   upload_id=upload_id, actor_id=actor)
    stored = _store_master_file(tenant_id=tenant_id, oem_code=project["oem_code"], kind="DISCOUNT_GRID",
                                on=MONTH_FROM, upload_id=upload_id, path=path, content=content) if store else None
    connection.execute(text(
        "UPDATE auditcore.oem_master_uploads SET status = 'PUBLISHED', published_at_utc = now(), "
        "source_object_key = :key, discount_scheme_summary = CAST(:summary AS jsonb) "
        "WHERE tenant_id = :t AND upload_id = :u"
    ), {"key": stored, "summary": json.dumps(summary, default=str), "t": tenant_id, "u": upload_id})
    uploads.append({"file": path.name, "effectiveFrom": MONTH_FROM, "uploadId": upload_id, "stored": stored is not None,
                    "published": summary.get("published"), "resolved": summary.get("resolved"),
                    "unresolved": summary.get("unresolved")})
    check(f"{path.name}: every line names a model", not summary.get("unresolved"), [], summary.get("unresolved"))
    gaps = grid_lines_unbound_to_books(connection, tenant_id=tenant_id, oem_id=project["oem_id"],
                                       oem_code=project["oem_code"], grid_version_id=summary["gridVersionId"])
    check("every grid line bound to a model of the book it is used with", not gaps, [], gaps)
    in_force_grid = grid_version_for_date(connection, tenant_id=tenant_id, effective_on=MONTH_CHECK_DATE)
    check(f"the new grid is the one in force on {MONTH_CHECK_DATE}",
          in_force_grid is not None and str(in_force_grid["grid_version_id"]) == str(summary["gridVersionId"]),
          summary["gridVersionId"], str(in_force_grid["grid_version_id"]) if in_force_grid else None)
    grid_eve_after = grid_version_for_date(connection, tenant_id=tenant_id, effective_on=eve)
    check(f"the grid in force on {eve} unchanged",
          (grid_eve_after or {}).get("grid_version_id") == (grid_eve_before or {}).get("grid_version_id"),
          str((grid_eve_before or {}).get("grid_version_id")), str((grid_eve_after or {}).get("grid_version_id")))
    for model, variant, alias, in_scope, tiers, earlier in MONTH_GRID_SPOT_CHECKS:
        model_id = connection.execute(text(
            "SELECT model_id FROM auditcore.product_models WHERE oem_id = :o AND model_name = :m"),
            {"o": project["oem_id"], "m": model}).scalar_one_or_none()
        row = grid_row_for_model(connection, tenant_id=tenant_id, model_id=model_id, effective_on=MONTH_CHECK_DATE,
                                 variant_name=variant) if model_id else None
        raw = (row or {}).get("raw") or {}
        raw = raw if isinstance(raw, dict) else json.loads(raw)
        actual = ((row or {}).get("model_alias"), (row or {}).get("in_scope"),
                  raw.get("tiers") if tiers is not None else None, bool((row or {}).get("carriedFromPreviousGrid")))
        check(f"{model} {variant or ''} on {MONTH_CHECK_DATE}: the grid line", actual == (alias, in_scope, tiers, earlier),
              str((alias, in_scope, tiers, earlier)), str(actual))
    by_model = grid_by_model(connection, tenant_id, MONTH_CHECK_DATE)
    for row in by_model:
        logger.info("oem_grid_line_for_model", tenant_id=tenant_id, tag=tag, on=str(MONTH_CHECK_DATE),
                    **{k: str(v) for k, v in row.items()})
    # A model whose lines are per variant group (PICK UP: Pick-Up and Camper)
    # has no model-wide line: each of its variants on sale must get one.
    without_line: list[str] = []
    for r in by_model:
        if r["model"] not in on_sale or r["line"]:
            continue
        variants = connection.execute(text(
            """
            SELECT DISTINCT s.model_id, v.variant_name FROM auditcore.price_list_items i
            JOIN auditcore.product_skus s ON s.product_sku_id = i.product_sku_id
            JOIN auditcore.product_models pm ON pm.model_id = s.model_id
            JOIN auditcore.product_variants v ON v.variant_id = s.variant_id
            WHERE i.tenant_id = :t AND i.price_list_version_id = :v AND pm.model_name = :m
              AND NOT (i.metadata ? 'carriedReason')
            """
        ), {"t": tenant_id, "v": version_id, "m": r["model"]}).all()
        without_line += [f"{r['model']} / {name}" for model_id, name in variants
                         if grid_row_for_model(connection, tenant_id=tenant_id, model_id=model_id,
                                               effective_on=MONTH_CHECK_DATE, variant_name=name) is None]
    check(f"every vehicle on sale on {MONTH_CHECK_DATE} has a grid line", not without_line, [], without_line[:40])
    for row in checks:
        logger.info("oem_master_reload_check", tenant_id=tenant_id, tag=tag, **{k: str(v) for k, v in row.items()})
    return {"checks": checks, "passed": all(c["ok"] for c in checks), "uploads": uploads,
            "priceListVersionId": str(version_id), "gridVersionId": summary["gridVersionId"],
            "carriedNotOnSale": stats.get("carriedNotOnSale"), "gridByModel": by_model}


# ── the deals the reloaded masters price (2026-11-05) ─────────────────────────
# A deal's standards and entitlements are materialised when its facts move.
# ── November's consumer bulletin (2026-11-21) ──────────────────────────────────
# A tag containing "-novconsumer" loads the "Monthly Consumer Scheme Bulletin
# Nov'26_All Vin, Bhubaneswar RO, w.e.f. 4th Nov'26" through the same ingest
# the SuperAdmin upload uses, then re-prices every Journey priced from 4 Nov.
# The 5 Nov plan assumed October's consumer schemes stood for November; the
# product owner supplied November's bulletin on 21 Nov. A November scheme
# replaces October's of the same code from 4 Nov; an October scheme November
# no longer names is withdrawn from 4 Nov (_tombstone_absent_schemes). The
# exchange and corporate masters are not touched.
NOV_CONSUMER_FILE = "2026-11/Consumer Scheme Bhubaneswar RO_Nov'26.pdf"
NOV_CONSUMER_FROM = date(2026, 11, 4)
NOV_CONSUMER_TO = date(2026, 11, 30)
NOV_CONSUMER_ROWS = 51
NOV_CONSUMER_SPOT_CHECKS: tuple[tuple[str, str, date, str, Decimal], ...] = (
    # changed in November
    ("SCORPIO CLASSIC", "Classic S BS6.2 - E", date(2026, 11, 10), "ACCESSORIES_KIT", Decimal(65000)),
    ("NEW THAR 2WD & 4WD", "LXT D AT 4WD 4S HT BS6.2", date(2026, 11, 10), "CASH_DISCOUNT", Decimal(82002)),
    # new in November
    ("XUV 3XO", "REVX EDGE PM MT", date(2026, 11, 10), "CASH_DISCOUNT", Decimal(50000)),
    # "MAXX HD 1.7 LX & CBC" offers the plain LX too (split_variant_cell, 2026-11-21)
    ("MAXX HD", "MAXX HD 1.7 LX BS6.2", date(2026, 11, 10), "CASH_DISCOUNT", Decimal(22000)),
    # the day before stays October's
    ("SCORPIO CLASSIC", "Classic S BS6.2 - E", date(2026, 11, 3), "ACCESSORIES_KIT", Decimal(50000)),
)


def load_november_consumer_tenant(connection: Connection, *, tenant_id: str, tag: str, store: bool) -> dict[str, Any]:
    """November's consumer bulletin and every check, on one open transaction
    (the caller commits or rolls back)."""
    from audit_core.oem_master_parsers import parse_master
    from audit_core.oem_price_masters import ingest_discount_document
    from audit_core.uc03_deal_reconciliation import _applicable_benefits

    set_platform_super_admin_context(connection)
    set_tenant_context(connection, tenant_id)
    project = connection.execute(text(
        "SELECT p.oem_id, o.oem_code FROM auditcore.projects p JOIN auditcore.oems o ON o.oem_id = p.oem_id "
        "WHERE p.tenant_id = :t"), {"t": tenant_id}).mappings().one()
    actor = f"worker:{tag}"[:160]
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, expected: Any, actual: Any) -> None:
        checks.append({"check": name, "ok": bool(ok), "expected": expected, "actual": actual})

    def consumer_rows(on: date) -> set[tuple[str, str, str]]:
        return {(str(r["scheme_code"]), str(r["model_name"]), str(r["variant_id"]))
                for r in _standing_rows(connection, tenant_id, on) if str(r["scheme_code"]).startswith("MAH_CONSUMER")}

    eve = NOV_CONSUMER_FROM - timedelta(days=1)
    eve_before = consumer_rows(eve)
    path = DATA_DIR / NOV_CONSUMER_FILE
    content = path.read_bytes()
    parsed = parse_master("CONSUMER_SCHEME", content, filename=path.name)
    check(f"{path.name}: the dates the document prints",
          parsed.effective_from_hint == NOV_CONSUMER_FROM and parsed.effective_to_hint == NOV_CONSUMER_TO,
          f"{NOV_CONSUMER_FROM} to {NOV_CONSUMER_TO}", f"{parsed.effective_from_hint} to {parsed.effective_to_hint}")
    check(f"{path.name}: every row reconciles", not parsed.errors, [], parsed.errors[:20])
    check(f"{path.name}: rows", len(parsed.discount_rows) == NOV_CONSUMER_ROWS, NOV_CONSUMER_ROWS,
          len(parsed.discount_rows))

    uploads: list[dict[str, Any]] = []
    # Published on its own date and again on any later date in its validity a
    # consumer version was loaded on: the later upload on a date wins.
    for on in [NOV_CONSUMER_FROM, *_shadow_dates(connection, tenant_id, "CONSUMER_SCHEME", NOV_CONSUMER_FROM,
                                                 NOV_CONSUMER_TO)]:
        upload_id = connection.execute(text(
            """
            INSERT INTO auditcore.oem_master_uploads (
                tenant_id, oem_code, master_kind, source_filename, source_sha256, effective_from, status,
                row_counts, preview, uploaded_by_actor_id
            ) VALUES (:t, :oem, 'CONSUMER_SCHEME', :name, :sha, :eff, 'STAGED', CAST(:rows AS jsonb),
                      CAST(:preview AS jsonb), :actor)
            RETURNING upload_id
            """
        ), {"t": tenant_id, "oem": project["oem_code"], "name": path.name, "sha": hashlib.sha256(content).hexdigest(),
            "eff": on, "rows": json.dumps({"discountRows": len(parsed.discount_rows)}),
            "preview": json.dumps({"reloadTag": tag, "warnings": parsed.warnings[:50]}), "actor": actor}).scalar_one()
        summary = ingest_discount_document(
            connection, tenant_id=tenant_id, oem_id=project["oem_id"], oem_code=project["oem_code"],
            master_kind="CONSUMER_SCHEME", effective_from=on, effective_to=NOV_CONSUMER_TO, parsed=parsed,
            actor_id=actor)
        stored = _store_master_file(tenant_id=tenant_id, oem_code=project["oem_code"], kind="CONSUMER_SCHEME", on=on,
                                    upload_id=upload_id, path=path, content=content) if store else None
        connection.execute(text(
            "UPDATE auditcore.oem_master_uploads SET status = 'PUBLISHED', published_at_utc = now(), "
            "source_object_key = :key, discount_scheme_summary = CAST(:summary AS jsonb) "
            "WHERE tenant_id = :t AND upload_id = :u"
        ), {"key": stored, "summary": json.dumps(summary, default=str), "t": tenant_id, "u": upload_id})
        uploads.append({"file": path.name, "effectiveFrom": on, "effectiveTo": NOV_CONSUMER_TO, "uploadId": upload_id,
                        "stored": stored is not None, "published": summary.get("published"),
                        "tombstoned": summary.get("tombstoned"), "unresolved": summary.get("unresolved"),
                        "unresolvedVariants": (summary.get("unresolvedVariants") or [])[:80],
                        "warnings": (summary.get("warnings") or [])[:40]})

    check(f"the consumer schemes standing on {eve} unchanged", consumer_rows(eve) == eve_before, len(eve_before),
          len(consumer_rows(eve)))
    for model, variant, on, key, amount in NOV_CONSUMER_SPOT_CHECKS:
        found = find_book_sku(connection, tenant_id=tenant_id, model_text=model, variant_text=variant, effective_on=on)
        actual: Any = found["reason"]
        if found["sku"]:
            sku = connection.execute(text("SELECT model_id, variant_id FROM auditcore.product_skus "
                                          "WHERE product_sku_id = :s"), {"s": found["sku"]["product_sku_id"]}).one()
            benefits = _applicable_benefits(connection, tenant_id=tenant_id, model_id=sku[0], variant_id=sku[1],
                                            effective_on=on, basis="INDIVIDUAL", variant_name=variant)
            actual = next((Decimal(str(b["amount_value"])) for b in benefits if b["canonical_key"] == key), None)
        check(f"{model} {variant} {key} on {on}", actual == amount, str(amount), str(actual))
    per_model: dict[str, int] = {}
    for row in _standing_rows(connection, tenant_id, date(2026, 11, 10)):
        if str(row["scheme_code"]).startswith("MAH_CONSUMER") and (row["criteria"] or {}).get("scope") != "UNRESOLVED":
            per_model[row["model_name"]] = per_model.get(row["model_name"], 0) + 1
    for row in checks:
        logger.info("oem_master_reload_check", tenant_id=tenant_id, tag=tag, **{k: str(v) for k, v in row.items()})
    return {"checks": checks, "passed": all(c["ok"] for c in checks), "uploads": uploads,
            "consumerRowsPerModelOn2026-11-10": dict(sorted(per_model.items()))}


# 23 Nov 2026 (product owner: "fix what can be fixed" from the bulletins).
# September's and October's consumer bulletins were loaded before the reader
# split a cell like "MAXX HD 1.7 LX & CBC" into its two variants (21 Nov, with
# November's load): they stand for the CBC variant only, and the plain LX --
# which the bulletin names and the price list carries -- has no offer, so
# its discount reads "scheme to be mapped". The two files are read again with
# today's reader and published again on their dates: only what the bulletin
# prints and the price list carries is applied, nothing else changes.
# October stands until the day before November's bulletin (w.e.f. 4 Nov):
# a row October prints and November does not must not answer in November.
CONSUMER_REREAD_PLAN: tuple[tuple[str, date, date, date], ...] = (
    # file, in force from, the last day the document prints, in force to.
    # Product owner, 23 Nov 2026: a month's bulletin stands until the next
    # one starts ("yes" to September's standing for 1-2 October, as October's
    # already stood to 3 Nov). November's is read again too, so the wording
    # rules of the same day (``_named_by_product_owner_rule``) reach it.
    ("2026-09/Consumer Scheme Bhubaneswar RO_Sep'26.pdf", date(2026, 9, 3), date(2026, 9, 30), date(2026, 10, 2)),
    ("2026-10/Consumer Scheme Bhubaneswar RO_Oct'26.pdf", date(2026, 10, 3), date(2026, 10, 31),
     NOV_CONSUMER_FROM - timedelta(days=1)),
    (NOV_CONSUMER_FILE, NOV_CONSUMER_FROM, NOV_CONSUMER_TO, NOV_CONSUMER_TO),
)
# What a deal reads on these dates is compared before and after: a variant
# may gain an offer, none may lose one or change its figure.
CONSUMER_REREAD_DATES = (date(2026, 9, 15), date(2026, 10, 1), date(2026, 10, 15), date(2026, 11, 2),
                         date(2026, 11, 10))
# Each figure is the bulletin's own row for that variant; None: no offer.
CONSUMER_REREAD_SPOT_CHECKS: tuple[tuple[str, str, date, str, Decimal | None], ...] = (
    ("MAXX HD", "MAXX HD 1.7 LX BS6.2", date(2026, 9, 15), "CASH_DISCOUNT", Decimal(25000)),
    ("MAXX HD", "MAXX HD 1.7 LX BS6.2", date(2026, 10, 15), "CASH_DISCOUNT", Decimal(22000)),
    ("MAXX HD", "MAXX HD 1.7 LX BS6.2", date(2026, 10, 15), "ACCESSORIES_KIT", Decimal(5000)),
    ("MAXX HD", "MAXX HD 1.7 LX CBC BS6.2", date(2026, 10, 15), "CASH_DISCOUNT", Decimal(22000)),
    ("MAXX CITY", "MAXX CITY 1.3 LX BS6.2", date(2026, 9, 15), "CASH_DISCOUNT", Decimal(25000)),
    ("MAXX CITY", "MAXX CITY 1.3 LX BS6.2", date(2026, 10, 15), "CASH_DISCOUNT", Decimal(23000)),
    ("MAXX CITY", "MAXX CITY 1.5 LX BS6.2", date(2026, 10, 15), "CASH_DISCOUNT", Decimal(8000)),
    ("MAXX HD", "MAXX HD 1.7 LX BS6.2", date(2026, 11, 2), "CASH_DISCOUNT", Decimal(22000)),
    # September's stands for 1-2 October
    ("MAXX CITY", "MAXX CITY 1.3 LX BS6.2", date(2026, 10, 1), "CASH_DISCOUNT", Decimal(25000)),
    ("MAXX HD", "MAXX HD 1.7 LX BS6.2", date(2026, 10, 2), "CASH_DISCOUNT", Decimal(25000)),
    ("MAXX HD", "MAXX HD 1.7 LX BS6.2", date(2026, 10, 3), "CASH_DISCOUNT", Decimal(22000)),
    # "MAXX HD 2.0 SX & CBC": September only (October and November print no 2.0 row)
    ("MAXX HD", "MAXX HD 2.0L SXi AC - BS6.2", date(2026, 9, 15), "CASH_DISCOUNT", Decimal(3000)),
    ("MAXX HD", "MAXX HD 2.0L SXi CBC AC - BS6.2", date(2026, 9, 15), "ACCESSORIES_KIT", Decimal(5000)),
    ("MAXX HD", "MAXX HD 2.0L SXi AC - BS6.2", date(2026, 10, 15), "CASH_DISCOUNT", None),
    # Veero: "V2" / "V4/V6" every body, LNT or not; November prints "V4/V6 LNT"
    ("VEERO", "1.6XXL HD V2 - LNT", date(2026, 10, 15), "CASH_DISCOUNT", Decimal(45000)),
    ("VEERO", "1.6XXL SD V6 - LNT", date(2026, 10, 15), "CASH_DISCOUNT", Decimal(30000)),
    ("VEERO", "1.5XXL SD V2", date(2026, 10, 15), "ACCESSORIES_KIT", Decimal(5000)),
    ("VEERO", "1.6XXL SD V6 - LNT", date(2026, 11, 10), "CASH_DISCOUNT", Decimal(30000)),
    ("VEERO", "1.6XXL SD V6", date(2026, 11, 10), "CASH_DISCOUNT", None),
    ("VEERO", "1.6XXL SD V2 - LNT", date(2026, 11, 10), "CASH_DISCOUNT", Decimal(45000)),
    # unchanged rows still answer
    ("XUV 3XO", "AX5 PM MT", date(2026, 9, 15), "CASH_DISCOUNT", Decimal(30000)),
    ("MAXX HD", "MAXX HD 1.7 LX BS6.2", date(2026, 11, 10), "CASH_DISCOUNT", Decimal(22000)),
)


def _consumer_offers(connection: Connection, tenant_id: str, on: date) -> dict[tuple[str, str], dict[str, str]]:
    """What each variant is offered by the consumer schemes standing on the
    date: (model, variant) -> benefit -> amount. Rows of variants the price
    list does not carry are left out (they apply to nothing)."""
    rows = connection.execute(text(
        """
        WITH started AS (
            SELECT DISTINCT ON (v.discount_scheme_id) v.discount_scheme_id, v.discount_scheme_version_id, v.effective_to
            FROM auditcore.discount_scheme_versions v
            JOIN auditcore.discount_schemes ds
              ON ds.tenant_id = v.tenant_id AND ds.discount_scheme_id = v.discount_scheme_id
            WHERE v.tenant_id = :t AND v.lifecycle_status = 'PUBLISHED' AND v.effective_from <= :on
              AND ds.scheme_category = 'CONSUMER'
            ORDER BY v.discount_scheme_id, v.effective_from DESC, v.created_at_utc DESC
        )
        SELECT pm.model_name, COALESCE(pv.variant_name, '(every variant)') AS variant_name, b.benefit_key, b.amount_value
        FROM started s
        JOIN auditcore.discount_scheme_eligibility e
          ON e.tenant_id = :t AND e.discount_scheme_version_id = s.discount_scheme_version_id
        JOIN auditcore.discount_scheme_benefits b
          ON b.tenant_id = :t AND b.discount_scheme_version_id = s.discount_scheme_version_id
        JOIN auditcore.product_models pm ON pm.model_id = e.model_id
        LEFT JOIN auditcore.product_variants pv ON pv.variant_id = e.variant_id
        WHERE (s.effective_to IS NULL OR s.effective_to >= :on)
          AND COALESCE(e.criteria->>'scope', '') <> 'UNRESOLVED'
        """
    ), {"t": tenant_id, "on": on}).mappings().all()
    offers: dict[tuple[str, str], dict[str, str]] = {}
    for row in rows:
        offers.setdefault((str(row["model_name"]), str(row["variant_name"])), {})[str(row["benefit_key"])] = str(
            Decimal(str(row["amount_value"])).quantize(Decimal(1)))
    return offers


def _offer_changes(before: dict[tuple[str, str], dict[str, str]],
                   after: dict[tuple[str, str], dict[str, str]]) -> dict[str, list[str]]:
    def line(key: tuple[str, str], offer: dict[str, str]) -> str:
        return f"{key[0]} / {key[1]}: " + ", ".join(f"{k} {v}" for k, v in sorted(offer.items()))

    return {
        "gained": sorted(line(k, after[k]) for k in after.keys() - before.keys()),
        "lost": sorted(line(k, before[k]) for k in before.keys() - after.keys()),
        "changed": sorted(f"{line(k, before[k])} -> {line(k, after[k])}"
                          for k in before.keys() & after.keys() if before[k] != after[k]),
    }


def reread_consumer_bulletins_tenant(connection: Connection, *, tenant_id: str, tag: str,
                                     store: bool) -> dict[str, Any]:
    """The three consumer bulletins read again, each in force until the next
    one starts, and every check, on one open transaction (the caller commits
    or rolls back).

    The result lists, for a date in each bulletin's month, every variant
    that gains an offer, loses one or changes: a dry run is read against the
    bulletins before the commit. A variant losing its offer, or one whose
    figure changes, fails the run: the first load is not known to have
    applied anything the bulletin does not print."""
    from audit_core.oem_master_parsers import parse_master
    from audit_core.oem_price_masters import ingest_discount_document
    from audit_core.uc03_deal_reconciliation import _applicable_benefits

    set_platform_super_admin_context(connection)
    set_tenant_context(connection, tenant_id)
    project = connection.execute(text(
        "SELECT p.oem_id, o.oem_code FROM auditcore.projects p JOIN auditcore.oems o ON o.oem_id = p.oem_id "
        "WHERE p.tenant_id = :t"), {"t": tenant_id}).mappings().one()
    actor = f"worker:{tag}"[:160]
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, expected: Any, actual: Any) -> None:
        checks.append({"check": name, "ok": bool(ok), "expected": expected, "actual": actual})

    before = {on: _consumer_offers(connection, tenant_id, on) for on in CONSUMER_REREAD_DATES}
    uploads: list[dict[str, Any]] = []
    for relative, start, printed_to, until in CONSUMER_REREAD_PLAN:
        path = DATA_DIR / relative
        content = path.read_bytes()
        parsed = parse_master("CONSUMER_SCHEME", content, filename=path.name)
        check(f"{path.name}: the dates the document prints",
              parsed.effective_from_hint == start and parsed.effective_to_hint == printed_to,
              f"{start} to {printed_to}", f"{parsed.effective_from_hint} to {parsed.effective_to_hint}")
        check(f"{path.name}: every row reconciles", not parsed.errors, [], parsed.errors[:20])
        # On its own date and again on any later date in its validity a
        # consumer version was loaded on: the later upload on a date wins.
        for on in [start, *_shadow_dates(connection, tenant_id, "CONSUMER_SCHEME", start, until)]:
            upload_id = connection.execute(text(
                """
                INSERT INTO auditcore.oem_master_uploads (
                    tenant_id, oem_code, master_kind, source_filename, source_sha256, effective_from, status,
                    row_counts, preview, uploaded_by_actor_id
                ) VALUES (:t, :oem, 'CONSUMER_SCHEME', :name, :sha, :eff, 'STAGED', CAST(:rows AS jsonb),
                          CAST(:preview AS jsonb), :actor)
                RETURNING upload_id
                """
            ), {"t": tenant_id, "oem": project["oem_code"], "name": path.name,
                "sha": hashlib.sha256(content).hexdigest(), "eff": on,
                "rows": json.dumps({"discountRows": len(parsed.discount_rows)}),
                "preview": json.dumps({"reloadTag": tag, "warnings": parsed.warnings[:50]}),
                "actor": actor}).scalar_one()
            summary = ingest_discount_document(
                connection, tenant_id=tenant_id, oem_id=project["oem_id"], oem_code=project["oem_code"],
                master_kind="CONSUMER_SCHEME", effective_from=on, effective_to=until, parsed=parsed, actor_id=actor)
            stored = _store_master_file(tenant_id=tenant_id, oem_code=project["oem_code"], kind="CONSUMER_SCHEME",
                                        on=on, upload_id=upload_id, path=path, content=content) if store else None
            connection.execute(text(
                "UPDATE auditcore.oem_master_uploads SET status = 'PUBLISHED', published_at_utc = now(), "
                "source_object_key = :key, discount_scheme_summary = CAST(:summary AS jsonb) "
                "WHERE tenant_id = :t AND upload_id = :u"
            ), {"key": stored, "summary": json.dumps(summary, default=str), "t": tenant_id, "u": upload_id})
            uploads.append({"file": path.name, "effectiveFrom": on, "effectiveTo": until, "uploadId": upload_id,
                            "stored": stored is not None, "published": summary.get("published"),
                            "tombstoned": summary.get("tombstoned"),
                            "unresolvedVariants": (summary.get("unresolvedVariants") or [])[:80]})

    changes: dict[str, dict[str, list[str]]] = {}
    for on in CONSUMER_REREAD_DATES:
        changes[str(on)] = _offer_changes(before[on], _consumer_offers(connection, tenant_id, on))
        check(f"no variant loses its consumer offer on {on}", not changes[str(on)]["lost"], [],
              changes[str(on)]["lost"][:40])
        check(f"no consumer offer changes its figure on {on}", not changes[str(on)]["changed"], [],
              changes[str(on)]["changed"][:40])
    for model, variant, on, key, amount in CONSUMER_REREAD_SPOT_CHECKS:
        found = find_book_sku(connection, tenant_id=tenant_id, model_text=model, variant_text=variant, effective_on=on)
        actual: Any = found["reason"]
        if found["sku"]:
            sku = connection.execute(text("SELECT model_id, variant_id FROM auditcore.product_skus "
                                          "WHERE product_sku_id = :s"), {"s": found["sku"]["product_sku_id"]}).one()
            benefits = _applicable_benefits(connection, tenant_id=tenant_id, model_id=sku[0], variant_id=sku[1],
                                            effective_on=on, basis="INDIVIDUAL", variant_name=variant)
            actual = next((Decimal(str(b["amount_value"])) for b in benefits if b["canonical_key"] == key), None)
        check(f"{model} {variant} {key} on {on}", actual == amount, str(amount), str(actual))
    for row in checks:
        logger.info("oem_master_reload_check", tenant_id=tenant_id, tag=tag, **{k: str(v) for k, v in row.items()})
    return {"checks": checks, "passed": all(c["ok"] for c in checks), "uploads": uploads, "offerChanges": changes}


# ── December 2026: the grid and the consumer bulletin (2026-12-01) ─────────────
# A tag containing "-december" loads what the product owner supplied on 1 Dec
# 2026: "This is consumer and dealer grid for Dec..pls update the price
# masters with above.. whatever not provided will continue from previous.. but
# Dealer discount grid and consumer will be valid only as per above".
#
# - Dealer discount grid "Odisha PV & CV Discount Grid-1st Dec26" from 1 Dec,
#   standing on its own lines (carries_previous_lines false): a model it does
#   not cover (XUV400, the old Scorpio N) has no grid line in December, where
#   November gave them the line of an earlier grid (standing rule of 2 Nov).
# - Consumer bulletin "Monthly Consumer Scheme Bulletin Dec'26_All Vin,
#   Bhubaneswar RO, w.e.f. 1st Dec'26", 1-31 Dec; a November scheme December
#   does not name is withdrawn from 1 Dec.
# - Price book "Price List PV & CV Dec'26" + "Price List XUV3XO EV Dec'26" (supplied
#   later the same day) from 1 Dec; what it does not print keeps November's figure,
#   not on sale (standing rule, 2 Nov).
# - Not provided, so continued: the exchange / scrappage / welcome schemes and the corporate
#   privilege policy standing on 30 Nov (October's documents, valid to 30 Nov
#   by the rule of 5 Nov) continue from 1 to 31 Dec: each standing version is
#   published again on 1 Dec with the same rows (``_continue_standing_schemes``).
DEC_FROM = date(2026, 12, 1)
DEC_TO = date(2026, 12, 31)
DEC_CHECK_DATE = date(2026, 12, 10)
# The dealer's "Price List PV & CV Dec'26" and "Price List XUV3XO EV Dec'26", consolidated
# by tools/mahindra_consolidate_price_list.py in November's layout and spellings. Every
# vehicle both months print has the same figures; December adds four XUV 3XO CNG
# variants; it does not print BE 6, BE 6 SPORTEQ, XEV 9E, XEV 9S (the EV workbook holds
# only the XUV 3XO EV tabs) or the old-series Scorpio N row: November's figure, not on sale.
DEC_PRICE_FILE = "2026-12/Mahindra_Consolidated_Price_List_01Dec2026.xlsx"
DEC_PRINTED_SKUS = 259
DEC_NEW_SKUS = 4
DEC_SPOT_PRICES: tuple[tuple[str, str, date, Decimal], ...] = (
    # new in December
    ("XUV 3XO", "AX5 PM CNG MT", date(2026, 12, 10), Decimal("1119001.05")),
    # printed both months, same figure
    ("XUV 7XO", "AX DSL MT 7 STR", date(2026, 12, 10), Decimal("1536498.97")),
    ("MAXX CITY", "MAXX CITY 1.5 LX BS6.2", date(2026, 12, 10), Decimal("852000.62")),
    # not printed in December: November's figure
    ("BE 6", "BE 6 One B59 R18 C11", date(2026, 12, 10), Decimal("1965000.45")),
    ("SCORPIO N", "Z8 L D AT 2WD 7 STR BS6.2 - N - ADAS", date(2026, 12, 10), Decimal("2276500.23")),
)
DEC_GRID_FILE = "2026-12/Odisha PV & CV Discount Grid-1st Dec26.xlsx"
DEC_CONSUMER_FILE = "2026-12/Consumer Scheme Bhubaneswar RO_Dec'26.pdf"
DEC_CONSUMER_ROWS = 56
# Continued as they stand on 30 Nov, not read again: read again against the
# November book, the exchange bulletin's "Scorpio N" would name the old-series
# model November prints, where the standing scheme names the new car.
DEC_CONTINUED_CATEGORIES = ("EXCHANGE", "SCRAPPAGE", "WELCOME", "CORPORATE")
DEC_GRID_SPOT_CHECKS: tuple[tuple[str, str | None, str | None, Any], ...] = (
    # (model, variant, line, tiers); line None: no grid line in December
    ("SCORPIO CLASSIC", None, "SCORPIO Classic",
     {"BASE": "5000.00", "WITH_INSURANCE": "7000.00", "WITH_EW_INSURANCE": "10000.00"}),
    ("BOLERO", None, "BOLERO", {"BASE": "0.00", "WITH_INSURANCE": "3000.00", "WITH_EW_INSURANCE": "5000.00"}),
    ("BOLERO NEO PLUS", "P10 BS6.2", "BOLERO NEO",
     {"BASE": "0.00", "WITH_INSURANCE": "3000.00", "WITH_EW_INSURANCE": "5000.00"}),
    ("XUV3XO", "AX5 PM MT", "3XO", {"BASE": "5000.00", "WITH_INSURANCE": "7000.00", "WITH_EW_INSURANCE": "10000.00"}),
    ("NEW SCORPIO N", None, "SCORPIO N New", {"BASE": "0.00", "WITH_INSURANCE": "0.00", "WITH_EW_INSURANCE": "5000.00"}),
    ("PICK UP", "BOL CAMPER 2WD BS6.2 - Refresh", "Camper",
     {"BASE": "0.00", "WITH_INSURANCE": "0.00", "WITH_EW_INSURANCE": "0.00"}),
    # not in the December grid: no line (November carried an earlier grid's)
    ("XUV400", None, None, None),
    ("SCORPIO N", None, None, None),
)
# Each figure is the December bulletin's own row; None: no offer.
DEC_CONSUMER_SPOT_CHECKS: tuple[tuple[str, str, date, str, Decimal | None], ...] = (
    ("SCORPIO CLASSIC", "Classic S BS6.2 - E", DEC_CHECK_DATE, "ACCESSORIES_KIT", Decimal(90000)),
    ("NEW THAR 2WD & 4WD", "LXT D AT 4WD 4S HT BS6.2", DEC_CHECK_DATE, "CASH_DISCOUNT", Decimal(150000)),
    ("NEW THAR 2WD & 4WD", "LXT D AT 4WD 4S HT BS6.2", DEC_CHECK_DATE, "ACCESSORIES_KIT", None),
    ("XUV 3XO", "MX3 PM MT", DEC_CHECK_DATE, "CASH_DISCOUNT", Decimal(30000)),
    ("XUV 3XO", "MX3 PM MT", DEC_CHECK_DATE, "ACCESSORIES_KIT", Decimal(30000)),
    ("XUV 3XO", "AX5 PM MT", DEC_CHECK_DATE, "CASH_DISCOUNT", None),
    ("XUV 3XO", "AX5 PM MT", DEC_CHECK_DATE, "ACCESSORIES_KIT", Decimal(20000)),
    ("MAXX HD", "MAXX HD 1.7 LX BS6.2", DEC_CHECK_DATE, "CASH_DISCOUNT", Decimal(32000)),
    # December's wording: "N4/N8/N10/N11 Refresh", "1.5 & 1.6 V2 & LNT", "V4/V6 & LNT"
    ("VEERO", "1.6XXL SD V2 - LNT", DEC_CHECK_DATE, "CASH_DISCOUNT", Decimal(55000)),
    ("VEERO", "1.5XL CBC V2", DEC_CHECK_DATE, "CASH_DISCOUNT", Decimal(55000)),
    ("VEERO", "1.6XXL SD V4", DEC_CHECK_DATE, "CASH_DISCOUNT", Decimal(35000)),
    ("VEERO", "1.5XXL SD V6 - LNT", DEC_CHECK_DATE, "CASH_DISCOUNT", Decimal(35000)),
    # the eve stays November's
    ("SCORPIO CLASSIC", "Classic S BS6.2 - E", date(2026, 11, 30), "ACCESSORIES_KIT", Decimal(65000)),
    ("MAXX HD", "MAXX HD 1.7 LX BS6.2", date(2026, 11, 30), "CASH_DISCOUNT", Decimal(22000)),
)


# Offers read per price-list variant (both registrations of a Bolero Neo).
DEC_CONSUMER_VARIANT_OFFERS: tuple[tuple[str, str, dict[str, str] | None], ...] = (
    ("BOLERO NEO", "N4 BS6.2 - Refresh (Private)", {"ACCESSORIES_KIT": "10000"}),
    ("BOLERO NEO", "N11 BS6.2 - Refresh (Commercial)", {"ACCESSORIES_KIT": "10000"}),
    # "N10": both Refresh N10 trims (product owner, 2 Dec 2026)
    ("BOLERO NEO", "N10 BS6.2 - R - Refresh (Private)", {"ACCESSORIES_KIT": "10000"}),
    ("BOLERO NEO", "N10 OPT BS6.2 - Refresh (Commercial)", {"ACCESSORIES_KIT": "10000"}),
    ("BOLERO NEO PLUS", "P4 AMBULANCE BS6.2 (Private)", {"CASH_DISCOUNT": "20000"}),
)
# Every variant with a November consumer offer keeps one in December.
DEC_CONSUMER_LOST: tuple[str, ...] = ()


def _offers_of(connection: Connection, tenant_id: str, on: date, categories: tuple[str, ...]) -> dict[tuple, tuple]:
    """(scheme code, model, variant) -> every (benefit, amount, eligibility
    criteria) of the schemes of these categories standing on the date (rows
    the price list does not carry left out). A corporate scheme has a row per
    privilege category on the same variant: all are kept, in order."""
    rows = connection.execute(text(
        """
        WITH in_force AS (
            SELECT v.discount_scheme_id, v.discount_scheme_version_id, v.version_no, v.effective_from,
                   v.effective_to, v.created_at_utc, v.combinability_code, v.precedence_rank
            FROM auditcore.discount_scheme_versions v
            JOIN auditcore.discount_schemes ds
              ON ds.tenant_id = v.tenant_id AND ds.discount_scheme_id = v.discount_scheme_id
            WHERE v.tenant_id = :t AND v.lifecycle_status = 'PUBLISHED' AND v.effective_from <= :on
              AND ds.scheme_category = ANY(:cats)
        ), latest AS (
            SELECT discount_scheme_id, max(effective_from) AS effective_from FROM in_force GROUP BY 1
        ), batch AS (
            SELECT f.discount_scheme_id, max(f.created_at_utc) AS created_at_utc FROM in_force f
            JOIN latest l ON l.discount_scheme_id = f.discount_scheme_id AND l.effective_from = f.effective_from
            GROUP BY 1
        ), started AS (
            -- the deal check's own reading (uc03_deal_reconciliation._candidate_rows): the
            -- newest date's versions one upload created together all stand
            SELECT f.* FROM in_force f
            JOIN latest l ON l.discount_scheme_id = f.discount_scheme_id AND l.effective_from = f.effective_from
            JOIN batch b ON b.discount_scheme_id = f.discount_scheme_id AND b.created_at_utc = f.created_at_utc
        )
        SELECT ds.scheme_code, pm.model_name, COALESCE(pv.variant_name, '(every variant)') AS variant_name,
               b.benefit_key, b.amount_value, CAST(e.criteria AS text) AS criteria
        FROM started s
        JOIN auditcore.discount_schemes ds ON ds.tenant_id = :t AND ds.discount_scheme_id = s.discount_scheme_id
        JOIN auditcore.discount_scheme_eligibility e
          ON e.tenant_id = :t AND e.discount_scheme_version_id = s.discount_scheme_version_id
        JOIN auditcore.discount_scheme_benefits b
          ON b.tenant_id = :t AND b.discount_scheme_version_id = s.discount_scheme_version_id
        JOIN auditcore.product_models pm ON pm.model_id = e.model_id
        LEFT JOIN auditcore.product_variants pv ON pv.variant_id = e.variant_id
        WHERE (s.effective_to IS NULL OR s.effective_to >= :on)
          AND COALESCE(e.criteria->>'scope', '') <> 'UNRESOLVED'
        """
    ), {"t": tenant_id, "on": on, "cats": list(categories)}).mappings().all()
    collected: dict[tuple, list] = {}
    for row in rows:
        collected.setdefault((str(row["scheme_code"]), str(row["model_name"]), str(row["variant_name"])), []).append(
            (str(row["benefit_key"]), str(Decimal(str(row["amount_value"])).quantize(Decimal(1))),
             json.dumps(json.loads(row["criteria"] or "{}"), sort_keys=True)))
    return {key: tuple(sorted(values)) for key, values in collected.items()}


def _publish_scheme_file(connection: Connection, *, tenant_id: str, project: dict[str, Any], kind: str,
                         relative: str, start: date, until: date, tag: str, actor: str, store: bool,
                         check: Any) -> list[dict[str, Any]]:
    """One scheme document published from ``start`` to ``until`` through the
    SuperAdmin upload's ingest -- on its date and again on any later date in
    that window a version of its kind was loaded on (the later upload on a
    date wins)."""
    from audit_core.oem_master_parsers import parse_master
    from audit_core.oem_price_masters import (
        ingest_corporate_policy,
        ingest_discount_document,
    )

    path = DATA_DIR / relative
    content = path.read_bytes()
    parsed = parse_master(kind, content, filename=path.name)
    check(f"{path.name}: every row reconciles", not parsed.errors, [], parsed.errors[:20])
    uploads: list[dict[str, Any]] = []
    for on in [start, *_shadow_dates(connection, tenant_id, kind, start, until)]:
        upload_id = connection.execute(text(
            """
            INSERT INTO auditcore.oem_master_uploads (
                tenant_id, oem_code, master_kind, source_filename, source_sha256, effective_from, status,
                row_counts, preview, uploaded_by_actor_id
            ) VALUES (:t, :oem, :kind, :name, :sha, :eff, 'STAGED', CAST(:rows AS jsonb),
                      CAST(:preview AS jsonb), :actor)
            RETURNING upload_id
            """
        ), {"t": tenant_id, "oem": project["oem_code"], "kind": kind, "name": path.name,
            "sha": hashlib.sha256(content).hexdigest(), "eff": on,
            "rows": json.dumps({"discountRows": len(parsed.discount_rows),
                                "corporateRows": len(parsed.corporate_benefits)}),
            "preview": json.dumps({"reloadTag": tag, "warnings": parsed.warnings[:50]}), "actor": actor}).scalar_one()
        common = {"tenant_id": tenant_id, "oem_id": project["oem_id"], "oem_code": project["oem_code"],
                  "effective_from": on, "effective_to": until, "parsed": parsed, "actor_id": actor}
        if kind == "CORPORATE_POLICY":
            summary = ingest_corporate_policy(connection, upload_id=upload_id, **common)
        else:
            summary = ingest_discount_document(connection, master_kind=kind, **common)
        stored = _store_master_file(tenant_id=tenant_id, oem_code=project["oem_code"], kind=kind, on=on,
                                    upload_id=upload_id, path=path, content=content) if store else None
        connection.execute(text(
            "UPDATE auditcore.oem_master_uploads SET status = 'PUBLISHED', published_at_utc = now(), "
            "source_object_key = :key, discount_scheme_summary = CAST(:summary AS jsonb) "
            "WHERE tenant_id = :t AND upload_id = :u"
        ), {"key": stored, "summary": json.dumps(summary, default=str), "t": tenant_id, "u": upload_id})
        uploads.append({"file": path.name, "kind": kind, "effectiveFrom": on, "effectiveTo": until,
                        "uploadId": upload_id, "stored": stored is not None, "published": summary.get("published"),
                        "tombstoned": summary.get("tombstoned"), "unresolved": summary.get("unresolved"),
                        "unresolvedVariants": (summary.get("unresolvedVariants") or [])[:80],
                        "warnings": (summary.get("warnings") or [])[:60]})
    return uploads


def _continue_standing_schemes(connection: Connection, *, tenant_id: str, categories: tuple[str, ...], eve: date,
                              start: date, until: date, actor: str) -> dict[str, Any]:
    """Every scheme of these categories standing on ``eve`` with an offer and
    ending before ``until``, published again from ``start`` to ``until`` with
    the same eligibility and benefit rows: the master continues as it stood,
    nothing read again. Where one upload created several versions of a scheme
    on its date (two bulletin rows collided into one scheme: October's
    exchange "XUV 3XO" and "XUV300"), all are continued together, so the deal
    check reads December exactly as it read 30 Nov (both, the lower amount,
    flagged ambiguous)."""
    from audit_core.discount_schemes import (
        create_discount_scheme_version,
        publish_discount_scheme_version,
    )

    standing = connection.execute(text(
        """
        WITH in_force AS (
            SELECT v.discount_scheme_id, v.discount_scheme_version_id, v.version_no, v.effective_from,
                   v.effective_to, v.created_at_utc, v.combinability_code, v.precedence_rank
            FROM auditcore.discount_scheme_versions v
            JOIN auditcore.discount_schemes ds
              ON ds.tenant_id = v.tenant_id AND ds.discount_scheme_id = v.discount_scheme_id
            WHERE v.tenant_id = :t AND v.lifecycle_status = 'PUBLISHED' AND v.effective_from <= :eve
              AND ds.scheme_category = ANY(:cats)
        ), latest AS (
            SELECT discount_scheme_id, max(effective_from) AS effective_from FROM in_force GROUP BY 1
        ), batch AS (
            SELECT f.discount_scheme_id, max(f.created_at_utc) AS created_at_utc FROM in_force f
            JOIN latest l ON l.discount_scheme_id = f.discount_scheme_id AND l.effective_from = f.effective_from
            GROUP BY 1
        ), started AS (
            -- the deal check's own reading (uc03_deal_reconciliation._candidate_rows): the
            -- newest date's versions one upload created together all stand
            SELECT f.* FROM in_force f
            JOIN latest l ON l.discount_scheme_id = f.discount_scheme_id AND l.effective_from = f.effective_from
            JOIN batch b ON b.discount_scheme_id = f.discount_scheme_id AND b.created_at_utc = f.created_at_utc
        )
        SELECT s.discount_scheme_id, s.discount_scheme_version_id, s.combinability_code, s.precedence_rank,
               s.effective_to
        FROM started s
        WHERE (s.effective_to IS NULL OR s.effective_to >= :eve)
          AND EXISTS (SELECT 1 FROM auditcore.discount_scheme_benefits b
                      WHERE b.tenant_id = :t AND b.discount_scheme_version_id = s.discount_scheme_version_id)
        ORDER BY s.discount_scheme_id, s.version_no
        """
    ), {"t": tenant_id, "eve": eve, "cats": list(categories)}).mappings().all()
    continued = already = 0
    for row in standing:
        if row["effective_to"] is None or row["effective_to"] >= until:
            already += 1  # it already stands to the end
            continue
        version_no = int(connection.execute(text(
            "SELECT COALESCE(MAX(version_no), 0) + 1 FROM auditcore.discount_scheme_versions "
            "WHERE tenant_id = :t AND discount_scheme_id = :s"),
            {"t": tenant_id, "s": row["discount_scheme_id"]}).scalar_one())
        version_id = create_discount_scheme_version(
            connection, tenant_id=tenant_id, discount_scheme_id=row["discount_scheme_id"], version_no=version_no,
            effective_from=start, effective_to=until, actor_id=actor)
        connection.execute(text(
            "UPDATE auditcore.discount_scheme_versions SET combinability_code = :c, precedence_rank = :r "
            "WHERE tenant_id = :t AND discount_scheme_version_id = :v"),
            {"c": row["combinability_code"], "r": row["precedence_rank"], "t": tenant_id, "v": version_id})
        connection.execute(text(
            """
            INSERT INTO auditcore.discount_scheme_eligibility (
                tenant_id, discount_scheme_version_id, dealer_id, outlet_id, model_id, variant_id, colour_id,
                product_sku_id, customer_type_code, criteria)
            SELECT tenant_id, :new, dealer_id, outlet_id, model_id, variant_id, colour_id, product_sku_id,
                   customer_type_code, criteria
            FROM auditcore.discount_scheme_eligibility WHERE tenant_id = :t AND discount_scheme_version_id = :old
            """
        ), {"t": tenant_id, "new": version_id, "old": row["discount_scheme_version_id"]})
        connection.execute(text(
            """
            INSERT INTO auditcore.discount_scheme_benefits (
                tenant_id, discount_scheme_version_id, benefit_key, benefit_type, amount_value, percentage_value,
                benefit_config)
            SELECT tenant_id, :new, benefit_key, benefit_type, amount_value, percentage_value, benefit_config
            FROM auditcore.discount_scheme_benefits WHERE tenant_id = :t AND discount_scheme_version_id = :old
            """
        ), {"t": tenant_id, "new": version_id, "old": row["discount_scheme_version_id"]})
        publish_discount_scheme_version(connection, tenant_id=tenant_id, discount_scheme_version_id=version_id,
                                        actor_id=actor)
        continued += 1
    return {"categories": list(categories), "from": str(start), "to": str(until), "continued": continued,
            "alreadyStanding": already}


def load_december_tenant(connection: Connection, *, tenant_id: str, tag: str, store: bool) -> dict[str, Any]:
    """December's grid and consumer bulletin, the other masters continued,
    and every check, on one open transaction (the caller commits or rolls back)."""
    from audit_core.oem_master_parsers import parse_master
    from audit_core.oem_price_masters import (
        grid_lines_unbound_to_books,
        grid_row_for_model,
        grid_version_for_date,
        ingest_discount_grid,
    )
    from audit_core.uc03_deal_reconciliation import _applicable_benefits

    set_platform_super_admin_context(connection)
    set_tenant_context(connection, tenant_id)
    # December is loaded once per Project: a Project a December commit already loaded
    # (under another tag) is left as it is.
    done_before = connection.execute(text(
        "SELECT reload_tag FROM auditcore.oem_master_reload_runs WHERE tenant_id = :t AND status = 'COMMITTED' "
        "AND reload_tag LIKE '%-december-commit' AND reload_tag <> :g LIMIT 1"), {"t": tenant_id, "g": tag}).scalar()
    if done_before:
        return {"checks": [], "passed": True, "uploads": [], "alreadyLoadedBy": done_before}
    # One transaction for the whole month (~25 min on the live Project, 1 Dec 2026), with
    # long stretches of reading-by-reading comparison between statements: the database's
    # 5-minute idle-in-transaction limit is lifted for this transaction only.
    connection.execute(text("SET LOCAL idle_in_transaction_session_timeout = 0"))
    project = connection.execute(text(
        "SELECT p.oem_id, o.oem_code FROM auditcore.projects p JOIN auditcore.oems o ON o.oem_id = p.oem_id "
        "WHERE p.tenant_id = :t"), {"t": tenant_id}).mappings().one()
    actor = f"worker:{tag}"[:160]
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, expected: Any, actual: Any) -> None:
        checks.append({"check": name, "ok": bool(ok), "expected": expected, "actual": actual})

    eve = DEC_FROM - timedelta(days=1)
    continued_categories = DEC_CONTINUED_CATEGORIES
    eve_consumer = _offers_of(connection, tenant_id, eve, ("CONSUMER",))
    eve_continued = _offers_of(connection, tenant_id, eve, continued_categories)
    grid_eve_before = grid_version_for_date(connection, tenant_id=tenant_id, effective_on=eve)
    book_eve = _book_items(connection, tenant_id, eve)
    uploads: list[dict[str, Any]] = []

    # 1) the price book (supplied the same day): December's own figures, what it
    #    does not print at November's figure, not on sale (standing rule, 2 Nov)
    def sku_count() -> int:
        return int(connection.execute(text(
            "SELECT count(*) FROM auditcore.product_skus s JOIN auditcore.product_models m ON m.model_id = s.model_id "
            "WHERE m.oem_id = :o"), {"o": project["oem_id"]}).scalar_one())

    standing_plan, standing_items = _book_items(connection, tenant_id, DEC_FROM)
    sku_reading_notes: dict[str, Any] = {}
    skus_before = sku_count()
    path = DATA_DIR / DEC_PRICE_FILE
    content = path.read_bytes()
    book = parse_price_list(content, filename=path.name)
    check(f"{path.name}: the date the book prints", book.effective_from_hint == DEC_FROM, str(DEC_FROM),
          str(book.effective_from_hint))
    check(f"{path.name}: every row reconciles", not book.errors, [], book.errors[:20])
    check(f"{path.name}: rows", len(book.price_rows) == DEC_PRINTED_SKUS, DEC_PRINTED_SKUS, len(book.price_rows))
    stats: dict[str, Any] = {}
    upload_id = connection.execute(text(
        """
        INSERT INTO auditcore.oem_master_uploads (
            tenant_id, oem_code, master_kind, source_filename, source_sha256, effective_from, status,
            row_counts, preview, uploaded_by_actor_id
        ) VALUES (:t, :oem, 'PRICE_LIST', :name, :sha, :eff, 'STAGED', CAST(:rows AS jsonb),
                  CAST(:preview AS jsonb), :actor) RETURNING upload_id
        """
    ), {"t": tenant_id, "oem": project["oem_code"], "name": path.name, "sha": hashlib.sha256(content).hexdigest(),
        "eff": DEC_FROM, "rows": json.dumps({"priceRows": len(book.price_rows), **book.meta}, default=str),
        "preview": json.dumps({"reloadTag": tag, "warnings": book.warnings}), "actor": actor}).scalar_one()
    version_id, sku_by_code = ingest_price_list(connection, tenant_id=tenant_id, oem_id=project["oem_id"],
                                                effective_from=DEC_FROM, parsed=book, actor_id=actor, stats=stats)
    stored = _store_master_file(tenant_id=tenant_id, oem_code=project["oem_code"], kind="PRICE_LIST", on=DEC_FROM,
                                upload_id=upload_id, path=path, content=content) if store else None
    connection.execute(text(
        """
        UPDATE auditcore.oem_master_uploads
        SET status = 'PUBLISHED', published_at_utc = now(), price_list_version_id = :v, source_object_key = :key,
            row_counts = row_counts || CAST(:stats AS jsonb)
        WHERE tenant_id = :t AND upload_id = :u
        """
    ), {"v": version_id, "key": stored, "stats": json.dumps(stats, default=str), "t": tenant_id, "u": upload_id})
    uploads.append({"file": path.name, "kind": "PRICE_LIST", "effectiveFrom": DEC_FROM, "uploadId": upload_id,
                    "stored": stored is not None,
                    **{k: stats.get(k) for k in ("uploaded", "changed", "unchanged", "carriedForward",
                                                 "carriedNotOnSale", "oldSeriesNotOnSale", "journeysRechecked")}})
    for on in (DEC_FROM, DEC_CHECK_DATE):
        plan = find_effective_price_plan(connection, tenant_id=tenant_id, effective_on=on)
        check(f"the new book is the one in force on {on}",
              plan is not None and plan["price_list_version_id"] == version_id, str(version_id),
              str((plan or {}).get("price_list_version_id")))
    book_eve_after = _book_items(connection, tenant_id, eve)
    check(f"the book in force on {eve} unchanged", book_eve_after[1] == book_eve[1] and (
        (book_eve_after[0] or {}).get("price_list_version_id") == (book_eve[0] or {}).get("price_list_version_id")),
        len(book_eve[1]), len(book_eve_after[1]))
    _, items = _book_items(connection, tenant_id, DEC_CHECK_DATE)
    printed = set(sku_by_code.values())
    new_skus = {sku for sku, _, _ in items}
    standing_skus = {sku for sku, _, _ in standing_items}
    check("the new book prices every SKU the November book did, plus what December prints",
          new_skus == printed | standing_skus, len(printed | standing_skus), len(new_skus))
    in_force = {(sku, component): amount for sku, component, amount in items}
    kept = {(sku, component): amount for sku, component, amount in standing_items if sku not in printed}
    check("every SKU December does not print at its November figure",
          all(in_force.get(key) == amount for key, amount in kept.items()), len(kept),
          sum(1 for key, amount in kept.items() if in_force.get(key) == amount))
    # The SKU catalogue is the OEM's, shared by its Projects: the first Project loaded
    # mints the four CNG variants, the next finds them (live, 1 Dec 2026).
    check("SKUs minted (the XUV 3XO CNG variants December first prints; none if another Project did)",
          0 <= sku_count() - skus_before <= DEC_NEW_SKUS, f"0..{DEC_NEW_SKUS}", sku_count() - skus_before)
    check("model identity conflicts", not stats.get("modelIdentityConflicts"), 0,
          stats.get("modelIdentityConflicts") or 0)
    for model, variant, on, amount in DEC_SPOT_PRICES:
        found = find_book_sku(connection, tenant_id=tenant_id, model_text=model, variant_text=variant, effective_on=on)
        actual = Decimal(str(found["sku"]["ex_showroom"])) if found["sku"] else found["reason"]
        check(f"{model} {variant} ex-showroom on {on}", actual == amount, str(amount), str(actual))
    if standing_plan is not None:
        november_printed = sorted({(str(m), str(v)) for m, v in connection.execute(text(
            "SELECT metadata -> 'printedAs' ->> 'model', metadata -> 'printedAs' ->> 'variant' "
            "FROM auditcore.price_list_items WHERE tenant_id = :t AND price_list_version_id = :v "
            "AND component_key = 'EX_SHOWROOM' AND metadata ? 'printedAs' AND NOT (metadata ? 'carriedReason')"),
            {"t": tenant_id, "v": standing_plan["price_list_version_id"]}).all()})
        november_printed += [("SCORPIO N", v) for m, v in november_printed if m.upper() == "SCORPIO-N"]
        named = _readings_named(connection, tenant_id=tenant_id, old_version=standing_plan["price_list_version_id"],
                                new_version=version_id, printed=november_printed)
        # What the December book changes that a deal will read: a printed name of the
        # November list, or a reading of a booking priced from 1 Dec, whose answer
        # (identified SKU, or status) moves. A shortlist that stays a shortlist with other
        # rows (the CNG variants, BE 6's carried rows) and readings of bookings priced
        # before 1 Dec (they keep the November book) are listed, not failed (1 Dec 2026).
        december_refs = set(connection.execute(text(
            "SELECT j.journey_reference FROM auditcore.journeys j JOIN auditcore.bookings b "
            "ON b.tenant_id = j.tenant_id AND b.journey_id = j.journey_id "
            "WHERE j.tenant_id = :t AND coalesce(b.pricing_effective_on, b.booking_date) >= :d"),
            {"t": tenant_id, "d": DEC_FROM}).scalars().all())

        def read_by_december(entry: dict[str, Any]) -> bool:
            label = str(entry["reading"])
            return label.startswith("printed ") or label.split(" ", 1)[0] in december_refs

        moved = [e for e in named["changed"] if e["before"] != e["after"]]
        check(f"the SKU resolver names the same SKU for every printed name and every reading of a booking "
              f"priced from {DEC_FROM} ({named['readings']} readings)",
              not [e for e in moved if read_by_december(e)], [], [e for e in moved if read_by_december(e)][:40])
        sku_reading_notes = {
            "shortlistChanged": [e for e in named["changed"] if e["before"] == e["after"]][:60],
            "movedBeforeDecember": [e for e in moved if not read_by_december(e)][:60],
            "nowCarried": named["nowCarried"][:60],
        }

    # 2) the dealer discount grid, on its own lines
    path = DATA_DIR / DEC_GRID_FILE
    content = path.read_bytes()
    grid = parse_master("DISCOUNT_GRID", content, filename=path.name)
    check(f"{path.name}: the date the grid prints", grid.effective_from_hint == DEC_FROM, str(DEC_FROM),
          str(grid.effective_from_hint))
    check(f"{path.name}: read without errors", not grid.errors, [], grid.errors[:20])
    upload_id = connection.execute(text(
        """
        INSERT INTO auditcore.oem_master_uploads (
            tenant_id, oem_code, master_kind, source_filename, source_sha256, effective_from, status,
            row_counts, preview, uploaded_by_actor_id
        ) VALUES (:t, :oem, 'DISCOUNT_GRID', :name, :sha, :eff, 'STAGED', CAST(:rows AS jsonb),
                  CAST(:preview AS jsonb), :actor) RETURNING upload_id
        """
    ), {"t": tenant_id, "oem": project["oem_code"], "name": path.name, "sha": hashlib.sha256(content).hexdigest(),
        "eff": DEC_FROM, "rows": json.dumps({"gridRows": len(grid.grid_rows)}),
        "preview": json.dumps({"reloadTag": tag, "warnings": grid.warnings[:50],
                               "carriesPreviousLines": False}), "actor": actor}).scalar_one()
    summary = ingest_discount_grid(connection, tenant_id=tenant_id, oem_id=project["oem_id"],
                                   oem_code=project["oem_code"], effective_from=DEC_FROM, parsed=grid,
                                   upload_id=upload_id, actor_id=actor, carries_previous_lines=False)
    stored = _store_master_file(tenant_id=tenant_id, oem_code=project["oem_code"], kind="DISCOUNT_GRID",
                                on=DEC_FROM, upload_id=upload_id, path=path, content=content) if store else None
    connection.execute(text(
        "UPDATE auditcore.oem_master_uploads SET status = 'PUBLISHED', published_at_utc = now(), "
        "source_object_key = :key, discount_scheme_summary = CAST(:summary AS jsonb) "
        "WHERE tenant_id = :t AND upload_id = :u"
    ), {"key": stored, "summary": json.dumps(summary, default=str), "t": tenant_id, "u": upload_id})
    uploads.append({"file": path.name, "kind": "DISCOUNT_GRID", "effectiveFrom": DEC_FROM, "uploadId": upload_id,
                    "stored": stored is not None, "published": summary.get("published"),
                    "resolved": summary.get("resolved"), "unresolved": summary.get("unresolved")})
    check(f"{path.name}: every line names a model", not summary.get("unresolved"), [], summary.get("unresolved"))
    gaps = grid_lines_unbound_to_books(connection, tenant_id=tenant_id, oem_id=project["oem_id"],
                                       oem_code=project["oem_code"], grid_version_id=summary["gridVersionId"])
    check("every grid line bound to a model of the book it is used with", not gaps, [], gaps)
    in_force_grid = grid_version_for_date(connection, tenant_id=tenant_id, effective_on=DEC_CHECK_DATE)
    check(f"the new grid is the one in force on {DEC_FROM} and {DEC_CHECK_DATE}",
          in_force_grid is not None and str(in_force_grid["grid_version_id"]) == str(summary["gridVersionId"])
          and str((grid_version_for_date(connection, tenant_id=tenant_id, effective_on=DEC_FROM) or {}).get(
              "grid_version_id")) == str(summary["gridVersionId"]),
          summary["gridVersionId"], str(in_force_grid["grid_version_id"]) if in_force_grid else None)
    grid_eve_after = grid_version_for_date(connection, tenant_id=tenant_id, effective_on=eve)
    check(f"the grid in force on {eve} unchanged",
          (grid_eve_after or {}).get("grid_version_id") == (grid_eve_before or {}).get("grid_version_id"),
          str((grid_eve_before or {}).get("grid_version_id")), str((grid_eve_after or {}).get("grid_version_id")))
    for model, variant, alias, tiers in DEC_GRID_SPOT_CHECKS:
        model_id = connection.execute(text(
            "SELECT model_id FROM auditcore.product_models WHERE oem_id = :o AND model_name = :m"),
            {"o": project["oem_id"], "m": model}).scalar_one_or_none()
        row = grid_row_for_model(connection, tenant_id=tenant_id, model_id=model_id, effective_on=DEC_CHECK_DATE,
                                 variant_name=variant) if model_id else None
        raw = (row or {}).get("raw") or {}
        raw = raw if isinstance(raw, dict) else json.loads(raw)
        actual = ((row or {}).get("model_alias"), raw.get("tiers") if row else None,
                  bool((row or {}).get("carriedFromPreviousGrid")))
        check(f"{model} {variant or ''} on {DEC_CHECK_DATE}: the grid line", model_id is not None and actual == (
            alias, tiers, False), str((alias, tiers, False)), str(actual) if model_id else "model not found")
    by_model = grid_by_model(connection, tenant_id, DEC_CHECK_DATE)
    check(f"no grid line on {DEC_CHECK_DATE} comes from an earlier grid", not any(r["fromPreviousGrid"] for r in by_model),
          [], [r["model"] for r in by_model if r["fromPreviousGrid"]])
    for row in by_model:
        logger.info("oem_grid_line_for_model", tenant_id=tenant_id, tag=tag, on=str(DEC_CHECK_DATE),
                    **{k: str(v) for k, v in row.items()})

    # 3) the consumer bulletin
    path = DATA_DIR / DEC_CONSUMER_FILE
    parsed = parse_master("CONSUMER_SCHEME", path.read_bytes(), filename=path.name)
    check(f"{path.name}: the dates the document prints",
          parsed.effective_from_hint == DEC_FROM and parsed.effective_to_hint == DEC_TO,
          f"{DEC_FROM} to {DEC_TO}", f"{parsed.effective_from_hint} to {parsed.effective_to_hint}")
    check(f"{path.name}: rows", len(parsed.discount_rows) == DEC_CONSUMER_ROWS, DEC_CONSUMER_ROWS,
          len(parsed.discount_rows))
    uploads += _publish_scheme_file(connection, tenant_id=tenant_id, project=project, kind="CONSUMER_SCHEME",
                                    relative=DEC_CONSUMER_FILE, start=DEC_FROM, until=DEC_TO, tag=tag, actor=actor,
                                    store=store, check=check)

    # 4) exchange / scrappage / welcome and corporate: not provided, continued
    continued_summary = _continue_standing_schemes(connection, tenant_id=tenant_id, categories=continued_categories,
                                                   eve=eve, start=DEC_FROM, until=DEC_TO, actor=actor)
    continued = _offers_of(connection, tenant_id, DEC_CHECK_DATE, continued_categories)
    check(f"every exchange / scrappage / welcome / corporate offer standing on {eve} stands on {DEC_CHECK_DATE}",
          bool(eve_continued) and continued == eve_continued, len(eve_continued),
          {"same": sum(1 for k in eve_continued if continued.get(k) == eve_continued[k]),
           "differ": sorted(str(k) for k in eve_continued.keys() & continued.keys()
                            if continued[k] != eve_continued[k])[:20],
           "onlyNovember": sorted(map(str, eve_continued.keys() - continued.keys()))[:20],
           "onlyDecember": sorted(map(str, continued.keys() - eve_continued.keys()))[:20]})
    check(f"... and on {DEC_TO}", _offers_of(connection, tenant_id, DEC_TO, continued_categories) == eve_continued,
          len(eve_continued), len(_offers_of(connection, tenant_id, DEC_TO, continued_categories)))

    # what the eve reads is untouched
    check(f"the consumer offers standing on {eve} unchanged",
          _offers_of(connection, tenant_id, eve, ("CONSUMER",)) == eve_consumer, len(eve_consumer),
          len(_offers_of(connection, tenant_id, eve, ("CONSUMER",))))
    eve_continued_after = _offers_of(connection, tenant_id, eve, continued_categories)
    check(f"the exchange / corporate offers standing on {eve} unchanged", eve_continued_after == eve_continued,
          len(eve_continued), sorted(str(k) for k in eve_continued.keys() | eve_continued_after.keys()
                                     if eve_continued.get(k) != eve_continued_after.get(k))[:20])
    december = _offers_of(connection, tenant_id, DEC_CHECK_DATE, ("CONSUMER",))
    older = connection.execute(text(
        """
        WITH started AS (
            SELECT DISTINCT ON (v.discount_scheme_id) v.discount_scheme_id, v.discount_scheme_version_id,
                   v.effective_from, v.effective_to
            FROM auditcore.discount_scheme_versions v
            JOIN auditcore.discount_schemes ds
              ON ds.tenant_id = v.tenant_id AND ds.discount_scheme_id = v.discount_scheme_id
            WHERE v.tenant_id = :t AND v.lifecycle_status = 'PUBLISHED' AND v.effective_from <= :on
              AND ds.scheme_category = 'CONSUMER'
            ORDER BY v.discount_scheme_id, v.effective_from DESC, v.created_at_utc DESC
        )
        SELECT ds.scheme_code FROM started s
        JOIN auditcore.discount_schemes ds ON ds.tenant_id = :t AND ds.discount_scheme_id = s.discount_scheme_id
        WHERE (s.effective_to IS NULL OR s.effective_to >= :on) AND s.effective_from < :from
          AND EXISTS (SELECT 1 FROM auditcore.discount_scheme_benefits b
                      WHERE b.tenant_id = :t AND b.discount_scheme_version_id = s.discount_scheme_version_id)
        ORDER BY 1
        """
    ), {"t": tenant_id, "on": DEC_CHECK_DATE, "from": DEC_FROM}).scalars().all()
    check(f"every consumer offer standing on {DEC_CHECK_DATE} is December's", not older, [], list(older)[:20])
    for model, variant, on, key, amount in DEC_CONSUMER_SPOT_CHECKS:
        found = find_book_sku(connection, tenant_id=tenant_id, model_text=model, variant_text=variant, effective_on=on)
        actual: Any = found["reason"]
        if found["sku"]:
            sku = connection.execute(text("SELECT model_id, variant_id FROM auditcore.product_skus "
                                          "WHERE product_sku_id = :s"), {"s": found["sku"]["product_sku_id"]}).one()
            benefits = _applicable_benefits(connection, tenant_id=tenant_id, model_id=sku[0], variant_id=sku[1],
                                            effective_on=on, basis="INDIVIDUAL", variant_name=variant)
            actual = next((Decimal(str(b["amount_value"])) for b in benefits if b["canonical_key"] == key), None)
        check(f"{model} {variant} {key} on {on}", actual == amount, str(amount), str(actual))

    def per_variant(offers: dict[tuple, tuple]) -> dict[tuple[str, str], dict[str, str]]:
        out: dict[tuple[str, str], dict[str, str]] = {}
        for (_, model, variant), benefits in offers.items():
            for key, amount, _criteria in benefits:
                out.setdefault((model, variant), {})[key] = amount
        return out

    consumer_changes = _offer_changes(per_variant(eve_consumer), per_variant(december))
    by_variant = per_variant(december)
    for model, variant, offer in DEC_CONSUMER_VARIANT_OFFERS:
        check(f"{model} / {variant} offer on {DEC_CHECK_DATE}", by_variant.get((model, variant)) == offer, offer,
              by_variant.get((model, variant)))
    check(f"no variant loses its consumer offer from {eve} to {DEC_CHECK_DATE} unless December names it no more",
          sorted(consumer_changes["lost"]) == sorted(DEC_CONSUMER_LOST), DEC_CONSUMER_LOST, consumer_changes["lost"])
    for row in checks:
        logger.info("oem_master_reload_check", tenant_id=tenant_id, tag=tag, **{k: str(v) for k, v in row.items()})
    return {"checks": checks, "passed": all(c["ok"] for c in checks), "uploads": uploads,
            "gridVersionId": summary["gridVersionId"], "gridByModel": by_model,
            "consumerChanges": consumer_changes, "continuedSchemes": continued_summary,
            "skuReadings": sku_reading_notes if standing_plan is not None else None,
            "modelsWithoutGridLine": [r["model"] for r in by_model if not r["line"]]}


# ── December's consumer bulletin read again (2026-12-02) ───────────────────────
# A tag containing "-decconsumer" publishes "Consumer Scheme Bhubaneswar RO_Dec'26"
# again from 1 to 31 Dec, after the product owner's answer of 2 Dec 2026: the
# bulletin's Bolero Neo "N10" ("N4/N8/N10/N11 Refresh", Rs 10,000 accessories) is both
# Refresh N10 trims, "N10 BS6.2 - R" and "N10 OPT". December's first read left N10
# without an offer. The new versions are created after December's first ones on the
# same date, so they are the ones the deal check reads; nothing else may change.
DEC_N10_VARIANTS: tuple[str, ...] = (
    "N10 BS6.2 - R - Refresh (Private)", "N10 BS6.2 - R - Refresh (Commercial)",
    "N10 OPT BS6.2 - Refresh (Private)", "N10 OPT BS6.2 - Refresh (Commercial)",
)


def reread_december_consumer_tenant(connection: Connection, *, tenant_id: str, tag: str,
                                    store: bool) -> dict[str, Any]:
    set_platform_super_admin_context(connection)
    set_tenant_context(connection, tenant_id)
    project = connection.execute(text(
        "SELECT p.oem_id, o.oem_code FROM auditcore.projects p JOIN auditcore.oems o ON o.oem_id = p.oem_id "
        "WHERE p.tenant_id = :t"), {"t": tenant_id}).mappings().one()
    actor = f"worker:{tag}"[:160]
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, expected: Any, actual: Any) -> None:
        checks.append({"check": name, "ok": bool(ok), "expected": expected, "actual": actual})

    def per_variant(on: date) -> dict[tuple[str, str], dict[str, str]]:
        out: dict[tuple[str, str], dict[str, str]] = {}
        for (_, model, variant), benefits in _offers_of(connection, tenant_id, on, ("CONSUMER",)).items():
            for key, amount, _criteria in benefits:
                out.setdefault((model, variant), {})[key] = amount
        return out

    eve = DEC_FROM - timedelta(days=1)
    before_eve, before = per_variant(eve), per_variant(DEC_CHECK_DATE)
    uploads = _publish_scheme_file(connection, tenant_id=tenant_id, project=project, kind="CONSUMER_SCHEME",
                                   relative=DEC_CONSUMER_FILE, start=DEC_FROM, until=DEC_TO, tag=tag, actor=actor,
                                   store=store, check=check)
    after = per_variant(DEC_CHECK_DATE)
    n10 = {("BOLERO NEO", v) for v in DEC_N10_VARIANTS}
    for key in sorted(n10):
        check(f"{key[0]} / {key[1]} on {DEC_CHECK_DATE}", after.get(key) == {"ACCESSORIES_KIT": "10000"},
              {"ACCESSORIES_KIT": "10000"}, after.get(key))
    moved = sorted(str(k) for k in (before.keys() | after.keys()) - n10 if before.get(k) != after.get(k))
    check(f"every other variant's December offer as it was on {DEC_CHECK_DATE}", not moved, [], moved[:40])
    check(f"the offers on {eve} as they were", per_variant(eve) == before_eve, len(before_eve),
          len(per_variant(eve)))
    for row in checks:
        logger.info("oem_master_reload_check", tenant_id=tenant_id, tag=tag, **{k: str(v) for k, v in row.items()})
    return {"checks": checks, "passed": all(c["ok"] for c in checks), "uploads": uploads,
            "consumerChanges": _offer_changes(before, after)}


# Masters published for dates already past (the October bulletins, live from
# 5 Nov) leave every deal of those dates on the masters it last read --
# September's schemes for October and November deals on 5 Nov. After a
# committed "-schemes" or "-month" job, each Journey priced on or after the
# earliest date the job published for is re-priced (the deal check itself,
# ``sync_deal_reconciliation``), one Journey per transaction.
def _job_starts(tag: str) -> date | None:
    if "-december" in tag or "-decconsumer" in tag:
        return DEC_FROM
    if "-consumerreread" in tag:
        return min(start for _, start, _, _ in CONSUMER_REREAD_PLAN)
    if "-novconsumer" in tag:
        return NOV_CONSUMER_FROM
    if "-month" in tag:
        return MONTH_FROM
    if "-schemes" in tag:
        return min(on for kind, _, on, _ in SCHEME_RELOAD_PLAN if kind != "DISCOUNT_GRID")
    return None


def reprice_deals(engine: Engine, *, tenant_id: str, start: date, tag: str) -> dict[str, Any]:
    """Ask for every Journey priced on or after ``start`` to be checked again,
    through the work queue (a forced CONTROL_EVALUATE per booking, as
    RULES_RERUN asks). Returns how many were asked for.

    Until 24 Nov 2026 the deal check ran here, one Journey after another inside
    the job. On the live Project that took close to two hours for 2,123
    bookings, and a worker restart (any deploy) ended it part way: 5 Nov, and
    twice on 23 Nov, the masters were committed and the bookings were not all
    checked again. Work in the queue survives a restart and runs on every
    lane. It also runs the booking's rules, so a discount now above the new
    entitlement gets its task; the loop here ran only the deal check, and the
    task waited for the booking's next change. Each booking whose standards
    change is logged where they are written (``deal_standards_changed``,
    uc03_deal_reconciliation), which also marks its Excess discount rows to be
    built again."""
    from audit_core.uc03_audit_task_cleanup import _rerun_native

    label = f"masters:{(tag or '').partition(':')[2] or tag}"[:90]
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        journeys = connection.execute(text(
            """
            SELECT j.journey_id, j.journey_reference FROM auditcore.journeys j
            JOIN auditcore.bookings b ON b.tenant_id = j.tenant_id AND b.journey_id = j.journey_id
            WHERE j.tenant_id = :t AND coalesce(b.pricing_effective_on, b.booking_date) >= :start
            ORDER BY j.created_at_utc, j.journey_id
            """
        ), {"t": tenant_id, "start": start}).all()
    queued = units = 0
    failed: list[str] = []
    for journey_id, reference in journeys:
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                units += len(_rerun_native(connection, tenant_id, journey_id, label))
                queued += 1
        except Exception:  # one Journey never stops the others
            failed.append(str(reference))
            logger.warning("oem_master_reprice_failed", tenant_id=tenant_id, tag=tag, journey=reference,
                           exc_info=True)
    summary = {"from": str(start), "journeys": len(journeys), "queued": queued, "units": units, "failed": failed}
    logger.info("oem_master_reprice_queued", tenant_id=tenant_id, tag=tag, journeys=len(journeys),
                queued=queued, units=units, failed=len(failed))
    return summary


REPRICE_FROM = date(2026, 9, 3)


def _run_reprice_only(engine: Engine, tag: str, *, commit: bool,
                      tenant_ids: list[str] | None) -> list[dict[str, Any]]:
    """Ask for the deal check again on the masters already loaded, nothing else
    (``reprice_deals``: through the work queue). For a reload whose masters
    committed and whose Journeys were not all checked again. The deal check
    is idempotent, so running it twice on a Journey changes nothing.
    A dry run only counts the Journeys."""
    results: list[dict[str, Any]] = []
    for tenant_id in tenant_ids if tenant_ids is not None else mahindra_tenants(engine):
        mode = "COMMIT" if commit else "DRY_RUN"
        try:
            if not _claim(engine, tag, tenant_id, mode):
                results.append({"tenantId": tenant_id, "status": "ALREADY_DONE"})
                continue
            if commit:
                outcome: dict[str, Any] = {"passed": True,
                                           "reprice": reprice_deals(engine, tenant_id=tenant_id,
                                                                    start=REPRICE_FROM, tag=tag)}
                status = "COMMITTED"
            else:
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    journeys = connection.execute(text(
                        "SELECT count(*) FROM auditcore.journeys j JOIN auditcore.bookings b "
                        "ON b.tenant_id = j.tenant_id AND b.journey_id = j.journey_id "
                        "WHERE j.tenant_id = :t AND coalesce(b.pricing_effective_on, b.booking_date) >= :start"),
                        {"t": tenant_id, "start": REPRICE_FROM}).scalar_one()
                outcome = {"passed": True, "reprice": {"from": str(REPRICE_FROM), "journeys": int(journeys)}}
                status = "DRY_RUN_PASSED"
        except Exception as exc:  # logged and recorded
            outcome = {"error": f"{exc.__class__.__name__}: {exc}"[:2000]}
            status = "FAILED" if commit else "DRY_RUN_FAILED"
            logger.warning("oem_master_reprice_error", tenant_id=tenant_id, tag=tag, exc_info=True)
        try:
            _finish(engine, tag, tenant_id, status, outcome)
        except Exception:
            logger.warning("oem_master_reload_finish_failed", tenant_id=tenant_id, tag=tag, exc_info=True)
        results.append({"tenantId": tenant_id, "status": status})
    return results


def run_master_reload(engine: Engine, tag: str, *, tenant_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """The one-off, for every Mahindra tenant (or ``tenant_ids``). Never raises.
    A tag containing "-schemes" re-loads the scheme masters
    (``SCHEME_RELOAD_PLAN``), "-grids" only the two dealer discount grids,
    "-octcarry" completes the October book (``complete_october_tenant``),
    "-month" loads the month's book and grid (``load_month_tenant``),
    "-novconsumer" November's consumer bulletin (``load_november_consumer_tenant``),
    "-consumerreread" September's and October's consumer bulletins read again
    (``reread_consumer_bulletins_tenant``), "-december" December's grid and
    consumer bulletin with the other masters continued (``load_december_tenant``),
    "-reprice" only runs the deal check again (``reprice_deals``), any
    other tag the price books."""
    commit = tag.endswith("-commit")
    if "-reprice" in tag:
        return _run_reprice_only(engine, tag, commit=commit, tenant_ids=tenant_ids)
    if "-december" in tag:
        job = load_december_tenant
    elif "-decconsumer" in tag:
        job = reread_december_consumer_tenant
    elif "-consumerreread" in tag:
        job = reread_consumer_bulletins_tenant
    elif "-novconsumer" in tag:
        job = load_november_consumer_tenant
    elif "-month" in tag:
        job = load_month_tenant
    elif "-octcarry" in tag:
        job = complete_october_tenant
    elif "-grids" in tag:
        job = reload_grids_tenant
    else:
        job = reload_schemes_tenant if "-schemes" in tag else reload_tenant
    mode = "COMMIT" if commit else "DRY_RUN"
    results: list[dict[str, Any]] = []
    for tenant_id in tenant_ids if tenant_ids is not None else mahindra_tenants(engine):
        try:
            if not _claim(engine, tag, tenant_id, mode):
                logger.info("oem_master_reload_already_done", tenant_id=tenant_id, tag=tag)
                results.append({"tenantId": tenant_id, "status": "ALREADY_DONE"})
                continue
            connection = engine.connect()
            transaction = connection.begin()
            try:
                outcome = job(connection, tenant_id=tenant_id, tag=tag, store=commit)
                if commit and outcome["passed"]:
                    transaction.commit()
                    status = "COMMITTED"
                else:
                    transaction.rollback()
                    status = ("DRY_RUN_PASSED" if outcome["passed"] else "DRY_RUN_FAILED") if not commit else "FAILED"
            except Exception as exc:  # logged, rolled back and recorded
                transaction.rollback()
                # An AuditCoreError's str() is its title ("Validation failed"); its detail says why.
                outcome = {"error": f"{exc.__class__.__name__}: {getattr(exc, 'detail', None) or exc}"[:2000]}
                status = "DRY_RUN_FAILED" if not commit else "FAILED"
                logger.warning("oem_master_reload_error", tenant_id=tenant_id, tag=tag, exc_info=True)
            finally:
                connection.close()
            start = _job_starts(tag)
            if status == "COMMITTED" and start is not None and not outcome.get("alreadyLoadedBy"):
                outcome["reprice"] = reprice_deals(engine, tenant_id=tenant_id, start=start, tag=tag)
            _finish(engine, tag, tenant_id, status, outcome)
            logger.info("oem_master_reload_finished", tenant_id=tenant_id, tag=tag, status=status,
                        books_after=outcome.get("booksAfter"), failed_checks=[
                            c["check"] for c in outcome.get("checks", []) if not c["ok"]])
            results.append({"tenantId": tenant_id, "status": status, **outcome})
        except Exception:  # one tenant never stops the others
            logger.warning("oem_master_reload_failed", tenant_id=tenant_id, tag=tag, exc_info=True)
            results.append({"tenantId": tenant_id, "status": "ERROR"})
    return results


__all__ = [
    "GRID_PLAN",
    "RELOAD_PLAN",
    "SCHEME_RELOAD_PLAN",
    "complete_october_tenant",
    "load_december_tenant",
    "load_month_tenant",
    "load_november_consumer_tenant",
    "reload_grids_tenant",
    "reload_schemes_tenant",
    "reload_tenant",
    "reread_consumer_bulletins_tenant",
    "reread_december_consumer_tenant",
    "run_master_reload",
]
