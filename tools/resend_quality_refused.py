"""One-shot (2026-12-11): the files whose pages Document Intelligence refused as blurred or faded
(DI_QUALITY_IMAGE_BLUR_SCORE / DI_QUALITY_IMAGE_CONTRAST) -- no longer refusals since
verigence-di #151 and #152 -- are sent again from the stored file by FAILED_RESEND runs, sooner
than the 40 files a morning would take (about 700 files: some 18 mornings).

APPLY unset: a dry run -- counts the files FAILED_RESEND would send, by reason. APPLY=1: asks
RUNS FAILED_RESEND runs (each sends at most 40 files and 60 documents, once each, oldest first).
Prints counts and journey references only (no customer data)."""
from __future__ import annotations

import os
import sys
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
    with engine.begin() as connection:
        for n in range(1, runs + 1):
            tag = f"{TENANT}:{LABEL}-{os.environ.get('GITHUB_RUN_ID', 'x')}-{n}-commit"
            job_id = connection.execute(text(
                "INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, requested_by) "
                "SELECT 'FAILED_RESEND', CAST(:tag AS varchar), 'quality-reread' "
                "WHERE NOT EXISTS (SELECT 1 FROM auditcore.p2_worker_jobs WHERE job_kind = 'FAILED_RESEND' "
                "                  AND tag = CAST(:tag AS varchar)) RETURNING job_id"), {"tag": tag}).scalar_one_or_none()
            print(f"RESEND asked FAILED_RESEND run {n}: job {job_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
