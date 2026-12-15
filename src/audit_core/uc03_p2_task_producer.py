"""Machine-raised Phase 2 tasks: produced, refreshed, verified and reopened
from the control ledger and from field-review state.

Every task is self-contained (what is wrong, where, with the values, what to
do) and deduplicated per logical issue:

    control:<journey>:<control code>        one task per failing control
    field-review:<journey>:<document id>    one task per document with
                                            unreviewed low-confidence fields

Completion is machine-verified (blueprint 12.1): a task closes only when the
condition that raised it no longer holds. A task under verification is
returned to the assignee only by an evaluation that started after the
assignee acted. A closed task reopens if its issue comes back, unless a TL
accepted it as an exception for exactly the same values.
"""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

from audit_core.uc03_p2_document_health import TL_AFTER_SECONDS
from audit_core.uc03_p2_names import (
    display_name,
    is_firm_name,
    is_masked,
    masked_matches,
    same_organisation,
    same_person,
)
from audit_core.uc03_p2_registry import ControlTemplate, Registry, get_registry
from audit_core.uc03_p2_runtime import (
    LARGE_UPLOAD_PAGES,
    QUALITY_CLOSE_INSTRUCTION,
    dayend_removal_notice,
    swept_pending_sql,
)
from audit_core.uc03_p2_stage import (
    NOT_READ,
    RECEIPT_AMOUNT_FIELD,
    statement_out_of_balance,
    statement_values,
    unread_kyc_names,
    unread_receipt_amounts,
    unreviewed_fields,
)
from audit_core.uc03_p2_tasks import record_task_event
from audit_core.uc03_task_switches import closed_by_switch, off_result

_OPEN = ("READY", "IN_PROGRESS", "RETURNED", "ACTION_COMPLETED", "VERIFYING")
_PRIORITY_BY_SEVERITY = {"CRITICAL": "URGENT", "HIGH": "HIGH", "MEDIUM": "NORMAL", "LOW": "LOW", "INFO": "LOW"}
_SLA_HOURS = {"URGENT": 4, "HIGH": 24, "NORMAL": 48, "LOW": 72}
_RULE_ENGINE_SEVERITY = {"CRITICAL": "CRITICAL", "HIGH": "HIGH", "MAJOR": "HIGH", "MEDIUM": "MEDIUM",
                         "MINOR": "LOW", "LOW": "LOW", "INFO": "INFO"}
_MONEY_HINTS = ("amount", "price", "total", "cost", "premium", "value", "paid", "discount", "credited", "debited")


def _json(value: Any) -> str:
    return json.dumps(value, default=str, sort_keys=True, separators=(",", ":"))


def _label(key: str) -> str:
    text_ = key.replace("_", " ").strip()
    return text_[:1].upper() + text_[1:]


def format_value(field_key: str, value: Any) -> str:
    if value is None or value == "":
        return "blank"
    if any(hint in field_key.lower() for hint in _MONEY_HINTS):
        try:
            amount = Decimal(str(value).replace(",", "").replace("₹", "").strip())
        except (InvalidOperation, ValueError):
            return str(value)
        whole, _, fraction = f"{amount:.2f}".partition(".")
        sign = "-" if whole.startswith("-") else ""
        digits = whole.lstrip("-")
        head, tail = digits[:-3], digits[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        indian = ",".join([*groups, tail]) if groups else tail
        return f"₹{sign}{indian}" + ("" if fraction == "00" else f".{fraction}")
    return str(value)


def _operand(registry: Registry, operand: str | None) -> tuple[str, str] | None:
    if not operand or operand == "-" or "." not in operand:
        return None
    document, field_key = operand.split(".", 1)
    if document.startswith("_"):
        label = {"_reconciliation": "Standard / master", "_derived": "Calculated"}.get(document, "Reference")
        return label, _label(field_key.split(":")[-2] if ":" in field_key else field_key)
    key = "booking_docket" if document in {"booking_form", "booking_docket"} else document
    template = registry.documents.get(key)
    return (template.display_name if template else _label(document)), _label(field_key)


def _document_ids(connection: Connection, registry: Registry, *, tenant_id: str, journey_id: UUID,
                  template_keys: list[str]) -> list[str]:
    types: list[str] = []
    for key in template_keys:
        template = registry.documents.get(key)
        if template:
            types.extend([template.key, *template.di_types])
    if not types:
        return []
    return [
        str(value) for value in connection.execute(
            text(
                """
                SELECT di_document_id FROM auditcore.evidence
                WHERE tenant_id=:tenant_id AND journey_id=:journey_id
                  AND association_status='ACTIVE' AND document_type_key = ANY(:types)
                ORDER BY linked_at_utc
                """
            ),
            {"tenant_id": tenant_id, "journey_id": journey_id, "types": types},
        ).scalars().all()
    ]


def describe_failure(
    connection: Connection,
    registry: Registry,
    *,
    tenant_id: str,
    journey_id: UUID,
    control: ControlTemplate,
    reason: str | None,
    details: dict[str, Any],
) -> tuple[str, str, dict[str, Any]]:
    """(title, description, reference) a PC can act on without knowing rule codes."""
    reference: dict[str, Any] = {
        "generatedBy": "SYSTEM",
        "sourceType": "RULE",
        "sourceCode": control.code,
        "controlMode": control.mode,
        "category": control.category,
    }
    if control.mode == "EXTERNAL":
        left = _operand(registry, (control.operands or {}).get("left"))
        right = _operand(registry, (control.operands or {}).get("right"))
        left_field = str((control.operands or {}).get("left") or "").split(".")[-1]
        right_field = str((control.operands or {}).get("right") or "").split(".")[-1]
        reference.update({
            "operands": control.operands,
            "leftValue": details.get("leftValue"),
            "rightValue": details.get("rightValue"),
            "documentTypes": list(control.depends_on_documents),
            "documentIds": _document_ids(connection, registry, tenant_id=tenant_id, journey_id=journey_id,
                                         template_keys=list(control.depends_on_documents)),
            "fieldKeys": [f for f in (left_field, right_field) if f],
        })
        if left and right:
            title = f"Review {left[1].lower()}: {left[0]} vs {right[0]}"
            description = (
                f"{left[0]} shows {left[1]} of {format_value(left_field, details.get('leftValue'))}, "
                f"while {right[0]} shows {right[1]} of {format_value(right_field, details.get('rightValue'))}. "
                "Check both documents: correct the extraction if a value was misread, "
                "or add evidence explaining the difference."
            )
        elif left:
            title = f"Review {left[1].lower()} on {left[0]}"
            description = (
                f"{left[0]} shows {left[1]} of {format_value(left_field, details.get('leftValue'))}. "
                f"{reason or 'This does not meet the audit rule.'}"
            )
        else:
            title = _label(control.code.lower())
            description = reason or "The audit rule found a problem. Review the related documents."
        return title, description, reference

    if control.mode == "GATE":
        gates = details.get("gates") or {}
        payment = gates.get("MINIMUM_BOOKING_PAYMENT")
        if payment:
            reference["documentTypes"] = ["dealer_receipt"]
            return (
                "Collect the remaining booking amount",
                (
                    f"Receipts total {format_value('amount', payment.get('receiptTotal'))} against the minimum "
                    f"booking amount of {format_value('amount', payment.get('minimumAmount'))} "
                    f"({format_value('amount', payment.get('shortfall'))} short). Upload the remaining "
                    "receipt(s), or correct a receipt amount that was misread."
                ),
                reference,
            )
        return (_label(control.code.lower()), reason or "A required checkpoint is not met.", reference)

    if control.mode == "PAGES":
        return (
            "Fix pages that could not be processed",
            (
                f"{details.get('pageCount', 'Some')} page(s) could not be processed by document intelligence. "
                "Retry them, or re-upload a clearer scan."
            ),
            reference,
        )

    # Native / sync / event findings carry their own business wording.
    reference["findingTitle"] = details.get("findingTitle")
    # A question for the PC (its answers), and what the check looked at.
    for key in ("question", "answers", "paymentIds", "documentIds", "components", "discounts",
                "uploadFirst", "documentTypes"):
        if details.get(key):
            reference[key] = details[key]
    title = str(details.get("findingTitle") or _label(control.code.lower()))[:300]
    parts = [str(p) for p in (details.get("findingDescription"), reason) if p]
    expected, observed = details.get("expected"), details.get("observed")
    if expected or observed:
        parts.append(f"Expected: {expected or '-'}. Found: {observed or '-'}.")
    description = " ".join(dict.fromkeys(parts)) or "The audit check failed. Review the related documents."
    return title, description, reference


_DOCUMENT_POINTER_KEYS = ("documentId", "documentIds", "referenceDocumentId")


def document_pointers(reference: dict[str, Any] | None) -> dict[str, Any]:
    """The documents a task's reference opens -- what the task links to, as
    opposed to the issue it is about (``_issue_hash``)."""
    reference = reference or {}
    pointers: dict[str, Any] = {}
    for key in _DOCUMENT_POINTER_KEYS:
        value = reference.get(key)
        if isinstance(value, list):
            pointers[key] = sorted(str(item) for item in value)
        elif value is not None:
            pointers[key] = str(value)
    return pointers


def _issue_hash(reference: dict[str, Any]) -> str:
    material = {k: reference.get(k) for k in ("sourceCode", "leftValue", "rightValue", "fields", "findingTitle")}
    return hashlib.sha256(_json(material).encode()).hexdigest()[:24]


def _existing(connection: Connection, *, tenant_id: str, dedupe_key: str) -> dict[str, Any] | None:
    row = connection.execute(
        text("SELECT * FROM auditcore.p2_tasks WHERE tenant_id=:t AND dedupe_key=:k FOR UPDATE"),
        {"t": tenant_id, "k": dedupe_key},
    ).mappings().one_or_none()
    return dict(row) if row else None


# Cash transactions raise no tasks (product owner, 2026-10-31: "For any cash
# transactions supress the Tasks and remove all the existing tasks for cash
# transactions"). The one place that decides it: raise_or_refresh raises
# nothing for these checks -- native or Rule Engine, whoever calls it -- and
# cancels a task one of them left open. The checks that still run keep their
# result on the ledger, and CASH_ABOVE_LIMIT keeps its Audit Finding (the
# Sec 269ST limit, shown on the Audit Summary); the cash intimation question
# and its finding are retired (uc03_p2_audit_rules). uc03_cash_task_cleanup
# cancels the tasks raised before.
SUPPRESSED_TASK_CODES = frozenset({
    "CASH_INTIMATION_UNCONFIRMED",   # the PC's "was the cash intimated?" (retired)
    "CASH_NOT_INTIMATED",            # the TL's finding on a "No" (retired)
    "CASH_ABOVE_LIMIT",              # one cash receipt above P2_CASH_RECEIPT_LIMIT (finding kept)
    "PAYMENT_MODE_CASH_UNRECEIPTED",  # Rule Engine: ledger cash credit vs the receipts
})
SUPPRESSED_TASK_RESULT = {
    "outcome": "CHECK_RETIRED",
    "reason": "Cash transactions raise no tasks (product owner, 2026-10-31)",
}

# Checks whose problem already has its own task, naming the documents
# (2026-11-01). The check's result stays on the ledger (and the Audit
# Summary); the check raises no second task, and one left open is cancelled.
# Each of them raised "The audit check failed. Review the related documents."
# with no document in it -- 993 open on 2026-11-01 -- because what they found
# is written on those tasks, not on an Audit Finding the check task can read:
#   WRONG_DOCUMENT       the PC's "Customer name differs on ..." / "names another
#                        dealership" task (sync_name_consistency_tasks; product
#                        owner 2026-10-29: a wrong name is one PC task per Journey);
#   MANUAL_VERIFICATION  the PC's field review task, one per document
#                        (sync_field_review_tasks);
#   INVOICE_SKU_MISMATCH the SKU task the invoice raised -- invoices disagree, price
#                        differs, review the SKU, booking forms disagree
#                        (uc03_model_resolution._document_tasks).
# Only the check's own task (control:<journey>:<code>) is affected: the field
# review tasks also carry source code MANUAL_VERIFICATION and are untouched.
OWN_TASK_CODES = frozenset({"WRONG_DOCUMENT", "MANUAL_VERIFICATION", "INVOICE_SKU_MISMATCH"})
OWN_TASK_RESULT = {
    "outcome": "OWN_TASK",
    "reason": "This check's problem has its own task, which names the documents (2026-11-01)",
}


# Tasks due to the booking form that are no longer raised (product owner
# 2026-11-15: "lets remove all the tasks due to booking forms", then "Correct
# the booking date on the Booking Docket ... SKU questions raised from the
# booking form's price or vehicle ... Upload the Booking Docket ... Check N
# fields on Booking Docket -- lets keep these only"). Gone: every check that
# compares the booking form with another document, a wrong customer or dealer
# name on it, and its figures not read. Kept: the booking date to enter or
# correct, the SKU questions from its price or vehicle, "Upload the Booking
# Docket" and the field checks on it. Payment dated before the booking is a
# payment check and stays (2026-11-14 rule).
BOOKING_FORM_TYPES = frozenset({"booking_form", "booking_docket"})
BOOKING_FORM_TASK_CODES = frozenset({
    "PRICE_BOOKING_VS_INVOICE", "MODEL_VARIANT_BOOKING_VS_INVOICE", "CUSTOMER_NAME_BOOKING_VS_INVOICE",
    "KYC_NAME_VS_BOOKING", "ACCESSORY_BOOKING_VS_INVOICE", "DISCOUNT_INVOICE_VS_BOOKING",
    "INVOICE_DATE_BEFORE_BOOKING", "BOOKING_TO_DELIVERY_EXCESS", "BOOKING_AMOUNT_ZERO",
    "BOOKING_RECEIPT_SUM_VS_BOOKING_FORM",
})
BOOKING_FORM_TASK_RESULT = {
    "outcome": "CHECK_RETIRED",
    "reason": "Checks of the booking form against other documents raise no tasks (product owner, 2026-11-15)",
}


# Observations raise no task (closing list item 8, 2026-11-16; check catalogue
# of 15 Nov): the check still runs and its result stays on the ledger and the
# journey, but nobody is asked to act. A customer insuring the vehicle himself
# is his choice (9 of 10 decided tasks were false positives); a payment inside
# the grace period is within the rule.
INFORMATIONAL_TASK_CODES = frozenset({"SELF_INSURANCE_DECLARED", "PAYMENT_AFTER_DELIVERY_WITHIN_GRACE"})
INFORMATIONAL_TASK_RESULT = {
    "outcome": "INFORMATIONAL",
    "reason": "An observation: recorded on the journey, raises no task (closing list item 8, 2026-11-16)",
}


def about_the_booking_form(source_code: str | None, reference: dict[str, Any] | None) -> bool:
    """Whether a task is one of the booking form's retired tasks: a check of
    the booking form against another document, or a wrong customer / dealer
    name on the booking form itself."""
    if source_code in BOOKING_FORM_TASK_CODES:
        return True
    if source_code in ("WRONG_DEALER_NAME", "WRONG_CUSTOMER_NAME"):
        reference = reference or {}
        types = {str(reference[k]) for k in ("templateKey", "documentType", "diType") if reference.get(k)}
        return bool(types) and types <= BOOKING_FORM_TYPES
    return False


def cancel_suppressed_task(connection: Connection, *, tenant_id: str, journey_id: UUID,
                           dedupe_key: str, result: dict[str, Any] | None = None) -> UUID | None:
    """Cancel the open task under ``dedupe_key`` as a check that raises no
    task (``result``, CHECK_RETIRED by default, with a CANCELLED task event).
    None if none is open."""
    result = result or SUPPRESSED_TASK_RESULT
    existing = _existing(connection, tenant_id=tenant_id, dedupe_key=dedupe_key)
    if existing is None or str(existing["task_status"]) not in _OPEN:
        return None
    task_id = UUID(str(existing["task_id"]))
    connection.execute(
        text(
            """
            UPDATE auditcore.p2_tasks
            SET task_status='CANCELLED',
                completion_result=COALESCE(completion_result, '{}'::jsonb) || CAST(:result AS jsonb),
                updated_at_utc=now()
            WHERE tenant_id=:t AND task_id=:id
            """
        ),
        {"t": tenant_id, "id": task_id, "result": _json(result)},
    )
    record_task_event(connection, tenant_id=tenant_id, journey_id=journey_id, task_id=task_id,
                      event_type="CANCELLED", actor_id="SYSTEM", actor_role_code="SYSTEM",
                      details={**result, "sourceCode": existing.get("source_code"),
                               "previousStatus": str(existing["task_status"])})
    return task_id


# Raise only once the reading settles (closing list item 8, 2026-11-16). Live
# 7-15 Nov: 48% of the field-review tasks, a third of the booking date and SKU
# price tasks and 42% of the deal type questions were withdrawn by the system,
# a median 0-3 minutes after they were raised -- raised on the first pages of
# an upload, withdrawn when the next ones were read. While the Journey's pages
# are still being read, a check's task is not raised or reopened: the
# evaluation after the reading raises it (a follow-up is queued in case
# nothing else asks for one). A page left "being read" for hours does not
# hold the Journey's tasks back.
SETTLE_SOURCE_TYPES = frozenset({"RULE", "DOCUMENT_FIELD", "RESOLVER", "EVIDENCE"})
# Tasks a person's action raises (a Reviewer's corrections, their re-check) are
# raised at once, reading or not.
SETTLE_EXEMPT_CODES = frozenset({"REVIEWER_CORRECTIONS_INFO", "CORRECTIONS_RECHECK"})
_SETTLE_FOLLOW_UP_SECONDS = 600
_SETTLE_STALE_HOURS = 2


def reading_in_progress(connection: Connection, *, tenant_id: str, journey_id: UUID) -> bool:
    """Pages of the Journey being read now (not a page stuck for hours)."""
    from audit_core.uc03_p2_journey_views import _IN_FLIGHT

    return bool(connection.execute(
        text("SELECT EXISTS (SELECT 1 FROM auditcore.p2_document_queue WHERE tenant_id=:t AND journey_id=:j "
             "AND queue_status = ANY(:statuses) AND retired_at_utc IS NULL "
             "AND updated_at_utc > now() - make_interval(hours => :stale))"),
        {"t": tenant_id, "j": journey_id, "statuses": list(_IN_FLIGHT), "stale": _SETTLE_STALE_HOURS},
    ).scalar_one())


def _follow_up_when_settled(connection: Connection, *, tenant_id: str, journey_id: UUID) -> None:
    """A recompute and a forced run of the checks after the reading, so a task
    held back is raised even if no later change asks for it."""
    from audit_core.uc03_p2_controls import request_control_evaluation
    from audit_core.uc03_p2_runtime import enqueue_work

    enqueue_work(connection, tenant_id=tenant_id, journey_id=journey_id, work_type="STAGE_RECOMPUTE",
                 work_key=f"booking:{journey_id}", payload={}, correlation_id=None,
                 delay_seconds=_SETTLE_FOLLOW_UP_SECONDS)
    request_control_evaluation(connection, tenant_id=tenant_id, journey_id=journey_id,
                               delay_seconds=_SETTLE_FOLLOW_UP_SECONDS, force=True)


def file_uploader(connection: Connection, *, tenant_id: str, journey_id: UUID, reference: dict[str, Any],
                  owner: str) -> str | None:
    """Who a PC's task about one uploaded file goes to when it is not the booking's own PC:
    the person who uploaded that file (product owner 2026-11-24: a Drive file joined to a
    booking another PC made -- its failed page must be resubmitted by the PC who sent it,
    not left with the booking's creator). None when the file is the booking PC's own, or
    the task is not a PC's or not about one file; such a task stays with the PC role."""
    batch_id = reference.get("batchId")
    if str(owner or "").upper() != "PC" or not batch_id:
        return None
    row = connection.execute(
        text(
            """
            SELECT b.uploaded_by_actor_id AS uploader, j.created_by_actor_id AS booking_pc
            FROM auditcore.p2_upload_batches b
            JOIN auditcore.journeys j ON j.tenant_id=b.tenant_id AND j.journey_id=b.journey_id
            WHERE b.tenant_id=:t AND b.journey_id=:j AND CAST(b.batch_id AS text)=:b
            """
        ),
        {"t": tenant_id, "j": journey_id, "b": str(batch_id)},
    ).mappings().one_or_none()
    if row is None or not row["uploader"] or row["uploader"] in ("SYSTEM", row["booking_pc"]):
        return None
    return str(row["uploader"])


def raise_or_refresh(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    dedupe_key: str,
    task_type: str,
    source_type: str,
    source_code: str,
    title: str,
    description: str,
    reference: dict[str, Any],
    severity: str,
    registry: Registry,
    evaluation_started_at: datetime | None = None,
) -> tuple[UUID | None, str]:
    """Create, refresh, return or reopen the one task for a logical issue.
    Returns (task_id, what happened); (None or the cancelled task, "SUPPRESSED")
    for a check that raises no task (SUPPRESSED_TASK_CODES)."""
    if source_code in SUPPRESSED_TASK_CODES:
        return cancel_suppressed_task(connection, tenant_id=tenant_id, journey_id=journey_id,
                                      dedupe_key=dedupe_key), "SUPPRESSED"
    if about_the_booking_form(source_code, reference):
        return cancel_suppressed_task(connection, tenant_id=tenant_id, journey_id=journey_id,
                                      dedupe_key=dedupe_key, result=BOOKING_FORM_TASK_RESULT), "SUPPRESSED"
    if source_code in INFORMATIONAL_TASK_CODES:
        return cancel_suppressed_task(connection, tenant_id=tenant_id, journey_id=journey_id,
                                      dedupe_key=dedupe_key, result=INFORMATIONAL_TASK_RESULT), "SUPPRESSED"
    switched_off = off_result(connection, tenant_id, source_code)
    if switched_off is not None:
        # Switched off for the Project in Project Administration (2026-11-19).
        return cancel_suppressed_task(connection, tenant_id=tenant_id, journey_id=journey_id,
                                      dedupe_key=dedupe_key, result=switched_off), "SUPPRESSED"
    template = registry.tasks[task_type]
    priority = _PRIORITY_BY_SEVERITY.get(severity, "NORMAL")
    reference = {**reference, "issueHash": _issue_hash(reference)}
    existing = _existing(connection, tenant_id=tenant_id, dedupe_key=dedupe_key)
    assignee = file_uploader(connection, tenant_id=tenant_id, journey_id=journey_id, reference=reference,
                             owner=template.owner)
    now = datetime.now(UTC)
    would_raise = existing is None or (
        str(existing["task_status"]) == "VERIFIED_COMPLETE"
        and not (existing["completion_result"] or {}).get("verdict")
        and (existing["completion_result"] or {}).get("acceptedIssueHash") != reference["issueHash"])
    if (would_raise and source_type in SETTLE_SOURCE_TYPES and source_code not in SETTLE_EXEMPT_CODES
            and reading_in_progress(connection, tenant_id=tenant_id, journey_id=journey_id)):
        _follow_up_when_settled(connection, tenant_id=tenant_id, journey_id=journey_id)
        return (UUID(str(existing["task_id"])) if existing else None), "DEFERRED"

    if existing is None:
        task_id = connection.execute(
            text(
                """
                INSERT INTO auditcore.p2_tasks (
                    tenant_id, journey_id, task_type, category, origin_kind, source_type, source_code,
                    dedupe_key, title, description, reference, severity, priority,
                    assigned_role_code, assigned_actor_id, allowed_actions, completion_protocol, due_at_utc
                ) VALUES (
                    :t, :j, :type, :category, 'SYSTEM', :source_type, :source_code,
                    :key, :title, :description, CAST(:reference AS jsonb), :severity, :priority,
                    :owner, :assignee, CAST(:actions AS jsonb), 'MACHINE_VERIFIED', :due
                ) RETURNING task_id
                """
            ),
            {
                "t": tenant_id, "j": journey_id, "type": task_type, "category": template.category,
                "source_type": source_type, "source_code": source_code, "key": dedupe_key,
                "title": title[:300], "description": description, "reference": _json(reference),
                "severity": severity, "priority": priority, "owner": template.owner, "assignee": assignee,
                "actions": _json(list(template.actions)), "due": now + timedelta(hours=_SLA_HOURS[priority]),
            },
        ).scalar_one()
        task_id = UUID(str(task_id))
        connection.execute(
            text("UPDATE auditcore.p2_tasks SET root_task_id=task_id WHERE tenant_id=:t AND task_id=:id"),
            {"t": tenant_id, "id": task_id},
        )
        record_task_event(connection, tenant_id=tenant_id, journey_id=journey_id, task_id=task_id,
                          event_type="RAISED", actor_id="SYSTEM", actor_role_code="SYSTEM",
                          details={"reason": description})
        return task_id, "RAISED"

    task_id = UUID(str(existing["task_id"]))
    status = str(existing["task_status"])
    result = dict(existing["completion_result"] or {})
    new_status, outcome = status, "UNCHANGED"
    if status == "VERIFIED_COMPLETE":
        if result.get("acceptedIssueHash") == reference["issueHash"]:
            return task_id, "ACCEPTED_EXCEPTION"
        if result.get("verdict"):
            # A Team Lead's verdict on this check's finding stands for the
            # Journey; the finding is reopened from Findings if ever needed.
            return task_id, "ACCEPTED_EXCEPTION"
        new_status, outcome = "READY", "REOPENED"
    elif status == "VERIFYING":
        submitted = result.get("submittedAt")
        submitted_at = datetime.fromisoformat(submitted) if submitted else None
        if (evaluation_started_at is not None and (submitted_at is None or evaluation_started_at > submitted_at)
                and not _documents_in_flight(connection, tenant_id=tenant_id, journey_id=journey_id)):
            new_status, outcome = "RETURNED", "RETURNED"
    elif status == "CANCELLED":
        from audit_core.uc03_finding_invariants import cancelled_with_its_finding

        if not (closed_by_switch(result) or cancelled_with_its_finding(
                connection, tenant_id=tenant_id, task_status=status, result=result,
                reference=dict(existing["reference"] or {}))):
            return task_id, "CANCELLED"
        # Closed when its kind was switched off and the kind is on again
        # (2026-11-19), or cancelled only with a finding the system closed and
        # the check fails again (2026-11-20): the task comes back.
        new_status, outcome = "READY", "REOPENED"

    # A check that moved to another executor keeps its code, and so its task
    # (2026-11-15: twelve Rule Engine checks now run in Audit Core): the task
    # takes the template the check raises now -- its type, owner and actions.
    retyped = existing["task_type"] != task_type
    content_changed = (
        retyped
        or existing["title"] != title[:300]
        or existing["description"] != description
        or (existing["reference"] or {}).get("issueHash") != reference["issueHash"]
        # The document a task opens is not part of the issue (it stays the
        # same issue, so an accepted exception still holds), but the task must
        # follow it: pages read one by one and then read again as one document
        # are replaced by the grouped copy, and a task left on the page copy
        # opened "Document was not found" (UTK-SA-261103-044, 2026-11-16: 50
        # open tasks on Mahindra Orissa pointed at replaced copies).
        or document_pointers(existing["reference"]) != document_pointers(reference)
    )
    # An open task about another PC's file follows its uploader once (a task a person has
    # assigned keeps its assignee).
    reassign = assignee is not None and existing["assigned_actor_id"] is None
    if outcome == "UNCHANGED" and not content_changed and not reassign:
        return task_id, "UNCHANGED"
    connection.execute(
        text(
            """
            UPDATE auditcore.p2_tasks
            SET title=:title, description=:description, reference=CAST(:reference AS jsonb),
                severity=:severity, priority=:priority, task_status=:status,
                task_type=:type, category=:category, assigned_role_code=:owner,
                assigned_actor_id=COALESCE(assigned_actor_id, :assignee),
                allowed_actions=CASE WHEN :retyped THEN CAST(:actions AS jsonb) ELSE allowed_actions END,
                round_number=round_number + CASE WHEN :reopened THEN 1 ELSE 0 END,
                due_at_utc=CASE WHEN :reopened THEN :due ELSE due_at_utc END,
                verified_at_utc=CASE WHEN :reopened THEN NULL ELSE verified_at_utc END,
                updated_at_utc=now()
            WHERE tenant_id=:t AND task_id=:id
            """
        ),
        {
            "t": tenant_id, "id": task_id, "title": title[:300], "description": description,
            "reference": _json(reference), "severity": severity, "priority": priority,
            "status": new_status, "reopened": outcome == "REOPENED",
            "due": now + timedelta(hours=_SLA_HOURS[priority]),
            "type": task_type if retyped else existing["task_type"],
            "category": template.category if retyped else existing["category"],
            "owner": template.owner if retyped else existing["assigned_role_code"],
            "retyped": retyped, "actions": _json(list(template.actions)), "assignee": assignee,
        },
    )
    record_task_event(
        connection, tenant_id=tenant_id, journey_id=journey_id, task_id=task_id,
        event_type=("MACHINE_VERIFICATION_FAIL" if outcome == "RETURNED" else outcome if outcome != "UNCHANGED"
                    else "UPDATED"),
        actor_id="SYSTEM", actor_role_code="SYSTEM", details={"reason": description},
    )
    return task_id, outcome if outcome != "UNCHANGED" else "UPDATED"


def _documents_in_flight(connection: Connection, *, tenant_id: str, journey_id: UUID) -> bool:
    """Pages of the Journey still being read (product owner 2026-11-14: "PC
    closes the task but it is not getting closed or submitted for review").
    A PC uploads the missing document and submits the task; the evaluation
    that ran two seconds later -- the upload still being read -- found the
    document still missing and returned the task. While anything the PC sent
    is still being read, a submitted task stays with the system (VERIFYING):
    the evaluation after the read decides."""
    from audit_core.uc03_p2_journey_views import _IN_FLIGHT

    return bool(connection.execute(
        text("SELECT EXISTS (SELECT 1 FROM auditcore.p2_document_queue WHERE tenant_id=:t AND journey_id=:j "
             "AND queue_status = ANY(:statuses))"),
        {"t": tenant_id, "j": journey_id, "statuses": list(_IN_FLIGHT)},
    ).scalar_one())


def close_tasks_for_finding(connection: Connection, *, tenant_id: str, finding_id: UUID, verdict: str,
                            actor_id: str | None, actor_role: str | None, comment: str | None) -> int:
    """A Team Lead's verdict on a finding (confirmed breach, false positive,
    resolved) closes every open task raised for it; the verdict is kept on
    the task so the check does not raise it again."""
    rows = connection.execute(
        text(
            """
            SELECT task_id, journey_id, reference FROM auditcore.p2_tasks
            WHERE tenant_id=:t AND reference->>'findingId'=:f AND task_status = ANY(:open)
            FOR UPDATE
            """
        ),
        {"t": tenant_id, "f": str(finding_id), "open": list(_OPEN)},
    ).mappings().all()
    now = datetime.now(UTC).isoformat()
    for row in rows:
        reference = dict(row["reference"] or {})
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_tasks
                SET task_status='VERIFIED_COMPLETE', verified_at_utc=now(),
                    completion_result=COALESCE(completion_result, '{}'::jsonb) || CAST(:result AS jsonb),
                    updated_at_utc=now()
                WHERE tenant_id=:t AND task_id=:id
                """
            ),
            {"t": tenant_id, "id": row["task_id"], "result": _json({
                "outcome": verdict, "verdict": verdict, "acceptedIssueHash": reference.get("issueHash"),
                "verdictBy": actor_id, "verdictRole": actor_role, "verdictAt": now, "comment": comment,
            })},
        )
        record_task_event(connection, tenant_id=tenant_id, journey_id=UUID(str(row["journey_id"])),
                          task_id=UUID(str(row["task_id"])), event_type="VERDICT", actor_id=actor_id or "SYSTEM",
                          actor_role_code=actor_role or "SYSTEM", comment=comment,
                          details={"verdict": verdict, "findingId": str(finding_id)})
    return len(rows)


def resolve_if_open(connection: Connection, *, tenant_id: str, journey_id: UUID, dedupe_key: str,
                    evidence: dict[str, Any]) -> UUID | None:
    existing = _existing(connection, tenant_id=tenant_id, dedupe_key=dedupe_key)
    if existing is None or str(existing["task_status"]) not in _OPEN:
        return None
    task_id = UUID(str(existing["task_id"]))
    connection.execute(
        text(
            """
            UPDATE auditcore.p2_tasks
            SET task_status='VERIFIED_COMPLETE', verified_at_utc=now(),
                completion_result=completion_result || CAST(:result AS jsonb), updated_at_utc=now()
            WHERE tenant_id=:t AND task_id=:id
            """
        ),
        {"t": tenant_id, "id": task_id, "result": _json({"machineVerification": "PASS", **evidence})},
    )
    record_task_event(connection, tenant_id=tenant_id, journey_id=journey_id, task_id=task_id,
                      event_type="MACHINE_VERIFICATION_PASS", actor_id="SYSTEM", actor_role_code="SYSTEM",
                      details=evidence)
    return task_id


# Task types that ask the PC a question rather than for a fix: asked only once
# delivery has started (2026-10-28).
QUESTION_TASK_TYPES = frozenset({"PC_CONFIRMATION"})

# A check that cannot run now (WAITING_FOR_FACTS) closes the task it raised when
# it failed (product owner 2026-11-01): the task's figures are ones the check no
# longer stands behind ("Ex-showroom Rs 5,000 short" on SHI-SS-261031-007 once
# its model had no price list), and what it waits for has its own task -- the
# booking date, the model, the account statement. It is raised again, with the
# figures as they then are, when the check fails again (a closed task reopens).
# These checks' waiting IS the ask, so their task stays open.
WAITING_IS_THE_ASK = frozenset({
    "BOOKING_DATE_UNUSABLE",          # "No usable booking date": correct the date
    "BK_MIN_BOOKING_AMOUNT_NOT_MET",  # upload receipts up to the minimum booking amount
    "BK_MIN_BOOKING_PROOF_PRESENT",
})


def close_waiting_task(connection: Connection, *, tenant_id: str, journey_id: UUID, control_code: str,
                       waiting_for: str | None) -> UUID | None:
    """Close the open task of a check that is waiting for facts. None if none is open."""
    return resolve_if_open(
        connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=f"control:{journey_id}:{control_code}",
        evidence={"machineVerification": "WAITING_FOR_FACTS", "controlCode": control_code,
                  "controlStatus": "WAITING_FOR_FACTS", "waitingFor": waiting_for,
                  "closedBecause": "The check cannot run until this is on file; it is raised again with "
                                   "current figures if it fails then.",
                  "verifiedAt": datetime.now(UTC).isoformat()},
    )


def apply_control_transitions(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    transitions: list,
    evaluation_started_at: datetime | None,
    registry: Registry | None = None,
) -> dict[str, int]:
    registry = registry or get_registry()
    counts: dict[str, int] = {}
    delivery_started: bool | None = None
    for transition in transitions:
        control = registry.controls.get(transition.control_code)
        if control is None:
            continue
        key = f"control:{journey_id}:{control.code}"
        switched_off = off_result(connection, tenant_id, control.code)
        if switched_off is not None:
            # Switched off for the Project in Project Administration (2026-11-19).
            cancel_suppressed_task(connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                                   result=switched_off)
            counts["SWITCHED_OFF"] = counts.get("SWITCHED_OFF", 0) + 1
            continue
        if control.code in SUPPRESSED_TASK_CODES:
            # Cash transactions raise no tasks (product owner, 2026-10-31):
            # whatever the result, no task; one left open is cancelled.
            cancel_suppressed_task(connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key)
            counts["SUPPRESSED"] = counts.get("SUPPRESSED", 0) + 1
            continue
        if control.code in BOOKING_FORM_TASK_CODES:
            # The booking form raises no tasks (product owner, 2026-11-15).
            cancel_suppressed_task(connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                                   result=BOOKING_FORM_TASK_RESULT)
            counts["SUPPRESSED"] = counts.get("SUPPRESSED", 0) + 1
            continue
        if control.code in INFORMATIONAL_TASK_CODES:
            # An observation raises no task (closing list item 8, 2026-11-16).
            cancel_suppressed_task(connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                                   result=INFORMATIONAL_TASK_RESULT)
            counts["SUPPRESSED"] = counts.get("SUPPRESSED", 0) + 1
            continue
        if control.code in OWN_TASK_CODES:
            # Its problem has its own task, naming the documents (2026-11-01):
            # no second, empty one; one left open is cancelled.
            cancel_suppressed_task(connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                                   result=OWN_TASK_RESULT)
            counts["OWN_TASK"] = counts.get("OWN_TASK", 0) + 1
            continue
        if transition.current == "FAIL" and control.task_type in QUESTION_TASK_TYPES:
            # The PC's questions (accessories fitted? who paid?)
            # are asked once delivery has started (product owner 2026-10-28:
            # fewer tasks); until then the check stays unanswered on the ledger
            # and an open question closes, to come back at delivery.
            if delivery_started is None:
                from audit_core.uc03_p2_stage import delivery_has_started

                delivery_started = delivery_has_started(connection, tenant_id=tenant_id, journey_id=journey_id)
            if not delivery_started:
                outcome = "VERIFIED" if resolve_if_open(
                    connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                    evidence={"controlCode": control.code, "deferredUntil": "DELIVERY_STARTED",
                              "verifiedAt": datetime.now(UTC).isoformat()},
                ) else "DEFERRED"
                counts[outcome] = counts.get(outcome, 0) + 1
                continue
        if transition.current == "FAIL":
            reason = connection.execute(
                text("SELECT status_reason FROM auditcore.p2_control_state "
                     "WHERE tenant_id=:t AND journey_id=:j AND control_code=:c"),
                {"t": tenant_id, "j": journey_id, "c": control.code},
            ).scalar_one_or_none()
            title, description, reference = describe_failure(
                connection, registry, tenant_id=tenant_id, journey_id=journey_id,
                control=control, reason=reason, details=transition.details,
            )
            if transition.finding_id:
                reference["findingId"] = str(transition.finding_id)
            reference["stage"] = transition.stage
            severity = str(
                control.severity
                or _RULE_ENGINE_SEVERITY.get(str(transition.details.get("ruleEngineSeverity") or "").upper())
                or "MEDIUM"
            )
            _, outcome = raise_or_refresh(
                connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                task_type=control.task_type, source_type="RULE", source_code=control.code,
                title=title, description=description, reference=reference, severity=severity,
                registry=registry, evaluation_started_at=evaluation_started_at,
            )
        elif transition.current in {"PASS", "NOT_APPLICABLE"}:
            outcome = "VERIFIED" if resolve_if_open(
                connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                evidence={"controlCode": control.code, "controlStatus": transition.current,
                          "verifiedAt": datetime.now(UTC).isoformat()},
            ) else "NONE"
        elif transition.current == "WAITING_FOR_FACTS" and control.code not in WAITING_IS_THE_ASK:
            waiting_for = connection.execute(
                text("SELECT status_reason FROM auditcore.p2_control_state "
                     "WHERE tenant_id=:t AND journey_id=:j AND control_code=:c"),
                {"t": tenant_id, "j": journey_id, "c": control.code},
            ).scalar_one_or_none()
            if close_waiting_task(connection, tenant_id=tenant_id, journey_id=journey_id,
                                  control_code=control.code, waiting_for=waiting_for) is None:
                continue
            outcome = "CLOSED_WAITING"
        else:
            continue  # technical states (and a waiting that is the ask) keep verification pending
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def _field_with_confidence(field: dict[str, Any]) -> str:
    confidence = field["confidence"]
    shown = "no confidence" if confidence is None else f"{confidence:.0f}%"
    return f"{_label(field['fieldKey'])} ({shown})"


def _date_problem(field: dict[str, Any], floor: date | None) -> str:
    """"Receipt date read as 12/03/2019, before July 2026": what the PC
    checks on the page and why it is almost certainly misread."""
    shown = format_value(field["fieldKey"], field.get("value"))
    if "DATE_UNREADABLE" in field.get("reasons", ()):
        return f"{_label(field['fieldKey'])} read as {shown!r}, which is not a date"
    if "DATE_IN_FUTURE" in field.get("reasons", ()):
        return f"{_label(field['fieldKey'])} read as {shown}, which is after today"
    when = f", before {floor.strftime('%B %Y')}" if floor else ""
    return f"{_label(field['fieldKey'])} read as {shown}{when}"


def sync_field_review_tasks(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    registry: Registry | None = None,
    evaluation_started_at: datetime | None = None,
) -> dict[str, int]:
    """One MANUAL_VERIFICATION_REVIEW task per document with unreviewed
    low-confidence fields; tasks close themselves when none remain."""
    registry = registry or get_registry()
    pending = unreviewed_fields(connection, registry, tenant_id=tenant_id, journey_id=journey_id)
    # A receipt whose amount was not read is not counted as paid: the PC enters
    # it from the page (2026-11-01).
    pending += unread_receipt_amounts(connection, registry, tenant_id=tenant_id, journey_id=journey_id)
    # Nor is a booking whose KYC name was not read named, and its other named
    # documents are held until it is: the PC enters the name (2026-11-01).
    pending += unread_kyc_names(connection, registry, tenant_id=tenant_id, journey_id=journey_id)
    by_document: dict[str, list[dict[str, Any]]] = {}
    for item in pending:
        by_document.setdefault(item["documentId"], []).append(item)
    counts: dict[str, int] = {}
    floor = registry.extraction_rules.date_floor
    for document_id, fields in by_document.items():
        name = fields[0]["documentName"]
        # Misread dates first (they are wrong, not merely uncertain), then the
        # least certain reading first.
        fields.sort(key=lambda f: (f["severity"] != "HIGH", f["confidence"] is not None, f["confidence"] or 0))
        gst = [f for f in fields if "GST_SLAB_RETIRED" in f.get("reasons", ())]
        unbalanced = [f for f in fields if "STATEMENT_DOES_NOT_BALANCE" in f.get("reasons", ())]
        unread = [f for f in fields if NOT_READ in f.get("reasons", ())]
        vins = [f for f in fields if "VIN_MISREAD" in f.get("reasons", ())]
        dated = [f for f in fields if f["severity"] == "HIGH" and f not in gst and f not in unbalanced
                 and f not in unread and f not in vins]
        uncertain = [f for f in fields if f["severity"] != "HIGH"]
        sentences = []
        unread_amount = any(f["fieldKey"] == RECEIPT_AMOUNT_FIELD for f in unread)
        if unread_amount:
            sentences.append(
                f"The amount paid on the {name} was not read, so this receipt is not counted toward what the "
                "customer paid. Enter the amount printed on the page; if the page is not a receipt, say so."
            )
        elif unread:
            sentences.append(
                f"The name on the {name} was not read, so the booking has no customer name and its other "
                "documents are not used until it has one. Enter the name printed on the page."
            )
        if unbalanced:
            totals = statement_out_of_balance(statement_values(connection, tenant_id=tenant_id, document_id=document_id))
            if totals is not None:
                debit, credit, balance = totals
                sentences.append(
                    f"The {name} as read does not add up: debits Rs {debit:,.0f}, credits Rs {credit:,.0f}, balance "
                    f"Rs {balance:,.0f}. Some line was read wrongly; the Deal takes its figures from these lines. "
                    "Check every line against the page and correct the wrong ones."
                )
        if gst:
            sentences.append(
                f"The GST on the {name} was read as "
                + ", ".join(f"{_label(f['fieldKey'])} {format_value(f['fieldKey'], f.get('value'))}" for f in gst[:7])
                + ". That split no longer exists (since 22 Sep 2025 vehicles are taxed at 40%, 18% or 5% -- half "
                "each as CGST and SGST -- with no cess), so the reading is almost certainly not what the page "
                "prints. Correct each tax rate and amount to the page."
            )
        if vins:
            sentences.append(
                f"The VIN on the {name} was read as "
                + ", ".join(format_value(f["fieldKey"], f.get("value")) for f in vins)
                + ", a few characters off this vehicle's VIN: almost certainly a misread. It is not used until "
                "it is checked. Correct it to the page."
            )
        if dated:
            sentences.append(
                f"These dates on the {name} cannot be right as read: "
                + "; ".join(_date_problem(f, floor) for f in dated[:4])
                + (f" and {len(dated) - 4} more" if len(dated) > 4 else "") + "."
            )
        if uncertain:
            listed = ", ".join(_field_with_confidence(f) for f in uncertain[:6])
            more = f" and {len(uncertain) - 6} more" if len(uncertain) > 6 else ""
            sentences.append(f"These values on the {name} were read with low confidence: {listed}{more}.")
        sentences.append("Open the document, compare each value with the page and confirm or correct it.")
        severity = "HIGH" if dated or gst or unbalanced or unread or vins else "MEDIUM"
        count = len(fields)
        title = (
            f"Enter the amount on {name}: it was not read" if unread_amount and len(fields) == 1
            else f"Enter the name on {name}: it was not read" if unread and len(fields) == 1
            else f"Check the lines on {name}: they do not add up" if unbalanced
            else f"Check the VIN on {name}: it looks misread" if vins and len(fields) == len(vins)
            else f"Check the GST on {name}" if gst and not dated and not uncertain
            else f"Check {count} date{'s' if count != 1 else ''} on {name}" if dated and not uncertain and not gst
            else f"Verify {count} field{'s' if count != 1 else ''} on {name}"
        )
        reference = {
            "generatedBy": "SYSTEM", "sourceType": "DOCUMENT_FIELD", "sourceCode": "MANUAL_VERIFICATION",
            "documentId": document_id, "documentIds": [document_id], "templateKey": fields[0]["templateKey"],
            "fields": [{"fieldKey": f["fieldKey"], "canonicalFieldId": f["canonicalFieldId"],
                        "sourceFactVersion": f["sourceFactVersion"], "confidence": f["confidence"],
                        "threshold": f["threshold"], "reasons": f["reasons"],
                        "value": f.get("value") if f["severity"] == "HIGH" else None} for f in fields],
            "fieldKeys": [f["fieldKey"] for f in fields],
            "dateFloor": floor.isoformat() if floor and dated else None,
        }
        _, outcome = raise_or_refresh(
            connection, tenant_id=tenant_id, journey_id=journey_id,
            dedupe_key=f"field-review:{journey_id}:{document_id}",
            task_type="MANUAL_VERIFICATION_REVIEW", source_type="DOCUMENT_FIELD",
            source_code="MANUAL_VERIFICATION",
            title=title, description=" ".join(sentences),
            reference=reference, severity=severity, registry=registry,
            evaluation_started_at=evaluation_started_at,
        )
        counts[outcome] = counts.get(outcome, 0) + 1
    open_keys = connection.execute(
        text(
            """
            SELECT dedupe_key FROM auditcore.p2_tasks
            WHERE tenant_id=:t AND journey_id=:j AND task_type='MANUAL_VERIFICATION_REVIEW'
              AND dedupe_key LIKE 'field-review:%' AND task_status = ANY(:open)
            """
        ),
        {"t": tenant_id, "j": journey_id, "open": list(_OPEN)},
    ).scalars().all()
    for key in open_keys:
        if key.rsplit(":", 1)[-1] not in by_document:
            resolve_if_open(connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                            evidence={"allFieldsReviewed": True, "verifiedAt": datetime.now(UTC).isoformat()})
            counts["VERIFIED"] = counts.get("VERIFIED", 0) + 1
    return counts


def _stage_rows(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[tuple[str, str], dict[str, Any]]:
    rows = connection.execute(
        text(
            """
            SELECT stage_code, gate_key, gate_status, details FROM auditcore.p2_stage_gate_state
            WHERE tenant_id=:t AND journey_id=:j
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().all()
    return {(str(r["stage_code"]), str(r["gate_key"])): {**dict(r["details"] or {}), "passed": r["gate_status"] == "PASS"}
            for r in rows}


def _resolve_prefix_except(connection: Connection, *, tenant_id: str, journey_id: UUID, prefix: str,
                           keep: set[str], evidence: dict[str, Any] | Callable[[str], dict[str, Any]]) -> int:
    open_keys = connection.execute(
        text(
            """
            SELECT dedupe_key FROM auditcore.p2_tasks
            WHERE tenant_id=:t AND journey_id=:j AND dedupe_key LIKE :prefix AND task_status = ANY(:open)
            """
        ),
        {"t": tenant_id, "j": journey_id, "prefix": f"{prefix}%", "open": list(_OPEN)},
    ).scalars().all()
    closed = 0
    for key in open_keys:
        if key not in keep:
            resolve_if_open(connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                            evidence=evidence(key) if callable(evidence) else evidence)
            closed += 1
    return closed


# A file still being worked on this long after upload gets an Info status
# task. Since 2026-10-21 no page takes more than 30 minutes (the worker fails
# it: uc03_p2_worker.fail_unsettled_pages), so this is a safety net for a
# file whose read pages are still being copied, or a worker that was down.
_UPLOAD_STATUS_AFTER_SECONDS = int(os.environ.get("P2_UPLOAD_STATUS_AFTER_SECONDS", str(60 * 60)))
_SETTLED_PAGE_STATES = ("READY", "SUPPORTING", "NEEDS_REVIEW", "CANCELLED", "MERGED")
_FAILED_PAGE_STATES = ("FAILED", "DEAD_LETTER")
# A file file-identity enforcement took out of the booking (another
# customer's file: uc03_p2_file_identity sets identity_enforced_at_utc and
# clears it when the file comes back). Its file and page tasks were closed
# with it (outcome FOREIGN_FILE); the producers below must not raise them
# again while it is out, or every recompute reopens them (pilot 2026-10-31:
# UTK-SU-261019-001, UTK-RM-261019-002, UTK-SA-261020-004).
_NOT_TAKEN_OUT_SQL = "b.identity_enforced_at_utc IS NULL"


def _pages_text(pages: list[int]) -> str:
    if len(pages) == 1:
        return f"page {pages[0]}"
    return "pages " + ", ".join(str(p) for p in pages[:-1]) + f" and {pages[-1]}"


_REASON_WORDS = {"faded": "too faded", "blurred": "blurred", "tooSmall": "too small",
                 "unreadable": "unreadable", "other": "not clear enough"}


def resubmit_page_reason(code: str | None, status_reason: str | None) -> str:
    """Why a failed page is to be resubmitted, in plain words, for the
    file's "Document to resubmit" task. A page the scan-quality check
    rejected says so and why (product owner 2026-10-20: the task must say
    the document was rejected, not leave the PC to find out on the card);
    a page our setup refused says there is no need to re-upload; any other
    page carries the reason its card shows."""
    from audit_core.uc03_p2_daily_report import rejection_reason

    if str(code or "") == SETUP_FAILURE_CODE:
        return SETUP_PAGE_TEXT
    rejected = rejection_reason(code)
    if rejected is not None:
        return (f"Rejected by the scan-quality check: {_REASON_WORDS.get(rejected, 'not clear enough')}. Scan it "
                "again in good light, flat and in focus, and upload it again.")
    return (status_reason or "").strip() or "It could not be read. Upload it again."


# Product owner 2026-10-21: every FAILED page raises a "Document to resubmit"
# task (category key DOCUMENT_RESUBMIT), one per uploaded file, listing its
# failed pages, each with the reason in plain words and a link that opens the
# page from storage (a short-lived link issued when it is opened, never a raw
# bucket address).
RESUBMIT_TASK_TYPE = "DOCUMENT_RESUBMIT"
RESUBMIT_CATEGORY = "DOCUMENT_RESUBMIT"
# Gemini refused our key or model: our setup, not the page (2026-10-21).
# Since 2026-10-22 nothing re-reads such a page at night, so it is failed and
# resubmitted like any other; the text still says whose problem it is.
SETUP_FAILURE_CODE = "DOCUMENT_AI_NOT_CONFIGURED"
SETUP_PAGE_TEXT = "Our setup problem, not a problem with your file. Please upload this page again."
# Why a file failed as a whole under the 30-minute ceiling
# (uc03_p2_worker.fail_unsettled_pages); stored on the upload batch.
FILE_NOT_UPLOADED_IN_TIME_REASON = ("The file did not finish uploading within 30 minutes. "
                                    "Please upload the file again.")
FILE_NOT_SPLIT_IN_TIME_REASON = ("The file was not split into pages within 30 minutes. "
                                 "Please upload the file again.")


def page_open_path(tenant_id: str, journey_id: UUID, queue_id: UUID | str) -> str:
    """The app endpoint that issues a short-lived link to a page's file
    (uc03_p2_api.get_page_file): stored in the resubmit task as filePath,
    since a storage link itself would expire."""
    return f"/p2/v1/tenants/{tenant_id}/journeys/{journey_id}/pages/{queue_id}/file"



def upload_open_path(tenant_id: str, journey_id: UUID, batch_id: UUID | str) -> str:
    """The app endpoint that issues a short-lived link to the file as the PC
    uploaded it (uc03_p2_api.get_upload_file): the Daily Processing report
    carries it as filePath, since a storage link itself would expire."""
    return f"/p2/v1/tenants/{tenant_id}/journeys/{journey_id}/uploads/{batch_id}/file"


# Why the quality task closed by itself. There is no time rule: an upload of
# some other file never answers a refused page (review of #479, 2026-10-21).
# The PC closes the task by hand, with a comment, every time (2026-10-22;
# CLOSE_TASK in uc03_p2_tasks).
_QUALITY_CLOSED_EVIDENCE = {
    "reason": "No page of this file is refused any more: the refused pages were replaced by the same scan, "
              "read, or removed, or the file was deleted.",
}


def _removal_evidence(removal: dict[str, Any]) -> dict[str, Any]:
    """Closing evidence naming a page a person removed from the Journey."""
    pages = [int(p) for p in removal.get("pages") or []]
    where = (_pages_text(pages).capitalize() if pages else "A page") + f" of {removal.get('filename') or 'the file'}"
    who = str(removal.get("removedBy") or "someone") + (f" ({removal['removedRole']})" if removal.get("removedRole") else "")
    return {
        "reason": f"{where} was removed from the journey by {who}: {removal.get('reason') or 'no reason given'}",
        "removedPage": {k: removal.get(k) for k in ("queueId", "batchId", "pages", "removedBy", "removedRole", "reason")},
        "verifiedAt": datetime.now(UTC).isoformat(),
    }


def _sync_quality_task(
    connection: Connection, *, tenant_id: str, journey_id: UUID, batch_id: Any, filename: str,
    quality: list[dict[str, Any]], registry: Registry, evaluation_started_at: datetime | None,
) -> str:
    """One PC task per uploaded file with pages refused by the scan-quality
    check (product owner 2026-10-21: blur, low contrast, too small and every
    other DI_QUALITY_* refusal are document tasks of their own, "Image
    quality"). It names the pages and why, and asks for a re-scan (a retry
    cannot help). It stays open, and blocks the delivery gate, for as long
    as any refused page of the file is still refused -- exactly as the
    file's status task did for those pages before -- and closes itself once
    they are replaced by the same scan, read or removed, or the file is
    deleted. The day-end clean-up never closes it. Another file uploaded on
    the booking never closes it either: nothing says which document a
    refused page was (it was refused before it was classified), so the PC
    closes the task by hand with a comment (2026-10-22). A task closed that
    way is not reopened by this sync (its ``acceptedIssueHash`` is kept).
    Returns what happened to the task."""
    from audit_core.uc03_p2_daily_report import rejection_reason
    from audit_core.uc03_p2_document_task_groups import rejection_words

    by_reason: dict[str, list[int]] = {}
    codes: dict[str, list[str]] = {}
    # Each refused page's unit, so the task can offer "Remove this page".
    page_queues: dict[int, str] = {}
    for page in quality:
        if page.get("queueId"):
            page_queues.setdefault(int(page["page"]), str(page["queueId"]))
        reason = rejection_reason(page.get("code")) or "other"
        number = int(page["page"])
        if number not in by_reason.setdefault(reason, []):
            by_reason[reason].append(number)
        code = str(page.get("code") or "")
        if code not in codes.setdefault(reason, []):
            codes[reason].append(code)
    pages = sorted({p for group in by_reason.values() for p in group})
    why = "; ".join(f"{_pages_text(sorted(group)).capitalize()} {'is' if len(group) == 1 else 'are'} "
                    f"{rejection_words(reason)}" for reason, group in by_reason.items())
    count = len(pages)
    title = f"{filename}: {count} page{'' if count == 1 else 's'} refused for image quality"
    description = (f"Refused by the scan-quality check and not read: {why}. "
                   f"{dayend_removal_notice(count)} If you can read the page, press “is fine — read it” "
                   "here (or upload the same page again): it is read as it is and its scan scores are kept. "
                   f"Otherwise scan {'it' if count == 1 else 'them'} again in good light, flat and in focus, "
                   f"and upload from Upload / Edit Documents. {QUALITY_CLOSE_INSTRUCTION} This task also closes itself once "
                   "the refused pages are processed or removed (the day-end clean-up only takes them off the "
                   "journey; it does not close this task). Delete this booking if nothing on it can be used.")
    _, outcome = raise_or_refresh(
        connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=f"upload-quality:{journey_id}:{batch_id}",
        task_type="PC_PAGE_QUALITY_REJECTED", source_type="DOCUMENT", source_code="DOCUMENT_QUALITY_REJECTED",
        title=title, description=description,
        reference={"generatedBy": "SYSTEM", "sourceType": "DOCUMENT", "sourceCode": "DOCUMENT_QUALITY_REJECTED",
                   "batchId": str(batch_id), "filename": filename, "pageNumbers": pages,
                   "rejections": [{"reason": reason, "pages": sorted(group), "codes": codes[reason]}
                                  for reason, group in by_reason.items()],
                   "pageQueues": [{"page": page, "queueId": queue} for page, queue in sorted(page_queues.items())]},
        severity="HIGH", registry=registry, evaluation_started_at=evaluation_started_at,
    )
    # A task raised before "Close task" existed has not got the
    # action: give it to the ones still open (this task type only).
    connection.execute(
        text(
            """
            UPDATE auditcore.p2_tasks SET allowed_actions=CAST(:actions AS jsonb), updated_at_utc=now()
            WHERE tenant_id=:t AND dedupe_key=:k
              AND task_status NOT IN ('VERIFIED_COMPLETE','CANCELLED','FAILED','DEAD_LETTER')
              AND allowed_actions IS DISTINCT FROM CAST(:actions AS jsonb)
            """
        ),
        {"t": tenant_id, "k": f"upload-quality:{journey_id}:{batch_id}",
         "actions": _json(list(registry.tasks["PC_PAGE_QUALITY_REJECTED"].actions))},
    )
    return outcome


def sync_processing_failure_tasks(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    registry: Registry | None = None,
    evaluation_started_at: datetime | None = None,
    now: datetime | None = None,
    removal: dict[str, Any] | None = None,
) -> dict[str, int]:
    """One task (PC) per uploaded file that is not done, never one per page.

    A file with failed pages (or one that could not be split) raises the
    PC's "Document to resubmit" task (DOCUMENT_RESUBMIT, product owner
    2026-10-21): each failed page, its reason and a link to open it. A page
    that failed only because of our setup (Gemini refused our key or model)
    says so -- no need to re-upload -- and the Team Lead is alerted. A file
    still being worked on an hour after upload gets the Info status task
    (rare now that no file takes more than 30 minutes). Every task refreshes
    as the pages change and closes itself when the file is done or
    removed.

    ``removal`` (a page a person just removed from the Journey: batchId,
    pages, filename, removedBy, removedRole, reason) is named in the closing
    evidence of that file's tasks."""
    registry = registry or get_registry()
    now = now or datetime.now(UTC)
    wanted: set[str] = set()
    tl_wanted: set[str] = set()
    cfg_wanted: set[str] = set()
    quality_wanted: set[str] = set()
    counts: dict[str, int] = {}
    # A page the day-end sweep cleared from the Journey (CANCELLED, PAGE_SWEPT)
    # is still a failed page of its file until it is resubmitted: it keeps the
    # file's "Document to resubmit" task open (product owner 2026-10-22). Its
    # row is read as FAILED here; pages in every other state are as they are.
    batches = connection.execute(
        text(
            f"""
            SELECT b.batch_id, b.original_filename, b.page_count, b.batch_status, b.created_at_utc,
                   b.failure_reason,
                   COUNT(q.queue_id) FILTER (WHERE q.queue_status NOT IN ('CANCELLED','MERGED')) AS total,
                   COUNT(q.queue_id) FILTER (WHERE q.queue_status IN ('READY','SUPPORTING','NEEDS_REVIEW')) AS done,
                   COUNT(q.queue_id) FILTER (WHERE q.queue_status='RETRY_WAIT') AS retrying,
                   COUNT(q.queue_id) FILTER (WHERE q.queue_status NOT IN
                     ('READY','SUPPORTING','NEEDS_REVIEW','CANCELLED','MERGED','RETRY_WAIT','FAILED','DEAD_LETTER'))
                     AS working,
                   -- Since when the pages still waiting have been waiting: a page
                   -- sent again starts its 30 minutes again (2026-10-21), so a
                   -- file is not "not read for more than a day" because an old
                   -- page of it was just sent again (2026-11-01).
                   MIN(q.read_clock_started_at_utc) FILTER (WHERE q.queue_status NOT IN
                     ('READY','SUPPORTING','NEEDS_REVIEW','CANCELLED','MERGED','FAILED','DEAD_LETTER'))
                     AS waiting_since,
                   COALESCE(jsonb_agg(jsonb_build_object(
                       'queueId', q.queue_id,
                       'pages', COALESCE(q.page_numbers, ARRAY[q.page_number]),
                       'reason', q.status_reason,
                       'code', q.last_error,
                       'templateKey', NULLIF(q.template_key, 'supporting_document')) ORDER BY q.page_number)
                     FILTER (WHERE q.queue_status IN ('FAILED','DEAD_LETTER')
                                     AND COALESCE(q.last_error, '') NOT LIKE 'DI_QUALITY_%'), '[]'::jsonb)
                     AS failed_units,
                   -- Pages the scan-quality check refused have their own task
                   -- (#479, PC_PAGE_QUALITY_REJECTED), never the resubmit task.
                   COALESCE(jsonb_agg(jsonb_build_object('page', q.page_number, 'code', q.last_error,
                                                         'queueId', q.queue_id) ORDER BY q.page_number)
                            FILTER (WHERE q.queue_status IN ('FAILED','DEAD_LETTER')
                                      AND q.last_error LIKE 'DI_QUALITY_%'), '[]'::jsonb) AS quality_pages
            FROM auditcore.p2_upload_batches b
            LEFT JOIN (
              SELECT p.tenant_id, p.batch_id, p.queue_id, p.page_number, p.page_numbers, p.status_reason,
                     p.last_error, p.template_key, p.read_clock_started_at_utc,
                     CASE WHEN {swept_pending_sql("p")} THEN 'FAILED' ELSE p.queue_status END AS queue_status
              FROM auditcore.p2_document_queue p
              WHERE p.tenant_id=:t AND p.journey_id=:j
            ) q ON q.tenant_id=b.tenant_id AND q.batch_id=b.batch_id
            WHERE b.tenant_id=:t AND b.journey_id=:j
              AND b.batch_status NOT IN ('CANCELLED','COMPLETED')
              -- Another customer's file taken out of this booking raises no
              -- file or page task here (pilot finding, 2026-10-31).
              AND {_NOT_TAKEN_OUT_SQL}
            GROUP BY b.batch_id, b.original_filename, b.page_count, b.batch_status, b.created_at_utc,
                     b.failure_reason
            ORDER BY b.created_at_utc
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().all()
    for row in batches:
        filename = row["original_filename"]
        total, done = int(row["total"] or 0), int(row["done"] or 0)
        retrying, working = int(row["retrying"] or 0), int(row["working"] or 0)
        failed_units = list(row["failed_units"] or [])
        failed_pages = sorted({int(p) for unit in failed_units for p in (unit.get("pages") or [])})
        quality = [dict(q) for q in (row["quality_pages"] or [])]
        if quality:
            # A page refused for image quality has the file's quality task
            # only (product owner 2026-10-21): one task per page, never two.
            outcome = _sync_quality_task(
                connection, tenant_id=tenant_id, journey_id=journey_id, batch_id=row["batch_id"],
                filename=filename, quality=quality, registry=registry,
                evaluation_started_at=evaluation_started_at,
            )
            quality_wanted.add(f"upload-quality:{journey_id}:{row['batch_id']}")
            counts[outcome] = counts.get(outcome, 0) + 1
        split_failed = row["batch_status"] == "FAILED" and int(row["page_count"] or 0) == 0
        in_progress = retrying + working > 0 or row["batch_status"] in ("AWAITING_UPLOAD", "UPLOADED", "SPLITTING")
        since = max(t for t in (row["created_at_utc"], row["waiting_since"]) if t is not None) \
            if row["created_at_utc"] or row["waiting_since"] else None
        age = (now - since).total_seconds() if since else 0.0
        setup_units = [u for u in failed_units if str(u.get("code") or "") == SETUP_FAILURE_CODE]
        if setup_units:
            cfg_key = f"ai-config-tl:{journey_id}:{row['batch_id']}"
            cfg_wanted.add(cfg_key)
            _, cfg_outcome = raise_or_refresh(
                connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=cfg_key,
                task_type="TL_DOCUMENT_STUCK", source_type="DOCUMENT", source_code=SETUP_FAILURE_CODE,
                title=f"{filename}: the AI service refused our credentials",
                description=(f"The AI service (Gemini) refused Document Intelligence's key or model while reading "
                             f"{filename}. This is a configuration problem on our side, not the PC's: raise it "
                             "with support now. Nothing reads these pages again by itself: once it is fixed the PC "
                             "uploads them again. This task closes itself when the pages are read, uploaded "
                             "again or removed."),
                reference={"generatedBy": "SYSTEM", "sourceType": "DOCUMENT", "sourceCode": SETUP_FAILURE_CODE,
                           "batchId": str(row["batch_id"]), "filename": filename},
                severity="HIGH", registry=registry, evaluation_started_at=evaluation_started_at,
            )
            counts[cfg_outcome] = counts.get(cfg_outcome, 0) + 1
        if split_failed or failed_units:
            key = f"resubmit:{journey_id}:{row['batch_id']}"
            wanted.add(key)
            pages = [
                {"queueId": str(u["queueId"]), "pageNumbers": [int(p) for p in (u.get("pages") or [])],
                 "reason": resubmit_page_reason(u.get("code"), u.get("reason")),
                 "code": u.get("code"),
                 # The type the page was identified as, when it is known:
                 # the task offers "Send again" for such a page and "Set type
                 # and send" for one that was never identified (2026-10-27).
                 "templateKey": u.get("templateKey"),
                 "filePath": page_open_path(tenant_id, journey_id, u["queueId"])}
                for u in failed_units
            ]
            only_setup = bool(pages) and len(setup_units) == len(failed_units) and not split_failed
            if split_failed:
                title = f"{filename}: upload the file again"
                # Not uploaded, or not split into pages, within 30 minutes
                # (fail_unsettled_pages), or the split itself failed.
                why = (row["failure_reason"] or "").strip() or "It could not be split into pages."
                lines = [f"{filename}: {why}" + ("" if "upload the file again" in why.lower()
                                                     else " Upload the file again from Upload / Edit Documents.")]
            elif only_setup:
                title = f"{filename}: {_pages_text(failed_pages)} not read — our setup problem, upload again"
                lines = [(f"{_pages_text(failed_pages).capitalize()}: {SETUP_PAGE_TEXT} Your Team Lead has been "
                          "alerted. This task closes itself once the page is uploaded again.")]
            else:
                n = len(failed_pages)
                title = f"{filename}: {n} page{'' if n == 1 else 's'} to resubmit"
                lines = [f"{_pages_text(p['pageNumbers']).capitalize()}: {p['reason']}" for p in pages]
                lines.append("Upload the failed pages again from Upload / Edit Documents (on their own, or the "
                             "whole file again; each page's link opens it). This task closes itself once the "
                             "pages are read again or uploaded again.")
            _, outcome = raise_or_refresh(
                connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                task_type=RESUBMIT_TASK_TYPE, source_type="DOCUMENT", source_code="DOCUMENT_PROCESSING_FAILED",
                title=title, description=" ".join(lines),
                reference={"generatedBy": "SYSTEM", "sourceType": "DOCUMENT",
                           "sourceCode": "DOCUMENT_PROCESSING_FAILED", "category": RESUBMIT_CATEGORY,
                           "batchId": str(row["batch_id"]), "filename": filename, "pageNumbers": failed_pages,
                           "pages": pages, "setupOnly": only_setup},
                severity="HIGH", registry=registry,
                evaluation_started_at=evaluation_started_at,
            )
            # The pages' type (2026-10-27) is not part of the issue, so a
            # task already open is not refreshed for it: give it the list.
            connection.execute(
                text(
                    """
                    UPDATE auditcore.p2_tasks
                    SET reference=jsonb_set(reference, '{pages}', CAST(:pages AS jsonb)), updated_at_utc=now()
                    WHERE tenant_id=:t AND dedupe_key=:k
                      AND task_status NOT IN ('VERIFIED_COMPLETE','CANCELLED','FAILED','DEAD_LETTER')
                      AND reference->'pages' IS DISTINCT FROM CAST(:pages AS jsonb)
                    """
                ),
                {"t": tenant_id, "k": key, "pages": _json(pages)},
            )
            counts[outcome] = counts.get(outcome, 0) + 1
            continue
        if not (in_progress and age >= _UPLOAD_STATUS_AFTER_SECONDS):
            continue
        parts = [f"{done} of {total} pages read"]
        if working:
            parts.append(f"{working} being identified or read")
        if retrying:
            parts.append(f"{retrying} waiting for an automatic retry")
        if age >= TL_AFTER_SECONDS:
            # Decision 2026-10-01: a file still not read after a day is the
            # Team Lead's to know about, with what the PC has already been told.
            tl_key = f"upload-stuck-tl:{journey_id}:{row['batch_id']}"
            tl_wanted.add(tl_key)
            _, tl_outcome = raise_or_refresh(
                connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=tl_key,
                task_type="TL_DOCUMENT_STUCK", source_type="DOCUMENT", source_code="DOCUMENT_PROCESSING_STUCK",
                title=f"{filename}: not read for more than a day ({done} of {total} pages read)",
                description=(f"{filename} was uploaded more than 24 hours ago and {total - done} of its pages "
                             "are still not read. The PC has the file's own status task. If it stays unread, "
                             "raise it with support. This task closes itself when the file is done."),
                reference={"generatedBy": "SYSTEM", "sourceType": "DOCUMENT",
                           "sourceCode": "DOCUMENT_PROCESSING_STUCK", "batchId": str(row["batch_id"]),
                           "filename": filename,
                           "pages": {"total": total, "read": done, "working": working, "retrying": retrying}},
                severity="HIGH", registry=registry, evaluation_started_at=evaluation_started_at,
            )
            counts[tl_outcome] = counts.get(tl_outcome, 0) + 1
        key = f"upload-status:{journey_id}:{row['batch_id']}"
        wanted.add(key)
        _, outcome = raise_or_refresh(
            connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
            task_type="PC_UPLOAD_STATUS", source_type="DOCUMENT", source_code="DOCUMENT_PROCESSING_SLOW",
            title=f"{filename}: {done} of {total} pages read, still working",
            description=(", ".join(parts) + ". Nothing to do yet. This task updates itself, and closes when the "
                         "file is done or turns into a resubmit task for any page that cannot be read."),
            reference={"generatedBy": "SYSTEM", "sourceType": "DOCUMENT", "sourceCode": "DOCUMENT_PROCESSING_SLOW",
                       "batchId": str(row["batch_id"]), "filename": filename, "pageNumbers": [],
                       "pages": {"total": total, "read": done, "working": working, "retrying": retrying},
                       "retrying": True},
            severity="INFO", registry=registry, evaluation_started_at=evaluation_started_at,
        )
        counts[outcome] = counts.get(outcome, 0) + 1
    quality_batches = {key.rsplit(":", 1)[-1] for key in quality_wanted}
    removal_evidence = _removal_evidence(removal) if removal else None

    def status_evidence(key: str) -> dict[str, Any]:
        batch = key.rsplit(":", 1)[-1]
        if removal_evidence and batch == str(removal["batchId"]):
            return removal_evidence
        if batch in quality_batches:
            # Nothing on the file failed otherwise: what is left was refused
            # for image quality and is on the file's own quality task.
            return {"reason": "The pages still not read were refused for image quality; they are on the file's "
                              "image-quality task."}
        return {"reason": "The file was processed or removed."}

    def removal_or(key: str, reason: str) -> dict[str, Any]:
        if removal_evidence and key.rsplit(":", 1)[-1] == str(removal["batchId"]):
            return removal_evidence
        return {"reason": reason}

    def quality_evidence(key: str) -> dict[str, Any]:
        if removal_evidence and key.rsplit(":", 1)[-1] == str(removal["batchId"]):
            return removal_evidence
        return _QUALITY_CLOSED_EVIDENCE

    closed = 0
    for prefix, keep, evidence in (
        (f"upload-status:{journey_id}:", wanted, status_evidence),
        (f"resubmit:{journey_id}:", wanted,
         lambda k: removal_or(k, "The pages were read again, uploaded again or removed.")),
        (f"upload-stuck-tl:{journey_id}:", tl_wanted, {"reason": "The file was processed or removed."}),
        (f"ai-config-tl:{journey_id}:", cfg_wanted,
         lambda k: removal_or(k, "The pages were read, or are no longer waiting.")),
        (f"upload-quality:{journey_id}:", quality_wanted, quality_evidence),
        # The per-page tasks the file's task replaced close too.
        (f"processing-failed:{journey_id}:", set(), {"reason": "Replaced by the file's own task."}),
    ):
        closed += _resolve_prefix_except(connection, tenant_id=tenant_id, journey_id=journey_id, prefix=prefix,
                                         keep=keep, evidence=evidence)
    closed += sync_dead_work_tasks(connection, tenant_id=tenant_id, journey_id=journey_id, registry=registry)
    if closed:
        counts["VERIFIED"] = counts.get("VERIFIED", 0) + closed
    return counts


LARGE_UPLOAD_TASK_TYPE = "PC_LARGE_UPLOAD_REVIEW"
_LARGE_UPLOAD_PREFIX = "large-upload:"


def sync_large_upload_tasks(
    connection: Connection, *, tenant_id: str, journey_id: UUID, registry: Registry | None = None,
    evaluation_started_at: datetime | None = None, threshold: int | None = None,
) -> dict[str, int]:
    """One Info notice (PC) per uploaded file of more than ``threshold`` pages
    (25 by default; product owner 2026-10-26): please review the file and
    confirm that this many pages are really needed. It never blocks anything:
    the upload is already read, the task sits outside the Documents and
    Manual Verification tabs the delivery gate looks at, and the PC closes it
    with a comment (Close task). A task closed that way is not reopened for
    the same file. It closes itself if the file is cancelled, fails before it
    was split or is deleted. The Daily Processing report highlights the file."""
    registry = registry or get_registry()
    limit = LARGE_UPLOAD_PAGES if threshold is None else threshold
    batches = connection.execute(
        text(
            f"""
            SELECT b.batch_id, b.original_filename, b.page_count
            FROM auditcore.p2_upload_batches b
            WHERE b.tenant_id=:t AND b.journey_id=:j AND b.page_count > :limit
              AND b.batch_status NOT IN ('CANCELLED','FAILED','AWAITING_UPLOAD')
              AND {_NOT_TAKEN_OUT_SQL}
            ORDER BY b.created_at_utc
            """
        ),
        {"t": tenant_id, "j": journey_id, "limit": limit},
    ).mappings().all()
    counts: dict[str, int] = {}
    wanted: set[str] = set()
    for row in batches:
        pages, filename = int(row["page_count"]), row["original_filename"]
        key = f"{_LARGE_UPLOAD_PREFIX}{journey_id}:{row['batch_id']}"
        wanted.add(key)
        _, outcome = raise_or_refresh(
            connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
            task_type=LARGE_UPLOAD_TASK_TYPE, source_type="DOCUMENT", source_code="LARGE_UPLOAD",
            title=f"{filename}: {pages} pages uploaded, please review",
            description=(f"{filename} has {pages} pages, more than {limit}. Please review the file and check "
                         f"that all {pages} pages are really needed on this booking; remove or leave out the "
                         "pages that are not. Nothing is blocked and you can keep uploading. Close this task "
                         "with a comment when you have reviewed it."),
            reference={"generatedBy": "SYSTEM", "sourceType": "DOCUMENT", "sourceCode": "LARGE_UPLOAD",
                       "batchId": str(row["batch_id"]), "filename": filename, "pageCount": pages,
                       "threshold": limit},
            severity="INFO", registry=registry, evaluation_started_at=evaluation_started_at,
        )
        counts[outcome] = counts.get(outcome, 0) + 1
    closed = _resolve_prefix_except(
        connection, tenant_id=tenant_id, journey_id=journey_id, prefix=f"{_LARGE_UPLOAD_PREFIX}{journey_id}:",
        keep=wanted, evidence={"reason": "The file is no longer on the journey, or has no more than "
                                         f"{limit} pages."},
    )
    if closed:
        counts["VERIFIED"] = counts.get("VERIFIED", 0) + closed
    return counts


def sync_dead_work_tasks(
    connection: Connection, *, tenant_id: str, journey_id: UUID, registry: Registry | None = None,
) -> int:
    """Close the tasks a stopped step raised once their condition is gone
    (2026-10-20 re-review, R2), and hand back one a person marked done while
    the condition still holds -- never left waiting in VERIFYING:
    - work-dead:{journey}:{work type} (Team Lead): that step of the journey
      is no longer dead-lettered (Re-sync ran it, or it was asked again);
    - group-failed:{journey}:{batch} (PC): the upload was grouped, removed,
      or uploaded again (a later upload of the same file).
    Returns the number of tasks closed."""
    registry = registry or get_registry()
    tasks = connection.execute(
        text(
            """
            SELECT dedupe_key, task_status, task_type, source_type, source_code, title, description,
                   reference, severity
            FROM auditcore.p2_tasks
            WHERE tenant_id=:t AND journey_id=:j AND task_status = ANY(:open)
              AND (dedupe_key LIKE :dead OR dedupe_key LIKE :group)
            """
        ),
        {"t": tenant_id, "j": journey_id, "open": list(_OPEN), "dead": f"work-dead:{journey_id}:%",
         "group": f"group-failed:{journey_id}:%"},
    ).mappings().all()
    closed = 0
    for task in tasks:
        key = str(task["dedupe_key"])
        kind, _, rest = key.partition(f":{journey_id}:")
        if kind == "work-dead":
            holds = connection.execute(
                text(
                    """
                    SELECT EXISTS (SELECT 1 FROM auditcore.p2_work_queue
                                   WHERE tenant_id=:t AND journey_id=:j AND work_type=:w
                                     AND work_status='DEAD_LETTER')
                    """
                ),
                {"t": tenant_id, "j": journey_id, "w": rest},
            ).scalar_one()
            reason = "The step ran again."
        else:
            holds = connection.execute(
                text(
                    """
                    SELECT EXISTS (
                      SELECT 1 FROM auditcore.p2_upload_batches b
                      WHERE b.tenant_id=:t AND b.batch_id=CAST(:b AS uuid) AND b.grouping_status='FAILED'
                        AND b.batch_status <> 'CANCELLED'
                        AND NOT EXISTS (
                          SELECT 1 FROM auditcore.p2_upload_batches later
                          WHERE later.tenant_id=b.tenant_id AND later.journey_id=b.journey_id
                            AND later.original_filename=b.original_filename
                            AND later.created_at_utc > b.created_at_utc
                            AND later.batch_status <> 'CANCELLED'))
                    """
                ),
                {"t": tenant_id, "b": rest},
            ).scalar_one()
            reason = "The upload was grouped, removed or uploaded again."
        if not holds:
            resolve_if_open(connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                            evidence={"reason": reason})
            closed += 1
        elif task["task_status"] == "VERIFYING":
            # Marked done while the step is still stopped: back to the assignee.
            raise_or_refresh(
                connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                task_type=str(task["task_type"]), source_type=str(task["source_type"]),
                source_code=str(task["source_code"]), title=str(task["title"]),
                description=str(task["description"]),
                reference={k: v for k, v in dict(task["reference"] or {}).items() if k != "issueHash"},
                severity=str(task["severity"]), registry=registry, evaluation_started_at=datetime.now(UTC),
            )
    return closed


def sync_unclassified_page_tasks(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    registry: Registry | None = None,
    evaluation_started_at: datetime | None = None,
) -> dict[str, int]:
    """One High task (PC) per page Document Intelligence could not classify.
    The page is kept as supporting evidence, but nobody has said what it is:
    the PC sets its type on the Upload / Edit Documents card (it is then
    read as that document), or marks it Others (kept for the record, never
    read). Either closes the task; so does removing the page."""
    registry = registry or get_registry()
    wanted: set[str] = set()
    counts: dict[str, int] = {}
    rows = connection.execute(
        text(
            f"""
            SELECT q.queue_id, b.batch_id, b.original_filename, q.page_numbers, q.page_number
            FROM auditcore.p2_document_queue q
            JOIN auditcore.p2_upload_batches b ON b.tenant_id=q.tenant_id AND b.batch_id=q.batch_id
            WHERE q.tenant_id=:t AND q.journey_id=:j AND q.queue_status='SUPPORTING'
              AND COALESCE(q.template_key, 'supporting_document') = 'supporting_document'
              AND q.type_overridden_by_actor_id IS NULL
              AND {_NOT_TAKEN_OUT_SQL}
            ORDER BY b.created_at_utc, q.page_number
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().all()
    for row in rows:
        key = f"unclassified:{journey_id}:{row['queue_id']}"
        wanted.add(key)
        pages = list(row["page_numbers"] or [row["page_number"]])
        where = f"Page {pages[0]}" if len(pages) == 1 else f"Pages {'-'.join(str(p) for p in pages)}"
        _, outcome = raise_or_refresh(
            connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
            task_type="PC_VERIFY_UNRECOGNIZED_DOCUMENT", source_type="DOCUMENT",
            source_code="DOCUMENT_UNCLASSIFIED",
            title=f"Not understood: {where.lower()} of {row['original_filename']}",
            # Product owner 12 Nov 2026: "system doesn't understand the document. Pls recheck
            # and if required submit again".
            description=(f"The system did not understand {where.lower()} of {row['original_filename']}. "
                         "It is kept in Photos and other documents (Extras) and is not read. If it needs to "
                         "be read, check with your TL and upload it again."),
            reference={"generatedBy": "SYSTEM", "sourceType": "DOCUMENT", "sourceCode": "DOCUMENT_UNCLASSIFIED",
                       "batchId": str(row["batch_id"]), "queueId": str(row["queue_id"]),
                       "filename": row["original_filename"], "pageNumbers": pages},
            severity="HIGH", registry=registry, evaluation_started_at=evaluation_started_at,
        )
        counts[outcome] = counts.get(outcome, 0) + 1
    closed = _resolve_prefix_except(
        connection, tenant_id=tenant_id, journey_id=journey_id, prefix=f"unclassified:{journey_id}:",
        keep=wanted, evidence={"reason": "The document type was set, the page was kept as Others, or it was removed."},
    )
    if closed:
        counts["VERIFIED"] = counts.get("VERIFIED", 0) + closed
    return counts


def sync_booking_date_task(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    registry: Registry | None = None,
    evaluation_started_at: datetime | None = None,
) -> dict[str, int]:
    """One Medium task (PC) while the booking form on file carries no
    booking date: the deal is priced on that date, and it is never guessed
    (decision 2026-09-30). The task opens the booking form on its booking
    date field and closes itself once a date is in. A date that was read
    but cannot be right (before the floor, unreadable) is the field review
    task's business, not this one's."""
    from audit_core.uc03_p2_dates import booking_form_date, unusable_pricing_date_reason

    registry = registry or get_registry()
    key = f"booking-date:{journey_id}"
    form = booking_form_date(connection, tenant_id=tenant_id, journey_id=journey_id)
    counts: dict[str, int] = {}
    # A date that is present but cannot price a deal gets the same task as a
    # date that is missing (2026-10-24). Before this it only fired on an empty
    # value, so a booking date misread as 2024 left the resolver with nothing
    # to price on and nobody asked to fix it: 30 Journeys on Mahindra Orissa
    # stuck with no price and no task. Anything not available raises a task.
    unusable = (unusable_pricing_date_reason(form["raw"]) if form is not None else None)
    if form is not None and unusable is not None:
        name = "Booking Form" if form["documentType"] == "booking_form" else "Booking Docket"
        missing = form["raw"] in (None, "")
        _, outcome = raise_or_refresh(
            connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
            task_type="PC_BOOKING_DATE_MISSING", source_type="DOCUMENT_FIELD", source_code="BOOKING_DATE_MISSING",
            title=(f"Enter the booking date on the {name}" if missing
                   else f"Correct the booking date on the {name}"),
            description=(f"The {name} was read, but {unusable}. The deal is priced on the booking date, so "
                         "nothing is priced until it is right -- no standard price, no SKU check, no "
                         f"commercial finding. Open the document, {'enter' if missing else 'correct'} the "
                         "booking date printed on it and save. This task closes itself once the date is in."),
            reference={"generatedBy": "SYSTEM", "sourceType": "DOCUMENT_FIELD", "sourceCode": "BOOKING_DATE_MISSING",
                       "documentId": form["documentId"], "documentIds": [form["documentId"]],
                       "templateKey": form["documentType"], "fieldKey": "booking_date",
                       "fieldKeys": ["booking_date"], "readAs": form["raw"], "reason": unusable},
            severity="CRITICAL", registry=registry, evaluation_started_at=evaluation_started_at,
        )
        counts[outcome] = counts.get(outcome, 0) + 1
    elif resolve_if_open(connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                         evidence={"bookingDate": (form or {}).get("raw"),
                                   "verifiedAt": datetime.now(UTC).isoformat()}):
        counts["VERIFIED"] = 1
    return counts


# Required documents that are asked for by a task as well as shown on the
# checklist. Product owner 2026-11-11: "NDC or cost sheet should be uploaded
# and there should be a task but it should be combined with all the pending
# docs" -- the Deal is read from the dealer's statement and waits until it is
# on file ("NDC has to come and there is no escape route for it"), yet a
# delivery without one had no task at all: 179 delivered deals had no vehicle
# price from an NDC or cost sheet. Its task is a missing-document task like
# the others, in the same Missing documents group and report.
# Mandatory at every delivery (product owner 2026-11-15): asked for with no
# condition once delivery has started. The NDC / cost sheet since 2026-11-11.
ALWAYS_ASKED_REQUIREMENTS = frozenset({"DEALER_STATEMENT", "VEHICLE_INVOICE", "insurance_cover", "GATE_PASS",
                                       "rto_challan"})
# The NDC / cost sheet can never be claimed "not required" (2026-11-11).
NEVER_WAIVED_AS_NOT_REQUIRED = frozenset({"DEALER_STATEMENT"})


def sync_document_missing_tasks(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    registry: Registry | None = None,
    evaluation_started_at: datetime | None = None,
) -> dict[str, int]:
    """ONE Document Missing task (PC) per journey listing every document that
    evidence made mandatory and that is not in yet -- e.g. a corporate
    discount on the booking form or invoice asks for the Corporate ID. The
    task closes itself when the document is read, or when the evidence no
    longer applies.

    A template may set ``raises_missing_task: false`` to stay on the stage
    checklist as expected without ever becoming a task -- for a document the
    dealership may legitimately not have raised, whose absence is not itself
    a finding.

    A Delivery document is asked for only once delivery has started (2026-10-28):
    the booking docket says RSA / EW / accessories were sold, or that the dealer
    registers the car, long before any of those invoices or the RTO challan can
    exist. 229 such tasks sat open on 103 Journeys still at booking, and PCs
    could only comment "it is in booking stage" on them. Until delivery starts
    an open one closes; it comes back with the first delivery document."""
    from audit_core.uc03_p2_stage import (
        condition_reasons,
        delivery_has_started,
        requirement_items,
    )

    registry = registry or get_registry()
    reasons = condition_reasons(connection, tenant_id=tenant_id, journey_id=journey_id)
    counts: dict[str, int] = {}
    stages = ("BOOKING", "DELIVERY") if delivery_has_started(
        connection, tenant_id=tenant_id, journey_id=journey_id) else ("BOOKING",)
    # ONE task for every document still missing (product owner 2026-11-15:
    # "missing docs should be one task not one for each"); a document a person
    # answered for (p2_document_waivers) is not asked again, a "not required"
    # claim waits with the Reviewer, a rejected one is asked again with why.
    missing: list[dict[str, Any]] = []
    for stage in stages:
        for item in requirement_items(connection, registry, tenant_id=tenant_id, journey_id=journey_id,
                                      stage=stage, reasons=reasons):
            always = item["key"] in ALWAYS_ASKED_REQUIREMENTS and item["requirement"] == "REQUIRED"
            if (item["requirement"] != "CONDITIONAL" and not always) or not item["required"] or item["received"]:
                continue
            if not always and not item.get("raisesMissingTask", True):
                continue
            waiver = item.get("waiver") or {}
            if waiver.get("status") == "CLAIMED":
                continue
            conditions = ", ".join(CONDITION_TEXT.get(c, c) for c in item["conditions"])
            why = ("Mandatory for every delivery." if always else
                   f"{item['reason']} Mandatory for this {'booking' if stage == 'BOOKING' else 'delivery'} "
                   f"({conditions}).")
            if waiver.get("status") == "REJECTED":
                why += f" The Reviewer did not accept \"not required\": {waiver.get('decision_reason') or ''}".rstrip()
            missing.append({"key": item["key"], "label": item["label"], "reason": why, "stage": stage,
                            "templates": item["templates"], "conditions": item["conditions"],
                            "notRequiredAllowed": item["key"] not in NEVER_WAIVED_AS_NOT_REQUIRED})
    key = f"document-missing:{journey_id}"
    if missing:
        labels = [m["label"] for m in missing]
        title = (f"Upload the {labels[0]}" if len(labels) == 1
                 else f"Upload {len(labels)} missing documents: {', '.join(labels)}")
        description = (" ".join(f"{m['label']}: {m['reason']}" for m in missing)
                       + " Upload them; each comes off this task once it is read. A document that cannot come can "
                         "be answered for on its own line.")
        _, outcome = raise_or_refresh(
            connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
            task_type="DOCUMENT_MISSING", source_type="DOCUMENT", source_code="DOCUMENT_MISSING",
            title=title, description=description,
            reference={"generatedBy": "SYSTEM", "sourceType": "DOCUMENT", "sourceCode": "DOCUMENT_MISSING",
                       "items": missing, "requirementKeys": [m["key"] for m in missing],
                       # In the issue hash: a document added to the list reopens the task.
                       "fields": sorted(m["key"] for m in missing)},
            severity="HIGH", registry=registry, evaluation_started_at=evaluation_started_at,
        )
        counts[outcome] = counts.get(outcome, 0) + 1
    else:
        if resolve_if_open(connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                           evidence={"documentReceivedOrNotRequired": True,
                                     "verifiedAt": datetime.now(UTC).isoformat()}):
            counts["VERIFIED"] = counts.get("VERIFIED", 0) + 1
    # The per-document tasks of before 2026-11-15 close: the one task carries them.
    closed = _resolve_prefix_except(
        connection, tenant_id=tenant_id, journey_id=journey_id, prefix=f"document-missing:{journey_id}:",
        keep=set(), evidence={"documentReceivedOrNotRequired": True, "mergedInto": key,
                              "verifiedAt": datetime.now(UTC).isoformat()},
    )
    closed += _close_answered_but_not_required(
        connection, tenant_id=tenant_id, journey_id=journey_id, prefix=f"document-missing:{journey_id}:",
        keep=wanted, evidence={**deferred, "verifiedAt": datetime.now(UTC).isoformat()},
    )
    if closed:
        counts["VERIFIED"] = counts.get("VERIFIED", 0) + closed
    return counts


def _close_answered_but_not_required(connection: Connection, *, tenant_id: str, journey_id: UUID, prefix: str,
                                     keep: set[str], evidence: dict[str, Any]) -> int:
    """A document task the PC already answered, waiting for the requester to review that
    answer, whose document is no longer required: closed, and its review with it -- there
    is nothing left to review (2026-11-12: 24 "Upload the Purchase Order" tasks stayed open
    this way after the Purchase Order was made optional)."""
    rows = connection.execute(
        text(
            """
            SELECT task_id, dedupe_key FROM auditcore.p2_tasks
            WHERE tenant_id=:t AND journey_id=:j AND dedupe_key LIKE :prefix
              AND task_status = 'AWAITING_REQUESTER_REVIEW'
            """
        ),
        {"t": tenant_id, "j": journey_id, "prefix": f"{prefix}%"},
    ).mappings().all()
    closed = 0
    for row in rows:
        if row["dedupe_key"] in keep:
            continue
        task_id = UUID(str(row["task_id"]))
        details = {**evidence, "closedBecause": "The document is no longer required."}
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_tasks
                SET task_status='VERIFIED_COMPLETE', verified_at_utc=now(),
                    completion_result=COALESCE(completion_result, '{}'::jsonb) || CAST(:result AS jsonb),
                    updated_at_utc=now()
                WHERE tenant_id=:t AND task_id=:id
                """
            ),
            {"t": tenant_id, "id": task_id, "result": _json({"machineVerification": "PASS", **details})},
        )
        record_task_event(connection, tenant_id=tenant_id, journey_id=journey_id, task_id=task_id,
                          event_type="MACHINE_VERIFICATION_PASS", actor_id="SYSTEM", actor_role_code="SYSTEM",
                          details=details)
        reviews = connection.execute(
            text(
                """
                UPDATE auditcore.p2_tasks
                SET task_status='CANCELLED',
                    completion_result=COALESCE(completion_result, '{}'::jsonb) || CAST(:result AS jsonb),
                    updated_at_utc=now()
                WHERE tenant_id=:t AND parent_task_id=:id AND task_type='REQUESTER_CONFIRMATION'
                  AND task_status NOT IN ('VERIFIED_COMPLETE', 'CANCELLED')
                RETURNING task_id
                """
            ),
            {"t": tenant_id, "id": task_id, "result": _json(details)},
        ).scalars().all()
        for review_id in reviews:
            record_task_event(connection, tenant_id=tenant_id, journey_id=journey_id, task_id=UUID(str(review_id)),
                              event_type="CANCELLED", actor_id="SYSTEM", actor_role_code="SYSTEM", details=details)
        closed += 1
    return closed


BOOKING_FORM_MISSING_CODE = "BOOKING_FORM_MISSING"
# Tasks that already ask the PC for a file of the booking: while one is open,
# the booking form is not asked for a second time (one ask at a time).
_FILE_ASKS = ("DOCUMENT_RESUBMIT", "PC_PAGE_QUALITY_REJECTED", "PC_VERIFY_UNRECOGNIZED_DOCUMENT",
              "DOCUMENT_REMEDIATION", "TL_DOCUMENT_STUCK", "PC_UPLOAD_STATUS")
_BOOKING_FORM_TYPES = ("booking_docket", "booking_form")
_BOOKING_FORM_GRACE = timedelta(hours=1)


def sync_booking_form_missing_task(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    registry: Registry | None = None,
    evaluation_started_at: datetime | None = None,
    now: datetime | None = None,
) -> str:
    """One PC task while the booking has no booking form on file and nothing
    else asks for it (product owner 2026-11-02).

    The booking form is a required document, so it only ever showed on the
    stage checklist: a booking whose form was never read -- nothing uploaded,
    or its page refused for scan quality and that task closed with "uploaded
    document" while the new photo was refused too -- had no task at all
    (27 live bookings on 2 Nov, 15 of them at Keonjhar). Without the form the
    deal is not priced and the vehicle and booking date are never set.

    Raised once the booking is an hour old, no upload of it is still being
    read, and no other document task of the booking already asks the PC for a
    file (a resubmit, a refused page, an unrecognised page...). Not raised on a
    cancelled, duplicate or closed-without-delivery booking. Closes itself
    once a booking form is read. Returns what happened to the task."""
    registry = registry or get_registry()
    now = now or datetime.now(UTC)
    key = f"booking-form-missing:{journey_id}"
    row = connection.execute(
        text(
            """
            SELECT j.created_at_utc,
                   j.review_completed_at_utc IS NULL AND NOT EXISTS (
                     SELECT 1 FROM auditcore.journey_stage_states s
                     WHERE s.tenant_id=j.tenant_id AND s.journey_id=j.journey_id AND s.stage_code='BOOKING'
                       AND (s.business_status IN ('BOOKING_CANCELLED','DUPLICATE_BOOKING')
                            OR s.closure_disposition='NO_DELIVERY')) AS open_booking,
                   EXISTS (SELECT 1 FROM auditcore.evidence e
                           WHERE e.tenant_id=j.tenant_id AND e.journey_id=j.journey_id
                             AND e.association_status='ACTIVE' AND e.document_type_key = ANY(:types)) AS has_form,
                   EXISTS (SELECT 1 FROM auditcore.p2_upload_batches b
                           WHERE b.tenant_id=j.tenant_id AND b.journey_id=j.journey_id
                             AND b.batch_status IN ('AWAITING_UPLOAD','UPLOADED','SPLITTING','PROCESSING')) AS reading,
                   EXISTS (SELECT 1 FROM auditcore.p2_tasks t
                           WHERE t.tenant_id=j.tenant_id AND t.journey_id=j.journey_id
                             AND t.task_type = ANY(:asks) AND t.task_status = ANY(:open)) AS asked
            FROM auditcore.journeys j
            WHERE j.tenant_id=:t AND j.journey_id=:j
            """
        ),
        {"t": tenant_id, "j": journey_id, "types": list(_BOOKING_FORM_TYPES), "asks": list(_FILE_ASKS),
         "open": list(_OPEN)},
    ).mappings().one_or_none()
    if row is None:
        return "UNCHANGED"
    if row["has_form"] or not row["open_booking"]:
        closed = resolve_if_open(
            connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
            evidence={"reason": "A booking form is on file" if row["has_form"]
                      else "The booking is cancelled, a duplicate or closed without delivery",
                      "verifiedAt": now.isoformat()},
        )
        return "VERIFIED" if closed else "UNCHANGED"
    if row["reading"] or row["asked"] or (row["created_at_utc"] and now - row["created_at_utc"] < _BOOKING_FORM_GRACE):
        # Something is being read, or the PC is already asked for a file: an
        # open task stays as it is (it closes once the form is read).
        return "UNCHANGED"
    _, outcome = raise_or_refresh(
        connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
        task_type="DOCUMENT_MISSING", source_type="DOCUMENT", source_code=BOOKING_FORM_MISSING_CODE,
        title="Upload the Booking Docket",
        description=("No booking form has been read on this booking. Without it the deal is not priced, and "
                     "the vehicle (SKU) and the booking date cannot be set. Upload a clear, flat scan of the "
                     "booking form from Upload / Edit Documents. This task closes itself once it is read."),
        reference={"generatedBy": "SYSTEM", "sourceType": "DOCUMENT", "sourceCode": BOOKING_FORM_MISSING_CODE,
                   "requirementKey": "booking_docket", "templateKeys": ["booking_docket"], "stage": "BOOKING"},
        severity="HIGH", registry=registry, evaluation_started_at=evaluation_started_at,
    )
    return outcome


def _adopt_member_tasks(connection: Connection, *, tenant_id: str, journey_id: UUID, key: str,
                        templates: list[str]) -> None:
    """When templates are grouped into one requirement after their own tasks
    were raised (2026-10-31: the Accessory Invoice (DMS) and (Tally) are one
    "Accessory Invoice"), the first open member task becomes the group's task
    -- its comments and history stay -- and any other open one is cancelled as
    merged, rather than closed as if the document had arrived."""
    taken = connection.execute(
        text("SELECT EXISTS (SELECT 1 FROM auditcore.p2_tasks WHERE tenant_id=:t AND dedupe_key=:k)"),
        {"t": tenant_id, "k": key},
    ).scalar_one()
    members = connection.execute(
        text(
            """
            SELECT task_id, dedupe_key FROM auditcore.p2_tasks
            WHERE tenant_id=:t AND journey_id=:j AND dedupe_key = ANY(:keys) AND task_status = ANY(:open)
            ORDER BY array_position(CAST(:keys AS text[]), CAST(dedupe_key AS text)), task_id
            """
        ),
        {"t": tenant_id, "j": journey_id, "open": list(_OPEN),
         "keys": [f"document-missing:{journey_id}:{t}" for t in templates]},
    ).mappings().all()
    for index, task in enumerate(members):
        if index == 0 and not taken:
            connection.execute(
                text("UPDATE auditcore.p2_tasks SET dedupe_key=:k, updated_at_utc=now() "
                     "WHERE tenant_id=:t AND task_id=:id"),
                {"t": tenant_id, "id": task["task_id"], "k": key},
            )
            record_task_event(connection, tenant_id=tenant_id, journey_id=journey_id, task_id=task["task_id"],
                              event_type="REQUIREMENT_GROUPED", actor_id="SYSTEM", actor_role_code="SYSTEM",
                              comment="This task now asks for the grouped requirement.",
                              details={"previousDedupeKey": task["dedupe_key"], "dedupeKey": key})
            continue
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_tasks
                SET task_status='CANCELLED', updated_at_utc=now(),
                    completion_result = COALESCE(completion_result, '{}'::jsonb)
                        || jsonb_build_object('outcome', 'MERGED', 'mergedInto', CAST(:k AS text))
                WHERE tenant_id=:t AND task_id=:id
                """
            ),
            {"t": tenant_id, "id": task["task_id"], "k": key},
        )
        record_task_event(connection, tenant_id=tenant_id, journey_id=journey_id, task_id=task["task_id"],
                          event_type="CANCELLED", actor_id="SYSTEM", actor_role_code="SYSTEM",
                          comment="Merged into one requirement.", details={"mergedInto": key})


def _named_documents(connection: Connection, *, tenant_id: str, journey_id: UUID,
                     pairs: tuple[str, ...]) -> list[dict[str, Any]]:
    """Every ACTIVE document whose ``<di type>.<field>`` is one of ``pairs``,
    with the name it carries (as corrected by the PC, if it was)."""
    from audit_core.uc03_p2_stage import _LEGACY_TYPE_ALIASES

    wanted: dict[str, str] = {}
    for pair in pairs:
        di_type, _, field_key = pair.partition(".")
        wanted[pair] = pair
        for alias in _LEGACY_TYPE_ALIASES.get(di_type, ()):
            wanted[f"{alias}.{field_key}"] = pair
    if not wanted:
        return []
    rows = connection.execute(
        text(
            """
            SELECT e.di_document_id, e.document_type_key, e.process_area, e.linked_at_utc,
                   f.field_key, f.effective_value,
                   (f.is_modified OR f.reviewed_by_actor_id IS NOT NULL) AS confirmed,
                   greatest(f.modified_at_utc, f.reviewed_at_utc) AS confirmed_at
            FROM auditcore.evidence e
            JOIN auditcore.journey_document_extracted_fields f
              ON f.tenant_id=e.tenant_id AND f.journey_id=e.journey_id AND f.di_document_id=e.di_document_id
            WHERE e.tenant_id=:t AND e.journey_id=:j AND e.association_status='ACTIVE'
              AND (e.document_type_key || '.' || f.field_key) = ANY(:pairs)
              AND f.effective_value IS NOT NULL
              AND f.effective_value <> 'null'::jsonb AND f.effective_value <> '""'::jsonb
            ORDER BY e.linked_at_utc ASC, e.di_document_id ASC
            """
        ),
        {"t": tenant_id, "j": journey_id, "pairs": list(wanted)},
    ).mappings().all()
    return [
        {
            "documentId": str(row["di_document_id"]), "diType": str(row["document_type_key"]),
            "stage": str(row["process_area"] or "").upper() or None, "fieldKey": str(row["field_key"]),
            "pair": wanted[f"{row['document_type_key']}.{row['field_key']}"], "name": row["effective_value"],
            "confirmed": bool(row["confirmed"]), "confirmedAt": row["confirmed_at"],
        }
        for row in rows
        if isinstance(row["effective_value"], str) and row["effective_value"].strip()
    ]


def _gst_trade_names(connection: Connection, *, tenant_id: str, journey_id: UUID, document_id: str | None) -> list[str]:
    """The names the GST certificate prints: its trade name, if any, and its
    legal name. A sole proprietor's customer is named by the trade name
    (2026-11-25, uc03_p2_customer.proprietor_trade_name); the legal name, the
    owner's own, is still the customer's name on their documents."""
    if not document_id:
        return []
    return [str(v) for v in connection.execute(
        text(
            """
            SELECT DISTINCT f.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields f
            WHERE f.tenant_id=:t AND f.journey_id=:j AND f.di_document_id=CAST(:d AS uuid)
              AND f.field_key IN ('organisation_trade_name', 'trade_name', 'organisation_legal_name', 'legal_name')
              AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
            """
        ),
        {"t": tenant_id, "j": journey_id, "d": document_id},
    ).scalars().all() if v and str(v).strip()]


def _gst_certificate_people(connection: Connection, *, tenant_id: str, journey_id: UUID,
                            document_id: str | None) -> tuple[list[str], list[str]]:
    """(the PAN inside the certificate's GSTIN, the people it names as its
    authorised signatories)."""
    from audit_core.uc03_p2_file_identity import gstin_pan

    if not document_id:
        return [], []
    rows = connection.execute(
        text(
            """
            SELECT f.field_key, f.effective_value FROM auditcore.journey_document_extracted_fields f
            WHERE f.tenant_id=:t AND f.journey_id=:j AND f.di_document_id=CAST(:d AS uuid)
              AND f.field_key IN ('gstin', 'gst_authorised_signatory_names', 'authorised_signatory_names')
              AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
            """
        ),
        {"t": tenant_id, "j": journey_id, "d": document_id},
    ).mappings().all()
    pans, people = [], []
    for row in rows:
        values = row["effective_value"] if isinstance(row["effective_value"], list) else [row["effective_value"]]
        for value in values:
            if not isinstance(value, str) or not value.strip():
                continue
            if row["field_key"] == "gstin":
                pan = gstin_pan(value)
                if pan:
                    pans.append(pan)
            else:
                people.append(value)
    return pans, people


def _kyc_pans(connection: Connection, *, tenant_id: str, journey_id: UUID, document_ids: list[str]) -> dict[str, str]:
    """The PAN each KYC document carries (a PAN card's number, a Customer
    KYC's id number when it is a PAN)."""
    from audit_core.uc03_p2_file_identity import normalise_aadhaar, normalise_pan

    if not document_ids:
        return {}
    out: dict[str, str] = {}
    for row in connection.execute(
        text(
            """
            SELECT f.di_document_id, f.effective_value #>> '{}' AS value FROM auditcore.journey_document_extracted_fields f
            WHERE f.tenant_id=:t AND f.journey_id=:j AND f.di_document_id = ANY(CAST(:d AS uuid[]))
              AND f.field_key IN ('pan_number', 'id_number')
              AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
            """
        ),
        {"t": tenant_id, "j": journey_id, "d": document_ids},
    ).mappings().all():
        pan = None if normalise_aadhaar(row["value"]) else normalise_pan(row["value"])
        if pan:
            out.setdefault(str(row["di_document_id"]), pan)
    return out


GST_PROPRIETOR_STRICT_VARIABLE = "P2_GST_PROPRIETOR_STRICT"


def gst_proprietor_strict() -> bool:
    """Whether, under a GST certificate, a KYC must be proven the proprietor's
    or signatory's (its PAN in the GSTIN, its name on the certificate). Off by
    default (2026-10-31 review): the certificate's names are mostly not read."""
    return os.environ.get(GST_PROPRIETOR_STRICT_VARIABLE, "").strip().lower() in {"1", "true", "yes", "on"}


# A customer-name mismatch is the PC's, once per Journey (product owner
# 2026-10-29: the TL routing reverted, "raises one PC task").
CUSTOMER_NAME_TASK_TYPE = "DOCUMENT_MISSING"


def _verified_by_a_person(connection: Connection, *, tenant_id: str, journey_id: UUID) -> bool:
    who = connection.execute(
        text("SELECT c.legal_name_verified_by_actor_id FROM auditcore.journeys j JOIN auditcore.customers c "
             "ON c.tenant_id=j.tenant_id AND c.customer_id=j.customer_id WHERE j.tenant_id=:t AND j.journey_id=:j"),
        {"t": tenant_id, "j": journey_id},
    ).scalar_one_or_none()
    text_ = str(who or "").lower()
    return bool(text_) and "system" not in text_ and "worker" not in text_


def _reference_kyc(connection: Connection, *, tenant_id: str, journey_id: UUID,
                   references: list[dict[str, Any]], rules: Any) -> dict[str, Any] | None:
    """The KYC document whose name is the customer's (product owner
    2026-11-14: compare with a fixed reference, never let one misread decide).

    1. A KYC whose name a person corrected or confirmed -- the latest such.
    2. Else the KYC most of the booking's documents agree with; a tie keeps the
       first KYC read (the 29 Oct rule: a later PAN does not switch the
       reference). One misread KYC no longer puts every correct document of
       the booking on a "Customer name differs" task when another KYC and the
       documents agree."""
    if not references:
        return None
    confirmed = [doc for doc in references if doc.get("confirmed")]
    if confirmed:
        return max(confirmed, key=lambda doc: doc.get("confirmedAt") or datetime.min.replace(tzinfo=UTC))
    readable = [doc for doc in references if not is_masked(doc["name"])]
    if len(readable) < 2:
        return references[0]
    others = _named_documents(connection, tenant_id=tenant_id, journey_id=journey_id,
                              pairs=rules.customer_name_checked)

    def support(candidate: dict[str, Any]) -> int:
        return sum(same_person(doc["name"], candidate["name"])
                   for doc in [*others, *references] if doc["documentId"] != candidate["documentId"])

    first = readable[0]
    best = max(readable, key=support)
    return best if support(best) > support(first) else references[0]


def customer_name_check(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    registry: Registry | None = None,
) -> dict[str, Any] | None:
    """The customer-name rule, as data: whom the KYC names (``kyc``, with its
    template), the GST names when a GST certificate names the customer, and
    the documents in another customer's name (``mismatched``). None while no
    KYC names the customer yet.

    The one place the rule is decided (2026-11-01): the PC's "Customer name
    differs" task below, and the old name check's hold on a document's values
    (uc03_customer_identity_consistency), both follow it."""
    registry = registry or get_registry()
    rules = registry.extraction_rules
    # -- the customer, as the KYC names them (see the reference rule below).
    # Every other document naming the customer, a second KYC document
    # included, must be the same person.
    references = _named_documents(connection, tenant_id=tenant_id, journey_id=journey_id,
                                  pairs=rules.customer_name_reference)
    verified = connection.execute(
        text(
            """
            SELECT c.legal_name, e.di_document_id, e.document_type_key, e.process_area
            FROM auditcore.journeys j
            JOIN auditcore.customers c ON c.tenant_id=j.tenant_id AND c.customer_id=j.customer_id
            LEFT JOIN auditcore.evidence e
              ON e.tenant_id=c.tenant_id AND e.evidence_id=c.legal_name_source_evidence_id
            WHERE j.tenant_id=:t AND j.journey_id=:j AND c.legal_name_status='VERIFIED'
              AND c.legal_name IS NOT NULL AND btrim(c.legal_name) <> ''
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().first()
    # A stable reference (product owner 2026-10-29, calibration): a name a
    # person verified; else the GST certificate's, when the customer record is
    # named from one (2026-10-27); else the FIRST KYC document read. A later
    # PAN no longer switches the reference -- the name the system settles for
    # the customer record changes as documents arrive, and every switch
    # re-flagged documents already checked.
    if verified is not None and str(verified["document_type_key"] or "") != "gst_certificate" \
            and not _verified_by_a_person(connection, tenant_id=tenant_id, journey_id=journey_id):
        verified = None
    if verified is None:
        kyc = _reference_kyc(connection, tenant_id=tenant_id, journey_id=journey_id,
                             references=references, rules=rules)
    else:
        kyc = {
            "name": verified["legal_name"],
            "documentId": str(verified["di_document_id"]) if verified["di_document_id"] else None,
            "diType": str(verified["document_type_key"] or "pan_card"),
            "stage": str(verified["process_area"] or "BOOKING").upper(),
        }
    if kyc is None:
        return None
    kyc_template = registry.template_for_di_type(kyc["diType"], stage=kyc["stage"])
    checked = _named_documents(connection, tenant_id=tenant_id, journey_id=journey_id,
                               pairs=rules.customer_name_checked)
    checked += [doc for doc in references if doc["documentId"] != kyc["documentId"]]
    # The customer named by a GST certificate (product owner 2026-10-27):
    # a document may carry the GSTIN's legal or trade name, or the name of
    # the person whose KYC is on file (the proprietor / signatory). The
    # KYC documents are that person's own, so they only have to agree
    # with each other, not with a firm's name.
    gst_names: list[str] = []
    proven: set[str] = set()
    strict = False
    person: dict[str, Any] | None = None
    if kyc["diType"] == "gst_certificate":
        gst_names = [str(kyc["name"]), *_gst_trade_names(connection, tenant_id=tenant_id,
                                                         journey_id=journey_id, document_id=kyc["documentId"])]
        strict = gst_proprietor_strict()
        if not strict:
            by_pair = {doc["pair"]: doc for doc in reversed(references)}
            person = next((by_pair[pair] for pair in rules.customer_name_reference if pair in by_pair), None)
        else:
            # Whose KYC is the proprietor's / signatory's (2026-10-31): without
            # it ANY person's PAN or Aadhaar passes under a GST certificate, so
            # on ADI-RD-261022-022 another customer's KYC (Tapan Kumar Patra,
            # his file dropped into Azizur Rehaman's booking) passed as the
            # proprietor of Azizur's firm and the task closed itself. With
            # P2_GST_PROPRIETOR_STRICT a KYC is the customer's only when its PAN
            # is the PAN inside the GSTIN, or its name is the GST legal / trade
            # name or an authorised signatory the certificate names. Off by
            # default: live, most GST certificates carry the GSTIN only (no
            # legal / trade / signatory names read), so an Aadhaar-only
            # proprietor or a partner would newly raise the task.
            from audit_core.uc03_p2_file_identity import same_pan

            gst_pans, gst_people = _gst_certificate_people(connection, tenant_id=tenant_id,
                                                           journey_id=journey_id, document_id=kyc["documentId"])
            numbers = _kyc_pans(connection, tenant_id=tenant_id, journey_id=journey_id,
                                document_ids=[d["documentId"] for d in references])

            def proprietor(document: dict[str, Any]) -> bool:
                pan = numbers.get(document["documentId"])
                if pan and any(same_pan(pan, g) for g in gst_pans):
                    return True
                names = [*gst_names, *gst_people]
                if is_masked(document["name"]):
                    return any(masked_matches(document["name"], n) for n in names)
                return any(same_person(document["name"], n) for n in names)

            proven_documents = [doc for doc in references if proprietor(doc)]
            proven = {doc["documentId"] for doc in proven_documents}
            by_pair = {doc["pair"]: doc for doc in reversed(proven_documents)}
            person = next((by_pair[pair] for pair in rules.customer_name_reference if pair in by_pair), None)

    # A document in a firm's name is the customer's when the customer is a
    # person (product owner 2026-10-28: "firm name should be acceptable" --
    # a proprietor's PAN is on file, the invoice or booking form is in the
    # firm's name, "M/S SHREE SHYAM ENTERPRISES"). One firm per Journey:
    # the firm most documents name is it, and a document naming another
    # firm, or the dealership itself, is still the wrong document.
    firm: str | None = None
    if not gst_names:
        dealership = [d["name"] for d in _named_documents(
            connection, tenant_id=tenant_id, journey_id=journey_id, pairs=rules.dealer_name_checked)]
        firms = [d["name"] for d in checked if is_firm_name(d["name"]) and not is_masked(d["name"])
                 and not same_person(d["name"], kyc["name"])
                 and not any(same_organisation(d["name"], n) for n in dealership)]
        if firms:
            firm = max(firms, key=lambda n: (sum(same_organisation(n, o) for o in firms), -firms.index(n)))

    def matches(document: dict[str, Any]) -> bool:
        if firm is not None and document["pair"] not in rules.customer_name_reference \
                and same_organisation(document["name"], firm):
            return True
        if document["documentId"] in proven:
            return True  # the GST certificate's proprietor or signatory (2026-10-31)
        # A masked PAN ("PXXXXJ KXXXR NXXXX") is the customer's when its
        # visible letters fit the customer's name (2026-10-28).
        if is_masked(document["name"]):
            return any(masked_matches(document["name"], n)
                       for n in [kyc["name"], *gst_names, *([person["name"]] if person else [])])
        if is_masked(kyc["name"]) and masked_matches(kyc["name"], document["name"]):
            return True  # only a masked PAN names the customer: a full name that fits it is theirs
        if not gst_names:
            return same_person(document["name"], kyc["name"])
        if document["pair"] in rules.customer_name_reference:
            # A proprietor's Aadhaar / PAN carries the name the GST certificate
            # prints as the legal name ("BISWAJIT DAS", trade name "M/S DAS
            # CONSTRUCTION"): that is the customer's own KYC (2026-10-28).
            if strict:
                # the same person as a KYC proven above, and nobody else's
                return person is not None and same_person(document["name"], person["name"])
            return (person is None or document["documentId"] == person["documentId"]
                    or same_person(document["name"], person["name"])
                    or any(same_person(document["name"], n) for n in gst_names))
        return (any(same_person(document["name"], n) or same_organisation(document["name"], n) for n in gst_names)
                or (person is not None and same_person(document["name"], person["name"])))

    mismatched = [document for document in checked if not matches(document)]
    return {"kyc": kyc, "kycTemplate": kyc_template, "gstNames": gst_names, "mismatched": mismatched}


def sync_name_consistency_tasks(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    registry: Registry | None = None,
    evaluation_started_at: datetime | None = None,
) -> dict[str, int]:
    """One customer and one dealership per Journey.

    Every customer document (booking form, invoices, receipts, insurance
    cover...) must carry the customer's name as the KYC gives it, and every
    dealer document must carry the dealership the booking form names. A
    document in another name is the wrong document: a High severity Document
    Missing task (PC) says which document, whose name it carries and whose it
    should, and asks for it to be deleted and the right one uploaded. The
    task closes itself when that document goes, or when a corrected name
    matches after all."""
    registry = registry or get_registry()
    rules = registry.extraction_rules
    wanted: set[str] = set()
    counts: dict[str, int] = {}

    def raise_task(document: dict[str, Any], *, kind: str, title: str, description: str,
                   reference: dict[str, Any]) -> None:
        key = f"wrong-document:{journey_id}:{kind}:{document['documentId']}"
        wanted.add(key)
        template = registry.template_for_di_type(document["diType"], stage=document["stage"])
        _, outcome = raise_or_refresh(
            connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
            task_type="DOCUMENT_MISSING", source_type="DOCUMENT", source_code=f"WRONG_{kind.upper()}_NAME",
            title=title, description=description,
            reference={"generatedBy": "SYSTEM", "sourceType": "DOCUMENT", "sourceCode": f"WRONG_{kind.upper()}_NAME",
                       "documentId": document["documentId"], "documentIds": [document["documentId"]],
                       "templateKey": template.key, "fieldKey": document["fieldKey"],
                       "fieldKeys": [document["fieldKey"]], "stage": document["stage"], **reference},
            severity="HIGH", registry=registry, evaluation_started_at=evaluation_started_at,
        )
        counts[outcome] = counts.get(outcome, 0) + 1

    # -- the customer, as the KYC names them (customer_name_check).
    check = customer_name_check(connection, tenant_id=tenant_id, journey_id=journey_id, registry=registry)
    if check is not None:
        kyc, kyc_template, gst_names = check["kyc"], check["kycTemplate"], check["gstNames"]
        # The booking form raises no tasks (2026-11-15): a booking docket in
        # another name is not listed.
        mismatched = [d for d in check["mismatched"] if d.get("diType") not in BOOKING_FORM_TYPES]
        # A genuine mismatch is one PC task per Journey (product owner
        # 2026-10-29): one task naming every document in another name,
        # instead of a task per document (141 open on 89 Journeys, up to 8 on
        # one). It closes itself when every document matches or is removed.
        if mismatched:
            # Its own key: an open TL task of 2026-10-29 (":customer") is not
            # turned into this one; it closes below as no longer wanted.
            key = f"wrong-document:{journey_id}:customer-name"
            wanted.add(key)
            lines = []
            for document in mismatched:
                template = registry.template_for_di_type(document["diType"], stage=document["stage"])
                lines.append(f"{template.display_name}: {display_name(document['name'])}")
            ids = [d["documentId"] for d in mismatched]
            _, outcome = raise_or_refresh(
                connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=key,
                task_type=CUSTOMER_NAME_TASK_TYPE, source_type="DOCUMENT", source_code="WRONG_CUSTOMER_NAME",
                title=(f"Customer name differs on {len(mismatched)} document"
                       f"{'s' if len(mismatched) != 1 else ''}"),
                description=(
                    f"Customer name differs on {'; '.join(lines)}. The customer per the "
                    f"{kyc_template.display_name} is {display_name(kyc['name'])}. Wrong document uploaded: please "
                    f"delete it and upload the one in the customer's name as per "
                    f"{'the GST certificate' if gst_names else 'PAN/Aadhaar'}. If the name was only misread, "
                    "correct it on the document instead."
                ),
                reference={"generatedBy": "SYSTEM", "sourceType": "DOCUMENT", "sourceCode": "WRONG_CUSTOMER_NAME",
                           "documentIds": ids, "documentId": ids[0], "customerName": display_name(kyc["name"]),
                           "documentNames": [display_name(d["name"]) for d in mismatched],
                           "referenceDocumentId": kyc["documentId"], "referenceTemplateKey": kyc_template.key},
                severity="HIGH", registry=registry, evaluation_started_at=evaluation_started_at,
            )
            counts[outcome] = counts.get(outcome, 0) + 1

    # -- the dealership. Each dealer document is compared with the Journey's
    # dealership on the dealer master, never with another document (product
    # owner 2026-11-14: "receipts are fine why the dealership issue"). The
    # reference used to be the booking docket's dealer name, the worst-read
    # field of all ("indra", "Operative", "SPORT UTILITY VEHICLES", "MOBILES
    # PVT. LTD.", the customer's company): one misread docket put every
    # correct receipt, invoice and NDC of the booking on a "names another
    # dealership" task -- 133 of 141 open on 14 Nov were that. A document is
    # the wrong one only when its name reads as another organisation
    # ("MINERVA AUTOMOBILES PVT. LTD.", "THE NEW INDIA ASSURANCE CO. LTD.");
    # a place, an address or a cut word is a misread and raises nothing.
    # The OEM's own name (the booking form is the OEM's form) is not compared.
    from audit_core.uc03_receipt_issuer import _dealership_names, names_the_dealership

    oem = connection.execute(
        text("SELECT o.oem_code, o.oem_name FROM auditcore.projects p JOIN auditcore.oems o ON o.oem_id=p.oem_id "
             "WHERE p.tenant_id=:t LIMIT 1"),
        {"t": tenant_id},
    ).mappings().first()
    oem_names = [n for n in ((oem or {}).get("oem_code"), (oem or {}).get("oem_name")) if n]
    dealership = _dealership_names(connection, tenant_id=tenant_id, journey_id=journey_id)
    if dealership:
        for document in _named_documents(connection, tenant_id=tenant_id, journey_id=journey_id,
                                         pairs=rules.dealer_name_checked):
            if document.get("diType") in BOOKING_FORM_TYPES:
                continue  # the booking form raises no tasks (2026-11-15)
            if any(same_organisation(document["name"], name) for name in oem_names):
                continue
            if names_the_dealership(document["name"], dealership) is not False:
                continue
            template = registry.template_for_di_type(document["diType"], stage=document["stage"])
            raise_task(
                document, kind="dealer",
                title=f"Replace the {template.display_name}: it names another dealership",
                description=(
                    f"The {template.display_name} names {display_name(document['name'])}, but this booking is with "
                    f"{display_name(dealership[0])}. Wrong document uploaded: please delete it and upload the "
                    f"{template.display_name} issued by {display_name(dealership[0])}. If the name was only "
                    f"misread, correct it on the document instead."
                ),
                reference={"documentName": display_name(document["name"]),
                           "dealerName": display_name(dealership[0])},
            )

    closed = _resolve_prefix_except(
        connection, tenant_id=tenant_id, journey_id=journey_id, prefix=f"wrong-document:{journey_id}:",
        keep=wanted, evidence={"namesConsistent": True, "verifiedAt": datetime.now(UTC).isoformat()},
    )
    if closed:
        counts["VERIFIED"] = counts.get("VERIFIED", 0) + closed
    return counts


CONDITION_TEXT = {
    "financeCase": "finance case", "corporateDiscount": "corporate discount", "corporateCustomer": "corporate customer",
    "exchangeBenefit": "exchange benefit", "insuranceByDealer": "insurance through the dealership",
    "registrationByDealer": "registration through the dealership", "rsaSold": "RSA sold",
    "ewSold": "extended warranty sold", "accessoriesSold": "accessories sold", "scrappageClaimed": "scrappage benefit",
}


def sync_vehicle_photo_task(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    registry: Registry | None = None,
    evaluation_started_at: datetime | None = None,
) -> str | None:
    """Once every other Delivery document is in but there is no proof of the
    vehicle, the PC is asked to upload pictures of the car being delivered
    (VIN, sides, interior) or enter the VIN / chassis / engine number. The
    task closes itself on the first picture or entered identity; the PC may
    also close it without them, with the reason (product owner 2026-11-27:
    the task "has to be there", the pictures do not hold the file)."""
    from audit_core.uc03_p2_stage import vehicle_proof

    registry = registry or get_registry()
    gates = _stage_rows(connection, tenant_id=tenant_id, journey_id=journey_id)
    docs = gates.get(("DELIVERY", "REQUIRED_DOCUMENTS")) or {}
    proof = vehicle_proof(connection, tenant_id=tenant_id, journey_id=journey_id)
    stage = connection.execute(
        text("SELECT current_stage FROM auditcore.p2_journey_runtime WHERE tenant_id=:t AND journey_id=:j"),
        {"t": tenant_id, "j": journey_id},
    ).scalar_one_or_none()
    dedupe_key = f"vehicle-photos:{journey_id}"
    if proof.get("passed"):
        resolve_if_open(connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=dedupe_key,
                        evidence={"photos": proof.get("photos"), "manualIdentity": proof.get("manualIdentity"),
                                  "verifiedAt": datetime.now(UTC).isoformat()})
        return "VERIFIED"
    if str(stage or "").startswith("DELIVERY") and docs.get("passed"):
        _, outcome = raise_or_refresh(
            connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=dedupe_key,
            task_type="DELIVERY_VEHICLE_PHOTOS_MISSING", source_type="EVIDENCE", source_code="VEHICLE_PHOTOS",
            title="Add pictures of the car, or enter the VIN / engine number",
            description=(
                "Every other delivery document is in, but there is no proof of the vehicle. Upload pictures of the "
                "car being delivered (VIN plate, sides, interior) from the booking's Vehicle photos tab, or enter "
                "the VIN / chassis / engine number here. The Team Lead sees the entry in the delivery review. "
                "If there are no pictures to upload, close the task with the reason."
            ),
            reference={"generatedBy": "SYSTEM", "sourceType": "EVIDENCE", "sourceCode": "VEHICLE_PHOTOS"},
            severity="HIGH", registry=registry, evaluation_started_at=evaluation_started_at,
        )
        return outcome
    return None


def sync_delivery_review_task(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    registry: Registry | None = None,
    evaluation_started_at: datetime | None = None,
) -> str | None:
    """A completed Delivery is marked for TL review: one Review Delivery
    task for the Team Lead, closed when the TL marks the review done."""
    from audit_core.uc03_p2_workflow import delivery_reviewed

    registry = registry or get_registry()
    state = connection.execute(
        text("SELECT delivery_completion_state FROM auditcore.p2_journey_runtime WHERE tenant_id=:t AND journey_id=:j"),
        {"t": tenant_id, "j": journey_id},
    ).scalar_one_or_none()
    dedupe_key = f"delivery-review:{journey_id}"
    if state != "COMPLETE":
        return None
    from audit_core.uc03_reviewer_closure import has_reviewer_closure

    if delivery_reviewed(connection, tenant_id=tenant_id, journey_id=journey_id) or has_reviewer_closure(
            connection, tenant_id=tenant_id, journey_id=journey_id):
        # Reviewed -- or closed by a Reviewer, whose closure replaces the Team
        # Lead's review (product owner 2026-11-04); a rejected closure goes back
        # to the Reviewer (CLOSURE_REWORK), not to this task.
        resolve_if_open(connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=dedupe_key,
                        evidence={"reviewed": True, "verifiedAt": datetime.now(UTC).isoformat()})
        return "VERIFIED"
    _, outcome = raise_or_refresh(
        connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=dedupe_key,
        task_type="DELIVERY_REVIEW", source_type="REVIEW", source_code="DELIVERY_REVIEW",
        title="Review the completed delivery",
        description=("Every delivery document is in, the vehicle is proven and the PC's tasks are closed. All "
                     "compliance checks have run. Review the Journey 360 and its compliance report, then mark the "
                     "review done."),
        reference={"generatedBy": "SYSTEM", "sourceType": "REVIEW", "sourceCode": "DELIVERY_REVIEW"},
        severity="MEDIUM", registry=registry, evaluation_started_at=evaluation_started_at,
    )
    return outcome
