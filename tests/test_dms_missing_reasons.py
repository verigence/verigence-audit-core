"""Why a DMS row is "Not in Verigence" (product owner 2026-11-28): uploaded under another
dealership, the customer's second DMS booking, two Journeys of one customer, or not uploaded."""
from __future__ import annotations

import json
from uuid import uuid4

import pytest
from conftest import delete_tenant_data
from p2_support import add_read_value, create_p2_journey, database_engine
from sqlalchemy import text

from audit_core import uc03_p2_dms_dumps as m
from audit_core.db import set_tenant_context
from audit_core.uc03_p2_dms_reports import missing_words


@pytest.fixture
def journey():
    engine = database_engine()
    created = create_p2_journey(engine, prefix="dmsw")
    yield created
    delete_tenant_data(engine, created.tenant_id)


def _dealer(journey) -> str:
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        return str(connection.execute(text(
            "INSERT INTO auditcore.dealers (tenant_id, dealer_code, dealer_name) VALUES (:t, :c, 'Other Dealer') "
            "RETURNING dealer_id"), {"t": journey.tenant_id, "c": f"OD-{uuid4().hex[:6]}"}).scalar_one())


def _store(journey, dealer_id: str, rows: list[dict]) -> str:
    dump_id = str(uuid4())
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(text("""
            INSERT INTO auditcore.p2_dms_dumps (tenant_id, dump_id, dump_kind, dealer_id, business_date, period_month,
              file_name, file_format, row_count, uploaded_by)
            VALUES (:t, :id, 'BOOKING', :d, CURRENT_DATE, date_trunc('month', CURRENT_DATE - 1)::date, 'f.xlsx', 'X', :n, 'tl')
        """), {"t": journey.tenant_id, "id": dump_id, "d": dealer_id, "n": len(rows)})
        for n, row in enumerate(rows, start=1):
            connection.execute(text("""
                INSERT INTO auditcore.p2_dms_dump_rows (tenant_id, dump_id, row_no, dump_kind, dealer_id, booking_number,
                  customer_name, mobile, event_date, raw)
                VALUES (:t, :id, :n, 'BOOKING', :d, :b, :c, :m, CURRENT_DATE - CAST(:back AS integer), CAST(:raw AS jsonb))
            """), {"t": journey.tenant_id, "id": dump_id, "n": n, "d": dealer_id, "b": row.get("booking_number"),
                   "c": row.get("customer_name"), "m": row.get("mobile"), "back": row.get("days_back", 1),
                   "raw": json.dumps({})})
    return dump_id


def _reasons(journey, dump_id: str) -> dict[int, tuple]:
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        m.match_dump(connection, tenant_id=journey.tenant_id, dump_id=dump_id)
        return {r["row_no"]: (r["outcome"], r["missing_reason"], r["missing_detail"]) for r in connection.execute(text(
            "SELECT row_no, outcome, missing_reason, missing_detail FROM auditcore.p2_dms_dump_rows "
            "WHERE tenant_id = :t AND dump_id = :id ORDER BY row_no"), {"t": journey.tenant_id, "id": dump_id}).mappings()}


def test_a_booking_on_a_journey_of_another_dealership_says_so(journey) -> None:
    add_read_value(journey, field_key="booking_reference_number", value="B-13455387")
    other = _dealer(journey)
    reasons = _reasons(journey, _store(journey, other, [
        {"booking_number": "B-13455387", "customer_name": "Someone Filed Elsewhere"},
        {"booking_number": "B-13400001", "customer_name": "Nobody Uploaded"},
    ]))
    assert reasons[1][:2] == (m.MISSING, "OTHER_DEALERSHIP") and "O" in reasons[1][2]
    assert reasons[2][:2] == (m.MISSING, "NOT_UPLOADED")
    assert missing_words("OTHER_DEALERSHIP", reasons[1][2]).startswith("Uploaded under another dealership: ")
    assert missing_words("NOT_UPLOADED", None) == "Not in Verigence"


def test_the_customers_second_dms_booking_points_at_the_one_journey(journey) -> None:
    add_read_value(journey, field_key="booking_reference_number", value="B-13455387")
    add_read_value(journey, field_key="customer_phone", value="9876543210")
    reasons = _reasons(journey, _store(journey, str(journey.dealer_id), [
        {"booking_number": "B-13455387", "customer_name": "P2 Customer", "mobile": "9876543210", "days_back": 3},
        {"booking_number": "B-13460000", "customer_name": "P2 Customer", "mobile": "9876543210", "days_back": 1},
    ]))
    assert reasons[1][0] == m.MATCHED
    assert reasons[2][:2] == (m.MISSING, "SECOND_BOOKING")
