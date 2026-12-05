"""Read only: bookings whose KYC names the customer while the receipts name someone else
(a relative printed on the KYC -- S/O, D/O, W/O, a PAN's father -- or another person).

Mahindra Orissa, verified KYC names only. The rows carry customer names, so the log carries
them encrypted for the product owner's key only (the repository's logs are public): Fernet,
its key under RSA-OAEP (tools/one_shot/kyc_receipt_names.pub). Never writes."""
import base64
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

import psycopg
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from psycopg.rows import dict_row

from audit_core.uc03_p2_names import is_firm_name, person_tokens, same_person

TENANT = "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572"
KYC = ("pan_card", "aadhaar", "customer_kyc", "gst_certificate")
RECEIPTS = ("dealer_receipt", "payment_receipt")
PAPERS = ("booking_docket", "booking_form", "customer_invoice_dms", "tax_invoice_tally", "insurance_cover")
FINANCIER = ("BANK", "FINANCE", "FINANCIAL", "FINCORP", "FINSERV", "CAPITAL", "LEASING", "CREDIT", "NBFC")

JOURNEYS = """
    SELECT j.journey_id, j.journey_reference, j.created_at_utc, j.created_by_display_name AS pc,
           d.dealer_name, o.outlet_name, c.legal_name,
           NULLIF(concat_ws(' ', NULLIF(jp.model_name_snapshot, ''), NULLIF(jp.variant_name_snapshot, '')), '') AS vehicle
    FROM auditcore.journeys j
    JOIN auditcore.customers c ON c.tenant_id=j.tenant_id AND c.customer_id=j.customer_id
    JOIN auditcore.dealers d ON d.tenant_id=j.tenant_id AND d.dealer_id=j.dealer_id
    JOIN auditcore.dealer_outlets o ON o.tenant_id=j.tenant_id AND o.dealer_id=j.dealer_id AND o.outlet_id=j.outlet_id
    LEFT JOIN auditcore.journey_products jp ON jp.tenant_id=j.tenant_id AND jp.journey_id=j.journey_id
    WHERE j.tenant_id=%s AND c.legal_name_status='VERIFIED' AND btrim(coalesce(c.legal_name,''))<>''
"""
FIELDS = """
    SELECT e.journey_id, e.evidence_id, e.document_type_key, f.field_key, f.effective_value #>> '{}' AS v
    FROM auditcore.evidence e
    JOIN auditcore.journey_document_extracted_fields f
      ON f.tenant_id=e.tenant_id AND f.journey_id=e.journey_id AND f.di_document_id=e.di_document_id
    WHERE e.tenant_id=%s AND e.association_status='ACTIVE' AND e.document_type_key = ANY(%s)
      AND f.field_key = ANY(%s) AND btrim(coalesce(f.effective_value #>> '{}',''))<>''
"""
KEYS = ["aadhaar_name", "pan_name", "aadhaar_relationship_type", "aadhaar_relationship_name", "pan_father_name",
        "pan_relationship_name", "customer_name", "buyer_name", "insured_name", "amount_paid", "receipt_number",
        "receipt_date", "payment_mode", "organisation_legal_name", "trade_name", "pan_number", "gstin"]
PAN_RE = re.compile(r"[A-Z]{5}[0-9]{4}[A-Z]")


def clean(name: str) -> str:
    """The name alone: no "-PAN" / "-R270..." tail, no "(SCORPIO N)", no word with a digit."""
    text = re.split(r"\s-|-(?=\s*[A-Z0-9]*\d)|\(", str(name))[0]
    words = [t for t in person_tokens(text) if not PAN_RE.fullmatch(t) and sum(ch.isdigit() for ch in t) < 3]
    return " ".join(w for w in (re.sub(r"\d", "", t) for t in words) if w)


def surname(name: str) -> str:
    words = clean(name).split()
    return words[-1] if len(words) > 1 else ""


def is_financier(name: str) -> bool:
    up = name.upper()
    return any(w in up for w in FINANCIER)


def main(url: str) -> int:
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as c:
        c.execute("SET default_transaction_read_only = on")
        journeys = {r["journey_id"]: r for r in c.execute(JOURNEYS, (TENANT,)).fetchall()}
        docs: dict = defaultdict(lambda: defaultdict(dict))
        for r in c.execute(FIELDS, (TENANT, list(KYC + RECEIPTS + PAPERS), KEYS)).fetchall():
            if r["journey_id"] in journeys:
                d = docs[r["journey_id"]][r["evidence_id"]]
                d["_type"] = r["document_type_key"]
                d.setdefault(r["field_key"], r["v"])
    rows = []
    for jid, j in journeys.items():
        customer = j["legal_name"]
        relatives = []
        kyc_people = [customer]
        pans = set()
        for d in docs[jid].values():
            if d["_type"] in KYC:
                for k in ("pan_number", "gstin"):
                    pans.update(PAN_RE.findall(str(d.get(k) or "").upper().replace(" ", "")))
                for k in ("aadhaar_name", "pan_name", "organisation_legal_name", "trade_name"):
                    if d.get(k):
                        kyc_people.append(d[k])
                if d.get("aadhaar_relationship_name"):
                    relatives.append((d.get("aadhaar_relationship_type") or "Relative", d["aadhaar_relationship_name"]))
                for k, label in (("pan_father_name", "Father (PAN)"), ("pan_relationship_name", "Relative (PAN)")):
                    if d.get(k):
                        relatives.append((label, d[k]))
        papers = sorted({clean(d.get("customer_name") or d.get("buyer_name") or d.get("insured_name") or "")
                         for d in docs[jid].values() if d["_type"] in PAPERS} - {""})
        seen = set()
        for d in docs[jid].values():
            if d["_type"] not in RECEIPTS or not d.get("customer_name"):
                continue
            payer = d["customer_name"]
            name = clean(payer)
            receipt_pans = set(PAN_RE.findall(payer.upper().replace(" ", "")))
            if receipt_pans & pans:  # the customer's own PAN on the receipt
                continue
            if not name or any(same_person(name, clean(p)) or clean(p) in name for p in kyc_people if p):
                continue
            if is_financier(payer):
                continue
            once = (d.get("receipt_number"), d.get("amount_paid"), name)
            if once in seen:
                continue
            seen.add(once)
            rel = next((label for label, r in relatives if same_person(name, clean(r))), None)
            if rel:
                kind = f"Relative printed on KYC ({rel})"
            elif is_firm_name(payer):
                kind = "Firm"
            elif is_firm_name(customer):
                kind = "Customer is a firm; a person paid"
            elif surname(payer) and surname(payer) == surname(customer):
                kind = "Likely family (same surname, not printed on KYC)"
            else:
                kind = "Another person (different surname)"
            rows.append({
                "journey": j["journey_reference"], "dealer": j["dealer_name"], "outlet": j["outlet_name"],
                "pc": j["pc"], "vehicle": j["vehicle"], "created": j["created_at_utc"].date().isoformat(),
                "kycName": customer, "receiptName": payer, "payerIs": kind,
                "receiptPanDiffers": bool(receipt_pans and pans and not receipt_pans & pans),
                "relativesOnKyc": "; ".join(sorted({f"{lab}: {r}" for lab, r in relatives})),
                "otherPapersName": "; ".join(papers),
                "receiptNumber": d.get("receipt_number"), "receiptDate": d.get("receipt_date"),
                "amount": d.get("amount_paid"), "mode": d.get("payment_mode"),
            })
    order = ("Relative", "Likely family", "Another person", "Customer is a firm", "Firm")
    rows.sort(key=lambda r: (next(i for i, o in enumerate(order) if r["payerIs"].startswith(o)), r["journey"],
                             str(r["receiptDate"])))
    data = json.dumps({"rows": rows, "journeysChecked": len(journeys)}, default=str).encode()
    key = Fernet.generate_key()
    pub = serialization.load_pem_public_key(Path("tools/one_shot/kyc_receipt_names.pub").read_bytes())
    wrapped = pub.encrypt(key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    blob = base64.b64encode(wrapped).decode() + "." + Fernet(key).encrypt(data).decode()
    print(f"rows={len(rows)} journeysChecked={len(journeys)}")
    print("BEGIN-ENCRYPTED")
    for i in range(0, len(blob), 2000):
        print("ENC:" + blob[i:i + 2000])
    print("END-ENCRYPTED")
    return 0


if __name__ == "__main__":
    target = os.environ.get("DATABASE_URL", "")
    for p in ("postgresql+psycopg://", "postgresql+asyncpg://"):
        target = target.replace(p, "postgresql://", 1)
    sys.exit(main(target) if target else "DATABASE_URL is required")
