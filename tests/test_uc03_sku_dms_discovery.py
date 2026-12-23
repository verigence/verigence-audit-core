"""DMS dump for model discovery (product owner 2026-11-29): the SKU of a booking no document
names, from the DMS booking / delivery dump row matched to it (the ladder's step 5).

Live, 29 Nov 2026: 616 of Mahindra Orissa's 2,838 bookings carried no SKU; a matched DMS row
named exactly one SKU for 177 of them. A row matched on the mobile or the name alone can be
another booking of the same customer (a BE 6 row sat on a MAXX HD booking), so such a match
is not enough; and the DMS's own variant codes are not the price list's ("SPT" for SPORTEQ,
"_CG" for CNG), so its words are taken only at the price the booking form quotes.
"""
from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import test_uc03_model_resolution as base
from sqlalchemy import text
from test_uc03_model_resolution import _seed_price_list, _vehicle
from test_uc03_sku_ladder import _booking_form, _correct_field

import audit_core.uc03_model_resolution as mr
from audit_core.uc03_dms_sku_discovery import JOB, _parse, queue_for_dump
from audit_core.uc03_sku_words import WordResult

journey = base.journey

_LIST = [
    {"model": "THAR", "variant": "LX", "components": {"EX_SHOWROOM": "1400000"}},
    {"model": "THAR", "variant": "AX", "components": {"EX_SHOWROOM": "1300000"}},
    {"model": "BOLERO", "variant": "B6", "components": {"EX_SHOWROOM": "900000"}},
]


# ── the rule on its own ───────────────────────────────────────────────────────
_FORM = [{"exShowroom": Decimal(1400001)}]  # the booking form quotes the LX's price (within Rs 2)


def _named(sku: str, *, kind: str = "BOOKING", name: bool | None = True, master: int = 1400000):
    row = {"product_sku_id": sku, "sku_code": sku, "master_ex_showroom": Decimal(master)}
    return {"dumpKind": kind, "nameAgrees": name}, WordResult(status="IDENTIFIED", row=row, candidates=[row],
                                                               detail={})


def test_words_naming_one_sku_at_the_booking_forms_price_set_it():
    target = mr._dms_target([_named("LX")], _FORM)
    assert target["result"].row["sku_code"] == "LX" and target["check"] == "MATCH"
    assert "booking form's ex-showroom" in target["why"]


def test_words_that_name_no_single_sku_set_nothing():
    reading = {"dumpKind": "BOOKING", "nameAgrees": True}
    assert mr._dms_target([(reading, WordResult(status="AMBIGUOUS", row=None, candidates=[], detail={}))], _FORM) is None
    assert mr._dms_target([], _FORM) is None


def test_the_dms_words_alone_set_nothing():
    """Live 29 Nov 2026: "BE 6 / SPT TWO B59 R19 NCH" (a SPORTEQ) word-matched the plain BE 6
    Two, at another price than the booking form's."""
    assert mr._dms_target([_named("LX")], []) is None  # no price on the form
    assert mr._dms_target([_named("LX")], [{"exShowroom": Decimal(1300000)}]) is None  # another price


def test_a_row_naming_another_customer_is_not_read():
    assert mr._dms_target([_named("LX", name=False)], _FORM) is None


def test_the_delivery_row_is_the_one_recorded_when_both_name_the_sku():
    target = mr._dms_target([_named("LX"), _named("LX", kind="DELIVERY")], _FORM)
    assert target["reading"]["dumpKind"] == "DELIVERY"


def test_a_row_at_another_price_does_not_block_the_one_that_agrees():
    target = mr._dms_target([_named("LX"), _named("AX", kind="DELIVERY", master=1300000)], _FORM)
    assert target["result"].row["sku_code"] == "LX"


def test_two_skus_at_the_forms_price_set_nothing():
    assert mr._dms_target([_named("LX"), _named("LX2", kind="DELIVERY")], _FORM) is None


def test_the_job_tag_names_the_project_and_whether_it_writes():
    assert _parse("tenant-1:dms-sku-2026-11-29") == ("tenant-1", False)
    assert _parse("tenant-1:dump-abc-commit") == ("tenant-1", True)


# ── on a Journey ──────────────────────────────────────────────────────────────
def _dms_row(c, *, kind="BOOKING", model="THAR", variant="LX", basis="BOOKING_NUMBER", name=True, day="CURRENT_DATE - 2",
             outcome="MATCHED"):
    dealer = c.execute(text("SELECT dealer_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
                       {"t": c.tenant_id, "j": c.journey_id}).scalar_one()
    dump = uuid4()
    c.execute(text(f"""INSERT INTO auditcore.p2_dms_dumps (tenant_id, dump_id, dump_kind, dealer_id, business_date,
                period_month, file_name, file_format, row_count, uploaded_by)
                VALUES (:t, :id, :k, :d, {day}, date_trunc('month', CURRENT_DATE), 'dms.xlsx', 'DMS', 1, 'u')"""),
              {"t": c.tenant_id, "id": dump, "k": kind, "d": dealer})
    c.execute(text("""INSERT INTO auditcore.p2_dms_dump_rows (tenant_id, dump_id, row_no, dump_kind, dealer_id, model,
                variant, journey_id, match_basis, name_agrees, outcome)
                VALUES (:t, :id, 1, :k, :d, :m, :v, :j, :b, :n, :o)"""),
              {"t": c.tenant_id, "id": dump, "k": kind, "d": dealer, "m": model, "v": variant, "j": c.journey_id,
               "b": basis, "n": name, "o": outcome})
    return dump


def _sync(c):
    return mr.sync_model_resolution(c, tenant_id=c.tenant_id, journey_id=c.journey_id, correlation_id="")


def _no_sku(c) -> bool:
    vehicle = _vehicle(c)
    return vehicle is None or vehicle["product_sku_id"] is None


def _open_finding(c) -> bool:
    return c.execute(
        text("SELECT 1 FROM auditcore.audit_findings WHERE tenant_id=:t AND journey_id=:j "
             "AND finding_type_code='MODEL_NOT_IDENTIFIED' AND finding_status='OPEN'"),
        {"t": c.tenant_id, "j": c.journey_id}).first() is not None


def test_the_dms_row_sets_the_sku_the_booking_form_could_not_name(journey):
    c = journey
    lx, _ax, _b6 = _seed_price_list(c, _LIST)
    # "ZX9" is no word of the price list: the form names the model, not a SKU
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "ZX9", "ex_showroom_price": "1400000"})
    _sync(c)
    assert _no_sku(c) and _open_finding(c)

    _dms_row(c)
    assert mr.dms_discovery_decision(c, tenant_id=c.tenant_id, journey_id=c.journey_id)["sku"]
    result = _sync(c)
    v = _vehicle(c)
    assert result["source"] == "DMS" and result["basis"] == "AUTO_DMS_MATCHED", result
    assert v["product_sku_id"] == lx and v["match_basis"] == "AUTO_DMS_MATCHED"
    assert v["selection_status"] == "TENTATIVE" and v["selection_method"] == "MODEL_RESOLUTION_DMS_V1"
    evidence = v["match_evidence"]
    assert evidence["source"] == "DMS" and evidence["documentType"] == "dms_booking_dump"
    assert evidence["priceCheck"] == "MATCH" and evidence["documentExShowroom"] == "1400000"
    assert evidence["dms"]["matchBasis"] == "BOOKING_NUMBER" and evidence["bookingFormRead"] == "THAR / ZX9"
    assert not _open_finding(c)
    assert mr.BASIS_LABELS["AUTO_DMS_MATCHED"] == "Set from the dealership's DMS dump; the booking form's price agrees"


def test_the_dms_sets_nothing_when_no_booking_form_gives_a_price(journey):
    c = journey
    _seed_price_list(c, _LIST)
    _dms_row(c, variant="AX", basis="CHASSIS", kind="DELIVERY")
    result = _sync(c)
    assert result.get("skipped") and result.get("reason") == "no_vehicle_model_read", result
    assert _no_sku(c)


def test_any_match_is_taken_only_at_the_booking_forms_price(journey):
    c = journey
    lx, _ax, _b6 = _seed_price_list(c, _LIST)
    doc = _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "ZX9", "ex_showroom_price": "1250000"})
    _dms_row(c, basis="BOOKING_NUMBER")
    _sync(c)
    assert _no_sku(c) and _open_finding(c)

    _correct_field(c, doc, "ex_showroom_price", "1400000")
    result = _sync(c)
    assert result.get("source") == "DMS" and _vehicle(c)["product_sku_id"] == lx
    assert _vehicle(c)["match_evidence"]["priceCheck"] == "MATCH"


def test_a_sure_key_with_another_customers_name_sets_nothing(journey):
    c = journey
    _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "ZX9", "ex_showroom_price": "1400000"})
    _dms_row(c, name=False)
    _sync(c)
    assert _no_sku(c)
    assert _open_finding(c)


def test_a_superseded_dump_is_not_read(journey):
    c = journey
    _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "ZX9", "ex_showroom_price": "1400000"})
    dump = _dms_row(c)
    c.execute(text("UPDATE auditcore.p2_dms_dumps SET status='SUPERSEDED' WHERE tenant_id=:t AND dump_id=:d"),
              {"t": c.tenant_id, "d": dump})
    _sync(c)
    assert _no_sku(c)


def test_the_dms_sku_stays_when_the_booking_form_reads_another_model(journey):
    """The model box is the misread one (XEV 9S forms read as "XUV 700"): the DMS's SKU is not
    cleared as "another model than the booking form names", and nothing is asked again."""
    c = journey
    lx, _ax, _b6 = _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "BOLERO", "vehicle_variant": "ZX9", "ex_showroom_price": "1400000"})
    _dms_row(c)
    assert _sync(c).get("source") == "DMS"
    again = _sync(c)
    v = _vehicle(c)
    assert v["product_sku_id"] == lx and v["match_basis"] == "AUTO_DMS_MATCHED", again
    assert not _open_finding(c)


def test_a_newer_dump_naming_another_sku_at_the_forms_price_moves_the_dms_sku(journey):
    c = journey
    lx, ax, _b6 = _seed_price_list(c, _LIST)
    doc = _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "ZX9", "ex_showroom_price": "1400000"})
    _dms_row(c, day="CURRENT_DATE - 3")
    _sync(c)
    assert _vehicle(c)["product_sku_id"] == lx
    # The booking is changed to the AX: the form's price corrected, a newer dump naming it.
    _correct_field(c, doc, "ex_showroom_price", "1300000")
    _dms_row(c, variant="AX", day="CURRENT_DATE - 1")
    result = _sync(c)
    assert result.get("changed") and _vehicle(c)["product_sku_id"] == ax, result


def test_a_booking_form_that_names_a_sku_replaces_the_dms_sku(journey):
    c = journey
    lx, ax, _b6 = _seed_price_list(c, _LIST)
    doc = _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "ZX9", "ex_showroom_price": "1400000"})
    _dms_row(c)
    _sync(c)
    assert _vehicle(c)["product_sku_id"] == lx
    _correct_field(c, doc, "vehicle_variant", "AX")  # the form corrected: the AX, at the AX's price
    _correct_field(c, doc, "ex_showroom_price", "1300000")
    result = _sync(c)
    v = _vehicle(c)
    assert v["product_sku_id"] == ax and v["match_basis"] == "AUTO_MATCHED", result


# ── revalidation by the system ────────────────────────────────────────────────
def test_the_dms_at_the_forms_price_replaces_a_sku_the_forms_words_named_at_another_price(journey):
    """Live: "Maxx H.D 1.7 LX" at Rs 10,11,500 was pinned as the Rs 9,86,499 "1.7 LX"; the DMS
    names the "1.7L LX", whose price is the form's."""
    c = journey
    lx, ax, _b6 = _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "AX", "ex_showroom_price": "1400000"})
    _sync(c)
    assert _vehicle(c)["product_sku_id"] == ax and _vehicle(c)["match_basis"] == "AUTO_PRICE_MISMATCH"

    _dms_row(c)  # THAR / LX, master 14,00,000 = the form's price
    decision = mr.dms_discovery_decision(c, tenant_id=c.tenant_id, journey_id=c.journey_id)
    assert decision["was"] and decision["wasBasis"] == "AUTO_PRICE_MISMATCH"
    result = _sync(c)
    v = _vehicle(c)
    assert result.get("changed") and v["product_sku_id"] == lx and v["match_basis"] == "AUTO_DMS_MATCHED", result
    assert v["match_evidence"]["replaced"]["basis"] == "AUTO_PRICE_MISMATCH"
    open_price_tasks = c.execute(
        text("SELECT count(*) FROM auditcore.p2_tasks WHERE tenant_id=:t AND journey_id=:j "
             "AND task_type='SKU_PRICE_MISMATCH' AND task_status IN ('READY','IN_PROGRESS','RETURNED')"),
        {"t": c.tenant_id, "j": c.journey_id}).scalar_one()
    assert open_price_tasks == 0

    again = _sync(c)  # settled: the same SKU, nothing changes and nothing is asked
    assert not again.get("changed") and _vehicle(c)["product_sku_id"] == lx
    assert mr.dms_discovery_decision(c, tenant_id=c.tenant_id, journey_id=c.journey_id) is None


def test_a_sku_the_forms_words_and_price_agree_on_is_not_revalidated_away(journey):
    c = journey
    _lx, ax, _b6 = _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "AX", "ex_showroom_price": "1300000"})
    _sync(c)
    _dms_row(c)  # the DMS says LX
    _sync(c)
    v = _vehicle(c)
    assert v["product_sku_id"] == ax and v["match_basis"] == "AUTO_MATCHED"
    assert mr.dms_discovery_decision(c, tenant_id=c.tenant_id, journey_id=c.journey_id) is None


def test_a_sku_the_documents_do_not_name_is_confirmed_by_the_dms_at_the_forms_price(journey):
    c = journey
    lx, _ax, _b6 = _seed_price_list(c, _LIST)
    # "ZX9" is no word of the price list: the form names the model, not a SKU
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "ZX9", "ex_showroom_price": "1400000"})
    mr._pin_sku(c, tenant_id=c.tenant_id, journey_id=c.journey_id, product_sku_id=lx,
                method="MODEL_RESOLUTION_WORDS_V2", basis="AUTO_UNCONFIRMED", evidence={})
    _dms_row(c)
    result = _sync(c)
    v = _vehicle(c)
    assert v["product_sku_id"] == lx and v["match_basis"] == "AUTO_DMS_MATCHED", result
    assert not result.get("changed")


def test_a_sku_a_person_set_is_never_touched_by_the_dms(journey):
    c = journey
    _lx, ax, _b6 = _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "ZX9", "ex_showroom_price": "1400000"})
    mr._pin_human(c, tenant_id=c.tenant_id, journey_id=c.journey_id, product_sku_id=ax,
                  method="MODEL_RESOLUTION_PC_PICK_V1", basis="PC_CONFIRMED", evidence={})
    _dms_row(c)
    _sync(c)
    v = _vehicle(c)
    assert v["product_sku_id"] == ax and v["match_basis"] == "PC_CONFIRMED"
    assert mr.dms_discovery_decision(c, tenant_id=c.tenant_id, journey_id=c.journey_id) is None


def test_a_dumps_match_queues_its_bookings_without_a_sku_once(journey):
    c = journey
    _seed_price_list(c, _LIST)
    dump = _dms_row(c)
    assert queue_for_dump(c, tenant_id=c.tenant_id, dump_id=dump, journey_ids=[str(c.journey_id)]) is True
    job = c.execute(text("SELECT job_kind, tag, reports, status FROM auditcore.p2_worker_jobs WHERE tag = :tag"),
                    {"tag": f"{c.tenant_id}:dump-{dump}-commit"}).mappings().one()
    assert job["job_kind"] == JOB and job["reports"] == [str(c.journey_id)] and job["status"] == "PENDING"
    assert queue_for_dump(c, tenant_id=c.tenant_id, dump_id=dump, journey_ids=[str(c.journey_id)]) is False
    assert queue_for_dump(c, tenant_id=c.tenant_id, dump_id=uuid4(), journey_ids=[]) is False


def test_a_dms_code_fitting_two_skus_is_settled_by_the_booking_forms_price(journey):
    """Live: the DMS's "XUV 7XO / AX7L DSL AT" fits the 6- and the 7-seater; the booking form's
    Rs 24,95,998 is the 7-seater's price."""
    c = journey
    _lx, ax, _b6 = _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "ZX9", "ex_showroom_price": "1300000"})
    _dms_row(c, variant=None)  # "THAR": fits the LX and the AX
    result = _sync(c)
    v = _vehicle(c)
    assert result.get("source") == "DMS" and v["product_sku_id"] == ax, result
    assert v["match_evidence"]["pricePicked"] == {"from": "AMBIGUOUS", "among": 2}


def test_a_dms_code_fitting_two_skus_at_a_price_neither_has_sets_nothing(journey):
    c = journey
    _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "ZX9", "ex_showroom_price": "1350000"})
    _dms_row(c, variant=None)
    _sync(c)
    assert _no_sku(c) and _open_finding(c)


# ── no booking date: the earliest money receipt prices the deal (2026-11-29) ──
def _receipt(c, day: str, amount: int = 21000):
    row = c.execute(text("SELECT customer_id, (SELECT booking_id FROM auditcore.bookings b WHERE b.tenant_id=j.tenant_id "
                         "AND b.journey_id=j.journey_id) AS booking_id FROM auditcore.journeys j "
                         "WHERE j.tenant_id=:t AND j.journey_id=:j"), {"t": c.tenant_id, "j": c.journey_id}).mappings().one()
    document = uuid4()
    c.execute(text("""INSERT INTO auditcore.evidence (tenant_id, journey_id, customer_id, di_subject_id, di_document_id,
            document_type_key, evidence_purpose, process_area, association_status)
            VALUES (:t, :j, :c, :s, :d, 'dealer_receipt', 'JOURNEY_DOCUMENT', 'BOOKING', 'ACTIVE')"""),
              {"t": c.tenant_id, "j": c.journey_id, "c": row["customer_id"], "s": uuid4(), "d": document})
    c.execute(text(f"""INSERT INTO auditcore.payments (tenant_id, journey_id, amount, booking_id, payment_stage,
            status_source, source_di_document_id, receipt_number, receipt_date, payment_mode_code)
            VALUES (:t, :j, :a, :b, 'BOOKING', 'EVIDENCE', :d, :n, {day}, 'CASH')"""),
              {"t": c.tenant_id, "j": c.journey_id, "a": amount, "b": row["booking_id"], "d": document,
               "n": f"R-{uuid4().hex[:6]}"})


def test_with_no_booking_date_the_earliest_money_receipt_prices_the_deal(journey):
    from audit_core.uc03_sku_candidates import journey_pricing_date

    c = journey
    lx, _ax, _b6 = _seed_price_list(c, _LIST)
    c.execute(text("UPDATE auditcore.bookings SET booking_date=NULL WHERE tenant_id=:t AND journey_id=:j"),
              {"t": c.tenant_id, "j": c.journey_id})
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "LX", "ex_showroom_price": "1400000"})
    assert journey_pricing_date(c, tenant_id=c.tenant_id, journey_id=c.journey_id) is None
    _sync(c)
    assert _no_sku(c)  # no date, no price list

    _receipt(c, "CURRENT_DATE - 6")
    _receipt(c, "CURRENT_DATE - 9")  # the earliest of several
    today = c.execute(text("SELECT CURRENT_DATE")).scalar_one()
    priced_on = journey_pricing_date(c, tenant_id=c.tenant_id, journey_id=c.journey_id)
    assert (today - priced_on).days == 9
    _sync(c)
    assert _vehicle(c)["product_sku_id"] == lx and _vehicle(c)["match_basis"] == "AUTO_MATCHED"


def test_a_booking_date_on_file_is_never_replaced_by_a_receipts(journey):
    from audit_core.uc03_sku_candidates import journey_pricing_date

    c = journey
    _receipt(c, "CURRENT_DATE - 30")
    today = c.execute(text("SELECT CURRENT_DATE")).scalar_one()
    assert (today - journey_pricing_date(c, tenant_id=c.tenant_id, journey_id=c.journey_id)).days == 10


def test_the_job_a_dumps_match_queues_runs_with_no_dry_run_and_a_persons_still_needs_one(journey) -> None:
    """Product owner 30 Nov 2026, asked whether the dump's job needs a dry run each day: "not
    every time". The job the dump's own match queues is not refused; the same job started by
    hand, and another kind of job under the dump's label, still need their dry run."""
    from audit_core import uc03_p2_worker as worker

    c = journey
    c.execute(text("SELECT set_config('app.platform_super_admin','true',true)"))
    queued = {"job_id": uuid4(), "job_kind": JOB, "tag": f"{c.tenant_id}:dump-{uuid4()}-commit"}
    assert worker.dry_run_missing(c, queued) is None
    by_hand = {**queued, "tag": f"{c.tenant_id}:dms-sku-by-hand-commit"}
    assert "no dry run" in (worker.dry_run_missing(c, by_hand) or "")
    other = {**queued, "job_kind": "RULES_RERUN"}
    assert "no dry run" in (worker.dry_run_missing(c, other) or "")


def test_a_booking_the_dms_already_settled_is_not_queued_or_read_again(journey) -> None:
    """Product owner 30 Nov 2026: "the rows which has been fixed, need not to fixed again". A
    later dump's match does not queue a booking whose SKU the DMS set, and the job run over the
    whole Project does not read it."""
    from audit_core.uc03_dms_sku_discovery import _CANDIDATES_SQL

    c = journey
    lx, _ax, _b6 = _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "ZX9", "ex_showroom_price": "1400000"})
    _dms_row(c, day="CURRENT_DATE - 3")
    _sync(c)
    fixed = _vehicle(c)
    assert fixed["product_sku_id"] == lx and fixed["match_basis"] == "AUTO_DMS_MATCHED"

    later = _dms_row(c, day="CURRENT_DATE - 1")
    assert queue_for_dump(c, tenant_id=c.tenant_id, dump_id=later, journey_ids=[str(c.journey_id)]) is False
    assert c.execute(text(_CANDIDATES_SQL), {"t": c.tenant_id, "all": True, "only": []}).all() == []


# ── step 6: the SKU a vehicle invoice and the DMS both name (product owner 2026-12-23) ───────
def _invoice_named(sku: str, *, check: str = "DIFFERS"):
    row = {"product_sku_id": sku, "sku_code": sku, "master_ex_showroom": Decimal(1400000)}
    result = WordResult(status="IDENTIFIED", row=row, candidates=[row], detail={})
    return {"fallback": {"reading": {"source": "INVOICE"}, "result": result, "check": check}}


def test_an_invoice_and_a_dms_row_naming_the_same_sku_are_two_records_of_it():
    """Product owner 2026-12-23: "fix for which you have more than 1 proof"."""
    found = mr._delivered_sku({"dms": [_named("LX"), _named("LX", kind="DELIVERY")]}, _invoice_named("LX"))
    assert found["result"].row["sku_code"] == "LX" and found["check"] == "DIFFERS"
    assert found["dms"]["dumpKind"] == "DELIVERY"  # the vehicle delivered is the row recorded


def test_one_record_alone_is_not_two():
    ambiguous = ({"dumpKind": "DELIVERY", "nameAgrees": True},
                 WordResult(status="AMBIGUOUS", row=None, candidates=[], detail={}))
    assert mr._delivered_sku({"dms": [_named("LX")]}, {"fallback": None}) is None           # no invoice names a SKU
    assert mr._delivered_sku({"dms": []}, _invoice_named("LX")) is None                     # no DMS row
    assert mr._delivered_sku({"dms": [_named("AX")]}, _invoice_named("LX")) is None         # the DMS names another
    assert mr._delivered_sku({"dms": [ambiguous]}, _invoice_named("LX")) is None            # the DMS names no one SKU
    assert mr._delivered_sku({"dms": [_named("LX", name=False)]}, _invoice_named("LX")) is None  # another customer's row


def _invoice(c, variant: str, ex_showroom: int) -> None:
    from test_uc03_model_resolution import _set_invoice_field, _set_invoice_price

    _set_invoice_field(c, "model_name_raw", "THAR")
    _set_invoice_field(c, "variant_raw", variant)
    _set_invoice_field(c, "invoice_number", f"INV-{variant}")
    _set_invoice_price(c, ex_showroom)


def _open_price_tasks(c) -> int:
    return c.execute(
        text("SELECT count(*) FROM auditcore.p2_tasks WHERE tenant_id=:t AND journey_id=:j "
             "AND task_type='SKU_PRICE_MISMATCH' AND task_status IN ('READY','IN_PROGRESS','RETURNED')"),
        {"t": c.tenant_id, "j": c.journey_id}).scalar_one()


def test_the_sku_an_invoice_and_the_dms_both_name_replaces_what_the_booking_form_named(journey):
    """Live 23 Dec 2026, ADI-BM-261114-008: the docket read "XUV 700 / AX7L Diesel AT AWD", the
    invoice, the insurance and the DMS an XEV 9E (a Cineluxe, at a price no master row carries).
    The docket's SKU stayed: the invoice's price was not its SKU's master price."""
    c = journey
    lx, ax, _b6 = _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "AX", "ex_showroom_price": "1350000"})
    _sync(c)
    assert _vehicle(c)["product_sku_id"] == ax and _vehicle(c)["match_basis"] == "AUTO_PRICE_MISMATCH"

    _invoice(c, "LX", 1360000)  # the invoice names the LX, at a price that is not the LX's 14,00,000
    _sync(c)
    assert _vehicle(c)["product_sku_id"] == ax  # one record: the booking form's SKU stays, as before
    assert mr.dms_discovery_decision(c, tenant_id=c.tenant_id, journey_id=c.journey_id) is None

    _dms_row(c, kind="DELIVERY", basis="CHASSIS")  # THAR / LX: the second record
    decision = mr.dms_discovery_decision(c, tenant_id=c.tenant_id, journey_id=c.journey_id)
    assert decision["sku"] and decision["wasBasis"] == "AUTO_PRICE_MISMATCH" and decision["dump"] == "DELIVERY"
    assert decision["invoice"] == "THAR / LX" and decision["bookingForm"] == "THAR / AX"
    result = _sync(c)
    v = _vehicle(c)
    assert result.get("changed") and result["source"] == "INVOICE" and result["skuCode"] == decision["sku"], result
    assert v["product_sku_id"] == lx and v["match_basis"] == "AUTO_PRICE_MISMATCH"
    assert v["selection_status"] == "TENTATIVE" and v["selection_method"] == "MODEL_RESOLUTION_INVOICE_V2"
    evidence = v["match_evidence"]
    assert evidence["source"] == "INVOICE" and evidence["priceCheck"] == "DIFFERS"
    assert evidence["dms"]["dumpKind"] == "DELIVERY" and evidence["dmsRead"] == "THAR / LX"
    assert evidence["replaced"]["basis"] == "AUTO_PRICE_MISMATCH"
    # The invoice's "master X vs invoice Y" question stays open; the booking form's is closed.
    assert _open_price_tasks(c) == 1

    again = _sync(c)  # settled: it is not given back to the booking form's words
    assert not again.get("changed") and _vehicle(c)["product_sku_id"] == lx
    assert _vehicle(c)["match_basis"] == "AUTO_PRICE_MISMATCH"
    assert mr.dms_discovery_decision(c, tenant_id=c.tenant_id, journey_id=c.journey_id) is None


def test_an_invoice_and_a_dms_row_naming_different_skus_change_nothing(journey):
    c = journey
    _lx, ax, _b6 = _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "AX", "ex_showroom_price": "1350000"})
    _sync(c)
    _invoice(c, "LX", 1360000)
    _dms_row(c, kind="DELIVERY", model="BOLERO", variant="B6", basis="CHASSIS")
    _sync(c)
    assert _vehicle(c)["product_sku_id"] == ax and _vehicle(c)["match_basis"] == "AUTO_PRICE_MISMATCH"
    assert mr.dms_discovery_decision(c, tenant_id=c.tenant_id, journey_id=c.journey_id) is None


def test_a_sku_the_forms_words_and_price_agree_on_is_not_replaced_by_the_two_records(journey):
    """Product owner 2026-11-29: what is running right must not be impacted."""
    c = journey
    _lx, ax, _b6 = _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "AX", "ex_showroom_price": "1300000"})
    _sync(c)
    assert _vehicle(c)["match_basis"] == "AUTO_MATCHED"
    _invoice(c, "LX", 1360000)
    _dms_row(c, kind="DELIVERY", basis="CHASSIS")
    _sync(c)
    v = _vehicle(c)
    assert v["product_sku_id"] == ax and v["match_basis"] == "AUTO_MATCHED"


def test_a_sku_a_person_set_is_not_replaced_by_the_two_records(journey):
    c = journey
    _lx, ax, _b6 = _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "ZX9", "ex_showroom_price": "1350000"})
    mr._pin_human(c, tenant_id=c.tenant_id, journey_id=c.journey_id, product_sku_id=ax,
                  method="MODEL_RESOLUTION_PC_PICK_V1", basis="PC_CONFIRMED", evidence={})
    _invoice(c, "LX", 1360000)
    _dms_row(c, kind="DELIVERY", basis="CHASSIS")
    _sync(c)
    v = _vehicle(c)
    assert v["product_sku_id"] == ax and v["match_basis"] == "PC_CONFIRMED"


def test_with_no_sku_the_two_records_set_it_over_the_booking_forms_words(journey):
    c = journey
    lx, _ax, _b6 = _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "AX", "ex_showroom_price": "1350000"})
    _invoice(c, "LX", 1360000)
    _dms_row(c, kind="DELIVERY", basis="CHASSIS")
    result = _sync(c)
    v = _vehicle(c)
    assert v["product_sku_id"] == lx and v["match_basis"] == "AUTO_PRICE_MISMATCH", result
    assert not result.get("changed")  # nothing stood before it


def test_the_job_also_reads_a_sku_the_invoices_price_confirms_and_the_dms_names(journey):
    """SHI-SW-261116-004, 23 Dec 2026: once "XUV 9S" reads as the XEV 9S the invoice's words and
    price name the SKU the DMS delivery row names; the job that re-reads a booking sets it."""
    c = journey
    lx, ax, _b6 = _seed_price_list(c, _LIST)
    _booking_form(c, {"vehicle_model": "THAR", "vehicle_variant": "ZX9", "ex_showroom_price": "1350000"})
    mr._pin_sku(c, tenant_id=c.tenant_id, journey_id=c.journey_id, product_sku_id=ax,
                method="MODEL_RESOLUTION_WORDS_V2", basis="AUTO_UNCONFIRMED", evidence={})
    _invoice(c, "LX", 1400000)  # the LX at its master price
    assert mr.dms_discovery_decision(c, tenant_id=c.tenant_id, journey_id=c.journey_id) is None  # no DMS row yet
    _dms_row(c, kind="DELIVERY", basis="CHASSIS")
    decision = mr.dms_discovery_decision(c, tenant_id=c.tenant_id, journey_id=c.journey_id)
    assert decision["priceCheck"] == "MATCH" and decision["wasBasis"] == "AUTO_UNCONFIRMED"
    result = _sync(c)
    v = _vehicle(c)
    assert result["source"] == "INVOICE" and result["skuCode"] == decision["sku"], result
    assert v["product_sku_id"] == lx and v["match_basis"] == "AUTO_INVOICE_MATCHED"
    assert mr.dms_discovery_decision(c, tenant_id=c.tenant_id, journey_id=c.journey_id) is None


def test_xuv_9s_and_xuv_9e_on_a_customers_paper_are_the_xev(journey):
    """Migration 0278: Mahindra sells no "XUV 9S" or "XUV 9E"."""
    rows = dict(journey.execute(text(
        "SELECT alias_text, canonical_model_name FROM auditcore.oem_model_aliases "
        "WHERE oem_code='MAHINDRA' AND applies_to='DOCUMENTS' AND alias_text LIKE 'XUV%9_'")).all())
    assert rows == {"XUV 9S": "XEV9S", "XUV9S": "XEV9S", "XUV 9E": "XEV 9E", "XUV9E": "XEV 9E"}
