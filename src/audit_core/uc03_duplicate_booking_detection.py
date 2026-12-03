"""uc03_duplicate_booking_detection.py — the same real customer must not
appear as two separate, unrelated Bookings within one tenant.

Native audit-core rule, not the rule-engine's own CROSS_CASE mechanism
(DUPLICATE_PAN_ACROSS_BOOKINGS etc.) -- that mechanism is parked
(rule-engine migration 0004): it has no existing cross-journey finding
materialization pattern (a finding spans exactly one journey via a
required composite FK), and audit-core has no caller for it at all. This
module builds the check natively where the materialization model, the
customer-identity fuzzy-match logic (already proven in
uc03_customer_identity_consistency.py), and the "which one is original"
signal (BK_MIN_BOOKING_AMOUNT_NOT_MET, also audit-core's own) all already
live in one place.

Match signals, checked in order from strongest to weakest -- a pair only
ever gets ONE finding, on the strongest basis that actually matches, not
one per basis (stacking near-duplicate flags for the same relationship is
noise, not signal):

  - exact PAN number match                                   -- Strong
  - exact Aadhaar number match                                -- Strong
  - this journey's customer name matches the OTHER journey's KYC-recorded
    relationship name (Father/Spouse/Husband), or vice versa  -- Strong
  - fuzzy KYC name match (same surname, and a given name close enough to
    be an OCR/spelling variant of the same person -- see
    _same_person_by_name) AND same address pincode -- name alone is too
    weak a signal on its own (common names collide); pincode alone says
    nothing about identity                                    -- Strong
  - exact buyer GSTIN match (from the Tax Invoice, when either journey
    has one on file)                                          -- Moderate
  - exact normalized mobile number match                      -- Moderate
  - same surname (last token of the KYC name) AND same address pincode --
    weaker than the full-name-and-pincode match above, catches the case
    where two different-but-related people share a surname and an
    address                                                   -- Weak
  - fuzzy full-address match (SequenceMatcher, same technique as name
    matching, lower threshold -- addresses are long and OCR-noisy) without
    requiring an exact pincode                                -- Weak

Given a matched pair, whichever journey actually reached its minimum
booking amount EARLIER holds the booking -- not just "confirmed or not":
``journey_stage_states.booking_confirm_date`` (set by
``evaluate_minimum_booking_payment`` to the receipt date on which the
running total first met the minimum, not the date it happened to be
evaluated) is the real-world "who paid first" signal, compared directly
between the two journeys. If only one side has reached its minimum at
all, that one holds it outright. If neither has, the earlier-CREATED
journey is the fallback -- timing of intent is weaker evidence than
timing of an actual payment commitment, but it's what's left when neither
side has paid anything toward the minimum yet. The finding is raised on
the journey that does NOT hold the booking, naming which journey it is
believed to duplicate.

``sync_duplicate_booking_detection`` is the producer: idempotent, self-heals
(a pairing that no longer matches resolves the finding), never raises.
"""
from __future__ import annotations

import json
import logging
import re
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

from audit_core.uc03_customer_identity_consistency import _normalize_name
from audit_core.uc03_delivery_commands import _machine_flag
from audit_core.uc03_manual_verification import _resolve_finding

logger = logging.getLogger(__name__)

_FINDING_TYPE = "DUPLICATE_BOOKING"
_RULE_PREFIX = "DUPLICATE_BOOKING"
_STAGE = "BOOKING"

_KYC_DOCUMENT_TYPES: tuple[str, ...] = ("aadhaar", "pan_card", "customer_kyc")
_NAME_FIELDS: dict[str, str] = {
    "aadhaar": "aadhaar_name",
    "pan_card": "pan_name",
    "customer_kyc": "customer_name",
}
# Preferred to weaker, matching the KYC precedence _NAME_FIELDS already uses.
# 2026-11-17: the PAN's father's name too -- read on 87% of PANs, where pan_relationship_name
# is almost never filled.
_RELATIONSHIP_NAME_FIELDS: tuple[str, ...] = ("aadhaar_relationship_name", "pan_relationship_name",
                                              "pan_father_name")
_ADDRESS_FIELDS: tuple[str, ...] = ("aadhaar_address", "customer_address")

# Deciding "is this the same specific person" (surname already matched) is
# a stricter question than _names_match's own 0.55 (whether a document's
# stated name plausibly refers to a known reference name -- a different,
# more tolerant job in uc03_customer_identity_consistency.py). A whole-
# string ratio can't tell "Sanjay" vs "Sanjaya" (same person, OCR variant)
# apart from "Anil Sharma" vs "Sunil Sharma" (two different, very common
# names sharing a surname) -- short given names sharing a surname often
# score just as high or higher. Comparing the given-name portion alone,
# with its own tight threshold, is what actually separates the two.
_GIVEN_NAME_MATCH_THRESHOLD = 0.8
_NON_DIGIT = re.compile(r"\D+")
_WHITESPACE_ONLY = re.compile(r"\s+")

# Strongest to weakest -- _match_basis returns the first of these that
# actually matches, so a pair is never flagged more than once.
# Product owner 2026-10-28: the same PAN, Aadhaar, mobile or buyer GSTIN is a
# high-probability duplicate; the relationship name on one booking matching the customer name
# on another, or the same surname with the same pincode, is a probable case --
# a common name collides between unrelated people (SUKANTI SAHOO, W/O
# Ghanashyam Sahoo of Khordha, paired with GHANASYAM SAHOO, S/O Umakant Sahoo
# of Bhadrak, at "90%"). A merely similar address is not one of the rules and
# no longer pairs two bookings.
_SEVERITY_BY_BASIS: dict[str, str] = {
    # The booking's own numbers (closing list item 6, 2026-11-16): the same
    # vehicle, booking number or receipt number on two live bookings.
    "VIN": "CRITICAL",
    "OTF": "CRITICAL",
    "RECEIPT": "CRITICAL",
    # The same receipt on two bookings of different vehicles (product owner
    # 20 Nov 2026): not a duplicate booking -- a receipt is unique, so it is
    # reported for the Team Lead to decide which booking it pays for.
    "SHARED_RECEIPT": "MEDIUM",
    # A paper of one vehicle filed on the booking of another (3 Dec 2026): two vehicles, each
    # with its own invoice -- not one vehicle on two bookings. The Team Lead moves the paper.
    "OTHER_VEHICLE_PAPER": "MEDIUM",
    "PAN": "CRITICAL",
    "AADHAAR": "CRITICAL",
    "CUSTOMER_MATCHES_RELATIVE": "MEDIUM",
    "NAME_AND_ADDRESS": "MEDIUM",
    "GST": "CRITICAL",
    "MOBILE": "CRITICAL",
    # the same mobile only, at another dealership (product owner 2026-11-04): a
    # duplicate booking of less probability
    "MOBILE_OTHER_DEALERSHIP": "LOW",
    "SURNAME_AND_PINCODE": "MEDIUM",  # no longer raised (19 Nov 2026); kept to read old findings
    "SIMILAR_ADDRESS": "LOW",  # no longer raised; kept to read old findings
}

# A reviewer's real question isn't just "which basis matched" but "how
# likely is this to actually be the same person" -- a deterministic
# confidence estimate per basis, not a model score (there's no training
# data for this), reflecting how rarely each signal collides by chance:
# PAN/Aadhaar are near-unique identifiers; a relative's name repeated as
# another booking's own customer name is a very specific coincidence;
# mobile/GST can legitimately be shared within a household or business;
# surname+pincode or a merely-similar address are the weakest signals,
# common enough to collide between unrelated people.
_CONFIDENCE_PERCENT_BY_BASIS: dict[str, int] = {
    "VIN": 99,
    "OTF": 99,
    "RECEIPT": 95,
    "SHARED_RECEIPT": 95,
    "OTHER_VEHICLE_PAPER": 95,
    "PAN": 99,
    "AADHAAR": 99,
    "CUSTOMER_MATCHES_RELATIVE": 60,
    "NAME_AND_ADDRESS": 60,
    "GST": 95,
    "MOBILE": 95,
    "MOBILE_OTHER_DEALERSHIP": 40,
    "SURNAME_AND_PINCODE": 50,
    "SIMILAR_ADDRESS": 35,
}
def confidence_percent(basis: str, signals: dict[str, Any] | None, candidate: dict[str, Any]) -> int:
    """The match's probability. The same PAN or Aadhaar (product owner 2026-11-17): "if mobile
    matches its 100% duplicate, if mobile doesnt match other things matches 90% probability"."""
    if basis in ("PAN", "AADHAAR"):
        mobile = (signals or {}).get("mobile")
        return 100 if mobile and mobile == candidate.get("mobile") else 90
    return _CONFIDENCE_PERCENT_BY_BASIS[basis]


# One-to-one with _SEVERITY_BY_BASIS's own tiers -- kept as an explicit,
# separate mapping (not derived inline) so a reviewer-facing label never
# silently drifts if the internal severity tiers used for SLA routing
# ever change independently of this.
_CONFIDENCE_LABEL_BY_SEVERITY: dict[str, str] = {
    "CRITICAL": "HIGH",
    "MEDIUM": "PROBABLE",
    "LOW": "LOW",
}

_BASIS_LABEL: dict[str, str] = {
    "VIN": "same vehicle (VIN / chassis)",
    "OTF": "same booking number (OTF)",
    "RECEIPT": "same receipt number",
    "SHARED_RECEIPT": "same receipt on two vehicles",
    "OTHER_VEHICLE_PAPER": "a paper of another booking's vehicle",
    "PAN": "PAN",
    "AADHAAR": "Aadhaar",
    "CUSTOMER_MATCHES_RELATIVE": "customer name matches a relative on the other booking",
    "NAME_AND_ADDRESS": "name and address",
    "GST": "GSTIN",
    "MOBILE": "mobile number",
    "MOBILE_OTHER_DEALERSHIP": "mobile number, at another dealership",
    "SURNAME_AND_PINCODE": "surname and pincode",
    "SIMILAR_ADDRESS": "similar address",
}

_IDENTITY_FIELD_KEYS: list[str] = [
    "pan_number", "aadhaar_number", "address_pincode", "customer_phone",
    *_ADDRESS_FIELDS, *_RELATIONSHIP_NAME_FIELDS, *_NAME_FIELDS.values(),
]


# ── what counts as an identifier at all (2026-10-23) ──────────────────────────
# Every match basis below compares one journey's extracted value with
# another's. Until now any non-empty string counted, so two journeys whose
# Tax Invoice carried "No" (or "NA", or a bare number) in the buyer GSTIN
# field matched each other on GSTIN at 75% confidence -- an individual buying
# a Thar paired with an LLP, because neither has a GSTIN and the extractor
# wrote the same placeholder on both. The same held for PAN, Aadhaar, pincode
# and address: a shared placeholder is the ABSENCE of an identifier, and two
# absences are not a match.
#
# So a value is now only usable as a signal when it is the right SHAPE for
# what it claims to be. A wrongly-shaped value is dropped (the journey simply
# has no value for that field) rather than compared.
_PLACEHOLDER_TOKENS: frozenset[str] = frozenset({
    "", "NA", "NAN", "NIL", "NO", "NONE", "NOTAVAILABLE", "NOTAPPLICABLE",
    "NOTFOUND", "NOTMENTIONED", "NOTPROVIDED", "NOTGIVEN", "UNKNOWN", "UNAVAILABLE",
    "NULL", "BLANK", "EMPTY", "YES", "TEST", "DUMMY", "SAMPLE", "ABSENT",
})
_NON_ALNUM = re.compile(r"[^A-Z0-9]+")
# 15 chars: 2-digit state code, 10-char PAN, 1 entity digit/letter, 'Z', 1 check char.
_GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][0-9A-Z]Z[0-9A-Z]$")
# 5 letters, 4 digits, 1 letter. The 4th letter is the holder type and the 5th
# the surname initial; neither is checked, because an OCR slip there would make
# the value differ from the other side's anyway -- the shape is what rules out
# "NA" and bare numbers.
_PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_DIGITS_ONLY = re.compile(r"^[0-9]+$")
# Indian state codes actually issued: 01-38, plus 97 (other territory) and 99 (centre).
_GSTIN_STATE_CODES: frozenset[str] = frozenset(
    [f"{n:02d}" for n in range(1, 39)] + ["97", "99"]
)


def _placeholder(value: str | None) -> bool:
    """True for a value that states the field has no value -- "NA", "No",
    "-", "0000", "XXXX" and the like, in any spacing or punctuation."""
    if value is None:
        return True
    squashed = _NON_ALNUM.sub("", value.upper())
    if not squashed:
        return True
    if squashed in _PLACEHOLDER_TOKENS:
        return True
    # One character repeated ("0000", "XXXXXXXX", "----") says nothing.
    return len(set(squashed)) == 1


def _valid_gstin(value: Any) -> str | None:
    """A GSTIN in its documented shape, or None. Nothing else is a GSTIN --
    least of all "No" on an invoice to a customer who has none."""
    if value is None:
        return None
    candidate = _NON_ALNUM.sub("", str(value).upper())
    if _placeholder(candidate) or not _GSTIN_RE.match(candidate):
        return None
    if candidate[:2] not in _GSTIN_STATE_CODES:
        return None
    return candidate


def _valid_pan(value: Any) -> str | None:
    if value is None:
        return None
    candidate = _NON_ALNUM.sub("", str(value).upper())
    if _placeholder(candidate) or not _PAN_RE.match(candidate):
        return None
    return candidate


def _valid_aadhaar(value: Any) -> str | None:
    """12 digits, not starting 0 or 1 (UIDAI issues none), and not a single
    repeated digit or a plain 1..9 run."""
    if value is None:
        return None
    candidate = _NON_DIGIT.sub("", str(value))
    if len(candidate) != 12 or candidate[0] in "01":
        return None
    if len(set(candidate)) == 1 or candidate in ("123456789012", "098765432109"):
        return None
    return candidate


def _valid_pincode(value: Any) -> str | None:
    """6 digits, first digit 1-8 (the postal circles actually in use)."""
    if value is None:
        return None
    candidate = _NON_DIGIT.sub("", str(value))
    if len(candidate) != 6 or candidate[0] not in "12345678":
        return None
    if len(set(candidate)) == 1:
        return None
    return candidate


def _meaningful_text(value: Any, *, minimum_length: int) -> str | None:
    """A name or address with enough substance to compare: not a
    placeholder, and long enough that a fuzzy ratio means something. "NA"
    equals "NA" exactly, which used to raise a SIMILAR_ADDRESS pair."""
    if value is None:
        return None
    text_value = str(value).strip()
    if _placeholder(text_value):
        return None
    letters = sum(1 for character in text_value if character.isalpha())
    if letters < 2 or len(_NON_ALNUM.sub("", text_value.upper())) < minimum_length:
        return None
    return text_value


_MINIMUM_NAME_LENGTH = 4
_MINIMUM_ADDRESS_LENGTH = 12


def _normalize_mobile(value: Any) -> str | None:
    """The last 10 digits, when they form a real Indian mobile number.
    A landline-length string, a repeated digit or a number beginning 0-5 is
    not a mobile and must not pair two journeys together."""
    digits = _NON_DIGIT.sub("", str(value or ""))
    if len(digits) < 10:
        return None
    candidate = digits[-10:]  # drops a country code / leading trunk prefix
    if candidate[0] not in "6789" or len(set(candidate)) == 1:
        return None
    return candidate


def _surname(name: str | None) -> str | None:
    if not name:
        return None
    tokens = _normalize_name(name).split()
    return tokens[-1] if tokens else None


def _name_parts(name: str | None) -> tuple[str, str] | None:
    """(given-name portion, surname) -- surname is the last token, given
    name is everything before it. None when there's only one token (a bare
    surname on its own establishes nothing about whether it's the same
    person, only that _surname() itself matched)."""
    if not name:
        return None
    tokens = _normalize_name(name).split()
    if len(tokens) < 2:
        return None
    return " ".join(tokens[:-1]), tokens[-1]


def _same_person_by_name(a: str | None, b: str | None) -> bool:
    """True when two names plausibly name the same specific person: same
    surname, and a given-name portion close enough to be an OCR/spelling
    variant rather than a different person who happens to share a
    surname. See _GIVEN_NAME_MATCH_THRESHOLD for why a tight threshold on
    the given name alone, not _names_match's whole-string ratio."""
    parts_a, parts_b = _name_parts(a), _name_parts(b)
    if not parts_a or not parts_b:
        return False
    given_a, surname_a = parts_a
    given_b, surname_b = parts_b
    if surname_a != surname_b:
        return False
    if given_a == given_b:
        return True
    return SequenceMatcher(None, given_a, given_b).ratio() >= _GIVEN_NAME_MATCH_THRESHOLD


def _extract_signals(rows: list[Any], *, gst: str | None) -> dict[str, Any] | None:
    """Shared shape-building for both this journey's own signals and a
    candidate's: pick the highest-confidence value per field, then merge
    into one flat, comparison-ready record. gst is looked up separately
    (invoice_review_values, not journey_document_extracted_fields) and
    passed in rather than derived here -- a journey whose only identifying
    signal is its buyer GSTIN (no KYC extraction at all yet) must still
    count as having something to compare, not be silently dropped."""
    by_field = {r["field_key"]: str(r["effective_value"] or "").strip() for r in rows}
    # Every value is validated for its own shape before it can pair two
    # journeys; a placeholder or wrongly-shaped value counts as absent
    # (2026-10-23 -- see the validators above).
    name = None
    for kyc_type in _KYC_DOCUMENT_TYPES:
        field_key = _NAME_FIELDS.get(kyc_type)
        if field_key:
            candidate_name = _meaningful_text(by_field.get(field_key), minimum_length=_MINIMUM_NAME_LENGTH)
            if candidate_name:
                name = candidate_name
                break
    relative_name = next(
        (value for value in (
            _meaningful_text(by_field.get(k), minimum_length=_MINIMUM_NAME_LENGTH)
            for k in _RELATIONSHIP_NAME_FIELDS) if value),
        None,
    )
    address = next(
        (value for value in (
            _meaningful_text(by_field.get(k), minimum_length=_MINIMUM_ADDRESS_LENGTH)
            for k in _ADDRESS_FIELDS) if value),
        None,
    )

    pan = _valid_pan(by_field.get("pan_number"))
    aadhaar = _valid_aadhaar(by_field.get("aadhaar_number"))
    pincode = _valid_pincode(by_field.get("address_pincode"))
    mobile = _normalize_mobile(by_field.get("customer_phone"))
    if not (pan or aadhaar or name or mobile or address or gst):
        return None
    return {
        "pan": pan, "aadhaar": aadhaar, "name": name, "pincode": pincode,
        "mobile": mobile, "address": address, "relative_name": relative_name,
        "surname": _surname(name), "gst": gst,
    }


# A document of another customer's file, taken out of its booking
# (uc03_p2_file_identity), is not the booking's: its PAN, Aadhaar or mobile
# never pairs that booking with the customer's own booking (2026-11-01: 25
# moved files' new bookings were paired with the booking they were taken out
# of). Out means its evidence is FOREIGN, or it was read from a file taken
# out (identity_enforced_at_utc) -- a copy of it voided earlier, when its
# pages were grouped again, still names the same customer.
# Nor is a document a person removed from the booking (P2_DOCUMENT_VOIDED), or one gone from
# Document Intelligence (2026-11-20: Prasana Kumar Senapati's PAN card, uploaded to Jagannath
# Power and Infra's ADI-RD-261022-021 on 22 Oct and removed on 9 Nov, still paired the two at
# "100%"). A page regrouped into another document (P2_MERGED_INTO_DOCUMENT) still counts.
_NOT_TAKEN_OUT = """NOT EXISTS (
                      SELECT 1 FROM auditcore.evidence fe
                      WHERE fe.tenant_id = f.tenant_id AND fe.journey_id = f.journey_id
                        AND fe.di_document_id = f.di_document_id AND fe.association_status = 'FOREIGN')
                  AND NOT EXISTS (
                      SELECT 1 FROM auditcore.p2_document_queue fq
                      JOIN auditcore.p2_upload_batches fb
                        ON fb.tenant_id = fq.tenant_id AND fb.batch_id = fq.batch_id
                      WHERE fq.tenant_id = f.tenant_id AND fq.journey_id = f.journey_id
                        AND fq.di_document_id = f.di_document_id AND fb.identity_enforced_at_utc IS NOT NULL)
                  AND NOT EXISTS (
                      SELECT 1 FROM auditcore.evidence ve
                      WHERE ve.tenant_id = f.tenant_id AND ve.journey_id = f.journey_id
                        AND ve.di_document_id = f.di_document_id AND ve.association_status = 'VOIDED'
                        AND ve.void_reason IN ('P2_DOCUMENT_VOIDED', 'DI_DOCUMENT_NOT_FOUND')
                        AND NOT EXISTS (
                            SELECT 1 FROM auditcore.evidence ae
                            WHERE ae.tenant_id = f.tenant_id AND ae.journey_id = f.journey_id
                              AND ae.di_document_id = f.di_document_id AND ae.association_status = 'ACTIVE'))"""


def _identity_signals(
    connection: Connection, *, tenant_id: str, journey_id: UUID
) -> dict[str, Any] | None:
    """This journey's own PAN / Aadhaar / KYC name / mobile / address /
    relationship name / pincode / buyer GSTIN, each the latest-confidence
    extracted value. None when nothing identifying has been captured yet
    -- nothing to compare other journeys against."""
    rows = connection.execute(
        text(
            """
            WITH ranked AS (
                SELECT f.field_key, f.effective_value,
                       ROW_NUMBER() OVER (
                           PARTITION BY f.field_key
                           ORDER BY f.confidence_score DESC NULLS LAST, f.updated_at_utc DESC
                       ) AS row_rank
                FROM auditcore.journey_document_extracted_fields f
                WHERE f.tenant_id = :tenant_id AND f.journey_id = :journey_id
                  AND f.field_key = ANY(:field_keys)
                  AND f.effective_value IS NOT NULL
                  AND """ + _NOT_TAKEN_OUT + """
            )
            SELECT field_key, effective_value FROM ranked WHERE row_rank = 1
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id, "field_keys": _IDENTITY_FIELD_KEYS},
    ).mappings().all()
    gst = _valid_gstin(_buyer_gstin(connection, tenant_id=tenant_id, journey_id=journey_id))
    signals = _extract_signals(rows, gst=gst)
    if signals is not None:
        signals["dealer_id"] = connection.execute(
            text("SELECT dealer_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
            {"t": tenant_id, "j": journey_id},
        ).scalar_one_or_none()
    return signals


# The customer's GSTIN (product owner 2026-10-28): the buyer GSTIN of a live
# customer invoice only. A wholesale invoice's buyer is the dealership, and a
# GSTIN carrying a dealer's own PAN (printed as seller / dealer GSTIN anywhere in
# the Project) is the dealership's -- Utkal Automobiles' 21AAACU2665C1ZV paired
# AMIT PALEI with Subrat Kumar Mallick.
_BUYER_GSTIN_SQL = """
    SELECT v.journey_id, v.buyer_gstin, v.created_at_utc
    FROM auditcore.invoice_review_values v
    JOIN auditcore.evidence e
      ON e.tenant_id = v.tenant_id AND e.journey_id = v.journey_id
     AND e.di_document_id = v.source_di_document_id AND e.association_status = 'ACTIVE'
    WHERE v.tenant_id = :tenant_id AND v.buyer_gstin IS NOT NULL
      AND COALESCE(v.document_type_key, '') <> 'wholesale_invoice'
      AND substr(upper(regexp_replace(v.buyer_gstin, '\\s', '', 'g')), 3, 10) NOT IN (
          SELECT substr(upper(regexp_replace(f.effective_value #>> '{}', '\\s', '', 'g')), 3, 10)
          FROM auditcore.journey_document_extracted_fields f
          WHERE f.tenant_id = :tenant_id AND f.field_key IN ('seller_gstin', 'dealer_gstin')
            AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
          UNION
          SELECT substr(upper(regexp_replace(s.seller_gstin, '\\s', '', 'g')), 3, 10)
          FROM auditcore.invoice_review_values s
          WHERE s.tenant_id = :tenant_id AND s.seller_gstin IS NOT NULL
      )
"""

def _buyer_gstin(connection: Connection, *, tenant_id: str, journey_id: UUID) -> str | None:
    """The latest non-null buyer GSTIN off any Tax Invoice materialized for
    this journey -- lives in invoice_review_values, a separate table from
    journey_document_extracted_fields (see uc03_invoice_materialization.py)."""
    return connection.execute(
        text(
            """
            SELECT g.buyer_gstin FROM (""" + _BUYER_GSTIN_SQL + """) g
            WHERE g.journey_id = :journey_id
            ORDER BY g.created_at_utc DESC LIMIT 1
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).scalar_one_or_none()


# ── which other journeys can pair with this one at all (2026-11-13) ──────────
# Until now every check read the identity values of EVERY other journey of the
# Project and compared them here: about 8 rows a journey, so 11,600 rows a check
# on a Project of 1,400 journeys, 35,000 checks in twelve days -- 370 million
# rows carried from the database to this service, the largest single part of
# the database's data-transfer bill, and growing with the square of the
# Project (each new journey adds a check AND makes every check longer).
#
# The comparison itself is unchanged (_match_basis). What changed is which
# journeys are read: only those that share something a basis needs. Every basis
# needs one of -- the same PAN, Aadhaar, mobile or buyer GSTIN; this booking's
# surname on the other's relative's name (or the other way round); or the same
# pincode with the same surname. A journey sharing none of them cannot match on
# any basis, so leaving it unread changes no finding.
#
# The database only narrows; it never decides. Each condition is looser than
# the comparison it stands for, so no pair the comparison would make is lost:
#   * numbers are compared by their digits alone (a PAN by its four, a GSTIN by
#     its own), whatever the letters and punctuation around them;
#   * a surname is looked for anywhere in the other name (the surname is the
#     last run of letters of the name -- _normalize_name -- so it is always in
#     the text as written);
#   * a value the database's text form may not render the way this module
#     reads it (digits of another script, a value stored as a list, an object
#     or a decimal number) keeps its journey in, to be compared here as before.
_NUMBER_FIELDS: list[str] = ["pan_number", "aadhaar_number", "customer_phone", "address_pincode"]
_NOT_ASCII_DIGIT = re.compile(r"[^0-9]")

# In the function a name is compared in capitals under COLLATE "C": only A-Z / a-z change case,
# exactly the letters a surname is made of.

# The other bookings sharing a PAN, Aadhaar, mobile, surname or pincode with this one are found
# by auditcore.duplicate_sharing_journeys (migration 0270), each kind of match through its own
# index (0269). It is a database function because of row security: under it Postgres will not
# use a comparison made with regexp_replace, upper or LIKE as an index condition, so the same
# statement run by the application's role fetched every name, mobile and number row of the
# Project (130 ms a booking on live, 3 Dec 2026) where the function takes 4 ms. The function
# keeps the Project itself and refuses any other than the session's. What is compared, and
# with what, is described above and is unchanged; to change it, replace the function in a new
# migration (tests/test_duplicate_lookup_indexes.py holds it to these field lists).
_SHARING_JOURNEYS_SQL = """
    SELECT journey_id
    FROM auditcore.duplicate_sharing_journeys(
        CAST(:tenant_id AS text), CAST(:journey_id AS uuid), CAST(:pan_digits AS text), CAST(:aadhaar AS text),
        CAST(:mobile AS text), CAST(:pincode AS text), CAST(:surname_like AS text),
        CAST(:relative_surname_like AS text)) AS shared(journey_id)
"""


# How many journeys are read at a time when only "is there anyone to compare
# with at all" is asked (see _another_journey_is_identified).
_PROBE_BATCH = 20


def _ascii_digits(value: Any) -> str | None:
    digits = _NOT_ASCII_DIGIT.sub("", str(value or ""))
    return digits or None


def _sharing_journey_ids(
    connection: Connection, *, tenant_id: str, journey_id: UUID, signals: dict[str, Any]
) -> list[UUID]:
    """The other journeys of the Project that share something a match basis
    needs with this one -- the only ones worth reading and comparing."""
    surname = signals.get("surname")
    relative_surname = _surname(signals.get("relative_name"))
    ids = set(connection.execute(
        text(_SHARING_JOURNEYS_SQL),
        {
            "tenant_id": tenant_id, "journey_id": journey_id,
            "pan_digits": _ascii_digits(signals.get("pan")),
            "aadhaar": signals.get("aadhaar"),
            "mobile": signals.get("mobile"),
            "pincode": signals.get("pincode"),
            "surname_like": f"%{surname}%" if surname else None,
            "relative_surname_like": f"%{relative_surname}%" if relative_surname else None,
        },
    ).scalars().all())
    gst_digits = _ascii_digits(signals.get("gst"))
    if gst_digits:
        ids.update(connection.execute(
            text(
                """
                SELECT DISTINCT v.journey_id
                FROM (""" + _BUYER_GSTIN_SQL + """) v
                WHERE v.journey_id <> :journey_id
                  AND regexp_replace(v.buyer_gstin, '[^0-9]', '', 'g') = :gst_digits
                """
            ),
            {"tenant_id": tenant_id, "journey_id": journey_id, "gst_digits": gst_digits},
        ).scalars().all())
    return list(ids)


def _signals_of_journeys(
    connection: Connection, *, tenant_id: str, journey_ids: list[UUID]
) -> list[dict[str, Any]]:
    """These journeys' own latest identity signals -- one record per journey
    that has any, read in two round trips however many journeys are asked for."""
    if not journey_ids:
        return []
    rows = connection.execute(
        text(
            """
            WITH ranked AS (
                SELECT f.journey_id, f.field_key, f.effective_value,
                       ROW_NUMBER() OVER (
                           PARTITION BY f.journey_id, f.field_key
                           ORDER BY f.confidence_score DESC NULLS LAST, f.updated_at_utc DESC
                       ) AS row_rank
                FROM auditcore.journey_document_extracted_fields f
                JOIN auditcore.journeys j
                  ON j.tenant_id = f.tenant_id AND j.journey_id = f.journey_id
                WHERE f.tenant_id = :tenant_id AND f.journey_id = ANY(:journey_ids)
                  AND f.field_key = ANY(:field_keys)
                  AND f.effective_value IS NOT NULL
                  AND """ + _NOT_TAKEN_OUT + """
            )
            SELECT r.journey_id, r.field_key, r.effective_value, j.created_at_utc, j.dealer_id
            FROM ranked r
            JOIN auditcore.journeys j
              ON j.tenant_id = :tenant_id AND j.journey_id = r.journey_id
            WHERE r.row_rank = 1
            """
        ),
        {"tenant_id": tenant_id, "journey_ids": journey_ids, "field_keys": _IDENTITY_FIELD_KEYS},
    ).mappings().all()

    by_journey: dict[UUID, list[Any]] = {}
    created_at_by_journey: dict[UUID, Any] = {}
    dealer_by_journey: dict[UUID, Any] = {}
    for row in rows:
        by_journey.setdefault(row["journey_id"], []).append(row)
        created_at_by_journey[row["journey_id"]] = row["created_at_utc"]
        dealer_by_journey[row["journey_id"]] = row["dealer_id"]

    gst_rows = connection.execute(
        text(
            """
            SELECT DISTINCT ON (v.journey_id) v.journey_id, v.buyer_gstin, j.created_at_utc
            FROM (""" + _BUYER_GSTIN_SQL + """) v
            JOIN auditcore.journeys j ON j.tenant_id = :tenant_id AND j.journey_id = v.journey_id
            WHERE v.journey_id = ANY(:journey_ids)
            ORDER BY v.journey_id, v.created_at_utc DESC
            """
        ),
        {"tenant_id": tenant_id, "journey_ids": journey_ids},
    ).mappings().all()
    gst_by_journey = {
        row["journey_id"]: value
        for row in gst_rows
        if (value := _valid_gstin(row["buyer_gstin"])) is not None
    }
    for row in gst_rows:
        created_at_by_journey.setdefault(row["journey_id"], row["created_at_utc"])

    candidates = []
    # A journey whose only identifying signal is its buyer GSTIN (no KYC
    # extraction at all yet) has no entry in by_journey -- iterate the
    # union of both sources, or GST-only candidates are silently dropped
    # before ever being compared (the exact bug this fixes).
    for candidate_journey_id in by_journey.keys() | gst_by_journey.keys():
        journey_rows = by_journey.get(candidate_journey_id, [])
        signals = _extract_signals(journey_rows, gst=gst_by_journey.get(candidate_journey_id))
        if signals is None:
            continue
        signals["journey_id"] = candidate_journey_id
        signals["created_at_utc"] = created_at_by_journey[candidate_journey_id]
        signals["dealer_id"] = dealer_by_journey.get(candidate_journey_id)
        candidates.append(signals)
    return candidates


def _candidate_journeys(
    connection: Connection, *, tenant_id: str, journey_id: UUID, signals: dict[str, Any]
) -> list[dict[str, Any]]:
    """The other journeys of this tenant that can pair with this one on any
    basis, each with its own latest identity signals."""
    return _signals_of_journeys(
        connection, tenant_id=tenant_id,
        journey_ids=_sharing_journey_ids(
            connection, tenant_id=tenant_id, journey_id=journey_id, signals=signals),
    )


def _another_journey_is_identified(connection: Connection, *, tenant_id: str, journey_id: UUID) -> bool:
    """Whether the Project has any other journey with something identifying on
    it. The rule's log reads "examined 0" as "nothing to compare with yet"
    (SKIPPED) and anything else as checked (PASS); with only the journeys that
    can pair being read, an empty list no longer says which of the two it is.
    Reads a few journeys at a time, newest first, and stops at the first one
    that has a signal -- on a live Project that is the first batch."""
    offset = 0
    while True:
        batch = list(connection.execute(
            text(
                """
                SELECT journey_id FROM auditcore.journeys
                WHERE tenant_id = :tenant_id AND journey_id <> :journey_id
                ORDER BY created_at_utc DESC, journey_id
                LIMIT :limit OFFSET :offset
                """
            ),
            {"tenant_id": tenant_id, "journey_id": journey_id, "limit": _PROBE_BATCH, "offset": offset},
        ).scalars().all())
        if not batch:
            return False
        if _signals_of_journeys(connection, tenant_id=tenant_id, journey_ids=batch):
            return True
        offset += len(batch)


def _match_basis(signals: dict[str, Any], candidate: dict[str, Any]) -> str | None:
    if signals["pan"] and candidate["pan"] and signals["pan"] == candidate["pan"]:
        return "PAN"
    if signals["aadhaar"] and candidate["aadhaar"] and signals["aadhaar"] == candidate["aadhaar"]:
        return "AADHAAR"
    if _same_person_by_name(signals["name"], candidate["relative_name"]) or _same_person_by_name(
        candidate["name"], signals["relative_name"]
    ):
        return "CUSTOMER_MATCHES_RELATIVE"
    if (
        signals["pincode"] and candidate["pincode"] and signals["pincode"] == candidate["pincode"]
        and _same_person_by_name(signals["name"], candidate["name"])
    ):
        return "NAME_AND_ADDRESS"
    if signals["gst"] and candidate["gst"] and signals["gst"] == candidate["gst"]:
        return "GST"
    if signals["mobile"] and candidate["mobile"] and signals["mobile"] == candidate["mobile"]:
        if signals.get("dealer_id") and candidate.get("dealer_id") and signals["dealer_id"] != candidate["dealer_id"]:
            return "MOBILE_OTHER_DEALERSHIP"
        return "MOBILE"
    # The same surname and pincode no longer pairs two bookings (product owner
    # 19 Nov 2026): in Odisha a Sahoo, Barik or Naik shares a pincode with many
    # unrelated customers -- 39 of 42 open "possible duplicate" flags were raised
    # on it, one Barik booking "matched" by four different Bariks. A surname with
    # the given name too (NAME_AND_ADDRESS, above) still does.
    return None


# ── what actually matched, for the reviewer (2026-10-23) ─────────────────────
# "GSTIN · 75%" tells a reviewer the basis but not the evidence, so a wrong
# pairing could not be told from a right one without opening both journeys.
# The values that matched are recorded on the finding when it is raised and
# shown beside the pair. Numbers that identify a person are masked to their
# last four; a GSTIN and a pincode are not, because they identify a business
# or a locality and are what the reviewer has to read to judge the match.
_MASKED_FIELDS: frozenset[str] = frozenset({"pan", "aadhaar", "mobile"})
_MATCH_FIELD_LABEL: dict[str, str] = {
    "pan": "PAN",
    "aadhaar": "Aadhaar",
    "gst": "Buyer GSTIN",
    "mobile": "Mobile",
    "name": "KYC name",
    "relative_name": "Relative on KYC",
    "surname": "Surname",
    "pincode": "Pincode",
    "address": "Address",
}
# Which signals each basis actually compared, in the order they were compared.
_BASIS_FIELDS: dict[str, tuple[str, ...]] = {
    "VIN": (),
    "OTF": (),
    "RECEIPT": (),
    "PAN": ("pan",),
    "AADHAAR": ("aadhaar",),
    "CUSTOMER_MATCHES_RELATIVE": ("name", "relative_name"),
    "NAME_AND_ADDRESS": ("name", "pincode"),
    "GST": ("gst",),
    "MOBILE": ("mobile",),
    "MOBILE_OTHER_DEALERSHIP": ("mobile",),
    "SURNAME_AND_PINCODE": ("surname", "pincode"),
    "SIMILAR_ADDRESS": ("address",),
}
_MAX_SHOWN_LENGTH = 80


def _shown(field: str, value: Any) -> str | None:
    """One value as a reviewer should see it: masked where it identifies a
    person, trimmed where it is long."""
    if value is None:
        return None
    text_value = str(value).strip()
    if not text_value:
        return None
    if field in _MASKED_FIELDS:
        return text_value if len(text_value) <= 4 else f"{'X' * (len(text_value) - 4)}{text_value[-4:]}"
    if len(text_value) > _MAX_SHOWN_LENGTH:
        return f"{text_value[:_MAX_SHOWN_LENGTH].rstrip()}…"
    return text_value


def _matched_fields(basis: str, signals: dict[str, Any], candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """The field-by-field evidence behind one pairing: what this booking
    carried, what the other one carried, and whether the two are identical
    or merely similar (the fuzzy bases never compare equal strings)."""
    fields: list[dict[str, Any]] = []
    for field in _BASIS_FIELDS.get(basis, ()):
        if basis == "CUSTOMER_MATCHES_RELATIVE":
            # The comparison crosses the two sides: one booking's customer
            # against the other's named relative, whichever way round matched.
            this_value, other_value = (
                (signals["name"], candidate["relative_name"])
                if _same_person_by_name(signals["name"], candidate["relative_name"])
                else (signals["relative_name"], candidate["name"])
            )
            if field == "relative_name":
                continue
            fields.append({
                "field": "name_vs_relative",
                "label": "KYC name vs relative on the other booking",
                "thisValue": _shown("name", this_value),
                "otherValue": _shown("name", other_value),
                "exact": False,
            })
            continue
        this_value, other_value = signals.get(field), candidate.get(field)
        if this_value is None and other_value is None:
            continue
        fields.append({
            "field": field,
            "label": _MATCH_FIELD_LABEL.get(field, field),
            "thisValue": _shown(field, this_value),
            "otherValue": _shown(field, other_value),
            "exact": bool(this_value) and str(this_value) == str(other_value),
        })
    return fields


# Two bookings of one customer are two bookings, not a duplicate, when what
# each booking is shows they differ (2026-11-01: of 86 open duplicate tasks,
# 58 paired bookings with different booking numbers, receipts and vehicles --
# a repeat buyer such as Hrushikesh Mahanty's two pick-ups, chassis ...1H73515
# and ...5H16927, or a relative or namesake). A booking's own numbers: the
# booking number its docket / booking form prints, the receipt numbers, and
# the chassis the vehicle invoice, insurance, RC or RTO challan prints (an
# accessory invoice or credit note may be filed on the wrong booking, so it
# does not count). One shared number keeps the pair; with nothing to compare,
# the pair stays too.
_MIN_NUMBER_LENGTH = 5


# A receipt is one payment: the same receipt NUMBER on two bookings is the same
# receipt only when the PAYER'S NAME and the AMOUNT on it are the same too
# (product owner 20 Nov 2026: "receipt number is quite impossible to be same ..
# if same check if the name of the person and amount is same, only"; on 19 Nov
# it was number, amount and date). A number alone is one misread digit away
# from another receipt of the same series: AMC-C/5872/26-27 was read off Hemanta
# Sahoo's Rs 1,99,000 cash receipt and off Ranjubala Pradhan's Rs 62,500 one.
# The payer and amount are read off the same receipt document as its number; a
# receipt whose amount or payer was not read cannot be confirmed and does not
# pair.
_RECEIPT_AMOUNT_DATE = """
           (SELECT a.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields a
             WHERE a.tenant_id = f.tenant_id AND a.journey_id = f.journey_id
               AND a.di_document_id = f.di_document_id AND a.field_key = 'amount_paid'
               AND a.effective_value IS NOT NULL AND a.effective_value <> 'null'::jsonb
             ORDER BY a.confidence_score DESC NULLS LAST, a.updated_at_utc DESC LIMIT 1) AS amount,
           (SELECT d.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields d
             WHERE d.tenant_id = f.tenant_id AND d.journey_id = f.journey_id
               AND d.di_document_id = f.di_document_id AND d.field_key = 'customer_name'
               AND d.effective_value IS NOT NULL AND d.effective_value <> 'null'::jsonb
             ORDER BY d.confidence_score DESC NULLS LAST, d.updated_at_utc DESC LIMIT 1) AS payer"""
_AMOUNT_TEXT = re.compile(r"[^0-9.]")


def _receipt_amount(value: Any) -> Decimal | None:
    """The amount in rupees, whatever its separators ("1,99,000.00", 199000)."""
    cleaned = _AMOUNT_TEXT.sub("", str(value or ""))
    if not cleaned or cleaned.count(".") > 1:
        return None
    try:
        amount = Decimal(cleaned)
    except InvalidOperation:
        return None
    return amount.quantize(Decimal("0.01")) if amount > 0 else None


# The payer as printed: "RANJUBALA PRADHAN-AYHPP9337L", "Hemanta Sahoo-R270866730"
# -- a PAN or customer code after the name is not the name.
_NAME_TOKEN = re.compile(r"[A-Z0-9]+")
_SAME_PAYER_RATIO = 0.85


def _payer_name(value: Any) -> str | None:
    """The payer's name on a receipt: its words, no code or PAN, upper case."""
    words = [w for w in _NAME_TOKEN.findall(str(value or "").upper()) if not any(c.isdigit() for c in w)]
    name = " ".join(words)
    return name if len(name.replace(" ", "")) >= _MINIMUM_NAME_LENGTH else None


def _same_payer(a: str, b: str) -> bool:
    """The same payer, a misread letter allowed ("SEIKH" / "SEIKH", "BIBI" / "BIBl")."""
    return a == b or SequenceMatcher(None, a, b).ratio() >= _SAME_PAYER_RATIO


def _receipt_key(number: str, amount: Any, payer: Any) -> str | None:
    """One receipt: its number, amount and payer together. None when the amount
    or payer was not read -- the receipt cannot be confirmed as the same."""
    rupees, name = _receipt_amount(amount), _payer_name(payer)
    if rupees is None or name is None:
        return None
    return f"{number}|{rupees}|{name}"


def same_receipt(a: str, b: str) -> bool:
    """Two receipt keys name one receipt: the same number and amount, the same payer."""
    if a.count("|") != 2 or b.count("|") != 2:
        return a == b
    number_a, rupees_a, name_a = a.split("|")
    number_b, rupees_b, name_b = b.split("|")
    return number_a == number_b and rupees_a == rupees_b and _same_payer(name_a, name_b)


def _shares_receipt(left: set[str], right: set[str]) -> bool:
    return any(same_receipt(a, b) for a in left for b in right)


def _receipt_shown(key: str) -> str:
    """AMCB308092627 (Rs 5,000.00, DILLIP RAY) -- what the reviewer reads."""
    number, rupees, name = key.split("|")
    return f"{number} (Rs {_rupees_text(Decimal(rupees))}, {name})"


def _rupees_text(amount: Decimal) -> str:
    whole, _, paise = f"{amount:.2f}".partition(".")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join([*groups, tail]) + f".{paise}"


# A booking or receipt number carries digits (product owner 19 Nov 2026): the
# booking form's label "ORDER" was read as the booking number of SHI-KB-261023-009
# and SHI-KB-261024-002, pairing B-ONE BUSINESS HOUSE with Siddharth Kumar Rath.
# A word is a label, not a number; at least _MIN_NUMBER_DIGITS digits are needed.
_MIN_NUMBER_DIGITS = 4


def _usable_number(kind: str, number: str) -> bool:
    if len(number) < _MIN_NUMBER_LENGTH:
        return False
    if kind in ("B", "R"):
        return sum(1 for character in number if character.isdigit()) >= _MIN_NUMBER_DIGITS
    return True


_BOOKING_NUMBERS_SQL = """
    SELECT CASE
             WHEN e.document_type_key IN ('booking_docket', 'booking_form') AND f.field_key = 'booking_reference_number'
               THEN 'B'
             WHEN e.document_type_key IN ('dealer_receipt', 'payment_receipt') AND f.field_key = 'receipt_number'
               THEN 'R'
             WHEN f.field_key IN ('chassis_number', 'vin_number') THEN 'C'
           END AS kind,
           upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) AS number,
           """ + _RECEIPT_AMOUNT_DATE + """
    FROM auditcore.journey_document_extracted_fields f
    JOIN auditcore.evidence e
      ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id AND e.di_document_id = f.di_document_id
     AND e.association_status = 'ACTIVE'
    WHERE f.tenant_id = :tenant_id AND f.journey_id = :journey_id
      AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
      AND (
        (e.document_type_key IN ('booking_docket', 'booking_form') AND f.field_key = 'booking_reference_number')
        OR (e.document_type_key IN ('dealer_receipt', 'payment_receipt') AND f.field_key = 'receipt_number')
        OR (e.document_type_key IN ('customer_invoice_dms', 'tax_invoice_tally', 'insurance_cover', 'vehicle_rc',
                                    'rto_challan')
            AND f.field_key IN ('chassis_number', 'vin_number'))
      )
      AND """ + _NOT_TAKEN_OUT + """
"""
_CHASSIS_TAIL = 8


def _booking_numbers(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {"B": set(), "R": set(), "C": set(), "M": set()}
    for row in connection.execute(
        text(_BOOKING_NUMBERS_SQL), {"tenant_id": tenant_id, "journey_id": journey_id}
    ).mappings().all():
        number, kind = str(row["number"] or ""), row["kind"]
        if kind not in out or not _usable_number(kind, number):
            continue
        if kind == "R":
            key = _receipt_key(number, row["amount"], row["payer"])
            if key is not None:
                out["R"].add(key)
            continue
        # A chassis is printed in full or by its last digits ("T2H36974").
        out[kind].add(number[-_CHASSIS_TAIL:] if kind == "C" else number)
    # The vehicle model (2026-11-02): its identity across spellings, the
    # Bolero family split by series (#468).
    vehicle = connection.execute(
        text("SELECT model_name_snapshot, variant_name_snapshot FROM auditcore.journey_products "
             "WHERE tenant_id = :t AND journey_id = :j"), {"t": tenant_id, "j": journey_id},
    ).first()
    if vehicle is not None and vehicle[0]:
        from audit_core.oem_price_masters import price_list_model_key

        out["M"].add(price_list_model_key(vehicle[0], vehicle[1]))
    return out


# The bases that name the same customer (the high-probability levels): only
# for these does a different model make two separate bookings. A relative's
# name or a shared surname and pincode stays for the Team Lead (product
# owner, 2026-11-02: "Keep, TL closes them").
_SAME_CUSTOMER_BASES = frozenset({"PAN", "AADHAAR", "GST", "MOBILE", "MOBILE_OTHER_DEALERSHIP"})


def different_bookings(left: dict[str, set[str]], right: dict[str, set[str]], *, by_model: bool = True) -> bool:
    """Whether two bookings' own numbers show they are different bookings: no
    booking number, receipt or chassis in common, and different booking
    numbers or different vehicles on both -- a different chassis, or (product
    owner, 2026-11-02: "different booking numbers or vehicles") a different
    model (SAROJ KUMAR PANIGRAHI: an XEV 9S at one dealership and an XUV 700
    at another, nothing in common). A shared number always keeps the pair: a
    misread model never splits one booking (Monika Sahu's copies share a
    receipt)."""
    if any(left[kind] & right[kind] for kind in ("B", "C")) or _shares_receipt(left["R"], right["R"]):
        return False
    if (left["B"] and right["B"]) or (left["C"] and right["C"]):
        return True
    return by_model and bool(left.get("M") and right.get("M") and not left["M"] & right["M"])


def relative_booking(own: dict[str, set[str]], theirs: dict[str, set[str]]) -> bool:
    """A booking made in a relative's name (product owner 2026-11-17: "compares new booking
    file relationship name with any existing name in the bookings (not where we get delivery
    documents) and they have same model"): the customer's name is the other booking's
    father's / spouse's name on its KYC, or the other way round (_match_basis), and both are
    for one model, and the other is still a booking -- no vehicle (VIN) on it yet."""
    return bool(own.get("M") and theirs.get("M") and own["M"] & theirs["M"]) and not theirs.get("C")


def two_vehicles(left: dict[str, set[str]], right: dict[str, set[str]]) -> bool:
    """Two bookings are two vehicles when both carry a chassis and no chassis
    is shared, or both carry a model and the models differ (product owner
    20 Nov 2026: "same PAN is ok for different models and different chasis").
    A booking with no chassis or model read yet proves nothing."""
    if left["C"] and right["C"]:
        return not left["C"] & right["C"]
    return bool(left.get("M") and right.get("M") and not left["M"] & right["M"])


# The booking's own numbers on another live booking (closing list item 6,
# product owner 2026-11-16, check catalogue C1/C2): the same vehicle (its VIN,
# or the chassis ending a document prints), the same booking number (OTF) or
# the same receipt number. 15 Nov: 39 receipt numbers on 78 journeys and 3 VIN
# pairs were never flagged -- the detector compared only the customer. A
# booking or receipt number is a dealership's own series: matched within the
# dealership; a VIN anywhere in the Project.
_NUMBER_BASES = (("C", "VIN"), ("B", "OTF"), ("R", "RECEIPT"))
# The other bookings carrying one of this booking's own numbers are found by
# auditcore.duplicate_shared_numbers (migration 0270): one SELECT a kind of number, each going
# to these numbers through an index (0269) -- a function for the same reason as
# duplicate_sharing_journeys above. Until 3 Dec 2026 every booking, receipt and chassis number
# of the Project was read with its paper and its booking to find the ones equal to these.
_SHARED_NUMBERS_SQL = """
    SELECT o_journey_id AS journey_id, o_kind AS kind, o_number AS number, o_amount AS amount, o_payer AS payer
    FROM auditcore.duplicate_shared_numbers(
        CAST(:tenant_id AS text), CAST(:journey_id AS uuid), CAST(:dealer_id AS uuid),
        CAST(:bookings AS text[]), CAST(:receipts AS text[]), CAST(:chassis AS text[]))
"""


def shared_numbers(connection: Connection, *, tenant_id: str, journey_id: UUID,
                   own: dict[str, set[str]]) -> dict[UUID, tuple[str, str]]:
    """The other journeys that carry one of this booking's own numbers: for
    each, (the strongest basis, the number shared)."""
    if not (own["C"] or own["B"] or own["R"]):
        return {}
    dealer_id = connection.execute(
        text("SELECT dealer_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
        {"t": tenant_id, "j": journey_id},
    ).scalar_one_or_none()
    rows = connection.execute(
        text(_SHARED_NUMBERS_SQL),
        {"tenant_id": tenant_id, "journey_id": journey_id, "dealer_id": dealer_id,
         "chassis": sorted(own["C"]), "bookings": sorted(own["B"]),
         "receipts": sorted({key.split("|")[0] for key in own["R"]})},
    ).mappings().all()
    rank = {kind: i for i, (kind, _) in enumerate(_NUMBER_BASES)}
    basis_of = dict(_NUMBER_BASES)
    out: dict[UUID, tuple[str, str]] = {}
    for row in sorted(rows, key=lambda r: rank[r["kind"]]):
        number, kind = str(row["number"] or ""), row["kind"]
        if not _usable_number(kind, number):
            continue
        if kind == "R":
            # The same number only: the same receipt when its payer and amount agree too.
            key = _receipt_key(number, row["amount"], row["payer"])
            mine = next((k for k in sorted(own["R"]) if key is not None and same_receipt(k, key)), None)
            if mine is None:
                continue
            shown = _receipt_shown(mine)
        else:
            shown = number[-_CHASSIS_TAIL:] if kind == "C" else number
        out.setdefault(row["journey_id"], (basis_of[kind], shown))
    return out


def _withdrawn(connection: Connection, *, tenant_id: str, journey_id: UUID) -> bool:
    """A booking the team cancelled or closed as a duplicate (2026-11-02):
    the duplicate is dealt with, and a cancelled booking is no one's copy --
    it is never paired."""
    return bool(connection.execute(
        text(
            """
            SELECT EXISTS (
              SELECT 1 FROM auditcore.journey_stage_states
              WHERE tenant_id = :t AND journey_id = :j AND stage_code = 'BOOKING'
                AND business_status IN ('BOOKING_CANCELLED', 'DUPLICATE_BOOKING'))
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).scalar_one())


def _booking_confirm_date(connection: Connection, *, tenant_id: str, journey_id: UUID) -> Any:
    """The receipt date on which this journey's running Booking payments
    first met the minimum booking amount -- set by
    ``evaluate_minimum_booking_payment`` onto
    ``journey_stage_states.booking_confirm_date``. None when the minimum
    hasn't been reached yet (or no Booking stage row exists at all)."""
    return connection.execute(
        text(
            """
            SELECT booking_confirm_date FROM auditcore.journey_stage_states
            WHERE tenant_id = :tenant_id AND journey_id = :journey_id AND stage_code = 'BOOKING'
            """
        ),
        {"tenant_id": tenant_id, "journey_id": journey_id},
    ).scalar_one_or_none()


def _void_open_finding_with_stale_basis(
    connection: Connection,
    *,
    tenant_id: str,
    journey_id: UUID,
    rule_key: str,
    basis: str,
    correlation_id: str,
    percent: int | None = None,
) -> bool:
    """Replace an OPEN finding that was raised on a different match basis (or, 2026-11-17, at
    another probability: a PAN match is 100% with the mobile too, 90% without).

    The basis, confidence and severity are fixed when a finding is raised
    (its RAISED event is append-only), and ``_machine_flag`` returns an
    existing finding untouched. A pair first seen on the mobile number alone
    therefore stayed "MOBILE 70%" after the PAN and Aadhaar were read and
    matched too. When the current basis differs, the OPEN finding is voided
    (closing its open tasks, as any void does) and ``_machine_flag`` then
    raises a fresh one on the current basis. A finding a Team Lead has
    already acknowledged is left alone: someone has reviewed it. A failure
    here leaves the finding as it was."""
    try:
        with connection.begin_nested():
            row = connection.execute(
                text(
                    """
                    SELECT f.audit_finding_id,
                           (SELECT e.safe_payload ->> 'matchBasis'
                              FROM auditcore.audit_finding_events e
                             WHERE e.tenant_id = f.tenant_id
                               AND e.audit_finding_id = f.audit_finding_id
                               AND e.event_type = 'RAISED'
                             ORDER BY e.occurred_at_utc LIMIT 1) AS stored_basis,
                           (SELECT e.safe_payload ->> 'matchConfidencePercent'
                              FROM auditcore.audit_finding_events e
                             WHERE e.tenant_id = f.tenant_id
                               AND e.audit_finding_id = f.audit_finding_id
                               AND e.event_type = 'RAISED'
                             ORDER BY e.occurred_at_utc LIMIT 1) AS stored_percent,
                           f.severity AS stored_severity
                    FROM auditcore.audit_findings f
                    WHERE f.tenant_id = :tenant_id AND f.journey_id = :journey_id
                      AND f.stage_code = :stage AND f.rule_key = :rule_key
                      AND f.finding_status = 'OPEN'
                    ORDER BY f.created_at_utc DESC, f.audit_finding_id DESC
                    LIMIT 1
                    """
                ),
                {"tenant_id": tenant_id, "journey_id": journey_id, "stage": _STAGE, "rule_key": rule_key},
            ).mappings().one_or_none()
            same_percent = percent is None or str(row["stored_percent"] if row else "") == str(percent)
            if row is None or (row["stored_basis"] == basis
                                and row["stored_severity"] == _SEVERITY_BY_BASIS[basis] and same_percent):
                return False
            note = (f"Match basis changed from {row['stored_basis'] or 'unknown'} to {basis}; "
                    "raised again on the current basis." if row["stored_basis"] != basis else
                    f"Match level for {basis} changed (2026-10-28); raised again at the current level.")
            voided = connection.execute(
                text(
                    """
                    UPDATE auditcore.audit_findings
                    SET finding_status = 'VOIDED', resolution_reason = :note,
                        updated_at_utc = now(), version_no = version_no + 1
                    WHERE tenant_id = :tenant_id AND audit_finding_id = :finding_id
                      AND finding_status = 'OPEN'
                    """
                ),
                {"tenant_id": tenant_id, "finding_id": row["audit_finding_id"], "note": note},
            )
            if voided.rowcount != 1:
                return False
            connection.execute(
                text(
                    """
                    INSERT INTO auditcore.audit_finding_events (
                        tenant_id, audit_finding_id, journey_id, stage_code,
                        event_type, actor_id, actor_role_snapshot, safe_payload, correlation_id
                    ) VALUES (
                        :tenant_id, :finding_id, :journey_id, :stage,
                        'VOIDED', NULL, 'SYSTEM', CAST(:payload AS jsonb), :correlation_id
                    )
                    """
                ),
                {
                    "tenant_id": tenant_id,
                    "finding_id": row["audit_finding_id"],
                    "journey_id": journey_id,
                    "stage": _STAGE,
                    "payload": json.dumps({"note": note, "previousBasis": row["stored_basis"], "currentBasis": basis}),
                    "correlation_id": correlation_id,
                },
            )
            return True
    except Exception:
        logger.warning("duplicate booking finding refresh failed", exc_info=True)
        return False


def _void_cleared_finding(
    connection: Connection, *, tenant_id: str, journey_id: UUID, rule_key: str, correlation_id: str,
) -> bool:
    """A pair the system cleared ("No longer matches an earlier booking after
    correction") that matches again is raised afresh (2026-11-01).

    ``_machine_flag`` reuses the latest finding that is not VOIDED, a
    RESOLVED one included, so a pair cleared once and matched again was
    counted as raised with no open finding: its check task had nothing to
    show and read "The audit check failed. Review the related documents."
    (UTK-RM-261019-002, UTK-SB-261027-004 and four more on 2026-11-01). The
    system's own clearing (disposition FIXED, by no one) is voided, as a
    finding raised on a stale basis is, and ``_machine_flag`` then raises a
    fresh one with what matches now. A Team Lead's verdict (a confirmed
    breach, a false positive) is a person's decision and stays."""
    try:
        with connection.begin_nested():
            row = connection.execute(
                text(
                    """
                    SELECT audit_finding_id, finding_status, disposition, resolved_by_actor_id
                    FROM auditcore.audit_findings
                    WHERE tenant_id=:tenant_id AND journey_id=:journey_id AND stage_code=:stage
                      AND rule_key=:rule_key AND finding_status <> 'VOIDED'
                    ORDER BY created_at_utc DESC, audit_finding_id DESC
                    LIMIT 1
                    """
                ),
                {"tenant_id": tenant_id, "journey_id": journey_id, "stage": _STAGE, "rule_key": rule_key},
            ).mappings().one_or_none()
            if row is None or row["finding_status"] != "RESOLVED" or row["resolved_by_actor_id"] is not None:
                return False
            if row["disposition"] != "FIXED":
                # Closed by the system for another reason (its task cancelled
                # with an earlier finding of the pair): raised again when its
                # task can come back -- a duplicate is reported (2026-11-20).
                # A Team Lead's verdict, a check switched off, a cleanup stay.
                from audit_core.uc03_finding_invariants import (
                    PERSON_DISPOSITIONS,
                    finding_may_open,
                )

                if row["disposition"] in PERSON_DISPOSITIONS or not finding_may_open(
                        connection, tenant_id=tenant_id, journey_id=journey_id, code=_RULE_PREFIX):
                    return False
            note = "Matches the other booking again after it was cleared; raised again with what matches now."
            voided = connection.execute(
                text(
                    """
                    UPDATE auditcore.audit_findings
                    SET finding_status = 'VOIDED', resolution_reason = :note,
                        updated_at_utc = now(), version_no = version_no + 1
                    WHERE tenant_id = :tenant_id AND audit_finding_id = :finding_id
                      AND finding_status = 'RESOLVED'
                    """
                ),
                {"tenant_id": tenant_id, "finding_id": row["audit_finding_id"], "note": note},
            )
            if voided.rowcount != 1:
                return False
            connection.execute(
                text(
                    """
                    INSERT INTO auditcore.audit_finding_events (
                        tenant_id, audit_finding_id, journey_id, stage_code,
                        event_type, actor_id, actor_role_snapshot, safe_payload, correlation_id
                    ) VALUES (
                        :tenant_id, :finding_id, :journey_id, :stage,
                        'VOIDED', NULL, 'SYSTEM', CAST(:payload AS jsonb), :correlation_id
                    )
                    """
                ),
                {"tenant_id": tenant_id, "finding_id": row["audit_finding_id"], "journey_id": journey_id,
                 "stage": _STAGE, "payload": json.dumps({"note": note}), "correlation_id": correlation_id},
            )
            return True
    except Exception:
        logger.warning("duplicate booking cleared finding refresh failed", exc_info=True)
        return False


def _resolve_reverse_finding(
    connection: Connection, *, tenant_id: str, holder_journey_id: UUID, duplicate_journey_id: UUID,
    correlation_id: str,
) -> int:
    rows = connection.execute(
        text(
            """
            SELECT audit_finding_id FROM auditcore.audit_findings
            WHERE tenant_id=:tenant_id AND journey_id=:holder AND finding_type_code=:finding_type
              AND rule_key=:rule_key AND finding_status IN ('OPEN','ACKNOWLEDGED')
            """
        ),
        {"tenant_id": tenant_id, "holder": holder_journey_id, "finding_type": _FINDING_TYPE,
         "rule_key": f"{_RULE_PREFIX}:{duplicate_journey_id}"},
    ).scalars().all()
    for finding_id in rows:
        _resolve_finding(
            connection, tenant_id=tenant_id, journey_id=holder_journey_id, stage_code=_STAGE,
            finding_id=finding_id, actor_id=None, correlation_id=correlation_id,
            note="This booking holds the booking; the other one is flagged as the duplicate.",
        )
    return len(rows)


_NUMBER_TITLES = {
    "VIN": "The same vehicle is on another booking",
    "OTF": "The same booking number is on another booking",
    "RECEIPT": "The same receipt number is on another booking",
    "SHARED_RECEIPT": "The same receipt is on a booking of another vehicle",
    "OTHER_VEHICLE_PAPER": "A paper of one vehicle is filed on the booking of another",
}


def _number_title(basis: str) -> str:
    return _NUMBER_TITLES[basis]


def _vehicle_text(connection: Connection, *, tenant_id: str, journey_id: UUID) -> str:
    row = connection.execute(
        text("SELECT model_name_snapshot, variant_name_snapshot FROM auditcore.journey_products "
             "WHERE tenant_id=:t AND journey_id=:j ORDER BY updated_at_utc DESC LIMIT 1"),
        {"t": tenant_id, "j": journey_id},
    ).first()
    return " ".join(str(part) for part in (row or ()) if part) or "vehicle not read"


def _receipt_remarks(connection: Connection, *, tenant_id: str, journey_id: UUID, number: str) -> str | None:
    """What the receipt says it was paid towards ("TOWARDS BOOKING OF SUPRO EXCEL")."""
    remarks = connection.execute(
        text("""
            SELECT r.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields n
            JOIN auditcore.evidence e ON e.tenant_id = n.tenant_id AND e.journey_id = n.journey_id
             AND e.di_document_id = n.di_document_id AND e.association_status = 'ACTIVE'
            JOIN auditcore.journey_document_extracted_fields r ON r.tenant_id = n.tenant_id
             AND r.journey_id = n.journey_id AND r.di_document_id = n.di_document_id AND r.field_key = 'remarks'
            WHERE n.tenant_id = :t AND n.journey_id = :j AND n.field_key = 'receipt_number'
              AND upper(regexp_replace(n.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')) = :n
              AND r.effective_value IS NOT NULL AND r.effective_value <> 'null'::jsonb
            LIMIT 1
        """),
        {"t": tenant_id, "j": journey_id, "n": number},
    ).scalar_one_or_none()
    text_ = " ".join(str(remarks or "").split())
    return (text_[:157] + "...") if len(text_) > 160 else (text_ or None)


_INVOICE_CHASSIS_SQL = """
    SELECT DISTINCT right(upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')), :tail)
    FROM auditcore.journey_document_extracted_fields f
    JOIN auditcore.evidence e
      ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id AND e.di_document_id = f.di_document_id
     AND e.association_status = 'ACTIVE'
    WHERE f.tenant_id = :t AND f.journey_id = :j AND f.field_key IN ('chassis_number', 'vin_number')
      AND e.document_type_key IN ('customer_invoice_dms', 'tax_invoice_tally')
      AND f.effective_value IS NOT NULL AND f.effective_value <> 'null'::jsonb
      AND """ + _NOT_TAKEN_OUT + """
"""
_PAPERS_OF_CHASSIS_SQL = """
    SELECT DISTINCT e.document_type_key
    FROM auditcore.journey_document_extracted_fields f
    JOIN auditcore.evidence e
      ON e.tenant_id = f.tenant_id AND e.journey_id = f.journey_id AND e.di_document_id = f.di_document_id
     AND e.association_status = 'ACTIVE'
    WHERE f.tenant_id = :t AND f.journey_id = :j AND f.field_key IN ('chassis_number', 'vin_number')
      AND e.document_type_key IN ('insurance_cover', 'vehicle_rc', 'rto_challan')
      AND right(upper(regexp_replace(f.effective_value #>> '{}', '[^A-Za-z0-9]', '', 'g')), :tail) = :chassis
      AND """ + _NOT_TAKEN_OUT + """
"""


def other_vehicle_paper(connection: Connection, *, tenant_id: str, journey_id: UUID, other_journey_id: UUID,
                        chassis: str) -> dict[str, Any] | None:
    """A chassis on two bookings that is one vehicle's paper filed on the other vehicle's
    booking: each booking's own vehicle invoice prints one chassis, the two differ, the chassis
    in common is one of them, and the other booking carries it only on its insurance, RC or RTO
    paper. Who owns the vehicle, who holds the paper, the holder's own chassis and the papers;
    None otherwise (a chassis on both invoices, or a booking with no invoice yet, is still "the
    same vehicle on another booking").

    3 Dec 2026, ADI-BO-261203-009 and -010 (one customer, two vehicles, invoices ...T1K94012 and
    ...T5K44202): the RTO receipt of ...T1K94012 was scanned into the other vehicle's file, and
    the finding said "merge the bookings"."""
    tail = chassis[-_CHASSIS_TAIL:]
    own = {j: {str(v) for v in connection.execute(
        text(_INVOICE_CHASSIS_SQL), {"t": tenant_id, "j": j, "tail": _CHASSIS_TAIL}).scalars().all() if v}
        for j in (journey_id, other_journey_id)}
    mine, theirs = own[journey_id], own[other_journey_id]
    if len(mine) != 1 or len(theirs) != 1 or mine == theirs or tail not in (mine | theirs):
        return None
    owner, holder = (journey_id, other_journey_id) if tail in mine else (other_journey_id, journey_id)
    papers = sorted(str(k) for k in connection.execute(
        text(_PAPERS_OF_CHASSIS_SQL), {"t": tenant_id, "j": holder, "tail": _CHASSIS_TAIL, "chassis": tail},
    ).scalars().all())
    if not papers:
        return None
    return {"owner": owner, "holder": holder, "holderChassis": next(iter(own[holder])), "papers": papers}


def _other_vehicle_paper_description(connection: Connection, *, tenant_id: str, number: str,
                                     found: dict[str, Any]) -> str:
    refs = {UUID(str(r["journey_id"])): str(r["journey_reference"]) for r in connection.execute(
        text("SELECT journey_id, journey_reference FROM auditcore.journeys WHERE tenant_id=:t "
             "AND journey_id = ANY(:ids)"), {"t": tenant_id, "ids": [found["owner"], found["holder"]]},
    ).mappings().all()}
    owner, holder = refs.get(found["owner"], "the other booking"), refs.get(found["holder"], "the other booking")
    names = {"rto_challan": "RTO receipt", "insurance_cover": "insurance cover", "vehicle_rc": "RC"}
    papers = " and ".join(names.get(k, k.replace("_", " ")) for k in found["papers"])
    return (f"Chassis ...{number} is the vehicle of {owner} (on its invoice). {holder} has its own vehicle "
            f"(...{found['holderChassis']}, on its invoice) and also holds the {papers} of ...{number}. These are "
            f"two vehicles and two bookings: move that paper to {owner}. Do not merge the bookings.")


def _number_description(connection: Connection, *, tenant_id: str, basis: str, number: str,
                        other_journey_id: UUID, identity: str | None, journey_id: UUID | None = None) -> str:
    other = connection.execute(
        text("SELECT journey_reference FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
        {"t": tenant_id, "j": other_journey_id},
    ).scalar_one_or_none() or "another booking"
    if basis == "OTHER_VEHICLE_PAPER":
        found = (other_vehicle_paper(connection, tenant_id=tenant_id, journey_id=journey_id,
                                     other_journey_id=other_journey_id, chassis=number) if journey_id else None)
        if found:
            return _other_vehicle_paper_description(connection, tenant_id=tenant_id, number=number, found=found)
        return (f"Chassis ...{number} is on a paper of this booking and of {other}, two different vehicles: "
                "move the paper to the booking of that vehicle. Do not merge the bookings.")
    if basis == "SHARED_RECEIPT":
        bare = number.split(" ")[0]
        this_vehicle = (_vehicle_text(connection, tenant_id=tenant_id, journey_id=journey_id)
                        if journey_id else "this vehicle")
        other_vehicle = _vehicle_text(connection, tenant_id=tenant_id, journey_id=other_journey_id)
        remarks = _receipt_remarks(connection, tenant_id=tenant_id, journey_id=journey_id or other_journey_id,
                                   number=bare)
        says = f' The receipt reads: "{remarks}".' if remarks else ""
        return (f"Receipt {number} is on this booking ({this_vehicle}) and on {other} ({other_vehicle}), a "
                f"different vehicle. A receipt is issued once: decide which booking it pays for, or whether "
                f"it pays for both.{says}")
    what = {"VIN": f"Chassis ...{number}", "OTF": f"Booking number {number}", "RECEIPT": f"Receipt {number}"}[basis]
    why = {"VIN": "A vehicle is sold once: confirm which booking holds it.",
           "OTF": "A booking number names one booking: confirm which one it is.",
           "RECEIPT": "One payment must not count on two bookings: confirm which booking it belongs to."}[basis]
    who = (f" The customer is the same ({_BASIS_LABEL[identity]}): merge the bookings."
           if identity else " The customers differ: check with the dealership.")
    return f"{what} is also on {other}. {why}{who}"


# Why a pair no longer counts, by what it was raised on (19 Nov 2026): the
# system remark on the cleared finding says it plainly.
_CLEARED_NOTE_BY_BASIS: dict[str, str] = {
    "RECEIPT": ("Not a duplicate: no receipt with the same number, payer and amount is on the other booking. "
                "A receipt number read alone can be a misread (rule of 20 Nov 2026)."),
    "SHARED_RECEIPT": ("Cleared: no receipt with the same number, payer and amount is on the other booking any "
                       "more (rule of 20 Nov 2026)."),
    "OTF": ("Not a duplicate: no booking number with digits is shared with the other booking. A word such as "
            "ORDER is a form label, not a booking number (rule of 19 Nov 2026)."),
    "SURNAME_AND_PINCODE": ("Not a duplicate: the same surname and pincode does not identify the same customer "
                            "(rule of 19 Nov 2026)."),
}
_CLEARED_NOTE = "No longer matches an earlier booking after correction."


def _cleared_note(connection: Connection, *, tenant_id: str, finding_id: UUID) -> str:
    basis = connection.execute(
        text(
            """
            SELECT safe_payload ->> 'matchBasis' FROM auditcore.audit_finding_events
            WHERE tenant_id = :t AND audit_finding_id = :f AND event_type = 'RAISED'
            ORDER BY occurred_at_utc LIMIT 1
            """
        ),
        {"t": tenant_id, "f": finding_id},
    ).scalar_one_or_none()
    return _CLEARED_NOTE_BY_BASIS.get(str(basis or ""), _CLEARED_NOTE)


def sync_duplicate_booking_detection(
    connection: Connection, *, tenant_id: str, journey_id: UUID, correlation_id: str
) -> dict[str, Any]:
    """Raise DUPLICATE_BOOKING on this journey for every other journey in
    the tenant that looks like the same customer, naming whichever one is
    believed original; resolve it once a pairing no longer matches.
    Idempotent, self-heals, never raises."""
    try:
        signals = _identity_signals(connection, tenant_id=tenant_id, journey_id=journey_id)
        # A journey with nothing identifying left still has to have its own
        # open findings resolved: 2026-10-23, when placeholder values stopped
        # counting as identifiers, the journeys whose only "identifier" was a
        # buyer GSTIN of "No" fell into this branch, and an early return here
        # would have left every wrong pairing open for ever with no way to
        # clear it but by hand. Fall through with no candidates instead.
        withdrawn = _withdrawn(connection, tenant_id=tenant_id, journey_id=journey_id)
        comparing = signals is not None and not withdrawn
        candidates = (
            _candidate_journeys(connection, tenant_id=tenant_id, journey_id=journey_id, signals=signals)
            if comparing else []
        )
        this_journey_created = connection.execute(
            text("SELECT created_at_utc FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
            {"t": tenant_id, "j": journey_id},
        ).scalar_one()

        # The booking's own numbers on another booking pair them too, whatever
        # the customer (closing list item 6, 2026-11-16).
        own_numbers = _booking_numbers(connection, tenant_id=tenant_id, journey_id=journey_id)
        by_number = {} if withdrawn else shared_numbers(
            connection, tenant_id=tenant_id, journey_id=journey_id, own=own_numbers)
        by_id = {c["journey_id"]: c for c in candidates}
        missing = [jid for jid in by_number if jid not in by_id]
        if missing:
            for found in _signals_of_journeys(connection, tenant_id=tenant_id, journey_ids=missing):
                by_id[found["journey_id"]] = found
            for row in connection.execute(
                text("SELECT journey_id, created_at_utc, dealer_id FROM auditcore.journeys "
                     "WHERE tenant_id=:t AND journey_id = ANY(:ids)"),
                {"t": tenant_id, "ids": [jid for jid in missing if jid not in by_id]},
            ).mappings().all():
                by_id[row["journey_id"]] = {"journey_id": row["journey_id"], "created_at_utc": row["created_at_utc"],
                                            "dealer_id": row["dealer_id"]}

        raised = 0
        current_rule_keys: set[str] = set()
        for candidate in by_id.values():
            identity = (_match_basis(signals, candidate)
                        if signals is not None and "pan" in candidate else None)
            number = by_number.get(candidate["journey_id"])
            basis = number[0] if number else identity
            if basis is None:
                continue
            if _withdrawn(connection, tenant_id=tenant_id, journey_id=candidate["journey_id"]):
                continue  # cancelled or closed as a duplicate: never paired
            theirs = _booking_numbers(connection, tenant_id=tenant_id, journey_id=candidate["journey_id"])
            if number is not None and number[0] == "RECEIPT" and two_vehicles(own_numbers, theirs):
                # The same receipt on two vehicles (20 Nov 2026): not a duplicate
                # booking, but a receipt is unique -- the Team Lead decides which
                # booking it pays for, or whether it pays for both.
                basis, number = "SHARED_RECEIPT", ("SHARED_RECEIPT", number[1])
            misfiled = (other_vehicle_paper(connection, tenant_id=tenant_id, journey_id=journey_id,
                                            other_journey_id=candidate["journey_id"], chassis=number[1])
                        if number is not None and number[0] == "VIN" else None)
            if misfiled:
                # One vehicle's paper filed on the other vehicle's booking (3 Dec 2026): two
                # vehicles, each with its own invoice; "merge the bookings" was wrong advice.
                # The system moves the paper itself when the two chassis are clearly two
                # vehicles (uc03_vehicle_paper_move; product owner 3 Dec: not the Team Lead),
                # and this finding then closes on its own; otherwise it stays for the Team Lead.
                from audit_core.uc03_vehicle_paper_move import request_move

                basis, number = "OTHER_VEHICLE_PAPER", ("OTHER_VEHICLE_PAPER", number[1])
                request_move(connection, tenant_id=tenant_id, holder_journey_id=misfiled["holder"])
            if number is None and different_bookings(own_numbers, theirs, by_model=basis in _SAME_CUSTOMER_BASES):
                continue  # the same customer's other booking; any open finding resolves below
            if number is None and basis == "CUSTOMER_MATCHES_RELATIVE" and not relative_booking(own_numbers, theirs):
                continue  # a relative's booking of another model, or one already at delivery

            this_confirm_date = _booking_confirm_date(
                connection, tenant_id=tenant_id, journey_id=journey_id
            )
            other_confirm_date = _booking_confirm_date(
                connection, tenant_id=tenant_id, journey_id=candidate["journey_id"]
            )
            if this_confirm_date and other_confirm_date:
                if this_confirm_date != other_confirm_date:
                    is_original = this_confirm_date < other_confirm_date
                    originality_basis = "EARLIER_PAYMENT_DATE"
                else:
                    # Same receipt date on both sides -- fall through to the
                    # created_at/journey_id tiebreak below, same as neither
                    # having paid at all.
                    is_original = (this_journey_created, str(journey_id)) <= (
                        candidate["created_at_utc"], str(candidate["journey_id"])
                    )
                    originality_basis = "CREATED_AT_TIEBREAK"
            elif this_confirm_date and not other_confirm_date:
                is_original = True
                originality_basis = "ONLY_THIS_SIDE_PAID"
            elif other_confirm_date and not this_confirm_date:
                is_original = False
                originality_basis = "ONLY_OTHER_SIDE_PAID"
            else:
                # Neither side has reached its minimum booking amount yet --
                # created_at_utc alone can tie (two journeys created in the
                # same transaction share Postgres's transaction-start now()),
                # so journey_id as a stable secondary key guarantees exactly
                # one side of the pair is picked, consistently regardless of
                # which journey's own sync triggered this check.
                is_original = (this_journey_created, str(journey_id)) <= (
                    candidate["created_at_utc"], str(candidate["journey_id"])
                )
                originality_basis = "CREATED_AT_TIEBREAK"

            if is_original:
                continue  # the finding belongs on the duplicate, not this journey

            rule_key = f"{_RULE_PREFIX}:{candidate['journey_id']}"
            current_rule_keys.add(rule_key)
            # A pair carries one finding, on the side that does not hold the
            # booking. The other side may still carry the reverse one from
            # before the booking dates changed (2026-10-20: UTK-SU-261020-004
            # and -001 each named the other as the original).
            _resolve_reverse_finding(
                connection, tenant_id=tenant_id, holder_journey_id=candidate["journey_id"],
                duplicate_journey_id=journey_id, correlation_id=correlation_id,
            )
            _void_open_finding_with_stale_basis(
                connection, tenant_id=tenant_id, journey_id=journey_id,
                rule_key=rule_key, basis=basis, correlation_id=correlation_id,
                percent=confidence_percent(basis, signals, candidate),
            )
            _void_cleared_finding(
                connection, tenant_id=tenant_id, journey_id=journey_id,
                rule_key=rule_key, correlation_id=correlation_id,
            )
            _machine_flag(
                connection,
                tenant_id=tenant_id,
                journey_id=journey_id,
                stage_code=_STAGE,
                rule_key=rule_key,
                finding_type=_FINDING_TYPE,
                severity=_SEVERITY_BY_BASIS[basis],
                title=_number_title(basis) if number else "Possible duplicate booking for the same customer",
                description=(
                    _number_description(connection, tenant_id=tenant_id, basis=basis, number=number[1],
                                        other_journey_id=candidate["journey_id"], identity=identity,
                                        journey_id=journey_id)
                    if number else
                    f"This customer appears to match an earlier booking on this "
                    f"tenant ({_BASIS_LABEL[basis]} match). Confirm whether this "
                    "is a genuine repeat customer or a duplicate entry."
                ),
                correlation_id=correlation_id,
                safe_payload={
                    "matchBasis": basis,
                    "believedOriginalJourneyId": str(candidate["journey_id"]),
                    "originalityBasis": originality_basis,
                    "thisBookingConfirmDate": this_confirm_date,
                    "holderBookingConfirmDate": other_confirm_date,
                    "matchConfidencePercent": confidence_percent(basis, signals, candidate),
                    "matchConfidenceLabel": _CONFIDENCE_LABEL_BY_SEVERITY[_SEVERITY_BY_BASIS[basis]],
                    # The evidence, so the pair can be judged without opening
                    # both journeys (2026-10-23).
                    "matchedFields": ([{"field": basis.lower(), "label": _BASIS_LABEL[basis],
                                        "thisValue": number[1], "otherValue": number[1], "exact": True}]
                                      if number else _matched_fields(basis, signals, candidate)),
                    "sameCustomer": None if number is None else identity is not None,
                    "customerBasis": identity if number else None,
                },
            )
            raised += 1

        resolved = 0
        open_findings = connection.execute(
            text(
                """
                SELECT audit_finding_id, rule_key FROM auditcore.audit_findings
                WHERE tenant_id=:tenant_id AND journey_id=:journey_id
                  AND finding_type_code=:finding_type AND finding_status IN ('OPEN','ACKNOWLEDGED')
                """
            ),
            {"tenant_id": tenant_id, "journey_id": journey_id, "finding_type": _FINDING_TYPE},
        ).mappings().all()
        for finding in open_findings:
            if finding["rule_key"] in current_rule_keys:
                continue
            _resolve_finding(
                connection,
                tenant_id=tenant_id,
                journey_id=journey_id,
                stage_code=_STAGE,
                finding_id=finding["audit_finding_id"],
                actor_id=None,
                correlation_id=correlation_id,
                note=_cleared_note(connection, tenant_id=tenant_id, finding_id=finding["audit_finding_id"]),
            )
            resolved += 1

        # "examined" is read only as none / some (uc03_rule_execution_log): some
        # whenever the Project has another identified journey, as before --
        # also when none of them shares anything with this one.
        examined = len(candidates) or int(
            comparing and _another_journey_is_identified(connection, tenant_id=tenant_id, journey_id=journey_id))
        return {"raised": raised, "resolved": resolved, "examined": examined}
    except Exception:
        logger.warning("sync_duplicate_booking_detection failed", exc_info=True)
        return {"error": True}


__all__ = ["sync_duplicate_booking_detection"]
