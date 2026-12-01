"""uc03_account_statement.py -- the dealer's account statement as the source of
truth for a Project's Deal.

MAHINDRA ORISSA: THE ACCOUNT STATEMENT IS THE SOURCE OF TRUTH (product owner,
2026-10-25). For a Project whose ``deal_source_policy`` is ``ACCOUNT_STATEMENT``
(see uc03_deal_source_policy) the Deal's billed figures -- ex-showroom, TCS,
insurance, registration, accessories, RSA, extended warranty, FASTag and the
discounts given -- come from the account statement the dealer fills in at
delivery, not from the invoice. The invoice logic everywhere else is unchanged
and still runs for every other Project; for this one the invoices are withheld
from the Deal (the documents and what was read from them stay on file as
evidence) and a journey with no account statement shows no billed figures.

The account statement is filed by Document Intelligence as ``customer_ledger``.
Three handwritten layouts exist and one computer layout:

  * "ACCOUNTS STATEMENT" (Aditya)       EX-SHOW ROOM PRICE OF VEHICLE, TCS ON INVOICE,
                                        INSURANCE COST, ... BOOKING AMOUNT, FINANCER AMOUNT
  * "VEHICLE ACCOUNT STATEMENT" (Utkal) Vehicle cost, TCS, Insurance amount, Registration, ...
                                        Scheme / Corporate / Other discount, Finance D/O, MR No.
  * "Account Statement" (Shivnath)      Ex Showroom, Registration, Insurance, RSA, Accessories,
                                        TCS, Fast Tag ... Cash / Online transfer / Bank DO
  * a Tally ledger or ERP printout      voucher postings with a running balance. NOT an account
                                        statement: it carries one net vehicle posting, no ex-showroom
                                        and no TCS. It is only used to VALIDATE the statement.

Reading is by label, deterministic, and never guesses: a label that names two
things ("SHIELD WARANTY TCS"), a charge that two lines give different amounts
for, or a label the table below does not know, is reported as unmapped and
leaves that line blank rather than putting a figure on the wrong line. The
working a dealer writes beside a label ("ACCESSORIES 6691 - 5000 FREE") is
read only when it agrees with the amount printed on that line.

Tally validation: when a Tally ledger and a statement are both on file for one
Journey, the Tally's vehicle posting, finance D/O and insurance posting must
agree with the statement; a deviation raises a CRITICAL task.

THE COST SHEET (product owner, 2026-10-28). This Project calls the account
statement the NDC. "Depending upon which is available cost sheet or NDC you can
pick any one": a Journey with no NDC takes its billed figures from the cost
sheet instead (the Deal shows them as the cost sheet's). "If both are available
do value check and if any difference raise a consolidated task of high
priority" -- information only, the PC closes it with a comment
(COST_SHEET_NDC_DIFFERENCE). A difference is more than Rs 100 on a line both
documents print.
"""
from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import Connection, text

from audit_core import job_reads
from audit_core.uc03_deal_source_policy import (
    ACCOUNT_STATEMENT_TYPE,
    INVOICE_SOURCE_TYPES,
    account_statement_is_source_of_truth,
)

logger = structlog.get_logger(__name__)

KIND_FORM = "FORM"
KIND_TALLY = "TALLY"
KIND_ERP = "ERP_PRINTOUT"
KIND_UNKNOWN = "UNKNOWN"

ORIGIN = "ACCOUNT_STATEMENT"
TOLERANCE = Decimal(100)  # the product owner's price tolerance

NO_EX_SHOWROOM_TASK = "ACCOUNT_STATEMENT_NO_EX_SHOWROOM"
TALLY_DEVIATION_TASK = "ACCOUNT_STATEMENT_TALLY_DEVIATION"
COST_SHEET_DIFFERENCE_TASK = "COST_SHEET_NDC_DIFFERENCE"
COST_SHEET_TYPE = "cost_sheet"

_WS = re.compile(r"\s+")


_LESS = re.compile(r"^LESS:?\s*")
_IF_APPLICABLE = re.compile(r"\s*\(IF ?APPLICABLE\)")
_CLOSING_RULE = re.compile(r"(?<=[A-Z.])\s*[-:]+$")


def _label(value: Any) -> str:
    """Upper-case, one space between words, without the form's own decoration
    ("LESS:", "(IF APPLICABLE)", the "**" on the cash discount)."""
    text_ = _WS.sub(" ", re.sub(r"\*+", "", str(value or "").upper())).strip()
    # a dash or colon closing a word is the form's ruling ("REGISTRATION IN
    # HOUSE-"), not an amount's "/-"
    return _CLOSING_RULE.sub("", _WS.sub(" ", _IF_APPLICABLE.sub("", _LESS.sub("", text_))).strip())


def _amount(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        # handwritten amounts are closed with "/-" or "/=" ("20,45,867/-")
        return Decimal(re.sub(r"\s*/\s*[-=]*\s*$", "", str(value).replace(",", "").strip()))
    except (InvalidOperation, ValueError):
        return None


# A value DI wrote as bare words where a number belongs ("credit_amount": No confidence,
# "debit_amount": NOT Taken): not JSON, so the whole statement failed to parse and none of
# its rows was read (2026-11-12: UTK-SR-261106-002, UTK-SU-261019-001, UTK-SU-261020-004 --
# each prints its "Vehicle cost" row). The bare words mean "no figure": null.
_BARE_VALUE = re.compile(r'(":\s*)(?!(?:true|false|null|None|True|False)\b)([A-Za-z][A-Za-z ./\-]*?)(\s*[,}\]])')


def line_rows(value: Any) -> list[dict[str, Any]]:
    """The statement's line items as a list of dicts, whatever shape DI stored
    them in (JSON, or the Python repr older extractions left behind). A row's
    value written as bare words is read as no figure, so one such value does
    not lose the whole statement."""
    raw = value
    if isinstance(raw, str):
        for text_value in (raw, _BARE_VALUE.sub(r"\1null\3", raw)):
            try:
                raw = json.loads(text_value)
                break
            except (ValueError, TypeError):
                try:
                    raw = ast.literal_eval(text_value.replace(": null", ": None"))
                    break
                except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
                    continue
        else:
            return _salvaged_rows(raw)
    return [row for row in raw if isinstance(row, dict)] if isinstance(raw, list) else []


_ROW_OBJECT = re.compile(r"\{[^{}]*\}")
_ROW_AMOUNT = re.compile(r'"(debit_amount|credit_amount)"\s*:\s*"?(-?\d[\d,]*(?:\.\d+)?)')
_ROW_LABEL = re.compile(r'"particulars_raw"\s*:\s*"(.*?)"?\s*(?:"[a-z_]+"\s*:|\}$)', re.DOTALL)


def _salvaged_rows(raw: str) -> list[dict[str, Any]]:
    """The rows of a statement whose text is not a valid list as a whole, read one row at
    a time. One broken row (UTK-PP-261023-007, 2026-11-12: a corrected row written as
    ``{"particulars_raw": ",other charges "debit_amount": 6000}``) lost every row of the
    NDC, its "Vehicle cost" included. A row that parses is taken as it is; from a broken
    one the label and its amount are still read; a row that gives neither is left out."""
    rows: list[dict[str, Any]] = []
    for piece in _ROW_OBJECT.findall(raw):
        for text_value in (piece, _BARE_VALUE.sub(r"\1null\3", piece)):
            try:
                row = json.loads(text_value)
            except (ValueError, TypeError):
                continue
            if isinstance(row, dict):
                rows.append(row)
            break
        else:
            amounts = {key: float(value.replace(",", "")) for key, value in _ROW_AMOUNT.findall(piece)}
            label = _ROW_LABEL.search(piece)
            name = label.group(1).strip(" ,\"") if label else ""
            if amounts and name:
                rows.append({"particulars_raw": name, **{k: int(v) if v == int(v) else v for k, v in amounts.items()}})
    return rows


# ── the mapping ──────────────────────────────────────────────────────────────
# Each pattern is matched against the WHOLE normalised label. A label that
# carries a second item ("FASTAG CHARGESRSA", "HANDLING CHARGES TCS") is never
# read as the first item: the handwritten word decides (_charge_noted_on).
_VLTD = r"V\.?L\.?T\.?D\.?"
# Other charges: the Deal has one line for them, but each printed row is a
# charge of its own, so two rows add up (a permit and a tracking device on one
# statement, 2026-11-02); the same row given two amounts is a conflict. The
# vehicle location tracking device ("VLTD", "VLTD COD") and the workshop billing
# ("WORKSHOP BILLING AMOUNT COD") have no line of their own
# (product owner 2026-11-02).
_OTHER_CHARGES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (item, re.compile(pattern)) for item, pattern in (
        # the Offer Letter's permit row carries handwritten words ("PERMIT Add Basic")
        ("PERMIT", r"PERMIT( CHARGES)?( .*)?"),
        ("IF_ANY_OTHERS", r"IF ANY OTHERS?"),
        ("MISC", r"MISC( \(IF ANY\))?"),
        ("VLTD", rf"{_VLTD}( COD)?"),
        ("WORKSHOP_BILLING", r"WORKSHOP BILLING( AMOUNT)?( COD)?"),
        # The Offer Letter / Payment Details form (2026-11-03): rows of their
        # own beside RTO, a fancy number and a coating.
        ("TEMP_REGISTRATION", r"TEMPORARY REGISTRATION"),
        ("RTO_CHOICE", r"RTO CHOICE( NO\.?)?"),
        ("3M", r"3M"),
        # Rows of the Utkal / Shivnath forms (all journeys, 2026-11-04): the
        # home delivery, a choice (fancy) number.
        ("HOME_DELIVERY", r"HOME (DLY\.?|DELIVERY)( CHARGES?)?"),
        ("CHOICE_NUMBER", r"CH(OICE)? (NO\.?|NUMBER)( A/C)?|FANCY( NO\.?| NUMBER)?"),
        # The certificate of deposit bought for a scrappage, written in the RSA
        # or the "If any others" row ("RSA COD" 20,700, "IF ANY OTHERS DigiELV"
        # 24,143, read also "D141 LV", "Digilence"): an other charge, the
        # statement's net value adding up only with it (product owner 2026-11-04).
        ("SCRAPPAGE_COD", r"(RSA|IF ANY OTHERS?) (CO[DP]|DIGI ?E ?LV|D141 LV|DIGILENCE)"),
        ("OTHERS", r"OTHERS( .*)?"),
    )
)
_CHARGES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (key, re.compile(pattern)) for key, pattern in (
        # "EX SHOWROOM (1-2)": the Offer Letter / Payment Details form prints
        # the vehicle price less its scheme on this row (2026-11-03).
        # Also "EX SHOWROOM BILLING PRICE", "EX-SHOWROOM PRICE (1-2)", "EX.
        # SHOWROOM PRICE (INCLUSIVE OF __ KW CHARGER COST)" (2026-11-04).
        ("ex_showroom_price",
         r"EX[-. ]*SHOW ?ROOM( BILLING)?( PRICE)?( OF VEHICLE)?( ?\( ?1 ?- ?2 ?\))?( \(INCLUSIVE OF .*\))?|VEHICLE COST"),
        # The Utkal form prints its TCS row as "W/s billing TCS (1%)"; read also
        # as "W/S BILLING", "W/S BILLING TCS(1%)" and "W/S BILLING TU (1%)", and
        # every amount on it is 1% of the sale (five live statements, 2026-11-02).
        # "T-U" is the handwritten TCS too: "HANDLING CHARGES T-U" 10,400 on the
        # copy whose twin prints "TCS" 10,445 on a 10,44,500 vehicle (2026-11-04).
        ("tcs_amount", (r"TCS( ON INVOICE| TAX COLLECTION AT SOURCE( \(IF ANY\))?)?( \d+(\.\d+)? ?%)?|"
                        r"W/S BILLING( TCS| TU)? ?(\( ?1 ?%\)|1 ?%)?|T-U")),
        ("insurance_amount", r"INSURANCE( AMOUNT| COST| IN HOUSE)?( \((NORMAL|NIL DEP)\))?"),
        # "RTO BH" / "RTO (BH Series)": the Offer Letter's RTO row for a BH-series number (2026-11-03).
        ("registration_charges",
         (r"REGISTRATION( COST| CHARGES| IN HOUSE)?( BH| \(BH\)| RTO)?|ONLINE RTO|RTO CHARGES.*|RTO( \(?BH( SERIES)?\)?)?|"
          r"ROAD TAX")),
        # The Offer Letter's "Others" row with "FT" / "Fastag" written on it is
        # the FASTag (2026-11-03), so it is matched before the other charges.
        ("fastag_amount", r"(OTHERS )?(FAST[ -]?T?T?AGE?( CHARGES)?|FT)"),
        ("other_charges", "|".join(f"(?:{p.pattern})" for _, p in _OTHER_CHARGES)),
        ("accessories_cost", r"(PAID )?ACCESSOR(IES|Y)|SALE OF ACCESSORIES"),
        # Not "RSA COD" / "RSA COP": their amounts are the certificate of
        # deposit bought for a scrappage (Rs 20,700 / 24,143 against an RSA of
        # Rs 2,021 on live statements, 2026-11-02), written in the RSA row: an
        # other charge (SCRAPPAGE_COD).
        ("rsa_amount", r"(RSA|ROAD SIDE ASSISTANCE)( 1 ?(YEAR|YR))?"),
        ("additional_warranty_amount",
         (r"((SHIELD|SHEILD|EXTENDED|EXT\.?) WARR?[AE]NT(Y|IES)?( \(\d(ST|ND|RD|TH)( ?[-+&] ?\d(ST|ND|RD|TH))? ?(YR|YEAR)S?\))?"
          r"|SHIELD|SHEILD)")),
        ("service_package_amount", r"SERVICE PACK(AGE)?"),
        ("handling_charges", r"HANDLING CHARGES?"),
    )
)
# The canonical keys of the benefits the statement gives as a line of their
# own (uc03_masters_alignment): free accessories, and the scrappage bonus of
# the dealer or of the certificate of deposit.
FREE_ACCESSORIES_KEY = "ACCESSORIES_KIT"
_ACCESSORIES_FREE = re.compile(r"ACCESSORIES ?\(?FREE\)?")
_ADDED_KIT = re.compile(r"\bKIT\b|ACCESSOR")
SCRAPPAGE_DEALER_KEY = "SCRAPPAGE_BONUS_DEALER"
SCRAPPAGE_COD_KEY = "SCRAPPAGE_BONUS_COD"
# Discounts, to the canonical discount keys the Deal already uses
# (uc03_masters_alignment: consumer offer -> CASH_DISCOUNT, the dealer's own
# cash discount -> ADDITIONAL_DISCOUNT). The statement's figures are the final
# amounts given; no GST is added to them.
_DISCOUNTS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (key, re.compile(pattern)) for key, pattern in (
        # "CONSUMER DISCOUNT" too (2026-11-29: left unmapped, the file held for it)
        ("CASH_DISCOUNT", r"(SCHEME DISCOUNT|CONSUMER OFFER|CONSUMER SCHEME|CONSUMER DISCOUNT)( .*)?"),
        ("CORPORATE_PRIVILEGE", r"CORPORATE (DISCOUNT|OFFER)( .*)?"),
        # "EXCHANGE CLAIM" is the exchange bonus (product owner 2026-10-29, the
        # Aditya form; written "EXCHANNGE CLAIM" on it, and read "EXCHANNG
        # CLAIM"); "EXCHANGE LOYALITY" is the loyalty bonus misspelt.
        # "EXCHANGE LOYALLY BONUS" too (2026-11-05, the rows against the printed totals).
        ("EXCHANGE_BONUS", r"EXCHAN+GE? ?[ /] ?(LOYAL(I?TY|LY)|BONUS|CLAIM)( .*)?"),
        # "DEALER DISCOUNT" is the dealer's own too (2026-11-29: left unmapped)
        ("ADDITIONAL_DISCOUNT", r"(OTHER DISCOUNT( ?\(IF ANY\))?|CASH DISCOUNT|ADDITIONAL DISCOUNT|DEALER DISCOUNT)( .*)?"),
    )
)
# The rows of the statement's own discount box ("Less: Discount", "Discount Details"). The box's
# heading says they are discounts, so the dealer names each by one word; and a row of the box is
# never a charge, whatever its word.
#
# Product owner 2026-12-01 ("discount 18000 and 5000 are coming ... total discount is showing only
# 18000", "excess amount not shown"). Live, the "Account Statement" form whose Discount Details
# box prints the rows Scheme, Insurance, Exchange Bonus, Loyalty, Other, Extended warranty,
# Accessory, MR and Total (the pages of both bookings were looked at, 1 Dec 2026):
# UTK-RM-261030-007's box reads "Scheme 18,000 / Other 7,000" and UTK-RM-261030-009's "Scheme
# 18,000 / Accessory 5,000 / Total 23,000". Only the long names were known ("Scheme Discount",
# "Other Discount (if any)" on the Vehicle Account Statement), so "Scheme" and "Other" were both counted as
# the statement's other discount -- one line of Rs 25,000 with no entitlement to judge it by, so
# no excess was shown -- and "Accessory" was read as the accessories charge: two amounts for one
# charge, so the Rs 5,140 of accessories and the Rs 5,000 given against them both left the Deal.
# A box row that repeats a named row of the form ("Scheme" beside "Scheme Discount", the same
# amount) was counted a second time as the other discount. 79 NDC copies on 78 bookings read
# differently for it on that day; against their own printed discount total 14 more of them add
# up and none stops adding up.
_BOXED_DISCOUNTS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (key, re.compile(pattern)) for key, pattern in (
        ("CASH_DISCOUNT", r"SCHEME"),
        ("ADDITIONAL_DISCOUNT", r"OTHER"),
        ("CORPORATE_PRIVILEGE", r"CORPORATE"),
        (FREE_ACCESSORIES_KEY, r"ACCESSOR(Y|IES)"),
    )
)


def discount_named(label: str, *, boxed: bool = False) -> str | None:
    """The benefit a discount row names; ``boxed`` for a row of the statement's discount box,
    which may name it by one word. None when no benefit type has the name."""
    named = next((key for key, pattern in _DISCOUNTS if pattern.fullmatch(label)), None)
    if named is None and boxed:
        named = next((key for key, pattern in _BOXED_DISCOUNTS if pattern.fullmatch(label)), None)
    return named


# Aditya's form prints "Cash" among its payment rows, and the dealer writes on the row what it
# is. Written as a benefit it is not money received (live 2026-11-29, the rows read as payments
# across 1,231 NDCs: "Cash Bonus" 2, "Cash CR Note" 1, "Cash Dealer Discount" 1, "Cash Cash
# Discount" 1, "Cash Loyalty" 1 -- each then asked for as a payment receipt that cannot exist, and
# two of them the exact shortfall of the money against the NDC). A discount named on the row is
# the dealer's own cash discount; a bonus, a loyalty or a credit note is a benefit whose type the
# row does not say, counted as the statement's other discount (as the discount box's unnamed
# rows are). Any other word on the row ("Cash PhonePe", "Cash deposit to bank", "Cash shortage")
# leaves it what it was.
_CASH_ROW = re.compile(r"CASH\b[ (:./-]*(?P<written>.+)")
_WRITTEN_DISCOUNT = re.compile(r"\bDISC(OUNT)?\b")
_WRITTEN_BENEFIT = re.compile(r"\b(BONUS|BONOUS|LOYALI?TY|CR\.? ?NOTE|CREDIT ?NOTE)\b")


def _cash_row_benefit(label: str) -> str | None:
    """The benefit a "Cash" payment row is written as: the discount type, or None when the row
    is money (or anything else)."""
    row = _CASH_ROW.fullmatch(label)
    if row is None:
        return None
    written = row["written"].strip(" ()")
    named = next((key for key, pattern in _DISCOUNTS if pattern.fullmatch(written)), None)
    if named is not None:
        return named  # the benefit named in full: "Cash (Exchange Bonus)", "Cash Dealer Discount"
    if _WRITTEN_DISCOUNT.search(written):
        return "ADDITIONAL_DISCOUNT"
    return "OTHER_SCHEME" if _WRITTEN_BENEFIT.search(written) else None
# The total the statement prints for what the customer owes (product owner,
# 2026-10-26: every dealer's statement has one): "Net Value" (Aditya, Shivnath),
# "NET RECEIVABLE (A+B)" (Utkal) -- and "Final price", which he also named.
_CHARGER_ADJUSTMENT = re.compile(r".*\bCHARGER\b.*\bSTOCK ?IN\b.*|.*\bSTOCK ?IN\b.*\bCHARGER\b.*")
_PRINTED_TOTAL = re.compile(r"(NET VALUE|FINAL PRICE|NET RECEIVABLE( \(A ?\+ ?B\))?|ON ?ROAD PRICE)( .*)?")
# The form's own summary rows: figures the dealer wrote from the rows above
# them, never a charge or a receipt, so they are not "unmapped" and are not
# read as one. (The net value is read separately, above.)
# The Offer Letter's "VEHICLE PRICE" and "SCHEME" rows ("Scheme of Month" on
# another branch's form): the Ex Showroom (1-2) row is their difference. The
# vehicle price is the ex-showroom price and the scheme a benefit on it
# (_price_and_scheme), whether or not the dealer wrote the Ex Showroom row
# (SHI-SS-261027-024, 2026-11-03: only the vehicle price, Rs 19,28,561).
_VEHICLE_PRICE = re.compile(r"VEHICLE PRICE")
# also read "SCH" / "SCHME" (2026-11-04)
_SCHEME_ROW = re.compile(r"SCH(E?ME?)?( OF (THE )?MONTH)?( ?\(-\))?")
_SUMMARY = re.compile(
    r"GROSS VALUE|DISCOUNT|TOTAL( COST| RECEIPTS?| \(A\))?|NET AMOUNT RECEIVED( \(E\))?|"
    r"SHORT ?/ ?EXCESS|BALANCE ?(EXCESS ?/ ?SHORTAGE)?( \(C-E\))?|DUE|"
    # The Offer Letter / Payment Details form's working rows (2026-11-03): the
    # vehicle price and its scheme (the Ex Showroom (1-2) row is their
    # difference), its sub-totals, the finance plan, the final payment.
    # (with the form's numbering or a note after them: "BALANCE PAYMENT (11-24)",
    # "1ST EMI DP", "FINANCE FEES D.P.", 2026-11-05)
    r"VEHICLE PRICE|SCHEME|BALANCE PAYMENT( .*)?|SUB ?TOTAL.*|DOWN ?PAYMENT.*|1ST EMI( .*)?|FINANCE FEES( .*)?|"
    r"MISC PAYMENT|FINAL PAYMENT( \([\d+ ]+\))?"  # "FINAL PAYMENT (20+21+22+23)", Shivnath 2026-11-22
)
# The old vehicle's value (product owner 2026-10-29): Aditya's form deducts
# "LESS: EXCHANGED VEHICLE" in section A, before the net receivable. It is the
# customer paying with the old vehicle -- not a discount and not the exchange
# bonus (that is "EXCHANGE CLAIM") -- and, being already netted off the net
# receivable, not one of the statement's received lines either.
_OLD_VEHICLE = re.compile(r"EXCHANGED? VEHICLE( VALUE| AMT| AMOUNT)?\.?")  # "EXCHANGE VEHICLE AMT." (2026-11-22)
# Utkal's "Exchange Value", in the payment column and counted in its Total
# Receipt (2026-11-05: UTK-BP-261104-002 Rs 6,70,000, left unread), is the
# old vehicle taken in kind, as the Shivnath form's "Trade in value".
_TRADE_IN = re.compile(r"(TRADE IN|EXCHANGE) VALUE( .*)?")
# Scrappage is a Deal line of its own (product owner 2026-11-02): the row that
# names the scrappage bonus is the benefit -- the certificate of deposit's
# when it says COD, else the dealer's. The handwriting reading spells the word
# "SCORPIGE". A row that names the scrappage but no bonus is not read as one:
# the certificate of deposit bought for the scrappage is written that way
# among the charges ("Scorpige" 29,143 beside "Scorpige Bonus" 20,000, whose
# printed net value only adds up with the 29,143 charged).
_SCRAPPAGE = re.compile(r".*\bSC(RA|OR|AR|RO)P+[AIE]?GE\b.*")
_SCRAPPAGE_BONUS = re.compile(r".*\b(BONUS|BONOUS|BENEFIT|DISCOUNT|INCENTIVE|CLAIM)\b.*")
_COD = re.compile(r".*(\bCOD\b|\bC\.O\.D\b|CERTIFICATE OF DEPOSIT).*")
# Lines that are what the customer paid, not what was billed. The finance D/O
# is also read run into what follows it ("FINANCE D/OMMFSL", "FINANCE
# D/O-1963"), as "FINANCE D/P", as the bank's money receipt ("FINANCE HDFC MR
# NO. PLSM/1066") or as "FINANCE" alone (product owner 2026-11-02).
_FINANCER = re.compile(
    r"FINANCER? AMOUNT( .*)?|BANK DO( .*)?|"
    # "FINANCE D/D" (the financer's demand draft) and "FINANCE B/O" too (2026-11-04)
    r"FINANCE( D/?O( .*)?| D/O\S.*| D/[PD]( .*)?| B/O( .*)?| [A-Z][A-Z&.]*( [A-Z][A-Z&.]*)* MR NO\.?.*)?"
)
_RECEIPT = re.compile(
    r"(BOOKING AMOUNT|DEPOSITED INTO BANK|CASH|CHEQUE|ONLINE TRANSFER|TRADE IN VALUE|EXCHANGE VALUE|CASH SHORTAGE|"
    r"MR NO\.?.*|PAYMENT A/C DETAILS|REFUND|RECEIPT)( .*)?"
)
_FORM_MARKERS = tuple(re.compile(p) for p in (
    r"(EX[-. ]*SHOW ?ROOM|VEHICLE COST)", r"FINANCER AMOUNT", r"DEPOSITED INTO BANK", r"BOOKING AMOUNT",
    r"FINANCE D/?O", r"MR NO", r"PAYMENT A/C", r"SCHEME DISCOUNT", r"OTHER DISCOUNT", r"CORPORATE DISCOUNT",
    r"BANK DO", r"TRADE IN VALUE", r"ONLINE TRANSFER", r"OFFER LETTER", r"ON ?ROAD PRICE", r"FINANCE AMOUNT",
))
_ERP_TOTALS = re.compile(r"(TOTAL|NET) VEHICLE COST")

# Handwritten working beside a charge (product owner 2026-11-02), read only
# when it agrees with the amount printed on the line:
#   * terms that add up to it: "ACCESSORIES (19215 + 3339)", "V.L.T.D + FITNESS
#     = 14,000+1,000", or the amount written again: "RSA 2021";
#   * free accessories taken off the accessories' value: "ACCESSORIES 6691 -
#     5000 FREE", "ACCESSORIES 20785 - SCHEME 20000/-", "ACCESSORIES 5255 - 5000
#     = 255". The amount printed is what is left to pay (the statement's net
#     value adds up with it); the accessories are billed at their value and the
#     free part is the free-accessories benefit. The free part is the term
#     marked FREE / SCHEME, else the one taken off.
# Working that does not agree ("ACCESSORIES 5000(FREE)" against 5,153,
# "ACCESSORIES SCHEME 5000 TRUE" against 112) leaves the line unmapped.
_WORKING_ITEMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("accessories_cost", re.compile(r"ACCESSORIES")),
    ("rsa_amount", re.compile(r"(MISC( \(IF ANY\))? )?RSA")),
    ("other_charges", re.compile(rf"{_VLTD}( ?\+ ?FITNESS)?")),
)
_WORKING = re.compile(r"(?P<item>.+?)(?: ?=)? (?P<working>(?:\(|FREE |SCHEME )?\d.*)")
_NUMBER = r"\d[\d,]*(?:\.\d+)?"
_PLAIN_TERM = re.compile(rf"(?P<n>{_NUMBER})")
_FREE_TERM = re.compile(rf"(?:(?P<before>FREE|SCHEME) )?(?P<n>{_NUMBER})(?: ?(?P<after>FREE|\(FREE\)))?")


def _figure(text_: str) -> Decimal:
    return Decimal(text_.replace(",", ""))


THIRD_PARTY_ACCESSORIES_KEY = "non_genuine_accessories_amount"
_THIRD_PARTY = re.compile(r"\b(3 ?(RD)? ?PARTY|THIRD ?PARTY|NON[- ]?GENUINE)\b")
_NOT_A_NOTE = frozenset({"FREE", "FOC", "SCHEME"})
_NOTE_NUMBER_BELOW = Decimal(100)


def _is_note(working: str) -> bool:
    """What follows the item is a note, not a sum to check: words, and only
    small numbers -- a charger's kW, years of cover, a count ("7.2 CHARGER",
    "(2YR)", "4 YRS", "3 PARTY", "(01) PMT"). An amount of 100 or more, or a
    word that says it was given (FREE, FOC, SCHEME), keeps it a working."""
    words = re.findall(r"[A-Z]{2,}", working)
    numbers = re.findall(r"\d[\d,]*(?:\.\d+)?", working)
    return (bool(words) and not any(w in _NOT_A_NOTE for w in words)
            and all(_figure(n) < _NOTE_NUMBER_BELOW for n in numbers))


# ── rows written FREE (product owner 2026-11-22) ─────────────────────────────
# "where ever free word is coming, pls raise it in system remark and also make
# it visible in deal and audit summary corresponding item". Live, 60 such rows
# were left out of the Deal ("ACCESSORIES FREE 5K" 140, "ACCESSORIES 5000
# (FREE)" 5,153, "RSA Free" 5,000, "EXTENDED WARRANTY FREE", "FAST TAG FREE").
#   * Accessories charged (a debit), as the working "5140-5000 FREE" already
#     reads: the amount printed is what is left to pay and the figure written
#     FREE is the free-accessories benefit, so the accessories are billed at
#     the two together. The free figure equal to the amount is the Offer
#     Letter's "ACCESSORIES Free" (billed at its value, the same value free).
#     No figure written: the accessories as charged, FREE noted.
#   * Extended warranty, RSA, FASTag charged: the line as charged, FREE noted
#     (no benefit is assumed), beside any other row of the same charge
#     ("RSA Free" 5,000 and "RSA" 140 are RSA Rs 5,140).
#   * Written FREE on the credit side or as a minus (Shivnath's "Extended
#     Warranty Free" -60,000, left out of its own "On Road Price"): a note,
#     neither charged nor a benefit.
# Several figures that do not make a working, or a row PENDING / DUE /
# APPROVAL, stay for a person.
_FREE_WORD = re.compile(r"\b(FREE|FOC|F\.O\.C)\b")
_FREE_ITEMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("accessories_cost", re.compile(r"ACCESSOR(IES|Y)\b")),
    ("extended_warranty_amount", re.compile(r"(EXT(ENDED|\.)? ?WARR?[AE]NTY|EW|4TH (YEAR |YR )?WARRANTY)\b")),
    ("rsa_amount", re.compile(r"(RSA|ROAD ?SIDE( ASSISTANCE)?)\b")),
    ("fastag_amount", re.compile(r"FAST ?T?AG\b")),
)
_FREE_AMOUNT_RATIO = 20
_FREE_UNSETTLED = re.compile(r"\b(PENDING|DUE|APPROVAL|ADJUST)\b")
_FREE_FIGURE = re.compile(r"(?<![\d.])(\d{1,3}(?:[,.]\d{3})+|\d+)(\s?K\b)?")


def _free_figures(label: str) -> list[Decimal]:
    """The figures written on a FREE row, as rupees: "5K" is 5,000, "40.000"
    and "50,000" are thousands."""
    figures: list[Decimal] = []
    for number, thousand in _FREE_FIGURE.findall(label):
        value = Decimal(re.sub(r"[,.]", "", number))
        figures.append(value * 1000 if thousand else value)
    return [f for f in dict.fromkeys(figures) if f >= _NOTE_NUMBER_BELOW]


def free_row(label: str, side: tuple[str, Decimal]) -> dict[str, Any] | None:
    """How a row written FREE is read, or None when it is not one this reads
    (not FREE, no item named, unsettled, or figures that make no sense)."""
    if not _FREE_WORD.search(label) or _FREE_UNSETTLED.search(label):
        return None
    key = next((k for k, pattern in _FREE_ITEMS if pattern.match(label)), None)
    if key is None:
        return None
    direction, amount = side
    figures = _free_figures(label)
    if direction != "DR":
        return {"key": key, "label": label, "amount": amount, "free": amount, "charged": None, "benefit": None}
    if key != "accessories_cost":
        if figures and figures != [amount]:
            return None
        return {"key": key, "label": label, "amount": amount, "free": None, "charged": amount, "benefit": None}
    if not figures:
        # No free amount written ("ACCESSORIES FREE SALE" 5,140): free as the
        # Offer Letter's "ACCESSORIES Free", the Deal taking it up to the kit.
        return {"key": key, "label": label, "amount": amount, "free": None, "charged": amount, "benefit": amount,
                "asValue": True}
    if len(figures) != 1:
        return None
    free = figures[0]
    if amount > free * _FREE_AMOUNT_RATIO:
        return None  # another figure read on the row (ADI-RD-261113-046: "5000 FREE" against Rs 1,56,540)
    value = amount if free == amount else amount + free
    return {"key": key, "label": label, "amount": amount, "free": free, "charged": value, "benefit": free}


# ── misspelt words (product owner 2026-11-22) ────────────────────────────────
# "whereever it is misspelled ... build a logic in the code to handle that and
# apply to the corresponding line item". A row no label reads is read again
# with each misspelt word put right: a word not in the statement's own
# vocabulary, one letter off a known word of five or six letters, two off a
# longer one, and nearer one known word than any other ("ACCESORIES",
# "EXCHANNGGE", "SCHME", "FITNERS", "PERMITT"). The row still has to read as a
# line of its own once corrected; else it is left, as before.
_VOCABULARY = frozenset((
    "ACCESSORIES", "ACCESSORY", "ADDITIONAL", "ASSISTANCE", "BONUS", "BOOKING", "CERTIFICATE", "CHARGES",
    "CHOICE", "CLAIM", "COATING", "CONSUMER", "CORPORATE", "DEPOSITED", "DISCOUNT", "EXCHANGE", "EXCHANGED",
    "EXTENDED", "FASTAG", "FINANCE", "FINANCER", "FITNESS", "GENUINE", "HANDLING", "INSURANCE", "LOYALTY",
    "NUMBER", "OFFER", "OTHERS", "PACKAGE", "PERMIT", "PREMIUM", "PRIVILEGE", "RECEIPT", "REGISTRATION",
    "SCHEME", "SCRAPPAGE", "SERVICE", "SHIELD", "SUPPORT", "TEMPORARY", "VEHICLE", "WARRANTY",
))
# Words written right that look like one of those, never "corrected": seen on
# five or more live statements (2026-11-22), or a word of its own ("BONDS" is
# the scrappage certificate, not the bonus; "CHARGER" is not "CHARGES").
_KNOWN_WORDS = _VOCABULARY | frozenset((
    "ACCOUNT", "ADJUSTMENT", "ALLOWED", "AMOUNT", "ASSISTANT", "BALANCE", "BILLING", "BONDS", "BRANCH",
    "CHARGER", "CHEQUE", "COMMERCIAL", "COMPANY", "CONTRIBUTION", "CUSTOMER", "DEALER", "DELIVERY",
    "DETAILS", "DOWNPAYMENT", "EXPENSES", "EXTRA", "FINAL", "FINANCIAL", "FITTED", "GENERAL", "GOVERNER",
    "HOUSE", "INVOICE", "JOURNAL", "LABOUR", "LIMITED", "LOCAL", "MACHINE", "MONEY", "MONTH", "MOTORS",
    "NONGST", "NORMAL", "ONLINE", "ONROAD", "OTHER", "PARTS", "PARTY", "PAYABLE", "PAYMENT", "PENDING",
    "PERSONAL", "PHONE", "POLICY", "PRICE", "PRIVATE", "PROMOTION", "PROVISION", "PURCHASE", "RECEIPTS",
    "RECEIVED", "REFUND", "ROUND", "ROUNDING", "SALES", "SERIES", "SERVICES", "SHIFTING", "SHOWROOM",
    "SPARE", "SPECIAL", "SPEED", "STATE", "TOTAL", "TRANSFER", "VALUE", "WELCOME", "WORKSHOP",
))


def _edits(a: str, b: str) -> int:
    """Optimal string alignment distance (a swap of two letters is one)."""
    rows = [list(range(len(b) + 1))]
    for i, ca in enumerate(a, 1):
        row = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            row[j] = min(rows[-1][j] + 1, row[j - 1] + 1, rows[-1][j - 1] + (ca != cb))
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                row[j] = min(row[j], rows[-2][j - 2] + 1)
        rows.append(row)
    return rows[-1][-1]


def spelled_right(label: str) -> str:
    """The label with each misspelt word put right, as above (unchanged when
    there is none)."""
    def fix(match: re.Match[str]) -> str:
        word = match.group(0)
        if len(word) < 5 or word in _KNOWN_WORDS:
            return word
        limit = 1 if len(word) <= 6 else 2
        near = sorted((_edits(word, known), known) for known in _VOCABULARY
                      if abs(len(known) - len(word)) <= limit)
        if not near or near[0][0] > limit:
            return word
        tied = [known for distance, known in near if distance == near[0][0]]
        # A word and its own -D form tied ("EXCHANNGER": EXCHANGE, EXCHANGED):
        # the word itself; any other tie is too close to call.
        if len(tied) > 1 and not all(t.startswith(min(tied, key=len)) for t in tied):
            return word
        return min(tied, key=len)
    return re.sub(r"[A-Z]+", fix, label)


def read_working(working: str, amount: Decimal) -> tuple[Decimal, Decimal] | None:
    """What a line's handwritten working gives -- (the value billed, the free
    part) -- when it agrees with the amount printed on the line; None when it
    does not, or is not working this reads."""
    body = re.sub(r"/[-=]+", "", working).strip()
    left, equals, right = body.partition("=")
    if equals and (_PLAIN_TERM.fullmatch(right.strip()) is None or _figure(right.strip()) != amount):
        return None
    left = left.strip()
    if left.startswith("(") and left.endswith(")"):
        left = left[1:-1].strip()
    if "+" in left and "-" not in left:
        terms = [_PLAIN_TERM.fullmatch(t.strip()) for t in left.split("+")]
        if any(t is None for t in terms) or sum((_figure(t["n"]) for t in terms if t), Decimal(0)) != amount:
            return None
        return amount, Decimal(0)
    if "-" in left and "+" not in left:
        parts = [_FREE_TERM.fullmatch(t.strip()) for t in left.split("-")]
        if len(parts) != 2 or parts[0] is None or parts[1] is None:
            return None
        marked = [bool(p["before"] or p["after"]) for p in parts]
        if all(marked):
            return None
        free_at = marked.index(True) if any(marked) else 1
        free, value = _figure(parts[free_at]["n"]), _figure(parts[1 - free_at]["n"])
        if free <= 0 or value - free != amount:
            return None
        return value, free
    single = _PLAIN_TERM.fullmatch(left)
    if single is None or _figure(single["n"]) != amount:
        return None
    return amount, Decimal(0)


def statement_kind(lines: list[dict[str, Any]]) -> str:
    """Which kind of ledger document these lines are. A running balance is a
    Tally printout; a TOTAL/NET VEHICLE COST line is the ERP printout (its
    "Ex-Showroom" is before GST, so it is not read as a statement); the form
    is recognised by its own labels."""
    # A form's own "TOTAL (A)" may come back with its figure as a running
    # balance (ADI-BM-261026-003, 2026-10-29); only a posting with one makes a
    # Tally printout.
    labels = [_label(row.get("particulars_raw")) for row in lines]
    # The ERP settlement first: its closing "Amount To Refund" carries its
    # figure as a balance (REBARANI GANTHIA, 2026-10-30), which made it read as
    # a Tally printout. A Tally printout has no TOTAL / NET VEHICLE COST line.
    if any(_ERP_TOTALS.fullmatch(label) for label in labels):
        return KIND_ERP
    # One balance written beside a form's row ("ACCESSORIES" with "bal 5,112",
    # ADI-RD-261102-007, 2026-11-04) is a note on the form, not a Tally
    # printout: that carries its balance on its postings, or its voucher types.
    balances = sum(1 for row in lines
                   if row.get("running_balance") and not _SUMMARY.fullmatch(_label(row.get("particulars_raw"))))
    if balances >= 2 or (balances and any(row.get("voucher_type") for row in lines)):
        return KIND_TALLY
    if any(marker.match(label) for label in labels for marker in _FORM_MARKERS):
        return KIND_FORM
    return KIND_UNKNOWN


@dataclass
class StatementRead:
    kind: str
    components: dict[str, Decimal] = field(default_factory=dict)
    discounts: dict[str, Decimal] = field(default_factory=dict)
    financer: Decimal | None = None
    receipts: Decimal = Decimal(0)
    # the old vehicle's value the statement deducts ("LESS: EXCHANGED VEHICLE")
    old_vehicle_value: Decimal | None = None
    # the "Net value" / "Final price" the statement prints, when it has one
    printed_total: Decimal | None = None
    # money paid back or adjusted against the customer (ERP settlement's
    # "Payment Refund to Customer/Other Adjustment" postings)
    refunds: Decimal = Decimal(0)
    # lines left blank on purpose, with why
    unmapped: list[dict[str, Any]] = field(default_factory=list)
    # the same lines as figures: (side "DR" / "CR", amount) of each row the
    # reader took into no line. The row is still on the page, and the dealer's
    # printed totals may count it (uc03_statement_totals).
    left_out: list[tuple[str, Decimal]] = field(default_factory=list)
    # the customer's money received, line by line (not the finance D/O nor
    # the old vehicle taken in kind): (row, amount)
    received: list[tuple[dict[str, Any], Decimal]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    # rows to be checked by hand (FASTAG_VERIFY_TASK): {"label", "amount", "why"}
    verify: list[dict[str, Any]] = field(default_factory=list)
    # rows written FREE (product owner 2026-11-22): {"key", "label", "amount",
    # "free", "side"} -- shown on the Deal and audit summary line and in the
    # system remarks
    free_rows: list[dict[str, Any]] = field(default_factory=list)
    # rows read only once their misspelt words were corrected: {"label", "as"}
    spelled: list[dict[str, str]] = field(default_factory=list)


# A FASTag costs at most Rs 600 (product owner 2026-11-18: "Fasttag cost wont be
# more than Rs 600 ... if some other line item is coming up or being written
# wrong, lets raise manual verification task"). A FASTag row of more carries
# another charge written on it (the certificate of deposit Rs 24,143, a choice
# number, VLTD) or is misread (Rs 10,01,494): it counts as an other charge, so
# the deal's total stays whole, and a person checks the reading. Live
# 2026-11-18: 21 journeys, Rs 13.9 lakh read as FASTag.
FASTAG_MAX = Decimal(600)
FASTAG_VERIFY_TASK = "NDC_FASTAG_ROW_VERIFY"


def _fastag_over_limit(out: StatementRead, label: str, amount: Decimal) -> bool:
    """A FASTag figure above FASTAG_MAX: noted for checking; True when it is."""
    if amount <= FASTAG_MAX:
        return False
    out.verify.append({"label": label, "amount": amount,
                       "why": f"a FASTag costs at most Rs {FASTAG_MAX}: another charge on the FASTag row, or misread"})
    return True


# A label ending in a whole number of three digits or more, on a row whose
# amount column is empty or zero: the number is the row's amount.
_AMOUNT_IN_LABEL = re.compile(r"(?P<label>.*[A-Z%].*?) (?P<amount>[1-9]\d?(?:,\d{2})*,\d{3}|[1-9]\d{2,})")


def _side_amount(row: dict[str, Any]) -> tuple[str, Decimal] | None:
    debit, credit = _amount(row.get("debit_amount")), _amount(row.get("credit_amount"))
    if debit not in (None, Decimal(0)):
        return "DR", abs(debit)
    if credit not in (None, Decimal(0)):
        return "CR", abs(credit)
    return None


def read_statement(lines: list[dict[str, Any]]) -> StatementRead:
    """Read a handwritten account statement (``FORM``) line by line."""
    out = StatementRead(kind=statement_kind(lines))
    # (kind, key, row) -> the amounts given; "row" tells apart the printed rows
    # that add up to one line (other charges) and is "" for every other line.
    found: dict[tuple[str, str, str], list[Decimal]] = {}

    def give(kind: str, key: str, amount: Decimal, row: str = "") -> None:
        if key == "fastag_amount" and _fastag_over_limit(out, label, amount):
            key, row = "other_charges", "FASTAG_ROW_OVER_LIMIT"
        if kind == "COMMERCIAL" and key == "accessories_cost" and _THIRD_PARTY.search(label):
            # Third-party accessories are their own line under accessories
            # (product owner 2026-11-22: "where ever we have 3rd party it has
            # to be as additional line item in accessories"; UTK-SR-261102-002
            # "Accessories 3 party" Rs 5,000), and a system remark says so.
            key = THIRD_PARTY_ACCESSORIES_KEY
        if line.get("_spelled_from") and not row:
            # A row read once corrected is a row of its own: beside another of
            # the same charge it adds up (SHI-SS-261027-023: "ACCESSORIES"
            # 5,000 and "Accesories" 8,380, two accessory bills on the ledger).
            row = "SPELLED"
        found.setdefault((kind, key, row), []).append(amount)
        if line.get("_spelled_from") and not any(s["as"] == label for s in out.spelled):
            out.spelled.append({"label": str(line["_spelled_from"]), "as": label})

    def leave(label: str, side: tuple[str, Decimal], why: str) -> None:
        out.unmapped.append({"label": label, "amount": side[1], "why": why})
        out.left_out.append(side)

    def read_again_spelled(row: dict[str, Any], label: str) -> bool:
        """Queue the row again with its misspelt words put right, once."""
        if row.get("_spelled_from"):
            return False
        corrected = spelled_right(label)
        if corrected == label:
            return False
        queue.append({**row, "particulars_raw": corrected, "_spelled_from": label})
        return True

    def take_free(row: dict[str, Any], label: str, side: tuple[str, Decimal]) -> bool:
        """Read a row written FREE (above); False when it is not one."""
        debit = _amount(row.get("debit_amount"))
        if debit is not None and debit < 0:
            side = ("CR", side[1])  # written as a minus: given, not charged
        read = free_row(label, side)
        if read is None:
            return False
        out.free_rows.append({k: read[k] for k in ("key", "label", "amount", "free")}
                             | {"side": side[0], "asValue": bool(read.get("asValue"))})
        if read["charged"] is not None:
            give("COMMERCIAL", read["key"], read["charged"], "FREE")
        if read["benefit"]:
            give("DISCOUNT", FREE_ACCESSORIES_KEY, read["benefit"])
        return True

    # The Offer Letter / Payment Details form plans the payment ("BOOKING
    # AMOUNT", "FINANCE AMOUNT", "DOWNPAYMENT") and then lists the money
    # received as numbered receipts ("RECEIPT 0608"): its booking amount is
    # the plan's, the money itself is among the receipts (independent check
    # 2026-11-04: 5 of 6 such letters counted the booking amount twice).
    # The receipts may be listed without their number ("RECEIPT MR-", 2026-11-05:
    # SHI-SS-261102-005), beside the plan's own rows.
    labels = [_label(row.get("particulars_raw")) for row in lines]
    plans_its_receipts = any(_NUMBERED_RECEIPT.fullmatch(label) for label in labels) or (
        any(_RECEIPT_ROW.fullmatch(label) for label in labels) and any(_PLAN_ROW.fullmatch(label) for label in labels))
    listed_receipts = [side[1] for row in lines if _RECEIPT_ROW.fullmatch(_label(row.get("particulars_raw")))
                       and (side := _side_amount(row)) is not None]
    queue = list(lines)
    line: dict[str, Any] = {}
    for row in queue:
        line = row
        label = _label(row.get("particulars_raw"))
        side = _side_amount(row)
        if plans_its_receipts and _PLANNED_BOOKING.fullmatch(label):
            continue
        if side is None and (written := _AMOUNT_IN_LABEL.fullmatch(label)) is not None \
                and any(pattern.fullmatch(written["label"]) for _, pattern in _CHARGES):
            # A charge's amount written into its label, the amount column
            # empty (2026-11-03, SHI-SS-261027-024: "OTHERS Fastag 600" with
            # 0): the figure is the charge's. Never a receipt's or a voucher's
            # number, which only a charge row's label is not.
            label, side = written["label"], ("DR", Decimal(written["amount"].replace(",", "")))
        if not label or side is None:
            continue  # a zero or empty line is not a figure
        _, amount = side
        if (written := _AMOUNT_IN_LABEL.fullmatch(label)) is not None \
                and Decimal(written["amount"].replace(",", "")) == amount \
                and any(pattern.fullmatch(written["label"]) for _, pattern in _CHARGES):
            # The amount written again beside the charge (2026-11-17,
            # SHI-SS-261031-006: "OTHERS FASTAG 600" of Rs 600 was read as an
            # other charge, and the FASTag the customer bought was missing
            # from the Deal): the charge is the label without it.
            label = written["label"]
        if _OLD_VEHICLE.fullmatch(label):
            give("OLD_VEHICLE", "old_vehicle_value", amount)
            continue
        if _SCRAPPAGE.fullmatch(label):
            if not _SCRAPPAGE_BONUS.fullmatch(label):
                if side[0] == "DR":
                    # Charged: the certificate of deposit bought for the scrappage
                    # ("Scorpige" 29,143, "IF ANY OTHERS SCRAPPAGE"): an other
                    # charge (product owner 2026-11-04), never dropped (2026-11-17).
                    give("COMMERCIAL", "other_charges", amount, "SCRAPPAGE_COD")
                    continue
                leave(label, side, "names the scrappage but no bonus: it may be the certificate of deposit bought for it")
                continue
            give("DISCOUNT", SCRAPPAGE_COD_KEY if _COD.fullmatch(label) else SCRAPPAGE_DEALER_KEY, amount)
            continue
        if _ACCESSORIES_FREE.fullmatch(label):
            # Accessories given free: billed at their value, the same value the
            # free-accessories benefit (the Offer Letter's "ACCESSORIES Free").
            # No free amount is written: the Deal takes it free up to the
            # consumer scheme's kit (product owner 2026-11-22).
            give("COMMERCIAL", "accessories_cost", amount)
            give("DISCOUNT", FREE_ACCESSORIES_KEY, amount)
            out.free_rows.append({"key": "accessories_cost", "label": label, "amount": amount, "free": None,
                                  "side": side[0], "asValue": True})
            continue
        # A row of the discount box is a discount whatever its word: never a charge.
        boxed = bool(row.get("discount_detail"))
        charge = None if boxed else next((k for k, pattern in _CHARGES if pattern.fullmatch(label)), None)
        if charge == "other_charges" and _ADDED_KIT.search(label):
            # A kit written into another row of the Offer Letter ("PERMIT Add
            # Boss kit 18,398" beside "ACCESSORIES Free 30,000": the kit costs
            # Rs 48,398, the ledger's and the accessory invoice's figure) is
            # more accessories, not an other charge (2026-11-03).
            give("COMMERCIAL", "accessories_cost", amount, "ADDED_KIT")
            continue
        if charge is not None:
            give("COMMERCIAL", charge, amount, _other_charge_row(label) if charge == "other_charges" else "")
            continue
        discount = discount_named(label, boxed=boxed)
        if discount is not None and _CHARGER_ADJUSTMENT.fullmatch(label):
            # "CASH DISCOUNT (11.2kw Charger Stock In)" Rs 71,429 (ADI-BM-261114-008,
            # recheck 2026-11-14): the charger's value settled with the customer,
            # not a discount the dealer gave.
            leave(label, side, "charger settlement written on a discount row, not a discount")
            continue
        if discount is not None:
            give("DISCOUNT", discount, amount)
            continue
        if boxed:
            # Printed among the statement's discounts under a name no benefit
            # type matches ("Loyalty Govt Corporate", "Accessory MR"): a
            # discount all the same, counted as the statement's other discount.
            give("DISCOUNT", "OTHER_SCHEME", amount, label)
            continue
        if (benefit := _cash_row_benefit(label)) is not None:
            # "Cash Bonus", "Cash CR Note", "Cash Dealer Discount": a benefit written on the
            # form's cash row, not money received. A named benefit is one line with the form's
            # own row for it (the same figure written on both is one discount; two figures are
            # left for a person, as any line read with two amounts).
            give("DISCOUNT", benefit, amount, label if benefit == "OTHER_SCHEME" else "")
            continue
        if _PRINTED_TOTAL.fullmatch(label):
            give("TOTAL", "printed_total", amount)
            continue
        if _VEHICLE_PRICE.fullmatch(label) or _SCHEME_ROW.fullmatch(label):
            give("WORKING", "vehicle_price" if _VEHICLE_PRICE.fullmatch(label) else "scheme", amount)
            continue
        if _SUMMARY.fullmatch(label):
            continue
        if _FINANCER.fullmatch(label):
            out.financer = (out.financer or Decimal(0)) + amount
            if not (plans_its_receipts and _PLANNED_FINANCE.fullmatch(label)
                    and any(abs(amount - listed) <= _SAME_AMOUNT for listed in listed_receipts)):
                # The plan's finance amount is money in, unless the letter lists
                # the financier's payment among its receipts: then it was counted
                # twice (2026-11-05, the rows against the printed total receipts:
                # SHI-SS-261029-001, Rs 20,00,000 planned and received).
                out.receipts += amount
            continue
        if _RECEIPT.fullmatch(label):
            out.receipts += amount
            if _TRADE_IN.fullmatch(label):
                # the old vehicle taken against the price, among the received
                # lines on the Shivnath / Utkal forms: paid in kind
                give("OLD_VEHICLE", "old_vehicle_value", amount)
            elif not _NOT_MONEY_IN.fullmatch(label) and not row.get("discount_detail"):
                out.received.append((row, amount))
            continue
        working = _WORKING.fullmatch(label)
        if working is not None and _is_note(working["working"]):
            # Words after the figure make it a note on the row, not a working
            # (ADI-RD-261112-021, 2026-11-22: "ACCESSORIES 7.2 Charger" Rs
            # 60,000 -- the charger's 7.2 kW -- was left out as a working that
            # does not add up, and the Deal kept the booking form's Rs 25,000).
            # The row is read below as the charge it starts with.
            working = None
        item = next((k for k, pattern in _WORKING_ITEMS if working and pattern.fullmatch(working["item"])), None)
        if working is not None and item is not None:
            read = read_working(working["working"], amount)
            if read is None or (read[1] and item != "accessories_cost"):
                if take_free(row, label, side):
                    continue
                leave(label, side, "the working written beside it does not agree with the amount")
                continue
            value, free = read
            give("COMMERCIAL", item, value, "VLTD" if item == "other_charges" else "")
            if free:
                give("DISCOUNT", FREE_ACCESSORIES_KEY, free)
            continue
        noted = _charge_noted_on(label) if side[0] == "DR" else None
        if noted is not None:
            charge, named = noted
            give("COMMERCIAL", charge, amount, _other_charge_row(named) if charge == "other_charges" else "")
            continue
        posting = _ERP_POSTED_CHARGE.fullmatch(label) if side[0] == "DR" else None
        if posting is not None:
            # Aditya's computer statement prints "Road Side Assistance 0" and
            # posts the RSA and the certificate of deposit as journals below
            # ("Journal_NonGST, 25764, Mahindra & Mahindra Ltd( RSA) Payable"
            # 2,021; "... DigiELV PURCHASE & SALE (COD)" 24,143): charged to
            # the customer on the statement itself, so they are the Deal's RSA
            # and an other charge (2026-11-17: 17 statements' RSA and 8
            # certificates were left out of the Deal).
            if posting["rsa"]:
                give("COMMERCIAL", "rsa_amount", amount)
            else:
                give("COMMERCIAL", "other_charges", amount, "SCRAPPAGE_COD")
            continue
        general = _GENERAL_ROW_WITH_NOTE.fullmatch(label) if side[0] == "DR" else None
        if general is not None and not _COD_WORD.search(label[general.end(1):]):
            general = None  # a word that names no charge known: left for a person (2026-11-04)
        if general is not None or (side[0] == "DR" and (_COD_SALE.fullmatch(label) or _COMBINED_CHARGES.fullmatch(label))):
            # 2026-11-17: the certificate of deposit the dealer wrote on the
            # "If any others" / "Misc" row however it is read (DigiELV read
            # "DIGI LV", "DIGIEKV", "ZGIELV", "D141 LV"...), the certificate of deposit sold
            # ("COD SALE"), and the commercial vehicles' combined row ("Speed
            # Governer+Fast Tag+Rsa+Accessories+Choice no+VLTD") are other
            # charges: allowed and summed under the other charges (product
            # owner 2026-11-15), never left out of the Deal. Live, 37 such rows
            # were dropped, Rs 24,143 each for the certificates.
            give("COMMERCIAL", "other_charges", amount,
                 "COMBINED" if _COMBINED_CHARGES.fullmatch(label) else "SCRAPPAGE_COD")
            continue
        if take_free(row, label, side):
            continue
        if read_again_spelled(row, label):
            continue
        leave(row.get("_spelled_from") or label, side, "label not in the mapping")
    totals: dict[tuple[str, str], Decimal] = {}
    in_conflict: set[tuple[str, str]] = set()
    for (kind, key, _), amounts in sorted(found.items()):
        distinct = sorted(set(amounts))
        if len(distinct) > 1:
            out.conflicts.append({"kind": kind, "key": key, "amounts": distinct})
            in_conflict.add((kind, key))
            continue
        totals[(kind, key)] = totals.get((kind, key), Decimal(0)) + distinct[0]
    for (kind, key), value in totals.items():
        if (kind, key) in in_conflict:
            continue  # one of the rows that add up to it is uncertain
        if kind == "TOTAL":
            out.printed_total = value
        elif kind == "OLD_VEHICLE":
            out.old_vehicle_value = value
        elif kind == "WORKING":
            continue
        else:
            (out.components if kind == "COMMERCIAL" else out.discounts)[key] = value
    _price_and_scheme(out, totals, in_conflict)
    drop_totals_read_as_discounts(out)
    return out


# ── a total read on a discount row (product owner 2026-11-13) ────────────────
# Live, UTK-SB-261106-007 (Pinki Dixit, Utkal "Final Vehicle Accounts
# Statement"): the "Other Discount (if any)" row was read as Rs 20,52,186 --
# the statement's money received (Finance D/O + ten MR receipts add up to
# exactly that; Total Cost 20,53,190 less it is the printed balance 1,004).
# The Excess Discount tab then showed a Rs 20.47 lakh over-grant. A discount
# can never be half the deal or more, nor the statement's own money received:
# such a figure is a total landed on the discount row. It is left blank with
# the reason (the statement-totals task asks the PC to correct the reading),
# never counted as a discount. Judged per copy, on every journey.
_MONEY_RECEIVED_FLOOR = Decimal(100000)


def drop_totals_read_as_discounts(out: StatementRead) -> None:
    charges = sum(out.components.values(), Decimal(0))
    priced = "ex_showroom_price" in out.components
    for key, amount in list(out.discounts.items()):
        why = None
        if priced and charges > 0 and amount * 2 >= charges:
            why = "half the statement's charges or more: a total read on the discount row, not a discount"
        elif out.receipts >= _MONEY_RECEIVED_FLOOR and abs(amount - out.receipts) <= TOLERANCE:
            why = "the statement's money received read on the discount row, not a discount"
        elif out.printed_total and out.printed_total >= _MONEY_RECEIVED_FLOOR \
                and abs(amount - out.printed_total) <= TOLERANCE:
            why = "the statement's printed total read on the discount row, not a discount"
        if why is not None:
            del out.discounts[key]
            out.unmapped.append({"label": key, "amount": amount, "why": why})


# The old vehicle's value printed among the discounts (product owner
# 2026-11-13, UTK-RM-261024-005): one copy of the NDC prints the old car's
# Rs 2,30,000 as "Exchange Value" (paid in kind), another copy's discount box
# labels the same Rs 2,30,000 "Exchange Bonus" -- counted as an exchange bonus
# Rs 2,10,000 over the scheme's Rs 20,000. A benefit on one copy equal to the
# old vehicle's value any copy reads is that value, not a discount.
_OLD_VEHICLE_LOOKALIKES = frozenset({"EXCHANGE_BONUS", "OTHER_SCHEME", "ADDITIONAL_DISCOUNT", "CASH_DISCOUNT"})
_SAME_FIGURE = Decimal(10)


def drop_old_vehicle_read_as_discount(out: StatementRead, values: list[Decimal]) -> list[str]:
    dropped: list[str] = []
    for key, amount in list(out.discounts.items()):
        if key not in _OLD_VEHICLE_LOOKALIKES:
            continue
        if any(v and v > 0 and abs(amount - v) <= _SAME_FIGURE for v in values):
            del out.discounts[key]
            out.unmapped.append({"label": key, "amount": amount, "why": (
                "the old vehicle's value (read as the exchanged vehicle on the statement), not a discount")})
            if out.old_vehicle_value is None:
                out.old_vehicle_value = amount
            dropped.append(key)
    return dropped


# The Offer Letter's right-hand benefits, one of which may be its scheme
# written again under its name (not the free accessories, which pay for the
# accessories charged, nor the scrappage bonus).
_NAMED_BENEFITS = frozenset(key for key, _ in _DISCOUNTS)
_SAME_SCHEME_TOLERANCE = Decimal(10)


def _price_and_scheme(out: StatementRead, totals: dict[tuple[str, str], Decimal],
                      in_conflict: set[tuple[str, str]]) -> None:
    """The Offer Letter's "VEHICLE PRICE" is the vehicle's ex-showroom price;
    its "SCHEME" is a benefit given on it; "EX SHOWROOM (1-2)" is the one less
    the other (product owner 2026-11-03: the benefits are the ones the NDC
    shows, of the type it shows; the price is checked against the price
    master).

    Live, SHI-SS-261027-007: Vehicle price Rs 9,99,901, Scheme Rs 30,000, Ex
    Showroom (1-2) Rs 9,69,901, and on the right "Corporate discount" Rs
    30,000. The customer paid the Ex Showroom price plus the charges: the
    corporate discount is the scheme, named. Read as the Ex Showroom row, the
    price was Rs 30,000 under the price master and the Rs 30,000 was given a
    second time.

    * The scheme, when one benefit on the letter has its amount, is that
      benefit: nothing is added.
    * Else it is the scheme discount ("Scheme Discount" on the other dealers'
      forms).
    * When the three rows do not add up (a figure misread), the Ex Showroom
      row stands as written and no scheme is read -- unless the Ex Showroom
      row is off by more than half, which is the row misread, not the price
      (SHI-SS-261027-021, 2026-11-04: Vehicle price Rs 19,28,501, Ex Showroom
      read as Rs 19,285)."""
    if ("WORKING", "vehicle_price") in in_conflict or ("WORKING", "scheme") in in_conflict \
            or ("COMMERCIAL", "ex_showroom_price") in in_conflict:
        return
    vehicle_price = totals.get(("WORKING", "vehicle_price"))
    if vehicle_price is None:
        return
    scheme = totals.get(("WORKING", "scheme"), Decimal(0))
    printed = out.components.get("ex_showroom_price")
    expected = vehicle_price - scheme
    if printed is not None and abs(expected - printed) > TOLERANCE and not (
            printed < expected / 2 or printed > expected * 2):
        if scheme > 0:
            out.unmapped.append({"label": "SCHEME", "amount": scheme, "why": (
                "the vehicle price less the scheme is not the Ex Showroom (1-2) written: "
                "the Ex Showroom row is read as written")})
        return
    out.components["ex_showroom_price"] = vehicle_price
    if scheme <= 0:
        return
    named = [key for key, amount in out.discounts.items()
             if key in _NAMED_BENEFITS and abs(amount - scheme) <= _SAME_SCHEME_TOLERANCE]
    if len(named) == 1:
        return  # the scheme, written again on the right under its name
    out.discounts["CASH_DISCOUNT"] = out.discounts.get("CASH_DISCOUNT", Decimal(0)) + scheme


# A charge written by hand on another printed row (product owner 2026-11-04,
# all journeys): the handwritten word is the charge. "HANDLING CHARGES TCS"
# 10,285 is 1% of the ex-showroom, "SHIELD WARANTY RSA" the RSA, "REGISTRATION
# FT" the FASTag's 600 -- so the amount is counted under the word written.
# With no charge written, the rest is a note on the printed row, whose charge
# it is ("INSURANCE AMOUNT (3+3)", "RTO B-H", "RTO COD", "ACCESSORIES
# PENDING"; the statement's net value adds up with it) -- but not on a general
# row ("IF ANY OTHERS MOTO", whose word names no charge), not a row written
# FREE (not billed) or as money going back or not yet settled ("Insurance
# refund pending"). Debits only.
_RUN_TOGETHER = re.compile(r"(?<=CHARGES)(?=[A-Z])")
_GENERAL_ROWS = frozenset({"OTHERS", "IF_ANY_OTHERS", "MISC"})
# The general rows with the certificate of deposit written on them however the
# handwriting reads it (2026-11-17; any other word stays unmapped), the certificate of
# deposit sold, the commercial vehicles' combined row, and the words that name
# the certificate of deposit however the handwriting is read.
_GENERAL_ROW_WITH_NOTE = re.compile(r"(IF ANY OTHERS?|MISC( \(IF ANY\))?|OTHERS) .+")
_ERP_POSTED_CHARGE = re.compile(
    r"(\d{4}-\d{2}-\d{2}, )?JOURNAL[_ ]NON ?GST, \d+, (?:(?P<rsa>MAHINDRA & MAHINDRA (LTD)? ?-? ?\( ?RSA ?\)( ?PAYABLE)?)"
    r"|(?P<cod>DIGI\w* PURCHASE & SALE \(COD\)))")
_COD_SALE = re.compile(r"(SALE OF )?C\.?O\.?D\.?( SALE| PURCHASE)?( .*)?")
_COMBINED_CHARGES = re.compile(r".*\+.*\b(FAST ?TAG|RSA|VLTD|ACCESSOR\w*|CHOICE NO)\b.*\+.*")
_COD_WORD = re.compile(r"\bCO[DP]\b|\b[DZA]\w{0,3}[- ]?[EI]?[LK]\w{0,3}\b|DIGI|SCRAP|SCORP|ELV")
_NOTE_NOT_BILLED = re.compile(r"(.* )?(FREE|REFUND\w*|RETURN\w*|ADJUST\w*|CANCEL\w*|EXCESS|SHORT\w*|DIFF\w*)( .*)?")


def _charge_of(text: str) -> str | None:
    return next((key for key, pattern in _CHARGES if pattern.fullmatch(text)), None)


def _names_an_item(words: list[str]) -> bool:
    spans = (" ".join(words[i:j]).strip(" ()/-") for i in range(len(words)) for j in range(i + 1, len(words) + 1))
    return any(span and (_charge_of(span) or any(p.fullmatch(span) for _, p in _DISCOUNTS)) for span in spans)


def _charge_noted_on(label: str) -> tuple[str, str] | None:
    """The charge a row is for: the charge written by hand on it, else the
    printed row it starts with, the rest being a note -- (charge, the text
    that names it)."""
    words = _RUN_TOGETHER.sub(" ", label).split(" ")
    for start in range(1, len(words)):
        written = " ".join(words[start:]).strip(" ()/-")
        key = _charge_of(written)
        if key is not None and not (key == "other_charges" and _other_charge_row(written) in _GENERAL_ROWS):
            return key, written
    for end in range(len(words) - 1, 0, -1):
        printed, rest = " ".join(words[:end]), words[end:]
        key = _charge_of(printed)
        if key is None:
            continue
        if (key == "other_charges" and _other_charge_row(printed) in _GENERAL_ROWS) \
                or _NOTE_NOT_BILLED.fullmatch(" ".join(rest)) or _names_an_item(rest):
            return None
        return key, printed
    return None


def _other_charge_row(label: str) -> str:
    return next(item for item, pattern in _OTHER_CHARGES if pattern.fullmatch(label))


# ── the ERP "Settlement" printout (Aditya, 2026-10-30) ───────────────────────
# "Settlement: <customer>-<ledger code>": the deal's charges, its discounts and
# the dated postings (finance DO, customer receipts, refunds). Its Ex-Showroom
# is BEFORE GST (12,34,214.28 against a 17,39,901 price) and so are its
# discounts (Scheme 35,714 = 50,000 before GST): neither is read. The charges
# that carry no GST split -- TCS, insurance, registration, RSA, EW, FASTag,
# accessories -- and the postings are (product owner 2026-10-30, REBARANI
# GANTHIA: "TCS is there in customer ledger and ... the payment from financer,
# but deal summary doesn't have these").
SETTLEMENT_SOURCE_TYPE = "erp_settlement"
_ERP_NOT_READ = re.compile(r"EX[- ]?SHOW ?ROOM( PRICE)?")
_ERP_FINANCER = re.compile(r".*(\(FINANCE\)|\(FINANCER\)|FINANCE DO|BANK DO|\bBDO\b).*")
_ERP_SUMMARY = re.compile(
    r"(TOTAL|NET) VEHICLE COST|TOTAL DISCOUNT|DISCOUNT|EXCHANGE OF OLD CAR|ROUND OFF|"
    r"TOTAL AMOUNT (RECEIVED|REFUNDED)(/OTHER ADJUSTMENT)?|AMOUNT TO (REFUND|RECEIVE)|"
    r"PAYMENT RECEIPT FROM FINANCE DO|PAYMENT RECEIVED FROM CUSTOMER(/OTHER ADJUSTMENT)?|"
    r"PAYMENT REFUND TO CUSTOMER(/OTHER ADJUSTMENT)?"
)


def read_erp_settlement(lines: list[dict[str, Any]]) -> StatementRead:
    """Read the ERP settlement printout: the charges without a GST split and
    the dated postings. A posting is a line with a date or voucher; a credit
    is money received (from the financier when it names the finance DO), a
    debit is a refund or adjustment paid out."""
    out = StatementRead(kind=KIND_ERP)
    found: dict[str, list[Decimal]] = {}
    for row in lines:
        label = _label(row.get("particulars_raw"))
        side = _side_amount(row)
        if not label or side is None:
            continue
        direction, amount = side
        if row.get("entry_date") or row.get("voucher_number"):
            if direction == "CR":
                out.receipts += amount
                if _ERP_FINANCER.fullmatch(label):
                    out.financer = (out.financer or Decimal(0)) + amount
            else:
                out.refunds += amount
            continue
        if _ERP_NOT_READ.fullmatch(label):
            out.unmapped.append({"label": label, "amount": amount, "why": "before GST on the ERP settlement"})
            continue
        key = next((k for k, pattern in _CHARGES if pattern.fullmatch(label)), None)
        if key is not None and key != "ex_showroom_price":
            if key == "fastag_amount" and _fastag_over_limit(out, label, amount):
                key = "other_charges"
            found.setdefault(key, []).append(amount)
            continue
        if _ERP_SUMMARY.fullmatch(label):
            continue
        if any(pattern.fullmatch(label) for _, pattern in _DISCOUNTS) or "DISCOUNT" in label or "CLAIM" in label:
            out.unmapped.append({"label": label, "amount": amount, "why": "discount before GST on the ERP settlement"})
            continue
        out.unmapped.append({"label": label, "amount": amount, "why": "label not in the mapping"})
    for key, amounts in sorted(found.items()):
        distinct = sorted(set(amounts))
        if len(distinct) > 1:
            out.conflicts.append({"kind": "COMMERCIAL", "key": key, "amounts": distinct})
            continue
        out.components[key] = distinct[0]
    return out


def statement_loan(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any] | None:
    """The loan the dealer's own statement records as received from the
    financier, and the refunds it records: the handwritten statement form's
    financer line, else the ERP settlement's finance DO posting. None when
    neither is on file."""
    documents = load_ledger_documents(connection, tenant_id=tenant_id, journey_id=journey_id)
    parsed = [(d, rows, statement_kind(rows)) for d in documents for rows in [line_rows(d["fields"].get("line_items"))]]
    statement, copies = combine_statements([(d, rows) for d, rows, kind in parsed if kind == KIND_FORM])
    if statement is not None and (statement.financer is not None or statement.refunds):
        origin = copies.origin.get(("STATEMENT", "financer"), copies.primary)
        return {"loan": statement.financer, "refunds": statement.refunds, "source": "NDC (account statement)",
                "documentId": str(origin["documentId"]) if origin else None}
    for document, rows, kind in parsed:
        if kind != KIND_ERP:
            continue
        read = read_erp_settlement(rows)
        if read.financer is None and not read.refunds:
            continue
        return {"loan": read.financer, "refunds": read.refunds, "source": "Settlement (ERP printout)",
                "documentId": str(document["documentId"])}
    # The customer ledger's journal from the financier: the loan credited to
    # the customer (live 2026-11-02, a Shivnath booking: "MMFSL MAHINDRA FINANCE
    # TA (52879)" Rs 14,86,991, no sanction letter on file).
    from audit_core.uc03_ledger_receipts import ledger_financier_credit

    tallies = [(d, rows) for d, rows, kind in parsed if kind == KIND_TALLY]
    credited = ledger_financier_credit(combined_tally_rows(tallies)) if tallies else None
    if credited is not None:
        return {"loan": credited, "refunds": Decimal(0), "source": "Customer ledger (financier's posting)",
                "documentId": str(tallies[0][0]["documentId"])}
    return None


def statement_total(fields: dict[str, Any], read: StatementRead) -> Decimal | None:
    """What the customer owes on the statement, for the receipts check (product
    owner, 2026-10-26): the net value as printed, with no calculation -- the
    ``net_value`` field Document Intelligence reads (customer_ledger schema 1.1),
    else the "Net value" / "Net receivable" / "Final price" row of the line
    items. None when the statement prints none."""
    field_value = _amount(fields.get("net_value"))
    if field_value is not None and field_value > 0:
        return field_value
    return read.printed_total if read.printed_total is not None and read.printed_total > 0 else None


# ── Tally validation (pure) ──────────────────────────────────────────────────
_TALLY_VEHICLE = re.compile(r"(VEHICLE SALES?( \d+%)?.*|SALES (?!ACCESS).*|SALE OF (?!ACCESS).*)")
_TALLY_FINANCER = re.compile(r".*(\(FINANCER\)|\(FINANCE\)|FINANCE DO|BDO).*")
_TALLY_INSURANCE = re.compile(r".*(INSURANCE|INS POLICY).*")


def tally_postings(lines: list[dict[str, Any]]) -> dict[str, Decimal]:
    """The three postings a Tally ledger can be validated on: the vehicle sale
    (a single net amount), the financer's D/O and the insurance."""
    out: dict[str, Decimal] = {}
    for row in lines:
        label = _label(row.get("particulars_raw"))
        debit, credit = _amount(row.get("debit_amount")), _amount(row.get("credit_amount"))
        if debit and "vehicle" not in out and _TALLY_VEHICLE.fullmatch(label) and "ACCESS" not in label:
            out["vehicle"] = abs(debit)
        elif credit and "financer" not in out and _TALLY_FINANCER.fullmatch(label):
            out["financer"] = abs(credit)
        elif debit and "insurance" not in out and _TALLY_INSURANCE.fullmatch(label):
            out["insurance"] = abs(debit)
    return out


# The customer ledger's own charge and benefit postings (product owner
# 2026-11-02: any line item read on a billing document counts; the customer
# ledger is one). Its vehicle sale is one net figure (ex-showroom with TCS,
# less what was given off the vehicle) and is only set against the NDC
# (tally_deviations), never split into lines.
TALLY_LEDGER_TYPE = "customer_ledger_tally"
_TALLY_CHARGES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r".*(INS POLICY|INSURANCE|\(INS\b).*"), "insurance_amount"),
    # "COMMERCIAL REGISTRATION ACCOUNT-20309400": the RTO of a commercial
    # vehicle (Utkal, 13 journeys, 2026-11-04).
    (re.compile(r".*(\bRTO\b|REGISTRATION).*"), "road_tax_registration"),
    (re.compile(r".*ACCESSOR.*"), "accessories_cost"),
    # "FASTAG CHARGES" (five journeys were not read, 2026-11-04)
    (re.compile(r".*\bFAST ?T?AG\b.*"), "fastag_amount"),
    (re.compile(r".*(EXT(ENDED|\.)? ?WARR?[AE]NTY|SHIELD).*"), "extended_warranty_amount"),
    (re.compile(r".*(\bRSA\b|ROAD ?SIDE).*"), "rsa_amount"),
    # the permit, a choice number, the temporary registration ("TR CHARGES
    # PAYABLE"): the Deal's other charges
    (re.compile(r".*(\bPERMIT\b|CHOICE NUMBER|\bTR CHARGES\b).*"), "other_charges"),
)
_TALLY_BENEFIT_VOUCHER = re.compile(r".*CREDIT ?NOTE.*")
_TALLY_DISCOUNT_JOURNAL = re.compile(r"DISCOUNT ALLOWED( .*)?")


@dataclass
class TallyLines:
    components: dict[str, Decimal] = field(default_factory=dict)
    discounts: dict[str, Decimal] = field(default_factory=dict)
    # credit-note voucher number -> the benefit its row names
    credit_notes: dict[str, str] = field(default_factory=dict)


def read_tally_lines(lines: list[dict[str, Any]]) -> TallyLines:
    """The charges the customer ledger debits (insurance, RTO, accessories,
    FASTag, warranty, RSA) and the benefits its credit notes give, each
    summed per line. Receipts, the vehicle sale, round-off and journal
    transfers are not lines of the deal."""
    from audit_core.uc03_invoice_materialization import (
        UNCLASSIFIED_DISCOUNT,
        classify_discount,
    )

    out = TallyLines()
    for row in lines:
        label = _label(row.get("particulars_raw"))
        debit, credit = _amount(row.get("debit_amount")), _amount(row.get("credit_amount"))
        voucher = _label(row.get("voucher_type"))
        if debit and debit > 0 and not (_TALLY_VEHICLE.fullmatch(label) and "ACCESS" not in label):
            key = next((k for pattern, k in _TALLY_CHARGES if pattern.fullmatch(label)), None)
            if key is not None:
                out.components[key] = out.components.get(key, Decimal(0)) + debit
        elif credit and credit > 0 and (_TALLY_BENEFIT_VOUCHER.fullmatch(voucher)
                                        or _TALLY_DISCOUNT_JOURNAL.fullmatch(label)):
            key = classify_discount(label)
            if key == UNCLASSIFIED_DISCOUNT and _TALLY_DISCOUNT_JOURNAL.fullmatch(label):
                # "DISCOUNT ALLOWED (NO GST)" posted by journal (independent
                # check 2026-11-04, ADI-SJ-261023-015): the dealer's own discount
                key = "ADDITIONAL_DISCOUNT"
            if key == UNCLASSIFIED_DISCOUNT:
                continue
            out.discounts[key] = out.discounts.get(key, Decimal(0)) + credit
            number = str(row.get("voucher_number") or "").strip()
            if number:
                out.credit_notes[number] = key
    return out


def tally_deviations(statement: StatementRead, tally: dict[str, Decimal]) -> list[dict[str, Any]]:
    """Where the Tally ledger disagrees with the statement by more than the
    tolerance. The Tally's vehicle posting is the invoice total, so it may equal
    the ex-showroom with or without TCS, with or without the discounts given;
    it agrees when it equals any of those."""
    out: list[dict[str, Any]] = []
    exs = statement.components.get("ex_showroom_price")
    if "vehicle" in tally and exs is not None:
        tcs = statement.components.get("tcs_amount", Decimal(0))
        # free accessories are taken off the accessories' bill, not the vehicle's
        given = sum((v for k, v in statement.discounts.items() if k != FREE_ACCESSORIES_KEY), Decimal(0))
        accepted = {exs, exs + tcs, exs - given, exs + tcs - given}
        if all(abs(tally["vehicle"] - value) > TOLERANCE for value in accepted):
            out.append({"line": "vehicle", "tally": tally["vehicle"], "statement": exs,
                        "statementWithTcsAndDiscounts": exs + tcs - given})
    if "financer" in tally and statement.financer is not None and abs(tally["financer"] - statement.financer) > TOLERANCE:
        out.append({"line": "financer", "tally": tally["financer"], "statement": statement.financer})
    ins = statement.components.get("insurance_amount")
    if "insurance" in tally and ins is not None and abs(tally["insurance"] - ins) > TOLERANCE:
        out.append({"line": "insurance", "tally": tally["insurance"], "statement": ins})
    return out


# The customer ledger's line -> the statement lines it is checked against.
_TALLY_LINE_ON_STATEMENT: dict[str, tuple[str, ...]] = {
    "road_tax_registration": ("registration_charges", "road_tax_amount", "road_tax_registration"),
    "accessories_cost": ("accessories_cost",),
    "fastag_amount": ("fastag_amount",),
    "extended_warranty_amount": ("extended_warranty_amount",),
    "rsa_amount": ("rsa_amount",),
    "other_charges": ("other_charges",),
}
_TALLY_LINE_WORDS = {
    "road_tax_registration": "RTO / registration", "accessories_cost": "accessories", "fastag_amount": "FASTag",
    "extended_warranty_amount": "extended warranty", "rsa_amount": "RSA", "other_charges": "other charges",
}


def tally_line_deviations(statement: StatementRead, lines: TallyLines) -> list[dict[str, Any]]:
    """Every line item the customer ledger posts, checked against the NDC
    (product owner 2026-11-15: "customer ledger needs to be used for
    verification, if any line item disagrees that is where we need to raise an
    task or manual check"; the NDC stays the source of every comparison and
    nothing is taken from the ledger). A charge the ledger debits at another
    amount than the NDC prices it, and a benefit its credit note or discount
    journal gives at another amount than the NDC, is a deviation. A charge
    only the ledger posts (an add-on billed apart) disagrees with nothing.
    The ledger's vehicle, financer and insurance postings are checked by
    tally_deviations."""
    out: list[dict[str, Any]] = []
    for key, amount in sorted(lines.components.items()):
        if key not in _TALLY_LINE_ON_STATEMENT or amount <= 0:
            continue
        printed = [statement.components[k] for k in _TALLY_LINE_ON_STATEMENT[key] if k in statement.components]
        if not printed:
            continue  # posted by the ledger only (an add-on billed apart): nothing to disagree with
        ndc = sum(printed, Decimal(0))
        accepted = {ndc}
        if key == "accessories_cost":
            # the free kit is taken off the NDC's accessories, not the ledger's
            accepted.add(ndc + statement.discounts.get(FREE_ACCESSORIES_KEY, Decimal(0)))
        if all(abs(amount - value) > TOLERANCE for value in accepted):
            out.append({"line": _TALLY_LINE_WORDS[key], "tally": amount, "statement": ndc})
    ndc_given = sum(statement.discounts.values(), Decimal(0))
    ledger_given = sum(lines.discounts.values(), Decimal(0))
    for key, amount in sorted(lines.discounts.items()):
        ndc = statement.discounts.get(key)
        if ndc is None and not statement.discounts:
            continue  # a benefit the NDC does not give: shown as the ledger's, never the deal's
        if ndc is not None and abs(amount - ndc) <= TOLERANCE:
            continue
        if abs(ledger_given - ndc_given) <= TOLERANCE:
            continue  # the same benefits, named otherwise
        out.append({"line": f"discount {key.lower().replace('_', ' ')}", "tally": amount, "statement": ndc})
    return out


# ── the cost sheet (pure) ────────────────────────────────────────────────────
# Cost sheet field (DI cost_sheet schema 1.0) -> the Deal line it prices.
_COST_SHEET_COMPONENTS: tuple[tuple[str, str], ...] = (
    ("ex_showroom_price", "ex_showroom_price"),
    ("rto_amount", "registration_charges"),
    ("insurance_amount", "insurance_amount"),
    ("accessories_amount", "accessories_cost"),
)
# The lines the cost sheet's reader gives (another writer records its other
# boxes, such as the declared discount total, under the same type).
COST_SHEET_KEYS = frozenset(component for _, component in _COST_SHEET_COMPONENTS)
_LINE_LABELS = {
    "ex_showroom_price": "Ex-showroom price",
    "registration_charges": "Registration / RTO",
    "insurance_amount": "Insurance",
    "accessories_cost": "Accessories",
    "discount_total": "Total discount",
    "net_total": "Net payable",
}


@dataclass
class CostSheetRead:
    components: dict[str, Decimal] = field(default_factory=dict)
    # one figure for every discount and the on-road total, as printed
    discount_total: Decimal | None = None
    total: Decimal | None = None


def read_cost_sheet(fields: dict[str, Any]) -> CostSheetRead:
    """The cost sheet's figures as printed; a blank or zero box is not a figure."""
    out = CostSheetRead()
    for field_key, component in _COST_SHEET_COMPONENTS:
        amount = _amount(fields.get(field_key))
        if amount is not None and amount > 0:
            out.components[component] = amount
    discount = _amount(fields.get("discount_amount"))
    out.discount_total = abs(discount) if discount not in (None, Decimal(0)) else None
    total = _amount(fields.get("total_on_road_price"))
    out.total = total if total is not None and total > 0 else None
    return out


def _statement_discount_total(fields: dict[str, Any], statement: StatementRead) -> Decimal | None:
    """The statement's discount as one figure: the Less: Discount / Discount
    Details total it prints, else its discount lines added up; None when it
    gives none."""
    for key in ("discount_value", "discount_details_total"):
        printed = _amount(fields.get(key))
        if printed is not None and printed > 0:
            return printed
    return sum(statement.discounts.values(), Decimal(0)) if statement.discounts else None


def cost_sheet_differences(
    statement: StatementRead, statement_fields: dict[str, Any], sheet: CostSheetRead,
) -> list[dict[str, Any]]:
    """Every line both the NDC and the cost sheet print that differs by more
    than Rs 100. A line only one of them prints is not a difference."""
    pairs: list[tuple[str, Decimal | None, Decimal | None]] = [
        (key, statement.components.get(key), sheet.components.get(key)) for _, key in _COST_SHEET_COMPONENTS
    ]
    pairs.append(("discount_total", _statement_discount_total(statement_fields, statement), sheet.discount_total))
    pairs.append(("net_total", statement_total(statement_fields, statement), sheet.total))
    out: list[dict[str, Any]] = []
    for key, ndc, cost_sheet in pairs:
        if ndc is None or cost_sheet is None or abs(ndc - cost_sheet) <= TOLERANCE:
            continue
        out.append({"line": key, "label": _LINE_LABELS[key], "ndc": ndc, "costSheet": cost_sheet,
                    "difference": ndc - cost_sheet})
    return out


def _difference_text(rows: list[dict[str, Any]]) -> str:
    def rupees(value: Decimal) -> str:
        return f"Rs {value:,.0f}"
    return "; ".join(f"{r['label']}: NDC {rupees(r['ndc'])}, cost sheet {rupees(r['costSheet'])}" for r in rows)


# ── several copies of one document (2026-11-02, Deal defect 15) ──────────────
# The NDC and the cost sheet may be on file more than once: an offer letter and
# the final statement, two pages of one statement, a corrected copy. Every copy
# is read; copies are never added together. The latest dated copy that prints
# the vehicle line is the statement and gives every figure it prints; a copy
# without the vehicle line (another page) adds only the figures that one does
# not print; an older full copy is only compared. A figure two copies give
# differently by more than Rs 100, or one the latest full copy no longer
# prints, raises an information task for the PC (COPIES_DIFFERENCE_TASK).
COPIES_DIFFERENCE_TASK = "NDC_COPIES_DIFFERENCE"
_STATEMENT_DATE_FIELDS = ("invoice_date", "delivery_date", "period_to")
_COST_SHEET_DATE_FIELDS = ("cost_sheet_date",)
_FIGURE_LABELS = {
    ("STATEMENT", "financer"): "Finance D/O",
    ("STATEMENT", "old_vehicle_value"): "Exchanged vehicle",
    ("STATEMENT", "printed_total"): "Net value",
    ("SHEET", "discount_total"): "Total discount",
    ("SHEET", "total"): "On-road total",
}


@dataclass
class Copy:
    """One copy on file: its document, its date as printed, and its figures
    keyed (kind, key)."""
    document: dict[str, Any]
    day: Any
    figures: dict[tuple[str, str], Decimal]
    full: bool
    # the vehicle invoice agrees with this copy's ex-showroom (cost sheets)
    billed: bool = False
    # the dealer's DMS printout of the deal: its ex-showroom in paise and its
    # "Scheme Discount" / "Corporate" before GST (see _pre_gst)
    pre_gst: bool = False
    # NDC forms: the lines of the Deal this page states (lines_stated), and how far its own
    # printed totals prove its reading (page_proof): its charges and discounts, then all of it
    stated: frozenset[str] = frozenset()
    proof: tuple[int, int] = (0, 0)


@dataclass
class Combined:
    """What the copies give together: each figure with the copy it came from,
    the copy standing as the document, and where copies differ."""
    figures: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    origin: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    primary: dict[str, Any] | None = None
    used: list[dict[str, Any]] = field(default_factory=list)
    differences: list[dict[str, Any]] = field(default_factory=list)
    # Of the standing NDC form: the lines it does not state (in STATED_LINES order) and
    # whether its charges and discounts give its printed totals. None for cost sheets.
    not_stated: tuple[str, ...] | None = None
    adds_up: bool | None = None


# ── which page stands: a page that proves itself and states more (product owner 2026-12-01) ──
# "cant you identify which pages for each dealership give you maximum information and use that
# only, instead of doing first cum first serve"; "it should have all line items clearly
# mentioned.. ex showroom, TCS, insurance (self or dealer), accessories, discounts of different
# types"; then "what i want is apply rules uniformly across all journeys.. same set of document
# should be used.. and essentially we should be able to arrive at excess discounts given";
# "you decide which page will be best as you have the full data.. i want minimal errors".
#
# Until then the latest dated, else the newest filed, full copy stood (2026-11-02), whatever it
# read as: on UTK-RM-261030-007 the Account Statement page filed again on 5 Nov took over from
# the Vehicle Account Statement, with a Discount Details box the reader could not name.
#
# For every booking, old or new: the newest full NDC form stands as before, unless another full
# NDC form on file takes its place (``_page_that_stands``). A page takes its place only when
#   * its own printed totals prove its charges and discounts (``page_proof``), and
#   * it gives every charge and discount row the newest gives (a discount the newest gives
#     without saying its type is given when the page's discounts, each by type, add up to the
#     newest's), and states every one of the five lines below that the newest states, and
#   * it is not a statement dated earlier than the newest (the later deal stands, as before), and
#   * it is better: the newest is not proven as far, or states fewer of the lines.
# The dealer's DMS printout still never stands while an NDC form is on file (2026-11-22), and
# nothing else changes: the other copies are compared with the standing one as before.
#
# Why not simply "the page that adds up" or "the page with most lines" (both tried on the live
# bookings, 1 Dec 2026: 1,504 with an NDC form, 302 with two or more forms; pages looked at):
#   * a page that adds up may say less: SHI-YK-261027-011's page of one row ("Exshowroom Price"
#     and the same figure as Total Cost) adds up and would have taken the deal's discount away;
#     SHI-YO-261127-013's Account Statement adds up with its discount box left empty, the Offer
#     Letter beside it gives Rs 27,000; UTK-PR-261112-004's Final Vehicle Accounts Statement
#     gives an Other Discount of Rs 7,000 the proven earlier page does not;
#   * a page with more lines may be read wrong: its rows not giving its own totals.
# With this rule no booking loses a row of its Deal; the standing page's charges are proven on
# 10 more bookings (1,086 to 1,096) and the standing page changes on 17. Choosing the page is a
# small lever: on 397 bookings no page on file proves its charges, whichever stands (see
# uc03_discount_given, a second document's figure).
#
# A line is stated when the page gives its amount, or prints its row with no amount -- a blank
# insurance row is the customer's own insurance, said by the page -- and the insurance also by
# the In-House / Self box the form ticks under Insurance Details (``insurance_arranged_by``).
# A page read before Document Intelligence kept these (customer_ledger schema 1.2,
# ``rows_without_amount`` and ``insurance_arranged_by``) states only what it gives an amount for.
STATED_LINES = ("ex_showroom", "tcs", "insurance", "accessories", "discounts")
STATED_LINE_LABELS = {"ex_showroom": "ex-showroom price", "tcs": "TCS", "insurance": "insurance",
                      "accessories": "accessories", "discounts": "discounts by type"}
# No TCS on a car of Rs 9,99,999 or less (product owner 2026-11-04): such a page need not print it.
_TCS_FREE_UP_TO = Decimal(999999)
_ACCESSORY_LINES = frozenset({"accessories_cost", THIRD_PARTY_ACCESSORIES_KEY, "essential_kit_amount",
                              "genuine_accessories_amount"})
_INSURANCE_ROW = re.compile(r"INSURANCE\b.*")
# The discounts whose type the page does not say.
_UNTYPED_DISCOUNTS = frozenset({"OTHER_SCHEME"})


def rows_without_amount(fields: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows a page prints with no amount (blank, nil, a dash, 0): Document Intelligence's
    ``rows_without_amount`` ({"label", "section"}), and any line item read with a label and
    no amount. Each as {"label", "boxed"} (``boxed``: a row of the discount box)."""
    out: list[dict[str, Any]] = []
    raw = fields.get("rows_without_amount")
    for row in (line_rows(raw) if raw not in (None, "", "null") else []):
        label = _label(row.get("label") or row.get("name") or row.get("particulars_raw"))
        if label:
            out.append({"label": label, "boxed": "DISCOUNT" in str(row.get("section") or "").upper()})
    for row in line_rows(fields.get("line_items")):
        label = _label(row.get("particulars_raw"))
        if label and _side_amount(row) is None:
            out.append({"label": label, "boxed": bool(row.get("discount_detail"))})
    return out


def lines_stated(fields: dict[str, Any], read: StatementRead) -> frozenset[str]:
    """Which of STATED_LINES one NDC page states: with an amount as the reader took it, or
    as a row printed with no amount."""
    nil = rows_without_amount(fields)
    nil_charges = {key for row in nil if not row["boxed"]
                   for key, pattern in _CHARGES if pattern.fullmatch(row["label"])}
    nil_discount = any(discount_named(row["label"], boxed=row["boxed"]) is not None for row in nil)
    stated: set[str] = set()
    price = read.components.get("ex_showroom_price")
    if price:
        stated.add("ex_showroom")
    if "tcs_amount" in read.components or "tcs_amount" in nil_charges or (price and price <= _TCS_FREE_UP_TO):
        stated.add("tcs")
    labels = [_label(row.get("particulars_raw")) for row in line_rows(fields.get("line_items"))]
    ticked = str(fields.get("insurance_arranged_by") or "").strip().strip('"').upper()
    if "insurance_amount" in read.components or "insurance_amount" in nil_charges \
            or ticked in ("IN_HOUSE", "SELF") or any(_INSURANCE_ROW.fullmatch(label) for label in labels):
        stated.add("insurance")
    if _ACCESSORY_LINES & (set(read.components) | nil_charges):
        stated.add("accessories")
    if (read.discounts or nil_discount) and not (_UNTYPED_DISCOUNTS & set(read.discounts)):
        stated.add("discounts")
    return frozenset(stated)


# How far a page's own printed totals prove its reading.
DISPROVEN, NOT_JUDGED, PROVEN = 0, 1, 2


def page_proof(fields: dict[str, Any]) -> tuple[int, int]:
    """(its charges and discounts, the whole page with the money received): PROVEN when the
    rows give the totals the page prints, DISPROVEN when they do not, NOT_JUDGED when the page
    prints no such total or is not a form the reader understands (uc03_statement_totals;
    the charges apart from "Total Receipts", as ``charges_in_doubt`` reads them)."""
    from audit_core.uc03_statement_totals import statement_differences

    differences = statement_differences({k: v for k, v in fields.items() if v not in (None, "", "null")})
    if differences is None:
        return (NOT_JUDGED, NOT_JUDGED)
    charges = [d for d in differences if d["total"] != "Total Receipts"]
    return (DISPROVEN if charges else PROVEN, DISPROVEN if differences else PROVEN)


def _copy_day(fields: dict[str, Any], keys: tuple[str, ...]) -> Any:
    from audit_core.uc03_p2_dates import parse_extracted_date

    days = []
    for key in keys:
        value = fields.get(key)
        if isinstance(value, str):
            value = value.strip().strip('"')
        day = parse_extracted_date(value)
        if day is not None:
            days.append(day)
    return max(days) if days else None


def _newest_first(copies: list[Copy]) -> list[Copy]:
    def order(copy: Copy) -> tuple[bool, bool, str, float]:
        linked = copy.document.get("linkedAtUtc")
        stamp = linked.timestamp() if hasattr(linked, "timestamp") else 0.0
        return (copy.billed, copy.day is not None, copy.day.isoformat() if copy.day is not None else "", stamp)

    return sorted(copies, key=order, reverse=True)


def _discount_total(copy: Copy) -> Decimal:
    return sum((amount for (kind, _), amount in copy.figures.items() if kind == "DISCOUNT"), Decimal(0))


def _page_that_stands(newest: Copy, others: list[Copy]) -> Copy:
    """The NDC form that stands: ``newest``, or the page of ``others`` (in their order) that
    takes its place (see the section comment)."""
    def takes_its_place(page: Copy) -> bool:
        if page.proof[0] != PROVEN or not page.stated >= newest.stated:
            return False
        # every charge and discount row the newest gives, the page gives too (its amount may
        # differ: it is the proven one). A row only the newest gives would leave the Deal.
        only_newest = [key for key in newest.figures
                       if key[0] in ("COMMERCIAL", "DISCOUNT") and key not in page.figures]
        if any(kind == "COMMERCIAL" or key not in _UNTYPED_DISCOUNTS for kind, key in only_newest):
            return False
        # ... but for a discount the newest gives without saying its type, when the page's
        # discounts, each by type, add up to the newest's: the same money, named.
        if only_newest and abs(_discount_total(page) - _discount_total(newest)) > TOLERANCE:
            return False
        if page.day is not None and newest.day is not None and page.day < newest.day:
            return False
        # proven at least as far on the charges and on the whole page, and better on one count
        as_far = all(mine >= its for mine, its in zip(page.proof, newest.proof, strict=True))
        return as_far and (page.proof != newest.proof or page.stated > newest.stated)

    better = [page for page in others if takes_its_place(page)]
    if not better:
        return newest
    # the page proven furthest, then stating most; of pages alike, the first in their order
    return max(better, key=lambda page: (page.proof, len(page.stated), -others.index(page)))


_EX_SHOWROOM = ("COMMERCIAL", "ex_showroom_price")
# Two prices this far apart are two vehicles, never a quotation and its final sheet.
_ANOTHER_VEHICLE_RATIO = Decimal("1.6")


def _another_vehicle(copy: Copy, primary: Copy) -> bool:
    mine, theirs = copy.figures.get(_EX_SHOWROOM), primary.figures.get(_EX_SHOWROOM)
    if not mine or not theirs or mine <= 0 or theirs <= 0:
        return False
    return max(mine, theirs) / min(mine, theirs) >= _ANOTHER_VEHICLE_RATIO


def combine_copies(copies: list[Copy], *, proven_first: bool = False) -> Combined:
    """Each figure from the copy that gives it (see the section comment). ``proven_first``
    (NDC forms): a page that proves itself may stand in place of the newest
    (_page_that_stands)."""
    out = Combined()
    if not copies:
        return out
    ordered = _newest_first(copies)
    full = [c for c in ordered if c.full]
    # The NDC stands whenever one is on file: a full NDC, else an NDC page,
    # never the DMS printout while there is one (2026-11-22: the printout,
    # newest and full, stood as the NDC on 17 Aditya bookings).
    primary = next((c for c in full if not c.pre_gst),
                   next((c for c in ordered if not c.pre_gst), full[0] if full else ordered[0]))
    if proven_first and primary.full and not primary.pre_gst:
        primary = _page_that_stands(primary, [c for c in full if not c.pre_gst and c is not primary])
    out.primary = primary.document
    if proven_first:
        out.not_stated = tuple(line for line in STATED_LINES if line not in primary.stated)
        out.adds_up = primary.proof[0] == PROVEN
    # A copy pricing another vehicle (a customer ledger of two vehicles,
    # ADI-RD-261113-019: Rs 19,39,939 against the deal's 9,62,500) is no copy
    # of this deal: none of its figures is taken or compared.
    ordered = [c for c in ordered if c is primary or not _another_vehicle(c, primary)]
    other_full = [c for c in ordered if c.full and c is not primary]
    pages = [c for c in ordered if not c.full and c is not primary]
    keys = list(dict.fromkeys(k for c in ordered for k in c.figures))
    used = {id(primary.document): primary.document}

    def counts(copy: Copy, key: tuple[str, str]) -> bool:
        # The DMS printout / DMS customer ledger is read, but adds nothing to
        # the NDC (product owner 2026-11-15: "NDC should be the source for all
        # comparisons, Tally and DMS invoice should be read but no addition or
        # additional line to be picked from them. customer ledger"; recheck
        # 2026-11-14: its "Scheme Discount" Rs 22,881 = (consumer offer + kit)
        # / 1.18 had withdrawn the NDC's Rs 22,000 and read as excess): none of
        # its figures is taken or listed as a difference while an NDC stands.
        return key in copy.figures and not (copy.pre_gst and not primary.pre_gst)

    def fills(copy: Copy, key: tuple[str, str]) -> bool:
        # The DMS printout fills a charge no NDC copy gives (product owner
        # 2026-11-22: "printout should fill such gap" -- ADI-RD-261112-018's
        # TCS, ADI-BM-261120-037's ex-showroom). Never a discount or a
        # statement figure: its scheme and corporate figures are before GST.
        return (copy.pre_gst and not primary.pre_gst and key[0] == "COMMERCIAL" and key in copy.figures
                and not any(key in c.figures for c in ordered if not c.pre_gst))

    keys = [k for k in keys if any(counts(c, k) or fills(c, k) for c in ordered)]
    for key in keys:
        if key in primary.figures:
            chosen: Copy | None = primary
        elif any(counts(c, key) for c in other_full):
            chosen = None  # the latest full copy no longer prints it
        elif any(counts(c, key) for c in pages):
            chosen = next(c for c in pages if counts(c, key))
        else:
            chosen = next(c for c in ordered if fills(c, key))
        taken = chosen.figures[key] if chosen is not None else None
        if chosen is not None and taken is not None:
            out.figures[key] = taken
            out.origin[key] = chosen.document
            used.setdefault(id(chosen.document), chosen.document)
        for copy in ordered:
            if copy is chosen or not counts(copy, key):
                continue
            if taken is None or abs(copy.figures[key] - taken) > TOLERANCE:
                out.differences.append({
                    "kind": key[0], "key": key[1], "label": _FIGURE_LABELS.get(key, key[1]),
                    "taken": taken, "takenFrom": str(chosen.document["documentId"]) if chosen else None,
                    "other": copy.figures[key], "otherFrom": str(copy.document["documentId"]),
                })
    out.used = list(used.values())
    return out


def _statement_figures(read: StatementRead) -> dict[tuple[str, str], Decimal]:
    figures = {("COMMERCIAL", k): v for k, v in read.components.items()}
    figures.update({("DISCOUNT", k): v for k, v in read.discounts.items()})
    for name in ("financer", "old_vehicle_value", "printed_total"):
        value = getattr(read, name)
        if value is not None:
            figures[("STATEMENT", name)] = value
    return figures


_DMS_SCHEME = re.compile(r"(SCHEME|OTHER|TOTAL) DISCOUNT|AUTO CARD( / LOYALTY CARD)?|ROUND OFF")
_DMS_POSTING = re.compile(r".*\b(BANK FINANCE DO \(BDO\)|MONEY RECEIPT \((BANK|CASH)\)|JOURNAL_NONGST|JOURNAL, NONGST).*")


def _pre_gst(rows: list[dict[str, Any]], read: StatementRead) -> bool:
    """The dealer's DMS printout of the deal ("Ex-Showroom 19,39,938.57",
    "Scheme Discount", "Other Discount", "Round Off"): its ex-showroom is in
    paise, a price no NDC writes, and it carries the DMS's own labels. Its
    scheme and corporate figures are before GST (product owner 2026-11-14,
    "excess discount report is so vague and wrong": 8 rows of the recheck)."""
    # Also the same printout with its postings (product owner 2026-11-22,
    # 105 Aditya copies): "Bank Finance DO (BDO), ...", "Money Receipt (Bank),
    # ...", "Journal_NonGST, ..." -- rows no NDC form carries, whatever its
    # ex-showroom (often whole rupees: ADI-RD-261101-051 Rs 10,30,000).
    if any(_DMS_POSTING.fullmatch(_label(row.get("particulars_raw"))) for row in rows):
        return True
    price = read.components.get("ex_showroom_price")
    if price is None or price == price.to_integral_value():
        return False
    return any(_DMS_SCHEME.fullmatch(_label(row.get("particulars_raw"))) for row in rows)


def is_dms_printout(line_items: Any) -> bool:
    """Whether a statement's lines are the dealer's DMS printout (_pre_gst), not an NDC form."""
    rows = line_rows(line_items)
    return bool(rows) and _pre_gst(rows, read_statement(rows))


def combine_statements(
    forms: list[tuple[dict[str, Any], list[dict[str, Any]]]],
) -> tuple[StatementRead | None, Combined]:
    """The statement the Deal reads, from every statement form on file. With
    one copy this is exactly read_statement of it."""
    reads = {id(document): read_statement(rows) for document, rows in forms}
    copies = [
        Copy(document=document, day=_copy_day(document["fields"], _STATEMENT_DATE_FIELDS),
             figures=_statement_figures(reads[id(document)]),
             full="ex_showroom_price" in reads[id(document)].components,
             pre_gst=_pre_gst(rows, reads[id(document)]),
             stated=lines_stated({**document["fields"], "line_items": rows}, reads[id(document)]),
             proof=page_proof({**document["fields"], "line_items": rows}))
        for document, rows in forms
    ]
    combined = combine_copies(copies, proven_first=True)
    if combined.primary is None:
        return None, combined
    out = StatementRead(kind=KIND_FORM)
    for (kind, key), value in combined.figures.items():
        if kind == "COMMERCIAL":
            out.components[key] = value
        elif kind == "DISCOUNT":
            out.discounts[key] = value
        else:
            setattr(out, key, value)
    # The money received is the statement's own, never added across copies:
    # the standing copy's, else the newest other page's that prints any.
    in_use = [reads[id(d)] for d in combined.used]
    primary = reads[id(combined.primary)]
    out.receipts = primary.receipts or next((r.receipts for r in in_use if r.receipts), Decimal(0))
    out.received = primary.received or next((r.received for r in in_use if r.received), [])
    out.refunds = primary.refunds or next((r.refunds for r in in_use if r.refunds), Decimal(0))
    # A DMS printout filling a charge gap is not the NDC: its rows are not
    # the NDC's rows (left out, FREE, misspelt, to verify) while an NDC stands.
    printouts = {id(c.document) for c in copies if c.pre_gst}
    stands = id(combined.primary) not in printouts
    for read in [reads[id(d)] for d in combined.used if not (stands and id(d) in printouts)]:
        out.unmapped.extend(read.unmapped)
        out.conflicts.extend(read.conflicts)
        # Rows written FREE and rows read once corrected, once across copies.
        out.free_rows.extend(f for f in read.free_rows
                             if (f["label"], f["amount"]) not in {(g["label"], g["amount"]) for g in out.free_rows})
        out.spelled.extend(x for x in read.spelled if x not in out.spelled)
        # Rows to check by hand (a FASTag row above Rs 600), once across copies.
        out.verify.extend(v for v in read.verify
                          if (v["label"], v["amount"]) not in {(w["label"], w["amount"]) for w in out.verify})
    old_vehicle = [r.old_vehicle_value for r in reads.values() if r.old_vehicle_value]
    for key in drop_old_vehicle_read_as_discount(out, old_vehicle):
        combined.figures.pop(("DISCOUNT", key), None)
        combined.origin.pop(("DISCOUNT", key), None)
        # Another copy that gives this benefit as a real figure gives it (the
        # same deal's other NDC: "Exchange Loyalty" Rs 20,000).
        for document, _ in forms:
            amount = reads[id(document)].discounts.get(key)
            if amount is not None and not any(abs(amount - v) <= _SAME_FIGURE for v in old_vehicle):
                out.discounts[key] = amount
                combined.figures[("DISCOUNT", key)] = amount
                combined.origin[("DISCOUNT", key)] = document
                break
    return out, combined


def combine_cost_sheets(
    sheets: list[dict[str, Any]], *, proof: dict[str, tuple[Decimal, ...]] | None = None,
) -> tuple[CostSheetRead | None, Combined]:
    """The cost sheet the Deal reads, from every cost sheet on file, by the
    same rule as the statement's copies; a copy that reads nothing is not one.

    Two full cost sheets that price the vehicle differently are the
    quotation and the final sheet (16 journeys, 2026-11-04; their dates are
    often misread -- "2024-09-15" on a 2026 deal): the final one is the one
    the deal's own proof documents agree with -- the RTO challan's total, the
    policy's premium, the invoice's price (gross or net of its discount) --
    so the copy with the most figures agreeing stands whatever its date. The
    invoice's gross price alone also matches a quotation (independent check
    2026-11-04: UTK-JP-261101-014, UTK-JI-261026-002), so one figure decides
    nothing against more. With no clear winner the newest copy stands."""
    copies = []
    for document in sheets:
        read = read_cost_sheet(document["fields"])
        figures = {("COMMERCIAL", k): v for k, v in read.components.items()}
        if read.discount_total is not None:
            figures[("SHEET", "discount_total")] = read.discount_total
        if read.total is not None:
            figures[("SHEET", "total")] = read.total
        if figures:
            copies.append(Copy(document=document, day=_copy_day(document["fields"], _COST_SHEET_DATE_FIELDS),
                               figures=figures, full="ex_showroom_price" in read.components))
    full = [c for c in copies if c.full]

    def agreeing(copy: Copy) -> int:
        return sum(1 for key, figures in (proof or {}).items()
                   if ("COMMERCIAL", key) in copy.figures
                   and any(abs(copy.figures[("COMMERCIAL", key)] - Decimal(f)) <= TOLERANCE for f in figures))

    scores = sorted((agreeing(c) for c in full), reverse=True)
    if len(full) > 1 and scores[0] > 0 and scores[0] > scores[1]:
        next(c for c in full if agreeing(c) == scores[0]).billed = True
    combined = combine_copies(copies)
    if combined.primary is None:
        return None, combined
    out = CostSheetRead()
    for (kind, key), value in combined.figures.items():
        if kind == "COMMERCIAL":
            out.components[key] = value
        elif key == "discount_total":
            out.discount_total = value
        else:
            out.total = value
    return out, combined


def combined_tally_rows(tallies: list[tuple[dict[str, Any], list[dict[str, Any]]]]) -> list[dict[str, Any]]:
    """Every voucher row of the Tally ledger pages on file, each once (a page
    on file twice is one page), newest copy first."""
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    ordered = sorted(tallies, key=lambda t: (
        t[0].get("linkedAtUtc").timestamp() if hasattr(t[0].get("linkedAtUtc"), "timestamp") else 0.0),
        reverse=True)
    for _, lines in ordered:
        for row in lines:
            key = json.dumps(row, sort_keys=True, default=str)
            if key not in seen:
                seen.add(key)
                rows.append(row)
    return rows


def _copies_text(differences: list[dict[str, Any]]) -> str:
    def rupees(value: Decimal | None) -> str:
        return "not printed" if value is None else f"Rs {value:,.0f}"

    return "; ".join(f"{d['label']}: {rupees(d['taken'])} taken, another copy {rupees(d['other'])}"
                     for d in differences)


def chosen_copies(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, dict[tuple[str, str], str]]:
    """For the Deal: which document each statement and cost-sheet figure is
    taken from, as (line kind, key) -> document id (the sync's own choice)."""
    documents = load_ledger_documents(connection, tenant_id=tenant_id, journey_id=journey_id)
    forms = [(d, rows) for d in documents for rows in [line_rows(d["fields"].get("line_items"))]
             if statement_kind(rows) == KIND_FORM]
    _, statement = combine_statements(forms)
    _, sheet = journey_cost_sheet(connection, tenant_id=tenant_id, journey_id=journey_id)
    return {
        ACCOUNT_STATEMENT_TYPE: {k: str(d["documentId"]) for k, d in statement.origin.items()},
        COST_SHEET_TYPE: {k: str(d["documentId"]) for k, d in sheet.origin.items()},
    }


def _proof_figures(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, tuple[Decimal, ...]]:
    """What the deal's proof documents print, to tell the final cost sheet
    from a quotation: each vehicle invoice's price, gross and net of its
    discount; each RTO challan's total; each policy's premium."""
    from audit_core.uc03_invoice_materialization import load_invoice_readings

    prices = []
    for reading in load_invoice_readings(connection, tenant_id=tenant_id, journey_id=journey_id):
        vehicle = reading.get("vehicle") or {}
        for value in ((reading.get("lines") or {}).get("ex_showroom_price"), vehicle.get("saleValue")):
            if value is not None:
                prices.append(Decimal(str(value)))
    printed: dict[str, list[Decimal]] = {"registration_charges": [], "insurance_amount": []}
    for document_type, field_key, key in (("rto_challan", "grand_total_amount", "registration_charges"),
                                          ("insurance_cover", "premium_amount", "insurance_amount")):
        for value in connection.execute(
            text(
                """
                SELECT f.effective_value #>> '{}' FROM auditcore.journey_document_extracted_fields f
                JOIN auditcore.evidence e ON e.tenant_id=f.tenant_id AND e.journey_id=f.journey_id
                 AND e.di_document_id=f.di_document_id AND e.association_status='ACTIVE' AND e.document_type_key=:type
                WHERE f.tenant_id=:t AND f.journey_id=:j AND f.field_key=:field
                """
            ),
            {"t": tenant_id, "j": journey_id, "type": document_type, "field": field_key},
        ).scalars().all():
            amount = _amount(value)
            if amount is not None and amount > 0:
                printed[key].append(amount)
    return {"ex_showroom_price": tuple(prices), **{k: tuple(v) for k, v in printed.items()}}


def journey_cost_sheet(connection: Connection, *, tenant_id: str, journey_id: UUID,
                       sheets: list[dict[str, Any]] | None = None) -> tuple[CostSheetRead | None, Combined]:
    """The journey's cost sheet: every copy on file combined (combine_cost_sheets)."""
    if sheets is None:
        sheets = load_ledger_documents(connection, tenant_id=tenant_id, journey_id=journey_id,
                                       document_type=COST_SHEET_TYPE)
    if len(sheets) < 2:
        return combine_cost_sheets(sheets)
    return combine_cost_sheets(sheets, proof=_proof_figures(connection, tenant_id=tenant_id, journey_id=journey_id))


# The money the NDC lists as received, line by line (product owner
# 2026-11-04: an NDC receipt line with no receipt document counts as paid,
# as the customer ledger's do) -- the lines read_statement reads as received,
# not the finance D/O (the loan), the trade-in (the old vehicle), refunds or a
# cash shortage.
_NOT_MONEY_IN = re.compile(r"(REFUND|CASH SHORTAGE)( .*)?")
_MR_NUMBER = re.compile(r".*\b(?:MR\.? ?NO\.?|RECEIPT)\s*([A-Z0-9/-]*\d[A-Z0-9/-]*).*")
_NUMBERED_RECEIPT = re.compile(r"RECEIPT (NO\.? ?)?[A-Z0-9/-]*\d{3,}[A-Z0-9/-]*")
_PLANNED_BOOKING = re.compile(r"BOOKING AMOUNT")
_PLANNED_FINANCE = re.compile(r"FINANCE AMOUNT")
_SAME_AMOUNT = Decimal(10)
_RECEIPT_ROW = re.compile(r"RECEIPT\b.*")
_PLAN_ROW = re.compile(r"BOOKING AMOUNT|FINANCE AMOUNT|DOWN ?PAYMENT.*|FINAL PAYMENT")
_BANK_WORDS = re.compile(r".*\b(BANK|NEFT|RTGS|IMPS|UPI|ONLINE|CHEQUE|PHONE ?PAY|GPAY)\b.*")


def statement_received_lines(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], Decimal]:
    """The NDC's received lines, each with its amount, date and money receipt
    number when it prints one; and the customer's money they add up to."""
    from audit_core.uc03_p2_dates import parse_extracted_date

    out = []
    for row, amount in read_statement(rows).received:
        label = _label(row.get("particulars_raw"))
        number = _MR_NUMBER.fullmatch(label)
        mode = "CASH" if label.startswith("CASH") else "BANK_TRANSFER" if _BANK_WORDS.fullmatch(label) else "OTHERS"
        out.append({"amount": amount, "date": parse_extracted_date(row.get("entry_date")),
                    "number": number.group(1) if number else None,
                    "particulars": str(row.get("particulars_raw") or "").strip(), "voucherType": "NDC", "mode": mode})
    return out, sum((line["amount"] for line in out), Decimal(0))


def journey_statement_received_lines(connection: Connection, *, tenant_id: str, journey_id: UUID
                                     ) -> tuple[list[dict[str, Any]], Decimal, str | None]:
    """The received lines of the NDC the Deal reads, never added across
    copies: the standing copy's, else the newest other page's that lists any
    (as combine_statements takes the money received); their total; and that
    document."""
    documents = load_ledger_documents(connection, tenant_id=tenant_id, journey_id=journey_id)
    forms = [(d, rows) for d in documents for rows in [line_rows(d["fields"].get("line_items"))]
             if statement_kind(rows) == KIND_FORM]
    _, copies = combine_statements(forms)
    if copies.primary is None:
        return [], Decimal(0), None
    rows_of = {id(d): rows for d, rows in forms}
    for document in [copies.primary, *[d for d in copies.used if d is not copies.primary]]:
        lines, total = statement_received_lines(rows_of[id(document)])
        if lines:
            return lines, total, str(document["documentId"])
    return [], Decimal(0), None


def cost_sheet_discount(connection: Connection, *, tenant_id: str, journey_id: UUID) -> tuple[Decimal, str] | None:
    """The cost sheet's discount total (one figure, its types not printed) and
    the document it stands from, when the cost sheet prints one."""
    sheet, copies = journey_cost_sheet(connection, tenant_id=tenant_id, journey_id=journey_id)
    if sheet is None or sheet.discount_total is None or copies.primary is None:
        return None
    origin = copies.origin.get(("SHEET", "discount_total"), copies.primary)
    return sheet.discount_total, str(origin["documentId"])


def _unnamed_discount_total(fields: dict[str, Any]) -> Decimal | None:
    """The discount one NDC copy prints as a single figure: its "Less: Discount" /
    Discount Details total, or a Discount Details box read as one amount with no
    label and no rows."""
    for key in ("discount_value", "discount_details_total"):
        printed = _amount(fields.get(key))
        if printed is not None and printed > 0:
            return printed
    raw = fields.get("discount_details")
    if raw in (None, "", "null") or isinstance(raw, (list, dict)) or line_rows(raw):
        return None
    amount = _amount(raw)
    return amount if amount is not None and amount > 0 else None


def statement_unnamed_discount(connection: Connection, *, tenant_id: str, journey_id: UUID
                               ) -> tuple[Decimal, str] | None:
    """The NDC's discount when it prints it as one figure and names no discount
    row, and the copy it stands from; None when the NDC names any discount, prints
    none, or prints one that is not below the vehicle price it charges (a misread).

    29 Nov 2026 (product owner: "discounts shown at one place but audit summary it
    is not"). Live, UTK-PP-261023-008: the NDC's Discount Details box read
    "25000", no label. Only labelled rows were taken (``_discount_detail_rows``),
    so the Deal counted no discount at all, set the Tally invoice's Rs 17,999.72 and
    Rs 7,000 aside as "not on the NDC" and showed a net payable Rs 25,000 too high.
    The cost sheet standing in for the NDC already counts such a total
    (``cost_sheet_discount``); the NDC's own was never read. One such NDC among the
    1,475 bookings with an NDC on that day."""
    documents = load_ledger_documents(connection, tenant_id=tenant_id, journey_id=journey_id)
    forms = [(d, rows) for d in documents for rows in [line_rows(d["fields"].get("line_items"))]
             if statement_kind(rows) == KIND_FORM]
    statement, copies = combine_statements(forms)
    if statement is None or copies.primary is None or statement.discounts:
        return None
    price = statement.components.get("ex_showroom_price")
    for document in [copies.primary, *[d for d in copies.used if d is not copies.primary]]:
        total = _unnamed_discount_total(document["fields"])
        if total is not None and price is not None and total < price:
            return total, str(document["documentId"])
    return None


def standing_figures(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, dict[tuple[str, str], str | None]]:
    """For the Deal: every figure the dealer's books give now, as (line kind,
    key) -> the document it stands from, by source type -- exactly what
    sync_account_statement records: the NDC's lines, benefits and printed
    totals; the ERP settlement's charges (no NDC); the Tally ledger's postings
    (recorded under no document); the cost sheet's lines.

    A recorded figure of these types that is not here was set by an earlier
    reading and no longer stands: the service role may not delete source rows,
    so a re-read leaves the first reading's rows behind (live 2026-11-03: an
    NDC whose reading was cleared still showed its first reading's
    Rs 21,75,000 corporate discount and Rs 1,51,000 registration)."""
    documents = load_ledger_documents(connection, tenant_id=tenant_id, journey_id=journey_id)
    parsed = [(d, rows, statement_kind(rows)) for d in documents for rows in [line_rows(d["fields"].get("line_items"))]]
    statement, copies = combine_statements([(d, rows) for d, rows, kind in parsed if kind == KIND_FORM])
    ledger: dict[tuple[str, str], str | None] = {}
    if statement is not None and copies.primary is not None:
        for kind, figures in (("COMMERCIAL", statement.components), ("DISCOUNT", statement.discounts)):
            for key in figures:
                ledger[(kind, key)] = str(copies.origin.get((kind, key), copies.primary)["documentId"])
        for key, _amount, origin in _declared_figures(statement, copies):
            ledger[("COMMERCIAL", key)] = str(origin["documentId"])
    settlement: dict[tuple[str, str], str | None] = {}
    settlements = [(d, rows) for d, rows, kind in parsed if kind == KIND_ERP]
    if statement is None and settlements:
        erp_document, erp_rows = settlements[0]
        settlement = {("COMMERCIAL", key): str(erp_document["documentId"])
                      for key in read_erp_settlement(erp_rows).components}
    tallies = [(d, rows) for d, rows, kind in parsed if kind == KIND_TALLY]
    tally: dict[tuple[str, str], str | None] = {}
    if tallies:
        read = read_tally_lines(combined_tally_rows(tallies))
        tally = {(kind, key): None for kind, figures in (("COMMERCIAL", read.components), ("DISCOUNT", read.discounts))
                 for key in figures}
    sheet, sheet_copies = journey_cost_sheet(connection, tenant_id=tenant_id, journey_id=journey_id)
    cost: dict[tuple[str, str], str | None] = {}
    if sheet is not None:
        cost = {("COMMERCIAL", key): str(sheet_copies.origin[("COMMERCIAL", key)]["documentId"])
                for key in sheet.components}
    return {ACCOUNT_STATEMENT_TYPE: ledger, SETTLEMENT_SOURCE_TYPE: settlement, TALLY_LEDGER_TYPE: tally,
            COST_SHEET_TYPE: cost}


# ── the journey ──────────────────────────────────────────────────────────────
def load_ledger_documents(
    connection: Connection, *, tenant_id: str, journey_id: UUID, document_type: str = ACCOUNT_STATEMENT_TYPE,
) -> list[dict[str, Any]]:
    """Every ACTIVE document of this type (the customer ledger unless told
    otherwise) of the Journey, newest first, with its fields as the PC left them."""
    # Asked for many times in one worker job: answered once per job (audit_core.job_reads).
    rows = job_reads.rows(
        connection,
        """
            SELECT e.evidence_id, e.di_document_id, e.linked_at_utc, f.field_key, f.effective_value
            FROM auditcore.evidence e
            JOIN auditcore.journey_document_extracted_fields f
              ON f.tenant_id=e.tenant_id AND f.journey_id=e.journey_id AND f.di_document_id=e.di_document_id
            WHERE e.tenant_id=:t AND e.journey_id=:j AND e.association_status='ACTIVE'
              AND e.document_type_key = :type
            ORDER BY e.linked_at_utc DESC, e.di_document_id, f.field_key, f.source_fact_version
            """,
        {"t": tenant_id, "j": journey_id, "type": document_type},
    )
    documents: dict[str, dict[str, Any]] = {}
    for row in rows:
        doc = documents.setdefault(str(row["di_document_id"]), {
            "documentId": row["di_document_id"], "evidenceId": row["evidence_id"],
            "linkedAtUtc": row["linked_at_utc"], "fields": {},
        })
        if row["effective_value"] not in (None, "", "null"):
            doc["fields"][str(row["field_key"])] = row["effective_value"]
    for doc in documents.values():
        details = _discount_detail_rows(doc["fields"])
        if details:
            doc["fields"]["line_items"] = [*line_rows(doc["fields"].get("line_items")), *details]
        if document_type == ACCOUNT_STATEMENT_TYPE:
            # a thousands comma read as a "1" (7,000 read 71000), put back only
            # when the dealer's printed totals then add up (uc03_statement_misreads)
            from audit_core.uc03_statement_misreads import repair_comma_misreads

            doc["fields"], doc["commaMisreads"] = repair_comma_misreads(doc["fields"])
    return list(documents.values())


# A statement's own printed figures: what shows that a page was an NDC / account
# statement even when none of its rows was read.
_PRINTED_TOTALS = ("total_cost", "total_receipts", "net_value", "gross_value", "balance_amount")


def unread_statements(documents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The NDC copies on file of which Document Intelligence read the printed
    totals but none of the rows (product owner 2026-11-04: "all these should
    have been identified"). Live on 4 Nov: 57 copies on 46 bookings, Utkal's
    "Final Vehicle Accounts Statement" among them, whose Deal then fell back to
    the invoice without a word."""
    out = []
    for document in documents:
        fields = document["fields"]
        if line_rows(fields.get("line_items")):
            continue
        printed = {key: _amount(fields.get(key)) for key in _PRINTED_TOTALS}
        printed = {key: amount for key, amount in printed.items() if amount is not None and amount > 0}
        if printed:
            out.append({"documentId": str(document["documentId"]), "evidenceId": str(document.get("evidenceId") or ""),
                        "title": str(fields.get("statement_title") or "").strip('"') or None,
                        "printed": {key: str(amount) for key, amount in printed.items()}})
    return out


def statement_reading(connection: Connection, *, tenant_id: str, journey_id: UUID) -> dict[str, Any]:
    """Whether the Journey's NDC was read: ``read`` when a copy's rows were
    read as a statement form, and the copies with printed totals but no rows."""
    documents = load_ledger_documents(connection, tenant_id=tenant_id, journey_id=journey_id)
    read = any(statement_kind(line_rows(d["fields"].get("line_items"))) == KIND_FORM for d in documents)
    return {"read": read, "unread": unread_statements(documents)}


def _discount_detail_rows(fields: dict[str, Any]) -> list[dict[str, Any]]:
    """The statement's discounts read into ``discount_details`` (label and
    amount) rather than among its line items, as credit rows the reader takes
    like any other (2026-11-04, independent check: UTKAL NDCs' "Corporate
    Discount" 5,000, "Exchange Loyalty" 20,000, "Other Discount" 10,000 were
    never counted, and the invoice's matching discounts were set aside as
    not on the statement). A detail the line items already carry -- the same
    amount on a row of the same benefit -- is not added again."""
    raw = fields.get("discount_details")
    details = line_rows(raw) if raw not in (None, "", "null") else []
    if not details:
        return []
    existing = line_rows(fields.get("line_items"))

    # A row already merged from the box (load_ledger_documents) is named as a box row, so
    # merging the same fields a second time adds nothing.
    taken = {(discount_named(_label(r.get("particulars_raw")), boxed=bool(r.get("discount_detail")))
              or _label(r.get("particulars_raw")),
              _amount(r.get("credit_amount")) or _amount(r.get("debit_amount"))) for r in existing}
    out = []
    for detail in details:
        label, amount = _label(detail.get("label") or detail.get("name")), _amount(detail.get("amount"))
        if not label or amount is None or amount == 0:
            continue
        if ((discount_named(label, boxed=True) or label), abs(amount)) in taken:
            continue
        out.append({"particulars_raw": detail.get("label") or detail.get("name"), "credit_amount": abs(amount),
                    "discount_detail": True})
    return out


def _write_discount(
    connection: Connection, *, tenant_id: str, journey_id: UUID, key: str, amount: Decimal | None,
    document_id: Any, evidence_id: Any,
) -> None:
    """Set one discount's actual from the statement (None clears an actual the
    statement set earlier). The entitlement on the row is never touched."""
    existing = connection.execute(
        text(
            """
            SELECT discount_application_id, actual_discount_amount, details
            FROM auditcore.discount_applications
            WHERE tenant_id=:t AND journey_id=:j AND discount_key=:k
            ORDER BY created_at_utc DESC LIMIT 1 FOR UPDATE
            """
        ),
        {"t": tenant_id, "j": journey_id, "k": key},
    ).mappings().one_or_none()
    details = {"origin": ORIGIN, "sourceDocumentType": ACCOUNT_STATEMENT_TYPE,
               "sourceDocumentId": str(document_id) if document_id else None}
    if existing is not None:
        current = existing["details"] if isinstance(existing["details"], dict) else {}
        if amount is None and current.get("origin") != ORIGIN:
            return  # not ours to clear
        if existing["actual_discount_amount"] == amount and current.get("origin") == ORIGIN:
            return
        connection.execute(
            text(
                """
                UPDATE auditcore.discount_applications
                SET actual_discount_amount=:amount,
                    actual_source_kind=CASE WHEN CAST(:amount AS numeric) IS NULL THEN NULL ELSE 'EVIDENCE' END,
                    source_evidence_id=CAST(:evidence AS uuid),
                    details=CAST(:details AS jsonb), updated_at_utc=now()
                WHERE tenant_id=:t AND discount_application_id=:id
                """
            ),
            {"t": tenant_id, "id": existing["discount_application_id"], "amount": amount,
             "evidence": evidence_id if amount is not None else None,
             "details": json.dumps({**current, **details})},
        )
        return
    if amount is None:
        return
    connection.execute(
        text(
            """
            INSERT INTO auditcore.discount_applications (
                tenant_id, journey_id, discount_key, actual_discount_amount, actual_source_kind,
                source_evidence_id, details
            ) VALUES (:t, :j, :k, :amount, 'EVIDENCE', CAST(:evidence AS uuid), CAST(:details AS jsonb))
            """
        ),
        {"t": tenant_id, "j": journey_id, "k": key, "amount": amount, "evidence": evidence_id,
         "details": json.dumps(details)},
    )


def _withdraw_invoice_actuals(connection: Connection, *, tenant_id: str, journey_id: UUID) -> int:
    """Clear the Deal's canonical actuals an invoice set (idempotent). The
    invoice's per-document source rows cannot be deleted by the runtime role;
    the Deal view drops them for this Project, and migration 0162 removed the
    ones that existed when the policy was set."""
    types = sorted(INVOICE_SOURCE_TYPES)
    lines = connection.execute(
        text(
            """
            UPDATE auditcore.commercial_lines
            SET actual_amount=NULL, actual_source_kind=NULL, source_evidence_id=NULL,
                source_reference=NULL, updated_at_utc=now()
            WHERE tenant_id=:t AND journey_id=:j AND source_reference IS NOT NULL
              AND lower(split_part(source_reference, ':', 1)) = ANY(:types)
            """
        ),
        {"t": tenant_id, "j": journey_id, "types": types},
    ).rowcount
    discounts = connection.execute(
        text(
            """
            UPDATE auditcore.discount_applications
            SET actual_discount_amount=NULL, actual_source_kind=NULL, source_evidence_id=NULL,
                updated_at_utc=now()
            WHERE tenant_id=:t AND journey_id=:j
              AND details->>'origin' IN ('INVOICE_MATERIALIZATION', 'INVOICE_WITHDRAWN')
              AND actual_discount_amount IS NOT NULL
            """
        ),
        {"t": tenant_id, "j": journey_id},
    ).rowcount
    return int(lines or 0) + int(discounts or 0)


def _latest(tallies: list[tuple[dict[str, Any], list[dict[str, Any]]]]) -> dict[str, Any]:
    """The newest Tally ledger page on file: the document its figures are
    recorded under."""
    return max((d for d, _ in tallies), key=lambda d: (
        d.get("linkedAtUtc").timestamp() if hasattr(d.get("linkedAtUtc"), "timestamp") else 0.0))


def _record_tally_lines(
    connection: Connection, *, tenant_id: str, journey_id: UUID,
    tallies: list[tuple[dict[str, Any], list[dict[str, Any]]]], unread: bool = False,
) -> int:
    """One row per line, under no document id (the ledger's pages are read
    together), tied to the newest page's evidence: a re-read overwrites it,
    and it stops counting once that page is no longer on file
    (ACTIVE_SOURCE_CONDITION) or the ledger no longer gives the line
    (withdraw_unreported). Never deleted: the service role may not delete
    source rows (live 2026-11-02: a DELETE here failed every statement sync)."""
    from audit_core.uc03_deal_source_history import (
        record_source_value,
        withdraw_unreported,
    )

    reported: set[tuple[str, str, str | None]] = set()
    if tallies:
        origin = _latest(tallies)
        read = read_tally_lines(combined_tally_rows(tallies))
        for kind, figures in (("COMMERCIAL", read.components), ("DISCOUNT", read.discounts)):
            for key, amount in sorted(figures.items()):
                record_source_value(
                    connection, tenant_id=tenant_id, journey_id=journey_id, line_kind=kind, component_key=key,
                    source_document_type=TALLY_LEDGER_TYPE, amount=amount, evidence_id=origin["evidenceId"],
                    document_id=None,
                )
                reported.add((kind, key, None))
    # A line the ledger gave on an earlier reading and no longer gives stops counting --
    # unless a ledger page on file could not be read at all (``unread``): a failed reading
    # says nothing about what the ledger prints, so its earlier lines stand.
    withdraw_unreported(connection, tenant_id=tenant_id, journey_id=journey_id,
                        source_document_type=TALLY_LEDGER_TYPE, reported=reported,
                        keep_all=unread and not reported)
    return len(reported)


def _stale_statement_rows(
    connection: Connection, *, tenant_id: str, journey_id: UUID, keep_components: set[str],
    keep_discounts: set[str],
) -> None:
    """A figure the statement set earlier but no longer gives (the document was
    replaced, or re-read) stops standing: its canonical actual is cleared; the
    per-source row is overwritten with the next reading or filtered when its
    document is no longer active."""
    for key in connection.execute(
        text(
            """
            SELECT component_key FROM auditcore.commercial_lines
            WHERE tenant_id=:t AND journey_id=:j AND lower(split_part(source_reference, ':', 1)) = :type
            """
        ),
        {"t": tenant_id, "j": journey_id, "type": ACCOUNT_STATEMENT_TYPE},
    ).scalars().all():
        if key in keep_components:
            continue
        connection.execute(
            text(
                """
                UPDATE auditcore.commercial_lines
                SET actual_amount=NULL, actual_source_kind=NULL, source_evidence_id=NULL,
                    source_reference=NULL, updated_at_utc=now()
                WHERE tenant_id=:t AND journey_id=:j AND component_key=:k
                """
            ),
            {"t": tenant_id, "j": journey_id, "k": key},
        )
    for key in connection.execute(
        text(
            """
            SELECT discount_key FROM auditcore.discount_applications
            WHERE tenant_id=:t AND journey_id=:j AND details->>'origin' = :origin
            """
        ),
        {"t": tenant_id, "j": journey_id, "origin": ORIGIN},
    ).scalars().all():
        if key not in keep_discounts:
            _write_discount(connection, tenant_id=tenant_id, journey_id=journey_id, key=key, amount=None,
                            document_id=None, evidence_id=None)


def _task_key(kind: str, journey_id: UUID) -> str:
    return f"{kind.lower().replace('_', '-')}:{journey_id}"


def _raise_task(
    connection: Connection, *, tenant_id: str, journey_id: UUID, task_type: str, title: str, description: str,
    reference: dict[str, Any], severity: str = "CRITICAL",
) -> None:
    from audit_core.uc03_p2_registry import get_registry
    from audit_core.uc03_p2_task_producer import raise_or_refresh

    raise_or_refresh(
        connection, tenant_id=tenant_id, journey_id=journey_id, dedupe_key=_task_key(task_type, journey_id),
        task_type=task_type, source_type="RESOLVER", source_code=task_type, title=title,
        description=description, reference={"sourceCode": task_type, **reference}, severity=severity,
        registry=get_registry(),
    )


def _resolve_task(connection: Connection, *, tenant_id: str, journey_id: UUID, task_type: str,
                  evidence: dict[str, Any]) -> None:
    from audit_core.uc03_p2_task_producer import resolve_if_open

    resolve_if_open(connection, tenant_id=tenant_id, journey_id=journey_id,
                    dedupe_key=_task_key(task_type, journey_id), evidence=evidence)


def _json_amounts(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: _json_amounts(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_amounts(v) for v in value]
    return value


# The statement's printed figures recorded as the Deal's declared totals
# (uc03_p2_journey360._DECLARED_TOTAL_KEYS), from the copy standing as the
# statement.
DECLARED_NET = "net_amount"
DECLARED_RECEIVED = "received_amount"
DECLARED_BALANCE = "balance_amount"
DECLARED_OLD_VEHICLE = "old_vehicle_value"


def _declared_figures(statement: StatementRead, copies: Combined) -> list[tuple[str, Decimal, dict[str, Any]]]:
    primary = copies.primary
    if primary is None:
        return []
    fields = primary["fields"]
    out: list[tuple[str, Decimal, dict[str, Any]]] = []
    net = statement_total(fields, statement)
    if net is not None:
        out.append((DECLARED_NET, net, copies.origin.get(("STATEMENT", "printed_total"), primary)))
    received = _amount(fields.get("total_receipts"))
    if received is not None and received > 0:
        out.append((DECLARED_RECEIVED, received, primary))
    balance = _amount(fields.get("balance_amount"))
    if balance is not None:
        out.append((DECLARED_BALANCE, balance, primary))
    if statement.old_vehicle_value is not None and statement.old_vehicle_value > 0:
        out.append((DECLARED_OLD_VEHICLE, statement.old_vehicle_value,
                    copies.origin.get(("STATEMENT", "old_vehicle_value"), primary)))
    return out


def sync_account_statement(
    connection: Connection, *, tenant_id: str, journey_id: UUID,
    stage_code: Literal["BOOKING", "DELIVERY"] = "DELIVERY", correlation_id: str = "",
) -> dict[str, int]:
    """Set the Journey's billed figures from its account statement, for a
    Project whose policy is ACCOUNT_STATEMENT. Idempotent. No statement on file:
    no billed figures, which is the product owner's rule ("if the given document
    is unavailable keep the invoice blank")."""
    from audit_core.uc03_deal_source_history import (
        record_source_value,
        upsert_commercial_actual,
        withdraw_unreported,
    )

    # Everything each source gives on this reading: what it gave before and no longer
    # gives is withdrawn at the end (2026-11-12).
    reported: dict[str, set[tuple[str, str, str | None]]] = {
        ACCOUNT_STATEMENT_TYPE: set(), SETTLEMENT_SOURCE_TYPE: set(), COST_SHEET_TYPE: set()}

    def note(source_type: str, kind: str, key: str, document_id: Any) -> None:
        reported[source_type].add((kind, key, str(document_id) if document_id else None))

    documents = load_ledger_documents(connection, tenant_id=tenant_id, journey_id=journey_id)
    parsed = [(d, line_rows(d["fields"].get("line_items"))) for d in documents]
    # A ledger document on file none of whose rows was read (the reading failed, or DI read
    # only its printed totals): it says nothing about what the paper prints, so the figures
    # an earlier reading of it gave are kept, never withdrawn (2026-11-12: four NDCs whose
    # rows did not parse lost every figure, their "Vehicle cost" included).
    unread_documents = {str(d["documentId"]) for d, rows in parsed if not rows}
    parsed = [(d, rows, statement_kind(rows)) for d, rows in parsed]
    forms = [(d, rows) for d, rows, kind in parsed if kind == KIND_FORM]
    tallies = [(d, rows) for d, rows, kind in parsed if kind == KIND_TALLY]

    cleared = _withdraw_invoice_actuals(connection, tenant_id=tenant_id, journey_id=journey_id)
    # Every statement copy on file is read; each figure comes from the copy
    # that gives it (combine_statements), recorded under that copy.
    statement, copies = combine_statements(forms)
    document = copies.primary
    keep_components = set(statement.components) if statement else set()
    keep_discounts = set(statement.discounts) if statement else set()
    lines_written = discounts_written = 0
    if statement and document:
        for key, amount in sorted(statement.components.items()):
            origin = copies.origin.get(("COMMERCIAL", key), document)
            record_source_value(
                connection, tenant_id=tenant_id, journey_id=journey_id, line_kind="COMMERCIAL", component_key=key,
                source_document_type=ACCOUNT_STATEMENT_TYPE, amount=amount, evidence_id=origin["evidenceId"],
                document_id=origin["documentId"],
            )
            note(ACCOUNT_STATEMENT_TYPE, "COMMERCIAL", key, origin["documentId"])
            if upsert_commercial_actual(
                connection, tenant_id=tenant_id, journey_id=journey_id, component_key=key, amount=amount,
                document_type=ACCOUNT_STATEMENT_TYPE, document_id=origin["documentId"],
                evidence_id=origin["evidenceId"], record=False,
            ):
                lines_written += 1
        for key, amount in sorted(statement.discounts.items()):
            origin = copies.origin.get(("DISCOUNT", key), document)
            record_source_value(
                connection, tenant_id=tenant_id, journey_id=journey_id, line_kind="DISCOUNT", component_key=key,
                source_document_type=ACCOUNT_STATEMENT_TYPE, amount=amount, evidence_id=origin["evidenceId"],
                document_id=origin["documentId"],
            )
            note(ACCOUNT_STATEMENT_TYPE, "DISCOUNT", key, origin["documentId"])
            _write_discount(connection, tenant_id=tenant_id, journey_id=journey_id, key=key, amount=amount,
                            document_id=origin["documentId"], evidence_id=origin["evidenceId"])
            discounts_written += 1
    _stale_statement_rows(connection, tenant_id=tenant_id, journey_id=journey_id,
                          keep_components=keep_components, keep_discounts=keep_discounts)
    # The statement's own totals as it prints them, and the old vehicle's value
    # it deducts: recorded beside the Deal (its declared totals), so the Deal is
    # set against them and the old vehicle counts as paid in kind (2026-11-02,
    # Deal defects 4 and 13). Never computed, never a charge.
    if statement and document:
        for key, amount, origin in _declared_figures(statement, copies):
            record_source_value(
                connection, tenant_id=tenant_id, journey_id=journey_id, line_kind="COMMERCIAL", component_key=key,
                source_document_type=ACCOUNT_STATEMENT_TYPE, amount=amount, evidence_id=origin["evidenceId"],
                document_id=origin["documentId"],
            )
            note(ACCOUNT_STATEMENT_TYPE, "COMMERCIAL", key, origin["documentId"])

    # No statement form, but the ERP settlement printout: its charges without a
    # GST split are recorded for the Deal under their own name (the Deal view
    # shows them billed; the cost sheet keeps standing in for the vehicle and
    # the discounts). Nothing canonical is set from it.
    settlements = [(d, rows) for d, rows, kind in parsed if kind == KIND_ERP]
    settlement_lines = 0
    settlement_read: StatementRead | None = None
    if statement is None and settlements:
        erp_document, erp_rows = settlements[0]
        settlement_read = read_erp_settlement(erp_rows)
        for key, amount in sorted(settlement_read.components.items()):
            record_source_value(
                connection, tenant_id=tenant_id, journey_id=journey_id, line_kind="COMMERCIAL", component_key=key,
                source_document_type=SETTLEMENT_SOURCE_TYPE, amount=amount, evidence_id=erp_document["evidenceId"],
                document_id=erp_document["documentId"],
            )
            note(SETTLEMENT_SOURCE_TYPE, "COMMERCIAL", key, erp_document["documentId"])
            settlement_lines += 1

    # The customer ledger's own charges and credit-note benefits, recorded for
    # the Deal under their own name: below the NDC and the cost sheet, above
    # the invoices (product owner 2026-11-02). Rewritten on every sync.
    tally_lines = _record_tally_lines(connection, tenant_id=tenant_id, journey_id=journey_id, tallies=tallies,
                                      unread=bool(unread_documents))

    # The cost sheet: its lines are recorded for the Deal (shown as the cost
    # sheet's, standing in the billed column only when no NDC is on file -- see
    # uc03_p2_journey360), and compared with the NDC when both are in.
    sheets = load_ledger_documents(connection, tenant_id=tenant_id, journey_id=journey_id,
                                   document_type=COST_SHEET_TYPE)
    sheet, sheet_copies = journey_cost_sheet(connection, tenant_id=tenant_id, journey_id=journey_id, sheets=sheets)
    if sheet is not None:
        for key, amount in sorted(sheet.components.items()):
            origin = sheet_copies.origin[("COMMERCIAL", key)]
            record_source_value(
                connection, tenant_id=tenant_id, journey_id=journey_id, line_kind="COMMERCIAL", component_key=key,
                source_document_type=COST_SHEET_TYPE, amount=amount, evidence_id=origin["evidenceId"],
                document_id=origin["documentId"],
            )
            note(COST_SHEET_TYPE, "COMMERCIAL", key, origin["documentId"])
    # A figure the NDC, the settlement printout or the cost sheet gave on an earlier reading
    # and no longer gives stops counting (SHI-SS-261027-024: a re-read NDC with no insurance
    # row kept "insurance Rs 82,000" in the Deal and the insurance in-house).
    # A cost sheet copy on file that gave no line at all on this reading is unread too.
    unread_sheets = {str(d["documentId"]) for d in sheets if not read_cost_sheet(d["fields"]).components}
    keep = {
        ACCOUNT_STATEMENT_TYPE: (unread_documents, False),
        # The settlement printout is a ledger document: with one on file unread and no
        # settlement figure this pass, its earlier figures stand.
        SETTLEMENT_SOURCE_TYPE: (unread_documents, bool(unread_documents) and not reported[SETTLEMENT_SOURCE_TYPE]),
        COST_SHEET_TYPE: (unread_sheets, False),
    }
    withdrawn = sum(
        withdraw_unreported(connection, tenant_id=tenant_id, journey_id=journey_id, source_document_type=source_type,
                            reported=keys, keep_documents=keep[source_type][0], keep_all=keep[source_type][1])
        for source_type, keys in reported.items())
    differences = (cost_sheet_differences(statement, document["fields"], sheet)
                   if statement is not None and document is not None and sheet is not None else [])
    if differences:
        _raise_task(
            connection, tenant_id=tenant_id, journey_id=journey_id, task_type=COST_SHEET_DIFFERENCE_TASK,
            title="Cost sheet and NDC differ",
            description=(
                "The cost sheet and the NDC (account statement) on this booking differ by more than Rs 100 on: "
                + _difference_text(differences) + ". For information: the NDC is the Deal's figure. Check which is "
                "right and close this task with a comment."
            ),
            reference=_json_amounts({"differences": differences,
                                     "ndcDocumentId": str(document["documentId"]) if document else None,
                                     "costSheetDocumentId": (str(sheet_copies.primary["documentId"])
                                                             if sheet_copies.primary else None)}),
            severity="HIGH",
        )
    else:
        _resolve_task(connection, tenant_id=tenant_id, journey_id=journey_id, task_type=COST_SHEET_DIFFERENCE_TASK,
                      evidence={"ndcOnFile": statement is not None, "costSheetOnFile": sheet is not None})

    # Copies of the NDC, or of the cost sheet, that give a figure differently:
    # for information, the PC closes it with a comment.
    copy_differences = [{**d, "document": "NDC"} for d in copies.differences] + [
        {**d, "document": "Cost sheet"} for d in sheet_copies.differences]
    if copy_differences:
        _raise_task(
            connection, tenant_id=tenant_id, journey_id=journey_id, task_type=COPIES_DIFFERENCE_TASK,
            title="Copies of the NDC or cost sheet differ",
            description=(
                "More than one copy of the NDC or of the cost sheet is on file and they differ by more than "
                "Rs 100 on: " + "; ".join(f"{d['document']} {_copies_text([d])}" for d in copy_differences)
                + ". For information: the latest dated copy that prints the vehicle line gives the Deal's "
                "figures. Check which is right and close this task with a comment."
            ),
            reference=_json_amounts({"differences": copy_differences}),
            severity="HIGH",
        )
    else:
        _resolve_task(connection, tenant_id=tenant_id, journey_id=journey_id, task_type=COPIES_DIFFERENCE_TASK,
                      evidence={"statementCopies": len(forms), "costSheetCopies": len(sheets)})

    # An NDC is on file but none of its rows was read, only its printed totals
    # (2026-11-04): CRITICAL. Without it the Deal has no NDC figure at all and
    # every line shown is the invoice's (marked * on screen), so it is said
    # plainly instead of the Deal falling back without a word.
    unread = unread_statements(documents) if statement is None else []
    if unread:
        totals = "; ".join(", ".join(f"{k.replace('_', ' ')} Rs {v}" for k, v in u["printed"].items()) for u in unread)
        _raise_task(
            connection, tenant_id=tenant_id, journey_id=journey_id, task_type=NO_EX_SHOWROOM_TASK,
            title="NDC on file but not read",
            description=(
                "This Project takes the Deal from the dealer's NDC (account statement). "
                f"{len(unread)} NDC cop{'y' if len(unread) == 1 else 'ies'} on file printed totals ({totals}) "
                "but none of the rows (vehicle cost, TCS, insurance, receipts, discounts) was read, so the Deal "
                "has no NDC figures: what it shows is from the invoice (marked *) and no discount counts. Have "
                "the NDC read again or correct its reading."
                + (" A cost sheet is on file and stands in for it meanwhile." if sheet is not None else "")
            ),
            reference=_json_amounts({"unread": unread}),
            # The cost sheet stands in for the NDC (product owner 2026-10-28): HIGH, else CRITICAL.
            severity="HIGH" if sheet is not None else "CRITICAL",
        )
    # A statement is on file but its vehicle line was not read: CRITICAL, and it
    # says which lines were read (the Deal has no ex-showroom for this Journey).
    elif statement is not None and "ex_showroom_price" not in statement.components:
        _raise_task(
            connection, tenant_id=tenant_id, journey_id=journey_id, task_type=NO_EX_SHOWROOM_TASK,
            title="Account statement on file but its vehicle line was not read",
            description=(
                "This Project takes the Deal from the dealer's account statement. The statement on file has no "
                "ex-showroom / vehicle cost line that could be read, so the Deal has no billed vehicle price. "
                "Correct the reading of the statement."
            ),
            reference=_json_amounts({"linesRead": sorted(statement.components), "unmapped": statement.unmapped,
                                     "conflicts": statement.conflicts}),
        )
    else:
        _resolve_task(connection, tenant_id=tenant_id, journey_id=journey_id, task_type=NO_EX_SHOWROOM_TASK,
                      evidence={"statementRead": statement is not None})

    # A FASTag row of more than Rs 600 (2026-11-18): a person checks the reading.
    to_verify = [*(statement.verify if statement is not None else []),
                 *(settlement_read.verify if settlement_read is not None else [])]
    if to_verify:
        _raise_task(
            connection, tenant_id=tenant_id, journey_id=journey_id, task_type=FASTAG_VERIFY_TASK,
            title="Check the FASTag line on the NDC",
            description=(
                "A FASTag costs at most Rs 600, but the NDC's FASTag row reads "
                + "; ".join(f"Rs {v['amount']:,.0f} (\"{v['label']}\")" for v in to_verify)
                + ". Another charge may be written on the FASTag row (certificate of deposit, choice number, VLTD) "
                "or the figure is misread. Until checked it counts as an other charge, not as FASTag. Correct the "
                "reading, or close this task with what the charge is."
            ),
            reference=_json_amounts({"rows": to_verify}),
            severity="HIGH",
        )
    else:
        _resolve_task(connection, tenant_id=tenant_id, journey_id=journey_id, task_type=FASTAG_VERIFY_TASK,
                      evidence={"statementRead": statement is not None})

    # The Tally ledger validates the statement.
    deviations: list[dict[str, Any]] = []
    if statement is not None and tallies:
        rows = combined_tally_rows(tallies)
        deviations = tally_deviations(statement, tally_postings(rows)) + tally_line_deviations(
            statement, read_tally_lines(rows))
    if deviations:
        _raise_task(
            connection, tenant_id=tenant_id, journey_id=journey_id, task_type=TALLY_DEVIATION_TASK,
            title="Tally ledger disagrees with the account statement",
            description=(
                "The Tally ledger and the account statement on this Journey differ by more than Rs 100 on: "
                + ", ".join(d["line"] for d in deviations) + ". The account statement is the Deal's source of "
                "truth; find out which document is wrong."
            ),
            reference=_json_amounts({"deviations": deviations}),
        )
    else:
        _resolve_task(connection, tenant_id=tenant_id, journey_id=journey_id, task_type=TALLY_DEVIATION_TASK,
                      evidence={"tallyOnFile": bool(tallies)})

    logger.info(
        "account_statement_synced", tenant_id=tenant_id, journey_id=str(journey_id), correlation_id=correlation_id,
        statements=len(forms), tallies=len(tallies), tally_lines=tally_lines,
        components=len(keep_components), discounts=len(keep_discounts),
        unmapped=len(statement.unmapped) if statement else 0, conflicts=len(statement.conflicts) if statement else 0,
        old_vehicle_value=str(statement.old_vehicle_value) if statement and statement.old_vehicle_value else None,
        invoice_actuals_cleared=cleared, tally_deviations=len(deviations),
        cost_sheets=len(sheets), cost_sheet_differences=len(differences), settlement_lines=settlement_lines,
        copy_differences=len(copy_differences),
    )
    # commercialLines / discountApplications are the keys the invoice path
    # returns, which its callers read.
    return {"commercialLines": lines_written, "discountApplications": discounts_written,
            "statements": len(forms), "tallies": len(tallies), "invoiceActualsCleared": cleared,
            "unmapped": len(statement.unmapped) if statement else 0,
            "conflicts": len(statement.conflicts) if statement else 0, "tallyDeviations": len(deviations),
            "costSheetDifferences": len(differences), "sourceValuesWithdrawn": withdrawn}


def sync_if_source_of_truth(
    connection: Connection, *, tenant_id: str, journey_id: UUID,
    stage_code: Literal["BOOKING", "DELIVERY"] = "DELIVERY", correlation_id: str = "",
) -> dict[str, int] | None:
    """The hook the invoice materialiser calls: None for a Project that still
    takes its Deal from invoices, else the statement sync's counts."""
    if not account_statement_is_source_of_truth(connection, tenant_id=tenant_id):
        return None
    return sync_account_statement(connection, tenant_id=tenant_id, journey_id=journey_id,
                                  stage_code=stage_code, correlation_id=correlation_id)


# ── what the NDC charges, and what the ledgers post (2026-11-17/18) ─────────
# One reading for the Deal review job and the System remarks: the NDC's charges
# as read now, and what the Tally / DMS customer ledgers debit the customer for
# FASTag and RSA (shown for a person, never added: the NDC alone prices the deal,
# product owner 2026-11-15).
_LEDGER_FASTAG = re.compile(r"\bFAST[ -]?T?T?AGE?\b|\bFT/", re.IGNORECASE)
_LEDGER_RSA = re.compile(r"\bRSA\b|ROAD ?SIDE", re.IGNORECASE)


def ledger_postings(documents: list[dict[str, Any]]) -> dict[str, Decimal]:
    """What the Tally rows on file debit the customer for FASTag (``fastag``)
    and RSA (``rsa``): the largest copy's, copies not added up."""
    out: dict[str, Decimal] = {}
    for document in documents:
        rows = line_rows((document.get("fields") or {}).get("line_items"))
        if statement_kind(rows) != KIND_TALLY:
            continue
        found: dict[str, Decimal] = {}
        for row in rows:
            label = str(row.get("particulars_raw") or "")
            try:
                debit = Decimal(str(row.get("debit_amount"))) if row.get("debit_amount") not in (None, "") else None
            except (ArithmeticError, ValueError):
                debit = None
            if not debit or debit <= 0:
                continue
            if _LEDGER_FASTAG.search(label):
                found["fastag"] = found.get("fastag", Decimal(0)) + debit
            elif _LEDGER_RSA.search(label):
                found["rsa"] = found.get("rsa", Decimal(0)) + debit
        for key, amount in found.items():
            out[key] = max(out.get(key, Decimal(0)), amount)
    return out


def ndc_charges(connection: Connection, *, tenant_id: str, journey_id: UUID
                ) -> tuple[dict[str, Decimal] | None, dict[str, Decimal]]:
    """The NDC's charges as read now (None with no NDC / cost sheet read) and
    the ledgers' FASTag / RSA postings."""
    documents = load_ledger_documents(connection, tenant_id=tenant_id, journey_id=journey_id)
    parsed = [(d, rows, statement_kind(rows)) for d in documents
              if (rows := line_rows((d.get("fields") or {}).get("line_items")))]
    forms = [(d, rows) for d, rows, kind in parsed if kind == KIND_FORM]
    postings = ledger_postings(documents)
    # Read as the Deal reads them (sync_account_statement): the statement forms,
    # else the ERP settlement printout, else the cost sheet.
    statement = combine_statements(forms)[0] if forms else None
    if statement is not None:
        return dict(statement.components), postings
    settlements = [rows for _d, rows, kind in parsed if kind == KIND_ERP]
    if settlements:
        return dict(read_erp_settlement(settlements[0]).components), postings
    sheet, _copies = journey_cost_sheet(connection, tenant_id=tenant_id, journey_id=journey_id)
    return (dict(sheet.components) if sheet is not None else None), postings


_FREE_LINE_LABELS = {
    "accessories_cost": "Accessories", "extended_warranty_amount": "Extended warranty",
    "rsa_amount": "RSA", "fastag_amount": "FASTag",
}


def _rupee_text(amount: Decimal) -> str:
    whole = f"{amount:,.2f}".rstrip("0").rstrip(".")
    return f"Rs {whole}"


def free_row_text(row: dict[str, Any]) -> str:
    """One sentence for a row written FREE, the same on the Deal, the audit
    summary and the system remarks."""
    item = _FREE_LINE_LABELS.get(str(row["key"]), str(row["key"]))
    amount, free = Decimal(str(row["amount"])), row.get("free")
    written = f"\"{row['label']}\""
    if row.get("side") != "DR":
        return (f"{item} written FREE on the NDC ({written}, {_rupee_text(amount)}): given free, "
                "neither charged nor counted as a benefit.")
    if row.get("asValue"):
        return (f"{item} {_rupee_text(amount)} written FREE on the NDC ({written}) with no free amount: free up to "
                "the consumer scheme's accessories kit, the rest to be paid by the customer.")
    if row["key"] == "accessories_cost" and free is not None:
        free = Decimal(str(free))
        if free == amount:
            return f"{item} {_rupee_text(free)} given free on the NDC ({written}): billed at its value, the same value free."
        return (f"{item} {_rupee_text(free)} given free on the NDC ({written}): {_rupee_text(amount)} left to pay, "
                f"billed at {_rupee_text(amount + free)}.")
    return f"{item} written FREE on the NDC ({written}) and charged {_rupee_text(amount)}: no free amount is counted."


def ndc_free_rows(connection: Connection, *, tenant_id: str, journey_id: UUID) -> list[dict[str, Any]]:
    """The rows written FREE on the NDC the Deal reads (product owner
    2026-11-22), each with its sentence."""
    documents = load_ledger_documents(connection, tenant_id=tenant_id, journey_id=journey_id)
    forms = [(d, rows) for d in documents
             if (rows := line_rows((d.get("fields") or {}).get("line_items"))) and statement_kind(rows) == KIND_FORM]
    statement = combine_statements(forms)[0] if forms else None
    return [{**row, "text": free_row_text(row)} for row in (statement.free_rows if statement else [])]


__all__ = [
    "COPIES_DIFFERENCE_TASK",
    "COST_SHEET_DIFFERENCE_TASK",
    "COST_SHEET_KEYS",
    "COST_SHEET_TYPE",
    "DECLARED_BALANCE",
    "DECLARED_NET",
    "DECLARED_OLD_VEHICLE",
    "DECLARED_RECEIVED",
    "FASTAG_MAX",
    "FASTAG_VERIFY_TASK",
    "FREE_ACCESSORIES_KEY",
    "KIND_ERP",
    "KIND_FORM",
    "KIND_TALLY",
    "KIND_UNKNOWN",
    "NO_EX_SHOWROOM_TASK",
    "ORIGIN",
    "SCRAPPAGE_COD_KEY",
    "SCRAPPAGE_DEALER_KEY",
    "SETTLEMENT_SOURCE_TYPE",
    "TALLY_DEVIATION_TASK",
    "TALLY_LEDGER_TYPE",
    "CostSheetRead",
    "StatementRead",
    "chosen_copies",
    "combine_copies",
    "combine_cost_sheets",
    "combine_statements",
    "combined_tally_rows",
    "cost_sheet_differences",
    "cost_sheet_discount",
    "free_row_text",
    "ledger_postings",
    "line_rows",
    "load_ledger_documents",
    "ndc_charges",
    "ndc_free_rows",
    "read_cost_sheet",
    "read_erp_settlement",
    "read_statement",
    "read_tally_lines",
    "read_working",
    "standing_figures",
    "statement_kind",
    "statement_loan",
    "statement_reading",
    "sync_account_statement",
    "sync_if_source_of_truth",
    "tally_deviations",
    "tally_line_deviations",
    "tally_postings",
    "unread_statements",
]
