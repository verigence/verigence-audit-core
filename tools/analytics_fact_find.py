"""Read-only: why the Analytics figures differ from Audit Core's own screens, and what the live
data holds for a delivered-only (VIN on file) analytics view. Counts, dealership / outlet / model
names and column headers only; no customer or staff names, no references. Never writes."""
from __future__ import annotations

import json
import os
import re
import time
from collections import Counter, defaultdict
from statistics import median

from sqlalchemy import create_engine, text

from audit_core import uc03_p2_insights as ins
from audit_core.db import set_tenant_context
from audit_core.uc03_delivery_start import delivery_started_ids

engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})


def j(label, value):
    print(f"## {label}: " + json.dumps(value, default=str, sort_keys=True), flush=True)


def rows(c, sql, **p):
    return [dict(r) for r in c.execute(text(sql), p).mappings().all()]


with engine.connect() as c:
    projects = rows(c, "SELECT tenant_id, project_name FROM auditcore.projects ORDER BY project_name")
    j("projects", [(p["tenant_id"], p["project_name"]) for p in projects])

for p in projects:
    T = p["tenant_id"]
    with engine.connect() as c:
        set_tenant_context(c, T)
        n = c.execute(text("SELECT count(*) FROM auditcore.journeys WHERE tenant_id=:t"), {"t": T}).scalar_one()
        if n < 200:
            j(f"skip {p['project_name']}", n)
            continue
        print(f"\n==================== {p['project_name']} ({n} journeys)", flush=True)
        t0 = time.time()
        facts = ins.load_facts(c, tenant_id=T)
        j("load_facts seconds", round(time.time() - t0, 1))
        by = {f["journeyId"]: f for f in facts}
        t0 = time.time()
        rule = delivery_started_ids(c, tenant_id=T, journey_ids=list(by))
        j("delivery rule seconds", round(time.time() - t0, 1))

        # ---- A. the sync gap
        live = len(facts)
        A = {
            "liveJourneys": live,
            "analytics.deliveryStarted(stage row)": sum(f["deliveryStarted"] for f in facts),
            "analytics.delivered(delivery date)": sum(f["deliveredOn"] is not None for f in facts),
            "analytics.statementDeals(penetration basis)": sum(f["statement"] for f in facts),
            "analytics.billedDeals(discount basis)": sum(f["dealSheet"] for f in facts),
            "auditcore.deliveries(VIN/chassis rule)": len(rule),
            "stageStarted_not_delivery": sum(f["deliveryStarted"] and f["journeyId"] not in rule for f in facts),
            "delivery_not_stageStarted": sum((not f["deliveryStarted"]) and f["journeyId"] in rule for f in facts),
            "statement_not_delivery": sum(f["statement"] and f["journeyId"] not in rule for f in facts),
            "dealSheet_not_delivery": sum(f["dealSheet"] and f["journeyId"] not in rule for f in facts),
            "delivery_without_statement": sum((not f["statement"]) and f["journeyId"] in rule for f in facts),
            "delivery_without_dealSheet": sum((not f["dealSheet"]) and f["journeyId"] in rule for f in facts),
            "deliveredOn_not_delivery": sum(f["deliveredOn"] is not None and f["journeyId"] not in rule for f in facts),
            "delivery_without_deliveredOn": sum(f["deliveredOn"] is None and f["journeyId"] in rule for f in facts),
        }
        j("A.sync", A)
        # discounts given on journeys that are not deliveries (count in Analytics' discount totals today)
        nd = [f for f in facts if f["dealSheet"] and f["journeyId"] not in rule]
        j("A.discount on non-deliveries", {"journeys": len(nd), "given": round(sum(ins._given(f) for f in nd))})
        dd = [f for f in facts if f["journeyId"] in rule]
        j("A.discount on deliveries", {"journeys": len(dd), "withDealSheet": sum(f["dealSheet"] for f in dd),
                                       "given": round(sum(ins._given(f) for f in dd if f["dealSheet"]))})
        per_dealer = defaultdict(Counter)
        for f in facts:
            d = per_dealer[f["dealer"]]
            d["live"] += 1
            d["stageStarted"] += f["deliveryStarted"]
            d["delivery"] += f["journeyId"] in rule
            d["statement"] += f["statement"]
            d["deliveryWithStatement"] += f["statement"] and f["journeyId"] in rule
        j("A.per dealer", {k: dict(v) for k, v in per_dealer.items()})

        # ---- B. classification, VIN, age
        cls = {str(r["journey_id"]): r for r in rows(c, """
            SELECT journey_id, deal_type, deal_type_decided_by, vin_pending, vin_used, vin_manufacture_month,
                   age_reference_date, age_reference_kind, vehicle_age_days, customer_type, insurance_type
            FROM auditcore.journey_classifications WHERE tenant_id=:t""", t=T)}
        vr = {str(r["journey_id"]): r for r in rows(c, """
            SELECT journey_id, vin, chassis_number FROM auditcore.vehicle_records WHERE tenant_id=:t""", t=T)}
        B = Counter()
        for jid in rule:
            k = cls.get(jid)
            B["deliveries"] += 1
            B["classified row"] += k is not None
            if k:
                B[f"dealType={k['deal_type']}"] += 1
                B[f"decidedBy={k['deal_type_decided_by']}"] += 1
                B["vin_used"] += k["vin_used"] is not None
                B["vin_month"] += k["vin_manufacture_month"] is not None
                B["age_days"] += k["vehicle_age_days"] is not None
                B[f"ageRef={k['age_reference_kind']}"] += 1
                B[f"custType={k['customer_type']}"] += 1
                B[f"insType={k['insurance_type']}"] += 1
            v = vr.get(jid)
            B["vehicle_record vin17"] += bool(v and v["vin"] and len(re.sub(r'[^A-Z0-9]', '', v["vin"].upper())) == 17)
            B["vehicle_record chassis only"] += bool(v and not v["vin"] and v["chassis_number"])
        j("B.classification of deliveries", dict(B))
        nonrule = Counter()
        for f in facts:
            if f["journeyId"] in rule:
                continue
            k = cls.get(f["journeyId"])
            nonrule[f"dealType={k['deal_type'] if k else 'norow'}"] += 1
        j("B.deal type of bookings (not deliveries)", dict(nonrule))

        bands = (("0-30", 0, 31), ("31-60", 31, 61), ("61-89", 61, 90), ("90-179", 90, 180), ("180-364", 180, 365), ("365+", 365, 10**6))
        def band(a):
            for lab, lo, hi in bands:
                if lo <= a < hi:
                    return lab
            return "neg"
        age_dealer = defaultdict(Counter)
        age_model = defaultdict(list)
        age_disc = defaultdict(list)
        made = Counter()
        for jid in rule:
            k, f = cls.get(jid), by[jid]
            if not k or k["vehicle_age_days"] is None:
                age_dealer[f["dealer"]]["noAge"] += 1
                continue
            a = k["vehicle_age_days"]
            age_dealer[f["dealer"]][band(a)] += 1
            age_dealer[f["dealer"]]["_n"] += 1
            age_dealer[f["dealer"]]["_sum"] += a
            age_model[f["model"] or "Model not resolved"].append(a)
            made[str(k["vin_manufacture_month"])[:7]] += 1
            if f["dealSheet"]:
                age_disc[band(a)].append(ins._given(f))
        j("B.age at sale by dealer", {k: dict(v) for k, v in age_dealer.items()})
        j("B.VIN manufacture month", dict(sorted(made.items())))
        j("B.age by model (n, median, max, >=90)", {m: (len(v), median(v), max(v), sum(x >= 90 for x in v))
                                                     for m, v in sorted(age_model.items(), key=lambda kv: -len(kv[1]))[:30]})
        j("B.discount by age band (n, mean, median)", {b: (len(v), round(sum(v) / len(v)), round(median(v))) for b, v in age_disc.items()})

        # ---- C. inscope vs outscope discount by model (deliveries with a deal sheet)
        sound = ins.price_check(facts)
        tab = defaultdict(lambda: defaultdict(lambda: Counter()))
        for jid in rule:
            f, k = by[jid], cls.get(jid)
            if not f["dealSheet"]:
                continue
            dt = (k or {}).get("deal_type") or "NOT_SET"
            cell = tab[f["model"] or "Model not resolved"][dt]
            cell["n"] += 1
            cell["given"] += round(ins._given(f))
            cell["discounted"] += ins._given(f) > 0
            if sound(f):
                cell["ex"] += round(f["exShowroom"])
                cell["givenPriced"] += round(ins._given(f))
            for line in f["verdicts"]:
                if line["status"] == ins.OVER:
                    cell["overLines"] += 1
                    cell["overAmt"] += round(line["variance"] or 0)
            cell["overJourneys"] += any(l["status"] == ins.OVER for l in f["verdicts"])
            cell["hasVerdicts"] += bool(f["verdicts"])
        tot = defaultdict(Counter)
        for m, d in tab.items():
            for dt, cell in d.items():
                tot[dt].update(cell)
        j("C.scope totals", {k: dict(v) for k, v in tot.items()})
        j("C.scope by model", {m: {dt: dict(cell) for dt, cell in d.items()}
                               for m, d in sorted(tab.items(), key=lambda kv: -sum(x["n"] for x in kv[1].values()))[:30]})
        j("C.verdict statuses on deliveries", dict(Counter(l["status"] for jid in rule for l in by[jid]["verdicts"])))
        j("C.discount keys on deliveries", dict(Counter(d["key"] for jid in rule for d in by[jid]["discounts"]).most_common(25)))

        # ---- D. sales consultant
        sp = rows(c, """
            SELECT DISTINCT ON (f.journey_id) f.journey_id, f.effective_value #>> '{}' AS v,
                   COALESCE(f.is_modified, false) AS modified, e.document_type_key AS doc
            FROM auditcore.journey_document_extracted_fields f
            JOIN auditcore.evidence e ON e.tenant_id=f.tenant_id AND e.journey_id=f.journey_id
             AND e.di_document_id=f.di_document_id AND e.association_status='ACTIVE'
            WHERE f.tenant_id=:t AND f.field_key='sales_person' AND f.effective_value IS NOT NULL
              AND jsonb_typeof(f.effective_value)='string' AND btrim(f.effective_value #>> '{}') <> ''
            ORDER BY f.journey_id, COALESCE(f.is_modified,false) DESC, (f.reviewed_at_utc IS NOT NULL) DESC,
                     f.confidence_score DESC NULLS LAST, f.updated_at_utc DESC""", t=T)
        spm = {str(r["journey_id"]): r for r in sp}
        dms = rows(c, """
            SELECT DISTINCT ON (r.journey_id) r.journey_id, r.consultant, r.match_basis,
                   NULLIF(r.raw::jsonb ->> 'CUSTOMER MAILINGPOSTALCODE','') AS pin
            FROM auditcore.p2_dms_dump_rows r
            JOIN auditcore.p2_dms_dumps u ON u.tenant_id=r.tenant_id AND u.dump_id=r.dump_id
            WHERE r.tenant_id=:t AND r.journey_id IS NOT NULL AND r.dump_kind='BOOKING' AND r.outcome='MATCHED'
              AND u.status='ACTIVE'
            ORDER BY r.journey_id, (r.match_basis IN ('BOOKING_NUMBER','ENQUIRY_NUMBER')) DESC,
                     u.business_date DESC, u.uploaded_at_utc DESC""", t=T)
        dmsm = {str(r["journey_id"]): r for r in dms}
        def norm(v):
            return re.sub(r"[^A-Z ]", "", re.sub(r"\s+", " ", str(v or "").upper())).strip()
        D = Counter()
        names = defaultdict(Counter)
        for jid in rule:
            f = by[jid]
            a, b = spm.get(jid), dmsm.get(jid)
            D["deliveries"] += 1
            D["field sales_person"] += a is not None
            D["field modified(by DMS/person)"] += bool(a and a["modified"])
            D["dms row matched"] += b is not None
            D["dms consultant"] += bool(b and (b["consultant"] or "").strip())
            D["either"] += bool(a or (b and (b["consultant"] or "").strip()))
            D["both and same"] += bool(a and b and norm(a["v"]) and norm(a["v"]) == norm(b["consultant"]))
            D["both and differ"] += bool(a and b and norm(b["consultant"]) and norm(a["v"]) != norm(b["consultant"]))
            name = norm((b or {}).get("consultant")) or norm((a or {}).get("v"))
            if name:
                names[f["dealer"]][name] += 1
        j("D.sales consultant coverage on deliveries", dict(D))
        j("D.consultants per dealer (distinct, deliveries per consultant: max/median, with>=5)",
          {d: (len(v), max(v.values()), median(v.values()), sum(x >= 5 for x in v.values())) for d, v in names.items()})
        j("D.match_basis of dms booking rows", dict(Counter(r["match_basis"] for r in dms)))

        # ---- E. DMS PIN
        master = ins.pin_master(c)
        E = Counter()
        for jid, f in by.items():
            b = dmsm.get(jid)
            pin = (b or {}).get("pin") or ""
            pin = pin.strip()[:6] if re.fullmatch(r"[1-9]\d{5}(\.0)?", pin.strip()) else ""
            tag = "delivery" if jid in rule else "booking"
            E[f"{tag}.n"] += 1
            E[f"{tag}.kycPin"] += bool(f["pin"])
            E[f"{tag}.dmsPin"] += bool(pin)
            E[f"{tag}.dmsPin in master"] += pin in master
            E[f"{tag}.both"] += bool(pin and f["pin"])
            E[f"{tag}.same pin"] += bool(pin and f["pin"] == pin)
            E[f"{tag}.same district"] += bool(pin in master and f["pin"] in master
                                              and master[pin]["district"] == master[f["pin"]]["district"])
            E[f"{tag}.dms only"] += bool(pin and not f["pin"])
        j("E.DMS PIN vs KYC PIN", dict(E))
        allrows = rows(c, """
            SELECT d.dealer_name, r.dump_kind, count(*) AS n,
                   count(*) FILTER (WHERE NULLIF(r.raw::jsonb ->> 'CUSTOMER MAILINGPOSTALCODE','') IS NOT NULL) AS with_pin,
                   count(DISTINCT COALESCE(NULLIF(r.booking_number,''), NULLIF(r.dms_booking_number,''))) AS bookings,
                   count(*) FILTER (WHERE r.journey_id IS NOT NULL) AS matched,
                   min(u.business_date) AS first_day, max(u.business_date) AS last_day, count(DISTINCT u.dump_id) AS dumps
            FROM auditcore.p2_dms_dump_rows r
            JOIN auditcore.p2_dms_dumps u ON u.tenant_id=r.tenant_id AND u.dump_id=r.dump_id AND u.status='ACTIVE'
            JOIN auditcore.dealers d ON d.tenant_id=r.tenant_id AND d.dealer_id=r.dealer_id
            WHERE r.tenant_id=:t GROUP BY 1,2 ORDER BY 1,2""", t=T)
        j("E.active dump rows", allrows)
        keys = rows(c, """
            SELECT r.dump_kind, k AS key, count(*) AS n, count(*) FILTER (WHERE NULLIF(btrim(r.raw::jsonb ->> k),'') IS NOT NULL) AS filled,
                   count(DISTINCT r.raw::jsonb ->> k) AS distinct_values
            FROM auditcore.p2_dms_dump_rows r
            JOIN auditcore.p2_dms_dumps u ON u.tenant_id=r.tenant_id AND u.dump_id=r.dump_id AND u.status='ACTIVE'
            CROSS JOIN LATERAL jsonb_object_keys(r.raw::jsonb) k
            WHERE r.tenant_id=:t GROUP BY 1,2 ORDER BY 1,2""", t=T)
        j("E.dump columns (kind, header, rows, filled, distinct)", [(r["dump_kind"], r["key"], r["n"], r["filled"], r["distinct_values"]) for r in keys])
        # low-cardinality headers: their values are categories (lead source, fuel, colour...), not people
        for r in keys:
            if 1 < r["distinct_values"] <= 25 and not re.search(r"NAME|MOBILE|PHONE|EMAIL|ADDRESS|CONSULTANT|PAN|GST", r["key"].upper()):
                vals = rows(c, """
                    SELECT r.raw::jsonb ->> :k AS v, count(*) AS n FROM auditcore.p2_dms_dump_rows r
                    JOIN auditcore.p2_dms_dumps u ON u.tenant_id=r.tenant_id AND u.dump_id=r.dump_id AND u.status='ACTIVE'
                    WHERE r.tenant_id=:t AND r.dump_kind=:kind GROUP BY 1 ORDER BY 2 DESC LIMIT 25""", t=T, k=r["key"], kind=r["dump_kind"])
                j(f"E.values {r['dump_kind']}.{r['key']}", [(x["v"], x["n"]) for x in vals])

        # ---- F. months, models, misc
        mon = defaultdict(Counter)
        dl = rows(c, """
            SELECT j.journey_id,
              (SELECT CAST(btrim(f.effective_value::text, '"') AS date)
                 FROM auditcore.evidence e JOIN auditcore.journey_document_extracted_fields f
                   ON f.tenant_id=e.tenant_id AND f.journey_id=e.journey_id AND f.di_document_id=e.di_document_id
                WHERE e.tenant_id=j.tenant_id AND e.journey_id=j.journey_id AND e.association_status='ACTIVE'
                  AND e.document_type_key='gate_pass' AND f.field_key='delivery_date'
                  AND btrim(f.effective_value::text, '"') ~ '^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]$'
                ORDER BY e.linked_at_utc DESC LIMIT 1) AS gate_pass_date,
              CAST(dl.actual_delivered_at AS date) AS recorded,
              CAST(COALESCE(dst.first_started_at_utc, j.created_at_utc) AT TIME ZONE 'Asia/Kolkata' AS date) AS started
            FROM auditcore.journeys j
            LEFT JOIN auditcore.deliveries dl ON dl.tenant_id=j.tenant_id AND dl.journey_id=j.journey_id
            LEFT JOIN auditcore.journey_stage_states dst ON dst.tenant_id=j.tenant_id AND dst.journey_id=j.journey_id AND dst.stage_code='DELIVERY'
            WHERE j.tenant_id=:t""", t=T)
        src = Counter()
        seen = set()
        for r in dl:
            jid = str(r["journey_id"])
            if jid not in rule or jid in seen:
                continue
            seen.add(jid)
            k = cls.get(jid)
            day = r["gate_pass_date"] or r["recorded"] or r["started"]
            src["gate_pass" if r["gate_pass_date"] else "recorded" if r["recorded"] else "started"] += 1
            src["invoice ref in classification"] += bool(k and k["age_reference_kind"] == "invoice")
            mon[str(day)[:7]][by[jid]["dealer"]] += 1
        j("F.delivery date source", dict(src))
        j("F.deliveries by month and dealer", {m: dict(v) for m, v in sorted(mon.items())})
        bk = defaultdict(Counter)
        for f in facts:
            if f["journeyId"] not in rule and f["bookingDate"]:
                bk[str(f["bookingDate"])[:7]][f["dealer"]] += 1
        j("F.open bookings by booking month and dealer", {m: dict(v) for m, v in sorted(bk.items())})
        j("F.deliveries by model", Counter(by[x]["model"] or "Model not resolved" for x in rule).most_common(40))
        j("F.deliveries by category", dict(Counter(by[x]["category"] or "-" for x in rule)))
        j("F.product take on deliveries with statement", {
            "n": sum(by[x]["statement"] for x in rule),
            **{k: sum(ins._taken(by[x], k) for x in rule if by[x]["statement"]) for k, _l, _h in ins.PRODUCTS}})
        j("F.insurance channel on deliveries", dict(Counter(by[x]["channel"] for x in rule)))
        j("F.outlets", len({f["outletId"] for f in facts}))
        j("F.geo boundaries", [(b["key"], b["type"]) for b in ins.boundaries(c)])
        ex = rows(c, """SELECT table_name, column_name FROM information_schema.columns
                        WHERE table_schema='auditcore' AND table_name IN ('bookings','deliveries','vehicle_records','journey_products','dealers','dealer_outlets')
                        ORDER BY 1, ordinal_position""")
        cols = defaultdict(list)
        for r in ex:
            cols[r["table_name"]].append(r["column_name"])
        j("F.columns", cols)
        j("F.bookings codes", rows(c, """SELECT count(*) n, count(lead_source_code) lead, count(deal_source_code) src,
              count(sales_staff_id) staff, count(expected_delivery_date) exp FROM auditcore.bookings WHERE tenant_id=:t""", t=T))
