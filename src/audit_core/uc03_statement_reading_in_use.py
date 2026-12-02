"""The reading in use on an NDC copy, judged again by the form's own printed totals.

A copy's money fields hold the reading (what Document Intelligence read) and the value in
use. They differ when a person corrected the field -- and, on a few copies, when no person
did: an earlier reading kept by a re-read, or a value written by a system sync. Live, read
only, 2 Dec 2026 (Mahindra Orissa, 23,805 money fields on NDC copies): 548 corrected by a
person, 43 in use with another value than the reading and not marked as a correction (36
copies), 3 marked as a correction by the system.

Two bookings the product owner raised stand on such a value. UTK-PP-261023-008: the discount
box in use is the bare figure "25000", written by a sync on 30 Oct 2026; the reading has its
three rows (Rs 18,000, Rs 7,000, Rs 16,000), which give the printed Total Receipts to the
rupee. UTK-SU-261101-001: the lines in use are an earlier reading with no discount row; the
reading has "Scheme Discount" Rs 18,000 and "Other Discount" Rs 7,000 and adds up to every
printed total.

One rule, for every such copy: the reading stands when it gives every total the page prints
and the value in use does not. Nothing a person corrected is touched (product owner 2026-11-30:
"lets not change anything in NDC correction which are done in person") -- such a field keeps
its corrected value in both trials. Left alone, and listed: a copy not judged, a copy whose
value in use adds up, a copy whose reading does not add up either, a stage marked reviewed,
a page not settled.

A field switched is written to the field change log (RESYNC_OVERWRITE, as the system), the
NDC is synced into the Deal and the booking's checks are asked for again.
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
    as_the_deal_reads,
    sync_if_source_of_truth,
)
from audit_core.uc03_statement_totals import statement_differences

logger = structlog.get_logger(__name__)

# The fields the adding-up reads; no other field is looked at.
MONEY_FIELDS = ("line_items", "discount_details", "discount_details_total", "discount_value", "total_cost",
                "gross_value", "net_value", "total_receipts", "balance_amount")
SWITCH = "SWITCH_TO_THE_READING"
_SETTLED_PAGE_STATES = ("READY", "NEEDS_REVIEW")
_CORRELATION = "statement-reading-in-use"


def _same(a: Any, b: Any) -> bool:
    def plain(value: Any) -> Any:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return value.strip()
        return json.dumps(value, sort_keys=True, default=str)

    return plain(a) == plain(b)


def gap(fields: dict[str, Any]) -> Decimal | None:
    """How far one copy's rows are from its printed totals, read as the Deal reads the copy
    (0 when it adds up); None when it is not judged."""
    read, _, _ = as_the_deal_reads(fields)
    differences = statement_differences(read)
    return None if differences is None else sum((abs(d["difference"]) for d in differences), Decimal(0))


def copies_not_on_the_reading(connection: Connection, tenant_id: str, journey_id: UUID | None = None
                              ) -> list[dict[str, Any]]:
    """Every active NDC copy with a money field in use that is not the reading and that no
    person corrected (of one booking, when given): how far its rows are from its printed
    totals as it is used and with the reading, and what is done with it."""
    from audit_core.uc03_p2_reviewer import page_stage_code, stage_is_reviewed

    rows = connection.execute(
        text(
            """
            SELECT f.journey_id, j.journey_reference, f.di_document_id, f.field_key, f.extracted_value,
                   f.effective_value, (f.is_modified OR f.modified_value IS NOT NULL) AS marked,
                   f.modified_by_actor_id::text AS actor
            FROM auditcore.journey_document_extracted_fields f
            JOIN auditcore.journeys j ON j.tenant_id = f.tenant_id AND j.journey_id = f.journey_id
            WHERE f.tenant_id = :t AND f.source_document_type_key = :type
              AND (CAST(:j AS uuid) IS NULL OR f.journey_id = CAST(:j AS uuid))
              AND EXISTS (SELECT 1 FROM auditcore.evidence e
                          WHERE e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id
                            AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE')
            ORDER BY j.journey_reference, f.di_document_id, f.field_key, f.source_fact_version
            """
        ),
        {"t": tenant_id, "type": ACCOUNT_STATEMENT_TYPE, "j": None if journey_id is None else str(journey_id)},
    ).mappings().all()
    copies: dict[str, dict[str, Any]] = defaultdict(lambda: {"read": {}, "used": {}, "person": set()})
    for row in rows:
        copy = copies[str(row["di_document_id"])]
        copy["journeyId"], copy["journeyReference"] = UUID(str(row["journey_id"])), row["journey_reference"]
        copy["diDocumentId"] = UUID(str(row["di_document_id"]))
        copy["read"][row["field_key"]] = row["extracted_value"]
        copy["used"][row["field_key"]] = row["effective_value"]
        by_a_person = bool(row["marked"]) and not str(row["actor"] or "").upper().startswith("SYSTEM")
        (copy["person"].add if by_a_person else copy["person"].discard)(row["field_key"])
    items: list[dict[str, Any]] = []
    for copy in copies.values():
        fields = sorted(key for key in MONEY_FIELDS if key not in copy["person"]
                        and not _same(copy["read"].get(key), copy["used"].get(key)))
        if not fields:
            continue
        with_the_reading = {**copy["used"], **{key: copy["read"].get(key) for key in fields}}
        in_use, as_read = gap(copy["used"]), gap(with_the_reading)
        booking_id, document_id = copy["journeyId"], copy["diDocumentId"]
        if in_use is None or as_read is None:
            decision = "SKIP_NOT_JUDGED"
        elif in_use == 0:
            decision = "SKIP_IN_USE_ADDS_UP"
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
                decision = SWITCH
        items.append({
            "journeyId": booking_id, "journeyReference": copy["journeyReference"], "diDocumentId": document_id,
            "stage": copy.get("stage"), "fields": fields, "correctedByAPerson": sorted(copy["person"] & set(MONEY_FIELDS)),
            "gapInUse": in_use, "gapWithTheReading": as_read, "decision": decision,
        })
    return items


def switch(connection: Connection, tenant_id: str, item: dict[str, Any], tag: str) -> int:
    """Set the listed money fields of the copy to the reading; returns how many stored
    values were switched. A field a person corrected is never among them."""
    from audit_core.uc03_p2_reviewer import log_field_change
    from audit_core.uc03_p2_runtime import note_facts_changed, record_activity

    stored = connection.execute(
        text(
            """
            SELECT field_key, stage_code, source_canonical_field_id, source_fact_version, confidence_score,
                   extracted_value, effective_value
            FROM auditcore.journey_document_extracted_fields
            WHERE tenant_id = :t AND journey_id = :j AND di_document_id = :d AND field_key = ANY(:fields)
              AND NOT ((is_modified OR modified_value IS NOT NULL)
                       AND upper(COALESCE(modified_by_actor_id::text, '')) NOT LIKE 'SYSTEM%')
            FOR UPDATE
            """
        ),
        {"t": tenant_id, "j": item["journeyId"], "d": item["diDocumentId"], "fields": list(item["fields"])},
    ).mappings().all()
    stage = str(item["stage"]).upper()
    switched = [row for row in stored if not _same(row["extracted_value"], row["effective_value"])]
    for row in switched:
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
            remarks=("The reading gives every total the NDC prints; the value in use, which no person "
                     f"corrected, did not (rows Rs {item['gapInUse']} away). The reading is used."),
            correlation_id=f"{_CORRELATION}:{tag}"[:128],
        )
    if not switched:
        return 0
    sync_if_source_of_truth(connection, tenant_id=tenant_id, journey_id=item["journeyId"],
                            stage_code=stage if stage in ("BOOKING", "DELIVERY") else "DELIVERY",
                            correlation_id=f"{_CORRELATION}:{tag}"[:128])
    record_activity(
        connection, tenant_id=tenant_id, journey_id=item["journeyId"], event_type="NDC_READING_IN_USE_SWITCHED",
        subject_type="DOCUMENT", subject_id=str(item["diDocumentId"]),
        details={"by": f"system:{tag}", "fields": sorted({r["field_key"] for r in switched}),
                 "gapInUse": str(item["gapInUse"]), "gapWithTheReading": str(item["gapWithTheReading"]),
                 "reason": "The reading gives every total the NDC prints; the value in use did not."},
        correlation_id=f"{_CORRELATION}:{tag}"[:128],
    )
    note_facts_changed(connection, tenant_id=tenant_id, journey_id=item["journeyId"], reason="NDC_READING_IN_USE_SWITCHED",
                       correlation_id=f"{_CORRELATION}:{tag}"[:128])
    return len(switched)


def run(engine: Engine, tenant_id: str, tag: str, *, commit: bool) -> dict[str, Any]:
    """The copies and what is done with each; with ``commit`` the SWITCH ones are set to the
    reading, one booking per transaction."""
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        items = copies_not_on_the_reading(connection, tenant_id)
    counts: dict[str, int] = defaultdict(int)
    switched, failed = 0, 0
    for item in items:
        counts[item["decision"]] += 1
        logger.info("statement_reading_in_use_item", tag=tag, tenant_id=tenant_id, commit=commit,
                    **{k: str(v) for k, v in item.items()})
        if not commit or item["decision"] != SWITCH:
            continue
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                # Judged again inside the transaction: a person may have corrected it since.
                current = next((i for i in copies_not_on_the_reading(connection, tenant_id, item["journeyId"])
                                if i["diDocumentId"] == item["diDocumentId"] and i["decision"] == SWITCH), None)
                if current is None:
                    counts["CHANGED_SINCE_LISTED"] += 1
                    continue
                switch(connection, tenant_id, current, tag)
            switched += 1
        except Exception:
            failed += 1
            logger.warning("statement_reading_in_use_failed", tag=tag, tenant_id=tenant_id,
                           journey=item["journeyReference"], exc_info=True)
    return {"commit": commit, "decisions": dict(counts), "switched": switched, "failed": failed,
            "items": [{**i, "gapInUse": _text(i["gapInUse"]), "gapWithTheReading": _text(i["gapWithTheReading"]),
                       "journeyId": str(i["journeyId"]), "diDocumentId": str(i["diDocumentId"])} for i in items]}


def _text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


__all__ = ["MONEY_FIELDS", "SWITCH", "copies_not_on_the_reading", "gap", "run", "switch"]
