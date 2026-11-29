"""0266_sku_dms_basis -- a SKU set from the dealership's DMS dump (2026-11-29).

Product owner, 29 Nov 2026: "use DMS dump for model discovery". 616 of the live Project's
2,838 bookings carried no SKU: the booking form's words did not name one (dealer shorthand,
a model box misread, several SKUs fitting) and no document did. The DMS booking / delivery
dump row matched to the booking names the vehicle in the dealership's own typed words; where
those name exactly one SKU of the price list, at the price the booking form quotes, it is now
set as ``AUTO_DMS_MATCHED`` (uc03_model_resolution, ladder step 5) -- tentative like every
automatic SKU, replaced by a booking form or a vehicle invoice that names one.

Only the list of values ``journey_products.match_basis`` may hold changes.
"""
from __future__ import annotations

from alembic import op

revision = "0266_sku_dms_basis"
down_revision = "0265_bulk_upload_discarded"
branch_labels = None
depends_on = None

_BEFORE = ("AUTO_MATCHED", "AUTO_PRICE_MISMATCH", "AUTO_INVOICE_MATCHED", "AUTO_LEGACY", "AUTO_UNCONFIRMED",
           "PC_CONFIRMED", "TL_APPROVED")
_NOW = (*_BEFORE, "AUTO_DMS_MATCHED")


def _check(values: tuple[str, ...]) -> None:
    listed = ", ".join(f"'{v}'" for v in values)
    op.execute("ALTER TABLE auditcore.journey_products DROP CONSTRAINT IF EXISTS ck_journey_products_match_basis")
    op.execute("ALTER TABLE auditcore.journey_products ADD CONSTRAINT ck_journey_products_match_basis "
               f"CHECK (match_basis IS NULL OR match_basis IN ({listed}))")


def upgrade() -> None:
    _check(_NOW)


def downgrade() -> None:
    # A SKU the DMS set stays on the Journey, as one the documents do not name.
    op.execute("UPDATE auditcore.journey_products SET match_basis = 'AUTO_UNCONFIRMED' "
               "WHERE match_basis = 'AUTO_DMS_MATCHED'")
    _check(_BEFORE)
