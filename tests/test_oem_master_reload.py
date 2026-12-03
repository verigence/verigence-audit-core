"""The one-off Mahindra price-master re-load (audit_core.oem_master_reload).
Requires DATABASE_URL. Runs the job end to end on a tenant of its own: a dry
run changes nothing, a commit publishes the five uploads, a tag runs once,
and a failed check rolls everything back."""
from __future__ import annotations

import os
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from audit_core import oem_master_reload
from audit_core.oem_master_reload import run_master_reload
from audit_core.price_lists import find_effective_price_plan


@pytest.fixture
def tenant():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        pytest.skip("DATABASE_URL is required for the re-load job test")
    engine = create_engine(database_url)
    suffix = uuid4().hex[:10]
    tenant_id = f"tenant-reload-{suffix}"
    with engine.begin() as conn:
        oem_id = conn.execute(text("INSERT INTO auditcore.oems (oem_code, oem_name) VALUES (:c, 'R') RETURNING oem_id"),
                              {"c": f"RELOAD{suffix}"}).scalar_one()
        category = conn.execute(text("INSERT INTO auditcore.product_categories (category_code, category_name) "
                                     "VALUES (:c, 'V') RETURNING product_category_id"), {"c": f"RL-{suffix}"}).scalar_one()
        conn.execute(text("INSERT INTO auditcore.projects (tenant_id, project_code, project_name, oem_id, product_category_id, "
                          "effective_start_date) VALUES (:t, :pc, 'R', :o, :c, CURRENT_DATE)"),
                     {"t": tenant_id, "pc": f"RL-{suffix}", "o": oem_id, "c": category})
    yield engine, tenant_id
    engine.dispose()


def _versions(engine, tenant_id) -> int:
    with engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        return conn.execute(text("SELECT count(*) FROM auditcore.price_list_versions WHERE tenant_id = :t"),
                            {"t": tenant_id}).scalar_one()


def test_the_reload_dry_runs_commits_once_and_checks_the_books(tenant) -> None:
    engine, tenant_id = tenant
    tag = f"test-{uuid4().hex[:6]}"
    (dry,) = run_master_reload(engine, tag, tenant_ids=[tenant_id])
    assert dry["status"] == "DRY_RUN_PASSED", [c for c in dry.get("checks", []) if not c["ok"]] or dry.get("error")
    assert dry["booksAfter"] == {"2026-09-01": 323, "2026-09-02": 323, "2026-09-03": 317, "2026-09-07": 319,
                                 "2026-09-08": 319, "2026-09-19": 319, "2026-10-03": 356}
    assert _versions(engine, tenant_id) == 0  # a dry run leaves nothing
    assert run_master_reload(engine, tag, tenant_ids=[tenant_id])[0]["status"] == "ALREADY_DONE"

    (done,) = run_master_reload(engine, f"{tag}-commit", tenant_ids=[tenant_id])
    assert done["status"] == "COMMITTED"
    assert _versions(engine, tenant_id) == 5
    with engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        uploads = conn.execute(text("SELECT effective_from, status FROM auditcore.oem_master_uploads WHERE tenant_id = :t "
                                    "ORDER BY effective_from"), {"t": tenant_id}).all()
        runs = dict(conn.execute(text("SELECT reload_tag, status FROM auditcore.oem_master_reload_runs WHERE tenant_id = :t"),
                                 {"t": tenant_id}).all())
    assert [tuple(u) for u in uploads] == [(on, "PUBLISHED") for _, on in oem_master_reload.RELOAD_PLAN]
    assert runs == {tag: "DRY_RUN_PASSED", f"{tag}-commit": "COMMITTED"}
    assert run_master_reload(engine, f"{tag}-commit", tenant_ids=[tenant_id])[0]["status"] == "ALREADY_DONE"


def test_a_failed_check_rolls_the_commit_back(tenant, monkeypatch) -> None:
    engine, tenant_id = tenant
    monkeypatch.setitem(oem_master_reload.EXPECTED_SKUS, date(2026, 10, 3), 999)
    (result,) = run_master_reload(engine, f"test-{uuid4().hex[:6]}-commit", tenant_ids=[tenant_id])
    assert result["status"] == "FAILED"
    assert [c["check"] for c in result["checks"] if not c["ok"]] == ["SKUs in force on 2026-10-03"]
    assert _versions(engine, tenant_id) == 0


def test_the_scheme_reload_dry_runs_then_commits_the_bulletins_on_their_dates(tenant) -> None:
    """Review of PR 472: the scheme masters re-load (a "-schemes" tag), after
    the price books. Every bulletin on the dates it prints, nothing applied
    model-wide for variants that did not resolve, and Utkal's XUV 3XO AX5 PM
    MT at 30,000 cash in September."""
    engine, tenant_id = tenant
    with engine.begin() as conn:
        oem_code = conn.execute(text("SELECT o.oem_code FROM auditcore.projects p JOIN auditcore.oems o "
                                     "ON o.oem_id = p.oem_id WHERE p.tenant_id = :t"), {"t": tenant_id}).scalar_one()
        # The tenant's OEM reads the bulletins with Mahindra's model aliases.
        conn.execute(text("INSERT INTO auditcore.oem_model_aliases (oem_code, alias_text, canonical_model_name) "
                          "SELECT :o, alias_text, canonical_model_name FROM auditcore.oem_model_aliases "
                          "WHERE oem_code = 'MAHINDRA' ON CONFLICT DO NOTHING"), {"o": oem_code})
    tag = f"test-{uuid4().hex[:6]}"
    assert run_master_reload(engine, f"{tag}-commit", tenant_ids=[tenant_id])[0]["status"] == "COMMITTED"
    _legacy_september_scheme(engine, tenant_id)

    (dry,) = run_master_reload(engine, f"{tag}-schemes", tenant_ids=[tenant_id])
    assert dry["status"] == "DRY_RUN_PASSED", [c for c in dry.get("checks", []) if not c["ok"]] or dry.get("error")
    planned = [(kind, on, oem_master_reload.SCHEME_VALID_TO.get(relative, until))
               for kind, relative, on, until in oem_master_reload.SCHEME_RELOAD_PLAN]
    # each file on its own date, and again on 8 Sep (the legacy upload's date) inside September
    assert [(u["kind"], u["effectiveFrom"], u["effectiveTo"]) for u in dry["uploads"]
            if u["effectiveFrom"] != date(2026, 9, 8)] == planned
    assert dry["appliedPerModel"]["2026-09-15"]["XUV3XO"] > 0

    (done,) = run_master_reload(engine, f"{tag}-schemes-commit", tenant_ids=[tenant_id])
    assert done["status"] == "COMMITTED", [c for c in done.get("checks", []) if not c["ok"]] or done.get("error")
    # every deal priced from the first bulletin's date is re-priced (none on this tenant)
    assert done["reprice"]["from"] == "2026-09-03" and done["reprice"]["failed"] == []
    with engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        ends = dict(conn.execute(text(
            "SELECT DISTINCT v.effective_from, v.effective_to FROM auditcore.discount_scheme_versions v "
            "JOIN auditcore.discount_scheme_benefits b ON b.discount_scheme_version_id = v.discount_scheme_version_id "
            "WHERE v.tenant_id = :t"), {"t": tenant_id}).all())
    # October's bulletins stand for November (product owner, 5 Nov 2026).
    assert ends[date(2026, 9, 3)] == date(2026, 9, 30) and ends[date(2026, 10, 3)] == date(2026, 11, 30)
    # The legacy 8 Sep scheme the bulletins no longer name answers on no later date.
    with engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        for on in (date(2026, 9, 15), date(2026, 10, 15), date(2026, 11, 10)):
            codes = {r["scheme_code"] for r in oem_master_reload._standing_rows(conn, tenant_id, on)}
            assert "MAH_CONSUMER_LEGACY_8SEP" not in codes, on
            assert codes, on
    # The standing rows name their scheme, so a failed "model-wide rows of unresolved variants"
    # check can log which schemes and variant texts the rows are.
    with engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        standing = oem_master_reload._standing_rows(conn, tenant_id, date(2026, 9, 15))
    assert standing and all(r["scheme_code"] and r["scheme_name"] for r in standing)


def _legacy_september_scheme(engine, tenant_id) -> None:
    """A consumer scheme as the old ingestion stored it on live: loaded on
    8 Sep, open-ended, under a code the re-load never produces (5 Nov 2026:
    the tombstone read the highest version number, so after a 3 Sep
    tombstone this 8 Sep version kept answering into November)."""
    from decimal import Decimal as D

    from audit_core.db import set_platform_super_admin_context, set_tenant_context
    from audit_core.discount_schemes import (
        add_discount_benefit,
        create_discount_scheme,
        create_discount_scheme_version,
        publish_discount_scheme_version,
    )

    with engine.begin() as conn:
        set_platform_super_admin_context(conn)
        set_tenant_context(conn, tenant_id)
        model_id = conn.execute(text(
            "SELECT pm.model_id FROM auditcore.product_models pm JOIN auditcore.projects p ON p.oem_id = pm.oem_id "
            "WHERE p.tenant_id = :t AND pm.model_name = 'MAXX HD'"), {"t": tenant_id}).scalar_one()
        scheme = create_discount_scheme(conn, tenant_id=tenant_id, code="MAH_CONSUMER_LEGACY_8SEP",
                                        name="legacy", category="CONSUMER", actor_id="test")
        version = create_discount_scheme_version(conn, tenant_id=tenant_id, discount_scheme_id=scheme, version_no=1,
                                                 effective_from=date(2026, 9, 8), actor_id="test")
        add_discount_benefit(conn, tenant_id=tenant_id, discount_scheme_version_id=version,
                             benefit_key="CASH_DISCOUNT", benefit_type="AMOUNT", amount_value=D(5000))
        conn.execute(text(
            "INSERT INTO auditcore.discount_scheme_eligibility (tenant_id, discount_scheme_version_id, model_id, criteria) "
            "VALUES (:t, :v, :m, CAST(:c AS jsonb))"),
            {"t": tenant_id, "v": version, "m": model_id, "c": '{"unresolvedVariantTexts": ["MAXX HD 1.3 LX"]}'})
        publish_discount_scheme_version(conn, tenant_id=tenant_id, discount_scheme_version_id=version, actor_id="test")


def test_the_real_october_grid_binds_scorpio_n_to_the_model_the_october_book_prices(tenant) -> None:
    """Review of PR 472: the October grid (dated 1 Oct) names "SCORPIO-N"; the
    October book (3 Oct) carries only NEW SCORPIO N. With the real files, the
    line is bound to it, a deal of 15 Oct finds its grid line, and the grid
    job's checks pass (the grids left the scheme plan on 5 Nov 2026)."""
    from audit_core.oem_master_reload import reload_grids_tenant, reload_tenant
    from audit_core.oem_price_masters import grid_row_for_model

    engine, tenant_id = tenant
    with engine.begin() as conn:
        oem_code = conn.execute(text("SELECT o.oem_code FROM auditcore.projects p JOIN auditcore.oems o "
                                     "ON o.oem_id = p.oem_id WHERE p.tenant_id = :t"), {"t": tenant_id}).scalar_one()
        conn.execute(text("INSERT INTO auditcore.oem_model_aliases (oem_code, alias_text, canonical_model_name) "
                          "SELECT :o, alias_text, canonical_model_name FROM auditcore.oem_model_aliases "
                          "WHERE oem_code = 'MAHINDRA' ON CONFLICT DO NOTHING"), {"o": oem_code})
    connection = engine.connect()
    transaction = connection.begin()
    try:
        tag = f"test-{uuid4().hex[:6]}"
        assert reload_tenant(connection, tenant_id=tenant_id, tag=tag, store=False)["passed"]
        outcome = reload_grids_tenant(connection, tenant_id=tenant_id, tag=f"{tag}-grids", store=False)
        failed = [c for c in outcome["checks"] if not c["ok"]]
        assert not failed, failed
        grid_checks = [c for c in outcome["checks"] if c["check"].startswith("discount grid of")]
        assert len(grid_checks) >= 2 and all(c["ok"] for c in grid_checks)
        new_scorpio = connection.execute(text(
            "SELECT model_id FROM auditcore.product_models pm JOIN auditcore.projects p ON p.oem_id = pm.oem_id "
            "WHERE p.tenant_id = :t AND pm.model_name = 'NEW SCORPIO N'"), {"t": tenant_id}).scalar_one()
        row = grid_row_for_model(connection, tenant_id=tenant_id, model_id=new_scorpio, effective_on=date(2026, 10, 15))
        assert row is not None and row["model_alias"].upper().startswith("SCORPIO")
    finally:
        transaction.rollback()
        connection.close()


def _with_mahindra_aliases(engine, tenant_id) -> None:
    with engine.begin() as conn:
        oem_code = conn.execute(text("SELECT o.oem_code FROM auditcore.projects p JOIN auditcore.oems o "
                                     "ON o.oem_id = p.oem_id WHERE p.tenant_id = :t"), {"t": tenant_id}).scalar_one()
        conn.execute(text("INSERT INTO auditcore.oem_model_aliases (oem_code, alias_text, canonical_model_name) "
                          "SELECT :o, alias_text, canonical_model_name FROM auditcore.oem_model_aliases "
                          "WHERE oem_code = 'MAHINDRA' ON CONFLICT DO NOTHING"), {"o": oem_code})


def test_the_two_grids_load_alone_with_both_scorpio_n_lines_bound(tenant) -> None:
    """2026-11-01: a "-grids" tag loads the September grid (the "Aug 2026"
    file, effective 1 Sep) and the October grid (1 Oct) and nothing else.
    Every line names a model -- the September "SCORPIO N Old" / "SCORPIO N
    New" are the book's SCORPIO N and NEW SCORPIO N -- and each model gets
    the line the file prints for it on each month."""
    from audit_core.oem_price_masters import grid_row_for_model

    engine, tenant_id = tenant
    _with_mahindra_aliases(engine, tenant_id)
    tag = f"test-{uuid4().hex[:6]}"
    assert run_master_reload(engine, f"{tag}-commit", tenant_ids=[tenant_id])[0]["status"] == "COMMITTED"

    (dry,) = run_master_reload(engine, f"{tag}-grids", tenant_ids=[tenant_id])
    assert dry["status"] == "DRY_RUN_PASSED", [c for c in dry.get("checks", []) if not c["ok"]] or dry.get("error")
    assert [(u["file"], u["effectiveFrom"]) for u in dry["uploads"]] == [
        ("Odisha PV & CV Discount Grid-1 Oct 2026.xlsx", date(2026, 10, 1)),
        ("Odisha PV & CV Discount Grid-1 Aug 2026.xlsx", date(2026, 9, 1))]
    september = {r["model"]: r for r in dry["gridByModel"]["2026-09-15"]}
    october = {r["model"]: r for r in dry["gridByModel"]["2026-10-15"]}
    assert september["NEW SCORPIO N"]["line"] == "SCORPIO N New" and september["NEW SCORPIO N"]["inScope"]
    assert september["SCORPIO N"]["line"] == "SCORPIO N Old" and not september["SCORPIO N"]["inScope"]
    assert october["NEW SCORPIO N"]["line"] == "SCORPIO-N"
    assert october["NEW SCORPIO N"]["tiers"] == {"BASE": "0.00", "WITH_INSURANCE": "0.00", "WITH_EW_INSURANCE": "5000.00"}
    # Not in the October grid: September's line (product owner, 2026-11-02).
    assert september["XUV400"]["line"] == "XUV400 EV"
    assert october["XUV400"]["line"] == "XUV400 EV" and october["XUV400"]["fromPreviousGrid"]
    assert september["BOLERO NEO PLUS"]["line"] == "BOLERO NEO" and october["BOLERO NEO PLUS"]["line"] == "BOLERO NEO"

    (done,) = run_master_reload(engine, f"{tag}-grids-commit", tenant_ids=[tenant_id])
    assert done["status"] == "COMMITTED", [c for c in done.get("checks", []) if not c["ok"]] or done.get("error")
    with engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        starts = conn.execute(text("SELECT effective_from FROM auditcore.dealer_discount_grid_versions "
                                   "WHERE tenant_id = :t ORDER BY effective_from"), {"t": tenant_id}).scalars().all()
        schemes = conn.execute(text("SELECT count(*) FROM auditcore.discount_scheme_versions WHERE tenant_id = :t"),
                               {"t": tenant_id}).scalar_one()
        model_id = conn.execute(text(
            "SELECT model_id FROM auditcore.product_models pm JOIN auditcore.projects p ON p.oem_id = pm.oem_id "
            "WHERE p.tenant_id = :t AND pm.model_name = 'NEW SCORPIO N'"), {"t": tenant_id}).scalar_one()
        line = grid_row_for_model(conn, tenant_id=tenant_id, model_id=model_id, effective_on=date(2026, 9, 20))
    assert starts == [date(2026, 9, 1), date(2026, 10, 1)]
    assert schemes == 0  # the bulletins are not touched
    assert line["model_alias"] == "SCORPIO N New" and line["in_scope"]


def test_october_gets_septembers_price_for_the_variants_it_no_longer_lists(tenant) -> None:
    """2026-11-01, product owner: "the model which are not available in Oct,
    for them pls get the price of September"; "old scorpio to be priced at sep
    price". Since the standing rule of 2 Nov the ingest itself keeps them: the
    3 Oct book holds every October row plus September's rows for the SKUs
    October does not print, marked carried, and the "-octcarry" job that did
    it for the live book has nothing left to do. October's words still name
    what October sells: "SCORPIO N Z8 S D AT ... - N" is the new Scorpio N at
    October's price; only an old-only variant (ADAS) reaches the old series,
    at September's price."""
    from audit_core.oem_master_reload import complete_october_tenant
    from audit_core.oem_price_masters import _models_in_book, find_book_sku

    engine, tenant_id = tenant
    _with_mahindra_aliases(engine, tenant_id)
    tag = f"test-{uuid4().hex[:6]}"
    assert run_master_reload(engine, f"{tag}-commit", tenant_ids=[tenant_id])[0]["status"] == "COMMITTED"
    assert _versions(engine, tenant_id) == 5
    on = date(2026, 10, 20)
    with engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        october = find_effective_price_plan(conn, tenant_id=tenant_id, effective_on=on)["price_list_version_id"]
        # The five re-load files only (no live 19 Sep Veero LNT sheet): the 24 old
        # Scorpio N, BE 6 One x2, BE 6 SPORTEQ THREE x2 and Veero 1.5XXL CBC V2.
        models = dict(conn.execute(text(
            "SELECT pm.model_name, count(DISTINCT s.product_sku_id) FROM auditcore.price_list_items i "
            "JOIN auditcore.product_skus s ON s.product_sku_id = i.product_sku_id "
            "JOIN auditcore.product_models pm ON pm.model_id = s.model_id "
            "WHERE i.tenant_id = :t AND i.price_list_version_id = :v AND i.metadata ? 'carriedReason' "
            "GROUP BY pm.model_name"), {"t": tenant_id, "v": october}).all())
        new_car = find_book_sku(conn, tenant_id=tenant_id, model_text="SCORPIO N",
                                variant_text="Z8 S D AT 2WD 7 STR BS6.2 - N", effective_on=on)
        old_car = find_book_sku(conn, tenant_id=tenant_id, model_text="SCORPIO N",
                                variant_text="Z8 L D AT 2WD 7 STR BS6.2 - N - ADAS", effective_on=on)
        veero = find_book_sku(conn, tenant_id=tenant_id, model_text="VEERO", variant_text="1.5XXL CBC V2",
                              effective_on=on)
        on_sale = conn.execute(text(
            "SELECT pm.model_name FROM auditcore.product_models pm WHERE pm.model_id = ANY(:m)"),
            {"m": list(_models_in_book(conn, tenant_id=tenant_id, effective_on=on))}).scalars().all()
        # The 7 Sep EV sheet's version carries the rest of the book
        # ("carriedForwardFrom"): those rows are on sale, every model of it.
        book_7_sep = conn.execute(text(
            "SELECT DISTINCT s.model_id FROM auditcore.price_list_items i JOIN auditcore.product_skus s "
            "ON s.product_sku_id = i.product_sku_id WHERE i.tenant_id = :t AND i.price_list_version_id = ("
            "SELECT price_list_version_id FROM auditcore.price_list_versions WHERE tenant_id = :t "
            "AND effective_from = '2026-09-07' ORDER BY version_no DESC LIMIT 1)"), {"t": tenant_id}).scalars().all()
        sheet_carried = conn.execute(text(
            "SELECT count(*) FROM auditcore.price_list_items i JOIN auditcore.price_list_versions v "
            "ON v.price_list_version_id = i.price_list_version_id WHERE i.tenant_id = :t "
            "AND v.effective_from = '2026-09-07' AND i.metadata ? 'carriedForwardFrom'"), {"t": tenant_id}).scalar_one()
        on_sale_7_sep = _models_in_book(conn, tenant_id=tenant_id, effective_on=date(2026, 9, 7))
        z8l = find_book_sku(conn, tenant_id=tenant_id, model_text="NEW SCORPIO N",
                            variant_text="Z8 L D AT 2WD 7 STR BS6.2 - Refresh", effective_on=date(2026, 9, 7))
    assert models == {"SCORPIO N": 24, "BE 6": 2, "BE6 SPORTEQ": 2, "VEERO": 1}
    assert new_car["sku"]["model_name"] == "NEW SCORPIO N"
    assert old_car["sku"]["model_name"] == "SCORPIO N" and old_car["sku"]["ex_showroom"] == Decimal("2276499.58")
    assert veero["sku"] and veero["sku"]["model_name"] == "VEERO"
    assert "NEW SCORPIO N" in on_sale and "SCORPIO N" not in on_sale  # the old series is priced, not on sale
    assert sheet_carried > 0 and on_sale_7_sep == set(book_7_sep)
    assert z8l["sku"] and z8l["sku"]["model_name"] == "NEW SCORPIO N"
    # Nothing left to carry: the October job publishes nothing.
    with engine.connect() as connection, connection.begin():
        again = complete_october_tenant(connection, tenant_id=tenant_id, tag=f"{tag}-octcarry", store=False)
    assert again["passed"] and again["carried"] == []
    assert _versions(engine, tenant_id) == 5


def test_a_carried_row_answers_only_when_the_words_fit_nothing_on_sale() -> None:
    """The resolver (2026-11-01): October prints the new Scorpio N with the old
    series' names. With the old series carried, every October spelling names
    what it named before -- the new car, also when the words add "ADAS" (the
    new Z8 L has it too: an old-stock car is set by the PC, and its price
    mismatch asks for it) -- and only words that fit no car on sale (the old
    Z8 G AT) name a carried one."""
    from audit_core.oem_price_masters import _SUCCESSOR_IDENTITY, price_list_model_key
    from audit_core.uc03_sku_words import identify

    def row(model, variant, carried=False):
        return {"product_sku_id": f"{model}::{variant}", "sku_code": f"{model}::{variant}", "model_name": model,
                "variant_name": variant, "colour_name": None, "fuel_powertrain": "DIESEL", "transmission": None,
                "drive": None, "seater": None, "trim": None, "category": "PV", "segment_code": "PASSENGER_VEHICLE",
                "carried": carried}

    book = [row("NEW SCORPIO N", "Z8 S D AT 2WD 7 STR BS6.2 - Refresh"),
            row("NEW SCORPIO N", "Z8 L D AT 2WD 7 STR BS6.2 - Refresh"),
            row("SCORPIO N", "Z8 S D AT 2WD 7 STR BS6.2 - N", carried=True),
            row("SCORPIO N", "Z8 L D AT 2WD 7 STR BS6.2 - N - ADAS", carried=True),
            {**row("SCORPIO N", "Z8 G AT 2WD 7 STR BS6.2 - N", carried=True), "fuel_powertrain": "PETROL"}]

    def named(model, variant, rows=book):
        result = identify(rows=rows, model_text=model, variant_text=variant, identity=price_list_model_key,
                          successors=dict(_SUCCESSOR_IDENTITY))
        return result.status, (result.row or {}).get("sku_code")

    for model in ("SCORPIO N", "SCORPIO-N"):
        assert named(model, "Z8 S D AT 2WD 7 STR BS6.2 - N") == (
            "IDENTIFIED", "NEW SCORPIO N::Z8 S D AT 2WD 7 STR BS6.2 - Refresh")
        assert named(model, "Z8 S D AT 2WD 7 STR BS6.2 - N") == named(model, "Z8 S D AT 2WD 7 STR BS6.2 - N",
                                                                     [r for r in book if not r["carried"]])
    on_sale = [r for r in book if not r["carried"]]
    adas = "Z8 L D AT 2WD 7 STR BS6.2 - N - ADAS"
    assert named("SCORPIO N", adas) == named("SCORPIO N", adas, on_sale)
    assert named("SCORPIO N", "Z8 G AT 2WD 7 STR BS6.2 - N", on_sale)[0] != "IDENTIFIED"
    assert named("SCORPIO N", "Z8 G AT 2WD 7 STR BS6.2 - N") == ("IDENTIFIED", "SCORPIO N::Z8 G AT 2WD 7 STR BS6.2 - N")
    # Live trial, 1 Nov: "VEERO 1.6 XL HD V2" names no October Veero, and never
    # the carried 1.6XL SD V2 - LNT (HD is not SD): the words are read against
    # the whole book, not the carried rows alone.
    veero = [row("VEERO", v) for v in ("1.6XL SD V2", "1.6XXL HD V2", "1.6XXL HD V2 - LNT", "1.5XXL HD V2",
                                        "1.5XL CBC V2", "1.5XXL CBC V2 - LNT")]
    veero += [row("VEERO", "1.6XL SD V2 - LNT", carried=True), row("VEERO", "1.5XXL CBC V2", carried=True)]
    assert named("VEERO", "1.6 XL HD V2", veero)[0] != "IDENTIFIED"
    assert named("VEERO", "1.6XL SD V2 LNT", veero) == ("IDENTIFIED", "VEERO::1.6XL SD V2 - LNT")


def test_scorpio_n_words_name_the_new_car_when_the_list_also_prints_an_old_series_row() -> None:
    """Product owner, 5 Nov 2026: the old-series row November prints is loaded
    as printed, under the old model's own SKU; "SCORPIO N" is not mapped to
    the old model. Booking forms write the new car as "SCORPIO N", "SCORPIO-N"
    and "SCORPION", so those words name the new Scorpio N whenever the book
    prices it, and the old series only when the variant fits no new car."""
    from audit_core.oem_price_masters import _SUCCESSOR_IDENTITY, price_list_model_key
    from audit_core.uc03_sku_words import identify

    def row(model, variant, carried=False, fuel="DIESEL"):
        return {"product_sku_id": f"{model}::{variant}", "sku_code": f"{model}::{variant}", "model_name": model,
                "variant_name": variant, "colour_name": None, "fuel_powertrain": fuel, "transmission": None,
                "drive": None, "seater": None, "trim": None, "category": "PV", "segment_code": "PASSENGER_VEHICLE",
                "carried": carried}

    november = [row("NEW SCORPIO N", "Z8 S D AT 2WD 7 STR BS6.2 - Refresh"),
                row("NEW SCORPIO N", "Z8T D MT 4WD 7 STR BS6.2 - Refresh"),
                row("SCORPIO N", "Z8 L D AT 2WD 7 STR BS6.2 - N - ADAS"),  # printed: the "SCORPIO N D old" tab
                row("SCORPIO N", "Z8 S D AT 2WD 7 STR BS6.2 - N", carried=True),
                row("SCORPIO N", "Z8 G AT 2WD 7 STR BS6.2 - N", carried=True, fuel="PETROL")]

    def named(model, variant):
        result = identify(rows=november, model_text=model, variant_text=variant, identity=price_list_model_key,
                          successors=dict(_SUCCESSOR_IDENTITY))
        return result.status, (result.row or {}).get("sku_code")

    for model in ("SCORPIO N", "SCORPIO-N", "SCORPION"):
        assert named(model, "Z8 S D AT 2WD 7 STR") == ("IDENTIFIED", "NEW SCORPIO N::Z8 S D AT 2WD 7 STR BS6.2 - Refresh")
        assert named(model, "Z8T D MT 4WD") == ("IDENTIFIED", "NEW SCORPIO N::Z8T D MT 4WD 7 STR BS6.2 - Refresh")
    # words no new car fits keep the old model's own SKUs
    assert named("SCORPIO N", "Z8 G AT 2WD 7 STR BS6.2 - N") == ("IDENTIFIED", "SCORPIO N::Z8 G AT 2WD 7 STR BS6.2 - N")


# ── a month's masters: November 2026 (a "-month" tag) ────────────────────────
def _month_history(engine, tenant_id) -> str:
    _with_mahindra_aliases(engine, tenant_id)
    tag = f"test-{uuid4().hex[:6]}"
    # The October book's 29 carried SKUs come with its ingest (standing rule of 2 Nov 2026).
    for suffix in ("-commit", "-grids-commit"):
        (result,) = run_master_reload(engine, f"{tag}{suffix}", tenant_ids=[tenant_id])
        assert result["status"] == "COMMITTED", [c for c in result.get("checks", []) if not c["ok"]] or result
    return tag


def test_november_loads_on_4_nov_keeps_what_it_does_not_print_and_takes_the_new_grid(tenant) -> None:
    """Product owner, 5 Nov 2026: the new price list and discount grid from
    4 Nov. What November does not print keeps October's figure, not on sale
    (standing rule, 2 Nov); the one old-series Scorpio N row November prints
    is loaded as printed under the old model's own SKU, and "SCORPIO N"
    still names the new car; the grid's new spellings all name a model, and XUV400 / the old
    Scorpio N take the line their last grid gave them."""
    from audit_core.oem_price_masters import (
        _models_in_book,
        find_book_sku,
        grid_row_for_model,
    )

    engine, tenant_id = tenant
    tag = _month_history(engine, tenant_id)
    before = _versions(engine, tenant_id)

    (dry,) = run_master_reload(engine, f"{tag}-month", tenant_ids=[tenant_id])
    assert dry["status"] == "DRY_RUN_PASSED", [c for c in dry.get("checks", []) if not c["ok"]] or dry.get("error")
    assert _versions(engine, tenant_id) == before  # a dry run leaves nothing
    # October's 29 carried rows less the old-series Z8 L D AT 2WD 7 STR ADAS November prints.
    assert dry["carriedNotOnSale"] == 28

    (done,) = run_master_reload(engine, f"{tag}-month-commit", tenant_ids=[tenant_id])
    assert done["status"] == "COMMITTED", [c for c in done.get("checks", []) if not c["ok"]] or done.get("error")
    assert done["reprice"]["from"] == "2026-11-04" and done["reprice"]["failed"] == []
    assert _versions(engine, tenant_id) == before + 1
    on = date(2026, 11, 20)
    with engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        uploads = conn.execute(text(
            "SELECT master_kind, effective_from, status FROM auditcore.oem_master_uploads "
            "WHERE tenant_id = :t AND effective_from = '2026-11-04' ORDER BY master_kind"), {"t": tenant_id}).all()
        old = conn.execute(text(
            "SELECT i.metadata FROM auditcore.price_list_items i JOIN auditcore.product_skus s "
            "ON s.product_sku_id = i.product_sku_id JOIN auditcore.product_models pm ON pm.model_id = s.model_id "
            "WHERE i.price_list_version_id = CAST(:v AS uuid) AND pm.model_name = 'SCORPIO N' "
            "AND i.component_key = 'EX_SHOWROOM' AND i.metadata -> 'printedAs' ->> 'variant' = "
            "'Z8 L D AT 2WD 7 STR BS6.2 - N - ADAS'"), {"v": done["priceListVersionId"]}).scalar_one()
        new_car = find_book_sku(conn, tenant_id=tenant_id, model_text="SCORPIO N",
                                variant_text="Z8 S D AT 2WD 7 STR BS6.2 - Refresh", effective_on=on)
        on_sale = set(conn.execute(text("SELECT model_name FROM auditcore.product_models WHERE model_id = ANY(:m)"),
                                   {"m": list(_models_in_book(conn, tenant_id=tenant_id, effective_on=on))}).scalars())
        thar = conn.execute(text(
            "SELECT pm.model_id FROM auditcore.product_models pm JOIN auditcore.projects p ON p.oem_id = pm.oem_id "
            "WHERE p.tenant_id = :t AND pm.model_name = 'NEW THAR 2WD & 4WD'"), {"t": tenant_id}).scalar_one()
        thar_nov = grid_row_for_model(conn, tenant_id=tenant_id, model_id=thar, effective_on=on)
        thar_oct = grid_row_for_model(conn, tenant_id=tenant_id, model_id=thar, effective_on=date(2026, 11, 3))
    assert [tuple(u) for u in uploads] == [("DISCOUNT_GRID", date(2026, 11, 4), "PUBLISHED"),
                                           ("PRICE_LIST", date(2026, 11, 4), "PUBLISHED")]
    assert "carriedReason" not in old  # loaded as printed
    assert new_car["sku"]["model_name"] == "NEW SCORPIO N" and new_car["sku"]["ex_showroom"] == Decimal("1998996.00")
    assert {"NEW SCORPIO N", "SCORPIO N"} <= on_sale  # the old-series row is on the list
    assert thar_nov["model_alias"] == "Thar OG" and thar_oct["model_alias"] == "Thar"
    # once per tag
    assert run_master_reload(engine, f"{tag}-month-commit", tenant_ids=[tenant_id])[0]["status"] == "ALREADY_DONE"


def test_service_audit_projects_are_left_out_of_the_sales_master_jobs(tenant) -> None:
    """Product owner 2026-11-05: a service audit Project has no sales price book."""
    engine, tenant_id = tenant
    with engine.begin() as conn:
        conn.execute(text("UPDATE auditcore.oems SET oem_code = 'MAHINDRA' WHERE oem_id = "
                          "(SELECT oem_id FROM auditcore.projects WHERE tenant_id = :t) AND NOT EXISTS "
                          "(SELECT 1 FROM auditcore.oems WHERE oem_code = 'MAHINDRA')"), {"t": tenant_id})
        conn.execute(text("UPDATE auditcore.projects SET project_status = 'ACTIVE', oem_id = "
                          "(SELECT oem_id FROM auditcore.oems WHERE oem_code = 'MAHINDRA') WHERE tenant_id = :t"),
                     {"t": tenant_id})
    assert tenant_id in oem_master_reload.mahindra_tenants(engine)
    with engine.begin() as conn:
        conn.execute(text("UPDATE auditcore.projects SET audit_type = 'SERVICE' WHERE tenant_id = :t"),
                     {"t": tenant_id})
    assert tenant_id not in oem_master_reload.mahindra_tenants(engine)


def test_the_deal_check_after_a_reload_is_asked_for_through_the_work_queue() -> None:
    """Until 24 Nov 2026 the reload ran the deal check itself, one booking after
    another: close to two hours on the live Project, and ended part way by any
    worker restart (5 Nov, twice on 23 Nov). It now asks for each booking priced
    from the reload's first date to be checked again, forced, as RULES_RERUN does."""
    from conftest import delete_tenant_data
    from p2_support import create_p2_journey, database_engine

    from audit_core.db import set_tenant_context

    engine = database_engine()
    created = create_p2_journey(engine, prefix="mrq")
    try:
        with engine.begin() as c:
            set_tenant_context(c, created.tenant_id)
            c.execute(text("INSERT INTO auditcore.bookings (tenant_id, journey_id, booking_date) "
                           "VALUES (:t, :j, '2026-09-10') ON CONFLICT (tenant_id, journey_id) "
                           "DO UPDATE SET booking_date = EXCLUDED.booking_date"),
                      {"t": created.tenant_id, "j": created.journey_id})
        tag = f"{created.tenant_id}:bulletin-consumerreread-commit"

        # priced before the reload's first date: its offers did not move
        none = oem_master_reload.reprice_deals(engine, tenant_id=created.tenant_id, start=date(2026, 9, 11), tag=tag)
        assert none == {"from": "2026-09-11", "journeys": 0, "queued": 0, "units": 0, "failed": []}

        asked = oem_master_reload.reprice_deals(engine, tenant_id=created.tenant_id, start=date(2026, 9, 3), tag=tag)
        assert asked == {"from": "2026-09-03", "journeys": 1, "queued": 1, "units": 1, "failed": []}
        with engine.begin() as c:
            set_tenant_context(c, created.tenant_id)
            work = c.execute(text(
                "SELECT work_key, payload, correlation_id FROM auditcore.p2_work_queue "
                "WHERE tenant_id=:t AND journey_id=:j AND work_type='CONTROL_EVALUATE'"),
                {"t": created.tenant_id, "j": created.journey_id}).mappings().all()
        assert [w["work_key"] for w in work] == [f"unit:{created.journey_id}:NATIVE:BOOKING"]
        assert work[0]["payload"]["force"] is True
        assert "masters:bulletin-consumerreread-commit" in work[0]["correlation_id"]
    finally:
        delete_tenant_data(engine, created.tenant_id)
        engine.dispose()


def test_a_reprice_tag_runs_only_the_deal_check_again_and_once(tenant, monkeypatch) -> None:
    """For a reload whose reprice a worker restart cut short (5 Nov 2026)."""
    engine, tenant_id = tenant
    calls: list[tuple[str, date]] = []

    def fake_reprice(engine_, *, tenant_id, start, tag):
        calls.append((tenant_id, start))
        return {"from": str(start), "journeys": 0, "entitlementsChanged": 0, "failed": [], "changed": []}

    monkeypatch.setattr(oem_master_reload, "reprice_deals", fake_reprice)
    tag = f"test-{uuid4().hex[:6]}-reprice"
    (dry,) = run_master_reload(engine, tag, tenant_ids=[tenant_id])
    assert dry["status"] == "DRY_RUN_PASSED" and calls == []
    (done,) = run_master_reload(engine, f"{tag}-commit", tenant_ids=[tenant_id])
    assert done["status"] == "COMMITTED"
    assert calls == [(tenant_id, oem_master_reload.REPRICE_FROM)]
    assert _versions(engine, tenant_id) == 0  # no master was loaded
    assert run_master_reload(engine, f"{tag}-commit", tenant_ids=[tenant_id])[0]["status"] == "ALREADY_DONE"
    assert len(calls) == 1


def test_september_and_october_consumer_bulletins_are_read_again_without_touching_november(
        tenant, monkeypatch) -> None:
    """Product owner, 23 Nov 2026 ("fix what can be fixed" from the bulletins).
    September and October were loaded before a cell like "MAXX HD 1.7 LX &
    CBC" was read as its two variants: the plain LX the bulletin names had
    no offer. Read again, it gains the bulletin's figure on a date of each
    month; nothing loses an offer or changes, and November's stand as loaded."""
    from audit_core import oem_master_parsers

    engine, tenant_id = tenant
    tag = _month_history(engine, tenant_id)

    # As the first load read them: "MAXX HD 1.7 LX & CBC" without the plain LX.
    read = oem_master_parsers.parse_master

    def first_reader(kind, content, **kwargs):
        parsed = read(kind, content, **kwargs)
        for row in parsed.discount_rows:
            row.variant_texts = [v for v in row.variant_texts if v != "MAXX HD 1.7 LX"]
        return parsed

    monkeypatch.setattr(oem_master_parsers, "parse_master", first_reader)
    (result,) = run_master_reload(engine, f"{tag}-schemes-commit", tenant_ids=[tenant_id])
    assert result["status"] == "COMMITTED", [c for c in result.get("checks", []) if not c["ok"]] or result
    monkeypatch.undo()
    for suffix in ("-month-commit", "-novconsumer-commit"):
        (result,) = run_master_reload(engine, f"{tag}{suffix}", tenant_ids=[tenant_id])
        assert result["status"] == "COMMITTED", [c for c in result.get("checks", []) if not c["ok"]] or result
    with engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        assert ("MAXX HD", "MAXX HD 1.7 LX BS6.2") not in oem_master_reload._consumer_offers(
            conn, tenant_id, date(2026, 10, 15))

    (dry,) = run_master_reload(engine, f"{tag}-consumerreread", tenant_ids=[tenant_id])
    assert dry["status"] == "DRY_RUN_PASSED", [c for c in dry.get("checks", []) if not c["ok"]] or dry.get("error")
    for on, cash in (("2026-09-15", 25000), ("2026-10-15", 22000), ("2026-11-02", 22000)):
        changes = dry["offerChanges"][on]
        assert changes["gained"] == [
            f"MAXX HD / MAXX HD 1.7 LX BS6.2: ACCESSORIES_KIT 5000, CASH_DISCOUNT {cash}"], (on, changes)
        assert changes["lost"] == [] and changes["changed"] == []
    # September's bulletin stands for 1-2 October (product owner, 23 Nov 2026): nothing answered there before.
    october_first = dry["offerChanges"]["2026-10-01"]
    assert "MAXX CITY / MAXX CITY 1.3 LX BS6.2: ACCESSORIES_KIT 5000, CASH_DISCOUNT 25000" in october_first["gained"]
    assert october_first["lost"] == [] and october_first["changed"] == []
    assert not any(dry["offerChanges"]["2026-11-10"].values())  # November read again: the same offers
    # each bulletin on its own date (and on any later date a version was loaded on), to the eve of the next
    assert {(u["effectiveFrom"], u["effectiveTo"]) for u in dry["uploads"]
            if u["effectiveFrom"] in (date(2026, 9, 3), date(2026, 10, 3), date(2026, 11, 4))} == {
        (date(2026, 9, 3), date(2026, 10, 2)), (date(2026, 10, 3), date(2026, 11, 3)),
        (date(2026, 11, 4), date(2026, 11, 30))}

    (done,) = run_master_reload(engine, f"{tag}-consumerreread-commit", tenant_ids=[tenant_id])
    assert done["status"] == "COMMITTED", [c for c in done.get("checks", []) if not c["ok"]] or done.get("error")
    assert done["reprice"]["from"] == "2026-09-03" and done["reprice"]["failed"] == []
    with engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        october = oem_master_reload._consumer_offers(conn, tenant_id, date(2026, 10, 15))
        november = oem_master_reload._consumer_offers(conn, tenant_id, date(2026, 11, 10))
        second_october = oem_master_reload._consumer_offers(conn, tenant_id, date(2026, 10, 2))
    assert october[("MAXX HD", "MAXX HD 1.7 LX BS6.2")] == {"ACCESSORIES_KIT": "5000", "CASH_DISCOUNT": "22000"}
    assert october[("MAXX HD", "MAXX HD 1.7 LX CBC BS6.2")] == {"ACCESSORIES_KIT": "5000", "CASH_DISCOUNT": "22000"}
    assert november[("MAXX HD", "MAXX HD 1.7 LX BS6.2")] == {"ACCESSORIES_KIT": "5000", "CASH_DISCOUNT": "22000"}
    assert second_october[("MAXX HD", "MAXX HD 1.7 LX BS6.2")] == {"ACCESSORIES_KIT": "5000", "CASH_DISCOUNT": "25000"}
    # the wording rules of 23 Nov: a Veero trim names every body; November prints "V4/V6 LNT"
    assert october[("VEERO", "1.6XXL HD V2 - LNT")] == {"ACCESSORIES_KIT": "5000", "CASH_DISCOUNT": "45000"}
    assert november[("VEERO", "1.6XXL SD V6 - LNT")] == {"ACCESSORIES_KIT": "5000", "CASH_DISCOUNT": "30000"}
    assert ("VEERO", "1.6XXL SD V6") not in november
    # read a second time, nothing more to gain
    (again,) = run_master_reload(engine, f"{tag}-b-consumerreread", tenant_ids=[tenant_id])
    assert again["status"] == "DRY_RUN_PASSED", [c for c in again.get("checks", []) if not c["ok"]]
    assert all(not any(v.values()) for v in again["offerChanges"].values())


def test_a_veero_trim_names_every_body_and_maxx_hd_2_0_sx_is_the_sxi_ac() -> None:
    """Product owner, 23 Nov 2026, on the consumer bulletins' wording. Used
    only when the name matches no price-list name; a wording the rules do not
    cover ("V2 CNG", "MAXX HD 1.7 VXi" beside the list's "VXi AC") names
    nothing."""
    from uuid import UUID

    from audit_core.oem_price_masters import _match_variants

    names = ["1.6XXL HD V2 - LNT", "1.5XXL SD V2", "1.6XXL SD V4", "1.6XXL SD V4 - LNT", "1.6XXL SD V6 - LNT",
             "MAXX HD 2.0L SXi AC - BS6.2", "MAXX HD 2.0L SXi CBC AC - BS6.2", "MAXX HD 2.0L VXi AC - BS6.2",
             "MAXX HD 1.7 VXi AC - BS6.2"]
    pool = [(name, UUID(int=i)) for i, name in enumerate(names)]

    def named(text_: str) -> list[str]:
        ((_, ids),) = _match_variants([text_], pool)
        return sorted(names[i.int] for i in ids)

    assert named("V2") == ["1.5XXL SD V2", "1.6XXL HD V2 - LNT"]
    assert named("V4") == ["1.6XXL SD V4", "1.6XXL SD V4 - LNT"]
    assert named("V4 LNT") == ["1.6XXL SD V4 - LNT"]
    assert named("V6 LNT") == ["1.6XXL SD V6 - LNT"]
    assert named("V2 CNG") == []
    assert named("MAXX HD 2.0 SX") == ["MAXX HD 2.0L SXi AC - BS6.2"]
    assert named("MAXX HD 2.0 SX CBC") == ["MAXX HD 2.0L SXi CBC AC - BS6.2"]
    assert named("MAXX HD 2.0L Vxi AC") == ["MAXX HD 2.0L VXi AC - BS6.2"]  # word for word, as before
    assert named("MAXX HD 2.0L Mxi") == []
    assert named("MAXX HD 1.7 VXi BS6.2") == []  # not the VXi AC


def find_book_sku_for(conn, tenant_id, model, variant, on):
    from audit_core.oem_price_masters import find_book_sku

    return find_book_sku(conn, tenant_id=tenant_id, model_text=model, variant_text=variant, effective_on=on)


def test_december_grid_and_bulletin_stand_on_their_own_and_the_rest_continues(tenant) -> None:
    """Product owner, 1 Dec 2026: "This is consumer and dealer grid for Dec..
    whatever not provided will continue from previous.. but Dealer discount
    grid and consumer will be valid only as per above". From 1 Dec the grid
    answers only with its own lines (XUV400 and the old Scorpio N, which
    November gave an earlier grid's line, have none), the consumer offers are
    December's bulletin alone, and the price book, exchange / scrappage /
    welcome and corporate masters standing on 30 Nov answer in December as
    they stood."""
    from audit_core.oem_price_masters import grid_row_for_model

    engine, tenant_id = tenant
    tag = _month_history(engine, tenant_id)
    for suffix in ("-schemes-commit", "-month-commit", "-novconsumer-commit", "-consumerreread-commit"):
        (result,) = run_master_reload(engine, f"{tag}{suffix}", tenant_ids=[tenant_id])
        assert result["status"] == "COMMITTED", [c for c in result.get("checks", []) if not c["ok"]] or result

    def standing(on):
        with engine.begin() as conn:
            conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
            return (oem_master_reload._offers_of(conn, tenant_id, on, ("CONSUMER",)),
                    oem_master_reload._offers_of(conn, tenant_id, on, oem_master_reload.DEC_CONTINUED_CATEGORIES))

    eve_consumer, eve_continued = standing(date(2026, 11, 30))
    (dry,) = run_master_reload(engine, f"{tag}-december", tenant_ids=[tenant_id])
    assert dry["status"] == "DRY_RUN_PASSED", [c for c in dry.get("checks", []) if not c["ok"]] or dry.get("error")
    assert standing(date(2026, 12, 10)) == ({}, {})  # a dry run leaves nothing
    assert set(dry["modelsWithoutGridLine"]) == {"XUV400", "SCORPIO N", "PICK UP"}  # PICK UP: per variant group
    assert dry["consumerChanges"]["lost"] == []

    (done,) = run_master_reload(engine, f"{tag}-december-commit", tenant_ids=[tenant_id])
    assert done["status"] == "COMMITTED", [c for c in done.get("checks", []) if not c["ok"]] or done.get("error")
    assert done["reprice"]["from"] == "2026-12-01" and done["reprice"]["failed"] == []
    price = next(u for u in done["uploads"] if u["kind"] == "PRICE_LIST")
    assert price["effectiveFrom"] == date(2026, 12, 1)
    with engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        cng = find_book_sku_for(conn, tenant_id, "XUV 3XO", "AX5 PM CNG MT", date(2026, 12, 10))
        cng_nov = find_book_sku_for(conn, tenant_id, "XUV 3XO", "AX5 PM CNG MT", date(2026, 11, 20))
    assert cng["sku"]["ex_showroom"] == Decimal("1119001.05") and cng_nov["sku"] is None
    (again,) = run_master_reload(engine, f"{tag}-december-commit", tenant_ids=[tenant_id])
    assert again["status"] == "ALREADY_DONE"
    # under another tag: December is not loaded a second time
    (other,) = run_master_reload(engine, f"{tag}-b-december-commit", tenant_ids=[tenant_id])
    assert other["status"] == "COMMITTED" and other["alreadyLoadedBy"] == f"{tag}-december-commit"
    assert "reprice" not in other

    assert standing(date(2026, 11, 30)) == (eve_consumer, eve_continued)  # the eve as it was
    december_consumer, december_continued = standing(date(2026, 12, 31))
    assert december_continued == eve_continued
    assert all(code.startswith("MAH_CONSUMER") for code, _, _ in december_consumer)
    assert standing(date(2027, 1, 1)) == ({}, {})  # the month's masters end with it

    with engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})

        def line(model, on, variant=None):
            model_id = conn.execute(text(
                "SELECT pm.model_id FROM auditcore.product_models pm JOIN auditcore.projects p ON p.oem_id = pm.oem_id "
                "WHERE p.tenant_id = :t AND pm.model_name = :m"), {"t": tenant_id, "m": model}).scalar_one()
            return grid_row_for_model(conn, tenant_id=tenant_id, model_id=model_id, effective_on=on,
                                      variant_name=variant)

        # November: XUV400 takes September's line; December: none
        assert line("XUV400", date(2026, 11, 20))["carriedFromPreviousGrid"] is True
        assert line("XUV400", date(2026, 12, 10)) is None
        assert line("SCORPIO N", date(2026, 12, 10)) is None
        classic = line("SCORPIO CLASSIC", date(2026, 12, 10))
        assert classic["raw"]["tiers"] == {
            "BASE": "5000.00", "WITH_INSURANCE": "7000.00", "WITH_EW_INSURANCE": "10000.00"}
        assert line("SCORPIO CLASSIC", date(2026, 11, 30))["raw"]["tiers"] == {
            "BASE": "5000.00", "WITH_INSURANCE": "5000.00", "WITH_EW_INSURANCE": "7000.00"}
        # a later grid that carries walks back no further than December's
        (version_no,) = conn.execute(text(
            "SELECT max(version_no) + 1 FROM auditcore.dealer_discount_grid_versions WHERE tenant_id = :t"),
            {"t": tenant_id}).one()
        conn.execute(text(
            "INSERT INTO auditcore.dealer_discount_grid_versions (tenant_id, version_no, effective_from) "
            "VALUES (:t, :n, '2027-01-01')"), {"t": tenant_id, "n": version_no})
        assert line("XUV400", date(2027, 1, 10)) is None
        assert line("SCORPIO CLASSIC", date(2027, 1, 10))["carriedFromPreviousGrid"] is True


def test_decembers_bulletin_read_again_gives_both_n10_trims_their_offer(tenant) -> None:
    """Product owner, 2 Dec 2026: "N10 R and N10 OPT should be new models" -- the
    bulletin's Bolero Neo "N10 Refresh" offer is both Refresh N10 trims. Live loaded
    December before the rule (N10 without an offer); "-decconsumer" reads it again and
    nothing else moves."""
    engine, tenant_id = tenant
    tag = _month_history(engine, tenant_id)
    for suffix in ("-schemes-commit", "-month-commit", "-novconsumer-commit", "-december-commit"):
        (result,) = run_master_reload(engine, f"{tag}{suffix}", tenant_ids=[tenant_id])
        assert result["status"] == "COMMITTED", [c for c in result.get("checks", []) if not c["ok"]] or result
    (done,) = run_master_reload(engine, f"{tag}-decconsumer-commit", tenant_ids=[tenant_id])
    assert done["status"] == "COMMITTED", [c for c in done.get("checks", []) if not c["ok"]] or done.get("error")
    assert done["reprice"]["from"] == "2026-12-01"
    assert done["consumerChanges"]["lost"] == [] and done["consumerChanges"]["changed"] == []


def test_a_note_missing_its_opening_bracket_and_decembers_bulletin_wording() -> None:
    """December 2026's bulletin prints "Thar\\nDiscontinue Models)" (no "("),
    "N4/N8/N10/N11 Refresh" and the Veero "V4/V6 & LNT", "1.5 & 1.6 V2 & LNT"."""
    from uuid import UUID

    from audit_core.oem_master_parsers import close_open_note, parse_model_qualifiers
    from audit_core.oem_price_masters import _match_variants

    assert close_open_note("Thar Discontinue Models)") == "Thar (Discontinue Models)"
    assert close_open_note("XUV 3XO (Excluding EDGE & REVX M(O) PM AT )") == "XUV 3XO (Excluding EDGE & REVX M(O) PM AT )"
    assert close_open_note("REVX M(O)") == "REVX M(O)"
    assert close_open_note("Foo)") == "Foo)"  # no note word: left as written
    assert parse_model_qualifiers("Thar Discontinue Models)")[0].strip() == "Thar"

    names = ["1.5XL CBC V2", "1.5XL SD V2 - LNT", "1.5XXL SD V4", "1.5XXL SD V4 - LNT", "1.6XXL SD V6 - LNT",
             "1.6XXL SD V6", "1.6XL SD V2", "N4 BS6.2 - Refresh (Private)", "N4 BS6.2 - Refresh (Commercial)",
             "N10 BS6.2 - R - Refresh (Private)", "N10 OPT BS6.2 - Refresh (Private)"]
    pool = [(name, UUID(int=i)) for i, name in enumerate(names)]

    def named(text_: str) -> list[str]:
        ((_, ids),) = _match_variants([text_], pool)
        return sorted(names[i.int] for i in ids)

    assert named("V4 & LNT") == ["1.5XXL SD V4", "1.5XXL SD V4 - LNT"]
    assert named("V6 & LNT") == ["1.6XXL SD V6", "1.6XXL SD V6 - LNT"]
    assert named("V4 LNT") == ["1.5XXL SD V4 - LNT"]  # November's wording: the LNT ones only
    assert named("1.5 & 1.6 V2 & LNT") == ["1.5XL CBC V2", "1.5XL SD V2 - LNT", "1.6XL SD V2"]
    assert named("1.4XXL SD V2 CNG") == []
    assert named("N4 Refresh") == ["N4 BS6.2 - Refresh (Commercial)", "N4 BS6.2 - Refresh (Private)"]
    # product owner, 2 Dec 2026: "N10" is both Refresh N10 trims
    assert named("N10 Refresh") == ["N10 BS6.2 - R - Refresh (Private)", "N10 OPT BS6.2 - Refresh (Private)"]
