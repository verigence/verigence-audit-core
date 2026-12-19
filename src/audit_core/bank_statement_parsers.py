"""bank_statement_parsers.py -- read a dealership's own bank account statement,
whatever bank it comes from, into its transactions (product owner 2026-11-14).

"bank statement payment reconcile have to done.. this could be per outlet or per
dealership, file could be .pdf, or excel.. different bank will have different
format."

No bank-specific template: every format is read by what any account statement has.

* Excel (.xlsx, .xls, the HTML ".xls" some banks export, .csv): the header row is
  found by its names -- a date, a narration and either debit / credit columns or one
  amount with a Cr/Dr column -- and each column is taken by any of its known names
  (ICICI CIB "OpTransactionHistory": Value Date, Description, Cr/Dr, Transaction
  Amount(INR)).
* PDF with text (Axis "Account Statement Report", HDFC "Statement of account"): the
  page's words are grouped into lines; a line printing a running balance starts a
  transaction, and the lines after it (until the next) are its narration -- Axis
  prints the amount on the narration's first line and the date on its middle line,
  HDFC the date, narration and amounts on one line with the narration running on.
  Whether an amount is a credit or a debit is read off the balance, not the column
  it sits in: previous balance + amount = this balance is a credit, - amount a
  debit. The same arithmetic checks the reading: a chain that does not add up is
  reported, never silently accepted.
* A PDF with no text (a scan) cannot be read here: ``ScannedPdf`` is raised so the
  caller can say so.

Only what is printed is kept: the statement's own account number, holder, period and
totals; per transaction the date, narration, reference / cheque number, amount and
direction, and balance.
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Any

CREDIT, DEBIT = "CR", "DR"
MAX_TRANSACTIONS = 20000


class StatementUnreadable(ValueError):
    """The file is not a bank statement this reader understands (message says why)."""


class ScannedPdf(StatementUnreadable):
    """A PDF with no text layer (a scan or a photo)."""


@dataclass
class Transaction:
    txn_date: date | None
    value_date: date | None
    narration: str
    reference: str | None
    cheque_number: str | None
    amount: Decimal
    direction: str  # CR / DR
    balance: Decimal | None
    bank_txn_id: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class Statement:
    file_format: str
    bank_name: str | None
    account_number: str | None
    account_holder: str | None
    ifsc: str | None
    period_from: date | None
    period_to: date | None
    opening_balance: Decimal | None
    closing_balance: Decimal | None
    transactions: list[Transaction] = field(default_factory=list)
    # The statement's own totals, when it prints them, and whether the reading agrees.
    printed_credit_total: Decimal | None = None
    printed_debit_total: Decimal | None = None
    balance_breaks: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def credit_total(self) -> Decimal:
        return sum((t.amount for t in self.transactions if t.direction == CREDIT), Decimal(0))

    @property
    def debit_total(self) -> Decimal:
        return sum((t.amount for t in self.transactions if t.direction == DEBIT), Decimal(0))

    def check(self) -> str:
        """VERIFIED: the statement's printed totals (or its balances) agree with what
        was read; UNCHECKED: nothing printed to check against; MISMATCH otherwise."""
        checks: list[bool] = []
        if self.printed_credit_total is not None:
            checks.append(abs(self.printed_credit_total - self.credit_total) < Decimal("0.01"))
        if self.printed_debit_total is not None:
            checks.append(abs(self.printed_debit_total - self.debit_total) < Decimal("0.01"))
        if self.opening_balance is not None and self.closing_balance is not None and self.transactions:
            expected = self.opening_balance + self.credit_total - self.debit_total
            checks.append(abs(expected - self.closing_balance) < Decimal("0.01"))
        if self.balance_breaks:
            checks.append(False)
        if not checks:
            return "UNCHECKED"
        return "VERIFIED" if all(checks) else "MISMATCH"


# --------------------------------------------------------------------------- shared helpers

_MONEY = re.compile(r"^\(?-?(?:\d{1,3}(?:,\d{2,3})+|\d+)\.\d{2}\)?(?:\s*\(?(?:CR|DR|Cr|Dr|cr|dr)\)?)?$")
_DATE_TOKEN = re.compile(
    r"^(\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}|\d{1,2}[\-/ ](?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*[\-/ ]\d{2,4}"
    r"|\d{4}-\d{2}-\d{2})$",
    re.IGNORECASE,
)
_DATE_FORMATS = ("%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%d-%m-%y", "%d.%m.%Y", "%d.%m.%y", "%d-%b-%Y", "%d-%b-%y",
                 "%d %b %Y", "%d %b %y", "%d/%b/%Y", "%d-%B-%Y", "%Y-%m-%d", "%d/%m/%Y %H:%M:%S",
                 "%d/%m/%Y %I:%M:%S %p", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d-%b-%Y %H:%M:%S")
_IFSC = re.compile(r"\b([A-Z]{4}0[A-Z0-9]{6})\b")
_IFSC_BANKS = {
    "UTIB": "Axis Bank", "HDFC": "HDFC Bank", "ICIC": "ICICI Bank", "SBIN": "State Bank of India",
    "KKBK": "Kotak Mahindra Bank", "PUNB": "Punjab National Bank", "BARB": "Bank of Baroda",
    "CNRB": "Canara Bank", "UBIN": "Union Bank of India", "IOBA": "Indian Overseas Bank", "UCBA": "UCO Bank",
    "IDIB": "Indian Bank", "BKID": "Bank of India", "CBIN": "Central Bank of India", "INDB": "IndusInd Bank",
    "YESB": "Yes Bank", "FDRL": "Federal Bank", "IDFB": "IDFC First Bank", "MAHB": "Bank of Maharashtra",
    "PSIB": "Punjab & Sind Bank", "UTKS": "Utkarsh Small Finance Bank", "AUBL": "AU Small Finance Bank",
    "RATN": "RBL Bank", "KARB": "Karnataka Bank", "SIBL": "South Indian Bank", "DBSS": "DBS Bank",
    "ESFB": "Equitas Small Finance Bank", "JAKA": "J&K Bank", "TMBL": "Tamilnad Mercantile Bank",
}
_BANK_WORDS = (
    ("AXIS BANK", "Axis Bank"), ("HDFC BANK", "HDFC Bank"), ("ICICI BANK", "ICICI Bank"),
    ("STATE BANK OF INDIA", "State Bank of India"), ("KOTAK MAHINDRA BANK", "Kotak Mahindra Bank"),
    ("PUNJAB NATIONAL BANK", "Punjab National Bank"), ("BANK OF BARODA", "Bank of Baroda"),
    ("CANARA BANK", "Canara Bank"), ("UNION BANK OF INDIA", "Union Bank of India"),
    ("INDIAN OVERSEAS BANK", "Indian Overseas Bank"), ("UCO BANK", "UCO Bank"), ("INDUSIND BANK", "IndusInd Bank"),
    ("YES BANK", "Yes Bank"), ("FEDERAL BANK", "Federal Bank"), ("IDFC FIRST", "IDFC First Bank"),
    ("BANK OF INDIA", "Bank of India"), ("INDIAN BANK", "Indian Bank"), ("CENTRAL BANK OF INDIA", "Central Bank of India"),
)


def parse_money(value: Any) -> tuple[Decimal | None, str | None]:
    """(amount, 'CR' / 'DR' / None) of a printed amount: '1,08,93,028.88', '547,986.67',
    '1,234.00 Cr', '(500.00)'."""
    if value is None or value == "":
        return None, None
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        number = Decimal(str(value))
        return (abs(number), DEBIT if number < 0 else None)
    raw = str(value).strip()
    side = None
    found = re.search(r"\b(CR|DR)\b\.?$", raw, re.IGNORECASE)
    if found:
        side = found.group(1).upper()
        raw = raw[: found.start()]
    negative = raw.startswith("(") and raw.endswith(")") or raw.startswith("-")
    raw = raw.strip("()- ").replace(",", "").replace("₹", "").replace("INR", "").strip()
    if not raw or raw in {".", "-"}:
        return None, None
    try:
        number = Decimal(raw)
    except InvalidOperation:
        return None, None
    if negative and side is None:
        side = DEBIT
    return abs(number), side


def parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = re.sub(r"\s+", " ", str(value)).strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date()  # noqa: DTZ007 -- a calendar day
        except ValueError:
            continue
    head = raw.split(" ")[0]
    if head != raw:
        return parse_date(head)
    return None


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().upper()


def _norm_header(value: Any) -> str:
    return re.sub(r"[^A-Z/ ]", "", _norm(value).replace(".", " ")).strip()


def bank_from_text(text: str, file_name: str = "") -> tuple[str | None, str | None]:
    """(bank name, IFSC) from the statement's own text: the account's IFSC first (the
    first IFSC printed in the header block, not a counterparty's), then the bank's name."""
    head = text.upper()
    ifsc_found = re.search(r"IFSC(?:\s*CODE)?\s*[:\-]?\s*([A-Z]{4}0[A-Z0-9]{6})", head) \
        or re.search(r"(?:RTGS|NEFT)[^A-Z0-9]{0,20}IFSC\s*[:\-]?\s*([A-Z]{4}0[A-Z0-9]{6})", head)
    ifsc = ifsc_found.group(1) if ifsc_found else None
    if ifsc and ifsc[:4] in _IFSC_BANKS:
        return _IFSC_BANKS[ifsc[:4]], ifsc
    for word, name in _BANK_WORDS:
        if re.search(rf"STATEMENT OF {word}|{word}\s+(?:LTD|LIMITED)?\s*(?:ACCOUNT|STATEMENT)", head):
            return name, ifsc
    if "OPTRANSACTIONHISTORY" in file_name.upper().replace(" ", ""):
        return "ICICI Bank", ifsc  # ICICI Corporate Internet Banking's export name
    # a workbook sheet named for its account ("SBI-788", "AXIS-707", "indusind-8130...")
    short = re.search(r"(?<![A-Z])(SBI|AXIS|HDFC|ICICI|INDUSIND|KOTAK|PNB|BOB|CANARA|UCO|IDFC|YES)(?![A-Z])",
                      file_name.upper())
    if short:
        return {"SBI": "State Bank of India", "AXIS": "Axis Bank", "HDFC": "HDFC Bank", "ICICI": "ICICI Bank",
                "INDUSIND": "IndusInd Bank", "KOTAK": "Kotak Mahindra Bank", "PNB": "Punjab National Bank",
                "BOB": "Bank of Baroda", "CANARA": "Canara Bank", "UCO": "UCO Bank", "IDFC": "IDFC First Bank",
                "YES": "Yes Bank"}[short.group(1)], ifsc
    return None, ifsc


def account_from_text(text: str) -> str | None:
    head = text.upper()
    for pattern in (r"ACCOUNT\s*(?:NO|NUMBER)\.?\s*[:\-]?\s*([0-9X*]{6,20})",
                    r"A/?C\.?\s*(?:NO|NUMBER)\.?\s*[:\-]?\s*([0-9X*]{6,20})",
                    r"\(INR\)\s*-\s*([0-9]{8,20})"):
        found = re.search(pattern, head)
        if found:
            return found.group(1)
    runs = re.findall(r"(?<![0-9])([0-9]{11,18})(?![0-9])", head)
    return runs[0] if runs else None


def period_from_text(text: str) -> tuple[date | None, date | None]:
    found = re.search(r"FROM\s*:?\s*([0-9]{1,2}[/\-.][0-9]{1,2}[/\-.][0-9]{2,4}|[0-9]{1,2}[\- ][A-Z]{3}[\- ][0-9]{2,4})"
                      r"\s*(?:TO|-)\s*:?\s*([0-9]{1,2}[/\-.][0-9]{1,2}[/\-.][0-9]{2,4}|[0-9]{1,2}[\- ][A-Z]{3}[\- ][0-9]{2,4})",
                      text.upper())
    if not found:
        found = re.search(r"PERIOD\s*:?\s*([0-9/\-.]{8,10})\s*(?:TO|-)\s*([0-9/\-.]{8,10})", text.upper())
    if not found:
        return None, None
    return parse_date(found.group(1).title()), parse_date(found.group(2).title())


def holder_from_lines(lines: list[str]) -> str | None:
    """The account holder: the first line of the statement's head that reads like an
    entity's name (M/S. ADITYA MOTORS, ADITYA CAR AUTOMOTIVES PRIVATE LIMITED)."""
    for line in lines[:40]:
        text = _norm(line)
        found = re.search(r"TRANSACTIONS LIST\s*-[\s-]*(.+?)\s*\(INR\)", text)
        if found:
            return found.group(1).strip(" -")[:200]
        found = re.search(r"\b(M/S\.?\s+[A-Z0-9&.,()' -]{3,})", text)
        if found:
            return re.split(r"\s{2,}|ACCOUNT BRANCH|CITY|STATE", found.group(1))[0].strip()[:200]
        if re.search(r"\b(PRIVATE LIMITED|PVT\.? LTD|LIMITED|MOTORS|AUTOMOTIVES?|ENTERPRISES)\b", text) \
                and not re.search(r"BANK|STATEMENT|BRANCH|REGISTERED OFFICE", text):
            return re.split(r"\s{3,}", text)[0][:200]
    return None


# Reference numbers the narration carries: NEFT / RTGS UTRs (SBIN526308595478,
# UCBAR52026110400724965), IMPS / UPI RRNs (12 digits), cheque numbers.
_UTR = re.compile(r"\b([A-Z]{4}[A-Z0-9]?[0-9]{8,22}|[A-Z]{4}H[0-9]{8,14})\b")
_RRN = re.compile(r"(?<![0-9])([0-9]{12})(?![0-9])")


def references_in(narration: str) -> list[str]:
    text = _norm(narration)
    out = [m.group(1) for m in _UTR.finditer(text)]
    out += [m.group(1) for m in _RRN.finditer(text)]
    seen: set[str] = set()
    return [r for r in out if not (r in seen or seen.add(r))]


def statement_from_rows(file_format: str, rows: list[list[Any]], file_name: str,
                        limit: int | None = MAX_TRANSACTIONS) -> Statement:
    """A tabular statement (Excel, CSV, HTML table): find the header, read the rows. A
    sheet with no header row (a dealership's own copy of the bank's export, 2026-12-19) has
    its columns worked out from the rows themselves (``infer_columns``)."""
    header_at, columns = _find_header(rows)
    if header_at is None:
        header_at, columns = infer_columns(rows)
    if header_at is None:
        raise StatementUnreadable(
            "No transaction table was found: a bank statement has a header row naming the date, the narration "
            "(description / particulars) and the amounts (debit / credit, or an amount with Cr/Dr).")
    preamble = [" ".join(str(c) for c in r if c not in (None, "")) for r in rows[:max(header_at, 0)]]
    head_text = "\n".join(preamble)
    bank, ifsc = bank_from_text(head_text, file_name)
    period = period_from_text(head_text)
    statement = Statement(
        file_format=file_format, bank_name=bank, account_number=account_from_text(head_text),
        account_holder=holder_from_lines(preamble), ifsc=ifsc, period_from=period[0], period_to=period[1],
        opening_balance=None, closing_balance=None,
    )
    undated = 0
    for r in rows[header_at + 1:]:
        if limit is not None and len(statement.transactions) >= limit:
            break
        txn = _txn_from_row(r, columns)
        if txn is not None:
            statement.transactions.append(txn)
        elif _undated_amount_row(r, columns):
            undated += 1
    if undated:
        statement.notes.append(f"{undated} row{'s' if undated > 1 else ''} with an amount but no date left out")
    _finish(statement)
    return statement


_HEADER_NAMES: dict[str, tuple[str, ...]] = {
    "txn_date": ("TRANSACTION DATE", "TXN DATE", "TRAN DATE", "DATE", "TXN POSTED DATE", "POST DATE", "POSTING DATE",
                 "BOOK DATE"),
    "value_date": ("VALUE DATE", "VALUE DT", "VAL DATE"),
    "narration": ("DESCRIPTION", "NARRATION", "PARTICULARS", "TRANSACTION REMARKS", "REMARKS", "DETAILS",
                  "TRANSACTION DETAILS", "TRANSACTION DESCRIPTION", "TRANSACTION PARTICULARS"),
    "reference": ("REF NO", "REFERENCE NO", "REFERENCE NUMBER", "CHQ/REF NO", "CHQ / REF NO", "REF NO/CHEQUE NO",
                  "UTR NO", "UTR NUMBER", "CHEQUE/REFERENCE NO"),
    "cheque": ("CHEQUENO", "CHEQUE NO", "CHQ NO", "CHEQUE NUMBER", "INSTRUMENT NO", "CHQNO"),
    "bank_txn_id": ("TRANSACTION ID", "TRAN ID", "TXN ID"),
    "debit": ("DEBIT", "WITHDRAWAL", "WITHDRAWALS", "WITHDRAWAL AMT", "DEBIT AMOUNT", "DEBIT AMOUNTINR",
              "WITHDRAWAL AMOUNT", "DR AMOUNT", "DR"),
    "credit": ("CREDIT", "DEPOSIT", "DEPOSITS", "DEPOSIT AMT", "CREDIT AMOUNT", "CREDIT AMOUNTINR",
               "DEPOSIT AMOUNT", "CR AMOUNT", "CR"),
    "amount": ("TRANSACTION AMOUNT", "TRANSACTION AMOUNTINR", "AMOUNT", "AMOUNTINR", "TXN AMOUNT", "AMOUNT INR"),
    "side": ("CR/DR", "DR/CR", "TYPE", "CR DR", "DR CR", "DEBIT/CREDIT"),
    "balance": ("BALANCE", "BALANCEINR", "CLOSING BALANCE", "RUNNING BALANCE", "AVAILABLE BALANCE", "BALANCE AMT"),
}


def _header_key(name: str) -> str | None:
    compact = name.replace(" ", "")
    for key, names in _HEADER_NAMES.items():
        for alias in names:
            if name == alias or compact == alias.replace(" ", ""):
                return key
    return None


def _find_header(rows: list[list[Any]]) -> tuple[int | None, dict[str, int]]:
    for at, row in enumerate(rows[:60]):
        columns: dict[str, int] = {}
        for i, cell in enumerate(row):
            key = _header_key(_norm_header(cell))
            if key and key not in columns:
                columns[key] = i
        has_date = "txn_date" in columns or "value_date" in columns
        has_amount = ("debit" in columns or "credit" in columns) or ("amount" in columns and "side" in columns) \
            or "amount" in columns
        if has_date and has_amount and "narration" in columns:
            return at, columns
    return None, {}


def _cell(row: list[Any], columns: dict[str, int], key: str) -> Any:
    i = columns.get(key)
    return row[i] if i is not None and i < len(row) else None


def _date_kind(value: Any) -> str | None:
    """CELL: Excel stored a date (day and month may be exchanged, see resolve_dates);
    TEXT: a date typed as text, read day first."""
    if isinstance(value, (datetime, date)):
        return "CELL"
    return "TEXT" if parse_date(value) is not None else None


_SIDE_MARKS = {"CR": CREDIT, "C": CREDIT, "CREDIT": CREDIT, "DR": DEBIT, "D": DEBIT, "DEBIT": DEBIT}


def _txn_from_row(row: list[Any], columns: dict[str, int]) -> Transaction | None:
    date_cell = _cell(row, columns, "txn_date")
    txn_date = parse_date(date_cell)
    value_cell = _cell(row, columns, "value_date")
    value_date = parse_date(value_cell)
    if txn_date is None and value_date is None:
        # A sheet whose layout moves part way (Axis: the dates one column on after a change of
        # export, 2026-12-19): the row's own date, in its first cells.
        for cell in row[:4]:
            if _date_kind(cell) is not None:
                date_cell, txn_date = cell, parse_date(cell)
                break
        if txn_date is None:
            return None
    narration = re.sub(r"\s+", " ", str(_cell(row, columns, "narration") or "")).strip()
    if re.search(r"OPENING BALANCE|CLOSING BALANCE|BROUGHT FORWARD|CARRIED FORWARD", narration.upper()):
        return None
    debit_cell, credit_cell = _cell(row, columns, "debit"), _cell(row, columns, "credit")
    debit, _ = parse_money(debit_cell)
    credit, _ = parse_money(credit_cell)
    amount, side = None, None
    # Debit / Credit columns holding an amount and a CR / DR mark instead (Axis, after a change
    # of export part way through the sheet, 2026-12-19): the mark says the side.
    marks = {_SIDE_MARKS.get(_norm(debit_cell)), _SIDE_MARKS.get(_norm(credit_cell))} - {None}
    if len(marks) == 1 and (debit or credit) and not (debit and credit):
        amount, side = (debit or credit), marks.pop()
    elif credit:
        amount, side = credit, CREDIT
    elif debit:
        amount, side = debit, DEBIT
    elif "amount" in columns:
        amount, printed_side = parse_money(_cell(row, columns, "amount"))
        side_text = _norm(_cell(row, columns, "side"))
        side = CREDIT if side_text.startswith("C") else DEBIT if side_text.startswith("D") else printed_side
    if not amount or side is None:
        return None
    balance, balance_side = parse_money(_cell(row, columns, "balance"))
    if balance is not None and balance_side == DEBIT:
        balance = -balance
    cheque = _clean_ref(_cell(row, columns, "cheque"))
    reference = _clean_ref(_cell(row, columns, "reference"))
    return Transaction(
        txn_date=txn_date or value_date, value_date=value_date or txn_date, narration=narration[:1000],
        reference=reference, cheque_number=cheque, amount=amount, direction=side, balance=balance,
        bank_txn_id=_clean_ref(_cell(row, columns, "bank_txn_id")),
        raw={"date_kind": _date_kind(date_cell if txn_date is not None else value_cell),
             "value_kind": _date_kind(value_cell)},
    )


def _undated_amount_row(row: list[Any], columns: dict[str, int]) -> bool:
    """A row carrying money but no date (a row shifted a column by the bank's export): it is
    left out and counted, never guessed."""
    if any(_date_kind(c) is not None for c in row[:4]):
        return False
    money = [c for c in row if isinstance(c, (int, float, Decimal)) and not isinstance(c, bool) and c]
    narration = _cell(row, columns, "narration")
    return len(money) >= 2 and bool(narration) and not re.search(
        r"OPENING BALANCE|CLOSING BALANCE|TOTAL|BROUGHT FORWARD|CARRIED FORWARD", _norm(narration))


def _number(value: Any) -> Decimal | None:
    if value is None or value == "" or isinstance(value, (bool, datetime, date)):
        return None
    if isinstance(value, str) and _date_kind(value) is not None:
        return None
    amount, side = parse_money(value)
    if amount is None:
        return None
    return -amount if side == DEBIT and isinstance(value, (int, float, Decimal)) else amount


def infer_columns(rows: list[list[Any]]) -> tuple[int | None, dict[str, int]]:
    """The columns of a table that has no header row, worked out from its rows (2026-12-19:
    an SBI export with its header row cut off): the date is the first column holding dates,
    the narration the column of longest text, and the debit, credit and balance the three
    money columns whose figures add up row after row -- previous balance - debit + credit =
    balance (or + debit - credit, an overdraft or loan account printed the other way). Only
    taken when the balances add up on at least four rows in five."""
    dated = [r for r in rows[:400] if any(_date_kind(c) is not None for c in r[:3])]
    if len(dated) < 5:
        return None, {}
    width = max(len(r) for r in dated)
    date_cols = [i for i in range(min(width, 4))
                 if sum(1 for r in dated if i < len(r) and _date_kind(r[i]) is not None) >= len(dated) * 0.8]
    if not date_cols:
        return None, {}
    money_cols = [i for i in range(width) if i not in date_cols
                  and sum(1 for r in dated if i < len(r) and _number(r[i]) is not None) >= len(dated) * 0.2]
    best: tuple[float, dict[str, int]] = (0.0, {})
    for bal in money_cols:
        for dr in money_cols:
            for cr in money_cols:
                if len({bal, dr, cr}) < 3:
                    continue
                for sign in (1, -1):
                    good = total = 0
                    previous = None
                    for r in dated:
                        b = _number(r[bal]) if bal < len(r) else None
                        if b is None:
                            continue
                        d = (_number(r[dr]) if dr < len(r) else None) or Decimal(0)
                        c = (_number(r[cr]) if cr < len(r) else None) or Decimal(0)
                        if previous is not None and (d or c):
                            total += 1
                            good += abs(previous + sign * (c - abs(d)) - b) < Decimal("0.02")
                        previous = b
                    if total >= 4 and good / total > best[0]:
                        best = (good / total, {"debit": dr, "credit": cr, "balance": bal})
    if best[0] < 0.8:
        return None, {}
    columns = dict(best[1])
    columns["txn_date"] = date_cols[0]
    if len(date_cols) > 1:
        columns["value_date"] = date_cols[1]
    texts = [i for i in range(width) if i not in columns.values()]
    lengths = {i: sum(len(str(r[i])) for r in dated if i < len(r) and isinstance(r[i], str)) for i in texts}
    if not lengths or max(lengths.values()) == 0:
        return None, {}
    columns["narration"] = max(lengths, key=lambda i: lengths[i])
    others = [i for i in texts if i != columns["narration"] and lengths.get(i)]
    if others:
        columns["reference"] = max(others, key=lambda i: lengths[i])
    return -1, columns


def _clean_ref(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = re.sub(r"\s+", "", str(value)).strip(" -")
    return text[:80] if text and text not in {"-", "0", "NA", "N/A"} else None


def _finish(statement: Statement) -> None:
    dates = [t.txn_date for t in statement.transactions if t.txn_date]
    if statement.period_from is None and dates:
        statement.period_from = min(dates)
    if statement.period_to is None and dates:
        statement.period_to = max(dates)


# --------------------------------------------------------------------------- Excel / CSV / HTML

def read_excel_rows(data: bytes, file_name: str) -> tuple[str, list[list[Any]]]:
    """(format, rows) of the statement's sheet: the sheet that holds a transaction table."""
    head = data[:8]
    lower = file_name.lower()
    if head.startswith(b"PK"):
        from openpyxl import load_workbook

        try:
            workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as exc:
            raise StatementUnreadable("The file could not be read as an Excel workbook.") from exc
        try:
            best: list[list[Any]] = []
            for sheet in workbook.worksheets:
                rows = [list(r) for _, r in zip(range(MAX_TRANSACTIONS + 80), sheet.iter_rows(values_only=True))]
                if _find_header(rows)[0] is not None and len(rows) > len(best):
                    best = rows
            return "XLSX", best
        finally:
            workbook.close()
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        try:
            import xlrd
        except ImportError as exc:  # pragma: no cover -- a deployment without xlrd
            raise StatementUnreadable("Old Excel (.xls) files cannot be read on this server yet.") from exc
        try:
            book = xlrd.open_workbook(file_contents=data)
        except Exception as exc:
            raise StatementUnreadable("The file could not be read as an Excel (.xls) workbook.") from exc
        best = []
        for sheet in book.sheets():
            rows = []
            for r in range(min(sheet.nrows, MAX_TRANSACTIONS + 80)):
                row = []
                for c in sheet.row(r):
                    value = c.value
                    if c.ctype == xlrd.XL_CELL_DATE:
                        try:
                            value = xlrd.xldate.xldate_as_datetime(c.value, book.datemode)
                        except (ValueError, OverflowError, xlrd.xldate.XLDateError):
                            value = c.value  # keep the raw number
                    row.append(value)
                rows.append(row)
            if _find_header(rows)[0] is not None and len(rows) > len(best):
                best = rows
        return "XLS", best
    text = _decode(data)
    if re.search(r"<\s*(table|html)", text[:4000], re.IGNORECASE):
        return "HTML_XLS", _html_rows(text)
    if lower.endswith((".csv", ".txt")) or "," in text[:2000] or "\t" in text[:2000]:
        dialect = "excel-tab" if text[:2000].count("\t") > text[:2000].count(",") else "excel"
        return "CSV", [list(r) for r in csv.reader(io.StringIO(text), dialect=dialect)]
    raise StatementUnreadable("The file is not an Excel, CSV or PDF statement.")


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace")


class _Table(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._row is not None and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def _html_rows(text: str) -> list[list[Any]]:
    parser = _Table()
    parser.feed(text)
    return parser.rows


# --------------------------------------------------------------------------- PDF

@dataclass
class _Line:
    page: int
    top: float
    words: list[dict[str, Any]]

    @property
    def text(self) -> str:
        return " ".join(w["text"] for w in self.words)


# A page's own footer, below its last transaction (HDFC: "Contents of this statement will be
# considered correct if no error is reported within 30 days of receipt of statement", the
# branch GSTN, "Registered Office Address: HDFC Bank House, Senapati Bapat Marg, Lower Parel");
# read as the last transaction's narration until 2026-11-30 -- the remitter's name lost under it.
_PAGE_FOOTER = re.compile(r"WILL BE CONSIDERED CORRECT|CONTENTS OF THIS STATEMENT|ADDRESS ON THIS STATEMENT|"
                          r"BRANCH GSTN|GSTIN NUMBER DETAILS|REGISTERED OFFICE|HDFC BANK HOUSE", re.IGNORECASE)
_BANK_NAME_LINE = re.compile(r"^\W*[A-Z .&]*\bBANK (LTD|LIMITED)\W*$", re.IGNORECASE)
_STORED_FOOTER = re.compile(r"\s*(\bLIMITED\s+)?\bthis statement will be considered.*$|"
                            r"\s*(OF)?\s*RECEIPT\s*OF\s*STATEMENT.*$", re.IGNORECASE | re.DOTALL)


def without_page_footer(value: Any) -> str:
    """A narration or reference as read before the page-footer fix, with the footer text cut
    off (it was always appended after the transaction's own words)."""
    return _STORED_FOOTER.sub("", str(value or "")).strip()


_FOOTER = re.compile(r"TRANSACTION TOTAL|STATEMENT SUMMARY|CLOSING BALANCE|END OF REPORT|END OF STATEMENT|"
                     r"CHEQUE RETURN DETAILS|\*{3,} ?END|TOTAL\s+DR/CR", re.IGNORECASE)


def _pdf_lines(pdf: Any) -> list[_Line]:
    out: list[_Line] = []
    for number, page in enumerate(pdf.pages, start=1):
        # Some banks print each character twice (a bold effect): drop the copies.
        page = page.dedupe_chars() if hasattr(page, "dedupe_chars") else page
        words = page.extract_words(x_tolerance=1.5, y_tolerance=2, keep_blank_chars=False)
        words.sort(key=lambda w: (round(w["top"]), w["x0"]))
        current: list[dict[str, Any]] = []
        top = None
        for w in words:
            if top is None or abs(w["top"] - top) > 2.5:
                if current:
                    out.append(_Line(number, top or 0.0, sorted(current, key=lambda x: x["x0"])))
                current, top = [w], w["top"]
            else:
                current.append(w)
        if current:
            out.append(_Line(number, top or 0.0, sorted(current, key=lambda x: x["x0"])))
    return out


def _is_money(word: str) -> bool:
    return bool(_MONEY.match(word.strip()))


def _pdf_header(lines: list[_Line]) -> dict[str, tuple[float, float]] | None:
    """The transaction table's columns, from its header line(s): name -> (x0, x1)."""
    for i, line in enumerate(lines):
        text = line.text.upper()
        if not re.search(r"\b(DATE|DT)\b", text):
            continue
        if not re.search(r"PARTICULARS|NARRATION|DESCRIPTION|DETAILS|REMARKS", text):
            continue
        if not re.search(r"DEBIT|WITHDRAWAL|CREDIT|DEPOSIT|AMOUNT|BALANCE", text):
            continue
        cols: dict[str, tuple[float, float]] = {}
        for w in line.words:
            word = re.sub(r"[^A-Z./]", "", w["text"].upper())
            key = None
            if word.startswith(("PARTICULAR", "NARRATION", "DESCRIPTION", "DETAILS", "REMARKS")):
                key = "narration"
            elif word.startswith(("CHQ", "CHEQUE", "REF", "INSTRUMENT")):
                key = "reference"
            elif word.startswith(("DEBIT", "WITHDRAWAL")):
                key = "debit"
            elif word.startswith(("CREDIT", "DEPOSIT")):
                key = "credit"
            elif word.startswith(("BALANCE", "CLOSING")):
                key = "balance"
            elif word.startswith("BRANCH"):
                key = "branch"
            if key and key not in cols:
                cols[key] = (w["x0"], w["x1"])
        if "narration" in cols:
            left = [w["x1"] for w in line.words if w["x1"] < cols["narration"][0]]
            out = {"__line__": (float(i), float(line.page)), **cols}
            if left:
                out["__left__"] = (max(left) + 2, 0.0)
            return out
    return None


def _first_money_after(lines: list[_Line], pattern: str) -> Decimal | None:
    for i, line in enumerate(lines):
        upper = line.text.upper()
        found = re.search(pattern, upper)
        if not found:
            continue
        tail = upper[found.end():]
        for token in tail.split():
            if _is_money(token):
                return parse_money(token)[0]
        if i + 1 < len(lines):
            # the label row of a summary table, the figures on the next line, same column
            label_x = next((w["x0"] for w in line.words if re.search(pattern.split("\\s")[0], w["text"].upper())), None)
            below = [w for w in lines[i + 1].words if _is_money(w["text"])]
            if below:
                if label_x is not None:
                    below.sort(key=lambda w: abs(w["x0"] - label_x))
                return parse_money(below[0]["text"])[0]
    return None


def _narration_range(header: dict[str, tuple[float, float]]) -> tuple[float, float]:
    # The narration column starts just after the column to its left (its label is often
    # centred over the column: HDFC's "Narration" sits well right of the text's start).
    x0 = header.get("__left__", (header["narration"][0] - 4, 0.0))[0]
    rights = [v[0] for k, v in header.items()
              if k not in ("narration", "__line__", "__left__") and v[0] > header["narration"][0]]
    x1 = min(rights) - 2 if rights else 10_000.0
    return x0, x1


def statement_from_pdf(data: bytes, file_name: str) -> Statement:
    import pdfplumber

    try:
        pdf = pdfplumber.open(io.BytesIO(data))
    except Exception as exc:
        raise StatementUnreadable("The PDF could not be opened (is it password protected?).") from exc
    with pdf:
        if not pdf.pages:
            raise StatementUnreadable("The PDF has no pages.")
        lines = _pdf_lines(pdf)
    if sum(len(line.words) for line in lines) < 20:
        raise ScannedPdf("This PDF has no readable text (a scan or photo). Upload the bank's downloaded "
                         "PDF or Excel statement instead.")
    header = _pdf_header(lines)
    if header is None:
        raise StatementUnreadable("No transaction table was found in this PDF (no header row with the date, "
                                  "particulars / narration and the amounts).")
    head_end = int(header["__line__"][0])
    head_text = "\n".join(line.text for line in lines[:head_end])
    whole_text = "\n".join(line.text for line in lines)
    bank, ifsc = bank_from_text(head_text or whole_text, file_name)
    period = period_from_text(head_text or whole_text)
    statement = Statement(
        file_format="PDF", bank_name=bank, account_number=account_from_text(head_text),
        account_holder=holder_from_lines([line.text for line in lines[:head_end]]), ifsc=ifsc,
        period_from=period[0], period_to=period[1],
        opening_balance=_first_money_after(lines, r"OPENING\s*BAL(?:ANCE)?"),
        closing_balance=None,
    )
    nx0, nx1 = _narration_range(header)
    ref_range = None
    if "reference" in header:
        rx0 = header["reference"][0] - 6
        rights = [v[0] for k, v in header.items()
                  if k not in ("__line__", "__left__") and v[0] > header["reference"][0] + 1]
        ref_range = (rx0, min(rights) - 2 if rights else 10_000.0)

    # Lines of the table: after each page's header (a page with none continues the
    # table from its top), up to the statement's totals.
    header_pages: dict[int, int] = {}
    for i, line in enumerate(lines):
        upper = line.text.upper()
        if line.page not in header_pages and re.search(r"\b(DATE|DT)\b", upper) \
                and re.search(r"PARTICULARS|NARRATION|DESCRIPTION|DETAILS|REMARKS", upper) \
                and re.search(r"DEBIT|WITHDRAWAL|CREDIT|DEPOSIT|BALANCE", upper):
            header_pages[line.page] = i
    blocks: list[list[_Line]] = []
    stopped = False
    footer_page = None
    for i, line in enumerate(lines):
        if stopped:
            break
        if line.page == footer_page:
            continue  # the rest of a page below its footer
        if _PAGE_FOOTER.search(line.text):
            if not (blocks and blocks[-1][-1].page == line.page):
                continue  # such words above the page's transactions: that line only
            footer_page = line.page
            # the bank's name heading the footer ("HDFC BANK LIMITED")
            if blocks and len(blocks[-1]) > 1 and blocks[-1][-1].page == line.page \
                    and _BANK_NAME_LINE.match(blocks[-1][-1].text):
                blocks[-1].pop()
            continue
        start = header_pages.get(line.page)
        if start is not None and i <= start + 2 and (i <= start or _is_header_continuation(line)):
            continue
        if start is None and line.page < lines[head_end].page:
            continue
        upper = line.text.upper()
        if _FOOTER.search(upper):
            closing = _money_on_line(line, r"CLOSING\s*BAL(?:ANCE)?")
            if closing is not None:
                statement.closing_balance = closing
            totals = [parse_money(w["text"])[0] for w in line.words if _is_money(w["text"])]
            if re.search(r"TRANSACTION TOTAL|TOTAL\s+DR/CR", upper):
                if len(totals) < 2 and blocks and len(blocks[-1]) == 1 and not any(
                        _DATE_TOKEN.match(w["text"]) for w in blocks[-1][0].words):
                    # The totals' figures printed on the line above their label
                    # (Axis, when the branch name wraps): not a transaction.
                    totals = [parse_money(w["text"])[0] for w in blocks.pop()[0].words if _is_money(w["text"])]
                if len(totals) >= 2:
                    statement.printed_debit_total, statement.printed_credit_total = totals[0], totals[1]
            if re.search(r"TRANSACTION TOTAL|STATEMENT SUMMARY|END OF|CHEQUE RETURN", upper):
                stopped = True
            continue
        if re.search(r"^PAGE\s*(NO)?\.?\s*:?\s*\d+|GENERATED (ON|BY)|THIS IS A (SYSTEM|COMPUTER)", upper):
            continue
        monies = [w for w in line.words if _is_money(w["text"]) and w["x0"] > nx1 - 2]
        if monies:
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line)
    if statement.closing_balance is None:
        statement.closing_balance = _summary_closing(lines)
    # HDFC's summary prints the totals under its labels.
    summary_debits = _summary_figure(lines, "DEBITS")
    summary_credits = _summary_figure(lines, "CREDITS")
    if statement.printed_credit_total is None and summary_credits is not None:
        statement.printed_credit_total = summary_credits
    if statement.printed_debit_total is None and summary_debits is not None:
        statement.printed_debit_total = summary_debits

    previous = statement.opening_balance
    for block in blocks:
        if len(statement.transactions) >= MAX_TRANSACTIONS:
            break
        first = block[0]
        figures = [w for w in first.words if _is_money(w["text"]) and w["x0"] > nx1 - 2]
        values = [(parse_money(w["text"]), w) for w in figures]
        narration = " ".join(
            w["text"] for line in block for w in line.words
            if w["x0"] >= nx0 and w["x1"] <= nx1 + 2 and not _is_money(w["text"])
        )
        narration = re.sub(r"\s+", " ", narration).strip()
        dates = [parse_date(w["text"]) for line in block for w in line.words
                 if w["x1"] < nx0 + 2 and _DATE_TOKEN.match(w["text"])]
        dates += [parse_date(w["text"]) for line in block for w in line.words
                  if w["x0"] >= nx0 and _DATE_TOKEN.match(w["text"]) and not dates]
        dates = [d for d in dates if d]
        if len(values) == 1:
            # A balance alone: the opening balance (or a brought-forward line).
            balance = values[0][0][0]
            if balance is not None and ("OPENING" in narration.upper() or previous is None
                                        or "FORWARD" in narration.upper()):
                if statement.opening_balance is None:
                    statement.opening_balance = balance
                previous = balance
            continue
        nonzero = [(v, w) for v, w in values if v[0]]
        if len(nonzero) < 2:
            continue
        (balance, balance_side), _ = nonzero[-1]
        if balance_side == DEBIT and balance is not None:
            balance = -balance
        amount_entries = nonzero[:-1]
        amount = amount_entries[-1][0][0]
        direction = None
        if previous is not None and amount is not None and balance is not None:
            if abs(previous + amount - balance) < Decimal("0.01"):
                direction = CREDIT
            elif abs(previous - amount - balance) < Decimal("0.01"):
                direction = DEBIT
        if direction is None and amount is not None:
            direction = _side_by_column(amount_entries[-1][1], header)
            if previous is not None:
                statement.balance_breaks += 1
        if amount is None or direction is None:
            continue
        reference = None
        if ref_range is not None:
            refs = [w["text"] for line in block for w in line.words
                    if w["x0"] >= ref_range[0] and w["x1"] <= ref_range[1] + 4 and not _is_money(w["text"])
                    and not _DATE_TOKEN.match(w["text"])]
            reference = _clean_ref("".join(refs)) if refs else None
        cheque = reference if reference and reference.isdigit() and len(reference) <= 10 else None
        statement.transactions.append(Transaction(
            txn_date=dates[0] if dates else None, value_date=dates[1] if len(dates) > 1 else (dates[0] if dates else None),
            narration=narration[:1000], reference=None if cheque else reference, cheque_number=cheque,
            amount=amount, direction=direction, balance=balance,
        ))
        previous = balance
    if not statement.transactions:
        raise StatementUnreadable("No transactions could be read from this PDF.")
    if statement.closing_balance is None:
        statement.closing_balance = statement.transactions[-1].balance
    _finish(statement)
    return statement


def _money_on_line(line: _Line, pattern: str) -> Decimal | None:
    found = re.search(pattern, line.text.upper())
    if not found:
        return None
    for token in line.text.upper()[found.end():].split():
        if _is_money(token):
            return parse_money(token)[0]
    return None


def _summary_closing(lines: list[_Line]) -> Decimal | None:
    """The closing balance a summary table prints under its label (HDFC: "Opening
    Balance ... Closing Bal" with the figures on the next line)."""
    for i, line in enumerate(lines):
        upper = line.text.upper()
        if "OPENING" not in upper or "CLOSING" not in upper or i + 1 >= len(lines):
            continue
        if any(_is_money(w["text"]) for w in line.words):
            continue
        below = [w for w in lines[i + 1].words if _is_money(w["text"])]
        if below:
            return parse_money(below[-1]["text"])[0]
    return None


def _is_header_continuation(line: _Line) -> bool:
    text = line.text.upper()
    return bool(re.search(r"\(DD/MM/YYYY\)|AMOUNT\(INR\)|^DATE\b|NUMBER$|\(INR\)", text)) and not any(
        _is_money(w["text"]) for w in line.words)


def _summary_figure(lines: list[_Line], label: str) -> Decimal | None:
    for i, line in enumerate(lines):
        labels = [w for w in line.words if w["text"].upper() == label]
        if not labels or i + 1 >= len(lines):
            continue
        anchor = labels[0]
        centre = (anchor["x0"] + anchor["x1"]) / 2
        below = [w for w in lines[i + 1].words if _is_money(w["text"])]
        if below:
            best = min(below, key=lambda w: abs((w["x0"] + w["x1"]) / 2 - centre))
            if abs((best["x0"] + best["x1"]) / 2 - centre) < 60:
                return parse_money(best["text"])[0]
    return None


def _side_by_column(word: dict[str, Any], header: dict[str, tuple[float, float]]) -> str | None:
    """Only when the balance cannot say: the nearer of the debit / credit headers."""
    centre = (word["x0"] + word["x1"]) / 2
    options = [(abs(centre - (v[0] + v[1]) / 2), k) for k, v in header.items() if k in ("debit", "credit")]
    if not options:
        return None
    return CREDIT if min(options)[1] == "credit" else DEBIT


# --------------------------------------------------------------------------- entry point

# --------------------------------------------------------------------------- whole workbooks

MAX_WORKBOOK_ROWS = 400_000


def _swapped(value: date) -> date | None:
    """The date with day and month exchanged, when that is a date (day 12 or less)."""
    if value.day > 12 or value.day == value.month:
        return None
    try:
        return value.replace(month=value.day, day=value.month)
    except ValueError:
        return None


def _row_date(row: list[Any]) -> date | None:
    """The row's date: a date cell, or a date typed as text ("25-05-2023" -- Excel leaves a
    day-first date it cannot read as a date as text)."""
    for cell in row[:4]:
        if isinstance(cell, datetime):
            return cell.date()
        if isinstance(cell, date):
            return cell
        if isinstance(cell, str) and re.match(r"\s*\d{1,4}[-/.]\w{1,3}[-/.]\d{2,4}\s*$", cell):
            parsed = parse_date(cell)
            if parsed is not None:
                return parsed
    return None


def repaired_dates(dates: list[date | None]) -> list[date | None]:
    """Dates typed day-first but stored by Excel month-first (2026-11-01 for 11 Jan 2026; a
    dealership's own workbook, 2026-12-01), put right: a date of day 12 or less that falls
    outside its neighbours, where the exchanged date falls between them, is the exchanged date.
    The neighbours are the nearest dates whose day is above 12 -- those cannot be exchanged."""
    out = list(dates)
    fixed_points = [i for i, d in enumerate(dates) if d is not None and d.day > 12]
    if not fixed_points:
        return out
    k = 0
    for i, value in enumerate(dates):
        if value is None or value.day > 12:
            continue
        while k < len(fixed_points) and fixed_points[k] < i:
            k += 1
        before = dates[fixed_points[k - 1]] if k > 0 else None
        after = dates[fixed_points[k]] if k < len(fixed_points) else None
        bounds = [d for d in (before, after) if d is not None]
        low, high = min(bounds), max(bounds)
        if before is None or after is None:
            low, high = low - timedelta(days=40), high + timedelta(days=40)
        swapped = _swapped(value)
        if swapped is not None and not low <= value <= high and low <= swapped <= high:
            out[i] = swapped
    return out


def _candidates(day: date, kind: str | None, today: date) -> list[tuple[date, int]]:
    """The readings a row's date can have, each with its cost: as stored; day and month
    exchanged when Excel stored it (a CELL date of day 12 or less); and, for a date after
    today -- a year typed wrong ("13-10-2027" on an SBI export, 2026-12-19) -- the same day
    and month in this year or the last."""
    out: list[tuple[date, int]] = [(day, 0)]
    if kind != "TEXT":
        other = _swapped(day)
        if other is not None:
            out.append((other, 0))
    late = today + timedelta(days=1)
    for value, _ in list(out):
        if value > late:
            for year in (today.year, today.year - 1):
                try:
                    moved = value.replace(year=year)
                except ValueError:
                    continue
                if moved <= late:
                    out.append((moved, 50))
    kept = [(v, c) for v, c in out if v <= late]
    return kept or [(v, c + 10_000) for v, c in out]


def _fit(cands: list[list[tuple[date, int]]]) -> tuple[float, list[date]]:
    """The readings, one a row, that run in date order with the smoothest steps: a step back
    costs a great deal, a step forward its square in days, up to a month (a statement moves
    day by day)."""
    INF = float("inf")
    cost = [float(c) for _, c in cands[0]]
    back: list[list[int]] = []
    for i in range(1, len(cands)):
        prev = cands[i - 1]
        row_cost, row_back = [], []
        for value, own in cands[i]:
            best, arg = INF, 0
            for j, (pv, _) in enumerate(prev):
                gap = (value - pv).days
                # A step forward costs its square up to a month: past that, a gap is a gap however
                # long (an account quiet for weeks, or rows left from another year), and the short
                # steps around it decide the reading.
                step = min(gap, 31) ** 2 if gap >= 0 else 10_000_000 + min(-gap, 400) ** 2
                total = cost[j] + step
                if total < best:
                    best, arg = total, j
            row_cost.append(best + own)
            row_back.append(arg)
        cost = row_cost
        back.append(row_back)
    at = min(range(len(cost)), key=lambda k: cost[k])
    total = cost[at]
    picked = [at]
    for row_back in reversed(back):
        at = row_back[at]
        picked.append(at)
    picked.reverse()
    return total, [cands[i][k][0] for i, k in enumerate(picked)]


def resolve_dates(transactions: list[Transaction], today: date | None = None) -> int:
    """Every row's date read right, over the whole sheet and before any cut-off (2026-12-19:
    thirteen Utkal exports). Excel stores a day-first date it can read with day and month
    exchanged (a date of day 12 or less) and leaves the others as text; sheets mix the two,
    and some parts are stored right. A statement runs in date order (oldest first, or newest
    first), so of a row's readings (``_candidates``) the one that keeps the run in order is
    taken -- worked out for the whole sheet at once (``_fit``), both ways round. Returns how
    many dates were changed."""
    today = today or date.today()  # noqa: DTZ011 -- a calendar day; callers pass the tenant's
    rows = [t for t in transactions if t.txn_date is not None]
    if not rows:
        return 0
    cands = [_candidates(t.txn_date, t.raw.get("date_kind"), today) for t in rows]
    forward = _fit(cands)
    backward = _fit(cands[::-1])
    picked = forward[1] if forward[0] <= backward[0] else backward[1][::-1]
    changed = 0
    for t, day in zip(rows, picked):
        if day == t.txn_date:
            continue
        old = t.txn_date
        if t.value_date is not None:
            if t.value_date == old:
                t.value_date = day
            else:
                readings = [v for v, _ in _candidates(t.value_date, t.raw.get("value_kind"), today)]
                t.value_date = min(readings, key=lambda v: abs((v - day).days))
        t.txn_date = day
        changed += 1
    return changed


def repair_swapped_dates(transactions: list[Transaction]) -> int:
    """repaired_dates on a statement's transactions (the value date with its transaction
    date). Returns how many were put right."""
    fixed = repaired_dates([t.txn_date for t in transactions])
    repaired = 0
    for t, day in zip(transactions, fixed):
        if day is None or day == t.txn_date:
            continue
        if t.value_date == t.txn_date:
            t.value_date = day
        elif t.value_date is not None and (other := _swapped(t.value_date)) is not None \
                and abs((other - day).days) < abs((t.value_date - day).days):
            t.value_date = other
        t.txn_date = day
        repaired += 1
    return repaired


def _excel_sheets(data: bytes) -> list[tuple[str, list[list[Any]]]]:
    """Every sheet of an .xlsx workbook that holds a transaction table, read whole."""
    from openpyxl import load_workbook

    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise StatementUnreadable("The file could not be read as an Excel workbook.") from exc
    try:
        out, total = [], 0
        for sheet in workbook.worksheets:
            rows = []
            for row in sheet.iter_rows(values_only=True):
                # A sheet formatted to its last row (HDFC: a million rows, 2026-12-19) holds
                # mostly blank rows: they are not rows of the statement.
                if not any(c is not None and c != "" for c in row):
                    continue
                rows.append(list(row))
                total += 1
                if total > MAX_WORKBOOK_ROWS:
                    raise StatementUnreadable("The workbook has more than 4 lakh rows; upload the months needed.")
            if _find_header(rows[:80])[0] is not None or infer_columns(rows)[0] is not None:
                out.append((sheet.title, rows))
        return out
    finally:
        workbook.close()


def read_statements(data: bytes, file_name: str, since: date | None = None,
                    today: date | None = None) -> list[Statement]:
    """Every account statement in the file. A workbook with a transaction table on several
    sheets (one sheet an account, as a dealership keeps its accounts) is one statement a sheet,
    the sheet's name its account when none is printed. With ``since``, rows dated before it are
    left out (they cannot be any receipt's). Day and month exchanged by Excel are put right."""
    if data[:5] == b"%PDF-" or file_name.lower().endswith(".pdf") or data[:2] != b"PK":
        statements = [read_statement(data, file_name)]
        named = False
        title_of: dict[int, str] = {}
    else:
        sheets = _excel_sheets(data)
        if not sheets:
            raise StatementUnreadable(
                "No transaction table was found: a bank statement has a header row naming the date, the narration "
                "(description / particulars) and the amounts (debit / credit, or an amount with Cr/Dr).")
        named = len(sheets) > 1
        statements = []
        title_of = {}
        for title, rows in sheets:
            try:
                statement = statement_from_rows("XLSX", rows, f"{title} {file_name}" if named else file_name,
                                                limit=None)
            except StatementUnreadable:
                if named:
                    continue
                raise
            if named:
                statement.notes.append(f"Sheet {title}")
                title_of[id(statement)] = title
            statements.append(statement)
    for statement in statements:
        repaired = resolve_dates(statement.transactions, today)
        left_out = 0
        if since is not None:
            kept = [t for t in statement.transactions if t.txn_date is None or t.txn_date >= since]
            left_out = len(statement.transactions) - len(kept)
            statement.transactions = kept
        if len(statement.transactions) > MAX_TRANSACTIONS:
            raise StatementUnreadable(
                f"The statement has {len(statement.transactions)} transactions from the first day it is checked "
                f"from; upload it in parts of at most {MAX_TRANSACTIONS}.")
        # The period is the transactions' own: a header's "Start Date" can be another export's.
        dates = [t.txn_date for t in statement.transactions if t.txn_date]
        statement.period_from, statement.period_to = (min(dates), max(dates)) if dates else (None, None)
        if repaired:
            statement.notes.append(f"{repaired} dates put right (day and month exchanged by Excel, or a year typed "
                                   "wrong)")
        if left_out:
            statement.notes.append(f"{left_out} rows dated before {since:%d %b %Y} not kept")
        _name_account(statement, title_of.get(id(statement)) if named else None, file_name)
    return [s for s in statements if s.transactions]


def account_key(value: str | None) -> str | None:
    """An account's printed number as one key: no spaces, no leading zeros (SBI prints
    00000041318716554 for 41318716554)."""
    if not value:
        return None
    text = re.sub(r"\s+", "", str(value)).upper()
    return text.lstrip("0") or text if text.isdigit() else text


def _name_account(statement: Statement, sheet_title: str | None, file_name: str) -> None:
    """Every statement names its account, so that a dealership's several accounts at one bank
    (SBI: three to five, 2026-12-19) are kept apart: the number the statement prints; else
    the sheet's name in a workbook of accounts ("SBI-788"); else the file's own name when it
    carries the account's digits ("SBI-6666.xlsx")."""
    statement.account_number = account_key(statement.account_number)
    if statement.account_number:
        return
    stem = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", (sheet_title or file_name or "").strip())
    if re.search(r"[0-9]{2,}", stem):
        statement.account_number = re.sub(r"\s+", "-", stem.strip(" -_"))[:40]
        statement.notes.append("Account named from the " + ("sheet" if sheet_title else "file") + " name")


def read_statement(data: bytes, file_name: str) -> Statement:
    """Any supported statement file -> Statement. Raises StatementUnreadable / ScannedPdf."""
    if data[:5] == b"%PDF-" or file_name.lower().endswith(".pdf"):
        return statement_from_pdf(data, file_name)
    file_format, rows = read_excel_rows(data, file_name)
    return statement_from_rows(file_format, rows, file_name)


__all__ = [
    "CREDIT",
    "DEBIT",
    "ScannedPdf",
    "Statement",
    "StatementUnreadable",
    "Transaction",
    "account_key",
    "bank_from_text",
    "infer_columns",
    "parse_date",
    "parse_money",
    "read_statement",
    "read_statements",
    "references_in",
    "repair_swapped_dates",
    "resolve_dates",
]
