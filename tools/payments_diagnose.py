"""Read-only: the PC's insurance answers the documents contradict, each by what stands behind the
two sides -- how the answer was given, whether the policy's codes were read, where the dealer's
code came from, what the NDC's insurance row shows. Counts and type names only; no codes, no
customer details, no references."""
from __future__ import annotations

import json
import os
from collections import Counter

from sqlalchemy import create_engine, text

from audit_core import uc03_insurance_source as insurance
from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import line_rows, load_ledger_documents

T = "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572"
engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})


def j(value):
    return json.dumps(value, default=str, sort_keys=True)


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
    answered = c.execute(text("""
        SELECT r.journey_id, r.insurance_source, r.agent_intermediary_code, r.misp_code, j.dealer_id,
               split_part(d.dealer_name, ' ', 1) AS dealer,
               (SELECT e.details->>'via' FROM auditcore.p2_activity_events e
                 WHERE e.tenant_id=r.tenant_id AND e.journey_id=r.journey_id AND e.event_type='INSURANCE_SOURCE_SET'
                 ORDER BY e.created_at_utc DESC LIMIT 1) AS via,
               (SELECT k.completion_result FROM auditcore.p2_tasks k
                 WHERE k.tenant_id=r.tenant_id AND k.journey_id=r.journey_id AND k.task_type='INSURANCE_SOURCE_CONFIRM'
                   AND k.task_status='VERIFIED_COMPLETE' ORDER BY k.updated_at_utc DESC LIMIT 1) AS answer
        FROM auditcore.insurance_records r
        JOIN auditcore.journeys j ON j.tenant_id=r.tenant_id AND j.journey_id=r.journey_id
        JOIN auditcore.dealers d ON d.tenant_id=j.tenant_id AND d.dealer_id=j.dealer_id
        WHERE r.tenant_id=:t AND r.insurance_source IS NOT NULL"""), {"t": T}).mappings().all()
    codes = c.execute(text("""
        SELECT dealer_id, normalized_code, journey_id, task_id, confirmed_by_actor_id,
               (SELECT count(*) FROM auditcore.insurance_records r
                 WHERE r.tenant_id=k.tenant_id AND (
                   upper(regexp_replace(COALESCE(r.misp_code, ''), '[^A-Za-z0-9]', '', 'g')) = k.normalized_code OR
                   upper(regexp_replace(COALESCE(r.agent_intermediary_code, ''), '[^A-Za-z0-9]', '', 'g')) = k.normalized_code)) AS policies
        FROM auditcore.dealer_insurance_codes k WHERE k.tenant_id=:t"""), {"t": T}).mappings().all()
    print("Diagnose dealer insurance codes on record:", len(codes), j(Counter(
        ("learned from a PC answer" if r["task_id"] or r["journey_id"] else "entered as the dealer's")
        + (" / on 10 or more policies" if r["policies"] >= 10 else " / on 2-9 policies" if r["policies"] >= 2
           else " / on 1 policy" if r["policies"] == 1 else " / on no policy") for r in codes)))
    by_code = {(str(r["dealer_id"]), str(r["normalized_code"])): r for r in codes}
    inhouse_side, self_side = Counter(), Counter()
    for row in answered:
        try:
            with c.begin_nested():
                verdict = insurance.document_verdict(c, tenant_id=T, journey_id=row["journey_id"])
                pc = "INHOUSE" if str(row["insurance_source"]).upper() == "INHOUSE" else "SELF"
                if verdict is None or verdict["source"] == pc:
                    continue
                policy_codes = [insurance.normalize_code(row[k]) for k in ("misp_code", "agent_intermediary_code") if row[k]]
                read = "policy codes read" if policy_codes else "no code read on the policy"
                via = str(row["via"] or "?")
                if pc == "INHOUSE":
                    written = [insurance.normalize_code(x) for x in ((row["answer"] or {}).get("codes") or [])]
                    known = insurance.dealer_codes(c, tenant_id=T, dealer_id=row["dealer_id"])
                    elsewhere = [w for w in written if w in known and (
                        (r := by_code.get((str(row["dealer_id"]), w))) is not None
                        and (str(r["journey_id"]) != str(row["journey_id"]) or r["policies"] >= 2))]
                    code = ("the code the PC wrote is the dealer's, known from other policies" if elsewhere else
                            "the code the PC wrote is known only from this answer" if any(w in known for w in written) else
                            "the code the PC wrote is not on record as the dealer's" if written else "no code written")
                    rows_ = []
                    for document in load_ledger_documents(c, tenant_id=T, journey_id=row["journey_id"]):
                        for line in line_rows(document["fields"].get("line_items")):
                            label = " ".join(str(line.get("particulars_raw") or "").upper().split())
                            if label.startswith("INSURANCE"):
                                amount = line.get("debit_amount") or line.get("credit_amount") or line.get("amount")
                                rows_.append("with an amount" if insurance._dec(amount) else "with no amount")
                    ndc = ("NDC has an insurance row " + (" and ".join(sorted(set(rows_))))) if rows_ else "NDC has no insurance row"
                    inhouse_side[f"{row['dealer']} / via {via} / {read} / {code} / {ndc}"] += 1
                else:
                    kind = basis_kind(verdict["basis"])
                    detail = ""
                    if kind == "dealer's code on the policy":
                        hit = next((by_code.get((str(row["dealer_id"]), p)) for p in policy_codes
                                    if (str(row["dealer_id"]), p) in by_code), None)
                        if hit is None:
                            detail = " / read a character or two off the dealer's code"
                        else:
                            detail = (" / code " + ("learned from a PC answer" if hit["task_id"] or hit["journey_id"] else "entered as the dealer's")
                                      + (", on 10 or more policies" if hit["policies"] >= 10 else ", on 2-9 policies"
                                         if hit["policies"] >= 2 else ", on this policy only"))
                    self_side[f"{row['dealer']} / via {via} / documents: {kind}{detail}"] += 1
        except Exception as error:  # noqa: BLE001
            self_side[f"error {type(error).__name__}"] += 1
    print("Diagnose PC said in-house, documents show Self:", j(dict(sorted(inhouse_side.items()))))
    print("Diagnose PC said Self, documents show in-house:", j(dict(sorted(self_side.items()))))
