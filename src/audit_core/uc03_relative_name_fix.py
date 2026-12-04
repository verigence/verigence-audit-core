"""RELATIVE_NAME_FIX (2026-12-04): bookings that carry a relative's name as the customer's.

Live 2026-12-04, UTK-SB-261204-006: the address side of Kanishk's Aadhaar was read as
holder "Sunil Kumar", S/O "Sunil Kumar" -- his father. Read before the PAN, it named
the customer; the entered name, set once from the first name read, kept it after the
PAN and the Aadhaar's front named him KANISHK, and file identity kept it too.

The rules now never take a KYC holder name that is the page's own relative
(uc03_p2_names.is_relatives_name), the entered name follows the verified KYC name when
it is a relative printed on the booking's KYC (uc03_p2_customer.follow_entered_name),
and file identity names the customer by what the papers agree on. Bookings named
before keep the old names until they are settled again: this job finds them (the
three live data checks of 2026-12-04), names them again, and asks for each to be
settled again (STAGE_RECOMPUTE), so file identity and the tasks follow the name.

Worker job ``RELATIVE_NAME_FIX``: tag ``<tenant_id>:<label>``, reports the journey
references, or none for every booking the checks find. A DRY RUN (what would change,
every change rolled back) unless the label ends with "-commit". The result lists each
booking's names before and after.
"""
from __future__ import annotations

from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import Engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_p2_customer import follow_entered_name, sync_customer_name
from audit_core.uc03_p2_file_identity import classify, load_files
from audit_core.uc03_p2_names import RELATIVE_FIELDS

logger = structlog.get_logger(__name__)

JOB = "RELATIVE_NAME_FIX"


class _DryRun(Exception):
    """Rolls back a dry run's naming."""


def _parse(tag: str) -> tuple[str, str, bool]:
    tenant_id, sep, label = (tag or "").partition(":")
    if not sep or not tenant_id.strip() or not label.strip():
        raise ValueError(f"{JOB}: tag must be '<tenant_id>:<label>'")
    return tenant_id.strip(), label.strip(), label.strip().endswith("-commit")


def _norm(column: str) -> str:
    return f"lower(regexp_replace(btrim({column}), '\\s+', ' ', 'g'))"


# A booking whose KYC name, entered name or file-identity customer reads as a relative printed
# on its KYC (tools/live_data_checks.py, the three checks of 2026-12-04). A customer who truly is
# a relative printed on the file (his wife's Aadhaar, W/O him) is named again unchanged.
_CANDIDATES_SQL = f"""
    SELECT DISTINCT j.journey_id, j.journey_reference
    FROM auditcore.journeys j
    JOIN auditcore.customers c ON c.tenant_id = j.tenant_id AND c.customer_id = j.customer_id
    LEFT JOIN auditcore.p2_journey_file_identity fi ON fi.tenant_id = j.tenant_id AND fi.journey_id = j.journey_id
    JOIN auditcore.journey_document_extracted_fields f
      ON f.tenant_id = j.tenant_id AND f.journey_id = j.journey_id AND f.field_key = ANY(:fields)
    WHERE j.tenant_id = :t
      AND btrim(coalesce(f.effective_value #>> '{{}}', '')) <> ''
      AND {_norm("f.effective_value #>> '{}'")} IN (
            {_norm("c.legal_name")}, {_norm("c.display_name")}, {_norm("fi.customer_name")})
"""

_NAMES_SQL = """
    SELECT c.display_name, c.legal_name, c.legal_name_status, fi.customer_name AS file_identity
    FROM auditcore.journeys j
    JOIN auditcore.customers c ON c.tenant_id = j.tenant_id AND c.customer_id = j.customer_id
    LEFT JOIN auditcore.p2_journey_file_identity fi ON fi.tenant_id = j.tenant_id AND fi.journey_id = j.journey_id
    WHERE j.tenant_id = :t AND j.journey_id = :j
"""


def _names(connection, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    row = connection.execute(text(_NAMES_SQL), {"t": tenant_id, "j": journey_id}).mappings().first()
    return dict(row) if row else {}


def run_relative_name_fix(engine: Engine, tag: str, reports: list[str]) -> dict[str, Any]:
    from audit_core.uc03_p2_runtime import enqueue_work

    tenant_id, label, commit = _parse(tag)
    references = [str(r).strip() for r in reports or [] if str(r).strip()]
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        if references:
            rows = connection.execute(
                text("SELECT journey_id, journey_reference FROM auditcore.journeys "
                     "WHERE tenant_id = :t AND journey_reference = ANY(:r)"),
                {"t": tenant_id, "r": references}).mappings().all()
        else:
            rows = connection.execute(text(_CANDIDATES_SQL),
                                      {"t": tenant_id, "fields": list(RELATIVE_FIELDS)}).mappings().all()
    changes: list[dict[str, Any]] = []
    settled = failed = 0
    for row in sorted(rows, key=lambda r: str(r["journey_reference"])):
        journey_id = UUID(str(row["journey_id"]))
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                before = _names(connection, tenant_id, journey_id)
                try:
                    with connection.begin_nested():
                        sync_customer_name(connection, tenant_id=tenant_id, journey_id=journey_id)
                        follow_entered_name(connection, tenant_id=tenant_id, journey_id=journey_id)
                        after = _names(connection, tenant_id, journey_id)
                        files, _ = load_files(connection, tenant_id=tenant_id, journey_id=journey_id)
                        after["file_identity"] = classify(files).customer_name if files else None
                        if not commit:
                            raise _DryRun
                except _DryRun:
                    pass
                moved = {k: [before.get(k), after.get(k)] for k in ("display_name", "legal_name", "file_identity")
                         if before.get(k) != after.get(k)}
                changes.append({"journey": row["journey_reference"], "changed": moved,
                                "now": {k: after.get(k) for k in ("display_name", "legal_name", "file_identity")}})
                if commit:
                    # Settled again the usual way: file identity, the customer-name checks and tasks.
                    enqueue_work(connection, tenant_id=tenant_id, journey_id=journey_id, work_type="STAGE_RECOMPUTE",
                                 work_key=f"booking:{journey_id}", payload={},
                                 correlation_id=f"relative_name_fix:{label}")
                    settled += 1
        except Exception:
            failed += 1
            logger.warning("relative_name_fix_failed", tag=tag, reference=row["journey_reference"], exc_info=True)
    found = {str(r["journey_reference"]) for r in rows}
    result = {"commit": commit, "bookings": len(rows), "changing": sum(1 for c in changes if c["changed"]),
              "settleRequested": settled, "failed": failed,
              "notFound": [r for r in references if r not in found], "changes": changes}
    logger.info("relative_name_fix_finished", tag=tag, bookings=len(rows), changing=result["changing"],
                settle_requested=settled, failed=failed)
    return result


__all__ = ["JOB", "run_relative_name_fix"]
