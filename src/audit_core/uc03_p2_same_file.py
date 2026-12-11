"""The same file uploaded again, and a duplicate booking across outlets.

ONE RULE (product owner 2026-11-14, in place of the conditions below, which kept
letting duplicates through: "when we see there is same model, same PAN, same
mobile number, same GSTIN or same Aadhaar, then only one thing should happen
and new file has pages equal to or more than first file: delete the previous
booking and add new journey"):

    Two open journeys of one dealership (any of its outlets) are one booking
    when they have the same model and the same PAN, Aadhaar, mobile or GSTIN
    (any one). The journey with more pages is kept -- the newer one on a tie --
    and the other is deleted, after the documents only it holds are copied to
    the kept one (by page fingerprint, as before). Nothing else is asked: not
    the customer name, the booking reference number, the receipt, whether a
    reviewer reviewed it, or whether the buyer is a company.

    What still stops it, because it says two people or two vehicles, or the
    booking is finished:
      - a PAN, or an Aadhaar, read on both and different (two people);
      - VINs read on both and different (two vehicles);
      - either journey closed (delivered, cancelled, no delivery).
    Another dealership: never deleted (each dealership's own booking); the red
    alert stays. While the copy still has pages being read, the delete waits.

The notes below describe the earlier rules; where they disagree with the rule
above, the rule above holds.

Product owner 2026-11-04 (enhancements to the rules below, which all still hold):
    - The same file at ONE OUTLET (PAN/Aadhaar + mobile + model + outlet, and,
      as before, the customer name and the booking reference number): the
      journey with FEWER documents is deleted ("keep deleting the files where
      we have less number of documents uploaded in the journey"); the earlier
      one is kept on a tie.
    - The same at another outlet of the SAME DEALERSHIP: nothing is deleted;
      the PCs of both bookings may not start an upload until a Reviewer
      deletes the duplicate ("temporary block the upload for them ... they have
      to contact the reviewer to get the file deleted, once duplicate file got
      deleted, their access will be back"): DUPLICATE_SAME_DEALERSHIP, for the
      PCs, Reviewers and Team Leads of both outlets, up while both bookings
      are open (uc03_p2_upload_pause.duplicate_block).
    - The same at ANOTHER DEALERSHIP: nothing is deleted; a big red alert on
      every screen of the Project, with a sound for the PCs of both bookings
      (DUPLICATE_ACROSS_OUTLETS, no audience).
    - The same mobile only, at another dealership: a DUPLICATE_BOOKING finding
      of less probability (uc03_duplicate_booking_detection,
      MOBILE_OTHER_DEALERSHIP).

Product owner 2026-11-03: the "same file" is a PC's mistake only within ONE
OUTLET. The same customer (PAN and/or Aadhaar), mobile and model on open
journeys of two DIFFERENT outlets -- each dealership numbers its own bookings,
so no booking reference number is compared -- is a DUPLICATE BOOKING ACROSS
OUTLETS, raised once per newer journey created within the window below.

Documents only the copy holds (product owner 2026-11-03, for every upload,
bulk or not; within one outlet): "before delete, check if the duplicate file
has additional documents which match the given customer; if yes, upload those
documents to the journey; if it is the same set of documents, the journey gets
deleted" -- by page fingerprint ("avoid any loss of document"): a page of the
copy with no page of the same SHA-256 on the earlier journey is new, and the
document holding it is copied, byte for byte, to a new upload of the earlier
journey (uc03_duplicate_merge._copy_unit: split and read there like any
upload) before the copy is deleted (``carry_plan``). Only the customer's own
files (file identity BELONGS) are carried; a new page of a file not settled as
the customer's, or another customer's file on the copy, keeps the copy for
review (KEPT_OWN_DOCUMENTS) -- nothing is deleted that could be lost.

The same file uploaded again (product owner, 2026-10-31).

    "When ever a PC enters a Journey which has existing PAN, Mobile No,
    Customer Name, Model same, Pls raise an Alert across all PC telling Same
    File Being Uploaded. Give the name of customer, Model, PC Name and
    Dealership, and delete the journey completely. This alert should be seen
    by all team on their respective screens, if they are active."

What is "the same file" (product owner, 2026-11-02; the same outlet, 2026-11-03)
    Two open journeys of one dealership that agree on ALL of:
      - the customer: the same PAN and/or the same Aadhaar -- either one
        equal is enough (``pan_number`` in PAN shape by ``_valid_pan``;
        ``aadhaar_number`` as 12 digits by ``_valid_aadhaar``; each the
        journey's highest-confidence value). A PAN, or an Aadhaar, read on
        both copies and different says two people: never the same file;
      - mobile: the highest-confidence ``customer_phone``, as a real Indian
        mobile (``_normalize_mobile``: the last 10 digits, starting 6-9), equal;
      - model: both SKUs pinned -> the same ``product_skus.model_id``;
        otherwise the model names (the master's once pinned, the booking
        form's until then) are one family by ``generation_key``
        ("NEW THAR 2WD" is "THAR"; "THAR ROXX" is not);
      - booking reference number: a ``booking_reference_number`` read from a
        booking form / booking docket still on file, in common
        (``normalize_booking_reference``). Each dealership numbers its own
        bookings, so two journeys of different dealerships are never the
        same file. Two copies whose booking numbers were read on both and
        share none are two bookings, not a copy;
      - customer name (kept from 2026-10-31): the KYC name on the customer
        (``customers.legal_name``, VERIFIED), the same person by
        ``same_person`` -- a masked PAN name ("PXXXXJ KXXXR") by
        ``masked_matches``, two masked names by equality.
    When everything else agrees but the booking number was not read on one
    copy (or either), the copy is NOT deleted: the alert goes out and the copy
    is kept for review (KEPT_NO_BOOKING_REFERENCE). Until 2026-11-02 the same
    receipt number could stand in for the mobile; no longer -- all of the
    above must hold. Closed journeys (delivered, booking cancelled, duplicate
    booking, no delivery) are never paired. The DUPLICATE_BOOKING rule (one
    basis is enough, a TL task) is unchanged; this is the stricter check on
    top of it.

Which one is the copy (2026-11-04)
    The journey with fewer documents on file; on a tie the later
    ``created_at_utc``, ``journey_id`` breaking a tie -- the same order
    whichever journey's check runs, so exactly one side is ever the copy.
    Should the copy gain more documents before its delete, it is kept.
    The check runs in the NATIVE:BOOKING unit of either journey; when the
    older one is the last to have all its values, its own run flags the
    newer one.

What happens to it
    - An individual's PAN (4th character "P"): the new journey is deleted
      completely (Document Intelligence, R2, Audit Core), by the system, as
      its own SAME_FILE_DELETE work item after this check has committed --
      never inside the check's transaction. The alert is published once the
      delete is done.
    - A company, firm or any other PAN (4th character C, F, H, A, T, B, L,
      J, G ...): alert only, the journey is kept for review -- a fleet buyer
      can genuinely book two identical vehicles (product owner 2026-10-31).
    - A journey whose documents a reviewer already marked reviewed is kept
      too (the delete guard), and the alert says so.
    - A copy whose booking reference number was not read (on either side)
      is kept and alerted (KEPT_NO_BOOKING_REFERENCE). Once the booking
      numbers are read and agree, the check runs again and the copy is
      deleted after all (the kept alert is turned into a pending delete).
    - Every copy deleted keeps, on its ``p2_journey_deletions`` row, the PAN,
      the mobile, the Aadhaar masked to its last four digits ("XXXX XXXX
      1234" -- the full number is never stored), the booking reference
      number, the model and the copy kept: the "Deleted" tab of Duplicate
      bookings lists them (uc03_duplicate_bookings_report).

Safeguards (review of #594, 2026-10-31)
    - Product owner 2026-11-12: "i never put a rule of 48 hours". A same-outlet copy is
      acted on whenever it is found, however old; only the duplicate-across-outlets
      alert still looks at newly uploaded journeys (P2_SAME_FILE_WINDOW_HOURS), as an
      old pair would otherwise block both PCs' uploads at once.
    - Product owner 2026-11-12: "if it exactly same documents auto delete the booking".
      A copy whose every page is already on the kept journey (page fingerprint) is
      deleted even when the booking looks like a company's or its booking number was
      not read: identical pages cannot be a second vehicle.
    - Never deleted when anything says the booking is a company's or firm's:
      a non-individual PAN on any document on file of either journey, a
      GSTIN on either (not a sole proprietor's GSTIN built on the customer's
      own PAN, 2026-11-01), or a company / firm customer name.
    - Only values of documents still on file (ACTIVE evidence) count.
    - At delete time the earlier journey is locked and everything is checked
      again; a journey still receiving pages waits ten quiet minutes; the R2
      folders are swept once more after the delete; an unfinished system
      delete is finished; a journey removed another way publishes its alert.

Once per journey
    The alert row is the marker: (tenant, SAME_FILE_UPLOADED, new journey) is
    unique, so a recomputed check, or the two journeys' checks running at
    the same time, raise one alert.
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import Connection, Engine, text

from audit_core.errors import ConflictError, NotFoundError
from audit_core.uc03_duplicate_booking_detection import (
    _CHASSIS_TAIL,
    _buyer_gstin,
    _normalize_mobile,
    _placeholder,
    _receipt_key,
    _shares_receipt,
    _usable_number,
    _valid_aadhaar,
    _valid_gstin,
    _valid_pan,
)
from audit_core.uc03_enquiry_number import is_enquiry_number
from audit_core.uc03_p2_names import (
    _is_company,
    is_firm_name,
    is_masked,
    masked_matches,
    person_tokens,
    same_person,
)
from audit_core.uc03_p2_runtime import enqueue_work
from audit_core.uc03_sku_words import generation_key, normalized_key

logger = structlog.get_logger(__name__)

ALERT_KIND = "SAME_FILE_UPLOADED"
CROSS_OUTLET_KIND = "DUPLICATE_ACROSS_OUTLETS"
CROSS_OUTLET_TITLE = "Duplicate booking across dealerships"
# 2026-11-04: another outlet of the same dealership -- uploads paused for both PCs.
SAME_DEALERSHIP_KIND = "DUPLICATE_SAME_DEALERSHIP"
SAME_DEALERSHIP_TITLE = "Duplicate booking at two outlets: uploads paused"
DELETE_WORK_TYPE = "SAME_FILE_DELETE"
ALERT_HOURS = 24
ALERT_TITLE = "Same file being uploaded"
# Only the duplicate-across-outlets alert looks at newly uploaded journeys alone (an old
# pair would block both PCs' uploads at once). The same-outlet copy has no window: product
# owner 2026-11-12, "i never put a rule of 48 hours" -- the window added in review of #594
# is gone for it.
SAME_FILE_WINDOW_HOURS = int(os.environ.get("P2_SAME_FILE_WINDOW_HOURS", "48"))
# A journey still receiving pages is not deleted under the PC's upload: the
# delete waits until nothing was uploaded to it for this long.
UPLOAD_QUIET_MINUTES = 10

# Outcomes, as the alert states them.
DELETED = "DELETED"
KEPT_NOT_INDIVIDUAL = "KEPT_NOT_INDIVIDUAL"
KEPT_REVIEWED = "KEPT_REVIEWED"
KEPT_OWN_DOCUMENTS = "KEPT_OWN_DOCUMENTS"  # the new file holds a document the earlier one does not
# Everything matches but the booking reference number was not read on one
# copy or both (product owner 2026-11-02): alert only, never deleted.
KEPT_NO_BOOKING_REFERENCE = "KEPT_NO_BOOKING_REFERENCE"
KEPT_CLOSED = "KEPT_CLOSED"
DELETE_FAILED = "DELETE_FAILED"
PENDING_DELETE = "PENDING_DELETE"
KEPT_CHANGED = "KEPT_CHANGED"  # re-checked at delete time: no longer the same file
REMOVED = "REMOVED"  # the new journey went another way before the system deleted it


class SameFileNoLongerHolds(RuntimeError):
    """Re-checked at delete time, the two journeys are no longer the same file."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class UploadInProgress(RuntimeError):
    """Pages are still arriving on the new journey; try the delete later."""

    def __init__(self, delay_seconds: int) -> None:
        super().__init__(f"An upload to this journey is still in progress; deleting in {delay_seconds} s")
        self.delay_seconds = delay_seconds

# What a deletion record calls a copy deleted by this rule.
DELETION_KIND = "SAME_FILE"
_BOOKING_DOCUMENT_TYPES = ("booking_form", "booking_docket")

# The PAN's 4th character is the holder type; "P" is an individual.
_INDIVIDUAL_HOLDER = "P"

_CLOSED_SQL = """
    EXISTS (
      SELECT 1 FROM auditcore.journey_stage_states st
      WHERE st.tenant_id=j.tenant_id AND st.journey_id=j.journey_id
        AND ((st.stage_code='DELIVERY' AND st.business_completed_at_utc IS NOT NULL)
             OR (st.stage_code='BOOKING'
                 AND (st.business_status IN ('BOOKING_CANCELLED','DUPLICATE_BOOKING')
                      OR st.closure_disposition='NO_DELIVERY')))
    )
"""

# A value counts only while its document is on file (review of #594): a PAN
# or mobile read from a page since removed or replaced pairs nothing; nor does
# one from a document the identity check holds as another person's (the
# financier's PAN in the loan papers, 2026-11-16).
_ON_ACTIVE_DOCUMENT = """
    EXISTS (SELECT 1 FROM auditcore.evidence e
            WHERE e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id
              AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE'
              AND COALESCE(e.identity_check_status, 'PASSED') NOT IN ('HELD', 'REJECTED'))
"""

# uc03_p2_file_identity.OTHER_BOOKING_PLANNER (that module imports this one).
_OTHER_BOOKING_PLANNER = "p2-worker:other-booking"

_IDENTITY_SQL = f"""
    WITH ranked AS (
        SELECT f.journey_id, f.field_key, f.effective_value #>> '{{}}' AS value,
               ROW_NUMBER() OVER (
                   PARTITION BY f.journey_id, f.field_key
                   ORDER BY f.confidence_score DESC NULLS LAST, f.updated_at_utc DESC
               ) AS row_rank
        FROM auditcore.journey_document_extracted_fields f
        WHERE f.tenant_id = :tenant_id AND f.journey_id = ANY(:journey_ids)
          AND f.field_key IN ('pan_number', 'aadhaar_number', 'customer_phone', 'gstin', 'buyer_gstin',
                              'customer_gstin')
          AND f.effective_value IS NOT NULL
          AND {_ON_ACTIVE_DOCUMENT}
    )
    SELECT j.journey_id, j.created_at_utc, j.journey_reference,
           j.created_by_display_name AS pc_name, j.created_by_actor_id AS pc_actor_id,
           j.dealer_id, d.dealer_name, j.outlet_id, o.outlet_name,
           (SELECT r.value FROM ranked r
             WHERE r.journey_id = j.journey_id AND r.field_key = 'pan_number' AND r.row_rank = 1) AS pan,
           (SELECT r.value FROM ranked r
             WHERE r.journey_id = j.journey_id AND r.field_key = 'aadhaar_number' AND r.row_rank = 1) AS aadhaar,
           (SELECT r.value FROM ranked r
             WHERE r.journey_id = j.journey_id AND r.field_key = 'customer_phone' AND r.row_rank = 1) AS phone,
           (SELECT array_agg(r.value) FROM ranked r
             WHERE r.journey_id = j.journey_id AND r.field_key IN ('gstin', 'buyer_gstin', 'customer_gstin')
               AND r.row_rank = 1) AS gstins,
           (SELECT array_agg(DISTINCT r.value) FROM ranked r
             WHERE r.journey_id = j.journey_id AND r.field_key = 'pan_number') AS pan_values,
           (SELECT array_agg(DISTINCT r.value) FROM ranked r
             WHERE r.journey_id = j.journey_id AND r.field_key = 'aadhaar_number') AS aadhaar_values,
           CASE WHEN c.legal_name_status = 'VERIFIED' THEN c.legal_name END AS customer_name,
           s.model_id, jp.model_name_snapshot AS model_name, jp.variant_name_snapshot AS variant_name,
           (SELECT array_agg(f.effective_value #>> '{{}}'
                             ORDER BY f.confidence_score DESC NULLS LAST, f.updated_at_utc DESC)
              FROM auditcore.journey_document_extracted_fields f
             WHERE f.tenant_id = j.tenant_id AND f.journey_id = j.journey_id
               AND f.field_key = 'booking_reference_number'
               AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
               AND EXISTS (SELECT 1 FROM auditcore.evidence e
                           WHERE e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id
                             AND e.di_document_id = f.di_document_id AND e.association_status = 'ACTIVE'
                             AND e.document_type_key IN ('booking_form', 'booking_docket'))) AS booking_refs,
           -- 2026-12-11: the booking number the dealership's DMS booking dump gives the journey,
           -- matched on a number or the customer's mobile and name (the DMS is the source of
           -- truth, product owner 2026-11-19). ADI-BO-261113-039: its docket's number was never
           -- read, the DMS dump matched it to B-13461311 by its enquiry number, and its delivery
           -- file (folder "RAKESH KUMAR DASH-B-13461311") was kept apart for want of an OTF.
           ARRAY(SELECT DISTINCT r.booking_number FROM auditcore.p2_dms_dump_rows r
                  WHERE r.tenant_id = j.tenant_id AND r.journey_id = j.journey_id
                    AND r.dump_kind = 'BOOKING' AND r.outcome = 'MATCHED' AND r.booking_number IS NOT NULL
                    AND r.match_basis IN ('BOOKING_NUMBER', 'ENQUIRY_NUMBER', 'NEAR_BOOKING_NUMBER',
                                          'MOBILE_NAME')) AS dms_booking_refs,
           (SELECT array_agg(DISTINCT f.effective_value #>> '{{}}')
              FROM auditcore.journey_document_extracted_fields f
             WHERE f.tenant_id = j.tenant_id AND f.journey_id = j.journey_id
               AND f.field_key = 'receipt_number' AND f.source_document_type_key = 'dealer_receipt'
               AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
               AND {_ON_ACTIVE_DOCUMENT}) AS receipt_numbers,
           -- 2026-11-20: each receipt as number, amount and payer (chr(31) between), the
           -- strong identity of a receipt; and the chassis read off the vehicle documents.
           (SELECT array_agg(DISTINCT concat_ws(chr(31), f.effective_value #>> '{{}}',
                     (SELECT a.effective_value #>> '{{}}' FROM auditcore.journey_document_extracted_fields a
                       WHERE a.tenant_id = f.tenant_id AND a.journey_id = f.journey_id
                         AND a.di_document_id = f.di_document_id AND a.field_key = 'amount_paid'
                         AND a.effective_value IS NOT NULL AND a.effective_value <> 'null'::jsonb LIMIT 1),
                     (SELECT p.effective_value #>> '{{}}' FROM auditcore.journey_document_extracted_fields p
                       WHERE p.tenant_id = f.tenant_id AND p.journey_id = f.journey_id
                         AND p.di_document_id = f.di_document_id AND p.field_key = 'customer_name'
                         AND p.effective_value IS NOT NULL AND p.effective_value <> 'null'::jsonb LIMIT 1)))
              FROM auditcore.journey_document_extracted_fields f
             WHERE f.tenant_id = j.tenant_id AND f.journey_id = j.journey_id
               AND f.field_key = 'receipt_number' AND f.source_document_type_key IN ('dealer_receipt', 'payment_receipt')
               AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
               AND {_ON_ACTIVE_DOCUMENT}) AS receipt_rows,
           (SELECT array_agg(DISTINCT f.effective_value #>> '{{}}')
              FROM auditcore.journey_document_extracted_fields f
             WHERE f.tenant_id = j.tenant_id AND f.journey_id = j.journey_id
               AND f.field_key IN ('chassis_number', 'vin_number')
               AND f.source_document_type_key IN ('customer_invoice_dms', 'tax_invoice_tally', 'insurance_cover',
                                                  'vehicle_rc', 'rto_challan')
               AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
               AND {_ON_ACTIVE_DOCUMENT}) AS chassis_values,
           (SELECT array_agg(DISTINCT f.effective_value #>> '{{}}')
              FROM auditcore.journey_document_extracted_fields f
             WHERE f.tenant_id = j.tenant_id AND f.journey_id = j.journey_id
               AND f.field_key = 'invoice_number'
               AND f.source_document_type_key IN ('customer_invoice_dms', 'tax_invoice_tally')
               AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
               AND {_ON_ACTIVE_DOCUMENT}) AS invoice_numbers,
           (SELECT jc.vin_used FROM auditcore.journey_classifications jc
             WHERE jc.tenant_id = j.tenant_id AND jc.journey_id = j.journey_id) AS vin,
           -- 2026-11-21: the papers that name a customer, on file whether read or not.
           (SELECT array_agg(DISTINCT t.kind) FROM (
               SELECT e.document_type_key AS kind FROM auditcore.evidence e
                WHERE e.tenant_id = j.tenant_id AND e.journey_id = j.journey_id AND e.association_status = 'ACTIVE'
               UNION ALL
               SELECT q.classified_document_type FROM auditcore.p2_document_queue q
                WHERE q.tenant_id = j.tenant_id AND q.journey_id = j.journey_id AND q.queue_status <> 'CANCELLED'
             ) t WHERE t.kind IN ('booking_form', 'booking_docket', 'pan_card', 'aadhaar', 'customer_kyc',
                                  'gst_certificate')) AS identity_documents,
           -- 2026-11-23: its booking date -- the booking form's, and the first receipt's.
           (SELECT b.booking_date FROM auditcore.bookings b
             WHERE b.tenant_id = j.tenant_id AND b.journey_id = j.journey_id LIMIT 1) AS form_date,
           (SELECT min(COALESCE(p.receipt_date, p.payment_reference_date)) FROM auditcore.payments p
             WHERE p.tenant_id = j.tenant_id AND p.journey_id = j.journey_id AND p.status_source = 'EVIDENCE'
               AND p.amount > 0
               AND EXISTS (SELECT 1 FROM auditcore.evidence e
                           WHERE e.tenant_id = p.tenant_id AND e.journey_id = p.journey_id
                             AND e.di_document_id = p.source_di_document_id
                             AND e.association_status = 'ACTIVE')) AS first_receipt,
           -- 2026-12-03: the PC's own files say the customer has several sales -- it was read from
           -- a drop file filed under its sale's number (group_key "stem:<name>#<number>"), or it is
           -- a file taken out of a booking as the customer's other booking and booked on its own.
           (EXISTS (SELECT 1 FROM auditcore.p2_bulk_files bf
                     WHERE bf.tenant_id = j.tenant_id AND bf.journey_id = j.journey_id
                       AND bf.group_key LIKE 'stem:%#%')
            OR EXISTS (SELECT 1 FROM auditcore.p2_file_moves m
                        WHERE m.tenant_id = j.tenant_id AND m.target_journey_id = j.journey_id
                          AND m.action = 'NEW_BOOKING' AND m.planned_by = '{_OTHER_BOOKING_PLANNER}')) AS one_of_several,
           -- 2026-12-03: the numbers the PC filed its files under -- the Drive folder's booking
           -- number, or the sale's number in a dropped file's name (group_key "stem:<name>#<number>").
           ARRAY(SELECT DISTINCT COALESCE(bf.booking_number, substring(bf.group_key from '#([^#]+)$'))
                   FROM auditcore.p2_bulk_files bf
                  WHERE bf.tenant_id = j.tenant_id AND bf.journey_id = j.journey_id
                    AND (bf.booking_number IS NOT NULL OR bf.group_key LIKE 'stem:%#%')) AS filed_numbers,
           {_CLOSED_SQL} AS is_closed
    FROM auditcore.journeys j
    JOIN auditcore.customers c ON c.tenant_id = j.tenant_id AND c.customer_id = j.customer_id
    JOIN auditcore.dealers d ON d.tenant_id = j.tenant_id AND d.dealer_id = j.dealer_id
    JOIN auditcore.dealer_outlets o
      ON o.tenant_id = j.tenant_id AND o.dealer_id = j.dealer_id AND o.outlet_id = j.outlet_id
    LEFT JOIN auditcore.journey_products jp ON jp.tenant_id = j.tenant_id AND jp.journey_id = j.journey_id
    LEFT JOIN auditcore.product_skus s ON s.product_sku_id = jp.product_sku_id
    WHERE j.tenant_id = :tenant_id AND j.journey_id = ANY(:journey_ids)
"""

# Journeys of the Project whose extracted PAN or Aadhaar, on any document, is
# this one's (any outlet, any dealership: 2026-11-03, a duplicate booking across
# outlets): a narrowing only -- each is then compared on its own
# highest-confidence values. 2026-11-14: the same mobile (one dealership's journeys) or
# GSTIN is enough too. Only values on a document still on file count (_ON_ACTIVE_DOCUMENT).
#
# Both lookups are database functions (migration 0275, 9 Dec 2026), for the reason
# uc03_duplicate_booking_detection's are: under row security Postgres will not use a
# comparison made with regexp_replace or upper as an index condition, so asked as statements
# by the application's role they read every PAN, Aadhaar, mobile, receipt number and chassis
# of the Project (140 and 180 MB of the database's pages a call on live) to return a handful
# of journeys. The functions keep the Project themselves and answer from the indexes. What
# they compare is unchanged; to change it, replace the function in a new migration
# (tests/test_same_file_lookup_functions.py holds them to what the statements returned).
_SAME_CUSTOMER_SQL = """
    SELECT journey_id
    FROM auditcore.same_file_customer_journeys(
        CAST(:tenant_id AS text), CAST(:journey_id AS uuid), CAST(:pan AS text), CAST(:aadhaar AS text),
        CAST(:mobile AS text), CAST(:gstin AS text), CAST(:dealer_id AS uuid)) AS same(journey_id)
"""

# 2026-11-20: the dealership's other journeys carrying one of these receipt numbers or chassis
# (its last _CHASSIS_TAIL characters).
_SAME_SALE_NUMBERS_SQL = """
    SELECT journey_id
    FROM auditcore.same_file_sale_journeys(
        CAST(:tenant_id AS text), CAST(:journey_id AS uuid), CAST(:dealer_id AS uuid),
        CAST(:receipts AS text[]), CAST(:chassis AS text[])) AS same(journey_id)
"""

# Every PAN and GSTIN on the journeys' documents still on file.
_ACTIVE_TAX_IDS_SQL = f"""
    SELECT f.journey_id, f.field_key, f.effective_value #>> '{{}}' AS value
    FROM auditcore.journey_document_extracted_fields f
    WHERE f.tenant_id = :tenant_id AND f.journey_id = ANY(:journey_ids)
      AND f.field_key IN ('pan_number', 'gstin', 'buyer_gstin', 'customer_gstin')
      AND f.effective_value IS NOT NULL
      AND {_ON_ACTIVE_DOCUMENT}
"""


@dataclass(frozen=True)
class FileIdentity:
    journey_id: UUID
    created_at: datetime
    reference: str | None
    pc_name: str | None
    dealer_name: str | None
    outlet_name: str | None
    pan: str | None
    mobile: str | None
    name: str | None
    model_id: UUID | None
    model_name: str | None
    variant_name: str | None
    closed: bool
    # Who entered the journey (2026-10-31): their own screen beeps on the alert.
    pc_actor_id: str | None = None
    # 2026-11-02: the Aadhaar (12 digits) may stand for the PAN; the
    # dealership, as each numbers its own bookings; and the booking reference
    # numbers on its booking form / docket still on file, normalised
    # (``normalize_booking_reference``), with the one read with the highest
    # confidence as printed.
    aadhaar: str | None = None
    dealer_id: UUID | None = None
    booking_refs: frozenset[str] = frozenset()
    booking_ref_display: str | None = None
    # 2026-11-03: the same file is a mistake within one outlet only.
    outlet_id: UUID | None = None
    # 2026-11-12: the dealer receipt numbers on its receipts still on file, the numbers of
    # its vehicle invoices (DMS / Tally) and its agreed VIN -- the same sale (same_sale_fields).
    receipt_numbers: frozenset[str] = frozenset()
    invoice_numbers: frozenset[str] = frozenset()
    vin: str | None = None
    # 2026-11-14: the buyer's GSTIN (a valid one; "No" or a bare number is none).
    gstin: str | None = None
    # 2026-11-14: every PAN and Aadhaar read on its documents still on file. A file can hold a
    # co-applicant's or guarantor's Aadhaar, or a firm's PAN beside the proprietor's: comparing the
    # one read with the highest confidence called the same customer two people.
    pans: frozenset[str] = frozenset()
    aadhaars: frozenset[str] = frozenset()
    # 2026-11-20: its receipts as number|amount|payer (uc03_duplicate_booking_detection._receipt_key)
    # and the chassis on its vehicle documents (last eight characters) -- what joins a file with
    # no customer on it to its booking (part_of_sale_fields).
    receipt_keys: frozenset[str] = frozenset()
    chassis: frozenset[str] = frozenset()
    # 2026-11-21: the kinds of paper naming a customer it holds (booking form / docket, PAN,
    # Aadhaar, KYC, GST certificate), read or not.
    identity_documents: frozenset[str] = frozenset()
    # 2026-11-23: its booking date -- the booking form's and the first receipt's (either).
    booking_days: frozenset[date] = frozenset()
    # 2026-12-03: one of several sales of its customer, by the PC's own files (see _IDENTITY_SQL):
    # a receipt number then names no one booking (booking_identified).
    one_of_several: bool = False
    # 2026-12-03: the numbers the PC filed this journey's files under (see _IDENTITY_SQL),
    # normalised: two journeys filed under two numbers are told apart by the PC (two_bookings).
    filed_numbers: frozenset[str] = frozenset()
    # 2026-12-05: its booking numbers (their digits) that the dealership's own booking register
    # (the DMS booking dump) lists as a booking of this customer (``_register_bookings``): such a
    # number is not a misread, so two of them are two bookings (``known_two_bookings``).
    dms_bookings: frozenset[str] = frozenset()
    # 2026-12-05: the journeys this booking has been declared not to be -- it was deleted as a
    # copy of them, and the deletion was undone (uc03_deletion_undo; ``declared_apart``).
    apart_from: frozenset[UUID] = frozenset()

    @property
    def nameless(self) -> bool:
        """No customer on the file: no PAN, Aadhaar, mobile or GSTIN read -- a receipt or the
        delivery papers uploaded on their own."""
        return not (self.pans or self.aadhaars or self.pan or self.aadhaar or self.mobile or self.gstin)

    @property
    def unread_customer(self) -> bool:
        """Nameless only because its customer's papers are not read: a booking form, PAN,
        Aadhaar or GST certificate on file with nothing read off it. Not a receipt or delivery
        papers on their own -- another customer's file, maybe (2026-11-21: ADI-BO-261120-026,
        one customer's unread booking form beside another customer's receipt, was joined into
        the receipt's booking on the receipt alone and its booking form replaced the right one)."""
        return self.nameless and bool(self.identity_documents)

    @property
    def model_key(self) -> str:
        return model_family(self.model_name) if self.model_name and self.model_name.strip() else ""

    @property
    def complete(self) -> bool:
        """A PAN or an Aadhaar, the mobile, the customer name and the model --
        everything compared except the booking reference number, whose
        absence keeps the copy with an alert instead."""
        return bool((self.pan or self.aadhaar) and self.mobile and self.name and (self.model_id or self.model_key))

    @property
    def comparable(self) -> bool:
        return self.complete

    @property
    def order_key(self) -> tuple[datetime, str]:
        return (self.created_at, str(self.journey_id))


# The model families of the OEM master (product_models), longest first, read at most every ten
# minutes; and nameplates the master writes as part of another (2026-11-14).
_FAMILY_SECONDS = 600
_EXTRA_FAMILIES = ("BOLEROCAMPER", "BOLEROPICKUP", "MAXXHD", "MAXXCITY")
_families: tuple[float, tuple[str, ...]] = (0.0, ())


def _load_families(connection: Connection) -> None:
    global _families
    import time

    if _families[1] and time.monotonic() - _families[0] < _FAMILY_SECONDS:
        return
    try:
        names = connection.execute(text("SELECT DISTINCT model_name FROM auditcore.product_models")).scalars().all()
    except Exception:
        logger.warning("p2_same_file_model_families_unread", exc_info=True)
        return
    keys = {key for name in names if (key := generation_key(name)) and len(key) >= 3} | set(_EXTRA_FAMILIES)
    _families = (time.monotonic(), tuple(sorted(keys, key=lambda k: (-len(k), k))))


def model_family(model_name: str | None) -> str:
    """The model as one family (product owner 2026-11-14: the same booking showed "MAHINDRA BOLERO
    NEO" on one copy and "BOLERO NEO" on the other; "XUV 3XO" and "MAHINDRA XUV 3XO"; "BOL MAXX PUP
    HD 1.7 VXI" and "MAXX HD 1.7 VXI"; "SCORPIO N Z8S" and "SCORPIO-N Z8L"): the brand word and the
    generation words dropped, then the longest model of the OEM master the name starts with --
    "THAR ROXX" stays apart from "THAR", "BOLERO NEO" from "BOLERO", "XUV3XO EV" from "XUV3XO". A name
    the master does not know is its own family (generation_key), as before."""
    key = normalized_key(model_name)
    key = key.removeprefix("MAHINDRA")
    if key.startswith("NEW") and len(key) > 5:
        key = key[3:]
    key = re.sub(r"^BOL(?:ERO)?(?=MAXX)", "", key)
    key = re.sub(r"^MAXX(?:PUP|PIKUP|PICKUP)", "MAXX", key)
    for family in _families[1]:
        if key.startswith(family):
            return family
    return generation_key(key) if key else ""


def _identities(connection: Connection, *, tenant_id: str, journey_ids: Iterable[UUID]) -> dict[UUID, FileIdentity]:
    ids = list(journey_ids)
    if not ids:
        return {}
    _load_families(connection)
    rows = connection.execute(
        text(_IDENTITY_SQL), {"tenant_id": tenant_id, "journey_ids": ids},
    ).mappings().all()
    out: dict[UUID, FileIdentity] = {}
    for row in rows:
        name = " ".join(str(row["customer_name"] or "").split()) or None
        if name and not person_tokens(name):
            name = None
        refs = [(raw, code) for raw in [*(row["booking_refs"] or []), *(row.get("dms_booking_refs") or [])]
                if (code := normalize_booking_reference(raw))]
        out[UUID(str(row["journey_id"]))] = FileIdentity(
            journey_id=UUID(str(row["journey_id"])),
            created_at=row["created_at_utc"],
            reference=row["journey_reference"],
            pc_name=row["pc_name"],
            pc_actor_id=str(row["pc_actor_id"]) if row["pc_actor_id"] else None,
            dealer_name=row["dealer_name"],
            outlet_name=row["outlet_name"],
            pan=_valid_pan(row["pan"]),
            aadhaar=_valid_aadhaar(row["aadhaar"]),
            dealer_id=UUID(str(row["dealer_id"])) if row["dealer_id"] else None,
            outlet_id=UUID(str(row["outlet_id"])) if row["outlet_id"] else None,
            mobile=_normalize_mobile(row["phone"]),
            name=name,
            model_id=UUID(str(row["model_id"])) if row["model_id"] else None,
            model_name=(str(row["model_name"]).strip() or None) if row["model_name"] else None,
            variant_name=(str(row["variant_name"]).strip() or None) if row["variant_name"] else None,
            closed=bool(row["is_closed"]),
            booking_refs=frozenset(code for _, code in refs),
            booking_ref_display=" ".join(str(refs[0][0]).split()) if refs else None,
            receipt_numbers=_document_numbers(row["receipt_numbers"]),
            invoice_numbers=_document_numbers(row["invoice_numbers"]),
            vin=(str(row["vin"]).strip().upper() or None) if row["vin"] else None,
            gstin=next((g for g in (_valid_gstin(v) for v in row["gstins"] or []) if g), None),
            pans=frozenset(p for p in (_valid_pan(v) for v in row["pan_values"] or []) if p),
            aadhaars=frozenset(a for a in (_valid_aadhaar(v) for v in row["aadhaar_values"] or []) if a),
            receipt_keys=_receipt_keys(row["receipt_rows"]),
            chassis=_chassis(row["chassis_values"], row["vin"]),
            identity_documents=frozenset(str(k) for k in row["identity_documents"] or [] if k),
            booking_days=frozenset(d for d in (row["form_date"], row["first_receipt"]) if d is not None),
            one_of_several=bool(row["one_of_several"]),
            filed_numbers=frozenset(code for raw in row["filed_numbers"] or []
                                    if (code := normalize_booking_reference(raw))),
        )
    return _undone_deletions(connection, tenant_id, _register_bookings(connection, tenant_id, out))


def _undone_deletions(connection: Connection, tenant_id: str,
                      identities: dict[UUID, FileIdentity]) -> dict[UUID, FileIdentity]:
    """Each booking opened again after the system had deleted it as a copy
    (``p2_journey_deletions.restored_journey_id``): the journey kept then is not this booking."""
    rows = connection.execute(
        text("SELECT restored_journey_id, kept_journey_id FROM auditcore.p2_journey_deletions "
             "WHERE tenant_id = :t AND restored_journey_id = ANY(:ids) AND kept_journey_id IS NOT NULL"),
        {"t": tenant_id, "ids": list(identities)},
    ).all()
    for restored, kept in rows:
        identity = identities[UUID(str(restored))]
        identities[identity.journey_id] = replace(identity, apart_from=identity.apart_from | {UUID(str(kept))})
    return identities


# A booking number as the dealership's register and a booking form both print it: its digits.
_REGISTER_DIGITS = 7
_REGISTER_SQL = """
    SELECT DISTINCT r.dealer_id, regexp_replace(COALESCE(r.booking_number, ''), '[^0-9]', '', 'g') AS digits,
           right(regexp_replace(COALESCE(r.mobile, ''), '[^0-9]', '', 'g'), 10) AS mobile, r.customer_name
    FROM auditcore.p2_dms_dump_rows r
    WHERE r.tenant_id = :t AND r.dump_kind = 'BOOKING'
      AND regexp_replace(COALESCE(r.booking_number, ''), '[^0-9]', '', 'g') = ANY(:digits)
"""


def _number_digits(code: str) -> str:
    """The number in a booking reference: its longest run of digits ("B-13351970" -> "13351970")."""
    return max((run for run in _otf_core(code).split("-") if run.isdigit()), key=len, default="")


def _register_bookings(connection: Connection, tenant_id: str,
                       identities: dict[UUID, FileIdentity]) -> dict[UUID, FileIdentity]:
    """Each file's booking numbers that the dealership's own booking register lists as a booking
    of this customer (``FileIdentity.dms_bookings``): the number is a row of that dealership's
    DMS booking dump, and the row carries this file's mobile or a name that is this customer's.
    A number read wrong is not in the register, or is someone else's booking there.

    5 Dec 2026, checking the bookings deleted as duplicates against the register: ADI-RD-261029-015
    (B-13351970) was deleted on 17 Nov as a copy of ADI-RD-261114-032 (B-13351932) -- one
    customer, one model, the numbers two digits apart, so nothing on the papers said two sales.
    The register lists both, booked the same day, two variants. The first has been missing since."""
    wanted = {identity.journey_id: {d for code in identity.booking_refs
                                    if len(d := _number_digits(code)) >= _REGISTER_DIGITS}
              for identity in identities.values() if identity.dealer_id is not None}
    digits = sorted(set().union(*wanted.values())) if wanted else []
    if not digits:
        return identities
    rows = connection.execute(text(_REGISTER_SQL), {"t": tenant_id, "digits": digits}).mappings().all()
    for journey_id, numbers in wanted.items():
        identity = identities[journey_id]
        mobile = re.sub(r"[^0-9]", "", identity.mobile or "")[-10:]
        listed = frozenset(
            str(row["digits"]) for row in rows
            if row["digits"] in numbers and str(row["dealer_id"]) == str(identity.dealer_id)
            and ((mobile and row["mobile"] and mobile == row["mobile"])
                 or same_name(identity.name, " ".join(str(row["customer_name"] or "").split()) or None)))
        if listed:
            identities[journey_id] = replace(identity, dms_bookings=listed)
    return identities


def _receipt_keys(rows: Iterable[Any] | None) -> frozenset[str]:
    out = set()
    for row in rows or []:
        number, amount, payer = (str(row or "").split(chr(31)) + ["", "", ""])[:3]
        code = re.sub(r"[^A-Z0-9]", "", number.upper())
        if _usable_number("R", code) and (key := _receipt_key(code, amount, payer)):
            out.add(key)
    return frozenset(out)


def _chassis(values: Iterable[Any] | None, vin: Any) -> frozenset[str]:
    out = set()
    for value in [*(values or []), vin]:
        code = re.sub(r"[^A-Z0-9]", "", str(value or "").upper())
        if len(code) >= _CHASSIS_TAIL:
            out.add(code[-_CHASSIS_TAIL:])
    return frozenset(out)


_BOOKING_REF_TOKEN = re.compile(r"[A-Z]+|[0-9]+")


def normalize_booking_reference(value: Any) -> str | None:
    """A booking reference number in one spelling (2026-11-02): upper case,
    its letters and numbers only, each run of digits without its leading
    zeros, the runs joined by "-" -- "bk/0012", "BK-12", "BK 12" and "BK12"
    are all "BK-12"; "0000123" is "123". The runs stay apart, so "BK/12/3"
    and "BK/1/23" remain two numbers. None for a placeholder ("NA", "-",
    "0000"), for a value with no digit other than 0, or with fewer than three
    letters and digits -- too little to tell two bookings apart."""
    if is_enquiry_number(value):  # an enquiry number is no booking number (2026-11-23)
        return None
    if value is None:
        return None
    raw = str(value).upper()
    if _placeholder(raw):
        return None
    tokens = _BOOKING_REF_TOKEN.findall(raw)
    if sum(len(t) for t in tokens) < 3:
        return None
    if not any(t.isdigit() and t.strip("0") for t in tokens):
        return None
    return "-".join((t.lstrip("0") or "0") if t.isdigit() else t for t in tokens)


# ── the comparisons ───────────────────────────────────────────────────────────
def same_name(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return False
    left_masked, right_masked = is_masked(left), is_masked(right)
    if left_masked and right_masked:
        return " ".join(left.upper().split()) == " ".join(right.upper().split())
    if left_masked:
        return masked_matches(left, right)
    if right_masked:
        return masked_matches(right, left)
    return same_person(left, right)


def same_model(left: FileIdentity, right: FileIdentity) -> bool:
    """The same SKU model, or one family (model_family): the master holds "SCORPIO N" and "NEW
    SCORPIO N", "THAR" and "NEW THAR 2WD & 4WD" as separate models of one nameplate (2026-11-14)."""
    if left.model_id and right.model_id and left.model_id == right.model_id:
        return True
    return bool(left.model_key) and left.model_key == right.model_key


def _masked(value: str | None) -> str | None:
    if not value:
        return None
    return value if len(value) <= 4 else f"{'X' * (len(value) - 4)}{value[-4:]}"


def mask_aadhaar(value: Any) -> str | None:
    """An Aadhaar number as it may be shown or kept: its last four digits
    only, "XXXX XXXX 1234". The full number is never stored or shown."""
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return f"XXXX XXXX {digits[-4:]}" if len(digits) >= 4 else None


# Words written before the number on a booking form ("OTF No. 15940", "Booking No-019669"):
# not part of the number.
_OTF_LABEL_WORDS = frozenset({"OTF", "NO", "SR", "NUMBER", "NUM", "REF", "BOOKING", "BKG"})


def _otf_core(code: str) -> str:
    """A normalised booking reference number without its label words: "OTF-NO-19669" is "19669"."""
    return "-".join(t for t in code.split("-") if t not in _OTF_LABEL_WORDS)


def _number_core(code: str) -> str | None:
    """A booking number's longest run of digits, when it has six at least: "B-13461311",
    "13461311" and "B13461311" are one booking number."""
    run = max(re.findall(r"\d+", str(code or "")), key=len, default="").lstrip("0")
    return run if len(run) >= 6 else None


def numbers_meet(left: Iterable[str], right: Iterable[str]) -> bool:
    """One booking number on both sides, written either way (2026-12-11): the same normalised
    number, or the same long run of digits. 517 of 588 Drive folders of Mahindra Orissa are
    named "Name-B-13461311"; the folder's number was kept as "13461311" and never equalled the
    booking's "B-13461311", so the delivery file of such a folder was never joined on it."""
    left, right = set(left), set(right)
    if left & right:
        return True
    cores = {c for code in left if (c := _number_core(code))}
    return bool(cores & {c for code in right if (c := _number_core(code))})


def booking_reference_shared(left: FileIdentity, right: FileIdentity) -> bool:
    """Both copies carry the same booking reference number (the OTF), label words aside. A
    duplicate booking is deleted only then (product owner 2026-11-14: "delete should happen only
    for journey which has same OTF" -- one customer can have several bookings, and then only the
    OTF differs)."""
    if left.booking_refs & right.booking_refs:
        return True
    cores = {c for code in left.booking_refs if (c := _otf_core(code)) and any(ch.isdigit() for ch in c)}
    return bool(cores & {_otf_core(code) for code in right.booking_refs})


def same_outlet(left: FileIdentity, right: FileIdentity) -> bool:
    return not (left.outlet_id and right.outlet_id and left.outlet_id != right.outlet_id)


def _all_pans(identity: FileIdentity) -> frozenset[str]:
    return identity.pans | ({identity.pan} if identity.pan else set())


def _all_aadhaars(identity: FileIdentity) -> frozenset[str]:
    return identity.aadhaars | ({identity.aadhaar} if identity.aadhaar else set())


def two_people(new: FileIdentity, existing: FileIdentity) -> bool:
    """Two people (2026-11-14, every value on file counts): PANs read on both with none in
    common; or Aadhaars read on both with none in common and no PAN in common either (a shared
    PAN is the customer; another Aadhaar beside it is a co-applicant's, a guarantor's or a misread)."""
    pans_new, pans_old = _all_pans(new), _all_pans(existing)
    if pans_new and pans_old and not pans_new & pans_old:
        return True
    aadhaar_new, aadhaar_old = _all_aadhaars(new), _all_aadhaars(existing)
    return bool(aadhaar_new and aadhaar_old and not aadhaar_new & aadhaar_old and not pans_new & pans_old)


def same_customer(new: FileIdentity, existing: FileIdentity) -> tuple[bool, bool] | None:
    """(same PAN, same Aadhaar) when the two are one customer: a PAN or an Aadhaar in common
    (any one read on the file, 2026-11-14), and not two people (two_people); None otherwise."""
    same_pan = bool(_all_pans(new) & _all_pans(existing))
    same_aadhaar = bool(_all_aadhaars(new) & _all_aadhaars(existing))
    if not (same_pan or same_aadhaar) or two_people(new, existing):
        return None
    return same_pan, same_aadhaar


def cross_outlet_fields(new: FileIdentity, existing: FileIdentity) -> list[dict[str, Any]] | None:
    """The fields when the two journeys are one customer's booking of one model at two
    different outlets: the same PAN and/or Aadhaar, the same model, and the same customer
    name -- no booking reference number (each dealership numbers its own).

    Product owner 2026-11-17: "mobile number can or cant be same.. same PAN or same aadhar,
    same product type, then ... customer name and mobile number.. mobile number may not be
    same". The mobile is shown, no longer required (until then, 2026-11-03, it was); the
    name is required when both names are known (one not yet read: the PAN or Aadhaar is the
    person). None otherwise."""
    if same_outlet(new, existing):
        return None
    customer = same_customer(new, existing)
    if customer is None:
        return None
    if not ((new.model_id or new.model_key) and same_model(new, existing)):
        return None
    if new.name and existing.name and not same_name(new.name, existing.name):
        return None
    same_pan, same_aadhaar = customer
    fields: list[dict[str, Any]] = []
    if same_pan:
        fields.append({"field": "pan", "label": "PAN", "newValue": _masked(new.pan),
                       "existingValue": _masked(existing.pan), "exact": True})
    if same_aadhaar:
        fields.append({"field": "aadhaar", "label": "Aadhaar", "newValue": mask_aadhaar(new.aadhaar),
                       "existingValue": mask_aadhaar(existing.aadhaar), "exact": True})
    if new.name and existing.name:
        fields.append({"field": "name", "label": "Customer name", "newValue": new.name,
                       "existingValue": existing.name, "exact": True})
    fields += [
        {"field": "mobile", "label": "Mobile", "newValue": _masked(new.mobile),
         "existingValue": _masked(existing.mobile), "exact": bool(new.mobile and new.mobile == existing.mobile)},
        {"field": "model", "label": "Model", "newValue": new.model_name, "existingValue": existing.model_name,
         "exact": bool(new.model_id and new.model_id == existing.model_id) or new.model_name == existing.model_name},
        {"field": "outlet", "label": "Outlet", "newValue": _place(new.dealer_name, new.outlet_name),
         "existingValue": _place(existing.dealer_name, existing.outlet_name), "exact": False},
    ]
    return fields


def cross_outlet_probability(new: FileIdentity, existing: FileIdentity) -> int:
    """How sure the duplicate booking across dealerships is (product owner 2026-11-17: "if
    mobile matches its 100% duplicate, if mobile doesnt match other things matches 90%
    probability"): the PAN or Aadhaar, the model and the name agree in both cases."""
    return 100 if new.mobile and new.mobile == existing.mobile else 90


def matched_fields(new: FileIdentity, existing: FileIdentity) -> list[dict[str, Any]] | None:
    """The fields, as a reviewer should see them, when the two journeys are one
    booking entered twice at one outlet; None otherwise.

    Product owner 2026-11-02: the same PAN and/or the same Aadhaar (either
    one equal is enough; one read on both and different says two people),
    the same mobile, the same model, the same customer name (kept from
    2026-10-31) and the same booking reference number -- within one outlet
    (2026-11-03). Booking numbers read on both copies and none in common: two
    bookings, None. A booking number not read on one copy (or either) still
    returns the fields, with the booking reference row not exact: the caller
    then alerts and keeps the copy (KEPT_NO_BOOKING_REFERENCE), never deletes
    it. The 2026-11-04 rules were added to these, not in their place."""
    if not same_outlet(new, existing):  # another outlet: a duplicate booking across outlets
        return None
    if new.dealer_id and existing.dealer_id and new.dealer_id != existing.dealer_id:
        return None
    customer = same_customer(new, existing)
    if customer is None:
        return None
    if not (new.complete and existing.complete and new.mobile == existing.mobile
            and same_model(new, existing) and same_name(new.name, existing.name)):
        return None
    shared = sorted(new.booking_refs & existing.booking_refs)
    if new.booking_refs and existing.booking_refs and not shared:
        return None
    same_pan, same_aadhaar = customer
    fields: list[dict[str, Any]] = []
    if same_pan:
        fields.append({"field": "pan", "label": "PAN", "newValue": _masked(new.pan),
                       "existingValue": _masked(existing.pan), "exact": True})
    if same_aadhaar:
        fields.append({"field": "aadhaar", "label": "Aadhaar", "newValue": mask_aadhaar(new.aadhaar),
                       "existingValue": mask_aadhaar(existing.aadhaar), "exact": True})
    fields += [
        {"field": "mobile", "label": "Mobile", "newValue": _masked(new.mobile),
         "existingValue": _masked(existing.mobile), "exact": True},
        {"field": "model", "label": "Model", "newValue": new.model_name, "existingValue": existing.model_name,
         "exact": bool(new.model_id and new.model_id == existing.model_id) or new.model_name == existing.model_name},
        {"field": "name", "label": "Customer name", "newValue": new.name, "existingValue": existing.name,
         "exact": new.name == existing.name},
        {"field": "outlet", "label": "Outlet", "newValue": _place(new.dealer_name, new.outlet_name),
         "existingValue": _place(existing.dealer_name, existing.outlet_name), "exact": True},
        {"field": "bookingReference", "label": "Booking reference number",
         "newValue": new.booking_ref_display, "existingValue": existing.booking_ref_display,
         "exact": bool(shared)},
    ]
    return fields


def _document_numbers(values: Iterable[Any] | None) -> frozenset[str]:
    """Receipt / invoice numbers as compared: letters and digits only, upper case, at
    least six characters (a bare "1" or "R-2" identifies nothing)."""
    out = set()
    for value in values or []:
        code = re.sub(r"[^A-Z0-9]", "", str(value or "").upper())
        if len(code) >= 6:
            out.add(code)
    return frozenset(out)


def two_vehicles(left: FileIdentity, right: FileIdentity) -> bool:
    """The two journeys are for two vehicles: each has its VIN and they differ, or (VINs
    not both known) each has a vehicle invoice and they share no number."""
    if left.vin and right.vin:
        return left.vin != right.vin
    return bool(left.invoice_numbers and right.invoice_numbers
                and not left.invoice_numbers & right.invoice_numbers)


def same_sale_fields(new: FileIdentity, existing: FileIdentity) -> list[dict[str, Any]] | None:
    """The fields when the two journeys are one sale uploaded twice at one outlet: a
    booking file, then the delivery file with those documents again (product owner
    2026-11-12, AVINASH PATRA, UTK-PR-261103-001 and UTK-PR-261104-002: "if the same
    details are found but with additional documents then we will update the existing
    booking").

    The same PAN and/or Aadhaar and the same dealer receipt number on both: a dealership
    issues each receipt number once, so one payment is one sale. The mobile, the booking
    reference number, the model and the name are not required here -- on that pair the
    mobile and the booking number each misread by one digit on one copy, and a model
    changed between booking and invoice is common. Never two vehicles (two_vehicles).
    None otherwise; matched_fields is unchanged."""
    if not same_outlet(new, existing):
        return None
    if new.dealer_id and existing.dealer_id and new.dealer_id != existing.dealer_id:
        return None
    customer = same_customer(new, existing)
    if customer is None:
        return None
    shared = sorted(new.receipt_numbers & existing.receipt_numbers)
    if not shared or two_vehicles(new, existing):
        return None
    same_pan, same_aadhaar = customer
    fields: list[dict[str, Any]] = []
    if same_pan:
        fields.append({"field": "pan", "label": "PAN", "newValue": _masked(new.pan),
                       "existingValue": _masked(existing.pan), "exact": True})
    if same_aadhaar:
        fields.append({"field": "aadhaar", "label": "Aadhaar", "newValue": mask_aadhaar(new.aadhaar),
                       "existingValue": mask_aadhaar(existing.aadhaar), "exact": True})
    fields += [
        {"field": "receipt", "label": "Dealer receipt number", "newValue": shared[0],
         "existingValue": shared[0], "exact": True},
        {"field": "mobile", "label": "Mobile", "newValue": _masked(new.mobile),
         "existingValue": _masked(existing.mobile), "exact": bool(new.mobile and new.mobile == existing.mobile)},
        {"field": "model", "label": "Model", "newValue": new.model_name, "existingValue": existing.model_name,
         "exact": bool(new.model_id and new.model_id == existing.model_id) or new.model_name == existing.model_name},
        {"field": "name", "label": "Customer name", "newValue": new.name, "existingValue": existing.name,
         "exact": new.name == existing.name},
        {"field": "outlet", "label": "Outlet", "newValue": _place(new.dealer_name, new.outlet_name),
         "existingValue": _place(existing.dealer_name, existing.outlet_name), "exact": True},
        {"field": "bookingReference", "label": "Booking reference number",
         "newValue": new.booking_ref_display, "existingValue": existing.booking_ref_display,
         "exact": booking_reference_shared(new, existing)},
    ]
    return fields


def part_of_sale_fields(new: FileIdentity, existing: FileIdentity) -> list[dict[str, Any]] | None:
    """A file with no customer on it, joined to its booking (product owner 2026-11-20: "one with
    ID needs to be junk"). A receipt or the delivery papers uploaded on their own carry no PAN,
    Aadhaar, mobile or GSTIN, so the customer's journey is named by an ID and the rules above,
    which all need one of those, could never join it: ADI-RD-261116-037 (Sekh Asakar Alli's
    delivery papers), ADI-BM-261116-002 (Mahirun Bibi's), UTK-PP-261106-001 (Deepak Mallik's),
    ADI-RD-261118-009 and SHI-KB-261024-007 (a receipt each) stayed as duplicates.

    Exactly one of the two is nameless; both of one dealership; and the same receipt (number,
    payer and amount) or the same chassis on both. Never two vehicles: chassis read on both with
    none in common, or models read on both and different. The booking with the customer is kept
    (kept_of); the nameless one is the copy."""
    if not (new.dealer_id and new.dealer_id == existing.dealer_id):
        return None
    if new.nameless == existing.nameless:
        return None
    if new.unread_customer or existing.unread_customer:
        return None
    if new.chassis and existing.chassis and not new.chassis & existing.chassis:
        return None
    same_vehicle = bool(new.chassis & existing.chassis)
    if not same_vehicle and new.model_key and existing.model_key and new.model_key != existing.model_key:
        return None
    receipt = _shares_receipt(new.receipt_keys, existing.receipt_keys)
    if not (same_vehicle or receipt):
        return None
    fields: list[dict[str, Any]] = []
    if receipt:
        number = next(key for key in sorted(new.receipt_keys)
                      if _shares_receipt({key}, existing.receipt_keys)).split("|")[0]
        fields.append({"field": "receipt", "label": "Dealer receipt (number, payer and amount)",
                       "newValue": number, "existingValue": number, "exact": True})
    if same_vehicle:
        tail = min(new.chassis & existing.chassis)
        fields.append({"field": "vin", "label": "Chassis", "newValue": tail, "existingValue": tail, "exact": True})
    fields += [
        {"field": "name", "label": "Customer name", "newValue": new.name, "existingValue": existing.name,
         "exact": new.name == existing.name},
        {"field": "model", "label": "Model", "newValue": new.model_name, "existingValue": existing.model_name,
         "exact": new.model_name == existing.model_name},
        {"field": "outlet", "label": "Outlet", "newValue": _place(new.dealer_name, new.outlet_name),
         "existingValue": _place(existing.dealer_name, existing.outlet_name), "exact": same_outlet(new, existing)},
    ]
    return fields


def one_booking_fields(new: FileIdentity, existing: FileIdentity) -> list[dict[str, Any]] | None:
    """The one rule (product owner 2026-11-14): one dealership, the same model, and the same
    PAN, Aadhaar, mobile or GSTIN -- any one. Never when a PAN or an Aadhaar is read on both and
    differs (two people) or the VINs are read on both and differ (two vehicles). The fields that
    matched, for the alert and the Deleted tab; None otherwise."""
    if not (new.dealer_id and new.dealer_id == existing.dealer_id):
        return None
    if two_people(new, existing):
        return None
    if new.vin and existing.vin and new.vin != existing.vin:
        return None
    # The same chassis is the same vehicle, whatever the model text says (2026-11-14).
    same_vehicle = bool(new.vin and new.vin == existing.vin)
    if not (same_vehicle or same_model(new, existing)):
        return None
    fields: list[dict[str, Any]] = []
    if shared_pan := sorted(_all_pans(new) & _all_pans(existing)):
        fields.append({"field": "pan", "label": "PAN", "newValue": _masked(shared_pan[0]),
                       "existingValue": _masked(shared_pan[0]), "exact": True})
    if shared_aadhaar := sorted(_all_aadhaars(new) & _all_aadhaars(existing)):
        fields.append({"field": "aadhaar", "label": "Aadhaar", "newValue": mask_aadhaar(shared_aadhaar[0]),
                       "existingValue": mask_aadhaar(shared_aadhaar[0]), "exact": True})
    if new.mobile and new.mobile == existing.mobile:
        fields.append({"field": "mobile", "label": "Mobile", "newValue": _masked(new.mobile),
                       "existingValue": _masked(existing.mobile), "exact": True})
    if new.gstin and new.gstin == existing.gstin:
        fields.append({"field": "gstin", "label": "GSTIN", "newValue": new.gstin,
                       "existingValue": existing.gstin, "exact": True})
    if not fields:
        return None
    if same_vehicle:
        fields.append({"field": "vin", "label": "VIN", "newValue": new.vin, "existingValue": existing.vin,
                       "exact": True})
    fields += [
        {"field": "model", "label": "Model", "newValue": new.model_name, "existingValue": existing.model_name,
         "exact": bool(new.model_id and new.model_id == existing.model_id) or new.model_name == existing.model_name},
        {"field": "outlet", "label": "Outlet", "newValue": _place(new.dealer_name, new.outlet_name),
         "existingValue": _place(existing.dealer_name, existing.outlet_name), "exact": same_outlet(new, existing)},
    ]
    return fields


def same_otf_mobile_fields(new: FileIdentity, existing: FileIdentity) -> list[dict[str, Any]] | None:
    """One sale (product owner 2026-11-23): one dealership, the same booking reference number
    (OTF), the same mobile, and the same model or the same booking date ("just add one point
    same model or same booking date") -- whatever the PAN says. "Different PAN is a wrong
    document upload": a delivery file carrying another person's PAN, or a booking form reading
    only "Maxx", kept a booking and its delivery file as two journeys. Never when the VINs are
    read on both and differ (two vehicles). The fields that matched; None otherwise."""
    if not (new.dealer_id and new.dealer_id == existing.dealer_id):
        return None
    if not (new.mobile and new.mobile == existing.mobile and booking_reference_shared(new, existing)):
        return None
    models_agree = same_model(new, existing)
    same_day = sorted(new.booking_days & existing.booking_days)
    if not (models_agree or same_day):
        return None
    if new.vin and existing.vin and new.vin != existing.vin:
        return None
    shown_new = new.booking_ref_display or ", ".join(sorted(new.booking_refs))
    shown_old = existing.booking_ref_display or ", ".join(sorted(existing.booking_refs))
    fields: list[dict[str, Any]] = [
        {"field": "booking_reference", "label": "OTF", "newValue": shown_new, "existingValue": shown_old,
         "exact": True},
        {"field": "mobile", "label": "Mobile", "newValue": _masked(new.mobile),
         "existingValue": _masked(existing.mobile), "exact": True},
    ]
    if two_people(new, existing):
        # Shown as not matching: one of the two PANs is a wrong upload; both are kept on the
        # journey and the customer-identity check asks the PC which (WRONG_DOCUMENT_REVIEW).
        fields.append({"field": "pan", "label": "PAN (one is a wrong upload)",
                       "newValue": ", ".join(sorted(_masked(p) or "" for p in _all_pans(new))),
                       "existingValue": ", ".join(sorted(_masked(p) or "" for p in _all_pans(existing))),
                       "exact": False})
    if same_day:
        fields.append({"field": "booking_date", "label": "Booking date", "newValue": same_day[0].isoformat(),
                       "existingValue": same_day[0].isoformat(), "exact": True})
    fields += [
        {"field": "model", "label": "Model", "newValue": new.model_name, "existingValue": existing.model_name,
         "exact": models_agree},
        {"field": "outlet", "label": "Outlet", "newValue": _place(new.dealer_name, new.outlet_name),
         "existingValue": _place(existing.dealer_name, existing.outlet_name), "exact": same_outlet(new, existing)},
    ]
    return fields


def same_file_fields(new: FileIdentity, existing: FileIdentity) -> list[dict[str, Any]] | None:
    """One booking uploaded twice: the one rule (one_booking_fields, 2026-11-14). The earlier
    conditions (matched_fields: the name and booking reference number; same_sale_fields: the
    receipt) no longer decide it -- requiring them is what kept letting duplicates through.
    The same receipt number still finds one sale whose model was written differently on the
    booking form and on the invoice (same_sale_fields, 2026-11-12): more duplicates, not fewer."""
    return (one_booking_fields(new, existing) or same_otf_mobile_fields(new, existing)
            or same_sale_fields(new, existing) or part_of_sale_fields(new, existing))


def page_counts(connection: Connection, *, tenant_id: str, journey_ids: Iterable[UUID]) -> dict[UUID, int]:
    """Pages on file per journey (not cancelled): the copy kept is the one with more (2026-11-14)."""
    ids = list(journey_ids)
    return {UUID(str(j)): int(n) for j, n in connection.execute(
        text("SELECT journey_id, count(*) FROM auditcore.p2_document_queue WHERE tenant_id=:t "
             "AND journey_id = ANY(:ids) AND unit_kind='PAGE' AND queue_status <> 'CANCELLED' GROUP BY journey_id"),
        {"t": tenant_id, "ids": ids},
    ).all()}


def kept_of(group: list[FileIdentity], pages: dict[UUID, int]) -> FileIdentity:
    """The journey kept: more pages; on a tie the newer one ("new file has pages equal to or more
    than first file: delete the previous booking", 2026-11-14). A journey with the customer on it
    is always kept over one without (2026-11-20: the one named by an ID is the junk)."""
    return max(group, key=lambda identity: (not identity.nameless, pages.get(identity.journey_id, 0),
                                            identity.order_key))


def pages_in_flight(connection: Connection, *, tenant_id: str, journey_id: UUID) -> bool:
    """Pages of the journey still being read: the delete waits for them, so what they hold can be
    copied to the kept journey."""
    from audit_core.uc03_p2_journey_views import _IN_FLIGHT

    return bool(connection.execute(
        text("SELECT EXISTS (SELECT 1 FROM auditcore.p2_document_queue WHERE tenant_id=:t AND journey_id=:j "
             "AND queue_status = ANY(:statuses))"),
        {"t": tenant_id, "j": journey_id, "statuses": list(_IN_FLIGHT)},
    ).scalar_one())


def declared_apart(new: FileIdentity, existing: FileIdentity) -> bool:
    """One of the two was deleted as a copy of the other and the deletion was undone: by that
    decision they are two bookings, whatever they share. Never deleted or joined again."""
    return existing.journey_id in new.apart_from or new.journey_id in existing.apart_from


def known_two_bookings(new: FileIdentity, existing: FileIdentity) -> bool:
    """Two bookings by the dealership's own booking register: each file carries a booking number
    the register lists as this customer's booking (``dms_bookings``), of one dealership, and
    none in common. Then neither number is a misread of the other, however close they are.

    The product owner's rules read together: a duplicate is deleted only on the same OTF, as
    one customer can have several bookings (2026-11-14); a receipt or a VIN joins two files
    "whatever the OTF was read as" because reading goes wrong (2026-11-17, "its reading problem
    of system"). Where the register shows both numbers are real, nothing was read wrong: the
    first rule stands, and a receipt in common is for the Team Lead (2026-11-20)."""
    if not (new.dealer_id and new.dealer_id == existing.dealer_id) or booking_reference_shared(new, existing):
        return False
    return bool(new.dms_bookings and existing.dms_bookings and not new.dms_bookings & existing.dms_bookings)


def _booking_numbers_differ(new: FileIdentity, existing: FileIdentity) -> bool:
    """A booking number read on both files and no two of them the same number: not equal, not
    one inside the other, and more than two characters apart ("13-1332333" and "13-13323332"
    are one number misread; "B-13312341" and "B-13348112" are two bookings) -- or, however
    close, each a booking in the dealership's register (``known_two_bookings``: "B-13351932"
    and "B-13351970", booked minutes apart by one customer)."""
    from audit_core.uc03_p2_file_identity import _edits

    digits = _number_digits
    left = {d for code in new.booking_refs if (d := digits(code))}
    right = {d for code in existing.booking_refs if (d := digits(code))}
    if not left or not right or booking_reference_shared(new, existing):
        return False
    if known_two_bookings(new, existing):
        return True
    return not any(a == b or (min(len(a), len(b)) >= 5 and (a in b or b in a)) or _edits(a, b, 2) <= 2
                   for a in left for b in right)


def _same_kind_of_number(left: str, right: str) -> bool:
    """Two booking numbers written the same way -- "27-M-3598" and "27-M-3631", "44" and "47",
    "B-13412393" and "B-1340993": the same letters, each run of digits the same length give or
    take one. Not a dealership's docket number against the OEM's order number, which can be one
    booking's two numbers ("109" on the booking form, "B-13277475" on the delivery papers:
    ADI-RA-261119-001 and ADI-BO-261202-055)."""
    a, b = _otf_core(left).split("-"), _otf_core(right).split("-")
    return len(a) == len(b) and all(
        (abs(len(x) - len(y)) <= 1) if (x.isdigit() and y.isdigit()) else x == y for x, y in zip(a, b, strict=True))


def two_bookings(new: FileIdentity, existing: FileIdentity) -> bool:
    """The customer's two bookings, not one booking uploaded twice: a booking number read on
    both, written the same way (``_same_kind_of_number``) and none in common; no receipt and no
    chassis in common; and the numbers are known to be two -- the PC filed the two under two
    numbers (two Drive folders, or two numbered files of a drop), or the numbers read are
    clearly apart (``_booking_numbers_differ``: not a digit or two misread). Two numbers one
    digit apart with nothing filed, or a docket number against an order number, stay for the
    Team Lead: that can be one booking.

    Product owner 2026-11-01: "two bookings of the same customer that share no booking number,
    receipt or chassis, and have different booking numbers or vehicles, are the customer's
    separate bookings, not a duplicate"; 2026-11-14: one customer can have several bookings and
    then only the OTF differs. The duplicate-booking check has followed that since 1 Nov
    (uc03_duplicate_booking_detection.different_bookings); this check did not. 3 Dec 2026:
    three Drive folders of one customer, each named with its own OTF and each form printing
    that OTF (UTK-SB-261203-001, -002, -003): the duplicate-booking check closed its finding,
    while this check put "Same file being uploaded ... the OTF differs ... the Team Lead
    decides" on every screen and the drop recorded two of the three as kept for review."""
    if declared_apart(new, existing):
        return True
    if not (new.booking_refs and existing.booking_refs) or booking_reference_shared(new, existing):
        return False
    if (new.receipt_numbers & existing.receipt_numbers or _shares_receipt(new.receipt_keys, existing.receipt_keys)
            or new.chassis & existing.chassis or (new.vin and new.vin == existing.vin)):
        return False
    if not any(_same_kind_of_number(a, b) for a in new.booking_refs for b in existing.booking_refs):
        return False
    # Filed by the PC under the other one's booking number: the PC says it is that booking.
    if new.filed_numbers & existing.booking_refs or existing.filed_numbers & new.booking_refs:
        return False
    filed_apart = bool(new.filed_numbers and existing.filed_numbers
                       and not new.filed_numbers & existing.filed_numbers)
    return filed_apart or _booking_numbers_differ(new, existing)


def two_sales_on_paper(new: FileIdentity, existing: FileIdentity) -> bool:
    """The two files' own papers say they are two sales, whatever receipt number they share
    (product owner 2026-11-20: "the same receipt on two bookings of different vehicles is still
    reported and the TL decides"; 2026-11-14: one customer can have several bookings, deleted
    only on the same OTF). Either:

    - two customers: a name on both that is not one person's, and no PAN in common (a firm and
      its proprietor share the PAN and are one customer); or
    - two vehicles: a model on both of two different families, and two different booking numbers.

    Found 2026-12-02 in the deletions made so far: ADI-RD-261124-008 (another customer's
    booking, another model and another booking number, deleted on a shared receipt number and
    an Aadhaar found in both files) and UTK-JI-261026-008 (the customer's booking of another
    model under another booking number, 25 documents)."""
    names = bool(new.name and existing.name) and not same_name(new.name, existing.name)
    if names and not _all_pans(new) & _all_pans(existing):
        return True
    models = (bool((new.model_id or new.model_key) and (existing.model_id or existing.model_key))
              and not same_model(new, existing))
    return models and _booking_numbers_differ(new, existing)


def booking_identified(new: FileIdentity, existing: FileIdentity) -> bool:
    """The copy is known to be the same booking: the OTF in common, or -- whatever the OTF was
    read as -- the same dealer receipt number with the same customer, or the same VIN.
    Otherwise it is kept and alerted (KEPT_NO_BOOKING_REFERENCE).

    Product owner 2026-11-17 ("its reading problem of system", "i cant tell PC to improve,
    system has to improve"): ASHOK BEHERA, ADI-BO-261115-003 / ADI-BM-261116-031 -- the same
    booking form, scanned twice, read INV-3693 on one copy and 3714 on the other, so the copy
    was kept for the Team Lead although both carry dealer receipt AMCB336272627. A customer's
    second booking has its own receipt and its own vehicle: one receipt number, or one VIN,
    is one booking, so a misread OTF no longer keeps the copy.

    2026-12-02: never on a receipt number alone when the two files' own papers say they are two
    sales (``two_sales_on_paper``) -- only the same booking number or the same VIN joins those;
    otherwise the Team Lead decides.

    2026-12-03: nor when either file is one of several sales of its customer by the PC's own
    files (``one_of_several``). One receipt can be for several vehicles of a fleet buyer: the
    same receipt number is in two of one customer's four delivery files (ADI-BO-261203-005,
    docket 044, and ADI-BO-261203-008, docket 047, each its own chassis). The settle took the
    first to be the booking ADI-RD-261103-005 (docket 047) and only a Document Intelligence
    error stopped the join. The model is the same on all four, so ``two_sales_on_paper`` does
    not tell them apart.

    2026-12-05: nor when the dealership's own booking register lists the two files' booking
    numbers as two bookings (``known_two_bookings``). A customer who books two vehicles at once
    gets two numbers close together and may pay for both on one receipt: ADI-RD-261029-015
    (B-13351970) and ADI-RD-261114-032 (B-13351932), one model, two variants, both in the
    register, deleted as one on 17 Nov.

    Never a booking opened again after it was deleted as a copy of the other
    (``declared_apart``)."""
    if declared_apart(new, existing):
        return False
    if booking_reference_shared(new, existing):
        return True
    if (two_sales_on_paper(new, existing) or new.one_of_several or existing.one_of_several
            or known_two_bookings(new, existing)):
        return bool(new.vin and new.vin == existing.vin and not two_people(new, existing))
    if same_sale_fields(new, existing) is not None:
        return True
    # A file with no customer on it, joined by its receipt or chassis (2026-11-20).
    if part_of_sale_fields(new, existing) is not None:
        return True
    # A dealer receipt number is the dealership's own series, not an outlet's: the same receipt
    # and the same customer at two outlets of one dealership is one booking too (2026-11-17:
    # ADI-RD-261027-013 / ADI-BM-261114-014, receipt AMCB301852627, held for the Team Lead).
    same_dealer = bool(new.dealer_id and new.dealer_id == existing.dealer_id)
    if (same_dealer and new.receipt_numbers & existing.receipt_numbers
            and same_customer(new, existing) is not None and not two_vehicles(new, existing)):
        return True
    return bool(new.vin and new.vin == existing.vin and not two_people(new, existing))


def document_counts(connection: Connection, *, tenant_id: str, journey_ids: Iterable[UUID]) -> dict[UUID, int]:
    """Documents on file (ACTIVE) per journey."""
    ids = list(journey_ids)
    return {UUID(str(j)): int(n) for j, n in connection.execute(
        text("SELECT journey_id, count(*) FROM auditcore.evidence WHERE tenant_id=:t AND journey_id = ANY(:ids) "
             "AND association_status='ACTIVE' GROUP BY journey_id"),
        {"t": tenant_id, "ids": ids},
    ).all()}


def _otf_reason(new: FileIdentity, existing: FileIdentity) -> str:
    """Why a duplicate booking is kept: no OTF in common (2026-11-14)."""
    if new.booking_refs and existing.booking_refs:
        return (f"the OTF differs ({new.booking_ref_display or 'new file'} against "
                f"{existing.booking_ref_display or existing.reference or 'the earlier journey'}): the customer "
                "may have two bookings, so the Team Lead decides")
    return _no_booking_reference_reason(new, existing) + ", so it is not deleted; the Team Lead decides"


def _no_booking_reference_reason(new: FileIdentity, existing: FileIdentity) -> str:
    if not new.booking_refs and not existing.booking_refs:
        where = "either copy"
    elif not new.booking_refs:
        where = f"the new file {new.reference or ''}".rstrip()
    else:
        where = existing.reference or "the earlier journey"
    return f"the booking reference number was not read on {where}"


def is_individual_pan(pan: str | None) -> bool:
    return bool(pan) and len(pan) == 10 and pan[3] == _INDIVIDUAL_HOLDER


# Words of a business's name not already in uc03_p2_names' company / firm words.
_BUSINESS_WORDS = frozenset({"CO", "AGENCIES", "CONSTRUCTION", "INFRA", "TRADERS", "SERVICES"})


def looks_like_company(name: str | None) -> bool:
    """A customer name that is a company's or a firm's ("M/S ...", "... PVT
    LTD", "... ENTERPRISES", "... & CO.")."""
    if not name:
        return False
    words = set("".join(ch if ch.isalnum() else " " for ch in name.upper()).split())
    return _is_company(name) or is_firm_name(name) or bool(words & _BUSINESS_WORDS)


def business_reason(connection: Connection, *, tenant_id: str, files: list[FileIdentity]) -> str | None:
    """Why this booking may be a company's or firm's although the PAN read as
    the customer's is an individual's (review of #594: a company buying with
    its signatory's personal PAN). None when nothing says so. Then the new
    file is never deleted, only alerted and kept for review."""
    for identity in files:
        # A copy matched on its Aadhaar may carry no PAN: an Aadhaar is an
        # individual's, so only a PAN read and not an individual's counts.
        if identity.pan and not is_individual_pan(identity.pan):
            return "the PAN is not an individual's"
    for identity in files:
        if looks_like_company(identity.name):
            return "the customer name is a company's or firm's"
    rows = connection.execute(
        text(_ACTIVE_TAX_IDS_SQL), {"tenant_id": tenant_id, "journey_ids": [f.journey_id for f in files]},
    ).mappings().all()
    for row in rows:
        if row["field_key"] == "pan_number":
            pan = _valid_pan(row["value"])
            if pan and not is_individual_pan(pan):
                return "a company or firm PAN is on file"
    # A sole proprietor's GSTIN is built on their own personal PAN (2026-11-01:
    # Prahallad Behera's 21BYXPB9740G1Z8 on PAN BYXPB9740G; Binapani Panda,
    # Bishnu Charan Samal): it does not make the customer a company, so it is
    # not a reason to keep the copy.
    from audit_core.uc03_p2_file_identity import gstin_pan

    own = {identity.pan for identity in files if identity.pan}

    def a_business_gstin(value: Any) -> bool:
        return _valid_gstin(value) and gstin_pan(value) not in own

    for row in rows:
        if row["field_key"] != "pan_number" and a_business_gstin(row["value"]):
            return "a GSTIN is on file"
    for identity in files:
        if a_business_gstin(_buyer_gstin(connection, tenant_id=tenant_id, journey_id=identity.journey_id)):
            return "a GSTIN is on file"
    return None


# ── the alert ─────────────────────────────────────────────────────────────────
def _place(dealer: str | None, outlet: str | None) -> str:
    parts = [p for p in (dealer, outlet) if p and p.strip()]
    if len(parts) == 2 and parts[0].strip().lower() == parts[1].strip().lower():
        parts = parts[:1]
    return "/".join(parts) or "unknown dealership"


def alert_body(payload: dict[str, Any], outcome: str) -> str:
    # "The copy" is the journey deleted or held (fewer pages), whichever was opened first
    # (2026-11-17: an older file was called "the new file").
    new = payload.get("newJourney") or {}
    existing = payload.get("existingJourney") or {}
    who = (f"{payload.get('customerName') or 'Unknown customer'}, {payload.get('model') or 'unknown model'}, "
           f"PC {new.get('pcName') or 'unknown'}, {_place(new.get('dealerName'), new.get('outletName'))}")
    ref = new.get("reference") or "the copy"
    kept = payload.get("keptReason") or "the PAN is not an individual's"
    labels = [str(f.get("label") or "").replace("Customer name", "customer name").replace("Receipt number",
              "receipt number").replace("Booking reference number", "booking reference number")
              .replace("Mobile", "mobile").replace("Model", "model")
              for f in payload.get("matchedFields") or []
              if f.get("field") != "bookingReference" or f.get("exact")] or ["PAN", "mobile", "customer name", "model"]
    on = labels[0] if len(labels) == 1 else f"{', '.join(labels[:-1])} and {labels[-1]}"
    matches = (f"It matches {existing.get('reference') or 'the journey kept'} "
               f"(PC {existing.get('pcName') or 'unknown'}, "
               f"{_place(existing.get('dealerName'), existing.get('outletName'))}) "
               f"on {on}.")
    what = {
        DELETED: (f"The copy {ref} was deleted"
                  + (f" after its {', '.join(payload['carriedDocuments']).replace('_', ' ')} "
                     f"{'was' if len(payload['carriedDocuments']) == 1 else 'were'} added to "
                     f"{existing.get('reference') or 'the journey kept'}."
                     if payload.get("carriedDocuments") else ".")),
        PENDING_DELETE: f"The copy {ref} is being deleted.",
        KEPT_NOT_INDIVIDUAL: (f"The copy {ref} was kept for review: {kept} "
                              "(a company or firm may book two identical vehicles)."),
        KEPT_CHANGED: (f"The copy {ref} was kept for review: "
                       f"{payload.get('keptReason') or 'it no longer matches'}."),
        REMOVED: f"The copy {ref} has been removed.",
        KEPT_REVIEWED: f"The copy {ref} was kept for review: its documents are already marked reviewed.",
        KEPT_OWN_DOCUMENTS: (f"The copy {ref} was kept for review: it holds "
                             f"{payload.get('keptReason') or 'documents the journey kept does not'}."),
        KEPT_CLOSED: f"The copy {ref} was kept for review: it is already closed.",
        KEPT_NO_BOOKING_REFERENCE: (f"The copy {ref} was kept for review: "
                                    f"{payload.get('keptReason') or 'the booking reference number was not read'}."),
        DELETE_FAILED: f"The copy {ref} could not be deleted; the Team Lead has been told.",
    }.get(outcome, f"The copy is {ref}.")
    return f"{ALERT_TITLE} — {who}. {what} {matches}"


def _journey_view(identity: FileIdentity) -> dict[str, Any]:
    return {
        "journeyId": str(identity.journey_id),
        "reference": identity.reference,
        "pcName": identity.pc_name,
        "pcActorId": identity.pc_actor_id,
        "dealerName": identity.dealer_name,
        "outletName": identity.outlet_name,
        "createdAtUtc": identity.created_at.isoformat() if identity.created_at else None,
    }


def publish_alert(connection: Connection, *, tenant_id: str, journey_id: UUID, outcome: str,
                  kept_reason: str | None = None) -> bool:
    """Publish the same-file alert of a journey with its outcome (for 24 hours).
    True when a PENDING alert was published; an alert already published is
    left as it is."""
    row = connection.execute(
        text(
            "SELECT alert_id, payload FROM auditcore.p2_tenant_alerts "
            "WHERE tenant_id=:t AND alert_kind=:k AND subject_journey_id=:j AND alert_status='PENDING' "
            "FOR UPDATE"
        ),
        {"t": tenant_id, "k": ALERT_KIND, "j": journey_id},
    ).mappings().one_or_none()
    if row is None:
        return False
    payload = {**dict(row["payload"] or {}), "outcome": outcome}
    if kept_reason:
        payload["keptReason"] = kept_reason
    connection.execute(
        text(
            """
            UPDATE auditcore.p2_tenant_alerts
            SET alert_status='PUBLISHED', outcome=:outcome, body=:body, payload=CAST(:payload AS jsonb),
                published_at_utc=now(), expires_at_utc=now() + (:hours * interval '1 hour'), updated_at_utc=now()
            WHERE tenant_id=:t AND alert_id=:a
            """
        ),
        {"t": tenant_id, "a": row["alert_id"], "outcome": outcome, "body": alert_body(payload, outcome),
         "payload": json.dumps(payload, default=str), "hours": ALERT_HOURS},
    )
    logger.info("p2_same_file_alert_published", tenant_id=tenant_id, journey_id=str(journey_id), outcome=outcome)
    return True


def close_pending_alert(connection: Connection, *, tenant_id: str, journey_id: UUID) -> bool:
    """A journey deleted by any path while its same-file alert waits: the
    alert goes out as removed (its delete item went with the journey)."""
    return publish_alert(connection, tenant_id=tenant_id, journey_id=journey_id, outcome=REMOVED)


def documents_only_on(connection: Connection, *, tenant_id: str, new_journey_id: UUID,
                      existing_journey_id: UUID) -> list[str]:
    """The kinds of document on file on the new journey and on none of the
    earlier one's (2026-11-01): deleting it would lose them -- Sarbeswar
    Pradhan's Tally invoice was only on his second booking, Susama Naik's
    booking form only on her first. A dealer and a payment receipt are one
    kind, as are a booking form and a docket."""
    from audit_core.uc03_document_capture_v2 import _canonical_document_type

    rows = connection.execute(
        text("SELECT journey_id, document_type_key FROM auditcore.evidence WHERE tenant_id=:t "
             "AND journey_id = ANY(:ids) AND association_status='ACTIVE'"),
        {"t": tenant_id, "ids": [new_journey_id, existing_journey_id]},
    ).all()

    def kind(key: Any) -> str:
        canonical = _canonical_document_type(str(key or ""))
        return "booking_form" if canonical in {"booking_form", "booking_docket"} else canonical

    new_kinds = {kind(k) for j, k in rows if UUID(str(j)) == new_journey_id}
    existing_kinds = {kind(k) for j, k in rows if UUID(str(j)) == existing_journey_id}
    return sorted(new_kinds - existing_kinds)


# Receipts: a customer can have several, so one is carried when its number is new.
_RECEIPT_KINDS = frozenset({"dealer_receipt", "payment_receipt"})
# A page not typed yet is carried: nothing says the earlier journey has it.
_UNTYPED_KINDS = frozenset({"document", "unknown", "other", "unclassified"})
_GONE_UNITS = ("CANCELLED", "MERGED")
# The customer's identity papers: carried even when the kept journey holds the kind, if the two
# journeys' PANs differ (2026-11-23) -- one of them is a wrong upload, and deleting the copy must
# not lose the right one.
_IDENTITY_KINDS = frozenset({"pan_card", "aadhaar", "customer_kyc"})


@dataclass(frozen=True)
class CarryPlan:
    """What the copy holds that the earlier journey does not, by page fingerprint: the
    document units to copy, the kinds they are (for the alert), and a reason to keep the
    copy instead when some of it is not settled as the customer's."""
    kinds: tuple[str, ...]
    units: tuple[dict[str, Any], ...]
    unsure: str | None
    # Every page of the copy is on the earlier journey already, by fingerprint (2026-11-12).
    identical: bool = False


def _unit_pages(unit: dict[str, Any]) -> list[int]:
    return [int(p) for p in (unit["page_numbers"] or [unit["page_number"]]) if p is not None]


def carry_plan(connection: Connection, *, tenant_id: str, new: FileIdentity, existing: FileIdentity) -> CarryPlan:
    """Product owner 2026-11-03: "if we are having fingerprint scan then it's better to use it
    and make the system more reliable and avoid any loss of document". A page of the copy is
    the earlier journey's already when a page with the same fingerprint (page_sha256, the
    SHA-256 of the split page) was uploaded to it; every other page is new. Each document
    unit of the copy holding a new page is carried whole (a multi-page document stays one).
    Kept instead, never deleted, when a new page's file is not judged the customer's
    (UNKNOWN, or not judged yet), when the copy holds another customer's file (FOREIGN),
    or when a new page has no stored unit to copy yet."""
    ref = existing.reference or "the earlier journey"
    on_existing = {str(sha) for sha in connection.execute(
        text("SELECT DISTINCT page_sha256 FROM auditcore.p2_document_queue WHERE tenant_id=:t AND journey_id=:j "
             "AND unit_kind='PAGE' AND page_sha256 IS NOT NULL AND queue_status <> 'CANCELLED'"),
        {"t": tenant_id, "j": existing.journey_id},
    ).scalars().all()}
    # A page that failed on our side and was swept at day end (a page Document Intelligence
    # refused as blurred, or one an AI outage stopped) is carried too, to be read on the booking
    # (2026-12-11, live: ADI-BM-261201-018 joined RAKESH KUMAR DASH's booking with its 10 read
    # pages, and the 13 refused ones -- the gate pass among them -- were deleted with it).
    from audit_core.uc03_p2_our_side_reupload import (
        _OUR_SIDE_SQL,
        OUR_SIDE_CODES,
        OUR_SIDE_ERROR,
    )
    from audit_core.uc03_p2_runtime import swept_pending_sql

    swept_ours = f"(({swept_pending_sql('q')}) AND {_OUR_SIDE_SQL})"
    rows = [dict(r) for r in connection.execute(
        text(
            f"""
            SELECT q.queue_id, q.batch_id, q.unit_kind, q.page_number, q.page_numbers, q.page_sha256, q.di_document_id,
                   q.page_object_key, q.queue_status, q.classified_document_type, q.merged_into_queue_id,
                   {swept_ours} AS swept_ours,
                   b.original_filename, b.content_type, b.identity_status, b.batch_status, b.uploaded_by_actor_id,
                   (SELECT e.document_type_key FROM auditcore.evidence e
                     WHERE e.tenant_id=q.tenant_id AND e.journey_id=q.journey_id AND e.di_document_id=q.di_document_id
                     ORDER BY (e.association_status='ACTIVE') DESC LIMIT 1) AS document_type_key
            FROM auditcore.p2_document_queue q
            JOIN auditcore.p2_upload_batches b ON b.tenant_id=q.tenant_id AND b.batch_id=q.batch_id
            WHERE q.tenant_id=:t AND q.journey_id=:j AND (q.queue_status <> 'CANCELLED' OR {swept_ours})
              AND b.batch_status <> 'CANCELLED'
            """
        ),
        {"t": tenant_id, "j": new.journey_id, "codes": list(OUR_SIDE_CODES), "system_error": OUR_SIDE_ERROR},
    ).mappings().all()]
    del ref  # 2026-11-14: nothing keeps the copy any more; the reasons below are gone
    pages = [r for r in rows if r["unit_kind"] == "PAGE"]
    fresh = [p for p in pages if not p["page_sha256"] or str(p["page_sha256"]) not in on_existing]
    if not fresh:
        return CarryPlan(kinds=(), units=(), unsure=None, identical=bool(pages))  # the same set of documents
    # The unit that holds each new page: the document it was merged into, or the page itself.
    # Product owner 2026-11-14 (one rule, nothing keeps the copy): another customer's file
    # (FOREIGN) is not carried to this customer's booking; a file not judged yet is carried (it
    # was uploaded to this customer's booking); a page with no stored document (its reading
    # failed) has nothing to copy. The delete itself waits while pages are still being read.
    units: dict[str, dict[str, Any]] = {}
    by_id = {str(r["queue_id"]): r for r in rows}
    for page in fresh:
        if page["identity_status"] == "FOREIGN":
            continue
        unit = by_id.get(str(page["merged_into_queue_id"])) if page["merged_into_queue_id"] else page
        if unit is None or not unit["page_object_key"] or (
                unit["queue_status"] in _GONE_UNITS and not unit["swept_ours"]):
            continue
        units[str(unit["queue_id"])] = {**unit, "document_type_key": unit["document_type_key"]
                                        or unit["classified_document_type"] or "document"}
    # Only what the earlier journey does not have (product owner 2026-11-12: "add additional
    # documents"): a PC re-photographs the PAN, booking docket and receipt for the delivery
    # file, so those pages differ by fingerprint yet are documents the journey already holds.
    # A kind it already holds is not copied again; a receipt is, when its number is new.
    held = {str(k) for k in connection.execute(
        text("SELECT DISTINCT document_type_key FROM auditcore.evidence WHERE tenant_id=:t AND journey_id=:j "
             "AND association_status='ACTIVE' AND document_type_key IS NOT NULL"),
        {"t": tenant_id, "j": existing.journey_id},
    ).scalars().all()}
    pans_differ = two_people(new, existing)
    carried: dict[str, dict[str, Any]] = {}
    for key, unit in units.items():
        kind = str(unit["document_type_key"])
        if pans_differ and kind in _IDENTITY_KINDS:
            carried[key] = unit
            continue
        if kind in _RECEIPT_KINDS:
            numbers = _document_numbers(connection.execute(
                text("SELECT f.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields f "
                     "WHERE f.tenant_id=:t AND f.journey_id=:j AND f.di_document_id=:d AND f.field_key='receipt_number'"),
                {"t": tenant_id, "j": new.journey_id, "d": unit["di_document_id"]},
            ).scalars().all()) if unit["di_document_id"] else frozenset()
            if numbers and numbers <= existing.receipt_numbers:
                continue
        elif kind in held and kind not in _UNTYPED_KINDS:
            continue
        carried[key] = unit
    kinds = tuple(sorted({str(u["document_type_key"]) for u in carried.values()}))
    return CarryPlan(kinds=kinds, units=tuple(carried.values()), unsure=None)


def _own_documents_reason(connection: Connection, *, tenant_id: str, new: FileIdentity,
                          existing: FileIdentity) -> str | None:
    """Why the copy must be kept for what it alone holds: only when some of it is not settled
    as the customer's; what is the customer's is carried to the earlier journey (2026-11-03)."""
    return carry_plan(connection, tenant_id=tenant_id, new=new, existing=existing).unsure


# Product owner 2026-11-12: "maintain a count of duplicate uploads for each PC from now
# onwards.. one which are deleted.. it should be going in the daily tracker of PC and TL /PM
# executive". Counted from that message on, by the day the copy was uploaded.
DUPLICATE_UPLOADS_COUNTED_FROM = datetime(2026, 11, 12, 11, 45, tzinfo=UTC)


def duplicate_uploads_deleted(connection: Connection, *, tenant_id: str, start: datetime, end: datetime,
                              pc_actor_id: str | None = None) -> list[dict[str, Any]]:
    """The copies deleted as the same file (or the same sale) uploaded again, by the journey
    they were: outlet, the PC who uploaded it and when (journey_created_at_utc), uploaded in
    [start, end) and not before DUPLICATE_UPLOADS_COUNTED_FROM. The Project Tracker and My
    Tracker count these under the PC."""
    rows = connection.execute(
        text(
            """
            SELECT d.journey_id, d.outlet_id, d.pc_actor_id, d.journey_created_at_utc AS uploaded_at
            FROM auditcore.p2_journey_deletions d
            WHERE d.tenant_id = :t AND d.deletion_kind = :kind AND d.deletion_status = 'COMPLETED'
              AND d.journey_created_at_utc >= GREATEST(CAST(:s AS timestamptz), CAST(:from_ AS timestamptz))
              AND d.journey_created_at_utc < :e
              AND (CAST(:pc AS text) IS NULL OR d.pc_actor_id = :pc)
            """
        ),
        {"t": tenant_id, "kind": DELETION_KIND, "s": start, "e": end, "from_": DUPLICATE_UPLOADS_COUNTED_FROM,
         "pc": pc_actor_id},
    ).mappings().all()
    return [dict(r) for r in rows]


def identical_documents(connection: Connection, *, tenant_id: str, new: FileIdentity,
                        existing: FileIdentity) -> bool:
    """Every page of the copy is already on the kept journey, by page fingerprint: exactly
    the same documents (product owner 2026-11-12). A copy with no page at all is not."""
    has_pages = connection.execute(
        text("SELECT EXISTS (SELECT 1 FROM auditcore.p2_document_queue WHERE tenant_id=:t AND journey_id=:j "
             "AND unit_kind='PAGE' AND queue_status <> 'CANCELLED')"),
        {"t": tenant_id, "j": new.journey_id},
    ).scalar_one()
    if not has_pages:
        return False
    return carry_plan(connection, tenant_id=tenant_id, new=new, existing=existing).identical


def carry_documents(engine: Engine, *, tenant_id: str, new_journey_id: UUID, existing_journey_id: UUID) -> list[str]:
    """Carry the documents only the copy holds to the earlier journey, as new uploads there:
    a document already read moves with its reading (uc03_duplicate_merge._move_unit), one
    never read is split and read there (_copy_unit); idempotent, one fixed upload per unit.
    Returns the kinds carried; nothing when there is nothing to carry or it is not all the
    customer's."""
    from audit_core.db import set_tenant_context
    from audit_core.uc03_duplicate_merge import NoReadingToMove, _copy_unit, _move_unit

    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        files = _identities(connection, tenant_id=tenant_id, journey_ids=[new_journey_id, existing_journey_id])
        new, existing = files.get(new_journey_id), files.get(existing_journey_id)
        if new is None or existing is None:
            return []
        plan = carry_plan(connection, tenant_id=tenant_id, new=new, existing=existing)
        keep = connection.execute(
            text("SELECT journey_id, journey_reference, created_by_actor_id FROM auditcore.journeys "
                 "WHERE tenant_id=:t AND journey_id=:j"), {"t": tenant_id, "j": existing_journey_id},
        ).mappings().one()
    if plan.unsure or not plan.units:
        return []
    copy = {"journey_id": new_journey_id, "journey_reference": new.reference}
    now = datetime.now(UTC)
    for unit in plan.units:
        # Under the person who put the page in, not the earlier journey's creator (product owner
        # 2026-11-24: Bodhisundar's Drive file of 23 Nov for Swagatika Rout, carried to a booking
        # Radhakanta Das made in October, counted as Radhakanta's delivery and was missing from
        # Bodhisundar's day; uc03_p2_upload_kind counts "under the person who uploaded"). The
        # earlier journey's creator only when the page records no uploader.
        uploader = unit.get("uploaded_by_actor_id") or keep["created_by_actor_id"]
        target = {**dict(keep), "created_by_actor_id": uploader}
        tag = f"same-file:{new_journey_id}"
        # Moved with its reading, never read twice (product owner 2026-11-24: "no double
        # reading"); split and read here only when it was never read well -- its reading
        # failed (25 Nov 2026) -- or DI no longer holds it.
        if unit.get("di_document_id"):
            try:
                _move_unit(engine, tenant_id, target, copy, unit, tag=tag, now=now)
                continue
            except NoReadingToMove as exc:
                logger.info("p2_carried_unit_read_on_booking", tenant_id=tenant_id, queue_id=str(unit["queue_id"]),
                            di_document_id=str(unit["di_document_id"]), why=type(exc).__name__)
        _copy_unit(engine, tenant_id, target, copy, unit, tag=tag, now=now)
    logger.info("p2_same_file_documents_carried", tenant_id=tenant_id, journey_id=str(new_journey_id),
                existing_journey_id=str(existing_journey_id), kinds=list(plan.kinds), units=len(plan.units))
    return list(plan.kinds)


def _reviewed(connection: Connection, *, tenant_id: str, journey_id: UUID) -> bool:
    return connection.execute(
        text("SELECT EXISTS (SELECT 1 FROM auditcore.p2_stage_document_reviews "
             "WHERE tenant_id=:t AND journey_id=:j)"),
        {"t": tenant_id, "j": journey_id},
    ).scalar_one()


def _raise(
    connection: Connection, *, tenant_id: str, new: FileIdentity, existing: FileIdentity,
    fields: list[dict[str, Any]], correlation_id: str,
) -> str | None:
    """The alert for one new file, and its delete queued; None when this
    file was already handled (the marker)."""
    # One rule (2026-11-14): the copy is deleted -- not kept as reviewed, a company's, or for
    # documents only it holds (those are copied over first) -- but only when both carry the same
    # booking reference number, the OTF (product owner 2026-11-14: "Duplicate booking you keep
    # finding with the rules you defined.. but delete should happen only for journey which has
    # same OTF"). Otherwise it is flagged and kept for the Team Lead.
    kept_reason: str | None = None
    plan = carry_plan(connection, tenant_id=tenant_id, new=new, existing=existing)
    outcome = PENDING_DELETE
    if not booking_identified(new, existing):
        outcome = KEPT_NO_BOOKING_REFERENCE
        kept_reason = _otf_reason(new, existing)
    payload = {
        "customerName": new.name,
        "model": new.model_name,
        "variant": new.variant_name,
        "newJourney": _journey_view(new),
        "existingJourney": _journey_view(existing),
        "matchedFields": fields,
        "outcome": outcome,
        **({"keptReason": kept_reason} if kept_reason else {}),
        # The documents only the copy holds, carried to the earlier journey before the delete.
        **({"carryDocuments": list(plan.kinds)} if outcome == PENDING_DELETE and plan.kinds else {}),
    }
    publish_now = outcome != PENDING_DELETE
    alert_id = connection.execute(
        text(
            """
            INSERT INTO auditcore.p2_tenant_alerts (
                tenant_id, alert_kind, subject_journey_id, subject_journey_reference, related_journey_id,
                alert_status, outcome, title, body, payload, published_at_utc, expires_at_utc
            ) VALUES (
                :t, :k, :j, :ref, :related, :status, :outcome, :title, :body, CAST(:payload AS jsonb),
                CASE WHEN :publish THEN now() END,
                CASE WHEN :publish THEN now() + (:hours * interval '1 hour') END
            )
            ON CONFLICT (tenant_id, alert_kind, subject_journey_id) DO NOTHING
            RETURNING alert_id
            """
        ),
        {"t": tenant_id, "k": ALERT_KIND, "j": new.journey_id, "ref": new.reference,
         "related": existing.journey_id, "status": "PUBLISHED" if publish_now else "PENDING",
         "outcome": outcome, "title": ALERT_TITLE, "body": alert_body(payload, outcome),
         "payload": json.dumps(payload, default=str), "publish": publish_now, "hours": ALERT_HOURS},
    ).scalar_one_or_none()
    if alert_id is None and outcome == PENDING_DELETE:
        # Kept earlier only because a booking number was not yet read (now read and the
        # same on both), or for documents it alone held (now carried): deleted after all.
        alert_id = connection.execute(
            text(
                """
                UPDATE auditcore.p2_tenant_alerts
                SET alert_status='PENDING', outcome=:outcome, body=:body, payload=CAST(:payload AS jsonb),
                    related_journey_id=:related, published_at_utc=NULL, expires_at_utc=NULL, updated_at_utc=now()
                WHERE tenant_id=:t AND alert_kind=:k AND subject_journey_id=:j AND outcome = ANY(:was)
                RETURNING alert_id
                """
            ),
            {"t": tenant_id, "k": ALERT_KIND, "j": new.journey_id, "related": existing.journey_id,
             "outcome": outcome, "body": alert_body(payload, outcome), "payload": json.dumps(payload, default=str),
             # 2026-11-03: kept for what it alone held, now carried to the earlier journey;
             # 2026-11-12: kept as a company's, or changed at delete time, and now found to be
             # exactly the same documents (or the same again).
             # 2026-11-14: every kept copy, under the one rule.
             "was": [KEPT_NO_BOOKING_REFERENCE, KEPT_OWN_DOCUMENTS, KEPT_NOT_INDIVIDUAL, KEPT_CHANGED,
                     KEPT_REVIEWED, KEPT_CLOSED]},
        ).scalar_one_or_none()
    if alert_id is None:
        return None
    if outcome == PENDING_DELETE:
        enqueue_work(
            connection, tenant_id=tenant_id, journey_id=new.journey_id, work_type=DELETE_WORK_TYPE,
            work_key=f"same-file:{new.journey_id}",
            payload={"alertId": str(alert_id), "existingJourneyId": str(existing.journey_id),
                     "existingReference": existing.reference},
            correlation_id=correlation_id,
        )
    logger.info(
        "p2_same_file_detected", tenant_id=tenant_id, journey_id=str(new.journey_id),
        journey_reference=new.reference, existing_journey_id=str(existing.journey_id),
        existing_reference=existing.reference, outcome=outcome,
    )
    return outcome


def cross_outlet_body(payload: dict[str, Any], *, title: str | None = None) -> str:
    new = payload.get("newJourney") or {}
    existing = payload.get("existingJourney") or {}
    who = f"{payload.get('customerName') or 'Unknown customer'}, {payload.get('model') or 'unknown model'}"
    labels = [str(f.get("label") or "") for f in payload.get("matchedFields") or [] if f.get("field") != "outlet"]
    on = labels[0] if len(labels) == 1 else f"{', '.join(labels[:-1])} and {labels[-1]}"
    blocked = (" Uploads by both PCs are paused until a Reviewer deletes the duplicate booking."
               if payload.get("uploadsBlocked") else "")
    return (f"{title or CROSS_OUTLET_TITLE} — {who}. {new.get('reference') or 'A new journey'} "
            f"(PC {new.get('pcName') or 'unknown'}, {_place(new.get('dealerName'), new.get('outletName'))}) "
            f"and {existing.get('reference') or 'an earlier journey'} "
            f"(PC {existing.get('pcName') or 'unknown'}, {_place(existing.get('dealerName'), existing.get('outletName'))}) "
            f"are the same customer on {on}{_probability(payload)}. Nothing was deleted.{blocked}")


def _probability(payload: dict[str, Any]) -> str:
    percent = payload.get("probabilityPercent")
    if percent is None:
        return ""
    return " (100% duplicate)" if percent >= 100 else f" ({percent}% probability: the mobile differs)"


def _raise_cross_outlet(connection: Connection, *, tenant_id: str, new: FileIdentity, existing: FileIdentity,
                        fields: list[dict[str, Any]], same_dealership: bool = False) -> bool:
    """The deep-red alert for a duplicate booking across outlets, once per newer journey.

    Product owner 2026-11-04:
    - another DEALERSHIP: a big red alert flashing on every screen of the Project, and a
      sound for the PCs of both bookings (DUPLICATE_ACROSS_OUTLETS, no audience);
    - another outlet of the SAME dealership: the PCs of both bookings may not upload until
      a Reviewer deletes the duplicate (DUPLICATE_SAME_DEALERSHIP, uc03_p2_upload_pause);
      the alert is for the PCs, Reviewers and Team Leads of both outlets."""
    kind = SAME_DEALERSHIP_KIND if same_dealership else CROSS_OUTLET_KIND
    title = SAME_DEALERSHIP_TITLE if same_dealership else CROSS_OUTLET_TITLE
    payload = {
        "customerName": new.name or existing.name,
        "model": new.model_name or existing.model_name,
        "variant": new.variant_name,
        "newJourney": {**_journey_view(new), "outletId": str(new.outlet_id) if new.outlet_id else None},
        "existingJourney": {**_journey_view(existing),
                            "outletId": str(existing.outlet_id) if existing.outlet_id else None},
        "matchedFields": fields,
        "severity": "CRITICAL",
        "probabilityPercent": cross_outlet_probability(new, existing),
        **({"audienceOutletIds": sorted({str(o) for o in (new.outlet_id, existing.outlet_id) if o}),
            "audienceRoles": ["PC", "REVIEWER", "TL"], "uploadsBlocked": True} if same_dealership else {}),
    }
    alert_id = connection.execute(
        text(
            """
            INSERT INTO auditcore.p2_tenant_alerts (
                tenant_id, alert_kind, subject_journey_id, subject_journey_reference, related_journey_id,
                alert_status, outcome, title, body, payload, published_at_utc, expires_at_utc
            ) VALUES (
                :t, :k, :j, :ref, :related, 'PUBLISHED', 'FLAGGED', :title, :body, CAST(:payload AS jsonb),
                now(), now() + (:hours * interval '1 hour')
            )
            ON CONFLICT (tenant_id, alert_kind, subject_journey_id) DO NOTHING
            RETURNING alert_id
            """
        ),
        {"t": tenant_id, "k": kind, "j": new.journey_id, "ref": new.reference,
         "related": existing.journey_id, "title": title, "body": cross_outlet_body(payload, title=title),
         "payload": json.dumps(payload, default=str), "hours": ALERT_HOURS},
    ).scalar_one_or_none()
    if alert_id is not None:
        logger.info("p2_duplicate_across_outlets", tenant_id=tenant_id, journey_id=str(new.journey_id),
                    journey_reference=new.reference, existing_journey_id=str(existing.journey_id),
                    existing_reference=existing.reference)
    return alert_id is not None


def _retire_two_bookings_alerts(connection: Connection, *, tenant_id: str, me: FileIdentity,
                                others: list[FileIdentity]) -> int:
    """Take down the "kept for review" alerts still showing between this journey and the
    customer's other bookings (two_bookings): there is nothing for the Team Lead to decide.
    The alert row stays (one per journey), expired, with why."""
    if not others:
        return 0
    return int(connection.execute(
        text(
            """
            UPDATE auditcore.p2_tenant_alerts
            SET expires_at_utc = now(), updated_at_utc = now(),
                payload = payload || jsonb_build_object('retiredReason', CAST(:why AS text))
            WHERE tenant_id = :t AND alert_kind = :k AND alert_status = 'PUBLISHED' AND outcome = :outcome
              AND expires_at_utc > now()
              AND ((subject_journey_id = :me AND related_journey_id = ANY(:others))
                   OR (related_journey_id = :me AND subject_journey_id = ANY(:others)))
            """
        ),
        {"t": tenant_id, "k": ALERT_KIND, "outcome": KEPT_NO_BOOKING_REFERENCE, "me": me.journey_id,
         "others": [o.journey_id for o in others],
         "why": "two bookings of the customer: a different booking number on each, nothing in common"},
    ).rowcount or 0)


def _detect(connection: Connection, *, tenant_id: str, journey_id: UUID, correlation_id: str) -> dict[str, Any]:
    me = _identities(connection, tenant_id=tenant_id, journey_ids=[journey_id]).get(journey_id)
    if me is not None and me.booking_refs:
        # A booking the system deleted by mistake, uploaded again: the PC's task for it closes.
        from audit_core.uc03_deleted_by_mistake import close_when_back

        close_when_back(connection, tenant_id=tenant_id, journey_id=journey_id, journey_reference=me.reference,
                        booking_numbers=me.booking_refs)
    # The customer, mobile and model are enough to look (a duplicate across outlets needs no
    # name); the same file still needs everything (matched_fields).
    # A journey known only by its PAN / Aadhaar and receipt can still be the same sale.
    if me is None or me.closed or not (_all_pans(me) or _all_aadhaars(me) or me.mobile or me.gstin
                                       or me.receipt_keys or me.chassis):
        return {"examined": 0, "raised": 0}
    candidate_ids = [
        UUID(str(v)) for v in connection.execute(
            text(_SAME_CUSTOMER_SQL),
            # Every PAN / Aadhaar on the file, comma-separated (2026-11-14).
            {"tenant_id": tenant_id, "journey_id": journey_id, "pan": ",".join(sorted(_all_pans(me))) or None,
             "aadhaar": ",".join(sorted(_all_aadhaars(me))) or None,
             "mobile": me.mobile, "gstin": me.gstin, "dealer_id": str(me.dealer_id) if me.dealer_id else None},
        ).scalars().all()
    ] if not me.nameless else []
    # 2026-11-20: the journeys of the dealership on the same receipt number or chassis, where one
    # of the two has no customer on it (part_of_sale_fields decides).
    candidate_ids += [
        UUID(str(v)) for v in connection.execute(
            text(_SAME_SALE_NUMBERS_SQL),
            {"tenant_id": tenant_id, "journey_id": journey_id, "dealer_id": str(me.dealer_id) if me.dealer_id else None,
             "receipts": sorted({key.split("|")[0] for key in me.receipt_keys}), "chassis": sorted(me.chassis)},
        ).scalars().all()
        if UUID(str(v)) not in candidate_ids
    ] if me.dealer_id and (me.receipt_keys or me.chassis) else []
    others = _identities(connection, tenant_id=tenant_id, journey_ids=candidate_ids)
    if me.nameless:
        others = {k: v for k, v in others.items() if not v.nameless}
    # A journey being read for a PC's bulk upload is left to BULK_SETTLE (2026-11-03): it
    # joins the customer's booking quietly instead of alerting the Project.
    from audit_core.uc03_p2_bulk_upload import reading_for_bulk

    bulk = reading_for_bulk(connection, tenant_id=tenant_id, journey_ids=[journey_id, *others])
    if journey_id in bulk:
        return {"examined": len(others), "raised": 0, "acrossOutlets": 0, "bulk": True}
    others = {k: v for k, v in others.items() if k not in bulk}
    cutoff = connection.execute(
        text("SELECT now() - (:hours * interval '1 hour')"), {"hours": SAME_FILE_WINDOW_HOURS},
    ).scalar_one()
    # Another outlet: a duplicate booking across outlets, alert only (2026-11-03). The newer
    # journey is named against the earliest booking at another outlet.
    # One dealership's journeys are settled by the one rule below (2026-11-14); only another
    # dealership's booking of the same customer is alerted.
    across = [o for o in others.values() if not o.closed and o.dealer_id != me.dealer_id
              and cross_outlet_fields(me, o) is not None]
    flagged = 0
    if across:
        pair = sorted([me, *across], key=lambda identity: identity.order_key)
        earliest = pair[0]
        for newer in pair[1:]:
            if newer.created_at < cutoff or same_outlet(newer, earliest):
                continue
            fields = cross_outlet_fields(newer, earliest)
            if not fields:
                continue
            # Product owner 2026-11-04: at another outlet of the same dealership the PCs of both
            # stop uploading until a Reviewer deletes the duplicate; at another dealership a big
            # red alert on every screen.
            same_dealer = bool(newer.dealer_id and newer.dealer_id == earliest.dealer_id)
            if _raise_cross_outlet(connection, tenant_id=tenant_id, new=newer, existing=earliest, fields=fields,
                                   same_dealership=same_dealer):
                flagged += 1
    # 2026-12-03: the customer's other bookings are not copies of this one (two_bookings): no
    # alert, and one raised before the numbers were read, or before this rule, comes down.
    apart = [o for o in others.values() if not o.closed and two_bookings(me, o)]
    retired = _retire_two_bookings_alerts(connection, tenant_id=tenant_id, me=me, others=apart)
    matches = [o for o in others.values() if not o.closed and o not in apart
               and same_file_fields(me, o) is not None]
    if not matches:
        return {"examined": len(others), "raised": 0, "acrossOutlets": flagged,
                **({"twoBookings": retired} if retired else {})}
    group = [me, *matches]
    # Product owner 2026-11-14: the journey with more pages is kept (the newer on a tie); every
    # other one is the copy, deleted once what only it holds is copied over.
    original = kept_of(group, page_counts(connection, tenant_id=tenant_id, journey_ids=[g.journey_id for g in group]))
    outcomes: list[str] = []
    for new in sorted(group, key=lambda identity: identity.order_key):
        if new is original:
            continue
        fields = same_file_fields(new, original)
        if fields is None or two_bookings(new, original):  # matched this journey, not the one kept
            continue
        outcome = _raise(connection, tenant_id=tenant_id, new=new, existing=original, fields=fields,
                         correlation_id=correlation_id)
        if outcome is not None:
            outcomes.append(outcome)
    return {"examined": len(others), "raised": len(outcomes), "outcomes": outcomes, "acrossOutlets": flagged,
            **({"twoBookings": retired} if retired else {})}


def sync_same_file_detection(
    connection: Connection, *, tenant_id: str, journey_id: UUID, correlation_id: str,
) -> dict[str, Any]:
    """Look for an earlier journey that is the same file as this one (or a
    later one this one makes a copy of); alert and queue the delete. Never
    raises: a failure is logged and leaves the unit's own work untouched."""
    try:
        with connection.begin_nested():
            return _detect(connection, tenant_id=tenant_id, journey_id=journey_id, correlation_id=correlation_id)
    except Exception:
        logger.warning("p2_same_file_detection_failed", tenant_id=tenant_id, journey_id=str(journey_id),
                       exc_info=True)
        return {"error": True}


def recheck_pairs_of(connection: Connection, *, tenant_id: str, deleted_journey_id: UUID,
                     correlation_id: str | None) -> int:
    """After a journey is deleted: the journeys whose open DUPLICATE_BOOKING
    finding names it as their original are checked again at once (forced),
    so the finding -- and its Team Lead task -- closes instead of pointing
    at a journey that is gone. Runs in the delete's own transaction."""
    from audit_core.uc03_p2_controls import request_control_evaluation

    journeys = connection.execute(
        text("SELECT DISTINCT journey_id FROM auditcore.audit_findings WHERE tenant_id=:t "
             "AND finding_type_code='DUPLICATE_BOOKING' AND rule_key=:key "
             "AND finding_status IN ('OPEN','ACKNOWLEDGED')"),
        {"t": tenant_id, "key": f"DUPLICATE_BOOKING:{deleted_journey_id}"},
    ).scalars().all()
    for journey_id in journeys:
        request_control_evaluation(connection, tenant_id=tenant_id, journey_id=UUID(str(journey_id)),
                                   correlation_id=correlation_id, delay_seconds=0, force=True)
    return len(journeys)


# ── the delete, as its own work item ──────────────────────────────────────────
def recheck_before_delete(
    connection: Connection, *, tenant_id: str, new_journey_id: UUID, existing_journey_id: UUID | None,
    existing_reference: str | None,
) -> None:
    """At delete time, in the deletion record's transaction (review of #594): the kept journey
    is locked and must still exist and be open, the two must still be one booking by the one
    rule (2026-11-14), and the copy must still have fewer pages (or as many, being the older).
    Raises SameFileNoLongerHolds with the reason, UploadInProgress while the copy's pages are
    still being read, NotFoundError when the copy itself is gone."""
    ref = existing_reference or "the earlier journey"
    if existing_journey_id is None:
        raise SameFileNoLongerHolds("the earlier journey is not known")
    locked = connection.execute(
        text("SELECT journey_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j FOR UPDATE"),
        {"t": tenant_id, "j": existing_journey_id},
    ).scalar_one_or_none()
    files = _identities(connection, tenant_id=tenant_id, journey_ids=[new_journey_id, existing_journey_id])
    new = files.get(new_journey_id)
    if new is None:
        raise NotFoundError(error_code="VAC-NF-005", title="Journey not found", detail="The new journey is gone.")
    existing = files.get(existing_journey_id) if locked is not None else None
    if existing is None:
        raise SameFileNoLongerHolds(f"{ref} no longer exists")
    if existing.closed:
        raise SameFileNoLongerHolds(f"{ref} is closed")
    if new.closed:
        raise SameFileNoLongerHolds("it is already closed")
    if same_file_fields(new, existing) is None:
        raise SameFileNoLongerHolds(f"its model, or its PAN / Aadhaar / mobile / GSTIN, no longer match {ref}")
    if not booking_identified(new, existing):
        raise SameFileNoLongerHolds(_otf_reason(new, existing))
    pages = page_counts(connection, tenant_id=tenant_id, journey_ids=[new_journey_id, existing_journey_id])
    if kept_of([new, existing], pages) is new:
        # the copy now holds more pages (pages still arriving): the other one is the copy
        raise SameFileNoLongerHolds(f"it now holds more pages than {ref}")
    if pages_in_flight(connection, tenant_id=tenant_id, journey_id=new_journey_id):
        raise UploadInProgress(300)


def deletion_details(connection: Connection, *, tenant_id: str, new_journey_id: UUID,
                     existing_journey_id: UUID | None) -> dict[str, Any]:
    """What the deletion record keeps of a copy deleted by this rule
    (product owner 2026-11-02), read in the record's transaction before any
    of the journey's facts go: the PAN and mobile in full, the Aadhaar masked
    to its last four digits (never the full number), the booking reference
    number as read, the model, and the copy kept."""
    files = _identities(connection, tenant_id=tenant_id,
                        journey_ids=[j for j in (new_journey_id, existing_journey_id) if j])
    new = files.get(new_journey_id)
    existing = files.get(existing_journey_id) if existing_journey_id else None
    return {
        "deletion_kind": DELETION_KIND,
        "customer_pan": new.pan if new else None,
        "customer_aadhaar_masked": mask_aadhaar(new.aadhaar) if new and new.aadhaar else None,
        "customer_mobile": new.mobile if new else None,
        "booking_reference": new.booking_ref_display if new else None,
        "model_name": new.model_name if new else None,
        "kept_journey_id": existing_journey_id,
        "kept_journey_reference": existing.reference if existing else None,
    }


def _upload_wait_seconds(connection: Connection, *, tenant_id: str, journey_id: UUID) -> int:
    """Seconds until nothing was uploaded to the journey for UPLOAD_QUIET_MINUTES; 0 when quiet."""
    remaining = connection.execute(
        text(
            """
            SELECT EXTRACT(EPOCH FROM (GREATEST(
                     (SELECT max(created_at_utc) FROM auditcore.p2_upload_batches
                       WHERE tenant_id=:t AND journey_id=:j),
                     (SELECT max(created_at_utc) FROM auditcore.p2_document_queue
                       WHERE tenant_id=:t AND journey_id=:j))
                   + (:minutes * interval '1 minute') - now()))
            """
        ),
        {"t": tenant_id, "j": journey_id, "minutes": UPLOAD_QUIET_MINUTES},
    ).scalar_one_or_none()
    return max(0, int(float(remaining))) if remaining is not None else 0


def run_same_file_delete(
    engine: Engine,
    *,
    tenant_id: str,
    journey_id: UUID,
    correlation_id: str,
    security_client: Any,
    v2_client: Any,
    storage: Any,
    before_record: Callable[[Connection], None] | None = None,
) -> str:
    """Delete the new file and publish its alert. Returns DELETED, GONE (the
    journey was already removed; the alert goes out as removed),
    KEPT_REVIEWED / KEPT_CLOSED (the delete guard refused it), KEPT_CHANGED
    (re-checked, no longer the same file) or NOTHING (no pending alert:
    already handled). Raises UploadInProgress while pages are still
    arriving, and a technical failure for the work item to be retried."""
    from audit_core.db import set_tenant_context
    from audit_core.uc03_p2_journey_delete import system_delete_journey

    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        alert = connection.execute(
            text("SELECT payload, related_journey_id FROM auditcore.p2_tenant_alerts WHERE tenant_id=:t "
                 "AND alert_kind=:k AND subject_journey_id=:j AND alert_status='PENDING'"),
            {"t": tenant_id, "k": ALERT_KIND, "j": journey_id},
        ).mappings().one_or_none()
        wait = _upload_wait_seconds(connection, tenant_id=tenant_id, journey_id=journey_id) if alert else 0
    if alert is None:
        return "NOTHING"
    if wait > 0:
        raise UploadInProgress(wait + 30)
    existing_ref = (dict(alert["payload"] or {}).get("existingJourney") or {}).get("reference")
    existing_id = UUID(str(alert["related_journey_id"])) if alert["related_journey_id"] else None
    reason = (f"Duplicate booking of {existing_ref or 'another journey'} (the same OTF and mobile, or the same "
              f"model and the same PAN, Aadhaar, mobile or GSTIN), which has more pages and is kept")

    def publish(outcome: str, kept_reason: str | None = None) -> Callable[[Connection], None]:
        return lambda connection: publish_alert(connection, tenant_id=tenant_id, journey_id=journey_id,
                                                outcome=outcome, kept_reason=kept_reason)

    def deleted(connection: Connection) -> None:
        publish(DELETED)(connection)
        recheck_pairs_of(connection, tenant_id=tenant_id, deleted_journey_id=journey_id,
                         correlation_id=correlation_id)

    carried: list[str] = []  # the kinds carried, for the alert

    def check(connection: Connection, continuing: bool) -> None:
        if before_record is not None:
            before_record(connection)
        if continuing:
            # Part of it is already gone: finish it, whatever has changed.
            return
        recheck_before_delete(connection, tenant_id=tenant_id, new_journey_id=journey_id,
                              existing_journey_id=existing_id, existing_reference=existing_ref)

    kept_reason: str | None = None
    try:
        # 2026-11-03: what only the copy holds goes to the earlier journey first -- once the
        # pair still holds without it (nothing is copied for a copy that will be kept).
        if existing_id is not None:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                recheck_before_delete(connection, tenant_id=tenant_id, new_journey_id=journey_id,
                                      existing_journey_id=existing_id, existing_reference=existing_ref)
            carried = carry_documents(engine, tenant_id=tenant_id, new_journey_id=journey_id,
                                      existing_journey_id=existing_id)
            if carried:
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    connection.execute(
                        text("UPDATE auditcore.p2_tenant_alerts SET payload = payload || CAST(:extra AS jsonb), "
                             "updated_at_utc=now() WHERE tenant_id=:t AND alert_kind=:k AND subject_journey_id=:j"),
                        {"extra": json.dumps({"carriedDocuments": carried}), "t": tenant_id, "k": ALERT_KIND,
                         "j": journey_id},
                    )
        system_delete_journey(
            engine, tenant_id=tenant_id, journey_id=journey_id, reason=reason, correlation_id=correlation_id,
            security_client=security_client, v2_client=v2_client, storage=storage,
            on_deleted=deleted, before_record=check, allow_reviewed=True,
            record_details=lambda connection: deletion_details(
                connection, tenant_id=tenant_id, new_journey_id=journey_id, existing_journey_id=existing_id),
        )
        return DELETED
    except NotFoundError:
        outcome, result = REMOVED, "GONE"
    except SameFileNoLongerHolds as exc:
        outcome, result, kept_reason = KEPT_CHANGED, KEPT_CHANGED, exc.reason
    except ConflictError as exc:
        outcome = KEPT_REVIEWED if "reviewed" in exc.title.lower() else KEPT_CLOSED
        result = outcome
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        publish(outcome, kept_reason)(connection)
    logger.info("p2_same_file_delete_settled", tenant_id=tenant_id, journey_id=str(journey_id), outcome=result,
                kept_reason=kept_reason)
    return result
