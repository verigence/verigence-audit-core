"""No network, nothing written: does Audit Core read the right key out of the upload address
Document Intelligence signs? The address is signed here exactly as DI signs it (the same
library call with DI's own storage settings) for keys of the shapes DI uses, and
key_of_upload_address is asked for the key back. Prints yes / no and counts only.

Needs the application's code installed (pip install ./dev).
"""
from __future__ import annotations

import json
import os
from urllib.parse import urlsplit

import boto3

from audit_core.uc03_p2_storage import get_p2_document_storage, key_of_upload_address


def main() -> None:
    ac = json.loads(os.environ["AC_VARS"])
    di = json.loads(os.environ["DI_VARS"])
    for name in ("AUDIT_CORE_P2_STORAGE_ENDPOINT", "AUDIT_CORE_P2_STORAGE_BUCKET", "AUDIT_CORE_P2_STORAGE_ACCESS_KEY_ID",
                 "AUDIT_CORE_P2_STORAGE_SECRET_ACCESS_KEY", "AUDIT_CORE_P2_STORAGE_REGION"):
        if ac.get(name):
            os.environ[name] = ac[name]
    storage = get_p2_document_storage()
    signer = boto3.client("s3", endpoint_url=di["DI_STORAGE_ENDPOINT"], aws_access_key_id=di["DI_STORAGE_ACCESS_KEY_ID"],
                          aws_secret_access_key=di["DI_STORAGE_SECRET_ACCESS_KEY"],
                          region_name=di.get("DI_STORAGE_REGION") or "auto")
    keys = [
        "tenants/11111111-2222-3333-4444-555555555555/documents/66666666-7777-8888-9999-000000000000/original/packet-page-001.pdf",
        "documents/2026/12/09/booking form (signed) + receipt #2-pages-001-002.pdf",
        "a/b c/d%e/f&g=h/ଓଡ଼ିଆ-page-003.pdf",
        "x.pdf",
    ]
    right = 0
    styles = set()
    for key in keys:
        url = signer.generate_presigned_url("put_object", Params={"Bucket": di["DI_STORAGE_BUCKET"], "Key": key,
                                                                    "ContentType": "application/pdf"}, ExpiresIn=300)
        host = (urlsplit(url).hostname or "")
        styles.add("bucket in the host" if host.startswith(di["DI_STORAGE_BUCKET"].lower() + ".") else "bucket in the path")
        right += key_of_upload_address(storage, url) == key
    print(f"address style DI signs: {sorted(styles)}")
    print(f"keys read back exactly: {right} of {len(keys)}")
    other = signer.generate_presigned_url("put_object", Params={"Bucket": di["DI_STORAGE_BUCKET"] + "-other", "Key": keys[0],
                                                                  "ContentType": "application/pdf"}, ExpiresIn=300)
    print("an address in another bucket is left to the upload:", key_of_upload_address(storage, other) is None)


if __name__ == "__main__":
    main()
