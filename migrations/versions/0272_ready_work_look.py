"""0272_ready_work_look -- one look tells the worker which Projects have work waiting (2026-12-04).

Product owner 4 Dec 2026 (hosting cost, Railway egress). The worker looks for work about once a
second, Project by Project: for each live Project a transaction of its own (BEGIN, the Project's
context, the claim statement, COMMIT). Measured on the live database that day, 08:00-14:11 IST:
121,275 such looks -- with their wrappers 485,000 of the application's 1,432,000 database calls
(34%) -- at four live Projects, of which one had work in the last day (5,136 items; the others 7,
1 and none). Almost every look found nothing. Railway bills what a service sends out, and every
call to the database is sent out whether or not it finds anything; the looks also read 647 GB
of pages.

The queue is closed to a session that is not in the Project (row security), which is why the
worker asked each Project in turn. This function is the one question it needs answered across
Projects, and answers nothing else: which Projects have an item that could be taken now -- due
and waiting, or held by a worker whose lease has run out. It is the claim statement's own
condition without the per-Journey order, so a Project it does not name has nothing to claim;
a Project it names is then asked exactly as before.

SECURITY DEFINER, owned by the migration role, EXECUTE for the application's role only. It
returns Project ids and no row of the queue.
"""
from __future__ import annotations

from alembic import op

revision = "0272_ready_work_look"
down_revision = "0271_copied_page_events_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION auditcore.p2_tenants_with_ready_work()
        RETURNS SETOF text
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, auditcore
        AS $$
            SELECT DISTINCT q.tenant_id::text
            FROM auditcore.p2_work_queue q
            WHERE (q.work_status IN ('PENDING', 'RETRY_WAIT')
                   AND (q.next_attempt_at_utc IS NULL OR q.next_attempt_at_utc <= now()))
               OR (q.work_status IN ('CLAIMED', 'PROCESSING') AND q.lease_expires_at_utc <= now())
        $$
        """
    )
    op.execute("REVOKE ALL ON FUNCTION auditcore.p2_tenants_with_ready_work() FROM PUBLIC")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'audit_core_runtime') THEN
                GRANT EXECUTE ON FUNCTION auditcore.p2_tenants_with_ready_work() TO audit_core_runtime;
            END IF;
        END $$
        """
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS auditcore.p2_tenants_with_ready_work()")
