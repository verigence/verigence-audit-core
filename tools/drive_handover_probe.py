"""One-shot probe (10 Dec 2026): why Google refuses the Project's account taking over a PC's file.

Live, "Free up my storage" moved nothing: for every file the PC's offer (permissions.create
with pendingOwner) answers 200 and the Project's accept (permissions.update with
transferOwnership) answers 403 "The user does not have sufficient permissions for this file".
This asks Google, on one or two of that PC's files, what each account holds before and after
each step, and tries the ways Google documents until one moves the file. It prints roles,
flags and Google's reasons only: no e-mail address, no file name, no token (public logs).
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any

from sqlalchemy import create_engine, text

from audit_core import google_drive
from audit_core.google_drive import API
from audit_core.db import set_tenant_context
from audit_core.uc03_p2_drive_intake import _SAFE_CONDITION, _account, _connection_row, _linked_people, connected_client, open_client

TENANT = os.environ.get("PROBE_TENANT", "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572")
FILES = int(os.environ.get("PROBE_FILES", "2"))


def raw(client: Any, method: str, path: str, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None):
    response = client._http.request(method, f"{API}{path}", params=params, json=body,
                                    headers={"Authorization": f"Bearer {client._token()}"})
    try:
        data = response.json()
    except Exception:  # noqa: BLE001
        data = {"text": response.text[:200]}
    return response.status_code, data


def main() -> int:
    settings = google_drive.drive_settings()
    if settings is None:
        print("PROBE drive settings missing")
        return 1
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.begin() as connection:
        set_tenant_context(connection, TENANT)
        link = _connection_row(connection, TENANT)
        people = _linked_people(connection, TENANT)
    account = _account(link)
    print(f"PROBE linked_people={len(people)} project_connected={link is not None}")
    if not people or link is None:
        return 0
    person = people[0]
    email = str(person["linked_google_email"] or "").strip().lower()
    with engine.begin() as connection:
        set_tenant_context(connection, TENANT)
        files = [dict(r) for r in connection.execute(
            text(f"SELECT f.drive_file_id FROM auditcore.p2_drive_files f WHERE f.tenant_id=:t AND lower(f.owner_email)=:e "
                 f"AND {_SAFE_CONDITION} ORDER BY f.seen_at_utc LIMIT :n"), {"t": TENANT, "e": email, "account": account, "n": FILES},
        ).mappings().all()]
    project = connected_client(engine, TENANT)[0]
    pc = open_client(settings, google_drive.unseal(settings, str(person["refresh_token_sealed"])))

    def who(address: str | None) -> str:
        address = (address or "").strip().lower()
        return "PROJECT" if address == account else "PC" if address == email else "OTHER" if address else "-"

    def problem(data: dict[str, Any]) -> dict[str, Any]:
        error = data.get("error") if isinstance(data.get("error"), dict) else {}
        return {"message": str(error.get("message") or data.get("text") or "")[:200],
                "reasons": [(e.get("reason"), e.get("domain"), e.get("location")) for e in error.get("errors") or []]}

    def perm(p: dict[str, Any]) -> dict[str, Any]:
        return {"id": str(p.get("id") or "")[-4:], "who": who(p.get("emailAddress")), "type": p.get("type"), "role": p.get("role"),
                "pendingOwner": p.get("pendingOwner"), "inherited": [d.get("inherited") for d in p.get("permissionDetails") or []] or None}

    def look(label: str, client: Any, file_id: str) -> dict[str, Any]:
        status, data = raw(client, "GET", f"/files/{file_id}", {"fields": "*"})
        if status != 200:
            print(f"PROBE   {label} file get {status} {json.dumps(problem(data))}")
            return {}
        caps = data.get("capabilities") or {}
        print(f"PROBE   {label} sees: " + json.dumps({
            "mime": data.get("mimeType"), "size": data.get("size"), "ownedByMe": data.get("ownedByMe"),
            "owners": [who(o.get("emailAddress")) for o in data.get("owners") or []], "shared": data.get("shared"),
            "writersCanShare": data.get("writersCanShare"), "parents": len(data.get("parents") or []),
            "caps": {k: caps.get(k) for k in ("canAcceptOwnership", "canShare", "canEdit", "canTrash", "canChangeSecurityUpdateEnabled")},
            "permissions": [perm(p) for p in data.get("permissions") or []],
        }))
        return data

    def accept(file_id: str, permission_id: str, label: str) -> bool:
        status, data = raw(project, "PATCH", f"/files/{file_id}/permissions/{permission_id}",
                           {"transferOwnership": "true", "fields": "*"}, {"role": "owner"})
        print(f"PROBE   {label}: PROJECT accept (update) -> {status} " + json.dumps(perm(data) if status == 200 else problem(data)))
        return status == 200

    for index, row in enumerate(files, 1):
        file_id = str(row["drive_file_id"])
        print(f"PROBE file {index} (..{file_id[-5:]})")
        look("before, PC", pc, file_id)
        seen = look("before, PROJECT", project, file_id)
        permission_id = next((str(p.get("id")) for p in seen.get("permissions") or [] if who(p.get("emailAddress")) == "PROJECT"), "")
        body = {"type": "user", "role": "writer", "emailAddress": account, "pendingOwner": True}

        # A: what the code does today
        status, data = raw(pc, "POST", f"/files/{file_id}/permissions", {"sendNotificationEmail": "false", "fields": "*"}, body)
        print(f"PROBE   A: PC offer (create, no e-mail) -> {status} " + json.dumps(perm(data) if status == 200 else problem(data)))
        if status == 200:
            permission_id = str(data.get("id") or permission_id)
        look("after A, PROJECT", project, file_id)
        if permission_id and accept(file_id, permission_id, "A"):
            look("moved by A, PROJECT", project, file_id)
            continue

        # B: the owner updates the permission the Project already holds
        if permission_id:
            status, data = raw(pc, "PATCH", f"/files/{file_id}/permissions/{permission_id}", {"fields": "*"},
                               {"role": "writer", "pendingOwner": True})
            print(f"PROBE   B: PC offer (update) -> {status} " + json.dumps(perm(data) if status == 200 else problem(data)))
            look("after B, PROJECT", project, file_id)
            if accept(file_id, permission_id, "B"):
                look("moved by B, PROJECT", project, file_id)
                continue

        # C: the offer with Google's e-mail to the new owner
        status, data = raw(pc, "POST", f"/files/{file_id}/permissions", {"fields": "*"}, body)
        print(f"PROBE   C: PC offer (create, with e-mail) -> {status} " + json.dumps(perm(data) if status == 200 else problem(data)))
        if status == 200:
            permission_id = str(data.get("id") or permission_id)
        look("after C, PROJECT", project, file_id)
        if permission_id and accept(file_id, permission_id, "C"):
            look("moved by C, PROJECT", project, file_id)
            continue

        # D: the new owner creates its own owner permission
        status, data = raw(project, "POST", f"/files/{file_id}/permissions", {"transferOwnership": "true", "fields": "*"},
                           {"type": "user", "role": "owner", "emailAddress": account})
        print(f"PROBE   D: PROJECT accept (create) -> {status} " + json.dumps(perm(data) if status == 200 else problem(data)))
        look("after D, PROJECT", project, file_id)
    pc.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
