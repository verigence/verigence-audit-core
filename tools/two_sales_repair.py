"""Two sales read on one booking (2026-12-02): what the file identity rule decides for the
bookings named, and -- when asked -- the request to act on it.

The bulk drop of 2 Dec read one customer's delivery files, one per vehicle, on one journey
(ADI-BO-261202-015, -049, -051). The recompute now tells such sales apart
(uc03_p2_file_identity.other_bookings), takes the later sale's file out and sends it to a
booking of its own. This tool:

    report   read only. For each booking: every file's recorded decision and the decision the
             code now makes, whether it is taken out, the move planned for it and where it
             went, and how far the booking it went to has been read.
    request-dry-run
             the same report, then one FILE_IDENTITY_SCAN job for those bookings as a dry run.
             The job refuses to act for a Project unless a dry run of it finished in the last
             24 hours, so this comes first and its result is checked.
    request  the same report, then one FILE_IDENTITY_SCAN "-commit" job for those bookings (the
             existing job: it records the decisions and asks for the recompute, which applies
             them where enforcement is on and plans the moves). Never asked twice while one
             waits or runs.

Two more bookings had the pages of several sales *carried* into them by the drop's join
(ADI-RD-261103-005, ADI-RD-261026-018). Those are undone by the BULK_JOIN_UNDO job
(uc03_bulk_join_undo):

    undo-dry-run   asks for the job without "-commit": it reports what it would do (on the job
                   row and in the worker's log) and changes nothing.
    undo           asks for the job with "-commit".

The log carries journey references, file positions, page counts, decisions and reason codes
only: never a customer's name, a file's name, a PAN or a number read off a paper.

    DATABASE_URL, REPAIR_TENANT_ID, REPAIR_REFERENCES (comma separated),
    REPAIR_UNDO (comma separated <BOOKING_REF><<READ_REF>)
    python tools/two_sales_repair.py report|request-dry-run|request|undo-dry-run|undo
"""
from __future__ import annotations

import os
import sys

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_p2_file_identity import classify, enforce_enabled, load_files

_LABEL = "two-sales-2026-12-02"


def _report(connection, tenant_id: str, reference: str) -> bool:
    """One booking; True when the code would move a file that is not out yet."""
    journey_id = connection.execute(
        text("SELECT journey_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_reference=:r"),
        {"t": tenant_id, "r": reference},
    ).scalar_one_or_none()
    if journey_id is None:
        print(f"{reference}: no such booking")
        return False
    files, recorded = load_files(connection, tenant_id=tenant_id, journey_id=journey_id)
    decision = classify(files)
    enforced = enforce_enabled(connection, tenant_id=tenant_id, journey_id=journey_id)
    moves = {str(r["source_batch_id"]): r for r in connection.execute(
        text("SELECT m.source_batch_id, m.status, m.planned_by, j.journey_reference AS went_to, m.new_batch_id, "
             "       nb.batch_status, nb.page_count, "
             "       (SELECT count(*) FROM auditcore.p2_document_queue q WHERE q.tenant_id=m.tenant_id "
             "          AND q.batch_id=m.new_batch_id AND q.queue_status IN ('READY','SUPPORTING')) AS read_pages "
             "FROM auditcore.p2_file_moves m "
             "LEFT JOIN auditcore.journeys j ON j.tenant_id=m.tenant_id AND j.journey_id=m.target_journey_id "
             "LEFT JOIN auditcore.p2_upload_batches nb ON nb.tenant_id=m.tenant_id AND nb.batch_id=m.new_batch_id "
             "WHERE m.tenant_id=:t AND m.source_journey_id=:j"),
        {"t": tenant_id, "j": journey_id}).mappings().all()}
    active = connection.execute(
        text("SELECT count(*) FROM auditcore.evidence WHERE tenant_id=:t AND journey_id=:j "
             "AND association_status='ACTIVE'"), {"t": tenant_id, "j": journey_id}).scalar_one()
    print(f"{reference}: {len(files)} file(s), {active} document(s) on file, enforcement {'on' if enforced else 'OFF'}")
    waiting = False
    for position, file in enumerate(sorted(files, key=lambda f: (f.uploaded_at, f.batch_id)), start=1):
        now = decision.files[file.batch_id]
        was = recorded.get(file.batch_id) or {}
        out = was.get("identity_enforced_at_utc") is not None
        move = moves.get(file.batch_id)
        line = (f"  file {position}: {file.pages} page(s); recorded {was.get('identity_status')}/"
                f"{was.get('identity_reason_code')}; now {now.status}/{now.reason_code}; "
                f"{'taken out' if out else 'in the booking'}")
        if move:
            line += (f"; move {move['status']} ({move['planned_by']})"
                     + (f" -> {move['went_to']}, file {move['batch_status']}, "
                        f"{move['read_pages']}/{move['page_count']} page(s) read" if move["went_to"] else ""))
        print(line)
        waiting = waiting or (now.status == "FOREIGN" and now.reason_code == "OTHER_BOOKING"
                              and not (move and move["status"] == "DONE"))
    return waiting


def _ask_undo(connection, tenant_id: str, *, commit: bool) -> None:
    entries = [e.strip() for e in os.environ.get("REPAIR_UNDO", "").split(",") if e.strip()]
    if not entries:
        print("REPAIR_UNDO names no booking: nothing asked for.")
        return
    tag = f"{tenant_id}:{_LABEL}-undo{'-commit' if commit else ''}"
    job_id = connection.execute(
        text("INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by) "
             "SELECT 'BULK_JOIN_UNDO', CAST(:tag AS varchar), CAST(:entries AS text[]), 'two-sales-repair' "
             "WHERE NOT EXISTS (SELECT 1 FROM auditcore.p2_worker_jobs WHERE job_kind='BULK_JOIN_UNDO' "
             "                  AND tag = CAST(:tag AS varchar) AND status IN ('PENDING', 'RUNNING')) "
             "RETURNING job_id"),
        {"tag": tag, "entries": entries},
    ).scalar_one_or_none()
    print(f"Asked for: BULK_JOIN_UNDO job {job_id} ({'commit' if commit else 'dry run'}) for {', '.join(entries)}"
          if job_id else "That job already waits or runs; not asked again.")


def main(mode: str) -> int:
    tenant_id = os.environ["REPAIR_TENANT_ID"].strip()
    references = [r.strip() for r in os.environ["REPAIR_REFERENCES"].split(",") if r.strip()]
    engine = create_engine(os.environ["DATABASE_URL"])
    if mode in ("undo-dry-run", "undo"):
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            _ask_undo(connection, tenant_id, commit=mode == "undo")
        return 0
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        waiting = [reference for reference in references if _report(connection, tenant_id, reference)]
        print(f"{len(waiting)} of {len(references)} booking(s) hold a file to move: {', '.join(waiting) or '-'}")
        if mode not in ("request", "request-dry-run"):
            return 0
        if not waiting:
            print("Nothing to ask for.")
            return 0
        tag = f"{tenant_id}:{_LABEL}{'-commit' if mode == 'request' else ''}"
        job_id = connection.execute(
            text("INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by) "
                 "SELECT 'FILE_IDENTITY_SCAN', CAST(:tag AS varchar), CAST(:refs AS text[]), 'two-sales-repair' "
                 "WHERE NOT EXISTS (SELECT 1 FROM auditcore.p2_worker_jobs WHERE job_kind='FILE_IDENTITY_SCAN' "
                 "                  AND tag = CAST(:tag AS varchar) AND status IN ('PENDING', 'RUNNING')) "
                 "RETURNING job_id"),
            {"tag": tag, "refs": waiting},
        ).scalar_one_or_none()
        print(f"Asked for: FILE_IDENTITY_SCAN job {job_id} ({'commit' if mode == 'request' else 'dry run'}) "
              f"for {', '.join(waiting)}" if job_id
              else "A scan for these bookings already waits or runs; not asked again.")
    return 0


if __name__ == "__main__":
    # Several modes in one run, comma separated ("request,undo-dry-run"): each in turn.
    for _mode in (sys.argv[1] if len(sys.argv) > 1 else "report").split(","):
        print(f"== {_mode.strip()}")
        main(_mode.strip())
    sys.exit(0)
