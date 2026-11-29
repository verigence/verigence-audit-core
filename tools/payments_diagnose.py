"""Read-only: on every delivery's NDC, (1) which discount rows the printed net value has already
taken off, by the form's own arithmetic, and on which side each row is written; (2) what a rule
reading that arithmetic would change, against the money stored at the last settle; (3) rows that
start with CASH read as money received, and rows left unmapped; (4) the short files against the
NDC's own rows. Counts, type names and printed row words from a fixed vocabulary only (every other
word is printed as *); no customer details, no references."""
from __future__ import annotations

import json
import os
import re
import time
from collections import Counter
from decimal import Decimal
from itertools import combinations

from sqlalchemy import create_engine, text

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
    statement_total,
)

T = "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572"
engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})
ONE, TEN, ZERO = Decimal(1), Decimal(10), Decimal(0)
VOCAB = frozenset(re.findall(r"\S+", """CASH BONUS BONOUS DEALER DISCOUNT DISC CR DR CREDIT NOTE OFFER SCHEME BENEFIT MR NO RECEIVED PAID DEPOSIT
DEPOSITED BANK ADVANCE BY CHEQUE ONLINE UPI NEFT RTGS AMOUNT AMT PAYMENT BOOKING DOWN BALANCE MARGIN MONEY RECEIPT DATE DT
LOYALTY EXCHANGE CORPORATE OTHER ADDITIONAL CONSUMER SPECIAL SUPPORT INSURANCE ACCESSORIES ACCESSORY RTO TCS EW RSA FASTAG
REGISTRATION TAX ROAD EXTENDED WARRANTY TRANSFER IMPS CARD SWIPE POS DD DRAFT INTO SHORTAGE SHORT EXCESS REFUND ADJUSTMENT
ADJUSTED ADJ JV JOURNAL CN DN DEBIT TOTAL NET VALUE PRICE FINANCE FINANCER D/O DO OF THE IF ANY OTHERS MISC CHARGES CHARGE
HANDLING LOGISTIC LOGISTICS TEMP PERMIT FITNESS VLTD GST CESS HYPOTHECATION HP SMART INCENTIVE CLAIM RURAL GOVT GOVERNMENT
SCRAPPAGE COD KIT FREE FOC TO FROM AND ON FOR A/C AC DETAILS IN PAY PAYTM PHONEPE GPAY QR TRANSFERRED VEHICLE OLD CAR USED
RETURN WAIVER WAIVED OFF LESS ADD PLUS BACK CASHBACK PROCESSING FEE FEES FILE LOGIN DSA PAYOUT COMMISSION SUBVENTION"""))


def j(value):
    return json.dumps(value, default=str, sort_keys=True)


def dec(value) -> Decimal | None:
    try:
        return Decimal(str(value)) if value not in (None, "") else None
    except Exception:  # noqa: BLE001
        return None


def mask(label: str) -> str:
    words = [w if w in VOCAB else "*" for w in re.sub(r"[^A-Z/ ]", " ", label.upper()).split()]
    out: list[str] = []
    for word in words:
        if word == "*" and out and out[-1] == "*":
            continue
        out.append(word)
    return " ".join(out)[:40]


def left_out(printed, charges, discounts, old, tolerance):
    """The discount keys the printed net value has NOT taken off, by the form's own arithmetic:
    (keys, old vehicle taken off?) or None when no combination agrees. Fewest left out first."""
    keys = sorted(discounts)
    given = sum(discounts.values(), ZERO)
    for size in range(len(keys) + 1):
        for outside in combinations(keys, size):
            off = given - sum((discounts[k] for k in outside), ZERO)
            for old_off in ((False, True) if old else (False,)):
                if abs(printed - (charges - off - (old if old_off else ZERO))) <= tolerance:
                    return outside, old_off
    return None


def counted_in_receipts(total, money, discounts, tolerance):
    """The discount keys the NDC counts in the Total Receipts it prints, beside its payment rows:
    a tuple (may be empty: none counted), or None when no combination agrees."""
    keys = sorted(discounts)
    for size in range(len(keys) + 1):
        for inside in combinations(keys, size):
            if abs(total - (money + sum((discounts[k] for k in inside), ZERO))) <= tolerance:
                return inside
    return None


def size(amount: Decimal) -> str:
    amount = abs(amount)
    return ("up to Rs 1,000" if amount <= 1000 else "Rs 1,000-10,000" if amount <= 10000
            else "Rs 10,000-1 lakh" if amount <= 100000 else "above Rs 1 lakh")


def band(gap: Decimal) -> str:
    return "short" if gap <= -100 else "over" if gap > 1 else "agrees"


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
    both, by_b, effect, over_size, disc_row, why_short, why_dealer, same_row, relation = (Counter() for _ in range(9))
    has_total, proof = Counter(), Counter()
    started, done = time.monotonic(), 0
    for row in rows:
        if time.monotonic() - started > 600:
            break
        dealer, stored = row["dealer"], row["details"] or {}
        try:
            forms = []
            for document in load_ledger_documents(c, tenant_id=T, journey_id=row["journey_id"]):
                lines = line_rows(document["fields"].get("line_items"))
                if statement_kind(lines) == KIND_FORM:
                    forms.append((document, lines))
            if not forms:
                continue
            read, copies = combine_statements(forms)
            document = copies.primary
            if read is None or document is None:
                continue
            fields = document["fields"]
            printed = statement_total(fields, read)
            if printed is None:
                continue
            done += 1
            lines = line_rows(fields.get("line_items"))
            given = sum(read.discounts.values(), ZERO)
            charges = sum(read.components.values(), ZERO)
            old = read.old_vehicle_value or ZERO
            total = _amount(fields.get("total_receipts"))
            balance = _amount(fields.get("balance_amount"))
            money = read.receipts
            has_total[f"{dealer} / Total Receipts printed: {'yes' if total else 'no'}"] += 1
            a = left_out(printed, charges, read.discounts, old, TEN) if read.discounts else ((), False)
            b = counted_in_receipts(total, money, read.discounts, TEN) if (total and read.discounts) else None
            if read.discounts:
                if a is not None and b is not None:
                    both["the two proofs agree" if set(a[0]) == set(b) else
                         f"the two proofs differ: net value leaves out {len(a[0])}, Total Receipts counts {len(b)}"] += 1
                proof[f"{dealer} / " + ("net value arithmetic" if a is not None else
                                        "Total Receipts arithmetic only" if b is not None else "neither")] += 1
                if a is None and b is not None:
                    by_b[f"{dealer} / Total Receipts counts: {'+'.join(b) or 'no discount'}"] += 1
            outside = a[0] if a is not None else b
            received_stored = dec(stored.get("received"))
            if received_stored is None or read.unmapped or read.conflicts:
                continue
            today = printed - given if (given > 0 and abs(printed - charges) <= 1 and abs(printed - (charges - given)) > 1) else printed
            new = printed - sum((read.discounts[k] for k in outside), ZERO) if outside else printed
            before, after = band(received_stored - today), band(received_stored - new)
            effect[f"{before} -> {after}"] += 1
            if before != after and after == "over":
                over_size[f"{before} -> over by {size(received_stored - new)}"] += 1
            gap = received_stored - new
            if gap > -100:
                continue
            shortfall = -gap
            hit = next((k for k, v in read.discounts.items() if abs(v - shortfall) <= 1), None)
            if hit is not None:
                state = ("form shows it already off the net value" if (outside is not None and hit not in outside)
                         else "form's arithmetic cannot be followed")
                disc_row[f"{dealer} / {hit} / {state}"] += 1
                why = "= a discount row"
            elif given > 0 and abs(given - shortfall) <= 1:
                disc_row[f"{dealer} / ALL / " + ("form shows them off" if outside is not None else "arithmetic cannot be followed")] += 1
                why = "= all discount rows together"
            else:
                why = None
            matches = []
            for line_row in lines:
                side = _side_amount(line_row)
                if side and abs(side[1] - shortfall) <= 1:
                    matches.append(f"{mask(_label(line_row.get('particulars_raw')))} / {side[0]}")
            for name in ("total_cost", "total_receipts", "net_value", "gross_value", "balance_amount"):
                value = _amount(fields.get(name))
                if value is not None and abs(abs(value) - shortfall) <= 1:
                    matches.append(f"printed figure {name}")
            for match in matches:
                same_row[match] += 1
            if total:
                if abs((new - total) - shortfall) <= TEN and abs(total - money) <= TEN:
                    rel = "NDC's Total Receipts = its payment rows, and is short of its net value by the same figure"
                elif abs((total - money) - shortfall) <= TEN:
                    rel = "NDC's Total Receipts counts the same figure more than its payment rows as read"
                elif abs(total - new) <= TEN:
                    rel = "NDC's Total Receipts = its net value; its payment rows as read are another figure"
                else:
                    rel = "Total Receipts fits none"
            else:
                rel = "no Total Receipts printed"
            on_file = ("money on file = NDC's payment rows" if abs(received_stored - money) <= TEN or abs(received_stored - money - old) <= TEN
                       else "money on file is less than NDC's payment rows" if received_stored < money else "money on file is more than NDC's payment rows")
            if why is None:
                why = "= a row or printed figure of the NDC" if matches else "no row of that figure"
            why_short[why] += 1
            why_dealer[f"{dealer} / {why}"] += 1
            relation[f"{rel} / {on_file}"] += 1
        except Exception as error:  # noqa: BLE001
            effect[f"error {type(error).__name__}"] += 1
    print("Diagnose NDCs with a net value read:", done, "seconds", int(time.monotonic() - started))
    print("Diagnose Total Receipts printed:", j(has_total))
    print("Diagnose which arithmetic shows where the discounts sit:", j(proof))
    print("Diagnose where both can be followed:", j(both))
    print("Diagnose shown by Total Receipts only:", j(dict(by_b.most_common(30))))
    print("Diagnose effect of both readings:", j(dict(effect.most_common())))
    print("Diagnose files that become over, by how much:", j(over_size))
    print("Diagnose still short by a discount row:", j(dict(disc_row.most_common(30))))
    print("Diagnose still short, class:", j(dict(why_short.most_common())), j(dict(why_dealer.most_common(20))))
    print("Diagnose still short, the NDC row or figure of the same amount:", j(dict(same_row.most_common(60))))
    print("Diagnose still short, the NDC's own totals:", j(dict(relation.most_common(30))))
