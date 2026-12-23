"""The customer's name on the Intimations screen (product owner 2026-12-23: Utkal's deliveries showed none)."""
from __future__ import annotations

import pytest

from audit_core import uc03_p2_dms_dumps as d
from audit_core import uc03_p2_dms_intimations as m


@pytest.mark.parametrize("heading", ["CUSTOMER NAME", "NAME OF CUSTOMER", "CUSTOMER'S NAME", "CUSTOMER", "PARTY NAME"])
def test_each_name_heading_is_read(heading: str) -> None:
    columns = d._columns(["DELIVERY DATE", heading, "CONT NO", "CHASSIS NO"], d._DELIVERY_COLUMNS,
                         [("2026-12-02", "Asha Rao", "9000000001", "T5L00001")])
    assert columns["customer_name"] == 1 and columns["mobile"] == 2


def test_the_name_shown() -> None:
    assert m.name_to_show({"customer_name": "Asha Rao", "journey_customer_name": "Other"}) == "Asha Rao"
    row = {"customer_name": None, "raw_unnamed": {"NAME OF CUSTOMER": "Bina Das"}, "journey_customer_name": "Other"}
    assert m.name_to_show(row) == "Bina Das"
    assert m.name_to_show({**row, "raw_unnamed": '{"NAME OF CUSTOMER": "Bina Das"}'}) == "Bina Das"
    # A name column that holds phones is not a name; the matched Journey's is next.
    assert m.name_to_show({**row, "raw_unnamed": {"CX NAME": "9000000001"}}) == "Other"
    assert m.name_to_show({"customer_name": " ", "raw_unnamed": {}}) is None


def test_a_name_filled_in_is_found_by_search_and_leaves_the_mark_as_it_was() -> None:
    row = {"dump_kind": d.DELIVERY, "customer_name": None, "chassis": "T5L00001", "mobile": None,
           "raw_unnamed": {"NAME OF CUSTOMER": "Bina Das"}}
    assert m._matches(row, "bina")
    assert m.row_key(d.DELIVERY, row) == "CH:T5L00001"
