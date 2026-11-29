"""The agent's verbs: ingest, decide, publish.

One loop, three steps, no queue in between:

    ingest  -> score, draft a reply, hold it for a human
    decide  -> send / grant / refuse, which writes a commitment and a ledger row
    publish -> the public ledger, anonymised, one row per decision

Everything that leaves the Sprite goes through connectors, and every step is
idempotent enough to survive a restart: a claim that is already decided is never
decided twice, and the ledger is written from the claim row, not from memory.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from typing import Any

from . import claimants, connectors, db, inkbox, llm, scoring, vectors, voice
from .intake import Claim

log = logging.getLogger("lastslice.actions")

HOLD = "held"
SENT = "sent"
AUTO_GRANTED = "auto_granted"
DENIED = "denied"
GRANTED_STATUSES = (SENT, AUTO_GRANTED)
DECIDED_STATUSES = (SENT, AUTO_GRANTED, DENIED)

ACTIONS = ("send", "grant", "refuse")

HOURS_PER_CLAIM: dict[str, float] = {
    "money": 1.0,
    "intro": 0.5,
    "review": 2.0,
    "time": 1.0,
    "event": 2.0,
    "work": 3.0,
    "favor": 1.0,
    "support": 1.0,
}

STAKE_HOURS: dict[str, float] = {"low": 0.7, "medium": 1.0, "high": 1.4}

GITHUB_LABELS = {"grant": "last-slice: granted", "deny": "last-slice: declined"}


def signoff() -> str:
    return os.environ.get("LAST_SLICE_SIGNOFF", "- Tobi")


def public_label_for(claimant: sqlite3.Row) -> str:
    """A stable pseudonym: what they are to you, plus a number that never changes."""
    return f"{claimants.public_label(claimant['relationship'])} ({claimant['id']:02d})"


def hours_for(category: str, stake: str) -> float:
    base = HOURS_PER_CLAIM.get((category or "favor").lower(), 1.0)
    return round(base * STAKE_HOURS.get((stake or "medium").lower(), 1.0), 1)


def _get(conn: sqlite3.Connection, claim_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT c.*, cl.display_name, cl.relationship, cl.email AS claimant_email, "
        "cl.phone, cl.imessage_conversation_id, "
        "cl.claims_made, cl.claims_granted, cl.claims_denied "
        "FROM claims c JOIN claimants cl ON cl.id = c.claimant_id WHERE c.id = ?",
        (claim_id,),
    ).fetchone()


def _initial_status(conn: sqlite3.Connection, verdict: str, category: str, source: str = "") -> str:
    """When the agent may act alone, and when it must wait for a human."""
    if source == "imessage":
        # A text is answered only after a decision; a stranger's first one gets a receipt.
        return HOLD
    if verdict == "grant":
        preapproved = {item.strip().lower() for item in db.setting_list(conn, "preapproved_categories")}
        if (category or "").lower() in preapproved:
            return AUTO_GRANTED
    if verdict == "deny" and db.setting_bool(conn, "auto_send"):
        return DENIED
    return HOLD


def ingest(
    conn: sqlite3.Connection,
    claim: Claim,
    *,
    now: Any = None,
    refine: bool = True,
) -> dict[str, Any]:
    """Score one claim, write the draft, and decide whether it needs a human."""
    now = now or db.utcnow()
    handle = claim.handle or claimants.handle_for(claim.name, claim.email)
    claimant = claimants.upsert_claimant(
        conn,
        name=claim.name,
        email=claim.email,
        handle=handle,
        relationship=claim.relationship,
        phone=claim.phone,
        conversation=claim.conversation,
    )
    category, stake, worth = claim.category, claim.stake, None
    if refine:
        reading = llm.assess(claim.text, claim.subject or "")
        if reading:
            category, stake = reading["category"], reading["stake"]
            worth = reading.get("upside")

    evaluation = scoring.evaluate(
        conn,
        claimant,
        category=category,
        stake=stake,
        upside_override=worth,
        now=now,
    )
    factors = dict(evaluation["factors"])
    reason = evaluation["reason"]
    pack = voice.pack_for(conn)

    if int(claimant["claims_made"] or 0) == 0:
        recognised = vectors.recognise(
            conn,
            f"{claim.category} {claim.ask_summary} {claim.text}",
            exclude_claimant=claimant["id"],
        )
        if recognised:
            factors["recognised"] = recognised
            reason = f"{reason} {voice.similar_line(recognised, pack)}"

    draft = voice.draft_reply(
        verdict=evaluation["verdict"],
        display_name=claimant["display_name"],
        signoff=signoff(),
        factors=factors,
        pack=pack,
        seed=len(claim.text),
    )
    first_contact = int(claimant["claims_made"] or 0) == 0
    if refine and not (claim.source == "imessage" and first_contact):
        draft = voice.refine(draft, pack=pack, name=claimant["display_name"], ask=claim.ask_summary)
    if claim.source == "imessage" and first_contact:
        # The one thing we ever send before a decision: a receipt and the ledger link.
        draft = inkbox.opening_line(claimant["display_name"])

    status = _initial_status(conn, evaluation["verdict"], claim.category, claim.source)
    cur = conn.execute(
        "INSERT INTO claims(claimant_id, source, raw_text, ask_summary, category, stake, score, "
        "factors, verdict, reason, draft_reply, status, public_label, subject, created_at, external_ref) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            claimant["id"],
            claim.source,
            claim.text,
            claim.ask_summary,
            category,
            stake,
            evaluation["score"],
            json.dumps(factors, sort_keys=True),
            evaluation["verdict"],
            reason,
            draft,
            status,
            public_label_for(claimant),
            claim.subject,
            now.isoformat(timespec="seconds"),
            claim.external_ref,
        ),
    )
    conn.commit()
    claim_id = int(cur.lastrowid or 0)
    row = _get(conn, claim_id)
    assert row is not None

    delivery = "held for you"
    if status != HOLD:
        delivery = _finish(conn, row, status, actor="agent", now=now)["delivery"]

    claimants.sync_counters(conn, claimant["id"])
    vectors.remember(conn, claimant)

    return {
        "claim_id": claim_id,
        "claim": _get(conn, claim_id),
        "claimant": claimant,
        "evaluation": evaluation,
        "status": status,
        "delivery": delivery,
    }


def _publish(conn: sqlite3.Connection, row: sqlite3.Row) -> int:
    """One public row. No names, no handles, no message bodies: only the pseudonym and the why."""
    granted = row["status"] in GRANTED_STATUSES
    public_verdict = "grant" if granted else "deny"
    factors = json.loads(row["factors"] or "{}")
    factors["verdict"] = public_verdict
    pack = voice.pack_for(conn)
    reason = voice.reason_line(row["public_label"] or "SOMEONE", factors, pack)
    cur = conn.execute(
        "INSERT INTO ledger_entries(claim_id, public_label, verdict, score, reason, created_at) "
        "VALUES(?, ?, ?, ?, ?, ?)",
        (
            row["id"],
            row["public_label"],
            public_verdict,
            row["score"],
            reason,
            row["decided_at"] or db.now_iso(),
        ),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def _deliver(row: sqlite3.Row, status: str) -> tuple[str, str, str]:
    """Try every door this claim came through. Returns (what happened, reply_status, reply_error)."""
    granted = status in GRANTED_STATUSES
    reply = row["draft_reply"]
    source = row["source"]
    delivered: list[str] = []

    if source == "imessage":
        conversation = row["imessage_conversation_id"] or ""
        if not conversation:
            return "held: drafted only, no iMessage thread on file", "", ""
        ok, error = inkbox.send_reply(conversation, reply)
        if ok:
            return "sent: texted back", "sent", ""
        return f"failed: {error}", "failed", error

    if source in ("email", "manual") and row["claimant_email"]:
        subject = row["subject"] or row["ask_summary"][:70]
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        if connectors.send_email(row["claimant_email"], subject, reply):
            delivered.append("emailed")

    if source == "github" and row["external_ref"].startswith("github:"):
        repo, _, number = row["external_ref"][len("github:") :].partition("#")
        label = GITHUB_LABELS["grant" if granted else "deny"]
        if connectors.github_label(repo, number, label):
            delivered.append("labelled on GitHub")
        if connectors.github_comment(repo, number, reply):
            delivered.append("commented on GitHub")

    if source == "slack" and row["external_ref"].startswith("slack:"):
        parts = row["external_ref"].split(":")
        channel = parts[1] if len(parts) > 2 else ""
        if connectors.slack_message(channel, reply):
            delivered.append("posted in Slack")

    if delivered:
        return "sent: " + ", ".join(delivered), "", ""
    if source in ("email", "manual") and not row["claimant_email"]:
        return "held: drafted only, no email address on file", "", ""
    return "held: drafted only, channel not connected", "", ""


def _finish(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    status: str,
    *,
    actor: str,
    now: Any = None,
) -> dict[str, Any]:
    now = now or db.utcnow()
    stamp = now.isoformat(timespec="seconds")
    conn.execute(
        "UPDATE claims SET status = ?, decided_at = ?, decided_by = ? WHERE id = ?",
        (status, stamp, actor, row["id"]),
    )
    conn.commit()

    if status in GRANTED_STATUSES:
        week = scoring.week_key(now)
        conn.execute(
            "INSERT INTO commitments(claim_id, title, hours, week) VALUES(?, ?, ?, ?)",
            (row["id"], row["ask_summary"][:120] or "Granted ask", hours_for(row["category"], row["stake"]), week),
        )
        conn.commit()

    fresh = _get(conn, row["id"])
    assert fresh is not None
    _publish(conn, fresh)
    claimants.sync_counters(conn, fresh["claimant_id"])
    delivery, reply_status, reply_error = _deliver(fresh, status)
    conn.execute(
        "UPDATE claims SET delivery = ?, reply_status = ?, reply_error = ? WHERE id = ?",
        (delivery, reply_status, reply_error, row["id"]),
    )
    conn.commit()
    return {"claim": _get(conn, row["id"]), "delivery": delivery}


def decide(
    conn: sqlite3.Connection,
    claim_id: int,
    action: str,
    *,
    actor: str = "you",
    reply: str | None = None,
    now: Any = None,
) -> dict[str, Any] | None:
    """A human's word on a held claim. send / grant / refuse, and only once."""
    if action not in ACTIONS:
        raise ValueError(f"unknown action: {action}")
    row = _get(conn, claim_id)
    if row is None:
        return None
    if row["status"] != HOLD:
        return {"claim": row, "delivery": "", "already": True}

    if reply and reply.strip():
        conn.execute(
            "UPDATE claims SET draft_reply = ? WHERE id = ?", (voice.trim_words(reply), claim_id)
        )
        conn.commit()
        row = _get(conn, claim_id)
        assert row is not None

    if action == "grant":
        status = SENT
    elif action == "refuse":
        status = DENIED
    else:
        status = SENT if row["verdict"] in ("grant", "borderline") else DENIED

    result = _finish(conn, row, status, actor=actor, now=now)
    result["already"] = False
    return result


def set_relationship(
    conn: sqlite3.Connection,
    claimant_id: int,
    relationship: str,
    *,
    now: Any = None,
) -> dict[str, Any] | None:
    """Tell the agent who somebody actually is, and let it re-score everything still open."""
    updated = claimants.normalize_relationship(relationship)
    conn.execute("UPDATE claimants SET relationship = ? WHERE id = ?", (updated, claimant_id))
    conn.commit()
    row = conn.execute("SELECT * FROM claimants WHERE id = ?", (claimant_id,)).fetchone()
    if row is None:
        return None
    moment = now or db.utcnow()
    rescored = 0
    for claim in conn.execute(
        "SELECT * FROM claims WHERE claimant_id = ? AND status = 'held'", (claimant_id,)
    ).fetchall():
        evaluation = scoring.evaluate(conn, row, category=claim["category"], stake=claim["stake"], now=moment)
        conn.execute(
            "UPDATE claims SET score = ?, verdict = ?, factors = ?, reason = ?, public_label = ? WHERE id = ?",
            (
                evaluation["score"],
                evaluation["verdict"],
                json.dumps(evaluation["factors"], sort_keys=True),
                evaluation["reason"],
                public_label_for(row),
                claim["id"],
            ),
        )
        rescored += 1
    conn.commit()
    return {"claimant": row, "rescored": rescored}


def pending(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """The desk: everything waiting on a human, closest to the knife first."""
    rows = conn.execute(
        "SELECT c.*, cl.display_name, cl.relationship, cl.email AS claimant_email, "
        "cl.phone, cl.imessage_conversation_id, "
        "cl.claims_made, cl.claims_granted, cl.claims_denied "
        "FROM claims c JOIN claimants cl ON cl.id = c.claimant_id "
        "WHERE c.status = 'held' ORDER BY c.score DESC, c.id DESC"
    ).fetchall()
    return [claim_view(conn, row) for row in rows]


def recent(conn: sqlite3.Connection, limit: int = 10) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT c.*, cl.display_name, cl.relationship, cl.email AS claimant_email, "
        "cl.phone, cl.imessage_conversation_id, "
        "cl.claims_made, cl.claims_granted, cl.claims_denied "
        "FROM claims c JOIN claimants cl ON cl.id = c.claimant_id "
        "WHERE c.status IN ('sent', 'auto_granted', 'denied') "
        "ORDER BY c.decided_at DESC, c.id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [claim_view(conn, row) for row in rows]


def claim_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    factors = json.loads(row["factors"] or "{}")
    rate, granted, decisions = claimants.take_rate(conn, row["claimant_id"])
    neighbours = vectors.neighbours(
        conn, f"{row['category']} {row['ask_summary']} {row['raw_text']}", exclude_claimant=row["claimant_id"]
    )
    return {
        "id": row["id"],
        "claimant_id": row["claimant_id"],
        "source": row["source"],
        "name": row["display_name"],
        "email": row["claimant_email"],
        "relationship": row["relationship"],
        "public_label": row["public_label"],
        "category": row["category"],
        "stake": row["stake"],
        "score": row["score"],
        "verdict": row["verdict"],
        "status": row["status"],
        "reason": row["reason"],
        "draft_reply": row["draft_reply"],
        "ask_summary": row["ask_summary"],
        "raw_text": row["raw_text"],
        "subject": row["subject"],
        "created_at": row["created_at"],
        "decided_at": row["decided_at"],
        "decided_by": row["decided_by"],
        "delivery": row["delivery"],
        "reply_status": row["reply_status"],
        "reply_error": row["reply_error"],
        "phone": row["phone"],
        "conversation": row["imessage_conversation_id"],
        "external_ref": row["external_ref"],
        "hours": hours_for(row["category"], row["stake"]),
        "factors": factors,
        "history": {
            "take_rate": round(rate, 3),
            "grants": granted,
            "decisions": decisions,
            "claims_made": row["claims_made"],
            "claims_granted": row["claims_granted"],
            "claims_denied": row["claims_denied"],
        },
        "neighbours": neighbours,
    }


def ledger(conn: sqlite3.Connection, limit: int = 60, since_id: int = 0) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, public_label, verdict, score, reason, created_at FROM ledger_entries "
        "WHERE id > ? ORDER BY id DESC LIMIT ?",
        (since_id, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def ledger_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(id), 0) AS top FROM ledger_entries").fetchone()
    return int(row["top"] or 0)


def stats(conn: sqlite3.Connection) -> dict[str, int]:
    def count(sql: str) -> int:
        return int(conn.execute(sql).fetchone()[0] or 0)

    return {
        "claimants": count("SELECT COUNT(*) FROM claimants"),
        "claims": count("SELECT COUNT(*) FROM claims"),
        "held": count("SELECT COUNT(*) FROM claims WHERE status = 'held'"),
        "granted": count("SELECT COUNT(*) FROM claims WHERE status IN ('sent', 'auto_granted')"),
        "denied": count("SELECT COUNT(*) FROM claims WHERE status = 'denied'"),
        "ledger": count("SELECT COUNT(*) FROM ledger_entries"),
        "commitments": count("SELECT COUNT(*) FROM commitments"),
    }


def week(conn: sqlite3.Connection) -> dict[str, Any]:
    return scoring.week_state(conn)
