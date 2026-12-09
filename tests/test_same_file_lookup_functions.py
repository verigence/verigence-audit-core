"""The "same file" check's two lookups and the dealership-GSTIN test are database functions
(migration 0275, 9 Dec 2026): each returns what the statement before it returned, is answered
from its index -- for the application's own role too, which row security would otherwise send
back to reading the Project -- and answers for no other Project than the session's."""
from __future__ import annotations

import json
import os
import random
import re
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from audit_core import uc03_duplicate_booking_detection as dbd
from audit_core import uc03_p2_same_file as same_file

# The three statements as they stood on dev before this change, word for word.
_OLD_SAME_CUSTOMER_SQL = "\n    SELECT DISTINCT f.journey_id\n    FROM auditcore.journey_document_extracted_fields f\n    WHERE f.tenant_id = :tenant_id AND f.journey_id <> :journey_id\n      -- A value is needed to match a PAN or Aadhaar (both are never empty here: _valid_pan /\n      -- _valid_aadhaar); saying so lets the lookup use the cleaned-up value indexes (0220).\n      AND f.effective_value IS NOT NULL\n      AND ((f.field_key = 'pan_number' AND CAST(:pan AS text) IS NOT NULL\n            AND upper(regexp_replace(COALESCE(f.effective_value #>> '{}', ''), '[^A-Za-z0-9]', '', 'g'))\n                = ANY(CAST(string_to_array(:pan, ',') AS text[])))\n        OR (f.field_key = 'aadhaar_number' AND CAST(:aadhaar AS text) IS NOT NULL\n            AND regexp_replace(COALESCE(f.effective_value #>> '{}', ''), '[^0-9]', '', 'g')\n                = ANY(CAST(string_to_array(:aadhaar, ',') AS text[])))\n        -- 2026-11-14: the same mobile or GSTIN is enough too (one dealership's journeys).\n        OR (f.field_key = 'customer_phone' AND CAST(:mobile AS text) IS NOT NULL\n            AND right(regexp_replace(COALESCE(f.effective_value #>> '{}', ''), '[^0-9]', '', 'g'), 10) = :mobile\n            AND EXISTS (SELECT 1 FROM auditcore.journeys oj WHERE oj.tenant_id = f.tenant_id\n                        AND oj.journey_id = f.journey_id AND oj.dealer_id = CAST(:dealer_id AS uuid)))\n        OR (f.field_key IN ('gstin', 'buyer_gstin', 'customer_gstin') AND CAST(:gstin AS text) IS NOT NULL\n            AND upper(regexp_replace(COALESCE(f.effective_value #>> '{}', ''), '[^A-Za-z0-9]', '', 'g')) = :gstin))\n      AND \n    EXISTS (SELECT 1 FROM auditcore.evidence e\n            WHERE e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id\n              AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE'\n              AND COALESCE(e.identity_check_status, 'PASSED') NOT IN ('HELD', 'REJECTED'))\n\n"
_OLD_SAME_SALE_NUMBERS_SQL = "\n    SELECT DISTINCT f.journey_id\n    FROM auditcore.journey_document_extracted_fields f\n    JOIN auditcore.journeys oj ON oj.tenant_id = f.tenant_id AND oj.journey_id = f.journey_id\n    WHERE f.tenant_id = :tenant_id AND f.journey_id <> :journey_id AND oj.dealer_id = CAST(:dealer_id AS uuid)\n      AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb\n      AND ((f.field_key = 'receipt_number' AND f.source_document_type_key IN ('dealer_receipt', 'payment_receipt')\n            AND upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g'))\n                = ANY(CAST(:receipts AS text[])))\n        OR (f.field_key IN ('chassis_number', 'vin_number')\n            AND f.source_document_type_key IN ('customer_invoice_dms', 'tax_invoice_tally', 'insurance_cover',\n                                               'vehicle_rc', 'rto_challan')\n            AND right(upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')), :tail)\n                = ANY(CAST(:chassis AS text[]))))\n      AND \n    EXISTS (SELECT 1 FROM auditcore.evidence e\n            WHERE e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id\n              AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE'\n              AND COALESCE(e.identity_check_status, 'PASSED') NOT IN ('HELD', 'REJECTED'))\n\n"
_OLD_BUYER_GSTIN_SQL = "\n    SELECT v.journey_id, v.buyer_gstin, v.created_at_utc\n    FROM auditcore.invoice_review_values v\n    JOIN auditcore.evidence e\n      ON e.tenant_id = v.tenant_id AND e.journey_id = v.journey_id\n     AND e.di_document_id = v.source_di_document_id AND e.association_status = 'ACTIVE'\n    WHERE v.tenant_id = :tenant_id AND v.buyer_gstin IS NOT NULL\n      AND COALESCE(v.document_type_key, '') <> 'wholesale_invoice'\n      AND substr(upper(regexp_replace(v.buyer_gstin, '\\s', '', 'g')), 3, 10) NOT IN (\n          SELECT substr(upper(regexp_replace(f.effective_value #>> '{}', '\\s', '', 'g')), 3, 10)\n          FROM auditcore.journey_document_extracted_fields f\n          WHERE f.tenant_id = :tenant_id AND f.field_key IN ('seller_gstin', 'dealer_gstin')\n            AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb\n          UNION\n          SELECT substr(upper(regexp_replace(s.seller_gstin, '\\s', '', 'g')), 3, 10)\n          FROM auditcore.invoice_review_values s\n          WHERE s.tenant_id = :tenant_id AND s.seller_gstin IS NOT NULL\n      )\n"

_PANS = ["ABCDE1234F", "abcde-1234-f", "ABCDE 1234 F", "PQRSX9876K", "LMNOP4321Z", {"pan": "ABCDE1234F"}, None, ""]
_AADHAARS = ["234567890123", "2345 6789 0123", "2345-6789-0123", "987654321098", 234567890123, ["234567890123"], None]
_PHONES = ["9876543210", "+91 98765 43210", "09876543210", "98765-43210", "9123456780", 9876543210, None, "N/A", ""]
# The first two carry the dealerships' own PANs (AAACU2665C, AABCD1111E); the rest are customers'.
_GSTINS = ["21AAACU2665C1ZV", "21 aaacu2665c 1zv", "19AABCD1111E1Z5", "21PQRSX9876K1Z3", "21pqrsx9876k1z3",
           "29LMNOP4321Z1Z9", "No", None, ""]
_SELLERS = ["21AAACU2665C1ZV", "21AAACU2665C2ZU", "19AABCD1111E1Z5", "x", None]
_RECEIPTS = ["RCPT/001", "rcpt-001", "RC-2209", "2209", "RCPT 002", None]
_CHASSIS = ["MA1TA2ABC12345678", "ma1ta2abc 12345678", "XX9912345678", "MA1ZZ9QWE87654321", "12345678", None]
_RECEIPT_PAPERS = ["dealer_receipt", "payment_receipt", "booking_form"]
_CHASSIS_PAPERS = ["customer_invoice_dms", "tax_invoice_tally", "insurance_cover", "vehicle_rc", "rto_challan",
                   "gate_pass"]
_STANDING = [("ACTIVE", "PASSED"), ("ACTIVE", "PASSED"), ("ACTIVE", "PASSED"), ("ACTIVE", "HELD"),
             ("ACTIVE", "REJECTED"), ("VOIDED", "PASSED"), ("FOREIGN", "PASSED")]
_INDEXES = ("ix_extracted_fields_pan_clean", "ix_extracted_fields_aadhaar_clean", "ix_jdef_phone_tail",
            "ix_extracted_fields_customer_gstin_clean", "ix_jdef_booking_receipt_number", "ix_jdef_chassis_tail",
            "ix_extracted_fields_dealership_gstin_holder", "ix_invoice_review_values_seller_holder")


@pytest.fixture
def project():
    """One Project with two dealerships and sixteen bookings whose papers carry values from small
    pools, written the ways real papers write them and standing as real papers stand (on file,
    voided, another booking's, held by the identity check), so that many bookings share many."""
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        pytest.skip("DATABASE_URL is required")
    engine = create_engine(database_url)
    suffix = uuid4().hex[:10]
    tenant = f"tenant-sfl-{suffix}"
    rng = random.Random(20261209)
    with engine.begin() as c:
        category = c.execute(text("INSERT INTO auditcore.product_categories (category_code, category_name) "
                                  "VALUES (:c, 'V') RETURNING product_category_id"), {"c": f"SFL-CAT-{suffix}"}).scalar_one()
        oem = c.execute(text("INSERT INTO auditcore.oems (oem_code, oem_name) VALUES (:c, 'O') RETURNING oem_id"),
                        {"c": f"SFL-OEM-{suffix}"}).scalar_one()
        c.execute(text("""INSERT INTO auditcore.projects (tenant_id, project_code, project_name, oem_id,
                          product_category_id, effective_start_date, timezone_name, project_status)
                          VALUES (:t, :pc, 'SFL', :o, :cat, CURRENT_DATE - 1, 'Asia/Kolkata', 'ACTIVE')"""),
                  {"t": tenant, "pc": f"SFL-{suffix}", "o": oem, "cat": category})
        c.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant})
        journeys: list[tuple[str, str]] = []
        for d in range(2):
            dealer = c.execute(text("INSERT INTO auditcore.dealers (tenant_id, dealer_code, dealer_name) "
                                    "VALUES (:t, :c, 'D') RETURNING dealer_id"),
                               {"t": tenant, "c": f"SFL-D{d}-{suffix}"}).scalar_one()
            outlet = c.execute(text("INSERT INTO auditcore.dealer_outlets (tenant_id, dealer_id, outlet_code, outlet_name) "
                                    "VALUES (:t, :d, :c, 'O') RETURNING outlet_id"),
                               {"t": tenant, "d": dealer, "c": f"SFL-O{d}-{suffix}"}).scalar_one()
            for n in range(8):
                customer = c.execute(text("""INSERT INTO auditcore.customers (tenant_id, dealer_id, outlet_id,
                                             customer_type_code, display_name) VALUES (:t, :d, :o, 'INDIVIDUAL', 'C')
                                             RETURNING customer_id"""), {"t": tenant, "d": dealer, "o": outlet}).scalar_one()
                journey = c.execute(text("""INSERT INTO auditcore.journeys (tenant_id, dealer_id, outlet_id, customer_id,
                                            journey_reference) VALUES (:t, :d, :o, :cu, :r) RETURNING journey_id"""),
                                    {"t": tenant, "d": dealer, "o": outlet, "cu": customer,
                                     "r": f"SFL-{suffix}-{d}{n}"}).scalar_one()
                journeys.append((str(journey), str(dealer)))

                def paper(kind: str, fields: dict, *, invoice: dict | None = None, journey=journey,
                          customer=customer) -> None:
                    document = uuid4()
                    status, check = rng.choice(_STANDING)
                    c.execute(text("""INSERT INTO auditcore.evidence (tenant_id, journey_id, customer_id, di_subject_id,
                                      di_document_id, document_type_key, evidence_purpose, process_area,
                                      association_status, identity_check_status)
                                      VALUES (:t, :j, :c, :s, :d, :k, 'JOURNEY_DOCUMENT', 'BOOKING', :st, :ck)"""),
                              {"t": tenant, "j": journey, "c": customer, "s": uuid4(), "d": document, "k": kind,
                               "st": status, "ck": check})
                    for key, value in fields.items():
                        c.execute(text("""INSERT INTO auditcore.journey_document_extracted_fields (tenant_id, journey_id,
                                          di_document_id, source_fact_version, field_key, stage_code,
                                          source_canonical_field_id, source_document_type_key, extracted_value,
                                          effective_value, confidence_score, confidence_scale)
                                          VALUES (:t, :j, :d, 1, :f, 'BOOKING', :cf, :k, CAST(:v AS jsonb),
                                                  CAST(:v AS jsonb), 95, 'PERCENT')"""),
                                  {"t": tenant, "j": journey, "d": document, "f": key, "cf": f"cf-{key}", "k": kind,
                                   "v": json.dumps(value)})
                    if invoice is not None:
                        c.execute(text("""INSERT INTO auditcore.invoice_review_values (tenant_id, journey_id,
                                          source_di_document_id, document_type_key, buyer_gstin, seller_gstin,
                                          reviewed_by_actor_id)
                                          VALUES (:t, :j, :d, :k, :b, :s, 'test')"""),
                                  {"t": tenant, "j": journey, "d": document, "k": invoice["kind"],
                                   "b": invoice["buyer"], "s": invoice["seller"]})

                paper("pan_card", {"pan_number": rng.choice(_PANS)})
                paper("aadhaar_card", {"aadhaar_number": rng.choice(_AADHAARS)})
                paper("booking_form", {"customer_phone": rng.choice(_PHONES), "pan_number": rng.choice(_PANS)})
                paper("gst_certificate", {rng.choice(["gstin", "buyer_gstin", "customer_gstin"]): rng.choice(_GSTINS)})
                paper(rng.choice(_RECEIPT_PAPERS), {"receipt_number": rng.choice(_RECEIPTS)})
                chassis_paper = rng.choice(_CHASSIS_PAPERS)
                seller = rng.choice(_SELLERS)
                paper(chassis_paper,
                      {rng.choice(["chassis_number", "vin_number"]): rng.choice(_CHASSIS),
                       rng.choice(["seller_gstin", "dealer_gstin", "other_gstin"]): seller},
                      invoice={"kind": rng.choice(["customer_invoice_dms", "customer_invoice_dms", "wholesale_invoice"]),
                               "buyer": rng.choice([g for g in _GSTINS if isinstance(g, str) or g is None]),
                               "seller": rng.choice([s for s in _SELLERS if s != "x"])})
    engine.dispose()
    engine = create_engine(database_url)
    with engine.connect() as c:
        work = c.begin()
        c.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant})
        try:
            yield c, tenant, journeys
        finally:
            work.rollback()  # what a test adds for its own purpose (thousands of values) is not kept
    engine.dispose()


def _customer_questions(journeys):
    for journey, dealer in journeys:
        for pan in ("ABCDE1234F", "PQRSX9876K,LMNOP4321Z", "", None):
            for aadhaar in ("234567890123", "987654321098,234567890123", None):
                for mobile in ("9876543210", "9123456780", "", None):
                    for gstin in ("21PQRSX9876K1Z3", "21AAACU2665C1ZV", "NO", "", None):
                        for asked_dealer in (dealer, None):
                            yield {"journey_id": journey, "pan": pan, "aadhaar": aadhaar, "mobile": mobile,
                                   "gstin": gstin, "dealer_id": asked_dealer}


def test_the_same_customer_lookup_returns_what_it_returned(project) -> None:
    c, tenant, journeys = project
    asked, found = 0, 0
    for question in _customer_questions(journeys):
        params = {"tenant_id": tenant, **question}
        before = set(c.execute(text(_OLD_SAME_CUSTOMER_SQL), params).scalars().all())
        now = c.execute(text(same_file._SAME_CUSTOMER_SQL), params).scalars().all()
        assert len(now) == len(set(now)), params  # each journey once, as DISTINCT gave
        assert set(now) == before, params
        asked += 1
        found += bool(before)
    assert asked == len(journeys) * 480
    assert found > asked // 4  # the bookings do share customers: not a comparison of empty answers


def test_the_same_sale_lookup_returns_what_it_returned(project) -> None:
    c, tenant, journeys = project
    assert dbd._CHASSIS_TAIL == 8  # the function compares the last 8, as the index of 0269 holds them
    found = 0
    for journey, dealer in journeys:
        for receipts in (["RCPT001"], ["RC2209", "2209"], ["RCPT002"], []):
            for chassis in (["12345678"], ["87654321", "12345678"], ["ZZZZZZZZ"], []):
                for asked_dealer in (dealer, None):
                    params = {"tenant_id": tenant, "journey_id": journey, "dealer_id": asked_dealer,
                              "receipts": receipts, "chassis": chassis}
                    before = set(c.execute(text(_OLD_SAME_SALE_NUMBERS_SQL), {**params, "tail": 8}).scalars().all())
                    now = c.execute(text(same_file._SAME_SALE_NUMBERS_SQL), params).scalars().all()
                    assert len(now) == len(set(now)), params
                    assert set(now) == before, params
                    found += bool(before)
    assert found


def _buyer_gstins(c, sql: str, tenant: str) -> list[tuple]:
    return sorted((str(r[0]), r[1]) for r in c.execute(
        text("SELECT g.journey_id, g.buyer_gstin FROM (" + sql + ") g"), {"tenant_id": tenant}).all())


def test_the_customers_gstin_is_what_it_was(project) -> None:
    """Every buyer GSTIN of the Project the statement took for a customer's is still taken for
    one, and none the statement left out as the dealership's own."""
    c, tenant, journeys = project
    before = _buyer_gstins(c, _OLD_BUYER_GSTIN_SQL, tenant)
    now = _buyer_gstins(c, dbd._BUYER_GSTIN_SQL, tenant)
    assert now == before
    every = c.execute(text("SELECT count(*) FROM auditcore.invoice_review_values WHERE tenant_id = :t "
                           "AND buyer_gstin IS NOT NULL"), {"t": tenant}).scalar_one()
    assert 0 < len(before) < every  # some are customers', some the dealership's own
    for journey, _dealer in journeys:
        assert dbd._buyer_gstin(c, tenant_id=tenant, journey_id=journey) == c.execute(
            text("SELECT g.buyer_gstin FROM (" + _OLD_BUYER_GSTIN_SQL + ") g WHERE g.journey_id = :journey_id "
                 "ORDER BY g.created_at_utc DESC LIMIT 1"), {"tenant_id": tenant, "journey_id": journey},
        ).scalar_one_or_none()


def _a_projects_worth_of_values(c, tenant: str) -> None:
    """6,000 more papers on file, spread over the Project's bookings, each with sixteen values
    (the ones the lookups compare, and others) and an invoice naming its seller: enough for the
    way they are read to matter."""
    c.execute(text("""
        CREATE TEMP TABLE sfl_papers ON COMMIT DROP AS
        SELECT g, CAST(md5('sfl' || g) AS uuid) AS document, b.journey_id, b.customer_id
        FROM generate_series(1, 6000) g
        JOIN (SELECT journey_id, customer_id, row_number() OVER (ORDER BY journey_id) - 1 AS n,
                     count(*) OVER () AS of FROM auditcore.journeys WHERE tenant_id = :t) b ON b.n = g % b.of
    """), {"t": tenant})
    c.execute(text("""
        INSERT INTO auditcore.evidence (tenant_id, journey_id, customer_id, di_subject_id, di_document_id,
            document_type_key, evidence_purpose, process_area, association_status)
        SELECT :t, p.journey_id, p.customer_id, gen_random_uuid(), p.document, 'customer_invoice_dms',
               'JOURNEY_DOCUMENT', 'BOOKING', 'ACTIVE'
        FROM sfl_papers p
    """), {"t": tenant})
    c.execute(text("""
        INSERT INTO auditcore.journey_document_extracted_fields (tenant_id, journey_id, di_document_id,
            source_fact_version, field_key, stage_code, source_canonical_field_id, source_document_type_key,
            extracted_value, effective_value, confidence_score, confidence_scale)
        SELECT :t, p.journey_id, p.document, 1, k.key, 'BOOKING', 'cf-' || k.key,
               CASE WHEN k.key = 'receipt_number' THEN 'dealer_receipt' ELSE 'customer_invoice_dms' END,
               to_jsonb(md5(p.g::text || k.key)), to_jsonb(upper(md5(p.g::text || k.key))), 95, 'PERCENT'
        FROM sfl_papers p
        CROSS JOIN (VALUES ('pan_number'), ('aadhaar_number'), ('customer_phone'), ('gstin'), ('buyer_gstin'),
                           ('seller_gstin'), ('dealer_gstin'), ('receipt_number'), ('chassis_number'), ('vin_number'),
                           ('invoice_amount'), ('model_name'), ('insurer_name'), ('delivery_date'), ('engine_number'),
                           ('colour')) AS k(key)
    """), {"t": tenant})
    c.execute(text("""
        INSERT INTO auditcore.invoice_review_values (tenant_id, journey_id, source_di_document_id, document_type_key,
            buyer_gstin, seller_gstin, reviewed_by_actor_id)
        SELECT :t, p.journey_id, p.document, 'customer_invoice_dms', NULL, upper(left(md5('s' || p.g), 15)), 'test'
        FROM sfl_papers p
    """), {"t": tenant})
    for table in ("journey_document_extracted_fields", "evidence", "invoice_review_values"):
        c.execute(text(f"ANALYZE auditcore.{table}"))


def _scans(c) -> dict[str, int]:
    """How often each index was used in this transaction."""
    return {name: int(c.execute(text("SELECT pg_stat_get_xact_numscans(CAST(:n AS regclass))"),
                                {"n": f"auditcore.{name}"}).scalar_one()) for name in _INDEXES}


def _pages(c, sql: str, params: dict) -> int:
    """The pages of the database a statement touches when run."""
    plan = [str(r[0]) for r in c.execute(text("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) " + sql), params).all()]
    top = next(line for line in plan if line.strip().startswith("Buffers"))
    return sum(int(n) for n in re.findall(r"(?:hit|read)=(\d+)", top))


def _questions(tenant: str, journey: str, dealer: str) -> tuple[dict, dict, dict]:
    return ({"tenant_id": tenant, "journey_id": journey, "pan": "ABCDE1234F", "aadhaar": "234567890123",
             "mobile": "9876543210", "gstin": "21PQRSX9876K1Z3", "dealer_id": dealer},
            {"tenant_id": tenant, "journey_id": journey, "dealer_id": dealer, "receipts": ["RCPT001"],
             "chassis": ["12345678"]},
            {"tenant_id": tenant, "journey_id": journey})


_ONE_BUYER = "SELECT g.buyer_gstin FROM ({sql}) g WHERE g.journey_id = :journey_id"


def test_each_lookup_is_answered_from_its_index(project) -> None:
    """With a Project's worth of values on file, every kind of match goes to the index built for it."""
    c, tenant, journeys = project
    journey = next(j for j, _d in journeys if dbd._buyer_gstin(c, tenant_id=tenant, journey_id=j))
    dealer = dict(journeys)[journey]
    _a_projects_worth_of_values(c, tenant)
    customer, sale, buyer = _questions(tenant, journey, dealer)
    before = _scans(c)
    c.execute(text(same_file._SAME_CUSTOMER_SQL), customer).all()
    c.execute(text(same_file._SAME_SALE_NUMBERS_SQL), sale).all()
    c.execute(text(_ONE_BUYER.format(sql=dbd._BUYER_GSTIN_SQL)), buyer).all()
    after = _scans(c)
    for name in _INDEXES:
        assert after[name] > before[name], f"{name} was not used"


def test_the_applications_own_role_reaches_the_indexes_too(project) -> None:
    """The point of the functions (see 0270): under row security the application's role read every
    such value of the Project as a statement; as a function it reads what matches."""
    c, tenant, journeys = project
    journey = next(j for j, _d in journeys if dbd._buyer_gstin(c, tenant_id=tenant, journey_id=j))
    dealer = dict(journeys)[journey]
    _a_projects_worth_of_values(c, tenant)
    c.execute(text("SET LOCAL ROLE audit_core_runtime"))
    customer, sale, buyer = _questions(tenant, journey, dealer)
    pairs = ((_OLD_SAME_CUSTOMER_SQL, same_file._SAME_CUSTOMER_SQL, customer),
             (_OLD_SAME_SALE_NUMBERS_SQL, same_file._SAME_SALE_NUMBERS_SQL, sale),
             (_ONE_BUYER.format(sql=_OLD_BUYER_GSTIN_SQL), _ONE_BUYER.format(sql=dbd._BUYER_GSTIN_SQL), buyer))
    for old, new, params in pairs:
        old_params = {**params, "tail": 8} if ":tail" in old else params
        as_statement, as_function = _pages(c, old, old_params), _pages(c, new, params)
        # A third of the pages at most (on the live Project far less; this one is small).
        assert as_function * 3 < as_statement, (as_function, as_statement, new)
        # ...and returns to that role what the statement returned to it.
        assert (sorted(map(tuple, c.execute(text(new), params).all()))
                == sorted(map(tuple, c.execute(text(old), old_params).all())))


def test_a_lookup_answers_only_for_the_project_the_session_is_in(project) -> None:
    """The functions run with their owner's rights, so they keep the Project themselves: for the
    application's role, another Project's values are as out of reach as row security has them."""
    c, tenant, journeys = project
    journey, dealer = journeys[0]
    customer, sale, _buyer = _questions(tenant, journey, dealer)
    own = (c.execute(text(same_file._SAME_CUSTOMER_SQL), customer).all(),
           c.execute(text(same_file._SAME_SALE_NUMBERS_SQL), sale).all())
    assert own[0] or own[1]
    assert c.execute(text("SELECT auditcore.dealership_gstin(:t, '21AAACU2665C1ZV')"), {"t": tenant}).scalar_one() is True
    c.execute(text("SET LOCAL ROLE audit_core_runtime"))
    for other in ("tenant-someone-else", ""):
        c.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": other})
        assert c.execute(text(same_file._SAME_CUSTOMER_SQL), customer).all() == []
        assert c.execute(text(same_file._SAME_SALE_NUMBERS_SQL), sale).all() == []
        assert c.execute(text("SELECT auditcore.dealership_gstin(:t, '21AAACU2665C1ZV')"),
                         {"t": tenant}).scalar_one() is None
