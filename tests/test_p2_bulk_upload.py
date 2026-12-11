"""Bulk upload of journey files (product owner 2026-11-03): the drop, exact duplicates, a
journey read per group, and each journey joined to the customer's booking or kept.
Real Postgres; storage, Document Intelligence and Security are doubles."""
from __future__ import annotations

import hashlib
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from conftest import delete_tenant_data
from fastapi.testclient import TestClient
from p2_support import (
    AllowAllAuthorization,
    P2Journey,
    add_evidence,
    add_extracted_field,
    add_page,
    create_p2_journey,
    database_engine,
)
from sqlalchemy import text

from audit_core import uc03_p2_bulk_upload as bulk_upload
from audit_core import uc03_p2_storage, uc03_p2_worker
from audit_core.db import set_tenant_context
from audit_core.dependencies import get_human_principal
from audit_core.main import app
from audit_core.security import HumanPrincipal
from audit_core.security_authorization import get_security_authorization_client

PAN = "ABCPE1234F"


@pytest.fixture(autouse=True)
def _di_moves_read_documents(monkeypatch):
    """Carrying a read document moves it at DI (2026-11-24, no double reading): DI faked."""
    from audit_core import uc03_document_capture_v2, uc03_duplicate_merge

    class _Di:
        def move_document(self, **_kwargs):
            return {"outcome": "moved"}

    monkeypatch.setattr(uc03_document_capture_v2, "get_di_capture_v2_client", _Di)
    monkeypatch.setattr(uc03_duplicate_merge, "_di_context_refs",
                        lambda _e, _t, ids: ("token", [f"ctx-{i}" for i in ids]))


class BucketDouble:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def presign_put(self, key: str, *, content_type: str, expires_seconds: int = 900) -> str:
        return f"https://r2.example/{key}?put"

    def head_object(self, key: str) -> dict:
        if key not in self.objects:
            raise KeyError(key)
        return {"contentLength": len(self.objects[key]), "contentType": "application/pdf", "etag": "e"}

    def get_object(self, key: str) -> bytes:
        if key not in self.objects and key.startswith("p2/"):  # a test page (p2_support.add_page)
            return b"%PDF-1.4 page " + key.encode()
        return self.objects[key]

    def put_object(self, key: str, payload: bytes, *, content_type: str) -> None:
        self.objects[key] = payload

    def list_keys(self, prefix: str) -> list[str]:
        return [k for k in self.objects if k.startswith(prefix)]

    def delete_objects(self, keys: list[str]) -> int:
        for k in keys:
            self.objects.pop(k, None)
        return len(keys)

    def presign_get(self, key: str, *, expires_seconds: int = 1800) -> str:
        return f"https://r2.example/{key}"


class FakeSecurity:
    def get_service_token(self, *, audience: str) -> str:
        return "token"


class FakeDi:
    def delete_document(self, **_) -> None:
        return None


@pytest.fixture
def s(monkeypatch):
    engine = database_engine()
    journey = create_p2_journey(engine, prefix="bulk")
    bucket = BucketDouble()
    monkeypatch.setattr(uc03_p2_storage, "get_p2_document_storage", lambda: bucket)
    monkeypatch.setattr(uc03_p2_worker, "get_p2_document_storage", lambda: bucket)
    monkeypatch.setattr(uc03_p2_worker, "get_security_oauth_client", FakeSecurity)
    monkeypatch.setattr(uc03_p2_worker, "get_di_capture_v2_client", FakeDi)
    app.dependency_overrides[get_human_principal] = lambda: HumanPrincipal(subject=journey.actor_id)
    app.dependency_overrides[get_security_authorization_client] = lambda: AllowAllAuthorization("PC")
    try:
        yield SimpleNamespace(journey=journey, bucket=bucket, client=TestClient(app, raise_server_exceptions=False),
                              base=f"/p2/v1/tenants/{journey.tenant_id}/bulk-uploads")
    finally:
        app.dependency_overrides.clear()
        delete_tenant_data(engine, journey.tenant_id)
        engine.dispose()


def _drop(s, files: dict[str, bytes]) -> str:
    """The PC's drop: open, add, put each file in storage, complete, submit."""
    created = s.client.post(s.base, json={"outletId": str(s.journey.outlet_id), "createdByName": "Ravi PC"})
    assert created.status_code == 201, created.text
    bulk_id = created.json()["bulkId"]
    added = s.client.post(f"{s.base}/{bulk_id}/files", json={"files": [
        {"filename": name, "contentType": "application/pdf", "sizeBytes": len(data)} for name, data in files.items()]})
    assert added.status_code == 200, added.text
    for item, data in zip(added.json()["files"], files.values(), strict=True):
        s.bucket.objects[item["objectKey"]] = data
        done = s.client.post(f"{s.base}/{bulk_id}/files/{item['fileId']}/complete")
        assert done.status_code == 200, done.text
    submitted = s.client.post(f"{s.base}/{bulk_id}/submit")
    assert submitted.status_code == 200, submitted.text
    return bulk_id


def _files(s, bulk_id: str) -> list[dict]:
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        return [dict(r) for r in c.execute(
            text("SELECT * FROM auditcore.p2_bulk_files WHERE tenant_id=:t AND bulk_id=:b ORDER BY original_filename"),
            {"t": s.journey.tenant_id, "b": bulk_id}).mappings().all()]


def _run_upload(s, bulk_id: str) -> dict:
    return bulk_upload.run_bulk_upload(s.journey.engine, f"{s.journey.tenant_id}:{bulk_id}")


def test_names_and_folders():
    folder = bulk_upload.bulk_folder("t1", "Utkal Mahindra", "Cuttack 3S")
    assert folder.startswith("p2-bulk/t1/Utkal-Mahindra/Cuttack-3S/2") and folder.count("/") == 4
    assert bulk_upload.plain_name("C:\\scans\\Asha Das KYC.pdf") == "Asha Das KYC.pdf"
    assert bulk_upload.numbered("Asha Das KYC.pdf", 2) == "Asha Das KYC (2).pdf"
    a = bulk_upload.group_key("Asha Das KYC.pdf", "1")
    assert a == bulk_upload.group_key("asha das invoice (2).pdf", "2") or a.startswith("stem:")


@pytest.mark.parametrize(("name", "number"), [
    ("ASHA TRAVELS-3518.pdf", "3518"),
    ("ASHA TRAVELS-3834.pdf", "3834"),
    ("HIRAMOHAN MANDAL-3933 (1).pdf", "3933"),            # a copy counter is not a number
    ("S_KUMAR_AND_COMPANY__R261431998 (4).pdf", "261431998"),
    ("Hiramohan Mandal Booking 4.pdf", None),             # a part number
    ("Asha Das KYC.pdf", None),
    ("Niranjan sahu Booking_20261116.pdf", None),         # a date
    ("Asha Das 16-11-2026.pdf", None),
    ("Asha Das-0042817.pdf", "42817"),
    ("Asha Das 9876543210 B-13000222.pdf", "9876543210-13000222"),
])
def test_the_number_in_a_files_name(name, number):
    from datetime import UTC, datetime

    assert bulk_upload.name_number(name, datetime(2026, 12, 2, tzinfo=UTC)) == number


def test_one_customers_files_with_different_numbers_are_a_group_each():
    """2026-12-02, ADI-BO-261202-015: two vehicles of one customer, named by their invoice
    numbers, were read on one journey."""
    names = ["ASHA TRAVELS-3518.pdf", "ASHA TRAVELS-3834.pdf", "Asha Travels.pdf",
             "Asha Das-3900.pdf", "Asha Das KYC.pdf", "IMG_0042.pdf"]
    numbers = bulk_upload.sale_numbers(names)
    keys = {name: bulk_upload.group_key(name, name, numbers) for name in names}
    assert keys["ASHA TRAVELS-3518.pdf"] == "stem:asha travels#3518"
    assert keys["ASHA TRAVELS-3834.pdf"] == "stem:asha travels#3834"
    assert keys["Asha Travels.pdf"] == "stem:asha travels"  # no number: on its own
    # One number for the customer, or none: one group, as before.
    assert keys["Asha Das-3900.pdf"] == keys["Asha Das KYC.pdf"] == "stem:asha das"
    assert keys["IMG_0042.pdf"] == "file:IMG_0042.pdf"
    # Two groups whose keys differ only at the end never share a journey, however long.
    long = "stem:" + "x" * 300
    assert bulk_upload._group_idempotency_key("b", long + "#3518") != bulk_upload._group_idempotency_key(
        "b", long + "#3834")
    assert bulk_upload._group_idempotency_key("b", "stem:asha das") == "p2-bulk:b:stem:asha das"


def test_two_vehicles_of_one_customer_in_a_drop_are_read_on_two_journeys(s):
    bulk_id = _drop(s, {"ASHA TRAVELS-3518.pdf": b"%PDF vehicle one",
                        "ASHA TRAVELS-3834.pdf": b"%PDF vehicle two",
                        "Asha Das-3900.pdf": b"%PDF asha delivery", "Asha Das KYC.pdf": b"%PDF asha kyc"})
    result = _run_upload(s, bulk_id)
    assert result["reading"] == 4 and result["groups"] == 3
    files = {f["original_filename"]: f for f in _files(s, bulk_id)}
    assert files["ASHA TRAVELS-3518.pdf"]["journey_id"] != files["ASHA TRAVELS-3834.pdf"]["journey_id"]
    assert files["Asha Das-3900.pdf"]["journey_id"] == files["Asha Das KYC.pdf"]["journey_id"]
    assert files["ASHA TRAVELS-3834.pdf"]["group_key"] == "stem:asha travels#3834"
    # A file left for a second run (a restart) is grouped as the first run would have.
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        was = files["ASHA TRAVELS-3834.pdf"]["journey_id"]
        c.execute(text("UPDATE auditcore.p2_bulk_files SET outcome='PENDING', group_key=NULL, journey_id=NULL "
                       "WHERE tenant_id=:t AND file_id=:f"),
                  {"t": s.journey.tenant_id, "f": files["ASHA TRAVELS-3834.pdf"]["file_id"]})
    _run_upload(s, bulk_id)
    again = {f["original_filename"]: f for f in _files(s, bulk_id)}
    assert again["ASHA TRAVELS-3834.pdf"]["journey_id"] == was


def test_the_drop_keeps_each_file_under_its_own_name_and_waits_for_submit(s):
    created = s.client.post(s.base, json={"outletId": str(s.journey.outlet_id)}).json()
    added = s.client.post(f"{s.base}/{created['bulkId']}/files", json={"files": [
        {"filename": "Asha Das.pdf", "contentType": "application/pdf", "sizeBytes": 10},
        {"filename": "Asha Das.pdf", "contentType": "application/pdf", "sizeBytes": 10}]}).json()["files"]
    assert added[0]["objectKey"] == f"{created['folder']}/Asha Das.pdf"
    assert added[1]["objectKey"] == f"{created['folder']}/Asha Das (2).pdf"
    # Not submitted: nothing to process; a file not yet in storage cannot be completed.
    assert s.client.post(f"{s.base}/{created['bulkId']}/files/{added[0]['fileId']}/complete").status_code == 409
    assert s.client.post(f"{s.base}/{created['bulkId']}/submit").status_code == 409
    listed = s.client.get(s.base).json()
    assert listed["inProgress"] == 0 and listed["items"][0]["status"] == "OPEN"
    # Another outlet is refused.
    assert s.client.post(s.base, json={"outletId": str(uuid4())}).status_code == 404


def test_submit_queues_the_job_and_files_are_placed(s):
    bulk_id = _drop(s, {"Asha Das KYC.pdf": b"%PDF asha kyc", "Asha Das invoice.pdf": b"%PDF asha inv",
                        "IMG_0042.pdf": b"%PDF other"})
    with s.journey.engine.begin() as c:
        assert c.execute(text("SELECT count(*) FROM auditcore.p2_worker_jobs WHERE job_kind='BULK_UPLOAD' AND tag=:t"),
                         {"t": f"{s.journey.tenant_id}:{bulk_id}"}).scalar_one() == 1
    assert s.client.get(s.base).json()["inProgress"] == 1
    result = _run_upload(s, bulk_id)
    assert result["exactDuplicates"] == 0 and result["reading"] == 3
    files = {f["original_filename"]: f for f in _files(s, bulk_id)}
    assert {f["outcome"] for f in files.values()} == {"READING"}
    # The two files of one customer are read on one journey; the generic name on its own.
    assert files["Asha Das KYC.pdf"]["journey_id"] == files["Asha Das invoice.pdf"]["journey_id"]
    assert files["IMG_0042.pdf"]["journey_id"] != files["Asha Das KYC.pdf"]["journey_id"]
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        batches = c.execute(
            text("SELECT original_filename, sha256 FROM auditcore.p2_upload_batches WHERE tenant_id=:t "
                 "AND client_upload_id LIKE 'bulk-%' ORDER BY original_filename"), {"t": s.journey.tenant_id},
        ).all()
    by_name = dict(batches)  # independent of the database's sort order (collation)
    assert sorted(by_name) == sorted(["Asha Das KYC.pdf", "Asha Das invoice.pdf", "IMG_0042.pdf"])
    assert by_name["Asha Das KYC.pdf"] == hashlib.sha256(b"%PDF asha kyc").hexdigest()
    # Run again: nothing done twice.
    assert _run_upload(s, bulk_id)["files"] == 0


def test_an_exact_copy_of_an_uploaded_file_is_not_read_again(s):
    payload = b"%PDF already uploaded"
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        c.execute(text("UPDATE auditcore.p2_upload_batches SET sha256=:s WHERE tenant_id=:t AND journey_id=:j"),
                  {"s": hashlib.sha256(payload).hexdigest(), "t": s.journey.tenant_id, "j": s.journey.journey_id})
    add_page(s.journey)
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        c.execute(text("UPDATE auditcore.p2_upload_batches SET sha256=:s WHERE tenant_id=:t AND journey_id=:j"),
                  {"s": hashlib.sha256(payload).hexdigest(), "t": s.journey.tenant_id, "j": s.journey.journey_id})
    bulk_id = _drop(s, {"again.pdf": payload, "again copy.pdf": payload})
    result = _run_upload(s, bulk_id)
    assert result["exactDuplicates"] == 2 and result["reading"] == 0
    files = _files(s, bulk_id)
    assert {f["outcome"] for f in files} == {"EXACT_DUPLICATE"}
    assert {f["placed_journey_id"] for f in files} == {s.journey.journey_id}
    listed = s.client.get(s.base).json()["items"][0]
    assert listed["status"] == "DONE" and listed["summary"] == {"EXACT_DUPLICATE": 2}


def _identity(journey: P2Journey, *, pan: str = PAN, model: str = "THAR", otf: str | None = None) -> None:
    doc = uuid4()
    add_evidence(journey, di_document_id=doc, document_type_key="pan_card")
    add_extracted_field(journey, di_document_id=doc, field_key="pan_number", value=pan, document_type="pan_card")
    add_extracted_field(journey, di_document_id=doc, field_key="customer_phone", value="9876543210")
    if otf:
        form = uuid4()
        add_evidence(journey, di_document_id=form, document_type_key="booking_form")
        add_extracted_field(journey, di_document_id=form, field_key="booking_reference_number", value=otf,
                            document_type="booking_form")
    with journey.engine.begin() as c:
        set_tenant_context(c, journey.tenant_id)
        c.execute(text("INSERT INTO auditcore.journey_products (tenant_id, journey_id, model_name_snapshot) "
                       "VALUES (:t, :j, :m)"), {"t": journey.tenant_id, "j": journey.journey_id, "m": model})


def _read(s, journey_id: UUID, *, shas: list[str], kinds: list[str] | None = None) -> P2Journey:
    """The journey read for the drop: its upload split into pages with these fingerprints, all
    read (as ``kinds``, page for page; a Tally invoice by default)."""
    j = P2Journey(**{**s.journey.__dict__, "journey_id": journey_id})
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        c.execute(text("UPDATE auditcore.p2_upload_batches SET batch_status='COMPLETED', identity_status='BELONGS' "
                       "WHERE tenant_id=:t AND journey_id=:j"), {"t": s.journey.tenant_id, "j": journey_id})
        c.execute(text("UPDATE auditcore.p2_document_queue SET queue_status='READY' WHERE tenant_id=:t AND journey_id=:j"),
                  {"t": s.journey.tenant_id, "j": journey_id})
    for i, sha in enumerate(shas):
        batch, queue, doc = add_page(j, status="READY")
        with s.journey.engine.begin() as c:
            set_tenant_context(c, s.journey.tenant_id)
            c.execute(text("UPDATE auditcore.p2_document_queue SET page_sha256=:s, unit_kind='PAGE' "
                           "WHERE tenant_id=:t AND queue_id=:q"), {"s": sha, "t": s.journey.tenant_id, "q": queue})
            c.execute(text("UPDATE auditcore.p2_upload_batches SET identity_status='BELONGS', batch_status='COMPLETED' "
                           "WHERE tenant_id=:t AND batch_id=:b"), {"t": s.journey.tenant_id, "b": batch})
        add_evidence(j, di_document_id=doc, document_type_key=(kinds or [])[i] if i < len(kinds or []) else
                     "tax_invoice_tally")
    return j


def _settle(s, bulk_id: str) -> dict:
    return bulk_upload.run_bulk_settle(s.journey.engine, f"{s.journey.tenant_id}:{bulk_id}")


def _exists(s, journey_id) -> bool:
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        return c.execute(text("SELECT EXISTS (SELECT 1 FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j)"),
                         {"t": s.journey.tenant_id, "j": journey_id}).scalar_one()


def test_a_delivery_file_joins_the_customers_booking_and_its_new_pages_are_carried(s):
    booking = s.journey                      # the customer's booking, its KYC already read
    _identity(booking, otf="B-13324474")
    shared = uuid4().hex
    _read(s, booking.journey_id, shas=[shared], kinds=["pan_card"])
    bulk_id = _drop(s, {"Asha Das delivery.pdf": b"%PDF delivery file"})
    _run_upload(s, bulk_id)
    [file] = _files(s, bulk_id)
    read_on = _read(s, file["journey_id"], shas=[shared, uuid4().hex],  # the KYC again, and the invoice
                    kinds=["pan_card", "tax_invoice_tally"])
    _identity(read_on, otf="B-13324474")  # the same OTF: joined (2026-11-14, delete only on the same OTF)
    # Still reading: not settled yet.
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        c.execute(text("UPDATE auditcore.p2_document_queue SET queue_status='EXTRACTING' WHERE tenant_id=:t "
                       "AND journey_id=:j AND page_sha256=:s"), {"t": s.journey.tenant_id, "j": file["journey_id"],
                                                                "s": shared})
    assert _settle(s, bulk_id)["settled"] == {}
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        c.execute(text("UPDATE auditcore.p2_document_queue SET queue_status='READY' WHERE tenant_id=:t AND journey_id=:j"),
                  {"t": s.journey.tenant_id, "j": file["journey_id"]})
    result = _settle(s, bulk_id)
    assert result["settled"] == {"ADDED_TO_BOOKING": 1} and result["done"]
    [file] = _files(s, bulk_id)
    assert file["outcome"] == "ADDED_TO_BOOKING" and file["placed_journey_id"] == booking.journey_id
    assert not _exists(s, file["journey_id"]) and _exists(s, booking.journey_id)
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        carried = c.execute(text("SELECT count(*) FROM auditcore.p2_upload_batches WHERE tenant_id=:t AND journey_id=:j "
                                 "AND client_upload_id LIKE 'dup-merge-%'"),
                            {"t": s.journey.tenant_id, "j": booking.journey_id}).scalar_one()
    assert carried == 1  # only the invoice page; the KYC page was already there


def test_a_page_refused_as_blurred_and_swept_is_carried_to_the_booking_not_deleted(s):
    """11 Dec 2026, live: ADI-BM-261201-018 joined RAKESH KUMAR DASH's booking with its 10 read
    pages; the 13 pages refused as blurred (the gate pass among them) were swept at day end and
    deleted with the read journey, so the delivery date was never read."""
    from audit_core.uc03_p2_runtime import PAGE_SWEPT_EVENT, record_activity

    booking = s.journey
    _identity(booking, otf="B-13461311")
    bulk_id = _drop(s, {"Rakesh Kumar Dash,Doc.pdf": b"%PDF delivery file"})
    _run_upload(s, bulk_id)
    [file] = _files(s, bulk_id)
    read_on = _read(s, file["journey_id"], shas=[uuid4().hex], kinds=["tax_invoice_tally"])
    _identity(read_on, otf="B-13461311")
    _batch, refused, _doc = add_page(read_on, status="READY")
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        c.execute(text("UPDATE auditcore.p2_document_queue SET page_sha256=:s, unit_kind='PAGE', di_document_id=NULL, "
                       "queue_status='CANCELLED', last_error='DI_QUALITY_IMAGE_BLUR_SCORE' "
                       "WHERE tenant_id=:t AND queue_id=:q"), {"s": uuid4().hex, "t": s.journey.tenant_id, "q": refused})
        c.execute(text("UPDATE auditcore.p2_upload_batches SET identity_status='BELONGS', batch_status='COMPLETED' "
                       "WHERE tenant_id=:t AND journey_id=:j"), {"t": s.journey.tenant_id, "j": file["journey_id"]})
        record_activity(c, tenant_id=s.journey.tenant_id, journey_id=file["journey_id"], event_type=PAGE_SWEPT_EVENT,
                        subject_type="QUEUE_ITEM", subject_id=str(refused))
    assert _settle(s, bulk_id)["settled"] == {"ADDED_TO_BOOKING": 1}
    assert not _exists(s, file["journey_id"])
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        carried = c.execute(text("SELECT count(*) FROM auditcore.p2_upload_batches WHERE tenant_id=:t AND journey_id=:j "
                                 "AND client_upload_id LIKE 'dup-merge-%'"),
                            {"t": s.journey.tenant_id, "j": booking.journey_id}).scalar_one()
    assert carried == 2  # the invoice, and the refused page to be read on the booking


def test_a_file_is_not_settled_before_its_pages_are_put_together_into_documents(s):
    """3 Dec 2026: the settle ran after the last page was classified and before the pages were
    grouped -- the booking form, read once as a whole document, was not read yet -- found no
    booking number in common and left the file a booking of its own."""
    booking = s.journey
    _identity(booking, otf="047")
    bulk_id = _drop(s, {"Asha Das delivery.pdf": b"%PDF delivery file"})
    _run_upload(s, bulk_id)
    [file] = _files(s, bulk_id)
    read_on = _read(s, file["journey_id"], shas=[uuid4().hex], kinds=["tax_invoice_tally"])
    _identity(read_on)  # its PAN is read; its booking form is not yet a document

    def grouping(status: str) -> None:
        with s.journey.engine.begin() as c:
            set_tenant_context(c, s.journey.tenant_id)
            c.execute(text("UPDATE auditcore.p2_upload_batches SET grouping_status=:g WHERE tenant_id=:t "
                           "AND journey_id=:j"), {"g": status, "t": s.journey.tenant_id, "j": file["journey_id"]})

    for waiting in ("PENDING", "GROUPING"):
        grouping(waiting)
        assert _settle(s, bulk_id)["settled"] == {}
    form = uuid4()
    add_evidence(read_on, di_document_id=form, document_type_key="booking_form")
    add_extracted_field(read_on, di_document_id=form, field_key="booking_reference_number", value="047",
                        document_type="booking_form")
    grouping("GROUPED")
    assert _settle(s, bulk_id)["settled"] == {"ADDED_TO_BOOKING": 1}
    [file] = _files(s, bulk_id)
    assert file["placed_journey_id"] == booking.journey_id and _exists(s, booking.journey_id)


def test_a_file_of_the_customer_with_another_otf_is_not_joined(s):
    """Product owner 2026-11-14: one customer can have several bookings; then only the OTF
    differs. The read journey stays a booking of its own and is never deleted."""
    booking = s.journey
    _identity(booking, otf="B-13324474")
    bulk_id = _drop(s, {"Asha Das second.pdf": b"%PDF second booking"})
    _run_upload(s, bulk_id)
    [file] = _files(s, bulk_id)
    read_on = _read(s, file["journey_id"], shas=[uuid4().hex], kinds=["tax_invoice_tally"])
    _identity(read_on, otf="B-13324999")
    _settle(s, bulk_id)
    [file] = _files(s, bulk_id)
    # 2026-12-03: another booking number, clearly apart, and nothing in common: the customer's
    # other booking, a new booking -- not "kept for review" (product owner 2026-11-01).
    assert file["outcome"] == "NEW_BOOKING" and file["placed_journey_id"] == read_on.journey_id
    assert "another booking number" in file["detail"]
    assert _exists(s, file["journey_id"]) and _exists(s, booking.journey_id)


def test_a_file_whose_otf_is_one_digit_from_the_bookings_is_kept_for_review(s):
    """One digit apart and nothing filed under two numbers can be one form read twice: the
    Team Lead decides, nothing is joined and nothing deleted."""
    booking = s.journey
    _identity(booking, otf="B-13324474")
    bulk_id = _drop(s, {"Asha Das second.pdf": b"%PDF second booking"})
    _run_upload(s, bulk_id)
    [file] = _files(s, bulk_id)
    read_on = _read(s, file["journey_id"], shas=[uuid4().hex], kinds=["tax_invoice_tally"])
    _identity(read_on, otf="B-13324475")
    _settle(s, bulk_id)
    [file] = _files(s, bulk_id)
    assert file["outcome"] == "KEPT_FOR_REVIEW" and "OTF" in file["detail"]
    assert _exists(s, file["journey_id"]) and _exists(s, booking.journey_id)


def test_a_folder_named_with_b_and_the_booking_number_joins_the_booking_on_that_number(s):
    """2026-12-11, folder "RAKESH KUMAR DASH-B-13461311": the folder's number was kept as
    "13461311" and never equalled the booking's "B-13461311"; with no OTF read on the delivery
    file it was kept for review as a journey of its own (ADI-BM-261201-018)."""
    booking = s.journey
    _identity(booking, otf="B-13324474")
    bulk_id = _drop(s, {"ASHA DAS-B-13324474.pdf": b"%PDF delivery file"})
    _run_upload(s, bulk_id)
    [file] = _files(s, bulk_id)
    # A Drive drop files it under its folder's number, kept without the "B-" (parse_customer_folder).
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        c.execute(text("UPDATE auditcore.p2_bulk_files SET booking_number='13324474' WHERE tenant_id=:t AND bulk_id=:b"),
                  {"t": s.journey.tenant_id, "b": bulk_id})
    read_on = _read(s, file["journey_id"], shas=[uuid4().hex], kinds=["tax_invoice_tally"])
    _identity(read_on)                       # the same customer, no OTF read on the delivery file
    assert _settle(s, bulk_id)["settled"] == {"ADDED_TO_BOOKING": 1}
    [file] = _files(s, bulk_id)
    assert file["placed_journey_id"] == booking.journey_id and not _exists(s, read_on.journey_id)


def _dms_booking_row(s, journey, booking_number: str, basis: str) -> None:
    dump_id = uuid4()
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        c.execute(text(
            "INSERT INTO auditcore.p2_dms_dumps (tenant_id, dump_id, dump_kind, dealer_id, business_date, period_month, "
            "file_name, file_format, row_count, uploaded_by) VALUES (:t, :id, 'BOOKING', :d, CURRENT_DATE, "
            "date_trunc('month', CURRENT_DATE)::date, 'f.xlsx', 'X', 1, 'rv')"),
            {"t": s.journey.tenant_id, "id": dump_id, "d": str(s.journey.dealer_id)})
        c.execute(text(
            "INSERT INTO auditcore.p2_dms_dump_rows (tenant_id, dump_id, row_no, dump_kind, dealer_id, booking_number, "
            "customer_name, event_date, raw, journey_id, outcome, match_basis) VALUES (:t, :id, 1, 'BOOKING', :d, :b, "
            "'ASHA DAS', CURRENT_DATE, '{}'::jsonb, :j, 'MATCHED', :m)"),
            {"t": s.journey.tenant_id, "id": dump_id, "d": str(s.journey.dealer_id), "b": booking_number,
             "j": journey.journey_id, "m": basis})


def test_the_dms_booking_dump_gives_a_booking_its_number_when_its_docket_was_not_read(s):
    """2026-12-11, ADI-BO-261113-039: its docket's booking number was never read; the DMS
    booking dump matched it to B-13461311 by its enquiry number. The delivery file, which
    read B-13461311, now joins it; a dump match on a name and date alone does not count."""
    booking = s.journey
    _identity(booking)                       # no OTF read on the booking
    bulk_id = _drop(s, {"Asha Das delivery.pdf": b"%PDF delivery file"})
    _run_upload(s, bulk_id)
    [file] = _files(s, bulk_id)
    read_on = _read(s, file["journey_id"], shas=[uuid4().hex], kinds=["tax_invoice_tally"])
    _identity(read_on, otf="B-13461311")
    _dms_booking_row(s, booking, "B-13461311", "NAME_DATE")      # too weak to name the booking
    assert _settle(s, bulk_id)["settled"] == {"KEPT_FOR_REVIEW": 1}
    # Kept for review before the rule: the one-off reopening finds it now joins, and joins it.
    _dms_booking_row(s, booking, "B-13461311", "ENQUIRY_NUMBER")
    seen = bulk_upload.reopen_kept_for_review(s.journey.engine, s.journey.tenant_id)
    assert seen["examined"] == 1 and seen["join"] == 1 and seen["journeys"][0]["booking"]
    assert _files(s, bulk_id)[0]["outcome"] == "KEPT_FOR_REVIEW"      # a dry run changes nothing
    applied = bulk_upload.reopen_kept_for_review(s.journey.engine, s.journey.tenant_id, apply=True)
    assert applied["join"] == 1
    assert _settle(s, bulk_id)["settled"] == {"ADDED_TO_BOOKING": 1}
    [file] = _files(s, bulk_id)
    assert file["placed_journey_id"] == booking.journey_id and not _exists(s, read_on.journey_id)


def _same_file_alerts(s) -> list[dict]:
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        return [dict(r) for r in c.execute(
            text("SELECT *, expires_at_utc > now() AS showing FROM auditcore.p2_tenant_alerts "
                 "WHERE tenant_id=:t AND alert_kind='SAME_FILE_UPLOADED'"), {"t": s.journey.tenant_id}).mappings().all()]


def test_three_files_of_one_customer_each_under_its_own_otf_are_three_new_bookings(s):
    """3 Dec 2026, UTK-SB-261203-001, -002, -003: three Drive folders of one customer, each
    named with its own OTF, two of the numbers one digit apart. Two were recorded "kept for
    review" and every screen showed "Same file being uploaded ... the OTF differs"."""
    from audit_core.uc03_p2_same_file import sync_same_file_detection

    names = {"ASHA TRAVELS-3598.pdf": "27M003598", "ASHA TRAVELS-3631.pdf": "27M003631",
             "ASHA TRAVELS-3632.pdf": "27M003632"}
    bulk_id = _drop(s, {name: f"%PDF booking {otf}".encode() for name, otf in names.items()})
    _run_upload(s, bulk_id)
    read = {}
    for file in _files(s, bulk_id):
        read[file["original_filename"]] = _read(s, file["journey_id"], shas=[uuid4().hex], kinds=["pan_card"])
        _identity(read[file["original_filename"]], otf=names[file["original_filename"]])
    assert len({j.journey_id for j in read.values()}) == 3
    assert _settle(s, bulk_id)["settled"] == {"NEW_BOOKING": 3}
    files = {f["original_filename"]: f for f in _files(s, bulk_id)}
    assert all(f["placed_journey_id"] == read[name].journey_id for name, f in files.items())
    # Each is told of the customer's other bookings it was read after (at least the last two).
    assert sum("another booking number" in f["detail"] for f in files.values()) >= 2
    assert not any("review" in f["detail"] for f in files.values())
    # An alert raised before this rule, between the two whose numbers are one digit apart.
    one, other = read["ASHA TRAVELS-3631.pdf"], read["ASHA TRAVELS-3632.pdf"]
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        c.execute(text(
            "INSERT INTO auditcore.p2_tenant_alerts (tenant_id, alert_kind, subject_journey_id, "
            "subject_journey_reference, related_journey_id, alert_status, outcome, title, body, payload, "
            "published_at_utc, expires_at_utc) VALUES (:t, 'SAME_FILE_UPLOADED', :j, 'R', :o, 'PUBLISHED', "
            "'KEPT_NO_BOOKING_REFERENCE', 'Same file being uploaded', 'b', '{}'::jsonb, now(), "
            "now() + interval '1 day')"), {"t": s.journey.tenant_id, "j": one.journey_id, "o": other.journey_id})
    assert [a["showing"] for a in _same_file_alerts(s)] == [True]
    for journey in read.values():
        with s.journey.engine.begin() as c:
            set_tenant_context(c, s.journey.tenant_id)
            found = sync_same_file_detection(c, tenant_id=s.journey.tenant_id, journey_id=journey.journey_id,
                                             correlation_id="test")
        assert found["raised"] == 0, found
    [alert] = _same_file_alerts(s)  # none raised, and the earlier one is off the screens
    assert not alert["showing"] and "two bookings" in alert["payload"]["retiredReason"]
    assert all(_exists(s, j.journey_id) for j in read.values())


def test_a_file_joins_the_booking_it_is_of_when_the_customer_has_several(s):
    """2026-12-02, the customer of ADI-BO-261202-015: three open bookings at the outlet. The delivery file
    of the later booking was held next to the earliest one ("no OTF in common") and never
    joined its own."""
    first = s.journey
    _identity(first, otf="B-13000001")
    one = _drop(s, {"Asha Travels second booking.pdf": b"%PDF the second booking"})
    _run_upload(s, one)
    [booked] = _files(s, one)
    second = _read(s, booked["journey_id"], shas=[uuid4().hex], kinds=["pan_card"])
    _identity(second, otf="B-13000222")
    assert _settle(s, one)["settled"] == {"NEW_BOOKING": 1}  # another OTF than the first: its own booking
    two = _drop(s, {"Asha Travels delivery.pdf": b"%PDF the delivery file of the second"})
    _run_upload(s, two)
    [delivery] = _files(s, two)
    read_on = _read(s, delivery["journey_id"], shas=[uuid4().hex], kinds=["tax_invoice_tally"])
    _identity(read_on, otf="B-13000222")
    assert _settle(s, two)["settled"] == {"ADDED_TO_BOOKING": 1}
    [delivery] = _files(s, two)
    assert delivery["placed_journey_id"] == second.journey_id
    assert _exists(s, first.journey_id) and _exists(s, second.journey_id) and not _exists(s, read_on.journey_id)


def _receipt(journey: P2Journey, number: str) -> None:
    doc = uuid4()
    add_evidence(journey, di_document_id=doc, document_type_key="dealer_receipt")
    add_extracted_field(journey, di_document_id=doc, field_key="receipt_number", value=number,
                        document_type="dealer_receipt")


def test_one_of_several_vehicles_in_a_drop_is_not_joined_to_another_vehicles_booking_on_a_receipt(s):
    """2026-12-03: one advance receipt for all the customer's vehicles is in each delivery file.
    The file of docket 044 was taken to be the booking of docket 047 on that receipt."""
    receipt = "AMC-B/30640/26-27"
    booking = s.journey                       # the booking of docket 047, made earlier
    _identity(booking, model="MAXX HD", otf="047")
    _receipt(booking, receipt)
    bulk_id = _drop(s, {"ASHA TRAVELS-3932.pdf": b"%PDF vehicle of docket 044",
                        "ASHA TRAVELS-3935.pdf": b"%PDF vehicle of docket 047"})
    _run_upload(s, bulk_id)
    files = {f["original_filename"]: f for f in _files(s, bulk_id)}
    other = _read(s, files["ASHA TRAVELS-3932.pdf"]["journey_id"], shas=[uuid4().hex], kinds=["tax_invoice_tally"])
    _identity(other, model="MAXX HD", otf="044")
    _receipt(other, receipt)
    own = _read(s, files["ASHA TRAVELS-3935.pdf"]["journey_id"], shas=[uuid4().hex], kinds=["tax_invoice_tally"])
    _identity(own, model="MAXX HD", otf="047")
    _receipt(own, receipt)
    assert _settle(s, bulk_id)["settled"] == {"KEPT_FOR_REVIEW": 1, "ADDED_TO_BOOKING": 1}
    files = {f["original_filename"]: f for f in _files(s, bulk_id)}
    kept, joined = files["ASHA TRAVELS-3932.pdf"], files["ASHA TRAVELS-3935.pdf"]
    assert kept["outcome"] == "KEPT_FOR_REVIEW" and kept["placed_journey_id"] == other.journey_id
    assert "OTF" in kept["detail"] and _exists(s, other.journey_id)
    assert joined["outcome"] == "ADDED_TO_BOOKING" and joined["placed_journey_id"] == booking.journey_id
    assert _exists(s, booking.journey_id) and not _exists(s, own.journey_id)


def test_a_file_with_no_booking_of_its_customer_stays_a_new_booking(s):
    bulk_id = _drop(s, {"Bimal Sahu.pdf": b"%PDF bimal"})
    _run_upload(s, bulk_id)
    [file] = _files(s, bulk_id)
    read_on = _read(s, file["journey_id"], shas=[uuid4().hex])
    _identity(read_on, pan="BBBPE9999F")
    assert _settle(s, bulk_id)["settled"] == {"NEW_BOOKING": 1}
    [file] = _files(s, bulk_id)
    assert file["outcome"] == "NEW_BOOKING" and file["placed_journey_id"] == file["journey_id"]
    assert _exists(s, file["journey_id"])


def test_the_rule_run_asks_for_the_drop_to_be_settled_and_the_same_file_rule_leaves_it(s):
    from audit_core.uc03_p2_same_file import sync_same_file_detection

    bulk_id = _drop(s, {"Chitra.pdf": b"%PDF chitra"})
    _run_upload(s, bulk_id)
    [file] = _files(s, bulk_id)
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        assert bulk_upload.request_settle(c, tenant_id=s.journey.tenant_id, journey_id=file["journey_id"])
        assert not bulk_upload.request_settle(c, tenant_id=s.journey.tenant_id, journey_id=s.journey.journey_id)
        assert sync_same_file_detection(c, tenant_id=s.journey.tenant_id, journey_id=file["journey_id"],
                                        correlation_id="t").get("bulk") in (True, None)
        assert c.execute(text("SELECT count(*) FROM auditcore.p2_worker_jobs WHERE job_kind='BULK_SETTLE' "
                              "AND tag=:t AND status='PENDING'"), {"t": f"{s.journey.tenant_id}:{bulk_id}"}).scalar_one() == 1


def test_a_drop_cut_short_by_a_restart_runs_again_cleanly(s):
    """2026-11-14: a deploy stopped a drop half placed; the job is taken again (uc03_p2_worker).
    Running it again places what was left, reuses the journey and upload already made, and does
    not take a file's own upload for an earlier copy of it."""
    bulk_id = _drop(s, {"Asha Das KYC.pdf": b"%PDF asha", "Ravi Sen KYC.pdf": b"%PDF ravi"})
    _run_upload(s, bulk_id)
    first = {f["original_filename"]: f for f in _files(s, bulk_id)}
    # As if the worker stopped after Asha's upload was stored but before the file was marked.
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        c.execute(text("UPDATE auditcore.p2_bulk_files SET outcome='PENDING', journey_id=NULL, batch_id=NULL "
                       "WHERE tenant_id=:t AND bulk_id=:b"), {"t": s.journey.tenant_id, "b": bulk_id})
        c.execute(text("UPDATE auditcore.p2_bulk_uploads SET status='PROCESSING' WHERE tenant_id=:t AND bulk_id=:b"),
                  {"t": s.journey.tenant_id, "b": bulk_id})
    _run_upload(s, bulk_id)
    again = {f["original_filename"]: f for f in _files(s, bulk_id)}
    assert {f["outcome"] for f in again.values()} == {"READING"}
    assert all(again[n]["journey_id"] == first[n]["journey_id"] for n in again)


def _joinable_drop(s) -> tuple[str, dict]:
    """A delivery file read on its own journey, the customer's booking (same OTF) waiting."""
    booking = s.journey
    _identity(booking, otf="B-13324474")
    shared = uuid4().hex
    _read(s, booking.journey_id, shas=[shared], kinds=["pan_card"])
    bulk_id = _drop(s, {"Asha Das delivery.pdf": b"%PDF delivery file"})
    _run_upload(s, bulk_id)
    [file] = _files(s, bulk_id)
    read_on = _read(s, file["journey_id"], shas=[shared, uuid4().hex], kinds=["pan_card", "tax_invoice_tally"])
    _identity(read_on, otf="B-13324474")
    return bulk_id, file


def test_a_join_whose_read_journey_could_not_be_removed_is_finished_and_recorded_on_the_booking(s, monkeypatch):
    """17 Nov 2026 (Sabita Sahoo, Sarat Chandra Mohanty): the pages were carried to the booking,
    removing the read journey failed part way, and the files were recorded "kept for review" on
    a journey that was then gone. The pages are on the booking: the files stay READING, the next
    settle finishes the removal and records them there."""
    from audit_core import uc03_p2_journey_delete

    bulk_id, file = _joinable_drop(s)
    real = uc03_p2_journey_delete.system_delete_journey
    calls = []

    def failing(*args, **kwargs):
        calls.append(kwargs["journey_id"])
        if len(calls) == 1:
            raise uc03_p2_journey_delete.DependencyUnavailableError("Document Intelligence did not answer")
        return real(*args, **kwargs)

    monkeypatch.setattr(uc03_p2_journey_delete, "system_delete_journey", failing)
    first = _settle(s, bulk_id)
    assert first["settled"] == {} and not first["done"]
    [still] = _files(s, bulk_id)
    assert still["outcome"] == "READING"
    second = _settle(s, bulk_id)
    assert second["settled"] == {"ADDED_TO_BOOKING": 1} and second["done"]
    [file] = _files(s, bulk_id)
    assert file["outcome"] == "ADDED_TO_BOOKING" and file["placed_journey_id"] == s.journey.journey_id
    assert not _exists(s, file["journey_id"])
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        row = c.execute(text("SELECT deletion_kind, kept_journey_id FROM auditcore.p2_journey_deletions "
                             "WHERE tenant_id=:t AND journey_id=:j AND deletion_status='COMPLETED'"),
                        {"t": s.journey.tenant_id, "j": file["journey_id"]}).mappings().one()
    assert row["deletion_kind"] == "BULK_JOIN" and row["kept_journey_id"] == s.journey.journey_id


def test_a_join_finished_before_a_restart_is_recorded_on_the_booking_not_the_deleted_journey(s):
    """The worker stopped after the read journey was deleted but before its files were marked
    (or a join recorded before 20 Nov, with only the booking's reference in its reason)."""
    from audit_core import uc03_p2_journey_delete, uc03_p2_storage, uc03_p2_worker

    bulk_id, file = _joinable_drop(s)
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        ref = c.execute(text("SELECT journey_reference FROM auditcore.journeys WHERE tenant_id=:t AND journey_id=:j"),
                        {"t": s.journey.tenant_id, "j": s.journey.journey_id}).scalar_one()
    uc03_p2_journey_delete.system_delete_journey(
        s.journey.engine, tenant_id=s.journey.tenant_id, journey_id=file["journey_id"],
        reason=f"Bulk upload: read and joined to the customer's booking {ref}", correlation_id="t",
        security_client=uc03_p2_worker.get_security_oauth_client(), v2_client=uc03_p2_worker.get_di_capture_v2_client(),
        storage=uc03_p2_storage.get_p2_document_storage(),
    )
    result = _settle(s, bulk_id)
    assert result["settled"] == {"ADDED_TO_BOOKING": 1} and result["done"]
    [file] = _files(s, bulk_id)
    assert file["outcome"] == "ADDED_TO_BOOKING" and file["placed_journey_id"] == s.journey.journey_id
    assert file["placed_reference"] == ref


# --------------------------------------------------------------------------- 24 Nov 2026: retries
# radhabpd98's drop of 37 files: 14 first puts broke off, each retry was added as a "(2)" copy
# and read, and the 14 first records were failed at submit ("Not uploaded before submit").


def _open(s) -> str:
    created = s.client.post(s.base, json={"outletId": str(s.journey.outlet_id)})
    assert created.status_code == 201, created.text
    return created.json()["bulkId"]


def _add(s, bulk_id: str, files: dict[str, int]) -> list[dict]:
    added = s.client.post(f"{s.base}/{bulk_id}/files", json={"files": [
        {"filename": name, "contentType": "application/pdf", "sizeBytes": size} for name, size in files.items()]})
    assert added.status_code == 200, added.text
    return added.json()["files"]


def _put(s, bulk_id: str, item: dict, data: bytes, *, complete: bool = True) -> None:
    s.bucket.objects[item["objectKey"]] = data
    if complete:
        done = s.client.post(f"{s.base}/{bulk_id}/files/{item['fileId']}/complete")
        assert done.status_code == 200, done.text


def test_a_file_picked_again_reuses_its_own_record_not_a_numbered_copy(s):
    bulk_id = _open(s)
    [first, other] = _add(s, bulk_id, {"Abit Khan.pdf": 13, "Babul Khan.pdf": 14})
    assert first["alreadyUploaded"] is False and first["uploadUrl"]
    _put(s, bulk_id, other, b"%PDF babul 014")  # the put of Abit Khan broke off
    # The PC retries (or reloads the page and picks both files again).
    [again, babul] = _add(s, bulk_id, {"Abit Khan.pdf": 13, "Babul Khan.pdf": 14})
    assert (again["fileId"], again["filename"], again["objectKey"]) == (
        first["fileId"], "Abit Khan.pdf", first["objectKey"])
    assert again["alreadyUploaded"] is False and again["uploadUrl"]
    assert babul["fileId"] == other["fileId"] and babul["alreadyUploaded"] is True and babul["uploadUrl"] is None
    _put(s, bulk_id, again, b"%PDF abit 013")
    assert s.client.post(f"{s.base}/{bulk_id}/submit").status_code == 200
    rows = _files(s, bulk_id)
    assert sorted(r["original_filename"] for r in rows) == ["Abit Khan.pdf", "Babul Khan.pdf"]
    assert {r["upload_status"] for r in rows} == {"UPLOADED"} and {r["outcome"] for r in rows} == {"PENDING"}


def test_a_different_file_of_the_same_name_still_gets_a_numbered_name(s):
    bulk_id = _open(s)
    [a] = _add(s, bulk_id, {"Asha Das.pdf": 10})
    [b] = _add(s, bulk_id, {"Asha Das.pdf": 11})  # not the same size: not the same file
    assert b["fileId"] != a["fileId"] and b["filename"] == "Asha Das (2).pdf"


def test_a_file_in_storage_whose_uploaded_call_was_lost_is_taken_at_submit(s):
    bulk_id = _open(s)
    [a, b] = _add(s, bulk_id, {"Asha Das KYC.pdf": 10, "Ravi Sahu.pdf": 11})
    _put(s, bulk_id, a, b"%PDF asha!")
    _put(s, bulk_id, b, b"%PDF ravi!!", complete=False)  # put done, the connection then dropped
    submitted = s.client.post(f"{s.base}/{bulk_id}/submit")
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["fileCount"] == 2
    assert {r["original_filename"]: (r["upload_status"], r["outcome"]) for r in _files(s, bulk_id)} == {
        "Asha Das KYC.pdf": ("UPLOADED", "PENDING"), "Ravi Sahu.pdf": ("UPLOADED", "PENDING")}


def test_a_file_still_waiting_but_uploaded_again_is_replaced_not_failed(s):
    from audit_core.uc03_p2_notifications import upload_status

    bulk_id = _open(s)
    # Two records of one file (as the retries of 24 Nov left them): only the copy reached storage.
    [first, usman] = _add(s, bulk_id, {"Abit Khan.pdf": 13, "Usman Khan.pdf": 20})
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        copy_id = c.execute(text(
            "INSERT INTO auditcore.p2_bulk_files (tenant_id, bulk_id, original_filename, content_type, size_bytes, "
            "object_key) VALUES (:t, :b, 'Abit Khan (2).pdf', 'application/pdf', 13, :k) RETURNING file_id"),
            {"t": s.journey.tenant_id, "b": bulk_id, "k": first["objectKey"].replace(".pdf", " (2).pdf")}).scalar_one()
    s.bucket.objects[first["objectKey"].replace(".pdf", " (2).pdf")] = b"%PDF abit 013"
    assert s.client.post(f"{s.base}/{bulk_id}/files/{copy_id}/complete").status_code == 200
    # Usman Khan never reached storage, in any form.
    submitted = s.client.post(f"{s.base}/{bulk_id}/submit")
    assert submitted.status_code == 200, submitted.text
    rows = {r["original_filename"]: r for r in _files(s, bulk_id)}
    assert (rows["Abit Khan.pdf"]["outcome"], rows["Abit Khan.pdf"]["detail"]) == (
        "REPLACED", "Uploaded again as Abit Khan (2).pdf")
    assert (rows["Usman Khan.pdf"]["outcome"], rows["Usman Khan.pdf"]["detail"]) == (
        "FAILED", "Not uploaded before submit")
    assert rows["Abit Khan (2).pdf"]["outcome"] == "PENDING"
    # The PC sees the copy and the real failure, not the replaced record; and is notified of the
    # real failure only.
    listed = {f["filename"]: f["outcome"] for f in s.client.get(s.base).json()["items"][0]["files"]}
    assert listed == {"Abit Khan (2).pdf": "PENDING", "Usman Khan.pdf": "FAILED"}
    assert usman["filename"] == "Usman Khan.pdf"
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        status = upload_status(c, tenant_id=s.journey.tenant_id, actor_id=str(s.journey.actor_id))
    assert [i.name for i in status.items if i.source == "BULK"] == ["Usman Khan.pdf"]
    # The replaced record does not hold the drop open, and is not counted in its summary.
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        c.execute(text("UPDATE auditcore.p2_bulk_files SET outcome='NEW_BOOKING' WHERE tenant_id=:t AND bulk_id=:b "
                       "AND outcome='PENDING'"), {"t": s.journey.tenant_id, "b": bulk_id})
    assert bulk_upload._finish_if_settled(s.journey.engine, s.journey.tenant_id, UUID(bulk_id)) is True
    drop = s.client.get(s.base).json()["items"][0]
    assert drop["status"] == "DONE" and drop["summary"] == {"NEW_BOOKING": 1, "FAILED": 1}


def test_unnumbered_matches_the_names_numbered_gives():
    for name in ("Abit Khan.pdf", "Anjana Mishra Booking .pdf", "Usman Khan,Doc.pdf", "scan", "a.b.pdf"):
        assert bulk_upload.unnumbered(bulk_upload.numbered(name, 2)) == name
        assert bulk_upload.unnumbered(name) == name


# --------------------------------------------------------------------------- an open drop
# Product owner, 28 Nov 2026 (bodhisundar2003, Aditya Motors - Cuttack): 16 files picked on a
# weak connection, none reached storage, the page reopened, and the drop stayed "Not submitted"
# with 16 files "Waiting" and no way on. The drop on the server is what the screen works from.

def test_the_list_says_what_an_open_drop_holds_and_that_todays_upload_goes_on_with_it(s):
    created = s.client.post(s.base, json={"outletId": str(s.journey.outlet_id)}).json()
    added = s.client.post(f"{s.base}/{created['bulkId']}/files", json={"files": [
        {"filename": "Anath Palei Booking .pdf", "contentType": "application/pdf", "sizeBytes": 10},
        {"filename": "Anshuman Dash Booking .pdf", "contentType": "application/pdf", "sizeBytes": 12}]}).json()["files"]
    # Only the first file reached storage.
    s.bucket.objects[added[0]["objectKey"]] = b"0123456789"
    assert s.client.post(f"{s.base}/{created['bulkId']}/files/{added[0]['fileId']}/complete").status_code == 200
    [item] = s.client.get(s.base).json()["items"]
    assert (item["status"], item["source"], item["continues"], item["uploadedCount"]) == ("OPEN", "WEB", True, 1)
    assert {f["filename"]: f["uploaded"] for f in item["files"]} == {
        "Anath Palei Booking .pdf": True, "Anshuman Dash Booking .pdf": False}
    # The page reopened: the same drop is the one a new upload goes on with, and the file
    # still missing is given its own record and a new link, not a "(2)" copy.
    again = s.client.post(s.base, json={"outletId": str(s.journey.outlet_id)}).json()
    assert again["bulkId"] == created["bulkId"] and again["uploadedCount"] == 1
    [retry] = s.client.post(f"{s.base}/{created['bulkId']}/files", json={"files": [
        {"filename": "Anshuman Dash Booking .pdf", "contentType": "application/pdf", "sizeBytes": 12}]}).json()["files"]
    assert retry["fileId"] == added[1]["fileId"] and not retry["alreadyUploaded"] and retry["uploadUrl"]


def test_an_open_drop_of_an_earlier_day_is_not_the_one_todays_upload_goes_on_with(s):
    created = s.client.post(s.base, json={"outletId": str(s.journey.outlet_id)}).json()
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        c.execute(text("UPDATE auditcore.p2_bulk_uploads SET folder = folder || '-earlier' WHERE tenant_id=:t "
                       "AND bulk_id=:b"), {"t": s.journey.tenant_id, "b": created["bulkId"]})
    s.client.post(f"{s.base}/{created['bulkId']}/files", json={"files": [
        {"filename": "left.pdf", "contentType": "application/pdf", "sizeBytes": 10}]})
    [item] = s.client.get(s.base).json()["items"]
    assert item["status"] == "OPEN" and not item["continues"] and item["uploadedCount"] == 0
    assert s.client.post(s.base, json={"outletId": str(s.journey.outlet_id)}).json()["bulkId"] != created["bulkId"]


def test_an_open_drop_is_discarded_and_its_files_are_uploaded_again_under_their_own_names(s):
    created = s.client.post(s.base, json={"outletId": str(s.journey.outlet_id)}).json()
    [first] = s.client.post(f"{s.base}/{created['bulkId']}/files", json={"files": [
        {"filename": "Asha Das.pdf", "contentType": "application/pdf", "sizeBytes": 10}]}).json()["files"]
    discarded = s.client.post(f"{s.base}/{created['bulkId']}/discard")
    assert discarded.status_code == 200 and discarded.json()["status"] == "DISCARDED"
    assert s.client.post(f"{s.base}/{created['bulkId']}/discard").status_code == 200  # asked twice
    # Not listed, nothing more is taken into it, nothing of it is submitted.
    assert s.client.get(s.base).json()["items"] == []
    assert s.client.post(f"{s.base}/{created['bulkId']}/submit").status_code == 409
    assert s.client.post(f"{s.base}/{created['bulkId']}/files", json={"files": [
        {"filename": "more.pdf", "contentType": "application/pdf", "sizeBytes": 10}]}).status_code == 409
    # The same file again, the same day: a new drop, and its own name (no " (2)").
    fresh = s.client.post(s.base, json={"outletId": str(s.journey.outlet_id)}).json()
    assert fresh["bulkId"] != created["bulkId"]
    [second] = s.client.post(f"{s.base}/{fresh['bulkId']}/files", json={"files": [
        {"filename": "Asha Das.pdf", "contentType": "application/pdf", "sizeBytes": 10}]}).json()["files"]
    assert second["objectKey"] == first["objectKey"] == f"{fresh['folder']}/Asha Das.pdf"


def test_a_submitted_drop_is_not_discarded(s):
    bulk_id = _drop(s, {"Asha Das.pdf": b"%PDF one"})
    assert s.client.post(f"{s.base}/{bulk_id}/discard").status_code == 409
    [item] = s.client.get(s.base).json()["items"]
    assert item["status"] == "SUBMITTED" and not item["continues"]


# --------------------------------------------------------------------------- a settle ends
# 28 Nov 2026: two drops (Shivarao4u, premsworuppani) stayed "Processing" for more than a day.
# The journey each file was read on had its delivery completed before the drop was settled; its
# pages were carried to the customer's booking, the deletion of the read journey was refused
# ("a closed journey cannot be deleted") before any record of it was written, the file stayed
# READING and the settle was asked again every few seconds: 5,692 jobs in 24 hours.

def _close(s, journey_id) -> None:
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        c.execute(text(
            "INSERT INTO auditcore.journey_stage_states (tenant_id, journey_id, stage_code, business_status, "
            "business_completed_at_utc) VALUES (:t, :j, 'DELIVERY', 'DELIVERY_COMPLETED', now()) "
            "ON CONFLICT (tenant_id, journey_id, stage_code) DO UPDATE SET business_status='DELIVERY_COMPLETED', "
            "first_started_at_utc=NULL, business_completed_at_utc=now()"), {"t": s.journey.tenant_id, "j": journey_id})


def _carried_to(s, journey_id) -> int:
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        return c.execute(text("SELECT count(*) FROM auditcore.p2_upload_batches WHERE tenant_id=:t AND journey_id=:j "
                              "AND client_upload_id LIKE 'dup-merge-%'"),
                         {"t": s.journey.tenant_id, "j": journey_id}).scalar_one()


def test_a_read_journey_already_closed_is_kept_not_joined_and_the_drop_is_done(s):
    bulk_id, file = _joinable_drop(s)
    _close(s, file["journey_id"])
    result = _settle(s, bulk_id)
    assert result["settled"] == {"KEPT_FOR_REVIEW": 1} and result["done"]
    [file] = _files(s, bulk_id)
    assert file["outcome"] == "KEPT_FOR_REVIEW" and file["placed_journey_id"] == file["journey_id"]
    assert "already closed" in file["detail"]
    # Asked before anything was carried: its pages are on one booking, and it is still there.
    assert _exists(s, file["journey_id"]) and _carried_to(s, s.journey.journey_id) == 0
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        assert c.execute(text("SELECT status FROM auditcore.p2_bulk_uploads WHERE tenant_id=:t AND bulk_id=:b"),
                         {"t": s.journey.tenant_id, "b": bulk_id}).scalar_one() == "DONE"
        waiting = c.execute(text("SELECT count(*) FROM auditcore.p2_worker_jobs WHERE job_kind='BULK_SETTLE' "
                                 "AND tag=:tag AND status='PENDING'"),
                            {"tag": f"{s.journey.tenant_id}:{bulk_id}"}).scalar_one()
    assert waiting == 0  # not asked again


def test_a_deletion_refused_after_the_pages_were_carried_is_recorded_not_tried_for_ever(s, monkeypatch):
    from audit_core import uc03_p2_journey_delete
    from audit_core.errors import ConflictError

    bulk_id, file = _joinable_drop(s)

    def refused(*_args, **_kwargs):
        raise ConflictError(error_code="VAC-CONFLICT-004", title="Journey is closed",
                            detail="A closed journey cannot be deleted.")

    monkeypatch.setattr(uc03_p2_journey_delete, "system_delete_journey", refused)
    result = _settle(s, bulk_id)
    assert result["settled"] == {"KEPT_FOR_REVIEW": 1} and result["done"]
    [file] = _files(s, bulk_id)
    assert "its pages were added there" in file["detail"] and _exists(s, file["journey_id"])
    assert _carried_to(s, s.journey.journey_id) == 1


def test_a_drop_not_settled_a_day_after_it_was_submitted_is_recorded_as_it_stands(s, monkeypatch):
    from audit_core import uc03_p2_journey_delete

    bulk_id, file = _joinable_drop(s)

    def failing(*_args, **_kwargs):
        raise uc03_p2_journey_delete.DependencyUnavailableError(detail="Document Intelligence did not answer")

    monkeypatch.setattr(uc03_p2_journey_delete, "system_delete_journey", failing)
    first = _settle(s, bulk_id)
    assert first["settled"] == {} and not first["done"]  # tried again while the drop is recent
    with s.journey.engine.begin() as c:
        set_tenant_context(c, s.journey.tenant_id)
        c.execute(text("UPDATE auditcore.p2_bulk_uploads SET submitted_at_utc = now() - interval '25 hours' "
                       "WHERE tenant_id=:t AND bulk_id=:b"), {"t": s.journey.tenant_id, "b": bulk_id})
    late = _settle(s, bulk_id)
    assert late["settled"] == {"KEPT_FOR_REVIEW": 1} and late["done"]
    [file] = _files(s, bulk_id)
    assert "could not be removed" in file["detail"]
