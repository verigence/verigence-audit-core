"""Read-only: why four Aditya Motors - Cuttack journeys (opened 4 Dec 2026) show
"No booking date yet" on the Bookings list (product owner 2026-12-18).

The list shows journey_stage_states.booking_confirm_date (the receipt date at which
receipts reach the minimum booking amount) or its fallbacks. This prints, per journey,
every input to that and to the booking form date. READ ONLY transaction. The log is
public: short ids, document types, dates, statuses and yes/no only -- no names, amounts,
numbers or text read from documents.
"""
from __future__ import annotations

import os
import sys
from decimal import Decimal

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context

NAMES = ["BIJAY DAS", "RASHMI RANJAN JENA", "RANJITA JENA", "NIASA MANTRI"]


def sid(v) -> str:
    return str(v)[:8] if v else "-"


def main(url: str, tenant: str) -> int:
    engine = create_engine(url, connect_args={"options": "-c statement_timeout=120000"})
    with engine.connect() as cx:
        cx.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(cx, tenant)
        minimum = cx.execute(text("""SELECT MAX(booking_minimum_amount) FROM auditcore.p2_journey_runtime
                                      WHERE tenant_id=:t AND booking_minimum_amount > 0"""), {"t": tenant}).scalar()
        print(f"tenant minimum booking amount set: {'yes' if minimum else 'no'}")
        journeys = cx.execute(text("""
            SELECT j.journey_id, upper(auditcore.shown_name(c.legal_name, c.display_name)) AS nm,
                   o.outlet_name, CAST(j.created_at_utc AS date) AS created
            FROM auditcore.journeys j
            JOIN auditcore.customers c ON c.tenant_id=j.tenant_id AND c.customer_id=j.customer_id
            LEFT JOIN auditcore.dealer_outlets o ON o.tenant_id=j.tenant_id AND o.outlet_id=j.outlet_id
            WHERE j.tenant_id=:t AND upper(auditcore.shown_name(c.legal_name, c.display_name)) = ANY(:names)
            ORDER BY nm, j.created_at_utc
        """), {"t": tenant, "names": NAMES}).mappings().all()
        for jr in journeys:
            j = jr["journey_id"]
            p = {"t": tenant, "j": j}
            print("=" * 78)
            print(f"journey {sid(j)}  customer #{NAMES.index(jr['nm']) + 1}  outlet={jr['outlet_name']}  created={jr['created']}")
            st = cx.execute(text("""SELECT stage_code, business_status, booking_confirm_date, booking_confirmed_at_utc,
                                           intimation_date, capture_completed_at_utc
                                    FROM auditcore.journey_stage_states WHERE tenant_id=:t AND journey_id=:j
                                    ORDER BY stage_code"""), p).mappings().all()
            for s in st:
                print(f"  stage {s['stage_code']}: status={s['business_status']} confirm_date={s['booking_confirm_date']} "
                      f"confirmed_at={s['booking_confirmed_at_utc']} intimation(form)={s['intimation_date']} submitted={s['capture_completed_at_utc']}")
            bk = cx.execute(text("SELECT booking_date FROM auditcore.bookings WHERE tenant_id=:t AND journey_id=:j"), p).scalar()
            print(f"  bookings.booking_date={bk}")
            rt = cx.execute(text("""SELECT current_stage, booking_completion_state, booking_minimum_amount, booking_receipt_total,
                                           manual_verification_pending_count
                                    FROM auditcore.p2_journey_runtime WHERE tenant_id=:t AND journey_id=:j"""), p).mappings().first()
            if rt:
                mn, tot = rt["booking_minimum_amount"], rt["booking_receipt_total"]
                reached = None if not mn else (Decimal(str(tot or 0)) >= Decimal(str(mn)))
                print(f"  runtime: stage={rt['current_stage']} booking={rt['booking_completion_state']} "
                      f"receipt_total>0={'yes' if tot else 'no'} reaches_minimum={reached} manual_pending={rt['manual_verification_pending_count']}")
            else:
                print("  runtime: none")
            ev = cx.execute(text("""SELECT e.di_document_id, e.document_type_key, e.association_status, e.created_at_utc
                                    FROM auditcore.evidence e WHERE e.tenant_id=:t AND e.journey_id=:j
                                    ORDER BY e.created_at_utc"""), p).mappings().all()
            for e in ev:
                print(f"  doc {sid(e['di_document_id'])} type={e['document_type_key']} assoc={e['association_status']} at={e['created_at_utc']:%Y-%m-%d %H:%M}")
            fields = cx.execute(text("""SELECT f.di_document_id, f.field_key, f.effective_value #>> '{}' AS v
                                        FROM auditcore.journey_document_extracted_fields f
                                        WHERE f.tenant_id=:t AND f.journey_id=:j
                                          AND (f.field_key LIKE '%date%' OR f.field_key IN ('amount_paid','amount','receipt_amount'))
                                        ORDER BY f.di_document_id, f.field_key"""), p).mappings().all()
            for f in fields:
                v = f["v"]
                if "date" in f["field_key"]:
                    shown = v
                else:
                    try:
                        shown = "present, >=minimum" if minimum and Decimal(str(v).replace(',', '')) >= Decimal(str(minimum)) else "present, <minimum"
                    except Exception:
                        shown = "present (unparsed)" if v else "empty"
                print(f"    field {sid(f['di_document_id'])} {f['field_key']} = {shown}")
            pays = cx.execute(text("""SELECT py.payment_id, py.receipt_date, py.amount, py.status_source, py.source_di_document_id,
                                             EXISTS (SELECT 1 FROM auditcore.evidence e WHERE e.tenant_id=py.tenant_id
                                                     AND e.journey_id=py.journey_id AND e.di_document_id=py.source_di_document_id
                                                     AND e.association_status='ACTIVE') AS doc_active
                                      FROM auditcore.payments py WHERE py.tenant_id=:t AND py.journey_id=:j
                                      ORDER BY py.receipt_date NULLS LAST"""), p).mappings().all()
            print(f"  payments rows: {len(pays)}")
            for y in pays:
                amt = y["amount"]
                flag = "null" if amt is None else (">=minimum" if minimum and amt >= minimum else "<minimum")
                print(f"    payment {sid(y['payment_id'])} receipt_date={y['receipt_date']} amount={flag} source={y['status_source']} "
                      f"doc={sid(y['source_di_document_id'])} doc_active={y['doc_active']}")
            q = cx.execute(text("""SELECT queue_status, count(*) n FROM auditcore.p2_document_queue
                                   WHERE tenant_id=:t AND journey_id=:j GROUP BY queue_status"""), p).mappings().all()
            print("  queue: " + ", ".join(f"{r['queue_status']}={r['n']}" for r in q))
            tasks = cx.execute(text("""SELECT task_type, source_code, task_status, assigned_role_code, due_at_utc < now() AS overdue
                                       FROM auditcore.p2_tasks WHERE tenant_id=:t AND journey_id=:j
                                         AND task_status NOT IN ('VERIFIED_COMPLETE','CANCELLED','FAILED','DEAD_LETTER')"""), p).mappings().all()
            for t in tasks:
                print(f"  open task: {t['task_type']} / {t['source_code']} [{t['assigned_role_code']}] {t['task_status']} overdue={t['overdue']}")
            fds = cx.execute(text("""SELECT rule_key, severity, finding_status FROM auditcore.audit_findings
                                     WHERE tenant_id=:t AND journey_id=:j AND finding_status IN ('OPEN','ACKNOWLEDGED')"""), p).mappings().all()
            for f in fds:
                print(f"  open finding: {f['rule_key']} {f['severity']}")

        # The same picture across the live Project's open journeys.
        print("=" * 78)
        rows = cx.execute(text("""
            WITH b AS (
              SELECT j.journey_id, ss.booking_confirm_date, ss.intimation_date,
                     (SELECT count(*) FROM auditcore.evidence e WHERE e.tenant_id=j.tenant_id AND e.journey_id=j.journey_id
                        AND e.association_status='ACTIVE' AND e.document_type_key='booking_form') AS forms,
                     (SELECT count(*) FROM auditcore.evidence e WHERE e.tenant_id=j.tenant_id AND e.journey_id=j.journey_id
                        AND e.association_status='ACTIVE' AND e.document_type_key ILIKE '%receipt%') AS receipts,
                     (SELECT count(*) FROM auditcore.payments py WHERE py.tenant_id=j.tenant_id AND py.journey_id=j.journey_id
                        AND py.amount > 0 AND py.receipt_date IS NOT NULL) AS pays
              FROM auditcore.journeys j
              JOIN auditcore.journey_stage_states ss ON ss.tenant_id=j.tenant_id AND ss.journey_id=j.journey_id AND ss.stage_code='BOOKING'
              WHERE j.tenant_id=:t AND j.created_at_utc >= now() - interval '60 days'
            )
            SELECT (booking_confirm_date IS NOT NULL) has_confirm, (intimation_date IS NOT NULL) has_form_date,
                   (forms > 0) has_form_doc, (receipts > 0) has_receipt_doc, (pays > 0) has_payment, count(*) n
            FROM b GROUP BY 1,2,3,4,5 ORDER BY 1,2,3,4,5
        """), {"t": tenant}).mappings().all()
        print("Journeys of the last 60 days, by what they hold:")
        print("  confirm_date | form_date | form_doc | receipt_doc | payment | count")
        for r in rows:
            print(f"  {r['has_confirm']!s:12} | {r['has_form_date']!s:9} | {r['has_form_doc']!s:8} | {r['has_receipt_doc']!s:11} | {r['has_payment']!s:7} | {r['n']}")
        types = cx.execute(text("""SELECT DISTINCT document_type_key FROM auditcore.evidence WHERE tenant_id=:t
                                   AND document_type_key ILIKE ANY (ARRAY['%receipt%','%booking%'])"""), {"t": tenant}).scalars().all()
        print("receipt/booking document types in use:", ", ".join(sorted(types)))
        cx.rollback()
    return 0


if __name__ == "__main__":
    target = os.environ["DIAG_DATABASE_URL"]
    for prefix in ("postgresql://", "postgres://"):
        if target.startswith(prefix):
            target = "postgresql+psycopg://" + target[len(prefix):]
    sys.exit(main(target, os.environ["DIAG_TENANT"]))
