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
import re
import sqlite3
from datetime import timedelta
from typing import Any

from . import agents, claimants, connectors, db, inkbox, llm, scoring, vectors, voice
from .intake import Claim

log = logging.getLogger("lastslice.actions")

HOLD = "held"
SENT = "sent"
AUTO_GRANTED = "auto_granted"
DENIED = "denied"
CHATTED = "chatted"
GRANTED_STATUSES = (SENT, AUTO_GRANTED)
DECIDED_STATUSES = (SENT, AUTO_GRANTED, DENIED)

ACTIONS = ("send", "grant", "refuse")

CHAT_REASON = "Not an ask: answered in the thread, and no slice spent on it."

CHAT_MAX_WORDS = 60

CHAT_PATTERNS = re.compile(
    r"^\s*(hi|hey|hello|yo|morning|good morning|good afternoon|good evening|"
    r"how are you|how are things|how's it going|hope you|hope all|long time|"
    r"thanks|thank you|thx|ty|cheers|appreciate it|much appreciated|"
    r"got it|sounds good|no worries|no rush|all good|perfect|great|cool|nice|"
    r"congrats|congratulations|well done|lovely|good to hear|"
    r"happy (birthday|holidays|thanksgiving|new year)|merry christmas|"
    r"just checking in|checking in|good luck|see you|talk soon|bye)\b",
    re.I,
)

# A request for action, loud enough to stop the conversation before any topic rule
# gets a look: "can you tell me what's on the ledger" is an ask about the ledger.
ACTION_MARKERS = re.compile(
    r"\b(can|could|would|will) you\b"
    r"|\b(are|do) you (able|free|available|happy|okay|ok|interested|open|willing|mind|think|have)\b"
    r"|\b(please|pls|plz)\b|\bneed\b|\bwanted\b|\basking\b|\bwondering\b|\bquestion\b"
    r"|\bthoughts\b|\badvice\b|\breview\b|\bhelp\b|\bsend\b|\bshare\b|\bjoin\b"
    r"|\bmeet\b|\bcall\b|\bbook\b|\bdeadline\b|\bby (monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
    r"|\bintro\b|\binvoice\b|\bpay\b|\bdollars?\b|\bminutes?\b"
    r"|\bslot\b|\bavailable\b|\bfree on\b|\bwhat time\b|\bwhen (can|could|are|do)\b",
    re.I,
)

# The same markers plus the softer words and a bare question mark, which only count
# once no topic rule has claimed the message.
REQUEST_MARKERS = re.compile(ACTION_MARKERS.pattern + r"|\bhours?\b|\bbudget\b|\?", re.I)

CHAT_TOPICS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ledger",
        re.compile(
            r"\bturn(ed|ing)? (it )?(down|away)\b|\bsaid no to\b|\bsay no to\b"
            r"|\bledger\b|\brefus(e|ed|ing)\b|\bturned down\b",
            re.I,
        ),
    ),
    (
        "budget",
        re.compile(
            r"\bhow many slices\b|\bslices? (left|remain|open)\b|\bhow much is left\b"
            r"|\bmy budget\b|\bhow many hours (left|remain)\b|\bhours? (are |is )?left\b",
            re.I,
        ),
    ),
    (
        "status",
        re.compile(
            r"\bwhat'?s pending\b|\bwhat is pending\b|\banything (waiting|pending)\b"
            r"|\bwaiting on me\b|\bhow many asks\b|\bhow many (messages|claims)\b"
            r"|\bwhat'?s in the queue\b",
            re.I,
        ),
    ),
    (
        "identity",
        re.compile(
            r"\bwho are you\b|\bwhat are you\b|\bwhat is this\b|\bwhat do you do\b"
            r"|\bwho is this\b|\bare you (a |an |the )?(bot|ai|human|real|person|robot)\b",
            re.I,
        ),
    ),
)

FOLLOW_WINDOW_HOURS = 48

_RE_PREFIX = re.compile(r"^\s*(re|fw|fwd)\s*:\s*", re.I)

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


def _base_subject(subject: str) -> str:
    """The subject without its reply prefixes, so two replies to one note compare equal."""
    text = " ".join((subject or "").split())
    while True:
        stripped = _RE_PREFIX.sub("", text, count=1).strip()
        if stripped == text:
            return text
        text = stripped


def _reply_subject(subject: str, fallback: str = "") -> str:
    base = _base_subject(subject) or _base_subject(fallback) or "your note"
    return f"Re: {base}"[:998]


def _record_message(
    conn: sqlite3.Connection,
    claim_id: int,
    *,
    source: str,
    body: str,
    direction: str,
    now: Any = None,
) -> None:
    """One line of the conversation behind a card. This is the only place message text is kept."""
    if not (body or "").strip():
        return
    moment = now or db.utcnow()
    conn.execute(
        "INSERT INTO claim_messages(claim_id, source, direction, body, created_at) VALUES(?, ?, ?, ?, ?)",
        (claim_id, source, direction, (body or "").strip(), moment.isoformat(timespec="seconds")),
    )
    conn.commit()


def thread(conn: sqlite3.Connection, claim_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT source, direction, body, created_at FROM claim_messages WHERE claim_id = ? ORDER BY id",
        (claim_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _open_thread(conn: sqlite3.Connection, claimant: sqlite3.Row, claim: Claim, now: Any) -> sqlite3.Row | None:
    """The card this message continues, if one is still open.

    Mail is matched on the Inkbox thread id, or on the subject once a reply arrives as
    a new thread because the sender changed the line, and only while the card is still
    open: a decided card has had its answer. A text has no subject to match, so it is
    only folded in when it reads as conversation, and only inside a window where the
    thread is still recognisably the same one.
    """
    if claim.source == "email":
        if claim.thread_ref:
            row = conn.execute(
                "SELECT * FROM claims WHERE claimant_id = ? AND status = 'held' AND source = 'email' "
                "AND thread_ref = ? ORDER BY id DESC LIMIT 1",
                (claimant["id"], claim.thread_ref),
            ).fetchone()
            if row is not None:
                return row
        base = _base_subject(claim.subject)
        if base:
            for row in conn.execute(
                "SELECT * FROM claims WHERE claimant_id = ? AND status = 'held' AND source = 'email' "
                "ORDER BY id DESC",
                (claimant["id"],),
            ).fetchall():
                if _base_subject(row["subject"]) == base:
                    return row
        return None
    if claim.source == "imessage" and claim.conversation:
        cutoff = (now - timedelta(hours=FOLLOW_WINDOW_HOURS)).isoformat(timespec="seconds")
        return conn.execute(
            "SELECT * FROM claims WHERE claimant_id = ? AND status = 'held' AND source = 'imessage' "
            "AND created_at >= ? ORDER BY id DESC LIMIT 1",
            (claimant["id"], cutoff),
        ).fetchone()
    return None


def _kind(conn: sqlite3.Connection, claim: Claim) -> str:
    """Is this somebody talking, or somebody asking for something?

    Everything here leans towards ``ask``, because the failure that costs a person
    something is auto-answering a request for their time. Long text, any request
    marker, and any category the scorer already read as more than a favour all stop
    the conversation and go to the desk. Past that guard, a short message asking
    about the agent itself, the ledger, the budget, or the queue is answered at once
    from live state: those are questions about this app, and no slice can be spent
    on one, so they are read before the scorer's category. A greeting is answered
    the same way. Only then does the cheap model get a vote, and a greeting still
    catches the case where the model is silent.
    """
    if not db.setting_bool(conn, "chat_replies"):
        return "ask"
    text = (claim.text or "").strip()
    if not text:
        return "ask"
    if len(text.split()) > CHAT_MAX_WORDS or ACTION_MARKERS.search(text):
        return "ask"
    if _topics(text):
        return "chat"
    if (claim.category or "favor").lower() != "favor":
        return "ask"
    if REQUEST_MARKERS.search(text):
        return "ask"
    if CHAT_PATTERNS.match(text):
        return "chat"
    return llm.classify(text, claim.subject or "") or "ask"


def _topics(text: str) -> tuple[str, ...]:
    """Every question a short message asks, straight from the rules.

    Matched anywhere in the message rather than at the first word, because people
    open with the thing that puzzles them ("who are you and what have you turned
    down this week?") far more often than with a greeting. All the matches are kept
    rather than the first: a sentence that asks two things deserves two answers, and
    taking only the first drops half of what was asked. A message this quiet still
    goes through the request-marker guard above before it can get here.
    """
    return tuple(topic for topic, pattern in CHAT_TOPICS if pattern.search(text))


def _chat_line(
    conn: sqlite3.Connection,
    claimant: sqlite3.Row,
    topics: tuple[str, ...] = (),
    question: str = "",
) -> str:
    """Answer from this claimant's own agent: their record, their streak, their week."""
    return voice.chat_answer(
        question=question,
        name=claimant["display_name"],
        agent=agents.view(conn, claimant),
        url=os.environ.get("LAST_SLICE_PUBLIC_URL", "").strip(),
        topics=topics,
    )


def _answer_chat(row: sqlite3.Row) -> tuple[str, str, str]:
    """Answer in the thread it came from, with no human in the loop. Returns (delivery, status, error)."""
    reply = row["draft_reply"] or ""
    if row["source"] == "imessage":
        conversation = row["imessage_conversation_id"] or ""
        if not conversation:
            return "held: no iMessage thread on file", "", ""
        ok, error = inkbox.send_reply(conversation, reply)
    elif row["source"] == "email":
        if not row["claimant_email"]:
            return "held: no email address on file", "", ""
        ok, error = inkbox.send_mail(
            to=row["claimant_email"],
            subject=_reply_subject(row["subject"], row["ask_summary"]),
            body=reply,
            in_reply_to=row["mail_message_id"] or "",
        )
    else:
        return "held: no channel takes a quick reply", "", ""
    if ok:
        return "sent: answered in the thread", "sent", ""
    return f"failed: {error}", "failed", error


def _chat(
    conn: sqlite3.Connection,
    claimant: sqlite3.Row,
    claim: Claim,
    *,
    now: Any,
) -> dict[str, Any]:
    """Somebody said hello. Log it, answer it, and spend no slice and no decision on it."""
    line = _chat_line(conn, claimant, _topics(claim.text or ""), claim.text or "")
    stamp = now.isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO claims(claimant_id, source, raw_text, ask_summary, category, stake, score, factors, "
        "verdict, reason, draft_reply, status, public_label, subject, created_at, external_ref, "
        "mail_message_id, thread_ref, decided_at, decided_by) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            claimant["id"],
            claim.source,
            claim.text,
            claim.ask_summary,
            "favor",
            "low",
            0.0,
            "{}",
            "borderline",
            CHAT_REASON,
            line,
            CHATTED,
            public_label_for(claimant),
            claim.subject,
            stamp,
            claim.external_ref,
            claim.message_id,
            claim.thread_ref,
            stamp,
            "agent",
        ),
    )
    conn.commit()
    claim_id = int(cur.lastrowid or 0)
    _record_message(conn, claim_id, source=claim.source, body=claim.text, direction="inbound", now=now)
    row = _get(conn, claim_id)
    assert row is not None
    delivery, reply_status, reply_error = _answer_chat(row)
    conn.execute(
        "UPDATE claims SET delivery = ?, reply_status = ?, reply_error = ? WHERE id = ?",
        (delivery, reply_status, reply_error, claim_id),
    )
    conn.commit()
    if reply_status == "sent":
        _record_message(conn, claim_id, source=claim.source, body=line, direction="outbound", now=now)
    claimants.sync_counters(conn, claimant["id"])
    if claim.source != "inbox":
        # Mail read through the inbox reader stays in the process that read it: a
        # memory line written from it would show up on a public card the next time
        # this person writes through a door that is allowed to answer.
        agents.remember(
            conn,
            claimant["id"],
            f"They wrote: {(claim.text or '').strip()[:240]}\nYou answered: {line[:240]}",
        )
    fresh = _get(conn, claim_id)
    assert fresh is not None
    return {
        "claim_id": claim_id,
        "claim": fresh,
        "claimant": claimant,
        "status": CHATTED,
        "delivery": delivery,
        "chat": True,
    }


def _follow_up(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    claim: Claim,
    claimant: sqlite3.Row,
    *,
    now: Any,
) -> dict[str, Any]:
    """A second message on a card that is still open: append it there and file nothing new."""
    _record_message(conn, row["id"], source=claim.source, body=claim.text, direction="inbound", now=now)
    conn.execute(
        "UPDATE claims SET raw_text = ?, mail_message_id = COALESCE(NULLIF(?, ''), mail_message_id), "
        "thread_ref = COALESCE(NULLIF(?, ''), thread_ref) WHERE id = ?",
        (
            f"{row['raw_text']}\n\n{claim.text}".strip(),
            claim.message_id,
            claim.thread_ref,
            row["id"],
        ),
    )
    conn.commit()
    fresh = _get(conn, row["id"])
    assert fresh is not None
    return {
        "claim_id": row["id"],
        "claim": fresh,
        "claimant": claimant,
        "status": fresh["status"],
        "delivery": "added to the open claim",
        "followup": True,
    }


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

    kind = _kind(conn, claim) if refine else "ask"
    if kind == "chat" or claim.source == "email":
        # Mail follows the thread, so a reply lands on the card that asked for it. A
        # text is only folded in when it is conversation: two asks in one thread are
        # still two decisions.
        continuing = _open_thread(conn, claimant, claim, now)
        if continuing is not None:
            return _follow_up(conn, continuing, claim, claimant, now=now)
    if kind == "chat":
        return _chat(conn, claimant, claim, now=now)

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
        "factors, verdict, reason, draft_reply, status, public_label, subject, created_at, external_ref, "
        "mail_message_id, thread_ref, forwarded_by) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
            claim.message_id,
            claim.thread_ref,
            claim.forwarded_by,
        ),
    )
    conn.commit()
    claim_id = int(cur.lastrowid or 0)
    _record_message(conn, claim_id, source=claim.source, body=claim.text, direction="inbound", now=now)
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


def _send_email(row: sqlite3.Row, body: str) -> tuple[bool, str]:
    """Out through the Inkbox mailbox when the ask arrived by mail, else the SMTP connector.

    An Inkbox reply quotes the inbound Message-ID, so it lands inside the conversation
    instead of arriving as a new one; a claim that never came through the mailbox keeps
    using the plain connector.
    """
    subject = _reply_subject(row["subject"], row["ask_summary"])
    if row["source"] == "email" and (row["mail_message_id"] or row["thread_ref"]):
        return inkbox.send_mail(
            to=row["claimant_email"],
            subject=subject,
            body=body,
            in_reply_to=row["mail_message_id"] or "",
        )
    sent = connectors.send_email(row["claimant_email"], subject, body)
    return sent, "" if sent else "no mail transport connected"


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
        ok, error = _send_email(row, reply)
        if ok:
            delivered.append("emailed")
        elif error:
            return f"failed: {error}", "failed", error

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
    if reply_status == "sent":
        _record_message(conn, row["id"], source=fresh["source"], body=fresh["draft_reply"] or "", direction="outbound", now=now)
    conn.execute(
        "UPDATE claims SET delivery = ?, reply_status = ?, reply_error = ? WHERE id = ?",
        (delivery, reply_status, reply_error, row["id"]),
    )
    conn.commit()
    if fresh["source"] != "inbox":
        # Same rule as the chat path: nothing read from the owner's mailbox is
        # summarised anywhere a public page can reach it.
        agents.remember(
            conn,
            fresh["claimant_id"],
            f"You {'gave them this' if status in GRANTED_STATUSES else 'turned this down'} "
            f"their ask for {fresh['category']}: "
            f"{(fresh['ask_summary'] or fresh['raw_text'] or '')[:200]}",
        )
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


def chats(conn: sqlite3.Connection, limit: int = 6) -> list[dict[str, Any]]:
    """Messages answered without a decision. Read-only history, and never a ledger row."""
    rows = conn.execute(
        "SELECT c.*, cl.display_name, cl.relationship, cl.email AS claimant_email, "
        "cl.phone, cl.imessage_conversation_id, "
        "cl.claims_made, cl.claims_granted, cl.claims_denied "
        "FROM claims c JOIN claimants cl ON cl.id = c.claimant_id "
        "WHERE c.status = 'chatted' ORDER BY c.id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [claim_view(conn, row) for row in rows]


def claim_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    factors = json.loads(row["factors"] or "{}")
    rate, granted, decisions = claimants.take_rate(conn, row["claimant_id"])
    from_inbox = row["source"] == "inbox"
    if from_inbox:
        # A card for mail the reader pulled shows that mail and nothing else. The
        # neighbour line would name other people's history beside it, and the agent
        # card would render a memory this claimant earned through another door, so
        # both stay empty: an inbox ask has no history worth showing, and no identity
        # worth showing it for.
        neighbours: list[dict[str, Any]] = []
    else:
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
        "forwarded_by": row["forwarded_by"],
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
        "agent": None if from_inbox else agents.card(conn, row["claimant_id"]),
        "thread": thread(conn, row["id"]),
        "mail_message_id": row["mail_message_id"],
        "thread_ref": row["thread_ref"],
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
        "chatted": count("SELECT COUNT(*) FROM claims WHERE status = 'chatted'"),
        "ledger": count("SELECT COUNT(*) FROM ledger_entries"),
        "commitments": count("SELECT COUNT(*) FROM commitments"),
    }


def week(conn: sqlite3.Connection) -> dict[str, Any]:
    return scoring.week_state(conn)
