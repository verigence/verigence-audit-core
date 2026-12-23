"""0278_xuv_9s_9e_model_aliases -- "XUV 9S" and "XUV 9E" on a customer's papers are the XEV 9S / XEV 9E.

Product owner 2026-12-23, of deliveries whose SKU was another model than the vehicle delivered:
"check why SKU made such wrong values and fix for which you have more than 1 proof".
SHI-SW-261116-004: the vehicle invoice reads "XUV 9S THREE ABOVE B79 7STR NCH XJ" at
Rs 29,95,000 -- the master price of the XEV 9S Three Above B79 7-seater, which the DMS delivery
row and the insurance cover both name -- but "XUV 9S" named no model, so the invoice set nothing
and the XUV 7XO read off the account statement stayed. Another file's insurance cover reads
"XUV 9E-CINELUXE". Mahindra sells no "XUV 9S" or "XUV 9E": the spelling can only mean the XEV.

Customer documents only (``applies_to = 'DOCUMENTS'``, as 0252): the OEM's own lists never
print it.
"""
from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0278_xuv_9s_9e_model_aliases"
down_revision = "0277_drive_shared_drive"
branch_labels = None
depends_on = None

_ALIASES = {
    "XUV 9S": "XEV9S",
    "XUV9S": "XEV9S",
    "XUV 9E": "XEV 9E",
    "XUV9E": "XEV 9E",
}


def upgrade() -> None:
    op.get_bind().execute(
        text(
            """
            INSERT INTO auditcore.oem_model_aliases (oem_code, alias_text, canonical_model_name, applies_to)
            VALUES ('MAHINDRA', :alias_text, :canonical_model_name, 'DOCUMENTS')
            ON CONFLICT (oem_code, alias_text) DO NOTHING
            """
        ),
        [{"alias_text": a, "canonical_model_name": c} for a, c in _ALIASES.items()],
    )


def downgrade() -> None:
    op.get_bind().execute(
        text("DELETE FROM auditcore.oem_model_aliases WHERE oem_code='MAHINDRA' AND alias_text = ANY(:a) "
             "AND applies_to = 'DOCUMENTS'"),
        {"a": list(_ALIASES)},
    )
