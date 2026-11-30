"""Put the reader's reading back on the NDC copies a person's correction stopped adding up
(audit_core.uc03_statement_correction_restore; product owner 2026-11-30).

    TENANT_ID=... LABEL=... [COMMIT=true] python tools/statement_correction_restore.py

A dry run unless COMMIT=true: lists every copy with its decision and changes nothing.
Booking references and amounts only; no customer name is printed.
"""
from __future__ import annotations

import os
import sys

from sqlalchemy import create_engine

from audit_core.uc03_statement_correction_restore import run


def main() -> int:
    url = os.environ.get("DATABASE_URL", "")
    tenant, label = os.environ.get("TENANT_ID", ""), os.environ.get("LABEL", "ndc-correction-restore")
    if not url or not tenant:
        sys.exit("DATABASE_URL and TENANT_ID are required")
    commit = os.environ.get("COMMIT", "").strip().lower() == "true"
    report = run(create_engine(url), tenant, label, commit=commit)
    print("COMMIT" if commit else "DRY RUN", "| decisions", report["decisions"], "| restored", report["restored"],
          "| failed", report["failed"])
    for item in sorted(report["items"], key=lambda i: (i["decision"] != "RESTORE", str(i["journeyReference"]))):
        if item["decision"] in ("RESTORE", "SKIP_STAGE_REVIEWED", "SKIP_PAGE_NOT_SETTLED", "SKIP_PAGE_UNKNOWN"):
            print(f"  {item['decision']} {item['journeyReference']} {item['diDocumentId'][:8]} {item['stage']} "
                  f"fields {item['fields']} gap as read {item['gapAsRead']} -> as corrected {item['gapAsCorrected']}")
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
