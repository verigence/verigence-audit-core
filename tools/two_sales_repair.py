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

The same-file check raised "Same file being uploaded ... the OTF differs ... the Team Lead
decides" between a customer's two bookings (3 Dec 2026: UTK-SB-261203-001, -002, -003). The
check no longer does (uc03_p2_same_file.two_bookings) and takes such an alert down the next
time it looks at either booking:

    alerts-dry-run  asks for the existing SAME_SALE_SETTLE job, as a dry run, on the bookings
                    of the alerts of that kind still showing (or REPAIR_ALERT_REFERENCES): the
                    job row says which alerts would come down and whether anything else moves.
    alerts          the same with "-commit".

A finding raised as "the same vehicle is on another booking ... merge the bookings" between
two vehicles, one vehicle's paper being filed on the other's booking (3 Dec 2026:
ADI-BO-261203-009 and -010), is replaced when the bookings' checks run again
(uc03_duplicate_booking_detection.other_vehicle_paper):

    rerun-dry-run   asks for the existing RULES_RERUN job, as a dry run, on REPAIR_RERUN_REFERENCES.
    rerun           the same with "-commit": the bookings' own checks run again, the usual way.

A paper of one vehicle scanned into another vehicle's file is moved to its own vehicle's
booking by the system (uc03_vehicle_paper_move, VEHICLE_PAPER_MOVE):

    papers-dry-run  asks for that job as a dry run on REPAIR_PAPER_REFERENCES, or, when that is
                    empty, on every booking whose files show more than one vehicle: the job row
                    lists what it would move and what it leaves to the Team Lead, and why.
    papers          the same with "-commit", on REPAIR_PAPER_REFERENCES only (never the whole
                    Project from here).

The log carries journey references, file positions, page counts, decisions and reason codes
only: never a customer's name, a file's name, a PAN or a number read off a paper.

    DATABASE_URL, REPAIR_TENANT_ID, REPAIR_REFERENCES (comma separated),
    REPAIR_UNDO (comma separated <BOOKING_REF><<READ_REF>)
    python tools/two_sales_repair.py report|request-dry-run|request|undo-dry-run|undo|alerts-dry-run|alerts|rerun-dry-run|rerun|papers-dry-run|papers|reupload-dry-run|reupload|drop-reread-dry-run|drop-reread|restore-dry-run|restore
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


def _ask_alerts(connection, tenant_id: str, *, commit: bool) -> None:
    references = [r.strip() for r in os.environ.get("REPAIR_ALERT_REFERENCES", "").split(",") if r.strip()]
    if not references:
        references = sorted({ref for row in connection.execute(
            text("SELECT a.subject_journey_reference, r.journey_reference FROM auditcore.p2_tenant_alerts a "
                 "LEFT JOIN auditcore.journeys r ON r.tenant_id=a.tenant_id AND r.journey_id=a.related_journey_id "
                 "WHERE a.tenant_id=:t AND a.alert_kind='SAME_FILE_UPLOADED' AND a.alert_status='PUBLISHED' "
                 "AND a.outcome='KEPT_NO_BOOKING_REFERENCE' AND a.expires_at_utc > now() "
                 "AND a.payload->>'keptReason' LIKE 'the OTF differs%'"), {"t": tenant_id}).all()
            for ref in row if ref})
    if not references:
        print("No alert of that kind is showing: nothing asked for.")
        return
    tag = f"{tenant_id}:two-bookings-2026-12-03{'-commit' if commit else ''}"
    job_id = connection.execute(
        text("INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by) "
             "SELECT 'SAME_SALE_SETTLE', CAST(:tag AS varchar), CAST(:refs AS text[]), 'two-sales-repair' "
             "WHERE NOT EXISTS (SELECT 1 FROM auditcore.p2_worker_jobs WHERE job_kind='SAME_SALE_SETTLE' "
             "                  AND tag = CAST(:tag AS varchar) AND status IN ('PENDING', 'RUNNING')) "
             "RETURNING job_id"),
        {"tag": tag, "refs": references},
    ).scalar_one_or_none()
    print(f"Asked for: SAME_SALE_SETTLE job {job_id} ({'commit' if commit else 'dry run'}) on "
          f"{len(references)} booking(s): {', '.join(references)}"
          if job_id else "That job already waits or runs; not asked again.")


def _ask_rerun(connection, tenant_id: str, *, commit: bool) -> None:
    references = [r.strip() for r in os.environ.get("REPAIR_RERUN_REFERENCES", "").split(",") if r.strip()]
    if not references:
        print("REPAIR_RERUN_REFERENCES names no booking: nothing asked for.")
        return
    tag = f"{tenant_id}:vehicle-paper-2026-12-03{'-commit' if commit else ''}"
    job_id = connection.execute(
        text("INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by) "
             "SELECT 'RULES_RERUN', CAST(:tag AS varchar), CAST(:refs AS text[]), 'two-sales-repair' "
             "WHERE NOT EXISTS (SELECT 1 FROM auditcore.p2_worker_jobs WHERE job_kind='RULES_RERUN' "
             "                  AND tag = CAST(:tag AS varchar) AND status IN ('PENDING', 'RUNNING')) "
             "RETURNING job_id"),
        {"tag": tag, "refs": references},
    ).scalar_one_or_none()
    print(f"Asked for: RULES_RERUN job {job_id} ({'commit' if commit else 'dry run'}) on {', '.join(references)}"
          if job_id else "That job already waits or runs; not asked again.")


def _ask_papers(connection, tenant_id: str, *, commit: bool) -> None:
    references = [r.strip() for r in os.environ.get("REPAIR_PAPER_REFERENCES", "").split(",") if r.strip()]
    if commit and not references:
        print("REPAIR_PAPER_REFERENCES names no booking: nothing moved from here.")
        return
    tag = f"{tenant_id}:vehicle-papers-2026-12-03{'-commit' if commit else ''}"
    job_id = connection.execute(
        text("INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by) "
             "SELECT 'VEHICLE_PAPER_MOVE', CAST(:tag AS varchar), CAST(:refs AS text[]), 'two-sales-repair' "
             "WHERE NOT EXISTS (SELECT 1 FROM auditcore.p2_worker_jobs WHERE job_kind='VEHICLE_PAPER_MOVE' "
             "                  AND tag = CAST(:tag AS varchar) AND status IN ('PENDING', 'RUNNING')) "
             "RETURNING job_id"),
        {"tag": tag, "refs": references},
    ).scalar_one_or_none()
    scope = ", ".join(references) if references else "every booking whose files show more than one vehicle"
    print(f"Asked for: VEHICLE_PAPER_MOVE job {job_id} ({'commit' if commit else 'dry run'}) on {scope}"
          if job_id else "That job already waits or runs; not asked again.")


def _ask_reupload(connection, tenant_id: str, *, commit: bool) -> None:
    """The bookings the system deleted as duplicates by mistake (REPAIR_DELETED_REFERENCES, the
    deleted journey references): the DELETED_BY_MISTAKE job asks the PC who uploaded each for
    its file again (uc03_deleted_by_mistake)."""
    references = [r.strip() for r in os.environ.get("REPAIR_DELETED_REFERENCES", "").split(",") if r.strip()]
    if not references:
        print("REPAIR_DELETED_REFERENCES names no deleted booking: nothing asked for.")
        return
    _ask_job(connection, tenant_id, "DELETED_BY_MISTAKE", "deleted-by-mistake-2026-12-05", references, commit)


def _ask_job(connection, tenant_id: str, kind: str, label: str, references: list[str], commit: bool) -> None:
    tag = f"{tenant_id}:{label}{'-commit' if commit else ''}"
    job_id = connection.execute(
        text("INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by) "
             "SELECT CAST(:kind AS varchar), CAST(:tag AS varchar), CAST(:refs AS text[]), 'two-sales-repair' "
             "WHERE NOT EXISTS (SELECT 1 FROM auditcore.p2_worker_jobs WHERE job_kind = CAST(:kind AS varchar) "
             "                  AND tag = CAST(:tag AS varchar) AND status IN ('PENDING', 'RUNNING')) "
             "RETURNING job_id"),
        {"kind": kind, "tag": tag, "refs": references},
    ).scalar_one_or_none()
    print(f"Asked for: {kind} job {job_id} ({'commit' if commit else 'dry run'}) for {', '.join(references)}"
          if job_id else "That job already waits or runs; not asked again.")


def _ask_restore(connection, tenant_id: str, *, commit: bool) -> None:
    """The bookings the system deleted that are to be opened again from the copies of their
    files (REPAIR_DELETED_REFERENCES): the DELETION_UNDO job (uc03_deletion_undo)."""
    references = [r.strip() for r in os.environ.get("REPAIR_DELETED_REFERENCES", "").split(",") if r.strip()]
    if not references:
        print("REPAIR_DELETED_REFERENCES names no deleted booking: nothing asked for.")
        return
    _ask_job(connection, tenant_id, "DELETION_UNDO", "deletion-undo-2026-12-05", references, commit)


def _ask_drop_reread(connection, tenant_id: str, *, commit: bool) -> None:
    """The deleted bookings whose drop files are to be read again (REPAIR_REREAD_REFERENCES):
    the DROP_REREAD job (uc03_drop_reread)."""
    references = [r.strip() for r in os.environ.get("REPAIR_REREAD_REFERENCES", "").split(",") if r.strip()]
    if not references:
        print("REPAIR_REREAD_REFERENCES names no deleted booking: nothing asked for.")
        return
    tag = f"{tenant_id}:drop-reread-2026-12-05{'-commit' if commit else ''}"
    job_id = connection.execute(
        text("INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by) "
             "SELECT 'DROP_REREAD', CAST(:tag AS varchar), CAST(:refs AS text[]), 'two-sales-repair' "
             "WHERE NOT EXISTS (SELECT 1 FROM auditcore.p2_worker_jobs WHERE job_kind='DROP_REREAD' "
             "                  AND tag = CAST(:tag AS varchar) AND status IN ('PENDING', 'RUNNING')) "
             "RETURNING job_id"),
        {"tag": tag, "refs": references},
    ).scalar_one_or_none()
    print(f"Asked for: DROP_REREAD job {job_id} ({'commit' if commit else 'dry run'}) for {', '.join(references)}"
          if job_id else "That job already waits or runs; not asked again.")


def main(mode: str) -> int:
    tenant_id = os.environ["REPAIR_TENANT_ID"].strip()
    references = [r.strip() for r in os.environ["REPAIR_REFERENCES"].split(",") if r.strip()]
    engine = create_engine(os.environ["DATABASE_URL"])
    if mode in ("restore-dry-run", "restore"):
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            _ask_restore(connection, tenant_id, commit=mode == "restore")
        return 0
    if mode in ("drop-reread-dry-run", "drop-reread"):
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            _ask_drop_reread(connection, tenant_id, commit=mode == "drop-reread")
        return 0
    if mode in ("reupload-dry-run", "reupload"):
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            _ask_reupload(connection, tenant_id, commit=mode == "reupload")
        return 0
    if mode in ("papers-dry-run", "papers"):
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            _ask_papers(connection, tenant_id, commit=mode == "papers")
        return 0
    if mode in ("rerun-dry-run", "rerun"):
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            _ask_rerun(connection, tenant_id, commit=mode == "rerun")
        return 0
    if mode in ("alerts-dry-run", "alerts"):
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            _ask_alerts(connection, tenant_id, commit=mode == "alerts")
        return 0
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
