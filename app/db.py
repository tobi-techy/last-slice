"""SQLite schema, migrations, and connection helpers.

Every fact Last Slice knows lives in one file under ``$LAST_SLICE_DATA``. That is
the whole persistence story: the Sprite forgets the process, the disk keeps the
memory, and a cold wake finds the ledger exactly where it left it.
"""

from __future__ import annotations

import os
import pathlib
import sqlite3
from datetime import datetime, timezone
from typing import Any

DEFAULT_SETTINGS: dict[str, str] = {
    "thanksgiving_mode": "0",
    "weekly_slices": "3",
    "weekly_capacity_hours": "12",
    "preapproved_categories": "",
    "auto_send": "0",
    "chat_replies": "1",
}

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS claimants (
    id              INTEGER PRIMARY KEY,
    handle          TEXT    NOT NULL UNIQUE,
    display_name    TEXT    NOT NULL,
    email           TEXT    NOT NULL DEFAULT '',
    relationship    TEXT    NOT NULL DEFAULT 'stranger',
    notes           TEXT    NOT NULL DEFAULT '',
    first_seen      TEXT    NOT NULL,
    claims_made     INTEGER NOT NULL DEFAULT 0,
    claims_granted  INTEGER NOT NULL DEFAULT 0,
    claims_denied   INTEGER NOT NULL DEFAULT 0,
    last_claim_at   TEXT,
    tags            TEXT    NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS claims (
    id              INTEGER PRIMARY KEY,
    claimant_id     INTEGER NOT NULL REFERENCES claimants(id) ON DELETE CASCADE,
    source          TEXT    NOT NULL,
    raw_text        TEXT    NOT NULL DEFAULT '',
    ask_summary     TEXT    NOT NULL DEFAULT '',
    category        TEXT    NOT NULL DEFAULT 'favor',
    stake           TEXT    NOT NULL DEFAULT 'medium',
    score           REAL    NOT NULL DEFAULT 0,
    factors         TEXT    NOT NULL DEFAULT '{}',
    verdict         TEXT    NOT NULL DEFAULT 'borderline',
    reason          TEXT    NOT NULL DEFAULT '',
    draft_reply     TEXT    NOT NULL DEFAULT '',
    status          TEXT    NOT NULL DEFAULT 'held',
    public_label    TEXT    NOT NULL DEFAULT '',
    subject         TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL,
    decided_at      TEXT,
    decided_by      TEXT,
    external_ref    TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_claims_claimant ON claims(claimant_id);
CREATE INDEX IF NOT EXISTS idx_claims_created  ON claims(created_at);
CREATE INDEX IF NOT EXISTS idx_claims_status   ON claims(status);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id              INTEGER PRIMARY KEY,
    claim_id        INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    public_label    TEXT    NOT NULL,
    verdict         TEXT    NOT NULL,
    score           REAL    NOT NULL,
    reason          TEXT    NOT NULL,
    created_at      TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ledger_created ON ledger_entries(created_at);

CREATE TABLE IF NOT EXISTS commitments (
    id              INTEGER PRIMARY KEY,
    claim_id        INTEGER REFERENCES claims(id) ON DELETE SET NULL,
    title           TEXT    NOT NULL,
    hours           REAL    NOT NULL,
    week            TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key             TEXT PRIMARY KEY,
    value           TEXT NOT NULL
);
"""

SCHEMA_V2 = """
ALTER TABLE claims ADD COLUMN delivery TEXT;
"""

SCHEMA_V3 = """
ALTER TABLE claimants ADD COLUMN phone TEXT NOT NULL DEFAULT '';
ALTER TABLE claimants ADD COLUMN imessage_conversation_id TEXT NOT NULL DEFAULT '';
ALTER TABLE claims ADD COLUMN reply_status TEXT NOT NULL DEFAULT '';
ALTER TABLE claims ADD COLUMN reply_error TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS imessage_events (
    event_id        TEXT PRIMARY KEY,
    event_type      TEXT NOT NULL DEFAULT '',
    received_at     TEXT NOT NULL
);
"""

SCHEMA_V4 = """
ALTER TABLE claims ADD COLUMN mail_message_id TEXT NOT NULL DEFAULT '';
ALTER TABLE claims ADD COLUMN thread_ref TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS claim_messages (
    id              INTEGER PRIMARY KEY,
    claim_id        INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    source          TEXT    NOT NULL DEFAULT '',
    direction       TEXT    NOT NULL DEFAULT 'in',
    body            TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_claim_messages_claim ON claim_messages(claim_id);
"""

SCHEMA_V5 = """
ALTER TABLE claims ADD COLUMN forwarded_by TEXT NOT NULL DEFAULT '';
"""

# One row per claimant: the agent that belongs to that number, with its own short
# read of the person and how many turns it has taken. A new table rather than a
# column, so it lands on the live database without touching a populated claims
# table, and `IF NOT EXISTS` keeps the migration safe to run twice.
SCHEMA_V6 = """
CREATE TABLE IF NOT EXISTS claimant_agents (
    id              INTEGER PRIMARY KEY,
    claimant_id     INTEGER NOT NULL UNIQUE REFERENCES claimants(id) ON DELETE CASCADE,
    read            TEXT    NOT NULL DEFAULT '',
    updated_at      TEXT    NOT NULL DEFAULT '',
    turns           INTEGER NOT NULL DEFAULT 0
);
"""

# One row per message the read-only inbox reader has looked at, keyed by Gmail's
# own message id so a restart, a re-poll, or a second process can never file the
# same message twice. `filed` says whether it became an ask; the text itself
# stays in `claims`, behind the desk's token, and never reaches a public page.
SCHEMA_V7 = """
CREATE TABLE IF NOT EXISTS inbox_messages (
    message_id      TEXT PRIMARY KEY,
    thread_id       TEXT    NOT NULL DEFAULT '',
    sender          TEXT    NOT NULL DEFAULT '',
    subject         TEXT    NOT NULL DEFAULT '',
    filed           INTEGER NOT NULL DEFAULT 0,
    claim_id        INTEGER,
    score           REAL    NOT NULL DEFAULT 0,
    received_at     TEXT    NOT NULL DEFAULT '',
    read_at         TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_inbox_read ON inbox_messages(read_at);
"""

MIGRATIONS: list[str] = [SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5, SCHEMA_V6, SCHEMA_V7]


def data_dir() -> pathlib.Path:
    """Where state lives. Read at call time so tests and the Sprite can point it anywhere."""
    return pathlib.Path(os.environ.get("LAST_SLICE_DATA", "./data")).expanduser().resolve()


def db_path() -> pathlib.Path:
    return data_dir() / "last_slice.db"


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    conn = connect()
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
            conn.executescript(script)
            conn.execute(f"PRAGMA user_version={number}")
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (key, value))
        conn.commit()
    finally:
        conn.close()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return utcnow().isoformat(timespec="seconds")


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def get_setting(conn: sqlite3.Connection, key: str, default: str | None = None) -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return DEFAULT_SETTINGS.get(key, default or "")
    return row["value"]


def set_setting(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
    conn.commit()


def all_settings(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    settings = dict(DEFAULT_SETTINGS)
    settings.update({row["key"]: row["value"] for row in rows})
    return settings


def setting_int(conn: sqlite3.Connection, key: str) -> int:
    try:
        return int(float(get_setting(conn, key)))
    except (TypeError, ValueError):
        return int(float(DEFAULT_SETTINGS.get(key, "0")))


def setting_float(conn: sqlite3.Connection, key: str) -> float:
    try:
        return float(get_setting(conn, key))
    except (TypeError, ValueError):
        return float(DEFAULT_SETTINGS.get(key, "0"))


def setting_bool(conn: sqlite3.Connection, key: str) -> bool:
    return get_setting(conn, key).strip().lower() in {"1", "true", "yes", "on"}


def setting_list(conn: sqlite3.Connection, key: str) -> list[str]:
    raw = get_setting(conn, key)
    return [part.strip() for part in raw.split(",") if part.strip()]
