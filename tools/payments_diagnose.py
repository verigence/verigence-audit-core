"""Read-only: the change to the money comparison (the NDC's discounts given after its net value,
a benefit written on the cash row) tried on live before it is merged. Counts and type names only;
no customer details, no references."""
from __future__ import annotations

import json
import os
import time
from collections import Counter
from decimal import Decimal

from sqlalchemy import create_engine, text

from audit_core import uc03_p2_audit_rules as rules
from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import (
    _DISCOUNTS,
    KIND_FORM,
    _cash_row_benefit,
    _label,
    combine_statements,
    line_rows,
    load_ledger_documents,
    statement_kind,
    statement_total,
)
from audit_core.uc03_statement_totals import discounts_after_net_value

T = "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572"
engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})
ZERO = Decimal(0)


def j(value):
    return json.dumps(value, default=str, sort_keys=True)


def dec(value) -> Decimal | None:
    try:
        return Decimal(str(value)) if value not in (None, "") else None
    except Exception:  # noqa: BLE001
        return None


def band(gap: Decimal) -> str:
    return "short" if gap <= -100 else "over" if gap > 1 else "agrees"


with engine.connect() as c:
    c.execute(text("SET TRANSACTION READ ONLY"))
    set_tenant_context(c, T)
    rows = c.execute(text("""
        SELECT g.journey_id, split_part(d.dealer_name, ' ', 1) AS dealer, g.details, COALESCE(CAST(g.details->>'passed' AS boolean), false) AS passed
        FROM auditcore.p2_stage_gate_state g
        JOIN auditcore.journeys j ON j.tenant_id=g.tenant_id AND j.journey_id=g.journey_id
        JOIN auditcore.dealers d ON d.tenant_id=j.tenant_id AND d.dealer_id=j.dealer_id
        WHERE g.tenant_id=:t AND g.stage_code='DELIVERY' AND g.gate_key='MONEY_EQUALS_BILLED'
          AND COALESCE(g.details->>'state', '') <> 'NOT_A_DELIVERY'
        ORDER BY md5(CAST(g.journey_id AS text))"""), {"t": T}).mappings().all()
    print("Diagnose deliveries with the money gate stored:", len(rows), j(Counter((r["details"] or {}).get("state") for r in rows)))
    shown, effect, effect_dealer, rows_changed, held_new, named_now = (Counter() for _ in range(6))
    started = time.monotonic()
    for row in rows:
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
            benefits = []
            for line_row in line_rows(fields.get("line_items")):
                label = _label(line_row.get("particulars_raw"))
                if not any(pattern.fullmatch(label) for _, pattern in _DISCOUNTS) and (b := _cash_row_benefit(label)):
                    benefits.append(b)
                    rows_changed[f"{dealer} / cash row now read as {b}"] += 1
                if label.startswith(("DEALER DISCOUNT", "CONSUMER DISCOUNT")):
                    named_now[f"{dealer} / {label.split(' ')[0]} DISCOUNT row now a discount"] += 1
            if benefits and any(str(x.get("key")) in benefits for x in read.conflicts):
                held_new[f"{dealer} / cash-row benefit in conflict with another row"] += 1
            printed = statement_total(fields, read)
            received = dec(stored.get("received"))
            before_gap = dec(stored.get("difference"))
            if printed is None or received is None or before_gap is None or read.unmapped or read.conflicts:
                continue
            given = sum(read.discounts.values(), ZERO)
            after = discounts_after_net_value(fields, read, printed) if given > 0 else None
            shown[f"{dealer} / " + ("no discount rows" if not given else "not shown: as printed" if after is None else
                                    f"{after['shownBy']}: {'+'.join(after['keys']) or 'all in the net value'}")] += 1
            new = printed - (after["amount"] if after else ZERO)
            move = f"{band(before_gap)} -> {band(received - new)}"
            effect[move] += 1
            effect_dealer[f"{dealer} / {move}"] += 1
        except Exception as error:  # noqa: BLE001
            effect[f"error {type(error).__name__}"] += 1
    print("Diagnose all NDCs read in seconds:", int(time.monotonic() - started))
    print("Diagnose where the form shows its discounts:", j(dict(shown.most_common(60))))
    print("Diagnose stored difference -> with the change:", j(dict(effect.most_common())))
    print("Diagnose the same by dealership:", j(dict(effect_dealer.most_common(40))))
    print("Diagnose cash rows whose reading changes:", j(rows_changed), j(named_now), "new conflicts:", j(held_new))

    # The rule itself, as the closure gate asks it, on files stored as passing (no regression)
    # and on files stored short by Rs 100 or more.
    passing = [r for r in rows if r["passed"]][:70]
    short = [r for r in rows if not r["passed"] and (dec((r["details"] or {}).get("difference")) or ZERO) <= -100]
    outcome, by_dealer = Counter(), Counter()
    judged = Counter()
    started = time.monotonic()
    for group, sample, limit in (("stored passing", passing, 170), ("stored short", short, 560)):
        for row in sample:
            if time.monotonic() - started > limit:
                break
            stored = row["details"] or {}
            try:
                with c.begin_nested():
                    gate = rules.money_equals_what_is_billed(c, tenant_id=T, journey_id=row["journey_id"])
                judged[group] += 1
                move = f"{group} ({stored.get('state')}) -> {gate['state']}{' passes' if gate['passed'] else ' held'}"
                outcome[move] += 1
                if group == "stored short":
                    by_dealer[f"{row['dealer']} / {'passes' if gate['passed'] else 'still held'}"] += 1
            except Exception as error:  # noqa: BLE001
                outcome[f"{group}: error {type(error).__name__}"] += 1
    print("Diagnose rule run on:", j(judged), "of stored passing", len([r for r in rows if r["passed"]]), "stored short", len(short))
    print("Diagnose rule outcome:", j(dict(outcome.most_common())))
    print("Diagnose stored short, by dealership:", j(by_dealer))
