"""Read-only check (2026-12-12): every delivery of a month, as the Journeys list dates it, against
what the product owner expects of a delivery --

  1. its delivery date read off the gate pass (the main document for the date);
  2. its Deal line items from the NDC / cost sheet, and which document gave them;
  3. insurance called out: in-house (dealership) or Self (external);
  4. the accessories amount called out;
  5. no page of the journey left unread: pages refused by Document Intelligence (blur, contrast,
     size), pages that failed, pages swept unread.

Prints counts only. Writes per-journey rows and the unread pages to CHECK_OUT (a CSV each) for the
workflow to keep as an artifact; undersized pages are also copied as images to CHECK_OUT/pages
so they can be looked at. Changes nothing."""
from __future__ import annotations

import csv
import io
import os
import sys
from collections import Counter
from datetime import date
from pathlib import Path

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_p2_journey_views import _business_dates_lateral

TENANT = os.environ.get("CHECK_TENANT", "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572")
MONTH = os.environ.get("CHECK_MONTH", "2026-11")
OUT = Path(os.environ.get("CHECK_OUT", "/tmp/delivery-check"))

_ACCESSORY_KEYS = ("accessories_cost", "essential_kit_amount", "genuine_accessories_amount",
                   "non_genuine_accessories_amount")
_STATEMENT_TYPES = {"account_statement", "erp_settlement", "cost_sheet_in_place_of_ndc", "customer_ledger",
                    "cost_sheet"}


def deliveries(connection) -> list[dict]:
    sql = f"""
        SELECT j.journey_id, j.journey_reference, d.dealer_name, o.outlet_name, bm.delivery_date,
               (SELECT r.event_date FROM auditcore.p2_dms_dump_rows r
                JOIN auditcore.p2_dms_dumps u ON u.tenant_id = r.tenant_id AND u.dump_id = r.dump_id
                WHERE r.tenant_id = j.tenant_id AND r.journey_id = j.journey_id AND r.dump_kind = 'DELIVERY'
                  AND u.status = 'ACTIVE' AND r.event_date IS NOT NULL
                  AND r.outcome NOT IN ('OUT_OF_PERIOD', 'EXCLUDED', 'DUPLICATE')
                ORDER BY u.business_date DESC, u.uploaded_at_utc DESC, r.row_no DESC LIMIT 1) AS dms_date
        FROM auditcore.journeys j
        JOIN auditcore.dealers d ON d.tenant_id = j.tenant_id AND d.dealer_id = j.dealer_id
        JOIN auditcore.dealer_outlets o ON o.tenant_id = j.tenant_id AND o.outlet_id = j.outlet_id
        {_business_dates_lateral("true")}
        WHERE j.tenant_id = :t AND to_char(bm.delivery_date, 'YYYY-MM') = :month
        ORDER BY d.dealer_name, o.outlet_name, j.journey_reference
    """
    return [dict(r) for r in connection.execute(text(sql), {
        "t": TENANT, "month": MONTH, "timezone": "Asia/Kolkata", "date_floor": date(2026, 7, 1)}).mappings()]


def gate_pass(connection, journey_id) -> tuple[bool, str | None]:
    rows = connection.execute(text("""
        SELECT e.di_document_id,
               (SELECT f.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields f
                WHERE f.tenant_id = e.tenant_id AND f.journey_id = e.journey_id AND f.di_document_id = e.di_document_id
                  AND f.field_key = 'delivery_date' LIMIT 1) AS day
        FROM auditcore.evidence e
        WHERE e.tenant_id = :t AND e.journey_id = :j AND e.association_status = 'ACTIVE'
          AND e.document_type_key = 'gate_pass'
        ORDER BY e.linked_at_utc DESC"""), {"t": TENANT, "j": journey_id}).all()
    return bool(rows), next((r.day for r in rows if r.day), None)


def unread_pages(connection, journey_id) -> list[dict]:
    """Pages of the journey that were never read: refused, failed, or swept unread."""
    return [dict(r) for r in connection.execute(text("""
        SELECT q.queue_id, q.page_number, q.queue_status,
               CASE WHEN q.last_error IS NULL AND q.status_reason LIKE 'The system did not understand%'
                    THEN 'NOT_UNDERSTOOD' ELSE COALESCE(q.last_error, '-') END AS reason,
               q.page_object_key, b.original_filename
        FROM auditcore.p2_document_queue q
        JOIN auditcore.p2_upload_batches b ON b.tenant_id = q.tenant_id AND b.batch_id = q.batch_id
        WHERE q.tenant_id = :t AND q.journey_id = :j AND q.unit_kind = 'PAGE'
          AND b.batch_status <> 'CANCELLED'
          AND (q.queue_status IN ('FAILED', 'DEAD_LETTER', 'NEEDS_REVIEW')
               OR (q.queue_status = 'CANCELLED'
                   AND COALESCE(q.last_error, '') NOT IN ('', 'DUPLICATE_PAGE', 'SUPERSEDED_PAGE'))
               -- a page no document type fitted: kept in Extras, never read (UNRECOGNISED_REASON)
               OR (q.queue_status = 'CANCELLED' AND q.last_error IS NULL
                   AND q.status_reason LIKE 'The system did not understand%'))
          -- the same page read since (sent again, or uploaded again): not unread
          AND NOT EXISTS (
            SELECT 1 FROM auditcore.p2_document_queue q2
            WHERE q2.tenant_id = q.tenant_id AND q2.journey_id = q.journey_id AND q2.queue_id <> q.queue_id
              AND q2.page_sha256 = q.page_sha256 AND q2.queue_status IN ('READY', 'SUPPORTING', 'MERGED'))
        ORDER BY b.original_filename, q.page_number"""), {"t": TENANT, "j": journey_id}).mappings()]


def deal_facts(connection, journey_id) -> dict:
    from audit_core import uc03_p2_journey360 as j360
    from audit_core.uc03_p2_audit_summary import billed_figure

    deal = j360.deal(connection, tenant_id=TENANT, journey_id=journey_id)
    summary = deal.get("summary") or {}
    insurance = deal.get("insurance") or {}
    lines = {c["key"]: c for g in deal.get("categories") or [] for c in g.get("components") or []}
    statement = summary.get("billedSource") == "ACCOUNT_STATEMENT"
    ex = lines.get("ex_showroom_price") or {}
    ex_value, ex_from = billed_figure(ex, statement_only=statement) if ex else (None, None)
    ex_type = next((s.get("documentType") for s in ex.get("sources") or [] if s.get("document") == ex_from), None)
    acc_rows = [lines[k] for k in _ACCESSORY_KEYS if k in lines and not lines[k].get("excluded")]
    acc_values = [billed_figure(r, statement_only=statement)[0] for r in acc_rows]
    acc_total = sum(v for v in acc_values if v is not None) if any(v is not None for v in acc_values) else None
    acc_not_taken = any(r.get("notTaken") for r in acc_rows) or any(
        n.get("key") in _ACCESSORY_KEYS for n in summary.get("notTaken") or [])
    source = insurance.get("source")
    return {
        "line_items_from": ex_type or ("-" if ex_value is None else "deal"),
        "ex_showroom": ex_value,
        "statement_not_read": len(summary.get("statementNotRead") or []),
        # Called out only when the documents (or the PC's answer) decide it; DEFAULT is no policy
        # read, UNCONFIRMED a policy with neither the dealer's code nor a premium on the NDC.
        "insurance": (("SELF" if source == "SELF" else "INHOUSE")
                      if insurance.get("decidedBy") in ("DOCUMENT", "PC")
                      else "NO_POLICY_READ" if insurance.get("decidedBy") == "DEFAULT" else "NOT_CONFIRMED"),
        "insurance_decided_by": insurance.get("decidedBy") or "-",
        "accessories": ("AMOUNT" if acc_total not in (None, 0) else "NONE_TAKEN" if acc_not_taken or acc_total == 0
                        else "NOT_CALLED_OUT"),
        "accessories_amount": acc_total,
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    engine = create_engine(os.environ["DATABASE_URL"])
    rows, pages = [], []
    with engine.begin() as connection:
        set_tenant_context(connection, TENANT)
        found = deliveries(connection)
        print(f"CHECK month={MONTH} deliveries={len(found)}")
        on_file_sql = text("SELECT DISTINCT document_type_key FROM auditcore.evidence WHERE tenant_id=:t "
                           "AND journey_id=:j AND association_status='ACTIVE' AND document_type_key IS NOT NULL")
        for n, d in enumerate(found, 1):
            jid = d["journey_id"]
            has_gp, gp_day = gate_pass(connection, jid)
            on_file = set(connection.execute(on_file_sql, {"t": TENANT, "j": jid}).scalars())
            try:
                facts = deal_facts(connection, jid)
            except Exception as exc:  # noqa: BLE001 -- a read-only report: name the journey and go on
                connection.rollback()
                set_tenant_context(connection, TENANT)
                facts = {"line_items_from": f"ERROR {type(exc).__name__}"}
            unread = unread_pages(connection, jid)
            for p in unread:
                pages.append({"journey": d["journey_reference"], "dealer": d["dealer_name"], **p})
            rows.append({
                "journey": d["journey_reference"], "dealer": d["dealer_name"], "outlet": d["outlet_name"],
                "delivery_date": d["delivery_date"], "dms_date": d["dms_date"], "gate_pass": has_gp,
                "gate_pass_date": gp_day, "ndc": bool(on_file & _STATEMENT_TYPES), **facts,
                "unread_pages": len(unread),
                "unread_reasons": ";".join(sorted({p["reason"] for p in unread})),
                "documents": ";".join(sorted(on_file)),
            })
            if n % 100 == 0:
                print(f"CHECK   {n} done")

    def show(title: str, counter: Counter) -> None:
        print(f"CHECK {title}: " + ", ".join(f"{k}={v}" for k, v in counter.most_common()))

    show("gate pass", Counter("dated" if r["gate_pass_date"] else "on file, no date" if r["gate_pass"]
                              else "none" for r in rows))
    show("line items from", Counter(r.get("line_items_from") for r in rows))
    show("insurance", Counter(r.get("insurance") for r in rows))
    show("accessories", Counter(r.get("accessories") for r in rows))
    show("unread pages by reason", Counter(p["reason"] for p in pages))
    show("journeys with unread pages", Counter(r["dealer"] for r in rows if r["unread_pages"]))
    by_dealer: dict[str, Counter] = {}
    for r in rows:
        c = by_dealer.setdefault(r["dealer"], Counter())
        c["deliveries"] += 1
        c["no gate pass"] += not r["gate_pass"]
        c["gate pass, no date"] += bool(r["gate_pass"] and not r["gate_pass_date"])
        c["no NDC/cost sheet"] += not r["ndc"]
        c["insurance not called out"] += r.get("insurance") in ("NO_POLICY_READ", "NOT_CONFIRMED")
        c["accessories not called out"] += r.get("accessories") == "NOT_CALLED_OUT"
        c["with unread pages"] += bool(r["unread_pages"])
    for dealer, c in by_dealer.items():
        show(f"dealer {dealer}", c)

    # The journeys behind each gap, by reference (no customer data), for the product owner's list.
    gaps = {
        "NO_GATE_PASS": [r for r in rows if not r["gate_pass"]],
        "GATE_PASS_NO_DATE": [r for r in rows if r["gate_pass"] and not r["gate_pass_date"]],
        "NO_LINE_ITEMS": [r for r in rows if r.get("line_items_from") in ("-", None)],
        "INSURANCE_NOT_CALLED_OUT": [r for r in rows if r.get("insurance") in ("NO_POLICY_READ", "NOT_CONFIRMED")],
        "ACCESSORIES_NOT_CALLED_OUT": [r for r in rows if r.get("accessories") == "NOT_CALLED_OUT"],
        "UNREAD_PAGES": [r for r in rows if r["unread_pages"]],
    }
    for gap, members in gaps.items():
        for r in members:
            detail = {"INSURANCE_NOT_CALLED_OUT": f"{r.get('insurance')} insurance_doc={'insurance_cover' in r['documents']}",
                      "ACCESSORIES_NOT_CALLED_OUT": f"accessory_invoice={'accessory_invoice' in r['documents']}",
                      "NO_LINE_ITEMS": f"ndc={r['ndc']}",
                      "UNREAD_PAGES": f"{r['unread_pages']} {r['unread_reasons']}"}.get(gap, "")
            print(f"GAP {gap} {r['journey']} {r['dealer']} | {detail}")
    for name, data in (("deliveries.csv", rows), ("unread_pages.csv", pages)):
        if data:
            with open(OUT / name, "w", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=list(data[0].keys()))
                writer.writeheader()
                writer.writerows(data)
    _copy_pages([p for p in pages if "DIMENSION" in p["reason"]], "undersize")
    _copy_pages([p for p in pages if p["reason"] == "NOT_UNDERSTOOD"], "not-understood")
    return 0


def _copy_pages(pages: list[dict], kind: str) -> None:
    """Unread pages copied as small JPEGs to look at (at most 80 of a kind)."""
    if not pages:
        return
    try:
        from audit_core.uc03_p2_storage import get_p2_document_storage

        storage = get_p2_document_storage()
    except Exception as exc:  # noqa: BLE001
        print(f"CHECK pages not copied: {type(exc).__name__}")
        return
    import pypdfium2 as pdfium
    from PIL import Image

    target = OUT / kind
    target.mkdir(exist_ok=True)
    for p in pages[:80]:
        try:
            data = storage.get_object(p["page_object_key"])
            if data[:4] == b"%PDF":
                page = pdfium.PdfDocument(data)[0]
                width, height = page.get_size()
                image = page.render(scale=1.5).to_pil()
                p_size = f"{width:.0f}x{height:.0f}pt"
            else:
                image = Image.open(io.BytesIO(data))
                p_size = f"{image.width}x{image.height}px"
            image.thumbnail((900, 900))
            image.convert("RGB").save(target / f"{p['journey']}-{p['page_number']}-{p_size}.jpg", quality=70)
        except Exception as exc:  # noqa: BLE001
            print(f"CHECK page {p['journey']} {p['page_number']} not copied: {type(exc).__name__}")


if __name__ == "__main__":
    sys.exit(main())
