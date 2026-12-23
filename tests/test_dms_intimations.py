"""The PCs mark which DMS dump rows were intimated to them; the report is generated on
demand by the Reviewer and above from those marks (product owner 2026-11-18). Synthetic
rows only."""
from __future__ import annotations

import io
import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from conftest import delete_tenant_data
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from p2_support import (
    AllowAllAuthorization,
    add_read_value,
    create_p2_journey,
    database_engine,
)
from sqlalchemy import text

from audit_core import uc03_p2_dms_dumps as dumps
from audit_core import uc03_p2_dms_intimations as m
from audit_core import uc03_p2_dms_outlet_report as report
from audit_core.db import set_tenant_context
from audit_core.dependencies import get_human_principal
from audit_core.main import app
from audit_core.security import HumanPrincipal
from audit_core.security_authorization import get_security_authorization_client


def test_a_row_is_known_by_its_otf_or_chassis_across_dumps() -> None:
    assert m.row_key(m.BOOKING, {"dms_booking_number": "otf-27a 0909", "booking_number": "B-1"}) == "OTF:OTF27A0909"
    assert m.row_key(m.BOOKING, {"booking_number": "B-13455387"}) == "BKG:B13455387"
    assert m.row_key(m.DELIVERY, {"chassis": "t2k61232", "dms_booking_number": "OTF1"}) == "CH:T2K61232"
    assert m.row_key(m.DELIVERY, {"invoice_number": "INV27A003473"}) == "INV:INV27A003473"
    nameless = m.row_key(m.BOOKING, {"customer_name": "Test One", "mobile": "+91 90000 00001",
                                     "event_date": date(2026, 11, 2)})
    assert nameless == "NM:TESTONE|9000000001|2026-11-02"


def test_the_statement_names_outlets_days_and_absent_pcs() -> None:
    dealers = [{"dealerName": "Utkal", "statement": {
        "registerMissing": {
            "ONSITE": [{"outlet": "KEONJHAR", "days": 3, "dates": ["2026-11-04", "2026-11-09", "2026-11-12"],
                        "pcAbsentDays": 1}],
            "SATELLITE": []},
        "pcNotAvailable": [{"outlet": "ANANDAPUR", "noPcMapped": True, "days": 0, "dates": [], "leaveDays": 0},
                           {"outlet": "KEONJHAR", "noPcMapped": False, "days": 1, "dates": ["2026-11-09"],
                            "leaveDays": 1}]}}]
    assert report.statement_lines(dealers) == [
        "Utkal",
        "* Onsite - gate register missing: KEONJHAR 3 days (4, 9, 12 Nov), PC absent on 1",
        "* Satellite - gate register missing: none",
        "* PC not available (outlets impacted): ANANDAPUR (no PC mapped); KEONJHAR 1 day (9 Nov), 1 on leave",
    ]


@pytest.fixture
def setup():
    engine = database_engine()
    journey = create_p2_journey(engine, prefix="intim")
    reviewer = f"intim-rv-{uuid4().hex[:8]}"
    with engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(text("INSERT INTO auditcore.business_assignments (tenant_id, security_actor_id, "
                                "business_role_code, dealer_id) VALUES (:t, :a, 'REVIEWER', :d)"),
                           {"t": journey.tenant_id, "a": reviewer, "d": journey.dealer_id})
    acting = {"subject": journey.actor_id}
    app.dependency_overrides[get_human_principal] = lambda: HumanPrincipal(subject=acting["subject"])
    app.dependency_overrides[get_security_authorization_client] = lambda: AllowAllAuthorization()
    try:
        yield SimpleNamespace(journey=journey, reviewer=reviewer, acting=acting,
                              client=TestClient(app, raise_server_exceptions=False),
                              base=f"/p2/v1/tenants/{journey.tenant_id}")
    finally:
        app.dependency_overrides.clear()
        delete_tenant_data(engine, journey.tenant_id)


def _real_today() -> date:
    """Today as the Project counts it (its time zone, Asia/Kolkata here). Not the database's
    CURRENT_DATE: that is the UTC day, one day behind from 00:00 to 05:30 IST."""
    return datetime.now(UTC).astimezone(ZoneInfo("Asia/Kolkata")).date()


def _today() -> date:
    """The day these tests run as. In a month's first days the dumps here (filed under the month
    of two days back) would date their rows outside their own period -- every test failed on
    1 Dec 2026 -- so then the tests run as the last day of the month before."""
    today = _real_today()
    return today if today.day >= 4 else today.replace(day=1) - timedelta(days=1)


@pytest.fixture(autouse=True)
def pinned_clock(monkeypatch):
    """The DMS code's own clock pinned to the tests' day, in every module that reads it."""
    import audit_core.uc03_p2_dates as dates_module

    day = _today()
    for module in ("uc03_p2_dms_dumps", "uc03_p2_dms_intimations", "uc03_p2_dms_reports",
                   "uc03_p2_dms_outlet_report", "uc03_p2_dms_field_sync", "uc03_p2_delivery_dates"):
        loaded = __import__(f"audit_core.{module}", fromlist=["_today"])
        if hasattr(loaded, "_today"):
            monkeypatch.setattr(loaded, "_today", lambda *_args, **_kwargs: day)
    monkeypatch.setattr(dates_module, "programme_today", lambda *_args, **_kwargs: day)
    return day


def _dump(s, kind: str, rows: list[dict], back: int = 0) -> str:
    """A dump uploaded ``back`` days ago, its rows dated the day before."""
    dump_id = str(uuid4())
    today = _today()
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        connection.execute(text("""
            INSERT INTO auditcore.p2_dms_dumps (tenant_id, dump_id, dump_kind, dealer_id, business_date, period_month,
              file_name, file_format, row_count, uploaded_by)
            VALUES (:t, :id, :k, :d, CAST(:today AS date) - CAST(:b AS integer),
                    date_trunc('month', CAST(:today AS date) - 2)::date, 'f.xlsx', 'X', :n, 'rv')
        """), {"t": s.journey.tenant_id, "id": dump_id, "k": kind, "d": str(s.journey.dealer_id), "n": len(rows),
               "b": back, "today": today})
        for n, row in enumerate(rows, start=1):
            connection.execute(text("""
                INSERT INTO auditcore.p2_dms_dump_rows (tenant_id, dump_id, row_no, dump_kind, dealer_id, booking_number,
                  dms_booking_number, customer_name, mobile, chassis, event_date, booking_date, model, raw)
                VALUES (:t, :id, :n, :k, :d, :b, :o, :c, :m, :ch, CAST(:today AS date) - CAST(:back AS integer),
                        :bd, :model, '{}')
            """), {"t": s.journey.tenant_id, "id": dump_id, "n": n, "k": kind, "d": str(s.journey.dealer_id),
                   "b": row.get("booking_number"), "o": row.get("otf"), "c": row.get("name"), "m": row.get("mobile"),
                   "ch": row.get("chassis"), "back": row.get("back", back), "today": today,
                   "bd": row.get("booking_date"), "model": row.get("model")})
        dumps.match_dump(connection, tenant_id=s.journey.tenant_id, dump_id=dump_id)
    return dump_id


def test_refresh_from_verigence_matches_the_dump_on_demand(setup) -> None:
    """A Journey uploaded after the dump was matched: the list shows its booking open until someone
    asks to refresh from Verigence, which matches the dump first (product owner 2026-11-21)."""
    s = setup
    _dump(s, m.BOOKING, [{"booking_number": "B-20261121", "name": "Late Upload", "mobile": "9000000021"}])
    params = {"kind": "BOOKING"}
    before = s.client.get(f"{s.base}/dms-intimations", params={**params, "view": "month"}).json()
    assert [i["state"] for i in before["items"]] == ["OPEN"]
    add_read_value(s.journey, field_key="booking_reference_number", value="B-20261121")
    # Opening, searching and switching views read the last match.
    stale = s.client.get(f"{s.base}/dms-intimations", params={**params, "view": "month"}).json()
    assert [i["state"] for i in stale["items"]] == ["OPEN"]
    opened = s.client.get(f"{s.base}/dms-intimations", params={**params, "view": "month", "refresh": "true"}).json()
    assert [i["state"] for i in opened["items"]] == ["IN_VERIGENCE"]
    assert opened["items"][0]["journeyId"] == str(s.journey.journey_id)
    assert opened["dump"]["matchedAtUtc"] > before["dump"]["matchedAtUtc"]

    # The full sequence on (product owner 2026-11-21): the Reviewer generates the report; the PC's
    # screen notes it, a refresh keeps the note (the dump is the same); the next dump clears it.
    s.acting["subject"] = s.reviewer
    made = s.client.post(f"{s.base}/dms-reports", json={})
    assert made.status_code == 201, made.text
    s.acting["subject"] = s.journey.actor_id
    after = s.client.get(f"{s.base}/dms-intimations", params={**params, "view": "month", "refresh": "true"}).json()
    assert after["report"]["reportId"] == made.json()["reportId"]
    assert [i["state"] for i in after["items"]] == ["IN_VERIGENCE"]
    _dump(s, m.BOOKING, [{"booking_number": "B-20261121", "name": "Late Upload", "mobile": "9000000021"}])
    assert s.client.get(f"{s.base}/dms-intimations", params=params).json()["report"] is None


@pytest.mark.skipif(_today().day < 3, reason="needs two dump days in the month")
def test_pcs_mark_rows_the_marks_carry_and_the_reviewer_generates_the_report(setup) -> None:
    s = setup
    add_read_value(s.journey, field_key="booking_reference_number", value="B-13455387")
    # Yesterday's dump: our booking and one not in Verigence.
    _dump(s, m.BOOKING, [{"booking_number": "B-13455387", "otf": "OTF27A090950", "name": "P2 Customer", "back": 2},
                         {"otf": "OTF27A000001", "name": "Asha Das", "mobile": "9000000001", "back": 2}], back=1)
    # Today's dump: the same two, and a new one dated today.
    today_id = _dump(s, m.BOOKING, [
        {"booking_number": "B-13455387", "otf": "OTF27A090950", "name": "P2 Customer", "back": 2},
        {"otf": "OTF27A000001", "name": "Asha Das", "mobile": "9000000001", "back": 2},
        {"otf": "OTF27A000002", "name": "Bina Rout", "mobile": "9000000002", "back": 0}])

    # The PC sees the rows since the last dump; the earlier open row apart; search over the month.
    listed = s.client.get(f"{s.base}/dms-intimations", params={"kind": "BOOKING"}).json()
    # The rows since the last dump, and the earlier row nobody has marked carried with them
    # (2026-11-19); the earlier row in Verigence is not.
    assert [(i["customerName"], i["carried"]) for i in listed["items"]] == [("Bina Rout", False), ("Asha Das", True)]
    assert listed["counts"] == {"new": 2, "open": 1, "month": 3}
    # No report generated from this dump yet: no note on the screen.
    assert listed["report"] is None
    found = s.client.get(f"{s.base}/dms-intimations", params={"kind": "BOOKING", "q": "90000 00001"}).json()
    assert [i["customerName"] for i in found["items"]] == ["Asha Das"]
    in_tool = s.client.get(f"{s.base}/dms-intimations", params={"kind": "BOOKING", "q": "OTF27A090950"}).json()
    assert in_tool["items"][0]["state"] == m.IN_VERIGENCE

    # A row in Verigence needs no mark; the others are marked, once.
    rows = {i["customerName"]: i for i in s.client.get(
        f"{s.base}/dms-intimations", params={"kind": "BOOKING", "view": "month"}).json()["items"]}
    assert s.client.post(f"{s.base}/dms-intimations/claim", json={
        "dumpId": today_id, "rowNo": rows["P2 Customer"]["rowNo"]}).status_code == 409
    asha = {"dumpId": today_id, "rowNo": rows["Asha Das"]["rowNo"]}
    assert s.client.post(f"{s.base}/dms-intimations/claim", json=asha).json()["state"] == m.INTIMATED
    assert s.client.post(f"{s.base}/dms-intimations/withdraw", json=asha).json()["state"] == m.OPEN
    assert s.client.post(f"{s.base}/dms-intimations/claim", json=asha).status_code == 200
    # Once marked, the earlier row is no longer carried.
    after = s.client.get(f"{s.base}/dms-intimations", params={"kind": "BOOKING"}).json()
    assert [i["customerName"] for i in after["items"]] == ["Bina Rout"]

    # The mark is kept by the OTF: the next day's dump finds it marked.
    tomorrow = _dump(s, m.BOOKING, [{"otf": "OTF27A000001", "name": "ASHA DAS", "back": 2}])
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        [row] = m.dump_rows(connection, s.journey.tenant_id, tomorrow)
        marks = m.live_marks(connection, s.journey.tenant_id, [str(s.journey.dealer_id)])
        assert m.row_state(row, marks.get((str(s.journey.dealer_id), m.BOOKING, m.row_key(m.BOOKING, row)))) == \
            m.INTIMATED
        connection.execute(text("UPDATE auditcore.p2_dms_dumps SET status = 'SUPERSEDED' WHERE dump_id = :d"),
                           {"d": tomorrow})

    # Only the Reviewer and above see the counter and generate the report.
    assert s.client.get(f"{s.base}/dms-intimations/counter", params={"kind": "BOOKING"}).status_code == 403
    assert s.client.post(f"{s.base}/dms-reports", json={}).status_code == 403
    s.acting["subject"] = s.reviewer
    [dealer] = s.client.get(f"{s.base}/dms-intimations/counter", params={"kind": "BOOKING"}).json()["dealers"]
    assert dealer["totals"] == {"rows": 3, "inVerigence": 1, "intimated": 1, "open": 1, "newRows": 1, "newOpen": 1}
    [pc] = dealer["pcs"]
    assert pc["actorId"] == s.journey.actor_id and pc["marked"] == 1 and pc["markedNew"] == 0

    made = s.client.post(f"{s.base}/dms-reports", json={})
    assert made.status_code == 201, made.text
    figures = made.json()["figures"]
    # The Journey is in Verigence: synced, on the DMS's date whatever Verigence reads (2026-11-19).
    assert (figures["bookingDms"], figures["bookingSynced"], figures["bookingIntimated"],
            figures["bookingNotIntimated"]) == (3, 1, 1, 1)
    assert "bookingDatedElsewhere" not in figures
    assert figures["bookingDms"] == figures["bookingSynced"] + figures["bookingNotInVerigence"]
    assert figures["bookingInVerigence"] == figures["bookingSynced"] + figures["bookingNotInDms"]
    listed_reports = s.client.get(f"{s.base}/dms-reports").json()["items"]
    assert [r["reportId"] for r in listed_reports] == [made.json()["reportId"]]
    kept = s.client.get(f"{s.base}/dms-reports/{made.json()['reportId']}").json()
    assert {r["customerName"]: r["intimation"] for r in kept["rows"]} == {
        "Asha Das": "Intimated to PC - pending with PC", "Bina Rout": "Not intimated to PC - pending with dealership"}
    book = load_workbook(io.BytesIO(s.client.get(f"{s.base}/dms-reports/{made.json()['reportId']}/file").content))
    assert book.sheetnames[:3] == ["Summary", "By DMS location", "Bookings in Verigence not DMS"]
    # ...and the same report as a PDF (2026-11-22).
    pdf = s.client.get(f"{s.base}/dms-reports/{made.json()['reportId']}/file", params={"format": "pdf"})
    assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf"
    assert pdf.content.startswith(b"%PDF") and ".pdf" in pdf.headers["content-disposition"]
    # The PC's screen now says the report has been generated from this dump (2026-11-20);
    # marks can still change.
    s.acting["subject"] = s.journey.actor_id
    note = s.client.get(f"{s.base}/dms-intimations", params={"kind": "BOOKING"}).json()["report"]
    assert note["reportId"] == made.json()["reportId"] and note["reportDate"] == _today().isoformat()
    assert note["generatedBy"]
    assert s.client.post(f"{s.base}/dms-intimations/withdraw", json=asha).status_code == 200
    s.acting["subject"] = s.reviewer
    # the four groups (2026-11-23): Asha intimated, Bina left over
    assert "Bookings intimated to PC" in book.sheetnames and "Bookings left over" in book.sheetnames
    # A day with no dump: nothing to generate.
    assert s.client.post(f"{s.base}/dms-reports",
                         json={"date": _today().replace(day=1).isoformat()}).status_code == 409


def test_an_upload_alerts_the_dealership_s_pcs(setup) -> None:
    s = setup
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        for _ in range(2):  # a second upload replaces the first alert
            m.publish_dump_alert(connection, tenant_id=s.journey.tenant_id, dealer_id=str(s.journey.dealer_id),
                                 dealer_name="D", kind=m.BOOKING, business_date=date(2026, 11, 18))
        live = connection.execute(text(
            "SELECT title, body, payload FROM auditcore.p2_tenant_alerts WHERE tenant_id = :t "
            "AND alert_kind = 'DMS_DUMP_UPLOADED' AND expires_at_utc > now()"), {"t": s.journey.tenant_id}).all()
    [(title, body, payload)] = live
    assert title == "Booking dump has been uploaded" and "Pls update your booking intimations" in body
    payload = payload if isinstance(payload, dict) else json.loads(payload)
    assert payload["audienceRoles"] == ["PC"] and payload["audienceOutletIds"] == [str(s.journey.outlet_id)]
    alerts = s.client.get(f"{s.base}/alerts")
    if alerts.status_code == 200:  # the PC of the outlet sees it
        assert any(a["kind"] == "DMS_DUMP_UPLOADED" for a in alerts.json()["items"])


def test_a_short_chassis_gives_the_month_of_manufacture() -> None:
    assert dumps.chassis_manufacture_month("T2H76332") == date(2026, 8, 1)
    assert dumps.chassis_manufacture_month("MA1NS2NP1T2H76332") == date(2026, 8, 1)
    assert dumps.chassis_manufacture_month("t6j57431") == date(2026, 9, 1)
    assert dumps.chassis_manufacture_month("T2Z76332") is None and dumps.chassis_manufacture_month("12345") is None


def test_delivery_dump_rows_are_marked_inscope_or_outscope(setup) -> None:
    """The Deal Type rule on each delivery dump row (product owner 2026-11-19)."""
    s = setup
    today = _today()
    year = "ABCDEFGHJKLMNPRSTVWXY"[today.year - 2010]
    this_month = f"{year}2{'ABCDEFGHJKLM'[today.month - 1]}12345"  # made this month
    dump_id = _dump(s, m.DELIVERY, [
        {"chassis": this_month, "name": "Young Car"},                                   # no booking date: by age
        {"chassis": "T2C11111", "name": "Old Car"},                                     # made Mar 2026
        {"chassis": this_month[:-1] + "6", "name": "Booked Early", "booking_date": date(2026, 8, 20)},
        {"chassis": None, "name": "No Chassis", "mobile": "9000000009"},
    ])
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        rows = {r["customer_name"]: (r["deal_type"], r["deal_type_basis"]) for r in connection.execute(text(
            "SELECT customer_name, deal_type, deal_type_basis FROM auditcore.p2_dms_dump_rows WHERE dump_id = :d"),
            {"d": dump_id}).mappings()}
    assert rows["Young Car"][0] == "INSCOPE"
    assert rows["Old Car"][0] == "OUTSCOPE" and "90 days or more" in rows["Old Car"][1]
    # A booking date the delivery sheet prints decides with the VIN (2026-11-19).
    assert rows["Booked Early"][0] == "OUTSCOPE" and rows["Booked Early"][1].startswith(
        "Booking date as on the delivery sheet")
    assert rows["Young Car"][1].startswith("Not in Verigence: on the VIN alone")
    assert rows["No Chassis"][0] is None
    s.acting["subject"] = s.reviewer
    made = s.client.post(f"{s.base}/dms-reports", json={})
    assert made.status_code == 201, made.text
    f = made.json()["figures"]
    assert (f["dumpInscope"], f["dumpOutscope"], f["dumpDealTypePending"]) == (1, 2, 1)
    kept = s.client.get(f"{s.base}/dms-reports/{made.json()['reportId']}").json()
    assert {r["customerName"]: r["dealType"] for r in kept["deliveryScope"]}["No Chassis"] == "Pending"
    book = load_workbook(io.BytesIO(s.client.get(f"{s.base}/dms-reports/{made.json()['reportId']}/file").content))
    assert "Deliveries left over" in book.sheetnames  # the scope stays in the stored report, not the document


def test_an_uploaded_delivery_sheet_s_booking_date_decides_the_deal_type(setup) -> None:
    """Uploaded as Utkal's sheet comes (two columns BOOKING DATE, the first empty): a booking of
    August with a VIN of this year is Outscope, not Inscope (product owner 2026-11-20)."""
    from openpyxl import Workbook

    s = setup
    today = _today()
    year = "ABCDEFGHJKLMNPRSTVWXY"[today.year - 2010]
    young = f"{year}2{'ABCDEFGHJKLM'[today.month - 1]}55617"
    book = Workbook()
    sheet = book.active
    sheet.append(["Timestamp", "Location", "CUSTOMER NAME", "CONT NO", "BOOKING DATE", "MODEL", "CHASSIS NO",
                  "BOOKING DATE", "DELIVERY DATE", "FSC"])
    # Excel cells carry no time zone.
    on_day = datetime.combine(today, datetime.min.time())
    sheet.append([on_day, "CDA", "Lease Co Pvt Ltd", 9437033732, None, "XUV 3XO", young,
                  datetime.combine(date(2026, 8, 11), datetime.min.time()), on_day, "FSC"])
    out = io.BytesIO()
    book.save(out)
    s.acting["subject"] = s.reviewer
    made = s.client.post(f"{s.base}/dms-dumps", data={"dealerId": str(s.journey.dealer_id)},
                         files={"file": ("delivery.xlsx", out.getvalue(),
                                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    assert made.status_code == 201, made.text
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        row = connection.execute(text(
            "SELECT booking_date, deal_type, deal_type_basis FROM auditcore.p2_dms_dump_rows WHERE dump_id = :d"),
            {"d": made.json()["dumpId"]}).mappings().one()
    assert row["booking_date"] == date(2026, 8, 11)
    assert row["deal_type"] == "OUTSCOPE" and row["deal_type_basis"].startswith("Booking date as on the delivery sheet")


def test_out_of_scope_models_are_named() -> None:
    assert dumps.out_of_scope_model("TREO PLUS") == "TREO PLUS"
    assert dumps.out_of_scope_model("Treo Plus Hiload") == "TREO PLUS"
    assert dumps.out_of_scope_model("zor grand") == "ZOR GRAND"
    assert dumps.out_of_scope_model("ZEO") == "ZEO" and dumps.out_of_scope_model("UDO") == "UDO"
    assert dumps.out_of_scope_model("XUV 3XO") is None and dumps.out_of_scope_model("SCORPIO N") is None
    assert dumps.out_of_scope_model("ZEOX") is None


def test_rows_of_out_of_scope_models_are_left_out(setup) -> None:
    """ALFA, JEETO, TREO, UDO, ZEO and ZOR GRAND rows: not matched, counted or shown (2026-11-19)."""
    s = setup
    dump_id = _dump(s, m.BOOKING, [
        {"otf": "OTF27A000101", "name": "Three Wheeler", "mobile": "9000000101", "model": "TREO PLUS"},
        {"otf": "OTF27A000102", "name": "Small Truck", "mobile": "9000000102", "model": "ZOR GRAND"},
        {"otf": "OTF27A000103", "name": "Car Buyer", "mobile": "9000000103", "model": "XUV 3XO"},
    ])
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        outcomes = {r["customer_name"]: (r["outcome"], r["match_basis"]) for r in connection.execute(text(
            "SELECT customer_name, outcome, match_basis FROM auditcore.p2_dms_dump_rows WHERE dump_id = :d"),
            {"d": dump_id}).mappings()}
        dump = connection.execute(text("SELECT * FROM auditcore.p2_dms_dumps WHERE dump_id = :d"),
                                  {"d": dump_id}).mappings().one()
    assert outcomes["Three Wheeler"] == ("EXCLUDED", "TREO PLUS")
    assert outcomes["Small Truck"] == ("EXCLUDED", "ZOR GRAND")
    assert outcomes["Car Buyer"][0] == "MISSING"
    assert dumps._dump_json(dump)["rows"] == 1 and dumps._dump_json(dump)["fileRows"] == 3
    listed = s.client.get(f"{s.base}/dms-intimations", params={"kind": "BOOKING", "view": "month"}).json()
    assert [i["customerName"] for i in listed["items"]] == ["Car Buyer"]


def test_a_journey_of_another_outlet_is_named_not_linked() -> None:
    row = {"dump_id": uuid4(), "row_no": 1, "dump_kind": m.DELIVERY, "event_date": None, "customer_name": "X",
           "mobile": None, "dms_booking_number": None, "booking_number": None, "chassis": "T2K57261",
           "invoice_number": None, "registration_number": None, "model": None, "variant": None, "stage": None,
           "consultant": None, "outcome": "MATCHED", "journey_id": "j-1", "journey_reference": "UTK-SA-261107-006",
           "journey_outlet_id": "cda", "journey_outlet_name": "Utkal Mahindra - CDA", "journey_uploaded_by": "pc-cda"}
    item = m._item(row, None, "me", {"palasuni"})
    assert item["canOpenJourney"] is False and item["journeyOutlet"] == "CDA" and item["journeyUploadedBy"] == "pc-cda"
    assert m._item(row, None, "me", {"cda"})["canOpenJourney"] is True


def test_an_unreadable_chassis_falls_back_to_the_journey_vin() -> None:
    scope = dumps.DeliveryScope.__new__(dumps.DeliveryScope)
    scope.today = date(2026, 11, 19)
    scope.journeys = {"j": {"tl_deal_type": None, "tl_reason": None, "deal_type": None, "deal_type_basis": None,
                            "vin_used": "MA1NS2NP1T2K57261"}}
    deal_type, basis = scope.decide({"chassis": "T1", "event_date": date(2026, 11, 14),
                                     "booking_date": date(2026, 11, 7)}, "j", {"bookingDate": None})
    assert deal_type == "INSCOPE" and "T2K57261" in basis


def test_an_otf_running_number_alone_needs_the_same_customer(setup) -> None:
    """A booking form prints only the OTF's running number (21913); another customer's OTF of
    another series (OTF27F021913, Sahoo Agency) is not that booking (product owner 2026-11-19)."""
    s = setup
    add_read_value(s.journey, field_key="booking_reference_number", value="21913")
    dump_id = _dump(s, m.BOOKING, [
        {"otf": "OTF27F021913", "name": "Sahoo Agency", "mobile": "9000000201"},
        {"otf": "OTF27A021913", "name": "P2 Customer", "mobile": "9000000202"},
    ])
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        found = {r["customer_name"]: (r["outcome"], r["match_basis"]) for r in connection.execute(text(
            "SELECT customer_name, outcome, match_basis FROM auditcore.p2_dms_dump_rows WHERE dump_id = :d"),
            {"d": dump_id}).mappings()}
    assert found["Sahoo Agency"] == ("MISSING", None)
    assert found["P2 Customer"] == ("MATCHED", "BOOKING_NUMBER")


def test_a_match_whose_customer_differs_is_listed_for_review(setup) -> None:
    """The booking number agrees, the customer does not (2026-11-19): matched, and listed."""
    s = setup
    add_read_value(s.journey, field_key="booking_reference_number", value="B-13455387")
    _dump(s, m.BOOKING, [{"booking_number": "B-13455387", "name": "Somebody Else Entirely", "mobile": "9000000301"},
                         {"booking_number": "B-99999999", "name": "Not Here", "mobile": "9000000302"}])
    s.acting["subject"] = s.reviewer
    made = s.client.post(f"{s.base}/dms-reports", json={})
    assert made.status_code == 201, made.text
    assert made.json()["figures"]["nameDiffers"] == 1
    kept = s.client.get(f"{s.base}/dms-reports/{made.json()['reportId']}").json()
    [row] = kept["nameDiffers"]
    assert row["dmsCustomer"] == "Somebody Else Entirely" and row["matchedOn"] == "Booking number / OTF"
    assert any(line.startswith("* Matched, but the customer name differs: 1") for line in kept["statementLines"])
    book = load_workbook(io.BytesIO(s.client.get(f"{s.base}/dms-reports/{made.json()['reportId']}/file").content))
    assert book.sheetnames[0] == "Summary"  # kept in the stored report; the document lists the four groups


def test_one_journey_takes_one_dump_row_and_a_repeated_line_is_a_duplicate(setup) -> None:
    """Seven OTFs of one mobile all matched one Journey, and one chassis sat on three delivery
    lines (2026-11-19): a Journey now goes to its best row only, a repeated line is DUPLICATE."""
    s = setup
    add_read_value(s.journey, field_key="booking_reference_number", value="B-13455387")
    dump_id = _dump(s, m.BOOKING, [
        {"booking_number": "B-55555555", "name": "P2 Customer", "mobile": "9000000401"},
        {"booking_number": "B-13455387", "name": "P2 Customer", "mobile": "9000000402"},
        {"booking_number": "B-13455387", "name": "P2 Customer", "mobile": "9000000403"},
    ])
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        found = {r["row_no"]: (r["outcome"], r["match_basis"]) for r in connection.execute(text(
            "SELECT row_no, outcome, match_basis FROM auditcore.p2_dms_dump_rows WHERE dump_id = :d"),
            {"d": dump_id}).mappings()}
    assert found[2] == ("MATCHED", "BOOKING_NUMBER")  # the booking number beats the name
    assert found[3] == ("DUPLICATE", "ROW 2")
    assert found[1][0] != "MATCHED"                    # the Journey is taken


def test_a_surname_alone_is_not_the_customer() -> None:
    from audit_core.uc03_p2_names import same_person
    assert not same_person("Binita Pradhan", "PRADHAN")
    assert not same_person("Deepak Ranjan Pradhan", "M/S. Pradhan Enterprises")
    assert same_person("A. Sahoo", "Anita Sahoo")
    assert same_person("Gk and son automobile pvt ltd", "G K & SONS AUTOMOBILES PRIVATE LIMITED")


def test_the_dms_replay_reads_only_and_names_rows_without_personal_details(setup, tmp_path, monkeypatch) -> None:
    """tools/dms_replay.py (product owner 2026-11-21): what a change moves on the live dumps,
    read only; the report names the dump, row and Journey reference, never the customer."""
    import importlib.util
    import json as _json
    import os

    s = setup
    _dump(s, m.BOOKING, [{"booking_number": "B-55500011", "name": "Replay Person", "mobile": "9000000055"}])
    spec = importlib.util.spec_from_file_location(
        "dms_replay", os.path.join(os.path.dirname(__file__), "..", "tools", "dms_replay.py"))
    replay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replay)
    monkeypatch.setenv("FIGURES_DATABASE_URL", str(s.journey.engine.url.render_as_string(hide_password=False)))
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        stored_before = connection.execute(text(
            "SELECT count(*) FROM auditcore.p2_dms_dump_rows WHERE tenant_id = :t AND journey_id IS NOT NULL"),
            {"t": s.journey.tenant_id}).scalar_one()
    base, head = tmp_path / "base.json", tmp_path / "head.json"
    assert replay.main(["capture", "--tenant", s.journey.tenant_id, "--out", str(base)]) == 0
    # The Journey's booking number now read: the head side would match the row; nothing is stored.
    add_read_value(s.journey, field_key="booking_reference_number", value="B-55500011")
    assert replay.main(["capture", "--tenant", s.journey.tenant_id, "--out", str(head)]) == 0
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        assert connection.execute(text(
            "SELECT count(*) FROM auditcore.p2_dms_dump_rows WHERE tenant_id = :t AND journey_id IS NOT NULL"),
            {"t": s.journey.tenant_id}).scalar_one() == stored_before
    assert _json.loads(base.read_text())["mode"] == "replayed"
    report = tmp_path / "report.md"
    replay.main(["diff", str(base), str(head), "--out", str(report)])
    text_ = report.read_text()
    assert "1 row(s) come out differently" in text_ and "MATCHED · BOOKING_NUMBER" in text_
    assert "Replay Person" not in text_ and "9000000055" not in text_


def test_the_dms_replay_reads_a_dealership_once_for_all_its_dumps(setup, tmp_path, monkeypatch) -> None:
    """Found live 3 Dec 2026: the replay read the dealership's every Journey and value again
    for each dump -- about 95 such reads a pull request, 2.8 GB of pages each on the live
    database. One read serves all the dumps of a dealership, and each dump comes out as it
    does when it reads for itself."""
    import importlib.util
    import json as _json
    import os

    s = setup
    add_read_value(s.journey, field_key="booking_reference_number", value="B-55500021")
    first = _dump(s, m.BOOKING, [{"booking_number": "B-55500021", "name": "Replay Person", "mobile": "9000000056"}])
    second = _dump(s, m.BOOKING, [{"booking_number": "B-55500021", "name": "Replay Person", "mobile": "9000000056"},
                                  {"booking_number": "B-55500099", "name": "Someone Else", "mobile": "9000000057"}],
                   back=1)
    spec = importlib.util.spec_from_file_location(
        "dms_replay", os.path.join(os.path.dirname(__file__), "..", "tools", "dms_replay.py"))
    replay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(replay)
    monkeypatch.setenv("FIGURES_DATABASE_URL", str(s.journey.engine.url.render_as_string(hide_password=False)))
    reads: list[str] = []
    build = dumps.build_index

    def counted(connection, *, tenant_id, dealer_id):
        reads.append(str(dealer_id))
        return build(connection, tenant_id=tenant_id, dealer_id=dealer_id)

    monkeypatch.setattr(dumps, "build_index", counted)
    shared = tmp_path / "shared.json"
    assert replay.main(["capture", "--tenant", s.journey.tenant_id, "--out", str(shared)]) == 0
    captured = _json.loads(shared.read_text())["dumps"]
    assert {first, second} <= set(captured)
    assert reads == [str(s.journey.dealer_id)]  # once, however many dumps the dealership has
    # Each dump on its own (reading the dealership for itself) gives the same rows.
    monkeypatch.setattr(dumps, "build_index", build)
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        refs = dict(connection.execute(text(
            "SELECT CAST(journey_id AS text), journey_reference FROM auditcore.journeys WHERE tenant_id = :t"),
            {"t": s.journey.tenant_id}).all())
        for dump_id in (first, second):
            plan = dumps.plan_dump(connection, tenant_id=s.journey.tenant_id, dump_id=dump_id)
            alone = {str(u["n"]): [u["o"], u["b"], refs.get(u["j"] or "", u["j"]), u["dt"]] for u in plan.updates}
            assert captured[dump_id]["rows"] == alone
    assert captured[first]["rows"]["1"][0] == "MATCHED"


def test_each_pc_against_the_dms_month_shared_locations_count_for_every_pc(setup) -> None:
    """Product owner 2026-11-23: each PC's backlog against the DMS month, bookings and deliveries;
    a location with several PCs shows the same count for every PC tagged to it."""
    from audit_core.uc03_p2_dms_pc_backlog import months, pc_backlog

    s = setup
    second = f"intim-pc-{uuid4().hex[:6]}"
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        for pc in (s.journey.actor_id, second):
            connection.execute(text("INSERT INTO auditcore.business_assignments (tenant_id, security_actor_id, "
                                    "business_role_code, dealer_id, outlet_id) VALUES (:t, :a, 'PC', :d, :o)"),
                               {"t": s.journey.tenant_id, "a": pc, "d": s.journey.dealer_id, "o": s.journey.outlet_id})
        connection.execute(text("UPDATE auditcore.dealer_outlets SET outlet_name='Test Motors - KESORA' "
                                "WHERE tenant_id=:t AND outlet_id=:o"), {"t": s.journey.tenant_id, "o": s.journey.outlet_id})
        outlet_name = "KESORA"
    add_read_value(s.journey, field_key="booking_reference_number", value="B-20261123")
    # The booking rows stop a day before the upload (as live dumps do): the backlog is till then.
    back = 1 if _today().day > 1 else 0
    booking = _dump(s, m.BOOKING, [{"booking_number": "B-20261123", "name": "P2 Customer", "back": back},
                                   {"otf": "OTF27A000009", "name": "Not Uploaded", "mobile": "9000000009",
                                    "back": back}])
    delivery = _dump(s, m.DELIVERY, [{"chassis": "MA1XX2XX3XX456789", "name": "Someone Else", "mobile": "9000000010"}])
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        connection.execute(text("UPDATE auditcore.p2_dms_dump_rows SET outlet_label=:l WHERE tenant_id=:t "
                                "AND dump_id IN (:b, :d)"),
                           {"l": outlet_name, "t": s.journey.tenant_id, "b": booking, "d": delivery})
        month = connection.execute(text("SELECT period_month FROM auditcore.p2_dms_dumps WHERE tenant_id=:t "
                                        "AND dump_id=:d"), {"t": s.journey.tenant_id, "d": booking}).scalar_one()
        dealer = str(s.journey.dealer_id)
        assert months(connection, s.journey.tenant_id, [dealer]) == [month.strftime("%Y-%m")]
        result = pc_backlog(connection, tenant_id=s.journey.tenant_id, dealer_ids=[dealer], month=month)
    mine, theirs = result["byPerson"][s.journey.actor_id], result["byPerson"][second]
    assert mine == theirs  # one location, two PCs: the same figures for both
    # Backlog till the last day each dump holds (2026-11-23), not its upload day.
    from datetime import timedelta

    assert mine["bookingsTill"] == (_today() - timedelta(days=back)).isoformat()
    assert mine["deliveriesTill"] == _today().isoformat()
    assert result["dealers"][0]["bookingsTill"] == mine["bookingsTill"]
    assert result["dealers"][0]["bookingDumpDate"] == _today().isoformat()
    assert (mine["bookingDms"], mine["bookingSynced"], mine["bookingPending"], mine["bookingNotIntimated"]) == (2, 1, 1, 1)
    assert (mine["deliveryDms"], mine["deliverySynced"], mine["deliveryPending"]) == (1, 0, 1)
    # The same figures on the Project Tracker's "Against the DMS" tab of a Team Lead.
    from audit_core import uc03_p2_performance as perf

    tl = f"intim-tl-{uuid4().hex[:6]}"
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        connection.execute(text("INSERT INTO auditcore.business_assignments (tenant_id, security_actor_id, "
                                "business_role_code, dealer_id) VALUES (:t, :a, 'TL', :d)"),
                           {"t": s.journey.tenant_id, "a": tl, "d": s.journey.dealer_id})
        view = perf.build_performance(connection, tenant_id=s.journey.tenant_id, actor_id=tl, day=_today(),
                                      use_cache=False, section="dms")
        own = perf.build_performance(connection, tenant_id=s.journey.tenant_id, actor_id=second, day=_today(),
                                     own=True, use_cache=False, section="dms")
    rows = {p["actorId"]: p for p in view["dms"]["people"]}
    assert rows[second]["bookingPending"] == 1 and rows[s.journey.actor_id]["deliveryPending"] == 1
    assert view["dms"]["month"] == month.strftime("%Y-%m")
    assert [p["actorId"] for p in own["dms"]["people"]] == [second] and own["dms"]["people"][0]["bookingDms"] == 2


def test_a_refused_sheet_is_not_taken_and_a_taken_one_keeps_its_rows_to_correct(setup) -> None:
    """24 Nov 2026: Utkal's delivery sheet with its LOCATION column headed "Delivery Date" was taken
    with no date and no outlet on any row. It is refused now; a good sheet is taken and lists the
    rows to correct."""
    from openpyxl import Workbook

    s = setup
    today = _today()
    on_day = datetime.combine(today, datetime.min.time())

    def upload(headers: list[str], rows: list[list]) -> object:
        book = Workbook()
        sheet = book.active
        sheet.append(headers)
        for row in rows:
            sheet.append(row)
        out = io.BytesIO()
        book.save(out)
        s.acting["subject"] = s.reviewer
        return s.client.post(f"{s.base}/dms-dumps", data={"dealerId": str(s.journey.dealer_id)},
                             files={"file": ("delivery.xlsx", out.getvalue(),
                                             "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})

    refused = upload(["Timestamp", "Delivery Date", "CUSTOMER NAME", "CONT NO", "BOOKING DATE", "MODEL", "CHASSIS NO",
                      "Delivery Date"], [[on_day, "CDA", "Asha Das", 9437033732, on_day, "XUV 3XO", "T2K55617", on_day]])
    assert refused.status_code == 422
    assert "Two columns are headed 'Delivery Date' (columns B and H)" in refused.json()["detail"]
    with s.journey.engine.begin() as connection:
        set_tenant_context(connection, s.journey.tenant_id)
        assert connection.execute(text("SELECT count(*) FROM auditcore.p2_dms_dumps WHERE tenant_id = :t"),
                                  {"t": s.journey.tenant_id}).scalar_one() == 0

    later = datetime.combine(date(today.year + 1, 1, 2), datetime.min.time())
    made = upload(["Timestamp", "Location", "CUSTOMER NAME", "CONT NO", "BOOKING DATE", "MODEL", "CHASSIS NO",
                   "DELIVERY DATE"],
                  [[on_day, "CDA", "Asha Das", 9437033732, "7/20/0025", "XUV 3XO", "T2K55617", on_day],
                   [on_day, "CDA", "Ravi Sahu", 9437033733, on_day, "XUV 3XO", "T2K55618", later]])
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["sheetIssues"] == 2
    assert [(i["sheetRow"], i["customer"], i["issue"]) for i in body["sheetIssueRows"]] == [
        (2, "Asha Das", "is not a date"),
        (3, "Ravi Sahu", f"is after the dump's date {today:%d %b %Y}"),
    ]
    listed = s.client.get(f"{s.base}/dms-dumps").json()["items"]
    assert [d["sheetIssues"] for d in listed] == [2]
    assert s.client.get(f"{s.base}/dms-dumps/{body['dumpId']}").json()["sheetIssueRows"] == body["sheetIssueRows"]


def test_a_row_with_no_name_shows_the_one_its_dealership_s_other_dumps_give(setup) -> None:
    """2026-12-23: unnamed rows with no Journey showed "Name not read", the placeholder of shown_name."""
    s = setup
    _dump(s, m.BOOKING, [{"booking_number": "B-20261201", "name": "Fleet One", "mobile": "9000000031"},
                         {"booking_number": "B-20261202", "name": "Shared A", "mobile": "9000000032"},
                         {"booking_number": "B-20261203", "name": "Shared B", "mobile": "9000000032"}])
    _dump(s, m.DELIVERY, [{"chassis": "T5L00011", "mobile": "9000000031"},
                          {"chassis": "T5L00012", "mobile": "9000000032"},
                          {"chassis": "T5L00013", "mobile": "9000000033"},
                          {"chassis": "T5L00014", "name": "Own Name", "mobile": "9000000031"}])

    def seen(**params) -> dict:
        got = s.client.get(f"{s.base}/dms-intimations", params={"kind": "DELIVERY", "view": "month", **params})
        assert got.status_code == 200, got.text
        return {i["chassis"]: (i["customerName"], i["customerNameFrom"]) for i in got.json()["items"]}

    # T5L00011's mobile now has two names (Fleet One, Own Name); T5L00012's is shared; T5L00013 is unknown.
    assert seen() == {"T5L00011": (None, None), "T5L00012": (None, None), "T5L00013": (None, None),
                      "T5L00014": ("Own Name", None)}
    _dump(s, m.DELIVERY, [{"chassis": "T5L00021", "mobile": "9000000041"}])
    _dump(s, m.BOOKING, [{"booking_number": "B-20261204", "name": "Fleet Two", "mobile": "9000000041"}])
    latest = seen(q="fleet two")
    assert latest == {"T5L00021": ("Fleet Two", "MOBILE")}
