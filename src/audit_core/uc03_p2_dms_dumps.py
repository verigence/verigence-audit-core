"""uc03_p2_dms_dumps.py -- the dealers' DMS booking and delivery dumps, matched
against the Journeys on file (product owner 2026-11-13).

"Need to create a tab to upload different type of documents. It can be
daily/weekly/monthly ... First to start is daily DMS Booking and Delivery data ...
these dumps carries data for given month. What we need to do is to match the
already upload journeys with given dumps for booking and delivery. One which are
not found, a report has to be created for missing booking and missing deliveries.
This report can be downloadable from Export to Excel, there should be tab for
booking dump variance, delivery dump variance, then with each date wise when the
dump was uploaded report should be available. This task can be done by Reviewer
or TL. We need to also mark the journey both booking and delivery which gets
synced with these dumps."

The formats (samples of 5 Nov 2026, all three dealers):

* Booking -- one format, the Mahindra DMS "FETB_EDP" booking report (Aditya,
  Shivnath, Utkal alike): Booking Number (B-13455387), DMS Booking Number (the OTF,
  OTF27A090950), Created Date, Booking Stage, Customer Name, Customer Mobile Phone,
  Dealer Location, Product Family, Variant Description, Sales Consultant.
* Delivery -- each dealer keeps its own register:
    Aditya    slno, Dealer Name, Date (delivery), Chassis no, Customer Name, Model, SC name,
              Branch, Invoice no, Date (invoice), Varient, Color, Phone No, Booking No.
    Shivnath  DATE OF DELIVERY, Location, CX NAME, CX NAME (the phone), SEGMENT, LOCATION
              (the outlet), MODEL, VARIENT, COLOUR, VIN, REGD.NO, CONSULTANT
    Utkal     a Google Form's responses ("Form Responses 1"; the first sheet is a pivot):
              Location, CUSTOMER NAME, CONT NO, DELIVERY DATE, MODEL, Chassis No.
  Read by header, not by position: the header row is found on whichever sheet holds
  one, a column by any of its known names, a repeated name by its first column (the
  delivery "Date" before the invoice's), a phone column with no phone name by its
  values (Shivnath's second "CX NAME").

A dump row is matched to a Journey of the same dealership, in this order:
  BOOKING_NUMBER  the booking form's booking number is the row's B-number or its OTF
                  (whole, without "OTF", or its numeric tail: Utkal's forms carry
                  "OTF NO-22672" for OTF27C022672)
  CHASSIS         (delivery) the last 8 characters of the chassis / VIN read from the
                  Journey's invoice, NDC, Form 21, RC, gate pass, accessory or tax
                  invoice, insurance cover or RTO challan (CHASSIS_DOCUMENT_TYPES)
  MOBILE          the customer's mobile (last 10 digits) on the booking form, a receipt
                  or the KYC
  NAME_DATE       (booking) the same customer name, the Journey's booking form date or first
                  money receipt date within 2 days of the DMS booking date, only when one
                  Journey has it (2026-11-18; 2026-11-22)
  NAME_MODEL      the same customer name and model (same_model: spacing aside, one name
                  within the other), only when one Journey has it
Outcome per row: MATCHED; for a delivery row, NOT_IN_TOOL when its Journey is found but
no delivery file is on it yet; MISSING when no Journey has it; CANCELLED for a booking
the DMS shows cancelled (not counted as missing).

The matched Journeys are marked (p2_journey_dms_sync): booking synced / delivery synced,
the first time and by which upload.
"""
from __future__ import annotations

import io
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID, uuid4

import structlog
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import Connection, text

from audit_core.dependencies import get_connection, get_human_principal
from audit_core.security import HumanPrincipal
from audit_core.security_authorization import (
    SecurityAuthorizationClient,
    get_security_authorization_client,
)
from audit_core.uc03_booking_day import BOOKING_MATCH_DAYS, FIRST_RECEIPT_SQL
from audit_core.uc03_delivery_start import DELIVERY_STARTED_SQL
from audit_core.uc03_enquiry_number import enquiry_key, is_enquiry_number
from audit_core.uc03_p2_access import authorize_p2_any
from audit_core.uc03_p2_dms_field_sync import apply_field_fixes, plan_field_fixes
from audit_core.uc03_p2_dms_field_sync import trusted as trusted_for_fields
from audit_core.uc03_p2_names import same_name_word_for_word, same_person

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/p2/v1/tenants/{tenant_id}", tags=["uc03-phase2-dms-dumps"])

_READ: tuple[str, ...] = ("audit.journey.read",)
# A Reviewer's bundle carries audit.journey.update, a Team Lead's audit.work.update and not
# journey.update (uc03_p2_access, 2026-10-20). Asking for journey.update alone refused every
# Team Lead's upload (2026-11-14, VAC-AUTH-002 on all six files): either one will do; who may
# upload is then decided by the role (UPLOAD_ROLES).
_UPDATE: tuple[str, ...] = ("audit.journey.update", "audit.work.update")
_ADMIN_ROLES = ("SUPER_ADMIN", "TENANT_ADMIN")
# Who uploads (product owner: "this task can be done by Reviewer or TL").
UPLOAD_ROLES = ("TL", "REVIEWER")
# Who reads the uploads and the reports.
READ_ROLES = ("TL", "REVIEWER", "PM", "EXECUTIVE")
# The dump status in the Project Tracker is the Team Lead's (product owner: "only for TL").
TRACKER_ROLES = ("TL",)
MAX_BYTES = 15 * 1024 * 1024
MAX_ROWS = 20000
BOOKING, DELIVERY = "BOOKING", "DELIVERY"
MATCHED, NOT_IN_TOOL, MISSING, CANCELLED = "MATCHED", "NOT_IN_TOOL", "MISSING", "CANCELLED"

# The upload types offered on the tab (one list; the first two to start with).
UPLOAD_TYPES = [
    {"key": "DMS_BOOKING", "label": "DMS booking dump", "kind": BOOKING, "frequency": "DAILY"},
    {"key": "DMS_DELIVERY", "label": "DMS delivery dump", "kind": DELIVERY, "frequency": "DAILY"},
]


# --------------------------------------------------------------------------- reading the file

def _norm_header(value: Any) -> str:
    text_ = re.sub(r"\s+", " ", str(value or "")).strip().upper()
    return text_.strip(" :.-_")


# The headings a dealership's sheet gives the customer's name (normalised).
NAME_HEADINGS = ("CUSTOMER NAME", "CX NAME", "NAME OF CUSTOMER", "NAME OF THE CUSTOMER", "CUSTOMER'S NAME",
                 "CUSTOMERS NAME", "CUST NAME", "CUST. NAME", "CUSTOMER FULL NAME", "CUSTOMER", "PARTY NAME",
                 "NAME OF PARTY", "BUYER NAME")

# canonical -> the header names it goes by (normalised)
_BOOKING_COLUMNS: dict[str, tuple[str, ...]] = {
    "booking_number": ("BOOKING NUMBER", "BOOKING NO", "BOOKING NO."),
    "dms_booking_number": ("DMS BOOKING NUMBER", "OTF NUMBER", "OTF NO"),
    "event_date": ("CREATED DATE", "BOOKING DATE"),
    "stage": ("BOOKING STAGE",),
    "customer_name": NAME_HEADINGS,
    "mobile": ("CUSTOMER MOBILE PHONE", "MOBILE", "MOBILE NO", "PHONE NO", "CONTACT NO", "CONT NO"),
    "outlet_label": ("DEALER LOCATION", "BRANCH", "LOCATION"),
    "model": ("PRODUCT FAMILY", "MODEL"),
    "variant": ("VARIANT DESCRIPTION", "VARIANT", "VARIENT"),
    "consultant": ("SALES CONSULTANT", "SC NAME", "CONSULTANT", "FSC"),
}
_DELIVERY_COLUMNS: dict[str, tuple[str, ...]] = {
    "event_date": ("DATE OF DELIVERY", "DELIVERY DATE", "DATE"),
    "chassis": ("CHASSIS NO", "CHASSIS NUMBER", "CHASSIS", "VIN", "VIN NO"),
    "customer_name": NAME_HEADINGS,
    "mobile": ("PHONE NO", "MOBILE", "MOBILE NO", "CONT NO", "CONTACT NO", "CUSTOMER MOBILE PHONE"),
    "outlet_label": ("BRANCH", "LOCATION", "DEALER LOCATION"),
    "model": ("MODEL",),
    "variant": ("VARIENT", "VARIANT"),
    "invoice_number": ("INVOICE NO", "INVOICE NUMBER"),
    # Aditya's delivery report heads its booking number plain BOOKING (B-13421434).
    "booking_number": ("BOOKING NO", "BOOKING NUMBER", "BOOKING"),
    # Utkal's prints the booking date: the Deal Type rule reads it (2026-11-19).
    "booking_date": ("BOOKING DATE",),
    "registration_number": ("REGD.NO", "REGD NO", "REGISTRATION NO", "REG NO"),
    "consultant": ("SC NAME", "CONSULTANT", "FSC", "SALES CONSULTANT"),
}


@dataclass
class ParsedDump:
    kind: str
    file_format: str
    sheet_name: str
    rows: list[dict[str, Any]] = field(default_factory=list)
    # Why the file cannot be taken (the upload is refused, naming the column), and the rows the
    # dealership is to correct in its sheet (the upload is taken) -- 24 Nov 2026, see check_sheet.
    problems: list[str] = field(default_factory=list)
    row_issues: list[dict[str, Any]] = field(default_factory=list)
    sheet_rows: list[int | None] = field(default_factory=list)  # each row's row number in Excel


def detect_kind(headers: list[str]) -> str | None:
    names = set(headers)
    if "DMS BOOKING NUMBER" in names or {"BOOKING NUMBER", "BOOKING STAGE"} <= names:
        return BOOKING
    has_chassis = any(h in names for h in ("CHASSIS NO", "CHASSIS NUMBER", "CHASSIS", "VIN", "VIN NO"))
    has_date = any(h in names for h in ("DATE OF DELIVERY", "DELIVERY DATE", "DATE"))
    if has_chassis and has_date:
        return DELIVERY
    return None


def _format_name(kind: str, headers: list[str]) -> str:
    names = set(headers)
    if kind == BOOKING:
        return "DMS_BOOKING_REPORT"
    if "DATE OF DELIVERY" in names:
        return "DELIVERY_REGISTER_SEGMENT"  # Shivnath
    if "TIMESTAMP" in names:
        return "DELIVERY_FORM_RESPONSES"  # Utkal (Google Form)
    if "INVOICE NO" in names:
        return "DELIVERY_REPORT_INVOICED"  # Aditya
    return "DELIVERY_REGISTER"


_DIGITS = re.compile(r"\d")


def _is_phone(value: Any) -> bool:
    digits = re.sub(r"\D", "", str(value or ""))
    return 10 <= len(digits) <= 12 and digits[-10] in "6789"


def _columns(headers: list[str], names: dict[str, tuple[str, ...]], rows: list[tuple[Any, ...]]) -> dict[str, int]:
    """Each canonical field's column: the first column under any of its names. Of
    several location-like columns the one with the most distinct values (the outlet,
    not the dealer's own name); a name column whose values are phones is the phone."""
    out: dict[str, int] = {}
    used: set[int] = set()
    for key, aliases in names.items():
        found = [i for i, h in enumerate(headers) if h in aliases and i not in used]
        if not found:
            continue
        # Of columns under the same name, the ones that carry values (2026-11-20: Utkal's delivery
        # sheet heads two columns BOOKING DATE, the first empty; the empty one was read, every
        # row lost its booking date and bookings of August were marked Inscope).
        filled = [i for i in found if any(i < len(r) and r[i] not in (None, "") for r in rows)]
        found = filled or found
        if key == "customer_name":
            found = [i for i in found if not _mostly(rows, i, _is_phone)] or found
        if key == "outlet_label" and len(found) > 1:
            found.sort(key=lambda i: -len({str(r[i]).strip().upper() for r in rows if i < len(r) and r[i]}))
        if key == "event_date" and len(found) > 1:
            # the first named of its aliases (DATE OF DELIVERY before a plain DATE), then the first column
            found.sort(key=lambda i: (aliases.index(headers[i]), i))
        out[key] = found[0]
        used.add(found[0])
    if "mobile" not in out:
        for i in range(len(headers)):
            if i not in used and _mostly(rows, i, _is_phone):
                out["mobile"] = i
                break
    return out


def _mostly(rows: list[tuple[Any, ...]], i: int, test: Any) -> bool:
    values = [r[i] for r in rows[:200] if i < len(r) and r[i] not in (None, "")]
    return bool(values) and sum(1 for v in values if test(v)) >= 0.8 * len(values)


_DATE_FORMATS = ("%d-%b-%Y %I:%M %p", "%d-%b-%Y", "%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d.%m.%Y", "%d-%b-%y",
                 "%d/%m/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S")


def parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = re.sub(r"\s+", " ", str(value)).strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date()  # noqa: DTZ007 -- a calendar day
        except ValueError:
            continue
    try:
        # ISO as the stored raw row keeps a date ("2026-08-11T00:00:00").
        return datetime.fromisoformat(raw).date()
    except ValueError:
        return None


def _text(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    out = re.sub(r"\s+", " ", str(value)).strip()
    return out[:limit] or None


def mobile_key(value: Any) -> str | None:
    digits = re.sub(r"\D", "", str(value or ""))
    if isinstance(value, float) and float(value).is_integer():
        digits = str(int(value))
    return digits[-10:] if len(digits) >= 10 else None


def chassis_key(value: Any) -> str | None:
    """The last 8 characters of a chassis / VIN: dealers' registers print the short
    chassis (T6K14763), documents the full VIN (MA1...T6K14763)."""
    raw = re.sub(r"\([^)]*\)", " ", str(value or "")).upper()
    token = max(re.findall(r"[A-Z0-9]{6,}", raw), key=len, default="")
    return token[-8:] if len(token) >= 6 else None


def _jsonable(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def parse_workbook(data: bytes) -> ParsedDump:
    from openpyxl import load_workbook

    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise HTTPException(status_code=422, detail="The file could not be read as an Excel (.xlsx) workbook.") from exc
    best: ParsedDump | None = None
    try:
        for sheet in workbook.worksheets:
            values = []
            for n, row in enumerate(sheet.iter_rows(values_only=True)):
                values.append(row)
                if n > MAX_ROWS + 20:
                    break
            for at in range(min(12, len(values))):
                headers = [_norm_header(v) for v in values[at]]
                kind = detect_kind(headers)
                if kind is None:
                    continue
                # Each line with its row number in Excel (the heading is row at + 1).
                lines = [(at + 2 + k, r) for k, r in enumerate(values[at + 1:]) if any(v not in (None, "") for v in r)]
                parsed = _rows(kind, headers, [r for _, r in lines], sheet.title,
                               written=[re.sub(r"\s+", " ", str(v or "")).strip() for v in values[at]],
                               sheet_rows=[n for n, _ in lines])
                if parsed.rows and (best is None or len(parsed.rows) > len(best.rows)):
                    best = parsed
                break
    finally:
        workbook.close()
    if best is None:
        raise HTTPException(status_code=422, detail=(
            "No DMS booking or delivery report was found in this file: a booking report has a "
            "'DMS Booking Number' column; a delivery report a chassis / VIN and a delivery date."))
    if best.problems:
        raise HTTPException(status_code=422, detail=" ".join(best.problems))
    return best


def _rows(kind: str, headers: list[str], body: list[tuple[Any, ...]], sheet: str, *,
          written: list[str] | None = None, sheet_rows: list[int] | None = None) -> ParsedDump:
    columns = _columns(headers, _BOOKING_COLUMNS if kind == BOOKING else _DELIVERY_COLUMNS, body)
    out = ParsedDump(kind=kind, file_format=_format_name(kind, headers), sheet_name=sheet[:120])
    written = written or [h.title() for h in headers]
    issues: list[dict[str, Any]] = []
    readable = {"event_date": 0, "outlet_label": 0}
    unreadable: list[str] = []
    for n, r in enumerate(body[:MAX_ROWS]):
        def cell(key: str, r: tuple[Any, ...] = r) -> Any:
            i = columns.get(key)
            return r[i] if i is not None and i < len(r) else None

        event_date, event_issue = sheet_date(cell("event_date"))
        booking_cell = cell("booking_date") if kind == DELIVERY else None
        booking_date, booking_issue = sheet_date(booking_cell)
        row = {
            "event_date": event_date,
            "booking_date": booking_date,
            "booking_number": _text(cell("booking_number"), 60),
            "dms_booking_number": _text(cell("dms_booking_number"), 60),
            "customer_name": _text(cell("customer_name"), 300),
            "mobile": mobile_key(cell("mobile")),
            "chassis": _text(cell("chassis"), 40),
            "invoice_number": _text(cell("invoice_number"), 60),
            "registration_number": _text(cell("registration_number"), 40),
            "outlet_label": _text(cell("outlet_label"), 200),
            "model": _text(cell("model"), 200),
            "variant": _text(cell("variant"), 200),
            "stage": _text(cell("stage"), 60),
            "consultant": _text(cell("consultant"), 200),
            "raw": {h: _jsonable(v) for h, v in zip(headers, r, strict=False) if h and v not in (None, "")},
        }
        if kind == DELIVERY and row["booking_date"] is None and booking_issue is None and booking_cell in (None, ""):
            # The sheet's BOOKING DATE, however its columns were laid out: it decides Inscope /
            # Outscope (product owner 2026-11-19).
            booking_cell = row["raw"].get("BOOKING DATE")
            row["booking_date"], booking_issue = sheet_date(booking_cell)
        keyed = row["chassis"] if kind == DELIVERY else (row["booking_number"] or row["dms_booking_number"])
        if not keyed and not (row["customer_name"] and (row["mobile"] or row["event_date"])):
            continue  # a blank or total line
        out.rows.append(row)
        at = sheet_rows[n] if sheet_rows and n < len(sheet_rows) else None
        out.sheet_rows.append(at)
        readable["event_date"] += row["event_date"] is not None
        readable["outlet_label"] += row["outlet_label"] is not None
        if cell("event_date") not in (None, "") and row["event_date"] is None and len(unreadable) < 3:
            shown = _shown(cell("event_date"))
            if shown not in unreadable:
                unreadable.append(shown)
        date_heading = written[columns["event_date"]] if "event_date" in columns else ""
        if event_issue:
            issues.append(_issue(at, row, date_heading, cell("event_date"), event_issue))
        if booking_issue:
            heading = written[columns["booking_date"]] if "booking_date" in columns else "Booking Date"
            issues.append(_issue(at, row, heading, booking_cell, booking_issue))
        if row["booking_date"] and row["event_date"] and row["booking_date"] > row["event_date"]:
            heading = written[columns["booking_date"]] if "booking_date" in columns else "Booking Date"
            issues.append(_issue(at, row, heading, row["booking_date"],
                                 f"is after the {date_heading or 'delivery date'} {row['event_date']:%d %b %Y}"))
    out.problems = check_sheet(kind, headers, written, columns, body, len(out.rows), readable, unreadable)
    out.row_issues = issues[:MAX_ROW_ISSUES]
    return out


MAX_ROW_ISSUES = 500
_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _letter(i: int) -> str:
    """Excel's column letter of a 0-based column (0 -> A, 26 -> AA)."""
    out = ""
    i += 1
    while i:
        i, rest = divmod(i - 1, 26)
        out = _LETTERS[rest] + out
    return out


def _shown(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%d %b %Y") if value.year >= 1000 else f"{value.day}/{value.month}/{value.year:04d}"
    if isinstance(value, date):
        return value.strftime("%d %b %Y") if value.year >= 1000 else f"{value.day}/{value.month}/{value.year:04d}"
    return re.sub(r"\s+", " ", str(value)).strip()[:60]


def sheet_date(value: Any) -> tuple[date | None, str | None]:
    """A dump row's date and what is wrong with it. A date that is not one, or has an impossible
    year (11/3/0026: typed in a Google Form), is left empty and flagged, never guessed
    (product owner 2026-11-24)."""
    if value is None or value == "":
        return None, None
    day = parse_date(value)
    if day is None:
        return None, "is not a date"
    if not 2000 <= day.year <= 2100:
        return None, f"has the year {day.year:04d}"
    return day, None


def _issue(at: int | None, row: dict[str, Any], heading: str, value: Any, issue: str) -> dict[str, Any]:
    return {"sheetRow": at, "customer": row.get("customer_name"), "chassis": row.get("chassis"),
            "field": heading, "value": _shown(value) if value not in (None, "") else "", "issue": issue}


def check_sheet(kind: str, headers: list[str], written: list[str], columns: dict[str, int],
                body: list[tuple[Any, ...]], rows: int, readable: dict[str, int], unreadable: list[str]) -> list[str]:
    """Why a sheet cannot be taken: its date or its location cannot be read. 24 Nov 2026: Utkal's
    delivery sheet came with its LOCATION column headed "Delivery Date"; the first of the two
    "Delivery Date" columns (the outlets) was read as the date, every row lost its date and its
    outlet, and the upload was taken. Every earlier dump of every dealership had both on every row."""
    if not rows:
        return []
    names = _BOOKING_COLUMNS if kind == BOOKING else _DELIVERY_COLUMNS
    what = "booking" if kind == BOOKING else "delivery"
    problems: list[str] = []

    def same_heading(i: int) -> list[int]:
        return [j for j, h in enumerate(headers) if h == headers[i]
                and any(j < len(r) and r[j] not in (None, "") for r in body)]

    if "event_date" not in columns:
        listed = " / ".join(f"'{a.title()}'" for a in names["event_date"])
        problems.append(f"No {what} date column was found ({listed}). Add it and upload again.")
    elif readable["event_date"] * 2 < rows:
        i = columns["event_date"]
        twin = same_heading(i)
        seen = f" It holds values such as {', '.join(repr(v) for v in unreadable)}." if unreadable else ""
        problems.append(
            f"The '{written[i]}' column (column {_letter(i)}) has no readable {what} date in "
            f"{rows - readable['event_date']} of {rows} rows.{seen}"
            + (f" Two columns are headed '{written[i]}' (columns {' and '.join(_letter(j) for j in twin)}):"
               " if one of them should have another heading (such as Location), correct it" if len(twin) > 1
               else " Correct the column")
            + " and upload again.")
    if "outlet_label" not in columns:
        listed = " / ".join(f"'{a.title()}'" for a in names["outlet_label"])
        problems.append(f"No location column was found ({listed}): each row's outlet comes from it. "
                        "Add it and upload again.")
    elif readable["outlet_label"] * 2 < rows:
        i = columns["outlet_label"]
        problems.append(f"The '{written[i]}' column (column {_letter(i)}) is empty in "
                        f"{rows - readable['outlet_label']} of {rows} rows: each row's outlet comes from it. "
                        "Fill it and upload again.")
    return problems


# --------------------------------------------------------------------------- matching

def _alnum(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def dms_enquiry_number(row: dict[str, Any]) -> Any:
    """The ENQUIRY NUMBER a dump row prints (the booking dump has the column)."""
    raw = row.get("raw") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, dict):
        return None
    return raw.get("ENQUIRY NUMBER") or raw.get("ENQUIRY NO")


def booking_keys(booking_number: Any, dms_booking_number: Any) -> set[str]:
    """The keys a dump row's booking is known by: the B-number's digits, the OTF
    without "OTF", and the OTF's numeric tail (also without leading zeros)."""
    keys: set[str] = set()
    b = _alnum(booking_number)
    if b:
        keys.add(b.removeprefix("B") if re.fullmatch(r"B\d{5,}", b) else b)
    otf = _alnum(dms_booking_number)
    if otf:
        bare = otf.removeprefix("OTF")
        keys.add(bare)
        tail = re.search(r"(\d{4,})$", bare)
        if tail:
            keys.add(tail.group(1))
            keys.add(tail.group(1).lstrip("0"))
    return {k for k in keys if _usable_key(k)}


def strong_booking_keys(booking_number: Any, dms_booking_number: Any) -> set[str]:
    """The keys that name one booking on their own: the B-number, and the OTF with its series
    (27F021913). The OTF's numeric tail alone (21913) is a running number that repeats across
    OTF series -- Utkal's OTF27F021913 (Sahoo Agency) and Doolla Raju's booking form "21913"
    (product owner 2026-11-19) -- so a match on it needs the customer to agree."""
    keys: set[str] = set()
    b = _alnum(booking_number)
    if b:
        keys.add(b.removeprefix("B") if re.fullmatch(r"B\d{5,}", b) else b)
    otf = _alnum(dms_booking_number)
    if otf:
        keys.add(otf.removeprefix("OTF"))
    return {k for k in keys if _usable_key(k)}


def _same_customer(index: JourneyIndex, jid: str, row: dict[str, Any]) -> bool:
    """The dump row's customer is the Journey's: the same mobile, or the same person's name."""
    mobile = row.get("mobile")
    if mobile and jid in index.by_mobile.get(mobile, set()):
        return True
    name = row.get("customer_name")
    return bool(name) and any(same_person(name, n) for n in index.journeys[jid]["names"])


def journey_ref_keys(reference: Any) -> set[str]:
    """The keys a Journey's booking number (as the booking form prints it) is known by."""
    raw = _alnum(reference)
    if not raw:
        return set()
    raw = re.sub(r"^(OTFNO|OTF|BOOKINGNO|BKNO)", "", raw)
    keys = {raw}
    if re.fullmatch(r"B\d{5,}", raw):
        keys.add(raw[1:])
    if raw.isdigit():
        keys.add(raw.lstrip("0"))
    return {k for k in keys if _usable_key(k)}


def _usable_key(key: str) -> bool:
    """A number short enough to be anything (a receipt's "116") is not a booking's key."""
    return len(key) >= (5 if key.isdigit() else 6)


def _model_tokens(value: Any) -> set[str]:
    return {t for t in re.findall(r"[A-Z0-9]+", str(value or "").upper().replace("-", "")) if len(t) >= 3}


def same_model(a: Any, b: Any) -> bool:
    """The same car, however the DMS and the papers space or extend its name (2026-11-18:
    "XEV9S" / "XEV 9S", "BE 6" / "BE6 Pack Three 79", "3XO" / "XUV3XO EV" were taken for
    different models and the bookings reported "not in Verigence"): the names compared with
    spaces and punctuation taken out, one within the other (3 characters at least), or a
    word in common."""
    if _model_tokens(a) & _model_tokens(b):
        return True
    x, y = re.sub(r"[^A-Z0-9]", "", str(a or "").upper()), re.sub(r"[^A-Z0-9]", "", str(b or "").upper())
    shorter, longer = sorted((x, y), key=len)
    return len(shorter) >= 3 and shorter in longer


@dataclass
class JourneyIndex:
    by_ref: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    by_enquiry: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    by_chassis: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    by_mobile: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    # The DMS customer id the dealer's invoices print (R270905009) and the vehicle's
    # registration number: what the OEM's scheme dumps (extended warranty, RSA) carry
    # beside the chassis -- they print no customer name or mobile (2026-11-17).
    by_customer_code: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    by_registration: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    journeys: dict[str, dict[str, Any]] = field(default_factory=dict)


# The papers of the vehicle being sold that print its chassis / VIN. Until 2026-11-17 only
# the first six were read: of 59 vehicles of 2026 in Utkal's October extended warranty dump,
# 9 were on a Journey only through its accessory invoice, tax invoice, insurance cover or
# RTO challan and so were "not in Verigence". Never the exchange vehicle's papers.
CHASSIS_DOCUMENT_TYPES = (
    "customer_invoice_dms", "customer_invoice_tally", "customer_ledger", "form_21", "vehicle_rc", "gate_pass",
    "tax_invoice_tally", "accessory_invoice_dms", "accessory_invoice_tally", "insurance_cover", "rto_challan",
    "ew_invoice", "rsa_invoice", "delivery_order_cover",
)
# The same vehicle's papers that print its registration number (not the RC, valuation,
# transfer or no-dues papers: those are the exchange vehicle's).
REGISTRATION_DOCUMENT_TYPES = (
    "rto_challan", "gate_pass", "customer_invoice_dms", "tax_invoice_tally", "insurance_cover", "form_21",
    "accessory_invoice_dms", "accessory_invoice_tally", "ew_invoice", "rsa_invoice", "delivery_order_cover",
)
_REGISTRATION = re.compile(r"^(?:[A-Z]{2}\d{1,2}[A-Z]{0,3}\d{4}|\d{2}BH\d{4}[A-Z]{1,2})$")


def registration_key(value: Any) -> str | None:
    """A registration number as compared (OD02DV8990, 23BH5495F); None for 'New',
    'OD02 BHUBANESWAR' (the RTO, not a number) or a chassis printed in its place."""
    key = _alnum(value)
    return key if _REGISTRATION.fullmatch(key) else None


def customer_code_key(value: Any) -> str | None:
    """The DMS customer id (R270905009, C240333566): a letter and at least six digits."""
    key = _alnum(value)
    return key if re.fullmatch(r"[A-Z]{1,3}\d{6,}", key) else None


_INDEX_SQL = """
    WITH rc AS (
        -- The first money receipt's date: the booking date when the booking form gives none
        -- (2026-11-22, uc03_booking_day; never the upload day).
        """ + FIRST_RECEIPT_SQL + """
    ), j AS (
        SELECT j.journey_id, j.journey_reference, j.outlet_id, rc.first_receipt,
               COALESCE(NULLIF(c.legal_name, ''),
                        CASE WHEN c.display_name ~* '^[0-9a-f]{8}-[0-9a-f]{4}-' THEN NULL ELSE c.display_name END)
                 AS customer_name,
               c.mobile_number, b.booking_reference, b.booking_date, jp.model_name_snapshot AS model,
               -- Delivered in Verigence: a delivery document on file, or the car delivered --
               -- the one rule (uc03_delivery_start, 2026-10-28). The Delivery stage row opens
               -- on its own within minutes of a booking upload, so it is not one (2026-11-21:
               -- 125 journeys with no delivery paper read as delivered against the DMS).
               """ + DELIVERY_STARTED_SQL.format(t="j.tenant_id", j="j.journey_id") + """ AS has_delivery,
               vr.vin, vr.chassis_number,
               -- Cancelled in Verigence, or closed as a duplicate (2026-11-22): no booking to
               -- match by OTF, mobile or name (a PC closed a journey as "document upload failed"
               -- and started a fresh one for the same sale). Its chassis still finds it: the
               -- chassis is the vehicle, and journeys closed that way held complete deliveries.
               EXISTS (SELECT 1 FROM auditcore.journey_stage_states cs
                       WHERE cs.tenant_id = j.tenant_id AND cs.journey_id = j.journey_id
                         AND cs.stage_code = 'BOOKING'
                         AND cs.business_status IN ('BOOKING_CANCELLED', 'DUPLICATE_BOOKING')) AS cancelled
        FROM auditcore.journeys j
        LEFT JOIN auditcore.customers c ON c.tenant_id = j.tenant_id AND c.customer_id = j.customer_id
        LEFT JOIN auditcore.bookings b ON b.tenant_id = j.tenant_id AND b.journey_id = j.journey_id
        LEFT JOIN auditcore.journey_products jp ON jp.tenant_id = j.tenant_id AND jp.journey_id = j.journey_id
        LEFT JOIN auditcore.vehicle_records vr ON vr.tenant_id = j.tenant_id AND vr.journey_id = j.journey_id
        LEFT JOIN rc ON rc.journey_id = j.journey_id
        WHERE j.tenant_id = :t AND j.dealer_id = :d
    )
    SELECT j.*, f.field_key, f.source_document_type_key AS doc, f.effective_value #>> '{}' AS value
    FROM j
    LEFT JOIN auditcore.journey_document_extracted_fields f
      ON f.tenant_id = :t AND f.journey_id = j.journey_id
     AND jsonb_typeof(f.effective_value) IN ('string', 'number')
     -- Only the papers on file now (2026-11-22): a booking form held as another customer's
     -- (FOREIGN), replaced (SUPERSEDED) or removed still kept its values here, and a Journey
     -- went on "carrying" that customer's OTF and mobile -- the DMS gave it their row.
     AND EXISTS (SELECT 1 FROM auditcore.evidence e
                 WHERE e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id
                   AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE')
     AND (
          (f.field_key = 'booking_reference_number' AND f.source_document_type_key = 'booking_form')
       -- the enquiry number, read off the booking form or docket (2026-11-23)
       OR (f.field_key = 'enquiry_number' AND f.source_document_type_key IN ('booking_form', 'booking_docket'))
       OR (f.field_key IN ('customer_phone', 'phone_number')
           AND f.source_document_type_key IN ('booking_form', 'dealer_receipt', 'customer_kyc'))
       OR (f.field_key IN ('vin_number', 'chassis_number') AND f.source_document_type_key = ANY(:chassis_types))
       OR (f.field_key = 'customer_name' AND f.source_document_type_key IN ('customer_kyc', 'booking_form'))
       -- the booking form's own date (2026-11-24): tells a rebooking from the booking it replaced
       OR (f.field_key = 'booking_date' AND f.source_document_type_key IN ('booking_form', 'booking_docket'))
       OR f.field_key = 'buyer_customer_id'
       OR (f.field_key IN ('registration_number', 'vehicle_registration_number')
           AND f.source_document_type_key = ANY(:registration_types))
     )
"""


def build_index(connection: Connection, *, tenant_id: str, dealer_id: UUID) -> JourneyIndex:
    index = JourneyIndex()
    for r in connection.execute(text(_INDEX_SQL), {
            "t": tenant_id, "d": str(dealer_id), "chassis_types": list(CHASSIS_DOCUMENT_TYPES),
            "registration_types": list(REGISTRATION_DOCUMENT_TYPES)}).mappings():
        jid = str(r["journey_id"])
        journey = index.journeys.get(jid)
        if journey is None:
            journey = index.journeys[jid] = {
                "journeyId": jid, "reference": r["journey_reference"], "outletId": r["outlet_id"],
                "customer": r["customer_name"], "names": set(), "model": r["model"],
                "bookingDate": r["booking_date"],
                # The booking's days (2026-11-22, uc03_booking_day): the booking form's date and
                # the first money receipt's -- either may match the DMS's date, within
                # BOOKING_MATCH_DAYS. Never the upload day.
                "bookingDays": {d for d in (r["booking_date"], r["first_receipt"]) if d is not None},
                "firstReceipt": r["first_receipt"],
                "hasDelivery": bool(r["has_delivery"]),
                "cancelled": bool(r["cancelled"]),
                "mobiles": set(), "refs": set(),
            }
            # An enquiry number kept as the booking reference is no booking number (2026-11-23).
            for key in ([] if is_enquiry_number(r["booking_reference"]) else journey_ref_keys(r["booking_reference"])):
                index.by_ref[key].add(jid)
                journey["refs"].add(key)
            for value in (r["vin"], r["chassis_number"]):
                if (key := chassis_key(value)) is not None:
                    index.by_chassis[key].add(jid)
            if (key := mobile_key(r["mobile_number"])) is not None:
                index.by_mobile[key].add(jid)
                journey["mobiles"].add(key)
            if r["customer_name"]:
                journey["names"].add(r["customer_name"])
        field_key, value = r["field_key"], r["value"]
        if not field_key or not value:
            continue
        if field_key == "booking_reference_number" and not is_enquiry_number(value):
            for key in journey_ref_keys(value):
                index.by_ref[key].add(jid)
                journey["refs"].add(key)
        elif field_key in ("booking_reference_number", "enquiry_number"):
            if (key := enquiry_key(value)) is not None:
                index.by_enquiry[key].add(jid)
        elif field_key in ("customer_phone", "phone_number"):
            if (key := mobile_key(value)) is not None:
                index.by_mobile[key].add(jid)
                journey["mobiles"].add(key)
        elif field_key in ("vin_number", "chassis_number"):
            if (key := chassis_key(value)) is not None:
                index.by_chassis[key].add(jid)
        elif field_key == "customer_name":
            journey["names"].add(value)
        elif field_key == "booking_date" and r["doc"] in ("booking_form", "booking_docket"):
            # The booking form's own date is the booking date (2026-11-22) even where the
            # Journey's booking row has none yet: two DMS bookings of one customer are told
            # apart by it (2026-11-24, a rebooking and the booking it replaced).
            if (day := parse_date(value)) is not None and 2000 <= day.year <= 2100:
                journey["bookingDays"].add(day)
        elif field_key == "buyer_customer_id":
            if (key := customer_code_key(value)) is not None:
                index.by_customer_code[key].add(jid)
        elif (field_key in ("registration_number", "vehicle_registration_number")
              and (key := registration_key(value)) is not None):
            index.by_registration[key].add(jid)
    return index


NAME_DATE_DAYS = BOOKING_MATCH_DAYS  # 2: the booking form or first receipt date (2026-11-22)

# A mobile or booking number one or two digits from the customer's (2026-11-21, Aditya's
# Sujit Kumar Bastia: the booking form read 9337354361 for 9337359361 and B-1348698 for
# B-13486428, its date as 2020 and the model as XUV-9S for XEV 9S -- every check missed the
# exact name, and 24 such bookings of that week stood "not in Verigence").
NEAR_DIGITS = 2


def _edits(a: str, b: str) -> int:
    """Levenshtein distance (insertions, deletions, substitutions)."""
    previous = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        current = [i]
        for j, y in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (x != y)))
        previous = current
    return previous[-1]


def near_mobile(a: str | None, journey_mobiles: set[str]) -> bool:
    return bool(a) and any(sum(x != y for x, y in zip(a, m)) <= NEAR_DIGITS for m in journey_mobiles
                           if len(m) == len(a))


def near_booking(row_keys: set[str], journey_refs: set[str]) -> bool:
    """A booking number with one or two digits misread, dropped or added: digit keys of six
    digits and more only (shorter running numbers repeat)."""
    digits = {k for k in row_keys if k.isdigit() and len(k) >= 6}
    return any(_edits(k, r) <= NEAR_DIGITS for k in digits for r in journey_refs if r.isdigit() and len(r) >= 6)


def _one(found: set[str]) -> str | None:
    return next(iter(found)) if len(found) == 1 else None


def _earliest_alike(index: JourneyIndex, found: set[str]) -> str | None:
    """The earliest (by reference) of two or more Journeys of one customer -- every pair agrees
    on the name -- or None when they are not alike."""
    if len(found) < 2:
        return None
    journeys = [index.journeys[j] for j in found]
    first = journeys[0]["names"]
    if not first or not all(any(same_person(a, b) for a in first for b in j["names"]) for j in journeys[1:]):
        return None
    return min(found, key=lambda j: (str(index.journeys[j].get("reference") or ""), j))


def match_row(index: JourneyIndex, kind: str, row: dict[str, Any], taken: frozenset[str] | set[str] = frozenset()
              ) -> tuple[str | None, str | None]:
    """(journey id, basis) or (None, None). ``taken``: Journeys already claimed by another row
    of the same dump -- a Journey is one vehicle, one row (2026-11-19)."""

    def one(found: set[str]) -> str | None:
        return _one(set(found) - set(taken) - cancelled)

    # Journeys cancelled in Verigence take no match but by their chassis (2026-11-22).
    cancelled = {jid for jid, j in index.journeys.items() if j.get("cancelled")}
    if kind == BOOKING:
        return _match_booking(index, row, set(taken) | cancelled)

    # A delivery row: the chassis first. It is the vehicle itself, printed on the gate pass,
    # invoice, insurance and RTO papers; the booking number comes from one booking form, the
    # page most easily filed on the wrong Journey (2026-11-21: another customer's booking form
    # filed on ADI-BO-261120-022 took that Journey from the row carrying its own chassis).
    if kind == DELIVERY and (key := chassis_key(row.get("chassis"))) is not None \
            and (jid := _one(set(index.by_chassis.get(key, set())) - set(taken))) is not None:
        return jid, "CHASSIS"
    strong = strong_booking_keys(row.get("booking_number"), row.get("dms_booking_number"))
    for key in sorted(booking_keys(row.get("booking_number"), row.get("dms_booking_number")), key=lambda k: k not in strong):
        if (jid := one(index.by_ref.get(key, set()))) is not None and (key in strong or _same_customer(index, jid, row)):
            return jid, "BOOKING_NUMBER"
    # The enquiry number, after the booking number (2026-11-23): booking forms carry it, and it
    # was read where the booking number should be on many journeys; the DMS prints it in its
    # own column.
    if (key := enquiry_key(dms_enquiry_number(row))) is not None \
            and (jid := one(index.by_enquiry.get(key, set()))) is not None:
        return jid, "ENQUIRY_NUMBER"
    if (key := row.get("mobile")) and (found := set(index.by_mobile.get(key, set())) - set(taken) - cancelled):
        if (jid := one(found)) is not None:
            return jid, "MOBILE"
        # one customer, two bookings: the one of the same model
        same_model_ = {j for j in found if same_model(index.journeys[j]["model"], row.get("model"))}
        if (jid := one(same_model_)) is not None:
            return jid, "MOBILE"
        # Several Journeys alike -- the same mobile, model and customer (2026-11-22): a fleet
        # buyer's identical vehicles (two MAXX HD booked the same day: the DMS has two rows) or
        # one booking uploaded twice. Each row takes the earliest still free, so two rows take
        # the two Journeys, and a second copy is left over for the cross-check to name as a
        # duplicate. Until then every such row stood "not in Verigence" and every Journey extra.
        if (jid := _earliest_alike(index, same_model_)) is not None:
            return jid, "MOBILE"
    name = row.get("customer_name")
    if name:
        named = {jid for jid, j in index.journeys.items()
                 if jid not in taken and jid not in cancelled and any(same_person(name, n) for n in j["names"])}
        # A booking row: the customer's name and the booking date the DMS prints, within
        # NAME_DATE_DAYS of the Journey's (2026-11-18: papers often carry no OTF or a misread
        # mobile; the date, not the model, tells two customers of one name apart).
        day = row.get("event_date")
        if kind == BOOKING and isinstance(day, date):
            dated = {j for j in named
                     if any(abs((d - day).days) <= NAME_DATE_DAYS for d in index.journeys[j].get("bookingDays") or ())}
            if (jid := one(dated)) is not None:
                return jid, "NAME_DATE"
        if (jid := one({j for j in named if same_model(index.journeys[j]["model"], row.get("model"))})) is not None:
            return jid, "NAME_MODEL"
        # The customer's name and a mobile or booking number one or two digits off: the same
        # person with a number misread on the papers (2026-11-21). One such Journey only.
        keys = booking_keys(row.get("booking_number"), row.get("dms_booking_number"))
        near = {j for j in named if near_mobile(mobile_key(row.get("mobile")), index.journeys[j].get("mobiles", set()))
                or near_booking(keys, index.journeys[j].get("refs", set()))}
        if (jid := one(near)) is not None:
            return jid, "NAME_NEAR_ID"
    return None, None


# A booking row (product owner 2026-11-24): the OTF first; without it, two things must agree --
# never the mobile alone or the name alone.
MOBILE_DATE_DAYS = 7   # mobile + booking date: the DMS often enters a booking days after the form
NAME_MODEL_DAYS = 45   # name + model: the booking within this many days (Menaka Behera: 31)


def days_apart(index: JourneyIndex, jid: str, day: Any) -> int | None:
    """Days between the DMS booking date and the nearest of the Journey's booking days (the
    booking form's, the first receipt's); None when either is unknown."""
    if not isinstance(day, date):
        return None
    gaps = [abs((d - day).days) for d in index.journeys[jid].get("bookingDays") or ()]
    return min(gaps) if gaps else None


def _nearest(index: JourneyIndex, found: set[str], day: Any) -> str | None:
    """The one Journey booked nearest the DMS booking date (2026-11-24: N.Santosh Kumar
    Choudhury's 19 Nov rebooking took his 14 Nov booking's Journey on the mobile)."""
    gaps = {j: g for j in found if (g := days_apart(index, j, day)) is not None}
    if not gaps:
        return None
    best = min(gaps.values())
    nearest = [j for j, g in gaps.items() if g == best]
    return nearest[0] if len(nearest) == 1 else None


def _choose(index: JourneyIndex, found: set[str], row: dict[str, Any], *, alike: bool = False) -> str | None:
    """One of the Journeys a booking row agrees with: the only one; else the only one of the
    same model; else the one booked nearest the DMS date; on the mobile (``alike``), else the
    earliest of several alike -- a fleet buyer's identical vehicles (2026-11-22). Never on a
    name: two customers' papers can share one Journey's names (2026-11-24, PRASANTA KUMAR SAHU
    and BHARAT NAIK, both booked 17 Nov) and the earliest would take the other's."""
    if (jid := _one(found)) is not None:
        return jid
    same = {j for j in found if same_model(index.journeys[j]["model"], row.get("model"))}
    if (jid := _one(same)) is not None:
        return jid
    if (jid := _nearest(index, same or found, row.get("event_date"))) is not None:
        return jid
    return _earliest_alike(index, same) if alike else None


def _named(index: JourneyIndex, jid: str, name: Any) -> bool:
    return bool(name) and any(same_person(name, n) for n in index.journeys[jid]["names"])


def _match_booking(index: JourneyIndex, row: dict[str, Any], unavailable: set[str]) -> tuple[str | None, str | None]:
    """A booking dump row's Journey (product owner 2026-11-24): the OTF / B-number, the enquiry
    number; else two things that agree -- the OTF a digit or two off and the name, the mobile and
    the name, the mobile and the booking date (MOBILE_DATE_DAYS), the name and the booking date
    (NAME_DATE_DAYS), the name word for word and the model (booked within NAME_MODEL_DAYS), the
    name and a mobile a digit or two off. The mobile alone and the name alone match nothing:
    "Prajnaraj Pradhan" took MANORAMA CONSTRUCTIONS' Journey on a mobile, "Chitta Ranjan Patra"
    RANJANA PATRA's (booked two months earlier) on a name and a model."""

    def free(found: Any) -> set[str]:
        return set(found) - unavailable

    def one(found: Any) -> str | None:
        return _one(free(found))

    strong = strong_booking_keys(row.get("booking_number"), row.get("dms_booking_number"))
    keys = booking_keys(row.get("booking_number"), row.get("dms_booking_number"))
    for key in sorted(keys, key=lambda k: k not in strong):
        if (jid := one(index.by_ref.get(key, set()))) is not None and (key in strong or _same_customer(index, jid, row)):
            return jid, "BOOKING_NUMBER"
    if (key := enquiry_key(dms_enquiry_number(row))) is not None \
            and (jid := one(index.by_enquiry.get(key, set()))) is not None:
        return jid, "ENQUIRY_NUMBER"
    name, day, mobile = row.get("customer_name"), row.get("event_date"), row.get("mobile")
    candidates = free(index.journeys)
    if name:
        near = {j for j in candidates if near_booking(keys, index.journeys[j].get("refs", set())) and _named(index, j, name)}
        if (jid := _choose(index, near, row)) is not None:
            return jid, "NEAR_BOOKING_NUMBER"
    if mobile and (by_mobile := free(index.by_mobile.get(mobile, set()))):
        if (jid := _choose(index, {j for j in by_mobile if _named(index, j, name)}, row, alike=True)) is not None:
            return jid, "MOBILE_NAME"
        dated = {j for j in by_mobile if (g := days_apart(index, j, day)) is not None and g <= MOBILE_DATE_DAYS}
        if (jid := _choose(index, dated, row, alike=True)) is not None:
            return jid, "MOBILE_DATE"
    if not name:
        return None, None
    named = {j for j in candidates if _named(index, j, name)}
    dated = {j for j in named if (g := days_apart(index, j, day)) is not None and g <= NAME_DATE_DAYS}
    if (jid := _choose(index, dated, row)) is not None:
        return jid, "NAME_DATE"
    word_for_word = {j for j in named if any(same_name_word_for_word(name, n) for n in index.journeys[j]["names"])}
    modelled = {j for j in word_for_word if same_model(index.journeys[j]["model"], row.get("model"))
                and ((g := days_apart(index, j, day)) is None or g <= NAME_MODEL_DAYS)}
    if (jid := _one(modelled)) is not None:
        return jid, "NAME_MODEL"
    if (jid := _one({j for j in named if near_mobile(mobile_key(mobile), index.journeys[j].get("mobiles", set()))})) is not None:
        return jid, "NAME_NEAR_ID"
    return None, None


# The order rows claim Journeys in: the surest match first (2026-11-19). MOBILE is the delivery
# rows' (and the earlier booking matches'); a booking row's mobile match names its second thing.
_BASIS_RANK = {"CHASSIS": 0, "BOOKING_NUMBER": 1, "ENQUIRY_NUMBER": 2, "NEAR_BOOKING_NUMBER": 3, "MOBILE": 4,
               "MOBILE_NAME": 4, "MOBILE_DATE": 5, "NAME_DATE": 6, "NAME_MODEL": 7, "NAME_NEAR_ID": 8}


def _line_key(kind: str, row: dict[str, Any]) -> str | None:
    """What makes two lines of one dump the same vehicle: the chassis (delivery), the OTF /
    booking number (booking)."""
    if kind == DELIVERY:
        return chassis_key(row.get("chassis"))
    key = _alnum(row.get("dms_booking_number")) or _alnum(row.get("booking_number"))
    return key if len(key) >= 6 else None


def outcome_of(kind: str, row: dict[str, Any], journey: dict[str, Any] | None) -> str:
    if kind == BOOKING and "CANCEL" in str(row.get("stage") or "").upper():
        return CANCELLED if journey is None else MATCHED
    if journey is None:
        return MISSING
    if kind == DELIVERY and not journey["hasDelivery"]:
        return NOT_IN_TOOL
    return MATCHED


def outlet_for(label: Any, outlets: list[dict[str, Any]]) -> str | None:
    """The dealer's outlet a dump's location names ("CUTTACK", "KHORDHA_SZ",
    "PURI_BY_PASS_SH", "MANCHESWAR FULLRANGE ..."): one outlet whose name carries the
    location's first word (5 letters are enough: BHUBANESHW / Bhubaneswar)."""
    words = [w for w in re.findall(r"[A-Z]+", str(label or "").upper()) if len(w) >= 3]
    if not words:
        return None
    head = words[0][:5]
    found = [o for o in outlets
             if any(w.startswith(head) for w in re.findall(r"[A-Z]+", str(o["outlet_name"]).upper().split(" - ", 1)[-1]))]
    return str(found[0]["outlet_id"]) if len(found) == 1 else None


# --------------------------------------------------------------------------- access

def _roles(connection: Connection, tenant_id: str, actor_id: str) -> set[str]:
    rows = connection.execute(
        text("""
            SELECT DISTINCT upper(business_role_code) FROM auditcore.business_assignments
            WHERE tenant_id = :t AND security_actor_id = :a AND assignment_status = 'ACTIVE'
              AND effective_from <= now() AND (effective_to IS NULL OR effective_to >= now())
        """),
        {"t": tenant_id, "a": actor_id},
    ).scalars().all()
    out = set()
    for role in rows:
        role = str(role or "")
        out.add("TL" if role in ("TL", "TEAM_LEAD", "TEAMLEAD") else "PM" if role in ("PM", "PROJECT_MANAGER") else role)
    return out


def _access(connection: Connection, tenant_id: str, principal: HumanPrincipal, client: SecurityAuthorizationClient,
            permissions: tuple[str, ...], roles: tuple[str, ...]) -> set[str]:
    access = authorize_p2_any(connection, tenant_id=tenant_id, journey_id=None, human_principal=principal,
                              authorization_client=client, permission_keys=permissions)
    if (access.functional_role or "").upper() in _ADMIN_ROLES:
        return {"ADMIN"}
    held = _roles(connection, tenant_id, principal.subject)
    if not held & set(roles):
        raise HTTPException(status_code=403, detail="This is for " + " / ".join(
            {"TL": "Team Leads", "REVIEWER": "Reviewers", "PM": "Project Managers", "EXECUTIVE": "Executives"}[r]
            for r in roles) + ".")
    return held


def _dealers(connection: Connection, tenant_id: str, actor_id: str, admin: bool) -> list[dict[str, Any]]:
    """The dealerships the caller covers: all for an administrator or a Project-wide
    mapping, else those of their mapped outlets."""
    rows = connection.execute(
        text("""
            SELECT d.dealer_id, d.dealer_name FROM auditcore.dealers d
            WHERE d.tenant_id = :t AND (
              :admin OR EXISTS (
                SELECT 1 FROM auditcore.business_assignments ba
                WHERE ba.tenant_id = :t AND ba.security_actor_id = :a AND ba.assignment_status = 'ACTIVE'
                  AND ba.effective_from <= now() AND (ba.effective_to IS NULL OR ba.effective_to >= now())
                  AND (ba.dealer_id IS NULL OR ba.dealer_id = d.dealer_id)))
            ORDER BY lower(d.dealer_name)
        """),
        {"t": tenant_id, "a": actor_id, "admin": admin},
    ).mappings().all()
    return [{"dealerId": str(r["dealer_id"]), "dealerName": r["dealer_name"]} for r in rows]


def _today(connection: Connection, tenant_id: str) -> date:
    from zoneinfo import ZoneInfo

    name = connection.execute(text("SELECT timezone_name FROM auditcore.projects WHERE tenant_id = :t"),
                              {"t": tenant_id}).scalar_one_or_none() or "Asia/Kolkata"
    return datetime.now(UTC).astimezone(ZoneInfo(name)).date()


def _month(value: str | None, today: date) -> date:
    if not value:
        return today.replace(day=1)
    try:
        return datetime.strptime(value, "%Y-%m").date()  # noqa: DTZ007 -- a calendar month
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Month is YYYY-MM.") from exc


def _name_of(connection: Connection, actor_id: str) -> str | None:
    return connection.execute(
        text("SELECT display_name FROM auditcore.people_names WHERE actor_id = :a LIMIT 1"), {"a": actor_id},
    ).scalar_one_or_none()


# --------------------------------------------------------------------------- matching a stored dump

OUT_OF_PERIOD = "OUT_OF_PERIOD"
# A line repeating another line of the same dump (the same chassis / OTF), 2026-11-19: kept,
# listed, not counted.
DUPLICATE = "DUPLICATE"
# A row of a model out of scope (product owner 2026-11-19): kept in the file as uploaded, never
# matched, counted, shown or reported -- as if it were not in the dump.
EXCLUDED = "EXCLUDED"
# Mahindra's last-mile and small commercial vehicles are not audited (product owner
# 2026-11-19: "these models are out of scope for us.. so dont show them or remove them from
# the DMS dumps for mahindra whenever gets uploaded").
OUT_OF_SCOPE_MODELS = ("ALFA LOAD", "ALFA PASSENGER", "JEETO STRONG", "TREO", "TREO AUTO", "TREO PLUS", "UDO", "ZEO",
                       "ZOR GRAND")


def out_of_scope_model(*values: Any) -> str | None:
    """The out-of-scope model a row's model (or product family) names, if any: the name itself,
    or the name followed by more words (TREO PLUS HILOAD)."""
    for value in values:
        name = re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9 ]", " ", str(value or "").upper())).strip()
        if not name:
            continue
        for model in sorted(OUT_OF_SCOPE_MODELS, key=len, reverse=True):  # TREO PLUS before TREO
            if name == model or name.startswith(model + " "):
                return model
    return None


def row_out_of_scope(row: dict[str, Any]) -> str | None:
    raw = row.get("raw") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    return out_of_scope_model(row.get("model"), raw.get("PRODUCT FAMILY"), raw.get("MODEL"))


def dump_window(period_month: date, business_date: date) -> tuple[date, date]:
    """The days a dump is compared for (product owner 2026-11-18: "till the day of upload from
    the start of the month"): the 1st of its month to its upload day, within the month."""
    month_end = _next_month(period_month) - timedelta(days=1)
    return period_month, min(business_date, month_end)


def compared_until(connection: Connection, tenant_id: str, dump: dict[str, Any]) -> date:
    """The last day a dump is compared for: its window's last day (dump_window), but no later
    than the latest date the dump's own rows carry (2026-11-22). A dump uploaded on the 21st
    whose rows stop at the 19th holds nothing of the 20th yet; bookings dated after its last row
    were wrongly counted "In Verigence, not in DMS"."""
    window_end = dump_window(dump["period_month"], dump["business_date"])[1]
    last = connection.execute(text("""
        SELECT max(event_date) FROM auditcore.p2_dms_dump_rows
        WHERE tenant_id = :t AND dump_id = CAST(:id AS uuid) AND event_date <= :end
          AND outcome NOT IN ('EXCLUDED', 'DUPLICATE')
    """), {"t": tenant_id, "id": str(dump["dump_id"]), "end": window_end}).scalar()
    return min(window_end, last) if last is not None else window_end


def dms_delivery_bookings(connection: Connection, tenant_id: str, dealer_id: str, upto: date
                          ) -> dict[str, date | None]:
    """Journey -> the booking date the DMS delivery dump prints for it (None when it prints
    none), for each Journey any of the dealership's delivery dumps up to ``upto`` found. Such a
    Journey is in the DMS (2026-11-22): retailed, it is not an extra booking of Verigence's,
    and the DMS's booking date decides its month (several such Journeys were booked in the DMS
    months earlier). A year before 2000 is a typo
    in the dump (0026-09-10), not a date."""
    out: dict[str, date | None] = {}
    for r in connection.execute(text("""
        SELECT CAST(r.journey_id AS text) AS journey_id, r.booking_date
        FROM auditcore.p2_dms_dump_rows r
        JOIN auditcore.p2_dms_dumps u ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id
        WHERE r.tenant_id = :t AND CAST(u.dealer_id AS text) = :d AND u.status = 'ACTIVE'
          AND u.dump_kind = 'DELIVERY' AND u.business_date <= :upto AND r.journey_id IS NOT NULL
          AND r.outcome NOT IN ('OUT_OF_PERIOD', 'EXCLUDED', 'DUPLICATE')
        ORDER BY u.business_date, u.uploaded_at_utc, r.row_no
    """), {"t": tenant_id, "d": str(dealer_id), "upto": upto}).mappings():
        day = r["booking_date"]
        out[r["journey_id"]] = day if day is not None and day.year >= 2000 else out.get(r["journey_id"])
    return out


def dms_dates(connection: Connection, tenant_id: str, dealer_id: str, upto: date) -> dict[str, dict[str, date]]:
    """kind -> Journey -> the date the DMS gives it. The DMS is the source of truth for the date
    of a booking or a delivery (product owner 2026-11-19: "you have to stick to the DMS date ...
    DMS will always be source of truth.. no matter"): a Journey any of the dealership's dumps
    found is dated by that dump's row, whatever date Verigence reads from the papers. From the
    dealership's active dumps uploaded up to ``upto``; the latest dump's row decides."""
    out: dict[str, dict[str, date]] = {BOOKING: {}, DELIVERY: {}}
    for r in connection.execute(
        text("""
            SELECT r.dump_kind, CAST(r.journey_id AS text) AS journey_id, r.event_date
            FROM auditcore.p2_dms_dump_rows r
            JOIN auditcore.p2_dms_dumps u ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id
            WHERE r.tenant_id = :t AND CAST(u.dealer_id AS text) = :d AND u.status = 'ACTIVE'
              AND u.business_date <= :upto AND r.journey_id IS NOT NULL AND r.event_date IS NOT NULL
              AND r.outcome NOT IN ('OUT_OF_PERIOD', 'EXCLUDED', 'DUPLICATE')
            ORDER BY u.business_date, u.uploaded_at_utc, r.row_no
        """),
        {"t": tenant_id, "d": str(dealer_id), "upto": upto},
    ).mappings():
        if r["dump_kind"] in out:
            out[r["dump_kind"]][r["journey_id"]] = r["event_date"]
    return out


def chassis_manufacture_month(value: Any, *, today: date | None = None) -> date | None:
    """The 1st of the month a Mahindra vehicle was made in, from a full VIN or from the last
    eight characters a delivery report prints (T2H76332: year T = 2026, plant 2, month H =
    August, serial) -- checked against the VINs of matched Journeys on 2026-11-19."""
    from audit_core.uc03_p2_journey_classification import (
        _MONTH_CODES,
        _YEAR_CODES,
        vin_manufacture_month,
    )

    full = vin_manufacture_month(value, today=today)
    if full is not None:
        return full
    short = re.sub(r"[^A-Z0-9]", "", str(value or "").upper())
    if len(short) != 8 or not short[3:].isdigit():
        return None
    year, month = _YEAR_CODES.get(short[0]), _MONTH_CODES.get(short[2])
    if year is None or month is None:
        return None
    made = date(year, month, 1)
    return None if today is not None and made > today else made


class DeliveryScope:
    """The Deal Type rule (uc03_p2_journey_classification) for a delivery dump row.

    * A Team Lead's Deal Type on the row's Journey (MR, Lease, Bulk or an override) stands.
    * The dealership's sheet prints a booking date (Utkal): that booking date and the VIN
      decide -- it is the DMS's booking date, where Verigence may hold only the day the
      booking papers were uploaded (product owner 2026-11-19: "Delivery file has booking date,
      and you still marked the transactions whose booking date are earlier to 1st sep 2026 as
      in-scope"). A printed booking date after the delivery is not one.
    * Otherwise the Journey in Verigence: its own Deal Type ("if it exist in the verigence"),
      or, not settled yet, the rule with its booking date and the dump's chassis.
    * Not in Verigence: the VIN alone ("if not then VIN").
    * No readable chassis: pending."""

    def __init__(self, connection: Connection, tenant_id: str, dealer_id: Any) -> None:
        self.today = _today(connection, tenant_id)
        self.journeys = {
            str(r["journey_id"]): dict(r) for r in connection.execute(
                text("""
                    SELECT c.journey_id, c.deal_type, c.deal_type_basis, c.tl_deal_type, c.tl_reason, c.vin_used
                    FROM auditcore.journey_classifications c
                    JOIN auditcore.journeys j ON j.tenant_id = c.tenant_id AND j.journey_id = c.journey_id
                    WHERE c.tenant_id = :t AND j.dealer_id = CAST(:d AS uuid)
                """),
                {"t": tenant_id, "d": str(dealer_id)},
            ).mappings()}

    def decide(self, row: dict[str, Any], journey_id: str | None, journey: dict[str, Any] | None
               ) -> tuple[str | None, str | None]:
        from audit_core.uc03_p2_journey_classification import LABELS, decide_deal_type

        known = self.journeys.get(journey_id or "")
        if known and known["tl_deal_type"]:
            label = LABELS.get(known["tl_deal_type"], known["tl_deal_type"])
            return known["tl_deal_type"], f"Set by the Team Lead in Verigence ({label}): {known['tl_reason'] or ''}".strip()
        delivered = row.get("event_date")
        printed = row.get("booking_date")
        if printed is not None and delivered is not None and printed > delivered:
            printed = None
        # The sheet's chassis; where it cannot be read (T1, 7653946740), the Journey's VIN.
        vin, made = None, None
        for candidate in (row.get("chassis"), (known or {}).get("vin_used")):
            value = re.sub(r"[^A-Z0-9]", "", str(candidate or "").upper()) or None
            if value and (month := chassis_manufacture_month(value, today=self.today)) is not None:
                vin, made = value, month
                break
            vin = vin or value
        if printed is None and known and known["deal_type"]:
            deal_type = known["deal_type"]
            return deal_type, f"As in Verigence ({LABELS.get(deal_type, deal_type)}): {known['deal_type_basis'] or ''}".strip()
        booked = printed if printed is not None else (journey.get("bookingDate") if journey is not None else None)
        decided = decide_deal_type(booking_date=booked, vin=vin, manufacture_month=made,
                                   reference_date=delivered if made is not None else None,
                                   reference_kind="delivery")
        basis = decided["deal_type_basis"] or ""
        if printed is not None:
            basis = "Booking date as on the delivery sheet. " + basis
        elif journey is None:
            basis = "Not in Verigence: on the VIN alone. " + basis.replace("No booking date yet. ", "").replace(
                "No booking date yet; ", "")
        return decided["deal_type"], basis or None


def match_lock_key(tenant_id: str, dump_id: Any) -> str:
    return f"dms-match:{tenant_id}:{dump_id}"


# --------------------------------------------------------------------------- sure matches

# Product owner 2026-11-21: "if OTF matches then ... if verigence has some discrepancy ... if it
# is for date can you update those date fields as per the DMS provided record ... and close the
# corresponding manual tasks ... dont update mobile number ... if you find a difference in the
# model ... make a list of the cases and provide it to the person who uploaded". The name is left
# as it is (he chose to ignore name differences); a hand correction gives way to the DMS date,
# the earlier value kept in the change log; the delivery dump does the same on the chassis.
DATE_FIELDS = {BOOKING: ("booking_date", ("booking_form", "booking_docket")),
               DELIVERY: ("delivery_date", ("gate_pass", "customer_ledger"))}


def sure_match(kind: str, row: dict[str, Any], basis: str | None, journey: dict[str, Any] | None) -> bool:
    """A match that names one booking on its own: the booking dump's B-number / OTF with its series
    as the Journey's booking form reads it, the delivery dump's chassis. Not the OTF's running
    number alone, not a mobile, not a name."""
    if journey is None:
        return False
    if kind == DELIVERY:
        return basis == "CHASSIS"
    return basis == "BOOKING_NUMBER" and bool(
        strong_booking_keys(row.get("booking_number"), row.get("dms_booking_number")) & set(journey.get("refs") or ()))


_DATE_COPIES_SQL = """
    SELECT DISTINCT ON (f.journey_id, f.di_document_id)
           CAST(f.journey_id AS text) AS journey_id, CAST(f.di_document_id AS text) AS document_id,
           COALESCE(e.document_type_key, f.source_document_type_key) AS doc,
           f.source_canonical_field_id, f.source_fact_version, f.effective_value #>> '{}' AS value
    FROM auditcore.journey_document_extracted_fields f
    JOIN auditcore.evidence e
      ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id
     AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE'
    -- The Journeys are named as ids, not as text (3 Dec 2026): compared as text the index on the
    -- Journey could not be used, and each dump read 1.3 GB of the Project's values to find the
    -- dates of the few hundred Journeys it matched.
    WHERE f.tenant_id = :t AND f.journey_id = ANY(CAST(:js AS uuid[])) AND f.field_key = :fk
      AND COALESCE(e.document_type_key, f.source_document_type_key) = ANY(:docs)
      AND f.source_canonical_field_id IS NOT NULL AND f.source_fact_version IS NOT NULL
    ORDER BY f.journey_id, f.di_document_id, f.source_fact_version DESC NULLS LAST, f.updated_at_utc DESC
"""


# The Journeys a newer dump of the same kind also gives a date for, on a sure match: that dump's
# date stands, and an older dump's is not written over it. Two dumps a day apart once gave the
# same Journeys different delivery dates, and every re-match wrote one date and then the other --
# each time asking for the Journeys' checks again, which the second write then ran into.
_NEWER_DUMP_DATE_SQL = """
    SELECT DISTINCT CAST(r.journey_id AS text) AS journey_id
    FROM auditcore.p2_dms_dump_rows r
    JOIN auditcore.p2_dms_dumps u ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id
    WHERE r.tenant_id = :t AND u.status = 'ACTIVE' AND u.dump_kind = :k AND u.dump_id <> CAST(:id AS uuid)
      AND (u.business_date > :bd OR (u.business_date = :bd AND u.uploaded_at_utc > :ua))
      AND r.outcome = 'MATCHED' AND r.match_basis = :basis AND r.event_date IS NOT NULL
      -- Compared as text on purpose (3 Dec 2026): this read is best made from the newer dumps'
      -- own rows. Named as ids it went to every dump row of each Journey instead and, measured
      -- on the live database that day, touched 56 MB a call against 31 MB this way.
      AND CAST(r.journey_id AS text) = ANY(:js)
"""


def _dated_by_newer_dump(connection: Connection, tenant_id: str, dump: dict[str, Any],
                         journeys: list[str], *, any_basis: bool = False) -> set[str]:
    if not journeys or not dump.get("dump_id") or not dump.get("business_date"):
        return set()
    basis = "CHASSIS" if dump["dump_kind"] == DELIVERY else "BOOKING_NUMBER"
    sql = _NEWER_DUMP_DATE_SQL.replace("AND r.match_basis = :basis", "") if any_basis else _NEWER_DUMP_DATE_SQL
    return {r[0] for r in connection.execute(text(sql), {
        "t": tenant_id, "k": dump["dump_kind"], "id": str(dump["dump_id"]), "bd": dump["business_date"],
        "ua": dump.get("uploaded_at_utc"), "basis": basis, "js": journeys})}


# --------------------------------------------------------------------------- a digit off

# Product owner 2026-11-24: "once we find the date of booking or OTF number is mismatching by a
# digit, pls correct in verigence as well, and close the manual task if any for these attributes".
# On a booking match of two things agreeing (not the OTF itself: that has its own path, the
# sure match above and uc03_p2_dms_field_sync), the booking form's OTF a digit or two off the
# DMS's, and its booking date one digit off, are corrected through the field correction path.
# The correction marks the field reviewed, so the manual verification task on it settles
# (uc03_p2_task_producer: it closes once no field of the document is left unreviewed).
OTF_MISREAD_CHARACTERS = NEAR_DIGITS  # 2: "OTF2705372" read for OTF27C053725


def _bare_booking_number(value: Any) -> str:
    raw = _alnum(value)
    raw = re.sub(r"^(OTFNO|OTF|BOOKINGNO|BKNO)", "", raw)
    return raw[1:] if re.fullmatch(r"B\d{5,}", raw) else raw


def otf_digit_target(read: Any, row: dict[str, Any], dms_numbers: set[str]) -> str | None:
    """The DMS number (the B-number or the full OTF) when the read one is a digit or two off
    it -- and is not a booking the DMS holds (``dms_numbers``: every OTF and B-number of the
    dump, cancelled ones included): two bookings' OTFs are often one digit apart (OTF27C054286 /
    OTF27C054289)."""
    mine = _bare_booking_number(read)
    if len(mine) < 6 or mine in dms_numbers or is_enquiry_number(read):
        return None
    for dms in (row.get("dms_booking_number"), row.get("booking_number")):
        theirs = _bare_booking_number(dms)
        if len(theirs) >= 6 and 0 < _edits(mine, theirs) <= OTF_MISREAD_CHARACTERS:
            return str(dms).strip()
    return None


def one_digit_off(a: date, b: date) -> bool:
    """The same date with one digit of its month or year misread (2024-11-03 for 2026-11-03,
    10-10 for 10-11). Not a day one digit off: on the live dumps 82 of 112 such were the DMS
    entry made a day or a few after the booking form (18 Nov on the form, 19 Nov in the DMS) --
    a real gap, left as the form says until the product owner decides (2026-11-25)."""
    x, y = a.strftime("%d%m%Y"), b.strftime("%d%m%Y")
    differ = [i for i, (p, q) in enumerate(zip(x, y, strict=True)) if p != q]
    return len(differ) == 1 and differ[0] >= 2


def plan_digit_fixes(connection: Connection, tenant_id: str, dump: dict[str, Any],
                     matched: list[tuple[dict[str, Any], str]], updates: dict[int, dict[str, Any]],
                     planned: list[dict[str, Any]], dms_numbers: set[str]
                     ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(date fixes, field fixes) for booking rows matched on two things agreeing: the booking
    form's booking date one digit off the DMS's, its OTF a digit or two off. Reads only. A
    Journey a newer booking dump also matched is left to that dump; a value another path
    already corrects is left to it."""
    from audit_core.uc03_p2_dates import parse_extracted_date, programme_today
    from audit_core.uc03_p2_dms_field_sync import _COPIES_SQL, BOOKING_DOCS

    if dump["dump_kind"] != BOOKING or not matched:
        return [], []
    newer = _dated_by_newer_dump(connection, tenant_id, dump, sorted({jid for _, jid in matched}), any_basis=True)
    journeys = sorted({jid for _, jid in matched} - newer)
    if not journeys:
        return [], []
    done = {(f["journeyId"], f["documentId"], f["fieldKey"]) for f in planned}
    copies: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in connection.execute(text(_COPIES_SQL), {
            "t": tenant_id, "js": journeys, "fks": ["booking_date", "booking_reference_number"],
            "docs": list(BOOKING_DOCS)}).mappings():
        copies[(r["journey_id"], r["field_key"])].append(dict(r))
    date_fixes: list[dict[str, Any]] = []
    field_fixes: list[dict[str, Any]] = []
    for row, jid in matched:
        if jid in newer:
            continue
        u = updates[row["row_no"]]

        def fix(copy: dict[str, Any], new: str, row: dict[str, Any] = row, jid: str = jid) -> dict[str, Any]:
            return {"journeyId": jid, "documentId": copy["document_id"], "documentType": copy["doc"],
                    "canonicalFieldId": copy["source_canonical_field_id"],
                    "sourceFactVersion": copy["source_fact_version"], "fieldKey": copy["field_key"],
                    "was": copy["value"], "dms": new, "rowNo": row["row_no"]}

        day = row.get("event_date")
        if isinstance(day, date) and day <= programme_today():
            wrong = [c for c in copies.get((jid, "booking_date"), [])
                     if (jid, c["document_id"], "booking_date") not in done
                     and (read := parse_extracted_date(c["value"])) is not None and read != day and one_digit_off(read, day)]
            if wrong:
                u["ds"] = {**(u["ds"] or {}), "status": "TO_APPLY", "field": "booking_date", "dms": day.isoformat(),
                           "was": sorted({str(c["value"]) for c in wrong}), "digitOff": True}
                date_fixes += [{**fix(c, day.isoformat()), "dms": day.isoformat()} for c in wrong]
        for c in copies.get((jid, "booking_reference_number"), []):
            if (jid, c["document_id"], "booking_reference_number") in done:
                continue
            if (new := otf_digit_target(c["value"], row, dms_numbers)) is None:
                continue
            field_fixes.append(fix(c, new))
            u["ds"] = {**(u["ds"] or {}), "fields": [*((u["ds"] or {}).get("fields") or []),
                                                    {"field": "booking_reference_number", "was": c["value"], "dms": new,
                                                     "status": "TO_APPLY", "digitOff": True}]}
    return date_fixes, field_fixes


def _sure_match_sync(connection: Connection, tenant_id: str, kind: str,
                     sure: list[tuple[dict[str, Any], str, dict[str, Any]]],
                     updates: dict[int, dict[str, Any]],
                     dump: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """On each sure match: the model compared (listed when it differs) and the date the DMS gives
    set against the papers' -- the corrections to make. Reads only. A date a newer dump of the
    same kind also gives for the Journey is left to that dump."""
    from audit_core.uc03_p2_dates import parse_extracted_date, programme_today

    if not sure:
        return []
    field_key, documents = DATE_FIELDS[kind]
    newer = _dated_by_newer_dump(connection, tenant_id, dump or {}, sorted({jid for _, jid, _ in sure}))
    copies: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in connection.execute(text(_DATE_COPIES_SQL), {
            "t": tenant_id, "js": sorted({jid for _, jid, _ in sure}), "fk": field_key, "docs": list(documents)}
            ).mappings():
        copies[r["journey_id"]].append(dict(r))
    fixes: list[dict[str, Any]] = []
    for row, jid, journey in sure:
        u = updates[row["row_no"]]
        u["jm"] = journey.get("model")
        u["md"] = not same_model(row.get("model"), journey.get("model"))
        day = row.get("event_date")
        if not isinstance(day, date) or day > programme_today():
            continue
        if jid in newer:
            u["ds"] = {"status": "NEWER_DUMP", "field": field_key, "dms": day.isoformat()}
            continue
        own = copies.get(jid, [])
        # The delivery date: the gate pass's; the NDC's only when no gate pass is on file.
        if kind == DELIVERY and any(c["doc"] == "gate_pass" for c in own):
            own = [c for c in own if c["doc"] == "gate_pass"]
        if not own:
            u["ds"] = {"status": "NO_DOCUMENT", "field": field_key, "dms": day.isoformat()}
            continue
        wrong = [c for c in own if parse_extracted_date(c["value"]) != day]
        if not wrong:
            continue
        u["ds"] = {"status": "TO_APPLY", "field": field_key, "dms": day.isoformat(),
                   "was": sorted({str(c["value"]) for c in wrong})}
        fixes += [{"journeyId": jid, "documentId": c["document_id"], "documentType": c["doc"],
                   "canonicalFieldId": c["source_canonical_field_id"], "sourceFactVersion": c["source_fact_version"],
                   "fieldKey": field_key, "was": c["value"], "dms": day.isoformat(), "rowNo": row["row_no"]}
                  for c in wrong]
    return fixes


def apply_date_fixes(connection: Connection, *, tenant_id: str, plan: DumpPlan) -> int:
    """The planned DMS dates written through the field correction path (logged DMS_SYNC, the
    uploader named), the Journeys' facts noted as changed so their checks and tasks settle.
    Each row's date_sync says what happened."""
    from fastapi import HTTPException

    from audit_core.uc03_p2_documents import apply_p2_field_correction
    from audit_core.uc03_p2_runtime import note_facts_changed

    dump, rows = plan.dump, {u["n"]: u for u in plan.updates}
    word = "booking" if dump["dump_kind"] == BOOKING else "delivery"
    remarks = (f"As per the DMS {word} dump of {dump['business_date']:%d %b %Y} ({dump['file_name']}), "
               f"uploaded by {dump['uploaded_by_name'] or dump['uploaded_by']}")
    applied, changed = 0, set()
    for fix in plan.date_fixes:
        u = rows[fix["rowNo"]]
        try:
            with connection.begin_nested():
                apply_p2_field_correction(
                    connection, tenant_id=tenant_id, journey_id=UUID(fix["journeyId"]),
                    document_id=UUID(fix["documentId"]), field_key=fix["fieldKey"],
                    canonical_field_id=fix["canonicalFieldId"], source_fact_version=int(fix["sourceFactVersion"]),
                    new_value=fix["dms"], actor_id=str(dump["uploaded_by"]), actor_role_code="DMS_SYNC",
                    remarks=f"{remarks}, row {fix['rowNo']}", change_reason="DMS_SYNC")
        except HTTPException as error:
            u["ds"] = {**(u["ds"] or {}), "status": "NOT_APPLIED", "reason": str(error.detail)[:300]}
            continue
        except Exception as error:  # noqa: BLE001 -- one Journey's date must not fail the upload
            logger.warning("dms_date_sync_failed", journey_id=fix["journeyId"], error=str(error)[:300])
            u["ds"] = {**(u["ds"] or {}), "status": "NOT_APPLIED", "reason": type(error).__name__}
            continue
        applied += 1
        changed.add(fix["journeyId"])
        u["ds"] = {**(u["ds"] or {}), "status": "APPLIED"}
    for jid in sorted(changed):
        note_facts_changed(connection, tenant_id=tenant_id, journey_id=UUID(jid), reason="DMS_DATE_SYNC")
    return applied


@dataclass
class DumpPlan:
    """What matching a dump would store: one update per row, the Journeys synced, the counts."""
    dump: dict[str, Any]
    updates: list[dict[str, Any]]
    synced: list[str]
    counts: dict[str, int]
    # The dates the DMS gives that the Journeys' papers do not (sure matches only).
    date_fixes: list[dict[str, Any]] = field(default_factory=list)
    # The other values the DMS corrects (uc03_p2_dms_field_sync, trusted matches only).
    field_fixes: list[dict[str, Any]] = field(default_factory=list)


def plan_dump(connection: Connection, *, tenant_id: str, dump_id: UUID,
              index: JourneyIndex | None = None) -> DumpPlan:
    """Match every row of one dump with Verigence as it is now, reading only: the outcome each
    row would get. match_dump stores it; tools/dms_replay.py compares it across code versions
    on the live dumps before a change is merged (product owner 2026-11-21).

    ``index``: the dealership's Journeys as build_index gives them, when the caller has just
    read them for another dump of the same dealership in this transaction. It is only read
    here, never changed. Without it the dealership is read (every Journey and every value on
    its papers: about 2.8 GB of pages on the live database, 3 Dec 2026)."""
    dump = connection.execute(
        text("SELECT dump_id, dump_kind, dealer_id, period_month, business_date, file_name, uploaded_by, "
             "uploaded_by_name, uploaded_at_utc FROM auditcore.p2_dms_dumps WHERE tenant_id = :t AND dump_id = :id"),
        {"t": tenant_id, "id": str(dump_id)},
    ).mappings().one()
    # Matching is Python work between statements of one transaction: past the pool's 60 s
    # idle-in-transaction limit Postgres ends the session and the upload fails (2026-11-20,
    # Utkal's booking dump). This transaction alone may wait longer (dependencies.py).
    connection.execute(text("SET LOCAL idle_in_transaction_session_timeout = '5min'"))
    first, last = dump_window(dump["period_month"], dump["business_date"])
    kind, dealer_id = dump["dump_kind"], dump["dealer_id"]
    if index is None:
        index = build_index(connection, tenant_id=tenant_id, dealer_id=dealer_id)
    # The dealership's DMS location names (p2_dms_outlet_map, 2026-11-16), else the outlet names.
    from audit_core.uc03_p2_dms_outlet_report import outlet_map, resolve_outlet

    outlets = outlet_map(connection, tenant_id, str(dealer_id))
    rows = connection.execute(
        text("SELECT * FROM auditcore.p2_dms_dump_rows WHERE tenant_id = :t AND dump_id = :id ORDER BY row_no"),
        {"t": tenant_id, "id": str(dump_id)},
    ).mappings().all()
    counts = {MATCHED: 0, NOT_IN_TOOL: 0, MISSING: 0, CANCELLED: 0}
    updates, synced = [], []
    scope = DeliveryScope(connection, tenant_id, dealer_id) if kind == DELIVERY else None
    # One Journey per row (2026-11-19: one Journey was counted for seven OTFs of one customer):
    # the rows claim Journeys surest match first -- the matching basis, then the customer's name
    # agreeing, then a booking not cancelled. A later line with the same chassis / OTF as an
    # earlier one is a DUPLICATE of it.
    compared, first_choice = [], {}
    for row in rows:
        if row_out_of_scope(dict(row)) is None and not (row["event_date"] is not None
                                                         and not first <= row["event_date"] <= last):
            jid0, basis0 = match_row(index, kind, dict(row))
            agrees0 = bool(jid0) and bool(row["customer_name"]) and any(
                same_person(row["customer_name"], n) for n in index.journeys[jid0]["names"])
            # Of two rows wanting one Journey on the same footing, the one booked nearest the
            # Journey's own date claims it, a cancelled one included (2026-11-24: a 19 Nov
            # rebooking took the Journey of the customer's cancelled 14 Nov booking).
            gap0 = days_apart(index, jid0, row["event_date"]) if jid0 and kind == BOOKING else None
            first_choice[row["row_no"]] = (_BASIS_RANK.get(basis0 or "", 9), not agrees0,
                                           gap0 if gap0 is not None else 10_000,
                                           "CANCEL" in str(row.get("stage") or "").upper(), row["row_no"])
            compared.append(row["row_no"])
    order = {n: i for i, n in enumerate(sorted(compared, key=lambda n: first_choice[n]))}
    rows = sorted(rows, key=lambda r: order.get(r["row_no"], -1))
    taken: set[str] = set()
    seen_lines: dict[str, int] = {}
    sure: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
    trusted_rows: list[tuple[dict[str, Any], str]] = []
    two_things: list[tuple[dict[str, Any], str]] = []  # booking matches not on the OTF itself
    for row in rows:
        if (model := row_out_of_scope(dict(row))) is not None:
            updates.append({"t": tenant_id, "id": str(dump_id), "n": row["row_no"], "j": None, "b": model,
                            "o": EXCLUDED, "ol": resolve_outlet(row["outlet_label"], outlets), "dt": None, "dtb": None,
                            "jc": None, "na": None})
            continue
        if row["event_date"] is not None and not first <= row["event_date"] <= last:
            updates.append({"t": tenant_id, "id": str(dump_id), "n": row["row_no"], "j": None, "b": None,
                            "o": OUT_OF_PERIOD, "ol": resolve_outlet(row["outlet_label"], outlets),
                            "dt": None, "dtb": None, "jc": None, "na": None})
            continue
        if (line := _line_key(kind, dict(row))) is not None and line in seen_lines:
            updates.append({"t": tenant_id, "id": str(dump_id), "n": row["row_no"], "j": None,
                            "b": f"ROW {seen_lines[line]}", "o": DUPLICATE,
                            "ol": resolve_outlet(row["outlet_label"], outlets), "dt": None, "dtb": None, "jc": None,
                            "na": None})
            continue
        if line is not None:
            seen_lines[line] = row["row_no"]
        jid, basis = match_row(index, kind, dict(row), taken)
        if jid:
            taken.add(jid)
        journey = index.journeys.get(jid) if jid else None
        outcome = outcome_of(kind, dict(row), journey)
        counts[outcome] += 1
        outlet_id = (str(journey["outletId"]) if journey and journey["outletId"]
                     else resolve_outlet(row["outlet_label"], outlets))
        deal_type, deal_basis = (scope.decide(dict(row), jid, journey) if scope is not None and outcome != CANCELLED
                                 else (None, None))
        # The customer the dump names is the Journey's? A match on the chassis, booking number or
        # mobile where it is not is listed for review (2026-11-19).
        name = row["customer_name"]
        agrees = (any(same_person(name, n) for n in journey["names"]) if journey is not None and name and journey["names"]
                  else None)
        updates.append({"t": tenant_id, "id": str(dump_id), "n": row["row_no"], "j": jid, "b": basis, "o": outcome,
                        "ol": outlet_id, "dt": deal_type, "dtb": deal_basis,
                        "jc": (journey or {}).get("customer"), "na": agrees})
        if jid and outcome != CANCELLED:
            synced.append(jid)
            if sure_match(kind, dict(row), basis, journey):
                sure.append((dict(row), jid, journey))
            elif kind == BOOKING:
                two_things.append((dict(row), jid))
            if trusted_for_fields(kind, dict(row), journey):
                trusted_rows.append((dict(row), jid))
    for u in updates:
        u.setdefault("jm", None)
        u.setdefault("md", None)
        u.setdefault("ds", None)
    by_row = {u["n"]: u for u in updates}
    date_fixes = _sure_match_sync(connection, tenant_id, kind, sure, by_row, dict(dump))
    # The other fields the DMS corrects, on a match the product owner trusts (2026-11-23).
    newer = _dated_by_newer_dump(connection, tenant_id, dict(dump), sorted({jid for _, jid in trusted_rows}))
    field_fixes = plan_field_fixes(connection, tenant_id, kind, trusted_rows, by_row, newer)
    # The booking date one digit off, the OTF a digit or two off (2026-11-24). The other DMS
    # numbers of the dump, cancelled bookings included: a Journey's OTF that is one of them is
    # another booking, never corrected into this one.
    # (A row's own number is never "a digit off" itself, so the dump's every number will do.)
    numbers = {k for r in rows for k in (_bare_booking_number(r["dms_booking_number"]),
                                         _bare_booking_number(r["booking_number"])) if len(k) >= 6}
    digit_dates, digit_fields = plan_digit_fixes(connection, tenant_id, dict(dump), two_things, by_row,
                                                 date_fixes + field_fixes, numbers)
    return DumpPlan(dict(dump), updates, synced, counts, date_fixes + digit_dates, field_fixes + digit_fields)


def match_dump(connection: Connection, *, tenant_id: str, dump_id: UUID) -> dict[str, int]:
    """Match (again) every row of one dump, store the outcome and mark the Journeys found.
    A row dated outside dump_window is OUT_OF_PERIOD: kept, not compared, not counted.
    One match at a time per dump, whoever asks (upload, Match again, Refresh from Verigence,
    report generation or export, DMS_REMATCH): the others wait for it."""
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                       {"k": match_lock_key(tenant_id, dump_id)})
    plan = plan_dump(connection, tenant_id=tenant_id, dump_id=dump_id)
    kind, updates, synced, counts = plan.dump["dump_kind"], plan.updates, plan.synced, plan.counts
    apply_date_fixes(connection, tenant_id=tenant_id, plan=plan)
    apply_field_fixes(connection, tenant_id=tenant_id, dump=plan.dump, fixes=plan.field_fixes,
                      updates={u["n"]: u for u in updates})
    for u in updates:
        u["ds"] = json.dumps(u["ds"]) if u["ds"] is not None else None
    if updates:
        connection.execute(
            text("""
                UPDATE auditcore.p2_dms_dump_rows SET journey_id = CAST(:j AS uuid), match_basis = :b, outcome = :o,
                       outlet_id = CAST(:ol AS uuid), deal_type = :dt, deal_type_basis = :dtb,
                       journey_customer = :jc, name_agrees = :na,
                       journey_model = :jm, model_differs = :md, date_sync = CAST(:ds AS jsonb)
                WHERE tenant_id = :t AND dump_id = :id AND row_no = :n
            """),
            updates,
        )
    if synced:
        column = "booking" if kind == BOOKING else "delivery"
        connection.execute(
            text(f"""
                INSERT INTO auditcore.p2_journey_dms_sync (tenant_id, journey_id, dms_{column}_synced_at, dms_{column}_dump_id)
                SELECT :t, CAST(j AS uuid), now(), :id FROM unnest(CAST(:js AS text[])) AS j
                ON CONFLICT (tenant_id, journey_id) DO UPDATE
                  SET dms_{column}_synced_at = COALESCE(auditcore.p2_journey_dms_sync.dms_{column}_synced_at, now()),
                      dms_{column}_dump_id = COALESCE(auditcore.p2_journey_dms_sync.dms_{column}_dump_id, EXCLUDED.dms_{column}_dump_id)
            """),
            {"t": tenant_id, "id": str(dump_id), "js": sorted(set(synced))},
        )
    connection.execute(
        text("""
            UPDATE auditcore.p2_dms_dumps SET matched_count = :m, not_in_tool_count = :nt, missing_count = :mi,
                   cancelled_count = :c, matched_at_utc = now()
            WHERE tenant_id = :t AND dump_id = :id
        """),
        {"t": tenant_id, "id": str(dump_id), "m": counts[MATCHED], "nt": counts[NOT_IN_TOOL],
         "mi": counts[MISSING], "c": counts[CANCELLED]},
    )
    # The Journeys found that carry no SKU are queued for the SKU ladder to read this dump
    # (product owner 2026-11-29: "use DMS dump for model discovery").
    from audit_core.uc03_dms_sku_discovery import queue_for_dump

    queue_for_dump(connection, tenant_id=tenant_id, dump_id=dump_id,
                   journey_ids=[str(u["j"]) for u in updates if u.get("j") and u.get("o") in (MATCHED, NOT_IN_TOOL)])
    return counts


# --------------------------------------------------------------------------- endpoints

def _dump_json(r: Any) -> dict[str, Any]:
    return {
        "dumpId": str(r["dump_id"]), "kind": r["dump_kind"], "dealerId": str(r["dealer_id"]),
        "dealerName": r.get("dealer_name"), "businessDate": r["business_date"].isoformat(),
        "periodMonth": r["period_month"].strftime("%Y-%m"), "fileName": r["file_name"], "format": r["file_format"],
        # The rows compared: an out-of-scope model or a day outside the dump's days is not one.
        "status": r["status"],
        "rows": sum(int(r[k] or 0) for k in ("matched_count", "not_in_tool_count", "missing_count", "cancelled_count"))
        if r["matched_at_utc"] else r["row_count"],
        "fileRows": r["row_count"], "matched": r["matched_count"],
        "notInTool": r["not_in_tool_count"], "missing": r["missing_count"], "cancelled": r["cancelled_count"],
        "uploadedBy": r["uploaded_by_name"] or r["uploaded_by"], "uploadedAtUtc": r["uploaded_at_utc"].isoformat(),
        "matchedAtUtc": r["matched_at_utc"].isoformat() if r["matched_at_utc"] else None,
        # Sure matches whose model differs, and dates taken from the DMS (2026-11-21).
        "modelDiffers": int(r.get("model_differs_count") or 0),
        "datesFromDms": int(r.get("dates_from_dms_count") or 0),
        # Rows the dealership is to correct in its sheet (2026-11-24); the list is on the upload's own read.
        "sheetIssues": len(r.get("row_issues") or []),
    }


@router.get("/dms-dumps/setup")
def dms_dump_setup(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    """The upload types, the dealerships the caller covers and whether they may upload."""
    held = _access(connection, tenant_id, principal, client, _READ, READ_ROLES)
    admin = "ADMIN" in held
    return {"types": UPLOAD_TYPES, "dealers": _dealers(connection, tenant_id, principal.subject, admin),
            "canUpload": admin or bool(held & set(UPLOAD_ROLES)), "today": _today(connection, tenant_id).isoformat()}


@router.post("/dms-dumps", status_code=201)
def upload_dms_dump(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
    file: Annotated[UploadFile, File()],
    dealerId: Annotated[UUID, Form()],
    businessDate: Annotated[date | None, Form()] = None,
    kind: Annotated[str | None, Form()] = None,
) -> dict[str, Any]:
    """One dealership's DMS booking or delivery dump (.xlsx). The kind is read from the
    file's columns (``kind`` only checks it); the rows are matched at once."""
    held = _access(connection, tenant_id, principal, client, _UPDATE, UPLOAD_ROLES)
    admin = "ADMIN" in held
    if str(dealerId) not in {d["dealerId"] for d in _dealers(connection, tenant_id, principal.subject, admin)}:
        raise HTTPException(status_code=403, detail="That dealership is not one you cover.")
    data = file.file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(status_code=422, detail="The file is larger than 15 MB.")
    name = (file.filename or "dump.xlsx")[:300]
    if not name.lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(status_code=422, detail="Upload the report as an Excel .xlsx file.")
    parsed = parse_workbook(data)
    if kind and kind.upper() in (BOOKING, DELIVERY) and kind.upper() != parsed.kind:
        raise HTTPException(status_code=422, detail=(
            f"This file is a {parsed.kind.lower()} report, not a {kind.lower()} report."))
    today = _today(connection, tenant_id)
    business_date = businessDate or today
    if business_date > today:
        raise HTTPException(status_code=422, detail="The dump's date cannot be in the future.")
    if business_date < today - timedelta(days=62):
        raise HTTPException(status_code=422, detail="The dump's date is more than two months back.")
    # A row dated after the dump's own date: the sheet is to be corrected (product owner 2026-11-24).
    row_issues = list(parsed.row_issues)
    date_heading = "Booking Date" if parsed.kind == BOOKING else "Delivery Date"
    for row, at in zip(parsed.rows, parsed.sheet_rows or [None] * len(parsed.rows), strict=False):
        if row["event_date"] and row["event_date"] > business_date and len(row_issues) < MAX_ROW_ISSUES:
            row_issues.append({"sheetRow": at, "customer": row.get("customer_name"), "chassis": row.get("chassis"),
                               "field": date_heading, "value": f"{row['event_date']:%d %b %Y}",
                               "issue": f"is after the dump's date {business_date:%d %b %Y}"})
    dated = [r["event_date"] for r in parsed.rows if r["event_date"]]
    # The month the dump is for: its rows' latest date (a dump of 1 Nov may still be October's).
    period = (max(dated) if dated else business_date).replace(day=1)
    dump_id = uuid4()
    connection.execute(
        text("""
            UPDATE auditcore.p2_dms_dumps SET status = 'SUPERSEDED'
            WHERE tenant_id = :t AND dealer_id = :d AND dump_kind = :k AND business_date = :b AND status = 'ACTIVE'
        """),
        {"t": tenant_id, "d": str(dealerId), "k": parsed.kind, "b": business_date},
    )
    connection.execute(
        text("""
            INSERT INTO auditcore.p2_dms_dumps (tenant_id, dump_id, dump_kind, dealer_id, business_date, period_month,
              file_name, file_format, sheet_name, row_count, uploaded_by, uploaded_by_name, row_issues)
            VALUES (:t, :id, :k, :d, :b, :p, :f, :fmt, :s, :n, :by, :byn, CAST(:ri AS jsonb))
        """),
        {"t": tenant_id, "id": str(dump_id), "k": parsed.kind, "d": str(dealerId), "b": business_date, "p": period,
         "f": name, "fmt": parsed.file_format, "s": parsed.sheet_name, "n": len(parsed.rows),
         "by": principal.subject, "byn": _name_of(connection, principal.subject),
         "ri": json.dumps(row_issues, default=str)},
    )
    connection.execute(
        text("""
            INSERT INTO auditcore.p2_dms_dump_rows (tenant_id, dump_id, row_no, dump_kind, dealer_id, outlet_label,
              event_date, booking_date, booking_number, dms_booking_number, customer_name, mobile, chassis,
              invoice_number, registration_number, model, variant, stage, consultant, raw)
            VALUES (:t, :id, :n, :k, :d, :outlet_label, :event_date, :booking_date, :booking_number, :dms_booking_number,
              :customer_name, :mobile, :chassis, :invoice_number, :registration_number, :model, :variant, :stage,
              :consultant, CAST(:raw AS jsonb))
        """),
        [{"t": tenant_id, "id": str(dump_id), "n": n, "k": parsed.kind, "d": str(dealerId),
          **{k: v for k, v in row.items() if k != "raw"}, "raw": json.dumps(row["raw"], default=str)}
         for n, row in enumerate(parsed.rows, start=1)],
    )
    counts = match_dump(connection, tenant_id=tenant_id, dump_id=dump_id)
    # The PCs are told at once to mark what was intimated to them; the report is generated
    # later, from the Reports section (product owner 2026-11-18).
    from audit_core.uc03_p2_dms_intimations import publish_dump_alert

    dealer_name = next(d["dealerName"] for d in _dealers(connection, tenant_id, principal.subject, admin)
                       if d["dealerId"] == str(dealerId))
    publish_dump_alert(connection, tenant_id=tenant_id, dealer_id=str(dealerId), dealer_name=dealer_name,
                       kind=parsed.kind, business_date=business_date)
    publish_model_alert(connection, tenant_id=tenant_id, dump_id=dump_id, uploader=principal.subject,
                        dealer_name=dealer_name, kind=parsed.kind, business_date=business_date)
    logger.info("dms_dump_uploaded", tenant_id=tenant_id, dump_id=str(dump_id), kind=parsed.kind,
                rows=len(parsed.rows), **{k.lower(): v for k, v in counts.items()})
    return _read_dump(connection, tenant_id, dump_id)


def _read_dump(connection: Connection, tenant_id: str, dump_id: UUID) -> dict[str, Any]:
    row = connection.execute(
        text("""
            SELECT u.*, d.dealer_name, (SELECT count(*) FROM auditcore.p2_dms_dump_rows x
                      WHERE x.tenant_id = u.tenant_id AND x.dump_id = u.dump_id AND x.model_differs) AS model_differs_count,
                   (SELECT count(*) FROM auditcore.p2_dms_dump_rows x
                      WHERE x.tenant_id = u.tenant_id AND x.dump_id = u.dump_id
                        AND x.date_sync->>'status' = 'APPLIED') AS dates_from_dms_count
            FROM auditcore.p2_dms_dumps u
            JOIN auditcore.dealers d ON d.tenant_id = u.tenant_id AND d.dealer_id = u.dealer_id
            WHERE u.tenant_id = :t AND u.dump_id = :id
        """),
        {"t": tenant_id, "id": str(dump_id)},
    ).mappings().one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="No such upload.")
    return {**_dump_json(row), "sheetIssueRows": list(row.get("row_issues") or [])}


@router.get("/dms-dumps")
def list_dms_dumps(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
    month: str | None = None,
    dealer_id: UUID | None = None,
) -> dict[str, Any]:
    """The uploads of a month (current by default), newest day first; superseded ones
    are kept and marked."""
    held = _access(connection, tenant_id, principal, client, _READ, READ_ROLES)
    first = _month(month, _today(connection, tenant_id))
    dealer_ids = [d["dealerId"] for d in _dealers(connection, tenant_id, principal.subject, "ADMIN" in held)]
    rows = connection.execute(
        text("""
            SELECT u.*, d.dealer_name, (SELECT count(*) FROM auditcore.p2_dms_dump_rows x
                      WHERE x.tenant_id = u.tenant_id AND x.dump_id = u.dump_id AND x.model_differs) AS model_differs_count,
                   (SELECT count(*) FROM auditcore.p2_dms_dump_rows x
                      WHERE x.tenant_id = u.tenant_id AND x.dump_id = u.dump_id
                        AND x.date_sync->>'status' = 'APPLIED') AS dates_from_dms_count
            FROM auditcore.p2_dms_dumps u
            JOIN auditcore.dealers d ON d.tenant_id = u.tenant_id AND d.dealer_id = u.dealer_id
            WHERE u.tenant_id = :t AND u.business_date >= :f AND u.business_date < :l
              AND CAST(u.dealer_id AS text) = ANY(:ds)
              AND (CAST(:d AS uuid) IS NULL OR u.dealer_id = CAST(:d AS uuid))
            ORDER BY u.business_date DESC, lower(d.dealer_name), u.dump_kind, u.uploaded_at_utc DESC
        """),
        {"t": tenant_id, "f": first, "l": _next_month(first), "ds": dealer_ids,
         "d": str(dealer_id) if dealer_id else None},
    ).mappings().all()
    return {"month": first.strftime("%Y-%m"), "items": [_dump_json(r) for r in rows]}


def _next_month(first: date) -> date:
    return (first.replace(day=28) + timedelta(days=4)).replace(day=1)


_ROW_SQL = """
    SELECT r.*, u.business_date, u.status AS dump_status, d.dealer_name, o.outlet_name,
           j.journey_reference
    FROM auditcore.p2_dms_dump_rows r
    JOIN auditcore.p2_dms_dumps u ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id
    JOIN auditcore.dealers d ON d.tenant_id = r.tenant_id AND d.dealer_id = r.dealer_id
    LEFT JOIN auditcore.dealer_outlets o ON o.tenant_id = r.tenant_id AND o.outlet_id = r.outlet_id
    LEFT JOIN auditcore.journeys j ON j.tenant_id = r.tenant_id AND j.journey_id = r.journey_id
    WHERE r.tenant_id = :t
"""


def _row_json(r: Any) -> dict[str, Any]:
    return {
        "rowNo": r["row_no"], "kind": r["dump_kind"], "outcome": r["outcome"], "matchBasis": r["match_basis"],
        "dealerName": r["dealer_name"], "outletName": r["outlet_name"], "outletLabel": r["outlet_label"],
        "eventDate": r["event_date"].isoformat() if r["event_date"] else None,
        "bookingNumber": r["booking_number"], "otf": r["dms_booking_number"], "customerName": r["customer_name"],
        "mobile": r["mobile"], "chassis": r["chassis"], "invoiceNumber": r["invoice_number"],
        "registrationNumber": r["registration_number"], "model": r["model"], "variant": r["variant"],
        "stage": r["stage"], "consultant": r["consultant"],
        "journeyId": str(r["journey_id"]) if r["journey_id"] else None, "journeyReference": r["journey_reference"],
        "dumpDate": r["business_date"].isoformat(),
        "dealType": r.get("deal_type"), "dealTypeBasis": r.get("deal_type_basis"),
        "journeyModel": r.get("journey_model"), "modelDiffers": r.get("model_differs"),
        "dateSync": r.get("date_sync"),
    }


@router.get("/dms-dumps/{dump_id}")
def read_dms_dump(
    tenant_id: str,
    dump_id: UUID,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
    outcome: Annotated[str | None, Query(pattern="^(MATCHED|NOT_IN_TOOL|MISSING|CANCELLED|NOT_IN_DMS)$")] = None,
) -> dict[str, Any]:
    """One upload and its rows (the not found first); for a delivery dump also the other side,
    the delivery Journeys dated in the days it covers that it does not carry (NOT_IN_DMS)."""
    _access(connection, tenant_id, principal, client, _READ, READ_ROLES)
    dump = _read_dump(connection, tenant_id, dump_id)
    extra = (_not_in_dump(connection, tenant_id, [dump_id])
             if dump["kind"] == DELIVERY and outcome in (None, "NOT_IN_DMS") else [])
    if outcome == "NOT_IN_DMS":
        return {**dump, "items": extra}
    rows = connection.execute(
        text(_ROW_SQL + """
            AND r.dump_id = :id AND (CAST(:o AS text) IS NULL OR r.outcome = CAST(:o AS text))
            AND r.outcome NOT IN ('OUT_OF_PERIOD', 'EXCLUDED', 'DUPLICATE')
            ORDER BY CASE r.outcome WHEN 'MISSING' THEN 0 WHEN 'NOT_IN_TOOL' THEN 1 WHEN 'CANCELLED' THEN 2 ELSE 3 END,
                     r.event_date DESC NULLS LAST, r.row_no
        """),
        {"t": tenant_id, "id": str(dump_id), "o": outcome},
    ).mappings().all()
    return {**dump, "items": [_row_json(r) for r in rows] + extra}


def _not_in_dump(connection: Connection, tenant_id: str, dump_ids: list[Any]) -> list[dict[str, Any]]:
    """The delivery Journeys of the days each delivery dump covers that it does not carry
    (product owner 2026-11-17: a daily dump is compared with Verigence's deliveries from the
    1st of its month to its day only)."""
    from audit_core.uc03_p2_delivery_dates import SOURCE_LABELS, verigence_not_in_dump

    today = _today(connection, tenant_id)
    out = []
    for dump in connection.execute(
        text("""
            SELECT u.dump_id, u.dealer_id, u.period_month, u.business_date, d.dealer_name
            FROM auditcore.p2_dms_dumps u
            JOIN auditcore.dealers d ON d.tenant_id = u.tenant_id AND d.dealer_id = u.dealer_id
            WHERE u.tenant_id = :t AND u.dump_kind = 'DELIVERY' AND CAST(u.dump_id AS text) = ANY(:ids)
        """),
        {"t": tenant_id, "ids": [str(i) for i in dump_ids]},
    ).mappings():
        for row in verigence_not_in_dump(connection, tenant_id=tenant_id, dump=dict(dump), today=today):
            row["dealerName"] = dump["dealer_name"]
            row["datedBy"] = SOURCE_LABELS.get(row["matchBasis"], row["matchBasis"])
            out.append(row)
    return out


@router.post("/dms-dumps/{dump_id}/rematch")
def rematch_dms_dump(
    tenant_id: str,
    dump_id: UUID,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    """Match the rows again (Journeys uploaded since are found)."""
    _access(connection, tenant_id, principal, client, _UPDATE, UPLOAD_ROLES)
    _read_dump(connection, tenant_id, dump_id)
    match_dump(connection, tenant_id=tenant_id, dump_id=dump_id)
    return _read_dump(connection, tenant_id, dump_id)


# --------------------------------------------------------------------------- Excel

_COLUMNS = (
    ("Dump date", "dumpDate"), ("Dealership", "dealerName"), ("Outlet", "outletName"),
    ("Location (as in dump)", "outletLabel"), ("Status", "outcomeLabel"), ("Date", "eventDate"),
    ("Booking number", "bookingNumber"), ("OTF", "otf"), ("Customer", "customerName"), ("Mobile", "mobile"),
    ("Chassis", "chassis"), ("Invoice no.", "invoiceNumber"), ("Regn. no.", "registrationNumber"),
    ("Model", "model"), ("Variant", "variant"), ("DMS stage", "stage"), ("Consultant", "consultant"),
    ("Journey", "journeyReference"), ("Matched on", "matchBasis"),
)
NOT_IN_DMS = "NOT_IN_DMS"
OUTCOME_LABELS = {
    MISSING: "Not in Verigence", NOT_IN_TOOL: "Booking on file, delivery not uploaded",
    MATCHED: "Synced", CANCELLED: "Cancelled in DMS", NOT_IN_DMS: "In Verigence, not in DMS dump",
}


def build_report(connection: Connection, *, tenant_id: str, dealer_ids: list[str], first: date,
                 dump_id: UUID | None = None, day: date | None = None) -> bytes:
    """The variance workbook of the month, one upload, or (``day``) the uploads of one day only
    (product owner 2026-11-18: the download reported every earlier run of the month; each
    daily dump is month to date, so one day's report is the whole picture as of that day)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    dumps = connection.execute(
        text("""
            SELECT u.*, d.dealer_name, (SELECT count(*) FROM auditcore.p2_dms_dump_rows x
                      WHERE x.tenant_id = u.tenant_id AND x.dump_id = u.dump_id AND x.model_differs) AS model_differs_count,
                   (SELECT count(*) FROM auditcore.p2_dms_dump_rows x
                      WHERE x.tenant_id = u.tenant_id AND x.dump_id = u.dump_id
                        AND x.date_sync->>'status' = 'APPLIED') AS dates_from_dms_count
            FROM auditcore.p2_dms_dumps u
            JOIN auditcore.dealers d ON d.tenant_id = u.tenant_id AND d.dealer_id = u.dealer_id
            WHERE u.tenant_id = :t AND u.business_date >= :f AND u.business_date < :l
              AND CAST(u.dealer_id AS text) = ANY(:ds) AND (CAST(:id AS uuid) IS NULL OR u.dump_id = CAST(:id AS uuid))
              AND (CAST(:day AS date) IS NULL OR u.business_date = CAST(:day AS date))
            ORDER BY u.business_date, lower(d.dealer_name), u.dump_kind
        """),
        {"t": tenant_id, "f": first, "l": _next_month(first), "ds": dealer_ids,
         "id": str(dump_id) if dump_id else None, "day": day},
    ).mappings().all()
    active = [str(d["dump_id"]) for d in dumps if d["status"] == "ACTIVE" or dump_id is not None]
    rows = connection.execute(
        text(_ROW_SQL + """
            AND CAST(r.dump_id AS text) = ANY(:ids) AND r.outcome IN ('MISSING', 'NOT_IN_TOOL')
            ORDER BY u.business_date, lower(d.dealer_name), r.event_date NULLS LAST, r.row_no
        """),
        {"t": tenant_id, "ids": active},
    ).mappings().all()
    workbook = Workbook()
    bold, head = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="161616")

    def header(sheet: Any, names: list[str]) -> None:
        sheet.append(names)
        for cell in sheet[1]:
            cell.font, cell.fill = bold, head
        sheet.freeze_panes = "A2"

    items = [_row_json(r) for r in rows]
    # The other side of each delivery dump: Verigence's deliveries of the days it covers
    # that it does not carry (2026-11-17).
    items += _not_in_dump(connection, tenant_id, [d["dump_id"] for d in dumps if str(d["dump_id"]) in active
                                                   and d["dump_kind"] == DELIVERY])
    not_in_dump: dict[tuple[str, str | None], int] = defaultdict(int)
    for item in items:
        if item["outcome"] == NOT_IN_DMS:
            not_in_dump[(item["dumpDate"], item["dealerName"])] += 1
    summary = workbook.active
    summary.title = "Summary"
    header(summary, ["Dump date", "Dealership", "Dump", "File", "Rows", "Synced", "Delivery not uploaded",
                     "Not in Verigence", "Cancelled in DMS", "In Verigence, not in dump", "Uploaded by",
                     "Uploaded at (UTC)", "Status"])
    for d in dumps:
        summary.append([d["business_date"], d["dealer_name"], d["dump_kind"].title(), d["file_name"], d["row_count"],
                        d["matched_count"], d["not_in_tool_count"], d["missing_count"], d["cancelled_count"],
                        not_in_dump.get((d["business_date"].isoformat(), d["dealer_name"]), 0)
                        if d["dump_kind"] == DELIVERY and str(d["dump_id"]) in active else None,
                        d["uploaded_by_name"] or d["uploaded_by"], d["uploaded_at_utc"].replace(tzinfo=None),
                        "Current" if d["status"] == "ACTIVE" else "Replaced"])
    for item in items:
        item["outcomeLabel"] = OUTCOME_LABELS[item["outcome"]]
        if item["outcome"] == NOT_IN_DMS:
            item["matchBasis"] = f"Dated by {item['datedBy'].lower()}"
    for title, kind in (("Booking dump variance", BOOKING), ("Delivery dump variance", DELIVERY)):
        sheet = workbook.create_sheet(title)
        header(sheet, [c for c, _ in _COLUMNS])
        for item in items:
            if item["kind"] == kind:
                sheet.append([item.get(key) for _, key in _COLUMNS])
    # One sheet per day a dump was uploaded (product owner: "with each date wise when the
    # dump was uploaded report should be available").
    for sheet_day in sorted({d["business_date"] for d in dumps if str(d["dump_id"]) in active}):
        sheet = workbook.create_sheet(f"{sheet_day:%d-%b}")
        header(sheet, [c for c, _ in _COLUMNS])
        for item in items:
            if item["dumpDate"] == sheet_day.isoformat():
                sheet.append([item.get(key) for _, key in _COLUMNS])
    for sheet in workbook.worksheets:
        for column in sheet.columns:
            width = max((len(str(c.value)) for c in column if c.value is not None), default=8)
            sheet.column_dimensions[column[0].column_letter].width = min(max(width + 2, 10), 48)
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()


@router.get("/dms-dumps/report/file")
def export_dms_dump_report(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
    month: str | None = None,
    dump_id: UUID | None = None,
    day: date | None = None,
) -> StreamingResponse:
    """Export to Excel: the missing bookings and deliveries of one day's uploads (``day``), one
    upload, or the month -- Summary, Booking dump variance, Delivery dump variance, and a
    sheet per dump day."""
    held = _access(connection, tenant_id, principal, client, _READ, READ_ROLES)
    first = day.replace(day=1) if day else _month(month, _today(connection, tenant_id))
    dealer_ids = [d["dealerId"] for d in _dealers(connection, tenant_id, principal.subject, "ADMIN" in held)]
    if day is not None:
        # Matched again first: Journeys uploaded (or read) since the dump came in are found,
        # so the day's report is as of now, not as of its upload (2026-11-18).
        for dump in connection.execute(
            text("SELECT dump_id FROM auditcore.p2_dms_dumps WHERE tenant_id = :t AND status = 'ACTIVE' "
                 "AND business_date = :d AND CAST(dealer_id AS text) = ANY(:ds)"),
            {"t": tenant_id, "d": day, "ds": dealer_ids},
        ).scalars().all():
            match_dump(connection, tenant_id=tenant_id, dump_id=dump)
    data = build_report(connection, tenant_id=tenant_id, dealer_ids=dealer_ids, first=first, dump_id=dump_id,
                        day=day)
    name = f"DMS-Dump-Variance_{day:%Y-%m-%d}.xlsx" if day else f"DMS-Dump-Variance_{first:%Y-%m}.xlsx"
    return StreamingResponse(io.BytesIO(data), media_type=(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        headers={"Content-Disposition": f'attachment; filename="{name}"'})


# --------------------------------------------------------------------------- model differences

MODEL_ALERT_KIND = "DMS_MODEL_DIFFERS"
_MODEL_COLUMNS = [("Dealership", "dealerName"), ("DMS location", "outletLabel"), ("DMS date", "eventDate"),
                  ("Row", "rowNo"), ("Customer", "customerName"), ("Booking no.", "bookingNumber"), ("OTF", "otf"),
                  ("Chassis", "chassis"), ("Model as per DMS", "model"), ("Variant as per DMS", "variant"),
                  ("Model in Verigence", "journeyModel"), ("Journey", "journeyReference"), ("Matched on", "matchBasis"),
                  ("Consultant (DMS)", "consultant")]


def model_differences(connection: Connection, tenant_id: str, dump_id: UUID) -> list[dict[str, Any]]:
    rows = connection.execute(
        text(_ROW_SQL + " AND r.dump_id = :id AND r.model_differs ORDER BY r.event_date NULLS LAST, r.row_no"),
        {"t": tenant_id, "id": str(dump_id)},
    ).mappings().all()
    items = [_row_json(r) for r in rows]
    for item in items:
        item["journeyModel"] = item["journeyModel"] or "Not identified"
        item["matchBasis"] = {"BOOKING_NUMBER": "Booking no. / OTF", "CHASSIS": "Chassis"}.get(
            item["matchBasis"], item["matchBasis"])
    return items


def publish_model_alert(connection: Connection, *, tenant_id: str, dump_id: UUID, uploader: str,
                        dealer_name: str, kind: str, business_date: date) -> None:
    """The person who uploaded the dump is told how many sure matches name a different model,
    with the list to download (product owner 2026-11-21)."""
    count = connection.execute(
        text("SELECT count(*) FROM auditcore.p2_dms_dump_rows WHERE tenant_id = :t AND dump_id = :id "
             "AND model_differs"), {"t": tenant_id, "id": str(dump_id)}).scalar_one()
    if not count:
        return
    word = "booking" if kind == BOOKING else "delivery"
    payload = {"audienceActorIds": [uploader], "dumpId": str(dump_id), "dumpKind": kind,
               "dealerName": dealer_name, "count": int(count),
               # Data uploads opens the dump under its own section, on its "Model differs" rows
               # (product owner 2026-11-24).
               "link": (f"/p2/data-uploads?{'' if kind == BOOKING else 'type=delivery&'}"
                        f"dumpId={dump_id}&view=model"),
               "download": f"/dms-dumps/{dump_id}/model-differences/file"}
    connection.execute(
        text("""
            INSERT INTO auditcore.p2_tenant_alerts (tenant_id, alert_kind, alert_status, title, body, payload,
              published_at_utc, expires_at_utc)
            VALUES (:t, :k, 'PUBLISHED', :title, :body, CAST(:p AS jsonb), now(), now() + interval '24 hours')
        """),
        {"t": tenant_id, "k": MODEL_ALERT_KIND,
         "title": f"Model differs on {count} {word}{'s' if count != 1 else ''}",
         "body": (f"{dealer_name}'s DMS {word} dump of {business_date:%d %b}: {count} matched on the "
                  f"{'booking number / OTF' if kind == BOOKING else 'chassis'} name a different model in Verigence. "
                  "Download the list from Data uploads."),
         "p": json.dumps(payload)},
    )


@router.get("/dms-dumps/{dump_id}/model-differences/file")
def export_model_differences(
    tenant_id: str,
    dump_id: UUID,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> StreamingResponse:
    """Excel: the sure matches of one upload whose model differs between the DMS and Verigence."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    _access(connection, tenant_id, principal, client, _READ, READ_ROLES)
    dump = _read_dump(connection, tenant_id, dump_id)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Model differs"
    sheet.append([c for c, _ in _MODEL_COLUMNS])
    bold, head = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="161616")
    for cell in sheet[1]:
        cell.font, cell.fill = bold, head
    sheet.freeze_panes = "A2"
    for item in model_differences(connection, tenant_id, dump_id):
        sheet.append([item.get(key) for _, key in _MODEL_COLUMNS])
    for column in sheet.columns:
        width = max((len(str(c.value)) for c in column if c.value is not None), default=8)
        sheet.column_dimensions[column[0].column_letter].width = min(max(width + 2, 10), 40)
    out = io.BytesIO()
    workbook.save(out)
    name = f"Model-differs_{dump['dealerName']}_{dump['kind'].title()}_{dump['businessDate']}.xlsx".replace(" ", "-")
    return StreamingResponse(io.BytesIO(out.getvalue()), media_type=(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        headers={"Content-Disposition": f'attachment; filename="{name}"'})


# --------------------------------------------------------------------------- the tracker's calendar

def dump_calendar(connection: Connection, *, tenant_id: str, dealer_ids: list[str], first: date, today: date
                  ) -> dict[str, Any]:
    """Per dealership and day of the month: the booking and delivery dump on file (with
    its not-found counts), MISSED for a past day with none, DUE today, nothing ahead.
    The dumps are daily (product owner); every day counts, Sunday included."""
    last = _next_month(first) - timedelta(days=1)
    dealers = connection.execute(
        text("SELECT dealer_id, dealer_name FROM auditcore.dealers WHERE tenant_id = :t "
             "AND CAST(dealer_id AS text) = ANY(:ds) ORDER BY lower(dealer_name)"),
        {"t": tenant_id, "ds": dealer_ids},
    ).mappings().all()
    dumps = connection.execute(
        text("""
            SELECT dealer_id, dump_kind, business_date, dump_id, missing_count, not_in_tool_count,
                   COALESCE(matched_count + not_in_tool_count + missing_count + cancelled_count, row_count) AS row_count
            FROM auditcore.p2_dms_dumps
            WHERE tenant_id = :t AND status = 'ACTIVE' AND business_date BETWEEN :f AND :l
              AND CAST(dealer_id AS text) = ANY(:ds)
        """),
        {"t": tenant_id, "f": first, "l": last, "ds": dealer_ids},
    ).mappings().all()
    on_file = {(str(d["dealer_id"]), d["dump_kind"], d["business_date"]): d for d in dumps}
    days = [first + timedelta(days=n) for n in range((last - first).days + 1)]
    out = []
    totals = {"due": 0, "uploaded": 0, "missed": 0}
    for dealer in dealers:
        cells = []
        for day in days:
            cell: dict[str, Any] = {"date": day.isoformat()}
            for kind in (BOOKING, DELIVERY):
                dump = on_file.get((str(dealer["dealer_id"]), kind, day))
                if dump is not None:
                    status = "UPLOADED"
                elif day < today:
                    status = "MISSED"
                elif day == today:
                    status = "DUE"
                else:
                    status = "AHEAD"
                if status in ("UPLOADED", "MISSED"):
                    totals["due"] += 1
                totals["uploaded"] += status == "UPLOADED"
                totals["missed"] += status == "MISSED"
                cell[kind.lower()] = {"status": status,
                                      **({"dumpId": str(dump["dump_id"]), "rows": dump["row_count"],
                                          "missing": dump["missing_count"], "notInTool": dump["not_in_tool_count"]}
                                         if dump is not None else {})}
            cells.append(cell)
        out.append({"dealerId": str(dealer["dealer_id"]), "dealerName": dealer["dealer_name"], "days": cells})
    return {"month": first.strftime("%Y-%m"), "today": today.isoformat(), "totals": totals, "dealers": out}


@router.get("/reports/dms-dump-calendar")
def get_dms_dump_calendar(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
    month: str | None = None,
) -> dict[str, Any]:
    """The DMS dumps' daily status for the Project Tracker, like the gate register
    (product owner 2026-11-13: "this is supposed to come daily. But this is only for TL")."""
    held = _access(connection, tenant_id, principal, client, _READ, TRACKER_ROLES)
    today = _today(connection, tenant_id)
    first = _month(month, today)
    dealer_ids = [d["dealerId"] for d in _dealers(connection, tenant_id, principal.subject, "ADMIN" in held)]
    return dump_calendar(connection, tenant_id=tenant_id, dealer_ids=dealer_ids, first=first, today=today)


__all__ = [
    "booking_keys",
    "build_index",
    "chassis_key",
    "compared_until",
    "detect_kind",
    "dms_dates",
    "dms_delivery_bookings",
    "dump_calendar",
    "journey_ref_keys",
    "match_dump",
    "match_row",
    "mobile_key",
    "outcome_of",
    "outlet_for",
    "parse_date",
    "parse_workbook",
    "router",
]
