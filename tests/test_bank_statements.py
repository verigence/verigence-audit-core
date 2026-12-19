"""Dealership bank statements: reading any bank's file, and tying receipts to credits
(product owner 2026-11-14). Synthetic statements only -- no client data in the repo."""
from __future__ import annotations

import io
from datetime import date
from decimal import Decimal

import pytest
from openpyxl import Workbook

from audit_core import bank_reconciliation as br
from audit_core.bank_statement_parsers import (
    CREDIT,
    DEBIT,
    StatementUnreadable,
    parse_money,
    read_statement,
    references_in,
)
from audit_core.uc03_p2_bank_statements import journey_bank_status, journey_rollup

# --------------------------------------------------------------------------- reading


def _xlsx(rows: list[list[object]]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(row)
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()


def test_reads_an_amount_with_cr_dr_column_layout() -> None:
    # ICICI Corporate Internet Banking's export: one amount and a Cr/Dr column.
    data = _xlsx([
        ["DETAILED STATEMENT"],
        [],
        ["Transactions List -   -SAMPLE MOTORS (INDIA) PRIVATE LIMITED (INR) - 123456789012"],
        ["No.", "Transaction ID", "Value Date", "Txn Posted Date", "ChequeNo.", "Description", "Cr/Dr",
         "Transaction Amount(INR)"],
        [1, "S1", "03/11/2026", "03/11/2026 06:25:56 AM", "-", "RTGS-CNRBR52026110351238568-A PAYER-1617", "CR",
         674000.0],
        [2, "S2", "03/11/2026", "03/11/2026 02:58:47 PM", "-", "CashDep Chgs 01-31OCT26+GST", "DR", 2832.0],
        [3, "S3", "04/11/2026", "04/11/2026 06:36:40 AM", "-", "UPI/111075115842/UPI Pay/XX.ibz@icici", "CR", 21000],
    ])
    statement = read_statement(data, "OpTransactionHistoryUX304-11-2026.xlsx")
    assert statement.bank_name == "ICICI Bank"
    assert statement.account_number == "123456789012"
    assert statement.account_holder == "SAMPLE MOTORS (INDIA) PRIVATE LIMITED"
    assert (statement.period_from, statement.period_to) == (date(2026, 11, 3), date(2026, 11, 4))
    assert [(t.direction, t.amount) for t in statement.transactions] == [
        (CREDIT, Decimal("674000.0")), (DEBIT, Decimal("2832.0")), (CREDIT, Decimal(21000))]
    assert statement.check() == "UNCHECKED"


def test_reads_debit_credit_balance_columns_and_checks_the_balances() -> None:
    data = _xlsx([
        ["Statement of account", "IFSC Code : HDFC0000122"],
        ["Account No : 01222000099999", "From : 01/11/2026 To : 02/11/2026"],
        ["Date", "Narration", "Chq./Ref.No.", "Value Dt", "Withdrawal Amt.", "Deposit Amt.", "Closing Balance"],
        ["01/11/26", "OPENING BALANCE", "", "", "", "", "1,000.00"],
        ["01/11/26", "NEFT CR-SBIN0002011-A PAYER-SAMPLE MOTORS", "SBIN526308699840", "01/11/26", "", "5,000.00",
         "6,000.00"],
        ["02/11/26", "NEFT DR-UTIB0001070-OWN ACCOUNT", "HDFCH01377355272", "02/11/26", "2,500.00", "", "3,500.00"],
    ])
    statement = read_statement(data, "statement.xlsx")
    assert statement.bank_name == "HDFC Bank"
    assert statement.account_number == "01222000099999"
    assert [t.reference for t in statement.transactions] == ["SBIN526308699840", "HDFCH01377355272"]
    assert statement.credit_total == Decimal("5000.00")
    assert statement.debit_total == Decimal("2500.00")


def test_html_disguised_as_xls_is_read() -> None:
    html = (b"<html><body><table><tr><td>Date</td><td>Particulars</td><td>Debit</td><td>Credit</td>"
            b"<td>Balance</td></tr><tr><td>05/11/2026</td><td>IMPS/P2A/630814067089/SOMEPAYE</td><td></td>"
            b"<td>1,00,000.00</td><td>2,00,000.00</td></tr></table></body></html>")
    statement = read_statement(html, "statement.xls")
    assert statement.file_format == "HTML_XLS"
    assert statement.transactions[0].amount == Decimal("100000.00")
    assert statement.transactions[0].direction == CREDIT


def test_a_file_with_no_transaction_table_is_refused() -> None:
    with pytest.raises(StatementUnreadable):
        read_statement(_xlsx([["Name", "Phone"], ["A", "1"]]), "contacts.xlsx")


def test_indian_and_western_digit_grouping_and_sides() -> None:
    assert parse_money("1,08,93,028.88") == (Decimal("10893028.88"), None)
    assert parse_money("547,986.67") == (Decimal("547986.67"), None)
    assert parse_money("1,234.00 Cr") == (Decimal("1234.00"), "CR")
    assert parse_money("(500.00)") == (Decimal("500.00"), "DR")


def test_references_in_a_narration() -> None:
    refs = references_in("RTGS/ICICR12026110413766646/A PAYER/ICICI BANK LIMITED")
    assert "ICICR12026110413766646" in refs
    assert "630814067089" in references_in("IMPS/P2A/630814067089/SOMEPAYE/ICICIBAN")


# --------------------------------------------------------------------------- classifying credits


@pytest.mark.parametrize(("narration", "kind"), [
    ("NEFT/HDFCH01377355272/SAMPLE MOTORS/HDFC BANK/0001", br.K_INTERNAL),
    ("NEFT CR-SBIN0002011-JYOTI PAYER-SAMPLE MOTORS-SBIN526308699840", br.K_CUSTOMER),
    ("INF/INFT/046538878531/Self-XXX453/2212", br.K_INTERNAL),
    ("SELF CASH DEP/BNA/DPRO106804/5027/041126/KE", br.K_CASH),
    ("BY CASH - BHUBANESWAR - KESURA", br.K_CASH),
    ("EDC/00000/00000//M037134000240547", br.K_CARD),
    ("EZY/ICICIPOS_SET_10XX498994_031126", br.K_CARD),
    ("NEFT-IN22630715161025-ICICI LOMBARD GENERAL INSURANCE CO LTD-ILGIC", br.K_INSURANCE),
    ("NEFT/CBINH26308757838/TERM LOAN DISBURSAL ACCOUNT/CENTRAL BANK", br.K_LOAN),
])
def test_classify_credit(narration: str, kind: str) -> None:
    assert br.classify_credit(narration, "SAMPLE MOTORS PRIVATE LIMITED") == kind


# --------------------------------------------------------------------------- matching

# A statement whose transactions run from 1 to 5 Nov (the receipts it checks are dated within them).
STATEMENT = br.Window(statement_id="S", outlet_id=None, period_from=date(2026, 11, 1), period_to=date(2026, 11, 5))


def _receipt(key: str, amount: str, day: int, *, journey: str = "J1", mode: str = "OTHERS", ref: str | None = None,
             names: tuple[str, ...] = ("RAMESH KUMAR SAHU",), bank: str | None = None, month: int = 11) -> br.Receipt:
    return br.Receipt(key=key, journey_id=journey, outlet_id="O1", amount=Decimal(amount),
                      receipt_date=date(2026, month, day), mode=mode, reference=ref, bank=bank,
                      customer_names=list(names))


def _credit(key: str, amount: str, narration: str, *, day: int = 4, kind: str | None = None,
            statement: str = "S", bank: str | None = "Axis Bank") -> br.Credit:
    return br.Credit(key=key, statement_id=statement, outlet_id=None, bank=bank, txn_date=date(2026, 11, day),
                     amount=Decimal(amount), narration=narration,
                     kind=kind or br.classify_credit(narration, "SAMPLE MOTORS"))


def _run(receipts: list[br.Receipt], credits: list[br.Credit], windows: list[br.Window] | None = None
         ) -> dict[str, br.ReceiptResult]:
    results, _ = br.reconcile(receipts, credits, windows or [STATEMENT])
    return {r.receipt.key: r for r in results}


def test_only_receipts_dated_within_the_statements_transaction_dates_are_checked() -> None:
    # product owner 2026-11-17: the statement's transaction dates, no 5-day margin
    results = _run([_receipt("in", "21000", 4), _receipt("first", "21000", 1), _receipt("after", "21000", 6),
                    _receipt("early", "21000", 31, month=10)], [])
    assert set(results) == {"in", "first"}
    assert {r.outcome for r in results.values()} == {br.NOT_FOUND}


def test_a_utr_ties_a_receipt_paid_by_a_third_party() -> None:
    results = _run(
        [_receipt("r", "21000", 3, ref="HDFCH01376848963", names=("SOUMYA PANDA",))],
        [_credit("c1", "21000", "NEFT-HDFCH01376848963-PUSHPAK AGRO-0001NBLVF0J40", day=3),
         _credit("c2", "21000", "NEFT/SBIN526308595478/OTHER PERSON/STATE BANK", day=3)])
    assert (results["r"].outcome, results["r"].basis, results["r"].credit_keys) == (br.MATCHED, br.REFERENCE, ["c1"])


def test_the_customer_name_ties_a_receipt_with_no_reference_even_split_across_lines() -> None:
    results = _run(
        [_receipt("r", "317670", 4, names=("Saurabh Kumar Biswal", "SAURAV BISWAL"))],
        [_credit("c1", "317670", "RTGS/ICICR12026110413766646/SAUR AV BISWAL/ICICI BANK LIMITED//URGENT")])
    assert (results["r"].outcome, results["r"].basis) == (br.MATCHED, br.NAME)


def test_two_imps_of_one_lakh_for_two_receipts_of_the_same_customer() -> None:
    results = _run(
        [_receipt("a", "100000", 4, names=("LAXMINARAYAN SWAIN",)),
         _receipt("b", "100000", 4, names=("LAXMINARAYAN SWAIN",))],
        [_credit("c1", "100000", "IMPS/P2A/630814067089/LAXMINAR/ICICIBAN"),
         _credit("c2", "100000", "IMPS/P2A/630815110625/LAXMINAR/ICICIBAN")])
    assert {r.outcome for r in results.values()} == {br.MATCHED}
    assert sorted(k for r in results.values() for k in r.credit_keys) == ["c1", "c2"]


def test_one_receipt_paid_as_two_credits() -> None:
    results = _run(
        [_receipt("r", "200000", 4, names=("LAXMINARAYAN SWAIN",))],
        [_credit("c1", "100000", "IMPS/P2A/630814067089/LAXMINAR/ICICIBAN"),
         _credit("c2", "100000", "IMPS/P2A/630815110625/LAXMINAR/ICICIBAN")])
    assert (results["r"].outcome, results["r"].basis) == (br.MATCHED, br.NAME_SPLIT)
    assert sorted(results["r"].credit_keys) == ["c1", "c2"]


def test_one_credit_receipted_as_two_receipts_of_one_journey() -> None:
    results = _run(
        [_receipt("a", "21000", 4), _receipt("b", "479000", 4)],
        [_credit("c1", "500000", "RTGS/SBINR52026110449010449/RAMESH KUMAR SAHU/STATE BANK")])
    assert {r.basis for r in results.values()} == {br.COMBINED}


def test_amount_alone_ties_only_a_distinctive_amount_and_never_a_common_one() -> None:
    results = _run(
        [_receipt("big", "479231", 4, names=("NOBODY ON NARRATION",)),
         _receipt("small", "21000", 4, names=("NOBODY ON NARRATION",))],
        [_credit("c1", "479231", "NEFT/SBIN126308225637/hpfashions/STATE BANK OF INDIA"),
         _credit("c2", "21000", "NEFT/SBIN526308595478/SOMEONE ELSE/STATE BANK OF INDIA")])
    assert (results["big"].outcome, results["big"].basis) == (br.MATCHED, br.AMOUNT_DATE)
    assert results["small"].outcome == br.NOT_FOUND


def test_amount_alone_is_refused_when_the_receipt_prints_another_reference() -> None:
    results = _run([_receipt("r", "200000", 4, mode="CHEQUE", ref="033292", names=("NOBODY",))],
                   [_credit("c1", "200000", "NEFT-IDIBH30765376619-SAI MULTI PRODUCTS-URGENT")])
    assert results["r"].outcome == br.NOT_FOUND


def test_a_same_day_cash_deposit_beats_an_earlier_cash_receipt_of_the_same_amount() -> None:
    results = _run(
        [_receipt("same_day", "200000", 3, mode="CASH", names=("A B",), journey="J1"),
         _receipt("earlier", "200000", 1, mode="CASH", names=("C D",), journey="J2")],
        [_credit("c1", "200000", "BY CASH - BHUBANESWAR - KESURA", day=3)])
    assert results["same_day"].credit_keys == ["c1"]
    assert results["earlier"].outcome != br.MATCHED


def test_amount_alone_is_refused_when_the_receipt_names_another_bank() -> None:
    results = _run([_receipt("r", "479231", 4, names=("NOBODY",), bank="HDFC Bank")],
                   [_credit("c1", "479231", "NEFT/SBIN126308225637/hpfashions/STATE BANK", bank="Axis Bank")])
    assert results["r"].outcome == br.NOT_FOUND


def test_two_equal_credits_without_a_name_are_ambiguous_not_guessed() -> None:
    results = _run(
        [_receipt("r", "50000", 4, ref="RRN999", names=("RAMESH KUMAR SAHU",))],
        [_credit("c1", "50000", "IMPS/RAMESHKU/ONE", day=3), _credit("c2", "50000", "IMPS/RAMESHKU/TWO", day=5)])
    assert results["r"].outcome == br.AMBIGUOUS
    assert sorted(results["r"].candidates) == ["c1", "c2"]


def test_cash_is_tied_only_to_a_cash_deposit_and_otherwise_left_as_cash() -> None:
    results = _run(
        [_receipt("deposited", "200000", 3, mode="CASH", names=("ABHIJIT ROUT",)),
         _receipt("batched", "35000", 3, mode="CASH", names=("SOMEONE",))],
        [_credit("c1", "200000", "BY CASH - BHUBANESWAR - KESURA", day=3),
         _credit("c2", "200000", "NEFT-IDIBH30765376619-SAI MULTI PRODUCTS-URGENT", day=3)])
    assert (results["deposited"].outcome, results["deposited"].credit_keys) == (br.MATCHED, ["c1"])
    assert results["batched"].outcome == br.CASH


def test_an_outlet_statement_checks_only_that_outlets_receipts() -> None:
    window = br.Window(statement_id="S", outlet_id="O2", period_from=date(2026, 11, 4), period_to=date(2026, 11, 4))
    results = _run([_receipt("r", "21000", 4)], [], [window])
    assert results == {}


def test_own_transfers_are_never_tied_to_a_receipt() -> None:
    results = _run([_receipt("r", "547986.67", 4, names=("SAMPLE",))],
                   [_credit("c1", "547986.67", "NEFT/HDFCH01377355272/SAMPLE MOTORS/HDFC BANK/0001")])
    assert results["r"].outcome == br.NOT_FOUND


def test_a_name_must_sit_on_word_boundaries() -> None:
    assert br.name_hit(["RANJAN KUMAR SAHOO"], "RTGS/IOBAR52026110400543871/SATY ARANJAN SAHOO/INDIAN") is None
    assert br.name_hit(["SATYARANJAN SAHOO"], "RTGS/IOBAR52026110400543871/SATY ARANJAN SAHOO/INDIAN") == br.NAME


def test_amount_alone_needs_the_exact_amount() -> None:
    results = _run([_receipt("r", "21001", 4, names=("NOBODY",))],
                   [_credit("c1", "21000", "NEFT/SBIN526308595478/JYOTI PRAKASH JENA/STATE BANK")])
    assert results["r"].outcome == br.NOT_FOUND


def test_a_credit_naming_a_customer_with_no_receipt_is_traced_to_the_journey() -> None:
    credit = _credit("c1", "948000", "RTGS/INDBR62026110400573630/SABIT A ROUT/INDUSIND BANK")
    assert br.name_journeys(credit, {"J7": ["SABITA ROUT"], "J8": ["OTHER NAME"]}) == ["J7"]


def test_journey_rollup_fully_partly_and_left() -> None:
    results, _ = br.reconcile(
        [_receipt("a", "21000", 4, journey="J1", ref="SBIN526308595478"),
         _receipt("b", "300000", 4, journey="J1"),
         _receipt("c", "50000", 4, journey="J2", mode="CASH", names=("X Y",))],
        [_credit("c1", "21000", "NEFT/SBIN526308595478/SOMEBODY/STATE BANK")], [STATEMENT])
    rollup = journey_rollup(results)
    assert rollup["J1"]["status"] == "PARTIAL"
    assert (rollup["J1"]["verified"], rollup["J1"]["left"]) == (Decimal(21000), Decimal(300000))
    assert rollup["J2"]["status"] == "CASH_ONLY"


def test_a_journey_is_bank_verified_when_every_bank_receipt_is_found_and_cash_does_not_hold_it_back() -> None:
    receipts = [{"payment_id": "a", "amount": 21000, "mode": "OTHERS"},
                {"payment_id": "b", "amount": 500000, "mode": "RTGS"},
                {"payment_id": "c", "amount": 30000, "mode": "CASH"}]
    assert journey_bank_status(receipts, {"a": "MATCHED", "b": "MATCHED"})["status"] == "BANK_VERIFIED"
    partial = journey_bank_status(receipts, {"a": "MATCHED", "b": "NOT_FOUND"})
    assert (partial["status"], partial["left"]) == ("PARTIAL", Decimal(500000))
    # a receipt never covered by any statement is not verified either
    assert journey_bank_status(receipts, {"a": "MATCHED"})["status"] == "PARTIAL"
    assert journey_bank_status(receipts[2:], {})["status"] == "CASH_ONLY"


# --------------------------------------------------------------------------- loans

def _loan(journey: str, *amounts: str, financier: str = "ICICI Bank Ltd", refs: tuple[str, ...] = (),
          disbursed: date | None = date(2026, 11, 3), names: tuple[str, ...] = ("RAMA CHANDRA DAS",),
          outlet: str | None = None) -> br.Loan:
    return br.Loan(journey_id=journey, outlet_id=outlet, amounts={Decimal(a) for a in amounts},
                   financiers=[financier], references=list(refs), disbursed=[disbursed] if disbursed else [],
                   customer_names=list(names))


def _loans(loans: list[br.Loan], credits: list[br.Credit], receipts: list[br.Receipt] | None = None
           ) -> tuple[dict[str, br.CreditResult], dict[str, br.ReceiptResult]]:
    results, credit_results = br.reconcile(receipts or [], credits, [STATEMENT])
    br.match_loans(loans, results, credit_results, [STATEMENT])
    return {c.credit.key: c for c in credit_results}, {r.receipt.key: r for r in results}


def test_a_loan_is_tied_on_the_do_reference_in_the_narration() -> None:
    credits, _ = _loans([_loan("J1", "1050000", refs=("4137380",)), _loan("J2", "1026639")],
                        [_credit("c1", "1026639", "NEFT/KKBK263087488998/ Kotak Mahindra Bank Ltd/Pyt Loan A c LCV "
                                                  "4137380 dt 0")])
    assert (credits["c1"].loan, credits["c1"].journey_id, credits["c1"].basis) == (True, "J1", br.LOAN_REFERENCE)


def test_a_financiers_credit_of_the_loan_amount_naming_the_financier() -> None:
    credits, _ = _loans([_loan("J1", "895000"), _loan("J2", "895000", financier="HDFC Bank")],
                        [_credit("c1", "895000", "RTGS/ICICR22026110419860108/ICICI BANK LTD RAOG NE/ICICI BANK "
                                                 "LIMITED//URGENT/LVBBS00053126810")])
    assert (credits["c1"].journey_id, credits["c1"].basis) == ("J1", br.LOAN_FINANCIER)


def test_a_common_loan_amount_alone_ties_nothing() -> None:
    # Rs 8,00,000 is the loan of 18 Journeys at one dealership: never guessed
    credits, _ = _loans([_loan("J1", "800000", financier="SBI"), _loan("J2", "800000", financier="SBI")],
                        [_credit("c1", "800000", "NEFT/SBIN526308695596/SOMEONE/STATE BANK OF INDIA//ATTN/LOAN DISB")])
    assert credits["c1"].loan is False


def test_the_customers_name_and_the_loan_amount_tie_a_loan() -> None:
    credits, _ = _loans([_loan("J1", "800000", names=("PRAVATI MALLICK",)), _loan("J2", "800000")],
                        [_credit("c1", "800000", "NEFT/SBIN526308695596/PRAVATI MALLICK/STATE BANK OF INDIA//ATTN/"
                                                 "LOAN DISB")])
    assert (credits["c1"].journey_id, credits["c1"].basis) == ("J1", br.LOAN_NAME)


def test_the_financiers_initials_name_it() -> None:
    credits, _ = _loans([_loan("J1", "730000", financier="Punjab National Bank"), _loan("J2", "730000")],
                        [_credit("c1", "730000", "RTGS/PUNBR52026110414648660/RTG S INTERBANK/PNB")])
    assert (credits["c1"].journey_id, credits["c1"].basis) == ("J1", br.LOAN_FINANCIER)


def test_a_distinctive_amount_one_loan_carries_ties_on_amount_and_date() -> None:
    narration = "NEFT/CBINH26308757838/TERM LOAN DISBURSAL ACCOUNT/SOME BANK///ATTN/Loan disbursal"
    credits, _ = _loans([_loan("J1", "730000"), _loan("J2", "1026639", financier="Other Fin")],
                        [_credit("c1", "1026639", narration)])
    assert (credits["c1"].journey_id, credits["c1"].basis) == ("J2", br.LOAN_AMOUNT)
    # the same, the loan disbursed two months earlier: not this credit
    credits, _ = _loans([_loan("J2", "1026639", financier="Other Fin", disbursed=date(2026, 9, 1))],
                        [_credit("c1", "1026639", narration)])
    assert credits["c1"].loan is False


def test_a_pooled_financier_payment_stays_not_identified() -> None:
    credits, _ = _loans([_loan("J1", "800000", financier="Cholamandalam"), _loan("J2", "700000",
                                                                                    financier="Cholamandalam")],
                        [_credit("c1", "15000000", "CHOLAMANDALAM -574105")])
    assert credits["c1"].loan is False


def test_the_journeys_loan_receipt_is_found_on_the_loan_credit() -> None:
    receipt = _receipt("r", "1026639", 4, ref="UTR998877665544", names=("NOBODY ON NARRATION",), journey="J1")
    credits, results = _loans([_loan("J1", "1026639", refs=("4137380",))],
                              [_credit("c1", "1026639", "NEFT/KKBK263087488998/Pyt Loan A c LCV 4137380 dt 0")],
                              [receipt])
    assert (results["r"].outcome, results["r"].basis, results["r"].credit_keys) == (br.MATCHED, br.LOAN_REFERENCE,
                                                                                     ["c1"])
    assert credits["c1"].receipt_keys == ["r"]


# --------------------------------------------------------------------------- the account register

def _stmt(start: int, end: int, opening: str | None, closing: str | None, name: str = "f") -> dict:
    return {"period_from": date(2026, 11, start), "period_to": date(2026, 11, end), "opening_balance": opening,
            "closing_balance": closing, "file_name": name}


def test_coverage_shows_missing_days_and_days_not_yet_loaded() -> None:
    from audit_core.uc03_p2_bank_register import coverage

    out = coverage([_stmt(1, 3, None, None), _stmt(6, 8, None, None), _stmt(2, 4, None, None)],
                   date(2026, 11, 1), date(2026, 11, 30), date(2026, 11, 10))
    assert (out["coveredDays"], out["from"], out["to"]) == (7, "2026-11-01", "2026-11-08")
    assert out["missing"] == ["2026-11-05"]
    assert out["notYetLoaded"] == {"from": "2026-11-09", "to": "2026-11-10"}


def test_uploads_that_follow_one_another_must_continue_the_balance() -> None:
    from audit_core.uc03_p2_bank_register import balance_breaks

    assert balance_breaks([_stmt(1, 3, "100", "500"), _stmt(4, 6, "500", "900")]) == []
    breaks = balance_breaks([_stmt(1, 3, "100", "500", "a"), _stmt(4, 6, "650", "900", "b")])
    assert [(b["after"], b["difference"]) for b in breaks] == [("2026-11-03", "150.00")]
    # overlapping uploads (the same days again) are not a break
    assert balance_breaks([_stmt(1, 4, "100", "500"), _stmt(1, 6, "100", "900")]) == []


def test_a_six_digit_cheque_number_with_its_leading_zero_ties_the_cheque() -> None:
    # 2026-11-30: the leading zero was stripped and a five-digit number never compared
    results = _run([_receipt("r", "512340", 1, mode="CHEQUE", ref="043127")],
                   [_credit("c1", "512340", "CLG/043127/281026/State Bank/RAMESH KUMAR SA")])
    assert (results["r"].outcome, results["r"].basis) == (br.MATCHED, br.REFERENCE)
    column = _credit("c2", "512340", "CLEARING")
    column.cheque_number = "043127"
    assert br.reference_hit(_receipt("r", "512340", 1, ref="43127"), column)
    # a short number is a whole part of the narration, never a piece of a longer one
    assert not br.reference_hit(_receipt("r", "1", 1, ref="000001"), _credit("c3", "1", "NEFT/HDFC BANK/0001"))


def test_a_credit_read_as_own_money_is_the_receipts_on_its_reference_only() -> None:
    receipt = _receipt("r", "245000", 3, mode="IMPS", ref="621100123456/RAMESHKU/BANKOFBA/Self/9")
    credit = _credit("c1", "245000", "IMPS/P2A/621100123456/RAMESHKU/B ANKOFBA/Self/91955", day=3)
    assert credit.kind == br.K_INTERNAL
    assert _run([receipt], [credit])["r"].outcome == br.MATCHED
    # without the reference, own money stays own money
    assert _run([_receipt("r", "245000", 3)], [credit])["r"].outcome == br.NOT_FOUND


def test_a_name_the_bank_cut_short_still_names_the_customer() -> None:
    assert br.name_hit(["RAMESH KUMAR SAHUKAR"], "CLG/043127/281026/State Bank/RAMESH KUMAR SAHU") == br.NAME
    assert br.name_hit(["RAMESH KUMAR SAHUKAR"], "RTGS/BARBR520261005/RAM ESH KUMAR SAHUK/BANK OF BARODA/") == br.NAME
    # mid-narration, the cut word must end the field
    assert br.name_hit(["RAMESH KUMAR SAHUKAR"], "RTGS/X/RAMESH KUMAR SAHU MOTORS/BANK") is None
    # one RTGS receipted once, paid as two credits: one carries the UTR, the other the cut name
    results = _run([_receipt("r", "1200000", 1, mode="RTGS", ref="BARBR52026100500910311/RAMESH KUMAR SAHUKA",
                             names=("RAMESH KUMAR SAHUKAR",))],
                   [_credit("c1", "950000", "RTGS/BARBR52026100500910311/RAM ESH KUMAR SAHUKA/BANK OF BARODA/", day=1),
                    _credit("c2", "250000", "RTGS/BARBR52026100500910312/RAM ESH KUMAR SAHUKA/BANK OF BARODA/", day=1)])
    assert results["r"].outcome == br.MATCHED and sorted(results["r"].credit_keys) == ["c1", "c2"]


def test_a_gateway_or_pos_receipt_not_found_is_settled_in_a_batch() -> None:
    receipt = _receipt("r", "100000", 2)
    receipt.method = "ICICI BANK POS MACHINE RECEIPTS"
    phonepe = _receipt("p", "21000", 2, journey="J2")
    phonepe.method = "PHONE PAY- AMC"
    plain = _receipt("n", "33000", 2, journey="J3")
    results = _run([receipt, phonepe, plain], [])
    assert results["r"].outcome == results["p"].outcome == br.CARD
    assert results["n"].outcome == br.NOT_FOUND
    # still tied when the customer's own credit names them
    named = _receipt("q", "21000", 2, names=("SUNITA BEHERA",))
    named.method = "PHONE PAY"
    assert _run([named], [_credit("c", "21000", "UPI/628000000001/SUNITA BEHERA/XX12@ybl/SBI", day=2)]
                )["q"].outcome == br.MATCHED


def test_a_page_footer_is_cut_off_a_narration_read_before_the_fix() -> None:
    from audit_core.bank_statement_parsers import without_page_footer
    assert without_page_footer("NEFT CR-KKBK0000958-SAMPLE TRADERS LIMITED this statement will be considered "
                               "correct if no error is reported within 30 days branch GSTN:21AAAAA0000A1ZZ") \
        == "NEFT CR-KKBK0000958-SAMPLE TRADERS"
    assert without_page_footer("KKBK262700000000ofreceiptofstatement.Theaddressonthis400013PageNo.:5") \
        == "KKBK262700000000"
    assert without_page_footer("NEFT CR-UNITED TRADERS LIMITED-SAMPLE MOTORS") == "NEFT CR-UNITED TRADERS LIMITED-SAMPLE MOTORS"


def test_gateway_money_is_left_to_verify_in_the_rollup_as_in_the_journeys_status() -> None:
    found = _receipt("a", "21000", 4, journey="J1", ref="SBIN526308595478")
    gateway = _receipt("g", "40000", 4, journey="J1")
    gateway.method = "PHONE PAY"
    results, _ = br.reconcile([found, gateway],
                              [_credit("c1", "21000", "NEFT/SBIN526308595478/SOMEBODY/STATE BANK")], [STATEMENT])
    rollup = journey_rollup(results)["J1"]
    assert (rollup["status"], rollup["verified"], rollup["left"], rollup["card"]) == (
        "PARTIAL", Decimal(21000), Decimal(40000), Decimal(40000))


def test_a_statement_of_another_dealerships_account_is_refused() -> None:
    from audit_core.uc03_p2_bank_statements import holder_of_another_dealer
    dealers = [{"dealer_id": "u", "dealer_name": "Utkal Mahindra"}, {"dealer_id": "s", "dealer_name": "Shivnath Motors"},
               {"dealer_id": "a", "dealer_name": "Aditya Motors"}]
    assert holder_of_another_dealer("SHIVNATH MOTORS (INDIA) PRIVATE LIMITED", "u", dealers) == "Shivnath Motors"
    assert holder_of_another_dealer("SHIVNATH MOTORS (INDIA) PRIVATE LIMITED", "s", dealers) is None
    assert holder_of_another_dealer("ADITYA CAR AUTOMOTIVES PVT LTD", "a", dealers) is None
    assert holder_of_another_dealer("SOME OTHER TRADERS", "u", dealers) is None
    assert holder_of_another_dealer(None, "u", dealers) is None


def _workbook(sheets: dict[str, list[list]]) -> bytes:
    from openpyxl import Workbook
    book = Workbook()
    book.remove(book.active)
    for title, rows in sheets.items():
        sheet = book.create_sheet(title)
        for row in rows:
            sheet.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_a_workbook_of_accounts_reads_a_statement_a_sheet_from_the_day_receipts_start() -> None:
    from audit_core.bank_statement_parsers import read_statements
    header = ["DATE", "VALUE DATE", "DESCRIPTION", "REF NO./CHEQUE NO.", "DEBIT", "CREDIT", "BALANCE"]
    rows = [header,
            [date(2023, 4, 1), date(2023, 4, 1), "BY TRANSFER-UPI/CR/1/OLD", "", None, 100.0, 100.0],
            # 3 Oct typed day-first, stored by Excel as 10 Mar; the 25th, not a date to Excel, stays text
            [date(2026, 3, 10), date(2026, 3, 10), "BY TRANSFER-UPI/CR/2/RAMESH", "", None, 21000.0, 21100.0],
            ["25-10-2026", "25-10-2026", "BY TRANSFER-NEFT/3/SUNITA", "", None, 50000.0, 71100.0],
            # 11 Nov stored as 11 Nov is no exchange: day and month alike
            [date(2026, 11, 11), date(2026, 11, 11), "BY TRANSFER-UPI/CR/4/ANIL", "", None, 5000.0, 76100.0],
            ["28-11-2026", "28-11-2026", "BY TRANSFER-UPI/CR/5/RAVI", "", None, 1000.0, 77100.0]]
    data = _workbook({"SBI-788": rows, "AXIS-707": [header, ["15-10-2026", "15-10-2026", "NEFT/X", "", None, 9.0, 9.0]],
                      "Notes": [["no table here"]]})
    statements = read_statements(data, "ALL BANK.xlsx", since=date(2026, 9, 1))
    assert [(s.account_number, s.bank_name) for s in statements] == [("SBI-788", "State Bank of India"),
                                                                    ("AXIS-707", "Axis Bank")]
    first = statements[0]
    assert [t.txn_date for t in first.transactions] == [date(2026, 10, 3), date(2026, 10, 25), date(2026, 11, 11),
                                                        date(2026, 11, 28)]
    assert (first.period_from, first.period_to) == (date(2026, 10, 3), date(2026, 11, 28))
    assert any("put right" in n for n in first.notes)


def test_exchanged_dates_are_put_right_only_between_their_neighbours() -> None:
    from audit_core.bank_statement_parsers import repaired_dates
    assert repaired_dates([date(2025, 12, 30), date(2026, 11, 1), date(2026, 1, 14)]) == [
        date(2025, 12, 30), date(2026, 1, 11), date(2026, 1, 14)]
    # a date that fits where it stands stays, exchanged or not
    assert repaired_dates([date(2026, 10, 20), date(2026, 10, 5), date(2026, 10, 25)]) == [
        date(2026, 10, 20), date(2026, 10, 5), date(2026, 10, 25)]


# ---- thirteen Utkal exports (product owner 2026-12-19): every format, every account apart

SBI_HEADER = ["Txn Date", "Value Date", "Description", "Ref No./Cheque No.", "Branch Code", "Debit", "Credit", "Balance"]


def test_a_sheet_with_no_header_row_is_read_by_its_balances() -> None:
    from audit_core.bank_statement_parsers import read_statements
    rows = [  # an SBI export with its header row cut off: date, value date, narration, ref, branch, dr, cr, balance
        ["29-09-2026", "29-09-2026", "BY TRANSFER-UPI/CR/1/RAMESH", "TRANSFER FROM 1", 3944, None, 10000, 110000.0],
        ["30-09-2026", "30-09-2026", "WITHDRAWAL TRANSFER---", "TRANSFER TO 2", 63834, 4000, None, 106000.0],
        [date(2026, 1, 10), date(2026, 1, 10), "BY TRANSFER-UPI/CR/3/SUNITA", "TRANSFER FROM 3", 3944, None,
         21000, 127000.0],  # 1 Oct, day and month exchanged by Excel
        [date(2026, 2, 10), date(2026, 2, 10), "CASH DEPOSIT-CASH", "/", 3944, None, 50000, 177000.0],
        ["13-10-2026", "13-10-2026", "TO TRANSFER-INB--", "TRANSFER TO 4", 99922, 7000, None, 170000.0],
        ["14-10-2026", "14-10-2026", "BY TRANSFER-NEFT*SBIN/5/ANIL", "TRANSFER FROM 5", 4430, None, 3000, 173000.0],
    ]
    [statement] = read_statements(_workbook({"NGR-7592": rows}), "NGR-7592.xlsx", since=date(2026, 9, 1),
                                  today=date(2026, 12, 19))
    assert [(t.txn_date, t.direction, t.amount) for t in statement.transactions] == [
        (date(2026, 9, 29), "CR", Decimal(10000)), (date(2026, 9, 30), "DR", Decimal(4000)),
        (date(2026, 10, 1), "CR", Decimal(21000)), (date(2026, 10, 2), "CR", Decimal(50000)),
        (date(2026, 10, 13), "DR", Decimal(7000)), (date(2026, 10, 14), "CR", Decimal(3000))]
    assert statement.transactions[0].narration.startswith("BY TRANSFER-UPI")
    assert statement.account_number == "NGR-7592"


def test_a_layout_that_changes_part_way_reads_the_cr_dr_mark() -> None:
    from audit_core.bank_statement_parsers import read_statements
    header = [None, "Tran Date", "CHQNO", "PARTICULARS", "DR", "CR", "BAL"]
    rows = [header,
            [None, "28-09-2026", "-", "NEFT/N1/UTKAL", None, 350000.0, 500000.0],
            [None, "29-09-2026", "-", "INB/IFT/Krishna", 9320.0, None, 490680.0],
            # Axis's newer export: amount, then a CR / DR mark, in the same two columns
            [None, "16/10/2026", "16/10/2026", "NEFT/HDFCH01/UTKA", "29,98,994.64", "CR", "34,89,674.64"],
            [None, "17/10/2026", "17/10/2026", "INB/1005378480/ODISHA", "30000", "DR", "34,59,674.64"]]
    [statement] = read_statements(_workbook({"Sheet1": rows}), "AXIS-707.xlsx", since=date(2026, 9, 1),
                                  today=date(2026, 12, 19))
    assert [(t.txn_date, t.direction, t.amount) for t in statement.transactions] == [
        (date(2026, 9, 28), "CR", Decimal(350000)), (date(2026, 9, 29), "DR", Decimal(9320)),
        (date(2026, 10, 16), "CR", Decimal("2998994.64")), (date(2026, 10, 17), "DR", Decimal(30000))]
    assert (statement.bank_name, statement.account_number) == ("Axis Bank", "AXIS-707")


def test_a_year_typed_wrong_and_old_rows_and_blank_rows() -> None:
    from audit_core.bank_statement_parsers import read_statements
    rows = [["", "_00000041318716554"], ["Start Date :", date(2023, 4, 1)], SBI_HEADER,
            [date(2023, 1, 4), date(2023, 1, 4), "OLD ROW", "/", 1, 12500, None, 993573.41],  # 1 Apr 2023
            ["12-10-2026", "12-10-2026", "BY TRANSFER-UPI/CR/1/A", "/", 1, None, 100, 993673.41]]
    rows += [[None] * 8] * 2000  # a sheet formatted down to its last row
    rows += [["13-10-2027", "13-10-2027", "BY TRANSFER-UPI/CR/2/B", "/", 1, None, 4642, 998315.41],  # 13 Oct 2026
             ["14-10-2026", "14-10-2026", "BY TRANSFER-UPI/CR/3/C", "/", 1, None, 50, 998365.41]]
    [statement] = read_statements(_workbook({"SBI-6554": rows}), "SBI-6554.xlsx", since=date(2026, 9, 1),
                                  today=date(2026, 12, 19))
    assert [t.txn_date for t in statement.transactions] == [date(2026, 10, 12), date(2026, 10, 13),
                                                            date(2026, 10, 14)]
    assert statement.account_number == "41318716554"  # printed, leading zeros dropped
    assert (statement.period_from, statement.period_to) == (date(2026, 10, 12), date(2026, 10, 14))
    assert any("before 01 Sep 2026" in n for n in statement.notes)


def test_newest_first_statements_are_read_the_other_way_round() -> None:
    from audit_core.bank_statement_parsers import read_statements
    rows = [SBI_HEADER,
            ["14-10-2026", "14-10-2026", "C", "/", 1, None, 50, 300.0],
            [date(2026, 3, 10), date(2026, 3, 10), "B", "/", 1, None, 100, 250.0],  # 10 Mar or 3 Oct
            ["25-09-2026", "25-09-2026", "A", "/", 1, None, 150, 150.0]]
    [statement] = read_statements(_workbook({"x": rows}), "SBI-1234.xlsx", today=date(2026, 12, 19))
    assert [t.txn_date for t in statement.transactions] == [date(2026, 10, 14), date(2026, 10, 3), date(2026, 9, 25)]


def test_an_account_is_named_by_its_file_or_left_for_the_uploader() -> None:
    from audit_core.bank_statement_parsers import read_statements
    rows = [SBI_HEADER, ["14-10-2026", "14-10-2026", "C", "/", 1, None, 50, 300.0]]
    data = _workbook({"x": rows})
    assert read_statements(data, "HDFC-44.xlsx")[0].account_number == "HDFC-44"
    assert read_statements(data, "utkal_SBI-6050.xlsx")[0].bank_name == "State Bank of India"
    assert read_statements(data, "statement.xlsx")[0].account_number is None


def test_one_account_named_two_ways_is_one_account() -> None:
    from audit_core.uc03_p2_bank_statements import same_account
    assert same_account("SBI-6554", ["41318716554", "41318387493"]) == "41318716554"
    assert same_account("41318716554", ["SBI-6554", "SBI-7493"]) == "SBI-6554"
    assert same_account("SBI-788", ["41318716554"]) == "SBI-788"
    assert same_account("SBI-44", ["HDFC-44"]) == "SBI-44"  # two digits do not tie accounts
