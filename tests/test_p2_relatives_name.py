"""A relative's name is never the customer's (live 2026-12-04, UTK-SB-261204-006).

Kanishk's file held the address side of his Aadhaar, read as holder "Sunil Kumar",
S/O "Sunil Kumar" -- his father. It was read before his PAN, so the customer was
first named "Sunil Kumar", and the entered name (set once, from the first name read)
kept it after the PAN and the Aadhaar's front named him KANISHK. File identity kept
"Sunil Kumar" too, against the PAN, the Aadhaar, the docket and the receipt.

Now a KYC holder name that is the page's own relative names nobody, the entered name
follows the verified KYC name when it is a relative printed on the booking's KYC, and
file identity names the customer by what the papers agree on."""
from __future__ import annotations

import pytest
import test_p2_file_identity as fid
from conftest import delete_tenant_data
from p2_support import create_p2_journey, database_engine
from sqlalchemy import text
from test_p2_customer_name_leftovers import _customer, _entered, _events

from audit_core.db import set_tenant_context
from audit_core.uc03_p2_file_identity import _best, _parties, classify
from audit_core.uc03_p2_names import is_relatives_name

AADHAAR_BACK = {"aadhaar_number": "3400 9359 6681", "aadhaar_name": "Sunil Kumar",
                "aadhaar_relationship_type": "S/O", "aadhaar_relationship_name": "Sunil Kumar"}
AADHAAR_FRONT = {"aadhaar_number": "3400 9359 6681", "aadhaar_name": "Kanishk"}
PAN = {"pan_number": "GHKPK9416H", "pan_name": "KANISHK", "pan_father_name": "SUNIL KUMAR"}


@pytest.mark.parametrize(("name", "relatives", "expected"), [
    ("Sunil Kumar", ["Sunil Kumar"], True),
    ("SUNIL  KUMAR", ["sunil kumar"], True),
    ("Kanishk", ["Sunil Kumar"], False),
    ("RAJESH KUMAR SAHOO", ["RAMESH KUMAR SAHOO"], False),  # one letter apart: two people
    ("Sunil Kumar", [], False),
    ("Sunil Kumar", [None], False),
    (None, ["Sunil Kumar"], False),
])
def test_a_relatives_name_is_the_same_words_exactly(name, relatives, expected):
    assert is_relatives_name(name, relatives) is expected


def test_file_identity_never_takes_the_relative_and_follows_the_papers():
    files = [fid._file("kanishk", "Kanishk.pdf", 0,
                       ("aadhaar", AADHAAR_BACK),
                       ("pan_card", PAN),
                       ("aadhaar", AADHAAR_FRONT),
                       ("booking_docket", {"customer_name": "KANISHK"}),
                       ("dealer_receipt", {"customer_name": "KANISHK - GHKPK9416H"}),
                       pages=5)]
    decision = classify(files)
    assert decision.customer_name in ("KANISHK", "Kanishk")
    assert decision.files["kanishk"].status == "BELONGS"
    # The address side still counts by its Aadhaar number, unnamed.
    back = [p for p in _parties(files).parties if p.aadhaar and not p.name]
    assert back and back[0].doc_type == "aadhaar"


def test_between_two_kyc_names_the_one_more_papers_agree_on_names_the_customer():
    # Without the relative rule (no S/O read), a misread KYC name still loses to the papers.
    files = [fid._file("k", "Kanishk.pdf", 0,
                       ("aadhaar", {"aadhaar_number": "3400 9359 6681", "aadhaar_name": "Sunil Kumar"}),
                       ("pan_card", {"pan_number": "GHKPK9416H", "pan_name": "KANISHK"}),
                       ("booking_docket", {"customer_name": "KANISHK"}),
                       ("dealer_receipt", {"customer_name": "KANISHK - GHKPK9416H"}))]
    parties = _parties(files).parties
    assert _best(parties)[0] == "KANISHK"


@pytest.fixture
def journey():
    engine = database_engine()
    created = create_p2_journey(engine, prefix="p2rel")
    try:
        yield created
    finally:
        delete_tenant_data(engine, created.tenant_id)
        engine.dispose()


def test_an_aadhaar_read_as_its_own_relative_does_not_name_the_customer(journey, monkeypatch):
    monkeypatch.delenv("P2_FILE_IDENTITY_ENFORCE", raising=False)
    requirements = fid._requirements(journey)
    fid._upload(journey, requirements, "Kanishk.pdf", 0, [("aadhaar", "aadhaar", AADHAAR_BACK)])
    fid._settle(journey)
    assert _customer(journey)["legal_name"] is None


def test_the_entered_name_leaves_the_fathers_name_for_the_verified_kyc_name(journey, monkeypatch):
    monkeypatch.delenv("P2_FILE_IDENTITY_ENFORCE", raising=False)
    requirements = fid._requirements(journey)
    fid._upload(journey, requirements, "Kanishk.pdf", 0, [
        ("aadhaar", "aadhaar", AADHAAR_BACK),
        ("pan_card", "pan_card", PAN),
        ("booking_docket", "booking_docket", {"customer_name": "KANISHK"}),
    ])
    _entered(journey, "Sunil Kumar")  # as the first name read set it live
    fid._settle(journey)
    assert _customer(journey) == {"display_name": "KANISHK", "legal_name": "KANISHK",
                                  "legal_name_status": "VERIFIED"}
    [followed] = _events(journey, "ENTERED_NAME_FOLLOWS_CUSTOMER")
    assert (followed["from"], followed["to"]) == ("Sunil Kumar", "KANISHK")
    assert "relative" in followed["reason"]
    with journey.engine.begin() as connection:
        set_tenant_context(connection, journey.tenant_id)
        decided = connection.execute(
            text("SELECT customer_name FROM auditcore.p2_journey_file_identity WHERE tenant_id=:t AND journey_id=:j"),
            {"t": journey.tenant_id, "j": journey.journey_id}).scalar_one()
    assert decided == "KANISHK"
    fid._settle(journey)  # and stays, nothing more
    assert len(_events(journey, "ENTERED_NAME_FOLLOWS_CUSTOMER")) == 1


def test_an_entered_name_that_is_nobodys_relative_stays(journey, monkeypatch):
    monkeypatch.delenv("P2_FILE_IDENTITY_ENFORCE", raising=False)
    requirements = fid._requirements(journey)
    fid._upload(journey, requirements, "Kanishk.pdf", 0, [("pan_card", "pan_card", PAN)])
    _entered(journey, "Kanishk Singh")  # a PC's spelling: not a relative printed on the KYC
    fid._settle(journey)
    assert _customer(journey)["display_name"] == "Kanishk Singh"
    assert _events(journey, "ENTERED_NAME_FOLLOWS_CUSTOMER") == []


def test_the_fix_job_names_old_bookings_again_and_a_dry_run_changes_nothing(journey, monkeypatch):
    from audit_core.uc03_relative_name_fix import run_relative_name_fix

    monkeypatch.delenv("P2_FILE_IDENTITY_ENFORCE", raising=False)
    requirements = fid._requirements(journey)
    fid._upload(journey, requirements, "Kanishk.pdf", 0, [
        ("aadhaar", "aadhaar", AADHAAR_BACK),
        ("pan_card", "pan_card", PAN),
        ("booking_docket", "booking_docket", {"customer_name": "KANISHK"}),
    ])
    with journey.engine.begin() as connection:  # as live before the fix: named by the father
        set_tenant_context(connection, journey.tenant_id)
        connection.execute(text("UPDATE auditcore.customers SET legal_name='Sunil Kumar', legal_name_status='VERIFIED' "
                                "WHERE tenant_id=:t AND customer_id=:c"),
                           {"t": journey.tenant_id, "c": journey.customer_id})
    _entered(journey, "Sunil Kumar")

    dry = run_relative_name_fix(journey.engine, f"{journey.tenant_id}:relatives", [])
    assert dry["bookings"] == 1 and dry["changing"] == 1 and dry["settleRequested"] == 0
    [change] = dry["changes"]
    assert change["changed"]["legal_name"] == ["Sunil Kumar", "KANISHK"]
    assert change["changed"]["display_name"] == ["Sunil Kumar", "KANISHK"]
    assert _customer(journey)["display_name"] == "Sunil Kumar"  # rolled back

    done = run_relative_name_fix(journey.engine, f"{journey.tenant_id}:relatives-commit", [])
    assert done["changing"] == 1 and done["settleRequested"] == 1 and done["failed"] == 0
    assert _customer(journey) == {"display_name": "KANISHK", "legal_name": "KANISHK",
                                  "legal_name_status": "VERIFIED"}


def test_a_holder_the_papers_name_stands_though_its_relative_reads_the_same(journey, monkeypatch):
    """The other misread: DI copies the holder's name into the father's line. The booking's
    own docket names the holder, so the holder stands."""
    monkeypatch.delenv("P2_FILE_IDENTITY_ENFORCE", raising=False)
    requirements = fid._requirements(journey)
    fid._upload(journey, requirements, "Kanishk.pdf", 0, [
        ("pan_card", "pan_card", {"pan_number": "GHKPK9416H", "pan_name": "KANISHK", "pan_father_name": "KANISHK"}),
        ("booking_docket", "booking_docket", {"customer_name": "Mr. Kanishk"}),
    ])
    fid._settle(journey)
    assert _customer(journey)["legal_name"] == "KANISHK"
    files = [fid._file("k", "Kanishk.pdf", 0,
                       ("pan_card", {"pan_number": "GHKPK9416H", "pan_name": "KANISHK", "pan_father_name": "KANISHK"}),
                       ("booking_docket", {"customer_name": "Mr. Kanishk"}))]
    assert classify(files).customer_name == "KANISHK"
