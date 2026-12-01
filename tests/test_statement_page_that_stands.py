"""Which NDC page stands, for every booking (product owner 2026-12-01: "identify
which pages ... give you maximum information and use that only, instead of doing
first cum first serve"; "it should have all line items clearly mentioned"; "apply
rules uniformly across all journeys"; "you decide which page will be best ... i want
minimal errors"): the page whose rows give its own printed totals, then the
statement dated later, then the page stating more of the lines, then the one filed
last. Pure: no database."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import uuid4

from audit_core import uc03_account_statement as module

NOW = datetime(2026, 12, 3, tzinfo=UTC)

# States all five: ex-showroom, TCS, insurance, accessories and a named discount. Adds up.
FULL = [
    {"particulars_raw": "Vehicle cost", "debit_amount": 1200000},
    {"particulars_raw": "TCS", "debit_amount": 12000},
    {"particulars_raw": "Insurance amount", "debit_amount": 40000},
    {"particulars_raw": "Accessories", "debit_amount": 5000},
    {"particulars_raw": "Scheme Discount", "credit_amount": 20000},
    {"particulars_raw": "Finance D/O", "credit_amount": 1237000},
]
FULL_TOTALS = {"total_cost": "1257000", "total_receipts": "1257000"}
# The same deal on a page with no TCS and no insurance row, the discount one unnamed figure.
THIN = [
    {"particulars_raw": "Vehicle cost", "debit_amount": 1200000},
    {"particulars_raw": "Accessories", "debit_amount": 5000},
    {"particulars_raw": "Loyalty", "credit_amount": 20000, "discount_detail": True},
]


def _doc(rows: list[dict], *, minutes: int = 0, **fields) -> tuple[dict, list[dict]]:
    return ({"documentId": uuid4(), "evidenceId": uuid4(), "linkedAtUtc": NOW + timedelta(minutes=minutes),
             "fields": dict(fields)}, rows)


def test_the_page_that_gives_its_printed_totals_stands_over_a_newer_page_that_does_not() -> None:
    """UTK-RM-261030-007: the page filed again on 5 Nov took over from the one that added up."""
    full, thin = _doc(FULL, **FULL_TOTALS), _doc(THIN, minutes=30)
    read, copies = module.combine_statements([thin, full])
    assert copies.primary is full[0]
    assert copies.not_stated == ()
    assert copies.adds_up is True
    assert read.discounts == {"CASH_DISCOUNT": D(20000)}
    assert read.components["insurance_amount"] == D(40000)


def test_a_page_that_adds_up_stands_over_one_stating_more_lines_that_does_not() -> None:
    """Minimal errors first: a page proved by its own totals before a fuller page that is not."""
    proven = _doc([r for r in FULL if r["particulars_raw"] != "Insurance amount"],
                  total_cost="1217000", total_receipts="1257000")
    fuller = _doc(FULL, minutes=30, total_cost="1300000", total_receipts="1257000")
    _, copies = module.combine_statements([fuller, proven])
    assert copies.primary is proven[0]
    assert copies.adds_up is True and copies.not_stated == ("insurance",)


def test_of_two_pages_that_add_up_the_one_stating_more_lines_stands() -> None:
    fewer = _doc([r for r in FULL if r["particulars_raw"] != "Insurance amount"], minutes=30,
                 total_cost="1217000", total_receipts="1257000")
    every = _doc(FULL, **FULL_TOTALS)
    _, copies = module.combine_statements([fewer, every])
    assert copies.primary is every[0]


def test_with_no_page_adding_up_the_one_stating_more_lines_stands() -> None:
    more = _doc([*THIN, {"particulars_raw": "Insurance amount", "debit_amount": 40000}])
    less = _doc(THIN, minutes=30)
    _, copies = module.combine_statements([less, more])
    assert copies.primary is more[0]
    assert copies.adds_up is False
    # ex-showroom above Rs 9,99,999 with no TCS row; the discount's type is not said
    assert copies.not_stated == ("tcs", "discounts")


def test_pages_alike_keep_the_newest_first() -> None:
    older, newer = _doc(THIN), _doc(THIN, minutes=30)
    _, copies = module.combine_statements([older, newer])
    assert copies.primary is newer[0]
    older, newer = _doc(FULL, **FULL_TOTALS), _doc(FULL, minutes=30, **FULL_TOTALS)
    _, copies = module.combine_statements([older, newer])
    assert copies.primary is newer[0]


def test_of_two_pages_that_add_up_the_statement_dated_later_stands() -> None:
    """The later deal, as before (2026-11-02), though the earlier page states more lines."""
    earlier = _doc(FULL, minutes=30, invoice_date="2026-10-01", **FULL_TOTALS)
    later = _doc([r for r in FULL if r["particulars_raw"] != "Insurance amount"], invoice_date="2026-10-20",
                 total_cost="1217000", total_receipts="1257000")
    _, copies = module.combine_statements([earlier, later])
    assert copies.primary is later[0]


def test_a_page_that_adds_up_stands_over_a_statement_dated_later_that_does_not() -> None:
    proven = _doc(FULL, invoice_date="2026-10-01", **FULL_TOTALS)
    unproven = _doc(FULL, minutes=30, invoice_date="2026-10-20", total_cost="1300000", total_receipts="1257000")
    _, copies = module.combine_statements([unproven, proven])
    assert copies.primary is proven[0]


def test_one_page_stands_as_before() -> None:
    only = _doc(THIN)
    read, copies = module.combine_statements([only])
    assert copies.primary is only[0]
    assert read.discounts == {"OTHER_SCHEME": D(20000)}


def test_a_row_printed_with_no_amount_states_its_line() -> None:
    """A blank insurance row is the customer's own insurance, said by the page; TCS is not
    due on Rs 9,99,999 or less; Document Intelligence's rows without an amount count."""
    rows = [{"particulars_raw": "Vehicle cost", "debit_amount": 900000},
            {"particulars_raw": "Insurance amount", "debit_amount": None},
            {"particulars_raw": "Other Discount (if any)", "credit_amount": 5000}]
    fields = {"line_items": rows, "rows_without_amount": [{"label": "Accessories", "section": "charges"}]}
    stated = module.lines_stated(fields, module.read_statement(rows))
    assert stated == frozenset(module.STATED_LINES)
    # without those rows the same page states neither
    bare = {"line_items": [rows[0], rows[2]]}
    assert module.lines_stated(bare, module.read_statement(bare["line_items"])) == {"ex_showroom", "tcs", "discounts"}


def test_the_box_ticked_under_insurance_details_states_the_insurance() -> None:
    """UTK-RM-261030-007's page: the insurance row blank and "Self" ticked."""
    rows = [{"particulars_raw": "Ex Showroom", "debit_amount": 1011500}]
    read = module.read_statement(rows)
    assert "insurance" not in module.lines_stated({"line_items": rows}, read)
    assert "insurance" in module.lines_stated({"line_items": rows, "insurance_arranged_by": "SELF"}, read)
    assert "insurance" in module.lines_stated({"line_items": rows, "insurance_arranged_by": '"IN_HOUSE"'}, read)


def test_a_discount_box_row_with_no_amount_states_the_discounts() -> None:
    rows = [{"particulars_raw": "Vehicle cost", "debit_amount": 900000}]
    fields = {"line_items": rows, "rows_without_amount": [{"label": "Scheme", "section": "discounts"},
                                                          {"label": "Other", "section": "discounts"}]}
    assert "discounts" in module.lines_stated(fields, module.read_statement(rows))
    # "Other" outside the box names no discount
    outside = {"line_items": rows, "rows_without_amount": [{"label": "Other", "section": "charges"}]}
    assert "discounts" not in module.lines_stated(outside, module.read_statement(rows))


def test_the_dms_printout_still_never_stands_while_an_ndc_form_is_on_file() -> None:
    printout = [{"particulars_raw": "Ex-Showroom", "debit_amount": 1016949.15},
                {"particulars_raw": "TCS", "debit_amount": 12000},
                {"particulars_raw": "Insurance", "debit_amount": 40000},
                {"particulars_raw": "Accessories", "debit_amount": 5000},
                {"particulars_raw": "Scheme Discount", "credit_amount": 16949},
                {"particulars_raw": "Round Off", "debit_amount": 0.15}]
    ndc, dms = _doc(THIN), _doc(printout, minutes=30)
    _, copies = module.combine_statements([ndc, dms])
    assert copies.primary is ndc[0]


def test_merging_the_discount_box_twice_adds_nothing() -> None:
    fields = {"line_items": [{"particulars_raw": "Vehicle cost", "debit_amount": 1011500}],
              "discount_details": [{"label": "Scheme", "amount": 18000}, {"label": "Other", "amount": 7000}]}
    merged = {**fields, "line_items": [*fields["line_items"], *module._discount_detail_rows(fields)]}
    assert len(merged["line_items"]) == 3
    assert module._discount_detail_rows(merged) == []
