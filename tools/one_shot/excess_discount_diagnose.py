"""One-shot, READ ONLY (2 Dec 2026): for the named bookings, each NDC copy as the Deal loads
it -- the lines settled, the discounts and conflicts the reader gives -- and the Deal's
discount lines. Row labels, booking references and amounts only; no names."""
from __future__ import annotations

import os

from sqlalchemy import create_engine, text

from audit_core.db import set_tenant_context
from audit_core.uc03_account_statement import (
    line_rows,
    load_ledger_documents,
    read_statement,
)
from audit_core.uc03_p2_journey360 import deal
from audit_core.uc03_statement_totals import statement_differences

T = os.environ["TENANT_ID"]
REFS = [r.strip() for r in os.environ["REFS"].split(",") if r.strip()]


def main() -> None:
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"options": "-c statement_timeout=180000"})
    with engine.connect() as c:
        c.execute(text("SET TRANSACTION READ ONLY"))
        set_tenant_context(c, T)
        for ref in REFS:
            journey_id = c.execute(text("SELECT journey_id FROM auditcore.journeys WHERE tenant_id=:t AND journey_reference=:r"),
                                   {"t": T, "r": ref}).scalar()
            print("==", ref)
            for doc in load_ledger_documents(c, tenant_id=T, journey_id=journey_id):
                fields = doc["fields"]
                read = read_statement(line_rows(fields.get("line_items")))
                print("   COPY", str(doc["documentId"])[:8], "| kind", read.kind, "| settled", doc.get("sameLine"),
                      "| differences", statement_differences(fields))
                print("        discounts", {k: str(v) for k, v in read.discounts.items()})
                print("        conflicts", [(x.get("kind"), x.get("key"), [str(a) for a in x.get("amounts") or []]) for x in read.conflicts])
                print("        left out", [(label, str(amount)) for label, amount in read.left_out])
                print("        gave", [(kind, key, row, str(amount)) for _, kind, key, row, amount in read.gave if kind == "DISCOUNT"])
            view = deal(c, tenant_id=T, journey_id=journey_id)
            for d in view.get("discounts") or []:
                v = d.get("verdict") or {}
                if v.get("status") in (None, "NOT_GIVEN") and not d.get("current") and not d.get("sources"):
                    continue
                print("   LINE", d.get("key"), "| current", d.get("current"), "|", v.get("status"), "| given", v.get("given"),
                      "| entitled", v.get("entitled"), "|", [(s.get("documentType"), s.get("amount")) for s in d.get("sources") or []])


if __name__ == "__main__":
    main()
