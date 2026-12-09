"""UC03 Phase 2 durable worker.

Run as a separate process:
    python -m audit_core.uc03_p2_worker

The API process never executes document splitting, DI upload/finalize, rule
verification or reconciliation inline. Work is claimed from auditcore.p2_work_queue
with SKIP LOCKED under Tenant RLS and retried durably.

Queue contract:
- Every claim writes a fresh lease_token. Completion, failure and reschedule
  only apply while the caller still owns that lease, so a worker whose lease
  expired can never overwrite the outcome of the worker that reclaimed it.
- attempt_count counts failures only (including a reclaimed expired lease,
  which means the previous worker died mid-item). Polling reschedules are not
  failures; long waits are bounded by per-page deadlines instead.
- requested_version is a monotonically increasing "dirty" counter. Re-enqueueing
  an item that is currently being processed bumps it, and completion requeues
  the item when a newer request arrived while it ran, so no request is lost.
- No DB transaction is held open across DI, Security or object-storage calls.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import random
import signal
import socket
import threading
import time
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ThreadPoolExecutor,
    as_completed,
    wait,
)
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import structlog
from httpx import HTTPStatusError, TransportError
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError
from sqlalchemy import Connection, Engine, text

from audit_core import (
    job_reads,
    job_schedule,
    memory_release,
    sleep_window,
    system_switch,
)
from audit_core import uc03_p2_runtime as _runtime
from audit_core.config import SettingsError, load_settings
from audit_core.db import set_platform_super_admin_context, set_tenant_context
from audit_core.dependencies import get_engine
from audit_core.di_capture_v2_client import DiCaptureV2Error
from audit_core.logging_config import configure_logging, exception_summary, redact_text
from audit_core.otel import install_correlation_propagation
from audit_core.platform_health import start_heartbeat_thread
from audit_core.shared_reads import shared
from audit_core.uc03_db_transient import work_item_scope
from audit_core.uc03_document_capture_v2 import (
    _DI_AUDIENCE,
    _candidate_type_keys,
    _ensure_di_context,
    _requirement_refs_by_document_type_key,
    _requirements_with_open_slot,
    get_di_capture_v2_client,
    get_di_client,
    get_security_oauth_client,
)
from audit_core.uc03_insurance_source import sync_insurance_source_task
from audit_core.uc03_p2_controls import (
    evaluate_unit,
    mark_unit_controls,
    request_control_evaluation,
)
from audit_core.uc03_p2_customer import follow_entered_name, sync_customer_name
from audit_core.uc03_p2_grouping import (
    PageFact,
    merge_pdf_pages,
    needs_document_upload,
    plan_documents,
    read_once_di_types,
)
from audit_core.uc03_p2_journey_classification import sync_classification
from audit_core.uc03_p2_object_keys import root_of
from audit_core.uc03_p2_price_variance import (
    backfill_price_variance,
    refresh_price_variance,
)
from audit_core.uc03_p2_read_skip import gemini_tier, read_skip_types
from audit_core.uc03_p2_registry import get_registry
from audit_core.uc03_p2_retry_stop import (
    STOPPED_CODE,
    STOPPED_EVENT,
    automatic_retry_stop_reason,
    stop_reason_text,
    stopped_details,
)
from audit_core.uc03_p2_runtime import (
    DAYEND_SWEEP_DEFAULT_UTC,
    claim_scheduled_run,
    enqueue_work,
    fact_fingerprint,
    hhmm,
    mark_derived_writes,
    note_facts_changed,
    record_activity,
    request_page_reread,
    requeue_page_for_ingest,
    swept_pending_sql,
)
from audit_core.uc03_p2_stage import recompute_journey_stage
from audit_core.uc03_p2_storage import (
    P2DocumentStorageError,
    get_p2_document_storage,
    send_stored_to_upload_address,
)
from audit_core.uc03_p2_task_producer import (
    FILE_NOT_SPLIT_IN_TIME_REASON,
    FILE_NOT_UPLOADED_IN_TIME_REASON,
    SETUP_FAILURE_CODE,
    SETUP_PAGE_TEXT,
    apply_control_transitions,
    raise_or_refresh,
    sync_booking_date_task,
    sync_booking_form_missing_task,
    sync_dead_work_tasks,
    sync_delivery_review_task,
    sync_document_missing_tasks,
    sync_field_review_tasks,
    sync_large_upload_tasks,
    sync_name_consistency_tasks,
    sync_processing_failure_tasks,
    sync_unclassified_page_tasks,
    sync_vehicle_photo_task,
)
from audit_core.uc03_p2_upload_accept import accept_upload
from audit_core.uc03_p2_workflow import mark_delivery_reviewed
from audit_core.uc03_unified_document_capture import (
    _merged_candidate_requirements,
    _receipt_defaults_to_delivery,
    _requirements_owned_by_stage,
    apply_di_classification,
)

logger = structlog.get_logger(__name__)

# Retries for a step that hit a transient fault (the document service or
# storage down, rate limited): spread out so a surge never piles retries
# onto itself (decision 2026-10-01: 15, 30, 60 and 120 minutes), then the
# PC is told. A fault that cannot recover (the document service
# refused the request, an unreadable file) is told at once.
_RETRY_DELAYS_SECONDS = (900, 1800, 3600, 7200)
_MAX_ATTEMPTS = int(os.environ.get("P2_WORKER_MAX_ATTEMPTS", str(len(_RETRY_DELAYS_SECONDS) + 1)))
# A document's own processing steps -- splitting the upload into pages,
# sending a page to Document Intelligence, asking DI to read a page again,
# sending a merged document -- follow the product owner's rule of
# 2026-10-21 instead: a technical failure (the document service or storage
# not answering or answering with an error, a timeout) is tried at T0, again
# at T0+10 and T0+20 minutes, and then the page FAILS and the PC gets the
# "Document to resubmit" task. No file takes more than 30 minutes
# (fail_unsettled_pages).
_DOCUMENT_WORK_TYPES = frozenset({"DOCUMENT_INGEST", "SPLIT_BATCH", "PAGE_REREAD", "BATCH_GROUP"})
_DOCUMENT_RETRY_DELAYS_SECONDS = (600, 600)
_DOCUMENT_MAX_ATTEMPTS = len(_DOCUMENT_RETRY_DELAYS_SECONDS) + 1
# Polling DI for results (the journey reconcile) never stretches to hours on
# a few DI timeouts (2026-10-20 review): 1, 2, then every 5 minutes, and a
# poll that works resets the count (_reschedule). After an hour of failures
# in a row the step stops and the Team Lead is told (_mark_dead).
_POLL_WORK_TYPES = frozenset({"JOURNEY_RECONCILE", "DOCUMENT_RECONCILE"})
# A page failed on the clock, or uploaded again, has its DI document deleted
# (review of #469, 2026-10-21): DI stops reading it, nothing is read twice.
WITHDRAW_WORK_TYPE = "DI_DOCUMENT_WITHDRAW"
# The same file uploaded again is deleted by the system (2026-10-31, uc03_p2_same_file).
SAME_FILE_DELETE_WORK_TYPE = "SAME_FILE_DELETE"
_POLL_RETRY_DELAYS_SECONDS = (60, 120, 300)
_POLL_MAX_ATTEMPTS = 13


def _ladder(work_type: str, payload: dict[str, Any] | None = None) -> tuple[tuple[int, ...], int]:
    # Deleting a given-up page at DI is retried like a poll: soon, then
    # every 5 minutes, for about an hour (then the Team Lead is told).
    # Deleting the same file uploaded again (2026-10-31) is retried the same
    # way: Document Intelligence or R2 not answering is soon over.
    if work_type in _POLL_WORK_TYPES or work_type in (WITHDRAW_WORK_TYPE, SAME_FILE_DELETE_WORK_TYPE):
        return _POLL_RETRY_DELAYS_SECONDS, _POLL_MAX_ATTEMPTS
    if work_type in _DOCUMENT_WORK_TYPES:
        return _DOCUMENT_RETRY_DELAYS_SECONDS, _DOCUMENT_MAX_ATTEMPTS
    # Background recomputation (stage, task verification, controls) keeps
    # the spread-out ladder of 2026-10-01: the PC does not wait on it.
    return _RETRY_DELAYS_SECONDS, _MAX_ATTEMPTS


# A page the PC uploads again after DI refused it for scan quality (faded,
# blurred, small) is read: the PC has looked at it and sent it again
# (product owner 2026-11-06: "I have seen pics being correct only ... we have
# to take the same page and upload"). DI's verdict for the same bytes never
# changes -- 26 such pages in 10 days, every one refused again -- so without
# this a readable page could never get in. DI still measures and records the
# page's scores; only the refusal is waived. Empty, corrupt or oversized files
# are still refused.
UPLOADER_CONFIRMED_QUALITY = "UPLOADER_CONFIRMED"


def page_refused_for_scan_quality_before(connection: Connection, *, tenant_id: str, queue_id: Any) -> bool:
    """True when this unit (a page, or any page merged into this document)
    replaced a copy of itself that DI refused for scan quality
    (``quality_confirmed``, set when the page was split)."""
    return bool(connection.execute(
        text(
            """
            SELECT EXISTS (
                SELECT 1 FROM auditcore.p2_document_queue q
                WHERE q.tenant_id=:t AND q.quality_confirmed
                  AND (q.queue_id=:id OR q.merged_into_queue_id=:id)
            )
            """
        ),
        {"t": tenant_id, "id": queue_id},
    ).scalar())


_CARRIED_UPLOAD = "dup-merge-"


def carried_scan_confirmed(connection: Connection, *, tenant_id: str, batch_id: Any) -> bool:
    """True when this upload is a page the system carried from another booking
    (uc03_duplicate_merge._copy_unit: ``dup-merge-<the unit it was carried from>``) and a person
    had confirmed that page's scan as good there (``quality_confirmed``). The person's word is
    about the page, and goes with it.

    Live 3 Dec 2026: an RTO receipt refused as blurred on UTK-RM-261103-005 was read after a
    person confirmed the scan; carried to its vehicle's booking UTK-RM-261125-002, the same
    bytes were refused as blurred again and the PC was asked to re-scan a page already read."""
    client_upload_id = connection.execute(
        text("SELECT client_upload_id FROM auditcore.p2_upload_batches WHERE tenant_id=:t AND batch_id=:b"),
        {"t": tenant_id, "b": batch_id},
    ).scalar_one_or_none()
    if not str(client_upload_id or "").startswith(_CARRIED_UPLOAD):
        return False
    try:
        source = UUID(str(client_upload_id)[len(_CARRIED_UPLOAD):])
    except ValueError:
        return False
    return bool(connection.execute(
        text("SELECT quality_confirmed FROM auditcore.p2_document_queue WHERE tenant_id=:t AND queue_id=:q"),
        {"t": tenant_id, "q": source},
    ).scalar_one_or_none())


def _max_attempts(work_type: str, payload: dict[str, Any] | None = None) -> int:
    return _ladder(work_type, payload)[1]


def _retry_delay(work_type: str, attempts: int, payload: dict[str, Any] | None = None) -> int:
    """Seconds to wait after failed attempt ``attempts`` (numbered from 1)."""
    delays = _ladder(work_type, payload)[0]
    return delays[min(attempts, len(delays)) - 1]
_POLL_SECONDS = float(os.environ.get("P2_WORKER_POLL_SECONDS", "1.0"))
_MAX_PDF_PAGES = int(os.environ.get("P2_MAX_PDF_PAGES", "100"))
# 10 parallel items (2026-10-27, was 6): the container has 8 vCPU and the DB pool 30.
_WORKER_CONCURRENCY = max(1, int(os.environ.get("P2_WORKER_CONCURRENCY", "10")))
# Page work (split, read, re-read, group, withdraw) of one Journey side by side
# (2026-10-29: 6, was 3): it mostly waits on Document Intelligence, and a 20-page
# upload read three at a time waited behind itself. Journey work runs alone.
_PER_JOURNEY_CONCURRENCY = max(1, int(os.environ.get("P2_PER_JOURNEY_CONCURRENCY", "6")))
_LEASE_SECONDS = int(os.environ.get("P2_WORKER_LEASE_SECONDS", "600"))
_LEASE_RENEW_SECONDS = max(5, _LEASE_SECONDS // 3)
# While Document Intelligence still has a page in hand it is polled
# (_reconcile_delay); DI's own verdict, or DI no longer knowing the page,
# settles it. Product owner 2026-10-21 (replacing "load is never a failure"
# of 2026-09-30): a page still not settled 30 minutes after upload is failed
# (fail_unsettled_pages) and the PC resubmits it.
# A page the PC asked to recover from FAILED is looked
# up at DI first (_recover_page); only a PC's Retry ever sends it again.
# DI reports PROCESSED before the document-link sync has copied facts into
# Audit Core. Allow the sync this long before treating "no facts" as a result.
_FACT_SWEEP_SECONDS = float(os.environ.get("P2_FACT_SWEEP_SECONDS", "30"))
_FACT_SWEEP_WINDOW_MINUTES = int(os.environ.get("P2_FACT_SWEEP_WINDOW_MINUTES", "10"))
# When (UTC, HH:MM) the nightly review of deliveries in progress is queued.
# (A delivery review, not document processing: left as it was on 2026-10-22.)
_NIGHTLY_REVIEW_UTC = job_schedule.time_utc("NIGHTLY_REVIEW")  # set on the SuperAdmin Jobs page


# When (UTC, HH:MM) the day-end sweep clears the pages that ended FAILED from
# their Journeys: 02:00 IST = 20:30 UTC by default (product owner 2026-10-22);
# the one setting lives in uc03_p2_runtime because the PC's messages quote it.
_hhmm = hhmm
_DAYEND_SWEEP_DEFAULT_UTC = DAYEND_SWEEP_DEFAULT_UTC
# A worker that was down at the time still runs the missed sweep when it is
# back, for this long after the time; later, that night is skipped.
_DAYEND_CATCHUP = timedelta(hours=6)
_WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"

# Page states that still need DI/Audit Core progress.
_PAGE_ACTIVE_STATES = (
    "QUEUED", "PREPARING_PAGE", "DI_UPLOAD_PREPARING", "DI_UPLOADING",
    "DI_FINALIZING", "CLASSIFYING", "EXTRACTING", "SYNCING_TO_AUDIT_CORE",
    "RETRY_WAIT",
)
# A page in RETRY_WAIT is waiting for its ingest step to run again; the
# reconcile sweep leaves it alone until then.
# NEEDS_REVIEW is settled (no waiting loop), but it is re-read on every
# reconcile: a page marked "no fields" because the fact sync ran late turns
# READY as soon as its facts are in, instead of staying wrong for good.
_PAGE_RECONCILE_STATES = ("CLASSIFYING", "EXTRACTING", "SYNCING_TO_AUDIT_CORE", "NEEDS_REVIEW")
_PAGE_SETTLED_STATES = ("READY", "SUPPORTING", "NEEDS_REVIEW", "FAILED", "DEAD_LETTER", "CANCELLED")


class RescheduleWork(RuntimeError):
    def __init__(self, message: str, *, delay_seconds: int) -> None:
        super().__init__(message)
        self.delay_seconds = delay_seconds


class LeaseLost(RuntimeError):
    """The item was reclaimed by another worker; drop this result."""


class JourneyDeleted(RuntimeError):
    """The item deleted its own Journey (the same file uploaded again): its
    queue row went with the Journey, so there is nothing left to settle."""


@dataclass(frozen=True)
class WorkItem:
    tenant_id: str
    work_id: UUID
    journey_id: UUID
    work_type: str
    work_key: str
    payload: dict[str, Any]
    attempt_count: int
    requested_version: int | None
    correlation_id: str | None
    lease_token: UUID


def _active_tenants(engine: Engine) -> list[str]:
    with engine.begin() as connection:
        set_platform_super_admin_context(connection)
        tenants = list(
            connection.execute(
                text(
                    """
                    SELECT DISTINCT tenant_id
                    FROM auditcore.projects
                    WHERE project_status='ACTIVE'
                    """
                )
            ).scalars().all()
        )
    # Fairness: a busy tenant must not starve the others of worker slots.
    random.shuffle(tenants)
    return tenants


# Work on one Journey (2026-10-28). A page's own work (split, read, re-read,
# group, withdraw) may run up to _PER_JOURNEY_CONCURRENCY at a time: it waits on
# Document Intelligence and touches its own page. Work on the Journey as a whole
# -- control checks, reconcile, stage, task verification -- runs alone: two of
# them at once updated the same Deal, stage-flag, payment and product rows in a
# different order and Postgres killed one (881 deadlocks; the killed step was
# skipped and the item still reported success). A Journey item starts only
# when nothing else of its Journey is running and no page asked for before it
# is still waiting; a page asked for after it waits for it.
#
# "It" is the Journey item that is actually next (22 Nov 2026), not the oldest
# one waiting. The oldest can be a check, and a check lets the recompute go
# first: pages asked for after that check waited for it while the recompute,
# asked for again each time it ran, went ahead of it -- for an hour, until the
# time limit failed pages that had never been sent to be read (109 pages in 20
# Journeys on 21 Nov). An item asked for again joins the back of the line
# (_complete), so a page already waiting now always gets its turn before it.
PAGE_WORK_TYPES = ("SPLIT_BATCH", "DOCUMENT_INGEST", "PAGE_REREAD", "BATCH_GROUP", "DI_DOCUMENT_WITHDRAW")
# How long a deletion that has started holds its Journey's work back. A
# deletion takes seconds; one left STARTED by a crash stops holding it then.
DELETION_HOLD_MINUTES = 15

_CLAIM_SQL = text(
    """
    WITH inflight AS (
        SELECT journey_id, COUNT(*) AS running,
               COUNT(*) FILTER (WHERE work_type <> ALL(:page_types)) AS running_journey_work
        FROM auditcore.p2_work_queue
        WHERE tenant_id=:tenant_id
          AND work_status IN ('CLAIMED','PROCESSING')
          AND lease_expires_at_utc > now()
        GROUP BY journey_id
    ),
    ready AS (
        SELECT work_id, journey_id, queued_at_utc, (work_type = ANY(:page_types)) AS page_work,
               (work_type = ANY(:poll_types)) AS poll_work,
               row_number() OVER (PARTITION BY journey_id ORDER BY queued_at_utc, work_id) AS journey_rank,
               -- Among a Journey's own work its checks come last (2026-10-31):
               -- they read what the recompute, the reconcile and task
               -- verification settle, and a recompute asked for again now
               -- joins the back of the line (migration 0180) -- ahead of it,
               -- a check left from the previous change would run on unsettled
               -- facts and then once more after the recompute. The derived
               -- unit comes after the other checks: it reads their execution
               -- log, so run first it ran again on the next request. Pages
               -- keep their place by queue time.
               row_number() OVER (PARTITION BY journey_id, (work_type = ANY(:page_types))
                                  ORDER BY (work_type = 'CONTROL_EVALUATE'), (work_key LIKE '%:P2:DERIVED'),
                                           queued_at_utc, work_id)
                 AS journey_work_rank
        FROM auditcore.p2_work_queue
        WHERE tenant_id=:tenant_id
          AND (
            (work_status IN ('PENDING','RETRY_WAIT')
             AND (next_attempt_at_utc IS NULL OR next_attempt_at_utc <= now()))
            -- an item whose worker died is taken again whatever was asked for it
            -- meanwhile (a running item's next_attempt_at_utc is "asked again, not before")
            OR (work_status IN ('CLAIMED','PROCESSING') AND lease_expires_at_utc <= now())
          )
          -- A Journey being deleted gets no new work (2026-10-31): a check
          -- still writing its findings while the delete removed its rows
          -- deadlocked with it (the delete takes the audit tables' trigger
          -- locks). The delete waits for work already running
          -- (uc03_p2_journey_delete._wait_for_journey_work); only the
          -- delete's own item runs.
          AND (work_type = :same_file_delete OR NOT EXISTS (
                SELECT 1 FROM auditcore.p2_journey_deletions d
                WHERE d.tenant_id=:tenant_id AND d.journey_id=p2_work_queue.journey_id
                  AND d.deletion_status='STARTED'
                  AND d.requested_at_utc > now() - (:deletion_hold_minutes * interval '1 minute')))
    ),
    -- The Journey item that runs next, and the oldest page waiting.
    next_journey_work AS (
        SELECT journey_id, journey_rank FROM ready WHERE NOT page_work AND journey_work_rank = 1
    ),
    first_page_work AS (
        SELECT journey_id, MIN(journey_rank) AS journey_rank FROM ready WHERE page_work GROUP BY journey_id
    ),
    -- Journeys with reading waiting: a page to split, send or group, or the look
    -- at Document Intelligence for what it has read.
    reading_waits AS (
        SELECT DISTINCT journey_id FROM ready WHERE page_work OR poll_work
    ),
    eligible AS (
        SELECT r.work_id, r.queued_at_utc,
               CASE WHEN r.page_work THEN 0 WHEN w.journey_id IS NOT NULL THEN 1 ELSE 2 END AS claim_class
        FROM ready r
        LEFT JOIN inflight i ON i.journey_id=r.journey_id
        LEFT JOIN next_journey_work n ON n.journey_id=r.journey_id
        LEFT JOIN first_page_work p ON p.journey_id=r.journey_id
        LEFT JOIN reading_waits w ON w.journey_id=r.journey_id
        WHERE CASE
          WHEN r.page_work THEN
            COALESCE(i.running_journey_work, 0) = 0
            AND r.journey_work_rank + COALESCE(i.running, 0) <= :per_journey
            AND r.journey_rank < COALESCE(n.journey_rank, 2147483647)
          ELSE COALESCE(i.running, 0) = 0 AND r.journey_work_rank = 1
               AND r.journey_rank < COALESCE(p.journey_rank, 2147483647)
        END
        -- Reading first (2026-10-29): 383 of 554 pages failed by the 30-minute
        -- rule were never sent to Document Intelligence -- they waited behind
        -- control checks and recomputes. A page's work is claimed before any
        -- evaluation work, oldest first within each class.
        --
        -- All of the reading (22 Nov 2026), not only the sending. A page is read
        -- when its result is fetched too, and that look (JOURNEY_RECONCILE) stood
        -- in the checks' line: on 12 Nov a rules re-run asked for some 33,000
        -- checks at 3:10 pm and for 95 minutes no page's result was fetched --
        -- 136 pages Document Intelligence had been sent were failed "Not read
        -- within 30 minutes" (the same after the re-runs of 14, 16 and 21 Nov).
        -- So after the pages comes everything a waiting page or a waiting look
        -- needs: the look itself, and the Journey item that is before it in its
        -- own Journey's line (that item runs alone, so the page or the look
        -- waits for it -- it must not wait in the long line in its turn). Checks
        -- of Journeys with nothing to read keep their order behind these.
        ORDER BY claim_class, r.queued_at_utc, r.work_id
        LIMIT :limit
    )
    SELECT w.tenant_id, w.work_id, w.journey_id, w.work_type, w.work_key,
           w.payload, w.attempt_count, w.requested_version, w.correlation_id,
           (w.work_status IN ('CLAIMED','PROCESSING')) AS reclaimed
    FROM auditcore.p2_work_queue w
    JOIN eligible e ON e.work_id=w.work_id
    WHERE w.tenant_id=:tenant_id
    ORDER BY e.claim_class, w.queued_at_utc, w.work_id
    FOR UPDATE OF w SKIP LOCKED
    """
)


def _claim_for_tenant(engine: Engine, tenant_id: str, limit: int) -> list[WorkItem]:
    claimed: list[WorkItem] = []
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        rows = connection.execute(
            _CLAIM_SQL,
            {"tenant_id": tenant_id, "limit": limit, "per_journey": _PER_JOURNEY_CONCURRENCY,
             "page_types": list(PAGE_WORK_TYPES), "poll_types": sorted(_POLL_WORK_TYPES),
             "same_file_delete": SAME_FILE_DELETE_WORK_TYPE,
             "deletion_hold_minutes": DELETION_HOLD_MINUTES},
        ).mappings().all()
        for row in rows:
            token = uuid4()
            # A reclaimed expired lease means the previous worker died while
            # holding the item: that counts as a failed attempt, so a crash-
            # looping item eventually dead-letters instead of cycling forever.
            attempts = int(row["attempt_count"] or 0) + (1 if row["reclaimed"] else 0)
            item = _work_item(row, attempts=attempts, token=token)
            if row["reclaimed"] and attempts >= _max_attempts(str(row["work_type"]), dict(row["payload"] or {})):
                connection.execute(
                    text(
                        """
                        UPDATE auditcore.p2_work_queue
                        SET work_status='DEAD_LETTER', attempt_count=:attempts,
                            lease_token=NULL, lease_expires_at_utc=NULL,
                            last_error='Worker lease expired repeatedly while processing.',
                            updated_at_utc=now()
                        WHERE tenant_id=:tenant_id AND work_id=:work_id
                        """
                    ),
                    {"tenant_id": tenant_id, "work_id": row["work_id"], "attempts": attempts},
                )
                logger.error(
                    "p2_work_dead_lettered",
                    reason_code="LEASE_EXPIRED_REPEATEDLY",
                    error_category="TECHNICAL",
                    **_work_fields(item),
                )
                _mark_dead(
                    connection, item, attempts=attempts, retryable=True,
                    cause="Processing of this item was interrupted repeatedly.",
                    error="LeaseExpired: Worker lease expired repeatedly while processing.",
                )
                continue
            connection.execute(
                text(
                    """
                    UPDATE auditcore.p2_work_queue
                    SET work_status='CLAIMED',
                        attempt_count=:attempts,
                        claim_count=claim_count+1,
                        -- while it runs this holds when it was asked for again (enqueue_work)
                        next_attempt_at_utc=NULL,
                        lease_token=:token,
                        lease_expires_at_utc=now() + (:lease_seconds * interval '1 second'),
                        updated_at_utc=now()
                    WHERE tenant_id=:tenant_id AND work_id=:work_id
                    """
                ),
                {
                    "tenant_id": tenant_id,
                    "work_id": row["work_id"],
                    "attempts": attempts,
                    "token": token,
                    "lease_seconds": _LEASE_SECONDS,
                },
            )
            claimed.append(item)
    return claimed


def _work_item(row: Any, *, attempts: int, token: UUID) -> WorkItem:
    return WorkItem(
        tenant_id=str(row["tenant_id"]),
        work_id=UUID(str(row["work_id"])),
        journey_id=UUID(str(row["journey_id"])),
        work_type=str(row["work_type"]),
        work_key=str(row["work_key"]),
        payload=dict(row["payload"] or {}),
        attempt_count=attempts,
        requested_version=(
            int(row["requested_version"])
            if row["requested_version"] is not None
            else None
        ),
        correlation_id=row["correlation_id"],
        lease_token=token,
    )


def _work_correlation_id(work: WorkItem) -> str:
    # System-queued work (sweeps, recomputes) has no originating request; give it a stable id.
    return work.correlation_id or f"p2w-{work.work_id}"


def _work_fields(work: WorkItem) -> dict[str, Any]:
    """The identifiers every work log line carries."""
    return {
        "correlation_id": _work_correlation_id(work),
        "tenant_id": work.tenant_id,
        "journey_id": str(work.journey_id),
        "work_id": str(work.work_id),
        "work_type": work.work_type,
        "work_key": work.work_key,
        "attempt": work.attempt_count + 1,  # the attempt being made (1-based)
    }


def _owned(connection, work: WorkItem, *, lock: bool = True) -> dict[str, Any]:
    """Return the queue row if this worker still owns the lease, else raise."""
    row = connection.execute(
        text(
            f"""
            SELECT requested_version, lease_token
            FROM auditcore.p2_work_queue
            WHERE tenant_id=:tenant_id AND work_id=:work_id
            {"FOR UPDATE" if lock else ""}
            """
        ),
        {"tenant_id": work.tenant_id, "work_id": work.work_id},
    ).mappings().one_or_none()
    if row is None or row["lease_token"] != work.lease_token:
        raise LeaseLost(f"Lease lost for work item {work.work_id}")
    return dict(row)


def _complete(engine: Engine, work: WorkItem) -> None:
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        row = _owned(connection, work)
        latest_requested = (
            int(row["requested_version"]) if row["requested_version"] is not None else None
        )
        processed = work.requested_version
        stale_after_run = (
            latest_requested is not None
            and (processed is None or latest_requested > processed)
        )
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_work_queue
                SET work_status=CAST(:status AS varchar),
                    processed_version=COALESCE(CAST(:processed_version AS bigint), processed_version),
                    attempt_count=CASE WHEN CAST(:status AS varchar)='COMPLETED' THEN 0 ELSE attempt_count END,
                    -- asked for again while it ran: it joins the back of the line (2026-10-28)
                    queued_at_utc=CASE WHEN CAST(:status AS varchar)='PENDING' THEN now() ELSE queued_at_utc END,
                    -- ... and runs when it was asked for, not at once (22 Nov 2026): a
                    -- follow-up "in ten minutes" asked from inside the running recompute
                    -- ran it again straight away, every 7 seconds for an hour.
                    next_attempt_at_utc=CASE
                      WHEN CAST(:status AS varchar)='PENDING' AND next_attempt_at_utc > now()
                        THEN next_attempt_at_utc
                      ELSE NULL
                    END,
                    lease_token=NULL,
                    lease_expires_at_utc=NULL,
                    last_error=NULL,
                    updated_at_utc=now()
                WHERE tenant_id=:tenant_id AND work_id=:work_id
                """
            ),
            {
                "tenant_id": work.tenant_id,
                "work_id": work.work_id,
                "status": "PENDING" if stale_after_run else "COMPLETED",
                "processed_version": processed,
            },
        )
        if not stale_after_run:
            # A step that stopped earlier ran again: its task closes itself
            # (2026-10-20 re-review, R2).
            sync_dead_work_tasks(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)


def _reschedule(engine: Engine, work: WorkItem, exc: RescheduleWork) -> None:
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        row = _owned(connection, work)
        newer_request = (
            row["requested_version"] is not None
            and (work.requested_version is None or int(row["requested_version"]) > work.requested_version)
        )
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_work_queue
                SET work_status='PENDING',
                    -- asked for again while it ran: at the sooner of that time and its own wait
                    next_attempt_at_utc=CASE
                      WHEN :immediate THEN NULLIF(GREATEST(now(), LEAST(
                             COALESCE(next_attempt_at_utc, now()),
                             now() + (:delay_seconds * interval '1 second'))), now())
                      ELSE now() + (:delay_seconds * interval '1 second')
                    END,
                    -- the step ran and only has to wait: earlier failures no
                    -- longer count toward its limit (2026-10-20 review)
                    attempt_count=0,
                    -- it ran: when it is due again it joins the back of the line (2026-10-28)
                    queued_at_utc=now(),
                    lease_token=NULL,
                    lease_expires_at_utc=NULL,
                    last_error=:last_error,
                    updated_at_utc=now()
                WHERE tenant_id=:tenant_id AND work_id=:work_id
                """
            ),
            {
                "tenant_id": work.tenant_id,
                "work_id": work.work_id,
                "immediate": newer_request,
                "delay_seconds": max(1, exc.delay_seconds),
                "last_error": str(exc)[:1800],
            },
        )


def _di_error_body(exc: DiCaptureV2Error) -> dict[str, Any]:
    try:
        body = json.loads(exc.detail)
    except (TypeError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def _is_retryable(exc: Exception) -> bool:
    """Whether trying again can help: the document service says so when it
    answers, else its status code does; an unreadable file never recovers."""
    if isinstance(exc, DiCaptureV2Error):
        flag = _di_error_body(exc).get("retryable")
        if isinstance(flag, bool):
            return flag
        return exc.status_code in (408, 425, 429) or exc.status_code >= 500
    # A programming error fails the same way every time; retrying for an hour and a half only
    # delays the PC's task. It is logged as TECHNICAL with its location.
    return not isinstance(exc, (ValueError, *_PROGRAMMING_ERRORS))


_PROGRAMMING_ERRORS = (TypeError, AttributeError, NameError, KeyError, IndexError, AssertionError, NotImplementedError)


def _plain_cause(exc: Exception) -> str:
    """Why the step failed, in words a PC can act on."""
    if isinstance(exc, DiCaptureV2Error):
        body = _di_error_body(exc)
        what = body.get("detail") or body.get("title")
        if isinstance(what, str) and what.strip():
            return f"The document service could not accept this page: {redact_text(what, 200)}"
        return "The document service could not accept this page."
    if isinstance(exc, ValueError):
        # Our own ValueErrors describe the file ("Encrypted PDF is not supported", ...).
        return redact_text(str(exc)) or "The file could not be read."
    return "The page could not be processed because of a system problem."


def _delay_text(seconds: int) -> str:
    if seconds >= 3600:
        return f"{seconds // 3600} hour" + ("" if seconds < 7200 else "s")
    return f"{max(1, seconds // 60)} minute" + ("" if seconds < 120 else "s")


def _technical_cause(exc: Exception) -> str:
    """What failed, in the PC's words, for a fault that trying again can fix
    (product owner's rule 2026-10-20: say which case it is)."""
    if isinstance(exc, TransportError) or (
        isinstance(exc, DiCaptureV2Error) and str(exc.detail).startswith("DI V2 request failed")
    ):
        return "Document service didn't respond"
    if isinstance(exc, DiCaptureV2Error):
        return "Document service returned an error"
    if isinstance(exc, HTTPStatusError):
        return "Document storage returned an error"
    return "A system problem stopped this page"


_ATTEMPT_WORDS = {1: "once", 2: "twice", 3: "3 times (at once, then 10 and 20 minutes later)"}


def _fail(engine: Engine, work: WorkItem, exc: Exception) -> None:
    attempts = work.attempt_count + 1
    retryable = _is_retryable(exc)
    terminal = (not retryable) or attempts >= _max_attempts(work.work_type, work.payload)
    delay = _retry_delay(work.work_type, attempts, work.payload)
    # A technical fault on a document's own step is told as such once its
    # three attempts (T0, +10, +20 minutes) are spent (2026-10-21); a
    # refusal keeps its own reason.
    cause = (
        f"{_technical_cause(exc)} — tried {_ATTEMPT_WORDS.get(attempts, f'{attempts} times')}."
        if retryable and work.work_type in _DOCUMENT_WORK_TYPES
        else _plain_cause(exc)
    )
    summary = exception_summary(exc)
    # Stored and shown in the batch view: class + redacted message + where it failed.
    error = summary["exc_type"] + (f": {summary['exc_message']}" if "exc_message" in summary else "")
    error = error[:900]
    if summary["exc_stack"]:
        error += f" (at {summary['exc_stack'][-1]})"
    fields = {**_work_fields(work), "retryable": retryable, **summary}
    if terminal:
        logger.error("p2_work_dead_lettered", error_category=_failure_category(exc), **fields)
    else:
        logger.warning("p2_work_retry_scheduled", error_category=_failure_category(exc),
                       retry_in_seconds=delay, **fields)
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        _owned(connection, work)
        if not terminal and work.work_type in _PAGE_RETRY_WORK_TYPES:
            # Product owner 2026-10-27: once the PC has closed the page's
            # task, no automatic retry (uc03_p2_retry_stop); while it is
            # open, the T0 / +10 / +20 minute retries run as before.
            why = automatic_retry_stop_reason(connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
                                              queue_id=work.work_key)
            if why:
                _stop_automatic_retry(connection, work, why=why, error=error, attempts=attempts, cancel_work=True)
                return
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_work_queue
                SET work_status=:status,
                    attempt_count=:attempts,
                    next_attempt_at_utc=CASE
                      WHEN :terminal THEN NULL
                      ELSE now() + (:delay_seconds * interval '1 second')
                    END,
                    lease_token=NULL,
                    lease_expires_at_utc=NULL,
                    last_error=:last_error,
                    updated_at_utc=now()
                WHERE tenant_id=:tenant_id AND work_id=:work_id
                """
            ),
            {
                "tenant_id": work.tenant_id,
                "work_id": work.work_id,
                "status": "DEAD_LETTER" if terminal else "RETRY_WAIT",
                "attempts": attempts,
                "terminal": terminal,
                "delay_seconds": delay,
                "last_error": error,
            },
        )
        if not terminal:
            if work.work_type == "DOCUMENT_INGEST":
                _settle_page(
                    connection,
                    tenant_id=work.tenant_id,
                    queue_id=UUID(work.work_key),
                    status="RETRY_WAIT",
                    reason=(f"{_technical_cause(exc)} — trying again in {_delay_text(delay)} "
                            f"(attempt {attempts} of {_max_attempts(work.work_type)}). Nothing to do yet."),
                    last_error=error,
                )
                # The file's task turns into "Document to resubmit" if the
                # last attempt fails too, and closes itself if it works.
                sync_processing_failure_tasks(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)
            return
        _mark_dead(connection, work, attempts=attempts, retryable=retryable, cause=cause, error=error)


# The page steps whose automatic retries stop once the PC closed the task.
_PAGE_RETRY_WORK_TYPES = frozenset({"DOCUMENT_INGEST", "PAGE_REREAD"})


def _stop_automatic_retry(
    connection, work: WorkItem, *, why: str, error: str | None, attempts: int | None, cancel_work: bool,
) -> None:
    """Do not try this page again by itself (uc03_p2_retry_stop). The work
    item is cancelled (``cancel_work``; otherwise the caller completes it),
    a page still in hand is failed with the reason -- a page already settled
    (kept as Others, removed, failed) is left as it is -- and the decision is
    recorded. The file's tasks are refreshed as for any failed page."""
    logger.info("p2_work_retry_stopped", why=why, **_work_fields(work))
    if cancel_work:
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_work_queue
                SET work_status='CANCELLED', attempt_count=COALESCE(:attempts, attempt_count),
                    next_attempt_at_utc=NULL, lease_token=NULL, lease_expires_at_utc=NULL,
                    last_error=:error, updated_at_utc=now()
                WHERE tenant_id=:tenant_id AND work_id=:work_id
                """
            ),
            {"tenant_id": work.tenant_id, "work_id": work.work_id, "attempts": attempts,
             "error": (error or f"{STOPPED_CODE}: {why}")[:1800]},
        )
    batch_id = connection.execute(
        text(
            """
            UPDATE auditcore.p2_document_queue
            SET queue_status='FAILED', status_reason=:reason, last_error=:code,
                next_attempt_at_utc=NULL, updated_at_utc=now()
            WHERE tenant_id=:tenant_id AND queue_id=CAST(:queue_id AS uuid) AND queue_status = ANY(:active)
            RETURNING batch_id
            """
        ),
        {"tenant_id": work.tenant_id, "queue_id": work.work_key, "reason": stop_reason_text(why),
         "code": STOPPED_CODE, "active": list(_PAGE_ACTIVE_STATES)},
    ).scalar_one_or_none()
    if batch_id is not None:
        _refresh_batch_status(connection, work.tenant_id, UUID(str(batch_id)))
    record_activity(
        connection, tenant_id=work.tenant_id, journey_id=work.journey_id, event_type=STOPPED_EVENT,
        subject_type="DOCUMENT_PAGE", subject_id=work.work_key,
        details=stopped_details(work.work_type, work.work_key, why,
                                {"pageFailed": batch_id is not None, "attempts": attempts, "error": error}),
        correlation_id=work.correlation_id,
    )
    if batch_id is not None:
        sync_processing_failure_tasks(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)


def _failure_category(exc: Exception) -> str:
    """BUSINESS: the input itself can't be processed (bad/encrypted file, DI rejected it).
    DEPENDENCY: DI or storage unavailable. TECHNICAL: our own failure."""
    if isinstance(exc, DiCaptureV2Error):
        return "DEPENDENCY" if _is_retryable(exc) else "BUSINESS"
    if isinstance(exc, ValueError):
        return "BUSINESS"
    if isinstance(exc, (TransportError, HTTPStatusError)):
        return "DEPENDENCY"
    return "TECHNICAL"


def _mark_dead(connection, work: WorkItem, *, attempts: int, retryable: bool, cause: str, error: str) -> None:
    """Terminal outcome for a work item: settle what it was working on, tell the PC
    (or, for a background step, the Team Lead) and record the activity. No dead
    letter is silent (2026-10-20 review)."""
    if work.work_type == "PAGE_REREAD":
        _settle_page(
            connection,
            tenant_id=work.tenant_id,
            queue_id=UUID(work.work_key),
            status="FAILED",
            reason=f"{cause} \"Read again\" could not be sent. Retry the page from the card, or upload it again.",
            last_error=error,
        )
        sync_processing_failure_tasks(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)
    elif work.work_type == "BATCH_GROUP":
        # Grouping stopped (review of #469, 2026-10-21): the pages waiting to
        # be put together fail, and the file's "Document to resubmit" task
        # names them -- never a task of its own kind.
        for page in _fail_grouping(connection, tenant_id=work.tenant_id, batch_id=UUID(work.work_key),
                                   why="BATCH_GROUP_DEAD"):
            withdraw_at_di(connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
                           queue_id=page["queue_id"], di_document_id=page["di_document_id"],
                           why=GROUPING_FAILED_CODE)
        sync_processing_failure_tasks(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)
    elif work.work_type == "DOCUMENT_INGEST":
        _settle_page(
            connection,
            tenant_id=work.tenant_id,
            queue_id=UUID(work.work_key),
            status="FAILED",
            reason=(f"{cause} " + ("Retry the page from the card, or upload it again."
                                   if retryable else "Retry the page, remove the upload, or delete this booking.")),
            last_error=error,
            attempts=attempts,
        )
        sync_processing_failure_tasks(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)
    elif work.work_type == "CONTROL_EVALUATE" and work.payload.get("unit"):
        mark_unit_controls(
            connection,
            tenant_id=work.tenant_id,
            journey_id=work.journey_id,
            unit=str(work.payload["unit"]),
            status="ERROR_TERMINAL",
            reason="The control could not be evaluated after repeated attempts.",
        )
    elif work.work_type == SAME_FILE_DELETE_WORK_TYPE:
        # The alert still goes out, saying the file could not be deleted; the
        # Team Lead's task below says which step stopped.
        from audit_core.uc03_p2_same_file import DELETE_FAILED, publish_alert

        publish_alert(connection, tenant_id=work.tenant_id, journey_id=work.journey_id, outcome=DELETE_FAILED)
    elif work.work_type == "SPLIT_BATCH":
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_upload_batches
                SET batch_status='FAILED', updated_at_utc=now()
                WHERE tenant_id=:tenant_id AND batch_id=:batch_id
                """
            ),
            {"tenant_id": work.tenant_id, "batch_id": UUID(work.work_key)},
        )
        sync_processing_failure_tasks(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)
    if work.work_type not in ("DOCUMENT_INGEST", "SPLIT_BATCH", "PAGE_REREAD", "BATCH_GROUP"):
        # A background step (checking DI for results, recomputing the stage,
        # verifying tasks, evaluating controls) stopped: the Team Lead is told.
        label = _BACKGROUND_STEP_WORDS.get(work.work_type, work.work_type.replace("_", " ").lower())
        _raise_dead_work_task(
            connection, work, task_type="TL_DOCUMENT_STUCK",
            dedupe_key=f"work-dead:{work.journey_id}:{work.work_type}",
            title=f"Background step stopped: {label}",
            description=(f"Audit Core stopped {label} for this booking after {attempts} failed "
                         f"attempt{'' if attempts == 1 else 's'}. {_BACKGROUND_STEP_EFFECT.get(work.work_type, '')}"
                         "Use Re-sync on Upload / Edit Documents to start it again; if it stops again, "
                         "raise it with support (the error is recorded on the work item)."),
            error=error,
        )
    record_activity(
        connection,
        tenant_id=work.tenant_id,
        journey_id=work.journey_id,
        event_type="P2_WORK_DEAD_LETTER",
        subject_type="WORK_ITEM",
        subject_id=str(work.work_id),
        details={
            "workType": work.work_type,
            "workKey": work.work_key,
            "attempts": attempts,
            "error": error,
        },
        correlation_id=work.correlation_id,
    )


_BACKGROUND_STEP_WORDS = {
    "JOURNEY_RECONCILE": "checking the document service for this booking's pages",
    "DOCUMENT_RECONCILE": "checking the document service for this booking's pages",
    "STAGE_RECOMPUTE": "recomputing this booking's stage",
    "TASK_VERIFY": "verifying this booking's tasks",
    "CONTROL_EVALUATE": "evaluating this booking's checks",
    "DI_DOCUMENT_WITHDRAW": "withdrawing a failed or replaced page from the document service",
    SAME_FILE_DELETE_WORK_TYPE: "deleting this booking (the same file as an earlier one)",
}
_BACKGROUND_STEP_EFFECT = {
    "JOURNEY_RECONCILE": "Pages may show as still being read although the document service has finished. ",
    "DOCUMENT_RECONCILE": "Pages may show as still being read although the document service has finished. ",
    "STAGE_RECOMPUTE": "The booking's stage may be out of date. ",
    "CONTROL_EVALUATE": "Some checks may show as not evaluated. ",
    "DI_DOCUMENT_WITHDRAW": "The document service may still be reading a page Audit Core has already failed or replaced. ",
    SAME_FILE_DELETE_WORK_TYPE: ("This booking is the same file as an earlier one (PAN, mobile, customer name "
                                 "and model) and is still on file; delete it from the booking. "),
}


def _raise_dead_work_task(
    connection, work: WorkItem, *, task_type: str, dedupe_key: str, title: str, description: str, error: str,
) -> None:
    """The task that says a step stopped for good (2026-10-20 review: no dead
    letter is silent). Logged and skipped if the task cannot be raised, so
    the dead letter itself is still recorded."""
    try:
        with connection.begin_nested():
            raise_or_refresh(
                connection, tenant_id=work.tenant_id, journey_id=work.journey_id, dedupe_key=dedupe_key,
                task_type=task_type, source_type="DOCUMENT", source_code="P2_WORK_DEAD_LETTER",
                title=title, description=description,
                reference={"generatedBy": "SYSTEM", "sourceType": "DOCUMENT", "sourceCode": "P2_WORK_DEAD_LETTER",
                           "workType": work.work_type, "workKey": work.work_key, "error": error[:300]},
                severity="HIGH", registry=get_registry(),
            )
    except Exception:  # the dead letter must still be recorded
        logger.warning("p2_dead_letter_task_not_raised", **_work_fields(work), exc_info=True)


_enqueue = enqueue_work


def _settle_page(
    connection,
    *,
    tenant_id: str,
    queue_id: UUID,
    status: str,
    reason: str | None,
    last_error: str | None = None,
    attempts: int | None = None,
) -> UUID | None:
    batch_id = connection.execute(
        text(
            """
            UPDATE auditcore.p2_document_queue
            SET queue_status=:status,
                status_reason=:reason,
                last_error=COALESCE(:last_error, last_error),
                -- the attempts made, for the failure report (2026-10-21)
                attempt_count=COALESCE(:attempts, attempt_count),
                updated_at_utc=now()
            WHERE tenant_id=:tenant_id AND queue_id=:queue_id
              -- running work never writes over a page settled meanwhile:
              -- merged, removed, or failed (by the 30-minute clock among
              -- others; review of #469, 2026-10-21)
              AND queue_status NOT IN ('MERGED','FAILED','DEAD_LETTER','CANCELLED')
            RETURNING batch_id
            """
        ),
        {
            "tenant_id": tenant_id,
            "queue_id": queue_id,
            "status": status,
            "reason": reason,
            "last_error": last_error,
            "attempts": attempts,
        },
    ).scalar_one_or_none()
    if batch_id is not None:
        _refresh_batch_status(connection, tenant_id, UUID(str(batch_id)))
    return UUID(str(batch_id)) if batch_id is not None else None


def _page_content_sha(payload: bytes, content_type: str) -> str:
    """A page's identity for duplicate detection: the scan image inside a
    PDF page when it holds exactly one, else the bytes as uploaded. The same
    photo combined into two different PDFs then hashes the same."""
    if content_type == "application/pdf":
        try:
            page = PdfReader(io.BytesIO(payload)).pages[0]
            resources = page.get("/Resources")
            resources = resources.get_object() if hasattr(resources, "get_object") else resources
            xobjects = (resources or {}).get("/XObject")
            xobjects = xobjects.get_object() if hasattr(xobjects, "get_object") else xobjects
            images = [x.get_object() for x in (xobjects or {}).values()]
            images = [x for x in images if x.get("/Subtype") == "/Image"]
            if len(images) == 1:
                return hashlib.sha256(images[0].get_data()).hexdigest()
        except Exception:  # noqa: BLE001, S110 - an odd PDF page is hashed as uploaded
            pass
    return hashlib.sha256(payload).hexdigest()


def _single_page_pdf(page) -> bytes:
    writer = PdfWriter()
    writer.add_page(page)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _refuse_duplicate_upload(engine: Engine, work: WorkItem, *, batch_id: UUID, digest: str) -> bool:
    """The same file uploaded again (byte for byte) is refused: the batch is
    cancelled before any page is queued, and the Journey's history says
    which earlier upload it repeats. True when refused. A file some of whose
    pages failed may be uploaded again whole (the PC's "Document to
    resubmit", 2026-10-21): its failed pages are replaced by the fresh
    copies and its pages already read are not sent again (_split_batch)."""
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        earlier = connection.execute(
            text(
                """
                SELECT batch_id, original_filename, created_at_utc
                FROM auditcore.p2_upload_batches
                WHERE tenant_id=:tenant_id AND journey_id=:journey_id AND sha256=:sha256
                  AND batch_id<>:batch_id AND batch_status NOT IN ('FAILED','PARTIAL_FAILURE','CANCELLED')
                  -- A file with a page refused for scan quality is not a duplicate even
                  -- once that page was swept and the file reads COMPLETED (2026-11-06):
                  -- the PC sends it again so that page is read (UPLOADER_CONFIRMED).
                  AND NOT EXISTS (
                      SELECT 1 FROM auditcore.p2_document_queue q
                      WHERE q.tenant_id=p2_upload_batches.tenant_id AND q.batch_id=p2_upload_batches.batch_id
                        AND q.unit_kind='PAGE' AND q.last_error LIKE 'DI\\_QUALITY\\_%'
                  )
                ORDER BY created_at_utc ASC LIMIT 1
                """
            ),
            {"tenant_id": work.tenant_id, "journey_id": work.journey_id, "sha256": digest, "batch_id": batch_id},
        ).mappings().first()
        if earlier is None:
            return False
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_upload_batches
                SET sha256=:sha256, batch_status='CANCELLED', updated_at_utc=now()
                WHERE tenant_id=:tenant_id AND batch_id=:batch_id
                """
            ),
            {"tenant_id": work.tenant_id, "batch_id": batch_id, "sha256": digest},
        )
        record_activity(
            connection,
            tenant_id=work.tenant_id,
            journey_id=work.journey_id,
            event_type="UPLOAD_DUPLICATE",
            subject_type="UPLOAD_BATCH",
            subject_id=str(batch_id),
            details={"duplicateOf": str(earlier["batch_id"]), "filename": earlier["original_filename"],
                     "uploadedAtUtc": earlier["created_at_utc"].isoformat(), "sha256": digest},
            correlation_id=work.correlation_id,
        )
        logger.info("p2_upload_duplicate_refused", tenant_id=work.tenant_id, journey_id=str(work.journey_id),
                    batch_id=str(batch_id), duplicate_of=str(earlier["batch_id"]))
        return True


def _split_batch(engine: Engine, work: WorkItem) -> None:
    storage = get_p2_document_storage()
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        batch = connection.execute(
            text(
                """
                SELECT batch_id, original_filename, content_type, original_object_key,
                       uploaded_by_actor_id, batch_status
                FROM auditcore.p2_upload_batches
                WHERE tenant_id=:tenant_id AND batch_id=:batch_id
                """
            ),
            {"tenant_id": work.tenant_id, "batch_id": UUID(work.work_key)},
        ).mappings().one()
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_upload_batches
                SET batch_status='SPLITTING', updated_at_utc=now()
                WHERE tenant_id=:tenant_id AND batch_id=:batch_id
                """
            ),
            {"tenant_id": work.tenant_id, "batch_id": batch["batch_id"]},
        )

    # All object-storage I/O is deliberately outside a DB transaction. A retry
    # writes the same deterministic page object keys, so an API/worker restart
    # cannot create duplicate queue identities and no DB connection is held idle.
    payload = storage.get_object(str(batch["original_object_key"]))
    digest = hashlib.sha256(payload).hexdigest()
    if _refuse_duplicate_upload(engine, work, batch_id=UUID(str(batch["batch_id"])), digest=digest):
        return
    content_type = str(batch["content_type"] or "")
    filename = str(batch["original_filename"])
    is_pdf = content_type.lower() == "application/pdf" or filename.lower().endswith(".pdf")

    pages: list[tuple[bytes, str]] = []
    if is_pdf:
        try:
            reader = PdfReader(io.BytesIO(payload))
        except PdfReadError as exc:
            raise ValueError("The PDF could not be read; it may be damaged. Upload it again.") from exc
        if reader.is_encrypted:
            # An empty user password opens "protected but not locked" PDFs; anything else is the
            # file, not the platform. (A missing crypto library would raise DependencyError and
            # stay a technical failure.)
            try:
                opened = reader.decrypt("")
            except (PdfReadError, NotImplementedError) as exc:
                raise ValueError("Encrypted PDF is not supported") from exc
            if not opened:
                raise ValueError("Encrypted PDF is not supported")
        if not 1 <= len(reader.pages) <= _MAX_PDF_PAGES:
            raise ValueError(f"PDF page count {len(reader.pages)} is outside allowed range")
        pages = [(_single_page_pdf(page), "application/pdf") for page in reader.pages]
    else:
        pages = [(payload, content_type)]

    batch_folder = root_of(str(batch["original_object_key"])) or (
        f"p2-documents/{work.tenant_id}/{work.journey_id}/{batch['batch_id']}"
    )
    page_records: list[dict[str, Any]] = []
    for page_number, (page_payload, page_content_type) in enumerate(pages, start=1):
        page_sha = _page_content_sha(page_payload, page_content_type)
        # Beside the original, in whichever layout the original was stored
        # (dated for new uploads; uc03_p2_object_keys).
        object_key = (
            f"{batch_folder}/pages/{page_number:04d}-{page_sha[:12]}.pdf"
            if page_content_type == "application/pdf"
            else f"{batch_folder}/pages/{page_number:04d}-{page_sha[:12]}"
        )
        storage.put_object(object_key, page_payload, content_type=page_content_type)
        page_records.append(
            {
                "pageNumber": page_number,
                "pageSha": page_sha,
                "objectKey": object_key,
                "clientUploadId": (
                    f"p2-{batch['batch_id']}-{page_number}-{page_sha[:12]}"
                ),
            }
        )

    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        _owned(connection, work)
        # One split at a time per journey (review of #469, 2026-10-21): two
        # re-uploads of the same failed file arriving together must not both
        # queue a fresh copy of the same page; the second sees the first's.
        connection.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"p2-split:{work.tenant_id}:{work.journey_id}"},
        )
        # The same scan already on this Journey (an earlier upload, or an
        # earlier page of this file) is recorded, shown, and not sent again --
        # unless that copy failed: a failed page, or a page merged into a
        # document that failed (review of #469), is replaced below.
        already = {
            str(r["page_sha256"]): (int(r["page_number"]), str(r["original_filename"]))
            for r in connection.execute(
                text(
                    """
                    SELECT DISTINCT ON (q.page_sha256) q.page_sha256, q.page_number, b.original_filename
                    FROM auditcore.p2_document_queue q
                    JOIN auditcore.p2_upload_batches b ON b.tenant_id=q.tenant_id AND b.batch_id=q.batch_id
                    WHERE q.tenant_id=:tenant_id AND q.journey_id=:journey_id AND q.batch_id<>:batch_id
                      AND q.unit_kind='PAGE' AND q.page_sha256 = ANY(:shas)
                      AND q.queue_status NOT IN ('FAILED','DEAD_LETTER','CANCELLED')
                      AND NOT (q.queue_status='MERGED' AND EXISTS (
                          SELECT 1 FROM auditcore.p2_document_queue g
                          WHERE g.tenant_id=q.tenant_id AND g.queue_id=q.merged_into_queue_id
                            AND g.queue_status IN ('FAILED','DEAD_LETTER','CANCELLED')))
                    ORDER BY q.page_sha256, q.created_at_utc
                    """
                ),
                {"tenant_id": work.tenant_id, "journey_id": work.journey_id, "batch_id": batch["batch_id"],
                 "shas": [r["pageSha"] for r in page_records]},
            ).mappings().all()
        }
        # A failed page uploaded again (decision 2026-09-30): the fresh copy
        # is the one that counts. The old FAILED page is cancelled as
        # superseded, so its file's task closes on its own, and the new page
        # is processed.
        superseded_batches: set[str] = set()
        fresh_shas = [r["pageSha"] for r in page_records if r["pageSha"] not in already]
        # Pages DI refused for scan quality that the PC is sending again: read
        # this time (UPLOADER_CONFIRMED_QUALITY). Found before the old copy is
        # superseded, which overwrites its refusal code.
        quality_confirmed_shas = {
            str(sha) for sha in connection.execute(
                text(
                    f"""
                    SELECT DISTINCT q.page_sha256 FROM auditcore.p2_document_queue q
                    WHERE q.tenant_id=:tenant_id AND q.journey_id=:journey_id AND q.batch_id<>:batch_id
                      AND q.unit_kind='PAGE' AND q.page_sha256 = ANY(:shas)
                      AND (q.queue_status IN ('FAILED','DEAD_LETTER') OR {swept_pending_sql("q")})
                      AND (q.last_error LIKE 'DI_QUALITY\\_%' OR q.quality_confirmed)
                    """
                ),
                {"tenant_id": work.tenant_id, "journey_id": work.journey_id, "batch_id": batch["batch_id"],
                 "shas": fresh_shas},
            ).scalars().all()
        } if fresh_shas else set()
        if fresh_shas and carried_scan_confirmed(connection, tenant_id=work.tenant_id, batch_id=batch["batch_id"]):
            # A page carried from another booking, whose scan a person confirmed there.
            quality_confirmed_shas |= set(fresh_shas)
        for record in page_records:
            if record["pageSha"] in already:
                continue
            # A failed page the day-end sweep already cleared (swept_pending_sql)
            # is replaced the same way: its resubmit task closes here.
            for row in connection.execute(
                text(
                    f"""
                    UPDATE auditcore.p2_document_queue AS q
                    SET queue_status='CANCELLED', last_error='SUPERSEDED_PAGE', status_reason=:reason,
                        updated_at_utc=now()
                    WHERE q.tenant_id=:tenant_id AND q.journey_id=:journey_id AND q.batch_id<>:batch_id
                      AND q.unit_kind='PAGE' AND q.page_sha256=:sha
                      AND (q.queue_status IN ('FAILED','DEAD_LETTER') OR {swept_pending_sql("q")})
                    RETURNING q.batch_id, q.queue_id, q.di_document_id
                    """
                ),
                {"tenant_id": work.tenant_id, "journey_id": work.journey_id, "batch_id": batch["batch_id"],
                 "sha": record["pageSha"],
                 "reason": (f"Uploaded again as page {record['pageNumber']} of {batch['original_filename']}; "
                            "this copy is replaced.")},
            ).mappings().all():
                superseded_batches.add(str(row["batch_id"]))
                withdraw_at_di(connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
                               queue_id=row["queue_id"], di_document_id=row["di_document_id"],
                               why="SUPERSEDED_PAGE")
        # A failed document made from several pages (a GROUP unit) is replaced
        # once every one of its pages has come in again (review of #469).
        for row in connection.execute(
            text(
                f"""
                UPDATE auditcore.p2_document_queue AS g
                SET queue_status='CANCELLED', last_error='SUPERSEDED_PAGE', status_reason=:reason,
                    updated_at_utc=now()
                WHERE g.tenant_id=:tenant_id AND g.journey_id=:journey_id AND g.batch_id<>:batch_id
                  AND g.unit_kind='GROUP'
                  AND (g.queue_status IN ('FAILED','DEAD_LETTER') OR {swept_pending_sql("g")})
                  AND NOT EXISTS (
                      SELECT 1 FROM auditcore.p2_document_queue m
                      WHERE m.tenant_id=g.tenant_id AND m.merged_into_queue_id=g.queue_id
                        AND m.unit_kind='PAGE' AND NOT (m.page_sha256 = ANY(:shas)))
                  AND EXISTS (
                      SELECT 1 FROM auditcore.p2_document_queue m
                      WHERE m.tenant_id=g.tenant_id AND m.merged_into_queue_id=g.queue_id AND m.unit_kind='PAGE')
                RETURNING g.batch_id, g.queue_id, g.di_document_id
                """
            ),
            {"tenant_id": work.tenant_id, "journey_id": work.journey_id, "batch_id": batch["batch_id"],
             "shas": fresh_shas, "reason": f"Uploaded again in {batch['original_filename']}; this copy is replaced."},
        ).mappings().all():
            superseded_batches.add(str(row["batch_id"]))
            withdraw_at_di(connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
                           queue_id=row["queue_id"], di_document_id=row["di_document_id"], why="SUPERSEDED_PAGE")
        for superseded_batch in superseded_batches:
            _refresh_batch_status(connection, work.tenant_id, UUID(superseded_batch))
        if superseded_batches:
            sync_processing_failure_tasks(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)
        queued = 0
        for record in page_records:
            queue_id = uuid4()
            duplicate_of = already.get(record["pageSha"])
            if duplicate_of is None:
                already[record["pageSha"]] = (record["pageNumber"], str(batch["original_filename"]))
            connection.execute(
                text(
                    """
                    INSERT INTO auditcore.p2_document_queue (
                        tenant_id, queue_id, batch_id, journey_id, page_number,
                        page_sha256, page_object_key, client_upload_id,
                        queue_status, status_reason, last_error, correlation_id, unit_kind, page_numbers,
                        quality_confirmed
                    ) VALUES (
                        :tenant_id, :queue_id, :batch_id, :journey_id, :page_number,
                        :page_sha, :object_key, :client_upload_id,
                        :queue_status, :status_reason, :last_error, :correlation_id, 'PAGE', ARRAY[:page_number],
                        :quality_confirmed
                    )
                    ON CONFLICT (tenant_id, batch_id, page_number) WHERE unit_kind='PAGE'
                    DO UPDATE SET page_sha256=EXCLUDED.page_sha256,
                                  page_object_key=EXCLUDED.page_object_key,
                                  client_upload_id=EXCLUDED.client_upload_id,
                                  quality_confirmed=p2_document_queue.quality_confirmed
                                                    OR EXCLUDED.quality_confirmed,
                                  updated_at_utc=now()
                    """
                ),
                {
                    "tenant_id": work.tenant_id,
                    "queue_id": queue_id,
                    "batch_id": batch["batch_id"],
                    "journey_id": work.journey_id,
                    "page_number": record["pageNumber"],
                    "page_sha": record["pageSha"],
                    "object_key": record["objectKey"],
                    "client_upload_id": record["clientUploadId"],
                    "queue_status": "CANCELLED" if duplicate_of else "QUEUED",
                    "status_reason": (
                        f"Same as page {duplicate_of[0]} of {duplicate_of[1]}; already uploaded, not sent again."
                        if duplicate_of else None
                    ),
                    "last_error": "DUPLICATE_PAGE" if duplicate_of else None,
                    "correlation_id": work.correlation_id,
                    "quality_confirmed": record["pageSha"] in quality_confirmed_shas,
                },
            )
            if duplicate_of:
                continue
            queued += 1
            actual_queue_id = connection.execute(
                text(
                    """
                    SELECT queue_id
                    FROM auditcore.p2_document_queue
                    WHERE tenant_id=:tenant_id AND batch_id=:batch_id
                      AND page_number=:page_number AND unit_kind='PAGE'
                    """
                ),
                {
                    "tenant_id": work.tenant_id,
                    "batch_id": batch["batch_id"],
                    "page_number": record["pageNumber"],
                },
            ).scalar_one()
            _enqueue(
                connection,
                tenant_id=work.tenant_id,
                journey_id=work.journey_id,
                work_type="DOCUMENT_INGEST",
                work_key=str(actual_queue_id),
                payload={
                    "queueId": str(actual_queue_id),
                    "batchId": str(batch["batch_id"]),
                    "pageNumber": record["pageNumber"],
                    "uploadedBy": str(batch["uploaded_by_actor_id"]),
                    "uploadedByRole": str(work.payload.get("uploadedByRole") or "PC"),
                },
                correlation_id=work.correlation_id,
            )

        connection.execute(
            text(
                """
                UPDATE auditcore.p2_upload_batches
                SET sha256=:sha256, page_count=:page_count,
                    batch_status='PROCESSING',
                    grouping_status=CASE WHEN :page_count > 1 THEN 'PENDING' ELSE 'NOT_NEEDED' END,
                    updated_at_utc=now()
                WHERE tenant_id=:tenant_id AND batch_id=:batch_id
                """
            ),
            {
                "tenant_id": work.tenant_id,
                "batch_id": batch["batch_id"],
                "sha256": digest,
                "page_count": len(page_records),
            },
        )
        if queued == 0:
            # Every page was already on the Journey: nothing to process.
            _refresh_batch_status(connection, work.tenant_id, UUID(str(batch["batch_id"])))
        record_activity(
            connection,
            tenant_id=work.tenant_id,
            journey_id=work.journey_id,
            event_type="UPLOAD_SPLIT_COMPLETE",
            subject_type="UPLOAD_BATCH",
            subject_id=str(batch["batch_id"]),
            details={"pageCount": len(page_records), "sha256": digest},
            correlation_id=work.correlation_id,
        )


# Conditional documents Phase 2 makes mandatory from the deal's evidence that
# the Phase 1 requirement catalog never had. DI reads a document, and links
# its facts back, only against a requirement row -- so each gets an OPTIONAL
# Delivery row (idempotent, like seed_delivery_document_requirements' own
# fixed rows). Whether it is required is decided by the P2 templates.
_P2_ONLY_REQUIREMENTS = (
    ("p2_bank_approval_letter", "bank_approval_letter"),
    ("p2_purchase_order", "purchase_order"),
    ("p2_debit_note", "debit_note"),
    ("p2_valuation_report", "valuation_report"),
    # The Form 21 (sale certificate) is never an invoice (2026-11-02): its own
    # OPTIONAL row, so a Form 21 is filed there (uc03_form_21) and, once DI
    # has the type, DI links it there itself.
    ("p2_form_21", "form_21"),
    # The vehicle delivery receipt (no amount) is not a money receipt (2026-11-02).
    ("p2_delivery_receipt", "delivery_receipt"),
)


def _ensure_p2_requirement_rows(connection, *, tenant_id: str, journey_id: UUID) -> None:
    # One statement for all of them (Neon cost review 2026-11-13: it ran once per row, six
    # statements for every document sent to DI, almost always adding nothing).
    keys = [requirement_key for requirement_key, _ in _P2_ONLY_REQUIREMENTS]
    types = [document_type_key for _, document_type_key in _P2_ONLY_REQUIREMENTS]
    connection.execute(
        text(
            """
            INSERT INTO auditcore.journey_document_requirements (
                tenant_id, journey_id, document_requirement_item_id,
                requirement_key, document_type_key, process_area,
                requirement_level, requirement_status, condition_snapshot
            )
            SELECT CAST(:t AS varchar), CAST(:j AS uuid), NULL, w.requirement_key,
                   w.document_type_key, 'DELIVERY', 'OPTIONAL', 'PENDING', '{}'::jsonb
            FROM unnest(CAST(:rks AS varchar[]), CAST(:dts AS varchar[]))
                 AS w(requirement_key, document_type_key)
            WHERE NOT EXISTS (
                SELECT 1 FROM auditcore.journey_document_requirements r
                WHERE r.tenant_id=CAST(:t AS varchar) AND r.journey_id=CAST(:j AS uuid)
                  AND r.document_type_key=w.document_type_key
            )
            ON CONFLICT (tenant_id, journey_id, requirement_key) DO NOTHING
            """
        ),
        {"t": tenant_id, "j": journey_id, "rks": keys, "dts": types},
    )


def _ensure_extra_requirement_rows(connection, *, tenant_id: str, journey_id: UUID) -> int:
    """A checklist row for every classified type on this journey that the
    tenant's catalogue does not list (a KYC form, a UPI screenshot, an
    optional type the profile left out). Without a row the type has no
    requirement ref, so its values could never be linked or stored, however
    well DI read it (decision 2026-10-01: every classified page gets a
    checklist home). The row is OPTIONAL and repeatable (its key starts with
    ``p2_extra_``, see uc03_pc_booking_documents._is_repeatable_requirement),
    so every copy of the type is held. Never shown as a checklist card: the
    screen builds its cards from the templates, not from these rows.
    Returns the number of rows created."""
    from audit_core.uc03_document_capture_v2 import _canonical_document_type

    registry = get_registry()
    classified = connection.execute(
        text(
            """
            SELECT DISTINCT template_key FROM auditcore.p2_document_queue
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
              AND template_key IS NOT NULL AND template_key <> 'supporting_document'
              AND queue_status NOT IN ('CANCELLED', 'MERGED')
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).scalars().all()
    existing = {
        _canonical_document_type(str(row[0]))
        for row in connection.execute(
            text(
                """
                SELECT document_type_key FROM auditcore.journey_document_requirements
                WHERE tenant_id=:tenant_id AND journey_id=:journey_id AND document_type_key IS NOT NULL
                """
            ),
            {"tenant_id": tenant_id, "journey_id": journey_id},
        )
    }
    created = 0
    for template_key in classified:
        template = registry.documents.get(str(template_key))
        if template is None or not template.di_types:
            continue
        document_type_key = template.di_types[0]
        if _canonical_document_type(document_type_key) in existing:
            continue
        process_area = template.stage if template.stage in ("BOOKING", "DELIVERY") else "BOOKING"
        inserted = connection.execute(
            text(
                """
                INSERT INTO auditcore.journey_document_requirements (
                    tenant_id, journey_id, document_requirement_item_id,
                    requirement_key, document_type_key, process_area,
                    requirement_level, requirement_status, condition_snapshot
                ) VALUES (
                    CAST(:t AS varchar), CAST(:j AS uuid), NULL, CAST(:rk AS varchar),
                    CAST(:dt AS varchar), CAST(:pa AS varchar), 'OPTIONAL', 'PENDING', '{}'::jsonb
                )
                ON CONFLICT (tenant_id, journey_id, requirement_key) DO NOTHING
                RETURNING journey_document_requirement_id
                """
            ),
            {"t": tenant_id, "j": journey_id, "rk": f"p2_extra_{template.key}",
             "dt": document_type_key, "pa": process_area},
        ).scalar_one_or_none()
        if inserted is not None:
            created += 1
            existing.add(_canonical_document_type(document_type_key))
            logger.info(
                "p2_extra_requirement_row_created",
                tenant_id=tenant_id,
                journey_id=str(journey_id),
                template_key=template.key,
                document_type_key=document_type_key,
                process_area=process_area,
            )
    return created


def _di_context_and_requirements(engine: Engine, work: WorkItem) -> tuple[str, str, list[str], dict[str, str]]:
    security_client = get_security_oauth_client()
    di_client = get_di_client()
    # Warm the service-token cache before any transaction opens, so the
    # context read below does not wait on Security inside a transaction.
    security_client.get_service_token(audience=_DI_AUDIENCE)
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        _ensure_p2_requirement_rows(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)
        _ensure_extra_requirement_rows(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)
        booking, delivery = _merged_candidate_requirements(
            connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
        )
        all_requirements = booking + delivery
        receipt_defaults_to_delivery = _receipt_defaults_to_delivery(
            connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
        )
        stage_owned = _requirements_owned_by_stage(
            booking, "BOOKING",
            receipt_defaults_to_delivery=receipt_defaults_to_delivery,
        ) + _requirements_owned_by_stage(
            delivery, "DELIVERY",
            receipt_defaults_to_delivery=receipt_defaults_to_delivery,
        )
        open_requirements = _requirements_with_open_slot(
            connection,
            tenant_id=work.tenant_id,
            journey_id=work.journey_id,
            requirements=stage_owned,
        )
        context_ref, token = _ensure_di_context(
            connection=connection,
            engine=engine,
            tenant_id=work.tenant_id,
            journey_id=work.journey_id,
            security_client=security_client,
            di_client=di_client,
        )
        # Candidates: the Journey's own requirement types first (they carry
        # requirement refs), then every template type so mixed PDFs, UPI proofs
        # and optional documents classify instead of landing as UNKNOWN. DI
        # ignores candidates that are not active for the tenant.
        candidates = list(
            dict.fromkeys(_candidate_type_keys(all_requirements) + get_registry().candidate_di_types())
        )
        return (
            context_ref,
            token,
            candidates,
            _requirement_refs_by_document_type_key(open_requirements),
        )


def _ingest_document(engine: Engine, work: WorkItem) -> None:
    queue_id = UUID(work.work_key)
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        row = connection.execute(
            text(
                """
                SELECT q.queue_id, q.batch_id, q.page_number, q.page_object_key,
                       q.client_upload_id, q.di_document_id, q.queue_status,
                       q.di_submitted_at_utc,
                       q.unit_kind, q.page_numbers, q.candidate_override,
                       b.original_filename, b.content_type AS original_content_type,
                       b.uploaded_by_actor_id, b.page_count, b.grouping_status
                FROM auditcore.p2_document_queue q
                JOIN auditcore.p2_upload_batches b
                  ON b.tenant_id=q.tenant_id AND b.batch_id=q.batch_id
                WHERE q.tenant_id=:tenant_id AND q.queue_id=:queue_id
                """
            ),
            {"tenant_id": work.tenant_id, "queue_id": queue_id},
        ).mappings().one()
        if row["queue_status"] in _PAGE_SETTLED_STATES:
            return
        if work.payload.get("recover") and row["di_document_id"] is not None:
            recover = dict(row)
        elif row["di_document_id"] is not None:
            _enqueue_journey_reconcile(connection, work=work)
            return
        else:
            recover = None
    if recover is not None:
        _recover_page(engine, work, recover)
        return
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        preparing = connection.execute(
            text(
                """
                UPDATE auditcore.p2_document_queue
                SET queue_status='DI_UPLOAD_PREPARING', updated_at_utc=now()
                WHERE tenant_id=:tenant_id AND queue_id=:queue_id
                  AND queue_status NOT IN ('MERGED','FAILED','DEAD_LETTER','CANCELLED')
                RETURNING queue_id
                """
            ),
            {"tenant_id": work.tenant_id, "queue_id": queue_id},
        ).scalar_one_or_none()
    if preparing is None:
        return  # settled meanwhile (failed on the clock, removed): nothing to send

    storage = get_p2_document_storage()
    page_payload = storage.get_object(str(row["page_object_key"]))
    context_ref, token, candidates, requirement_refs = _di_context_and_requirements(engine, work)
    # A grouped document was already classified page by page: submit it with
    # exactly that type so DI extracts the whole document as one -- and, the
    # type being known, without paying for a second classification.
    override = [str(key) for key in (row["candidate_override"] or [])]
    classification_mode = "TRUST_SINGLE_CANDIDATE" if len(override) == 1 else None
    if (
        not override
        and row["unit_kind"] == "PAGE"
        and int(row["page_count"] or 1) > 1
        and row["grouping_status"] in ("PENDING", "GROUPING")
    ):
        # A page of a multi-page upload whose type is always merged is only
        # classified here (no requirement ref: DI does not extract it); the
        # merged document is extracted once (_group_batch). A page retried
        # after grouping stands alone and is read in full.
        read_once = read_once_di_types(get_registry())
        requirement_refs = {k: v for k, v in requirement_refs.items() if k not in read_once}
        classify_only = read_once
    else:
        classify_only = frozenset()
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        quality_gate = (
            UPLOADER_CONFIRMED_QUALITY
            if page_refused_for_scan_quality_before(connection, tenant_id=work.tenant_id, queue_id=queue_id)
            else None
        )
        # Classified but not read (12 Nov 2026, uc03_p2_read_skip): UPI screenshots always,
        # a page of a document read once merged, and -- for bulk and Drive uploads -- a
        # one-per-journey document the journey already holds read.
        skip_reading = read_skip_types(
            connection, tenant_id=work.tenant_id, journey_id=work.journey_id, batch_id=row["batch_id"],
            registry=get_registry(), classify_only=classify_only,
        )
        # Every upload is read on Gemini's Flex tier, half the standard price (product owner
        # 12 Nov 2026: "go for flex for drive"; 21 Nov 2026: "flex for app uploads go ahead").
        tier = gemini_tier(connection, tenant_id=work.tenant_id, batch_id=row["batch_id"])
    v2_client = get_di_capture_v2_client()
    content_type = "application/pdf" if str(row["page_object_key"]).endswith(".pdf") else str(row["original_content_type"] or "application/octet-stream")
    filename = (
        f"{str(row['original_filename']).rsplit('.', 1)[0]}"
        + (
            f"-pages-{'-'.join(f'{int(n):03d}' for n in row['page_numbers'])}.pdf"
            if row["unit_kind"] == "GROUP"
            else f"-page-{int(row['page_number']):03d}.pdf"
        )
        if content_type == "application/pdf"
        else str(row["original_filename"])
    )

    intent = v2_client.create_upload_intents(
        token=token,
        tenant_id=work.tenant_id,
        external_context_ref=context_ref,
        # DI's capture contract requires a phase; it is only DI's listing
        # partition. P2 never tags a document with a stage: DI's
        # classification picks the document type, the type's template
        # decides the checklist it belongs to, and reconciliation reads
        # both DI phases.
        phase="BOOKING",
        candidate_document_type_keys=override or candidates,
        requirement_refs_by_document_type_key=(
            {k: v for k, v in requirement_refs.items() if k in override} if override else requirement_refs
        ),
        classification_mode=classification_mode,
        skip_reading_document_type_keys=skip_reading,
        gemini_tier=tier,
        **({"quality_gate": quality_gate} if quality_gate else {}),
        # DI's capture contract takes the file's identity only; it measures
        # the bytes itself on upload and rejects any other field.
        files=[{
            "clientUploadId": str(row["client_upload_id"]),
            "filename": filename,
            "contentType": content_type,
        }],
    )
    uploads = intent.get("uploads") or []
    if len(uploads) != 1:
        failures = [f for f in (intent.get("failures") or []) if isinstance(f, dict)]
        codes = {str(f.get("errorCode") or "") for f in failures}
        # A refusal of the request itself (DI's CONFLICT: this page's intent
        # already holds a stored file under another mapping) answers the same
        # on every retry; only a technical failure is worth trying again
        # (2026-10-20: 83 CONFLICT retries on 21 pages in one day).
        business = bool(codes) and codes <= {"CONFLICT", "INVALID_REQUEST", "VALIDATION_ERROR"}
        if "CONFLICT" in codes and _adopt_stored_upload(
            engine, work, row, v2_client=v2_client, token=token, context_ref=context_ref, queue_id=queue_id,
            filename=filename, content_type=content_type,
        ):
            return
        raise DiCaptureV2Error(
            status_code=409 if business else 503,
            detail=json.dumps({
                "detail": "The document service refused this page's upload intent ("
                          + ", ".join(sorted(c for c in codes if c) or ["no reason given"]) + ").",
                "retryable": not business,
            }),
        )
    upload = uploads[0]
    di_document_id = UUID(str(upload["documentId"]))

    upload_headers = {str(k): str(v) for k, v in (upload.get("uploadHeaders") or {}).items()}
    # The page is in storage already: where DI's address is in our own bucket it is copied there
    # inside storage and nothing is uploaded (9 Dec 2026, send_stored_to_upload_address).
    if not send_stored_to_upload_address(
        storage, str(row["page_object_key"]), str(upload["uploadUrl"]), upload_headers, payload=page_payload,
    ):
        with httpx.Client(timeout=45.0) as client:
            response = client.put(str(upload["uploadUrl"]), headers=upload_headers, content=page_payload)
            response.raise_for_status()
        logger.info("p2_di_upload_sent", file_bytes=len(page_payload))  # outbound bytes, measured (6 Dec 2026)

    v2_client.finalize_document(
        token=token,
        tenant_id=work.tenant_id,
        external_context_ref=context_ref,
        document_id=str(di_document_id),
    )

    _record_submitted_page(engine, work, row, queue_id=queue_id, di_document_id=di_document_id,
                           filename=filename, content_type=content_type)


def _record_submitted_page(
    engine: Engine, work: WorkItem, row: Any, *, queue_id: UUID, di_document_id: UUID, filename: str,
    content_type: str,
) -> None:
    """Record that DI holds this page as ``di_document_id`` and start polling
    it -- unless the page was settled while it was being sent (failed by
    the 30-minute clock, removed): then DI's new document is withdrawn at
    once, so DI does not read a page Audit Core has given up (review of
    #469, 2026-10-21)."""
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        recorded = connection.execute(
            text(
                """
                UPDATE auditcore.p2_document_queue
                SET di_document_id=:document_id,
                    queue_status='CLASSIFYING',
                    di_state='STORED',
                    di_submitted_at_utc=now(),
                    status_reason=NULL,
                    updated_at_utc=now()
                WHERE tenant_id=:tenant_id AND queue_id=:queue_id
                  AND queue_status NOT IN ('MERGED','FAILED','DEAD_LETTER','CANCELLED')
                RETURNING queue_id
                """
            ),
            {
                "tenant_id": work.tenant_id,
                "queue_id": queue_id,
                "document_id": di_document_id,
            },
        ).scalar_one_or_none()
        if recorded is None:
            withdraw_at_di(connection, tenant_id=work.tenant_id, journey_id=work.journey_id, queue_id=queue_id,
                           di_document_id=di_document_id, why="SENT_AFTER_THE_PAGE_WAS_SETTLED")
            logger.info("p2_sent_page_already_settled", di_document_id=str(di_document_id), **_work_fields(work))
            return
        connection.execute(
            text(
                """
                INSERT INTO auditcore.document_capture_v2_documents (
                    tenant_id, journey_id, stage_code, di_document_id,
                    client_upload_id, capture_status, original_filename,
                    content_type, created_by_actor_id
                ) VALUES (
                    :tenant_id, :journey_id, 'BOOKING', :document_id,
                    :client_upload_id, 'RECEIVING', :filename,
                    :content_type, :actor_id
                )
                ON CONFLICT (tenant_id, journey_id, client_upload_id)
                DO UPDATE SET di_document_id=EXCLUDED.di_document_id,
                              original_filename=EXCLUDED.original_filename,
                              content_type=EXCLUDED.content_type,
                              updated_at_utc=now()
                """
            ),
            {
                "tenant_id": work.tenant_id,
                "journey_id": work.journey_id,
                "document_id": di_document_id,
                "client_upload_id": str(row["client_upload_id"]),
                "filename": filename,
                "content_type": content_type,
                "actor_id": str(row["uploaded_by_actor_id"]),
            },
        )
        _enqueue_journey_reconcile(connection, work=work)


def _adopt_stored_upload(
    engine: Engine, work: WorkItem, row: Any, *, v2_client: Any, token: str, context_ref: str, queue_id: UUID,
    filename: str, content_type: str,
) -> bool:
    """DI answered CONFLICT for a client upload id Audit Core itself issued:
    an earlier attempt's file was stored even though its finalize call timed
    out, and DI is reading it (2026-10-20 review, S7). Adopt that document
    instead of failing the page. False when DI holds no such document."""
    for phase in ("BOOKING", "DELIVERY"):
        listing = v2_client.list_documents(
            token=token, tenant_id=work.tenant_id, external_context_ref=context_ref, phase=phase,
        )
        for item in listing.get("documents") or []:
            if (str(item.get("clientUploadId")) == str(row["client_upload_id"]) and item.get("documentId")
                    and str(item.get("state") or "") not in ("RECEIVING", "DELETED")):
                logger.info("p2_conflict_upload_adopted", di_document_id=str(item["documentId"]),
                            di_state=item.get("state"), **_work_fields(work))
                _record_submitted_page(engine, work, row, queue_id=queue_id,
                                       di_document_id=UUID(str(item["documentId"])),
                                       filename=filename, content_type=content_type)
                return True
    return False


def _enqueue_journey_reconcile(connection, *, work: WorkItem, delay_seconds: int = 2) -> None:
    _enqueue(
        connection,
        tenant_id=work.tenant_id,
        journey_id=work.journey_id,
        work_type="JOURNEY_RECONCILE",
        work_key=str(work.journey_id),
        payload={
            "uploadedBy": work.payload.get("uploadedBy"),
            "uploadedByRole": work.payload.get("uploadedByRole"),
        },
        correlation_id=work.correlation_id,
        delay_seconds=delay_seconds,
    )


@dataclass(frozen=True)
class PageOutcome:
    status: str
    reason: str | None
    # What to store as the page's last_error when it settles FAILED (the
    # failure code); None: DI's failureCode.
    last_error: str | None = None
    # How many attempts DI made (its attemptsMade), kept for the failure report.
    attempts: int | None = None


_QUALITY_FAILURE_PREFIX = "DI_QUALITY_"
_UNREADABLE_FAILURE_CODES = frozenset({"FILE_EMPTY", "INVALID_FILE_CONTENT", "CORRUPT", "UPLOAD_FAILED"})

# Product owner's retry rule (2026-10-21 12:24 IST, replacing the night
# attempt of 2026-10-20), and his decision of 2026-10-22: nothing is read
# again at night. Document Intelligence makes every retry itself
# (verigence-di retry_policy.py: T0, T0+10 and T0+20 minutes, then FAILED)
# and reports, per page, what failed (failureKind: AI / TECHNICAL / DOCUMENT
# / CONFIGURATION), whether the page passed its upload scan (scanPassed),
# whether it holds another attempt (nextAttemptAtUtc) and how many attempts
# it made (attemptsMade). Audit Core never stacks retries of its own on top;
# a FAILED page raises the PC's "Document to resubmit" task with the reason
# in plain words, and no file takes more than 30 minutes
# (fail_unsettled_pages). A page our own setup refused (Gemini refused our
# key or model) is FAILED like any other, says it is our setup problem, and
# the Team Lead is alerted; nobody reads it again by night (2026-10-22).
# DI codes for an AI failure that a later attempt can fix (DI's
# AI_RETRYABLE_FAILURE_CODES).
_AI_RETRYABLE_CODES = frozenset({
    "DOCUMENT_AI_RATE_LIMITED", "DOCUMENT_AI_UNAVAILABLE", "DOCUMENT_AI_RESPONSE_INVALID",
    "CLASSIFICATION_PROVIDER_ERROR", "EXTRACTION_PROVIDER_ERROR",
})
# The PC was told: "again after 10 minutes, and again after 20 minutes".
_AI_RETRYING_REASON = ("AI reading failed — it is tried again 10 and 20 minutes after the first try. "
                       "Nothing to do now.")
_TECHNICAL_RETRYING_REASON = ("Document service had a problem with this page — it is tried again 10 and 20 "
                              "minutes after the first try. Nothing to do yet.")
# A further attempt DI holds for a page whose reading had failed for good: a
# "Read again" -- one attempt (2026-10-20 re-review).
_READ_AGAIN_REASON = "Being read again (one attempt). Nothing to do now."
_AI_REFUSED_REASON = "AI couldn't read this page — please upload it again."
_NOT_SCANNED_REASON = "File couldn't be scanned — please reload it."
# Gemini refused our key or model (2026-10-21): never the PC's to fix. Since
# 2026-10-22 nothing re-reads it at night, so the page is uploaded again.
_SETUP_REASON = SETUP_PAGE_TEXT
_CONFIG_REASON = ("Document Intelligence is not set up to read this page on our side. Ask your Team Lead to "
                  "raise it with support, then retry the page from the card once it is fixed.")
# A page that carries more than one document (22 Nov 2026). Document Intelligence refuses
# it under its own code and never tries it again: what is on the page does not change.
# Live that day 27 pages PCs had typed as a receipt or an accessory invoice were answered
# by the AI with two or more documents; they were refused three attempts at a time as "AI
# reading failed. Please upload this page again", and the same page uploaded again got the
# same answer. Product owner, 17 Nov: a page with two receipts is not accepted and not
# split; 22 Nov: "the PC would be told the page carries more than one document and to
# upload each one as its own page, there would be no retries, and the morning job would
# skip them" (uc03_p2_failed_resend sends only failures on our side: this is not one).
SEVERAL_DOCUMENTS_CODE = "PAGE_HAS_SEVERAL_DOCUMENTS"
SEVERAL_DOCUMENTS_REASON = ("This page carries more than one document (for example two receipts on one page). "
                            "Upload each document as its own page; uploading the same page again will not help.")
NOT_READ_IN_TIME_CODE = "NOT_READ_IN_30_MIN"
NOT_READ_IN_TIME_REASON = "Not read within 30 minutes. Please upload this page again."


def _attempts_text(di_item: dict[str, Any]) -> str:
    """How many times the step was tried, as DI counted it (2026-10-21).
    One attempt -- or a count DI does not report -- says "tried once": DI
    refuses a retry that would start more than 25 minutes after it received
    the page, so a page that failed late (queued behind a burst) fails after
    one attempt, and "tried again automatically" would be untrue (review of
    #469, second review)."""
    attempts = di_item.get("attemptsMade")
    if isinstance(attempts, int) and attempts > 1:
        return f"tried {attempts} times (at once, then 10 and 20 minutes later)" if attempts == 3 \
            else f"tried {attempts} times"
    return "tried once"


def _di_failure_code(di_item: dict[str, Any]) -> str:
    """The code behind DI's verdict on a page: the reading failure's when
    reading failed, else the upload / classification failure's."""
    if str(di_item.get("processingStatus") or "") in ("FAILED", "RETRY_PENDING"):
        code = di_item.get("processingFailureCode") or di_item.get("failureCode")
    else:
        code = di_item.get("failureCode") or di_item.get("processingFailureCode")
    return str(code or "").upper()


def _failed_page_outcome(di_item: dict[str, Any]) -> PageOutcome:
    """A page DI has FAILED, told to the PC in plain words (product owner's
    rule 2026-10-21). A DI that does not report failureKind yet keeps the
    earlier wording."""
    kind = di_item.get("failureKind")
    code = _di_failure_code(di_item)
    attempts = di_item.get("attemptsMade") if isinstance(di_item.get("attemptsMade"), int) else None
    if kind == "CONFIGURATION":
        if code == SETUP_FAILURE_CODE:
            return PageOutcome("FAILED", _SETUP_REASON, code, attempts)
        return PageOutcome("FAILED", _CONFIG_REASON, code or None, attempts)
    if kind == "AI":
        if di_item.get("scanPassed") is not True:
            return PageOutcome("FAILED", _NOT_SCANNED_REASON, code or None, attempts)
        if code in _AI_RETRYABLE_CODES:
            return PageOutcome("FAILED", f"AI reading failed — {_attempts_text(di_item)}. Please upload this page "
                                         "again.", code, attempts)
        return PageOutcome("FAILED", _AI_REFUSED_REASON, code or None, attempts)
    if kind == "TECHNICAL":
        return PageOutcome("FAILED", f"Document service couldn't process this page — {_attempts_text(di_item)}. "
                                     "Retry the page from the card, or upload it again.", code or None, attempts)
    return PageOutcome("FAILED", _di_failure_reason(di_item), code or None, attempts)


def _in_hand_reason(di_item: dict[str, Any] | None) -> str | None:
    """Why a page DI still has in hand is waiting, when an attempt already
    failed and DI has scheduled the next."""
    kind = (di_item or {}).get("failureKind")
    if (di_item or {}).get("nextAttemptAtUtc") and str((di_item or {}).get("processingStatus") or "") == "FAILED":
        # DI's retries leave the document RETRY_PENDING; a document still
        # FAILED with an attempt queued is a Read again.
        return _READ_AGAIN_REASON
    if kind == "AI":
        return _AI_RETRYING_REASON
    if kind == "TECHNICAL":
        return _TECHNICAL_RETRYING_REASON
    return None


def _in_hand_state(di_item: dict[str, Any]) -> str:
    return "EXTRACTING" if str(di_item.get("state") or "") == "CLASSIFIED" else "CLASSIFYING"


def recovery_decision(
    *,
    di_item: dict[str, Any] | None,
    marker: str,
    submitted_at: datetime | None = None,
    now: datetime | None = None,
) -> str:
    """What to do with a page the PC (marker "r") asked to recover, given
    what Document Intelligence holds for it: a page state to poll from
    ("SYNCING_TO_AUDIT_CORE" when DI has read it, so the worker copies;
    "EXTRACTING" or "CLASSIFYING" while DI still has it in hand), "REUPLOAD"
    when DI has given it up or no longer knows it, or "REREAD" when our setup
    refused a page DI had already identified (one more reading of the copy DI
    holds). Only a person's Retry gets here: there is no night look-up since
    2026-10-22, and nothing is ever read again by night. ``marker``,
    ``submitted_at`` and ``now`` are no longer used."""
    del marker, submitted_at, now
    state = str((di_item or {}).get("state") or "")
    processing = str((di_item or {}).get("processingStatus") or "")
    failed = state == "FAILED" or (state == "CLASSIFIED" and processing == "FAILED")
    if di_item is not None and failed and di_item.get("nextAttemptAtUtc"):
        # DI holds another attempt, queued or running (a Read again): poll
        # and copy its result, never tell the PC the page failed
        # (2026-10-20 review, B1).
        return _in_hand_state(di_item)
    if di_item is None or state in ("FAILED", "DELETED"):
        return "REUPLOAD"
    if state == "CLASSIFIED":
        if processing == "PROCESSED":
            return "SYNCING_TO_AUDIT_CORE"
        if processing == "FAILED":
            return "REREAD" if di_item is not None and di_item.get("failureKind") == "CONFIGURATION" else "REUPLOAD"
        return "EXTRACTING"
    return "CLASSIFYING"


def _recover_page(engine: Engine, work: WorkItem, row: dict[str, Any]) -> None:
    """A FAILED page the PC asked to recover (Retry): look at what Document
    Intelligence already holds for it before ever uploading it again
    (decision 2026-09-30: never re-read what DI already read)."""
    marker = str(work.payload.get("recover"))
    queue_id = UUID(work.work_key)
    context_ref, token, _, _ = _di_context_and_requirements(engine, work)
    v2_client = get_di_capture_v2_client()
    di_item: dict[str, Any] | None = None
    for phase in ("BOOKING", "DELIVERY"):
        listing = v2_client.list_documents(
            token=token, tenant_id=work.tenant_id, external_context_ref=context_ref, phase=phase,
        )
        for item in listing.get("documents") or []:
            if str(item.get("documentId")) == str(row["di_document_id"]):
                di_item = item
    decision = recovery_decision(
        di_item=di_item, marker=marker, submitted_at=row.get("di_submitted_at_utc"), now=datetime.now(UTC),
    )
    logger.info(
        "p2_page_recovery",
        tenant_id=work.tenant_id,
        journey_id=str(work.journey_id),
        queue_id=str(queue_id),
        di_document_id=str(row["di_document_id"]),
        marker=marker,
        di_state=(di_item or {}).get("state"),
        di_processing_status=(di_item or {}).get("processingStatus"),
        decision=decision,
    )
    if decision == "REUPLOAD" and di_item is not None and str(di_item.get("state") or "") != "DELETED":
        # The page is sent again as a new DI document: the old one is deleted
        # first (as a retired fragment is), so DI cannot revive it and leave
        # the journey with two documents for one page (final check F1,
        # 2026-10-21). A failure here fails the look-up, which retries.
        v2_client.delete_document(
            token=token, tenant_id=work.tenant_id, external_context_ref=context_ref,
            document_id=str(row["di_document_id"]),
        )
        logger.info("p2_page_recovery_old_document_deleted", di_document_id=str(row["di_document_id"]),
                    **_work_fields(work))
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        if decision == "REREAD":
            request_page_reread(
                connection, tenant_id=work.tenant_id, journey_id=work.journey_id, queue_id=queue_id,
                requested_by=str(work.payload.get("uploadedBy") or "SYSTEM"), correlation_id=work.correlation_id,
            )
        elif decision == "REUPLOAD":
            requeue_page_for_ingest(
                connection, tenant_id=work.tenant_id, journey_id=work.journey_id, queue_id=queue_id,
                client_upload_id=str(row["client_upload_id"]), marker=marker,
                requested_by=str(work.payload.get("uploadedBy") or "SYSTEM"), correlation_id=work.correlation_id,
            )
        else:
            # DI has the page in hand or has read it: poll and copy.
            connection.execute(
                text(
                    """
                    UPDATE auditcore.p2_document_queue
                    SET queue_status=:status, status_reason=:reason, last_error=NULL, updated_at_utc=now()
                    WHERE tenant_id=:tenant_id AND queue_id=:queue_id
                      AND queue_status NOT IN ('MERGED','FAILED','DEAD_LETTER','CANCELLED')
                    """
                ),
                {"tenant_id": work.tenant_id, "queue_id": queue_id, "status": decision,
                 "reason": _in_hand_reason(di_item) if decision != "SYNCING_TO_AUDIT_CORE" else None},
            )
            _enqueue_journey_reconcile(connection, work=work)


def _di_failure_reason(di_item: dict[str, Any] | None) -> str:
    """Why the document service failed a page, as the PC should read it: a
    scan-quality rejection is final and needs a re-scan, not a retry."""
    code = _di_failure_code(di_item or {})
    detail = str((di_item or {}).get("failureDetail") or "").strip().rstrip(".")
    if code.startswith(_QUALITY_FAILURE_PREFIX):
        return (f"Page rejected: {detail or 'it did not pass the scan quality check'}. "
                "Re-scan this page and upload it again; retrying will not help.")
    if code in _UNREADABLE_FAILURE_CODES:
        # The file failed DI's upload scan (2026-10-20 wording).
        return f"{_NOT_SCANNED_REASON[:-1]}{' (' + detail + ')' if detail else ''}."
    if code == "DOCUMENT_AI_CONTENT_BLOCKED":
        return "AI declined to read this page's content — check the page and upload it again."
    if code == SEVERAL_DOCUMENTS_CODE:
        return SEVERAL_DOCUMENTS_REASON
    return "Document Intelligence could not read this page. Retry or re-upload it." + (f" ({detail})" if detail else "")


# Set on a page once the worker itself copied DI's result and there was
# nothing in it. Distinct from the wording the old timer-based path used, so
# the nightly sweep can tell a page that was genuinely read empty from one
# that was merely never copied.
_NOTHING_READ_REASON = "Document Intelligence read this page but found no values on it."
# A page no known document type fits (product owner 12 Nov 2026): "if the document fails
# classification due to schema not available, then we have to send a message that system
# doesn't understand the document. Pls recheck and if required submit again". A page refused
# for its scan quality keeps its own message.
# Then (same day): "these documents which are not recognized can be uploaded in the photos ...
# alter the message that given pages are not understood. If they need to be scanned and
# extracted pls consult with TL and reupload otherwise they are copied to the extras folder ...
# make it simple". The page is kept in the journey's Extras (uc03_p2_vehicle_photos).
UNRECOGNISED_REASON = (
    "The system did not understand this page. It is kept in Photos and other documents (Extras) and is not read. If it needs to be read, check with your TL and upload it again."
)
_NOT_QUEUED_REASON = (
    "Identified but not read: the booking already holds this document, or this document "
    "type is not read. Kept as supporting evidence."
)
_EXTRA_COPY_REASON = "Read, but this booking already has this document; kept as an extra copy."


def classify_page_outcome(
    *,
    di_item: dict[str, Any] | None,
    extracted_count: int,
    submitted_at: datetime | None,
    facts_copy: str | None,
    now: datetime,
) -> PageOutcome:
    """Map DI's durable capture state onto one P2 page state.

    DI capture states: RECEIVING, STORED, CLASSIFYING, CLASSIFIED, UNKNOWN,
    FAILED, DELETED. DI processing (extraction) status: NOT_STARTED,
    PROCESSING, RETRY_PENDING, PROCESSED, FAILED. READY means Audit Core
    holds the page's values. ``facts_copy`` is what this reconcile's own
    copy of DI's result did (_copy_page_facts): "COPIED" (the values, or
    the absence of any, are durable now), "UNLINKED" (nothing to hold them
    against: the booking already has this document) or None (the copy did
    not run this round, look again shortly)."""
    age = (now - submitted_at).total_seconds() if submitted_at else 0.0
    if extracted_count > 0:
        return PageOutcome("READY", None)
    if di_item is None:
        if age > 300:
            return PageOutcome("FAILED", "The page is no longer known to Document Intelligence. Retry the page.")
        return PageOutcome("CLASSIFYING", None)

    state = str(di_item.get("state") or "")
    processing = str(di_item.get("processingStatus") or "")
    if state == "DELETED":
        return PageOutcome("CANCELLED", "The page was removed from Document Intelligence.")
    if state == "FAILED" or processing == "FAILED":
        if di_item.get("nextAttemptAtUtc"):
            # DI has another attempt queued or running (2026-10-20 review, B1).
            return PageOutcome(_in_hand_state(di_item), _in_hand_reason(di_item))
        return _failed_page_outcome(di_item)
    if state == "UNKNOWN":
        # Docket covers, letters, e-mails, printouts: evidence, never a blocker.
        return PageOutcome("SUPPORTING", UNRECOGNISED_REASON)
    if state == "CLASSIFIED" and processing == "PROCESSED":
        if facts_copy == "COPIED":
            return PageOutcome("NEEDS_REVIEW", _NOTHING_READ_REASON)
        if facts_copy == "UNLINKED":
            return PageOutcome("SUPPORTING", _EXTRA_COPY_REASON)
        if facts_copy == FACTS_COPY_GAVE_UP:
            return PageOutcome("FAILED", _FACTS_COPY_GAVE_UP_REASON)
        return PageOutcome("SYNCING_TO_AUDIT_CORE", None)
    if state == "CLASSIFIED":
        if di_item.get("extractionQueued") is False and processing in ("", "PENDING", "NOT_STARTED"):
            # DI classified the page and then left it alone (an extra copy
            # of a document the booking already holds, a type with no
            # checklist slot or no extraction profile). Nothing is ever
            # going to read it: settle it now rather than show "reading"
            # for ever (seen live 2026-10-01, a file stuck for 12 hours).
            return PageOutcome("SUPPORTING", _NOT_QUEUED_REASON)
        return PageOutcome("EXTRACTING", _in_hand_reason(di_item))
    return PageOutcome("CLASSIFYING", _in_hand_reason(di_item))


def _copy_page_facts(
    engine: Engine,
    *,
    work: WorkItem,
    page: dict[str, Any],
    di_item: dict[str, Any],
    requirement_refs: dict[str, str],
) -> str | None:
    """Copy a processed page's values from Document Intelligence into Audit
    Core, right here in the reconcile, instead of waiting for DI's one-shot
    link callback and the in-memory background task it used to trigger
    (lost on a redeploy, dropped after lock contention, never retried on a
    non-retryable reply). A plain read of a result DI already holds: no
    model call, ever. Returns "COPIED" once the values (or the absence of
    any) are durable, "UNLINKED" when the booking has no slot left for this
    document (an extra copy), None when the copy could not run this round
    (per-journey lock busy, DI or Security unreachable) and should be tried
    again on the next poll."""
    from audit_core.uc03_confidence_review_policy import (
        DocumentSyncLockBusyError,
        _prefetch_document_for_sync,
        _sync_booking_document_once,
    )
    from audit_core.uc03_document_capture_v2 import _ensure_evidence_link_for_resync

    document_id = UUID(str(page["di_document_id"]))
    document_type = str(di_item.get("classifiedDocumentTypeKey") or "")
    requirement_ref = requirement_refs.get(document_type)
    try:
        with engine.begin() as connection:
            set_tenant_context(connection, work.tenant_id)
            held = connection.execute(
                text(
                    """
                    SELECT COUNT(*) FROM auditcore.journey_document_extracted_fields
                    WHERE tenant_id=:t AND journey_id=:j AND di_document_id=:d
                    """
                ),
                {"t": work.tenant_id, "j": work.journey_id, "d": document_id},
            ).scalar_one()
            if int(held or 0) > 0:
                return "COPIED"
            # A reading moved here from the journey it was first read on (a file joined to this
            # booking, uc03_duplicate_merge._move_unit, 2026-11-24): that journey is deleted
            # right after, and until it is its evidence still holds the document (one evidence
            # row per DI document). Wait for it, never link it there or copy it as an extra.
            if connection.execute(
                text("SELECT 1 FROM auditcore.evidence WHERE tenant_id=:t AND di_document_id=:d "
                     "AND journey_id<>:j LIMIT 1"),
                {"t": work.tenant_id, "j": work.journey_id, "d": document_id},
            ).scalar_one_or_none():
                return None
            if requirement_ref is not None:
                linked = _ensure_evidence_link_for_resync(
                    connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
                    requirement_ref=requirement_ref, document_id=document_id, service_id="p2-worker",
                )
            else:
                linked = bool(connection.execute(
                    text(
                        """
                        SELECT 1 FROM auditcore.evidence
                        WHERE tenant_id=:t AND di_document_id=:d AND association_status='ACTIVE'
                        """
                    ),
                    {"t": work.tenant_id, "d": document_id},
                ).scalar_one_or_none())
            stage_code = connection.execute(
                text(
                    """
                    SELECT stage_code FROM auditcore.document_capture_v2_documents
                    WHERE tenant_id=:t AND journey_id=:j AND di_document_id=:d
                    """
                ),
                {"t": work.tenant_id, "j": work.journey_id, "d": document_id},
            ).scalar_one_or_none() or "BOOKING"
        if not linked:
            return "UNLINKED"
        security_client = get_security_oauth_client()
        di_client = get_di_client()
        prefetched = _prefetch_document_for_sync(
            engine, tenant_id=work.tenant_id, journey_id=work.journey_id, document_id=document_id,
            security_client=security_client, di_client=di_client,
        )
        if prefetched is None:
            return "UNLINKED"
        _sync_booking_document_once(
            engine, tenant_id=work.tenant_id, journey_id=work.journey_id, document_id=document_id,
            service_id="p2-worker", stage_code=str(stage_code).upper(),
            security_client=security_client, di_client=di_client, prefetched=prefetched,
            facts_only=True,  # the Journey-wide work runs in STAGE_RECOMPUTE (2026-10-29)
        )
        return "COPIED"
    except DocumentSyncLockBusyError:
        return None
    except Exception as exc:
        transient = _is_transient_copy_failure(exc)
        logger.warning(
            "p2_page_facts_copy_failed",
            tenant_id=work.tenant_id,
            journey_id=str(work.journey_id),
            di_document_id=str(document_id),
            transient=transient,
            exc_info=True,
        )
        if transient:
            return None
        failures = _count_facts_copy_failure(engine, work=work, queue_id=page["queue_id"], exc=exc)
        if failures >= _FACTS_COPY_MAX_FAILURES:
            logger.error(
                "p2_page_facts_copy_gave_up",
                tenant_id=work.tenant_id,
                journey_id=str(work.journey_id),
                di_document_id=str(document_id),
                failures=failures,
                exc_type=type(exc).__name__,
            )
            return FACTS_COPY_GAVE_UP
        return None


# Decision 2026-10-19: a facts copy that fails for a reason that will not go
# away by waiting (a database rule refusing the write, a data error) used to
# be treated like "DI not finished yet": the page never settled, the
# reconcile rescheduled itself every five minutes for ever (a reschedule
# never counts toward the dead-letter limit) and held a worker slot for one
# to three minutes each time -- found live 2026-10-19, three Journeys, 47
# rounds in under three hours. After this many such failures in a row the
# page settles as FAILED with a plain reason instead; a PC's Retry resets
# the count (uc03_p2_runtime resets attempt_count).
_FACTS_COPY_MAX_FAILURES = 3
FACTS_COPY_GAVE_UP = "GAVE_UP"
_FACTS_COPY_GAVE_UP_REASON = (
    "Audit Core could not save this page's values (a system error, not a problem with the scan). "
    "Use Retry once it has been fixed."
)


def _is_transient_copy_failure(exc: BaseException) -> bool:
    """Failures that waiting can fix: a dependency (DI, Security) unreachable,
    the database busy or timing out. These keep the old "look again shortly"
    behaviour and never count toward giving up."""
    import httpx
    from sqlalchemy.exc import OperationalError

    from audit_core.di_client import DiClientError
    from audit_core.errors import DependencyUnavailableError
    from audit_core.security import SecurityTokenError as SecurityTokenErrorA
    from audit_core.security_integration import (
        SecurityTokenError as SecurityTokenErrorB,
    )

    return isinstance(
        exc,
        (
            OperationalError,
            DependencyUnavailableError,
            DiClientError,
            SecurityTokenErrorA,
            SecurityTokenErrorB,
            httpx.HTTPError,
            TimeoutError,
            ConnectionError,
        ),
    )


def _count_facts_copy_failure(engine: Engine, *, work: WorkItem, queue_id: Any, exc: BaseException) -> int:
    """One more consecutive non-transient facts-copy failure on this page;
    returns the count. Its own short transaction: the copy's own one has
    already rolled back."""
    try:
        with engine.begin() as connection:
            set_tenant_context(connection, work.tenant_id)
            return int(
                connection.execute(
                    text(
                        """
                        UPDATE auditcore.p2_document_queue
                        SET attempt_count = attempt_count + 1,
                            last_error = :error,
                            updated_at_utc = now()
                        WHERE tenant_id=:t AND queue_id=:q
                        RETURNING attempt_count
                        """
                    ),
                    {"t": work.tenant_id, "q": queue_id,
                     "error": f"FACTS_COPY_FAILED: {type(exc).__name__}"},
                ).scalar_one_or_none()
                or 0
            )
    except Exception:
        logger.warning("p2_page_facts_copy_failure_not_counted", tenant_id=work.tenant_id, exc_info=True)
        return 0


def _reconcile_delay(oldest_submitted: datetime | None, now: datetime) -> int:
    age = (now - oldest_submitted).total_seconds() if oldest_submitted else 0.0
    if age < 60:
        return 2
    if age < 300:
        return 5
    if age < 900:
        return 15
    # Past a quarter of an hour the page is in DI's own retry ladder; one
    # look every half minute per journey is plenty and keeps a burst of
    # uploads from turning into a burst of DI listing calls. Past an hour
    # the page is queued behind a burst or waiting out a quota: five minutes.
    if age < 3600:
        return 30
    return 300


# A page that is still not settled this long after it was submitted is not being read: it is
# stuck (product owner 2026-10-21: "No file should take more than 30 mins"; Drive pages get
# 60). Found live 2 Dec 2026 (hosting cost): eleven pages carried to a booking on 27 Nov, whose
# copy was then never deleted, sat in SYNCING_TO_AUDIT_CORE for five days. Their reconcile came
# back every five minutes for ever, and "a page still being read" kept both workers and the
# database up through every night's sleep. A stuck page is still looked at, once an hour (it
# settles by itself the moment what it waits for is done), and it no longer holds the night open.
_PAGE_STUCK_SECONDS = float(os.environ.get("P2_PAGE_STUCK_MINUTES", "120")) * 60
_STUCK_RECONCILE_SECONDS = 3600


def reconcile_wait_seconds(*, oldest_submitted: datetime | None, newest_submitted: datetime | None,
                           other_waiting: bool, now: datetime) -> int:
    """When to look at a Journey's waiting pages again. As before (_reconcile_delay, by the
    oldest waiting page) while any of them was submitted within _PAGE_STUCK_SECONDS, or while
    the Journey waits on something else (a fragment to retire, a file to group); once an hour
    when every page still waiting is stuck."""
    if (
        not other_waiting
        and newest_submitted is not None
        and (now - newest_submitted).total_seconds() >= _PAGE_STUCK_SECONDS
    ):
        return _STUCK_RECONCILE_SECONDS
    return _reconcile_delay(oldest_submitted, now)


# Pages that have not yet been classified by DI; grouping waits for them.
_PAGE_UNCLASSIFIED_STATES = (
    "QUEUED", "PREPARING_PAGE", "DI_UPLOAD_PREPARING", "DI_UPLOADING",
    "DI_FINALIZING", "CLASSIFYING", "RETRY_WAIT",
)
# Keep re-voiding a merged fragment for a while: a late DI document-link may
# still land after the fragment was retired.
_FRAGMENT_WATCH_MINUTES = 30


def _journey_reconcile(engine: Engine, work: WorkItem) -> None:
    """Reconcile every in-flight unit of one Journey with a single DI listing.

    1. short read: units waiting on DI, merged fragments to retire, batches
       awaiting page grouping
    2. DI listing for both phases + fragment deletes (no transaction open)
    3. short write: apply classification, settle units, void fragment
       evidence, start grouping, request recompute
    """
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        pending = connection.execute(
            text(
                """
                SELECT queue_id, batch_id, di_document_id, queue_status,
                       di_submitted_at_utc, di_processed_seen_at_utc, created_at_utc
                FROM auditcore.p2_document_queue
                WHERE tenant_id=:tenant_id AND journey_id=:journey_id
                  AND di_document_id IS NOT NULL
                  AND queue_status = ANY(:states)
                """
            ),
            {
                "tenant_id": work.tenant_id,
                "journey_id": work.journey_id,
                "states": list(_PAGE_RECONCILE_STATES),
            },
        ).mappings().all()
        fragments = connection.execute(
            text(
                """
                SELECT queue_id, di_document_id, retired_at_utc
                FROM auditcore.p2_document_queue
                WHERE tenant_id=:tenant_id AND journey_id=:journey_id
                  AND queue_status='MERGED' AND di_document_id IS NOT NULL
                  AND (retired_at_utc IS NULL
                       OR retired_at_utc > now() - (:watch * interval '1 minute'))
                """
            ),
            {"tenant_id": work.tenant_id, "journey_id": work.journey_id, "watch": _FRAGMENT_WATCH_MINUTES},
        ).mappings().all()
        grouping_due = connection.execute(
            text(
                """
                SELECT b.batch_id
                FROM auditcore.p2_upload_batches b
                WHERE b.tenant_id=:tenant_id AND b.journey_id=:journey_id
                  AND b.grouping_status='PENDING'
                """
            ),
            {"tenant_id": work.tenant_id, "journey_id": work.journey_id},
        ).scalars().all()
    if not pending and not fragments and not grouping_due:
        return

    di_documents: dict[str, dict[str, Any]] = {}
    requirement_refs: dict[str, str] = {}
    if pending or fragments:
        context_ref, token, _, requirement_refs = _di_context_and_requirements(engine, work)
        v2_client = get_di_capture_v2_client()
        for phase in ("BOOKING", "DELIVERY"):
            listing = v2_client.list_documents(
                token=token,
                tenant_id=work.tenant_id,
                external_context_ref=context_ref,
                phase=phase,
            )
            for item in listing.get("documents") or []:
                di_documents.setdefault(str(item.get("documentId")), item)
        for fragment in fragments:
            if str(fragment["di_document_id"]) in di_documents:
                try:
                    v2_client.delete_document(
                        token=token,
                        tenant_id=work.tenant_id,
                        external_context_ref=context_ref,
                        document_id=str(fragment["di_document_id"]),
                    )
                    di_documents.pop(str(fragment["di_document_id"]), None)
                except Exception:
                    # The original upload is retained and the fragment's
                    # evidence is voided below either way; retry next poll.
                    logger.warning(
                        "p2_fragment_di_delete_failed",
                        tenant_id=work.tenant_id,
                        di_document_id=str(fragment["di_document_id"]),
                        exc_info=True,
                    )

    # Pages DI has finished reading: copy their values now, outside any
    # transaction, one page at a time (no lock storm), before settling.
    facts_copies: dict[str, str | None] = {}
    for page in pending:
        di_item = di_documents.get(str(page["di_document_id"]))
        if (
            di_item is not None
            and page["queue_status"] in ("CLASSIFYING", "EXTRACTING", "SYNCING_TO_AUDIT_CORE")
            and str(di_item.get("state") or "") == "CLASSIFIED"
            and str(di_item.get("processingStatus") or "") == "PROCESSED"
        ):
            facts_copies[str(page["queue_id"])] = _copy_page_facts(
                engine, work=work, page=dict(page), di_item=di_item, requirement_refs=requirement_refs,
            )

    now = datetime.now(UTC)
    still_waiting = False
    other_waiting = False  # a fragment to retire or a file to group: never "stuck pages only"
    oldest_waiting: datetime | None = None
    newest_waiting: datetime | None = None
    facts_changed = False
    unclassified_settled = False
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        _owned(connection, work)
        if di_documents:
            apply_di_classification(
                connection,
                tenant_id=work.tenant_id,
                journey_id=work.journey_id,
                di_documents=list(di_documents.values()),
                actor_id=str(work.payload.get("uploadedBy") or "SYSTEM"),
                actor_role=str(work.payload.get("uploadedByRole") or "PC"),
                correlation_id=work.correlation_id or "",
            )
        for page in pending:
            outcome = _reconcile_page(
                connection,
                work=work,
                page=dict(page),
                di_item=di_documents.get(str(page["di_document_id"])),
                now=now,
                facts_copy=facts_copies.get(str(page["queue_id"])),
            )
            if outcome.status == "READY" or facts_copies.get(str(page["queue_id"])) == "COPIED":
                # A page whose facts were copied (READY or NEEDS_REVIEW) asks for
                # the one STAGE_RECOMPUTE that materialises them (facts_only copy).
                facts_changed = True
            if outcome.status == "SUPPORTING" and page["queue_status"] != "SUPPORTING":
                unclassified_settled = True
            if outcome.status not in _PAGE_SETTLED_STATES:
                still_waiting = True
                submitted = page["di_submitted_at_utc"] or page["created_at_utc"]
                if oldest_waiting is None or submitted < oldest_waiting:
                    oldest_waiting = submitted
                if newest_waiting is None or submitted > newest_waiting:
                    newest_waiting = submitted
        if fragments:
            facts_changed = _retire_fragments(connection, work=work, fragments=list(fragments)) or facts_changed
            if any(f["retired_at_utc"] is None for f in fragments):
                still_waiting = other_waiting = True
        for batch_id in grouping_due:
            if _start_grouping_when_classified(connection, work=work, batch_id=UUID(str(batch_id))):
                continue
            still_waiting = other_waiting = True
        if facts_changed:
            note_facts_changed(
                connection,
                tenant_id=work.tenant_id,
                journey_id=work.journey_id,
                reason="DOCUMENT_READY",
                correlation_id=work.correlation_id,
            )
        if unclassified_settled:
            # A page DI could not classify needs the PC now, not at the
            # next stage recompute (which a supporting page never triggers).
            sync_unclassified_page_tasks(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)
        # The file's status task ("check back after 1 hour", then "upload
        # page 2 on its own") is raised and refreshed from here: this loop
        # is what keeps ticking while pages wait on Document Intelligence.
        # It runs on the last round too: a page rejected for scan quality
        # while its siblings were still being read only becomes the High
        # task once the file is otherwise done, which is this round
        # (2026-09-30: the banner promised a task that was never raised).
        sync_processing_failure_tasks(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)

    if still_waiting:
        delay = reconcile_wait_seconds(oldest_submitted=oldest_waiting, newest_submitted=newest_waiting,
                                       other_waiting=other_waiting, now=now)
        if delay == _STUCK_RECONCILE_SECONDS:
            logger.warning("p2_reconcile_pages_stuck", tenant_id=work.tenant_id, journey_id=str(work.journey_id),
                           newest_submitted=newest_waiting.isoformat() if newest_waiting else None,
                           next_look_in_seconds=delay)
        raise RescheduleWork(
            "Waiting for Document Intelligence to finish processing.",
            delay_seconds=delay,
        )


def _start_grouping_when_classified(connection, *, work: WorkItem, batch_id: UUID) -> bool:
    """Queue BATCH_GROUP once every page of the batch has a classification.
    Returns True when grouping was started."""
    unclassified = connection.execute(
        text(
            """
            SELECT COUNT(*) FROM auditcore.p2_document_queue
            WHERE tenant_id=:tenant_id AND batch_id=:batch_id AND unit_kind='PAGE'
              AND queue_status = ANY(:states)
            """
        ),
        {"tenant_id": work.tenant_id, "batch_id": batch_id, "states": list(_PAGE_UNCLASSIFIED_STATES)},
    ).scalar_one()
    if unclassified:
        return False
    started = connection.execute(
        text(
            """
            UPDATE auditcore.p2_upload_batches
            SET grouping_status='GROUPING', updated_at_utc=now()
            WHERE tenant_id=:tenant_id AND batch_id=:batch_id AND grouping_status='PENDING'
            RETURNING batch_id
            """
        ),
        {"tenant_id": work.tenant_id, "batch_id": batch_id},
    ).scalar_one_or_none()
    if started is not None:
        _enqueue(
            connection,
            tenant_id=work.tenant_id,
            journey_id=work.journey_id,
            work_type="BATCH_GROUP",
            work_key=str(batch_id),
            payload=work.payload,
            correlation_id=work.correlation_id,
        )
    return True


def _retire_fragments(connection, *, work: WorkItem, fragments: list[dict[str, Any]]) -> bool:
    """Void evidence of pages merged into a grouped document. Idempotent."""
    stages: set[str] = set()
    for fragment in fragments:
        voided = connection.execute(
            text(
                """
                UPDATE auditcore.evidence
                SET association_status='VOIDED',
                    void_reason='P2_MERGED_INTO_DOCUMENT',
                    voided_at_utc=now()
                WHERE tenant_id=:tenant_id AND journey_id=:journey_id
                  AND di_document_id=:document_id AND association_status='ACTIVE'
                RETURNING process_area
                """
            ),
            {
                "tenant_id": work.tenant_id,
                "journey_id": work.journey_id,
                "document_id": fragment["di_document_id"],
            },
        ).scalars().all()
        stages.update(str(stage or "BOOKING").upper() for stage in voided)
        connection.execute(
            text(
                """
                UPDATE auditcore.document_capture_v2_documents
                SET capture_status='SUPERSEDED', updated_at_utc=now()
                WHERE tenant_id=:tenant_id AND journey_id=:journey_id
                  AND di_document_id=:document_id AND capture_status <> 'SUPERSEDED'
                """
            ),
            {
                "tenant_id": work.tenant_id,
                "journey_id": work.journey_id,
                "document_id": fragment["di_document_id"],
            },
        )
        if fragment["retired_at_utc"] is None:
            connection.execute(
                text(
                    """
                    UPDATE auditcore.p2_document_queue SET retired_at_utc=now(), updated_at_utc=now()
                    WHERE tenant_id=:tenant_id AND queue_id=:queue_id
                    """
                ),
                {"tenant_id": work.tenant_id, "queue_id": fragment["queue_id"]},
            )
    for stage in sorted(stages):
        _rematerialize_stage(connection, tenant_id=work.tenant_id, journey_id=work.journey_id, stage_code=stage)
    return bool(stages)


def _group_batch(engine: Engine, work: WorkItem) -> None:
    """Combine classified pages of one upload into business documents."""
    batch_id = UUID(work.work_key)
    registry = get_registry()
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        batch = connection.execute(
            text(
                """
                SELECT batch_id, grouping_status, original_filename, original_object_key
                FROM auditcore.p2_upload_batches
                WHERE tenant_id=:tenant_id AND batch_id=:batch_id
                """
            ),
            {"tenant_id": work.tenant_id, "batch_id": batch_id},
        ).mappings().one()
        if batch["grouping_status"] not in {"GROUPING", "PENDING"}:
            return
        pages = connection.execute(
            text(
                """
                SELECT queue_id, page_number, classified_document_type, business_stage,
                       queue_status, page_object_key, type_overridden_by_actor_id
                FROM auditcore.p2_document_queue
                WHERE tenant_id=:tenant_id AND batch_id=:batch_id
                  AND unit_kind='PAGE' AND queue_status <> 'MERGED'
                ORDER BY page_number
                """
            ),
            {"tenant_id": work.tenant_id, "batch_id": batch_id},
        ).mappings().all()

    by_number = {int(page["page_number"]): dict(page) for page in pages}
    read_once = read_once_di_types(registry)
    plan = plan_documents(
        [
            PageFact(
                page_number=int(page["page_number"]),
                # A page of an always-merged type is only classified (uc03_p2_read_skip):
                # DI does not read it, so the reconcile may already have settled it as
                # supporting. It is still part of its document.
                di_type=(
                    page["classified_document_type"]
                    if page["queue_status"] not in {"SUPPORTING", "FAILED", "DEAD_LETTER", "CANCELLED"}
                    or (page["queue_status"] == "SUPPORTING" and page["classified_document_type"] in read_once
                        and page["type_overridden_by_actor_id"] is None)
                    else None
                ),
                status=str(page["queue_status"]),
                stage=page["business_stage"],
            )
            for page in pages
        ],
        registry,
    )
    # Multi-page documents, and single pages of an always-merged type (only
    # classified at page level), get one upload each: one extraction.
    grouped = [document for document in plan if needs_document_upload(document, read_once)]

    storage = get_p2_document_storage()
    merged_keys: dict[tuple[int, ...], tuple[str, str]] = {}
    for document in grouped:
        payload = merge_pdf_pages(
            [storage.get_object(str(by_number[n]["page_object_key"])) for n in document.page_numbers]
        )
        digest = hashlib.sha256(payload).hexdigest()
        label = "-".join(f"{n:04d}" for n in document.page_numbers)
        folder = root_of(str(batch["original_object_key"])) or (
            f"p2-documents/{work.tenant_id}/{work.journey_id}/{batch_id}"
        )
        key = f"{folder}/groups/{label}-{digest[:12]}.pdf"
        storage.put_object(key, payload, content_type="application/pdf")
        merged_keys[document.page_numbers] = (key, digest)

    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        _owned(connection, work)
        # Grouping may have been failed on the clock while the pages were
        # being merged (fail_unsettled_pages): then nothing is written.
        still_grouping = connection.execute(
            text(
                """
                SELECT 1 FROM auditcore.p2_upload_batches
                WHERE tenant_id=:tenant_id AND batch_id=:batch_id AND grouping_status IN ('GROUPING','PENDING')
                FOR UPDATE
                """
            ),
            {"tenant_id": work.tenant_id, "batch_id": batch_id},
        ).scalar_one_or_none()
        if still_grouping is None:
            logger.info("p2_grouping_already_settled", **_work_fields(work))
            return
        summary = []
        for document in grouped:
            key, digest = merged_keys[document.page_numbers]
            first = by_number[document.page_numbers[0]]
            template = registry.document(document.template_key)
            client_upload_id = f"p2g-{batch_id}-{'-'.join(map(str, document.page_numbers))}-{digest[:12]}"
            group_id = connection.execute(
                text(
                    """
                    INSERT INTO auditcore.p2_document_queue (
                        tenant_id, batch_id, journey_id, page_number, page_numbers,
                        page_sha256, page_object_key, client_upload_id, queue_status,
                        unit_kind, group_source, candidate_override, classified_document_type,
                        template_key, business_stage, correlation_id
                    ) VALUES (
                        :tenant_id, :batch_id, :journey_id, :first_page, :page_numbers,
                        :digest, :object_key, :client_upload_id, 'QUEUED',
                        'GROUP', 'SYSTEM', CAST(:candidates AS jsonb), :di_type,
                        :template_key, :stage, :correlation_id
                    )
                    ON CONFLICT (tenant_id, batch_id, page_numbers)
                      WHERE unit_kind='GROUP' AND queue_status NOT IN ('CANCELLED','MERGED')
                    DO NOTHING
                    RETURNING queue_id
                    """
                ),
                {
                    "tenant_id": work.tenant_id,
                    "batch_id": batch_id,
                    "journey_id": work.journey_id,
                    "first_page": document.page_numbers[0],
                    "page_numbers": list(document.page_numbers),
                    "digest": digest,
                    "object_key": key,
                    "client_upload_id": client_upload_id,
                    "candidates": json.dumps([document.di_type] if document.di_type else []),
                    "di_type": document.di_type,
                    "template_key": template.key,
                    "stage": first["business_stage"],
                    "correlation_id": work.correlation_id,
                },
            ).scalar_one_or_none()
            if group_id is None:
                group_id = connection.execute(
                    text(
                        """
                        SELECT queue_id FROM auditcore.p2_document_queue
                        WHERE tenant_id=:tenant_id AND batch_id=:batch_id AND unit_kind='GROUP'
                          AND page_numbers=:page_numbers AND queue_status NOT IN ('CANCELLED','MERGED')
                        """
                    ),
                    {"tenant_id": work.tenant_id, "batch_id": batch_id, "page_numbers": list(document.page_numbers)},
                ).scalar_one()
            pages_label = ", ".join(str(n) for n in document.page_numbers)
            connection.execute(
                text(
                    """
                    UPDATE auditcore.p2_document_queue
                    SET queue_status='MERGED', merged_into_queue_id=:group_id,
                        status_reason=:reason, updated_at_utc=now()
                    WHERE tenant_id=:tenant_id AND batch_id=:batch_id AND unit_kind='PAGE'
                      AND page_number = ANY(:page_numbers)
                      AND queue_status NOT IN ('MERGED','FAILED','DEAD_LETTER','CANCELLED')
                    """
                ),
                {
                    "tenant_id": work.tenant_id,
                    "batch_id": batch_id,
                    "group_id": group_id,
                    "page_numbers": list(document.page_numbers),
                    "reason": f"Combined into {template.display_name} (pages {pages_label}).",
                },
            )
            _enqueue(
                connection,
                tenant_id=work.tenant_id,
                journey_id=work.journey_id,
                work_type="DOCUMENT_INGEST",
                work_key=str(group_id),
                payload={**work.payload, "queueId": str(group_id), "batchId": str(batch_id)},
                correlation_id=work.correlation_id,
            )
            summary.append({"template": template.key, "pages": list(document.page_numbers)})
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_upload_batches
                SET grouping_status='GROUPED', grouped_at_utc=now(), updated_at_utc=now()
                WHERE tenant_id=:tenant_id AND batch_id=:batch_id
                """
            ),
            {"tenant_id": work.tenant_id, "batch_id": batch_id},
        )
        _refresh_batch_status(connection, work.tenant_id, batch_id)
        record_activity(
            connection,
            tenant_id=work.tenant_id,
            journey_id=work.journey_id,
            event_type="DOCUMENTS_GROUPED",
            subject_type="UPLOAD_BATCH",
            subject_id=str(batch_id),
            details={
                "pageCount": len(pages),
                "documentCount": len(plan),
                "grouped": summary,
            },
            correlation_id=work.correlation_id,
        )


def _reconcile_page(
    connection,
    *,
    work: WorkItem,
    page: dict[str, Any],
    di_item: dict[str, Any] | None,
    now: datetime,
    facts_copy: str | None = None,
) -> PageOutcome:
    queue_id = UUID(str(page["queue_id"]))
    di_document_id = UUID(str(page["di_document_id"]))
    extracted_count = int(
        connection.execute(
            text(
                """
                SELECT COUNT(*)
                FROM auditcore.journey_document_extracted_fields
                WHERE tenant_id=:tenant_id AND journey_id=:journey_id
                  AND di_document_id=:document_id
                """
            ),
            {
                "tenant_id": work.tenant_id,
                "journey_id": work.journey_id,
                "document_id": di_document_id,
            },
        ).scalar_one()
        or 0
    )
    local = connection.execute(
        text(
            """
            SELECT classified_document_type_key, stage_code
            FROM auditcore.document_capture_v2_documents
            WHERE tenant_id=:tenant_id AND journey_id=:journey_id
              AND di_document_id=:document_id
            """
        ),
        {
            "tenant_id": work.tenant_id,
            "journey_id": work.journey_id,
            "document_id": di_document_id,
        },
    ).mappings().one_or_none()

    processed_seen_at = page["di_processed_seen_at_utc"]
    if (
        processed_seen_at is None
        and di_item is not None
        and di_item.get("processingStatus") == "PROCESSED"
    ):
        processed_seen_at = now
    outcome = classify_page_outcome(
        di_item=di_item,
        extracted_count=extracted_count,
        submitted_at=page["di_submitted_at_utc"] or page["created_at_utc"],
        facts_copy=facts_copy,
        now=now,
    )

    if outcome.status == "READY" and not _apply_replacement_lineage(
        connection,
        tenant_id=work.tenant_id,
        journey_id=work.journey_id,
        batch_id=UUID(str(page["batch_id"])),
        new_document_id=di_document_id,
    ):
        # Facts exist but the replacement's evidence row has not been
        # activated yet; keep syncing rather than half-applying lineage.
        outcome = PageOutcome("SYNCING_TO_AUDIT_CORE", None)

    document_type = (
        (local["classified_document_type_key"] if local else None)
        or (di_item or {}).get("classifiedDocumentTypeKey")
    )
    template_key = (
        get_registry().template_for_di_type(
            document_type, stage=(local["stage_code"] if local else None)
        ).key
        if outcome.status not in {"FAILED", "CANCELLED"}
        else None
    )
    connection.execute(
        text(
            """
            UPDATE auditcore.p2_document_queue
            SET queue_status=:status,
                status_reason=:reason,
                classified_document_type=COALESCE(:document_type, classified_document_type),
                template_key=CASE WHEN type_overridden_by_actor_id IS NULL
                                  THEN COALESCE(:template_key, template_key) ELSE template_key END,
                business_stage=COALESCE(:business_stage, business_stage),
                extracted_field_count=:field_count,
                di_state=:di_state,
                di_processing_status=:di_processing_status,
                di_processed_seen_at_utc=:processed_seen_at,
                last_error=COALESCE(:failure_code, last_error),
                attempt_count=COALESCE(:attempts, attempt_count),
                updated_at_utc=now()
            WHERE tenant_id=:tenant_id AND queue_id=:queue_id
              -- grouping may merge the page while this reconcile runs: a
              -- merged page is final and never gets a stale DI state back;
              -- nor does a page the 30-minute clock failed meanwhile
              AND queue_status NOT IN ('MERGED','FAILED','DEAD_LETTER','CANCELLED')
              AND (
                queue_status IS DISTINCT FROM :status
                OR status_reason IS DISTINCT FROM :reason
                OR classified_document_type IS DISTINCT FROM COALESCE(:document_type, classified_document_type)
                OR template_key IS DISTINCT FROM COALESCE(:template_key, template_key)
                OR business_stage IS DISTINCT FROM COALESCE(:business_stage, business_stage)
                OR extracted_field_count IS DISTINCT FROM :field_count
                OR di_state IS DISTINCT FROM :di_state
                OR di_processing_status IS DISTINCT FROM :di_processing_status
                OR di_processed_seen_at_utc IS DISTINCT FROM :processed_seen_at
              )
            """
        ),
        {
            "tenant_id": work.tenant_id,
            "queue_id": queue_id,
            "status": outcome.status,
            "reason": outcome.reason,
            "document_type": document_type,
            "template_key": template_key,
            "business_stage": local["stage_code"] if local else None,
            "field_count": extracted_count,
            "di_state": (di_item or {}).get("state"),
            "di_processing_status": (di_item or {}).get("processingStatus"),
            "processed_seen_at": processed_seen_at,
            "failure_code": (
                (outcome.last_error or (di_item or {}).get("failureCode")) if outcome.status == "FAILED" else None
            ),
            # How many attempts DI made, for the failure report (2026-10-21).
            "attempts": outcome.attempts if outcome.status == "FAILED" else None,
        },
    )

    if outcome.reason == UNRECOGNISED_REASON:
        from audit_core.uc03_p2_vehicle_photos import add_unrecognised_page

        add_unrecognised_page(connection, tenant_id=work.tenant_id, queue_id=queue_id)
    if outcome.status in _PAGE_SETTLED_STATES and page["queue_status"] != outcome.status:
        _refresh_batch_status(connection, work.tenant_id, UUID(str(page["batch_id"])))
        record_activity(
            connection,
            tenant_id=work.tenant_id,
            journey_id=work.journey_id,
            event_type="DOCUMENT_READY" if outcome.status == "READY" else "DOCUMENT_SETTLED",
            subject_type="DOCUMENT_PAGE",
            subject_id=str(queue_id),
            details={
                "diDocumentId": str(di_document_id),
                "documentType": document_type,
                "fieldCount": extracted_count,
                "status": outcome.status,
                "reason": outcome.reason,
            },
            correlation_id=work.correlation_id,
        )
    return outcome


def _page_reread(engine: Engine, work: WorkItem) -> None:
    """Ask Document Intelligence to read one page again (decision
    2026-10-01): the PC's "Read again" or the journey Re-sync (the nightly
    sweep no longer asks, 2026-10-22). DI never re-uploads or re-classifies; it queues one more reading
    of the document it holds, or says the page is already read, still in
    hand, or not classified. The page's own state follows that answer and
    the journey reconcile picks the result up."""
    queue_id = UUID(work.work_key)
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        row = connection.execute(
            text(
                """
                SELECT queue_status, di_document_id FROM auditcore.p2_document_queue
                WHERE tenant_id=:tenant_id AND queue_id=:queue_id
                """
            ),
            {"tenant_id": work.tenant_id, "queue_id": queue_id},
        ).mappings().one_or_none()
    # A failed page is queued again by the request itself (request_page_reread);
    # one still FAILED here was failed again meanwhile (the 30-minute clock).
    if (row is None or row["queue_status"] in ("MERGED", "CANCELLED", "READY", "FAILED", "DEAD_LETTER")
            or row["di_document_id"] is None):
        logger.info("p2_page_reread_skipped", queue_id=str(queue_id),
                    queue_status=row["queue_status"] if row else None, **_work_fields(work))
        return
    context_ref, token, _, _ = _di_context_and_requirements(engine, work)
    outcome = get_di_capture_v2_client().reprocess_document(
        token=token, tenant_id=work.tenant_id, external_context_ref=context_ref,
        document_id=str(row["di_document_id"]),
    )
    result = str(outcome.get("outcome") or "")
    status = {
        "queued": "EXTRACTING",
        "in_progress": "EXTRACTING",
        "already_processed": "SYNCING_TO_AUDIT_CORE",
        "not_classified": "CLASSIFYING",
    }.get(result)
    logger.info(
        "p2_page_reread",
        queue_id=str(queue_id),
        di_document_id=str(row["di_document_id"]),
        di_outcome=result,
        processing_job_id=outcome.get("processingJobId"),
        new_status=status,
        **_work_fields(work),
    )
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        _owned(connection, work)
        if status is not None:
            connection.execute(
                text(
                    """
                    UPDATE auditcore.p2_document_queue
                    SET queue_status=:status, status_reason=NULL, last_error=NULL,
                        di_submitted_at_utc=now(), updated_at_utc=now()
                    WHERE tenant_id=:tenant_id AND queue_id=:queue_id
                      AND queue_status NOT IN ('MERGED', 'CANCELLED', 'READY', 'FAILED', 'DEAD_LETTER')
                    """
                ),
                {"tenant_id": work.tenant_id, "queue_id": queue_id, "status": status},
            )
        record_activity(
            connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
            event_type="PAGE_REREAD", subject_type="DOCUMENT_PAGE", subject_id=str(queue_id),
            details={"diOutcome": result, "processingJobId": outcome.get("processingJobId"),
                     "status": status},
            correlation_id=work.correlation_id,
        )
        _enqueue_journey_reconcile(connection, work=work, delay_seconds=5)


def withdraw_at_di(
    connection, *, tenant_id: str, journey_id: UUID, queue_id: Any, di_document_id: Any, why: str,
) -> None:
    """Queue the deletion of a page's Document Intelligence document: the
    page was failed on the 30-minute clock, uploaded again (superseded), or
    DI stored it after Audit Core had already given it up (review of #469,
    2026-10-21). DI stops working on it and nothing is read twice -- the
    same deletion _recover_page makes before it sends a page again (F1).
    A later Retry finds no DI document and sends the page afresh."""
    if di_document_id is None:
        return
    enqueue_work(
        connection, tenant_id=tenant_id, journey_id=journey_id, work_type=WITHDRAW_WORK_TYPE,
        work_key=str(di_document_id),
        payload={"queueId": str(queue_id), "diDocumentId": str(di_document_id), "why": why},
        correlation_id=None,
    )


def _withdraw_di_document(engine: Engine, work: WorkItem) -> None:
    """Delete one given-up page's document at DI (withdraw_at_di). DI answers
    the same whether or not it still holds the document."""
    context_ref, token, _, _ = _di_context_and_requirements(engine, work)
    get_di_capture_v2_client().delete_document(
        token=token, tenant_id=work.tenant_id, external_context_ref=context_ref,
        document_id=str(work.payload["diDocumentId"]),
    )
    logger.info("p2_di_document_withdrawn", di_document_id=str(work.payload["diDocumentId"]),
                queue_id=str(work.payload.get("queueId")), why=work.payload.get("why"), **_work_fields(work))


def _legacy_document_reconcile(engine: Engine, work: WorkItem) -> None:
    """Items queued before 0121 reconcile through the Journey-level path."""
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        _enqueue_journey_reconcile(connection, work=work, delay_seconds=0)


def _apply_replacement_lineage(
    connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    batch_id: UUID,
    new_document_id: UUID,
) -> bool:
    """Supersede the replaced document once the replacement is live.

    Returns False while the replacement has no ACTIVE evidence yet (the
    caller keeps the page syncing); True once lineage is applied or when the
    batch is not a replacement at all."""
    replacement = connection.execute(
        text(
            """
            SELECT replaces_document_id, replaces_evidence_id,
                   replacement_applied_at_utc
            FROM auditcore.p2_upload_batches
            WHERE tenant_id=:tenant_id AND batch_id=:batch_id
            FOR UPDATE
            """
        ),
        {"tenant_id": tenant_id, "batch_id": batch_id},
    ).mappings().one()
    old_document_id = replacement["replaces_document_id"]
    old_evidence_id = replacement["replaces_evidence_id"]
    if old_document_id is None or old_evidence_id is None:
        return True
    if replacement["replacement_applied_at_utc"] is not None:
        return True

    new_evidence = connection.execute(
        text(
            """
            SELECT evidence_id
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
            "document_id": new_document_id,
        },
    ).scalar_one_or_none()
    if new_evidence is None:
        return False

    connection.execute(
        text(
            """
            UPDATE auditcore.evidence
            SET supersedes_evidence_id=:old_evidence_id
            WHERE tenant_id=:tenant_id AND evidence_id=:new_evidence_id
            """
        ),
        {
            "tenant_id": tenant_id,
            "new_evidence_id": new_evidence,
            "old_evidence_id": old_evidence_id,
        },
    )
    connection.execute(
        text(
            """
            UPDATE auditcore.evidence
            SET association_status='SUPERSEDED',
                void_reason='REPLACED_BY_P2_REUPLOAD',
                voided_at_utc=now()
            WHERE tenant_id=:tenant_id
              AND evidence_id=:old_evidence_id
              AND association_status='ACTIVE'
            """
        ),
        {"tenant_id": tenant_id, "old_evidence_id": old_evidence_id},
    )
    old_stage = connection.execute(
        text(
            """
            UPDATE auditcore.document_capture_v2_documents
            SET capture_status='SUPERSEDED', updated_at_utc=now()
            WHERE tenant_id=:tenant_id
              AND journey_id=:journey_id
              AND di_document_id=:old_document_id
            RETURNING stage_code
            """
        ),
        {
            "tenant_id": tenant_id,
            "journey_id": journey_id,
            "old_document_id": old_document_id,
        },
    ).scalar_one_or_none()
    # The superseded document's facts must stop feeding canonical Journey
    # state: re-materialize the stage it belonged to from ACTIVE evidence.
    _rematerialize_stage(connection, tenant_id=tenant_id, journey_id=journey_id, stage_code=old_stage)
    connection.execute(
        text(
            """
            UPDATE auditcore.p2_upload_batches
            SET replacement_applied_at_utc=now(), updated_at_utc=now()
            WHERE tenant_id=:tenant_id AND batch_id=:batch_id
            """
        ),
        {"tenant_id": tenant_id, "batch_id": batch_id},
    )
    record_activity(
        connection,
        tenant_id=tenant_id,
        journey_id=journey_id,
        event_type="DOCUMENT_REPLACED",
        subject_type="DOCUMENT",
        subject_id=str(new_document_id),
        details={
            "replacesDocumentId": str(old_document_id),
            "newEvidenceId": str(new_evidence),
            "oldEvidenceId": str(old_evidence_id),
        },
    )
    return True


def _rematerialize_stage(connection, *, tenant_id: str, journey_id: UUID, stage_code: str | None) -> None:
    from audit_core.uc03_delivery_post_extraction_materialization import (
        materialize_booking_documents_from_durable_store,
        materialize_delivery_documents_from_durable_store,
    )

    if str(stage_code or "BOOKING").upper() == "DELIVERY":
        materialize_delivery_documents_from_durable_store(
            connection, tenant_id=tenant_id, journey_id=journey_id,
        )
    else:
        materialize_booking_documents_from_durable_store(
            connection, tenant_id=tenant_id, journey_id=journey_id,
        )


def _refresh_batch_status(connection, tenant_id: str, batch_id: UUID) -> None:
    # A page the day-end sweep cleared still counts as a failed page of the
    # file until it is resubmitted (swept_pending_sql), so the file does not
    # turn COMPLETED -- and its "Document to resubmit" task stays open.
    counts = connection.execute(
        text(
            f"""
            SELECT COUNT(*) FILTER (WHERE queue_status NOT IN ('CANCELLED','MERGED') OR swept) AS total,
                   COUNT(*) FILTER (WHERE queue_status IN ('READY','SUPPORTING','NEEDS_REVIEW')) AS usable,
                   COUNT(*) FILTER (WHERE queue_status IN ('FAILED','DEAD_LETTER') OR swept) AS failed
            FROM (
              SELECT q.queue_status, {swept_pending_sql("q")} AS swept
              FROM auditcore.p2_document_queue q
              WHERE q.tenant_id=:tenant_id AND q.batch_id=:batch_id
            ) pages
            """
        ),
        {"tenant_id": tenant_id, "batch_id": batch_id},
    ).mappings().one()
    total, usable, failed = int(counts["total"]), int(counts["usable"]), int(counts["failed"])
    if total > 0 and usable == total:
        status = "COMPLETED"
    elif failed > 0 and usable + failed == total:
        status = "PARTIAL_FAILURE" if usable else "FAILED"
    elif total == 0:
        status = "CANCELLED"
    else:
        status = "PROCESSING"
    connection.execute(
        text(
            """
            UPDATE auditcore.p2_upload_batches
            SET batch_status=:status, updated_at_utc=now()
            WHERE tenant_id=:tenant_id AND batch_id=:batch_id
            """
        ),
        {"tenant_id": tenant_id, "batch_id": batch_id, "status": status},
    )


def _sync_rule_tasks(connection, *, tenant_id: str, journey_id: UUID, started_at: datetime | None = None) -> None:
    """Every task the document rules raise or close by themselves. One log
    line per rule that changed something, so a task's origin can be traced
    from the journey's log without opening the database."""
    outcomes = {
        "field_review": sync_field_review_tasks(
            connection, tenant_id=tenant_id, journey_id=journey_id, evaluation_started_at=started_at),
        "booking_date": sync_booking_date_task(
            connection, tenant_id=tenant_id, journey_id=journey_id, evaluation_started_at=started_at),
        "document_missing": sync_document_missing_tasks(
            connection, tenant_id=tenant_id, journey_id=journey_id, evaluation_started_at=started_at),
        "name_consistency": sync_name_consistency_tasks(
            connection, tenant_id=tenant_id, journey_id=journey_id, evaluation_started_at=started_at),
        "processing_failure": sync_processing_failure_tasks(
            connection, tenant_id=tenant_id, journey_id=journey_id, evaluation_started_at=started_at),
        "large_upload": sync_large_upload_tasks(
            connection, tenant_id=tenant_id, journey_id=journey_id, evaluation_started_at=started_at),
        "unclassified_page": sync_unclassified_page_tasks(
            connection, tenant_id=tenant_id, journey_id=journey_id, evaluation_started_at=started_at),
        # After the file tasks above: the booking form is asked for only when
        # nothing else asks the PC for a file (2026-11-02).
        "booking_form_missing": sync_booking_form_missing_task(
            connection, tenant_id=tenant_id, journey_id=journey_id, evaluation_started_at=started_at),
        "vehicle_photo": sync_vehicle_photo_task(
            connection, tenant_id=tenant_id, journey_id=journey_id, evaluation_started_at=started_at),
        "delivery_review": sync_delivery_review_task(
            connection, tenant_id=tenant_id, journey_id=journey_id, evaluation_started_at=started_at),
        "insurance_source": sync_insurance_source_task(
            connection, tenant_id=tenant_id, journey_id=journey_id, evaluation_started_at=started_at),
        # After the insurance rule: the stored Deal Type, Customer Type and insurance decision (2026-11-11).
        "classification": sync_classification(
            connection, tenant_id=tenant_id, journey_id=journey_id, evaluation_started_at=started_at),
    }
    for rule, counts in outcomes.items():
        # The single-task rules answer with what happened to their one task.
        as_counts = {counts: 1} if isinstance(counts, str) else (counts or {})
        changed = {k: v for k, v in as_counts.items() if k != "UNCHANGED" and v}
        if changed:
            logger.info("p2_rule_tasks", tenant_id=tenant_id, journey_id=str(journey_id), rule=rule, **changed)


def _materialize_journey(connection, *, tenant_id: str, journey_id: UUID) -> None:
    """Booking values, then the Booking and Delivery documents' canonical tables
    (insurance, registration, finance, invoices, receipts), each idempotent.
    A failure here is logged and does not stop the recompute; a deadlock fails
    the item so it is retried (uc03_db_transient)."""
    from audit_core.uc03_db_transient import raise_if_worker_transient
    from audit_core.uc03_delivery_post_extraction_materialization import (
        materialize_booking_documents_from_durable_store,
        materialize_delivery_documents_from_durable_store,
    )
    from audit_core.uc03_post_extraction_materialization import (
        materialize_machine_booking_values,
    )

    for step in (materialize_machine_booking_values, materialize_booking_documents_from_durable_store,
                 materialize_delivery_documents_from_durable_store):
        try:
            with connection.begin_nested():
                step(connection, tenant_id=tenant_id, journey_id=journey_id)
        except Exception as exc:
            raise_if_worker_transient(exc)
            logger.warning("p2_materialize_failed", step=step.__name__, tenant_id=tenant_id,
                           journey_id=str(journey_id), exc_info=True)


def _apply_file_identity(connection, *, tenant_id: str, journey_id: UUID) -> None:
    """A failure here is logged and does not stop the recompute (the booking
    is then rebuilt as it stands); a deadlock fails the item so it is retried."""
    from audit_core.uc03_db_transient import raise_if_worker_transient
    from audit_core.uc03_p2_file_identity import apply_file_identity

    try:
        with connection.begin_nested():
            apply_file_identity(connection, tenant_id=tenant_id, journey_id=journey_id)
    except Exception as exc:
        raise_if_worker_transient(exc)
        logger.warning("p2_file_identity_failed", tenant_id=tenant_id, journey_id=str(journey_id), exc_info=True)


def _bring_back_earlier_copies(connection, *, tenant_id: str, journey_id: UUID) -> None:
    """As _apply_file_identity: a failure is logged and the recompute goes on;
    a deadlock fails the item so it is retried."""
    from audit_core.uc03_db_transient import raise_if_worker_transient
    from audit_core.uc03_p2_earlier_copy import bring_back_earlier_copies

    try:
        with connection.begin_nested():
            bring_back_earlier_copies(connection, tenant_id=tenant_id, journey_id=journey_id)
    except Exception as exc:
        raise_if_worker_transient(exc)
        logger.warning("p2_earlier_copy_back_failed", tenant_id=tenant_id, journey_id=str(journey_id), exc_info=True)


def _set_aside_receipts_not_from_the_dealership(connection, *, tenant_id: str, journey_id: UUID) -> None:
    """As _apply_file_identity: a failure is logged and the recompute goes on;
    a deadlock fails the item so it is retried."""
    from audit_core.uc03_db_transient import raise_if_worker_transient
    from audit_core.uc03_receipt_issuer import (
        set_aside_receipts_not_from_the_dealership,
    )

    try:
        with connection.begin_nested():
            aside = set_aside_receipts_not_from_the_dealership(connection, tenant_id=tenant_id, journey_id=journey_id)
        if aside:
            logger.info("p2_receipts_not_from_the_dealership", tenant_id=tenant_id, journey_id=str(journey_id),
                        receipts=[item["name"] for item in aside])
    except Exception as exc:
        raise_if_worker_transient(exc)
        logger.warning("p2_receipt_issuer_failed", tenant_id=tenant_id, journey_id=str(journey_id), exc_info=True)


def _set_aside_quotations(connection, *, tenant_id: str, journey_id: UUID) -> None:
    """As _apply_file_identity: a failure is logged and the recompute goes on;
    a deadlock fails the item so it is retried."""
    from audit_core.uc03_db_transient import raise_if_worker_transient
    from audit_core.uc03_quotation import set_aside_quotations

    try:
        with connection.begin_nested():
            aside = set_aside_quotations(connection, tenant_id=tenant_id, journey_id=journey_id)
        if aside:
            logger.info("p2_quotations_set_aside", tenant_id=tenant_id, journey_id=str(journey_id),
                        quotations=[item["name"] for item in aside])
    except Exception as exc:
        raise_if_worker_transient(exc)
        logger.warning("p2_quotation_set_aside_failed", tenant_id=tenant_id, journey_id=str(journey_id), exc_info=True)


def _count_delivery_receipt_as_gate_pass(connection, *, tenant_id: str, journey_id: UUID) -> None:
    """As _apply_file_identity: a failure is logged and the recompute goes on;
    a deadlock fails the item so it is retried."""
    from audit_core.uc03_db_transient import raise_if_worker_transient
    from audit_core.uc03_delivery_receipt_gate_pass import (
        count_delivery_receipt_as_gate_pass,
    )

    try:
        with connection.begin_nested():
            typed = count_delivery_receipt_as_gate_pass(connection, tenant_id=tenant_id, journey_id=journey_id)
        if typed:
            logger.info("p2_delivery_receipt_is_the_gate_pass", tenant_id=tenant_id, journey_id=str(journey_id),
                        documents=typed)
    except Exception as exc:
        raise_if_worker_transient(exc)
        logger.warning("p2_delivery_receipt_gate_pass_failed", tenant_id=tenant_id, journey_id=str(journey_id),
                       exc_info=True)


def settle_journey(connection, *, tenant_id: str, journey_id: UUID,
                   started_at: datetime | None = None) -> dict[str, Any]:
    """Recompute the stage from the documents, raise / close the rule tasks
    that follow from it, and recompute once more (closing tasks can pass
    the last Delivery gate). Returns the settled result with every
    transition seen on the way."""
    # The Journey's canonical data from every document on file, once per
    # recompute (2026-10-29, rule storm): the per-page copy step copies the
    # page's facts only (facts_only), so a 20-page upload no longer rebuilds
    # the whole Journey 20 times, and a PC's correction reaches the Deal on the
    # recompute it requests. Identity, duplicate, SKU and payment checks run in
    # the NATIVE control units this recompute requests.
    # Everything below follows from the facts on file: the review tasks it
    # closes ask for no recompute of their own (2026-10-31, worker churn).
    mark_derived_writes(connection)
    # Whose each uploaded file is (2026-10-31): another customer's file dropped
    # into this booking leaves it before anything is rebuilt from the
    # documents, and the customer's own copies it had superseded come back
    # (uc03_p2_file_identity; acts only with P2_FILE_IDENTITY_ENFORCE on).
    _apply_file_identity(connection, tenant_id=tenant_id, journey_id=journey_id)
    # A copy whose replacement never became a document (its pages merged into
    # a document never read) is the booking's again (2026-11-01,
    # uc03_p2_earlier_copy), before the booking is rebuilt from its documents.
    _bring_back_earlier_copies(connection, tenant_id=tenant_id, journey_id=journey_id)
    # Only the dealership's own receipt is a payment (2026-11-11): an insurer's
    # premium receipt, or another dealership's, leaves the booking's payments
    # before they are rebuilt and stays on file as a supporting document.
    _set_aside_receipts_not_from_the_dealership(connection, tenant_id=tenant_id, journey_id=journey_id)
    # A quotation is not the cost sheet or the NDC (2026-11-25): filed as the
    # cost sheet, it leaves the booking before the Deal, the insurance and the
    # charged items are rebuilt, and stays on file as a supporting document.
    _set_aside_quotations(connection, tenant_id=tenant_id, journey_id=journey_id)
    # A Vehicle Delivery Receipt carrying the delivery date is the gate pass
    # (2026-11-12): typed so before the delivery is built from it.
    _count_delivery_receipt_as_gate_pass(connection, tenant_id=tenant_id, journey_id=journey_id)
    _materialize_journey(connection, tenant_id=tenant_id, journey_id=journey_id)
    # A Journey actual held by a document that no longer gives it (voided, superseded, or its
    # figure withdrawn) passes to the strongest source still on file (2026-11-23).
    from audit_core.uc03_deal_source_history import reconcile_commercial_actuals

    try:
        with connection.begin_nested():
            reconciled = reconcile_commercial_actuals(connection, tenant_id=tenant_id, journey_id=journey_id)
        if reconciled:
            logger.info("p2_commercial_actuals_reconciled", tenant_id=tenant_id, journey_id=str(journey_id),
                        lines=reconciled)
    except Exception as exc:
        from audit_core.uc03_db_transient import raise_if_worker_transient

        raise_if_worker_transient(exc)
        logger.warning("p2_commercial_actuals_reconcile_failed", tenant_id=tenant_id, journey_id=str(journey_id),
                       exc_info=True)
    # The booking date follows the receipts still on file: a receipt deleted,
    # re-read or replaced since the last pass no longer sets it (2026-10-20).
    from audit_core.uc03_booking_confirmation_rules import (
        evaluate_minimum_booking_payment,
    )

    try:
        with connection.begin_nested():
            evaluate_minimum_booking_payment(connection, tenant_id=tenant_id, journey_id=journey_id,
                                             correlation_id="")
    except Exception:
        logger.warning("p2_booking_date_refresh_failed", tenant_id=tenant_id, journey_id=str(journey_id),
                       exc_info=True)
    # The engine records STAGE_CHANGED only when the stage actually moves.
    named = sync_customer_name(connection, tenant_id=tenant_id, journey_id=journey_id)
    if named in ("VERIFIED", "CLEARED"):
        logger.info("p2_customer_named", tenant_id=tenant_id, journey_id=str(journey_id), how=named)
    # The entered name of a booking another customer's file was dropped into
    # follows the booking's own customer once that file is out (2026-11-01).
    entered = follow_entered_name(connection, tenant_id=tenant_id, journey_id=journey_id)
    if entered is not None:
        logger.info("p2_entered_name_follows_customer", tenant_id=tenant_id, journey_id=str(journey_id), name=entered)
    first = recompute_journey_stage(connection, tenant_id=tenant_id, journey_id=journey_id)
    _sync_rule_tasks(connection, tenant_id=tenant_id, journey_id=journey_id, started_at=started_at)
    settled = recompute_journey_stage(connection, tenant_id=tenant_id, journey_id=journey_id, complete_delivery=True)
    if "DELIVERY_COMPLETED" in settled.get("transitions", ()):
        sync_delivery_review_task(connection, tenant_id=tenant_id, journey_id=journey_id,
                                  evaluation_started_at=started_at)
    # The 7th-day event: the Delivery must be complete within the window of
    # the date printed on the earliest invoice, cover note or gate pass.
    from audit_core.uc03_p2_audit_rules import schedule_delivery_completion_check

    schedule_delivery_completion_check(connection, tenant_id=tenant_id, journey_id=journey_id)
    transitions = list(dict.fromkeys([*first.get("transitions", ()), *settled.get("transitions", ())]))
    return {**settled, "transitions": transitions}


# A page still in flight this long after its last change is reconciled by
# the nightly sweep (a status read, never a new attempt: 2026-10-20).
_NIGHTLY_SWEEP_AFTER_SECONDS = int(os.environ.get("P2_NIGHTLY_SWEEP_AFTER_SECONDS", str(24 * 60 * 60)))


def queue_nightly_upload_sweep(connection, *, tenant_id: str, now: datetime | None = None) -> dict[str, int]:
    """The night's copy safety net: reconcile any page still in flight after
    a day, and put a page DI has read but Audit Core holds no values for back
    in line for one copy of what DI already holds. Safe to call more than
    once.

    Product owner, 2026-10-22: nothing is read again at night. This sweep
    therefore no longer looks up pages our setup refused (DI re-read those
    once at night; it does not any more) and no longer asks DI to read a
    classified page again (PAGE_REREAD). A failed page is the PC's to
    resubmit; the day-end sweep (sweep_failed_pages) clears it from the
    Journey. What is left here only copies or polls what DI already read:
    it never asks DI or the AI to read a document again."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(seconds=_NIGHTLY_SWEEP_AFTER_SECONDS)
    journeys: set[UUID] = set()
    stuck = connection.execute(
        text(
            """
            SELECT DISTINCT journey_id
            FROM auditcore.p2_document_queue
            WHERE tenant_id=:t AND queue_status = ANY(:states) AND updated_at_utc < :cutoff
            """
        ),
        {"t": tenant_id, "states": list(_PAGE_ACTIVE_STATES), "cutoff": cutoff},
    ).scalars().all()
    # The copy safety net (2026-09-30): a page DI has read but Audit Core
    # holds no values for is put back in line for one copy (a read of what
    # DI already holds, not a re-upload): a page the old timer-based path
    # marked "nothing read" without the worker ever copying DI's result, or
    # a page once READY whose values are gone. A page the worker itself
    # read as empty carries _NOTHING_READ_REASON and is left alone.
    recopy = connection.execute(
        text(
            """
            UPDATE auditcore.p2_document_queue AS q
            SET queue_status='SYNCING_TO_AUDIT_CORE', status_reason=NULL, updated_at_utc=now()
            WHERE q.tenant_id=:t AND q.di_document_id IS NOT NULL
              AND q.updated_at_utc < :cutoff
              AND (
                (q.queue_status='NEEDS_REVIEW' AND q.status_reason IS DISTINCT FROM :reason)
                OR (q.queue_status='READY' AND NOT EXISTS (
                    SELECT 1 FROM auditcore.journey_document_extracted_fields AS f
                    WHERE f.tenant_id=q.tenant_id AND f.journey_id=q.journey_id
                      AND f.di_document_id=q.di_document_id
                ))
              )
            RETURNING q.journey_id
            """
        ),
        {"t": tenant_id, "cutoff": cutoff, "reason": _NOTHING_READ_REASON},
    ).scalars().all()
    stuck = list(dict.fromkeys([*stuck, *recopy]))
    for journey_id in stuck:
        journey_id = UUID(str(journey_id))
        enqueue_work(
            connection, tenant_id=tenant_id, journey_id=journey_id, work_type="JOURNEY_RECONCILE",
            work_key=str(journey_id), payload={"uploadedBy": "SYSTEM", "uploadedByRole": "PC"},
            correlation_id=None,
        )
        journeys.add(journey_id)
    for journey_id in journeys:
        sync_processing_failure_tasks(connection, tenant_id=tenant_id, journey_id=journey_id)
    return {"reconciled": len(stuck), "journeys": len(journeys)}


def _stage_recompute(engine: Engine, work: WorkItem) -> None:
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        _owned(connection, work, lock=False)
        version_before = connection.execute(
            text("SELECT fact_version FROM auditcore.p2_journey_runtime WHERE tenant_id=:t AND journey_id=:j"),
            {"t": work.tenant_id, "j": work.journey_id},
        ).scalar_one_or_none()
        result = settle_journey(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)
        # The Journey list reads the Deal's own price variance, stored here.
        refresh_price_variance(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)
        # Delivery documents just became complete: every compliance rule runs
        # now (forced), not at a button press.
        force = "DELIVERY_DOCUMENTS_COMPLETE" in result.get("transitions", ())
        request_control_evaluation(
            connection,
            tenant_id=work.tenant_id,
            journey_id=work.journey_id,
            correlation_id=work.correlation_id,
            delay_seconds=0 if force else 3,
            force=force,
        )
        # What this recompute derived (canonical tables, the SKU's evidence) is
        # not a new fact: store the fingerprint as it now stands, so the
        # 30-second fact sweep does not take the recompute's own writes for a
        # change made elsewhere and request it again (2026-10-29, rule storm).
        # Not when a fact change was announced meanwhile: that one still runs.
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_journey_runtime SET fact_fingerprint=:fp
                WHERE tenant_id=:t AND journey_id=:j AND fact_version IS NOT DISTINCT FROM :v
                """
            ),
            {"t": work.tenant_id, "j": work.journey_id, "v": version_before,
             "fp": fact_fingerprint(connection, tenant_id=work.tenant_id, journey_id=work.journey_id)},
        )


def _task_verify(engine: Engine, work: WorkItem) -> None:
    """Machine verification of a task the assignee marked as done.

    Never closes a task on the click: the originating condition is
    re-evaluated and the result (in the producer) closes or returns it."""
    task_id = UUID(work.work_key)
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        task = connection.execute(
            text(
                """
                SELECT task_id, source_type, source_code, task_status, completion_protocol
                FROM auditcore.p2_tasks
                WHERE tenant_id=:tenant_id AND task_id=:task_id
                """
            ),
            {"tenant_id": work.tenant_id, "task_id": task_id},
        ).mappings().one()
        if task["task_status"] != "VERIFYING":
            return
        if task["completion_protocol"] != "MACHINE_VERIFIED":
            raise RuntimeError(f"Task {task_id} is VERIFYING but is not MACHINE_VERIFIED")
        source_type = str(task["source_type"] or "")
        if source_type == "DOCUMENT_FIELD":
            sync_field_review_tasks(
                connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
                evaluation_started_at=datetime.now(UTC),
            )
            sync_booking_date_task(
                connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
                evaluation_started_at=datetime.now(UTC),
            )
            return
        if source_type in {"EVIDENCE", "DOCUMENT", "REVIEW"}:
            if source_type == "REVIEW":
                reviewer = connection.execute(
                    text(
                        """
                        SELECT actor_id, actor_role_code FROM auditcore.p2_task_events
                        WHERE tenant_id=:t AND task_id=:task AND event_type='COMPLETE_ACTION'
                        ORDER BY created_at_utc DESC LIMIT 1
                        """
                    ),
                    {"t": work.tenant_id, "task": task_id},
                ).mappings().one_or_none()
                mark_delivery_reviewed(
                    connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
                    actor_id=reviewer["actor_id"] if reviewer else None,
                    actor_role=reviewer["actor_role_code"] if reviewer else None,
                    correlation_id=work.correlation_id,
                )
            # Fresh facts first, then the producer closes or returns the task.
            result = settle_journey(connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
                                    started_at=datetime.now(UTC))
            if "DELIVERY_DOCUMENTS_COMPLETE" in result["transitions"]:
                request_control_evaluation(
                    connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
                    correlation_id=work.correlation_id, delay_seconds=0, force=True,
                )
            return
        if source_type == "RESOLVER":
            # A resolver's task (cost sheet vs NDC, the SKU and deal checks)
            # is closed or returned by the resolver itself, which runs in the
            # recompute (the account statement, invoices) and in the NATIVE
            # units (SKU, deal): run both on fresh facts. Before 2026-10-31
            # there was no adapter: a PC's "Review document" on a cost-sheet
            # task was retried five times and gave up (dead letter).
            # Forced, as for a rule's task: an unchanged fingerprint must not
            # skip the very check the PC asked for.
            settle_journey(connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
                           started_at=datetime.now(UTC))
            request_control_evaluation(
                connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
                correlation_id=work.correlation_id, delay_seconds=0, force=True,
            )
            return
        if source_type != "RULE" or not task["source_code"]:
            raise RuntimeError(
                f"No P2 machine verification adapter for {source_type}:{task['source_code']}"
            )
        if str(task["source_code"]) not in get_registry().controls:
            raise RuntimeError(f"Task {task_id} references unknown control {task['source_code']}")
        # Re-evaluate every unit now (fingerprints are bypassed); the control
        # transition hook closes or returns the task from a fresh result.
        request_control_evaluation(
            connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
            correlation_id=work.correlation_id, delay_seconds=0, force=True,
        )


def _control_evaluate(engine: Engine, work: WorkItem) -> None:
    unit = work.payload.get("unit")
    if unit:
        started_at = datetime.now(UTC)
        transitions = evaluate_unit(
            engine,
            tenant_id=work.tenant_id,
            journey_id=work.journey_id,
            unit=str(unit),
            correlation_id=work.correlation_id,
            force=bool(work.payload.get("force")),
        )
        if transitions:
            on_control_transitions(engine, work=work, transitions=transitions, started_at=started_at)
        # Findings and tasks agree with the checks' results (2026-11-16).
        from audit_core.uc03_finding_invariants import enforce_after_evaluation

        enforce_after_evaluation(engine, tenant_id=work.tenant_id, journey_id=work.journey_id)
        return
    # Items that name a single control -- queued before the ledger existed, and
    # by auditcore.p2_requeue_verifying_controls on every fact change for each
    # task in VERIFYING: evaluate every unit, NOT forced (2026-10-29, rule
    # storm). A fact change already changes the units' fingerprints, so they
    # run; forcing re-ran every unit once per VERIFYING task on every change.
    # A PC's "done" still forces its re-check (TASK_VERIFY).
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        request_control_evaluation(
            connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
            correlation_id=work.correlation_id, delay_seconds=0, force=False,
        )


def on_control_transitions(engine: Engine, *, work: WorkItem, transitions: list, started_at: datetime) -> None:
    """Raise, refresh, verify or return machine tasks from fresh control results."""
    with engine.begin() as connection:
        set_tenant_context(connection, work.tenant_id)
        counts = apply_control_transitions(
            connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
            transitions=transitions, evaluation_started_at=started_at,
        )
    if counts:
        logger.info("p2_control_tasks", tenant_id=work.tenant_id, journey_id=str(work.journey_id), **counts)


def _same_file_delete(engine: Engine, work: WorkItem) -> None:
    """Delete the same file uploaded again (product owner 2026-10-31). Runs as
    its own item, never inside the check that found it: Document Intelligence
    and R2 are called with no transaction open, and the Journey's own queue
    rows -- this one too -- go with it (JourneyDeleted)."""
    from audit_core.uc03_p2_same_file import (
        REMOVED,
        UploadInProgress,
        publish_alert,
        run_same_file_delete,
    )

    try:
        outcome = run_same_file_delete(
            engine, tenant_id=work.tenant_id, journey_id=work.journey_id,
            correlation_id=_work_correlation_id(work),
            security_client=get_security_oauth_client(), v2_client=get_di_capture_v2_client(),
            storage=get_p2_document_storage(),
            before_record=lambda connection: _owned(connection, work),
        )
    except UploadInProgress as exc:
        # Pages are still arriving: not deleted under the PC's upload.
        raise RescheduleWork(str(exc), delay_seconds=exc.delay_seconds) from None
    except LeaseLost:
        # The Journey may have gone another way (a Team Lead deleted it):
        # then its queue row went with it and the alert is still to go out.
        with engine.begin() as connection:
            set_tenant_context(connection, work.tenant_id)
            gone = connection.execute(
                text("SELECT NOT EXISTS (SELECT 1 FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j)"),
                {"t": work.tenant_id, "j": work.journey_id},
            ).scalar_one()
            if gone:
                publish_alert(connection, tenant_id=work.tenant_id, journey_id=work.journey_id, outcome=REMOVED)
        if gone:
            raise JourneyDeleted(f"Journey {work.journey_id} was already deleted") from None
        raise
    if outcome in ("DELETED", "GONE"):
        raise JourneyDeleted(f"Journey {work.journey_id} deleted as the same file uploaded again")


def process_work(engine: Engine, work: WorkItem) -> None:
    handlers = {
        "SPLIT_BATCH": _split_batch,
        "DOCUMENT_INGEST": _ingest_document,
        "DOCUMENT_RECONCILE": _legacy_document_reconcile,
        "JOURNEY_RECONCILE": _journey_reconcile,
        "PAGE_REREAD": _page_reread,
        "BATCH_GROUP": _group_batch,
        WITHDRAW_WORK_TYPE: _withdraw_di_document,
        "STAGE_RECOMPUTE": _stage_recompute,
        "TASK_VERIFY": _task_verify,
        "CONTROL_EVALUATE": _control_evaluate,
        SAME_FILE_DELETE_WORK_TYPE: _same_file_delete,
    }
    handler = handlers.get(work.work_type)
    if handler is None:
        raise ValueError(f"Unsupported P2 work type {work.work_type}")
    if work.work_type in _PAGE_RETRY_WORK_TYPES and work.attempt_count > 0:
        # An automatic retry already scheduled when the PC closed the page's
        # task does not run (product owner 2026-10-27; uc03_p2_retry_stop).
        with engine.begin() as connection:
            set_tenant_context(connection, work.tenant_id)
            _owned(connection, work)
            why = automatic_retry_stop_reason(connection, tenant_id=work.tenant_id, journey_id=work.journey_id,
                                              queue_id=work.work_key)
            if why:
                _stop_automatic_retry(connection, work, why=why, error=None, attempts=None, cancel_work=False)
        if why:
            return
    handler(engine, work)


_SWEEP_CANDIDATES_SQL = text(
    """
    SELECT journey_id FROM auditcore.journey_document_extracted_fields
     WHERE tenant_id=:tenant_id AND updated_at_utc > now() - (:minutes * interval '1 minute')
    UNION
    SELECT journey_id FROM auditcore.payments
     WHERE tenant_id=:tenant_id AND updated_at_utc > now() - (:minutes * interval '1 minute')
    UNION
    SELECT journey_id FROM auditcore.workflow_tasks
     WHERE tenant_id=:tenant_id AND task_type='MANUAL_VERIFICATION_REVIEW'
       AND updated_at_utc > now() - (:minutes * interval '1 minute')
    """
)


def _fact_sweep(engine: Engine, tenant_id: str) -> int:
    """Safety net for fact changes made outside P2 code paths.

    Journeys touched in the recent window are fingerprinted; only a real
    change against the stored fingerprint requests recomputation, so the
    sweep is idempotent and cheap. The window is deliberately wider than the
    sweep interval so a long-running writer transaction (whose updated_at is
    its start time) is still observed after it commits."""
    changed = 0
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        journeys = connection.execute(
            _SWEEP_CANDIDATES_SQL,
            {"tenant_id": tenant_id, "minutes": _FACT_SWEEP_WINDOW_MINUTES},
        ).scalars().all()
        for journey_id in journeys:
            current = fact_fingerprint(connection, tenant_id=tenant_id, journey_id=journey_id)
            stored = connection.execute(
                text(
                    """
                    SELECT fact_fingerprint FROM auditcore.p2_journey_runtime
                    WHERE tenant_id=:tenant_id AND journey_id=:journey_id
                    """
                ),
                {"tenant_id": tenant_id, "journey_id": journey_id},
            ).scalar_one_or_none()
            if stored == current:
                continue
            note_facts_changed(
                connection,
                tenant_id=tenant_id,
                journey_id=journey_id,
                reason="FACT_SWEEP",
            )
            changed += 1
    return changed


_last_sweep_at: dict[str, float] = {}
# A cache only: the durable claim is p2_scheduled_runs (claim_scheduled_run).
_last_nightly_review: dict[str, str] = {}
# Same for the day-end sweep (claim_scheduled_run, run name P2_DAYEND_SWEEP).
_last_dayend_sweep: dict[str, str] = {}
_rollout_done: set[str] = set()
_last_watchdog_at: dict[str, float] = {}
_WATCHDOG_SECONDS = 60
# Task Manager pass (recurring occurrences, gate pass tasks): every 5 minutes.
_last_task_manager_at: dict[str, float] = {}
_TASK_MANAGER_SECONDS = 300


def run_closure_auto_accept(engine: Engine, tenant_id: str) -> None:
    """A Reviewer's closure the Team Lead has not decided within 96 hours is
    accepted automatically (product owner 2026-11-04). Every 5 minutes, with
    the Task Manager pass; a failure is logged and retried on the next pass."""
    from audit_core.uc03_reviewer_closure import auto_accept_due

    try:
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            accepted = auto_accept_due(connection, tenant_id=tenant_id)
        if accepted:
            logger.info("p2_closures_auto_accepted", tenant_id=tenant_id, closures=accepted)
    except Exception:
        logger.warning("p2_closure_auto_accept_failed", tenant_id=tenant_id, exc_info=True)
_RETRY_POLICY_RUN = "RETRY_POLICY_2026_10_21"
_ROLLOUT_REASON = ("Retrying now (the automatic retries were shortened to three attempts within 20 minutes). "
                   "Nothing to do yet.")


def apply_retry_policy_rollout(connection, *, tenant_id: str) -> int | None:
    """One-time deploy step of the retry rule (2026-10-20 review, S5), claimed
    durably so it runs once per tenant: a page or upload waiting on an older,
    longer ladder is retried now, under the rule of 2026-10-21 (three
    attempts within 20 minutes), with a reason that says so. Returns how many
    waits were pulled forward, or None when the step already ran."""
    if not claim_scheduled_run(connection, tenant_id=tenant_id, run_name=_RETRY_POLICY_RUN, run_key="rollout",
                               claimed_by=_WORKER_ID):
        return None
    pulled = connection.execute(
        text(
            """
            UPDATE auditcore.p2_work_queue
            SET next_attempt_at_utc=now(), updated_at_utc=now()
            WHERE tenant_id=:t AND work_type IN ('DOCUMENT_INGEST','SPLIT_BATCH')
              AND work_status='RETRY_WAIT'
            RETURNING work_type, work_key
            """
        ),
        {"t": tenant_id},
    ).mappings().all()
    pages = [UUID(r["work_key"]) for r in pulled if r["work_type"] == "DOCUMENT_INGEST"]
    if pages:
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_document_queue
                SET status_reason=:reason, updated_at_utc=now()
                WHERE tenant_id=:t AND queue_id = ANY(:pages) AND queue_status='RETRY_WAIT'
                """
            ),
            {"t": tenant_id, "pages": pages, "reason": _ROLLOUT_REASON},
        )
    return len(pulled)


# Product owner, 2026-10-21: "No file should take more than 30 mins". A page
# (or a file not yet split into pages) still not settled 30 minutes after it
# was uploaded -- or after a person's Retry / Read again restarted its clock
# -- is failed, polling included, and the PC is asked to resubmit it. A page
# Document Intelligence has read (SYNCING_TO_AUDIT_CORE: Audit Core is
# copying its values) counts as read.
READ_CEILING = timedelta(minutes=30)
# Grouping (review of #469, 2026-10-21): the pages of one document are put
# together only once every page of the file is identified. That gets no extra
# time: a document made by grouping is bound by the same 30 minutes from the
# upload ("No file should take more than 30 mins"), so a file never waits
# longer than that before it is read or failed and resubmitted. (An earlier
# draft gave grouping 40 minutes; the independent review found that broke the
# rule.) GROUPING_CEILING stays a named constant so the rule is read in one
# place, and is tied to READ_CEILING so the two cannot drift apart.
GROUPING_CEILING = READ_CEILING
# Drive intake pages (product owner 12 Nov 2026: "we can go with 60 mins for drive pages"):
# read on Gemini's Flex tier (half price, answered in minutes; "go for flex for drive"); nobody
# waits on them, so they get an hour before they are failed as not read.
DRIVE_READ_CEILING = timedelta(minutes=60)
_DRIVE_BATCH_SQL = (
    "EXISTS (SELECT 1 FROM auditcore.p2_bulk_files bf JOIN auditcore.p2_bulk_uploads bu "
    "ON bu.tenant_id=bf.tenant_id AND bu.bulk_id=bf.bulk_id "
    "WHERE bf.tenant_id=b.tenant_id AND bf.batch_id=b.batch_id AND bu.source='DRIVE')"
)
_UNSETTLED_PAGE_STATES = tuple(s for s in _PAGE_ACTIVE_STATES if s != "SYNCING_TO_AUDIT_CORE")
_UNSETTLED_BATCH_STATES = ("AWAITING_UPLOAD", "UPLOADED", "SPLITTING")
GROUPING_FAILED_CODE = "GROUPING_FAILED"
GROUPING_FAILED_REASON = ("The pages of this document could not be put together and read. "
                          "Please upload the file again.")


def _fail_grouping(connection, *, tenant_id: str, batch_id: UUID, why: str) -> list[dict[str, Any]]:
    """Grouping of a file stopped (it ran out of time, or its work stopped):
    the pages that were waiting to be put together into one document -- a
    type only ever read whole, identified but not read -- are FAILED, so the
    file's "Document to resubmit" task names them (review of #469). Returns
    the pages failed."""
    connection.execute(
        text(
            """
            UPDATE auditcore.p2_upload_batches
            SET grouping_status='FAILED', updated_at_utc=now()
            WHERE tenant_id=:t AND batch_id=:b AND grouping_status IN ('PENDING','GROUPING')
            """
        ),
        {"t": tenant_id, "b": batch_id},
    )
    pages = connection.execute(
        text(
            """
            UPDATE auditcore.p2_document_queue
            SET queue_status='FAILED', status_reason=:reason, last_error=:code, updated_at_utc=now()
            WHERE tenant_id=:t AND batch_id=:b AND unit_kind='PAGE' AND queue_status='SUPPORTING'
              AND type_overridden_by_actor_id IS NULL AND classified_document_type = ANY(:types)
            RETURNING queue_id, journey_id, batch_id, di_document_id, last_error
            """
        ),
        {"t": tenant_id, "b": batch_id, "reason": GROUPING_FAILED_REASON, "code": GROUPING_FAILED_CODE,
         "types": sorted(read_once_di_types(get_registry()))},
    ).mappings().all()
    connection.execute(
        text(
            """
            UPDATE auditcore.p2_work_queue
            SET work_status='CANCELLED', next_attempt_at_utc=NULL, last_error=:why, updated_at_utc=now()
            WHERE tenant_id=:t AND work_type='BATCH_GROUP' AND work_key=:k AND work_status IN ('PENDING','RETRY_WAIT')
            """
        ),
        {"t": tenant_id, "k": str(batch_id), "why": why},
    )
    _refresh_batch_status(connection, tenant_id, batch_id)
    return [dict(r) for r in pages]


def fail_unsettled_pages(connection, *, tenant_id: str, now: datetime | None = None) -> int:
    """The 30-minute ceiling (product owner 2026-10-21; review of #469).

    - Every page still not settled 30 minutes after its clock started is
      FAILED with "Not read within 30 minutes".
      A document made by grouping several pages gets the same 30 minutes
      from the upload (GROUPING_CEILING is READ_CEILING).
    - Every file not uploaded or split into pages within 30 minutes is
      FAILED; grouping not done within 30 minutes fails the pages that
      waited for it (_fail_grouping). (In the worker's pass a file still
      waiting for its upload was looked up in storage just before,
      accept_stored_uploads: one stored whole was accepted, so "did not
      finish uploading" is said only of a file not in storage whole.)
    - Their pending send / read-again / split / grouping work is cancelled,
      and the DI document of every page failed here is withdrawn (deleted at
      DI: it stops reading it, nothing is read twice).
    - Work already running never writes over these FAILED pages (every page
      write from running work is guarded); a page it sends to DI meanwhile
      is withdrawn at once (_record_submitted_page).
    - The file's resubmit task is raised for the PC.
    Returns the number of pages and files failed."""
    now = now or datetime.now(UTC)
    cutoff = now - READ_CEILING
    group_cutoff = now - GROUPING_CEILING
    drive_cutoff = now - DRIVE_READ_CEILING
    pages = [dict(r) for r in connection.execute(
        text(
            f"""
            UPDATE auditcore.p2_document_queue AS q
            SET queue_status='FAILED', status_reason=:reason, last_error=:code,
                next_attempt_at_utc=NULL,
                updated_at_utc=now()
            FROM auditcore.p2_upload_batches AS b
            WHERE q.tenant_id=:t AND b.tenant_id=q.tenant_id AND b.batch_id=q.batch_id
              AND q.queue_status = ANY(:states)
              AND (
                (q.read_clock_started_at_utc IS NOT NULL AND q.read_clock_started_at_utc < :cutoff)
                OR (q.read_clock_started_at_utc IS NULL AND q.unit_kind <> 'GROUP' AND b.created_at_utc < :cutoff)
                OR (q.read_clock_started_at_utc IS NULL AND q.unit_kind = 'GROUP' AND b.created_at_utc < :group_cutoff)
              )
              AND (NOT {_DRIVE_BATCH_SQL} OR COALESCE(q.read_clock_started_at_utc, b.created_at_utc) < :drive_cutoff)
            RETURNING q.queue_id, q.journey_id, q.batch_id, q.di_document_id, q.last_error
            """
        ),
        {"t": tenant_id, "states": list(_UNSETTLED_PAGE_STATES), "cutoff": cutoff, "group_cutoff": group_cutoff,
         "drive_cutoff": drive_cutoff, "reason": NOT_READ_IN_TIME_REASON, "code": NOT_READ_IN_TIME_CODE},
    ).mappings().all()]
    files = connection.execute(
        text(
            """
            UPDATE auditcore.p2_upload_batches
            SET batch_status='FAILED',
                failure_reason=CASE WHEN batch_status='AWAITING_UPLOAD' THEN :not_uploaded ELSE :not_split END,
                updated_at_utc=now()
            WHERE tenant_id=:t AND batch_status = ANY(:states) AND page_count=0 AND created_at_utc < :cutoff
            RETURNING batch_id, journey_id
            """
        ),
        {"t": tenant_id, "states": list(_UNSETTLED_BATCH_STATES), "cutoff": cutoff,
         "not_uploaded": FILE_NOT_UPLOADED_IN_TIME_REASON, "not_split": FILE_NOT_SPLIT_IN_TIME_REASON},
    ).mappings().all()
    late_groupings = connection.execute(
        text(
            """
            SELECT batch_id, journey_id FROM auditcore.p2_upload_batches
            WHERE tenant_id=:t AND grouping_status IN ('PENDING','GROUPING') AND created_at_utc < :cutoff
            FOR UPDATE SKIP LOCKED
            """
        ),
        {"t": tenant_id, "cutoff": group_cutoff},
    ).mappings().all()
    grouping_pages: list[dict[str, Any]] = []
    for batch in late_groupings:
        grouping_pages += _fail_grouping(connection, tenant_id=tenant_id, batch_id=UUID(str(batch["batch_id"])),
                                         why=NOT_READ_IN_TIME_CODE)
    if not pages and not files and not late_groupings:
        return 0
    connection.execute(
        text(
            """
            UPDATE auditcore.p2_work_queue
            SET work_status='CANCELLED', next_attempt_at_utc=NULL, last_error=:why, updated_at_utc=now()
            WHERE tenant_id=:t AND work_status IN ('PENDING','RETRY_WAIT')
              AND ((work_type IN ('DOCUMENT_INGEST','PAGE_REREAD') AND work_key = ANY(:pages))
                   OR (work_type IN ('SPLIT_BATCH','BATCH_GROUP') AND work_key = ANY(:files)))
            """
        ),
        {"t": tenant_id, "why": NOT_READ_IN_TIME_CODE,
         "pages": [str(r["queue_id"]) for r in pages], "files": [str(r["batch_id"]) for r in files]},
    )
    for batch_id in dict.fromkeys(UUID(str(r["batch_id"])) for r in pages):
        _refresh_batch_status(connection, tenant_id, batch_id)
    for row in [*pages, *grouping_pages]:
        withdraw_at_di(connection, tenant_id=tenant_id, journey_id=UUID(str(row["journey_id"])),
                       queue_id=row["queue_id"], di_document_id=row["di_document_id"],
                       why=NOT_READ_IN_TIME_CODE)
    journeys = dict.fromkeys(UUID(str(row["journey_id"])) for row in [*pages, *files, *late_groupings])
    for row in [*pages, *grouping_pages]:
        record_activity(
            connection, tenant_id=tenant_id, journey_id=UUID(str(row["journey_id"])),
            event_type="PAGE_NOT_READ_IN_TIME", subject_type="DOCUMENT_PAGE", subject_id=str(row["queue_id"]),
            details={"ceilingMinutes": 30}, correlation_id=None,
        )
    for journey_id in journeys:
        sync_processing_failure_tasks(connection, tenant_id=tenant_id, journey_id=journey_id)
    return len(pages) + len(files) + len(grouping_pages)


# A file the browser stored but never confirmed (live, 2 Nov 2026: 3 of the 13
# files failed as "did not finish uploading within 30 minutes" were in R2 at
# their full size -- the browser finished the PUT and never called :finalize).
# Product owner: a file saved in R2 must start the usual process. A file still
# waiting for its upload this many minutes after uploads:init prepared it is
# looked up in storage; found whole, it is accepted as :finalize accepts it.
def _stored_check_minutes(value: str, default: float = 3.0) -> float:
    try:
        minutes = float(value)
    except ValueError:
        minutes = float("nan")
    if not math.isfinite(minutes):
        logger.warning("p2_upload_stored_check_minutes_invalid", value=value, using=default)
        return default
    return max(1.0, minutes)


_STORED_CHECK_MINUTES = _stored_check_minutes(os.environ.get("AUDIT_CORE_UPLOAD_STORED_CHECK_MINUTES", "3"))
# At most this many files are looked up per Project per pass, the oldest first;
# once the pass has spent this long on storage, the rest wait for the next
# pass (the pass runs in the worker's claim loop: slow storage must not hold it).
_STORED_CHECK_PER_PASS = 20
_STORED_CHECK_BUDGET_SECONDS = 10.0
# One worker looks a waiting file up at most once in this long (the pass runs
# with the 60-second watchdog, so about once a minute); the last look before
# the 30-minute ceiling fails it is always made.
_STORED_RECHECK_SECONDS = 55.0
_stored_checked_at: dict[tuple[str, str], float] = {}
STORED_FILE_FOUND = "STORED_FILE_FOUND"


def accept_stored_uploads(engine: Engine, tenant_id: str, *, now: datetime | None = None) -> int:
    """Accept the files of ``tenant_id`` stored whole that the browser never
    confirmed (``:finalize`` never called).

    Every batch still AWAITING_UPLOAD _STORED_CHECK_MINUTES after it was
    prepared (oldest first, at most _STORED_CHECK_PER_PASS) is looked up in
    storage, as :finalize does: a short read, the HEAD with no transaction
    open, then one small conditional transaction (uc03_p2_upload_accept).

    - Found at the size announced at uploads:init: accepted (UPLOADED,
      SPLIT_BATCH queued, UPLOAD_ACCEPTED recorded by Verigence, how
      STORED_FILE_FOUND). The uploader stays the PC who prepared it.
    - Not found, or not at that size: not uploaded yet, left alone; the
      30-minute ceiling (fail_unsettled_pages) still fails it.
    - Accepted by :finalize or by another worker meanwhile: nothing is
      written (the acceptance is conditional on AWAITING_UPLOAD).
    Uploads paused for maintenance change nothing here, as for :finalize:
    the file of an upload already prepared is finished. Returns the number
    of files accepted."""
    now = now or datetime.now(UTC)
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        waiting = connection.execute(
            text(
                """
                SELECT batch_id, journey_id, original_filename, size_bytes, original_object_key,
                       uploaded_by_actor_id, correlation_id, created_at_utc
                FROM auditcore.p2_upload_batches
                WHERE tenant_id=:t AND batch_status='AWAITING_UPLOAD' AND created_at_utc < :since
                ORDER BY created_at_utc, batch_id
                LIMIT :limit
                """
            ),
            {"t": tenant_id, "since": now - timedelta(minutes=_STORED_CHECK_MINUTES),
             "limit": _STORED_CHECK_PER_PASS},
        ).mappings().all()
    looked_at = time.monotonic()
    still_waiting = {str(row["batch_id"]) for row in waiting}
    for key in [k for k in _stored_checked_at if k[0] == tenant_id and k[1] not in still_waiting]:
        del _stored_checked_at[key]
    due = [
        row for row in waiting
        if row["created_at_utc"] < now - READ_CEILING
        or looked_at - _stored_checked_at.get((tenant_id, str(row["batch_id"])), float("-inf"))
        >= _STORED_RECHECK_SECONDS
    ]
    if not due:
        return 0
    storage = get_p2_document_storage()
    accepted = 0
    for number, row in enumerate(due):
        if number and time.monotonic() - looked_at >= _STORED_CHECK_BUDGET_SECONDS:
            logger.info("p2_upload_stored_check_deferred", tenant_id=tenant_id, files=len(due) - number)
            break
        batch_id = UUID(str(row["batch_id"]))
        journey_id = UUID(str(row["journey_id"]))
        _stored_checked_at[(tenant_id, str(batch_id))] = looked_at
        try:
            try:
                metadata = storage.head_object(str(row["original_object_key"]))
            except (RuntimeError, P2DocumentStorageError):
                continue  # not stored (yet)
            stored_size = int(metadata["contentLength"])
            if stored_size != int(row["size_bytes"]):
                continue  # not stored whole (yet)
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                won, status = accept_upload(
                    connection,
                    tenant_id=tenant_id,
                    journey_id=journey_id,
                    batch_id=batch_id,
                    filename=str(row["original_filename"]),
                    size_bytes=stored_size,
                    uploaded_by=str(row["uploaded_by_actor_id"]),
                    uploaded_by_role="PC",
                    correlation_id=row["correlation_id"] or f"p2-upload-stored-check:{batch_id}",
                    details={
                        "by": "Verigence",
                        "how": STORED_FILE_FOUND,
                        "why": "The file was found stored whole; the browser never confirmed the upload.",
                    },
                )
        except Exception as exc:  # noqa: BLE001 - one file never stops the others or the ceiling
            logger.warning("p2_upload_stored_check_failed", tenant_id=tenant_id, batch_id=str(batch_id),
                           **exception_summary(exc))
            continue
        _stored_checked_at.pop((tenant_id, str(batch_id)), None)
        if won:
            accepted += 1
            logger.info("p2_upload_stored_file_accepted", tenant_id=tenant_id, journey_id=str(journey_id),
                        batch_id=str(batch_id), size_bytes=stored_size,
                        minutes_waiting=round((now - row["created_at_utc"]).total_seconds() / 60, 1))
        else:
            logger.info("p2_upload_stored_file_already_accepted", tenant_id=tenant_id, batch_id=str(batch_id),
                        status=status)
    return accepted


def _nightly_review_due(tenant_id: str, now: datetime | None = None) -> str | None:
    """The date whose nightly review this worker still owes, once the
    configured UTC time has passed; None otherwise."""
    now = now or datetime.now(UTC)
    hour, _, minute = _NIGHTLY_REVIEW_UTC.partition(":")
    due_at = now.replace(hour=int(hour), minute=int(minute or 0), second=0, microsecond=0)
    if now < due_at:
        return None
    today = now.date().isoformat()
    return None if _last_nightly_review.get(tenant_id) == today else today


def _dayend_sweep_due(tenant_id: str, now: datetime | None = None) -> str | None:
    """The sweep slot this worker still owes: the latest configured time
    (UTC) that has passed, at most _DAYEND_CATCHUP ago, named by its UTC date
    (20:30 UTC on the 22nd is 02:00 IST on the 23rd, and is claimed as
    "2026-10-22"). None when no slot is open or this worker already ran it.
    A worker that was down at the time still runs the missed slot when it is
    back within the catch-up; later that night is skipped and the next
    night's sweep takes what failed."""
    now = now or datetime.now(UTC)
    hour, _, minute = _runtime.DAYEND_SWEEP_UTC.partition(":")
    slot = now.replace(hour=int(hour), minute=int(minute), second=0, microsecond=0)
    if now < slot:
        slot -= timedelta(days=1)
    if now - slot >= _DAYEND_CATCHUP:
        return None
    key = slot.date().isoformat()
    return None if _last_dayend_sweep.get(tenant_id) == key else key


def run_dayend_sweep(engine: Engine, tenant_id: str, now: datetime | None = None) -> dict[str, int] | None:
    """Run the night's sweep of failed pages once (product owner 2026-10-22).

    The slot is claimed durably (p2_scheduled_runs, run P2_DAYEND_SWEEP, the
    UTC date of the slot) in the same transaction as the sweep, so two worker instances,
    or a restart, never run it twice: the second claim finds the row and does
    nothing, and a run that fails rolls its claim back so the next pass tries
    again. Returns what the sweep did, or None when it is not due, was
    claimed by another instance, or failed."""
    from audit_core.uc03_p2_page_removal import SWEEP_RUN_NAME, sweep_failed_pages

    due = _dayend_sweep_due(tenant_id, now)
    if due is None:
        return None
    try:
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            if not claim_scheduled_run(connection, tenant_id=tenant_id, run_name=SWEEP_RUN_NAME, run_key=due,
                                       claimed_by=_WORKER_ID):
                _last_dayend_sweep[tenant_id] = due
                return None
            result = sweep_failed_pages(connection, tenant_id=tenant_id, now=now)
        _last_dayend_sweep[tenant_id] = due
        logger.info("p2_dayend_sweep", tenant_id=tenant_id, day=due, **result)
        return result
    except Exception:
        logger.warning("p2_dayend_sweep_failed", tenant_id=tenant_id, day=due, exc_info=True)
        return None


# The nightly data archive (product owner 7 Nov 2026), after the day-end sweep: 03:00 IST at
# first, 9:50 pm IST since 13 Nov 2026 and set on the SuperAdmin Jobs page
# (audit_core.job_schedule). Off with P2_DATA_ARCHIVE_UTC=off.
_DATA_ARCHIVE_UTC = job_schedule.time_utc("DATA_ARCHIVE")
_last_data_archive: dict[str, str] = {}


def _data_archive_due(tenant_id: str, now: datetime | None = None) -> str | None:
    """The UTC date whose archive pass this worker still owes, once the configured time has passed."""
    if _DATA_ARCHIVE_UTC.strip().lower() in {"", "off", "none"}:
        return None
    now = now or datetime.now(UTC)
    hour, _, minute = _DATA_ARCHIVE_UTC.partition(":")
    due_at = now.replace(hour=int(hour), minute=int(minute or 0), second=0, microsecond=0)
    if now < due_at:
        return None
    today = now.date().isoformat()
    return None if _last_data_archive.get(tenant_id) == today else today


def run_data_archive(engine: Engine, tenant_id: str, now: datetime | None = None) -> list | None:
    """Run the night's archive pass once per Project. The night is claimed durably first
    (p2_scheduled_runs, run P2_DATA_ARCHIVE), so two workers or a restart never run it twice; the
    archive itself runs in its own transactions (each batch is verified before its rows go)."""
    from audit_core.data_archive import NIGHTLY_RUN_NAME, nightly_archive

    due = _data_archive_due(tenant_id, now)
    if due is None:
        return None
    try:
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            claimed = claim_scheduled_run(connection, tenant_id=tenant_id, run_name=NIGHTLY_RUN_NAME,
                                          run_key=due, claimed_by=_WORKER_ID)
        _last_data_archive[tenant_id] = due
        if not claimed:
            return None
        results = nightly_archive(engine, tenant_id=tenant_id, started_by=f"p2-worker:{_WORKER_ID}")
        logger.info("p2_data_archive", tenant_id=tenant_id, night=due,
                    results=[{"table": r.table_key, "mode": r.mode, "status": r.status} for r in results])
        return results
    except Exception:
        logger.warning("p2_data_archive_failed", tenant_id=tenant_id, night=due, exc_info=True)
        return None


# Every document that failed on our side is sent again, once (product owner 22 Nov 2026,
# uc03_p2_failed_resend): each morning at the Jobs page time, 8:15 am IST -- after the
# night's sleep, before the day's uploads. Off with P2_FAILED_RESEND_UTC=off.
_FAILED_RESEND_UTC = job_schedule.time_utc("FAILED_RESEND")
_last_failed_resend: dict[str, str] = {}


def _failed_resend_due(tenant_id: str, now: datetime | None = None) -> str | None:
    """The UTC date whose morning run this worker still owes, once its time has passed."""
    if _FAILED_RESEND_UTC.strip().lower() in {"", "off", "none"}:
        return None
    now = now or datetime.now(UTC)
    hour, _, minute = _FAILED_RESEND_UTC.partition(":")
    due_at = now.replace(hour=int(hour), minute=int(minute or 0), second=0, microsecond=0)
    if now < due_at:
        return None
    today = now.date().isoformat()
    return None if _last_failed_resend.get(tenant_id) == today else today


def run_failed_resend_daily(engine: Engine, tenant_id: str, now: datetime | None = None) -> bool | None:
    """Ask for the morning's run once per Project and day. The run itself is a one-off job
    (p2_worker_jobs, kind FAILED_RESEND): it has its own thread and time limit, and what it
    found and sent stays on its row. The day is marked in p2_scheduled_runs (P2_FAILED_RESEND),
    which is what the Jobs page shows as the last run. True when this call asked for it."""
    from audit_core.uc03_p2_failed_resend import RUN_NAME, request_daily

    due = _failed_resend_due(tenant_id, now)
    if due is None:
        return None
    try:
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            claimed = claim_scheduled_run(connection, tenant_id=tenant_id, run_name=RUN_NAME, run_key=due,
                                          claimed_by=_WORKER_ID)
            if claimed:
                # with the claim: both or neither, so a day is never marked and not asked for
                set_platform_super_admin_context(connection)
                request_daily(connection, tenant_id=tenant_id, day=due)
        _last_failed_resend[tenant_id] = due
        if claimed:
            logger.info("p2_failed_resend_requested", tenant_id=tenant_id, day=due)
        return claimed
    except Exception:
        logger.warning("p2_failed_resend_request_failed", tenant_id=tenant_id, day=due, exc_info=True)
        return None


# The verified bookings compared again (product owner 17 Nov 2026, uc03_verified_bookings):
# each night at the Jobs page time (9:40 pm IST), and once per Project after each deploy.
_VERIFIED_CHECK_UTC = job_schedule.time_utc("VERIFIED_CHECK")
_last_verified_check: dict[str, str] = {}
_verified_after_deploy: set[str] = set()


def _verified_check_due(tenant_id: str, now: datetime | None = None) -> str | None:
    """The UTC date whose verified-bookings check this worker still owes, once its time has passed."""
    if _VERIFIED_CHECK_UTC.strip().lower() in {"", "off", "none"}:
        return None
    now = now or datetime.now(UTC)
    hour, _, minute = _VERIFIED_CHECK_UTC.partition(":")
    due_at = now.replace(hour=int(hour), minute=int(minute or 0), second=0, microsecond=0)
    if now < due_at:
        return None
    today = now.date().isoformat()
    return None if _last_verified_check.get(tenant_id) == today else today


def run_verified_checks(engine: Engine, tenant_id: str, now: datetime | None = None) -> dict | None:
    """The night's comparison, and the one after a deploy: each claimed durably once
    (p2_scheduled_runs), so two workers or a restart never run it twice."""
    from audit_core.uc03_verified_bookings import (
        DAILY_RUN,
        DEPLOY_RUN,
        check_verified,
        code_version,
    )

    runs = []
    version = code_version()
    if version and tenant_id not in _verified_after_deploy:
        runs.append((DEPLOY_RUN, version, "DEPLOY"))
    due = _verified_check_due(tenant_id, now)
    if due is not None:
        runs.append((DAILY_RUN, due, "DAILY"))
    result = None
    for run_name, run_key, trigger in runs:
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                claimed = claim_scheduled_run(connection, tenant_id=tenant_id, run_name=run_name,
                                              run_key=run_key, claimed_by=_WORKER_ID)
            if trigger == "DEPLOY":
                _verified_after_deploy.add(tenant_id)
            else:
                _last_verified_check[tenant_id] = run_key
            if claimed:
                result = check_verified(engine, tenant_id, trigger)
        except Exception:
            logger.warning("p2_verified_check_failed", tenant_id=tenant_id, trigger=trigger, exc_info=True)
    return result


def run_duty_sync(engine: Engine, tenant_id: str, now: datetime | None = None) -> int | None:
    """The PCs' system-checked daily duties, ticked as their work lands in Verigence
    (daily_duties.sync_open_items), every few minutes with the Task Manager's pass."""
    from audit_core.daily_duties import sync_open_items

    try:
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            ticked = sync_open_items(connection, tenant_id=tenant_id, now=now)
        if ticked:
            logger.info("p2_duty_sync", tenant_id=tenant_id, ticked=ticked)
        return ticked
    except Exception:
        logger.warning("p2_duty_sync_failed", tenant_id=tenant_id, exc_info=True)
        return None


def run_task_manager(engine: Engine, tenant_id: str, now: datetime | None = None) -> dict[str, int] | None:
    """The Task Manager's pass for one Project (docs/TASK_MANAGER_DESIGN_v1.0.md):
    raise today's recurring occurrences (each claimed once in
    p2_scheduled_runs), close finished gate pass tasks, mark unfinished ones
    incomplete. A failure is logged and retried on the next pass."""
    from audit_core.task_manager import run_tick

    try:
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            result = run_tick(connection, tenant_id=tenant_id, now=now, claimed_by=_WORKER_ID)
        if any(result.values()):
            logger.info("task_manager_tick", tenant_id=tenant_id, **result)
        return result
    except Exception:
        logger.warning("task_manager_tick_failed", tenant_id=tenant_id, exc_info=True)
        return None


def _maybe_sweep(engine: Engine, tenant_id: str) -> None:
    now = time.monotonic()
    if now - _last_sweep_at.get(tenant_id, 0.0) < _FACT_SWEEP_SECONDS:
        return
    _last_sweep_at[tenant_id] = now
    try:
        changed = _fact_sweep(engine, tenant_id)
        if changed:
            logger.info("p2_fact_sweep_changes", tenant_id=tenant_id, journeys=changed)
    except Exception:
        logger.warning("p2_fact_sweep_failed", tenant_id=tenant_id, exc_info=True)
    try:
        filled = backfill_price_variance(engine, tenant_id=tenant_id)
        if filled:
            logger.info("p2_price_variance_backfilled", tenant_id=tenant_id, journeys=filled)
    except Exception:
        logger.warning("p2_price_variance_backfill_failed", tenant_id=tenant_id, exc_info=True)
    if tenant_id not in _rollout_done:
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                pulled = apply_retry_policy_rollout(connection, tenant_id=tenant_id)
            _rollout_done.add(tenant_id)
            if pulled is not None:
                logger.info("p2_retry_policy_rollout", tenant_id=tenant_id, retries_pulled_forward=pulled)
        except Exception:
            logger.warning("p2_retry_policy_rollout_failed", tenant_id=tenant_id, exc_info=True)
    if now - _last_watchdog_at.get(tenant_id, 0.0) >= _WATCHDOG_SECONDS:
        _last_watchdog_at[tenant_id] = now
        # First the files stored whole that the browser never confirmed
        # (2026-11-02): accepted, they start processing; and a file the
        # ceiling below would fail as "did not finish uploading" is looked up
        # once more just before. Storage is never called inside a transaction.
        try:
            accepted = accept_stored_uploads(engine, tenant_id)
            if accepted:
                logger.info("p2_upload_stored_files_accepted", tenant_id=tenant_id, files=accepted)
        except Exception:
            logger.warning("p2_upload_stored_check_pass_failed", tenant_id=tenant_id, exc_info=True)
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                failed = fail_unsettled_pages(connection, tenant_id=tenant_id)
            if failed:
                logger.info("p2_not_read_in_time", tenant_id=tenant_id, pages=failed)
        except Exception:
            logger.warning("p2_watchdog_failed", tenant_id=tenant_id, exc_info=True)
        # Tasks that would otherwise hang (2026-11-15, uc03_task_closure).
        try:
            from audit_core.uc03_task_closure import run_closure_watchdog

            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                moved = run_closure_watchdog(connection, tenant_id=tenant_id)
            if any(moved.values()):
                logger.info("p2_task_closure_watchdog", tenant_id=tenant_id, **moved)
        except Exception:
            logger.warning("p2_task_closure_watchdog_failed", tenant_id=tenant_id, exc_info=True)
        # Each PC's own stuck or failed pages, as one alert to that PC (2026-11-15).
        try:
            from audit_core.uc03_p2_document_alerts import publish_document_alerts

            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                alerted = publish_document_alerts(connection, tenant_id=tenant_id)
            if any(alerted.values()):
                logger.info("p2_document_alerts", tenant_id=tenant_id, **alerted)
        except Exception:
            logger.warning("p2_document_alerts_failed", tenant_id=tenant_id, exc_info=True)
    run_dayend_sweep(engine, tenant_id)
    run_data_archive(engine, tenant_id)
    run_verified_checks(engine, tenant_id)
    run_failed_resend_daily(engine, tenant_id)
    if now - _last_task_manager_at.get(tenant_id, 0.0) >= _TASK_MANAGER_SECONDS:
        _last_task_manager_at[tenant_id] = now
        run_task_manager(engine, tenant_id)
        run_closure_auto_accept(engine, tenant_id)
        run_duty_sync(engine, tenant_id)
    due = _nightly_review_due(tenant_id)
    if due is None:
        return
    # Re-run the Delivery checks for every delivery in progress: the
    # time-based checks fire without a document event. Idempotent per night.
    # The nightly SKU retry is switched off (product owner, 2026-10-22): SKU
    # is run on demand from Administration > Run SKU Resolution.
    from audit_core.uc03_p2_audit_rules import (
        queue_nightly_review,
    )

    try:
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            # Claimed durably with the work it guards (2026-10-20 review): a
            # worker restart later the same night never runs the night again.
            if not claim_scheduled_run(connection, tenant_id=tenant_id, run_name="P2_NIGHTLY_REVIEW",
                                       run_key=due, claimed_by=_WORKER_ID):
                _last_nightly_review[tenant_id] = due
                return
            queued = queue_nightly_review(connection, tenant_id=tenant_id)
            swept = queue_nightly_upload_sweep(connection, tenant_id=tenant_id)
        _last_nightly_review[tenant_id] = due
        logger.info("p2_nightly_review_queued", tenant_id=tenant_id, night=due, deliveries_reviewed=queued, **swept)
    except Exception:
        logger.warning("p2_nightly_review_failed", tenant_id=tenant_id, exc_info=True)
        return
    # With the night's review, once a night: the extended warranty / RSA dumps of the last
    # months are matched again and what Verigence shows for their Journeys is decided again
    # (2026-11-17), so a Journey whose NDC came in after the upload moves on its own. Apart
    # from the review's own transaction: a failure here never undoes the night's claim.
    try:
        from audit_core.uc03_p2_scheme_dumps import refresh_recent

        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            refreshed = refresh_recent(connection, tenant_id=tenant_id)
        if refreshed["dumps"]:
            logger.info("p2_scheme_dumps_rechecked", tenant_id=tenant_id, night=due, **refreshed)
    except Exception:
        logger.warning("p2_scheme_dumps_recheck_failed", tenant_id=tenant_id, exc_info=True)


def _settle(engine: Engine, work: WorkItem, action, *args) -> None:
    try:
        action(engine, work, *args)
    except LeaseLost:
        logger.warning(
            "p2_work_lease_lost",
            tenant_id=work.tenant_id,
            work_type=work.work_type,
            work_key=work.work_key,
        )


def run_once(engine: Engine | None = None) -> int:
    engine = engine or get_engine()
    claimed: list[WorkItem] = []
    for tenant_id in _active_tenants(engine):
        _maybe_sweep(engine, tenant_id)
        remaining = _WORKER_CONCURRENCY - len(claimed)
        if remaining > 0:
            claimed.extend(_claim_for_tenant(engine, tenant_id, remaining))
    if not claimed:
        return 0

    renewing = threading.Event()
    renewer = threading.Thread(target=_keep_leases, args=(engine, claimed, renewing), daemon=True)
    renewer.start()
    try:
        _run_claimed(engine, claimed)
    finally:
        renewing.set()
        renewer.join(timeout=5)
    _stats["processed"] += len(claimed)
    return len(claimed)


def _keep_leases(engine: Engine, items: list[WorkItem], done: threading.Event) -> None:
    """Extend the lease of items still running, so a long split or a slow DI call is not
    reclaimed (and processed twice) by another worker. Stops when the batch settles."""
    while not done.wait(_LEASE_RENEW_SECONDS):
        running = [item for item in items if item.work_id in _started_at]
        for tenant_id in {item.tenant_id for item in running}:
            try:
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    for item in (i for i in running if i.tenant_id == tenant_id):
                        connection.execute(
                            text(
                                """
                                UPDATE auditcore.p2_work_queue
                                SET lease_expires_at_utc=now() + (:lease_seconds * interval '1 second')
                                WHERE tenant_id=:tenant_id AND work_id=:work_id AND lease_token=:token
                                """
                            ),
                            {"tenant_id": tenant_id, "work_id": item.work_id, "token": item.lease_token,
                             "lease_seconds": _LEASE_SECONDS},
                        )
            except Exception as exc:  # noqa: BLE001 - renewal is best effort; expiry is the fallback
                logger.warning("p2_work_lease_renewal_failed", tenant_id=tenant_id, **exception_summary(exc))


def _settle_finished(engine: Engine, work: WorkItem, future: Future) -> None:
    started = _started_at.pop(work.work_id, None)
    duration_ms = round((time.perf_counter() - started) * 1000.0, 1) if started else None
    try:
        future.result()
    except RescheduleWork as exc:
        logger.info("p2_work_rescheduled", retry_in_seconds=exc.delay_seconds,
                    reason=redact_text(str(exc), 200), duration_ms=duration_ms, **_work_fields(work))
        _settle(engine, work, _reschedule, exc)
    except JourneyDeleted:
        logger.info("p2_work_completed", duration_ms=duration_ms, journey_deleted=True, **_work_fields(work))
    except LeaseLost:
        logger.warning("p2_work_lease_lost", duration_ms=duration_ms, **_work_fields(work))
    except Exception as exc:  # noqa: BLE001 - every failure is settled (retry/dead-letter)
        # _fail logs p2_work_retry_scheduled / p2_work_dead_lettered with the summary.
        _settle(engine, work, _fail, exc)
    else:
        logger.info("p2_work_completed", duration_ms=duration_ms, **_work_fields(work))
        _settle(engine, work, _complete)


def _run_claimed(engine: Engine, claimed: list[WorkItem]) -> None:
    with ThreadPoolExecutor(max_workers=_WORKER_CONCURRENCY) as pool:
        futures = {pool.submit(_process_in_context, engine, item): item for item in claimed}
        for future in as_completed(futures):
            _settle_finished(engine, futures[future], future)


# ---------------------------------------------------------------- continuous loop
# 2026-10-27 review of 26 Oct's "not read within 30 minutes" pages: the worker
# was restarted about every 5-10 minutes in the afternoon (each push to dev),
# and every restart left its claimed items locked for the 10-minute lease
# before anyone could pick them up; and run_once waited for the slowest item
# of a batch before claiming more. The worker now claims as soon as a slot is
# free, and on SIGTERM stops claiming, lets running items finish for a few
# seconds and releases the rest at once so the next worker takes them.
_stopping = threading.Event()
_inflight: dict[UUID, WorkItem] = {}
_inflight_lock = threading.Lock()
_DRAIN_SECONDS = float(os.environ.get("P2_WORKER_DRAIN_SECONDS", "15"))


def request_stop(*_: Any) -> None:
    """SIGTERM / SIGINT: finish what is running, take nothing new."""
    if not _stopping.is_set():
        logger.info("p2_worker_stopping", worker_id=_WORKER_ID, inflight=len(_inflight))
    _stopping.set()


def _renew_inflight_leases(engine: Engine) -> None:
    with _inflight_lock:
        running = list(_inflight.values())
    for tenant_id in {item.tenant_id for item in running}:
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                for item in (i for i in running if i.tenant_id == tenant_id):
                    connection.execute(
                        text(
                            """
                            UPDATE auditcore.p2_work_queue
                            SET lease_expires_at_utc=now() + (:lease_seconds * interval '1 second')
                            WHERE tenant_id=:tenant_id AND work_id=:work_id AND lease_token=:token
                            """
                        ),
                        {"tenant_id": tenant_id, "work_id": item.work_id, "token": item.lease_token,
                         "lease_seconds": _LEASE_SECONDS},
                    )
        except Exception as exc:  # noqa: BLE001 - renewal is best effort; expiry is the fallback
            logger.warning("p2_work_lease_renewal_failed", tenant_id=tenant_id, **exception_summary(exc))


def release_inflight_leases(engine: Engine, items: list[WorkItem] | None = None) -> int:
    """Let another worker take these items now instead of after the lease runs
    out. Safe while they still run here: whatever finishes first writes, the
    other one's write is refused by the lease token (LeaseLost)."""
    if items is None:
        with _inflight_lock:
            items = list(_inflight.values())
    released = 0
    for tenant_id in {item.tenant_id for item in items}:
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                for item in (i for i in items if i.tenant_id == tenant_id):
                    released += connection.execute(
                        text(
                            """
                            UPDATE auditcore.p2_work_queue
                            SET lease_expires_at_utc=now()
                            WHERE tenant_id=:tenant_id AND work_id=:work_id AND lease_token=:token
                              AND work_status IN ('CLAIMED','PROCESSING')
                            """
                        ),
                        {"tenant_id": tenant_id, "work_id": item.work_id, "token": item.lease_token},
                    ).rowcount or 0
        except Exception as exc:  # noqa: BLE001 - the lease expiry stays the fallback
            logger.warning("p2_work_lease_release_failed", tenant_id=tenant_id, **exception_summary(exc))
    return released


# ── the night's sleep (product owner 2026-11-13, audit_core.sleep_window) ────
# Inside the window the worker stops asking the database for work every second,
# so the database can stop and is not billed. It never leaves work undone:
#
#   * it sleeps only after a look found nothing to do -- no work waiting or
#     running and no page still being read (a Drive run that started at 9 pm
#     and is not through at 12:30 is finished first). A page that has not
#     moved for _PAGE_STUCK_SECONDS is stuck, not being read, and does not
#     keep the worker up (2 Dec 2026);
#   * the night's own runs -- nightly review, day-end sweep, data archive --
#     are due by the clock, checked without the database; when one is due the
#     worker is up, runs it and what it queued, and sleeps again;
#   * work whose retry falls inside the window is woken for at its time;
#   * once every _NIGHT_LOOK_SECONDS it is up for a short pass anyway (the
#     sweeps and the side loops each run once) and looks again: that is the
#     longest a file uploaded at night by someone allowed in waits to start.
_NIGHT_LOOK_SECONDS = float(os.environ.get("P2_NIGHT_LOOK_MINUTES", "60")) * 60
_NIGHT_UP_SECONDS = 20.0  # one pass of every loop, each time the worker is up
_NIGHT_BUSY_LOOK_SECONDS = 5.0  # with pages still being read: look again this often
_NIGHT_NAP_SECONDS = 5.0  # how often a sleeping loop checks the clock (no database)
_known_tenants: list[str] = []
_night: dict[str, float] = {"rest_until": 0.0, "up_until": 0.0, "looked_at": 0.0}


def _scheduled_run_due() -> bool:
    """Whether one of the night's own runs is due for a known Project -- by the
    clock and what this process already ran, never the database."""
    return any(
        _nightly_review_due(tenant_id) or _dayend_sweep_due(tenant_id) or _data_archive_due(tenant_id)
        or _verified_check_due(tenant_id)
        for tenant_id in _known_tenants
    )


def _night_work_due_in(engine: Engine) -> float | None:
    """Seconds until there is something to do: 0 when work is waiting or
    running or a page is still being read, the wait for the earliest retry
    otherwise, None when there is nothing at all."""
    soonest: float | None = None
    # A one-off job asked for (or still running) is work too: it is never left
    # waiting for the next hourly look (2026-11-18: a recompute queued at
    # 00:35 would otherwise wait until about 01:30).
    with engine.begin() as connection:
        set_platform_super_admin_context(connection)
        if connection.execute(text("SELECT EXISTS (SELECT 1 FROM auditcore.p2_worker_jobs "
                                   "WHERE status IN ('PENDING', 'RUNNING'))")).scalar_one():
            return 0.0
    tenants = _active_tenants(engine)
    _known_tenants[:] = tenants
    for tenant_id in tenants:
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            row = connection.execute(
                text(
                    """
                    SELECT
                      -- still being read: it moved within _PAGE_STUCK_SECONDS. A page untouched
                      -- for longer is stuck, and a stuck page does not hold the night open
                      -- (2 Dec 2026); its work, if any is due, still does (due_in below).
                      EXISTS (SELECT 1 FROM auditcore.p2_document_queue
                              WHERE tenant_id=:tenant_id AND queue_status = ANY(:reading)
                                AND updated_at_utc > now() - make_interval(secs => :stuck_seconds)) AS reading,
                      (SELECT min(CASE WHEN work_status IN ('CLAIMED','PROCESSING') THEN 0
                                       ELSE GREATEST(0, EXTRACT(EPOCH FROM
                                              COALESCE(next_attempt_at_utc, now()) - now())) END)
                       FROM auditcore.p2_work_queue
                       WHERE tenant_id=:tenant_id
                         AND work_status IN ('PENDING','RETRY_WAIT','CLAIMED','PROCESSING')) AS due_in
                    """
                ),
                {"tenant_id": tenant_id, "reading": list(_PAGE_ACTIVE_STATES),
                 "stuck_seconds": _PAGE_STUCK_SECONDS},
            ).mappings().one()
        if row["reading"]:
            return 0.0
        if row["due_in"] is not None:
            soonest = float(row["due_in"]) if soonest is None else min(soonest, float(row["due_in"]))
            if soonest <= 0:
                return 0.0
    return soonest


def _night_rest(engine: Engine, stop: threading.Event) -> bool:
    """Called with nothing in hand. True when this turn of the loop was spent
    asleep (the caller asks the database nothing); False when the worker is to
    carry on as by day."""
    if not sleep_window.in_window():
        if _night["rest_until"] or _night["up_until"] or _night["looked_at"]:
            _night.update(rest_until=0.0, up_until=0.0, looked_at=0.0)
            sleep_window.keep_awake(False)
            logger.info("p2_worker_night_over", worker_id=_WORKER_ID)
        return False
    now = time.monotonic()
    if _scheduled_run_due():
        _night.update(rest_until=0.0, up_until=now + _NIGHT_UP_SECONDS)
    if now < _night["rest_until"]:
        stop.wait(max(0.05, min(_NIGHT_NAP_SECONDS, _night["rest_until"] - now, sleep_window.seconds_until_wake())))
        return True
    if _night["rest_until"]:  # a rest just ended: up for one pass before looking again
        _night.update(rest_until=0.0, up_until=now + _NIGHT_UP_SECONDS)
    if now < _night["up_until"]:
        sleep_window.keep_awake(True)
        return False
    if _night["looked_at"] and now - _night["looked_at"] < _NIGHT_BUSY_LOOK_SECONDS:
        return False
    _night["looked_at"] = now
    try:
        due_in = _night_work_due_in(engine)
    except Exception as exc:  # noqa: BLE001 - not knowing is a reason to stay up, never to sleep
        logger.warning("p2_worker_night_look_failed", **exception_summary(exc))
        return False
    if due_in is not None and due_in <= 0:
        sleep_window.keep_awake(True)
        return False
    rest = min(_NIGHT_LOOK_SECONDS, due_in) if due_in is not None else _NIGHT_LOOK_SECONDS
    _night["rest_until"] = now + max(rest, 1.0)
    sleep_window.keep_awake(False)
    logger.info("p2_worker_asleep", worker_id=_WORKER_ID, next_look_in_seconds=round(rest),
                window_ends_in_seconds=round(sleep_window.seconds_until_wake()))
    return True


def _asleep_nap() -> bool:
    """For the loops beside the main one: True after a short wait when the
    worker is asleep (the loop skips its turn), False when it should run."""
    if not sleep_window.asleep():
        return False
    _stopping.wait(_NIGHT_NAP_SECONDS)
    return True


def _claim_free_slots(engine: Engine, free: int) -> list[WorkItem]:
    claimed: list[WorkItem] = []
    # Which Projects are live is read once a minute, not on every look for work (shared_reads,
    # 3 Dec 2026: 4,903 reads in an hour, each its own transaction). A Project made live is
    # looked at within a minute; the order is still shuffled on every look, for fairness.
    tenants = list(shared(("live-projects",), lambda: tuple(_active_tenants(engine))))
    random.shuffle(tenants)
    _known_tenants[:] = tenants
    # One look across the Projects for which of them have work waiting (4 Dec 2026), then the
    # claim only there. Each Project was asked in a transaction of its own about once a second:
    # 121,275 looks in six hours at four live Projects, one of which had work -- with their
    # wrappers a third of everything the application sent to the database.
    ready = _tenants_with_ready_work(engine) if free > 0 and tenants else None
    for tenant_id in tenants:
        _maybe_sweep(engine, tenant_id)
        remaining = free - len(claimed)
        if remaining > 0 and not _stopping.is_set() and (ready is None or tenant_id in ready):
            claimed.extend(_claim_for_tenant(engine, tenant_id, remaining))
    return claimed


_READY_WORK_SQL = text("SELECT auditcore.p2_tenants_with_ready_work()")


def _tenants_with_ready_work(engine: Engine) -> set[str] | None:
    """The Projects with an item that could be taken now (migration 0272): one statement, sent
    on its own, for all of them. None when it cannot be asked -- then every Project is looked
    at, as before, so a fault here costs calls and never work."""
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            return {str(tenant_id) for tenant_id in connection.execute(_READY_WORK_SQL).scalars()}
    except Exception as exc:  # noqa: BLE001 - the look is a saving, the claim is the work
        now = time.monotonic()
        if now - _ready_look_warned.get("at", -3600.0) >= 300:
            _ready_look_warned["at"] = now
            logger.warning("p2_worker_ready_look_failed", **exception_summary(exc))
        return None


_ready_look_warned: dict[str, float] = {}


def run_forever(engine: Engine, *, stop: threading.Event | None = None, max_idle_cycles: int | None = None) -> None:
    """Keep up to _WORKER_CONCURRENCY items running; claim the moment a slot
    frees. ``max_idle_cycles`` ends the loop after that many empty polls (tests)."""
    stop = stop or _stopping
    pool = ThreadPoolExecutor(max_workers=_WORKER_CONCURRENCY, thread_name_prefix="p2-work")
    futures: dict[Future, WorkItem] = {}
    renewer_stop = threading.Event()

    def renew() -> None:
        while not renewer_stop.wait(_LEASE_RENEW_SECONDS):
            _renew_inflight_leases(engine)

    threading.Thread(target=renew, name="lease-renewer", daemon=True).start()
    last_heartbeat = time.monotonic()
    cycles = failed_cycles = idle = 0
    try:
        while not stop.is_set():
            if not futures and _night_rest(engine, stop):
                continue
            cycles += 1
            free = _WORKER_CONCURRENCY - len(futures)
            claimed: list[WorkItem] = []
            if free > 0:
                try:
                    claimed = _claim_free_slots(engine, free)
                except Exception as exc:  # noqa: BLE001 - a database blip must not kill the worker
                    failed_cycles += 1
                    logger.error("p2_worker_cycle_failed", error_category="TECHNICAL", **exception_summary(exc))
            for item in claimed:
                with _inflight_lock:
                    _inflight[item.work_id] = item
                futures[pool.submit(_process_in_context, engine, item)] = item
            if futures:
                idle = 0
                done, _ = wait(list(futures), timeout=_POLL_SECONDS, return_when=FIRST_COMPLETED)
                for future in done:
                    item = futures.pop(future)
                    with _inflight_lock:
                        _inflight.pop(item.work_id, None)
                    _settle_finished(engine, item, future)
                    _stats["processed"] += 1
            else:
                idle += 1
                if max_idle_cycles is not None and idle >= max_idle_cycles:
                    break
                stop.wait(_POLL_SECONDS)
            if time.monotonic() - last_heartbeat >= _HEARTBEAT_SECONDS:
                logger.info("p2_worker_heartbeat", worker_id=_WORKER_ID, cycles=cycles,
                            failed_cycles=failed_cycles, processed=_stats["processed"], inflight=len(futures),
                            **_queue_depth(engine))
                last_heartbeat = time.monotonic()
                cycles = failed_cycles = 0
                _stats["processed"] = 0
    finally:
        if futures:
            # Stopping: give running items a moment, then hand the rest over.
            done, _ = wait(list(futures), timeout=_DRAIN_SECONDS)
            for future in done:
                item = futures.pop(future)
                with _inflight_lock:
                    _inflight.pop(item.work_id, None)
                _settle_finished(engine, item, future)
            released = release_inflight_leases(engine, list(futures.values()))
            logger.info("p2_worker_stopped", worker_id=_WORKER_ID, finished=len(done), released=released)
        renewer_stop.set()
        pool.shutdown(wait=False, cancel_futures=True)


_started_at: dict[UUID, float] = {}
_stats = {"processed": 0}


def _process_in_context(engine: Engine, work: WorkItem) -> None:
    """Run one item with its identifiers bound to every log line it produces (pool threads do
    not inherit context) and its correlation id sent on every outbound call."""
    _started_at[work.work_id] = time.perf_counter()
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(**_work_fields(work))
    try:
        # What the job reads of its Journey it reads once (audit_core.job_reads,
        # 2026-11-20): held only until its transaction next writes.
        job_reads.install(engine)
        # A deadlock inside a step fails the item, which is retried (uc03_db_transient).
        with work_item_scope(), job_reads.job():
            process_work(engine, work)
    finally:
        structlog.contextvars.clear_contextvars()


_HEARTBEAT_SECONDS = 300


def _queue_depth(engine: Engine) -> dict[str, Any]:
    """Waiting / running / dead-lettered items and the oldest waiting item's age, across
    tenants: a growing backlog or an old waiting item means the worker is not keeping up."""
    totals = {"queue_waiting": 0, "queue_running": 0, "queue_dead_letter_24h": 0}
    oldest: float | None = None
    try:
        for tenant_id in _active_tenants(engine):
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                row = connection.execute(
                    text(
                        """
                        SELECT
                          count(*) FILTER (WHERE work_status IN ('PENDING','RETRY_WAIT')) AS waiting,
                          count(*) FILTER (WHERE work_status IN ('CLAIMED','PROCESSING')) AS running,
                          count(*) FILTER (WHERE work_status='DEAD_LETTER'
                                             AND updated_at_utc > now() - interval '24 hours') AS dead,
                          EXTRACT(EPOCH FROM now() - min(queued_at_utc)
                                  FILTER (WHERE work_status IN ('PENDING','RETRY_WAIT')
                                          AND (next_attempt_at_utc IS NULL OR next_attempt_at_utc <= now())))
                            AS oldest_seconds
                        FROM auditcore.p2_work_queue
                        WHERE tenant_id=:tenant_id
                        """
                    ),
                    {"tenant_id": tenant_id},
                ).mappings().one()
            totals["queue_waiting"] += int(row["waiting"])
            totals["queue_running"] += int(row["running"])
            totals["queue_dead_letter_24h"] += int(row["dead"])
            if row["oldest_seconds"] is not None:
                oldest = max(oldest or 0.0, float(row["oldest_seconds"]))
    except Exception as exc:  # noqa: BLE001 - the heartbeat must never stop the worker
        return {"queue_depth_error": exception_summary(exc)["exc_type"]}
    return {**totals, "queue_oldest_ready_seconds": round(oldest) if oldest is not None else None}


def _configure_worker_observability() -> None:
    try:
        configure_logging(load_settings(), process="p2-worker")
    except SettingsError:
        # Never let logging configuration stop the worker; structlog defaults still print.
        logger.warning("p2_worker_logging_not_configured", reason_code="SETTINGS_INCOMPLETE")
    install_correlation_propagation()


def _sku_run_once(engine: Engine, tag: str) -> None:
    """A full SKU resolution run over every Journey of every active Project,
    started from outside by setting AUDIT_CORE_SKU_RUN_TAG on the worker (no
    browser session to expire part-way). Runs once per tag: a restart with
    the same tag does not run it again. Each Journey's outcome is logged
    (``sku_run_item``) and kept against the run.

    A tag starting "unresolved" leaves every pinned SKU as it is. A tag
    starting "reresolve" re-checks every SKU under the words-first rules
    (``reresolve_all_skus``, review 471 B2): a DRY RUN that writes only the
    run items and one ``sku_reresolve_item`` line per Journey (old SKU ->
    proposed SKU, basis, words, prices, the task that would be raised),
    unless the tag contains "-commit" ("reresolve-2026-10-22-commit"), which
    writes the decisions. Nothing is cleared first; a SKU a PC or Team Lead
    set is never touched."""
    from audit_core.uc03_backfill_document_sync_producers import (
        CommitNotAllowed,
        backfill_sku_resolution_for_tenant,
        check_numbers_text,
        reresolve_all_skus,
    )

    actor = f"worker:{tag}"[:120]
    for tenant_id in _active_tenants(engine):
        try:
            # A run row exists from the moment the run starts, so "a row
            # exists" used to mean "already done" -- and a run the platform
            # killed half way through (a deploy replaces the container: it
            # happened twice on 2026-10-24) was abandoned for good, while the
            # log said "already done". It is done only when it says COMPLETE;
            # anything else resumes from the Journey it reached, which is
            # exact because the run pages in a stable order
            # (created_at_utc, journey_id).
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                previous = connection.execute(
                    text(
                        """
                        SELECT r.run_id, r.status,
                               (SELECT count(*) FROM auditcore.sku_resolution_run_items i
                                 WHERE i.tenant_id = r.tenant_id AND i.run_id = r.run_id) AS done_items
                        FROM auditcore.sku_resolution_runs r
                        WHERE r.tenant_id = :t AND r.started_by_actor_id = :a
                        ORDER BY r.started_at_utc DESC
                        LIMIT 1
                        """
                    ),
                    {"t": tenant_id, "a": actor},
                ).mappings().one_or_none()
            if previous is not None and previous["status"] == "COMPLETE":
                logger.info("sku_run_already_done", tenant_id=tenant_id, tag=tag)
                continue
            resume_from = int(previous["done_items"]) if previous is not None else 0
            if previous is not None:
                logger.info("sku_run_resuming", tenant_id=tenant_id, tag=tag,
                            run_id=str(previous["run_id"]), status=previous["status"],
                            journeys_already_done=resume_from)
            result: dict[str, Any] = {}
            if tag.lower().startswith("reresolve"):
                result = reresolve_all_skus(engine, tenant_id, actor_id=actor, commit="-commit" in tag.lower())
                run_id = result.get("runId")
            else:
                offset: int | None = resume_from
                run_id = previous["run_id"] if previous is not None else None
                while offset is not None:
                    result = backfill_sku_resolution_for_tenant(
                        engine, tenant_id=tenant_id, offset=offset, limit=10, run_id=run_id, actor_id=actor,
                        # A tag starting "unresolved" leaves every pinned SKU as it is.
                        only_without_sku=tag.lower().startswith("unresolved"),
                    )
                    run_id = result["runId"]
                    offset = result["nextOffset"]
            logger.info(
                "sku_run_finished", tenant_id=tenant_id, tag=tag, run_id=str(run_id),
                journeys=result.get("journeysTotal"), with_sku_before=result.get("withSkuBefore"),
                with_sku_after=result.get("withSkuAfter"), without_sku_after=result.get("withoutSkuAfter"),
                failed=len(result.get("journeysFailed") or []),
            )
        except CommitNotAllowed as refused:
            # Nothing was written and no run row was made, so the same tag can
            # be set again once the check is done.
            logger.warning(
                "sku_run_refused", tenant_id=tenant_id, tag=tag, code=refused.detail.get("code"),
                message=(
                    f"The SKU Apply run '{tag}' was NOT run for this Project and changed nothing: "
                    f"{refused.detail['message']} {check_numbers_text(refused.detail.get('check'))} "
                    "Set a 'reresolve-...' tag without '-commit' to run the check, review it, then set the "
                    "'-commit' tag again within 24 hours."
                ).strip(),
            )
        except Exception:
            logger.warning("sku_run_failed", tenant_id=tenant_id, tag=tag, exc_info=True)


def refresh_journey_dates(engine: Engine) -> None:
    """On every worker start: fill each empty booking record's booking date
    from its booking form (uc03_booking_date), recompute each Journey's
    booking confirmation date from the receipts on file, and take back a gate-pass delivery date before the
    programme's floor. Idempotent. Each change is logged with the before and
    after and the receipts it was decided on (2026-10-20: Subrat Kumar
    Mallick showed "Booking 07 Oct 2026" while 21,000 was received on 05 Oct;
    the booking date was only recomputed when a Booking-stage receipt synced,
    so a receipt that came in another way never moved it)."""
    from audit_core.uc03_booking_confirmation_rules import (
        _minimum_booking_amount,
        evaluate_minimum_booking_payment,
    )
    from audit_core.uc03_booking_date import fill_missing_booking_dates
    from audit_core.uc03_p2_dates import programme_date_floor

    floor = programme_date_floor()
    for tenant_id in _active_tenants(engine):
        changed = 0
        try:
            # A booking record left without the booking date its booking form
            # carries gets it (2026-11-07: 208 Journeys on Mahindra Orissa
            # dropped from a booking-date export). Fills empty records and
            # repairs a date only a superseded / voided copy carries; never
            # replaces a date a person entered.
            fill_missing_booking_dates(engine, tenant_id)
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                journeys = connection.execute(
                    text("SELECT DISTINCT journey_id FROM auditcore.payments WHERE tenant_id=:t"),
                    {"t": tenant_id},
                ).scalars().all()
                minimum = _minimum_booking_amount(connection, tenant_id=tenant_id)
            for journey_id in journeys:
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    before = connection.execute(
                        text("SELECT booking_confirm_date FROM auditcore.journey_stage_states "
                             "WHERE tenant_id=:t AND journey_id=:j AND stage_code='BOOKING'"),
                        {"t": tenant_id, "j": journey_id},
                    ).scalar_one_or_none()
                    evaluate_minimum_booking_payment(connection, tenant_id=tenant_id, journey_id=journey_id,
                                                     correlation_id="refresh-journey-dates")
                    after = connection.execute(
                        text("SELECT booking_confirm_date FROM auditcore.journey_stage_states "
                             "WHERE tenant_id=:t AND journey_id=:j AND stage_code='BOOKING'"),
                        {"t": tenant_id, "j": journey_id},
                    ).scalar_one_or_none()
                    if before != after:
                        changed += 1
                        receipts = connection.execute(
                            text(
                                """
                                SELECT p.receipt_date::text AS d, p.amount::text AS a, p.receipt_number AS n,
                                       COALESCE(e.association_status, 'NO_DOCUMENT') AS s
                                FROM auditcore.payments p
                                LEFT JOIN auditcore.evidence e
                                  ON e.tenant_id=p.tenant_id AND e.journey_id=p.journey_id
                                 AND e.di_document_id=p.source_di_document_id
                                WHERE p.tenant_id=:t AND p.journey_id=:j ORDER BY p.receipt_date
                                """
                            ),
                            {"t": tenant_id, "j": journey_id},
                        ).mappings().all()
                        logger.info(
                            "booking_date_refreshed", tenant_id=tenant_id, journey_id=str(journey_id),
                            before=str(before), after=str(after), minimum=str(minimum),
                            receipts=" | ".join(f"{r['d']} {r['a']} {r['n']} {r['s']}" for r in receipts),
                        )
            if floor is not None:
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    cleared = connection.execute(
                        text(
                            """
                            UPDATE auditcore.deliveries
                            SET actual_delivered_at=NULL, updated_at_utc=now(), version_no=version_no+1
                            WHERE tenant_id=:t AND status_source='EVIDENCE'
                              AND actual_delivered_at < CAST(:floor AS date)
                            RETURNING journey_id, actual_delivered_at
                            """
                        ),
                        {"t": tenant_id, "floor": floor},
                    ).all()
                for journey_id, _ in cleared:
                    logger.info("delivery_date_before_floor_cleared", tenant_id=tenant_id, journey_id=str(journey_id))
            # Date reviews for documents still filed under an old DI key
            # (booking_docket / payment_receipt) were never raised.
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                legacy = connection.execute(
                    text("SELECT DISTINCT journey_id FROM auditcore.evidence WHERE tenant_id=:t "
                         "AND association_status='ACTIVE' AND document_type_key IN ('booking_docket','payment_receipt')"),
                    {"t": tenant_id},
                ).scalars().all()
            # The customer's name follows the KYC on file (2026-10-20).
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                all_journeys = connection.execute(
                    text("SELECT journey_id FROM auditcore.journeys WHERE tenant_id=:t"), {"t": tenant_id},
                ).scalars().all()
            renamed = 0
            for journey_id in all_journeys:
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    if sync_customer_name(connection, tenant_id=tenant_id, journey_id=journey_id) == "VERIFIED":
                        renamed += 1
                        logger.info("customer_name_refreshed", tenant_id=tenant_id, journey_id=str(journey_id))
            logger.info("customer_names_refreshed", tenant_id=tenant_id, renamed=renamed)
            # Booking dates decide which side of a duplicate pair holds the
            # booking: re-check every pair once the dates are recomputed.
            from audit_core.uc03_duplicate_booking_detection import (
                sync_duplicate_booking_detection,
            )

            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                paired = connection.execute(
                    text("SELECT DISTINCT journey_id FROM auditcore.audit_findings WHERE tenant_id=:t "
                         "AND finding_type_code='DUPLICATE_BOOKING' AND finding_status IN ('OPEN','ACKNOWLEDGED') "
                         "UNION SELECT DISTINCT CAST(split_part(rule_key, ':', 2) AS uuid) "
                         "FROM auditcore.audit_findings WHERE tenant_id=:t "
                         "AND finding_type_code='DUPLICATE_BOOKING' AND finding_status IN ('OPEN','ACKNOWLEDGED')"),
                    {"t": tenant_id},
                ).scalars().all()
            for journey_id in paired:
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    sync_duplicate_booking_detection(connection, tenant_id=tenant_id, journey_id=journey_id,
                                                     correlation_id="refresh-journey-dates")
            reviews_raised = 0
            for journey_id in legacy:
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    outcome = sync_field_review_tasks(connection, tenant_id=tenant_id, journey_id=journey_id)
                reviews_raised += int((outcome or {}).get("RAISED", 0))
            logger.info("journey_dates_refreshed", tenant_id=tenant_id, journeys=len(journeys),
                        booking_dates_changed=changed, legacy_type_journeys=len(legacy),
                        date_reviews_raised=reviews_raised)
        except Exception:
            logger.warning("journey_dates_refresh_failed", tenant_id=tenant_id, exc_info=True)


def _one_shot_target(kind: str, engine: Engine, tag: str, reports: list[str]):
    """The function and arguments of a one-off job, by kind (the variable it was
    started by until 2026-10-27, without the AUDIT_CORE_ prefix and _TAG)."""
    if kind == "DIAG_REPORTS":
        from audit_core.uc03_p2_diagnostics import run_diagnostics
        return run_diagnostics, (engine, reports)
    if kind == "VERIFIED_BOOKINGS_CHECK":
        # Verified bookings compared now (the Verified bookings page's "Check now").
        from audit_core.uc03_verified_bookings import run_verified_check
        return run_verified_check, (engine, tag, reports)
    if kind == "MASTER_RELOAD":
        from audit_core.oem_master_reload import run_master_reload
        return run_master_reload, (engine, tag)
    if kind == "SKU_RUN":
        return _sku_run_once, (engine, tag)
    if kind == "PEOPLE_NAMES":
        from audit_core.people_names import refresh_people_names
        return refresh_people_names, (engine,)
    if kind == "DUPLICATE_JOURNEY_PURGE":
        # Only the journey references listed in ``reports``, of the one tenant
        # the tag names (2026-10-31): see uc03_duplicate_journey_purge.
        from audit_core.uc03_duplicate_journey_purge import run_duplicate_journey_purge
        return run_duplicate_journey_purge, (engine, tag, reports)
    if kind == "EMPTY_JOURNEY_PURGE":
        # Journeys nothing was read for in 7 days (2026-11-15): see uc03_empty_journey_purge.
        from audit_core.uc03_empty_journey_purge import run_empty_journey_purge
        return run_empty_journey_purge, (engine, tag, reports)
    if kind == "FILE_IDENTITY_SCAN":
        # Whose each uploaded file is, for the one tenant the tag names
        # (2026-10-31): see uc03_file_identity_scan. Never deletes.
        from audit_core.uc03_file_identity_scan import run_file_identity_scan
        return run_file_identity_scan, (engine, tag, reports)
    if kind == "FILE_MOVE":
        # Files taken out of a booking go to their customer's own booking, as
        # planned in p2_file_moves (2026-11-01): see uc03_file_move. Never
        # changes or deletes the source file.
        from audit_core.uc03_file_move import run_file_move
        return run_file_move, (engine, tag, reports)
    if kind == "VEHICLE_PAPER_MOVE":
        # A paper of one vehicle scanned into another vehicle's file goes to its own
        # vehicle's booking (2026-12-03): see uc03_vehicle_paper_move. Dry run unless
        # "-commit"; the duplicate check asks for it by itself.
        from audit_core.uc03_vehicle_paper_move import run_vehicle_paper_move
        return run_vehicle_paper_move, (engine, tag, reports)
    if kind == "DELETION_UNDO":
        # A booking the system deleted is opened again from the copies of its uploaded files
        # (2026-12-05): see uc03_deletion_undo. Dry run unless "-commit".
        from audit_core.uc03_deletion_undo import run_deletion_undo
        return run_deletion_undo, (engine, tag, reports)
    if kind == "DELETED_BY_MISTAKE":
        # A booking the system deleted as a duplicate by mistake is asked for again from the
        # PC who uploaded it (2026-12-05): see uc03_deleted_by_mistake. Dry run unless "-commit".
        from audit_core.uc03_deleted_by_mistake import run_deleted_by_mistake
        return run_deleted_by_mistake, (engine, tag, reports)
    if kind == "DROP_REREAD":
        # The files of a deleted booking that came in through a drop are read again from the
        # drop's own copies (2026-12-05): see uc03_drop_reread. Dry run unless "-commit".
        from audit_core.uc03_drop_reread import run_drop_reread
        return run_drop_reread, (engine, tag, reports)
    if kind == "BULK_JOIN_UNDO":
        # Pages of several sales carried into one booking by a bulk join are taken
        # back out and the drop's files read again, one journey per sale
        # (2026-12-03): see uc03_bulk_join_undo. Dry run unless "-commit".
        from audit_core.uc03_bulk_join_undo import run_bulk_join_undo
        return run_bulk_join_undo, (engine, tag, reports)
    if kind == "FILE_MOVE_RESEND":
        # The moved files' pages that failed on our side are sent again
        # (2026-11-01): see uc03_file_move.run_file_move_resend.
        from audit_core.uc03_file_move import run_file_move_resend
        return run_file_move_resend, (engine, tag, reports)
    if kind == "OUR_SIDE_REUPLOAD":
        # Files that failed on our side are uploaded again from the stored
        # file (2026-11-02): see uc03_p2_our_side_reupload. A dry run lists them.
        from audit_core.uc03_p2_our_side_reupload import run_our_side_reupload
        return run_our_side_reupload, (engine, tag, reports)
    if kind == "FAILED_RESEND":
        # Every document that failed on our side is sent again, once: each morning
        # and when asked for (2026-11-22): see uc03_p2_failed_resend. A dry run lists them.
        from audit_core.uc03_p2_failed_resend import run_failed_resend
        return run_failed_resend, (engine, tag, reports)
    if kind == "DUPLICATE_MERGE":
        # The documents only a duplicate copy holds go to the booking kept
        # (2026-11-02), before the copy is purged: see uc03_duplicate_merge.
        from audit_core.uc03_duplicate_merge import run_duplicate_merge
        return run_duplicate_merge, (engine, tag, reports)
    if kind == "UNREAD_REREAD":
        # Documents whose read never finished are read again from their
        # stored pages (2026-11-01): see uc03_p2_unread_reread. A dry run lists them.
        from audit_core.uc03_p2_unread_reread import run_unread_reread
        return run_unread_reread, (engine, tag, _active_tenants(engine))
    if kind == "EARLIER_COPY_BACK":
        # The bookings holding a copy that comes back are recomputed
        # (2026-11-01): see uc03_p2_earlier_copy. A dry run lists them.
        from audit_core.uc03_p2_earlier_copy import run_earlier_copy_back
        return run_earlier_copy_back, (engine, tag, _active_tenants(engine))
    if kind == "BOOKING_REBUILD":
        # Bookings recomputed where a recompute would change them (2026-11-01):
        # every booking of every Project, or only the references in ``reports``.
        from audit_core.uc03_booking_rebuild import run_booking_rebuild
        return run_booking_rebuild, (engine, tag, _active_tenants(engine), reports)
    if kind == "PAGE_IMAGES":
        # A picture of up to three stored pages, returned on the job row, read
        # only (2026-11-02): see uc03_page_images.
        from audit_core.uc03_page_images import run_page_images
        return run_page_images, (engine, tag, reports)
    if kind == "PAGE_RETYPE":
        # Stored pages read again as a named type, as a PC's "Set the
        # document type" does (2026-11-02): see uc03_page_retype.
        from audit_core.uc03_page_retype import run_page_retype
        return run_page_retype, (engine, tag, reports)
    if kind == "FIELD_SET":
        # Named fields of named documents set as the system, with the trail
        # (2026-11-10): see uc03_reread_corrections.run_field_set. A dry run lists them.
        from audit_core.uc03_reread_corrections import run_field_set
        return run_field_set, (engine, tag, reports)
    if kind == "COST_SHEET_STATEMENTS":
        # Account statements filed as cost sheets before the classifier knew
        # the difference, read again as the NDC (2026-11-05): see
        # uc03_cost_sheet_statements. A dry run lists them.
        from audit_core.uc03_cost_sheet_statements import run_cost_sheet_statements
        return run_cost_sheet_statements, (engine, tag, reports)
    if kind == "STATEMENT_COPY_RESTORE":
        # The NDC and cost-sheet pages a newer page hid when the requirement
        # kept one document, brought back for the tenant the tag names
        # (2026-11-02): see uc03_statement_copy_restore. A dry run lists them.
        from audit_core.uc03_statement_copy_restore import run_statement_copy_restore
        return run_statement_copy_restore, (engine, tag, reports)
    if kind == "OWN_COPY_RESTORE":
        # A customer's own KYC copy replaced by someone else's, restored on the
        # journey references in ``reports`` only (2026-11-01).
        from audit_core.uc03_own_copy_restore import run_own_copy_restore
        return run_own_copy_restore, (engine, tag, _active_tenants(engine), reports)
    if kind == "JOURNEY_SNAPSHOT":
        # What Journey 360 shows for every booking, kept under a tag, read
        # only (2026-11-02): see uc03_journey_snapshot.
        from audit_core.uc03_journey_snapshot import run_journey_snapshot
        return run_journey_snapshot, (engine, tag, reports)
    if kind == "JOURNEY_SNAPSHOT_DIFF":
        # What changed between two snapshot tags (reports: before, after).
        from audit_core.uc03_journey_snapshot import run_journey_snapshot_diff
        return run_journey_snapshot_diff, (engine, tag, reports)
    if kind == "SKU_SET":
        # The SKU the product owner decides for a booking (2026-11-03): see
        # uc03_sku_set. A dry run unless the tag's label ends with "-commit".
        from audit_core.uc03_sku_set import run_sku_set
        return run_sku_set, (engine, tag, reports)
    if kind == "SAME_SALE_SETTLE":
        # The sales uploaded twice before the same-sale match (2026-11-12): see
        # uc03_same_sale_settle. A dry run unless the label ends with "-commit".
        from audit_core.uc03_same_sale_settle import run_same_sale_settle
        return run_same_sale_settle, (engine, tag, reports)
    if kind == "DEAL_SCRAPPAGE_REVIEW":
        # Every Journey's Deal reviewed for scrappage, RTO, FASTag and RSA
        # (product owner 2026-11-17): see uc03_deal_scrappage_review. Read-only.
        from audit_core.uc03_deal_scrappage_review import run_deal_scrappage_review
        return run_deal_scrappage_review, (engine, tag, reports)
    if kind == "GST_TRADE_NAME":
        # Sole proprietors' bookings named by the GST trade name (2026-11-25): see
        # uc03_gst_trade_name. A dry run unless the label ends with "-commit".
        from audit_core.uc03_gst_trade_name import run_gst_trade_name
        return run_gst_trade_name, (engine, tag, reports)
    if kind == "RELATIVE_NAME_FIX":
        # Bookings carrying a relative's name as the customer's (2026-12-04): see
        # uc03_relative_name_fix. A dry run unless the label ends with "-commit".
        from audit_core.uc03_relative_name_fix import run_relative_name_fix
        return run_relative_name_fix, (engine, tag, reports)
    if kind == "RULES_RERUN":
        # Every booking's checks run again after a rule changes (2026-11-03):
        # see uc03_rules_rerun. A dry run unless the label ends with "-commit".
        from audit_core.uc03_rules_rerun import run_rules_rerun
        return run_rules_rerun, (engine, tag, reports)
    if kind == "STAGE_RESETTLE":
        # Open deliveries settled again after a closure rule changes (2026-11-27): see
        # uc03_stage_resettle. A dry run unless the label ends with "-commit".
        from audit_core.uc03_stage_resettle import run_stage_resettle
        return run_stage_resettle, (engine, tag, reports)
    if kind == "DMS_REMATCH":
        # The current DMS dumps matched again after the matching changed (2026-11-18): see
        # uc03_dms_rematch. A dry run (rolled back) unless the label ends with "-commit".
        from audit_core.uc03_dms_rematch import run_dms_rematch
        return run_dms_rematch, (engine, tag, reports)
    if kind == "DMS_SKU_DISCOVERY":
        # The SKU of a booking no document names, from the DMS dump row matched to it
        # (2026-11-29): see uc03_dms_sku_discovery. A dry run unless the label ends with "-commit".
        from audit_core.uc03_dms_sku_discovery import run_dms_sku_discovery
        return run_dms_sku_discovery, (engine, tag, reports)
    if kind == "DMS_REPORT_REBUILD":
        # DMS reports already generated, counted again by the current rules and corrected in
        # place (2026-11-20): see uc03_dms_report_rebuild. A dry run unless the label ends
        # with "-commit".
        from audit_core.uc03_dms_report_rebuild import run_dms_report_rebuild
        return run_dms_report_rebuild, (engine, tag, reports)
    if kind == "BANK_RECONCILE":
        # A dealership's receipts checked against its statements after an upload, off the
        # request (2026-12-01): see uc03_p2_bank_statements.queue_reconcile. Kept as it runs.
        from audit_core.uc03_p2_bank_statements import run_bank_reconcile
        return run_bank_reconcile, (engine, tag, reports)
    if kind == "BANK_REMATCH":
        # The dealerships' current bank statements reconciled again after a reconciliation
        # rule changed (2026-11-17): see uc03_bank_rematch. A dry run (rolled back) unless the
        # label ends with "-commit".
        from audit_core.uc03_bank_rematch import run_bank_rematch
        return run_bank_rematch, (engine, tag, reports)
    if kind == "PAYMENT_RECEIPTS_ONLY":
        # The bookings on file put right after the payment receipts became the payment
        # receipts only, nothing of the NDC among them (product owner 2026-11-17): see
        # uc03_payment_receipts_only. A dry run unless the label ends with "-commit".
        from audit_core.uc03_payment_receipts_only import run_payment_receipts_only
        return run_payment_receipts_only, (engine, tag, reports)
    if kind == "LOAN_RECEIPT_RESOLVE":
        # The loan receipt of every financed booking re-resolved by the
        # no-guessing rules (2026-11-02), or only the references in
        # ``reports``: see uc03_loan_receipt_resolve. A dry run returns the report.
        from audit_core.uc03_loan_receipt_resolve import run_loan_receipt_resolve
        return run_loan_receipt_resolve, (engine, tag, _active_tenants(engine), reports)
    if kind == "STATEMENT_REREAD" and reports:
        # Only the bookings named (2026-12-02); with none, every Project's as before (below).
        from audit_core.uc03_statement_reread import run_statement_reread
        return run_statement_reread, (engine, tag, _active_tenants(engine), reports)
    per_tenant = {
        "PAGE_RESEND": ("audit_core.uc03_p2_page_resend", "run_page_resend"),
        "INVOICE_RESCAN": ("audit_core.uc03_invoice_rescan", "run_invoice_rescan"),
        "ACCOUNT_STATEMENT": ("audit_core.uc03_account_statement_rebuild", "run_account_statement_rebuild"),
        "STATEMENT_REREAD": ("audit_core.uc03_statement_reread", "run_statement_reread"),
        "INVOICE_TASK_CLEANUP": ("audit_core.uc03_invoice_task_cleanup", "run_invoice_task_cleanup"),
        "VARIANCE_AUDIT": ("audit_core.uc03_variance_audit", "run_variance_audit"),
        "INSURANCE_CODE_REPAIR": ("audit_core.uc03_insurance_code_repair", "run_insurance_code_repair"),
        "FINANCE_RULE_REPAIR": ("audit_core.uc03_finance_rule_repair", "run_finance_rule_repair"),
        "INSURANCE_SOURCE_REVIEW": ("audit_core.uc03_insurance_source_review", "run_insurance_source_review"),
        # Deal Type, Customer Type and the insurance decision of every Journey on file (2026-11-11).
        "JOURNEY_CLASSIFICATION": ("audit_core.uc03_p2_journey_classification", "run_journey_classification"),
        "INSURANCE_HYPOTHECATION_REREAD": ("audit_core.uc03_insurance_hypothecation_reread",
                                           "run_insurance_hypothecation_reread"),
        # Gate passes read again for the chassis number (gate_pass 1.1, 2026-11-16).
        "GATE_PASS_CHASSIS_REREAD": ("audit_core.uc03_gate_pass_chassis_reread", "run_gate_pass_chassis_reread"),
        "DELIVERY_ORDER_LOAN_REREAD": ("audit_core.uc03_gate_pass_chassis_reread", "run_delivery_order_loan_reread"),
        "SLASH_DASH_REREAD": ("audit_core.uc03_gate_pass_chassis_reread", "run_slash_dash_reread"),
        "WAITING_CORRECTIONS": ("audit_core.uc03_waiting_corrections", "run_waiting_corrections"),
        # The TL's information task for Reviewer corrections made before it existed (2026-11-04).
        "REVIEWER_CORRECTIONS_BACKFILL": ("audit_core.uc03_reviewer_corrections_task",
                                          "run_reviewer_corrections_backfill"),
        # Cash transactions raise no tasks (product owner, 2026-10-31).
        "CASH_TASK_CLEANUP": ("audit_core.uc03_cash_task_cleanup", "run_cash_task_cleanup"),
        # Findings follow their checks; every open finding has one task (2026-11-16).
        "FINDING_INVARIANTS": ("audit_core.uc03_finding_invariants", "run_finding_invariants"),
        # The booking form raises no tasks (product owner, 2026-11-15).
        "BOOKING_FORM_TASK_CLEANUP": ("audit_core.uc03_booking_form_task_cleanup",
                                      "run_booking_form_task_cleanup"),
        # Open tasks linking to a replaced copy of a document, refreshed onto the copy in use (2026-11-16).
        "TASK_DOCUMENT_REPOINT": ("audit_core.uc03_task_document_repoint", "run_task_document_repoint"),
        # Audit tasks that named no document, and documents the old name check
        # held out of their bookings (2026-11-01): see uc03_audit_task_cleanup.
        "AUDIT_TASK_CLEANUP": ("audit_core.uc03_audit_task_cleanup", "run_audit_task_cleanup"),
        "DISCOUNT_VARIANCE_RECOMPUTE": ("audit_core.uc03_discount_variance_recompute",
                                        "run_discount_variance_recompute"),
        "ACCESSORY_INVOICE_REPAIR": ("audit_core.uc03_accessory_invoice_repair", "run_accessory_invoice_repair"),
        # Form 21s read as invoices filed as Form 21s, and the documents they
        # set aside given back (2026-11-02): see uc03_form_21.
        "FORM_21_REFILE": ("audit_core.uc03_form_21", "run_form_21_refile"),
        # A PC's bulk upload (2026-11-03): its files placed on submit, then each journey
        # read for it joined to the customer's booking or kept: see uc03_p2_bulk_upload.
        "BULK_UPLOAD": ("audit_core.uc03_p2_bulk_upload", "run_bulk_upload"),
        "BULK_SETTLE": ("audit_core.uc03_p2_bulk_upload", "run_bulk_settle"),
        # The files waiting in the Project's Google Drive, taken (2026-11-12): see uc03_p2_drive_intake.
        "DRIVE_RUN": ("audit_core.uc03_p2_drive_intake", "run_drive_intake"),
    }
    if kind not in per_tenant:
        raise ValueError(f"unknown worker job kind {kind!r}")
    import importlib

    module, name = per_tenant[kind]
    return getattr(importlib.import_module(module), name), (engine, tag, _active_tenants(engine))


# The variables that start a one-off job when the worker starts (kept: a job
# can still be started this way, but that restarts the worker). Each runs to its
# end once per label, on one worker: run_one_shot_once.
_ONE_SHOT_VARIABLES = {
    "MASTER_RELOAD": "AUDIT_CORE_MASTER_RELOAD_TAG",
    "PAGE_RESEND": "AUDIT_CORE_PAGE_RESEND_TAG",
    "INVOICE_RESCAN": "AUDIT_CORE_INVOICE_RESCAN_TAG",
    "ACCOUNT_STATEMENT": "AUDIT_CORE_ACCOUNT_STATEMENT_TAG",
    "STATEMENT_REREAD": "AUDIT_CORE_STATEMENT_REREAD_TAG",
    "INVOICE_TASK_CLEANUP": "AUDIT_CORE_INVOICE_TASK_CLEANUP_TAG",
    "VARIANCE_AUDIT": "AUDIT_CORE_VARIANCE_AUDIT_TAG",
    "SKU_RUN": "AUDIT_CORE_SKU_RUN_TAG",
}
_JOB_POLL_SECONDS = 60
_JOB_DETAIL_MAX = 200_000
# A running job beats a heartbeat (2026-11-14): a deploy restarts the worker and the job's
# thread dies with it, and its row used to stay RUNNING for ever (a PC's drop stuck half read
# from 13 Nov). A job whose heartbeat stops for _JOB_STALE_SECONDS, or that runs past its time
# limit, is taken again when it is safe to run twice (_RESUMABLE_JOBS), up to _JOB_MAX_ATTEMPTS
# times, and is otherwise closed as interrupted so it never sits RUNNING unseen.
_JOB_HEARTBEAT_SECONDS = 30
_JOB_STALE_SECONDS = 300
_JOB_MAX_ATTEMPTS = 3
_RESUMABLE_JOBS: dict[str, int] = {"BULK_UPLOAD": 45 * 60, "BULK_SETTLE": 15 * 60, "DRIVE_RUN": 45 * 60}
_JOB_TIME_LIMIT_SECONDS = 6 * 3600


def _beat(engine: Engine, job_id: str, done: threading.Event) -> None:
    while not done.wait(_JOB_HEARTBEAT_SECONDS):
        try:
            with engine.begin() as connection:
                set_platform_super_admin_context(connection)
                connection.execute(
                    text("UPDATE auditcore.p2_worker_jobs SET heartbeat_at_utc = now() "
                         "WHERE job_id = CAST(:id AS uuid) AND status = 'RUNNING'"), {"id": job_id})
        except Exception:  # a missed beat is retried on the next one
            logger.warning("p2_worker_job_heartbeat_failed", job_id=job_id, exc_info=True)


def reclaim_stalled_jobs(engine: Engine) -> dict[str, int]:
    """Running jobs that are no longer running: a stopped heartbeat (the worker restarted) or
    past their time limit. A resumable one goes back to PENDING (its next attempt), anything
    else -- or one out of attempts -- is closed FAILED as interrupted."""
    with engine.begin() as connection:
        set_platform_super_admin_context(connection)
        rows = connection.execute(text("""
            SELECT job_id, job_kind, attempts,
                   EXTRACT(EPOCH FROM now() - COALESCE(heartbeat_at_utc, started_at_utc)) AS quiet,
                   EXTRACT(EPOCH FROM now() - started_at_utc) AS ran
            FROM auditcore.p2_worker_jobs WHERE status = 'RUNNING' FOR UPDATE SKIP LOCKED
        """)).mappings().all()
        resumed = closed = 0
        for row in rows:
            limit = _RESUMABLE_JOBS.get(row["job_kind"], _JOB_TIME_LIMIT_SECONDS)
            stale = float(row["quiet"] or 0) > _JOB_STALE_SECONDS
            overdue = float(row["ran"] or 0) > limit
            if not (stale or overdue):
                continue
            why = ("the worker stopped while it ran (a restart or deploy)" if stale
                   else f"it ran past its time limit of {limit // 60} minutes")
            hung = float(row["ran"] or 0) > _JOB_TIME_LIMIT_SECONDS
            if row["job_kind"] in _RESUMABLE_JOBS and not stale and not hung:
                # Past its time but its heartbeat still beats: it is running. Taken again now, two
                # copies would run side by side -- a Drive run's second copy would submit the bulk
                # the first is still filling (2026-11-20 review). Left to finish; only a stopped
                # heartbeat (a restart), or the hard limit (a hung job), has it taken again.
                logger.warning("p2_worker_job_overdue_but_alive", job_id=str(row["job_id"]),
                               job_kind=row["job_kind"], ran_seconds=int(float(row["ran"] or 0)))
                continue
            if row["job_kind"] in _RESUMABLE_JOBS and int(row["attempts"] or 0) < _JOB_MAX_ATTEMPTS:
                connection.execute(
                    text("UPDATE auditcore.p2_worker_jobs SET status = 'PENDING', worker_id = NULL, "
                         "heartbeat_at_utc = NULL, detail = :d WHERE job_id = :id"),
                    {"id": row["job_id"], "d": f"Taken again: {why}"})
                resumed += 1
            else:
                connection.execute(
                    text("UPDATE auditcore.p2_worker_jobs SET status = 'FAILED', finished_at_utc = now(), "
                         "detail = :d WHERE job_id = :id"),
                    {"id": row["job_id"], "d": f"Interrupted: {why}"})
                closed += 1
    if resumed or closed:
        logger.warning("p2_worker_jobs_reclaimed", resumed=resumed, closed=closed)
    return {"resumed": resumed, "closed": closed}


# A job that changes live bookings runs only after its dry run (product owner 17 Nov 2026,
# the introspection: "dry-run on live data and check a sample before applying"). A tag whose
# label ends with "-commit" is refused unless a dry run of the same kind for the same Project
# finished in the last _DRY_RUN_HOURS hours; the refusal is the job's detail.
_DRY_RUN_HOURS = 24


def dry_run_missing(connection: Connection, job: dict[str, Any]) -> str | None:
    """Why this commit job may not run (no recent dry run of it), or None."""
    tenant_id, sep, label = str(job.get("tag") or "").partition(":")
    if not sep or not label.strip().lower().endswith("-commit"):
        return None
    # The morning's own run of FAILED_RESEND (product owner 22 Nov 2026: "one job at
    # 8:15 am which handles all the failed transactions") sends with no dry run before
    # it: what it may send is fixed, and each document only once. A run a person asks
    # for still needs its dry run.
    from audit_core import uc03_p2_failed_resend as failed_resend

    if job.get("job_kind") == failed_resend.JOB and failed_resend.is_daily_tag(job.get("tag")):
        return None
    # The DMS SKU job a dump's own match queues (product owner 30 Nov 2026, asked whether it
    # needs a dry run each day: "not every time"): same rule on every dump, a SKU only where
    # none stands or a tentative one corrected, at the booking form's price. Without this the
    # job queued by every upload was refused once a day had passed since the last dry run. A
    # run a person starts still needs its dry run.
    from audit_core import uc03_dms_sku_discovery as dms_sku

    if job.get("job_kind") == dms_sku.JOB and dms_sku.is_dump_tag(job.get("tag")):
        return None
    # The move the recompute itself asks for (3 Dec 2026): a file of the customer's other sale,
    # taken out of a booking by the file identity rule, goes to a booking of its own. Nobody is
    # there to check a dry run of it, and without this the job was refused and the file stayed
    # taken out and nowhere. What it may do is fixed: only moves the recompute planned, only for
    # the booking it names, each file once, the source file never changed (uc03_file_move). A
    # FILE_MOVE a person starts still needs its dry run.
    from audit_core.uc03_p2_file_identity import is_other_booking_move_tag

    if job.get("job_kind") == "FILE_MOVE" and is_other_booking_move_tag(job.get("tag")):
        return None
    # The move of a misfiled vehicle paper the duplicate check itself asks for (product owner
    # 3 Dec 2026: the system moves it, not the Team Lead). Nobody is there to read a dry run.
    # What it may do is fixed (uc03_vehicle_paper_move): only for the booking it names, only a
    # paper whose chassis is another booking's invoiced vehicle and clearly not this booking's
    # own; the page is voided on the holder, never deleted. A run a person starts (any other
    # label, or the scan of the Project) still needs its dry run.
    from audit_core import uc03_vehicle_paper_move as vehicle_paper

    if job.get("job_kind") == vehicle_paper.JOB and vehicle_paper.is_system_move_tag(job.get("tag")):
        return None
    found = connection.execute(
        text(
            """
            SELECT 1 FROM auditcore.p2_worker_jobs
            WHERE job_kind = :kind AND status = 'DONE' AND tag LIKE :prefix
              AND lower(tag) NOT LIKE '%-commit'
              AND finished_at_utc >= now() - make_interval(hours => :hours)
            LIMIT 1
            """
        ),
        {"kind": job["job_kind"], "prefix": f"{tenant_id.strip()}:%", "hours": _DRY_RUN_HOURS},
    ).first()
    if found is not None:
        return None
    return (f"Refused: no dry run of {job['job_kind']} for this Project finished in the last {_DRY_RUN_HOURS} "
            "hours. Run it first with a label that does not end with '-commit', check its result and a "
            "sample of the bookings it names against their papers, then run the '-commit' job.")


def _run_job(engine: Engine, job: dict[str, Any]) -> None:
    job_id = str(job["job_id"])
    status, detail = "DONE", None
    done = threading.Event()
    threading.Thread(target=_beat, args=(engine, job_id, done), name="job-heartbeat", daemon=True).start()
    try:
        with engine.begin() as connection:
            set_platform_super_admin_context(connection)
            refused = dry_run_missing(connection, job)
        if refused:
            raise PermissionError(refused)
        target, args = _one_shot_target(job["job_kind"], engine, job["tag"], list(job["reports"] or []))
        logger.info("p2_worker_job_started", job_id=job_id, kind=job["job_kind"], tag=job["tag"])
        result = target(*args)
        # What a job returns is kept on its row (2026-11-02), so a dry run can
        # be read without the worker's logs.
        if result is not None:
            detail = json.dumps(result, default=str)[:_JOB_DETAIL_MAX]
    except Exception as exc:  # recorded on the job row
        status, detail = "FAILED", f"{type(exc).__name__}: {exc}"[:1000]
        logger.warning("p2_worker_job_failed", job_id=job_id, kind=job["job_kind"], exc_info=True)
    finally:
        done.set()
    with engine.begin() as connection:
        set_platform_super_admin_context(connection)
        # Only this run's row: a run taken again elsewhere after a time limit keeps its own.
        connection.execute(
            text("UPDATE auditcore.p2_worker_jobs SET status = :s, finished_at_utc = now(), detail = :d "
                 "WHERE job_id = CAST(:id AS uuid) AND COALESCE(worker_id, :w) = :w AND status = 'RUNNING'"),
            {"s": status, "d": detail, "id": job_id, "w": _WORKER_ID},
        )
    logger.info("p2_worker_job_finished", job_id=job_id, kind=job["job_kind"], status=status)


def claim_worker_jobs(engine: Engine) -> list[dict[str, Any]]:
    """Take pending one-off jobs (one worker gets each), never a second copy of a job that
    is running.

    One kind and label is one piece of work, and it runs once at a time (2 Dec 2026, found
    live). A bulk upload's settle is asked for again by every booking of the drop whose checks
    finish; a request made while the settle ran was a new pending row, and the other worker
    (or this one, on another thread) took it and settled the same drop side by side: 93
    overlapping pairs on two workers in a week, across 32 drops. Both copies carried the same
    pages and deleted the same read booking; one won and the other failed at the last step,
    after it had called Document Intelligence and the file store again -- on 2 Dec, 90 failed
    deletion attempts against 37 that completed. Now the waiting request stays waiting until
    the running copy has finished (or its heartbeat has stopped: reclaim_stalled_jobs), and of
    several waiting for one label the oldest goes first."""
    with engine.begin() as connection:
        set_platform_super_admin_context(connection)
        # One worker at a time decides, so two cannot each take a copy in the same moment.
        connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('p2-worker-jobs-claim'))"))
        return [dict(r) for r in connection.execute(text("""
            UPDATE auditcore.p2_worker_jobs SET status = 'RUNNING', started_at_utc = now(), worker_id = :w,
                   heartbeat_at_utc = now(), attempts = attempts + 1
            WHERE job_id IN (
                SELECT p.job_id FROM auditcore.p2_worker_jobs p
                WHERE p.status = 'PENDING'
                  AND NOT EXISTS (
                      SELECT 1 FROM auditcore.p2_worker_jobs r
                      WHERE r.status = 'RUNNING' AND r.job_kind = p.job_kind
                        AND r.tag IS NOT DISTINCT FROM p.tag
                        AND COALESCE(r.heartbeat_at_utc, r.started_at_utc)
                              > now() - make_interval(secs => :stale))
                  AND NOT EXISTS (
                      SELECT 1 FROM auditcore.p2_worker_jobs e
                      WHERE e.status = 'PENDING' AND e.job_kind = p.job_kind
                        AND e.tag IS NOT DISTINCT FROM p.tag
                        AND (e.requested_at_utc, e.job_id) < (p.requested_at_utc, p.job_id))
                ORDER BY p.requested_at_utc FOR UPDATE OF p SKIP LOCKED LIMIT 5)
            RETURNING job_id, job_kind, tag, reports
        """), {"w": _WORKER_ID, "stale": _JOB_STALE_SECONDS}).mappings().all()]


# A one-off job started by its variable runs to its end once per label (2 Dec 2026, hosting
# cost). The worker used to start every job whose variable was set each time it started, on
# every replica, and nothing ever unsets a variable (the deploy copies them, it never removes
# one). Found live: AUDIT_CORE_ACCOUNT_STATEMENT_TAG and AUDIT_CORE_STATEMENT_REREAD_TAG, both
# dry runs left set, ran after every deploy on both workers -- every booking's Deal sync run
# and rolled back, about 37 minutes each time, 32 complete double passes in a week, and 1,710
# log lines in two seconds (Railway dropped the excess).
#
# Now such a job is a row of p2_worker_jobs like one asked for from the Jobs page: a label
# that has finished (DONE) is not run again -- a new run takes a new label -- and while one
# worker runs it (a row RUNNING with a live heartbeat) the other leaves it alone. A run cut
# short by a deploy is closed as interrupted by reclaim_stalled_jobs and starts again at the
# next start, as before. What the job returned is kept on its row.
# MASTER_RELOAD and SKU_RUN keep their own once-per-label record (a Project a commit run
# rolled back is loaded again under the same label) and are started as before.
_ONE_SHOT_OWN_RECORD = frozenset({"MASTER_RELOAD", "SKU_RUN"})
_ONE_SHOT_REQUESTED_BY = "worker-variable"
_ONE_SHOT_TAG_MAX = 160  # p2_worker_jobs.tag
# A worker that finds the job running elsewhere looks again once that run's heartbeat would be
# stale. Found live the day this went in: the replica running the account statement job was
# restarted 24 minutes into it; three seconds later its own new start found its old row still
# "running" (the heartbeat was seconds old), left the job alone, and nothing ran it again until
# the next start. Now it looks again and takes the job up once the old run is known to be gone;
# with the other worker really running it, the look ends when that run is DONE.
_ONE_SHOT_LOOK_AGAIN_SECONDS = _JOB_STALE_SECONDS + 30


def claim_one_shot(engine: Engine, kind: str, tag: str) -> tuple[str, str | None]:
    """("CLAIMED", job_id) when this worker is to run the job now; ("ALREADY_DONE", None) when
    the label has finished before; ("RUNNING_ELSEWHERE", None) while another worker runs it."""
    with engine.begin() as connection:
        set_platform_super_admin_context(connection)
        # One worker at a time decides (both replicas start within the same second).
        connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                           {"key": f"p2-one-shot:{kind}:{tag}"})
        state = connection.execute(
            text(
                """
                SELECT bool_or(status = 'DONE') AS done,
                       bool_or(status = 'RUNNING' AND COALESCE(heartbeat_at_utc, started_at_utc)
                                 > now() - make_interval(secs => :stale)) AS running
                FROM auditcore.p2_worker_jobs WHERE job_kind = :kind AND tag = :tag
                """
            ),
            {"kind": kind, "tag": tag, "stale": _JOB_STALE_SECONDS},
        ).mappings().one()
        if state["done"]:
            return "ALREADY_DONE", None
        if state["running"]:
            return "RUNNING_ELSEWHERE", None
        job_id = connection.execute(
            text(
                """
                INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, status, requested_by, started_at_utc,
                                                     worker_id, heartbeat_at_utc, attempts)
                VALUES (:kind, :tag, 'RUNNING', :by, now(), :worker, now(), 1)
                RETURNING job_id
                """
            ),
            {"kind": kind, "tag": tag, "by": _ONE_SHOT_REQUESTED_BY, "worker": _WORKER_ID},
        ).scalar_one()
    return "CLAIMED", str(job_id)


def run_one_shot_once(engine: Engine, kind: str, tag: str, *, look_again: bool = True) -> str:
    """Run the one-off job a variable asks for, unless its label has already finished or
    another worker is running it. While it runs elsewhere this worker looks again
    (``look_again``) until that run is DONE or is known to have stopped, and then takes the
    job up. Returns what was done."""
    if kind in _ONE_SHOT_OWN_RECORD or len(tag) > _ONE_SHOT_TAG_MAX:
        target, args = _one_shot_target(kind, engine, tag, [])
        target(*args)
        return "RAN"
    told = False
    while True:
        try:
            outcome, job_id = claim_one_shot(engine, kind, tag)
        except Exception:  # not knowing is not a reason to run a whole Project's job again
            logger.warning("p2_one_shot_claim_failed", kind=kind, tag=tag, exc_info=True)
            return "NOT_CLAIMED"
        if outcome != "RUNNING_ELSEWHERE":
            break
        if not told:
            told = True
            logger.info("p2_one_shot_running_elsewhere", kind=kind, tag=tag)
        if not look_again or _stopping.wait(_ONE_SHOT_LOOK_AGAIN_SECONDS):
            return outcome
    if job_id is None:
        logger.info("p2_one_shot_already_done", kind=kind, tag=tag)
        return outcome
    status, detail = "DONE", None
    done = threading.Event()
    threading.Thread(target=_beat, args=(engine, job_id, done), name="job-heartbeat", daemon=True).start()
    logger.info("p2_one_shot_started", job_id=job_id, kind=kind, tag=tag)
    try:
        target, args = _one_shot_target(kind, engine, tag, [])
        result = target(*args)
        if result is not None:
            detail = json.dumps(result, default=str)[:_JOB_DETAIL_MAX]
    except Exception as exc:  # recorded on the row; not DONE, so the next start tries again
        status, detail = "FAILED", f"{type(exc).__name__}: {exc}"[:1000]
        logger.warning("p2_one_shot_failed", job_id=job_id, kind=kind, tag=tag, exc_info=True)
    finally:
        done.set()
    with engine.begin() as connection:
        set_platform_super_admin_context(connection)
        connection.execute(
            text("UPDATE auditcore.p2_worker_jobs SET status = :s, finished_at_utc = now(), detail = :d "
                 "WHERE job_id = CAST(:id AS uuid) AND status = 'RUNNING'"),
            {"s": status, "d": detail, "id": job_id},
        )
    logger.info("p2_one_shot_finished", job_id=job_id, kind=kind, tag=tag, status=status)
    return status


def _watch_worker_jobs(engine: Engine) -> None:
    """One-off jobs requested as rows of p2_worker_jobs (2026-10-27), so a job
    never needs a restart of the worker."""
    while not _stopping.is_set():
        if _asleep_nap():
            continue
        try:
            reclaim_stalled_jobs(engine)
        except Exception:
            logger.warning("p2_worker_jobs_reclaim_failed", exc_info=True)
        try:
            for job in claim_worker_jobs(engine):
                threading.Thread(target=_run_job, args=(engine, job), name=f"job-{job['job_kind'].lower()}",
                                 daemon=True).start()
        except Exception:  # e.g. the table not migrated yet; try again later
            logger.warning("p2_worker_jobs_poll_failed", exc_info=True)
        _stopping.wait(_JOB_POLL_SECONDS)


_EXPORT_POLL_SECONDS = 15


def _build_journey_exports(engine: Engine) -> None:
    """Journey exports to Excel asked for by Team Leads and above (2026-11-06),
    built one after another on their own thread, so the document work never
    waits on them (uc03_p2_journey_export)."""
    from audit_core.uc03_p2_journey_export import run_pending_exports

    while not _stopping.is_set():
        if _asleep_nap():
            continue
        try:
            run_pending_exports(engine, _active_tenants(engine), _WORKER_ID)
        except Exception:  # e.g. the table not migrated yet; try again later
            logger.warning("journey_exports_poll_failed", exc_info=True)
        _stopping.wait(_EXPORT_POLL_SECONDS)


_NAMES_REFRESH_SECONDS = 6 * 3600


def _refresh_names_every(engine: Engine) -> None:
    """People's names from Security, at start and every six hours (2026-10-27).
    Also ends the roles of people HR reports as gone once their last day is
    over (2026-11-09): a leaving date set ahead takes effect here."""
    from audit_core.people_employment import end_leaver_roles_quietly
    from audit_core.people_names import refresh_people_names

    while not _stopping.is_set():
        if _asleep_nap():
            continue
        refresh_people_names(engine)
        end_leaver_roles_quietly(engine)
        _stopping.wait(_NAMES_REFRESH_SECONDS)


_REREAD_CORRECTIONS_SECONDS = 180


def _settle_reread_corrections_every(engine: Engine) -> None:
    """Corrections a person made before a page was read again: carried to the
    new reading or listed for the PC once it is ready (2026-11-10, uc03_reread_corrections)."""
    from audit_core.uc03_reread_corrections import settle

    while not _stopping.is_set():
        if _asleep_nap():
            continue
        try:
            settle(engine, _active_tenants(engine))
        except Exception:  # e.g. the table not migrated yet; try again later
            logger.warning("reread_corrections_round_failed", exc_info=True)
        _stopping.wait(_REREAD_CORRECTIONS_SECONDS)


_COST_SHEET_SWEEP_SECONDS = 3600


def _sweep_cost_sheet_statements_every(engine: Engine) -> None:
    """Every hour, for every live Project: a dealer's statement still filed as a
    cost sheet is read again as the NDC, and a cost sheet read before its title
    was is read again first (2026-11-10, uc03_cost_sheet_statements). The
    classifier files most statements as the NDC since 3 Nov, but not all: on
    10 Nov two Utkal Vehicle Account Statements uploaded that day were read as
    cost sheets, and a one-off job cannot catch what comes later.

    Then every booking still holding a quotation as its cost sheet is
    recomputed, which sets the quotation aside (2026-11-25, uc03_quotation)."""
    from audit_core.uc03_cost_sheet_statements import run_cost_sheet_statements
    from audit_core.uc03_quotation import request_quotation_recomputes

    _stopping.wait(300)  # let the worker settle after a start
    while not _stopping.is_set():
        if _asleep_nap():
            continue
        for tenant_id in _active_tenants(engine):
            try:
                run_cost_sheet_statements(engine, f"{tenant_id}:hourly-sweep-commit", [])
            except Exception:
                logger.warning("cost_sheet_statements_sweep_failed", tenant_id=tenant_id, exc_info=True)
            try:
                request_quotation_recomputes(engine, tenant_id)
            except Exception:
                logger.warning("quotation_sweep_failed", tenant_id=tenant_id, exc_info=True)
        _stopping.wait(_COST_SHEET_SWEEP_SECONDS)


_DRIVE_ROUND_SECONDS = 300


def _drive_every(engine: Engine) -> None:
    """Every five minutes, a clock for the Drive intake (uc03_p2_drive_intake.drive_round): the
    daily run is asked for at each Project's time, and what the reading decided is brought back
    from Verigence's own records. Drive itself is looked at only in a run (2026-11-13).
    Nothing is done while Google Drive is not set up."""
    from audit_core.uc03_p2_drive_intake import drive_round

    _stopping.wait(120)  # let the worker settle after a start
    while not _stopping.is_set():
        if _asleep_nap():
            continue
        try:
            drive_round(engine, _active_tenants(engine), worker_id=_WORKER_ID)
        except Exception:  # e.g. the tables not migrated yet; try again later
            logger.warning("p2_drive_round_failed", exc_info=True)
        _stopping.wait(_DRIVE_ROUND_SECONDS)


def main() -> None:
    _configure_worker_observability()
    # Before any work thread exists: they share two allocator arenas instead of one each, so
    # memory they free can be handed back (hosting cost, 7 Dec 2026).
    memory_release.limit_arenas()
    engine = get_engine()
    threading.Thread(target=refresh_journey_dates, args=(engine,), name="journey-dates", daemon=True).start()
    diag_reports = [r.strip() for r in os.environ.get("AUDIT_CORE_DIAG_REPORTS", "").split(",") if r.strip()]
    if diag_reports:
        target, args = _one_shot_target("DIAG_REPORTS", engine, "", diag_reports)
        threading.Thread(target=target, args=args, name="diagnostics", daemon=True).start()
    for kind, variable in _ONE_SHOT_VARIABLES.items():
        tag = os.environ.get(variable, "").strip()
        if tag:
            # Once per label, on one worker (run_one_shot_once): a variable left set does not
            # run its job again after every deploy.
            threading.Thread(target=run_one_shot_once, args=(engine, kind, tag),
                             name=kind.lower().replace("_", "-"), daemon=True).start()
    threading.Thread(target=_watch_worker_jobs, args=(engine,), name="worker-jobs", daemon=True).start()
    threading.Thread(target=_refresh_names_every, args=(engine,), name="people-names", daemon=True).start()
    threading.Thread(target=_build_journey_exports, args=(engine,), name="journey-exports", daemon=True).start()
    threading.Thread(target=_settle_reread_corrections_every, args=(engine,), name="reread-corrections",
                     daemon=True).start()
    threading.Thread(target=_sweep_cost_sheet_statements_every, args=(engine,), name="cost-sheet-statements",
                     daemon=True).start()
    threading.Thread(target=_drive_every, args=(engine,), name="drive-intake", daemon=True).start()
    # Memory the work has finished with goes back to the machine (hosting cost, 6 Dec 2026).
    memory_release.start(_stopping)
    # Whether Verigence is shut is Security's to say (the System shutdown tab), once a minute.
    system_switch.start(_stopping)
    logger.info(
        "p2_worker_started",
        worker_id=_WORKER_ID,
        concurrency=_WORKER_CONCURRENCY,
        per_journey_concurrency=_PER_JOURNEY_CONCURRENCY,
    )
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    # Boot row and a beat a minute for the SuperAdmin System Health page (2026-10-27);
    # the stop stamp is written once run_forever has drained.
    heartbeat_stop = threading.Event()
    heartbeat = start_heartbeat_thread(engine, "verigence-p2-worker", heartbeat_stop)
    try:
        run_forever(engine)
    finally:
        heartbeat_stop.set()
        heartbeat.join(timeout=10)


if __name__ == "__main__":
    main()
