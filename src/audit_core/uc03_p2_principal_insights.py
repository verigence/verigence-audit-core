"""Dealer principal view: analytics on confirmed deliveries (product owner, 2026-11-29).

"In Analytics only the data for journey which has delivery VIN number present should be used
... booking data to be showed only for one or two screens, otherwise all other penetrations,
product sell, insurance, accessories, fasttag, RSA need to have confirmed delivery ... dont
change anything in existing, add new tab."

The eight reports of ``uc03_p2_insights`` are left as they are. This is a second set, read
live with the same facts (``uc03_p2_insights.load_facts``) and the same rules, on one basis:

Delivery
    the one delivery rule of Audit Core (``uc03_delivery_start``, product owner 2026-11-21):
    the vehicle's own VIN / chassis number is on the Journey, or a Reviewer completed the
    delivery. Never the Delivery stage row (it opens within minutes of a booking upload).
    Found on Mahindra Orissa 2026-11-29: the older reports count 1,686 "delivery started" by
    the stage row and 1,190 "delivered" by the recorded date, against 1,563 deliveries by the
    rule, and place everything by booking date.
Delivery date
    as the Journey list's (``uc03_p2_journey_views``): the gate pass's delivery date, else the
    recorded delivery date, else the day the delivery was started. A date before the
    programme's floor or after today is a misread and gives way to the next. The date
    filters of these reports are delivery dates.
Booking
    a live Journey that is not a delivery yet (product owner 2026-11-26). Bookings are shown
    on two screens only: the pipeline on ``deliveries`` and the DMS bookings on ``outreach``.

    deliveries    deliveries by month, dealership, outlet, model; Inscope / Outscope; billed
                  value; days from booking to delivery; and the bookings still open
    products      finance, in-house insurance, accessories, FASTag, RSA, extended warranty and
                  scrappage on deliveries with the account statement (NDC) on file, and what
                  each delivery earns from them
    insurance     in-house against outside on deliveries: where the policies go (model, outlet,
                  customer type, insurer, consultant), what the outside ones cost in premium not
                  written, the premium rate each side pays, the add-on covers
    accessories   attach rate and rupees per delivery against what the same models bring on the
                  network, the items fitted, accessories covered by discount, invoice checks
    buyers        who buys what: the customer's age group and gender by model, and what each
                  age group takes with the car
    discount      Inscope against Outscope: discount per car and excess discount, model by
                  model and by dealership; and discount by the vehicle's age at sale
    consultants   each sales consultant's deliveries, discount per car against what the same
                  models get on the network, excess discount and what they sell with the car
    stock         the age of the vehicles delivered (from the VIN's month of manufacture to the
                  invoice): who is selling older stock, on which models, and what it costs
    outreach      the DMS booking dump: where the customers are (the DMS PIN code), how they
                  came (enquiry source and type) and what kind of purchase it is
    market        Mahindra's and the industry's retail by month (FADA, from VAHAN
                  registrations) beside each dealership's deliveries

Sales consultant
    the DMS booking dump's consultant on the Journey's own booking row; else the sales person
    read from the booking form / docket. A name read off a form is folded into the DMS's
    spelling of it at the same dealership when it is the same name (same words, initials
    aside, or one or two letters apart); otherwise it stays as read.
Vehicle age
    ``journey_classifications`` (``uc03_p2_journey_classification``): from the 1st of the
    month the VIN names to the vehicle's invoice date, else its delivery date. 90 days or
    more is the Outscope mark. A booking-dated age is not an age at sale and is left out.
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from difflib import SequenceMatcher
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import Connection

from audit_core import uc03_p2_insights as ins
from audit_core.dependencies import get_connection, get_human_principal
from audit_core.security import HumanPrincipal
from audit_core.security_authorization import (
    SecurityAuthorizationClient,
    get_security_authorization_client,
)
from audit_core.uc03_p2_access import authorize_p2
from audit_core.uc03_p2_daily_report import _require_report_role
from audit_core.uc03_p2_dates import parse_extracted_date
from audit_core.uc03_p2_project_tracker import _scope

router = APIRouter(prefix="/p2/v1/tenants/{tenant_id}", tags=["uc03-phase2-principal-insights"])

REPORTS = ("deliveries", "products", "addons", "insurance", "accessories", "discount", "consultants", "buyers", "stock",
           "outreach", "market")
_READ_PERMISSION = "audit.journey.read"
_ADMIN_ROLES = ("SUPER_ADMIN", "TENANT_ADMIN")

INSCOPE, OUTSCOPE, NOT_SET = "INSCOPE", "OUTSCOPE", "NOT_SET"
SCOPE_LABELS = {INSCOPE: "Inscope", OUTSCOPE: "Outscope", "MR": "MR", "LEASE": "Lease", "BULK": "Bulk",
                NOT_SET: "Deal type not set"}
# A group with fewer deliveries than this is shown and marked: its average moves with one deal.
THIN = 5
# A consultant is listed on their own from this many deliveries; the rest are counted together.
CONSULTANT_MIN = 5
# The Outscope mark (uc03_p2_journey_classification.MAX_VEHICLE_AGE_DAYS).
OLD_STOCK_DAYS = 90
AGE_BANDS: tuple[tuple[str, int, int], ...] = (
    ("0–30 days", 0, 31), ("31–60 days", 31, 61), ("61–89 days", 61, 90),
    ("90–179 days", 90, 180), ("180 days and above", 180, 10**6),
)
_AGE_AT_SALE = ("invoice", "delivery")
# The localities of a PIN code named on the outreach map and table.
LOCALITIES_SHOWN = 6
# A month with fewer units than this is too thin to measure a change or a share from
# (the programme's first, part month).
MARKET_MIN_UNITS = 50
_PRODUCT_KEYS = tuple(key for key, _label, _how in ins.PRODUCTS)
# A consultant is measured on insurance and accessories from this many deliveries with a statement.
CONSULTANT_DEALS = 8
# The outside agents listed on the Insurance report, most policies first.
OUTSIDE_AGENTS_SHOWN = 60
# The accessories drill-down: the models and the items of each that are listed.
DRILL_GROUPS, DRILL_ITEMS = 14, 15
PRICE_BANDS: tuple[tuple[str, float, float], ...] = (
    ("Under ₹7 lakh", 0, 7e5), ("₹7–10 lakh", 7e5, 10e5), ("₹10–15 lakh", 10e5, 15e5),
    ("₹15–20 lakh", 15e5, 20e5), ("₹20 lakh and above", 20e5, 1e12),
)
ACCESSORY_BANDS: tuple[tuple[str, float, float], ...] = (
    ("None", -1, 0.5), ("Under ₹5,000", 0.5, 5e3), ("₹5,000–15,000", 5e3, 15e3), ("₹15,000–30,000", 15e3, 30e3),
    ("₹30,000–60,000", 30e3, 60e3), ("₹60,000 and above", 60e3, 1e12),
)
AGE_GROUPS: tuple[tuple[str, int, int], ...] = (
    ("18–25", 18, 26), ("26–35", 26, 36), ("36–45", 36, 46), ("46–55", 46, 56), ("56 and above", 56, 200),
)
_SEGMENTS = {"PV": "PV", "EV": "PV", "CV": "CV"}
MARKET_FILE = Path(__file__).parent / "p2_templates" / "market_retail.json"


# --------------------------------------------------------------------------- small helpers

def _avg(total: float, n: int) -> int | None:
    return round(total / n) if n else None


def _month(day: date | None) -> str | None:
    return None if day is None else day.strftime("%Y-%m")


def _model(fact: dict[str, Any]) -> str:
    return fact["model"] or ins.MODEL_NOT_RESOLVED


def _scope_of(fact: dict[str, Any]) -> str:
    return fact.get("dealType") or NOT_SET


def age_band(days: int) -> str:
    for label, low, high in AGE_BANDS:
        if low <= days < high:
            return label
    return AGE_BANDS[-1][0]


def age_at_sale(fact: dict[str, Any]) -> int | None:
    """Days from the VIN's month of manufacture to the invoice / delivery; None when no VIN
    month was read, the age was counted to the booking, or it is negative (a misread)."""
    days = fact.get("vehicleAgeDays")
    if days is None or fact.get("ageReference") not in _AGE_AT_SALE or days < 0:
        return None
    return int(days)


def _over(fact: dict[str, Any]) -> float:
    """The excess discount on a delivery: the Deal's own over-entitlement lines."""
    return sum((line["variance"] or 0.0) for line in fact["verdicts"] if line["status"] == ins.OVER)


def _has_over(fact: dict[str, Any]) -> bool:
    return any(line["status"] == ins.OVER for line in fact["verdicts"])


# --------------------------------------------------------------------------- names of people

_TITLES = {"MR", "MRS", "MS", "MISS", "DR", "SRI", "SHRI", "SMT", "KUMARI", "KU", "MD", "MOHD"}


def name_key(value: Any) -> str:
    """A person's name as one key: letters only, titles dropped, words in order."""
    words = re.sub(r"[^A-Z ]", " ", str(value or "").upper()).split()
    return " ".join(w for w in words if w not in _TITLES)


def _same_person(a: str, b: str) -> bool:
    """Two name keys that are one name: the same words with initials aside ("S K DAS" and
    "SUNIL KUMAR DAS" are not -- an initial must not stand for a missing word), or one or two
    letters apart on names long enough to tell ("SUBHAM SAHOO" / "SHUBHAM SAHOO")."""
    if not a or not b:
        return False
    if a == b:
        return True
    full_a, full_b = [w for w in a.split() if len(w) > 1], [w for w in b.split() if len(w) > 1]
    if len(full_a) >= 2 and full_a == full_b:
        return True
    if min(len(a), len(b)) >= 9 and len(a.split()) == len(b.split()) and a[0] == b[0]:
        return SequenceMatcher(None, a, b).ratio() >= 0.9
    return False


def fold_names(read: dict[str, int], known: Iterable[str]) -> dict[str, str]:
    """Each name key read off a form (with how many Journeys carry it) -> the key it is counted
    under. The DMS's key for the same person where exactly one DMS name is the same name; else
    the one commoner spelling of the same name among the names read; a name that matches none,
    or more than one, stays as read -- never guessed."""
    known_keys = sorted({k for k in known if k})
    out: dict[str, str] = {}
    for key in (k for k in read if k):
        if key in known_keys:
            out[key] = key
            continue
        matches = [k for k in known_keys if _same_person(key, k)]
        if not matches:
            matches = [k for k, n in read.items() if k and k != key and n > read[key] and _same_person(key, k)]
        out[key] = matches[0] if len(matches) == 1 else key
    # A spelling folded into one that is itself folded ends at the same name.
    for key, target in list(out.items()):
        seen = {key}
        while out.get(target, target) != target and target not in seen:
            seen.add(target)
            target = out[target]
        out[key] = target
    return out


# --------------------------------------------------------------------------- reading the extras

_CLASSIFICATIONS_SQL = """
    SELECT journey_id, deal_type, customer_type, vin_used, vin_manufacture_month, age_reference_kind,
           vehicle_age_days
    FROM auditcore.journey_classifications WHERE tenant_id = :t
"""

# One sales person per Journey off its booking papers: a person's correction first, then a
# reviewed reading, then the most confident -- as uc03_p2_insights reads every field.
_SALES_PERSON_SQL = """
    SELECT DISTINCT ON (f.journey_id) f.journey_id, f.effective_value #>> '{}' AS value
    FROM auditcore.journey_document_extracted_fields f
    JOIN auditcore.evidence e
      ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id
     AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE'
    WHERE f.tenant_id = :t AND f.field_key = 'sales_person' AND f.effective_value IS NOT NULL
      AND jsonb_typeof(f.effective_value) = 'string'
    ORDER BY f.journey_id, COALESCE(f.is_modified, false) DESC, (f.reviewed_at_utc IS NOT NULL) DESC,
             f.confidence_score DESC NULLS LAST, f.updated_at_utc DESC
"""

# Each DMS booking as its newest ACTIVE dump lists it (a dump repeats the month's bookings
# every day): the dealership's own record of the booking, whether or not it is in Verigence.
_DMS_BOOKINGS_SQL = """
    SELECT DISTINCT ON (r.dealer_id, COALESCE(NULLIF(r.booking_number, ''), NULLIF(r.dms_booking_number, ''),
                                            CAST(r.dump_id AS text) || ':' || CAST(r.row_no AS text)))
           r.dealer_id, d.dealer_name, r.outlet_id, o.outlet_name, r.outlet_label, r.event_date, r.model,
           r.consultant, r.journey_id, r.outcome, r.match_basis,
           r.raw ->> 'CUSTOMER MAILINGPOSTALCODE' AS pin, r.raw ->> 'CUSTOMER DISTRICT' AS district,
           r.raw ->> 'ENQUIRY SOURCE' AS enquiry_source, r.raw ->> 'ENQUIRY TYPE' AS enquiry_type,
           r.raw ->> 'PURCHASE TYPE' AS purchase_type, r.raw ->> 'BOOKING STAGE' AS booking_stage,
           r.raw ->> 'FUEL TYPE' AS fuel_type, r.raw ->> 'FINANCE ARRANGED BY' AS finance_by,
           u.business_date
    FROM auditcore.p2_dms_dump_rows r
    JOIN auditcore.p2_dms_dumps u
      ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id AND u.status = 'ACTIVE'
    JOIN auditcore.dealers d ON d.tenant_id = r.tenant_id AND d.dealer_id = r.dealer_id
    LEFT JOIN auditcore.dealer_outlets o
      ON o.tenant_id = r.tenant_id AND o.dealer_id = r.dealer_id AND o.outlet_id = r.outlet_id
    WHERE r.tenant_id = :t AND r.dump_kind = 'BOOKING'
    ORDER BY r.dealer_id, COALESCE(NULLIF(r.booking_number, ''), NULLIF(r.dms_booking_number, ''),
                                   CAST(r.dump_id AS text) || ':' || CAST(r.row_no AS text)),
             u.business_date DESC, u.uploaded_at_utc DESC, r.row_no
"""


def clean_pin(value: Any) -> str | None:
    """A PIN code as a sheet holds it ("751010", "751010.0", " 751 010 "); else None."""
    digits = re.sub(r"\.0+$", "", str(value or "").strip()).replace(" ", "")
    return digits if re.fullmatch(r"[1-9][0-9]{5}", digits) else None


def dms_bookings(connection: Connection, *, tenant_id: str) -> list[dict[str, Any]]:
    """Every booking in the dealerships' DMS booking dumps, once, as the newest dump has it."""
    out = []
    for r in ins._rows(connection, _DMS_BOOKINGS_SQL, t=tenant_id):
        stage = re.sub(r"\s+", " ", str(r["booking_stage"] or "")).strip().title()
        out.append({
            "dealerId": str(r["dealer_id"]), "dealer": r["dealer_name"],
            "outletId": None if r["outlet_id"] is None else str(r["outlet_id"]),
            "outlet": r["outlet_name"] or (r["outlet_label"] or "").strip().title() or "Outlet not mapped",
            "bookedOn": r["event_date"], "model": (r["model"] or "").strip().upper() or None,
            "consultant": (r["consultant"] or "").strip() or None,
            "journeyId": None if r["journey_id"] is None else str(r["journey_id"]),
            "strongMatch": r["match_basis"] in ("BOOKING_NUMBER", "ENQUIRY_NUMBER"),
            "pin": clean_pin(r["pin"]), "districtRaw": (r["district"] or "").strip() or None,
            "source": (r["enquiry_source"] or "").strip() or "Source not given",
            "enquiryType": (r["enquiry_type"] or "").strip() or "Not given",
            "purchaseType": (r["purchase_type"] or "").strip() or "Not given",
            "fuel": (r["fuel_type"] or "").strip().upper() or None,
            "financeBy": {"DEL": "Dealer", "SLF": "Self"}.get((r["finance_by"] or "").strip().upper()),
            "stage": stage or "Not given", "invoiced": stage == "Invoiced",
            "cancelled": stage.startswith("Cancel"), "dumpDate": r["business_date"],
        })
    return out


_REGISTER_KEY = "upper(regexp_replace(COALESCE(r.chassis, ''), '[^A-Za-z0-9]', '', 'g'))"
_DMS_REGISTER_SQL = f"""
    SELECT DISTINCT ON (r.dealer_id, {_REGISTER_KEY})
           r.dealer_id, d.dealer_name, r.outlet_id, r.event_date, r.journey_id, r.model
    FROM auditcore.p2_dms_dump_rows r
    JOIN auditcore.p2_dms_dumps u
      ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id AND u.status = 'ACTIVE'
    JOIN auditcore.dealers d ON d.tenant_id = r.tenant_id AND d.dealer_id = r.dealer_id
    WHERE r.tenant_id = :t AND r.dump_kind = 'DELIVERY' AND {_REGISTER_KEY} <> ''
    ORDER BY r.dealer_id, {_REGISTER_KEY}, u.business_date DESC, u.uploaded_at_utc DESC, r.row_no
"""


def delivery_register(connection: Connection, *, tenant_id: str, today: date) -> list[dict[str, Any]]:
    """Every vehicle in the dealerships' DMS delivery dumps, once (by chassis), as the newest dump
    has it: the dealership's own register of what it delivered, whether or not the file is in
    Verigence yet. A row with no chassis or no sane delivery date is left out."""
    out = []
    for r in ins._rows(connection, _DMS_REGISTER_SQL, t=tenant_id):
        day = r["event_date"]
        if day is None or day.year < 2000 or day > today:
            continue
        out.append({"dealerId": str(r["dealer_id"]), "dealer": r["dealer_name"],
                    "outletId": None if r["outlet_id"] is None else str(r["outlet_id"]), "day": day,
                    "journeyId": None if r["journey_id"] is None else str(r["journey_id"]),
                    "model": (r["model"] or "").strip().upper() or None})
    return out


def _model_key(value: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def _model_family(value: str | None) -> str:
    return (re.split(r"[^A-Z0-9]+", (value or "").upper().strip()) or [""])[0]


def register_segments(register: list[dict[str, Any]], facts: list[dict[str, Any]]) -> None:
    """Sets each register row's segment (PV / CV / Other). A row matched to a Journey takes the
    Journey's; an unmatched row takes what the register's own model text means on the matched
    rows (the same text first, else the same first word), so no model list is kept here."""
    by_id = {f["journeyId"]: f for f in facts}
    same: dict[str, Counter[str]] = defaultdict(Counter)
    family: dict[str, Counter[str]] = defaultdict(Counter)
    for row in register:
        fact = by_id.get(row["journeyId"] or "")
        row["segment"] = _SEGMENTS.get(ins.vehicle_category(fact or {}) or "")
        if row["segment"] and row["model"]:
            same[_model_key(row["model"])][row["segment"]] += 1
            family[_model_family(row["model"])][row["segment"]] += 1
    for row in register:
        if row["segment"] is None:
            seen = same.get(_model_key(row["model"])) or family.get(_model_family(row["model"]))
            row["segment"] = seen.most_common(1)[0][0] if seen else "Other"


def load_extras(
    connection: Connection, *, tenant_id: str, facts: list[dict[str, Any]], today: date,
    dms: list[dict[str, Any]] | None = None,
) -> None:
    """Adds to every fact what the delivered-only reports read: ``delivered`` (the delivery
    rule), ``deliveryDate`` and its source, the Deal Type, Customer Type, VIN month and age,
    the sales consultant and the DMS PIN."""
    by = {f["journeyId"]: f for f in facts}
    classes = {str(r["journey_id"]): r for r in ins._rows(connection, _CLASSIFICATIONS_SQL, t=tenant_id)}
    read_names = {str(r["journey_id"]): (r["value"] or "").strip()
                  for r in ins._rows(connection, _SALES_PERSON_SQL, t=tenant_id)}
    dms = dms_bookings(connection, tenant_id=tenant_id) if dms is None else dms
    dms_by_journey: dict[str, dict[str, Any]] = {}
    for row in dms:
        jid = row["journeyId"]
        if jid and (jid not in dms_by_journey or (row["strongMatch"] and not dms_by_journey[jid]["strongMatch"])):
            dms_by_journey[jid] = row
    known: dict[str, Counter[str]] = defaultdict(Counter)     # dealer -> DMS consultant key -> rows
    spelled: dict[str, Counter[str]] = defaultdict(Counter)   # key -> spellings
    for row in dms:
        if (key := name_key(row["consultant"])):
            known[row["dealerId"]][key] += 1
            spelled[key][re.sub(r"\s+", " ", row["consultant"]).strip().title()] += 1

    for jid, fact in by.items():
        # The delivery and its date are the facts' own (uc03_p2_delivery_facts, one rule for every report).
        fact["delivered"] = bool(fact["deliveryStarted"])
        fact["deliveryDate"] = fact["deliveredOn"]
        fact["deliveryDateSource"] = fact.get("deliveryDateSource")
        c = classes.get(jid) or {}
        fact["dealType"] = c.get("deal_type")
        fact["customerType"] = c.get("customer_type")
        fact["vinMonth"] = c.get("vin_manufacture_month")
        fact["vehicleAgeDays"] = c.get("vehicle_age_days")
        fact["ageReference"] = c.get("age_reference_kind")
        fact["hasVin"] = bool(c.get("vin_used"))
        booking = dms_by_journey.get(jid)
        fact["dmsBooking"] = booking
        fact["dmsPin"] = booking["pin"] if booking and booking["strongMatch"] else None
        fact["consultantKey"], fact["consultant"], fact["consultantFrom"] = None, None, None
        if booking and name_key(booking["consultant"]):
            fact["consultantKey"], fact["consultantFrom"] = name_key(booking["consultant"]), "DMS"
        elif name_key(read_names.get(jid)):
            fact["consultantKey"], fact["consultantFrom"] = name_key(read_names[jid]), "FORM"
            spelled[fact["consultantKey"]][re.sub(r"\s+", " ", read_names[jid]).strip().title()] += 1

    # A name read off a form, under the DMS's spelling of the same person at that dealership.
    by_dealer: dict[str, Counter[str]] = defaultdict(Counter)
    for fact in facts:
        if fact["consultantFrom"] == "FORM":
            by_dealer[fact["dealerId"] or ""][fact["consultantKey"]] += 1
    folded = {dealer: fold_names(keys, known.get(dealer, {})) for dealer, keys in by_dealer.items()}
    for fact in facts:
        key = fact["consultantKey"]
        if key is None:
            continue
        if fact["consultantFrom"] == "FORM":
            key = folded[fact["dealerId"] or ""].get(key, key)
            if key != fact["consultantKey"]:
                fact["consultantKey"] = key
                fact["consultantFrom"] = "FORM_AS_DMS" if key in known.get(fact["dealerId"] or "", {}) else "FORM_FOLDED"
        fact["consultant"] = spelled[key].most_common(1)[0][0] if spelled.get(key) else key.title()


# --------------------------------------------------------------------------- deliveries

def deliveries_report(deliveries: list[dict[str, Any]], bookings: list[dict[str, Any]], *,
                      today: date | None = None) -> dict[str, Any]:
    sound = ins.price_check(deliveries)

    def block(members: list[dict[str, Any]], open_bookings: int) -> dict[str, Any]:
        billed = [f for f in members if f["dealSheet"] and sound(f)]
        days = [d for d in (_days_to_deliver(f) for f in members) if d is not None]
        scopes = Counter(_scope_of(f) for f in members)
        return {
            "deliveries": len(members), "sharePercent": ins._pct(len(members), len(deliveries)),
            "inscope": scopes[INSCOPE], "outscope": scopes[OUTSCOPE],
            "otherScope": len(members) - scopes[INSCOPE] - scopes[OUTSCOPE],
            "withStatement": sum(1 for f in members if f["statement"]),
            "billedDeals": len(billed), "billedValue": ins._rupees(sum(f["exShowroom"] for f in billed)) or 0,
            "typicalExShowroom": ins._rupees(ins._median(f["exShowroom"] for f in billed)),
            "typicalDaysToDeliver": ins._median(days), "daysMeasuredOn": len(days),
            "openBookings": open_bookings,
        }

    def grouped(key_of: Callable[[dict[str, Any]], tuple[str, str, str | None]]) -> list[dict[str, Any]]:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        waiting: Counter[str] = Counter()
        labels: dict[str, tuple[str, str | None]] = {}
        for fact in deliveries:
            key, label, parent = key_of(fact)
            groups[key].append(fact)
            labels[key] = (label, parent)
        for fact in bookings:
            key, label, parent = key_of(fact)
            waiting[key] += 1
            labels.setdefault(key, (label, parent))
        rows = [{"key": key, "label": labels[key][0], "parent": labels[key][1],
                 "thin": len(groups.get(key, [])) < THIN, **block(groups.get(key, []), waiting[key])}
                for key in labels]
        return sorted(rows, key=lambda r: (-r["deliveries"], -r["openBookings"], r["label"]))

    dealers = sorted({f["dealer"] for f in [*deliveries, *bookings]})
    months: dict[str, dict[str, Any]] = {}

    def month_row(month: str) -> dict[str, Any]:
        return months.setdefault(month, {"month": month, "deliveries": 0, "openBookings": 0,
                                         "byDealer": dict.fromkeys(dealers, 0)})
    for fact in deliveries:
        if (month := _month(fact["deliveryDate"])) is not None:
            row = month_row(month)
            row["deliveries"] += 1
            row["byDealer"][fact["dealer"]] += 1
    for fact in bookings:
        if (month := _month(fact["bookingDate"])) is not None:
            month_row(month)["openBookings"] += 1

    all_days = [d for d in (_days_to_deliver(f) for f in deliveries) if d is not None]
    customer = Counter(f.get("customerType") or "NOT_SET" for f in deliveries)
    sources = Counter(f.get("deliveryDateSource") or "NONE" for f in deliveries)
    return {
        "basis": {
            "deliveries": len(deliveries), "openBookings": len(bookings), "thinBelow": THIN,
            "withStatement": sum(1 for f in deliveries if f["statement"]),
            "modelNotResolved": sum(1 for f in deliveries if not f["model"]),
            "dealTypeNotSet": sum(1 for f in deliveries if _scope_of(f) == NOT_SET),
            "dateFromGatePass": sources["GATE_PASS"], "dateFromDms": sources["DMS"], "dateFromNdc": sources["NDC"],
            "dateFromRecord": sources["RECORDED"], "dateFromReceipt": sources["RECEIPT"],
            "dateFromStart": sources["STARTED"],
        },
        "network": block(deliveries, len(bookings)),
        "dealerNames": dealers,
        "months": [months[m] for m in sorted(months)],
        "customerTypes": [{"key": key, "label": key.replace("_", " ").title(), "deliveries": n}
                          for key, n in customer.most_common()],
        "daysToDeliverBands": [{"band": label, "deals": sum(1 for d in all_days if low <= d < high)}
                               for label, low, high in ins._DAYS_BANDS],
        "dealers": grouped(lambda f: (f["dealerId"] or "-", f["dealer"], None)),
        "outlets": grouped(lambda f: (f["outletId"] or "-", f["outlet"], f["dealer"])),
        "models": grouped(lambda f: (_model(f), _model(f), f["category"])),
        "categories": ins.category_rows(grouped(ins.category_group)),
        "notes": [
            ("A delivery is a Journey with its own vehicle's VIN or chassis number on file: the same count the "
             "Journey list shows. It is placed in a month by its delivery date: the gate pass's, else the "
             "recorded date, else the day the delivery was started."),
            ("Bookings still open are live Journeys that are not a delivery yet, placed by their booking date. "
             "Once a booking is delivered it is counted as a delivery only."),
            ("Billed value is the ex-showroom price on the dealer's statement or cost sheet; a price far from "
             "what its model bills at is left out."),
            "Inscope / Outscope is the Journey's Deal Type; MR, Lease, Bulk and not-yet-set are counted as other.",
        ],
    }


def _days_to_deliver(fact: dict[str, Any]) -> int | None:
    if not fact["bookingDateRead"] or fact["deliveryDate"] is None or fact["bookingDate"] is None:
        return None
    days = (fact["deliveryDate"] - fact["bookingDate"]).days
    return days if days >= 0 else None


# --------------------------------------------------------------------------- products

def charged_per_delivery(members: list[dict[str, Any]]) -> int | None:
    """Rupees charged with the car per delivery: insurance premium, accessories, FASTag,
    RSA and extended warranty (the loan is the financier's money, not the dealership's)."""
    total = sum((ins._value(f, key) or 0) for f in members for key in _PRODUCT_KEYS
                if key not in ("finance", "scrappage") and ins._taken(f, key))
    return _avg(total, len(members))


def products_report(deliveries: list[dict[str, Any]]) -> dict[str, Any]:
    deals = [f for f in deliveries if f["statement"]]

    def cells(members: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        out = ins._product_cells(members)
        for key, cell in out.items():
            cell["perDelivery"] = _avg(cell["amount"] or 0, len(members)) if key != "finance" else None
        return out

    earned = charged_per_delivery

    def grouped(key_of: Callable[[dict[str, Any]], tuple[str, str, str | None]]) -> list[dict[str, Any]]:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        labels: dict[str, tuple[str, str | None]] = {}
        for fact in deals:
            key, label, parent = key_of(fact)
            groups[key].append(fact)
            labels[key] = (label, parent)
        rows = [{"key": key, "label": labels[key][0], "parent": labels[key][1], "deals": len(members),
                 "thin": len(members) < ins.THIN_SAMPLE, "products": cells(members),
                 "perDelivery": earned(members)} for key, members in groups.items()]
        return sorted(rows, key=lambda r: (-r["deals"], r["label"]))

    placed = ins.placement_counts(deals)
    return {
        "basis": {"deliveries": len(deliveries), "statementDeals": len(deals),
                  "withoutStatement": len(deliveries) - len(deals), "thinBelow": ins.THIN_SAMPLE},
        "products": [{"key": key, "label": label, "how": how} for key, label, how in ins.PRODUCTS],
        "network": {"deals": len(deals), "products": cells(deals), "perDelivery": earned(deals)},
        "insuranceChannels": [{"key": key, "label": label, "deals": placed[key],
                               "inhouse": key == ins.PLACED_INHOUSE}
                              for key, label in ins.PLACEMENT_LABELS.items() if placed[key]],
        "dealers": grouped(lambda f: (f["dealerId"] or "-", f["dealer"], None)),
        "outlets": grouped(lambda f: (f["outletId"] or "-", f["outlet"], f["dealer"])),
        "models": grouped(lambda f: (_model(f), _model(f), f["category"])),
        "scopes": grouped(lambda f: (_scope_of(f), SCOPE_LABELS.get(_scope_of(f), _scope_of(f)), None)),
        "notes": [
            ("Every figure is of deliveries (the vehicle's VIN or chassis number on file) that have the account "
             "statement (NDC) or Tally customer ledger on file: the statement is where FASTag, RSA, extended "
             "warranty, accessories and insurance are charged. A delivery with no statement yet is not counted."),
            ("A product is taken when the statement charges it; in-house insurance when the insurance was placed "
             "through the dealership; finance when a finance record stands; scrappage when a Certificate of "
             "Deposit is on file."),
            ("Charged per delivery adds the insurance premium, accessories, FASTag, RSA and extended warranty "
             "charged with the car and divides by all the deliveries of the group, taken or not. It is what "
             "the customer was charged, not the dealership's margin."),
            f"A group with fewer than {ins.THIN_SAMPLE} such deliveries is marked: one deal moves its rate a lot.",
        ],
    }


# --------------------------------------------------------------------------- RSA, FASTag, extended warranty

ADDON_KEYS = ("rsa", "fastag", "extendedWarranty")


def addons_report(deliveries: list[dict[str, Any]]) -> dict[str, Any]:
    """RSA, FASTag and extended warranty on deliveries, each on its own: who sells it, on which
    models, against what the same models take elsewhere, and what selling it as often as the
    best dealership does would bill."""
    deals = [f for f in deliveries if f["statement"]]
    sound = ins.price_check(deliveries)
    by_model: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for fact in deals:
        by_model[_model(fact)].append(fact)
    model_rate = {key: {m: sum(1 for f in members if ins._taken(f, key)) / len(members)
                        for m, members in by_model.items()} for key in ADDON_KEYS}

    def cell(members: list[dict[str, Any]], key: str) -> dict[str, Any]:
        takers = [f for f in members if ins._taken(f, key)]
        amount = sum(ins._value(f, key) or 0 for f in takers)
        expected = sum(model_rate[key][_model(f)] for f in members)
        return {
            "taken": len(takers), "percent": ins._pct(len(takers), len(members)),
            "notTaken": len(members) - len(takers), "amount": ins._rupees(amount) or 0,
            "typical": _median_or_none(ins._value(f, key) for f in takers),
            # What the group would sell at the network's rate for each of its models.
            "expectedPercent": ins._pct(expected, len(members)), "gap": round(len(takers) - expected),
        }

    def block(members: list[dict[str, Any]]) -> dict[str, Any]:
        return {"deals": len(members), **{key: cell(members, key) for key in ADDON_KEYS}}

    cuts = _cuts(deals, block, sound)
    network = block(deals)
    # If every dealership sold the product as often as the one that sells it most (of those with
    # enough deliveries to say): the extra units, priced at what the product typically bills.
    reach = []
    for key in ADDON_KEYS:
        steady = [row for row in cuts["dealers"] if not row["thin"] and row[key]["percent"] is not None]
        if not steady:
            continue
        best = max(steady, key=lambda row: row[key]["percent"])
        typical = network[key]["typical"] or 0
        rows = [{"dealer": row["label"], "percent": row[key]["percent"],
                 "units": max(round(best[key]["percent"] / 100.0 * row["deals"]) - row[key]["taken"], 0)}
                for row in cuts["dealers"]]
        for row in rows:
            row["amount"] = ins._rupees(row["units"] * typical) or 0
        reach.append({"key": key, "bestDealer": best["label"], "bestPercent": best[key]["percent"],
                      "typical": typical or None, "units": sum(r["units"] for r in rows),
                      "amount": sum(r["amount"] for r in rows), "dealers": rows})
    labels = {key: label for key, label, _how in ins.PRODUCTS}
    return {
        "basis": {"deliveries": len(deliveries), "statementDeals": len(deals),
                  "withoutStatement": len(deliveries) - len(deals), "thinBelow": ins.THIN_SAMPLE,
                  "consultantDeals": CONSULTANT_DEALS},
        "products": [{"key": key, "label": labels[key]} for key in ADDON_KEYS],
        "network": network, **cuts, "reach": reach,
        "notes": [
            ("Of deliveries (the vehicle's VIN or chassis number on file) with the account statement (NDC) on "
             "file. A product is taken when the statement charges it; its typical charge is the middle one of "
             "the deliveries that took it."),
            ("Expected is what the group would sell at the network's rate for each of its models, so an outlet "
             "selling pick-ups is not measured against one selling SUVs. Gap is actual minus expected, in "
             "deliveries."),
            ("Matching the best dealership counts the extra deliveries each dealership would sell the product "
             "on at the rate of the dealership that sells it most, and prices them at the product's typical "
             "charge. It is what would be billed, not the margin on it."),
            f"A consultant is listed from {CONSULTANT_DEALS} deliveries with a statement.",
        ],
    }


# --------------------------------------------------------------------------- inscope against outscope

def scope_block(members: list[dict[str, Any]], sound: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    """Discount and excess discount on a set of deliveries with a deal sheet."""
    priced = [f for f in members if sound(f)]
    ex = sum(f["exShowroom"] for f in priced)
    given = sum(ins._given(f) for f in members)
    over = sum(_over(f) for f in members)
    over_deals = sum(1 for f in members if _has_over(f))
    return {
        "deliveries": len(members), "discounted": sum(1 for f in members if ins._given(f) > 0),
        "given": ins._rupees(given), "perCar": _avg(given, len(members)),
        "givenPercent": round(100.0 * sum(ins._given(f) for f in priced) / ex, 2) if ex else None,
        "typical": ins._rupees(ins._median(ins._given(f) for f in members if ins._given(f) > 0)),
        "excess": ins._rupees(over), "excessDeals": over_deals, "excessPerCar": _avg(over, len(members)),
        "excessDealsPercent": ins._pct(over_deals, len(members)), "thin": len(members) < THIN,
    }


def discount_report(deliveries: list[dict[str, Any]]) -> dict[str, Any]:
    billed = [f for f in deliveries if f["dealSheet"]]
    sound = ins.price_check(deliveries)

    def by_scope(members: list[dict[str, Any]]) -> dict[str, Any]:
        inscope = [f for f in members if _scope_of(f) == INSCOPE]
        outscope = [f for f in members if _scope_of(f) == OUTSCOPE]
        a, b = scope_block(inscope, sound), scope_block(outscope, sound)
        return {
            "deliveries": len(members), "inscope": a, "outscope": b, "all": scope_block(members, sound),
            # What an Outscope car gets over an Inscope car of the same group; None when either side is empty.
            "perCarGap": None if a["perCar"] is None or b["perCar"] is None else b["perCar"] - a["perCar"],
        }

    def grouped(key_of: Callable[[dict[str, Any]], tuple[str, str, str | None]]) -> list[dict[str, Any]]:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        labels: dict[str, tuple[str, str | None]] = {}
        for fact in billed:
            key, label, parent = key_of(fact)
            groups[key].append(fact)
            labels[key] = (label, parent)
        rows = [{"key": key, "label": labels[key][0], "parent": labels[key][1], **by_scope(members)}
                for key, members in groups.items()]
        return sorted(rows, key=lambda r: (-r["deliveries"], r["label"]))

    bands = []
    for label, low, high in AGE_BANDS:
        members = [f for f in billed if (age := age_at_sale(f)) is not None and low <= age < high]
        bands.append({"band": label, **scope_block(members, sound)})
    kinds: dict[str, dict[str, Any]] = {}
    for fact in billed:
        scope = _scope_of(fact)
        for line in fact["discounts"]:
            entry = kinds.setdefault(line["key"], {"key": line["key"], "label": ins.discount_label(str(line["key"])),
                                                   "inscope": 0.0, "outscope": 0.0, "other": 0.0})
            entry["inscope" if scope == INSCOPE else "outscope" if scope == OUTSCOPE else "other"] += line["amount"]
    kind_rows = sorted(({**k, "inscope": ins._rupees(k["inscope"]), "outscope": ins._rupees(k["outscope"]),
                         "other": ins._rupees(k["other"])} for k in kinds.values()),
                       key=lambda r: -((r["inscope"] or 0) + (r["outscope"] or 0) + (r["other"] or 0)))
    other = [f for f in billed if _scope_of(f) not in (INSCOPE, OUTSCOPE)]
    return {
        "basis": {
            "deliveries": len(deliveries), "billedDeliveries": len(billed),
            "withoutDealSheet": len(deliveries) - len(billed), "otherScope": len(other), "thinBelow": THIN,
            "oldStockDays": OLD_STOCK_DAYS,
        },
        "network": by_scope(billed),
        "models": grouped(lambda f: (_model(f), _model(f), f["category"])),
        "dealers": grouped(lambda f: (f["dealerId"] or "-", f["dealer"], None)),
        "outlets": grouped(lambda f: (f["outletId"] or "-", f["outlet"], f["dealer"])),
        "ageBands": bands,
        "byDiscount": kind_rows,
        "notes": [
            ("Deliveries with the dealer's statement or cost sheet on file, split by the Journey's Deal Type: "
             "Inscope is booked on or after 1 Sep 2026 with a vehicle under 90 days old at its invoice; Outscope "
             "is booked earlier or 90 days and older. MR, Lease, Bulk and not-yet-set are in the totals only."),
            ("Discount per car is every discount line of the Deal added up, divided by all the deliveries of "
             "the group, discounted or not. Given % is discount over the billed ex-showroom."),
            ("Excess discount is the Deal's own over-entitlement lines (the Excess Discount screen's figure): "
             "what was given above the price masters' entitlement, line by line."),
            f"A side with fewer than {THIN} deliveries is marked: its average is one or two deals.",
        ],
    }


# --------------------------------------------------------------------------- sales consultants

def consultants_report(deliveries: list[dict[str, Any]]) -> dict[str, Any]:
    billed = [f for f in deliveries if f["dealSheet"]]
    sound = ins.price_check(deliveries)
    priced = [f for f in billed if sound(f)]
    rate: dict[str, float] = {}
    for model in {_model(f) for f in priced}:
        members = [f for f in priced if _model(f) == model]
        ex = sum(f["exShowroom"] for f in members)
        rate[model] = sum(ins._given(f) for f in members) / ex if ex else 0.0

    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for fact in deliveries:
        if fact.get("consultantKey"):
            groups[(fact["dealerId"] or "-", fact["consultantKey"])].append(fact)

    def row(key: tuple[str, str], members: list[dict[str, Any]]) -> dict[str, Any]:
        sheet = [f for f in members if f["dealSheet"]]
        measured = [f for f in sheet if sound(f)]
        expected = sum(rate.get(_model(f), 0.0) * f["exShowroom"] for f in measured)
        given_measured = sum(ins._given(f) for f in measured)
        deals = [f for f in members if f["statement"]]
        outlets = Counter(f["outlet"] for f in members)
        models = Counter(_model(f) for f in members)
        block = scope_block(sheet, sound)
        return {
            "key": "|".join(key), "consultant": members[0]["consultant"], "dealer": members[0]["dealer"],
            "outlet": outlets.most_common(1)[0][0], "deliveries": len(members),
            "topModel": models.most_common(1)[0][0],
            "billedDeliveries": len(sheet), "given": block["given"], "perCar": block["perCar"],
            "givenPercent": block["givenPercent"],
            # Actual over what the same models get on the network: 1.00 is the network.
            "index": round(given_measured / expected, 2) if expected else None,
            "aboveExpected": ins._rupees(given_measured - expected) if expected else None,
            "excess": block["excess"], "excessDeals": block["excessDeals"],
            "statementDeals": len(deals),
            "products": {key: ins._pct(sum(1 for f in deals if ins._taken(f, key)), len(deals))
                         for key in _PRODUCT_KEYS},
            # Rupees of accessories billed per delivery with a statement, none counted as nil.
            "accessoriesPerDelivery": _avg(sum(_accessories(f) for f in deals), len(deals)),
            # Rupees charged with the car per delivery (premium, accessories, FASTag, RSA, warranty).
            "chargedPerDelivery": charged_per_delivery(deals),
            "outscope": sum(1 for f in members if _scope_of(f) == OUTSCOPE),
        }

    listed = [row(key, members) for key, members in groups.items() if len(members) >= CONSULTANT_MIN]
    listed.sort(key=lambda r: (-r["deliveries"], r["consultant"]))
    few = [members for members in groups.values() if len(members) < CONSULTANT_MIN]
    named = sum(len(m) for m in groups.values())
    sources = Counter(f.get("consultantFrom") or "NONE" for f in deliveries)
    return {
        "basis": {
            "deliveries": len(deliveries), "named": named, "notNamed": len(deliveries) - named,
            "fromDms": sources["DMS"], "fromForm": sources["FORM"] + sources["FORM_FOLDED"],
            "formAsDms": sources["FORM_AS_DMS"],
            "listedFrom": CONSULTANT_MIN, "consultantsListed": len(listed),
            "consultantsWithFew": len(few), "deliveriesWithFew": sum(len(m) for m in few),
        },
        "products": [{"key": key, "label": label, "how": how} for key, label, how in ins.PRODUCTS],
        "network": {**scope_block(billed, sound), "statementDeals": sum(1 for f in deliveries if f["statement"]),
                    "accessoriesPerDelivery": _avg(sum(_accessories(f) for f in deliveries if f["statement"]),
                                                   sum(1 for f in deliveries if f["statement"])),
                    "chargedPerDelivery": charged_per_delivery([f for f in deliveries if f["statement"]]),
                    "products": {key: ins._pct(sum(1 for f in deliveries if f["statement"] and ins._taken(f, key)),
                                               sum(1 for f in deliveries if f["statement"]))
                                 for key in _PRODUCT_KEYS}},
        "consultants": listed,
        "notes": [
            ("The sales consultant is the DMS booking dump's consultant on the Journey's own booking; where the "
             "booking is not in a dump, the sales person read from the booking form or docket. A name read off "
             "a form is put under the DMS's spelling at the same dealership (else under the commoner spelling "
             "read there) only when it is plainly the same name; otherwise it stays as read, so a handwritten "
             "name can still appear under two spellings."),
            (f"A consultant is listed from {CONSULTANT_MIN} deliveries in the period; the others are counted "
             "together above the table."),
            ("Index is the discount a consultant gave over what the same models get across the network "
             "(1.00 is the network): it does not punish a consultant for selling the models that carry more "
             "discount. Excess is the Deal's over-entitlement lines on their deliveries."),
            "Product rates are of the consultant's deliveries with the account statement (NDC) on file.",
        ],
    }


# --------------------------------------------------------------------------- age of the stock delivered

def stock_report(deliveries: list[dict[str, Any]]) -> dict[str, Any]:
    aged = [(f, age) for f in deliveries if (age := age_at_sale(f)) is not None]
    sound = ins.price_check(deliveries)

    def block(members: list[tuple[dict[str, Any], int]]) -> dict[str, Any]:
        ages = [age for _f, age in members]
        old = [(f, age) for f, age in members if age >= OLD_STOCK_DAYS]
        old_billed = [f for f, _age in old if f["dealSheet"]]
        fresh_billed = [f for f, age in members if age < OLD_STOCK_DAYS and f["dealSheet"]]
        return {
            "measured": len(members), "averageAge": round(sum(ages) / len(ages)) if ages else None,
            "typicalAge": ins._median(ages), "oldestAge": max(ages) if ages else None,
            "old": len(old), "oldPercent": ins._pct(len(old), len(members)),
            "veryOld": sum(1 for age in ages if age >= 180),
            "bands": {label: sum(1 for age in ages if low <= age < high) for label, low, high in AGE_BANDS},
            "oldPerCar": _avg(sum(ins._given(f) for f in old_billed), len(old_billed)),
            "freshPerCar": _avg(sum(ins._given(f) for f in fresh_billed), len(fresh_billed)),
            "oldDiscount": ins._rupees(sum(ins._given(f) for f in old_billed)),
        }

    def grouped(key_of: Callable[[dict[str, Any]], tuple[str, str, str | None]]) -> list[dict[str, Any]]:
        groups: dict[str, list[tuple[dict[str, Any], int]]] = defaultdict(list)
        labels: dict[str, tuple[str, str | None]] = {}
        for fact, age in aged:
            key, label, parent = key_of(fact)
            groups[key].append((fact, age))
            labels[key] = (label, parent)
        rows = [{"key": key, "label": labels[key][0], "parent": labels[key][1],
                 "thin": len(members) < ins.THIN_SAMPLE, **block(members)} for key, members in groups.items()]
        return sorted(rows, key=lambda r: (-r["old"], -(r["oldPercent"] or 0), r["label"]))

    made = Counter(_month(f["vinMonth"]) for f, _age in aged if f.get("vinMonth"))
    billed = [f for f in deliveries if f["dealSheet"]]
    bands = []
    for label, low, high in AGE_BANDS:
        members = [f for f in billed if (age := age_at_sale(f)) is not None and low <= age < high]
        bands.append({"band": label, **scope_block(members, sound)})
    oldest = sorted(((f, age) for f, age in aged if age >= OLD_STOCK_DAYS), key=lambda pair: -pair[1])
    return {
        "basis": {
            "deliveries": len(deliveries), "measured": len(aged), "notMeasured": len(deliveries) - len(aged),
            "oldStockDays": OLD_STOCK_DAYS, "thinBelow": ins.THIN_SAMPLE,
        },
        "bandLabels": [label for label, _low, _high in AGE_BANDS],
        "network": block(aged),
        "dealers": grouped(lambda f: (f["dealerId"] or "-", f["dealer"], None)),
        "outlets": grouped(lambda f: (f["outletId"] or "-", f["outlet"], f["dealer"])),
        "models": grouped(lambda f: (_model(f), _model(f), f["category"])),
        "discountByAge": bands,
        "madeMonths": [{"month": month, "vehicles": made[month]} for month in sorted(made)],
        "oldest": [{
            "journeyId": f["journeyId"], "reference": f["reference"], "dealer": f["dealer"], "outlet": f["outlet"],
            "model": _model(f), "variant": f["variant"], "ageDays": age, "madeMonth": _month(f.get("vinMonth")),
            "deliveryDate": None if f["deliveryDate"] is None else f["deliveryDate"].isoformat(),
            "dealType": SCOPE_LABELS.get(_scope_of(f), _scope_of(f)),
            "given": ins._rupees(ins._given(f)) if f["dealSheet"] else None,
            "consultant": f.get("consultant"),
        } for f, age in oldest[:200]],
        "notes": [
            ("The age of a vehicle when it was sold: from the 1st of the month its VIN names as the month of "
             "manufacture (a Mahindra VIN carries the year and the month) to its invoice date, else its "
             "delivery date. A VIN gives the month only, so an age is up to 30 days more than the true one."),
            (f"Older stock is {OLD_STOCK_DAYS} days and above, the same mark that makes a delivery Outscope. "
             "This is the stock that was delivered: Verigence sees a vehicle when it is sold, so vehicles "
             "still lying unsold in the yard are not in these figures."),
            ("Discount per car on older and on fresher stock is on the deliveries with the dealer's statement "
             "or cost sheet on file."),
            "A delivery with no readable Mahindra VIN, or an invoice dated before the VIN's month, is not measured.",
        ],
    }


# --------------------------------------------------------------------------- customer outreach (DMS)

def _booking_map(places: list[dict[str, Any]]) -> dict[str, Any]:
    """The customer map's cells (one per PIN, district and outlet), the localities of each PIN and
    how many bookings carry a PIN the map cannot place -- from DMS bookings placed by a PIN."""
    cells: dict[tuple[Any, ...], dict[str, Any]] = {}
    for place in places:
        r = place["row"]
        if not (place["pin"] or place["districtKey"]):
            continue
        key = (place["pin"], place["districtKey"], r["outletId"] or r["outlet"])
        cell = cells.setdefault(key, {
            "pin": place["pin"], "onMap": place["onMap"], "district": place["district"],
            "dealerId": r["dealerId"], "dealer": r["dealer"], "outletId": r["outletId"], "outlet": r["outlet"],
            # The DMS writes a model description per variant: no model split on this map.
            "model": None, "journeys": 0, "delivered": 0, "deals": 0, "products": {}})
        cell["journeys"] += 1
        cell["delivered"] += 1 if r["invoiced"] else 0
    return {
        "cells": sorted(cells.values(), key=lambda c: (c["pin"] or "", c["district"] or "", c["outlet"] or "")),
        "localities": {p["pin"]: p["localities"][:LOCALITIES_SHOWN] for p in places if p["pin"] and p.get("localities")},
        "offMap": sum(1 for p in places if p["pin"] and not p["onMap"]),
    }


def _place_rows(places: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """The placed rows by district and by PIN code (whichever PIN placed them)."""
    district_rows: dict[str, dict[str, Any]] = {}
    pin_rows: dict[str, dict[str, Any]] = {}
    for place in places:
        r = place["row"]
        if place["districtKey"]:
            entry = district_rows.setdefault(place["districtKey"], {
                "key": place["districtKey"], "label": place["district"], "bookings": 0, "invoiced": 0,
                "pins": set(), "byDealer": Counter(), "outlets": Counter()})
            entry["bookings"] += 1
            entry["invoiced"] += r["invoiced"]
            entry["byDealer"][r["dealer"]] += 1
            entry["outlets"][r["outlet"]] += 1
            if place["pin"]:
                entry["pins"].add(place["pin"])
        if place["pin"]:
            entry = pin_rows.setdefault(place["pin"], {
                "key": place["pin"], "label": place["pin"], "district": place["district"], "bookings": 0, "invoiced": 0,
                "localities": (place.get("localities") or [])[:LOCALITIES_SHOWN], "byDealer": Counter()})
            entry["bookings"] += 1
            entry["invoiced"] += r["invoiced"]
            entry["byDealer"][r["dealer"]] += 1
    return district_rows, pin_rows


def _district_list(rows: dict[str, dict[str, Any]], total: int) -> list[dict[str, Any]]:
    return sorted(({**e, "pins": len(e["pins"]), "byDealer": dict(e["byDealer"]),
                    "sharePercent": ins._pct(e["bookings"], total),
                    "invoicedPercent": ins._pct(e["invoiced"], e["bookings"]),
                    "outlets": [{"outlet": name, "bookings": n} for name, n in e["outlets"].most_common(4)]}
                   for e in rows.values()), key=lambda r: (-r["bookings"], r["label"] or ""))


def _pin_list(rows: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(({**e, "byDealer": dict(e["byDealer"]), "invoicedPercent": ins._pct(e["invoiced"], e["bookings"])}
                   for e in rows.values()), key=lambda r: (-r["bookings"], r["label"]))[:300]


NOT_IN_DMS = "No DMS booking matched"


def delivery_rows(deliveries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The deliveries in scope, shaped like DMS booking rows, so the outreach report reads them the
    same way: one row a delivery (the same deliveries every other report counts), carrying what
    its own DMS booking says of the customer where that booking is matched for certain."""
    out = []
    for fact in deliveries:
        booking = fact.get("dmsBooking") or {}
        known = booking if booking.get("strongMatch") else {}
        out.append({
            "dealerId": fact["dealerId"], "dealer": fact["dealer"], "outletId": fact["outletId"],
            "outlet": fact["outlet"], "bookedOn": fact["deliveryDate"], "model": fact["model"],
            "consultant": fact.get("consultant"), "journeyId": fact["journeyId"], "strongMatch": bool(known),
            "pin": fact.get("dmsPin"), "districtRaw": known.get("districtRaw"),
            "source": known.get("source") or NOT_IN_DMS, "enquiryType": known.get("enquiryType") or NOT_IN_DMS,
            "purchaseType": known.get("purchaseType") or NOT_IN_DMS, "fuel": known.get("fuel"),
            "financeBy": known.get("financeBy"), "stage": "Delivered", "invoiced": True, "cancelled": False,
            "dumpDate": known.get("dumpDate"), "inDms": bool(known),
        })
    return out


_OUTREACH_NOTES = {
    "bookings": [
        ("These are the bookings in the dealerships' own DMS booking dumps (Data uploads), each booking "
         "once as its newest dump lists it, whether or not its file is in Verigence yet. The dumps carry "
         "the month to date, so the period starts with the first dump uploaded. The date filters here "
         "are DMS booking dates."),
        ("The place is the customer's mailing PIN code in the DMS (the DMS PIN). It names the district "
         "where the postal directory knows it; otherwise the DMS's own district column is used. The PIN "
         "on the customer's KYC papers is kept apart and is what the Customer catchment report uses."),
        ("The map can place the same bookings by either PIN. By the KYC PIN a booking is placed where the "
         "address proof on its Verigence file says; a booking whose file is not in Verigence yet, or whose "
         "KYC papers gave no PIN, cannot be placed that way. The charts and tables below the map stay on the DMS PIN."),
        ("Invoiced is the DMS's own booking stage; it is not the count of deliveries (choose Deliveries above "
         "for those). Share invoiced is not a conversion rate of enquiries: only enquiries that became "
         "bookings are in a booking dump."),
        "Enquiry source, enquiry type and purchase type are as the dealership keyed them in the DMS.",
    ],
    "deliveries": [
        ("These are the deliveries every other report here counts: a Journey with its own vehicle's VIN or "
         "chassis number on file, by delivery date. The date filters here are delivery dates."),
        ("By the DMS PIN a delivery is placed by the customer's mailing PIN code on its own DMS booking, where "
         "that booking is matched to the file by its booking or enquiry number. By the KYC PIN it is placed "
         "where the address proof on its file says. A delivery with neither cannot be placed on that map."),
        ("Enquiry source, enquiry type, purchase type and fuel are what the delivery's own DMS booking says. "
         "A delivery whose booking is not in a booking dump on file (the dumps start with the first one "
         f"uploaded), or is not matched to it by number, is listed as '{NOT_IN_DMS}'."),
    ],
}


def outreach_report(
    rows: list[dict[str, Any]], facts: list[dict[str, Any]], *, master: dict[str, dict[str, Any]] | None = None,
    outlet_pin: dict[str, str] | None = None, outlines: list[dict[str, Any]] | None = None,
    basis: str = "bookings",
) -> dict[str, Any]:
    """``rows``: the DMS bookings in scope (``dms_bookings``), or the deliveries in scope shaped the
    same way (``delivery_rows``, ``basis="deliveries"``); ``facts``: the Journeys in scope, for the
    KYC PIN of each row's own file and how often the two PINs agree."""
    master = master or {}
    places = [{"pin": r["pin"], "districtRaw": r["districtRaw"], "row": r} for r in rows]
    ins._resolve_districts(places, master)
    # The same bookings by the other address (product owner 2026-11-30: "option to see on the map
    # either with DMS Pin or with the KYC Pin"): the PIN on the KYC papers of the booking's own
    # Journey. A booking whose file is not in Verigence, or has no KYC PIN read, has none.
    by_journey = {f["journeyId"]: f for f in facts}
    kyc_places = []
    for r in rows:
        fact = by_journey.get(r["journeyId"]) if r["journeyId"] else None
        if fact is not None and fact.get("pin"):
            kyc_places.append({"pin": fact["pin"], "districtRaw": fact.get("districtRaw"), "row": r})
    ins._resolve_districts(kyc_places, master)

    def table(key_of: Callable[[dict[str, Any]], str | None], limit: int | None = None) -> list[dict[str, Any]]:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            if (key := key_of(r)) is not None:
                groups[key].append(r)
        out = [{
            "key": key, "label": key, "bookings": len(members),
            "sharePercent": ins._pct(len(members), len(rows)),
            "invoiced": sum(1 for r in members if r["invoiced"]),
            "invoicedPercent": ins._pct(sum(1 for r in members if r["invoiced"]), len(members)),
            "cancelled": sum(1 for r in members if r["cancelled"]),
            "byDealer": dict(Counter(r["dealer"] for r in members)),
            "thin": len(members) < ins.THIN_SAMPLE,
        } for key, members in groups.items()]
        out.sort(key=lambda r: (-r["bookings"], r["label"]))
        return out[:limit] if limit else out

    district_rows, pin_rows = _place_rows(places)
    kyc_district_rows, kyc_pin_rows = _place_rows(kyc_places)

    both = [f for f in facts if f.get("dmsPin") and f.get("pin")]
    same_district = sum(1 for f in both if f["dmsPin"] in master and f["pin"] in master
                        and master[f["dmsPin"]]["district"] == master[f["pin"]]["district"])
    days = [r["bookedOn"] for r in rows if r["bookedOn"] is not None]
    dumps = [r["dumpDate"] for r in rows if r["dumpDate"] is not None]
    return {
        "basis": {
            "bookings": len(rows), "invoiced": sum(1 for r in rows if r["invoiced"]),
            "cancelled": sum(1 for r in rows if r["cancelled"]),
            "inVerigence": sum(1 for r in rows if r["journeyId"]),
            # For deliveries: how many have their own DMS booking matched for certain.
            "inDms": sum(1 for r in rows if r.get("inDms", True)),
            "withPin": sum(1 for r in rows if r["pin"]),
            "pinOnMap": sum(1 for p in places if p["row"]["pin"] and p["onMap"]),
            "withDistrict": sum(1 for p in places if p["districtKey"]),
            "pins": len(pin_rows), "districts": len(district_rows),
            "firstBooking": min(days).isoformat() if days else None,
            "lastBooking": max(days).isoformat() if days else None,
            "dumpUpTo": max(dumps).isoformat() if dumps else None,
            "kycCompared": len(both), "kycSamePin": sum(1 for f in both if f["dmsPin"] == f["pin"]),
            "kycSameDistrict": same_district, "thinBelow": ins.THIN_SAMPLE,
        },
        "dealerNames": sorted({r["dealer"] for r in rows}),
        "districts": _district_list(district_rows, len(rows)),
        "pins": _pin_list(pin_rows),
        "sources": table(lambda r: r["source"]),
        "enquiryTypes": table(lambda r: r["enquiryType"]),
        "purchaseTypes": table(lambda r: r["purchaseType"]),
        "financeBy": table(lambda r: r["financeBy"]),
        "fuels": table(lambda r: r["fuel"]),
        "map": {
            "boundaries": outlines or [],
            **_booking_map(places),
            "outlets": sorted(
                ({"outletId": oid, "outlet": outlet, "dealerId": did, "dealer": dealer,
                  "pin": (outlet_pin or {}).get(oid)}
                 for oid, outlet, did, dealer in {(r["outletId"], r["outlet"], r["dealerId"], r["dealer"])
                                                  for r in rows if r["outletId"]}),
                key=lambda o: (o["dealer"] or "", o["outlet"] or "")),
        },
        # The same bookings placed by the KYC PIN; the boundaries and outlets are the map's above.
        "kycMap": {**_booking_map(kyc_places), "placed": len(kyc_places),
                   "districts": _district_list(kyc_district_rows, len(rows)), "pins": _pin_list(kyc_pin_rows),
                   "noFile": sum(1 for r in rows if not (r["journeyId"] and r["journeyId"] in by_journey)),
                   "noPin": sum(1 for r in rows if r["journeyId"] in by_journey and not by_journey[r["journeyId"]].get("pin"))},
        "notes": _OUTREACH_NOTES[basis],
    }


# --------------------------------------------------------------------------- the market

@lru_cache(maxsize=1)
def market_figures() -> dict[str, Any]:
    """Published retail figures (reference data kept with the code): see the file's own notes."""
    return json.loads(MARKET_FILE.read_text(encoding="utf-8"))


_OWN_SEGMENTS = ("PV", "CV", "Other")


def _pct_change(after: float | None, before: float | None, *, least: int = 1) -> float | None:
    if after is None or not before or before < least:
        return None
    return round(100.0 * (after - before) / before, 1)


def _share(part: float | None, whole: float | None, digits: int = 1) -> float | None:
    return round(100.0 * part / whole, digits) if part is not None and whole else None


def _points(now: float | None, before: float | None) -> float | None:
    return round(now - before, 1) if now is not None and before is not None else None


def _next_month(month: str) -> str:
    year, number = int(month[:4]), int(month[5:7])
    return f"{year + (number == 12)}-{number % 12 + 1:02d}"


def own_units(deliveries: list[dict[str, Any]], register: list[dict[str, Any]], *, today: date) -> dict[str, Any]:
    """Each dealership's deliveries month by month, from the fuller of its two records: the
    deliveries in Verigence (VIN on file) and its own DMS delivery register. A month counts as
    measured (fit to compare with another) from the first month the register covers from its
    start, or, with no register, from the month after the first with enough deliveries in
    Verigence; the current month never is."""
    counts: dict[str, Counter[tuple[str, str, str]]] = {"VERIGENCE": Counter(), "DMS": Counter()}
    days: dict[str, Counter[tuple[str, date]]] = {"VERIGENCE": Counter(), "DMS": Counter()}
    for fact in deliveries:
        if fact["deliveryDate"] is not None:
            segment = _SEGMENTS.get(ins.vehicle_category(fact) or "") or "Other"
            counts["VERIGENCE"][(fact["dealer"], _month(fact["deliveryDate"]), segment)] += 1
            days["VERIGENCE"][(fact["dealer"], fact["deliveryDate"])] += 1
    for row in register:
        counts["DMS"][(row["dealer"], _month(row["day"]), row.get("segment") or "Other")] += 1
        days["DMS"][(row["dealer"], row["day"])] += 1
    current = _month(today)
    units: dict[tuple[str, str, str], int] = {}
    record: dict[tuple[str, str], dict[str, Any]] = {}
    measured: dict[str, set[str]] = {}
    dealers = sorted({key[0] for kind in counts.values() for key in kind})
    for dealer in dealers:
        months = sorted({key[1] for kind in counts.values() for key in kind if key[0] == dealer})
        register_days = sorted(day for (name, day) in days["DMS"] if name == dealer)
        for month in months:
            both = {kind: sum(counts[kind][(dealer, month, s)] for s in _OWN_SEGMENTS) for kind in counts}
            source = "DMS" if both["DMS"] > both["VERIGENCE"] else "VERIGENCE"
            record[(dealer, month)] = {"verigence": both["VERIGENCE"], "register": both["DMS"] or None, "source": source}
            for segment in _OWN_SEGMENTS:
                units[(dealer, month, segment)] = counts[source][(dealer, month, segment)]
        if register_days:
            first = register_days[0]
            start = _month(first) if first.day <= 7 else _next_month(_month(first))
            covered = {m for m in months if start <= m <= _month(register_days[-1])}
        else:
            enough = [m for m in months if record[(dealer, m)]["verigence"] >= MARKET_MIN_UNITS]
            covered = set(enough[1:])
        measured[dealer] = {m for m in covered if m < current}
    return {"dealers": dealers, "units": units, "record": record, "measured": measured, "days": days, "current": current}


def growth_block(raw: dict[str, Any], own: dict[str, Any], *, home_maker: str) -> dict[str, Any] | None:
    """The state market against the same months a year before, the home maker inside it, and each
    dealership inside the home maker: who grew, and where each dealership's change came from."""
    months: list[str] = raw["months"]
    at = {m: i for i, m in enumerate(months)}
    complete = [m for m in months if m < raw["monthToDate"]]
    if not complete:
        return None
    year = complete[-1][:4]
    this = [m for m in complete if m[:4] == year]
    before = [f"{int(m[:4]) - 1}{m[4:]}" for m in this]
    if any(m not in at for m in before):
        return None

    def take(series: list[int | None], wanted: list[str]) -> list[int | None]:
        return [series[at[m]] for m in wanted]

    def total(values: list[int | None]) -> int:
        return sum(v or 0 for v in values)

    def compare(market: list[int | None], last: list[int | None], home: list[int | None],
                home_last: list[int | None]) -> dict[str, Any]:
        share, share_last = _share(total(home), total(market)), _share(total(home_last), total(last))
        return {"market": total(market), "marketLastYear": total(last),
                "marketYoyPercent": _pct_change(total(market), total(last)),
                "home": total(home), "homeLastYear": total(home_last),
                "homeYoyPercent": _pct_change(total(home), total(home_last)),
                "sharePercent": share, "shareLastYearPercent": share_last, "sharePoints": _points(share, share_last)}

    state_home: dict[str, int] = Counter()
    state_market: dict[str, int] = Counter()
    segments = []
    for seg in raw["segments"]:
        home_all = next((m["units"] for m in seg["makers"] if m["maker"] == home_maker), [None] * len(months))
        for m in months:
            state_home[m] += home_all[at[m]] or 0
            state_market[m] += seg["total"][at[m]] or 0
        market, last = take(seg["total"], this), take(seg["total"], before)
        home, home_last = take(home_all, this), take(home_all, before)
        share = [_share(a, b) for a, b in zip(home, market, strict=True)]
        share_last = [_share(a, b) for a, b in zip(home_last, last, strict=True)]
        makers = []
        for maker in seg["makers"]:
            units, earlier = total(take(maker["units"], this)), total(take(maker["units"], before))
            now_share, then_share = _share(units, total(market)), _share(earlier, total(last))
            makers.append({"maker": maker["maker"], "home": maker["maker"] == home_maker, "units": units,
                           "lastYear": earlier, "yoyPercent": _pct_change(units, earlier, least=MARKET_MIN_UNITS),
                           "sharePercent": now_share, "sharePoints": _points(now_share, then_share)})
        makers.sort(key=lambda r: -r["units"])
        recent = this[-3:]
        recent_before = before[-3:]
        segments.append({
            "segment": seg["segment"], "label": seg["label"], "totalLabel": seg["totalLabel"],
            "market": market, "marketLastYear": last,
            "marketYoyPercent": [_pct_change(a, b) for a, b in zip(market, last, strict=True)],
            "home": home, "homeLastYear": home_last,
            "homeYoyPercent": [_pct_change(a, b) for a, b in zip(home, home_last, strict=True)],
            "sharePercent": share, "shareLastYearPercent": share_last,
            "sharePoints": [_points(a, b) for a, b in zip(share, share_last, strict=True)],
            "ytd": compare(market, last, home, home_last),
            "recent": {"months": recent, **compare(take(seg["total"], recent), take(seg["total"], recent_before),
                                                   take(home_all, recent), take(home_all, recent_before))},
            "makers": makers,
            # The home maker's electric cars inside its figure, where the source lists them apart.
            "electric": None if not seg.get("electric") else {
                "units": total(take(seg["electric"]["units"], this)),
                "lastYear": total(take(seg["electric"]["units"], before)),
                "yoyPercent": _pct_change(total(take(seg["electric"]["units"], this)),
                                          total(take(seg["electric"]["units"], before)), least=MARKET_MIN_UNITS)},
        })

    units, record, days = own["units"], own["record"], own["days"]
    current = own["current"]

    def line(names: list[str], label: str) -> dict[str, Any] | None:
        mine = sorted({month for (name, month) in record if name in names and month in at})
        if not mine:
            return None
        sold = {m: sum(units.get((n, m, s), 0) for n in names for s in _OWN_SEGMENTS) for m in mine}
        measured = [m for m in mine if all(m in own["measured"][n] for n in names if (n, m) in record)
                    and all((n, m) in record for n in names)]
        changes = []
        for a, b in pairwise(measured):
            if b != _next_month(a) or not sold[a] or not sold[b] or not state_home[a] or not state_home[b]:
                continue
            whole = math.log(sold[b] / sold[a])
            parts = (math.log(state_market[b] / state_market[a]),
                     math.log((state_home[b] / state_market[b]) / (state_home[a] / state_market[a])),
                     math.log((sold[b] / state_home[b]) / (sold[a] / state_home[a])))
            change = 100.0 * (sold[b] - sold[a]) / sold[a]
            effects = [round(change * part / whole, 1) if whole else 0.0 for part in parts]
            changes.append({"from": a, "to": b, "units": [sold[a], sold[b]], "dealerPercent": round(change, 1),
                            "homePercent": _pct_change(state_home[b], state_home[a]),
                            "marketPercent": _pct_change(state_market[b], state_market[a]),
                            "marketEffect": effects[0], "homeShareEffect": effects[1], "ownShareEffect": effects[2]})
        to_date = None
        if current in mine:
            def chosen(name: str, month: str) -> Counter[tuple[str, date]]:
                return days[record[(name, month)]["source"]] if (name, month) in record else Counter()
            this_month: Counter[date] = Counter()
            for name in names:
                for (who, day), n in chosen(name, current).items():
                    if who == name and _month(day) == current:
                        this_month[day] += n
            if this_month:
                through = max(this_month).day
                earlier = max((m for m in mine if m < current), default=None)
                same_days = None if earlier is None else sum(
                    n for name in names for (who, day), n in chosen(name, earlier).items()
                    if who == name and _month(day) == earlier and day.day <= through)
                to_date = {"month": current, "throughDay": through, "units": sum(this_month.values()),
                           "previousMonth": earlier, "previousSameDays": same_days}
        return {
            "dealer": label, "months": mine, "units": [sold[m] for m in mine],
            "segments": [{"segment": s, "units": [sum(units.get((n, m, s), 0) for n in names) for m in mine]}
                         for s in _OWN_SEGMENTS],
            "verigence": [sum(record[(n, m)]["verigence"] for n in names if (n, m) in record) for m in mine],
            "register": [sum(record[(n, m)]["register"] or 0 for n in names if (n, m) in record) or None for m in mine],
            "fromRegister": [any(record[(n, m)]["source"] == "DMS" for n in names if (n, m) in record) for m in mine],
            "measured": [m in measured for m in mine],
            "homeUnits": [state_home[m] or None for m in mine],
            "sharePercent": [_share(sold[m], state_home[m]) if m in measured else None for m in mine],
            "changes": changes, "monthToDate": to_date,
        }

    dealers = [row for name in own["dealers"] if (row := line([name], name)) is not None]
    return {
        "year": year, "lastYear": str(int(year) - 1), "months": this, "through": this[-1],
        "monthToDate": raw["monthToDate"], "segments": segments, "dealers": dealers,
        "all": line(own["dealers"], "All dealerships") if len(dealers) > 1 else None,
    }


def territory_block(raw: dict[str, Any], *, home_maker: str) -> dict[str, Any] | None:
    """District by district, by the office the vehicle was registered at: the home maker's share
    of what was registered there this year against the same months a year before. It is not set
    against a dealership's deliveries by the customer's address: a vehicle is often registered at
    the office beside the dealership, not in the district its owner lives in (in November 2026 the
    dealerships delivered 56 vehicles to customers living in Puri district, where 7 of the maker's
    were registered), so the two do not describe the same vehicles district by district."""
    table = raw.get("districts")
    if not table:
        return None
    months: list[str] = table["months"]
    whole_months = [m for m in months if m < raw["monthToDate"]]
    if not whole_months:
        return None
    month = whole_months[-1]
    last = months.index(month)
    # This year's whole months, and the same months a year before where the file holds them.
    complete = [i for i, m in enumerate(months) if m in whole_months and m[:4] == month[:4]]
    earlier = [months.index(f"{int(months[i][:4]) - 1}{months[i][4:]}") for i in complete
               if f"{int(months[i][:4]) - 1}{months[i][4:]}" in months]
    earlier = earlier if len(earlier) == len(complete) else []

    def side(block: dict[str, list[int]]) -> dict[str, Any]:
        market, home = sum(block["total"][i] for i in complete), sum(block["home"][i] for i in complete)
        market_then, home_then = sum(block["total"][i] for i in earlier), sum(block["home"][i] for i in earlier)
        share = _share(home, market) if market >= MARKET_MIN_UNITS else None
        share_then = _share(home_then, market_then) if market_then >= MARKET_MIN_UNITS else None
        return {"market": market, "home": home, "sharePercent": share,
                "homeLastYear": home_then if earlier else None,
                "homeYoyPercent": _pct_change(home, home_then, least=MARKET_MIN_UNITS) if earlier else None,
                "marketYoyPercent": _pct_change(market, market_then, least=MARKET_MIN_UNITS) if earlier else None,
                "shareLastYearPercent": share_then, "sharePoints": _points(share, share_then),
                "monthMarket": block["total"][last], "monthHome": block["home"][last]}

    whole = {"PV": {"total": [0] * len(months), "home": [0] * len(months)},
             "CV": {"total": [0] * len(months), "home": [0] * len(months)}}
    rows = []
    for entry in table["rows"]:
        for segment in ("PV", "CV"):
            for kind in ("total", "home"):
                whole[segment][kind] = [a + b for a, b in zip(whole[segment][kind], entry[segment][kind], strict=True)]
        rows.append({"district": entry["district"], "offices": entry["offices"],
                     "pv": side(entry["PV"]), "cv": side(entry["CV"])})
    rows.sort(key=lambda r: -(r["pv"]["home"] + r["cv"]["home"]))
    return {"year": month[:4], "month": month, "months": [months[i] for i in complete], "homeMaker": home_maker,
            "state": {"pv": side(whole["PV"]), "cv": side(whole["CV"])}, "districts": rows}


def market_report(deliveries: list[dict[str, Any]], *, figures: dict[str, Any] | None = None,
                  home_maker: str = "Mahindra & Mahindra", today: date | None = None,
                  register: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    figures = figures or market_figures()
    today = today or datetime.now(UTC).date()
    held = own_units(deliveries, register or [], today=today)
    series = figures["series"]
    months = sorted({row["month"] for row in series})
    segments = sorted({row["segment"] for row in series})

    def figure(segment: str, month: str, maker: str) -> dict[str, Any] | None:
        return next((row for row in series
                     if row["segment"] == segment and row["month"] == month and row["maker"] == maker), None)

    industry = []
    for segment in segments:
        makers = Counter()
        for row in series:
            if row["segment"] == segment and row["maker"] != "Industry":
                makers[row["maker"]] += row["units"]
        industry.append({
            "segment": segment, "months": months,
            "total": [(figure(segment, m, "Industry") or {}).get("units") for m in months],
            "makers": [{"maker": maker,
                        "units": [(figure(segment, m, maker) or {}).get("units") for m in months],
                        "share": [(figure(segment, m, maker) or {}).get("sharePercent") for m in months]}
                       for maker, _units in makers.most_common()],
        })

    own: dict[tuple[str, str, str], int] = {key: n for key, n in held["units"].items() if n}
    own_months = sorted({month for _dealer, month, _segment in own})
    all_months = sorted(set(months) | set(own_months))
    dealers = []
    for dealer in sorted({d for d, _m, _s in own}):
        rows = []
        for segment in ("PV", "CV", "Other"):
            units = [own.get((dealer, m, segment)) for m in all_months]
            if any(units):
                rows.append({"segment": segment, "units": units})
        dealers.append({"dealer": dealer, "segments": rows,
                        "total": [sum(own.get((dealer, m, s), 0) for s in ("PV", "CV", "Other")) or None
                                  for m in all_months]})

    def change(values: list[int | None]) -> list[float | None]:
        out: list[float | None] = [None]
        for before, after in pairwise(values):
            out.append(round(100.0 * (after - before) / before, 1)
                       if before and before >= MARKET_MIN_UNITS and after is not None else None)
        return out

    names = held["dealers"]
    measured_all = {m for m in all_months if names and all(m in held["measured"][n] for n in names)}
    home = []
    for segment in segments:
        units = [(figure(segment, m, home_maker) or {}).get("units") for m in all_months]
        total = [(figure(segment, m, "Industry") or {}).get("units") for m in all_months]
        mine = [sum(own.get((d, m, segment), 0) for d in {x for x, _m, _s in own}) or None for m in all_months]
        mine_change: list[float | None] = [None]
        for (a, before_units), (b, after_units) in pairwise(zip(all_months, mine, strict=True)):
            mine_change.append(_pct_change(after_units, before_units, least=MARKET_MIN_UNITS)
                               if a in measured_all and b in measured_all else None)
        home.append({
            "segment": segment, "maker": home_maker, "units": units, "changePercent": change(units),
            "sharePercent": [(figure(segment, m, home_maker) or {}).get("sharePercent") for m in all_months],
            "industry": total, "industryChangePercent": change(total),
            "dealerships": mine, "dealershipsChangePercent": mine_change,
            # The dealerships' deliveries for every 1,000 the maker retailed in the country that month.
            "perThousand": [round(1000.0 * a / b, 2) if a and a >= MARKET_MIN_UNITS and b else None
                            for a, b in zip(mine, units, strict=False)],
        })
    overlap = [m for m in own_months if m in months]

    # The state the dealerships sell in: the maker's registrations there, and each dealership against them.
    state = None
    if figures.get("state"):
        raw = figures["state"]
        state_months = raw["months"]
        blocks = []
        for seg in raw["segments"]:
            segment = seg["segment"]
            home_units = next((m["units"] for m in seg["makers"] if m["maker"] == home_maker), [None] * len(state_months))
            all_own = [sum(own.get((d, m, segment), 0) for d in {x for x, _m, _s in own}) for m in state_months]

            def share(units: list[int], fit: set[str], *, base: list[int | None] = home_units) -> list[float | None]:
                # A share is of a month the dealership is measured in: a part month would understate it.
                return [round(100.0 * a / b, 1) if b and m in fit else None
                        for a, b, m in zip(units, base, state_months, strict=False)]
            rows = []
            for dealer in sorted({d for d, _m, _s in own}):
                units = [own.get((dealer, m, segment), 0) for m in state_months]
                if any(units):
                    rows.append({"dealer": dealer, "units": [u or None for u in units],
                                 "sharePercent": share(units, held["measured"][dealer])})
            blocks.append({
                "segment": segment, "label": seg["label"], "totalLabel": seg["totalLabel"], "total": seg["total"],
                "makers": seg["makers"], "home": home_units,
                "homeSharePercent": [round(100.0 * a / b, 1) if a is not None and b else None
                                     for a, b in zip(home_units, seg["total"], strict=False)],
                "homeChangePercent": change(home_units),
                "dealers": rows, "dealerships": [u or None for u in all_own],
                "dealershipsSharePercent": share(all_own, measured_all),
            })
        state = {"geography": raw["geography"], "collectedOn": raw["collectedOn"], "monthToDate": raw["monthToDate"],
                 "months": state_months, "source": raw["source"], "segments": blocks}
    growth = growth_block(figures["state"], held, home_maker=home_maker) if figures.get("state") else None
    territory = territory_block(figures["state"], home_maker=home_maker) if figures.get("state") else None
    return {
        "basis": {
            "publishedMonths": months, "deliveryMonths": own_months, "monthsInBoth": overlap,
            "latestPublished": months[-1] if months else None, "homeMaker": home_maker,
            "geography": figures["geography"], "collectedOn": figures["collectedOn"],
            "monthToDate": _month(today), "minUnits": MARKET_MIN_UNITS,
        },
        "months": all_months,
        "industry": industry,
        "home": home,
        "dealers": dealers,
        "state": state,
        "growth": growth,
        "territory": territory,
        "sources": figures["sources"],
        "notes": [
            *figures["notes"],
            *((figures.get("state") or {}).get("notes") or []),
            ("A dealership's line is its deliveries by delivery month, from the fuller of its two records: the "
             "deliveries in Verigence (VIN on file) and its own DMS delivery register, counted once per chassis. "
             "Passenger vehicles and EVs are under PV, commercial vehicles under CV, a vehicle whose model is not "
             "placed under Other. The current month is to date."),
            ("A dealership's month is compared with another only when its DMS delivery register covers the month "
             "from its start (with no register, from the month after its first in Verigence): the months before "
             "that hold part of what was delivered, and a change worked out from them would not be true."),
            ("Where a dealership's change came from: its deliveries are the state's registrations, times the "
             "maker's share of them, times the dealership's share of the maker. The three parts add up to the "
             "dealership's change."),
            (f"A change or a rate is not worked out from a month with fewer than {MARKET_MIN_UNITS} units "
             "(the programme's first, part month)."),
            ("Verigence holds deliveries from the month the programme started, and the industry figures are "
             "published a few days after each month ends, so the months both cover are few today; the "
             "comparison fills in month by month."),
        ],
    }


# --------------------------------------------------------------------------- shared cuts

def _median_or_none(values: Iterable[float | None], digits: int = 0) -> float | None:
    found = [v for v in values if v is not None]
    if not found:
        return None
    middle = ins._median(found)
    return round(middle, digits) if digits else round(middle)


def price_band(fact: dict[str, Any], sound: Callable[[dict[str, Any]], bool]) -> str:
    price = fact["exShowroom"] if fact["dealSheet"] and sound(fact) else None
    if not price:
        return "Price not on file"
    return next(label for label, low, high in PRICE_BANDS if low <= price < high)


def _cuts(deals: list[dict[str, Any]], block: Callable[[list[dict[str, Any]]], dict[str, Any]],
          sound: Callable[[dict[str, Any]], bool], *, thin: int = ins.THIN_SAMPLE) -> dict[str, list[dict[str, Any]]]:
    """The same block by dealership, outlet, model, category, customer type, price band, delivery
    month, district and sales consultant (listed from CONSULTANT_DEALS deliveries)."""
    def grouped(key_of: Callable[[dict[str, Any]], tuple[str, str, str | None] | None],
                minimum: int = 1) -> list[dict[str, Any]]:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        labels: dict[str, tuple[str, str | None]] = {}
        for fact in deals:
            found = key_of(fact)
            if found is None:
                continue
            key, label, parent = found
            groups[key].append(fact)
            labels[key] = (label, parent)
        rows = [{"key": key, "label": labels[key][0], "parent": labels[key][1], "thin": len(members) < thin,
                 **block(members)} for key, members in groups.items() if len(members) >= minimum]
        return sorted(rows, key=lambda r: (-r["deals"], r["label"]))

    return {
        "dealers": grouped(lambda f: (f["dealerId"] or "-", f["dealer"], None)),
        "outlets": grouped(lambda f: (f["outletId"] or "-", f["outlet"], f["dealer"])),
        "models": grouped(lambda f: (_model(f), _model(f), f["category"])),
        "categories": ins.category_rows(grouped(ins.category_group)),
        "customerTypes": grouped(lambda f: ((f.get("customerType") or "NOT_SET"),
                                            (f.get("customerType") or "Not set").replace("_", " ").title(), None)),
        "priceBands": grouped(lambda f: (price_band(f, sound), price_band(f, sound), None)),
        "months": sorted(grouped(lambda f: (_month(f["deliveryDate"]) or "-", _month(f["deliveryDate"]) or "-", None)),
                         key=lambda r: r["key"]),
        "districts": grouped(lambda f: None if not f["districtKey"] else (f["districtKey"], f["district"], None))[:25],
        "consultants": grouped(lambda f: None if not f.get("consultantKey") else (
            f"{f['dealerId']}|{f['consultantKey']}", f["consultant"], f["dealer"]), minimum=CONSULTANT_DEALS),
    }


# --------------------------------------------------------------------------- insurance

def _premium(fact: dict[str, Any]) -> float | None:
    """The premium of the delivery's policy: the statement's charge, else the policy's own."""
    return ins._value(fact, "insurance") or (fact["policy"] or {}).get("premium")


def _inhouse(fact: dict[str, Any]) -> bool:
    return fact["channel"] in ins._INHOUSE


def insurance_report(deliveries: list[dict[str, Any]]) -> dict[str, Any]:
    deals = [f for f in deliveries if f["statement"]]
    sound = ins.price_check(deliveries)
    by_model: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for fact in deals:
        by_model[_model(fact)].append(fact)
    network_premium = _median_or_none(_premium(f) for f in deals if _inhouse(f)) or 0
    # What each model does across the network: its in-house rate and its typical in-house premium.
    model_rate = {m: sum(1 for f in members if _inhouse(f)) / len(members) for m, members in by_model.items()}
    model_premium = {m: _median_or_none(_premium(f) for f in members if _inhouse(f)) or network_premium
                     for m, members in by_model.items()}

    def rate(members: list[dict[str, Any]]) -> float | None:
        return _median_or_none((100.0 * _premium(f) / f["exShowroom"] for f in members
                                if _premium(f) and f["dealSheet"] and sound(f) and f["exShowroom"]), 2)

    def block(members: list[dict[str, Any]]) -> dict[str, Any]:
        inhouse = [f for f in members if _inhouse(f)]
        outside = [f for f in members if not _inhouse(f)]
        expected = sum(model_rate[_model(f)] for f in members)
        return {
            "deals": len(members), "inhouse": len(inhouse), "inhousePercent": ins._pct(len(inhouse), len(members)),
            "outside": len(outside), "noPolicy": sum(1 for f in members if f["channel"] == ins.NO_POLICY),
            "inhousePremium": ins._rupees(sum(_premium(f) or 0 for f in inhouse)),
            "typicalInhousePremium": _median_or_none(_premium(f) for f in inhouse),
            "typicalOutsidePremium": _median_or_none(_premium(f) for f in outside if f["policy"]),
            "inhouseRate": rate(inhouse), "outsideRate": rate([f for f in outside if f["policy"]]),
            # The premium the outside policies would have brought at each model's typical in-house premium.
            "lostPremium": ins._rupees(sum(model_premium[_model(f)] for f in outside)),
            # What the group would write in-house at the network's rate for each of its models.
            "expectedPercent": ins._pct(expected, len(members)),
            "gapPolicies": round(len(inhouse) - expected),
        }

    insurers: dict[str, dict[str, Any]] = {}
    covers: dict[str, Counter[str]] = defaultdict(Counter)
    read = Counter()
    for fact in deals:
        policy = fact["policy"]
        if not policy:
            continue
        side = "inhouse" if _inhouse(fact) else "outside"
        name = ins.insurer_group(policy.get("insurer")) or "Insurer not read"
        entry = insurers.setdefault(name, {"insurer": name, "inhouse": 0, "outside": 0, "premium": 0.0})
        entry[side] += 1
        entry["premium"] += _premium(fact) or 0
        if policy["covers"]:
            read[side] += 1
            for cover in {ins.cover_group(c) for c in policy["covers"]} - {None}:
                covers[cover][side] += 1
    compared = [(ins._value(f, "insurance"), f["policy"]["premium"]) for f in deals
                if _inhouse(f) and f["policy"] and f["policy"].get("premium") and ins._value(f, "insurance")]
    higher = [a - b for a, b in compared if a - b > 100]
    # PV, CV and EV inside each dealership (product owner 2026-12-23: "for insurance need to show
    # break up EV, CV, PV wise").
    in_dealer: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for fact in deals:
        in_dealer[(fact["dealerId"] or "-", ins.vehicle_category(fact) or "-")].append(fact)
    dealer_categories = [
        {"key": f"{dealer}|{category}", "dealerId": dealer, "category": category,
         "label": ins.CATEGORY_NOT_SET if category == "-" else category, "parent": members[0]["dealer"],
         "thin": len(members) < ins.THIN_SAMPLE, **block(members)}
        for (dealer, category), members in in_dealer.items()]
    return {
        "basis": {"deliveries": len(deliveries), "statementDeals": len(deals),
                  "withoutStatement": len(deliveries) - len(deals), "thinBelow": ins.THIN_SAMPLE,
                  "consultantDeals": CONSULTANT_DEALS, "coversReadInhouse": read["inhouse"],
                  "coversReadOutside": read["outside"],
                  "categoryNotSet": sum(1 for f in deals if not ins.vehicle_category(f))},
        "categoryNames": ins.CATEGORY_NAMES,
        "network": block(deals),
        **_cuts(deals, block, sound),
        "dealerCategories": sorted(dealer_categories, key=lambda r: (r["parent"], r["key"])),
        "channels": [{"key": key, "label": label, "deals": n, "inhouse": key == ins.PLACED_INHOUSE}
                     for key, label in ins.PLACEMENT_LABELS.items() if (n := ins.placement_counts(deals)[key])],
        "insurers": sorted(({**i, "premium": ins._rupees(i["premium"])} for i in insurers.values()),
                           key=lambda r: (-(r["inhouse"] + r["outside"]), r["insurer"]))[:20],
        # Who took the outside policies: the agent or code printed on each, most policies first.
        "outsideAgents": [{k: v for k, v in agent.items() if k != "journeys"}
                          for agent in ins.outside_agents(deals, _premium)][:OUTSIDE_AGENTS_SHOWN],
        "covers": sorted(({"cover": name, "inhousePercent": ins._pct(c["inhouse"], read["inhouse"]),
                           "outsidePercent": ins._pct(c["outside"], read["outside"])} for name, c in covers.items()),
                         key=lambda r: -(r["inhousePercent"] or 0)),
        "statementCheck": {
            "compared": len(compared), "equal": sum(1 for a, b in compared if abs(a - b) <= 100),
            "statementHigher": len(higher), "statementHigherAmount": ins._rupees(sum(higher)),
            "typicalHigher": _median_or_none(higher),
            "statementLower": sum(1 for a, b in compared if b - a > 100),
        },
        "notes": [
            ("Of deliveries (the vehicle's VIN or chassis number on file) with the account statement (NDC) on "
             "file. In-house is insurance placed through the dealership. Everything else, a delivery "
             "with no policy on file included, is outside."),
            ("Premium is the statement's insurance charge, else the premium on the policy. Premium rate is the "
             "premium as a share of the billed ex-showroom, the middle one of the group."),
            ("Premium not written in-house prices every outside policy at the typical in-house premium of its "
             "model. It is the premium that went elsewhere, not the dealership's commission on it."),
            ("Expected is what the group would write in-house at the network's rate for each of its models, so "
             "a commercial-vehicle outlet is not measured against an SUV outlet. Gap is actual minus expected, "
             "in policies."),
            ("Outside agents are read from the outside policies themselves: the agent or intermediary name and "
             "code printed on each. One agent whose code was read two ways is listed once, by name."),
            ("Covers are the add-ons printed on the policies whose add-ons were read; each is a share of those "
             f"policies. A consultant is listed from {CONSULTANT_DEALS} deliveries with a statement."),
            ("PV, CV and EV are the price masters' category of the vehicle's model. A delivery whose model is "
             "not identified yet takes the category of the model its DMS row names; one neither names is "
             "listed as \"Category not set\"."),
        ],
    }


# --------------------------------------------------------------------------- accessories

def _accessories(fact: dict[str, Any]) -> float:
    return fact["charged"].get("accessories_cost") or 0.0


def accessory_drill(deals: list[dict[str, Any]], lines: list[dict[str, Any]]) -> dict[str, Any]:
    """Item by item, for one model or one dealership at a time: of the group's deliveries that have
    an accessory invoice on file, how many were fitted with the item, how many units, for what,
    and how often the rest of the network fits the same item on the same kind of delivery."""
    by_journey = {f["journeyId"]: f for f in deals}
    fitted: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
    for line in lines:
        if line["journeyId"] in by_journey:
            label = re.sub(r"\s+", " ", str(line["label"])).strip().upper()
            cell = fitted[line["journeyId"]][label]
            cell[0] += line["units"]
            cell[1] += line["net"]

    def groups(key_of: Callable[[dict[str, Any]], str], other_of: Callable[[dict[str, Any]], str]) -> list[dict[str, Any]]:
        members: dict[str, list[str]] = defaultdict(list)
        for jid in fitted:
            members[key_of(by_journey[jid])].append(jid)
        out = []
        for name, ids in sorted(members.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:DRILL_GROUPS]:
            items: dict[str, dict[str, Any]] = {}
            for jid in ids:
                for label, (units, net) in fitted[jid].items():
                    item = items.setdefault(label, {"label": label, "deliveries": 0, "units": 0.0, "value": 0.0,
                                                    "split": Counter()})
                    item["deliveries"] += 1
                    item["units"] += units
                    item["value"] += net
                    item["split"][other_of(by_journey[jid])] += 1
            # The same split of the group's invoiced deliveries, to turn an item's count into a rate.
            base = Counter(other_of(by_journey[jid]) for jid in ids)
            top = sorted(items.values(), key=lambda i: (-i["deliveries"], -i["value"], i["label"]))[:DRILL_ITEMS]
            out.append({
                "key": name, "label": name, "deliveries": len(ids), "itemsSeen": len(items),
                "value": ins._rupees(sum(net for jid in ids for _u, net in fitted[jid].values())) or 0,
                "items": [{
                    "label": i["label"], "deliveries": i["deliveries"], "fitPercent": ins._pct(i["deliveries"], len(ids)),
                    "units": round(i["units"]), "value": ins._rupees(i["value"]) or 0,
                    "perUnit": _avg(i["value"], round(i["units"])) if round(i["units"]) else None,
                    # The fit rate inside each part of the group (a model's dealerships, a dealership's models).
                    "split": {part: ins._pct(n, base[part]) for part, n in i["split"].most_common()
                              if base[part] >= ins.THIN_SAMPLE},
                } for i in top],
            })
        return out

    return {
        "deliveriesWithInvoice": len(fitted),
        "models": groups(_model, lambda f: f["dealer"] or "Dealership not named"),
        "dealers": groups(lambda f: f["dealer"] or "Dealership not named", _model),
    }


def accessories_report(deliveries: list[dict[str, Any]], lines: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    deals = [f for f in deliveries if f["statement"]]
    sound = ins.price_check(deliveries)
    by_model: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for fact in deals:
        by_model[_model(fact)].append(fact)
    model_rupees = {m: sum(_accessories(f) for f in members) / len(members) for m, members in by_model.items()}

    def block(members: list[dict[str, Any]]) -> dict[str, Any]:
        takers = [f for f in members if _accessories(f) > 0]
        amount = sum(_accessories(f) for f in members)
        expected = sum(model_rupees[_model(f)] for f in members)
        billed = [f for f in takers if f["dealSheet"]]
        return {
            "deals": len(members), "takers": len(takers), "attachPercent": ins._pct(len(takers), len(members)),
            "none": len(members) - len(takers), "amount": ins._rupees(amount) or 0,
            "perDelivery": _avg(amount, len(members)),
            "typicalOfTakers": _median_or_none(_accessories(f) for f in takers),
            "percentOfPrice": _median_or_none((100.0 * _accessories(f) / f["exShowroom"] for f in takers
                                               if f["dealSheet"] and sound(f) and f["exShowroom"]), 2),
            # What the group would bill at the network's rupees per delivery for each of its models.
            "expectedPerDelivery": _avg(expected, len(members)),
            "gap": ins._rupees(amount - expected),
            # Takers whose discount lines add up to the accessories billed, or more.
            "coveredByDiscount": sum(1 for f in billed if ins._given(f) >= _accessories(f)),
            "coveredByDiscountPercent": ins._pct(sum(1 for f in billed if ins._given(f) >= _accessories(f)), len(billed)),
        }

    lines = lines or []
    with_lines: dict[str, float] = defaultdict(float)
    delivered_ids = {f["journeyId"] for f in deliveries}
    for line in lines:
        if line["journeyId"] in delivered_ids:
            with_lines[line["journeyId"]] += line["net"]
    takers = [f for f in deals if _accessories(f) > 0]
    both = [(_accessories(f), with_lines[f["journeyId"]]) for f in takers if with_lines.get(f["journeyId"], 0) > 0]
    billed = [f for f in deals if f["dealSheet"]]
    with_acc = [f for f in billed if _accessories(f) > 0]
    without = [f for f in billed if _accessories(f) <= 0]
    kit = [f for f in deals if any(d["key"] == "ACCESSORIES_KIT" for d in f["discounts"])]
    return {
        "basis": {"deliveries": len(deliveries), "statementDeals": len(deals),
                  "withoutStatement": len(deliveries) - len(deals), "thinBelow": ins.THIN_SAMPLE,
                  "consultantDeals": CONSULTANT_DEALS},
        "network": block(deals),
        **_cuts(deals, block, sound),
        "valueBands": [{"band": label, "deals": sum(1 for f in deals if low <= _accessories(f) < high)}
                       for label, low, high in ACCESSORY_BANDS],
        "discount": {
            "withAccessories": {"deals": len(with_acc), "perCar": _avg(sum(ins._given(f) for f in with_acc), len(with_acc))},
            "withoutAccessories": {"deals": len(without), "perCar": _avg(sum(ins._given(f) for f in without), len(without))},
            "kitDiscountDeals": len(kit),
            "kitDiscount": ins._rupees(sum(d["amount"] for f in kit for d in f["discounts"] if d["key"] == "ACCESSORIES_KIT")),
        },
        "invoices": {
            "takers": len(takers), "withInvoice": sum(1 for f in takers if f["journeyId"] in with_lines),
            "chargedNoInvoice": sum(1 for f in takers if f["journeyId"] not in with_lines),
            "invoiceNoCharge": sum(1 for f in deals if _accessories(f) <= 0 and f["journeyId"] in with_lines),
            "compared": len(both), "agree": sum(1 for a, b in both if abs(a - b) <= 0.05 * a),
            "statementHigher": sum(1 for a, b in both if a > 1.05 * b),
            "invoiceHigher": sum(1 for a, b in both if b > 1.05 * a),
        },
        "items": ins._accessory_block(deals, lines),
        "drill": accessory_drill(deals, lines),
        "notes": [
            ("Of deliveries (the vehicle's VIN or chassis number on file) with the account statement (NDC) on "
             "file. Accessories are what the statement charges for accessories; rupees per delivery divides "
             "them by all the deliveries of the group, takers or not."),
            ("Expected is what the group would bill at the network's rupees per delivery for each of its "
             "models, so an outlet selling pick-ups is not measured against one selling SUVs. Gap is actual "
             "minus expected in rupees: below zero is accessories business the same models bring elsewhere."),
            ("Covered by discount counts the takers whose discount lines on the Deal add up to the accessories "
             "billed or more: the customer was billed accessories and given at least as much back. It does "
             "not say the discount was given for the accessories."),
            ("The drill-down takes one model or one dealership and lists what its deliveries were fitted with: "
             "the share is of that group's deliveries with an accessory invoice on file, and the split beside it "
             "is the same share inside each dealership (for a model) or each model (for a dealership), where "
             f"that part has at least {ins.THIN_SAMPLE} such deliveries."),
            ("The items are read from the accessory tax invoices on file. A statement that charges accessories "
             "with no accessory invoice on file, and an invoice with nothing on the statement, are counted "
             "under the invoice check; totals agree when they are within 5%."),
            f"A consultant is listed from {CONSULTANT_DEALS} deliveries with a statement.",
        ],
    }


# --------------------------------------------------------------------------- who buys what

_BIRTH_SQL = """
    SELECT f.journey_id, f.field_key, f.effective_value #>> '{}' AS value
    FROM auditcore.journey_document_extracted_fields f
    JOIN auditcore.evidence e
      ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id
     AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE'
    WHERE f.tenant_id = :t AND f.field_key IN ('date_of_birth', 'gender') AND f.effective_value IS NOT NULL
      AND jsonb_typeof(f.effective_value) = 'string'
"""


def birth_year(value: Any, *, latest: int) -> int | None:
    """The year of birth a KYC paper prints: a full date, or the year alone (older Aadhaar cards)."""
    raw = str(value or "").strip()
    year = int(raw) if re.fullmatch(r"(19|20)[0-9]{2}", raw) else getattr(parse_extracted_date(raw), "year", None)
    return year if year is not None and 1920 <= year <= latest else None


def load_buyers(connection: Connection, *, tenant_id: str, facts: list[dict[str, Any]], today: date) -> None:
    """Adds ``age`` (in the year of delivery, from the year of birth most of the Journey's KYC papers
    print) and ``gender`` ("M" / "F") to every fact; None where the papers give none."""
    years: dict[str, Counter[int]] = defaultdict(Counter)
    genders: dict[str, Counter[str]] = defaultdict(Counter)
    for r in ins._rows(connection, _BIRTH_SQL, t=tenant_id):
        jid = str(r["journey_id"])
        if r["field_key"] == "date_of_birth":
            if (year := birth_year(r["value"], latest=today.year - 18)) is not None:
                years[jid][year] += 1
        else:
            word = str(r["value"] or "").upper()
            if "FEMALE" in word:
                genders[jid]["F"] += 1
            elif "MALE" in word:
                genders[jid]["M"] += 1
    for fact in facts:
        jid = fact["journeyId"]
        fact["age"], fact["gender"] = None, None
        if years.get(jid):
            reference = fact.get("deliveryDate") or fact["bookingDate"] or today
            fact["age"] = reference.year - years[jid].most_common(1)[0][0]
        if genders.get(jid):
            fact["gender"] = genders[jid].most_common(1)[0][0]


def age_group(age: int) -> str:
    return next((label for label, low, high in AGE_GROUPS if low <= age < high), AGE_GROUPS[-1][0])


def buyers_report(deliveries: list[dict[str, Any]]) -> dict[str, Any]:
    people = [f for f in deliveries if (f.get("customerType") or "INDIVIDUAL") == "INDIVIDUAL"]
    aged = [f for f in people if f.get("age") is not None and 18 <= f["age"] <= 95]
    sound = ins.price_check(deliveries)
    labels = [label for label, _low, _high in AGE_GROUPS]

    def profile(members: list[dict[str, Any]]) -> dict[str, Any]:
        deals = [f for f in members if f["statement"]]
        billed = [f for f in members if f["dealSheet"]]
        return {
            "deliveries": len(members), "sharePercent": ins._pct(len(members), len(aged)),
            "typicalAge": _median_or_none(f["age"] for f in members if f.get("age") is not None),
            "passengerPercent": ins._pct(sum(1 for f in members if ins.vehicle_category(f) in ("PV", "EV")), len(members)),
            "commercialPercent": ins._pct(sum(1 for f in members if ins.vehicle_category(f) == "CV"), len(members)),
            "electricPercent": ins._pct(sum(1 for f in members if ins.vehicle_category(f) == "EV"), len(members)),
            "typicalExShowroom": ins._rupees(ins._median(f["exShowroom"] for f in billed if sound(f) and f["exShowroom"])),
            "statementDeals": len(deals),
            "financedPercent": ins._pct(sum(1 for f in deals if ins._taken(f, "finance")), len(deals)),
            "inhouseInsurancePercent": ins._pct(sum(1 for f in deals if _inhouse(f)), len(deals)),
            "accessoriesPerDelivery": _avg(sum(_accessories(f) for f in deals), len(deals)),
            "extendedWarrantyPercent": ins._pct(sum(1 for f in deals if ins._taken(f, "extendedWarranty")), len(deals)),
            "discountPerCar": _avg(sum(ins._given(f) for f in billed), len(billed)),
            "topModels": [{"model": model, "deliveries": n}
                          for model, n in Counter(_model(f) for f in members).most_common(5)],
        }

    def split(members: list[dict[str, Any]]) -> dict[str, int]:
        counts = Counter(age_group(f["age"]) for f in members)
        return {label: counts[label] for label in labels}

    def grouped(key_of: Callable[[dict[str, Any]], tuple[str, str, str | None]]) -> list[dict[str, Any]]:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        names: dict[str, tuple[str, str | None]] = {}
        for fact in aged:
            key, label, parent = key_of(fact)
            groups[key].append(fact)
            names[key] = (label, parent)
        rows = []
        for key, members in groups.items():
            bands = split(members)
            rows.append({
                "key": key, "label": names[key][0], "parent": names[key][1], "deliveries": len(members),
                "thin": len(members) < ins.THIN_SAMPLE,
                "typicalAge": _median_or_none(f["age"] for f in members), "bands": bands,
                "under36Percent": ins._pct(bands[labels[0]] + bands[labels[1]], len(members)),
                "over45Percent": ins._pct(bands[labels[3]] + bands[labels[4]], len(members)),
                "femalePercent": ins._pct(sum(1 for f in members if f.get("gender") == "F"),
                                          sum(1 for f in members if f.get("gender"))),
            })
        return sorted(rows, key=lambda r: (-r["deliveries"], r["label"]))

    known = [f for f in people if f.get("gender")]
    return {
        "basis": {
            "deliveries": len(deliveries), "individuals": len(people), "notIndividuals": len(deliveries) - len(people),
            "withAge": len(aged), "withoutAge": len(people) - len(aged), "withGender": len(known),
            "thinBelow": ins.THIN_SAMPLE,
        },
        "ageGroups": labels,
        "network": profile(aged),
        "groups": [{"group": label, **profile([f for f in aged if age_group(f["age"]) == label])} for label in labels],
        "models": grouped(lambda f: (_model(f), _model(f), f["category"])),
        "categories": ins.category_rows(grouped(ins.category_group)),
        "dealers": grouped(lambda f: (f["dealerId"] or "-", f["dealer"], None)),
        "outlets": grouped(lambda f: (f["outletId"] or "-", f["outlet"], f["dealer"])),
        "genders": [{"gender": name, **profile([f for f in known if f["gender"] == key])}
                    for key, name in (("M", "Men"), ("F", "Women"))],
        "notes": [
            ("Deliveries to Individual customers (the vehicle's VIN or chassis number on file). A Corporate or "
             "Company delivery is left out: the date of birth on its file is the signatory's."),
            ("Age is the customer's age in the year of delivery, from the year of birth on the Aadhaar, PAN or "
             "KYC form on the Journey; where the papers print different years, the year most of them print. "
             "Gender is as the Aadhaar prints it. A customer whose papers give neither is not in the figures."),
            ("Product and discount figures of an age group are on its deliveries with the account statement "
             "(NDC) or deal sheet on file. These describe who bought; they are not a reason to treat a "
             "customer differently."),
            f"A model or outlet with fewer than {ins.THIN_SAMPLE} such deliveries is marked.",
        ],
    }


# --------------------------------------------------------------------------- the endpoint

def _in_scope(fact: dict[str, Any], *, outlet_ids: set[str] | None, dealer_id: UUID | None,
              outlet_id: UUID | None) -> bool:
    if outlet_ids is not None and fact["outletId"] not in outlet_ids:
        return False
    if dealer_id is not None and fact["dealerId"] != str(dealer_id):
        return False
    return outlet_id is None or fact["outletId"] == str(outlet_id)


def _between(day: date | None, first: date | None, last: date | None) -> bool:
    if first is None and last is None:
        return True
    return day is not None and (first is None or day >= first) and (last is None or day <= last)


def build_report(
    connection: Connection, *, tenant_id: str, report: str, actor_id: str, admin: bool = False,
    dealer_id: UUID | None = None, outlet_id: UUID | None = None, first: date | None = None,
    last: date | None = None, now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    today = now.date()
    wide, outlets = _scope(connection, tenant_id=tenant_id, actor_id=actor_id, admin=admin)
    in_scope = {str(o["outlet_id"]) for o in outlets}
    scope_dealers = {str(o["dealer_id"]) for o in outlets}
    if outlet_id is not None and str(outlet_id) not in in_scope:
        raise HTTPException(status_code=404, detail="Outlet not found in your current Project scope.")
    if first is not None and last is not None and first > last:
        raise HTTPException(status_code=422, detail="The 'from' date is after the 'to' date.")

    facts = ins.load_facts(connection, tenant_id=tenant_id)
    dms = dms_bookings(connection, tenant_id=tenant_id)
    load_extras(connection, tenant_id=tenant_id, facts=facts, today=today, dms=dms)
    scoped = [f for f in facts if _in_scope(f, outlet_ids=None if wide else in_scope,
                                            dealer_id=dealer_id, outlet_id=outlet_id)]
    deliveries = [f for f in scoped if f["delivered"] and _between(f["deliveryDate"], first, last)]
    bookings = [f for f in scoped if not f["delivered"] and _between(f["bookingDate"], first, last)]

    date_basis = "Delivery date: the gate pass's, else the recorded date, else the day the delivery was started"
    dates = [f["deliveryDate"] for f in deliveries if f["deliveryDate"] is not None]
    if report == "deliveries":
        body = deliveries_report(deliveries, bookings, today=today)
    elif report == "products":
        body = products_report(deliveries)
    elif report == "addons":
        body = addons_report(deliveries)
    elif report == "discount":
        body = discount_report(deliveries)
    elif report == "insurance":
        body = insurance_report(deliveries)
    elif report == "accessories":
        body = accessories_report(deliveries, ins.accessory_lines(connection, tenant_id=tenant_id))
    elif report == "buyers":
        load_buyers(connection, tenant_id=tenant_id, facts=deliveries, today=today)
        body = buyers_report(deliveries)
    elif report == "consultants":
        body = consultants_report(deliveries)
    elif report == "stock":
        body = stock_report(deliveries)
    elif report == "market":
        # The market is read month by month: the date filters do not narrow it.
        register = [r for r in delivery_register(connection, tenant_id=tenant_id, today=today)
                    if (wide or (r["dealerId"] in scope_dealers and (r["outletId"] is None or r["outletId"] in in_scope)))
                    and (dealer_id is None or r["dealerId"] == str(dealer_id))
                    and (outlet_id is None or r["outletId"] == str(outlet_id))]
        register_segments(register, facts)
        body = market_report([f for f in scoped if f["delivered"]], today=today, register=register)
        date_basis = "Every month on record; the date filters do not apply"
    else:
        rows = [r for r in dms
                if (wide or (r["dealerId"] in scope_dealers and (r["outletId"] is None or r["outletId"] in in_scope)))
                and (dealer_id is None or r["dealerId"] == str(dealer_id))
                and (outlet_id is None or r["outletId"] == str(outlet_id))
                and _between(r["bookedOn"], first, last)]
        places = {"master": ins.pin_master(connection), "outlet_pin": ins.outlet_pins(connection, tenant_id),
                  "outlines": ins.boundaries(connection)}
        body = outreach_report(rows, scoped, **places)
        # The same report of the deliveries (owner, 2026-12-09: outreach is for deliveries and for
        # bookings, and its delivery count is the one every other report shows).
        body["deliveries"] = outreach_report(delivery_rows(deliveries), scoped, basis="deliveries", **places)
        date_basis = "Deliveries by delivery date; bookings by DMS booking date"
        dates = [r["bookedOn"] for r in rows if r["bookedOn"] is not None]

    dealers: dict[str, dict[str, Any]] = {}
    for o in outlets:
        entry = dealers.setdefault(str(o["dealer_id"]), {
            "dealerId": str(o["dealer_id"]), "dealer": o["dealer_name"], "outlets": []})
        entry["outlets"].append({"outletId": str(o["outlet_id"]), "outlet": o["outlet_name"]})
    return {
        "report": report, "asOfUtc": now.isoformat(),
        "filters": {
            "dealerId": None if dealer_id is None else str(dealer_id),
            "outletId": None if outlet_id is None else str(outlet_id),
            "from": None if first is None else first.isoformat(), "to": None if last is None else last.isoformat(),
            "dateBasis": date_basis,
        },
        "scope": {"projectWide": wide, "dealers": list(dealers.values())},
        "period": {"first": min(dates).isoformat() if dates else None, "last": max(dates).isoformat() if dates else None},
        **body,
    }


@router.get("/principal-insights/{report}")
def read_principal_insight(
    tenant_id: str,
    report: str,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    connection: Annotated[Connection, Depends(get_connection)],
    dealer_id: UUID | None = None,
    outlet_id: UUID | None = None,
    first: Annotated[date | None, Query(alias="from")] = None,
    last: Annotated[date | None, Query(alias="to")] = None,
) -> dict[str, Any]:
    """Dealer principal view (product owner 2026-11-29): analytics on confirmed deliveries
    (the vehicle's VIN on file), read live. Team Lead, PM, Executive (and an administrator),
    over the outlets they are mapped to -- as the Analytics reports."""
    if report not in REPORTS:
        raise HTTPException(status_code=404, detail="No such report.")
    access = authorize_p2(
        connection, tenant_id=tenant_id, journey_id=None, human_principal=human_principal,
        authorization_client=authorization_client, permission_key=_READ_PERMISSION,
    )
    _require_report_role(connection, tenant_id=tenant_id, actor_id=human_principal.subject,
                         functional_role=access.functional_role)
    admin = (access.functional_role or "").upper() in _ADMIN_ROLES
    return build_report(
        connection, tenant_id=tenant_id, report=report, actor_id=human_principal.subject, admin=admin,
        dealer_id=dealer_id, outlet_id=outlet_id, first=first, last=last)
