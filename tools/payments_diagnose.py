"""Read-only: the insurance rule with the documents deciding before the PC, tried on live before
it is merged -- every booking with a PC confirmation, and the dealer-grid tier of each. Also the
missing-receipt ask on the deliveries short of the NDC. Counts and type names only; no codes, no
customer details, no references."""
from __future__ import annotations

import json
import os
import time
from collections import Counter

from sqlalchemy import create_engine, text

from audit_core import uc03_insurance_source as insurance
from audit_core.db import set_tenant_context
from audit_core.uc03_deal_reconciliation import _grid_tier

T = "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572"
engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})


def j(value):
    return json.dumps(value, default=str, sort_keys=True)


with engine.connect() as c:
    c.execute(text("SET TRANSACTION READ ONLY"))
    set_tenant_context(c, T)
    answered = c.execute(text("""
        SELECT r.journey_id, r.insurance_source, split_part(d.dealer_name, ' ', 1) AS dealer,
               (SELECT actual_amount FROM auditcore.commercial_lines l
                 WHERE l.tenant_id=r.tenant_id AND l.journey_id=r.journey_id AND l.component_key='insurance_amount') AS premium,
               (SELECT actual_amount FROM auditcore.commercial_lines l
                 WHERE l.tenant_id=r.tenant_id AND l.journey_id=r.journey_id AND l.component_key='additional_warranty_amount') AS ew,
               EXISTS (SELECT 1 FROM auditcore.journey_stage_states s WHERE s.tenant_id=r.tenant_id AND s.journey_id=r.journey_id
                        AND s.stage_code='DELIVERY' AND s.business_completed_at_utc IS NOT NULL) AS closed
        FROM auditcore.insurance_records r
        JOIN auditcore.journeys j ON j.tenant_id=r.tenant_id AND j.journey_id=r.journey_id
        JOIN auditcore.dealers d ON d.tenant_id=j.tenant_id AND d.dealer_id=j.dealer_id
        WHERE r.tenant_id=:t AND r.insurance_source IS NOT NULL"""), {"t": T}).mappings().all()
    print("Diagnose bookings with a PC confirmation:", len(answered))
    moves, by_dealer, tiers, state = Counter(), Counter(), Counter(), Counter()
    started = time.monotonic()
    for row in answered:
        try:
            with c.begin_nested():
                pc = "INHOUSE" if str(row["insurance_source"]).upper() == "INHOUSE" else "SELF"
                decision = insurance.resolve(c, tenant_id=T, journey_id=row["journey_id"])
                answer = decision.get("pcAnswer") or {}
                agrees = {True: "agrees", False: "set aside", None: "documents do not decide"}[answer.get("agrees")]
                moves[f"PC {pc} -> {decision['source']} by {decision['decidedBy']} ({agrees}; PC may decide: {decision['pcMayDecide']})"] += 1
                if decision["source"] != pc:
                    by_dealer[f"{row['dealer']} / {pc} -> {decision['source']} / file {'closed' if row['closed'] else 'open'}"] += 1
                    premium = float(row["premium"] or 0) > 0
                    before = ("WITH_EW_INSURANCE" if float(row["ew"] or 0) > 0 else "WITH_INSURANCE") if pc == "INHOUSE" else "BASE"
                    after = _grid_tier(c, tenant_id=T, journey_id=row["journey_id"])
                    tiers[f"grid tier {before} -> {after} / Deal has an insurance line: {'yes' if premium else 'no'}"] += 1
        except Exception as error:  # noqa: BLE001
            moves[f"error {type(error).__name__}"] += 1
    print("Diagnose with the change:", j(dict(sorted(moves.items()))), "seconds", int(time.monotonic() - started))
    print("Diagnose bookings whose insurance changes:", j(dict(sorted(by_dealer.items()))))
    print("Diagnose their dealer-grid tier:", j(dict(sorted(tiers.items()))))

    # the missing-receipt ask on the deliveries short of the NDC
    asked = c.execute(text("""
        SELECT COALESCE(s.control_status, 'no check state') AS check_state,
               EXISTS (SELECT 1 FROM auditcore.p2_tasks k WHERE k.tenant_id=g.tenant_id AND k.journey_id=g.journey_id
                        AND k.source_code='PAYMENT_RECEIPT_MISSING'
                        AND k.task_status NOT IN ('VERIFIED_COMPLETE', 'CANCELLED', 'FAILED', 'DEAD_LETTER')) AS open_task,
               EXISTS (SELECT 1 FROM auditcore.p2_tasks k WHERE k.tenant_id=g.tenant_id AND k.journey_id=g.journey_id
                        AND k.task_type='STATEMENT_ROWS_DO_NOT_ADD_UP'
                        AND k.task_status NOT IN ('VERIFIED_COMPLETE', 'CANCELLED', 'FAILED', 'DEAD_LETTER')) AS reading_task,
               count(*) AS n
        FROM auditcore.p2_stage_gate_state g
        LEFT JOIN auditcore.p2_control_state s ON s.tenant_id=g.tenant_id AND s.journey_id=g.journey_id
             AND s.control_code='PAYMENT_RECEIPT_MISSING'
        WHERE g.tenant_id=:t AND g.stage_code='DELIVERY' AND g.gate_key='MONEY_EQUALS_BILLED'
          AND g.details->>'state' IN ('FAIL', 'SKIPPED') AND g.details ? 'difference'
          AND CAST(g.details->>'difference' AS numeric) <= -100
        GROUP BY 1, 2, 3"""), {"t": T}).all()
    for check_state, open_task, reading_task, n in asked:
        state[f"missing-receipt check {check_state} / its task open: {'yes' if open_task else 'no'} / "
              f"NDC rows-do-not-add-up task open: {'yes' if reading_task else 'no'}"] += n
    print("Diagnose deliveries short of the NDC, what the PC is asked:", j(dict(sorted(state.items()))))
