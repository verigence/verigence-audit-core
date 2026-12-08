"""Which Journeys are deliveries, and on what date -- for every Analytics report (2026-12-08).

Product owner 2026-12-08: "there is lot of variance between the number of deliveries shown in
verigence and in analytics". Found that day on Mahindra Orissa: the Journey list shows 1,999
deliveries and the Dealer principal view 1,993 (the list also counts six cancelled or duplicate
bookings), but the Sales analytics reports showed 1,547 "delivered" and 2,109 "delivery
started" -- they still read the recorded delivery date and the Delivery stage row.

So every Analytics fact now takes its delivery from here, as the Journey list does
(``uc03_p2_journey_views``, product owner 2026-11-21 / 2026-11-27: "rules for what is a
booking vs a delivery should be the same across all screens and reports"):

Delivery       the one delivery rule (``uc03_delivery_start``): the vehicle's own VIN / chassis
               number is on the Journey, or a Reviewer completed the delivery. Never the
               Delivery stage row (it opens within minutes of a booking upload).
Delivery date  the gate pass's delivery date, else the recorded delivery date, else the day the
               delivery was started. A date before the programme's floor or after today is a
               misread and gives way to the next.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import Connection, text

from audit_core.uc03_delivery_start import delivery_started_ids
from audit_core.uc03_p2_dates import parse_extracted_date, programme_date_floor

GATE_PASS, RECORDED, STARTED = "GATE_PASS", "RECORDED", "STARTED"

_GATE_PASS_DATES_SQL = """
    SELECT f.journey_id, f.effective_value #>> '{}' AS value
    FROM auditcore.journey_document_extracted_fields f
    JOIN auditcore.evidence e
      ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id
     AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE'
    WHERE f.tenant_id = :t AND f.field_key = 'delivery_date' AND e.document_type_key = 'gate_pass'
      AND f.effective_value IS NOT NULL
    ORDER BY f.journey_id, e.linked_at_utc DESC NULLS LAST
"""

_DELIVERY_ROWS_SQL = """
    SELECT j.journey_id,
           (SELECT max(CAST(x.actual_delivered_at AS date)) FROM auditcore.deliveries x
             WHERE x.tenant_id = j.tenant_id AND x.journey_id = j.journey_id) AS recorded,
           CAST(COALESCE(
             (SELECT min(s.first_started_at_utc) FROM auditcore.journey_stage_states s
               WHERE s.tenant_id = j.tenant_id AND s.journey_id = j.journey_id AND s.stage_code = 'DELIVERY'),
             j.created_at_utc) AT TIME ZONE COALESCE(p.timezone_name, 'Asia/Kolkata') AS date) AS started
    FROM auditcore.journeys j
    LEFT JOIN auditcore.projects p ON p.tenant_id = j.tenant_id
    WHERE j.tenant_id = :t
"""


def usable_day(value: Any, *, floor: date, today: date) -> date | None:
    day = value if isinstance(value, date) and not isinstance(value, datetime) else parse_extracted_date(value)
    return day if day is not None and floor <= day <= today else None


def delivery_facts(
    connection: Connection, *, tenant_id: str, journey_ids: list[str], today: date,
) -> dict[str, tuple[date | None, str | None]]:
    """Journey id -> (delivery date, its source) for the Journeys that are deliveries."""
    delivered = delivery_started_ids(connection, tenant_id=tenant_id, journey_ids=journey_ids)
    if not delivered:
        return {}
    floor = programme_date_floor() or date(1900, 1, 1)
    gate_pass: dict[str, date] = {}
    for r in connection.execute(text(_GATE_PASS_DATES_SQL), {"t": tenant_id}).mappings():
        jid = str(r["journey_id"])
        if jid in delivered and jid not in gate_pass and (
                day := usable_day(r["value"], floor=floor, today=today)) is not None:
            gate_pass[jid] = day
    out: dict[str, tuple[date | None, str | None]] = {}
    for r in connection.execute(text(_DELIVERY_ROWS_SQL), {"t": tenant_id}).mappings():
        jid = str(r["journey_id"])
        if jid not in delivered:
            continue
        out[jid] = (None, None)
        for source, day in ((GATE_PASS, gate_pass.get(jid)),
                            (RECORDED, usable_day(r["recorded"], floor=floor, today=today)),
                            (STARTED, usable_day(r["started"], floor=date(1900, 1, 1), today=today))):
            if day is not None:
                out[jid] = (day, source)
                break
    return out
