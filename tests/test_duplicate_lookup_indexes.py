"""A booking's duplicate check finds the matching values through an index (migration 0269,
3 Dec 2026): the two lookups return what the statements before them returned, and each part
of them is answered from its index, not by reading the Project."""
from __future__ import annotations

import json
import os
import random
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from audit_core import uc03_duplicate_booking_detection as dbd

# The two statements as they stood on dev before this change, word for word.
_OLD_SHARING_SQL = '\n    SELECT k.journey_id\n    FROM auditcore.journey_document_extracted_fields k\n    WHERE k.tenant_id = :tenant_id AND k.journey_id <> :journey_id\n      AND k.effective_value IS NOT NULL\n      AND (\n           (k.field_key = \'pan_number\' AND regexp_replace((k.effective_value #>> \'{}\'), \'[^0-9]\', \'\', \'g\') = CAST(:pan_digits AS text))\n        OR (k.field_key = \'aadhaar_number\' AND regexp_replace((k.effective_value #>> \'{}\'), \'[^0-9]\', \'\', \'g\') = CAST(:aadhaar AS text))\n        OR (k.field_key = \'customer_phone\' AND right(regexp_replace((k.effective_value #>> \'{}\'), \'[^0-9]\', \'\', \'g\'), 10) = CAST(:mobile AS text))\n        OR (k.field_key = ANY(:relationship_fields) AND upper((k.effective_value #>> \'{}\') COLLATE "C") LIKE CAST(:surname_like AS text))\n        OR (k.field_key = ANY(:name_fields) AND upper((k.effective_value #>> \'{}\') COLLATE "C") LIKE CAST(:relative_surname_like AS text))\n        OR (k.field_key = \'address_pincode\' AND regexp_replace((k.effective_value #>> \'{}\'), \'[^0-9]\', \'\', \'g\') = CAST(:pincode AS text)\n            AND EXISTS (\n                SELECT 1 FROM auditcore.journey_document_extracted_fields n\n                WHERE n.tenant_id = k.tenant_id AND n.journey_id = k.journey_id\n                  AND n.field_key = ANY(:name_fields) AND n.effective_value IS NOT NULL\n                  AND upper((n.effective_value #>> \'{}\') COLLATE "C") LIKE CAST(:surname_like AS text)))\n        OR (k.field_key = ANY(:number_fields) AND (\n                jsonb_typeof(k.effective_value) IN (\'object\', \'array\')\n                OR (jsonb_typeof(k.effective_value) = \'number\' AND strpos((k.effective_value #>> \'{}\'), \'.\') > 0)\n                OR octet_length((k.effective_value #>> \'{}\')) <> char_length((k.effective_value #>> \'{}\'))))\n      )\n'
_OLD_NUMBERS_SQL = "\n    SELECT DISTINCT v.journey_id, v.kind, v.number, v.amount, v.payer\n    FROM (\n        SELECT f.journey_id, j.dealer_id,\n               CASE\n                 WHEN e.document_type_key IN ('booking_docket', 'booking_form')\n                      AND f.field_key = 'booking_reference_number' THEN 'B'\n                 WHEN e.document_type_key IN ('dealer_receipt', 'payment_receipt')\n                      AND f.field_key = 'receipt_number' THEN 'R'\n                 ELSE 'C'\n               END AS kind,\n               upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) AS number,\n               \n           (SELECT a.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields a\n             WHERE a.tenant_id = f.tenant_id AND a.journey_id = f.journey_id\n               AND a.di_document_id = f.di_document_id AND a.field_key = 'amount_paid'\n               AND a.effective_value IS NOT NULL AND a.effective_value <> 'null'::jsonb\n             ORDER BY a.confidence_score DESC NULLS LAST, a.updated_at_utc DESC LIMIT 1) AS amount,\n           (SELECT d.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields d\n             WHERE d.tenant_id = f.tenant_id AND d.journey_id = f.journey_id\n               AND d.di_document_id = f.di_document_id AND d.field_key = 'customer_name'\n               AND d.effective_value IS NOT NULL AND d.effective_value <> 'null'::jsonb\n             ORDER BY d.confidence_score DESC NULLS LAST, d.updated_at_utc DESC LIMIT 1) AS payer\n        FROM auditcore.journey_document_extracted_fields f\n        JOIN auditcore.evidence e\n          ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id AND e.di_document_id = f.di_document_id\n         AND e.association_status = 'ACTIVE'\n        JOIN auditcore.journeys j ON j.tenant_id = f.tenant_id AND j.journey_id = f.journey_id\n        WHERE f.tenant_id = :tenant_id AND f.journey_id <> :journey_id\n          AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb\n          AND (\n            (e.document_type_key IN ('booking_docket', 'booking_form') AND f.field_key = 'booking_reference_number')\n            OR (e.document_type_key IN ('dealer_receipt', 'payment_receipt') AND f.field_key = 'receipt_number')\n            OR (e.document_type_key IN ('customer_invoice_dms', 'tax_invoice_tally', 'insurance_cover',\n                                        'vehicle_rc', 'rto_challan')\n                AND f.field_key IN ('chassis_number', 'vin_number'))\n          )\n          AND NOT EXISTS (\n                      SELECT 1 FROM auditcore.evidence fe\n                      WHERE fe.tenant_id = f.tenant_id AND fe.journey_id = f.journey_id\n                        AND fe.di_document_id = f.di_document_id AND fe.association_status = 'FOREIGN')\n                  AND NOT EXISTS (\n                      SELECT 1 FROM auditcore.p2_document_queue fq\n                      JOIN auditcore.p2_upload_batches fb\n                        ON fb.tenant_id = fq.tenant_id AND fb.batch_id = fq.batch_id\n                      WHERE fq.tenant_id = f.tenant_id AND fq.journey_id = f.journey_id\n                        AND fq.di_document_id = f.di_document_id AND fb.identity_enforced_at_utc IS NOT NULL)\n                  AND NOT EXISTS (\n                      SELECT 1 FROM auditcore.evidence ve\n                      WHERE ve.tenant_id = f.tenant_id AND ve.journey_id = f.journey_id\n                        AND ve.di_document_id = f.di_document_id AND ve.association_status = 'VOIDED'\n                        AND ve.void_reason IN ('P2_DOCUMENT_VOIDED', 'DI_DOCUMENT_NOT_FOUND')\n                        AND NOT EXISTS (\n                            SELECT 1 FROM auditcore.evidence ae\n                            WHERE ae.tenant_id = f.tenant_id AND ae.journey_id = f.journey_id\n                              AND ae.di_document_id = f.di_document_id AND ae.association_status = 'ACTIVE'))\n    ) v\n    WHERE (v.kind = 'C' AND right(v.number, :tail) = ANY(:chassis))\n       OR (v.kind = 'B' AND v.number = ANY(:bookings) AND v.dealer_id IS NOT DISTINCT FROM :dealer_id)\n       OR (v.kind = 'R' AND v.number = ANY(:receipts) AND v.dealer_id IS NOT DISTINCT FROM :dealer_id)\n"
_OLD_LISTS = {"relationship_fields": ['aadhaar_relationship_name', 'pan_relationship_name', 'pan_father_name'], "name_fields": ['aadhaar_name', 'pan_name', 'customer_name'],
              "number_fields": ['pan_number', 'aadhaar_number', 'customer_phone', 'address_pincode']}

_PANS = ["ABCDE1234F", "abcde-1234-f", "ABCDE 1234 F", "PQRSX9876K", {"pan": "ABCDE1234F"}, None]
_AADHAARS = ["234567890123", "2345 6789 0123", "2345-6789-0123", "987654321098", 234567890123, 2345678901.5,
             ["234567890123"], "२३४५६७८९०१२३"]
_PHONES = ["9876543210", "+91 98765 43210", "09876543210", "98765-43210", "9123456780", 9876543210, "९८७६५४३२१०"]
_PINCODES = ["751001", "751 001", "753001", 751001]
_NAMES = ["RAMESH KUMAR SAHOO", "Ramesh Kumar Sahoo", "SUNITA SAHOO", "PRADEEP MOHANTY", "M/S SAHOO ENTERPRISES",
          "Anil Das", "रमेश"]
_BOOKINGS = ["B-1348698", "b1348698", "B/13486428", "OTF 778899", "ORDER", 1348698]
_RECEIPTS = ["RCPT/001", "rcpt-001", "RC-2209", "2209", "RCPT 002"]
_CHASSIS = ["MA1TA2ABC12345678", "ma1ta2abc 12345678", "XX9912345678", "MA1ZZ9QWE87654321", "12345678"]
_BOOKING_PAPERS = ["booking_docket", "booking_form", "dealer_receipt"]
_RECEIPT_PAPERS = ["dealer_receipt", "payment_receipt", "booking_form"]
_CHASSIS_PAPERS = ["customer_invoice_dms", "tax_invoice_tally", "insurance_cover", "vehicle_rc", "rto_challan",
                   "gate_pass"]


@pytest.fixture
def project():
    """One Project with two dealerships and fourteen bookings whose papers carry values from
    small pools, written the ways real papers write them, so that many bookings share many."""
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        pytest.skip("DATABASE_URL is required")
    engine = create_engine(database_url)
    suffix = uuid4().hex[:10]
    tenant = f"tenant-dli-{suffix}"
    rng = random.Random(20261203)
    with engine.begin() as c:
        category = c.execute(text("INSERT INTO auditcore.product_categories (category_code, category_name) "
                                  "VALUES (:c, 'V') RETURNING product_category_id"), {"c": f"DLI-CAT-{suffix}"}).scalar_one()
        oem = c.execute(text("INSERT INTO auditcore.oems (oem_code, oem_name) VALUES (:c, 'O') RETURNING oem_id"),
                        {"c": f"DLI-OEM-{suffix}"}).scalar_one()
        c.execute(text("""INSERT INTO auditcore.projects (tenant_id, project_code, project_name, oem_id,
                          product_category_id, effective_start_date, timezone_name, project_status)
                          VALUES (:t, :pc, 'DLI', :o, :cat, CURRENT_DATE - 1, 'Asia/Kolkata', 'ACTIVE')"""),
                  {"t": tenant, "pc": f"DLI-{suffix}", "o": oem, "cat": category})
        c.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant})
        journeys: list[tuple[str, str]] = []
        for d in range(2):
            dealer = c.execute(text("INSERT INTO auditcore.dealers (tenant_id, dealer_code, dealer_name) "
                                    "VALUES (:t, :c, 'D') RETURNING dealer_id"),
                               {"t": tenant, "c": f"DLI-D{d}-{suffix}"}).scalar_one()
            outlet = c.execute(text("INSERT INTO auditcore.dealer_outlets (tenant_id, dealer_id, outlet_code, outlet_name) "
                                    "VALUES (:t, :d, :c, 'O') RETURNING outlet_id"),
                               {"t": tenant, "d": dealer, "c": f"DLI-O{d}-{suffix}"}).scalar_one()
            for n in range(7):
                customer = c.execute(text("""INSERT INTO auditcore.customers (tenant_id, dealer_id, outlet_id,
                                             customer_type_code, display_name) VALUES (:t, :d, :o, 'INDIVIDUAL', 'C')
                                             RETURNING customer_id"""), {"t": tenant, "d": dealer, "o": outlet}).scalar_one()
                journey = c.execute(text("""INSERT INTO auditcore.journeys (tenant_id, dealer_id, outlet_id, customer_id,
                                            journey_reference) VALUES (:t, :d, :o, :cu, :r) RETURNING journey_id"""),
                                    {"t": tenant, "d": dealer, "o": outlet, "cu": customer,
                                     "r": f"DLI-{suffix}-{d}{n}"}).scalar_one()
                journeys.append((str(journey), str(dealer)))

                def paper(kind: str, fields: dict, *, status: str = "ACTIVE", journey=journey, customer=customer) -> None:
                    document = uuid4()
                    c.execute(text("""INSERT INTO auditcore.evidence (tenant_id, journey_id, customer_id, di_subject_id,
                                      di_document_id, document_type_key, evidence_purpose, process_area, association_status)
                                      VALUES (:t, :j, :c, :s, :d, :k, 'JOURNEY_DOCUMENT', 'BOOKING', :st)"""),
                              {"t": tenant, "j": journey, "c": customer, "s": uuid4(), "d": document, "k": kind,
                               "st": status})
                    for key, value in fields.items():
                        c.execute(text("""INSERT INTO auditcore.journey_document_extracted_fields (tenant_id, journey_id,
                                          di_document_id, source_fact_version, field_key, stage_code,
                                          source_canonical_field_id, source_document_type_key, extracted_value,
                                          effective_value, confidence_score, confidence_scale)
                                          VALUES (:t, :j, :d, 1, :f, 'BOOKING', :cf, :k, CAST(:v AS jsonb),
                                                  CAST(:v AS jsonb), 95, 'PERCENT')"""),
                                  {"t": tenant, "j": journey, "d": document, "f": key, "cf": f"cf-{key}", "k": kind,
                                   "v": json.dumps(value)})

                paper("pan_card", {"pan_number": rng.choice(_PANS), "pan_name": rng.choice(_NAMES),
                                   "pan_father_name": rng.choice(_NAMES), "pan_relationship_name": rng.choice(_NAMES)})
                paper("aadhaar_card", {"aadhaar_number": rng.choice(_AADHAARS), "aadhaar_name": rng.choice(_NAMES),
                                       "aadhaar_relationship_name": rng.choice(_NAMES),
                                       "address_pincode": rng.choice(_PINCODES)})
                paper(rng.choice(_BOOKING_PAPERS), {"booking_reference_number": rng.choice(_BOOKINGS),
                                                    "customer_phone": rng.choice(_PHONES),
                                                    "customer_name": rng.choice(_NAMES)})
                paper(rng.choice(_RECEIPT_PAPERS), {"receipt_number": rng.choice(_RECEIPTS), "amount_paid": "21000",
                                                    "customer_name": rng.choice(_NAMES)},
                      status=rng.choice(["ACTIVE", "ACTIVE", "ACTIVE", "FOREIGN", "VOIDED"]))
                paper(rng.choice(_CHASSIS_PAPERS), {rng.choice(["chassis_number", "vin_number"]): rng.choice(_CHASSIS)})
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


def _digits(value) -> str | None:
    return dbd._ascii_digits(value)


def test_the_same_customer_lookup_returns_what_it_returned(project) -> None:
    c, tenant, journeys = project
    asked = 0
    for journey, _dealer in journeys:
        for pan in ("ABCDE1234F", "PQRSX9876K", None):
            for aadhaar in ("234567890123", "987654321098", None):
                for mobile in ("9876543210", "9123456780", None):
                    for pincode, surname, relative in (("751001", "SAHOO", "SAHOO"), ("753001", "MOHANTY", None),
                                                       (None, None, "DAS"), ("751001", None, None),
                                                       (None, "KUMAR", "MOHANTY")):
                        params = {
                            "tenant_id": tenant, "journey_id": journey, "pan_digits": _digits(pan), "aadhaar": aadhaar,
                            "mobile": mobile, "pincode": pincode,
                            "surname_like": f"%{surname}%" if surname else None,
                            "relative_surname_like": f"%{relative}%" if relative else None}
                        before = set(c.execute(text(_OLD_SHARING_SQL), {**params, **_OLD_LISTS}).scalars().all())
                        now = set(c.execute(text(dbd._SHARING_JOURNEYS_SQL), params).scalars().all())
                        assert now == before, params
                        asked += 1
    assert asked == len(journeys) * 135


def test_the_same_number_lookup_returns_what_it_returned(project) -> None:
    c, tenant, journeys = project
    found_some = False
    for journey, dealer in journeys:
        for bookings in (["B1348698"], ["B13486428", "OTF778899"], ["ORDER"], ["1348698"], []):
            for receipts in (["RCPT001"], ["RC2209", "2209"], ["RCPT002"], []):
                for chassis in (["12345678"], ["87654321", "12345678"], ["ZZZZZZZZ"], []):
                    params = {"tenant_id": tenant, "journey_id": journey, "dealer_id": dealer, "chassis": chassis,
                              "bookings": bookings, "receipts": receipts}
                    before = {tuple(r) for r in c.execute(text(_OLD_NUMBERS_SQL),
                                                          {**params, "tail": dbd._CHASSIS_TAIL}).all()}
                    now = {tuple(r) for r in c.execute(text(dbd._SHARED_NUMBERS_SQL), params).all()}
                    assert now == before, params
                    found_some = found_some or bool(now)
    assert found_some  # the bookings do share numbers: the comparison is not of two empty answers


def test_each_part_of_the_lookups_is_answered_from_its_index(project) -> None:
    """With a Project's worth of values on file, Postgres goes to the matching ones: every part
    of both lookups uses the index built for it (migration 0269), none reads the values table."""
    c, tenant, journeys = project
    journey, dealer = journeys[0]
    # A Project's worth: 6,000 papers on file, each with eighteen values (the ones compared and others).
    c.execute(text("""
        INSERT INTO auditcore.evidence (tenant_id, journey_id, customer_id, di_subject_id, di_document_id,
            document_type_key, evidence_purpose, process_area, association_status)
        SELECT :t, j.journey_id, j.customer_id, gen_random_uuid(), CAST(md5('doc' || g) AS uuid),
               (ARRAY['booking_form', 'booking_docket', 'dealer_receipt', 'payment_receipt', 'customer_invoice_dms',
                      'vehicle_rc', 'pan_card', 'aadhaar_card'])[1 + g % 8],
               'JOURNEY_DOCUMENT', 'BOOKING', 'ACTIVE'
        FROM generate_series(1, 6000) g
        JOIN auditcore.journeys j ON j.tenant_id = :t AND j.journey_id = CAST(:j AS uuid)
    """), {"t": tenant, "j": journeys[1][0]})
    c.execute(text("""
        INSERT INTO auditcore.journey_document_extracted_fields (tenant_id, journey_id, di_document_id,
            source_fact_version, field_key, stage_code, source_canonical_field_id, source_document_type_key,
            extracted_value, effective_value, confidence_score, confidence_scale)
        SELECT :t, CAST(:j AS uuid), CAST(md5('doc' || g) AS uuid), 1, k.key, 'BOOKING', 'cf-' || k.key, 'booking_form',
               to_jsonb(md5(g::text || k.key)), to_jsonb(CASE WHEN k.key LIKE '%name%' THEN upper(md5(g::text || k.key))
                                                              ELSE translate(md5(g::text || k.key), 'abcdef', '123456') END),
               95, 'PERCENT'
        FROM generate_series(1, 6000) g
        CROSS JOIN (VALUES ('pan_number'), ('aadhaar_number'), ('address_pincode'), ('customer_phone'), ('customer_name'),
                           ('aadhaar_name'), ('pan_relationship_name'), ('booking_reference_number'), ('receipt_number'),
                           ('chassis_number'), ('vin_number'), ('invoice_amount'), ('model_name'), ('insurer_name'),
                           ('delivery_date'), ('engine_number'), ('colour'), ('variant')) AS k(key)
    """), {"t": tenant, "j": journeys[1][0]})
    c.execute(text("ANALYZE auditcore.journey_document_extracted_fields"))
    c.execute(text("ANALYZE auditcore.evidence"))

    def plan(sql: str, params: dict) -> str:
        return "\n".join(str(r[0]) for r in c.execute(text("EXPLAIN " + sql), params).all())

    sharing = plan(dbd._SHARING_JOURNEYS_SQL, {
        "tenant_id": tenant, "journey_id": journey, "pan_digits": "1234", "aadhaar": "234567890123",
        "mobile": "9876543210", "pincode": "751001", "surname_like": "%SAHOO%", "relative_surname_like": "%MOHANTY%"})
    for index in ("ix_jdef_identity_digits", "ix_jdef_phone_tail", "ix_jdef_person_names_trgm",
                  "ix_jdef_identity_odd_values"):
        assert index in sharing, f"{index} is not used:\n{sharing}"
    assert "Seq Scan on journey_document_extracted_fields" not in sharing, sharing

    numbers = plan(dbd._SHARED_NUMBERS_SQL, {
        "tenant_id": tenant, "journey_id": journey, "dealer_id": dealer, "chassis": ["12345678"],
        "bookings": ["B1348698"], "receipts": ["RCPT001"]})
    for index in ("ix_jdef_booking_receipt_number", "ix_jdef_chassis_tail"):
        assert index in numbers, f"{index} is not used:\n{numbers}"
    assert "Seq Scan on journey_document_extracted_fields" not in numbers, numbers


def test_the_indexes_hold_the_fields_and_the_chassis_length_the_lookups_use(project) -> None:
    """The statement and the index must name the same fields, or Postgres cannot use the index."""
    c, _tenant, _journeys = project
    definitions = dict(c.execute(text("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'auditcore' "
                                      "AND indexname LIKE 'ix_jdef_%'")).all())
    assert len(definitions) == 6
    for key in (*dbd._NAME_FIELDS.values(), *dbd._RELATIONSHIP_NAME_FIELDS):
        assert f"'{key}'" in definitions["ix_jdef_person_names_trgm"], key
    for key in dbd._NUMBER_FIELDS:
        assert f"'{key}'" in definitions["ix_jdef_identity_odd_values"], key
    assert f", {dbd._CHASSIS_TAIL})" in definitions["ix_jdef_chassis_tail"]
