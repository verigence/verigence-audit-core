"""Phase 2 Journey 360 read model.

Every section is a small, local Audit Core read: no DI, Rule Engine or
Security call, no rule execution and no source re-resolution at request
time. The summary is cheap enough to serve on every open and carries an ETag
built from the Journey's fact version, newest activity, task and control
changes, so an unchanged Journey is answered with 304. Heavier sections load
only when their tab opens.

The Deal section lays every commercial component and discount out side by
side -- master standard (SKU price list / scheme entitlement), what the
booking offered, what was billed and what the ledger shows -- with the
variance between them, so a reviewer sees where money moved without opening
a single document.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

from audit_core import job_reads
from audit_core.logging_config import release_version
from audit_core.uc03_deal_source_history import active_source_rows
from audit_core.uc03_deal_source_policy import (
    account_statement_is_source_of_truth,
    is_invoice_type,
)
from audit_core.uc03_duplicate_booking_detection import _BASIS_LABEL
from audit_core.uc03_duplicate_receipt_detection import (
    BASIS_LETTERS,
    BASIS_NOT_READ,
    BASIS_REFERENCE,
    ReceiptRecord,
    normalize_bank_reference,
    normalize_receipt_date,
    normalize_receipt_number,
    repeated_receipts,
    repeated_receipts_basis,
)
from audit_core.uc03_invoice_materialization import (
    CUSTOMER_FAMILIES,
    FAMILY_ACCESSORY,
    FAMILY_EXTENDED_WARRANTY,
    FAMILY_RSA,
    FAMILY_VEHICLE,
    UNCLASSIFIED_DISCOUNT,
    VEHICLE_SALE_TYPES,
    classify_discount,
    plausible_from,
    read_invoice,
    select_invoices,
)
from audit_core.uc03_masters_alignment import (
    CONDITIONAL_DISCOUNT_EVIDENCE_DOCUMENT,
    DISCOUNT_ACTUAL_FIELD_TO_BENEFIT_KEY,
    ENTITLEMENT_UNKNOWN_RESULTS,
    canonical_discount_key,
)
from audit_core.uc03_p2_controls import control_statistics
from audit_core.uc03_p2_dates import parse_extracted_date
from audit_core.uc03_p2_registry import get_registry
from audit_core.uc03_p2_stage import (
    delivery_has_started,
    read_booking_stage,
    receipt_split,
)

# The tabs Journey 360 shows. "delivery", "activity" and "timeline" stay
# servable for older clients but are no longer advertised: the Vehicle tab
# carries the delivery, the Audit trail carries every event and duration.
SECTIONS = (
    "deal", "remarks", "invoices", "addons", "documents", "payments", "vehicle", "tradein", "customer",
    "registration", "compliance", "audit",
)

_OPEN_TASK_EXCLUDED = "('VERIFIED_COMPLETE','CANCELLED','FAILED','DEAD_LETTER')"

# Which column a recorded source value belongs in.
_BOOKING_SOURCES = frozenset({"booking_form", "booking_docket", "order_taking_form"})
_LEDGER_SOURCES = frozenset({"customer_ledger"})
_QUOTE_SOURCES = frozenset({"cost_sheet"})
# Everything else reporting a value is a billed/actual source: vehicle and
# accessory invoices, EW/RSA invoices, credit notes, the insurance cover
# (premium) and the RTO challan (road tax / registration).

_CATEGORIES = (
    ("VEHICLE", "Vehicle price"),
    ("REGISTRATION", "Registration & taxes"),
    ("INSURANCE", "Insurance"),
    ("ACCESSORIES", "Accessories"),
    ("PROTECTION", "Warranty & protection plans"),
    ("OTHER", "Other charges"),
)

_COMPONENT_LABELS = {
    "ex_showroom_price": "Ex-showroom price",
    "tcs_amount": "TCS",
    "insurance_amount": "Insurance premium",
    "road_tax_registration": "Road tax + registration",
    "road_tax_amount": "Road tax",
    "registration_charges": "Registration",
    "green_tax_amount": "Green tax",
    "accessories_cost": "Accessories kit",
    "essential_kit_amount": "Essential kit",
    "genuine_accessories_amount": "Genuine accessories",
    "non_genuine_accessories_amount": "Third-party (non-genuine) accessories",
    "additional_warranty_amount": "Extended warranty",
    "extended_warranty_amount": "Extended warranty",
    "rsa_amount": "Road-side assistance",
    "service_package_amount": "Service package",
    "fastag_amount": "FASTag",
    "handling_charges": "Handling charges",
}

_DISCOUNT_LABELS = {
    # The OEM's consumer offer ("CONSUMER OFFER" / "SCHEME DISCOUNT" on the
    # NDCs). Aditya's "CASH DISCOUNT" is the dealer's own, ADDITIONAL_DISCOUNT
    # (independent check 2026-11-04: the old label named both "cash").
    "CASH_DISCOUNT": "Consumer offer / scheme discount",
    "EXCHANGE_BONUS": "Exchange bonus",
    "SCRAPPAGE_BONUS_DEALER": "Scrappage bonus (dealer)",
    "SCRAPPAGE_BONUS_COD": "Scrappage bonus (certificate of deposit)",
    "WELCOME_BONUS": "Loyalty / welcome bonus",
    "CORPORATE_PRIVILEGE": "Corporate discount",
    "ACCESSORIES_KIT": "Free accessories",
    "EXT_WARRANTY_4TH_YR": "Free extended warranty (4th year)",
    "EXT_WARRANTY_4TH_5TH_YR": "Free extended warranty (4th–5th year)",
    "INSURANCE": "Insurance discount",
    "OTHER_SCHEME": "Other scheme",
    "ADDITIONAL_DISCOUNT": "Dealer cash / additional discount",
    "MANAGEMENT_REFERRAL": "Management referral (MR)",
    # 2026-10-20: an invoice discount whose printed description names no
    # scheme stays its own line instead of being read as the consumer offer.
    UNCLASSIFIED_DISCOUNT: "Invoice discount (type not printed)",
    # 2026-11-04: the cost sheet's discount total, beyond the benefits named on billing documents.
    "COST_SHEET_DISCOUNT": "Discount on the cost sheet (type not printed)",
    "STATEMENT_DISCOUNT": "Discount on the NDC (type not printed)",
}


def _stored_label(connection: Connection, *, tenant_id: str, journey_id: UUID, key: str) -> str | None:
    """The Journey's Deal Type or Customer Type as every screen and report shows it
    (uc03_p2_journey_classification, 2026-11-11)."""
    from audit_core.uc03_p2_journey_classification import view

    return view(connection, tenant_id=tenant_id, journey_id=journey_id)[key]


def management_referral(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    """The MR discount as the Team Lead set it: opted out until they opt
    the journey in with an amount and a reason (decision 2026-09-30)."""
    row = connection.execute(
        text(
            """
            SELECT opted, amount, reason, set_by_actor_id, set_by_role, set_at_utc
            FROM auditcore.p2_management_referrals WHERE tenant_id=:t AND journey_id=:j
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().first()
    task = connection.execute(
        text(
            """
            SELECT task_id, task_status, reference FROM auditcore.p2_tasks
            WHERE tenant_id=:t AND journey_id=:j AND task_type='TL_MANAGEMENT_REFERRAL'
              AND task_status NOT IN ('VERIFIED_COMPLETE', 'CANCELLED', 'FAILED', 'DEAD_LETTER')
            ORDER BY created_at_utc DESC LIMIT 1
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().first()
    open_task = None
    if task is not None:
        reference = task["reference"] or {}
        open_task = {"taskId": str(task["task_id"]), "status": task["task_status"],
                     "proposedAmount": reference.get("proposedAmount"), "reason": reference.get("reason")}
    if row is None:
        return {"opted": False, "amount": None, "reason": None, "setBy": None, "setByRole": None, "setAt": None,
                "task": open_task}
    return {"opted": bool(row["opted"]), "amount": _money(row["amount"]), "reason": row["reason"],
            "setBy": row["set_by_actor_id"], "setByRole": row["set_by_role"], "setAt": row["set_at_utc"],
            "task": open_task}


# Booking-form totals: declared by the form, never a component of the deal
# (summing them with the components would double count). Shown on their own.
_DECLARED_TOTAL_KEYS = {
    "total_price": "On-road total (declared)",
    "net_amount": "Net payable (declared)",
    "discount_amount": "Total discount (declared)",
    "bonus_amount": "Total bonus (declared)",
    "booking_amount_paid": "Booking amount paid (declared)",
    "balance_amount": "Balance (declared)",
    # The NDC's received total and the old vehicle's value it deducts
    # (2026-11-02): printed figures, never a charge.
    "received_amount": "Received (declared)",
    "old_vehicle_value": "Exchanged vehicle (declared)",
}
# The booking form's declared total discount as the discount writer records
# it (legacy key "TOTAL"): set apart with the declared totals, never read as
# the consumer discount (2026-10-20: it was summed with its own components).
_DECLARED_DISCOUNT_KEYS = frozenset({"total"})


def _benefit_key(key: str) -> str | None:
    """Canonical discount benefit for a discount-like key, else None."""
    lowered = key.lower()
    if lowered in _DECLARED_TOTAL_KEYS:
        return None
    if lowered in DISCOUNT_ACTUAL_FIELD_TO_BENEFIT_KEY:
        return DISCOUNT_ACTUAL_FIELD_TO_BENEFIT_KEY[lowered]
    if lowered.endswith(("_discount_amount", "_bonus_amount")):
        return "OTHER_SCHEME"
    return None


def _dec(value: Any) -> Decimal | None:
    """A number as a document prints it (\"₹ 61,308.02\") or as the database
    holds it; None when there is no number in it."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    text_value = str(value).replace(",", "").replace("₹", "").replace("Rs.", "").replace("Rs", "").strip()
    if not text_value:
        return None
    try:
        return Decimal(text_value)
    except (ArithmeticError, ValueError):
        return None


def _money(value: Any) -> str | None:
    parsed = _dec(value)
    return None if parsed is None else str(parsed)


def _minus(a: Any, b: Any) -> str | None:
    left, right = _dec(a), _dec(b)
    if left is None or right is None:
        return None
    return str(left - right)


def _plain(row: Any) -> dict[str, Any]:
    return {k: (str(v) if isinstance(v, (UUID, Decimal)) else v) for k, v in dict(row).items()}


def component_category(key: str) -> str:
    k = key.lower()
    if "insurance" in k:
        return "INSURANCE"
    if any(t in k for t in ("registration", "road_tax", "rto", "green_tax", "hsrp")):
        return "REGISTRATION"
    if any(t in k for t in ("accessor", "essential_kit")):
        return "ACCESSORIES"
    if any(t in k for t in ("warranty", "rsa", "service_package", "amc", "shield")):
        return "PROTECTION"
    if any(t in k for t in ("ex_showroom", "tcs", "vehicle_price", "basic_price")):
        return "VEHICLE"
    return "OTHER"


def component_label(key: str) -> str:
    if key in _COMPONENT_LABELS:
        return _COMPONENT_LABELS[key]
    words = key.removesuffix("_amount").replace("_", " ").strip()
    return words[:1].upper() + words[1:]


def discount_label(key: str) -> str:
    return _DISCOUNT_LABELS.get(key) or key.replace("_", " ").capitalize()


_ACRONYMS = {
    "pan": "PAN", "gst": "GST", "gstin": "GSTIN", "vin": "VIN", "rto": "RTO", "dms": "DMS", "ew": "EW",
    "rsa": "RSA", "tcs": "TCS", "hsn": "HSN", "ifsc": "IFSC", "upi": "UPI", "do": "DO", "po": "PO",
    "dob": "Date of birth", "id": "ID", "no": "No.", "kyc": "KYC", "misp": "MISP", "cgst": "CGST",
    "sgst": "SGST", "igst": "IGST", "utr": "UTR", "neft": "NEFT", "rtgs": "RTGS",
}


def field_label(key: str) -> str:
    words = [_ACRONYMS.get(w, w) for w in key.split("_") if w]
    text_ = " ".join(words)
    return text_[:1].upper() + text_[1:]


def _norm_type(value: Any) -> str:
    """"booking_docket", "Booking Docket" and "BOOKING-DOCKET" are one type."""
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


_BOOKING_NORM = frozenset(_norm_type(t) for t in _BOOKING_SOURCES)
_LEDGER_NORM = frozenset(_norm_type(t) for t in _LEDGER_SOURCES)
# For a Project that takes its Deal from the account statement the statement is
# a billed source (no column of its own); this name keeps it out of the
# "ledger" column and labels it for the person reading the Deal.
_STATEMENT_COLUMN_TYPE = "account_statement"
# The customer ledger's postings, as uc03_account_statement records them
# (TALLY_LEDGER_TYPE; not imported: that module imports this one).
TALLY_LEDGER_TYPE = "customer_ledger_tally"
# A Journey of that Project with no NDC (account statement) on file takes the
# billed figures from its cost sheet (product owner 2026-10-28: "depending upon
# which is available cost sheet or NDC you can pick any one"); under this name
# the cost sheet stands in the billed column and says whose figures they are.
_COST_SHEET_STANDIN_TYPE = "cost_sheet_in_place_of_ndc"
# The ERP "Settlement" printout (uc03_account_statement.read_erp_settlement):
# billed for the charges it carries without a GST split; the cost sheet keeps
# standing in for the rest (2026-10-30).
_SETTLEMENT_TYPE = "erp_settlement"
_COLUMN_LABELS = {
    _STATEMENT_COLUMN_TYPE: "NDC (Account Statement)",
    _COST_SHEET_STANDIN_TYPE: "Cost sheet (no NDC on file)",
    _SETTLEMENT_TYPE: "Settlement (ERP printout)",
    TALLY_LEDGER_TYPE: "Customer ledger (Tally)",
}
# The dealer's statement, under any of the names it stands in the billed column.
_STATEMENT_NORM = frozenset(_norm_type(t) for t in (_STATEMENT_COLUMN_TYPE, _COST_SHEET_STANDIN_TYPE, _SETTLEMENT_TYPE))
# The dealer's own books: the statement, and the customer ledger's postings,
# which stand before any invoice (product owner 2026-11-02: NDC, cost sheet,
# customer ledger, then the invoice).
_DEALER_BOOKS_NORM = _STATEMENT_NORM | {_norm_type(TALLY_LEDGER_TYPE)}
# The deal's offer as the dealer wrote it: the NDC (statement form) or, with
# none, the cost sheet standing in for it -- not the ERP settlement printout.
_OFFER_NORM = frozenset(_norm_type(t) for t in (_STATEMENT_COLUMN_TYPE, _COST_SHEET_STANDIN_TYPE))
_QUOTE_NORM = frozenset(_norm_type(t) for t in _QUOTE_SOURCES)


def _document_label(document_type: str | None) -> str:
    if not document_type:
        return "Document"
    if document_type in _COLUMN_LABELS:
        return _COLUMN_LABELS[document_type]
    registry = get_registry()
    template = registry.template_for_di_type(document_type)
    if template.key == "supporting_document":
        # A spelling the registry does not know as a DI type: match it to a
        # template by its normalised key or DI type before giving up.
        wanted = _norm_type(document_type)
        for candidate in registry.documents.values():
            if wanted == _norm_type(candidate.key) or any(wanted == _norm_type(t) for t in candidate.di_types):
                return candidate.display_name
        return document_type.replace("_", " ").capitalize()
    return template.display_name


def journey_etag(connection: Connection, *, tenant_id: str, journey_id: UUID) -> str:
    row = connection.execute(
        text(
            """
            SELECT
              COALESCE((SELECT fact_version FROM auditcore.p2_journey_runtime
                        WHERE tenant_id=:t AND journey_id=:j), 0) AS fact_version,
              COALESCE((SELECT MAX(event_id) FROM auditcore.p2_activity_events
                        WHERE tenant_id=:t AND journey_id=:j), 0) AS last_event,
              COALESCE((SELECT MAX(updated_at_utc)::text FROM auditcore.p2_tasks
                        WHERE tenant_id=:t AND journey_id=:j), '') AS tasks_at,
              COALESCE((SELECT MAX(updated_at_utc)::text FROM auditcore.p2_control_state
                        WHERE tenant_id=:t AND journey_id=:j), '') AS controls_at,
              COALESCE((SELECT MAX(COALESCE(deleted_at_utc, uploaded_at_utc))::text
                        FROM auditcore.delivery_vehicle_photos
                        WHERE tenant_id=:t AND journey_id=:j), '') AS photos_at,
              -- Deal facts can change outside the P2 pipeline (model pick,
              -- loan disbursement, pricing date via existing endpoints).
              COALESCE((SELECT MAX(updated_at_utc)::text FROM auditcore.journey_products
                        WHERE tenant_id=:t AND journey_id=:j), '') AS product_at,
              COALESCE((SELECT MAX(updated_at_utc)::text FROM auditcore.commercial_lines
                        WHERE tenant_id=:t AND journey_id=:j), '') AS lines_at,
              COALESCE((SELECT MAX(updated_at_utc)::text FROM auditcore.discount_applications
                        WHERE tenant_id=:t AND journey_id=:j), '') AS discounts_at,
              COALESCE((SELECT MAX(updated_at_utc)::text FROM auditcore.finance_records
                        WHERE tenant_id=:t AND journey_id=:j), '') AS finance_at,
              COALESCE((SELECT MAX(updated_at_utc)::text FROM auditcore.bookings
                        WHERE tenant_id=:t AND journey_id=:j), '') AS booking_at
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().one()
    # The build is part of the key: a change to how a screen is calculated must reach a
    # Journey whose data has not changed since the last deploy, so a browser holding the
    # earlier answer is told it is stale instead of being answered 304.
    material = ":".join([release_version(), *(str(v) for v in row.values())])
    return '"' + hashlib.sha256(material.encode()).hexdigest()[:24] + '"'


# ── money helpers ────────────────────────────────────────────────────────────
def _payment_reference(row: Any) -> str | None:
    return normalize_bank_reference(row.get("payment_reference"))


def _receipt_records(rows: list[Any]) -> list[ReceiptRecord]:
    return [
        ReceiptRecord(
            document_id=r["payment_id"], stage_code="BOOKING", document_type_key="receipt",
            receipt_number=normalize_receipt_number(r["receipt_number"]), amount=Decimal(str(r["amount"])),
            receipt_date=normalize_receipt_date(r["receipt_date"]), reference=_payment_reference(r),
        )
        for r in rows
    ]


def _duplicate_receipts(rows: list[Any]) -> dict[Any, Any]:
    """payment_id -> the receipt it repeats: the one rule every money total
    uses (uc03_duplicate_receipt_detection.repeated_receipts) -- the same
    receipt number and amount whatever the dates read; the same bank
    reference, amount and date; the same amount and date with the number's
    letters read differently, or with no number read on the copy
    (2026-11-26)."""
    return repeated_receipts(_receipt_records(rows))


def _duplicate_receipts_basis(rows: list[Any]) -> dict[Any, tuple[Any, str]]:
    """``_duplicate_receipts`` with how each copy was recognised."""
    return repeated_receipts_basis(_receipt_records(rows))


def _loan_received(connection: Connection, *, tenant_id: str, journey_id: UUID) -> Decimal:
    """Loan disbursements not linked to a receipt (a disbursement linked to a
    payment row is that receipt: _loan_receipt_ids). A bank loan is paid to
    the dealer against a dealer receipt, so an unlinked disbursement with a
    receipt of the same amount (to the rupee) on an active document is that
    receipt, not more money (2026-10-20)."""
    value = connection.execute(
        text(
            """
            SELECT COALESCE(SUM(f.loan_disbursement_amount), 0) FROM auditcore.finance_records f
            WHERE f.tenant_id=:t AND f.journey_id=:j
              AND f.loan_disbursement_amount IS NOT NULL AND f.loan_disbursement_payment_id IS NULL
              AND NOT EXISTS (
                SELECT 1 FROM auditcore.payments p
                JOIN auditcore.evidence e
                  ON e.tenant_id=p.tenant_id AND e.journey_id=p.journey_id AND e.di_document_id=p.source_di_document_id
                WHERE p.tenant_id=f.tenant_id AND p.journey_id=f.journey_id AND p.status_source='EVIDENCE'
                  AND e.association_status='ACTIVE' AND p.amount > 0
                  AND abs(p.amount - f.loan_disbursement_amount) <= 1
              )
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).scalar_one()
    return Decimal(value or 0)


def _loan_receipt_ids(
    connection: Connection, *, tenant_id: str, journey_id: UUID, duplicate_of: dict[Any, Any],
) -> set[Any]:
    """The receipts that are the loan's own (product owner, 2026-11-02): the
    payment linked as the loan disbursement (finance_records.loan_disbursement_
    payment_id). Each is counted as the loan, never as a customer receipt. A
    link to the second copy of a receipt uploaded twice stands for the copy
    that is counted."""
    linked = connection.execute(
        text(
            """
            SELECT DISTINCT loan_disbursement_payment_id FROM auditcore.finance_records
            WHERE tenant_id=:t AND journey_id=:j AND loan_disbursement_payment_id IS NOT NULL
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).scalars().all()
    return {duplicate_of.get(payment_id, payment_id) for payment_id in linked}


def bank_approval_sanction(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any] | None:
    """The newest Bank Approval Letter's sanctioned amount (a revised sanction
    replaces the first), or None when no letter on file prints one. The
    Delivery Order carries no amount."""
    for doc in _document_facts(connection, tenant_id=tenant_id, journey_id=journey_id,
                               di_types=("bank_approval_letter",)):
        amount = _dec(doc["fields"].get("finance_sanctioned_amount"))
        if amount is None or amount <= 0:
            continue
        # _document_facts lists the newest first.
        return {
            "amount": amount, "documentId": doc["documentId"], "document": _document_label("bank_approval_letter"),
            "financier": doc["fields"].get("financier_name"),
            "date": doc["fields"].get("finance_disbursement_date") or doc["fields"].get("finance_sanction_date"),
            "letterNumber": doc["fields"].get("finance_sanction_letter_number"),
        }
    return None


def delivery_order_loan(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any] | None:
    """The loan the financier's Delivery Order prints -- or its disbursement
    advice or email, which Document Intelligence files as the DO (DI 0069,
    product owner 2026-11-16) -- from the newest DO that prints one; None when
    no DO on file prints a loan amount."""
    for doc in _document_facts(connection, tenant_id=tenant_id, journey_id=journey_id,
                               di_types=("delivery_order_cover",)):
        amount = _dec(doc["fields"].get("loan_amount"))
        if amount is None or amount <= 0:
            continue
        return {
            "amount": amount, "documentId": doc["documentId"], "document": _document_label("delivery_order_cover"),
            "financier": doc["fields"].get("financier_name"),
            "date": doc["fields"].get("disbursement_date") or doc["fields"].get("delivery_date"),
            "reference": doc["fields"].get("disbursement_reference"),
            "source": "Delivery Order (Financier)",
        }
    return None


def lender_loan(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any] | None:
    """The loan as the lender's own paper states it, by a fixed order
    (product owner 2026-11-16, deterministic, never chosen by the reader):
    the Delivery Order (its disbursement advice or email included), else the
    Bank Approval Letter's sanctioned amount."""
    do = delivery_order_loan(connection, tenant_id=tenant_id, journey_id=journey_id)
    if do is not None:
        return do
    letter = bank_approval_sanction(connection, tenant_id=tenant_id, journey_id=journey_id)
    return {**letter, "source": "Bank Approval Letter (sanctioned amount)"} if letter is not None else None


def letter_loan_among_receipts(
    connection: Connection, *, tenant_id: str, journey_id: UUID, receipt_amounts: list[Decimal | None],
) -> Decimal | None:
    """The customer receipt that is the Bank Approval Letter's loan, not yet
    linked as the loan receipt: the sanction, or the disbursement net of the
    lender's charges (within 2% under it). None when there is no letter or no
    such receipt (live 2026-11-03: a Rs 7,01,366 "DISB:" receipt against a
    sanction of Rs 7,10,000)."""
    from audit_core.uc03_ledger_receipts import is_loan_net_of_charges

    letter = lender_loan(connection, tenant_id=tenant_id, journey_id=journey_id)
    if letter is None:
        return None
    return next((Decimal(r) for r in receipt_amounts
                 if r is not None and is_loan_net_of_charges(Decimal(r), letter["amount"])), None)


def loan_without_receipt(
    connection: Connection, *, tenant_id: str, journey_id: UUID, receipt_amounts: list[Decimal] | None = None,
) -> dict[str, Any] | None:
    """The loan amount as the lender's own letter states it, when no dealership
    receipt stands for the loan (product owner, 2026-10-31: some dealerships
    give no receipt for the loan amount). Shown with an asterisk; gone the
    moment a receipt is linked as the loan disbursement.

    The Delivery Order's loan amount (its disbursement advice or email
    included), else the Bank Approval Letter's sanction (lender_loan). None when a finance record already has
    a disbursement (linked to a receipt or entered), a counted receipt is the
    same amount to the rupee, or a receipt names the financier (that receipt
    is the loan)."""
    known = connection.execute(
        text(
            """
            SELECT EXISTS (
              SELECT 1 FROM auditcore.finance_records f
              WHERE f.tenant_id=:t AND f.journey_id=:j
                AND (f.loan_disbursement_payment_id IS NOT NULL OR f.loan_disbursement_amount IS NOT NULL))
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).scalar_one()
    if known:
        return None
    # The DO (its advice or email) before the letter: a fixed order (2026-11-16).
    letter = lender_loan(connection, tenant_id=tenant_id, journey_id=journey_id)
    if letter is None:
        return None
    # A counted receipt of the loan amount, or of the disbursement net of the
    # lender's charges (within 2% under the sanction), is the loan's receipt
    # (live 2026-11-03: a Rs 7,01,366 "DISB:" receipt against a sanction of
    # Rs 7,10,000; the letter counted the loan a second time).
    from audit_core.uc03_ledger_receipts import is_loan_net_of_charges

    if any(r is not None and is_loan_net_of_charges(r, letter["amount"]) for r in receipt_amounts or []):
        return None
    # A receipt in the financier's name is the loan's receipt even before it
    # is linked (the disbursed amount is usually the sanctioned one less
    # fees), so the letter would count it twice.
    from audit_core.uc03_finance_disbursement_resolution import (
        eligible_loan_disbursement_candidates,
        journey_customer_names,
        names_financier,
    )

    provider = connection.execute(
        text("SELECT provider_name FROM auditcore.finance_records WHERE tenant_id=:t AND journey_id=:j "
             "AND provider_name IS NOT NULL ORDER BY created_at_utc DESC LIMIT 1"),
        {"t": tenant_id, "j": journey_id},
    ).scalar_one_or_none()
    names = [n for n in (letter["financier"], provider) if n]
    candidates = eligible_loan_disbursement_candidates(connection, tenant_id=tenant_id, journey_id=journey_id)
    customers = journey_customer_names(connection, tenant_id=tenant_id, journey_id=journey_id) if names else ()
    if any(names_financier(c, n, customer_names=customers) for c in candidates for n in names):
        return None
    # The customer ledger records the loan credit (the sanction less the
    # lender's charges): that is the money received (live 2026-11-02:
    # Rs 12,50,000 credited against a sanction of Rs 12,57,000).
    from audit_core.uc03_ledger_receipts import ledger_loan_credit

    credited = ledger_loan_credit(connection, tenant_id=tenant_id, journey_id=journey_id, loan=letter["amount"])
    if credited is not None:
        return {**letter, "amount": _money(credited),
                "note": "No dealership receipt for the loan amount; the loan credit the customer ledger records "
                        f"against the loan of Rs {letter['amount']:,.0f} on the {letter['source']}."}
    return {**letter, "amount": _money(letter["amount"]),
            "note": f"No dealership receipt for the loan amount; taken from the {letter['source']}."}


def _paid(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Decimal]:
    """Money actually received: evidenced receipts on ACTIVE documents, the
    same receipt uploaded twice counted once, split as payments() splits it:
    the customer's receipts, and the loan (its linked receipt plus any
    disbursement on the finance record not linked to a receipt)."""
    rows = connection.execute(
        text(
            """
            SELECT p.payment_id, p.amount, p.receipt_number, p.receipt_date, p.payment_reference
            FROM auditcore.payments p
            JOIN auditcore.evidence e
              ON e.tenant_id=p.tenant_id AND e.journey_id=p.journey_id AND e.di_document_id=p.source_di_document_id
            WHERE p.tenant_id=:t AND p.journey_id=:j AND p.amount > 0
              AND p.status_source='EVIDENCE' AND e.association_status='ACTIVE'
            ORDER BY p.receipt_date ASC NULLS LAST, p.created_at_utc ASC, p.payment_id ASC
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().all()
    duplicates = _duplicate_receipts(rows)
    loan_ids = _loan_receipt_ids(connection, tenant_id=tenant_id, journey_id=journey_id, duplicate_of=duplicates)
    counted = [r for r in rows if r["payment_id"] not in duplicates]
    # Payment receipts on file and nothing else (product owner 2026-11-17): a
    # line of the NDC or a posting of the customer ledger with no receipt on
    # file is never money counted here; the receipts the NDC shows and the
    # file lacks are asked for (uc03_ledger_receipts.receipts_against_ndc).
    receipts = sum((Decimal(r["amount"]) for r in counted if r["payment_id"] not in loan_ids), Decimal(0))
    loan_receipts = sum((Decimal(r["amount"]) for r in counted if r["payment_id"] in loan_ids), Decimal(0))
    loan = loan_receipts + _loan_received(connection, tenant_id=tenant_id, journey_id=journey_id)
    customer = [Decimal(r["amount"]) for r in counted if r["payment_id"] not in loan_ids]
    # The same customer money, dated as printed, for the rules that ask what
    # was paid by a day (delivery): the receipts that make up ``receipts``.
    dated = [{"paymentId": str(r["payment_id"]), "amount": Decimal(r["amount"]), "date": r["receipt_date"],
              "receiptNumber": r["receipt_number"]} for r in counted if r["payment_id"] not in loan_ids]
    return {"receipts": receipts, "loan": loan, "total": receipts + loan,
            "customerAmounts": customer, "customerReceipts": dated,
            "countedAmounts": [Decimal(r["amount"]) for r in counted]}


def _loan_counted(connection: Connection, *, tenant_id: str, journey_id: UUID, paid: dict[str, Any],
                  payable: Decimal | None = None, paid_without_loan: Decimal | None = None) -> dict[str, Any]:
    """The loan counted as received, by the Audit Summary's own rule
    (uc03_p2_audit_summary.loan_received): the disbursement on the finance
    record, else the dealer's statement financier row, else the bank letter's
    sanction, else unknown on a financed deal -- so the Deal's balance and the
    Summary's are the same (2026-11-02, Deal defect 5)."""
    from audit_core.uc03_account_statement import statement_loan
    from audit_core.uc03_p2_audit_summary import loan_received

    records = connection.execute(
        text("SELECT loan_disbursement_amount FROM auditcore.finance_records WHERE tenant_id=:t AND journey_id=:j"),
        {"t": tenant_id, "j": journey_id},
    ).scalars().all()
    return loan_received(
        matched=paid["loan"],
        disbursement_known=any(_dec(r) is not None for r in records),
        financed=bool(records),
        stated=statement_loan(connection, tenant_id=tenant_id, journey_id=journey_id),
        receipt_amounts=paid["customerAmounts"],
        letter=loan_without_receipt(connection, tenant_id=tenant_id, journey_id=journey_id,
                                    receipt_amounts=paid["countedAmounts"]),
        loan_among_receipts=letter_loan_among_receipts(connection, tenant_id=tenant_id, journey_id=journey_id,
                                                       receipt_amounts=paid["customerAmounts"]),
        payable=payable, paid_without_loan=paid_without_loan,
    )


# ── summary ──────────────────────────────────────────────────────────────────
def gate_pass_date(connection: Connection, *, tenant_id: str, journey_id: UUID) -> str | None:
    """The delivery date as the gate pass prints it (ISO), or None when no
    gate pass has been read."""
    from audit_core.uc03_p2_dates import parse_extracted_date

    for doc in _document_facts(connection, tenant_id=tenant_id, journey_id=journey_id, di_types=("gate_pass",)):
        parsed = parse_extracted_date(doc["fields"].get("delivery_date"))
        if parsed is not None:
            return parsed.isoformat()
    return None


def summary(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    head = connection.execute(
        text(
            """
            SELECT j.journey_id, j.journey_reference, j.created_at_utc,
                   auditcore.shown_name(NULL, c.display_name) AS customer_name, c.legal_name, c.customer_type_code, c.mobile_last4,
                   d.dealer_name, o.outlet_name, o.city,
                   jp.model_name_snapshot AS model, jp.variant_name_snapshot AS variant,
                   jp.colour_name_snapshot AS colour, jp.selection_status, jp.vehicle_category,
                   sku.sku_code,
                   (SELECT COALESCE(v.vin, v.chassis_number) FROM auditcore.vehicle_records v
                     WHERE v.tenant_id=j.tenant_id AND v.journey_id=j.journey_id
                     ORDER BY v.updated_at_utc DESC LIMIT 1) AS vin,
                   (SELECT r.registration_number FROM auditcore.registration_records r
                     WHERE r.tenant_id=j.tenant_id AND r.journey_id=j.journey_id
                       AND r.registration_number IS NOT NULL
                     ORDER BY r.updated_at_utc DESC LIMIT 1) AS registration_number,
                   (SELECT f.provider_name FROM auditcore.finance_records f
                     WHERE f.tenant_id=j.tenant_id AND f.journey_id=j.journey_id
                     ORDER BY f.updated_at_utc DESC LIMIT 1) AS financier,
                   (SELECT i.insurer_name FROM auditcore.insurance_records i
                     WHERE i.tenant_id=j.tenant_id AND i.journey_id=j.journey_id
                     ORDER BY i.updated_at_utc DESC LIMIT 1) AS insurer,
                   (SELECT dl.actual_delivered_at FROM auditcore.deliveries dl
                     WHERE dl.tenant_id=j.tenant_id AND dl.journey_id=j.journey_id
                     ORDER BY dl.updated_at_utc DESC LIMIT 1) AS delivered_at
            FROM auditcore.journeys j
            JOIN auditcore.customers c ON c.tenant_id=j.tenant_id AND c.customer_id=j.customer_id
            JOIN auditcore.dealers d ON d.tenant_id=j.tenant_id AND d.dealer_id=j.dealer_id
            JOIN auditcore.dealer_outlets o
              ON o.tenant_id=j.tenant_id AND o.dealer_id=j.dealer_id AND o.outlet_id=j.outlet_id
            LEFT JOIN auditcore.journey_products jp
              ON jp.tenant_id=j.tenant_id AND jp.journey_id=j.journey_id
            LEFT JOIN auditcore.product_skus sku ON sku.product_sku_id=jp.product_sku_id
            WHERE j.tenant_id=:t AND j.journey_id=:j
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().one()
    counts = connection.execute(
        text(
            f"""
            SELECT
              (SELECT COUNT(*) FROM auditcore.evidence WHERE tenant_id=:t AND journey_id=:j
                 AND association_status='ACTIVE') AS documents,
              (SELECT COUNT(*) FROM auditcore.delivery_vehicle_photos WHERE tenant_id=:t
                 AND journey_id=:j AND deleted_at_utc IS NULL AND COALESCE(view_code, '') <> 'EXTRA') AS photos,
              (SELECT COUNT(*) FROM auditcore.p2_tasks WHERE tenant_id=:t AND journey_id=:j
                 AND task_status NOT IN {_OPEN_TASK_EXCLUDED}) AS open_tasks,
              (SELECT COUNT(*) FROM auditcore.p2_tasks WHERE tenant_id=:t AND journey_id=:j
                 AND task_status NOT IN {_OPEN_TASK_EXCLUDED} AND due_at_utc < now()) AS overdue_tasks,
              (SELECT COUNT(*) FROM auditcore.audit_findings WHERE tenant_id=:t AND journey_id=:j
                 AND finding_status IN ('OPEN','ACKNOWLEDGED')) AS open_findings
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().one()
    from audit_core.uc03_p2_journey_classification import view as classification_view

    classification = classification_view(connection, tenant_id=tenant_id, journey_id=journey_id)
    stage = read_booking_stage(connection, tenant_id=tenant_id, journey_id=journey_id)
    deal_view = as_shown(deal(connection, tenant_id=tenant_id, journey_id=journey_id))
    vehicle_text = " · ".join(v for v in (head["model"], head["variant"], head["colour"]) if v) or None
    return {
        "journey": {
            "journeyId": str(head["journey_id"]),
            "reference": head["journey_reference"],
            "customerName": head["legal_name"] or head["customer_name"],
            # Deal Type, Customer Type and the insurance decision: the stored copy (2026-11-11).
            "customerType": classification["customerTypeLabel"],
            "dealType": classification["dealTypeLabel"],
            "classification": classification,
            "mobileLast4": head["mobile_last4"],
            "dealerName": head["dealer_name"],
            "outletName": head["outlet_name"],
            "city": head["city"],
            "vehicle": vehicle_text,
            "skuCode": head["sku_code"],
            "vehicleResolution": head["selection_status"],
            # PV / CV / EV, from the price master (None when it does not say).
            "vehicleCategory": head["vehicle_category"],
            "vin": head["vin"],
            "registrationNumber": head["registration_number"],
            "financier": head["financier"],
            "insurer": head["insurer"],
            "createdAtUtc": head["created_at_utc"],
            "deliveredAtUtc": gate_pass_date(connection, tenant_id=tenant_id, journey_id=journey_id) or head["delivered_at"],
            # closed / reviewedAtUtc / reviewerClosure: the same closed marker every view shows (2026-11-04).
            **_closure_state(connection, tenant_id=tenant_id, journey_id=journey_id),
        },
        "stage": stage,
        "money": {
            **deal_view["summary"],
            "flagged": deal_view["flagged"],
            "minimumBookingAmount": stage.get("minimumBookingAmount"),
            "bookingReceiptTotal": stage.get("bookingReceiptTotal"),
        },
        "numbers": {
            "documents": int(counts["documents"] or 0),
            "vehiclePhotos": int(counts["photos"] or 0),
            "openTasks": int(counts["open_tasks"] or 0),
            "overdueTasks": int(counts["overdue_tasks"] or 0),
            "openFindings": int(counts["open_findings"] or 0),
        },
        "controls": control_statistics(connection, tenant_id=tenant_id, journey_id=journey_id),
        "sections": list(SECTIONS),
    }


# ── deal ─────────────────────────────────────────────────────────────────────
def _column_for(document_type: Any) -> str:
    """Which column a document's value belongs in: the booking form is the
    offer, the ledger and cost sheet are what they are, and every invoice,
    cover note or challan is a billed (actual) value."""
    # Matched on the normalised type: "Booking Docket" is the booking form,
    # never an invoice (2026-09-30: that spelling put the booking figure in
    # the invoice column and flagged the line above standard).
    kind = _norm_type(document_type)
    return (
        "booking" if kind in _BOOKING_NORM
        else "ledger" if kind in _LEDGER_NORM
        else "quote" if kind in _QUOTE_NORM
        else "billed"
    )


# Which source stands for a column when more than one reports a value: a
# fixed order of document types, then the document id -- never the time a
# row was last re-written (2026-10-20: "newest wins" made the Deal depend on
# which document happened to be re-processed last).
# The dealer's own statement comes first among the billed documents (product
# owner 2026-11-02: the statement is first for every charge; the policy, the
# challan and the invoices are checked against it).
_SOURCE_ORDER = tuple(_norm_type(t) for t in (
    "booking_form", "booking_docket", "order_taking_form",
    _STATEMENT_COLUMN_TYPE, _SETTLEMENT_TYPE, _COST_SHEET_STANDIN_TYPE,
    "customer_ledger", "cost_sheet",
    "tax_invoice_tally", "customer_invoice_dms", "invoice_generic", "customer_invoice_dms_v2", "tax_invoice",
    "tax_invoice_dms", "accessory_invoice_dms", "accessory_invoice_tally", "ew_invoice", "rsa_invoice",
    "insurance_cover_note", "insurance_policy", "insurance_cover", "rto_challan", "rto_tax_receipt",
    "credit_note", "debit_note",
    # The customer ledger verifies; it does not price (product owner
    # 2026-11-11: "NDC / cost sheet figures should be used for computation ...
    # customer ledger has to be used to verify the payments"). Its posting
    # stands on a line only when no other billing document gives the line.
    TALLY_LEDGER_TYPE,
))


def _source_order(source: Any) -> tuple[Any, ...]:
    kind = _norm_type(source["source_document_type"])
    rank = _SOURCE_ORDER.index(kind) if kind in _SOURCE_ORDER else len(_SOURCE_ORDER)
    return (rank, kind, str(source.get("source_document_id") or ""), str(source["component_key"]))


def _columns(per_source: list[Any]) -> dict[str, Any]:
    """Booking / billed / ledger / quote value for one component: per column,
    the first source in the fixed order above."""
    out: dict[str, Any] = {"booking": None, "billed": None, "ledger": None, "quote": None}
    for source in sorted(per_source, key=_source_order):
        column = _column_for(source["source_document_type"])
        if out[column] is None and source["amount"] is not None:
            out[column] = source["amount"]
    return out


def _reference(cols: dict[str, Any], invoice_on_file: bool) -> Any:
    """The figure a component's variance is measured on: what a billing
    document charges, never the booking offer (product owner 2026-11-02)."""
    del invoice_on_file
    return cols["billed"]


def _billed_disagree(per_source: list[Any]) -> bool:
    """Two billing documents (say the DMS retail invoice and the Tally tax
    invoice) printing different amounts for the same component."""
    amounts = {
        _dec(s["amount"]) for s in per_source
        if _column_for(s["source_document_type"]) == "billed" and _dec(s["amount"]) is not None
    }
    return len(amounts) > 1


def _line_entries(fields: dict[str, Any]) -> list[dict[str, Any]]:
    """The line items of an invoice as extracted, whatever shape they were stored in."""
    raw = fields.get("line_items")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    return [entry for entry in (raw if isinstance(raw, list) else []) if isinstance(entry, dict)]


def _document_billed(documents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the non-invoice documents themselves say, component by
    component: the booking form's own prices and the premium on the
    insurance cover note. These values stand in their column whenever the
    materialised source table has no row for that (component, document).
    Invoices are read on their own by uc03_invoice_materialization.read_invoice
    (2026-10-20, R2)."""
    out: list[dict[str, Any]] = []
    for doc in documents:
        kind = doc["documentType"]
        for component, amount in _document_own_prices(kind, doc["fields"]).items():
            out.append({
                "line_kind": "COMMERCIAL", "component_key": component, "source_document_type": kind,
                "amount": amount, "source_document_id": doc["documentId"],
            })
    return out


def _document_own_prices(kind: str, fields: dict[str, Any]) -> dict[str, Decimal]:
    if kind in _BOOKING_SOURCES:
        # The booking form prices each component and discount by name.
        totals: dict[str, Decimal] = {}
        for key, value in fields.items():
            amount = _dec(value)
            if amount is not None and (key in _COMPONENT_LABELS or _benefit_key(key)):
                totals[key] = amount
        return totals
    if kind == "insurance_cover":
        amount = _dec(fields.get("premium_amount"))
        return {"insurance_amount": amount} if amount is not None else {}
    return {}


# A figure within Rs 10 of its standard is the standard (2026-11-03: a price
# of Rs 9,99,901 against the master's Rs 9,99,901.32 was flagged "below
# standard"); the Audit Summary takes Rs 10 either way as no difference.
_STANDARD_TOLERANCE = Decimal(10)


def _flags(kind: str, standard: Any, booking: Any, billed: Any, ledger: Any) -> list[str]:
    """A row's flags, on billed figures only. The booking docket is never
    measured: nothing it says is confirmed (product owner 2026-11-02: only a
    line a billing document carries is confirmed, and no booking value is
    used to calculate a variance). ``booking`` is kept in the signature for
    the callers and deliberately unused."""
    del booking
    flags: list[str] = []
    std, bl, lg = _dec(standard), _dec(billed), _dec(ledger)
    if bl is not None and lg is not None and bl != lg:
        flags.append("BILLED_VS_LEDGER")
    reference = bl
    if std is not None and reference is not None and abs(reference - std) > _STANDARD_TOLERANCE:
        if kind == "COMMERCIAL":
            flags.append("ABOVE_STANDARD" if reference > std else "BELOW_STANDARD")
        else:
            flags.append("OVER_ENTITLEMENT" if reference > std else "UNDER_ENTITLEMENT")
    return flags


_STANDARD_FLAGS = frozenset({"ABOVE_STANDARD", "BELOW_STANDARD", "OVER_ENTITLEMENT", "UNDER_ENTITLEMENT"})


def _measured_flags(kind: str, flags: list[str], current: Any, standard: Any,
                    tolerance: Decimal | None = None) -> list[str]:
    """The row's flags with the standard comparison taken on the figure the
    deal now stands at (2026-10-20, D-28: once an invoice is on file a
    booking-only figure no longer raises an entitlement flag)."""
    kept = [f for f in flags if f not in _STANDARD_FLAGS]
    cur, std = _dec(current), _dec(standard)
    if cur is not None and std is not None and abs(cur - std) > (tolerance or _STANDARD_TOLERANCE):
        if kind == "COMMERCIAL":
            kept.append("ABOVE_STANDARD" if cur > std else "BELOW_STANDARD")
        else:
            kept.append("OVER_ENTITLEMENT" if cur > std else "UNDER_ENTITLEMENT")
    return kept


def _source_list(per_source: list[Any]) -> list[dict[str, Any]]:
    """One entry per document and amount: the same document reported under
    two spellings of its type (2026-09-30: "Booking Docket" twice on the
    insurance line) is listed once."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None, Any]] = set()
    for s in sorted(per_source, key=_source_order):
        document_id = str(s["source_document_id"]) if s.get("source_document_id") else None
        # Two invoices are told apart by their number; anything else with
        # the same type and amount is one entry.
        marker = (_norm_type(s["source_document_type"]), _money(s["amount"]), s.get("invoice_number"))
        if marker in seen:
            continue
        seen.add(marker)
        entry = {
            "document": _document_label(s["source_document_type"]),
            "documentType": s["source_document_type"],
            "amount": _money(s["amount"]),
            "documentId": document_id,
        }
        if s.get("invoice_number"):
            entry["invoiceNumber"] = s["invoice_number"]
        if s.get("printed") is not None:
            entry["printedBeforeGst"] = _money(s["printed"])
        if s.get("counted") is False:
            entry["counted"] = False
        out.append(entry)
    return out


_RTO_COMBINED = "road_tax_registration"
# The statement's whole RTO amount and the challan's parts added up agree within this.
_RTO_TOLERANCE = Decimal(10)
_RTO_PARTS = ("road_tax_amount", "registration_charges")


def _fold_registration(rows: list[dict[str, Any]], *, invoice_on_file: bool) -> list[dict[str, Any]]:
    """Road tax and registration compared as one figure, "Road tax +
    registration", with the two shown beneath it as its breakdown.

    Registration is a few thousand rupees, road tax is in lakhs (less for an
    electric vehicle) (product owner 2026-10-20: they were "mapped wrongly
    and twice"). The OEM price list's registration figure is the whole RTO
    amount, a booking form usually prints one road tax / registration
    figure (read both as the combined value and as registration), and the
    RTO challan splits it into road tax and registration. Set against each
    other line by line the price list's lakhs sat on the registration line
    against the challan's few thousand, and the booking form's figure was
    counted twice. Compared as one figure they agree; the parts are shown
    but never counted again.
    """
    by_key = {r["key"]: r for r in rows}
    parts = [by_key[k] for k in _RTO_PARTS if k in by_key]
    combined = by_key.get(_RTO_COMBINED)
    if not parts:
        return rows

    def total(column: str) -> Decimal | None:
        values = [_dec(r[column]) for r in parts if r.get(column) is not None]
        present = [v for v in values if v is not None]
        return sum(present, Decimal(0)) if present else None

    def first(*values: Any) -> Any:
        return next((v for v in values if v is not None), None)

    # The price list's registration figure is the whole RTO amount.
    standard = first(combined["standard"] if combined else None, *(r["standard"] for r in parts))
    booking_combined = combined["booking"] if combined else None
    if booking_combined is not None:
        booking = booking_combined
    else:
        # Both parts on the form are added; a lone figure is the whole amount.
        booking = _money(total("booking"))
    # The dealer's statement prints the whole RTO amount once: under the
    # statement policy it is the billed figure, and the challan's parts added
    # up are set against it, whole against whole (2026-11-02, defect 8).
    statement_whole = (combined["billed"] if combined and combined.get("billed") is not None and any(
        _norm_type(s.get("documentType")) in _DEALER_BOOKS_NORM for s in combined["sources"]) else None)
    parts_billed = total("billed")
    if statement_whole is not None:
        billed = statement_whole
    else:
        billed = first(_money(parts_billed), combined["billed"] if combined else None)
    ledger = first(_money(total("ledger")), combined["ledger"] if combined else None)
    reference = _reference({"booking": booking, "billed": billed}, invoice_on_file)
    flags = _flags("COMMERCIAL", standard, booking, billed, ledger)
    if any("INVOICES_DISAGREE" in r["flags"] for r in parts) or (combined and "INVOICES_DISAGREE" in combined["flags"]):
        flags.append("INVOICES_DISAGREE")
    if (statement_whole is not None and parts_billed is not None
            and abs(parts_billed - _dec(statement_whole)) > _RTO_TOLERANCE and "INVOICES_DISAGREE" not in flags):
        flags.append("INVOICES_DISAGREE")
    sources = [*(combined["sources"] if combined else []), *(src for r in parts for src in r["sources"])]
    folded = {
        "key": _RTO_COMBINED,
        "label": component_label(_RTO_COMBINED),
        "opted": None,
        "standard": standard,
        "booking": booking,
        "billed": billed,
        "billedFrom": first(*(r.get("billedFrom") for r in parts), combined.get("billedFrom") if combined else None),
        "ledger": ledger,
        "quote": first(combined["quote"] if combined else None, _money(total("quote"))),
        "effective": None,
        "effectiveSource": None,
        "variance": _minus(reference, standard),
        "bookingVsBilled": None,
        "flags": flags,
        "sources": sources,
    }
    breakdown = []
    for row in parts:
        # A booking value equal to the combined figure is that figure again.
        part_booking = row["booking"]
        if part_booking is not None and booking_combined is not None and _dec(part_booking) == _dec(booking_combined):
            part_booking = None
        if part_booking is not None and booking_combined is None and len([r for r in parts if r["booking"] is not None]) == 1:
            part_booking = None
        breakdown.append({
            **row,
            "standard": None,
            "booking": part_booking,
            "variance": None,
            "bookingVsBilled": None,
            "flags": [f for f in row["flags"] if f == "INVOICES_DISAGREE"],
            "partOf": _RTO_COMBINED,
        })
    others = [r for r in rows if r["key"] not in (_RTO_COMBINED, *_RTO_PARTS)]
    return [folded, *breakdown, *others]


def _column_total(rows: list[dict[str, Any]], column: str) -> str | None:
    values = [Decimal(r[column]) for r in rows if r.get(column) is not None]
    return str(sum(values, Decimal(0))) if values else None


def _net(gross: str | None, disc: str | None) -> str | None:
    return None if gross is None else str(Decimal(gross) - Decimal(disc or 0))


# The lines a customer opts in or out of: every discount, the accessories
# and the extended warranty (decision 2026-09-30). Insurance has its own
# Inhouse / Self choice.
_OPTED_COMPONENTS = frozenset({
    "accessories_cost", "essential_kit_amount", "genuine_accessories_amount", "non_genuine_accessories_amount",
    "additional_warranty_amount", "extended_warranty_amount",
})
# The products the customer may or may not take; with the NDC on file, one it
# does not charge (nor any other bill) is not taken (2026-11-03).
_OPTIONAL_PRODUCTS = _OPTED_COMPONENTS | {"rsa_amount"}
# The products whose own invoice is never waited for (product owner
# 2026-11-11: "Tally Invoice, EWS Invoice, Fastag, RSA Invoice are not
# mandatory and no tasks to be opened for it ... if available should be
# used"): once the vehicle's own bill is on file (the NDC / cost sheet with
# its vehicle line, or the vehicle invoice), one that no bill charges is not
# taken; until then it waits for that bill. Accessories keep their invoice:
# with no NDC / cost sheet on file they wait for it.
_NEVER_AWAITED_PRODUCTS = frozenset({
    "additional_warranty_amount", "extended_warranty_amount", "rsa_amount", "fastag_amount",
})
_NEVER_AWAITED_DOCUMENTS = frozenset({"EXTENDED_WARRANTY", "RSA", "FASTAG"})
# Every vehicle-sale invoice type (2026-10-20: not two hard-coded ones); an
# invoice_generic counts as one when it prints a vehicle-sale purpose.
_VEHICLE_INVOICE_TYPES = tuple(sorted(VEHICLE_SALE_TYPES))

# Line -> the document that bills it (2026-10-20, R2). Until that document is
# on file the line is "awaiting" it: the booking figure is shown, labelled,
# and the line has no variance of its own. It is "not invoiced" only when its
# own document is on file without it, or the deal is closed.
# Under the statement policy the NDC bills these lines itself (2026-11-02).
_STATEMENT_BILLED_DOCUMENTS = frozenset({"VEHICLE", "FASTAG"})
_LINE_DOCUMENT_LABELS = {
    "VEHICLE": "vehicle invoice",
    "ACCESSORY": "accessory invoice",
    "EXTENDED_WARRANTY": "extended warranty invoice",
    "RSA": "RSA invoice",
    "INSURANCE": "insurance cover",
    "RTO": "RTO challan",
    "FASTAG": "FASTag invoice",
}


def _line_document(key: str) -> str:
    if key in _ADDON_COMPONENTS["accessories"]:
        return "ACCESSORY"
    if key in _ADDON_COMPONENTS["warranty"]:
        return "EXTENDED_WARRANTY"
    if key == "rsa_amount":
        return "RSA"
    if key == "fastag_amount":
        return "FASTAG"
    if "insurance" in key:
        return "INSURANCE"
    if component_category(key) == "REGISTRATION":
        return "RTO"
    return "VEHICLE"


# Conditional benefits: in the standard only when claimed on the deal or
# proven by their document (2026-10-20, R1 arithmetic / D-17, D-28).
_CONDITIONAL_BENEFITS = frozenset({
    "EXCHANGE_BONUS", "SCRAPPAGE_BONUS_DEALER", "SCRAPPAGE_BONUS_COD", "CORPORATE_PRIVILEGE", "WELCOME_BONUS",
})

_TCS_FREE_UP_TO = Decimal(os.environ.get("P2_TCS_FREE_UP_TO", "999999"))
_TCS_RATE_PERCENT = Decimal(os.environ.get("P2_TCS_RATE_PERCENT", "1"))
_SETTLEMENT_DAYS = int(os.environ.get("P2_SETTLEMENT_GRACE_DAYS", "7"))


def _opted(billed: Any, booking: Any, *, invoiced: bool) -> dict[str, Any]:
    """Whether the customer took this line, read from the invoice once the
    deal has one (a line the invoice does not carry is opted out), else from
    the billing document that bills it. The booking docket is information
    only (product owner 2026-11-02): what it offers never makes a line taken
    (``booking`` is kept in the signature for the callers; 2026-11-03)."""
    value = _dec(billed)
    if invoiced:
        return {"taken": value is not None and value > 0, "source": "invoice"}
    if value is None:
        return {"taken": False, "source": None}
    return {"taken": value > 0, "source": "billed"}


def resolve_insurance_source(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    """Inhouse (through the dealership; the premium is part of the deal) or
    Self (the customer arranged it; the premium is not): the PC's
    confirmation, else the documents (the dealer's Agent / MISP code on the
    policy, or the premium on the dealer invoice), else the PC is asked and
    Inhouse is kept meanwhile (product owner 2026-10-27, uc03_insurance_source)."""
    from audit_core.uc03_insurance_source import resolve

    return resolve(connection, tenant_id=tenant_id, journey_id=journey_id)


def _invoice_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """An invoice's fields as read, a debit note's own names mapped onto an
    invoice's."""
    out = dict(fields)
    for source, target in _DEBIT_NOTE_ALIASES.items():
        if source in out and target not in out:
            out[target] = out[source]
    return out


def deal_invoices(
    documents: list[dict[str, Any]], *, booking_date: Any = None, count_credit_notes: bool = True,
) -> dict[str, Any]:
    """The invoices on file (ACTIVE documents), each read on its own and
    counted once (uc03_invoice_materialization.select_invoices)."""
    readings = [
        read_invoice(d["documentType"], _invoice_fields(d["fields"]), document_id=d["documentId"])
        for d in documents if d["documentType"] in _INVOICE_TYPES
    ]
    return select_invoices(readings, plausible_from=booking_date, count_credit_notes=count_credit_notes)


def _credit_notes(documents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every credit note on file as the Deal shows it: information only."""
    out = []
    for doc in documents:
        if doc["documentType"] != "credit_note":
            continue
        fields = doc["fields"]
        reason = next((str(fields[k]) for k in ("narration", "invoice_heading_as_printed", "invoice_purpose")
                       if fields.get(k) not in (None, "")), None)
        out.append({
            "documentId": doc["documentId"], "number": fields.get("invoice_number"),
            "date": fields.get("invoice_date"),
            "amount": _money(fields.get("grand_total_amount") or fields.get("total_amount")),
            "taxable": _money(fields.get("taxable_amount")), "reason": reason,
            "issuedTo": fields.get("buyer_name"),
        })
    return sorted(out, key=lambda c: (str(c["date"] or ""), str(c["number"] or "")))


# A credit note and the benefit it pays agree to the rupee (GST-inclusive on
# both sides: ₹20,000 credit note = ₹20,000 scrappage bonus on the NDC).
_CREDIT_NOTE_TOLERANCE = Decimal(1)
# Two billing documents printing one benefit agree within ₹10 (2026-10-29).
_SAME_BENEFIT_TOLERANCE = Decimal(10)
CREDIT_NOTE_BENEFIT_KEY = "CREDIT_NOTE"


def _near(value: Any, amount: Decimal, tolerance: Decimal) -> bool:
    figure = _dec(value)
    return figure is not None and abs(figure - amount) <= tolerance


# The dealer's statement and the invoice agree on the vehicle's net price
# within the NDC / cost sheet tolerance (product owner 2026-10-28: Rs 100).
_PRICE_TOLERANCE = Decimal(100)


def _invoice_discounts_inside_the_price(all_rows: list[dict[str, Any]], discount_rows: list[dict[str, Any]]) -> None:
    """The dealer's statement prices the vehicle net of the invoice's discount:
    the cost sheet's ex-showroom equals the invoice's less its discounts (live
    2026-11-02, Chinmay Kumar Gajendra: cost sheet Rs 16,89,901 = invoice
    Rs 17,39,900 less Rs 49,999.60). The discount is already in the price the
    statement charges: it is not given a second time, and the two prices
    agree."""
    vehicle = next((r for r in all_rows if r["key"] == "ex_showroom_price"), None)
    if vehicle is None or vehicle.get("billedFrom") != "document" or vehicle.get("invoiced") is None:
        return
    on_invoice = [r for r in discount_rows if r["currentSource"] == "invoice" and r["current"] is not None]
    if not on_invoice:
        return
    net = _dec(vehicle["invoiced"]) - sum((Decimal(r["current"]) for r in on_invoice), Decimal(0))
    if abs(net - _dec(vehicle["billed"])) > _PRICE_TOLERANCE:
        return
    vehicle["flags"] = [f for f in vehicle["flags"] if f != "INVOICES_DISAGREE"]
    for row in on_invoice:
        row["current"], row["currentSource"], row["variance"] = None, None, None
        row["inPrice"] = True
        row["flags"] = [f for f in row["flags"] if f not in _STANDARD_FLAGS]


# The small lines one bill may print under another's name (the Offer Letter's
# "RSA" row struck out and "Fastag" written over it): never the vehicle, its
# taxes, the insurance or the RTO.
_SMALL_CHARGES = frozenset({
    "rsa_amount", "fastag_amount", "other_charges", "handling_charges", "service_package_amount",
    "additional_warranty_amount", "extended_warranty_amount",
})


# A BH-series registration: its number ("26 BH 1234 A"), its type, or the RTO
# challan's road tax for two years ("MV Tax(14-Oct-2026 to 13-Oct-2028)")
# instead of the one-time or yearly tax of a state registration.
_BH_NUMBER = r"^\s*\d{2}\s*-?\s*BH\s*-?\s*\d{4}"
_TWO_YEAR_TAX = re.compile(r"MV TAX ?\((\d{2})-(\w{3})-(\d{4}) TO (\d{2})-(\w{3})-(\d{4})\)")


def _bh_series(connection: Connection, *, tenant_id: str, journey_id: UUID) -> bool:
    """The vehicle is registered in the BH series (2026-11-03)."""
    found = connection.execute(
        text(
            """
            SELECT EXISTS (SELECT 1 FROM auditcore.registration_records r
                           WHERE r.tenant_id=:t AND r.journey_id=:j
                             AND (r.registration_number ~* :bh OR r.registration_type_code ~* '\\mBH\\M'))
            """
        ),
        {"t": tenant_id, "j": journey_id, "bh": _BH_NUMBER},
    ).scalar_one()
    if found:
        return True
    # The PC answered the BH question "BH registration" (product owner
    # 2026-11-15, uc03_registration_closures).
    from audit_core.uc03_registration_closures import confirmed_bh

    if confirmed_bh(connection, tenant_id=tenant_id, journey_id=journey_id):
        return True
    challans = connection.execute(
        text(
            """
            SELECT f.effective_value::text FROM auditcore.journey_document_extracted_fields f
            JOIN auditcore.evidence e ON e.tenant_id=f.tenant_id AND e.journey_id=f.journey_id
             AND e.di_document_id=f.di_document_id AND e.association_status='ACTIVE'
             AND e.document_type_key IN ('rto_challan', 'rto_tax_receipt')
            WHERE f.tenant_id=:t AND f.journey_id=:j AND f.field_key='line_items'
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).scalars().all()
    for value in challans:
        for m in _TWO_YEAR_TAX.finditer(str(value).upper()):
            if int(m[6]) - int(m[3]) == 2:
                return True
    return False


def _rto_without_standard(rows: list[dict[str, Any]]) -> None:
    """A BH-series registration is not compared with the price master's RTO
    figure, which is a state registration's (product owner 2026-11-03: "Don't
    compare BH RTO"). The bills are still compared with each other."""
    for row in rows:
        if row["key"] in (_RTO_COMBINED, *_RTO_PARTS):
            row["standard"], row["variance"] = None, None
            row["flags"] = [f for f in row["flags"] if f not in _STANDARD_FLAGS]
            row["standardNote"] = "BH series registration: the price master's RTO figure is not compared."


def _tcs_read_wrongly(rows: list[dict[str, Any]]) -> None:
    """TCS is 1% of the ex-showroom price (product owner 2026-11-04: "TCS is
    always 1% of exshowroom ... how can it goes in lakh of rs"). A booking
    docket figure far above it is a misread -- SHI-SS-261027-007's booking form
    read the vehicle price, Rs 9,99,901, as its TCS -- and is not shown, not
    even for information. A billing document's TCS above 1% stays and raises
    TCS_EXCESS for a person to check."""
    by_key = {r["key"]: r for r in rows}
    tcs, vehicle = by_key.get("tcs_amount"), by_key.get("ex_showroom_price")
    if tcs is None or vehicle is None:
        return
    prices = [_dec(vehicle.get(c)) for c in ("current", "billed", "booking", "standard")]
    price = max((p for p in prices if p is not None and p > 0), default=None)
    booked = _dec(tcs.get("booking"))
    if price is None or booked is None:
        return
    if booked > price * Decimal("0.01") + Decimal(100):
        tcs["booking"] = None
        tcs["flags"] = [*tcs["flags"], "READ_ERROR"]


def _one_charge_per_figure(rows: list[dict[str, Any]]) -> None:
    """One charge the NDC and the dealer's ledger print under two names counts
    once (2026-11-03), as a benefit does: the ledger's posting names it, the
    NDC's row checks it. Live, SHI-SS-261027-010: the Offer Letter's "RSA" row,
    struck out with "Fastag 600" written over it, read as an RSA of Rs 600
    beside the ledger's "FAST TAG (SALES)" Rs 600 -- the Rs 600 counted twice.
    Only a row neither bill gives for the other's line pairs; each ledger line
    stands for one NDC row."""
    statement, tally = _STATEMENT_NORM, frozenset({_norm_type(TALLY_LEDGER_TYPE)})

    def gives(row: dict[str, Any], norm: frozenset[str]) -> bool:
        return row["current"] is not None and any(
            _norm_type(s.get("documentType")) in norm and _near(s.get("amount"), Decimal(row["current"]),
                                                                _SAME_BENEFIT_TOLERANCE)
            for s in row["sources"])

    small = [r for r in rows if r["key"] in _SMALL_CHARGES and (_dec(r.get("current")) or Decimal(0)) > 0]
    by_ledger = [r for r in small if gives(r, tally) and not gives(r, statement)]
    paired: set[int] = set()
    for row in small:
        if not gives(row, statement) or gives(row, tally):
            continue
        amount = Decimal(row["current"])
        same = next((r for r in by_ledger if id(r) not in paired and r["key"] != row["key"]
                     and _near(r["current"], amount, _SAME_BENEFIT_TOLERANCE)), None)
        if same is not None:
            paired.add(id(same))
            same["sources"] = [*same["sources"], *[{**e, "checks": True} for e in row["sources"]]]
            _take_back(row, same_as=same)


def _one_benefit_per_figure(discount_rows: list[dict[str, Any]], *, offer_on_file: bool = False) -> None:
    """One benefit printed by two billing documents counts once (product owner
    2026-11-02).

    * An invoice's discount of the same amount (within ₹10) as a benefit the
      dealer's books give is that benefit: the books' stands (they name it,
      the invoice prints "OEM Discount"), the invoice's checks it and leaves
      the totals (``sameAs``).
    * When the dealer's statement (NDC, cost sheet, settlement) gives the
      deal's benefits, it is the deal sheet: an invoice discount it does not
      show stays out of the totals and is flagged as a disagreement -- never
      added beside the statement's own (one discount split differently on
      the two documents would otherwise count twice).
    * With the NDC or the cost sheet on file (``offer_on_file``) it is the
      deal's offer even when it prints no benefit, whenever it was uploaded:
      an invoice discount it does not show is not added (product owner
      2026-11-03: "NDC/Cost sheet ... should get the priority and no way the
      initial offering has to be changed"); it stays beside the deal, marked
      as not on the NDC.
    * With neither, the invoice's discounts are the deal's (live 2026-11-02:
      the Tally invoice's "OEM Discount" of Rs 30,000 on SHI-SS-261031-004,
      the NDC filed as a booking docket) -- for a Project that reads its Deal
      from invoices only; under the account-statement policy no invoice
      discount counts (2026-11-04, ``_only_the_statement_gives``)."""
    def from_books(row: dict[str, Any], norm: frozenset[str]) -> bool:
        return row["current"] is not None and any(
            _norm_type(s.get("documentType")) in norm and _near(s.get("amount"), Decimal(row["current"]),
                                                                _SAME_BENEFIT_TOLERANCE)
            for s in row["sources"])

    given_by_books = [r for r in discount_rows if from_books(r, _DEALER_BOOKS_NORM)]
    statement_gives = any(from_books(r, _STATEMENT_NORM) for r in discount_rows)
    for row in discount_rows:
        if row["currentSource"] != "invoice" or row["current"] is None or row in given_by_books:
            continue
        amount = Decimal(row["current"])
        same = next((r for r in given_by_books if _near(r["current"], amount, _SAME_BENEFIT_TOLERANCE)), None)
        if same is not None:
            same["sources"] = [*same["sources"], *[{**e, "checks": True} for e in row["sources"]]]
            _take_back(row, same_as=same)
        elif statement_gives:
            row["current"], row["currentSource"], row["variance"] = None, None, None
            row["flags"] = [*(f for f in row["flags"] if f not in _STANDARD_FLAGS), "INVOICES_DISAGREE"]
        elif offer_on_file:
            row["current"], row["currentSource"], row["variance"] = None, None, None
            row["flags"] = [*(f for f in row["flags"] if f not in _STANDARD_FLAGS), "NOT_ON_STATEMENT"]
    # The NDC and the dealer's ledger give one benefit under two names (live
    # 2026-11-03, SHI-SS-261031-008: the Offer Letter's "Exchange / loyalty
    # bonus" Rs 20,000 and the ledger's credit note "SCRAPPAGE BONUS" Rs 20,000,
    # both counted, the payable Rs 20,000 short). The ledger's credit note names
    # it (product owner 2026-11-02: the ledger / credit-note name decides); the
    # NDC's row checks it. Each ledger benefit stands for one NDC row only.
    tally = _norm_type(TALLY_LEDGER_TYPE)
    by_ledger = [r for r in discount_rows if from_books(r, frozenset({tally})) and not from_books(r, _STATEMENT_NORM)]
    paired: set[int] = set()
    for row in discount_rows:
        if row["current"] is None or not from_books(row, _STATEMENT_NORM) or from_books(row, frozenset({tally})):
            continue
        amount = Decimal(row["current"])
        same = next((r for r in by_ledger if id(r) not in paired and r["key"] != row["key"]
                     and _near(r["current"], amount, _SAME_BENEFIT_TOLERANCE)), None)
        if same is not None:
            paired.add(id(same))
            same["sources"] = [*same["sources"], *[{**e, "checks": True} for e in row["sources"]]]
            _take_back(row, same_as=same)


COST_SHEET_DISCOUNT_KEY = "COST_SHEET_DISCOUNT"
STATEMENT_DISCOUNT_KEY = "STATEMENT_DISCOUNT"


def _cost_sheet_benefits(discount_rows: list[dict[str, Any]], total: Decimal, document_id: str, *,
                         document_type: str = _COST_SHEET_STANDIN_TYPE, key: str = COST_SHEET_DISCOUNT_KEY) -> None:
    """The cost sheet standing in for the NDC prints its benefits as one
    total, their types not printed (2026-11-04). It is the deal's offer
    (product owner 2026-11-03: the NDC / cost sheet "should get the priority
    and no way the initial offering has to be changed"); it was never counted,
    so the deal was priced with no benefit -- 94 of 118 such deals on 3 Nov,
    e.g. ADI-RD-261102-015's Rs 4,000 (paid in full less it).

    The same for an NDC that prints its discount as one figure and names no
    discount row (2026-11-29, ``uc03_account_statement.statement_unnamed_discount``;
    ``document_type`` / ``key`` say which document the total is from).

    * The benefits billing documents name (the ledger, credit notes) are part
      of the total.
    * When the invoice's discounts, set aside as not on the statement, make
      up the rest (within Rs 10), they name it and count.
    * Else the rest is one line, "Discount on the cost sheet (type not
      printed)" / "Discount on the NDC (type not printed)", whose entitlement
      cannot be matched."""
    counted = sum((Decimal(r["current"]) for r in discount_rows if r.get("current") is not None
                   and not r.get("sameAs")), Decimal(0))
    # A discount already inside the price the cost sheet charges is part of
    # its total too: never given a second time.
    counted += sum((Decimal(r["billed"]) for r in discount_rows if r.get("inPrice") and r.get("billed") is not None),
                   Decimal(0))
    rest = total - counted
    if rest <= _SAME_BENEFIT_TOLERANCE:
        return
    source = {"document": _document_label(document_type), "documentType": document_type,
              "amount": _money(total), "documentId": document_id}
    aside = [r for r in discount_rows if r.get("current") is None and r.get("billed") is not None
             and "NOT_ON_STATEMENT" in (r.get("flags") or []) and not r.get("sameAs")]
    if aside and abs(sum((Decimal(r["billed"]) for r in aside), Decimal(0)) - rest) <= _SAME_BENEFIT_TOLERANCE:
        for row in aside:
            row["current"], row["currentSource"] = row["billed"], "invoice"
            row["fromStatement"] = True  # the statement's total, named by the invoice
            row["flags"] = [f for f in row["flags"] if f != "NOT_ON_STATEMENT"]
            # The statement's amount here is its whole discount, which this line makes up
            # with others ("total"): never a second figure for the line.
            row["sources"] = [*row["sources"], {**source, "checks": True, "total": True}]
            row["variance"] = _minus(row["current"], row["entitled"]) if row.get("entitled") is not None else None
        return
    row = _benefit_row_for(discount_rows, key)
    _give(row, rest, how="document", sources=[source])
    row["fromStatement"] = True
    row["eligibility"] = row["eligibility"] or "NOT_EVALUATED"


def _benefit_row_for(discount_rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    """The Deal's row for a benefit, added when no document or master has
    shown it yet (a credit note naming it, say)."""
    row = next((r for r in discount_rows if r["key"] == key), None)
    if row is None:
        row = {
            "key": key, "label": "Credit note (benefit not named)" if key == CREDIT_NOTE_BENEFIT_KEY
            else discount_label(key), "opted": None, "scheme": None, "eligibility": None,
            "evidenceStatus": None, "proof": None, "entitled": None, "booking": None, "billed": None,
            "billedPrinted": None, "billedFrom": None, "ledger": None, "effective": None, "variance": None,
            "flags": ["BENEFIT_NOT_NAMED"] if key == CREDIT_NOTE_BENEFIT_KEY else [], "sources": [],
            "current": None, "currentSource": None, "awaiting": None, "inStandard": False, "takenAsGiven": False,
        }
        discount_rows.append(row)
    return row


def _give(row: dict[str, Any], amount: Any, *, how: str, sources: list[dict[str, Any]]) -> None:
    """The benefit is given at ``amount`` on a billing document (``how``)."""
    row["billed"] = row["current"] = _money(amount)
    row["billedFrom"] = row["currentSource"] = how
    row["sources"] = [*row["sources"], *sources]
    row["awaiting"] = None
    row["flags"] = [f for f in row["flags"] if f not in ("NOT_ON_STATEMENT", "NOT_INVOICED", "AWAITING_DOCUMENT")]
    row["inStandard"] = row.get("entitled") is not None
    row["variance"] = _minus(row["current"], row["entitled"]) if row.get("entitled") is not None else None
    row["flags"] = _measured_flags("DISCOUNT", row["flags"], row["current"], row.get("entitled"))


def _take_back(row: dict[str, Any], *, same_as: dict[str, Any]) -> None:
    """The row's figure is another benefit's: it leaves the totals."""
    row["current"], row["currentSource"], row["billed"], row["variance"] = None, None, None, None
    row["sameAs"] = {"key": same_as["key"], "label": same_as["label"]}
    row["flags"] = [f for f in row["flags"] if f not in _STANDARD_FLAGS]


def _only_the_statement_gives(discount_rows: list[dict[str, Any]]) -> None:
    """Mahindra Orissa (product owner 2026-11-04): "no discount to be read from
    invoice ... discounts to be applicable from NDC, Cost Sheet"; a credit note
    and the Tally customer ledger's discount journal are shown only, never
    counted. A benefit counts when the dealer's statement (the NDC -- Shivnath's
    offer / payment pages read as one --, the cost sheet standing in for it, or
    the ERP settlement printout) gives its amount; another document may name
    it (a credit note's reason, the invoice naming the cost sheet's total).
    Every other benefit a document gives stays on the Deal, marked not on the
    NDC, out of every total and never a variance.

    Product owner 2026-11-11 ("customer ledger has to be used to verify the
    payments and discounts need to be handled in customer ledger
    transactions"): a benefit the customer ledger posts (a credit note, a
    "discount allowed" journal) that the statement does not give is still not
    a discount of the deal sheet, but the ledger has credited the customer
    with it. The row carries ``ledgerPosted`` and deal() takes it off what is
    still to be received, so a payment verified against the ledger is not
    read as short by the ledger's own discount."""
    tally = _norm_type(TALLY_LEDGER_TYPE)
    for row in discount_rows:
        if row.get("current") is None or row.get("fromStatement"):
            continue
        amount = _dec(row["current"])
        if amount is not None and any(
            _norm_type(s.get("documentType")) in _STATEMENT_NORM and _near(s.get("amount"), amount, _SAME_BENEFIT_TOLERANCE)
            for s in row.get("sources") or []
        ):
            continue
        if amount is not None and amount > 0 and any(
            _norm_type(s.get("documentType")) == tally and _near(s.get("amount"), amount, _SAME_BENEFIT_TOLERANCE)
            for s in row.get("sources") or []
        ):
            row["ledgerPosted"] = _money(amount)
        row["current"], row["currentSource"], row["variance"] = None, None, None
        # Not given, so not "taken as given" in the standard either (deal() adds those
        # rows' current figure: live 2026-11-05, a TypeError on a None).
        row["takenAsGiven"] = False
        # A conditional benefit (exchange, scrappage, ...) is in the standard only when
        # claimed or proven; a claim on a document that does not count is no claim.
        row["inStandard"] = row.get("entitled") is not None and (
            row["key"] not in _CONDITIONAL_BENEFITS or bool((row.get("proof") or {}).get("onFile")))
        row["flags"] = [*(f for f in row["flags"] if f not in (*_STANDARD_FLAGS, "NOT_ON_STATEMENT")),
                        "NOT_ON_STATEMENT"]


def _link_credit_notes(credit_notes: list[dict[str, Any]], discount_rows: list[dict[str, Any]]) -> None:
    """Which benefit each credit note pays, and what it adds to the deal.

    A credit note is a billing document (product owner 2026-11-02, replacing
    2026-10-31's "shown, never in the arithmetic"), counted once:

    * its own reason, when it gives one ("Scrappage incentive"), names the
      benefit; a benefit another billing document gives with the same amount
      under another name is this one (the NDC's printed row "Exchange /
      loyalty bonus" against a scrappage credit note): the name on the
      credit note decides;
    * else it pays a benefit already given on a billing document with its
      amount: that benefit, checked; nothing added;
    * else it gives the one benefit the booking offered, or the scheme
      entitles, with its amount (most credit notes print no reason -- Aditya
      and Shivnath DMS credit notes, seen 2026-11-02 -- so the amount names it);
    * else it is a benefit of its own, "Credit note (benefit not named)".

    Under the account-statement policy (product owner 2026-11-04) a credit
    note only names a benefit the NDC / cost sheet gives; one the statement
    does not give is shown, never counted (``_only_the_statement_gives``).
    """
    for note in credit_notes:
        note["benefit"] = None
        amount = _dec(note.get("amount"))
        if amount is None or amount <= 0:
            continue
        entry = {"documentId": note["documentId"], "number": note["number"], "date": note["date"],
                 "amount": note["amount"]}
        source = {"document": _document_label("credit_note"), "documentType": "credit_note",
                  "amount": note["amount"], "documentId": note["documentId"]}
        given = [row for row in discount_rows if _near(row.get("current"), amount, _CREDIT_NOTE_TOLERANCE)]
        reason_key = classify_discount(note.get("reason"))
        target: dict[str, Any] | None = None
        if reason_key != UNCLASSIFIED_DISCOUNT:
            target = _benefit_row_for(discount_rows, reason_key)
            if target["current"] is None:
                moved = next((row for row in given if row is not target), None)
                _give(target, amount, how="credit_note", sources=[*(moved["sources"] if moved else []), source])
                if moved is not None:
                    _take_back(moved, same_as=target)
            elif not _near(target["current"], amount, _CREDIT_NOTE_TOLERANCE):
                target["flags"] = [*target["flags"], "INVOICES_DISAGREE"]
                target["sources"] = [*target["sources"], source]
        elif given:
            if len(given) > 1:
                note["benefitCandidates"] = [row["key"] for row in given]
                continue
            target = given[0]
        else:
            named = [row for row in discount_rows if row.get("current") is None and any(
                _near(row.get(column), amount, _CREDIT_NOTE_TOLERANCE) for column in ("booking", "entitled"))]
            note["benefitCandidates"] = [row["key"] for row in named]
            target = named[0] if len(named) == 1 else _benefit_row_for(discount_rows, CREDIT_NOTE_BENEFIT_KEY)
            if target["key"] == CREDIT_NOTE_BENEFIT_KEY and target["current"] is not None:
                _give(target, Decimal(target["current"]) + amount, how="credit_note", sources=[source])
            else:
                _give(target, amount, how="credit_note", sources=[source])
        note["benefit"] = {"key": target["key"], "label": target["label"]}
        target.setdefault("paidByCreditNotes", []).append(entry)


def _deal_closed(connection: Connection, *, tenant_id: str, journey_id: UUID) -> bool:
    """Delivered and past the settlement window: a line whose document never
    came is then not invoiced, no longer awaited."""
    delivered = gate_pass_date(connection, tenant_id=tenant_id, journey_id=journey_id)
    day = parse_extracted_date(delivered) if delivered else None
    if day is None:
        at = connection.execute(
            text(
                """
                SELECT actual_delivered_at FROM auditcore.deliveries
                WHERE tenant_id=:t AND journey_id=:j AND actual_delivered_at IS NOT NULL
                ORDER BY actual_delivered_at DESC LIMIT 1
                """
            ),
            {"t": tenant_id, "j": journey_id},
        ).scalar_one_or_none()
        day = at.date() if isinstance(at, datetime) else at
    return day is not None and datetime.now(UTC).date() > day + timedelta(days=_SETTLEMENT_DAYS)


# ── price plan adapter (MERGE: wire to uc03_sku_candidates.journey_price_plan) ──
# The price-master branch (PR #468) adds journey_price_plan(connection, *,
# tenant_id, journey_id) -> {onDate, plan, reason}: the price-list version the
# standards actually came from, or None with the reason ("No price master in
# force on <date>"). Until that lands on dev this adapter returns None and the
# Deal header keeps journeys.price_list_version_id, exactly as before.
def _sku_header(sku: Any, price_plan: dict[str, Any] | None) -> dict[str, Any]:
    """The price list named on the Deal header: the plan the standards came
    from when known, else the journey's stored version (pre-#468)."""
    if price_plan is not None:
        plan = price_plan.get("plan") or {}
        return {"priceList": plan.get("price_list_name"), "priceListVersion": plan.get("version_no"),
                "priceListEffectiveFrom": plan.get("effective_from"), "pricingDate": price_plan.get("onDate"),
                "priceListReason": price_plan.get("reason")}
    return {"priceList": sku["price_list_name"] if sku else None,
            "priceListVersion": sku["version_no"] if sku else None,
            "priceListEffectiveFrom": sku["effective_from"] if sku else None}


def _journey_price_plan(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any] | None:
    try:
        from audit_core.uc03_sku_candidates import (
            journey_price_plan,  # type: ignore[attr-defined]
        )
    except ImportError:
        return None
    return journey_price_plan(connection, tenant_id=tenant_id, journey_id=journey_id)


def deal(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    """The Deal sheet of one booking. It is built in stages, each a function
    below: read what is on file, decide which documents stand in which
    column, build one row per charge and per benefit, settle each row's
    current figure, then total. The stages run in this order and nothing in
    a later stage changes an earlier one's inputs (rewritten 2026-11-02 from
    one 765-line body; the figures are the same on every booking)."""
    params = {"t": tenant_id, "j": journey_id}
    lines = _commercial_lines(connection, params)
    # Per-document source values of documents still on file (voided or
    # superseded ones stop counting), in a fixed order.
    sources: list[dict[str, Any]] = active_source_rows(connection, tenant_id=tenant_id, journey_id=journey_id)
    discounts = _discount_applications(connection, params)
    sku = _deal_sku(connection, params)
    # The version the standards came from (2026-10-20, R5): named on the
    # header; when none is in force on the pricing date the Standard column
    # shows why instead of figures.
    price_plan = _journey_price_plan(connection, tenant_id=tenant_id, journey_id=journey_id)
    standard_unavailable = _standard_unavailable(price_plan)
    if standard_unavailable:
        lines = [{**dict(r), "standard_amount": None} for r in lines]
    proof_on_file = _proof_on_file(connection, params)

    documents = _document_facts(
        connection, tenant_id=tenant_id, journey_id=journey_id,
        di_types=tuple(dict.fromkeys(_INVOICE_TYPES + _ITEM_SOURCES + ("insurance_cover",) + tuple(_BOOKING_SOURCES))),
    )
    # MAHINDRA ORISSA: THE ACCOUNT STATEMENT IS THE SOURCE OF TRUTH (product
    # owner, 2026-10-25). For a Project whose deal_source_policy is
    # ACCOUNT_STATEMENT no invoice is read into the Deal: the dealer's account
    # statement (stored as customer_ledger) stands in the billed column, under
    # its own name, and a Journey without one has no billed figures. Every other
    # Project reads its invoices below, unchanged.
    statement_policy = account_statement_is_source_of_truth(connection, tenant_id=tenant_id)
    # Credit notes on file, shown on the Deal for information and never added
    # in (product owner, 2026-10-31: a credit note is given in the scrappage
    # case), whichever source of truth the Project uses.
    credit_notes = _credit_notes(documents)
    booking_date = plausible_from(connection, tenant_id=tenant_id, journey_id=journey_id)
    if statement_policy:
        sources = _standing_copies(connection, tenant_id=tenant_id, journey_id=journey_id, sources=sources)
        documents, sources = _statement_policy_sources(documents, sources)
    # Each invoice read on its own and counted once (2026-10-20, R1/R2); a
    # credit note is never counted on the Deal (2026-10-31).
    selection = deal_invoices(documents, booking_date=booking_date, count_credit_notes=False)
    sources = _without_read_invoices(sources, selection)
    invoice_on_file, families = _invoices_on_file(sources, selection, statement_policy=statement_policy)
    vehicle_on_file = FAMILY_VEHICLE in families
    present = {(str(s["component_key"]), _norm_type(s["source_document_type"])) for s in sources}
    sources = list(sources) + [
        s for s in _document_billed(documents)
        if (s["component_key"], _norm_type(s["source_document_type"])) not in present
    ]
    sources, declared = _normalised_sources(sources)
    invoice_sources = _invoice_sources(selection)
    disagreeing = {
        d["field"].split(":", 1)[1] for g in selection["groups"] if g["counted"] for d in g["disagreements"]
        if ":" in d["field"]
    }

    groups = _component_groups(
        lines, sources, invoice_sources, selection, disagreeing,
        statement_policy=statement_policy, invoice_on_file=invoice_on_file,
        on_file=_documents_on_file(connection, params),
    )
    all_rows = [r for g in groups for r in g["components"]]
    discount_rows = _benefit_rows(
        discounts, sources, invoice_sources, selection, disagreeing,
        proof_on_file=proof_on_file, vehicle_on_file=vehicle_on_file,
    )
    # Management Referral: always a line of the standard, opted out until a
    # Team Lead opts the journey in with an amount; no master or document
    # carries it, so its entitlement is what the TL approved (0 otherwise)
    # and anything a document gives against it is an over-grant.
    referral = management_referral(connection, tenant_id=tenant_id, journey_id=journey_id)
    mr_key = "MANAGEMENT_REFERRAL"
    discount_rows = _with_management_referral(discount_rows, referral, sources, mr_key=mr_key)

    # Insurance: the premium is part of the deal only when it is confirmed
    # in-house -- a billing document charges it, the policy carries the
    # dealer's code, or the PC confirmed it. Self, and a policy not yet
    # confirmed either way, are shown but kept out of every total (product
    # owner 2026-11-02: only what a billing document confirms is counted;
    # live, Balabhadra Dash's own policy of Rs 66,643 made the settlement
    # short by that much while the dealer's ledger charged no insurance).
    insurance = resolve_insurance_source(connection, tenant_id=tenant_id, journey_id=journey_id)
    charged_on_a_bill = "insurance_amount" in selection["lines"] or any(
        s["line_kind"] == "COMMERCIAL" and s["component_key"] in _ADDON_COMPONENTS["insurance"]
        and (_dec(s["amount"]) or Decimal(0)) > 0
        and (_norm_type(s["source_document_type"]) in _DEALER_BOOKS_NORM | _LEDGER_NORM
             or is_invoice_type(s["source_document_type"]))
        for s in sources)
    insurance["inDeal"] = insurance["source"] == "INHOUSE" and (
        insurance["decidedBy"] in ("DOCUMENT", "PC") or charged_on_a_bill)
    _mark_insurance(groups, self_insured=not insurance["inDeal"])

    # TCS is 1% of the ex-showroom price the deal is billed at, on a car of
    # more than Rs 9,99,999 (product owner 2026-11-04) -- the one rule, the
    # same as the TCS checks', whichever bill priced the car.
    vehicle_reading = selection["vehicle"]["representative"] if selection["vehicle"] else None
    sale_value = (vehicle_reading.get("vehicle") or {}).get("saleValue") if vehicle_reading else None
    _tcs_at_one_percent(all_rows)
    if _financed(connection, tenant_id=tenant_id, journey_id=journey_id):
        _hypothecation_on_rto(all_rows)
    # Scrappage (product owner 2026-11-17): the RTO's scrappage concession
    # comes off the RTO standard here, once, before any variance is measured,
    # and the Deal shows the certificates and the rebate (uc03_scrappage_registration).
    from audit_core import uc03_scrappage_registration as scrappage_rule

    scrappage_facts = scrappage_rule.journey_scrappage(connection, tenant_id=tenant_id, journey_id=journey_id)
    scrappage_benefits = [
        {"key": r["key"], "label": r.get("label"),
         "current": next((r[c] for c in ("billed", "current") if r.get(c) not in (None, "")), None)}
        for r in discount_rows if str(r.get("key") or "").startswith("SCRAPPAGE")
        and any((_dec(r.get(c)) or Decimal(0)) > 0 for c in ("billed", "current"))]
    scrappage_applied = scrappage_rule.apply_concession(all_rows, scrappage_facts, benefits=scrappage_benefits)
    # FASTag the NDC does not charge but an invoice does (product owner 2026-11-18).
    fastag_not_on_ndc = (_fastag_from_invoice(all_rows) if statement_policy and any(
        s["source_document_type"] == _STATEMENT_COLUMN_TYPE for s in sources) else None)

    # "Current" is what the deal stands at now: the billed figure; before
    # any invoice, what the booking offered. Once an invoice is on file, a
    # line whose own document is not on file yet is "awaiting" it (booking
    # figure shown, labelled, no variance of its own); it is "not invoiced"
    # only when its own document is on file without it, or the deal is
    # closed (2026-10-20, R2).
    closed = _deal_closed(connection, tenant_id=tenant_id, journey_id=journey_id) if invoice_on_file else False
    document_on_file = {
        "VEHICLE": vehicle_on_file,
        "ACCESSORY": FAMILY_ACCESSORY in families,
        "EXTENDED_WARRANTY": FAMILY_EXTENDED_WARRANTY in families,
        "RSA": FAMILY_RSA in families,
        "INSURANCE": "insurance_cover" in proof_on_file,
        "RTO": "rto_challan" in proof_on_file or any(
            _norm_type(s["source_document_type"]) == "rtochallan" for s in sources),
        # No FASTag invoice exists; under the statement policy the NDC bills it.
        "FASTAG": statement_policy and vehicle_on_file,
    }
    vehicle_taxes_read = bool(vehicle_reading and (vehicle_reading.get("vehicle") or {}).get("taxesRead"))
    # Opted: read from the line's own document once it is on file (a line it
    # does not carry is opted out), else from the booking form.
    for row in all_rows:
        if row["key"] in _OPTED_COMPONENTS:
            own_document = row["billed"] is not None or document_on_file[_line_document(row["key"])]
            row["opted"] = _opted(row["billed"], row["booking"], invoiced=own_document)
    offer_on_file = statement_policy and any(_norm_type(s["source_document_type"]) in _OFFER_NORM for s in sources)
    situation = _DealSituation(
        invoice_on_file=invoice_on_file, vehicle_on_file=vehicle_on_file, closed=closed,
        vehicle_reading=vehicle_reading, vehicle_taxes_read=vehicle_taxes_read, document_on_file=document_on_file,
        statement_policy=statement_policy, offer_on_file=offer_on_file,
    )
    for row in all_rows:
        _settle_component(row, situation)
        if row.get("excluded"):
            # Out of the deal (the customer's own insurance, or insurance not
            # yet confirmed in-house): never a variance against the standard
            # (live 2026-11-03: "Below standard" by Rs 36,912 on a customer's
            # own policy kept out of the deal).
            row["variance"] = None
            row["flags"] = [f for f in row["flags"] if f not in _STANDARD_FLAGS]
    _one_charge_per_figure(all_rows)
    _tcs_read_wrongly(all_rows)
    if _bh_series(connection, tenant_id=tenant_id, journey_id=journey_id):
        _rto_without_standard(all_rows)
    for row in discount_rows:
        _settle_discount(row, situation, mr_key=mr_key)

    _invoice_discounts_inside_the_price(all_rows, discount_rows)
    _one_benefit_per_figure(discount_rows, offer_on_file=offer_on_file)
    _link_credit_notes(credit_notes, discount_rows)
    if offer_on_file and not any(_norm_type(s["source_document_type"]) == _norm_type(_STATEMENT_COLUMN_TYPE)
                                 for s in sources):
        from audit_core.uc03_account_statement import cost_sheet_discount

        printed = cost_sheet_discount(connection, tenant_id=tenant_id, journey_id=journey_id)
        if printed is not None:
            _cost_sheet_benefits(discount_rows, *printed)
    elif offer_on_file:
        # The NDC itself prints its discount as one figure, no type (2026-11-29).
        from audit_core.uc03_account_statement import statement_unnamed_discount

        unnamed = statement_unnamed_discount(connection, tenant_id=tenant_id, journey_id=journey_id)
        if unnamed is not None:
            _cost_sheet_benefits(discount_rows, *unnamed, document_type=_STATEMENT_COLUMN_TYPE,
                                 key=STATEMENT_DISCOUNT_KEY)
    if statement_policy:
        _only_the_statement_gives(discount_rows)
    insurance["invoiceOnFile"] = _insurance_accounted(documents, sources, selection)
    insurance["vehicleInvoiced"] = vehicle_on_file

    counted_rows = [r for r in all_rows if not r.get("excluded") and not r.get("partOf")]
    # A line awaiting its document with no booking figure is in neither net
    # (it is listed under "awaiting"), so it is never a variance of its own.
    awaiting_unpriced = [r for r in counted_rows if r["awaiting"] and r["current"] is None]
    counted_rows = [r for r in counted_rows if r not in awaiting_unpriced]
    # A product the customer did not take is not part of the deal, so its
    # master price is not part of the standard deal either (product owner
    # 2026-11-11: a customer who paid more than the standard deal price showed
    # a negative variance -- live, 451 delivered deals carried an extended
    # warranty nobody bought in their Standard total, 371 an RSA, 363 a FASTag,
    # 95 the accessories). The row keeps the master's price for reference.
    not_taken = [r for r in counted_rows if r.get("notTaken")]
    counted_rows = [r for r in counted_rows if not r.get("notTaken")]
    standard_discounts = [r for r in discount_rows if r["inStandard"]]
    if statement_policy:
        # Rows written FREE on the NDC (product owner 2026-11-22: "make it
        # visible in deal and audit summary corresponding item").
        from audit_core.uc03_account_statement import ndc_free_rows

        free_rows = ndc_free_rows(connection, tenant_id=tenant_id, journey_id=journey_id)
        free_notes: dict[str, list[str]] = {}
        for free in free_rows:
            free_notes.setdefault(str(free["key"]), []).append(free["text"])
        for group in groups:
            for component in group["components"]:
                if component["key"] in free_notes:
                    component["ndcNote"] = " ".join(free_notes[component["key"]])
        split_free_accessories(all_rows, discount_rows,
                               as_value=any(f["key"] == "accessories_cost" and f.get("asValue") for f in free_rows))
    _settle_grid_tier(connection, tenant_id=tenant_id, journey_id=journey_id, discount_rows=discount_rows,
                      insurance=insurance)
    for group in groups:
        group["totals"] = {
            c: _column_total([r for r in group["components"] if not r.get("partOf") and not r.get("notTaken")], c)
            for c in ("standard", "booking", "billed", "ledger", "effective", "current")
        }
    std_total, cur_total, bl_total, lg_total = (
        _column_total(counted_rows, c) for c in ("standard", "current", "billed", "ledger")
    )
    # What the booking docket offered, for information: every line it priced,
    # awaiting its bill or not -- never part of Current, Payable or a variance.
    bk_total = _column_total([r for r in all_rows if not r.get("excluded") and not r.get("partOf")], "booking")
    d_std = _column_total(standard_discounts, "entitled")
    taken_as_given = [r for r in discount_rows if r.get("takenAsGiven") and r.get("current") is not None]
    if taken_as_given:
        d_std = str(Decimal(d_std or 0) + sum((Decimal(r["current"]) for r in taken_as_given), Decimal(0)))
    d_bk, d_cur, d_bl = (_column_total(discount_rows, c) for c in ("booking", "current", "billed"))
    if statement_policy:
        # The NDC / cost sheet column's total holds only the benefits the deal counts: a
        # discount printed elsewhere only (marked * on screen) is shown, never added
        # (product owner 2026-11-04).
        d_bl = _column_total([r for r in discount_rows if r.get("current") is not None], "billed")
    # Standard net: every line at its standard and the benefits the deal
    # qualifies for. A line the masters do not price (no standard on record)
    # is taken at what is charged for it and listed, so that Variance vs
    # standard is exactly Current net less Standard net and a missing master
    # figure never reads as a variance of the whole line (2026-10-20, D-28).
    taken_as_charged = [r for r in counted_rows if r["standard"] is None and r["current"] is not None]
    if standard_unavailable:
        # No price master in force: there is no standard to compare with.
        std_total, d_std, taken_as_charged = None, None, []
    elif std_total is not None or d_std is not None:
        std_total = str(Decimal(std_total or 0) + sum((Decimal(r["current"]) for r in taken_as_charged), Decimal(0)))
    net_std, net_bk = _net(std_total, d_std), _net(bk_total, d_bk)
    if selection["counted"] and not statement_policy:
        net_cur: str | None = _invoices_net(selection, all_rows, counted_rows, discount_rows)
    else:
        net_cur = _net(cur_total, d_cur)

    # Variance vs standard is exactly Current net less Standard net, on one
    # discount set (2026-10-20, D-28).
    current_vs_standard = _minus(net_cur, net_std) if net_cur is not None and net_std is not None else None

    # What the customer owes is the current net; with none worked out it is
    # unknown, never the price master's standard (2026-11-02, Deal defect 12).
    # Until a billing document charges the vehicle's own price (the NDC, the
    # cost sheet or the vehicle invoice), what the other bills add up to is
    # no payable (live 2026-11-03: an RTO challan's Rs 10,000 stood as the
    # payable of an Rs 18.6 lakh deal; on a closed file with no vehicle bill
    # the price read "not invoiced", 0, and the payable was Rs 2,161).
    price_billed = any(r["key"] == "ex_showroom_price" and (_dec(r["current"]) or Decimal(0)) > 0
                       for r in all_rows if not r.get("excluded"))
    if statement_policy and not price_billed:
        # The deal waits for its NDC (product owner 2026-11-11: "we will wait
        # till NDC is not there"): with no vehicle price billed there is no
        # deal to set against the standard yet. Live, VJ2610-000045 read
        # Rs 30,000 above a standard of minus Rs 7,431 -- its RTO challan
        # against the scheme benefits alone.
        current_vs_standard = None
    # What the customer ledger has credited the customer with and the deal
    # sheet does not show (see _only_the_statement_gives): off what is still
    # to be received, never off the deal's net or its variance.
    ledger_discounts = sum((Decimal(r["ledgerPosted"]) for r in discount_rows
                            if r.get("ledgerPosted") and not r.get("sameAs")), Decimal(0))
    # Accessories bought beyond the NDC / cost sheet (product owner 2026-11-12:
    # "accessories add on is to be counted in the total amount to be
    # received"). Live, SHI-SS-261027-023: the NDC charges accessories of
    # Rs 5,000, the customer bought Rs 8,380 more after delivery, and the
    # customer ledger posts Rs 13,380 -- the deal showed Rs 5,000 and the
    # Rs 8,380 nowhere. The NDC alone prices the deal, so the add-on is no
    # part of the deal's lines, its standard or its variance: it is what the
    # customer ledger posts for accessories over what the NDC charges, shown
    # on the accessories line and added to what is to be received.
    accessories_add_on = _accessories_add_on(all_rows) if statement_policy and price_billed else None
    payable = ((str(Decimal(net_cur) - ledger_discounts + (accessories_add_on or Decimal(0)))
                if net_cur is not None else None) if price_billed else None)
    paid = _paid(connection, tenant_id=tenant_id, journey_id=journey_id)
    # The old vehicle the NDC takes against the price ("Exchanged vehicle",
    # or its "Trade in value" row) is paid in kind (2026-11-02, Deal defect 4).
    old_vehicle = _old_vehicle_in_kind(declared) if statement_policy else None
    # The loan as the Audit Summary counts it, so both give one balance.
    loan_view = _loan_counted(connection, tenant_id=tenant_id, journey_id=journey_id, paid=paid,
                              payable=_dec(payable), paid_without_loan=paid["receipts"] + (old_vehicle or Decimal(0)))
    loan = loan_view["amount"] or Decimal(0)
    refunds = loan_view["refunds"] or Decimal(0)
    paid_total = paid["receipts"] + loan + (old_vehicle or Decimal(0)) - refunds
    invoiced = sum(1 for r in counted_rows if r["billed"] is not None)
    view = {
        "sku": _deal_sku_block(sku, price_plan),
        # Why the Standard column has no figures (no price master in force
        # on the pricing date), else None.
        "standardUnavailable": standard_unavailable,
        "categories": groups,
        "discounts": discount_rows,
        "insurance": insurance,
        # Scrappage on the deal (2026-11-17): the Certificates of Deposit on
        # file, the rebate the RTO challan prints, the concession taken off the
        # RTO standard and the scrappage benefits given; None with no scrappage.
        "scrappage": scrappage_rule.deal_block(scrappage_facts, applied=scrappage_applied,
                                               benefits=scrappage_benefits),
        # FASTag charged by an invoice and not on the NDC (2026-11-18): in the
        # Deal from the invoice, a system remark and a HIGH observation.
        "fastagNotOnNdc": fastag_not_on_ndc,
        # The invoices on file, each with what it bills and whether it is
        # the copy counted (retail and tax alike).
        "invoices": _invoice_entries(documents, selection),
        # Credit notes on file, each with the benefit it pays: counted once,
        # as a benefit (2026-11-02; see _link_credit_notes).
        "creditNotes": credit_notes,
        # The OEM's wholesale invoice: the dealer's purchase, never Billed.
        "dealerPurchase": _dealer_purchase(selection),
        "declared": [
            {"key": key, "label": label,
             **{c: _money(v) for c, v in _columns(declared[key]).items()},
             "sources": _source_list(declared[key])}
            for key, label in _DECLARED_TOTAL_KEYS.items() if key in declared
        ],
        "summary": {
            "gross": {"standard": std_total, "booking": bk_total, "current": cur_total,
                      "billed": bl_total, "ledger": lg_total},
            "discounts": {"standard": d_std, "booking": d_bk, "current": d_cur, "billed": d_bl},
            "net": {"standard": net_std, "booking": net_bk, "current": net_cur},
            # The variance is measured on billed figures only: no booking value
            # is used to calculate one (product owner 2026-11-02), so the
            # booking comparisons are no longer worked out, and a line
            # awaiting its document has no figure to rest a variance on.
            "variance": {
                "bookingVsStandard": None,
                "currentVsStandard": current_vs_standard,
                "billedVsBooking": None,
                "awaiting": None,
            },
            "invoicedComponents": invoiced,
            # The variance is shown only once delivery has started (product
            # owner 2026-10-28); the figures stay computed so the screen and
            # the reports switch on the moment the first delivery document
            # is in.
            "deliveryStarted": delivery_has_started(connection, tenant_id=tenant_id, journey_id=journey_id),
            # Where the billed figures come from: the invoices, or (Mahindra
            # Orissa) the NDC / account statement, else the cost sheet.
            "billedSource": "ACCOUNT_STATEMENT" if statement_policy else "INVOICE",
            # The NDC copies on file of which none of the rows was read (2026-11-04):
            # the screen says so instead of showing an invoice-built Deal as the NDC's.
            "statementNotRead": _statement_not_read(connection, tenant_id=tenant_id, journey_id=journey_id)
            if statement_policy else [],
            # Documents on file with a key figure not read (2026-11-04,
            # uc03_document_key_figures): listed, never silently left out.
            "figuresNotRead": _figures_not_read(connection, tenant_id=tenant_id, journey_id=journey_id),
            # Lines awaiting their own document with no figure yet: not in
            # Current net, Standard net or Balance due.
            "awaiting": [{"key": r["key"], "label": r["label"], "document": r["awaiting"],
                          "standard": r["standard"]} for r in awaiting_unpriced],
            "awaitingDocuments": len({r["awaiting"] for r in awaiting_unpriced}),
            # Optional products no bill charges: not taken, in no total; the
            # master's price is shown for reference.
            "notTaken": [{"key": r["key"], "label": r["label"], "standard": r["standard"]} for r in not_taken],
            # True once a customer invoice is on file: current and every
            # variance are then the invoices' figures (lines awaiting their
            # own document excepted).
            "invoiceIsSourceOfTruth": invoice_on_file,
            "vehicleInvoiceOnFile": vehicle_on_file,
            "invoiceNetPayable": _money(selection["netPayable"]),
            "saleValue": _money(sale_value),
            "components": len(counted_rows),
            # Lines with no standard on record, taken in the standard at what
            # is charged for them.
            "standardTakenAsCharged": [r["key"] for r in taken_as_charged] if net_std is not None else [],
            "paid": {"receipts": str(paid["receipts"]), "loan": str(loan),
                     "loanSource": loan_view["source"], "loanWithoutReceipt": loan_view["withoutReceipt"],
                     "loanUnknown": loan_view["unknown"], "loanInReceipts": loan_view["inReceipts"],
                     "refunds": str(refunds) if refunds else None,
                     "oldVehicle": str(old_vehicle) if old_vehicle is not None else None,
                     "total": str(paid_total)},
            "payable": payable,
            # Discounts the customer ledger posts that the NDC / cost sheet does
            # not show: taken off the payable above (2026-11-11), else None.
            "ledgerDiscounts": str(ledger_discounts) if ledger_discounts else None,
            # Accessories the customer ledger posts over what the NDC / cost
            # sheet charges: in the payable above (2026-11-12), else None.
            "accessoriesAddOn": str(accessories_add_on) if accessories_add_on else None,
            # A financed deal whose loan is not on file has no balance yet:
            # it would be the loan itself, not a shortfall (as the Summary).
            "balanceDue": None if loan_view["unknown"] else _minus(payable, paid_total),
        },
    }
    # The one judgment of every discount line (product owner 2026-11-29): written on
    # the row here, read by the Deal's tag and the Audit Summary; the Excess Discount
    # list and its task judge this same Deal with the same function.
    from audit_core import uc03_discount_given as discount_given

    in_doubt: dict[str, str] = {}
    if statement_policy:
        from audit_core.uc03_statement_totals import charges_in_doubt

        in_doubt = charges_in_doubt(connection, tenant_id=tenant_id, journey_id=journey_id)
    discount_given.stamp(view, in_doubt)
    view["flagged"] = sum(1 for r in counted_rows + discount_rows if r["flags"])
    return view


# ---------------------------------------------------------------------------
# deal(), stage 1: what is on file.


def _commercial_lines(connection: Connection, params: dict[str, Any]) -> list[Any]:
    return connection.execute(
        text(
            """
            SELECT component_key, standard_amount, actual_amount, actual_source_kind, source_reference
            FROM auditcore.commercial_lines WHERE tenant_id=:t AND journey_id=:j
            """
        ),
        params,
    ).mappings().all()


def _discount_applications(connection: Connection, params: dict[str, Any]) -> list[Any]:
    # The Deal is built several times in one worker job: read once per job (audit_core.job_reads).
    return job_reads.rows(
        connection,
        (
            """
            SELECT da.discount_key, da.standard_eligible_amount, da.actual_discount_amount,
                   da.eligibility_result, da.evidence_status, da.actual_source_kind, da.discount_scheme_version_id,
                   -- What the reconciliation last worked out. On a row an invoice or the account
                   -- statement owns it is kept under "reconciliation" (_write_discount_row); the
                   -- top-level copy there is whatever an earlier run left, possibly another month's
                   -- grid (live 2026-11-11: 18 such rows named the first September grid on October
                   -- deals, and 9 unclaimed ones had no top-level grid at all).
                   CASE WHEN da.details->'reconciliation' IS NOT NULL
                        THEN da.details->'reconciliation'->>'potentialAmount'
                        ELSE da.details->>'potentialAmount' END AS potential_amount,
                   CASE WHEN da.details->'reconciliation' IS NOT NULL
                        THEN da.details->'reconciliation'->'grid'->>'buffer'
                        ELSE da.details->'grid'->>'buffer' END AS grid_buffer,
                   -- The grid tier the dealer discount was judged at and the tiers of its grid
                   -- line, so a dealer discount within a higher tier reads "over unless insurance
                   -- / EW was in-house", not excess (product owner 2026-11-14).
                   CASE WHEN da.details->'reconciliation' IS NOT NULL
                        THEN da.details->'reconciliation'->'grid'->>'tier'
                        ELSE da.details->'grid'->>'tier' END AS grid_tier,
                   CASE WHEN da.details->'reconciliation' IS NOT NULL
                        THEN da.details->'reconciliation'->'grid'->'tiers'
                        ELSE da.details->'grid'->'tiers' END AS grid_tiers,
                   ds.scheme_code, ds.scheme_name, ds.scheme_category,
                   dsv.version_no AS scheme_version, dsv.effective_from, dsv.effective_to,
                   dsv.combinability_code
            FROM auditcore.discount_applications da
            LEFT JOIN auditcore.discount_scheme_versions dsv
              ON dsv.tenant_id=da.tenant_id AND dsv.discount_scheme_version_id=da.discount_scheme_version_id
            LEFT JOIN auditcore.discount_schemes ds
              ON ds.tenant_id=dsv.tenant_id AND ds.discount_scheme_id=dsv.discount_scheme_id
            WHERE da.tenant_id=:t AND da.journey_id=:j
            ORDER BY da.discount_key, da.discount_application_id
            """
        ),
        params,
    )


def _deal_sku(connection: Connection, params: dict[str, Any]) -> Any:
    found = job_reads.rows(
        connection,
        (
            """
            SELECT pl.price_list_name, plv.version_no, plv.effective_from,
                   jp.model_name_snapshot AS model, jp.variant_name_snapshot AS variant,
                   jp.colour_name_snapshot AS colour, jp.selection_status, jp.selection_method,
                   jp.vehicle_category, sku.sku_code, pm.model_name AS sku_model, pv.variant_name AS sku_variant
            FROM auditcore.journeys j
            LEFT JOIN auditcore.price_list_versions plv
              ON plv.tenant_id=j.tenant_id AND plv.price_list_version_id=j.price_list_version_id
            LEFT JOIN auditcore.price_lists pl
              ON pl.tenant_id=plv.tenant_id AND pl.price_list_id=plv.price_list_id
            LEFT JOIN auditcore.journey_products jp
              ON jp.tenant_id=j.tenant_id AND jp.journey_id=j.journey_id
            LEFT JOIN auditcore.product_skus sku ON sku.product_sku_id=jp.product_sku_id
            LEFT JOIN auditcore.product_models pm ON pm.model_id=sku.model_id
            LEFT JOIN auditcore.product_variants pv ON pv.variant_id=sku.variant_id
            WHERE j.tenant_id=:t AND j.journey_id=:j
            """
        ),
        params,
    )
    return found[0] if found else None


def _standard_unavailable(price_plan: dict[str, Any] | None) -> Any:
    """Only "no price master in force on <date>" blanks the Standard column:
    with no booking date yet there is no pricing date to judge by, and the
    header carries the reason (merge of #468, review M2)."""
    return (
        price_plan.get("reason")
        if price_plan and price_plan.get("plan") is None and price_plan.get("onDate") is not None
        else None
    )


def _proof_on_file(connection: Connection, params: dict[str, Any]) -> set[str]:
    from audit_core.uc03_vehicle_rc import new_vehicle_rc_sql

    return {
        str(r["document_type_key"]) for r in job_reads.rows(
            connection,
            (
                """
                SELECT DISTINCT e.document_type_key FROM auditcore.evidence e
                WHERE e.tenant_id=:t AND e.journey_id=:j AND e.association_status='ACTIVE'
                  AND e.document_type_key IS NOT NULL
                  -- the car sold's own RC proves no exchange (uc03_vehicle_rc)
                  AND NOT """ + new_vehicle_rc_sql("e") + """
                """
            ),
            params,
        )
    }


def _deal_sku_block(sku: Any, price_plan: dict[str, Any] | None) -> dict[str, Any]:
    return {
        **_sku_header(sku, price_plan),
        "skuCode": sku["sku_code"] if sku else None,
        # The matched SKU's own model and variant (the price master's names);
        # the documents' wording beside them. Live 2026-11-02 (Balabhadra
        # Dash): the header showed "XUV 3XO AX5", a misreading of the
        # dealer's sheet, while the deal was priced as the XEV 9S it is.
        "model": (sku.get("sku_model") or sku["model"]) if sku else None,
        "variant": (sku.get("sku_variant") or sku["variant"]) if sku else None,
        "documentModel": sku["model"] if sku else None,
        "documentVariant": sku["variant"] if sku else None,
        "colour": sku["colour"] if sku else None,
        "category": sku["vehicle_category"] if sku else None,
        "resolution": sku["selection_status"] if sku else None,
        "method": sku["selection_method"] if sku else None,
    }


# ---------------------------------------------------------------------------
# deal(), stage 2: which document stands in which column.


def _standing_copies(
    connection: Connection, *, tenant_id: str, journey_id: UUID, sources: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The dealer's books' figures as they stand now (uc03_account_statement.
    standing_figures): each NDC, cost-sheet, settlement or Tally-ledger figure
    stands from the copy the statement sync takes it from today (several
    copies on file: 2026-11-02, Deal defect 15 -- the copies-differ task lists
    the others), and a figure an earlier reading recorded that today's
    reading no longer gives leaves the Deal (2026-11-03: source rows are
    never deleted, so a re-read left its first reading's figures behind)."""
    books = {_norm_type(t) for t in (*_LEDGER_SOURCES, *_QUOTE_SOURCES, _SETTLEMENT_TYPE, TALLY_LEDGER_TYPE)}
    if not any(_norm_type(s["source_document_type"]) in books for s in sources):
        return sources
    from audit_core.uc03_account_statement import COST_SHEET_KEYS, standing_figures

    # Benefit keys are recorded in lower case (the statement reads them in
    # upper case): compared without case.
    standing = {_norm_type(t): {(k.upper(), c.lower()): d for (k, c), d in figures.items()}
                for t, figures in standing_figures(connection, tenant_id=tenant_id, journey_id=journey_id).items()}
    kept = []
    for s in sources:
        kind = _norm_type(s["source_document_type"])
        if kind in standing and not (kind in _QUOTE_NORM and str(s["component_key"]).lower() not in COST_SHEET_KEYS):
            key = (str(s["line_kind"]).upper(), str(s["component_key"]).lower())
            document_id = str(s["source_document_id"]).lower() if s.get("source_document_id") else None
            if key not in standing[kind] or (standing[kind][key] or "").lower() != (document_id or ""):
                continue
        kept.append(s)
    return kept


def _fastag_from_invoice(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """FASTag the NDC does not charge but an invoice does (product owner
    2026-11-18: "if fasttag is not in NDC but in Tally Invoice ... those
    conditional rules are only to be executed when NDC has been uploaded and
    tally or any other invoice comes in ... add to deal and audit summary and
    make remarks in system that NDC doesnt has fasttag and mark this as
    transaction with observation level as high").

    Called only with the NDC read. The FASTag line takes the invoices' figure
    (a DMS / Tally invoice read for it), else what the Tally customer ledger
    posts for it ("FAST TAG (SALES)" is the Tally sales invoice), as its charge.
    The one exception to "the NDC alone prices the deal": no other line is
    priced from an invoice or the ledger. Returns what it found, else None."""
    row = next((r for r in rows if r["key"] == "fastag_amount" and not r.get("partOf")), None)
    if row is None or (_dec(row.get("billed")) or Decimal(0)) > 0:
        return None
    # The same rupees the NDC charges under another name (SHI-SS-261027-010:
    # the NDC's "RSA" row struck out with "Fastag 600" over it, beside the
    # ledger's FASTag 600) are not a second charge.
    # (UTK-SW-261110-004: one NDC copy reads the 600 as "Handling charges").
    charged_elsewhere = {_dec(r.get("billed")) for r in rows
                         if r is not row and not r.get("partOf") and _dec(r.get("billed"))}
    for column, source in (("invoiced", "invoice"), ("ledger", "Tally invoice (customer ledger)")):
        amount = _dec(row.get(column))
        # A FASTag costs at most Rs 600 (2026-11-18): more is not a FASTag.
        from audit_core.uc03_account_statement import FASTAG_MAX

        if amount is not None and 0 < amount <= FASTAG_MAX and amount not in charged_elsewhere:
            row["billed"], row["billedFrom"] = _money(amount), "invoice" if column == "invoiced" else "ledger"
            row["flags"] = [*row["flags"], "FASTAG_NOT_ON_NDC"]
            row["fastagNotOnNdc"] = {"amount": str(amount), "source": source}
            return {"amount": str(amount), "source": source}
    return None


def _statement_policy_sources(
    documents: list[dict[str, Any]], sources: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Under the account-statement policy the statement's rows go in their own
    column, first among the billing documents; with no statement form, the
    cost sheet stands in for the lines the ERP settlement printout does not
    give. Every invoice on file is read as well (product owner 2026-11-02:
    any line item a billing document carries counts, and the other documents
    verify it): an invoice's figure stands on a line, or a benefit, the
    statement does not print, and is checked against the statement's where
    both do (deal(), _component_row, _benefit_row)."""
    sources = [
        {**s, "source_document_type": _STATEMENT_COLUMN_TYPE}
        if _norm_type(s["source_document_type"]) in _LEDGER_NORM else s
        for s in sources if not is_invoice_type(s["source_document_type"])
    ]
    if any(s["source_document_type"] == _STATEMENT_COLUMN_TYPE for s in sources):
        # A statement form is the Deal's figures; the settlement printout
        # does not add to it.
        sources = [s for s in sources if _norm_type(s["source_document_type"]) != _norm_type(_SETTLEMENT_TYPE)]
    else:
        settled = {str(s["component_key"]) for s in sources
                   if _norm_type(s["source_document_type"]) == _norm_type(_SETTLEMENT_TYPE)}
        sources = [
            {**s, "source_document_type": _COST_SHEET_STANDIN_TYPE}
            if _norm_type(s["source_document_type"]) in _QUOTE_NORM and s["line_kind"] == "COMMERCIAL"
            and str(s["component_key"]) not in settled else s
            for s in sources
        ]
    # The statement prints the whole RTO amount as one figure: it stands on
    # "Road tax + registration", set against the challan's total, never on the
    # challan's registration part (2026-11-02, Deal defect 8).
    return documents, [
        {**s, "component_key": _RTO_COMBINED}
        if s["line_kind"] == "COMMERCIAL" and str(s["component_key"]) == "registration_charges"
        and _norm_type(s["source_document_type"]) in _STATEMENT_NORM else s
        for s in sources
    ]


def _without_read_invoices(sources: list[dict[str, Any]], selection: dict[str, Any]) -> list[dict[str, Any]]:
    """A document read by deal_invoices supersedes its own materialised rows;
    the wholesale invoice is the dealer's purchase and never a customer line."""
    read_ids = {str(r["documentId"]) for g in selection["groups"] for r in g["copies"]}
    return [
        s for s in sources
        if str(s.get("source_document_id") or "") not in read_ids
        and _norm_type(s["source_document_type"]) != _norm_type("wholesale_invoice")
    ]


def _invoices_on_file(
    sources: list[dict[str, Any]], selection: dict[str, Any], *, statement_policy: bool,
) -> tuple[bool, set[str]]:
    """Whether the deal's bill is on file, and which invoice families are.
    The moment any customer invoice is on file it is the deal's source of
    truth (decision 2026-10-20). The wholesale invoice does not switch it."""
    legacy_invoice_types = {
        _norm_type(s["source_document_type"]) for s in sources
        if _norm_type(s["source_document_type"]) in _CUSTOMER_INVOICE_NORM
    }
    invoice_on_file = bool(selection["counted"]) or bool(legacy_invoice_types)
    families = set(selection["families"])
    if statement_policy:
        # The dealer's statement (NDC, cost sheet in its place, settlement) is
        # the deal's bill, and the only one (product owner 2026-11-11: "NDC has
        # to come and there is no escape route for it"): until it is on file
        # every line waits for it, whatever invoices or ledger are; once it is,
        # a line it does not carry is not billed rather than awaited
        # (2026-11-02). The vehicle is billed when the statement prices it,
        # never because a vehicle invoice is on file.
        statement_rows = [s for s in sources if _norm_type(s["source_document_type"]) in _STATEMENT_NORM]
        invoice_on_file = bool(statement_rows)
        families.discard(FAMILY_VEHICLE)
        if any(str(s["component_key"]) == "ex_showroom_price" for s in statement_rows):
            families.add(FAMILY_VEHICLE)
        return invoice_on_file, families
    for kind in legacy_invoice_types:
        family = _legacy_invoice_family(kind)
        if family is not None:
            families.add(family)
    return invoice_on_file, families


def _legacy_invoice_family(kind: str) -> str | None:
    if kind in _VEHICLE_NORM:
        return FAMILY_VEHICLE
    if kind.startswith("accessoryinvoice"):
        return FAMILY_ACCESSORY
    if kind == "ewinvoice":
        return FAMILY_EXTENDED_WARRANTY
    if kind == "rsainvoice":
        return FAMILY_RSA
    return None


def _normalised_sources(sources: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, list[Any]]]:
    """Every source row onto (kind, key): discount-like commercial fields fold
    onto their scheme benefit, declared totals are set apart."""
    declared: dict[str, list[Any]] = {}
    normalised: list[dict[str, Any]] = []
    for s in sources:
        raw = str(s["component_key"])
        if raw.lower() in _DECLARED_TOTAL_KEYS:
            declared.setdefault(raw.lower(), []).append(s)
            continue
        if s["line_kind"] == "DISCOUNT" and raw.lower() in _DECLARED_DISCOUNT_KEYS:
            # The booking form's declared total discount (legacy key "TOTAL")
            # is the sum of the discounts listed beside it, never one of them.
            declared.setdefault("discount_amount", []).append(s)
            continue
        benefit = _benefit_key(raw)
        if s["line_kind"] == "DISCOUNT":
            normalised.append({**s, "line_kind": "DISCOUNT", "component_key": benefit or canonical_discount_key(raw)})
        elif benefit:
            normalised.append({**s, "line_kind": "DISCOUNT", "component_key": benefit})
        else:
            normalised.append(dict(s))
    return normalised, declared


def _invoice_sources(selection: dict[str, Any]) -> list[dict[str, Any]]:
    """The invoices' own lines and discounts, one source entry per copy."""
    out: list[dict[str, Any]] = []
    for group in selection["groups"]:
        if group["family"] not in CUSTOMER_FAMILIES:
            continue
        for reading in group["copies"]:
            out.extend(_reading_sources(reading, standing=group["counted"] and reading is group["representative"]))
    return out


def _reading_sources(reading: dict[str, Any], *, standing: bool) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for component, amount in reading["lines"].items():
        out.append({
            "line_kind": "COMMERCIAL", "component_key": component, "source_document_type":
            reading["documentType"], "amount": amount, "source_document_id": reading["documentId"],
            "invoice_number": reading["number"], "counted": standing,
        })
    for key, entry in reading["discounts"].items():
        out.append({
            "line_kind": "DISCOUNT", "component_key": key, "source_document_type": reading["documentType"],
            "amount": entry["amount"] if entry["amount"] is not None else entry["printed"],
            "printed": entry["printed"], "source_document_id": reading["documentId"],
            "invoice_number": reading["number"], "counted": standing,
        })
    return out


# ---------------------------------------------------------------------------
# deal(), stage 3: one row per charge.


def _component_groups(
    lines: list[Any], sources: list[dict[str, Any]], invoice_sources: list[dict[str, Any]],
    selection: dict[str, Any], disagreeing: set[str], *, statement_policy: bool, invoice_on_file: bool,
    on_file: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    by_line = {
        str(r["component_key"]): r for r in lines
        if str(r["component_key"]).lower() not in _DECLARED_TOTAL_KEYS and not _benefit_key(str(r["component_key"]))
    }
    commercial_keys = set(by_line) | {
        str(s["component_key"]) for s in sources if s["line_kind"] == "COMMERCIAL"
    } | set(selection["lines"])
    categories: dict[str, list[dict[str, Any]]] = {code: [] for code, _ in _CATEGORIES}
    for key in commercial_keys:
        row = _component_row(
            key, by_line.get(key), sources, invoice_sources, selection, disagreeing, statement_policy=statement_policy,
            on_file=on_file,
        )
        categories[component_category(key)].append(row)

    categories["REGISTRATION"] = _fold_registration(categories["REGISTRATION"], invoice_on_file=invoice_on_file)

    order = list(_COMPONENT_LABELS)
    groups = []
    for code, label in _CATEGORIES:
        rows = sorted(categories[code], key=lambda r: (order.index(r["key"]) if r["key"] in order else 99, r["label"]))
        if rows:
            groups.append({"code": code, "label": label, "components": rows})
    return groups


def _component_row(
    key: str, line: Any, sources: list[dict[str, Any]], invoice_sources: list[dict[str, Any]],
    selection: dict[str, Any], disagreeing: set[str], *, statement_policy: bool,
    on_file: frozenset[str] | None = None,
) -> dict[str, Any]:
    per_source = [s for s in sources if s["line_kind"] == "COMMERCIAL" and s["component_key"] == key]
    own = [s for s in invoice_sources if s["line_kind"] == "COMMERCIAL" and s["component_key"] == key]
    # MAHINDRA ORISSA: THE NDC PRICES THE DEAL, NOTHING ELSE DOES (product owner
    # 2026-11-11: "NDC has to come and there is no escape route for it ... we
    # will wait till NDC is not there ... Invoice and customer ledger will be
    # used to tally the total payments only"). Under the statement policy an
    # invoice and the Tally customer ledger never set a line's charge: the
    # invoices' figure stands beside the line (``invoiced``: every accessory
    # invoice added up, "it could be multiple ... sum up all accessories
    # invoice") and the ledger's posting in the ledger column, both as checks.
    # A line the NDC / cost sheet does not give waits for it. (Live,
    # VJ2610-000045: with no NDC row read the ex-showroom stood from the
    # invoice without the invoice's own discount, and the accessories from a
    # ledger posting two of four invoices.) The policy and the RTO challan
    # still show what the insurer and the RTO charged.
    tally = _norm_type(TALLY_LEDGER_TYPE)
    pricing = [s for s in per_source if not statement_policy or _norm_type(s["source_document_type"]) != tally]
    cols = _columns(pricing)
    if statement_policy and cols["ledger"] is None:
        cols["ledger"] = next((s["amount"] for s in sorted(per_source, key=_source_order)
                               if _norm_type(s["source_document_type"]) == tally and s["amount"] is not None), None)
    billed_from = None
    invoiced = selection["lines"].get(key)
    statement_charge = statement_policy and any(
        _norm_type(s["source_document_type"]) in _STATEMENT_NORM and _dec(s["amount"]) is not None for s in per_source)
    if invoiced is not None and not statement_policy:
        # Each invoice bills its own lines; distinct invoices add up,
        # copies of one invoice count once (R2).
        cols["billed"], billed_from = invoiced, "invoice"
    elif cols["billed"] is not None:
        # Under the statement policy the NDC's figure is what was charged;
        # the add-on invoices (accessories, EW, RSA) stand beside it as what
        # was invoiced (product owner 2026-11-02).
        billed_from = "document"
    standard = line["standard_amount"] if line else None
    effective_source = None
    if line and line["source_reference"]:
        effective_source, billed_from = _place_canonical_value(
            line, cols, billed_from, statement_policy=statement_policy, on_file=on_file)
    flags = _flags("COMMERCIAL", standard, cols["booking"], cols["billed"], cols["ledger"])
    # Two billing documents disagree: copies of one invoice (DMS and
    # Tally), or a non-invoice document (cover note) against what the
    # invoices bill. Distinct invoices are added, never compared.
    other_billed = {_dec(s["amount"]) for s in pricing
                    if _column_for(s["source_document_type"]) == "billed" and _dec(s["amount"]) is not None}
    if (len(other_billed) > 1 or key in disagreeing
            or (billed_from == "invoice" and other_billed and other_billed != {_dec(cols["billed"])})):
        flags.append("INVOICES_DISAGREE")
    # The NDC charges less than the invoices bill on the accessories line when
    # part of them is given free; on any other add-on the two must agree.
    invoiced_beside = invoiced if statement_policy and invoiced is not None else None
    if (invoiced_beside is not None and cols["billed"] is not None and key not in _ADDON_COMPONENTS["accessories"]
            and abs(_dec(invoiced_beside) - _dec(cols["billed"])) > _RTO_TOLERANCE
            and "INVOICES_DISAGREE" not in flags):
        flags.append("INVOICES_DISAGREE")
    free_by_invoice = (_dec(invoiced_beside) - _dec(cols["billed"])
                       if invoiced_beside is not None and cols["billed"] is not None
                       and key in _ADDON_COMPONENTS["accessories"] else None)
    # Charged on the dealer's statement and on no other document (product owner
    # 2026-11-11: "anything on NDC / cost sheet if mentioned need not be on
    # invoice ... we can make it a comment but not any hard enforcement"): the
    # statement's figure is the charge, and the row says so -- no task.
    statement_only = bool(
        statement_charge and invoiced is None and not own and _line_document(key) != "VEHICLE" and not any(
            _column_for(s["source_document_type"]) == "billed" and _dec(s["amount"]) is not None
            and _norm_type(s["source_document_type"]) not in _DEALER_BOOKS_NORM for s in pricing))
    return {
        "key": key,
        "label": component_label(key),
        "opted": None,
        "standard": _money(standard),
        "booking": _money(cols["booking"]),
        "billed": _money(cols["billed"]),
        "billedFrom": billed_from,
        "ledger": _money(cols["ledger"]),
        "quote": _money(cols["quote"]),
        "effective": _money(line["actual_amount"]) if line and not _off_file(line, on_file) else None,
        "effectiveSource": effective_source,
        "variance": None,
        "bookingVsBilled": None,
        "flags": flags,
        "sources": _source_list(per_source + own),
        # What the add-on invoices bill for the line when the NDC's charge is
        # the billed figure, and (accessories) the part of it not charged.
        "invoiced": _money(invoiced_beside),
        "freeByInvoice": _money(free_by_invoice) if free_by_invoice is not None and free_by_invoice > 0 else None,
        "statementOnly": statement_only,
    }


def _accessories_add_on(rows: list[dict[str, Any]]) -> Decimal | None:
    """What the customer ledger posts for accessories over what the NDC / cost
    sheet charges for them, across the accessories lines together (the ledger
    posts one accessories amount; the NDC may charge a kit and accessories on
    two lines). Marks the line carrying the posting (``addOn``); a line it
    covers is no longer "invoiced but not on the NDC". None when the ledger
    posts no accessories or no more than the NDC charges."""
    lines = [r for r in rows if r["key"] in _ADDON_COMPONENTS["accessories"]
             and not r.get("partOf") and not r.get("excluded")]
    posted = [r for r in lines if _dec(r.get("ledger")) is not None]
    if not posted:
        return None
    charged = sum((_dec(r.get("billed")) or Decimal(0) for r in lines), Decimal(0))
    add_on = sum((_dec(r["ledger"]) for r in posted), Decimal(0)) - charged
    if add_on <= _RTO_TOLERANCE:
        return None
    carrier = posted[0]
    carrier["addOn"] = _money(add_on)
    carrier["freeByInvoice"] = None  # charged in the ledger, so not given free
    carrier["flags"] = [f for f in carrier["flags"] if f != "NOT_ON_STATEMENT"]
    return add_on


def _off_file(line: Any, on_file: frozenset[str] | None) -> bool:
    """The canonical line's value came from a document no longer on this
    booking (voided, replaced, moved to another booking)."""
    document_id = str(line["source_reference"] or "").partition(":")[2].lower()
    return on_file is not None and bool(_UUID_TEXT.fullmatch(document_id)) and document_id not in on_file


_UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _documents_on_file(connection: Connection, params: dict[str, Any]) -> frozenset[str]:
    """The documents on this booking now: ACTIVE evidence (a voided, replaced
    or moved document is not)."""
    return frozenset(
        str(r[0]).lower() for r in connection.execute(
            text(
                """
                SELECT DISTINCT di_document_id FROM auditcore.evidence
                WHERE tenant_id=:t AND journey_id=:j AND association_status='ACTIVE'
                  AND di_document_id IS NOT NULL
                """
            ),
            params,
        ).all()
    )


def _place_canonical_value(
    line: Any, cols: dict[str, Any], billed_from: str | None, *, statement_policy: bool,
    on_file: frozenset[str] | None = None,
) -> tuple[str | None, str | None]:
    """The canonical line already knows which document set its value; a
    source table written before that document was recorded still shows it in
    the right column -- unless that document is an invoice, or is no longer on
    this booking (voided, replaced by a newer upload, moved to another
    booking): live 2026-11-02, a superseded booking docket's misread TCS of
    Rs 9,99,901 stood on D Hari Prasad's Deal, and 285 figures on about 155
    bookings came from documents no longer on file. Returns the label of that
    document and where Billed now comes from."""
    if _off_file(line, on_file):
        return None, billed_from
    effective_type = str(line["source_reference"]).split(":")[0]
    if statement_policy and _norm_type(effective_type) in _LEDGER_NORM:
        effective_type = _STATEMENT_COLUMN_TYPE
    column = _column_for(effective_type)
    # The statement's whole RTO figure stands on "Road tax + registration"
    # (see _statement_policy_sources), never again on one of its parts.
    statement_rto_part = (statement_policy and str(line["component_key"]) in _RTO_PARTS
                          and _norm_type(effective_type) in _STATEMENT_NORM | _QUOTE_NORM)
    if (line["actual_amount"] is not None and cols[column] is None and not statement_rto_part
            and _norm_type(effective_type) not in _ALL_INVOICE_NORM):
        cols[column] = line["actual_amount"]
        if column == "billed":
            billed_from = "document"
    return _document_label(effective_type), billed_from


def _mark_insurance(groups: list[dict[str, Any]], *, self_insured: bool) -> None:
    for group in groups:
        if group["code"] != "INSURANCE":
            continue
        group["excluded"] = self_insured
        for row in group["components"]:
            row["excluded"] = self_insured
            # Insurance is optional too: Inhouse (opted in, the default)
            # or Self (opted out), as the PC confirms it.
            row["opted"] = {"taken": not self_insured, "source": "insurance"}


# The RTO's hypothecation (HP) fee on a financed car, which the price
# master's RTO figure leaves out (product owner 2026-11-04: 74 journeys were
# Rs 1,500 above the standard, each a financed car).
_TCS_TOLERANCE = Decimal(100)
_HYPOTHECATION_FEE = Decimal(os.environ.get("P2_RTO_HYPOTHECATION_FEE", "1500"))


def _financed(connection: Connection, *, tenant_id: str, journey_id: UUID) -> bool:
    """The deal is financed: the finance rule (uc03_finance_rule) keeps a
    finance record exactly while a current document proves the loan."""
    return bool(connection.execute(
        text("SELECT EXISTS (SELECT 1 FROM auditcore.finance_records WHERE tenant_id=:t AND journey_id=:j)"),
        {"t": tenant_id, "j": journey_id},
    ).scalar_one())


def _hypothecation_on_rto(all_rows: list[dict[str, Any]]) -> None:
    """A financed car's RTO standard is the price master's RTO plus the
    hypothecation fee, on the one RTO row that carries the standard."""
    rto = next((r for key in (_RTO_COMBINED, *_RTO_PARTS) for r in all_rows
                if r["key"] == key and not r.get("partOf") and r.get("standard") is not None), None)
    if rto is None:
        return
    rto["standard"] = _money(_dec(rto["standard"]) + _HYPOTHECATION_FEE)
    rto["standardBasis"] = f"the price master's RTO plus the hypothecation fee of Rs {_HYPOTHECATION_FEE} (financed)"


def _tcs_at_one_percent(all_rows: list[dict[str, Any]]) -> None:
    """The TCS standard: 1% of the ex-showroom price billed, nothing on a car
    of Rs 9,99,999 or less (product owner 2026-11-04: "TCS is always 1% of
    exshowroom ... for the cars with ex showroom price more than Rs 999999")."""
    vehicle = next((r for r in all_rows if r["key"] == "ex_showroom_price"), None)
    price = _dec(vehicle.get("billed")) if vehicle else None
    if price is None:
        return
    for row in all_rows:
        # the TCS standard needs no price master (product owner 2026-11-04)
        if row["key"] != "tcs_amount":
            continue
        due = (price * _TCS_RATE_PERCENT / 100).quantize(Decimal("0.01")) if price > _TCS_FREE_UP_TO else Decimal(0)
        row["standard"] = _money(due)
        row["standardBasis"] = (f"{_TCS_RATE_PERCENT}% of the ex-showroom price {price}" if price > _TCS_FREE_UP_TO
                                else f"ex-showroom price {price}: no TCS up to Rs {_TCS_FREE_UP_TO}")


# ---------------------------------------------------------------------------
# deal(), stage 4: one row per benefit.


def _benefit_rows(
    discounts: list[Any], sources: list[dict[str, Any]], invoice_sources: list[dict[str, Any]],
    selection: dict[str, Any], disagreeing: set[str], *, proof_on_file: set[str], vehicle_on_file: bool,
) -> list[dict[str, Any]]:
    # One deal-sheet row per benefit: the row carrying the scheme
    # entitlement wins over a legacy booking-form row of the same benefit
    # (2026-10-20, D-26: "EXCHANGE" sorted before "EXCHANGE_BONUS" and hid
    # the entitlement).
    by_discount: dict[str, dict[str, Any]] = {}
    for row in sorted(
        discounts,
        key=lambda r: (r["standard_eligible_amount"] is None and r["discount_scheme_version_id"] is None,
                       canonical_discount_key(str(r["discount_key"])) != str(r["discount_key"]).upper(),
                       str(r["discount_key"])),
    ):
        by_discount.setdefault(canonical_discount_key(str(row["discount_key"])), dict(row))
    discount_keys = set(by_discount) | {str(s["component_key"]) for s in sources if s["line_kind"] == "DISCOUNT"} | set(
        selection["discounts"])
    d_order = list(_DISCOUNT_LABELS)
    return [
        _benefit_row(key, by_discount.get(key) or {}, sources, invoice_sources, selection, disagreeing,
                      proof_on_file=proof_on_file, vehicle_on_file=vehicle_on_file)
        for key in sorted(discount_keys, key=lambda k: (d_order.index(k) if k in d_order else 99, k))
    ]


def _benefit_row(
    key: str, row: dict[str, Any], sources: list[dict[str, Any]], invoice_sources: list[dict[str, Any]],
    selection: dict[str, Any], disagreeing: set[str], *, proof_on_file: set[str], vehicle_on_file: bool,
) -> dict[str, Any]:
    per_source = [s for s in sources if s["line_kind"] == "DISCOUNT" and s["component_key"] == key]
    own = [s for s in invoice_sources if s["line_kind"] == "DISCOUNT" and s["component_key"] == key]
    cols = _columns(per_source)
    billed_from = None
    printed = None
    invoiced_discount = selection["discounts"].get(key)
    # The dealer's statement (NDC / account statement, cost sheet, settlement)
    # stands before the invoice when both give the benefit; the invoice then
    # checks it (product owner 2026-11-02: NDC, cost sheet, customer ledger,
    # then the invoice).
    on_statement = any(_norm_type(s["source_document_type"]) in _DEALER_BOOKS_NORM and _dec(s["amount"]) is not None
                       for s in per_source)
    invoice_disagrees = False
    if invoiced_discount is not None and not on_statement:
        # GST-inclusive, as the price list quotes it; the printed
        # pre-GST figure is kept beside it (R1).
        cols["billed"], billed_from = invoiced_discount["amount"], "invoice"
        printed = invoiced_discount["printed"]
    elif cols["billed"] is not None:
        billed_from = "document"
        invoice_disagrees = (invoiced_discount is not None and invoiced_discount["amount"] is not None
                             and abs(_dec(invoiced_discount["amount"]) - _dec(cols["billed"])) > _RTO_TOLERANCE)
    entitled = _discount_entitled(key, row)
    proof_type = CONDITIONAL_DISCOUNT_EVIDENCE_DOCUMENT.get(key)
    return {
        "key": key,
        "label": discount_label(key),
        "opted": _opted(cols["billed"], cols["booking"], invoiced=vehicle_on_file),
        "scheme": {
            "code": row.get("scheme_code"),
            "name": row.get("scheme_name"),
            "category": row.get("scheme_category"),
            "version": row.get("scheme_version"),
            "validFrom": row.get("effective_from"),
            "validTo": row.get("effective_to"),
            "combinability": row.get("combinability_code"),
        } if row.get("scheme_code") else None,
        "eligibility": row.get("eligibility_result"),
        # What the master gives a benefit the reconciliation saw as unclaimed
        # (the scheme's amount, the grid's buffer): its entitlement when the
        # Deal finds it given on another document (2026-11-06,
        # uc03_discount_given.entitled).
        "potential": _money(row.get("potential_amount") if row.get("potential_amount") is not None
                            else row.get("grid_buffer")) if row.get("eligibility_result") == "ELIGIBLE_UNCLAIMED"
        else None,
        "evidenceStatus": row.get("evidence_status"),
        **({"grid": _grid_tiers(row)} if key == "ADDITIONAL_DISCOUNT" and _grid_tiers(row) else {}),
        "proof": {
            "documentType": proof_type,
            "document": _document_label(proof_type),
            "onFile": proof_type in proof_on_file,
        } if proof_type else None,
        "entitled": _money(entitled),
        "booking": _money(cols["booking"]),
        "billed": _money(cols["billed"]),
        "billedPrinted": _money(printed),
        "billedFrom": billed_from,
        "ledger": _money(cols["ledger"]),
        "effective": _money(row.get("actual_discount_amount")),
        "variance": None,
        "flags": _flags("DISCOUNT", entitled, cols["booking"], cols["billed"], cols["ledger"]) + (
            ["INVOICES_DISAGREE"] if key in disagreeing or invoice_disagrees else []),
        "sources": _source_list(per_source + own),
    }


def _settle_grid_tier(connection: Connection, *, tenant_id: str, journey_id: UUID,
                      discount_rows: list[dict[str, Any]], insurance: dict[str, Any]) -> None:
    """A dealer discount judged at the grid's base tier whose insurance the
    documents show was not in-house: nothing is left for a higher tier to
    depend on, so the row carries why (``grid.insuranceNotInhouse``) and the
    Excess Discount check reads it as excess, not "over unless in-house".

    Product owner 2026-11-26 ("excess discount given Rs 2000, not in the excess
    discount list"): UTK-SR-261030-001 gave "Other Discount" Rs 7,000 on a MAXX
    City (base Rs 5,000, with insurance Rs 7,000). Its NDC charges Rs 0
    insurance, the policy carries an outside agent's code and the PC confirmed
    Self -- yet the row sat on the "depends on in-house insurance" list, because
    every dealer discount within a higher tier went there (2026-11-14) whether
    or not the insurance was still in question. That list stays for the cases
    it was made for: the documents show in-house while the PC marked Self, or
    the NDC is not read yet. Only the documents settle it (the PC's Self alone
    does not: that was the misreading of 2026-11-14)."""
    for row in discount_rows:
        grid = row.get("grid")
        if row.get("key") != "ADDITIONAL_DISCOUNT" or not grid or grid.get("tier") != "BASE" \
                or row.get("billed") is None:
            continue
        verdict: dict[str, Any] | None = None
        if insurance.get("decidedBy") == "DOCUMENT":
            verdict = insurance
        elif insurance.get("decidedBy") == "PC":
            from audit_core.uc03_insurance_source import document_verdict

            verdict = document_verdict(connection, tenant_id=tenant_id, journey_id=journey_id)
        if verdict is not None and verdict.get("source") == "SELF" and verdict.get("basis"):
            grid["insuranceNotInhouse"] = verdict["basis"]


def _grid_tiers(row: dict[str, Any]) -> dict[str, Any] | None:
    """The dealer grid tier a dealer discount was judged at and its line's
    tiers (BASE / WITH_INSURANCE / WITH_EW_INSURANCE), or None for a grid
    line with no tiers (the September grids)."""
    tiers = row.get("grid_tiers")
    if isinstance(tiers, str):
        try:
            tiers = json.loads(tiers)
        except ValueError:
            tiers = None
    if not isinstance(tiers, dict) or not tiers or not row.get("grid_tier"):
        return None
    return {"tier": row["grid_tier"], "tiers": {k: _money(v) for k, v in tiers.items()}}


def _discount_entitled(key: str, row: dict[str, Any]) -> Any:
    """Given with no scheme entitlement (reconciliation marks it
    NOT_ELIGIBLE; a discretionary dealer discount never has one): the
    entitlement is zero, so the whole amount is the over-grant. An
    entitlement that is not known (the master is not mapped, the deal not
    reconciled, the corporate category to be confirmed) is never zero: it
    stays blank and the discount is taken as given."""
    entitled = row.get("standard_eligible_amount")
    unknown = row.get("eligibility_result") in ENTITLEMENT_UNKNOWN_RESULTS
    if (entitled is None and key == "ADDITIONAL_DISCOUNT" and row.get("eligibility_result") == "ELIGIBLE_UNCLAIMED"
            and _dec(row.get("grid_buffer")) is not None):
        # The dealer discount grid's buffer is the standard deal's dealer
        # discount whether or not the dealer gave one (product owner
        # 2026-11-11: "Buffer discount is not shown in the standard deal; it
        # should have been fetched from the dealership grid"). The
        # reconciliation records it as the line's potential when the deal
        # claims no dealer discount; live, 174 delivered deals had a grid
        # buffer and a Standard of Rs 0.
        entitled = _dec(row["grid_buffer"])
    if entitled is None and not unknown and (
        row.get("eligibility_result") == "NOT_ELIGIBLE" or key == "ADDITIONAL_DISCOUNT"
    ):
        entitled = Decimal(0)
    return entitled


def _with_management_referral(
    discount_rows: list[dict[str, Any]], referral: dict[str, Any], sources: list[dict[str, Any]], *, mr_key: str,
) -> list[dict[str, Any]]:
    previous_mr = next((r for r in discount_rows if r["key"] == mr_key), None)
    mr_sources = [s for s in sources if s["line_kind"] == "DISCOUNT" and s["component_key"] == mr_key]
    mr_cols = _columns(mr_sources)
    if previous_mr is not None and previous_mr["billedFrom"] == "invoice":
        mr_cols["billed"] = previous_mr["billed"]
    mr_entitled = Decimal(referral["amount"]) if referral["opted"] and referral["amount"] else Decimal(0)
    discount_rows = [r for r in discount_rows if r["key"] != mr_key]
    discount_rows.append({
        "key": mr_key,
        "label": discount_label(mr_key),
        "opted": {"taken": referral["opted"], "source": "tl"},
        "management": referral,
        "scheme": None,
        "eligibility": "ELIGIBLE" if referral["opted"] else None,
        "evidenceStatus": None,
        "proof": None,
        "entitled": _money(mr_entitled),
        "booking": _money(mr_cols["booking"]),
        "billed": _money(mr_cols["billed"]),
        "billedPrinted": previous_mr["billedPrinted"] if previous_mr else None,
        "billedFrom": previous_mr["billedFrom"] if previous_mr else None,
        "ledger": _money(mr_cols["ledger"]),
        "effective": None,
        "variance": None,
        "flags": _flags("DISCOUNT", mr_entitled, mr_cols["booking"], mr_cols["billed"], mr_cols["ledger"]),
        "sources": previous_mr["sources"] if previous_mr else _source_list(mr_sources),
    })
    return discount_rows


# ---------------------------------------------------------------------------
# deal(), stage 5: each row's current figure.


class _DealSituation:
    """What the deal has on file, which decides each row's current figure."""

    __slots__ = (
        "closed",
        "document_on_file",
        "invoice_on_file",
        "offer_on_file",
        "statement_policy",
        "vehicle_on_file",
        "vehicle_reading",
        "vehicle_taxes_read",
    )

    def __init__(self, *, invoice_on_file: bool, vehicle_on_file: bool, closed: bool,
                 vehicle_reading: dict[str, Any] | None, vehicle_taxes_read: bool,
                 document_on_file: dict[str, bool], statement_policy: bool = False,
                 offer_on_file: bool = False) -> None:
        self.invoice_on_file = invoice_on_file
        # The NDC (or the cost sheet standing in for it) is on file: the deal's
        # offer as the dealer wrote it (product owner 2026-11-03).
        self.offer_on_file = offer_on_file
        self.vehicle_on_file = vehicle_on_file
        self.closed = closed
        self.vehicle_reading = vehicle_reading
        self.vehicle_taxes_read = vehicle_taxes_read
        self.document_on_file = document_on_file
        self.statement_policy = statement_policy

    def awaited(self, document: str) -> str:
        """The document a line waits for. Under the statement policy the
        vehicle's own figures and the FASTag come from the NDC, never a
        vehicle invoice or a "FASTag invoice", a type that does not exist
        (2026-11-02, Deal defect 7)."""
        if self.statement_policy and document in _STATEMENT_BILLED_DOCUMENTS | _NEVER_AWAITED_DOCUMENTS | {"ACCESSORY"}:
            # the NDC prices the accessories too; their invoices only stand beside it (2026-11-11)
            return _COLUMN_LABELS[_STATEMENT_COLUMN_TYPE]
        if document in _NEVER_AWAITED_DOCUMENTS:
            # No invoice of its own is asked for (2026-11-11): the deal's bill.
            return _LINE_DOCUMENT_LABELS["VEHICLE"]
        return _LINE_DOCUMENT_LABELS[document]

    def billed_on_vehicle_bill(self, document: str) -> bool:
        """The line is billed on the vehicle's own bill: the vehicle invoice,
        or under the statement policy the NDC, which bills the FASTag too."""
        return document == "VEHICLE" or (self.statement_policy and document in _STATEMENT_BILLED_DOCUMENTS)


def _settle_component(row: dict[str, Any], situation: _DealSituation) -> None:
    row["currentSource"] = None
    row["awaiting"] = None
    if row.get("partOf"):
        row["current"] = row["billed"]
        return
    _component_current(row, situation)
    if row["awaiting"] is None:
        row["variance"] = _minus(row["current"], row["standard"])
        # TCS is off when more than Rs 100 from 1% (product owner 2026-11-04)
        row["flags"] = _measured_flags("COMMERCIAL", row["flags"], row["current"], row["standard"],
                                       _TCS_TOLERANCE if row["key"] == "tcs_amount" else None)
    else:
        row["variance"] = None
        row["flags"] = [f for f in row["flags"] if f not in _STANDARD_FLAGS]


def _component_current(row: dict[str, Any], situation: _DealSituation) -> None:
    """Current is what a billing document charges for the line: the NDC /
    account statement, the cost sheet, the customer ledger, an invoice, the
    policy or the challan. The booking docket's figure is never current
    (product owner 2026-11-02): a line no billing document carries yet is
    awaiting its document, with no amount, out of every total."""
    if row["billed"] is not None:
        row["current"], row["currentSource"] = row["billed"], row.get("billedFrom") or "document"
        return
    if (situation.offer_on_file and row["key"] in _OPTIONAL_PRODUCTS) or (
        situation.invoice_on_file and situation.vehicle_on_file and row["key"] in _NEVER_AWAITED_PRODUCTS
    ):
        # An optional product (accessories, extended warranty, RSA) the NDC /
        # cost sheet does not charge, nor any other bill: not taken -- never
        # awaited, never a shortfall (product owner 2026-11-03: the NDC sets
        # the offer; 2026-11-02: RSA / EW are sold only when charged). Live,
        # SHI-SS-261031-008: its Offer Letter leaves the EW and RSA rows blank,
        # and the settlement could not be judged "awaiting the EW and RSA
        # bills". The extended warranty, RSA and FASTag need no invoice of
        # their own (2026-11-11), so with the vehicle's bill on file one no
        # bill charges is not taken either -- never "not invoiced", never
        # below the standard. Its master price stays on the row for reference
        # and is in no total (deal(), ``notTaken``).
        row["current"], row["currentSource"] = None, None
        row["notTaken"] = True
        if row.get("invoiced") is not None:
            # Invoiced, yet the NDC / cost sheet does not charge it: said so on the row.
            row["flags"] = [*row["flags"], "NOT_ON_STATEMENT"]
        return
    document = _line_document(row["key"])
    if not situation.invoice_on_file:
        row["current"], row["currentSource"] = None, None
        row["awaiting"] = situation.awaited(document)
        row["flags"] = [*row["flags"], "AWAITING_DOCUMENT"]
        return
    vehicle_reading = situation.vehicle_reading
    if (row["key"] == "ex_showroom_price" and vehicle_reading is not None and not situation.vehicle_taxes_read
            and not situation.statement_policy):
        # The vehicle invoice is on file but its own taxes were not
        # read: never borrowed, never guessed (R1).
        row["current"], row["currentSource"] = None, None
        rate_unclear = (vehicle_reading.get("vehicle") or {}).get("rateUnclear")
        row["flags"] = [*row["flags"], "RATE_UNCLEAR" if rate_unclear else "TAXES_NOT_READ"]
        return
    if (situation.billed_on_vehicle_bill(document) and situation.vehicle_on_file) or situation.closed:
        if row["key"] in _OPTED_COMPONENTS:
            row["current"] = None
            return
        row["current"], row["currentSource"] = "0", "not_invoiced"
        if row["standard"] is not None:
            row["flags"] = [*row["flags"], "NOT_INVOICED"]
        return
    # Awaiting its own document: no amount (never the booking offer, never
    # the master's standard, which the customer may never be charged), out of
    # Current net and Balance due, and listed under "awaiting".
    row["current"], row["currentSource"] = None, None
    # Its document on file without a readable figure for it is
    # still awaited (the figure is to be read), never a nil.
    row["awaiting"] = situation.awaited(document) + (
        " (on file, figure not read)" if situation.document_on_file[document] else "")
    row["flags"] = [*row["flags"], "AWAITING_DOCUMENT"]


_FREE_KIT_KEY = "ACCESSORIES_KIT"


def split_free_accessories(component_rows: list[dict[str, Any]], discount_rows: list[dict[str, Any]], *,
                           as_value: bool) -> None:
    """The accessories bought, the part given free and the part the customer
    pays, said on the accessories line (product owner 2026-11-22: "there are
    accessories worth 5000 free, and then person buy accessories worth Rs 5112
    ... 5000 to be adjusted and shown 112 as the amount to be paid.. and same
    goes with where ever the free amount exceeds the invoice amount or less").

    * The NDC writes the accessories FREE with no free amount ("ACCESSORIES
      Free" Rs 5,112, ADI-RD-261104-012): the free part is the consumer
      scheme's kit, never more -- the free accessories line gives the kit's
      Rs 5,000, and Rs 112 is to be paid.
    * Free less than the accessories: what is free and what is to be paid.
    * Free equal: all free; with the kit larger, the part of it not used.
    * Free more than the accessories: said so (the free accessories line
      stays as the NDC gives it; above its entitlement it is the excess
      discount check's)."""
    kit = next((r for r in discount_rows if r["key"] == _FREE_KIT_KEY), None)
    accessories = next((r for r in component_rows if r["key"] == "accessories_cost"
                        and not r.get("excluded") and not r.get("partOf")), None)
    if kit is None or accessories is None:
        return
    free, bought, entitled = _dec(kit.get("current")), _dec(accessories.get("current")), _dec(kit.get("entitled"))
    if free is None or free <= 0 or bought is None or bought <= 0:
        return
    if as_value and entitled is not None and entitled > 0 and free > entitled:
        kit["billedPrinted"] = kit.get("billedPrinted") or _money(free)
        free = entitled
        kit["billed"] = kit["current"] = _money(free)
        kit["variance"] = _minus(kit["current"], kit["entitled"])
        kit["flags"] = _measured_flags("DISCOUNT", [f for f in kit["flags"] if f not in _STANDARD_FLAGS],
                                       kit["current"], kit["entitled"])
        kit["ndcNote"] = (f"The NDC writes the accessories ({_rupees(bought)}) FREE with no free amount: free up "
                          f"to the consumer scheme's kit, {_rupees(free)}.")
    if free < bought:
        split = f"{_rupees(free)} free, {_rupees(bought - free)} to be paid by the customer."
    elif free == bought:
        split = "All free" + (f"; {_rupees(entitled - free)} of the scheme's {_rupees(entitled)} kit not used."
                              if entitled is not None and entitled > free else ".")
    else:
        split = f"{_rupees(free)} given free against {_rupees(bought)} of accessories: {_rupees(free - bought)} more."
    note = f"Accessories {_rupees(bought)}: {split}"
    accessories["freeSplit"] = {"bought": _money(bought), "free": _money(min(free, bought)),
                                "toPay": _money(max(bought - free, Decimal(0))),
                                "overFree": _money(max(free - bought, Decimal(0)))}
    accessories["ndcNote"] = " ".join(n for n in (note, accessories.get("ndcNote")) if n)


def _rupees(value: Decimal) -> str:
    return f"Rs {value:,.2f}".rstrip("0").rstrip(".")


def _settle_discount(row: dict[str, Any], situation: _DealSituation, *, mr_key: str) -> None:
    row["currentSource"] = None
    row["awaiting"] = None
    _discount_current(row, situation)
    # In the standard: unconditional benefits, and conditional ones
    # (exchange, scrappage, corporate, welcome) only when claimed on the
    # deal or proven by their document; an unclaimed one is shown for
    # information, never subtracted (2026-10-20, D-17/D-28). Claimed means
    # given on a billing document; the booking docket's offer does not
    # count (2026-11-02).
    claimed = any((_dec(row[c]) or Decimal(0)) > 0 for c in ("current", "billed"))
    row["inStandard"] = row["entitled"] is not None and (
        row["key"] not in _CONDITIONAL_BENEFITS or claimed or bool((row.get("proof") or {}).get("onFile"))
    )
    # Entitlement not known (2026-10-20, review of PR 472): the discount
    # given is taken as given in the standard net, like a line the
    # masters do not price, so it is never a variance of its own.
    row["takenAsGiven"] = (
        row["entitled"] is None and row.get("eligibility") in ENTITLEMENT_UNKNOWN_RESULTS
        and row["current"] is not None
    )
    if row["awaiting"] is None and (row["current"] is not None or row["key"] == mr_key):
        reference = row["current"]
        row["variance"] = _minus(reference, row["entitled"]) if reference is not None else None
        row["flags"] = _measured_flags("DISCOUNT", row["flags"], reference, row["entitled"])
    else:
        row["flags"] = [f for f in row["flags"] if f not in _STANDARD_FLAGS]


def _discount_current(row: dict[str, Any], situation: _DealSituation) -> None:
    """A benefit is given when a billing document gives it; what the booking
    docket offered is shown, never counted (product owner 2026-11-02)."""
    row["current"], row["currentSource"] = None, None
    if row["billed"] is not None:
        row["current"], row["currentSource"] = row["billed"], row.get("billedFrom") or "document"
        return
    offered = any((_dec(row[c]) or Decimal(0)) > 0 for c in ("booking", "entitled"))
    if situation.invoice_on_file and (situation.vehicle_on_file or situation.closed):
        # The vehicle's bill is on file and does not give it: not given. A
        # benefit the booking offered, or the scheme gives, is shown so,
        # never dropped silently (2026-11-02, Deal defect 3).
        if offered:
            row["flags"] = [*row["flags"], "NOT_ON_STATEMENT" if situation.statement_policy else "NOT_INVOICED"]
        return
    if (_dec(row["booking"]) or Decimal(0)) > 0:
        row["awaiting"] = situation.awaited("VEHICLE")
        row["flags"] = [*row["flags"], "AWAITING_DOCUMENT"]


def _insurance_accounted(
    documents: list[dict[str, Any]], sources: list[dict[str, Any]], selection: dict[str, Any],
) -> bool:
    """The premium is accounted for when a billing document carries it -- an
    invoice-type document with an insurance_amount source, or an invoice line
    in the INSURANCE category -- OR when the insurance cover note itself
    states the premium.

    The cover note clause is new. `_INVOICE_TYPES` contains `debit_note` but
    not `insurance_cover`, so the only document that could ever close
    INSURANCE_INVOICE_MISSING was a debit note -- a commercial instrument the
    dealership may never raise. The cover note is what a dealer-arranged
    policy actually produces (it is already `_ADDON_DOCUMENTS["insurance"]`,
    the document that proves the add-on was taken) and it is REQUIRED for
    every Delivery. Keyed on the premium figure rather than the file's
    presence, so this stays evidence of an accounted premium and not merely
    of an upload."""
    invoice_documents = [d for d in documents if d["documentType"] in _CUSTOMER_INVOICE_TYPES]
    # The dealer's statement charging the premium accounts for it (product
    # owner 2026-11-11: what the NDC / cost sheet shows need not be on an
    # invoice).
    on_statement = any(
        s["line_kind"] == "COMMERCIAL" and s["component_key"] in _ADDON_COMPONENTS["insurance"]
        and _norm_type(s["source_document_type"]) in _DEALER_BOOKS_NORM and (_dec(s["amount"]) or Decimal(0)) > 0
        for s in sources)
    return on_statement or any(
        s["line_kind"] == "COMMERCIAL" and s["component_key"] in _ADDON_COMPONENTS["insurance"]
        and str(s["source_document_type"]) in _INVOICE_TYPES for s in sources
    ) or "insurance_amount" in selection["lines"] or bool(
        _line_items(invoice_documents, _LINE_CATEGORIES["insurance"])) or any(
        d["documentType"] in _ADDON_DOCUMENTS["insurance"]
        and _dec(d["fields"].get("premium_amount")) is not None
        for d in documents
    )


# ---------------------------------------------------------------------------
# deal(), stage 6: totals.


def _invoices_net(
    selection: dict[str, Any], all_rows: list[dict[str, Any]], counted_rows: list[dict[str, Any]],
    discount_rows: list[dict[str, Any]],
) -> str:
    """Current net (2026-10-20, R2): each invoice on file counted once at its
    own net payable (vehicle invoice grand total, accessory / EW / RSA invoice
    totals, debit notes, less credit notes), plus every line no invoice bills
    (the RTO challan, the insurance cover, a line awaiting its document at its
    booking figure) less any discount not on an invoice. Under the statement
    policy only the accessory invoices are read; the net stays the lines'
    current figures (each accessory invoice is in the accessories line), as
    it was before they were read (2026-10-31) -- the caller does not come
    here then."""
    invoice_net = Decimal(0)
    for group in selection["counted"]:
        rep = group["representative"]
        if rep["netPayable"] is not None:
            invoice_net += rep["netPayable"]
        else:
            invoice_net += sum(rep["lines"].values(), Decimal(0)) - sum(
                (e["amount"] or e["printed"] for e in rep["discounts"].values()), Decimal(0))
    other_lines = sum((Decimal(r["current"]) for r in counted_rows
                       if r["current"] is not None and r["currentSource"] != "invoice"), Decimal(0))
    other_discounts = sum((Decimal(r["current"]) for r in discount_rows
                           if r["current"] is not None and r["currentSource"] != "invoice"), Decimal(0))
    # A self-insured premium billed on an invoice is not part of the deal.
    excluded_billed = sum((Decimal(r["current"]) for r in all_rows
                           if r.get("excluded") and r["currentSource"] == "invoice" and r["current"] is not None),
                          Decimal(0))
    return str(invoice_net + other_lines - other_discounts - excluded_billed)


def _old_vehicle_in_kind(declared: dict[str, list[Any]]) -> Decimal | None:
    """The old vehicle's value the dealer's statement takes against the price
    (its declared old_vehicle_value), else None: only the statement says the
    old vehicle was taken in part payment; a valuation or trade-in record
    alone does not."""
    values = [_dec(s["amount"]) for s in declared.get("old_vehicle_value", [])
              if _norm_type(s["source_document_type"]) in _STATEMENT_NORM]
    present = [v for v in values if v is not None and v > 0]
    return present[0] if present else None


# ---------------------------------------------------------------------------
# deal(), stage 7: the invoices on file, as listed beside the sheet.


def _invoice_entries(documents: list[dict[str, Any]], selection: dict[str, Any]) -> list[dict[str, Any]]:
    registry = get_registry()
    readings_by_id = {str(r["documentId"]): (g, r) for g in selection["groups"] for r in g["copies"]}
    invoices = []
    for doc in documents:
        if doc["documentType"] not in _INVOICE_TYPES:
            continue
        group, reading = readings_by_id.get(str(doc["documentId"]), (None, None))
        entry = {
            "documentId": doc["documentId"], "documentType": doc["documentType"],
            "label": registry.template_for_di_type(doc["documentType"], stage=None).display_name,
            "number": doc["fields"].get("invoice_number") or doc["fields"].get("debit_note_number"),
            "date": doc["fields"].get("invoice_date") or doc["fields"].get("debit_note_date"),
            "total": _money(doc["fields"].get("grand_total_amount") or doc["fields"].get("total_amount")),
        }
        if reading is not None:
            entry.update(_invoice_reading_entry(group, reading))
        invoices.append(entry)
    return invoices


def _invoice_reading_entry(group: dict[str, Any], reading: dict[str, Any]) -> dict[str, Any]:
    return {
        "family": reading["family"],
        "netPayable": _money(reading["netPayable"]),
        "counted": bool(group["counted"] and reading is group["representative"]),
        "cancelledBy": reading.get("cancelled"),
        "awaitingCancellationAnswer": bool(group.get("pendingCancellation")),
        "cancels": reading.get("cancels"),
        "sameInvoiceAs": [r["documentId"] for r in group["copies"] if r is not reading],
        "issues": reading["issues"],
        "disagreements": group["disagreements"],
        "exShowroom": _money((reading.get("vehicle") or {}).get("exShowroom")),
        "gstRate": _money((reading.get("vehicle") or {}).get("gstRate")),
    }


def _dealer_purchase(selection: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"documentId": r["documentId"], "documentType": r["documentType"], "number": r["number"], "date": r["date"],
         "grandTotal": _money(r["grandTotal"]),
         **{k: _money(v) for k, v in (r.get("dealerPurchase") or {}).items()
            if k in ("sellingPrice", "taxable", "exShowroom", "saleValue", "gstRate")}}
        for r in selection["wholesale"]
    ]


def _without_variance(value: Any) -> Any:
    if isinstance(value, list):
        return [_without_variance(v) for v in value]
    if not isinstance(value, dict):
        return value
    out = {k: _without_variance(v) for k, v in value.items()}
    if "variance" in out:
        out["variance"] = None
    if isinstance(out.get("flags"), list):
        out["flags"] = [f for f in out["flags"] if f not in _STANDARD_FLAGS]
    return out


def as_shown(view: dict[str, Any]) -> dict[str, Any]:
    """The Deal as the screens show it: no variance -- per line, per discount
    or in total -- until delivery has started (product owner 2026-10-28:
    "Variance should be shown only for the journey for which Delivery has
    started"). The figures behind it are untouched; ``deal`` itself still
    computes the variance for the stored list value and the reports, which
    apply the same rule where they show it."""
    summary = view.get("summary") or {}
    if summary.get("deliveryStarted") is not False:
        return view
    shown = {**view, "categories": _without_variance(view.get("categories") or []),
             "discounts": _without_variance(view.get("discounts") or [])}
    shown["summary"] = {**summary, "variance": {k: None for k in (summary.get("variance") or {})}}
    shown["flagged"] = sum(1 for g in shown["categories"] for r in g.get("components") or [] if r.get("flags")) + sum(
        1 for r in shown["discounts"] if r.get("flags"))
    return shown


def deal_section(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    return as_shown(deal(connection, tenant_id=tenant_id, journey_id=journey_id))


# ── add-ons: insurance, accessories, protection plans, finance, exchange ─────
def _rows(connection: Connection, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    return [_plain(r) for r in connection.execute(text(sql), params).mappings().all()]


def insurance_by_label(decision: dict[str, Any]) -> str | None:
    """Who arranged the insurance, as the Deal decided it (insurance.source,
    inDeal, basis): one answer for every tab."""
    source = decision.get("source")
    if source == "SELF":
        label = "Self (the customer's own policy)"
    elif source == "INHOUSE" and decision.get("inDeal"):
        label = "Dealer (in-house)"
    elif source == "INHOUSE":
        label = "Not confirmed: kept out of the deal until the PC confirms"
    else:
        return None
    basis = decision.get("basis")
    return f"{label}. {basis}" if basis else label


def addons(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    params = {"t": tenant_id, "j": journey_id}
    insurance = _rows(connection, """
        SELECT insurer_name, policy_reference, cover_note_reference, insurance_by,
               self_insurance_flag, agent_intermediary_name, agent_intermediary_code, misp_code,
               standard_premium_amount, actual_premium_amount, add_ons, actual_status_code
        FROM auditcore.insurance_records WHERE tenant_id=:t AND journey_id=:j
        ORDER BY updated_at_utc DESC""", params)
    finance = _rows(connection, """
        SELECT f.finance_type_code, f.provider_name,
               -- From documents this is the RTO challan's hypothecation charges, not the loan (2026-10-27).
               CASE WHEN f.source_kind = 'EVIDENCE' THEN f.financed_amount END AS hypothecation_charges,
               CASE WHEN f.source_kind IS DISTINCT FROM 'EVIDENCE' THEN f.financed_amount END AS sanctioned_amount,
               f.loan_disbursement_amount,
               f.loan_disbursement_confidence, f.loan_disbursement_match_basis, f.do_reference,
               f.po_reference, f.actual_status_code,
               p.receipt_date AS disbursement_date, p.payment_reference AS disbursement_reference
        FROM auditcore.finance_records f
        LEFT JOIN auditcore.payments p
          ON p.tenant_id=f.tenant_id AND p.payment_id=f.loan_disbursement_payment_id
        WHERE f.tenant_id=:t AND f.journey_id=:j
        ORDER BY f.updated_at_utc DESC""", params)
    for item in finance:
        item["disbursement_gap"] = _minus(item["sanctioned_amount"], item["loan_disbursement_amount"])
    plans = _rows(connection, """
        SELECT addon_type_code, provider_name, standard_amount, actual_amount, reference_number, source_kind
        FROM auditcore.journey_addons WHERE tenant_id=:t AND journey_id=:j
        ORDER BY addon_type_code""", params)
    for item in plans:
        item["variance"] = _minus(item["actual_amount"], item["standard_amount"])
        item["label"] = str(item["addon_type_code"]).replace("_", " ").capitalize()
    exchange = _rows(connection, """
        SELECT old_vehicle_registration, old_vehicle_make_model, quoted_value, actual_value,
               actual_status_code, handover_at_utc, payment_at_utc
        FROM auditcore.trade_in_cases WHERE tenant_id=:t AND journey_id=:j
        ORDER BY updated_at_utc DESC""", params)
    for item in exchange:
        item["variance"] = _minus(item["actual_value"], item["quoted_value"])

    # Accessory, insurance and protection charges live on the deal lines too;
    # surface them here so the add-on view is complete on its own.
    deal_view = as_shown(deal(connection, tenant_id=tenant_id, journey_id=journey_id))
    # The premium is measured against the standard only for a policy the deal
    # counts: confirmed in-house (the Deal's insurance.inDeal). The customer's
    # own policy, or one not yet confirmed, has no variance (2026-11-03).
    in_deal = bool((deal_view.get("insurance") or {}).get("inDeal"))
    insurance_by = insurance_by_label(deal_view.get("insurance") or {})
    for item in insurance:
        item["premium_variance"] = (
            _minus(item["actual_premium_amount"], item["standard_premium_amount"]) if in_deal else None)
        # Who arranged the policy is the Deal's decision (2026-11-03), never
        # the field one reading stored: live, SHI-SS-261031-008 showed
        # "Insurance by: Self" from an earlier reading while the Deal counts
        # the dealer's policy (the dealer's MISP code, the NDC's premium).
        item["insurance_by"] = insurance_by
        item["self_insurance_flag"] = None
    lines = {g["code"]: g for g in deal_view["categories"]}
    discounts = {d["key"]: d for d in deal_view["discounts"]}
    is_accessory = lambda p: "ACCESS" in str(p["addon_type_code"]).upper()
    return {
        "taken": _taken_addons(connection, tenant_id=tenant_id, journey_id=journey_id, deal_view=deal_view),
        "insurance": {"records": insurance, "charges": lines.get("INSURANCE"),
                      "discount": discounts.get("INSURANCE"),
                      "figuresNotRead": _figures_not_read(connection, tenant_id=tenant_id, journey_id=journey_id,
                                                          types=_INSURANCE_TYPES)},
        "accessories": {"records": [p for p in plans if is_accessory(p)], "charges": lines.get("ACCESSORIES"),
                        "discount": discounts.get("ACCESSORIES_KIT")},
        "protection": {"records": [p for p in plans if not is_accessory(p)], "charges": lines.get("PROTECTION"),
                       "discounts": [d for k, d in discounts.items() if k.startswith("EXT_WARRANTY")]},
        "finance": {"records": finance},
        "exchange": {"records": exchange, "discount": discounts.get("EXCHANGE_BONUS")},
        "scrappage": {"discounts": [d for k, d in discounts.items() if k.startswith("SCRAPPAGE")]},
    }


# ── documents with every extracted field ─────────────────────────────────────
def documents(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    from audit_core.uc03_customer_ledger import (
        PAYMENT_LEDGER_TEMPLATE,
        payment_ledger_ids,
    )

    registry = get_registry()
    ledgers = payment_ledger_ids(connection, tenant_id=tenant_id, journey_id=journey_id)
    evidence = connection.execute(
        text(
            """
            SELECT e.evidence_id, e.di_document_id, e.document_type_key, e.process_area, e.linked_at_utc,
                   q.queue_id, q.template_key, q.page_numbers, q.page_number, q.display_name
            FROM auditcore.evidence e
            LEFT JOIN LATERAL (
              SELECT queue_id, template_key, page_numbers, page_number, display_name
              FROM auditcore.p2_document_queue q
              WHERE q.tenant_id=e.tenant_id AND q.journey_id=e.journey_id AND q.di_document_id=e.di_document_id
                AND q.retired_at_utc IS NULL
              ORDER BY q.updated_at_utc DESC LIMIT 1
            ) q ON true
            WHERE e.tenant_id=:t AND e.journey_id=:j AND e.association_status='ACTIVE'
            ORDER BY e.linked_at_utc
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().all()
    fields = connection.execute(
        text(
            """
            SELECT di_document_id, field_key, extracted_value, effective_value, confidence_score,
                   is_modified, reviewed_at_utc, modified_at_utc
            FROM auditcore.journey_document_extracted_fields
            WHERE tenant_id=:t AND journey_id=:j
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().all()
    by_document: dict[str, list[Any]] = {}
    for f in fields:
        by_document.setdefault(str(f["di_document_id"]), []).append(f)

    out = []
    for e in evidence:
        template = (
            registry.documents.get(e["template_key"]) if e["template_key"] else None
        ) or registry.template_for_di_type(e["document_type_key"], stage=e["process_area"])
        if str(e["di_document_id"]) in ledgers:
            # A customer ledger is not the NDC (uc03_customer_ledger).
            template = registry.documents[PAYMENT_LEDGER_TEMPLATE]
        schema_order = [f["key"] for f in registry.di_fields(template.di_types[0])] if template.di_types else []
        key_order = list(template.key_fields) + [k for k in schema_order if k not in template.key_fields]
        rows = []
        for f in by_document.get(str(e["di_document_id"]), []):
            confidence = float(f["confidence_score"]) if f["confidence_score"] is not None else None
            value = f["effective_value"] if f["effective_value"] is not None else f["extracted_value"]
            # Same rule as the review tasks (uc03_p2_stage.unreviewed_fields):
            # only a value that was read, below 90%, needs a look. A field the
            # extractor left empty has nothing to verify.
            populated = value is not None and value != ""
            rows.append({
                "key": f["field_key"],
                "label": field_label(str(f["field_key"])),
                "value": value,
                "machineValue": f["extracted_value"],
                "corrected": bool(f["is_modified"]),
                "confidence": confidence,
                "reviewed": f["reviewed_at_utc"] is not None or bool(f["is_modified"]),
                "needsReview": populated and template.needs_review(f["field_key"], confidence)
                and f["reviewed_at_utc"] is None and not f["is_modified"],
                "keyField": f["field_key"] in template.key_fields,
            })
        rows.sort(key=lambda r: (0 if r["keyField"] else 1,
                                 key_order.index(r["key"]) if r["key"] in key_order else 99, r["label"]))
        out.append({
            "documentId": str(e["di_document_id"]),
            "evidenceId": str(e["evidence_id"]),
            "queueId": str(e["queue_id"]) if e["queue_id"] else None,
            "documentType": e["document_type_key"],
            "templateKey": template.key,
            "label": e["display_name"] or (template.display_name if template.key != "supporting_document"
                                           else _document_label(e["document_type_key"])),
            "stage": template.stage,
            "pages": list(e["page_numbers"] or ([e["page_number"]] if e["page_number"] else [])),
            "linkedAtUtc": e["linked_at_utc"],
            "fields": rows,
            "fieldCount": len(rows),
            "needsReview": sum(1 for r in rows if r["needsReview"]),
            "corrected": sum(1 for r in rows if r["corrected"]),
        })
    # Pages the PC kept as Others (decision 2026-09-30): on file under the
    # name the PC gave them, never read, so no evidence row and no values.
    listed = {d["documentId"] for d in out}
    others = connection.execute(
        text(
            """
            SELECT queue_id, di_document_id, display_name, business_stage, page_numbers, page_number, updated_at_utc
            FROM auditcore.p2_document_queue
            WHERE tenant_id=:t AND journey_id=:j AND queue_status='SUPPORTING'
              AND type_overridden_by_actor_id IS NOT NULL AND display_name IS NOT NULL
              AND retired_at_utc IS NULL
            ORDER BY updated_at_utc
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().all()
    for o in others:
        document_id = str(o["di_document_id"]) if o["di_document_id"] else f"page:{o['queue_id']}"
        if document_id in listed:
            continue
        out.append({
            "documentId": document_id,
            "evidenceId": None,
            "queueId": str(o["queue_id"]),
            "documentType": None,
            "templateKey": "supporting_document",
            "label": o["display_name"],
            "stage": o["business_stage"] or "BOOKING",
            "pages": list(o["page_numbers"] or ([o["page_number"]] if o["page_number"] else [])),
            "linkedAtUtc": o["updated_at_utc"],
            "fields": [],
            "fieldCount": 0,
            "needsReview": 0,
            "corrected": 0,
        })
    return {"documents": out}


# ── payments ─────────────────────────────────────────────────────────────────
_BANK_DATE_WINDOW_DAYS = 3
_MIN_UTR_LEN = 6
_BANK_METHOD_LABEL = {"REFERENCE_EXACT": "REFERENCE", "UTR_SUFFIX": "UTR", "AMOUNT_DATE": "AMOUNT_DATE"}


def _normalize_ref(value: Any) -> str:
    return "".join(ch for ch in str(value or "").upper() if ch.isalnum())


def _utr_suffix_match(left: str, right: str) -> bool:
    stripped = left.lstrip("0")
    return len(stripped) >= _MIN_UTR_LEN and right.endswith(stripped)


def _is_cash(mode: Any) -> bool:
    return _normalize_ref(mode).startswith("CASH")


def _iso_day(value: Any) -> str | None:
    parsed = parse_extracted_date(value)
    return parsed.isoformat() if parsed else None


def _bank_lines(connection: Connection, *, tenant_id: str, journey_id: UUID) -> list[dict[str, Any]]:
    """Every bank statement entry read on the Journey, as the statement prints
    it (one extracted entry per statement document)."""
    lines = []
    for doc in _document_facts(connection, tenant_id=tenant_id, journey_id=journey_id,
                               di_types=("bank_statement_extract",)):
        f = doc["fields"]
        credit, debit = _dec(f.get("credit_amount")), _dec(f.get("debit_amount"))
        if credit is None and debit is None:
            continue
        lines.append({
            "documentId": doc["documentId"],
            "bank": f.get("bank_name"), "accountHolder": f.get("account_holder_name"),
            "accountNumber": f.get("account_number"),
            "date": _iso_day(f.get("transaction_date") or f.get("value_date")),
            "description": f.get("transaction_description"), "reference": f.get("reference_no"),
            "counterparty": f.get("counterparty_name"),
            "credit": _money(credit), "debit": _money(debit), "balance": _money(f.get("running_balance")),
            "matchedPaymentId": None, "matchedReceipt": None, "matchMethod": None,
        })
    lines.sort(key=lambda line: (line["date"] or "9999", line["documentId"]))
    return lines


def _match_bank_line(payment: dict[str, Any], lines: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    """The statement credit a receipt stands for: the same amount within a few
    days of the receipt date, tied by the payment reference (UTR) when both
    sides print one, else the one credit of that amount in the window."""
    amount = _dec(payment["amount"])
    receipt_date = parse_extracted_date(payment["receiptDate"])
    reference = _normalize_ref(payment["reference"])
    candidates = []
    for line in lines:
        if line["matchedPaymentId"] or amount is None or _dec(line["credit"]) != amount:
            continue
        line_date = parse_extracted_date(line["date"])
        if receipt_date and line_date and abs((line_date - receipt_date).days) > _BANK_DATE_WINDOW_DAYS:
            continue
        candidates.append(line)
    if not candidates:
        return None, "NONE"
    if reference:
        exact = [line for line in candidates if _normalize_ref(line["reference"]) == reference]
        if len(exact) == 1:
            return exact[0], "REFERENCE"
        suffix = [line for line in candidates if _normalize_ref(line["reference"]) and (
            _utr_suffix_match(reference, _normalize_ref(line["reference"]))
            or _utr_suffix_match(_normalize_ref(line["reference"]), reference))]
        if not exact and len(suffix) == 1:
            return suffix[0], "UTR"
    if len(candidates) == 1:
        return candidates[0], "AMOUNT_DATE"
    return None, "AMBIGUOUS"


def payments(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    """Every receipt on the Journey and what it is worth: the same receipt
    uploaded twice (same number, amount and date) counts once, a receipt
    whose document was removed counts nothing, and each counted receipt is
    tied to the bank statement credit it stands for when a statement is on
    file. The receipt linked as the loan disbursement is marked
    ``isLoanReceipt`` and counted in ``loanDisbursed``, not in
    ``receiptsTotal`` (the customer's receipts); ``paidTotal`` is both."""
    rows = connection.execute(
        text(
            """
            SELECT p.payment_id, p.amount, p.receipt_number, p.receipt_date, p.payment_at_utc,
                   COALESCE(p.payment_mode_code, p.payment_method_code) AS mode,
                   p.source_di_document_id, p.receipt_bank_name,
                   p.payment_reference, p.status_source, p.created_at_utc,
                   e.association_status, e.document_type_key
            FROM auditcore.payments p
            LEFT JOIN auditcore.evidence e
              ON e.tenant_id=p.tenant_id AND e.journey_id=p.journey_id
             AND e.di_document_id=p.source_di_document_id
            WHERE p.tenant_id=:t AND p.journey_id=:j AND p.amount > 0
            ORDER BY COALESCE(p.receipt_date, p.payment_at_utc::date) NULLS LAST, p.created_at_utc, p.payment_id
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().all()
    stored = {
        str(r["payment_id"]): dict(r) for r in connection.execute(
            text(
                """
                SELECT m.payment_id, m.match_status, m.match_method, bl.source_di_document_id
                FROM auditcore.payment_bank_matches m
                LEFT JOIN auditcore.bank_statement_lines bl
                  ON bl.tenant_id=m.tenant_id AND bl.bank_statement_line_id=m.bank_statement_line_id
                WHERE m.tenant_id=:t AND m.journey_id=:j
                """
            ),
            {"t": tenant_id, "j": journey_id},
        ).mappings().all()
    }

    # The same receipt again: same number and amount as an earlier one, whatever the dates
    # read (2026-11-16); same amount and date when neither prints a number.
    eligible = [r for r in rows if r["status_source"] == "EVIDENCE" and r["association_status"] == "ACTIVE"]
    recognised = _duplicate_receipts_basis(eligible)
    duplicate_of = {later: first for later, (first, _) in recognised.items()}
    number_of = {r["payment_id"]: r["receipt_number"] for r in rows}
    date_of = {r["payment_id"]: r["receipt_date"] for r in rows}

    lines = _bank_lines(connection, tenant_id=tenant_id, journey_id=journey_id)
    by_document = {line["documentId"]: line for line in lines}
    # Receipts carry no stage (decision 2026-10-19). Which ones are the
    # Booking payment is derived: in receipt-date order, the receipts that
    # first reach the minimum booking amount; every later one is shown under
    # Delivery -- the stage engine's own split, never a stored stamp.
    split = receipt_split(connection, tenant_id=tenant_id, journey_id=journey_id)
    derived_stage = {
        entry["paymentId"]: stage for stage in ("BOOKING", "DELIVERY") for entry in split[stage]
    }
    # The receipt linked as the loan disbursement is the loan's, not the
    # customer's (product owner, 2026-11-02).
    loan_ids = _loan_receipt_ids(connection, tenant_id=tenant_id, journey_id=journey_id, duplicate_of=duplicate_of)
    items = []
    by_stage: dict[str, Decimal] = {}
    for r in rows:
        payment_id = str(r["payment_id"])
        evidenced = r["status_source"] == "EVIDENCE" and r["association_status"] == "ACTIVE"
        original = duplicate_of.get(r["payment_id"])
        counted = evidenced and original is None
        stage = derived_stage.get(payment_id) if counted else None
        if counted and stage is not None:
            by_stage[stage] = by_stage.get(stage, Decimal(0)) + Decimal(r["amount"])
        basis = recognised[r["payment_id"]][1] if original is not None else None
        if basis == BASIS_LETTERS:
            # The same receipt on file twice, its number's letters read differently (2026-11-26).
            reason = (f"Duplicate: the same receipt as {number_of.get(original)} (same amount and date; "
                      f"the letters of its number read as {r['receipt_number']} on this copy)")
        elif basis == BASIS_NOT_READ:
            reason = (f"Duplicate: the same amount and date as receipt {number_of.get(original)}; "
                      "the number on this copy was not read")
        elif basis == BASIS_REFERENCE:
            reason = "Duplicate: the same bank reference, amount and date as " + (
                f"receipt {number_of.get(original)}" if number_of.get(original) else "an earlier receipt")
        elif original is not None:
            same_date = date_of.get(original) == r["receipt_date"]
            reason = ("Duplicate: the same receipt number, amount and date as " if same_date
                      else "Duplicate: the same receipt number and amount (a date read differently) as ") + (
                f"receipt {number_of.get(original)}" if number_of.get(original) else "an earlier receipt")
        elif not evidenced and r["association_status"] == "FOREIGN":
            reason = "In another customer's file, taken out of this booking"
        elif not evidenced:
            reason = "Document removed or replaced" if r["association_status"] else "No supporting document"
        else:
            reason = None
        item = {
            "paymentId": payment_id,
            "amount": _money(r["amount"]),
            "receiptNumber": r["receipt_number"],
            "receiptDate": r["receipt_date"] or r["payment_at_utc"],
            "mode": r["mode"],
            "stage": stage,
            "bank": r["receipt_bank_name"],
            "reference": r["payment_reference"],
            "documentId": str(r["source_di_document_id"]) if r["source_di_document_id"] else None,
            "document": _document_label(r["document_type_key"]) if r["document_type_key"] else None,
            "counted": counted,
            # Counted as the loan received, not among the customer's receipts.
            "isLoanReceipt": counted and r["payment_id"] in loan_ids,
            "notCountedReason": reason,
            "duplicateOf": str(original) if original is not None else None,
            "bankMatch": None,
            "bank_": None,
        }
        items.append(item)

    # Tie each counted receipt to its statement credit: a match the
    # reconciliation already recorded first, else read straight off the
    # statement entries on file.
    # The dealership's own account statements (Data uploads, 2026-11-14) decide
    # a receipt the Journey's statement does not: found there, not found, or
    # several possible credits -- only for receipts dated within an uploaded
    # statement's period +/- 5 days.
    from audit_core.uc03_p2_bank_statements import journey_bank_matches

    dealer_matches = journey_bank_matches(connection, tenant_id=tenant_id, journey_id=journey_id)

    def dealer_verdict(key: str) -> dict[str, Any] | None:
        found = dealer_matches.get(key)
        if found is None or found["outcome"] not in ("MATCHED", "NOT_FOUND", "AMBIGUOUS"):
            return None
        status = {"MATCHED": "MATCHED", "NOT_FOUND": "UNMATCHED", "AMBIGUOUS": "AMBIGUOUS"}[found["outcome"]]
        return {"status": status, "method": "DEALER_STATEMENT" if status == "MATCHED" else None,
                "documentId": None, "statementId": str(found["statement_id"]) if found["statement_id"] else None,
                "date": found["txn_date"].isoformat() if found.get("txn_date") else None,
                "reference": found.get("reference") or found.get("narration"),
                "account": " ".join(x for x in (found.get("bank_name"), found.get("account_number")) if x) or None,
                "basis": found.get("match_basis"), "recorded": True, "dealerStatement": True}

    for item in items:
        if not item["counted"]:
            item["bankStatement"] = None
            continue
        if _is_cash(item["mode"]):
            item["bankStatement"] = {"status": "NOT_APPLICABLE", "method": None, "documentId": None,
                                     "date": None, "reference": None, "recorded": False}
            item["bankMatch"] = "NOT_APPLICABLE"
            continue
        if not lines:
            verdict = dealer_verdict(item["paymentId"])
            item["bankStatement"] = verdict or {"status": "NO_STATEMENT", "method": None, "documentId": None,
                                                "date": None, "reference": None, "recorded": False}
            item["bankMatch"] = item["bankStatement"]["status"]
            continue
        line, method, recorded = None, "NONE", False
        known = stored.get(item["paymentId"])
        if known and known["match_status"] == "MATCHED" and known["source_di_document_id"] is not None:
            candidate = by_document.get(str(known["source_di_document_id"]))
            if candidate is not None and not candidate["matchedPaymentId"]:
                line, method, recorded = candidate, _BANK_METHOD_LABEL.get(str(known["match_method"]), "REFERENCE"), True
        if line is None:
            line, method = _match_bank_line(item, lines)
        if line is not None:
            line["matchedPaymentId"] = item["paymentId"]
            line["matchedReceipt"] = item["receiptNumber"]
            line["matchMethod"] = method
            status = "MATCHED"
        else:
            status = "AMBIGUOUS" if method == "AMBIGUOUS" else "UNMATCHED"
        verdict = dealer_verdict(item["paymentId"]) if line is None else None
        if verdict is not None and verdict["status"] == "MATCHED":
            item["bankStatement"] = verdict
            item["bankMatch"] = "MATCHED"
            continue
        item["bankStatement"] = {
            "status": status, "method": method if line is not None else None,
            "documentId": line["documentId"] if line else None, "date": line["date"] if line else None,
            "reference": line["reference"] if line else None, "recorded": recorded,
        }
        item["bankMatch"] = status
    for item in items:
        item.pop("bank_", None)
    # Only the payment receipts on file are listed and counted (product owner
    # 2026-11-17: "payment receipts should contain only the payment receipts..
    # it shouldn't have any data coming from NDC"). What the NDC or the
    # customer ledger shows received with no receipt on file is asked for from
    # the PC (PAYMENT_RECEIPT_MISSING), never a row or money here.

    # One split of the money received (2026-11-02): the customer's receipts,
    # and the loan -- its linked receipt plus a disbursement on the finance
    # record not linked to a receipt. The paid total is the same either way.
    receipts = sum((Decimal(i["amount"]) for i in items if i["counted"] and not i["isLoanReceipt"]), Decimal(0))
    loan_receipts = sum((Decimal(i["amount"]) for i in items if i["isLoanReceipt"]), Decimal(0))
    loan = loan_receipts + _loan_received(connection, tenant_id=tenant_id, journey_id=journey_id)
    # Shown, marked with an asterisk, and not in the receipts or paid totals:
    # it is the lender's figure, not money a receipt shows (2026-10-31).
    letter_loan = loan_without_receipt(
        connection, tenant_id=tenant_id, journey_id=journey_id,
        receipt_amounts=[Decimal(i["amount"]) for i in items if i["counted"]])
    credits = [_dec(line["credit"]) for line in lines if _dec(line["credit"]) is not None]
    matched_credit = [_dec(line["credit"]) for line in lines if line["matchedPaymentId"] and _dec(line["credit"]) is not None]
    return {
        "items": items,
        # The customer's receipts (the loan's own receipt is not among them).
        "receiptsTotal": str(receipts),
        # The loan received: its linked receipt plus any unlinked disbursement.
        "loanDisbursed": str(loan),
        "loanReceiptsTotal": str(loan_receipts),
        "loanWithoutReceipt": letter_loan,
        "paidTotal": str(receipts + loan),
        "byStage": {k: str(v) for k, v in by_stage.items()},
        "duplicates": len(duplicate_of),
        "bankStatement": {
            "lines": lines,
            "creditsTotal": str(sum(credits, Decimal(0))),
            "matchedTotal": str(sum(matched_credit, Decimal(0))),
            "matched": sum(1 for line in lines if line["matchedPaymentId"]),
            "unmatchedCredits": sum(1 for line in lines if _dec(line["credit"]) and not line["matchedPaymentId"]),
            "receiptsWithoutCredit": sum(1 for i in items if (i.get("bankStatement") or {}).get("status") in ("UNMATCHED", "AMBIGUOUS")),
        },
    }


def payments_section(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    """The Payments tab: every receipt (payments()), and the money received
    exactly as the Deal and the Audit Summary count it (2026-11-03).

    Live 2026-11-03, the first cross-screen check of every booking: on 141 of
    926 the Payments tab's "Total received" was not the Deal's. The tab
    counted the loan only from the finance record and the loan's own receipt,
    so a loan that the NDC's financer line, the ERP settlement or the ledger's
    financier posting gives read Rs 0 here; and the bank letter's sanction
    stood as the loan on bookings whose deal counts the NDC's figure. One rule
    decides the loan (_loan_counted, the Audit Summary's loan_received); this
    tab shows its answer: the loan, where it comes from, the old vehicle paid
    in kind, refunds, and the total. The bank letter's line shows only when
    the letter is the loan counted."""
    view = payments(connection, tenant_id=tenant_id, journey_id=journey_id)
    # Bank verified (product owner 2026-11-14): every bank receipt found in the
    # dealership's bank statements.
    from audit_core.uc03_p2_bank_statements import journey_bank_summary

    view["bankVerification"] = journey_bank_summary(connection, tenant_id=tenant_id, journey_id=journey_id)
    paid = deal(connection, tenant_id=tenant_id, journey_id=journey_id)["summary"]["paid"]
    view.update({
        "loanDisbursed": paid["loan"],
        "loanSource": paid["loanSource"],
        "loanUnknown": paid["loanUnknown"],
        "oldVehicle": paid["oldVehicle"],
        "refunds": paid["refunds"],
        "paidTotal": paid["total"],
        "loanWithoutReceipt": view["loanWithoutReceipt"] if paid["loanWithoutReceipt"] else None,
        # Receipts on file with a figure not read (2026-11-05): said on this tab
        # too, never only on the Deal.
        "figuresNotRead": _figures_not_read(connection, tenant_id=tenant_id, journey_id=journey_id,
                                            types=_RECEIPT_TYPES),
    })
    return view


# ── vehicle, registration, delivery ──────────────────────────────────────────
# The documents whose figures not read the Payments and Insurance tabs say
# (product owner 2026-11-05: "not read" markers beyond the Deal).
_RECEIPT_TYPES = frozenset({"dealer_receipt", "payment_receipt"})
_INSURANCE_TYPES = frozenset({"insurance_cover"})


def _figures_not_read(connection: Connection, *, tenant_id: str, journey_id: UUID,
                      types: frozenset[str] | None = None) -> list[dict[str, Any]]:
    from audit_core.uc03_document_key_figures import documents_not_fully_read

    documents = documents_not_fully_read(connection, tenant_id=tenant_id, journey_id=journey_id)
    return documents if types is None else [d for d in documents if d["documentType"] in types]


def _statement_not_read(connection: Connection, *, tenant_id: str, journey_id: UUID) -> list[dict[str, Any]]:
    from audit_core.uc03_account_statement import statement_reading

    reading = statement_reading(connection, tenant_id=tenant_id, journey_id=journey_id)
    return [] if reading["read"] else reading["unread"]


def _document_facts(
    connection: Connection, *, tenant_id: str, journey_id: UUID, di_types: tuple[str, ...],
) -> list[dict[str, Any]]:
    """Every ACTIVE document of the given types, newest first, with its
    fields as the PC left them (corrected values win over extracted ones)."""
    # Asked for many times in one worker job: answered once per job (audit_core.job_reads).
    rows = job_reads.rows(
        connection,
        """
            SELECT e.di_document_id, e.document_type_key, e.linked_at_utc, f.field_key, f.effective_value
            FROM auditcore.evidence e
            JOIN auditcore.journey_document_extracted_fields f
              ON f.tenant_id=e.tenant_id AND f.journey_id=e.journey_id AND f.di_document_id=e.di_document_id
            WHERE e.tenant_id=:t AND e.journey_id=:j AND e.association_status='ACTIVE'
              AND e.document_type_key = ANY(:types)
            ORDER BY e.linked_at_utc DESC, e.di_document_id, f.field_key
            """,
        {"t": tenant_id, "j": journey_id, "types": list(di_types)},
    )
    documents: dict[str, dict[str, Any]] = {}
    for row in rows:
        doc = documents.setdefault(str(row["di_document_id"]), {
            "documentId": str(row["di_document_id"]), "documentType": str(row["document_type_key"]),
            "linkedAtUtc": row["linked_at_utc"], "fields": {},
        })
        value = row["effective_value"]
        if value not in (None, "", "null"):
            doc["fields"][str(row["field_key"])] = value
    return list(documents.values())


def _camel(key: str) -> str:
    head, *rest = key.split("_")
    return head + "".join(part.capitalize() for part in rest)


def _pick(fields: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {_camel(key): fields.get(key) for key in keys}


_CERTIFICATE_KEYS = (
    "certificate_variant", "certificate_number", "certificate_issue_date", "certificate_valid_until_date",
    "old_vehicle_registration_number", "old_vehicle_make", "old_vehicle_model", "old_vehicle_type",
    "old_vehicle_fuel_type", "old_vehicle_year_of_manufacturing", "original_owner_name", "current_holder_name",
    "trade_number", "trade_date", "scrapping_facility_name", "rvsf_registration_number", "state_of_scrapping",
)
_VALUATION_KEYS = (
    "report_number", "valuation_date", "valuation_valid_until", "evaluator_name", "registration_number",
    "make", "model", "variant", "fuel_type", "manufacture_month_year", "odometer_km", "number_of_owners",
    "overall_grade", "base_market_value", "final_offer_value", "loan_outstanding_on_vehicle",
)


def _identity(fields: dict[str, Any], keys: tuple[str, ...]) -> set[str]:
    """Every number that identifies the document (certificate number, trade
    number, registration...), so two readings that each caught a different
    one still meet on any they share."""
    tokens = set()
    for key in keys:
        token = "".join(c for c in str(fields.get(key) or "").upper() if c.isalnum())
        if token:
            tokens.add(f"{key}:{token}")
    return tokens


def _one_per_document(
    documents: list[dict[str, Any]], *, keys: tuple[str, ...], identity: tuple[str, ...],
) -> list[dict[str, Any]]:
    """One record per real-world document. The same certificate read from two
    uploads (or from two pages of one upload) carries the same number, so
    the readings merge: every field takes the first value any reading
    gave it, and the record names every document it came from."""
    merged: list[dict[str, Any]] = []
    for doc in documents:
        ident = _identity(doc["fields"], identity)
        picked = _pick(doc["fields"], keys)
        target = next((m for m in merged if ident & m["identity"]), None)
        if target is None:
            merged.append({"identity": ident, "documentId": doc["documentId"], "documentIds": [doc["documentId"]], **picked})
            continue
        target["identity"] |= ident
        target["documentIds"].append(doc["documentId"])
        for key, value in picked.items():
            if target.get(key) in (None, "") and value not in (None, ""):
                target[key] = value
    for record in merged:
        record.pop("identity", None)
    return merged


def tradein(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    """Trade-in / Scrappage as Phase 1 lays it out: the booking form's
    exchange fields, the trade-in case, every Scrappage Certificate of
    Deposit read on the Journey (once each, however many times it was
    uploaded) and any old-vehicle valuation report."""
    params = {"t": tenant_id, "j": journey_id}
    booking = next(iter(_document_facts(
        connection, tenant_id=tenant_id, journey_id=journey_id, di_types=("booking_form", "booking_docket"),
    )), None)
    booking_fields = booking["fields"] if booking else {}
    case = _rows(connection, """
        SELECT old_vehicle_registration, old_vehicle_make_model, quoted_value, actual_value,
               actual_status_code, handover_at_utc, payment_at_utc, resale_at_utc, source_kind
        FROM auditcore.trade_in_cases WHERE tenant_id=:t AND journey_id=:j
        ORDER BY updated_at_utc DESC LIMIT 1""", params)
    trade_in = case[0] if case else None
    if trade_in:
        trade_in["variance"] = _minus(trade_in["actual_value"], trade_in["quoted_value"])
    certificates = _one_per_document(
        _document_facts(connection, tenant_id=tenant_id, journey_id=journey_id,
                        di_types=("scrappage_certificate_of_deposit",)),
        keys=_CERTIFICATE_KEYS,
        identity=("certificate_number", "trade_number", "old_vehicle_registration_number"),
    )
    valuations = _one_per_document(
        _document_facts(connection, tenant_id=tenant_id, journey_id=journey_id, di_types=("valuation_report",)),
        keys=_VALUATION_KEYS,
        identity=("report_number", "registration_number"),
    )
    applicable = booking_fields.get("exchange_applicable")
    if isinstance(applicable, str):
        applicable = applicable.strip().lower() in ("yes", "true", "y", "1")
    return {
        "exchange": {
            "applicable": applicable if isinstance(applicable, bool) else None,
            "value": _money(booking_fields.get("exchange_value")),
        },
        "tradeIn": trade_in,
        "certificates": certificates,
        "valuations": valuations,
    }


_ADDON_COMPONENTS = {
    "accessories": ("accessories_cost", "essential_kit_amount", "genuine_accessories_amount",
                    "non_genuine_accessories_amount"),
    "warranty": ("additional_warranty_amount", "extended_warranty_amount"),
    "insurance": ("insurance_amount",),
}
# The document that proves each add-on was taken.
_ADDON_DOCUMENTS = {
    "accessories": ("accessory_invoice_dms", "accessory_invoice_tally"),
    "warranty": ("ew_invoice",),
    "insurance": ("insurance_cover",),
}
_ADDON_HINTS = {"accessories": ("ACCESS",), "warranty": ("WARRANTY",), "insurance": ("INSUR",)}
_LINE_CATEGORIES = {
    "accessories": ("ACCESSORY_GENUINE", "ACCESSORY_NON_GENUINE"),
    "warranty": ("EXTENDED_WARRANTY",),
    "insurance": ("INSURANCE",),
}
_ITEM_SOURCES = ("accessory_invoice_dms", "accessory_invoice_tally", "customer_invoice_dms", "tax_invoice_tally",
                 "tax_invoice_dms", "tax_invoice", "customer_invoice_dms_v2", "ew_invoice", "rsa_invoice",
                 "invoice_generic")


def _line_items(documents: list[dict[str, Any]], categories: tuple[str, ...]) -> list[dict[str, Any]]:
    """Invoice line items of the given categories, as printed, one per line."""
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None]] = set()
    for doc in documents:
        for entry in _line_entries(doc["fields"]):
            if str(entry.get("line_category") or "").upper() not in categories:
                continue
            name = str(entry.get("description_raw") or entry.get("description") or entry.get("item_code") or "").strip()
            amount = _money(entry.get("net_amount") if entry.get("net_amount") is not None else entry.get("gross_amount"))
            key = (name, amount)
            if not name or key in seen:
                continue
            seen.add(key)
            items.append({"name": name, "amount": amount, "quantity": entry.get("quantity"),
                          "itemCode": entry.get("item_code"), "documentId": doc["documentId"]})
    return items


def _taken_addons(
    connection: Connection, *, tenant_id: str, journey_id: UUID, deal_view: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Whether accessories, an extended warranty and insurance were taken with
    the car, for how much, from whom, and the items bought.

    One answer for every tab: an add-on is taken when a document proves it
    (the accessory invoice, the warranty invoice, the cover note), when an
    invoice lists items of its kind, or when any source prices it above
    zero. The amount is what was billed for it; the booking form's figure
    stands only until an invoice or cover note is read, and its zero never
    hides a policy that exists.
    """
    params = {"t": tenant_id, "j": journey_id}
    by_key = {r["key"]: r for g in deal_view["categories"] for r in g["components"]}
    documents = _document_facts(connection, tenant_id=tenant_id, journey_id=journey_id,
                                di_types=_ITEM_SOURCES + ("insurance_cover",))
    invoices = [d for d in documents if d["documentType"] != "insurance_cover"]
    plans = {str(r["addon_type_code"]).upper(): r for r in _rows(connection, """
        SELECT addon_type_code, provider_name, actual_amount, reference_number FROM auditcore.journey_addons
        WHERE tenant_id=:t AND journey_id=:j""", params)}
    insurer = _rows(connection, """
        SELECT insurer_name, policy_reference, cover_note_reference, insurance_by, agent_intermediary_name,
               agent_intermediary_code, misp_code, standard_premium_amount, actual_premium_amount, add_ons
        FROM auditcore.insurance_records
        WHERE tenant_id=:t AND journey_id=:j ORDER BY updated_at_utc DESC LIMIT 1""", params)
    cover = next((d for d in documents if d["documentType"] == "insurance_cover"), None)
    cover_fields = cover["fields"] if cover else {}
    insurance_row = insurer[0] if insurer else {}
    ew = next(iter(d for d in invoices if d["documentType"] == "ew_invoice"), None)
    ew_fields = ew["fields"] if ew else {}
    details: dict[str, dict[str, Any]] = {
        "accessories": {
            "invoiceNumbers": sorted({str(d["fields"].get("invoice_number")) for d in invoices
                                      if d["documentType"].startswith("accessory_invoice") and d["fields"].get("invoice_number")}),
        },
        "insurance": {
            "insurerName": insurance_row.get("insurer_name") or cover_fields.get("insurer_name"),
            # The policy on file as it reads now (a correction or a re-read included) before the
            # stored record: live 2026-11-11, 21 of 601 records still held an earlier reading.
            "policyNumber": cover_fields.get("policy_number") or insurance_row.get("policy_reference"),
            "policyType": cover_fields.get("policy_type"),
            "coverNoteReference": insurance_row.get("cover_note_reference"),
            # The Deal's decision, not one reading's field (2026-11-03).
            "insuranceBy": insurance_by_label(deal_view.get("insurance") or {}),
            "policyStartDate": cover_fields.get("policy_start_date"),
            "policyEndDate": cover_fields.get("policy_end_date"),
            "issueDate": cover_fields.get("issue_date"),
            "idvAmount": _money(cover_fields.get("idv_amount")),
            "standardPremium": _money(insurance_row.get("standard_premium_amount")),
            "actualPremium": _money(cover_fields.get("premium_amount") or insurance_row.get("actual_premium_amount")),
            "addOns": cover_fields.get("add_ons") or insurance_row.get("add_ons"),
            "agentName": insurance_row.get("agent_intermediary_name") or cover_fields.get("agent_intermediary_name"),
            "agentCode": insurance_row.get("agent_intermediary_code") or cover_fields.get("agent_intermediary_code"),
            "mispCode": insurance_row.get("misp_code") or cover_fields.get("misp_code"),
        },
        "warranty": {
            "planName": ew_fields.get("plan_name"),
            "providerName": ew_fields.get("seller_name"),
            "invoiceNumber": ew_fields.get("invoice_number"),
            "invoiceDate": ew_fields.get("invoice_date"),
            "coverageStartDate": ew_fields.get("coverage_start_date"),
            "coverageEndDate": ew_fields.get("coverage_end_date"),
            "tenureMonths": ew_fields.get("tenure_months"),
        },
    }
    in_deal = (deal_view.get("insurance") or {}).get("inDeal")
    decided = (deal_view.get("insurance") or {}).get("source")
    out: dict[str, dict[str, Any]] = {}
    for kind, components in _ADDON_COMPONENTS.items():
        rows = [by_key[c] for c in components if c in by_key]
        billed = [_dec(r["billed"]) for r in rows if r["billed"] is not None]
        proof = [d for d in invoices if d["documentType"] in _ADDON_DOCUMENTS[kind]]
        if kind == "insurance" and cover:
            proof = [cover]
        items = _line_items(invoices, _LINE_CATEGORIES[kind])
        plan = next((plans[code] for code in plans if any(hint in code for hint in _ADDON_HINTS[kind])), None)
        amount: Decimal | None
        source: str | None
        if billed:
            amount, source = sum(billed, Decimal(0)), "billed"
        elif kind == "insurance" and _dec(insurance_row.get("actual_premium_amount")) is not None:
            amount, source = _dec(insurance_row.get("actual_premium_amount")), "billed"
        elif plan is not None and _dec(plan["actual_amount"]) is not None:
            amount, source = _dec(plan["actual_amount"]), "record"
        else:
            # The booking docket's figure is never what was taken (product
            # owner 2026-11-02: only billing documents count).
            amount, source = None, None
        provider = (plan or {}).get("provider_name")
        if kind == "insurance":
            provider = provider or details["insurance"]["insurerName"]
        if kind == "warranty":
            provider = provider or details["warranty"]["providerName"]
        taken = bool(proof or items or (amount is not None and amount > 0) or (kind == "insurance" and insurer))
        if kind == "insurance" and taken and in_deal is False:
            # A policy on file is not insurance taken with the car until it
            # is confirmed in-house (the Deal's insurance.inDeal): the
            # customer's own, or not yet confirmed (2026-11-03).
            details["insurance"]["notInDeal"] = (
                "The customer's own policy" if decided == "SELF"
                else "Not confirmed in-house: kept out of the deal until the PC confirms")
            taken = False
        add_on = _dec((deal_view.get("summary") or {}).get("accessoriesAddOn")) if kind == "accessories" else None
        if add_on:
            # Accessories bought beyond the NDC (2026-11-12): taken, at what the
            # customer ledger posts over the NDC's charge, added to the NDC's.
            details[kind]["addOn"] = str(add_on)
            taken = True
            amount = sum(billed, Decimal(0)) + add_on
            source = "billed" if billed else "record"
        elif kind != "insurance" and not billed and any(r.get("notTaken") for r in rows) and (
                (deal_view.get("summary") or {}).get("billedSource") == "ACCOUNT_STATEMENT"):
            # The NDC / cost sheet is on file and does not charge it: not taken
            # with the car, whatever invoice of its kind is on file (product
            # owner 2026-11-11: "if EW, RSA, FASTag, accessories absent from
            # NDC ... simply deselect what all is taken by customer.. no tasks
            # for it"). The invoice stays listed below; it prices nothing.
            details[kind]["notOnStatement"] = "Not charged on the NDC / cost sheet: not taken with the car"
            taken, amount, source = False, None, None
        out[kind] = {
            "taken": taken,
            "amount": str(amount) if amount is not None else None,
            "amountSource": source,
            "provider": provider,
            "items": items,
            "details": {k: v for k, v in details[kind].items() if v not in (None, "", [])},
            "documentIds": [d["documentId"] for d in proof],
        }
    return out


def vehicle(connection: Connection, *, tenant_id: str, journey_id: UUID,
            deal_view: dict[str, Any] | None = None) -> dict[str, Any]:
    """``deal_view``: the journey's Deal when the caller has it already (the
    journey export, 2026-11-06), so it is not worked out twice."""
    params = {"t": tenant_id, "j": journey_id}
    product = connection.execute(
        text(
            """
            SELECT jp.model_name_snapshot AS model, jp.variant_name_snapshot AS variant,
                   jp.colour_name_snapshot AS colour, jp.model_code_snapshot AS model_code,
                   jp.variant_code_snapshot AS variant_code, jp.colour_code_snapshot AS colour_code,
                   jp.selection_status, jp.selection_method, jp.selection_score,
                   jp.sku_resolution_remarks, jp.vehicle_category, sku.sku_code, jp.match_basis
            FROM auditcore.journey_products jp
            LEFT JOIN auditcore.product_skus sku ON sku.product_sku_id=jp.product_sku_id
            WHERE jp.tenant_id=:t AND jp.journey_id=:j
            """
        ),
        params,
    ).mappings().first()
    if product is not None:
        # How the SKU was set, in words (review 471 N1: automatic matches are
        # not "Confirmed"; only a PC / TL decision is).
        from audit_core.uc03_model_resolution import BASIS_LABELS

        product = {**dict(product), "match_label": BASIS_LABELS.get(str(product["match_basis"] or ""))}
    units = _rows(connection, """
        SELECT vin, chassis_number, dms_reference, invoice_reference, allocated_at_utc, source_kind
        FROM auditcore.vehicle_records WHERE tenant_id=:t AND journey_id=:j
        ORDER BY updated_at_utc DESC""", params)
    photo_count = connection.execute(
        text(
            """
            SELECT COUNT(*) FROM auditcore.delivery_vehicle_photos
            WHERE tenant_id=:t AND journey_id=:j AND deleted_at_utc IS NULL
              AND COALESCE(view_code, '') <> 'EXTRA'
            """
        ),
        params,
    ).scalar_one()

    # Phase 1's Vehicle panel: what was taken with the car (accessories,
    # extended warranty, insurance) with the items bought -- the same answer
    # the Add-ons tab gives -- the booking facts and how the delivery went.
    if deal_view is None:
        deal_view = deal(connection, tenant_id=tenant_id, journey_id=journey_id)
    addons = _taken_addons(connection, tenant_id=tenant_id, journey_id=journey_id, deal_view=deal_view)

    booking_doc = next(iter(_document_facts(
        connection, tenant_id=tenant_id, journey_id=journey_id, di_types=("booking_form", "booking_docket"),
    )), None)
    form = booking_doc["fields"] if booking_doc else {}
    booking_row = connection.execute(
        text(
            """
            SELECT b.booking_reference, b.booking_confirmation_date, b.deal_type_code, b.deal_source_code,
                   b.lead_source_code, b.expected_delivery_text, b.expected_delivery_date,
                   st.display_name AS sales_staff_name, o.outlet_name, o.address_text AS outlet_address
            FROM auditcore.bookings b
            LEFT JOIN auditcore.dealership_staff st
              ON st.tenant_id=b.tenant_id AND st.dealership_staff_id=b.sales_staff_id
            LEFT JOIN auditcore.journeys jn ON jn.tenant_id=b.tenant_id AND jn.journey_id=b.journey_id
            LEFT JOIN auditcore.dealer_outlets o
              ON o.tenant_id=jn.tenant_id AND o.outlet_id=jn.outlet_id
            WHERE b.tenant_id=:t AND b.journey_id=:j
            ORDER BY b.updated_at_utc DESC LIMIT 1
            """
        ),
        params,
    ).mappings().first()
    b = dict(booking_row) if booking_row else {}
    # What the newest DMS booking dump gives for this booking, matched on its booking or enquiry
    # number (product owner 2026-11-23): its enquiry number, shown when the booking form / docket
    # has none, and its PIN -- the DMS PIN, shown beside the KYC's, never written over it.
    dms_row = connection.execute(
        text(
            """
            SELECT NULLIF(r.raw::jsonb ->> 'ENQUIRY NUMBER', '') AS enquiry,
                   NULLIF(r.raw::jsonb ->> 'CUSTOMER MAILINGPOSTALCODE', '') AS pin
            FROM auditcore.p2_dms_dump_rows r
            JOIN auditcore.p2_dms_dumps u ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id
            WHERE r.tenant_id = :t AND r.journey_id = :j AND r.dump_kind = 'BOOKING' AND r.outcome = 'MATCHED'
              AND r.match_basis IN ('BOOKING_NUMBER', 'ENQUIRY_NUMBER') AND u.status = 'ACTIVE'
            ORDER BY u.business_date DESC, u.uploaded_at_utc DESC LIMIT 1
            """
        ),
        params,
    ).mappings().first()
    dms_enquiry = None if form.get("enquiry_number") or not dms_row else dms_row["enquiry"]
    booking = {
        "bookingReference": form.get("booking_reference_number") or b.get("booking_reference"),
        "enquiryNumber": form.get("enquiry_number") or dms_enquiry,
        "enquiryNumberFromDms": bool(dms_enquiry),
        "dmsPin": dms_row["pin"] if dms_row else None,
        "bookingDate": form.get("booking_date") or (b["booking_confirmation_date"].isoformat() if b.get("booking_confirmation_date") else None),
        "salesConsultant": form.get("sales_person") or b.get("sales_staff_name"),
        "dealerBranch": form.get("dealer_branch") or b.get("outlet_address") or b.get("outlet_name"),
        "dealType": _stored_label(connection, tenant_id=tenant_id, journey_id=journey_id, key="dealTypeLabel"),
        "dealSource": b.get("deal_source_code"),
        "leadSource": b.get("lead_source_code"),
        "expectedDelivery": form.get("expected_delivery_date") or form.get("expected_delivery")
        or (b["expected_delivery_date"].isoformat() if b.get("expected_delivery_date") else None)
        or b.get("expected_delivery_text"),
    }
    delivered = _rows(connection, """
        SELECT actual_delivery_status_code, status_label_snapshot, planned_delivery_at, delivery_intimated_at,
               actual_delivered_at
        FROM auditcore.deliveries WHERE tenant_id=:t AND journey_id=:j ORDER BY updated_at_utc DESC LIMIT 1""",
        params)
    # What the Journey 360 header strip used to carry (removed 2026-09-30 as
    # a duplicate): the registration, financier and insurer on file, and
    # when the journey started. Same sources as the summary.
    head = connection.execute(
        text(
            """
            SELECT j.created_at_utc,
                   (SELECT r.registration_number FROM auditcore.registration_records r
                     WHERE r.tenant_id=j.tenant_id AND r.journey_id=j.journey_id
                       AND r.registration_number IS NOT NULL
                     ORDER BY r.updated_at_utc DESC LIMIT 1) AS registration_number,
                   (SELECT f.provider_name FROM auditcore.finance_records f
                     WHERE f.tenant_id=j.tenant_id AND f.journey_id=j.journey_id
                     ORDER BY f.updated_at_utc DESC LIMIT 1) AS financier,
                   (SELECT i.insurer_name FROM auditcore.insurance_records i
                     WHERE i.tenant_id=j.tenant_id AND i.journey_id=j.journey_id
                     ORDER BY i.updated_at_utc DESC LIMIT 1) AS insurer
            FROM auditcore.journeys j
            WHERE j.tenant_id=:t AND j.journey_id=:j
            """
        ),
        params,
    ).mappings().one()
    return {
        "product": _plain(product) if product else None, "units": units, "photoCount": int(photo_count),
        "addons": addons, "booking": booking, "delivery": delivered[0] if delivered else None,
        "journey": {
            "startedAtUtc": head["created_at_utc"],
            "registrationNumber": head["registration_number"],
            "financier": head["financier"],
            "insurer": head["insurer"],
        },
    }


_CUSTOMER_FIELDS = (
    # (key, label, semantic key of the KYC-reviewed value, or None for a
    # value that only the customer record holds)
    ("enteredName", "Entered name", None),
    ("legalName", "Legal / KYC name", "customer_name"),
    ("pan", "PAN", "pan"),
    ("aadhaar", "Aadhaar", "aadhaar_number"),
    ("dateOfBirth", "Date of birth", "customer_date_of_birth"),
    ("gender", "Gender", "customer_gender"),
    ("mobile", "Mobile", "customer_phone"),
    ("email", "Email", "customer_email"),
    ("address", "Address", "customer_address"),
    ("pincode", "Pincode", "pincode"),
    ("state", "State", "kyc_state"),
    ("district", "District", "kyc_district"),
    ("relationship", "Relationship", "customer_relationship_type"),
    ("relationshipName", "Relationship name", "customer_relationship_name"),
    ("customerType", "Customer type", None),
    ("identityStatus", "Identity status", None),
)


def _masked_phone(value: Any) -> str | None:
    digits = "".join(c for c in str(value or "") if c.isdigit())
    return f"******{digits[-4:]}" if len(digits) >= 4 else None


def customer(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    """The customer as the KYC documents establish them, in Phase 1's
    Customer panel layout: what was entered at booking, what the PAN and
    Aadhaar say (the source of truth once reviewed), and how to reach them.
    Phone numbers are masked to their last four digits, as everywhere else."""
    from audit_core.uc03_journey_reviewed_details import (
        KYC_DOCUMENT_TYPES,
        annotate_and_resolve_reviewed_fields,
        load_reviewed_field_details,
        mask_contact_fields,
    )

    record = connection.execute(
        text(
            """
            SELECT c.display_name, c.legal_name, c.legal_name_status, c.mobile_number, c.mobile_last4,
                   c.email_reference, c.customer_type_code, c.relationship_type, c.relationship_name
            FROM auditcore.journeys j
            JOIN auditcore.customers c ON c.tenant_id=j.tenant_id AND c.customer_id=j.customer_id
            WHERE j.tenant_id=:t AND j.journey_id=:j
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().first()
    rows = load_reviewed_field_details(connection, tenant_id=tenant_id, journey_id=journey_id)
    fields, resolved = annotate_and_resolve_reviewed_fields(rows)
    mask_contact_fields(fields, resolved, full_contact=False)

    def resolved_value(semantic: str) -> tuple[Any, str | None]:
        item = resolved.get(semantic) or {}
        value = item.get("value")
        return (None, None) if value in (None, "") else (value, item.get("documentTypeKey"))

    values: dict[str, Any] = {}
    sources: dict[str, str] = {}
    for key, _, semantic in _CUSTOMER_FIELDS:
        if semantic is None:
            continue
        value, source = resolved_value(semantic)
        if value is not None:
            values[key] = value
            if source:
                sources[key] = str(source)
    kyc_named = str(sources.get("legalName") or "").casefold() in KYC_DOCUMENT_TYPES
    if record is not None:
        values["enteredName"] = record["display_name"]
        if not kyc_named and record["legal_name"]:
            values["legalName"] = record["legal_name"]
        values.setdefault("mobile", _masked_phone(record["mobile_number"] or record["mobile_last4"]))
        values.setdefault("email", record["email_reference"])
        values.setdefault("relationship", record["relationship_type"])
        values.setdefault("relationshipName", record["relationship_name"])
    values["customerType"] = _stored_label(connection, tenant_id=tenant_id, journey_id=journey_id,
                                           key="customerTypeLabel")
    identity = (
        "DOCUMENT_VERIFIED" if kyc_named
        else "VERIFIED" if record is not None and record["legal_name_status"] == "VERIFIED"
        else "CONFLICT" if record is not None and record["legal_name_status"] == "CONFLICT"
        else "PENDING"
    )
    values["identityStatus"] = identity
    return {
        "fields": [
            {"key": key, "label": label, "value": values.get(key), "source": sources.get(key)}
            for key, label, _ in _CUSTOMER_FIELDS
        ],
        "identityStatus": identity,
        "kycDocuments": sorted({str(v) for v in sources.values() if str(v).casefold() in KYC_DOCUMENT_TYPES}),
    }


_INVOICE_TYPES = (
    "customer_invoice_dms", "tax_invoice_tally", "tax_invoice_dms", "tax_invoice", "customer_invoice_dms_v2",
    "accessory_invoice_dms", "accessory_invoice_tally", "ew_invoice", "rsa_invoice", "wholesale_invoice",
    "invoice_generic", "credit_note", "debit_note",
)
# Every invoice that bills the customer: the moment one is on file the deal
# is priced from invoices only (see deal()).
_CUSTOMER_INVOICE_TYPES = frozenset(_INVOICE_TYPES) - {"wholesale_invoice"}
_CUSTOMER_INVOICE_NORM = frozenset(_norm_type(t) for t in _CUSTOMER_INVOICE_TYPES)
_ALL_INVOICE_NORM = frozenset(_norm_type(t) for t in _INVOICE_TYPES)
_VEHICLE_NORM = frozenset(_norm_type(t) for t in VEHICLE_SALE_TYPES)
_INVOICE_HEADER_KEYS = (
    "invoice_number", "invoice_date", "invoice_nature", "invoice_purpose", "source_system", "seller_name",
    "seller_gstin", "buyer_name", "buyer_gstin", "financed_by", "model_name_raw", "variant_raw", "vin_number",
    "chassis_number", "engine_number", "vehicle_registration_number", "plan_name", "coverage_start_date",
    "coverage_end_date", "tenure_months", "narration",
)
_INVOICE_TOTAL_KEYS = (
    "gross_amount_before_discount", "invoice_discount_amount", "taxable_amount", "cgst_amount", "sgst_amount",
    "igst_amount", "cess_amount", "tcs_amount", "round_off_amount", "grand_total_amount",
)
# A debit note prints its own field names; read them as an invoice's.
_DEBIT_NOTE_ALIASES = {
    "debit_note_number": "invoice_number", "debit_note_date": "invoice_date", "dealer_name": "seller_name",
    "customer_name": "buyer_name", "total_amount": "grand_total_amount",
}


def invoices(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    """Every invoice read on the Journey (vehicle, accessories, extended
    warranty, RSA, wholesale, credit and debit notes) with its header, its
    totals and every line item as printed."""
    registry = get_registry()
    documents = []
    for doc in _document_facts(connection, tenant_id=tenant_id, journey_id=journey_id, di_types=_INVOICE_TYPES):
        fields = {**doc["fields"]}
        for source, target in _DEBIT_NOTE_ALIASES.items():
            if source in fields and target not in fields:
                fields[target] = fields[source]
        template = registry.template_for_di_type(doc["documentType"], stage=None)
        raw = fields.get("line_items")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = None
        lines = []
        for entry in raw if isinstance(raw, list) else []:
            if not isinstance(entry, dict):
                continue
            lines.append({
                "description": entry.get("description_raw") or entry.get("description"),
                "category": entry.get("line_category"),
                "itemCode": entry.get("item_code"),
                "hsnSac": entry.get("hsn_sac"),
                "quantity": entry.get("quantity"),
                "unitRate": _money(entry.get("unit_rate")),
                "grossAmount": _money(entry.get("gross_amount")),
                "discountAmount": _money(entry.get("discount_amount")),
                "taxableAmount": _money(entry.get("taxable_amount")),
                "taxRate": entry.get("tax_rate"),
                "taxAmount": _money(entry.get("tax_amount")),
                "netAmount": _money(entry.get("net_amount")),
            })
        documents.append({
            "documentId": doc["documentId"],
            "documentType": doc["documentType"],
            "label": template.display_name,
            "linkedAtUtc": doc["linkedAtUtc"],
            "header": {_camel(k): fields.get(k) for k in _INVOICE_HEADER_KEYS if fields.get(k) not in (None, "")},
            "totals": {_camel(k): _money(fields.get(k)) for k in _INVOICE_TOTAL_KEYS if fields.get(k) not in (None, "")},
            "particulars": fields.get("particulars"),
            "lineItems": lines,
        })
    order = {t: i for i, t in enumerate(_INVOICE_TYPES)}
    documents.sort(key=lambda d: (order.get(d["documentType"], 99), str(d["linkedAtUtc"] or "")))
    return {"documents": documents, "count": len(documents)}


def registration(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    records = _rows(connection, """
        SELECT registration_number, registration_state, registration_territory,
               registration_district, registration_type_code, registration_category_code,
               registration_by, actual_status_code
        FROM auditcore.registration_records WHERE tenant_id=:t AND journey_id=:j
        ORDER BY updated_at_utc DESC""", {"t": tenant_id, "j": journey_id})
    deal_view = as_shown(deal(connection, tenant_id=tenant_id, journey_id=journey_id))
    charges = next((g for g in deal_view["categories"] if g["code"] == "REGISTRATION"), None)
    return {"records": records, "charges": charges}


def delivery(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    stage = read_booking_stage(connection, tenant_id=tenant_id, journey_id=journey_id)
    records = _rows(connection, """
        SELECT planned_delivery_at, delivery_intimated_at, actual_delivered_at,
               actual_delivery_status_code, status_label_snapshot
        FROM auditcore.deliveries WHERE tenant_id=:t AND journey_id=:j
        ORDER BY updated_at_utc DESC""", {"t": tenant_id, "j": journey_id})
    return {"readiness": stage.get("delivery"), "records": records}


# ── compliance and activity ──────────────────────────────────────────────────
_STATUS_ORDER = {
    "FAIL": 0, "ERROR_TERMINAL": 1, "RETRY_PENDING": 2, "WAITING_FOR_FACTS": 3, "PASS": 4, "NOT_APPLICABLE": 5,
}


_DERIVED_SOURCES = {"derived": "computed", "deal_reconciliation": "price masters", "masters": "price masters",
                    "journey": "journey", "payments": "payments"}


def _operand_label(operand: str) -> str | None:
    document, _, field = operand.partition(".")
    if not field:
        return None
    field = field.replace(":", "_").lower()
    document = document.strip("_")
    source = _DERIVED_SOURCES.get(document) or _document_label(document)
    return f"{field_label(field)} ({source})"


def control_labels(connection: Connection) -> dict[str, str]:
    """Human names: the rule catalog title for Audit Core rules, else what a
    Rule Engine control compares ("X (doc) vs Y (doc)"), else the code."""
    titles = {
        str(code): str(title)
        for code, title in connection.execute(
            text("SELECT rule_code, title FROM auditcore.rule_definitions WHERE title IS NOT NULL")
        ).all()
    }
    labels: dict[str, str] = {}
    for control in get_registry().controls.values():
        label = titles.get(control.code)
        operands = control.operands or {}
        if not label and isinstance(operands.get("left"), str) and isinstance(operands.get("right"), str):
            left, right = _operand_label(operands["left"]), _operand_label(operands["right"])
            if left and right:
                label = f"{left} vs {right}"
        labels[control.code] = label or control.code.replace("_", " ").capitalize()
    return labels


def compliance(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    """Every control with its state and reason, grouped by stage."""
    registry = get_registry()
    labels = control_labels(connection)
    rows = connection.execute(
        text(
            """
            SELECT control_code, control_status, status_reason, details, last_evaluated_at_utc
            FROM auditcore.p2_control_state WHERE tenant_id=:t AND journey_id=:j
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().all()
    state = {str(r["control_code"]): r for r in rows}
    groups: dict[str, list[dict[str, Any]]] = {"BOOKING": [], "DELIVERY": []}
    from audit_core.uc03_task_switches import switched_off

    off = switched_off(connection, tenant_id)
    for control in registry.controls.values():
        if control.code in off:
            continue  # switched off for the Project: not shown (2026-11-19)
        row = state.get(control.code)
        details = (row["details"] if row else None) or {}
        item = {
            "code": control.code,
            "label": labels[control.code],
            "category": control.category,
            "severity": control.severity,
            "executor": control.executor,
            "status": str(row["control_status"]) if row else "WAITING_FOR_FACTS",
            "reason": (row["status_reason"] if row else None) or "Waiting for the documents this check needs.",
            "evaluatedAtUtc": row["last_evaluated_at_utc"] if row else None,
            "leftValue": details.get("leftValue"),
            "rightValue": details.get("rightValue"),
        }
        for stage, items in groups.items():
            if control.applies_to_stage(stage):
                items.append(item)
    for items in groups.values():
        items.sort(key=lambda i: (_STATUS_ORDER.get(i["status"], 9), i["label"]))
    return {"stages": groups, "statistics": control_statistics(connection, tenant_id=tenant_id, journey_id=journey_id)}


def activity(connection: Connection, *, tenant_id: str, journey_id: UUID, limit: int = 80) -> dict[str, Any]:
    rows = connection.execute(
        text(
            """
            SELECT event_id, event_type, subject_type, subject_id, details, created_at_utc
            FROM auditcore.p2_activity_events
            WHERE tenant_id=:t AND journey_id=:j AND event_type <> 'FACTS_CHANGED'
            ORDER BY event_id DESC LIMIT :limit
            """
        ),
        {"t": tenant_id, "j": journey_id, "limit": limit},
    ).mappings().all()
    return {"events": [_plain(r) for r in rows]}


# ── duplicates and the compliance report ─────────────────────────────────────
def duplicates(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    """Duplicate-booking pairs touching this Journey, in both directions:
    this booking looks like a duplicate of an earlier one, or an earlier
    booking held here has a later look-alike."""
    rows = connection.execute(
        text(
            """
            SELECT f.audit_finding_id, f.journey_id, f.severity, f.finding_status, f.created_at_utc,
                   f.title, f.description, ev.safe_payload
            FROM auditcore.audit_findings f
            LEFT JOIN LATERAL (
              SELECT safe_payload FROM auditcore.audit_finding_events e
              WHERE e.tenant_id=f.tenant_id AND e.audit_finding_id=f.audit_finding_id
              ORDER BY e.occurred_at_utc LIMIT 1
            ) ev ON true
            WHERE f.tenant_id=:t AND f.finding_type_code='DUPLICATE_BOOKING'
              AND f.finding_status IN ('OPEN','ACKNOWLEDGED')
              AND (f.journey_id=:j OR ev.safe_payload->>'believedOriginalJourneyId' = CAST(:j AS text))
            ORDER BY f.created_at_utc DESC
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().all()
    other_ids = set()
    for r in rows:
        payload = r["safe_payload"] or {}
        other_ids.add(str(payload.get("believedOriginalJourneyId")) if str(r["journey_id"]) == str(journey_id)
                      else str(r["journey_id"]))
    others: dict[str, dict[str, Any]] = {}
    if other_ids:
        for o in connection.execute(
            text(
                """
                SELECT j.journey_id, j.journey_reference, j.created_at_utc,
                       auditcore.shown_name(c.legal_name, c.display_name) AS customer_name, o.outlet_name,
                       NULLIF(concat_ws(' · ', jp.model_name_snapshot, jp.variant_name_snapshot), '') AS vehicle
                FROM auditcore.journeys j
                JOIN auditcore.customers c ON c.tenant_id=j.tenant_id AND c.customer_id=j.customer_id
                JOIN auditcore.dealer_outlets o ON o.tenant_id=j.tenant_id AND o.outlet_id=j.outlet_id
                LEFT JOIN auditcore.journey_products jp ON jp.tenant_id=j.tenant_id AND jp.journey_id=j.journey_id
                WHERE j.tenant_id=:t AND j.journey_id = ANY(CAST(:ids AS uuid[]))
                """
            ),
            {"t": tenant_id, "ids": sorted(i for i in other_ids if i and i != "None")},
        ).mappings().all():
            others[str(o["journey_id"])] = _plain(o)
    pairs = []
    for r in rows:
        payload = r["safe_payload"] or {}
        this_is_duplicate = str(r["journey_id"]) == str(journey_id)
        other = str(payload.get("believedOriginalJourneyId")) if this_is_duplicate else str(r["journey_id"])
        pairs.append({
            "findingId": str(r["audit_finding_id"]),
            "role": "THIS_IS_DUPLICATE" if this_is_duplicate else "THIS_HOLDS_BOOKING",
            "severity": r["severity"],
            "status": r["finding_status"],
            "raisedAtUtc": r["created_at_utc"],
            "matchBasis": payload.get("matchBasis"),
            "matchBasisLabel": _BASIS_LABEL.get(str(payload.get("matchBasis") or ""), payload.get("matchBasis")),
            "matchConfidencePercent": payload.get("matchConfidencePercent"),
            "matchConfidenceLabel": payload.get("matchConfidenceLabel"),
            "originalityBasis": payload.get("originalityBasis"),
            "otherJourney": others.get(other) or {"journey_id": other},
        })
    return {"pairs": pairs}


_BLOCKING_STATES = {"FAIL"}
_INCOMPLETE_STATES = {"WAITING_FOR_FACTS", "RETRY_PENDING", "ERROR_TERMINAL"}


def compliance_report(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    """The legacy compliance report, extended with the Phase 2 control ledger,
    the deal variance, document readiness, duplicate pairs and open tasks,
    plus one verdict a reviewer can sign off against."""
    from audit_core.uc03_compliance_report import build_compliance_report

    legacy = build_compliance_report(connection, tenant_id=tenant_id, journey_id=journey_id).model_dump(mode="json")
    ledger = compliance(connection, tenant_id=tenant_id, journey_id=journey_id)
    deal_view = as_shown(deal(connection, tenant_id=tenant_id, journey_id=journey_id))
    stage = read_booking_stage(connection, tenant_id=tenant_id, journey_id=journey_id)
    tasks = _rows(connection, f"""
        SELECT task_id, title, task_type, priority, assigned_role_code, task_status, due_at_utc, created_at_utc
        FROM auditcore.p2_tasks WHERE tenant_id=:t AND journey_id=:j
          AND task_status NOT IN {_OPEN_TASK_EXCLUDED}
        ORDER BY CASE priority WHEN 'URGENT' THEN 0 WHEN 'HIGH' THEN 1 WHEN 'NORMAL' THEN 2 ELSE 3 END,
                 due_at_utc NULLS LAST""", {"t": tenant_id, "j": journey_id})
    dupes = duplicates(connection, tenant_id=tenant_id, journey_id=journey_id)

    active_stages = ["BOOKING"] + (["DELIVERY"] if str(stage.get("stage", "")).startswith("DELIVERY") else [])
    considered = [c for s in active_stages for c in ledger["stages"][s]]
    seen: set[str] = set()
    unique = [c for c in considered if not (c["code"] in seen or seen.add(c["code"]))]
    failed = [c for c in unique if c["status"] in _BLOCKING_STATES]
    incomplete = [c for c in unique if c["status"] in _INCOMPLETE_STATES]
    gates = stage.get("gates") or {}
    missing_documents = [g for g in gates.values() if not g.get("passed") and g.get("kind") == "DOCUMENT_READY"]
    high_open = int(legacy["summary"]["highOrCriticalOpen"])
    if failed or high_open or dupes["pairs"]:
        verdict, verdict_label = "NON_COMPLIANT", "Issues found"
    elif incomplete or missing_documents or tasks:
        verdict, verdict_label = "INCOMPLETE", "Audit not complete"
    else:
        verdict, verdict_label = "COMPLIANT", "Compliant"
    flagged_lines = [
        {"label": r["label"], "category": g["label"], "standard": r["standard"], "booking": r["booking"],
         "billed": r["billed"], "ledger": r["ledger"], "variance": r["variance"], "flags": r["flags"]}
        for g in deal_view["categories"] for r in g["components"] if r["flags"]
    ] + [
        {"label": d["label"], "category": "Discounts", "standard": d["entitled"], "booking": d["booking"],
         "billed": d["billed"], "ledger": d["ledger"], "variance": d["variance"], "flags": d["flags"]}
        for d in deal_view["discounts"] if d["flags"]
    ]
    # Anyone who can open the Journey may print the report; until the Team
    # Lead has reviewed the completed delivery it is a draft and says so.
    reviewed = connection.execute(
        text(
            """
            SELECT j.review_completed_at_utc,
                   (SELECT e.actor_role_code FROM auditcore.p2_task_events e
                      JOIN auditcore.p2_tasks t ON t.tenant_id=e.tenant_id AND t.task_id=e.task_id
                     WHERE e.tenant_id=j.tenant_id AND e.journey_id=j.journey_id
                       AND t.task_type='DELIVERY_REVIEW' AND e.event_type='COMPLETE_ACTION'
                     ORDER BY e.created_at_utc DESC LIMIT 1) AS reviewer_role
            FROM auditcore.journeys j WHERE j.tenant_id=:t AND j.journey_id=:j
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().one_or_none()
    reviewed_at = reviewed["review_completed_at_utc"] if reviewed else None
    review = {
        "status": "REVIEWED" if reviewed_at else "DRAFT",
        "reviewedAtUtc": reviewed_at,
        "reviewerRole": (reviewed["reviewer_role"] if reviewed else None) or ("TL" if reviewed_at else None),
        "label": (f"Reviewed by the {'Team Lead' if (reviewed or {}).get('reviewer_role') in (None, 'TL') else 'Project Manager'}"
                  if reviewed_at else "Draft: the audit is in progress and the delivery has not been reviewed"),
    }
    return {
        **legacy,
        "review": review,
        "verdict": {"code": verdict, "label": verdict_label,
                    "failedControls": len(failed), "incompleteControls": len(incomplete),
                    "openTasks": len(tasks), "duplicatePairs": len(dupes["pairs"]),
                    "highOrCriticalFindings": high_open},
        "stage": {"code": stage.get("stage"), "gates": gates, "delivery": stage.get("delivery")},
        "controls": {s: ledger["stages"][s] for s in active_stages},
        "controlStatistics": ledger["statistics"],
        "deal": {"summary": deal_view["summary"], "sku": deal_view["sku"], "flaggedLines": flagged_lines},
        "duplicates": dupes["pairs"],
        "openTasks": tasks,
        # The Reviewer's closure summary (product owner 2026-11-04): every open
        # item at closure and the specific answer given for it. None until closed.
        "reviewerClosure": _reviewer_closure(connection, tenant_id=tenant_id, journey_id=journey_id),
        # The crisp report (product owner 2026-11-09): what is on file and what
        # is missed, and -- until a closure decides them -- the observations
        # the closure will list, each with its suggested severity.
        "documentChecklist": _document_checklist(connection, tenant_id=tenant_id, journey_id=journey_id),
        "observationCandidates": _observation_candidates(connection, tenant_id=tenant_id, journey_id=journey_id),
    }


def _document_checklist(connection: Connection, *, tenant_id: str, journey_id: UUID) -> list[dict[str, Any]]:
    from audit_core.uc03_p2_audit_summary import required_documents

    return [{"key": d["key"], "label": d["label"], "stage": d["stage"], "requirement": d["requirement"],
             "reason": d.get("reason"), "onFile": bool(d["onFile"])}
            for d in required_documents(connection, tenant_id=tenant_id, journey_id=journey_id)]


def _observation_candidates(connection: Connection, *, tenant_id: str, journey_id: UUID) -> list[dict[str, Any]]:
    from audit_core.uc03_reviewer_closure import closure_items

    return [{"key": i["key"], "kind": i["kind"], "stage": i.get("stage"), "label": i["label"],
             "detail": i.get("detail"), "suggestedSeverity": i["suggestedSeverity"],
             "suggestedStands": i["suggestedStands"], "prefilledAnswer": i.get("prefilledAnswer")}
            for i in closure_items(connection, tenant_id=tenant_id, journey_id=journey_id)["items"]]


def _closure_state(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    from audit_core.uc03_reviewer_closure import journey_closure_state

    return journey_closure_state(connection, tenant_id=tenant_id, journey_id=journey_id)


def _reviewer_closure(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any] | None:
    from audit_core.uc03_reviewer_closure import latest_closure

    return latest_closure(connection, tenant_id=tenant_id, journey_id=journey_id)


def _timeline(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    from audit_core.uc03_p2_workflow import timeline

    return timeline(connection, tenant_id=tenant_id, journey_id=journey_id)


# ── audit trail: what happened, who did it, how long each step took ─────────
_ACTIVITY_KIND = {
    "JOURNEY_STARTED": "journey",
    "UPLOAD_INITIALIZED": "document", "UPLOAD_ACCEPTED": "document", "UPLOAD_SPLIT_COMPLETE": "document",
    "UPLOAD_DUPLICATE": "document", "P2_WORK_DEAD_LETTER": "document", "JOURNEY_CANCELLED": "journey",
    "DOCUMENTS_GROUPED": "document", "DOCUMENT_READY": "document", "DOCUMENT_SETTLED": "document",
    "DOCUMENT_REPLACEMENT_INITIALIZED": "document", "DOCUMENT_REPLACED": "document",
    "DOCUMENT_REMOVED": "document", "DOCUMENT_VOIDED": "document", "EARLIER_COPY_BACK": "document",
    "CUSTOMER_NAME_CLEARED": "journey", "ENTERED_NAME_FOLLOWS_CUSTOMER": "journey",
    "PAGE_RETRY_REQUESTED": "document", "PAGE_RETYPED": "document",
    "VEHICLE_PHOTO_ADDED": "document", "VEHICLE_PHOTO_REMOVED": "document",
    "FIELD_CORRECTED": "review", "FIELD_CONFIRMED": "review", "RECHECK_REQUESTED": "review",
    "PRICING_DATE_CHANGED": "review",
    "STAGE_CHANGED": "stage",
    "CONTROL_CHANGED": "check",
    "TASK_RAISED": "task", "TASK_VERIFIED": "task",
}

_TASK_CLOSED = ("VERIFIED_COMPLETE", "CANCELLED", "FAILED", "DEAD_LETTER")


def audit(connection: Connection, *, tenant_id: str, journey_id: UUID, limit: int = 300) -> dict[str, Any]:
    """The journey's complete history for a reviewer: the milestones with the
    time between them, every task with when it opened and closed, and one
    ordered stream of everything that happened (uploads, reads, reviews,
    stage changes, task events, checks) with who did it."""
    journey = connection.execute(
        text(
            """
            SELECT j.created_at_utc, j.created_by_display_name, j.review_completed_at_utc,
                   dl.actual_delivered_at,
                   (SELECT MIN(b.created_at_utc) FROM auditcore.p2_upload_batches b
                     WHERE b.tenant_id=j.tenant_id AND b.journey_id=j.journey_id) AS first_upload_at,
                   (SELECT MIN(e.created_at_utc) FROM auditcore.p2_activity_events e
                     WHERE e.tenant_id=j.tenant_id AND e.journey_id=j.journey_id
                       AND e.event_type='DOCUMENT_READY') AS first_document_read_at
            FROM auditcore.journeys j
            LEFT JOIN auditcore.deliveries dl ON dl.tenant_id=j.tenant_id AND dl.journey_id=j.journey_id
            WHERE j.tenant_id=:t AND j.journey_id=:j
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().one()
    stages = {
        str(r["stage_code"]): dict(r)
        for r in connection.execute(
            text(
                """
                SELECT stage_code, business_status, closure_disposition, first_started_at_utc,
                       capture_completed_at_utc, business_completed_at_utc, booking_confirmed_at_utc
                FROM auditcore.journey_stage_states WHERE tenant_id=:t AND journey_id=:j
                """
            ),
            {"t": tenant_id, "j": journey_id},
        ).mappings().all()
    }
    booking = stages.get("BOOKING") or {}
    delivery = stages.get("DELIVERY") or {}
    cancelled = booking.get("business_status") in ("BOOKING_CANCELLED", "DUPLICATE_BOOKING") \
        or booking.get("closure_disposition") == "NO_DELIVERY"

    pc = journey["created_by_display_name"]
    candidates: list[tuple[str, str, Any, str | None]] = [
        ("JOURNEY_STARTED", "Journey started", journey["created_at_utc"], f"PC {pc}" if pc else "PC"),
        ("FIRST_UPLOAD", "First document uploaded", journey["first_upload_at"], "PC"),
        ("FIRST_DOCUMENT_READ", "First document read", journey["first_document_read_at"], "Automatic"),
        ("BOOKING_SUBMITTED", "Booking documents submitted", booking.get("capture_completed_at_utc"), "PC"),
        ("BOOKING_CONFIRMED", "Booking confirmed", booking.get("booking_confirmed_at_utc"), None),
        ("BOOKING_CLOSED", "Booking cancelled" if cancelled else "Booking complete",
         booking.get("business_completed_at_utc"), None),
        ("DELIVERY_STARTED", "Delivery started", delivery.get("first_started_at_utc"), "PC"),
        ("DELIVERY_SUBMITTED", "Delivery documents submitted", delivery.get("capture_completed_at_utc"), "PC"),
        ("GATE_PASS", "Gate pass: vehicle delivered", journey["actual_delivered_at"], None),
        ("DELIVERY_CLOSED", "Delivery complete", delivery.get("business_completed_at_utc"), None),
        ("TL_REVIEWED", "Reviewed by Team Lead", journey["review_completed_at_utc"], "TL"),
    ]
    reached = sorted((c for c in candidates if c[2] is not None), key=lambda c: c[2])
    milestones = []
    previous = None
    for key, label, at, who in reached:
        hours = round((at - previous).total_seconds() / 3600, 1) if previous is not None else None
        milestones.append({"key": key, "label": label, "atUtc": at, "who": who, "hoursSincePrevious": hours})
        previous = at
    pending = [{"key": key, "label": label} for key, label, at, _ in candidates if at is None
               and not (cancelled and key in ("DELIVERY_STARTED", "DELIVERY_SUBMITTED", "GATE_PASS",
                                              "DELIVERY_CLOSED", "TL_REVIEWED"))]

    task_rows = connection.execute(
        text(
            """
            SELECT task_id, title, category, task_type, assigned_role_code, raised_by_role_code, origin_kind,
                   severity, task_status, created_at_utc, verified_at_utc, updated_at_utc,
                   CASE WHEN task_status IN ('VERIFIED_COMPLETE','CANCELLED','FAILED','DEAD_LETTER')
                        THEN COALESCE(verified_at_utc, updated_at_utc) END AS closed_at_utc
            FROM auditcore.p2_tasks WHERE tenant_id=:t AND journey_id=:j
            ORDER BY created_at_utc
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().all()
    tasks = []
    closed_hours: list[float] = []
    for r in task_rows:
        hours = round((r["closed_at_utc"] - r["created_at_utc"]).total_seconds() / 3600, 1) \
            if r["closed_at_utc"] is not None else None
        if hours is not None:
            closed_hours.append(hours)
        tasks.append({
            "taskId": str(r["task_id"]), "title": r["title"], "category": r["category"], "taskType": r["task_type"],
            "role": r["assigned_role_code"], "raisedBy": r["raised_by_role_code"] or ("System" if r["origin_kind"] == "SYSTEM" else None),
            "severity": r["severity"], "status": r["task_status"],
            "openedAtUtc": r["created_at_utc"], "closedAtUtc": r["closed_at_utc"], "hoursOpen": hours,
        })
    task_summary = {
        "opened": len(tasks),
        "closed": len(closed_hours),
        "open": len(tasks) - len(closed_hours),
        "avgHoursToClose": round(sum(closed_hours) / len(closed_hours), 1) if closed_hours else None,
    }

    events: list[dict[str, Any]] = []
    for r in connection.execute(
        text(
            """
            SELECT event_type, subject_type, subject_id, details, created_at_utc
            FROM auditcore.p2_activity_events
            WHERE tenant_id=:t AND journey_id=:j AND event_type <> 'FACTS_CHANGED'
            ORDER BY event_id DESC LIMIT :limit
            """
        ),
        {"t": tenant_id, "j": journey_id, "limit": limit},
    ).mappings().all():
        details = r["details"] or {}
        events.append({
            "atUtc": r["created_at_utc"], "kind": _ACTIVITY_KIND.get(str(r["event_type"]), "other"),
            "type": r["event_type"], "subject": r["subject_id"] if r["subject_type"] != "JOURNEY" else None,
            "who": details.get("actorRole") or details.get("actor_role") or ("PC" if str(r["event_type"]) in ("UPLOAD_ACCEPTED", "UPLOAD_INITIALIZED", "JOURNEY_STARTED", "PAGE_RETRY_REQUESTED", "PAGE_RETYPED") else "Automatic"),
            "details": details,
        })
    for r in connection.execute(
        text(
            """
            SELECT e.event_type, e.actor_role_code, e.comment, e.details, e.created_at_utc, t.title, t.assigned_role_code
            FROM auditcore.p2_task_events e
            JOIN auditcore.p2_tasks t ON t.tenant_id=e.tenant_id AND t.task_id=e.task_id
            WHERE e.tenant_id=:t AND e.journey_id=:j
            ORDER BY e.task_event_id DESC LIMIT :limit
            """
        ),
        {"t": tenant_id, "j": journey_id, "limit": limit},
    ).mappings().all():
        events.append({
            "atUtc": r["created_at_utc"], "kind": "task", "type": f"TASK_{r['event_type']}",
            "subject": r["title"], "who": r["actor_role_code"] or "System",
            "details": {**(r["details"] or {}), **({"comment": r["comment"]} if r["comment"] else {}),
                        "assignedTo": r["assigned_role_code"]},
        })
    for r in connection.execute(
        text(
            """
            SELECT stage_code, event_type, source_kind, actor_role_snapshot, occurred_at_utc
            FROM auditcore.journey_workflow_events WHERE tenant_id=:t AND journey_id=:j
            ORDER BY occurred_at_utc DESC LIMIT :limit
            """
        ),
        {"t": tenant_id, "j": journey_id, "limit": limit},
    ).mappings().all():
        events.append({
            "atUtc": r["occurred_at_utc"], "kind": "stage", "type": str(r["event_type"]).removeprefix("P2_"),
            "subject": r["stage_code"], "who": r["actor_role_snapshot"] or ("Automatic" if r["source_kind"] == "MACHINE" else None),
            "details": {},
        })
    events.sort(key=lambda e: e["atUtc"])

    # How each stage completed: the gates the stage engine evaluated, with
    # their outcome and when, and every rule (Audit Core control or Rule
    # Engine control) that ran for the stage with what it found.
    registry = get_registry()
    gate_rows = connection.execute(
        text(
            """
            SELECT stage_code, gate_key, gate_status, details, evaluated_at_utc
            FROM auditcore.p2_stage_gate_state WHERE tenant_id=:t AND journey_id=:j
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().all()
    gate_state = {(str(r["stage_code"]), str(r["gate_key"])): r for r in gate_rows}
    control_rows = connection.execute(
        text(
            """
            SELECT control_code, control_status, status_reason, details, last_evaluated_at_utc,
                   evaluation_count, executor_type, stage_code
            FROM auditcore.p2_control_state WHERE tenant_id=:t AND journey_id=:j
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().all()
    control_state = {str(r["control_code"]): r for r in control_rows}
    labels = control_labels(connection)
    completion: dict[str, Any] = {}
    for stage_code in ("BOOKING", "DELIVERY"):
        stage_template = registry.stages.get(stage_code)
        stage_row = stages.get(stage_code) or {}
        gates = []
        for gate in (stage_template.gates if stage_template else ()):
            row = gate_state.get((stage_code, gate.key))
            gates.append({
                "key": gate.key, "label": gate.label, "kind": gate.kind,
                "status": str(row["gate_status"]) if row else "WAITING",
                "evaluatedAtUtc": row["evaluated_at_utc"] if row else None,
                "details": dict(row["details"] or {}) if row else {},
            })
        controls = []
        from audit_core.uc03_task_switches import switched_off

        off = switched_off(connection, tenant_id)
        for control in registry.controls.values():
            if not control.applies_to_stage(stage_code) or control.code in off:
                continue  # switched off for the Project: not shown (2026-11-19)
            row = control_state.get(control.code)
            if row is None:
                continue
            details = dict(row["details"] or {})
            controls.append({
                "code": control.code, "label": labels.get(control.code, control.code),
                "executor": str(row["executor_type"] or control.executor),
                "status": str(row["control_status"]), "reason": row["status_reason"],
                "evaluatedAtUtc": row["last_evaluated_at_utc"], "evaluations": int(row["evaluation_count"] or 0),
                "leftValue": details.get("leftValue"), "rightValue": details.get("rightValue"),
            })
        controls.sort(key=lambda c: (_STATUS_ORDER.get(c["status"], 9), c["label"]))
        completion[stage_code.lower()] = {
            "completedAtUtc": stage_row.get("business_completed_at_utc"),
            "status": stage_row.get("business_status"),
            "gates": gates,
            "controls": controls,
            "counts": {
                "fired": len(controls),
                "passed": sum(1 for c in controls if c["status"] == "PASS"),
                "failed": sum(1 for c in controls if c["status"] == "FAIL"),
                "waiting": sum(1 for c in controls if c["status"] not in ("PASS", "FAIL")),
            },
        }
    if len(events) > limit:
        events = events[-limit:]

    # The stage durations and the time each role spent, so one tab holds
    # everything the separate Timeline used to; one query, the rest is known.
    def hours(start: Any, end: Any) -> float | None:
        return round((end - start).total_seconds() / 3600, 1) if start and end else None

    stage_times = {}
    for code in ("BOOKING", "DELIVERY"):
        row = stages.get(code) or {}
        started = row.get("first_started_at_utc") or (journey["created_at_utc"] if code == "BOOKING" else None)
        # Completion is the stage engine's; the Gate Pass date (actual_delivered_at)
        # is a separate milestone above, never completion.
        completed = row.get("business_completed_at_utc")
        stage_cancelled = code == "BOOKING" and cancelled
        stage_times[code] = {
            "status": row.get("business_status"), "startedAtUtc": started,
            "submittedAtUtc": row.get("capture_completed_at_utc"),
            "completedAtUtc": None if stage_cancelled else completed, "cancelled": stage_cancelled,
            "hoursToSubmit": hours(started, row.get("capture_completed_at_utc")),
            "hoursToComplete": None if stage_cancelled else hours(started, completed),
            "bookingConfirmDate": row.get("booking_confirmed_at_utc") if code == "BOOKING" else None,
        }
    roles = [
        {"role": r["role"], "tasks": int(r["tasks"]), "open": int(r["open"]),
         "avgHoursToClose": round(float(r["avg_hours"]), 1) if r["avg_hours"] is not None else None,
         "totalHours": round(float(r["total_hours"] or 0), 1)}
        for r in connection.execute(
            text(
                """
                SELECT assigned_role_code AS role, COUNT(*) AS tasks,
                       COUNT(*) FILTER (WHERE closed_at IS NULL) AS open,
                       AVG(EXTRACT(EPOCH FROM closed_at - created_at_utc) / 3600.0) FILTER (WHERE closed_at IS NOT NULL)
                         AS avg_hours,
                       SUM(EXTRACT(EPOCH FROM COALESCE(closed_at, now()) - created_at_utc) / 3600.0) AS total_hours
                FROM (
                  SELECT assigned_role_code, created_at_utc,
                         CASE WHEN task_status IN ('VERIFIED_COMPLETE','CANCELLED','FAILED','DEAD_LETTER')
                              THEN COALESCE(verified_at_utc, updated_at_utc) END AS closed_at
                  FROM auditcore.p2_tasks WHERE tenant_id=:t AND journey_id=:j
                ) t GROUP BY assigned_role_code ORDER BY assigned_role_code
                """
            ),
            {"t": tenant_id, "j": journey_id},
        ).mappings().all()
    ]

    return {
        "pc": pc,
        "milestones": milestones,
        "pending": pending,
        "stages": stage_times,
        "roles": roles,
        "tasks": {"summary": task_summary, "items": tasks},
        "events": [_plain(e) for e in events],
        "completion": completion,
    }


def _remarks(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    from audit_core.uc03_system_remarks import system_remarks

    return system_remarks(connection, tenant_id=tenant_id, journey_id=journey_id)


BUILDERS = {
    "deal": deal_section,
    # What the system noted on the journey instead of raising a task (product owner 2026-11-15).
    "remarks": _remarks,
    "invoices": invoices,
    "addons": addons,
    "documents": documents,
    "payments": payments_section,
    "vehicle": vehicle,
    "tradein": tradein,
    "customer": customer,
    "registration": registration,
    "delivery": delivery,
    "compliance": compliance,
    "activity": activity,
    "duplicates": duplicates,
    "compliance-report": compliance_report,
    "timeline": _timeline,
    "audit": audit,
    # Built only when its tab is opened (product owner 2026-10-29).
    "audit-summary": lambda connection, *, tenant_id, journey_id: _audit_summary(
        connection, tenant_id=tenant_id, journey_id=journey_id),
}


def _audit_summary(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    from audit_core.uc03_p2_audit_summary import audit_summary

    return audit_summary(connection, tenant_id=tenant_id, journey_id=journey_id)
