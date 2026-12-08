"""Read-only fact-find (2026-12-08): (A) why the deliveries the Journey list shows differ from
Analytics; (B) insurance, (C) accessories, (D) customer age groups -- what the live data can
say. Counts, rupee aggregates, dealership / model / insurer names only; no customer or staff
names, no references. Never writes."""
from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from datetime import UTC, date, datetime
from statistics import median

from sqlalchemy import create_engine, text

from audit_core import uc03_p2_insights as ins
from audit_core import uc03_p2_journey_views as views
from audit_core import uc03_p2_principal_insights as pr
from audit_core.db import set_tenant_context
from audit_core.uc03_p2_dates import parse_extracted_date, programme_date_floor

engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=300000"})
now = datetime.now(UTC)
today = now.date()


def j(label, value):
    print(f"## {label}: " + json.dumps(value, default=str, sort_keys=True), flush=True)


def rows(c, sql, **p):
    return [dict(r) for r in c.execute(text(sql), p).mappings().all()]


def med(v):
    v = [x for x in v if x is not None]
    return round(median(v)) if v else None


def avg(v):
    v = [x for x in v if x is not None]
    return round(sum(v) / len(v)) if v else None


def pct(a, b):
    return round(100.0 * a / b, 1) if b else None


with engine.connect() as c:
    tenants = rows(c, "SELECT tenant_id, project_name FROM auditcore.projects ORDER BY project_name")

for t in tenants:
    T = t["tenant_id"]
    with engine.connect() as c:
        set_tenant_context(c, T)
        n = c.execute(text("SELECT count(*) FROM auditcore.journeys WHERE tenant_id=:t"), {"t": T}).scalar_one()
        if n < 200:
            continue
        print(f"\n==================== {t['project_name']} ({n} journeys)", flush=True)
        facts = ins.load_facts(c, tenant_id=T)
        pr.load_extras(c, tenant_id=T, facts=facts, today=today)
        by = {f["journeyId"]: f for f in facts}
        D = [f for f in facts if f["delivered"]]

        # ------------------------------------------------------------------ A. the variance
        floor = programme_date_floor() or date(1900, 1, 1)
        lst = rows(c, f"""
            SELECT j.journey_id, d.dealer_name, bm.booking_date, bm.delivery_date, ({views._DELIVERED_J}) AS rule,
                   (SELECT string_agg(DISTINCT st.business_status, ',') FROM auditcore.journey_stage_states st
                     WHERE st.tenant_id=j.tenant_id AND st.journey_id=j.journey_id
                       AND st.business_status IN ('BOOKING_CANCELLED','DUPLICATE_BOOKING')) AS dead
            FROM {views._JOURNEY_FROM_SQL}
            {views._business_dates_lateral('true')}
            WHERE j.tenant_id = :tenant_id""", tenant_id=T, date_floor=floor, timezone="Asia/Kolkata")
        seen = {}
        for r in lst:
            seen.setdefault(str(r["journey_id"]), r)
        L = list(seen.values())
        list_del = [r for r in L if r["delivery_date"] is not None]
        A = {
            "journeys in list": len(L), "analytics live journeys": len(facts),
            "LIST deliveries (delivery date not null)": len(list_del),
            "LIST bookings": len(L) - len(list_del),
            "ANALYTICS principal deliveries": len(D),
            "rule true (all journeys)": sum(1 for r in L if r["rule"]),
            "list delivery but rule false (gate pass / recorded date, no VIN)": sum(1 for r in list_del if not r["rule"]),
            "list delivery, cancelled or duplicate": sum(1 for r in list_del if r["dead"]),
            "list delivery not in analytics facts": sum(1 for r in list_del if str(r["journey_id"]) not in by),
            "list delivery in facts but analytics says booking": sum(1 for r in list_del if str(r["journey_id"]) in by and not by[str(r["journey_id"])]["delivered"]),
            "analytics delivery but list says booking": sum(1 for r in L if r["delivery_date"] is None and str(r["journey_id"]) in by and by[str(r["journey_id"])]["delivered"]),
            "same journey, different month": sum(1 for r in list_del if str(r["journey_id"]) in by and by[str(r["journey_id"])]["delivered"]
                                                 and by[str(r["journey_id"])]["deliveryDate"] and str(by[str(r["journey_id"])]["deliveryDate"])[:7] != str(r["delivery_date"])[:7]),
            "list delivery date in the future": sum(1 for r in list_del if r["delivery_date"] > today),
        }
        j("A.variance", A)
        why = Counter()
        for r in list_del:
            f = by.get(str(r["journey_id"]))
            if f is not None and f["delivered"]:
                continue
            why[("cancelled/duplicate" if r["dead"] else "not live for another reason" if f is None else "no VIN/chassis on file (rule false)" if not r["rule"] else "rule true but analytics booking")] += 1
        j("A.list deliveries missing from analytics, why", dict(why))
        lm, am = defaultdict(Counter), defaultdict(Counter)
        for r in list_del:
            lm[str(r["delivery_date"])[:7]][r["dealer_name"]] += 1
        for f in D:
            am[str(f["deliveryDate"])[:7]][f["dealer"]] += 1
        j("A.LIST deliveries by month and dealer", {m: dict(v) | {"_all": sum(v.values())} for m, v in sorted(lm.items())})
        j("A.ANALYTICS deliveries by month and dealer", {m: dict(v) | {"_all": sum(v.values())} for m, v in sorted(am.items())})
        sales = ins.sales_report(facts) if hasattr(ins, "sales_report") else None
        if sales:
            j("A.Sales analytics (old tab) network", {k: sales["network"].get(k) for k in ("journeys", "delivered", "deliveryStarted", "statementDeals") if k in sales["network"]})
        j("A.DMS delivery dump", rows(c, """
            SELECT to_char(r.event_date,'YYYY-MM') AS month, d.dealer_name, count(DISTINCT COALESCE(NULLIF(r.vin,''), NULLIF(r.booking_number,''), r.row_no::text)) AS deliveries,
                   max(u.business_date) AS up_to
            FROM auditcore.p2_dms_dump_rows r JOIN auditcore.p2_dms_dumps u ON u.tenant_id=r.tenant_id AND u.dump_id=r.dump_id AND u.status='ACTIVE'
            JOIN auditcore.dealers d ON d.tenant_id=r.tenant_id AND d.dealer_id=r.dealer_id
            WHERE r.tenant_id=:t AND r.dump_kind='DELIVERY' GROUP BY 1,2 ORDER BY 1,2""", t=T))

        # ------------------------------------------------------------------ B. insurance
        S = [f for f in D if f["statement"]]
        sound = ins.price_check(D)
        inh = lambda f: f["channel"] in ins._INHOUSE  # noqa: E731
        prem = lambda f: ins._value(f, "insurance") or (f["policy"] or {}).get("premium")  # noqa: E731

        def cut(label, key_of, members=S, top=14, minimum=8):
            g = defaultdict(list)
            for f in members:
                g[key_of(f)].append(f)
            out = []
            for k, m in sorted(g.items(), key=lambda kv: -len(kv[1]))[:top]:
                if len(m) < minimum:
                    continue
                ih = [f for f in m if inh(f)]
                out.append((str(k), len(m), pct(len(ih), len(m)), med(prem(f) for f in ih), med(prem(f) for f in m if not inh(f))))
            j(f"B.inhouse % by {label} (n, inhouse%, median inhouse premium, median outside premium)", out)

        j("B.channels", dict(Counter(f["channel"] for f in S)))
        cut("dealer", lambda f: f["dealer"], minimum=1)
        cut("outlet", lambda f: f["outlet"], top=30)
        cut("model", lambda f: f["model"] or "-", top=20)
        cut("category", lambda f: f["category"] or "-", minimum=1)
        cut("customer type", lambda f: f.get("customerType") or "-", minimum=1)
        cut("deal type", lambda f: f.get("dealType") or "-", minimum=1)
        cut("financed", lambda f: "financed" if f["finance"] else "cash", minimum=1)
        def band(f):
            x = f["exShowroom"] if sound(f) else None
            return "no price" if not x else "<7L" if x < 7e5 else "7-10L" if x < 10e5 else "10-15L" if x < 15e5 else "15-20L" if x < 20e5 else "20L+"
        cut("price band", band, minimum=1)
        cut("delivery month", lambda f: str(f["deliveryDate"])[:7], minimum=1)
        cut("district", lambda f: f["district"] or "-", top=15)
        cut("consultant-known", lambda f: "DMS/form named" if f.get("consultantKey") else "none", minimum=1)
        # consultants: spread of in-house rate
        cg = defaultdict(list)
        for f in S:
            if f.get("consultantKey"):
                cg[(f["dealer"], f["consultantKey"])].append(f)
        rates = sorted(pct(sum(inh(f) for f in m), len(m)) for m in cg.values() if len(m) >= 8)
        j("B.consultant inhouse rate spread (n consultants>=8 deals, min, p25, median, p75, max)",
          (len(rates), rates[0] if rates else None, rates[len(rates) // 4] if rates else None, rates[len(rates) // 2] if rates else None,
           rates[3 * len(rates) // 4] if rates else None, rates[-1] if rates else None))
        # premium as % of ex-showroom
        def ratio(m):
            v = [100.0 * prem(f) / f["exShowroom"] for f in m if prem(f) and sound(f) and f["exShowroom"]]
            return (len(v), round(median(v), 2) if v else None)
        j("B.premium % of ex-showroom (n, median): inhouse / outside", (ratio([f for f in S if inh(f)]), ratio([f for f in S if not inh(f) and f["policy"]])))
        pm = defaultdict(lambda: [[], []])
        for f in S:
            if prem(f) and sound(f) and f["exShowroom"] and f["policy"]:
                pm[f["model"] or "-"][0 if inh(f) else 1].append(100.0 * prem(f) / f["exShowroom"])
        j("B.premium % of ex by model (inhouse n, median | outside n, median)", {m: (len(a), round(median(a), 2) if a else None, len(b), round(median(b), 2) if b else None)
                                                                              for m, (a, b) in sorted(pm.items(), key=lambda kv: -(len(kv[1][0]) + len(kv[1][1])))[:14]})
        # insurers and covers
        ig = defaultdict(Counter)
        for f in S:
            if f["policy"]:
                ig[ins.insurer_group((f["policy"] or {}).get("insurer")) or "Insurer not read"]["inhouse" if inh(f) else "outside"] += 1
        j("B.insurers (inhouse, outside)", sorted(((k, v["inhouse"], v["outside"]) for k, v in ig.items()), key=lambda x: -(x[1] + x[2]))[:14])
        cov = defaultdict(Counter)
        npol = Counter()
        for f in S:
            if f["policy"] and f["policy"]["covers"]:
                side = "inhouse" if inh(f) else "outside"
                npol[side] += 1
                for name in {ins.cover_group(x) for x in f["policy"]["covers"]} - {None}:
                    cov[name][side] += 1
        j("B.policies with covers read", dict(npol))
        j("B.cover take % (inhouse, outside)", sorted(((k, pct(v["inhouse"], npol["inhouse"]), pct(v["outside"], npol["outside"])) for k, v in cov.items()), key=lambda x: -(x[1] or 0))[:14])
        # premium leakage: outside policies at the model's median in-house premium
        mprem = {m: med(prem(f) for f in S if inh(f) and (f["model"] or "-") == m) for m in {f["model"] or "-" for f in S}}
        allp = med(prem(f) for f in S if inh(f))
        leak = defaultdict(lambda: [0, 0])
        for f in S:
            if not inh(f):
                leak[f["dealer"]][0] += 1
                leak[f["dealer"]][1] += mprem.get(f["model"] or "-") or allp or 0
        j("B.outside policies and premium not written in-house (count, rupees at the model's median in-house premium)", {k: v for k, v in leak.items()})
        # statement premium vs policy premium on in-house
        diff = [round(ins._value(f, "insurance") - f["policy"]["premium"]) for f in S if inh(f) and f["policy"] and f["policy"].get("premium") and ins._value(f, "insurance")]
        j("B.inhouse: statement premium minus policy premium (n, equal within 100, statement higher, lower, median diff of unequal)",
          (len(diff), sum(abs(x) <= 100 for x in diff), sum(x > 100 for x in diff), sum(x < -100 for x in diff), med([x for x in diff if abs(x) > 100])))
        j("B.no policy on file among deliveries with statement", sum(1 for f in S if f["channel"] == ins.NO_POLICY))

        # ------------------------------------------------------------------ C. accessories
        acc = lambda f: f["charged"].get("accessories_cost") or 0  # noqa: E731

        def acut(label, key_of, top=14, minimum=8):
            g = defaultdict(list)
            for f in S:
                g[key_of(f)].append(f)
            out = []
            for k, m in sorted(g.items(), key=lambda kv: -len(kv[1]))[:top]:
                if len(m) < minimum:
                    continue
                takers = [acc(f) for f in m if acc(f) > 0]
                ex = [100.0 * acc(f) / f["exShowroom"] for f in m if acc(f) > 0 and sound(f) and f["exShowroom"]]
                out.append((str(k), len(m), pct(len(takers), len(m)), avg([acc(f) for f in m]), med(takers), round(median(ex), 2) if ex else None))
            j(f"C.accessories by {label} (n, attach%, rupees per delivery, median of takers, median % of ex)", out)
        acut("dealer", lambda f: f["dealer"], minimum=1)
        acut("outlet", lambda f: f["outlet"], top=30)
        acut("model", lambda f: f["model"] or "-", top=20)
        acut("category", lambda f: f["category"] or "-", minimum=1)
        acut("customer type", lambda f: f.get("customerType") or "-", minimum=1)
        acut("price band", band, minimum=1)
        acut("financed", lambda f: "financed" if f["finance"] else "cash", minimum=1)
        acut("deal type", lambda f: f.get("dealType") or "-", minimum=1)
        acut("delivery month", lambda f: str(f["deliveryDate"])[:7], minimum=1)
        bands = Counter("0" if acc(f) <= 0 else "<5k" if acc(f) < 5e3 else "5-15k" if acc(f) < 15e3 else "15-30k" if acc(f) < 30e3 else "30-60k" if acc(f) < 60e3 else "60k+" for f in S)
        j("C.accessory value bands", dict(bands))
        rates = sorted((avg([acc(f) for f in m]), len(m)) for m in cg.values() if len(m) >= 8)
        j("C.consultant accessories per delivery spread (n, min, p25, median, p75, max)",
          (len(rates), rates[0][0] if rates else None, rates[len(rates) // 4][0] if rates else None, rates[len(rates) // 2][0] if rates else None,
           rates[3 * len(rates) // 4][0] if rates else None, rates[-1][0] if rates else None))
        # accessories and discount together
        j("C.discount keys with ACCESS in them", dict(Counter(d["key"] for f in S for d in f["discounts"] if "ACCESS" in str(d["key"]).upper())))
        g2 = {"with accessories": [f for f in S if acc(f) > 0 and f["dealSheet"]], "no accessories": [f for f in S if acc(f) <= 0 and f["dealSheet"]]}
        j("C.discount per car with / without accessories (n, mean, median)", {k: (len(v), avg([ins._given(f) for f in v]), med([ins._given(f) for f in v])) for k, v in g2.items()})
        net = [acc(f) - ins._given(f) for f in S if f["dealSheet"] and acc(f) > 0]
        j("C.takers whose total discount is at least the accessories charged", (sum(x <= 0 for x in net), len(net)))
        lines = ins.accessory_lines(c, tenant_id=T)
        jl = defaultdict(list)
        for ln in lines:
            if ln["journeyId"] in by and by[ln["journeyId"]]["delivered"]:
                jl[ln["journeyId"]].append(ln)
        j("C.accessory invoices", {"deliveries with invoice lines": len(jl), "takers on statement": sum(acc(f) > 0 for f in S),
                                   "takers with invoice lines": sum(1 for f in S if acc(f) > 0 and f["journeyId"] in jl),
                                   "invoice lines but nothing on statement": sum(1 for jid in jl if acc(by[jid]) <= 0 and by[jid]["statement"]),
                                   "median lines per invoice": med([len(v) for v in jl.values()])})
        both = [(acc(by[jid]), sum(x["net"] for x in v)) for jid, v in jl.items() if acc(by[jid]) > 0 and sum(x["net"] for x in v) > 0]
        j("C.statement accessories vs invoice lines total (n, within 5%, statement higher, invoice higher)",
          (len(both), sum(abs(a - b) <= 0.05 * a for a, b in both), sum(a > 1.05 * b for a, b in both), sum(b > 1.05 * a for a, b in both)))
        def item(label):
            s = re.sub(r"[^A-Z ]", " ", label.upper())
            return re.sub(r"\s+", " ", s).strip()[:40]
        ic, iv = Counter(), Counter()
        for jid, v in jl.items():
            for name in {item(x["label"]) for x in v}:
                ic[name] += 1
            for x in v:
                iv[item(x["label"])] += x["net"]
        j("C.top accessory items (deliveries fitted, rupees)", [(k, n, round(iv[k])) for k, n in ic.most_common(30)])
        j("C.distinct item labels", len(ic))

        # ------------------------------------------------------------------ D. customer age
        dob = rows(c, """
            SELECT f.journey_id, e.document_type_key AS doc, f.effective_value #>> '{}' AS v
            FROM auditcore.journey_document_extracted_fields f
            JOIN auditcore.evidence e ON e.tenant_id=f.tenant_id AND e.journey_id=f.journey_id
             AND e.di_document_id=f.di_document_id AND e.association_status='ACTIVE'
            WHERE f.tenant_id=:t AND f.field_key IN ('date_of_birth','dob','year_of_birth') AND f.effective_value IS NOT NULL""", t=T)
        j("D.dob readings by document", dict(Counter(r["doc"] for r in dob)))
        born = defaultdict(list)
        for r in dob:
            v = str(r["v"] or "").strip()
            d = parse_extracted_date(v)
            if d is None and re.fullmatch(r"(19|20)\d\d", v):
                d = date(int(v), 7, 1)
            if d is not None and 1925 <= d.year <= 2008:
                born[str(r["journey_id"])].append(d)
        def age(f):
            ds = born.get(f["journeyId"])
            if not ds or not f["deliveryDate"]:
                return None
            years = Counter(d.year for d in ds)
            y = years.most_common(1)[0][0]
            return f["deliveryDate"].year - y
        ind = [f for f in D if (f.get("customerType") or "") in ("INDIVIDUAL", "")]
        ages = {f["journeyId"]: age(f) for f in D}
        j("D.coverage", {"deliveries": len(D), "with age": sum(a is not None for a in ages.values()),
                         "individual deliveries": len(ind), "individual with age": sum(ages[f["journeyId"]] is not None for f in ind),
                         "journeys with conflicting birth years": sum(1 for f in D if len({d.year for d in born.get(f["journeyId"], [])}) > 1)})
        def ab(a):
            return "18-25" if a < 26 else "26-35" if a < 36 else "36-45" if a < 46 else "46-55" if a < 56 else "56+"
        A2 = [f for f in D if ages[f["journeyId"]] is not None and 18 <= ages[f["journeyId"]] <= 90]
        j("D.age bands", dict(Counter(ab(ages[f["journeyId"]]) for f in A2)))
        j("D.median age by customer type", {k: (sum(1 for f in A2 if (f.get("customerType") or "-") == k), med([ages[f["journeyId"]] for f in A2 if (f.get("customerType") or "-") == k])) for k in {f.get("customerType") or "-" for f in A2}})
        mm = defaultdict(list)
        for f in A2:
            mm[f["model"] or "-"].append(ages[f["journeyId"]])
        order = ["18-25", "26-35", "36-45", "46-55", "56+"]
        j("D.model x age band (n, median age, % by band 18-25..56+)", {m: (len(v), med(v), [pct(sum(ab(a) == b for a in v), len(v)) for b in order])
                                                                      for m, v in sorted(mm.items(), key=lambda kv: -len(kv[1]))[:20]})
        byband = defaultdict(list)
        for f in A2:
            byband[ab(ages[f["journeyId"]])].append(f)
        j("D.age band profile (n, %PV, %CV, %financed, %inhouse insurance, accessories per delivery, discount per car, median ex-showroom, %EW, %RSA)",
          {b: (len(m), pct(sum((f["category"] or "") in ("PV", "EV") for f in m), len(m)), pct(sum(f["category"] == "CV" for f in m), len(m)),
               pct(sum(bool(f["finance"]) for f in m if f["statement"]), sum(f["statement"] for f in m)),
               pct(sum(inh(f) for f in m if f["statement"]), sum(f["statement"] for f in m)),
               avg([acc(f) for f in m if f["statement"]]), avg([ins._given(f) for f in m if f["dealSheet"]]),
               med([f["exShowroom"] for f in m if sound(f) and f["exShowroom"]]),
               pct(sum(ins._taken(f, "extendedWarranty") for f in m if f["statement"]), sum(f["statement"] for f in m)),
               pct(sum(ins._taken(f, "rsa") for f in m if f["statement"]), sum(f["statement"] for f in m)))
           for b, m in sorted(byband.items())})
        top3 = {}
        for b, m in sorted(byband.items()):
            top3[b] = Counter(f["model"] or "-" for f in m).most_common(5)
        j("D.top models by age band", top3)
        gen = rows(c, """
            SELECT upper(btrim(f.effective_value #>> '{}')) AS v, count(DISTINCT f.journey_id) AS n
            FROM auditcore.journey_document_extracted_fields f
            WHERE f.tenant_id=:t AND f.field_key IN ('gender','sex') AND f.effective_value IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 6""", t=T)
        j("D.gender readings", [(r["v"], r["n"]) for r in gen])
print("ANALYTICS_DEPTH_FACT_FIND=DONE")
