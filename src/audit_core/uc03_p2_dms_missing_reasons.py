"""Why a DMS row is "Not in Verigence" (product owner 2026-11-28).

Bookings uploaded in Verigence showed "not uploaded" in the DMS report. Of 444 booking rows
"Not in Verigence" on the latest dumps of 28 Nov: 225 were on no Journey at all, about 30
were on a Journey filed under another dealership (the match looks within the dump's own
dealership), about 30 were the customer's second DMS booking beside one Journey, 7 were behind
two Journeys of one customer, and the rest had a same-name Journey that did not agree on
the date or was another DMS row's. "lets do it": each such row says why, the first reason
that holds, in this order:

  OTHER_DEALERSHIP      the row's OTF / B-number, enquiry number or chassis -- or its mobile with
                        the customer's name -- is on a Journey of another dealership of the Project
  SECOND_BOOKING        (booking) another row of the dump with the customer's mobile -- or, with
                        none, name -- booked within SECOND_BOOKING_DAYS, has the one Journey; the
                        DMS has two bookings, Verigence one
  DUPLICATE_JOURNEYS    two or more Journeys of this dealership name the customer and none is
                        another row's: uploaded twice, the match does not choose
  SAME_NAME_OTHER_DATE  one Journey names the customer but its booking is more than the match's
                        days from the DMS booking (or has no date)
  MOBILE_OTHER_NAME     a Journey has the row's mobile under another customer's name
  SAME_NAME_MATCHED     the Journeys naming the customer are other rows' -- likely another
                        customer of the same name
  NOT_UPLOADED          none of these: no Journey has it

Reasons are words for the person reading the report; the row stays "Not in Verigence" and
the counting rules do not change.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

SECOND_BOOKING_DAYS = 7

OTHER_DEALERSHIP = "OTHER_DEALERSHIP"
SECOND_BOOKING = "SECOND_BOOKING"
DUPLICATE_JOURNEYS = "DUPLICATE_JOURNEYS"
SAME_NAME_OTHER_DATE = "SAME_NAME_OTHER_DATE"
MOBILE_OTHER_NAME = "MOBILE_OTHER_NAME"
SAME_NAME_MATCHED = "SAME_NAME_MATCHED"
NOT_UPLOADED = "NOT_UPLOADED"

REASON_LABELS = {
    OTHER_DEALERSHIP: "Uploaded under another dealership",
    SECOND_BOOKING: "Customer's other DMS booking is on this Journey; this booking not on file (or a rebooking)",
    DUPLICATE_JOURNEYS: "Uploaded twice (two Journeys); match can't choose",
    SAME_NAME_OTHER_DATE: "Same-name Journey, booking date differs",
    MOBILE_OTHER_NAME: "Same mobile, different customer name",
    SAME_NAME_MATCHED: "Same-name Journey is another DMS row's",
    NOT_UPLOADED: "Not uploaded",
}


def _refs(connection: Connection, tenant_id: str, journeys: set[str]) -> dict[str, dict[str, Any]]:
    if not journeys:
        return {}
    rows = connection.execute(text("""
        SELECT CAST(j.journey_id AS text) AS id, j.journey_reference, d.dealer_name, o.outlet_name
        FROM auditcore.journeys j
        JOIN auditcore.dealers d ON d.tenant_id = j.tenant_id AND d.dealer_id = j.dealer_id
        LEFT JOIN auditcore.dealer_outlets o ON o.tenant_id = j.tenant_id AND o.outlet_id = j.outlet_id
        WHERE j.tenant_id = :t AND CAST(j.journey_id AS text) = ANY(:ids)
    """), {"t": tenant_id, "ids": sorted(journeys)}).mappings()
    return {r["id"]: dict(r) for r in rows}


def missing_reasons(connection: Connection, *, tenant_id: str, kind: str, dealer_id: UUID, index: Any,
                    rows: list[dict[str, Any]], updates: list[dict[str, Any]],
                    build_index: Callable[..., Any]) -> dict[int, tuple[str, str | None, str | None]]:
    """{row_no: (reason, detail, related journey id)} for the rows left MISSING."""
    from audit_core.uc03_enquiry_number import enquiry_key
    from audit_core.uc03_p2_dms_dumps import (
        BOOKING,
        MISSING,
        _named,
        chassis_key,
        days_apart,
        dms_enquiry_number,
        mobile_key,
        strong_booking_keys,
    )

    by_no = {r["row_no"]: r for r in rows}
    missing = [u["n"] for u in updates if u["o"] == MISSING]
    if not missing:
        return {}
    taken = {str(u["j"]) for u in updates if u.get("j")}
    matched_rows = [(by_no[u["n"]], str(u["j"])) for u in updates if u.get("j") and u["n"] in by_no]

    others: dict[str, Any] = {}

    def other_indexes() -> dict[str, Any]:
        if not others:
            for (d,) in connection.execute(text("SELECT dealer_id FROM auditcore.dealers WHERE tenant_id = :t"),
                                           {"t": tenant_id}):
                if str(d) != str(dealer_id):
                    others[str(d)] = build_index(connection, tenant_id=tenant_id, dealer_id=d)
        return others

    found: dict[int, tuple[str, set[str], Any]] = {}
    for n in missing:
        row = by_no[n]
        name, day, mobile = row.get("customer_name"), row.get("event_date"), mobile_key(row.get("mobile"))
        keys = strong_booking_keys(row.get("booking_number"), row.get("dms_booking_number"))
        enquiry = enquiry_key(dms_enquiry_number(row)) if kind == BOOKING else None
        chassis = chassis_key(row.get("chassis"))
        # 1. On a Journey of another dealership of the Project.
        elsewhere: set[str] = set()
        for ix in other_indexes().values():
            hits = set().union(*(ix.by_ref.get(k, set()) for k in keys)) if keys else set()
            if enquiry:
                hits |= ix.by_enquiry.get(enquiry, set())
            if chassis:
                hits |= ix.by_chassis.get(chassis, set())
            if mobile and name:
                hits |= {j for j in ix.by_mobile.get(mobile, set()) if _named(ix, j, name)}
            elsewhere |= hits
        if elsewhere:
            found[n] = (OTHER_DEALERSHIP, elsewhere, None)
            continue
        # 2. The customer's second DMS booking beside the one Journey.
        if kind == BOOKING:
            twin = {j for r, j in matched_rows
                    if r["row_no"] != n and r.get("event_date") and day
                    and abs((r["event_date"] - day).days) <= SECOND_BOOKING_DAYS
                    and ((mobile and mobile_key(r.get("mobile")) == mobile)
                         or (not mobile and name and r.get("customer_name") and _named(index, j, name)))}
            if twin:
                found[n] = (SECOND_BOOKING, twin, None)
                continue
        named = {j for j in index.journeys if _named(index, j, name)} if name else set()
        free = named - taken
        if len(free) >= 2:
            found[n] = (DUPLICATE_JOURNEYS, free, None)
        elif free:
            j = next(iter(free))
            gap = days_apart(index, j, day)
            found[n] = (SAME_NAME_OTHER_DATE, free, gap)
        elif mobile and (by_mobile := index.by_mobile.get(mobile, set()) - taken):
            found[n] = (MOBILE_OTHER_NAME, by_mobile, None)
        elif named:
            found[n] = (SAME_NAME_MATCHED, named, None)
        else:
            found[n] = (NOT_UPLOADED, set(), None)

    refs = _refs(connection, tenant_id, set().union(*(js for _, js, _ in found.values())))
    out: dict[int, tuple[str, str | None, str | None]] = {}
    for n, (reason, journeys, gap) in found.items():
        ordered = sorted(journeys, key=lambda j: str((refs.get(j) or {}).get("journey_reference") or j))
        first = refs.get(ordered[0]) if ordered else None
        detail = None
        if first is not None:
            where = first["outlet_name"] or first["dealer_name"]
            names = ", ".join(str((refs.get(j) or {}).get("journey_reference") or "") for j in ordered[:3])
            detail = f"{names} ({where})" if reason == OTHER_DEALERSHIP else names
            if reason == SAME_NAME_OTHER_DATE:
                detail += ", booking date not read" if gap is None else f", booked {gap} days apart"
        out[n] = (reason, detail[:300] if detail else None, ordered[0] if ordered else None)
    return out


__all__ = ["REASON_LABELS", "missing_reasons"]
