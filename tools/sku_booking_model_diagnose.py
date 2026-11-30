"""Read-only: every booking whose pinned SKU is another model than the one its booking form /
docket prints, and how the pin got there. Journey references, the vehicle words the papers print
and price-list figures only; no customer details. Never writes.

Pass 1 is one query per Project: the booking papers' vehicle words beside the pinned SKU. The
model each paper names is found the resolver's own way (``pick_model`` over the catalogue's model
names and the aliases; ``_nameplate`` for the comparison -- the same test as
``_booking_names_other_model``). Pass 2 replays the resolver read-only (``_evaluate`` /
``_decide``) on the contradicted ones, and on every paper that prints "XUV 300"."""
from __future__ import annotations

import json
import os
import re
import traceback
from collections import Counter
from uuid import UUID

from sqlalchemy import create_engine, text

from audit_core import uc03_model_resolution as mr
from audit_core.db import set_tenant_context
from audit_core.uc03_sku_words import normalized_key, pick_model, raw_tokens

REPLAY_CAP = 90
engine = create_engine(
    os.environ["DATABASE_URL"],
    connect_args={"options": "-c default_transaction_read_only=on -c statement_timeout=300000"},
)

_rows_cache: dict[str, list] = {}
_real_rows = mr._sku_rows_for_version


def _cached_rows(connection, *, tenant_id, price_list_version_id):
    key = f"{tenant_id}:{price_list_version_id}"
    if key not in _rows_cache:
        _rows_cache[key] = _real_rows(connection, tenant_id=tenant_id, price_list_version_id=price_list_version_id)
    return _rows_cache[key]


mr._sku_rows_for_version = _cached_rows


def j(value) -> str:
    return json.dumps(value, default=str, ensure_ascii=False, sort_keys=True)


def plain(value):
    if isinstance(value, dict | list):
        return None
    text_value = str(value).strip() if value is not None else ""
    return text_value or None


def is_300(words: str | None) -> bool:
    return bool(re.search(r"XUV\W*300|(?<![A-Z0-9])300(?![A-Z0-9])", str(words or "").upper()))


PASS1 = text("""
    SELECT j.journey_id, j.journey_reference, j.created_at_utc,
           jp.product_sku_id, jp.model_name_snapshot, jp.variant_name_snapshot, jp.selection_status,
           jp.selection_method, jp.match_basis, jp.match_evidence, jp.updated_at_utc AS pin_updated,
           pm.model_name AS sku_model, pv.variant_name AS sku_variant,
           (SELECT jsonb_agg(jsonb_build_object('doc', f.di_document_id, 'type', f.source_document_type_key,
                                                'key', f.field_key, 'value', f.effective_value,
                                                'read', f.extracted_value, 'at', f.updated_at_utc)
                             ORDER BY f.updated_at_utc, f.extracted_field_id)
              FROM auditcore.journey_document_extracted_fields f
              LEFT JOIN auditcore.evidence e ON e.tenant_id = f.tenant_id AND e.di_document_id = f.di_document_id
             WHERE f.tenant_id = j.tenant_id AND f.journey_id = j.journey_id
               AND f.source_document_type_key IN ('booking_form', 'booking_docket')
               AND f.field_key IN ('vehicle_model', 'vehicle_variant')
               AND f.effective_value IS NOT NULL AND f.effective_value NOT IN ('null'::jsonb, '""'::jsonb)
               AND (e.evidence_id IS NULL OR e.association_status = 'ACTIVE')) AS reads
      FROM auditcore.journeys j
      LEFT JOIN auditcore.journey_products jp ON jp.tenant_id = j.tenant_id AND jp.journey_id = j.journey_id
      LEFT JOIN auditcore.product_skus s ON s.product_sku_id = jp.product_sku_id
      LEFT JOIN auditcore.product_models pm ON pm.model_id = s.model_id
      LEFT JOIN auditcore.product_variants pv ON pv.variant_id = s.variant_id
     WHERE j.tenant_id = :t
     ORDER BY j.created_at_utc DESC
""")


def papers(reads) -> list[dict]:
    """One entry per booking paper: its type and the vehicle words it prints (latest reading)."""
    docs: dict[str, dict] = {}
    for r in reads or []:
        doc = docs.setdefault(str(r["doc"]), {"doc": str(r["doc"]), "type": r["type"], "at": r["at"]})
        value = plain(r["value"])
        if value is not None:
            doc[r["key"]] = value
            doc["read_" + r["key"]] = plain(r.get("read"))
        doc["at"] = max(doc["at"], r["at"])
    out = []
    for doc in docs.values():
        model = mr.clean_model_text(doc.get("vehicle_model"))
        words = " ".join(v for v in (model, doc.get("vehicle_variant")) if v)
        if words:
            out.append({**doc, "words": words})
    return sorted(out, key=lambda d: d["at"], reverse=True)


def named_nameplates(words: str, *, model_names: list[str], aliases) -> tuple[set[str], str | None]:
    pick = pick_model(raw_tokens(words), model_names=model_names, aliases=aliases)
    if pick is None:
        return set(), None
    return {mr._nameplate(n) for n in pick.model_names}, pick.via


def contradicts(named: set[str], pinned: str) -> bool:
    return bool(named) and bool(pinned) and not any(pinned in n or n in pinned for n in named)


def result_view(res) -> dict | None:
    if res is None:
        return None
    row = res.row or {}
    return {
        "status": res.status, "sku": row.get("sku_code"), "skuModel": row.get("model_name"),
        "skuVariant": row.get("variant_name"), "masterExShowroom": row.get("master_ex_showroom"),
        "model": res.detail.get("model"), "modelVia": res.detail.get("modelVia"),
        "words": res.detail.get("words"), "stated": res.detail.get("stated"),
        "category": res.detail.get("category"), "unrecognised": res.detail.get("unrecognised"),
        "candidates": len(res.candidates), "candidateModels": sorted({str(r.get("model_name")) for r in res.candidates}),
        "modelRowsModels": sorted({str(r.get("model_name")) for r in res.model_rows}),
        "priceNearestModel": res.detail.get("priceNearestModel"),
    }


def reading_view(reading) -> dict | None:
    if reading is None:
        return None
    return {k: reading.get(k) for k in ("source", "documentType", "model", "variant", "skuCode", "exShowroom",
                                         "invoiceDate", "updatedAt")}


def replay(c, tenant_id: str, row) -> None:
    journey_id = UUID(str(row["journey_id"]))
    try:
        state = mr._pin_state(c, tenant_id=tenant_id, journey_id=journey_id)
        ev = mr._evaluate(c, tenant_id=tenant_id, journey_id=journey_id, state=state)
        decision = mr._decide(ev, state, recheck_legacy=False)
        print("  replay:", j({
            "skipped": ev.get("reason") if ev.get("skipped") else None,
            "pricingDate": ev.get("on"), "priceList": mr._plan_label(ev["plan"]) if ev.get("plan") else None,
            "bookings": [{"paper": reading_view(b), "result": result_view(r)} for b, r in ev.get("bookings") or []],
            "bookingDisagree": bool(ev.get("bookingDisagree")),
            "invoices": [{"paper": reading_view(i), "result": result_view(r)} for i, r in ev.get("invoices") or []],
            "decisionNow": decision.get("action"), "why": decision.get("why"), "keepReason": decision.get("keepReason"),
            "basis": decision.get("basis"), "check": decision.get("check"),
        }))
    except Exception:  # noqa: BLE001 -- a diagnose run reports and carries on
        print("  replay failed:", traceback.format_exc(limit=3).replace("\n", " | "))


def first_pass() -> None:
    with engine.connect() as c:
        projects = c.execute(text(
            "SELECT p.tenant_id, p.project_name, p.project_status, o.oem_code FROM auditcore.projects p "
            "LEFT JOIN auditcore.oems o ON o.oem_id = p.oem_id ORDER BY lower(p.project_name)"
        )).mappings().all()
        print("Diagnose projects:", j([dict(p) for p in projects]))
        print("Diagnose aliases naming the 3XO or 300:", j([dict(r) for r in c.execute(text(
            "SELECT oem_code, alias_text, canonical_model_name, applies_to FROM auditcore.oem_model_aliases "
            "WHERE alias_text ILIKE '%300%' OR alias_text ILIKE '%3XO%' OR canonical_model_name ILIKE '%3XO%' "
            "OR canonical_model_name ILIKE '%300%' ORDER BY 1, 2")).mappings()]))

        for project in projects:
            tenant_id = str(project["tenant_id"])
            set_tenant_context(c, tenant_id)
            rows = c.execute(PASS1, {"t": tenant_id}).mappings().all()
            if not rows:
                continue
            oem_code = project["oem_code"]
            aliases = mr._oem_model_aliases(c, oem_code=oem_code) if oem_code else []
            model_names = [str(r[0]) for r in c.execute(text(
                "SELECT DISTINCT pm.model_name FROM auditcore.price_list_items pli "
                "JOIN auditcore.product_skus s ON s.product_sku_id = pli.product_sku_id "
                "JOIN auditcore.product_models pm ON pm.model_id = s.model_id WHERE pli.tenant_id = :t"),
                {"t": tenant_id})]
            print(f"\n########## Project {project['project_name']} ({project['project_status']}, {oem_code}): "
                  f"{len(rows)} bookings, {len(model_names)} catalogue models, {len(aliases)} aliases")
            print("catalogue models with 300 / 3XO / 7XO / 400 / 700:",
                  j(sorted(n for n in model_names if re.search(r"300|3XO|7XO|400|700", n.upper()))))

            buckets: Counter = Counter()
            basis_when_contradicted: Counter = Counter()
            source_when_contradicted: Counter = Counter()
            pair_counts: Counter = Counter()
            three_hundred: Counter = Counter()
            paper_types_disagree = 0
            contradicted, three_hundred_rows = [], []
            for row in rows:
                docs = papers(row["reads"])
                forms = [d for d in docs if d["type"] == "booking_form"]
                dockets = [d for d in docs if d["type"] == "booking_docket"]
                used = forms or dockets  # the resolver reads the forms; a docket only when there is no form
                pinned_model = row["sku_model"] or row["model_name_snapshot"]
                pinned = mr._nameplate(pinned_model) if row["product_sku_id"] else ""
                named_by_doc = [(d, *named_nameplates(d["words"], model_names=model_names, aliases=aliases)) for d in docs]
                has_300 = any(is_300(d["words"]) for d in docs)
                if has_300:
                    three_hundred[f"{pinned_model or 'NO SKU'} [{row['match_basis'] or '-'}]"] += 1
                    three_hundred_rows.append(row)
                form_names = {n for d, named, _ in named_by_doc if d["type"] == "booking_form" for n in named}
                docket_names = {n for d, named, _ in named_by_doc if d["type"] == "booking_docket" for n in named}
                if form_names and docket_names and not any(a in b or b in a for a in form_names for b in docket_names):
                    paper_types_disagree += 1
                    print("form and docket name different models:", row["journey_reference"],
                          j([{"type": d["type"], "words": d["words"]} for d in docs]), "pinned:", pinned_model)
                if not docs:
                    buckets["no booking paper names a vehicle" + (" (SKU pinned)" if pinned else " (no SKU)")] += 1
                    continue
                if not pinned:
                    buckets["paper names a vehicle, no SKU pinned"] += 1
                    continue
                used_named = [(d, named, via) for d, named, via in named_by_doc if d in used]
                any_named = [(d, named, via) for d, named, via in named_by_doc if named]
                if not any_named:
                    buckets["SKU pinned, paper's words name no catalogue model"] += 1
                    continue
                bad = [(d, named, via) for d, named, via in any_named if contradicts(named, pinned)]
                if not bad:
                    buckets["SKU pinned, same model as the paper"] += 1
                    continue
                bad_used = [x for x in bad if x[0] in used]
                buckets["SKU pinned, ANOTHER model than the paper"
                        + ("" if bad_used else " (only the docket; the form agrees or names none)")] += 1
                evidence = row["match_evidence"] if isinstance(row["match_evidence"], dict) else {}
                basis_when_contradicted[str(row["match_basis"])] += 1
                source_when_contradicted[f"{evidence.get('source')}/{evidence.get('documentType')}"] += 1
                for d, named, _ in bad:
                    pair_counts[f"{'|'.join(sorted(named))} -> {pinned}"] += 1
                contradicted.append((row, docs, used_named))

            print("buckets:", j(dict(buckets)))
            print("forms and dockets naming different models:", paper_types_disagree)
            print("contradicted, by how the SKU was set:", j(dict(basis_when_contradicted)))
            print("contradicted, by the document the SKU rests on:", j(dict(source_when_contradicted)))
            print("contradicted, paper's model -> pinned model:", j(dict(pair_counts.most_common(40))))
            print("papers printing XUV 300 / 300, by pinned model:", j(dict(three_hundred.most_common())))

            seen: set[str] = set()
            todo = [(row, "CONTRADICTED") for row, _, _ in contradicted] + [(row, "XUV300") for row in three_hundred_rows]
            for row, why in todo:
                key = str(row["journey_id"])
                if key in seen or len(seen) >= REPLAY_CAP:
                    continue
                seen.add(key)
                evidence = row["match_evidence"] if isinstance(row["match_evidence"], dict) else {}
                print(f"\n--- {why} {row['journey_reference']} created {str(row['created_at_utc'])[:10]}")
                print("  papers:", j([{k: d.get(k) for k in ("type", "vehicle_model", "vehicle_variant",
                                                             "read_vehicle_model", "read_vehicle_variant", "at")}
                                      for d in papers(row["reads"])]))
                print("  pinned:", j({
                    "skuModel": row["sku_model"], "skuVariant": row["sku_variant"],
                    "snapshotModel": row["model_name_snapshot"], "snapshotVariant": row["variant_name_snapshot"],
                    "status": row["selection_status"], "method": row["selection_method"], "basis": row["match_basis"],
                    "pinUpdated": row["pin_updated"],
                    "evidence": {k: evidence.get(k) for k in ("source", "documentType", "modelText", "variantText",
                                                              "skuCode", "masterExShowroom", "documentExShowroom",
                                                              "priceCheck", "priceList", "pricingDate", "decidedAtUtc")},
                }))
                replay(c, tenant_id, row)
            print(f"\nreplayed {len(seen)} of {len({str(r['journey_id']) for r, _ in todo})}")


# ── second pass: the bookings with no SKU, the price-mismatch pins, and what the PC is shown ──
_alias_cache: dict[str, list] = {}
_real_aliases = mr._oem_model_aliases


def _cached_aliases(connection, *, oem_code):
    if oem_code not in _alias_cache:
        _alias_cache[oem_code] = _real_aliases(connection, oem_code=oem_code)
    return _alias_cache[oem_code]


mr._oem_model_aliases = _cached_aliases

LIVE = "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572"  # Mahindra Orissa


def second_pass() -> None:
    with engine.connect() as c:
        set_tenant_context(c, LIVE)
        rows = c.execute(PASS1, {"t": LIVE}).mappings().all()
        print(f"\n########## Second pass, Mahindra Orissa: {len(rows)} bookings")
        print("SKU by how it was set:", j(dict(Counter(
            str(r["match_basis"]) if r["product_sku_id"] else "NO SKU" for r in rows).most_common())))

        # 1. Bookings whose paper names a vehicle and no SKU is pinned: what the resolver says today.
        no_sku = [r for r in rows if not r["product_sku_id"] and papers(r["reads"])]
        decisions: Counter = Counter()
        statuses: Counter = Counter()
        unrecognised: Counter = Counter()
        uncertain_models: Counter = Counter()
        ambiguous_models: Counter = Counter()
        no_model_words: Counter = Counter()
        by_month: Counter = Counter()
        has_invoice: Counter = Counter()
        examples: dict[str, list] = {}
        for r in no_sku:
            journey_id = UUID(str(r["journey_id"]))
            by_month[str(r["created_at_utc"])[:7]] += 1
            try:
                state = mr._pin_state(c, tenant_id=LIVE, journey_id=journey_id)
                ev = mr._evaluate(c, tenant_id=LIVE, journey_id=journey_id, state=state)
                decision = mr._decide(ev, state, recheck_legacy=False)
            except Exception as exc:  # noqa: BLE001
                decisions[f"replay failed: {type(exc).__name__}"] += 1
                continue
            action = str(decision.get("action")) + (f" ({ev.get('reason')})" if ev.get("skipped") else "")
            decisions[action] += 1
            if ev.get("skipped"):
                continue
            has_invoice["vehicle invoice on file" if ev.get("invoices") else "no vehicle invoice"] += 1
            res, booking = ev.get("bookingResult"), ev.get("booking") or {}
            status = res.status if res is not None else "NO BOOKING READING"
            statuses[status] += 1
            model = (res.detail.get("model") if res is not None else None) or "-"
            if status == "UNRECOGNISED_WORD":
                for word in res.detail.get("unrecognised") or []:
                    unrecognised[f"{model}: {word}"] += 1
            elif status == "CATEGORY_UNCERTAIN":
                uncertain_models[model] += 1
            elif status == "AMBIGUOUS":
                ambiguous_models[f"{model} ({'no trim word' if not res.detail.get('words') else 'trim fits several'})"] += 1
            elif status == "NO_MODEL":
                no_model_words[str(booking.get("model"))[:40]] += 1
            bucket = examples.setdefault(status, [])
            if len(bucket) < 12:
                bucket.append({"ref": r["journey_reference"], "model": booking.get("model"), "variant": booking.get("variant"),
                               "exShowroom": booking.get("exShowroom"), "words": res.detail.get("words") if res else None,
                               "stated": res.detail.get("stated") if res else None,
                               "invoices": [{"model": i.get("model"), "variant": i.get("variant"), "status": x.status}
                                            for i, x in ev.get("invoices") or []]})
        print(f"paper names a vehicle, no SKU: {len(no_sku)}; by month created:", j(dict(sorted(by_month.items()))))
        print("  resolver's decision today:", j(dict(decisions.most_common())))
        print("  booking form's words:", j(dict(statuses.most_common())))
        print("  invoice:", j(dict(has_invoice)))
        print("  words no SKU of the model carries (top 60):", j(dict(unrecognised.most_common(60))))
        print("  EV or ICE not certain, by model:", j(dict(uncertain_models.most_common())))
        print("  several SKUs fit, by model:", j(dict(ambiguous_models.most_common())))
        print("  words naming no model (top 40):", j(dict(no_model_words.most_common(40))))
        for status, items in examples.items():
            print(f"  examples {status}:")
            for item in items:
                print("    ", j(item))

        # 2. Pins made from the booking form's words at another price than the form quotes.
        gaps: Counter = Counter()
        far = []
        for r in rows:
            evidence = r["match_evidence"] if isinstance(r["match_evidence"], dict) else {}
            if not r["product_sku_id"] or r["match_basis"] != "AUTO_PRICE_MISMATCH":
                continue
            try:
                master, offered = float(evidence.get("masterExShowroom")), float(evidence.get("documentExShowroom"))
            except (TypeError, ValueError):
                gaps["no price on the paper"] += 1
                continue
            gap = abs(offered - master) / master if master else 1
            gaps["within 1%" if gap <= 0.01 else "1-5%" if gap <= 0.05 else "5-15%" if gap <= 0.15 else "over 15%"] += 1
            if gap > 0.15:
                far.append({"ref": r["journey_reference"], "source": evidence.get("source"),
                            "paper": f"{evidence.get('modelText')} / {evidence.get('variantText')}", "paperPrice": offered,
                            "sku": f"{r['sku_model']} / {r['sku_variant']}", "masterPrice": master})
        print("pinned at another price than the paper quotes (AUTO_PRICE_MISMATCH):", j(dict(gaps)))
        for item in far[:40]:
            print("   over 15%:", j(item))

        # 3. What the PC is shown on the bookings whose paper prints XUV 300.
        ids = [r["journey_id"] for r in rows if any(is_300(d["words"]) for d in papers(r["reads"]))]
        refs = {str(r["journey_id"]): r["journey_reference"] for r in rows}
        for f in c.execute(text("""
            SELECT journey_id, rule_key, finding_status, severity, title, left(description, 700) AS description, updated_at_utc
              FROM auditcore.audit_findings
             WHERE tenant_id = :t AND journey_id = ANY(:ids)
               AND (rule_key LIKE 'MODEL_NOT_IDENTIFIED%' OR rule_key LIKE '%SKU%' OR title ILIKE '%model%' OR title ILIKE '%SKU%')
             ORDER BY journey_id, updated_at_utc"""), {"t": LIVE, "ids": ids}).mappings():
            print("XUV300 finding:", refs.get(str(f["journey_id"])), j({k: f[k] for k in f.keys() if k != "journey_id"}))
        for t in c.execute(text("""
            SELECT journey_id, task_type, severity, task_status, title, left(description, 700) AS description, created_at_utc
              FROM auditcore.p2_tasks
             WHERE tenant_id = :t AND journey_id = ANY(:ids)
               AND (title ILIKE '%model%' OR title ILIKE '%SKU%' OR title ILIKE '%vehicle%'
                    OR task_type ILIKE '%MODEL%' OR task_type ILIKE '%SKU%')
             ORDER BY journey_id, created_at_utc"""), {"t": LIVE, "ids": ids}).mappings():
            print("XUV300 task:", refs.get(str(t["journey_id"])), j({k: t[k] for k in t.keys() if k != "journey_id"}))


# ── third pass: what the booking form's own ex-showroom says, measured against the SKUs an
# invoice or a person already settled (the form's price equal to exactly one variant's master) ──
from decimal import Decimal  # noqa: E402

SETTLED_CAP = 450  # the newest; a sample is enough to measure agreement


def price_view(c, row) -> dict | None:
    """The form's quoted ex-showroom against the price list of its date: the variants priced
    within Rs 2 of it, on the whole list and inside the model the form's words name. The booking
    form only (no invoice is read here)."""
    journey_id = UUID(str(row["journey_id"]))
    state = mr._pin_state(c, tenant_id=LIVE, journey_id=journey_id)
    bookings = mr._booking_readings(c, tenant_id=LIVE, journey_id=journey_id, state=state)
    bookings = [b for b in bookings if b.get("documentType") != "journey"]
    if not bookings:
        return {"skip": "no booking form names the vehicle"}
    current = mr._current_rows(c, tenant_id=LIVE, journey_id=journey_id)
    if current.get("skipped"):
        return {"skip": current.get("reason")}
    booking = bookings[0]
    offered = mr._to_decimal(booking.get("exShowroom"))
    if offered is None:
        return {"skip": "no price on the form"}
    res = mr._identify(current["rows"], booking, aliases=mr._oem_model_aliases(c, oem_code="MAHINDRA"), registration=None)

    def variants(rows) -> dict[tuple[str, str], dict]:
        out = {}
        for r in rows:
            master = mr._to_decimal(r.get("master_ex_showroom"))
            if master is not None and abs(master - offered) <= Decimal(2):
                out[(str(r.get("model_name")), str(r.get("variant_name")))] = r
        return out

    return {"booking": booking, "res": res, "offered": offered, "whole": variants(current["rows"]),
            "inside": variants(res.candidates or res.model_rows), "status": res.status}


def shape(found: dict) -> str:
    if not found:
        return "no variant at that price"
    if len(found) == 1:
        return "exactly one variant"
    return "several variants, one model" if len({m for m, _ in found}) == 1 else "several variants, several models"


def same_sku(row, hit: dict) -> bool:
    if str(hit.get("product_sku_id")) == str(row["product_sku_id"]):
        return True
    return (normalized_key(hit.get("model_name")) == normalized_key(row["sku_model"])
            and normalized_key(hit.get("variant_name")) == normalized_key(row["sku_variant"]))


def third_pass() -> None:
    with engine.connect() as c:
        set_tenant_context(c, LIVE)
        rows = c.execute(PASS1, {"t": LIVE}).mappings().all()
        print("\n########## Third pass, Mahindra Orissa: the form's own price")
        groups = {
            "SETTLED (invoice-matched or set by a person)": [r for r in rows if r["product_sku_id"] and r["match_basis"] in
                                                             ("AUTO_INVOICE_MATCHED", "PC_CONFIRMED", "TL_APPROVED")][:SETTLED_CAP],
            "NO SKU (paper names a vehicle)": [r for r in rows if not r["product_sku_id"] and papers(r["reads"])],
            "PINNED AT ANOTHER PRICE (AUTO_PRICE_MISMATCH)": [r for r in rows if r["product_sku_id"]
                                                              and r["match_basis"] == "AUTO_PRICE_MISMATCH"],
            "UNCONFIRMED (AUTO_UNCONFIRMED)": [r for r in rows if r["product_sku_id"] and r["match_basis"] == "AUTO_UNCONFIRMED"],
        }
        for label, group in groups.items():
            skipped: Counter = Counter()
            whole_shape: Counter = Counter()
            inside_shape: Counter = Counter()
            by_status: Counter = Counter()
            verdict_whole: Counter = Counter()
            verdict_inside: Counter = Counter()
            other_model: Counter = Counter()
            wrong, moved = [], []
            for r in group:
                try:
                    view = price_view(c, r)
                except Exception as exc:  # noqa: BLE001
                    skipped[f"failed: {type(exc).__name__}"] += 1
                    continue
                if view.get("skip"):
                    skipped[str(view["skip"])] += 1
                    continue
                whole, inside = view["whole"], view["inside"]
                whole_shape[shape(whole)] += 1
                inside_shape[shape(inside)] += 1
                if len(whole) == 1:
                    by_status[view["status"]] += 1
                words = f"{view['booking'].get('model')} / {view['booking'].get('variant')}"
                if r["product_sku_id"]:
                    for found, verdict, keep in ((whole, verdict_whole, True), (inside, verdict_inside, False)):
                        if len(found) != 1:
                            continue
                        hit = next(iter(found.values()))
                        ok = same_sku(r, hit)
                        verdict["same SKU as on the booking" if ok else "ANOTHER SKU than on the booking"] += 1
                        if not ok and keep and len(wrong) < 30:
                            wrong.append({"ref": r["journey_reference"], "form": words, "formPrice": view["offered"],
                                          "byPrice": f"{hit.get('model_name')} / {hit.get('variant_name')}",
                                          "onBooking": f"{r['sku_model']} / {r['sku_variant']}", "basis": r["match_basis"]})
                if len(whole) == 1:
                    hit = next(iter(whole.values()))
                    named = {mr._nameplate(x.get("model_name")) for x in (view["res"].model_rows or view["res"].candidates or [])} \
                        if view["res"] is not None else set()
                    plate = mr._nameplate(hit.get("model_name"))
                    if named and not any(plate in n or n in plate for n in named):
                        other_model[f"form reads {'|'.join(sorted(named))}, price is a {plate}"] += 1
                        if len(moved) < 25:
                            moved.append({"ref": r["journey_reference"], "form": words, "formPrice": view["offered"],
                                          "byPrice": f"{hit.get('model_name')} / {hit.get('variant_name')}",
                                          "onBooking": f"{r['sku_model']} / {r['sku_variant']}" if r["product_sku_id"] else None})
            print(f"\n== {label}: {len(group)}")
            print("  not measured:", j(dict(skipped)))
            print("  form price on the whole list:", j(dict(whole_shape)))
            print("  form price inside the model its words name:", j(dict(inside_shape)))
            print("  exactly one variant on the whole list, by what the words alone said:", j(dict(by_status)))
            if verdict_whole or verdict_inside:
                print("  that one variant (whole list) is:", j(dict(verdict_whole)))
                print("  that one variant (inside the named model) is:", j(dict(verdict_inside)))
            print("  the one variant is of another model than the form's words:", j(dict(other_model.most_common(30))))
            for item in wrong:
                print("   differs:", j(item))
            for item in moved:
                print("   other model by price:", j(item))


# ── fourth pass: the bookings with no SKU -- which papers other than the booking form name the
# vehicle (invoice, NDC / account statement, other delivery papers, the DMS dump row matched to
# the booking), and whether the resolver's own word match finds exactly one SKU in them ──
_MODEL_KEY_ORDER = ("vehicle_model", "model_name_raw", "vehicle_description_raw", "model_name", "model",
                    "vehicle_description", "vehicle_make_model", "vehicle_name")
_OLD_VEHICLE = re.compile(r"exchange|scrap|old_|previous|trade", re.I)
_INVOICE_KINDS = set(mr._VEHICLE_INVOICE_TYPES)


def source_kind(doc_type: str) -> str:
    if doc_type in _INVOICE_KINDS:
        return "VEHICLE INVOICE"
    if re.search(r"ledger|ndc|account_statement|cost_sheet|costsheet", doc_type, re.I):
        return "NDC / ACCOUNT STATEMENT / COST SHEET"
    return f"OTHER PAPER: {doc_type}"


def fourth_pass() -> None:
    with engine.connect() as c:
        set_tenant_context(c, LIVE)
        rows = c.execute(PASS1, {"t": LIVE}).mappings().all()
        no_sku = [r for r in rows if not r["product_sku_id"]]
        ids = [r["journey_id"] for r in no_sku]
        refs = {str(r["journey_id"]): r["journey_reference"] for r in no_sku}
        print(f"\n########## Fourth pass, Mahindra Orissa: {len(no_sku)} bookings with no SKU")

        fields = c.execute(text("""
            SELECT f.journey_id, f.di_document_id, f.source_document_type_key AS type, f.field_key, f.effective_value AS value
              FROM auditcore.journey_document_extracted_fields f
              LEFT JOIN auditcore.evidence e ON e.tenant_id = f.tenant_id AND e.di_document_id = f.di_document_id
             WHERE f.tenant_id = :t AND f.journey_id = ANY(:ids)
               AND f.source_document_type_key NOT IN ('booking_form', 'booking_docket')
               AND f.field_key ~* '(model|variant|vehicle_desc|vehicle_name|sku_code)'
               AND f.effective_value IS NOT NULL AND f.effective_value NOT IN ('null'::jsonb, '""'::jsonb)
               AND (e.evidence_id IS NULL OR e.association_status = 'ACTIVE')
        """), {"t": LIVE, "ids": ids}).mappings().all()
        docs: dict[tuple[str, str], dict] = {}
        type_keys: Counter = Counter()
        for f in fields:
            if _OLD_VEHICLE.search(f["type"]) or _OLD_VEHICLE.search(f["field_key"]):
                continue
            value = plain(f["value"])
            if value is None:
                continue
            type_keys[f"{f['type']}.{f['field_key']}"] += 1
            doc = docs.setdefault((str(f["journey_id"]), str(f["di_document_id"])), {"type": f["type"], "fields": {}})
            doc["fields"][f["field_key"]] = value
        print("papers other than the booking form carrying a vehicle field (type.field: documents):",
              j(dict(type_keys.most_common(80))))

        readings: dict[str, list[dict]] = {}
        for (journey, _doc), doc in docs.items():
            fs = doc["fields"]
            model = next((fs[k] for k in _MODEL_KEY_ORDER if fs.get(k)), None) \
                or next((v for k, v in fs.items() if "variant" not in k and "sku" not in k), None)
            variant = next((v for k, v in fs.items() if "variant" in k), None)
            if not (model or variant or fs.get("sku_code")):
                continue
            readings.setdefault(journey, []).append({
                "kind": source_kind(doc["type"]), "model": mr.clean_model_text(model) if model else None,
                "variant": variant, "skuCode": fs.get("sku_code")})

        dms = c.execute(text("""
            SELECT r.journey_id, r.dump_kind, r.model, r.variant, r.raw->>'PRODUCT FAMILY' AS family
              FROM auditcore.p2_dms_dump_rows r
              JOIN auditcore.p2_dms_dumps d ON d.tenant_id = r.tenant_id AND d.dump_id = r.dump_id
             WHERE r.tenant_id = :t AND d.status = 'ACTIVE' AND r.outcome = 'MATCHED' AND r.journey_id = ANY(:ids)
        """), {"t": LIVE, "ids": ids}).mappings().all()
        for r in dms:
            if r["model"] or r["variant"]:
                readings.setdefault(str(r["journey_id"]), []).append({
                    "kind": f"DMS {r['dump_kind']} DUMP", "model": r["model"], "variant": r["variant"], "skuCode": None,
                    "family": r["family"]})

        aliases = mr._oem_model_aliases(c, oem_code="MAHINDRA")
        have: Counter = Counter()
        status_by_kind: dict[str, Counter] = {}
        identified_by_kind: Counter = Counter()
        samples: dict[str, list] = {}
        no_rows: Counter = Counter()
        any_identified = any_identified_docs = dms_only = agree = disagree = price_agrees = price_differs = 0
        nothing = 0
        would: Counter = Counter()
        for r in no_sku:
            journey = str(r["journey_id"])
            found = readings.get(journey) or []
            kinds = sorted({x["kind"] for x in found})
            if not found:
                nothing += 1
                continue
            for kind in kinds:
                have[kind] += 1
            try:
                current = mr._current_rows(c, tenant_id=LIVE, journey_id=UUID(journey))
            except Exception as exc:  # noqa: BLE001
                no_rows[f"failed: {type(exc).__name__}"] += 1
                continue
            if current.get("skipped"):
                no_rows[str(current.get("reason"))] += 1
                continue
            hits: dict[str, set] = {}
            for x in found:
                try:
                    res = mr._identify(current["rows"], x, aliases=aliases, registration=None)
                except Exception as exc:  # noqa: BLE001
                    status_by_kind.setdefault(x["kind"], Counter())[f"failed: {type(exc).__name__}"] += 1
                    continue
                status_by_kind.setdefault(x["kind"], Counter())[res.status] += 1
                bucket = samples.setdefault(f"{x['kind']} / {res.status}", [])
                if len(bucket) < 8:
                    bucket.append({"ref": refs[journey], "model": x.get("model"), "variant": x.get("variant"),
                                   "family": x.get("family"),
                                   "sku": f"{res.row.get('model_name')} / {res.row.get('variant_name')}" if res.row else None,
                                   "unrecognised": res.detail.get("unrecognised")})
                if res.status == "IDENTIFIED" and res.row:
                    hits.setdefault(x["kind"], set()).add((str(res.row.get("model_name")), str(res.row.get("variant_name")),
                                                          str(res.row.get("master_ex_showroom"))))
            for kind in hits:
                identified_by_kind[kind] += 1
            if not hits:
                continue
            any_identified += 1
            skus = {(m, v) for found_ in hits.values() for m, v, _ in found_}
            if any(not k.startswith("DMS") for k in hits):
                any_identified_docs += 1
            else:
                dms_only += 1
            if len(skus) == 1:
                agree += 1
                would[next(iter(skus))[0]] += 1
                master = mr._to_decimal(next(iter(next(iter(hits.values()))))[2])
                state = mr._pin_state(c, tenant_id=LIVE, journey_id=UUID(journey))
                bookings = [b for b in mr._booking_readings(c, tenant_id=LIVE, journey_id=UUID(journey), state=state)
                            if b.get("documentType") != "journey"]
                offered = mr._to_decimal(bookings[0].get("exShowroom")) if bookings else None
                if offered is not None and master is not None:
                    if abs(offered - master) <= 2:
                        price_agrees += 1
                    else:
                        price_differs += 1
            else:
                disagree += 1
        print("no other paper or DMS row names the vehicle:", nothing)
        print("bookings by the source that names the vehicle:", j(dict(have.most_common())))
        print("not measurable (no price list for the date):", j(dict(no_rows)))
        for kind, counts in sorted(status_by_kind.items()):
            print(f"  {kind}: readings by word match:", j(dict(counts.most_common())))
        print("bookings where the source names exactly one SKU:", j(dict(identified_by_kind.most_common())))
        print(f"bookings where at least one such source names exactly one SKU: {any_identified} "
              f"(a paper: {any_identified_docs}; only the DMS dump: {dms_only}); "
              f"all sources agree: {agree}; sources name different SKUs: {disagree}")
        print(f"  of those agreeing, the booking form's ex-showroom equals that SKU's master: {price_agrees}; differs: {price_differs}")
        print("  by model:", j(dict(would.most_common())))
        for key, items in sorted(samples.items()):
            print(f"  samples {key}:")
            for item in items:
                print("    ", j(item))


# ── fifth pass: every booking against the DMS dump row matched to it -- how far the DMS names
# a SKU for the ones with none (by how sure the match is), and whether it agrees with the SKU
# on the ones that have one ──
def fifth_pass() -> None:
    with engine.connect() as c:
        set_tenant_context(c, LIVE)
        rows = c.execute(PASS1, {"t": LIVE}).mappings().all()
        refs = {str(r["journey_id"]): r for r in rows}
        dms = c.execute(text("""
            SELECT DISTINCT ON (r.journey_id, r.dump_kind)
                   r.journey_id, r.dump_kind, r.model, r.variant, r.match_basis, r.name_agrees, r.outcome,
                   r.model_differs, d.business_date
              FROM auditcore.p2_dms_dump_rows r
              JOIN auditcore.p2_dms_dumps d ON d.tenant_id = r.tenant_id AND d.dump_id = r.dump_id
             WHERE r.tenant_id = :t AND d.status = 'ACTIVE' AND r.journey_id IS NOT NULL
               AND r.outcome IN ('MATCHED', 'NOT_IN_TOOL')
             ORDER BY r.journey_id, r.dump_kind, d.business_date DESC, d.uploaded_at_utc DESC, r.row_no
        """), {"t": LIVE}).mappings().all()
        print(f"\n########## Fifth pass, Mahindra Orissa: {len(rows)} bookings, {len(dms)} latest DMS rows "
              f"on {len({str(d['journey_id']) for d in dms})} bookings")
        print("DMS rows by kind / outcome / match / name agrees:", j(dict(Counter(
            f"{d['dump_kind']} {d['outcome']} {d['match_basis']} name={d['name_agrees']}" for d in dms).most_common())))
        aliases = mr._oem_model_aliases(c, oem_code="MAHINDRA")
        none_stats: Counter = Counter()
        none_trust: Counter = Counter()
        none_by_journey: dict[str, dict] = {}
        verdicts: dict[str, Counter] = {}
        by_basis: dict[str, Counter] = {}
        price_side: Counter = Counter()
        differing = []
        current_cache: dict[str, dict] = {}
        for d in dms:
            journey = str(d["journey_id"])
            r = refs.get(journey)
            if r is None or not (d["model"] or d["variant"]):
                continue
            if journey not in current_cache:
                try:
                    current_cache[journey] = {
                        "current": mr._current_rows(c, tenant_id=LIVE, journey_id=UUID(journey)),
                        "registration": mr._journey_registration(c, tenant_id=LIVE, journey_id=UUID(journey))["category"],
                    }
                except Exception as exc:  # noqa: BLE001
                    current_cache[journey] = {"current": {"skipped": True, "reason": f"failed {type(exc).__name__}"},
                                              "registration": None}
            cur = current_cache[journey]
            kind = d["dump_kind"]
            if cur["current"].get("skipped"):
                (none_stats if not r["product_sku_id"] else verdicts.setdefault(kind, Counter()))[
                    f"{kind}: no price list ({cur['current'].get('reason')})"] += 1
                continue
            reading = {"model": d["model"], "variant": d["variant"]}
            try:
                res = mr._identify(cur["current"]["rows"], reading, aliases=aliases, registration=cur["registration"])
            except Exception as exc:  # noqa: BLE001
                none_stats[f"{kind}: identify failed {type(exc).__name__}"] += 1
                continue
            sure = d["match_basis"] in ("BOOKING_NUMBER", "CHASSIS")
            trust = ("OTF/chassis + name" if sure and d["name_agrees"] is True else
                     "OTF/chassis, name not compared" if sure and d["name_agrees"] is None else
                     "OTF/chassis, NAME DIFFERS" if sure else f"weaker match ({d['match_basis']})")
            if not r["product_sku_id"]:
                none_stats[f"{kind}: {res.status}"] += 1
                if res.status == "IDENTIFIED" and res.row:
                    none_trust[f"{kind}: {trust}"] += 1
                    slot = none_by_journey.setdefault(journey, {})
                    slot[kind] = (str(res.row.get("model_name")), str(res.row.get("variant_name")), trust)
                continue
            pinned_id = str(r["product_sku_id"])
            pinned_plate = mr._nameplate(r["sku_model"])
            fits = res.candidates or ([res.row] if res.row else [])
            fit_ids = {str(x.get("product_sku_id")) for x in fits}
            model_plates = {mr._nameplate(x.get("model_name")) for x in (res.model_rows or fits)}
            has_variant = bool(str(d["variant"] or "").strip()) or len(raw_tokens(str(d["model"] or ""))) > 2
            model_ok = bool(model_plates) and any(pinned_plate in p or p in pinned_plate for p in model_plates)
            if res.status == "IDENTIFIED" and res.row and same_sku(r, res.row):
                verdict = "CONFIRMED: the DMS names the same SKU"
            elif pinned_id in fit_ids or any(same_sku(r, x) for x in fits):
                verdict = "CONSISTENT: the DMS words fit several SKUs, this one among them"
            elif model_plates and not model_ok:
                verdict = "MODEL DIFFERS"
            elif model_ok and not has_variant:
                verdict = "MODEL AGREES: the DMS row gives no variant"
            elif res.status == "IDENTIFIED" and res.row:
                verdict = "VARIANT DIFFERS: the DMS names one other SKU of the model"
            elif fits and res.status in ("AMBIGUOUS", "REGISTRATION_UNKNOWN"):
                verdict = "VARIANT DIFFERS: the DMS words fit other SKUs of the model, not this one"
            elif model_ok:
                verdict = f"MODEL AGREES: DMS variant words not in the price list ({res.status})"
            else:
                verdict = f"not comparable ({res.status})"
            verdicts.setdefault(kind, Counter())[verdict] += 1
            if "DIFFERS" in verdict:
                by_basis.setdefault(kind, Counter())[f"{r['match_basis']}: {verdict.split(':')[0]} / {'sure match' if 'weaker' not in trust and 'DIFFERS' not in trust else 'weaker match'}"] += 1
                evidence = r["match_evidence"] if isinstance(r["match_evidence"], dict) else {}
                paper_price = mr._to_decimal(evidence.get("documentExShowroom"))
                dms_masters = {mr._to_decimal(x.get("master_ex_showroom")) for x in fits}
                pin_master = mr._to_decimal(evidence.get("masterExShowroom"))
                if paper_price is None:
                    side = "no paper price on the SKU's evidence"
                elif any(m is not None and abs(m - paper_price) <= 2 for m in dms_masters):
                    side = "paper price = the DMS variant's master"
                elif pin_master is not None and abs(pin_master - paper_price) <= 2:
                    side = "paper price = the pinned SKU's master"
                else:
                    side = "paper price = neither"
                price_side[f"{kind} {verdict.split(':')[0]}: {side}"] += 1
                if len(differing) < 600:
                    differing.append({"ref": r["journey_reference"], "kind": kind, "verdict": verdict.split(" (")[0],
                                      "dmsDate": str(d["business_date"]),
                                      "dms": f"{d['model']} / {d['variant']}", "match": trust,
                                      "dmsFits": sorted({f"{x.get('model_name')} / {x.get('variant_name')}" for x in fits})[:3],
                                      "onBooking": f"{r['sku_model']} / {r['sku_variant']}", "basis": r["match_basis"],
                                      "evidence": f"{evidence.get('source')} {evidence.get('modelText')} / {evidence.get('variantText')}",
                                      "side": side})
        print("\nNO SKU -- what the DMS row's words give:", j(dict(sorted(none_stats.items()))))
        print("NO SKU -- rows naming exactly one SKU, by how sure the match is:", j(dict(sorted(none_trust.items()))))
        both = [v for v in none_by_journey.values() if len(v) == 2]
        print(f"NO SKU -- bookings the DMS names one SKU for: {len(none_by_journey)}; "
              f"with a sure match (OTF/chassis, name not differing) on at least one row: "
              f"{sum(1 for v in none_by_journey.values() if any('NAME DIFFERS' not in t and 'weaker' not in t for _, _, t in v.values()))}; "
              f"booking and delivery rows both name one: {len(both)}, the same SKU in "
              f"{sum(1 for v in both if v['BOOKING'][:2] == v['DELIVERY'][:2])}")
        for kind, counts in sorted(verdicts.items()):
            print(f"\nHAS SKU vs DMS {kind} row:", j(dict(counts.most_common())))
            print("   differing, by how the SKU was set:", j(dict(by_basis.get(kind, Counter()).most_common())))
        print("\ndiffering -- which side the paper's price supports:", j(dict(price_side.most_common())))
        for item in differing:
            print("   differs:", j(item))


# ── sixth pass: the DMS discovery rule as built (uc03_model_resolution step 5: words + price), read only --
# what it would set on every booking with no SKU ──
def sixth_pass() -> None:
    with engine.connect() as c:
        set_tenant_context(c, LIVE)
        rows = c.execute(PASS1, {"t": LIVE}).mappings().all()
        no_sku = [r for r in rows if not r["product_sku_id"]
                  or r["match_basis"] in ("AUTO_DMS_MATCHED", "AUTO_PRICE_MISMATCH", "AUTO_UNCONFIRMED", "AUTO_LEGACY")]
        print(f"\n########## Sixth pass, Mahindra Orissa: DMS discovery and revalidation dry run on {len(no_sku)} "
              f"bookings (no SKU: {sum(1 for r in no_sku if not r['product_sku_id'])})")
        counts: Counter = Counter()
        by_why: Counter = Counter()
        by_model: Counter = Counter()
        by_price: Counter = Counter()
        items = []
        for r in no_sku:
            journey_id = UUID(str(r["journey_id"]))
            try:
                if mr.booking_cancelled(c, tenant_id=LIVE, journey_id=journey_id):
                    counts["cancelled booking"] += 1
                    continue
                decision = mr.dms_discovery_decision(c, tenant_id=LIVE, journey_id=journey_id)
            except Exception as exc:  # noqa: BLE001
                counts[f"failed: {type(exc).__name__}"] += 1
                continue
            if decision is None:
                counts["not set"] += 1
                continue
            counts["WOULD CORRECT" if decision.get("was") else "WOULD SET"] += 1
            if decision.get("was"):
                counts[f"would correct a {decision.get('wasBasis')} SKU"
                       + (" (same SKU, now confirmed)" if decision["was"] == decision["sku"] else "")] += 1
            by_why[f"{decision['dump']} {decision['match']}: {decision['why']}"] += 1
            by_model[str(decision["model"])] += 1
            by_price[str(decision["priceCheck"])] += 1
            items.append({"ref": r["journey_reference"], **decision})
        print("dry run:", j(dict(counts)))
        print("would set, by the row and why it is trusted:", j(dict(by_why.most_common())))
        print("would set, by model:", j(dict(by_model.most_common())))
        print("would set, the booking form's ex-showroom against the SKU's master:", j(dict(by_price)))
        for item in items:
            print("   set:", j(item))


# ── seventh pass: a DMS code -> SKU dictionary learned from the bookings whose SKU the papers
# confirm by price (booking words + price, or invoice words + price). How many DMS codes map to
# one SKU, and what the dictionary would give the bookings with no price-confirmed SKU ──
def seventh_pass() -> None:
    def code(model, variant) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9+.]", " ", f"{model or ''} | {variant or ''}".upper().replace("|", " / "))).strip()

    with engine.connect() as c:
        set_tenant_context(c, LIVE)
        rows = {str(r["journey_id"]): r for r in c.execute(PASS1, {"t": LIVE}).mappings().all()}
        dms = c.execute(text("""
            SELECT DISTINCT ON (r.journey_id, r.dump_kind)
                   r.journey_id, r.dump_kind, r.model, r.variant, r.match_basis, r.name_agrees
              FROM auditcore.p2_dms_dump_rows r
              JOIN auditcore.p2_dms_dumps d ON d.tenant_id = r.tenant_id AND d.dump_id = r.dump_id
             WHERE r.tenant_id = :t AND d.status = 'ACTIVE' AND r.journey_id IS NOT NULL
               AND r.outcome IN ('MATCHED', 'NOT_IN_TOOL')
             ORDER BY r.journey_id, r.dump_kind, d.business_date DESC, d.uploaded_at_utc DESC, r.row_no
        """), {"t": LIVE}).mappings().all()
        print(f"\n########## Seventh pass, Mahindra Orissa: DMS code -> SKU dictionary from {len(dms)} DMS rows")
        confirmed = ("AUTO_MATCHED", "AUTO_INVOICE_MATCHED")
        sure = ("BOOKING_NUMBER", "ENQUIRY_NUMBER", "CHASSIS")
        for scope in ("DELIVERY", "BOOKING", "BOTH"):
            learned: dict[str, Counter] = {}
            for d in dms:
                r = rows.get(str(d["journey_id"]))
                if r is None or (scope != "BOTH" and d["dump_kind"] != scope):
                    continue
                if not str(d["variant"] or "").strip():
                    continue
                if r["product_sku_id"] and r["match_basis"] in confirmed and d["match_basis"] in sure and d["name_agrees"]:
                    learned.setdefault(code(d["model"], d["variant"]), Counter())[f"{r['sku_model']} / {r['sku_variant']}"] += 1
            clean = {k: v.most_common(1)[0][0] for k, v in learned.items()
                     if sum(v.values()) >= 2 and v.most_common(1)[0][1] / sum(v.values()) >= 0.9}
            once = {k: v.most_common(1)[0][0] for k, v in learned.items() if sum(v.values()) == 1}
            mixed = {k: v for k, v in learned.items() if sum(v.values()) >= 2 and k not in clean}
            pairs = sum(sum(v.values()) for v in learned.values())
            print(f"\n== learned from {scope} rows: {pairs} confirmed pairs, {len(learned)} DMS codes: "
                  f"{len(clean)} map to one SKU (seen 2+ times, 90%+ the same), {len(once)} seen once, {len(mixed)} mixed; "
                  f"pairs under a clean code: {sum(sum(learned[k].values()) for k in clean)}")
            for k, v in sorted(mixed.items(), key=lambda kv: -sum(kv[1].values()))[:14]:
                print("   mixed:", k, "->", j(dict(v.most_common(4))))
            # what the dictionary gives the bookings whose SKU no paper confirms by price
            out: Counter = Counter()
            changes = []
            for d in dms:
                r = rows.get(str(d["journey_id"]))
                if r is None or (scope != "BOTH" and d["dump_kind"] != scope):
                    continue
                if r["product_sku_id"] and r["match_basis"] in (*confirmed, "PC_CONFIRMED", "TL_APPROVED"):
                    continue
                state = "NO SKU" if not r["product_sku_id"] else str(r["match_basis"])
                k = code(d["model"], d["variant"])
                if not str(d["variant"] or "").strip():
                    out[f"{state}: DMS row gives no variant"] += 1
                elif k in clean:
                    same = r["product_sku_id"] and clean[k] == f"{r['sku_model']} / {r['sku_variant']}"
                    out[f"{state}: dictionary names a SKU" + (" (the same)" if same else "")] += 1
                    if not same and len(changes) < 12:
                        changes.append({"ref": r["journey_reference"], "dms": k, "sku": clean[k],
                                        "was": f"{r['sku_model']} / {r['sku_variant']}" if r["product_sku_id"] else None})
                elif k in once:
                    out[f"{state}: code seen once only"] += 1
                elif k in mixed:
                    out[f"{state}: code is mixed"] += 1
                else:
                    out[f"{state}: code never seen beside a confirmed SKU"] += 1
            print("   rows of bookings with no price-confirmed SKU:", j(dict(sorted(out.items()))))
            for item in changes:
                print("   e.g.", j(item))


# ── eighth pass: the bookings the DMS rule would set or correct, beside what their OTHER papers
# read (vehicle invoice, NDC / account statement, insurance cover, Form 21) -- a check of the
# rule against papers it did not use ──
def eighth_pass() -> None:
    with engine.connect() as c:
        set_tenant_context(c, LIVE)
        rows = c.execute(PASS1, {"t": LIVE}).mappings().all()
        todo = [r for r in rows if not r["product_sku_id"]
                or r["match_basis"] in ("AUTO_DMS_MATCHED", "AUTO_PRICE_MISMATCH", "AUTO_UNCONFIRMED", "AUTO_LEGACY")]
        aliases = mr._oem_model_aliases(c, oem_code="MAHINDRA")
        verdicts: Counter = Counter()
        print(f"\n########## Eighth pass, Mahindra Orissa: the DMS rule's bookings against their other papers")
        for r in todo:
            journey_id = UUID(str(r["journey_id"]))
            try:
                if mr.booking_cancelled(c, tenant_id=LIVE, journey_id=journey_id):
                    continue
                decision = mr.dms_discovery_decision(c, tenant_id=LIVE, journey_id=journey_id)
            except Exception:  # noqa: BLE001
                continue
            if decision is None:
                continue
            fields = c.execute(text("""
                SELECT f.source_document_type_key AS type, f.field_key, f.effective_value AS value, f.di_document_id
                  FROM auditcore.journey_document_extracted_fields f
                  LEFT JOIN auditcore.evidence e ON e.tenant_id = f.tenant_id AND e.di_document_id = f.di_document_id
                 WHERE f.tenant_id = :t AND f.journey_id = :j
                   AND f.source_document_type_key IN ('customer_invoice_dms', 'tax_invoice_tally', 'customer_ledger',
                                                      'cost_sheet', 'insurance_cover', 'form_21', 'delivery_order_cover')
                   AND f.field_key IN ('vehicle_model', 'vehicle_variant', 'model_name_raw', 'vehicle_description_raw', 'variant_raw')
                   AND f.effective_value IS NOT NULL AND f.effective_value NOT IN ('null'::jsonb, '""'::jsonb)
                   AND (e.evidence_id IS NULL OR e.association_status = 'ACTIVE')
            """), {"t": LIVE, "j": journey_id}).mappings().all()
            docs: dict[str, dict] = {}
            for f in fields:
                value = plain(f["value"])
                if value:
                    docs.setdefault(f"{f['type']}:{f['di_document_id']}", {"type": f["type"]})[f["field_key"]] = value
            current = mr._current_rows(c, tenant_id=LIVE, journey_id=journey_id)
            if current.get("skipped"):
                verdicts[("corrected: " if decision.get("was") else "set: ") + "not cross-checked (price list taken on the invoice's date)"] += 1
                continue
            target = (decision["model"], decision["variant"])
            papers_out, agree, differ = [], 0, 0
            for doc in docs.values():
                model = mr.clean_model_text(doc.get("vehicle_model") or doc.get("vehicle_description_raw") or doc.get("model_name_raw"))
                variant = doc.get("vehicle_variant") or doc.get("variant_raw")
                words = " / ".join(v for v in (model, variant) if v)
                res = mr._identify(current["rows"], {"model": model, "variant": variant}, aliases=aliases, registration=None)
                fits = res.candidates or ([res.row] if res.row else [])
                names = {(str(x.get("model_name")), str(x.get("variant_name"))) for x in fits}
                plates = {mr._nameplate(x.get("model_name")) for x in (res.model_rows or fits)}
                plate = mr._nameplate(target[0])
                if target in names:
                    mark = "FITS"
                    agree += 1
                elif plates and not any(plate in p or p in plate for p in plates):
                    mark = "OTHER MODEL"
                    differ += 1
                elif names and res.status in ("IDENTIFIED", "AMBIGUOUS"):
                    mark = "OTHER VARIANT"
                    differ += 1
                else:
                    mark = "model agrees" if plates else "unreadable"
                papers_out.append(f"{doc['type']}: {words} [{mark}]")
            verdict = ("no other paper on file" if not docs else "another paper DIFFERS" if differ
                       else "another paper fits this SKU" if agree else "other papers do not decide")
            verdicts[("corrected: " if decision.get("was") else "set: ") + verdict] += 1
            if differ:
                print("   DIFFERS:", j({"ref": r["journey_reference"], "sku": " / ".join(target), "was": decision.get("was"),
                                         "dms": decision["dms"], "form": decision["bookingForm"], "papers": papers_out}))
        print("verdicts:", j(dict(sorted(verdicts.items()))))


# ── ninth pass: where the SKUs stand after the DMS job, and the job's own rows ──
def ninth_pass() -> None:
    with engine.connect() as c:
        set_tenant_context(c, LIVE)
        rows = c.execute(PASS1, {"t": LIVE}).mappings().all()
        print(f"\n########## Ninth pass, Mahindra Orissa: {len(rows)} bookings after the DMS job")
        print("SKU by how it was set:", j(dict(Counter(
            str(r["match_basis"]) if r["product_sku_id"] else "NO SKU" for r in rows).most_common())))
        dms_set = [r for r in rows if r["match_basis"] == "AUTO_DMS_MATCHED"]
        replaced = [r for r in dms_set if isinstance(r["match_evidence"], dict) and r["match_evidence"].get("replaced")]
        print(f"set from the DMS: {len(dms_set)}; of them replacing an earlier SKU: {len(replaced)}; "
              f"price check on all: {j(dict(Counter(str((r['match_evidence'] or {}).get('priceCheck')) for r in dms_set)))}")
        print("by the minute set (UTC):", j(dict(sorted(Counter(str(r["pin_updated"])[:15] + "0" for r in dms_set).items()))))
        for job in c.execute(text("""
            SELECT tag, status, requested_by, requested_at_utc, finished_at_utc, cardinality(reports) AS n, left(detail, 260) AS detail
              FROM auditcore.p2_worker_jobs WHERE job_kind = 'DMS_SKU_DISCOVERY' ORDER BY requested_at_utc"""), {}).mappings():
            print("job:", j({k: (str(v)[-70:] if k == "tag" else v) for k, v in dict(job).items()}))
        open_tasks = c.execute(text("""
            SELECT t.task_type, count(*) AS n FROM auditcore.p2_tasks t
              JOIN auditcore.journey_products jp ON jp.tenant_id = t.tenant_id AND jp.journey_id = t.journey_id
             WHERE t.tenant_id = :t AND jp.match_basis = 'AUTO_DMS_MATCHED'
               AND t.task_status IN ('READY', 'IN_PROGRESS', 'RETURNED')
               AND (t.task_type LIKE 'SKU%' OR t.title ILIKE '%model%' OR t.title ILIKE '%SKU%')
             GROUP BY 1 ORDER BY 2 DESC"""), {"t": LIVE}).mappings().all()
        print("open SKU / model tasks left on those bookings:", j([dict(x) for x in open_tasks]))


# ── tenth pass: the bookings with no SKU, by month ──
def tenth_pass() -> None:
    with engine.connect() as c:
        set_tenant_context(c, LIVE)
        rows = c.execute(text("""
            SELECT to_char(b.booking_date, 'YYYY-MM') AS booked, to_char(j.created_at_utc + interval '330 minutes', 'YYYY-MM') AS uploaded,
                   left(j.journey_reference, 3) AS dealer,
                   EXISTS (SELECT 1 FROM auditcore.journey_stage_states s WHERE s.tenant_id = j.tenant_id
                            AND s.journey_id = j.journey_id AND s.stage_code = 'DELIVERY') AS delivery
              FROM auditcore.journeys j
              LEFT JOIN auditcore.journey_products jp ON jp.tenant_id = j.tenant_id AND jp.journey_id = j.journey_id
              LEFT JOIN auditcore.bookings b ON b.tenant_id = j.tenant_id AND b.journey_id = j.journey_id
             WHERE j.tenant_id = :t AND jp.product_sku_id IS NULL"""), {"t": LIVE}).mappings().all()
        print(f"\n########## Tenth pass, Mahindra Orissa: {len(rows)} bookings with no SKU")
        print("by booking date month:", j(dict(sorted(Counter(r["booked"] or "no booking date" for r in rows).items()))))
        print("by month uploaded (IST):", j(dict(sorted(Counter(r["uploaded"] for r in rows).items()))))
        print("by dealer prefix:", j(dict(Counter(r["dealer"] for r in rows).most_common())))
        print("delivery stage started:", j(dict(Counter("delivery started" if r["delivery"] else "booking only" for r in rows))))
        print("booking month x delivery:", j(dict(sorted(Counter(
            f"{r['booked'] or 'no date'} {'delivery' if r['delivery'] else 'booking only'}" for r in rows).items()))))


# ── eleventh pass: the November bookings with no SKU -- why the DMS dump did not set each ──
def eleventh_pass() -> None:
    with engine.connect() as c:
        set_tenant_context(c, LIVE)
        journeys = c.execute(text("""
            SELECT j.journey_id, j.journey_reference, j.dealer_id, b.booking_date, d.dealer_name
              FROM auditcore.journeys j
              JOIN auditcore.bookings b ON b.tenant_id = j.tenant_id AND b.journey_id = j.journey_id
              JOIN auditcore.dealers d ON d.tenant_id = j.tenant_id AND d.dealer_id = j.dealer_id
              LEFT JOIN auditcore.journey_products jp ON jp.tenant_id = j.tenant_id AND jp.journey_id = j.journey_id
             WHERE j.tenant_id = :t AND jp.product_sku_id IS NULL
               AND b.booking_date >= DATE '2026-11-01' AND b.booking_date < DATE '2026-12-01'
             ORDER BY b.booking_date"""), {"t": LIVE}).mappings().all()
        last = {(str(r["dealer_id"]), r["dump_kind"]): r["last"] for r in c.execute(text("""
            SELECT dealer_id, dump_kind, max(business_date) AS last FROM auditcore.p2_dms_dumps
             WHERE tenant_id = :t AND status = 'ACTIVE' GROUP BY 1, 2"""), {"t": LIVE}).mappings()}
        print(f"\n########## Eleventh pass, Mahindra Orissa: {len(journeys)} November bookings with no SKU")
        print("newest current dump per dealer:", j({f"{r['dealer_name']} {k}": last.get((str(r['dealer_id']), k))
                                                     for r in journeys for k in ("BOOKING", "DELIVERY")}))
        aliases = mr._oem_model_aliases(c, oem_code="MAHINDRA")
        buckets: Counter = Counter()
        by_dealer: Counter = Counter()
        examples: dict[str, list] = {}
        for jn in journeys:
            journey_id = UUID(str(jn["journey_id"]))
            try:
                if mr.booking_cancelled(c, tenant_id=LIVE, journey_id=journey_id):
                    bucket = "cancelled booking"
                    buckets[bucket] += 1
                    continue
                state = mr._pin_state(c, tenant_id=LIVE, journey_id=journey_id)
                dms = mr._dms_readings(c, tenant_id=LIVE, journey_id=journey_id)
                bookings = [b for b in mr._booking_readings(c, tenant_id=LIVE, journey_id=journey_id, state=state)
                            if b.get("documentType") != "journey"]
                offered = [b.get("exShowroom") for b in bookings if b.get("exShowroom") is not None]
                form = " / ".join(str(v) for v in ((bookings[0].get("model"), bookings[0].get("variant")) if bookings else ()) if v)
                item = {"ref": jn["journey_reference"], "booked": str(jn["booking_date"]), "form": form or None,
                        "formPrice": str(offered[0]) if offered else None}
                if not dms:
                    newest = last.get((str(jn["dealer_id"]), "BOOKING"))
                    bucket = ("1. no DMS row matched: booked after the dealer's newest booking dump" if newest is None or jn["booking_date"] > newest
                              else "2. no DMS row matched, though the booking dump covers its date")
                else:
                    current = mr._current_rows(c, tenant_id=LIVE, journey_id=journey_id)
                    if current.get("skipped"):
                        bucket = f"3. DMS row matched, no price list for the date ({current.get('reason')})"
                    else:
                        registration = mr._journey_registration(c, tenant_id=LIVE, journey_id=journey_id)["category"]
                        outcomes = []
                        for reading in dms:
                            res = mr._identify(current["rows"], reading, aliases=aliases, registration=registration)
                            words = " / ".join(str(v) for v in (reading.get("model"), reading.get("variant")) if v)
                            if reading.get("nameAgrees") is False:
                                outcomes.append((6, "6. DMS row is another customer's name", words, None, None))
                            elif not res.identified:
                                variant = str(reading.get("variant") or "").strip()
                                why = "the row gives no variant" if not variant else {
                                    "AMBIGUOUS": "its words fit several SKUs", "REGISTRATION_UNKNOWN": "private or commercial not known",
                                    "UNRECOGNISED_WORD": "a variant word the price list does not carry",
                                    "CATEGORY_UNCERTAIN": "EV or ICE not certain", "NO_MODEL": "model word not recognised",
                                    "NO_MATCH": "no SKU fits its words"}.get(res.status, res.status)
                                outcomes.append((5, f"5. DMS words do not name one SKU: {why}", words,
                                                 sorted({str(x.get('variant_name')) for x in res.candidates})[:4], res.detail.get("unrecognised")))
                            else:
                                master = mr._to_decimal(res.row.get("master_ex_showroom"))
                                sku = f"{res.row.get('model_name')} / {res.row.get('variant_name')} @ {master}"
                                if not offered:
                                    outcomes.append((4, "4b. DMS names one SKU; the booking form's ex-showroom was not read", words, sku, None))
                                elif any(mr.price_check(master, o) == "MATCH" for o in offered):
                                    outcomes.append((0, "0. DMS names one SKU at the form's price (should be set)", words, sku, None))
                                else:
                                    outcomes.append((4, "4a. DMS names one SKU, at another price than the booking form's", words, sku, None))
                        best = min(outcomes, key=lambda o: o[0])
                        bucket = best[1]
                        item.update({"dms": [o[2] for o in outcomes], "dmsSku": best[3], "unrecognised": best[4]})
                buckets[bucket] += 1
                by_dealer[f"{jn['dealer_name']}: {bucket[:2]}"] += 1
                if len(examples.setdefault(bucket, [])) < 7:
                    examples[bucket].append(item)
            except Exception as exc:  # noqa: BLE001
                buckets[f"failed: {type(exc).__name__}"] += 1
        print("why not set:", j(dict(sorted(buckets.items()))))
        print("by dealer and reason number:", j(dict(sorted(by_dealer.items()))))
        for bucket, items in sorted(examples.items()):
            print(f"  {bucket}")
            for item in items:
                print("    ", j(item))


# ── twelfth pass: the price-pick and receipt-date rules as built (b2c8466), on EVERY booking: what the
# ladder would decide now against the SKU on file. Read only ──
def twelfth_pass() -> None:
    with engine.connect() as c:
        set_tenant_context(c, LIVE)
        rows = c.execute(PASS1, {"t": LIVE}).mappings().all()
        dated = {str(r[0]) for r in c.execute(text(
            "SELECT journey_id FROM auditcore.bookings WHERE tenant_id = :t AND booking_date IS NOT NULL"), {"t": LIVE})}
        print(f"\n########## Twelfth pass, Mahindra Orissa: the ladder as built on {len(rows)} bookings")
        outcome: Counter = Counter()
        picked: Counter = Counter()
        receipt_dated: Counter = Counter()
        changes, sets = [], []
        for r in rows:
            journey_id = UUID(str(r["journey_id"]))
            was = str(r["match_basis"]) if r["product_sku_id"] else "NO SKU"
            try:
                if mr.booking_cancelled(c, tenant_id=LIVE, journey_id=journey_id):
                    outcome[f"{was}: cancelled booking"] += 1
                    continue
                state = mr._pin_state(c, tenant_id=LIVE, journey_id=journey_id)
                ev = mr._evaluate(c, tenant_id=LIVE, journey_id=journey_id, state=state)
                plan = mr._decide(ev, state, recheck_legacy=False)
            except Exception as exc:  # noqa: BLE001
                outcome[f"{was}: failed {type(exc).__name__}"] += 1
                continue
            action = plan.get("action")
            if ev.get("skipped"):
                outcome[f"{was}: {action} ({ev.get('reason')})"] += 1
                continue
            target = None
            if action == "INVOICE_SET":
                target, source = plan["target"]["result"], plan["target"]["reading"]
            elif action == "BOOKING_PIN":
                target, source = ev["bookingResult"], ev["booking"]
            elif action == "INVOICE_WORDS_PIN":
                target, source = plan["fallback"]["result"], plan["fallback"]["reading"]
            elif action == "DMS_PIN":
                target, source = plan["dms"]["result"], plan["dms"]["reading"]
            if target is None:
                outcome[f"{was}: {action}"] += 1
                continue
            new_sku = str(target.row["product_sku_id"])
            same = new_sku == str(r["product_sku_id"])
            by_price = bool(target.detail.get("pricePicked"))
            by_receipt = str(r["journey_id"]) not in dated
            label = f"{was}: {action} -> " + ("the same SKU" if same else "SETS A SKU" if was == "NO SKU" else "ANOTHER SKU")
            outcome[label] += 1
            if not same:
                if by_price:
                    picked[f"{was}: {action} from {target.detail['pricePicked'].get('from')}"] += 1
                if by_receipt:
                    receipt_dated[f"{was}: {action}"] += 1
                item = {"ref": r["journey_reference"], "was": f"{r['sku_model']} / {r['sku_variant']} [{was}]" if r["product_sku_id"] else None,
                        "to": f"{target.row.get('model_name')} / {target.row.get('variant_name')}", "by": action,
                        "words": " / ".join(str(v) for v in (source.get("model"), source.get("variant")) if v),
                        "pricePicked": target.detail.get("pricePicked"), "pricedOnReceipt": by_receipt}
                (sets if was == "NO SKU" else changes).append(item)
        print("what the ladder decides, by how the SKU stands now:", j(dict(sorted(outcome.items()))))
        print("of the new or changed SKUs, picked by price:", j(dict(picked.most_common())))
        print("of the new or changed SKUs, priced on the earliest receipt (no booking date):", j(dict(receipt_dated.most_common())))
        for item in changes[:80]:
            print("   CHANGE:", j(item))
        for item in sets[:45]:
            print("   set:", j(item))


def thirteenth_pass() -> None:
    """The bookings the earliest receipt now gives a pricing date: how many, which
    month, whether a price master is in force on it, and whether the Deal holds
    standards today (those would follow the price master of the receipt's date)."""
    import audit_core.uc03_booking_day as booking_day
    from audit_core.uc03_sku_candidates import journey_price_plan, journey_pricing_date

    real = booking_day.FIRST_RECEIPT_SQL
    none = ("SELECT j.journey_id, NULL::date AS first_receipt FROM auditcore.journeys j "
            "WHERE j.tenant_id = :t AND false")
    with engine.connect() as c:
        set_tenant_context(c, LIVE)
        rows = c.execute(PASS1, {"t": LIVE}).mappings().all()
        with_standard = {str(r[0]) for r in c.execute(text(
            "SELECT DISTINCT journey_id FROM auditcore.commercial_lines "
            "WHERE tenant_id = :t AND standard_amount IS NOT NULL"), {"t": LIVE})}
        print(f"\n########## Thirteenth pass, Mahindra Orissa: bookings priced on the earliest receipt, of {len(rows)}")
        undated, by_month, in_force, standards, sku = 0, Counter(), Counter(), Counter(), Counter()
        still_none = 0
        refs: list[str] = []
        for r in rows:
            journey_id = UUID(str(r["journey_id"]))
            booking_day.FIRST_RECEIPT_SQL = none
            try:
                before = journey_pricing_date(c, tenant_id=LIVE, journey_id=journey_id)
            finally:
                booking_day.FIRST_RECEIPT_SQL = real
            if before is not None:
                continue
            undated += 1
            after = journey_pricing_date(c, tenant_id=LIVE, journey_id=journey_id)
            if after is None:
                still_none += 1
                continue
            by_month[after.strftime("%Y-%m")] += 1
            refs.append(str(r["journey_reference"]))
            plan = journey_price_plan(c, tenant_id=LIVE, journey_id=journey_id)
            key = "price master in force" if plan.get("plan") is not None else "NO price master in force"
            in_force[key] += 1
            standards[f"{key}; Deal holds standards today: {str(r['journey_id']) in with_standard}"] += 1
            sku[f"{key}; SKU today: {str(r['match_basis']) if r['product_sku_id'] else 'none'}"] += 1
        print("bookings with no pricing date before the receipt rule:", undated, "| still none (no usable receipt date):", still_none)
        print("priced on the earliest receipt, by its month:", j(dict(sorted(by_month.items()))))
        print("price master on that date:", j(dict(in_force.most_common())))
        print("and the Deal's standards today:", j(dict(standards.most_common())))
        print("and the SKU today:", j(dict(sku.most_common())))
        print("REFS:", ",".join(sorted(refs)))


def fourteenth_pass() -> None:
    """After #988's jobs: the SKUs by how they were set, the price picks, and the Deals of the
    bookings priced on their earliest receipt."""
    from pathlib import Path

    refs = [r for r in Path(__file__).with_name("receipt_priced_refs.txt").read_text().strip().split(",") if r]
    with engine.connect() as c:
        set_tenant_context(c, LIVE)
        rows = c.execute(PASS1, {"t": LIVE}).mappings().all()
        print(f"\n########## Fourteenth pass, Mahindra Orissa: {len(rows)} bookings after #988's jobs")
        print("SKU by how it was set:", j(dict(Counter(
            str(r["match_basis"]) if r["product_sku_id"] else "NO SKU" for r in rows).most_common())))
        picked = [r for r in rows if r["product_sku_id"] and isinstance(r["match_evidence"], dict)
                  and r["match_evidence"].get("pricePicked")]
        print(f"SKUs picked by the document's price: {len(picked)}:",
              j(dict(Counter(str(r["match_basis"]) for r in picked).most_common())),
              "| price check:", j(dict(Counter(str(r["match_evidence"].get("priceCheck")) for r in picked))))
        today = [r for r in rows if r["product_sku_id"] and str(r["pin_updated"])[:10] == "2026-11-30"]
        print(f"SKUs set or re-stamped on 30 Nov (UTC): {len(today)}:",
              j(dict(Counter(str(r["match_basis"]) for r in today).most_common())))
        for job in c.execute(text("""
            SELECT job_kind, tag, status, requested_at_utc, finished_at_utc, left(detail, 300) AS detail
              FROM auditcore.p2_worker_jobs
             WHERE requested_at_utc >= '2026-11-30' AND job_kind IN ('DMS_SKU_DISCOVERY', 'SKU_RUN', 'RULES_RERUN')
             ORDER BY requested_at_utc"""), {}).mappings():
            print("job:", j({k: (str(v)[-60:] if k == "tag" else v) for k, v in dict(job).items()}))
        for run in c.execute(text("""
            SELECT started_by_actor_id, status, started_at_utc,
                   (SELECT count(*) FROM auditcore.sku_resolution_run_items i
                     WHERE i.tenant_id = r.tenant_id AND i.run_id = r.run_id) AS items
              FROM auditcore.sku_resolution_runs r
             WHERE r.tenant_id = :t AND r.started_at_utc >= '2026-11-30' ORDER BY r.started_at_utc"""),
                {"t": LIVE}).mappings():
            print("sku run:", j(dict(run)))
        facts = c.execute(text("""
            SELECT j.journey_reference,
                   (jp.product_sku_id IS NOT NULL) AS has_sku,
                   EXISTS (SELECT 1 FROM auditcore.commercial_lines l WHERE l.tenant_id = j.tenant_id
                            AND l.journey_id = j.journey_id AND l.standard_amount IS NOT NULL) AS standards,
                   EXISTS (SELECT 1 FROM auditcore.discount_applications d WHERE d.tenant_id = j.tenant_id
                            AND d.journey_id = j.journey_id) AS offers,
                   EXISTS (SELECT 1 FROM auditcore.p2_tasks t WHERE t.tenant_id = j.tenant_id
                            AND t.journey_id = j.journey_id AND t.task_type = 'PRICE_MASTER_NOT_IN_FORCE'
                            AND t.task_status IN ('READY', 'IN_PROGRESS', 'RETURNED')) AS no_master_task
              FROM auditcore.journeys j
              LEFT JOIN auditcore.journey_products jp ON jp.tenant_id = j.tenant_id AND jp.journey_id = j.journey_id
             WHERE j.tenant_id = :t AND j.journey_reference = ANY(:r)"""), {"t": LIVE, "r": refs}).mappings().all()
        print(f"the {len(facts)} bookings priced on their earliest receipt:",
              j(dict(Counter(f"SKU {x['has_sku']}; Deal standards {x['standards']}; offers {x['offers']}; "
                             f"no-price-master task {x['no_master_task']}" for x in facts).most_common())))
        queue = c.execute(text("""
            SELECT q.work_status, count(*) AS n FROM auditcore.p2_work_queue q
              JOIN auditcore.journeys j ON j.tenant_id = q.tenant_id AND j.journey_id = q.journey_id
             WHERE q.tenant_id = :t AND q.work_type = 'CONTROL_EVALUATE' AND q.work_key LIKE 'unit:%:NATIVE:%'
               AND j.journey_reference = ANY(:r)
             GROUP BY 1"""), {"t": LIVE, "r": refs}).mappings().all()
        print("the refresh's work, by status:", j([dict(x) for x in queue]))


PASSES = os.environ.get("PASSES", "123")
if "1" in PASSES:
    first_pass()
if "2" in PASSES:
    second_pass()
if "3" in PASSES:
    third_pass()
if "4" in PASSES:
    fourth_pass()
if "5" in PASSES:
    fifth_pass()
if "6" in PASSES:
    sixth_pass()
if "7" in PASSES:
    seventh_pass()
if "8" in PASSES:
    eighth_pass()
if "9" in PASSES:
    ninth_pass()
if "A" in PASSES:
    tenth_pass()
if "B" in PASSES:
    eleventh_pass()
if "C" in PASSES:
    twelfth_pass()
if "D" in PASSES:
    thirteenth_pass()
if "E" in PASSES:
    fourteenth_pass()
