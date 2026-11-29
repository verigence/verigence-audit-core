"""Read-only: how the loan is counted in the money received today, and on the deliveries still
short of the NDC whether the shortfall is a loan that was not counted. Counts, source names and
printed NDC row names only; no customer details, no references, no amounts."""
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
    combine_statements,
    line_rows,
    load_ledger_documents,
    statement_kind,
    statement_loan,
)
from audit_core.uc03_delivery_start import DELIVERY_STARTED_SQL
from audit_core.uc03_p2_journey360 import bank_approval_sanction, delivery_order_loan

T = "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572"
engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})
FINANCE_WORD = re.compile(r"FINANC|LOAN|D/O|\bDO\b|\bBDO\b|BANK|HDFC|SBI|ICICI|AXIS|KOTAK|MMFSL|MAHINDRA FIN|HP\b|HYPO")


def j(value):
    return json.dumps(value, default=str, sort_keys=True)


def dec(value) -> Decimal | None:
    try:
        return Decimal(str(value)) if value not in (None, "") else None
    except Exception:  # noqa: BLE001
        return None


def near(a: Decimal | None, b: Decimal | None) -> bool:
    """Equal, or within the lender's charges (2% under) -- the code's own allowance."""
    if a is None or b is None or b <= 0:
        return False
    return abs(a - b) <= 1 or (Decimal(0) <= b - a <= b * Decimal("0.02"))


def label_of(row) -> str:
    raw = str(row.get("particulars_raw") or row.get("label") or row.get("particulars") or "")
    return re.sub(r"\s+", " ", re.sub(r"[^A-Za-z/&. ]", " ", raw)).strip().upper()[:32]


with engine.connect() as c:
    c.execute(text("SET TRANSACTION READ ONLY"))
    set_tenant_context(c, T)
    base = f"""FROM auditcore.journeys j WHERE j.tenant_id=:t AND {DELIVERY_STARTED_SQL.format(t=":t", j="j.journey_id")}"""
    print("Diagnose deliveries:", c.execute(text(f"SELECT count(*) {base}"), {"t": T}).scalar_one())
    print("Diagnose loan evidence on deliveries:", j({
        "finance record (financed)": c.execute(text(f"""SELECT count(*) {base} AND EXISTS (SELECT 1 FROM auditcore.finance_records f
            WHERE f.tenant_id=j.tenant_id AND f.journey_id=j.journey_id)"""), {"t": T}).scalar_one(),
        "finance record with a disbursement amount": c.execute(text(f"""SELECT count(*) {base} AND EXISTS (SELECT 1 FROM auditcore.finance_records f
            WHERE f.tenant_id=j.tenant_id AND f.journey_id=j.journey_id AND f.loan_disbursement_amount IS NOT NULL)"""), {"t": T}).scalar_one(),
        "loan receipt linked": c.execute(text(f"""SELECT count(*) {base} AND EXISTS (SELECT 1 FROM auditcore.finance_records f
            WHERE f.tenant_id=j.tenant_id AND f.journey_id=j.journey_id AND f.loan_disbursement_payment_id IS NOT NULL)"""), {"t": T}).scalar_one(),
        "delivery order on file": c.execute(text(f"""SELECT count(*) {base} AND EXISTS (SELECT 1 FROM auditcore.journey_document_extracted_fields x
            WHERE x.tenant_id=j.tenant_id AND x.journey_id=j.journey_id AND x.source_document_type_key='delivery_order_cover')"""), {"t": T}).scalar_one(),
        "bank approval letter on file": c.execute(text(f"""SELECT count(*) {base} AND EXISTS (SELECT 1 FROM auditcore.journey_document_extracted_fields x
            WHERE x.tenant_id=j.tenant_id AND x.journey_id=j.journey_id AND x.source_document_type_key='bank_approval_letter')"""), {"t": T}).scalar_one(),
    }))
    print("Diagnose money gate as stored, all deliveries:", j({r[0]: r[1] for r in c.execute(text("""
        SELECT COALESCE(g.details->>'state', '(none)'), count(*) FROM auditcore.p2_stage_gate_state g
        WHERE g.tenant_id=:t AND g.stage_code='DELIVERY' AND g.gate_key='MONEY_EQUALS_BILLED' GROUP BY 1 ORDER BY 2 DESC"""), {"t": T})}))

    short = c.execute(text("""
        SELECT g.journey_id FROM auditcore.p2_stage_gate_state g
        WHERE g.tenant_id=:t AND g.stage_code='DELIVERY' AND g.gate_key='MONEY_EQUALS_BILLED'
          AND g.details->>'state' IN ('FAIL', 'SKIPPED') AND g.details ? 'difference'
          AND CAST(g.details->>'difference' AS numeric) <= -100
        ORDER BY md5(CAST(g.journey_id AS text))"""), {"t": T}).scalars().all()
    print("Diagnose deliveries short of the NDC by Rs 100 or more (stored):", len(short))

    how, verdict, labels, sizes = Counter(), Counter(), Counter(), Counter()
    started, done = time.monotonic(), 0
    for journey_id in short:
        if time.monotonic() - started > 520:
            break
        try:
            with c.begin_nested():
                facts = rules._Facts(c, T, journey_id)
                money = facts.money
                gate = rules.money_equals_what_is_billed(c, tenant_id=T, journey_id=journey_id)
                gap = dec(gate.get("difference"))
                if gate["passed"] or gap is None or gap > -100:
                    verdict["no longer short"] += 1
                    done += 1
                    continue
                shortfall = -gap
                loan = dec(money.get("loan")) or Decimal(0)
                state = ("loan counted" if loan > 0 else "loan taken to be among the receipts" if money.get("loanInReceipts")
                         else "financed, loan amount unknown" if money.get("loanUnknown") else "no loan counted")
                how[f"{state} [{money.get('loanSource') or '-'}]"] += 1
                ndc = (statement_loan(c, tenant_id=T, journey_id=journey_id) or {}).get("loan")
                do = dec((delivery_order_loan(c, tenant_id=T, journey_id=journey_id) or {}).get("amount"))
                letter = dec((bank_approval_sanction(c, tenant_id=T, journey_id=journey_id) or {}).get("amount"))
                financed = c.execute(text("SELECT count(*) FROM auditcore.finance_records WHERE tenant_id=:t AND journey_id=:j"),
                                     {"t": T, "j": journey_id}).scalar_one() > 0
                receipts = [r["amount"] for r in facts.receipts]
                unmatched = []
                forms = []
                for document in load_ledger_documents(c, tenant_id=T, journey_id=journey_id):
                    lines = line_rows(document["fields"].get("line_items"))
                    if statement_kind(lines) == KIND_FORM:
                        forms.append((document, lines))
                read = combine_statements(forms)[0] if forms else None
                if read is not None:
                    left = list(receipts)
                    for row, amount in read.received:
                        hit = next((a for a in left if abs(a - amount) <= 1), None)
                        if hit is not None:
                            left.remove(hit)
                        else:
                            unmatched.append((label_of(row), amount))
                line = next(((label, amount) for label, amount in unmatched if near(shortfall, amount)), None)
                # Why short, with the loan counted: the first of these the shortfall equals.
                old = (read.old_vehicle_value if read is not None else None) or Decimal(0)
                discounts = list(read.discounts.values()) if read is not None else []
                parts = dict(read.components) if read is not None else {}
                rest = sum((amount for _, amount in unmatched), Decimal(0))
                figures = [x for x in (ndc, do, letter) if x]
                if state == "loan counted" and any(near(shortfall, x - loan) for x in figures if x > loan):
                    what = "the loan counted is less than another loan figure on file, by the shortfall"
                elif state == "loan counted" and line is not None:
                    what = "an NDC payment row with no receipt on file" + (" (names finance / a bank)" if FINANCE_WORD.search(line[0]) else "")
                    labels[line[0]] += 1
                elif state == "loan counted" and unmatched and abs(shortfall - rest) <= 1:
                    what = "the NDC payment rows with no receipt on file, together"
                elif state == "loan counted" and old > 0 and abs(shortfall - old) <= 1:
                    what = "the old vehicle's value"
                elif state == "loan counted" and discounts and (abs(shortfall - sum(discounts, Decimal(0))) <= 1
                                                                or any(abs(shortfall - d) <= 1 for d in discounts)):
                    what = "a discount row of the NDC"
                elif state == "loan counted" and any(abs(shortfall - v) <= 1 for v in parts.values()):
                    key = next(k for k, v in parts.items() if abs(shortfall - v) <= 1)
                    what = f"a charge row of the NDC: {key}"
                elif state == "loan counted" and unmatched:
                    what = "unexplained; the NDC lists payment rows with no receipt (other amounts)"
                elif state == "loan counted":
                    what = "unexplained; every NDC payment row has its receipt"
                elif near(shortfall, ndc):
                    what = "shortfall = the NDC's financier row, not counted"
                elif near(shortfall, do):
                    what = "shortfall = the Delivery Order's loan, not counted"
                elif near(shortfall, letter):
                    what = "shortfall = the sanction letter's amount, not counted"
                elif line is not None and FINANCE_WORD.search(line[0]):
                    what = "shortfall = an NDC payment row that names finance / a bank, no receipt"
                    labels[line[0]] += 1
                elif line is not None:
                    what = "shortfall = another NDC payment row with no receipt"
                    labels[line[0]] += 1
                elif financed or ndc or do or letter:
                    what = "loan evidence on file, shortfall is a different amount"
                else:
                    what = "no loan evidence; short for another reason"
                verdict[f"{state} -> {what}"] += 1
                sizes[("Rs 100 to 10,000" if shortfall <= 10000 else "Rs 10,000 to 1 lakh" if shortfall <= 100000
                       else "above Rs 1 lakh") + (" | loan-shaped" if what.startswith("shortfall =") else "")] += 1
        except Exception as error:  # noqa: BLE001
            verdict[f"error {type(error).__name__}"] += 1
        done += 1
    print("Diagnose short files judged:", done, "of", len(short))
    print("Diagnose how the loan stands on them:", j(dict(how.most_common())))
    print("Diagnose what the shortfall is:", j(dict(verdict.most_common())))
    print("Diagnose shortfall size:", j(sizes))
    print("Diagnose NDC payment rows equal to the shortfall (printed names):", j(dict(labels.most_common(20))))
