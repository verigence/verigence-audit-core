"""A file already in storage gets its second key inside storage (hosting cost, 6 Dec 2026)."""
from __future__ import annotations

import hashlib

import pytest

from audit_core import uc03_p2_storage as storage_module
from audit_core.uc03_p2_storage import (
    P2DocumentStorage,
    P2DocumentStorageError,
    P2DocumentStorageSettings,
    copy_stored,
    key_of_upload_address,
    send_stored_to_upload_address,
    stored_kind,
)

PAYLOAD = b"%PDF-1.4 the same bytes"
MD5 = hashlib.md5(PAYLOAD, usedforsecurity=False).hexdigest()


class _Copying:
    """Storage that can copy: what it was asked to copy and to upload is recorded."""

    def __init__(self, etag: str = MD5, fails: bool = False) -> None:
        self.objects: dict[str, bytes] = {"from": PAYLOAD}
        self.copied: list[tuple[str, str, str]] = []
        self.uploaded: list[str] = []
        self._etag = etag
        self._fails = fails

    def copy_object(self, source_key: str, object_key: str, *, content_type: str) -> str:
        if self._fails:
            raise P2DocumentStorageError("Failed to copy")
        self.copied.append((source_key, object_key, content_type))
        self.objects[object_key] = self.objects[source_key]
        return self._etag

    def put_object(self, key: str, payload: bytes, *, content_type: str) -> None:
        self.uploaded.append(key)
        self.objects[key] = payload


@pytest.fixture(autouse=True)
def _warn_every_time(monkeypatch):
    monkeypatch.setattr(storage_module, "_copy_warned_at", -1e9)


def _copy(storage, source: str = "from") -> bool:
    return copy_stored(storage, source, "to", content_type="application/pdf", payload=PAYLOAD)


def test_the_file_is_copied_inside_storage_and_not_uploaded_again():
    storage = _Copying()
    assert _copy(storage) is True
    assert storage.copied == [("from", "to", "application/pdf")]
    assert storage.uploaded == []
    assert storage.objects["to"] == PAYLOAD


def test_a_multi_part_etag_is_not_an_md5_and_the_copy_stands():
    storage = _Copying(etag="0f343b0931126a20f133d67c2b018a3b-3")
    assert _copy(storage) is True
    assert storage.uploaded == []


def test_storage_that_reports_no_etag_is_taken_at_its_word():
    storage = _Copying(etag="")
    assert _copy(storage) is True
    assert storage.uploaded == []


def test_a_copy_that_is_not_the_file_that_was_read_is_replaced_by_an_upload():
    storage = _Copying(etag="0" * 32)
    assert _copy(storage) is False
    assert storage.uploaded == ["to"]
    assert storage.objects["to"] == PAYLOAD


def test_a_copy_that_fails_is_uploaded_as_before():
    storage = _Copying(fails=True)
    assert _copy(storage) is False
    assert storage.uploaded == ["to"]
    assert storage.objects["to"] == PAYLOAD


def test_storage_that_cannot_copy_is_uploaded_to_as_before():
    class Plain:
        def __init__(self) -> None:
            self.objects: dict[str, bytes] = {}

        def put_object(self, key: str, payload: bytes, *, content_type: str) -> None:
            self.objects[key] = payload

    storage = Plain()
    assert _copy(storage) is False
    assert storage.objects == {"to": PAYLOAD}


def test_a_file_is_never_copied_onto_itself():
    storage = _Copying()
    assert copy_stored(storage, "to", "to", content_type="application/pdf", payload=PAYLOAD) is False
    assert storage.copied == []
    assert storage.uploaded == ["to"]


def test_a_failed_copy_is_said_once_in_five_minutes_not_per_file(monkeypatch):
    said: list[str] = []
    monkeypatch.setattr(storage_module.logger, "warning", lambda event, **_: said.append(event))
    storage = _Copying(fails=True)
    for _ in range(4):
        _copy(storage)
    assert said == ["p2_storage_copy_fell_back_to_upload"]
    assert storage.uploaded == ["to"] * 4


class _Client:
    def __init__(self, fails: bool = False) -> None:
        self.calls: list[dict] = []
        self._fails = fails

    def copy_object(self, **kwargs):
        from botocore.exceptions import ClientError

        self.calls.append(kwargs)
        if self._fails:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "CopyObject")
        return {"CopyObjectResult": {"ETag": f'"{MD5}"'}}


def _real(client: _Client, monkeypatch) -> P2DocumentStorage:
    storage = P2DocumentStorage(P2DocumentStorageSettings("https://r2.invalid", "k", "s", "bucket"))
    monkeypatch.setattr(P2DocumentStorage, "_client", lambda self: client)
    return storage


def test_the_adapter_asks_storage_to_copy_within_the_bucket(monkeypatch):
    client = _Client()
    etag = _real(client, monkeypatch).copy_object("a/from.pdf", "b/to.pdf", content_type="application/pdf")
    assert etag == MD5
    assert client.calls == [{
        "Bucket": "bucket", "Key": "b/to.pdf", "CopySource": {"Bucket": "bucket", "Key": "a/from.pdf"},
        "ContentType": "application/pdf", "MetadataDirective": "REPLACE",
    }]


def test_the_adapter_reports_a_refused_copy_as_a_storage_error(monkeypatch):
    with pytest.raises(P2DocumentStorageError):
        _real(_Client(fails=True), monkeypatch).copy_object("a", "b", content_type="application/pdf")


def test_a_copy_storage_refuses_ends_as_an_upload_through_the_adapter(monkeypatch):
    client = _Client(fails=True)
    storage = _real(client, monkeypatch)
    uploaded: list[str] = []
    monkeypatch.setattr(P2DocumentStorage, "put_object",
                        lambda self, key, data, *, content_type: uploaded.append(key))
    assert copy_stored(storage, "a", "b", content_type="application/pdf", payload=PAYLOAD) is False
    assert uploaded == ["b"]


def test_an_upload_is_logged_by_what_it_is_and_its_size_never_by_its_key(monkeypatch):
    class Client:
        def put_object(self, **kwargs):
            return {}

    said: list[dict] = []
    monkeypatch.setattr(storage_module.logger, "info", lambda event, **fields: said.append({"event": event, **fields}))
    storage = _real(Client(), monkeypatch)
    storage.put_object("p2-documents/t/j/b/pages/0001-abc.pdf", b"12345", content_type="application/pdf")
    assert said == [{"event": "p2_storage_put", "kind": "page", "file_bytes": 5}]


def test_what_a_stored_file_is_is_read_from_its_key():
    assert stored_kind("p2-documents/t/outlet/day/j/b/original/a__b__c.pdf") == "original"
    assert stored_kind("p2-documents/t/j/b/pages/0001-abc.pdf") == "page"
    assert stored_kind("p2-documents/t/j/b/groups/pan-abc.pdf") == "group"
    assert stored_kind("p2-bulk/t/x/file.pdf") == "p2-bulk"


def test_a_project_id_at_the_front_of_a_key_is_never_the_label():
    tenant = "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572"
    assert stored_kind(f"{tenant}/p2-vehicle-photos/1b4e28ba-2fa1-11d2-883f-0016d3cca427/abc.jpg") == "p2-vehicle-photos"
    assert stored_kind(f"{tenant}/oem-masters/MAHINDRA/2026-12/file.xlsx") == "oem-masters"
    assert stored_kind(f"{tenant}/file.bin") == "other"
    assert stored_kind("file.bin") == "other"


# ---- a file a signed upload address asks for (Document Intelligence's, 9 Dec 2026) ----

class _Ours(_Copying):
    """Storage that also says where it is, as P2DocumentStorage does."""

    endpoint_url = "https://account.storage.test"
    bucket = "verigence"


@pytest.mark.parametrize(("address", "key"), [
    # the bucket in the path, and in the host
    ("https://account.storage.test/verigence/di/t1/doc-1.pdf?X-Amz-Signature=abc", "di/t1/doc-1.pdf"),
    ("https://verigence.account.storage.test/di/t1/doc-1.pdf?X-Amz-Signature=abc", "di/t1/doc-1.pdf"),
    ("https://ACCOUNT.storage.test/verigence/di/a%20b/doc%2B1.pdf?X-Amz-Signature=abc", "di/a b/doc+1.pdf"),
    # anywhere else: another bucket, another storage, another port or scheme, no key at all
    ("https://account.storage.test/another/di/t1/doc-1.pdf", None),
    ("https://another.account.storage.test/di/t1/doc-1.pdf", None),
    ("https://elsewhere.test/verigence/di/t1/doc-1.pdf", None),
    ("https://account.storage.test:8443/verigence/di/t1/doc-1.pdf", None),
    ("http://account.storage.test/verigence/di/t1/doc-1.pdf", None),
    ("https://account.storage.test/verigence/", None),
    ("https://account.storage.test/verigence", None),
    ("https://verigence.account.storage.test/", None),
    ("", None),
    ("not an address", None),
])
def test_the_key_of_an_upload_address_is_read_only_when_it_is_in_our_own_bucket(address, key):
    assert key_of_upload_address(_Ours(), address) == key


def test_storage_that_does_not_say_where_it_is_reads_no_key():
    assert key_of_upload_address(_Copying(), "https://account.storage.test/verigence/di/doc.pdf") is None


_ADDRESS = "https://account.storage.test/verigence/di/t1/doc-1.pdf?X-Amz-Signature=abc"


def test_a_page_wanted_at_an_address_in_our_bucket_is_copied_there_inside_storage():
    storage = _Ours()
    assert send_stored_to_upload_address(
        storage, "from", _ADDRESS, {"Content-Type": "application/pdf"}, payload=PAYLOAD) is True
    assert storage.copied == [("from", "di/t1/doc-1.pdf", "application/pdf")]
    assert storage.uploaded == []
    assert storage.objects["di/t1/doc-1.pdf"] == PAYLOAD


@pytest.mark.parametrize(("address", "headers"), [
    ("https://elsewhere.test/verigence/di/t1/doc-1.pdf", {"Content-Type": "application/pdf"}),  # not our bucket
    (_ADDRESS, {}),                                                                            # no content type signed
    (_ADDRESS, {"Content-Type": ""}),
    (_ADDRESS, {"Content-Type": "application/pdf", "x-amz-meta-owner": "di"}),                  # more is signed
    (_ADDRESS, {"x-amz-checksum-sha256": "abc"}),
])
def test_anything_else_is_left_to_the_upload(address, headers):
    storage = _Ours()
    assert send_stored_to_upload_address(storage, "from", address, headers, payload=PAYLOAD) is False
    assert storage.copied == [] and storage.uploaded == []  # nothing is written here: the caller uploads


def test_a_copy_that_fails_or_is_not_the_page_is_left_to_the_upload():
    for storage in (_Ours(fails=True), _Ours(etag="0" * 32)):
        assert send_stored_to_upload_address(
            storage, "from", _ADDRESS, {"content-type": "application/pdf"}, payload=PAYLOAD) is False
        assert storage.uploaded == []
