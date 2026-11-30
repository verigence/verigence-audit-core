"""An NDC copy a person's correction stopped adding up gets its reading back (2026-11-30)."""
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
from audit_core.uc03_statement_correction_restore import RESTORE, corrected_copies, run

# In small: charges 8,57,565 = Total Cost; payments 8,16,565 and discounts of 41,000 = Total Receipts.
ROWS = [
    {"particulars_raw": "Vehicle cost", "debit_amount": 852000},
    {"particulars_raw": "Accessories", "debit_amount": 5565},
    {"particulars_raw": "Finance D/O", "credit_amount": 816565},
]
DISCOUNTS = [{"label": "Scheme Discount", "amount": 18000}, {"label": "Other Discount (if any)", "amount": 23000}]


@pytest.fixture
def journey():
    engine = database_engine()
    created = create_p2_journey(engine, prefix="ndcfix")
    try:
        yield created
    finally:
        delete_tenant_data(engine, created.tenant_id)
        engine.dispose()


def _ndc(journey, *, total_receipts: str = "857565"):
    _set_policy(journey, POLICY_ACCOUNT_STATEMENT)
    document_id, _ = _ledger(journey, ROWS)
    for key, value in (("discount_details", DISCOUNTS), ("total_cost", "857565"), ("total_receipts", total_receipts)):
        add_extracted_field(journey, di_document_id=document_id, field_key=key, value=value,
                            document_type="customer_ledger")
    add_page(journey, status="READY", di_document_id=document_id)
    _sync(journey)
    return document_id


def _correct(journey, document_id, field: str, value) -> None:
    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        c.execute(text("UPDATE auditcore.journey_document_extracted_fields SET modified_value = CAST(:v AS jsonb), "
                       "effective_value = CAST(:v AS jsonb), is_modified = true, modified_by_actor_id = 'pc-1', "
                       "modified_at_utc = now() WHERE tenant_id = :t AND journey_id = :j AND di_document_id = :d "
                       "AND field_key = :k"),
                  {"v": json.dumps(value), "t": journey.tenant_id, "j": journey.journey_id, "d": document_id, "k": field})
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


def test_the_reading_is_put_back_where_the_correction_stopped_the_ndc_adding_up(journey) -> None:
    document_id = _ndc(journey)
    assert _discounts(journey) == D(41000)
    # The discount rows replaced by one figure (live: UTK-PP-261023-008).
    _correct(journey, document_id, "discount_details", "25000")
    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        [item] = corrected_copies(c, journey.tenant_id)
    assert (item["decision"], item["gapAsRead"], item["gapAsCorrected"], item["fields"]) == (
        RESTORE, D(0), D(41000), ["discount_details"])

    dry = run(journey.engine, journey.tenant_id, "test", commit=False)
    assert dry["restored"] == 0 and _field(journey, document_id, "discount_details")["is_modified"] is True

    done = run(journey.engine, journey.tenant_id, "test", commit=True)
    assert (done["restored"], done["failed"]) == (1, 0)
    field = _field(journey, document_id, "discount_details")
    assert field["effective_value"] == DISCOUNTS and field["modified_value"] is None and field["is_modified"] is False
    assert _discounts(journey) == D(41000)
    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        log = c.execute(text("SELECT change_reason, actor_id, previous_value, new_value FROM "
                             "auditcore.journey_field_change_log WHERE tenant_id = :t AND journey_id = :j"),
                        {"t": journey.tenant_id, "j": journey.journey_id}).mappings().one()
        assert corrected_copies(c, journey.tenant_id) == []
    assert (log["change_reason"], log["actor_id"], log["previous_value"], log["new_value"]) == (
        "RESYNC_OVERWRITE", "SYSTEM:test", "25000", DISCOUNTS)


def test_a_correction_is_left_alone_when_the_reading_does_not_add_up_either(journey) -> None:
    """Nothing says the reading is the right one: the person's value stays."""
    document_id = _ndc(journey, total_receipts="860000")
    _correct(journey, document_id, "discount_details", "25000")
    report = run(journey.engine, journey.tenant_id, "test", commit=True)
    assert report["restored"] == 0 and report["decisions"] == {"SKIP_READING_DOES_NOT_ADD_UP_EITHER": 1}
    assert _field(journey, document_id, "discount_details")["effective_value"] == "25000"


def test_a_correction_that_makes_the_ndc_add_up_is_left_alone(journey) -> None:
    document_id = _ndc(journey, total_receipts="841565")
    _correct(journey, document_id, "discount_details", [{"label": "Scheme Discount", "amount": 25000}])
    report = run(journey.engine, journey.tenant_id, "test", commit=True)
    assert report["restored"] == 0 and report["decisions"] == {"SKIP_ADDS_UP_AS_CORRECTED": 1}
