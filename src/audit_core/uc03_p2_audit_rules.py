"""uc03_p2_audit_rules.py — the deal-audit checks an auditor runs by hand.

Native Phase 2 controls that read the facts Audit Core already holds (the
Deal sheet, the receipts, the finance and trade-in records, the documents)
and answer the questions a manual deal audit asks:

  Deal undercharged        DEAL_UNDERCHARGED           per price component + net
                           TCS_SHORT                   statutory rate above the threshold
                           TCS_EXCESS                  TCS above 1% of the ex-showroom price
  Excess discount          EXCESS_DISCOUNT             per discount + total
  Short payment            DELIVERED_ON_SHORT_PAYMENT, PAYMENT_AFTER_DELIVERY_WITHIN_GRACE,
                           PAYMENT_AFTER_DELIVERY_BEYOND_GRACE
  Receipts vs invoices     RECEIPTS_EQUAL_INVOICES     all receipts = all invoices, within Rs 1
                           (ACCOUNT_STATEMENT Projects: = the statement's printed net value)
  Financier (DO)           DO_PAYMENT_NOT_RECEIVED, DO_SHORT_PAYMENT
  Trade-in                 TRADE_IN_NOT_RESOLD, TRADE_IN_SOLD_AT_LOSS
  Refund                   POST_DELIVERY_REFUND
  Receipts                 CASH_ABOVE_LIMIT (finding only, no task), PAYMENT_BEFORE_BOOKING
  Third-party payer        THIRD_PARTY_PAYMENT_UNCONFIRMED (PC question),
                           THIRD_PARTY_PAYMENT_UNDECLARED (TL violation)
  Accessories fitted       ACCESSORIES_FITTED_UNCONFIRMED (PC question), ACCESSORY_FITTED_UNBILLED
  Delivery in time         DELIVERY_NOT_COMPLETED_IN_TIME  complete within N days of the printed date
                           (switched off per Project by default, 2026-11-19)

Cash transactions raise no tasks (product owner, 2026-10-31): the cash
intimation question (CASH_INTIMATION_UNCONFIRMED) and its finding
(CASH_NOT_INTIMATED) are retired, and CASH_ABOVE_LIMIT raises its finding
without a task (uc03_p2_task_producer.SUPPRESSED_TASK_CODES).

A "Manual Observations" control cannot be read from a document: its task
asks a question and fails until a PC, TL or PM answers it (the answer and
their remark are the task's completion result); the paired violation
control fails when the answer is No and carries the remark.

Every night (``queue_nightly_review``, P2_NIGHTLY_REVIEW_UTC) the worker
re-runs the Delivery checks for each Journey whose delivery has started and
is not yet reviewed, so the time-based checks fire without a document
event: the settlement window (P2_SETTLEMENT_GRACE_DAYS, 7), the financier
window (P2_FINANCE_DISBURSEMENT_DAYS, 12), the resale window
(P2_TRADE_IN_RESALE_DAYS, 90) and the delivery-completion window
(P2_DELIVERY_COMPLETION_DAYS, 7, from the date printed on the earliest of
the invoice, insurance cover note and gate pass). The completion window
also has its own event: ``schedule_delivery_completion_check`` queues the
checks for the morning the window closes, so the Team Lead's High task,
listing everything still pending, is raised that day.

A failing violation check is an Audit Finding (rule_key = the control code)
with the check's wording; it resolves itself when the check passes, and a
Team Lead may close it from Findings.

Every rule reads only; it records one Execution Log row per run and the
control ledger turns the outcome into a task. Nothing here blocks a real
delivery from being recorded.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import cached_property
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import Connection, text

from audit_core.uc03_p2_dates import parse_extracted_date
from audit_core.uc03_p2_names import same_person
from audit_core.uc03_p2_runtime import enqueue_work
from audit_core.uc03_p2_task_producer import format_value
from audit_core.uc03_read_plausibility import usable_date, usable_name
from audit_core.uc03_rule_execution_log import record_execution

logger = structlog.get_logger(__name__)

# A gap below this is rounding, not a finding (the Rule Engine uses the same).
_TOLERANCE = Decimal(1000)
# Per component or discount line.
_LINE_TOLERANCE = Decimal(100)
# The time windows, in days after delivery, each set per deployment.
_SETTLEMENT_DAYS = int(os.environ.get("P2_SETTLEMENT_GRACE_DAYS", "7"))       # balance due after delivery
_FINANCE_DAYS = int(os.environ.get("P2_FINANCE_DISBURSEMENT_DAYS", "12"))    # financier pays the delivery order
_TRADE_IN_RESALE_DAYS = int(os.environ.get("P2_TRADE_IN_RESALE_DAYS", "90"))  # exchange vehicle resold
# The Delivery must be complete within this many days of the date printed on
# the earliest of the invoice, the insurance cover note and the gate pass.
_DELIVERY_COMPLETION_DAYS = int(os.environ.get("P2_DELIVERY_COMPLETION_DAYS", "7"))
# Statutory limits, set per deployment: a single cash receipt above the
# limit (Income-tax Act s.269ST), TCS on a vehicle priced above the threshold.
_CASH_RECEIPT_LIMIT = Decimal(os.environ.get("P2_CASH_RECEIPT_LIMIT", "200000"))
# No TCS on a car of Rs 9,99,999 or less (product owner 2026-11-04: "it is for
# the cars ... with ex showroom price more than Rs 999999").
_TCS_FREE_UP_TO = Decimal(os.environ.get("P2_TCS_FREE_UP_TO", "999999"))
_TCS_RATE_PERCENT = Decimal(os.environ.get("P2_TCS_RATE_PERCENT", "1"))

_YES = {"value": "YES", "label": "Yes"}
_NO = {"value": "NO", "label": "No", "requiresComment": True}


@dataclass(frozen=True)
class RuleOutcome:
    code: str
    outcome: str  # PASS | FAIL | SKIPPED | ERROR
    reason: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


def _rupees(value: Any) -> str:
    return format_value("amount", value)


def _when(value: date | datetime | None) -> str:
    if value is None:
        return "an unknown date"
    day = value.date() if isinstance(value, datetime) else value
    return day.strftime("%d %b %Y")


def _dec(value: Any) -> Decimal | None:
    from audit_core.uc03_p2_journey360 import _dec as parse

    return parse(value)


def _day(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return parse_extracted_date(value)


# ------------------------------------------------------------------- facts


class _Facts:
    """Everything the rules read, fetched once per evaluation."""

    def __init__(self, connection: Connection, tenant_id: str, journey_id: UUID) -> None:
        self.connection = connection
        self.tenant_id = tenant_id
        self.journey_id = journey_id
        self.today = datetime.now(UTC).date()
        self._params = {"t": tenant_id, "j": journey_id}

    def _rows(self, sql: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.connection.execute(text(sql), self._params).mappings().all()]

    @cached_property
    def _switched_off(self) -> frozenset[str]:
        from audit_core.uc03_task_switches import switched_off

        return switched_off(self.connection, self.tenant_id)

    @cached_property
    def accessories_fitted_check_enabled(self) -> bool:
        """The "accessories fitted are billed" question: on unless switched off for the
        Project in Project Administration (uc03_task_switches; 0213, moved 0245)."""
        return "ACCESSORIES_FITTED_UNCONFIRMED" not in self._switched_off

    @cached_property
    def delivery_in_time_check_enabled(self) -> bool:
        """"Delivery not completed in time": on unless switched off for the Project in
        Project Administration (uc03_task_switches; 0244, moved 0245)."""
        return "DELIVERY_NOT_COMPLETED_IN_TIME" not in self._switched_off

    @cached_property
    def sheet(self) -> dict[str, Any]:
        from audit_core.uc03_p2_journey360 import deal

        return deal(self.connection, tenant_id=self.tenant_id, journey_id=self.journey_id)

    @cached_property
    def ndc_in_doubt(self) -> dict[str, str]:
        """NDC / cost-sheet copies whose charges do not give their printed totals: a
        discount read from them is not judged (product owner 2026-11-17)."""
        from audit_core.uc03_statement_totals import charges_in_doubt

        return charges_in_doubt(self.connection, tenant_id=self.tenant_id, journey_id=self.journey_id)

    @cached_property
    def payments(self) -> list[dict[str, Any]]:
        """Every evidenced payment on an active document, duplicates of the
        same receipt dropped, oldest first."""
        from audit_core.uc03_p2_journey360 import _duplicate_receipts

        rows = self._rows(
            """
            SELECT p.payment_id, p.amount, p.receipt_number, p.receipt_date, p.created_at_utc,
                   p.source_di_document_id, p.receipt_customer_name, p.payment_reference,
                   COALESCE(p.payment_mode_code, p.payment_method_code) AS mode,
                   (SELECT l.counterparty_name FROM auditcore.payment_bank_matches m
                      JOIN auditcore.bank_statement_lines l
                        ON l.tenant_id=m.tenant_id AND l.bank_statement_line_id=m.bank_statement_line_id
                     WHERE m.tenant_id=p.tenant_id AND m.payment_id=p.payment_id AND m.match_status='MATCHED'
                     LIMIT 1) AS counterparty
            FROM auditcore.payments p
            JOIN auditcore.evidence e
              ON e.tenant_id=p.tenant_id AND e.journey_id=p.journey_id AND e.di_document_id=p.source_di_document_id
            WHERE p.tenant_id=:t AND p.journey_id=:j AND p.status_source='EVIDENCE'
              AND e.association_status='ACTIVE' AND p.amount IS NOT NULL
            ORDER BY p.receipt_date ASC NULLS LAST, p.created_at_utc ASC, p.payment_id ASC
            """
        )
        positive = [r for r in rows if Decimal(r["amount"]) > 0]
        duplicates = _duplicate_receipts(positive)
        out = []
        for r in rows:
            if r["payment_id"] in duplicates:
                continue
            out.append({
                "paymentId": str(r["payment_id"]),
                "documentId": str(r["source_di_document_id"]) if r["source_di_document_id"] else None,
                "amount": Decimal(r["amount"]),
                "receiptNumber": r["receipt_number"],
                # A receipt date that cannot be right is not read (read plausibility, 2026-11-16).
                "date": usable_date(r["receipt_date"], "receipt_date"),
                "mode": str(r["mode"] or "").upper(),
                "payer": " ".join(str(r["receipt_customer_name"] or "").split()) or None,
                "counterparty": " ".join(str(r["counterparty"] or "").split()) or None,
                "createdAt": r["created_at_utc"],
            })
        return out

    @cached_property
    def receipts(self) -> list[dict[str, Any]]:
        return [p for p in self.payments if p["amount"] > 0 and p["mode"] != "REFUND"]

    @cached_property
    def refunds(self) -> list[dict[str, Any]]:
        return [p for p in self.payments if p["amount"] < 0 or p["mode"] == "REFUND"]

    @cached_property
    def money(self) -> dict[str, Any]:
        """Money received exactly as the Deal counts it (2026-11-03): the
        Deal's own paid block -- the customer's payment receipts on file (never
        a line of the NDC or the customer ledger: product owner 2026-11-17),
        the loan by the one loan rule, the old vehicle taken in kind, refunds,
        the total -- and the customer's receipts dated, the same receipts
        (uc03_p2_journey360._paid).
        Live 2026-11-03: the payment rules counted only the receipts on file
        and a person-entered sanction, so a loan the NDC, the ERP settlement or
        the ledger gives and the exchanged vehicle read as money short."""
        from audit_core.uc03_p2_journey360 import _paid

        paid = dict(self.sheet["summary"]["paid"])
        dated = _paid(self.connection, tenant_id=self.tenant_id, journey_id=self.journey_id)["customerReceipts"]
        return {**paid, "dated": [{**r, "date": usable_date(r["date"], "receipt_date")} for r in dated]}

    @cached_property
    def receipts_check(self) -> dict[str, Any]:
        """The payment receipts on file against the money the NDC shows
        received (uc03_ledger_receipts.receipts_against_ndc, product owner
        2026-11-17): the receipts not on file are asked for from the PC, never
        counted as money received."""
        from audit_core.uc03_ledger_receipts import receipts_against_ndc

        return receipts_against_ndc(self.connection, tenant_id=self.tenant_id, journey_id=self.journey_id)

    @cached_property
    def missing_receipts_total(self) -> Decimal:
        return Decimal(self.receipts_check["short"])

    @cached_property
    def loan_received(self) -> Decimal:
        from audit_core.uc03_p2_journey360 import _loan_received

        return _loan_received(self.connection, tenant_id=self.tenant_id, journey_id=self.journey_id)

    @cached_property
    def delivery_date(self) -> date | None:
        from audit_core.uc03_p2_journey360 import gate_pass_date

        printed = gate_pass_date(self.connection, tenant_id=self.tenant_id, journey_id=self.journey_id)
        if printed and usable_date(printed[:10], "delivery_date"):
            return date.fromisoformat(printed[:10])
        row = self.connection.execute(
            text(
                """
                SELECT COALESCE(
                  (SELECT actual_delivered_at FROM auditcore.deliveries
                    WHERE tenant_id=:t AND journey_id=:j ORDER BY updated_at_utc DESC LIMIT 1),
                  (SELECT business_completed_at_utc FROM auditcore.journey_stage_states
                    WHERE tenant_id=:t AND journey_id=:j AND stage_code='DELIVERY'))
                """
            ),
            self._params,
        ).scalar_one_or_none()
        return usable_date(_day(row), "delivery_date")

    @cached_property
    def finance(self) -> dict[str, Any] | None:
        rows = self._rows(
            """
            SELECT provider_name, do_reference, financed_amount, loan_disbursement_amount, source_kind,
                   finance_type_code
            FROM auditcore.finance_records WHERE tenant_id=:t AND journey_id=:j
            ORDER BY updated_at_utc DESC LIMIT 1
            """
        )
        if not rows:
            return None
        row = rows[0]
        # A record read from documents (EVIDENCE) holds the RTO challan's
        # hypothecation charges in financed_amount -- Rs 1,500 on every live
        # record, never the loan (product owner 2026-10-27). No document states
        # the sanctioned amount, so only a figure a person entered is one.
        from_documents = row["source_kind"] == "EVIDENCE"
        amount = Decimal(row["financed_amount"] or 0)
        sanction = Decimal(0) if from_documents else amount
        return {
            "provider": row["provider_name"] or "the financier",
            "reference": row["do_reference"],
            "financed": bool(row["finance_type_code"]) or from_documents or sanction > 0,
            "sanction": sanction,
            "hypothecationCharges": amount if from_documents else None,
            "disbursed": Decimal(row["loan_disbursement_amount"] or 0),
        }

    @cached_property
    def trade_in(self) -> dict[str, Any] | None:
        from audit_core.uc03_p2_stage import EXCHANGE_ON_FILE

        # a row alone is not an exchange (see EXCHANGE_ON_FILE)
        rows = self._rows(
            "SELECT old_vehicle_registration, quoted_value, actual_value, handover_at_utc, resale_at_utc, details "
            "FROM auditcore.trade_in_cases WHERE tenant_id=:t AND journey_id=:j AND " + EXCHANGE_ON_FILE +
            " ORDER BY updated_at_utc DESC LIMIT 1"
        )
        if rows:
            row = rows[0]
            details = dict(row["details"] or {})
            resale_value = next(
                (details[k] for k in ("resaleValue", "resale_value", "resalePrice", "resale_price", "saleValue")
                 if details.get(k) not in (None, "")), None,
            )
            return {
                "registration": row["old_vehicle_registration"] or "the exchange vehicle",
                "cost": _dec(row["actual_value"]) or _dec(row["quoted_value"]),
                "handover": _day(row["handover_at_utc"]),
                "resale": _day(row["resale_at_utc"]),
                "resaleValue": _dec(resale_value),
            }
        # An exchange is on the deal when a valuation report is on file or a
        # billing document takes the old vehicle in kind (the Deal's
        # oldVehicle); the booking docket's "exchange applicable" is
        # information only (product owner 2026-11-02).
        valuation = self.documents("valuation_report")
        in_kind = _dec(((self.sheet.get("summary") or {}).get("paid") or {}).get("oldVehicle"))
        if valuation or (in_kind is not None and in_kind > 0):
            fields = valuation[0]["fields"] if valuation else {}
            return {
                "registration": fields.get("registration_number") or "the exchange vehicle",
                "cost": _dec(fields.get("final_offer_value")),
                "handover": None, "resale": None, "resaleValue": None,
            }
        return None

    @cached_property
    def delivery_clock(self) -> dict[str, Any] | None:
        """The earliest date printed on an invoice, the insurance cover note or
        the gate pass: {"date", "document"}; None until one is read. A date
        before the programme's floor is a misreading the PC has been asked
        to fix (task #19, 2026-09-30): it never starts the clock."""
        found: list[tuple[date, str]] = []
        for doc in self.documents("customer_invoice_dms", "tax_invoice_tally", "insurance_cover", "gate_pass"):
            fields = doc["fields"]
            for key in ("invoice_date", "issue_date", "policy_start_date", "delivery_date"):
                printed = usable_date(fields.get(key), "issue_date" if key == "policy_start_date" else key)
                if printed:
                    found.append((printed, doc["documentType"]))
        if not found:
            return None
        printed, document_type = min(found)
        return {"date": printed, "document": document_type.replace("_", " ")}

    @cached_property
    def delivery_complete(self) -> bool:
        return self.connection.execute(
            text("SELECT delivery_completion_state='COMPLETE' FROM auditcore.p2_journey_runtime "
                 "WHERE tenant_id=:t AND journey_id=:j"),
            self._params,
        ).scalar_one_or_none() or False

    @cached_property
    def delivery_pending(self) -> list[str]:
        """What still stands between this Journey and a completed Delivery,
        in the stage engine's own words: the documents missing, the vehicle
        proof, the PC tasks open."""
        from audit_core.uc03_p2_registry import get_registry
        from audit_core.uc03_p2_stage import condition_reasons, requirement_items

        pending: list[str] = []
        reasons = condition_reasons(self.connection, tenant_id=self.tenant_id, journey_id=self.journey_id)
        missing = [
            i["label"] for i in requirement_items(self.connection, get_registry(), tenant_id=self.tenant_id,
                                                  journey_id=self.journey_id, stage="DELIVERY", reasons=reasons)
            if i["required"] and not i["received"]
        ]
        if missing:
            pending.append("documents missing: " + ", ".join(missing))
        gates = self._rows(
            """
            SELECT gate_key, details FROM auditcore.p2_stage_gate_state
            WHERE tenant_id=:t AND journey_id=:j AND stage_code='DELIVERY' AND gate_status<>'PASS'
            ORDER BY gate_key
            """
        )
        optional = {g.key for g in get_registry().stages["DELIVERY"].gates if g.optional}
        for gate in gates:
            details = dict(gate["details"] or {})
            if gate["gate_key"] == "REQUIRED_DOCUMENTS":
                continue  # named above
            if gate["gate_key"] in optional:
                continue  # holds nothing: the vehicle photos (product owner 2026-11-27)
            if gate["gate_key"] == "PC_TASKS_CLOSED":
                # The tasks that hold the file: the gate's own (manual verification, 2026-11-27).
                titles = [str(t.get("title")) for t in details.get("tasks") or []]
                count = int(details.get("pendingCount") or len(titles))
                if count:
                    pending.append(f"{count} manual verification task(s) open: " + "; ".join(titles))
                continue
            pending.append(str(details.get("action") or details.get("label") or gate["gate_key"]).rstrip("."))
        return pending

    @cached_property
    def booking_date(self) -> date | None:
        # A booking date that cannot be right is not read (read plausibility, 2026-11-16).
        booking = self.documents("booking_form", "booking_docket")
        printed = usable_date((booking[0]["fields"] if booking else {}).get("booking_date"), "booking_date")
        if printed:
            return printed
        return usable_date(_day(self.connection.execute(
            text("SELECT booking_confirmation_date FROM auditcore.bookings WHERE tenant_id=:t AND journey_id=:j"),
            self._params,
        ).scalar_one_or_none()), "booking_date")

    @cached_property
    def customer_name(self) -> str | None:
        row = self.connection.execute(
            text(
                """
                SELECT c.legal_name FROM auditcore.journeys j
                JOIN auditcore.customers c ON c.tenant_id=j.tenant_id AND c.customer_id=j.customer_id
                WHERE j.tenant_id=:t AND j.journey_id=:j AND c.legal_name_status='VERIFIED'
                """
            ),
            self._params,
        ).scalar_one_or_none()
        return usable_name(row)

    @cached_property
    def customer_pans(self) -> set[str]:
        """The customer's PAN numbers, as read on the PAN cards on the booking."""
        from audit_core.uc03_p2_file_identity import pans_in_text

        rows = self.connection.execute(
            text(
                """
                SELECT x.effective_value #>> '{}' FROM auditcore.evidence e
                JOIN auditcore.journey_document_extracted_fields x
                  ON x.tenant_id=e.tenant_id AND x.journey_id=e.journey_id AND x.di_document_id=e.di_document_id
                WHERE e.tenant_id=:t AND e.journey_id=:j AND e.association_status='ACTIVE'
                  AND e.document_type_key='pan_card' AND x.field_key='pan_number'
                """
            ),
            self._params,
        ).scalars().all()
        return {pan for value in rows for pan in pans_in_text(value)}

    def documents(self, *types: str) -> list[dict[str, Any]]:
        from audit_core.uc03_p2_journey360 import _document_facts

        return _document_facts(self.connection, tenant_id=self.tenant_id, journey_id=self.journey_id, di_types=types)

    def answer(self, code: str) -> dict[str, Any] | None:
        """The PC's latest answer to a question control's task, or None."""
        row = self.connection.execute(
            text("SELECT completion_result FROM auditcore.p2_tasks WHERE tenant_id=:t AND dedupe_key=:k"),
            {"t": self.tenant_id, "k": f"control:{self.journey_id}:{code}"},
        ).scalar_one_or_none()
        result = dict(row or {})
        value = str((result.get("details") or {}).get("answer") or "").upper()
        submitted = result.get("submittedAt")
        if not value or not submitted:
            return None
        return {"value": value, "at": datetime.fromisoformat(str(submitted)), "comment": result.get("comment")}


# ------------------------------------------------------- bucket 1: the deal


def _standards_known(facts: _Facts) -> bool:
    return any(c["standard"] is not None for g in facts.sheet["categories"] for c in g["components"])


def _charged(row: dict[str, Any] | None) -> Decimal | None:
    """What the customer is charged for a component: what a billing document
    charges, never the booking docket's offer (product owner 2026-11-02: no
    booking value is used to calculate a variance)."""
    if row is None:
        return None
    return _dec(row["billed"]) if row.get("billed") is not None else None


_NO_STANDARD = "No standard price on record yet: the model must be resolved against a published price list first."


def _pricing_date_rejected(facts: _Facts) -> str | None:
    """Why the deal has no pricing date it can use -- the booking date was read
    as a date before the programme or after today, i.e. misread -- or None.
    A date a person applied always stands."""
    from audit_core.uc03_p2_dates import unusable_pricing_date_reason

    applied = facts.connection.execute(
        text("SELECT pricing_effective_on FROM auditcore.bookings WHERE tenant_id=:t AND journey_id=:j"),
        facts._params,
    ).scalar_one_or_none()
    if applied is not None:
        return None
    booking = facts.documents("booking_form", "booking_docket")
    if not booking:
        return None
    return unusable_pricing_date_reason((booking[0]["fields"] or {}).get("booking_date"))


def deal_undercharged(facts: _Facts) -> RuleOutcome:
    code = "DEAL_UNDERCHARGED"
    # A misread booking date prices nothing (2026-10-29, calibration): the
    # check waits for the corrected date instead of failing on prices it
    # could not have.
    rejected = _pricing_date_rejected(facts)
    if rejected:
        return RuleOutcome(code, "SKIPPED", f"Not checked until the booking date is corrected: {rejected}.")
    if not _standards_known(facts):
        return RuleOutcome(code, "SKIPPED", _NO_STANDARD)
    # Registration on a scrappage deal: the Deal takes the scrappage concession
    # off the RTO standard itself (2026-11-17, uc03_scrappage_registration.apply_concession),
    # so the line's standard is already what the customer could be charged and
    # this check reads the concession from the Deal instead of working it out again.
    from audit_core import uc03_scrappage_registration as scrappage_rule

    explained: list[dict[str, Any]] = []
    for group in facts.sheet["categories"]:
        for row in group["components"]:
            applied = row.get("scrappageConcession")
            if applied:
                explained.append({"key": row["key"], "label": row["label"],
                                  "standard": Decimal(str(applied["masterStandard"])),
                                  "charged": _dec(row.get("current")) if row.get("current") is not None
                                  else Decimal(str(applied["standard"])),
                                  "concession": Decimal(str(applied["concession"])),
                                  "source": applied.get("source"), "scrappage": applied.get("evidence"),
                                  "codOnFile": applied.get("codOnFile")})
    block = facts.sheet.get("scrappage") or {}
    scrappage_on_file = scrappage_rule.scrappage_evidence(
        cod_documents=len(block.get("certificates") or []), scrappage_discounts=block.get("benefits") or [])
    short: list[dict[str, Any]] = []
    # A registration charged at less than half its standard may be a BH-series
    # registration: the PC is asked (product owner 2026-11-15,
    # uc03_registration_closures).
    from audit_core.uc03_registration_closures import is_low as registration_is_low

    low_registration: list[dict[str, Any]] = []
    for group in facts.sheet["categories"]:
        for row in group["components"]:
            # 2026-10-20: measured on the figure the deal stands at (the
            # invoice once it is on file); a line still awaiting its own
            # document, or left out of the deal (Self insurance, a breakdown
            # part), is not a shortfall.
            if row.get("awaiting") or row.get("excluded") or row.get("partOf"):
                continue
            standard = _dec(row["standard"])
            charged = _dec(row.get("current")) if "current" in row else _charged(row)
            if standard is None or charged is None:
                continue
            gap = standard - charged
            note = None
            if gap > _LINE_TOLERANCE and row["key"] in scrappage_rule.REGISTRATION_KEYS:
                # Not taken as the concession by the Deal: say how it stands against one.
                note = scrappage_rule.assess_line(standard=standard, charged=charged,
                                                  scrappage=scrappage_on_file).get("note")
                if registration_is_low(standard=_dec(row.get("standardMaster")) or standard, charged=charged):
                    low_registration.append({"key": row["key"], "label": row["label"], "standard": str(standard),
                                             "charged": str(charged)})
                    asked = "less than half the standard: the PC is asked whether it is a BH registration"
                    note = f"{note}; {asked}" if note else asked
            if gap > _LINE_TOLERANCE:
                short.append({"key": row["key"], "label": row["label"], "standard": str(standard),
                              "charged": str(charged), "short": str(gap),
                              "source": (_billed_on(row, charged) if row["billed"] is not None
                                         else "nothing billed" if row.get("currentSource") == "not_invoiced"
                                         else "booking form"),
                              **({"note": note} if note else {})})
    concession_details = {"scrappageConcession": [
        {k: (str(v) if isinstance(v, Decimal) else v) for k, v in e.items()} for e in explained]}
    explained_text = "; ".join(
        f"{e['label']}: the price master's {_rupees(e['standard'])} less the scrappage concession of "
        f"{_rupees(e['concession'])} ({e.get('source') or 'scrappage'}), not counted as short" for e in explained)
    net = facts.sheet["summary"]["net"]
    net_standard, net_current = _dec(net["standard"]), _dec(net["current"])
    net_gap = net_standard - net_current if net_standard is not None and net_current is not None else None
    if not short and (net_gap is None or net_gap <= _TOLERANCE):
        reason = "Every price component is charged at or above its standard price"
        return RuleOutcome(code, "PASS", reason + (f" ({explained_text})." if explained else "."),
                           concession_details)
    parts = [
        f"{s['label']}: {_rupees(s['charged'])} on the {s['source']} against the standard {_rupees(s['standard'])} "
        f"({_rupees(s['short'])} short{'; ' + s['note'] if s.get('note') else ''})"
        for s in short
    ]
    if net_gap is not None and net_gap > _TOLERANCE:
        parts.append(f"Net deal {_rupees(net_current)} against the standard {_rupees(net_standard)} "
                     f"({_rupees(net_gap)} short{', after the scrappage concession' if explained else ''})")
    if explained:
        parts.append(explained_text)
    return RuleOutcome(code, "FAIL", "; ".join(parts) + ".", {
        "findingTitle": "Deal charged below the standard price",
        "components": short,
        "netStandard": str(net_standard) if net_standard is not None else None,
        "netCurrent": str(net_current) if net_current is not None else None,
        "netShort": str(net_gap) if net_gap is not None else None,
        **concession_details,
        "lowRegistration": low_registration,
    })


def excess_discount(facts: _Facts) -> RuleOutcome:
    # 2026-10-31 (product owner: "Excess Discount tab is empty"): what was
    # given, the entitlement and the line tolerance are read through
    # uc03_discount_given, which the Excess Discount tab reads too, so the tab
    # lists exactly the discounts this rule raises its task on.
    # 2026-11-06 (product owner, re-evaluation of the list): a line with no
    # master to compare with is not an over-grant (its reason is reported);
    # the part of a consumer offer the unused accessories kit covers is the
    # KIT_GIVEN_AS_CASH check's, not this one's. Per line, as before.
    from audit_core import uc03_discount_given as dg

    code = "EXCESS_DISCOUNT"
    # A line no document gives anything on (the Management Referral line
    # is always on the sheet, opted out by default) is no discount yet.
    if not any(dg.has_figure(r) for r in facts.sheet["discounts"]):
        return RuleOutcome(code, "PASS", "No discount on this deal.")
    judged = [i for i in dg.assess_view(facts.sheet, getattr(facts, "ndc_in_doubt", None)) if i["status"] != dg.UNKNOWN]
    if not judged:
        return RuleOutcome(code, "SKIPPED", "The entitlement of the discounts given is not known yet.")
    if not dg.standards_known(facts.sheet):
        return RuleOutcome(code, "SKIPPED", _NO_STANDARD)
    over: list[dict[str, Any]] = []
    total_given = total_entitled = Decimal(0)
    for item in judged:
        if item["status"] == dg.KIT_AS_CASH:
            continue  # the same line's assessment after the kit follows
        row, given, entitled = item["row"], item["given"], item["entitled"]
        if item["status"] in (dg.IF_NOT_INHOUSE, dg.FIGURES_DISAGREE, dg.READING_IN_DOUBT):
            # Within a higher grid tier (in-house insurance / EW), or the
            # statement and the Tally ledger disagree on the figure: not counted
            # as excess (product owner 2026-11-14), nor against the others.
            entitled = given
        total_given += given
        total_entitled += entitled
        if item["status"] == dg.OVER:
            over.append({"key": row["key"], "label": row["label"], "entitled": str(entitled),
                         "given": str(given), "extra": str(given - entitled)})
    extra_total = total_given - total_entitled
    doubt = [i for i in judged if i["status"] == dg.READING_IN_DOUBT]
    doubt_note = "; ".join(f"{i['row']['label']} {_rupees(i['given'])}" for i in doubt)
    if not over and extra_total <= _TOLERANCE and doubt:
        # Product owner 2026-11-17: an NDC that does not add up is not read with certainty;
        # its discounts are judged once the reading is corrected (task: NDC rows do not add up).
        why = str(doubt[0]["reason"])
        if not why.startswith("the NDC does not add up: "):
            # two NDC pages give the line different amounts (2026-12-01), or no total of its
            # page has the line in it (2026-12-02): excess, not confirmed
            return RuleOutcome(code, "SKIPPED", f"Excess not confirmed: {doubt_note} -- {why}.")
        return RuleOutcome(code, "SKIPPED", f"Not judged yet: {doubt_note} read from an NDC that does not add up "
                                            f"({why.removeprefix('the NDC does not add up: ')}).")
    if not over and extra_total <= _TOLERANCE:
        return RuleOutcome(code, "PASS", f"Discounts of {_rupees(total_given)} given within the entitlement "
                                         f"of {_rupees(total_entitled)}.")
    parts = [
        (f"{o['label']}: {_rupees(o['given'])} given with no entitlement on record"
         if Decimal(o["entitled"]) == 0
         else f"{o['label']}: {_rupees(o['given'])} given against an entitlement of {_rupees(o['entitled'])} "
              f"({_rupees(o['extra'])} extra)")
        for o in over
    ]
    parts.append(f"Total discount {_rupees(total_given)} against {_rupees(total_entitled)} entitled"
                 + (f" ({_rupees(extra_total)} extra)" if extra_total > 0 else ""))
    return RuleOutcome(code, "FAIL", "; ".join(parts) + ".", {
        "findingTitle": "Discount given beyond the entitlement",
        "discounts": over, "totalGiven": str(total_given), "totalEntitled": str(total_entitled),
        "extra": str(extra_total),
    })


def kit_given_as_cash(facts: _Facts) -> RuleOutcome:
    """Retired as a check of its own. A consumer offer above the scheme's cash is
    the EXCESS_DISCOUNT check's (product owner 2026-11-29: "cash above the cash
    offer is excess"); only the part the deal charges for and takes off -- the
    accessories the kit gives free -- is the scheme given in kind, said here and
    in the journey's system remarks. The check stays so the tasks it raised
    before close on re-evaluation."""
    from audit_core import uc03_discount_given as dg

    code = "KIT_GIVEN_AS_CASH"
    availed = [i for i in dg.assess_view(facts.sheet, getattr(facts, "ndc_in_doubt", None))
               if i.get("schemeAvailed")]
    if not availed:
        return RuleOutcome(code, "PASS", "No consumer-scheme benefit in kind was taken off within the consumer offer.")
    return RuleOutcome(code, "PASS", "; ".join(scheme_availed_text(i) for i in availed) + ".")


def scheme_availed_text(item: dict[str, Any]) -> str:
    """"Consumer offer / scheme discount Rs 18,000 given: the consumer scheme
    availed: cash Rs 13,000, Free accessories Rs 5,000 charged on the deal and
    taken off"."""
    from audit_core import uc03_discount_given as dg

    return f"{item['row']['label']} {_rupees(item['given'])} given: {dg.scheme_availed_words(item, _rupees)}"


def cash_above_limit(facts: _Facts) -> RuleOutcome:
    code = "CASH_ABOVE_LIMIT"
    over = [r for r in _cash(facts) if r["amount"] > _CASH_RECEIPT_LIMIT]
    if not over:
        return RuleOutcome(code, "PASS", f"No cash receipt above {_rupees(_CASH_RECEIPT_LIMIT)}.")
    return RuleOutcome(code, "FAIL", (
        f"{_cash_lines(over)}: above the {_rupees(_CASH_RECEIPT_LIMIT)} limit for a single cash receipt."
    ), {"findingTitle": "Cash receipt above the statutory limit", "paymentIds": [r["paymentId"] for r in over]})


# A receipt shortly before the booking docket is an observation, not a finding:
# the token is taken on the day and the docket entered in the DMS later. One
# day allowed from 2026-11-14 (327 open findings were mostly that one day);
# widened 2026-11-19 -- product owner: "payment dated before booking tasks can
# be move to informational if it is for less than 3 days gap". So a gap of 1 or
# 2 days is an observation; 3 days or more stays a finding with its TL task.
_PAYMENT_BEFORE_BOOKING_GRACE_DAYS = 2


def payment_before_booking(facts: _Facts) -> RuleOutcome:
    code = "PAYMENT_BEFORE_BOOKING"
    if not facts.receipts:
        return RuleOutcome(code, "PASS", "No payment on this deal yet.")
    booked = facts.booking_date
    if booked is None:
        return RuleOutcome(code, "SKIPPED", "The booking date has not been read yet.")
    before = [r for r in facts.receipts if r["date"] and r["date"] < booked]
    early = [r for r in before if (booked - r["date"]).days > _PAYMENT_BEFORE_BOOKING_GRACE_DAYS]
    observed = [r for r in before if r not in early]

    def _lines(rows: list[dict[str, Any]]) -> str:
        return "; ".join(f"{_rupees(r['amount'])} on {_when(r['date'])}"
                         + (f" (receipt {r['receiptNumber']})" if r["receiptNumber"] else "") for r in rows)

    note = (f" Observation: {_lines(observed)} received before the booking docket, within the "
            f"{_PAYMENT_BEFORE_BOOKING_GRACE_DAYS} days allowed (informational, no task).") if observed else ""
    observation = {"observations": [r["paymentId"] for r in observed]} if observed else {}
    if not early:
        if observed:
            return RuleOutcome(code, "PASS", f"No payment {_PAYMENT_BEFORE_BOOKING_GRACE_DAYS + 1} or more days "
                               f"before the booking on {_when(booked)}."
                               + note, observation)
        return RuleOutcome(code, "PASS", f"Every payment is dated on or after the booking on {_when(booked)}.")
    return RuleOutcome(code, "FAIL", f"{_lines(early)}: dated {_PAYMENT_BEFORE_BOOKING_GRACE_DAYS + 1} or more days "
                       "before the booking on "
                       f"{_when(booked)}." + note,
                       {"findingTitle": "Payment dated before the booking",
                        "paymentIds": [r["paymentId"] for r in early], **observation})


def booking_date_unusable(facts: _Facts) -> RuleOutcome:
    """The booking date cannot price this deal (product owner, 2026-10-24:
    "for date if the issue is there, make it critical finding").

    A date before the programme began or after today is a misread, not a fact
    -- ``uc03_p2_dates.before_floor`` says so, and until 2026-10-24 the
    resolver priced deals on such dates anyway, found no price book and
    reported a masters gap. A booking form read as 2024-08-21 on a deal booked
    in October 2026 is the live example.

    This is a CRITICAL finding and not only a task because nothing on the deal
    can be audited without it: no pricing date means no price book, which means
    no standard price, which means not one commercial control can run. The task
    asks a PC to correct the date; the finding records that the deal was not
    audited, which is the part that matters to an audit.
    """
    code = "BOOKING_DATE_UNUSABLE"
    from audit_core.uc03_p2_dates import unusable_pricing_date_reason

    applied = facts.connection.execute(
        text("SELECT pricing_effective_on FROM auditcore.bookings WHERE tenant_id=:t AND journey_id=:j"),
        facts._params,
    ).scalar_one_or_none()
    if applied is not None:
        return RuleOutcome(code, "PASS", f"Priced on {_when(applied)}, applied by a person.")
    booking = facts.documents("booking_form", "booking_docket")
    if not booking:
        return RuleOutcome(code, "SKIPPED", "No booking form or docket has been read yet.")
    raw = (booking[0]["fields"] or {}).get("booking_date")
    why = unusable_pricing_date_reason(raw)
    if why is None:
        return RuleOutcome(code, "PASS", f"Priced on {_when(_day(raw))}, which the programme can use.")
    # SKIPPED, not FAIL (product owner 2026-10-29, calibration; replaces the
    # CRITICAL finding of 2026-10-24): a misread date is a reading to correct,
    # not a finding against the deal. The PC's booking-date task still asks
    # for the correction (uc03_p2_task_producer.sync_booking_date_task).
    return RuleOutcome(
        code, "SKIPPED",
        f"This deal has no date it can be priced on: {why}. Nothing on it is priced -- no standard "
        "price, no SKU check and no commercial finding -- until the booking date is corrected.",
        {"readAs": str(raw) if raw is not None else None, "reason": why},
    )


def _billed_on(row: dict[str, Any], amount: Decimal) -> str:
    """The billing document a line's figure is on, as the Deal names it (the
    NDC, the cost sheet, the ledger, the invoice) -- not "the invoice" for
    every line (2026-11-03: the NDC's RTO figure was reported as the
    invoice's)."""
    for source in row.get("sources") or []:
        figure = _dec(source.get("amount"))
        if (figure is not None and abs(figure - amount) <= 1 and source.get("document")
                and "booking" not in str(source.get("documentType") or "")):
            return str(source["document"])
    return "bill"


def _tcs_at_one_percent(facts: _Facts, code: str) -> RuleOutcome | tuple[Decimal, Decimal, Decimal, str]:
    """The one TCS reckoning both checks share (product owner 2026-11-04):
    "TCS is always 1% of exshowroom", checked "for both more than 1% and less
    than 1% of ex showroom price", "for the cars with ex showroom price more
    than Rs 999999", in one place with no branch by document. The ex-showroom
    and the TCS are the Deal's own figures, whichever bill they came from."""
    rows = {c["key"]: c for g in facts.sheet["categories"] for c in g["components"]}
    price = _charged(rows.get("ex_showroom_price"))
    if price is None:
        return RuleOutcome(code, "SKIPPED", "The ex-showroom price has not been read yet.")
    if price <= _TCS_FREE_UP_TO:
        return RuleOutcome(code, "PASS", f"Ex-showroom price {_rupees(price)}: no TCS on a car of "
                                                   f"{_rupees(_TCS_FREE_UP_TO)} or less.")
    due = (price * _TCS_RATE_PERCENT / 100).quantize(Decimal("0.01"))
    charged = _charged(rows.get("tcs_amount")) or Decimal(0)
    where = _billed_on(rows["tcs_amount"], charged) if rows.get("tcs_amount") and charged else "bills"
    return price, due, charged, where


def tcs_short(facts: _Facts) -> RuleOutcome:
    """TCS less than 1% of the ex-showroom price."""
    code = "TCS_SHORT"
    found = _tcs_at_one_percent(facts, code)
    if isinstance(found, RuleOutcome):
        return found
    price, due, charged, where = found
    if due - charged > _LINE_TOLERANCE:
        return RuleOutcome(code, "FAIL", (
            f"TCS {_rupees(charged)} on the {where} is less than {_TCS_RATE_PERCENT}% of the ex-showroom price "
            f"{_rupees(price)} ({_rupees(due)}): {_rupees(due - charged)} short."
        ), {"findingTitle": "TCS below 1% of the ex-showroom price", "expected": str(due), "observed": str(charged)})
    return RuleOutcome(code, "PASS", f"TCS {_rupees(charged)} against {_rupees(due)} ({_TCS_RATE_PERCENT}% of the "
                                     f"ex-showroom price {_rupees(price)}).")


def tcs_excess(facts: _Facts) -> RuleOutcome:
    """TCS more than 1% of the ex-showroom price: overcharged, or a figure
    read wrongly -- either way a person looks at it."""
    code = "TCS_EXCESS"
    found = _tcs_at_one_percent(facts, code)
    if isinstance(found, RuleOutcome):
        return found
    price, due, charged, where = found
    if charged - due > _LINE_TOLERANCE:
        return RuleOutcome(code, "FAIL", (
            f"TCS {_rupees(charged)} on the {where} is more than {_TCS_RATE_PERCENT}% of the ex-showroom price "
            f"{_rupees(price)} ({_rupees(due)}): {_rupees(charged - due)} above. Check the figure on the {where} "
            f"-- overcharged, or read wrongly."
        ), {"findingTitle": "TCS above 1% of the ex-showroom price", "expected": str(due), "observed": str(charged)})
    return RuleOutcome(code, "PASS", f"TCS {_rupees(charged)} against {_rupees(due)} ({_TCS_RATE_PERCENT}% of the "
                                     f"ex-showroom price {_rupees(price)}).")


def figure_implausible(facts: _Facts) -> RuleOutcome:
    """A figure the Deal took from a document that cannot be right for a car
    (product owner 2026-11-04: "pls do check you are reading the correct
    values in NDC and Cost sheet.. it cant be possible to be so horribly
    wrong"). Live on 3 Nov: an NDC's ex-showroom read as Rs 19,285 (its TCS),
    an insurance premium of Rs 2,51,540 on a Rs 6,30,500 car, a premium of
    Re 1. Each is named with the document it was read from, for a person to
    check the reading or the bill."""
    code = "FIGURE_IMPLAUSIBLE"
    rows = {c["key"]: c for g in facts.sheet["categories"] for c in g["components"]}
    vehicle = rows.get("ex_showroom_price")
    price = _charged(vehicle)
    if price is None or price <= 0:
        return RuleOutcome(code, "SKIPPED", "The ex-showroom price has not been read yet.")
    odd: list[str] = []

    def note(row: dict[str, Any], amount: Decimal, why: str) -> None:
        odd.append(f"{row.get('label') or row['key']} {_rupees(amount)} on the {_billed_on(row, amount)}: {why}")

    standard = _dec(vehicle.get("standard"))
    if standard and (price < standard / 2 or price > standard * Decimal("1.5")):
        note(vehicle, price, f"against the price master's {_rupees(standard)}")
    for key, row in rows.items():
        if key == "ex_showroom_price" or row.get("partOf") or row.get("excluded"):
            continue
        amount = _charged(row)
        if amount is None or amount <= 0:
            continue
        if amount > price:
            note(row, amount, f"more than the ex-showroom price {_rupees(price)}")
        elif key == "insurance_amount" and not (price * Decimal("0.005") <= amount <= price * Decimal("0.12")):
            note(row, amount, f"not a premium for a car of {_rupees(price)} (0.5% to 12% of its price)")
        elif key == "road_tax_registration" and amount > price * Decimal("0.2"):
            note(row, amount, f"more than 20% of the ex-showroom price {_rupees(price)}")
    if odd:
        return RuleOutcome(code, "FAIL", "Figures that cannot be right -- check the reading or the bill: "
                           + "; ".join(odd) + ".", {"findingTitle": "A figure read that cannot be right",
                                                    "figures": odd})
    return RuleOutcome(code, "PASS", "Every figure is within the range a car's deal can have.")


# ----------------------------------------------- bucket 2: after delivery


_NO_DELIVERY_DATE = "The delivery date is not known yet (no gate pass or delivery record)."


def _at_delivery(facts: _Facts) -> dict[str, Any] | RuleOutcome:
    """What was payable and what was covered when the vehicle left, on the
    Deal's own figures (2026-11-03): its payable, the loan it counts (the
    financier's money), the old vehicle it takes in kind, less refunds, and
    the customer's receipts dated on or before the delivery day."""
    delivered = facts.delivery_date
    if delivered is None:
        return RuleOutcome("", "SKIPPED", _NO_DELIVERY_DATE)
    payable = _dec(facts.sheet["summary"]["payable"])
    if payable is None:
        return RuleOutcome("", "SKIPPED", "No net payable yet: the vehicle's price is not on a billing document "
                                          "(NDC, cost sheet or vehicle invoice).")
    money = facts.money
    if money.get("loanUnknown"):
        return RuleOutcome("", "SKIPPED", "Financed deal: the loan amount is not on file, so what was owed at "
                                          "delivery cannot be told.")
    received = sum((r["amount"] for r in money["dated"] if r["date"] is None or r["date"] <= delivered), Decimal(0))
    loan = _dec(money.get("loan")) or Decimal(0)
    old_vehicle = _dec(money.get("oldVehicle")) or Decimal(0)
    refunds = _dec(money.get("refunds")) or Decimal(0)
    covered = received + loan + old_vehicle - refunds
    return {"delivered": delivered, "payable": payable, "received": received, "committed": loan,
            "loanSource": money.get("loanSource"), "oldVehicle": old_vehicle, "refunds": refunds,
            "covered": covered, "short": payable - covered}


def _received_in_all(facts: _Facts) -> Decimal:
    """All money received, as the Deal counts it (its paid total)."""
    return _dec(facts.money.get("total")) or Decimal(0)


def _awaiting_receipts(facts: _Facts, short: Decimal, tolerance: Decimal) -> str | None:
    """Why a shortfall is not judged yet: the receipts on file fall short by no
    more than the NDC shows received with no payment receipt on file. Those receipts are asked for from the PC (PAYMENT_RECEIPT_MISSING)
    -- one task for one cause, not a second finding beside it; the money is
    judged once they are on file. None when the shortfall is larger than that,
    or nothing is missing."""
    if short <= tolerance:
        return None
    # The NDC's payment lines do not add up to the total it prints: what it shows received
    # is not known, so neither is a shortfall the receipts would explain (one cause, one
    # task: the NDC reading, product owner 2026-11-17).
    check = getattr(facts, "receipts_check", None) or {}
    if check.get("status") == "HELD" and check.get("heldFor") == "PAYMENTS_OFF":
        return (f"The payment receipts on file are {_rupees(short)} short, and the NDC's payments cannot be "
                f"read with certainty: {check.get('held')} The payments are judged once it is.")
    missing = facts.missing_receipts_total
    if missing <= 0 or short > missing + tolerance:
        return None
    return (f"The payment receipts on file are {_rupees(short)} short, and the NDC shows "
            f"{_rupees(missing)} received with no payment receipt on file. Judged once those receipts are "
            f"uploaded (see Payment receipt missing).")


def delivered_on_short_payment(facts: _Facts) -> RuleOutcome:
    code = "DELIVERED_ON_SHORT_PAYMENT"
    state = _at_delivery(facts)
    if isinstance(state, RuleOutcome):
        return RuleOutcome(code, state.outcome, state.reason)
    if (awaiting := _awaiting_receipts(facts, state["short"], _TOLERANCE)) is not None:
        return RuleOutcome(code, "SKIPPED", awaiting)
    if state["short"] > _TOLERANCE:
        committed = (f" plus the loan of {_rupees(state['committed'])}"
                     + (f" ({state['loanSource']})" if state["loanSource"] else "")) if state["committed"] else ""
        old_vehicle = f" and the old vehicle at {_rupees(state['oldVehicle'])}" if state["oldVehicle"] else ""
        refunds = f", less {_rupees(state['refunds'])} refunded" if state["refunds"] else ""
        return RuleOutcome(code, "FAIL", (
            f"Delivered on {_when(state['delivered'])} with {_rupees(state['received'])} received{committed}"
            f"{old_vehicle}{refunds} against {_rupees(state['payable'])} payable ({_rupees(state['short'])} short)."
        ), {"findingTitle": "Vehicle delivered on short payment",
            "deliveredOn": state["delivered"].isoformat(), "payable": str(state["payable"]),
            "receivedByDelivery": str(state["received"]), "financed": str(state["committed"]),
            "oldVehicle": str(state["oldVehicle"]), "refunds": str(state["refunds"]),
            "short": str(state["short"])})
    return RuleOutcome(code, "PASS", f"Paid by delivery: {_rupees(state['covered'])} against "
                                     f"{_rupees(state['payable'])} payable.")


# --------------------------------------------- receipts equal all invoices
#
# Decision 2026-10-19 (product owner): receipts carry no Booking or Delivery
# stage, and once the deal is settled every receipt together equals every
# invoice together -- to within Rs 1. A bank loan is paid to the dealer
# against a dealer receipt, so it is already a receipt (no finance figure is
# added); an exchange appears on the invoice as a discount or a line item, so
# it is already in the invoice total.
#
# Invoices counted (2026-10-20, R2): every distinct customer invoice once --
# vehicle (every vehicle-sale invoice type), accessory, extended-warranty and
# RSA invoices, generic invoices and debit notes, less credit notes. The same
# invoice in DMS and Tally, or uploaded twice, is one invoice (same family and
# invoice number; without a number, same date and total); a DMS and a Tally
# invoice with different numbers are two invoices and both count. The
# dealer's wholesale (OEM) invoice is the dealer's purchase, not the
# customer's bill, and is left out. One car has one vehicle invoice: when
# more than one is on file the Deal raises it for a Team Lead, and each is
# counted here as billed until the cancelled one is voided.
_INVOICE_TOLERANCE = Decimal(1)
_INVOICE_TOTAL_FIELDS = ("grand_total_amount", "total_amount")


def _invoice_bills(facts: _Facts) -> tuple[list[dict[str, Any]], list[str]]:
    """The invoices that count toward the bill, each with its signed amount,
    and the names of any counted invoice whose total could not be read."""
    from audit_core.uc03_invoice_materialization import (
        FAMILY_CREDIT_NOTE,
        FAMILY_VEHICLE,
        plausible_from,
        select_invoices,
    )
    from audit_core.uc03_p2_journey360 import (
        _INVOICE_TYPES,
        _invoice_fields,
        read_invoice,
    )

    readings = [
        read_invoice(d["documentType"], _invoice_fields(d["fields"]), document_id=d["documentId"])
        for d in facts.documents(*_INVOICE_TYPES)
    ]
    selection = select_invoices(readings, plausible_from=plausible_from(
        facts.connection, tenant_id=facts.tenant_id, journey_id=facts.journey_id))
    bills: list[dict[str, Any]] = []
    unreadable: list[str] = []
    for group in selection["groups"]:
        # A vehicle invoice reversed in full by a credit note, and that
        # credit note, are both left out (review S4).
        if group["family"] not in _COUNTED_FAMILIES or group["cancelled"] or group.get("pendingCancellation"):
            continue
        rep = group["representative"]
        label = rep["documentType"].replace("_", " ")
        amount = rep["grandTotal"] if rep["grandTotal"] is not None else rep["netPayable"]
        if amount is None:
            number = rep["number"]
            unreadable.append(f"{label} {number}" if number else label)
            continue
        signed = -abs(amount) if group["family"] == FAMILY_CREDIT_NOTE else amount
        bills.append({"documentId": rep["documentId"], "documentType": rep["documentType"],
                      "number": rep["numberKey"], "amount": signed,
                      "vehicle": group["family"] == FAMILY_VEHICLE,
                      "copies": [r["documentId"] for r in group["copies"] if r is not rep]})
    return bills, unreadable


_COUNTED_FAMILIES = frozenset({"VEHICLE", "ACCESSORY", "EXTENDED_WARRANTY", "RSA", "OTHER", "DEBIT_NOTE",
                               "CREDIT_NOTE"})


def _not_counted(facts: _Facts) -> list[dict[str, Any]]:
    """Amounts the dealer may also have collected on its receipts but which
    no invoice carries: the insurance premium of a dealer-arranged policy and
    the RTO challan. Shown beside the comparison, not added to it.

    TODO(2026-10-20, product owner): whether the dealer collected the premium
    and the road tax through its own receipts cannot be read from the
    documents on file. Count them once a reliable signal exists (for example
    the PC confirming "collected by dealer" per line); until then they are
    listed so the Team Lead can see them, never guessed into the total."""
    out: list[dict[str, Any]] = []
    rows = {r["key"]: r for g in facts.sheet["categories"] for r in g["components"]}
    insurance = rows.get("insurance_amount")
    if insurance and not insurance.get("excluded") and insurance.get("billedFrom") == "document":
        out.append({"line": "insurance_amount", "amount": insurance["billed"],
                    "reason": "insurance cover premium (dealer-arranged unless the PC says Self)"})
    rto = rows.get("road_tax_registration")
    if rto and rto.get("billed") is not None:
        out.append({"line": "road_tax_registration", "amount": rto["billed"], "reason": "RTO challan"})
    return out


# The form's own arithmetic agrees within this (uc03_statement_totals.ADDS_UP_TOLERANCE).
_FORM_ADDS_UP = Decimal(10)


def _total_receipts_to_confirm(fields: dict[str, Any], read: Any) -> dict[str, Any] | None:
    """For an NDC form that prints no net value but a Total Cost and Total Receipts (Utkal's
    "Final Vehicle Accounts Statement"): the money the form shows received, to set the money
    received against (product owner 2026-11-27: "for utkal you use total receipts for
    confirmation"). None when the form prints neither.

    The form's Total Receipts is not money alone. Read only on live, 27 Nov, of 576 such NDCs:
    on 315 it is the payment lines (the money receipts, the financier's D/O) PLUS the discount
    rows -- the form lists its discounts on the receipts side -- with the old vehicle's value in
    27 of them; on 129 the payment lines alone (151 carry no discount); on 132 it agrees with
    neither. A discount is not money received, so it comes off -- only where the form's own
    figures show it inside the total. Where the rows do not add up to the total either way, the
    reading is in doubt: ``held`` says so and the rule raises no finding (one cause, one task: the
    rows that do not add up), while the closure gate still compares the money receipts uploaded
    with the printed total less the discount rows."""
    from audit_core.uc03_account_statement import _amount

    cost, printed = _amount(fields.get("total_cost")), _amount(fields.get("total_receipts"))
    if cost is None or cost <= 0 or printed is None or printed <= 0:
        return None
    given = sum(read.discounts.values(), Decimal(0))
    old = read.old_vehicle_value or Decimal(0)
    loan = read.financer or Decimal(0)
    lines = sum((amount for _, amount in read.received), Decimal(0))
    # The financier's payment listed among the received lines too is one payment (uc03_ledger_receipts).
    listed = bool(loan) and any(abs(amount - loan) <= 1 for _, amount in read.received)
    money_lines = lines if listed else lines + loan

    def agrees(*inside: Decimal) -> bool:
        return abs(printed - money_lines - sum(inside, Decimal(0))) <= _FORM_ADDS_UP

    held = None
    if agrees() or (old > 0 and agrees(old)):
        discounts_inside, old_inside = Decimal(0), not agrees()
    elif given > 0 and (agrees(given) or (old > 0 and agrees(given, old))):
        discounts_inside, old_inside = given, not agrees(given)
    else:
        # The form's own rows do not add up to its total: a row of it was misread. The rule
        # raises no finding on such a reading (``held``). For closing a file the comparison is
        # still made (product owner 2026-11-27: the money receipts uploaded against the NDC's
        # Total Receipts, not the NDC against itself): the printed total and the discount rows
        # are enough, by the form's convention -- its discounts are counted in Total Receipts.
        discounts_inside, old_inside = given, True
        held = (f"The account statement prints no net value, and its payment lines as read "
                f"({_rupees(money_lines)}) do not add up to the Total Receipts it prints "
                f"({_rupees(printed)}). The money is compared once its reading is corrected.")
    # The Deal counts the old vehicle taken in kind as money received: on the form's side too.
    money = printed - discounts_inside + (old if old > 0 and not old_inside else Decimal(0))
    how = "the Total Receipts printed on the account statement"
    if discounts_inside:
        how += f" ({_rupees(printed)}) less the discounts counted in it ({_rupees(discounts_inside)})"
    if old > 0 and not old_inside:
        how += f" with the old vehicle's value ({_rupees(old)})"
    return {"money": money, "printed": printed, "discounts": discounts_inside, "how": how, "held": held}


def _discount_name(key: str) -> str:
    """A discount line as the Deal page names it."""
    from audit_core.uc03_p2_journey360 import _DISCOUNT_LABELS

    return _DISCOUNT_LABELS.get(key) or key.replace("_", " ").capitalize()


def _receipts_equal_statement(facts: _Facts, *, judged_now: bool = False) -> RuleOutcome:
    """MAHINDRA ORISSA (product owner, 2026-10-26): the receipts are compared
    with the net value / final price printed on the dealer's account
    statement, used as printed -- not with the invoices. The statement's own received lines are not used."""
    from audit_core.uc03_account_statement import (
        KIND_FORM,
        combine_statements,
        line_rows,
        load_ledger_documents,
        statement_kind,
        statement_total,
    )
    from audit_core.uc03_statement_totals import (
        SHOWN_BY_TOTAL_RECEIPTS,
        discounts_after_net_value,
    )

    code = "RECEIPTS_EQUAL_INVOICES"
    # ``judged_now``: the same comparison without the wait for the settlement window -- what the
    # stage engine's closure gate asks (money_equals_what_is_billed, product owner 2026-11-27).
    forms = []
    for document in load_ledger_documents(facts.connection, tenant_id=facts.tenant_id, journey_id=facts.journey_id):
        rows = line_rows(document["fields"].get("line_items"))
        if statement_kind(rows) == KIND_FORM:
            forms.append((document, rows))
    if not forms:
        return RuleOutcome(code, "SKIPPED", "No account statement has been read yet.")
    # Every copy on file is read; the latest dated full copy is the statement.
    read, copies = combine_statements(forms)
    document = copies.primary
    if read is None or document is None:
        return RuleOutcome(code, "SKIPPED", "No account statement has been read yet.")
    if read.conflicts or read.unmapped:
        lines = [str(u["label"]) for u in read.unmapped] + [str(c["key"]) for c in read.conflicts]
        return RuleOutcome(code, "SKIPPED", (
            "The account statement has lines that could not be read with certainty (" + ", ".join(lines) + "); "
            "the receipts are compared once they are cleared."
        ))
    billed = statement_total(document["fields"], read)
    by_receipts: dict[str, Any] | None = None
    if billed is None:
        # A form that prints no net value: Total Cost, Total Receipts and a balance (Utkal's
        # "Final Vehicle Accounts Statement"). Product owner 2026-11-27: "for utkal you use total
        # receipts for confirmation".
        by_receipts = _total_receipts_to_confirm(document["fields"], read)
        if by_receipts is None:
            return RuleOutcome(code, "SKIPPED", "The account statement shows no net value or final price.")
        if by_receipts.get("held") and not judged_now:
            return RuleOutcome(code, "SKIPPED", str(by_receipts["held"]))
        billed = by_receipts["money"]
    # The NDC prints discounts among its credits, beside the money received, and strikes its
    # net value before them (2026-11-23, ADI-RD-261101-051: charges Rs 11,86,208 = the printed
    # net value; "CASH DISCOUNT Rs 3,000" in the credits; Total Receipts Rs 11,92,789; balance
    # Rs 6,581). A discount is not money received: the customer owes the net value less the
    # discounts given after it. Which those are is read from the form's own figures, discount
    # by discount (2026-11-29: Aditya's net value is after the scheme discount and before the
    # "Other discount", so a net value that was not the charges alone was compared as printed
    # and every such deal read as short by its other discount -- 101 of 310 deliveries short
    # of the NDC; uc03_statement_totals.discounts_after_net_value). Where the figures show
    # nothing, the net value stands as printed.
    printed = billed
    given = sum(read.discounts.values(), Decimal(0))
    after_net = (discounts_after_net_value(document["fields"], read, printed)
                 if by_receipts is None and given > 0 else None)
    less = after_net["amount"] if after_net else Decimal(0)
    less_discounts = less > 0
    if less_discounts:
        billed = printed - less
    delivered = facts.delivery_date
    if delivered is None and not judged_now:
        return RuleOutcome(code, "SKIPPED", _NO_DELIVERY_DATE)
    settles = delivered + timedelta(days=_SETTLEMENT_DAYS) if delivered else None
    if settles is not None and facts.today <= settles and not judged_now:
        return RuleOutcome(code, "SKIPPED", (
            f"Receipts are compared with the account statement once the settlement window closes on "
            f"{_when(settles)} ({_SETTLEMENT_DAYS} days after delivery on {_when(delivered)})."
        ))
    # The money received as the Deal counts it (2026-11-03): the customer's
    # payment receipts on file, the loan by the one loan rule and
    # the old vehicle taken in kind, less refunds. Live: the receipts alone
    # were compared, so every loan the financier paid with no dealer receipt
    # read as the customer's shortfall.
    money = facts.money
    if money.get("loanUnknown"):
        return RuleOutcome(code, "SKIPPED", "Financed deal: the loan amount is not on file, so the money received "
                                            "cannot be compared with the account statement yet.")
    received = _received_in_all(facts) + (_dec(money.get("refunds")) or Decimal(0))
    refunded = _dec(money.get("refunds")) or Decimal(0)
    net = received - refunded
    gap = net - billed
    refund_text = f" less {_rupees(refunded)} refunded" if refunded else ""
    how = "the net value printed on the account statement"
    if less_discounts:
        named = ", ".join(_discount_name(key) for key in after_net["keys"])
        shown = ("its Total Receipts count them beside the money" if after_net["shownBy"] == SHOWN_BY_TOTAL_RECEIPTS
                 else "its net value is its charges before them")
        how = (f"the net value printed on the account statement ({_rupees(printed)}) less the discounts it gives "
               f"after it ({named}: {_rupees(less)}; {shown})")
    if by_receipts is not None:
        how = by_receipts["how"]
    details = {"statementTotal": str(billed), "statementNetPrinted": str(printed) if by_receipts is None else None,
               "statementTotalReceiptsPrinted": str(by_receipts["printed"]) if by_receipts is not None else None,
               "comparedWith": "TOTAL_RECEIPTS" if by_receipts is not None else "NET_VALUE",
               "statementDiscounts": (str(less) if less_discounts else
                                      str(by_receipts["discounts"]) if by_receipts and by_receipts["discounts"] else None),
               "statementDiscountsAfterNet": list(after_net["keys"]) if less_discounts else None,
               "statementDiscountsShownBy": after_net["shownBy"] if less_discounts else None,
               "statementReceivedLines": str(read.receipts),
               "received": str(received), "refunded": str(refunded), "difference": str(gap),
               "receipts": str(money.get("receipts")), "loan": str(money.get("loan")),
               "loanSource": money.get("loanSource"), "oldVehicle": money.get("oldVehicle"),
               "documentId": str(document["documentId"])}
    if abs(gap) <= _INVOICE_TOLERANCE:
        return RuleOutcome(code, "PASS", (
            f"Money received {_rupees(received)}{refund_text} matches {how}, {_rupees(billed)}."
        ), details)
    if (awaiting := _awaiting_receipts(facts, -gap, _INVOICE_TOLERANCE)) is not None:
        return RuleOutcome(code, "SKIPPED", awaiting, details)
    direction = "short of" if gap < 0 else "more than"
    return RuleOutcome(code, "FAIL", (
        f"Money received {_rupees(received)}{refund_text} (receipts, loan and old vehicle as the Deal counts them) "
        f"is {_rupees(abs(gap))} {direction} {how}, {_rupees(billed)}."
    ), {**details, "findingTitle": "Receipts do not equal the account statement"})


def receipts_equal_invoices(facts: _Facts, *, judged_now: bool = False) -> RuleOutcome:
    from audit_core.uc03_deal_source_policy import account_statement_is_source_of_truth

    if account_statement_is_source_of_truth(facts.connection, tenant_id=facts.tenant_id):
        return _receipts_equal_statement(facts, judged_now=judged_now)
    code = "RECEIPTS_EQUAL_INVOICES"
    bills, unreadable = _invoice_bills(facts)
    if not any(b["vehicle"] for b in bills):
        return RuleOutcome(code, "SKIPPED", "No vehicle invoice has been read yet.")
    if unreadable:
        return RuleOutcome(code, "SKIPPED", "The total could not be read on: " + ", ".join(unreadable) + ".")
    delivered = facts.delivery_date
    if delivered is None and not judged_now:
        return RuleOutcome(code, "SKIPPED", _NO_DELIVERY_DATE)
    settles = delivered + timedelta(days=_SETTLEMENT_DAYS) if delivered else None
    if settles is not None and facts.today <= settles and not judged_now:
        return RuleOutcome(code, "SKIPPED", (
            f"Receipts are compared with the invoices once the settlement window closes on {_when(settles)} "
            f"({_SETTLEMENT_DAYS} days after delivery on {_when(delivered)})."
        ))
    invoiced = sum((b["amount"] for b in bills), Decimal(0))
    received = sum((r["amount"] for r in facts.receipts), Decimal(0))
    refunded = sum((abs(r["amount"]) for r in facts.refunds), Decimal(0))
    net = received - refunded
    gap = net - invoiced
    counted = f"{len(bills)} invoice{'s' if len(bills) != 1 else ''}"
    refund_text = f" less {_rupees(refunded)} refunded" if refunded else ""
    details = {"invoiced": str(invoiced), "received": str(received), "refunded": str(refunded),
               "difference": str(gap), "invoices": [{**b, "amount": str(b["amount"])} for b in bills],
               "notCounted": _not_counted(facts)}
    if abs(gap) <= _INVOICE_TOLERANCE:
        return RuleOutcome(code, "PASS", (
            f"Receipts {_rupees(received)}{refund_text} match the {counted} totalling {_rupees(invoiced)}."
        ), details)
    direction = "short of" if gap < 0 else "more than"
    return RuleOutcome(code, "FAIL", (
        f"Receipts {_rupees(received)}{refund_text} are {_rupees(abs(gap))} {direction} the {counted} "
        f"totalling {_rupees(invoiced)}."
    ), {**details, "findingTitle": "Receipts do not equal the invoices"})


# For closing a file the money may be more than the NDC, or short of it by less than this
# (product owner 2026-11-27: "short by less than Rs 100, and more than NDC is ok").
CLOSURE_SHORT_ALLOWED = Decimal(100)


def money_equals_what_is_billed(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    """For the stage engine's closure gate (product owner 2026-11-27: "Money receipts of dealership
    should be present and it should be equal to the sum of the NDC total... then it should be
    marked closed"): the dealership's payment receipts are on file, and the money received covers
    what the customer was billed -- the NDC where the account statement is the source of truth
    (Mahindra Orissa; its net value, or its Total Receipts on a form that prints none), the
    invoices elsewhere.

    The one comparison of RECEIPTS_EQUAL_INVOICES, judged now: the rule waits for the settlement
    window before it raises a finding; a file whose money already agrees need not wait to close.
    For closing, money more than the NDC is accepted, and so is a shortfall under
    CLOSURE_SHORT_ALLOWED ("short by less than Rs 100, and more than NDC is ok"); the rule's own
    finding on such a difference is unchanged. Anything the rule cannot compare yet (no NDC read,
    lines in doubt, no total printed, the loan amount not on file) keeps the file open, with the
    rule's reason."""
    facts = _Facts(connection, tenant_id, journey_id)
    receipts = len(facts.receipts)
    if not receipts:
        return {"passed": False, "state": "NO_RECEIPTS", "receiptCount": 0,
                "reason": "No payment receipt of the dealership is on file."}
    outcome = receipts_equal_invoices(facts, judged_now=True)
    details = outcome.details or {}
    difference = _dec(details.get("difference"))
    accepted = outcome.outcome != "PASS" and difference is not None and difference > -CLOSURE_SHORT_ALLOWED
    reason = outcome.reason
    if accepted:
        reason = (f"{reason} Accepted for closing the file: "
                  + ("more than billed." if difference > 0
                     else f"short by less than {_rupees(CLOSURE_SHORT_ALLOWED)}."))
    return {"passed": outcome.outcome == "PASS" or accepted,
            "state": "ACCEPTED" if accepted else outcome.outcome, "receiptCount": receipts, "reason": reason,
            **{key: details[key] for key in ("statementTotal", "invoiced", "received", "difference", "comparedWith")
               if details.get(key) is not None}}


def _late_receipts(facts: _Facts, start: date, end: date | None) -> list[dict[str, Any]]:
    """The customer's receipts (as the Deal counts them) dated after ``start``."""
    return [r for r in facts.money["dated"] if r["date"] and r["date"] > start and (end is None or r["date"] <= end)]


def _receipt_lines(rows: list[dict[str, Any]], delivered: date) -> str:
    return ", ".join(
        f"{_rupees(r['amount'])} on {_when(r['date'])} ({(r['date'] - delivered).days} days after delivery"
        + (f", receipt {r['receiptNumber']}" if r["receiptNumber"] else "") + ")"
        for r in rows
    )


def payment_after_delivery_within_grace(facts: _Facts) -> RuleOutcome:
    code = "PAYMENT_AFTER_DELIVERY_WITHIN_GRACE"
    state = _at_delivery(facts)
    if isinstance(state, RuleOutcome):
        return RuleOutcome(code, state.outcome, state.reason)
    if state["short"] <= _TOLERANCE:
        return RuleOutcome(code, "PASS", "Nothing was outstanding at delivery.")
    late = _late_receipts(facts, state["delivered"], state["delivered"] + timedelta(days=_SETTLEMENT_DAYS))
    if not late:
        return RuleOutcome(code, "PASS", f"No payment received in the {_SETTLEMENT_DAYS} days after delivery.")
    return RuleOutcome(code, "FAIL", (
        f"{_rupees(state['short'])} was outstanding at delivery on {_when(state['delivered'])}; received afterwards: "
        f"{_receipt_lines(late, state['delivered'])}."
    ), {"findingTitle": f"Payment received within {_SETTLEMENT_DAYS} days after delivery",
        "paymentIds": [r["paymentId"] for r in late if r["paymentId"]], "shortAtDelivery": str(state["short"])})


def payment_after_delivery_beyond_grace(facts: _Facts) -> RuleOutcome:
    code = "PAYMENT_AFTER_DELIVERY_BEYOND_GRACE"
    state = _at_delivery(facts)
    if isinstance(state, RuleOutcome):
        return RuleOutcome(code, state.outcome, state.reason)
    if state["short"] <= _TOLERANCE:
        return RuleOutcome(code, "PASS", "Nothing was outstanding at delivery.")
    deadline = state["delivered"] + timedelta(days=_SETTLEMENT_DAYS)
    late = _late_receipts(facts, deadline, None)
    title = f"Payment received more than {_SETTLEMENT_DAYS} days after delivery"
    if late:
        return RuleOutcome(code, "FAIL", (
            f"{_rupees(state['short'])} was outstanding at delivery on {_when(state['delivered'])}; received "
            f"{_receipt_lines(late, state['delivered'])}."
        ), {"findingTitle": title, "paymentIds": [r["paymentId"] for r in late if r["paymentId"]],
            "shortAtDelivery": str(state["short"])})
    outstanding = state["payable"] - _received_in_all(facts)
    if outstanding <= _TOLERANCE:
        return RuleOutcome(code, "PASS", f"Settled within {_SETTLEMENT_DAYS} days of delivery.")
    if facts.today <= deadline:
        return RuleOutcome(code, "SKIPPED", f"{_rupees(outstanding)} is still outstanding; checked again after "
                                            f"{_when(deadline)}.")
    return RuleOutcome(code, "FAIL", (
        f"{_rupees(outstanding)} is still outstanding {(facts.today - state['delivered']).days} days after "
        f"delivery on {_when(state['delivered'])}."
    ), {"findingTitle": f"Balance outstanding more than {_SETTLEMENT_DAYS} days after delivery",
        "outstanding": str(outstanding), "deliveredOn": state["delivered"].isoformat()})


def do_payment_not_received(facts: _Facts) -> RuleOutcome:
    code = "DO_PAYMENT_NOT_RECEIVED"
    finance = facts.finance
    if finance is None or not finance["financed"]:
        return RuleOutcome(code, "PASS", "The deal is not financed.")
    if finance["disbursed"] > 0:
        return RuleOutcome(code, "PASS", f"Loan of {_rupees(finance['disbursed'])} received from {finance['provider']}.")
    # The loan as the Deal counts it (2026-11-03): the NDC's financer line,
    # the ERP settlement's DO posting or the ledger's financier posting is the
    # financier's money on the dealer's own books; a loan already among the
    # customer's receipts is received. The bank letter alone is an approval,
    # not money received, so it does not pass this check.
    money = facts.money
    loan = _dec(money.get("loan")) or Decimal(0)
    if money.get("loanInReceipts"):
        return RuleOutcome(code, "PASS", f"The loan is among the receipts ({money.get('loanSource')}).")
    if loan > 0 and not money.get("loanWithoutReceipt"):
        return RuleOutcome(code, "PASS", f"Loan of {_rupees(loan)} received ({money.get('loanSource')}).")
    delivered = facts.delivery_date
    if delivered is None:
        return RuleOutcome(code, "SKIPPED", _NO_DELIVERY_DATE)
    deadline = delivered + timedelta(days=_FINANCE_DAYS)
    if facts.today <= deadline:
        return RuleOutcome(code, "SKIPPED", f"Waiting for the loan disbursement from {finance['provider']}: "
                                            f"due by {_when(deadline)}.")
    return RuleOutcome(code, "FAIL", (
        f"No loan disbursement from {finance['provider']} recorded {(facts.today - delivered).days} days after "
        f"delivery on {_when(delivered)}"
        + (f"; the sanction was {_rupees(finance['sanction'])}." if finance["sanction"] > 0 else ".")
    ), {"findingTitle": f"Financier payment not received within {_FINANCE_DAYS} days of delivery",
        "financed": str(finance["sanction"]) if finance["sanction"] > 0 else None,
        "deliveredOn": delivered.isoformat()})


def do_short_payment(facts: _Facts) -> RuleOutcome:
    code = "DO_SHORT_PAYMENT"
    finance = facts.finance
    if finance is None or not finance["financed"]:
        return RuleOutcome(code, "PASS", "The deal is not financed.")
    if finance["disbursed"] <= 0:
        return RuleOutcome(code, "SKIPPED", f"The loan from {finance['provider']} has not been received yet.")
    if finance["sanction"] <= 0:
        return RuleOutcome(code, "SKIPPED", (
            f"No document states the amount {finance['provider']} sanctioned (the RTO challan shows only the "
            "hypothecation charges), so the disbursement cannot be checked against it."))
    short = finance["sanction"] - finance["disbursed"]
    if short > _TOLERANCE:
        return RuleOutcome(code, "FAIL", (
            f"{finance['provider']} disbursed {_rupees(finance['disbursed'])} against a sanction of "
            f"{_rupees(finance['sanction'])} ({_rupees(short)} short)."
        ), {"findingTitle": "Financier paid less than the delivery order",
            "financed": str(finance["sanction"]), "disbursed": str(finance["disbursed"]), "short": str(short)})
    return RuleOutcome(code, "PASS", f"{finance['provider']} disbursed {_rupees(finance['disbursed'])} against "
                                     f"a sanction of {_rupees(finance['sanction'])}.")


def trade_in_not_resold(facts: _Facts) -> RuleOutcome:
    code = "TRADE_IN_NOT_RESOLD"
    trade_in = facts.trade_in
    if trade_in is None:
        return RuleOutcome(code, "PASS", "No exchange vehicle on this deal.")
    if trade_in["resale"]:
        return RuleOutcome(code, "PASS", f"{trade_in['registration']} was resold on {_when(trade_in['resale'])}.")
    start = trade_in["handover"] or facts.delivery_date
    if start is None:
        return RuleOutcome(code, "SKIPPED", "The exchange vehicle's handover date is not known yet.")
    deadline = start + timedelta(days=_TRADE_IN_RESALE_DAYS)
    if facts.today <= deadline:
        return RuleOutcome(code, "SKIPPED", f"{trade_in['registration']} taken over on {_when(start)}; "
                                            f"resale due by {_when(deadline)}.")
    return RuleOutcome(code, "FAIL", (
        f"{trade_in['registration']} taken over on {_when(start)} has not been resold for "
        f"{(facts.today - start).days} days."
    ), {"findingTitle": f"Exchange vehicle not resold within {_TRADE_IN_RESALE_DAYS} days",
        "takenOverOn": start.isoformat()})


def trade_in_sold_at_loss(facts: _Facts) -> RuleOutcome:
    code = "TRADE_IN_SOLD_AT_LOSS"
    trade_in = facts.trade_in
    if trade_in is None:
        return RuleOutcome(code, "PASS", "No exchange vehicle on this deal.")
    if not trade_in["resale"]:
        return RuleOutcome(code, "SKIPPED", f"{trade_in['registration']} has not been resold yet.")
    if trade_in["resaleValue"] is None:
        return RuleOutcome(code, "SKIPPED", "The resale price is not recorded on the exchange case.")
    if trade_in["cost"] is None:
        return RuleOutcome(code, "SKIPPED", "The value paid for the exchange vehicle is not known.")
    loss = trade_in["cost"] - trade_in["resaleValue"]
    if loss > _TOLERANCE:
        return RuleOutcome(code, "FAIL", (
            f"{trade_in['registration']} was resold for {_rupees(trade_in['resaleValue'])} against "
            f"{_rupees(trade_in['cost'])} allowed to the customer ({_rupees(loss)} loss)."
        ), {"findingTitle": "Exchange vehicle sold at a loss", "cost": str(trade_in["cost"]),
            "resaleValue": str(trade_in["resaleValue"]), "loss": str(loss)})
    return RuleOutcome(code, "PASS", f"{trade_in['registration']} resold for {_rupees(trade_in['resaleValue'])} "
                                     f"against {_rupees(trade_in['cost'])} allowed.")


def post_delivery_refund(facts: _Facts) -> RuleOutcome:
    code = "POST_DELIVERY_REFUND"
    delivered = facts.delivery_date
    if delivered is None:
        return RuleOutcome(code, "SKIPPED", _NO_DELIVERY_DATE)
    items = [
        f"refund of {_rupees(abs(r['amount']))} on {_when(r['date'])}"
        for r in facts.refunds if r["date"] is None or r["date"] > delivered
    ]
    for doc in facts.documents("credit_note"):
        noted = _day(doc["fields"].get("invoice_date"))
        if noted is None or noted > delivered:
            amount = _dec(doc["fields"].get("grand_total_amount"))
            items.append(f"credit note {doc['fields'].get('invoice_number') or ''} of "
                         f"{_rupees(amount) if amount is not None else 'an unread amount'} on {_when(noted)}".replace("  ", " "))
    if not items:
        return RuleOutcome(code, "PASS", "No refund or credit note after delivery.")
    return RuleOutcome(code, "FAIL", f"Money returned after delivery on {_when(delivered)}: {'; '.join(items)}.",
                       {"findingTitle": "Refund after delivery", "deliveredOn": delivered.isoformat()})


# --------------------------------------------- bucket 3: PC confirmations


def _question(facts: _Facts, code: str, *, subjects: list[datetime], none: str, title: str, question: str,
              answers: list[dict[str, Any]], details: dict[str, Any]) -> RuleOutcome:
    """FAIL (a task asking the PC) until the PC has answered since the newest
    subject appeared; PASS once answered."""
    if not subjects:
        return RuleOutcome(code, "PASS", none)
    latest = max(subjects)
    answer = facts.answer(code)
    if answer and answer["at"] >= latest:
        label = next((a["label"] for a in answers if a["value"] == answer["value"]), answer["value"])
        return RuleOutcome(code, "PASS", f"Answered on {_when(answer['at'])}: {label}{_remark(answer)}.")
    return RuleOutcome(code, "FAIL", question, {"findingTitle": title, "question": question, "answers": answers,
                                                 **details})


def _answered(facts: _Facts, code: str, subjects: list[datetime]) -> dict[str, Any] | None:
    if not subjects:
        return None
    answer = facts.answer(code)
    return answer if answer and answer["at"] >= max(subjects) else None


def _remark(answer: dict[str, Any]) -> str:
    """The observer's own words, when they left any."""
    comment = str(answer.get("comment") or "").strip()
    return f': "{comment}"' if comment else ""


# The receipt names the payer as the deal's financier: "HDFC Bank (Financer)",
# "ICICI Finance (D.O)" (2026-11-01: 20 open third-party questions on live
# were the loan's own disbursement).
_FINANCIER_NOTE = re.compile(r"\(\s*(?:FINANC\w*|D\s*\.?\s*/?\s*O\.?)\s*\)", re.IGNORECASE)
# "SIBARAM NAYAK ( HP TO UNION BANK OF INDIA )": the payer, with the loan's
# hypothecation noted after the name.
_HYPOTHECATION_NOTE = re.compile(r"\(\s*H\s*\.?\s*P\s*\.?\s+TO\b[^)]*\)", re.IGNORECASE)
# The dealer's own posting of bank charges, not money anyone paid.
_BANK_CHARGES = re.compile(r"BANK\s+CHARGES?", re.IGNORECASE)


def _third_party(facts: _Facts) -> list[dict[str, Any]]:
    from audit_core.uc03_p2_file_identity import pans_in_text
    from audit_core.uc03_p2_names import same_organisation

    name = facts.customer_name
    if not name:
        return []
    own = facts.customer_pans
    finance = facts.finance or {}
    provider = finance.get("provider") if finance.get("provider") != "the financier" else None

    def customers(payer: str | None) -> bool:
        # A payer printed with the customer's own PAN, or a GSTIN holding it, is
        # the customer or their own firm (2026-11-01: "MATRUKRUPA ENTERPRISERS-
        # AOIPS3191J" paid for Pradipta Kumar Sahoo, PAN AOIPS3191J). The
        # deal's financier paying out the loan is not a third party either.
        if not payer or _BANK_CHARGES.fullmatch(payer.strip()):
            return True
        if _FINANCIER_NOTE.search(payer) or (provider and same_organisation(payer, provider)):
            return True
        payer = " ".join(_HYPOTHECATION_NOTE.sub(" ", payer).split())
        return same_person(name, payer) or bool(own.intersection(pans_in_text(payer)))

    out = []
    for r in facts.receipts:
        payer = r["payer"]
        other = r["counterparty"] if r["counterparty"] and not any(ch.isdigit() or ch == "/" for ch in r["counterparty"]) else None
        if not customers(payer) or not customers(other):
            out.append({**r, "by": payer if not customers(payer) else other})
    return out


def _third_party_lines(rows: list[dict[str, Any]]) -> str:
    return "; ".join(
        f"{_rupees(r['amount'])} paid by {r['by']}" + (f" (receipt {r['receiptNumber']})" if r["receiptNumber"] else "")
        for r in rows
    )


def third_party_payment_unconfirmed(facts: _Facts) -> RuleOutcome:
    code = "THIRD_PARTY_PAYMENT_UNCONFIRMED"
    if facts.receipts and not facts.customer_name:
        return RuleOutcome(code, "SKIPPED", "The customer is not named from KYC yet.")
    rows = _third_party(facts)
    return _question(
        facts, code, subjects=[r["createdAt"] for r in rows],
        none="Every payment came from the customer.",
        title="Confirm the third-party payer's declaration and KYC",
        question=(f"{_third_party_lines(rows)}, not by the customer {facts.customer_name}. "
                  "Is a third-party payer declaration and the payer's KYC on file?"),
        answers=[{"value": "YES", "label": "Yes, declaration and KYC on file"},
                 {"value": "NO", "label": "No, not on file", "requiresComment": True}],
        details={"paymentIds": [r["paymentId"] for r in rows]},
    )


def third_party_payment_undeclared(facts: _Facts) -> RuleOutcome:
    code = "THIRD_PARTY_PAYMENT_UNDECLARED"
    rows = _third_party(facts)
    answer = _answered(facts, "THIRD_PARTY_PAYMENT_UNCONFIRMED", [r["createdAt"] for r in rows])
    if answer and answer["value"] == "NO":
        return RuleOutcome(code, "FAIL", (
            f"{_third_party_lines(rows)}, not by the customer {facts.customer_name}, with no third-party "
            f"declaration or payer KYC on file (confirmed on {_when(answer['at'])}){_remark(answer)}."
        ), {"findingTitle": "Third-party payment without a declaration or KYC",
            "paymentIds": [r["paymentId"] for r in rows]})
    return RuleOutcome(code, "PASS", "No third-party payment without a declaration."
                       if rows else "Every payment came from the customer.")


def _cash(facts: _Facts) -> list[dict[str, Any]]:
    return [r for r in facts.receipts if r["mode"].startswith("CASH")]


def _cash_lines(rows: list[dict[str, Any]]) -> str:
    return "; ".join(
        f"{_rupees(r['amount'])} in cash on {_when(r['date'])}"
        + (f" (receipt {r['receiptNumber']})" if r["receiptNumber"] else "") for r in rows
    )


def delivery_not_completed_in_time(facts: _Facts) -> RuleOutcome:
    code = "DELIVERY_NOT_COMPLETED_IN_TIME"
    # Product owner 2026-11-19: "for the time being supress the tasks for delay in delivery --
    # delivery not completed in time.. its not relevant as of now, may we introduce it later".
    # Off by default per Project; passing closes the Team Lead tasks already raised.
    if not facts.delivery_in_time_check_enabled:
        return RuleOutcome(code, "PASS", "The delivery-in-time check is switched off for this Project.")
    clock = facts.delivery_clock
    if clock is None:
        return RuleOutcome(code, "PASS", "No invoice, insurance cover note or gate pass read yet.")
    if facts.delivery_complete:
        return RuleOutcome(code, "PASS", f"Delivery completed within {_DELIVERY_COMPLETION_DAYS} days of the "
                                         f"{clock['document']} dated {_when(clock['date'])}.")
    deadline = clock["date"] + timedelta(days=_DELIVERY_COMPLETION_DAYS)
    pending = facts.delivery_pending or ["the delivery is not marked complete"]
    summary = "; ".join(pending)
    if facts.today < deadline:
        return RuleOutcome(code, "SKIPPED", f"Delivery due by {_when(deadline)} ({_DELIVERY_COMPLETION_DAYS} days "
                                            f"from the {clock['document']} dated {_when(clock['date'])}). "
                                            f"Pending: {summary}.")
    return RuleOutcome(code, "FAIL", (
        f"Delivery not completed {(facts.today - clock['date']).days} days after the {clock['document']} dated "
        f"{_when(clock['date'])}. Pending: {summary}."
    # A stable title (2026-11-15): the pending list moved with every PC task
    # opened or closed, so the title -- part of the issue a Team Lead accepts
    # -- changed and an accepted exception reopened. The list stays in the reason.
    ), {"findingTitle": "Delivery not completed in time", "pending": pending,
        "clockDocument": clock["document"], "clockDate": clock["date"].isoformat()})


def accessories_fitted_unconfirmed(facts: _Facts) -> RuleOutcome:
    code = "ACCESSORIES_FITTED_UNCONFIRMED"
    # Product owner 2026-11-12: the question is switched off for now ("we may introduce it
    # later"); a Project's switch brings it back. Passing closes the tasks already raised.
    if not facts.accessories_fitted_check_enabled:
        return RuleOutcome(code, "PASS", "The accessories-fitted question is switched off for this Project.")
    docs = facts.documents("gate_pass", "accessory_invoice_dms", "accessory_invoice_tally")
    if not docs:
        return RuleOutcome(code, "SKIPPED", "Waiting for the delivery documents (gate pass or accessory invoice).")
    return _question(
        facts, code, subjects=[d["linkedAtUtc"] for d in docs], none="",
        title="Confirm the accessories fitted on the car are billed",
        question="Is every accessory fitted on the delivered car billed on an accessory invoice (DMS or Tally)?",
        answers=[{"value": "YES", "label": "Yes, every fitted accessory is billed"},
                 {"value": "NO", "label": "No, an accessory is fitted but not billed", "requiresComment": True}],
        details={"documentIds": [d["documentId"] for d in docs]},
    )


def accessory_fitted_unbilled(facts: _Facts) -> RuleOutcome:
    code = "ACCESSORY_FITTED_UNBILLED"
    docs = facts.documents("gate_pass", "accessory_invoice_dms", "accessory_invoice_tally")
    if not docs:
        return RuleOutcome(code, "SKIPPED", "Waiting for the delivery documents (gate pass or accessory invoice).")
    answer = _answered(facts, "ACCESSORIES_FITTED_UNCONFIRMED", [d["linkedAtUtc"] for d in docs])
    if answer and answer["value"] == "NO":
        return RuleOutcome(code, "FAIL", f"An accessory fitted on the car is not billed (confirmed on "
                                         f"{_when(answer['at'])}){_remark(answer)}.",
                           {"findingTitle": "Accessory fitted but not billed",
                            "documentIds": [d["documentId"] for d in docs]})
    if answer is None:
        if not facts.accessories_fitted_check_enabled:
            return RuleOutcome(code, "SKIPPED", "The accessories-fitted question is switched off for this Project.")
        return RuleOutcome(code, "SKIPPED", "Waiting for the PC to confirm the accessories fitted are billed.")
    return RuleOutcome(code, "PASS", f"Every fitted accessory is billed (confirmed on {_when(answer['at'])}){_remark(answer)}.")


# ------------------------------------------------------------------ runner

# ------------------------------------------------------ insurance source


def _insurance_decided(insurance: dict[str, Any]) -> str:
    if insurance.get("decidedBy") == "PC":
        return f"confirmed by the PC on {_when(insurance.get('decidedAt'))}"
    if insurance.get("decidedBy") == "DOCUMENT":
        return str(insurance.get("basis") or "shown by the documents")
    return "assumed until confirmed"


def insurance_invoice_missing(facts: _Facts) -> RuleOutcome:
    """The insurance invoice is optional (product owner 2026-11-12): nothing asks for it.

    Insurance through the dealership is shown by the premium on the NDC; for a customer's
    own insurance no invoice is due at all -- only the insurance cover note, which is a
    Delivery document of its own (asked for by the document requirements, not here).

    Until then this failed once the vehicle was invoiced and nothing on file billed the
    premium, and asked the PC to upload the cover note or admit self insurance (decision
    2026-09-30). The check stays registered and always passes, so the tasks it raised
    close on the Journey's next evaluation; whether the insurance is in-house or the
    customer's own is the INSURANCE_SOURCE_CONFIRM question."""
    code = "INSURANCE_INVOICE_MISSING"
    insurance = facts.sheet["insurance"]
    if insurance["source"] == "SELF":
        return RuleOutcome(code, "PASS", f"Self insurance ({_insurance_decided(insurance)}): no insurance invoice "
                                         "is due; the insurance cover note is the document needed.")
    if insurance["invoiceOnFile"]:
        return RuleOutcome(code, "PASS", "The insurance premium is accounted for on the documents on file.")
    return RuleOutcome(code, "PASS", "The insurance invoice is optional: the premium on the NDC shows insurance "
                                     "through the dealership.")


def self_insurance_declared(facts: _Facts) -> RuleOutcome:
    code = "SELF_INSURANCE_DECLARED"
    insurance = facts.sheet["insurance"]
    # Only a confirmed Self is the Team Lead's notice; the booking docket's
    # "by the customer" is shown on the Deal meanwhile but is not confirmed
    # until the PC answers (2026-10-28).
    if insurance["source"] == "SELF" and insurance.get("decidedBy") in ("PC", "DOCUMENT"):
        return RuleOutcome(code, "FAIL", (
            f"The customer arranged their own insurance ({_insurance_decided(insurance)}); "
            "the premium is outside the dealer's deal."
        ), {"findingTitle": "Customer arranged own insurance"})
    return RuleOutcome(code, "PASS", "Insurance is through the dealership.")


def payment_receipt_missing(facts: _Facts) -> RuleOutcome:
    """The payment receipts on file, added up, against the money the NDC shows
    received (product owner 2026-11-17, uc03_ledger_receipts.receipts_against_ndc):
    short, one PC task for the receipts not on file. Short by about the loan
    only: no task, the system remark says the loan was received as per the NDC
    with no payment receipt on file (2026-11-16). The NDC's lines are never set
    against the receipts one by one; while its payment lines do not add up to
    the Total Receipts it prints, nothing is asked (the NDC's reading is the
    task)."""
    code = "PAYMENT_RECEIPT_MISSING"
    check = facts.receipts_check
    status = check["status"]
    if status == "NO_NDC":
        return RuleOutcome(code, "SKIPPED", "No NDC on file: the payment receipts are compared with it once it is.")
    if status == "HELD":
        return RuleOutcome(code, "SKIPPED", check["held"])
    money, on_file = Decimal(check["money"]), Decimal(check["onFile"])
    shown = (f"The NDC shows {_rupees(money)} received ({_rupees(check['customer'])} from the customer"
             + (f", {_rupees(check['loan'])} the loan" if check["loan"] else "") + ")")
    receipts = f"the payment receipts on file add up to {_rupees(on_file)} ({check['receiptsOnFile']} receipt(s))"
    loan = (f" The loan of {_rupees(check['loanWithoutReceipt'])} is received as per the NDC with no payment receipt "
            "on file: no receipt is asked for it (system remark)." if check["loanWithoutReceipt"] else "")
    details = {"ndcReceived": str(money), "ndcCustomer": str(check["customer"]), "ndcLoan": str(check["loan"]),
               "receiptsOnFile": str(on_file), "loanWithoutReceipt": str(check["loanWithoutReceipt"]),
               "documentId": check.get("documentId")}
    if status == "COVERED":
        return RuleOutcome(code, "PASS", f"{shown}; {receipts}." + loan, details)
    return RuleOutcome(code, "FAIL", (
        f"{shown}; {receipts}. Payment receipts of {_rupees(check['short'])} are not on file: upload them."
        + loan
    ), {**details, "findingTitle": "Payment receipt missing", "short": str(check["short"])})


# Journey-wide checks run with the Booking unit (always evaluated); checks
# that need a delivery run with the Delivery unit.
from audit_core import (
    uc03_document_consistency_rules as _document_consistency,
)

_BOOKING_RULES = (
    booking_date_unusable,
    deal_undercharged, excess_discount, kit_given_as_cash, tcs_short, tcs_excess, figure_implausible,
    third_party_payment_unconfirmed, third_party_payment_undeclared,
    # Cash transactions raise no tasks (product owner, 2026-10-31): no cash
    # intimation question, so neither it nor its finding runs.
    cash_above_limit, payment_before_booking,
    insurance_invoice_missing, self_insurance_declared,
    payment_receipt_missing,
)
_DELIVERY_RULES = (
    delivered_on_short_payment, receipts_equal_invoices, payment_after_delivery_within_grace, payment_after_delivery_beyond_grace,
    do_payment_not_received, do_short_payment,
    trade_in_not_resold, trade_in_sold_at_loss, post_delivery_refund,
    accessories_fitted_unconfirmed, accessory_fitted_unbilled,
    delivery_not_completed_in_time,
    # Moved from the Rule Engine (product owner 2026-11-15, uc03_document_consistency_rules).
    *_document_consistency.DELIVERY_CHECKS,
)
RULE_CODES = {
    "BOOKING": tuple(r.__name__.upper() for r in _BOOKING_RULES),
    "DELIVERY": tuple(r.__name__.upper() for r in _DELIVERY_RULES),
}


# The Findings catalogue entry each check raises under.
_FINDING_TYPES = {
    "BOOKING_DATE_UNUSABLE": "PROCESS_NON_COMPLIANCE",
    "DEAL_UNDERCHARGED": "PRICING_ANOMALY", "TCS_SHORT": "PRICING_ANOMALY", "TCS_EXCESS": "PRICING_ANOMALY", "FIGURE_IMPLAUSIBLE": "PRICING_ANOMALY", "EXCESS_DISCOUNT": "DISCOUNT_ANOMALY",
    "KIT_GIVEN_AS_CASH": "DISCOUNT_ANOMALY",
    "TRADE_IN_NOT_RESOLD": "COMMERCIAL_EXCEPTION", "TRADE_IN_SOLD_AT_LOSS": "COMMERCIAL_EXCEPTION",
    "DELIVERY_NOT_COMPLETED_IN_TIME": "DELIVERY_EXCEPTION",
    "ACCESSORY_FITTED_UNBILLED": "PROCESS_NON_COMPLIANCE",
    "SELF_INSURANCE_DECLARED": "COMMERCIAL_EXCEPTION",
    **{code: "PROCESS_NON_COMPLIANCE" for code in _document_consistency.CODES},
}
_DEFAULT_FINDING_TYPE = "PAYMENT_EXCEPTION"


def _sync_finding(connection: Connection, *, tenant_id: str, journey_id: UUID, stage: str, result: RuleOutcome,
                  correlation_id: str | None) -> UUID | None:
    """A failing violation check is one open Audit Finding (rule_key = the
    control code), refreshed while it fails and resolved once it passes; a
    Team Lead may also close it from Findings. PC questions are tasks, not
    findings."""
    from audit_core.uc03_delivery_commands import _set_stage_flag_status
    from audit_core.uc03_finding_classification import resolve_classification
    from audit_core.uc03_manual_verification import _resolve_finding
    from audit_core.uc03_p2_registry import get_registry

    control = get_registry().controls.get(result.code)
    existing = connection.execute(
        text(
            """
            SELECT audit_finding_id FROM auditcore.audit_findings
            WHERE tenant_id=:t AND journey_id=:j AND rule_key=:k AND finding_status IN ('OPEN','ACKNOWLEDGED')
            ORDER BY created_at_utc DESC LIMIT 1
            """
        ),
        {"t": tenant_id, "j": journey_id, "k": result.code},
    ).scalar_one_or_none()
    failing = result.outcome == "FAIL" and control is not None and control.finding_class == "VIOLATION"
    if not failing:
        if existing is not None and result.outcome in {"PASS", "SKIPPED"}:
            _resolve_finding(connection, tenant_id=tenant_id, journey_id=journey_id, stage_code=stage,
                             finding_id=UUID(str(existing)), actor_id=None, correlation_id=correlation_id or "",
                             note=result.reason or "The check passes now.")
        return None
    title = str(result.details.get("findingTitle") or result.code.replace("_", " ").capitalize())[:300]
    severity = str(control.severity or "MEDIUM")
    if existing is None:
        verdict = connection.execute(
            text(
                """
                SELECT disposition FROM auditcore.audit_findings
                WHERE tenant_id=:t AND journey_id=:j AND rule_key=:k AND finding_status='RESOLVED'
                ORDER BY resolved_at_utc DESC NULLS LAST, created_at_utc DESC LIMIT 1
                """
            ),
            {"t": tenant_id, "j": journey_id, "k": result.code},
        ).scalar_one_or_none()
        if verdict in {"CONFIRMED_BREACH", "FALSE_POSITIVE"}:
            # A Team Lead already gave the verdict on this check for this
            # Journey; it is not raised again (Findings can reopen it).
            return None
        from audit_core.uc03_finding_invariants import finding_may_open

        if not finding_may_open(connection, tenant_id=tenant_id, journey_id=journey_id, code=result.code):
            # No task will come for it (a check that raises no task, its task
            # cancelled or decided by a person): no finding either (2026-11-16,
            # findings and tasks invariants).
            return None
    if existing is not None:
        connection.execute(
            text("UPDATE auditcore.audit_findings SET title=:title, description=:description, severity=:severity "
                 "WHERE tenant_id=:t AND audit_finding_id=:f"),
            {"t": tenant_id, "f": existing, "title": title, "description": result.reason, "severity": severity},
        )
        return UUID(str(existing))
    routing = resolve_classification(connection, tenant_id=tenant_id, journey_id=journey_id, rule_key=result.code,
                                     finding_type_code=_FINDING_TYPES.get(result.code, _DEFAULT_FINDING_TYPE),
                                     severity=severity)
    finding_id = connection.execute(
        text(
            """
            INSERT INTO auditcore.audit_findings (
                tenant_id, journey_id, finding_type_code, severity, finding_status, title, description,
                created_by_actor_id, correlation_id, stage_code, origin_kind, origin_actor_id, origin_role_snapshot,
                rule_key, blocking_completion, finding_class, owner_role_code, sla_due_at_utc
            ) VALUES (
                :t, :j, :finding_type, :severity, 'OPEN', :title, :description,
                NULL, :correlation_id, :stage, 'MACHINE', NULL, 'SYSTEM',
                :rule_key, FALSE, :finding_class, :owner_role_code, :sla_due_at_utc
            ) RETURNING audit_finding_id
            """
        ),
        {"t": tenant_id, "j": journey_id, "finding_type": _FINDING_TYPES.get(result.code, _DEFAULT_FINDING_TYPE),
         "severity": severity, "title": title, "description": result.reason, "correlation_id": correlation_id,
         "stage": stage, "rule_key": result.code, **routing},
    ).scalar_one()
    connection.execute(
        text(
            """
            INSERT INTO auditcore.audit_finding_events (
                tenant_id, audit_finding_id, journey_id, stage_code, event_type, actor_id, actor_role_snapshot,
                safe_payload, correlation_id
            ) VALUES (:t, :f, :j, :stage, 'RAISED', NULL, 'SYSTEM', CAST(:payload AS jsonb), :correlation_id)
            """
        ),
        {"t": tenant_id, "f": finding_id, "j": journey_id, "stage": stage, "correlation_id": correlation_id,
         "payload": json.dumps({"originKind": "MACHINE", "ruleKey": result.code, **result.details}, default=str)},
    )
    _set_stage_flag_status(connection, tenant_id=tenant_id, journey_id=journey_id, stage_code=stage)
    return UUID(str(finding_id))


def run_p2_audit_rules(
    connection: Connection, *, tenant_id: str, journey_id: UUID, stage: str, correlation_id: str | None,
    triggering_event: str,
) -> list[RuleOutcome]:
    """Run the stage's rules, log each outcome, return them. A rule that
    breaks reports ERROR (the unit retries) without stopping the others."""
    from audit_core.uc03_task_switches import switched_off

    facts = _Facts(connection, tenant_id, journey_id)
    outcomes: list[RuleOutcome] = []
    off = switched_off(connection, tenant_id)
    for rule in {"BOOKING": _BOOKING_RULES, "DELIVERY": _DELIVERY_RULES}.get(stage, ()):
        code = rule.__name__.upper()
        if code in off:
            # Switched off for the Project in Project Administration (2026-11-19): not run.
            result = RuleOutcome(code, "SKIPPED", "Switched off for this Project.")
            _sync_finding(connection, tenant_id=tenant_id, journey_id=journey_id, stage=stage, result=result,
                          correlation_id=correlation_id)
            record_execution(connection, tenant_id=tenant_id, journey_id=journey_id, rule_code=code,
                             triggering_event=triggering_event, outcome=result.outcome, reason=result.reason,
                             audit_finding_id=None, correlation_id=correlation_id)
            outcomes.append(result)
            continue
        try:
            result = rule(facts)
        except Exception:
            # A broken rule is our defect, not a finding: log it with its location, keep going.
            logger.exception("p2_audit_rule_failed", rule=code, tenant_id=tenant_id, journey_id=str(journey_id),
                         stage_code=stage, error_category="TECHNICAL")
            result = RuleOutcome(code, "ERROR", "The check could not run; it will be retried.")
        finding_id = _sync_finding(connection, tenant_id=tenant_id, journey_id=journey_id, stage=stage,
                                   result=result, correlation_id=correlation_id)
        if code == "DEAL_UNDERCHARGED" and result.outcome in {"PASS", "FAIL"}:
            # The PC is told when the registration was taken as lower by the
            # scrappage concession (2026-11-09).
            from audit_core.uc03_scrappage_registration import refresh_pc_task

            refresh_pc_task(connection, tenant_id=tenant_id, journey_id=journey_id,
                            explained=list(result.details.get("scrappageConcession") or []))
            # A registration far below the standard: is it BH? (2026-11-15)
            from audit_core.uc03_registration_closures import refresh_bh_task

            refresh_bh_task(connection, tenant_id=tenant_id, journey_id=journey_id,
                            lines=list(result.details.get("lowRegistration") or []))
        record_execution(
            connection, tenant_id=tenant_id, journey_id=journey_id, rule_code=code,
            triggering_event=triggering_event, outcome=result.outcome, reason=result.reason,
            audit_finding_id=finding_id, correlation_id=correlation_id,
        )
        outcomes.append(result)
    return outcomes


def schedule_delivery_completion_check(
    connection: Connection, *, tenant_id: str, journey_id: UUID, correlation_id: str | None = None,
) -> str | None:
    """The 7th-day event: as soon as an invoice, insurance cover note or gate
    pass is read, queue the Delivery checks for the morning after
    P2_DELIVERY_COMPLETION_DAYS from the earliest printed date, when
    DELIVERY_NOT_COMPLETED_IN_TIME raises its High task to the Team Lead
    with everything still pending. Moves earlier if an earlier-dated
    document arrives; never re-fires once spent."""
    facts = _Facts(connection, tenant_id, journey_id)
    if not facts.delivery_in_time_check_enabled:
        return None  # switched off for the Project (2026-11-19)
    clock = facts.delivery_clock
    if clock is None or facts.delivery_complete:
        return None
    key = f"unit:{journey_id}:NATIVE:DELIVERY:delivery-window"
    fire_at = datetime.combine(clock["date"] + timedelta(days=_DELIVERY_COMPLETION_DAYS), time(0, 30), tzinfo=UTC)
    existing = connection.execute(
        text("SELECT work_status, next_attempt_at_utc FROM auditcore.p2_work_queue "
             "WHERE tenant_id=:t AND work_type='CONTROL_EVALUATE' AND work_key=:k"),
        {"t": tenant_id, "k": key},
    ).mappings().one_or_none()
    if existing is not None and not (
        existing["work_status"] == "PENDING" and existing["next_attempt_at_utc"] is not None
        and existing["next_attempt_at_utc"] > fire_at
    ):
        return None
    enqueue_work(
        connection, tenant_id=tenant_id, journey_id=journey_id, work_type="CONTROL_EVALUATE", work_key=key,
        payload={"unit": "NATIVE:DELIVERY", "force": True,
                 "reason": f"{_DELIVERY_COMPLETION_DAYS} days from the {clock['document']} dated {clock['date']}"},
        correlation_id=correlation_id,
        delay_seconds=max(0, int((fire_at - datetime.now(UTC)).total_seconds())),
    )
    return key


def queue_nightly_review(connection: Connection, *, tenant_id: str, today: date | None = None) -> int:
    """Every night, re-run the Delivery checks for each Journey whose
    delivery has started and is not yet reviewed, so the time-based checks
    (settlement, financier, resale, documents overdue) fire without a
    document event. One work item per Journey per night; safe to call more
    than once. Returns how many were queued."""
    today = today or datetime.now(UTC).date()
    rows = connection.execute(
        text(
            """
            SELECT j.journey_id FROM auditcore.journeys j
            WHERE j.tenant_id=:t AND j.review_completed_at_utc IS NULL
              AND NOT EXISTS (SELECT 1 FROM auditcore.journey_stage_states s
                               WHERE s.tenant_id=j.tenant_id AND s.journey_id=j.journey_id AND s.stage_code='BOOKING'
                                 AND s.business_status IN ('BOOKING_CANCELLED','DUPLICATE_BOOKING'))
              AND (EXISTS (SELECT 1 FROM auditcore.evidence e
                            WHERE e.tenant_id=j.tenant_id AND e.journey_id=j.journey_id
                              AND e.association_status='ACTIVE' AND upper(COALESCE(e.process_area,''))='DELIVERY')
                   OR EXISTS (SELECT 1 FROM auditcore.p2_journey_runtime r
                               WHERE r.tenant_id=j.tenant_id AND r.journey_id=j.journey_id
                                 AND r.current_stage LIKE 'DELIVERY_%'))
              AND NOT EXISTS (SELECT 1 FROM auditcore.p2_work_queue w
                               WHERE w.tenant_id=j.tenant_id AND w.journey_id=j.journey_id
                                 AND w.work_type='CONTROL_EVALUATE' AND w.work_key=:key_prefix || j.journey_id::text)
            """
        ),
        {"t": tenant_id, "key_prefix": f"nightly:{today.isoformat()}:"},
    ).scalars().all()
    for journey_id in rows:
        enqueue_work(
            connection, tenant_id=tenant_id, journey_id=journey_id, work_type="CONTROL_EVALUATE",
            work_key=f"nightly:{today.isoformat()}:{journey_id}",
            payload={"unit": "NATIVE:DELIVERY", "force": True, "reason": f"nightly review {today.isoformat()}"},
            correlation_id=None,
        )
    return len(rows)


def queue_nightly_sku_retry(connection: Connection, *, tenant_id: str, today: date | None = None) -> int:
    """Every night, run SKU resolution again for each open Journey that has a
    vehicle model read (off the Booking Form or the vehicle invoice) but no
    SKU a PC or Team Lead confirmed -- an automatic match is re-checked too,
    so later evidence or a newly loaded price master can replace it.

    Found 2026-10-20: SKU resolution ran only when a Booking document was
    first copied or the Booking checks re-ran because a document changed.
    A price master loaded or corrected later never re-ran it (the checks'
    fingerprint does not include the masters), and nothing ran it again at
    night -- the nightly review re-runs Delivery checks only. One work item
    per Journey per night (NATIVE:BOOKING, forced); safe to call more than
    once. Returns how many were queued."""
    today = today or datetime.now(UTC).date()
    key_prefix = f"nightly-sku:{today.isoformat()}:"
    rows = connection.execute(
        text(
            """
            SELECT j.journey_id FROM auditcore.journeys j
            LEFT JOIN auditcore.journey_products jp ON jp.tenant_id=j.tenant_id AND jp.journey_id=j.journey_id
            WHERE j.tenant_id=:t AND j.review_completed_at_utc IS NULL
              AND (NULLIF(btrim(COALESCE(jp.model_name_snapshot,'')),'') IS NOT NULL
                   -- or no model off the Booking Form, but the vehicle
                   -- invoice names one (the resolution reads it).
                   OR EXISTS (SELECT 1 FROM auditcore.journey_document_extracted_fields f
                               WHERE f.tenant_id=j.tenant_id AND f.journey_id=j.journey_id
                                 -- the customer's vehicle invoices (2026-10-20: never the
                                 -- OEM's wholesale invoice; DMS "tax_invoice_dms" included)
                                 AND f.source_document_type_key IN ('customer_invoice_dms','tax_invoice_dms',
                                                                    'tax_invoice_tally','tax_invoice',
                                                                    'invoice_generic')
                                 AND f.field_key IN ('sku_code','model_name_raw','vehicle_description_raw')
                                 AND f.effective_value IS NOT NULL))
              -- A SKU a PC or Team Lead confirmed stays; an automatic match
              -- (TENTATIVE since 2026-10-20) is re-checked against the
              -- documents and the masters like a Journey with no SKU. A pin
              -- from before the rules (AUTO_LEGACY) is re-checked only by the
              -- reresolve run, after its dry run was reviewed (review 471 B2).
              AND jp.selection_status IS DISTINCT FROM 'CONFIRMED'
              AND jp.match_basis IS DISTINCT FROM 'AUTO_LEGACY'
              AND NOT EXISTS (SELECT 1 FROM auditcore.journey_stage_states s
                               WHERE s.tenant_id=j.tenant_id AND s.journey_id=j.journey_id AND s.stage_code='BOOKING'
                                 AND (s.business_status IN ('BOOKING_CANCELLED','DUPLICATE_BOOKING')
                                      OR s.closure_disposition='NO_DELIVERY'))
              AND NOT EXISTS (SELECT 1 FROM auditcore.p2_work_queue w
                               WHERE w.tenant_id=j.tenant_id AND w.journey_id=j.journey_id
                                 AND w.work_type='CONTROL_EVALUATE' AND w.work_key=:key_prefix || j.journey_id::text)
            """
        ),
        {"t": tenant_id, "key_prefix": key_prefix},
    ).scalars().all()
    for journey_id in rows:
        enqueue_work(
            connection, tenant_id=tenant_id, journey_id=journey_id, work_type="CONTROL_EVALUATE",
            work_key=f"{key_prefix}{journey_id}",
            payload={"unit": "NATIVE:BOOKING", "force": True, "reason": f"nightly SKU retry {today.isoformat()}"},
            correlation_id=None,
        )
    return len(rows)


__all__ = ["RULE_CODES", "RuleOutcome", "queue_nightly_review", "queue_nightly_sku_retry", "run_p2_audit_rules",
           "schedule_delivery_completion_check"]
