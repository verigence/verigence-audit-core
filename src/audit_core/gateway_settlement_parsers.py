"""Reading a payment gateway's settlement report (PhonePe merchant settlement CSV).

One row per payment: PaymentType, PhonePeReferenceId, CustomerName, MaskedVPA, Amount, Fee, Net
Amount, TransactionDate, SettlementDate, Transaction UTR, Settlement UTR, StoreName, Instrument
(product owner 2026-12-01, Aditya's "SETTLEMENT_REPORT" file). Excel saved from it reads alike.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

PHONEPE = "PHONEPE"
_REQUIRED = ("PHONEPEREFERENCEID", "AMOUNT", "TRANSACTIONDATE", "SETTLEMENTUTR")


class GatewayReportUnreadable(ValueError):
    pass


@dataclass
class GatewayTxn:
    gateway_ref: str
    payment_type: str
    txn_at: datetime | None
    txn_date: date
    amount: Decimal
    fee: Decimal | None
    net_amount: Decimal | None
    customer_name: str | None
    masked_vpa: str | None
    txn_utr: str | None
    settlement_date: date | None
    settlement_utr: str | None
    store_name: str | None
    instrument: str | None


def _key(name: Any) -> str:
    return "".join(ch for ch in str(name or "").upper() if ch.isalnum())


def _money(value: Any) -> Decimal | None:
    text = str(value or "").replace(",", "").strip()
    if not text:
        return None
    try:
        return Decimal(text).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def _when(value: Any) -> datetime | None:
    text = str(value or "").strip()
    for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M", "%d-%m-%Y", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)  # noqa: DTZ007 -- the report prints India wall-clock time
        except ValueError:
            continue
    return None


def _clean(value: Any, size: int) -> str | None:
    text = " ".join(str(value or "").split())
    return text[:size] or None


def _rows(data: bytes, name: str) -> list[dict[str, Any]]:
    if name.lower().endswith((".xlsx", ".xls")):
        try:
            import pandas as pd

            frame = pd.read_excel(io.BytesIO(data), dtype=str)
        except Exception as exc:
            raise GatewayReportUnreadable("This file could not be opened as a spreadsheet.") from exc
        return [{str(k): v for k, v in row.items()} for row in frame.fillna("").to_dict("records")]
    text = data.decode("utf-8-sig", errors="replace")
    return list(csv.DictReader(io.StringIO(text)))


def read_phonepe_report(data: bytes, name: str) -> list[GatewayTxn]:
    """The payments of a PhonePe settlement report; refunds and rows without a date or amount
    are left out."""
    rows = _rows(data, name)
    if not rows:
        raise GatewayReportUnreadable("The file has no rows.")
    columns = {_key(c): c for c in rows[0]}
    missing = [c for c in _REQUIRED if c not in columns]
    if missing:
        raise GatewayReportUnreadable(
            "This is not a PhonePe settlement report: it has no PhonePeReferenceId / Amount / TransactionDate / "
            "Settlement UTR columns.")

    def get(row: dict[str, Any], key: str) -> Any:
        column = columns.get(key)
        return row.get(column) if column else None

    out: list[GatewayTxn] = []
    for row in rows:
        payment_type = (_clean(get(row, "PAYMENTTYPE"), 20) or "PAYMENT").upper()
        ref = _clean(get(row, "PHONEPEREFERENCEID"), 80)
        amount = _money(get(row, "AMOUNT"))
        when = _when(get(row, "TRANSACTIONDATE")) or _when(get(row, "CREATIONDATE"))
        if payment_type != "PAYMENT" or not ref or amount is None or amount <= 0 or when is None:
            continue
        settled = _when(get(row, "SETTLEMENTDATE"))
        out.append(GatewayTxn(
            gateway_ref=ref, payment_type=payment_type, txn_at=when, txn_date=when.date(), amount=amount,
            fee=_money(get(row, "FEE")), net_amount=_money(get(row, "NETAMOUNT")),
            customer_name=_clean(get(row, "CUSTOMERNAME"), 300), masked_vpa=_clean(get(row, "MASKEDVPA"), 120),
            txn_utr=_clean(get(row, "TRANSACTIONUTR"), 80), settlement_date=settled.date() if settled else None,
            settlement_utr=_clean(get(row, "SETTLEMENTUTR"), 80), store_name=_clean(get(row, "STORENAME"), 200),
            instrument=_clean(get(row, "INSTRUMENT"), 60),
        ))
    if not out:
        raise GatewayReportUnreadable("No payments were found in this report.")
    return out
