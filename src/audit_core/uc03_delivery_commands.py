from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Connection, Engine, text

from audit_core.db import set_tenant_context
from audit_core.dependencies import get_connection, get_engine, get_human_principal
from audit_core.errors import AuditCoreError, ConflictError, NotFoundError
from audit_core.idempotency import execute_idempotent_json_command
from audit_core.observability import get_correlation_id
from audit_core.security import HumanPrincipal
from audit_core.security_authorization import (
    SecurityAuthorizationClient,
    get_security_authorization_client,
)
from audit_core.uc03_booking_commands import (
    _aggregate_lock,
    _authorize_security,
    _journey_context,
    _parse_if_match,
    _require_expected_version,
    _set_etag,
)
from audit_core.uc03_finding_classification import resolve_classification
from audit_core.uc03_requirement_satisfaction import resolve_requirement_satisfaction
from audit_core.workflow import complete_workflow_task, create_workflow_task

router = APIRouter(
    prefix="/v1/tenants/{tenant_id}/journeys/{journey_id}/delivery",
    tags=["uc03-delivery"],
)

_BOOKING_INCOMPLETE_RULE = "WF_BOOKING_INCOMPLETE_AT_DELIVERY_START"
_DELIVERY_AUDIT_INCOMPLETE_RULE = "WF_DELIVERY_COMPLETED_WITH_AUDIT_INCOMPLETE"
_NOT_INTIMATED_RULE = "DL_NOT_INTIMATED"
_VIN_RULE = "DL_VIN_RECONCILIATION"
_VIN_EVALUATOR = "EXACT_COMPARABLE_IDENTIFIER_V1"
# PAY_UNVERIFIED_RECEIPT was retired as a standalone rule_code -- the
# unverified-payment check below now raises under PAYMENT_BANK_UNMATCHED's
# own per-payment rule_key instead (see the call site), since both checked
# the exact same underlying fact (no VERIFIED payment_verification_events
# row). uc03_finding_routing.py's classification tables still recognize the
# retired rule_key so historical findings raised under it keep classifying
# correctly.


class DeliveryCommandResponse(BaseModel):
    journeyId: UUID
    stage: Literal["DELIVERY"] = "DELIVERY"
    businessStatus: str
    auditState: str
    auditStatus: str
    aggregateVersion: int
    latestActivityAtUtc: datetime
    eventId: UUID
    raisedFlagIds: list[UUID] = Field(default_factory=list)


class DeliveryIntimationCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: Literal["YES", "NO"]
    reason: str | None = Field(default=None, max_length=4000)
    intimatedAtUtc: datetime | None = None

    @model_validator(mode="after")
    def require_reason_for_no(self):
        if self.answer == "NO" and not (self.reason or "").strip():
            raise ValueError("reason is required when Delivery Intimated is No")
        return self


class DeliveryVehicleObservationCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vin: str | None = Field(default=None, max_length=120)
    chassisNumber: str | None = Field(default=None, max_length=120)
    sourceEvidenceId: UUID | None = None

    @model_validator(mode="after")
    def require_identifier(self):
        if not (self.vin or "").strip() and not (self.chassisNumber or "").strip():
            raise ValueError("vin or chassisNumber is required")
        return self


class DeliveryIntimationResponse(BaseModel):
    journeyId: UUID
    answer: Literal["YES", "NO", "UNANSWERED"]
    reason: str | None
    aggregateVersion: int
    eventId: UUID
    flagId: UUID | None = None


class DeliveryVehicleObservationResponse(BaseModel):
    journeyId: UUID
    observedVin: str | None
    observedChassisNumber: str | None
    expectedVin: str | None
    expectedChassisNumber: str | None
    reconciliationStatus: Literal[
        "NOT_EVALUATED", "MATCH", "MISMATCH", "REVIEW_REQUIRED"
    ]
    evaluatorKey: str | None
    aggregateVersion: int
    eventId: UUID
    flagId: UUID | None = None


def _delivery_state(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    for_update: bool = False,
):
    lock_clause = " FOR UPDATE" if for_update else ""
    return connection.execute(
        text(
            """
            SELECT journey_id, business_status, closure_disposition,
                   audit_state, audit_status, first_started_at_utc,
                   business_completed_at_utc, capture_completed_at_utc,
                   latest_activity_at_utc, version_no
            FROM auditcore.journey_stage_states
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
              AND stage_code='DELIVERY'
            """
            + lock_clause
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).mappings().one_or_none()


def _booking_state(connection: Connection, *, tenant_id: str, journey_id: UUID):
    return connection.execute(
        text(
            """
            SELECT business_status, closure_disposition, audit_state, audit_status,
                   version_no
            FROM auditcore.journey_stage_states
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
              AND stage_code='BOOKING'
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).mappings().one_or_none()


def _append_delivery_event(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    event_type: str,
    source_kind: Literal["HUMAN", "MACHINE", "SOURCE_SYSTEM"],
    actor_id: str | None,
    actor_role_snapshot: str | None,
    idempotency_key: str | None,
    correlation_id: str | None,
    safe_payload: dict[str, Any],
    aggregate_version: int,
) -> UUID:
    return connection.execute(
        text(
            """
            INSERT INTO auditcore.journey_workflow_events (
                tenant_id, journey_id, stage_code, event_type, source_kind,
                actor_id, actor_role_snapshot, idempotency_key, correlation_id,
                safe_payload, occurred_at_utc, aggregate_version
            ) VALUES (
                :tenant_id, :journey_id, 'DELIVERY', :event_type, :source_kind,
                :actor_id, :actor_role, :idempotency_key, :correlation_id,
                CAST(:safe_payload AS jsonb), now(), :aggregate_version
            )
            RETURNING event_id
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "event_type": event_type,
            "source_kind": source_kind,
            "actor_id": actor_id,
            "actor_role": actor_role_snapshot,
            "idempotency_key": idempotency_key,
            "correlation_id": correlation_id,
            "safe_payload": json.dumps(safe_payload, default=str),
            "aggregate_version": aggregate_version,
        },
    ).scalar_one()


def _set_stage_flag_status(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    stage_code: str,
) -> None:
    connection.execute(
        text(
            """
            UPDATE auditcore.journey_stage_states
            SET audit_status='FLAGS_RAISED', updated_at_utc=now()
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
              AND stage_code=:stage_code
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "stage_code": stage_code,
        },
    )


def _ensure_self_serve_task(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    finding_id: UUID,
    rule_key: str,
    stage_code: str,
    severity: str,
    correlation_id: str,
    task_payload_extra: dict[str, Any] | None,
) -> None:
    """Backfill a self-serve Task for a still-open finding that has none.

    A real gap for any finding raised before this rule's task-spawning
    branch existed (or before its own producer started passing a richer
    ``task_payload_extra``) -- without this, re-raising the same duplicate
    finding on every subsequent trigger leaves a PC with only the Finding
    to click through to, which routes to Audit Review and offers no fix
    action for a self-serve gap by v1.1 design ("a PC never opens a
    Finding"). Self-healing: only creates one when none is currently open,
    so this converges to exactly one live Task per finding regardless of
    how many times the underlying rule re-evaluates.
    """
    row = connection.execute(
        text(
            "SELECT finding_class, finding_status FROM auditcore.audit_findings "
            "WHERE tenant_id=:tenant_id AND audit_finding_id=:fid"
        ),
        {"tenant_id": tenant_id, "fid": finding_id},
    ).mappings().one_or_none()
    if row is None or row["finding_status"] not in {"OPEN", "ACKNOWLEDGED"}:
        return
    if row["finding_class"] not in {"DATA_GAP", "DOCUMENT_GAP"}:
        return

    open_task_count = connection.execute(
        text(
            """
            SELECT count(*) FROM auditcore.workflow_tasks
            WHERE tenant_id=:tenant_id AND related_finding_id=:fid
              AND task_status NOT IN ('COMPLETED', 'CANCELLED', 'FAILED', 'DEAD_LETTER')
            """
        ),
        {"tenant_id": tenant_id, "fid": finding_id},
    ).scalar_one()
    if open_task_count > 0:
        return

    round_no = connection.execute(
        text(
            "SELECT count(*) FROM auditcore.workflow_tasks "
            "WHERE tenant_id=:tenant_id AND related_finding_id=:fid"
        ),
        {"tenant_id": tenant_id, "fid": finding_id},
    ).scalar_one()
    create_workflow_task(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        workflow_type="UC03_SELF_SERVE_FINDING",
        process_area=stage_code,
        task_type="AUTO_SELF_SERVE",
        assigned_role_code="PC",
        related_finding_id=finding_id,
        severity=severity,
        task_payload={
            "ruleKey": rule_key,
            "findingId": str(finding_id),
            **(task_payload_extra or {}),
        },
        effect_key=f"task:{finding_id}:round:{round_no}",
        correlation_id=correlation_id,
    )


_VEHICLE_PHOTOS_TASK_TYPE = "DELIVERY_VEHICLE_PHOTOS_MISSING"


def _ensure_vehicle_photos_task(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    requirements: list[dict[str, Any]],
    audit_documents: list[dict[str, Any]],
    correlation_id: str,
) -> None:
    """Direct product ask (2026-09-24): once every REQUIRED Delivery document
    is in hand, a PC still needs proof of the vehicle itself -- a photo, or
    failing that a manually-entered VIN (record_delivery_vehicle_observation).
    Deliberately independent of _delivery_audit_gaps: that function now reads
    the same canonical resolve_requirement_satisfaction() this one already
    matches (both against document_capture_v2_documents/
    journey_document_requirements, not the dead journey_document_assessments
    declaration table this comment used to warn about -- see
    _delivery_audit_gaps's own comment for when that was fixed). Kept as two
    separate checks anyway since they ask two genuinely different questions
    (documents present vs. vehicle proof present), not because one reads
    stale data. Reuses the exact same document_capture_v2_documents/
    journey_document_requirements data the Delivery capture screen's own
    checklist already computes (requirements/audit_documents passed in by the
    caller), not a new parallel source of truth. Self-healing like
    _ensure_self_serve_task above: converges to exactly one open task.
    """
    required_keys = {
        str(r["requirement_key"])
        for r in requirements
        if str(r.get("requirement_level")) == "REQUIRED"
        and str(r.get("requirement_status") or "").upper() != "NOT_APPLICABLE"
    }
    if not required_keys:
        return
    satisfied_keys = {
        str(doc["requirement_key"])
        for doc in audit_documents
        if doc.get("requirement_key")
        and str(doc.get("capture_status", "")).upper() == "CLASSIFIED"
    }
    if not required_keys.issubset(satisfied_keys):
        return

    from audit_core.uc03_delivery_vehicle_photos import vehicle_photos_uploaded

    if vehicle_photos_uploaded(connection, tenant_id=tenant_id, journey_id=journey_id):
        return

    existing_tasks = connection.execute(
        text(
            """
            SELECT
                count(*) FILTER (
                    WHERE task_status NOT IN ('COMPLETED', 'CANCELLED', 'FAILED', 'DEAD_LETTER')
                ) AS open_count,
                count(*) AS total_count
            FROM auditcore.workflow_tasks
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id AND task_type=:task_type
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id, "task_type": _VEHICLE_PHOTOS_TASK_TYPE},
    ).mappings().one()
    if existing_tasks["open_count"] > 0:
        return

    create_workflow_task(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        workflow_type="UC03_DELIVERY_VEHICLE_PHOTOS",
        process_area="DELIVERY",
        task_type=_VEHICLE_PHOTOS_TASK_TYPE,
        assigned_role_code="PC",
        severity="HIGH",
        task_payload={
            "instruction": (
                "All required Delivery documents are captured, but no vehicle "
                "photos have been uploaded. Confirm delivery intimation first: "
                "if the delivery was intimated, upload vehicle photos; if not, "
                "record the vehicle's VIN manually under Vehicle details."
            ),
        },
        effect_key=f"vehicle-photos-task:{journey_id}:round:{existing_tasks['total_count']}",
        correlation_id=correlation_id,
    )


def _complete_open_vehicle_photos_task(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    actor_id: str,
) -> None:
    """Called from both resolution paths (vehicle-photo upload and manual
    VIN observation) so the PC never has to separately click Complete on a
    task whose underlying condition they've already resolved.
    """
    task_id = connection.execute(
        text(
            """
            SELECT workflow_task_id FROM auditcore.workflow_tasks
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id AND task_type=:task_type
              AND task_status NOT IN ('COMPLETED', 'CANCELLED', 'FAILED', 'DEAD_LETTER')
            ORDER BY created_at_utc DESC
            LIMIT 1
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id, "task_type": _VEHICLE_PHOTOS_TASK_TYPE},
    ).scalar_one_or_none()
    if task_id is not None:
        complete_workflow_task(
            connection, tenant_id=tenant_id, workflow_task_id=task_id, actor_id=actor_id,
        )


def _machine_flag(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    stage_code: Literal["BOOKING", "DELIVERY"],
    rule_key: str,
    finding_type: str,
    severity: Literal["INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL"],
    title: str,
    description: str | None,
    correlation_id: str,
    safe_payload: dict[str, Any],
    blocking_completion: bool = False,
    task_payload_extra: dict[str, Any] | None = None,
) -> UUID:
    existing = connection.execute(
        text(
            """
            SELECT audit_finding_id
            FROM auditcore.audit_findings
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
              AND stage_code=:stage_code AND rule_key=:rule_key
              AND finding_status <> 'VOIDED'
            ORDER BY created_at_utc DESC, audit_finding_id DESC
            LIMIT 1
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "stage_code": stage_code,
            "rule_key": rule_key,
        },
    ).scalar_one_or_none()
    if existing is not None:
        _set_stage_flag_status(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            stage_code=stage_code,
        )
        _ensure_self_serve_task(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            finding_id=existing,
            rule_key=rule_key,
            stage_code=stage_code,
            severity=severity,
            correlation_id=correlation_id,
            task_payload_extra=task_payload_extra,
        )
        return existing

    routing = resolve_classification(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        rule_key=rule_key,
        finding_type_code=finding_type,
        severity=severity,
    )
    finding_id = connection.execute(
        text(
            """
            INSERT INTO auditcore.audit_findings (
                tenant_id, journey_id, finding_type_code, severity,
                finding_status, title, description, created_by_actor_id,
                correlation_id, stage_code, origin_kind, origin_actor_id,
                origin_role_snapshot, rule_key, blocking_completion,
                finding_class, owner_role_code, sla_due_at_utc
            ) VALUES (
                :tenant_id, :journey_id, :finding_type, :severity,
                'OPEN', :title, :description, NULL,
                :correlation_id, :stage_code, 'MACHINE', NULL,
                'SYSTEM', :rule_key, :blocking_completion,
                :finding_class, :owner_role_code, :sla_due_at_utc
            )
            RETURNING audit_finding_id
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "finding_type": finding_type,
            "severity": severity,
            "title": title,
            "description": description,
            "correlation_id": correlation_id,
            "stage_code": stage_code,
            "rule_key": rule_key,
            "blocking_completion": blocking_completion,
            **routing,
        },
    ).scalar_one()
    connection.execute(
        text(
            """
            INSERT INTO auditcore.audit_finding_events (
                tenant_id, audit_finding_id, journey_id, stage_code,
                event_type, actor_id, actor_role_snapshot,
                safe_payload, correlation_id
            ) VALUES (
                :tenant_id, :finding_id, :journey_id, :stage_code,
                'RAISED', NULL, 'SYSTEM', CAST(:payload AS jsonb),
                :correlation_id
            )
            """
        ),
        {
            "tenant_id": tenant_id,
            "finding_id": finding_id,
            "journey_id": journey_id,
            "stage_code": stage_code,
            "payload": json.dumps({"originKind": "MACHINE", "ruleKey": rule_key, **safe_payload}, default=str),
            "correlation_id": correlation_id,
        },
    )
    # v1.1 design: "a PC never opens a Finding" -- a self-serve gap (DATA_GAP/
    # DOCUMENT_GAP) auto-spawns a Task for PC the instant it's raised, no TL
    # step, since PC no longer has a RESOLVE path directly on the finding.
    # Role-only assignment (no specific actor): _responsible_pc_actor (the
    # lookup TL's own Take-Action path uses) only resolves for BOOKING stage
    # today, and would raise outright with no submitter recorded yet for a
    # Delivery-stage finding -- role-only lets any PC with business-scope
    # access claim it instead of failing finding creation over an assignee
    # that doesn't exist yet.
    if routing.get("finding_class") in {"DATA_GAP", "DOCUMENT_GAP"}:
        create_workflow_task(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            workflow_type="UC03_SELF_SERVE_FINDING",
            process_area=stage_code,
            task_type="AUTO_SELF_SERVE",
            assigned_role_code="PC",
            related_finding_id=finding_id,
            severity=severity,
            task_payload={
                "ruleKey": rule_key,
                "findingId": str(finding_id),
                **(task_payload_extra or {}),
            },
            effect_key=f"task:{finding_id}:round:0",
            correlation_id=correlation_id,
        )
    _set_stage_flag_status(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        stage_code=stage_code,
    )
    return finding_id


def _booking_outstanding_snapshot(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
) -> list[dict[str, Any]]:
    rows = connection.execute(
        text(
            """
            SELECT jdr.requirement_key, jdr.requirement_status,
                   COALESCE(jda.answer, 'UNANSWERED') AS answer
            FROM auditcore.journey_document_requirements jdr
            LEFT JOIN auditcore.journey_document_assessments jda
              ON jda.tenant_id=jdr.tenant_id
             AND jda.journey_id=jdr.journey_id
             AND jda.stage_code='BOOKING'
             AND jda.requirement_key=jdr.requirement_key
            WHERE jdr.tenant_id=:tenant_id AND jdr.journey_id=:journey_id
              AND upper(jdr.process_area)='BOOKING'
              AND jdr.requirement_status <> 'NOT_APPLICABLE'
              AND (
                    jdr.requirement_status <> 'SATISFIED'
                    OR COALESCE(jda.answer, 'UNANSWERED')='UNANSWERED'
              )
            ORDER BY jdr.requirement_key
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).mappings().all()
    return [dict(row) for row in rows]


def _upsert_delivery_business_record(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    business_status: str,
    actor_id: str,
    completed: bool,
) -> None:
    label = {
        "DELIVERY_STARTED": "Delivery Started",
        "DELIVERY_IN_PROGRESS": "Delivery In Progress",
        "DELIVERY_COMPLETED": "Delivery Completed",
    }[business_status]
    delivery_id = connection.execute(
        text(
            """
            INSERT INTO auditcore.deliveries (
                tenant_id, journey_id, actual_delivery_status_code,
                status_label_snapshot, actual_delivered_at, status_source,
                recorded_by_actor_id
            ) VALUES (
                :tenant_id, :journey_id, :status_code,
                :status_label,
                CASE WHEN :completed THEN now() ELSE NULL END,
                'OPERATIONAL_INPUT', :actor_id
            )
            ON CONFLICT (tenant_id, journey_id) DO UPDATE SET
                actual_delivery_status_code=EXCLUDED.actual_delivery_status_code,
                status_label_snapshot=EXCLUDED.status_label_snapshot,
                actual_delivered_at=CASE
                    WHEN :completed THEN COALESCE(auditcore.deliveries.actual_delivered_at, now())
                    ELSE auditcore.deliveries.actual_delivered_at
                END,
                status_source='OPERATIONAL_INPUT',
                recorded_by_actor_id=:actor_id,
                updated_at_utc=now(),
                version_no=auditcore.deliveries.version_no+1
            RETURNING delivery_id
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "status_code": business_status,
            "status_label": label,
            "actor_id": actor_id,
            "completed": completed,
        },
    ).scalar_one()
    previous = connection.execute(
        text(
            """
            SELECT actual_delivery_status_code
            FROM auditcore.delivery_status_history
            WHERE tenant_id=:tenant_id AND delivery_id=:delivery_id
            ORDER BY recorded_at_utc DESC, delivery_status_history_id DESC
            LIMIT 1
            """
        ),
        {"tenant_id": tenant_id, "delivery_id": delivery_id},
    ).scalar_one_or_none()
    if previous == business_status:
        return
    connection.execute(
        text(
            """
            INSERT INTO auditcore.delivery_status_history (
                tenant_id, delivery_id, journey_id,
                actual_delivery_status_code, status_label_snapshot,
                actual_delivered_at, status_source, recorded_by_actor_id
            ) VALUES (
                :tenant_id, :delivery_id, :journey_id,
                :status_code, :status_label,
                CASE WHEN :completed THEN now() ELSE NULL END,
                'OPERATIONAL_INPUT', :actor_id
            )
            """
        ),
        {
            "tenant_id": tenant_id,
            "delivery_id": delivery_id,
            "journey_id": journey_id,
            "status_code": business_status,
            "status_label": label,
            "actor_id": actor_id,
            "completed": completed,
        },
    )


def _delivery_response(row, *, event_id: UUID, flags: list[UUID]) -> dict[str, Any]:
    return DeliveryCommandResponse(
        journeyId=row["journey_id"],
        businessStatus=row["business_status"],
        auditState=row["audit_state"],
        auditStatus=row["audit_status"],
        aggregateVersion=int(row["version_no"]),
        latestActivityAtUtc=row["latest_activity_at_utc"],
        eventId=event_id,
        raisedFlagIds=flags,
    ).model_dump(mode="json")


def _require_delivery_mutable(state) -> None:
    if state is None:
        raise ConflictError(
            error_code="VAC-CONFLICT-004",
            title="Delivery has not started",
            detail="Start Delivery before recording Delivery audit work.",
        )


def _material_delivery_activity(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    next_version: int,
) -> None:
    connection.execute(
        text(
            """
            UPDATE auditcore.journey_stage_states
            SET business_status=CASE
                    WHEN business_status='DELIVERY_STARTED' THEN 'DELIVERY_IN_PROGRESS'
                    ELSE business_status
                END,
                audit_state=CASE
                    WHEN audit_state='NOT_STARTED' THEN 'IN_PROGRESS'
                    ELSE audit_state
                END,
                latest_activity_at_utc=now(), updated_at_utc=now(),
                version_no=:version
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
              AND stage_code='DELIVERY'
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id, "version": next_version},
    )
    state = _delivery_state(connection, tenant_id=tenant_id, journey_id=journey_id)
    if state is not None and state["business_status"] == "DELIVERY_IN_PROGRESS":
        _upsert_delivery_business_record(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            business_status="DELIVERY_IN_PROGRESS",
            actor_id="SYSTEM",
            completed=False,
        )


def _normalize_identifier(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = re.sub(r"[^A-Z0-9]", "", value.upper())
    return normalized or None


def _vin_reconciliation(
    *,
    expected_vin: str | None,
    expected_chassis: str | None,
    observed_vin: str | None,
    observed_chassis: str | None,
) -> str:
    pairs = [
        (_normalize_identifier(expected_vin), _normalize_identifier(observed_vin)),
        (_normalize_identifier(expected_chassis), _normalize_identifier(observed_chassis)),
    ]
    comparable: list[tuple[str, str]] = []
    for expected, observed in pairs:
        if expected and observed and len(expected) == len(observed):
            comparable.append((expected, observed))
    if not comparable:
        return "REVIEW_REQUIRED"
    if any(expected != observed for expected, observed in comparable):
        return "MISMATCH"
    return "MATCH"


def vin_reconciliation_review_required(
    connection: Connection, *, tenant_id: str, journey_id: UUID,
) -> bool:
    """Whether journey_delivery_audit_facts.vin_reconciliation_status is
    still REVIEW_REQUIRED (never resolved to MATCH/MISMATCH) -- the one
    real "rule/materializer outcome" example from the approved unification
    plan that already has an exact signal (see _vin_reconciliation, whose
    output is written to that column). Used by
    uc03_delivery_capture_v2.submit_delivery_capture_v2's completion gate;
    _delivery_audit_gaps reads the same column inline for its own,
    separate physical-delivery-completion gap list.
    """
    status = connection.execute(
        text(
            """
            SELECT vin_reconciliation_status
            FROM auditcore.journey_delivery_audit_facts
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).scalar_one_or_none()
    return status == "REVIEW_REQUIRED"


def _delivery_audit_gaps(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    correlation_id: str,
) -> tuple[list[str], list[UUID]]:
    gaps: list[str] = []
    flags: list[UUID] = []

    facts = connection.execute(
        text(
            """
            SELECT intimation_answer, non_intimation_reason,
                   vin_reconciliation_status
            FROM auditcore.journey_delivery_audit_facts
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).mappings().one_or_none()
    if facts is None or facts["intimation_answer"] == "UNANSWERED":
        gaps.append("DELIVERY_INTIMATION_UNANSWERED")
    elif facts["intimation_answer"] == "NO":
        flags.append(
            _machine_flag(
                connection,
                tenant_id=tenant_id,
                journey_id=journey_id,
                stage_code="DELIVERY",
                rule_key=_NOT_INTIMATED_RULE,
                finding_type="DELIVERY_NOT_INTIMATED",
                severity="HIGH",
                title="Delivery was not intimated",
                description=facts["non_intimation_reason"],
                correlation_id=correlation_id,
                safe_payload={},
            )
        )
    if facts is not None and facts["vin_reconciliation_status"] == "REVIEW_REQUIRED":
        gaps.append("VIN_RECONCILIATION_REVIEW_REQUIRED")

    # Confirmed live (2026-09-24): this used to LEFT JOIN
    # journey_document_assessments for a PC-declared Yes/No/Unanswered
    # "answer" per requirement -- a table the current Unified Capture v2
    # flow never writes to (no PC has ever actually answered one in
    # practice), so every REQUIRED requirement always came back
    # UNANSWERED regardless of whether the document was genuinely
    # uploaded. Replaced with the one canonical, live-computed
    # satisfaction fact every other consumer now reads too -- see
    # uc03_requirement_satisfaction.py's own module docstring for the
    # full list of what this was duplicating.
    satisfaction = resolve_requirement_satisfaction(
        connection, tenant_id=tenant_id, journey_id=journey_id, stage_code="DELIVERY",
    )
    for requirement_key, result in satisfaction.items():
        if result.requirement_level != "REQUIRED" or result.satisfied:
            continue
        gaps.append(f"DOCUMENT_MISSING:{requirement_key}")

    unverified_payments = connection.execute(
        text(
            """
            SELECT p.payment_id
            FROM auditcore.payments p
            WHERE p.tenant_id=:tenant_id AND p.journey_id=:journey_id
              AND NOT EXISTS (
                    SELECT 1
                    FROM auditcore.payment_verification_events pve
                    WHERE pve.tenant_id=p.tenant_id
                      AND pve.payment_id=p.payment_id
                      AND pve.verification_result='VERIFIED'
              )
            ORDER BY p.payment_id
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).scalars().all()
    if unverified_payments:
        gaps.append("PAYMENT_VERIFICATION_INCOMPLETE")
        # Consolidated onto PAYMENT_BANK_UNMATCHED's own per-payment rule_key
        # (uc03_payment_reconciliation.py::_raise_flag) rather than a
        # separate PAY_UNVERIFIED_RECEIPT finding for the same underlying
        # fact -- _record_verification is the only path that ever clears
        # "unverified", so a payment failing this check either already has
        # an open PAYMENT_BANK_UNMATCHED:{payment_id} finding (reconciliation
        # already ran) or gets one raised here for the first time (it never
        # ran yet, e.g. no reconciliation-trigger document has synced). Both
        # cases now land under one rule instead of two.
        for payment_id in unverified_payments:
            flags.append(
                _machine_flag(
                    connection,
                    tenant_id=tenant_id,
                    journey_id=journey_id,
                    stage_code="DELIVERY",
                    rule_key=f"PAYMENT_BANK_UNMATCHED:{payment_id}",
                    finding_type="PAYMENT_UNVERIFIED",
                    severity="HIGH",
                    title="Delivery payment not verified",
                    description=(
                        "This payment does not have a VERIFIED realization event -- "
                        "confirm it against a bank statement before completing Delivery."
                    ),
                    correlation_id=correlation_id,
                    safe_payload={"paymentId": str(payment_id)},
                    blocking_completion=True,
                )
            )

    return gaps, list(dict.fromkeys(flags))


def _start_delivery_core(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    actor_id: str,
    actor_role: str,
    idempotency_key: str,
    correlation_id: str,
) -> dict[str, Any]:
    """Create Delivery's journey_stage_states row, business record,
    DELIVERY_STARTED event, and the same 'Booking incomplete at Delivery
    start' flag start_delivery always raised.

    Shared by two callers: the explicit POST /start endpoint below (a human
    action, hard-conflicts if Delivery already exists) and the unified
    capture screen's auto-start-on-first-relevant-document path
    (uc03_unified_document_capture.py -- silently idempotent if Delivery
    already exists). This function itself assumes Delivery does NOT yet
    exist and unconditionally creates it; the caller is responsible for the
    aggregate lock, checking whether Delivery already exists, and deciding
    what "already exists" should mean for its own caller (a real conflict
    vs. a silent no-op).
    """
    booking = _booking_state(connection, tenant_id=tenant_id, journey_id=journey_id)
    if booking is None:
        raise ConflictError(
            error_code="VAC-CONFLICT-004",
            title="Booking has not started",
            detail="A Booking stage must exist before Delivery can start.",
        )
    if booking["business_status"] in {"BOOKING_CANCELLED", "DUPLICATE_BOOKING"}:
        raise ConflictError(
            error_code="VAC-CONFLICT-004",
            title="Delivery sequence conflict",
            detail="Delivery cannot start for a cancelled or duplicate Booking.",
        )
    if (
        booking["business_status"] == "BOOKING_CLOSED"
        and booking["closure_disposition"] != "PROCEED_TO_DELIVERY"
    ):
        raise ConflictError(
            error_code="VAC-CONFLICT-004",
            title="Delivery sequence conflict",
            detail="This Booking was closed without Delivery.",
        )

    connection.execute(
        text(
            """
            INSERT INTO auditcore.journey_stage_states (
                tenant_id, journey_id, stage_code, business_status,
                audit_state, audit_status, first_started_at_utc,
                latest_activity_at_utc, version_no
            ) VALUES (
                :tenant_id, :journey_id, 'DELIVERY', 'DELIVERY_STARTED',
                'NOT_STARTED', 'NOT_EVALUATED', now(), now(), 1
            )
            RETURNING journey_id, business_status, audit_state, audit_status,
                      latest_activity_at_utc, version_no
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).mappings().one()
    _upsert_delivery_business_record(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        business_status="DELIVERY_STARTED",
        actor_id=actor_id,
        completed=False,
    )
    event_id = _append_delivery_event(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        event_type="DELIVERY_STARTED",
        source_kind="HUMAN",
        actor_id=actor_id,
        actor_role_snapshot=actor_role,
        idempotency_key=idempotency_key,
        correlation_id=correlation_id,
        safe_payload={"bookingBusinessStatus": booking["business_status"]},
        aggregate_version=1,
    )
    flags: list[UUID] = []
    if not (
        booking["business_status"] == "BOOKING_CLOSED"
        and booking["closure_disposition"] == "PROCEED_TO_DELIVERY"
    ):
        outstanding = _booking_outstanding_snapshot(
            connection, tenant_id=tenant_id, journey_id=journey_id
        )
        flag_id = _machine_flag(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            stage_code="BOOKING",
            rule_key=_BOOKING_INCOMPLETE_RULE,
            finding_type="BOOKING_PREREQUISITES_INCOMPLETE_AT_DELIVERY",
            severity="HIGH",
            title="Booking prerequisites incomplete at Delivery Start",
            description="Delivery was started while Booking remained incomplete. Delivery progression was recorded and continues.",
            correlation_id=correlation_id,
            safe_payload={"outstanding": outstanding},
        )
        flags.append(flag_id)
        _append_delivery_event(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            event_type="FLAG_RAISED",
            source_kind="MACHINE",
            actor_id=None,
            actor_role_snapshot="SYSTEM",
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            safe_payload={"findingId": str(flag_id), "ruleKey": _BOOKING_INCOMPLETE_RULE},
            aggregate_version=1,
        )
    refreshed = _delivery_state(connection, tenant_id=tenant_id, journey_id=journey_id)
    return _delivery_response(refreshed, event_id=event_id, flags=flags)


def ensure_delivery_started(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    actor_id: str,
    actor_role: str,
    correlation_id: str,
) -> bool:
    """Idempotently start Delivery if it hasn't started yet -- the unified
    capture screen's auto-start path (uc03_unified_document_capture.py),
    triggered by the first document that classifies as Delivery-relevant
    rather than by a human clicking Start Delivery. Returns True if this
    call actually started Delivery, False if it already existed or the
    Booking's own state makes it invalid to start (matching
    _start_delivery_core's own guards) -- either way the caller proceeds
    without treating either outcome as an error.
    """
    _aggregate_lock(connection, tenant_id=tenant_id, journey_id=journey_id)
    state = _delivery_state(
        connection, tenant_id=tenant_id, journey_id=journey_id, for_update=True
    )
    if state is not None:
        return False
    try:
        _start_delivery_core(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            actor_id=actor_id,
            actor_role=actor_role,
            idempotency_key=f"uc03.delivery.autostart:{journey_id}",
            correlation_id=correlation_id,
        )
    except ConflictError:
        return False
    return True


@router.post("/start", response_model=DeliveryCommandResponse)
def start_delivery(
    tenant_id: str,
    journey_id: UUID,
    request: Request,
    response: Response,
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=8, max_length=200)
    ],
    if_match: Annotated[str, Header(alias="If-Match", min_length=1, max_length=64)],
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    connection: Annotated[Connection, Depends(get_connection)],
) -> DeliveryCommandResponse:
    _authorize_security(
        authorization_client,
        human_principal=human_principal,
        tenant_id=tenant_id,
    )
    set_tenant_context(connection, tenant_id)
    context = _journey_context(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        actor_id=human_principal.subject,
    )
    expected_version = _parse_if_match(if_match)
    correlation_id = get_correlation_id(request)

    def execute() -> dict[str, Any]:
        _aggregate_lock(connection, tenant_id=tenant_id, journey_id=journey_id)
        state = _delivery_state(
            connection, tenant_id=tenant_id, journey_id=journey_id, for_update=True
        )
        _require_expected_version(state, expected_version)
        if state is not None:
            raise ConflictError(
                error_code="VAC-CONFLICT-004",
                title="Delivery state conflict",
                detail="Delivery has already been started.",
            )
        return _start_delivery_core(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            actor_id=human_principal.subject,
            actor_role=context["operating_role"],
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )

    body, _ = execute_idempotent_json_command(
        connection,
        tenant_id=tenant_id,
        operation_key=f"uc03.delivery.start:{journey_id}",
        idempotency_key=idempotency_key,
        request_payload={"expectedVersion": expected_version},
        execute=execute,
    )
    _set_etag(response, body)
    return DeliveryCommandResponse.model_validate(body)


def _write_delivery_intimation(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    actor_id: str,
    answer: Literal["YES", "NO"],
    reason: str | None,
    intimated_at_utc: datetime | None,
    correlation_id: str,
) -> UUID | None:
    """Core write shared by record_delivery_intimation's own direct endpoint
    below and propose_delivery_vehicle_observation's manual-VIN-entry flow
    (a manual entry implies the photo handover moment was missed, so it
    records the same NOT-intimated fact this endpoint records directly) --
    both record the identical fact the identical way, just from a different
    trigger. Returns the raised finding's id, if the answer was NO."""
    connection.execute(
        text(
            """
            INSERT INTO auditcore.journey_delivery_audit_facts (
                tenant_id, journey_id, intimation_answer,
                non_intimation_reason, updated_by_actor_id
            ) VALUES (
                :tenant_id, :journey_id, :answer, :reason, :actor_id
            )
            ON CONFLICT (tenant_id, journey_id) DO UPDATE SET
                intimation_answer=EXCLUDED.intimation_answer,
                non_intimation_reason=EXCLUDED.non_intimation_reason,
                updated_by_actor_id=EXCLUDED.updated_by_actor_id,
                version_no=auditcore.journey_delivery_audit_facts.version_no+1
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "answer": answer,
            "reason": reason,
            "actor_id": actor_id,
        },
    )
    connection.execute(
        text(
            """
            UPDATE auditcore.deliveries
            SET delivery_intimated_at=CASE
                    WHEN :answer='YES' THEN COALESCE(:intimated_at, delivery_intimated_at, now())
                    ELSE NULL
                END,
                updated_at_utc=now(), version_no=version_no+1
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "answer": answer,
            "intimated_at": intimated_at_utc,
        },
    )
    flag_id: UUID | None = None
    if answer == "NO":
        flag_id = _machine_flag(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            stage_code="DELIVERY",
            rule_key=_NOT_INTIMATED_RULE,
            finding_type="DELIVERY_NOT_INTIMATED",
            severity="HIGH",
            title="Delivery was not intimated",
            description=reason,
            correlation_id=correlation_id,
            safe_payload={},
        )
    return flag_id


@router.put("/intimation", response_model=DeliveryIntimationResponse)
def record_delivery_intimation(
    tenant_id: str,
    journey_id: UUID,
    payload: DeliveryIntimationCommand,
    request: Request,
    response: Response,
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=8, max_length=200)
    ],
    if_match: Annotated[str, Header(alias="If-Match", min_length=1, max_length=64)],
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    connection: Annotated[Connection, Depends(get_connection)],
) -> DeliveryIntimationResponse:
    _authorize_security(
        authorization_client,
        human_principal=human_principal,
        tenant_id=tenant_id,
    )
    set_tenant_context(connection, tenant_id)
    context = _journey_context(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        actor_id=human_principal.subject,
    )
    expected_version = _parse_if_match(if_match)
    correlation_id = get_correlation_id(request)

    def execute() -> dict[str, Any]:
        _aggregate_lock(connection, tenant_id=tenant_id, journey_id=journey_id)
        state = _delivery_state(
            connection, tenant_id=tenant_id, journey_id=journey_id, for_update=True
        )
        _require_expected_version(state, expected_version)
        _require_delivery_mutable(state)
        next_version = int(state["version_no"]) + 1
        reason = (payload.reason or "").strip() or None
        flag_id = _write_delivery_intimation(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            actor_id=human_principal.subject,
            answer=payload.answer,
            reason=reason,
            intimated_at_utc=payload.intimatedAtUtc,
            correlation_id=correlation_id,
        )
        _material_delivery_activity(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            next_version=next_version,
        )
        event_id = _append_delivery_event(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            event_type="DELIVERY_INTIMATION_RECORDED",
            source_kind="HUMAN",
            actor_id=human_principal.subject,
            actor_role_snapshot=context["operating_role"],
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            safe_payload={"answer": payload.answer, "hasReason": reason is not None},
            aggregate_version=next_version,
        )
        return DeliveryIntimationResponse(
            journeyId=journey_id,
            answer=payload.answer,
            reason=reason,
            aggregateVersion=next_version,
            eventId=event_id,
            flagId=flag_id,
        ).model_dump(mode="json")

    body, _ = execute_idempotent_json_command(
        connection,
        tenant_id=tenant_id,
        operation_key=f"uc03.delivery.intimation:{journey_id}",
        idempotency_key=idempotency_key,
        request_payload={"expectedVersion": expected_version, **payload.model_dump(mode="json")},
        execute=execute,
    )
    _set_etag(response, body)
    return DeliveryIntimationResponse.model_validate(body)


def _write_delivery_vehicle_observation(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    actor_id: str,
    vin: str | None,
    chassis_number: str | None,
    source_evidence_id: UUID | None,
    correlation_id: str,
) -> tuple[str, str | None, str | None, UUID | None]:
    """Core write shared by record_delivery_vehicle_observation's own direct
    endpoint below and apply_confirmed_delivery_vin_observation (the
    TL-approved manual-entry path, tasks_api.py's Complete-task dispatch) --
    both record the identical fact the identical way, just from a different
    trigger and a different gate (direct vs. TL-approved). Returns
    (reconciliation_status, expected_vin, expected_chassis, flag_id)."""
    expected = connection.execute(
        text(
            """
            SELECT vin, chassis_number
            FROM auditcore.vehicle_records
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).mappings().one_or_none()
    expected_vin = expected["vin"] if expected else None
    expected_chassis = expected["chassis_number"] if expected else None
    status = _vin_reconciliation(
        expected_vin=expected_vin,
        expected_chassis=expected_chassis,
        observed_vin=vin,
        observed_chassis=chassis_number,
    )
    connection.execute(
        text(
            """
            INSERT INTO auditcore.journey_delivery_audit_facts (
                tenant_id, journey_id, observed_vin,
                observed_chassis_number, observed_source_evidence_id,
                vin_reconciliation_status, vin_evaluator_key,
                vin_evaluated_at_utc, updated_by_actor_id
            ) VALUES (
                :tenant_id, :journey_id, :vin, :chassis, :evidence_id,
                :status, :evaluator, now(), :actor_id
            )
            ON CONFLICT (tenant_id, journey_id) DO UPDATE SET
                observed_vin=EXCLUDED.observed_vin,
                observed_chassis_number=EXCLUDED.observed_chassis_number,
                observed_source_evidence_id=EXCLUDED.observed_source_evidence_id,
                vin_reconciliation_status=EXCLUDED.vin_reconciliation_status,
                vin_evaluator_key=EXCLUDED.vin_evaluator_key,
                vin_evaluated_at_utc=EXCLUDED.vin_evaluated_at_utc,
                updated_by_actor_id=EXCLUDED.updated_by_actor_id,
                version_no=auditcore.journey_delivery_audit_facts.version_no+1
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "vin": (vin or "").strip() or None,
            "chassis": (chassis_number or "").strip() or None,
            "evidence_id": source_evidence_id,
            "status": status,
            "evaluator": _VIN_EVALUATOR,
            "actor_id": actor_id,
        },
    )
    flag_id: UUID | None = None
    if status == "MISMATCH":
        flag_id = _machine_flag(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            stage_code="DELIVERY",
            rule_key=_VIN_RULE,
            finding_type="VIN_RECONCILIATION_MISMATCH",
            severity="CRITICAL",
            title="VIN/chassis reconciliation mismatch",
            description="Comparable full vehicle identifiers conflict. Physical Delivery progression remains recordable.",
            correlation_id=correlation_id,
            safe_payload={"evaluatorKey": _VIN_EVALUATOR},
        )
    if (vin or "").strip():
        # A manually-recorded VIN is the documented fallback for a
        # journey with no vehicle photos -- resolves the vehicle-photos
        # task the same way uploading a photo does (see
        # uc03_delivery_vehicle_photos.upload_vehicle_photos). Harmless
        # no-op when called from the TL-approval path above: PC's own
        # task was already completed at propose time.
        _complete_open_vehicle_photos_task(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            actor_id=actor_id,
        )
    return status, expected_vin, expected_chassis, flag_id


@router.put("/vehicle-observation", response_model=DeliveryVehicleObservationResponse)
def record_delivery_vehicle_observation(
    tenant_id: str,
    journey_id: UUID,
    payload: DeliveryVehicleObservationCommand,
    request: Request,
    response: Response,
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=8, max_length=200)
    ],
    if_match: Annotated[str, Header(alias="If-Match", min_length=1, max_length=64)],
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    connection: Annotated[Connection, Depends(get_connection)],
) -> DeliveryVehicleObservationResponse:
    _authorize_security(
        authorization_client,
        human_principal=human_principal,
        tenant_id=tenant_id,
    )
    set_tenant_context(connection, tenant_id)
    context = _journey_context(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        actor_id=human_principal.subject,
    )
    expected_version = _parse_if_match(if_match)
    correlation_id = get_correlation_id(request)

    def execute() -> dict[str, Any]:
        _aggregate_lock(connection, tenant_id=tenant_id, journey_id=journey_id)
        state = _delivery_state(
            connection, tenant_id=tenant_id, journey_id=journey_id, for_update=True
        )
        _require_expected_version(state, expected_version)
        _require_delivery_mutable(state)
        if payload.sourceEvidenceId is not None:
            exists = connection.execute(
                text(
                    """
                    SELECT 1 FROM auditcore.evidence
                    WHERE tenant_id=:tenant_id AND journey_id=:journey_id
                      AND evidence_id=:evidence_id AND association_status='ACTIVE'
                    """
                ),
                {
                    "tenant_id": tenant_id,
                    "journey_id": journey_id,
                    "evidence_id": payload.sourceEvidenceId,
                },
            ).scalar_one_or_none()
            if exists is None:
                raise AuditCoreError(
                    error_code="VAC-VAL-003",
                    status_code=400,
                    title="Unsupported evidence",
                    detail="The VIN/photo evidence is not linked to this Delivery.",
                )
        status, expected_vin, expected_chassis, flag_id = _write_delivery_vehicle_observation(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            actor_id=human_principal.subject,
            vin=payload.vin,
            chassis_number=payload.chassisNumber,
            source_evidence_id=payload.sourceEvidenceId,
            correlation_id=correlation_id,
        )
        next_version = int(state["version_no"]) + 1
        _material_delivery_activity(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            next_version=next_version,
        )
        event_id = _append_delivery_event(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            event_type="DELIVERY_VEHICLE_OBSERVATION_RECORDED",
            source_kind="HUMAN",
            actor_id=human_principal.subject,
            actor_role_snapshot=context["operating_role"],
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            safe_payload={
                "reconciliationStatus": status,
                "sourceEvidenceId": str(payload.sourceEvidenceId) if payload.sourceEvidenceId else None,
            },
            aggregate_version=next_version,
        )
        return DeliveryVehicleObservationResponse(
            journeyId=journey_id,
            observedVin=(payload.vin or "").strip() or None,
            observedChassisNumber=(payload.chassisNumber or "").strip() or None,
            expectedVin=expected_vin,
            expectedChassisNumber=expected_chassis,
            reconciliationStatus=status,
            evaluatorKey=_VIN_EVALUATOR,
            aggregateVersion=next_version,
            eventId=event_id,
            flagId=flag_id,
        ).model_dump(mode="json")

    body, _ = execute_idempotent_json_command(
        connection,
        tenant_id=tenant_id,
        operation_key=f"uc03.delivery.vehicle-observation:{journey_id}",
        idempotency_key=idempotency_key,
        request_payload={"expectedVersion": expected_version, **payload.model_dump(mode="json")},
        execute=execute,
    )
    _set_etag(response, body)
    return DeliveryVehicleObservationResponse.model_validate(body)


_VIN_MANUAL_ENTRY_WORKFLOW_TYPE = "UC03_DELIVERY_VIN_MANUAL_ENTRY"
_VIN_MANUAL_ENTRY_TASK_TYPE = "DELIVERY_VIN_MANUAL_ENTRY_REVIEW"
_NO_PHOTO_INTIMATION_REASON = (
    "Vehicle photo unavailable; VIN/Chassis entered manually and pending Team Lead approval."
)


class DeliveryVehicleObservationProposalCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vin: str | None = Field(default=None, max_length=120)
    chassisNumber: str | None = Field(default=None, max_length=120)

    @model_validator(mode="after")
    def require_identifier(self):
        if not (self.vin or "").strip() and not (self.chassisNumber or "").strip():
            raise ValueError("vin or chassisNumber is required")
        return self


class DeliveryVehicleObservationProposalResponse(BaseModel):
    journeyId: UUID
    taskId: UUID
    computedReconciliationStatus: Literal["MATCH", "MISMATCH", "REVIEW_REQUIRED"]
    aggregateVersion: int
    eventId: UUID


@router.post(
    "/vehicle-observation/propose",
    response_model=DeliveryVehicleObservationProposalResponse,
)
def propose_delivery_vehicle_observation(
    tenant_id: str,
    journey_id: UUID,
    payload: DeliveryVehicleObservationProposalCommand,
    request: Request,
    response: Response,
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=8, max_length=200)
    ],
    if_match: Annotated[str, Header(alias="If-Match", min_length=1, max_length=64)],
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    connection: Annotated[Connection, Depends(get_connection)],
) -> DeliveryVehicleObservationProposalResponse:
    """PC's own half of the photo-or-manual-VIN vehicle-proof requirement
    (see _ensure_vehicle_photos_task's own docstring): when no photo is
    available, a PC provides VIN/Chassis here -- via the
    DELIVERY_VEHICLE_PHOTOS_MISSING Task Queue card, not a standalone form
    page. Direct product instruction: a PC's own upload flow stays 100%
    entry-free; any entry genuinely required happens through a Task Queue
    action instead.

    Unlike the direct PUT /vehicle-observation above, this never writes the
    observation itself -- it records intimation=NO (a manual fallback
    implies the photo handover moment was missed, same fact
    PUT /intimation records directly) and raises a
    DELIVERY_VIN_MANUAL_ENTRY_REVIEW task for a TL to approve, since a
    manually-typed VIN has no photographic proof behind it.
    apply_confirmed_delivery_vin_observation (wired into tasks_api.py's
    Complete-task dispatch) does the actual write once a TL approves; if a
    TL instead completes the task with outcome=INCORRECT, or never resolves
    it at all, nothing is written and the existing self-heal sweep
    (_ensure_vehicle_photos_task) opens a fresh PC task on its own -- no
    separate "rejected" handling needed anywhere.
    """
    _authorize_security(
        authorization_client,
        human_principal=human_principal,
        tenant_id=tenant_id,
    )
    set_tenant_context(connection, tenant_id)
    context = _journey_context(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        actor_id=human_principal.subject,
    )
    expected_version = _parse_if_match(if_match)
    correlation_id = get_correlation_id(request)

    def execute() -> dict[str, Any]:
        _aggregate_lock(connection, tenant_id=tenant_id, journey_id=journey_id)
        state = _delivery_state(
            connection, tenant_id=tenant_id, journey_id=journey_id, for_update=True
        )
        _require_expected_version(state, expected_version)
        _require_delivery_mutable(state)
        _write_delivery_intimation(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            actor_id=human_principal.subject,
            answer="NO",
            reason=_NO_PHOTO_INTIMATION_REASON,
            intimated_at_utc=None,
            correlation_id=correlation_id,
        )
        expected = connection.execute(
            text(
                """
                SELECT vin, chassis_number
                FROM auditcore.vehicle_records
                WHERE tenant_id=:tenant_id AND journey_id=:journey_id
                """
            ),
            {"tenant_id": tenant_id, "journey_id": journey_id},
        ).mappings().one_or_none()
        computed_status = _vin_reconciliation(
            expected_vin=expected["vin"] if expected else None,
            expected_chassis=expected["chassis_number"] if expected else None,
            observed_vin=payload.vin,
            observed_chassis=payload.chassisNumber,
        )
        task_id = create_workflow_task(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            workflow_type=_VIN_MANUAL_ENTRY_WORKFLOW_TYPE,
            process_area="DELIVERY",
            task_type=_VIN_MANUAL_ENTRY_TASK_TYPE,
            assigned_role_code="TL",
            severity="HIGH",
            task_payload={
                "observedVin": (payload.vin or "").strip() or None,
                "observedChassisNumber": (payload.chassisNumber or "").strip() or None,
                "computedReconciliationStatus": computed_status,
            },
            correlation_id=correlation_id,
            allow_phase2=True,  # a command a person runs; it needs the task
        )
        connection.execute(
            text(
                """
                INSERT INTO auditcore.journey_delivery_vin_observation_proposals (
                    tenant_id, workflow_task_id, journey_id, observed_vin,
                    observed_chassis_number, computed_reconciliation_status,
                    proposed_by_actor_id
                ) VALUES (
                    :tenant_id, :task_id, :journey_id, :vin, :chassis, :status, :actor_id
                )
                """
            ),
            {
                "tenant_id": tenant_id,
                "task_id": task_id,
                "journey_id": journey_id,
                "vin": (payload.vin or "").strip() or None,
                "chassis": (payload.chassisNumber or "").strip() or None,
                "status": computed_status,
                "actor_id": human_principal.subject,
            },
        )
        # PC's own obligation is done the moment they've provided VIN/Chassis
        # -- TL approval is a separate, subsequent gate on top, not a block
        # on PC's own task closing.
        _complete_open_vehicle_photos_task(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            actor_id=human_principal.subject,
        )
        next_version = int(state["version_no"]) + 1
        _material_delivery_activity(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            next_version=next_version,
        )
        event_id = _append_delivery_event(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            event_type="DELIVERY_VEHICLE_OBSERVATION_PROPOSED",
            source_kind="HUMAN",
            actor_id=human_principal.subject,
            actor_role_snapshot=context["operating_role"],
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            safe_payload={"computedReconciliationStatus": computed_status, "taskId": str(task_id)},
            aggregate_version=next_version,
        )
        return DeliveryVehicleObservationProposalResponse(
            journeyId=journey_id,
            taskId=task_id,
            computedReconciliationStatus=computed_status,
            aggregateVersion=next_version,
            eventId=event_id,
        ).model_dump(mode="json")

    body, _ = execute_idempotent_json_command(
        connection,
        tenant_id=tenant_id,
        operation_key=f"uc03.delivery.vehicle-observation.propose:{journey_id}",
        idempotency_key=idempotency_key,
        request_payload={"expectedVersion": expected_version, **payload.model_dump(mode="json")},
        execute=execute,
    )
    _set_etag(response, body)
    return DeliveryVehicleObservationProposalResponse.model_validate(body)


class DeliveryVehicleObservationProposalReadResponse(BaseModel):
    workflowTaskId: UUID
    observedVin: str | None
    observedChassisNumber: str | None
    computedReconciliationStatus: Literal["MATCH", "MISMATCH", "REVIEW_REQUIRED"]
    appliedAtUtc: datetime | None


@router.get(
    "/vehicle-observation/proposals/{workflow_task_id}",
    response_model=DeliveryVehicleObservationProposalReadResponse,
)
def get_delivery_vehicle_observation_proposal(
    tenant_id: str,
    journey_id: UUID,
    workflow_task_id: UUID,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    connection: Annotated[Connection, Depends(get_connection)],
) -> DeliveryVehicleObservationProposalReadResponse:
    """Lets a TL's DELIVERY_VIN_MANUAL_ENTRY_REVIEW Task Queue card show the
    PC's actual proposed VIN/Chassis and computed reconciliation status
    before approving -- the shared review-queue list response carries no
    per-task-type payload fields, so this is its own small dedicated read,
    same shape as LoanDisbursementPicker's own dedicated candidates query
    for FINANCE_DISBURSEMENT_REVIEW rather than the list endpoint."""
    _authorize_security(
        authorization_client,
        human_principal=human_principal,
        tenant_id=tenant_id,
    )
    set_tenant_context(connection, tenant_id)
    row = connection.execute(
        text(
            """
            SELECT workflow_task_id, observed_vin, observed_chassis_number,
                   computed_reconciliation_status, applied_at_utc
            FROM auditcore.journey_delivery_vin_observation_proposals
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
              AND workflow_task_id=:workflow_task_id
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "workflow_task_id": workflow_task_id,
        },
    ).mappings().one_or_none()
    if row is None:
        raise NotFoundError(
            error_code="VAC-NF-033",
            title="VIN observation proposal not found",
            detail="This task has no associated VIN/Chassis proposal.",
        )
    return DeliveryVehicleObservationProposalReadResponse(
        workflowTaskId=row["workflow_task_id"],
        observedVin=row["observed_vin"],
        observedChassisNumber=row["observed_chassis_number"],
        computedReconciliationStatus=row["computed_reconciliation_status"],
        appliedAtUtc=row["applied_at_utc"],
    )


def apply_confirmed_delivery_vin_observation(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    workflow_task_id: UUID,
    actor_id: str,
    correlation_id: str,
) -> None:
    """Write the PC's manually-proposed VIN/Chassis as the real observation,
    once a TL has approved it. Called from tasks_api.py's generic
    Complete-task action when the task being completed is
    DELIVERY_VIN_MANUAL_ENTRY_REVIEW -- mirrors apply_confirmed_field_
    correction's own shape exactly (uc03_document_field_corrections.py).
    Recomputes the reconciliation status fresh against live vehicle_records
    rather than trusting the proposal's own computed_reconciliation_status
    snapshot (vehicle_records could have changed between propose and
    approve). Completing the task with outcome=INCORRECT needs no
    equivalent hook: nothing was ever written, and the existing self-heal
    sweep (_ensure_vehicle_photos_task) opens a fresh PC task on its own
    since vehicle_photos_uploaded() and observed_vin both remain empty.
    """
    proposal = connection.execute(
        text(
            """
            SELECT observed_vin, observed_chassis_number
            FROM auditcore.journey_delivery_vin_observation_proposals
            WHERE tenant_id=:tenant_id AND workflow_task_id=:workflow_task_id
            FOR UPDATE
            """
        ),
        {"tenant_id": tenant_id, "workflow_task_id": workflow_task_id},
    ).mappings().one_or_none()
    if proposal is None:
        raise NotFoundError(
            error_code="VAC-NF-033",
            title="VIN observation proposal not found",
            detail="This task has no associated VIN/Chassis proposal to apply.",
        )
    _write_delivery_vehicle_observation(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        actor_id=actor_id,
        vin=proposal["observed_vin"],
        chassis_number=proposal["observed_chassis_number"],
        source_evidence_id=None,
        correlation_id=correlation_id,
    )
    connection.execute(
        text(
            """
            UPDATE auditcore.journey_delivery_vin_observation_proposals
            SET applied_at_utc=now(), updated_at_utc=now(), version_no=version_no+1
            WHERE tenant_id=:tenant_id AND workflow_task_id=:workflow_task_id
            """
        ),
        {"tenant_id": tenant_id, "workflow_task_id": workflow_task_id},
    )


@router.post("/complete", response_model=DeliveryCommandResponse)
def complete_delivery(
    tenant_id: str,
    journey_id: UUID,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=8, max_length=200)
    ],
    if_match: Annotated[str, Header(alias="If-Match", min_length=1, max_length=64)],
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    connection: Annotated[Connection, Depends(get_connection)],
    engine: Annotated[Engine, Depends(get_engine)],
) -> DeliveryCommandResponse:
    _authorize_security(
        authorization_client,
        human_principal=human_principal,
        tenant_id=tenant_id,
    )
    set_tenant_context(connection, tenant_id)
    context = _journey_context(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        actor_id=human_principal.subject,
    )
    expected_version = _parse_if_match(if_match)
    correlation_id = get_correlation_id(request)

    def execute() -> dict[str, Any]:
        _aggregate_lock(connection, tenant_id=tenant_id, journey_id=journey_id)
        state = _delivery_state(
            connection, tenant_id=tenant_id, journey_id=journey_id, for_update=True
        )
        _require_expected_version(state, expected_version)
        _require_delivery_mutable(state)
        if state["business_status"] == "DELIVERY_COMPLETED":
            raise ConflictError(
                error_code="VAC-CONFLICT-004",
                title="Delivery state conflict",
                detail="Delivery has already been completed.",
            )
        if state["business_status"] not in {"DELIVERY_STARTED", "DELIVERY_IN_PROGRESS"}:
            raise ConflictError(
                error_code="VAC-CONFLICT-004",
                title="Delivery state conflict",
                detail="The current Delivery state cannot be completed.",
            )

        gaps, flags = _delivery_audit_gaps(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            correlation_id=correlation_id,
        )
        if gaps:
            gap_flag = _machine_flag(
                connection,
                tenant_id=tenant_id,
                journey_id=journey_id,
                stage_code="DELIVERY",
                rule_key=_DELIVERY_AUDIT_INCOMPLETE_RULE,
                finding_type="DELIVERY_COMPLETED_WITH_AUDIT_INCOMPLETE",
                severity="HIGH",
                title="Delivery completed with audit work outstanding",
                description="Physical Delivery was completed and recorded while configured audit work remains outstanding.",
                correlation_id=correlation_id,
                safe_payload={"gaps": gaps},
            )
            flags.append(gap_flag)
        flags = list(dict.fromkeys(flags))
        next_version = int(state["version_no"]) + 1
        existing_flags = connection.execute(
            text(
                """
                SELECT count(*) FROM auditcore.audit_findings
                WHERE tenant_id=:tenant_id AND journey_id=:journey_id
                  AND stage_code='DELIVERY' AND finding_status <> 'VOIDED'
                """
            ),
            {"tenant_id": tenant_id, "journey_id": journey_id},
        ).scalar_one()
        audit_status = "FLAGS_RAISED" if existing_flags else "NO_FLAGS"
        audit_state = "IN_PROGRESS" if gaps else "COMPLETE"
        row = connection.execute(
            text(
                """
                UPDATE auditcore.journey_stage_states
                SET business_status='DELIVERY_COMPLETED',
                    audit_state=CAST(:audit_state AS varchar),
                    audit_status=CASE
                        WHEN audit_status='FLAGS_RAISED' THEN 'FLAGS_RAISED'
                        ELSE CAST(:audit_status AS varchar)
                    END,
                    business_completed_at_utc=COALESCE(business_completed_at_utc, now()),
                    capture_completed_at_utc=CASE
                        WHEN CAST(:audit_state AS varchar)='COMPLETE' THEN COALESCE(capture_completed_at_utc, now())
                        ELSE capture_completed_at_utc
                    END,
                    latest_activity_at_utc=now(), updated_at_utc=now(),
                    version_no=:version
                WHERE tenant_id=:tenant_id AND journey_id=:journey_id
                  AND stage_code='DELIVERY'
                RETURNING journey_id, business_status, audit_state, audit_status,
                          latest_activity_at_utc, version_no
                """
            ),
            {
                "tenant_id": tenant_id,
                "journey_id": journey_id,
                "audit_state": audit_state,
                "audit_status": audit_status,
                "version": next_version,
            },
        ).mappings().one()
        _upsert_delivery_business_record(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            business_status="DELIVERY_COMPLETED",
            actor_id=human_principal.subject,
            completed=True,
        )
        event_id = _append_delivery_event(
            connection,
            tenant_id=tenant_id,
            journey_id=journey_id,
            event_type="DELIVERY_COMPLETED",
            source_kind="HUMAN",
            actor_id=human_principal.subject,
            actor_role_snapshot=context["operating_role"],
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            safe_payload={"auditGaps": gaps, "raisedFlagIds": [str(value) for value in flags]},
            aggregate_version=next_version,
        )
        return _delivery_response(row, event_id=event_id, flags=flags)

    body, _ = execute_idempotent_json_command(
        connection,
        tenant_id=tenant_id,
        operation_key=f"uc03.delivery.complete:{journey_id}",
        idempotency_key=idempotency_key,
        request_payload={"expectedVersion": expected_version},
        execute=execute,
    )
    _set_etag(response, body)

    # Cross-document anomaly rules for the DELIVERY phase run in the rule-engine
    # service after the response is sent. Best-effort; dormant unless
    # RULE_ENGINE_BASE_URL is configured; never affects delivery completion.
    # Local import: uc03_rule_engine_findings imports _machine_flag from this module.
    from audit_core.uc03_rule_engine_findings import run_rule_engine_phase

    background_tasks.add_task(
        run_rule_engine_phase,
        engine,
        tenant_id,
        journey_id,
        "DELIVERY",
        "DELIVERY",
        correlation_id,
    )
    return DeliveryCommandResponse.model_validate(body)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


@router.get("/workspace")
def get_delivery_workspace(
    tenant_id: str,
    journey_id: UUID,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[
        SecurityAuthorizationClient, Depends(get_security_authorization_client)
    ],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    _authorize_security(
        authorization_client,
        human_principal=human_principal,
        tenant_id=tenant_id,
    )
    set_tenant_context(connection, tenant_id)
    context = _journey_context(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        actor_id=human_principal.subject,
    )
    delivery = _delivery_state(connection, tenant_id=tenant_id, journey_id=journey_id)
    if delivery is None:
        raise NotFoundError(
            error_code="VAC-NF-012",
            title="Delivery not started",
            detail="Delivery workspace is available after Delivery has started.",
        )
    booking = _booking_state(connection, tenant_id=tenant_id, journey_id=journey_id)
    facts = connection.execute(
        text(
            """
            SELECT intimation_answer, non_intimation_reason, observed_vin,
                   observed_chassis_number, observed_source_evidence_id,
                   vin_reconciliation_status, vin_evaluator_key,
                   vin_evaluated_at_utc
            FROM auditcore.journey_delivery_audit_facts
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).mappings().one_or_none()
    expected_vehicle = connection.execute(
        text(
            """
            SELECT vin, chassis_number, source_evidence_id
            FROM auditcore.vehicle_records
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).mappings().one_or_none()
    documents = connection.execute(
        text(
            """
            SELECT jdr.requirement_key, jdr.document_type_key,
                   jdr.requirement_level, jdr.requirement_status,
                   jdr.condition_snapshot,
                   COALESCE(jda.answer, 'UNANSWERED') AS answer,
                   jda.evidence_id, jda.remarks,
                   jda.applicability_state, jda.applicability_reason
            FROM auditcore.journey_document_requirements jdr
            LEFT JOIN auditcore.journey_document_assessments jda
              ON jda.tenant_id=jdr.tenant_id
             AND jda.journey_id=jdr.journey_id
             AND jda.stage_code='DELIVERY'
             AND jda.requirement_key=jdr.requirement_key
            WHERE jdr.tenant_id=:tenant_id AND jdr.journey_id=:journey_id
              AND upper(jdr.process_area)='DELIVERY'
            ORDER BY jdr.requirement_key
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).mappings().all()
    payments = connection.execute(
        text(
            """
            SELECT p.payment_id, p.payment_at_utc, p.amount, p.currency_code,
                   p.payment_method_code, p.payment_reference, p.receipt_number,
                   latest.verification_result, latest.verification_notes,
                   latest.occurred_at_utc AS verification_at_utc
            FROM auditcore.payments p
            LEFT JOIN LATERAL (
                SELECT pve.verification_result, pve.verification_notes,
                       pve.occurred_at_utc
                FROM auditcore.payment_verification_events pve
                WHERE pve.tenant_id=p.tenant_id AND pve.payment_id=p.payment_id
                ORDER BY pve.occurred_at_utc DESC, pve.payment_verification_event_id DESC
                LIMIT 1
            ) latest ON true
            WHERE p.tenant_id=:tenant_id AND p.journey_id=:journey_id
            ORDER BY p.created_at_utc, p.payment_id
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).mappings().all()
    flags = connection.execute(
        text(
            """
            SELECT audit_finding_id, rule_key, finding_type_code, severity,
                   finding_status, title, description, blocking_completion,
                   created_at_utc
            FROM auditcore.audit_findings
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
              AND stage_code IN ('BOOKING','DELIVERY')
            ORDER BY created_at_utc DESC, audit_finding_id DESC
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).mappings().all()

    booking_incomplete = not (
        booking is not None
        and booking["business_status"] == "BOOKING_CLOSED"
        and booking["closure_disposition"] == "PROCEED_TO_DELIVERY"
    )
    return {
        "journeyId": str(journey_id),
        "operatingRole": context["operating_role"],
        "delivery": {
            "businessStatus": delivery["business_status"],
            "auditState": delivery["audit_state"],
            "auditStatus": delivery["audit_status"],
            "aggregateVersion": int(delivery["version_no"]),
            "startedAtUtc": _iso(delivery["first_started_at_utc"]),
            "completedAtUtc": _iso(delivery["business_completed_at_utc"]),
        },
        "booking": {
            "businessStatus": booking["business_status"] if booking else None,
            "closureDisposition": booking["closure_disposition"] if booking else None,
            "incompleteAtDelivery": booking_incomplete,
            "warning": (
                "Booking audit/capture remains incomplete. Delivery can continue; the exception is flagged."
                if booking_incomplete
                else None
            ),
        },
        "intimation": {
            "answer": facts["intimation_answer"] if facts else "UNANSWERED",
            "reason": facts["non_intimation_reason"] if facts else None,
        },
        "vehicle": {
            "expectedVin": expected_vehicle["vin"] if expected_vehicle else None,
            "expectedChassisNumber": expected_vehicle["chassis_number"] if expected_vehicle else None,
            "observedVin": facts["observed_vin"] if facts else None,
            "observedChassisNumber": facts["observed_chassis_number"] if facts else None,
            "observedSourceEvidenceId": str(facts["observed_source_evidence_id"]) if facts and facts["observed_source_evidence_id"] else None,
            "reconciliationStatus": facts["vin_reconciliation_status"] if facts else "NOT_EVALUATED",
            "evaluatorKey": facts["vin_evaluator_key"] if facts else None,
            "evaluatedAtUtc": _iso(facts["vin_evaluated_at_utc"]) if facts else None,
        },
        "documents": [
            {
                "requirementKey": row["requirement_key"],
                "documentTypeKey": row["document_type_key"],
                "requirementLevel": row["requirement_level"],
                "requirementStatus": row["requirement_status"],
                "answer": row["answer"],
                "evidenceId": str(row["evidence_id"]) if row["evidence_id"] else None,
                "remarks": row["remarks"],
                "applicabilityState": row["applicability_state"] or (
                    "NOT_APPLICABLE" if row["requirement_status"] == "NOT_APPLICABLE" else "APPLICABLE"
                ),
                "applicabilityReason": row["applicability_reason"],
            }
            for row in documents
        ],
        "payments": [
            {
                "paymentId": str(row["payment_id"]),
                "paymentAtUtc": _iso(row["payment_at_utc"]),
                "amount": str(row["amount"]),
                "currencyCode": row["currency_code"],
                "paymentMethodCode": row["payment_method_code"],
                "paymentReference": row["payment_reference"],
                "receiptNumber": row["receipt_number"],
                "verificationResult": row["verification_result"],
                "verificationNotes": row["verification_notes"],
                "verificationAtUtc": _iso(row["verification_at_utc"]),
            }
            for row in payments
        ],
        "flags": [
            {
                "flagId": str(row["audit_finding_id"]),
                "ruleKey": row["rule_key"],
                "type": row["finding_type_code"],
                "severity": row["severity"],
                "status": row["finding_status"],
                "title": row["title"],
                "description": row["description"],
                "blockingCompletion": bool(row["blocking_completion"]),
                "createdAtUtc": _iso(row["created_at_utc"]),
            }
            for row in flags
        ],
    }
