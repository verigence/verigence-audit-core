"""Read-only: how much the Verigence storage bucket holds and how fast it grows, to see what
part of a Cloudflare bill it can explain (14 Dec 2026). Lists object names and sizes only (no
object is fetched) and prints totals: no bucket name, key, endpoint, Project id or object name.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$|^[0-9a-f]{24,64}$|^\d{6,}$", re.I)
GB = 1024 ** 3


GENERIC = {"dealers", "hr", "attendance", "claims", "employee", "exports", "journeys", "database-backups",
           "daily-gate-passes", "oem-masters", "uploads", "pages", "originals", "documents", "archive", "tmp"}


def shape(key: str) -> str:
    """The first three folders of a key. Only generic folder words are printed; ids and every
    other name (a dealership, an outlet, a person) are replaced, so the public log names nobody."""
    parts = key.split("/")[:-1][:3]
    return "/".join(p if p.lower() in GENERIC else ("<id>" if ID.match(p) else "<name>") for p in parts) or "(top)"


def main() -> None:
    ac = json.loads(os.environ["AC_VARS"])
    endpoint = ac.get("AUDIT_CORE_P2_STORAGE_ENDPOINT", "")
    bucket = ac.get("AUDIT_CORE_P2_STORAGE_BUCKET", "")
    host = urlsplit(endpoint).hostname or ""
    print("storage is Cloudflare R2:", host.endswith(".r2.cloudflarestorage.com"))
    s3 = boto3.client("s3", endpoint_url=endpoint, aws_access_key_id=ac.get("AUDIT_CORE_P2_STORAGE_ACCESS_KEY_ID", ""),
                      aws_secret_access_key=ac.get("AUDIT_CORE_P2_STORAGE_SECRET_ACCESS_KEY", ""),
                      region_name=ac.get("AUDIT_CORE_P2_STORAGE_REGION", "") or "auto",
                      config=Config(signature_version="s3v4", retries={"max_attempts": 3}))
    try:
        names = [b["Name"] for b in s3.list_buckets().get("Buckets", [])]
        print("buckets this key can see in the account:", len(names), "| ours among them:", bucket in names)
    except ClientError as exc:
        print("buckets in the account: this key may not list them (", exc.response.get("Error", {}).get("Code"), ")")

    now = datetime.now(UTC)
    total_n = total_b = 0
    by_shape_n, by_shape_b = Counter(), Counter()
    by_month_n, by_month_b = Counter(), Counter()
    by_day_n, by_day_b = Counter(), Counter()
    classes = Counter()
    sizes = Counter()
    list_calls = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        list_calls += 1
        for obj in page.get("Contents", []):
            size, when = int(obj["Size"]), obj["LastModified"]
            total_n += 1
            total_b += size
            s = shape(obj["Key"])
            by_shape_n[s] += 1
            by_shape_b[s] += size
            by_month_n[when.strftime("%Y-%m")] += 1
            by_month_b[when.strftime("%Y-%m")] += size
            if when >= now - timedelta(days=21):
                by_day_n[when.strftime("%m-%d")] += 1
                by_day_b[when.strftime("%m-%d")] += size
            classes[obj.get("StorageClass", "STANDARD")] += 1
            sizes["under 100 KB" if size < 100_000 else "100 KB - 1 MB" if size < 1_000_000 else "1 - 10 MB" if size < 10_000_000 else "over 10 MB"] += 1
    print(f"\nobjects: {total_n:,} | held: {total_b / GB:.2f} GB | list calls this check made: {list_calls:,}")
    print("storage classes:", dict(classes))
    print("sizes:", dict(sizes))
    print("\nby folder shape (objects | GB), largest first")
    for s, b in by_shape_b.most_common(25):
        print(f"  {s:<60} {by_shape_n[s]:>9,} | {b / GB:8.2f}")
    print("\nby month last written (objects | GB)")
    for m in sorted(by_month_n):
        print(f"  {m}  {by_month_n[m]:>9,} | {by_month_b[m] / GB:8.2f}")
    print("\nby day, last 21 days (objects written | GB)")
    for d in sorted(by_day_n):
        print(f"  {d}  {by_day_n[d]:>8,} | {by_day_b[d] / GB:7.2f}")
    try:
        parts = 0
        for page in s3.get_paginator("list_multipart_uploads").paginate(Bucket=bucket):
            parts += len(page.get("Uploads", []))
        print("\nunfinished multi-part uploads left in the bucket:", parts)
    except ClientError as exc:
        print("\nunfinished multi-part uploads: not readable (", exc.response.get("Error", {}).get("Code"), ")")


if __name__ == "__main__":
    main()
