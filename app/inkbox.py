"""The Inkbox door: a webhook in, the same identity back out.

Inkbox holds the phone number and the mailbox; this process only sees a JSON
envelope and an id. That means the whole door is two verbs — accept an event,
send a reply back into the conversation or thread it came from — plus one piece
of memory, so a retried delivery never files the same ask twice.

Two channels, one identity:

* ``imessage.received`` → ``POST /imessage/messages`` into the conversation,
* ``message.received``  → ``POST /mail/mailboxes/{address}/messages`` with the
  inbound RFC 5322 ``message_id`` as ``in_reply_to_message_id``.

Like every outside call in Last Slice, a dead transport costs one log line: the
reply is recorded as failed on the claim and the desk keeps working.

Nothing secret lives here. When ``INKBOX_BASE_URL`` points at a Sprites Custom
API gateway the Sprite identifies itself and the request carries no key at all;
a direct call is the only case that reads ``INKBOX_API_KEY``.

    POST {INKBOX_BASE_URL}/imessage/messages?agent_identity_id=<id>
    {"conversation_id": "...", "text": "..."}

    POST {INKBOX_BASE_URL}/mail/mailboxes/{mailbox}/messages
    {"recipients": {"to": ["..."]}, "subject": "...", "body_text": "...",
     "in_reply_to_message_id": "<abc123@example.com>"}
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
from typing import Any

import httpx

from . import db

log = logging.getLogger("lastslice.inkbox")

DEFAULT_BASE = "https://inkbox.ai/api/v1"
DEFAULT_AGENT_ID = "44d3079d-5916-4404-801a-fce890a28eb3"
DEFAULT_MAILBOX = "slice-ai@inkboxmail.com"
DEFAULT_PUBLIC_URL = "https://last-slice-app-bnchn.sprites.app"

# The shared router number the human texted `connect @slice-ai` to. Anything
# arriving from it is our own voice echoing back, never an ask.
SHARED_ROUTER = "+16504849720"

RECENT_EVENTS = 500
TIMEOUT = httpx.Timeout(12.0, connect=4.0)

EMOJI = re.compile(
    "[\U0001f000-\U0001faff\u2190-\u21ff\u2300-\u27bf\u2b00-\u2bff\ufe0f\u200d]"
)
MARKDOWN = re.compile(r"(\*\*|__|`+|~~)")


def base_url() -> str:
    return (os.environ.get("INKBOX_BASE_URL") or DEFAULT_BASE).rstrip("/")


def api_key() -> str:
    return (os.environ.get("INKBOX_API_KEY") or "").strip()


def agent_id() -> str:
    return (os.environ.get("INKBOX_AGENT_ID") or DEFAULT_AGENT_ID).strip()


def mailbox() -> str:
    """The address the agent owns and answers from: one identity, both directions."""
    return (os.environ.get("INKBOX_MAILBOX") or DEFAULT_MAILBOX).strip().lower()


def gateway_mode() -> bool:
    """A Sprites Custom API connector: the Sprite identifies itself, so no key."""
    return "/v1/gateway/" in base_url()


def wired() -> bool:
    return gateway_mode() or bool(api_key())


def mail_wired() -> bool:
    """Mail rides the same transport as the texts: a gateway connector or a key."""
    return wired()


def mode() -> str:
    """Which door is open, in words a deploy can read back over HTTP."""
    if gateway_mode():
        return "gateway (connector, no key)"
    if api_key():
        return "direct key"
    return "unwired (no key; replies will be marked failed)"


def public_url() -> str:
    return (os.environ.get("LAST_SLICE_PUBLIC_URL") or DEFAULT_PUBLIC_URL).rstrip("/")


def own_numbers() -> set[str]:
    raw = os.environ.get("INKBOX_OWN_NUMBERS", "")
    numbers = {normalise_number(part) for part in raw.split(",")}
    numbers = {number for number in numbers if number}
    return numbers | {SHARED_ROUTER}


def normalise_number(value: Any) -> str:
    """'+1 (650) 484-9720' -> '+16504849720'. '' when it is not a phone number."""
    raw = re.sub(r"[^\d+]", "", str(value or "").strip())
    if not raw:
        return ""
    if raw.startswith("00"):
        raw = "+" + raw[2:]
    digits = raw.replace("+", "")
    if len(digits) < 7 or len(digits) > 15:
        return ""
    return "+" + digits


def is_ours(identity: str) -> bool:
    number = normalise_number(identity)
    return bool(number) and number in own_numbers()


def plain(text: str) -> str:
    """A human text, not a document: no markdown, no emoji, single-spaced."""
    body = MARKDOWN.sub("", text or "")
    body = EMOJI.sub("", body)
    body = re.sub(r"^\s*[#>\-*]+\s*", "", body, flags=re.MULTILINE)
    body = re.sub(r"\s*\n\s*", "\n", body).strip()
    return body


def opening_line(name: str) -> str:
    """The only thing a stranger's first text ever gets: a receipt and a link."""
    from .voice import first_name

    first = first_name(name)
    greeting = f"Hi {first}. " if re.search(r"[A-Za-z]", first) else ""
    return (
        f"{greeting}Your text is with me, not auto-answered. "
        f"Whatever gets decided shows up on the public ledger: {public_url()}"
    )


# ---------------------------------------------------------------- event memory


def remember_event(conn: sqlite3.Connection, event_id: str, event_type: str = "") -> bool:
    """False when this envelope has already been handled. The envelope id is stable across retries."""
    if not event_id:
        # No idempotency key in the envelope: file the ask rather than drop it.
        return True
    cur = conn.execute(
        "INSERT OR IGNORE INTO imessage_events(event_id, event_type, received_at) VALUES(?, ?, ?)",
        (event_id, event_type, db.now_iso()),
    )
    seen = cur.rowcount == 0
    if not seen:
        conn.execute(
            "DELETE FROM imessage_events WHERE rowid NOT IN "
            "(SELECT rowid FROM imessage_events ORDER BY rowid DESC LIMIT ?)",
            (RECENT_EVENTS,),
        )
    conn.commit()
    return not seen


def seen_events(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM imessage_events").fetchone()["n"] or 0)


# ---------------------------------------------------------------- sending


def headers() -> dict[str, str]:
    """A gateway call carries no credential; a direct call carries the key."""
    if gateway_mode():
        return {}
    key = api_key()
    return {"X-API-Key": key} if key else {}


def _client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT)


def _error_detail(response: httpx.Response) -> str:
    try:
        decoded = response.json()
    except ValueError:
        return (response.text or "no response body").strip()[:200]
    detail = decoded.get("detail") if isinstance(decoded, dict) else None
    if isinstance(detail, dict) and detail.get("error"):
        return str(detail["error"])[:200]
    if isinstance(detail, str) and detail:
        return detail[:200]
    return str(detail or decoded)[:200]


def send_reply(conversation_id: str, text: str) -> tuple[bool, str]:
    """POST the reply into the conversation it arrived in. Returns (ok, what went wrong)."""
    if not conversation_id:
        return False, "no iMessage conversation on file"
    body = plain(text)
    if not body:
        return False, "empty reply"
    url = f"{base_url()}/imessage/messages"
    params = {"agent_identity_id": agent_id()} if agent_id() else None
    try:
        with _client() as client:
            response = client.post(
                url,
                params=params,
                json={"conversation_id": conversation_id, "text": body},
                headers=headers(),
            )
    except httpx.HTTPError as exc:
        log.warning("inkbox reply to %s failed: %s", conversation_id, exc.__class__.__name__)
        return False, f"transport error: {exc.__class__.__name__}"
    if response.status_code >= 400:
        detail = _error_detail(response)
        log.warning("inkbox reply returned %s: %s", response.status_code, detail)
        return False, f"inkbox {response.status_code}: {detail}"
    log.info("inkbox reply queued into %s", conversation_id)
    return True, ""


def send_mail(*, to: str, subject: str, body: str, in_reply_to: str = "") -> tuple[bool, str]:
    """POST a reply out of the agent's own mailbox. Threading comes from the inbound Message-ID.

    Inkbox resolves the thread from ``in_reply_to_message_id`` (the RFC 5322 id of the
    email being answered), so the reply arrives inside the conversation the ask came
    from instead of as a new one. A mailbox over its storage cap answers 402, which
    lands on the claim as a failed reply rather than as a lost one.
    """
    if not to or "@" not in to:
        return False, "no email address on file"
    text = plain(body)
    if not text:
        return False, "empty reply"
    payload: dict[str, Any] = {
        "recipients": {"to": [to]},
        "subject": (subject or "Re: your note")[:998],
        "body_text": text,
    }
    if in_reply_to:
        payload["in_reply_to_message_id"] = in_reply_to
    url = f"{base_url()}/mail/mailboxes/{mailbox()}/messages"
    try:
        with _client() as client:
            response = client.post(url, json=payload, headers=headers())
    except httpx.HTTPError as exc:
        log.warning("inkbox mail to %s failed: %s", to, exc.__class__.__name__)
        return False, f"transport error: {exc.__class__.__name__}"
    if response.status_code >= 400:
        detail = _error_detail(response)
        log.warning("inkbox mail returned %s: %s", response.status_code, detail)
        return False, f"inkbox {response.status_code}: {detail}"
    log.info("inkbox mail queued to %s", to)
    return True, ""
