"""Read-only: the deliveries still short of the NDC after PR #983, each set against the NDC's own
payments, the receipts on file and the loan; and the NDC forms read with no net value. Counts,
type names and printed row words from a fixed vocabulary only (every other word is printed as *);
no customer details, no references."""
from __future__ import annotations

import json
import os
import re
import time
from collections import Counter
from decimal import Decimal

from sqlalchemy import create_engine, text

from audit_core import uc03_p2_audit_rules as rules
from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import (
    KIND_FORM,
    _amount,
    _label,
    _side_amount,
    combine_statements,
    line_rows,
    load_ledger_documents,
    statement_kind,
)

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

    # 1. the forms read with no net value (never compared)
    no_total = [r for r in rows if "no net value" in str((r["details"] or {}).get("reason") or "")]
    print("Diagnose NDCs read with no net value or Total Receipts:", len(no_total), j(Counter(r["dealer"] for r in no_total)))
    keys, labels, kinds, copies_n = Counter(), Counter(), Counter(), Counter()
    for row in no_total:
        documents = load_ledger_documents(c, tenant_id=T, journey_id=row["journey_id"])
        copies_n[f"{row['dealer']} / {len(documents)} NDC document(s)"] += 1
        for document in documents:
            lines = line_rows(document["fields"].get("line_items"))
            kinds[f"{row['dealer']} / {statement_kind(lines)}"] += 1
            for key, value in document["fields"].items():
                if key != "line_items" and _amount(value) not in (None, ZERO):
                    keys[f"{row['dealer']} / {key}"] += 1
            if statement_kind(lines) == KIND_FORM:
                for line in lines:
                    side = _side_amount(line)
                    if side:
                        labels[f"{mask(_label(line.get('particulars_raw')))} / {side[0]}"] += 1
    print("Diagnose no net value, documents:", j(copies_n), j(kinds))
    print("Diagnose no net value, printed figures read:", j(dict(keys.most_common(40))))
    print("Diagnose no net value, row words:", j(dict(labels.most_common(70))))

    # 2. the deliveries still short, against the NDC's payments, the receipts on file and the loan
    short = [r for r in rows if (r["details"] or {}).get("state") in ("FAIL", "SKIPPED")
             and "difference" in (r["details"] or {}) and dec(r["details"]["difference"]) <= -100]
    print("Diagnose deliveries short by Rs 100 or more (stored):", len(short), j(Counter(r["dealer"] for r in short)))
    klass, loans, sizes, no_receipt_rows, held_for = Counter(), Counter(), Counter(), Counter(), Counter()
    started, done = time.monotonic(), 0
    for row in short:
        if time.monotonic() - started > 560:
            break
        dealer = row["dealer"]
        try:
            with c.begin_nested():
                facts = rules._Facts(c, T, row["journey_id"])
                outcome = rules.receipts_equal_invoices(facts, judged_now=True)
                details = outcome.details or {}
                gap = dec(details.get("difference"))
                done += 1
                if "difference" not in details or gap > -100:
                    klass[f"{dealer} / no longer short"] += 1
                    continue
                shortfall = -gap
                check = facts.receipts_check
                money = facts.money
                deal_loan, ndc_loan = dec(money.get("loan")), dec(check.get("loan"))
                status = str(check.get("status"))
                sizes[f"{dealer} / " + ("Rs 100-1,000" if shortfall <= 1000 else "Rs 1,000-10,000" if shortfall <= 10000
                                        else "Rs 10,000-1 lakh" if shortfall <= 100000 else "above Rs 1 lakh")] += 1
                loan_gap = ndc_loan - deal_loan
                if ndc_loan and near(loan_gap, shortfall):
                    why = "the loan the Deal counts is less than the NDC's loan by the shortfall"
                    loans[f"{dealer} / Deal loan {'none' if not deal_loan else 'lower'} / source {money.get('loanSource')}"] += 1
                elif status == "SHORT" and near(dec(check.get("short")), shortfall):
                    why = "the NDC lists payments of exactly the shortfall with no receipt on file"
                elif status == "SHORT":
                    why = "the NDC lists payments with no receipt on file, of another figure"
                elif status == "HELD":
                    why = "the NDC's payment rows cannot be told (held)"
                    held_for[f"{dealer} / {check.get('heldFor')}"] += 1
                elif status == "COVERED":
                    balance = check.get("ndcBalance")
                    if balance is not None and near(dec(balance), shortfall):
                        why = "receipts cover the NDC's payments; the NDC itself shows the shortfall as its balance"
                    else:
                        why = "receipts cover the NDC's payments; the NDC's payments are short of what it bills"
                else:
                    why = f"receipts check {status}"
                klass[f"{dealer} / {why}"] += 1
                if status == "SHORT":
                    forms = [(d, line_rows(d["fields"].get("line_items"))) for d in
                             load_ledger_documents(c, tenant_id=T, journey_id=row["journey_id"])]
                    forms = [(d, lines) for d, lines in forms if statement_kind(lines) == KIND_FORM]
                    read, _ = combine_statements(forms)
                    on_file = sorted(p["amount"] for p in facts.receipts)
                    for line, amount in (read.received if read else []):
                        hit = next((a for a in on_file if abs(a - amount) <= 1), None)
                        if hit is not None:
                            on_file.remove(hit)
                        else:
                            no_receipt_rows[f"{dealer} / {mask(_label(line.get('particulars_raw')))}"] += 1
        except Exception as error:  # noqa: BLE001
            klass[f"error {type(error).__name__}"] += 1
    print("Diagnose short files judged:", done)
    print("Diagnose short, why:", j(dict(sorted(klass.items()))))
    print("Diagnose short, size:", j(dict(sorted(sizes.items()))))
    print("Diagnose short for the loan:", j(loans))
    print("Diagnose short, NDC payments held for:", j(held_for))
    print("Diagnose NDC payment rows with no receipt of that amount on file:", j(dict(no_receipt_rows.most_common(50))))
