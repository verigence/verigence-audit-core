"""A person's day on Verigence from all their devices, each real minute counted once (2026-12-23).

p2_user_activity_daily holds one row per person, Project, day and kind of client. Until 23 Dec 2026 the
reports added the rows' active_seconds, so an hour with the computer and the phone app open together was
two; and two computers share one row whose active_seconds kept only the longer of the two. The minute
record (minute_states, since 9 Nov 2026) was always merged minute by minute, so it is what counts here.
Rows from before it have only their counters, which are added as before."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import Connection, text

SESSION_GAP = timedelta(minutes=30)
# Time spent with no Project open (myHR, administration) is kept under this instead of a Project's id.
OUTSIDE_PROJECT = "outside-project"
# A send may be this many days late: a phone or laptop left shut over a weekend or a holiday.
LATE_DAYS = 7


def count(states: str | None, characters: str) -> int:
    return sum((states or "").count(c) for c in characters)


def hourly(states: str) -> list[int]:
    return [count(states[h * 60:(h + 1) * 60], "AK") for h in range(24)]


def _minutes(row: dict[str, Any], key: str) -> int:
    return round(int(row.get(key) or 0) / 60)


def joined_sessions(rows: list[dict[str, Any]]) -> list[tuple[datetime, datetime]]:
    """The day's stretches of use across devices: no break of 30 minutes or more inside one."""
    spans = []
    for row in rows:
        for s in row.get("sessions") or []:
            try:
                spans.append((datetime.fromisoformat(str(s["start"])), datetime.fromisoformat(str(s["end"]))))
            except (KeyError, TypeError, ValueError):
                continue
    out: list[tuple[datetime, datetime]] = []
    for start, end in sorted(spans):
        if out and start - out[-1][1] < SESSION_GAP:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def day_usage(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """One person's rows of one day (one per kind of client) as one day."""
    from audit_core.task_manager_reports import merge_minute_states

    merged: str | None = None
    active = idle = background = 0
    by_source: dict[str, int] = defaultdict(int)
    hours = [0] * 24
    for row in rows:
        states = row.get("minute_states")
        own = count(states, "AK")
        by_source[str(row.get("client_kind") or "WEB")] += max(own, _minutes(row, "active_seconds"))
        # What the counters hold beyond the minute record: the days, or part of a day, before it.
        active += max(0, _minutes(row, "active_seconds") - own)
        if states:
            merged = merge_minute_states(merged, states)
        else:
            idle += _minutes(row, "idle_seconds")
            background += _minutes(row, "background_seconds")
            hours = [a + int(b or 0) for a, b in
                     zip(hours, (list(row.get("hourly_active_minutes") or []) + [0] * 24)[:24], strict=True)]
    if merged:
        active += count(merged, "AK")
        idle += count(merged, "IS")
        background += count(merged, "B")
        hours = [a + b for a, b in zip(hours, hourly(merged), strict=True)]
    return {"minuteStates": merged, "activeMinutes": active, "idleMinutes": idle, "backgroundMinutes": background,
            "activeMinutesBySource": {k: v for k, v in by_source.items() if v},
            "hourlyActiveMinutes": [min(60, h) for h in hours], "sessions": joined_sessions(rows)}


def active_minutes_by_day(connection: Connection, *, tenant_id: str, first: date, last: date) -> list[dict[str, Any]]:
    """[{actor, day, n}] for the counters-only reports. The minute record is read out only for the days a
    person used more than one kind of client."""
    rows = connection.execute(text("""
        SELECT actor_id AS actor, activity_date AS day,
               GREATEST(active_seconds, 60 * length(translate(COALESCE(minute_states, ''), '.BIS', ''))) AS active_seconds,
               CASE WHEN count(*) OVER (PARTITION BY actor_id, activity_date) > 1 THEN minute_states END AS minute_states
        FROM auditcore.p2_user_activity_daily
        WHERE tenant_id = :t AND activity_date BETWEEN :first AND :last
    """), {"t": tenant_id, "first": first, "last": last}).mappings().all()
    days: dict[tuple[str, date], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        days[str(r["actor"]), r["day"]].append(dict(r))
    return [{"actor": actor, "day": day, "n": day_usage(of)["activeMinutes"]} for (actor, day), of in days.items()]
