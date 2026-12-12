"""Journey list views: which journeys a PC or a TL / PM sees on each tab.

Product owner 2026-10-20: a Project brings about 1,200 journeys a month, so
the list is split into tabs, filtered and paged on the server (50 at a time)
with every tab's count, rather than loading every journey into the browser.

PC (their own outlets):
  needs_action  open, with an open PC task (the oldest due first)
  processing    open, pages still being read or retried, nothing for the PC
  with_tl       open, waiting on a TL / PM decision, nothing for the PC
  closed        delivered or cancelled
  all

TL / PM (exceptions first):
  needs_tl      open, with an open TL / PM task (the oldest due first)
  high_risk     open, with an open Critical / High finding
  overdue       open, with an open task past its due time
  stuck         open, with a page that failed to process or a rejected scan
  all, closed

Every flag comes from a small set (open tasks, pages in flight or failed,
open serious findings, closed stages) joined to the journeys in scope -- no
per-journey tenant-wide aggregation.

``month`` narrows the list to a month. By default it is the month the journey
was started. With ``month_basis`` = ``business`` (the Team Lead dashboard's
calendar month, product owner 2026-11-07: "all bookings/deliveries needs to be
handled on calendar month") a journey is in the month when its booking date or
its delivery date falls in it (India time):

  booking date   auditcore.bookings.booking_date; a date before the programme's
                 date floor is a misread and, like a missing one, gives way to
                 the day the journey was started
  delivery date  only for a delivery (its vehicle's VIN / chassis on file, product owner
                 2026-11-21): the gate pass's delivery date (2026-12-12: "All the
                 deliveries in the system should have date mapped with Gate pass"),
                 else the DMS delivery dump's, else the NDC's, else the recorded
                 delivery date, else the latest payment receipt, else the day the
                 delivery was started. One rule for the list, its counts and
                 Analytics (DELIVERY_DATE_SQL, uc03_p2_delivery_facts).

A journey is a booking until it is a delivery, and from then it is a delivery
only (product owner 2026-11-26: "if booking has been converted to delivery then
that count should get reduced.. it should no longer to be counted in booking").
A delivery is decided by the one delivery rule (uc03_delivery_start: the
vehicle's own VIN / chassis on file, or delivered) -- never by the stage record,
whose Delivery stage opens as soon as the booking's papers are complete. So a
journey is in a month by its delivery date once it is a delivery and by its
booking date while it is still a booking; ``bookings_in_month`` /
``deliveries_in_month`` count those, and add up to the month's journeys. The
open tabs split the same way (``booking_open`` / ``delivery_open``).

``dealer_id``, ``outlet_id`` and ``pc_actor_id`` narrow the journeys in scope
(an Executive or Project Manager sees every Dealership of the Project and picks
one, 2026-11-09).

The search box matches the customer's name, the Dealership, the Outlet, the
vehicle model and the Journey reference / id as text, and a mobile number by
its digits (product owner 2026-11-09: "search by customer name, mobile
number"). A mobile search ignores spaces, dashes, a +91 country code and a
leading 0; four digits match the number's last four (as before), five or more
match anywhere in the number -- on the customer record or on a customer phone
read from one of the Journey's own documents (mobile_search_pattern).

``kind`` keeps Bookings only or Deliveries only (product owner 2026-11-09), by the
same dates as the month figures: a booking by its booking date, a delivery by its
delivery date (the delivery started or delivered). With a calendar month (business
basis) Bookings only are the journeys whose booking date is in the month and
Deliveries only those whose delivery date is -- the bookings_in_month /
deliveries_in_month figures; without one, the bookings are the journeys with no
delivery date and the deliveries those with one. The tabs' counts follow it.

journeys:suggest (SUGGEST_SQL) is search as you type: the same scope, filters and
matching as the list, at most a few journeys, newest first.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any

from audit_core.uc03_delivery_start import DELIVERY_STARTED_SQL
from audit_core.uc03_p2_runtime import swept_pending_sql

PC_VIEWS = ("needs_action", "processing", "with_tl", "closed", "all")
TL_VIEWS = ("needs_tl", "high_risk", "overdue", "stuck", "all", "closed")
ALL_VIEWS = frozenset((*PC_VIEWS, *TL_VIEWS, "open"))

_IN_FLIGHT = ("QUEUED", "PREPARING_PAGE", "DI_UPLOAD_PREPARING", "DI_UPLOADING", "DI_FINALIZING",
              "CLASSIFYING", "EXTRACTING", "SYNCING_TO_AUDIT_CORE", "RETRY_WAIT")
_IN_FLIGHT_SQL = ", ".join(f"'{s}'" for s in _IN_FLIGHT)

# --- Pieces the list (SCOPED_SQL) and the search suggestions (SUGGEST_SQL) share, so
# both see the same journeys and match a search the same way. No literal braces:
# BREAKDOWN_SQL is filled in with str.format.

# Journeys with a customer phone read from one of their own documents that matches the
# searched mobile number; nothing is read without one (the (tenant_id, field_key) index).
_PHONE_HITS_CTE = """phone_hits AS (
        SELECT DISTINCT f.journey_id
        FROM auditcore.journey_document_extracted_fields f
        JOIN auditcore.evidence e
          ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id
         AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE'
        WHERE CAST(:mobile_pattern AS varchar) IS NOT NULL
          AND f.tenant_id = :tenant_id AND f.field_key = 'customer_phone'
          AND regexp_replace(COALESCE(f.effective_value::text, ''), '[^0-9]', '', 'g')
              LIKE CAST(:mobile_pattern AS varchar)
    )"""

def document_phone_sql(journey: str, pattern: str) -> str:
    """SQL true when a customer phone read from one of the Journey's own active documents
    matches the LIKE ``pattern`` (a bind name, e.g. ":mobile_suffix") by its digits. The
    customer record's own mobile is often not set on a Phase 2 Journey -- the number is on
    its papers -- so every search by mobile looks here too (product owner 2026-11-28: the
    Reviewer's mobile search found nothing; the list already searched the papers)."""
    return f"""EXISTS (
        SELECT 1 FROM auditcore.journey_document_extracted_fields pf
        JOIN auditcore.evidence pe
          ON pe.tenant_id = pf.tenant_id AND pe.journey_id = pf.journey_id
         AND pe.di_document_id = pf.di_document_id AND pe.association_status = 'ACTIVE'
        WHERE pf.tenant_id = {journey}.tenant_id AND pf.journey_id = {journey}.journey_id
          AND pf.field_key = 'customer_phone'
          AND regexp_replace(COALESCE(pf.effective_value #>> '{{}}', ''), '[^0-9]', '', 'g') LIKE {pattern})"""


def mobile_digits(text_: str) -> str:
    """A typed mobile number's digits, without a +91 / 91 country code or a leading 0."""
    digits = "".join(ch for ch in text_ if ch.isdigit())
    if (text_.strip().startswith("+") and len(digits) > 6 or len(digits) == 12) and digits.startswith("91"):
        digits = digits[2:]
    if len(digits) >= 6 and digits.startswith("0"):
        digits = digits[1:]
    return digits


_VEHICLE_SQL = """NULLIF(concat_ws(' · ',
                 NULLIF(jp.model_name_snapshot,''),
                 NULLIF(jp.variant_name_snapshot,''),
                 NULLIF(jp.colour_name_snapshot,'')
               ), '')"""

# A delivery in Verigence: its own vehicle's VIN / chassis on it (uc03_delivery_start, 2026-11-21).
_DELIVERED_J = DELIVERY_STARTED_SQL.format(t="j.tenant_id", j="j.journey_id")

_JOURNEY_FROM_SQL = """auditcore.journeys j
        JOIN auditcore.customers c ON c.tenant_id=j.tenant_id AND c.customer_id=j.customer_id
        JOIN auditcore.dealers d ON d.tenant_id=j.tenant_id AND d.dealer_id=j.dealer_id
        JOIN auditcore.dealer_outlets o
          ON o.tenant_id=j.tenant_id AND o.dealer_id=j.dealer_id AND o.outlet_id=j.outlet_id
        LEFT JOIN auditcore.journey_products jp ON jp.tenant_id=j.tenant_id AND jp.journey_id=j.journey_id"""


def _delivery_candidate(source: str, day_sql: str) -> str:
    """``SOURCE:yyyy-mm-dd`` when ``day_sql`` gives a usable day (on or after the programme's floor,
    not after today), else null; COALESCE takes the first, and only works out the next when it must."""
    return (f"(SELECT '{source}:' || CAST(dd AS text) FROM (SELECT ({day_sql}) AS dd) c "
            "WHERE dd BETWEEN CAST(:date_floor AS date) AND CAST(now() AT TIME ZONE :timezone AS date))")


def _statement_date(document_type: str, *, latest_linked: bool) -> str:
    pick = ("ORDER BY e.linked_at_utc DESC LIMIT 1" if latest_linked else "")
    value = "CAST(btrim(f.effective_value::text, '\"') AS date)"
    return f"""SELECT {value if latest_linked else f"max({value})"}
                      FROM auditcore.evidence e
                      JOIN auditcore.journey_document_extracted_fields f
                        ON f.tenant_id = e.tenant_id AND f.journey_id = e.journey_id
                       AND f.di_document_id = e.di_document_id
                      WHERE e.tenant_id = j.tenant_id AND e.journey_id = j.journey_id
                        AND e.association_status = 'ACTIVE' AND e.document_type_key = '{document_type}'
                        AND f.field_key = 'delivery_date'
                        AND btrim(f.effective_value::text, '"') ~ '^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]$'
                        AND {value} BETWEEN CAST(:date_floor AS date) AND CAST(now() AT TIME ZONE :timezone AS date)
                      {pick}"""


# The one delivery date (product owner 2026-12-12: "All the deliveries in the system should have date
# mapped with Gate pass"; 2026-11-21: a delivery only with its VIN / chassis on file; 2026-11-27: the
# same rule on every screen and report -- the Journey list, its counts and Analytics,
# uc03_p2_delivery_facts). ``SOURCE:yyyy-mm-dd`` of journey ``j``, null when it is not a delivery.
DELIVERY_DATE_SQL = f"""CASE WHEN {_DELIVERED_J} THEN COALESCE(
                   {_delivery_candidate("GATE_PASS", _statement_date("gate_pass", latest_linked=True))},
                   {_delivery_candidate("DMS", """SELECT r.event_date
                      FROM auditcore.p2_dms_dump_rows r
                      JOIN auditcore.p2_dms_dumps u ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id
                      WHERE r.tenant_id = j.tenant_id AND r.journey_id = j.journey_id AND r.dump_kind = 'DELIVERY'
                        AND u.status = 'ACTIVE' AND r.event_date IS NOT NULL
                        AND r.outcome NOT IN ('OUT_OF_PERIOD', 'EXCLUDED', 'DUPLICATE')
                      ORDER BY u.business_date DESC, u.uploaded_at_utc DESC, r.row_no DESC LIMIT 1""")},
                   {_delivery_candidate("NDC", _statement_date("customer_ledger", latest_linked=False))},
                   {_delivery_candidate("RECORDED", """SELECT max(CAST(x.actual_delivered_at AS date))
                      FROM auditcore.deliveries x WHERE x.tenant_id = j.tenant_id AND x.journey_id = j.journey_id""")},
                   {_delivery_candidate("RECEIPT", """SELECT max(COALESCE(p.receipt_date, p.payment_reference_date))
                      FROM auditcore.payments p
                      JOIN auditcore.evidence e
                        ON e.tenant_id = p.tenant_id AND e.journey_id = p.journey_id
                       AND e.di_document_id = p.source_di_document_id AND e.association_status = 'ACTIVE'
                      WHERE p.tenant_id = j.tenant_id AND p.journey_id = j.journey_id
                        AND p.status_source = 'EVIDENCE' AND p.amount > 0
                        AND COALESCE(p.receipt_date, p.payment_reference_date)
                            BETWEEN CAST(:date_floor AS date) AND CAST(now() AT TIME ZONE :timezone AS date)""")},
                   'STARTED:' || CAST(CAST(COALESCE(
                      (SELECT min(s.first_started_at_utc) FROM auditcore.journey_stage_states s
                       WHERE s.tenant_id = j.tenant_id AND s.journey_id = j.journey_id AND s.stage_code = 'DELIVERY'),
                      j.created_at_utc) AT TIME ZONE :timezone AS date) AS text)) END"""


def _business_dates_lateral(condition: str) -> str:
    """``bm.booking_date`` / ``bm.delivery_date`` / ``bm.delivery_source`` of journey ``j`` (see the
    module docstring), worked out only when ``condition`` holds; null otherwise."""
    return f"""LEFT JOIN LATERAL (
            SELECT COALESCE(
                     CASE WHEN bk.booking_date >= CAST(:date_floor AS date) THEN bk.booking_date END,
                     CAST(j.created_at_utc AT TIME ZONE :timezone AS date)) AS booking_date,
                   CAST(split_part(dv.picked, ':', 2) AS date) AS delivery_date,
                   NULLIF(split_part(dv.picked, ':', 1), '') AS delivery_source
            FROM (SELECT 1) one
            LEFT JOIN auditcore.bookings bk ON bk.tenant_id = j.tenant_id AND bk.journey_id = j.journey_id
            LEFT JOIN LATERAL (SELECT {DELIVERY_DATE_SQL} AS picked) dv ON true
            WHERE {condition}
            LIMIT 1
        ) bm ON true"""


# The booking / delivery dates are only worked out when a filter reads them (the
# calendar month, or Bookings only / Deliveries only).
_DATES_WHEN_FILTERED = ("(CAST(:month_basis AS varchar) = 'business' OR CAST(:kind AS varchar) IS NOT NULL "
                        "OR CAST(:date_from AS date) IS NOT NULL)")
_BUSINESS_MONTH = "(CAST(:month AS varchar) IS NOT NULL AND CAST(:month_basis AS varchar) = 'business')"
# A date range (product owner 2026-11-14: "Journeys should have date range"): a journey is in it when
# its booking date or its delivery date is (the business dates, as the calendar month's). Takes the
# place of the month when both are given.
_RANGE = "(CAST(:date_from AS date) IS NOT NULL)"


def _in_period(column: str) -> str:
    """The booking / delivery date ``column`` in the date range, else in the business month."""
    return (f"(({_RANGE} AND {column} BETWEEN CAST(:date_from AS date) AND CAST(:date_to AS date))"
            f" OR (NOT {_RANGE} AND {_BUSINESS_MONTH} AND to_char({column}, 'YYYY-MM') = CAST(:month AS varchar)))")

# The caller's scope, the filters and the search, over j / c / d / o / jp / bm and phone_hits.
_SCOPE_WHERE_SQL = f"""j.tenant_id = :tenant_id
          AND EXISTS (
            SELECT 1 FROM auditcore.business_assignments ba
            WHERE ba.tenant_id = j.tenant_id AND ba.security_actor_id = :actor_id
              AND ba.assignment_status = 'ACTIVE' AND ba.effective_from <= now()
              AND (ba.effective_to IS NULL OR ba.effective_to >= now())
              AND (ba.dealer_id IS NULL
                   OR (ba.dealer_id = j.dealer_id AND (ba.outlet_id IS NULL OR ba.outlet_id = j.outlet_id)))
          )
          AND (CAST(:dealer_id AS uuid) IS NULL OR j.dealer_id = CAST(:dealer_id AS uuid))
          AND (CAST(:outlet_id AS uuid) IS NULL OR j.outlet_id = CAST(:outlet_id AS uuid))
          AND (CAST(:pc_actor_id AS varchar) IS NULL OR j.created_by_actor_id = CAST(:pc_actor_id AS varchar))
          -- A Journey is a booking until it is a delivery, and from then a delivery only
          -- (product owner 2026-11-26): in a period by its delivery date once it has one,
          -- by its booking date while it has none.
          AND (NOT {_RANGE} OR {_in_period("bm.delivery_date")}
               OR (bm.delivery_date IS NULL AND {_in_period("bm.booking_date")}))
          AND (CAST(:month AS varchar) IS NULL OR {_RANGE}
               OR (COALESCE(CAST(:month_basis AS varchar), '') <> 'business'
                   AND to_char(j.created_at_utc AT TIME ZONE :timezone, 'YYYY-MM') = CAST(:month AS varchar))
               OR (CAST(:month_basis AS varchar) = 'business'
                   AND (to_char(bm.delivery_date, 'YYYY-MM') = CAST(:month AS varchar)
                        OR (bm.delivery_date IS NULL
                            AND to_char(bm.booking_date, 'YYYY-MM') = CAST(:month AS varchar)))))
          -- Bookings only / Deliveries only (2026-11-09): a booking by its booking date, a
          -- delivery by its delivery date (delivery started or delivered) -- in the calendar
          -- month when one is chosen, the bookings_in_month / deliveries_in_month figures.
          -- Bookings only are the Journeys still bookings (2026-11-26).
          AND (CAST(:kind AS varchar) IS NULL
               OR (CAST(:kind AS varchar) = 'booking' AND bm.delivery_date IS NULL
                   AND (NOT ({_BUSINESS_MONTH} OR {_RANGE}) OR {_in_period("bm.booking_date")}))
               OR (CAST(:kind AS varchar) = 'delivery' AND bm.delivery_date IS NOT NULL
                   AND (NOT ({_BUSINESS_MONTH} OR {_RANGE}) OR {_in_period("bm.delivery_date")})))
          -- Observation severity (2026-11-18, uc03_observation_severity): the person's over the system's.
          AND (CAST(:severity AS varchar) IS NULL
               OR COALESCE((SELECT COALESCE(os.override_severity, os.system_severity)
                            FROM auditcore.p2_observation_severity os
                            WHERE os.tenant_id = j.tenant_id AND os.journey_id = j.journey_id), 'NONE')
                  = CAST(:severity AS varchar))
          -- Not in DMS (2026-11-22): the latest DMS report of the dealership lists the booking as
          -- in Verigence but not in the DMS (p2_journey_not_in_dms, uc03_p2_dms_booking_crosscheck).
          AND (NOT CAST(:not_in_dms AS boolean)
               OR EXISTS (SELECT 1 FROM auditcore.p2_journey_not_in_dms nd
                          WHERE nd.tenant_id = j.tenant_id AND nd.journey_id = j.journey_id AND nd.active))
          AND (
            :search = ''
            OR c.display_name ILIKE '%' || :search || '%'
            OR COALESCE(c.legal_name,'') ILIKE '%' || :search || '%'
            OR d.dealer_name ILIKE '%' || :search || '%'
            OR o.outlet_name ILIKE '%' || :search || '%'
            OR COALESCE(jp.model_name_snapshot,'') ILIKE '%' || :search || '%'
            OR COALESCE(j.journey_reference,'') ILIKE '%' || :search || '%'
            OR j.journey_id::text ILIKE '%' || :search || '%'
            OR COALESCE(c.mobile_last4,'') = :search
            OR (CAST(:mobile_pattern AS varchar) IS NOT NULL
                AND (regexp_replace(COALESCE(c.mobile_number,''), '[^0-9]', '', 'g')
                       LIKE CAST(:mobile_pattern AS varchar)
                     OR (char_length(CAST(:mobile_pattern AS varchar)) = 5
                         AND COALESCE(c.mobile_last4,'') = substr(CAST(:mobile_pattern AS varchar), 2))
                     OR j.journey_id IN (SELECT ph.journey_id FROM phone_hits ph)))
          )"""

# The journeys in the caller's scope with every flag a tab is decided on.
# Parameters: tenant_id, actor_id, search, mobile_pattern, dealer_id, outlet_id, pc_actor_id, kind,
# month, month_basis, date_floor, timezone (scope_params builds the filter ones).
# No literal braces below: BREAKDOWN_SQL is filled in with str.format.
SCOPED_SQL = f"""
    open_tasks AS (
        SELECT t.journey_id,
               bool_or(t.assigned_role_code = 'PC') AS pc_task,
               bool_or(t.assigned_role_code IN ('TL', 'PM')) AS tl_task,
               bool_or(t.due_at_utc < now()) AS overdue,
               MIN(t.due_at_utc) FILTER (WHERE t.assigned_role_code = 'PC') AS pc_due,
               MIN(t.due_at_utc) FILTER (WHERE t.assigned_role_code IN ('TL', 'PM')) AS tl_due
        FROM auditcore.p2_tasks t
        WHERE t.tenant_id = :tenant_id
          AND t.task_status NOT IN ('VERIFIED_COMPLETE', 'CANCELLED', 'FAILED', 'DEAD_LETTER')
        GROUP BY t.journey_id
    ),
    pages AS (
        SELECT q.journey_id,
               bool_or(q.queue_status IN ({_IN_FLIGHT_SQL})) AS processing,
               bool_or(q.queue_status IN ('FAILED', 'DEAD_LETTER') OR {swept_pending_sql("q")}) AS stuck
        FROM auditcore.p2_document_queue q
        WHERE q.tenant_id = :tenant_id
          AND (q.queue_status IN ({_IN_FLIGHT_SQL}, 'FAILED', 'DEAD_LETTER') OR {swept_pending_sql("q")})
        GROUP BY q.journey_id
        UNION ALL
        SELECT b.journey_id, false, true
        FROM auditcore.p2_upload_batches b
        WHERE b.tenant_id = :tenant_id AND b.batch_status = 'FAILED'
    ),
    risky AS (
        SELECT DISTINCT f.journey_id
        FROM auditcore.audit_findings f
        WHERE f.tenant_id = :tenant_id AND f.finding_status IN ('OPEN', 'ACKNOWLEDGED')
          AND f.severity IN ('CRITICAL', 'HIGH')
    ),
    finished AS (
        SELECT DISTINCT st.journey_id
        FROM auditcore.journey_stage_states st
        WHERE st.tenant_id = :tenant_id
          AND ((st.stage_code = 'DELIVERY' AND st.business_completed_at_utc IS NOT NULL)
               OR (st.stage_code = 'BOOKING'
                   AND (st.business_status IN ('BOOKING_CANCELLED', 'DUPLICATE_BOOKING')
                        OR st.closure_disposition = 'NO_DELIVERY')))
    ),
    {_PHONE_HITS_CTE},
    scoped AS (
        SELECT j.tenant_id, j.journey_id, j.journey_reference, j.customer_id, j.dealer_id,
               j.outlet_id, j.created_at_utc, j.updated_at_utc, j.created_by_actor_id,
               auditcore.shown_name(c.legal_name, c.display_name) AS customer_name, c.mobile_last4,
               d.dealer_name, o.outlet_name, o.outlet_code,
               {_VEHICLE_SQL} AS vehicle,
               j.created_by_display_name AS pc_name,
               to_char(bm.booking_date, 'YYYY-MM') AS booking_month,
               to_char(bm.delivery_date, 'YYYY-MM') AS delivery_month,
               (bm.delivery_date IS NULL AND {_in_period("bm.booking_date")}) AS booking_in_period,
               {_in_period("bm.delivery_date")} AS delivery_in_period,
               -- Booked and delivered in the period: among its deliveries, not its bookings.
               -- Shown beside the bookings so they can be set against the DMS, whose booking
               -- dump lists every booking made in the month, delivered or not (2026-11-26).
               ({_in_period("bm.booking_date")} AND {_in_period("bm.delivery_date")}) AS converted_in_period,
               -- The Deal Type (uc03_p2_journey_classification: the Team Lead's call, else the
               -- rule): Inscope / Outscope counted among the period's deliveries (product
               -- owner 2026-12-12: "in the Verigence tool we need to show count of inscope and
               -- outscope").
               (SELECT jc.deal_type FROM auditcore.journey_classifications jc
                WHERE jc.tenant_id = j.tenant_id AND jc.journey_id = j.journey_id) AS deal_type,
               (fin.journey_id IS NOT NULL) AS is_closed,
               COALESCE(ot.pc_task, false) AS pc_task,
               COALESCE(ot.tl_task, false) AS tl_task,
               COALESCE(ot.overdue, false) AS overdue,
               ot.pc_due, ot.tl_due,
               COALESCE(pg.processing, false) AS processing,
               COALESCE(pg.stuck, false) AS stuck,
               (rk.journey_id IS NOT NULL) AS high_risk,
               -- A delivery by the one delivery rule (uc03_delivery_start, product owner
               -- 2026-11-21: its own vehicle's VIN / chassis on file, or delivered), as the
               -- row's kind, the DMS report and the Booking & Delivery headline read it.
               -- Until 2026-11-26 this went by the stage record, and the Delivery stage
               -- opens when the booking's papers are complete: live that day 663 of the
               -- 1,330 "Deliveries open" of November were bookings with no delivery paper.
               -- A Phase 1 journey has no such papers and keeps the delivery-row rule.
               CASE WHEN pr.journey_id IS NOT NULL
                    THEN ({_DELIVERED_J} OR bm.delivery_date IS NOT NULL)
                    ELSE EXISTS (SELECT 1 FROM auditcore.deliveries dl
                                 WHERE dl.tenant_id = j.tenant_id AND dl.journey_id = j.journey_id)
                         OR EXISTS (SELECT 1 FROM auditcore.journey_stage_states ds
                                    WHERE ds.tenant_id = j.tenant_id AND ds.journey_id = j.journey_id
                                      AND ds.stage_code = 'DELIVERY') END AS in_delivery
        FROM {_JOURNEY_FROM_SQL}
        LEFT JOIN auditcore.p2_journey_runtime pr ON pr.tenant_id=j.tenant_id AND pr.journey_id=j.journey_id
        LEFT JOIN finished fin ON fin.journey_id = j.journey_id
        LEFT JOIN open_tasks ot ON ot.journey_id = j.journey_id
        LEFT JOIN (SELECT journey_id, bool_or(processing) AS processing, bool_or(stuck) AS stuck
                   FROM pages GROUP BY journey_id) pg ON pg.journey_id = j.journey_id
        LEFT JOIN risky rk ON rk.journey_id = j.journey_id
        {_business_dates_lateral(_DATES_WHEN_FILTERED)}
        WHERE {_SCOPE_WHERE_SQL}
    )
"""

# Which scoped rows belong to a tab, and how the tab is ordered.
VIEW_FILTER: dict[str, str] = {
    "all": "true",
    "open": "NOT s.is_closed",
    "closed": "s.is_closed",
    "needs_action": "NOT s.is_closed AND s.pc_task",
    "processing": "NOT s.is_closed AND s.processing AND NOT s.pc_task",
    "with_tl": "NOT s.is_closed AND s.tl_task AND NOT s.pc_task",
    "needs_tl": "NOT s.is_closed AND s.tl_task",
    "high_risk": "NOT s.is_closed AND s.high_risk",
    "overdue": "NOT s.is_closed AND s.overdue",
    "stuck": "NOT s.is_closed AND s.stuck",
}
VIEW_ORDER: dict[str, str] = {
    "needs_action": "s.pc_due ASC NULLS LAST, s.updated_at_utc DESC, s.journey_id DESC",
    "needs_tl": "s.tl_due ASC NULLS LAST, s.updated_at_utc DESC, s.journey_id DESC",
    "overdue": "LEAST(s.pc_due, s.tl_due) ASC NULLS LAST, s.updated_at_utc DESC, s.journey_id DESC",
}
DEFAULT_ORDER = "s.updated_at_utc DESC, s.journey_id DESC"


# "outlet" lists a Dealer's Outlets one after another and keeps the tab's own
# order inside each Outlet; anything else is the tab's own order.
OUTLET_ORDER_PREFIX = "lower(s.dealer_name), lower(s.outlet_name), s.outlet_id, "


def view_sql(view: str, sort: str | None = None) -> tuple[str, str]:
    """(WHERE fragment over ``s``, ORDER BY) for a tab; unknown tabs are 'all'.

    ``sort`` "outlet" groups the list by Outlet (the TL's list, 2026-10-23); any
    other value keeps the tab's own order (most urgent first).
    """
    key = view if view in VIEW_FILTER else "all"
    order = VIEW_ORDER.get(key, DEFAULT_ORDER)
    if sort == "outlet":
        order = OUTLET_ORDER_PREFIX + order
    return VIEW_FILTER[key], order


COUNTS_SQL = "WITH " + SCOPED_SQL + """
    SELECT
      COUNT(*) AS all_count,
      COUNT(*) FILTER (WHERE s.is_closed) AS closed,
      COUNT(*) FILTER (WHERE NOT s.is_closed) AS open,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND NOT s.in_delivery) AS booking_open,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.in_delivery) AS delivery_open,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.pc_task) AS needs_action,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.processing AND NOT s.pc_task) AS processing,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.tl_task AND NOT s.pc_task) AS with_tl,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.tl_task) AS needs_tl,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.high_risk) AS high_risk,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.overdue) AS overdue,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.stuck) AS stuck,
      COUNT(*) FILTER (WHERE s.booking_in_period) AS bookings_in_month,
      COUNT(*) FILTER (WHERE s.delivery_in_period) AS deliveries_in_month,
      COUNT(*) FILTER (WHERE s.converted_in_period) AS converted_in_month,
      COUNT(*) FILTER (WHERE s.delivery_in_period AND s.deal_type = 'INSCOPE') AS deliveries_inscope,
      COUNT(*) FILTER (WHERE s.delivery_in_period AND s.deal_type = 'OUTSCOPE') AS deliveries_outscope,
      COUNT(*) FILTER (WHERE s.delivery_in_period AND s.deal_type IN ('MR', 'LEASE', 'BULK')) AS deliveries_other_deal_type,
      COUNT(*) FILTER (WHERE s.delivery_in_period AND s.deal_type IS NULL) AS deliveries_deal_type_not_set
    FROM scoped s
"""

BREAKDOWN_SQL = "WITH " + SCOPED_SQL + """
    SELECT {key_columns},
      COUNT(*) AS total,
      COUNT(*) FILTER (WHERE NOT s.is_closed) AS open,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND NOT s.in_delivery) AS booking_open,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.in_delivery) AS delivery_open,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.tl_task) AS needs_tl,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.overdue) AS overdue,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.high_risk) AS high_risk,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.stuck) AS stuck,
      COUNT(*) FILTER (WHERE s.is_closed) AS closed,
      COUNT(*) FILTER (WHERE s.booking_in_period) AS bookings_in_month,
      COUNT(*) FILTER (WHERE s.delivery_in_period) AS deliveries_in_month,
      COUNT(*) FILTER (WHERE s.delivery_in_period AND s.deal_type = 'INSCOPE') AS deliveries_inscope,
      COUNT(*) FILTER (WHERE s.delivery_in_period AND s.deal_type = 'OUTSCOPE') AS deliveries_outscope,
      COUNT(*) FILTER (WHERE s.delivery_in_period AND s.deal_type IN ('MR', 'LEASE', 'BULK')) AS deliveries_other_deal_type,
      COUNT(*) FILTER (WHERE s.delivery_in_period AND s.deal_type IS NULL) AS deliveries_deal_type_not_set
    FROM scoped s
    GROUP BY {group_by}
    ORDER BY COUNT(*) FILTER (WHERE NOT s.is_closed AND (s.overdue OR s.high_risk)) DESC,
             COUNT(*) FILTER (WHERE NOT s.is_closed) DESC
"""


# The figures one breakdown row carries, in BREAKDOWN_SQL's order.
BREAKDOWN_FIGURES = ("total", "open", "booking_open", "delivery_open", "needs_tl", "overdue",
                     "high_risk", "stuck", "closed", "bookings_in_month", "deliveries_in_month",
                     "deliveries_inscope", "deliveries_outscope", "deliveries_other_deal_type",
                     "deliveries_deal_type_not_set")

# The tab counts and the three breakdowns (per Dealership, Outlet and PC) from one read of
# the scoped journeys (Neon cost review 2026-11-13): COUNTS_SQL and BREAKDOWN_SQL three times
# each built the whole scope again, four reads of every journey's tasks, pages and findings
# per request. The row with no grouping (part='all') holds COUNTS_SQL's figures; the others
# hold BREAKDOWN_SQL's for their key, with the two figures BREAKDOWN_SQL ordered by.
COUNTS_WITH_BREAKDOWN_SQL = "WITH " + SCOPED_SQL + """
    SELECT
      CASE WHEN GROUPING(s.dealer_id, s.outlet_id, s.created_by_actor_id) = 7 THEN 'all'
           WHEN GROUPING(s.dealer_id) = 0 THEN 'dealer'
           WHEN GROUPING(s.outlet_id) = 0 THEN 'outlet'
           ELSE 'pc' END AS part,
      s.dealer_id, MAX(s.dealer_name) AS dealer_name,
      s.outlet_id, MAX(s.outlet_name) AS outlet_name, MAX(s.outlet_code) AS outlet_code,
      MAX(CAST(s.dealer_id AS text)) AS outlet_dealer_id,
      s.created_by_actor_id AS pc_actor_id, MAX(s.pc_name) AS pc_name,
      COUNT(*) AS total,
      COUNT(*) FILTER (WHERE s.is_closed) AS closed,
      COUNT(*) FILTER (WHERE NOT s.is_closed) AS open,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND NOT s.in_delivery) AS booking_open,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.in_delivery) AS delivery_open,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.pc_task) AS needs_action,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.processing AND NOT s.pc_task) AS processing,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.tl_task AND NOT s.pc_task) AS with_tl,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.tl_task) AS needs_tl,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.high_risk) AS high_risk,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.overdue) AS overdue,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND s.stuck) AS stuck,
      COUNT(*) FILTER (WHERE s.booking_in_period) AS bookings_in_month,
      COUNT(*) FILTER (WHERE s.delivery_in_period) AS deliveries_in_month,
      COUNT(*) FILTER (WHERE s.converted_in_period) AS converted_in_month,
      COUNT(*) FILTER (WHERE s.delivery_in_period AND s.deal_type = 'INSCOPE') AS deliveries_inscope,
      COUNT(*) FILTER (WHERE s.delivery_in_period AND s.deal_type = 'OUTSCOPE') AS deliveries_outscope,
      COUNT(*) FILTER (WHERE s.delivery_in_period AND s.deal_type IN ('MR', 'LEASE', 'BULK')) AS deliveries_other_deal_type,
      COUNT(*) FILTER (WHERE s.delivery_in_period AND s.deal_type IS NULL) AS deliveries_deal_type_not_set,
      COUNT(*) FILTER (WHERE NOT s.is_closed AND (s.overdue OR s.high_risk)) AS attention
    FROM scoped s
    GROUP BY GROUPING SETS ((), (s.dealer_id), (s.outlet_id), (s.created_by_actor_id))
"""


def split_counts_with_breakdown(rows: list[Any]) -> dict[str, Any]:
    """COUNTS_WITH_BREAKDOWN_SQL's rows as journeys:counts answers them: ``counts`` as
    COUNTS_SQL gives them, ``byDealer`` / ``byOutlet`` / ``byPc`` as BREAKDOWN_SQL gives
    them, each ordered as BREAKDOWN_SQL orders them (most needing attention, then most open)."""
    counts: dict[str, int] = {}
    parts: dict[str, list[tuple[tuple[int, int], dict[str, Any]]]] = {"dealer": [], "outlet": [], "pc": []}
    for row in rows:
        data = dict(row)
        if data["part"] == "all":
            counts = counts_from_row({
                "all_count": data["total"],
                **{key: data[key] for key in (
                    "closed", "open", "booking_open", "delivery_open", "needs_action", "processing",
                    "with_tl", "needs_tl", "high_risk", "overdue", "stuck",
                    "bookings_in_month", "deliveries_in_month", "converted_in_month",
                    "deliveries_inscope", "deliveries_outscope", "deliveries_other_deal_type",
                    "deliveries_deal_type_not_set")},
            })
            continue
        figures = {key: int(data[key] or 0) for key in BREAKDOWN_FIGURES}
        if data["part"] == "dealer":
            item = {"dealer_id": str(data["dealer_id"]), "dealer_name": data["dealer_name"], **figures}
        elif data["part"] == "outlet":
            item = {"outlet_id": str(data["outlet_id"]), "outlet_name": data["outlet_name"],
                    "outlet_code": data["outlet_code"], "dealer_id": data["outlet_dealer_id"], **figures}
        else:
            item = {"pc_actor_id": data["pc_actor_id"], "pc_name": data["pc_name"], **figures}
        parts[data["part"]].append(((int(data["attention"] or 0), figures["open"]), item))
    ordered = {
        part: [item for _, item in sorted(items, key=lambda pair: pair[0], reverse=True)]
        for part, items in parts.items()
    }
    return {"counts": counts, "byDealer": ordered["dealer"], "byOutlet": ordered["outlet"],
            "byPc": ordered["pc"]}

_MOBILE_CHARACTERS = re.compile(r"^[0-9+\-\s().]+$")


def mobile_search_pattern(search: str | None) -> str | None:
    """The LIKE pattern a search text matches a mobile number's digits with,
    or None when the text is not a mobile number (letters, or under four digits).

    Spaces, dashes, brackets and dots are ignored; a +91 / 91 country code and a
    leading 0 are dropped. Four digits are the number's last four ("%1234"),
    five or more may be any part of it ("%98765%")."""
    text_ = (search or "").strip()
    if not text_ or not _MOBILE_CHARACTERS.match(text_):
        return None
    digits = "".join(ch for ch in text_ if ch.isdigit())
    # +91 typed with the number, or a full 12-digit number beginning 91.
    country_code = text_.startswith("+") and len(digits) > 6 or len(digits) == 12
    if country_code and digits.startswith("91"):
        digits = digits[2:]
    if len(digits) >= 6 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) < 4:
        return None
    return f"%{digits}" if len(digits) == 4 else f"%{digits}%"


from audit_core.uc03_observation_severity import severity_filter


def scope_params(
    *,
    search: str | None,
    dealer_id: Any = None,
    outlet_id: Any = None,
    pc_actor_id: str | None = None,
    kind: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    severity: str | None = None,
    not_in_dms: bool = False,
) -> dict[str, Any]:
    """The search and filter parameters SCOPED_SQL / SUGGEST_SQL read, from the request's own.
    ``date_from`` / ``date_to`` (both, from not after to): the business-date range, in place of
    the month."""
    text_ = (search or "").strip()
    ranged = date_from is not None and date_to is not None and date_from <= date_to
    return {
        "date_from": date_from if ranged else None,
        "date_to": date_to if ranged else None,
        "search": text_,
        "mobile_pattern": mobile_search_pattern(text_),
        "dealer_id": str(dealer_id) if dealer_id else None,
        "outlet_id": str(outlet_id) if outlet_id else None,
        "pc_actor_id": (pc_actor_id or "").strip() or None,
        "kind": journey_kind(kind),
        "severity": severity_filter(severity),
        "not_in_dms": bool(not_in_dms),
    }


# Search suggestions (journeys:suggest, product owner 2026-11-09: "after a few characters, show the
# matching bookings and deliveries"): the list's own scope, filters and matching
# (_SCOPE_WHERE_SQL) without the tenant-wide task / page / finding / stage flag sets the list
# needs for its tabs. The journeys are read newest first on the (tenant_id, updated_at_utc DESC)
# index and the read stops at :limit matches; the dates and a document phone are then read for
# those few rows only.
SUGGEST_SQL = f"""
    WITH {_PHONE_HITS_CTE},
    hits AS (
        SELECT j.journey_id, j.journey_reference, j.updated_at_utc,
               auditcore.shown_name(c.legal_name, c.display_name) AS customer_name,
               c.mobile_number, c.mobile_last4,
               d.dealer_name, o.outlet_name, o.outlet_code,
               j.created_by_display_name AS pc_name,
               {_VEHICLE_SQL} AS vehicle
        FROM {_JOURNEY_FROM_SQL}
        {_business_dates_lateral(_DATES_WHEN_FILTERED)}
        WHERE {_SCOPE_WHERE_SQL}
        ORDER BY j.updated_at_utc DESC, j.journey_id DESC
        LIMIT :limit
    )
    SELECT h.*, bm.booking_date, bm.delivery_date, ph.document_phone
    FROM hits h
    JOIN auditcore.journeys j ON j.tenant_id = :tenant_id AND j.journey_id = h.journey_id
    {_business_dates_lateral("true")}
    LEFT JOIN LATERAL (
        SELECT f.effective_value::text AS document_phone
        FROM auditcore.journey_document_extracted_fields f
        JOIN auditcore.evidence e
          ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id
         AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE'
        WHERE f.tenant_id = j.tenant_id AND f.journey_id = j.journey_id AND f.field_key = 'customer_phone'
          AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
        ORDER BY e.linked_at_utc DESC
        LIMIT 1
    ) ph ON true
    ORDER BY h.updated_at_utc DESC, h.journey_id DESC
"""

SUGGEST_LIMIT = 8


def suggestion_ready(search: str | None) -> bool:
    """Whether a search text is long enough to suggest from: two characters, or
    three when it is only a number (two digits match too much of every number)."""
    text_ = (search or "").strip()
    if text_ and _MOBILE_CHARACTERS.match(text_):
        return sum(ch.isdigit() for ch in text_) >= 3
    return len(text_) >= 2


def masked_mobile(*values: Any) -> str | None:
    """The first value with four or more digits, masked to its last four ("******3210")."""
    for value in values:
        digits = "".join(ch for ch in str(value or "") if ch.isdigit())
        if len(digits) >= 4:
            return f"******{digits[-4:]}"
    return None


def journey_kind(value: str | None) -> str | None:
    """``booking`` / ``delivery`` (Bookings only / Deliveries only), else None (both)."""
    text_ = (value or "").strip().lower()
    if text_ in {"booking", "bookings"}:
        return "booking"
    if text_ in {"delivery", "deliveries"}:
        return "delivery"
    return None


def counts_from_row(row: Any) -> dict[str, int]:
    data = dict(row)
    data["all"] = data.pop("all_count")
    return {key: int(value or 0) for key, value in data.items()}
