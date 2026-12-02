"""Read the account statements again, once (2026-10-26).

customer_ledger 1.1 added the statement's printed net value ("Net Value" in
the ledger's total row). The statements read before it have none, so the
receipts-against-statement check skips them. Document Intelligence has been
taught to read an already-read document again on request (reprocess force);
this asks it to, for the statements that need it, and copies the new reading
into Audit Core.

Only a statement form with no printed net value is picked. A statement is
left alone, and listed by Journey, when
- a person corrected one of its values here (the copy would overwrite it),
- its stage's documents are marked reviewed (a re-copy would undo the
  figures the review attests to), or
- its page is not settled (still being read).
Document Intelligence refuses, too, a document a person verified or
corrected there (``has_corrections``).

A tag containing "-misread-" picks, instead, the statements whose ex-showroom is
implausible against the price book (see ex_showroom_implausible), printed net
value or not, and reports after a commit how many still are.

A tag containing "-norows-" picks, instead, the statements of which Document
Intelligence read none of the rows -- only the totals (2026-11-04: 20 bookings,
Utkal's "FINAL VEHICLE ACCOUNTS STATEMENT" among them, whose Deal then fell
back to the invoice). The same safeguards hold.

A tag containing "-addsup-" picks, instead, the statement forms whose rows do
not add up to a total they print (2026-11-05, uc03_statement_totals), and
reports after a commit how many still do not. A new reading is kept only when
it adds up at least as well as the one it replaces; otherwise the copy's
previous reading is put back and its NDC synced again (live 5 Nov: of 122
copies read again, 19 came back further from their printed totals).

A tag containing "-csaddsup-" picks, instead, the cost sheets whose rows do not
add up to their on-road total, with the same rule: a new reading is kept only
when it adds up at least as well.

A tag containing "-costsheet-" picks, instead, the cost sheets read before
cost_sheet schema 1.1, which reads every priced row and the printed title
(2026-11-05): no rows and no title yet. The same safeguards hold.

A tag containing "-slashdash-" picks, instead, the statements with an amount of Rs 1,000
or more ending in 001 -- the '/-' written after a round amount read as a 1 (2026-11-17:
UTK-SB-261030-009's Scheme Discount 30,001, Exchange Loyalty 20,001, Other Discount 70,001
against the cost sheet's 30,000; read before customer_ledger was told, 2026-11-06, to
ignore a trailing '/-'). The same safeguards hold.

A tag containing "-copy-" does not ask DI again: it only copies the pages DI
has already read (after a worker restart cut a run short).

With booking references given (the job's ``reports``), only their statements are read
again; the others that would have been picked are counted SKIP_NOT_NAMED (2026-12-02).

Started from outside with AUDIT_CORE_STATEMENT_REREAD_TAG on the worker. A DRY
RUN (one ``statement_reread_item`` log line per statement, nothing asked)
unless the tag ends with "-commit". On commit each picked statement is asked
for, then polled until Document Intelligence has finished, and the document is
synced into the Journey's fields. The Deal is
then set from the statements by the account-statement rebuild
(AUDIT_CORE_ACCOUNT_STATEMENT_TAG), which is run separately. Safe to run
again: a statement that has its printed net value is no longer picked.
"""
from __future__ import annotations

import json
import os
import time
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import Engine, text
from sqlalchemy.engine import Connection

from audit_core.db import set_tenant_context
from audit_core.di_capture_v2_client import DiCaptureV2Error
from audit_core.uc03_account_statement import (
    ACCOUNT_STATEMENT_TYPE,
    COST_SHEET_TYPE,
    KIND_FORM,
    line_rows,
    load_ledger_documents,
    read_statement,
    statement_kind,
    statement_total,
)
from audit_core.uc03_deal_source_policy import account_statement_is_source_of_truth
from audit_core.uc03_statement_totals import (
    cost_sheet_differences,
    cost_sheet_error,
    reading_error,
    statement_differences,
)

logger = structlog.get_logger(__name__)

_WAIT_SECONDS = int(os.environ.get("AUDIT_CORE_STATEMENT_REREAD_WAIT_SECONDS", "2400"))
_POLL_SECONDS = int(os.environ.get("AUDIT_CORE_STATEMENT_REREAD_POLL_SECONDS", "15"))
# DI's listing does not say that a PROCESSED document has a new reading queued
# (nextAttemptAtUtc is set only for a failing one), so a statement is copied
# only after this long since the request: DI read each one in about ten seconds
# on DEV (2026-10-26).
_SETTLE_SECONDS = int(os.environ.get("AUDIT_CORE_STATEMENT_REREAD_SETTLE_SECONDS", "300"))
_SETTLED_PAGE_STATES = ("READY", "NEEDS_REVIEW")
# A statement's ex-showroom this many times above or below the price book's is
# a misreading, not a price: no dealer sells at a third or at three times the
# list price, and a slipped decimal or digit is ten times off (2026-10-26:
# 98,65,000 read for 9,86,500).
_IMPLAUSIBLE_RATIO = Decimal(3)


def ex_showroom_implausible(ex_showroom: Decimal | None, book: list[Decimal]) -> bool:
    """True when the statement's ex-showroom is far from every price the book
    holds for the Journey's SKU. False when either is missing: nothing to
    compare, so nothing is claimed."""
    if ex_showroom is None or not book:
        return False
    return all(not (b / _IMPLAUSIBLE_RATIO <= ex_showroom <= b * _IMPLAUSIBLE_RATIO) for b in book if b > 0)


def _page(connection: Connection, tenant_id: str, journey_id: UUID, di_document_id: Any) -> dict[str, Any] | None:
    row = connection.execute(
        text(
            """
            SELECT queue_id, queue_status FROM auditcore.p2_document_queue
            WHERE tenant_id=:t AND journey_id=:j AND di_document_id=:d
            ORDER BY created_at_utc DESC LIMIT 1
            """
        ),
        {"t": tenant_id, "j": journey_id, "d": di_document_id},
    ).mappings().one_or_none()
    return dict(row) if row else None


def _corrected_fields(connection: Connection, tenant_id: str, journey_id: UUID, di_document_id: Any) -> int:
    return int(connection.execute(
        text(
            """
            SELECT count(*) FROM auditcore.journey_document_extracted_fields
            WHERE tenant_id=:t AND journey_id=:j AND di_document_id=:d
              AND (is_modified OR modified_value IS NOT NULL)
            """
        ),
        {"t": tenant_id, "j": journey_id, "d": di_document_id},
    ).scalar() or 0)


def slash_dash_amounts(fields: dict[str, Any]) -> list[Decimal]:
    """The statement's amounts of Rs 1,000 or more that end in 001 (a written '/-' read as 1)."""
    found: list[Decimal] = []
    for key in ("discount_details", "line_items"):
        value = fields.get(key)
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                continue
        for row in value if isinstance(value, list) else []:
            if not isinstance(row, dict):
                continue
            for name in ("amount", "credit_amount"):  # not charges: the price book ends in 001 too
                try:
                    amount = Decimal(str(row.get(name)))
                except (ArithmeticError, ValueError):
                    continue
                if amount >= 1000 and amount % 1000 == 1:
                    found.append(amount)
    return found


def statement_items(connection: Connection, tenant_id: str, *, misread: bool = False,
                    no_rows: bool = False, adds_up: bool = False, cost_sheets: bool = False,
                    cost_adds_up: bool = False, slash_dash: bool = False) -> list[dict[str, Any]]:
    """Every customer_ledger statement of the tenant, with whether it needs
    reading again and why not when it is left alone. ``misread`` picks the
    statements whose ex-showroom is implausible against the price book instead
    of those with no printed net value."""
    from audit_core.uc03_account_statement_rebuild import book_ex_showroom
    from audit_core.uc03_p2_reviewer import page_stage_code, stage_is_reviewed

    if cost_adds_up:
        cost_sheets = True
    journeys = connection.execute(
        text(
            """
            SELECT DISTINCT e.journey_id, j.journey_reference
            FROM auditcore.evidence e
            JOIN auditcore.journeys j ON j.tenant_id=e.tenant_id AND j.journey_id=e.journey_id
            WHERE e.tenant_id=:t AND e.association_status='ACTIVE' AND e.document_type_key=:type
            ORDER BY j.journey_reference
            """
        ),
        {"t": tenant_id, "type": COST_SHEET_TYPE if cost_sheets else ACCOUNT_STATEMENT_TYPE},
    ).mappings().all()
    items: list[dict[str, Any]] = []
    for journey in journeys:
        journey_id = UUID(str(journey["journey_id"]))
        for document in load_ledger_documents(connection, tenant_id=tenant_id, journey_id=journey_id,
                                              document_type=COST_SHEET_TYPE if cost_sheets else ACCOUNT_STATEMENT_TYPE):
            rows = line_rows(document["fields"].get("line_items"))
            kind = statement_kind(rows)
            read = read_statement(rows) if kind == KIND_FORM else None
            has_total = bool(read) and statement_total(document["fields"], read) is not None
            implausible = bool(read) and ex_showroom_implausible(
                read.components.get("ex_showroom_price"), book_ex_showroom(connection, tenant_id, journey_id))
            di_document_id = document["documentId"]
            page = _page(connection, tenant_id, journey_id, di_document_id)
            stage = page_stage_code(connection, tenant_id=tenant_id, journey_id=journey_id,
                                    di_document_id=UUID(str(di_document_id)))
            corrected = _corrected_fields(connection, tenant_id, journey_id, di_document_id)
            reviewed = bool(stage) and stage_is_reviewed(
                connection, tenant_id=tenant_id, journey_id=journey_id, stage_code=stage)
            differences = (cost_sheet_differences(document["fields"]) if cost_adds_up
                           else statement_differences(document["fields"]) if adds_up else None)
            if cost_adds_up:
                adds_up = True
            if cost_sheets or no_rows or adds_up or slash_dash:
                if slash_dash and not slash_dash_amounts(document["fields"]):
                    decision = "SKIP_NO_SLASH_DASH_AMOUNT"
                elif cost_sheets and not cost_adds_up and (rows or document["fields"].get("document_title")):
                    decision = "SKIP_READ_SINCE_1_1"
                elif no_rows and rows:
                    decision = "SKIP_HAS_ROWS"
                elif adds_up and not differences:
                    decision = "SKIP_ADDS_UP" if differences is not None else "SKIP_NOT_JUDGED"
                elif page is None or stage is None:
                    decision = "SKIP_PAGE_UNKNOWN"
                elif page["queue_status"] not in _SETTLED_PAGE_STATES:
                    decision = "SKIP_PAGE_NOT_SETTLED"
                elif corrected:
                    decision = "SKIP_CORRECTED_BY_A_PERSON"
                elif reviewed:
                    decision = "SKIP_STAGE_REVIEWED"
                else:
                    decision = "REREAD"
            elif kind != KIND_FORM:
                decision = "SKIP_NOT_A_STATEMENT_FORM"
            elif misread and not implausible:
                decision = "SKIP_EX_SHOWROOM_PLAUSIBLE"
            elif has_total and not misread:
                decision = "SKIP_HAS_PRINTED_TOTAL"
            elif page is None or stage is None:
                decision = "SKIP_PAGE_UNKNOWN"
            elif page["queue_status"] not in _SETTLED_PAGE_STATES:
                decision = "SKIP_PAGE_NOT_SETTLED"
            elif corrected:
                decision = "SKIP_CORRECTED_BY_A_PERSON"
            elif reviewed:
                decision = "SKIP_STAGE_REVIEWED"
            else:
                decision = "REREAD"
            items.append({
                "journeyId": journey_id, "journeyReference": journey["journey_reference"],
                "diDocumentId": di_document_id, "queueId": page["queue_id"] if page else None,
                "queueStatus": page["queue_status"] if page else None, "stage": stage, "kind": kind,
                "documentType": COST_SHEET_TYPE if cost_sheets else ACCOUNT_STATEMENT_TYPE,
                "rows": len(rows), "hasPrintedTotal": has_total, "addsUp": None if differences is None else not differences, "exShowroomImplausible": implausible, "correctedFields": corrected, "stageReviewed": reviewed,
                "decision": decision,
            })
    return items


def _di_status(v2: Any, *, token: str, tenant_id: str, context_ref: str, di_document_id: str) -> dict[str, Any] | None:
    """The document's listing entry. The stage a statement belongs to is not
    always the phase it was uploaded in, so both phases are looked at."""
    for phase in ("BOOKING", "DELIVERY"):
        listing = v2.list_documents(token=token, tenant_id=tenant_id, external_context_ref=context_ref, phase=phase)
        for item in listing.get("documents") or []:
            if str(item.get("documentId")) == di_document_id:
                return item
    return None


def _copy_into_audit_core(engine: Engine, tenant_id: str, item: dict[str, Any], tag: str) -> None:
    """Copy what Document Intelligence now holds for the statement into the
    Journey's fields: the document sync itself (the one a link callback runs),
    not the page reconcile, whose copy step leaves a page alone once it holds
    any value and so never writes the new reading."""
    from audit_core.uc03_confidence_review_policy import (
        _prefetch_document_for_sync,
        _sync_booking_document_once,
    )
    from audit_core.uc03_document_capture_v2 import (
        get_di_client,
        get_security_oauth_client,
    )
    from audit_core.uc03_p2_runtime import record_activity

    security, di = get_security_oauth_client(), get_di_client()
    document_id = UUID(str(item["diDocumentId"]))
    prefetched = _prefetch_document_for_sync(
        engine, tenant_id=tenant_id, journey_id=item["journeyId"], document_id=document_id,
        security_client=security, di_client=di)
    if prefetched is None:
        raise RuntimeError("the statement's evidence link is no longer active")
    _sync_booking_document_once(
        engine, tenant_id=tenant_id, journey_id=item["journeyId"], document_id=document_id,
        service_id="p2-worker", stage_code=str(item["stage"]).upper(),
        security_client=security, di_client=di, prefetched=prefetched)
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        record_activity(
            connection, tenant_id=tenant_id, journey_id=item["journeyId"], event_type="PAGE_RESYNC_REQUESTED",
            subject_type="DOCUMENT_PAGE", subject_id=str(item["queueId"]),
            details={"by": f"system:{tag}", "stageCode": item["stage"], "reason": "STATEMENT_REREAD"},
            correlation_id=f"statement-reread:{tag}",
        )


def _stored_fields(engine: Engine, tenant_id: str, item: dict[str, Any]) -> list[dict[str, Any]]:
    """The copy's fields as Document Intelligence's reading left them (a
    person's correction is never among those put back)."""
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        return [dict(r) for r in connection.execute(
            text(
                """
                SELECT field_key, stage_code, effective_value, extracted_value
                FROM auditcore.journey_document_extracted_fields
                WHERE tenant_id=:t AND journey_id=:j AND di_document_id=:d
                  AND NOT is_modified AND modified_value IS NULL
                """
            ),
            {"t": tenant_id, "j": item["journeyId"], "d": item["diDocumentId"]},
        ).mappings().all()]


def _error_of(rows: list[dict[str, Any]], document_type: str = ACCOUNT_STATEMENT_TYPE) -> Decimal | None:
    fields = {str(r["field_key"]): r["effective_value"] for r in rows}
    return cost_sheet_error(fields) if document_type == COST_SHEET_TYPE else reading_error(fields)


def _keep_the_better(engine: Engine, tenant_id: str, item: dict[str, Any], before: list[dict[str, Any]],
                     tag: str) -> bool:
    """After a copy: when the new reading is further from the printed totals
    than the one it replaced, put the previous one back. True when it did."""
    from audit_core.uc03_account_statement import sync_if_source_of_truth

    kind = item.get("documentType", ACCOUNT_STATEMENT_TYPE)
    old_error, new_error = _error_of(before, kind), _error_of(_stored_fields(engine, tenant_id, item), kind)
    if old_error is None or (new_error is not None and new_error <= old_error):
        return False
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        for row in before:
            connection.execute(
                text(
                    """
                    UPDATE auditcore.journey_document_extracted_fields
                    SET effective_value=CAST(:v AS jsonb), extracted_value=CAST(:x AS jsonb), updated_at_utc=now()
                    WHERE tenant_id=:t AND journey_id=:j AND di_document_id=:d AND field_key=:k AND stage_code=:s
                      AND NOT is_modified AND modified_value IS NULL
                    """
                ),
                {"v": json.dumps(row["effective_value"]), "x": json.dumps(row["extracted_value"]), "t": tenant_id,
                 "j": item["journeyId"], "d": item["diDocumentId"], "k": row["field_key"], "s": row["stage_code"]},
            )
        sync_if_source_of_truth(connection, tenant_id=tenant_id, journey_id=item["journeyId"],
                                stage_code=str(item["stage"]).upper(), correlation_id=f"statement-reread:{tag}")
    logger.info("statement_reread_kept_previous", tag=tag, tenant_id=tenant_id, journey=item["journeyReference"],
                di_document_id=str(item["diDocumentId"]), previous_error=str(old_error), new_error=str(new_error))
    return True


def _reread(engine: Engine, tenant_id: str, items: list[dict[str, Any]], tag: str, *, ask: bool = True,
            keep_better: bool = False) -> dict[str, int]:
    from audit_core.uc03_document_capture_v2 import (
        _DI_AUDIENCE,
        _ensure_di_context,
        get_di_capture_v2_client,
        get_di_client,
        get_security_oauth_client,
    )

    security, di, v2 = get_security_oauth_client(), get_di_client(), get_di_capture_v2_client()
    counts = {"asked": 0, "refused": 0, "finished": 0, "failed": 0, "timed_out": 0, "kept_previous": 0}
    before: dict[str, list[dict[str, Any]]] = {}
    pending: list[dict[str, Any]] = []
    for item in items:
        try:
            security.get_service_token(audience=_DI_AUDIENCE)
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                context_ref, token = _ensure_di_context(
                    connection=connection, engine=engine, tenant_id=tenant_id,
                    journey_id=item["journeyId"], security_client=security, di_client=di)
            if keep_better:
                before[str(item["diDocumentId"])] = _stored_fields(engine, tenant_id, item)
            if not ask:
                # "-copy-" tag: DI already read these; only copy what it holds.
                pending.append({**item, "contextRef": context_ref})
                continue
            outcome = v2.reprocess_document(
                token=token, tenant_id=tenant_id, external_context_ref=context_ref,
                document_id=str(item["diDocumentId"]), force=True)
        except (DiCaptureV2Error, RuntimeError):
            counts["failed"] += 1
            logger.warning("statement_reread_request_failed", tag=tag, tenant_id=tenant_id,
                           journey=item["journeyReference"], exc_info=True)
            continue
        result = str(outcome.get("outcome") or "")
        logger.info("statement_reread_requested", tag=tag, tenant_id=tenant_id, journey=item["journeyReference"],
                    di_document_id=str(item["diDocumentId"]), di_outcome=result,
                    processing_job_id=outcome.get("processingJobId"))
        if result in ("queued", "in_progress"):
            counts["asked"] += 1
            pending.append({**item, "contextRef": context_ref})
        else:
            counts["refused"] += 1
    started = time.monotonic()
    deadline = started + _WAIT_SECONDS
    while pending and time.monotonic() < deadline:
        time.sleep(_POLL_SECONDS)
        if ask and time.monotonic() - started < _SETTLE_SECONDS:
            continue
        token = security.get_service_token(audience=_DI_AUDIENCE)
        still: list[dict[str, Any]] = []
        for item in pending:
            try:
                status = _di_status(v2, token=token, tenant_id=tenant_id, context_ref=item["contextRef"],
                                    di_document_id=str(item["diDocumentId"]))
            except DiCaptureV2Error:
                still.append(item)
                continue
            if status is None or status.get("nextAttemptAtUtc"):
                still.append(item)  # DI still holds the reading
                continue
            processing = str(status.get("processingStatus") or "")
            if processing == "PROCESSED":
                try:
                    _copy_into_audit_core(engine, tenant_id, item, tag)
                except Exception:
                    counts["failed"] += 1
                    logger.warning("statement_reread_copy_failed", tag=tag, tenant_id=tenant_id,
                                   journey=item["journeyReference"], exc_info=True)
                    continue
                counts["finished"] += 1
                if keep_better:
                    try:
                        if _keep_the_better(engine, tenant_id, item, before.get(str(item["diDocumentId"]), []), tag):
                            counts["kept_previous"] += 1
                    except Exception:
                        logger.warning("statement_reread_keep_failed", tag=tag, tenant_id=tenant_id,
                                       journey=item["journeyReference"], exc_info=True)
                logger.info("statement_reread_copied", tag=tag, tenant_id=tenant_id, journey=item["journeyReference"])
            elif processing == "FAILED":
                counts["failed"] += 1
                logger.warning("statement_reread_failed", tag=tag, tenant_id=tenant_id, journey=item["journeyReference"],
                               failure_code=status.get("processingFailureCode"))
            else:
                still.append(item)
        pending = still
    counts["timed_out"] = len(pending)
    for item in pending:
        logger.warning("statement_reread_timed_out", tag=tag, tenant_id=tenant_id, journey=item["journeyReference"])
    return counts


def run_statement_reread(engine: Engine, tag: str, tenant_ids: list[str],
                         reports: list[str] | None = None) -> dict[str, Any]:
    commit = tag.endswith("-commit")
    # Only the bookings named, when any are (2026-12-02: the bookings whose discount nothing
    # confirms, read again without paying for every other page that does not add up).
    only = {str(reference).strip() for reference in reports or [] if str(reference).strip()}
    misread = "-misread-" in tag
    no_rows = "-norows-" in tag
    adds_up = "-addsup-" in tag
    cost_adds_up = "-csaddsup-" in tag
    cost_sheets = "-costsheet-" in tag
    slash_dash = "-slashdash-" in tag
    summary: dict[str, Any] = {}
    for tenant_id in tenant_ids:
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                if not account_statement_is_source_of_truth(connection, tenant_id=tenant_id):
                    continue
                items = statement_items(connection, tenant_id, misread=misread, no_rows=no_rows, adds_up=adds_up,
                                        cost_sheets=cost_sheets, cost_adds_up=cost_adds_up, slash_dash=slash_dash)
        except Exception:
            logger.warning("statement_reread_failed", tag=tag, tenant_id=tenant_id, exc_info=True)
            continue
        if only:
            items = [{**item, "decision": "SKIP_NOT_NAMED"}
                     if item["decision"] == "REREAD" and str(item["journeyReference"]) not in only else item
                     for item in items]
        totals: dict[str, int] = {}
        for item in items:
            totals[item["decision"]] = totals.get(item["decision"], 0) + 1
            logger.info("statement_reread_item", tag=tag, tenant_id=tenant_id, commit=commit,
                        **{k: str(v) for k, v in item.items()})
        results: dict[str, int] = {}
        if commit:
            try:
                results = _reread(engine, tenant_id, [i for i in items if i["decision"] == "REREAD"], tag,
                                  ask="-copy-" not in tag, keep_better=adds_up or cost_adds_up)
            except Exception:
                logger.warning("statement_reread_failed", tag=tag, tenant_id=tenant_id, exc_info=True)
        if misread and commit:
            # the same test again, on what the statements now hold
            try:
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    after = [i for i in statement_items(connection, tenant_id, misread=True) if i["exShowroomImplausible"]]
                results["still_implausible"] = len(after)
                for item in after:
                    logger.warning("statement_ex_showroom_still_implausible", tag=tag, tenant_id=tenant_id,
                                   journey=item["journeyReference"], di_document_id=str(item["diDocumentId"]))
            except Exception:
                logger.warning("statement_reread_failed", tag=tag, tenant_id=tenant_id, exc_info=True)
        if no_rows and commit:
            # what the statements hold now
            try:
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    still = [i for i in statement_items(connection, tenant_id, no_rows=True) if i["rows"] == 0]
                results["still_no_rows"] = len(still)
                results["stillNoRows"] = sorted({str(i["journeyReference"]) for i in still})
            except Exception:
                logger.warning("statement_reread_failed", tag=tag, tenant_id=tenant_id, exc_info=True)
        if (adds_up or cost_adds_up) and commit:
            # the same check again, on what the re-read copies now hold
            try:
                picked = {str(i["diDocumentId"]) for i in items if i["decision"] == "REREAD"}
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    after = [i for i in statement_items(connection, tenant_id, adds_up=adds_up,
                                                        cost_adds_up=cost_adds_up)
                             if str(i["diDocumentId"]) in picked]
                results["now_add_up"] = sum(1 for i in after if i["addsUp"])
                results["still_do_not"] = sorted({str(i["journeyReference"]) for i in after if i["addsUp"] is False})
            except Exception:
                logger.warning("statement_reread_failed", tag=tag, tenant_id=tenant_id, exc_info=True)
        if cost_sheets and commit:
            try:
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    after = statement_items(connection, tenant_id, cost_sheets=True)
                results["cost_sheets_read_since_1_1"] = sum(1 for i in after if i["decision"] == "SKIP_READ_SINCE_1_1")
            except Exception:
                logger.warning("statement_reread_failed", tag=tag, tenant_id=tenant_id, exc_info=True)
        logger.info("statement_reread_finished", tag=tag, tenant_id=tenant_id, commit=commit,
                    statements=len(items), **{f"decision_{k.lower()}": v for k, v in totals.items()},
                    **{k: v for k, v in results.items() if not isinstance(v, list)})
        summary[tenant_id] = {"statements": len(items), "decisions": totals, **results,
                              "picked": sorted({str(i["journeyReference"]) for i in items if i["decision"] == "REREAD"})}
    return summary
