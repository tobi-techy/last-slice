#!/usr/bin/env python3
"""The iMessage door: a read-only bridge from a Mac's Messages database to Last Slice.

An ask that arrives by iMessage is the real thing: no form, no paste, no typed
name. This script watches `~/Library/Messages/chat.db`, reads only what arrives
from other people, and files each message through the same intake the desk form
uses (`POST /api/intake/manual`). The agent then scores it exactly as it scores
an email.

Three rules hold everywhere below:

* `chat.db` is opened read-only (`mode=ro&immutable=1`) and is never written,
  copied, or checkpointed.
* A message body never leaves the Mac except as the `text` it posts to Last
  Slice. Logs carry the sender, the length, and the claim id, never the words.
* Every failure — a locked database, no Full Disk Access, a cold Sprite — is one
  logged line and the next poll.

Text lives in `message.text` on older macOS and in `message.attributedBody`, an
NSArchiver typedstream blob, on modern macOS. Both are read.

Usage:
    python3 tools/imessage_bridge.py --once
    python3 tools/imessage_bridge.py --watch --interval 5
    python3 tools/imessage_bridge.py --once --dry-run

Environment:
    LAST_SLICE_URL       base URL of the app (default http://127.0.0.1:8080)
    LAST_SLICE_TOKEN     sent as X-Last-Slice-Token when the app asks for it
    IMESSAGE_DB          override the chat.db path (synthetic databases, tests)
    IMESSAGE_STATE       override the watermark file
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import pathlib
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

DEFAULT_DB = pathlib.Path.home() / "Library" / "Messages" / "chat.db"
DEFAULT_STATE = pathlib.Path.home() / ".local" / "state" / "last-slice" / "imessage-watermark.json"
DEFAULT_URL = "http://127.0.0.1:8080"
ADDRESSBOOK = pathlib.Path.home() / "Library" / "Application Support" / "AddressBook"

BATCH_LIMIT = 50
POST_TIMEOUT = 15
CONTACT_REFRESH_SECONDS = 300

LOG = logging.getLogger("last-slice.imessage")


# --------------------------------------------------------------- reading chat.db


@dataclass(frozen=True)
class Inbound:
    """One message from someone else, already reduced to the two things we post."""

    rowid: int
    handle: str
    text: str


def open_readonly(path: pathlib.Path, immutable: bool = True) -> sqlite3.Connection:
    """Open a SQLite file without ever writing to it."""
    target = pathlib.Path(path).expanduser()
    query = "file:%s?mode=ro" % urllib.parse.quote(str(target))
    if immutable:
        query += "&immutable=1"
    return sqlite3.connect(query, uri=True, timeout=5.0)


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {row[1] for row in conn.execute("PRAGMA table_info(%s)" % table)}
    except sqlite3.Error:
        return set()


_LENGTH_TAGS = {0x81: 2, 0x82: 3, 0x83: 4}


def _read_length_prefixed(blob: bytes, pos: int) -> str:
    """Read a typedstream string at `pos`, or "" when the bytes there are not one."""
    if pos < 0 or pos >= len(blob):
        return ""
    tag = blob[pos]
    if tag in _LENGTH_TAGS:
        width = _LENGTH_TAGS[tag]
        pos += 1
        if pos + width > len(blob):
            return ""
        length = int.from_bytes(blob[pos : pos + width], "little")
        pos += width
    elif tag < 0x80:
        length = tag
        pos += 1
    else:
        return ""
    if length <= 0 or pos + length > len(blob):
        return ""
    try:
        text = blob[pos : pos + length].decode("utf-8")
    except UnicodeDecodeError:
        return ""
    if not _plausible_text(text):
        return ""
    return text.strip()


def _plausible_text(text: str) -> bool:
    if not text.strip():
        return False
    control = sum(1 for char in text if ord(char) < 0x20 and char not in "\n\t")
    return control == 0


def decode_attributed_body(blob: bytes | None) -> str:
    """Pull the plain text out of the typedstream blob modern macOS writes.

    The blob is an NSArchiver serialisation of an attributed string: class
    definitions, then the string instance, then a length-prefixed UTF-8 payload.
    Exact preamble length varies by macOS version, so every offset just past a
    `NSString` class reference is tried and the reading must look like text; a
    candidate followed by the typedstream end-of-object byte wins.
    """
    if not blob:
        return ""
    if isinstance(blob, str):
        blob = blob.encode("utf-8", "replace")

    anchors = []
    start = 0
    while True:
        found = blob.find(b"NSString", start)
        if found < 0:
            break
        anchors.append(found)
        start = found + 1

    fallback = ""
    for anchor in anchors:
        base = anchor + len(b"NSString")
        for delta in range(1, 15):
            text = _read_length_prefixed(blob, base + delta)
            if not text:
                continue
            end = base + delta
            if blob[end] in _LENGTH_TAGS:
                end += 1 + _LENGTH_TAGS[blob[end]]
            else:
                end += 1
            end += len(text.encode("utf-8"))
            if end < len(blob) and blob[end] == 0x86:
                return text
            fallback = fallback or text
    return fallback


def read_new(conn: sqlite3.Connection, after_rowid: int, limit: int = BATCH_LIMIT) -> list[Inbound]:
    """Every message from someone else, newer than the watermark, oldest first."""
    message_columns = columns(conn, "message")
    filters = ["m.ROWID > ?", "m.is_from_me = 0", "(m.text IS NOT NULL OR m.attributedBody IS NOT NULL)"]
    if "associated_message_type" in message_columns:
        filters.append("COALESCE(m.associated_message_type, 0) = 0")
    if "item_type" in message_columns:
        filters.append("COALESCE(m.item_type, 0) = 0")

    sql = (
        "SELECT m.ROWID AS rowid, COALESCE(h.id, '') AS handle, m.text AS body, "
        "m.attributedBody AS attributed "
        "FROM message AS m LEFT JOIN handle AS h ON h.ROWID = m.handle_id "
        "WHERE " + " AND ".join(filters) + " ORDER BY m.ROWID ASC LIMIT ?"
    )
    rows = conn.execute(sql, (after_rowid, limit)).fetchall()

    inbound = []
    for rowid, handle, body, attributed in rows:
        text = (body or "").strip() or decode_attributed_body(attributed)
        if not text.strip():
            LOG.info("skip rowid=%s: no readable text", rowid)
            continue
        if not handle:
            LOG.info("skip rowid=%s: no sender handle (group or system message)", rowid)
            continue
        inbound.append(Inbound(rowid=int(rowid), handle=str(handle), text=text))
    return inbound


def newest_rowid(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()
        return int(row[0] or 0)
    except sqlite3.Error:
        return 0


# ------------------------------------------------------------ names for handles


def normalise_handle(handle: str) -> str:
    digits = re.sub(r"\D", "", handle or "")
    if len(digits) >= 7:
        return digits[-10:]
    return (handle or "").strip().lower()


_OWNER_HINTS = ("ZOWNER",)
_PHONE_VALUE_COLUMNS = ("ZFULLNUMBER", "Z26FULLNUMBER", "Z25FULLNUMBER", "ZDIGITS")
_EMAIL_VALUE_COLUMNS = ("ZADDRESS", "Z22ADDRESS", "Z20ADDRESS")


class ContactBook:
    """handle -> display name, from the Mac's AddressBook, with a raw-handle fallback."""

    def __init__(self, root: pathlib.Path | None = None) -> None:
        self.root = pathlib.Path(root) if root else ADDRESSBOOK
        self._names: dict[str, str] = {}
        self.loaded_at = 0.0

    def get(self, handle: str, refresh_after: float = CONTACT_REFRESH_SECONDS) -> str:
        if time.time() - self.loaded_at > refresh_after:
            self.load()
        return self._names.get(normalise_handle(handle), "") or handle

    def load(self) -> dict[str, str]:
        self.loaded_at = time.time()
        names: dict[str, str] = {}
        for path in self._databases():
            try:
                names.update(self._read(path))
            except sqlite3.Error as exc:
                LOG.info("address book %s unreadable: %s", path.name, exc)
            except Exception as exc:  # a corrupt or locked file is a logged line, not a crash
                LOG.info("address book %s skipped: %s", path.name, exc)
        self._names = names
        LOG.debug("address book: %d handles resolved", len(names))
        return names

    def _databases(self) -> list[pathlib.Path]:
        if not self.root.is_dir():
            LOG.info("no address book at %s; using raw handles", self.root)
            return []
        found = sorted(self.root.glob("*.abcddb")) + sorted(self.root.glob("Sources/*.abcddb"))
        return [path for path in found if path.is_file()]

    def _read(self, path: pathlib.Path) -> dict[str, str]:
        conn = open_readonly(path, immutable=False)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "ZABCDRECORD" not in tables:
                return {}
            names = self._record_names(conn)
            resolved: dict[str, str] = {}
            for table, hints in (
                ("ZABCDPHONENUMBER", _PHONE_VALUE_COLUMNS),
                ("ZABCDEMAILADDRESS", _EMAIL_VALUE_COLUMNS),
            ):
                if table not in tables:
                    continue
                for key, name in self._value_pairs(conn, table, hints, names):
                    normalised = normalise_handle(key)
                    if normalised and name:
                        resolved.setdefault(normalised, name)
            return resolved
        finally:
            conn.close()

    def _record_names(self, conn: sqlite3.Connection) -> dict[int, str]:
        record_columns = columns(conn, "ZABCDRECORD")
        if "Z_PK" not in record_columns:
            return {}
        fields = [name for name in ("ZFIRSTNAME", "ZLASTNAME", "ZNICKNAME", "ZORGANIZATION") if name in record_columns]
        if not fields:
            return {}
        table_names: dict[int, str] = {}
        try:
            rows = conn.execute("SELECT Z_PK, %s FROM ZABCDRECORD LIMIT 5000" % ", ".join(fields)).fetchall()
        except sqlite3.Error:
            return {}
        for row in rows:
            person = dict(zip(fields, row[1:]))
            first = (person.get("ZFIRSTNAME") or "").strip()
            last = (person.get("ZLASTNAME") or "").strip()
            nickname = (person.get("ZNICKNAME") or "").strip()
            org = (person.get("ZORGANIZATION") or "").strip()
            display = " ".join(part for part in (first, last) if part) or nickname or org
            if display:
                table_names[int(row[0])] = display
        return table_names

    def _value_pairs(
        self, conn: sqlite3.Connection, table: str, hints: tuple[str, ...], names: dict[int, str]
    ) -> list[tuple[str, str]]:
        table_columns = columns(conn, table)
        owner = next((column for column in _OWNER_HINTS if column in table_columns), "")
        if not owner:
            owner = next((column for column in table_columns if column.upper().endswith("OWNER")), "")
        value = next((column for column in hints if column in table_columns), "")
        if not owner or not value:
            return []
        pairs: list[tuple[str, str]] = []
        try:
            rows = conn.execute(
                "SELECT %s, %s FROM %s WHERE %s IS NOT NULL LIMIT 5000" % (owner, value, table, value)
            ).fetchall()
        except sqlite3.Error:
            return []
        for owner_id, raw in rows:
            name = names.get(int(owner_id or 0), "")
            text = str(raw or "").strip()
            if name and text:
                pairs.append((text, name))
        return pairs


# ------------------------------------------------------------------- posting


def intake_payload(name: str, text: str) -> dict[str, str]:
    """The shape `/api/intake/manual` already accepts, tagged as the iMessage door."""
    return {"name": name, "text": text, "relationship": "", "source": "imessage"}


def post_ask(base_url: str, payload: dict[str, str], token: str = "", timeout: float = POST_TIMEOUT) -> dict:
    url = base_url.rstrip("/") + "/api/intake/manual"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"content-type": "application/json"},
        method="POST",
    )
    if token:
        request.add_header("X-Last-Slice-Token", token)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8") or "{}")


# ------------------------------------------------------------------- the bridge


def load_state(path: pathlib.Path) -> int:
    try:
        data = json.loads(path.read_text())
        return int(data.get("rowid") or 0)
    except FileNotFoundError:
        return 0
    except (ValueError, OSError) as exc:
        LOG.info("state file %s unreadable, starting from the newest message: %s", path, exc)
        return -1


def save_state(path: pathlib.Path, rowid: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps({"rowid": int(rowid), "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))
    os.replace(temporary, path)


@dataclass
class Bridge:
    db_path: pathlib.Path = DEFAULT_DB
    state_path: pathlib.Path = DEFAULT_STATE
    base_url: str = DEFAULT_URL
    token: str = ""
    dry_run: bool = False
    addressbook: pathlib.Path | None = None

    def __post_init__(self) -> None:
        self.contacts = ContactBook(self.addressbook)

    def poll(self) -> int:
        """Deliver every new message once. Returns how many were posted."""
        try:
            conn = open_readonly(self.db_path)
        except sqlite3.Error as exc:
            LOG.warning("cannot open %s read-only: %s (Full Disk Access?)", self.db_path, exc)
            return 0

        try:
            watermark = load_state(self.state_path)
            if watermark < 0:
                watermark = newest_rowid(conn)
                save_state(self.state_path, watermark)
                LOG.info("first run: watermark set to rowid %s, only new messages are filed", watermark)
            messages = read_new(conn, watermark)
        except sqlite3.Error as exc:
            LOG.warning("read failed on %s: %s", self.db_path, exc)
            return 0
        finally:
            conn.close()

        posted = 0
        delivered_to = watermark
        for message in messages:
            name = self.contacts.get(message.handle)
            payload = intake_payload(name, message.text)
            if self.dry_run:
                print(
                    "dry run: rowid={rowid} from={name} handle={handle} chars={chars}".format(
                        rowid=message.rowid, name=name, handle=message.handle, chars=len(message.text)
                    )
                )
                print(message.text)
                print("---")
                delivered_to = message.rowid
                continue
            try:
                result = post_ask(self.base_url, payload, self.token)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:200]
                LOG.warning("rowid=%s rejected by %s (HTTP %s): %s", message.rowid, self.base_url, exc.code, detail)
                break
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                LOG.warning("rowid=%s not delivered (%s); will retry next poll", message.rowid, exc)
                break
            if not result.get("ok"):
                LOG.warning("rowid=%s not accepted: %s", message.rowid, json.dumps(result)[:200])
                break
            posted += 1
            delivered_to = message.rowid
            LOG.info(
                "filed rowid=%s from=%s chars=%s claim=%s score=%s verdict=%s status=%s",
                message.rowid,
                name,
                len(message.text),
                result.get("claim_id"),
                result.get("score"),
                result.get("verdict"),
                result.get("status"),
            )

        if delivered_to != watermark:
            save_state(self.state_path, delivered_to)
        elif not messages:
            LOG.debug("no new messages past rowid %s", watermark)
        return posted

    def watch(self, interval: float) -> None:
        LOG.info("watching %s every %ss; posting to %s", self.db_path, interval, self.base_url)
        while True:
            try:
                self.poll()
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # the loop must outlive any single failure
                LOG.warning("poll failed: %s", exc)
            time.sleep(interval)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="imessage_bridge.py",
        description="File iMessages from a Mac's Messages database into Last Slice. Read-only.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="deliver new messages once and exit (default)")
    mode.add_argument("--watch", action="store_true", help="poll forever")
    parser.add_argument("--interval", type=float, default=5.0, help="seconds between polls with --watch (default 5)")
    parser.add_argument("--dry-run", action="store_true", help="print what would be posted, post nothing")
    parser.add_argument("--db", type=pathlib.Path, default=None, help="chat.db path (default ~/Library/Messages/chat.db)")
    parser.add_argument("--state", type=pathlib.Path, default=None, help="watermark file")
    parser.add_argument("--url", default=None, help="base URL of Last Slice")
    parser.add_argument("--addressbook", type=pathlib.Path, default=None, help="AddressBook folder override")
    parser.add_argument("--verbose", action="store_true", help="log every poll")
    return parser.parse_args(argv)


def build_bridge(args: argparse.Namespace) -> Bridge:
    db_path = args.db or pathlib.Path(os.environ.get("IMESSAGE_DB") or DEFAULT_DB)
    state_path = args.state or pathlib.Path(os.environ.get("IMESSAGE_STATE") or DEFAULT_STATE)
    base_url = args.url or os.environ.get("LAST_SLICE_URL") or DEFAULT_URL
    return Bridge(
        db_path=db_path,
        state_path=state_path,
        base_url=base_url,
        token=os.environ.get("LAST_SLICE_TOKEN", ""),
        dry_run=args.dry_run,
        addressbook=args.addressbook,
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    bridge = build_bridge(args)
    if not bridge.db_path.exists():
        LOG.error("no Messages database at %s; grant Full Disk Access and try again", bridge.db_path)
        return 2
    if args.watch:
        try:
            bridge.watch(args.interval)
        except KeyboardInterrupt:
            LOG.info("stopped")
        return 0
    bridge.poll()
    return 0


if __name__ == "__main__":
    sys.exit(main())
