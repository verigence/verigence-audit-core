"""Read-only usage report for one person: sign-ins and time on Verigence.
READ ONLY transactions. Writes a gzip file the workflow encrypts before printing
(the log is public); nothing personal is printed in clear."""
import gzip
import hashlib
import json
import re
import sys

import psycopg
from psycopg.rows import dict_row

WHO = "310fbf88a1c795591e58f6a2c7a6dd5635e3477a84912ac20af85a1a4380bcea"
SINCE = "2026-12-22"
SINCE_TS = SINCE + " 00:00:00+05:30"


def url(path):
    v = json.load(open(path))
    for key in ("DATABASE_PUBLIC_URL", "DATABASE_URL"):
        u = re.sub(r"^postgresql\+\w+://", "postgresql://", v.get(key) or "")
        if u and ".railway.internal" not in u:
            return u
    raise SystemExit("no reachable database url")


def connect(path):
    try:
        cx = psycopg.connect(url(path), row_factory=dict_row, options="-c statement_timeout=120000")
    except psycopg.Error as exc:
        raise SystemExit(f"connect failed: {type(exc).__name__}") from None
    cx.read_only = True
    return cx


def main(out_path):
    out = {}
    with connect("/tmp/security.json") as cx:
        q = lambda s, p=None: cx.execute(s, p).fetchall()
        people = q("SELECT user_id::text, display_name, primary_email, status FROM security.users")
        hit = [p for p in people if any(
            hashlib.sha256(w.encode()).hexdigest() == WHO
            for w in re.split(r"[^a-z]+", f"{p['display_name']} {(p['primary_email'] or '').split('@')[0]}".lower()))]
        ids = [p["user_id"] for p in hit]
        mails = [p["primary_email"].lower() for p in hit if p["primary_email"]]
        out["users"] = hit
        out["roles"] = q("SELECT * FROM security.user_tenant_operating_roles WHERE user_id::text = ANY(%s)", (ids,))
        out["admin_roles"] = q("SELECT * FROM security.user_admin_role_assignments WHERE user_id::text = ANY(%s)", (ids,))
        out["tenants"] = q("SELECT * FROM security.tenants")
        out["logins"] = q("""SELECT * FROM security.login_attempts
                             WHERE (user_id::text = ANY(%s) OR identifier = ANY(%s)) AND attempted_at_utc >= %s
                             ORDER BY attempted_at_utc""", (ids, mails, SINCE_TS))
        # The sign-in still in use when the window opens.
        out["login_before"] = q("""SELECT DISTINCT ON (user_id) * FROM security.login_attempts
                                   WHERE user_id::text = ANY(%s) AND outcome='SUCCESS' AND attempted_at_utc < %s
                                   ORDER BY user_id, attempted_at_utc DESC""", (ids, SINCE_TS))
        out["downloads"] = q("""SELECT * FROM security.app_downloads
                                WHERE user_id::text = ANY(%s) AND downloaded_at_utc >= %s""", (ids, SINCE_TS))
        out["remember"] = q("""SELECT user_id::text, device_id::text, status, created_at_utc, last_used_at_utc
                               FROM security.human_remember_sessions
                               WHERE user_id::text = ANY(%s) AND last_used_at_utc >= %s""", (ids, SINCE_TS))
        ips = [r["source_ip"] for r in out["logins"] + out["login_before"] if r["source_ip"]]
        out["ip_shared"] = q("""SELECT source_ip, count(DISTINCT user_id) AS people FROM security.login_attempts
                                WHERE outcome='SUCCESS' AND source_ip = ANY(%s) GROUP BY 1""", (ips,))
    out["activity"] = []
    with connect("/tmp/audit.json") as cx:
        for t in out["tenants"]:
            tid = str(t["tenant_id"])
            cx.execute("SELECT set_config('app.tenant_id', %s, true)", (tid,))
            out["activity"] += cx.execute("""SELECT * FROM auditcore.p2_user_activity_daily
                WHERE tenant_id=%s AND actor_id = ANY(%s) AND activity_date >= %s
                ORDER BY activity_date""", (tid, ids, SINCE)).fetchall()
    with gzip.open(out_path, "wt") as f:
        json.dump(out, f, default=str)
    print("matched people:", len(ids), "| sign-in rows:", len(out["logins"]), "| activity rows:", len(out["activity"]))


main(sys.argv[1])
