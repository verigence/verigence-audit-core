"""0265_bulk_upload_discarded -- a bulk upload the PC left open can be discarded (2026-11-28).

Product owner, 28 Nov 2026: bodhisundar2003 (Aditya Motors - Cuttack) picked 16 files on a weak
connection; none reached storage, the page was reopened, and the bulk upload stayed "Not
submitted" with 16 files "Waiting" and no way to go on or to drop it. "these are very normal
scenarios ... pls fix it and make it stable".

The bulk upload on the server is now what the screen works from: an open one is continued
(the files it still misses picked again), submitted with what it holds, or DISCARDED by its PC.
A discarded bulk upload is not listed and raises no notification; its files' storage names are
freed (uc03_p2_bulk_upload.discard_bulk_upload) so the same files can be uploaded again under
their own names.
"""
from __future__ import annotations

from alembic import op

revision = "0265_bulk_upload_discarded"
down_revision = "0264_drive_file_owner"
branch_labels = None
depends_on = None

_STATUSES = ("OPEN", "SUBMITTED", "PROCESSING", "DONE", "FAILED")


def _check(statuses: tuple[str, ...]) -> None:
    listed = ", ".join(f"'{s}'" for s in statuses)
    op.execute("ALTER TABLE auditcore.p2_bulk_uploads DROP CONSTRAINT IF EXISTS p2_bulk_uploads_status_check")
    op.execute(f"ALTER TABLE auditcore.p2_bulk_uploads ADD CONSTRAINT p2_bulk_uploads_status_check "
               f"CHECK (status IN ({listed}))")


def upgrade() -> None:
    _check((*_STATUSES, "DISCARDED"))


def downgrade() -> None:
    op.execute("UPDATE auditcore.p2_bulk_uploads SET status='FAILED' WHERE status='DISCARDED'")
    _check(_STATUSES)
