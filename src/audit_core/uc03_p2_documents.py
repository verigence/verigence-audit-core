"""Phase 2 document review/edit endpoints.

The UI is new, but the evidence contracts are not duplicated:
- DI remains the source of document bytes, page/box coordinates and machine facts.
- Audit Core durable reviewed fields remain the source of corrections/effective values.
- The existing typed correction materializer is reused so P2 cannot diverge from
  current business-field persistence.
"""
from __future__ import annotations

import json
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import Connection, Engine, text

from audit_core.db import set_tenant_context
from audit_core.dependencies import get_connection, get_engine, get_human_principal
from audit_core.di_client import DiClient, DiClientError
from audit_core.errors import (
    DependencyUnavailableError,
    DocumentNotInUseError,
    DocumentReplacedError,
)
from audit_core.security import HumanPrincipal
from audit_core.security_authorization import (
    SecurityAuthorizationClient,
    get_security_authorization_client,
)
from audit_core.security_integration import SecurityOAuthClient
from audit_core.uc03_di_core_persistence import (
    ReviewedDiField,
    persist_reviewed_di_fields,
)
from audit_core.uc03_document_capture_v2 import (
    _DI_AUDIENCE,
    _ensure_di_context,
    get_di_client,
    get_security_oauth_client,
)
from audit_core.uc03_document_field_corrections import _apply_field_value
from audit_core.uc03_line_item_rows import (
    MAX_ROWS,
    RowChangeError,
    RowConflictError,
    apply_row_change,
    is_table_field,
    parse_rows,
)
from audit_core.uc03_p2_access import (
    authorize_p2_any,
    check_p2_permission,
    resolve_p2_scope,
)
from audit_core.uc03_p2_dates import future_date_verdict, programme_today
from audit_core.uc03_p2_registry import get_registry
from audit_core.uc03_p2_reviewer import (
    log_field_change,
    page_stage_code,
    record_document_open,
)
from audit_core.uc03_p2_runtime import note_facts_changed, record_activity
from audit_core.uc03_p2_stage import field_review_reasons
from audit_core.uc03_review_confidence import requires_pc_review

router = APIRouter(
    prefix="/p2/v1/tenants/{tenant_id}/journeys/{journey_id}",
    tags=["uc03-phase2-documents"],
)

_READ_PERMISSION = "audit.journey.read"
_UPDATE_PERMISSION = "audit.journey.update"
# A Team Lead's bundle carries audit.work.update, not audit.journey.update: a
# field confirmation or correction by a TL was refused VAC-AUTH-002 (2026-10-30).
_FIELD_UPDATE_PERMISSIONS = (_UPDATE_PERMISSION, "audit.work.update")


def current_copy_of(
    connection: Connection, *, tenant_id: str, journey_id: UUID, document_id: UUID,
) -> str | None:
    """The copy in use of a document that was replaced on this Journey, or
    None. A page read on its own and then read again with the pages around it
    is merged into the grouped copy (p2_document_queue.merged_into_queue_id),
    and its own copy is superseded and removed from Document Intelligence: a
    link to it (a task, a bookmark) must land on the grouped copy, not on
    "Document was not found" (UTK-SA-261103-044, 2026-11-16). Failing a merge,
    a replaced single copy leads to the one copy of its type still in use;
    when several are in use (receipts, Aadhaar sides) nothing is guessed."""
    row = connection.execute(
        text(
            """
            WITH RECURSIVE chain AS (
                SELECT q.queue_id, q.merged_into_queue_id, q.di_document_id, q.queue_status, 0 AS depth
                FROM auditcore.p2_document_queue q
                WHERE q.tenant_id=:t AND q.journey_id=:j AND q.di_document_id=:d
                UNION ALL
                SELECT n.queue_id, n.merged_into_queue_id, n.di_document_id, n.queue_status, c.depth + 1
                FROM chain c
                JOIN auditcore.p2_document_queue n
                  ON n.tenant_id=:t AND n.journey_id=:j AND n.queue_id=c.merged_into_queue_id
                WHERE c.depth < 10
            )
            SELECT c.di_document_id
            FROM chain c
            JOIN auditcore.document_capture_v2_documents d
              ON d.tenant_id=:t AND d.journey_id=:j AND d.di_document_id=c.di_document_id
             AND d.capture_status <> 'SUPERSEDED'
            WHERE c.depth > 0 AND c.queue_status <> 'MERGED'
            ORDER BY c.depth DESC
            LIMIT 1
            """
        ),
        {"t": tenant_id, "j": journey_id, "d": document_id},
    ).scalar_one_or_none()
    if row is not None:
        return str(row)
    active = connection.execute(
        text(
            """
            SELECT a.di_document_id
            FROM auditcore.evidence old
            JOIN auditcore.evidence a
              ON a.tenant_id=old.tenant_id AND a.journey_id=old.journey_id
             AND a.document_type_key=old.document_type_key
             AND a.process_area IS NOT DISTINCT FROM old.process_area
             AND a.association_status='ACTIVE'
            WHERE old.tenant_id=:t AND old.journey_id=:j AND old.di_document_id=:d
              AND old.association_status='SUPERSEDED'
            """
        ),
        {"t": tenant_id, "j": journey_id, "d": document_id},
    ).scalars().all()
    distinct = {str(value) for value in active if value is not None}
    return distinct.pop() if len(distinct) == 1 else None


_NOT_IN_USE_DETAIL = {
    "REPLACED": "This copy was replaced by a newer reading of the same document, so its values are not used. "
                "Check or correct the values on the current copy.",
    "REMOVED": "This page was removed from this booking, so its values are not used and cannot be confirmed "
               "or corrected.",
    "OTHER_BOOKING": "This page belongs to another booking, so its values are not used here and cannot be "
                     "confirmed or corrected.",
}


def copy_in_use(
    connection: Connection, *, tenant_id: str, journey_id: UUID, document_id: UUID,
) -> dict[str, Any]:
    """Whether the Journey uses this copy of a document, judged by its
    evidence -- the one state every replace, removal, move to another booking
    and restore of an earlier copy keeps (the capture row is not: on
    2026-12-06 about 4,000 copies of Mahindra Orissa were replaced, removed
    or moved while their capture rows still read CLASSIFIED, so the editor
    offered their values for review and a correction then failed with
    VAC-VAL-003). A copy with no evidence yet (a page still being read) is in
    use. Returns {"inUse", "reason", "detail", "currentDocumentId"}."""
    statuses = set(connection.execute(
        text("SELECT DISTINCT association_status FROM auditcore.evidence "
             "WHERE tenant_id=:t AND journey_id=:j AND di_document_id=:d"),
        {"t": tenant_id, "j": journey_id, "d": document_id},
    ).scalars().all())
    if not statuses or "ACTIVE" in statuses:
        return {"inUse": True, "reason": None, "detail": None, "currentDocumentId": None}
    reason = ("REPLACED" if "SUPERSEDED" in statuses
              else "OTHER_BOOKING" if "FOREIGN" in statuses else "REMOVED")
    current = (current_copy_of(connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id)
               if reason == "REPLACED" else None)
    return {"inUse": False, "reason": reason, "detail": _NOT_IN_USE_DETAIL[reason], "currentDocumentId": current}


def require_copy_in_use(connection: Connection, *, tenant_id: str, journey_id: UUID, document_id: UUID) -> None:
    """Refuse, before anything is written, a confirmation or correction on a
    copy the Journey no longer uses, naming the copy in use when there is one."""
    state = copy_in_use(connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id)
    if not state["inUse"]:
        raise DocumentNotInUseError(detail=state["detail"], current_document_id=state["currentDocumentId"])


def _document_context(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    document_id: UUID,
) -> dict[str, Any]:
    row = connection.execute(
        text(
            """
            SELECT
                d.di_document_id,
                d.stage_code,
                d.classified_document_type_key,
                d.original_filename,
                e.evidence_id,
                e.document_type_key AS evidence_document_type,
                q.queue_id,
                q.queue_status,
                q.classified_document_type AS p2_document_type,
                q.business_stage AS p2_stage,
                b.original_filename AS p2_original_filename
            FROM auditcore.document_capture_v2_documents d
            LEFT JOIN auditcore.evidence e
              ON e.tenant_id=d.tenant_id
             AND e.journey_id=d.journey_id
             AND e.di_document_id=d.di_document_id
             AND e.association_status='ACTIVE'
            LEFT JOIN auditcore.p2_document_queue q
              ON q.tenant_id=d.tenant_id
             AND q.journey_id=d.journey_id
             AND q.di_document_id=d.di_document_id
            LEFT JOIN auditcore.p2_upload_batches b
              ON b.tenant_id=q.tenant_id AND b.batch_id=q.batch_id
            WHERE d.tenant_id=:tenant_id
              AND d.journey_id=:journey_id
              AND d.di_document_id=:document_id
              AND d.capture_status <> 'SUPERSEDED'
            LIMIT 1
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "document_id": document_id,
        },
    ).mappings().one_or_none()
    if row is None:
        legacy = connection.execute(
            text(
                """
                SELECT di_document_id, evidence_id, document_type_key,
                       process_area
                FROM auditcore.evidence
                WHERE tenant_id=:tenant_id
                  AND journey_id=:journey_id
                  AND di_document_id=:document_id
                  AND association_status='ACTIVE'
                LIMIT 1
                """
            ),
            {
                "tenant_id": tenant_id,
                "journey_id": journey_id,
                "document_id": document_id,
            },
        ).mappings().one_or_none()
        if legacy is None:
            current = current_copy_of(connection, tenant_id=tenant_id, journey_id=journey_id,
                                      document_id=document_id)
            if current is not None:
                raise DocumentReplacedError(current_document_id=current)
            raise HTTPException(status_code=404, detail="Document was not found.")
        return {
            "di_document_id": legacy["di_document_id"],
            "stage_code": str(legacy["process_area"] or "BOOKING"),
            "document_type_key": legacy["document_type_key"],
            "original_filename": "Document",
            "evidence_id": legacy["evidence_id"],
            "queue_status": None,
        }

    return {
        "di_document_id": row["di_document_id"],
        "stage_code": str(row["p2_stage"] or row["stage_code"] or "BOOKING"),
        "document_type_key": (
            row["p2_document_type"]
            or row["classified_document_type_key"]
            or row["evidence_document_type"]
        ),
        "original_filename": (
            row["p2_original_filename"]
            or row["original_filename"]
            or "Document"
        ),
        "evidence_id": row["evidence_id"],
        "queue_id": row["queue_id"],
        "queue_status": row["queue_status"],
    }


_EXTRA_COPY_DETAIL = (
    "This page is an extra copy of a document already read for this booking. Its values are not used, "
    "so there is nothing to confirm or change on it."
)


def _field_missing_detail(connection: Connection, *, tenant_id: str, journey_id: UUID, document_id: UUID) -> str:
    """Why a field could not be confirmed or corrected: the page is an extra
    copy whose values were never taken into the Journey, or the value really
    changed since the page was opened."""
    stored = connection.execute(
        text("SELECT 1 FROM auditcore.journey_document_extracted_fields WHERE tenant_id=:t AND journey_id=:j "
             "AND di_document_id=:d LIMIT 1"),
        {"t": tenant_id, "j": journey_id, "d": document_id},
    ).first()
    if stored is None:
        return _EXTRA_COPY_DETAIL
    return "The extracted field changed. Refresh the document and retry."


def _durable_fields(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    document_id: UUID,
) -> list[dict[str, Any]]:
    rows = connection.execute(
        text(
            """
            SELECT source_canonical_field_id, field_key, source_fact_version,
                   extracted_value, modified_value, effective_value,
                   confidence_score, confidence_scale, is_modified,
                   reviewed_by_actor_id, reviewed_at_utc, stage_code,
                   source_document_type_key
            FROM auditcore.journey_document_extracted_fields
            WHERE tenant_id=:tenant_id
              AND journey_id=:journey_id
              AND di_document_id=:document_id
            ORDER BY field_key, source_fact_version DESC
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "document_id": document_id,
        },
    ).mappings().all()
    return [dict(row) for row in rows]


def _related_tasks(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    document_id: UUID,
) -> list[dict[str, Any]]:
    rows = connection.execute(
        text(
            """
            SELECT task_id, task_type, title, task_status,
                   source_type, source_code, created_at_utc
            FROM auditcore.p2_tasks
            WHERE tenant_id=:tenant_id
              AND journey_id=:journey_id
              AND (
                reference->>'documentId'=:document_id
                OR reference->>'document_id'=:document_id
              )
            ORDER BY created_at_utc DESC
            LIMIT 50
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "document_id": str(document_id),
        },
    ).mappings().all()
    return [dict(row) for row in rows]


def _pending_corrections(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    document_id: UUID,
) -> list[dict[str, Any]]:
    """Corrections the PC has proposed on this document that the Team Lead
    has not yet approved or rejected, newest first. While one is open the
    field is not edited or confirmed again: the PC already gave the answer."""
    rows = connection.execute(
        text(
            """
            SELECT task_id, reference, created_at_utc
            FROM auditcore.p2_tasks
            WHERE tenant_id=:tenant_id
              AND journey_id=:journey_id
              AND task_type='FIELD_CORRECTION_REVIEW_P2'
              AND reference->>'documentId'=:document_id
              AND task_status NOT IN ('VERIFIED_COMPLETE', 'CANCELLED', 'FAILED', 'DEAD_LETTER')
            ORDER BY created_at_utc DESC
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id, "document_id": str(document_id)},
    ).mappings().all()
    return [
        {
            "taskId": str(row["task_id"]),
            "fieldKey": (row["reference"] or {}).get("fieldKey"),
            "canonicalFieldId": (row["reference"] or {}).get("canonicalFieldId"),
            "sourceFactVersion": (row["reference"] or {}).get("sourceFactVersion"),
            "proposedValue": (row["reference"] or {}).get("proposedValue"),
            "proposedAtUtc": row["created_at_utc"],
        }
        for row in rows
    ]


def _pending_for(
    pending: list[dict[str, Any]], *, field_key: str, canonical_field_id: str, source_fact_version: int,
) -> dict[str, Any] | None:
    """The open proposal for this exact field fact, if any."""
    return next(
        (
            p for p in pending
            if p["fieldKey"] == field_key
            and str(p["canonicalFieldId"] or "") == str(canonical_field_id or "")
            and int(p["sourceFactVersion"] or 0) == int(source_fact_version or 0)
        ),
        None,
    )


_PENDING_CORRECTION_DETAIL = (
    "A correction for this field is already waiting for the Team Lead. "
    "It can be changed once the Team Lead approves or rejects it."
)


def _durable_lookup(rows: list[dict[str, Any]]) -> dict[tuple[str, int], dict[str, Any]]:
    result: dict[tuple[str, int], dict[str, Any]] = {}
    for row in rows:
        canonical = str(row.get("source_canonical_field_id") or "")
        version = int(row.get("source_fact_version") or 0)
        if canonical and version > 0:
            result[(canonical, version)] = row
    return result


@router.get("/documents/{document_id}")
@router.get("/documents/{document_id}/review")
def get_p2_document_review(
    tenant_id: str,
    journey_id: UUID,
    document_id: UUID,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    engine: Annotated[Engine, Depends(get_engine)],
    security_client: Annotated[
        SecurityOAuthClient, Depends(get_security_oauth_client)
    ],
    di_client: Annotated[DiClient, Depends(get_di_client)],
) -> dict[str, Any]:
    decision = check_p2_permission(
        tenant_id=tenant_id,
        human_principal=human_principal,
        authorization_client=authorization_client,
        permission_key=_READ_PERMISSION,
    )
    security_client.get_service_token(audience=_DI_AUDIENCE)
    with engine.begin() as connection:
        resolve_p2_scope(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            human_principal=human_principal,
            decision=decision,
        )
        context = _document_context(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            document_id=document_id,
        )
        in_use = copy_in_use(connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id)
        durable = _durable_fields(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            document_id=document_id,
        )
        related_task_rows = _related_tasks(
            connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id,
        )
        pending_corrections = _pending_corrections(
            connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id,
        )
        context_ref, token = _ensure_di_context(
            connection=connection,
            engine=engine,
            tenant_id=tenant_id,
            journey_id=journey_id,
            security_client=security_client,
            di_client=di_client,
        )
    lookup = _durable_lookup(durable)

    # DI reads happen with no database transaction open.
    di_document = None
    di_facts = ()
    di_error: str | None = None
    try:
        di_document = di_client.get_audit_document(
            token=token,
            tenant_id=tenant_id,
            external_context_ref=context_ref,
            document_id=str(document_id),
        )
        di_facts = di_client.get_audit_document_facts(
            token=token,
            tenant_id=tenant_id,
            external_context_ref=context_ref,
            document_id=str(document_id),
        )
    except DiClientError as exc:
        # DI answers E008 ("not yet confirmed") for a page it has not read: one
        # it never classified, one still being read, or one whose reading
        # failed and waits for a retry. There are no fields to read, which is
        # not an outage: the page is shown with its preview and its status
        # (product owner 2026-10-20: opening such a receipt said "could not be
        # loaded ... VAC-SYS-002").
        if exc.code == "E008":
            di_facts = ()
        else:
            di_error = exc.code
            if not durable:
                raise DependencyUnavailableError(
                    detail="Document facts are temporarily unavailable."
                ) from exc

    fields: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for fact in di_facts:
        key = (fact.canonical_field_id, int(fact.version_no))
        persisted = lookup.get(key)
        seen.add(key)
        fields.append(
            {
                "canonicalFieldId": fact.canonical_field_id,
                "fieldKey": fact.field_key,
                "sourceFactVersion": int(fact.version_no),
                "extractedValue": fact.value,
                "modifiedValue": persisted.get("modified_value") if persisted else None,
                "effectiveValue": (
                    persisted.get("effective_value")
                    if persisted and persisted.get("effective_value") is not None
                    else fact.value
                ),
                "confidenceScore": fact.confidence_score,
                "isModified": bool(persisted.get("is_modified")) if persisted else False,
                "reviewedByActorId": persisted.get("reviewed_by_actor_id") if persisted else None,
                "reviewedAtUtc": persisted.get("reviewed_at_utc") if persisted else None,
                "pageNo": fact.page_no,
                "evidenceRegion": fact.evidence_region,
            }
        )

    # Fail-soft DI read: durable facts remain reviewable even when DI's field
    # endpoint is temporarily unavailable. Box coordinates/content will return
    # once DI recovers; values are not fabricated.
    for row in durable:
        canonical = str(row.get("source_canonical_field_id") or "")
        version = int(row.get("source_fact_version") or 0)
        if canonical and (canonical, version) in seen:
            continue
        fields.append(
            {
                "canonicalFieldId": canonical or str(row["field_key"]),
                "fieldKey": str(row["field_key"]),
                "sourceFactVersion": version,
                "extractedValue": row.get("extracted_value"),
                "modifiedValue": row.get("modified_value"),
                "effectiveValue": row.get("effective_value"),
                "confidenceScore": (
                    float(row["confidence_score"])
                    if row.get("confidence_score") is not None
                    else None
                ),
                "isModified": bool(row.get("is_modified")),
                "reviewedByActorId": row.get("reviewed_by_actor_id"),
                "reviewedAtUtc": row.get("reviewed_at_utc"),
                "pageNo": None,
                "evidenceRegion": None,
            }
        )

    # Why each value needs a look, decided here so the editor and the Task
    # Queue flag the same fields for the same reasons.
    registry = get_registry()
    di_type = context["document_type_key"]
    template = registry.template_for_di_type(di_type, stage=str(context["stage_code"] or "").upper() or None)
    # An extra copy of a document already read (SUPPORTING) has no values of its
    # own in the Journey: nothing on it is used, so nothing on it asks for a
    # review, and "Looks right" or a correction has nothing to change (product
    # owner 2026-10-27: a UPI screenshot asked for a date check that then failed
    # with "The extracted field changed").
    values_used = in_use["inUse"] and (
        bool(durable) or str(context.get("queue_status") or "").upper() != "SUPPORTING")
    document_values = {str(item["fieldKey"]): item.get("effectiveValue") for item in fields}
    for item in fields:
        reviewed = bool(item.get("reviewedAtUtc")) or bool(item.get("isModified")) or not values_used
        value = item.get("effectiveValue")
        blank = value is None or value == "" or value == "null"
        confidence = item.get("confidenceScore")
        item["reviewReasons"] = [] if reviewed or blank else field_review_reasons(
            registry, template, di_type=di_type, field_key=str(item["fieldKey"]), value=value,
            confidence=float(confidence) if confidence is not None else None, document_values=document_values,
        )
        proposal = _pending_for(
            pending_corrections, field_key=str(item["fieldKey"]),
            canonical_field_id=str(item.get("canonicalFieldId") or ""),
            source_fact_version=int(item.get("sourceFactVersion") or 0),
        )
        item["pendingCorrection"] = (
            {"taskId": proposal["taskId"], "proposedValue": proposal["proposedValue"],
             "proposedAtUtc": proposal["proposedAtUtc"]}
            if proposal else None
        )
        # A table field comes with its lines, so each line is shown and
        # corrected on its own (2026-11-09); None for any other field.
        if is_table_field(_table_field_type(di_type, str(item["fieldKey"])), value):
            item["rows"] = parse_rows(value) or []
            item["extractedRows"] = parse_rows(item.get("extractedValue")) or []
        else:
            item["rows"] = None
            item["extractedRows"] = None

    correction_history = [
        {
            "fieldKey": str(row["field_key"]),
            "canonicalFieldId": (
                str(row["source_canonical_field_id"])
                if row.get("source_canonical_field_id")
                else None
            ),
            "sourceFactVersion": int(row.get("source_fact_version") or 0),
            "extractedValue": row.get("extracted_value"),
            "effectiveValue": row.get("effective_value"),
            "reviewedByActorId": row.get("reviewed_by_actor_id"),
            "reviewedAtUtc": row.get("reviewed_at_utc"),
        }
        for row in durable
        if bool(row.get("is_modified"))
    ]
    related_tasks = [
        {
            "taskId": str(row["task_id"]),
            "taskType": str(row["task_type"]),
            "title": str(row["title"]),
            "status": str(row["task_status"]),
            "sourceType": str(row["source_type"]),
            "sourceCode": (
                str(row["source_code"]) if row["source_code"] is not None else None
            ),
            "createdAtUtc": row["created_at_utc"],
        }
        for row in related_task_rows
    ]
    related_rules = sorted(
        {
            str(row["source_code"])
            for row in related_task_rows
            if row["source_type"] == "RULE" and row["source_code"]
        }
    )

    return {
        "journeyId": str(journey_id),
        "documentId": str(document_id),
        "documentTypeKey": context["document_type_key"],
        "stage": context["stage_code"],
        "originalFilename": context["original_filename"],
        "processingStatus": (
            di_document.processing_status
            if di_document is not None
            else context.get("queue_status")
        ),
        "confirmationStatus": (
            di_document.confirmation_status if di_document is not None else None
        ),
        "contentAvailable": di_document is not None,
        "diReadError": di_error,
        "valuesUsed": values_used,
        # A copy replaced, removed or moved to another booking opens read-only, saying why and
        # naming the copy in use, instead of asking for a review it cannot take (2026-12-06).
        "copyInUse": in_use["inUse"],
        "notInUseReason": in_use["reason"],
        "notInUseDetail": in_use["detail"],
        "currentDocumentId": in_use["currentDocumentId"],
        "fields": fields,
        "correctionHistory": correction_history,
        "relatedTasks": related_tasks,
        "relatedRules": related_rules,
    }



def void_p2_document(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    document_id: UUID,
    actor_id: str,
    activity_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Take one document off the Journey: its evidence is voided, its capture
    row superseded and its page unit cancelled with any work still queued
    for it, so nothing is read twice; the projections are recomputed from
    what remains. Used by DELETE /documents/{id} and by removing a refused
    page (2026-10-21). Raises 404 when the Journey holds no such document."""
    context = _document_context(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        document_id=document_id,
    )
    stage_code = str(context["stage_code"] or "BOOKING").upper()
    connection.execute(
        text(
            """
            UPDATE auditcore.evidence
            SET association_status='VOIDED',
                void_reason='P2_DOCUMENT_VOIDED',
                voided_by_actor_id=:actor_id,
                voided_at_utc=now()
            WHERE tenant_id=:tenant_id
              AND journey_id=:journey_id
              AND di_document_id=:document_id
              AND association_status='ACTIVE'
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "document_id": document_id,
            "actor_id": actor_id,
        },
    )
    connection.execute(
        text(
            """
            UPDATE auditcore.document_capture_v2_documents
            SET capture_status='SUPERSEDED', updated_at_utc=now()
            WHERE tenant_id=:tenant_id
              AND journey_id=:journey_id
              AND di_document_id=:document_id
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "document_id": document_id,
        },
    )
    queue_id = context.get("queue_id")
    if queue_id is not None:
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_document_queue
                SET queue_status='CANCELLED',
                    updated_at_utc=now()
                WHERE tenant_id=:tenant_id AND queue_id=:queue_id
                """
            ),
            {"tenant_id": tenant_id, "queue_id": queue_id},
        )
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_work_queue
                SET work_status='CANCELLED',
                    updated_at_utc=now()
                WHERE tenant_id=:tenant_id
                  AND journey_id=:journey_id
                  AND work_key=:work_key
                  AND work_type IN ('DOCUMENT_INGEST','DOCUMENT_RECONCILE')
                  AND work_status NOT IN ('COMPLETED','DEAD_LETTER','CANCELLED')
                """
            ),
            {
                "tenant_id": tenant_id,
                "journey_id": journey_id,
                "work_key": str(queue_id),
            },
        )

    # Recompute canonical projections from the remaining ACTIVE evidence.
    # This is deliberately fail-closed: if projection recomputation fails,
    # the request transaction rolls back the evidence void as well.
    if stage_code == "DELIVERY":
        from audit_core.uc03_delivery_post_extraction_materialization import (
            materialize_delivery_documents_from_durable_store,
        )

        materialize_delivery_documents_from_durable_store(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
        )
    else:
        from audit_core.uc03_delivery_post_extraction_materialization import (
            materialize_booking_documents_from_durable_store,
        )

        materialize_booking_documents_from_durable_store(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
        )

    note_facts_changed(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        reason="DOCUMENT_VOIDED",
    )
    record_activity(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        event_type="DOCUMENT_VOIDED",
        subject_type="DOCUMENT",
        subject_id=str(document_id),
        details={"stage": stage_code, **(activity_details or {})},
    )
    return context


@router.delete("/documents/{document_id}", status_code=204)
def delete_p2_document(
    tenant_id: str,
    journey_id: UUID,
    document_id: UUID,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    connection: Annotated[Connection, Depends(get_connection)],
) -> Response:
    from audit_core.uc03_p2_access import authorize_p2_removal

    # A PC, or a TL while the Journey's review is not complete (2026-10-28).
    authorize_p2_removal(
        connection, tenant_id=tenant_id, journey_id=journey_id, human_principal=human_principal,
        authorization_client=authorization_client,
    )
    void_p2_document(connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id,
                     actor_id=human_principal.subject)
    return Response(status_code=204)


@router.get("/documents/{document_id}/content")
def get_p2_document_content(
    tenant_id: str,
    journey_id: UUID,
    document_id: UUID,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    engine: Annotated[Engine, Depends(get_engine)],
    security_client: Annotated[
        SecurityOAuthClient, Depends(get_security_oauth_client)
    ],
    di_client: Annotated[DiClient, Depends(get_di_client)],
) -> Response:
    decision = check_p2_permission(
        tenant_id=tenant_id,
        human_principal=human_principal,
        authorization_client=authorization_client,
        permission_key=_READ_PERMISSION,
    )
    security_client.get_service_token(audience=_DI_AUDIENCE)
    with engine.begin() as connection:
        resolve_p2_scope(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            human_principal=human_principal,
            decision=decision,
        )
        _document_context(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            document_id=document_id,
        )
        context_ref, token = _ensure_di_context(
            connection=connection,
            engine=engine,
            tenant_id=tenant_id,
            journey_id=journey_id,
            security_client=security_client,
            di_client=di_client,
        )
    try:
        payload, content_type, content_disposition = (
            di_client.get_audit_document_content(
                token=token,
                tenant_id=tenant_id,
                external_context_ref=context_ref,
                document_id=str(document_id),
            )
        )
    except DiClientError as exc:
        raise DependencyUnavailableError(
            detail="Source document content is temporarily unavailable."
        ) from exc
    # The document has now actually been served, so note that this person has
    # seen it. This is the only place Audit Core can say that: the bytes pass
    # through here rather than via a presigned URL, and the response is
    # no-store so the browser never satisfies a later view from cache. A
    # failed fetch above never reaches this line and so never counts as an
    # open. The Reviewer's documents-reviewed gate reads this ledger, and the
    # opens may be spread over days, which is why they are durable.
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        record_document_open(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            document_id=document_id,
            actor_id=human_principal.subject,
        )
    headers = {"Cache-Control": "private, no-store"}
    if content_disposition:
        headers["Content-Disposition"] = content_disposition
    return Response(content=payload, media_type=content_type, headers=headers)


class P2FieldCorrectionCommand(BaseModel):
    canonicalFieldId: str = Field(min_length=1, max_length=160)
    fieldKey: str = Field(min_length=1, max_length=160)
    sourceFactVersion: int = Field(gt=0)
    newValue: Any = Field(...)
    remarks: str | None = Field(default=None, max_length=2000)



class P2FieldConfirmCommand(BaseModel):
    canonicalFieldId: str = Field(min_length=1, max_length=160)
    sourceFactVersion: int = Field(gt=0)


@router.post("/documents/{document_id}/fields/{field_key}:confirm")
def confirm_p2_document_field(
    tenant_id: str,
    journey_id: UUID,
    document_id: UUID,
    field_key: str,
    command: P2FieldConfirmCommand,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    """The PC checked the page and the extracted value is right: record the
    review without changing the value (the machine value stays effective)."""
    authorize_p2_any(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        human_principal=human_principal,
        authorization_client=authorization_client,
        permission_keys=_FIELD_UPDATE_PERMISSIONS,
    )
    _document_context(connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id)
    require_copy_in_use(connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id)
    if _pending_for(
        _pending_corrections(connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id),
        field_key=field_key, canonical_field_id=command.canonicalFieldId,
        source_fact_version=command.sourceFactVersion,
    ):
        raise HTTPException(status_code=409, detail=_PENDING_CORRECTION_DETAIL)
    confirmed = connection.execute(
        text(
            """
            UPDATE auditcore.journey_document_extracted_fields
            SET reviewed_by_actor_id=:actor_id, reviewed_at_utc=now(), updated_at_utc=now()
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id AND di_document_id=:document_id
              AND field_key=:field_key AND source_canonical_field_id=:canonical_field_id
              AND source_fact_version=:source_fact_version
            RETURNING field_key
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "document_id": document_id,
            "field_key": field_key,
            "canonical_field_id": command.canonicalFieldId,
            "source_fact_version": command.sourceFactVersion,
            "actor_id": human_principal.subject,
        },
    ).scalars().all()
    if not confirmed:
        raise HTTPException(status_code=409, detail=_field_missing_detail(
            connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id))
    note_facts_changed(
        connection, tenant_id=tenant_id, journey_id=journey_id, reason="FIELD_CONFIRMED",
    )
    return {"documentId": str(document_id), "fieldKey": field_key, "confirmed": True}


@router.patch("/documents/{document_id}/fields/{field_key}")
def patch_p2_document_field(
    tenant_id: str,
    journey_id: UUID,
    document_id: UUID,
    field_key: str,
    command: P2FieldCorrectionCommand,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    if command.fieldKey != field_key:
        raise HTTPException(
            status_code=422,
            detail="Field key in the path and correction payload must match.",
        )
    return correct_p2_document_field(
        tenant_id=tenant_id,
        journey_id=journey_id,
        document_id=document_id,
        command=command,
        human_principal=human_principal,
        authorization_client=authorization_client,
        connection=connection,
    )


def apply_p2_field_correction(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    document_id: UUID,
    field_key: str,
    canonical_field_id: str,
    source_fact_version: int,
    new_value: Any,
    actor_id: str,
    actor_role_code: str,
    remarks: str | None,
    change_reason: str = "CORRECTION",
) -> dict[str, Any]:
    """Write one field's corrected value: on the row it was read from and every other stage's
    copy, logged in the journey's change log. A person's correction (the endpoint below) and
    the DMS dumps' dates (uc03_p2_dms_dumps, change_reason DMS_SYNC, product owner 2026-11-21)
    go through here alike. Returns the field as it stood ("confidence", "previous", "documentType").
    The caller notes the facts changed."""
    context = _document_context(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        document_id=document_id,
    )
    require_copy_in_use(connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id)
    # Every stored copy of the value, the one last touched first. The table keeps a value per
    # stage, and a page whose stage changed after it was read has its value under the old stage
    # (and, read again, under both).
    copies = connection.execute(
        text(
            """
            SELECT evidence_id, source_document_type_key, field_key,
                   source_canonical_field_id, source_fact_version,
                   confidence_score, extracted_value, effective_value,
                   is_modified, stage_code
            FROM auditcore.journey_document_extracted_fields
            WHERE tenant_id=:tenant_id
              AND journey_id=:journey_id
              AND di_document_id=:document_id
              AND source_canonical_field_id=:canonical_field_id
              AND source_fact_version=:source_fact_version
              AND field_key=:field_key
            ORDER BY updated_at_utc DESC
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "document_id": document_id,
            "canonical_field_id": canonical_field_id,
            "source_fact_version": source_fact_version,
            "field_key": field_key,
        },
    ).mappings().all()
    field = copies[0] if copies else None
    if field is None:
        raise HTTPException(status_code=409, detail=_field_missing_detail(
            connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id))
    if _pending_for(
        _pending_corrections(connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id),
        field_key=field_key, canonical_field_id=canonical_field_id,
        source_fact_version=source_fact_version,
    ):
        raise HTTPException(status_code=409, detail=_PENDING_CORRECTION_DETAIL)

    confidence = (
        float(field["confidence_score"])
        if field["confidence_score"] is not None
        else None
    )
    # The machine (DI) value is immutable evidence: every correction writes a
    # new modified/effective value and carries the original extraction
    # forward unchanged, however many times the field is corrected.
    machine_value = field["extracted_value"]
    current_effective = (
        field["effective_value"]
        if field["effective_value"] is not None
        else machine_value
    )

    # Below 90% confidence a correction is self-serve. At or above it, a PC's
    # correction goes to a Team Lead to adjudicate, because overriding a value
    # DI was confident about is where a mistake hides.
    #
    # A Reviewer is the person brought in to do exactly that overriding -- the
    # role exists because an extraction above 90% can still be plainly wrong --
    # so the band does not apply to them and nothing is raised for anyone else
    # to approve (owner decision 2026-10-18). Nobody checks the Reviewer
    # afterwards, which is why every apply below writes the change log: that
    # trail, not a second approver, is what makes the change answerable for.
    # Every correction now applies at once (product owner 2026-10-30: "let
    # the PC do the changes ... let the changes go through and the task get
    # closed, with the Reviewer and TL being informed only"). A correction of
    # a value DI read at 90% or more used to wait for a Team Lead's approval
    # (FIELD_CORRECTION_REVIEW_P2): 236 waited, five were ever approved, and
    # the PC's own task kept coming back because the value had not changed.
    # The Team Lead and the Reviewer are informed instead: the journey's
    # activity records who changed what, from which value, at what confidence.
    # The correction goes onto the row the value was read from, under that row's own stage --
    # not the page's stage as the document screen has it. Where the two differed, the
    # correction was stored as a second row and the value as read stayed "not reviewed", so
    # the PC's manual verification task could never close (UTK-JI-261019-002, Suresh Kumar
    # Barik: two receipt dates corrected on 12 and 17 Nov, both tasks still open on 18 Nov).
    _apply_field_value(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        stage_code=str(field["stage_code"] or context["stage_code"]),
        document_id=document_id,
        evidence_id=field["evidence_id"],
        document_type_key=(
            field["source_document_type_key"]
            or context["document_type_key"]
        ),
        field_key=field_key,
        canonical_field_id=canonical_field_id,
        source_fact_version=source_fact_version,
        confidence_score=confidence,
        original_value=machine_value,
        new_value=new_value,
        actor_id=actor_id,
    )
    # A value already stored under two stages is corrected under both: one value on the page,
    # one answer, whichever copy a reader takes.
    for copy in copies[1:]:
        if copy["stage_code"] == field["stage_code"]:
            continue
        copy_confidence = float(copy["confidence_score"]) if copy["confidence_score"] is not None else None
        persist_reviewed_di_fields(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            stage_code=str(copy["stage_code"]),
            actor_id=actor_id,
            fields=[ReviewedDiField(
                document_id=document_id,
                evidence_id=copy["evidence_id"],
                source_canonical_field_id=canonical_field_id,
                source_document_type_key=copy["source_document_type_key"] or context["document_type_key"],
                field_key=field_key,
                source_fact_version=source_fact_version,
                extracted_value=copy["extracted_value"],
                modified_value=new_value,
                effective_value=new_value,
                is_modified=True,
                confidence_score=copy_confidence,
                confidence_scale="PERCENT" if copy_confidence is not None else None,
            )],
        )
    log_field_change(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        # The authoritative stage, not `_document_context`'s, which prefers
        # the nullable `business_stage` copy. The trail has to agree with
        # the reviewed marks and the resync guard, and those read the NOT
        # NULL capture column (RVW-AC-01).
        stage_code=(
            page_stage_code(
                connection,
                tenant_id=tenant_id,
                journey_id=journey_id,
                di_document_id=document_id,
            )
            or str(context["stage_code"])
        ),
        document_id=document_id,
        field_key=field_key,
        canonical_field_id=canonical_field_id,
        source_fact_version=source_fact_version,
        previous_value=json.dumps(current_effective),
        new_value=json.dumps(new_value),
        confidence_score=confidence,
        change_reason=change_reason,
        actor_id=actor_id,
        actor_role_code=actor_role_code,
        remarks=remarks,
    )
    return {"confidence": confidence, "previous": current_effective,
            "documentType": field["source_document_type_key"] or context["document_type_key"]}


@router.post("/documents/{document_id}/field-corrections")
def correct_p2_document_field(
    tenant_id: str,
    journey_id: UUID,
    document_id: UUID,
    command: P2FieldCorrectionCommand,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    access = authorize_p2_any(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        human_principal=human_principal,
        authorization_client=authorization_client,
        permission_keys=_FIELD_UPDATE_PERMISSIONS,
    )
    if future_date_verdict(command.fieldKey, command.newValue):
        # The same rule the review check applies to a reading: a date of something
        # that has already happened cannot be after today (2026-11-06: a gate pass
        # corrected to 2027-10-27 instead of 2026-10-27).
        raise HTTPException(
            status_code=422,
            detail=(f"{command.newValue} is after today ({programme_today().isoformat()}). "
                    "This date records something that has already happened; check the day and the year."),
        )
    reviewer = (access.operating_role or "").upper() == "REVIEWER"
    applied = apply_p2_field_correction(
        connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id,
        field_key=command.fieldKey, canonical_field_id=command.canonicalFieldId,
        source_fact_version=command.sourceFactVersion, new_value=command.newValue,
        actor_id=human_principal.subject,
        actor_role_code=access.operating_role or access.functional_role or "USER",
        remarks=(command.remarks or "").strip() or None,
    )
    confidence, current_effective = applied["confidence"], applied["previous"]
    if reviewer:
        # One information task for the Team Lead listing every value the
        # Reviewer corrected on this journey (product owner 2026-11-04).
        from audit_core.uc03_reviewer_corrections_task import (
            refresh_reviewer_corrections_task,
        )

        refresh_reviewer_corrections_task(connection, tenant_id=tenant_id, journey_id=journey_id)
    if not reviewer and not requires_pc_review(confidence):
        record_activity(
            connection, tenant_id=tenant_id, journey_id=journey_id, event_type="FIELD_CORRECTED_FOR_INFORMATION",
            subject_type="DOCUMENT", subject_id=str(document_id),
            details={"fieldKey": command.fieldKey, "previousValue": current_effective,
                     "newValue": command.newValue, "confidence": confidence,
                     "documentTypeKey": applied["documentType"],
                     "actorId": human_principal.subject,
                     "actorRole": access.operating_role or access.functional_role or "USER",
                     "remarks": (command.remarks or "").strip() or None,
                     "informed": ["TL", "REVIEWER"]},
        )
    note_facts_changed(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        reason="FIELD_CORRECTED",
    )
    return {
        "documentId": str(document_id),
        "fieldKey": command.fieldKey,
        "applied": True,
        "taskId": None,
    }


class P2LineItemChangeCommand(BaseModel):
    """One line of a table field changed, added or removed (2026-11-09)."""

    canonicalFieldId: str = Field(min_length=1, max_length=160)
    sourceFactVersion: int = Field(gt=0)
    operation: Literal["UPDATE", "ADD", "REMOVE"]
    # The line's position as the person saw it; for ADD, where to insert
    # (none: at the end).
    rowIndex: int | None = Field(default=None, ge=0, le=MAX_ROWS)
    # The line as the person saw it (UPDATE / REMOVE): the change is refused
    # when the line at rowIndex is no longer this one.
    expectedRow: dict[str, Any] | None = None
    # The new line (UPDATE / ADD).
    row: dict[str, Any] | None = None
    remarks: str | None = Field(default=None, max_length=2000)


def _table_field_type(di_type: str | None, field_key: str) -> str | None:
    for meta in get_registry().di_fields(str(di_type or "")):
        if str(meta.get("key")) == field_key:
            return str(meta.get("type") or "") or None
    return None


@router.post("/documents/{document_id}/fields/{field_key}/rows")
def change_p2_document_line_item(
    tenant_id: str,
    journey_id: UUID,
    document_id: UUID,
    field_key: str,
    command: P2LineItemChangeCommand,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    """Correct one line of a table field (an NDC's charges and payments, a
    ledger's vouchers, an invoice's lines) without retyping the table. The new
    table is written through the ordinary correction, so who may do it, the
    change log, the TL / Reviewer information and the re-check are the same as
    for any other field."""
    authorize_p2_any(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        human_principal=human_principal,
        authorization_client=authorization_client,
        permission_keys=_FIELD_UPDATE_PERMISSIONS,
    )
    context = _document_context(connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id)
    require_copy_in_use(connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id)
    field = connection.execute(
        text(
            """
            SELECT source_document_type_key, extracted_value, effective_value
            FROM auditcore.journey_document_extracted_fields
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id AND di_document_id=:document_id
              AND source_canonical_field_id=:canonical_field_id
              AND source_fact_version=:source_fact_version AND field_key=:field_key
            ORDER BY updated_at_utc DESC
            LIMIT 1
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "document_id": document_id,
            "canonical_field_id": command.canonicalFieldId,
            "source_fact_version": command.sourceFactVersion,
            "field_key": field_key,
        },
    ).mappings().one_or_none()
    if field is None:
        raise HTTPException(status_code=409, detail=_field_missing_detail(
            connection, tenant_id=tenant_id, journey_id=journey_id, document_id=document_id))
    di_type = field["source_document_type_key"] or context["document_type_key"]
    current = field["effective_value"] if field["effective_value"] is not None else field["extracted_value"]
    if not is_table_field(_table_field_type(di_type, field_key), current):
        raise HTTPException(status_code=422, detail="This value is not a table; correct it as a whole.")
    rows = parse_rows(current) or []
    try:
        new_rows, before, after = apply_row_change(
            rows,
            operation=command.operation,
            row_index=command.rowIndex,
            expected_row=command.expectedRow,
            row=command.row,
        )
    except RowConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RowChangeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    for key, cell in (after or {}).items():
        if future_date_verdict(key, cell):
            raise HTTPException(
                status_code=422,
                detail=(f"{cell} is after today ({programme_today().isoformat()}). "
                        "This date records something that has already happened; check the day and the year."),
            )

    position =(command.rowIndex if command.rowIndex is not None else len(rows)) + 1
    what = {"UPDATE": "corrected", "ADD": "added", "REMOVE": "removed"}[command.operation]
    note = (command.remarks or "").strip()
    result = correct_p2_document_field(
        tenant_id=tenant_id,
        journey_id=journey_id,
        document_id=document_id,
        command=P2FieldCorrectionCommand(
            canonicalFieldId=command.canonicalFieldId,
            fieldKey=field_key,
            sourceFactVersion=command.sourceFactVersion,
            newValue=new_rows,
            remarks=f"Line {position} {what}" + (f": {note}" if note else ""),
        ),
        human_principal=human_principal,
        authorization_client=authorization_client,
        connection=connection,
    )
    record_activity(
        connection, tenant_id=tenant_id, journey_id=journey_id, event_type="LINE_ITEM_CHANGED",
        subject_type="DOCUMENT", subject_id=str(document_id),
        details={"fieldKey": field_key, "documentTypeKey": di_type, "operation": command.operation,
                 "line": position, "before": before, "after": after,
                 "actorId": human_principal.subject, "remarks": note or None},
    )
    return {**result, "operation": command.operation, "line": position, "rows": new_rows}

