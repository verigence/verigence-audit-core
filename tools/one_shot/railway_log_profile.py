"""Read-only: what the services log and where their traffic goes (hosting cost, 2 Dec 2026).

Reads Railway log files fetched as JSON lines (deploy logs, HTTP logs, network flow logs) and
prints counts only: which log events flood after a deploy, which API paths send the most
bytes, which destinations take the egress. Ids in paths are masked; no message text is printed.

    python tools/one_shot/railway_log_profile.py deploy|http|flow|flowtime|reason|sizes <label> <file.jsonl>
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict

_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_REF = re.compile(r"/[A-Za-z0-9_.%-]*\d[A-Za-z0-9_.%-]*")


def rows(path: str) -> list[dict]:
    out = []
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def flat(row: dict) -> dict:
    """Railway nests a JSON log line's own fields under attributes; one level, keys only matter."""
    merged = dict(row)
    for key in ("attributes", "fields"):
        inner = row.get(key)
        if isinstance(inner, dict):
            merged.update(inner)
        elif isinstance(inner, list):
            for item in inner:
                if isinstance(item, dict) and "key" in item:
                    merged[str(item["key"])] = item.get("value")
    message = row.get("message")
    if isinstance(message, str) and message.startswith("{"):
        try:
            merged.update(json.loads(message))
        except ValueError:
            pass
    return merged


def name(row: dict) -> str:
    for key in ("event", "msg"):
        value = row.get(key)
        if isinstance(value, str) and value:
            return _ID.sub("<id>", value)[:70]
    message = str(row.get("message") or "")
    return ("text: " + re.sub(r"\d+", "#", _ID.sub("<id>", message))[:60]) if message else "(empty)"


def deploy(label: str, path: str) -> None:
    data = [flat(r) for r in rows(path)]
    print(f"\n===== {label}: {len(data)} log lines")
    if not data:
        return
    keys = Counter(k for r in data[:2000] for k in r)
    print("fields seen:", ", ".join(f"{k}({n})" for k, n in keys.most_common(40)))
    stamps = [str(r.get("timestamp") or "")[:19] for r in data]
    print("from", min(stamps), "to", max(stamps))
    per_second = Counter(stamps)
    print("busiest seconds:", per_second.most_common(8))
    per_minute = Counter(s[:16] for s in stamps)
    print("lines per minute:", sorted(per_minute.items()))
    events = Counter((str(r.get("level") or r.get("severity") or ""), name(r)) for r in data)
    print("-- events, most lines first")
    for (level, event), count in events.most_common(45):
        print(f"{count:8d}  {level:8s} {event}")
    busy = {s for s, _ in per_second.most_common(40)}
    peak = Counter(name(r) for r, s in zip(data, stamps) if s in busy)
    print("-- in the 40 busiest seconds")
    for event, count in peak.most_common(15):
        print(f"{count:8d}  {event}")
    loggers = Counter(str(r.get("logger") or r.get("logger_name") or "") for r in data)
    print("-- by logger:", loggers.most_common(12))
    top = events.most_common(6)
    for (level, event), _ in top:
        sample = next(r for r in data if name(r) == event)
        print(f"-- fields of '{event}':", sorted(k for k in sample if k not in ("message",)))


def http(label: str, path: str) -> None:
    data = [flat(r) for r in rows(path)]
    print(f"\n===== {label}: {len(data)} requests")
    if not data:
        return
    print("fields seen:", sorted(Counter(k for r in data[:500] for k in r)))
    stamps = [str(r.get("timestamp") or "")[:19] for r in data]
    print("from", min(stamps), "to", max(stamps))
    by: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for r in data:
        route = _REF.sub("/#", _ID.sub("<id>", str(r.get("path") or "").split("?")[0]))
        key = f"{r.get('method')} {route}"
        tx = int(float(r.get("txBytes") or 0))
        rx = int(float(r.get("rxBytes") or 0))
        by[key][0] += 1
        by[key][1] += tx
        by[key][2] = max(by[key][2], tx)
        by[key][3] += rx
    total = sum(v[1] for v in by.values()) or 1
    print(f"total sent {total / 1e6:.1f} MB in {len(data)} requests")
    print("-- most bytes sent")
    for key, (count, tx, biggest, _rx) in sorted(by.items(), key=lambda kv: -kv[1][1])[:30]:
        print(f"{tx / 1e6:9.1f} MB {100 * tx / total:5.1f}%  {count:7d} calls  avg {tx / count / 1e3:8.1f} KB  max {biggest / 1e3:9.1f} KB  {key}")
    print("-- most calls")
    for key, (count, tx, _b, _rx) in sorted(by.items(), key=lambda kv: -kv[1][0])[:40]:
        print(f"{count:7d} calls  {tx / 1e6:9.1f} MB  {key}")
    spent: dict[str, list[float]] = defaultdict(lambda: [0, 0.0, 0.0])
    for r in data:
        route = _REF.sub("/#", _ID.sub("<id>", str(r.get("path") or "").split("?")[0]))
        ms = float(r.get("totalDuration") or r.get("upstreamRqDuration") or 0)
        entry = spent[f"{r.get('method')} {route}"]
        entry[0] += 1
        entry[1] += ms
        entry[2] = max(entry[2], ms)
    print("-- most time spent answering")
    for key, (count, ms, worst) in sorted(spent.items(), key=lambda kv: -kv[1][1])[:40]:
        print(f"{ms / 1000:8.0f} s total  {int(count):6d} calls  avg {ms / count:7.0f} ms  max {worst:7.0f} ms  {key}")
    agents = Counter(str(r.get("clientUa") or "")[:40] for r in data)
    print("-- callers:", agents.most_common(8))


def flow(label: str, path: str) -> None:
    data = [flat(r) for r in rows(path)]
    print(f"\n===== {label}: {len(data)} flow records")
    if not data:
        return
    print("fields seen:", sorted(Counter(k for r in data[:500] for k in r)))
    stamps = [str(r.get("timestamp") or "")[:19] for r in data]
    print("from", min(stamps), "to", max(stamps))
    by: dict[tuple, list[int]] = defaultdict(lambda: [0, 0])
    for r in data:
        direction = str(r.get("direction") or "")
        if direction == "egress":
            peer = f"{r.get('dstAddr') or r.get('dstIp') or r.get('dst') or r.get('dst_ip')}:{r.get('dstPort') or r.get('dst_port') or r.get('port')}"
        else:
            peer = f"{r.get('srcAddr') or r.get('srcIp') or r.get('src') or r.get('src_ip')}:{r.get('srcPort') or r.get('src_port') or r.get('port')}"
        if re.match(r"100\.64\.", peer):
            peer = "railway-edge (users)"
        size = int(float(r.get("bytes") or r.get("byteCount") or r.get("txBytes") or 0))
        key = (direction, str(r.get("peer_kind") or r.get("peerKind") or r.get("peer") or ""), peer)
        by[key][0] += size
        by[key][1] += 1
    for direction in ("egress", "ingress"):
        total = sum(v[0] for k, v in by.items() if k[0] == direction) or 1
        print(f"-- {direction}: {total / 1e6:.1f} MB")
        for key, (size, count) in sorted((kv for kv in by.items() if kv[0][0] == direction), key=lambda kv: -kv[1][0])[:14]:
            print(f"{size / 1e6:9.2f} MB {100 * size / total:5.1f}%  {count:7d} records  {key[1]} {key[2]}  {_whose(key[2])}")



def _whose(peer: str) -> str:
    """The name the address answers to (reverse DNS), for a public address on 443 only."""
    import socket

    host, _, port = peer.rpartition(":")
    if port != "443" or not host or host.startswith(("10.", "fd", "100.64.")):
        return ""
    try:
        socket.setdefaulttimeout(3)
        return "<- " + socket.gethostbyaddr(host)[0]
    except Exception:  # noqa: BLE001
        return "<- (no name)"


def flowtime(label: str, path: str) -> None:
    """Egress per ten-minute slice, with the destination that took most of it."""
    data = [flat(r) for r in rows(path)]
    print(f"\n===== {label}")
    by: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in data:
        if str(r.get("direction") or "") != "egress":
            continue
        peer = f"{r.get('dstAddr') or r.get('dstIp') or r.get('dst') or r.get('dst_ip')}:{r.get('dstPort') or r.get('dst_port') or r.get('port')}"
        size = int(float(r.get("bytes") or r.get("byteCount") or r.get("txBytes") or 0))
        by[str(r.get("timestamp") or "")[:15]][peer] += size
    for slot in sorted(by):
        total = sum(by[slot].values())
        top = sorted(by[slot].items(), key=lambda kv: -kv[1])[:3]
        print(f"{slot}x  {total / 1e6:8.2f} MB  " + "  ".join(f"{peer} {size / 1e6:.2f} MB" for peer, size in top))


_VALUE = re.compile(r"=\s*\([^)]*\)")
_QUOTED = re.compile(r"'[^']*'")
_WATCH_JOURNEY = "ea8e46b0-648f-4fad-b4d4-d7480429591c"  # the 27 Nov duplicate copy never deleted


def reason(label: str, path: str) -> None:
    """Why an error event happened: the error text with every value masked (ids, numbers,
    quoted text, key values), so only the database's own wording and object names remain."""
    data = [flat(row) for row in rows(path)]
    print(f"\n=== {label}: {len(data)} lines ===")
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in data:
        text = str(row.get("error") or row.get("detail") or "")
        text = _VALUE.sub("=(<value>)", text)
        text = _QUOTED.sub("'<text>'", text)
        text = _ID.sub("<id>", text)
        text = re.sub(r"\d+", "#", text)
        text = re.sub(r"\s+", " ", text).strip()
        groups[f"{name(row)} | {text[:420]}"].append(row)
    for key, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        journeys = {str(r.get("journey_id")) for r in items if r.get("journey_id")}
        tenants = {str(r.get("tenant_id")) for r in items if r.get("tenant_id")}
        stamps = sorted(str(r.get("timestamp") or "") for r in items)
        print(f"{len(items):>5}  journeys={len(journeys)} projects={len(tenants)} "
              f"watched_copy={'yes' if _WATCH_JOURNEY in journeys else 'no'} "
              f"first={stamps[0][:19]} last={stamps[-1][:19]}")
        print(f"       {key}")

def sizes(label: str, path: str) -> None:
    """Per log event: how many lines, and the sum of the byte counts they carry (file_bytes).
    Also the HTTP statuses and error codes seen, by event. Counts only."""
    data = [flat(r) for r in rows(path)]
    print(f"\n===== {label}: {len(data)} lines")
    count: Counter = Counter()
    total: Counter = Counter()
    detail: dict[str, Counter] = defaultdict(Counter)
    stamps = sorted(str(r.get("timestamp") or "") for r in data if r.get("timestamp"))
    if stamps:
        print(f"from {stamps[0][:19]} to {stamps[-1][:19]}")
    for r in data:
        key = name(r)
        count[key] += 1
        value = r.get("file_bytes")
        if isinstance(value, (int, float)):
            total[key] += int(value)
        for field in ("http_status", "status_code", "error_code", "file_mime", "service_tier", "retryable"):
            if r.get(field) not in (None, ""):
                detail[key][f"{field}={str(r.get(field))[:40]}"] += 1
    for key, n in count.most_common(45):
        extra = f" file_bytes={total[key] / 1e6:.1f}MB mean={total[key] / n / 1e3:.0f}KB" if total[key] else ""
        more = ("  [" + ", ".join(f"{k}:{v}" for k, v in detail[key].most_common(6)) + "]") if detail[key] else ""
        print(f"{n:>7}  {key}{extra}{more}")


def flexwave(label: str, path: str) -> None:
    """Flex answers and refusals minute by minute, and: after a refusal, how often was Flex
    answering two to five minutes later? Counts only."""
    from datetime import datetime

    data = [flat(r) for r in rows(path)]
    events: list[tuple[float, bool, str]] = []  # (time, answered, kind)
    for r in data:
        event = str(r.get("event") or r.get("msg") or "")
        stamp = str(r.get("timestamp") or "")
        if not stamp:
            continue
        try:
            at = datetime.fromisoformat(stamp[:19] + "+00:00").timestamp()  # Railway stamps are UTC
        except ValueError:
            continue
        tier = str(r.get("service_tier") or "")
        if event == "gemini_classification_usage" and tier == "FLEX":
            events.append((at, True, "classify"))
        elif event == "gemini_classification_http_error" and tier == "FLEX" and str(r.get("http_status")) == "503":
            events.append((at, False, "classify"))
        elif event == "gemini_api_error" and str(r.get("http_status")) == "503":
            events.append((at, False, "read"))
        elif event == "gemini_response" and str(r.get("http_status")) == "200":
            events.append((at, True, "read-any-tier"))
    events.sort()
    print(f"\n===== {label}: {len(events)} Flex outcomes found in {len(data)} lines")
    if not events:
        return
    start = events[0][0]
    per: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for at, ok, kind in events:
        slot = per[int((at - start) // 300)]
        if kind == "classify":
            slot[0 if ok else 1] += 1
        elif kind == "read":
            slot[3] += 1
        else:
            slot[2] += 1
    print("five-minute slot: classification on Flex answered/refused | reading answered (any tier)/refused 503")
    for slot in sorted(per):
        a, b, c, d = per[slot]
        print(f"  +{slot * 5:>3} min  classify {a:>3}/{b:<3}  read {c:>3}/{d:<3}")
    flex = [(at, ok) for at, ok, kind in events if kind == "classify"]
    for low, high in ((30, 120), (120, 300), (300, 600)):
        later_ok = later_all = refusals_with_later = 0
        for at, ok in flex:
            if ok:
                continue
            window = [o for t, o in flex if at + low <= t < at + high]
            if window:
                refusals_with_later += 1
                later_all += len(window)
                later_ok += sum(window)
        if later_all:
            print(f"after a Flex refusal (classification), Flex requests {low}-{high}s later: "
                  f"{later_ok}/{later_all} answered ({later_ok / later_all:.0%}); refusals with any such request: "
                  f"{refusals_with_later}")
    total_ok = sum(1 for _, ok in flex if ok)
    print(f"overall Flex classification: {total_ok}/{len(flex)} answered ({total_ok / max(1, len(flex)):.0%})")


def memory(label: str, path: str) -> None:
    """Memory releases as logged, hour by hour (what was held before and after, what is in
    use), and the bytes uploaded and copied, by kind. Numbers only."""
    from datetime import datetime, timedelta, timezone

    ist = timezone(timedelta(hours=5, minutes=30))
    data = [flat(r) for r in rows(path)]
    print(f"\n===== {label}: {len(data)} lines")
    count: Counter = Counter()
    total: Counter = Counter()
    hours: dict[str, list[dict]] = defaultdict(list)
    for r in sorted(data, key=lambda r: str(r.get("timestamp") or "")):
        event = str(r.get("event") or "")
        stamp = str(r.get("timestamp") or "")
        try:
            at = datetime.fromisoformat(stamp[:19] + "+00:00").astimezone(ist)
        except ValueError:
            continue
        if event in ("memory_release_off", "memory_release_failed", "p2_worker_started", "memory_arenas_limited"):
            print(f"  {at:%d %H:%M} IST  {event}  " + "  ".join(
                f"{k}={r.get(k)}" for k in ("arenas", "accepted") if r.get(k) is not None))
        if event == "memory_released":
            hours[f"{at:%d %H}"].append(r)
        if event.startswith("p2_storage_") or event == "p2_di_upload_sent":
            key = event + (f" kind={r.get('kind')}" if r.get("kind") else "")
            count[key] += 1
            if isinstance(r.get("file_bytes"), (int, float)):
                total[key] += int(r["file_bytes"])

    def num(row: dict, key: str) -> float:
        try:
            return float(row.get(key) or 0)
        except (TypeError, ValueError):
            return 0.0

    if hours:
        print("hour(IST) | releases | held before: max | held after: min..max | returned in all MB | in use: min..max | slowest ms")
    for hour in sorted(hours):
        got = hours[hour]
        before = [num(r, "held_before_mb") for r in got]
        after = [num(r, "held_after_mb") for r in got]
        used = [num(r, "in_use_mb") for r in got]
        print(f"{hour} | {len(got):>3} | {max(before):>6.0f} | {min(after):>5.0f}..{max(after):<5.0f} | "
              f"{sum(b - a for b, a in zip(before, after)):>6.0f} | {min(used):>4.0f}..{max(used):<4.0f} | "
              f"{max(num(r, 'took_ms') for r in got):>5.0f}")
    if any("c_in_use_mb" in r for got in hours.values() for r in got):
        print("hour(IST) | arenas | C allocator in use: min..max | free but kept: max | python blocks (thousands): min..max"
              " | threads max | collect ms max | return ms max")
        for hour in sorted(hours):
            got = [r for r in hours[hour] if "c_in_use_mb" in r]
            if not got:
                continue
            used = [num(r, "c_in_use_mb") for r in got]
            blocks = [num(r, "python_blocks") / 1000 for r in got]
            print(f"{hour} | {max(num(r, 'arenas') for r in got):>3.0f} | {min(used):>5.0f}..{max(used):<5.0f} | "
                  f"{max(num(r, 'c_free_kept_mb') for r in got):>5.0f} | {min(blocks):>6.0f}..{max(blocks):<6.0f} | "
                  f"{max(num(r, 'threads') for r in got):>3.0f} | {max(num(r, 'gc_ms') for r in got):>5.0f} | "
                  f"{max(num(r, 'trim_ms') for r in got):>5.0f}")
    everything = [r for got in hours.values() for r in got]
    if everything:
        print(f"all: releases={len(everything)} returned={sum(num(r, 'held_before_mb') - num(r, 'held_after_mb') for r in everything):.0f} MB "
              f"largest held before={max(num(r, 'held_before_mb') for r in everything):.0f} MB "
              f"slowest={max(num(r, 'took_ms') for r in everything):.0f} ms "
              f"over 500 ms={sum(num(r, 'took_ms') > 500 for r in everything)}")
    for key, n in count.most_common():
        print(f"{n:>7}  {key}  {total[key] / 1e6:.1f} MB")


if __name__ == "__main__":
    {"deploy": deploy, "http": http, "flow": flow, "flowtime": flowtime, "reason": reason, "sizes": sizes, "flexwave": flexwave, "memory": memory}[sys.argv[1]](sys.argv[2], sys.argv[3])
