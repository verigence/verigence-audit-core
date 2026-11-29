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
    _DISCOUNTS,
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
    print("Diagnose deliveries with the money gate stored:", len(rows), j(Counter((r["details"] or {}).get("state") for r in rows)))
    print("Diagnose stored detail keys:", j(Counter(k for r in rows for k in (r["details"] or {}))))
    shape, sides, effect, effect10, cash_rows, cash_hit, unmapped, held = (Counter() for _ in range(8))
    second, second_dealer, charge_hit, unresolved_gap, cr_unresolved = (Counter() for _ in range(5))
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
                shape["no NDC form"] += 1
                continue
            read, copies = combine_statements(forms)
            document = copies.primary
            if read is None or document is None:
                shape["no NDC form"] += 1
                continue
            done += 1
            fields = document["fields"]
            lines = line_rows(fields.get("line_items"))
            for item in read.unmapped:
                unmapped[mask(str(item.get("label") or ""))] += 1
            if read.unmapped or read.conflicts:
                held[f"{dealer} / held: rows unmapped or in conflict"] += 1
            received_stored, gap_stored = dec(stored.get("received")), dec(stored.get("difference"))
            cash = []
            for line_row, amount in read.received:
                label = _label(line_row.get("particulars_raw"))
                if re.fullmatch(r"CASH [A-Z].*", label):
                    side = _side_amount(line_row)
                    cash_rows[f"{dealer} / {mask(label)} / {side[0] if side else '?'}"] += 1
                    cash.append(amount)
                    if gap_stored is not None and abs(-gap_stored - amount) <= 1:
                        cash_hit[mask(label)] += 1
            printed = statement_total(fields, read)
            given = sum(read.discounts.values(), ZERO)
            charges = sum(read.components.values(), ZERO)
            old = read.old_vehicle_value or ZERO
            side_of: dict[str, set[str]] = {}
            for line_row in lines:
                label = _label(line_row.get("particulars_raw"))
                key = next((k for k, pattern in _DISCOUNTS if pattern.fullmatch(label)), None)
                if key is None and line_row.get("discount_detail"):
                    key = "OTHER_SCHEME"
                side = _side_amount(line_row)
                if key and side:
                    side_of.setdefault(key, set()).add("DETAIL" if line_row.get("discount_detail") else side[0])
            if printed is None:
                shape[f"{dealer} / no net value printed"] += 1
                continue
            if not read.discounts:
                shape[f"{dealer} / no discount rows"] += 1
                continue
            found = left_out(printed, charges, read.discounts, old, ONE)
            found10 = found or left_out(printed, charges, read.discounts, old, TEN)
            if found10 is None:
                shape[f"{dealer} / arithmetic not followed"] += 1
                best = min((abs(printed - (charges - given + sum((read.discounts[k] for k in combo), ZERO)))
                            for size in range(len(read.discounts) + 1) for combo in combinations(sorted(read.discounts), size)),
                           default=None)
                unresolved_gap["nearest within Rs 100" if best is not None and best <= 100 else
                               "nearest within Rs 1,000" if best is not None and best <= 1000 else
                               "nearest within Rs 10,000" if best is not None and best <= 10000 else "further"] += 1
                on_credit = sum((v for k, v in read.discounts.items() if side_of.get(k) and side_of[k] <= {"CR", "DETAIL"}), ZERO)
                if gap_stored is not None and gap_stored <= -100 and on_credit > 0:
                    cr_unresolved["short by exactly the credit-side discounts" if abs(-gap_stored - on_credit) <= 1
                                  else "short, credit-side discounts are another figure"] += 1
            else:
                outside, old_off = found10
                kind = ("all discounts already off" if not outside else
                        "no discount off (net value = charges)" if len(outside) == len(read.discounts) else
                        "some left out: " + "+".join(outside))
                shape[f"{dealer} / {kind}{' / old vehicle off too' if old_off else ''}{'' if found else ' (within Rs 10 only)'}"] += 1
                for key in read.discounts:
                    for side in sorted(side_of.get(key) or {"?"}):
                        sides[f"{key} / written {side} / {'NOT in net value' if key in outside else 'in net value'}"] += 1
            # what the rule compares today, and what it would compare
            if received_stored is not None and not read.unmapped and not read.conflicts:
                today = printed - given if (given > 0 and abs(printed - charges) <= 1 and abs(printed - (charges - given)) > 1) else printed
                for tolerance, counter, result in ((ONE, effect, found), (TEN, effect10, found10)):
                    new = printed - sum((read.discounts[k] for k in result[0]), ZERO) if result else printed
                    before, after = band(received_stored - today), band(received_stored - new)
                    counter[f"{before} -> {after}"] += 1
                new = printed - sum((read.discounts[k] for k in found10[0]), ZERO) if found10 else printed
                gap = received_stored - new
                if gap <= -100:
                    shortfall = -gap
                    paid_rows = [a for _, a in read.received]
                    listed = sum(paid_rows, ZERO) + (read.financer or ZERO) + old
                    balance = _amount(fields.get("balance_amount"))
                    charge = next((k for k, v in read.components.items() if abs(v - shortfall) <= 1), None)
                    if cash and any(abs(a - shortfall) <= 1 for a in cash):
                        why = "= a row starting CASH read as a payment"
                    elif any(abs(v - shortfall) <= 1 for v in read.discounts.values()):
                        why = "= a discount row (form arithmetic does not show it left out)"
                    elif any(abs(a + b - shortfall) <= 1 for a, b in combinations(list(read.discounts.values()), 2)):
                        why = "= two discount rows together"
                    elif any(abs(a - shortfall) <= 1 for a in paid_rows):
                        why = "= one NDC payment row"
                    elif any(abs(a + b - shortfall) <= 1 for a, b in combinations(paid_rows[:12], 2)):
                        why = "= two NDC payment rows together"
                    elif read.financer and abs(read.financer - shortfall) <= 1:
                        why = "= the NDC financier row"
                    elif old and abs(old - shortfall) <= 1:
                        why = "= the old vehicle value"
                    elif charge is not None:
                        why = "= a charge row"
                        charge_hit[charge] += 1
                    elif any(abs(dec(f.get("amount")) - shortfall) <= 1 for f in read.free_rows if dec(f.get("amount")) is not None):
                        why = "= a row written FREE"
                    elif balance is not None and abs(abs(balance) - shortfall) <= 1:
                        why = "= the balance the NDC itself prints"
                    elif abs(listed - new) <= TEN:
                        why = "NDC's own payment rows cover its net value; money on file is less"
                    elif abs((new - listed) - shortfall) <= TEN:
                        why = "NDC's own payment rows are short of its net value by the same figure"
                    elif not paid_rows and not read.financer:
                        why = "NDC lists no payment rows"
                    else:
                        why = "none of these"
                    second[why] += 1
                    second_dealer[f"{dealer} / {why}"] += 1
        except Exception as error:  # noqa: BLE001
            shape[f"error {type(error).__name__}"] += 1
    print("Diagnose NDC forms read:", done, "seconds", int(time.monotonic() - started))
    print("Diagnose net value against the form's own rows:", j(dict(shape.most_common(60))))
    print("Diagnose discount row side against the arithmetic:", j(dict(sides.most_common(60))))
    print("Diagnose arithmetic not followed, how far:", j(unresolved_gap), "short ones:", j(cr_unresolved))
    print("Diagnose effect of reading the arithmetic (to Re 1):", j(dict(effect.most_common())))
    print("Diagnose effect of reading the arithmetic (to Rs 10):", j(dict(effect10.most_common())))
    print("Diagnose rows starting CASH read as money received:", j(dict(cash_rows.most_common(60))))
    print("Diagnose of those, the stored shortfall equals the row:", j(dict(cash_hit.most_common(30))))
    print("Diagnose files held for unmapped rows:", j(held))
    print("Diagnose unmapped row words:", j(dict(unmapped.most_common(70))))
    print("Diagnose still short after it, against the NDC's rows:", j(dict(second.most_common())))
    print("Diagnose still short, by dealership:", j(dict(second_dealer.most_common(60))))
    print("Diagnose still short = a charge row, which:", j(dict(charge_hit.most_common())))
