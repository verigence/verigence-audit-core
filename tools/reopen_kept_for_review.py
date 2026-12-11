"""One-shot (2026-12-11): the delivery / Drive files a settle kept for review next to the
customer's booking, decided again with the booking number taken from the DMS booking dump and
from the folder's digits (uc03_p2_bulk_upload.reopen_kept_for_review).

APPLY unset: a dry run -- prints, for each such open journey, the booking it would join or why
it stays. APPLY=1: the ones that join are handed back to BULK_SETTLE, which joins them.
Prints journey references and reasons only (no customer data)."""
from __future__ import annotations

import os
import sys
from collections import Counter

from sqlalchemy import create_engine

from audit_core.uc03_p2_bulk_upload import reopen_kept_for_review

TENANT = os.environ.get("REOPEN_TENANT", "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572")


def main() -> int:
    apply = os.environ.get("APPLY", "").strip() in ("1", "true", "yes")
    result = reopen_kept_for_review(create_engine(os.environ["DATABASE_URL"]), TENANT, apply=apply)
    print(f"REOPEN applied={apply} examined={result['examined']} join={result['join']}")
    for reason, n in Counter(j["reason"] or "JOINS" for j in result["journeys"]).most_common():
        print(f"REOPEN   {n:4d}  {reason}")
    for j in result["journeys"]:
        print(f"REOPEN {'JOIN' if j['joins'] else 'stay'} {j['journey']} -> {j['booking'] or '-'}"
              f"{'' if j['joins'] else '  (' + str(j['reason']) + ')'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
