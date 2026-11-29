"""Claimant profiles: who they are to you, and what they have already taken.

The take-rate is the spine of the product. It answers, with numbers, the question
everyone at a table is too polite to ask: how many times has this person already
had the last slice?
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from . import db

RELATIONSHIP_WEIGHTS: dict[str, float] = {
    "family": 1.0,
    "cofounder": 0.95,
    "team": 0.85,
    "key_customer": 0.85,
    "close_friend": 0.8,
    "investor": 0.7,
    "colleague": 0.6,
    "acquaintance": 0.35,
    "stranger": 0.2,
    "recruiter": 0.15,
    "vendor": 0.15,
}

# How a claimant is named in public. Never a real name, an email, or a handle.
PUBLIC_LABELS: dict[str, str] = {
    "family": "FAMILY",
    "cofounder": "THE CO-FOUNDER",
    "co-founder": "THE CO-FOUNDER",
    "team": "A TEAMMATE",
    "key_customer": "A KEY CUSTOMER",
    "close_friend": "A CLOSE FRIEND",
    "investor": "AN INVESTOR",
    "colleague": "A FORMER COLLEAGUE",
    "acquaintance": "AN ACQUAINTANCE",
    "stranger": "A STRANGER",
    "recruiter": "A RECRUITER",
    "vendor": "A VENDOR",
}

_ALIASES = {
    "co-founder": "cofounder",
    "cofounder": "cofounder",
    "co_founder": "cofounder",
    "founder": "cofounder",
    "business_partner": "cofounder",
    "teammate": "team",
    "coworker": "colleague",
    "ex-colleague": "colleague",
    "former_colleague": "colleague",
    "friend": "close_friend",
    "wife": "family",
    "husband": "family",
    "sister": "family",
    "brother": "family",
    "mother": "family",
    "father": "family",
    "parent": "family",
    "customer": "key_customer",
    "boss": "colleague",
}

HALF_LIFE_DAYS = 30.0
PRIOR_WEIGHT = 0.75

DECIDED = ("auto_granted", "sent", "denied")


def normalize_relationship(value: str | None) -> str:
    key = (value or "").strip().lower().replace(" ", "_")
    key = _ALIASES.get(key, key)
    return key if key in RELATIONSHIP_WEIGHTS else "stranger"


def weight_for(relationship: str) -> float:
    return RELATIONSHIP_WEIGHTS.get(normalize_relationship(relationship), RELATIONSHIP_WEIGHTS["stranger"])


def public_label(relationship: str) -> str:
    return PUBLIC_LABELS.get(normalize_relationship(relationship), PUBLIC_LABELS["stranger"])


def handle_for(name: str | None, email: str | None, fallback: str = "") -> str:
    """A stable internal identity. Emails when we have them, names otherwise."""
    if email and "@" in email:
        return email.strip().lower()
    if name and name.strip():
        return "name:" + name.strip().lower()
    return fallback or "unknown"


def upsert_claimant(
    conn: sqlite3.Connection,
    *,
    name: str,
    email: str = "",
    handle: str | None = None,
    relationship: str | None = None,
    notes: str = "",
    tags: str = "",
    phone: str = "",
    conversation: str = "",
) -> sqlite3.Row:
    """Find a claimant by handle, or create them. Nobody arrives as a blank slate twice."""
    identity = handle or handle_for(name, email)
    row = conn.execute("SELECT * FROM claimants WHERE handle = ?", (identity,)).fetchone()
    stamp = db.now_iso()
    if row is None and email:
        row = conn.execute("SELECT * FROM claimants WHERE email = ? AND email != ''", (email,)).fetchone()
    if row is None and not handle and not email and name.strip():
        # The same person through a different door: they wrote from an address once
        # and arrive as a bare name now, or the other way round. Trust a name only
        # when exactly one claimant carries it, so two people called Sam stay two.
        matches = conn.execute(
            "SELECT * FROM claimants WHERE lower(trim(display_name)) = ?",
            (name.strip().lower(),),
        ).fetchall()
        if len(matches) == 1:
            row = matches[0]
    if row is not None:
        relationship = normalize_relationship(relationship or row["relationship"])
        conn.execute(
            "UPDATE claimants SET display_name = ?, email = COALESCE(NULLIF(?, ''), email), "
            "relationship = ?, notes = CASE WHEN ? = '' THEN notes ELSE ? END, "
            "tags = CASE WHEN ? = '' THEN tags ELSE ? END, "
            "phone = COALESCE(NULLIF(?, ''), phone), "
            "imessage_conversation_id = COALESCE(NULLIF(?, ''), imessage_conversation_id) "
            "WHERE id = ?",
            (
                name or row["display_name"],
                email,
                relationship,
                notes,
                notes,
                tags,
                tags,
                phone,
                conversation,
                row["id"],
            ),
        )
        conn.commit()
        return conn.execute("SELECT * FROM claimants WHERE id = ?", (row["id"],)).fetchone()

    relationship = normalize_relationship(relationship)
    cur = conn.execute(
        "INSERT INTO claimants(handle, display_name, email, relationship, notes, first_seen, tags, "
        "phone, imessage_conversation_id) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (identity, name or identity, email, relationship, notes, stamp, tags, phone, conversation),
    )
    conn.commit()
    return conn.execute("SELECT * FROM claimants WHERE id = ?", (cur.lastrowid,)).fetchone()


def take_rate(
    conn: sqlite3.Connection, claimant_id: int, now: datetime | None = None
) -> tuple[float, int, int]:
    """Recency-weighted share of decided claims this person was granted.

    Returns ``(rate, granted, total)`` where older decisions count for less: a
    grant from three months ago is not evidence about this week.
    """
    now = now or db.utcnow()
    rows = conn.execute(
        "SELECT verdict, status, decided_at FROM claims "
        "WHERE claimant_id = ? AND status IN ('auto_granted', 'sent', 'denied') "
        "AND decided_at IS NOT NULL",
        (claimant_id,),
    ).fetchall()
    evidence = 0.0
    granted_weight = 0.0
    granted = total = 0
    for row in rows:
        decided = db.parse_ts(row["decided_at"]) or now
        age_days = max(0.0, (now - decided).total_seconds() / 86400.0)
        weight = 0.5 ** (age_days / HALF_LIFE_DAYS)
        evidence += weight
        total += 1
        if row["status"] in ("auto_granted", "sent"):
            granted_weight += weight
            granted += 1
    if evidence <= 0:
        return 0.0, 0, 0
    # Half a decision's worth of doubt: one yes should not make somebody a repeat
    # taker, and one decision is not a pattern. Empty accounts stay at zero.
    return granted_weight / (evidence + PRIOR_WEIGHT), granted, total


def sync_counters(conn: sqlite3.Connection, claimant_id: int) -> None:
    """Denormalised totals for the desk. Recomputed from claims, never incremented blind."""
    stats = conn.execute(
        "SELECT COUNT(*) AS made, "
        "SUM(CASE WHEN status IN ('auto_granted', 'sent') THEN 1 ELSE 0 END) AS granted, "
        "SUM(CASE WHEN status = 'denied' THEN 1 ELSE 0 END) AS denied, "
        "MAX(created_at) AS last_claim "
        "FROM claims WHERE claimant_id = ?",
        (claimant_id,),
    ).fetchone()
    conn.execute(
        "UPDATE claimants SET claims_made = ?, claims_granted = ?, claims_denied = ?, "
        "last_claim_at = ? WHERE id = ?",
        (stats["made"] or 0, stats["granted"] or 0, stats["denied"] or 0, stats["last_claim"], claimant_id),
    )
    conn.commit()


def history(conn: sqlite3.Connection, claimant_id: int, limit: int = 8) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, category, ask_summary, score, verdict, status, created_at, decided_at "
        "FROM claims WHERE claimant_id = ? AND status IN ('auto_granted', 'sent', 'denied') "
        "ORDER BY created_at DESC LIMIT ?",
        (claimant_id, limit),
    ).fetchall()


def times_granted(conn: sqlite3.Connection, claimant_id: int, now: datetime | None = None) -> int:
    """Plain count of grants inside the trailing window, for the human sentence."""
    now = now or db.utcnow()
    since = now.timestamp() - 30 * 86400
    count = 0
    for row in conn.execute(
        "SELECT decided_at FROM claims WHERE claimant_id = ? AND status IN ('auto_granted', 'sent')",
        (claimant_id,),
    ):
        stamp = db.parse_ts(row["decided_at"])
        if stamp and stamp.timestamp() >= since:
            count += 1
    return count


def profile(conn: sqlite3.Connection, claimant: sqlite3.Row, now: datetime | None = None) -> dict:
    rate, granted, total = take_rate(conn, claimant["id"], now)
    return {
        "id": claimant["id"],
        "name": claimant["display_name"],
        "relationship": claimant["relationship"],
        "weight": weight_for(claimant["relationship"]),
        "public_label": public_label(claimant["relationship"]),
        "take_rate": round(rate, 4),
        "grants": granted,
        "decisions": total,
        "notes": claimant["notes"],
    }
