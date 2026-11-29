"""Read-only: the NDC forms read with no net value against their own figures and the money on
file; the NDCs whose payment rows do not give their Total Receipts; the PC's insurance answers
against what the documents show. Counts,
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

from audit_core import uc03_insurance_source as insurance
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
from audit_core.uc03_ledger_receipts import _section_copy
from audit_core.uc03_statement_totals import statement_differences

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


def basis_kind(basis: str) -> str:
    for words, kind in (("policy carries the dealer", "dealer's code on the policy"),
                        ("insurance dump", "policy in the dealer's insurance dump"),
                        ("NDC charges the insurance premium", "NDC charges the premium"),
                        ("dealer invoice bills", "dealer invoice bills the premium"),
                        ("insurance row says", "NDC row says own"),
                        ("charges no insurance premium", "NDC read, no premium on it")):
        if words in basis:
            return kind
    return "other"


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

    # 1. the payment rows against the Total Receipts printed, every delivery's NDC
    off, residual, same_row = Counter(), Counter(), Counter()
    started = time.monotonic()
    for row in rows:
        dealer = row["dealer"]
        try:
            forms = [(d, line_rows(d["fields"].get("line_items"))) for d in
                     load_ledger_documents(c, tenant_id=T, journey_id=row["journey_id"])]
            forms = [(d, lines) for d, lines in forms if statement_kind(lines) == KIND_FORM]
            if not forms:
                continue
            picked = _section_copy(forms)
            if picked is None:
                continue
            fields = picked["document"]["fields"]
            differences = statement_differences(fields)
            if differences is None:
                off[f"{dealer} / not judged (rows not read well enough, or no total)"] += 1
                continue
            d = next((x for x in differences if x["total"] == "Total Receipts"), None)
            if _amount(fields.get("total_receipts")) in (None, ZERO):
                off[f"{dealer} / no Total Receipts printed"] += 1
                continue
            if d is None or abs(d["difference"]) <= 100:
                off[f"{dealer} / payment rows give the Total Receipts"] += 1
                continue
            off[f"{dealer} / payment rows do NOT give the Total Receipts"] += 1
            r = d["difference"]  # printed less the rows' nearest sum
            digits = str(abs(int(r))).rstrip("0")
            hits = []
            for line in line_rows(fields.get("line_items")):
                side = _side_amount(line)
                if side and abs(side[1] - abs(r)) <= 1:
                    hits.append(f"{mask(_label(line.get('particulars_raw')))} / {side[0]}")
            if hits:
                kind = "printed MORE than the rows by a row on the page" if r > 0 else "printed LESS than the rows by a row on the page"
                for hit in hits[:2]:
                    same_row[f"{'more' if r > 0 else 'less'}: {hit}"] += 1
            elif abs(r) <= 1000:
                kind = "off by up to Rs 1,000"
            elif len(digits) == 1:
                kind = "off by one digit place (" + ("printed more" if r > 0 else "printed less") + ")"
            else:
                kind = "printed more than the rows, no row of that figure" if r > 0 else "printed less than the rows, no row of that figure"
            residual[f"{dealer} / {kind}"] += 1
        except Exception as error:  # noqa: BLE001
            off[f"error {type(error).__name__}"] += 1
    print("Diagnose payment rows against Total Receipts:", j(dict(sorted(off.items()))), "seconds", int(time.monotonic() - started))
    print("Diagnose where they do not agree:", j(dict(sorted(residual.items()))))
    print("Diagnose the row of the same figure:", j(dict(same_row.most_common(40))))

    # 2. the forms read with no net value: their own figures, and the money on file
    no_total = [r for r in rows if "no net value" in str((r["details"] or {}).get("reason") or "")]
    shape, would, primary_kind = Counter(), Counter(), Counter()
    for row in no_total:
        dealer = row["dealer"]
        try:
            with c.begin_nested():
                documents = load_ledger_documents(c, tenant_id=T, journey_id=row["journey_id"])
                forms = [(d, line_rows(d["fields"].get("line_items"))) for d in documents]
                forms = [(d, lines) for d, lines in forms if statement_kind(lines) == KIND_FORM]
                read, copies = combine_statements(forms)
                if read is None or copies.primary is None:
                    shape[f"{dealer} / no form stands"] += 1
                    continue
                fields = copies.primary["fields"]
                total = _amount(fields.get("total_receipts"))
                other_net = [n for d in documents if d is not copies.primary
                             and (n := _amount(d["fields"].get("net_value"))) not in (None, ZERO)]
                other_total = [n for d in documents if d is not copies.primary
                               and (n := _amount(d["fields"].get("total_receipts"))) not in (None, ZERO)]
                primary_kind[f"{dealer} / standing copy prints Total Receipts: {'yes' if total else 'no'}; another copy prints a net value: "
                             f"{'yes' if other_net else 'no'}; another copy prints Total Receipts: {'yes' if other_total else 'no'}"] += 1
                charges = sum(read.components.values(), ZERO)
                given = sum(read.discounts.values(), ZERO)
                old = read.old_vehicle_value or ZERO
                money_rows = read.receipts
                if not total:
                    continue
                owed = [charges - share - o for share in {ZERO, given} for o in {ZERO, old}]
                rel = []
                if any(abs(total - x) <= 10 for x in owed):
                    rel.append("Total Receipts = the charges less discounts (paid in full)")
                if abs(total - money_rows) <= 10:
                    rel.append("Total Receipts = the payment rows")
                elif given and abs(total - money_rows - given) <= 10:
                    rel.append("Total Receipts = the payment rows + discounts")
                shape[f"{dealer} / {'; '.join(rel) or 'Total Receipts agrees with neither its charges nor its payment rows'}"] += 1
                facts = rules._Facts(c, T, row["journey_id"])
                on_file = dec(facts.money.get("total"))
                inside = given if (given and abs(total - money_rows - given) <= 10) else ZERO
                would[f"{dealer} / money on file against Total Receipts less the discounts in it: {band(on_file - (total - inside))}"] += 1
        except Exception as error:  # noqa: BLE001
            shape[f"error {type(error).__name__}"] += 1
    print("Diagnose no net value, copies:", j(dict(sorted(primary_kind.items()))))
    print("Diagnose no net value, the standing copy's Total Receipts:", j(dict(sorted(shape.items()))))
    print("Diagnose no net value, if compared:", j(dict(sorted(would.items()))))

    # 3. insurance: the PC's answers against what the documents alone show
    answered = c.execute(text("""
        SELECT r.journey_id, r.insurance_source, split_part(d.dealer_name, ' ', 1) AS dealer
        FROM auditcore.insurance_records r
        JOIN auditcore.journeys j ON j.tenant_id=r.tenant_id AND j.journey_id=r.journey_id
        JOIN auditcore.dealers d ON d.tenant_id=j.tenant_id AND d.dealer_id=j.dealer_id
        WHERE r.tenant_id=:t AND r.insurance_source IS NOT NULL
        ORDER BY md5(CAST(r.journey_id AS text))"""), {"t": T}).mappings().all()
    totals = c.execute(text("""
        SELECT count(*) AS records, count(insurance_source) AS pc_answered FROM auditcore.insurance_records
        WHERE tenant_id=:t"""), {"t": T}).mappings().one()
    print("Diagnose insurance records:", j(dict(totals)), "PC answers:", j(Counter(str(r["insurance_source"]) for r in answered)))
    via = c.execute(text("""
        SELECT COALESCE(details->>'via', '?') AS via, count(*) FROM auditcore.p2_activity_events
        WHERE tenant_id=:t AND event_type='INSURANCE_SOURCE_SET' GROUP BY 1"""), {"t": T}).all()
    print("Diagnose insurance answers given through:", j({k: n for k, n in via}))
    open_ask = c.execute(text("""
        SELECT count(*) FROM auditcore.p2_tasks WHERE tenant_id=:t AND task_type='INSURANCE_SOURCE_CONFIRM'
          AND task_status NOT IN ('VERIFIED_COMPLETE', 'CANCELLED', 'FAILED', 'DEAD_LETTER')"""), {"t": T}).scalar_one()
    print("Diagnose open 'Confirm the insurance' tasks:", open_ask)
    cross, by_dealer = Counter(), Counter()
    started, judged = time.monotonic(), 0
    for row in answered:
        if time.monotonic() - started > 200:
            break
        try:
            with c.begin_nested():
                verdict = insurance.document_verdict(c, tenant_id=T, journey_id=row["journey_id"])
            judged += 1
            pc = "INHOUSE" if str(row["insurance_source"]).upper() == "INHOUSE" else "SELF"
            if verdict is None:
                key = f"PC {pc} / documents do not decide"
            elif verdict["source"] == pc:
                key = f"PC {pc} / documents agree ({basis_kind(verdict['basis'])})"
            else:
                key = f"PC {pc} / documents say {verdict['source']}: {basis_kind(verdict['basis'])}"
                by_dealer[f"{row['dealer']} / PC {pc}, documents {verdict['source']}"] += 1
            cross[key] += 1
        except Exception as error:  # noqa: BLE001
            cross[f"error {type(error).__name__}"] += 1
    print("Diagnose insurance PC answers judged:", judged, "of", len(answered))
    print("Diagnose insurance PC answer against the documents:", j(dict(sorted(cross.items()))))
    print("Diagnose insurance contradictions by dealership:", j(dict(sorted(by_dealer.items()))))
