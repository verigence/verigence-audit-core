"""Read-only: can Document Intelligence's storage key read Audit Core's bucket (and the other way
round)? Decides how "DI takes the page from our storage" can be done (9 Dec 2026). Prints yes / no
answers and error codes only: no bucket names, keys, endpoints or object names.
"""
from __future__ import annotations

import json
import os

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


def client(endpoint: str, key: str, secret: str, region: str):
    return boto3.client("s3", endpoint_url=endpoint, aws_access_key_id=key, aws_secret_access_key=secret,
                        region_name=region or "auto", config=Config(signature_version="s3v4", retries={"max_attempts": 2}))


def can_list(s3, bucket: str) -> str:
    try:
        found = s3.list_objects_v2(Bucket=bucket, MaxKeys=1)
        return f"yes (objects seen: {found.get('KeyCount', 0)})"
    except ClientError as exc:
        return f"no ({exc.response.get('Error', {}).get('Code', 'error')})"
    except Exception as exc:  # noqa: BLE001
        return f"no ({type(exc).__name__})"


def can_read_one(s3, bucket: str, lister) -> str:
    """Whether s3 can read the first object the bucket's own key lists (a HEAD: no bytes fetched)."""
    try:
        found = lister.list_objects_v2(Bucket=bucket, MaxKeys=1).get("Contents") or []
        if not found:
            return "nothing to try"
        s3.head_object(Bucket=bucket, Key=found[0]["Key"])
        return "yes"
    except ClientError as exc:
        return f"no ({exc.response.get('Error', {}).get('Code', 'error')})"
    except Exception as exc:  # noqa: BLE001
        return f"no ({type(exc).__name__})"


def main() -> None:
    ac = json.loads(os.environ["AC_VARS"])
    di = json.loads(os.environ["DI_VARS"])
    a = {"endpoint": ac.get("AUDIT_CORE_P2_STORAGE_ENDPOINT", ""), "bucket": ac.get("AUDIT_CORE_P2_STORAGE_BUCKET", ""),
         "key": ac.get("AUDIT_CORE_P2_STORAGE_ACCESS_KEY_ID", ""), "secret": ac.get("AUDIT_CORE_P2_STORAGE_SECRET_ACCESS_KEY", ""),
         "region": ac.get("AUDIT_CORE_P2_STORAGE_REGION", "")}
    d = {"endpoint": di.get("DI_STORAGE_ENDPOINT", ""), "bucket": di.get("DI_STORAGE_BUCKET", ""),
         "key": di.get("DI_STORAGE_ACCESS_KEY_ID", ""), "secret": di.get("DI_STORAGE_SECRET_ACCESS_KEY", ""),
         "region": di.get("DI_STORAGE_REGION", "")}
    print("DI storage provider:", di.get("DI_STORAGE_PROVIDER", "-"))
    print("same endpoint (same storage account):", a["endpoint"].rstrip("/") == d["endpoint"].rstrip("/"))
    print("same bucket:", a["bucket"] == d["bucket"])
    print("same access key:", a["key"] == d["key"])
    ac_s3, di_s3 = client(a["endpoint"], a["key"], a["secret"], a["region"]), client(d["endpoint"], d["key"], d["secret"], d["region"])
    ac_on_di_endpoint = client(d["endpoint"], a["key"], a["secret"], d["region"])
    di_on_ac_endpoint = client(a["endpoint"], d["key"], d["secret"], a["region"])
    print("Audit Core's key lists Audit Core's bucket:", can_list(ac_s3, a["bucket"]))
    print("DI's key lists DI's bucket:", can_list(di_s3, d["bucket"]))
    print("DI's key lists Audit Core's bucket:", can_list(di_on_ac_endpoint, a["bucket"]))
    print("DI's key reads an object of Audit Core's bucket:", can_read_one(di_on_ac_endpoint, a["bucket"], ac_s3))
    print("Audit Core's key lists DI's bucket:", can_list(ac_on_di_endpoint, d["bucket"]))
    print("Audit Core's key reads an object of DI's bucket:", can_read_one(ac_on_di_endpoint, d["bucket"], di_s3))


if __name__ == "__main__":
    main()
