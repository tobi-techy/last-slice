"""A read-only look at the owner's inbox, through the Composio connector gateway.

The point of this module is what it refuses to do. It makes one list call against
Gmail and never writes, sends, drafts, labels, or archives anything: the mailbox
belongs to the person whose slice is being spent, and a tool that spends it
should be able to read it without being able to touch it.

Two environment variables wire it, and both come from the deploy:

    COMPOSIO_BASE_URL               e.g. https://api.sprites.dev/v1/gateway/composio/<conn>/api/v3
    COMPOSIO_CONNECTED_ACCOUNT_ID   the connected account that holds the Gmail grant

Composio identifies a mailbox by the pair (connected account, user), not by the
account alone: the execute body carries ``COMPOSIO_USER_ID`` whenever it is set,
and a call the gateway refuses for want of it says so in a line that names the
variable. It is deliberately not part of ``wired``: a missing user id is a failure
the panel reports, not a reader that pretends to be switched off.

The base is used exactly as given. Whether it carries the API version suffix is
the deploy's business, so paths are joined under it instead of being assembled
from a constant like ``/api/v3`` that might already be there.

A message that reads like an ask becomes a claim through the same intake path the
email doors use — scored, drafted, held — and the rest is recorded and forgotten.
Every message read is remembered by Gmail's own message id, so a restart or a
second poll can never file the same ask twice.

The privacy rule is not negotiable: the desk is a public page, so nothing read
here is ever rendered on it — not the sender, not the subject, not a line of the
body. ``redact`` is what makes that true, and every view that leaves this
process for an unauthenticated caller goes through it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any

import httpx

from . import actions, db, inkbox, intake

log = logging.getLogger("lastslice.inbox")

DEFAULT_TOOL = "GMAIL_FETCH_EMAILS"
DEFAULT_QUERY = "in:inbox newer_than:7d"
DEFAULT_POLL_SECONDS = 300
MAX_PER_POLL = 20
PANEL_ROWS = 8
TIMEOUT = httpx.Timeout(30.0, connect=5.0)

REDACTED_ASK = "A message read from the inbox. Its words stay in the process; this page is public."
REDACTED_REASON = "Mail is scored like any other ask, and nothing it said is repeated on this page."

# Composio's own code for "a connected account needs a user id beside it". The
# gateway refuses the call rather than guessing, and the reader names the cure.
USER_ID_REQUIRED = "1811"

# Local parts that belong to a machine. A notification or a security notice is
# mail the owner reads and never answers, so it is counted, remembered, and never
# turned into a claim: filing it would spend a slice on nobody's ask.
# A long digest can run past fifty thousand characters, and every one of them
# would be a token on somebody's bill. Scoring reads the top of a message far
# better than its tail, so the reader keeps the start and drops the rest.
MAX_BODY = 4000

AUTOMATED = re.compile(
    r"^(no[-_.]?reply|do[-_.]?not[-_.]?reply|notifications?|mailer-daemon|alerts?)([-+_.].*)?$",
    re.IGNORECASE,
)

_slug: str | None = None


def base_url() -> str:
    return os.environ.get("COMPOSIO_BASE_URL", "").strip().rstrip("/")


def connected_account() -> str:
    return os.environ.get("COMPOSIO_CONNECTED_ACCOUNT_ID", "").strip()


def user_id() -> str:
    """The identity inside the connected account whose mailbox this is."""
    return os.environ.get("COMPOSIO_USER_ID", "").strip()


def query() -> str:
    return os.environ.get("INBOX_QUERY", "").strip() or DEFAULT_QUERY


def poll_seconds() -> float:
    """How often to look, in seconds. 0 turns the loop off without unwiring the reader."""
    raw = os.environ.get("INBOX_POLL_SECONDS", "").strip()
    if not raw:
        return float(DEFAULT_POLL_SECONDS)
    try:
        return max(0.0, float(raw))
    except ValueError:
        return float(DEFAULT_POLL_SECONDS)


def wired() -> bool:
    return bool(base_url() and connected_account())


def own_addresses() -> set[str]:
    """Addresses that are us, so our own mail is never filed as an ask from someone."""
    raw = os.environ.get("INBOX_OWN_ADDRESSES", "")
    found = {part.strip().lower() for part in raw.split(",") if part.strip()}
    found.add(inkbox.mailbox())
    return found


def reset() -> None:
    """Tests and a deploy flip env vars; the discovered tool slug has to follow."""
    global _slug
    _slug = None


# ---------------------------------------------------------------- the wire


def _http(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    *,
    timeout: float | None = None,
) -> tuple[int, dict[str, Any] | None]:
    """One request to the gateway, as (status, body). The single seam, so tests never touch the wire.

    A refusal carries the provider's own error code inside that body, and a reader
    that threw it away could only report a number — which is how the last failed
    poll sent somebody looking in the wrong place. Status 0 means the call never
    landed at all.
    """
    try:
        with httpx.Client(timeout=timeout or TIMEOUT) as client:
            response = client.request(method.upper(), url, json=payload, headers=headers or {})
    except httpx.HTTPError as exc:
        log.warning("composio %s failed: %s", method.upper(), type(exc).__name__)
        return 0, None
    body: Any = {}
    if response.content:
        try:
            body = response.json()
        except ValueError:
            log.warning("composio returned a body that is not JSON")
            body = None
    if response.status_code >= 400:
        log.warning("composio refused %s: %s", response.status_code, short_error(body))
    return response.status_code, body if isinstance(body, dict) else None


def slug(*, discover: bool = True, refresh: bool = False) -> str:
    """The Gmail tool to call: discovered once, then remembered for the life of the process.

    ``discover=False`` reads what is already known and never touches the wire, so a
    status page cannot turn one request from a monitor into an outbound call.
    """
    global _slug
    if _slug and not refresh:
        return _slug
    if not discover:
        return DEFAULT_TOOL
    _slug = _discover() or DEFAULT_TOOL
    return _slug


def _discover() -> str:
    """Ask the gateway which Gmail tool it has. A failure falls back, it never blocks a poll."""
    status, listing = _http("GET", f"{base_url()}/tools?tool_slugs={DEFAULT_TOOL}")
    if status >= 400 or not listing:
        return ""
    items = listing.get("items") or listing.get("data") or []
    if isinstance(items, dict):
        items = items.get("items") or []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict):
            name = str(item.get("slug") or item.get("name") or item.get("tool_slug") or "")
            if name.upper().endswith("FETCH_EMAILS"):
                return name
    return ""


def _body(limit: int, search: str | None) -> dict[str, Any]:
    """The execute call's own arguments. Account and user together name the mailbox."""
    body: dict[str, Any] = {
        "connected_account_id": connected_account(),
        "arguments": {
            "max_results": int(limit),
            "query": search or query(),
            "verbose": True,
        },
    }
    if user_id():
        body["user_id"] = user_id()
    return body


def fetch(*, limit: int = MAX_PER_POLL, search: str | None = None) -> tuple[list[dict[str, Any]], str]:
    """The newest mail in the inbox, normalised. Returns (messages, error) and never raises."""
    if not wired():
        return [], "not wired"
    status, answer = _http("POST", f"{base_url()}/tools/execute/{slug()}", _body(limit, search))
    if status == 0:
        return [], "the gateway did not answer"
    if status >= 400:
        return [], failure(status, answer)
    if answer is None:
        return [], "the gateway answered with a body this reader cannot read"
    if answer.get("successful") is False:
        return [], short_error(answer.get("error") or answer)
    payload = _payload(answer)
    if not _said_messages(payload):
        # A successful call that carries no list of messages is not an empty inbox:
        # it is an envelope this reader does not know, and saying "nothing new" about
        # it would hide every message the owner has.
        return [], "the gateway answered with a shape this reader does not know"
    records = []
    for raw in _listed(payload):
        record = normalise(raw)
        if record is not None:
            records.append(record)
    return records, ""


def _payload(answer: dict[str, Any]) -> Any:
    """Composio wraps a tool's output one or two levels deep, and the level moved."""
    for key in ("data", "response_data", "result", "response"):
        value = answer.get(key)
        if isinstance(value, dict):
            inner = value.get("data")
            if isinstance(inner, dict) and not isinstance(value.get("messages"), list):
                return inner
            return value
    return answer


def _said_messages(payload: Any) -> bool:
    """Whether an answered envelope ever names a place messages live. An empty one counts."""
    if not isinstance(payload, dict):
        return False
    return any(isinstance(payload.get(key), list) for key in ("messages", "data", "items"))


def _listed(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    for key in ("messages", "data", "items"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def short_error(value: Any) -> str:
    """A deploy-readable reason, short and free of anything anybody wrote."""
    if isinstance(value, dict):
        value = value.get("message") or value.get("error") or value.get("detail") or ""
    text = " ".join(str(value or "").split())
    return (text[:160] or "the gateway reported a failure")


def failure(status: int, answer: dict[str, Any] | None) -> str:
    """One legible line for a call the gateway refused: its status, its code, its words.

    A bare status is what sends a reader looking in the wrong place, so the
    provider's numeric code and its one-line message are both kept and the one
    refusal with a known cure names the variable that cures it. Only the gateway's
    own words pass through here — never a word of anybody's mail.
    """
    code = str(answer.get("code") or "").strip() if isinstance(answer, dict) else ""
    said = (
        short_error(answer).split(" Please ")[0][:110]
        if isinstance(answer, dict)
        else "it sent no error this reader could read"
    )
    where = f"{status}, code {code}" if code else str(status)
    line = f"the gateway refused ({where}): {said}"
    if code == USER_ID_REQUIRED:
        line += " Set COMPOSIO_USER_ID beside the connected account."
    return line


def normalise(raw: dict[str, Any]) -> dict[str, Any] | None:
    """One Gmail message as this process wants it. None when it is not someone writing to us."""
    message_id = str(raw.get("messageId") or raw.get("id") or raw.get("message_id") or "").strip()
    if not message_id:
        return None
    labels = {str(label).upper() for label in (raw.get("labelIds") or raw.get("labels") or []) if isinstance(label, str)}
    if labels & {"SENT", "DRAFT"}:
        return None
    name, email = intake.parse_address(str(raw.get("sender") or raw.get("from") or ""))
    if email and email in own_addresses():
        return None
    preview = raw.get("preview") if isinstance(raw.get("preview"), dict) else {}
    subject = str(raw.get("subject") or preview.get("subject") or "").strip()
    body = str(
        raw.get("messageText")
        or raw.get("markdownFormatted")
        or preview.get("body")
        or raw.get("snippet")
        or ""
    ).strip()
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY].rstrip()
    if not (body or subject):
        return None
    return {
        "message_id": message_id,
        "thread_id": str(raw.get("threadId") or raw.get("thread_id") or ""),
        "name": name or (intake.prettify(email) if email else "") or "Someone",
        "email": email,
        "subject": subject,
        "body": body,
        "automated": bool(email and AUTOMATED.match(email.split("@")[0])),
        "received_at": _stamp(raw.get("messageTimestamp") or raw.get("date") or raw.get("internalDate")),
    }


def _stamp(value: Any) -> str:
    moment = db.parse_ts(str(value or "").strip())
    return moment.isoformat(timespec="seconds") if moment else ""


# ---------------------------------------------------------------- one pass


def seen(conn, message_id: str) -> bool:
    return conn.execute("SELECT 1 FROM inbox_messages WHERE message_id = ?", (message_id,)).fetchone() is not None


def poll_once(
    conn,
    *,
    messages: list[dict[str, Any]] | None = None,
    limit: int = MAX_PER_POLL,
    search: str | None = None,
) -> dict[str, Any]:
    """Read the newest mail and file what looks like an ask. Safe to run as often as you like.

    ``messages`` is the seam for tests and for the fixtures: given a list, this
    function needs no network at all. Dedupe is by Gmail message id and survives
    restarts, so the second pass over the same mail files nothing.
    """
    error = ""
    if messages is None:
        messages, error = fetch(limit=limit, search=search)
        if error and error != "not wired":
            log.warning("inbox read: %s", error)
    read = filed = ignored = skipped = 0
    for message in messages:
        if seen(conn, message["message_id"]):
            skipped += 1
            continue
        if message.get("automated"):
            # A machine wrote it. It is counted and remembered so the same id is
            # never read twice, and it never becomes a claim: nobody is asking the
            # owner for anything they could answer.
            record(conn, message, filed=False, claim_id=None, score=0.0)
            read += 1
            ignored += 1
            continue
        claim = intake.from_inbox(message)
        if claim is None:
            skipped += 1
            continue
        result = actions.ingest(conn, claim)
        is_ask = not result.get("chat")
        record(conn, message, filed=is_ask, claim_id=result["claim_id"], score=float(result["claim"]["score"] or 0))
        read += 1
        if is_ask:
            filed += 1
        else:
            ignored += 1
    db.set_setting(conn, "inbox_last_poll", db.now_iso())
    db.set_setting(conn, "inbox_last_filed", filed)
    db.set_setting(conn, "inbox_last_error", error)
    return {"read": read, "filed": filed, "ignored": ignored, "skipped": skipped, "error": error}


def record(conn, message: dict[str, Any], *, filed: bool, claim_id: int | None, score: float) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO inbox_messages(message_id, thread_id, sender, subject, filed, claim_id, "
        "score, received_at, read_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            message["message_id"],
            message.get("thread_id", ""),
            message.get("email", ""),
            message.get("subject", ""),
            1 if filed else 0,
            claim_id,
            score,
            message.get("received_at", ""),
            db.now_iso(),
        ),
    )
    conn.commit()


# ---------------------------------------------------------------- what a page may show


def panel(conn) -> dict[str, Any]:
    """The desk's inbox panel: counts, times, and scores. Not one word of what was read."""
    rows = conn.execute(
        "SELECT m.score, m.filed, m.received_at, m.read_at, c.category, c.stake "
        "FROM inbox_messages m LEFT JOIN claims c ON c.id = m.claim_id "
        "ORDER BY m.read_at DESC, m.message_id DESC LIMIT ?",
        (PANEL_ROWS,),
    ).fetchall()
    total = conn.execute("SELECT COUNT(*) FROM inbox_messages").fetchone()[0]
    filed = conn.execute("SELECT COUNT(*) FROM inbox_messages WHERE filed = 1").fetchone()[0]
    return {
        "wired": wired(),
        "poll_seconds": poll_seconds(),
        "last_poll": db.get_setting(conn, "inbox_last_poll"),
        "last_error": db.get_setting(conn, "inbox_last_error"),
        "read": int(total or 0),
        "filed": int(filed or 0),
        "rows": [
            {
                "n": index + 1,
                "score": float(row["score"] or 0),
                "filed": bool(row["filed"]),
                "hours": actions.hours_for(row["category"] or "favor", row["stake"] or "medium"),
                "when": row["received_at"] or row["read_at"],
            }
            for index, row in enumerate(rows)
        ],
    }


def redact(view: dict[str, Any]) -> dict[str, Any]:
    """One inbox claim cut down to what an unauthenticated page may show.

    Anyone with the URL reads the desk, so mail is never rendered there: no sender,
    no subject, no body, no draft written from it. What is left is what a decision
    actually needs — the score, the category, the hours — so the card still works
    as a slice of the week without repeating a word somebody wrote to the owner.
    """
    return {
        **view,
        "redacted": True,
        "name": "Inbox",
        "email": "",
        "phone": "",
        "subject": "",
        "ask_summary": REDACTED_ASK,
        "raw_text": "",
        "draft_reply": "",
        "reason": REDACTED_REASON,
        "thread": [],
        "neighbours": [],
        "agent": None,
        "conversation": "",
        "external_ref": "",
        "mail_message_id": "",
        "thread_ref": "",
        "forwarded_by": "",
    }


def status(conn) -> dict[str, Any]:
    return {
        "reader": "composio",
        "wired": wired(),
        "tool": slug(discover=False) if wired() else "",
        "poll_seconds": poll_seconds(),
        "last_poll": db.get_setting(conn, "inbox_last_poll"),
        "last_filed": db.setting_int(conn, "inbox_last_filed"),
        "last_error": db.get_setting(conn, "inbox_last_error"),
        "messages_read": panel(conn)["read"],
    }


# ---------------------------------------------------------------- the loop


def poll() -> dict[str, Any]:
    """One poll with its own connection, so the caller can be any thread of execution."""
    conn = db.connect()
    try:
        return poll_once(conn)
    finally:
        conn.close()


async def poll_forever(interval: float) -> None:
    """Read once now, then every ``interval`` seconds, on a thread that never blocks the app.

    A failure is one line in the log and the next poll, because a reader that stops
    reading after one bad response is worse than no reader at all.
    """
    while True:
        try:
            await asyncio.to_thread(poll)
        except Exception as exc:  # noqa: BLE001 - the loop outlives any single failure
            log.warning("inbox poll failed: %s", type(exc).__name__)
        await asyncio.sleep(interval)


def start_poller() -> asyncio.Task[None] | None:
    """The polling task, or None when nothing is wired or the loop is switched off."""
    interval = poll_seconds()
    if not wired() or interval <= 0:
        return None
    log.info("inbox reader: every %.0fs, read-only", interval)
    return asyncio.create_task(poll_forever(interval))
