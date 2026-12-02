"""One-shot, READ ONLY (2 Dec 2026): how the value in use came to differ from the reading on
NDC copies -- the change trail of three bookings' copies, and across every copy how many
fields are in use with a value other than the reading without being marked as a correction,
or marked as one by the system rather than a person. Row labels and amounts only; no names."""
from __future__ import annotations

import json
import os
from collections import Counter, defaultdict

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context

T = os.environ["TENANT_ID"]
REFS = [r.strip() for r in os.environ["REFS"].split(",") if r.strip()]
MONEY = ("line_items", "discount_details", "discount_details_total", "discount_value", "total_cost", "gross_value",
         "net_value", "total_receipts", "balance_amount")


def norm(v):
    if v is None:
        return None
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return v.strip()
    return json.dumps(v, sort_keys=True, default=str)


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=180000"})
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        rows = c.execute(text("""
            SELECT j.journey_reference AS ref, f.di_document_id::text AS doc, f.field_key, f.extracted_value, f.effective_value,
                   f.modified_value, f.is_modified, f.modified_by_actor_id::text AS actor,
                   f.modified_at_utc AT TIME ZONE 'Asia/Kolkata' AS modified_ist,
                   f.updated_at_utc AT TIME ZONE 'Asia/Kolkata' AS updated_ist, f.created_at_utc AT TIME ZONE 'Asia/Kolkata' AS created_ist
            FROM auditcore.journey_document_extracted_fields f
            JOIN auditcore.journeys j ON j.tenant_id=f.tenant_id AND j.journey_id=f.journey_id
            WHERE f.tenant_id=:t AND f.source_document_type_key='customer_ledger' AND f.field_key = ANY(:k)
              AND EXISTS (SELECT 1 FROM auditcore.evidence e WHERE e.tenant_id=f.tenant_id AND e.journey_id=f.journey_id
                          AND e.di_document_id=f.di_document_id AND e.association_status='ACTIVE')"""), {"t": T, "k": list(MONEY)}).mappings().all()
        stats, by_field, actors = Counter(), Counter(), Counter()
        docs = defaultdict(set)
        for r in rows:
            differs = norm(r["extracted_value"]) != norm(r["effective_value"])
            marked = bool(r["is_modified"]) or r["modified_value"] is not None
            system = str(r["actor"] or "").upper().startswith("SYSTEM")
            if differs and not marked:
                stats["in use differs from the reading, not marked as a correction"] += 1
                by_field[("unmarked", r["field_key"])] += 1
                docs["unmarked"].add(r["doc"])
            if marked and system:
                stats["marked as a correction by the system"] += 1
                by_field[("system", r["field_key"])] += 1
                actors[r["actor"]] += 1
                docs["system"].add(r["doc"])
            if marked and not system:
                stats["marked as a correction by a person"] += 1
            if marked and not differs:
                stats["marked as a correction but equal to the reading"] += 1
        print("FIELDS", len(rows), dict(stats))
        print("BY FIELD", sorted(by_field.items(), key=lambda kv: -kv[1]))
        print("SYSTEM ACTORS", actors.most_common(10), "| copies: unmarked", len(docs["unmarked"]), "system", len(docs["system"]))
        wanted = [r for r in rows if r["ref"] in REFS]
        ids = sorted({r["doc"] for r in wanted})
        log = c.execute(text("""
            SELECT di_document_id::text AS doc, field_key, change_reason, actor_id, actor_role_code,
                   changed_at_utc AT TIME ZONE 'Asia/Kolkata' AS at_ist, left(previous_value::text, 160) AS prev, left(new_value::text, 160) AS new
            FROM auditcore.journey_field_change_log
            WHERE tenant_id=:t AND di_document_id::text = ANY(:d) AND field_key = ANY(:k) ORDER BY changed_at_utc"""),
            {"t": T, "d": ids, "k": list(MONEY)}).mappings().all()
        for r in sorted(wanted, key=lambda x: (x["ref"], x["doc"], x["field_key"])):
            if norm(r["extracted_value"]) == norm(r["effective_value"]) and not r["is_modified"]:
                continue
            print("==", r["ref"], r["doc"][:8], r["field_key"], "| is_modified", r["is_modified"], "| modified_value set", r["modified_value"] is not None,
                  "| actor", ("SYSTEM" if str(r["actor"] or "").upper().startswith("SYSTEM") else ("PERSON" if r["actor"] else None)),
                  "| modified", str(r["modified_ist"])[:16], "| updated", str(r["updated_ist"])[:16], "| created", str(r["created_ist"])[:16])
            print("     read:", str(r["extracted_value"])[:420])
            print("     used:", str(r["effective_value"])[:420])
        for e in log:
            actor = str(e["actor_id"])
            print("LOG", e["doc"][:8], e["field_key"], e["change_reason"], "SYSTEM:" + actor.split(":", 1)[-1] if actor.upper().startswith("SYSTEM") else "PERSON",
                  e["actor_role_code"], str(e["at_ist"])[:16], "|", e["prev"], "->", e["new"])


if __name__ == "__main__":
    main()
