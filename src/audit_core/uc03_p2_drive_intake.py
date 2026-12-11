"""Journey files taken from the Project's Google Drive (product owner, 7 and 12 Nov 2026).

"PC will upload the files into the Google Drive ... files have to come outlet wise
only ... end of the day or explicit submit button by PC." And on 12 Nov: "can't we
keep it simple: it will be customername-otf for Mahindra and customername-mobileno
for Hyundai; the PC can keep uploading the files in it; the system can check what
all has been uploaded already and then continue from there." A date folder was
dropped the same day: the PC does not know when a booking was made, so a folder
filed under a date cannot be found again.

The folders (the Project's own Google account, google_drive)
    <Project> / <Dealership> / <Outlet> / <Name-Number> / ...
    Verigence makes every level down to the outlet, from its own masters
    (``ensure_tree``): a journey belongs to an outlet, and a name typed by hand need
    not be the master's. An outlet has one folder and no two outlets share one
    (product owner 2026-11-12: "each outlet should have one folder ... no two
    outlets share one folder"): the PCs of an outlet all work in it, and a PC
    mapped to several outlets works in each outlet's own folder. The PCs do not
    hold the account's password ("I need option B"): each outlet's folder is
    shared with the Google account of every PC mapped to it -- their Verigence
    sign-in email -- once the PC has asked for it on Drive uploads, and the
    sharing is taken away when the PC is no longer mapped (``ensure_shares``).
    The PC makes only the customer's folder -- the name and the booking / OTF
    number or the mobile number, in either order -- and keeps putting that
    customer's files in it: the booking papers, later the delivery file, later
    whatever was missing. A folder inside it whose name starts with "photo" or "pic"
    holds photos and other papers that are kept on the journey and not read;
    everything else in the customer's folder is read as documents, whatever its
    sub-folder is called.

The record (p2_drive_folders, p2_drive_files, p2_drive_runs)
    Drive is the inbox; these tables and the copy in storage are the record. Every
    file is known by its Drive id and its content (MD5): what it is, whose folder it
    is in, when it arrived, and what became of it.

How a new file is found (``sync``)
    Google keeps a feed of everything added, changed or removed in the account's
    Drive. Each round asks for what came after the place it last read to, so a file
    added to a folder made weeks ago is found exactly as a new folder is, and the
    cost does not grow with the Drive. A file already taken (same id, same content)
    is never taken again; the same file put in again under another name is caught by
    the bulk upload's own fingerprint and set aside as a duplicate.

Whose journey a folder is (``journey_for_folder``), known before anything is read
    The journey its files went to before. Else another folder of the same outlet
    with the same number (a PC who made the folder again). Else the one journey of
    the outlet whose booking form or docket prints that number, or whose customer's
    mobile is that number -- and whose customer is not plainly someone else by name.
    When none is found the files are read on a journey of their own, and the bulk
    upload joins it to the customer's open booking by PAN / Aadhaar, or it is the
    new booking. Files for a journey that is closed are not taken: they are set
    aside and listed for the Team Lead.

Taking the files (job DRIVE_RUN, ``run_drive_intake``)
    A run is asked for by the PC ("Submit Drive uploads", for an outlet they upload
    for), by the day's own run (at the time the Project set, 21:00 IST to begin with,
    for the outlets it uses Drive for -- every outlet unless it chose some; it can be
    switched off), or on demand by a Team
    Lead, PM, Executive or Reviewer for a day of upload and an outlet, a dealership
    or all they are mapped to. Each waiting file is copied to storage under
    dealership / outlet / day / customer's folder / its own name, and only then
    handed on:
      documents  become a bulk upload of the outlet's PC (uc03_p2_bulk_upload).
      photos     are added to the journey's photos (uc03_p2_vehicle_photos), once
                 the folder's journey is known; until then they wait.
    Whose the files are: the PC folder they are in, else the outlet's only PC, else
    the PC who pressed Submit, else the PC mapped to the outlet first.

Archive (``archive_closed``)
    Nothing is deleted. Once a journey has been closed for the Project's retention
    period (a setting, 30 days to begin with), its customer's folder is moved to
    <Project> / Archive / <yyyy-mm> / <Outlet>.

The report of a run (``run_report``), and the Project Tracker's Drive figures
    (``tracker_rows``): files received, taken, duplicates, set aside; pages read;
    pages to scan again, each with its file, page number and reason; manual
    verification tasks opened.

Nothing here runs until the Project's Google account is connected
(``/integrations/google-drive``): no variables, no connection, no work.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, date, datetime, time, timedelta
from time import monotonic
from typing import Annotated, Any
from urllib.parse import urlencode
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection, Engine, text

from audit_core import google_drive
from audit_core.db import set_tenant_context
from audit_core.dependencies import get_connection, get_engine, get_human_principal
from audit_core.google_drive import (
    FOLDER_TYPE,
    DriveAuthorizationLost,
    DriveClient,
    DriveError,
    DriveNotFound,
    DriveOwnershipRefused,
    DriveSettings,
)
from audit_core.security import HumanPrincipal
from audit_core.security_authorization import (
    SecurityAuthorizationClient,
    get_security_authorization_client,
)
from audit_core.uc03_p2_access import authorize_p2
from audit_core.uc03_p2_gate_pass import scope_outlets
from audit_core.uc03_p2_object_keys import IST, safe_part

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/p2/v1", tags=["uc03-phase2-drive-intake"])

JOB_RUN = "DRIVE_RUN"
END_OF_DAY_RUN = "P2_DRIVE_END_OF_DAY"
ARCHIVE_RUN = "P2_DRIVE_ARCHIVE"
END_OF_DAY_IST = time(21, 0)
_END_OF_DAY_CATCHUP = timedelta(hours=3)
SYSTEM_ACTOR = "system"
ARCHIVE_NAME = "Archive"
_READ = "audit.journey.read"
_UPDATE = "audit.journey.update"
_ADMIN_ROLES = ("SUPER_ADMIN", "TENANT_ADMIN")
_LEAD_ROLES = frozenset({"TL", "PM", "EXECUTIVE", "EXEC", "REVIEWER"})
DOCUMENT_TYPES = frozenset({"application/pdf", "image/jpeg", "image/png"})
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
_STALE_CLAIM = timedelta(hours=2)
# A Drive bulk upload that has had no file added for this long, and was never submitted, was
# left by a run the worker was stopped in (a deploy, 19 Nov 2026: 34 of 45 files taken, never read).
_ORPHAN_QUIET = timedelta(minutes=15)
# A file in a photos folder whose customer folder still has no documents this long after it
# was seen (past its day's run) is read as a document: nothing else would ever read it.
_LONELY_AFTER = timedelta(hours=12)
_NAME_NOISE = frozenset({"OTF", "BOOKING", "BKG", "NO", "NUMBER", "DELIVERY", "FILE", "FILES", "CUSTOMER", "MOBILE",
                         "MOB", "PH", "PHONE"})
_PHOTO_FOLDER = re.compile(r"^\s*(photo|pic)", re.IGNORECASE)
_PLACED_BULK = ("NEW_BOOKING", "ADDED_TO_BOOKING", "KEPT_FOR_REVIEW")
# Closed as the same-file rule means it (uc03_p2_same_file._CLOSED_SQL), with when.
_CLOSED_AT_SQL = """
    SELECT max(COALESCE(st.business_completed_at_utc, st.closed_at_utc, st.updated_at_utc))
    FROM auditcore.journey_stage_states st
    WHERE st.tenant_id=cf.tenant_id AND st.journey_id=cf.journey_id
      AND ((st.stage_code='DELIVERY' AND st.business_completed_at_utc IS NOT NULL)
           OR (st.stage_code='BOOKING'
               AND (st.business_status IN ('BOOKING_CANCELLED','DUPLICATE_BOOKING')
                    OR st.closure_disposition='NO_DELIVERY')))
"""


# --------------------------------------------------------------------------- names

def ist_today(now: datetime | None = None) -> date:
    return (now or datetime.now(UTC)).astimezone(IST).date()


def parse_customer_folder(name: str) -> tuple[str | None, str | None]:
    """(customer name, number) of a customer's folder, in either order: "Akansh-456909",
    "456909 Akansh Kumar", "OTF-BK12345-Ravi", "Ravi Das-9876543210". The number is the
    part with the most digits (three at least) -- the booking / OTF number, or the mobile
    number where the make gives no OTF; the name is the words left."""
    parts = [p for p in re.split(r"[-_\s,.]+", str(name or "").strip()) if p]
    numbered = [p for p in parts if sum(ch.isdigit() for ch in p) >= 3]
    number = max(numbered, key=lambda p: sum(ch.isdigit() for ch in p)) if numbered else None
    words = [p for p in parts if p not in numbered and p.upper() not in _NAME_NOISE
             and any(ch.isalpha() for ch in p)]
    return (" ".join(words)[:300] or None), (number[:60] if number else None)


def number_key(number: Any) -> str | None:
    """A folder's number in one spelling, as a booking reference is compared
    (uc03_p2_same_file.normalize_booking_reference): "bk/0012" and "BK12" are one."""
    from audit_core.uc03_p2_same_file import normalize_booking_reference

    return normalize_booking_reference(number)


def mobile_of(number: Any) -> str | None:
    """The mobile number a folder's number is, when it is one (uc03_duplicate_booking_detection)."""
    from audit_core.uc03_duplicate_booking_detection import _normalize_mobile

    return _normalize_mobile(number)


def names_differ(left: Any, right: Any) -> bool:
    """Two names that are plainly two people: both given, and no word of three letters or
    more in common ("Akansh" and "Akansh Kumar Das" are not; "Ravi" and "Sunita" are)."""
    def words(value: Any) -> set[str]:
        return {w for w in re.sub(r"[^a-z]+", " ", str(value or "").lower()).split() if len(w) >= 3}

    a, b = words(left), words(right)
    return bool(a and b and not (a & b))


def is_photo_folder(name: str) -> bool:
    return bool(_PHOTO_FOLDER.match(str(name or "")))


_SYSTEM_NAMES = frozenset({"thumbs.db", "desktop.ini", "__macosx"})


def is_system_file(name: str) -> bool:
    """A file a computer leaves next to the PC's files (.DS_Store and the like from a Mac,
    Thumbs.db from Windows): never a document, never shown as "not taken" (12 Nov 2026)."""
    plain = str(name or "").strip()
    return plain.startswith(".") or plain.lower() in _SYSTEM_NAMES


def _plain(name: Any, fallback: str) -> str:
    """A name as it was given, without what a storage key cannot hold."""
    value = "".join(ch for ch in str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
                    if ch >= " " and ch not in '"<>|?*').strip()
    return value[:200] or fallback


def _when(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


# --------------------------------------------------------------------------- the connection

def _owner(meta: dict[str, Any]) -> str | None:
    """The Google account that owns a Drive file: the one whose storage it takes."""
    return str(((meta.get("owners") or [{}])[0] or {}).get("emailAddress") or "").strip().lower() or None


def open_client(settings: DriveSettings, refresh_token: str, drive_id: str | None = None) -> DriveClient:
    """The Drive of the connected account (a seam: the tests put a double here). ``drive_id``:
    the Project's Shared Drive, when its tree lives there (product owner 10 Dec 2026)."""
    return DriveClient(settings, refresh_token, drive_id=drive_id)


def _connection_row(connection: Connection, tenant_id: str) -> dict[str, Any] | None:
    row = connection.execute(
        text("SELECT * FROM auditcore.p2_drive_connections WHERE tenant_id=:t"), {"t": tenant_id},
    ).mappings().one_or_none()
    return dict(row) if row else None


def connected_client(engine: Engine, tenant_id: str) -> tuple[DriveClient, dict[str, Any]] | None:
    """The Project's Drive and its connection, or None while it is not connected (or the
    feature is not configured)."""
    settings = google_drive.drive_settings()
    if settings is None:
        return None
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        row = _connection_row(connection, tenant_id)
    if row is None or row["connection_status"] != "CONNECTED":
        return None
    token = google_drive.unseal(settings, row["refresh_token_sealed"])
    if row.get("shared_drive_id"):
        return open_client(settings, token, str(row["shared_drive_id"])), row
    return open_client(settings, token), row


def _note_connection(engine: Engine, tenant_id: str, *, error: str | None, lost: bool = False) -> None:
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        connection.execute(
            text("UPDATE auditcore.p2_drive_connections SET last_error=:e, updated_at_utc=now(), "
                 "connection_status = CASE WHEN :lost THEN 'ERROR' ELSE connection_status END WHERE tenant_id=:t"),
            {"e": error[:500] if error else None, "lost": lost, "t": tenant_id},
        )


def connected_tenants(engine: Engine, tenant_ids: list[str]) -> list[str]:
    out = []
    for tenant_id in tenant_ids:
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            if connection.execute(
                text("SELECT 1 FROM auditcore.p2_drive_connections WHERE tenant_id=:t "
                     "AND connection_status='CONNECTED'"), {"t": tenant_id},
            ).first() is not None:
                out.append(tenant_id)
    return out


# --------------------------------------------------------------------------- outlets and their PCs

def outlets_with_pcs(connection: Connection, tenant_id: str) -> list[dict[str, Any]]:
    """Every outlet of the Project with the PCs mapped to it now, the first mapped first."""
    rows = connection.execute(
        text(
            """
            SELECT o.dealer_id, d.dealer_name, o.outlet_id, o.outlet_name,
                   ba.security_actor_id AS actor_id, pn.display_name, ba.effective_from
            FROM auditcore.dealer_outlets o
            JOIN auditcore.dealers d ON d.tenant_id=o.tenant_id AND d.dealer_id=o.dealer_id
            LEFT JOIN auditcore.business_assignments ba
              ON ba.tenant_id=o.tenant_id AND upper(ba.business_role_code)='PC' AND ba.assignment_status='ACTIVE'
             AND ba.effective_from <= now() AND (ba.effective_to IS NULL OR ba.effective_to >= now())
             AND (ba.dealer_id IS NULL
                  OR (o.dealer_id=ba.dealer_id AND (ba.outlet_id IS NULL OR o.outlet_id=ba.outlet_id)))
            LEFT JOIN auditcore.people_names pn ON pn.actor_id=ba.security_actor_id
            WHERE o.tenant_id=:t
            ORDER BY lower(d.dealer_name), lower(o.outlet_name), ba.effective_from, ba.security_actor_id
            """
        ),
        {"t": tenant_id},
    ).mappings().all()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        node = out.setdefault(str(r["outlet_id"]), {
            "dealer_id": r["dealer_id"], "dealer_name": r["dealer_name"], "outlet_id": r["outlet_id"],
            "outlet_name": r["outlet_name"], "pcs": [],
        })
        if r["actor_id"] and all(p["actor_id"] != r["actor_id"] for p in node["pcs"]):
            node["pcs"].append({"actor_id": str(r["actor_id"]), "name": r["display_name"]})
    return list(out.values())


def uses_drive(link: dict[str, Any], outlet_id: Any) -> bool:
    """Whether the outlet is one the Project uses Drive for (every outlet, unless it chose some)."""
    chosen = link.get("outlet_ids")
    return chosen is None or str(outlet_id) in {str(o) for o in chosen}


def attributed_pc(outlet: dict[str, Any] | None, folder_pc: str | None, submitter: str | None) -> dict[str, Any] | None:
    """Whose the files of an outlet are: the PC whose Google account put the file in Drive
    (``folder_pc``: the PC recorded on the file, by the file's owner), else the outlet's only
    PC, else the PC who pressed Submit, else the PC mapped to the outlet first."""
    pcs = (outlet or {}).get("pcs") or []
    by_id = {p["actor_id"]: p for p in pcs}
    if folder_pc and folder_pc in by_id:
        return by_id[folder_pc]
    if len(pcs) == 1:
        return pcs[0]
    if submitter and submitter in by_id:
        return by_id[submitter]
    return pcs[0] if pcs else None


# --------------------------------------------------------------------------- the folders Verigence makes

_FOLDER_COLUMNS = ("drive_folder_id", "folder_kind", "parent_folder_id", "folder_name", "dealer_id", "outlet_id",
                   "folder_date", "pc_actor_id", "customer_folder_id", "photo_lane", "customer_name", "booking_number",
                   "number_key", "made_by_system")


def _folder(connection: Connection, tenant_id: str, folder_id: Any) -> dict[str, Any] | None:
    row = connection.execute(
        text("SELECT * FROM auditcore.p2_drive_folders WHERE tenant_id=:t AND drive_folder_id=:f"),
        {"t": tenant_id, "f": folder_id},
    ).mappings().one_or_none()
    return dict(row) if row else None


def _save_folder(connection: Connection, tenant_id: str, **values: Any) -> dict[str, Any]:
    row = {c: values.get(c) for c in _FOLDER_COLUMNS}
    row["photo_lane"] = bool(row["photo_lane"])
    row["made_by_system"] = bool(row["made_by_system"])
    row["folder_name"] = str(row["folder_name"] or "")[:500]
    saved = connection.execute(
        text(
            f"""
            INSERT INTO auditcore.p2_drive_folders (tenant_id, {", ".join(_FOLDER_COLUMNS)})
            VALUES (:t, {", ".join(":" + c for c in _FOLDER_COLUMNS)})
            ON CONFLICT (tenant_id, drive_folder_id) DO UPDATE SET
                folder_kind=EXCLUDED.folder_kind, parent_folder_id=EXCLUDED.parent_folder_id,
                folder_name=EXCLUDED.folder_name, dealer_id=EXCLUDED.dealer_id, outlet_id=EXCLUDED.outlet_id,
                folder_date=EXCLUDED.folder_date, pc_actor_id=EXCLUDED.pc_actor_id,
                customer_folder_id=EXCLUDED.customer_folder_id, photo_lane=EXCLUDED.photo_lane,
                customer_name=EXCLUDED.customer_name, booking_number=EXCLUDED.booking_number,
                number_key=EXCLUDED.number_key, gone_at_utc=NULL, updated_at_utc=now()
            RETURNING *
            """
        ),
        {"t": tenant_id, **row},
    ).mappings().one()
    return dict(saved)


def _made(connection: Connection, tenant_id: str, kind: str, **keys: Any) -> dict[str, Any] | None:
    """The folder Verigence made for these keys (a dealership, an outlet, an archive month)."""
    conditions = " AND ".join(
        f"{column} IS NULL" if value is None else f"{column} = :{column}" for column, value in keys.items())
    row = connection.execute(
        text(f"SELECT * FROM auditcore.p2_drive_folders WHERE tenant_id=:t AND folder_kind=:k AND made_by_system "
             f"AND gone_at_utc IS NULL AND {conditions} ORDER BY created_at_utc LIMIT 1"),
        {"t": tenant_id, "k": kind, **{c: v for c, v in keys.items() if v is not None}},
    ).mappings().first()
    return dict(row) if row else None


class _ParentGone(RuntimeError):
    def __init__(self, folder_id: str) -> None:
        super().__init__(folder_id)
        self.folder_id = folder_id


def _ensure(connection: Connection, tenant_id: str, client: DriveClient, kind: str, parent_id: str, name: str,
            **keys: Any) -> tuple[str, bool]:
    """(the folder's id, whether it was made now)."""
    found = _made(connection, tenant_id, kind, **keys)
    if found is not None:
        return str(found["drive_folder_id"]), False
    try:
        created = client.create_folder(name, parent_id)
    except DriveNotFound as exc:
        raise _ParentGone(parent_id) from exc
    _save_folder(connection, tenant_id, drive_folder_id=created["id"], folder_kind=kind, parent_folder_id=parent_id,
                 folder_name=name, made_by_system=True, **keys)
    return str(created["id"]), True


def ensure_tree(engine: Engine, tenant_id: str, client: DriveClient) -> dict[str, int]:
    """The Project's folders down to every outlet that has a PC -- one folder an outlet,
    however many PCs it has: made once, found by what they are for (not by their name), so
    a folder renamed in Drive is still the outlet's, and an outlet added later gets its
    folder on the next round. One worker at a time (the others skip the round)."""
    try:
        return _ensure_tree(engine, tenant_id, client)
    except _ParentGone as gone:
        # A folder Verigence made was deleted in Drive: forgotten, and made again next round.
        _removed(engine, tenant_id, gone.folder_id)
        logger.warning("p2_drive_folder_gone", tenant_id=tenant_id, folder_id=gone.folder_id)
        return {"made": 0, "gone": 1}


def _root(connection: Connection, tenant_id: str, client: DriveClient, link: dict[str, Any]) -> tuple[str, bool]:
    if link["root_folder_id"]:
        return str(link["root_folder_id"]), False
    if link.get("shared_drive_id"):
        # The Shared Drive is the Project's folder (its dealerships sit at its top).
        drive_id = str(link["shared_drive_id"])
        if _folder(connection, tenant_id, drive_id) is None:
            _save_folder(connection, tenant_id, drive_folder_id=drive_id, folder_kind="PROJECT",
                         folder_name="Shared Drive", made_by_system=True)
        connection.execute(
            text("UPDATE auditcore.p2_drive_connections SET root_folder_id=:r, updated_at_utc=now() WHERE tenant_id=:t"),
            {"r": drive_id, "t": tenant_id},
        )
        return drive_id, False
    project = connection.execute(
        text("SELECT project_name FROM auditcore.projects WHERE tenant_id=:t"), {"t": tenant_id},
    ).scalar_one_or_none() or "Verigence"
    created = client.create_folder(str(project), None)
    _save_folder(connection, tenant_id, drive_folder_id=created["id"], folder_kind="PROJECT",
                 folder_name=str(project), made_by_system=True)
    connection.execute(
        text("UPDATE auditcore.p2_drive_connections SET root_folder_id=:r, updated_at_utc=now() WHERE tenant_id=:t"),
        {"r": created["id"], "t": tenant_id},
    )
    return str(created["id"]), True


def _ensure_tree(engine: Engine, tenant_id: str, client: DriveClient) -> dict[str, int]:
    made = 0
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        if not connection.execute(
            text("SELECT pg_try_advisory_xact_lock(hashtext(:k))"), {"k": f"p2-drive-tree:{tenant_id}"},
        ).scalar_one():
            return {"made": 0, "skipped": 1}
        link = _connection_row(connection, tenant_id)
        if link is None:
            return {"made": 0}
        root, new = _root(connection, tenant_id, client, link)
        made += new
        for outlet in outlets_with_pcs(connection, tenant_id):
            if not outlet["pcs"] or not uses_drive(link, outlet["outlet_id"]):
                continue
            dealer, new = _ensure(connection, tenant_id, client, "DEALER", root, str(outlet["dealer_name"]),
                                  dealer_id=outlet["dealer_id"], outlet_id=None)
            made += new
            place = {"dealer_id": outlet["dealer_id"], "outlet_id": outlet["outlet_id"]}
            _, new = _ensure(connection, tenant_id, client, "OUTLET", dealer, str(outlet["outlet_name"]), **place)
            made += new
        retired = _retire_pc_folders(connection, tenant_id, client)
    return {"made": made, "retired": retired} if retired else {"made": made}


def _retire_pc_folders(connection: Connection, tenant_id: str, client: DriveClient) -> int:
    """The folders per PC that Verigence made inside two-PC outlets for a few hours on
    12 Nov 2026, before the product owner's "each outlet should have one folder": whatever
    was put in one moves up into the outlet's folder (same Drive ids, so the record
    follows), and the folder, once empty, goes to Drive's bin. One that cannot be emptied
    or has lost its outlet folder is left for the next round."""
    retired = 0
    rows = connection.execute(
        text("SELECT pc.drive_folder_id, pc.parent_folder_id FROM auditcore.p2_drive_folders pc "
             "JOIN auditcore.p2_drive_folders o ON o.tenant_id=pc.tenant_id AND o.drive_folder_id=pc.parent_folder_id "
             " AND o.folder_kind='OUTLET' AND o.gone_at_utc IS NULL "
             "WHERE pc.tenant_id=:t AND pc.folder_kind='PC' AND pc.made_by_system AND pc.gone_at_utc IS NULL"),
        {"t": tenant_id},
    ).mappings().all()
    for row in rows:
        folder_id, outlet_folder = str(row["drive_folder_id"]), str(row["parent_folder_id"])
        try:
            for child in client.children(folder_id):
                client.move(str(child["id"]), outlet_folder, folder_id)
                connection.execute(
                    text("UPDATE auditcore.p2_drive_folders SET parent_folder_id=:o, pc_actor_id=NULL, "
                         "updated_at_utc=now() WHERE tenant_id=:t AND drive_folder_id=:f"),
                    {"t": tenant_id, "o": outlet_folder, "f": str(child["id"])},
                )
            binned = client.bin_folder(folder_id)
        except DriveNotFound:
            binned = True  # already gone from Drive
        except DriveAuthorizationLost:
            raise
        except DriveError as exc:  # left as it is; the round goes on and tries again next time
            logger.warning("p2_drive_pc_folder_not_retired", tenant_id=tenant_id, folder_id=folder_id, error=str(exc))
            continue
        if not binned:
            continue
        connection.execute(
            text("UPDATE auditcore.p2_drive_folders SET gone_at_utc=now(), updated_at_utc=now() "
                 "WHERE tenant_id=:t AND drive_folder_id=:f"), {"t": tenant_id, "f": folder_id},
        )
        retired += 1
    return retired


# --------------------------------------------------------------------------- the PCs' own Google accounts

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_SHARE_RETRY = timedelta(hours=1)


def _people(connection: Connection, tenant_id: str) -> dict[str, str]:
    """The Google account each person uses for Drive, by actor."""
    return {str(r["actor_id"]): str(r["google_email"]) for r in connection.execute(
        text("SELECT actor_id, google_email FROM auditcore.p2_drive_people WHERE tenant_id=:t"), {"t": tenant_id},
    ).mappings()}


def _shares(connection: Connection, tenant_id: str) -> dict[tuple[str, str], dict[str, Any]]:
    return {(str(r["drive_folder_id"]), str(r["actor_id"])): dict(r) for r in connection.execute(
        text("SELECT * FROM auditcore.p2_drive_shares WHERE tenant_id=:t"), {"t": tenant_id},
    ).mappings()}


def _shared(row: dict[str, Any] | None) -> bool:
    return bool(row and row["permission_id"] and row["removed_at_utc"] is None)


def _outlet_folders(connection: Connection, tenant_id: str, link: dict[str, Any]) -> list[dict[str, Any]]:
    """Every outlet that uses Drive and has its folder, with the folder's id."""
    out = []
    for outlet in outlets_with_pcs(connection, tenant_id):
        if not outlet["pcs"] or not uses_drive(link, outlet["outlet_id"]):
            continue
        folder = _made(connection, tenant_id, "OUTLET", dealer_id=outlet["dealer_id"], outlet_id=outlet["outlet_id"])
        if folder is not None:
            out.append({**outlet, "folder_id": str(folder["drive_folder_id"])})
    return out


def ensure_shares(engine: Engine, tenant_id: str, client: DriveClient, only_actor: str | None = None) -> dict[str, int]:
    """Each outlet's folder is shared with the Google account of every PC mapped to the outlet
    who has asked for it, and with nobody Verigence shared it with before who is no longer
    mapped (product owner 2026-11-12, option B). Google emails the PC the link when the
    folder is first shared. A sharing Google refused is kept with the reason and tried again
    after an hour. ``only_actor``: one person's folders only (they have just asked)."""
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        link = _connection_row(connection, tenant_id)
        if link is None:
            return {"shared": 0, "removed": 0, "refused": 0}
        people, before = _people(connection, tenant_id), _shares(connection, tenant_id)
        wanted = {(o["folder_id"], pc["actor_id"]): (people[pc["actor_id"]], o["outlet_id"])
                  for o in _outlet_folders(connection, tenant_id, link) for pc in o["pcs"] if pc["actor_id"] in people}
    counts = {"shared": 0, "removed": 0, "refused": 0}
    locked: set[str] = {folder_id for (folder_id, _), row in before.items() if row["permission_id"]}
    now = datetime.now(UTC)

    def save(folder_id: str, actor_id: str, **values: Any) -> None:
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            connection.execute(
                text(
                    """
                    INSERT INTO auditcore.p2_drive_shares (tenant_id, drive_folder_id, actor_id, outlet_id,
                        google_email, permission_id, last_error, shared_at_utc, removed_at_utc)
                    VALUES (:t, :f, :a, :outlet_id, :google_email, :permission_id, :last_error, :shared_at_utc,
                            :removed_at_utc)
                    ON CONFLICT (tenant_id, drive_folder_id, actor_id) DO UPDATE SET
                        outlet_id=EXCLUDED.outlet_id, google_email=EXCLUDED.google_email,
                        permission_id=EXCLUDED.permission_id, last_error=EXCLUDED.last_error,
                        shared_at_utc=EXCLUDED.shared_at_utc, removed_at_utc=EXCLUDED.removed_at_utc,
                        updated_at_utc=now()
                    """
                ),
                {"t": tenant_id, "f": folder_id, "a": actor_id, **values},
            )

    def take_away(folder_id: str, actor_id: str, row: dict[str, Any]) -> bool:
        try:
            client.unshare(folder_id, str(row["permission_id"]))
        except DriveAuthorizationLost:
            raise
        except DriveError as exc:
            logger.warning("p2_drive_unshare_failed", tenant_id=tenant_id, folder_id=folder_id, error=str(exc))
            return False
        save(folder_id, actor_id, outlet_id=row["outlet_id"], google_email=row["google_email"], permission_id=None,
             last_error=None, shared_at_utc=row["shared_at_utc"], removed_at_utc=now)
        counts["removed"] += 1
        return True

    for (folder_id, actor_id), (email, outlet_id) in wanted.items():
        if only_actor and actor_id != only_actor:
            continue
        row = before.get((folder_id, actor_id))
        same = row is not None and str(row["google_email"]).lower() == email.lower()
        if _shared(row) and same:
            continue
        if _shared(row) and not take_away(folder_id, actor_id, row):  # another address before: that one goes first
            continue
        if (row is not None and same and row["last_error"] and not only_actor
                and row["updated_at_utc"] > now - _SHARE_RETRY):
            continue
        try:
            if folder_id not in locked:
                client.lock_sharing(folder_id)
                locked.add(folder_id)
            permission_id, error = client.share(folder_id, email), None
        except DriveAuthorizationLost:
            raise
        except DriveError as exc:
            permission_id, error = None, str(exc)[:500]
        save(folder_id, actor_id, outlet_id=outlet_id, google_email=email, permission_id=permission_id,
             last_error=error, shared_at_utc=now if permission_id else None, removed_at_utc=None)
        counts["shared" if permission_id else "refused"] += 1
    for (folder_id, actor_id), row in before.items():
        if (folder_id, actor_id) not in wanted and _shared(row) and not (only_actor and actor_id != only_actor):
            take_away(folder_id, actor_id, row)
    return counts


def my_access(connection: Connection, tenant_id: str, link: dict[str, Any] | None, actor_id: str,
              pc_outlets: set[str]) -> dict[str, Any]:
    """A PC's own way into Drive: the Google account their outlets' folders are shared with,
    and each of those folders with its link."""
    if link is None:
        return {"googleEmail": None, "folders": []}
    shares = _shares(connection, tenant_id)
    folders = []
    for outlet in _outlet_folders(connection, tenant_id, link):
        if str(outlet["outlet_id"]) not in pc_outlets:
            continue
        row = shares.get((outlet["folder_id"], actor_id))
        folders.append({
            "outletId": str(outlet["outlet_id"]), "outletName": outlet["outlet_name"], "dealerName": outlet["dealer_name"],
            "url": f"https://drive.google.com/drive/folders/{outlet['folder_id']}", "shared": _shared(row),
            "problem": row["last_error"] if row and not _shared(row) else None,
        })
    return {"googleEmail": _people(connection, tenant_id).get(actor_id), "folders": folders}


def access_overview(connection: Connection, tenant_id: str, link: dict[str, Any] | None) -> list[dict[str, Any]]:
    """For the administrator: every PC of an outlet that uses Drive, the Google account their
    folders are shared with (none: they have not asked yet), and each folder's state."""
    if link is None:
        return []
    people, shares = _people(connection, tenant_id), _shares(connection, tenant_id)
    out: dict[str, dict[str, Any]] = {}
    for outlet in _outlet_folders(connection, tenant_id, link):
        for pc in outlet["pcs"]:
            row = shares.get((outlet["folder_id"], pc["actor_id"]))
            node = out.setdefault(pc["actor_id"], {"actorId": pc["actor_id"], "name": pc["name"],
                                                   "googleEmail": people.get(pc["actor_id"]), "folders": []})
            node["folders"].append({"outletId": str(outlet["outlet_id"]), "outletName": outlet["outlet_name"],
                                    "dealerName": outlet["dealer_name"], "shared": _shared(row),
                                    "problem": row["last_error"] if row and not _shared(row) else None})
    return sorted(out.values(), key=lambda p: str(p["name"] or p["actorId"]).lower())


# --------------------------------------------------------------------------- finding what is new

class _Places:
    """Where a Drive folder sits in the Project's tree, learnt as it is met."""

    def __init__(self, engine: Engine, tenant_id: str, client: DriveClient) -> None:
        self.engine, self.tenant_id, self.client = engine, tenant_id, client
        self._known: dict[str, dict[str, Any] | None] = {}

    def folder(self, folder_id: str | None, meta: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """The folder's place, or None when it is not in the Project's tree at all."""
        if not folder_id:
            return None
        if folder_id in self._known and meta is None:
            return self._known[folder_id]
        self._known[folder_id] = None  # a loop of parents ends here
        with self.engine.begin() as connection:
            set_tenant_context(connection, self.tenant_id)
            row = _folder(connection, self.tenant_id, folder_id)
        if row is None or (meta is not None and not row["made_by_system"] and row["archived_at_utc"] is None):
            row = self._learn(folder_id, meta, row)
        self._known[folder_id] = row
        return row

    def _learn(self, folder_id: str, meta: dict[str, Any] | None, known: dict[str, Any] | None) -> dict[str, Any] | None:
        if meta is None:
            try:
                meta = self.client.get(folder_id)
            except DriveNotFound:
                return known
        if meta.get("mimeType") != FOLDER_TYPE or meta.get("trashed"):
            return known
        parent = self.folder((meta.get("parents") or [None])[0])
        if parent is None:
            return None
        name = str(meta.get("name") or "")
        created = _when(meta.get("createdTime"))
        base = {"drive_folder_id": folder_id, "parent_folder_id": parent["drive_folder_id"], "folder_name": name,
                "dealer_id": parent["dealer_id"], "outlet_id": parent["outlet_id"],
                "pc_actor_id": parent["pc_actor_id"],
                "folder_date": created.astimezone(IST).date() if created else ist_today()}
        kind = parent["folder_kind"]
        if kind in ("CUSTOMER", "SUB"):
            values = {**base, "folder_kind": "SUB",
                      "customer_folder_id": parent["drive_folder_id"] if kind == "CUSTOMER"
                      else parent["customer_folder_id"],
                      "photo_lane": bool(parent["photo_lane"]) or is_photo_folder(name)}
        elif kind in ("OUTLET", "PC"):
            customer_name, number = parse_customer_folder(name)
            values = {**base, "folder_kind": "CUSTOMER", "customer_name": customer_name, "booking_number": number,
                      "number_key": number_key(number)}
        else:  # under the Project, a dealership or the archive: no outlet to give it to
            return {**base, "folder_kind": "UNPLACED", "customer_folder_id": None, "photo_lane": False}
        with self.engine.begin() as connection:
            set_tenant_context(connection, self.tenant_id)
            return _save_folder(connection, self.tenant_id, **values)


def _set_aside_reason(meta: dict[str, Any], lane: str) -> str | None:
    """Why a file cannot be taken as it is, or None."""
    from audit_core.uc03_p2_vehicle_photos import _CONTENT_TYPES, size_error

    mime = str(meta.get("mimeType") or "").lower()
    size = int(meta.get("size") or 0)
    name = str(meta.get("name") or "file")
    if mime.startswith("application/vnd.google-apps."):
        return "A Google Docs / Sheets file, not an uploaded PDF or image"
    if lane == "PHOTO":
        if mime not in _CONTENT_TYPES:
            return "Only photos (JPEG, PNG, WEBP or HEIC) or PDF files are kept as photos"
        return size_error(name, mime, size)
    if mime not in DOCUMENT_TYPES:
        return "Only PDF, JPEG and PNG files are read"
    if size <= 0:
        return "The file is empty"
    if size > MAX_DOCUMENT_BYTES:
        return "Larger than 50 MB"
    return None


def register_file(engine: Engine, tenant_id: str, places: _Places, meta: dict[str, Any]) -> str | None:
    """A file met in Drive, recorded once per content: NEW when it is to be taken, SET_ASIDE
    with the reason when it cannot be. Returns the status recorded, or None for a file that
    is not in the Project's tree (never recorded) or is already taken."""
    if is_system_file(str(meta.get("name") or "")):
        return None
    parent = places.folder((meta.get("parents") or [None])[0])
    if parent is None or is_system_file(str(parent.get("folder_name") or "")):
        return None
    kind = parent["folder_kind"]
    created = _when(meta.get("createdTime"))
    lane = "PHOTO" if kind == "SUB" and parent["photo_lane"] else "DOCUMENT"
    customer = parent["drive_folder_id"] if kind == "CUSTOMER" else parent.get("customer_folder_id")
    reason = _set_aside_reason(meta, lane)
    if kind in ("UNPLACED", "PROJECT", "DEALER", "ARCHIVE"):
        reason = "Not under an outlet's folder, so it belongs to no outlet"
    values = {
        "t": tenant_id, "id": str(meta["id"]), "md5": str(meta.get("md5Checksum") or ""),
        "name": str(meta.get("name") or "file")[:500], "mime": str(meta.get("mimeType") or "")[:150],
        "size": int(meta.get("size") or 0), "created": created, "modified": _when(meta.get("modifiedTime")),
        "parent": parent["drive_folder_id"], "customer": customer, "dealer": parent["dealer_id"],
        "outlet": parent["outlet_id"], "day": created.astimezone(IST).date() if created else ist_today(),
        "pc": parent["pc_actor_id"], "lane": lane, "status": "SET_ASIDE" if reason else "NEW", "detail": reason,
    }
    owner = _owner(meta)
    values["owner"] = owner
    # A file in the Shared Drive belongs to JBR: it takes no one's own storage (10 Dec 2026).
    values["in_shared_drive"] = bool(meta.get("driveId"))
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        # Whose storage it takes, and that it is in Drive (again), whatever became of it.
        connection.execute(
            text("UPDATE auditcore.p2_drive_files SET owner_email=CASE WHEN :in_shared_drive THEN NULL "
                 "ELSE COALESCE(:owner, owner_email) END, "
                 "gone_from_drive_at_utc=NULL, drive_checked_at_utc=now() "
                 "WHERE tenant_id=:t AND drive_file_id=:id"), values,
        )
        if owner:
            # Whose Google account put it in Drive: that PC's file (two PCs can share an outlet's folder).
            values["pc"] = connection.execute(
                text("SELECT actor_id FROM auditcore.p2_drive_people WHERE tenant_id=:t AND lower(google_email)=:e "
                     "ORDER BY asked_at_utc LIMIT 1"), {"t": tenant_id, "e": owner},
            ).scalar_one_or_none() or values["pc"]
        # An earlier content of the same file that was never taken is no longer the file.
        connection.execute(
            text("UPDATE auditcore.p2_drive_files SET file_status='SET_ASIDE', updated_at_utc=now(), "
                 "detail='Replaced in Drive by a newer version before it was taken' "
                 "WHERE tenant_id=:t AND drive_file_id=:id AND content_md5 <> :md5 AND file_status='NEW' "
                 "AND run_id IS NULL"), values,
        )
        status = connection.execute(
            text(
                """
                INSERT INTO auditcore.p2_drive_files (
                    tenant_id, drive_file_id, content_md5, file_name, mime_type, size_bytes, drive_created_at_utc,
                    drive_modified_at_utc, parent_folder_id, customer_folder_id, dealer_id, outlet_id, upload_date,
                    pc_actor_id, lane, file_status, detail, owner_email, drive_checked_at_utc
                ) VALUES (:t, :id, :md5, :name, :mime, :size, :created, :modified, :parent, :customer, :dealer,
                          :outlet, :day, :pc, :lane, :status, :detail, :owner, now())
                ON CONFLICT (tenant_id, drive_file_id, content_md5) DO UPDATE SET
                    file_name=EXCLUDED.file_name, parent_folder_id=EXCLUDED.parent_folder_id,
                    customer_folder_id=EXCLUDED.customer_folder_id, dealer_id=EXCLUDED.dealer_id,
                    outlet_id=EXCLUDED.outlet_id, pc_actor_id=EXCLUDED.pc_actor_id,
                    lane=EXCLUDED.lane, file_status=EXCLUDED.file_status, detail=EXCLUDED.detail,
                    updated_at_utc=now()
                WHERE auditcore.p2_drive_files.file_status IN ('NEW', 'SET_ASIDE')
                  AND auditcore.p2_drive_files.run_id IS NULL
                RETURNING file_status
                """
            ),
            values,
        ).scalar_one_or_none()
    return status


def _removed(engine: Engine, tenant_id: str, file_id: str) -> None:
    """A file or folder taken out of Drive: what was still waiting is no longer to be taken
    (what was taken stays as it is -- the record and the copy in storage do not depend on Drive).
    The file, or every file of the folder, is noted as gone from Drive: it no longer takes
    anyone's Google storage (2026-11-26)."""
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        connection.execute(
            text("UPDATE auditcore.p2_drive_files SET gone_from_drive_at_utc=now(), updated_at_utc=now() "
                 "WHERE tenant_id=:t AND gone_from_drive_at_utc IS NULL "
                 "AND (drive_file_id=:f OR parent_folder_id=:f OR customer_folder_id=:f)"),
            {"t": tenant_id, "f": file_id},
        )
        connection.execute(
            text("UPDATE auditcore.p2_drive_files SET file_status='SET_ASIDE', updated_at_utc=now(), "
                 "detail='Removed from Drive before it was taken' "
                 "WHERE tenant_id=:t AND drive_file_id=:f AND file_status='NEW' AND run_id IS NULL"),
            {"t": tenant_id, "f": file_id},
        )
        connection.execute(
            text("UPDATE auditcore.p2_drive_folders SET gone_at_utc=now(), updated_at_utc=now() "
                 "WHERE tenant_id=:t AND drive_folder_id=:f AND gone_at_utc IS NULL"),
            {"t": tenant_id, "f": file_id},
        )
        connection.execute(
            text("UPDATE auditcore.p2_drive_connections SET updated_at_utc=now(), "
                 "root_folder_id = NULLIF(root_folder_id, :f), archive_folder_id = NULLIF(archive_folder_id, :f) "
                 "WHERE tenant_id=:t AND :f IN (root_folder_id, archive_folder_id)"), {"t": tenant_id, "f": file_id},
        )


def _meet(engine: Engine, tenant_id: str, places: _Places, meta: dict[str, Any], counts: dict[str, int]) -> None:
    if meta.get("trashed"):
        _removed(engine, tenant_id, str(meta["id"]))
        counts["removed"] += 1
    elif meta.get("mimeType") == FOLDER_TYPE:
        if places.folder(str(meta["id"]), meta) is not None:
            counts["folders"] += 1
    else:
        status = register_file(engine, tenant_id, places, meta)
        if status == "NEW":
            counts["new"] += 1
        elif status == "SET_ASIDE":
            counts["setAside"] += 1


def walk(engine: Engine, tenant_id: str, client: DriveClient, folder_id: str, places: _Places | None = None,
         counts: dict[str, int] | None = None) -> dict[str, int]:
    """Everything under a folder, met one by one (the whole tree, when the change feed has
    to be started again)."""
    places = places or _Places(engine, tenant_id, client)
    counts = counts if counts is not None else {"new": 0, "setAside": 0, "folders": 0, "removed": 0}
    pending = [folder_id]
    while pending:
        for meta in client.children(pending.pop()):
            _meet(engine, tenant_id, places, meta, counts)
            if meta.get("mimeType") == FOLDER_TYPE:
                pending.append(str(meta["id"]))
    return counts


def sync(engine: Engine, tenant_id: str, client: DriveClient, link: dict[str, Any]) -> dict[str, int]:
    """What came into the Project's Drive since the last look (see the module's note)."""
    counts = {"new": 0, "setAside": 0, "folders": 0, "removed": 0}
    places = _Places(engine, tenant_id, client)
    token = link.get("changes_token")
    changes: list[dict[str, Any]] | None = None
    if token:
        try:
            changes, token = client.changes(str(token))
        except DriveAuthorizationLost:
            raise
        except DriveError as exc:
            logger.warning("p2_drive_changes_restarted", tenant_id=tenant_id, error=str(exc))
    if changes is None:
        # No place to read from (first look, or Google no longer has it): take a new place
        # first, then meet the whole tree once, so nothing put in meanwhile is missed.
        token = client.start_page_token()
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            root = (_connection_row(connection, tenant_id) or {}).get("root_folder_id")
        if root:
            walk(engine, tenant_id, client, str(root), places, counts)
    else:
        for change in changes:
            meta = change.get("file")
            if change.get("removed") or meta is None:
                _removed(engine, tenant_id, str(change.get("fileId")))
                counts["removed"] += 1
            else:
                _meet(engine, tenant_id, places, meta, counts)
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        connection.execute(
            text("UPDATE auditcore.p2_drive_connections SET changes_token=:c, last_synced_at_utc=now(), "
                 "last_error=NULL, updated_at_utc=now() WHERE tenant_id=:t"), {"c": token, "t": tenant_id},
        )
    return counts


# --------------------------------------------------------------------------- whose journey a folder is

def _journey(connection: Connection, tenant_id: str, journey_id: Any) -> dict[str, Any] | None:
    """A journey that is still there: its reference and whether it is closed."""
    if not journey_id:
        return None
    from audit_core.uc03_p2_same_file import _identities

    me = _identities(connection, tenant_id=tenant_id, journey_ids=[UUID(str(journey_id))]).get(UUID(str(journey_id)))
    if me is None:
        return None
    return {"journey_id": me.journey_id, "journey_reference": me.reference, "closed": me.closed}


def _kept_after_deletion(connection: Connection, tenant_id: str, journey_id: Any) -> dict[str, Any] | None:
    """The folder's journey was deleted as a copy of another booking -- joined by a bulk
    upload, a duplicate booking, the same file uploaded again: the booking its pages went to
    (``kept_journey_id``), followed as far as one still there. 20 Nov 2026: Sabita Sahoo's and
    Sarat Chandra Mohanty's photos waited on journeys joined to their bookings on 17 Nov."""
    if not journey_id:
        return None
    from audit_core.uc03_p2_bulk_upload import _earlier_join

    seen: set[str] = set()
    current: Any = journey_id
    for _ in range(5):
        seen.add(str(current))
        kept = connection.execute(
            text("SELECT kept_journey_id FROM auditcore.p2_journey_deletions WHERE tenant_id=:t AND journey_id=:j "
                 "AND kept_journey_id IS NOT NULL ORDER BY requested_at_utc DESC LIMIT 1"),
            {"t": tenant_id, "j": current},
        ).scalar_one_or_none()
        if kept is None:
            joined = _earlier_join(connection, tenant_id, UUID(str(current)))
            kept = joined["kept_journey_id"] if joined else None
        if kept is None or str(kept) in seen:
            return None
        found = _journey(connection, tenant_id, kept)
        if found is not None:
            return found
        current = kept
    return None


def journey_for_folder(connection: Connection, tenant_id: str, folder: dict[str, Any] | None) -> dict[str, Any] | None:
    """The journey a customer's folder is, known before anything is read (see the module's
    note), with ``closed``; None when its files are to be read on a journey of their own. A
    journey found by the folder's number is kept on the folder."""
    if folder is None:
        return None
    own = _journey(connection, tenant_id, folder["journey_id"])
    if own is not None:
        return own
    kept = _kept_after_deletion(connection, tenant_id, folder["journey_id"])
    if kept is not None:
        connection.execute(
            text("UPDATE auditcore.p2_drive_folders SET journey_id=:j, updated_at_utc=now() "
                 "WHERE tenant_id=:t AND drive_folder_id=:f"),
            {"j": kept["journey_id"], "t": tenant_id, "f": folder["drive_folder_id"]},
        )
        return kept
    key, outlet_id = folder["number_key"], folder["outlet_id"]
    if not key or not outlet_id:
        return None
    # Another customer's folder carries the same number: it names no one booking (2026-12-05).
    if number_in_doubt(connection, tenant_id, folder):
        return None
    from audit_core.uc03_p2_same_file import _identities, numbers_meet

    ids = {UUID(str(j)) for j in connection.execute(
        text("SELECT DISTINCT journey_id FROM auditcore.p2_drive_folders WHERE tenant_id=:t AND outlet_id=:o "
             "AND folder_kind='CUSTOMER' AND number_key=:k AND journey_id IS NOT NULL AND drive_folder_id <> :f"),
        {"t": tenant_id, "o": outlet_id, "k": key, "f": folder["drive_folder_id"]},
    ).scalars().all()}
    siblings = set(ids)
    digits = max((run for run in key.split("-") if run.isdigit()), key=len, default="")
    mobile = mobile_of(folder["booking_number"])
    if digits:
        ids |= {UUID(str(j)) for j in connection.execute(
            text(
                """
                SELECT DISTINCT f.journey_id
                FROM auditcore.journey_document_extracted_fields f
                JOIN auditcore.journeys j ON j.tenant_id=f.tenant_id AND j.journey_id=f.journey_id
                WHERE f.tenant_id=:t AND j.outlet_id=:o AND f.field_key IN ('booking_reference_number', 'customer_phone')
                  AND regexp_replace(COALESCE(f.effective_value #>> '{}', ''), '[^0-9]', '', 'g') LIKE :digits
                """
            ),
            {"t": tenant_id, "o": outlet_id, "digits": f"%{digits}%"},
        ).scalars().all()}
    found = [
        o for o in _identities(connection, tenant_id=tenant_id, journey_ids=list(ids)).values()
        if str(o.outlet_id) == str(outlet_id)
        and (o.journey_id in siblings or numbers_meet({key}, o.booking_refs) or (mobile is not None and o.mobile == mobile))
        and not names_differ(folder["customer_name"], o.name)
    ]
    # One open journey is the customer's; with none open, one closed journey is (its files are held).
    for group in ([o for o in found if not o.closed], [o for o in found if o.closed]):
        if len(group) == 1:
            connection.execute(
                text("UPDATE auditcore.p2_drive_folders SET journey_id=:j, updated_at_utc=now() "
                     "WHERE tenant_id=:t AND drive_folder_id=:f"),
                {"j": group[0].journey_id, "t": tenant_id, "f": folder["drive_folder_id"]},
            )
            return {"journey_id": group[0].journey_id, "journey_reference": group[0].reference,
                    "closed": group[0].closed}
        if group:
            return None
    return None


def _closed_reason(journey: dict[str, Any]) -> str:
    return (f"The customer's journey {journey['journey_reference']} is closed: not taken. "
            "The Team Lead decides what to do with it")


# --------------------------------------------------------------------------- a run

def request_run(
    connection: Connection, *, tenant_id: str, trigger: str, actor_id: str, role: str | None = None,
    name: str | None = None, dealer_id: Any = None, outlet_id: Any = None, upload_date: date | None = None,
    mode: str = "NOW",
) -> dict[str, Any]:
    """A run asked for, and the worker job that does it."""
    from audit_core.uc03_p2_bulk_upload import request_job

    run = connection.execute(
        text(
            """
            INSERT INTO auditcore.p2_drive_runs (tenant_id, run_trigger, run_mode, requested_by_actor_id,
                requested_by_role, requested_by_name, dealer_id, outlet_id, upload_date)
            VALUES (:t, :trigger, :mode, :actor, :role, :name, :dealer, :outlet, :day) RETURNING *
            """
        ),
        {"t": tenant_id, "trigger": trigger, "mode": mode, "actor": actor_id[:200], "role": role,
         "name": (name or "").strip()[:300] or None, "dealer": dealer_id, "outlet": outlet_id, "day": upload_date},
    ).mappings().one()
    request_job(connection, kind=JOB_RUN, tenant_id=tenant_id, bulk_id=run["run_id"], by=actor_id)
    return dict(run)


def _set_run(engine: Engine, tenant_id: str, run_id: Any, **values: Any) -> None:
    if "summary" in values:
        values["summary"] = json.dumps(values["summary"], default=str)
    sets = ", ".join(f"{k}=CAST(:{k} AS jsonb)" if k == "summary" else f"{k}=:{k}" for k in values)
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        connection.execute(
            text(f"UPDATE auditcore.p2_drive_runs SET {sets}, updated_at_utc=now() WHERE tenant_id=:t AND run_id=:r"),
            {**values, "t": tenant_id, "r": run_id},
        )


def _set_file(connection: Connection, tenant_id: str, file_row_id: Any, **values: Any) -> None:
    sets = ", ".join(f"{k}=:{k}" for k in values)
    connection.execute(
        text(f"UPDATE auditcore.p2_drive_files SET {sets}, updated_at_utc=now() "
             "WHERE tenant_id=:t AND file_row_id=:f"), {**values, "t": tenant_id, "f": file_row_id},
    )


def _fail_file(engine: Engine, tenant_id: str, file: dict[str, Any], exc: Exception) -> None:
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        _set_file(connection, tenant_id, file["file_row_id"], file_status="FAILED",
                  detail=f"{type(exc).__name__}: {exc}"[:500])


def _claim(engine: Engine, tenant_id: str, run: dict[str, Any]) -> list[dict[str, Any]]:
    """The waiting files of the run's outlet(s) and day of upload, taken for this run only (a
    file a run left behind long ago is free again)."""
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        chosen = (_connection_row(connection, tenant_id) or {}).get("outlet_ids")
        connection.execute(
            text(
                """
                UPDATE auditcore.p2_drive_files f SET run_id=NULL, updated_at_utc=now()
                WHERE f.tenant_id=:t AND f.file_status='NEW' AND f.run_id IS NOT NULL AND f.run_id <> :r
                  AND NOT EXISTS (SELECT 1 FROM auditcore.p2_drive_runs r
                                  WHERE r.tenant_id=f.tenant_id AND r.run_id=f.run_id
                                    AND r.run_status IN ('REQUESTED', 'RUNNING') AND r.requested_at_utc > :stale)
                """
            ),
            {"t": tenant_id, "r": run["run_id"], "stale": datetime.now(UTC) - _STALE_CLAIM},
        )
        rows = connection.execute(
            text(
                """
                UPDATE auditcore.p2_drive_files SET run_id=:r, updated_at_utc=now()
                WHERE tenant_id=:t AND file_status='NEW' AND (run_id IS NULL OR run_id=:r) AND outlet_id IS NOT NULL
                  AND (CAST(:outlet AS uuid) IS NULL OR outlet_id=CAST(:outlet AS uuid))
                  AND (CAST(:dealer AS uuid) IS NULL OR dealer_id=CAST(:dealer AS uuid))
                  AND (CAST(:day AS date) IS NULL OR upload_date=CAST(:day AS date))
                  AND (CAST(:only AS uuid[]) IS NULL OR outlet_id = ANY(CAST(:only AS uuid[])))
                RETURNING *
                """
            ),
            {"t": tenant_id, "r": run["run_id"], "outlet": run["outlet_id"], "dealer": run["dealer_id"],
             "day": run["upload_date"],
             # The daily run is for the outlets the Project uses Drive for; a run someone asks for is theirs.
             "only": [str(o) for o in chosen] if run["run_trigger"] == "END_OF_DAY" and chosen is not None else None},
        ).mappings().all()
    return sorted((dict(r) for r in rows), key=lambda r: (str(r["outlet_id"]), str(r["customer_folder_id"]),
                                                          r["file_name"]))


def _storage_key(connection: Connection, tenant_id: str, outlet: dict[str, Any], file: dict[str, Any],
                 folder_name: str | None) -> str:
    """dealership / outlet / day of upload / customer's folder / the file's own name (a second
    file of that name there gets " (2)")."""
    from audit_core.uc03_p2_bulk_upload import numbered

    base = (f"p2-bulk/{safe_part(tenant_id, fallback='tenant')}/{safe_part(outlet['dealer_name'], fallback='dealership')}/"
            f"{safe_part(outlet['outlet_name'], fallback='outlet')}/{file['upload_date']:%Y-%m-%d}/"
            f"{_plain(folder_name, 'no-folder')}")
    name = _plain(file["file_name"], "document")
    key, n = f"{base}/{name}", 1
    while connection.execute(
        text("SELECT 1 FROM auditcore.p2_bulk_files WHERE tenant_id=:t AND object_key=:k"), {"t": tenant_id, "k": key},
    ).first() is not None:
        n += 1
        key = f"{base}/{numbered(name, n)}"
    return key


# Other customer folders of the outlet filed under this folder's number, with their customer names:
# in Drive, or removed from it after files were taken from it (5 Dec 2026, ADI-SJ-261204-005: one
# of the two folders was removed after its file was read; the other folder's number was then
# taken as sound again). An empty folder removed is no customer's.
_SAME_NUMBER_FOLDERS_SQL = """
    SELECT f.drive_folder_id, f.customer_name FROM auditcore.p2_drive_folders f
    WHERE f.tenant_id=:t AND f.outlet_id=:o AND f.folder_kind='CUSTOMER' AND f.number_key=:k
      AND f.drive_folder_id <> :f
      AND (f.gone_at_utc IS NULL
           OR EXISTS (SELECT 1 FROM auditcore.p2_drive_files d WHERE d.tenant_id=f.tenant_id
                      AND d.customer_folder_id=f.drive_folder_id AND d.file_status='TAKEN'))
"""
# The customers the dealership's own register (the DMS dumps) gives under a booking number.
_REGISTER_NAMES_SQL = """
    SELECT DISTINCT r.customer_name FROM auditcore.p2_dms_dump_rows r
    WHERE r.tenant_id=:t AND r.dealer_id=:d AND r.customer_name IS NOT NULL
      AND regexp_replace(COALESCE(r.booking_number, ''), '[^0-9]', '', 'g') = :digits
"""


def _names_share(left: Any, right: Any) -> bool:
    """Two names with a word of three letters or more in common: may be one person."""
    def words(value: Any) -> set[str]:
        return {w for w in re.sub(r"[^a-z]+", " ", str(value or "").lower()).split() if len(w) >= 3}

    return bool(words(left) & words(right))


def number_in_doubt(connection: Connection, tenant_id: str, folder: dict[str, Any] | None) -> bool:
    """The folder's number names no one booking: another customer folder of the outlet is filed
    under it with another customer's name (``names_differ``). One of the two numbers was typed
    wrong; the number then joins neither folder to the other.

    5 Dec 2026, ADI-SJ-261204-005: two customer folders of one outlet and day, each named with
    its customer and the same booking number. The register gives that number to the first
    customer; the second customer's own booking has another number. Grouped by the number alone,
    both delivery files were read on one booking (55 documents), which a Reviewer deleted."""
    if folder is None or not folder.get("number_key") or not folder.get("outlet_id"):
        return False
    others = connection.execute(
        text(_SAME_NUMBER_FOLDERS_SQL),
        {"t": tenant_id, "o": folder["outlet_id"], "k": folder["number_key"], "f": folder["drive_folder_id"]},
    ).mappings().all()
    return any(names_differ(folder.get("customer_name"), other["customer_name"]) for other in others)


def folder_number(connection: Connection, tenant_id: str, folder: dict[str, Any] | None) -> str | None:
    """The number the folder's files are filed under. When it is in doubt (``number_in_doubt``),
    only if the dealership's register gives that number to this folder's customer; else none --
    the papers' own booking number decides."""
    if folder is None or not folder.get("booking_number"):
        return None
    if not number_in_doubt(connection, tenant_id, folder):
        return str(folder["booking_number"])
    digits = max(re.findall(r"[0-9]+", str(folder["booking_number"])), key=len, default="")
    if not digits or not folder.get("dealer_id"):
        return None
    names = connection.execute(
        text(_REGISTER_NAMES_SQL), {"t": tenant_id, "d": folder["dealer_id"], "digits": digits},
    ).scalars().all()
    customer = folder.get("customer_name")
    return str(folder["booking_number"]) if any(
        _names_share(customer, name) and not names_differ(customer, name) for name in names) else None


def _group_key(file: dict[str, Any], folder: dict[str, Any] | None, *, in_doubt: bool = False) -> str | None:
    """Files read together: a customer's folder -- and another folder of the outlet with the
    same number, which is the same customer's, unless that number is in doubt (another
    customer's folder carries it too: ``number_in_doubt``). A file in no customer's folder is
    grouped by its name, as the web's bulk upload groups it."""
    if folder is None:
        return None
    if folder["number_key"] and not in_doubt:
        return f"drive:{file['outlet_id']}:{folder['number_key']}"[:300]
    return f"drive:{folder['drive_folder_id']}"


def _take_documents(engine: Engine, tenant_id: str, run: dict[str, Any], client: DriveClient,
                    outlet: dict[str, Any], pc: dict[str, Any], files: list[dict[str, Any]]) -> dict[str, int]:
    """The outlet's waiting documents of one PC: a bulk upload, submitted for them."""
    from audit_core.uc03_p2_bulk_upload import bulk_folder
    from audit_core.uc03_p2_storage import get_p2_document_storage

    storage = get_p2_document_storage()
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        bulk = dict(connection.execute(
            text(
                """
                INSERT INTO auditcore.p2_bulk_uploads (tenant_id, dealer_id, outlet_id, uploaded_by_actor_id,
                    uploaded_by_name, folder, status, source, drive_run_id)
                VALUES (:t, :d, :o, :a, :n, :f, 'SUBMITTED', 'DRIVE', :run) RETURNING *
                """
            ),
            {"t": tenant_id, "d": outlet["dealer_id"], "o": outlet["outlet_id"], "a": pc["actor_id"],
             "n": pc["name"], "f": bulk_folder(tenant_id, outlet["dealer_name"], outlet["outlet_name"]),
             "run": run["run_id"]},
        ).mappings().one())
    out = {"taken": 0, "held": 0, "failed": 0}
    for file in files:
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                folder = _folder(connection, tenant_id, file["customer_folder_id"]) if file["customer_folder_id"] else None
                journey = journey_for_folder(connection, tenant_id, folder)
                if journey is not None and journey["closed"]:
                    _set_file(connection, tenant_id, file["file_row_id"], file_status="SET_ASIDE",
                              journey_id=journey["journey_id"], detail=_closed_reason(journey))
                    out["held"] += 1
                    continue
                key = _storage_key(connection, tenant_id, outlet, file, folder["folder_name"] if folder else None)
                in_doubt = number_in_doubt(connection, tenant_id, folder)
                filed_number = folder_number(connection, tenant_id, folder)
            payload = client.download(str(file["drive_file_id"]))
            # Only once the file is in storage is anything else done with it (2026-11-02).
            storage.put_object(key, payload, content_type=str(file["mime_type"]))
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                bulk_file_id = connection.execute(
                    text(
                        """
                        INSERT INTO auditcore.p2_bulk_files (tenant_id, bulk_id, original_filename, content_type,
                            size_bytes, object_key, upload_status, group_key, target_journey_id, booking_number)
                        VALUES (:t, :b, :name, :ct, :size, :k, 'UPLOADED', :g, :target, :number) RETURNING file_id
                        """
                    ),
                    {"t": tenant_id, "b": bulk["bulk_id"], "name": _plain(file["file_name"], "document"),
                     "ct": str(file["mime_type"]).lower(), "size": len(payload), "k": key,
                     "g": _group_key(file, folder, in_doubt=in_doubt),
                     "target": journey["journey_id"] if journey else None, "number": filed_number},
                ).scalar_one()
                _set_file(connection, tenant_id, file["file_row_id"], file_status="TAKEN", object_key=key,
                          sha256=hashlib.sha256(payload).hexdigest(), bulk_id=bulk["bulk_id"],
                          bulk_file_id=bulk_file_id, pc_actor_id=pc["actor_id"], taken_at_utc=datetime.now(UTC),
                          detail=None)
            out["taken"] += 1
        except Exception as exc:
            logger.warning("p2_drive_file_failed", tenant_id=tenant_id, file=str(file["drive_file_id"]), exc_info=True)
            out["failed"] += 1
            _fail_file(engine, tenant_id, file, exc)
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        submit_bulk(connection, tenant_id, bulk["bulk_id"])
    return out


def submit_bulk(connection: Connection, tenant_id: str, bulk_id: Any) -> int | None:
    """Submit a Drive bulk upload for reading: its file count is what was put into it (counted,
    not carried in memory, so a run stopped half-way is submitted whole), and the reading job is
    asked for. Once only: a bulk already submitted is left as it is (None)."""
    from audit_core.uc03_p2_bulk_upload import JOB_UPLOAD, request_job

    n = connection.execute(
        text(
            """
            UPDATE auditcore.p2_bulk_uploads u
               SET file_count = c.n, submitted_at_utc = now(), updated_at_utc = now(),
                   status = CASE WHEN c.n > 0 THEN u.status ELSE 'FAILED' END
              FROM (SELECT count(*) AS n FROM auditcore.p2_bulk_files
                     WHERE tenant_id=:t AND bulk_id=:b) c
             WHERE u.tenant_id=:t AND u.bulk_id=:b AND u.submitted_at_utc IS NULL
            RETURNING c.n
            """
        ),
        {"t": tenant_id, "b": bulk_id},
    ).scalar_one_or_none()
    if n:
        request_job(connection, kind=JOB_UPLOAD, tenant_id=tenant_id, bulk_id=bulk_id, by=SYSTEM_ACTOR)
    return n


def read_lonely_photos(engine: Engine, tenant_id: str, *, older_than: timedelta = _LONELY_AFTER) -> int:
    """Every file put in Drive is read (product owner 2026-11-20). A file in a customer's
    photos folder waits for the journey its documents make -- but when the folder has no
    documents at all, nothing ever makes one (16 Nov: "Ayush Mudgal Booking .pdf" put in
    Photos_other_docs, waiting for good). Past its day, such a file is read as a document."""
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        rows = connection.execute(
            text(
                """
                UPDATE auditcore.p2_drive_files f
                   SET lane='DOCUMENT', file_status='NEW', run_id=NULL, updated_at_utc=now(),
                       detail='In the photos folder of a customer folder with no documents: read as a document'
                 WHERE f.tenant_id=:t AND f.lane='PHOTO' AND f.file_status='WAITING'
                   AND f.customer_folder_id IS NOT NULL AND f.journey_id IS NULL
                   AND lower(f.mime_type) = ANY(:types) AND COALESCE(f.size_bytes, 0) <= :max
                   AND f.seen_at_utc < :before
                   AND NOT EXISTS (SELECT 1 FROM auditcore.p2_drive_files d
                                    WHERE d.tenant_id=f.tenant_id AND d.customer_folder_id=f.customer_folder_id
                                      AND d.lane='DOCUMENT')
                RETURNING f.file_name
                """
            ),
            {"t": tenant_id, "types": sorted(DOCUMENT_TYPES), "max": MAX_DOCUMENT_BYTES,
             "before": datetime.now(UTC) - older_than},
        ).scalars().all()
    if rows:
        logger.warning("p2_drive_lonely_photos_read_as_documents", tenant_id=tenant_id, files=list(rows))
    return len(rows)


def submit_left_behind(engine: Engine, tenant_id: str, *, run_id: Any = None,
                       quiet: timedelta = _ORPHAN_QUIET) -> int:
    """Drive bulk uploads a stopped run took files into but never submitted, submitted now.
    With ``run_id`` (the run starting again): its own, at once -- its earlier attempt is over.
    Without (the clock): any whose last file went in more than ``quiet`` ago, so a run that
    never starts again (closed by hand, failed) does not lose its files either."""
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        left = connection.execute(
            text(
                """
                SELECT u.bulk_id FROM auditcore.p2_bulk_uploads u
                WHERE u.tenant_id=:t AND u.source='DRIVE' AND u.submitted_at_utc IS NULL
                  AND u.status IN ('OPEN', 'SUBMITTED')
                  AND (CAST(:run AS uuid) IS NOT NULL AND u.drive_run_id = CAST(:run AS uuid)
                       OR CAST(:run AS uuid) IS NULL
                          AND COALESCE((SELECT max(f.created_at_utc) FROM auditcore.p2_bulk_files f
                                         WHERE f.tenant_id=u.tenant_id AND f.bulk_id=u.bulk_id),
                                       u.created_at_utc) < :before
                          -- never the bulk of a run whose job is still alive (heartbeat beating)
                          AND NOT EXISTS (SELECT 1 FROM auditcore.p2_worker_jobs w
                                          WHERE w.job_kind='DRIVE_RUN' AND w.status='RUNNING'
                                            AND w.tag = u.tenant_id || ':' || CAST(u.drive_run_id AS varchar)
                                            AND COALESCE(w.heartbeat_at_utc, w.started_at_utc) > now() - interval '5 minutes'
                                            AND w.started_at_utc > now() - interval '6 hours'))
                ORDER BY u.created_at_utc
                """
            ),
            {"t": tenant_id, "run": str(run_id) if run_id else None, "before": datetime.now(UTC) - quiet},
        ).scalars().all()
        done = 0
        for bulk_id in left:
            n = submit_bulk(connection, tenant_id, bulk_id)
            if n is not None:
                done += 1
                logger.warning("p2_drive_bulk_left_behind_submitted", tenant_id=tenant_id, bulk_id=str(bulk_id),
                               run_id=str(run_id) if run_id else None, files=n)
    return done


def _attach_photo(engine: Engine, tenant_id: str, client: DriveClient, file: dict[str, Any],
                  journey: dict[str, Any], actor_id: str) -> str:
    """A photo (or other paper) of the customer's folder, kept on the journey as the PC's
    own photo upload is; not read. Returns TAKEN, or SET_ASIDE when the journey is full."""
    from audit_core.uc03_p2_runtime import note_facts_changed, record_activity
    from audit_core.uc03_p2_storage import get_p2_document_storage
    from audit_core.uc03_p2_vehicle_photos import (
        MAX_PDFS_PER_JOURNEY,
        MAX_PHOTOS_PER_JOURNEY,
        PDF_TYPE,
        _active_count,
        _active_pdf_count,
        object_key_for,
        pdf_limit_error,
    )

    mime = str(file["mime_type"]).lower()
    client_upload_id = f"drive-{file['drive_file_id']}"[:128]
    key = object_key_for(tenant_id, journey["journey_id"], client_upload_id, mime)
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        # The same photo on the booking already -- uploaded in the app while this one waited in Drive
        # (5 Dec 2026, ADI-SJ-261124-012): the same name and size. Recorded as taken, not added again.
        same = connection.execute(
            text("SELECT photo_id FROM auditcore.delivery_vehicle_photos WHERE tenant_id=:t AND journey_id=:j "
                 "AND deleted_at_utc IS NULL AND original_filename=:name AND size_bytes=:size LIMIT 1"),
            {"t": tenant_id, "j": journey["journey_id"], "name": str(file["file_name"])[:255],
             "size": int(file["size_bytes"] or -1)},
        ).scalar_one_or_none()
        if same is not None:
            _set_file(connection, tenant_id, file["file_row_id"], file_status="TAKEN", photo_id=same,
                      journey_id=journey["journey_id"], pc_actor_id=actor_id, taken_at_utc=datetime.now(UTC),
                      detail="The same photo is on the booking already")
            return "TAKEN"
        full = None
        if _active_count(connection, tenant_id=tenant_id, journey_id=journey["journey_id"]) >= MAX_PHOTOS_PER_JOURNEY:
            full = f"At most {MAX_PHOTOS_PER_JOURNEY} photos are kept per booking"
        elif mime == PDF_TYPE:
            pdfs = _active_pdf_count(connection, tenant_id=tenant_id, journey_id=journey["journey_id"])
            if pdfs >= MAX_PDFS_PER_JOURNEY:
                full = pdf_limit_error(pdfs)
        if full:
            _set_file(connection, tenant_id, file["file_row_id"], file_status="SET_ASIDE", detail=full,
                      journey_id=journey["journey_id"])
            return "SET_ASIDE"
    payload = client.download(str(file["drive_file_id"]))
    get_p2_document_storage().put_object(key, payload, content_type=mime)
    correlation = f"p2-drive:{file['file_row_id']}"
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        photo_id = connection.execute(
            text(
                """
                INSERT INTO auditcore.delivery_vehicle_photos (tenant_id, journey_id, object_key, original_filename,
                    content_type, size_bytes, uploaded_by_actor_id, client_upload_id, view_code, capture_source)
                VALUES (:t, :j, :key, :name, :type, :size, :actor, :client, 'OTHER', 'P2')
                ON CONFLICT (tenant_id, journey_id, client_upload_id) WHERE client_upload_id IS NOT NULL DO NOTHING
                RETURNING photo_id
                """
            ),
            {"t": tenant_id, "j": journey["journey_id"], "key": key, "name": str(file["file_name"])[:255],
             "type": mime, "size": len(payload), "actor": actor_id, "client": client_upload_id},
        ).scalar_one_or_none()
        if photo_id is not None:
            record_activity(
                connection, tenant_id=tenant_id, journey_id=journey["journey_id"], event_type="VEHICLE_PHOTO_ADDED",
                subject_type="VEHICLE_PHOTO", subject_id=str(photo_id),
                details={"filename": file["file_name"], "viewCode": "OTHER", "by": "DRIVE"}, correlation_id=correlation,
            )
            note_facts_changed(connection, tenant_id=tenant_id, journey_id=journey["journey_id"],
                               reason="VEHICLE_PHOTO_ADDED", correlation_id=correlation)
        _set_file(connection, tenant_id, file["file_row_id"], file_status="TAKEN", object_key=key,
                  sha256=hashlib.sha256(payload).hexdigest(), photo_id=photo_id, journey_id=journey["journey_id"],
                  pc_actor_id=actor_id, taken_at_utc=datetime.now(UTC), detail=None)
    return "TAKEN"


def _photo(engine: Engine, tenant_id: str, client: DriveClient, file: dict[str, Any], actor_id: str) -> str:
    """A photo of a customer's folder: kept on the folder's journey now, held when that
    journey is closed, or left waiting for the journey to be known. Returns what it did."""
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        folder = _folder(connection, tenant_id, file["customer_folder_id"]) if file["customer_folder_id"] else None
        journey = journey_for_folder(connection, tenant_id, folder)
        if journey is None:
            _set_file(connection, tenant_id, file["file_row_id"], file_status="WAITING", pc_actor_id=actor_id,
                      detail="Waits for the customer's documents: kept on the journey once it is known")
            return "WAITING"
        if journey["closed"]:
            _set_file(connection, tenant_id, file["file_row_id"], file_status="SET_ASIDE",
                      journey_id=journey["journey_id"], detail=_closed_reason(journey))
            return "HELD"
    return _attach_photo(engine, tenant_id, client, file, journey, actor_id)


def run_drive_intake(engine: Engine, tag: str, tenant_ids: list[str] | None = None) -> dict[str, Any]:
    """DRIVE_RUN: look at Drive, then take every waiting file the run is for. Idempotent: a
    file already taken is not taken again."""
    tenant_id, _, raw = (tag or "").partition(":")
    run_id = UUID(raw.strip())
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        run = connection.execute(
            text("UPDATE auditcore.p2_drive_runs SET run_status='RUNNING', started_at_utc=COALESCE(started_at_utc, now()), "
                 "updated_at_utc=now() WHERE tenant_id=:t AND run_id=:r AND run_status IN ('REQUESTED', 'RUNNING') "
                 "RETURNING *"), {"t": tenant_id, "r": run_id},
        ).mappings().one_or_none()
        if run is None:
            return {"runId": str(run_id), "skipped": "not waiting"}
        run = dict(run)
        outlets = {str(o["outlet_id"]): o for o in outlets_with_pcs(connection, tenant_id)}
    try:
        linked = connected_client(engine, tenant_id)
        if linked is None:
            raise RuntimeError("The Project's Google Drive is not connected")
        client, link = linked
        ensure_tree(engine, tenant_id, client)
        # Drive is looked at only in a run (product owner 2026-11-13: "we don't need 5 mins
        # timer ... either on demand or only at specified time"): the sharing follows the
        # PCs' mapping here, and what came into Drive is recorded here.
        ensure_shares(engine, tenant_id, client)
        found = sync(engine, tenant_id, client, link)
        try:
            # whose storage each file takes, and the PCs' files still in Drive (details only)
            found["checked"] = check_files(engine, tenant_id, client, limit=_CHECK_IN_A_RUN)
        except DriveAuthorizationLost:
            raise
        except Exception:
            logger.warning("p2_drive_files_check_failed", tenant_id=tenant_id, exc_info=True)
    except Exception as exc:
        _set_run(engine, tenant_id, run_id, run_status="FAILED", finished_at_utc=datetime.now(UTC),
                 detail=f"{type(exc).__name__}: {exc}"[:1000])
        _note_connection(engine, tenant_id, error=str(exc), lost=isinstance(exc, DriveAuthorizationLost))
        raise
    # A run started again after the worker was stopped (a deploy) first submits what its
    # earlier attempt took: those files are TAKEN, so the claim below no longer sees them.
    submit_left_behind(engine, tenant_id, run_id=run_id)
    read_lonely_photos(engine, tenant_id)
    files = _claim(engine, tenant_id, run)
    submitter = run["requested_by_actor_id"] if run["run_trigger"] == "PC_SUBMIT" else None
    documents: dict[tuple[str, str], list[dict[str, Any]]] = {}
    counts = {"documents": 0, "photos": 0, "photosWaiting": 0, "held": 0, "failed": 0, "noPc": 0}
    for file in files:
        outlet = outlets.get(str(file["outlet_id"]))
        pc = attributed_pc(outlet, file["pc_actor_id"], submitter)
        if outlet is None or pc is None:
            counts["noPc"] += 1
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                _set_file(connection, tenant_id, file["file_row_id"], run_id=None,
                          detail="The outlet has no PC mapped: it waits until one is")
            continue
        if file["lane"] == "DOCUMENT":
            documents.setdefault((str(file["outlet_id"]), pc["actor_id"]), []).append(file)
            continue
        try:
            did = _photo(engine, tenant_id, client, file, pc["actor_id"])
            counts[{"TAKEN": "photos", "WAITING": "photosWaiting", "HELD": "held"}.get(did, "failed")] += 1
        except Exception as exc:
            logger.warning("p2_drive_file_failed", tenant_id=tenant_id, file=str(file["drive_file_id"]), exc_info=True)
            counts["failed"] += 1
            _fail_file(engine, tenant_id, file, exc)
    for (outlet_id, actor_id), group in documents.items():
        outlet = outlets[outlet_id]
        pc = next(p for p in outlet["pcs"] if p["actor_id"] == actor_id)
        did = _take_documents(engine, tenant_id, run, client, outlet, pc, group)
        counts["documents"] += did["taken"]
        counts["held"] += did["held"]
        counts["failed"] += did["failed"]
    _set_run(engine, tenant_id, run_id, run_status="READING", summary={"found": found, "taken": counts})
    settle(engine, tenant_id, client)
    try:
        handed = hand_over(engine, tenant_id, client)
        if handed["handedOver"] or handed["failed"] or handed["lost"]:
            logger.info("p2_drive_handed_over", tenant_id=tenant_id, **handed)
    except DriveAuthorizationLost:
        raise
    except Exception:
        logger.warning("p2_drive_handover_round_failed", tenant_id=tenant_id, exc_info=True)
    result = {"runId": str(run_id), "found": found, **counts}
    if run["run_trigger"] == "END_OF_DAY":
        # Once a day, with the daily run: the folders of journeys closed long enough go to
        # the Archive folder (nothing is deleted).
        try:
            result["archive"] = archive_closed(engine, tenant_id, client)
        except Exception:
            logger.warning("p2_drive_archive_failed", tenant_id=tenant_id, exc_info=True)
    logger.info("p2_drive_run_taken", tenant_id=tenant_id, **result)
    return result


# --------------------------------------------------------------------------- after the reading

def settle(engine: Engine, tenant_id: str, client: DriveClient | None = None, *,
           open_drive: bool = True) -> dict[str, int]:
    """What the bulk upload decided, brought back to the record: a customer's folder learns
    the journey its files went to; photos that waited for it are added; a run whose files
    are all settled is done. ``open_drive=False`` (the worker's clock): only Verigence's own
    records -- photos that wait are added at the next run."""
    done = {"folders": 0, "photos": 0, "runs": 0}
    left_behind = submit_left_behind(engine, tenant_id)
    if left_behind:
        done["leftBehind"] = left_behind
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        placed = connection.execute(
            text(
                """
                UPDATE auditcore.p2_drive_files f SET journey_id=b.placed_journey_id, updated_at_utc=now()
                FROM auditcore.p2_bulk_files b
                WHERE f.tenant_id=:t AND b.tenant_id=f.tenant_id AND b.file_id=f.bulk_file_id
                  AND b.outcome = ANY(:placed) AND b.placed_journey_id IS NOT NULL
                  AND f.journey_id IS DISTINCT FROM b.placed_journey_id
                RETURNING f.customer_folder_id, b.placed_journey_id
                """
            ),
            {"t": tenant_id, "placed": list(_PLACED_BULK)},
        ).mappings().all()
        for row in placed:
            if row["customer_folder_id"]:
                done["folders"] += connection.execute(
                    text("UPDATE auditcore.p2_drive_folders SET journey_id=:j, updated_at_utc=now() "
                         "WHERE tenant_id=:t AND drive_folder_id=:f AND journey_id IS DISTINCT FROM :j"),
                    {"j": row["placed_journey_id"], "t": tenant_id, "f": row["customer_folder_id"]},
                ).rowcount
        # A folder whose documents were the same files, byte for byte, as ones already on a booking
        # learns that booking -- only when nothing else told it one. 5 Dec 2026: 9 of the 10 photos
        # waiting on the live Project (the oldest since 24 Nov) waited for good, as their folders'
        # only documents had been uploaded in the app before; each booking is its folder's customer's.
        done["folders"] += connection.execute(
            text(
                """
                UPDATE auditcore.p2_drive_folders fo SET journey_id=x.placed_journey_id, updated_at_utc=now()
                FROM (SELECT DISTINCT ON (d.customer_folder_id) d.customer_folder_id, b.placed_journey_id
                      FROM auditcore.p2_drive_files d
                      JOIN auditcore.p2_bulk_files b ON b.tenant_id=d.tenant_id AND b.file_id=d.bulk_file_id
                      JOIN auditcore.journeys j ON j.tenant_id=b.tenant_id AND j.journey_id=b.placed_journey_id
                      WHERE d.tenant_id=:t AND d.customer_folder_id IS NOT NULL AND b.outcome='EXACT_DUPLICATE'
                      ORDER BY d.customer_folder_id, b.updated_at_utc DESC) x
                WHERE fo.tenant_id=:t AND fo.drive_folder_id=x.customer_folder_id
                  AND (fo.journey_id IS NULL
                       OR NOT EXISTS (SELECT 1 FROM auditcore.journeys j2
                                      WHERE j2.tenant_id=fo.tenant_id AND j2.journey_id=fo.journey_id))
                """
            ),
            {"t": tenant_id},
        ).rowcount
        waiting = [dict(r) for r in connection.execute(
            text("SELECT * FROM auditcore.p2_drive_files WHERE tenant_id=:t AND file_status='WAITING' AND lane='PHOTO' "
                 "ORDER BY seen_at_utc LIMIT 500"), {"t": tenant_id},
        ).mappings().all()]
    if waiting and client is None and open_drive:
        linked = connected_client(engine, tenant_id)
        client = linked[0] if linked else None
    for file in waiting if client is not None else []:
        try:
            if _photo(engine, tenant_id, client, file, file["pc_actor_id"] or SYSTEM_ACTOR) == "TAKEN":
                done["photos"] += 1
        except Exception as exc:
            logger.warning("p2_drive_file_failed", tenant_id=tenant_id, file=str(file["drive_file_id"]), exc_info=True)
            _fail_file(engine, tenant_id, file, exc)
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        reading = connection.execute(
            text(
                """
                SELECT r.run_id FROM auditcore.p2_drive_runs r
                WHERE r.tenant_id=:t AND r.run_status='READING'
                  AND NOT EXISTS (SELECT 1 FROM auditcore.p2_bulk_uploads b
                                  WHERE b.tenant_id=r.tenant_id AND b.drive_run_id=r.run_id
                                    AND b.status IN ('OPEN', 'SUBMITTED', 'PROCESSING'))
                """
            ),
            {"t": tenant_id},
        ).scalars().all()
        for run_id in reading:
            report = run_report(connection, tenant_id=tenant_id, run_id=run_id, detail=False)
            connection.execute(
                text("UPDATE auditcore.p2_drive_runs SET run_status='DONE', finished_at_utc=now(), updated_at_utc=now(), "
                     "summary = summary || CAST(:s AS jsonb) WHERE tenant_id=:t AND run_id=:r"),
                {"s": json.dumps({"totals": report["totals"]}, default=str), "t": tenant_id, "r": run_id},
            )
            done["runs"] += 1
    return done


# --------------------------------------------------------------------------- the archive

def archive_closed(engine: Engine, tenant_id: str, client: DriveClient, now: datetime | None = None) -> dict[str, int]:
    """The folders of journeys closed for the Project's retention period, moved to
    <Project> / Archive / <yyyy-mm of the closing> / <Outlet> (product owner 2026-11-12:
    "keep the retention configurable; we need to archive it, no hard delete"). A folder with
    a file still waiting to be taken stays where it is."""
    now = now or datetime.now(UTC)
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        link = _connection_row(connection, tenant_id)
        if link is None or not link["root_folder_id"]:
            return {"archived": 0}
        due = [dict(r) for r in connection.execute(
            text(
                f"""
                SELECT cf.*, c.closed_at, o.outlet_name
                FROM auditcore.p2_drive_folders cf
                JOIN auditcore.dealer_outlets o ON o.tenant_id=cf.tenant_id AND o.outlet_id=cf.outlet_id
                CROSS JOIN LATERAL ({_CLOSED_AT_SQL}) AS c(closed_at)
                WHERE cf.tenant_id=:t AND cf.folder_kind='CUSTOMER' AND cf.archived_at_utc IS NULL
                  AND cf.gone_at_utc IS NULL AND cf.journey_id IS NOT NULL AND c.closed_at IS NOT NULL
                  AND c.closed_at <= :before
                  AND NOT EXISTS (SELECT 1 FROM auditcore.p2_drive_files f
                                  WHERE f.tenant_id=cf.tenant_id AND f.customer_folder_id=cf.drive_folder_id
                                    AND f.file_status IN ('NEW', 'WAITING'))
                ORDER BY c.closed_at LIMIT 500
                """
            ),
            {"t": tenant_id, "before": now - timedelta(days=int(link["retention_days"]))},
        ).mappings().all()]
    archived = 0
    for folder in due:
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                link = _connection_row(connection, tenant_id)
                archive = link["archive_folder_id"]
                if not archive:
                    archive, _ = _ensure(connection, tenant_id, client, "ARCHIVE", str(link["root_folder_id"]),
                                         ARCHIVE_NAME, folder_date=None, outlet_id=None)
                    connection.execute(
                        text("UPDATE auditcore.p2_drive_connections SET archive_folder_id=:a, updated_at_utc=now() "
                             "WHERE tenant_id=:t"), {"a": archive, "t": tenant_id},
                    )
                month = folder["closed_at"].astimezone(IST).date().replace(day=1)
                month_folder, _ = _ensure(connection, tenant_id, client, "ARCHIVE", archive, f"{month:%Y-%m}",
                                          folder_date=month, outlet_id=None)
                target, _ = _ensure(connection, tenant_id, client, "ARCHIVE", month_folder, str(folder["outlet_name"]),
                                    folder_date=month, outlet_id=folder["outlet_id"])
            client.move(str(folder["drive_folder_id"]), target, folder["parent_folder_id"])
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                connection.execute(
                    text("UPDATE auditcore.p2_drive_folders SET archived_at_utc=now(), parent_folder_id=:p, "
                         "updated_at_utc=now() WHERE tenant_id=:t AND drive_folder_id=:f"),
                    {"p": target, "t": tenant_id, "f": folder["drive_folder_id"]},
                )
            archived += 1
        except DriveNotFound:
            _removed(engine, tenant_id, str(folder["drive_folder_id"]))
        except Exception:
            logger.warning("p2_drive_archive_failed", tenant_id=tenant_id, folder=str(folder["drive_folder_id"]),
                           exc_info=True)
    return {"archived": archived}


# --------------------------------------------------------------------------- the report

_FILE_SQL = """
    SELECT f.file_row_id, f.file_name, f.lane, f.file_status, f.detail, f.size_bytes, f.outlet_id, f.pc_actor_id,
           f.upload_date, f.customer_folder_id, f.seen_at_utc, f.taken_at_utc, f.run_id,
           cf.folder_name AS customer_folder, cf.booking_number,
           b.outcome AS bulk_outcome, b.detail AS bulk_detail, b.batch_id,
           COALESCE(b.placed_journey_id, b.journey_id, f.journey_id) AS journey_id, b.placed_reference,
           ub.page_count, ub.batch_status, ub.failure_reason
    FROM auditcore.p2_drive_files f
    LEFT JOIN auditcore.p2_drive_folders cf ON cf.tenant_id=f.tenant_id AND cf.drive_folder_id=f.customer_folder_id
    LEFT JOIN auditcore.p2_bulk_files b ON b.tenant_id=f.tenant_id AND b.file_id=f.bulk_file_id
    LEFT JOIN auditcore.p2_upload_batches ub ON ub.tenant_id=b.tenant_id AND ub.batch_id=b.batch_id
"""
_WAITING_UNITS = ("QUEUED", "PREPARING_PAGE", "DI_UPLOAD_PREPARING", "DI_UPLOADING", "DI_FINALIZING", "CLASSIFYING",
                  "EXTRACTING", "SYNCING_TO_AUDIT_CORE", "RETRY_WAIT")
_STATE_TOTAL = {"WAITING": "waiting", "SET_ASIDE": "setAside", "FAILED": "failed", "DUPLICATE": "duplicates",
                "READING": "reading", "NEW_BOOKING": "newBookings", "ADDED_TO_BOOKING": "addedToBookings",
                "KEPT_FOR_REVIEW": "keptForReview"}


def _blank_totals() -> dict[str, int]:
    return {"files": 0, "documents": 0, "photos": 0, "taken": 0, "duplicates": 0, "setAside": 0, "failed": 0,
            "waiting": 0, "reading": 0, "newBookings": 0, "addedToBookings": 0, "keptForReview": 0, "pages": 0,
            "pagesRead": 0, "pagesToRescan": 0, "pagesReading": 0, "manualVerificationTasks": 0}


def _state(file: dict[str, Any]) -> str:
    """Where one Drive file stands, in one word."""
    state = {"NEW": "WAITING", "WAITING": "WAITING", "SET_ASIDE": "SET_ASIDE", "FAILED": "FAILED"}.get(
        file["file_status"], "TAKEN")
    if state == "TAKEN" and file["lane"] == "DOCUMENT":
        return {"EXACT_DUPLICATE": "DUPLICATE", "FAILED": "FAILED", "NEW_BOOKING": "NEW_BOOKING",
                "ADDED_TO_BOOKING": "ADDED_TO_BOOKING", "KEPT_FOR_REVIEW": "KEPT_FOR_REVIEW"}.get(
                    str(file["bulk_outcome"]), "READING")
    return state


def _figures(connection: Connection, tenant_id: str, files: list[dict[str, Any]], *,
             since: datetime | None) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, int]]:
    """Each file with its pages and the pages to scan again; the manual verification tasks
    each journey got since ``since`` (a task belongs to the journey, so it is counted once
    per journey); and the totals."""
    from audit_core.uc03_p2_document_task_groups import document_category
    from audit_core.uc03_p2_runtime import swept_pending_sql

    batches = [f["batch_id"] for f in files if f["batch_id"]]
    units: dict[str, list[dict[str, Any]]] = {}
    if batches:
        for u in connection.execute(
            text(
                f"""
                SELECT q.batch_id, q.unit_kind, q.queue_status, q.page_number, q.page_numbers, q.status_reason,
                       q.last_error, q.merged_into_queue_id, {swept_pending_sql("q")} AS swept
                FROM auditcore.p2_document_queue q
                WHERE q.tenant_id=:t AND q.batch_id = ANY(CAST(:ids AS uuid[]))
                """
            ),
            {"t": tenant_id, "ids": [str(b) for b in batches]},
        ).mappings():
            units.setdefault(str(u["batch_id"]), []).append(dict(u))
    journeys = sorted({str(f["journey_id"]) for f in files if f["journey_id"]})
    tasks: dict[str, int] = {}
    if journeys:
        for task in connection.execute(
            text("SELECT journey_id, task_type, category, source_code FROM auditcore.p2_tasks WHERE tenant_id=:t "
                 "AND journey_id = ANY(CAST(:ids AS uuid[])) AND (CAST(:since AS timestamptz) IS NULL "
                 "OR created_at_utc >= CAST(:since AS timestamptz))"),
            {"t": tenant_id, "ids": journeys, "since": since},
        ).mappings():
            if document_category(task["task_type"], task["category"], task["source_code"]) == "MANUAL_VERIFICATION":
                tasks[str(task["journey_id"])] = tasks.get(str(task["journey_id"]), 0) + 1
    totals = _blank_totals()
    rows = []
    for f in files:
        state = _state(f)
        totals["files"] += 1
        totals["documents" if f["lane"] == "DOCUMENT" else "photos"] += 1
        if state in _STATE_TOTAL:
            totals[_STATE_TOTAL[state]] += 1
        if state not in ("WAITING", "SET_ASIDE", "FAILED"):
            totals["taken"] += 1
        pages = int(f["page_count"] or 0)
        rescan, reading_pages = [], 0
        for u in units.get(str(f["batch_id"]), []) if f["batch_id"] else []:
            if u["merged_into_queue_id"] is not None:
                continue  # counted with the document it became part of
            numbers = [int(p) for p in (u["page_numbers"] or ([u["page_number"]] if u["page_number"] else []))]
            if u["queue_status"] in ("FAILED", "DEAD_LETTER") or u["swept"]:
                rescan.append({"pages": numbers, "reason": u["status_reason"] or "It could not be read.",
                               "code": u["last_error"]})
            elif u["queue_status"] in _WAITING_UNITS:
                reading_pages += len(numbers) or 1
        if f["batch_status"] == "FAILED" and pages == 0 and f["batch_id"]:
            rescan.append({"pages": [], "reason": f["failure_reason"] or "The file could not be split into pages.",
                           "code": None})
        rescan_pages = sum(len(r["pages"]) for r in rescan)
        read = max(pages - rescan_pages - reading_pages, 0)
        totals["pages"] += pages
        totals["pagesToRescan"] += rescan_pages
        totals["pagesReading"] += reading_pages
        totals["pagesRead"] += read
        rows.append({**f, "state": state, "pages": pages, "rescan": rescan, "pagesReading": reading_pages,
                     "pagesRead": read})
    totals["manualVerificationTasks"] = sum(tasks.values())
    return rows, tasks, totals


def run_report(connection: Connection, *, tenant_id: str, run_id: Any, detail: bool = True) -> dict[str, Any]:
    """The report of one run (product owner 2026-11-07): how many files were processed,
    pages read, manual verification tasks opened, and each page to scan again with its
    file, page number and reason -- per customer's folder."""
    run = connection.execute(
        text("SELECT * FROM auditcore.p2_drive_runs WHERE tenant_id=:t AND run_id=:r"), {"t": tenant_id, "r": run_id},
    ).mappings().one_or_none()
    if run is None:
        raise HTTPException(status_code=404, detail="Drive run not found.")
    files = [dict(r) for r in connection.execute(
        text(_FILE_SQL + " WHERE f.tenant_id=:t AND f.run_id=:r ORDER BY f.outlet_id, cf.folder_name, f.file_name"),
        {"t": tenant_id, "r": run_id},
    ).mappings().all()]
    rows, tasks, totals = _figures(connection, tenant_id, files, since=run["started_at_utc"])
    out = {"run": _public_run(dict(run)), "totals": totals}
    if not detail:
        return out
    out["customers"] = _customers(connection, tenant_id, rows, tasks)
    return out


def _customers(connection: Connection, tenant_id: str, rows: list[dict[str, Any]],
               tasks: dict[str, int]) -> list[dict[str, Any]]:
    """The files, one entry per customer's folder (its outlet, booking and tasks)."""
    names = {str(o["outlet_id"]): o for o in outlets_with_pcs(connection, tenant_id)}
    customers: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        outlet = names.get(str(r["outlet_id"])) or {}
        key = (str(r["outlet_id"]), str(r["customer_folder_id"] or f"file:{r['file_row_id']}"))
        node = customers.setdefault(key, {
            "outletId": str(r["outlet_id"]) if r["outlet_id"] else None, "outletName": outlet.get("outlet_name"),
            "dealerName": outlet.get("dealer_name"), "customerFolder": r["customer_folder"],
            "bookingNumber": r["booking_number"], "journeyId": None, "journeyReference": None, "files": [],
            "pages": 0, "pagesRead": 0, "pagesToRescan": 0, "manualVerificationTasks": 0,
        })
        if r["journey_id"] and r["state"] != "DUPLICATE":
            node["journeyId"] = str(r["journey_id"])
            node["journeyReference"] = r["placed_reference"] or node["journeyReference"]
            node["manualVerificationTasks"] = tasks.get(str(r["journey_id"]), 0)
        node["pages"] += r["pages"]
        node["pagesRead"] += r["pagesRead"]
        node["pagesToRescan"] += sum(len(x["pages"]) for x in r["rescan"])
        node["files"].append(_public_file(r))
    return list(customers.values())


def search_customers(connection: Connection, *, tenant_id: str, query: str, outlets: set[str] | None,
                     limit: int = 50) -> dict[str, Any]:
    """The customer folders matching a customer name or an OTF / booking number (product
    owner 2026-11-16: "provide search option, search by customer, or OTF number"), over
    every day and run: the folder name (Name-OTF), the OTF read from it, the booking the
    files were placed on, or a file's name. ``outlets`` None: every outlet."""
    words = [w for w in re.split(r"[\s\-_/]+", query.strip()) if w]
    if not words or len(query.strip()) < 2:
        return {"query": query, "customers": [], "truncated": False}
    clauses, params = [], {"t": tenant_id}
    for i, word in enumerate(words[:5]):
        params[f"w{i}"] = f"%{word}%"
        clauses.append(f"(cf.folder_name ILIKE :w{i} OR cf.booking_number ILIKE :w{i} "
                       f"OR b.placed_reference ILIKE :w{i} OR f.file_name ILIKE :w{i})")
    files = [dict(r) for r in connection.execute(
        text(_FILE_SQL + " WHERE f.tenant_id=:t AND f.outlet_id IS NOT NULL AND " + " AND ".join(clauses)
             + " ORDER BY cf.folder_name, f.upload_date DESC, f.file_name LIMIT 1000"),
        params,
    ).mappings().all() if outlets is None or str(r["outlet_id"]) in outlets]
    rows, tasks, _ = _figures(connection, tenant_id, files, since=None)
    customers = _customers(connection, tenant_id, rows, tasks)
    return {"query": query, "customers": customers[:limit], "truncated": len(customers) > limit}


def _public_file(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "filename": r["file_name"], "kind": r["lane"], "state": r["state"], "detail": r["bulk_detail"] or r["detail"],
        "uploadDate": r["upload_date"].isoformat() if r["upload_date"] else None,
        "seenAtUtc": r["seen_at_utc"].isoformat() if r["seen_at_utc"] else None,
        "pages": r["pages"], "pagesRead": r["pagesRead"], "rescan": r["rescan"],
    }


def tracker_rows(connection: Connection, *, tenant_id: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """The Project Tracker's Drive figures for a period, per outlet and PC: the files that
    arrived in Drive in it (by when Verigence first saw them) and what became of them."""
    files = [dict(r) for r in connection.execute(
        text(_FILE_SQL + " WHERE f.tenant_id=:t AND f.seen_at_utc >= :s AND f.seen_at_utc < :e "
                         "AND f.outlet_id IS NOT NULL"), {"t": tenant_id, "s": start, "e": end},
    ).mappings().all()]
    groups: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
    for f in files:
        groups.setdefault((str(f["outlet_id"]), f["pc_actor_id"]), []).append(f)
    out = []
    for (outlet_id, actor_id), members in groups.items():
        _, _, totals = _figures(connection, tenant_id, members, since=start)
        out.append({"outletId": outlet_id, "actorId": actor_id, **totals})
    return out


# --------------------------------------------------------------------------- the worker's round

def end_of_day_due(now: datetime | None = None, at: time | None = None) -> str | None:
    """The daily slot that is open now: the Project's run time (India time; 21:00 unless it
    set another) passed, at most three hours ago -- so a worker that was down then still
    runs it, and it does not run at any hour after."""
    local = (now or datetime.now(UTC)).astimezone(IST)
    slot = datetime.combine(local.date(), at or END_OF_DAY_IST, tzinfo=IST)
    if local < slot:
        slot -= timedelta(days=1)
    return slot.date().isoformat() if local - slot < _END_OF_DAY_CATCHUP else None


def drive_round(engine: Engine, tenant_ids: list[str], *, worker_id: str | None = None,
                now: datetime | None = None) -> dict[str, Any]:
    """The worker's clock, for each Project whose Drive is connected. It does not look at Drive
    (product owner 2026-11-13: "we don't need 5 mins timer ... lets keep it either on demand or
    only at specified time"): Drive is read only in a run -- a PC's Submit, a lead's "Take
    files now", or the daily run at the Project's time, which this asks for once. Otherwise
    it only brings back, from Verigence's own records, what the reading decided."""
    from audit_core.uc03_p2_runtime import claim_scheduled_run

    out: dict[str, Any] = {}
    if google_drive.drive_settings() is None:
        return out
    for tenant_id in connected_tenants(engine, tenant_ids):
        try:
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                link = _connection_row(connection, tenant_id)
            if link is None:
                continue
            result: dict[str, Any] = {}
            due = end_of_day_due(now, link["daily_run_time"]) if link["daily_run_enabled"] else None
            if due is not None:
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    if claim_scheduled_run(connection, tenant_id=tenant_id, run_name=END_OF_DAY_RUN, run_key=due,
                                           claimed_by=worker_id):
                        run = request_run(connection, tenant_id=tenant_id, trigger="END_OF_DAY", actor_id=SYSTEM_ACTOR,
                                          role="SYSTEM", name="System - end of day")
                        result["endOfDayRun"] = str(run["run_id"])
            result["settled"] = settle(engine, tenant_id, open_drive=False)
            out[tenant_id] = result
        except Exception as exc:
            logger.warning("p2_drive_round_failed", tenant_id=tenant_id, exc_info=True)
            _note_connection(engine, tenant_id, error=str(exc), lost=isinstance(exc, DriveAuthorizationLost))
    return out


# --------------------------------------------------------------------------- the PCs' own Google storage

# In a plain Google account a file takes the storage of its owner -- whoever put it in Drive
# -- not the owner of the folder (Google: files you add to a folder someone shared with you
# use your storage). Since the PCs upload with their own Google account ("option B", 12 Nov),
# what they put in their outlet's folder fills their own 15 GB (26 Nov: one PC's phone showed
# 4.26 GB of Drive; his Drive uploads were about 3.5 GB). Product owner 26 Nov, "lets go with
# 2": Verigence keeps its own copy of every file it takes, so it tells each PC which of their
# files in Drive are safe to delete. Verigence cannot delete them itself: only a file's owner
# can, and it does not hold the PCs' accounts.

_CHECK_IN_A_RUN = 3000      # a run (a PC's Submit, the day's run, a lead's "take files now")
_CHECK_ON_ASKING = 1000     # a person's "Check again" for their own files
_CHECK_AGAIN_AFTER = timedelta(hours=1)
DRIVE_FILE_URL = "https://drive.google.com/file/d/{id}/view"

# A file is safe to delete from Drive when Verigence holds its copy: taken (its copy is in
# storage), or set aside as the same content as a file taken. A file still waiting, failed,
# or held (a closed journey's, for the Team Lead) is not.
_SAFE_CONDITION = """
    f.gone_from_drive_at_utc IS NULL AND f.owner_email IS NOT NULL AND lower(f.owner_email) <> :account
    AND ((f.file_status = 'TAKEN' AND f.object_key IS NOT NULL)
         OR (f.file_status = 'SET_ASIDE' AND COALESCE(f.content_md5, '') <> '' AND EXISTS (
                SELECT 1 FROM auditcore.p2_drive_files g
                WHERE g.tenant_id = f.tenant_id AND g.content_md5 = f.content_md5
                  AND g.file_status = 'TAKEN' AND g.object_key IS NOT NULL)))
"""


def _account(link: dict[str, Any] | None) -> str:
    return str((link or {}).get("google_email") or "").strip().lower()


def check_files(engine: Engine, tenant_id: str, client: DriveClient | None = None, *,
                limit: int = _CHECK_IN_A_RUN, now: datetime | None = None,
                google_email: str | None = None, actor_id: str | None = None,
                unknown_only: bool = False, deadline: float | None = None) -> int:
    """Ask Drive whose each file is and whether it is still there: a file whose owner is not
    known yet (seen before the owner was kept), and the files a PC owns not asked about in
    the last hour. Only the files' details are asked for, never their content. It runs in a
    run, and when a person presses "Check again" on their own list (``google_email`` /
    ``actor_id``: only their files) -- never on the worker's clock (product owner 13 Nov:
    Drive is looked at on demand or at the set time). Returns how many were checked."""
    now = now or datetime.now(UTC)
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        link = _connection_row(connection, tenant_id)
        if link is None:
            return 0
        due = [dict(r) for r in connection.execute(
            text(
                """
                SELECT file_row_id, drive_file_id FROM auditcore.p2_drive_files
                WHERE tenant_id=:t AND gone_from_drive_at_utc IS NULL
                  AND (owner_email IS NULL
                       OR (lower(owner_email) <> :account
                           AND (drive_checked_at_utc IS NULL OR drive_checked_at_utc < :again)))
                  AND (CAST(:email AS text) IS NULL OR lower(owner_email) = :email
                       OR (owner_email IS NULL AND pc_actor_id = :actor))
                  AND (NOT :unknown_only OR owner_email IS NULL)
                ORDER BY drive_checked_at_utc NULLS FIRST, seen_at_utc
                LIMIT :n
                """
            ),
            {"t": tenant_id, "account": _account(link), "n": limit,
             "again": now - (timedelta(0) if google_email else _CHECK_AGAIN_AFTER),
             "email": (google_email or "").strip().lower() or None, "actor": actor_id,
             "unknown_only": unknown_only},
        ).mappings().all()]
    if not due:
        return 0
    if client is None:
        linked = connected_client(engine, tenant_id)
        if linked is None:
            return 0
        client = linked[0]
    checked = 0
    for row in due:
        if deadline is not None and monotonic() >= deadline:
            break       # a person is waiting on this call: the rest are asked about next time
        gone, owner = False, None
        try:
            meta = client.get(str(row["drive_file_id"]))
            gone, owner = bool(meta.get("trashed")), _owner(meta)
        except DriveNotFound:
            gone = True
        except DriveAuthorizationLost:
            raise
        except DriveError:
            logger.warning("p2_drive_file_check_failed", tenant_id=tenant_id, file=str(row["drive_file_id"]),
                           exc_info=True)
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            connection.execute(
                text("UPDATE auditcore.p2_drive_files SET owner_email=COALESCE(:owner, owner_email), "
                     "drive_checked_at_utc=now(), "
                     "gone_from_drive_at_utc=CASE WHEN :gone THEN COALESCE(gone_from_drive_at_utc, now()) END "
                     "WHERE tenant_id=:t AND drive_file_id=:f"),
                {"owner": owner, "gone": gone, "t": tenant_id, "f": row["drive_file_id"]},
            )
        checked += 1
    return checked


def free_up(connection: Connection, tenant_id: str, link: dict[str, Any] | None, *,
            google_email: str | None, outlets: set[str] | None = None) -> dict[str, Any]:
    """One Google account's files in the Project's Drive: those safe to delete (Verigence
    holds its copy), each with its Drive link, and how much space they take; and what is
    not safe yet. ``outlets``: only files of these outlets (a lead looking at a PC)."""
    email = str(google_email or "").strip().lower()
    out: dict[str, Any] = {"googleEmail": email or None, "files": 0, "bytes": 0, "items": [],
                           "notYet": {"files": 0, "bytes": 0}, "lastCheckedAtUtc": None}
    if not email or link is None:
        return out
    params = {"t": tenant_id, "e": email, "account": _account(link)}
    rows = [dict(r) for r in connection.execute(
        text(
            f"""
            SELECT f.drive_file_id, f.file_name, f.lane, f.size_bytes, f.upload_date, f.taken_at_utc, f.outlet_id,
                   f.drive_checked_at_utc, cf.folder_name AS customer_folder, ({_SAFE_CONDITION}) AS safe
            FROM auditcore.p2_drive_files f
            LEFT JOIN auditcore.p2_drive_folders cf ON cf.tenant_id=f.tenant_id AND cf.drive_folder_id=f.customer_folder_id
            WHERE f.tenant_id=:t AND lower(f.owner_email)=:e AND f.gone_from_drive_at_utc IS NULL
            ORDER BY cf.folder_name NULLS LAST, f.file_name
            """
        ),
        params,
    ).mappings().all()]
    if outlets is not None:
        rows = [r for r in rows if str(r["outlet_id"]) in outlets]
    for r in rows:
        size = int(r["size_bytes"] or 0)
        if not r["safe"]:
            out["notYet"]["files"] += 1
            out["notYet"]["bytes"] += size
            continue
        out["files"] += 1
        out["bytes"] += size
        out["items"].append({
            "fileName": r["file_name"], "kind": r["lane"], "customerFolder": r["customer_folder"], "bytes": size,
            "uploadDate": r["upload_date"].isoformat() if r["upload_date"] else None,
            "takenAtUtc": r["taken_at_utc"].isoformat() if r["taken_at_utc"] else None,
            "url": DRIVE_FILE_URL.format(id=r["drive_file_id"]),
        })
    checked = [r["drive_checked_at_utc"] for r in rows if r["drive_checked_at_utc"]]
    out["lastCheckedAtUtc"] = min(checked).isoformat() if checked else None
    return out


def free_up_overview(connection: Connection, tenant_id: str, link: dict[str, Any] | None,
                     outlets: set[str]) -> list[dict[str, Any]]:
    """For a lead: each PC of their outlets with files in the Project's Drive -- how many are
    safe to delete and the space they take."""
    if link is None:
        return []
    people = _people(connection, tenant_id)
    by_email = {email.strip().lower(): actor for actor, email in people.items() if email}
    links = {str(r["actor_id"]): r["link_status"] for r in connection.execute(
        text("SELECT actor_id, link_status FROM auditcore.p2_drive_people WHERE tenant_id=:t"), {"t": tenant_id},
    ).mappings()}
    rows = connection.execute(
        text(
            f"""
            SELECT lower(f.owner_email) AS email, f.outlet_id, count(*) AS files, COALESCE(sum(f.size_bytes), 0) AS bytes
            FROM auditcore.p2_drive_files f
            WHERE f.tenant_id=:t AND {_SAFE_CONDITION}
            GROUP BY 1, 2
            """
        ),
        {"t": tenant_id, "account": _account(link)},
    ).mappings().all()
    names = {pc["actor_id"]: pc["name"] for o in outlets_with_pcs(connection, tenant_id) for pc in o["pcs"]}
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if str(r["outlet_id"]) not in outlets:
            continue
        actor = by_email.get(r["email"])
        node = out.setdefault(r["email"], {"actorId": actor, "name": names.get(actor) if actor else None,
                                           "googleEmail": r["email"], "files": 0, "bytes": 0,
                                           "linkStatus": (links.get(actor) if actor else None) or "NOT_LINKED"})
        node["files"] += int(r["files"])
        node["bytes"] += int(r["bytes"])
    return sorted(out.values(), key=lambda p: -p["bytes"])


# Product owner 26 Nov, "lets go with b) ... PC dont need to do anything externally, from
# verigence App itself they should be able to free up their storage, and files are retained
# in JBR space": the PC approves once, on Google's own screen opened from Verigence ("Connect
# my Google account"), and Verigence then moves the ownership of each file it has taken to the
# Project's account. The file stays in its folder (the record in Drive is kept, nothing is
# deleted) and its storage is the Project's from then on. It runs in every run, and when the
# PC presses "Free up my storage" -- never on the worker's clock.

_HAND_OVER_IN_A_RUN = 2000
_HAND_OVER_ON_ASKING = 150
# A person is waiting on "Free up my storage": the call answers within this many seconds,
# however many files there are and however slow Google is, and says how many are left; the
# page calls again. Live 10 Dec 2026: 150 files a call was 450 calls to Google, 3+ minutes in
# one web request -- past the proxy's limit (HTTP 524), which then sent the request again.
_HAND_OVER_SECONDS_ON_ASKING = 20.0


def _linked_people(connection: Connection, tenant_id: str, actor_id: str | None = None) -> list[dict[str, Any]]:
    return [dict(r) for r in connection.execute(
        text("SELECT actor_id, google_email, linked_google_email, refresh_token_sealed FROM auditcore.p2_drive_people "
             "WHERE tenant_id=:t AND link_status='LINKED' AND refresh_token_sealed IS NOT NULL "
             "AND (CAST(:a AS text) IS NULL OR actor_id=:a)"), {"t": tenant_id, "a": actor_id},
    ).mappings().all()]


def _lose_link(engine: Engine, tenant_id: str, actor_id: str, error: str) -> None:
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        connection.execute(
            text("UPDATE auditcore.p2_drive_people SET link_status='LOST', link_error=:e, updated_at_utc=now() "
                 "WHERE tenant_id=:t AND actor_id=:a"), {"t": tenant_id, "a": actor_id, "e": error[:500]},
        )


def hand_over(engine: Engine, tenant_id: str, project_client: DriveClient | None = None, *,
              actor_id: str | None = None, limit: int = _HAND_OVER_IN_A_RUN,
              seconds: float | None = None) -> dict[str, int]:
    """Move to the Project's account the ownership of every file a linked PC owns that
    Verigence has taken (safe: its copy is in storage). ``actor_id``: one PC only (they pressed
    "Free up my storage"). ``seconds``: stop starting new files after this long (a person is
    waiting on the call). Returns what it did, and how many are left for the next call."""
    done = {"handedOver": 0, "bytes": 0, "failed": 0, "left": 0, "lost": 0}
    started = monotonic()
    deadline = started + seconds if seconds else None
    settings = google_drive.drive_settings()
    if settings is None:
        return done
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        link = _connection_row(connection, tenant_id)
        people = _linked_people(connection, tenant_id, actor_id)
    if link is None or not people:
        return done
    account = _account(link)
    if project_client is None:
        linked = connected_client(engine, tenant_id)
        if linked is None:
            return done
        project_client = linked[0]
    for person in people:
        email = str(person["linked_google_email"] or "").strip().lower()
        if not email or email == account:
            continue
        # whose each file is, first (files seen before the owner was kept). With a person
        # waiting, only the files whose owner is not known yet, for at most half the time:
        # the offer itself finds a file that is gone or no longer theirs.
        check_files(engine, tenant_id, project_client, limit=limit, google_email=email, actor_id=person["actor_id"],
                    unknown_only=deadline is not None,
                    deadline=started + (seconds or 0) / 2 if deadline is not None else None)
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            files = [dict(r) for r in connection.execute(
                text(f"""
                    SELECT f.file_row_id, f.drive_file_id, f.size_bytes FROM auditcore.p2_drive_files f
                    WHERE f.tenant_id=:t AND lower(f.owner_email)=:e AND {_SAFE_CONDITION}
                    ORDER BY f.handover_error NULLS FIRST, f.seen_at_utc
                """),
                {"t": tenant_id, "e": email, "account": account},
            ).mappings().all()]
        try:
            pc_client = open_client(settings, google_drive.unseal(settings, str(person["refresh_token_sealed"])))
        except Exception as exc:  # noqa: BLE001 -- a token that no longer opens is a lost link, whatever the cause
            _lose_link(engine, tenant_id, person["actor_id"], str(exc))
            done["lost"] += 1
            continue
        tried = 0
        for file in files[:limit]:
            if deadline is not None and monotonic() >= deadline:
                break       # the rest in the next call
            tried += 1
            file_id = str(file["drive_file_id"])
            error: str | None = None
            try:
                try:
                    permission_id = pc_client.offer_ownership(file_id, account)
                except DriveAuthorizationLost as exc:
                    # the PC took the approval back (or it lapsed): they connect again
                    _lose_link(engine, tenant_id, person["actor_id"], str(exc))
                    done["lost"] += 1
                    break
                except DriveOwnershipRefused as exc:
                    # Google refuses the move itself, and it refuses it for every file of this
                    # account alike: no point asking about the rest (live 10 Dec 2026, 930
                    # refused calls a run). Recorded on this file; the rest count as refused.
                    logger.warning("p2_drive_handover_refused", tenant_id=tenant_id, file=file_id, error=str(exc))
                    with engine.begin() as connection:
                        set_tenant_context(connection, tenant_id)
                        connection.execute(
                            text("UPDATE auditcore.p2_drive_files SET handover_error=:e, updated_at_utc=now() "
                                 "WHERE tenant_id=:t AND file_row_id=:r"),
                            {"t": tenant_id, "r": file["file_row_id"], "e": str(exc)[:500]},
                        )
                    remaining = len(files[:limit]) - tried + 1
                    done["failed"] += remaining
                    done["refused"] = done.get("refused", 0) + remaining
                    tried = len(files)          # nothing is "left" for another call to try
                    break
                project_client.accept_ownership(file_id, permission_id)   # the Project's own: lost is raised
            except DriveAuthorizationLost:
                raise
            except DriveNotFound:
                with engine.begin() as connection:
                    set_tenant_context(connection, tenant_id)
                    connection.execute(
                        text("UPDATE auditcore.p2_drive_files SET gone_from_drive_at_utc=COALESCE(gone_from_drive_at_utc, "
                             "now()), updated_at_utc=now() WHERE tenant_id=:t AND drive_file_id=:f"),
                        {"t": tenant_id, "f": file_id},
                    )
                continue
            except DriveError as exc:
                error = str(exc)
            with engine.begin() as connection:
                set_tenant_context(connection, tenant_id)
                if error is None:
                    connection.execute(
                        text("UPDATE auditcore.p2_drive_files SET owner_email=:account, handed_over_at_utc=now(), "
                             "handover_error=NULL, drive_checked_at_utc=now(), updated_at_utc=now() "
                             "WHERE tenant_id=:t AND drive_file_id=:f"),
                        {"t": tenant_id, "f": file_id, "account": account},
                    )
                    done["handedOver"] += 1
                    done["bytes"] += int(file["size_bytes"] or 0)
                else:
                    logger.warning("p2_drive_handover_failed", tenant_id=tenant_id, file=file_id, error=error)
                    connection.execute(
                        text("UPDATE auditcore.p2_drive_files SET handover_error=:e, updated_at_utc=now() "
                             "WHERE tenant_id=:t AND file_row_id=:r"),
                        {"t": tenant_id, "r": file["file_row_id"], "e": error[:500]},
                    )
                    done["failed"] += 1
        done["left"] += len(files) - tried
        pc_client.close()
    return done


def my_link(connection: Connection, tenant_id: str, actor_id: str) -> dict[str, Any]:
    """The PC's own Google account as Verigence holds it: linked or not, with what has been
    moved to the Project's account so far."""
    row = connection.execute(
        text("SELECT google_email, linked_google_email, linked_at_utc, link_status, link_error "
             "FROM auditcore.p2_drive_people WHERE tenant_id=:t AND actor_id=:a"), {"t": tenant_id, "a": actor_id},
    ).mappings().first()
    linked_email = str((row or {}).get("linked_google_email") or "").strip().lower() or None
    moved = connection.execute(
        text("SELECT count(*) AS files, COALESCE(sum(size_bytes), 0) AS bytes FROM auditcore.p2_drive_files "
             "WHERE tenant_id=:t AND handed_over_at_utc IS NOT NULL AND pc_actor_id=:a"), {"t": tenant_id, "a": actor_id},
    ).mappings().one()
    folders_email = str((row or {}).get("google_email") or "").strip().lower() or None
    return {
        "status": (row or {}).get("link_status") or "NOT_LINKED",
        "googleEmail": linked_email,
        "linkedAtUtc": row["linked_at_utc"].isoformat() if row and row["linked_at_utc"] else None,
        "problem": (row or {}).get("link_error") if (row or {}).get("link_status") == "LOST" else None,
        # the folders are shared with another account than the one approved
        "otherAccount": folders_email if linked_email and folders_email and folders_email != linked_email else None,
        "handedOver": {"files": int(moved["files"]), "bytes": int(moved["bytes"])},
    }


# --------------------------------------------------------------------------- API

class DriveRunCommand(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    outletId: UUID | None = None
    dealerId: UUID | None = None
    day: date | None = Field(default=None, alias="date")
    mode: str | None = None
    requestedByName: str | None = Field(default=None, max_length=300)


class DriveAccessCommand(BaseModel):
    googleEmail: str = Field(min_length=3, max_length=320)


class DriveSettingsCommand(BaseModel):
    """Only what is sent is changed. ``outletIds``: the outlets that use Drive; null for every outlet."""

    retentionDays: int | None = Field(default=None, ge=0, le=3650)
    dailyRunTime: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    dailyRunEnabled: bool | None = None
    outletIds: list[UUID] | None = None


def _public_run(run: dict[str, Any]) -> dict[str, Any]:
    def at(value: Any) -> str | None:
        return value.isoformat() if value else None

    return {
        "runId": str(run["run_id"]), "trigger": run["run_trigger"], "mode": run["run_mode"],
        "status": run["run_status"], "requestedBy": run["requested_by_actor_id"],
        "requestedByRole": run["requested_by_role"], "requestedByName": run["requested_by_name"],
        "dealerId": str(run["dealer_id"]) if run["dealer_id"] else None,
        "outletId": str(run["outlet_id"]) if run["outlet_id"] else None,
        "date": run["upload_date"].isoformat() if run["upload_date"] else None,
        "summary": dict(run["summary"] or {}), "detail": run["detail"],
        "requestedAtUtc": at(run["requested_at_utc"]), "startedAtUtc": at(run["started_at_utc"]),
        "finishedAtUtc": at(run["finished_at_utc"]),
    }


def _caller(connection: Connection, tenant_id: str, principal: HumanPrincipal, client: SecurityAuthorizationClient,
            permission: str) -> dict[str, Any]:
    """Who is asking: an administrator, a lead (Team Lead, PM, Executive, Reviewer) and / or
    a PC, with the outlets they are mapped to."""
    access = authorize_p2(connection, tenant_id=tenant_id, journey_id=None, human_principal=principal,
                          authorization_client=client, permission_key=permission)
    admin = (access.functional_role or "").upper() in _ADMIN_ROLES
    outlets = scope_outlets(connection, tenant_id, principal.subject)

    def roles_of(outlet: dict[str, Any]) -> set[str]:
        return {str(r).upper() for r in (outlet.get("roles") or [])}

    roles = {r for o in outlets for r in roles_of(o)}
    lead_outlets = {str(o["outlet_id"]) for o in outlets if _LEAD_ROLES & roles_of(o)}
    pc_outlets = {str(o["outlet_id"]) for o in outlets if "PC" in roles_of(o)}
    if admin:
        lead_outlets = {str(o["outlet_id"]) for o in outlets_with_pcs(connection, tenant_id)}
    lead_role = next((r for r in ("EXECUTIVE", "EXEC", "PM", "TL", "REVIEWER") if r in roles), None)
    return {"admin": admin, "lead": admin or bool(lead_outlets), "leadOutlets": lead_outlets, "pcOutlets": pc_outlets,
            "role": (access.functional_role if admin else lead_role or ("PC" if pc_outlets else None)),
            "outlets": lead_outlets | pc_outlets}


def _public_settings(link: dict[str, Any] | None) -> dict[str, Any]:
    if link is None:
        return {"retentionDays": None, "dailyRunTime": f"{END_OF_DAY_IST:%H:%M}", "dailyRunEnabled": True,
                "outletIds": None}
    return {
        "retentionDays": int(link["retention_days"]), "dailyRunTime": f"{link['daily_run_time']:%H:%M}",
        "dailyRunEnabled": bool(link["daily_run_enabled"]),
        "outletIds": None if link["outlet_ids"] is None else [str(o) for o in link["outlet_ids"]],
    }


def _settings_or_503() -> DriveSettings:
    settings = google_drive.drive_settings()
    if settings is None:
        raise HTTPException(status_code=503, detail="Google Drive is not set up for Verigence yet.")
    return settings


@router.get("/tenants/{tenant_id}/integrations/google-drive")
def get_drive_connection(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    """Whether the Project's Google Drive is connected, as which account, and how many files
    of the caller's outlets wait to be taken."""
    who = _caller(connection, tenant_id, principal, client, _READ)
    link = _connection_row(connection, tenant_id)
    waiting = {str(r["outlet_id"]): int(r["n"]) for r in connection.execute(
        text("SELECT outlet_id, count(*) AS n FROM auditcore.p2_drive_files WHERE tenant_id=:t AND file_status='NEW' "
             "AND outlet_id IS NOT NULL GROUP BY outlet_id"), {"t": tenant_id},
    ).mappings() if str(r["outlet_id"]) in who["outlets"]}
    return {
        "configured": google_drive.drive_settings() is not None,
        "connected": bool(link and link["connection_status"] == "CONNECTED"),
        "status": link["connection_status"] if link else "NOT_CONNECTED",
        "account": link["google_email"] if link else None,
        "folderUrl": (f"https://drive.google.com/drive/folders/{link['root_folder_id']}"
                      if link and link["root_folder_id"] else None),
        **_public_settings(link),
        # For the administrator's choice of outlets: every outlet, with whether it has a PC.
        "outlets": [{"dealerId": str(o["dealer_id"]), "dealerName": o["dealer_name"], "outletId": str(o["outlet_id"]),
                     "outletName": o["outlet_name"], "pcs": len(o["pcs"]),
                     "usesDrive": bool(o["pcs"]) and (link is None or uses_drive(link, o["outlet_id"]))}
                    for o in outlets_with_pcs(connection, tenant_id)] if who["admin"] else None,
        "lastCheckedAtUtc": link["last_synced_at_utc"].isoformat() if link and link["last_synced_at_utc"] else None,
        "problem": link["last_error"] if link else None,
        "canConnect": who["admin"], "canRun": who["lead"] or bool(who["pcOutlets"]),
        "waitingByOutlet": waiting, "waiting": sum(waiting.values()),
        # A PC: the Google account their outlets' folders are shared with, and the folders.
        "myAccess": my_access(connection, tenant_id, link, principal.subject, who["pcOutlets"])
        if who["pcOutlets"] else None,
        # The administrator: every PC and whether their folders are shared.
        "people": access_overview(connection, tenant_id, link) if who["admin"] else None,
    }


@router.post("/tenants/{tenant_id}/drive/access")
def ask_drive_access(
    tenant_id: str,
    command: DriveAccessCommand,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
    engine: Annotated[Engine, Depends(get_engine)],
) -> dict[str, Any]:
    """A PC asks for the folders of the outlets they upload for: each is shared with their own
    Google account -- the email they sign in to Verigence with, sent by the app -- and Google
    emails them the links. Asked again with another address, the folders move to that one."""
    who = _caller(connection, tenant_id, principal, client, _UPDATE)
    if not who["pcOutlets"]:
        raise HTTPException(status_code=403, detail="Only a PC is given the folders of the outlets they upload for.")
    email = command.googleEmail.strip().lower()
    if not _EMAIL.match(email):
        raise HTTPException(status_code=422, detail="Give the email of your Google account.")
    link = _connection_row(connection, tenant_id)
    if link is None or link["connection_status"] != "CONNECTED":
        raise HTTPException(status_code=409, detail="The Project's Google Drive is not connected.")
    with engine.begin() as own:
        set_tenant_context(own, tenant_id)
        own.execute(
            text("INSERT INTO auditcore.p2_drive_people (tenant_id, actor_id, google_email) VALUES (:t, :a, :e) "
                 "ON CONFLICT (tenant_id, actor_id) DO UPDATE SET google_email=EXCLUDED.google_email, "
                 "updated_at_utc=now()"), {"t": tenant_id, "a": principal.subject, "e": email},
        )
    linked = connected_client(engine, tenant_id)
    if linked is None:
        raise HTTPException(status_code=409, detail="The Project's Google Drive is not connected.")
    try:
        ensure_shares(engine, tenant_id, linked[0], only_actor=principal.subject)
    except DriveError as exc:
        logger.warning("p2_drive_access_failed", tenant_id=tenant_id, actor_id=principal.subject, error=str(exc))
        raise HTTPException(status_code=502, detail="Google Drive could not share the folders just now. "
                                                    "Try again in a few minutes.") from exc
    with engine.begin() as own:
        set_tenant_context(own, tenant_id)
        return my_access(own, tenant_id, _connection_row(own, tenant_id), principal.subject, who["pcOutlets"])


@router.put("/tenants/{tenant_id}/integrations/google-drive/settings")
def set_drive_settings(
    tenant_id: str,
    command: DriveSettingsCommand,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    """The Project's Drive settings (an administrator): how many days after a journey is closed
    its folder goes to the archive, when the daily run starts (India time) and whether it runs
    at all, and which outlets use Drive."""
    who = _caller(connection, tenant_id, principal, client, _UPDATE)
    if not who["admin"]:
        raise HTTPException(status_code=403, detail="Only an administrator changes the Drive settings.")
    link = _connection_row(connection, tenant_id)
    if link is None:
        raise HTTPException(status_code=409, detail="The Project's Google Drive is not connected.")
    sent = command.model_fields_set
    values: dict[str, Any] = {}
    if command.retentionDays is not None:
        values["retention_days"] = command.retentionDays
    if command.dailyRunTime is not None:
        values["daily_run_time"] = time.fromisoformat(command.dailyRunTime)
    if command.dailyRunEnabled is not None:
        values["daily_run_enabled"] = command.dailyRunEnabled
    if "outletIds" in sent:
        known = {str(o["outlet_id"]) for o in outlets_with_pcs(connection, tenant_id)}
        chosen = None if command.outletIds is None else sorted({str(o) for o in command.outletIds})
        if chosen is not None and not set(chosen) <= known:
            raise HTTPException(status_code=422, detail="An outlet chosen is not one of this Project's.")
        values["outlet_ids"] = chosen
    if values:
        sets = ", ".join(f"{k}=CAST(:{k} AS uuid[])" if k == "outlet_ids" else f"{k}=:{k}" for k in values)
        connection.execute(
            text(f"UPDATE auditcore.p2_drive_connections SET {sets}, updated_at_utc=now() WHERE tenant_id=:t"),
            {**values, "t": tenant_id},
        )
        link = _connection_row(connection, tenant_id)
    return _public_settings(link)


@router.post("/tenants/{tenant_id}/integrations/google-drive/connect")
def connect_drive(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    """Where to send the browser to approve as the Project's Google account (an administrator)."""
    who = _caller(connection, tenant_id, principal, client, _UPDATE)
    if not who["admin"]:
        raise HTTPException(status_code=403, detail="Only an administrator connects the Project's Google Drive.")
    settings = _settings_or_503()
    state = google_drive.sign_state(settings, tenant_id=tenant_id, actor_id=principal.subject)
    return {"authUrl": google_drive.consent_url(settings, state)}


def _link_pc(engine: Engine, settings: DriveSettings, tenant_id: str, actor_id: str, code: str) -> str:
    """A PC's own approval (2026-11-26): their refresh token sealed and kept, so Verigence can
    move to the Project's account the files they put in Drive. Returns the outcome word."""
    try:
        tokens = google_drive.exchange_code(settings, code)
        refresh_token = str(tokens.get("refresh_token") or "")
        if not refresh_token:
            return "pc-no-offline-access"
        own = open_client(settings, refresh_token)
        email = str(own.account_email() or "").strip().lower()
        own.close()
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            link = _connection_row(connection, tenant_id)
            if link is None or not actor_id:
                return "pc-failed"
            if email and email == _account(link):
                return "pc-project-account"
            connection.execute(
                text(
                    """
                    INSERT INTO auditcore.p2_drive_people (tenant_id, actor_id, google_email, refresh_token_sealed,
                        linked_google_email, linked_at_utc, link_status, link_error)
                    VALUES (:t, :a, :e, :sealed, :e, now(), 'LINKED', NULL)
                    ON CONFLICT (tenant_id, actor_id) DO UPDATE SET
                        refresh_token_sealed=EXCLUDED.refresh_token_sealed, linked_google_email=EXCLUDED.linked_google_email,
                        linked_at_utc=now(), link_status='LINKED', link_error=NULL, updated_at_utc=now()
                    """
                ),
                {"t": tenant_id, "a": actor_id, "e": email, "sealed": google_drive.seal(settings, refresh_token)},
            )
    except Exception:
        logger.warning("p2_drive_pc_link_failed", tenant_id=tenant_id, actor=actor_id, exc_info=True)
        return "pc-failed"
    logger.info("p2_drive_pc_linked", tenant_id=tenant_id, actor=actor_id, account=email)
    return "pc-connected"


@router.get("/integrations/google-drive/callback", include_in_schema=False)
def drive_callback(
    engine: Annotated[Engine, Depends(get_engine)],
    code: Annotated[str | None, Query()] = None,
    state: Annotated[str | None, Query()] = None,
    error: Annotated[str | None, Query()] = None,
) -> RedirectResponse:
    """Google sends the browser back here after the approval. It carries no Verigence login:
    the signed state says which Project asked and who. The refresh token is sealed and kept;
    the browser goes back to Verigence with the outcome. One Google account may be the Drive
    of several Projects: each has its own Project folder in it."""
    settings = _settings_or_503()
    asked = google_drive.read_state(settings, state or "")

    def back(outcome: str) -> RedirectResponse:
        # The page the browser lands on shows the Project the person has open in Verigence,
        # which need not be the one that asked: the answer says which Project it is about.
        about = {"drive": outcome, **({"project": asked["tenant_id"]} if asked and asked["tenant_id"] else {}),
                 **({"view": "storage"} if outcome.startswith("pc-") else {})}
        separator = "&" if "?" in settings.return_url else "?"
        return RedirectResponse(f"{settings.return_url}{separator}{urlencode(about)}", status_code=303)

    if asked is None or not asked["tenant_id"]:
        return back("expired")
    if error or not code:
        return back("declined" if asked.get("purpose") != "pc" else "pc-declined")
    tenant_id = asked["tenant_id"]
    if asked.get("purpose") == "pc":
        return back(_link_pc(engine, settings, tenant_id, asked["actor_id"], code))
    try:
        tokens = google_drive.exchange_code(settings, code)
        refresh_token = str(tokens.get("refresh_token") or "")
        if not refresh_token:
            return back("no-offline-access")
        drive = open_client(settings, refresh_token)
        email, start = drive.account_email(), drive.start_page_token()
        with engine.begin() as connection:
            set_tenant_context(connection, tenant_id)
            if connection.execute(
                text("SELECT 1 FROM auditcore.projects WHERE tenant_id=:t"), {"t": tenant_id},
            ).first() is None:
                return back("expired")
            before = _connection_row(connection, tenant_id)
            same = before is not None and before["google_email"] == email
            connection.execute(
                text(
                    """
                    INSERT INTO auditcore.p2_drive_connections (tenant_id, google_email, refresh_token_sealed,
                        changes_token, connected_by_actor_id)
                    VALUES (:t, :email, :sealed, :token, :actor)
                    ON CONFLICT (tenant_id) DO UPDATE SET
                        google_email=EXCLUDED.google_email, refresh_token_sealed=EXCLUDED.refresh_token_sealed,
                        connection_status='CONNECTED', last_error=NULL,
                        connected_by_actor_id=EXCLUDED.connected_by_actor_id, connected_at_utc=now(),
                        updated_at_utc=now(),
                        root_folder_id = CASE WHEN :same THEN auditcore.p2_drive_connections.root_folder_id END,
                        archive_folder_id = CASE WHEN :same THEN auditcore.p2_drive_connections.archive_folder_id END,
                        changes_token = CASE WHEN :same THEN COALESCE(auditcore.p2_drive_connections.changes_token,
                                                                       EXCLUDED.changes_token)
                                             ELSE EXCLUDED.changes_token END
                    """
                ),
                {"t": tenant_id, "email": email, "sealed": google_drive.seal(settings, refresh_token),
                 "token": start, "actor": asked["actor_id"], "same": same},
            )
            if before is not None and not same:
                # Another account: its Drive has none of the folders made in the first one.
                connection.execute(
                    text("UPDATE auditcore.p2_drive_folders SET gone_at_utc=now(), updated_at_utc=now() "
                         "WHERE tenant_id=:t AND gone_at_utc IS NULL"), {"t": tenant_id},
                )
        ensure_tree(engine, tenant_id, drive)
    except Exception:
        logger.warning("p2_drive_connect_failed", tenant_id=tenant_id, exc_info=True)
        return back("failed")
    logger.info("p2_drive_connected", tenant_id=tenant_id, account=email)
    return back("connected")


@router.post("/tenants/{tenant_id}/drive/runs", status_code=201)
def start_drive_run(
    tenant_id: str,
    command: DriveRunCommand,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    """Take the files waiting in Drive. A PC submits an outlet they upload for; a Team Lead,
    PM, Executive or Reviewer asks for a day of upload and an outlet, a dealership, or
    everything they are mapped to (an administrator: the Project)."""
    who = _caller(connection, tenant_id, principal, client, _UPDATE)
    link = _connection_row(connection, tenant_id)
    if link is None or link["connection_status"] != "CONNECTED":
        raise HTTPException(status_code=409, detail="The Project's Google Drive is not connected.")
    mode = (command.mode or "NOW").strip().upper()
    if mode not in ("NOW", "BATCH"):
        raise HTTPException(status_code=422, detail="mode is NOW or BATCH.")
    outlet_id = str(command.outletId) if command.outletId else None
    places = {str(o["outlet_id"]): o for o in outlets_with_pcs(connection, tenant_id)}
    if outlet_id and outlet_id not in places:
        raise HTTPException(status_code=404, detail="Outlet not found in this Project.")
    if who["lead"] and (outlet_id is None or outlet_id in who["leadOutlets"]):
        trigger = "ON_DEMAND"
        of_dealer = [o for o in places.values() if str(o["dealer_id"]) == str(command.dealerId)]
        if command.dealerId and not any(str(o["outlet_id"]) in who["leadOutlets"] for o in of_dealer):
            raise HTTPException(status_code=404, detail="Dealership not found in your Project scope.")
        wide = who["admin"] or connection.execute(
            text("SELECT 1 FROM auditcore.business_assignments WHERE tenant_id=:t AND security_actor_id=:a "
                 "AND assignment_status='ACTIVE' AND effective_from <= now() "
                 "AND (effective_to IS NULL OR effective_to >= now()) AND dealer_id IS NULL LIMIT 1"),
            {"t": tenant_id, "a": principal.subject},
        ).first() is not None
        if not outlet_id and not command.dealerId and not wide:
            raise HTTPException(status_code=422, detail="Choose a dealership or an outlet you are mapped to.")
        if command.dealerId and not outlet_id and not wide and any(
                str(o["outlet_id"]) not in who["leadOutlets"] for o in of_dealer):
            raise HTTPException(status_code=422, detail="Choose an outlet: you are not mapped to the whole dealership.")
    elif outlet_id and outlet_id in who["pcOutlets"]:
        trigger = "PC_SUBMIT"
    else:
        raise HTTPException(status_code=403, detail="Choose an outlet you upload for.")
    run = request_run(
        connection, tenant_id=tenant_id, trigger=trigger, actor_id=principal.subject,
        role="PC" if trigger == "PC_SUBMIT" else who["role"], name=command.requestedByName,
        dealer_id=None if outlet_id else command.dealerId, outlet_id=command.outletId,
        upload_date=None if trigger == "PC_SUBMIT" else command.day, mode=mode,
    )
    return _public_run(run)


def _visible(run: dict[str, Any], who: dict[str, Any], places: dict[str, Any], actor_id: str) -> bool:
    if who["admin"] or run["requested_by_actor_id"] == actor_id:
        return True
    if run["outlet_id"]:
        return str(run["outlet_id"]) in who["outlets"]
    if run["dealer_id"]:
        return any(str(places[o]["dealer_id"]) == str(run["dealer_id"]) for o in who["leadOutlets"] if o in places)
    return who["lead"]


@router.get("/tenants/{tenant_id}/drive/runs")
def list_drive_runs(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, Any]:
    """The runs the caller may see, newest first: their own, their outlets', and for a lead
    the Project-wide ones (the end of the day)."""
    who = _caller(connection, tenant_id, principal, client, _READ)
    places = {str(o["outlet_id"]): o for o in outlets_with_pcs(connection, tenant_id)}
    rows = [dict(r) for r in connection.execute(
        text("SELECT * FROM auditcore.p2_drive_runs WHERE tenant_id=:t ORDER BY requested_at_utc DESC LIMIT 300"),
        {"t": tenant_id},
    ).mappings().all()]
    items = [_public_run(r) for r in rows if _visible(r, who, places, principal.subject)][:limit]
    return {"items": items, "inProgress": sum(1 for r in items if r["status"] in ("REQUESTED", "RUNNING", "READING"))}


@router.get("/tenants/{tenant_id}/drive/runs/{run_id}")
def get_drive_run(
    tenant_id: str,
    run_id: UUID,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    """The report of a run, limited to the outlets the caller is mapped to."""
    who = _caller(connection, tenant_id, principal, client, _READ)
    report = run_report(connection, tenant_id=tenant_id, run_id=run_id)
    if not who["admin"]:
        report["customers"] = [c for c in report["customers"] if c["outletId"] in who["outlets"]]
        if not report["customers"] and report["run"]["requestedBy"] != principal.subject:
            raise HTTPException(status_code=404, detail="Drive run not found.")
    return report


@router.get("/tenants/{tenant_id}/drive/search")
def search_drive(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
    q: Annotated[str, Query(min_length=1, max_length=80)],
) -> dict[str, Any]:
    """Customer folders by customer name or OTF number, every day and run, in the
    caller's outlets."""
    who = _caller(connection, tenant_id, principal, client, _READ)
    return search_customers(connection, tenant_id=tenant_id, query=q,
                            outlets=None if who["admin"] else set(who["outlets"]))


@router.get("/tenants/{tenant_id}/drive/files")
def list_drive_files(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
    day: Annotated[date | None, Query(alias="date")] = None,
    outlet_id: Annotated[UUID | None, Query(alias="outletId")] = None,
    waiting_only: Annotated[bool, Query(alias="waitingOnly")] = False,
) -> dict[str, Any]:
    """The record: every file put in Drive on a day (today by default) in the caller's
    outlets, with what became of it; or only the ones still waiting to be taken."""
    who = _caller(connection, tenant_id, principal, client, _READ)
    day = day or ist_today()
    files = [dict(r) for r in connection.execute(
        text(_FILE_SQL + """
             WHERE f.tenant_id=:t AND f.outlet_id IS NOT NULL
               AND (CAST(:outlet AS uuid) IS NULL OR f.outlet_id=CAST(:outlet AS uuid))
               AND ((:waiting AND f.file_status IN ('NEW', 'WAITING')) OR (NOT :waiting AND f.upload_date=:day))
             ORDER BY f.outlet_id, cf.folder_name, f.file_name LIMIT 2000"""),
        {"t": tenant_id, "outlet": outlet_id, "waiting": waiting_only, "day": day},
    ).mappings().all() if str(r["outlet_id"]) in who["outlets"]]
    rows, _, totals = _figures(connection, tenant_id, files, since=None)
    return {
        "date": day.isoformat(), "totals": totals,
        "files": [{
            "outletId": str(r["outlet_id"]), "customerFolder": r["customer_folder"], "bookingNumber": r["booking_number"],
            "journeyId": str(r["journey_id"]) if r["journey_id"] else None, "journeyReference": r["placed_reference"],
            **_public_file(r),
        } for r in rows],
    }


@router.get("/tenants/{tenant_id}/drive/free-up")
def drive_free_up(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
    actor_id: Annotated[str | None, Query(alias="actorId")] = None,
) -> dict[str, Any]:
    """The caller's own files in the Project's Drive that are safe to delete, to free their
    Google storage (2026-11-26); for a lead, also each PC of their outlets, and one PC's list
    (``actorId``)."""
    who = _caller(connection, tenant_id, principal, client, _READ)
    link = _connection_row(connection, tenant_id)
    people = _people(connection, tenant_id)
    mine = free_up(connection, tenant_id, link, google_email=people.get(principal.subject))
    body: dict[str, Any] = {"connected": link is not None, "account": _account(link) or None, "mine": mine,
                            "myLink": my_link(connection, tenant_id, principal.subject)}
    if who["lead"]:
        body["pcs"] = free_up_overview(connection, tenant_id, link, who["outlets"])
        if actor_id:
            body["pc"] = {"actorId": actor_id, **free_up(connection, tenant_id, link,
                                                         google_email=people.get(actor_id), outlets=who["outlets"])}
    return body


@router.post("/tenants/{tenant_id}/drive/free-up/check")
def drive_free_up_check(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    engine: Annotated[Engine, Depends(get_engine)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    """"Check again": ask Drive now about the caller's own files (whose they are, and which
    the caller has deleted since), then their list as it stands."""
    _caller(connection, tenant_id, principal, client, _READ)
    email = _people(connection, tenant_id).get(principal.subject)
    if not email:
        raise HTTPException(status_code=409, detail="Ask for your Drive folders first: no Google account is on record.")
    try:
        checked = check_files(engine, tenant_id, limit=_CHECK_ON_ASKING, google_email=email,
                              actor_id=principal.subject)
    except DriveAuthorizationLost as exc:
        raise HTTPException(status_code=503, detail="The Project's Google Drive needs to be connected again.") from exc
    link = _connection_row(connection, tenant_id)
    return {"checked": checked, "mine": free_up(connection, tenant_id, link, google_email=email)}


@router.post("/tenants/{tenant_id}/drive/my-google/connect")
def connect_my_google(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    """Where to send the browser for the PC's own one-time approval (2026-11-26)."""
    _caller(connection, tenant_id, principal, client, _READ)
    if _connection_row(connection, tenant_id) is None:
        raise HTTPException(status_code=409, detail="The Project's Google Drive is not connected.")
    settings = _settings_or_503()
    state = google_drive.sign_state(settings, tenant_id=tenant_id, actor_id=principal.subject, purpose="pc")
    return {"authUrl": google_drive.consent_url(settings, state)}


@router.post("/tenants/{tenant_id}/drive/my-google/free-up")
def free_up_my_storage(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    engine: Annotated[Engine, Depends(get_engine)],
) -> dict[str, Any]:
    """"Free up my storage": move to the Project's account, now, the next files of the caller's
    that Verigence has taken (a short batch a call; ``left`` says whether to call again).

    No database connection is held while Google is being talked to: the request's own
    connection, left open in a transaction for the whole of it, was closed by the database
    (live 10 Dec 2026: the work was done and the call still answered HTTP 500)."""
    with engine.begin() as connection:
        _caller(connection, tenant_id, principal, client, _READ)
        if my_link(connection, tenant_id, principal.subject)["status"] != "LINKED":
            raise HTTPException(status_code=409, detail="Connect your Google account first.")
    try:
        done = hand_over(engine, tenant_id, actor_id=principal.subject, limit=_HAND_OVER_ON_ASKING,
                         seconds=_HAND_OVER_SECONDS_ON_ASKING)
    except DriveAuthorizationLost as exc:
        raise HTTPException(status_code=503, detail="The Project's Google Drive needs to be connected again.") from exc
    with engine.begin() as connection:
        set_tenant_context(connection, tenant_id)
        return {**done, "myLink": my_link(connection, tenant_id, principal.subject)}


@router.delete("/tenants/{tenant_id}/drive/my-google")
def disconnect_my_google(
    tenant_id: str,
    principal: Annotated[HumanPrincipal, Depends(get_human_principal)],
    client: Annotated[SecurityAuthorizationClient, Depends(get_security_authorization_client)],
    connection: Annotated[Connection, Depends(get_connection)],
) -> dict[str, Any]:
    """The PC's own approval forgotten: Verigence no longer acts on their Google account."""
    _caller(connection, tenant_id, principal, client, _READ)
    connection.execute(
        text("UPDATE auditcore.p2_drive_people SET refresh_token_sealed=NULL, link_status=NULL, link_error=NULL, "
             "updated_at_utc=now() WHERE tenant_id=:t AND actor_id=:a"), {"t": tenant_id, "a": principal.subject},
    )
    return my_link(connection, tenant_id, principal.subject)
