"""The NDC's and the cost sheet's rows add up to the totals they print
(product owner 2026-11-05). Real Postgres for the task."""
from __future__ import annotations

import json
from decimal import Decimal as D
from uuid import uuid4

import pytest
from conftest import delete_tenant_data
from p2_support import (
    add_evidence,
    add_extracted_field,
    add_page,
    create_p2_journey,
    database_engine,
)
from sqlalchemy import text

from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import read_statement
from audit_core.uc03_statement_totals import (
    TASK_TYPE,
    cost_sheet_differences,
    describe,
    discounts_after_net_value,
    statement_differences,
    sync_statement_totals,
)

# Utkal's Vehicle Account Statement (UTK-RM-261104-002's figures).
UTKAL = [
    {"particulars_raw": "Vehicle cost", "debit_amount": "852000"},
    {"particulars_raw": "Registration", "debit_amount": "3685"},
    {"particulars_raw": "Permit", "debit_amount": "6500"},
    {"particulars_raw": "Accessories", "debit_amount": "5140"},
    {"particulars_raw": "RSA", "debit_amount": "940"},
    {"particulars_raw": "Finance D/O KJR/2627/133", "credit_amount": "741090"},
    {"particulars_raw": "MR No KRM/2627/3592", "credit_amount": "11000"},
    {"particulars_raw": "MR No KRM/2627/3677", "credit_amount": "100000"},
    {"particulars_raw": "Scheme Discount", "credit_amount": "13000"},
    {"particulars_raw": "Other Discount (if any)", "credit_amount": "7000"},
]
UTKAL_PRINTED = {"total_cost": "868265", "total_receipts": "872090"}


def _fields(rows, **printed):
    return {"line_items": json.dumps(rows), **printed}


def test_a_statement_whose_rows_give_its_totals_adds_up():
    assert statement_differences(_fields(UTKAL, **UTKAL_PRINTED)) == []


def test_a_row_misread_or_read_twice_is_found_against_each_total():
    misread = [dict(r) for r in UTKAL]
    misread[0]["debit_amount"] = "825000"  # a digit swapped
    [cost] = statement_differences(_fields(misread, **UTKAL_PRINTED))
    assert (cost["total"], cost["printed"], cost["rows"], cost["difference"]) == (
        "Total Cost", D(868265), D(841265), D(27000))
    # A receipt read twice: Total Receipts no longer adds up (shown against the nearest way the
    # rows add up: the receipts with the discounts, Rs 9,52,090).
    twice = [*UTKAL, {"particulars_raw": "MR No KRM/2627/3677", "credit_amount": "100000"}]
    found = statement_differences(_fields(twice, **UTKAL_PRINTED))
    assert [(d["total"], d["rows"]) for d in found] == [("Total Receipts", D(952090))]


def test_a_row_the_reader_takes_into_no_line_is_tried_in_and_out_of_the_total():
    """2026-11-17: the check asks whether the page was read right, not whether
    every label is known. Aditya's "IF ANY OTHERS" row with a word the mapping
    does not know is a charge the dealer's Net Value may count."""
    aditya = [
        {"particulars_raw": "EX-SHOW ROOM PRICE OF VEHICLE", "debit_amount": "1399000"},
        {"particulars_raw": "TCS ON INVOICE", "debit_amount": "13990"},
        {"particulars_raw": "REGISTRATION COST", "debit_amount": "142140"},
        {"particulars_raw": "IF ANY OTHERS UNDER BODY PROTECTION CHOICE", "debit_amount": "10000"},
        {"particulars_raw": "BOOKING AMOUNT", "credit_amount": "21000"},
        {"particulars_raw": "FINANCER AMOUNT", "credit_amount": "1544130"},
    ]
    read = read_statement(aditya)
    assert [u["label"] for u in read.unmapped] == ["IF ANY OTHERS UNDER BODY PROTECTION CHOICE"]
    assert read.left_out == [("DR", D(10000))]
    # the dealer counted it ...
    assert statement_differences(_fields(aditya, net_value="1565130", total_receipts="1565130")) == []
    # ... or did not: both are the rows read giving the printed total
    assert statement_differences(_fields(aditya, net_value="1555130", total_receipts="1565130")) == []
    # a total neither way gives is still found
    [net] = statement_differences(_fields(aditya, net_value="1560130", total_receipts="1565130"))
    assert (net["total"], net["printed"]) == ("Net Value", D(1560130))


def test_an_unnamed_credit_is_tried_as_a_deduction_and_as_money_received():
    rows = [
        {"particulars_raw": "EX-SHOW ROOM PRICE OF VEHICLE", "debit_amount": "849001"},
        {"particulars_raw": "CONSUMER OFFER (IF APPLICABLE)", "credit_amount": "45000"},
        {"particulars_raw": "EXCHANGED VEHICLE (Welcome Bonus)", "credit_amount": "15000"},
        {"particulars_raw": "REGISTRATION COST", "debit_amount": "11373"},
        {"particulars_raw": "BOOKING AMOUNT", "credit_amount": "21000"},
        {"particulars_raw": "FINANCER AMOUNT", "credit_amount": "779374"},
    ]
    assert read_statement(rows).left_out == [("CR", D(15000))]
    # off the net value, as the dealer wrote it (849001 - 45000 - 15000 + 11373)
    assert statement_differences(_fields(rows, net_value="800374", total_receipts="800374")) == []
    # or counted with the receipts, as a form's right-hand column does
    assert statement_differences(_fields(rows, net_value="800374", total_receipts="815374")) == []


def test_many_unnamed_rows_are_not_tried():
    rows = [dict(r) for r in UTKAL] + [
        {"particulars_raw": f"Word {n} nobody knows", "debit_amount": str(1000 * n)} for n in range(1, 5)]
    printed = {"total_cost": str(868265 + 1000 + 2000), "total_receipts": "872090"}
    [cost] = statement_differences(_fields(rows, **printed))
    assert cost["total"] == "Total Cost"
    # three of them are tried
    assert statement_differences(_fields(rows[:-1], **printed)) == []


def test_a_form_may_print_its_discounts_on_either_side():
    """Aditya's Net Receivable is the charges less the offers printed among them;
    its cash discount stands with the receipts (ADI-RD-261101-027)."""
    aditya = [
        {"particulars_raw": "EX-SHOW ROOM PRICE OF VEHICLE", "debit_amount": "1327501"},
        {"particulars_raw": "LESS: CONSUMER OFFER (IF APPLICABLE)", "credit_amount": "25000"},
        {"particulars_raw": "LESS: CORPORATE OFFER (IF APPLICABLE)", "credit_amount": "5000"},
        {"particulars_raw": "TCS ON INVOICE", "debit_amount": "13275"},
        {"particulars_raw": "INSURANCE COST (NIL DEP)", "debit_amount": "61335"},
        {"particulars_raw": "REGISTRATION COST", "debit_amount": "19491"},
        {"particulars_raw": "EXTENDED WARRANTY", "debit_amount": "22750"},
        {"particulars_raw": "RSA", "debit_amount": "2021"},
        {"particulars_raw": "ACCESSORIES", "debit_amount": "35927"},
        {"particulars_raw": "BOOKING AMOUNT", "credit_amount": "21000"},
        {"particulars_raw": "DEPOSITED INTO BANK", "credit_amount": "1388163"},
        {"particulars_raw": "DEPOSITED INTO BANK", "credit_amount": "30837"},
        {"particulars_raw": "**CASH DISCOUNT", "credit_amount": "12000"},
    ]
    assert statement_differences(_fields(aditya, net_value="1452300", total_receipts="1452000")) == []
    [net] = statement_differences(_fields(aditya, net_value="1458300"))
    assert (net["rows"], net["difference"]) == (D(1457300), D(1000))


def test_a_copy_not_judged():
    assert statement_differences(_fields([], total_cost="100")) is None
    assert statement_differences(_fields(UTKAL)) is None  # prints no total
    tally = [{"particulars_raw": "Vehicle Sale 5%", "debit_amount": "2812850", "voucher_type": "Sales"},
             {"particulars_raw": "ICICI BANK", "credit_amount": "2000000", "running_balance": "812850"},
             {"particulars_raw": "ICICI BANK", "credit_amount": "812850", "running_balance": "0"}]
    assert statement_differences(_fields(tally, total_receipts="2812850")) is None


def test_utkal_exchange_value_is_the_old_vehicle_taken_in_kind():
    """UTK-BP-261104-002: "Exchange Value" Rs 6,70,000 in the payment column,
    counted in the printed Total Receipt, was left unread."""
    read = read_statement([*UTKAL, {"particulars_raw": "Exchange Value", "credit_amount": "670000"}])
    assert read.old_vehicle_value == D(670000) and read.unmapped == []
    assert read.receipts == D(741090 + 11000 + 100000 + 670000)


def test_the_offer_letters_finance_amount_counts_once():
    """SHI-SS-261029-001: the finance amount planned and the bank's payment
    listed among the receipts; SHI-SS-261027-019: the bank's payment not
    listed, so the plan's finance amount is the money."""
    plan = [{"particulars_raw": "EX SHOWROOM (1-2)", "debit_amount": "2784999"},
            {"particulars_raw": "BOOKING AMOUNT", "credit_amount": "70000"},
            {"particulars_raw": "FINANCE AMOUNT", "credit_amount": "2000000"},
            {"particulars_raw": "RECEIPT PB/26-27/0553", "credit_amount": "70000"},
            {"particulars_raw": "RECEIPT PB/26-27/0825", "credit_amount": "744500"}]
    listed = read_statement([*plan, {"particulars_raw": "RECEIPT PB/26-27/0826", "credit_amount": "2000000"}])
    assert listed.receipts == D(2814500) and listed.financer == D(2000000)
    assert read_statement(plan).receipts == D(2814500)
    # Receipts listed without their number ("RECEIPT MR-") are the letter's receipts all the same.
    unnumbered = read_statement([{"particulars_raw": "VEHICLE PRICE", "debit_amount": "1797000"},
                                 {"particulars_raw": "BOOKING AMOUNT", "credit_amount": "21000"},
                                 {"particulars_raw": "FINANCE AMOUNT", "credit_amount": "1927182"},
                                 {"particulars_raw": "RECEIPT MR-", "credit_amount": "21000"},
                                 {"particulars_raw": "RECEIPT MR-", "credit_amount": "1927182"}])
    assert unnumbered.receipts == D(1948182)


def test_a_cost_sheet_is_judged_once_its_rows_are_read():
    rows = [{"particulars_raw": "Ex Showroom Price", "amount": "1091500"},
            {"particulars_raw": "TCS@1", "amount": "10915"},
            {"particulars_raw": "Insurance", "amount": "32500"},
            {"particulars_raw": "RTO", "amount": "12000"},
            {"particulars_raw": "On Road Price", "amount": "1146915"}]
    assert cost_sheet_differences({"total_on_road_price": "1146915", "line_items": json.dumps(rows)}) == []
    # SHI-YK-261102-002's quotation as printed: its rows add up to Rs 11,46,915, its on-road price
    # says Rs 11,49,436.
    [found] = cost_sheet_differences({"total_on_road_price": "1149436", "line_items": json.dumps(rows)})
    assert found["difference"] == D(2521)
    with_discount = [*rows[:4], {"particulars_raw": "Less Discount", "amount": "20000", "deduction": True}]
    assert cost_sheet_differences({"total_on_road_price": "1126915", "line_items": json.dumps(with_discount)}) == []
    # Read before its rows were (four figures only): not judged.
    assert cost_sheet_differences({"total_on_road_price": "1149436", "ex_showroom_price": "1091500"}) is None


def test_the_task_text_names_each_copy_and_total():
    text_ = describe([{"document": "NDC", "pageNumber": 3, "differences": [
        {"total": "Total Cost", "printed": D(1024800), "rows": D(1023600), "difference": D(1200)}]}])
    assert text_ == "NDC (page 3): Total Cost printed Rs 10,24,800, its rows add up to Rs 10,23,600 (Rs 1,200 apart)"


# ── on the database ──────────────────────────────────────────────────────────
@pytest.fixture
def journey():
    engine = database_engine()
    created = create_p2_journey(engine, prefix="addsup")
    try:
        yield created
    finally:
        delete_tenant_data(engine, created.tenant_id)
        engine.dispose()


def _ndc(journey, rows, printed, *, page=4):
    document_id = uuid4()
    add_page(journey, page_number=page, status="READY", di_document_id=document_id)
    add_evidence(journey, di_document_id=document_id, document_type_key="customer_ledger")
    for key, value in {"line_items": json.dumps(rows), **printed}.items():
        add_extracted_field(journey, di_document_id=document_id, field_key=key, value=value,
                            document_type="customer_ledger")
    return document_id


def _sync(journey):
    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        return sync_statement_totals(c, tenant_id=journey.tenant_id, journey_id=journey.journey_id)


def _task(journey):
    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        row = c.execute(
            text("SELECT task_status, severity, title, description, assigned_role_code FROM auditcore.p2_tasks "
                 "WHERE tenant_id=:t AND journey_id=:j AND task_type=:k"),
            {"t": journey.tenant_id, "j": journey.journey_id, "k": TASK_TYPE}).mappings().one_or_none()
    return dict(row) if row else None


def test_a_copy_that_does_not_add_up_raises_one_high_task_that_closes_when_corrected(journey):
    misread = [dict(r) for r in UTKAL]
    misread[0]["debit_amount"] = "825000"
    document_id = _ndc(journey, misread, UTKAL_PRINTED)
    assert _sync(journey) == {"judged": 1, "copies": 1}
    task = _task(journey)
    assert (task["severity"], task["assigned_role_code"]) == ("HIGH", "PC")
    assert "NDC (page 4): Total Cost printed Rs 8,68,265, its rows add up to Rs 8,41,265" in task["description"]
    # The PC corrects the reading: the task closes by itself.
    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        c.execute(text("UPDATE auditcore.journey_document_extracted_fields SET effective_value=CAST(:v AS jsonb), "
                       "is_modified=true WHERE tenant_id=:t AND di_document_id=:d AND field_key='line_items'"),
                  {"v": json.dumps(json.dumps(UTKAL)), "t": journey.tenant_id, "d": document_id})
    assert _sync(journey) == {"judged": 1, "copies": 0}
    assert _task(journey)["task_status"] == "VERIFIED_COMPLETE"


def test_the_pc_can_close_it_when_the_dealers_sum_is_wrong():
    from audit_core.uc03_p2_tasks import CLOSE_TASK_TYPES

    assert TASK_TYPE in CLOSE_TASK_TYPES


def test_the_cost_sheets_titled_as_statements_are_found(journey):
    from audit_core.uc03_cost_sheet_statements import statement_pages

    for page, title in ((16, "FINAL VEHICLE ACCOUNTS STATEMENT"), (17, "QUOTATION")):
        document_id = uuid4()
        add_page(journey, page_number=page, status="READY", di_document_id=document_id)
        add_evidence(journey, di_document_id=document_id, document_type_key="cost_sheet")
        add_extracted_field(journey, di_document_id=document_id, field_key="document_title", value=title,
                            document_type="cost_sheet")
    [found] = statement_pages(journey.engine, journey.tenant_id)
    assert found["page_number"] == 16 and found["title"] == "FINAL VEHICLE ACCOUNTS STATEMENT"


def test_a_reread_that_reads_further_from_the_totals_keeps_the_previous_reading(journey):
    """Live 5 Nov: of 122 NDC copies read again, 19 came back further from their
    printed totals; the re-read now puts the previous reading back."""
    from audit_core.uc03_statement_reread import _keep_the_better, _stored_fields

    misread = [dict(r) for r in UTKAL]
    misread[0]["debit_amount"] = "852010"  # Rs 10 apart: adds up
    document_id = _ndc(journey, misread, UTKAL_PRINTED)
    item = {"journeyId": journey.journey_id, "diDocumentId": document_id, "stage": "BOOKING", "journeyReference": "J"}
    before = _stored_fields(journey.engine, journey.tenant_id, item)

    def reading(rows):
        with journey.engine.begin() as c:
            set_tenant_context(c, journey.tenant_id)
            c.execute(text("UPDATE auditcore.journey_document_extracted_fields SET effective_value=CAST(:v AS jsonb), "
                           "extracted_value=CAST(:v AS jsonb) WHERE tenant_id=:t AND di_document_id=:d "
                           "AND field_key='line_items'"),
                      {"v": json.dumps(json.dumps(rows)), "t": journey.tenant_id, "d": document_id})

    worse = [dict(r) for r in UTKAL]
    worse[0]["debit_amount"] = "8520000"
    reading(worse)
    assert _keep_the_better(journey.engine, journey.tenant_id, item, before, "t") is True
    [row] = [r for r in _stored_fields(journey.engine, journey.tenant_id, item) if r["field_key"] == "line_items"]
    assert json.loads(row["effective_value"])[0]["debit_amount"] == "852010"
    # A reading at least as good is kept.
    reading(UTKAL)
    assert _keep_the_better(journey.engine, journey.tenant_id, item, before, "t") is False


def test_a_copy_not_adding_up_is_an_audit_summary_exception_and_the_dealers_once_the_pc_confirms(journey):
    """Product owner 2026-11-05: the dealer's own sum wrong shows on the Audit
    Summary as an exception; the PC's task stays for a misreading."""
    from audit_core.uc03_p2_audit_summary import statement_totals

    misread = [dict(r) for r in UTKAL]
    misread[0]["debit_amount"] = "853000"  # rows Rs 1,000 under the printed Total Cost
    _ndc(journey, misread, UTKAL_PRINTED)
    _sync(journey)

    def rows():
        with journey.engine.begin() as c:
            set_tenant_context(c, journey.tenant_id)
            return statement_totals(c, tenant_id=journey.tenant_id, journey_id=journey.journey_id)

    [row] = rows()
    assert (row["conclusion"], row["rule"], row["impact"], row["dealerArithmetic"]) == ("EXCEPTION", "AS-11", None, False)
    assert row["difference"] == "-1000.00" or row["difference"] == "-1000"
    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        c.execute(text("UPDATE auditcore.p2_tasks SET task_status='VERIFIED_COMPLETE', completion_result="
                       "CAST(:r AS jsonb) WHERE tenant_id=:t AND task_type=:k"),
                  {"r": json.dumps({"outcome": "CLOSED_BY_PC", "reason": "Dealer added wrong"}),
                   "t": journey.tenant_id, "k": TASK_TYPE})
    [row] = rows()
    assert row["dealerArithmetic"] is True and row["impact"] == "COMPANY"
    assert "dealer's own sum is wrong (Dealer added wrong)" in row["reason"]


def test_rows_the_reader_left_unnamed_on_live_forms():
    """2026-11-05, from the copies that did not add up: the plan rows of the
    Offer Letter with their numbering, "EXCHANGE LOYALLY BONUS", "OTHER
    DISCOUNT(IF ANY)" and "SCHME (-)"."""
    read = read_statement([
        {"particulars_raw": "VEHICLE PRICE", "debit_amount": "1000000"},
        {"particulars_raw": "BALANCE PAYMENT (11-24)", "debit_amount": "37071"},
        {"particulars_raw": "1ST EMI DP", "credit_amount": "45630"},
        {"particulars_raw": "FINANCE FEES D.P.", "credit_amount": "600000"},
        {"particulars_raw": "EXCHANGE LOYALLY BONUS COD", "credit_amount": "20000"},
        {"particulars_raw": "OTHER DISCOUNT(IF ANY)", "credit_amount": "12000"},
    ])
    assert read.unmapped == []
    assert read.discounts == {"EXCHANGE_BONUS": D(20000), "ADDITIONAL_DISCOUNT": D(12000)}


def test_the_copies_whose_charges_do_not_add_up_are_in_doubt(monkeypatch):
    """2026-11-17: the payments column apart, a copy whose charges and discounts do not
    give its printed totals puts the discounts read from it in doubt."""
    from audit_core import uc03_statement_totals as st

    copies = [
        {"documentId": "a", "document": "NDC", "pageNumber": 3, "differences": [
            {"total": "Net Value", "printed": D(1210000), "rows": D(1146000), "difference": D(64000)}]},
        {"documentId": "b", "document": "NDC", "pageNumber": 5, "differences": [
            {"total": "Total Receipts", "printed": D(872090), "rows": D(922090),
             "difference": D(-50000)}]},
    ]
    monkeypatch.setattr(st, "copies_not_adding_up", lambda *a, **k: (2, copies))
    monkeypatch.setattr(st, "pages_disagree_on_discounts", lambda *a, **k: {})
    monkeypatch.setattr(st, "discount_proofs", lambda *a, **k: {})
    doubt = st.charges_in_doubt(None, tenant_id="t", journey_id=None)
    assert list(doubt) == ["a"] and "Net Value printed Rs 12,10,000" in doubt["a"]
    # with them, the discount lines two NDC pages give with different amounts (2026-12-01)
    apart = {"c:ADDITIONAL_DISCOUNT": "Rs 9,000 on the page in use, Rs 7,000 on another"}
    monkeypatch.setattr(st, "pages_disagree_on_discounts", lambda *a, **k: apart)
    assert st.charges_in_doubt(None, tenant_id="t", journey_id=None) == {"a": doubt["a"], **apart}


# ── which discounts an NDC gives after its net value (2026-11-29) ────────────
_NDC = [
    {"particulars_raw": "Ex-showroom price of vehicle", "debit_amount": "1000000"},
    {"particulars_raw": "Insurance cost", "debit_amount": "40000"},
    {"particulars_raw": "Registration cost", "debit_amount": "100000"},
    {"particulars_raw": "Scheme Discount", "credit_amount": "20000"},
    {"particulars_raw": "Corporate Discount", "credit_amount": "8000"},
    {"particulars_raw": "Other Discount (if any)", "credit_amount": "5000"},
    {"particulars_raw": "MR No 1", "credit_amount": "1107000"},
]


def _after(net: str, lines: list[dict] = _NDC, **fields) -> dict | None:
    return discounts_after_net_value(fields, read_statement(lines), D(net))


def test_the_net_value_shows_which_discounts_it_has_not_taken_off() -> None:
    assert _after("1107000") == {"keys": (), "amount": D(0), "shownBy": "NET_VALUE"}  # all three in it
    assert _after("1112000") == {"keys": ("ADDITIONAL_DISCOUNT",), "amount": D(5000), "shownBy": "NET_VALUE"}
    assert _after("1120005") == {"keys": ("ADDITIONAL_DISCOUNT", "CORPORATE_PRIVILEGE"), "amount": D(13000),
                                 "shownBy": "NET_VALUE"}  # within Rs 10
    after = _after("1140000")  # the charges alone
    assert after["amount"] == D(33000) and len(after["keys"]) == 3


def test_the_old_vehicle_deducted_before_the_net_value_is_followed_too() -> None:
    lines = [*_NDC, {"particulars_raw": "Less: Exchanged Vehicle", "credit_amount": "300000"}]
    assert _after("812000", lines) == {"keys": ("ADDITIONAL_DISCOUNT",), "amount": D(5000), "shownBy": "NET_VALUE"}


def test_a_net_value_the_charges_do_not_give_is_shown_by_the_total_receipts_or_not_at_all() -> None:
    assert _after("1150000") is None  # no Total Receipts printed: nothing shown
    assert _after("1150000", total_receipts="1112000") == {
        "keys": ("ADDITIONAL_DISCOUNT",), "amount": D(5000), "shownBy": "TOTAL_RECEIPTS"}
    assert _after("1150000", total_receipts="1107000") == {"keys": (), "amount": D(0), "shownBy": "TOTAL_RECEIPTS"}
    assert _after("1150000", total_receipts="1111111") is None  # fits no way of adding them
    assert _after("1150000", [row for row in _NDC if "Discount" not in row["particulars_raw"]],
                  total_receipts="1107000") is None  # no discount rows: nothing to place


def test_a_discount_is_proven_by_the_printed_total_it_sits_in() -> None:
    """Product owner 2026-12-02. ADI-BM-261126-015's shape: one charge misread by Rs 81 (RSA 2,102
    for 2,021), so the charges miss the Net Value; the money received and the cash discount give
    the Total Receipt to the rupee. The cash discount is proven, the page still does not add up."""
    rows = [{"particulars_raw": "EX-SHOW ROOM PRICE OF VEHICLE", "debit_amount": 2428999},
            {"particulars_raw": "TCS ON INVOICE", "debit_amount": 24290},
            {"particulars_raw": "INSURANCE COST (NIL DEP)", "debit_amount": 110985},
            {"particulars_raw": "REGISTRATION COST", "debit_amount": 31157},
            {"particulars_raw": "RSA", "debit_amount": 2102},
            {"particulars_raw": "ACCESSORIES", "debit_amount": 70685},
            {"particulars_raw": "BOOKING AMOUNT", "credit_amount": 21000},
            {"particulars_raw": "FINANCER AMOUNT", "credit_amount": 2300000},
            {"particulars_raw": "DEPOSITED INTO BANK", "credit_amount": 344137},
            {"particulars_raw": "**CASH DISCOUNT", "credit_amount": 3000}]
    from audit_core import uc03_statement_totals as st

    fields = {"line_items": rows, "net_value": "2668137", "total_receipts": "2668137"}
    assert [d["total"] for d in st.statement_differences(fields)] == ["Net Value"]
    assert st.discounts_proven(fields) == {"ADDITIONAL_DISCOUNT"}
    # the money received misread too: nothing proves the discount
    assert st.discounts_proven({**fields, "total_receipts": "2670137"}) == set()
    # a total that adds up without any discount proves none (Utkal's Total Cost)
    charges_only = {"line_items": rows, "total_cost": "2668218"}
    assert st.statement_differences(charges_only) == []
    assert st.discounts_proven(charges_only) == set()


def test_of_two_discounts_each_is_proven_by_its_own_total() -> None:
    """Aditya's form: the consumer offer is taken off the charges (Net Value), the cash discount
    counted with the money received (Total Receipt). A misread charge leaves the first unproven."""
    rows = [{"particulars_raw": "EX-SHOW ROOM PRICE OF VEHICLE", "debit_amount": 1044500},
            {"particulars_raw": "LESS: CONSUMER OFFER (IF APPLICABLE)", "credit_amount": 13000},
            {"particulars_raw": "REGISTRATION COST", "debit_amount": 20891},
            {"particulars_raw": "BOOKING AMOUNT", "credit_amount": 5000},
            {"particulars_raw": "FINANCER AMOUNT", "credit_amount": 1042391},
            {"particulars_raw": "**CASH DISCOUNT", "credit_amount": 5000}]
    from audit_core import uc03_statement_totals as st

    fields = {"line_items": rows, "net_value": "1052391", "total_receipts": "1052391"}
    assert st.statement_differences(fields) == []
    assert st.discounts_proven(fields) == {"CASH_DISCOUNT", "ADDITIONAL_DISCOUNT"}
    misread = {**fields, "line_items": [{**r, "debit_amount": 20981} if r["particulars_raw"] == "REGISTRATION COST" else r
                                        for r in rows]}
    assert [d["total"] for d in st.statement_differences(misread)] == ["Net Value"]
    assert st.discounts_proven(misread) == {"ADDITIONAL_DISCOUNT"}


def test_the_pages_own_discount_total_proves_the_rows_that_make_it_up() -> None:
    """UTK-RM-261030-007's Account Statement: Scheme Rs 18,000 and Other Rs 7,000 in the Discount
    Details box, "Less: Discount" Rs 25,000. The page prints the discount twice."""
    from audit_core import uc03_statement_totals as st

    rows = [{"particulars_raw": "Ex Showroom", "debit_amount": 1011500},
            {"particulars_raw": "Scheme", "credit_amount": 18000, "discount_detail": True},
            {"particulars_raw": "Other", "credit_amount": 7000, "discount_detail": True}]
    assert st.discounts_proven({"line_items": rows, "discount_value": "25000"}) == {"CASH_DISCOUNT", "ADDITIONAL_DISCOUNT"}
    assert st.discounts_proven({"line_items": rows, "discount_details_total": "18000"}) == {"CASH_DISCOUNT"}
    assert st.discounts_proven({"line_items": rows, "discount_value": "52000"}) == set()
    assert st.discounts_proven({"line_items": rows}) == set()


def test_every_ndc_copy_says_which_discount_lines_its_totals_prove(monkeypatch) -> None:
    """Product owner 2026-12-02: "put excess discount which is not confirmed with a added tag not
    confirmed.. but pls show". A page whose charges add up, with no printed total that has the
    discount in it (Utkal's Total Cost), proves nothing about the discount: said, per copy."""
    from audit_core import uc03_statement_totals as st

    charges = [{"particulars_raw": "Vehicle cost", "debit_amount": 932000},
               {"particulars_raw": "Registration", "debit_amount": 77200},
               {"particulars_raw": "MR No. 1", "credit_amount": 1004200},
               {"particulars_raw": "Other Discount (if any)", "credit_amount": 5000}]
    documents = [
        {"documentId": "cost-only", "fields": {"line_items": charges, "total_cost": "1009200"}},
        {"documentId": "with-receipt", "fields": {"line_items": charges, "total_cost": "1009200",
                                                   "total_receipts": "1009200"}},
        {"documentId": "no-discount", "fields": {"line_items": charges[:3], "total_cost": "1009200"}},
    ]
    monkeypatch.setattr(st, "load_ledger_documents", lambda *a, **k: documents)
    monkeypatch.setattr(st, "_pages", lambda *a, **k: {"cost-only": 23})
    proofs = st.discount_proofs(None, tenant_id="t", journey_id=None)
    assert proofs == {
        "cost-only:unproven": "NDC (page 23): no total the page prints adds up with this discount in it",
        "with-receipt:proven": "ADDITIONAL_DISCOUNT",
    }
    monkeypatch.setattr(st, "copies_not_adding_up", lambda *a, **k: (3, []))
    monkeypatch.setattr(st, "pages_disagree_on_discounts", lambda *a, **k: {})
    assert st.charges_in_doubt(None, tenant_id="t", journey_id=None) == proofs
