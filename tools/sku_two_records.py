"""SKU where two records of the vehicle agree (product owner 2026-12-23: "check why SKU made
such wrong values and fix for which you have more than 1 proof").

Found that day on Mahindra Orissa: deliveries billed, insured and in the DMS as one model stood as
another -- the one their booking docket was read as -- because a vehicle invoice replaces a SKU
only when its price is the SKU's master price, while the booking form's SKU needs no price to
stay (ADI-BM-261114-008: docket "XUV 700 / AX7L Diesel AT AWD", invoice and DMS "XEV 9e THREE CL
B79 R19 C11").

PREVIEW (the default; reads only, every transaction READ ONLY): for every booking of the Project
with no SKU or an automatic one no paper confirms by its price, a DMS row and a vehicle invoice,
what the resolver reads on each record, and the bookings where the vehicle invoice's words and the
DMS row's words name the same one SKU that is not the one on the booking. Runs on the code as it is
checked out, so it shows the list before the rule is in the ladder and the same list after.

APPLY=1 (after the rule is deployed): asks the worker for a DMS_SKU_DISCOVERY dry run of exactly
those bookings, prints it, then the '-commit' run (the worker refuses a commit without a dry run).
Journey references, SKU codes and the documents' vehicle words only."""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Any
from uuid import UUID

from sqlalchemy import create_engine, text

from audit_core import uc03_model_resolution as mr
from audit_core.db import set_tenant_context

TENANT = os.environ.get("SKU_TENANT", "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572")  # Mahindra Orissa, the live Project
LABEL = "sku-two-records-2026-12-23"

_CANDIDATES_SQL = """
    SELECT j.journey_id, j.journey_reference
    FROM auditcore.journeys j
    LEFT JOIN auditcore.journey_products jp ON jp.tenant_id = j.tenant_id AND jp.journey_id = j.journey_id
    WHERE j.tenant_id = :t
      AND (jp.product_sku_id IS NULL
           OR jp.match_basis IN ('AUTO_DMS_MATCHED', 'AUTO_PRICE_MISMATCH', 'AUTO_UNCONFIRMED', 'AUTO_LEGACY'))
      AND COALESCE(jp.selection_status, 'TENTATIVE') <> 'CONFIRMED'
      AND EXISTS (
        SELECT 1 FROM auditcore.p2_dms_dump_rows r
        JOIN auditcore.p2_dms_dumps d ON d.tenant_id = r.tenant_id AND d.dump_id = r.dump_id
        WHERE r.tenant_id = j.tenant_id AND r.journey_id = j.journey_id AND d.status = 'ACTIVE'
          AND r.outcome IN ('MATCHED', 'NOT_IN_TOOL')
          AND (NULLIF(btrim(r.model), '') IS NOT NULL OR NULLIF(btrim(r.variant), '') IS NOT NULL))
      AND EXISTS (
        SELECT 1 FROM auditcore.evidence e
        WHERE e.tenant_id = j.tenant_id AND e.journey_id = j.journey_id AND e.association_status = 'ACTIVE'
          AND e.document_type_key = ANY(CAST(:types AS text[])))
    ORDER BY j.journey_reference
"""


def _words(reading: dict[str, Any] | None) -> str | None:
    return " / ".join(str(v) for v in ((reading or {}).get("model"), (reading or {}).get("variant")) if v) or None


def _two_records(ev: dict[str, Any], inv: dict[str, Any]) -> dict[str, Any] | None:
    """The ladder's own rule once it has one (``_delivered_sku``); until then, the same test here."""
    rule = getattr(mr, "_delivered_sku", None)
    if rule is not None:
        return rule(ev, inv)
    fallback = inv.get("fallback")
    if fallback is None:
        return None
    sku_id = str(fallback["result"].row["product_sku_id"])
    agreeing = [reading for reading, res in ev.get("dms") or []
                if reading.get("nameAgrees") is not False and res.identified
                and str(res.row["product_sku_id"]) == sku_id]
    if not agreeing:
        return None
    return {**fallback, "dms": min(agreeing, key=lambda reading: reading.get("dumpKind") != "DELIVERY")}


def _read_one(connection, journey_id: UUID) -> dict[str, Any]:
    state = mr._pin_state(connection, tenant_id=TENANT, journey_id=journey_id)
    if mr.is_human_decision(state):
        return {"group": "PERSON_SET"}
    ev = mr._evaluate(connection, tenant_id=TENANT, journey_id=journey_id, state=state)
    if ev.get("skipped"):
        return {"group": f"NOT_READ:{ev.get('reason')}"}
    inv = mr._invoice_analysis(ev, state)
    plan = mr._decide(ev, state, recheck_legacy=False)
    out: dict[str, Any] = {"was": state.get("sku_code"), "wasBasis": state.get("match_basis"), "ladder": plan["action"],
                           "bookingForm": _words(ev.get("booking"))}
    target = inv.get("target")
    if target is not None:
        # The invoice's words and price name a SKU: the ladder sets it whenever it runs. The job
        # that re-reads a booking does so where a DMS row names it too.
        new = target["result"].row
        naming = getattr(mr, "_dms_row_naming", None)
        dms_row = naming(ev, new["product_sku_id"]) if naming is not None else None
        differs = str(new["product_sku_id"]) != str(state.get("product_sku_id"))
        out.update(group="ALREADY_THE_INVOICES" if not differs else "INVOICE_PRICE_AND_DMS" if dms_row is not None
                   else "INVOICE_WORDS_AND_PRICE", sku=new["sku_code"], model=new.get("model_name"),
                   invoice=_words(target["reading"]), dms=_words(dms_row))
        return out
    found = _two_records(ev, inv)
    if found is None:
        named = sorted({res.row["sku_code"] for _i, res in inv.get("named") or []})
        dms = sorted({res.row["sku_code"] for _d, res in ev.get("dms") or [] if res.identified})
        out.update(group="INVOICE_NAMES_NO_ONE_SKU" if not named else "INVOICES_DISAGREE" if inv.get("disagree")
                   else "DMS_NAMES_NO_ONE_SKU" if not dms else "DMS_NAMES_ANOTHER_SKU",
                   invoiceSku=named, dmsSku=dms,
                   invoice=[_words(i) for i, _r in ev.get("invoices") or []],
                   dms=[_words(d) for d, _r in ev.get("dms") or []])
        return out
    new, invoice, dms_row = found["result"].row, found["reading"], found["dms"]
    same = str(new["product_sku_id"]) == str(state.get("product_sku_id"))
    out.update(group="ALREADY_THE_TWO_RECORDS" if same else "TWO_RECORDS", sku=new["sku_code"],
               model=new.get("model_name"), priceCheck=found["check"],
               invoice=_words(invoice), invoiceExShowroom=str(invoice.get("exShowroom")),
               masterExShowroom=str(new.get("master_ex_showroom")),
               dms=_words(dms_row), dump=dms_row.get("dumpKind"), match=dms_row.get("matchBasis"))
    return out


def preview(engine) -> list[str]:
    with engine.connect() as connection:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(connection, TENANT)
        journeys = connection.execute(text(_CANDIDATES_SQL), {
            "t": TENANT, "types": list(mr._VEHICLE_INVOICE_TYPES)}).all()
    print(f"PREVIEW bookings read: {len(journeys)} (no SKU or an automatic one no paper confirms by price, "
          "with a DMS row and a vehicle invoice)", flush=True)
    groups: dict[str, int] = {}
    change: list[str] = []
    for journey_id, reference in journeys:
        try:
            with engine.connect() as connection:
                connection.execute(text("SET TRANSACTION READ ONLY"))
                set_tenant_context(connection, TENANT)
                item = _read_one(connection, journey_id)
        except Exception as error:  # noqa: BLE001 -- one booking never stops the rest
            item = {"group": "ERROR", "error": f"{type(error).__name__}: {str(error)[:200]}"}
        groups[item["group"]] = groups.get(item["group"], 0) + 1
        if item["group"] in ("TWO_RECORDS", "INVOICE_PRICE_AND_DMS"):
            change.append(reference)
        if item["group"] not in ("PERSON_SET", "ALREADY_THE_INVOICES"):
            print(f"ITEM {reference} " + json.dumps(item, default=str, sort_keys=True), flush=True)
    print("PREVIEW groups: " + json.dumps(dict(sorted(groups.items()))), flush=True)
    print(f"PREVIEW would change: {len(change)} " + json.dumps(change), flush=True)
    return change


def _ask(engine, tag: str, references: list[str]) -> str:
    with engine.begin() as connection:
        return str(connection.execute(text(
            "INSERT INTO auditcore.p2_worker_jobs (job_kind, tag, reports, requested_by) "
            "VALUES ('DMS_SKU_DISCOVERY', CAST(:tag AS varchar), :reports, 'sku-two-records') RETURNING job_id"),
            {"tag": tag, "reports": references}).scalar_one())


def _wait(engine, job_id: str, minutes: int = 40) -> tuple[str, dict[str, Any]]:
    deadline = time.monotonic() + minutes * 60
    while True:
        with engine.begin() as connection:
            status, detail = connection.execute(text(
                "SELECT status, COALESCE(detail::text, '') FROM auditcore.p2_worker_jobs "
                "WHERE job_id = CAST(:j AS uuid)"), {"j": job_id}).one()
        if status in ("DONE", "FAILED") or time.monotonic() > deadline:
            try:
                return status, json.loads(detail or "{}")
            except ValueError:
                return status, {"detail": detail[:300]}
        time.sleep(15)


def _show(name: str, status: str, report: dict[str, Any]) -> None:
    counts = {k: v for k, v in report.items() if k != "items"}
    print(f"JOB {name}: {status} " + json.dumps(counts, default=str, sort_keys=True), flush=True)
    for item in report.get("items") or []:
        print(f"JOB {name} ITEM " + json.dumps(item, default=str, sort_keys=True), flush=True)


def main() -> int:
    apply = os.environ.get("APPLY", "").strip().lower() in ("1", "true", "yes")
    engine = create_engine(os.environ["DATABASE_URL"])
    change = preview(engine)
    if not apply or not change:
        return 0
    if getattr(mr, "_delivered_sku", None) is None:
        print("APPLY refused: the rule is not in this code yet.")
        return 1
    run_id = os.environ.get("GITHUB_RUN_ID", "x")
    status, report = _wait(engine, _ask(engine, f"{TENANT}:{LABEL}-{run_id}", change))
    _show("dry run", status, report)
    if status != "DONE":
        return 1
    would = int(report.get("wouldSet") or 0) + int(report.get("wouldCorrect") or 0)
    if would != len(change):
        # The worker's code and this checkout must read the same list before anything is written.
        print(f"APPLY stopped: the worker's dry run names {would} bookings, the preview {len(change)}.")
        return 1
    status, report = _wait(engine, _ask(engine, f"{TENANT}:{LABEL}-{run_id}-commit", change))
    _show("commit", status, report)
    preview(engine)  # what stands now
    return 0 if status == "DONE" else 1


if __name__ == "__main__":
    sys.exit(main())
