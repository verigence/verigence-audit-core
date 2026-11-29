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
