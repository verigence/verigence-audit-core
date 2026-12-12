"""One-shot (2026-12-12): the Deal Type of every Journey decided again after the VIN reading
fixes (an I / O / Q read as the 1 / 0 it is; the month of manufacture from a short chassis
number, or the month the papers agree on without one full VIN). Live: 19 November deliveries
had no Deal Type, all waiting for a VIN.

Asks a JOURNEY_CLASSIFICATION dry run (nothing written) and prints its counts; with APPLY=1,
then the '-commit' run, after the dry run has finished (the worker refuses a commit without
one). Counts and journey references only."""
from __future__ import annotations

import json
import os
import sys
import time

from sqlalchemy import create_engine, text

TENANT = os.environ.get("RERUN_TENANT", "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572")
LABEL = "deal-type-vin-2026-12-12"


def _ask(engine, tag: str) -> str:
    with engine.begin() as connection:
        return str(connection.execute(text(
            "INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, requested_by) "
            "VALUES ('JOURNEY_CLASSIFICATION', CAST(:tag AS varchar), 'deal-type-vin') RETURNING job_id"),
            {"tag": tag}).scalar_one())


def _wait(engine, job_id: str, minutes: int = 60) -> tuple[str, dict]:
    deadline = time.monotonic() + minutes * 60
    while True:
        with engine.begin() as connection:
            status, detail = connection.execute(text(
                "SELECT status, COALESCE(detail::text, '') FROM auditcore.p2_worker_jobs WHERE job_id = CAST(:j AS uuid)"),
                {"j": job_id}).one()
        if status in ("DONE", "FAILED") or time.monotonic() > deadline:
            try:
                return status, json.loads(detail or "{}")
            except ValueError:
                return status, {"detail": detail[:300]}
        time.sleep(15)


def _show(name: str, status: str, report: dict) -> None:
    counts = (report.get("tenants") or {}).get(TENANT, report)
    deal = {k: v for k, v in sorted(counts.items()) if k.startswith("deal_")} if isinstance(counts, dict) else counts
    other = {k: v for k, v in sorted(counts.items()) if k in ("written", "failed", "vehicle_record_corrected")
             or k.startswith("insurance_moved")} if isinstance(counts, dict) else {}
    print(f"RERUN {name}: {status} deal={deal} {other}")


def main() -> int:
    apply = os.environ.get("APPLY", "").strip() in ("1", "true", "yes")
    engine = create_engine(os.environ["DATABASE_URL"])
    run_id = os.environ.get("GITHUB_RUN_ID", "x")
    status, report = _wait(engine, _ask(engine, f"{TENANT}:{LABEL}-{run_id}"))
    _show("dry run", status, report)
    if status != "DONE" or not apply:
        return 0 if status == "DONE" else 1
    status, report = _wait(engine, _ask(engine, f"{TENANT}:{LABEL}-{run_id}-commit"))
    _show("commit", status, report)
    return 0 if status == "DONE" else 1


if __name__ == "__main__":
    sys.exit(main())
