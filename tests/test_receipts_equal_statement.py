"""RECEIPTS_EQUAL_INVOICES for a Project whose account statement is the source of
truth (product owner, 2026-10-26): the payment receipts are compared with the
"Net value" / "Final price" the statement prints, used as printed. The statement's own received lines count only for money no
receipt on file shows (product owner 2026-11-04), never more than the
statement's own received total leaves unexplained."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from conftest import delete_tenant_data
from p2_support import (
    add_evidence,
    add_extracted_field,
    add_ready_document,
    add_receipt_payment,
    create_p2_journey,
    database_engine,
)
from sqlalchemy import text

from audit_core import uc03_p2_audit_rules as rules
from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import read_statement, statement_total

D = Decimal
CHARGES = [
    {"particulars_raw": "EX-SHOW ROOM PRICE OF VEHICLE", "debit_amount": 1000000},
    {"particulars_raw": "TCS ON INVOICE", "debit_amount": 10000},
    {"particulars_raw": "INSURANCE COST", "debit_amount": 40000},
    {"particulars_raw": "REGISTRATION COST", "debit_amount": 100000},
    {"particulars_raw": "CASH DISCOUNT", "credit_amount": 5000},
    {"particulars_raw": "BOOKING AMOUNT", "credit_amount": 777},  # the statement's own received line: ignored
]


def test_net_value_and_final_price_are_the_printed_total_not_an_unmapped_line() -> None:
    for label in ("Net value", "NET VALUE", "Final Price"):
        read = read_statement([*CHARGES, {"particulars_raw": label, "debit_amount": 1145000}])
        assert read.printed_total == D(1145000)
        assert read.unmapped == [] and read.conflicts == []
        assert statement_total({}, read) == D(1145000)


def test_the_three_dealers_total_labels_as_written_on_the_forms() -> None:
    """The three labels on the forms: 'NET RECEIVABLE (A+B)' with the amount
    closed by '/-', and 'Net Value' twice."""
    for label, amount, expected in (("NET RECEIVABLE (A+B)", "2045867/-", D(2045867)),
                                    ("Net Value", 1168095, D(1168095)),
                                    ("Net Value", "32,35,940", D(3235940))):
        read = read_statement([*CHARGES, {"particulars_raw": label, "debit_amount": amount}])
        assert read.printed_total == expected, label
        assert read.unmapped == [] and read.conflicts == []


def test_two_different_printed_totals_are_a_conflict() -> None:
    read = read_statement([*CHARGES, {"particulars_raw": "Net value", "debit_amount": 1145000},
                           {"particulars_raw": "Final price", "debit_amount": 1140000}])
    assert read.printed_total is None
    assert read.conflicts == [{"kind": "TOTAL", "key": "printed_total", "amounts": [D(1140000), D(1145000)]}]


def test_no_printed_total_means_no_total_nothing_is_calculated() -> None:
    assert statement_total({}, read_statement(CHARGES)) is None


@pytest.fixture
def journey():
    engine = database_engine()
    created = create_p2_journey(engine, prefix="rcpstm")
    with engine.begin() as c:
        set_tenant_context(c, created.tenant_id)
        c.execute(text("UPDATE auditcore.projects SET deal_source_policy='ACCOUNT_STATEMENT' WHERE tenant_id=:t"),
                  {"t": created.tenant_id})
    try:
        yield created
    finally:
        delete_tenant_data(engine, created.tenant_id)
        engine.dispose()


def _statement(journey, lines: list[dict], **printed) -> None:
    document_id = uuid4()
    add_evidence(journey, di_document_id=document_id, document_type_key="customer_ledger", process_area="DELIVERY")
    add_extracted_field(journey, di_document_id=document_id, field_key="line_items", value=lines,
                        document_type="customer_ledger")
    for key, value in printed.items():  # the form's printed totals (total_cost, total_receipts, ...)
        add_extracted_field(journey, di_document_id=document_id, field_key=key, value=value,
                            document_type="customer_ledger")


def _delivered(journey, days_ago: int) -> None:
    day = (datetime.now(UTC).date() - timedelta(days=days_ago)).isoformat()
    add_ready_document(journey, "gate_pass", delivery_date=day)


def _check(journey) -> rules.RuleOutcome:
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        return rules.receipts_equal_invoices(rules._Facts(connection, journey.tenant_id, journey.journey_id))


def test_receipts_equal_to_the_net_value_pass(journey) -> None:
    _statement(journey, [*CHARGES, {"particulars_raw": "Net value", "debit_amount": 1145000}])
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="45000", receipt_number="R-1", receipt_date="2026-09-01")
    add_receipt_payment(journey, amount="1100000.50", receipt_number="R-2", receipt_date="2026-09-20")
    result = _check(journey)
    assert result.outcome == "PASS", result.reason
    assert "net value printed on the account statement" in result.reason
    assert D(result.details["statementTotal"]) == D(1145000) and D(result.details["difference"]) == D("0.50")
    assert D(result.details["statementReceivedLines"]) == D(777)  # shown, never compared


def test_receipts_short_of_the_final_price_fail_with_the_gap(journey) -> None:
    _statement(journey, [*CHARGES, {"particulars_raw": "Final price", "debit_amount": 1145000}])
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="1100000", receipt_number="R-1", receipt_date="2026-09-01")
    result = _check(journey)
    assert result.outcome == "FAIL"
    assert D(result.details["difference"]) == D(-45000)
    assert result.details["findingTitle"] == "Receipts do not equal the account statement"


def test_a_statement_with_no_net_value_is_skipped_not_calculated(journey) -> None:
    _statement(journey, CHARGES)
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="1145000", receipt_number="R-1", receipt_date="2026-09-01")
    result = _check(journey)
    assert result.outcome == "SKIPPED" and "no net value or final price" in result.reason


def test_skipped_without_a_statement_or_inside_the_settlement_window(journey) -> None:
    assert _check(journey).outcome == "SKIPPED"
    _statement(journey, [*CHARGES, {"particulars_raw": "Net value", "debit_amount": 1145000}])
    assert _check(journey).outcome == "SKIPPED"  # no delivery date
    _delivered(journey, 2)
    result = _check(journey)
    assert result.outcome == "SKIPPED" and "settlement window" in result.reason


def test_a_line_that_could_not_be_read_skips_instead_of_guessing(journey) -> None:
    _statement(journey, [*CHARGES, {"particulars_raw": "Mystery fee", "debit_amount": 500},
                         {"particulars_raw": "Net value", "debit_amount": 1145000}])
    _delivered(journey, 30)
    result = _check(journey)
    assert result.outcome == "SKIPPED" and "MYSTERY FEE" in result.reason


GENERIC_FORM = [  # the generic Account Statement form as DI may read it: charges, receipts and the summary rows
    {"particulars_raw": "Ex Showroom", "debit_amount": 3070050}, {"particulars_raw": "Fast Tag", "debit_amount": 600},
    {"particulars_raw": "Cash", "credit_amount": 25000}, {"particulars_raw": "Online transfer", "credit_amount": 3235715},
    {"particulars_raw": "Gross Value", "debit_amount": 3240650}, {"particulars_raw": "Less: Discount*", "credit_amount": 4710},
    {"particulars_raw": "Total Receipts", "credit_amount": 3260715}, {"particulars_raw": "Short / Excess", "debit_amount": 1},
    {"particulars_raw": "Total Cost", "debit_amount": 3240650}, {"particulars_raw": "TOTAL (A)", "debit_amount": 1},
    {"particulars_raw": "NET AMOUNT RECEIVED (E)", "credit_amount": 3260715},
    {"particulars_raw": "BALANCE EXCESS/SHORTAGE (C-E)", "debit_amount": 503}, {"particulars_raw": "Due", "debit_amount": 45},
]


def test_the_forms_own_summary_rows_are_not_unmapped_lines() -> None:
    read = read_statement([*GENERIC_FORM, {"particulars_raw": "Net Value", "debit_amount": 3235940}])
    assert read.unmapped == [] and read.conflicts == []
    assert read.components == {"ex_showroom_price": D(3070050), "fastag_amount": D(600)}
    assert read.receipts == D(25000 + 3235715)  # cash + online only, never the total
    assert read.printed_total == D(3235940)


def test_the_dedicated_net_value_field_wins_over_the_row() -> None:
    read = read_statement([*CHARGES, {"particulars_raw": "Net value", "debit_amount": 1145000}])
    assert statement_total({"net_value": "11,68,095"}, read) == D(1168095)
    assert statement_total({"net_value": None}, read) == D(1145000)
    assert statement_total({"net_value": "0"}, read) == D(1145000)


def test_a_statement_with_the_net_value_only_in_its_field_is_compared(journey) -> None:
    document_id = uuid4()
    add_evidence(journey, di_document_id=document_id, document_type_key="customer_ledger", process_area="DELIVERY")
    add_extracted_field(journey, di_document_id=document_id, field_key="line_items", value=GENERIC_FORM,
                        document_type="customer_ledger")
    add_extracted_field(journey, di_document_id=document_id, field_key="net_value", value="3235940",
                        document_type="customer_ledger")
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="3235940", receipt_number="R-1", receipt_date="2026-09-01")
    result = _check(journey)
    assert result.outcome == "PASS", result.reason
    assert D(result.details["statementTotal"]) == D(3235940)


def test_a_net_value_printed_before_the_discounts_is_compared_less_them(journey) -> None:
    """ADI-RD-261101-051 (2026-11-23): the NDC prints its charges' sum as the net value and
    the cash discount among the credits; the customer owes the net value less it."""
    _statement(journey, [*CHARGES, {"particulars_raw": "Net value", "debit_amount": 1150000}])
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="1145000", receipt_number="R-1", receipt_date="2026-09-01")
    result = _check(journey)
    assert result.outcome == "PASS", result.reason
    assert D(result.details["statementTotal"]) == D(1145000) and D(result.details["statementNetPrinted"]) == D(1150000)
    assert "less the discounts it gives after it" in result.reason
    assert result.details["statementDiscountsAfterNet"] == ["ADDITIONAL_DISCOUNT"]
    add_receipt_payment(journey, amount="6581", receipt_number="R-2", receipt_date="2026-09-02")
    result = _check(journey)
    assert result.outcome == "FAIL" and D(result.details["difference"]) == D(6581)


def test_a_net_value_already_net_of_the_discounts_stands_as_printed(journey) -> None:
    _statement(journey, [*CHARGES, {"particulars_raw": "Net value", "debit_amount": 1145000}])
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="1145000", receipt_number="R-1", receipt_date="2026-09-01")
    result = _check(journey)
    assert result.outcome == "PASS" and result.details["statementDiscounts"] is None


# Aditya's NDC: the scheme discount is taken off before the net value; the "Other discount (if any)"
# is written below it, among the credits, and counted in its Total Receipts.
ADITYA = [
    {"particulars_raw": "EX-SHOW ROOM PRICE OF VEHICLE", "debit_amount": 1000000},
    {"particulars_raw": "TCS ON INVOICE", "debit_amount": 10000},
    {"particulars_raw": "INSURANCE COST", "debit_amount": 40000},
    {"particulars_raw": "REGISTRATION COST", "debit_amount": 100000},
    {"particulars_raw": "SCHEME DISCOUNT", "credit_amount": 20000},
    {"particulars_raw": "Net value", "debit_amount": 1130000},
    {"particulars_raw": "OTHER DISCOUNT (IF ANY)", "credit_amount": 5000},
    {"particulars_raw": "MR NO. 4411", "credit_amount": 1125000},
]


def test_a_discount_given_after_the_net_value_is_taken_off_it_and_one_already_in_it_is_not(journey) -> None:
    """Live 2026-11-29: the net value is the charges less the scheme discount; the other discount
    is given after it. The customer owes the net value less the other discount only. Before, a
    net value that was not the charges alone stood as printed, and the deal read Rs 5,000 short."""
    _statement(journey, ADITYA, total_receipts=1130000, balance_amount=0)
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="1125000", receipt_number="R-1", receipt_date="2026-09-01")
    result = _check(journey)
    assert result.outcome == "PASS", result.reason
    assert D(result.details["statementTotal"]) == D(1125000) and D(result.details["statementNetPrinted"]) == D(1130000)
    assert D(result.details["statementDiscounts"]) == D(5000)
    assert result.details["statementDiscountsAfterNet"] == ["ADDITIONAL_DISCOUNT"]
    assert result.details["statementDiscountsShownBy"] == "NET_VALUE"
    assert "Dealer cash / additional discount" in result.reason and "its net value is its charges before them" in result.reason


def _misread(lines: list[dict]) -> list[dict]:
    """The same NDC with a charge row misread (Rs 40,000 read 4,000): its charges no longer give its net value."""
    return [{**row, "debit_amount": 4000} if row["particulars_raw"] == "INSURANCE COST" else row for row in lines]


def test_where_the_charges_cannot_be_followed_the_total_receipts_show_the_discount_counted_beside_the_money(journey) -> None:
    _statement(journey, _misread(ADITYA), total_receipts=1130000, balance_amount=0)
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="1125000", receipt_number="R-1", receipt_date="2026-09-01")
    result = _check(journey)
    assert result.outcome == "PASS", result.reason
    assert D(result.details["statementTotal"]) == D(1125000)
    assert result.details["statementDiscountsAfterNet"] == ["ADDITIONAL_DISCOUNT"]
    assert result.details["statementDiscountsShownBy"] == "TOTAL_RECEIPTS"
    assert "its Total Receipts count them beside the money" in result.reason


def test_total_receipts_that_are_the_payment_rows_alone_show_no_discount_after_the_net_value(journey) -> None:
    _statement(journey, _misread(ADITYA), total_receipts=1125000, balance_amount=5000)
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="1125000", receipt_number="R-1", receipt_date="2026-09-01")
    result = _check(journey)
    assert result.outcome == "FAIL" and D(result.details["difference"]) == D(-5000)
    assert D(result.details["statementTotal"]) == D(1130000) and result.details["statementDiscounts"] is None


def test_where_the_forms_figures_show_nothing_the_net_value_stands_as_printed(journey) -> None:
    """Short by exactly a discount row is not taken as that discount on its word: only the form's
    own figures show where a discount sits."""
    _statement(journey, _misread(ADITYA))  # no Total Receipts printed
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="1125000", receipt_number="R-1", receipt_date="2026-09-01")
    result = _check(journey)
    assert result.outcome == "FAIL" and D(result.details["difference"]) == D(-5000)
    assert result.details["statementDiscountsAfterNet"] is None


def test_money_short_by_a_discount_already_in_the_net_value_stays_a_finding(journey) -> None:
    """The discount given twice: the net value is after the scheme discount, and the money is short
    by the scheme discount again."""
    _statement(journey, ADITYA, total_receipts=1130000, balance_amount=0)
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="1105000", receipt_number="R-1", receipt_date="2026-09-01")
    result = _check(journey)
    # (FAIL, or waiting for the receipt the NDC's own payment row shows: never a pass)
    assert result.outcome in {"FAIL", "SKIPPED"} and D(result.details["difference"]) == D(-20000)
    assert D(result.details["statementTotal"]) == D(1125000)
    assert result.details["statementDiscountsAfterNet"] == ["ADDITIONAL_DISCOUNT"]


def test_a_bonus_written_on_the_cash_row_is_a_discount_not_money_received(journey) -> None:
    """Live 2026-11-29: "Cash Bonus", "Cash CR Note", "Cash Dealer Discount" on Aditya's cash row were
    read as payments -- a receipt asked for that cannot exist, and the money short by the row."""
    lines = [row for row in ADITYA if row["particulars_raw"] != "OTHER DISCOUNT (IF ANY)"]
    _statement(journey, [*lines, {"particulars_raw": "Cash Bonus", "credit_amount": 5000}],
               total_receipts=1130000, balance_amount=0)
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="1125000", receipt_number="R-1", receipt_date="2026-09-01")
    result = _check(journey)
    assert result.outcome == "PASS", result.reason
    assert result.details["statementDiscountsAfterNet"] == ["OTHER_SCHEME"]
    assert D(result.details["statementReceivedLines"]) == D(1125000)


@pytest.mark.parametrize(("label", "benefit"), [
    ("Cash Bonus", "OTHER_SCHEME"), ("CASH (BONOUS)", "OTHER_SCHEME"), ("Cash - CR Note", "OTHER_SCHEME"),
    ("CASH CR. NOTE", "OTHER_SCHEME"), ("Cash Credit Note", "OTHER_SCHEME"), ("Cash Loyalty", "OTHER_SCHEME"),
    ("Cash Dealer Discount", "ADDITIONAL_DISCOUNT"), ("CASH CASH DISCOUNT", "ADDITIONAL_DISCOUNT"),
    ("Dealer Discount", "ADDITIONAL_DISCOUNT"), ("Consumer Discount", "CASH_DISCOUNT"),
    ("Cash (Exchange Bonus)", "EXCHANGE_BONUS"), ("CASH - CORPORATE DISCOUNT", "CORPORATE_PRIVILEGE"),
])
def test_a_benefit_written_on_a_payment_row_is_read_as_the_benefit(label: str, benefit: str) -> None:
    read = read_statement([*CHARGES[:4], {"particulars_raw": label, "credit_amount": 7000}])
    assert read.discounts == {benefit: D(7000)} and not read.received and read.receipts == 0 and not read.unmapped


@pytest.mark.parametrize("label", ["Cash", "CASH PHONEPE", "Cash deposit to bank", "CASH 12/11/26", "Cash MR No 55",
                                   "CASH BANK QR", "Cash discover card"])
def test_a_cash_row_with_any_other_word_is_money_received_as_before(label: str) -> None:
    read = read_statement([*CHARGES[:4], {"particulars_raw": label, "credit_amount": 7000}])
    assert not read.discounts and [amount for _, amount in read.received] == [D(7000)]


def test_the_dealers_discount_on_the_cash_row_and_on_the_other_discount_row_is_one_discount() -> None:
    both = [{"particulars_raw": "OTHER DISCOUNT (IF ANY)", "credit_amount": 7000},
            {"particulars_raw": "Cash Dealer Discount", "credit_amount": 7000}]
    assert read_statement([*CHARGES[:4], *both]).discounts == {"ADDITIONAL_DISCOUNT": D(7000)}
    both[1]["credit_amount"] = 3000  # two figures for one line: left for a person
    read = read_statement([*CHARGES[:4], *both])
    assert not read.discounts and read.conflicts[0]["key"] == "ADDITIONAL_DISCOUNT"


# Utkal's "Final Vehicle Accounts Statement": no net value; Total Cost, Total Receipts, a balance.
# Its discounts are listed on the receipts side and counted in Total Receipts.
UTKAL = [
    {"particulars_raw": "EX-SHOW ROOM PRICE OF VEHICLE", "debit_amount": 1000000},
    {"particulars_raw": "TCS ON INVOICE", "debit_amount": 10000},
    {"particulars_raw": "INSURANCE COST", "debit_amount": 40000},
    {"particulars_raw": "REGISTRATION COST", "debit_amount": 100000},
    {"particulars_raw": "CASH DISCOUNT", "credit_amount": 5000},
    {"particulars_raw": "BOOKING AMOUNT", "credit_amount": 21000},
    {"particulars_raw": "MR NO BRBM/123", "credit_amount": 1124000},
]


def test_a_form_with_no_net_value_is_confirmed_on_its_total_receipts_less_the_discounts_in_it(journey) -> None:
    """Product owner 2026-11-27: "for utkal you use total receipts for confirmation". The form counts
    its discounts in Total Receipts (27 Nov live: 315 of 576); a discount is not money received."""
    _statement(journey, UTKAL, total_cost=1150000, total_receipts=1150000, balance_amount=0)
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="21000", receipt_number="R-1", receipt_date="2026-09-01")
    add_receipt_payment(journey, amount="1114000", receipt_number="R-2", receipt_date="2026-09-20")
    short = _check(journey)
    assert short.outcome in {"FAIL", "SKIPPED"} and D(short.details["difference"]) == D(-10000)
    assert short.details["comparedWith"] == "TOTAL_RECEIPTS"

    add_receipt_payment(journey, amount="10000", receipt_number="R-3", receipt_date="2026-09-21")
    result = _check(journey)
    assert result.outcome == "PASS", result.reason
    assert D(result.details["statementTotal"]) == D(1145000)
    assert D(result.details["statementTotalReceiptsPrinted"]) == D(1150000)
    assert D(result.details["statementDiscounts"]) == D(5000)
    assert "Total Receipts printed on the account statement" in result.reason
    assert "less the discounts counted in it" in result.reason


def test_total_receipts_that_are_the_money_alone_stand_as_printed(journey) -> None:
    _statement(journey, UTKAL, total_cost=1150000, total_receipts=1145000, balance_amount=0)
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="1145000", receipt_number="R-1", receipt_date="2026-09-01")
    result = _check(journey)
    assert result.outcome == "PASS", result.reason
    assert D(result.details["statementTotal"]) == D(1145000) and result.details["statementDiscounts"] is None


def test_payment_lines_that_do_not_add_up_to_total_receipts_are_not_compared(journey) -> None:
    """The reading is in doubt: one cause, one task (the rows that do not add up), no second finding."""
    _statement(journey, UTKAL, total_cost=1150000, total_receipts=1210000, balance_amount=0)
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="1145000", receipt_number="R-1", receipt_date="2026-09-01")
    result = _check(journey)
    assert result.outcome == "SKIPPED" and "do not add up to the Total Receipts" in result.reason

    # For closing the file the money receipts uploaded are still set against the NDC's Total
    # Receipts less its discounts (product owner 2026-11-27): 12,10,000 - 5,000 = 12,05,000.
    def gate() -> dict:
        with journey.engine.begin() as connection:
            set_tenant_context(connection, journey.tenant_id)
            return rules.money_equals_what_is_billed(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)

    short = gate()
    assert short["passed"] is False and D(short["difference"]) == D(-60000)
    add_receipt_payment(journey, amount="60000", receipt_number="R-2", receipt_date="2026-09-02")
    assert gate()["passed"] is True


def test_a_form_with_neither_a_net_value_nor_total_receipts_is_still_not_calculated(journey) -> None:
    _statement(journey, UTKAL, total_cost=1150000)
    _delivered(journey, 30)
    add_receipt_payment(journey, amount="1145000", receipt_number="R-1", receipt_date="2026-09-01")
    result = _check(journey)
    assert result.outcome == "SKIPPED" and "no net value or final price" in result.reason
