"""A DMS dump's reads of the Journeys it matched go to those Journeys by id (3 Dec 2026).

Found live that day: the three reads named the Journeys as text (CAST(journey_id AS text) =
ANY(...)), so the index on the Journey could not be used. Each dump read 1.3 GB of the Project's
values for the dates and fields of the few hundred Journeys it matched -- and the pull-request
check replays every dump in use, twice, on every pull request: 1,986 such reads and 930 s of
database time by 12:45 that day. Named as ids they return the same rows from those Journeys' own
pages, for the application's role as for the owner."""
from __future__ import annotations

from sqlalchemy import text
from test_duplicate_lookup_indexes import (  # noqa: F401
    _a_projects_worth_of_values,
    _pages,
    project,
)

from audit_core import uc03_p2_dms_dumps as dumps
from audit_core import uc03_p2_dms_field_sync as field_sync

_AS_ID = "f.journey_id = ANY(CAST(:js AS uuid[]))"
_AS_TEXT = "CAST(f.journey_id AS text) = ANY(:js)"


def _as_before(sql: str) -> str:
    assert _AS_ID in sql
    return sql.replace(_AS_ID, _AS_TEXT)


def test_the_reads_name_the_journeys_as_ids() -> None:
    for sql in (dumps._DATE_COPIES_SQL, field_sync._COPIES_SQL):
        assert _AS_ID in sql and "CAST(f.journey_id AS text) =" not in sql
    assert "r.journey_id = ANY(CAST(:js AS uuid[]))" in dumps._NEWER_DUMP_DATE_SQL
    assert "CAST(r.journey_id AS text) =" not in dumps._NEWER_DUMP_DATE_SQL
    # The index on a dump row's Journey holds only rows that have one: the read says so.
    assert "r.journey_id IS NOT NULL" in dumps._NEWER_DUMP_DATE_SQL


def test_they_return_the_rows_they_returned_from_those_journeys_pages(project) -> None:  # noqa: F811
    c, tenant, journeys = project
    _a_projects_worth_of_values(c, tenant, journeys)
    one = [journeys[0][0]]
    docs = ["booking_form", "booking_docket", "dealer_receipt", "customer_invoice_dms", "vehicle_rc", "pan_card"]
    reads = (
        (dumps._DATE_COPIES_SQL, {"t": tenant, "js": one, "fk": "delivery_date", "docs": docs}),
        (field_sync._COPIES_SQL, {"t": tenant, "js": one, "fks": ["chassis_number", "customer_name"], "docs": docs}),
    )
    for role in (None, "audit_core_runtime"):
        if role:
            c.execute(text(f"SET LOCAL ROLE {role}"))
        for sql, params in reads:
            now = [tuple(r) for r in c.execute(text(sql), params).all()]
            before = [tuple(r) for r in c.execute(text(_as_before(sql)), params).all()]
            assert now == before and now, (role, sql[:60])
            # Every Journey asked for, and a Journey the Project does not have: still the same.
            everyone = {**params, "js": [j for j, _ in journeys] + ["00000000-0000-0000-0000-000000000000"]}
            assert ([tuple(r) for r in c.execute(text(sql), everyone).all()]
                    == [tuple(r) for r in c.execute(text(_as_before(sql)), everyone).all()])
            # One Journey of fourteen: a third of the pages at most (live, a hundredth).
            assert _pages(c, sql, params) * 3 < _pages(c, _as_before(sql), params), (role, sql[:60])


def test_a_newer_dumps_dates_are_found_by_the_journeys_too(project) -> None:  # noqa: F811
    c, tenant, journeys = project
    now = dumps._NEWER_DUMP_DATE_SQL
    before = now.replace("r.journey_id IS NOT NULL AND r.journey_id = ANY(CAST(:js AS uuid[]))",
                         "CAST(r.journey_id AS text) = ANY(:js)")
    assert before != now
    params = {"t": tenant, "k": "BOOKING", "id": "00000000-0000-0000-0000-000000000000", "bd": "2026-11-01",
              "ua": None, "basis": "BOOKING_NUMBER", "js": [j for j, _ in journeys]}
    assert c.execute(text(now), params).all() == c.execute(text(before), params).all()
