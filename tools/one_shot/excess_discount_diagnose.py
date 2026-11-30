"""One-shot, READ ONLY (30 Nov 2026): every NDC copy with a money field a person corrected --
what the correction changed, who made it and when, and whether the copy's rows meet the
totals printed on it as read and as corrected. The public log carries counts only; the
list (people's names, booking references, amounts) is printed encrypted to a key held by
the session that asked for it."""
from __future__ import annotations

import base64
import json
import os
import zlib
from collections import Counter, defaultdict

from audit_core.uc03_statement_correction_restore import MONEY_FIELDS, corrected_copies
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.task_manager import known_names
from audit_core.uc03_account_statement import _label, _side_amount, line_rows
from audit_core.uc03_statement_totals import statement_differences

T = os.environ["TENANT_ID"]
PUBLIC_KEY = os.environ["REPORT_PUBLIC_KEY"]


def rows_of(value) -> Counter:
    out: Counter = Counter()
    for row in line_rows(value):
        side = _side_amount(row)
        out[(_label(row.get("particulars_raw")), side[0] if side else "-", str(side[1]) if side else "")] += 1
    return out


def short(value, limit=400):
    s = value if isinstance(value, str) else json.dumps(value, default=str)
    return s if len(s) <= limit else s[:limit] + "..."


def outcome(read, corrected) -> str:
    if read is None or corrected is None:
        return "NOT_JUDGED"
    if read == 0 and corrected == 0:
        return "FINE_BOTH"
    if corrected == 0:
        return "FIXED"
    if read == 0:
        return "BROKE"
    return "CLOSER" if corrected < read else "SAME_GAP" if corrected == read else "FURTHER"


def gaps(fields) -> list:
    from audit_core.uc03_account_statement import _discount_detail_rows
    fields = {k: v for k, v in fields.items() if v not in (None, "", "null")}
    details = _discount_detail_rows(fields)
    if details:
        fields["line_items"] = [*line_rows(fields.get("line_items")), *details]
    return [(d["total"], str(d["difference"])) for d in (statement_differences(fields) or [])]


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=180000"})
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        items = corrected_copies(c, T)
        names = known_names(c, tenant_id=T)
        journeys = sorted({str(i["journeyId"]) for i in items})
        fields = c.execute(text("""
            SELECT f.journey_id, f.di_document_id, f.field_key, f.extracted_value, f.effective_value,
                   (f.is_modified OR f.modified_value IS NOT NULL) AS changed,
                   f.modified_by_actor_id::text AS by_actor, f.modified_at_utc AT TIME ZONE 'Asia/Kolkata' AS at_ist,
                   EXISTS (SELECT 1 FROM auditcore.evidence e WHERE e.tenant_id=f.tenant_id AND e.journey_id=f.journey_id
                           AND e.di_document_id=f.di_document_id AND e.association_status='ACTIVE') AS active
            FROM auditcore.journey_document_extracted_fields f
            WHERE f.tenant_id=:t AND f.source_document_type_key='customer_ledger'
              AND f.journey_id = ANY(CAST(:j AS uuid[]))
            ORDER BY f.updated_at_utc"""), {"t": T, "j": journeys}).mappings().all()
        log = c.execute(text("""
            SELECT di_document_id, field_key, previous_value, new_value, change_reason, actor_id, actor_role_code,
                   changed_at_utc AT TIME ZONE 'Asia/Kolkata' AS at_ist, remarks
            FROM auditcore.journey_field_change_log
            WHERE tenant_id=:t AND journey_id = ANY(CAST(:j AS uuid[])) AND field_key = ANY(:k)
            ORDER BY changed_at_utc"""), {"t": T, "j": journeys, "k": list(MONEY_FIELDS)}).mappings().all()
        outlets = dict(c.execute(text("""
            SELECT j.journey_id::text, j.created_by_display_name FROM auditcore.journeys j
            WHERE j.tenant_id=:t AND j.journey_id = ANY(CAST(:j AS uuid[]))"""), {"t": T, "j": journeys}).all())
    by_doc: dict[str, dict] = defaultdict(lambda: {"read": {}, "used": {}, "by": {}, "active": False, "journey": None})
    for r in fields:
        d = by_doc[str(r["di_document_id"])]
        d["journey"], d["active"] = str(r["journey_id"]), bool(r["active"])
        d["read"][r["field_key"]], d["used"][r["field_key"]] = r["extracted_value"], r["effective_value"]
        if r["changed"] and r["field_key"] in MONEY_FIELDS:
            d["by"][r["field_key"]] = (r["by_actor"], str(r["at_ist"])[:16] if r["at_ist"] else None)
    log_by: dict[tuple[str, str], list] = defaultdict(list)
    for r in log:
        log_by[(str(r["di_document_id"]), r["field_key"])].append(r)
    report, counts = [], Counter()
    for item in items:
        doc_id = str(item["diDocumentId"])
        d = by_doc[doc_id]
        kind = outcome(item["gapAsRead"], item["gapAsCorrected"])
        counts[kind] += 1
        changes = []
        for key in item["fields"]:
            trail = [{"who": names.get(str(e["actor_id"]), str(e["actor_id"])), "actor": str(e["actor_id"]),
                      "role": e["actor_role_code"], "at": str(e["at_ist"])[:16], "reason": e["change_reason"],
                      "remarks": e["remarks"]} for e in log_by.get((doc_id, key), [])]
            actor, at = d["by"].get(key, (None, None))
            entry = {"field": key, "trail": trail,
                     "current": {"who": names.get(str(actor), str(actor)), "actor": actor, "at": at}}
            if key in ("line_items",):
                read, used = rows_of(d["read"].get(key)), rows_of(d["used"].get(key))
                entry["removed"] = [list(k) for k in (read - used).elements()]
                entry["added"] = [list(k) for k in (used - read).elements()]
            else:
                entry["asRead"], entry["asCorrected"] = short(d["read"].get(key)), short(d["used"].get(key))
            changes.append(entry)
        row = {"ref": item["journeyReference"], "doc": doc_id[:8], "stage": item["stage"], "outcome": kind,
               "decision": item["decision"], "gapAsRead": str(item["gapAsRead"]), "gapAsCorrected": str(item["gapAsCorrected"]),
               "journeyCreatedBy": outlets.get(str(item["journeyId"])), "changes": changes}
        if kind in ("BROKE", "FURTHER"):
            row["totalsNotMetAsCorrected"] = gaps(d["used"])
            row["totalsNotMetAsRead"] = gaps(d["read"])
            row["totals"] = {k: {"read": short(d["read"].get(k), 40), "used": short(d["used"].get(k), 40)}
                             for k in ("total_cost", "gross_value", "net_value", "total_receipts", "balance_amount")}
            others = []
            for other_id, o in by_doc.items():
                if other_id == doc_id or o["journey"] != d["journey"] or not o["active"]:
                    continue
                other_rows = rows_of(o["used"].get("line_items"))
                seen = {}
                for ch in changes:
                    for label, side, amount in ch.get("removed", []) + ch.get("added", []):
                        seen.setdefault(label, sorted({a for (l, s, a) in other_rows if l == label}))
                others.append({"doc": other_id[:8], "corrected": bool(o["by"]), "gaps": gaps(o["used"]), "sameRows": seen,
                               "totals": {k: short(o["used"].get(k), 40) for k in ("total_cost", "net_value", "total_receipts")}})
            row["otherCopies"] = others
        report.append(row)
    print("COPIES WITH A MONEY FIELD CORRECTED BY A PERSON", len(items), dict(counts))
    # What the booking's other documents say on each line, for the copies a correction stopped adding up.
    from audit_core.uc03_p2_journey360 import deal
    wanted = {str(i["journeyId"]): i["journeyReference"] for i in items
              if outcome(i["gapAsRead"], i["gapAsCorrected"]) == "BROKE" or i["journeyReference"] == "UTK-PP-261023-008"}
    deals = {}
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        for journey_id, ref in wanted.items():
            try:
                view = deal(c, tenant_id=T, journey_id=__import__("uuid").UUID(journey_id))
            except Exception as exc:  # noqa: BLE001
                deals[ref] = {"error": type(exc).__name__}
                continue
            deals[ref] = {
                "lines": [{"key": r.get("key"), "current": r.get("current"), "booking": r.get("booking"),
                           "billed": r.get("billed"), "sources": r.get("sources")}
                          for g in view.get("categories") or [] for r in g.get("components") or []
                          if r.get("sources") or r.get("current")],
                "discounts": [{"key": d.get("key"), "current": d.get("current"), "sources": d.get("sources"),
                               "verdict": d.get("verdict")} for d in view.get("discounts") or []],
                "summary": view.get("summary"),
            }
    print("DEALS READ", len(deals))
    report = {"copies": report, "deals": deals}
    payload = zlib.compress(json.dumps(report, default=str).encode(), 9)
    key, nonce = AESGCM.generate_key(256), os.urandom(12)
    sealed = nonce + AESGCM(key).encrypt(nonce, payload, None)
    wrapped = serialization.load_pem_public_key(PUBLIC_KEY.encode()).encrypt(
        key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    print("SEALKEY", base64.b64encode(wrapped).decode())
    body = base64.b64encode(sealed).decode()
    for n, start in enumerate(range(0, len(body), 3000)):
        print(f"SEAL {n:04d} {body[start:start + 3000]}")
    print("SEALEND", len(body))


if __name__ == "__main__":
    main()
