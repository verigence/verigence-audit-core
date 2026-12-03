"""A line the NDC gives twice with two amounts: one reading stands when the form's own
printed totals are met with it alone.

The reader takes one figure for one line. When two rows of a copy name the same line with
different amounts it takes neither and leaves the line for a person
(``StatementRead.conflicts``).

One of the amounts alone is taken when the copy does not add up as read, every printed total
adds up with that amount, and no other single amount does: the other amount is then not money
on the form at all, a second reading of the row (as a comma read as a "1",
uc03_statement_misreads). Only amounts read off the page are used.

Both amounts are never counted by this rule. It was tried on 2 Dec 2026 (every row counted
when only that made the totals add up) and withdrawn the same day against the papers: the
totals show that both amounts are money on the form, not that both belong to this line.
  * UTK-PP-261023-008: the "Other Discount (if any)" cell is written "7000 + 16000". Right.
  * ADI-SJ-261120-001: Rs 27 and Rs 6,000 on two rows of the payment section. Right.
  * UTK-SA-261105-003: Rs 20,000 and Rs 3,817 read as "Corporate Discount" are two money
    receipts, with their receipt numbers and dates, written across that row because the
    receipt rows were full. Counting both made a corporate discount of Rs 23,817 that was
    never given.
  * ADI-RD-261113-028: Rs 95,767 and Rs 1,78,564 read as two insurance rows are the
    insurance and the registration cost. Counting both made an insurance of Rs 2,74,331.
A discount, a receipt and a charge of the neighbouring row all meet the same printed total,
so such a line stays with a person, who sees the page.
"""
from __future__ import annotations

import itertools
from decimal import Decimal
from typing import Any

from audit_core.uc03_account_statement import (
    SAME_LINE_LEFT,
    SAME_LINE_MARK,
    line_rows,
    read_statement,
)

# Lines read twice on one copy beyond this are not tried, nor a line with more amounts.
_MAX_LINES = 2
_MAX_AMOUNTS = 3
ONE = "ONE_READING_STANDS"


def settle_same_line(fields: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """(the copy's fields with the readings left out marked, the lines settled). The fields
    unchanged and nothing settled unless exactly one reading makes every printed total add up."""
    from audit_core.uc03_statement_totals import statement_differences

    rows = line_rows(fields.get("line_items"))
    if not rows or any(row.get(SAME_LINE_MARK) for row in rows):
        return fields, []
    read = read_statement(rows)
    if not read.conflicts or not statement_differences(fields):
        return fields, []  # nothing read twice; or it adds up as it is, or is not judged
    by_line: dict[tuple[str, str, str], dict[Decimal, list[int | None]]] = {}
    for place, kind, key, row, amount in read.gave:
        by_line.setdefault((kind, key, row), {}).setdefault(amount, []).append(place)
    twice = sorted((line, amounts) for line, amounts in by_line.items() if len(amounts) > 1)
    if not twice or len(twice) > _MAX_LINES or any(
            len(amounts) > _MAX_AMOUNTS or None in [p for places in amounts.values() for p in places]
            for _, amounts in twice):
        return fields, []
    fitting: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []
    for choice in itertools.product(*[sorted(amounts) for _, amounts in twice]):
        marks: dict[int, str] = {}
        settled = []
        for ((kind, key, _), amounts), standing in zip(twice, choice, strict=True):
            for amount, places in amounts.items():
                if amount != standing:
                    for place in places:
                        marks[place] = SAME_LINE_LEFT  # type: ignore[index]
            settled.append({"kind": kind, "key": key, "amounts": sorted(amounts), "way": ONE, "amount": standing})
        trial = [{**row, SAME_LINE_MARK: marks[place]} if place in marks else row for place, row in enumerate(rows)]
        if statement_differences({**fields, "line_items": trial}) == []:
            fitting.append((trial, settled))
    if len(fitting) != 1:
        return fields, []  # no reading alone adds up, or more than one does: not chosen between
    trial, settled = fitting[0]
    return {**fields, "line_items": trial}, settled
