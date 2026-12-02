"""A line the NDC gives twice with two amounts: one reading stands when the form's own printed
totals are met with it alone, and both are never counted by the rule; a discount printed as
one row is the NDC's discount (2 Dec 2026). Pure: no database."""
from __future__ import annotations

from decimal import Decimal as D

from audit_core import uc03_account_statement as module
from audit_core.uc03_statement_same_line import ONE, settle_same_line
from audit_core.uc03_statement_totals import statement_differences

# UTK-PP-261023-008 in small: charges 11,01,570 = Total Cost; money 10,60,785 and discounts
# of 41,000 = Total Receipts 11,01,785.
ROWS = [
    {"particulars_raw": "Vehicle cost", "debit_amount": 1085000},
    {"particulars_raw": "Registration", "debit_amount": 11005},
    {"particulars_raw": "Accessories", "debit_amount": 5565},
    {"particulars_raw": "Finance D/O", "credit_amount": 900000},
    {"particulars_raw": "MR No. 12", "credit_amount": 160785},
]
BOX = [{"label": "Scheme Discount", "amount": 18000}, {"label": "Other Discount (if any)", "amount": 7000},
       {"label": "Other Discount (if any)", "amount": 16000}]


def _read(fields: dict) -> tuple[module.StatementRead, list]:
    read, settled, _ = module.as_the_deal_reads(fields)
    return module.read_statement(module.line_rows(read["line_items"])), settled


def test_two_amounts_the_totals_both_need_stay_with_a_person() -> None:
    """The totals show both amounts are money on the form, not that both are this line's: on
    UTK-SA-261105-003 two receipts were written across the Corporate Discount row, on
    ADI-RD-261113-028 the registration cost was read as a second insurance row."""
    fields = {"line_items": ROWS, "discount_details": BOX, "total_cost": "1101570", "total_receipts": "1101785"}
    read, settled = _read(fields)
    assert settled == [] and read.discounts == {"CASH_DISCOUNT": D(18000)}
    assert [(c["key"], sorted(c["amounts"])) for c in read.conflicts] == [("ADDITIONAL_DISCOUNT", [D(7000), D(16000)])]
    assert statement_differences(module.as_the_deal_reads(fields)[0])  # and the copy still does not add up
    # ... a charge the same: insurance 95,767 and the registration 1,78,564 read as insurance
    rows = [{"particulars_raw": "Ex-showroom price of vehicle", "debit_amount": 2359000},
            {"particulars_raw": "Insurance cost (normal)", "debit_amount": 95767},
            {"particulars_raw": "Insurance cost (nil dep)", "debit_amount": 178564},
            {"particulars_raw": "Booking amount", "credit_amount": 2633331}]
    read, settled = _read({"line_items": rows, "total_cost": "2633331", "total_receipts": "2633331"})
    assert settled == [] and "insurance_amount" not in read.components and read.conflicts


def test_one_reading_stands_when_the_totals_are_met_with_it_alone() -> None:
    """The same row read twice (7,000 and 70,000): the totals are met with 7,000 only."""
    rows = [*ROWS, {"particulars_raw": "Scheme Discount", "credit_amount": 18000},
            {"particulars_raw": "Other Discount (if any)", "credit_amount": 7000},
            {"particulars_raw": "Other Discount", "credit_amount": 70000}]
    read, settled = _read({"line_items": rows, "total_cost": "1101570", "total_receipts": "1085785"})
    assert read.discounts == {"CASH_DISCOUNT": D(18000), "ADDITIONAL_DISCOUNT": D(7000)}
    assert [(s["way"], s["amount"]) for s in settled] == [(ONE, D(7000))]


def test_the_line_stays_with_a_person_when_no_total_decides() -> None:
    no_total, settled = _read({"line_items": ROWS, "discount_details": BOX})
    assert settled == [] and "ADDITIONAL_DISCOUNT" not in no_total.discounts and no_total.conflicts
    # ... and when no way gives the printed total
    off, settled = _read({"line_items": ROWS, "discount_details": BOX, "total_cost": "1101570", "total_receipts": "1150000"})
    assert settled == [] and "ADDITIONAL_DISCOUNT" not in off.discounts
    # ... and when more than one way does (the total does not depend on the line)
    fields = {"line_items": ROWS, "discount_details": BOX, "total_cost": "1101570"}
    assert settle_same_line(module.as_the_deal_reads(fields)[0])[1] == []


def test_a_copy_that_adds_up_is_never_changed() -> None:
    rows = [*ROWS, {"particulars_raw": "Scheme Discount", "credit_amount": 41000},
            {"particulars_raw": "Accessories", "debit_amount": 425}]
    fields = {"line_items": rows, "total_receipts": "1101785"}
    assert statement_differences(fields) == []
    assert settle_same_line(fields) == (fields, [])


def test_a_discount_printed_as_one_row_is_the_ndcs_discount() -> None:
    """UTK-SB-261118-003: the row "Discount" Rs 75,000 was passed over as a summary of discount
    rows the form does not have."""
    fields = {"line_items": [
        {"particulars_raw": "Vehicle cost", "debit_amount": 2469999}, {"particulars_raw": "TCS", "debit_amount": 24700},
        {"particulars_raw": "Insurance amount", "debit_amount": 71715}, {"particulars_raw": "Registration", "debit_amount": 1640},
        {"particulars_raw": "Accessories", "debit_amount": 25191}, {"particulars_raw": "Finance D/O", "credit_amount": 2000000},
        {"particulars_raw": "MR No 0584", "credit_amount": 518500}, {"particulars_raw": "DISCOUNT", "credit_amount": 75000},
    ], "total_cost": "2593245", "total_receipts": "2593500"}
    assert module._unnamed_discount_total(fields) == D(75000)
    assert statement_differences(fields) == []  # the row is on the page: the printed total counts it
    assert module.read_statement(fields["line_items"]).discounts == {}  # no type is printed for it


def test_a_discount_row_summing_named_discounts_is_still_a_summary() -> None:
    rows = [*ROWS, {"particulars_raw": "Scheme Discount", "credit_amount": 18000},
            {"particulars_raw": "Other Discount (if any)", "credit_amount": 23000},
            {"particulars_raw": "Discount", "credit_amount": 41000}]
    read = module.read_statement(rows)
    assert read.discounts == {"CASH_DISCOUNT": D(18000), "ADDITIONAL_DISCOUNT": D(23000)}
    assert ("CR", D(41000)) not in read.left_out
    assert statement_differences({"line_items": rows, "total_receipts": "1101785"}) == []
