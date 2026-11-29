"""One-shot, READ ONLY (29 Nov 2026): every booking whose consumer offer is above the scheme's
cash -- does its NDC charge the accessories the scheme gives free, or is the kit taken as cash?
Sharded (SHARD of SHARDS). No customer name printed."""
from __future__ import annotations

import json
import os
import time
from collections import Counter, defaultdict
from decimal import Decimal

from sqlalchemy import create_engine, text

from audit_core import uc03_discount_given as dg
from audit_core.db import set_tenant_context
from audit_core.uc03_p2_journey360 import _dec, deal
from audit_core.uc03_statement_totals import charges_in_doubt

T = os.environ["TENANT_ID"]
SHARD, SHARDS = int(os.environ.get("SHARD", "0")), int(os.environ.get("SHARDS", "1"))
BUDGET = float(os.environ.get("SCAN_SECONDS", "900"))
NAMED = {"UTK-SR-261030-001", "UTK-PP-261104-004", "UTK-PP-261023-008"}
CHARGE_OF = {"ACCESSORIES_KIT": "accessories_cost", "EXT_WARRANTY_4TH_YR": "additional_warranty_amount",
             "EXT_WARRANTY_4TH_5TH_YR": "additional_warranty_amount"}


def j(v):
    return json.dumps(v, default=str, ensure_ascii=False)


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=120000"})
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        rows = c.execute(text("""
            SELECT DISTINCT j.journey_id, j.journey_reference, d.dealer_name
            FROM auditcore.journeys j
            JOIN auditcore.discount_applications da ON da.tenant_id=j.tenant_id AND da.journey_id=j.journey_id
            LEFT JOIN auditcore.dealers d ON d.tenant_id=j.tenant_id AND d.dealer_id=j.dealer_id
            WHERE j.tenant_id=:t AND (
                  (da.discount_key='CASH_DISCOUNT' AND COALESCE(da.actual_discount_amount,0)
                       - COALESCE(da.standard_eligible_amount,0) > 100)
                  OR j.journey_reference = ANY(:named))
              AND NOT EXISTS (
                SELECT 1 FROM auditcore.journey_stage_states bs WHERE bs.tenant_id=j.tenant_id AND bs.journey_id=j.journey_id
                  AND bs.stage_code='BOOKING' AND (bs.business_status IN ('BOOKING_CANCELLED','DUPLICATE_BOOKING')
                       OR bs.closure_disposition='NO_DELIVERY'))
            ORDER BY j.journey_id"""), {"t": T, "named": list(NAMED)}).all()
        mine = [r for i, r in enumerate(rows) if i % SHARDS == SHARD]
        print(f"CANDIDATES {len(rows)} | shard {SHARD}/{SHARDS}: {len(mine)}")
        counts: Counter = Counter()
        by_dealer: dict[str, Counter] = defaultdict(Counter)
        examples: dict[str, list[str]] = defaultdict(list)
        started, scanned, failed = time.monotonic(), 0, 0
        for journey_id, ref, dealer in mine:
            if time.monotonic() - started > BUDGET:
                break
            try:
                with c.begin_nested():
                    view = deal(c, tenant_id=T, journey_id=journey_id)
                    in_doubt = charges_in_doubt(c, tenant_id=T, journey_id=journey_id)
            except Exception:  # noqa: BLE001
                failed += 1
                continue
            scanned += 1
            discounts = view.get("discounts") or []
            charge = {r["key"]: r for g in view.get("categories") or [] for r in g.get("components") or []}
            item = next((i for i in dg.assess(discounts, in_doubt) if i["row"]["key"] == dg.CASH_KEY), None)
            cash_row = next((r for r in discounts if r.get("key") == dg.CASH_KEY), None)
            if ref in NAMED:
                acc = charge.get("accessories_cost") or {}
                print("NAMED", ref, j({"consumer": {k: (cash_row or {}).get(k) for k in ("entitled", "billed", "current", "flags")},
                                         "listStatus": None if item is None else item["status"],
                                         "schemeAvailed": None if item is None else item.get("schemeAvailed"),
                                         "accessories": {k: acc.get(k) for k in ("standard", "billed", "current", "notTaken", "ndcNote", "freeSplit")},
                                         "accessoriesSources": [(s.get("documentType"), s.get("amount")) for s in acc.get("sources") or []],
                                         "kit": {k: v for r in discounts if r.get("key") == dg.KIT_KEY for k, v in r.items() if k in ("entitled", "billed", "current", "eligibility", "flags")}}))
            if item is None:
                counts["consumer line not judged (not counted / no figure)"] += 1
                continue
            given, cash_entitled = item["given"], dg.entitled(item["row"])
            above = given - cash_entitled
            if above <= dg.LINE_TOLERANCE:
                counts["consumer offer within the scheme's cash"] += 1
                continue
            availed = item.get("schemeAvailed")
            if item["status"] in (dg.UNKNOWN, dg.READING_IN_DOUBT):
                kind = f"above the cash, list says {item['status']}"
            elif not availed:
                kind = "above the cash, no kit to absorb it: EXCESS today"
            else:
                # how much of each in-kind benefit taken into the package is charged on the Deal
                covered = Decimal(0)
                used = Decimal(0)
                for taken in availed["inKind"]:
                    row = charge.get(CHARGE_OF.get(taken["key"], ""), {})
                    charged = _dec(row.get("current")) or Decimal(0)
                    if row.get("notTaken") or row.get("excluded"):
                        charged = Decimal(0)
                    used += taken["amount"]
                    covered += min(taken["amount"], charged)
                rest = item["status"] == dg.OVER
                if covered >= used - dg.LINE_TOLERANCE:
                    kind = "kit absorbed today: NDC CHARGES the accessories / warranty (taken off, in kind)"
                elif covered <= dg.LINE_TOLERANCE:
                    kind = "kit absorbed today: NOTHING charged for it (kit taken as cash)"
                else:
                    kind = "kit absorbed today: PARTLY charged"
                if rest:
                    kind += " + more above the package (already excess)"
                detail = f"given {given} cash {cash_entitled} inKind {[(t['key'], str(t['amount'])) for t in availed['inKind']]} charged {covered}"
                if len(examples[kind]) < 10:
                    examples[kind].append(f"{ref} {detail}")
            counts[kind] += 1
            by_dealer[kind][dealer or "?"] += 1
        print(f"SCANNED {scanned} of {len(mine)} (failed {failed}) in {time.monotonic() - started:.0f}s")
        for kind in sorted(counts):
            print(f"RESULT|{kind}|{counts[kind]}|{j(dict(by_dealer.get(kind, {})))}")
            for example in examples.get(kind, []):
                print("   ", example)


if __name__ == "__main__":
    main()
