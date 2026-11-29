"""One agent per claimant.

A number or an address that writes to Last Slice gets an agent of its own: a short
persisted read of that person, a view of the record assembled only from their own
claims, and a place for that read to grow every time it answers or a decision lands.

The point is what a per-claimant agent can say that a global voice cannot. It knows
this person's streak, the reason it last turned them down, what they already hold
this week — and nothing at all about anybody else. ``view`` is the only place that
assembles state, and it reaches for another claimant's name, handle, or count
nowhere; the week's budget and the fact that the ledger is public are the only
shared facts it hands over, because they are true of everyone.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from typing import Any

from . import claimants, db, llm, scoring

log = logging.getLogger("lastslice.agents")

GRANTED_STATUSES = ("auto_granted", "sent")
RECENT_ASKS = 4
CONVERSATION_LINES = 4
STREAK_WINDOW = 6
READ_CHARS = 220
READ_TOKENS = 140
READ_TIMEOUT = 6.0

READ_SYSTEM = (
    "You keep one private note about a single person who asks a busy man for things. "
    "Given the note so far and what just happened, rewrite the note in at most two "
    "sentences, third person, present tense: who they are to him, what he has given "
    "them or turned down, and what you expect of them next. Never mention anybody else, "
    "never repeat an email address or a phone number, and state no number you were not "
    "given. Return only the note."
)

_HANDLE = re.compile(r"\+?\d{7,}|[\w.+-]+@[\w.-]+")
_SENTENCE = re.compile(r"(?<=[.!?])\s+")


def agent_id(claimant_id: int) -> str:
    """A stable name for the agent that belongs to one claimant."""
    return f"agent-{int(claimant_id)}"


def label_for(claimant: sqlite3.Row) -> str:
    """How the desk names this agent: theirs by name when we have one, else by number."""
    name = (claimant["display_name"] or "").strip()
    if name and not _HANDLE.fullmatch(name):
        return f"{name.split()[0]}'s agent"
    return f"{agent_id(claimant['id'])}"


def ensure(conn: sqlite3.Connection, claimant_id: int) -> sqlite3.Row:
    """The agent's row for this claimant, created on first contact."""
    conn.execute(
        "INSERT OR IGNORE INTO claimant_agents(claimant_id, read, updated_at, turns) VALUES(?, '', ?, 0)",
        (int(claimant_id), db.now_iso()),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM claimant_agents WHERE claimant_id = ?", (int(claimant_id),)
    ).fetchone()
    assert row is not None
    return row


def count(conn: sqlite3.Connection) -> int:
    """How many claimants have an agent that has taken a turn."""
    return int(conn.execute("SELECT COUNT(*) FROM claimant_agents").fetchone()[0] or 0)


def card(conn: sqlite3.Connection, claimant_id: int) -> dict[str, Any]:
    """The desk's one-line view of an agent. Read-only: looking must not create one."""
    claimant = _claimant_row(conn, claimant_id)
    row = conn.execute(
        "SELECT * FROM claimant_agents WHERE claimant_id = ?", (int(claimant_id),)
    ).fetchone()
    return {
        "id": agent_id(claimant_id),
        "label": label_for(claimant) if claimant is not None else f"{agent_id(claimant_id)} (unnamed)",
        "read": row["read"] if row is not None else "",
        "turns": int(row["turns"]) if row is not None else 0,
        "updated_at": row["updated_at"] if row is not None else "",
    }


def _claimant_row(conn: sqlite3.Connection, claimant_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM claimants WHERE id = ?", (int(claimant_id),)).fetchone()


def _asks(conn: sqlite3.Connection, claimant_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, category, ask_summary, score, verdict, status, reason, created_at, decided_at "
        "FROM claims WHERE claimant_id = ? AND status != 'chatted' ORDER BY id DESC LIMIT ?",
        (int(claimant_id), RECENT_ASKS),
    ).fetchall()


def _streak(conn: sqlite3.Connection, claimant_id: int) -> dict[str, Any]:
    """Whether the last few decisions went the same way, newest first."""
    rows = conn.execute(
        "SELECT status FROM claims WHERE claimant_id = ? AND status IN ('auto_granted', 'sent', 'denied') "
        "ORDER BY COALESCE(decided_at, created_at) DESC, id DESC LIMIT ?",
        (int(claimant_id), STREAK_WINDOW),
    ).fetchall()
    if not rows:
        return {"verdict": "", "count": 0}
    first = "granted" if rows[0]["status"] in GRANTED_STATUSES else "refused"
    run = 0
    for row in rows:
        kind = "granted" if row["status"] in GRANTED_STATUSES else "refused"
        if kind != first:
            break
        run += 1
    return {"verdict": first, "count": run}


def view(conn: sqlite3.Connection, claimant: sqlite3.Row, now: Any = None) -> dict[str, Any]:
    """Everything this claimant's agent knows, and nothing about anybody else.

    Their own asks with verdicts, scores, and dates; what they hold this week; the run
    of recent decisions; the last few lines of conversation; and the read it has
    written for itself. Shared facts are limited to the week's budget and the ledger
    being public, which are the same for every claimant and so leak nothing.
    """
    now = now or db.utcnow()
    agent = ensure(conn, claimant["id"])
    week = scoring.week_state(conn, now)
    asks = _asks(conn, claimant["id"])
    totals = conn.execute(
        "SELECT "
        "SUM(CASE WHEN status IN ('auto_granted', 'sent') THEN 1 ELSE 0 END) AS granted, "
        "SUM(CASE WHEN status = 'denied' THEN 1 ELSE 0 END) AS denied "
        "FROM claims WHERE claimant_id = ?",
        (int(claimant["id"]),),
    ).fetchone()
    granted = int((totals["granted"] if totals else 0) or 0)
    denied = int((totals["denied"] if totals else 0) or 0)
    made = int(
        conn.execute(
            "SELECT COUNT(*) FROM claims WHERE claimant_id = ? AND status != 'chatted'",
            (int(claimant["id"]),),
        ).fetchone()[0]
        or 0
    )
    waiting = int(
        conn.execute(
            "SELECT COUNT(*) FROM claims WHERE claimant_id = ? AND status = 'held'",
            (int(claimant["id"]),),
        ).fetchone()[0]
        or 0
    )
    holding = conn.execute(
        "SELECT c.title, c.hours FROM commitments c JOIN claims cl ON cl.id = c.claim_id "
        "WHERE cl.claimant_id = ? AND c.week = ? ORDER BY c.id DESC",
        (int(claimant["id"]), week["week"]),
    ).fetchall()
    lines = conn.execute(
        "SELECT m.direction, m.body, m.created_at FROM claim_messages m "
        "JOIN claims c ON c.id = m.claim_id WHERE c.claimant_id = ? "
        "ORDER BY m.id DESC LIMIT ?",
        (int(claimant["id"]), CONVERSATION_LINES),
    ).fetchall()
    # The refusal it quotes is the one that went public, with the name off, because that
    # is the sentence the claimant could have read on the ledger themselves.
    refusal = conn.execute(
        "SELECT l.reason FROM ledger_entries l JOIN claims c ON c.id = l.claim_id "
        "WHERE c.claimant_id = ? AND l.verdict = 'deny' ORDER BY l.id DESC LIMIT 1",
        (int(claimant["id"]),),
    ).fetchone()
    newest_refusal = refusal["reason"] if refusal is not None else ""
    relationship = claimants.normalize_relationship(claimant["relationship"])
    return {
        "id": agent_id(claimant["id"]),
        "label": label_for(claimant),
        "read": agent["read"],
        "turns": int(agent["turns"]),
        "updated_at": agent["updated_at"],
        "name": claimant["display_name"],
        "relationship": relationship,
        "relationship_words": relationship.replace("_", " "),
        "notes": claimant["notes"],
        "tags": claimant["tags"],
        "asks": [dict(row) for row in asks],
        "made": made,
        "granted": granted,
        "denied": denied,
        "decided": granted + denied,
        "newest_refusal": newest_refusal,
        "waiting": waiting,
        "streak": _streak(conn, claimant["id"]),
        "holding": {
            "hours": round(sum(float(row["hours"] or 0) for row in holding), 1),
            "titles": [row["title"] for row in holding],
        },
        "conversation": [dict(row) for row in reversed(lines)],
        "week": week,
    }


def _article(word: str) -> str:
    return "an" if word[:1].lower() in "aeiou" else "a"


def _verdict_words(status: str) -> str:
    if status in GRANTED_STATUSES:
        return "granted"
    if status == "denied":
        return "refused"
    return "still waiting"


def figures(agent: dict[str, Any], url: str = "") -> tuple[str, set[int]]:
    """The facts this claimant's agent may state, and every number in them.

    Their own record, their own streak, what they hold, and the week's budget. Another
    claimant's name, handle, or count never appears here, so a written answer cannot
    leak one: the allowed set is read back out of the block itself, so a number can
    never be in the prompt without also being legal in the answer.
    """
    week = agent.get("week") or {}
    left = int(week.get("slices_left", 0) or 0)
    total = int(week.get("slices_per_week", 0) or 0)
    hours_left = max(
        0.0,
        float(week.get("capacity_hours", 0) or 0) - float(week.get("hours_committed", 0) or 0),
    )
    words = agent.get("relationship_words") or "stranger"
    lines = [f"- who this person is to you: {agent.get('name', '')}, {_article(words)} {words}"]
    if agent.get("notes"):
        lines.append(f"- what you know about them: {agent['notes'][:160]}")
    if agent.get("tags"):
        lines.append(f"- what they are filed under: {agent['tags'][:60]}")
    lines.append(
        f"- their asks with you: {int(agent.get('made', 0) or 0)} in total, "
        f"{int(agent.get('granted', 0) or 0)} granted, {int(agent.get('denied', 0) or 0)} refused"
    )
    asks = agent.get("asks") or []
    if asks:
        newest = asks[0]
        lines.append(
            f"- their newest ask: {newest['category']} for {newest['ask_summary'][:70]} — "
            f"{_verdict_words(newest['status'])} at {int(round(float(newest['score'] or 0)))}"
        )
    if agent.get("newest_refusal"):
        lines.append(f"- the last thing you turned down for them: {agent['newest_refusal']}")
    streak = agent.get("streak") or {}
    if streak.get("count"):
        lines.append(f"- their streak: {streak['verdict']} the last {int(streak['count'])} times")
    holding = agent.get("holding") or {}
    if holding.get("hours"):
        titles = ", ".join(holding.get("titles") or [])[:90]
        lines.append(f"- they hold this week: {float(holding['hours']):g} hours ({titles})")
    else:
        lines.append("- they hold nothing of yours this week")
    lines.append(f"- their asks still waiting on you: {int(agent.get('waiting', 0) or 0)}")
    if agent.get("read"):
        lines.append(f"- your own note on them: {agent['read']}")
    lines.append(f"- slices left this week: {left}")
    lines.append(f"- slices in a normal week: {total}")
    lines.append(f"- hours of the week's capacity still open: {hours_left:g}")
    lines.append("- the ledger with the names off is public" + (f": {url}" if url else ""))
    block = "\n".join(lines)
    return block, {int(number) for number in re.findall(r"\d+", block)}


def _tidy(note: str) -> str:
    """One line, a couple of sentences, no way to reach them in it."""
    text = " ".join(_HANDLE.sub("", note or "").split())
    text = " ".join(_SENTENCE.split(text)[:2]).strip()
    if len(text) > READ_CHARS:
        text = text[:READ_CHARS].rstrip(" ,;:") + "."
    return text


def remember(conn: sqlite3.Connection, claimant_id: int, event: str) -> str:
    """Let the agent's read grow from what just happened, and count the turn.

    The turn is counted every time; the note is only rewritten when the cheap tier
    actually answers. A dead or slow model costs this app a no-op, never a failure,
    because the agent's memory is an improvement on the template, not a dependency.
    """
    agent = ensure(conn, claimant_id)
    turns = int(agent["turns"]) + 1
    conn.execute(
        "UPDATE claimant_agents SET turns = ?, updated_at = ? WHERE claimant_id = ?",
        (turns, db.now_iso(), int(claimant_id)),
    )
    conn.commit()
    prompt = (
        f"Note so far: {agent['read'] or '(nothing yet)'}\n\n"
        f"What just happened: {(event or '').strip()[:600]}"
    )
    try:
        written = llm.complete(
            READ_SYSTEM,
            prompt,
            tier="cheap",
            max_tokens=READ_TOKENS,
            temperature=0.2,
            timeout=READ_TIMEOUT,
            attempts=1,
            scratchpad=False,
        )
    except Exception as error:  # a model that fails may not fail the app
        log.info("agent note skipped: %s", error)
        written = None
    note = _tidy(written or "")
    if not note:
        return ""
    conn.execute(
        "UPDATE claimant_agents SET read = ?, updated_at = ? WHERE claimant_id = ?",
        (note, db.now_iso(), int(claimant_id)),
    )
    conn.commit()
    return note
