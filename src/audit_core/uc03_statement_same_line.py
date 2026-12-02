"""A line the NDC gives twice with two amounts, settled by the form's own printed totals.

The reader takes one figure for one line. When two rows of a copy name the same line with
different amounts it cannot tell two rows of the form (both count) from one row read twice
(one of them is right), so it takes neither and leaves the line for a person
(``StatementRead.conflicts``). The Deal then shows no figure for it at all.

Product owner, 29 Nov 2026 ("discounts shown at one place but audit summary it is not"),
UTK-PP-261023-008: Utkal's Discount Details box was read "Scheme Discount" Rs 18,000,
"Other Discount (if any)" Rs 7,000 and "Other Discount (if any)" Rs 16,000 -- the dealer wrote
a second other discount on the next row. Both other discounts were dropped; the money
received then missed the printed Total Receipts by exactly Rs 23,000, the two together.

The dealer's own printed totals decide it, as they decide a comma read as a "1"
(uc03_statement_misreads). A copy that does not add up and has such a line is tried each way:
every row counted (two rows of the form), or one of the amounts alone (the others a second
reading). The way is taken only when it makes every printed total add up and no other way
does; a copy that already adds up, prints no total, or adds up more than one way is left as
it is, and the line stays with a person. Nothing is worked out from the totals: only the
amounts read off the page are used.

Live, read only, 2 Dec 2026 (Mahindra Orissa, 1,855 NDC forms): 30 have a line read twice; 13 are
settled (12 with every row counting -- two insurance rows, two accessory rows, two discount
rows -- and 1 with one reading standing), and all 13 then add up. The other 17 stay with a person.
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
BOTH = "EVERY_ROW_COUNTS"
ONE = "ONE_READING_STANDS"


def _ways(amounts: list[Decimal]) -> list[tuple[str, Decimal | None]]:
    return [(BOTH, None), *[(ONE, amount) for amount in amounts]]


def settle_same_line(fields: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """(the copy's fields with the rows of such a line marked, the lines settled). The fields
    unchanged and nothing settled unless exactly one way makes every printed total add up."""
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
    for choice in itertools.product(*[_ways(sorted(amounts)) for _, amounts in twice]):
        marks: dict[int, str] = {}
        settled = []
        for ((kind, key, _), amounts), (way, standing) in zip(twice, choice, strict=True):
            ordered = sorted(amounts)
            if way == BOTH:
                for number, amount in enumerate(ordered[1:], start=2):
                    for place in amounts[amount]:
                        marks[place] = f"ROW{number}"  # type: ignore[index]
            else:
                for amount in ordered:
                    if amount != standing:
                        for place in amounts[amount]:
                            marks[place] = SAME_LINE_LEFT  # type: ignore[index]
            settled.append({"kind": kind, "key": key, "amounts": ordered, "way": way,
                            "amount": sum(ordered, Decimal(0)) if way == BOTH else standing})
        trial = [{**row, SAME_LINE_MARK: marks[place]} if place in marks else row for place, row in enumerate(rows)]
        if statement_differences({**fields, "line_items": trial}) == []:
            fitting.append((trial, settled))
    if len(fitting) != 1:
        return fields, []  # no way adds up, or more than one does: not chosen between
    trial, settled = fitting[0]
    return {**fields, "line_items": trial}, settled
