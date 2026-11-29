"""In-house or external insurance (product owner 2026-10-27): in-house when the
policy carries the dealer's Agent / MISP code or a dealer invoice bills the
premium; otherwise a PC task asks, with the code in the comment, and an in-house
code is remembered for the dealer. The documents decide before the PC's answer
(product owner 2026-11-29)."""
from __future__ import annotations

from uuid import uuid4

import pytest
from p2_support import (
    add_evidence,
    add_extracted_field,
    create_p2_journey,
    database_engine,
)
from sqlalchemy import text

from audit_core import uc03_insurance_source as rule
from audit_core.db import set_tenant_context
from audit_core.uc03_p2_tasks import submit_action


def test_codes_are_read_from_the_comment() -> None:
    assert rule.codes_in("MISP code MIBL/M&M/AAECA5786A/000 per policy") == ["MIBL/M&M/AAECA5786A/000"]
    assert rule.codes_in("Agent code 91063100000001") == ["91063100000001"]
    assert rule.codes_in("done by customer") == []
    assert rule.normalize_code("MIBL/M&M/AAECA5786A/000") == "MIBLMMAAECA5786A000"


@pytest.fixture
def engine():
    engine = database_engine()
    yield engine
    engine.dispose()


def _policy(journey, *, agent_code=None, misp_code=None, agent="Policybazaar Insurance Brokers Private Limited"):
    # The PC is asked only once delivery has started (2026-10-28).
    add_evidence(journey, di_document_id=uuid4(), document_type_key="gate_pass", process_area="DELIVERY")
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(
            text("INSERT INTO auditcore.insurance_records (tenant_id, journey_id, insurer_name, policy_reference, "
                 "agent_intermediary_name, agent_intermediary_code, misp_code, source_kind) "
                 "VALUES (:t, :j, 'National Insurance Company Limited', :p, :a, :ac, :mc, 'EVIDENCE')"),
            {"t": journey.tenant_id, "j": journey.journey_id, "p": uuid4().hex[:12], "a": agent,
             "ac": agent_code, "mc": misp_code})


def _sync(journey):
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        rule.sync_insurance_source_task(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
        return rule.resolve(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)


def _task(journey):
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        return connection.execute(
            text("SELECT task_id, task_status, reference FROM auditcore.p2_tasks WHERE tenant_id=:t AND journey_id=:j "
                 "AND task_type='INSURANCE_SOURCE_CONFIRM'"),
            {"t": journey.tenant_id, "j": journey.journey_id}).mappings().one_or_none()


def _answer(journey, task_id, answer, comment):
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        return submit_action(connection, tenant_id=journey.tenant_id, task_id=task_id, action="COMPLETE_ACTION",
                             actor_id=journey.actor_id, actor_role_code="PC", comment=comment,
                             details={"answer": answer})


def test_no_dealer_code_and_no_premium_asks_the_pc_and_remembers_an_inhouse_code(engine) -> None:
    first = create_p2_journey(engine, prefix="inssrc")
    _policy(first, misp_code="MIBL/M&M/AAECA5786A/000", agent="ADITYA MOTORS")
    decision = _sync(first)
    assert (decision["source"], decision["decidedBy"]) == ("INHOUSE", "UNCONFIRMED")  # premium kept meanwhile
    task = _task(first)
    assert task["task_status"] == "READY" and [a["value"] for a in task["reference"]["answers"]] == ["INHOUSE", "EXTERNAL"]

    with pytest.raises(ValueError, match="Agent code / MISP code"):
        _answer(first, task["task_id"], "INHOUSE", "yes it is ours")
    _answer(first, task["task_id"], "INHOUSE", "MISP code MIBL/M&M/AAECA5786A/000")
    assert _task(first)["task_status"] == "VERIFIED_COMPLETE"
    assert _sync(first)["decidedBy"] == "PC"

    # The code is now the dealer's: without the PC's answer, the documents decide.
    with engine.begin() as connection:
        set_tenant_context(connection, first.tenant_id)
        connection.execute(text("UPDATE auditcore.insurance_records SET insurance_source = NULL "
                                "WHERE tenant_id=:t AND journey_id=:j"), {"t": first.tenant_id, "j": first.journey_id})
    decision = _sync(first)
    assert decision["decidedBy"] == "DOCUMENT" and "MISP code" in decision["basis"]


def test_external_answer_takes_the_premium_out(engine) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey, agent_code="91063100000001")  # Policybazaar
    _sync(journey)
    _answer(journey, _task(journey)["task_id"], "EXTERNAL", "Agent code 91063100000001 Policybazaar")
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"]) == ("SELF", "PC")
    with engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        assert connection.execute(text("SELECT count(*) FROM auditcore.dealer_insurance_codes WHERE tenant_id=:t"),
                                  {"t": journey.tenant_id}).scalar_one() == 0  # an external code is not the dealer's


def test_a_premium_on_the_dealer_invoice_is_inhouse(engine) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey, agent_code="91063100000001")
    invoice = uuid4()
    add_evidence(journey, di_document_id=invoice, document_type_key="customer_invoice_dms", process_area="DELIVERY")
    add_extracted_field(journey, di_document_id=invoice, field_key="line_items", document_type="customer_invoice_dms",
                        value='[{"description_raw": "Insurance", "net_amount": 37476.0, "line_category": "INSURANCE"}]')
    decision = _sync(journey)
    assert decision["decidedBy"] == "DOCUMENT" and "37,476" in decision["basis"]
    assert _task(journey) is None


def test_a_zero_insurance_line_or_no_policy_does_not_decide(engine) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    assert _sync(journey)["decidedBy"] == "DEFAULT" and _task(journey) is None  # no policy yet: nothing to ask
    invoice = uuid4()
    add_evidence(journey, di_document_id=invoice, document_type_key="customer_invoice_dms", process_area="DELIVERY")
    add_extracted_field(journey, di_document_id=invoice, field_key="line_items", document_type="customer_invoice_dms",
                        value='[{"description_raw": "Insurance", "net_amount": 0.0, "line_category": "INSURANCE"}]')
    _policy(journey)
    assert _sync(journey)["decidedBy"] == "UNCONFIRMED" and _task(journey) is not None


def test_review_job_is_a_dry_run_unless_committed(engine) -> None:
    from audit_core.uc03_insurance_source_review import run_insurance_source_review
    from audit_core.uc03_p2_worker import _one_shot_target

    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey)
    run_insurance_source_review(engine, "t-dry", [journey.tenant_id])
    assert _task(journey) is None
    run_insurance_source_review(engine, "t-commit", [journey.tenant_id])
    assert _task(journey) is not None
    target, _args = _one_shot_target("INSURANCE_SOURCE_REVIEW", engine=engine, tag="x", reports=[])
    assert target is run_insurance_source_review


def _invoice(journey, document_type, **fields):
    invoice = uuid4()
    add_evidence(journey, di_document_id=invoice, document_type_key=document_type, process_area="DELIVERY")
    for key, value in fields.items():
        add_extracted_field(journey, di_document_id=invoice, field_key=key, document_type=document_type, value=value)


def test_the_agent_code_and_a_debit_note_premium_also_decide(engine) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey, agent_code="BA0000123456", agent="ADITYA MOTORS")
    _sync(journey)
    _answer(journey, _task(journey)["task_id"], "INHOUSE", "Agent code BA0000123456 on 27-10-2026 call 7873999101")
    with engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        codes = connection.execute(text("SELECT normalized_code FROM auditcore.dealer_insurance_codes WHERE tenant_id=:t"),
                                   {"t": journey.tenant_id}).scalars().all()
        connection.execute(text("UPDATE auditcore.insurance_records SET insurance_source=NULL WHERE tenant_id=:t"),
                           {"t": journey.tenant_id})
    assert codes == ["BA0000123456"]  # only the policy's code, never the date or the phone number
    assert _sync(journey)["decidedBy"] == "DOCUMENT"

    other = create_p2_journey(engine, prefix="inssrc")
    _policy(other)
    _invoice(other, "debit_note", insurance_amount="28228")
    assert _sync(other)["decidedBy"] == "DOCUMENT"


def test_a_proforma_or_generic_invoice_does_not_make_it_inhouse(engine) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey)
    line = '[{"description_raw": "Insurance", "net_amount": 30000, "line_category": "INSURANCE"}]'
    _invoice(journey, "customer_invoice_dms", line_items=line, invoice_nature="PROFORMA INVOICE")
    _invoice(journey, "invoice_generic", line_items=line)
    assert _sync(journey)["decidedBy"] == "UNCONFIRMED"


def test_an_answer_needs_a_code_and_a_valid_choice(engine) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey)
    _sync(journey)
    task_id = _task(journey)["task_id"]
    with pytest.raises(ValueError, match="Agent code / MISP code"):
        _answer(journey, task_id, "EXTERNAL", "customer did it")
    with pytest.raises(ValueError, match="in-house or external"):
        _answer(journey, task_id, "MAYBE", "code 91063100000001")


def test_a_deal_tab_choice_closes_the_task(engine) -> None:
    from audit_core.uc03_p2_deal_actions import set_insurance_source

    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey)
    _sync(journey)
    with engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        set_insurance_source(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id, source="SELF",
                             actor_id=journey.actor_id, reason="customer's own", correlation_id=None, via="DEAL_TAB")
    _sync(journey)
    assert _task(journey)["task_status"] == "VERIFIED_COMPLETE"


@pytest.mark.parametrize(("written", "self_"), [
    ("by the customer", True), ("Self", True), ("OWN", True), ("Done by party", True), ("done by customer", True),
    ("Dealer", False), ("DLR", False), ("OWN / DLR", False), ("MMFSL", False), ("HDFC BANK LTD. BBSR", False),
    ("Nil Dep", False), (None, False),
])
def test_what_the_booking_docket_says(written, self_) -> None:
    assert rule.booking_says_self(written) is self_


def test_a_docket_saying_by_the_customer_shows_self_meanwhile_and_still_asks(engine) -> None:
    """ADI-BM-261026-002 (2026-10-28): the add-ons said 'by the customer' while the
    Deal said Inhouse. The docket's word stands until the PC confirms."""
    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey, agent_code="20000042", agent="PRASANTA KUMAR SWAIN")
    with engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(text("UPDATE auditcore.insurance_records SET insurance_by='by the customer' "
                                "WHERE tenant_id=:t AND journey_id=:j"), {"t": journey.tenant_id, "j": journey.journey_id})
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"]) == ("SELF", "UNCONFIRMED")
    assert "by the customer" in decision["basis"]
    task = _task(journey)
    assert task["task_status"] == "READY"
    # The PC's answer still decides.
    _answer(journey, task["task_id"], "INHOUSE", "Agent code 20000042")
    assert (_sync(journey)["source"], _sync(journey)["decidedBy"]) == ("INHOUSE", "PC")


# ── product owner 2026-11-16: MISP code first; if not, the NDC's insurance amount; else Self ──
UTKAL_MISP = "MIBL/M&M/AAACU2665C/000"


def _dealer_code(journey, code=UTKAL_MISP):
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        dealer_id = connection.execute(text("SELECT dealer_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
                                       {"t": journey.tenant_id, "j": journey.journey_id}).scalar_one()
        connection.execute(text("INSERT INTO auditcore.dealer_insurance_codes (tenant_id, dealer_id, normalized_code, "
                                "code_as_entered, confirmed_by_actor_id) VALUES (:t, :d, :n, :c, 'test')"),
                           {"t": journey.tenant_id, "d": dealer_id, "n": rule.normalize_code(code), "c": code})


def test_the_dealers_misp_code_decides_first_even_misread(engine, monkeypatch) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _dealer_code(journey)
    _policy(journey, misp_code="MIBL/M&M/AAECU2665C/000", agent="MIBL")
    monkeypatch.setattr(rule, "premium_on_dealer_statement", lambda *a, **k: 52305.0)
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"]) == ("INHOUSE", "DOCUMENT")
    assert "MISP code" in decision["basis"] and "1 character" in decision["basis"]


def test_without_the_misp_code_the_ndc_insurance_amount_makes_it_dealership(engine, monkeypatch) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey, misp_code="MIBL/M&M/AAXYZ9999C/000")
    monkeypatch.setattr(rule, "premium_on_dealer_statement", lambda *a, **k: 52305.0)
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"]) == ("INHOUSE", "DOCUMENT")
    assert decision["basis"] == "The NDC charges the insurance premium (Rs 52,305)."


def test_neither_with_the_ndc_read_is_the_customers_own(engine, monkeypatch) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey, misp_code="MIBL/M&M/AAXYZ9999C/000")
    monkeypatch.setattr(rule, "premium_on_dealer_statement", lambda *a, **k: None)
    monkeypatch.setattr(rule, "ndc_without_premium", lambda *a, **k: True)
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"]) == ("SELF", "DOCUMENT")
    assert "NDC charges no insurance premium" in decision["basis"]
    assert _task(journey) is None  # decided by the documents: nothing to ask


def test_neither_before_the_ndc_is_read_still_asks_the_pc(engine, monkeypatch) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey, misp_code="MIBL/M&M/AAXYZ9999C/000")
    monkeypatch.setattr(rule, "premium_on_dealer_statement", lambda *a, **k: None)
    monkeypatch.setattr(rule, "ndc_without_premium", lambda *a, **k: False)
    assert _sync(journey)["decidedBy"] == "UNCONFIRMED" and _task(journey) is not None


def test_what_the_documents_show_is_known_whatever_the_pc_confirmed(engine, monkeypatch) -> None:
    """2026-11-26 (UTK-SR-261030-001): the PC confirmed Self; the NDC charging no
    premium and an outside agent's code on the policy show the same, so the
    dealer discount's grid tier no longer depends on anything."""
    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey, agent_code="PS0000041087", agent="SASWATI DHAR")
    with engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(
            text("UPDATE auditcore.insurance_records SET insurance_source = 'SELF', insurance_source_set_at_utc = now() "
                 "WHERE tenant_id = :t AND journey_id = :j"), {"t": journey.tenant_id, "j": journey.journey_id})

    def verdict():
        with engine.begin() as connection:
            set_tenant_context(connection, journey.tenant_id)
            decided = rule.resolve(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
            shown = rule.document_verdict(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id)
            # the PC's word decides the Deal only while the documents do not (2026-11-29)
            assert (decided["source"], decided["decidedBy"]) == (
                ("SELF", "PC") if shown is None else (shown["source"], "DOCUMENT"))
            return shown

    monkeypatch.setattr(rule, "premium_on_dealer_statement", lambda *a, **k: None)
    monkeypatch.setattr(rule, "ndc_without_premium", lambda *a, **k: False)
    assert verdict() is None  # the NDC is not read yet: still in question
    monkeypatch.setattr(rule, "ndc_without_premium", lambda *a, **k: True)
    shown = verdict()
    assert shown["source"] == "SELF" and "NDC charges no insurance premium" in shown["basis"]
    # The NDC charging the premium shows the opposite of what the PC marked.
    monkeypatch.setattr(rule, "premium_on_dealer_statement", lambda *a, **k: 27505.0)
    assert verdict() == {"source": "INHOUSE", "basis": "The NDC charges the insurance premium (Rs 27,505).",
                         "onPcWord": False}


# The NDC's insurance row saying the customer arranged it (product owner
# 2026-11-17: "own means self and not dealership"); labels as read on live NDCs.
@pytest.mark.parametrize(("label", "own"), [
    ("Insurance amount OWN", True), ("INSURANCE AMOUNT (OWN)", True), ("Insurance SELF", True),
    ("INSURANCE COST (NORMAL) Done By Customer", True), ("Insurance amount by party", True),
    ("Insurance amount Customer", True), ("Insurance amount", False), ("INSURANCE IN HOUSE", False),
    ("INSURANCE COST (NIL DEP) (3+3) 1st-party", False),
    ("Insurance Premium Amount Debited to Customer", False),
    ("Payment Refund to Customer/Other Adjustment", False),
])
def test_what_the_ndc_insurance_row_says(label, own) -> None:
    assert rule.own_insurance_row(label) is own


def _ndc(journey, rows):
    ndc = uuid4()
    add_evidence(journey, di_document_id=ndc, document_type_key="customer_ledger", process_area="DELIVERY")
    add_extracted_field(journey, di_document_id=ndc, field_key="line_items", document_type="customer_ledger",
                        value=rows)


def test_an_ndc_saying_own_is_self_whatever_amount_or_cost_sheet(engine, monkeypatch) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey, misp_code="MIBL/M&M/AAXYZ9999C/000")
    _ndc(journey, '[{"particulars_raw": "Vehicle cost", "debit_amount": 1058500}, '
                  '{"particulars_raw": "Insurance amount OWN", "debit_amount": 50000}]')
    # the amount on that row, or a cost sheet's premium, no longer makes it the dealer's
    monkeypatch.setattr(rule, "premium_on_dealer_statement", lambda *a, **k: 50000.0)
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"]) == ("SELF", "DOCUMENT")
    assert decision["basis"] == 'The NDC\'s insurance row says "Insurance amount OWN": the customer\'s own insurance.'
    assert _task(journey) is None
    with engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        assert rule.document_decision(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id) is None


def test_an_ndc_saying_own_decides_even_without_a_policy(engine) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _ndc(journey, '[{"particulars_raw": "Insurance amount self", "debit_amount": null}]')
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"]) == ("SELF", "DOCUMENT")


def test_the_dealers_code_on_the_policy_outweighs_an_ndc_saying_own(engine) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _dealer_code(journey)
    _policy(journey, misp_code=UTKAL_MISP, agent="MIBL")
    _ndc(journey, '[{"particulars_raw": "Insurance amount OWN", "debit_amount": 50000}]')
    assert (_sync(journey)["source"], _sync(journey)["decidedBy"]) == ("INHOUSE", "DOCUMENT")


def test_an_ndc_copy_naming_the_dealer_does_not_count_as_own(engine, monkeypatch) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _ndc(journey, '[{"particulars_raw": "Insurance amount OWN", "debit_amount": null}]')
    _ndc(journey, '[{"particulars_raw": "INSURANCE IN HOUSE", "debit_amount": 41000}]')
    monkeypatch.setattr(rule, "premium_on_dealer_statement", lambda *a, **k: 41000.0)
    assert _sync(journey)["source"] == "INHOUSE"


def test_with_an_ndc_read_a_dealer_invoice_premium_does_not_decide(engine, monkeypatch) -> None:
    # product owner 2026-11-17: the dealer's code on the policy or the NDC's amount; nothing else
    journey = create_p2_journey(engine, prefix="inssrc")
    invoice = uuid4()
    add_evidence(journey, di_document_id=invoice, document_type_key="customer_invoice_dms", process_area="DELIVERY")
    add_extracted_field(journey, di_document_id=invoice, field_key="line_items", document_type="customer_invoice_dms",
                        value='[{"description_raw": "Insurance", "net_amount": 37476.0, "line_category": "INSURANCE"}]')
    import audit_core.uc03_account_statement as statement

    monkeypatch.setattr(statement, "statement_reading", lambda *a, **k: {"read": True, "unread": []})
    monkeypatch.setattr(rule, "premium_on_dealer_statement", lambda *a, **k: None)
    decision = _sync(journey)  # no policy on file: the NDC alone decides
    assert (decision["source"], decision["decidedBy"]) == ("SELF", "DOCUMENT")
    assert "no policy with the dealer's code" in decision["basis"]


def test_review_reports_pc_answers_the_documents_contradict(engine, monkeypatch) -> None:
    from audit_core.uc03_insurance_source_review import run_insurance_source_review

    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey, agent_code="91063100000001")
    with engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(text("UPDATE auditcore.insurance_records SET insurance_source='INHOUSE' "
                                "WHERE tenant_id=:t AND journey_id=:j"), {"t": journey.tenant_id, "j": journey.journey_id})
    _ndc(journey, '[{"particulars_raw": "Insurance amount OWN", "debit_amount": null}]')
    report = run_insurance_source_review(engine, "t-dry", [journey.tenant_id])
    listed = report["tenants"][journey.tenant_id]["pcAgainstDocuments"]
    assert [(x["pc"], x["documents"]) for x in listed] == [("INHOUSE", "SELF")]


def test_the_dealers_insurance_dump_listing_the_policy_is_inhouse(engine, monkeypatch) -> None:
    # the policy page never uploaded, but the dealer's MISP export lists it (2026-11-17)
    journey = create_p2_journey(engine, prefix="inssrc")
    _ndc(journey, '[{"particulars_raw": "Insurance amount", "debit_amount": null}]')
    with engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        dealer_id = connection.execute(text("SELECT dealer_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
                                       {"t": journey.tenant_id, "j": journey.journey_id}).scalar_one()
        dump_id = uuid4()
        connection.execute(text("INSERT INTO auditcore.p2_insurance_dumps (tenant_id, dump_id, dealer_id, period_month, "
                                "file_name, uploaded_by) VALUES (:t, :id, :d, '2026-10-01', 'oct.xlsx', 'test')"),
                           {"t": journey.tenant_id, "id": dump_id, "d": dealer_id})
        connection.execute(text("INSERT INTO auditcore.p2_insurance_dump_rows (tenant_id, dump_id, row_no, dealer_id, "
                                "policy_number, insurer, misp_code, journey_id, raw) VALUES (:t, :id, 1, :d, 'MIB/1703800', "
                                "'SBI General Insurance Co. Ltd.', :m, :j, '{}'::jsonb)"),
                           {"t": journey.tenant_id, "id": dump_id, "d": dealer_id, "m": UTKAL_MISP, "j": journey.journey_id})
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"]) == ("INHOUSE", "DOCUMENT")
    assert "insurance dump lists policy MIB/1703800" in decision["basis"]
    with engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(text("UPDATE auditcore.p2_insurance_dumps SET status='SUPERSEDED' WHERE tenant_id=:t AND dump_id=:id"),
                           {"t": journey.tenant_id, "id": dump_id})
    assert "insurance dump" not in (_sync(journey)["basis"] or "")  # a superseded dump no longer counts


def test_own_written_where_the_amount_goes_is_self(engine, monkeypatch) -> None:
    # 2026-11-18: "Insurance amount" with "OWN" in the amount column, a cost sheet premium beside it
    journey = create_p2_journey(engine, prefix="inssrc")
    _ndc(journey, '[{"particulars_raw": "Insurance amount", "debit_amount": "OWN"}]')
    monkeypatch.setattr(rule, "premium_on_dealer_statement", lambda *a, **k: 96351.0)
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"]) == ("SELF", "DOCUMENT")
    assert '"Insurance amount: OWN"' in decision["basis"]


# ── product owner 2026-11-29: the documents decide before the PC's answer ──
def _pc_marked(journey, source: str) -> None:
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(
            text("UPDATE auditcore.insurance_records SET insurance_source = :s, insurance_source_set_at_utc = now(), "
                 "insurance_source_set_by_actor_id = 'pc-1' WHERE tenant_id = :t AND journey_id = :j"),
            {"s": source, "t": journey.tenant_id, "j": journey.journey_id})


def test_the_dealers_own_code_on_the_policy_outweighs_a_pc_who_marked_self(engine) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _dealer_code(journey)
    _policy(journey, misp_code=UTKAL_MISP, agent="MIBL")
    _pc_marked(journey, "SELF")
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"]) == ("INHOUSE", "DOCUMENT")
    assert "MISP code" in decision["basis"] and "PC's confirmation (Self) is set aside" in decision["basis"]
    assert decision["pcAnswer"]["source"] == "SELF" and decision["pcAnswer"]["agrees"] is False
    assert decision["pcMayDecide"] is False


def test_the_premium_on_the_ndc_outweighs_a_pc_who_marked_self(engine, monkeypatch) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey, agent_code="91063100000001")
    _pc_marked(journey, "SELF")
    monkeypatch.setattr(rule, "premium_on_dealer_statement", lambda *a, **k: 41250.0)
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"]) == ("INHOUSE", "DOCUMENT")
    assert "NDC charges the insurance premium" in decision["basis"] and decision["pcAnswer"]["agrees"] is False


def test_an_ndc_read_with_no_premium_outweighs_a_pc_who_marked_inhouse(engine, monkeypatch) -> None:
    """Live 2026-11-29: six in-house confirmations on policies without the dealer's code, the NDC
    printing no insurance row. Neither of the product owner's two signs of the dealership is there."""
    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey, agent_code="91063100000001")
    _pc_marked(journey, "INHOUSE")
    monkeypatch.setattr(rule, "premium_on_dealer_statement", lambda *a, **k: None)
    monkeypatch.setattr(rule, "ndc_without_premium", lambda *a, **k: True)
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"]) == ("SELF", "DOCUMENT")
    assert "PC's confirmation (in-house) is set aside" in decision["basis"]
    assert decision["pcAnswer"]["agrees"] is False and decision["pcMayDecide"] is False


def test_a_pc_the_documents_agree_with_is_shown_as_decided_by_the_documents(engine, monkeypatch) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _policy(journey, agent_code="91063100000001")
    _pc_marked(journey, "SELF")
    monkeypatch.setattr(rule, "premium_on_dealer_statement", lambda *a, **k: None)
    monkeypatch.setattr(rule, "ndc_without_premium", lambda *a, **k: True)
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"]) == ("SELF", "DOCUMENT")
    assert decision["pcAnswer"]["agrees"] is True and "set aside" not in decision["basis"]


def _named_by_a_pc(journey, code: str) -> None:
    """A code on record as the dealer's only because a PC's in-house answer named it."""
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        dealer_id = connection.execute(text("SELECT dealer_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
                                       {"t": journey.tenant_id, "j": journey.journey_id}).scalar_one()
        connection.execute(text("INSERT INTO auditcore.dealer_insurance_codes (tenant_id, dealer_id, normalized_code, "
                                "code_as_entered, confirmed_by_actor_id, journey_id, task_id) "
                                "VALUES (:t, :d, :n, :c, 'pc-9', :j, :k)"),
                           {"t": journey.tenant_id, "d": dealer_id, "n": rule.normalize_code(code), "c": code,
                            "j": uuid4(), "k": uuid4()})


def test_a_code_a_pc_named_recognises_a_policy_but_gives_way_to_the_pc_on_the_booking(engine, monkeypatch) -> None:
    """Live 2026-11-29: five of the eight codes on record came from PC answers, and four bookings a
    PC later marked Self carried one. A PC's word about another policy is not a document."""
    journey = create_p2_journey(engine, prefix="inssrc")
    _named_by_a_pc(journey, "BRK/2026/778899")
    _policy(journey, agent_code="BRK/2026/778899")
    monkeypatch.setattr(rule, "premium_on_dealer_statement", lambda *a, **k: None)
    monkeypatch.setattr(rule, "ndc_without_premium", lambda *a, **k: True)
    decision = _sync(journey)  # nobody answered on this booking: the named code still recognises it
    assert (decision["source"], decision["decidedBy"]) == ("INHOUSE", "DOCUMENT")
    assert "a PC's in-house answer named" in decision["basis"] and decision["pcMayDecide"] is True

    _pc_marked(journey, "SELF")
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"]) == ("SELF", "PC")
    assert "the PC's confirmation on this booking decides" in decision["basis"] and decision["pcMayDecide"] is True

    _pc_marked(journey, "INHOUSE")
    decision = _sync(journey)
    assert (decision["source"], decision["decidedBy"], decision["basis"]) == ("INHOUSE", "PC", None)


def test_the_dealers_own_code_is_not_a_named_one(engine) -> None:
    journey = create_p2_journey(engine, prefix="inssrc")
    _dealer_code(journey)
    _named_by_a_pc(journey, "BRK/2026/778899")
    with engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        dealer_id = connection.execute(text("SELECT dealer_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
                                       {"t": journey.tenant_id, "j": journey.journey_id}).scalar_one()
        assert rule.learned_dealer_codes(connection, tenant_id=journey.tenant_id, dealer_id=dealer_id) == \
            {rule.normalize_code("BRK/2026/778899")}
        assert len(rule.dealer_codes(connection, tenant_id=journey.tenant_id, dealer_id=dealer_id)) == 2


def test_the_grid_tier_follows_the_documents_before_the_pc(engine, monkeypatch) -> None:
    from audit_core.uc03_deal_reconciliation import _grid_tier

    journey = create_p2_journey(engine, prefix="inssrc")
    _dealer_code(journey)
    _policy(journey, misp_code=UTKAL_MISP, agent="MIBL")
    _pc_marked(journey, "SELF")
    with engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        assert _grid_tier(connection, tenant_id=journey.tenant_id, journey_id=journey.journey_id) == "WITH_INSURANCE"
