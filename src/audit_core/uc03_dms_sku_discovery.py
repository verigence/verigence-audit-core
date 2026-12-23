"""DMS_SKU_DISCOVERY (2026-11-29): the SKU of a booking no document names, from the DMS dump.

Product owner, 29 Nov 2026: "use DMS dump for model discovery". The rule itself is the SKU
ladder's step 5 (uc03_model_resolution, ``_dms_target``): the DMS booking / delivery dump row
matched to the booking, its words naming exactly one SKU of the price list at the price the
booking form quotes. This job is how
the ladder gets to run when a dump arrives -- a booking form is read once, usually days before
the dump that names its vehicle is uploaded, and nothing else would look again.

Worker job ``DMS_SKU_DISCOVERY``: tag ``<tenant_id>:<label>``; ``reports`` may list journey ids
or journey references to limit it (a dump's match queues its own Journeys this way). Only
bookings a current dump row is matched to, with no SKU -- or, for revalidation ("do revalidation
by system", same day), with an automatic SKU no paper confirms by its price: one whose price is
not the booking form's, one the documents do not name. A SKU the booking form's words and price
agree on, an invoice's and a person's are never read here. Nor is one this job already set
(product owner 30 Nov 2026: "the rows which has been fixed, need not to fixed again"): a later
dump does not bring a booking the DMS settled back into the job.
A DRY RUN (what would be set, nothing written) unless the label ends with "-commit". Safe to
run again: a booking the DMS names no SKU for is read and left as it is.

The job a dump's match queues ("dump-<dump_id>-commit") runs with no dry run before it (product
owner 30 Nov 2026, of the dry run: "not every time"): the rule is the same on every dump, it sets
a SKU only where none stands or corrects a tentative one, at the booking form's price, and each
SKU records what it replaced. A run a person starts, as after a rule change, still needs its dry run.

    INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by)
    VALUES ('DMS_SKU_DISCOVERY', '<tenant_id>:dms-sku-2026-11-29', '{}', '<who>');
"""
from __future__ import annotations

from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import Connection, Engine, text

from audit_core.db import set_tenant_context

logger = structlog.get_logger(__name__)

JOB = "DMS_SKU_DISCOVERY"
# A dump's match does not queue its Journeys again within this many hours (a report or an
# export matches the dump again each time it is opened).
REQUEUE_HOURS = 6
# The label of the job a dump's match queues for its own Journeys: "dump-<dump_id>-commit".
DUMP_LABEL = "dump-"

_CANDIDATES_SQL = """
    SELECT j.journey_id, j.journey_reference
    FROM auditcore.journeys j
    LEFT JOIN auditcore.journey_products jp ON jp.tenant_id = j.tenant_id AND jp.journey_id = j.journey_id
    WHERE j.tenant_id = :t
      AND (jp.product_sku_id IS NULL OR jp.match_basis IN ('AUTO_PRICE_MISMATCH', 'AUTO_UNCONFIRMED', 'AUTO_LEGACY'))
      AND EXISTS (
        SELECT 1 FROM auditcore.p2_dms_dump_rows r
        JOIN auditcore.p2_dms_dumps d ON d.tenant_id = r.tenant_id AND d.dump_id = r.dump_id
        WHERE r.tenant_id = j.tenant_id AND r.journey_id = j.journey_id AND d.status = 'ACTIVE'
          AND r.outcome IN ('MATCHED', 'NOT_IN_TOOL')
          AND (NULLIF(btrim(r.model), '') IS NOT NULL OR NULLIF(btrim(r.variant), '') IS NOT NULL))
      AND (:all OR CAST(j.journey_id AS text) = ANY(:only) OR j.journey_reference = ANY(:only))
    ORDER BY j.created_at_utc, j.journey_id
"""


def _parse(tag: str) -> tuple[str, bool]:
    tenant_id, sep, label = (tag or "").partition(":")
    if not sep or not tenant_id.strip() or not label.strip():
        raise ValueError(f"{JOB}: tag must be '<tenant_id>:<label>'")
    return tenant_id.strip(), label.strip().endswith("-commit")


def is_dump_tag(tag: str | None) -> bool:
    """The job a dump's match queued for its own Journeys (``queue_for_dump``)."""
    _tenant, sep, label = str(tag or "").partition(":")
    return bool(sep) and label.strip().startswith(DUMP_LABEL)


def run_dms_sku_discovery(engine: Engine, tag: str, reports: list[str]) -> dict[str, Any]:
    from audit_core.uc03_async_sync_tasks import sync_model_resolution_with_escalation
    from audit_core.uc03_model_resolution import (
        booking_cancelled,
        dms_discovery_decision,
    )

    tenant_id, commit = _parse(tag)
    only = sorted({str(r).strip() for r in reports or [] if str(r).strip()})
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        journeys = [dict(r) for r in connection.execute(
            text(_CANDIDATES_SQL), {"t": tenant_id, "all": not only, "only": only}).mappings()]
    items: list[dict[str, Any]] = []
    counts = {"read": 0, "set": 0, "wouldSet": 0, "corrected": 0, "wouldCorrect": 0, "notNamed": 0, "cancelled": 0,
              "failed": 0}
    for journey in journeys:
        journey_id = UUID(str(journey["journey_id"]))
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                counts["read"] += 1
                if booking_cancelled(connection, tenant_id=tenant_id, journey_id=journey_id):
                    counts["cancelled"] += 1
                    continue
                decision = dms_discovery_decision(connection, tenant_id=tenant_id, journey_id=journey_id)
                if decision is None:
                    counts["notNamed"] += 1
                    continue
                item = {"journey": journey["journey_reference"], **decision}
                if commit:
                    result = sync_model_resolution_with_escalation(
                        connection, tenant_id=tenant_id, journey_id=journey_id, correlation_id=f"{JOB}:{tag}"[:120])
                    # The DMS set it, or (ladder step 6) it is the SKU an invoice and the DMS both name.
                    item["written"] = bool(result.get("resolved") and result.get("skuCode") == decision["sku"]
                                           and result.get("source") in ("DMS", "INVOICE"))
                    if result.get("error"):
                        item["error"] = f"{result.get('errorType')}: {result.get('errorMessage')}"
                    counts[("corrected" if decision.get("was") else "set") if item["written"] else "failed"] += 1
                else:
                    counts["wouldCorrect" if decision.get("was") else "wouldSet"] += 1
                items.append(item)
        except Exception as error:  # one booking never stops the rest
            counts["failed"] += 1
            items.append({"journey": journey["journey_reference"], "error": f"{type(error).__name__}: {str(error)[:300]}"})
            logger.warning("dms_sku_discovery_failed", journey_id=str(journey_id), exc_info=True)
    logger.info("dms_sku_discovery_done", tag=tag, commit=commit, **counts)
    return {"commit": commit, "journeys": len(journeys), **counts, "items": items}


def queue_for_dump(connection: Connection, *, tenant_id: str, dump_id: Any, journey_ids: list[str]) -> bool:
    """After a dump is matched: its Journeys with no SKU (or a tentative one) are queued for the
    ladder to read the dump; one the DMS already set is not queued again. Nothing is queued when there is none, or when this dump queued its
    Journeys in the last REQUEUE_HOURS. Returns whether a job was added."""
    if not journey_ids:
        return False
    waiting = [str(r[0]) for r in connection.execute(
        text("""
            SELECT j.journey_id FROM auditcore.journeys j
            LEFT JOIN auditcore.journey_products jp ON jp.tenant_id = j.tenant_id AND jp.journey_id = j.journey_id
            WHERE j.tenant_id = :t AND CAST(j.journey_id AS text) = ANY(:js)
              AND (jp.product_sku_id IS NULL OR jp.match_basis IN ('AUTO_PRICE_MISMATCH', 'AUTO_UNCONFIRMED', 'AUTO_LEGACY'))
        """),
        {"t": tenant_id, "js": sorted(set(journey_ids))})]
    if not waiting:
        return False
    job_tag = f"{tenant_id}:{DUMP_LABEL}{dump_id}-commit"
    recent = connection.execute(
        text("SELECT 1 FROM auditcore.p2_worker_jobs WHERE job_kind = :k AND tag = :tag "
             "AND (status IN ('PENDING', 'RUNNING') OR requested_at_utc > now() - make_interval(hours => :h)) LIMIT 1"),
        {"k": JOB, "tag": job_tag, "h": REQUEUE_HOURS}).first()
    if recent is not None:
        return False
    connection.execute(
        text("INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by) "
             "VALUES (:k, :tag, :reports, 'dms-dump-match')"),
        {"k": JOB, "tag": job_tag, "reports": sorted(waiting)})
    return True


__all__ = ["DUMP_LABEL", "JOB", "is_dump_tag", "queue_for_dump", "run_dms_sku_discovery"]
