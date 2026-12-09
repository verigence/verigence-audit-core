"""S3-compatible storage adapter for UC03 Phase 2 document intake.

Uses the same storage technology already present in Audit Core for vehicle
photos. Phase 2 may use dedicated AUDIT_CORE_P2_STORAGE_* settings; when
those are absent it reuses the existing photo-storage endpoint/credentials/
bucket under an isolated p2-documents/ object prefix. No DI storage changes
are required.
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import unquote, urlsplit

import structlog

logger = structlog.get_logger(__name__)


class P2DocumentStorageError(RuntimeError):
    pass


@dataclass(frozen=True)
class P2DocumentStorageSettings:
    endpoint_url: str
    access_key_id: str
    secret_access_key: str
    bucket: str
    region: str = "auto"


class P2DocumentStorage:
    def __init__(self, settings: P2DocumentStorageSettings) -> None:
        self._settings = settings

    def _client(self):
        import boto3
        from botocore.config import Config

        # Explicit time limits (2026-11-14: "why no timeout are defined for uploads in bulk and
        # drive"): a call that cannot connect in 10 s, or gets no bytes for 120 s, fails and is
        # retried up to 3 times, instead of leaning on the library's defaults.
        return boto3.client(
            "s3",
            endpoint_url=self._settings.endpoint_url,
            aws_access_key_id=self._settings.access_key_id,
            aws_secret_access_key=self._settings.secret_access_key,
            region_name=self._settings.region,
            config=Config(connect_timeout=10, read_timeout=120, retries={"max_attempts": 3, "mode": "standard"}),
        )

    @property
    def bucket(self) -> str:
        return self._settings.bucket

    @property
    def endpoint_url(self) -> str:
        return self._settings.endpoint_url

    def probe_bucket(self, *, timeout_seconds: float = 5.0) -> None:
        """HEAD the bucket once with short timeouts and no retries (System Health's live
        probe, 2026-10-31). Raises P2DocumentStorageError when it does not answer."""
        import boto3
        from botocore.config import Config
        from botocore.exceptions import BotoCoreError, ClientError

        client = boto3.client(
            "s3",
            endpoint_url=self._settings.endpoint_url,
            aws_access_key_id=self._settings.access_key_id,
            aws_secret_access_key=self._settings.secret_access_key,
            region_name=self._settings.region,
            config=Config(connect_timeout=min(timeout_seconds, 3.0), read_timeout=timeout_seconds,
                          retries={"max_attempts": 1, "mode": "standard"}),
        )
        try:
            client.head_bucket(Bucket=self._settings.bucket)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code") or exc.response.get("ResponseMetadata", {}).get(
                "HTTPStatusCode")
            raise P2DocumentStorageError(f"R2 answered {code}") from exc
        except BotoCoreError as exc:
            raise P2DocumentStorageError(f"R2 did not answer ({type(exc).__name__})") from exc

    def presign_put(self, object_key: str, *, content_type: str, expires_seconds: int = 900) -> str:
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            return str(
                self._client().generate_presigned_url(
                    "put_object",
                    Params={
                        "Bucket": self._settings.bucket,
                        "Key": object_key,
                        "ContentType": content_type,
                    },
                    ExpiresIn=expires_seconds,
                )
            )
        except (BotoCoreError, ClientError) as exc:
            raise P2DocumentStorageError(f"Failed to sign upload for {object_key}") from exc

    def put_object(self, object_key: str, data: bytes, *, content_type: str) -> None:
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            self._client().put_object(
                Bucket=self._settings.bucket,
                Key=object_key,
                Body=data,
                ContentType=content_type,
            )
        except (BotoCoreError, ClientError) as exc:
            raise P2DocumentStorageError(f"Failed to store {object_key}") from exc
        # Hosting cost, 6 Dec 2026: every upload is paid outbound traffic, and half of the worker's
        # could not be attributed. One line an upload, by what was uploaded; never the key itself.
        logger.info("p2_storage_put", kind=stored_kind(object_key), file_bytes=len(data))

    def copy_object(self, source_key: str, object_key: str, *, content_type: str) -> str:
        """The stored file under a second key, copied inside storage: its bytes do not travel
        through this service. Returns the copy's ETag as storage reports it ("" when it does not)."""
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            response = self._client().copy_object(
                Bucket=self._settings.bucket,
                Key=object_key,
                CopySource={"Bucket": self._settings.bucket, "Key": source_key},
                ContentType=content_type,
                MetadataDirective="REPLACE",
            )
        except (BotoCoreError, ClientError) as exc:
            raise P2DocumentStorageError(f"Failed to copy {source_key} to {object_key}") from exc
        return str((response.get("CopyObjectResult") or {}).get("ETag") or "").strip('"')

    def get_object(self, object_key: str) -> bytes:
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            response = self._client().get_object(Bucket=self._settings.bucket, Key=object_key)
            return bytes(response["Body"].read())
        except (BotoCoreError, ClientError, KeyError) as exc:
            raise P2DocumentStorageError(f"Failed to read {object_key}") from exc

    def head_object(self, object_key: str) -> dict[str, object]:
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            response = self._client().head_object(Bucket=self._settings.bucket, Key=object_key)
            return {
                "contentLength": int(response.get("ContentLength") or 0),
                "contentType": str(response.get("ContentType") or ""),
                "etag": str(response.get("ETag") or "").strip('"'),
            }
        except (BotoCoreError, ClientError) as exc:
            raise P2DocumentStorageError(f"Failed to inspect {object_key}") from exc

    def delete_objects(self, object_keys: list[str]) -> int:
        """Delete the given keys (a key already gone is not an error). Returns
        how many keys were sent for deletion."""
        from botocore.exceptions import BotoCoreError, ClientError

        keys = sorted({key for key in object_keys if key})
        try:
            client = self._client()
            for offset in range(0, len(keys), 1000):
                batch = keys[offset : offset + 1000]
                response = client.delete_objects(
                    Bucket=self._settings.bucket,
                    Delete={"Objects": [{"Key": key} for key in batch], "Quiet": True},
                )
                errors = response.get("Errors") or []
                if errors:
                    raise P2DocumentStorageError(
                        f"Failed to delete {len(errors)} of {len(batch)} stored files"
                    )
        except (BotoCoreError, ClientError) as exc:
            raise P2DocumentStorageError("Failed to delete stored files") from exc
        return len(keys)

    def list_keys(self, prefix: str) -> list[str]:
        """Every key under ``prefix`` (which must end with "/")."""
        from botocore.exceptions import BotoCoreError, ClientError

        if not prefix.endswith("/"):
            raise ValueError("A storage prefix must end with '/'")
        keys: list[str] = []
        try:
            paginator = self._client().get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self._settings.bucket, Prefix=prefix):
                keys.extend(str(item["Key"]) for item in page.get("Contents") or [])
        except (BotoCoreError, ClientError) as exc:
            raise P2DocumentStorageError(f"Failed to list {prefix}") from exc
        return keys

    def presign_get(self, object_key: str, *, expires_seconds: int = 1800) -> str:
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            return str(
                self._client().generate_presigned_url(
                    "get_object",
                    Params={"Bucket": self._settings.bucket, "Key": object_key},
                    ExpiresIn=expires_seconds,
                )
            )
        except (BotoCoreError, ClientError) as exc:
            raise P2DocumentStorageError(f"Failed to sign read for {object_key}") from exc


_ID_LIKE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{24,}|\d+")


def stored_kind(object_key: str) -> str:
    """What a stored file is, read from where its key puts it: an uploaded original, a split
    page, a merged document, or the name of the top folder for anything else."""
    for marker, kind in (("/original/", "original"), ("/pages/", "page"), ("/groups/", "group")):
        if marker in object_key:
            return kind
    # Some keys start with the Project's id (vehicle photos, price masters): the folder after
    # it says what the file is. An id is never used as the label.
    for folder in object_key.split("/")[:-1]:
        if folder and not _ID_LIKE.fullmatch(folder):
            return folder[:40]
    return "other"


_copy_warned_at = 0.0


def _copied_inside(storage: Any, source_key: str, object_key: str, *, content_type: str, payload: bytes) -> bool:
    """Whether ``source_key`` (holding ``payload``) was copied to ``object_key`` inside storage,
    and the copy can be trusted. A single-part file's ETag is its MD5, so a copy whose ETag is
    not the MD5 of ``payload`` is not trusted. Never raises; says why at most every five minutes."""
    global _copy_warned_at
    copy = getattr(storage, "copy_object", None)
    if copy is None or not source_key or source_key == object_key:
        return False
    try:
        etag = str(copy(source_key, object_key, content_type=content_type) or "")
    except P2DocumentStorageError as exc:
        reason = str(exc.__cause__ or exc)[:200]
    else:
        # a multi-part upload's ETag ("...-3") is not an MD5 and proves nothing either way
        if not etag or "-" in etag or etag.lower() == hashlib.md5(payload, usedforsecurity=False).hexdigest():
            logger.info("p2_storage_copied_inside", file_bytes=len(payload))  # the bytes not sent again
            return True
        reason = "the copy is not the file that was read"
    now = time.monotonic()
    if now - _copy_warned_at >= 300:  # said at most every five minutes, never per file
        _copy_warned_at = now
        logger.warning("p2_storage_copy_fell_back_to_upload", reason=reason)
    return False


def copy_stored(storage: Any, source_key: str, object_key: str, *, content_type: str, payload: bytes) -> bool:
    """``payload`` is what ``source_key`` holds, and it is wanted under ``object_key`` too.

    Hosting cost, 6 Dec 2026 (product owner: "go"): a file that is already in storage was
    downloaded and uploaded again to give it a second key (a bulk or Drive file onto its
    booking, a file moved to another booking, a page carried over from a duplicate booking).
    Every such upload is paid outbound traffic for bytes storage already holds. The copy is
    now made inside storage. It is checked (``_copied_inside``). Whenever the copy cannot be
    made or cannot be trusted, the bytes are uploaded as before, so the file is always there
    afterwards. Returns True when the copy was made inside storage.
    """
    if _copied_inside(storage, source_key, object_key, content_type=content_type, payload=payload):
        return True
    storage.put_object(object_key, payload, content_type=content_type)
    return False


def key_of_upload_address(storage: Any, upload_url: str) -> str | None:
    """The key a signed upload address writes to, when that address is in this storage's own
    bucket; None when it is anywhere else, or cannot be read with certainty.

    Both ways an S3 address names its bucket are read: in the path
    (``https://<storage>/<bucket>/<key>``) and in the host (``https://<bucket>.<storage>/<key>``).
    """
    endpoint = str(getattr(storage, "endpoint_url", "") or "")
    bucket = str(getattr(storage, "bucket", "") or "")
    if not endpoint or not bucket or not upload_url:
        return None
    try:
        ours, theirs = urlsplit(endpoint), urlsplit(upload_url)
    except ValueError:
        return None
    our_host, their_host = (ours.hostname or "").lower(), (theirs.hostname or "").lower()
    if not our_host or theirs.scheme != ours.scheme or (theirs.port or None) != (ours.port or None):
        return None
    path = unquote(theirs.path or "")
    if their_host == our_host and path.startswith(f"/{bucket}/"):
        key = path[len(bucket) + 2:]
    elif their_host == f"{bucket.lower()}.{our_host}" and path.startswith("/"):
        key = path[1:]
    else:
        return None
    return key or None


def send_stored_to_upload_address(
    storage: Any, source_key: str, upload_url: str, headers: dict[str, str], *, payload: bytes,
) -> bool:
    """``payload`` is what ``source_key`` holds, and a signed upload address asks for it.

    Hosting cost, 9 Dec 2026 (product owner: "apply 6"). Every page and every merged document
    was read from storage and uploaded again to the address Document Intelligence signs for
    it: 1.3 GB a day of paid outbound traffic (8 Dec 2026), as much as everything else the
    worker stores. Measured on live that day, DI's files are in the same bucket of the same
    storage as ours. So when the address is in our own bucket, and asks for nothing but a
    content type, the file is copied there inside storage (checked, as ``copy_stored``'s).
    Returns True when it was; False when the caller has to upload the bytes to the address as
    before -- another bucket or storage, any other signed header, or a copy that could not be
    made or trusted.
    """
    if any(name.lower() != "content-type" for name in headers):
        return False
    content_type = next((value for name, value in headers.items() if name.lower() == "content-type"), "")
    object_key = key_of_upload_address(storage, upload_url)
    if not content_type or object_key is None:
        return False
    return _copied_inside(storage, source_key, object_key, content_type=content_type, payload=payload)


@lru_cache
def get_p2_document_storage() -> P2DocumentStorage:
    endpoint_url = (
        os.environ.get("AUDIT_CORE_P2_STORAGE_ENDPOINT", "").strip()
        or os.environ.get("AUDIT_CORE_PHOTO_STORAGE_ENDPOINT", "").strip()
    )
    access_key_id = (
        os.environ.get("AUDIT_CORE_P2_STORAGE_ACCESS_KEY_ID", "").strip()
        or os.environ.get("AUDIT_CORE_PHOTO_STORAGE_ACCESS_KEY_ID", "").strip()
    )
    secret_access_key = (
        os.environ.get("AUDIT_CORE_P2_STORAGE_SECRET_ACCESS_KEY", "").strip()
        or os.environ.get("AUDIT_CORE_PHOTO_STORAGE_SECRET_ACCESS_KEY", "").strip()
    )
    bucket = (
        os.environ.get("AUDIT_CORE_P2_STORAGE_BUCKET", "").strip()
        or os.environ.get("AUDIT_CORE_PHOTO_STORAGE_BUCKET", "").strip()
    )
    region = (
        os.environ.get("AUDIT_CORE_P2_STORAGE_REGION", "").strip()
        or os.environ.get("AUDIT_CORE_PHOTO_STORAGE_REGION", "auto").strip()
        or "auto"
    )
    if not endpoint_url or not access_key_id or not secret_access_key or not bucket:
        raise RuntimeError("Phase 2 document storage is not configured")
    return P2DocumentStorage(
        P2DocumentStorageSettings(
            endpoint_url=endpoint_url,
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            bucket=bucket,
            region=region,
        )
    )
