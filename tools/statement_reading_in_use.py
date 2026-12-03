"""Judge again, by the NDC's own printed totals, the copies whose value in use is not the
reading and that no person corrected (audit_core.uc03_statement_reading_in_use; 2 Dec 2026).

    TENANT_ID=... LABEL=... [COMMIT=true] python tools/statement_reading_in_use.py

A dry run unless COMMIT=true: lists every copy with its decision and changes nothing.
Booking references and amounts only; no customer name is printed.
"""
from __future__ import annotations

import os
import sys

from sqlalchemy import create_engine

from audit_core.uc03_statement_reading_in_use import SWITCH, run


def main() -> int:
    url = os.environ.get("DATABASE_URL", "")
    tenant, label = os.environ.get("TENANT_ID", ""), os.environ.get("LABEL", "ndc-reading-in-use")
    if not url or not tenant:
        sys.exit("DATABASE_URL and TENANT_ID are required")
    commit = os.environ.get("COMMIT", "").strip().lower() == "true"
    report = run(create_engine(url), tenant, label, commit=commit)
    print("COMMIT" if commit else "DRY RUN", "| decisions", report["decisions"], "| switched", report["switched"],
          "| failed", report["failed"])
    for item in sorted(report["items"], key=lambda i: (i["decision"] != SWITCH, i["decision"], str(i["journeyReference"]))):
        print(f"  {item['decision']} {item['journeyReference']} {item['diDocumentId'][:8]} {item['stage']} "
              f"fields {item['fields']} (corrected by a person, untouched: {item['correctedByAPerson']}) "
              f"gap in use {item['gapInUse']} -> with the reading {item['gapWithTheReading']}")
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
