"""A value in use on an NDC copy that is not the reading and that no person corrected is
judged again by the form's printed totals; a person's correction is never touched (2 Dec 2026)."""
from __future__ import annotations

import json
from decimal import Decimal as D

import pytest
from conftest import delete_tenant_data
from p2_support import add_extracted_field, add_page, create_p2_journey, database_engine
from sqlalchemy import text
from test_uc03_account_statement import _ledger, _set_policy, _sync

from audit_core.db import set_tenant_context
from audit_core.uc03_deal_source_policy import POLICY_ACCOUNT_STATEMENT
from audit_core.uc03_statement_reading_in_use import (
    SWITCH,
    copies_not_on_the_reading,
    run,
)

# In small: charges 8,57,565 = Total Cost; payments 8,16,565 and discounts of 41,000 = Total Receipts.
ROWS = [
    {"particulars_raw": "Vehicle cost", "debit_amount": 852000},
    {"particulars_raw": "Accessories", "debit_amount": 5565},
    {"particulars_raw": "Finance D/O", "credit_amount": 816565},
]
# Two rows of the box under one name (live: UTK-PP-261023-008).
BOX = [{"label": "Scheme Discount", "amount": 18000}, {"label": "Other Discount (if any)", "amount": 7000},
       {"label": "Other Discount (if any)", "amount": 16000}]


@pytest.fixture
def journey():
    engine = database_engine()
    created = create_p2_journey(engine, prefix="ndcuse")
    try:
        yield created
    finally:
        delete_tenant_data(engine, created.tenant_id)
        engine.dispose()


def _ndc(journey, *, total_receipts: str = "857565"):
    _set_policy(journey, POLICY_ACCOUNT_STATEMENT)
    document_id, _ = _ledger(journey, ROWS)
    for key, value in (("discount_details", BOX), ("total_cost", "857565"), ("total_receipts", total_receipts)):
        add_extracted_field(journey, di_document_id=document_id, field_key=key, value=value,
                            document_type="customer_ledger")
    add_page(journey, status="READY", di_document_id=document_id)
    _sync(journey)
    return document_id


def _put_in_use(journey, document_id, field: str, value, *, actor: str | None) -> None:
    """Another value in use than the reading: marked as a correction by ``actor``, or (None)
    not marked at all."""
    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        c.execute(text("UPDATE auditcore.journey_document_extracted_fields SET effective_value = CAST(:v AS jsonb), "
                       "modified_value = CASE WHEN :marked THEN CAST(:v AS jsonb) END, is_modified = :marked, "
                       "modified_by_actor_id = :a, modified_at_utc = CASE WHEN :marked THEN now() END "
                       "WHERE tenant_id = :t AND journey_id = :j AND di_document_id = :d AND field_key = :k"),
                  {"v": json.dumps(value), "a": actor, "marked": actor is not None, "t": journey.tenant_id,
                   "j": journey.journey_id, "d": document_id, "k": field})
    _sync(journey)


def _field(journey, document_id, field: str) -> dict:
    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        return dict(c.execute(text("SELECT effective_value, modified_value, is_modified FROM "
                                   "auditcore.journey_document_extracted_fields WHERE tenant_id = :t AND journey_id = :j "
                                   "AND di_document_id = :d AND field_key = :k"),
                              {"t": journey.tenant_id, "j": journey.journey_id, "d": document_id, "k": field}).mappings().one())


def _discounts(journey) -> D:
    from audit_core.uc03_p2_journey360 import deal

    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        return D((deal(c, tenant_id=journey.tenant_id, journey_id=journey.journey_id)["summary"]["discounts"]["current"]) or 0)


def test_a_value_the_system_wrote_gives_way_to_a_reading_that_adds_up(journey) -> None:
    document_id = _ndc(journey)
    assert _discounts(journey) == D(41000)  # the two rows under one name both count
    _put_in_use(journey, document_id, "discount_details", "25000", actor="SYSTEM")
    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        [item] = copies_not_on_the_reading(c, journey.tenant_id)
    assert (item["decision"], item["gapWithTheReading"], item["fields"]) == (SWITCH, D(0), ["discount_details"])
    assert item["gapInUse"] > 0

    dry = run(journey.engine, journey.tenant_id, "test", commit=False)
    assert dry["switched"] == 0 and _field(journey, document_id, "discount_details")["effective_value"] == "25000"

    done = run(journey.engine, journey.tenant_id, "test", commit=True)
    assert (done["switched"], done["failed"]) == (1, 0)
    field = _field(journey, document_id, "discount_details")
    assert field["effective_value"] == BOX and field["modified_value"] is None and field["is_modified"] is False
    assert _discounts(journey) == D(41000)
    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        log = c.execute(text("SELECT change_reason, actor_id, previous_value, new_value FROM "
                             "auditcore.journey_field_change_log WHERE tenant_id = :t AND journey_id = :j"),
                        {"t": journey.tenant_id, "j": journey.journey_id}).mappings().one()
        assert copies_not_on_the_reading(c, journey.tenant_id) == []
    assert (log["change_reason"], log["actor_id"], log["previous_value"], log["new_value"]) == (
        "RESYNC_OVERWRITE", "SYSTEM:test", "25000", BOX)


def test_a_persons_correction_is_never_touched(journey) -> None:
    """Product owner 2026-11-30: "lets not change anything in NDC correction which are done in person"."""
    document_id = _ndc(journey)
    _put_in_use(journey, document_id, "discount_details", "25000", actor="pc-1")
    report = run(journey.engine, journey.tenant_id, "test", commit=True)
    assert report["items"] == [] and report["switched"] == 0
    field = _field(journey, document_id, "discount_details")
    assert field["effective_value"] == "25000" and field["is_modified"] is True


def test_an_earlier_reading_left_in_use_gives_way_and_a_persons_field_beside_it_stays(journey) -> None:
    """Live: UTK-SU-261101-001 -- the lines in use were an earlier reading with no discount
    row, and a person had emptied the discount box."""
    document_id = _ndc(journey)
    _put_in_use(journey, document_id, "discount_details", [], actor="reviewer-1")
    with journey.engine.begin() as c:  # the reading names the discounts among its lines
        set_tenant_context(c, journey.tenant_id)
        c.execute(text("UPDATE auditcore.journey_document_extracted_fields SET extracted_value = CAST(:v AS jsonb) "
                       "WHERE tenant_id = :t AND journey_id = :j AND di_document_id = :d AND field_key = 'line_items'"),
                  {"v": json.dumps([*ROWS, {"particulars_raw": "Scheme Discount", "credit_amount": 18000},
                                    {"particulars_raw": "Other Discount (if any)", "credit_amount": 23000}]),
                   "t": journey.tenant_id, "j": journey.journey_id, "d": document_id})
    _sync(journey)
    assert _discounts(journey) == D(0)
    done = run(journey.engine, journey.tenant_id, "test", commit=True)
    assert (done["switched"], done["decisions"]) == (1, {SWITCH: 1})
    assert done["items"][0]["fields"] == ["line_items"] and done["items"][0]["correctedByAPerson"] == ["discount_details"]
    assert _field(journey, document_id, "discount_details")["effective_value"] == []
    assert _discounts(journey) == D(41000)


def test_the_value_in_use_stays_when_the_reading_does_not_add_up_either(journey) -> None:
    document_id = _ndc(journey, total_receipts="860000")
    _put_in_use(journey, document_id, "discount_details", "25000", actor="SYSTEM")
    report = run(journey.engine, journey.tenant_id, "test", commit=True)
    assert report["switched"] == 0 and report["decisions"] == {"SKIP_READING_DOES_NOT_ADD_UP_EITHER": 1}
    assert _field(journey, document_id, "discount_details")["effective_value"] == "25000"
