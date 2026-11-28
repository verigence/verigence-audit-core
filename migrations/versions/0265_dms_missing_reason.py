"""Why a DMS row is not in Verigence (2026-11-28).

Product owner 28 Nov: bookings uploaded in Verigence showed "not uploaded" in the DMS report
("i am afraid we are doing things badly wrong"). Of 444 such booking rows on the latest dumps,
about 30 were on a Journey filed under another dealership, about 30 were the customer's second
DMS booking beside the one Journey, 7 were behind duplicate Journeys. Each MISSING row now says
why (uc03_p2_dms_missing_reasons):

- missing_reason       OTHER_DEALERSHIP, SECOND_BOOKING, DUPLICATE_JOURNEYS, SAME_NAME_OTHER_DATE,
                       MOBILE_OTHER_NAME, SAME_NAME_MATCHED, NOT_UPLOADED
- missing_detail       the dealership / outlet / dates in words
- related_journey_id   the Journey it points at, if any
"""
from __future__ import annotations

from alembic import op

revision = "0265_dms_missing_reason"
down_revision = "0264_drive_file_owner"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE auditcore.p2_dms_dump_rows ADD COLUMN IF NOT EXISTS missing_reason varchar(30)")
    op.execute("ALTER TABLE auditcore.p2_dms_dump_rows ADD COLUMN IF NOT EXISTS missing_detail varchar(300)")
    op.execute("ALTER TABLE auditcore.p2_dms_dump_rows ADD COLUMN IF NOT EXISTS related_journey_id uuid")


def downgrade() -> None:
    for column in ("related_journey_id", "missing_detail", "missing_reason"):
        op.execute(f"ALTER TABLE auditcore.p2_dms_dump_rows DROP COLUMN IF EXISTS {column}")
