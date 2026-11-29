"""Read-only: the NDC forms read with no net value against their own figures and the money on
file; the NDCs whose payment rows do not give their Total Receipts; the PC's insurance answers
against what the documents show. Counts,
type names and printed row words from a fixed vocabulary only (every other word is printed as *);
no customer details, no references."""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from decimal import Decimal

from sqlalchemy import create_engine, text

from audit_core import uc03_p2_audit_rules as rules
from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import (
    KIND_FORM,
    _amount,
    _copy_day,
    combine_statements,
    line_rows,
    load_ledger_documents,
    read_statement,
    statement_kind,
)
from audit_core.uc03_statement_totals import discounts_after_net_value

T = "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572"
engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})
ZERO = Decimal(0)
VOCAB = frozenset(re.findall(r"\S+", """CASH BONUS DEALER DISCOUNT DISC CR DR CREDIT NOTE OFFER SCHEME BENEFIT MR NO RECEIVED PAID
DEPOSIT DEPOSITED BANK ADVANCE BY CHEQUE ONLINE UPI NEFT RTGS AMOUNT AMT PAYMENT BOOKING DOWN BALANCE MARGIN MONEY RECEIPT
RECEIPTS DATE LOYALTY EXCHANGE CORPORATE OTHER ADDITIONAL CONSUMER SPECIAL SUPPORT INSURANCE ACCESSORIES ACCESSORY RTO TCS EW
RSA FASTAG REGISTRATION TAX ROAD EXTENDED WARRANTY TRANSFER IMPS CARD SHORTAGE SHORT EXCESS REFUND ADJUSTMENT JOURNAL DEBIT
TOTAL GRAND NET VALUE PRICE FINANCE FINANCER D/O DO OF THE IF ANY OTHERS MISC CHARGES CHARGE HANDLING LOGISTIC TEMP PERMIT
FITNESS VLTD GST CESS HYPOTHECATION INCENTIVE CLAIM SCRAPPAGE COD KIT FREE TO FROM AND ON FOR A/C DETAILS IN PAY VEHICLE OLD
LESS ADD FEE FEES RECEIVABLE PAYABLE EX SHOWROOM SHOW ROOM INVOICE DUE COST GROSS FINAL SUB CUSTOMER LEDGER ACCOUNT STATEMENT
OPENING CLOSING SALES SALE PURCHASE VOUCHER PARTICULARS BILL TRADE DELIVERY ORDER LOAN DISBURSEMENT DP EMI ONROAD AMOUNTS"""))


def j(value):
    return json.dumps(value, default=str, sort_keys=True)


def dec(value) -> Decimal:
    try:
        return Decimal(str(value)) if value not in (None, "") else ZERO
    except Exception:  # noqa: BLE001
        return ZERO


def mask(label: str) -> str:
    out: list[str] = []
    for word in re.sub(r"[^A-Z/ ]", " ", label.upper()).split():
        word = word if word in VOCAB else "*"
        if not (word == "*" and out and out[-1] == "*"):
            out.append(word)
    return " ".join(out)[:44]


def near(a: Decimal, b: Decimal, by: int = 100) -> bool:
    return abs(a - b) <= by


def band(gap: Decimal) -> str:
    return "short by Rs 100 or more" if gap <= -100 else "over" if gap > 1 else "agrees"


with engine.connect() as c:
    c.execute(text("SET TRANSACTION READ ONLY"))
    set_tenant_context(c, T)
    rows = c.execute(text("""
        SELECT g.journey_id, split_part(d.dealer_name, ' ', 1) AS dealer, g.details
        FROM auditcore.p2_stage_gate_state g
        JOIN auditcore.journeys j ON j.tenant_id=g.tenant_id AND j.journey_id=g.journey_id
        JOIN auditcore.dealers d ON d.tenant_id=j.tenant_id AND d.dealer_id=j.dealer_id
        WHERE g.tenant_id=:t AND g.stage_code='DELIVERY' AND g.gate_key='MONEY_EQUALS_BILLED'
          AND COALESCE(g.details->>'state', '') <> 'NOT_A_DELIVERY'
        ORDER BY md5(CAST(g.journey_id AS text))"""), {"t": T}).mappings().all()
    no_total = [r for r in rows if "no net value" in str((r["details"] or {}).get("reason") or "")]
    print("Diagnose NDCs compared with nothing (no net value):", len(no_total), j(Counter(r["dealer"] for r in no_total)))
    standing, others, values, fits, would = Counter(), Counter(), Counter(), Counter(), Counter()
    days = ("invoice_date", "delivery_date", "period_to")
    for row in no_total:
        dealer = row["dealer"]
        try:
            with c.begin_nested():
                documents = load_ledger_documents(c, tenant_id=T, journey_id=row["journey_id"])
                parsed = [(d, line_rows(d["fields"].get("line_items"))) for d in documents]
                forms = [(d, lines) for d, lines in parsed if statement_kind(lines) == KIND_FORM]
                read, copies = combine_statements(forms)
                if read is None or copies.primary is None:
                    standing[f"{dealer} / no form stands"] += 1
                    continue
                primary = copies.primary
                used = {id(d) for d in copies.used}
                own = read_statement({id(d): lines for d, lines in forms}[id(primary)])
                standing[f"{dealer} / standing copy: {'full' if 'ex_showroom_price' in own.components else 'a page'}, "
                         f"{len(forms)} form(s) on file, payment rows {'yes' if own.receipts else 'no'}"] += 1
                primary_day = _copy_day(primary["fields"], days)
                found = []
                for document, lines in parsed:
                    if document is primary:
                        continue
                    net = _amount(document["fields"].get("net_value"))
                    if net in (None, ZERO) or net < 0:
                        continue
                    kind = statement_kind(lines)
                    its = read_statement(lines) if kind == KIND_FORM else None
                    day = _copy_day(document["fields"], days)
                    when = ("no date on one of them" if day is None or primary_day is None else
                            "same day" if day == primary_day else "older" if day < primary_day else "newer")
                    full = bool(its) and "ex_showroom_price" in its.components
                    others[f"{dealer} / net value on a {kind} copy, {'full' if full else 'a page'}, "
                           f"{'in use' if id(document) in used else 'not in use'}, {when} than the standing copy"] += 1
                    found.append(net)
                distinct = sorted({int(n) for n in found})
                values[f"{dealer} / other copies print {len(distinct)} different net value(s)"] += 1
                if len(distinct) != 1:
                    continue
                net = Decimal(distinct[0])
                after = discounts_after_net_value(primary["fields"], read, net) if read.discounts else None
                charges = sum(read.components.values(), ZERO)
                old = read.old_vehicle_value or ZERO
                agrees = (after is not None and after["shownBy"] == "NET_VALUE") or (
                    not read.discounts and any(abs(net - charges + o) <= 10 for o in {ZERO, old}))
                fits[f"{dealer} / the standing reading's charges {'give' if agrees else 'do NOT give'} that net value"] += 1
                facts = rules._Facts(c, T, row["journey_id"])
                on_file = dec(facts.money.get("total"))
                billed = net - (after["amount"] if after else ZERO)
                gap = on_file - billed
                would[f"{dealer} / charges {'give' if agrees else 'do not give'} it / money on file "
                      + ("short by Rs 100 or more" if gap <= -100 else "over" if gap > 1 else "agrees")] += 1
        except Exception as error:  # noqa: BLE001
            standing[f"error {type(error).__name__}"] += 1
    print("Diagnose no net value, the standing copy:", j(dict(sorted(standing.items()))))
    print("Diagnose no net value, a net value on another copy:", j(dict(sorted(others.items()))))
    print("Diagnose no net value, how many values:", j(dict(sorted(values.items()))))
    print("Diagnose no net value, against the standing reading:", j(dict(sorted(fits.items()))))
    print("Diagnose no net value, if that net value were compared:", j(dict(sorted(would.items()))))
