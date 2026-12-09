"""0275_same_file_lookup_functions -- three more lookups find their values instead of reading the Project (2026-12-09).

Hosting cost, product owner 9 Dec 2026. Three statements each asked the values table one
question about the whole Project and kept a handful of rows:

    the "same file" check's customer lookup      168 calls on 9 Dec, 140 MB of pages each, 0 to a few rows
    the "same file" check's receipt and chassis  160 calls, 180 MB each
    "is this buyer GSTIN the dealership's own"    644 calls, 117 MB each (every dealer and seller GSTIN
                                                 ever read in the Project, to test one invoice's buyer)

None of them is slow (0.05 to 0.15 s). The cost is what they keep in the database's memory: a
field of every document lies on almost every page of the values table, so each call walks most
of its 363 MB, some 970 times a day, and the database is sized by the pages it has used in the
last hour. On 9 Dec it never went below twice its smallest size while awake.

It is the fault of 0270 again. The indexes for the PAN, Aadhaar, mobile, receipt number and
chassis exist (0221, 0269), but the application's role is under row security, and under row
security Postgres will not use a comparison made with ``regexp_replace`` or ``upper`` as an
index condition. So, as in 0270, each lookup becomes a function that runs with its owner's
rights and keeps the Project itself (``auditcore.current_tenant_id()``): no rows, or no
answer, for any Project but the session's.

What each compares is the statement it replaces, word for word (uc03_p2_same_file's
_SAME_CUSTOMER_SQL and _SAME_SALE_NUMBERS_SQL, uc03_duplicate_booking_detection's
_BUYER_GSTIN_SQL, as on dev before this change); tests/test_same_file_lookup_functions.py holds
them to what those statements returned. Two differences in wording, neither in result:

* the mobile is compared without the COALESCE the statement had, to match the index of 0269.
  The two differ only for a value stored as JSON null asked about with an empty mobile; that
  case is answered by its own branch, which does nothing unless the mobile asked is empty.
* the chassis is compared on its last 8 characters, the index's and
  uc03_duplicate_booking_detection._CHASSIS_TAIL's (the statement took the 8 as a parameter).

Three small indexes are new: the customer's GSTIN as the lookup cleans it, and the ten
characters of a GSTIN that are its holder's PAN, on the dealer / seller GSTIN values and on the
invoices' seller GSTIN. Built CONCURRENTLY, as 0269's.
"""
from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0275_same_file_lookup_functions"
down_revision = "0274_deleted_journey_files"
branch_labels = None
depends_on = None

_RUNTIME_ROLE = "audit_core_runtime"
_VALUES = "auditcore.journey_document_extracted_fields"
_INVOICES = "auditcore.invoice_review_values"

_TEXT = "(effective_value #>> '{}')"
_ALNUM_OR_EMPTY = f"upper(regexp_replace(COALESCE({_TEXT}, ''), '[^A-Za-z0-9]', '', 'g'))"
# Characters 3 to 12 of a GSTIN are the PAN of whoever holds it.
_HOLDER = rf"substr(upper(regexp_replace({_TEXT}, '\s', '', 'g')), 3, 10)"
_SELLER_HOLDER = r"substr(upper(regexp_replace(seller_gstin, '\s', '', 'g')), 3, 10)"

# name -> (table, what follows "ON <table>", the rows it holds)
INDEXES: dict[str, tuple[str, str, str]] = {
    "ix_extracted_fields_customer_gstin_clean": (
        _VALUES, f"USING btree (tenant_id, ({_ALNUM_OR_EMPTY}))",
        "effective_value IS NOT NULL AND field_key IN ('gstin', 'buyer_gstin', 'customer_gstin')"),
    "ix_extracted_fields_dealership_gstin_holder": (
        _VALUES, f"USING btree (tenant_id, ({_HOLDER}))",
        "effective_value IS NOT NULL AND field_key IN ('seller_gstin', 'dealer_gstin')"),
    "ix_invoice_review_values_seller_holder": (
        _INVOICES, f"USING btree (tenant_id, ({_SELLER_HOLDER}))", "seller_gstin IS NOT NULL"),
}

# Whose rows may be read: the session's Project, as row security has it (0270's guard).
_DECLARE = """
DECLARE
    v_role text := NULLIF(NULLIF(current_setting('role', true), ''), 'none');
    v_unrestricted boolean;"""


def _guard(refuse: str) -> str:
    return f"""
    IF p_tenant_id IS NULL THEN
        {refuse}
    END IF;
    IF p_tenant_id IS DISTINCT FROM auditcore.current_tenant_id()::text THEN
        SELECT r.rolsuper OR r.rolbypassrls INTO v_unrestricted
        FROM pg_catalog.pg_roles r WHERE r.rolname = COALESCE(v_role, session_user);
        IF NOT COALESCE(v_unrestricted, false) THEN
            {refuse}
        END IF;
    END IF;"""


# uc03_p2_same_file._ON_ACTIVE_DOCUMENT, for the value found (h).
_ON_ACTIVE_DOCUMENT = """EXISTS (SELECT 1 FROM auditcore.evidence e
            WHERE e.tenant_id = p_tenant_id AND e.journey_id = h.journey_id
              AND e.di_document_id = h.di_document_id AND e.association_status = 'ACTIVE'
              AND COALESCE(e.identity_check_status, 'PASSED') NOT IN ('HELD', 'REJECTED'))"""

# In both functions the values are found first, each kind through its own index, and only then
# is the dealership and the document's standing looked at (the MATERIALIZED step). Left to
# choose, the planner may start from the dealership's journeys instead and read every value of
# each -- the reading these functions exist to stop.
_SAME_CUSTOMER = """
CREATE OR REPLACE FUNCTION auditcore.same_file_customer_journeys(
    p_tenant_id text, p_journey_id uuid, p_pan text, p_aadhaar text, p_mobile text, p_gstin text,
    p_dealer_id uuid)
RETURNS SETOF uuid
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, auditcore
AS $function$""" + _DECLARE + """
BEGIN""" + _guard("RETURN;") + """
    RETURN QUERY
    WITH hits AS MATERIALIZED (
        SELECT k.journey_id, k.di_document_id, false AS one_dealership
        FROM auditcore.journey_document_extracted_fields k
        WHERE k.tenant_id = p_tenant_id AND k.journey_id <> p_journey_id
          AND k.effective_value IS NOT NULL
          AND k.field_key = 'pan_number' AND p_pan IS NOT NULL
          AND upper(regexp_replace(COALESCE((k.effective_value #>> '{}'), ''), '[^A-Za-z0-9]', '', 'g'))
              = ANY(CAST(string_to_array(p_pan, ',') AS text[]))
        UNION ALL

        SELECT k.journey_id, k.di_document_id, false
        FROM auditcore.journey_document_extracted_fields k
        WHERE k.tenant_id = p_tenant_id AND k.journey_id <> p_journey_id
          AND k.effective_value IS NOT NULL
          AND k.field_key = 'aadhaar_number' AND p_aadhaar IS NOT NULL
          AND regexp_replace(COALESCE((k.effective_value #>> '{}'), ''), '[^0-9]', '', 'g')
              = ANY(CAST(string_to_array(p_aadhaar, ',') AS text[]))
        UNION ALL

        -- The same mobile: among one dealership's journeys only.
        SELECT k.journey_id, k.di_document_id, true
        FROM auditcore.journey_document_extracted_fields k
        WHERE k.tenant_id = p_tenant_id AND k.journey_id <> p_journey_id
          AND k.effective_value IS NOT NULL
          AND k.field_key = 'customer_phone' AND p_mobile IS NOT NULL
          AND right(regexp_replace((k.effective_value #>> '{}'), '[^0-9]', '', 'g'), 10) = p_mobile
        UNION ALL

        -- ...and the one case the line above reads differently from the statement it replaces:
        -- a mobile stored as JSON null, asked about with an empty mobile. Nothing otherwise.
        SELECT k.journey_id, k.di_document_id, true
        FROM auditcore.journey_document_extracted_fields k
        WHERE p_mobile = ''
          AND k.tenant_id = p_tenant_id AND k.journey_id <> p_journey_id
          AND k.effective_value IS NOT NULL
          AND k.field_key = 'customer_phone' AND (k.effective_value #>> '{}') IS NULL
        UNION ALL

        SELECT k.journey_id, k.di_document_id, false
        FROM auditcore.journey_document_extracted_fields k
        WHERE k.tenant_id = p_tenant_id AND k.journey_id <> p_journey_id
          AND k.effective_value IS NOT NULL
          AND k.field_key IN ('gstin', 'buyer_gstin', 'customer_gstin') AND p_gstin IS NOT NULL
          AND upper(regexp_replace(COALESCE((k.effective_value #>> '{}'), ''), '[^A-Za-z0-9]', '', 'g')) = p_gstin
    )
    SELECT DISTINCT h.journey_id
    FROM hits h
    WHERE (NOT h.one_dealership
           OR EXISTS (SELECT 1 FROM auditcore.journeys oj WHERE oj.tenant_id = p_tenant_id
                      AND oj.journey_id = h.journey_id AND oj.dealer_id = p_dealer_id))
      AND """ + _ON_ACTIVE_DOCUMENT + """;
END
$function$
"""

_SAME_SALE = """
CREATE OR REPLACE FUNCTION auditcore.same_file_sale_journeys(
    p_tenant_id text, p_journey_id uuid, p_dealer_id uuid, p_receipts text[], p_chassis text[])
RETURNS SETOF uuid
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, auditcore
AS $function$""" + _DECLARE + """
BEGIN""" + _guard("RETURN;") + """
    RETURN QUERY
    WITH hits AS MATERIALIZED (
        SELECT k.journey_id, k.di_document_id
        FROM auditcore.journey_document_extracted_fields k
        WHERE k.tenant_id = p_tenant_id AND k.journey_id <> p_journey_id
          AND k.effective_value IS NOT NULL AND k.effective_value <> 'null'::jsonb
          AND k.field_key = 'receipt_number' AND k.source_document_type_key IN ('dealer_receipt', 'payment_receipt')
          AND upper(regexp_replace((k.effective_value #>> '{}'), '[^A-Za-z0-9]', '', 'g')) = ANY(p_receipts)
        UNION ALL

        SELECT k.journey_id, k.di_document_id
        FROM auditcore.journey_document_extracted_fields k
        WHERE k.tenant_id = p_tenant_id AND k.journey_id <> p_journey_id
          AND k.effective_value IS NOT NULL AND k.effective_value <> 'null'::jsonb
          AND k.field_key IN ('chassis_number', 'vin_number')
          AND k.source_document_type_key IN ('customer_invoice_dms', 'tax_invoice_tally', 'insurance_cover',
                                             'vehicle_rc', 'rto_challan')
          AND right(upper(regexp_replace((k.effective_value #>> '{}'), '[^A-Za-z0-9]', '', 'g')), 8) = ANY(p_chassis)
    )
    SELECT DISTINCT h.journey_id
    FROM hits h
    WHERE EXISTS (SELECT 1 FROM auditcore.journeys oj WHERE oj.tenant_id = p_tenant_id
                  AND oj.journey_id = h.journey_id AND oj.dealer_id = p_dealer_id)
      AND """ + _ON_ACTIVE_DOCUMENT + """;
END
$function$
"""

# Whether a GSTIN carries a dealership's own PAN: one printed as seller or dealer GSTIN anywhere
# in the Project. No answer (NULL) for another Project than the session's, which the caller
# reads as "not known to be a customer's".
_DEALERSHIP_GSTIN = r"""
CREATE OR REPLACE FUNCTION auditcore.dealership_gstin(p_tenant_id text, p_gstin text)
RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER COST 200
SET search_path = pg_catalog, auditcore
AS $function$""" + _DECLARE + r"""
    v_holder text := substr(upper(regexp_replace(p_gstin, '\s', '', 'g')), 3, 10);
BEGIN""" + _guard("RETURN NULL;") + r"""
    IF v_holder IS NULL THEN
        RETURN NULL;
    END IF;
    RETURN EXISTS (
        SELECT 1 FROM auditcore.journey_document_extracted_fields k
        WHERE k.tenant_id = p_tenant_id AND k.field_key IN ('seller_gstin', 'dealer_gstin')
          AND k.effective_value IS NOT NULL AND k.effective_value <> 'null'::jsonb
          AND substr(upper(regexp_replace((k.effective_value #>> '{}'), '\s', '', 'g')), 3, 10) = v_holder
    ) OR EXISTS (
        SELECT 1 FROM auditcore.invoice_review_values s
        WHERE s.tenant_id = p_tenant_id AND s.seller_gstin IS NOT NULL
          AND substr(upper(regexp_replace(s.seller_gstin, '\s', '', 'g')), 3, 10) = v_holder
    );
END
$function$
"""

_SIGNATURES = (
    "auditcore.same_file_customer_journeys(text, uuid, text, text, text, text, uuid)",
    "auditcore.same_file_sale_journeys(text, uuid, uuid, text[], text[])",
    "auditcore.dealership_gstin(text, text)",
)


def upgrade() -> None:
    bind = op.get_bind()
    with op.get_context().autocommit_block():
        for name, (table, shape, rows) in INDEXES.items():
            # A build cut short leaves an index Postgres will not use, under the name: remove it first.
            broken = bind.execute(text(
                "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'auditcore' AND c.relname = :name AND NOT i.indisvalid"), {"name": name}).first()
            if broken is not None:
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS auditcore.{name}")
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} {shape} WHERE {rows}")
    op.execute(_SAME_CUSTOMER)
    op.execute(_SAME_SALE)
    op.execute(_DEALERSHIP_GSTIN)
    for signature in _SIGNATURES:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{_RUNTIME_ROLE}') THEN
                    GRANT EXECUTE ON FUNCTION {signature} TO {_RUNTIME_ROLE};
                END IF;
            END
            $$
        """)
    # The new indexes hold expressions: the planner has statistics for them only after an ANALYZE.
    op.execute(f"ANALYZE {_VALUES}")
    op.execute(f"ANALYZE {_INVOICES}")


def downgrade() -> None:
    for signature in _SIGNATURES:
        op.execute(f"DROP FUNCTION IF EXISTS {signature}")
    with op.get_context().autocommit_block():
        for name in INDEXES:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS auditcore.{name}")
