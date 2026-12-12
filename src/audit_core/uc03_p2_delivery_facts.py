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
Delivery date  the one rule of the Journey list (uc03_p2_journey_views.DELIVERY_DATE_SQL, product
               owner 2026-12-12: "All the deliveries in the system should have date mapped with
               Gate pass"): the gate pass, else the DMS delivery dump, else the NDC, else the
               recorded delivery date, else the latest receipt, else the day the delivery was
               started. Until 12 Dec this module kept a rule of its own (gate pass, recorded,
               started).
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import Connection, text

from audit_core.uc03_p2_dates import programme_date_floor

GATE_PASS, DMS, NDC, RECORDED, RECEIPT, STARTED = "GATE_PASS", "DMS", "NDC", "RECORDED", "RECEIPT", "STARTED"


def delivery_facts(
    connection: Connection, *, tenant_id: str, journey_ids: list[str], today: date,
) -> dict[str, tuple[date | None, str | None]]:
    """Journey id -> (delivery date, its source) for the Journeys that are deliveries."""
    from audit_core.uc03_p2_journey_views import DELIVERY_DATE_SQL

    if not journey_ids:
        return {}
    floor = programme_date_floor() or date(1900, 1, 1)
    rows = connection.execute(text(f"""
        SELECT j.journey_id, picked FROM auditcore.journeys j
        CROSS JOIN LATERAL (SELECT {DELIVERY_DATE_SQL} AS picked) dv
        WHERE j.tenant_id = :t AND j.journey_id = ANY(CAST(:ids AS uuid[])) AND dv.picked IS NOT NULL
    """), {"t": tenant_id, "ids": [str(j) for j in journey_ids], "date_floor": floor,
           "timezone": "Asia/Kolkata"}).all()
    out: dict[str, tuple[date | None, str | None]] = {}
    for jid, picked in rows:
        source, _, day = str(picked).partition(":")
        out[str(jid)] = (date.fromisoformat(day) if day else None, source or None)
    return out
