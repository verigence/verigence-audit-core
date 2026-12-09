"""The one delivery rule ("a VIN or chassis number of its own vehicle is on file") is answered
from the index that holds those values by Journey (migration 0276, 9 Dec 2026), for the
application's own role, for every statement that embeds the rule -- and says what it said."""
from __future__ import annotations

import json
import os
import re
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from audit_core.uc03_delivery_start import (
    DELIVERY_STARTED_SQL,
    VEHICLE_PAPERS,
    delivery_started_ids,
)

_INDEX = "ix_extracted_fields_vehicle_number"


@pytest.fixture
def project():
    """One Project of forty Journeys; a quarter of them have a vehicle paper with a VIN, and each
    has ten other papers with 150 values on file (what makes walking a Journey's file costly)."""
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        pytest.skip("DATABASE_URL is required")
    engine = create_engine(database_url)
    suffix = uuid4().hex[:10]
    tenant = f"tenant-vni-{suffix}"
    with engine.begin() as c:
        category = c.execute(text("INSERT INTO auditcore.product_categories (category_code, category_name) "
                                  "VALUES (:c, 'V') RETURNING product_category_id"), {"c": f"VNI-CAT-{suffix}"}).scalar_one()
        oem = c.execute(text("INSERT INTO auditcore.oems (oem_code, oem_name) VALUES (:c, 'O') RETURNING oem_id"),
                        {"c": f"VNI-OEM-{suffix}"}).scalar_one()
        c.execute(text("""INSERT INTO auditcore.projects (tenant_id, project_code, project_name, oem_id,
                          product_category_id, effective_start_date, timezone_name, project_status)
                          VALUES (:t, :pc, 'VNI', :o, :cat, CURRENT_DATE - 1, 'Asia/Kolkata', 'ACTIVE')"""),
                  {"t": tenant, "pc": f"VNI-{suffix}", "o": oem, "cat": category})
        c.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant})
        dealer = c.execute(text("INSERT INTO auditcore.dealers (tenant_id, dealer_code, dealer_name) "
                                "VALUES (:t, :c, 'D') RETURNING dealer_id"), {"t": tenant, "c": f"VNI-D-{suffix}"}).scalar_one()
        outlet = c.execute(text("INSERT INTO auditcore.dealer_outlets (tenant_id, dealer_id, outlet_code, outlet_name) "
                                "VALUES (:t, :d, :c, 'O') RETURNING outlet_id"),
                           {"t": tenant, "d": dealer, "c": f"VNI-O-{suffix}"}).scalar_one()
        journeys: list[str] = []
        delivered: set[str] = set()
        # (paper, field, value, standing): which of them make the Journey a delivery
        cases = [
            ("customer_invoice_dms", "vin_number", "MA1TA2ABC12345678", "ACTIVE", True),
            ("gate_pass", "chassis_number", "ma1-ta2abc 876543", "ACTIVE", True),
            ("insurance_cover", "chassis_number", "ABCDEFGH", "ACTIVE", False),        # no digit in it
            ("form_21", "vin_number", "A1B2", "ACTIVE", False),                        # too short
            ("vehicle_rc", "vin_number", "MA1ZZ9QWE87654321", "ACTIVE", False),        # the exchange vehicle's paper
            ("customer_invoice_dms", "vin_number", "MA1TA2ABC12345678", "VOIDED", False),
            ("customer_invoice_dms", "engine_number", "MA1TA2ABC12345678", "ACTIVE", False),
            ("customer_invoice_dms", "vin_number", None, "ACTIVE", False),
        ]
        for n in range(40):
            customer = c.execute(text("""INSERT INTO auditcore.customers (tenant_id, dealer_id, outlet_id,
                                         customer_type_code, display_name) VALUES (:t, :d, :o, 'INDIVIDUAL', 'C')
                                         RETURNING customer_id"""), {"t": tenant, "d": dealer, "o": outlet}).scalar_one()
            journey = str(c.execute(text("""INSERT INTO auditcore.journeys (tenant_id, dealer_id, outlet_id, customer_id,
                                            journey_reference) VALUES (:t, :d, :o, :cu, :r) RETURNING journey_id"""),
                                    {"t": tenant, "d": dealer, "o": outlet, "cu": customer,
                                     "r": f"VNI-{suffix}-{n}"}).scalar_one())
            journeys.append(journey)
            paper, field, value, standing, is_delivery = cases[n % len(cases)]
            document = uuid4()
            c.execute(text("""INSERT INTO auditcore.evidence (tenant_id, journey_id, customer_id, di_subject_id,
                              di_document_id, document_type_key, evidence_purpose, process_area, association_status)
                              VALUES (:t, :j, :c, :s, :d, :k, 'JOURNEY_DOCUMENT', 'DELIVERY', :st)"""),
                      {"t": tenant, "j": journey, "c": customer, "s": uuid4(), "d": document, "k": paper, "st": standing})
            c.execute(text("""INSERT INTO auditcore.journey_document_extracted_fields (tenant_id, journey_id,
                              di_document_id, source_fact_version, field_key, stage_code, source_canonical_field_id,
                              source_document_type_key, extracted_value, effective_value, confidence_score,
                              confidence_scale)
                              VALUES (:t, :j, :d, 1, :f, 'DELIVERY', :cf, :k, CAST(:v AS jsonb), CAST(:v AS jsonb),
                                      95, 'PERCENT')"""),
                      {"t": tenant, "j": journey, "d": document, "f": field, "cf": f"cf-{field}", "k": paper,
                       "v": json.dumps(value)})
            if is_delivery:
                delivered.add(journey)
        # Ten more papers on file for every Journey, fifteen values each: what a Journey's file
        # looks like, and what makes walking its values (or its papers) the long way round.
        c.execute(text("""
            INSERT INTO auditcore.evidence (tenant_id, journey_id, customer_id, di_subject_id, di_document_id,
                document_type_key, evidence_purpose, process_area, association_status)
            SELECT j.tenant_id, j.journey_id, j.customer_id, gen_random_uuid(),
                   CAST(md5(j.journey_id::text || d::text) AS uuid), 'booking_form', 'JOURNEY_DOCUMENT', 'BOOKING', 'ACTIVE'
            FROM auditcore.journeys j CROSS JOIN generate_series(1, 10) d WHERE j.tenant_id = :t
        """), {"t": tenant})
        c.execute(text("""
            INSERT INTO auditcore.journey_document_extracted_fields (tenant_id, journey_id, di_document_id,
                source_fact_version, field_key, stage_code, source_canonical_field_id, source_document_type_key,
                extracted_value, effective_value, confidence_score, confidence_scale)
            SELECT j.tenant_id, j.journey_id, CAST(md5(j.journey_id::text || d::text) AS uuid), 1,
                   'field_' || g::text, 'BOOKING', 'cf-' || d::text || '-' || g::text, 'booking_form',
                   to_jsonb(md5(g::text)), to_jsonb(md5(g::text)), 95, 'PERCENT'
            FROM auditcore.journeys j CROSS JOIN generate_series(1, 10) d CROSS JOIN generate_series(1, 15) g
            WHERE j.tenant_id = :t
        """), {"t": tenant})
    engine.dispose()
    engine = create_engine(database_url)
    with engine.connect() as c:
        work = c.begin()
        c.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant})
        for table in ("journey_document_extracted_fields", "evidence", "journeys"):
            c.execute(text(f"ANALYZE auditcore.{table}"))
        try:
            yield c, tenant, journeys, delivered
        finally:
            work.rollback()
    engine.dispose()


_EVERY_JOURNEY = ("SELECT j.journey_id FROM auditcore.journeys j WHERE j.tenant_id = :t AND "
                  + DELIVERY_STARTED_SQL.format(t="j.tenant_id", j="j.journey_id"))


def _pages(c, sql: str, params: dict) -> int:
    plan = [str(r[0]) for r in c.execute(text("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) " + sql), params).all()]
    top = next(line for line in plan if line.strip().startswith("Buffers"))
    return sum(int(n) for n in re.findall(r"(?:hit|read)=(\d+)", top))


def test_the_index_holds_the_two_fields_the_rule_reads() -> None:
    """The rule names its fields in one place; the index must hold the same two, or Postgres
    cannot use it. The papers and the value's shape stay the statement's to check."""
    assert "f.field_key IN ('vin_number', 'chassis_number')" in DELIVERY_STARTED_SQL
    assert "gate_pass" in VEHICLE_PAPERS and "vehicle_rc" not in VEHICLE_PAPERS


def test_the_rule_says_what_it_said(project) -> None:
    c, tenant, journeys, delivered = project
    assert delivery_started_ids(c, tenant_id=tenant, journey_ids=journeys) == delivered
    assert {str(r) for r in c.execute(text(_EVERY_JOURNEY), {"t": tenant}).scalars().all()} == delivered
    assert 0 < len(delivered) < len(journeys)


def test_the_rule_does_not_walk_the_journeys_values_for_the_applications_own_role(project) -> None:
    """What the migration is for. Asked of every Journey of the Project, the rule must reach the
    VIN and chassis values through an index that holds them by field -- this one, by Journey, or
    the Project's values by field -- and never by walking each Journey's values in the
    (Journey, document, field) index, as it did on live, nor by reading the table. Which of the
    two good ways is cheaper depends on the Project's size, and is the planner's to choose."""
    c, tenant, _journeys, delivered = project
    definition = c.execute(text("SELECT indexdef FROM pg_indexes WHERE schemaname = 'auditcore' AND indexname = :n"),
                           {"n": _INDEX}).scalar_one()
    assert "(tenant_id, journey_id)" in definition and "INCLUDE (di_document_id, source_document_type_key)" in definition
    assert "vin_number" in definition and "chassis_number" in definition
    assert c.execute(text("SELECT i.indisvalid FROM pg_index i WHERE i.indexrelid = CAST(:n AS regclass)"),
                     {"n": f"auditcore.{_INDEX}"}).scalar_one() is True
    c.execute(text("SET LOCAL ROLE audit_core_runtime"))
    found = {str(r) for r in c.execute(text(_EVERY_JOURNEY), {"t": tenant}).scalars().all()}
    assert found == delivered
    plan = "\n".join(str(r[0]) for r in c.execute(text("EXPLAIN " + _EVERY_JOURNEY), {"t": tenant}).all())
    assert "ix_journey_document_extracted_fields_lookup" not in plan, plan
    assert "Seq Scan on journey_document_extracted_fields" not in plan, plan
    assert _INDEX in plan or "ix_journey_document_extracted_fields_tenant_field" in plan, plan
    with_index = _pages(c, _EVERY_JOURNEY, {"t": tenant})
    # Read with no index at all, the same question costs several times the pages.
    c.execute(text("SET LOCAL enable_indexscan = off"))
    c.execute(text("SET LOCAL enable_bitmapscan = off"))
    c.execute(text("SET LOCAL enable_indexonlyscan = off"))
    without_any = _pages(c, _EVERY_JOURNEY, {"t": tenant})
    assert with_index * 2 < without_any, (with_index, without_any)
