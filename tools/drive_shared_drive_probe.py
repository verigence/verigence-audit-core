"""One-shot probe (10 Dec 2026): can the Drive intake live in a JBR Shared Drive?

The product owner chose a Shared Drive (files belong to JBR, not to the PC's own storage).
Google's documents leave open what holds for these accounts -- a Workspace account
(hr@jbrindia.com) and PCs with personal Gmail accounts -- so this asks Google, with its own
test items only:

  1. can the Project's account create the Shared Drive (and set who may share);
  2. can a PC's personal account be given one folder of it (not the whole drive);
  3. can the PC's own token move a file, and a folder, it owns in My Drive into it;
  4. can the Project's account move a folder it owns that holds a PC's file;
  5. does a file the PC puts in it count against nobody's own storage (no owner);
  6. does the changes feed of the Shared Drive answer.

Its test items are binned at the end; the Shared Drive itself is kept (it is the target).
Prints statuses, flags and Google's reasons only: no e-mail, no file name, no token.
"""
from __future__ import annotations

import json
import os
import sys
import uuid
from typing import Any

from sqlalchemy import create_engine, text

from audit_core import google_drive
from audit_core.db import set_tenant_context
from audit_core.google_drive import API, FOLDER_TYPE
from audit_core.uc03_p2_drive_intake import (
    _account,
    _connection_row,
    _linked_people,
    connected_client,
    open_client,
)

TENANT = os.environ.get("PROBE_TENANT", "afa9e32b-e62f-4cbc-be2b-7ab7ad5ef572")
ALL = {"supportsAllDrives": "true"}


def raw(client: Any, method: str, path: str, params: dict[str, Any] | None = None, body: dict[str, Any] | None = None):
    response = client._http.request(method, f"{API}{path}", params=params, json=body,
                                    headers={"Authorization": f"Bearer {client._token()}"})
    try:
        data = response.json()
    except Exception:  # noqa: BLE001
        data = {"text": response.text[:200]}
    return response.status_code, data


def problem(data: dict[str, Any]) -> dict[str, Any]:
    error = data.get("error") if isinstance(data.get("error"), dict) else {}
    return {"message": str(error.get("message") or data.get("text") or "")[:240],
            "reasons": [e.get("reason") for e in error.get("errors") or []]}


def main() -> int:
    settings = google_drive.drive_settings()
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.begin() as connection:
        set_tenant_context(connection, TENANT)
        link = _connection_row(connection, TENANT)
        people = _linked_people(connection, TENANT)
        # Whom to give the test folder to when no PC is connected: a PC's Gmail on record.
        some_pc_email = connection.execute(text(
            "SELECT lower(google_email) FROM auditcore.p2_drive_people WHERE tenant_id=:t "
            "ORDER BY (linked_at_utc IS NULL), asked_at_utc LIMIT 1"), {"t": TENANT}).scalar_one_or_none()
        project_name = connection.execute(text("SELECT project_name FROM auditcore.projects WHERE tenant_id=:t"),
                                          {"t": TENANT}).scalar_one_or_none() or "Verigence"
    if settings is None or link is None:
        print(f"PROBE nothing to probe settings={settings is not None} link={link is not None}")
        return 0
    # 11 Dec 2026: no PC was connected, and the first probe stopped without testing anything.
    # Every step that needs only the JBR account runs whatever; the PC's own steps run only
    # when a PC is connected (and say so when not).
    account = _account(link)
    pc_email = str(people[0]["linked_google_email"]).strip().lower() if people else str(some_pc_email or "")
    print(f"PROBE connected PCs={len(people)} pc_email_on_record={bool(pc_email)}")
    jbr = connected_client(engine, TENANT)[0]
    pc = open_client(settings, google_drive.unseal(settings, str(people[0]["refresh_token_sealed"]))) if people else None
    made: list[str] = []

    def who(address: Any) -> str:
        a = str(address or "").strip().lower()
        return "JBR" if a == account else "PC" if a == pc_email else ("OTHER" if a else "-")

    def say(step: str, status: int, data: dict[str, Any], keep: tuple[str, ...] = ()) -> None:
        shown = {k: data.get(k) for k in keep} if status < 300 else problem(data)
        print(f"PROBE {step}: {status} {json.dumps(shown, default=str)}")

    def folder(client: Any, name: str, parent: str | None) -> str | None:
        body: dict[str, Any] = {"name": name, "mimeType": FOLDER_TYPE}
        if parent:
            body["parents"] = [parent]
        status, data = raw(client, "POST", "/files", {**ALL, "fields": "id"}, body)
        if status < 300:
            made.append(str(data["id"]))
            return str(data["id"])
        say(f"make folder {name}", status, data)
        return None

    def empty_file(client: Any, name: str, parent: str) -> str | None:
        status, data = raw(client, "POST", "/files", {**ALL, "fields": "id"},
                           {"name": name, "mimeType": "text/plain", "parents": [parent]})
        if status < 300:
            made.append(str(data["id"]))
            return str(data["id"])
        say(f"make file {name}", status, data)
        return None

    def share(folder_id: str, email: str) -> None:
        status, data = raw(jbr, "POST", f"/files/{folder_id}/permissions",
                           {**ALL, "sendNotificationEmail": "false", "fields": "id,role"},
                           {"type": "user", "role": "writer", "emailAddress": email})
        say("JBR shares a folder with the PC (writer, no e-mail)", status, data, ("role",))

    def look(label: str, client: Any, file_id: str) -> None:
        status, data = raw(client, "GET", f"/files/{file_id}",
                           {**ALL, "fields": "driveId,ownedByMe,owners(emailAddress),parents,capabilities"})
        caps = data.get("capabilities") or {}
        say(label, status, {"inSharedDrive": bool(data.get("driveId")), "ownedByMe": data.get("ownedByMe"),
                            "owners": [who(o.get("emailAddress")) for o in data.get("owners") or []],
                            "canShare": caps.get("canShare"), "canTrash": caps.get("canTrash"),
                            "canAddChildren": caps.get("canAddChildren")} if status < 300 else data,
            ("inSharedDrive", "ownedByMe", "owners", "canShare", "canTrash", "canAddChildren"))

    def move(client: Any, label: str, item: str, to: str, frm: str) -> None:
        status, data = raw(client, "PATCH", f"/files/{item}",
                           {**ALL, "addParents": to, "removeParents": frm, "fields": "id,driveId"}, {})
        say(label, status, {"inSharedDrive": bool(data.get("driveId"))} if status < 300 else data, ("inSharedDrive",))

    # 0. the accounts
    status, data = raw(jbr, "GET", "/about", {"fields": "canCreateDrives,user(emailAddress)"})
    print(f"PROBE JBR account: is the Project's={who((data.get('user') or {}).get('emailAddress')) == 'JBR'} "
          f"canCreateDrives={data.get('canCreateDrives')}")
    if pc is not None:
        status, data = raw(pc, "GET", "/about", {"fields": "storageQuota"})
        quota = data.get("storageQuota") or {}
        print(f"PROBE PC storage before: usageInDrive={quota.get('usageInDrive')} limit={quota.get('limit')}")

    # 1. the Shared Drive (found by name, else made)
    name = f"{project_name} - Verigence uploads"
    status, data = raw(jbr, "GET", "/drives", {"q": f"name = '{name}'", "fields": "drives(id,name)"})
    drives = data.get("drives") or []
    if drives:
        drive_id = str(drives[0]["id"])
        print(f"PROBE Shared Drive found (..{drive_id[-4:]})")
    else:
        status, data = raw(jbr, "POST", "/drives", {"requestId": str(uuid.uuid4()), "fields": "id"}, {"name": name})
        say("JBR creates the Shared Drive", status, data)
        if status >= 300:
            return 0
        drive_id = str(data["id"])
    status, data = raw(jbr, "PATCH", f"/drives/{drive_id}", {"fields": "restrictions"},
                       {"restrictions": {"domainUsersOnly": False, "driveMembersOnly": False,
                                         "sharingFoldersRequiresOrganizerPermission": True}})
    say("JBR sets: outsiders allowed, non-members allowed, only managers share folders", status, data, ("restrictions",))
    status, data = raw(jbr, "GET", "/changes/startPageToken", {**ALL, "driveId": drive_id})
    say("changes feed of the Shared Drive", status, data, ())

    try:
        # 2. one folder of it given to the PC
        sd_outlet = folder(jbr, "Verigence probe - safe to bin", drive_id)
        if not sd_outlet:
            return 0
        if pc_email:
            share(sd_outlet, pc_email)
        else:
            print("PROBE no PC Gmail on record: folder sharing not tried")
        if pc is None:
            print("PROBE no PC connected: the PC's own steps (upload, moves) are not tried this run")
            return 0
        look("PC sees the Shared Drive folder", pc, sd_outlet)

        # 5. a new upload by the PC straight into it
        fresh = empty_file(pc, "probe-new-upload.txt", sd_outlet)
        if fresh:
            look("a file the PC puts in the Shared Drive folder", jbr, fresh)
            look("same file, as the PC sees it", pc, fresh)

        # 3. the PC moves a file and a folder it owns (in a JBR My Drive folder, as today) into it
        my_outlet = folder(jbr, "Verigence probe - My Drive - safe to bin", None)
        if my_outlet:
            share(my_outlet, pc_email)
            f1 = empty_file(pc, "probe-file.txt", my_outlet)
            customer = folder(pc, "Probe-Customer-000", my_outlet)
            f2 = empty_file(pc, "probe-in-folder.txt", customer) if customer else None
            if f1:
                move(pc, "PC moves its file into the Shared Drive", f1, sd_outlet, my_outlet)
                look("that file afterwards", jbr, f1)
            if customer:
                move(pc, "PC moves its folder (with its file) into the Shared Drive", customer, sd_outlet, my_outlet)
                if f2:
                    look("the file in that folder afterwards", jbr, f2)

            # 4. JBR moves a folder it owns that holds a PC's file
            g1 = empty_file(pc, "probe-pc-file-in-jbr-folder.txt", my_outlet)
            move(jbr, "JBR moves its folder (holding a PC file) into the Shared Drive", my_outlet, sd_outlet, "root")
            if g1:
                look("the PC file in that folder afterwards", jbr, g1)
            look("the JBR folder afterwards", jbr, my_outlet)
    finally:
        binned = 0
        for item in reversed(made):   # whoever may bin it: JBR in the Shared Drive, else its owner
            for client in (c for c in (jbr, pc) if c is not None):
                status, _ = raw(client, "PATCH", f"/files/{item}", {**ALL, "fields": "id"}, {"trashed": True})
                if status < 300:
                    binned += 1
                    break
        print(f"PROBE binned {binned} of {len(made)} test items")
        if pc is not None:
            pc.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
