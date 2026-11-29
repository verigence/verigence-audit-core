"""Phase 2 deal actions: pricing date, model catalogue by date, recheck.

* Pricing date -- the date whose price-list and discount-scheme versions
  price the deal. Defaults to the booking date (unchanged behaviour); a
  reviewer can apply the invoice date or another date, with a reason, when
  the deal genuinely belongs under a later master. Applying it re-prices the
  deal through the same deal reconciliation Phase 1 uses and re-runs the
  checks.
* Catalogue by date -- every SKU in the price list effective on a date, for
  the manual model picker (selection itself goes through the existing
  confirm-sku / propose-correction flows).
* Recheck -- Phase 1's "Recheck documents" for Phase 2: pull in documents
  that finished late, recompute the stage and re-run every check.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import Connection, text

from audit_core.dependencies import get_connection, get_human_principal
from audit_core.errors import AuditCoreError
from audit_core.observability import get_correlation_id
from audit_core.security import HumanPrincipal
from audit_core.security_authorization import (
    SecurityAuthorizationClient,
    get_security_authorization_client,
)
from audit_core.uc03_p2_access import authorize_p2
from audit_core.uc03_p2_controls import request_control_evaluation
from audit_core.uc03_p2_document_health import journey_document_health
from audit_core.uc03_p2_runtime import (
    enqueue_work,
    note_facts_changed,
    record_activity,
    request_page_reread,
)

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/p2/v1/tenants/{tenant_id}", tags=["uc03-phase2-deal"])

_READ = "audit.journey.read"
_UPDATE = "audit.journey.update"


def _today() -> date:
    return datetime.now(UTC).date()


def _auth(connection, tenant_id, journey_id, principal, client, permission):
    return authorize_p2(
        connection, tenant_id=tenant_id, journey_id=journey_id, human_principal=principal,
        authorization_client=client, permission_key=permission,
    )


def _plan(connection: Connection, *, tenant_id: str, journey_id: UUID, on: date) -> dict[str, Any] | None:
    from audit_core.uc03_sku_candidates import _price_plan_for_journey

    try:
        plan = _price_plan_for_journey(connection, tenant_id=tenant_id, journey_id=journey_id, effective_on=on)
    except AuditCoreError:  # no price list effective on that date
        return None
    return {
        "priceListVersionId": str(plan["price_list_version_id"]),
        "priceList": plan.get("price_list_name") or plan.get("price_list_code"),
        "version": plan.get("version_no"),
        "effectiveFrom": plan.get("effective_from"),
        "effectiveTo": plan.get("effective_to"),
    }


def _schemes(connection: Connection, *, tenant_id: str, row: dict[str, Any], on: date) -> list[str]:
    from audit_core.uc03_deal_reconciliation import _applicable_benefits
    from audit_core.uc03_masters_alignment import registration_basis

    if row.get("model_id") is None:
        return []
    basis = registration_basis(
        customer_type_code=row.get("customer_type_code"), registration_type_code=row.get("registration_type_code"),
    )
    try:
        # Savepoint: a failed lookup must not abort the caller's transaction.
        with connection.begin_nested():
            benefits = _applicable_benefits(
                connection, tenant_id=tenant_id, model_id=row["model_id"], variant_id=row.get("variant_id"),
                effective_on=on, basis=basis,
            )
    except Exception:
        logger.warning("p2_pricing_schemes_unavailable", tenant_id=tenant_id, model_id=str(row["model_id"]),
                       exc_info=True)
        return []
    return sorted({str(b["discount_scheme_version_id"]) for b in benefits})


def _pricing_row(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    row = connection.execute(
        text(
            """
            SELECT b.booking_date, b.pricing_effective_on, b.pricing_basis, b.pricing_reason,
                   b.pricing_set_by_actor_id, b.pricing_set_at_utc,
                   jp.product_sku_id, jp.selection_status, jp.match_basis, jp.model_name_snapshot,
                   jp.variant_name_snapshot,
                   jp.colour_name_snapshot, jp.vehicle_category, s.sku_code, s.model_id, s.variant_id,
                   cu.customer_type_code, rr.registration_type_code
            FROM auditcore.journeys j
            LEFT JOIN auditcore.bookings b ON b.tenant_id=j.tenant_id AND b.journey_id=j.journey_id
            LEFT JOIN auditcore.journey_products jp ON jp.tenant_id=j.tenant_id AND jp.journey_id=j.journey_id
            LEFT JOIN auditcore.product_skus s ON s.product_sku_id=jp.product_sku_id
            LEFT JOIN auditcore.customers cu ON cu.tenant_id=j.tenant_id AND cu.customer_id=j.customer_id
            LEFT JOIN auditcore.registration_records rr ON rr.tenant_id=j.tenant_id AND rr.journey_id=j.journey_id
            WHERE j.tenant_id=:t AND j.journey_id=:j
            LIMIT 1
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).mappings().one()
    return dict(row)


def booking_date_for_pricing(connection: Connection, *, tenant_id: str, journey_id: UUID,
                             row: dict[str, Any] | None = None) -> date | None:
    """The date the deal is priced on by default: the Journey's booking date
    (``uc03_booking_date.journey_booking_date``) -- the booking date on the
    booking form (as read, or as the PC corrected it) when it can be right,
    else the booking date entered by hand on the booking. Never today."""
    from audit_core.uc03_booking_date import read_booking_date
    from audit_core.uc03_p2_dates import before_floor

    read = read_booking_date(connection, tenant_id=tenant_id, journey_id=journey_id)
    if read is not None:
        return read
    row = row or _pricing_row(connection, tenant_id=tenant_id, journey_id=journey_id)
    held = row["booking_date"]
    return None if held is None or before_floor(held) else held


def pricing_summary(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    from audit_core.uc03_journey_overview_projection import _primary_invoice_date

    row = _pricing_row(connection, tenant_id=tenant_id, journey_id=journey_id)
    invoice_date = _primary_invoice_date(connection, tenant_id=tenant_id, journey_id=journey_id)
    booking_date = booking_date_for_pricing(connection, tenant_id=tenant_id, journey_id=journey_id, row=row)
    # No booking date means no price until the PC enters it on the booking
    # form (a Medium task asks); the deal is never silently priced on today.
    applied = row["pricing_effective_on"] or booking_date
    options = []
    for basis, on in (("BOOKING_DATE", booking_date), ("INVOICE_DATE", invoice_date)):
        if on is None:
            continue
        options.append({
            "basis": basis, "date": on,
            "priceList": _plan(connection, tenant_id=tenant_id, journey_id=journey_id, on=on),
            "schemeVersions": _schemes(connection, tenant_id=tenant_id, row=row, on=on),
        })
    applied_plan = _plan(connection, tenant_id=tenant_id, journey_id=journey_id, on=applied) if applied else None
    applied_schemes = _schemes(connection, tenant_id=tenant_id, row=row, on=applied) if applied else []
    for option in options:
        option["differsFromApplied"] = (
            (option["priceList"] or {}).get("priceListVersionId") != (applied_plan or {}).get("priceListVersionId")
            or option["schemeVersions"] != applied_schemes
        )
    return {
        "bookingDate": booking_date,
        "bookingDateMissing": booking_date is None,
        "invoiceDate": invoice_date,
        "appliedDate": applied,
        "basis": row["pricing_basis"] or "BOOKING_DATE",
        "reason": row["pricing_reason"],
        "setByActorId": row["pricing_set_by_actor_id"],
        "setAtUtc": row["pricing_set_at_utc"],
        "appliedPriceList": applied_plan,
        "appliedSchemeCount": len(applied_schemes),
        "options": options,
        "sku": {
            "productSkuId": str(row["product_sku_id"]) if row["product_sku_id"] else None,
            "skuCode": row["sku_code"],
            "category": row["vehicle_category"],
            "model": row["model_name_snapshot"],
            "variant": row["variant_name_snapshot"],
            "colour": row["colour_name_snapshot"],
            "selectionStatus": row["selection_status"],
            # How the SKU was set (2026-10-20, rule R3): automatic matches are
            # not "Confirmed"; only a PC / Team Lead decision is.
            "matchBasis": row["match_basis"],
            "matchLabel": _match_label(row),
        },
        # A SKU a PC or Team Lead confirmed is changed through a Team Lead
        # reviewed proposal; an automatic match (or none) is picked directly.
        "modelChange": "PROPOSE_CORRECTION" if _human_decision(row) else "CONFIRM_SKU",
    }


def _human_decision(row: dict[str, Any]) -> bool:
    from audit_core.uc03_model_resolution import is_human_decision

    return is_human_decision(row)


def _match_label(row: dict[str, Any]) -> str | None:
    """Plain words for how the Journey's SKU was set."""
    from audit_core.uc03_model_resolution import BASIS_LABELS

    if row.get("product_sku_id") is None:
        return None
    if row.get("match_basis") in BASIS_LABELS:
        return BASIS_LABELS[row["match_basis"]]
    return "Confirmed" if row.get("selection_status") == "CONFIRMED" else "Matched automatically"


@router.get("/journeys/{journey_id}/pricing")
def get_pricing(
    tenant_id: str,
    journey_id: UUID,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    _auth(connection, tenant_id, journey_id, human_principal, authorization_client, _READ)
    return pricing_summary(connection, tenant_id=tenant_id, journey_id=journey_id)


@router.get("/journeys/{journey_id}/pricing/catalog")
def get_pricing_catalog(
    tenant_id: str,
    journey_id: UUID,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
    onDate: date | None = None,
) -> dict[str, Any]:
    from audit_core.errors import AuditCoreError
    from audit_core.uc03_model_resolution import get_model_catalog

    _auth(connection, tenant_id, journey_id, human_principal, authorization_client, _READ)
    row = _pricing_row(connection, tenant_id=tenant_id, journey_id=journey_id)
    # The catalogue is for picking the model; with no pricing date yet it
    # shows today's masters (the deal itself is not priced on today).
    on = (onDate or row["pricing_effective_on"]
          or booking_date_for_pricing(connection, tenant_id=tenant_id, journey_id=journey_id, row=row) or _today())
    try:
        catalog = get_model_catalog(connection, tenant_id=tenant_id, journey_id=journey_id, effective_on=on)
    except AuditCoreError as exc:
        raise HTTPException(status_code=422, detail=f"No price list is effective on {on.isoformat()}.") from exc
    return {
        "onDate": on,
        "priceList": _plan(connection, tenant_id=tenant_id, journey_id=journey_id, on=on),
        "skus": catalog["skus"],
    }


class PricingCommand(BaseModel):
    """Two choices only (decision 2026-09-30): the booking date or the
    invoice date. Any other date is not offered."""

    basis: Literal["BOOKING_DATE", "INVOICE_DATE"]
    reason: str | None = Field(default=None, max_length=1000)


@router.put("/journeys/{journey_id}/pricing")
def set_pricing(
    tenant_id: str,
    journey_id: UUID,
    command: PricingCommand,
    request: Request,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    from audit_core.uc03_deal_reconciliation import sync_deal_reconciliation
    from audit_core.uc03_journey_overview_projection import _primary_invoice_date

    _auth(connection, tenant_id, journey_id, human_principal, authorization_client, _UPDATE)
    reason = (command.reason or "").strip()
    if command.basis == "BOOKING_DATE":
        on = None
        if booking_date_for_pricing(connection, tenant_id=tenant_id, journey_id=journey_id) is None:
            raise HTTPException(
                status_code=422,
                detail="The booking form has no booking date yet. Enter it on the booking form first.",
            )
    else:
        on = _primary_invoice_date(connection, tenant_id=tenant_id, journey_id=journey_id)
        if on is None:
            raise HTTPException(status_code=422, detail="No reviewed vehicle invoice date is on file yet.")
        if len(reason) < 5:
            raise HTTPException(status_code=422, detail="Give a short reason for pricing this deal on the invoice date.")
        if _plan(connection, tenant_id=tenant_id, journey_id=journey_id, on=on) is None:
            raise HTTPException(status_code=422, detail=f"No price list is effective on {on.isoformat()}.")

    previous = _pricing_row(connection, tenant_id=tenant_id, journey_id=journey_id)
    connection.execute(
        text(
            """
            INSERT INTO auditcore.bookings (tenant_id, journey_id, pricing_effective_on, pricing_basis,
                                            pricing_reason, pricing_set_by_actor_id, pricing_set_at_utc)
            VALUES (:t, :j, :on, :basis, :reason, :actor, now())
            ON CONFLICT (tenant_id, journey_id) DO UPDATE
               SET pricing_effective_on=EXCLUDED.pricing_effective_on,
                   pricing_basis=EXCLUDED.pricing_basis,
                   pricing_reason=EXCLUDED.pricing_reason,
                   pricing_set_by_actor_id=EXCLUDED.pricing_set_by_actor_id,
                   pricing_set_at_utc=now(),
                   -- A booking/invoice-date choice replaces any TL-approved list.
                   pricing_price_list_version_id=NULL,
                   updated_at_utc=now()
            """
        ),
        {"t": tenant_id, "j": journey_id, "on": on, "basis": command.basis, "reason": reason or None,
         "actor": human_principal.subject},
    )
    correlation_id = get_correlation_id(request)
    deal = sync_deal_reconciliation(
        connection, tenant_id=tenant_id, journey_id=journey_id, correlation_id=correlation_id,
    )
    record_activity(
        connection, tenant_id=tenant_id, journey_id=journey_id, event_type="PRICING_DATE_CHANGED",
        subject_type="JOURNEY", subject_id=str(journey_id),
        details={"from": str(previous["pricing_effective_on"] or previous["booking_date"] or ""),
                 "to": str(on or previous["booking_date"] or ""), "basis": command.basis, "reason": reason or None},
        correlation_id=correlation_id,
    )
    note_facts_changed(connection, tenant_id=tenant_id, journey_id=journey_id,
                       reason="PRICING_DATE_CHANGED", correlation_id=correlation_id)
    summary = pricing_summary(connection, tenant_id=tenant_id, journey_id=journey_id)
    summary["repriced"] = not deal.get("skipped") and not deal.get("error")
    summary["repriceNote"] = deal.get("reason") if deal.get("skipped") else None
    return summary


class InsuranceSourceCommand(BaseModel):
    """Inhouse: insurance through the dealership, its premium part of the
    deal. Self: the customer arranged it, the premium is not (decision
    2026-09-30). Inhouse is the default."""

    source: Literal["INHOUSE", "SELF"]
    reason: str | None = Field(default=None, max_length=1000)


def set_insurance_source(
    connection: Connection, *, tenant_id: str, journey_id: UUID, source: str, actor_id: str,
    reason: str | None, correlation_id: str | None, via: str,
) -> None:
    """Record the PC's Inhouse / Self confirmation and let the checks rerun."""
    connection.execute(
        text(
            """
            INSERT INTO auditcore.insurance_records (
                tenant_id, journey_id, insurance_source, insurance_source_set_by_actor_id,
                insurance_source_set_at_utc, source_kind
            ) VALUES (:t, :j, :source, :actor, now(), 'OPERATIONAL_INPUT')
            ON CONFLICT (tenant_id, journey_id) DO UPDATE
               SET insurance_source=EXCLUDED.insurance_source,
                   insurance_source_set_by_actor_id=EXCLUDED.insurance_source_set_by_actor_id,
                   insurance_source_set_at_utc=now(),
                   updated_at_utc=now(),
                   version_no=auditcore.insurance_records.version_no+1
            """
        ),
        {"t": tenant_id, "j": journey_id, "source": source, "actor": actor_id},
    )
    record_activity(
        connection, tenant_id=tenant_id, journey_id=journey_id, event_type="INSURANCE_SOURCE_SET",
        subject_type="JOURNEY", subject_id=str(journey_id),
        details={"source": source, "reason": reason or None, "via": via},
        correlation_id=correlation_id,
    )
    note_facts_changed(connection, tenant_id=tenant_id, journey_id=journey_id,
                       reason="INSURANCE_SOURCE_SET", correlation_id=correlation_id)
    _refresh_classification(connection, tenant_id=tenant_id, journey_id=journey_id)


def _refresh_classification(connection: Connection, *, tenant_id: str, journey_id: UUID) -> None:
    """The stored Deal Type / insurance decision follows a person's own call at once
    (uc03_p2_journey_classification); the worker's recompute keeps it current after."""
    from audit_core.uc03_p2_journey_classification import refresh

    refresh(connection, tenant_id=tenant_id, journey_id=journey_id)


@router.put("/journeys/{journey_id}/insurance-source")
def put_insurance_source(
    tenant_id: str,
    journey_id: UUID,
    command: InsuranceSourceCommand,
    request: Request,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    from audit_core.uc03_p2_journey360 import deal

    _auth(connection, tenant_id, journey_id, human_principal, authorization_client, _UPDATE)
    reason = (command.reason or "").strip()
    # The documents decide before the PC (product owner 2026-11-29): an answer they contradict
    # is not taken. What a document shows is changed by correcting its reading, not here.
    from audit_core.uc03_insurance_source import document_verdict

    verdict = document_verdict(connection, tenant_id=tenant_id, journey_id=journey_id)
    if verdict is not None and not verdict.get("onPcWord") and verdict["source"] != command.source:
        shown = "in-house" if verdict["source"] == "INHOUSE" else "the customer's own (Self)"
        raise HTTPException(status_code=409, detail=(
            f"The documents show this insurance is {shown}: {verdict['basis']} The documents decide; "
            "if a document was read wrongly, correct its reading."))
    if command.source == "SELF" and len(reason) < 5:
        raise HTTPException(status_code=422, detail="Say briefly how you know the customer arranged their own insurance.")
    set_insurance_source(
        connection, tenant_id=tenant_id, journey_id=journey_id, source=command.source,
        actor_id=human_principal.subject, reason=reason or None, correlation_id=get_correlation_id(request),
        via="DEAL_TAB",
    )
    return deal(connection, tenant_id=tenant_id, journey_id=journey_id)["insurance"]


class DealTypeCommand(BaseModel):
    """The Team Lead's Deal Type for a journey (product owner 2026-11-11): MR, Lease
    or Bulk -- theirs alone -- or Inscope / Outscope where the rule cannot decide or
    is to be overruled. ``RULE`` hands the journey back to the rule."""

    dealType: Literal["INSCOPE", "OUTSCOPE", "MR", "LEASE", "BULK", "RULE"]
    reason: str | None = Field(default=None, max_length=1000)


@router.get("/journeys/{journey_id}/classification")
def get_classification(
    tenant_id: str,
    journey_id: UUID,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    from audit_core.uc03_p2_journey_classification import view

    _auth(connection, tenant_id, journey_id, human_principal, authorization_client, _READ)
    return view(connection, tenant_id=tenant_id, journey_id=journey_id)


class DealTypeForManyCommand(DealTypeCommand):
    """One Deal Type for several journeys in one go (a bulk order is many journeys)."""

    journeyIds: list[UUID] = Field(min_length=1, max_length=200)


def _deal_type_role(connection, tenant_id, journey_id, principal, client) -> str:
    """The Team Lead, Project Manager or Reviewer setting a Deal Type (product owner
    2026-11-11). The Team Lead's bundle has audit.work.update, the Reviewer's
    audit.journey.update: either opens the door, the role is what limits it."""
    from audit_core.uc03_p2_access import authorize_p2_any
    from audit_core.uc03_p2_journey_classification import DEAL_TYPE_ROLES

    access = authorize_p2_any(
        connection, tenant_id=tenant_id, journey_id=journey_id, human_principal=principal,
        authorization_client=client, permission_keys=("audit.work.update", "audit.journey.update"),
    )
    roles = {str(r or "").upper() for r in (access.operating_role, access.functional_role)}
    role = next((r for r in DEAL_TYPE_ROLES if r in roles), None)
    if role is None:
        raise HTTPException(status_code=403, detail="Only a Team Lead or a Reviewer can set the Deal Type.")
    return role


@router.post("/journeys:deal-type")
def post_deal_type_for_many(
    tenant_id: str,
    command: DealTypeForManyCommand,
    request: Request,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    """The Team Lead or Reviewer sets one Deal Type on the journeys they picked (found
    by customer name or mobile number on the journey list), without opening each."""
    from audit_core.uc03_p2_journey_classification import set_deal_type_for_many

    role = _deal_type_role(connection, tenant_id, None, human_principal, authorization_client)
    reason = (command.reason or "").strip()
    if len(reason) < 5:
        raise HTTPException(status_code=422, detail="Give a short reason for this Deal Type.")
    return set_deal_type_for_many(
        connection, tenant_id=tenant_id, journey_ids=command.journeyIds,
        deal_type=None if command.dealType == "RULE" else command.dealType, reason=reason,
        actor_id=human_principal.subject, role=role, correlation_id=get_correlation_id(request),
    )


@router.put("/journeys/{journey_id}/deal-type")
def put_deal_type(
    tenant_id: str,
    journey_id: UUID,
    command: DealTypeCommand,
    request: Request,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    from audit_core.uc03_p2_journey_classification import set_tl_deal_type

    role = _deal_type_role(connection, tenant_id, journey_id, human_principal, authorization_client)
    reason = (command.reason or "").strip()
    if len(reason) < 5:
        raise HTTPException(status_code=422, detail="Give a short reason for this Deal Type.")
    return set_tl_deal_type(
        connection, tenant_id=tenant_id, journey_id=journey_id,
        deal_type=None if command.dealType == "RULE" else command.dealType, reason=reason,
        actor_id=human_principal.subject, role=role, correlation_id=get_correlation_id(request),
    )


class ManagementReferralCommand(BaseModel):
    """Opt a journey into the Management Referral (MR) discount with the
    approved amount and the reason, or opt it out (decision 2026-09-30).
    A Team Lead's call; the process follows."""

    opted: bool
    amount: Decimal | None = Field(default=None, gt=0)
    reason: str | None = Field(default=None, max_length=1000)


def set_management_referral(
    connection: Connection, *, tenant_id: str, journey_id: UUID, opted: bool, amount: Decimal | None,
    reason: str, actor_id: str, role: str, correlation_id: str | None, via: str,
) -> dict[str, Any]:
    """Record the Team Lead's MR decision (from the Deal tab or the MR task)
    and let the checks rerun."""
    from audit_core.uc03_p2_journey360 import management_referral

    connection.execute(
        text(
            """
            INSERT INTO auditcore.p2_management_referrals (
                tenant_id, journey_id, opted, amount, reason, set_by_actor_id, set_by_role, set_at_utc
            ) VALUES (:t, :j, :opted, :amount, :reason, :actor, :role, now())
            ON CONFLICT (tenant_id, journey_id) DO UPDATE
               SET opted=EXCLUDED.opted, amount=EXCLUDED.amount, reason=EXCLUDED.reason,
                   set_by_actor_id=EXCLUDED.set_by_actor_id, set_by_role=EXCLUDED.set_by_role, set_at_utc=now()
            """
        ),
        {"t": tenant_id, "j": journey_id, "opted": opted, "amount": amount if opted else None, "reason": reason,
         "actor": actor_id, "role": role},
    )
    record_activity(
        connection, tenant_id=tenant_id, journey_id=journey_id, event_type="MANAGEMENT_REFERRAL_SET",
        subject_type="JOURNEY", subject_id=str(journey_id),
        details={"opted": opted, "amount": str(amount) if opted and amount else None, "reason": reason,
                 "role": role, "via": via},
        correlation_id=correlation_id,
    )
    note_facts_changed(connection, tenant_id=tenant_id, journey_id=journey_id,
                       reason="MANAGEMENT_REFERRAL_SET", correlation_id=correlation_id)
    _refresh_classification(connection, tenant_id=tenant_id, journey_id=journey_id)
    return management_referral(connection, tenant_id=tenant_id, journey_id=journey_id)


@router.put("/journeys/{journey_id}/management-referral")
def put_management_referral(
    tenant_id: str,
    journey_id: UUID,
    command: ManagementReferralCommand,
    request: Request,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    # Team Lead work: the TL bundle has audit.work.update, not journey.update.
    access = _auth(connection, tenant_id, journey_id, human_principal, authorization_client, "audit.work.update")
    roles = {str(r or "").upper() for r in (access.operating_role, access.functional_role)}
    role = next((r for r in ("TL", "PM") if r in roles), None)
    if role is None:
        raise HTTPException(status_code=403, detail="Only a Team Lead can set the Management Referral discount.")
    reason = (command.reason or "").strip()
    if command.opted and command.amount is None:
        raise HTTPException(status_code=422, detail="Give the approved MR amount.")
    if len(reason) < 5:
        raise HTTPException(status_code=422, detail="Give a short reason for this MR decision.")
    return set_management_referral(
        connection, tenant_id=tenant_id, journey_id=journey_id, opted=command.opted, amount=command.amount,
        reason=reason, actor_id=human_principal.subject, role=role, correlation_id=get_correlation_id(request),
        via="DEAL_TAB",
    )


@router.get("/journeys/{journey_id}/standard")
def get_journey_standard(
    tenant_id: str,
    journey_id: UUID,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
    corporateCode: str | None = None,
    corporateName: str | None = None,
) -> dict[str, Any]:
    """The full standard block for this journey's vehicle on its pricing
    date: the SKU standard API answered from the journey's own facts (the
    resolved SKU, the pricing date, the registration basis, whether an
    exchange is taken). Decision 2026-09-30, the Deal tab's source."""
    from audit_core.uc03_masters_alignment import registration_basis
    from audit_core.uc03_sku_standard import (
        catalogue_rows,
        price_version_on,
        standard_for_sku,
    )

    _auth(connection, tenant_id, journey_id, human_principal, authorization_client, _READ)
    row = _pricing_row(connection, tenant_id=tenant_id, journey_id=journey_id)
    on = row["pricing_effective_on"] or booking_date_for_pricing(connection, tenant_id=tenant_id, journey_id=journey_id, row=row)
    base: dict[str, Any] = {
        "journeyId": str(journey_id), "on": on, "skuCode": row.get("sku_code"),
        "model": row.get("model_name_snapshot"), "variant": row.get("variant_name_snapshot"),
    }
    if on is None:
        return {**base, "available": False, "reason": "No booking date yet: enter it on the booking form."}
    if row.get("product_sku_id") is None:
        return {**base, "available": False, "reason": "The vehicle model is not identified yet."}
    version = price_version_on(connection, tenant_id=tenant_id, on=on)
    if version is None:
        return {**base, "available": False, "reason": f"No price list is effective on {on.isoformat()}."}
    sku_row = next((r for r in catalogue_rows(connection, tenant_id=tenant_id, price_list_version_id=version["priceListVersionId"])
                    if r["product_sku_id"] == row["product_sku_id"]), None)
    if sku_row is None:
        return {**base, "available": False, "reason": "The price list effective on the pricing date does not price this vehicle."}
    basis = registration_basis(customer_type_code=row.get("customer_type_code"),
                               registration_type_code=row.get("registration_type_code"))
    return {
        **base, "available": True,
        **standard_for_sku(
            connection, tenant_id=tenant_id, on=on, row=sku_row, version=version, basis=basis,
            corporate_code=corporateCode, corporate_name=corporateName,
        ),
    }


@router.post("/journeys/{journey_id}:recheck", status_code=202)
def recheck_journey(
    tenant_id: str,
    journey_id: UUID,
    request: Request,
    human_principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    authorization_client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    """Pick up documents that finished late, recompute the stage and re-run
    every check now. Idempotent: repeated clicks coalesce in the queue."""
    _auth(connection, tenant_id, journey_id, human_principal, authorization_client, _UPDATE)
    correlation_id = get_correlation_id(request)
    # A page shown as "nothing read" gets its values copied from DI once
    # more (a read of what DI already holds, never a re-upload or re-read).
    connection.execute(
        text(
            """
            UPDATE auditcore.p2_document_queue
            SET queue_status='SYNCING_TO_AUDIT_CORE', status_reason=NULL, updated_at_utc=now()
            WHERE tenant_id=:t AND journey_id=:j AND queue_status='NEEDS_REVIEW' AND di_document_id IS NOT NULL
            """
        ),
        {"t": tenant_id, "j": journey_id},
    )
    # Decision 2026-10-01 ("Re-sync with Document Intelligence"): every page
    # DI has held too long, or settled without reading, is asked for again
    # (one reading of the document DI holds, never a re-upload) before the
    # reconcile copies whatever DI has finished.
    health = journey_document_health(connection, tenant_id=tenant_id, journey_id=journey_id)
    reread = [item for item in health["defects"] if item["state"] in ("STUCK", "NOT_READ")]
    for item in reread:
        request_page_reread(
            connection, tenant_id=tenant_id, journey_id=journey_id, queue_id=UUID(item["queueId"]),
            requested_by=human_principal.subject, correlation_id=correlation_id,
        )
    enqueue_work(
        connection, tenant_id=tenant_id, journey_id=journey_id, work_type="JOURNEY_RECONCILE",
        work_key=str(journey_id), payload={"reason": "MANUAL_RECHECK"}, correlation_id=correlation_id,
        delay_seconds=5 if reread else 0,
    )
    version = note_facts_changed(connection, tenant_id=tenant_id, journey_id=journey_id,
                                 reason="MANUAL_RECHECK", correlation_id=correlation_id)
    units = request_control_evaluation(
        connection, tenant_id=tenant_id, journey_id=journey_id, correlation_id=correlation_id,
        delay_seconds=0, force=True,
    )
    record_activity(
        connection, tenant_id=tenant_id, journey_id=journey_id, event_type="RECHECK_REQUESTED",
        subject_type="JOURNEY", subject_id=str(journey_id),
        details={"units": units, "pagesReread": len(reread)},
        correlation_id=correlation_id,
    )
    return {"journeyId": str(journey_id), "factVersion": version, "checks": units,
            "pagesReread": len(reread), "documentHealth": health["summary"]}
