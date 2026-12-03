"""Payment gateway settlement reports (PhonePe) for bank reconciliation.

Product owner 2026-12-01: a receipt paid by PhonePe / QR comes into the bank inside the
gateway's daily settlement. The gateway's settlement report lists every payment -- customer,
amount, the payment's UTR -- and the settlement UTR it was paid in with; the settlement UTR is
printed on the bank credit. So the receipt is verified through the report: receipt -> PhonePe
payment -> settlement -> bank credit.

p2_gateway_reports: one uploaded report (per dealership). p2_gateway_txns: its payments, once
each across uploads (gateway, gateway_ref). Tenant row security as every Audit Core table; the
runtime role may read, add and update, never delete.
"""
from __future__ import annotations

from alembic import op

revision = "0267_gateway_settlements"
down_revision = "0266_sku_dms_basis"
branch_labels = None
depends_on = None

_RUNTIME_ROLE = "audit_core_runtime"
_TABLES = ("p2_gateway_reports", "p2_gateway_txns")


def _secure(table: str) -> None:
    op.execute(f"ALTER TABLE auditcore.{table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE auditcore.{table} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{table} ON auditcore.{table}")
    op.execute(
        f"CREATE POLICY tenant_isolation_{table} ON auditcore.{table} "
        "USING (tenant_id = auditcore.current_tenant_id()) "
        "WITH CHECK (tenant_id = auditcore.current_tenant_id())"
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON auditcore.{table} TO {_RUNTIME_ROLE}")
    op.execute(f"REVOKE DELETE ON auditcore.{table} FROM {_RUNTIME_ROLE}")


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS auditcore.p2_gateway_reports (
            tenant_id          varchar(128)  NOT NULL,
            report_id          uuid          NOT NULL,
            dealer_id          uuid          NOT NULL,
            gateway            varchar(20)   NOT NULL CHECK (gateway IN ('PHONEPE')),
            period_from        date          NOT NULL,
            period_to          date          NOT NULL,
            payment_count      integer       NOT NULL DEFAULT 0,
            payment_total      numeric(16,2) NOT NULL DEFAULT 0,
            new_count          integer       NOT NULL DEFAULT 0,
            stores             text,
            file_name          varchar(300),
            uploaded_by        varchar(128),
            uploaded_by_name   varchar(200),
            uploaded_at_utc    timestamptz   NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, report_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS auditcore.p2_gateway_txns (
            tenant_id          varchar(128)  NOT NULL,
            gateway            varchar(20)   NOT NULL,
            gateway_ref        varchar(80)   NOT NULL,
            report_id          uuid          NOT NULL,
            dealer_id          uuid          NOT NULL,
            payment_type       varchar(20)   NOT NULL,
            txn_at             timestamp,
            txn_date           date          NOT NULL,
            amount             numeric(16,2) NOT NULL,
            fee                numeric(16,2),
            net_amount         numeric(16,2),
            customer_name      varchar(300),
            masked_vpa         varchar(120),
            txn_utr            varchar(80),
            settlement_date    date,
            settlement_utr     varchar(80),
            store_name         varchar(200),
            instrument         varchar(60),
            PRIMARY KEY (tenant_id, gateway, gateway_ref)
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_p2_gateway_txns_dealer ON auditcore.p2_gateway_txns "
               "(tenant_id, dealer_id, txn_date)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_p2_gateway_reports_dealer ON auditcore.p2_gateway_reports "
               "(tenant_id, dealer_id, uploaded_at_utc)")
    for table in _TABLES:
        _secure(table)


def downgrade() -> None:
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE IF EXISTS auditcore.{table}")
