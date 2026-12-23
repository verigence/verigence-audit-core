"""Dealer principal view (product owner 2026-11-29): analytics on confirmed deliveries. The
arithmetic of every report is tested on facts written here; the reading of the facts is
checked on the live data by the one-shot verify workflow (tools/principal_insights_verify.py)."""
from __future__ import annotations

import json
import re
from datetime import date
from uuid import uuid4

from audit_core import uc03_p2_insights as insights
from audit_core import uc03_p2_principal_insights as principal


def _fact(**over):
    base = {
        "journeyId": uuid4().hex, "reference": "J-1", "customer": "A Customer", "dealerId": "d1", "dealer": "Dealer A",
        "outletId": "o1", "outlet": "Outlet 1", "pc": "PC One", "bookingDate": date(2026, 10, 5),
        "deliveredOn": None, "model": "SUV", "variant": "Top", "category": "PV", "statement": True,
        "dealSheet": True, "charged": {}, "sheet": {}, "rto": {}, "exShowroom": 1_000_000.0, "policy": None,
        "channel": insights.NO_POLICY, "dealerCode": False, "invoicePremium": None, "finance": None,
        "certificates": [], "discounts": [], "verdicts": [], "pin": None, "districtRaw": None,
        "districtKey": None, "district": None, "sanctioned": None, "policyEnd": None, "loan": None,
        "bookingDateRead": True, "deliveryStarted": False, "receipts": [], "refunds": [],
        # what load_extras adds
        "delivered": True, "deliveryDate": date(2026, 11, 3), "deliveryDateSource": "GATE_PASS",
        "dealType": "INSCOPE", "customerType": "INDIVIDUAL", "vinMonth": date(2026, 10, 1), "vehicleAgeDays": 33,
        "ageReference": "invoice", "hasVin": True, "dmsPin": None, "dmsBooking": None, "consultantKey": None,
        "consultant": None, "consultantFrom": None,
    }
    return {**base, **over}


def _given(amount):
    return [{"key": "CASH_DISCOUNT", "amount": float(amount)}]


def _over(amount):
    return [{"key": "CASH_DISCOUNT", "label": "Cash discount", "status": insights.OVER, "given": float(amount),
             "entitled": 0.0, "variance": float(amount), "kit": None, "reason": None}]


def _row(rows, label):
    return next(r for r in rows if r["label"] == label)


def test_a_delivery_is_counted_in_its_delivery_month_and_a_booking_only_as_open():
    deliveries = [
        _fact(deliveryDate=date(2026, 10, 30), bookingDate=date(2026, 10, 20)),
        _fact(deliveryDate=date(2026, 11, 3), bookingDate=date(2026, 10, 25), dealType="OUTSCOPE"),
        _fact(deliveryDate=date(2026, 11, 9), dealer="Dealer B", dealerId="d2", outletId="o2", outlet="Outlet 2",
              dealType=None, statement=False, dealSheet=False),
    ]
    bookings = [_fact(delivered=False, deliveryDate=None, bookingDate=date(2026, 11, 12)),
                _fact(delivered=False, deliveryDate=None, bookingDate=date(2026, 11, 14), model="Truck", category="CV")]
    body = principal.deliveries_report(deliveries, bookings)
    assert body["network"]["deliveries"] == 3 and body["network"]["openBookings"] == 2
    assert (body["network"]["inscope"], body["network"]["outscope"], body["network"]["otherScope"]) == (1, 1, 1)
    assert [(m["month"], m["deliveries"], m["openBookings"]) for m in body["months"]] == [
        ("2026-10", 1, 0), ("2026-11", 2, 2)]
    assert body["months"][1]["byDealer"] == {"Dealer A": 1, "Dealer B": 1}
    assert _row(body["dealers"], "Dealer A")["openBookings"] == 2
    # A model with bookings and no delivery yet is still listed, with its pipeline.
    truck = _row(body["models"], "Truck")
    assert truck["deliveries"] == 0 and truck["openBookings"] == 1
    assert body["network"]["typicalDaysToDeliver"] == 10.0 and body["basis"]["dealTypeNotSet"] == 1


def _uniform_insurance(body):
    """Insurance is reported one way (owner, 2026-12-08): in-house, outside or no policy on
    file. Which document or whose answer decided it is never in what a report returns."""
    assert not re.search(r"\bPC\b|confirm", json.dumps(body, default=str), re.IGNORECASE)


def test_products_are_of_deliveries_with_the_statement_and_charged_per_delivery():
    deliveries = [
        _fact(charged={"rsa_amount": 2000.0, "fastag_amount": 600.0, "accessories_cost": 30000.0}),
        _fact(charged={"accessories_cost": 10000.0}),
        _fact(charged={}), _fact(charged={}),
        _fact(statement=False, charged={"rsa_amount": 2000.0}),   # no NDC yet: not counted
    ]
    body = principal.products_report(deliveries)
    assert body["basis"] == {"deliveries": 5, "statementDeals": 4, "withoutStatement": 1, "thinBelow": 10}
    cells = body["network"]["products"]
    assert cells["rsa"]["count"] == 1 and cells["rsa"]["percent"] == 25.0
    assert cells["accessories"]["count"] == 2 and cells["accessories"]["perDelivery"] == 10000
    assert body["network"]["perDelivery"] == round((2000 + 600 + 30000 + 10000) / 4)
    _uniform_insurance(body)
    assert body["insuranceChannels"] == [{"key": "NO_POLICY", "label": "No policy on file", "deals": 4, "inhouse": False}]


def test_outscope_is_set_against_inscope_model_by_model():
    deliveries = [
        _fact(discounts=_given(20000)), _fact(discounts=_given(10000), verdicts=_over(4000)), _fact(),
        _fact(dealType="OUTSCOPE", discounts=_given(60000), verdicts=_over(15000), vehicleAgeDays=120),
        _fact(dealType="OUTSCOPE", discounts=_given(40000), vehicleAgeDays=95),
        _fact(model="Truck", category="CV", discounts=_given(5000)),
        _fact(dealType="MR", discounts=_given(90000)),           # in the totals only
        _fact(dealSheet=False, discounts=_given(999999)),        # no deal sheet: not measured
    ]
    body = principal.discount_report(deliveries)
    assert body["basis"]["billedDeliveries"] == 7 and body["basis"]["otherScope"] == 1
    suv = _row(body["models"], "SUV")
    assert suv["inscope"]["deliveries"] == 3 and suv["inscope"]["perCar"] == 10000
    assert suv["inscope"]["excess"] == 4000 and suv["inscope"]["excessDeals"] == 1
    assert suv["outscope"]["deliveries"] == 2 and suv["outscope"]["perCar"] == 50000
    assert suv["outscope"]["excess"] == 15000 and suv["outscope"]["excessPerCar"] == 7500
    assert suv["perCarGap"] == 40000 and suv["outscope"]["thin"] is True
    truck = _row(body["models"], "Truck")
    assert truck["outscope"]["deliveries"] == 0 and truck["perCarGap"] is None
    assert body["network"]["inscope"]["givenPercent"] == 0.88     # 35,000 on 40 lakh
    old = next(b for b in body["ageBands"] if b["band"] == "90–179 days")
    assert old["deliveries"] == 2 and old["perCar"] == 50000
    kind = body["byDiscount"][0]
    assert (kind["inscope"], kind["outscope"], kind["other"]) == (35000, 100000, 90000)


def test_a_name_read_off_a_form_is_folded_into_the_dms_spelling_only_when_it_is_the_same_name():
    key = principal.name_key
    assert key("Mr. Subham  Sahoo") == "SUBHAM SAHOO" and key(None) == ""
    known = [key("SHUBHAM SAHOO"), key("Rakesh Kumar Das"), key("Rakesh Kumar Dash"), key("S K Mohanty")]
    read = {key("Subham Sahoo"): 2, key("Rakesh Kumar Das"): 1, key("Rakesh K Das"): 1, key("Priya Nayak"): 6,
            key("Priya Nayaak"): 1, key("Rakesh Kumar Daas"): 1}
    folded = principal.fold_names(read, known)
    assert folded["SUBHAM SAHOO"] == "SHUBHAM SAHOO"          # one letter apart
    assert folded["RAKESH KUMAR DAS"] == "RAKESH KUMAR DAS"   # itself
    assert folded["RAKESH K DAS"] == "RAKESH K DAS"           # an initial does not stand for a word
    assert folded["PRIYA NAYAK"] == "PRIYA NAYAK"             # not in the DMS: as read
    assert folded["PRIYA NAYAAK"] == "PRIYA NAYAK"            # the commoner spelling read at the dealership
    assert folded["RAKESH KUMAR DAAS"] == "RAKESH KUMAR DAAS"  # close to two DMS names: not guessed


def test_consultants_are_listed_from_five_deliveries_and_measured_against_their_models():
    asha = {"consultantKey": "ASHA ROUT", "consultant": "Asha Rout", "consultantFrom": "DMS"}
    ravi = {"consultantKey": "RAVI JENA", "consultant": "Ravi Jena", "consultantFrom": "FORM"}
    deliveries = (
        [_fact(**asha, discounts=_given(30000), charged={"rsa_amount": 1500.0}) for _ in range(3)]
        + [_fact(**asha, discounts=_given(30000), verdicts=_over(5000)) for _ in range(2)]
        + [_fact(**ravi, discounts=_given(10000)) for _ in range(5)]
        + [_fact(consultantKey="ONE OFF", consultant="One Off", consultantFrom="FORM")]
        + [_fact()]
    )
    body = principal.consultants_report(deliveries)
    assert body["basis"]["named"] == 11 and body["basis"]["notNamed"] == 1
    assert body["basis"]["consultantsListed"] == 2 and body["basis"]["deliveriesWithFew"] == 1
    rows = {r["consultant"]: r for r in body["consultants"]}
    assert rows["Asha Rout"]["deliveries"] == 5 and rows["Asha Rout"]["perCar"] == 30000
    assert rows["Asha Rout"]["excess"] == 10000 and rows["Asha Rout"]["excessDeals"] == 2
    assert rows["Asha Rout"]["products"]["rsa"] == 60.0
    # The network gives 2,00,000 on 12 SUVs: 1.67% of ex-showroom. Asha gives 3%, Ravi 1%.
    assert rows["Asha Rout"]["index"] == 1.8 and rows["Ravi Jena"]["index"] == 0.6


def test_older_stock_is_ninety_days_and_above_at_the_invoice():
    assert principal.age_at_sale(_fact(vehicleAgeDays=40)) == 40
    assert principal.age_at_sale(_fact(vehicleAgeDays=40, ageReference="booking")) is None
    assert principal.age_at_sale(_fact(vehicleAgeDays=-3)) is None
    assert principal.age_band(89) == "61–89 days" and principal.age_band(90) == "90–179 days"
    deliveries = (
        [_fact(vehicleAgeDays=20, discounts=_given(10000)) for _ in range(6)]
        + [_fact(vehicleAgeDays=120, discounts=_given(40000), dealType="OUTSCOPE", reference="OLD-1")]
        + [_fact(vehicleAgeDays=200, discounts=_given(60000), dealType="OUTSCOPE", reference="OLD-2")]
        + [_fact(dealer="Dealer B", dealerId="d2", vehicleAgeDays=30) for _ in range(4)]
        + [_fact(vehicleAgeDays=None)]
    )
    body = principal.stock_report(deliveries)
    assert body["basis"]["measured"] == 12 and body["basis"]["notMeasured"] == 1
    a = _row(body["dealers"], "Dealer A")
    assert a["old"] == 2 and a["oldPercent"] == 25.0 and a["veryOld"] == 1 and a["oldestAge"] == 200
    assert a["oldPerCar"] == 50000 and a["freshPerCar"] == 10000
    assert _row(body["dealers"], "Dealer B")["old"] == 0
    assert body["dealers"][0]["label"] == "Dealer A"   # the dealership with more old stock first
    assert [o["reference"] for o in body["oldest"]] == ["OLD-2", "OLD-1"]
    assert body["network"]["bands"]["0–30 days"] == 10


def _booking(**over):
    base = {"dealerId": "d1", "dealer": "Dealer A", "outletId": "o1", "outlet": "Outlet 1",
            "bookedOn": date(2026, 11, 10), "model": "SUV", "consultant": "Asha Rout", "journeyId": None,
            "strongMatch": False, "pin": "751010", "districtRaw": "KHORDHA", "source": "Newspaper",
            "enquiryType": "Field", "purchaseType": "First Time Buy", "fuel": "DIESEL", "financeBy": "Dealer",
            "stage": "Booked", "invoiced": False, "cancelled": False, "dumpDate": date(2026, 11, 28)}
    return {**base, **over}


def test_outreach_places_dms_bookings_by_the_dms_pin_and_counts_how_they_came():
    assert principal.clean_pin("751010.0") == "751010" and principal.clean_pin("75101") is None
    master = {"751010": {"district": "Khordha", "localities": ["Rasulgarh"]},
              "753001": {"district": "Cuttack", "localities": []}}
    rows = [
        _booking(invoiced=True, stage="Invoiced", journeyId="j1"), _booking(source="Broker"),
        _booking(pin="753001", districtRaw="CUTTACK", dealer="Dealer B", dealerId="d2", outletId="o2", outlet="Outlet 2"),
        _booking(pin=None, districtRaw="Cattack"), _booking(pin=None, districtRaw=None, cancelled=True, stage="Cancellation Initiated"),
    ]
    facts = [_fact(dmsPin="751010", pin="751010"), _fact(dmsPin="751010", pin="753001"), _fact(dmsPin=None, pin="751010"),
             _fact(journeyId="j1", pin="753001", districtRaw=None), _fact(journeyId="j2", pin=None)]
    rows[1]["journeyId"] = "j2"     # in Verigence, but its KYC papers gave no PIN
    body = principal.outreach_report(rows, facts, master=master, outlet_pin={"o1": "751010"})
    basis = body["basis"]
    assert (basis["bookings"], basis["invoiced"], basis["cancelled"], basis["withPin"], basis["pinOnMap"]) == (5, 1, 1, 3, 3)
    assert basis["withDistrict"] == 4 and basis["kycCompared"] == 2 and basis["kycSamePin"] == 1
    assert basis["kycSameDistrict"] == 1
    cuttack = _row(body["districts"], "Cuttack")
    assert cuttack["bookings"] == 2 and cuttack["byDealer"] == {"Dealer B": 1, "Dealer A": 1}
    assert _row(body["sources"], "Newspaper")["bookings"] == 4 and _row(body["sources"], "Broker")["invoiced"] == 0
    assert body["pins"][0]["label"] == "751010" and body["pins"][0]["invoiced"] == 1
    # The map's cells are the catchment map's own shape: one per PIN, outlet and model.
    cell = next(c for c in body["map"]["cells"] if c["pin"] == "751010")
    assert cell["journeys"] == 2 and cell["delivered"] == 1 and cell["onMap"] is True and cell["model"] is None
    assert body["map"]["outlets"][0]["pin"] == "751010" and body["map"]["offMap"] == 0
    # The same bookings by the KYC PIN: only the booking whose Verigence file has one is placed,
    # and it lands where its address proof says (Cuttack), not where the DMS says (Khordha).
    kyc = body["kycMap"]
    assert (kyc["placed"], kyc["noFile"], kyc["noPin"]) == (1, 3, 1)
    assert [(c["pin"], c["district"], c["journeys"], c["delivered"]) for c in kyc["cells"]] == [("753001", "Cuttack", 1, 1)]
    # The district and PIN tables can follow the KYC PIN too.
    assert [(d["label"], d["bookings"]) for d in kyc["districts"]] == [("Cuttack", 1)] and kyc["pins"][0]["label"] == "753001"


def test_outreach_of_deliveries_counts_the_same_deliveries_and_reads_each_ones_own_dms_booking():
    master = {"751010": {"district": "Khordha", "localities": ["Rasulgarh"]},
              "753001": {"district": "Cuttack", "localities": []}}
    matched = _booking(journeyId="j1", strongMatch=True, source="Broker", pin="751010")
    loose = _booking(journeyId="j2", strongMatch=False, source="Newspaper", pin="753001")
    deliveries = [
        _fact(journeyId="j1", dmsBooking=matched, dmsPin="751010", pin="753001"),
        _fact(journeyId="j2", dmsBooking=loose, dmsPin=None, pin="751010"),     # matched loosely: the DMS is not read
        _fact(journeyId="j3", pin=None),                                         # no booking dump, no KYC PIN
    ]
    rows = principal.delivery_rows(deliveries)
    body = principal.outreach_report(rows, deliveries, master=master, basis="deliveries")
    basis = body["basis"]
    # Every delivery is counted, placed or not: the count is the Deliveries report's own.
    assert (basis["bookings"], basis["invoiced"], basis["inVerigence"], basis["inDms"], basis["withPin"]) == (3, 3, 3, 1, 1)
    assert _row(body["sources"], "Broker")["bookings"] == 1
    assert _row(body["sources"], principal.NOT_IN_DMS)["bookings"] == 2
    assert [(d["label"], d["bookings"]) for d in body["districts"]] == [("Khordha", 1)]
    kyc = body["kycMap"]
    assert (kyc["placed"], kyc["noFile"], kyc["noPin"]) == (2, 0, 1)
    assert sorted((d["label"], d["bookings"]) for d in kyc["districts"]) == [("Cuttack", 1), ("Khordha", 1)]
    assert "delivery date" in body["notes"][0]


def test_the_market_sets_the_makers_published_retail_beside_the_dealerships_deliveries():
    figures = {
        "geography": "India", "collectedOn": "2026-11-29", "notes": ["n"], "sources": [],
        "series": [
            {"segment": "PV", "month": "2026-09", "maker": "Industry", "units": 400000, "sharePercent": 100},
            {"segment": "PV", "month": "2026-09", "maker": "Mahindra & Mahindra", "units": 50000, "sharePercent": 12.5},
            {"segment": "PV", "month": "2026-10", "maker": "Industry", "units": 500000, "sharePercent": 100},
            {"segment": "PV", "month": "2026-10", "maker": "Mahindra & Mahindra", "units": 60000, "sharePercent": 12.0},
        ],
    }
    figures["state"] = {
        "geography": "Odisha", "collectedOn": "2026-11-29", "monthToDate": "2026-11", "months": ["2026-09", "2026-10", "2026-11"],
        "source": {"title": "VAHAN", "url": "https://example.org"}, "notes": ["state note"],
        "segments": [{"segment": "PV", "label": "Cars", "totalLabel": "Makers listed", "total": [4000, 5000, 3000],
                      "makers": [{"maker": "Mahindra & Mahindra", "units": [1000, 1200, 900]}]}],
    }
    deliveries = ([_fact(deliveryDate=date(2026, 9, 29))]      # the programme's first, part month
                  + [_fact(deliveryDate=date(2026, 10, 9)) for _ in range(60)]
                  + [_fact(deliveryDate=date(2026, 11, 9), category="EV") for _ in range(90)]
                  + [_fact(deliveryDate=date(2026, 11, 9), category="CV", dealer="Dealer B")])
    body = principal.market_report(deliveries, figures=figures, today=date(2026, 11, 29))
    assert body["months"] == ["2026-09", "2026-10", "2026-11"] and body["basis"]["monthToDate"] == "2026-11"
    assert body["basis"]["monthsInBoth"] == ["2026-09", "2026-10"]
    pv = next(h for h in body["home"] if h["segment"] == "PV")
    assert pv["units"] == [50000, 60000, None] and pv["changePercent"] == [None, 20.0, None]
    assert pv["industryChangePercent"] == [None, 25.0, None]
    # With no DMS delivery register, the first month with enough deliveries (October) may be a part
    # month, and November is the month to date: neither is a base to measure a change or a share from.
    assert pv["dealerships"] == [1, 60, 90] and pv["dealershipsChangePercent"] == [None, None, None]
    assert pv["perThousand"] == [None, 1.0, None]
    # In the state: the maker's registrations, and the dealerships' deliveries beside them.
    odisha = body["state"]["segments"][0]
    assert odisha["home"] == [1000, 1200, 900] and odisha["homeSharePercent"] == [25.0, 24.0, 30.0]
    assert odisha["dealerships"] == [1, 60, 90] and odisha["dealershipsSharePercent"] == [None, None, None]
    assert odisha["dealers"] == [{"dealer": "Dealer A", "units": [1, 60, 90], "sharePercent": [None, None, None]}]
    assert body["growth"] is None and body["territory"] is None      # no year-before months, no districts on file
    assert "state note" in body["notes"]
    a = next(d for d in body["dealers"] if d["dealer"] == "Dealer A")
    assert a["total"] == [1, 60, 90] and a["segments"] == [{"segment": "PV", "units": [1, 60, 90]}]


def _state(**over):
    """Two years of a small state: the market and the home maker month by month."""
    months = [f"{year}-{month:02d}" for year in (2025, 2026) for month in range(1, 13)]
    market = [1000] * 12 + [1200] * 9 + [2000, 1500, 300]
    home = [100] * 12 + [150] * 9 + [300, 180, 40]
    rival = [400] * 12 + [420] * 9 + [700, 600, 100]
    state = {
        "geography": "Odisha", "collectedOn": "2026-12-08", "monthToDate": "2026-12", "months": months,
        "source": {"title": "VAHAN", "url": "https://example.org"}, "notes": [],
        "segments": [{"segment": "PV", "label": "Cars", "totalLabel": "Makers listed", "total": market,
                      "makers": [{"maker": "Mahindra & Mahindra", "units": home}, {"maker": "Rival", "units": rival}],
                      "electric": {"maker": "Mahindra & Mahindra", "units": [10] * 12 + [30] * 12}}],
        "districts": {"months": months, "rows": [
            {"district": "Cuttack", "offices": ["Kataka"],
             "PV": {"home": [60] * 12 + [90] * 9 + [180, 100, 20], "total": [600] * 12 + [700] * 9 + [1200, 900, 200]},
             "CV": {"home": [0] * 24, "total": [0] * 24}},
            {"district": "Puri", "offices": ["Puri"],
             "PV": {"home": [40] * 12 + [60] * 9 + [120, 80, 20], "total": [400] * 12 + [500] * 9 + [800, 600, 100]},
             "CV": {"home": [0] * 24, "total": [0] * 24}}]},
    }
    return {"geography": "India", "collectedOn": "2026-12-08", "notes": [], "sources": [], "series": [],
            "state": {**state, **over}}


def _register(dealer, day, n, *, model="SUV", segment="PV"):
    return [{"dealerId": dealer, "dealer": dealer, "outletId": None, "day": day, "journeyId": None, "model": model,
             "segment": segment} for _ in range(n)]


def test_a_dealership_is_counted_from_the_fuller_of_its_two_records_and_measured_only_on_whole_months():
    # October: Verigence holds 60 of the 100 vehicles in the dealership's own DMS delivery register.
    deliveries = ([_fact(deliveryDate=date(2026, 10, 20)) for _ in range(60)]
                  + [_fact(deliveryDate=date(2026, 11, 12)) for _ in range(90)]
                  + [_fact(deliveryDate=date(2026, 12, 3)) for _ in range(12)])
    register = (_register("Dealer A", date(2026, 10, 2), 100) + _register("Dealer A", date(2026, 11, 5), 88)
                + _register("Dealer A", date(2026, 12, 4), 9))
    held = principal.own_units(deliveries, register, today=date(2026, 12, 8))
    assert held["record"][("Dealer A", "2026-10")] == {"verigence": 60, "register": 100, "source": "DMS"}
    assert held["record"][("Dealer A", "2026-11")] == {"verigence": 90, "register": 88, "source": "VERIGENCE"}
    assert held["units"][("Dealer A", "2026-10", "PV")] == 100 and held["units"][("Dealer A", "2026-11", "PV")] == 90
    # The register starts on 2 October, so October is whole; December is the month to date.
    assert held["measured"]["Dealer A"] == {"2026-10", "2026-11"}
    # A register that starts mid-month leaves that month out.
    late = principal.own_units(deliveries, _register("Dealer A", date(2026, 10, 19), 70) + register[100:],
                               today=date(2026, 12, 8))
    assert late["measured"]["Dealer A"] == {"2026-11"}


def test_growth_sets_the_state_the_maker_and_the_dealership_against_the_year_before():
    deliveries = ([_fact(deliveryDate=date(2026, 10, 20)) for _ in range(60)]
                  + [_fact(deliveryDate=date(2026, 11, 12), district="Cuttack") for _ in range(50)]
                  + [_fact(deliveryDate=date(2026, 11, 12), district="Puri") for _ in range(30)]
                  + [_fact(deliveryDate=date(2026, 11, 12)) for _ in range(10)]
                  + [_fact(deliveryDate=date(2026, 12, 3)) for _ in range(12)])
    register = _register("Dealer A", date(2026, 10, 2), 100) + _register("Dealer A", date(2026, 11, 5), 88)
    body = principal.market_report(deliveries, figures=_state(), today=date(2026, 12, 8), register=register)
    growth = body["growth"]
    assert growth["year"] == "2026" and growth["through"] == "2026-11" and len(growth["months"]) == 11
    pv = growth["segments"][0]
    # January to November: 1,200 x 9 + 2,000 + 1,500 against 1,000 x 11.
    assert pv["ytd"]["market"] == 14300 and pv["ytd"]["marketLastYear"] == 11000 and pv["ytd"]["marketYoyPercent"] == 30.0
    assert pv["ytd"]["home"] == 1830 and pv["ytd"]["homeYoyPercent"] == 66.4
    assert pv["ytd"]["sharePercent"] == 12.8 and pv["ytd"]["shareLastYearPercent"] == 10.0 and pv["ytd"]["sharePoints"] == 2.8
    assert pv["marketYoyPercent"][-1] == 50.0 and pv["homeYoyPercent"][-1] == 80.0 and pv["sharePoints"][-1] == 2.0
    assert pv["recent"]["months"] == ["2026-09", "2026-10", "2026-11"] and pv["recent"]["marketYoyPercent"] == 56.7
    assert [(m["maker"], m["units"], m["yoyPercent"], m["sharePoints"], m["home"]) for m in pv["makers"]] == [
        ("Rival", 5080, 15.5, -4.5, False), ("Mahindra & Mahindra", 1830, 66.4, 2.8, True)]
    assert pv["electric"] == {"units": 330, "lastYear": 110, "yoyPercent": 200.0}
    dealer = growth["dealers"][0]
    assert dealer["months"] == ["2026-10", "2026-11", "2026-12"] and dealer["units"] == [100, 90, 12]
    assert dealer["verigence"] == [60, 90, 12] and dealer["register"] == [100, 88, None]
    assert dealer["fromRegister"] == [True, False, False] and dealer["measured"] == [True, True, False]
    # Of the maker's registrations in the state: 100 of 300, then 90 of 180; December is to date.
    assert dealer["sharePercent"] == [33.3, 50.0, None]
    change = dealer["changes"][0]
    assert (change["from"], change["to"], change["dealerPercent"]) == ("2026-10", "2026-11", -10.0)
    assert change["homePercent"] == -40.0 and change["marketPercent"] == -25.0
    # The market fell, the maker lost share of it, and the dealership took more of the maker: the parts add up.
    assert change["marketEffect"] < 0 and change["homeShareEffect"] < 0 and change["ownShareEffect"] > 0
    assert round(change["marketEffect"] + change["homeShareEffect"] + change["ownShareEffect"], 1) == -10.0
    assert dealer["monthToDate"] == {"month": "2026-12", "throughDay": 3, "units": 12, "previousMonth": "2026-11",
                                     "previousSameDays": 0}
    assert growth["all"] is None                                     # one dealership: no line for them together
    # District by district, by the office of registration: this year's whole months against last year's.
    territory = body["territory"]
    assert territory["month"] == "2026-11" and len(territory["months"]) == 11
    cuttack = next(d for d in territory["districts"] if d["district"] == "Cuttack")
    assert cuttack["pv"]["home"] == 90 * 9 + 280 and cuttack["pv"]["market"] == 700 * 9 + 2100
    assert cuttack["pv"]["sharePercent"] == 13.0 and cuttack["pv"]["monthHome"] == 100
    assert cuttack["pv"]["shareLastYearPercent"] == 10.0 and cuttack["pv"]["sharePoints"] == 3.0
    assert cuttack["pv"]["homeYoyPercent"] == 65.2 and cuttack["pv"]["marketYoyPercent"] == 27.3
    # A district carries registrations only: deliveries by the customer's address are not set against them.
    assert set(cuttack) == {"district", "offices", "pv", "cv"}
    assert territory["state"]["pv"]["sharePercent"] == 12.8
    # The state's own block: a share only for the months the dealership is measured in.
    assert body["state"]["segments"][0]["dealers"][0]["sharePercent"][-3:] == [33.3, 50.0, None]


def test_the_dealerships_together_are_compared_only_on_months_every_one_of_them_is_measured_in():
    deliveries = ([_fact(deliveryDate=date(2026, 11, 12)) for _ in range(90)]
                  + [_fact(deliveryDate=date(2026, 12, 2)) for _ in range(5)]
                  + [_fact(deliveryDate=date(2026, 12, 2), dealer="Dealer B", dealerId="d2") for _ in range(7)]
                  + [_fact(deliveryDate=date(2026, 11, 20), dealer="Dealer B", dealerId="d2") for _ in range(40)])
    register = (_register("Dealer A", date(2026, 10, 2), 100) + _register("Dealer A", date(2026, 11, 5), 88)
                + _register("Dealer B", date(2026, 11, 1), 60) + _register("Dealer B", date(2026, 11, 2), 3))
    growth = principal.market_report(deliveries, figures=_state(), today=date(2026, 12, 8), register=register)["growth"]
    together = growth["all"]
    # October is whole for Dealer A only, so the two together are measured from November.
    assert together["months"] == ["2026-10", "2026-11", "2026-12"] and together["units"] == [100, 153, 12]
    assert together["measured"] == [False, True, False] and together["changes"] == []
    assert together["sharePercent"] == [None, 85.0, None]
    # The month to date adds both dealerships' days; the same days of November come from each one's record.
    assert together["monthToDate"] == {"month": "2026-12", "throughDay": 2, "units": 12, "previousMonth": "2026-11",
                                       "previousSameDays": 63}


def test_a_register_row_takes_its_segment_from_its_journey_else_from_the_registers_own_model_text():
    facts = [_fact(journeyId="j1", category="CV"), _fact(journeyId="j2", category="EV")]
    register = [
        {"journeyId": "j1", "model": "MAXX HD"}, {"journeyId": "j2", "model": "XEV 9E"},
        {"journeyId": None, "model": "Maxx-HD"},            # the same text as a matched row
        {"journeyId": None, "model": "MAXX CITY 1.3"},      # the same first word
        {"journeyId": None, "model": "UNKNOWN THING"}, {"journeyId": None, "model": None},
    ]
    principal.register_segments(register, facts)
    assert [r["segment"] for r in register] == ["CV", "PV", "CV", "CV", "Other", "Other"]


def test_the_published_figures_on_file_are_whole_and_named():
    figures = principal.market_figures()
    assert figures["geography"] == "India" and figures["sources"]
    state = figures["state"]
    for segment in state["segments"]:
        assert len(segment["total"]) == len(state["months"])
        assert all(len(m["units"]) == len(state["months"]) for m in segment["makers"])
    for row in figures["series"]:
        assert row["segment"] in ("PV", "CV") and row["units"] > 0 and len(row["month"]) == 7
    months = {row["month"] for row in figures["series"]}
    for month in months:
        for segment in ("PV", "CV"):
            assert any(r["maker"] == "Industry" for r in figures["series"] if r["month"] == month and r["segment"] == segment)
            assert any(s["month"] == month and s["segment"] == segment for s in figures["sources"])


def _policy(premium, covers=(), insurer="Universal Sompo General Insurance"):
    return {"insurer": insurer, "policyNumber": "P-1", "premium": float(premium), "insuranceBy": None,
            "confirmed": None, "agentName": None, "agentCode": None, "mispCode": None, "covers": list(covers)}


def test_insurance_sets_inhouse_against_outside_and_prices_what_went_outside():
    inhouse = {"channel": insights.INHOUSE_STATEMENT}
    outside = {"channel": insights.OUTSIDE_UNCONFIRMED}
    deliveries = (
        [_fact(**inhouse, charged={"insurance_amount": 40000.0}, policy=_policy(40000, ["Zero Depreciation", "Engine Protect"]))
         for _ in range(6)]
        + [_fact(**outside, policy=_policy(26000, ["Zero Depreciation"], insurer="The Oriental Insurance Co")) for _ in range(2)]
        + [_fact(model="Truck", category="CV", dealer="Dealer B", dealerId="d2", outletId="o2", outlet="Outlet 2",
                 exShowroom=800_000.0, **inhouse, charged={"insurance_amount": 30000.0}, policy=_policy(30000))]
        + [_fact(model="Truck", category="CV", dealer="Dealer B", dealerId="d2", outletId="o2", outlet="Outlet 2",
                 exShowroom=800_000.0, **outside, policy=_policy(24000)) for _ in range(3)]
        + [_fact(statement=False, **outside)]                       # no NDC yet: not counted
    )
    body = principal.insurance_report(deliveries)
    net = body["network"]
    assert (net["deals"], net["inhouse"], net["outside"], net["inhousePercent"]) == (12, 7, 5, 58.3)
    assert (net["inhouseRate"], net["outsideRate"]) == (4.0, 3.0)   # premium over ex-showroom, the middle one
    # Two SUVs outside at the SUV's 40,000 and three trucks at the truck's 30,000.
    assert net["lostPremium"] == 2 * 40000 + 3 * 30000
    b = _row(body["dealers"], "Dealer B")
    # Trucks are written in-house one time in four across the network: Dealer B is at its mix.
    assert (b["inhousePercent"], b["expectedPercent"], b["gapPolicies"]) == (25.0, 25.0, 0)
    assert _row(body["models"], "SUV")["inhousePercent"] == 75.0
    names = {i["insurer"]: (i["inhouse"], i["outside"]) for i in body["insurers"]}
    assert names[insights.insurer_group("The Oriental Insurance Co")] == (0, 2)
    cover = next(c for c in body["covers"] if c["cover"] == insights.cover_group("Engine Protect"))
    assert (cover["inhousePercent"], cover["outsidePercent"]) == (100.0, 0.0)
    assert body["statementCheck"]["compared"] == 7 and body["statementCheck"]["equal"] == 7
    _uniform_insurance(body)
    assert [(c["label"], c["deals"]) for c in body["channels"]] == [("In-house", 7), ("Outside", 5)]


def test_insurance_on_deliveries_is_broken_up_by_pv_cv_and_ev():
    """Product owner 2026-12-23: "for insurance need to show break up EV, CV, PV wise"."""
    inhouse = {"channel": insights.INHOUSE_STATEMENT, "charged": {"insurance_amount": 40000.0}}
    outside = {"channel": insights.OUTSIDE_UNCONFIRMED}
    b = {"dealer": "Dealer B", "dealerId": "d2", "outletId": "o2", "outlet": "Outlet 2"}
    deliveries = (
        [_fact(category="EV", model="E-SUV", **inhouse, policy=_policy(40000)) for _ in range(3)]
        + [_fact(category="EV", model="E-SUV", **outside, policy=_policy(30000))]
        + [_fact(category="CV", model="Truck", **b, **inhouse, policy=_policy(40000))]
        + [_fact(category="CV", model="Truck", **b, **outside, policy=_policy(24000)) for _ in range(3)]
        + [_fact(category="PV", **b, **inhouse, policy=_policy(40000)) for _ in range(2)]
        # No SKU yet: the category its DMS model gave, and one nothing names.
        + [_fact(category=None, model=None, vehicleCategory="CV", **outside, policy=_policy(24000)), _fact(category=None, model=None)]
        + [_fact(category="PV", statement=False, **inhouse)]        # no NDC yet: not counted
    )
    body = principal.insurance_report(deliveries)
    rows = body["categories"]
    assert [(r["key"], r["label"], r["deals"], r["inhouse"], r["outside"]) for r in rows] == [
        ("PV", "PV", 2, 2, 0), ("CV", "CV", 5, 1, 4), ("EV", "EV", 4, 3, 1), ("-", "Category not set", 1, 0, 1)]
    assert [r["inhousePercent"] for r in rows] == [100.0, 20.0, 75.0, 0.0]
    assert sum(r["deals"] for r in rows) == body["network"]["deals"] == 12 and body["basis"]["categoryNotSet"] == 1
    assert body["categoryNames"]["EV"] == "Electric vehicles"
    inside = {(r["parent"], r["category"]): (r["deals"], r["inhousePercent"]) for r in body["dealerCategories"]}
    assert inside == {("Dealer A", "EV"): (4, 75.0), ("Dealer A", "CV"): (1, 0.0), ("Dealer A", "-"): (1, 0.0),
                      ("Dealer B", "CV"): (4, 25.0), ("Dealer B", "PV"): (2, 100.0)}
    _uniform_insurance(body)


def test_insurance_lists_who_took_the_outside_policies():
    outside = {"channel": insights.OUTSIDE_UNCONFIRMED}

    def policy(name, code, insurer="The Oriental Insurance Co"):
        return {**_policy(25000, insurer=insurer), "agentName": name, "agentCode": code}

    deliveries = (
        [_fact(**outside, policy=policy("Ramesh Agencies", "AG-101")) for _ in range(3)]
        + [_fact(**outside, policy=policy("RAMESH  AGENCIES", "AG-1O1"), dealer="Dealer B", dealerId="d2")]   # the code misread
        + [_fact(**outside, policy=policy("City Broker", None, insurer="United India Insurance"))]
        + [_fact(channel=insights.INHOUSE_STATEMENT, charged={"insurance_amount": 40000.0}, policy=_policy(40000))]
    )
    agents = principal.insurance_report(deliveries)["outsideAgents"]
    first = agents[0]
    # One agent read under two codes is one row; the in-house policy is not in the list.
    assert (first["agent"], first["policies"], first["premium"]) == ("Ramesh Agencies", 4, 100000)
    assert first["byDealer"] == {"Dealer A": 3, "Dealer B": 1} and len(first["codes"]) == 2
    assert first["insurers"][0]["policies"] == 4 and "journeys" not in first
    assert [(a["agent"], a["policies"]) for a in agents[1:]] == [("City Broker", 1)]


def test_rsa_fastag_and_warranty_are_each_measured_against_the_models_and_the_best_dealership():
    def taken(**charged):
        return {"charged": {k: float(v) for k, v in charged.items()}}

    b = {"dealer": "Dealer B", "dealerId": "d2", "outletId": "o2", "outlet": "Outlet 2"}
    deliveries = (
        [_fact(**taken(rsa_amount=900, fastag_amount=500)) for _ in range(6)]
        + [_fact(**taken(rsa_amount=700)) for _ in range(2)]
        + [_fact() for _ in range(2)]                                              # Dealer A: 10 deliveries
        + [_fact(**b, **taken(fastag_amount=400, extended_warranty_amount=12000)) for _ in range(2)]
        + [_fact(**b) for _ in range(8)]                                           # Dealer B: 10 deliveries
        + [_fact(statement=False, **taken(rsa_amount=900))]                        # no NDC yet: not counted
    )
    body = principal.addons_report(deliveries)
    assert [p["key"] for p in body["products"]] == ["rsa", "fastag", "extendedWarranty"]
    net = body["network"]
    assert net["deals"] == 20 and net["rsa"]["taken"] == 8 and net["rsa"]["percent"] == 40.0
    assert net["rsa"]["notTaken"] == 12 and net["rsa"]["amount"] == 6 * 900 + 2 * 700 and net["rsa"]["typical"] == 900
    assert net["extendedWarranty"]["taken"] == 2 and net["extendedWarranty"]["typical"] == 12000
    a, dealer_b = _row(body["dealers"], "Dealer A"), _row(body["dealers"], "Dealer B")
    # One model across both: each is expected at the network's 40% for RSA.
    assert (a["rsa"]["percent"], a["rsa"]["expectedPercent"], a["rsa"]["gap"]) == (80.0, 40.0, 4)
    assert (dealer_b["rsa"]["percent"], dealer_b["rsa"]["gap"]) == (0.0, -4)
    rsa = next(r for r in body["reach"] if r["key"] == "rsa")
    # At Dealer A's 80%, Dealer B would sell RSA on 8 more deliveries, at the typical 900.
    assert (rsa["bestDealer"], rsa["bestPercent"], rsa["units"], rsa["amount"]) == ("Dealer A", 80.0, 8, 7200)
    assert {r["dealer"]: r["units"] for r in rsa["dealers"]} == {"Dealer A": 0, "Dealer B": 8}


def test_accessories_are_measured_against_what_the_same_models_bring():
    deliveries = (
        [_fact(charged={"accessories_cost": 30000.0}, discounts=_given(40000)) for _ in range(2)]
        + [_fact(charged={"accessories_cost": 10000.0})]
        + [_fact()]
        + [_fact(dealer="Dealer B", dealerId="d2", outletId="o2", outlet="Outlet 2", charged={"accessories_cost": 2000.0})
           for _ in range(2)]
        + [_fact(model="Truck", category="CV", dealer="Dealer B", dealerId="d2", outletId="o2", outlet="Outlet 2",
                 charged={"accessories_cost": 5000.0})]
    )
    lines = [{"journeyId": deliveries[0]["journeyId"], "label": "Seat cover set", "units": 1.0, "net": 30000.0},
             {"journeyId": deliveries[3]["journeyId"], "label": "Mud flap", "units": 1.0, "net": 900.0}]
    body = principal.accessories_report(deliveries, lines)
    net = body["network"]
    assert (net["deals"], net["takers"], net["none"], net["attachPercent"]) == (7, 6, 1, 85.7)
    assert net["amount"] == 79000 and net["perDelivery"] == 11286 and net["coveredByDiscount"] == 2
    # An SUV brings 74,000 / 6 = 12,333 across the network; a truck 5,000.
    a, b = _row(body["dealers"], "Dealer A"), _row(body["dealers"], "Dealer B")
    assert (a["perDelivery"], a["expectedPerDelivery"], a["gap"]) == (17500, 12333, 20667)
    assert (b["perDelivery"], b["expectedPerDelivery"], b["gap"]) == (3000, 9889, -20667)
    assert [x["deals"] for x in body["valueBands"]] == [1, 2, 2, 0, 2, 0]
    inv = body["invoices"]
    assert (inv["takers"], inv["withInvoice"], inv["chargedNoInvoice"], inv["invoiceNoCharge"]) == (6, 1, 5, 1)
    assert (inv["compared"], inv["agree"]) == (1, 1) and body["items"]["journeysWithInvoice"] == 2
    assert body["discount"]["withAccessories"] == {"deals": 6, "perCar": 13333}


def test_the_accessories_drill_down_lists_what_one_model_or_one_dealership_was_fitted_with():
    b = {"dealer": "Dealer B", "dealerId": "d2", "outletId": "o2", "outlet": "Outlet 2"}
    cars = [_fact(charged={"accessories_cost": 9000.0}) for _ in range(10)] + [_fact(**b) for _ in range(10)]
    lines = ([{"journeyId": f["journeyId"], "label": "Seat  cover set", "units": 1.0, "net": 6000.0} for f in cars[:8]]
             + [{"journeyId": f["journeyId"], "label": "SEAT COVER SET", "units": 1.0, "net": 6000.0} for f in cars[10:12]]
             + [{"journeyId": f["journeyId"], "label": "Mud flap", "units": 4.0, "net": 800.0} for f in cars[:20]])
    drill = principal.accessories_report(cars, lines)["drill"]
    assert drill["deliveriesWithInvoice"] == 20
    suv = drill["models"][0]
    assert (suv["label"], suv["deliveries"], suv["itemsSeen"], suv["value"]) == ("SUV", 20, 2, 10 * 6000 + 20 * 800)
    flap, cover = suv["items"]
    assert (flap["label"], flap["deliveries"], flap["fitPercent"], flap["units"], flap["perUnit"]) == ("MUD FLAP", 20, 100.0, 80, 200)
    # The seat cover goes on 8 of Dealer A's 10 and 2 of Dealer B's 10.
    assert (cover["deliveries"], cover["fitPercent"]) == (10, 50.0) and cover["split"] == {"Dealer A": 80.0, "Dealer B": 20.0}
    dealer_b = next(d for d in drill["dealers"] if d["label"] == "Dealer B")
    assert [(i["label"], i["fitPercent"]) for i in dealer_b["items"]] == [("MUD FLAP", 100.0), ("SEAT COVER SET", 20.0)]


def test_buyers_are_individuals_by_age_group_and_model():
    assert principal.birth_year("1988", latest=2008) == 1988 and principal.birth_year("14/02/1990", latest=2008) == 1990
    assert principal.birth_year("2015-01-01", latest=2008) is None and principal.birth_year("n/a", latest=2008) is None
    assert principal.age_group(25) == "18–25" and principal.age_group(26) == "26–35" and principal.age_group(70) == "56 and above"
    deliveries = (
        [_fact(age=24, gender="M", model="Truck", category="CV") for _ in range(2)]
        + [_fact(age=30, gender="F", charged={"accessories_cost": 20000.0}) for _ in range(3)]
        + [_fact(age=60, gender="M", exShowroom=2_000_000.0, charged={"accessories_cost": 50000.0})]
        + [_fact(age=None, gender=None)]                               # papers gave no date of birth
        + [_fact(age=45, gender="M", customerType="CORPORATE")]        # the signatory's age: left out
    )
    body = principal.buyers_report(deliveries)
    assert body["basis"]["individuals"] == 7 and body["basis"]["withAge"] == 6 and body["basis"]["notIndividuals"] == 1
    groups = {g["group"]: g for g in body["groups"]}
    assert groups["18–25"]["deliveries"] == 2 and groups["18–25"]["commercialPercent"] == 100.0
    assert groups["26–35"]["accessoriesPerDelivery"] == 20000 and groups["26–35"]["sharePercent"] == 50.0
    assert groups["56 and above"]["typicalExShowroom"] == 2_000_000 and groups["36–45"]["deliveries"] == 0
    suv = _row(body["models"], "SUV")
    assert suv["bands"] == {"18–25": 0, "26–35": 3, "36–45": 0, "46–55": 0, "56 and above": 1}
    assert (suv["typicalAge"], suv["under36Percent"], suv["over45Percent"], suv["femalePercent"]) == (30, 75.0, 25.0, 75.0)
    women = next(g for g in body["genders"] if g["gender"] == "Women")
    assert women["deliveries"] == 3 and women["topModels"] == [{"model": "SUV", "deliveries": 3}]
