"""P2 Journey 360: deal side-by-side, add-ons, all extracted fields, ETag."""
from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
from conftest import delete_tenant_data
from fastapi.testclient import TestClient
from p2_support import (
    AllowAllAuthorization,
    add_evidence,
    add_ready_document,
    add_receipt_payment,
    create_p2_journey,
    database_engine,
    price_master_in_force,
)
from sqlalchemy import text

from audit_core.db import set_tenant_context
from audit_core.dependencies import get_human_principal
from audit_core.main import app
from audit_core.security import HumanPrincipal
from audit_core.security_authorization import get_security_authorization_client
from audit_core.uc03_p2_journey360 import component_category, deal, payments


@pytest.fixture
def journey():
    engine = database_engine()
    created = create_p2_journey(engine, prefix="p2j360")
    app.dependency_overrides[get_human_principal] = lambda: HumanPrincipal(subject=created.actor_id)
    app.dependency_overrides[get_security_authorization_client] = lambda: AllowAllAuthorization()
    try:
        yield created
    finally:
        app.dependency_overrides.clear()
        delete_tenant_data(engine, created.tenant_id)
        engine.dispose()


def _source(connection, journey, kind, key, document_type, amount):
    connection.execute(
        text(
            """
            INSERT INTO auditcore.commercial_line_source_values (
                tenant_id, journey_id, line_kind, component_key, source_document_type, amount, source_document_id
            ) VALUES (:t, :j, :k, :c, :d, :a, :doc)
            """
        ),
        {"t": journey.tenant_id, "j": journey.journey_id, "k": kind, "c": key, "d": document_type,
         "a": amount, "doc": uuid4()},
    )


def _seed_deal(journey):
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        for key, amount in (("ex_showroom_price", "1000000"), ("insurance_amount", "40000"),
                            ("essential_kit_amount", "15000")):
            _source(connection, journey, "COMMERCIAL", key, "booking_form", amount)
        _source(connection, journey, "COMMERCIAL", "ex_showroom_price", "tax_invoice_tally", "1005000")
        _source(connection, journey, "COMMERCIAL", "insurance_amount", "insurance_cover", "40000")
        _source(connection, journey, "COMMERCIAL", "ex_showroom_price", "customer_ledger", "1005000")
        _source(connection, journey, "DISCOUNT", "exchange_discount_amount", "booking_form", "30000")
        _source(connection, journey, "DISCOUNT", "CASH_DISCOUNT", "tax_invoice_tally", "20000")
        connection.execute(
            text(
                """
                INSERT INTO auditcore.discount_applications (
                    tenant_id, journey_id, discount_key, standard_eligible_amount, actual_discount_amount,
                    eligibility_result, actual_source_kind
                ) VALUES (:t, :j, 'CASH_DISCOUNT', 25000, 20000, 'ELIGIBLE', 'EVIDENCE')
                """
            ),
            {"t": journey.tenant_id, "j": journey.journey_id},
        )
        _standard_price(connection, journey, "1005000")


def _standard_price(connection, journey, amount: str) -> None:
    """The price master's price for the vehicle: with the model identified, the deal's
    discounts are judged (one judgment for the Deal's tag, the Audit Summary and the
    Excess discount list, 2026-11-29; with no standard price none of them judges)."""
    connection.execute(
        text("INSERT INTO auditcore.commercial_lines (tenant_id, journey_id, component_key, standard_amount, "
             "actual_amount) VALUES (:t, :j, 'ex_showroom_price', :a, :a)"),
        {"t": journey.tenant_id, "j": journey.journey_id, "a": amount})
    price_master_in_force(connection, journey)


def test_component_categories():
    assert component_category("ex_showroom_price") == "VEHICLE"
    assert component_category("road_tax_amount") == "REGISTRATION"
    assert component_category("genuine_accessories_amount") == "ACCESSORIES"
    assert component_category("additional_warranty_amount") == "PROTECTION"
    assert component_category("insurance_amount") == "INSURANCE"
    assert component_category("fastag_amount") == "OTHER"


def test_deal_lays_out_standard_booking_billed_ledger_and_variance(journey):
    _seed_deal(journey)
    add_receipt_payment(journey, amount="50000", receipt_number="R1", receipt_date="2026-09-01")
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        view = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)

    groups = {g["code"]: g for g in view["categories"]}
    assert list(groups) == ["VEHICLE", "INSURANCE", "ACCESSORIES"]
    [price] = groups["VEHICLE"]["components"]
    assert Decimal(price["booking"]) == 1000000 and Decimal(price["billed"]) == 1005000
    assert Decimal(price["ledger"]) == 1005000
    # The booking docket is information only: never compared, never flagged
    # (product owner 2026-11-02).
    assert price["bookingVsBilled"] is None
    assert "BOOKING_VS_BILLED" not in price["flags"]
    [insurance] = groups["INSURANCE"]["components"]
    assert insurance["flags"] == []

    discounts = {d["key"]: d for d in view["discounts"]}
    # Booking-form field names fold onto the canonical scheme benefit.
    assert Decimal(discounts["EXCHANGE_BONUS"]["booking"]) == 30000
    assert discounts["EXCHANGE_BONUS"]["proof"]["documentType"] == "vehicle_rc"
    assert discounts["EXCHANGE_BONUS"]["proof"]["onFile"] is False
    cash = discounts["CASH_DISCOUNT"]
    assert Decimal(cash["entitled"]) == 25000 and Decimal(cash["billed"]) == 20000
    assert Decimal(cash["variance"]) == -5000 and "UNDER_ENTITLEMENT" in cash["flags"]

    summary = view["summary"]
    # The insurance is not confirmed in-house (no dealer code, no billing
    # document charging it): kept out of every total (2026-11-02).
    assert view["insurance"]["inDeal"] is False
    assert Decimal(summary["gross"]["booking"]) == 1015000
    assert Decimal(summary["net"]["booking"]) == 985000
    assert Decimal(summary["paid"]["receipts"]) == 50000
    assert Decimal(summary["balanceDue"]) == Decimal(summary["payable"]) - 50000


def test_summary_etag_and_sections(journey):
    _seed_deal(journey)
    document_id = add_ready_document(journey, "pan_card", pan_number="ABCDE1234F", pan_name="P2 CUSTOMER")
    client = TestClient(app, raise_server_exceptions=False)
    base = f"/p2/v1/tenants/{journey.tenant_id}/journeys/{journey.journey_id}/360"

    first = client.get(base)
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["journey"]["customerName"] == "P2 Customer"
    assert body["numbers"]["documents"] == 1
    assert "deal" in body["sections"] and "documents" in body["sections"]
    etag = first.headers["etag"]
    assert client.get(base, headers={"If-None-Match": etag}).status_code == 304

    documents = client.get(f"{base}/documents").json()["documents"]
    [pan] = [d for d in documents if d["documentId"] == str(document_id)]
    assert pan["label"] == "PAN Card" or pan["templateKey"] == "pan_card"
    assert {f["key"] for f in pan["fields"]} == {"pan_number", "pan_name"}

    for section in ("deal", "addons", "payments", "vehicle", "registration", "delivery", "compliance", "activity", "timeline"):
        response = client.get(f"{base}/{section}")
        assert response.status_code == 200, (section, response.text)
    assert "timeline" not in body["sections"] and "activity" not in body["sections"] and "delivery" not in body["sections"]

    # The Customer tab: what was entered, what the KYC says, contact masked.
    customer = client.get(f"{base}/customer").json()
    by_key = {f["key"]: f for f in customer["fields"]}
    assert [f["label"] for f in customer["fields"]][:3] == ["Entered name", "Legal / KYC name", "PAN"]
    assert by_key["enteredName"]["value"] == "P2 Customer"
    assert by_key["legalName"]["value"] == "P2 CUSTOMER" and by_key["legalName"]["source"] == "pan_card"
    assert by_key["pan"]["value"] == "ABCDE1234F"
    assert by_key["customerType"]["value"] == "Individual"
    assert customer["identityStatus"] == "DOCUMENT_VERIFIED" and by_key["identityStatus"]["value"] == "DOCUMENT_VERIFIED"
    assert customer["kycDocuments"] == ["pan_card"]
    assert client.get(f"{base}/nope").status_code == 404

    # The audit trail: milestones in order with the hours between them, the
    # tasks with when they opened and closed, and one ordered event stream.
    audit = client.get(f"{base}/audit").json()
    assert audit["milestones"][0]["key"] == "JOURNEY_STARTED" and audit["milestones"][0]["hoursSincePrevious"] is None
    assert all(m["atUtc"] for m in audit["milestones"])
    assert {"opened", "closed", "open", "avgHoursToClose"} <= set(audit["tasks"]["summary"])
    assert audit["events"] == sorted(audit["events"], key=lambda e: e["atUtc"])
    # How each stage completed: the gates with their outcome, the rules fired.
    booking = audit["completion"]["booking"]
    assert [g["key"] for g in booking["gates"]] == ["BOOKING_FORM_EXTRACTED", "KYC_EXTRACTED", "MINIMUM_BOOKING_PAYMENT"]
    assert all(g["status"] in ("WAITING", "PASS", "FAIL") and g["label"] for g in booking["gates"])
    assert set(booking["counts"]) == {"fired", "passed", "failed", "waiting"}
    assert audit["completion"]["delivery"]["gates"]
    assert all({"atUtc", "kind", "type", "who"} <= set(e) for e in audit["events"])
    assert set(audit["stages"]) == {"BOOKING", "DELIVERY"} and isinstance(audit["roles"], list)

    # Trade-in / Scrappage and the Vehicle panel as Phase 1 lays them out.
    add_ready_document(journey, "booking_form", customer_name="P2 CUSTOMER", exchange_applicable=True,
                       exchange_value="150000", sales_person="K K SATHAPATHI", dealer_branch="Jajpur",
                       booking_date="2026-08-31", expected_delivery_date="2026-09-30", accessories_cost="61308.02")
    cod = add_ready_document(journey, "scrappage_certificate_of_deposit", certificate_number="COD2026091HR26AW8810",
                             certificate_variant="Transfer Certificate of Deposit", old_vehicle_registration_number="HR26AW8810",
                             old_vehicle_make="HYUNDAI MOTOR INDIA LTD", old_vehicle_model="SANTRO",
                             current_holder_name="P2 CUSTOMER", trade_date="2026-09-08")
    add_ready_document(journey, "accessory_invoice_dms", invoice_number="ACC-1", buyer_name="P2 CUSTOMER",
                       grand_total_amount="61308.02", line_items=[
                           {"description_raw": "Roof Rail Set - Scorpio", "line_category": "ACCESSORY_GENUINE",
                            "quantity": 1, "net_amount": 4917},
                           {"description_raw": "Dual USB Car Charger", "line_category": "ACCESSORY_NON_GENUINE",
                            "net_amount": "647.01"},
                           {"description_raw": "CGST", "line_category": "TAX_LINE", "net_amount": 100},
                       ])
    trade = client.get(f"{base}/tradein").json()
    assert trade["exchange"] == {"applicable": True, "value": "150000"}
    assert trade["tradeIn"] is None
    [certificate] = trade["certificates"]
    assert certificate["documentId"] == str(cod)
    assert certificate["certificateNumber"] == "COD2026091HR26AW8810"
    assert certificate["oldVehicleModel"] == "SANTRO" and certificate["currentHolderName"] == "P2 CUSTOMER"
    assert certificate["tradeDate"] == "2026-09-08" and certificate["scrappingFacilityName"] is None

    vehicle = client.get(f"{base}/vehicle").json()
    assert vehicle["addons"]["accessories"]["taken"] is True
    assert [(i["name"], i["amount"]) for i in vehicle["addons"]["accessories"]["items"]] == [
        ("Roof Rail Set - Scorpio", "4917"), ("Dual USB Car Charger", "647.01"),
    ]
    assert vehicle["addons"]["warranty"] == {"taken": False, "amount": None, "amountSource": None, "provider": None,
                                             "items": [], "details": {}, "documentIds": []}
    assert vehicle["addons"]["accessories"]["details"] == {"invoiceNumbers": ["ACC-1"]}
    # The accessory invoice is the billed value: the same answer in the Deal,
    # the Add-ons tab and the Vehicle tab.
    assert vehicle["addons"]["accessories"]["amount"] == "61308.02"
    assert vehicle["addons"]["accessories"]["amountSource"] == "billed"
    deal_view = client.get(f"{base}/deal").json()
    accessories = next(r for g in deal_view["categories"] for r in g["components"] if r["key"] == "accessories_cost")
    assert accessories["billed"] == "61308.02" and accessories["booking"] == "61308.02"
    assert [i["label"] for i in deal_view["invoices"]] and deal_view["invoices"][0]["number"] == "ACC-1"
    assert client.get(f"{base}/addons").json()["taken"]["accessories"]["taken"] is True

    # Every invoice with its header, totals and line items as printed.
    listing = client.get(f"{base}/invoices").json()
    assert listing["count"] == 1
    [accessory] = listing["documents"]
    assert accessory["documentType"] == "accessory_invoice_dms" and accessory["label"]
    assert accessory["header"]["invoiceNumber"] == "ACC-1" and accessory["header"]["buyerName"] == "P2 CUSTOMER"
    assert accessory["totals"]["grandTotalAmount"] == "61308.02"
    assert [(l["description"], l["category"], l["netAmount"]) for l in accessory["lineItems"]] == [
        ("Roof Rail Set - Scorpio", "ACCESSORY_GENUINE", "4917"), ("Dual USB Car Charger", "ACCESSORY_NON_GENUINE", "647.01"),
        ("CGST", "TAX_LINE", "100"),
    ]
    assert vehicle["booking"]["salesConsultant"] == "K K SATHAPATHI"
    assert vehicle["booking"]["dealerBranch"] == "Jajpur"
    assert vehicle["booking"]["bookingDate"] == "2026-08-31"
    assert vehicle["booking"]["expectedDelivery"] == "2026-09-30"
    assert vehicle["delivery"] is None

    # A new fact changes the ETag.
    add_ready_document(journey, "aadhaar", aadhaar_number="123412341234")
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        from audit_core.uc03_p2_runtime import note_facts_changed
        note_facts_changed(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id, reason="t")
    assert client.get(base, headers={"If-None-Match": etag}).status_code == 200


def test_compliance_report_extends_legacy_with_ledger_and_verdict(journey):
    _seed_deal(journey)
    client = TestClient(app, raise_server_exceptions=False)
    base = f"/p2/v1/tenants/{journey.tenant_id}/journeys/{journey.journey_id}/360"
    report = client.get(f"{base}/compliance-report")
    assert report.status_code == 200, report.text
    body = report.json()
    assert body["header"]["journeyId"] == str(journey.journey_id)
    assert body["verdict"]["code"] in {"INCOMPLETE", "NON_COMPLIANT"}
    # Printable by anyone who can open the Journey, but a draft until the TL reviews the delivery.
    assert body["review"]["status"] == "DRAFT" and body["review"]["label"].startswith("Draft")
    assert "BOOKING" in body["controls"] and body["controls"]["BOOKING"]
    labels = {line["label"] for line in body["deal"]["flaggedLines"]}
    # The essential kit is offered on the booking only: not billed. The
    # ex-showroom price is billed and has no standard: nothing to flag (the
    # booking's figure is never compared, 2026-11-02).
    assert "Essential kit" in labels and "Ex-showroom price" not in labels
    assert client.get(f"{base}/duplicates").json() == {"pairs": []}
    # The crisp report (2026-11-09): what is on file and what is missed, and
    # until a closure decides them, the observations with a suggested severity.
    checklist = body["documentChecklist"]
    assert checklist and {"label", "stage", "requirement", "onFile"} <= set(checklist[0])
    assert body["reviewerClosure"] is None
    assert all(c["suggestedSeverity"] in {"HIGH", "MEDIUM", "LOW"} for c in body["observationCandidates"])


def test_before_any_billing_document_nothing_is_current(journey):
    """No billing document yet: the booking docket's figures are shown as
    offered, never current (product owner 2026-11-02: no line item in the
    booking is confirmed; only what a billing document carries is)."""
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(
            text(
                """
                INSERT INTO auditcore.commercial_lines (tenant_id, journey_id, component_key, standard_amount, actual_amount)
                VALUES (:t, :j, 'ex_showroom_price', 1000000, 1000000), (:t, :j, 'accessories_cost', 20000, 20000)
                """
            ),
            {"t": journey.tenant_id, "j": journey.journey_id},
        )
        _source(connection, journey, "COMMERCIAL", "ex_showroom_price", "booking_form", "1000000")
        _source(connection, journey, "COMMERCIAL", "accessories_cost", "booking_form", "20000")
        summary = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)["summary"]
    assert summary["invoiceIsSourceOfTruth"] is False
    assert summary["net"]["current"] is None and summary["payable"] is None
    assert Decimal(summary["net"]["booking"]) == 1020000
    assert summary["variance"]["currentVsStandard"] is None
    assert {a["key"] for a in summary["awaiting"]} == {"ex_showroom_price", "accessories_cost"}


def test_a_line_awaits_its_own_document_and_is_never_zeroed_by_another_invoice(journey):
    """2026-10-20 (R2): each invoice serves only its own lines. An accessory
    invoice says nothing about the vehicle: until the vehicle invoice is on
    file the vehicle line awaits it (booking figure shown, labelled, no
    variance of its own) instead of counting at nil. Corrects the earlier
    decision that any invoice switched every unbilled line to nil."""
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(
            text(
                """
                INSERT INTO auditcore.commercial_lines (tenant_id, journey_id, component_key, standard_amount, actual_amount)
                VALUES (:t, :j, 'ex_showroom_price', 1000000, 1000000), (:t, :j, 'accessories_cost', 20000, 20000),
                       (:t, :j, 'extended_warranty_amount', 15000, 15000)
                """
            ),
            {"t": journey.tenant_id, "j": journey.journey_id},
        )
        _source(connection, journey, "COMMERCIAL", "ex_showroom_price", "booking_form", "1000000")
        _source(connection, journey, "COMMERCIAL", "accessories_cost", "booking_form", "20000")
        _source(connection, journey, "COMMERCIAL", "extended_warranty_amount", "booking_form", "15000")
        _source(connection, journey, "COMMERCIAL", "accessories_cost", "accessory_invoice_dms", "22000")
        view = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
    summary = view["summary"]
    assert summary["invoiceIsSourceOfTruth"] is True and summary["vehicleInvoiceOnFile"] is False
    rows = {r["key"]: r for g in view["categories"] for r in g["components"]}
    assert Decimal(rows["accessories_cost"]["variance"]) == 2000
    vehicle = rows["ex_showroom_price"]
    # Awaiting its own bill, with no amount: the booking's figure is never
    # current (2026-11-02).
    assert vehicle["awaiting"] == "vehicle invoice" and vehicle["current"] is None
    assert vehicle["currentSource"] is None and vehicle["variance"] is None
    assert "AWAITING_DOCUMENT" in vehicle["flags"] and "NOT_INVOICED" not in vehicle["flags"]
    warranty = rows["extended_warranty_amount"]
    # No invoice of its own is asked for (2026-11-11): it waits for the vehicle's bill.
    assert warranty["awaiting"] == "vehicle invoice" and warranty["current"] is None
    # Variance vs standard is Current net less Standard net, on the billed lines.
    assert Decimal(summary["net"]["current"]) == 22000 and Decimal(summary["net"]["standard"]) == 20000
    assert Decimal(summary["variance"]["currentVsStandard"]) == 2000
    assert summary["variance"]["awaiting"] is None


def test_once_the_vehicle_invoice_is_on_file_only_the_invoice_counts(journey):
    """Invoice is the source of truth: the booking form's figures no longer
    price a line the invoice bills. The booking quoted the vehicle 20,000
    over standard; the invoice bills it at standard. Registration is billed
    by the RTO challan, not by the vehicle invoice: until the challan is on
    file it awaits it at the booking figure (2026-10-20, R2), and only once
    the deal is closed without it is it not invoiced."""
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(
            text(
                """
                INSERT INTO auditcore.commercial_lines (tenant_id, journey_id, component_key, standard_amount, actual_amount)
                VALUES (:t, :j, 'ex_showroom_price', 1000000, 1000000), (:t, :j, 'registration_charges', 90000, 95000)
                """
            ),
            {"t": journey.tenant_id, "j": journey.journey_id},
        )
        _source(connection, journey, "COMMERCIAL", "ex_showroom_price", "booking_form", "1020000")
        _source(connection, journey, "COMMERCIAL", "registration_charges", "booking_form", "95000")
        _source(connection, journey, "COMMERCIAL", "ex_showroom_price", "tax_invoice_tally", "1000000")
        _source(connection, journey, "DISCOUNT", "CORPORATE_PRIVILEGE", "booking_form", "5000")
        connection.execute(
            text(
                """
                INSERT INTO auditcore.discount_applications (
                    tenant_id, journey_id, discount_key, standard_eligible_amount, actual_discount_amount,
                    eligibility_result, actual_source_kind
                ) VALUES (:t, :j, 'CORPORATE_PRIVILEGE', 0, 5000, 'NOT_ELIGIBLE', 'EVIDENCE')
                """
            ),
            {"t": journey.tenant_id, "j": journey.journey_id},
        )
        view = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
    summary = view["summary"]
    assert summary["invoiceIsSourceOfTruth"] is True
    # Booking still shown as offered, never used for a billed line.
    assert Decimal(summary["net"]["booking"]) == 1110000
    rows = {r["key"]: r for g in view["categories"] for r in g["components"]}
    assert Decimal(rows["ex_showroom_price"]["variance"]) == 0
    rto = rows["road_tax_registration"]
    assert rto["awaiting"] == "RTO challan" and rto["current"] is None and rto["variance"] is None
    assert "NOT_INVOICED" not in rto["flags"]
    assert rows["registration_charges"]["partOf"] == "road_tax_registration"
    # The corporate discount is on the booking only: not given (2026-11-02).
    corporate = next(d for d in view["discounts"] if d["key"] == "CORPORATE_PRIVILEGE")
    assert corporate["current"] is None and "NOT_INVOICED" in corporate["flags"]
    assert Decimal(summary["net"]["current"]) == 1000000
    assert Decimal(summary["variance"]["currentVsStandard"]) == 0
    assert summary["variance"]["awaiting"] is None
    corporate = next(d for d in view["discounts"] if d["key"] == "CORPORATE_PRIVILEGE")
    assert corporate["current"] is None and corporate["variance"] is None

    # Delivered and past the settlement window without a challan: not invoiced.
    from datetime import UTC, datetime, timedelta
    add_ready_document(journey, "gate_pass", delivery_date=(datetime.now(UTC).date() - timedelta(days=30)).isoformat())
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        closed = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
    rto = next(r for g in closed["categories"] for r in g["components"] if r["key"] == "road_tax_registration")
    assert rto["awaiting"] is None and Decimal(rto["current"]) == 0 and Decimal(rto["variance"]) == -90000
    assert "NOT_INVOICED" in rto["flags"]
    assert Decimal(closed["summary"]["variance"]["currentVsStandard"]) == -90000


def test_discount_without_entitlement_is_an_over_grant(journey):
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(
            text(
                """
                INSERT INTO auditcore.discount_applications (
                    tenant_id, journey_id, discount_key, standard_eligible_amount, actual_discount_amount,
                    eligibility_result, actual_source_kind
                ) VALUES (:t, :j, 'CORPORATE_PRIVILEGE', NULL, 5000, 'NOT_ELIGIBLE', 'EVIDENCE')
                """
            ),
            {"t": journey.tenant_id, "j": journey.journey_id},
        )
        # Given on a billing document (a booking docket's offer is never
        # measured, 2026-11-02).
        _source(connection, journey, "DISCOUNT", "CORPORATE_PRIVILEGE", "tax_invoice_tally", "5000")
        _source(connection, journey, "COMMERCIAL", "ex_showroom_price", "tax_invoice_tally", "1000000")
        _standard_price(connection, journey, "1000000")
        row = next(d for d in deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)["discounts"]
                   if d["key"] != "MANAGEMENT_REFERRAL")
    assert Decimal(row["entitled"]) == 0 and Decimal(row["variance"]) == 5000
    assert "OVER_ENTITLEMENT" in row["flags"] and row["verdict"]["status"] == "OVER_ENTITLEMENT"


def _confirm_inhouse(journey) -> None:
    """The PC's confirmation that the insurance was taken through the dealer."""
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        updated = connection.execute(
            text("UPDATE auditcore.insurance_records SET insurance_source='INHOUSE', insurance_source_set_at_utc=now() "
                 "WHERE tenant_id=:t AND journey_id=:j"),
            {"t": journey.tenant_id, "j": journey.journey_id}).rowcount
        if not updated:
            connection.execute(
                text("INSERT INTO auditcore.insurance_records (tenant_id, journey_id, insurer_name, source_kind, "
                     "insurance_source, insurance_source_set_at_utc) VALUES (:t, :j, 'Zurich Kotak', 'EVIDENCE', "
                     "'INHOUSE', now())"),
                {"t": journey.tenant_id, "j": journey.journey_id})


def test_insurance_taken_reads_the_cover_note_not_the_bookings_zero(journey):
    """The booking form prices insurance at 0 (customer to arrange), then a
    cover note arrives: the policy exists, the premium is what the cover
    bills, and every tab says so."""
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        _source(connection, journey, "COMMERCIAL", "insurance_amount", "booking_form", "0")
        connection.execute(
            text(
                """
                INSERT INTO auditcore.commercial_lines (tenant_id, journey_id, component_key, standard_amount,
                    actual_amount, actual_source_kind, source_reference)
                VALUES (:t, :j, 'insurance_amount', 71809, 0, 'EVIDENCE', 'booking_form:x')
                """
            ),
            {"t": journey.tenant_id, "j": journey.journey_id},
        )
    cover = add_ready_document(journey, "insurance_cover", insurer_name="Zurich Kotak", policy_number="MKG/P30598174",
                               premium_amount="62,029", add_ons=["CONSUMABLES COVER", "ENGINE PROTECT"])
    # The PC confirms it in-house: a policy alone is not insurance taken with
    # the car (product owner 2026-11-02).
    _confirm_inhouse(journey)
    # delivery has started: the Deal screen shows the variance only from then on (2026-10-28)
    add_evidence(journey, di_document_id=uuid4(), document_type_key="gate_pass", process_area="DELIVERY")
    client = TestClient(app, raise_server_exceptions=False)
    base = f"/p2/v1/tenants/{journey.tenant_id}/journeys/{journey.journey_id}/360"
    vehicle = client.get(f"{base}/vehicle").json()
    insurance = vehicle["addons"]["insurance"]
    assert insurance["taken"] is True and insurance["amount"] == "62029" and insurance["amountSource"] == "billed"
    assert insurance["provider"] == "Zurich Kotak" and insurance["documentIds"] == [str(cover)]
    assert insurance["details"]["policyNumber"] == "MKG/P30598174"
    assert client.get(f"{base}/addons").json()["taken"]["insurance"]["taken"] is True
    row = next(r for g in client.get(f"{base}/deal").json()["categories"] for r in g["components"]
               if r["key"] == "insurance_amount")
    assert Decimal(row["booking"]) == 0 and row["billed"] == "62029" and Decimal(row["variance"]) == -9780


def test_the_same_receipt_read_with_another_date_counts_once(journey):
    """SHI-SS-261028-001 (2026-11-16): receipt PB/26-27/0824 for Rs 45,837 read as 22 Oct
    and, from a second scan, as 23 Oct was counted twice on the payments tab while its
    duplicate task said only one was counted."""
    add_receipt_payment(journey, amount="45837", receipt_number="PB/26-27/0824", receipt_date="2026-10-22")
    add_receipt_payment(journey, amount="45837", receipt_number="PB/26-27/0824", receipt_date="2026-10-23")
    client = TestClient(app, raise_server_exceptions=False)
    base = f"/p2/v1/tenants/{journey.tenant_id}/journeys/{journey.journey_id}/360"
    items = [i for i in client.get(f"{base}/payments").json()["items"] if i["receiptNumber"] == "PB/26-27/0824"]
    assert sorted(i["counted"] for i in items) == [False, True]
    [later] = [i for i in items if not i["counted"]]
    assert "a date read differently" in later["notCountedReason"]


def test_duplicate_receipts_count_once_and_receipts_meet_the_bank_statement(journey):
    add_receipt_payment(journey, amount="84308", receipt_number="AMP-B/04824/26-27", receipt_date="2026-09-11")
    add_receipt_payment(journey, amount="84308", receipt_number="AMP-B/04824/26-27", receipt_date="2026-09-11")
    add_receipt_payment(journey, amount="21000", receipt_number="AMP-B/04001/26-27", receipt_date="2026-09-01")
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(
            text("UPDATE auditcore.payments SET payment_reference='UTR526612345678', payment_method_code='NEFT' "
                 "WHERE tenant_id=:t AND receipt_number='AMP-B/04824/26-27'"),
            {"t": journey.tenant_id},
        )
    statement = add_ready_document(journey, "bank_statement_extract", bank_name="HDFC Bank", transaction_date="12/09/2026",
                                   transaction_description="NEFT CR UTR526612345678 BISWABHANU", reference_no="526612345678",
                                   credit_amount="84,308.00", running_balance="1,20,000")
    add_ready_document(journey, "bank_statement_extract", bank_name="HDFC Bank", transaction_date="2026-09-20",
                       transaction_description="CASH DEP", credit_amount="5000")
    client = TestClient(app, raise_server_exceptions=False)
    base = f"/p2/v1/tenants/{journey.tenant_id}/journeys/{journey.journey_id}/360"
    view = client.get(f"{base}/payments").json()
    by_number = {}
    for item in view["items"]:
        by_number.setdefault(item["receiptNumber"], []).append(item)
    first, second = by_number["AMP-B/04824/26-27"]
    assert first["counted"] is True and second["counted"] is False
    assert second["duplicateOf"] == first["paymentId"]
    assert "same receipt number, amount and date" in second["notCountedReason"]
    assert view["duplicates"] == 1
    assert Decimal(view["receiptsTotal"]) == 105308  # 84308 once, plus 21000
    assert Decimal(client.get(base).json()["money"]["paid"]["receipts"]) == 105308
    # The counted receipt meets its statement credit by UTR; the duplicate gets nothing.
    assert first["bankStatement"]["status"] == "MATCHED" and first["bankStatement"]["method"] == "UTR"
    assert first["bankStatement"]["documentId"] == str(statement)
    assert second["bankStatement"] is None
    (other,) = by_number["AMP-B/04001/26-27"]
    assert other["bankStatement"]["status"] == "UNMATCHED"
    bank = view["bankStatement"]
    assert Decimal(bank["creditsTotal"]) == 89308 and Decimal(bank["matchedTotal"]) == 84308
    assert bank["matched"] == 1 and bank["unmatchedCredits"] == 1 and bank["receiptsWithoutCredit"] == 1
    matched = next(line for line in bank["lines"] if line["matchedPaymentId"])
    assert matched["matchedReceipt"] == "AMP-B/04824/26-27" and matched["date"] == "2026-09-12"


def test_one_bank_transfer_read_as_two_receipt_numbers_counts_once(journey):
    """Live 2026-11-04 (UTK-SA-261103-008): one Rs 75,000 transfer, reference
    CR/828411245393, read on two receipts as "CDAM/2627/02127" and
    "CDAM/2026/0212": counted twice. The same transfer on another day, or a
    receipt with no bank reference, is not a duplicate."""
    add_receipt_payment(journey, amount="75000", receipt_number="CDAM/2627/02127", receipt_date="2026-10-13")
    add_receipt_payment(journey, amount="75000", receipt_number="CDAM/2026/0212", receipt_date="2026-10-13")
    add_receipt_payment(journey, amount="5000", receipt_number="CDAM/2627/02200", receipt_date="2026-10-13")
    add_receipt_payment(journey, amount="5000", receipt_number="CDAM/2627/02201", receipt_date="2026-10-13")
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(
            text("UPDATE auditcore.payments SET payment_reference='CR/828411245393 TILOTTAM' "
                 "WHERE tenant_id=:t AND amount=75000"),
            {"t": journey.tenant_id},
        )
    client = TestClient(app, raise_server_exceptions=False)
    base = f"/p2/v1/tenants/{journey.tenant_id}/journeys/{journey.journey_id}/360"
    view = client.get(f"{base}/payments").json()
    second = next(i for i in view["items"] if i["receiptNumber"] == "CDAM/2026/0212")
    assert second["counted"] is False and "same bank reference" in second["notCountedReason"]
    assert Decimal(view["receiptsTotal"]) == 85000  # 75000 once, both receipts of 5000
    assert Decimal(client.get(base).json()["money"]["paid"]["receipts"]) == 85000


def test_a_receipt_uploaded_again_with_its_number_misread_counts_once(journey):
    """Product owner 2026-11-26 (UTK-JP-261031-007: "1,99,000 is coming duplicate
    why"): the same receipts uploaded on 31 Oct and again on 10 Nov. The cash
    receipt was read once with no number and once as CRBM/2627/00927, the RTGS
    receipt as SM/2627/04806 and as BRBM/2627/04806: Rs 6,99,000 counted twice
    on the Payments tab, the Deal and the Audit Summary."""
    add_receipt_payment(journey, amount="199000", receipt_number=None, receipt_date="2026-10-26")
    add_receipt_payment(journey, amount="500000", receipt_number="SM/2627/04806", receipt_date="2026-10-26")
    add_receipt_payment(journey, amount="199000", receipt_number="CRBM/2627/00927", receipt_date="2026-10-26")
    add_receipt_payment(journey, amount="500000", receipt_number="BRBM/2627/04806", receipt_date="2026-10-26")
    add_receipt_payment(journey, amount="200000", receipt_number="BRBM/2627/04839", receipt_date="2026-10-26")
    client = TestClient(app, raise_server_exceptions=False)
    base = f"/p2/v1/tenants/{journey.tenant_id}/journeys/{journey.journey_id}/360"
    view = client.get(f"{base}/payments").json()
    unread = next(i for i in view["items"] if i["receiptNumber"] is None)
    assert unread["counted"] is False and unread["notCountedReason"] == (
        "Duplicate: the same amount and date as receipt CRBM/2627/00927; the number on this copy was not read")
    again = next(i for i in view["items"] if i["receiptNumber"] == "BRBM/2627/04806")
    assert again["counted"] is False and again["notCountedReason"] == (
        "Duplicate: the same receipt as SM/2627/04806 (same amount and date; the letters of its number read "
        "as BRBM/2627/04806 on this copy)")
    assert view["duplicates"] == 2 and Decimal(view["receiptsTotal"]) == 899000
    # The Deal and the Audit Summary count the same money.
    assert Decimal(client.get(base).json()["money"]["paid"]["receipts"]) == 899000
    # The booking / delivery split reads the same rule: no copy is in it.
    from audit_core.uc03_p2_stage import receipt_split

    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        split = receipt_split(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
    assert sum(Decimal(str(e["amount"])) for stage in ("BOOKING", "DELIVERY") for e in split[stage]) == 899000


def _finance_record(journey, *, linked_receipt: str | None = None, amount: str | None = None) -> None:
    """A financed deal; its loan disbursement linked to the receipt with this
    number, or entered with no receipt (``amount``)."""
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        payment_id = connection.execute(
            text("SELECT payment_id FROM auditcore.payments WHERE tenant_id=:t AND journey_id=:j "
                 "AND receipt_number=:n ORDER BY created_at_utc LIMIT 1"),
            {"t": journey.tenant_id, "j": journey.journey_id, "n": linked_receipt},
        ).scalar_one_or_none() if linked_receipt else None
        connection.execute(
            text("INSERT INTO auditcore.finance_records (tenant_id, journey_id, finance_type_code, provider_name, "
                 "financed_amount, source_kind, loan_disbursement_payment_id, loan_disbursement_amount, "
                 "loan_disbursement_confidence) VALUES (:t, :j, 'LOAN', 'HDFC BANK LTD', 1500, 'EVIDENCE', :p, "
                 "COALESCE(CAST(:a AS numeric), (SELECT amount FROM auditcore.payments WHERE payment_id=:p)), 'HIGH')"),
            {"t": journey.tenant_id, "j": journey.journey_id, "p": payment_id, "a": amount},
        )


def test_the_loan_receipt_is_the_loan_received_not_a_customer_receipt(journey):
    # 2026-11-02: a loan paid against a receipt showed under the customer's
    # receipts, and "Loan received" was 0 (141 bookings on live).
    _seed_deal(journey)
    add_receipt_payment(journey, amount="50000", receipt_number="R-1", receipt_date="2026-10-01")
    add_receipt_payment(journey, amount="650000", receipt_number="R-2", receipt_date="2026-10-12")
    _finance_record(journey, linked_receipt="R-2")
    client = TestClient(app, raise_server_exceptions=False)
    base = f"/p2/v1/tenants/{journey.tenant_id}/journeys/{journey.journey_id}/360"
    view = client.get(f"{base}/payments").json()
    flags = {i["receiptNumber"]: i["isLoanReceipt"] for i in view["items"]}
    assert flags == {"R-1": False, "R-2": True}
    assert Decimal(view["receiptsTotal"]) == 50000
    assert Decimal(view["loanDisbursed"]) == 650000 and Decimal(view["loanReceiptsTotal"]) == 650000
    assert Decimal(view["paidTotal"]) == 700000  # the same total as before the split
    assert view["loanWithoutReceipt"] is None
    paid = client.get(base).json()["money"]["paid"]  # the Deal's summary agrees
    assert (Decimal(paid["receipts"]), Decimal(paid["loan"]), Decimal(paid["total"])) == (50000, 650000, 700000)


def test_a_link_to_a_second_copy_stands_for_the_copy_counted(journey):
    add_receipt_payment(journey, amount="650000", receipt_number="R-2", receipt_date="2026-10-12")
    add_receipt_payment(journey, amount="650000", receipt_number="R-2", receipt_date="2026-10-12")
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        second = connection.execute(
            text("SELECT payment_id FROM auditcore.payments WHERE tenant_id=:t AND journey_id=:j "
                 "ORDER BY created_at_utc DESC LIMIT 1"), {"t": journey.tenant_id, "j": journey.journey_id},
        ).scalar_one()
        connection.execute(
            text("INSERT INTO auditcore.finance_records (tenant_id, journey_id, finance_type_code, provider_name, "
                 "source_kind, loan_disbursement_payment_id, loan_disbursement_amount, loan_disbursement_confidence) "
                 "VALUES (:t, :j, 'LOAN', 'HDFC BANK LTD', 'EVIDENCE', :p, 650000, 'PC_CONFIRMED')"),
            {"t": journey.tenant_id, "j": journey.journey_id, "p": second},
        )
        view = payments(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
    counted = [i for i in view["items"] if i["counted"]]
    assert [i["isLoanReceipt"] for i in counted] == [True]
    assert Decimal(view["receiptsTotal"]) == 0 and Decimal(view["loanDisbursed"]) == 650000
    assert Decimal(view["paidTotal"]) == 650000


def test_a_disbursement_with_no_receipt_is_the_loan_and_every_receipt_the_customers(journey):
    add_receipt_payment(journey, amount="50000", receipt_number="R-1", receipt_date="2026-10-01")
    _finance_record(journey, amount="600000")
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        view = payments(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
    assert [i["isLoanReceipt"] for i in view["items"]] == [False]
    assert Decimal(view["receiptsTotal"]) == 50000 and Decimal(view["loanDisbursed"]) == 600000
    assert Decimal(view["paidTotal"]) == 650000


def test_one_certificate_however_many_times_it_was_read(journey):
    full = add_ready_document(journey, "scrappage_certificate_of_deposit", certificate_number="COD2026091HR26AW8810",
                              trade_number="33080926232094421528", old_vehicle_registration_number="HR26AW8810",
                              old_vehicle_model="SANTRO", current_holder_name="P2 CUSTOMER", trade_date="2026-09-08")
    partial = add_ready_document(journey, "scrappage_certificate_of_deposit", trade_number="33080926232094421528",
                                 current_holder_name="P2 CUSTOMER", state_of_scrapping="Haryana")
    add_ready_document(journey, "scrappage_certificate_of_deposit", certificate_number="COD-OTHER", old_vehicle_model="ALTO")
    client = TestClient(app, raise_server_exceptions=False)
    base = f"/p2/v1/tenants/{journey.tenant_id}/journeys/{journey.journey_id}/360"
    certificates = client.get(f"{base}/tradein").json()["certificates"]
    assert len(certificates) == 2
    merged = next(c for c in certificates if c["tradeNumber"] == "33080926232094421528")
    assert set(merged["documentIds"]) == {str(full), str(partial)}
    assert merged["certificateNumber"] == "COD2026091HR26AW8810" and merged["oldVehicleModel"] == "SANTRO"
    assert merged["stateOfScrapping"] == "Haryana"  # from the partial reading


def test_documents_never_ask_to_verify_an_empty_field(journey):
    """Reported live (2026-09-30): the Documents tab said "To verify" on every
    field the extractor left blank (Booking date, Total price, ...). Only a
    value that was read, below the 90% bar, needs a look -- the same rule the
    review tasks apply (uc03_p2_stage.unreviewed_fields)."""
    from p2_support import add_evidence, add_extracted_field

    from audit_core.uc03_p2_journey360 import documents

    document_id = uuid4()
    add_evidence(journey, di_document_id=document_id, document_type_key="pan_card")
    add_extracted_field(journey, di_document_id=document_id, field_key="pan_number", value="ABCDE1234F",
                        confidence=92.0, document_type="pan_card")
    add_extracted_field(journey, di_document_id=document_id, field_key="pan_name", value="Sujata",
                        confidence=60.0, document_type="pan_card")
    add_extracted_field(journey, di_document_id=document_id, field_key="date_of_birth", value=None,
                        confidence=None, document_type="pan_card")
    add_extracted_field(journey, di_document_id=document_id, field_key="father_name", value="",
                        confidence=None, document_type="pan_card")
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        view = documents(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)

    [document] = view["documents"]
    by_key = {f["key"]: f for f in document["fields"]}
    assert by_key["pan_number"]["needsReview"] is False
    assert by_key["pan_name"]["needsReview"] is True
    assert by_key["date_of_birth"]["needsReview"] is False
    assert by_key["father_name"]["needsReview"] is False
    assert document["needsReview"] == 1


def test_vehicle_section_carries_what_the_header_strip_used_to(journey):
    """Issue 10 (2026-09-30): the Journey 360 header strip was removed as a
    duplicate; registration, financier, insurer and the start date now live
    on the Vehicle tab."""
    from audit_core.uc03_p2_journey360 import vehicle

    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(
            text("INSERT INTO auditcore.finance_records (tenant_id, journey_id, provider_name) VALUES (:t, :j, 'HDFC Bank')"),
            {"t": journey.tenant_id, "j": journey.journey_id},
        )
        view = vehicle(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
    assert view["journey"]["financier"] == "HDFC Bank"
    assert view["journey"]["startedAtUtc"] is not None
    assert view["journey"]["registrationNumber"] is None and view["journey"]["insurer"] is None


def test_opted_lines_read_the_billing_documents_never_the_booking_form(journey):
    """Decision 2026-09-30: the Deal tab shows what the customer opted for
    on the discounts, accessories and extended warranty; once an invoice is
    read, the invoice says and a line it does not carry is opted out.
    2026-11-03: the booking docket is information only (product owner
    2026-11-02), so until a billing document bills a line it is not taken."""
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        _source(connection, journey, "COMMERCIAL", "essential_kit_amount", "booking_form", "15000")
        _source(connection, journey, "COMMERCIAL", "additional_warranty_amount", "booking_form", "0")
        _source(connection, journey, "DISCOUNT", "CASH_DISCOUNT", "booking_form", "20000")
        view = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
    rows = {r["key"]: r for g in view["categories"] for r in g["components"]}
    assert rows["essential_kit_amount"]["opted"] == {"taken": False, "source": None}
    assert rows["additional_warranty_amount"]["opted"] == {"taken": False, "source": None}
    assert view["discounts"][0]["opted"] == {"taken": False, "source": None}
    # Not confirmed in-house: shown, kept out of the deal (2026-11-02).
    assert view["insurance"] == {"source": "INHOUSE", "decidedBy": "DEFAULT", "decidedAt": None, "actorId": None,
                                 "basis": None, "invoiceOnFile": False, "vehicleInvoiced": False, "inDeal": False,
                                 "pcAnswer": None, "pcMayDecide": True}

    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        _source(connection, journey, "COMMERCIAL", "ex_showroom_price", "tax_invoice_tally", "1005000")
        _source(connection, journey, "COMMERCIAL", "additional_warranty_amount", "ew_invoice", "12000")
        view = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
    rows = {r["key"]: r for g in view["categories"] for r in g["components"]}
    assert rows["ex_showroom_price"].get("opted") is None  # the vehicle price is never opted out
    # 2026-10-20 (R2): the accessories are billed by the accessory invoice;
    # the vehicle invoice says nothing about them, so they are not taken
    # until the accessory invoice is on file.
    assert rows["essential_kit_amount"]["opted"] == {"taken": False, "source": None}
    assert rows["additional_warranty_amount"]["opted"] == {"taken": True, "source": "invoice"}
    assert view["discounts"][0]["opted"] == {"taken": False, "source": "invoice"}


def test_self_insurance_keeps_the_premium_out_of_every_total(journey):
    from audit_core.uc03_p2_deal_actions import set_insurance_source

    _seed_deal(journey)
    add_ready_document(journey, "tax_invoice_tally", invoice_number="INV-1")
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        unconfirmed = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
        # The premium counts once it is confirmed in-house (2026-11-02).
        set_insurance_source(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id, source="INHOUSE",
                             actor_id=journey.actor_id, reason="Dealer policy", correlation_id="c0", via="DEAL_TAB")
        before = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
        set_insurance_source(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id, source="SELF",
                             actor_id=journey.actor_id, reason="Customer brought own policy", correlation_id="c",
                             via="DEAL_TAB")
        after = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
    assert unconfirmed["insurance"]["inDeal"] is False
    assert next(g for g in unconfirmed["categories"] if g["code"] == "INSURANCE")["excluded"] is True
    assert before["insurance"]["source"] == "INHOUSE" and before["insurance"]["vehicleInvoiced"] is True
    assert before["insurance"]["inDeal"] is True
    assert before["insurance"]["invoiceOnFile"] is False  # the cover note is not an invoice
    # The essential kit is on the booking only: offered, not billed.
    assert Decimal(before["summary"]["gross"]["booking"]) == 1055000 and before["summary"]["components"] == 2
    assert after["insurance"]["source"] == "SELF" and after["insurance"]["decidedBy"] == "PC"
    insurance = next(g for g in after["categories"] if g["code"] == "INSURANCE")
    assert insurance["excluded"] is True and insurance["components"][0]["excluded"] is True
    assert insurance["components"][0]["opted"] == {"taken": False, "source": "insurance"}
    assert next(g for g in before["categories"] if g["code"] == "INSURANCE")["components"][0]["opted"] == {"taken": True, "source": "insurance"}
    assert Decimal(insurance["components"][0]["billed"]) == 40000  # still shown
    assert Decimal(after["summary"]["gross"]["booking"]) == 1015000 and after["summary"]["components"] == 1
    assert Decimal(after["summary"]["net"]["current"]) == Decimal(before["summary"]["net"]["current"]) - 40000
    assert Decimal(after["summary"]["payable"]) == Decimal(before["summary"]["payable"]) - 40000


def test_management_referral_is_a_standard_line_opted_out_until_the_tl_opts_in(journey):
    """Decision 2026-09-30: MR is in the standard, opted out by default, no
    document carries it; a Team Lead opts the journey in with an amount."""
    _seed_deal(journey)
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        before = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
        connection.execute(
            text("""INSERT INTO auditcore.p2_management_referrals (tenant_id, journey_id, opted, amount, reason, set_by_role)
                    VALUES (:t, :j, true, 12000, 'Dealer principal referral', 'TL')"""),
            {"t": journey.tenant_id, "j": journey.journey_id},
        )
        after = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
    mr = next(d for d in before["discounts"] if d["key"] == "MANAGEMENT_REFERRAL")
    assert mr["label"] == "Management referral (MR)" and mr["opted"] == {"taken": False, "source": "tl"}
    assert Decimal(mr["entitled"]) == 0 and mr["billed"] is None and mr["variance"] is None and mr["management"]["opted"] is False
    mr = next(d for d in after["discounts"] if d["key"] == "MANAGEMENT_REFERRAL")
    assert mr["opted"] == {"taken": True, "source": "tl"} and mr["entitled"] == "12000.00"
    assert mr["management"]["amount"] == "12000.00" and mr["management"]["setByRole"] == "TL"
    assert Decimal(after["summary"]["discounts"]["standard"]) == Decimal(before["summary"]["discounts"]["standard"]) + 12000


def test_a_document_reported_under_two_spellings_of_its_type_is_one_source(journey):
    """2026-09-30: the insurance line listed "Booking Docket" twice, once per
    spelling of the type. One document, one entry, the booking column once."""
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        _source(connection, journey, "COMMERCIAL", "insurance_amount", "booking_docket", "96082")
        _source(connection, journey, "COMMERCIAL", "insurance_amount", "Booking Docket", "96082")
        view = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
    row = next(r for g in view["categories"] for r in g["components"] if r["key"] == "insurance_amount")
    assert Decimal(row["booking"]) == 96082 and row["billed"] is None
    assert [(s["document"], s["amount"]) for s in row["sources"]] == [("Booking Docket", "96082.00")]


# ------------------------------------------- vehicle invoice amount includes tax
# 2026-10-20 (R1): the ex-showroom is this invoice's own selling price plus
# GST at this invoice's own rate; nothing is borrowed from another invoice.

_PRATEEK = {"invoice_purpose": "VEHICLE_SALE", "taxable_amount": "998571.57", "invoice_discount_amount": "17857",
            "cgst_amount": "199714.31", "sgst_amount": "199714.31"}


def test_vehicle_invoice_amount_is_the_selling_price_plus_gst_at_its_own_rate():
    from audit_core.uc03_invoice_materialization import read_invoice

    reading = read_invoice("tax_invoice_tally", dict(_PRATEEK))
    # selling price 9,98,571.57 + 17,857 = 10,16,428.57 at 40% GST: the
    # cost sheet's 14,23,001 to the rupee (the earlier taxable + discount +
    # printed GST read 14,15,857.19).
    assert reading["vehicle"]["gstRate"] == Decimal("0.4")
    assert reading["lines"]["ex_showroom_price"] == Decimal("1423000.00")
    discount = reading["discounts"]["UNCLASSIFIED_DISCOUNT"]
    assert discount["printed"] == Decimal(17857) and discount["amount"] == Decimal("24999.80")
    assert reading["issues"] == []


def test_vehicle_invoice_taxes_are_never_borrowed_from_another_invoice():
    from audit_core.uc03_invoice_materialization import read_invoice

    without = read_invoice("tax_invoice_tally", {"invoice_purpose": "VEHICLE_SALE", "taxable_amount": "998571.57",
                                                 "invoice_discount_amount": "17857"})
    assert "ex_showroom_price" not in without["lines"]
    assert [i["code"] for i in without["issues"]] == ["TAXES_NOT_READ"]
    assert without["discounts"]["UNCLASSIFIED_DISCOUNT"]["amount"] is None


def test_vehicle_invoice_igst_and_cess_count_like_cgst_and_sgst():
    from audit_core.uc03_invoice_materialization import read_invoice

    reading = read_invoice("customer_invoice_dms", {"taxable_amount": "100000", "igst_amount": "28000",
                                                    "cess_amount": "22000"})
    assert reading["family"] == "VEHICLE" and reading["vehicle"]["gstRate"] == Decimal("0.5")
    assert reading["lines"]["ex_showroom_price"] == Decimal("150000.00")


def test_only_the_vehicle_invoice_gets_gst_added():
    from audit_core.uc03_invoice_materialization import read_invoice

    accessory = read_invoice("accessory_invoice_tally", {"grand_total_amount": "78688.04", "cgst_amount": "6000"})
    assert accessory["lines"] == {"accessories_cost": Decimal("78688.04")}
    assert accessory["netPayable"] == Decimal("78688.04")


def test_the_etag_changes_with_the_deployed_build(journey, monkeypatch):
    """A fix to how a screen is calculated must reach a Journey whose data has not changed."""
    from audit_core import uc03_p2_journey360 as model

    def etag():
        with journey.engine.begin() as connection:
            set_tenant_context(connection, journey.tenant_id)
            return model.journey_etag(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)

    monkeypatch.setattr(model, "release_version", lambda: "build-a")
    first = etag()
    assert etag() == first  # unchanged data and build: same key, so 304 still works
    monkeypatch.setattr(model, "release_version", lambda: "build-b")
    assert etag() != first


def test_the_deal_screen_shows_no_variance_until_delivery_has_started(journey):
    """Product owner 2026-10-28: "Variance should be shown only for the journey
    for which Delivery has started". The Deal still computes it."""
    from audit_core.uc03_p2_journey360 import deal

    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(
            text("INSERT INTO auditcore.commercial_lines (tenant_id, journey_id, component_key, standard_amount, "
                 "actual_amount, actual_source_kind, source_reference) VALUES (:t, :j, 'insurance_amount', 71809, "
                 "62029, 'EVIDENCE', 'insurance_cover:x')"),
            {"t": journey.tenant_id, "j": journey.journey_id})
    _confirm_inhouse(journey)
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        computed = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
    client = TestClient(app, raise_server_exceptions=False)
    base = f"/p2/v1/tenants/{journey.tenant_id}/journeys/{journey.journey_id}/360"

    def shown_row(body):
        return next(r for g in body["categories"] for r in g["components"] if r["key"] == "insurance_amount")

    assert next(r for g in computed["categories"] for r in g["components"]
                if r["key"] == "insurance_amount")["variance"] is not None
    before = client.get(f"{base}/deal").json()
    assert before["summary"]["deliveryStarted"] is False
    assert shown_row(before)["variance"] is None
    assert all(v is None for v in before["summary"]["variance"].values())
    assert client.get(f"{base}/addons").json()["insurance"]["charges"]["components"][0]["variance"] is None
    add_evidence(journey, di_document_id=uuid4(), document_type_key="gate_pass", process_area="DELIVERY")
    after = client.get(f"{base}/deal").json()
    assert after["summary"]["deliveryStarted"] is True and Decimal(shown_row(after)["variance"]) == -9780
