"""Asks for, or reports, the RELATIVE_NAME_FIX worker job (2026-12-04).

    MODE dry-run   one job row, a dry run (what would change, nothing kept).
    MODE commit    one job row that names the bookings again and settles them.
    MODE status    the job rows and, per booking, which names changed and whether the
                   entered name, KYC name and file identity now agree. Journey references
                   and field names only: no customer's name, no number read off a paper
                   (the repository's logs are public)."""
import json
import os
import sys

import psycopg

TENANT = "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572"  # Mahindra Orissa, the live Project
LABEL = "relative-name-2026-12-04"


def main(mode: str, url: str) -> int:
    with psycopg.connect(url, autocommit=True) as c:
        if mode in ("dry-run", "commit"):
            tag = f"{TENANT}:{LABEL}{'-commit' if mode == 'commit' else ''}"
            row = c.execute(
                "INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by) "
                "SELECT 'RELATIVE_NAME_FIX', %s, '{}'::text[], 'relative-name-fix' "
                "WHERE NOT EXISTS (SELECT 1 FROM auditcore.p2_worker_jobs WHERE job_kind='RELATIVE_NAME_FIX' "
                "AND tag=%s AND status IN ('PENDING','RUNNING')) RETURNING job_id", (tag, tag)).fetchone()
            print(f"Asked for RELATIVE_NAME_FIX {mode}: {row[0] if row else 'already waiting or running'}")
            return 0
        c.execute("SET default_transaction_read_only = on")
        for job_id, tag, status, started, finished, detail in c.execute(
                "SELECT job_id, tag, status, started_at_utc, finished_at_utc, detail FROM auditcore.p2_worker_jobs "
                "WHERE job_kind='RELATIVE_NAME_FIX' ORDER BY requested_at_utc").fetchall():
            print(f"\n===== job {job_id} {tag.split(':')[1]} {status} started={started} finished={finished}")
            try:
                d = json.loads(detail or "{}")
            except ValueError:
                print("detail:", (detail or "")[:300])
                continue
            print({k: v for k, v in d.items() if k != "changes"})
            for ch in d.get("changes", []):
                now = ch.get("now", {})
                norm = {k: " ".join(str(v or "").split()).lower() for k, v in now.items()}
                print(f"{ch['journey']}: changed={sorted(ch.get('changed', {}))} "
                      f"entered=KYC:{norm.get('display_name') == norm.get('legal_name')} "
                      f"fileIdentity=KYC:{norm.get('file_identity') == norm.get('legal_name')}")
        return 0


if __name__ == "__main__":
    target = os.environ.get("DATABASE_URL", "")
    for p in ("postgresql+psycopg://", "postgresql+asyncpg://"):
        target = target.replace(p, "postgresql://", 1)
    sys.exit(main(os.environ.get("MODE", "status"), target) if target else "DATABASE_URL is required")
