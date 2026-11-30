"""One-shot, READ ONLY (30 Nov 2026): for every NDC copy with a money field a person corrected,
which Deal lines the correction moved (as the reader takes the rows before and after) and what
the booking's other documents say on those lines. Also confirms no reading was restored. The
public log carries counts only; the detail is printed sealed to the asking session's key."""
from __future__ import annotations

import base64
import json
import os
import time
import zlib
from collections import defaultdict
from uuid import UUID

from audit_core.uc03_statement_correction_restore import corrected_copies
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import (
    _discount_detail_rows,
    line_rows,
    read_statement,
)
from audit_core.uc03_p2_journey360 import deal

T = os.environ["TENANT_ID"]
PUBLIC_KEY = os.environ["REPORT_PUBLIC_KEY"]
TOTALS = ("total_cost", "gross_value", "net_value", "total_receipts", "balance_amount", "discount_value", "discount_details_total")


def reading(fields):
    fields = {k: v for k, v in fields.items() if v not in (None, "", "null")}
    return read_statement([*line_rows(fields.get("line_items")), *_discount_detail_rows(fields)])


def moved(a, b) -> list:
    out = []
    for kind, x, y in (("LINE", a.components, b.components), ("DISCOUNT", a.discounts, b.discounts)):
        for key in sorted(set(x) | set(y)):
            if x.get(key) != y.get(key):
                out.append([kind, key, str(x.get(key)), str(y.get(key))])
    if a.financer != b.financer:
        out.append(["LOAN", "loan", str(a.financer), str(b.financer)])
    if a.receipts != b.receipts:
        out.append(["RECEIPTS", "receipts", str(a.receipts), str(b.receipts)])
    if a.old_vehicle_value != b.old_vehicle_value:
        out.append(["OLD_VEHICLE", "old_vehicle", str(a.old_vehicle_value), str(b.old_vehicle_value)])
    return out


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=180000"})
    started = time.monotonic()
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        print("READINGS RESTORED BY THE TOOL (field changes logged by it):", c.execute(text(
            "SELECT count(*) FROM auditcore.journey_field_change_log WHERE tenant_id=:t AND actor_id LIKE 'SYSTEM:ndc-correction-restore%'"),
            {"t": T}).scalar())
        items = corrected_copies(c, T)
        journeys = sorted({str(i["journeyId"]) for i in items})
        rows = c.execute(text("""
            SELECT f.di_document_id, f.field_key, f.extracted_value, f.effective_value
            FROM auditcore.journey_document_extracted_fields f
            WHERE f.tenant_id=:t AND f.source_document_type_key='customer_ledger'
              AND f.journey_id = ANY(CAST(:j AS uuid[])) ORDER BY f.updated_at_utc"""), {"t": T, "j": journeys}).mappings().all()
        by_doc: dict[str, dict] = defaultdict(lambda: {"read": {}, "used": {}})
        for r in rows:
            by_doc[str(r["di_document_id"])]["read"][r["field_key"]] = r["extracted_value"]
            by_doc[str(r["di_document_id"])]["used"][r["field_key"]] = r["effective_value"]
        report, deals, failed = [], {}, 0
        for item in items:
            d = by_doc[str(item["diDocumentId"])]
            try:
                changes = moved(reading(d["read"]), reading(d["used"]))
            except Exception as exc:  # noqa: BLE001
                changes, failed = [["ERROR", type(exc).__name__, "", ""]], failed + 1
            totals = {k: [str(d["read"].get(k))[:40], str(d["used"].get(k))[:40]] for k in TOTALS
                      if d["read"].get(k) != d["used"].get(k)}
            report.append({"ref": item["journeyReference"], "doc": str(item["diDocumentId"])[:8], "journey": str(item["journeyId"]),
                           "gapAsRead": str(item["gapAsRead"]), "gapAsCorrected": str(item["gapAsCorrected"]),
                           "moved": changes, "totals": totals})
        for journey_id in journeys:
            if time.monotonic() - started > int(os.environ.get("SCAN_SECONDS", "1500")):
                break
            try:
                view = deal(c, tenant_id=T, journey_id=UUID(journey_id))
            except Exception as exc:  # noqa: BLE001
                deals[journey_id] = {"error": type(exc).__name__}
                continue
            lines = {}
            for g in view.get("categories") or []:
                for r in g.get("components") or []:
                    lines[r.get("key")] = [[s.get("documentType"), str(s.get("amount"))] for s in r.get("sources") or []]
            for r in view.get("discounts") or []:
                lines["D:" + str(r.get("key"))] = [[s.get("documentType"), str(s.get("amount"))] for s in r.get("sources") or []]
            deals[journey_id] = {"lines": lines, "summary": view.get("summary")}
    print("COPIES", len(report), "| reader errors", failed, "| deals read", len(deals), "of", len(journeys))
    payload = zlib.compress(json.dumps({"copies": report, "deals": deals}, default=str).encode(), 9)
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
