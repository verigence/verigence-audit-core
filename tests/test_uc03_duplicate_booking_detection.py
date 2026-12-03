from __future__ import annotations

import json
import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy import text as sa_text

from audit_core import uc03_duplicate_booking_detection as dbd


@pytest.fixture
def two_journeys():
    """Two journeys under one tenant -- the minimum shape this rule needs."""
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        pytest.skip("DATABASE_URL is required for duplicate-booking integration tests")
    engine = create_engine(database_url)
    suffix = uuid4().hex[:10]
    tenant_id = f"tenant-dbd-{suffix}"
    with engine.begin() as c:
        category_id = c.execute(
            text("INSERT INTO auditcore.product_categories (category_code, category_name) "
                 "VALUES (:c, 'V') RETURNING product_category_id"),
            {"c": f"DBD-CAT-{suffix}"},
        ).scalar_one()
        oem_id = c.execute(
            text("INSERT INTO auditcore.oems (oem_code, oem_name) VALUES (:c, 'O') RETURNING oem_id"),
            {"c": f"DBD-OEM-{suffix}"},
        ).scalar_one()
        c.execute(
            text("""INSERT INTO auditcore.projects
                (tenant_id, project_code, project_name, oem_id, product_category_id,
                 effective_start_date, timezone_name, project_status)
                VALUES (:t, :pc, 'DBD', :o, :cat, CURRENT_DATE - 1, 'Asia/Kolkata', 'ACTIVE')"""),
            {"t": tenant_id, "pc": f"DBD-{suffix}", "o": oem_id, "cat": category_id},
        )
        dealer_id = c.execute(
            text("INSERT INTO auditcore.dealers (tenant_id, dealer_code, dealer_name) "
                 "VALUES (:t, :c, 'D') RETURNING dealer_id"),
            {"t": tenant_id, "c": f"DBD-D-{suffix}"},
        ).scalar_one()
        outlet_id = c.execute(
            text("INSERT INTO auditcore.dealer_outlets (tenant_id, dealer_id, outlet_code, outlet_name) "
                 "VALUES (:t, :d, :c, 'O') RETURNING outlet_id"),
            {"t": tenant_id, "d": dealer_id, "c": f"DBD-O-{suffix}"},
        ).scalar_one()

        def _journey(ref_suffix: str):
            customer_id = c.execute(
                text("""INSERT INTO auditcore.customers
                    (tenant_id, dealer_id, outlet_id, customer_type_code, display_name)
                    VALUES (:t, :d, :o, 'INDIVIDUAL', 'C') RETURNING customer_id"""),
                {"t": tenant_id, "d": dealer_id, "o": outlet_id},
            ).scalar_one()
            return c.execute(
                text("""INSERT INTO auditcore.journeys
                    (tenant_id, dealer_id, outlet_id, customer_id, journey_reference)
                    VALUES (:t, :d, :o, :cu, :r) RETURNING journey_id"""),
                {"t": tenant_id, "d": dealer_id, "o": outlet_id, "cu": customer_id, "r": f"DBD-J-{ref_suffix}"},
            ).scalar_one()

        journey_a = _journey(f"{suffix}-A")
        journey_b = _journey(f"{suffix}-B")
    engine.dispose()
    engine = create_engine(database_url)
    with engine.begin() as c:
        c.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        c.tenant_id = tenant_id  # type: ignore[attr-defined]
        c.journey_a = journey_a  # type: ignore[attr-defined]
        c.journey_b = journey_b  # type: ignore[attr-defined]
        yield c
    engine.dispose()


def _set_field(c, *, journey_id, document_type_key, field_key, value) -> None:
    # Replace, don't add a competing row -- two rows for the same
    # (journey_id, field_key) with identical confidence and a tied
    # updated_at_utc (same transaction) would make "latest" undefined.
    c.execute(
        text(
            "DELETE FROM auditcore.journey_document_extracted_fields "
            "WHERE tenant_id=:t AND journey_id=:j AND field_key=:fk"
        ),
        {"t": c.tenant_id, "j": journey_id, "fk": field_key},
    )
    c.execute(
        text(
            """
            INSERT INTO auditcore.journey_document_extracted_fields (
                tenant_id, journey_id, evidence_id, di_document_id,
                source_fact_ref, source_fact_version, stage_code,
                source_document_type_key, source_canonical_field_id, field_key,
                extracted_value, effective_value, confidence_score, is_modified
            ) VALUES (
                :t, :j, NULL, :doc,
                NULL, 1, 'BOOKING',
                :dtk, NULL, :fk,
                CAST(:v AS jsonb), CAST(:v AS jsonb), 0.95, false
            )
            """
        ),
        {"t": c.tenant_id, "j": journey_id, "doc": uuid4(), "dtk": document_type_key,
         "fk": field_key, "v": json.dumps(value)},
    )


def _assert_exactly_one_flagged_as_duplicate_of_the_other(c) -> None:
    """Both journeys were created in the same transaction (Postgres's now()
    is transaction-start time), so this exercises the journey_id tiebreaker
    rather than assuming a fixed 'a is earlier' ordering -- run the check
    from both sides and confirm exactly one flags the other, consistently."""
    result_a = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="",
    )
    result_b = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="",
    )
    a_findings = _open_findings(c, c.journey_a)
    b_findings = _open_findings(c, c.journey_b)
    assert (result_a["raised"], result_b["raised"]) in {(0, 1), (1, 0)}
    if result_a["raised"] == 1:
        assert a_findings[0]["rule_key"] == f"DUPLICATE_BOOKING:{c.journey_b}"
        assert b_findings == []
    else:
        assert b_findings[0]["rule_key"] == f"DUPLICATE_BOOKING:{c.journey_a}"
        assert a_findings == []


def _open_findings(c, journey_id) -> list[dict]:
    return [
        dict(row)
        for row in c.execute(
            text("SELECT audit_finding_id, rule_key, severity, description FROM auditcore.audit_findings "
                 "WHERE tenant_id=:t AND journey_id=:j AND finding_type_code='DUPLICATE_BOOKING' "
                 "AND finding_status IN ('OPEN','ACKNOWLEDGED')"),
            {"t": c.tenant_id, "j": journey_id},
        ).mappings().all()
    ]


def test_no_identity_data_yet_is_a_noop(two_journeys) -> None:
    c = two_journeys
    result = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="",
    )
    assert result == {"raised": 0, "resolved": 0, "examined": 0}


def test_exact_pan_match_flags_exactly_one_journey_as_the_others_duplicate(two_journeys) -> None:
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="pan_card", field_key="pan_number", value="ABCDE1234F")
    _set_field(c, journey_id=c.journey_b, document_type_key="pan_card", field_key="pan_number", value="ABCDE1234F")

    # Neither has a confirmed minimum booking amount, and both journeys were
    # created in the same transaction (tied created_at_utc) -- exercises the
    # journey_id tiebreaker rather than assuming a fixed winner.
    _assert_exactly_one_flagged_as_duplicate_of_the_other(c)


def test_exact_aadhaar_match_flags_exactly_one_journey_as_the_others_duplicate(two_journeys) -> None:
    c = two_journeys
    # A real Aadhaar: UIDAI issues none beginning 0 or 1, so the old fixture
    # ("123456789012") is now correctly rejected as not an Aadhaar at all.
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="aadhaar_number", value="234567890123")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="aadhaar_number", value="234567890123")

    _assert_exactly_one_flagged_as_duplicate_of_the_other(c)


def test_different_pan_and_dissimilar_name_does_not_flag(two_journeys) -> None:
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="pan_card", field_key="pan_number", value="AAAAA1111A")
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="aadhaar_name", value="Sanjaya Kumar Mohanty")
    _set_field(c, journey_id=c.journey_b, document_type_key="pan_card", field_key="pan_number", value="BBBBB2222B")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="aadhaar_name", value="Priya Nair")

    result = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="",
    )
    assert result["raised"] == 0
    assert _open_findings(c, c.journey_b) == []


def test_fuzzy_name_and_matching_pincode_flags_a_duplicate(two_journeys) -> None:
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="aadhaar_name", value="Sanjaya Kumar Mohanty")
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="address_pincode", value="751001")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="aadhaar_name", value="Sanjay Kumar Mohanty")  # minor OCR variant
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="address_pincode", value="751001")

    _assert_exactly_one_flagged_as_duplicate_of_the_other(c)


def test_matching_name_without_matching_pincode_does_not_flag(two_journeys) -> None:
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="aadhaar_name", value="Sanjaya Kumar Mohanty")
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="address_pincode", value="751001")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="aadhaar_name", value="Sanjaya Kumar Mohanty")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="address_pincode", value="560001")

    result = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="",
    )
    assert result["raised"] == 0


def _set_booking_confirm_date(c, *, journey_id, confirm_date: str) -> None:
    """The real "who paid the minimum booking amount, and on what date"
    signal -- normally written by evaluate_minimum_booking_payment(), set
    directly here since these tests don't run a full receipt pipeline."""
    c.execute(
        text(
            """
            INSERT INTO auditcore.journey_stage_states (
                tenant_id, journey_id, stage_code, business_status,
                audit_state, audit_status, first_started_at_utc,
                latest_activity_at_utc, version_no,
                booking_confirm_date, booking_confirmed_at_utc
            ) VALUES (
                :t, :j, 'BOOKING', 'BOOKING_IN_PROGRESS',
                'IN_PROGRESS', 'NOT_EVALUATED', now(), now(), 1,
                :confirm_date, now()
            )
            ON CONFLICT (tenant_id, journey_id, stage_code)
            DO UPDATE SET booking_confirm_date = EXCLUDED.booking_confirm_date
            """
        ),
        {"t": c.tenant_id, "j": journey_id, "confirm_date": confirm_date},
    )


def test_only_one_side_having_paid_the_minimum_wins_originality_over_creation_order(two_journeys) -> None:
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="pan_card", field_key="pan_number", value="CCCCC3333C")
    _set_field(c, journey_id=c.journey_b, document_type_key="pan_card", field_key="pan_number", value="CCCCC3333C")

    # journey_a was created first, but journey_b actually reached its
    # minimum booking amount (journey_a hasn't paid anything toward it yet)
    # -- journey_b should hold the booking despite being created later.
    _set_booking_confirm_date(c, journey_id=c.journey_b, confirm_date="2026-01-15")

    result_a = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="",
    )
    assert result_a["raised"] == 1
    assert _open_findings(c, c.journey_a)[0]["rule_key"] == f"DUPLICATE_BOOKING:{c.journey_b}"

    result_b = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="",
    )
    assert result_b["raised"] == 0
    assert _open_findings(c, c.journey_b) == []


def test_earlier_of_two_payment_dates_wins_originality_regardless_of_creation_order(two_journeys) -> None:
    """The exact enhancement requested: not just "confirmed or not", but
    whichever journey actually paid the minimum booking amount EARLIER --
    even when both sides have since reached it."""
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="pan_card", field_key="pan_number", value="GGGGG7777G")
    _set_field(c, journey_id=c.journey_b, document_type_key="pan_card", field_key="pan_number", value="GGGGG7777G")

    # journey_a was created first and confirmed second -- journey_b's
    # earlier payment date should still win, overriding creation order.
    _set_booking_confirm_date(c, journey_id=c.journey_a, confirm_date="2026-02-01")
    _set_booking_confirm_date(c, journey_id=c.journey_b, confirm_date="2026-01-01")

    result_a = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="",
    )
    assert result_a["raised"] == 1
    duplicate = _open_findings(c, c.journey_a)[0]
    assert duplicate["rule_key"] == f"DUPLICATE_BOOKING:{c.journey_b}"

    result_b = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="",
    )
    assert result_b["raised"] == 0
    assert _open_findings(c, c.journey_b) == []


def _set_buyer_gstin(c, *, journey_id, gstin: str, document_type_key: str = "tax_invoice_dms",
                     seller_gstin: str | None = None) -> None:
    """A customer invoice on file (live evidence) with the buyer's GSTIN."""
    doc = uuid4()
    c.execute(
        text(
            """
            INSERT INTO auditcore.evidence (tenant_id, journey_id, customer_id, di_subject_id, di_document_id,
                                            document_type_key, evidence_purpose, process_area, association_status)
            SELECT tenant_id, journey_id, customer_id, :s, :doc, :dtk, 'JOURNEY_DOCUMENT', 'DELIVERY', 'ACTIVE'
            FROM auditcore.journeys WHERE tenant_id = :t AND journey_id = :j
            """
        ),
        {"t": c.tenant_id, "j": journey_id, "s": uuid4(), "doc": doc, "dtk": document_type_key},
    )
    c.execute(
        text(
            """
            INSERT INTO auditcore.invoice_review_values (
                tenant_id, journey_id, source_di_document_id, document_type_key,
                buyer_gstin, seller_gstin, reviewed_by_actor_id
            ) VALUES (:t, :j, :doc, :dtk, :gstin, :seller, 'test-actor')
            """
        ),
        {"t": c.tenant_id, "j": journey_id, "doc": doc, "dtk": document_type_key, "gstin": gstin,
         "seller": seller_gstin},
    )


def test_exact_gst_match_flags_as_high_probability(two_journeys) -> None:
    """Product owner 2026-10-28: same GSTIN is a high-probability duplicate."""
    c = two_journeys
    _set_buyer_gstin(c, journey_id=c.journey_a, gstin="27ABCDE1234F1Z5")
    _set_buyer_gstin(c, journey_id=c.journey_b, gstin="27ABCDE1234F1Z5")
    # Neither journey has any journey_document_extracted_fields row yet --
    # GST alone (from invoice_review_values) must still be enough to compare.
    _set_field(c, journey_id=c.journey_a, document_type_key="booking_form", field_key="customer_phone", value="9999999999")

    result_a = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="",
    )
    result_b = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="",
    )
    findings = _open_findings(c, c.journey_a) + _open_findings(c, c.journey_b)
    assert len(findings) == 1
    assert findings[0]["severity"] == "CRITICAL"
    assert (result_a["raised"], result_b["raised"]) in {(0, 1), (1, 0)}


def test_exact_mobile_match_flags_as_high_probability(two_journeys) -> None:
    """Product owner 2026-10-28: same mobile is a high-probability duplicate."""
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="booking_form", field_key="customer_phone", value="+91 98765 43210")
    _set_field(c, journey_id=c.journey_b, document_type_key="booking_form", field_key="customer_phone", value="09876543210")

    _assert_exactly_one_flagged_as_duplicate_of_the_other(c)
    findings = _open_findings(c, c.journey_a) + _open_findings(c, c.journey_b)
    assert findings[0]["severity"] == "CRITICAL"


def test_the_same_mobile_at_another_dealership_is_a_less_probable_duplicate(two_journeys) -> None:
    """Product owner 2026-11-04: "if the mobile number is same only across different dealership
    that should also be considered under duplicate booking with some less probability"."""
    c = two_journeys
    other_dealer = c.execute(
        text("INSERT INTO auditcore.dealers (tenant_id, dealer_code, dealer_name) "
             "VALUES (:t, :c, 'D2') RETURNING dealer_id"), {"t": c.tenant_id, "c": f"DBD-D2-{uuid4().hex[:6]}"},
    ).scalar_one()
    other_outlet = c.execute(
        text("INSERT INTO auditcore.dealer_outlets (tenant_id, dealer_id, outlet_code, outlet_name) "
             "VALUES (:t, :d, :c, 'O2') RETURNING outlet_id"),
        {"t": c.tenant_id, "d": other_dealer, "c": f"DBD-O2-{uuid4().hex[:6]}"},
    ).scalar_one()
    c.execute(text("UPDATE auditcore.journeys SET dealer_id=:d, outlet_id=:o WHERE tenant_id=:t AND journey_id=:j"),
              {"d": other_dealer, "o": other_outlet, "t": c.tenant_id, "j": c.journey_b})
    _set_field(c, journey_id=c.journey_a, document_type_key="booking_form", field_key="customer_phone", value="+91 98765 43210")
    _set_field(c, journey_id=c.journey_b, document_type_key="booking_form", field_key="customer_phone", value="09876543210")

    _assert_exactly_one_flagged_as_duplicate_of_the_other(c)
    [finding] = [f for f in _findings_with_basis(c) if f["finding_status"] != "VOIDED"]
    assert finding["severity"] == "LOW"
    assert finding["raised"]["matchBasis"] == "MOBILE_OTHER_DEALERSHIP"
    assert finding["raised"]["matchConfidencePercent"] == 40


def _model_on(c, journey_id, model: str = "XUV700") -> None:
    c.execute(
        text("INSERT INTO auditcore.journey_products (tenant_id, journey_id, product_sku_id, model_name_snapshot, "
             "variant_name_snapshot, selection_status, selection_method, selection_source) "
             "VALUES (:t, :j, NULL, :m, NULL, NULL, 'TEST', 'EVIDENCE')"),
        {"t": c.tenant_id, "j": journey_id, "m": model},
    )


def test_customer_matches_relative_on_other_booking_flags_as_probable(two_journeys) -> None:
    """Product owner 2026-10-28: a probable case, not a high-probability one."""
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="aadhaar_name", value="Ramesh Gupta")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="aadhaar_relationship_name", value="Ramesh Gupta")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="aadhaar_name", value="Sunita Gupta")
    # 2026-11-17: only for one model, and only against a booking not yet at delivery.
    _model_on(c, c.journey_a)
    _model_on(c, c.journey_b)

    _assert_exactly_one_flagged_as_duplicate_of_the_other(c)
    findings = _open_findings(c, c.journey_a) + _open_findings(c, c.journey_b)
    assert findings[0]["severity"] == "MEDIUM"


def test_a_relative_booking_another_model_is_not_flagged(two_journeys) -> None:
    """Product owner 2026-11-17: a relative's name and the same model."""
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="aadhaar_name", value="Ramesh Gupta")
    _set_field(c, journey_id=c.journey_b, document_type_key="pan_card", field_key="pan_father_name", value="Ramesh Gupta")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="aadhaar_name", value="Sunita Gupta")
    _model_on(c, c.journey_a, "XUV700")
    _model_on(c, c.journey_b, "THAR")
    _sync_both(c)
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_relative_booking_needs_one_model_and_no_vehicle_on_the_other() -> None:
    empty = {"B": set(), "R": set(), "C": set(), "M": set()}
    assert dbd.relative_booking({**empty, "M": {"XUV700"}}, {**empty, "M": {"XUV700"}})
    assert not dbd.relative_booking({**empty, "M": {"XUV700"}}, {**empty, "M": {"THAR"}})
    assert not dbd.relative_booking({**empty, "M": {"XUV700"}}, empty)  # no model known
    # the other already has its vehicle: delivery documents, not a booking
    assert not dbd.relative_booking({**empty, "M": {"XUV700"}}, {**empty, "M": {"XUV700"}, "C": {"KT1H73515"}})


def test_surname_and_pincode_alone_no_longer_pairs_two_bookings(two_journeys) -> None:
    """Product owner 19 Nov 2026: a shared surname and pincode does not identify a
    customer (one Barik booking was "matched" by four different Bariks)."""
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="aadhaar_name", value="Ramesh Gupta")
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="address_pincode", value="110001")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="aadhaar_name", value="Priya Gupta")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="address_pincode", value="110001")

    for j in (c.journey_a, c.journey_b):
        dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=j, correlation_id="")
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_a_similar_address_alone_no_longer_pairs_two_bookings(two_journeys) -> None:
    """Product owner 2026-10-28: a similar address is not one of the duplicate rules."""
    c = two_journeys
    address = "Flat 402, Sunrise Apartments, MG Road, Near City Mall, Bengaluru"
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="aadhaar_address", value=address)
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="aadhaar_address", value=address + ", Karnataka")

    result = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="",
    )
    assert result["raised"] == 0


def test_a_finding_raised_at_the_old_level_is_raised_again_at_the_new_one(two_journeys) -> None:
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="aadhaar_name", value="Ramesh Gupta")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="aadhaar_relationship_name", value="Ramesh Gupta")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="aadhaar_name", value="Sunita Gupta")
    _model_on(c, c.journey_a)
    _model_on(c, c.journey_b)
    _assert_exactly_one_flagged_as_duplicate_of_the_other(c)
    # As raised before 2026-10-28.
    c.execute(text("UPDATE auditcore.audit_findings SET severity = 'CRITICAL' WHERE tenant_id = :t "
                   "AND finding_type_code = 'DUPLICATE_BOOKING' AND finding_status = 'OPEN'"),
              {"t": c.tenant_id})
    for journey_id in (c.journey_a, c.journey_b):
        dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=journey_id, correlation_id="")
    findings = _open_findings(c, c.journey_a) + _open_findings(c, c.journey_b)
    assert [f["severity"] for f in findings] == ["MEDIUM"]


def test_dissimilar_address_does_not_flag(two_journeys) -> None:
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="aadhaar_address", value="Flat 402, Sunrise Apartments, MG Road, Bengaluru")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="aadhaar_address", value="Plot 17, Sector 21, Gurugram, Haryana")

    result = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="",
    )
    assert result["raised"] == 0


def test_pan_match_wins_over_a_coincidental_mobile_match(two_journeys) -> None:
    """Strongest applicable basis wins -- a pair is never flagged twice."""
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="pan_card", field_key="pan_number", value="FFFFF6666F")
    _set_field(c, journey_id=c.journey_a, document_type_key="booking_form", field_key="customer_phone", value="9123456789")
    _set_field(c, journey_id=c.journey_b, document_type_key="pan_card", field_key="pan_number", value="FFFFF6666F")
    _set_field(c, journey_id=c.journey_b, document_type_key="booking_form", field_key="customer_phone", value="9123456789")

    _assert_exactly_one_flagged_as_duplicate_of_the_other(c)
    findings = _open_findings(c, c.journey_a) + _open_findings(c, c.journey_b)
    assert len(findings) == 1
    assert findings[0]["severity"] == "CRITICAL"


def test_pairing_that_no_longer_matches_self_heals(two_journeys) -> None:
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="pan_card", field_key="pan_number", value="DDDDD4444D")
    _set_field(c, journey_id=c.journey_b, document_type_key="pan_card", field_key="pan_number", value="DDDDD4444D")

    # Find whichever journey the tiebreaker actually flagged as the
    # duplicate -- both were created in the same transaction (tied
    # created_at_utc), so this isn't assumed to be a fixed side.
    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="")
    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="")
    duplicate_journey = c.journey_a if _open_findings(c, c.journey_a) else c.journey_b
    assert _open_findings(c, duplicate_journey)

    # A correction shows these are two different PANs after all.
    _set_field(c, journey_id=duplicate_journey, document_type_key="pan_card", field_key="pan_number", value="EEEEE5555E")
    result2 = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=duplicate_journey, correlation_id="",
    )
    assert result2["resolved"] == 1
    assert _open_findings(c, duplicate_journey) == []


def _sync_both(c) -> None:
    for journey_id in (c.journey_a, c.journey_b):
        dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=journey_id, correlation_id="")


def _findings_with_basis(c) -> list[dict]:
    return [
        dict(row)
        for row in c.execute(
            text("""
                SELECT f.audit_finding_id, f.journey_id, f.finding_status, f.severity,
                       (SELECT e.safe_payload FROM auditcore.audit_finding_events e
                         WHERE e.tenant_id=f.tenant_id AND e.audit_finding_id=f.audit_finding_id
                           AND e.event_type='RAISED' ORDER BY e.occurred_at_utc LIMIT 1) AS raised
                FROM auditcore.audit_findings f
                WHERE f.tenant_id=:t AND f.finding_type_code='DUPLICATE_BOOKING'
                ORDER BY f.created_at_utc, (f.finding_status <> 'VOIDED'), f.audit_finding_id"""),
            {"t": c.tenant_id},
        ).mappings().all()
    ]


def _mobile_then_pan(c) -> None:
    for journey_id in (c.journey_a, c.journey_b):
        _set_field(c, journey_id=journey_id, document_type_key="booking_form", field_key="customer_phone", value="9123456789")
    _sync_both(c)


def _add_pan(c) -> None:
    for journey_id in (c.journey_a, c.journey_b):
        _set_field(c, journey_id=journey_id, document_type_key="pan_card", field_key="pan_number", value="GGGGG7777G")


def test_an_open_finding_raised_on_a_weaker_basis_is_raised_again_on_the_stronger_one(two_journeys) -> None:
    c = two_journeys
    _mobile_then_pan(c)
    [first] = _findings_with_basis(c)
    assert first["finding_status"] == "OPEN" and first["severity"] == "CRITICAL"
    assert first["raised"]["matchBasis"] == "MOBILE" and first["raised"]["matchConfidencePercent"] == 95

    _add_pan(c)  # the PAN cards were read afterwards and match too
    _sync_both(c)
    old, new = _findings_with_basis(c)
    assert old["audit_finding_id"] == first["audit_finding_id"] and old["finding_status"] == "VOIDED"
    assert new["finding_status"] == "OPEN" and new["severity"] == "CRITICAL"
    assert new["raised"]["matchBasis"] == "PAN" and new["raised"]["matchConfidencePercent"] == 100  # the mobile too (2026-11-17)
    assert new["journey_id"] == first["journey_id"]  # still the same journey flagged as the duplicate
    event = c.execute(
        text("SELECT safe_payload FROM auditcore.audit_finding_events WHERE tenant_id=:t "
             "AND audit_finding_id=:f AND event_type='VOIDED'"),
        {"t": c.tenant_id, "f": first["audit_finding_id"]},
    ).scalar_one()
    assert event["previousBasis"] == "MOBILE" and event["currentBasis"] == "PAN"

    _sync_both(c)  # idempotent: nothing more is voided or raised
    assert [f["audit_finding_id"] for f in _findings_with_basis(c)] == [old["audit_finding_id"], new["audit_finding_id"]]
    assert len(_open_findings(c, new["journey_id"])) == 1


def test_a_finding_the_team_lead_acknowledged_is_left_as_it_is(two_journeys) -> None:
    c = two_journeys
    _mobile_then_pan(c)
    [first] = _findings_with_basis(c)
    c.execute(
        text("UPDATE auditcore.audit_findings SET finding_status='ACKNOWLEDGED' "
             "WHERE tenant_id=:t AND audit_finding_id=:f"),
        {"t": c.tenant_id, "f": first["audit_finding_id"]},
    )
    _add_pan(c)
    _sync_both(c)
    [only] = _findings_with_basis(c)
    assert only["audit_finding_id"] == first["audit_finding_id"] and only["finding_status"] == "ACKNOWLEDGED"
    assert only["raised"]["matchBasis"] == "MOBILE"


def test_a_failure_while_refreshing_leaves_the_finding_and_never_raises(two_journeys, monkeypatch) -> None:
    c = two_journeys
    _mobile_then_pan(c)
    [first] = _findings_with_basis(c)
    _add_pan(c)

    original = c.execute
    def failing(statement, *args, **kwargs):
        if "SET finding_status = 'VOIDED'" in str(statement):
            raise RuntimeError("boom")
        return original(statement, *args, **kwargs)
    monkeypatch.setattr(c, "execute", failing)
    _sync_both(c)
    monkeypatch.setattr(c, "execute", original)
    [only] = _findings_with_basis(c)
    assert only["audit_finding_id"] == first["audit_finding_id"] and only["finding_status"] == "OPEN"


def test_a_pair_carries_one_finding_after_the_booking_dates_change(two_journeys) -> None:
    """DEV 2026-10-20 (UTK-SU-261020-004 / -001): each side named the other as
    the original -- the first finding was raised when the other side's (misread)
    booking date was earlier, and stayed open after the dates changed."""
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="pan_card", field_key="pan_number", value="HHHHH8888H")
    _set_field(c, journey_id=c.journey_b, document_type_key="pan_card", field_key="pan_number", value="HHHHH8888H")
    _set_booking_confirm_date(c, journey_id=c.journey_b, confirm_date="2020-10-13")
    _set_booking_confirm_date(c, journey_id=c.journey_a, confirm_date="2026-10-10")
    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="")
    assert len(_open_findings(c, c.journey_a)) == 1

    # journey_b's misread date is taken back: journey_a now holds the booking.
    _set_booking_confirm_date(c, journey_id=c.journey_b, confirm_date=None)
    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="")
    assert len(_open_findings(c, c.journey_b)) == 1
    assert _open_findings(c, c.journey_a) == []


def _raised_payload(c) -> dict:
    """The RAISED payload of the single DUPLICATE_BOOKING finding in play."""
    return c.execute(
        sa_text(
            """
            SELECT e.safe_payload
            FROM auditcore.audit_finding_events e
            JOIN auditcore.audit_findings f
              ON f.tenant_id = e.tenant_id AND f.audit_finding_id = e.audit_finding_id
            WHERE e.tenant_id = :t AND e.event_type = 'RAISED'
              AND f.finding_type_code = 'DUPLICATE_BOOKING'
              AND f.finding_status IN ('OPEN', 'ACKNOWLEDGED')
            ORDER BY e.occurred_at_utc DESC LIMIT 1
            """
        ),
        {"t": c.tenant_id},
    ).scalar_one()


# ── a placeholder is not an identifier (2026-10-23) ──────────────────────────
def test_a_placeholder_buyer_gstin_never_pairs_two_bookings(two_journeys) -> None:
    """The reported bug: an individual buying a Thar was paired with an LLP
    on "GSTIN · 75%", because the Tax Invoice of each carried "No" in the
    buyer GSTIN field. Two absences are not a match."""
    c = two_journeys
    _set_buyer_gstin(c, journey_id=c.journey_a, gstin="No")
    _set_buyer_gstin(c, journey_id=c.journey_b, gstin="No")
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="aadhaar_name", value="Ramesh Gupta")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="aadhaar_name", value="Giftsy Corporates")

    result_a = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="",
    )
    result_b = dbd.sync_duplicate_booking_detection(
        c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="",
    )
    assert (result_a["raised"], result_b["raised"]) == (0, 0)
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_a_malformed_gstin_is_not_a_gstin(two_journeys) -> None:
    """A bare number in the buyer GSTIN field is not a GSTIN, however
    identical the two sides are."""
    c = two_journeys
    _set_buyer_gstin(c, journey_id=c.journey_a, gstin="123456")
    _set_buyer_gstin(c, journey_id=c.journey_b, gstin="123456")

    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="")
    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="")
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_placeholder_pan_and_aadhaar_never_pair_two_bookings(two_journeys) -> None:
    c = two_journeys
    for journey_id in (c.journey_a, c.journey_b):
        _set_field(c, journey_id=journey_id, document_type_key="pan_card", field_key="pan_number", value="NA")
        _set_field(c, journey_id=journey_id, document_type_key="aadhaar", field_key="aadhaar_number", value="000000000000")

    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="")
    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="")
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_a_placeholder_address_and_pincode_never_pair_two_bookings(two_journeys) -> None:
    """"NA" equals "NA" exactly, which used to raise SIMILAR_ADDRESS; and
    "000000" is not a pincode."""
    c = two_journeys
    for journey_id in (c.journey_a, c.journey_b):
        _set_field(c, journey_id=journey_id, document_type_key="aadhaar", field_key="aadhaar_address", value="NA")
        _set_field(c, journey_id=journey_id, document_type_key="aadhaar", field_key="address_pincode", value="000000")
        _set_field(c, journey_id=journey_id, document_type_key="aadhaar", field_key="aadhaar_name", value="Ramesh Gupta")

    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="")
    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="")
    # The names do match each other, but with no usable pincode there is no
    # NAME_AND_ADDRESS basis, and the placeholder address raises nothing.
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_a_repeated_digit_mobile_is_not_a_mobile(two_journeys) -> None:
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="booking_form", field_key="customer_phone", value="9999999999")
    _set_field(c, journey_id=c.journey_b, document_type_key="booking_form", field_key="customer_phone", value="9999999999")

    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="")
    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="")
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_a_real_gstin_still_pairs_and_records_what_matched(two_journeys) -> None:
    """The genuine case still works, and now carries its evidence."""
    c = two_journeys
    _set_buyer_gstin(c, journey_id=c.journey_a, gstin="27ABCDE1234F1Z5")
    _set_buyer_gstin(c, journey_id=c.journey_b, gstin="27abcde1234f1z5")  # case/spacing normalised

    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="")
    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="")
    findings = _open_findings(c, c.journey_a) + _open_findings(c, c.journey_b)
    assert len(findings) == 1

    payload = _raised_payload(c)
    fields = payload["matchedFields"]
    assert [f["field"] for f in fields] == ["gst"]
    assert fields[0]["label"] == "Buyer GSTIN"
    assert fields[0]["thisValue"] == "27ABCDE1234F1Z5" and fields[0]["otherValue"] == "27ABCDE1234F1Z5"
    assert fields[0]["exact"] is True


def test_matched_fields_mask_a_pan(two_journeys) -> None:
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="pan_card", field_key="pan_number", value="ABCDE1234F")
    _set_field(c, journey_id=c.journey_b, document_type_key="pan_card", field_key="pan_number", value="ABCDE1234F")

    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="")
    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="")
    assert len(_open_findings(c, c.journey_a) + _open_findings(c, c.journey_b)) == 1
    payload = _raised_payload(c)
    (field,) = payload["matchedFields"]
    # Last four only: enough to recognise the document, not to copy it down.
    assert field["thisValue"] == "XXXXXX234F"


def test_an_open_finding_on_a_placeholder_resolves_itself(two_journeys) -> None:
    """The findings already raised on "No" must clear themselves once the
    value stops counting -- nobody should have to close them by hand."""
    c = two_journeys
    _set_buyer_gstin(c, journey_id=c.journey_a, gstin="27ABCDE1234F1Z5")
    _set_buyer_gstin(c, journey_id=c.journey_b, gstin="27ABCDE1234F1Z5")
    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="")
    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="")
    assert len(_open_findings(c, c.journey_a) + _open_findings(c, c.journey_b)) == 1

    for journey_id in (c.journey_a, c.journey_b):
        c.execute(
            sa_text("UPDATE auditcore.invoice_review_values SET buyer_gstin = 'No' "
                    "WHERE tenant_id = :t AND journey_id = :j"),
            {"t": c.tenant_id, "j": journey_id},
        )
    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="")
    dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_b, correlation_id="")
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_the_dealers_own_gstin_never_pairs_two_bookings(two_journeys) -> None:
    """Utkal Automobiles' GSTIN read as the buyer's paired two customers (2026-10-28):
    a GSTIN carrying a dealer's PAN, or one off a wholesale invoice, is not the customer's."""
    c = two_journeys
    dealer = "21AAACU2665C1ZV"
    _set_buyer_gstin(c, journey_id=c.journey_a, gstin=dealer, seller_gstin=dealer)
    _set_buyer_gstin(c, journey_id=c.journey_b, gstin=dealer)
    for journey_id in (c.journey_a, c.journey_b):
        assert dbd.sync_duplicate_booking_detection(
            c, tenant_id=c.tenant_id, journey_id=journey_id, correlation_id="")["raised"] == 0


def test_a_wholesale_invoice_buyer_gstin_never_pairs_two_bookings(two_journeys) -> None:
    c = two_journeys
    for journey_id in (c.journey_a, c.journey_b):
        _set_buyer_gstin(c, journey_id=journey_id, gstin="27ABCDE1234F1Z5", document_type_key="wholesale_invoice")
    for journey_id in (c.journey_a, c.journey_b):
        assert dbd.sync_duplicate_booking_detection(
            c, tenant_id=c.tenant_id, journey_id=journey_id, correlation_id="")["raised"] == 0


def _take_out(c, journey_id, field_key: str) -> None:
    """The document the field was read from is another customer's file's,
    taken out of the booking (evidence FOREIGN, uc03_p2_file_identity)."""
    document_id = c.execute(
        text("SELECT di_document_id FROM auditcore.journey_document_extracted_fields "
             "WHERE tenant_id=:t AND journey_id=:j AND field_key=:fk"),
        {"t": c.tenant_id, "j": journey_id, "fk": field_key},
    ).scalar_one()
    customer_id = c.execute(text("SELECT customer_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
                            {"t": c.tenant_id, "j": journey_id}).scalar_one()
    requirement_id = c.execute(
        text("INSERT INTO auditcore.journey_document_requirements (tenant_id, journey_id, requirement_key, "
             "document_type_key, process_area, requirement_level) VALUES (:t, :j, 'pan_card', 'pan_card', "
             "'BOOKING', 'REQUIRED') RETURNING journey_document_requirement_id"),
        {"t": c.tenant_id, "j": journey_id},
    ).scalar_one()
    c.execute(
        text("INSERT INTO auditcore.evidence (tenant_id, journey_id, customer_id, journey_document_requirement_id, "
             "di_subject_id, di_document_id, document_type_key, evidence_purpose, process_area, association_status, "
             "pre_foreign_status) VALUES (:t, :j, :c, :r, :s, :d, 'pan_card', 'BOOKING_DOCUMENT', 'BOOKING', "
             "'FOREIGN', 'ACTIVE')"),
        {"t": c.tenant_id, "j": journey_id, "c": customer_id, "r": requirement_id, "s": uuid4(), "d": document_id},
    )


def test_a_document_taken_out_of_its_booking_never_pairs_two_bookings(two_journeys) -> None:
    """2026-11-01: a moved file's new booking (B) was paired with the booking
    it was taken out of (A) on the PAN of the very document taken out."""
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="pan_card", field_key="pan_number", value="FFFFF6666F")
    _set_field(c, journey_id=c.journey_b, document_type_key="pan_card", field_key="pan_number", value="FFFFF6666F")
    _sync_both(c)
    assert _open_findings(c, c.journey_a) or _open_findings(c, c.journey_b)
    _take_out(c, c.journey_a, "pan_number")
    _sync_both(c)
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_a_voided_copy_read_from_a_file_taken_out_never_pairs_two_bookings(two_journeys) -> None:
    """2026-11-01: the taken-out file's earlier reading (voided when its pages
    were grouped again) still carried the customer's Aadhaar and mobile."""
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="aadhaar", field_key="aadhaar_number",
               value="2345 6789 0123")
    _set_field(c, journey_id=c.journey_b, document_type_key="aadhaar", field_key="aadhaar_number",
               value="2345 6789 0123")
    _sync_both(c)
    assert _open_findings(c, c.journey_a) or _open_findings(c, c.journey_b)
    document_id = c.execute(
        text("SELECT di_document_id FROM auditcore.journey_document_extracted_fields "
             "WHERE tenant_id=:t AND journey_id=:j AND field_key='aadhaar_number'"),
        {"t": c.tenant_id, "j": c.journey_a},
    ).scalar_one()
    batch_id = uuid4()
    c.execute(
        text("INSERT INTO auditcore.p2_upload_batches (tenant_id, batch_id, journey_id, original_filename, "
             "content_type, size_bytes, page_count, original_object_key, batch_status, uploaded_by_actor_id, "
             "identity_status, identity_enforced_at_utc) VALUES (:t, :b, :j, 'other.pdf', 'application/pdf', 1, 1, "
             ":k, 'COMPLETED', 'pc', 'FOREIGN', now())"),
        {"t": c.tenant_id, "b": batch_id, "j": c.journey_a, "k": f"p2/{batch_id}"},
    )
    c.execute(
        text("INSERT INTO auditcore.p2_document_queue (tenant_id, batch_id, journey_id, page_number, page_sha256, "
             "page_object_key, client_upload_id, di_document_id, queue_status, business_stage) VALUES (:t, :b, :j, 1, "
             ":sha, :k, :c, :d, 'READY', 'BOOKING')"),
        {"t": c.tenant_id, "b": batch_id, "j": c.journey_a, "sha": uuid4().hex, "k": f"p2/{batch_id}/1",
         "c": f"p2-{uuid4().hex}", "d": document_id},
    )
    _sync_both(c)
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_a_pair_cleared_by_the_system_that_matches_again_is_raised_afresh(two_journeys) -> None:
    """2026-11-01: _machine_flag reused the RESOLVED finding, so a pair cleared
    once and matched again was counted as raised with no open finding, and its
    task read "The audit check failed." with nothing to show (UTK-RM-261019-002
    and five more). The system's clearing is voided and a fresh finding raised,
    with what matches now."""
    c = two_journeys
    for journey_id in (c.journey_a, c.journey_b):
        _set_field(c, journey_id=journey_id, document_type_key="pan_card", field_key="pan_number", value="HHHHH8888H")
    _sync_both(c)
    [first] = _findings_with_basis(c)
    duplicate = first["journey_id"]
    # A correction: the PANs differ after all -- cleared by the system.
    _set_field(c, journey_id=duplicate, document_type_key="pan_card", field_key="pan_number", value="JJJJJ9999J")
    _sync_both(c)
    [cleared] = _findings_with_basis(c)
    assert cleared["finding_status"] == "RESOLVED"
    # Read again as the same PAN: the pair matches again.
    _set_field(c, journey_id=duplicate, document_type_key="pan_card", field_key="pan_number", value="HHHHH8888H")
    result = dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=duplicate, correlation_id="")
    assert result["raised"] == 1
    old, new = _findings_with_basis(c)
    assert old["audit_finding_id"] == first["audit_finding_id"] and old["finding_status"] == "VOIDED"
    assert new["finding_status"] == "OPEN" and new["journey_id"] == duplicate
    assert new["raised"]["matchBasis"] == "PAN" and new["raised"]["matchedFields"]
    _sync_both(c)  # idempotent
    assert len(_findings_with_basis(c)) == 2 and len(_open_findings(c, duplicate)) == 1


def test_a_team_leads_verdict_on_a_pair_stands_when_it_matches_again(two_journeys) -> None:
    c = two_journeys
    for journey_id in (c.journey_a, c.journey_b):
        _set_field(c, journey_id=journey_id, document_type_key="pan_card", field_key="pan_number", value="KKKKK1111K")
    _sync_both(c)
    [first] = _findings_with_basis(c)
    c.execute(
        text("UPDATE auditcore.audit_findings SET finding_status='RESOLVED', disposition='FALSE_POSITIVE', "
             "resolved_by_actor_id='tl-1', resolved_at_utc=now() WHERE tenant_id=:t AND audit_finding_id=:f"),
        {"t": c.tenant_id, "f": first["audit_finding_id"]},
    )
    _sync_both(c)
    [only] = _findings_with_basis(c)
    assert only["audit_finding_id"] == first["audit_finding_id"] and only["finding_status"] == "RESOLVED"


# -------------------------------------- the same customer's other booking


def _number_on(c, journey_id, document_type_key: str, field_key: str, value: str) -> None:
    """A number read off an ACTIVE document of the booking."""
    document_id = uuid4()
    customer_id = c.execute(text("SELECT customer_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
                            {"t": c.tenant_id, "j": journey_id}).scalar_one()
    requirement_id = c.execute(
        text("INSERT INTO auditcore.journey_document_requirements (tenant_id, journey_id, requirement_key, "
             "document_type_key, process_area, requirement_level) VALUES (:t, :j, :k, :k, 'BOOKING', 'REQUIRED') "
             "RETURNING journey_document_requirement_id"),
        {"t": c.tenant_id, "j": journey_id, "k": f"{document_type_key}-{uuid4().hex[:6]}"},
    ).scalar_one()
    c.execute(
        text("INSERT INTO auditcore.evidence (tenant_id, journey_id, customer_id, journey_document_requirement_id, "
             "di_subject_id, di_document_id, document_type_key, evidence_purpose, process_area, association_status) "
             "VALUES (:t, :j, :c, :r, :s, :d, :dt, 'BOOKING_DOCUMENT', 'BOOKING', 'ACTIVE')"),
        {"t": c.tenant_id, "j": journey_id, "c": customer_id, "r": requirement_id, "s": uuid4(), "d": document_id,
         "dt": document_type_key},
    )
    c.execute(
        text("INSERT INTO auditcore.journey_document_extracted_fields (tenant_id, journey_id, evidence_id, "
             "di_document_id, source_fact_ref, source_fact_version, stage_code, source_document_type_key, "
             "source_canonical_field_id, field_key, extracted_value, effective_value, confidence_score, is_modified) "
             "VALUES (:t, :j, NULL, :d, NULL, 1, 'BOOKING', :dt, NULL, :fk, CAST(:v AS jsonb), CAST(:v AS jsonb), "
             "0.95, false)"),
        {"t": c.tenant_id, "j": journey_id, "d": document_id, "dt": document_type_key, "fk": field_key,
         "v": json.dumps(value)},
    )


def test_different_bookings_needs_differing_numbers_and_nothing_shared() -> None:
    empty = {"B": set(), "R": set(), "C": set(), "M": set()}
    a = {"B": {"OTF12145"}, "R": set(), "C": {"KT1H73515"[-8:]}}
    b = {"B": {"INV27P000339"}, "R": {"BRMM262704196"}, "C": {"KT5H16927"[-8:]}}
    assert dbd.different_bookings(a, b)  # Hrushikesh Mahanty's two pick-ups
    assert not dbd.different_bookings(a, {**b, "C": {"T1H73515"}})  # one chassis in common
    assert not dbd.different_bookings({**a, "R": {"X12345"}}, {**b, "R": {"X12345"}})  # one receipt in common
    assert not dbd.different_bookings(empty, b)  # nothing to compare: the pair stays
    assert not dbd.different_bookings({**empty, "R": {"R11111"}}, {**empty, "R": {"R22222"}})  # receipts alone
    # 2026-11-02: different models and nothing in common are different vehicles
    # (Saroj Kumar Panigrahi: an XEV 9S and an XUV 700) ...
    assert dbd.different_bookings({**empty, "R": {"KH3S2627"}, "M": {"XEV9S"}},
                                  {**empty, "B": {"B1334764"}, "M": {"XUV700"}})
    # ... but a shared number keeps a misread model in the pair (Monika Sahu)
    assert not dbd.different_bookings({**empty, "R": {"BRMM262709541"}, "M": {"XEV9S"}},
                                      {**empty, "R": {"BRMM262709541"}, "M": {"XUV700"}})
    # ... and the same model with nothing to compare stays
    assert not dbd.different_bookings({**empty, "M": {"XEV9S"}}, {**empty, "M": {"XEV9S"}})
    # ... and for a relative's name or a surname match (not the same customer) the model never decides
    assert not dbd.different_bookings({**empty, "M": {"XEV9S"}}, {**empty, "M": {"XUV700"}}, by_model=False)


def test_the_same_customers_other_booking_is_not_a_duplicate(two_journeys) -> None:
    """UTK-PP-261023-012 / -013: same PAN, two pick-ups, different booking
    numbers and chassis. Suryakant Parida's two copies share booking no. 17524."""
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="pan_card", field_key="pan_number", value="BAOPM0686H")
    _set_field(c, journey_id=c.journey_b, document_type_key="pan_card", field_key="pan_number", value="BAOPM0686H")
    _number_on(c, c.journey_a, "booking_docket", "booking_reference_number", "OTF-12145")
    _number_on(c, c.journey_b, "booking_docket", "booking_reference_number", "B-13357657")
    _number_on(c, c.journey_a, "vehicle_rc", "chassis_number", "MA1RE2TTKT1H73515")
    _number_on(c, c.journey_b, "insurance_cover", "chassis_number", "MA1RE2TTKT5H16927")
    # the other pick-up's accessory invoice filed on A does not make them one
    _number_on(c, c.journey_a, "accessory_invoice_dms", "chassis_number", "T5H16927")
    _sync_both(c)
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []
    # One receipt in common (number, amount and date): the same booking after all.
    _receipt(c, journey_id=c.journey_a, number="BRMM/2627/04196", amount="21000", receipt_date="2026-10-02")
    _receipt(c, journey_id=c.journey_b, number="BRMM/2627/04196", amount="21000", receipt_date="2026-10-02")
    _sync_both(c)
    assert _open_findings(c, c.journey_a) or _open_findings(c, c.journey_b)
    # 2026-11-02: the team cancels one copy -- it is dealt with, never paired.
    c.execute(text(
        "INSERT INTO auditcore.journey_stage_states (tenant_id, journey_id, stage_code, business_status) "
        "VALUES (:t, :j, 'BOOKING', 'BOOKING_CANCELLED') ON CONFLICT (tenant_id, journey_id, stage_code) "
        "DO UPDATE SET business_status = 'BOOKING_CANCELLED'"), {"t": c.tenant_id, "j": c.journey_b})
    _sync_both(c)
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


# ── only the journeys that can pair are read (2026-11-13) ────────────────────
# The check used to read every other journey of the Project and compare here;
# it now reads only those sharing something a basis needs. These tests hold the
# two to the same answer.

def _add_field(c, *, journey_id, document_type_key, field_key, value, confidence) -> None:
    """One more reading of a field, beside whatever the journey already carries."""
    c.execute(
        text(
            """
            INSERT INTO auditcore.journey_document_extracted_fields (
                tenant_id, journey_id, evidence_id, di_document_id,
                source_fact_ref, source_fact_version, stage_code,
                source_document_type_key, source_canonical_field_id, field_key,
                extracted_value, effective_value, confidence_score, is_modified
            ) VALUES (:t, :j, NULL, :doc, NULL, 1, 'BOOKING', :dtk, NULL, :fk,
                      CAST(:v AS jsonb), CAST(:v AS jsonb), :conf, false)
            """
        ),
        {"t": c.tenant_id, "j": journey_id, "doc": uuid4(), "dtk": document_type_key,
         "fk": field_key, "v": json.dumps(value), "conf": confidence},
    )


@pytest.fixture
def many_journeys():
    """Forty journeys under one tenant, rolled back at the end."""
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        pytest.skip("DATABASE_URL is required for duplicate-booking integration tests")
    engine = create_engine(database_url)
    suffix = uuid4().hex[:10]
    tenant_id = f"tenant-dbd-{suffix}"
    connection = engine.connect()
    transaction = connection.begin()
    try:
        c = connection
        category_id = c.execute(
            text("INSERT INTO auditcore.product_categories (category_code, category_name) "
                 "VALUES (:c, 'V') RETURNING product_category_id"), {"c": f"DBD-CAT-{suffix}"},
        ).scalar_one()
        oem_id = c.execute(
            text("INSERT INTO auditcore.oems (oem_code, oem_name) VALUES (:c, 'O') RETURNING oem_id"),
            {"c": f"DBD-OEM-{suffix}"},
        ).scalar_one()
        c.execute(
            text("""INSERT INTO auditcore.projects
                (tenant_id, project_code, project_name, oem_id, product_category_id,
                 effective_start_date, timezone_name, project_status)
                VALUES (:t, :pc, 'DBD', :o, :cat, CURRENT_DATE - 1, 'Asia/Kolkata', 'ACTIVE')"""),
            {"t": tenant_id, "pc": f"DBD-{suffix}", "o": oem_id, "cat": category_id},
        )
        dealer_id = c.execute(
            text("INSERT INTO auditcore.dealers (tenant_id, dealer_code, dealer_name) "
                 "VALUES (:t, :c, 'D') RETURNING dealer_id"), {"t": tenant_id, "c": f"DBD-D-{suffix}"},
        ).scalar_one()
        outlet_id = c.execute(
            text("INSERT INTO auditcore.dealer_outlets (tenant_id, dealer_id, outlet_code, outlet_name) "
                 "VALUES (:t, :d, :c, 'O') RETURNING outlet_id"),
            {"t": tenant_id, "d": dealer_id, "c": f"DBD-O-{suffix}"},
        ).scalar_one()
        journeys = []
        for index in range(40):
            customer_id = c.execute(
                text("""INSERT INTO auditcore.customers
                    (tenant_id, dealer_id, outlet_id, customer_type_code, display_name)
                    VALUES (:t, :d, :o, 'INDIVIDUAL', 'C') RETURNING customer_id"""),
                {"t": tenant_id, "d": dealer_id, "o": outlet_id},
            ).scalar_one()
            journeys.append(c.execute(
                text("""INSERT INTO auditcore.journeys
                    (tenant_id, dealer_id, outlet_id, customer_id, journey_reference)
                    VALUES (:t, :d, :o, :cu, :r) RETURNING journey_id"""),
                {"t": tenant_id, "d": dealer_id, "o": outlet_id, "cu": customer_id,
                 "r": f"DBD-J-{suffix}-{index}"},
            ).scalar_one())
        c.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        c.tenant_id = tenant_id  # type: ignore[attr-defined]
        c.journeys = journeys  # type: ignore[attr-defined]
        yield c
    finally:
        transaction.rollback()
        connection.close()
        engine.dispose()


# The same few people written the many ways documents carry them, so that
# every basis pairs some journeys and most journeys pair with nobody.
_WAYS = {
    "pan_number": ["ABCDE1234F", "abcde 1234 f", "ABCDE-1234-F", "PQRSX1234K", "ZZZZZ9999Z", "NA", "Not available"],
    "aadhaar_number": ["234567890123", "2345 6789 0123", 234567890123, "345678901234", "0000 0000 0000",
                       "२३४५६७८९०१२३"],
    "customer_phone": ["+91 98765 43210", "09876543210", 9876543210, "98765-43210", "7654321098", "9999999999",
                       "9876543210.50", ["9876543210"], "९८७६५४३२१०", "9८76543210"],
    "address_pincode": [751001, "751001", "751 001", "Pin: 751001", "751002", 753001, "000000", "७५१००१"],
    "aadhaar_name": ["Mr. Sanjay Kumar Mohanty", "Sanjaya Kumar Mohanty", "SANJAY K. MOHANTY", "Priya Nair",
                     "Sukanti Sahoo", "Ghanashyam Sahoo", "ghanasyam sahoo", "Smt. Sukanti   Sahoo",
                     "Anil Sharma", "Sunil Sharma", "NA"],
    "pan_name": ["SANJAY KUMAR MOHANTY", "Ghanashyam  Sahoo", "Umakant Sahoo", "Priya Nair"],
    "customer_name": ["Sanjay Mohanty", "Priya N", "Sukanti Sahoo"],
    "aadhaar_relationship_name": ["S/O Ghanashyam Sahoo", "W/O Ghanashyam Sahoo", "S/O: Umakant Sahoo",
                                  "D/O Sanjay Kumar Mohanty", "Father - Anil Sharma"],
    "pan_relationship_name": ["Ghanashyam Sahoo", "SANJAY KUMAR MOHANTY", "Umakanta Sahoo"],
    "aadhaar_address": ["Plot 12, Saheed Nagar, Bhubaneswar 751001", "At/Po Khordha, Odisha"],
}
_DOCUMENT_OF = {
    "pan_number": "pan_card", "pan_name": "pan_card", "pan_relationship_name": "pan_card",
    "customer_phone": "booking_form", "customer_name": "customer_kyc",
}
_GSTINS = ["21ABCDE1234F1Z5", "21 abcde1234f 1z5", "21-ABCDE-1234-F-1-Z-5", "27PQRSX5678K1Z2", "No"]


def _fill_at_random(c, seed: int) -> None:
    import random

    rng = random.Random(seed)
    for journey_id in c.journeys:
        for field_key, ways in _WAYS.items():
            if rng.random() < 0.45:
                _add_field(c, journey_id=journey_id, document_type_key=_DOCUMENT_OF.get(field_key, "aadhaar"),
                           field_key=field_key, value=rng.choice(ways), confidence=0.95)
                # A weaker reading beside it: it may share a number or a name
                # with another booking, and must pair nothing -- only the
                # strongest reading of a field speaks for the booking.
                if rng.random() < 0.3:
                    _add_field(c, journey_id=journey_id, document_type_key=_DOCUMENT_OF.get(field_key, "aadhaar"),
                               field_key=field_key, value=rng.choice(ways), confidence=0.40)
        if rng.random() < 0.25:
            _set_buyer_gstin(c, journey_id=journey_id, gstin=rng.choice(_GSTINS))


def _pairs(signals, candidates) -> dict:
    return {
        candidate["journey_id"]: (basis, candidate)
        for candidate in candidates
        if (basis := dbd._match_basis(signals, candidate)) is not None
    }


def _clear_readings(c) -> None:
    for table in ("journey_document_extracted_fields", "invoice_review_values", "evidence"):
        c.execute(text(f"DELETE FROM auditcore.{table} WHERE tenant_id = :t"), {"t": c.tenant_id})


def test_reading_only_the_journeys_that_can_pair_finds_every_pair(many_journeys) -> None:
    c = many_journeys
    paired = read_fewer = compared = 0
    bases: set[str] = set()
    for seed in range(1, 9):
        _clear_readings(c)
        _fill_at_random(c, seed)
        for journey_id in c.journeys:
            signals = dbd._identity_signals(c, tenant_id=c.tenant_id, journey_id=journey_id)
            if signals is None:
                continue
            everyone = dbd._signals_of_journeys(
                c, tenant_id=c.tenant_id, journey_ids=[j for j in c.journeys if j != journey_id])
            read = dbd._candidate_journeys(c, tenant_id=c.tenant_id, journey_id=journey_id, signals=signals)

            # The same pairs, on the same bases, from the same values.
            assert _pairs(signals, read) == _pairs(signals, everyone)
            assert {r["journey_id"] for r in read} <= {e["journey_id"] for e in everyone}
            compared += 1
            paired += len(_pairs(signals, everyone))
            read_fewer += len(read) < len(everyone)
            bases.update(basis for basis, _ in _pairs(signals, everyone).values())
    # The data pairs journeys on every basis, and for most journeys fewer are read.
    assert bases >= {"PAN", "AADHAAR", "MOBILE", "GST", "CUSTOMER_MATCHES_RELATIVE", "NAME_AND_ADDRESS"}
    assert "SURNAME_AND_PINCODE" not in bases
    assert paired > 300 and read_fewer > compared * 0.9


def test_a_project_with_other_customers_is_still_checked_when_none_can_pair(two_journeys) -> None:
    """Nothing shared, so no other journey is read -- and the rule still reports
    that it compared (PASS), not that there was nobody to compare with (SKIPPED)."""
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="pan_card", field_key="pan_number", value="AAAAA1111A")
    _set_field(c, journey_id=c.journey_b, document_type_key="pan_card", field_key="pan_number", value="BBBBB2222B")

    signals = dbd._identity_signals(c, tenant_id=c.tenant_id, journey_id=c.journey_a)
    assert dbd._candidate_journeys(c, tenant_id=c.tenant_id, journey_id=c.journey_a, signals=signals) == []
    result = dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="")
    assert result == {"raised": 0, "resolved": 0, "examined": 1}


def test_nobody_to_compare_with_is_still_reported_as_such(two_journeys) -> None:
    """The other booking carries placeholders only: it identifies nobody."""
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="pan_card", field_key="pan_number", value="AAAAA1111A")
    _set_field(c, journey_id=c.journey_b, document_type_key="pan_card", field_key="pan_number", value="NA")

    result = dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=c.journey_a, correlation_id="")
    assert result == {"raised": 0, "resolved": 0, "examined": 0}


# ── the booking's own numbers (closing list item 6, 2026-11-16) ─────────────


def _document(c, *, journey_id, document_type_key, field_key, value) -> None:
    """A field on an ACTIVE document of the journey (the numbers are read off
    the journey's own documents only)."""
    doc = uuid4()
    customer_id = c.execute(text("SELECT customer_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
                            {"t": c.tenant_id, "j": journey_id}).scalar_one()
    evidence_id = c.execute(
        text("INSERT INTO auditcore.evidence (tenant_id, journey_id, customer_id, di_subject_id, di_document_id, "
             "document_type_key, evidence_purpose, process_area, association_status) "
             "VALUES (:t, :j, :c, :s, :d, :k, 'JOURNEY_DOCUMENT', 'BOOKING', 'ACTIVE') RETURNING evidence_id"),
        {"t": c.tenant_id, "j": journey_id, "c": customer_id, "s": uuid4(), "d": doc, "k": document_type_key},
    ).scalar_one()
    c.execute(
        text("""INSERT INTO auditcore.journey_document_extracted_fields (
                tenant_id, journey_id, evidence_id, di_document_id, source_fact_ref, source_fact_version, stage_code,
                source_document_type_key, source_canonical_field_id, field_key, extracted_value, effective_value,
                confidence_score, is_modified)
                VALUES (:t, :j, :e, :doc, NULL, 1, 'BOOKING', :dtk, NULL, :fk, CAST(:v AS jsonb), CAST(:v AS jsonb),
                        0.95, false)"""),
        {"t": c.tenant_id, "j": journey_id, "e": evidence_id, "doc": doc, "dtk": document_type_key,
         "fk": field_key, "v": json.dumps(value)},
    )


@pytest.mark.parametrize(("document_type_key", "field_key", "a", "b", "basis"), [
    ("customer_invoice_dms", "chassis_number", "MA1RE2TTKT5J31078", "T5J31078", "VIN"),
    ("dealer_receipt", "receipt_number", "MR-14352", "MR 14352", "RECEIPT"),
    ("booking_docket", "booking_reference_number", "1015544", "1015544", "OTF"),
])
def test_the_same_vehicle_receipt_or_booking_number_pairs_two_bookings(
        two_journeys, document_type_key, field_key, a, b, basis) -> None:
    """Different customers, nothing else in common: one booking number is
    still one booking (a receipt with its amount and date the same too)."""
    c = two_journeys
    _set_field(c, journey_id=c.journey_a, document_type_key="pan_card", field_key="pan_number", value="ABCDE1234F")
    _set_field(c, journey_id=c.journey_b, document_type_key="pan_card", field_key="pan_number", value="ZZZZZ9999Z")
    if basis == "RECEIPT":
        _receipt(c, journey_id=c.journey_a, number=a, amount="21000", receipt_date="2026-10-15")
        _receipt(c, journey_id=c.journey_b, number=b, amount="21,000.00", receipt_date="15/10/2026")
    else:
        _document(c, journey_id=c.journey_a, document_type_key=document_type_key, field_key=field_key, value=a)
        _document(c, journey_id=c.journey_b, document_type_key=document_type_key, field_key=field_key, value=b)
    _assert_exactly_one_flagged_as_duplicate_of_the_other(c)
    payloads = [p for j in (c.journey_a, c.journey_b) for p in [_basis_payload(c, j)] if p]
    assert payloads[0]["matchBasis"] == basis and payloads[0]["sameCustomer"] is False
    findings = _open_findings(c, c.journey_a) + _open_findings(c, c.journey_b)
    assert "The customers differ" in findings[0]["description"]


def _basis_payload(c, journey_id) -> dict | None:
    row = c.execute(
        text("SELECT e.safe_payload FROM auditcore.audit_finding_events e JOIN auditcore.audit_findings f "
             "ON f.tenant_id=e.tenant_id AND f.audit_finding_id=e.audit_finding_id "
             "WHERE f.tenant_id=:t AND f.journey_id=:j AND f.finding_type_code='DUPLICATE_BOOKING' "
             "AND e.event_type='RAISED' ORDER BY f.created_at_utc DESC LIMIT 1"),
        {"t": c.tenant_id, "j": journey_id},
    ).scalar_one_or_none()
    return dict(row) if row else None


def test_a_short_receipt_number_does_not_pair(two_journeys) -> None:
    c = two_journeys
    _document(c, journey_id=c.journey_a, document_type_key="dealer_receipt", field_key="receipt_number", value="12")
    _document(c, journey_id=c.journey_b, document_type_key="dealer_receipt", field_key="receipt_number", value="12")
    for j in (c.journey_a, c.journey_b):
        dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=j, correlation_id="")
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_a_pan_or_aadhaar_match_is_100_with_the_mobile_90_without() -> None:
    """Product owner 2026-11-17."""
    assert dbd.confidence_percent("PAN", {"mobile": "9876543210"}, {"mobile": "9876543210"}) == 100
    assert dbd.confidence_percent("AADHAAR", {"mobile": "9876543210"}, {"mobile": "7654321098"}) == 90
    assert dbd.confidence_percent("PAN", {"mobile": None}, {"mobile": None}) == 90
    assert dbd.confidence_percent("MOBILE", {}, {}) == 95


# ── a receipt is its number, amount and date; a booking number has digits (19 Nov 2026) ──


def _receipt(c, *, journey_id, number, amount=None, receipt_date=None, payer="SEKH ASAKAR ALLI-AZYPA8525F",
             document_type_key="dealer_receipt"):
    """One receipt document on the journey: its number, amount, payer and date read off it."""
    doc = uuid4()
    customer_id = c.execute(text("SELECT customer_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
                            {"t": c.tenant_id, "j": journey_id}).scalar_one()
    evidence_id = c.execute(
        text("INSERT INTO auditcore.evidence (tenant_id, journey_id, customer_id, di_subject_id, di_document_id, "
             "document_type_key, evidence_purpose, process_area, association_status) "
             "VALUES (:t, :j, :c, :s, :d, :k, 'JOURNEY_DOCUMENT', 'BOOKING', 'ACTIVE') RETURNING evidence_id"),
        {"t": c.tenant_id, "j": journey_id, "c": customer_id, "s": uuid4(), "d": doc, "k": document_type_key},
    ).scalar_one()
    for field_key, value in (("receipt_number", number), ("amount_paid", amount), ("receipt_date", receipt_date),
                             ("customer_name", payer)):
        if value is None:
            continue
        c.execute(
            text("""INSERT INTO auditcore.journey_document_extracted_fields (
                    tenant_id, journey_id, evidence_id, di_document_id, source_fact_ref, source_fact_version,
                    stage_code, source_document_type_key, source_canonical_field_id, field_key, extracted_value,
                    effective_value, confidence_score, is_modified)
                    VALUES (:t, :j, :e, :doc, NULL, 1, 'BOOKING', :dtk, NULL, :fk, CAST(:v AS jsonb),
                            CAST(:v AS jsonb), 0.95, false)"""),
            {"t": c.tenant_id, "j": journey_id, "e": evidence_id, "doc": doc, "dtk": document_type_key,
             "fk": field_key, "v": json.dumps(value)},
        )
    return doc


def _sync_both(c) -> None:
    for j in (c.journey_a, c.journey_b):
        dbd.sync_duplicate_booking_detection(c, tenant_id=c.tenant_id, journey_id=j, correlation_id="")


def test_the_same_receipt_number_with_another_amount_is_a_misread_not_a_duplicate(two_journeys) -> None:
    """Live 19 Nov 2026: AMC-C/5872/26-27 read off Hemanta Sahoo's Rs 1,99,000 cash
    receipt and off Ranjubala Pradhan's Rs 62,500 one of the same day."""
    c = two_journeys
    _receipt(c, journey_id=c.journey_a, number="AMC-C/5872/26-27", amount="199000", receipt_date="2026-10-15")
    _receipt(c, journey_id=c.journey_b, number="AMC-C/5872/26-27", amount="62500", receipt_date="2026-10-15")
    _sync_both(c)
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_the_same_receipt_number_and_amount_from_another_payer_is_not_a_duplicate(two_journeys) -> None:
    """20 Nov 2026: the same receipt is the same number, payer and amount."""
    c = two_journeys
    _receipt(c, journey_id=c.journey_a, number="AMC-B/30264/26-27", amount="60000", payer="MINATI JENA-CJNPJ7835E")
    _receipt(c, journey_id=c.journey_b, number="AMC-B/30264/26-27", amount="60000", payer="HDFC Bank (Financer)")
    _sync_both(c)
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_a_receipt_whose_amount_was_not_read_does_not_pair(two_journeys) -> None:
    c = two_journeys
    _receipt(c, journey_id=c.journey_a, number="AMC-B/30809/26-27", amount="5000", receipt_date="2026-10-19")
    _receipt(c, journey_id=c.journey_b, number="AMC-B/30809/26-27", receipt_date="2026-10-19")
    _sync_both(c)
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_the_same_receipt_with_its_amount_and_date_names_them_on_the_finding(two_journeys) -> None:
    """The same document on two bookings (live: Sekh Asakar Alli's AMC-C/5141/26-27)."""
    c = two_journeys
    _receipt(c, journey_id=c.journey_a, number="AMC-C/5141/26-27", amount="10000", receipt_date="2026-09-17")
    _receipt(c, journey_id=c.journey_b, number="AMC-C/5141/26-27", amount="10000.00", receipt_date="17-09-2026")
    _assert_exactly_one_flagged_as_duplicate_of_the_other(c)
    findings = _open_findings(c, c.journey_a) + _open_findings(c, c.journey_b)
    assert "Receipt AMCC51412627 (Rs 10,000.00, SEKH ASAKAR ALLI) is also on" in findings[0]["description"]


def test_a_form_label_read_as_the_booking_number_never_pairs(two_journeys) -> None:
    """Live 19 Nov 2026: "ORDER" read as the booking number of two Shivnath Motors bookings."""
    c = two_journeys
    _document(c, journey_id=c.journey_a, document_type_key="booking_form", field_key="booking_reference_number",
              value="ORDER")
    _document(c, journey_id=c.journey_b, document_type_key="booking_form", field_key="booking_reference_number",
              value="ORDER")
    _sync_both(c)
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def _resolution_note(c, journey_id) -> str | None:
    return c.execute(
        text("SELECT e.safe_payload ->> 'note' FROM auditcore.audit_finding_events e "
             "JOIN auditcore.audit_findings f ON f.tenant_id=e.tenant_id AND f.audit_finding_id=e.audit_finding_id "
             "WHERE f.tenant_id=:t AND f.journey_id=:j AND e.event_type='RESOLVED' "
             "ORDER BY e.occurred_at_utc DESC LIMIT 1"),
        {"t": c.tenant_id, "j": journey_id},
    ).scalar_one_or_none()


def test_a_receipt_pair_that_no_longer_matches_says_why(two_journeys) -> None:
    """A receipt flag raised on the number alone clears with a remark saying why."""
    c = two_journeys
    doc_a = _receipt(c, journey_id=c.journey_a, number="AMC-C/5872/26-27", amount="62500",
                     receipt_date="2026-10-15")
    _receipt(c, journey_id=c.journey_b, number="AMC-C/5872/26-27", amount="62500", receipt_date="2026-10-15")
    _assert_exactly_one_flagged_as_duplicate_of_the_other(c)
    flagged = c.journey_a if _open_findings(c, c.journey_a) else c.journey_b
    c.execute(text("UPDATE auditcore.journey_document_extracted_fields SET effective_value = CAST(:v AS jsonb) "
                   "WHERE tenant_id=:t AND di_document_id=:d AND field_key='amount_paid'"),
              {"t": c.tenant_id, "d": doc_a, "v": json.dumps("199000")})
    _sync_both(c)
    assert _open_findings(c, flagged) == []
    assert _resolution_note(c, flagged).startswith(
        "Not a duplicate: no receipt with the same number, payer and amount")


def test_receipt_amount_and_date_are_read_whatever_their_format() -> None:
    assert dbd._receipt_key("A12345", "1,99,000.00", "RANJUBALA PRADHAN-AYHPP9337L") == \
        "A12345|199000.00|RANJUBALA PRADHAN"
    assert dbd._receipt_key("A12345", 199000, "Ranjubala Pradhan-R270721597") == "A12345|199000.00|RANJUBALA PRADHAN"
    assert dbd._receipt_key("A12345", "", "RANJUBALA PRADHAN") is None
    assert dbd._receipt_key("A12345", "500", "-R270721597") is None
    # a misread letter in the payer is the same payer; another payer is not
    assert dbd.same_receipt("A1|5000.00|MAHIRUN BIBI", "A1|5000.00|MAHIRUN BlBI")
    assert not dbd.same_receipt("A1|60000.00|MINATI JENA", "A1|60000.00|HDFC BANK FINANCER")
    assert not dbd._usable_number("B", "ORDER") and dbd._usable_number("B", "B1322554")


# ── a duplicate the system closed with its cancelled task is reported again (2026-11-20) ──


def _close_as_task_cancelled(c, journey_id, *, disposition=None, by=None) -> str:
    """What the invariants did to UTK-BP-261102-004: the open flag closed
    "Its task was cancelled", its task cancelled with an earlier, voided flag."""
    fid = str(_open_findings(c, journey_id)[0]["audit_finding_id"])
    earlier = c.execute(
        text("INSERT INTO auditcore.audit_findings (tenant_id, journey_id, finding_type_code, severity, "
             "finding_status, title, description, stage_code, origin_kind, origin_role_snapshot, rule_key, "
             "blocking_completion, finding_class) SELECT tenant_id, journey_id, finding_type_code, severity, "
             "'VOIDED', title, description, stage_code, origin_kind, origin_role_snapshot, rule_key, "
             "blocking_completion, finding_class FROM auditcore.audit_findings WHERE audit_finding_id=:f "
             "RETURNING audit_finding_id"), {"f": fid}).scalar_one()
    c.execute(text("UPDATE auditcore.audit_findings SET finding_status='RESOLVED', disposition=:d, "
                   "resolved_by_actor_id=:by, resolved_at_utc=now() WHERE audit_finding_id=:f"),
              {"f": fid, "d": disposition, "by": by})
    c.execute(
        text("INSERT INTO auditcore.p2_tasks (tenant_id, journey_id, task_type, category, origin_kind, source_type, "
             "source_code, dedupe_key, title, description, reference, severity, priority, assigned_role_code, "
             "allowed_actions, completion_protocol, task_status, completion_result) VALUES (:t, :j, "
             "'FINDING_REVIEW', 'Customer & Dealer Identity', 'SYSTEM', 'RULE', 'DUPLICATE_BOOKING', :key, 'x', "
             "'x', CAST(:ref AS jsonb), 'HIGH', 'HIGH', 'TL', '[]'::jsonb, 'MACHINE_VERIFIED', 'CANCELLED', "
             "CAST(:res AS jsonb))"),
        {"t": c.tenant_id, "j": journey_id, "key": f"control:{journey_id}:DUPLICATE_BOOKING",
         "ref": json.dumps({"findingId": str(earlier)}), "res": json.dumps({"outcome": "FINDING_CLOSED"})},
    )
    return fid


def _pan_pair(c) -> UUID:
    for j in (c.journey_a, c.journey_b):
        _set_field(c, journey_id=j, document_type_key="pan_card", field_key="pan_number", value="ABCDE1234F")
    _sync_both(c)
    return c.journey_a if _open_findings(c, c.journey_a) else c.journey_b


def test_a_genuine_duplicate_closed_with_its_cancelled_task_is_reported_again(two_journeys) -> None:
    c = two_journeys
    flagged = _pan_pair(c)
    closed = _close_as_task_cancelled(c, flagged)
    assert _open_findings(c, flagged) == []
    _sync_both(c)
    reopened = _open_findings(c, flagged)
    assert len(reopened) == 1 and str(reopened[0]["audit_finding_id"]) != closed


def test_a_team_leads_verdict_on_a_duplicate_still_stands(two_journeys) -> None:
    c = two_journeys
    flagged = _pan_pair(c)
    _close_as_task_cancelled(c, flagged, disposition="FALSE_POSITIVE", by="tl-1")
    _sync_both(c)
    assert _open_findings(c, flagged) == []


# ── a receipt is unique; two vehicles are not a duplicate booking (product owner 20 Nov 2026) ──


def _chassis_on(c, journey_id, chassis: str) -> None:
    _document(c, journey_id=journey_id, document_type_key="customer_invoice_dms", field_key="chassis_number",
              value=chassis)


def _the_finding(c) -> dict:
    findings = _open_findings(c, c.journey_a) + _open_findings(c, c.journey_b)
    assert len(findings) == 1, findings
    return findings[0]


def _title(c, finding: dict) -> str:
    return c.execute(text("SELECT title FROM auditcore.audit_findings WHERE audit_finding_id=:f"),
                     {"f": finding["audit_finding_id"]}).scalar_one()


def test_a_paper_of_one_vehicle_filed_on_the_other_vehicles_booking_is_not_one_vehicle(two_journeys) -> None:
    """Live 3 Dec 2026, ADI-BO-261203-009 and -010: one customer's two vehicles, each booking
    with its own invoice; the RTO receipt of the first was scanned into the second's file. The
    finding said "The same vehicle is on another booking ... merge the bookings"."""
    c = two_journeys
    _chassis_on(c, c.journey_a, "MA1ZZ2ZXT6K11844")
    _chassis_on(c, c.journey_b, "MA1ZZ2ZXT6K22895")
    _document(c, journey_id=c.journey_b, document_type_key="rto_challan", field_key="chassis_number",
              value="MA1ZZ2ZXT6K11844")
    _sync_both(c)
    finding = _the_finding(c)
    assert finding["severity"] == "MEDIUM"
    assert _title(c, finding) == "A paper of one vehicle is filed on the booking of another"
    text_ = finding["description"]
    assert "RTO receipt" in text_ and "Do not merge the bookings" in text_ and "merge the bookings." in text_
    assert "...T6K11844" in text_ and "...T6K22895" in text_
    basis = c.execute(text("SELECT e.safe_payload->>'matchBasis' FROM auditcore.audit_finding_events e "
                           "WHERE e.audit_finding_id=:f AND e.event_type='RAISED'"),
                      {"f": finding["audit_finding_id"]}).scalar_one()
    assert basis == "OTHER_VEHICLE_PAPER"


def test_a_same_vehicle_finding_is_replaced_once_both_invoices_show_two_vehicles(two_journeys) -> None:
    """The finding open on ADI-BO-261203-009 was raised as "the same vehicle": when the check
    runs again it is replaced by the one that says which paper to move."""
    c = two_journeys
    _chassis_on(c, c.journey_a, "MA1ZZ2ZXT6K11844")
    _document(c, journey_id=c.journey_b, document_type_key="rto_challan", field_key="chassis_number",
              value="MA1ZZ2ZXT6K11844")
    _sync_both(c)
    assert _title(c, _the_finding(c)) == "The same vehicle is on another booking"  # no invoice on the second yet
    _chassis_on(c, c.journey_b, "MA1ZZ2ZXT6K22895")
    _sync_both(c)
    finding = _the_finding(c)
    assert _title(c, finding) == "A paper of one vehicle is filed on the booking of another"
    assert "Do not merge the bookings" in finding["description"]


def test_the_same_chassis_on_both_invoices_is_still_one_vehicle_on_two_bookings(two_journeys) -> None:
    c = two_journeys
    for j in (c.journey_a, c.journey_b):
        _chassis_on(c, j, "MA1ZZ2ZXT6K11844")
    _sync_both(c)
    finding = _the_finding(c)
    assert finding["severity"] == "CRITICAL" and _title(c, finding) == "The same vehicle is on another booking"
    assert "Do not merge" not in finding["description"]


def test_the_same_receipt_on_two_vehicles_goes_to_the_team_lead_not_as_a_duplicate(two_journeys) -> None:
    """Live 20 Nov 2026: receipt AMC-B/30809/26-27 (Rs 5,000, Dillip Ray, "towards booking of
    Supro Excel") on Dillip Ray's Scorpio and on Samir Ray's Supro."""
    c = two_journeys
    _model_on(c, c.journey_a, "SCORPIO")
    _model_on(c, c.journey_b, "SUPRO")
    for j in (c.journey_a, c.journey_b):
        _receipt(c, journey_id=j, number="AMC-B/30809/26-27", amount="5000", payer="DILLIP RAY-DDCPR8722J")
    _sync_both(c)
    finding = _the_finding(c)
    assert finding["severity"] == "MEDIUM"
    assert "different vehicle" in finding["description"] and "decide which booking it pays for" in finding["description"]
    basis = c.execute(text("SELECT e.safe_payload->>'matchBasis' FROM auditcore.audit_finding_events e "
                           "WHERE e.audit_finding_id=:f AND e.event_type='RAISED'"),
                      {"f": finding["audit_finding_id"]}).scalar_one()
    assert basis == "SHARED_RECEIPT"


def test_the_same_receipt_with_different_chassis_is_two_vehicles(two_journeys) -> None:
    """Renewable Envirogic: one Rs 15.4L receipt on two Maxx City bookings, chassis T6J21387 and T6J29723."""
    c = two_journeys
    _model_on(c, c.journey_a, "MAXX CITY")
    _model_on(c, c.journey_b, "MAXX CITY")
    _chassis_on(c, c.journey_a, "MA1RV2TUKT6J21387")
    _chassis_on(c, c.journey_b, "MA1RV2TUKT6J29723")
    for j in (c.journey_a, c.journey_b):
        _receipt(c, journey_id=j, number="AMC-B/27806/26-27", amount="1540000",
                 payer="RENEWABLE ENVIROGIC PRIVATE LIMITED-21AAJCR3111R1ZB")
    _sync_both(c)
    assert _the_finding(c)["description"].startswith("Receipt AMCB278062627 (Rs 15,40,000.00, RENEWABLE")


def test_the_same_receipt_on_the_same_vehicle_is_a_duplicate_booking(two_journeys) -> None:
    c = two_journeys
    _model_on(c, c.journey_a, "MAXX CITY")
    _model_on(c, c.journey_b, "MAXX CITY")
    for j in (c.journey_a, c.journey_b):
        _receipt(c, journey_id=j, number="AMP-B/06345/26-27", amount="73000", payer="SEIKH GOLAM MURTEJA")
    _sync_both(c)
    assert "is also on" in _the_finding(c)["description"]
    assert _the_finding(c)["severity"] == "CRITICAL"


def test_the_same_pan_on_two_chassis_is_the_customers_second_vehicle(two_journeys) -> None:
    """20 Nov 2026: "same PAN is ok for different models and different chasis"."""
    c = two_journeys
    for j, chassis in ((c.journey_a, "MA1RY2JNKT5J32052"), (c.journey_b, "MA1NB2YX2T6E68178")):
        _set_field(c, journey_id=j, document_type_key="pan_card", field_key="pan_number", value="ALUPM2756L")
        _chassis_on(c, j, chassis)
    _sync_both(c)
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def _pan_card_status(c, journey_id, *, status: str, reason: str | None) -> None:
    """The PAN card's document on the booking, with an evidence row in this state."""
    doc, customer_id = c.execute(text(
        "SELECT f.di_document_id, j.customer_id FROM auditcore.journey_document_extracted_fields f "
        "JOIN auditcore.journeys j ON j.journey_id = f.journey_id "
        "WHERE f.tenant_id=:t AND f.journey_id=:j AND f.field_key='pan_number'"),
        {"t": c.tenant_id, "j": journey_id}).one()
    c.execute(text("INSERT INTO auditcore.evidence (tenant_id, journey_id, customer_id, di_subject_id, di_document_id, "
                   "document_type_key, evidence_purpose, process_area, association_status, void_reason) "
                   "VALUES (:t, :j, :c, :s, :d, 'pan_card', 'JOURNEY_DOCUMENT', 'BOOKING', :st, :r)"),
              {"t": c.tenant_id, "j": journey_id, "c": customer_id, "s": uuid4(), "d": doc, "st": status, "r": reason})


def test_a_pan_card_removed_from_the_booking_no_longer_pairs_it(two_journeys) -> None:
    """Live 20 Nov 2026: Prasana Kumar Senapati's PAN card was uploaded to Jagannath Power and
    Infra's booking and removed by the team; it still paired the two at 100%."""
    c = two_journeys
    for j in (c.journey_a, c.journey_b):
        _set_field(c, journey_id=j, document_type_key="pan_card", field_key="pan_number", value="AONPS0726E")
    _pan_card_status(c, c.journey_a, status="VOIDED", reason="P2_DOCUMENT_VOIDED")
    _sync_both(c)
    assert _open_findings(c, c.journey_a) == [] and _open_findings(c, c.journey_b) == []


def test_a_pan_card_regrouped_into_another_document_still_pairs(two_journeys) -> None:
    c = two_journeys
    for j in (c.journey_a, c.journey_b):
        _set_field(c, journey_id=j, document_type_key="pan_card", field_key="pan_number", value="AONPS0726E")
    _pan_card_status(c, c.journey_a, status="VOIDED", reason="P2_MERGED_INTO_DOCUMENT")
    _assert_exactly_one_flagged_as_duplicate_of_the_other(c)
