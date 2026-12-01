"""0268_grid_without_carry -- a dealer discount grid that stands on its own lines (2026-12-01).

Product owner, 1 Dec 2026, with the December grid and consumer bulletin: "whatever not
provided will continue from previous.. but Dealer discount grid and consumer will be valid
only as per above". Since 2 Nov a model a month's grid does not cover took the line its
last grid gave it (``grid_row_for_model``). A grid version marked here does not: a model it
does not cover has no grid line on its dates, and the walk back stops at it. Every grid
loaded before keeps carrying (the default).
"""
from __future__ import annotations

from alembic import op

revision = "0268_grid_without_carry"
down_revision = "0267_gateway_settlements"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE auditcore.dealer_discount_grid_versions
        ADD COLUMN IF NOT EXISTS carries_previous_lines boolean NOT NULL DEFAULT true
    """)


def downgrade() -> None:
    op.execute("ALTER TABLE auditcore.dealer_discount_grid_versions DROP COLUMN IF EXISTS carries_previous_lines")
