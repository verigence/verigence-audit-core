"""Read-only: the worker's memory hour by hour, per running copy, beside the work it did (6 Dec 2026).

Product owner, hosting cost: the worker averaged 1.2 GB over a day and fell to 0.45 GB when it
was restarted. Does it grow with time or with work? Numbers only. Never writes.
"""
from __future__ import annotations

import json
import os
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg.rows import dict_row

API = "https://backboard.railway.com/graphql/v2"
ENVIRONMENT = "398c3cfb-d7c7-4aaf-b5a4-3b44d3087451"
SERVICES = {"worker": "04a90f80-31d9-466b-94d0-863be486c477", "di-worker-v2": "21f1c2ad-b57c-48b2-a829-4708e6b22cee",
            "api": "d8fb0a34-9097-40ba-b47c-ac3f82b7a3dd"}
IST = timezone(timedelta(hours=5, minutes=30))
HOURS = int(os.environ.get("HOURS", "72"))

QUERY = """
query Series($environmentId: String, $serviceId: String, $startDate: DateTime!, $measurements: [MetricMeasurement!]!,
             $sampleRateSeconds: Int, $groupBy: [MetricTag!]) {
  metrics(environmentId: $environmentId, serviceId: $serviceId, startDate: $startDate, measurements: $measurements,
          sampleRateSeconds: $sampleRateSeconds, groupBy: $groupBy) {
    measurement
    tags { deploymentId deploymentInstanceId }
    values { ts value }
  }
}
"""


def ask(variables: dict) -> dict:
    token = os.environ["RAILWAY_API_TOKEN"]
    last = ""
    for header in ({"Authorization": f"Bearer {token}"}, {"Project-Access-Token": token}):
        request = urllib.request.Request(
            API, data=json.dumps({"query": QUERY, "variables": variables}).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "verigence-diagnose", **header})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                body = json.loads(response.read())
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {str(exc)[:200]}"
            continue
        if body.get("data") and body["data"].get("metrics") is not None:
            return body
        last = json.dumps(body.get("errors"))[:400]
    return {"error": last}


def series(service_id: str, group: list[str] | None) -> list[dict] | str:
    start = (datetime.now(timezone.utc) - timedelta(hours=HOURS)).strftime("%Y-%m-%dT%H:00:00Z")
    variables = {"environmentId": ENVIRONMENT, "serviceId": service_id, "startDate": start,
                 "measurements": ["MEMORY_USAGE_GB", "CPU_USAGE"], "sampleRateSeconds": 3600, "groupBy": group}
    body = ask(variables)
    return body["data"]["metrics"] if "data" in body else body["error"]


def work_by_hour() -> dict[str, dict[str, int]]:
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")
    out: dict[str, dict[str, int]] = defaultdict(dict)
    with psycopg.connect(url, row_factory=dict_row, autocommit=True) as conn, conn.transaction():
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SELECT set_config('app.platform_super_admin', 'true', true)")
        for row in conn.execute(
            """
            SELECT to_char(date_trunc('hour', updated_at_utc AT TIME ZONE 'Asia/Kolkata'), 'DD HH24') AS hour,
                   work_type, count(*) AS n
            FROM auditcore.p2_work_queue
            WHERE work_status = 'COMPLETED' AND updated_at_utc > now() - make_interval(hours => %s)
            GROUP BY 1, 2
            """, (HOURS,)):
            out[row["hour"]][row["work_type"]] = int(row["n"])
    return out


def main() -> None:
    try:
        work = work_by_hour()
    except Exception as exc:  # noqa: BLE001
        print(f"work by hour not available: {type(exc).__name__}: {str(exc)[:200]}")
        work = {}
    types = sorted({t for hour in work.values() for t in hour}, key=lambda t: -sum(h.get(t, 0) for h in work.values()))
    print("work types by volume:", ", ".join(f"{t}={sum(h.get(t, 0) for h in work.values())}" for t in types[:12]))
    for name, service_id in SERVICES.items():
        got: list[dict] | str = "not asked"
        used = None
        for group in (["DEPLOYMENT_INSTANCE_ID"], ["DEPLOYMENT_ID"], None):
            got = series(service_id, group)
            if isinstance(got, list) and got:
                used = group
                break
        print(f"\n===== {name}: grouped by {used}")
        if not isinstance(got, list):
            print("not available:", got)
            continue
        memory: dict[str, dict[str, float]] = defaultdict(dict)  # hour -> copy -> GB
        cpu: dict[str, float] = defaultdict(float)
        copies: dict[str, str] = {}
        for item in got:
            tags = item.get("tags") or {}
            copy = str(tags.get("deploymentInstanceId") or tags.get("deploymentId") or "all")
            for value in item.get("values") or []:
                hour = datetime.fromtimestamp(int(value["ts"]), IST).strftime("%d %H")
                if item["measurement"] == "MEMORY_USAGE_GB":
                    memory[hour][copy] = max(memory[hour].get(copy, 0.0), float(value["value"]))
                    copies.setdefault(copy, f"c{len(copies) + 1}")
                else:
                    cpu[hour] += float(value["value"])
        print(f"copies seen over {HOURS} h: {len(copies)}")
        print("hour(IST) | total GB | copies running: GB each | cpu | work completed that hour (top types)")
        for hour in sorted(memory):
            parts = sorted(((copies[c], gb) for c, gb in memory[hour].items() if gb > 0.001), key=lambda p: int(p[0][1:]))
            total = sum(gb for _, gb in parts)
            done = work.get(hour, {}) if name == "worker" else {}
            top = " ".join(f"{t[:22]}={done[t]}" for t in types[:6] if done.get(t))
            print(f"{hour} | {total:5.2f} | " + " ".join(f"{label}={gb:.2f}" for label, gb in parts)
                  + f" | {cpu.get(hour, 0):.2f} | {sum(done.values()) if done else ''} {top}")


if __name__ == "__main__":
    main()
