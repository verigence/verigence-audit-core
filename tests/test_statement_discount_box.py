"""The rows of the NDC's own discount box are discounts, named by one word
(product owner 2026-12-01: "discount 18000 and 5000 are coming ... total
discount is showing only 18000", "excess amount not shown"). The two bookings
he raised, as their NDC copies were read on that day. Pure: no database."""
from __future__ import annotations

from decimal import Decimal as D

from audit_core import uc03_account_statement as module


def _read(fields: dict) -> module.StatementRead:
    """As load_ledger_documents hands a copy to the reader."""
    return module.read_statement([*module.line_rows(fields["line_items"]), *module._discount_detail_rows(fields)])


# UTK-RM-261030-009 (Ghanashyam Mahanta), Utkal's cost-sheet form of the NDC.
GHANASHYAM = {
    "line_items": [
        {"particulars_raw": "Ex Showroom", "debit_amount": 1011500},
        {"particulars_raw": "Registration", "debit_amount": 3685},
        {"particulars_raw": "Insurance", "debit_amount": 30556},
        {"particulars_raw": "RSA", "debit_amount": 940},
        {"particulars_raw": "Accessories", "debit_amount": 5140},
        {"particulars_raw": "Fast Tag", "debit_amount": 500},
        {"particulars_raw": "Other Permit", "debit_amount": 6500},
        {"particulars_raw": "Cash", "credit_amount": 127000},
        {"particulars_raw": "Online transfer", "credit_amount": 72150},
        {"particulars_raw": "Bank DO", "credit_amount": 836660},
    ],
    "discount_details": [{"label": "Scheme", "amount": 18000}, {"label": "Accessory", "amount": 5000}],
    "discount_value": "23000",
}
# UTK-RM-261030-007 (Manoj Kumar Mahanta), the same form.
MANOJ = {
    "line_items": [
        {"particulars_raw": "Ex Showroom", "debit_amount": 1011500},
        {"particulars_raw": "Registration", "debit_amount": 3685},
        {"particulars_raw": "RSA", "debit_amount": 940},
        {"particulars_raw": "Accessories", "debit_amount": 5140},
        {"particulars_raw": "Other permit", "debit_amount": 6500},
        {"particulars_raw": "Online transfer", "credit_amount": 211000},
        {"particulars_raw": "Bank DO", "credit_amount": 800000},
    ],
    "discount_details": [{"label": "Scheme", "amount": 18000}, {"label": "Other", "amount": 7000}],
    "discount_value": "25000",
}


def test_scheme_and_other_in_the_box_are_the_consumer_offer_and_the_dealers_discount() -> None:
    """Read as one "other discount" of Rs 25,000 the two had no entitlement to
    be judged by, so no excess was shown on either."""
    read = _read(MANOJ)
    assert read.discounts == {"CASH_DISCOUNT": D(18000), "ADDITIONAL_DISCOUNT": D(7000)}
    assert sum(read.components.values()) - sum(read.discounts.values()) == D(1002765)  # the NDC's net value


def test_accessory_in_the_box_is_the_free_accessories_never_the_accessories_charge() -> None:
    """Read as a second accessories charge it disagreed with the Rs 5,140 billed:
    the charge and the Rs 5,000 given against it both left the Deal."""
    read = _read(GHANASHYAM)
    assert read.discounts == {"CASH_DISCOUNT": D(18000), module.FREE_ACCESSORIES_KEY: D(5000)}
    assert read.components["accessories_cost"] == D(5140)
    assert read.conflicts == []
    assert sum(read.discounts.values()) == D(23000)  # the box's printed total
    assert sum(read.components.values()) - sum(read.discounts.values()) == D(1035821)  # the NDC's net value


def test_a_box_row_that_repeats_a_named_row_is_not_counted_again() -> None:
    """Live, 8 copies: "Scheme Discount" / "Other Discount (if any)" among the
    rows and "Scheme" / "Other" in the box, the same amounts, counted twice."""
    fields = {
        "line_items": [
            {"particulars_raw": "Vehicle cost", "debit_amount": 1011500},
            {"particulars_raw": "Scheme Discount", "credit_amount": 18000},
            {"particulars_raw": "Other Discount (if any)", "credit_amount": 7000},
        ],
        "discount_details": [{"label": "Scheme", "amount": 18000}, {"label": "Other", "amount": 7000}],
    }
    assert module._discount_detail_rows(fields) == []
    assert _read(fields).discounts == {"CASH_DISCOUNT": D(18000), "ADDITIONAL_DISCOUNT": D(7000)}


def test_one_word_names_a_discount_only_inside_the_box() -> None:
    """Outside the box "Accessories" is the charge and "Other" names nothing."""
    rows = [{"particulars_raw": "Vehicle cost", "debit_amount": 900000},
            {"particulars_raw": "Accessories", "debit_amount": 5000},
            {"particulars_raw": "Other", "credit_amount": 7000}]
    read = module.read_statement(rows)
    assert read.components["accessories_cost"] == D(5000)
    assert read.discounts == {}
    assert module.discount_named("OTHER") is None
    assert module.discount_named("OTHER", boxed=True) == "ADDITIONAL_DISCOUNT"
    assert module.discount_named("CORPORATE", boxed=True) == "CORPORATE_PRIVILEGE"


def test_a_box_row_under_a_name_no_benefit_has_is_still_the_other_discount() -> None:
    fields = {"line_items": [{"particulars_raw": "Vehicle cost", "debit_amount": 1100000}],
              "discount_details": [{"label": "Loyalty", "amount": 20000}, {"label": "Other", "amount": 7000}]}
    assert _read(fields).discounts == {"OTHER_SCHEME": D(20000), "ADDITIONAL_DISCOUNT": D(7000)}


def test_merging_the_discount_box_twice_adds_nothing() -> None:
    fields = {"line_items": [{"particulars_raw": "Vehicle cost", "debit_amount": 1011500}],
              "discount_details": [{"label": "Scheme", "amount": 18000}, {"label": "Other", "amount": 7000}]}
    merged = {**fields, "line_items": [*fields["line_items"], *module._discount_detail_rows(fields)]}
    assert len(merged["line_items"]) == 3
    assert module._discount_detail_rows(merged) == []
