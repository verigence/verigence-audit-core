"""Put the reader's reading back on an NDC copy a person's correction stopped adding up
(product owner 2026-11-30: "do 1").

An NDC prints its own totals: its charges add up to Total Cost, its payments and discounts
to Total Receipts. Live 30 Nov 2026, of 290 NDC copies with a money field a person had
corrected, 21 added up exactly as Document Intelligence read them and no longer did after
the correction. UTK-PP-261023-008: the reader read the three discount rows (Scheme Discount
Rs 18,000, Other Discount Rs 7,000, Other Discount Rs 16,000 -- with the payments, the
printed Total Receipts to the rupee); a correction replaced them with the single figure
"25000", the Deal lost Rs 16,000 of discount and the excess it shows.

For such a copy the money fields a person changed are set back to the reading, the change
is written to the field change log (RESYNC_OVERWRITE, as the system, with the person's
value as the previous one), the NDC is synced into the Deal and the booking's checks are
asked for again. Left alone, and listed:

* a copy whose reading does not add up either (nothing says the reading is the right one);
* a copy whose stage is marked reviewed (the review attests to its figures);
* a copy whose page is not settled.

``run(..., commit=False)`` changes nothing and returns what a commit would do.
"""
from __future__ import annotations

import json
from collections import defaultdict
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import Engine, text
from sqlalchemy.engine import Connection

from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import (
    ACCOUNT_STATEMENT_TYPE,
    sync_if_source_of_truth,
)
from audit_core.uc03_statement_totals import reading_error

logger = structlog.get_logger(__name__)

# The fields the adding-up reads: a correction to any other field (a name, a date, the
# chassis number) is never touched.
MONEY_FIELDS = ("line_items", "discount_details", "discount_details_total", "discount_value", "total_cost",
                "gross_value", "net_value", "total_receipts", "balance_amount")
RESTORE = "RESTORE"
_SETTLED_PAGE_STATES = ("READY", "NEEDS_REVIEW")


def corrected_copies(connection: Connection, tenant_id: str, journey_id: UUID | None = None) -> list[dict[str, Any]]:
    """Every active NDC copy with a money field a person changed (of one booking, when
    given): how far its rows are from its printed totals as read and as corrected, and
    what is done with it."""
    from audit_core.uc03_p2_reviewer import page_stage_code, stage_is_reviewed

    rows = connection.execute(
        text(
            """
            SELECT f.journey_id, j.journey_reference, f.di_document_id, f.field_key, f.extracted_value,
                   f.effective_value, (f.is_modified OR f.modified_value IS NOT NULL) AS changed
            FROM auditcore.journey_document_extracted_fields f
            JOIN auditcore.journeys j ON j.tenant_id = f.tenant_id AND j.journey_id = f.journey_id
            WHERE f.tenant_id = :t AND f.source_document_type_key = :type
              AND (CAST(:j AS uuid) IS NULL OR f.journey_id = CAST(:j AS uuid))
              AND EXISTS (SELECT 1 FROM auditcore.evidence e
                          WHERE e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id
                            AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE')
            ORDER BY j.journey_reference, f.di_document_id, f.field_key, f.updated_at_utc
            """
        ),
        {"t": tenant_id, "type": ACCOUNT_STATEMENT_TYPE, "j": None if journey_id is None else str(journey_id)},
    ).mappings().all()
    copies: dict[str, dict[str, Any]] = defaultdict(lambda: {"read": {}, "used": {}, "changed": set()})
    for row in rows:
        copy = copies[str(row["di_document_id"])]
        copy["journeyId"], copy["journeyReference"] = UUID(str(row["journey_id"])), row["journey_reference"]
        copy["diDocumentId"] = UUID(str(row["di_document_id"]))
        copy["read"][row["field_key"]] = row["extracted_value"]
        copy["used"][row["field_key"]] = row["effective_value"]
        if row["changed"] and row["field_key"] in MONEY_FIELDS:
            copy["changed"].add(row["field_key"])
    items: list[dict[str, Any]] = []
    for copy in copies.values():
        if not copy["changed"]:
            continue
        as_read, as_corrected = reading_error(copy["read"]), reading_error(copy["used"])
        booking_id, document_id = copy["journeyId"], copy["diDocumentId"]
        if as_read is None or as_corrected is None:
            decision = "SKIP_NOT_JUDGED"
        elif as_corrected == 0:
            decision = "SKIP_ADDS_UP_AS_CORRECTED"
        elif as_read != 0:
            decision = "SKIP_READING_DOES_NOT_ADD_UP_EITHER"
        else:
            stage = page_stage_code(connection, tenant_id=tenant_id, journey_id=booking_id, di_document_id=document_id)
            page = connection.execute(
                text("SELECT queue_status FROM auditcore.p2_document_queue WHERE tenant_id = :t AND journey_id = :j "
                     "AND di_document_id = :d ORDER BY updated_at_utc DESC LIMIT 1"),
                {"t": tenant_id, "j": booking_id, "d": document_id}).scalar_one_or_none()
            copy["stage"] = stage
            if stage is None or page is None:
                decision = "SKIP_PAGE_UNKNOWN"
            elif page not in _SETTLED_PAGE_STATES:
                decision = "SKIP_PAGE_NOT_SETTLED"
            elif stage_is_reviewed(connection, tenant_id=tenant_id, journey_id=booking_id, stage_code=stage):
                decision = "SKIP_STAGE_REVIEWED"
            else:
                decision = RESTORE
        items.append({
            "journeyId": booking_id, "journeyReference": copy["journeyReference"], "diDocumentId": document_id,
            "stage": copy.get("stage"), "fields": sorted(copy["changed"]),
            "gapAsRead": as_read, "gapAsCorrected": as_corrected, "decision": decision,
        })
    return items


def restore(connection: Connection, tenant_id: str, item: dict[str, Any], tag: str) -> int:
    """Set the money fields a person changed on the copy back to the reading; returns
    how many stored values were put back."""
    from audit_core.uc03_p2_reviewer import log_field_change
    from audit_core.uc03_p2_runtime import note_facts_changed, record_activity

    changed = connection.execute(
        text(
            """
            SELECT field_key, stage_code, source_canonical_field_id, source_fact_version, confidence_score,
                   extracted_value, effective_value
            FROM auditcore.journey_document_extracted_fields
            WHERE tenant_id = :t AND journey_id = :j AND di_document_id = :d AND field_key = ANY(:fields)
              AND (is_modified OR modified_value IS NOT NULL)
            FOR UPDATE
            """
        ),
        {"t": tenant_id, "j": item["journeyId"], "d": item["diDocumentId"], "fields": list(MONEY_FIELDS)},
    ).mappings().all()
    stage = str(item["stage"]).upper()
    for row in changed:
        connection.execute(
            text(
                """
                UPDATE auditcore.journey_document_extracted_fields
                SET effective_value = extracted_value, modified_value = NULL, is_modified = false,
                    modified_by_actor_id = NULL, modified_at_utc = NULL, updated_at_utc = now()
                WHERE tenant_id = :t AND journey_id = :j AND di_document_id = :d AND field_key = :k
                  AND stage_code = :s AND source_fact_version = :v
                """
            ),
            {"t": tenant_id, "j": item["journeyId"], "d": item["diDocumentId"], "k": row["field_key"],
             "s": row["stage_code"], "v": row["source_fact_version"]},
        )
        log_field_change(
            connection, tenant_id=tenant_id, journey_id=item["journeyId"], stage_code=stage,
            document_id=item["diDocumentId"], field_key=row["field_key"],
            canonical_field_id=row["source_canonical_field_id"], source_fact_version=row["source_fact_version"],
            previous_value=json.dumps(row["effective_value"]), new_value=json.dumps(row["extracted_value"]),
            confidence_score=float(row["confidence_score"]) if row["confidence_score"] is not None else None,
            change_reason="RESYNC_OVERWRITE", actor_id=f"SYSTEM:{tag}"[:128], actor_role_code="SYSTEM",
            remarks=("The reading adds up to the totals the NDC prints; the corrected value did not "
                     f"(rows Rs {item['gapAsCorrected']} away). The reading is put back."),
            correlation_id=f"statement-correction-restore:{tag}"[:128],
        )
    if not changed:
        return 0
    sync_if_source_of_truth(connection, tenant_id=tenant_id, journey_id=item["journeyId"],
                            stage_code=stage if stage in ("BOOKING", "DELIVERY") else "DELIVERY",
                            correlation_id=f"statement-correction-restore:{tag}"[:128])
    record_activity(
        connection, tenant_id=tenant_id, journey_id=item["journeyId"], event_type="NDC_READING_RESTORED",
        subject_type="DOCUMENT", subject_id=str(item["diDocumentId"]),
        details={"by": f"system:{tag}", "fields": sorted({r["field_key"] for r in changed}),
                 "gapAsRead": str(item["gapAsRead"]), "gapAsCorrected": str(item["gapAsCorrected"]),
                 "reason": "The reading adds up to the NDC's printed totals; the corrected value did not."},
        correlation_id=f"statement-correction-restore:{tag}"[:128],
    )
    note_facts_changed(connection, tenant_id=tenant_id, journey_id=item["journeyId"], reason="NDC_READING_RESTORED",
                       correlation_id=f"statement-correction-restore:{tag}"[:128])
    return len(changed)


def run(engine: Engine, tenant_id: str, tag: str, *, commit: bool) -> dict[str, Any]:
    """The copies and what is done with each; with ``commit`` the RESTORE ones are put back,
    one booking per transaction."""
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        items = corrected_copies(connection, tenant_id)
    counts: dict[str, int] = defaultdict(int)
    restored, failed = 0, 0
    for item in items:
        counts[item["decision"]] += 1
        logger.info("statement_correction_restore_item", tag=tag, tenant_id=tenant_id, commit=commit,
                    **{k: str(v) for k, v in item.items()})
        if not commit or item["decision"] != RESTORE:
            continue
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                # Judged again inside the transaction: a person may have corrected it since.
                current = next((i for i in corrected_copies(connection, tenant_id, item["journeyId"])
                                if i["diDocumentId"] == item["diDocumentId"] and i["decision"] == RESTORE), None)
                if current is None:
                    counts["CHANGED_SINCE_LISTED"] += 1
                    continue
                restore(connection, tenant_id, current, tag)
            restored += 1
        except Exception:
            failed += 1
            logger.warning("statement_correction_restore_failed", tag=tag, tenant_id=tenant_id,
                           journey=item["journeyReference"], exc_info=True)
    return {"commit": commit, "decisions": dict(counts), "restored": restored, "failed": failed,
            "items": [{**i, "gapAsRead": _text(i["gapAsRead"]), "gapAsCorrected": _text(i["gapAsCorrected"]),
                       "journeyId": str(i["journeyId"]), "diDocumentId": str(i["diDocumentId"])} for i in items]}


def _text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


__all__ = ["MONEY_FIELDS", "RESTORE", "corrected_copies", "restore", "run"]
