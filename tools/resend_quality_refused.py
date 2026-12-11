"""One-shot (2026-12-11): the files whose pages Document Intelligence refused as blurred or faded
(DI_QUALITY_IMAGE_BLUR_SCORE / DI_QUALITY_IMAGE_CONTRAST) -- no longer refusals since
verigence-di #151 and #152 -- are sent again from the stored file by FAILED_RESEND runs, sooner
than the 40 files a morning would take (about 700 files: some 18 mornings).

APPLY unset: a dry run -- counts the files FAILED_RESEND would send, by reason. APPLY=1: asks
RUNS FAILED_RESEND runs (each sends at most 40 files and 60 documents, once each, oldest first).
Prints counts and journey references only (no customer data)."""
from __future__ import annotations

import json
import os
import sys
import time
from collections import Counter

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_p2_our_side_reupload import candidates, why_not

TENANT = os.environ.get("RESEND_TENANT", "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572")
LABEL = "quality-reread-2026-12-11"


def main() -> int:
    apply = os.environ.get("APPLY", "").strip() in ("1", "true", "yes")
    runs = max(1, min(int(os.environ.get("RUNS", "1") or 1), 10))
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.begin() as connection:
        set_tenant_context(connection, TENANT)
        rows = candidates(connection, TENANT)
        sendable = [r for r in rows if why_not(connection, TENANT, r) is None]
        quality = connection.execute(text(
            "SELECT last_error, count(*) FROM auditcore.p2_document_queue WHERE tenant_id = :t "
            "AND last_error IN ('DI_QUALITY_IMAGE_BLUR_SCORE', 'DI_QUALITY_IMAGE_CONTRAST') "
            "AND queue_status IN ('FAILED', 'CANCELLED') GROUP BY 1"), {"t": TENANT}).all()
    print(f"RESEND files={len(rows)} sendable={len(sendable)} "
          f"quality_pages={ {k: int(v) for k, v in quality} }")
    for reason, n in Counter(str(r.get("failure_reason") or "-")[:60] for r in sendable).most_common(12):
        print(f"RESEND   {n:4d}  {reason}")
    if not apply:
        print("RESEND dry run: nothing asked.")
        return 0
    # The worker sends a '-commit' run only after a dry run of FAILED_RESEND has finished
    # (uc03_p2_worker.dry_run_missing); and runs asked together are taken by several workers at
    # once and pick the same oldest files. So: the dry run first, then one run after another.
    run_id = os.environ.get("GITHUB_RUN_ID", "x")
    for n in range(runs + 1):
        label = f"{LABEL}-{run_id}-{n}" + ("" if n == 0 else "-commit")
        job_id = _ask(engine, f"{TENANT}:{label}")
        status, detail = _wait(engine, job_id)
        try:
            parsed = json.loads(detail or "{}")
            files, documents = parsed.get("files") or {}, parsed.get("documents") or {}
            summary = {k: files.get(k) for k in ("files", "would_send", "sent", "skipped", "not_in_storage",
                                                 "left_for_next_run", "failed")}
            summary["documents_sent"] = documents.get("sent")
        except ValueError:
            files, summary = {}, {"detail": detail[:300]}
        print(f"RESEND {'dry run' if n == 0 else f'run {n}'}: job {job_id} {status} {summary}")
        if status != "DONE":
            return 1
        if n and not files.get("left_for_next_run"):
            break  # nothing left over: every file that can be sent was sent
    return 0


def _ask(engine, tag: str) -> str:
    with engine.begin() as connection:
        return str(connection.execute(text(
            "INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, requested_by) "
            "VALUES ('FAILED_RESEND', CAST(:tag AS varchar), 'quality-reread') RETURNING job_id"),
            {"tag": tag}).scalar_one())


def _wait(engine, job_id: str, minutes: int = 25) -> tuple[str, str]:
    deadline = time.monotonic() + minutes * 60
    while True:
        with engine.begin() as connection:
            status, detail = connection.execute(text(
                "SELECT status, COALESCE(detail::text, '') FROM auditcore.p2_worker_jobs "
                "WHERE job_id = CAST(:j AS uuid)"), {"j": job_id}).one()
        if status in ("DONE", "FAILED") or time.monotonic() > deadline:
            return status, detail
        time.sleep(10)

if __name__ == "__main__":
    sys.exit(main())
