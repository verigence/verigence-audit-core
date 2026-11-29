"""Start one P2 worker job on the live database and wait for its result (docs/runtime/WORKER_JOBS.md).

JOB_KIND and JOB_TAG name it; JOB_REPORTS is a comma-separated list (optional). The job itself
runs on the deployed worker, by the deployed code: this only adds the row and reads it back.
"""
from __future__ import annotations

import json
import os
import time

from sqlalchemy import create_engine, text

engine = create_engine(os.environ["DATABASE_URL"])
kind, tag = os.environ["JOB_KIND"], os.environ["JOB_TAG"]
reports = [r.strip() for r in os.environ.get("JOB_REPORTS", "").split(",") if r.strip()]

with engine.begin() as c:
    existing = c.execute(text("SELECT job_id, status FROM auditcore.p2_worker_jobs WHERE job_kind = :k AND tag = :t "
                              "ORDER BY requested_at_utc DESC LIMIT 1"), {"k": kind, "t": tag}).first()
    if existing is not None:
        job_id = existing[0]
        print(f"job {kind} {tag} already requested ({existing[1]}): reading it")
    else:
        job_id = c.execute(text("INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by) "
                                "VALUES (:k, :t, :r, 'github-actions:run_worker_job') RETURNING job_id"),
                           {"k": kind, "t": tag, "r": reports}).scalar_one()
        print(f"job {kind} {tag} requested: {job_id}")

deadline = time.time() + int(os.environ.get("JOB_WAIT_SECONDS", "2400"))
row = None
while time.time() < deadline:
    with engine.connect() as c:
        row = c.execute(text("SELECT status, started_at_utc, finished_at_utc, detail FROM auditcore.p2_worker_jobs "
                             "WHERE job_id = :id"), {"id": job_id}).mappings().one()
    if row["status"] in ("DONE", "FAILED"):
        break
    time.sleep(20)
print("status:", row["status"], "started:", row["started_at_utc"], "finished:", row["finished_at_utc"])
detail = row["detail"] or ""
try:
    parsed = json.loads(detail)
    items = parsed.pop("items", [])
    print("result:", json.dumps(parsed, default=str))
    for item in items:
        print("  item:", json.dumps(item, default=str, ensure_ascii=False))
except (TypeError, ValueError):
    print("detail:", detail[:60000])
if row["status"] != "DONE":
    raise SystemExit(1)
