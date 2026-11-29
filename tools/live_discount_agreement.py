"""Live check after every DEV deploy: one judgment of every discount line (product owner
2026-11-29: "discounts shown at one place but audit summary it is not").

On the bookings most recently worked on, read only, the Deal is built as the screens build it
and four things are compared for every discount line:

* the Deal's tag ("More than entitled" / "Less than entitled"),
* the Audit Summary's conclusion,
* the Excess discount list as the code gives it now,
* the Excess discount list as it is stored (what the screen shows).

A line on which they part fails the job with examples; nothing is changed and the deploy is
not undone. A stored list behind the code means DISCOUNT_VARIANCE_RECOMPUTE has not been run
since a change to how discounts are judged.

    python tools/live_discount_agreement.py     # DATABASE_URL, LIVE_CHECKS_TENANT
"""
from __future__ import annotations

import os
import sys
import time

from sqlalchemy import create_engine, text

from audit_core import uc03_discount_given as dg
from audit_core.db import set_tenant_context
from audit_core.uc03_discount_variance import discount_variance_rows
from audit_core.uc03_masters_alignment import ENTITLEMENT_UNKNOWN_RESULTS
from audit_core.uc03_p2_audit_summary import EXCEPTION, conclude_benefit
from audit_core.uc03_p2_journey360 import deal

SAMPLE = int(os.environ.get("LIVE_CHECKS_SAMPLE", "40"))
BUDGET_SECONDS = float(os.environ.get("LIVE_CHECKS_SECONDS", "300"))
_TAGS = {"OVER_ENTITLEMENT", "UNDER_ENTITLEMENT"}


_LISTED = {dg.OVER, dg.UNDER, dg.UNKNOWN, dg.IF_NOT_INHOUSE, dg.READING_IN_DOUBT}


def disagreements(view: dict, stored: list | None) -> list[str]:
    """Where the Deal's tag, the Audit Summary, the list as computed and the list as
    stored part on this booking; empty when they are one judgment."""
    out: list[str] = []
    fresh = {r["key"]: r["status"] for r in discount_variance_rows(view)}
    if stored is not None:
        kept = {r.get("key"): r.get("status") for r in stored if isinstance(r, dict)}
        if fresh != kept:
            out.append(f"stored list {sorted(kept.items())} is not what the code gives {sorted(fresh.items())}")
    for row in view.get("discounts") or []:
        verdict = row.get("verdict") or {}
        status = verdict.get("status")
        key = row.get("key")
        tags = _TAGS & set(row.get("flags") or [])
        if tags != ({status} & _TAGS):
            out.append(f"{key}: Deal tag {sorted(tags)} against judgment {status}")
        # A line with no master to compare with is listed only when something was given.
        given = verdict.get("given")
        expected = status if status in _LISTED and not (status == dg.UNKNOWN and float(given or 0) <= 0) else None
        if fresh.get(key) != expected:
            out.append(f"{key}: list says {fresh.get(key)}, judgment {status}")
        concluded = conclude_benefit(row, unknown_results=ENTITLEMENT_UNKNOWN_RESULTS)
        if "verdict" in concluded and concluded["verdict"] != status:
            out.append(f"{key}: Audit Summary judged {concluded['verdict']}, the Deal {status}")
        if concluded.get("conclusion") == EXCEPTION and str(concluded.get("reason") or "").startswith("Given ") \
                and status not in _TAGS:
            out.append(f"{key}: Audit Summary says '{concluded.get('reason')}' against judgment {status}")
    return out


def run(url: str, tenant_id: str) -> int:
    engine = create_engine(url, connect_args={"options": "-c statement_timeout=120000"})
    broken: list[str] = []
    checked = 0
    started = time.monotonic()
    with engine.connect() as connection:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(connection, tenant_id)
        rows = connection.execute(text("""
            SELECT r.journey_id, j.journey_reference, r.discount_variance,
                   r.price_variance_fact_version IS NOT DISTINCT FROM r.fact_version AS current
            FROM auditcore.p2_journey_runtime r
            JOIN auditcore.journeys j ON j.tenant_id = r.tenant_id AND j.journey_id = r.journey_id
            WHERE r.tenant_id = :t AND r.discount_variance IS NOT NULL
              AND jsonb_array_length(r.discount_variance) > 0
            ORDER BY r.updated_at_utc DESC LIMIT :n"""), {"t": tenant_id, "n": SAMPLE}).all()
        for journey_id, reference, stored, current in rows:
            if time.monotonic() - started > BUDGET_SECONDS:
                break
            try:
                with connection.begin_nested():
                    view = deal(connection, tenant_id=tenant_id, journey_id=journey_id)
            except Exception as exc:  # noqa: BLE001 -- a Deal that cannot be built is reported, not fatal
                broken.append(f"{reference}: the Deal could not be built ({type(exc).__name__})")
                continue
            checked += 1
            # A booking whose facts moved since its list was stored is the sweep's to refresh.
            broken.extend(f"{reference}: {d}" for d in disagreements(view, stored if current else None))
    print(f"Checked {checked} booking(s) of {len(rows)}.")
    if not broken:
        print("PASS discount-lines-one-judgment")
        return 0
    shown = "; ".join(broken[:6])
    print(f"::error title=Live data check discount-lines-one-judgment::{len(broken)} line(s) part. The Deal's tag, the "
          f"Audit Summary and the Excess discount list are one judgment of a discount line. e.g. {shown}")
    return 1


if __name__ == "__main__":
    target = os.environ.get("LIVE_CHECKS_DATABASE_URL") or os.environ.get("DATABASE_URL", "")
    tenant = os.environ.get("LIVE_CHECKS_TENANT", "")
    if not target or not tenant:
        sys.exit("LIVE_CHECKS_DATABASE_URL (or DATABASE_URL) and LIVE_CHECKS_TENANT are required")
    for prefix in ("postgresql://", "postgres://"):
        if target.startswith(prefix):
            target = "postgresql+psycopg://" + target[len(prefix):]
    sys.exit(run(target, tenant))
