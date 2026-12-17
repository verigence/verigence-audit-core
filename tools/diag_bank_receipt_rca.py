"""Read-only root-cause check for one bank credit the reconciliation missed (2026-12-17).

The credit is found by the SHA-256 of its UTR (no name, amount or UTR is written in this
public repository or its log). For every stored copy of it the check prints the statement it
sits on (status, outlet, period, upload and reconcile times), the receipt it is tied to now,
and how that receipt meets the matching rules against it: name, reference, date, amount,
outlet. It then re-runs the pure matcher (bank_reconciliation.reconcile) on the live rows,
in memory, for each statement on its own and for the statements active now, and prints the
verdict for that receipt. Nothing is written: the transaction is READ ONLY.

The log carries ids cut to 8 characters, dates, statuses and yes/no only.
"""
from __future__ import annotations

import hashlib
import os
import sys
from datetime import timedelta

from sqlalchemy import create_engine, text

from audit_core import bank_reconciliation as br
from audit_core.bank_statement_parsers import references_in
from audit_core.db import set_tenant_context
from audit_core.uc03_p2_bank_statements import _check_dates, _credits, _receipts

TARGET = "7503158b34fd48eb25e2c612bfb5925ed3c15c4548690f7c5cc49b4c761ddc94"


def h(value: object) -> str:
    return hashlib.sha256(str(value or "").encode()).hexdigest()


def s(value: object) -> str:
    return str(value)[:8] if value else "-"


def main(url: str, tenant: str) -> int:
    engine = create_engine(url, connect_args={"options": "-c statement_timeout=120000"})
    with engine.connect() as cx:
        cx.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(cx, tenant)
        rows = cx.execute(text("""
            SELECT x.*, s.dealer_id, s.outlet_id AS s_outlet, s.status AS s_status, s.account_number,
                   s.period_from, s.period_to, s.uploaded_at_utc, s.reconciled_at_utc, s.file_format,
                   s.credit_count, s.reading_check
            FROM auditcore.p2_bank_statement_txns x
            JOIN auditcore.p2_bank_statements s ON s.tenant_id = x.tenant_id AND s.statement_id = x.statement_id
            WHERE x.tenant_id = :t AND x.direction = 'CR' AND x.txn_date BETWEEN '2026-10-10' AND '2026-10-18'
        """), {"t": tenant}).mappings().all()
        hits = [r for r in rows if any(h(ref) == TARGET for ref in references_in(r["narration"]))]
        print(f"stored copies of the credit: {len(hits)}")
        if not hits:
            return 1
        narration = hits[0]["narration"]
        amount = hits[0]["amount"]
        dealer = str(hits[0]["dealer_id"])
        acct = h(hits[0]["account_number"])
        for r in hits:
            print(f"  statement {s(r['statement_id'])} row {r['row_no']}: status={r['s_status']} outlet={s(r['s_outlet'])} "
                  f"period={r['period_from']}..{r['period_to']} credits={r['credit_count']} fmt={r['file_format']} "
                  f"check={r['reading_check']} uploaded={r['uploaded_at_utc']:%Y-%m-%d %H:%M}Z "
                  f"reconciled={r['reconciled_at_utc'] and r['reconciled_at_utc'].strftime('%Y-%m-%d %H:%M')}Z | "
                  f"row outcome={r['outcome']} basis={r['match_basis']} kind={r['credit_kind']} "
                  f"receipts={len(r['receipt_keys'] or [])} journey={s(r['journey_id'])} "
                  f"named_journey={s(r['named_journey_id'])} duplicate_of={s(r['duplicate_of'])}")

        print("\nall statements of this dealership:")
        stmts = [dict(r) for r in cx.execute(text("""
            SELECT s.*, tx.txn_from, tx.txn_to FROM auditcore.p2_bank_statements s
            LEFT JOIN LATERAL (SELECT min(x.txn_date) AS txn_from, max(x.txn_date) AS txn_to
                               FROM auditcore.p2_bank_statement_txns x
                               WHERE x.tenant_id = s.tenant_id AND x.statement_id = s.statement_id) tx ON true
            WHERE s.tenant_id = :t AND s.dealer_id = CAST(:d AS uuid) ORDER BY s.uploaded_at_utc
        """), {"t": tenant, "d": dealer}).mappings()]
        for st in stmts:
            print(f"  {s(st['statement_id'])} {st['status']:10s} sameAccount={h(st['account_number']) == acct} "
                  f"outlet={s(st['outlet_id'])} period={st['period_from']}..{st['period_to']} "
                  f"txns={st['txn_from']}..{st['txn_to']} credits={st['credit_count']} fmt={st['file_format']} "
                  f"uploaded={st['uploaded_at_utc']:%Y-%m-%d %H:%M}Z")

        print("\nreconcile jobs for this dealership since 2026-11-30:")
        for j in cx.execute(text("""
            SELECT job_kind, tag, status, requested_at_utc, started_at_utc, finished_at_utc, attempts, left(detail, 160) AS detail
            FROM auditcore.p2_worker_jobs
            WHERE job_kind IN ('BANK_RECONCILE', 'BANK_REMATCH') AND requested_at_utc >= '2026-11-30'
              AND (:d = ANY(reports) OR tag LIKE :tp) ORDER BY requested_at_utc
        """), {"d": dealer, "tp": f"{tenant}:bank-rematch%"}).mappings():
            label = j["tag"].split(":", 1)[-1]
            print(f"  {j['job_kind']} {label[:20]:20s} {j['status']:8s} req={j['requested_at_utc']:%Y-%m-%d %H:%M} "
                  f"start={j['started_at_utc'] and j['started_at_utc'].strftime('%H:%M')} "
                  f"end={j['finished_at_utc'] and j['finished_at_utc'].strftime('%H:%M')} attempts={j['attempts']} "
                  f"detail={(j['detail'] or '')[:160]!r}")

        # The receipt(s): tied to the credit now, or of its amount and naming no one else, near its date.
        keys = {k for r in hits for k in (r["receipt_keys"] or [])}
        journeys = {str(r["journey_id"]) for r in hits if r["journey_id"]} | {
            str(r["named_journey_id"]) for r in hits if r["named_journey_id"]}
        credit_day = hits[0]["txn_date"]
        print(f"\nreceipts tied now: {len(keys)}; journeys tied/named: {[s(j) for j in journeys]}")
        pays = cx.execute(text("""
            SELECT p.*, j.outlet_id AS j_outlet, j.created_at_utc AS j_created, c.legal_name, c.display_name,
                   e.association_status, e.linked_at_utc AS e_created
            FROM auditcore.payments p
            JOIN auditcore.journeys j ON j.tenant_id = p.tenant_id AND j.journey_id = p.journey_id
            LEFT JOIN auditcore.customers c ON c.tenant_id = j.tenant_id AND c.customer_id = j.customer_id
            LEFT JOIN auditcore.evidence e ON e.tenant_id = p.tenant_id AND e.journey_id = p.journey_id
                 AND e.di_document_id = p.source_di_document_id
            WHERE p.tenant_id = :t AND (CAST(p.payment_id AS text) = ANY(:k) OR CAST(p.journey_id AS text) = ANY(:j))
            ORDER BY p.journey_id, p.receipt_date
        """), {"t": tenant, "k": list(keys), "j": list(journeys)}).mappings().all()
        credit = br.Credit(key="c", statement_id="x", outlet_id=None, bank=None, txn_date=credit_day, amount=amount,
                           narration=narration, reference=hits[0]["reference"], cheque_number=hits[0]["cheque_number"])
        for p in pays:
            rdate = p["receipt_date"] or p["payment_reference_date"]
            names = {"receipt_name": p["receipt_customer_name"], "legal_name": p["legal_name"],
                     "display_name": p["display_name"]}
            receipt = br.Receipt(key="r", journey_id="j", outlet_id=None, amount=p["amount"] or 0, receipt_date=rdate,
                                 mode=p["payment_mode_code"], reference=p["payment_reference"], bank=p["receipt_bank_name"])
            print(f"  payment {s(p['payment_id'])} journey {s(p['journey_id'])} tiedNow={str(p['payment_id']) in keys} "
                  f"sameAmount={p['amount'] == amount} amountMinusCredit={(p['amount'] or 0) - amount} receiptDate-creditDate={(rdate - credit_day).days if rdate else None}d "
                  f"receipt_date_set={p['receipt_date'] is not None} mode={p['payment_mode_code']} "
                  f"method={p['payment_method_code']} status_source={p['status_source']} "
                  f"evidence={p['association_status']}")
            print(f"      name hits: " + ", ".join(f"{k}={'empty' if not v else br.name_hit([v], narration)}"
                                                for k, v in names.items())
                  + f" | has_reference={bool(p['payment_reference'])} reference_hits={br.reference_hit(receipt, credit)}"
                  + f" reference_tokens={len(br.reference_tokens(p['payment_reference']))}"
                  + f" bank_printed={bool(p['receipt_bank_name'])}")
            print(f"      journey outlet={s(p['j_outlet'])} journey created={p['j_created']:%Y-%m-%d %H:%M}Z "
                  f"payment created={p['created_at_utc']:%Y-%m-%d %H:%M}Z "
                  f"payment updated={p['updated_at_utc'] and p['updated_at_utc'].strftime('%Y-%m-%d %H:%M')}Z "
                  f"evidence created={p['e_created'] and p['e_created'].strftime('%Y-%m-%d %H:%M')}Z")
            m = cx.execute(text("""
                SELECT outcome, match_basis, credits, is_current, reconciled_at_utc FROM auditcore.p2_bank_receipt_matches
                WHERE tenant_id = :t AND payment_id = :p
            """), {"t": tenant, "p": p["payment_id"]}).mappings().all()
            for x in m:
                print(f"      match record: outcome={x['outcome']} basis={x['match_basis']} current={x['is_current']} "
                      f"credits={[s(c) + c[c.find(':'):] if ':' in c else s(c) for c in (x['credits'] or [])]} "
                      f"at={x['reconciled_at_utc']:%Y-%m-%d %H:%M}Z")
            for v in cx.execute(text("""
                SELECT verification_result, correlation_id, occurred_at_utc AS created_at_utc FROM auditcore.payment_verification_events
                WHERE tenant_id = :t AND payment_id = :p ORDER BY occurred_at_utc
            """), {"t": tenant, "p": p["payment_id"]}).mappings():
                corr = str(v["correlation_id"] or "")
                print(f"      verification: {v['verification_result']} at {v['created_at_utc']:%Y-%m-%d %H:%M}Z "
                      f"by={corr.split(':')[0]} statement={s(corr.split(':')[1]) if corr.count(':') >= 1 else '-'}")

        # The named Journey's documents: is a receipt on file, read, and turned into a payment?
        print("\nnamed journey's documents:")
        for jid in journeys:
            print(f"  journey {s(jid)} exists=" + str(bool(cx.execute(text("SELECT 1 FROM auditcore.journeys WHERE tenant_id = :t "
                  "AND CAST(journey_id AS text) = :j"), {"t": tenant, "j": jid}).first())))
            j = cx.execute(text("SELECT outlet_id, created_at_utc FROM auditcore.journeys "
                                "WHERE tenant_id = :t AND CAST(journey_id AS text) = :j"), {"t": tenant, "j": jid}).mappings().first()
            if j:
                print(f"  journey {s(jid)} outlet={s(j['outlet_id'])} sameOutletAsStatement={str(j['outlet_id']) == str(hits[0]['s_outlet'])} "
                      f"created={j['created_at_utc']:%Y-%m-%d %H:%M}Z")
            docs = cx.execute(text("""
                SELECT e.di_document_id, e.document_type_key, e.association_status, e.linked_at_utc
                FROM auditcore.evidence e WHERE e.tenant_id = :t AND CAST(e.journey_id AS text) = :j
                ORDER BY e.linked_at_utc
            """), {"t": tenant, "j": jid}).mappings().all()
            for d in docs:
                n_pay = cx.execute(text("SELECT count(*) FROM auditcore.payments WHERE tenant_id = :t "
                                        "AND source_di_document_id = :d"), {"t": tenant, "d": d["di_document_id"]}).scalar()
                print(f"    doc {s(d['di_document_id'])} type={d['document_type_key']} {d['association_status']} "
                      f"linked={d['linked_at_utc'] and d['linked_at_utc'].strftime('%Y-%m-%d %H:%M')}Z paymentsFromIt={n_pay}")
                if "receipt" not in str(d["document_type_key"] or ""):
                    continue
                fields = {r["field_key"]: r["value"] for r in cx.execute(text("""
                    SELECT field_key, effective_value #>> '{}' AS value FROM auditcore.journey_document_extracted_fields
                    WHERE tenant_id = :t AND CAST(journey_id AS text) = :j AND di_document_id = :d
                """), {"t": tenant, "j": jid, "d": d["di_document_id"]}).mappings()}
                amt = None
                for k in ("amount_paid", "receipt_amount", "amount"):
                    if fields.get(k):
                        try:
                            amt = round(float(str(fields[k]).replace(",", "")), 2)
                        except ValueError:
                            pass
                        break
                rd = fields.get("receipt_date") or fields.get("payment_reference_date")
                print(f"      fields read={len(fields)} amountEqualsCredit={amt == float(amount) if amt is not None else 'no amount'} "
                      f"receipt_date={rd} customerNameHits={br.name_hit([fields.get('customer_name') or ''], narration)} "
                      f"hasReference={bool(fields.get('payment_reference_no'))} mode={fields.get('payment_mode')}")

        # A receipt of this amount near this date filed on any Journey of the dealership.
        print("\nreceipts of the credit's amount dated within 10 days, any Journey of the dealership:")
        named_pays: list[str] = []
        for p in cx.execute(text("""
            SELECT p.payment_id, p.journey_id, p.receipt_date, p.status_source, p.receipt_customer_name, c.legal_name,
                   c.display_name, e.association_status, p.payment_reference
            FROM auditcore.payments p
            JOIN auditcore.journeys j ON j.tenant_id = p.tenant_id AND j.journey_id = p.journey_id
            LEFT JOIN auditcore.customers c ON c.tenant_id = j.tenant_id AND c.customer_id = j.customer_id
            LEFT JOIN auditcore.evidence e ON e.tenant_id = p.tenant_id AND e.journey_id = p.journey_id
                 AND e.di_document_id = p.source_di_document_id
            WHERE p.tenant_id = :t AND j.dealer_id = CAST(:d AS uuid) AND p.amount = :a
              AND COALESCE(p.receipt_date, p.payment_reference_date) BETWEEN :f AND :l
        """), {"t": tenant, "d": dealer, "a": amount, "f": credit_day - timedelta(days=10),
               "l": credit_day + timedelta(days=10)}).mappings():
            hit = br.name_hit([p["receipt_customer_name"] or "", p["legal_name"] or "", p["display_name"] or ""], narration)
            print(f"  payment {s(p['payment_id'])} journey {s(p['journey_id'])} date={p['receipt_date']} "
                  f"src={p['status_source']} evidence={p['association_status']} nameHits={hit} "
                  f"hasReference={bool(p['payment_reference'])}")
            if hit:
                named_pays.append(str(p["payment_id"]))
        for pid in named_pays:
            q = cx.execute(text("""
                SELECT p.*, j.outlet_id AS j_outlet, j.created_at_utc AS j_created, e.linked_at_utc AS e_linked
                FROM auditcore.payments p
                JOIN auditcore.journeys j ON j.tenant_id = p.tenant_id AND j.journey_id = p.journey_id
                LEFT JOIN auditcore.evidence e ON e.tenant_id = p.tenant_id AND e.journey_id = p.journey_id
                     AND e.di_document_id = p.source_di_document_id
                WHERE p.tenant_id = :t AND CAST(p.payment_id AS text) = :p
            """), {"t": tenant, "p": pid}).mappings().first()
            receipt = br.Receipt(key="r", journey_id="j", outlet_id=None, amount=q["amount"], receipt_date=q["receipt_date"],
                                 mode=q["payment_mode_code"], reference=q["payment_reference"], bank=q["receipt_bank_name"])
            print(f"  named receipt {s(pid)}: journey created={q['j_created']:%Y-%m-%d %H:%M}Z "
                  f"payment created={q['created_at_utc']:%Y-%m-%d %H:%M}Z "
                  f"updated={q['updated_at_utc'] and q['updated_at_utc'].strftime('%Y-%m-%d %H:%M')}Z "
                  f"evidence linked={q['e_linked'] and q['e_linked'].strftime('%Y-%m-%d %H:%M')}Z "
                  f"journey outlet={s(q['j_outlet'])} sameOutletAsStatement={str(q['j_outlet']) == str(hits[0]['s_outlet'])} "
                  f"referenceHits={br.reference_hit(receipt, credit)} mode={q['payment_mode_code']}")
            for x in cx.execute(text("SELECT outcome, match_basis, is_current, reconciled_at_utc FROM "
                                     "auditcore.p2_bank_receipt_matches WHERE tenant_id = :t AND CAST(payment_id AS text) = :p"),
                                {"t": tenant, "p": pid}).mappings():
                print(f"      match record: {x['outcome']} basis={x['match_basis']} current={x['is_current']} "
                      f"at={x['reconciled_at_utc']:%Y-%m-%d %H:%M}Z")

        # The matcher, in memory, on live rows: each statement alone, then the ACTIVE ones together.
        print("\ndry-run of the matcher (nothing written):")
        target_keys = {str(p["payment_id"]) for p in pays if p["amount"] == amount} | set(named_pays)

        def run(label: str, chosen: list[dict]) -> None:
            if not chosen:
                print(f"  {label}: no statements")
                return
            windows = [br.Window(statement_id=str(st["statement_id"]),
                                 outlet_id=str(st["outlet_id"]) if st["outlet_id"] else None,
                                 period_from=_check_dates(st)[0], period_to=_check_dates(st)[1]) for st in chosen]
            first = min(w.period_from for w in windows)
            last = max(w.period_to for w in windows)
            credits, _ = _credits(cx, tenant, chosen)
            receipts = _receipts(cx, tenant, dealer, first, last)
            mine = [r for r in receipts if r.key in target_keys]
            results, _ = br.reconcile(receipts, credits, windows)
            same = sum(1 for c in credits if c.amount == amount and c.txn_date
                       and abs((c.txn_date - credit_day).days) <= br.WINDOW_DAYS and c.kind != br.K_INTERNAL)
            print(f"  {label}: receipts loaded={len(receipts)} target receipt loaded={len(mine)} "
                  f"credits of this amount within 5 days={same}")
            for res in results:
                if res.receipt.key in target_keys:
                    print(f"      -> {s(res.receipt.key)}: {res.outcome} basis={res.basis} "
                          f"candidates={len(res.candidates)} credits={[s(c) for c in res.credit_keys]}")
            if mine and not any(res.receipt.key in target_keys for res in results):
                print("      -> target receipt NOT IN SCOPE of these statements (date or outlet window)")

        for st in stmts:
            if h(st["account_number"]) == acct and st["period_from"] <= credit_day + timedelta(days=5) \
                    and st["period_to"] >= credit_day - timedelta(days=5):
                run(f"statement {s(st['statement_id'])} ({st['status']}) alone", [st])
        run("all ACTIVE statements now", [st for st in stmts if st["status"] == "ACTIVE"])
        run("all statements as if none superseded", stmts)
    return 0


if __name__ == "__main__":
    target = os.environ.get("DIAG_DATABASE_URL", "")
    tenant = os.environ.get("DIAG_TENANT", "")
    if not target or not tenant:
        sys.exit("DIAG_DATABASE_URL and DIAG_TENANT are required")
    for prefix in ("postgresql://", "postgres://"):
        if target.startswith(prefix):
            target = "postgresql+psycopg://" + target[len(prefix):]
    sys.exit(main(target, tenant))
