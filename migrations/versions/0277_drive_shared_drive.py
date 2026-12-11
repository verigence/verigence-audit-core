"""0277_drive_shared_drive -- the Project's Drive intake lives in a JBR Shared Drive (2026-12-10).

Product owner, 10 Dec 2026: move the Drive intake to a JBR Shared Drive. The Project's
account (hr@jbrindia.com) is a Google Workspace account and the PCs' are personal Gmail
accounts; Google does not move a personal account's files to a work account, so a file a PC
put in the Project's My Drive folders stayed in the PC's own 15 GB. A file in a Shared Drive
belongs to the organisation and takes no one's own storage.

``shared_drive_id``: the Shared Drive the Project's tree is in; NULL while it is still in the
account's My Drive. ``moved_to_shared_drive_at_utc``: when the existing tree was moved in.
"""
from __future__ import annotations

from alembic import op

revision = "0277_drive_shared_drive"
down_revision = "0276_vehicle_number_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE auditcore.p2_drive_connections "
        "ADD COLUMN IF NOT EXISTS shared_drive_id varchar(128), "
        "ADD COLUMN IF NOT EXISTS moved_to_shared_drive_at_utc timestamptz"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE auditcore.p2_drive_connections "
        "DROP COLUMN IF EXISTS moved_to_shared_drive_at_utc, DROP COLUMN IF EXISTS shared_drive_id"
    )
