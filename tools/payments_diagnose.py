"""Read-only: on the deliveries short of the NDC, the shape of the cases where the shortfall equals a
discount row, and the most repeated shortfall amounts among the rest. Counts, discount type names,
printed row names and repeated round amounts only; no customer details, no references."""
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
    statement_total,
)

T = "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572"
engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})
TEN = Decimal(10)


def j(value):
    return json.dumps(value, default=str, sort_keys=True)


def dec(value) -> Decimal | None:
    try:
        return Decimal(str(value)) if value not in (None, "") else None
    except Exception:  # noqa: BLE001
        return None


def label_of(row) -> str:
    raw = str(row.get("particulars_raw") or row.get("label") or row.get("particulars") or "")
    return re.sub(r"\s+", " ", re.sub(r"[^A-Za-z/&. ]", " ", raw)).strip().upper()[:34]


with engine.connect() as c:
    c.execute(text("SET TRANSACTION READ ONLY"))
    set_tenant_context(c, T)
    short = c.execute(text("""
        SELECT g.journey_id, split_part(d.dealer_name, ' ', 1) AS dealer
        FROM auditcore.p2_stage_gate_state g
        JOIN auditcore.journeys j ON j.tenant_id=g.tenant_id AND j.journey_id=g.journey_id
        JOIN auditcore.dealers d ON d.tenant_id=j.tenant_id AND d.dealer_id=j.dealer_id
        WHERE g.tenant_id=:t AND g.stage_code='DELIVERY' AND g.gate_key='MONEY_EQUALS_BILLED'
          AND g.details->>'state' IN ('FAIL', 'SKIPPED') AND g.details ? 'difference'
          AND CAST(g.details->>'difference' AS numeric) <= -100
        ORDER BY md5(CAST(g.journey_id AS text))"""), {"t": T}).mappings().all()
    print("Diagnose deliveries short by Rs 100 or more (stored):", len(short), j(Counter(r["dealer"] for r in short)))
    klass, disc_shape, disc_key, other_amounts, other_dealer, unmapped_labels, cash_rows = (
        Counter(), Counter(), Counter(), Counter(), Counter(), Counter(), Counter())
    started, done = time.monotonic(), 0
    for row in short:
        if time.monotonic() - started > 540:
            break
        journey_id, dealer = row["journey_id"], row["dealer"]
        try:
            with c.begin_nested():
                gate = rules.money_equals_what_is_billed(c, tenant_id=T, journey_id=journey_id)
                gap = dec(gate.get("difference"))
                done += 1
                if gate["passed"] or gap is None or gap > -100:
                    klass["no longer short"] += 1
                    continue
                shortfall = -gap
                forms = []
                for document in load_ledger_documents(c, tenant_id=T, journey_id=journey_id):
                    lines = line_rows(document["fields"].get("line_items"))
                    if statement_kind(lines) == KIND_FORM:
                        forms.append((document, lines))
                if not forms:
                    klass["no NDC form"] += 1
                    continue
                read, copies = combine_statements(forms)
                document = copies.primary
                for line_row, _amount in read.received:
                    label = label_of(line_row)
                    if re.fullmatch(r"CASH .*(DISC|BONUS|BONOUS|CR NOTE|CREDIT|OFFER|SCHEME|BENEFIT).*", label):
                        cash_rows[label] += 1
                given = sum(read.discounts.values(), Decimal(0))
                charges = sum(read.components.values(), Decimal(0))
                match = next((k for k, v in read.discounts.items() if abs(shortfall - v) <= 1), None)
                whole = given > 0 and abs(shortfall - given) <= 1
                if match is None and not whole:
                    klass["shortfall is not a discount row"] += 1
                    other_dealer[dealer] += 1
                    other_amounts[int(shortfall)] += 1
                    continue
                klass["shortfall = a discount row" if match else "shortfall = all the discounts together"] += 1
                disc_key[f"{dealer} / {match or 'ALL'}"] += 1
                printed = statement_total(document["fields"], read)
                compared = gate.get("comparedWith") or "?"
                if printed is None:
                    shape = "no net value printed"
                elif abs(printed - charges) <= TEN:
                    shape = "net value = the charge rows (no discount in it)"
                elif abs(printed - (charges - given)) <= TEN:
                    shape = "net value = charges less ALL discounts (this one included)"
                elif match and abs(printed - (charges - given + read.discounts[match])) <= TEN:
                    shape = "net value = charges less the OTHER discounts (this one left out)"
                else:
                    shape = "net value agrees with none of these"
                disc_shape[f"{dealer} / {compared} / {shape}"] += 1
                for item in read.unmapped:
                    unmapped_labels[re.sub(r"[^A-Z/&. ]", " ", str(item.get("label") or "").upper()).strip()[:30]] += 1
        except Exception as error:  # noqa: BLE001
            klass[f"error {type(error).__name__}"] += 1
    print("Diagnose short files judged:", done)
    print("Diagnose class:", j(dict(klass.most_common())))
    print("Diagnose discount-row cases, which discount:", j(dict(disc_key.most_common(20))))
    print("Diagnose discount-row cases, the form's own figures:", j(dict(disc_shape.most_common(20))))
    print("Diagnose discount-row cases, rows the reader left unmapped:", j(dict(unmapped_labels.most_common(12))))
    print("Diagnose 'Cash ...' rows read as money received on short files:", j(dict(cash_rows.most_common(12))))
    print("Diagnose other shortfalls by dealership:", j(other_dealer))
    print("Diagnose other shortfalls, amounts seen on 2 or more files:", j({k: v for k, v in other_amounts.most_common(30) if v >= 2}))
    bands = Counter("Rs 100-1,000" if a <= 1000 else "Rs 1,000-5,000" if a <= 5000 else "Rs 5,000-25,000" if a <= 25000
                    else "Rs 25,000-1 lakh" if a <= 100000 else "above Rs 1 lakh" for a in other_amounts.elements())
    print("Diagnose other shortfalls, size:", j(bands))
