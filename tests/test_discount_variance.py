"""Discount variance, tallied from the invoice only (product owner, 2026-10-24)."""
from __future__ import annotations

import json
from decimal import Decimal
from uuid import uuid4

import pytest
from conftest import delete_tenant_data
from p2_support import create_p2_journey, database_engine
from sqlalchemy import text

from audit_core.db import set_tenant_context
from audit_core.uc03_discount_variance import (
    OVER,
    UNDER,
    UNKNOWN,
    discount_variance_report,
    discount_variance_rows,
)


def _view(discounts, *, invoice=True, price="1000000", policy="INVOICE", standard="1000000", accessories=None,
          warranty=None):
    charges = [{"key": "ex_showroom_price", "standard": standard, "current": price}]
    if accessories is not None:
        charges.append({"key": "accessories_cost", "standard": None, "current": accessories})
    if warranty is not None:
        charges.append({"key": "additional_warranty_amount", "standard": None, "current": warranty})
    return {
        "summary": {"vehicleInvoiceOnFile": invoice, "billedSource": policy},
        "categories": [{"code": "VEHICLE", "components": charges}],
        "discounts": discounts,
    }


def _d(key, entitled, billed, billed_from="invoice", booking=None, effective=None, eligibility=None, sources=None):
    # The Deal counts a billed figure (``current``) unless it set it aside.
    return {"key": key, "label": key.title(), "entitled": entitled, "billed": billed, "billedFrom": billed_from,
            "booking": booking, "effective": effective, "eligibility": eligibility, "sources": sources or [],
            "current": billed}


def test_a_billed_discount_the_deal_set_aside_is_no_discount_given():
    """2026-11-03 (SHI-SS-261031-004): an invoice discount the NDC does not
    give is set aside by the Deal (``current`` empty); it is no over-grant."""
    aside = {**_d("CASH_DISCOUNT", "0", "30000.60"), "current": None, "flags": ["NOT_ON_STATEMENT"]}
    assert discount_variance_rows(_view([aside])) == []


def test_a_discount_given_above_its_entitlement_is_over():
    rows = discount_variance_rows(_view([_d("CORPORATE", "20000", "35000.00", sources=[
        {"document": "Tax invoice", "documentType": "tax_invoice_tally", "amount": "35000.00"}])]))
    assert rows == [{"key": "CORPORATE", "label": "Corporate", "status": OVER, "entitled": "20000",
                     "invoice": "35000.00", "variance": "15000.00", "givenFrom": "billed",
                     "givenDocument": "Tax invoice",
                     "readings": [{"document": "Tax invoice", "amount": "35000.00"}], "offer": None}]


def test_a_discount_nothing_gives_a_figure_on_is_no_discount():
    # as the EXCESS_DISCOUNT rule reads it (2026-10-31)
    assert discount_variance_rows(_view([_d("CORPORATE", "20000", None, billed_from=None)])) == []


def test_a_discount_given_below_its_entitlement_is_under():
    rows = discount_variance_rows(_view([_d("CASH_DISCOUNT", "25000", "10000")]))
    assert rows[0]["status"] == UNDER and rows[0]["variance"] == "-15000"


def test_within_rupees_100_is_not_a_variance():
    assert discount_variance_rows(_view([_d("CORPORATE", "20000", "20100")])) == []
    assert discount_variance_rows(_view([_d("CORPORATE", "20000", "19900")])) == []
    assert discount_variance_rows(_view([_d("CORPORATE", "20000", "20100.01")]))[0]["status"] == OVER


def test_the_given_figure_is_the_billed_one_only():
    # 2026-10-31: the tab and the EXCESS_DISCOUNT rule read one resolution.
    # 2026-11-03: only what a billing document gives is given (product owner
    # 2026-11-02): the booking docket's offer and the reconciled amount
    # written from it raise no over-grant.
    statement = [{"document": "NDC (Account Statement)", "documentType": "account_statement", "amount": "30000"},
                 {"document": "Booking docket", "documentType": "booking_docket", "amount": "20000"}]
    row = discount_variance_rows(_view([_d("CASH_DISCOUNT", "25000", "30000", billed_from="document",
                                           booking="20000", sources=statement)]))[0]
    assert (row["status"], row["invoice"], row["givenFrom"]) == (OVER, "30000", "billed")
    assert row["givenDocument"] == "NDC (Account Statement)"
    assert discount_variance_rows(_view([_d("CASH_DISCOUNT", "0", None, billed_from=None, booking="20000",
                                            sources=statement[1:])])) == []
    assert discount_variance_rows(_view([_d("CASH_DISCOUNT", "0", None, billed_from=None, effective="5000")])) == []


def test_no_entitlement_on_record_is_an_entitlement_of_zero():
    # The rule's "given with no entitlement on record" (2026-10-31): the
    # reconciliation found none (NOT_ELIGIBLE), so the whole amount is over.
    rows = discount_variance_rows(_view([_d("CORPORATE_PRIVILEGE", None, "30000", billed_from="document",
                                            eligibility="NOT_ELIGIBLE")]))
    assert (rows[0]["status"], rows[0]["entitled"], rows[0]["variance"]) == (OVER, "0", "30000")


def test_a_line_nothing_reconciled_is_entitlement_unknown():
    # 2026-11-06: no reconciliation row at all is no master compared, not zero.
    rows = discount_variance_rows(_view([_d("CORPORATE_PRIVILEGE", None, "30000", billed_from="document")]))
    assert (rows[0]["status"], rows[0]["entitled"], rows[0]["variance"]) == (UNKNOWN, None, None)
    assert rows[0]["reason"] == "no reconciliation against the masters for this line"


def test_an_unknown_entitlement_is_reported_not_taken_as_zero():
    rows = discount_variance_rows(_view([_d("EXCHANGE", None, "10000", eligibility="MASTER_UNMATCHED")]))
    assert rows[0]["status"] == UNKNOWN and rows[0]["variance"] is None
    assert discount_variance_rows(_view([_d("EXCHANGE", None, None, billed_from=None,
                                            eligibility="MASTER_UNMATCHED")])) == []


def test_an_invoice_project_is_tallied_only_once_the_vehicle_invoice_is_read():
    assert discount_variance_rows(_view([_d("CORPORATE", "20000", "40000")], invoice=False)) == []
    assert discount_variance_rows(_view([_d("CORPORATE", "20000", "40000")], price=None)) == []


def test_an_account_statement_project_needs_no_vehicle_invoice():
    # Mahindra Orissa (2026-10-31): no invoice is read into its Deal; the NDC,
    # else the cost sheet standing in for it, is what was given.
    cost_sheet = [{"document": "Cost sheet (no NDC on file)", "documentType": "cost_sheet_in_place_of_ndc",
                   "amount": "45000"}]
    rows = discount_variance_rows(_view([_d("CORPORATE", "20000", "45000", billed_from="document",
                                            sources=cost_sheet)],
                                        invoice=False, price=None, policy="ACCOUNT_STATEMENT"))
    assert rows[0]["status"] == OVER and rows[0]["givenDocument"] == "Cost sheet (no NDC on file)"


def test_no_standard_on_record_is_not_tallied_as_the_rule_skips():
    assert discount_variance_rows(_view([_d("CORPORATE", "20000", "40000")], standard=None,
                                        policy="ACCOUNT_STATEMENT")) == []


def test_the_tab_lists_exactly_the_discounts_the_rule_flags():
    from audit_core.uc03_p2_audit_rules import excess_discount

    lines = [
        _d("CASH_DISCOUNT", "25000", "30000", billed_from="document"),
        _d("CORPORATE", None, None, billed_from=None, booking="13000"),
        _d("EXCHANGE_BONUS", "20000", "20050", billed_from="document"),
        _d("SCRAPPAGE", None, "20000", billed_from="document", eligibility="MASTER_UNMATCHED"),
        _d("MANAGEMENT_REFERRAL", "0", None, billed_from=None),
    ]
    view = _view(lines, invoice=False, price=None, policy="ACCOUNT_STATEMENT")

    class _Facts:
        sheet = view

    outcome = excess_discount(_Facts())
    assert outcome.outcome == "FAIL"
    flagged = {d["key"]: d["extra"] for d in outcome.details["discounts"]}
    over = {r["key"]: r["variance"] for r in discount_variance_rows(view) if r["status"] == OVER}
    # The corporate discount only the booking docket offers is not given
    # (2026-11-03): neither the rule nor the tab raises it.
    assert flagged == over == {"CASH_DISCOUNT": "5000"}


@pytest.fixture
def journey():
    engine = database_engine()
    created = create_p2_journey(engine, prefix="discv")
    try:
        yield created
    finally:
        delete_tenant_data(engine, created.tenant_id)
        engine.dispose()


def test_the_report_carries_category_pc_outlet_customer_and_model(journey):
    rows = [{"key": "CORPORATE", "label": "Corporate", "status": OVER, "entitled": "20000",
             "invoice": "35000", "variance": "15000"}]
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(
            text("INSERT INTO auditcore.p2_journey_runtime (tenant_id, journey_id, current_stage, discount_variance) "
                 "VALUES (:t, :j, 'BOOKING_VERIFY_DOCUMENTS', CAST(:d AS jsonb)) "
                 "ON CONFLICT (tenant_id, journey_id) DO UPDATE SET discount_variance = EXCLUDED.discount_variance"),
            {"d": json.dumps(rows), "t": journey.tenant_id, "j": journey.journey_id},
        )
        report = discount_variance_report(connection, tenant_id=journey.tenant_id)
    assert report["counts"]["over"] == 1 and report["counts"]["journeys"] == 1
    item = report["items"][0]
    assert {"discount", "pc", "outlet", "customer", "model", "variant", "variance"} <= set(item)
    assert item["discountKey"] == "CORPORATE" and Decimal(item["variance"]) == 15000
    assert UNDER and report["toleranceRupees"] == 100
    # For the screen's filters (2026-11-06): the dealership, the outlet and the dates.
    assert {"dealer", "dealerId", "outletId", "bookingDate", "deliveryDate"} <= set(item)
    assert item["dealerId"] and item["outletId"]
    # 23 Nov 2026 ("give filters to have inscope"): the Journey's Deal Type, None while not decided.
    assert item["dealType"] is None
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(
            text("INSERT INTO auditcore.journey_classifications (tenant_id, journey_id, customer_type, deal_type) "
                 "VALUES (:t, :j, 'INDIVIDUAL', 'INSCOPE') ON CONFLICT (tenant_id, journey_id) DO UPDATE SET deal_type = 'INSCOPE'"),
            {"t": journey.tenant_id, "j": journey.journey_id},
        )
        assert discount_variance_report(connection, tenant_id=journey.tenant_id)["items"][0]["dealType"] == "Inscope"


def test_the_report_can_list_only_the_over_grants(journey):
    rows = [{"key": "U1", "label": "Under", "status": UNDER, "entitled": "90000", "invoice": "0", "variance": "-90000"},
            {"key": "CORPORATE", "label": "Corporate", "status": OVER, "entitled": "0", "invoice": "500",
             "variance": "500"}]
    _sql(journey, "INSERT INTO auditcore.p2_journey_runtime (tenant_id, journey_id, current_stage, discount_variance) "
                  "VALUES (:t, :j, 'BOOKING_VERIFY_DOCUMENTS', CAST(:d AS jsonb)) ON CONFLICT (tenant_id, journey_id) "
                  "DO UPDATE SET discount_variance = EXCLUDED.discount_variance", d=json.dumps(rows))
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        over = discount_variance_report(connection, tenant_id=journey.tenant_id, status=OVER)["items"]
    assert [i["discountKey"] for i in over] == ["CORPORATE"]


def _sql(journey, sql, **params):
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        return connection.execute(text(sql), {"t": journey.tenant_id, "j": journey.journey_id, **params})


def _statement_deal_with_excess(journey):
    """A Mahindra Orissa deal: the NDC gives Rs 30,000 cash discount against an
    entitlement of Rs 25,000, and Rs 13,000 corporate nothing reconciled (entitlement
    unknown since 2026-11-06). The
    invoice (withheld from this Project's Deal) says otherwise."""
    _sql(journey, "UPDATE auditcore.projects SET deal_source_policy='ACCOUNT_STATEMENT' WHERE tenant_id=:t")
    _sql(journey, "INSERT INTO auditcore.commercial_lines (tenant_id, journey_id, component_key, standard_amount, "
                  "actual_amount) VALUES (:t, :j, 'ex_showroom_price', 1000000, 1000000)")
    _sql(journey, "INSERT INTO auditcore.discount_applications (tenant_id, journey_id, discount_key, "
                  "standard_eligible_amount, actual_discount_amount, eligibility_result, actual_source_kind) "
                  "VALUES (:t, :j, 'ADDITIONAL_DISCOUNT', 25000, NULL, 'ELIGIBLE', 'EVIDENCE')")
    # The NDC itself, read by the statement sync: a figure stands on the Deal
    # only as a document on file gives it (2026-11-03).
    from test_uc03_account_statement import _ledger, _sync

    document_id, _ = _ledger(journey, [{"particulars_raw": "Ex-Showroom", "debit_amount": 1000000},
                                       {"particulars_raw": "Cash Discount", "credit_amount": 30000},
                                       {"particulars_raw": "Corporate Discount", "credit_amount": 13000}])
    # Its Net Value has both discounts in it: the page proves them (2026-12-02; without a total
    # that does, a discount above its entitlement is excess not confirmed).
    from p2_support import add_extracted_field

    add_extracted_field(journey, di_document_id=document_id, field_key="net_value", value="957000",
                        document_type="customer_ledger")
    _sync(journey)
    _sql(journey, "INSERT INTO auditcore.commercial_line_source_values (tenant_id, journey_id, line_kind, "
                  "component_key, source_document_type, amount, source_document_id) "
                  "VALUES (:t, :j, 'DISCOUNT', 'ADDITIONAL_DISCOUNT', 'tax_invoice_tally', 25000, :doc)", doc=uuid4())
    _sql(journey, "INSERT INTO auditcore.p2_journey_runtime (tenant_id, journey_id, current_stage) "
                  "VALUES (:t, :j, 'BOOKING_VERIFY_DOCUMENTS') ON CONFLICT (tenant_id, journey_id) DO NOTHING")


def test_an_account_statement_deal_shows_every_discount_the_rule_flags(journey):
    from audit_core.uc03_p2_audit_rules import run_p2_audit_rules
    from audit_core.uc03_p2_journey360 import deal
    from audit_core.uc03_p2_price_variance import refresh_price_variance

    _statement_deal_with_excess(journey)
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        view = deal(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
        assert view["summary"]["billedSource"] == "ACCOUNT_STATEMENT"
        outcome = {r.code: r for r in run_p2_audit_rules(
            connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id, stage="BOOKING",
            correlation_id="test", triggering_event="TEST")}["EXCESS_DISCOUNT"]
        refresh_price_variance(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
        report = discount_variance_report(connection, tenant_id=journey.tenant_id)
    assert outcome.outcome == "FAIL"
    flagged = {d["key"]: Decimal(d["extra"]) for d in outcome.details["discounts"]}
    shown = {i["discountKey"]: Decimal(i["variance"]) for i in report["items"] if i["status"] == OVER}
    assert flagged == shown and shown["ADDITIONAL_DISCOUNT"] == 5000
    cash = next(i for i in report["items"] if i["discountKey"] == "ADDITIONAL_DISCOUNT")
    assert cash["invoice"] == "30000.00" and cash["givenDocument"] == "NDC (Account Statement)"


def test_a_cancelled_booking_is_not_reported_and_over_grants_come_first(journey):
    rows = [{"key": f"U{i}", "label": "Under", "status": UNDER, "entitled": "90000", "invoice": "0",
             "variance": "-90000"} for i in range(3)]
    rows.append({"key": "CORPORATE", "label": "Corporate", "status": OVER, "entitled": "0",
                 "invoice": "500", "variance": "500"})
    _sql(journey, "INSERT INTO auditcore.p2_journey_runtime (tenant_id, journey_id, current_stage, discount_variance) "
                  "VALUES (:t, :j, 'BOOKING_VERIFY_DOCUMENTS', CAST(:d AS jsonb)) ON CONFLICT (tenant_id, journey_id) "
                  "DO UPDATE SET discount_variance = EXCLUDED.discount_variance", d=json.dumps(rows))
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        first = discount_variance_report(connection, tenant_id=journey.tenant_id, limit=1)["items"]
    assert [i["status"] for i in first] == [OVER]

    _sql(journey, "INSERT INTO auditcore.journey_stage_states (tenant_id, journey_id, stage_code, business_status) "
                  "VALUES (:t, :j, 'BOOKING', 'BOOKING_CANCELLED') ON CONFLICT (tenant_id, journey_id, stage_code) "
                  "DO UPDATE SET business_status = 'BOOKING_CANCELLED'")
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        assert discount_variance_report(connection, tenant_id=journey.tenant_id)["items"] == []


def test_the_recompute_job_rebuilds_old_rows_only_on_commit(journey):
    from audit_core.uc03_discount_variance_recompute import (
        run_discount_variance_recompute,
    )

    _statement_deal_with_excess(journey)
    stale = [{"key": "ADDITIONAL_DISCOUNT", "label": "Additional", "status": UNDER, "entitled": "25000", "invoice": "0",
              "variance": "-25000"}]
    _sql(journey, "UPDATE auditcore.p2_journey_runtime SET discount_variance=CAST(:d AS jsonb), "
                  "price_variance_fact_version=fact_version WHERE tenant_id=:t AND journey_id=:j", d=json.dumps(stale))

    def cached():
        return _sql(journey, "SELECT discount_variance FROM auditcore.p2_journey_runtime "
                             "WHERE tenant_id=:t AND journey_id=:j").scalar_one()

    def rechecks():
        # Forced, as RULES_RERUN asks: a stage recompute runs no check while the facts stand (2026-11-26).
        return _sql(journey, "SELECT count(*) FROM auditcore.p2_work_queue WHERE tenant_id=:t AND journey_id=:j "
                             "AND work_type='CONTROL_EVALUATE' AND payload->>'force'='true'").scalar_one()

    asked = rechecks()
    dry = run_discount_variance_recompute(journey.engine, "xd-1", [journey.tenant_id])
    assert cached() == stale and rechecks() == asked
    # 2026-11-26: the task follows the list. The booking's excess rows change, so it is
    # named for a recheck by the dry run and its checks are run again on commit.
    counted = dry["tenants"][journey.tenant_id]
    assert dry["commit"] is False and (counted["changed"], counted["recheck"]) == (1, 1)
    assert counted["rechecked"][0]["excessBefore"] == [] and counted["rechecked"][0]["excessAfter"] == [
        ("ADDITIONAL_DISCOUNT", "5000.00")]
    done = run_discount_variance_recompute(journey.engine, "xd-1-commit", [journey.tenant_id])
    # The corporate line has no reconciliation row: entitlement unknown (2026-11-06).
    assert {r["key"]: r["status"] for r in cached()} == {"ADDITIONAL_DISCOUNT": OVER, "CORPORATE_PRIVILEGE": UNKNOWN}
    assert done["commit"] is True and done["tenants"][journey.tenant_id]["recheck"] == 1 and rechecks() >= max(asked, 1)
    # Nothing left to change: a second commit asks for nothing.
    again = run_discount_variance_recompute(journey.engine, "xd-1-commit", [journey.tenant_id])
    assert (again["tenants"][journey.tenant_id]["changed"], again["tenants"][journey.tenant_id]["recheck"]) == (0, 0)


# ---------------------------------------------------------------- 2026-11-06 re-evaluation

def _kit(entitled="50000", billed=None, eligibility="ELIGIBLE_UNCLAIMED"):
    return _d("ACCESSORIES_KIT", entitled, billed, billed_from="document" if billed else None,
              eligibility=eligibility)


def test_a_kit_taken_as_cash_is_cash_above_the_cash_offer_excess():
    """Scorpio Classic: the consumer scheme gives a Rs 50,000 accessories kit and
    no cash; the NDC gives Rs 50,000 cash and charges no accessories. Product
    owner 2026-11-29 ("cash above the cash offer is excess"), replacing
    2026-11-21's "scheme availed": excess, the whole amount, saying why."""
    cash = _d("CASH_DISCOUNT", "0", "50000", billed_from="document", eligibility="NOT_ELIGIBLE")
    [row] = discount_variance_rows(_view([cash, _kit()]))
    assert (row["status"], row["entitled"], row["variance"]) == (OVER, "0", "50000")
    assert row["reason"] == ("cash above the scheme's cash offer of Rs 0; Rs 50,000 of the scheme's Accessories_Kit "
                             "is not charged on the deal, so it was given as money")


def test_accessories_charged_and_taken_off_are_the_kit_in_kind_not_cash():
    """Live 29 Nov 2026, UTK-PP-261023-008: the scheme gives Rs 13,000 cash and
    Rs 5,000 free accessories; the NDC charges accessories Rs 5,565 and takes
    Rs 18,000 off. The customer got the accessories, not Rs 5,000: within, as the
    scheme availed (2026-11-22: "5000 to be adjusted and 112 the amount to be
    paid"). The same Rs 18,000 with no accessories charged is Rs 5,000 excess."""
    from audit_core import uc03_discount_given as dg

    cash = _d("CASH_DISCOUNT", "13000", "17999.72", billed_from="document", eligibility="ELIGIBLE")
    charged = _view([cash, _kit("5000")], accessories="5565")
    assert discount_variance_rows(charged) == []
    [item] = [i for i in dg.assess_view(charged) if i["row"]["key"] == "CASH_DISCOUNT"]
    assert item["status"] == "WITHIN" and item["schemeAvailed"]["cash"] == Decimal(13000)
    assert [(t["key"], t["amount"]) for t in item["schemeAvailed"]["inKind"]] == [("ACCESSORIES_KIT", Decimal("4999.72"))]
    [row] = discount_variance_rows(_view([cash, _kit("5000")]))
    assert (row["status"], row["entitled"], row["variance"]) == (OVER, "13000", "4999.72")
    # Accessories of Rs 3,000 charged: Rs 3,000 of the kit is in kind, the rest is cash.
    [row] = discount_variance_rows(_view([cash, _kit("5000")], accessories="3000"))
    assert (row["status"], row["entitled"], row["variance"]) == (OVER, "16000", "1999.72")
    assert "Rs 2,000 of the scheme's Accessories_Kit is not charged on the deal" in row["reason"]


def test_only_what_is_above_the_cash_and_the_kit_charged_is_over():
    cash = _d("CASH_DISCOUNT", "10000", "80000", billed_from="document", eligibility="ELIGIBLE")
    rows = discount_variance_rows(_view([cash, _kit("50000")], accessories="50000"))
    assert [(r["status"], r["entitled"], r["variance"]) for r in rows] == [(OVER, "60000", "20000")]


def test_the_whole_consumer_package_charged_and_taken_off_is_the_scheme_availed():
    """Thar Roxx AX7L DAT 2WD (Shivnath, 2026-11-21): the September scheme gives
    accessories Rs 50,001 and the 4th-year warranty Rs 19,999, no cash; the NDC
    charges both and takes "SCHEME Rs 70,000" off. Charged and taken off: the
    scheme availed in kind, with a system remark naming both. With neither
    charged it is Rs 70,000 of cash (2026-11-29)."""
    from audit_core import uc03_discount_given as dg
    from audit_core.uc03_system_remarks import scheme_availed_remarks

    cash = _d("CASH_DISCOUNT", "0", "70000", billed_from="document", eligibility="NOT_ELIGIBLE")
    ew = _d("EXT_WARRANTY_4TH_YR", "19999", None, billed_from=None, eligibility="ELIGIBLE_UNCLAIMED")
    discounts = [cash, _kit("50001"), ew]
    view = _view(discounts, accessories="50001", warranty="19999")
    assert discount_variance_rows(view) == []
    [item] = [i for i in dg.assess_view(view) if i["row"]["key"] == "CASH_DISCOUNT"]
    assert item["status"] == "WITHIN" and item["entitled"] == Decimal(70000)
    assert [t["key"] for t in item["schemeAvailed"]["inKind"]] == ["ACCESSORIES_KIT", "EXT_WARRANTY_4TH_YR"]
    [remark] = scheme_availed_remarks(view)
    assert remark["code"] == "CONSUMER_SCHEME_AVAILED" and "₹50,001" in remark["text"] and "₹19,999" in remark["text"]
    assert discount_variance_rows(_view(discounts))[0]["variance"] == "70000" and scheme_availed_remarks(_view(discounts)) == []


def test_every_screen_reads_one_judgment_of_a_discount_line():
    """Product owner 2026-11-29 ("discounts shown at one place but audit summary it
    is not"): the Deal's tag, the Audit Summary's conclusion and the Excess Discount
    list are one judgment. Live that day, on 301 bookings, 51 lines read "More than
    entitled" on the Deal and were not excess on the list."""
    from audit_core import uc03_discount_given as dg
    from audit_core.uc03_masters_alignment import ENTITLEMENT_UNKNOWN_RESULTS
    from audit_core.uc03_p2_audit_summary import CANNOT, EXCEPTION, OK, conclude_benefit

    statement = {"document": "NDC (Account Statement)", "documentType": "account_statement", "amount": "10000",
                 "documentId": "doc-1"}
    consumer = _d("CASH_DISCOUNT", "13000", "18000", billed_from="document", eligibility="ELIGIBLE")
    dealer = {**_d("ADDITIONAL_DISCOUNT", "5000", "7000", billed_from="document", eligibility="ELIGIBLE"),
              "grid": {"tier": "BASE", "tiers": {"BASE": "5000", "WITH_INSURANCE": "7000"}}}
    doubted = {**_d("CORPORATE_PRIVILEGE", "2000", "10000", billed_from="document", eligibility="ELIGIBLE",
                    sources=[statement]), "flags": ["OVER_ENTITLEMENT"]}
    untyped = _d("UNCLASSIFIED_DISCOUNT", None, "9000", eligibility=None)
    aside = {**_d("OTHER_SCHEME", "0", "4000"), "current": None, "flags": ["NOT_ON_STATEMENT", "OVER_ENTITLEMENT"]}
    over = {**_d("EXCHANGE_BONUS", "20000", "35000", billed_from="document", eligibility="ELIGIBLE"),
            "evidenceStatus": "VERIFIED", "scheme": {"code": "X"}}
    view = _view([consumer, _kit("5000"), dealer, doubted, untyped, aside, over], policy="ACCOUNT_STATEMENT",
                 accessories="5565")
    dg.stamp(view, {"doc-1": "NDC (page 1): Net Value printed Rs 9,00,000, its rows add up to Rs 9,10,000"})
    rows = {r["key"]: r for r in view["discounts"]}
    assert {k: r["verdict"]["status"] for k, r in rows.items()} == {
        "CASH_DISCOUNT": "WITHIN", "ACCESSORIES_KIT": "NOT_GIVEN", "ADDITIONAL_DISCOUNT": "OVER_UNLESS_INHOUSE",
        "CORPORATE_PRIVILEGE": "READING_IN_DOUBT", "UNCLASSIFIED_DISCOUNT": "ENTITLEMENT_UNKNOWN",
        "OTHER_SCHEME": "NOT_COUNTED", "EXCHANGE_BONUS": "OVER_ENTITLEMENT"}
    # The Deal's tag: "More than entitled" on the excess line only.
    assert [k for k, r in rows.items() if "OVER_ENTITLEMENT" in r["flags"]] == ["EXCHANGE_BONUS"]
    # The list: the same statuses, the lines within their entitlement left out.
    listed = {r["key"]: r["status"] for r in discount_variance_rows(view)}
    assert listed == {k: r["verdict"]["status"] for k, r in rows.items()
                      if r["verdict"]["status"] not in ("WITHIN", "NOT_GIVEN", "NOT_COUNTED")}
    # The Audit Summary: an exception on the excess line only, the reason of each other line said.
    concluded = {k: conclude_benefit(r, unknown_results=ENTITLEMENT_UNKNOWN_RESULTS) for k, r in rows.items()}
    assert {k: c["conclusion"] for k, c in concluded.items() if c["conclusion"] in (EXCEPTION, OK, CANNOT)} == {
        "CASH_DISCOUNT": OK, "ADDITIONAL_DISCOUNT": CANNOT, "CORPORATE_PRIVILEGE": CANNOT,
        "UNCLASSIFIED_DISCOUNT": CANNOT, "EXCHANGE_BONUS": EXCEPTION}
    assert "charged on the deal and taken off" in concluded["CASH_DISCOUNT"]["reason"]
    assert "does not add up" in concluded["CORPORATE_PRIVILEGE"]["reason"]
    # No standard price on the Deal (the model is not identified): nothing is judged, anywhere.
    blind = _view([dict(over, flags=["OVER_ENTITLEMENT"])], standard=None)
    dg.stamp(blind)
    assert blind["discounts"][0]["verdict"]["status"] == "NOT_JUDGED" and blind["discounts"][0]["flags"] == []
    assert discount_variance_rows(blind) == []
    assert conclude_benefit(blind["discounts"][0], unknown_results=ENTITLEMENT_UNKNOWN_RESULTS)["conclusion"] == CANNOT


def test_a_kit_an_accessories_invoice_uses_is_not_given_as_cash():
    cash = _d("CASH_DISCOUNT", "0", "50000", billed_from="document", eligibility="NOT_ELIGIBLE")
    rows = discount_variance_rows(_view([cash, _kit("50000", billed="50000", eligibility="ELIGIBLE")]))
    assert [(r["key"], r["status"], r["variance"]) for r in rows] == [("CASH_DISCOUNT", OVER, "50000")]


def test_lines_with_no_master_to_compare_with_are_entitlement_unknown():
    other = _d("OTHER_SCHEME", "0", "29000", billed_from="document", eligibility="NOT_ELIGIBLE")
    untyped = _d("UNCLASSIFIED_DISCOUNT", None, "61399.18", eligibility=None)
    exchange = {**_d("EXCHANGE_BONUS", "0", "10000", billed_from="document", eligibility="NOT_ELIGIBLE"),
                "evidenceStatus": "MISSING", "proof": {"onFile": False}}
    rows = discount_variance_rows(_view([other, untyped, exchange]))
    assert {r["key"]: r["status"] for r in rows} == {"OTHER_SCHEME": UNKNOWN, "UNCLASSIFIED_DISCOUNT": UNKNOWN,
                                                    "EXCHANGE_BONUS": UNKNOWN}
    assert all(r["reason"] for r in rows)
    # With a scheme behind it, "Other scheme" is judged as any line; a proven
    # exchange the reconciliation found none for is still an over-grant.
    other_scheme = {**other, "entitled": "20000", "scheme": {"code": "S"}}
    proven = {**exchange, "evidenceStatus": "VERIFIED", "proof": {"onFile": True}}
    rows = discount_variance_rows(_view([other_scheme, proven]))
    assert {r["key"]: r["status"] for r in rows} == {"OTHER_SCHEME": OVER, "EXCHANGE_BONUS": OVER}


def test_an_eligible_benefit_the_reconciliation_saw_unclaimed_keeps_the_masters_amount():
    """SHI-SS-261031-008: the NDC's Rs 20,000 is the scrappage bonus the
    ledger's credit note names; the reconciliation saw it unclaimed (no
    standard, the scheme's Rs 20,000 kept as potential), so it read as Rs 0."""
    scrappage = {**_d("SCRAPPAGE_BONUS_DEALER", None, "20000", billed_from="document",
                      eligibility="ELIGIBLE_UNCLAIMED"), "potential": "20000", "evidenceStatus": "VERIFIED",
                 "scheme": {"code": "MAH_SCRAPPAGE"}}
    assert discount_variance_rows(_view([scrappage])) == []
    unproven = {**scrappage, "evidenceStatus": "PENDING", "proof": {"onFile": False}}
    assert discount_variance_rows(_view([unproven]))[0]["status"] == UNKNOWN
    dealer = {**_d("ADDITIONAL_DISCOUNT", "0", "7000", billed_from="document", eligibility="ELIGIBLE_UNCLAIMED"),
              "potential": "5000"}
    row = discount_variance_rows(_view([dealer]))[0]
    assert (row["status"], row["entitled"], row["variance"]) == (OVER, "5000", "2000")


def test_the_statement_is_named_first_as_the_source_of_a_figure():
    paired = [{"document": "Customer ledger (Tally)", "documentType": "customer_ledger_tally", "amount": "20000"},
              {"document": "NDC (Account Statement)", "documentType": "account_statement", "amount": "20000",
               "checks": True}]
    row = discount_variance_rows(_view([_d("CORPORATE_PRIVILEGE", "0", "20000", billed_from="document",
                                           eligibility="NOT_ELIGIBLE", sources=paired)]))[0]
    assert row["givenDocument"] == "NDC (Account Statement)"
    named = [{"document": "Customer Invoice (DMS)", "documentType": "customer_invoice_dms", "amount": "17999.72"},
             {"document": "Cost sheet (no NDC on file)", "documentType": "cost_sheet_in_place_of_ndc",
              "amount": "24999.72", "checks": True}]
    row = discount_variance_rows(_view([{**_d("CORPORATE_PRIVILEGE", "0", "17999.72", eligibility="NOT_ELIGIBLE",
                                              sources=named), "fromStatement": True}]))[0]
    assert row["givenDocument"] == "Cost sheet (no NDC on file)"


def test_a_dealer_discount_within_a_higher_grid_tier_is_over_only_if_not_inhouse():
    """Product owner 2026-11-14 ("seems all excess discount findings are wrong
    reads"): UTK-SU-261020-005 gave "Other Discount (if any) DLR" Rs 7,000 on a
    MAXX HD judged at the base tier (Rs 5,000; with insurance Rs 7,000). It is
    over only if the insurance was not in-house: listed apart, not excess."""
    from audit_core.uc03_discount_variance import IF_NOT_INHOUSE

    grid = {"tier": "BASE", "tiers": {"BASE": "5000.00", "WITH_INSURANCE": "7000.00", "WITH_EW_INSURANCE": "7000.00"}}
    dealer = {**_d("ADDITIONAL_DISCOUNT", "5000", "7000", billed_from="document", eligibility="ELIGIBLE"),
              "grid": grid}
    row = discount_variance_rows(_view([dealer]))[0]
    assert (row["status"], row["entitled"], row["variance"], row["ifInhouse"]) == (
        IF_NOT_INHOUSE, "5000", "2000", "7000.00")
    assert "insurance was in-house" in row["reason"]
    # Within the with-EW tier only: in-house insurance and EW.
    ew = {**dealer, "grid": {"tier": "BASE", "tiers": {"BASE": "5000", "WITH_INSURANCE": "5000",
                                                       "WITH_EW_INSURANCE": "7000"}}}
    assert "extended warranty" in discount_variance_rows(_view([ew]))[0]["reason"]
    # Above every tier: excess, as before.
    above = {**dealer, "billed": "10000", "current": "10000"}
    assert discount_variance_rows(_view([above]))[0]["status"] == OVER
    # Judged at the top tier already, or a grid line with no tiers: excess.
    top = {**dealer, "grid": {**grid, "tier": "WITH_EW_INSURANCE"}, "entitled": "7000", "billed": "9000",
           "current": "9000"}
    assert discount_variance_rows(_view([top]))[0]["status"] == OVER
    flat = {k: v for k, v in dealer.items() if k != "grid"}
    assert discount_variance_rows(_view([flat]))[0]["status"] == OVER
    # Only the dealer discount reads the grid.
    cash = {**_d("CASH_DISCOUNT", "5000", "7000"), "grid": grid}
    assert discount_variance_rows(_view([cash]))[0]["status"] == OVER


def test_a_dealer_discount_above_the_base_tier_is_excess_once_the_documents_show_own_insurance():
    """Product owner 2026-11-26 ("excess discount given Rs 2000, not in the excess
    discount list"): UTK-SR-261030-001 gave "Other Discount" Rs 7,000 on a MAXX
    City judged at the base tier (Rs 5,000; with insurance Rs 7,000). Its NDC
    charges Rs 0 insurance and the policy is an outside agent's: nothing is left
    to depend on, so the Rs 2,000 is excess, with why."""
    from audit_core.uc03_discount_variance import IF_NOT_INHOUSE

    tiers = {"BASE": "5000.00", "WITH_INSURANCE": "7000.00", "WITH_EW_INSURANCE": "7000.00"}
    why = "The policy does not carry the dealer's MISP / Agent code and the NDC charges no insurance premium."
    dealer = {**_d("ADDITIONAL_DISCOUNT", "5000", "7000", billed_from="document", eligibility="ELIGIBLE"),
              "grid": {"tier": "BASE", "tiers": tiers, "insuranceNotInhouse": why}}
    row = discount_variance_rows(_view([dealer]))[0]
    assert (row["status"], row["entitled"], row["variance"]) == (OVER, "5000", "2000")
    assert row["reason"] == f"the insurance was not in-house: {why}" and "ifInhouse" not in row
    # Still in question (the documents do not show it): listed apart, as before.
    open_ = {**dealer, "grid": {"tier": "BASE", "tiers": tiers}}
    assert discount_variance_rows(_view([open_]))[0]["status"] == IF_NOT_INHOUSE
    # Judged with in-house insurance already: the EW tier still depends on the EW.
    with_insurance = {**dealer, "entitled": "5000", "grid": {
        "tier": "WITH_INSURANCE", "tiers": {"BASE": "3000", "WITH_INSURANCE": "5000", "WITH_EW_INSURANCE": "7000"},
        "insuranceNotInhouse": why}}
    assert discount_variance_rows(_view([with_insurance]))[0]["status"] == IF_NOT_INHOUSE
    # An excess with no such grid note carries no reason, as before.
    plain = discount_variance_rows(_view([{k: v for k, v in dealer.items() if k != "grid"}]))[0]
    assert plain["status"] == OVER and "reason" not in plain


def test_the_deal_marks_a_base_tier_dealer_discount_whose_insurance_the_documents_show_is_own(monkeypatch):
    """2026-11-26: the documents settle it, the PC's Self alone does not (that
    was the misreading the "depends" list was made for on 2026-11-14)."""
    from uuid import uuid4

    import audit_core.uc03_insurance_source as source
    from audit_core.uc03_p2_journey360 import _settle_grid_tier

    def rows(tier="BASE", billed="7000.00"):
        return [{"key": "ADDITIONAL_DISCOUNT", "billed": billed, "grid": {"tier": tier, "tiers": {"BASE": "5000.00"}}},
                {"key": "CASH_DISCOUNT", "billed": "28000.00"}]

    def settle(insurance, discount_rows):
        _settle_grid_tier(None, tenant_id="t", journey_id=uuid4(), discount_rows=discount_rows, insurance=insurance)
        return discount_rows[0]["grid"].get("insuranceNotInhouse")

    own = {"source": "SELF", "basis": "The NDC charges no insurance premium."}
    asked: list[int] = []
    monkeypatch.setattr(source, "document_verdict", lambda *a, **k: asked.append(1) or own)
    # Decided by the documents: the Deal's own decision is the verdict, nothing is read again.
    assert settle({"source": "SELF", "decidedBy": "DOCUMENT", "basis": "The NDC's insurance row says OWN."},
                  rows()) == "The NDC's insurance row says OWN."
    assert settle({"source": "INHOUSE", "decidedBy": "DOCUMENT", "basis": "The NDC charges the premium."}, rows()) is None
    assert asked == []
    # The PC confirmed Self: only what the documents show settles it.
    assert settle({"source": "SELF", "decidedBy": "PC", "basis": None}, rows()) == own["basis"]
    monkeypatch.setattr(source, "document_verdict", lambda *a, **k: {"source": "INHOUSE", "basis": "MISP code."})
    assert settle({"source": "SELF", "decidedBy": "PC", "basis": None}, rows()) is None
    monkeypatch.setattr(source, "document_verdict", lambda *a, **k: None)
    assert settle({"source": "SELF", "decidedBy": "PC", "basis": None}, rows()) is None
    # Not asked of the PC yet, another tier, or no figure given: left as it is.
    monkeypatch.setattr(source, "document_verdict", lambda *a, **k: own)
    assert settle({"source": "SELF", "decidedBy": "UNCONFIRMED", "basis": "asked"}, rows()) is None
    assert settle({"source": "SELF", "decidedBy": "PC", "basis": None}, rows(tier="WITH_INSURANCE")) is None
    assert settle({"source": "SELF", "decidedBy": "PC", "basis": None}, rows(billed=None)) is None


def test_the_ndc_decides_and_the_tally_figure_is_shown_beside_it():
    """Product owner 2026-11-15: "NDC should be the source for all
    comparisons, Tally and DMS invoice should be read but no addition or
    additional line to be picked from them". UTK-SB-261114-012: the NDC's
    Rs 71,000 is judged; the Tally ledger's Rs 7,000 is shown on the row."""
    sources = [{"document": "NDC (Account Statement)", "documentType": "account_statement", "amount": "71000"},
               {"document": "Customer ledger (Tally)", "documentType": "customer_ledger_tally", "amount": "7000"}]
    grid = {"tier": "WITH_INSURANCE", "tiers": {"BASE": "5000", "WITH_INSURANCE": "7000", "WITH_EW_INSURANCE": "10000"}}
    dealer = {**_d("ADDITIONAL_DISCOUNT", "7000", "71000", billed_from="document", eligibility="ELIGIBLE",
                   sources=sources), "grid": grid}
    row = discount_variance_rows(_view([dealer]))[0]
    assert (row["status"], row["ledger"], row["variance"]) == (OVER, "7000", "64000")
    # The row says what each document read and what the master offers.
    assert row["readings"] == [{"document": "NDC (Account Statement)", "amount": "71000"},
                               {"document": "Customer ledger (Tally)", "amount": "7000"}]
    assert row["offer"]["source"] == "Dealer discount grid" and row["offer"]["tiers"]["WITH_EW_INSURANCE"] == "10000"


def test_a_discount_read_from_an_ndc_that_does_not_add_up_is_listed_apart_not_excess():
    """Product owner 2026-11-17 ("why the excess discount tab is still showing weird
    numbers"): UTK-SA-261027-004's NDC "Other Discount" read Rs 71,000 against a grid of
    0-5,000, on an NDC whose rows do not give its printed totals. Until the reading is
    corrected it is listed apart with why, never as excess."""
    from audit_core import uc03_discount_given as dg

    ndc = {"document": "NDC (Account Statement)", "documentType": "account_statement", "amount": "71000.00",
           "documentId": "doc-1"}
    row = _d("ADDITIONAL_DISCOUNT", "0", "71000.00", billed_from="statement", eligibility="ELIGIBLE", sources=[ndc])
    doubt = {"doc-1": "NDC (page 3): Net Value printed Rs 12,10,000, its rows add up to Rs 11,46,000"}
    [item] = discount_variance_rows(_view([row], policy="ACCOUNT_STATEMENT"), doubt)
    assert item["status"] == dg.READING_IN_DOUBT and item["variance"] == "71000.00"
    assert item["reason"].startswith("the NDC does not add up: NDC (page 3)")
    # the same figure on an NDC that adds up is excess, as before
    [item] = discount_variance_rows(_view([row], policy="ACCOUNT_STATEMENT"), {})
    assert item["status"] == OVER
    # a second copy that adds up and gives the same figure: the reading stands
    other = {**ndc, "documentId": "doc-2"}
    both = _d("ADDITIONAL_DISCOUNT", "0", "71000.00", billed_from="statement", eligibility="ELIGIBLE",
              sources=[ndc, other])
    [item] = discount_variance_rows(_view([both], policy="ACCOUNT_STATEMENT"), doubt)
    assert item["status"] == OVER


def test_the_rule_does_not_pass_a_discount_it_could_not_judge():
    """Figures check on #858: with the only discount in doubt the rule said "given within
    the entitlement of Rs 82,000" -- it was not judged. It says so instead."""
    from audit_core.uc03_p2_audit_rules import excess_discount

    ndc = {"document": "NDC (Account Statement)", "documentType": "account_statement", "amount": "82000.00",
           "documentId": "doc-1"}
    view = _view([_d("CASH_DISCOUNT", "27000", "82000.00", billed_from="statement", eligibility="ELIGIBLE",
                     sources=[ndc])], invoice=False, price=None, policy="ACCOUNT_STATEMENT")

    class _Facts:
        def __init__(self) -> None:
            self.sheet = view
            self.ndc_in_doubt = {"doc-1": "NDC (page 2): Net Value printed Rs 10,00,000, its rows add up to Rs 9,45,000"}

    outcome = excess_discount(_Facts())
    assert outcome.outcome == "SKIPPED" and "Not judged yet" in outcome.reason and "page 2" in outcome.reason


def test_a_second_document_giving_the_same_figure_confirms_a_reading_in_doubt():
    """Product owner 2026-12-01: "read and compare, if you are able to sync, it becomes
    stronger case"; "we should be able to arrive at excess discounts given.. that is bottom
    line". A discount above its entitlement on an NDC that does not add up is judged when the
    invoice, the Tally ledger or a credit note gives the same figure; another figure, the
    booking form's offer or a second name of the NDC itself confirms nothing."""
    from audit_core import uc03_discount_given as dg

    doubt = {"doc-1": "NDC (page 3): Net Value printed Rs 12,10,000, its rows add up to Rs 11,46,000"}
    ndc = {"document": "NDC (Account Statement)", "documentType": "account_statement", "amount": "25000.00",
           "documentId": "doc-1"}

    def judged(*others: dict) -> dict:
        row = _d("ADDITIONAL_DISCOUNT", "5000", "25000.00", billed_from="statement", eligibility="ELIGIBLE",
                 sources=[ndc, *others])
        [item] = discount_variance_rows(_view([row], policy="ACCOUNT_STATEMENT"), doubt)
        return item

    assert judged()["status"] == dg.READING_IN_DOUBT
    invoice = {"document": "Vehicle invoice", "documentType": "vehicle_invoice", "documentId": "inv-1"}
    assert judged({**invoice, "amount": "25000.40"})["status"] == OVER
    # the invoice prints the discount before GST as the NDC gives it
    assert judged({**invoice, "amount": "32000.00", "printedBeforeGst": "25000.00"})["status"] == OVER
    assert judged({"document": "Customer ledger (Tally)", "documentType": "customer_ledger_tally",
                   "amount": "25000", "documentId": "led-1"})["status"] == OVER
    # ADI-RD-261116-040: the invoice gives another figure -- still in doubt
    assert judged({**invoice, "amount": "7000.00"})["status"] == dg.READING_IN_DOUBT
    assert judged({"document": "Booking form", "documentType": "booking_form", "amount": "25000",
                   "documentId": "bk-1"})["status"] == dg.READING_IN_DOUBT
    assert judged({"document": "NDC", "documentType": "customer_ledger", "amount": "25000",
                   "documentId": "doc-1"})["status"] == dg.READING_IN_DOUBT
    # the judgment says what confirmed it
    row = _d("ADDITIONAL_DISCOUNT", "5000", "25000.00", billed_from="statement", eligibility="ELIGIBLE",
             sources=[ndc, {**invoice, "amount": "25000.00"}])
    [item] = dg.assess([row], doubt)
    assert item["status"] == dg.OVER and item["confirmedBy"] == "the Vehicle invoice gives the same figure"
    assert dg.verdict_of(item)["confirmedBy"] == item["confirmedBy"]
    # ... on every screen, beside the line
    assert dg.verdict_of(item)["reason"] == "the NDC does not add up, but the Vehicle invoice gives the same figure"


def test_an_invoice_whose_discounts_add_up_to_the_ndcs_confirms_every_line_of_it():
    """UTK-RM-261030-007's shape: the NDC's Scheme Rs 18,000 and Other Rs 7,000, the invoice one
    discount of Rs 25,000 set aside as not the NDC's own. One discount split differently on the
    two documents: the readings agree."""
    from audit_core import uc03_discount_given as dg

    doubt = {"doc-1": "NDC (page 2): Net Value printed Rs 10,02,765, its rows add up to Rs 10,07,905"}

    def ndc(amount: str) -> dict:
        return {"document": "NDC (Account Statement)", "documentType": "account_statement", "amount": amount,
                "documentId": "doc-1"}

    def rows(invoiced: str) -> list[dict]:
        scheme = _d("CASH_DISCOUNT", "18000", "18000", billed_from="statement", eligibility="ELIGIBLE",
                    sources=[ndc("18000")])
        dealer = _d("ADDITIONAL_DISCOUNT", "5000", "7000", billed_from="statement", eligibility="ELIGIBLE",
                    sources=[ndc("7000")])
        aside = {**_d("UNCLASSIFIED_DISCOUNT", None, invoiced, eligibility=None), "current": None,
                 "flags": ["INVOICES_DISAGREE"],
                 "sources": [{"document": "Vehicle invoice", "documentType": "vehicle_invoice", "amount": invoiced,
                              "documentId": "inv-1"}]}
        return [scheme, dealer, aside]

    assert dg.total_confirmed_by(rows("25000.00")) == "Vehicle invoice"
    by_key = {i["row"]["key"]: i for i in dg.assess(rows("25000.00"), doubt)}
    assert by_key["ADDITIONAL_DISCOUNT"]["status"] == dg.OVER
    assert by_key["ADDITIONAL_DISCOUNT"]["variance"] == Decimal(2000)
    assert by_key["ADDITIONAL_DISCOUNT"]["confirmedBy"] == "the discounts on the Vehicle invoice add up to the NDC's"
    # another total confirms nothing
    assert dg.total_confirmed_by(rows("20000.00")) is None
    by_key = {i["row"]["key"]: i for i in dg.assess(rows("20000.00"), doubt)}
    assert by_key["ADDITIONAL_DISCOUNT"]["status"] == dg.READING_IN_DOUBT
    # two invoices are never added together to make the NDC's total
    two = rows("12500.00")
    two.append({**two[-1], "key": "OTHER_SCHEME",
                "sources": [{**two[-1]["sources"][0], "documentId": "inv-2"}]})
    assert dg.total_confirmed_by(two) is None


def test_two_ndc_pages_giving_a_line_different_amounts_put_it_in_doubt():
    """Product owner 2026-12-01 ("read and compare"). UTK-SU-261020-006, both pages looked at: the
    Vehicle Account Statement gives Other Discount Rs 7,000, the Final Vehicle Accounts Statement
    was read Rs 9,000 and still adds up. Which is right is a question for the paper: the line is
    listed apart with both amounts, unless a second document gives the figure in use."""
    from audit_core import uc03_discount_given as dg
    from audit_core.uc03_p2_audit_rules import excess_discount

    ndc = {"document": "NDC (Account Statement)", "documentType": "account_statement", "amount": "9000.00",
           "documentId": "doc-1"}
    apart = {"doc-1:ADDITIONAL_DISCOUNT": "Rs 9,000 on the page in use, Rs 7,000 on another"}

    def row(*others: dict) -> dict:
        return _d("ADDITIONAL_DISCOUNT", "5000", "9000.00", billed_from="statement", eligibility="ELIGIBLE",
                  sources=[ndc, *others])

    [item] = dg.assess([row()], apart)
    assert item["status"] == dg.READING_IN_DOUBT
    assert item["reason"] == ("the NDC's pages give different amounts: Rs 9,000 on the page in use, "
                              "Rs 7,000 on another")
    # another line of the same page, or the same line of another booking's page, is untouched
    [item] = dg.assess([row()], {"doc-1:CASH_DISCOUNT": "..."})
    assert item["status"] == dg.OVER
    [item] = dg.assess([row()], {"doc-9:ADDITIONAL_DISCOUNT": "..."})
    assert item["status"] == dg.OVER
    # the invoice gives the figure in use: judged, and the reason says so
    invoice = {"document": "Vehicle invoice", "documentType": "vehicle_invoice", "documentId": "inv-1",
               "amount": "9000.00"}
    [item] = dg.assess([row(invoice)], apart)
    assert item["status"] == dg.OVER
    assert item["reason"] == "the NDC's pages give different amounts, but the Vehicle invoice gives the same figure"
    # within its entitlement nothing is in question
    within = _d("ADDITIONAL_DISCOUNT", "9000", "9000.00", billed_from="statement", eligibility="ELIGIBLE",
                sources=[ndc])
    [item] = dg.assess([within], apart)
    assert item["status"] == dg.WITHIN

    class _Facts:
        def __init__(self) -> None:
            self.sheet = _view([row()], invoice=False, price=None, policy="ACCOUNT_STATEMENT")
            self.ndc_in_doubt = apart

    outcome = excess_discount(_Facts())
    assert outcome.outcome == "SKIPPED" and "the NDC's pages give different amounts" in outcome.reason


def test_the_pages_that_disagree_on_a_discount_are_read_from_the_copies() -> None:
    from datetime import UTC, datetime, timedelta

    from audit_core import uc03_account_statement as statement

    now = datetime(2026, 12, 1, tzinfo=UTC)
    rows = [{"particulars_raw": "Vehicle cost", "debit_amount": 891000},
            {"particulars_raw": "Scheme Discount", "credit_amount": 13000}]

    def doc(name: str, other: int, minutes: int) -> tuple[dict, list[dict]]:
        return ({"documentId": name, "evidenceId": name, "linkedAtUtc": now + timedelta(minutes=minutes), "fields": {}},
                [*rows, {"particulars_raw": "Other Discount (if any)", "credit_amount": other}])

    _, copies = statement.combine_statements([doc("final", 9000, 30), doc("first", 7000, 0)])
    assert statement.pages_disagreeing(copies) == {
        "final:ADDITIONAL_DISCOUNT": "Rs 9,000 on the page in use, Rs 7,000 on another"}
    # pages that agree, and a line only one page gives, are no disagreement
    _, copies = statement.combine_statements([doc("final", 7000, 30), doc("first", 7000, 0)])
    assert statement.pages_disagreeing(copies) == {}
    _, copies = statement.combine_statements([doc("final", 7000, 30), ({**doc("first", 0, 0)[0]}, rows)])
    assert statement.pages_disagreeing(copies) == {}


def test_a_line_a_printed_total_of_the_page_proves_is_judged_though_the_page_does_not_add_up():
    """Product owner 2026-12-02: the cash discount counted with the money received is proven by the
    Total Receipt, whatever a misread charge does to the Net Value. Another line of the page is not."""
    from audit_core import uc03_discount_given as dg

    doubt = {"doc-1": "NDC (page 3): Net Value printed Rs 26,68,137, its rows add up to Rs 26,68,218",
             "doc-1:proven": "ADDITIONAL_DISCOUNT"}

    def row(key: str) -> dict:
        return _d(key, "5000", "9000.00", billed_from="statement", eligibility="ELIGIBLE",
                  sources=[{"document": "NDC (Account Statement)", "documentType": "account_statement",
                            "amount": "9000.00", "documentId": "doc-1"}])

    [item] = dg.assess([row("ADDITIONAL_DISCOUNT")], doubt)
    assert item["status"] == dg.OVER and item["variance"] == Decimal(4000)
    [item] = dg.assess([row("CASH_DISCOUNT")], doubt)
    assert item["status"] == dg.READING_IN_DOUBT
    [item] = dg.assess([row("ADDITIONAL_DISCOUNT")], {"doc-1": doubt["doc-1"]})
    assert item["status"] == dg.READING_IN_DOUBT


def test_an_excess_line_no_total_of_its_page_proves_is_excess_not_confirmed():
    """Product owner 2026-12-02: "put excess discount which is not confirmed with a added tag not
    confirmed.. but pls show". The page's charges add up; no total it prints has the discount in
    it. The line is shown as excess not confirmed with why -- unless a second document gives the
    same figure, or the line is within its entitlement."""
    from audit_core import uc03_discount_given as dg

    why = "NDC (page 23): no total the page prints adds up with this discount in it"
    proofs = {"doc-1:unproven": why}
    ndc = {"document": "NDC (Account Statement)", "documentType": "account_statement", "amount": "9000.00",
           "documentId": "doc-1"}

    def row(given: str = "5000", *others: dict) -> dict:
        return _d("ADDITIONAL_DISCOUNT", given, "9000.00", billed_from="statement", eligibility="ELIGIBLE",
                  sources=[ndc, *others])

    [item] = dg.assess([row()], proofs)
    assert item["status"] == dg.READING_IN_DOUBT and item["variance"] == Decimal(4000) and item["reason"] == why
    # a total of the page proves this line: judged
    [item] = dg.assess([row()], {**proofs, "doc-1:proven": "ADDITIONAL_DISCOUNT"})
    assert item["status"] == dg.OVER
    # the invoice gives the same figure: judged, and it says so
    invoice = {"document": "Vehicle invoice", "documentType": "vehicle_invoice", "documentId": "inv-1",
               "amount": "9000.00"}
    [item] = dg.assess([row("5000", invoice)], proofs)
    assert item["status"] == dg.OVER
    assert item["reason"] == "no total of the NDC proves it, but the Vehicle invoice gives the same figure"
    # within its entitlement nothing is in question
    [item] = dg.assess([row("9000")], proofs)
    assert item["status"] == dg.WITHIN
