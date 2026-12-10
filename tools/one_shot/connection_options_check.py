"""Read-only: does the database accept a connection made the way the application will make it
after the change of 10 Dec 2026 (the same address, the same options plus plan_cache_mode), and
what does such a session report? Prints settings only: no address, no data."""
from __future__ import annotations

import json
import os
from urllib.parse import urlsplit

import psycopg

OPTIONS = ("-c statement_timeout=10000 -c idle_in_transaction_session_timeout=60000 "
           "-c plan_cache_mode=force_custom_plan -c role=audit_core_runtime")


def main() -> None:
    for service in ("API", "WORKER"):
        url = json.loads(os.environ[f"{service}_VARS"]).get("DATABASE_URL", "")
        url = url.replace("postgresql+psycopg://", "postgresql://")
        host = urlsplit(url).hostname or ""
        print(f"{service}: through the pooler: {'-pooler' in host}")
        try:
            with psycopg.connect(url, options=OPTIONS, connect_timeout=10) as conn:
                row = conn.execute(
                    "SELECT current_setting('plan_cache_mode'), current_setting('statement_timeout'), current_user, "
                    "current_setting('idle_in_transaction_session_timeout')").fetchone()
                print(f"{service}: accepted; plan_cache_mode={row[0]} statement_timeout={row[1]} role={row[2]} idle_in_tx={row[3]}")
                # ...and it holds on a second transaction of the same session
                conn.commit()
                print(f"{service}: next transaction: plan_cache_mode={conn.execute('SHOW plan_cache_mode').fetchone()[0]}")
        except Exception as exc:  # noqa: BLE001
            print(f"{service}: REFUSED: {type(exc).__name__}: {str(exc).splitlines()[0][:200]}")


if __name__ == "__main__":
    main()
