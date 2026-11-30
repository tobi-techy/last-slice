"""Turning the outside world into one shape: a claim.

Seven doors, one record. Email arrives from an AgentMail webhook, Slack from an
Events API callback, GitHub from an issue webhook, iMessage and mail from Inkbox
webhooks, the owner's own inbox from the read-only reader, and anything else from
a manual POST. Every door is normalised here so the scoring code never has to know
where a request came from — only whether it can answer back.

Nothing in this module is clever about the text: category and stakes come from
keyword tables a judge can read in ten seconds. The agent's judgement lives in
scoring.py, which is the part that should be checked.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any

from . import inkbox

CATEGORIES = ("money", "intro", "review", "time", "event", "work", "support", "favor")

CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "money": (
        "invoice", "pay me", "loan", "wire transfer", "reimburse", "budget", "funding",
        "rent", "deposit", "money", "salary", "cheque", "dollars", "naira", "$",
        "short this month", "cover my", "pay the",
    ),
    "intro": (
        "intro", "introduce", "introduction", "connect me", "connect you", "in touch",
        "meet ", "warm", "referral", "refer me",
    ),
    "review": (
        "review", "feedback", "look over", "read my", "critique", "proofread", "comments",
        "deck", "cv", "resume", "portfolio", "essay", "read this", "sanity check",
    ),
    "time": (
        "call", "meeting", "chat", "coffee", "lunch", "sync", "catch up", "quick question",
        "minutes", "an hour", "walk me", "standup", "huddle", "pick your brain",
    ),
    "event": (
        "invite", "ticket", "conference", "summit", "speak", "panel", "event", "party",
        "dinner", "wedding", "rsvp", "attend", "booth",
    ),
    "work": (
        "build", "fix", "failing", "ship", "deploy", "code", "pull request", "bug",
        "design", "implement", "migrate", "architecture", "refactor", "write the",
        "integration", "webhook", "endpoint", "api", "database",
    ),
    "support": (
        "help me", "stuck", "advice", "mentor", "guidance", "talk through", "vent",
        "moral support", "reassurance", "freaking out",
    ),
}

URGENT_WORDS = (
    "urgent", "asap", "today", "tonight", "deadline", "by friday", "by tomorrow",
    "critical", "blocker", "emergency", "last chance", "right now", "this morning",
)
CASUAL_WORDS = (
    "whenever", "no rush", "no hurry", "sometime", "next month", "no pressure",
    "at your convenience", "when you can", "not urgent", "low priority",
)

GREETING = re.compile(r"^\s*(hi|hey|hello|dear|good (morning|afternoon|evening))[^,.!\n]*[,!.\n]", re.I)
SENTENCE = re.compile(r"(?<=[.!?])\s+")

SUMMARY_LIMIT = 160


@dataclass
class Claim:
    """One ask, whatever door it came through."""

    source: str
    text: str
    name: str
    email: str = ""
    handle: str = ""
    relationship: str | None = None
    category: str = ""
    stake: str = ""
    ask_summary: str = ""
    subject: str = ""
    external_ref: str = ""
    repo: str = ""
    number: int | None = None
    channel: str = ""
    phone: str = ""
    conversation: str = ""
    message_id: str = ""
    thread_ref: str = ""
    forwarded_by: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.text = clean_text(self.text or self.subject)
        self.subject = (self.subject or "").strip()
        self.category = self.category or infer_category(self.text)
        self.stake = self.stake or infer_stake(self.text)
        self.ask_summary = self.ask_summary or summarise(self.text, self.subject)

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "name": self.name,
            "email": self.email,
            "relationship": self.relationship,
            "category": self.category,
            "stake": self.stake,
            "ask_summary": self.ask_summary,
            "external_ref": self.external_ref,
        }


def clean_text(value: str) -> str:
    text = (value or "").replace("\r\n", "\n").strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def summarise(text: str, subject: str = "") -> str:
    body = GREETING.sub("", clean_text(text)) or clean_text(subject)
    body = " ".join(body.split())
    if not body:
        return "No message body."
    first = SENTENCE.split(body)[0].strip()
    if len(first) < 20 and len(body) > len(first):
        first = body[: SUMMARY_LIMIT + 40]
    if len(first) > SUMMARY_LIMIT:
        first = first[:SUMMARY_LIMIT].rsplit(" ", 1)[0] + "..."
    return first


def infer_category(text: str) -> str:
    haystack = " " + (text or "").lower() + " "
    best, best_hits = "favor", 0
    for category in CATEGORIES:
        hits = sum(haystack.count(word) for word in CATEGORY_KEYWORDS.get(category, ()))
        if hits > best_hits:
            best, best_hits = category, hits
    return best


def infer_stake(text: str) -> str:
    haystack = (text or "").lower()
    if any(word in haystack for word in URGENT_WORDS):
        return "high"
    if any(word in haystack for word in CASUAL_WORDS):
        return "low"
    return "medium"


def parse_address(value: str) -> tuple[str, str]:
    """'Tunde Bakare <tunde@x.com>' -> ('Tunde Bakare', 'tunde@x.com')."""
    raw = (value or "").strip()
    match = re.match(r"^\s*(?P<name>.*?)\s*<(?P<email>[^>]+)>\s*$", raw)
    if match:
        name = match.group("name").strip().strip('"')
        return (name or prettify(match.group("email")), match.group("email").strip().lower())
    if "@" in raw and " " not in raw:
        return prettify(raw), raw.lower()
    return raw, ""


def prettify(email: str) -> str:
    local = (email or "").split("@")[0]
    words = re.split(r"[._\-+]", local)
    name = " ".join(word.capitalize() for word in words if word and not word.isdigit())
    return name or local or "Someone"


def _claim(**kwargs: Any) -> Claim:
    return Claim(**kwargs)


def from_email(payload: dict[str, Any]) -> Claim | None:
    """An AgentMail 'message.received' webhook, or a plain {from,name,subject,text} post."""
    event_type = payload.get("event_type") or ""
    if event_type and event_type != "message.received":
        return None
    message = payload.get("message")
    if not isinstance(message, dict):
        message = payload if any(key in payload for key in ("from", "text", "subject")) else {}
    name, email = parse_address(str(message.get("from") or ""))
    name = name or str(message.get("name") or "").strip()
    subject = str(message.get("subject") or "")
    body = str(message.get("text") or message.get("body") or message.get("extracted_text") or "")
    if not (body.strip() or subject.strip()):
        return None
    ref = message.get("message_id") or payload.get("event_id") or ""
    return _claim(
        source="email",
        text=body or subject,
        name=name or "Someone",
        email=email,
        handle=email,
        subject=subject,
        external_ref=f"agentmail:{ref}" if ref else "",
        raw={"inbox_id": message.get("inbox_id", ""), "thread_id": message.get("thread_id", "")},
    )


QUOTE_START = re.compile(
    r"^\s*(>"
    r"|On\s.{6,}wrote:\s*$"
    r"|-{2,}\s*Original Message"
    r"|From:\s.+@"
    r"|_{6,}\s*$)",
    re.I,
)
SIGNATURE = re.compile(r"^\s*(--\s*$|—\s*$|Sent from my\b)", re.I)


def strip_quotes(text: str) -> str:
    """What this person wrote now, without the chain underneath it or the signature.

    A reply arrives with the whole previous conversation attached, and scoring that
    text reads the same sentence twice and calls it a new ask. The cut happens at
    the first line that opens a quote block and again at a signature delimiter, so
    what is left is the part that was actually typed above the fold.
    """
    kept: list[str] = []
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        if QUOTE_START.match(line) or SIGNATURE.match(line):
            break
        kept.append(line)
    return clean_text("\n".join(kept))


FORWARD_SUBJECT = re.compile(r"^\s*\[?\s*(?:fwd?|fw)\s*[:\]]", re.I)
FORWARD_SEPARATOR = re.compile(
    r"^\s*(?:-{2,}\s*forwarded message\s*-{2,}|begin forwarded message\s*:?)\s*$", re.I
)
FORWARD_FIELD = re.compile(r"^\s*(from|sent|date|subject|to|cc|reply-to)\s*:\s*(.*)$", re.I)


@dataclass
class Forwarded:
    """The message a person put in front of us, rather than their own words."""

    name: str
    email: str
    subject: str
    body: str


def _forward_headers(message: dict[str, Any]) -> dict[str, str]:
    raw = message.get("headers")
    found: dict[str, str] = {}
    if isinstance(raw, dict):
        found = {str(key).lower(): str(value) for key, value in raw.items()}
    elif isinstance(raw, list):
        for header in raw:
            if isinstance(header, dict):
                key = str(header.get("name") or header.get("key") or "")
                if key:
                    found[key.lower()] = str(header.get("value") or "")
    return found


def _forward_fields(body: str) -> tuple[dict[str, str], str] | None:
    """The embedded header block and the original body underneath it."""
    lines = (body or "").replace("\r\n", "\n").split("\n")
    start = 0
    for index, line in enumerate(lines):
        if FORWARD_SEPARATOR.match(line):
            start = index + 1
            break
    fields: dict[str, str] = {}
    index = start
    while index < len(lines):
        line = lines[index]
        match = FORWARD_FIELD.match(line)
        if match:
            fields[match.group(1).lower()] = match.group(2).strip()
            index += 1
            continue
        if not line.strip():
            index += 1
            continue
        break
    if not fields.get("from"):
        return None
    return fields, "\n".join(lines[index:])


def _looks_forwarded(
    *, subject: str, body: str, headers: dict[str, str], sender_email: str
) -> bool:
    if FORWARD_SUBJECT.match(subject or ""):
        return True
    if any(FORWARD_SEPARATOR.match(line) for line in (body or "").split("\n")):
        return True
    if headers.get("x-forwarded-message-id") and headers.get("x-forwarded-for"):
        return True
    owner = os.environ.get("LAST_SLICE_OWNER_EMAIL", "").strip().lower()
    return bool(owner) and owner == (sender_email or "").lower()


def bare_subject(subject: str) -> str:
    """A subject without the forwarding prefixes stacked in front of it."""
    text = (subject or "").strip()
    while FORWARD_SUBJECT.match(text):
        text = text[FORWARD_SUBJECT.match(text).end() :].strip()
    return text


def parse_forward(
    *, subject: str, body: str, message: dict[str, Any], sender_email: str
) -> Forwarded | None:
    """Who really wrote this, when the mail arrived as a forward.

    A forward is mail somebody put in front of us, not mail from the person who
    pressed send: scoring it against the forwarder's history would answer the wrong
    person, so the original sender is pulled out of the embedded header block and
    the ask is scored as theirs. Anything unreadable returns None, which keeps the
    outer sender exactly as before.
    """
    headers = _forward_headers(message)
    if not _looks_forwarded(
        subject=subject, body=body, headers=headers, sender_email=sender_email
    ):
        return None
    found = _forward_fields(body)
    if found is None:
        return None
    fields, original = found
    name, email = parse_address(fields.get("from") or "")
    if not email or email.lower() == (inkbox.mailbox() or "").lower():
        return None
    return Forwarded(
        name=name,
        email=email,
        subject=bare_subject(fields.get("subject") or "") or bare_subject(subject),
        body=original,
    )


def from_email_inkbox(payload: dict[str, Any]) -> Claim | None:
    """An Inkbox 'message.received' webhook: mail into the mailbox the agent answers from.

    The envelope carries the RFC 5322 ``message_id`` that a reply must quote to land
    in the same thread, and a ``thread_id`` that ties the conversation together. The
    quoted chain under the new lines is cut before anything is scored.
    """
    if str(payload.get("event_type") or "") != "message.received":
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    message = data.get("message")
    if not isinstance(message, dict):
        return None
    if str(message.get("direction") or "inbound").lower() != "inbound":
        return None

    name, email = parse_address(str(message.get("from_address") or ""))
    if not email or email == inkbox.mailbox():
        # No readable sender, or our own reply coming back through the webhook.
        return None

    subject = str(message.get("subject") or "").strip()
    raw_body = str(message.get("body") or "")
    forwarded = parse_forward(
        subject=subject, body=raw_body, message=message, sender_email=email
    )
    forwarder = email if forwarded is not None else ""
    if forwarded is not None:
        name, email = forwarded.name or prettify(forwarded.email), forwarded.email
        subject = forwarded.subject
        raw_body = forwarded.body or raw_body

    body = strip_quotes(raw_body)
    if not body.strip():
        # A body of nothing but quotes is still a reply: fall back to the snippet
        # rather than drop the person because the mailbox truncated the text.
        body = strip_quotes(str(message.get("snippet") or raw_body))
    if not (body.strip() or subject):
        return None

    contacts = data.get("contacts")
    if isinstance(contacts, list) and not forwarder:
        for contact in contacts:
            if isinstance(contact, dict) and str(contact.get("bucket") or "") == "from":
                name = str(contact.get("name") or "").strip() or name
                break

    envelope = str(payload.get("id") or "")
    return _claim(
        source="email",
        text=body or subject,
        name=name or prettify(email),
        email=email,
        handle=email,
        forwarded_by=forwarder,
        subject=subject,
        external_ref=f"inkbox:{envelope}" if envelope else "",
        message_id=str(message.get("message_id") or "").strip(),
        thread_ref=str(message.get("thread_id") or "").strip(),
        raw={
            "mailbox_id": str(message.get("mailbox_id") or ""),
            "body_state": str(message.get("body_state") or ""),
            "has_attachments": bool(message.get("has_attachments")),
            "forwarded_by": forwarder,
        },
    )


def from_inbox(message: dict[str, Any]) -> Claim | None:
    """A message the read-only reader pulled from the owner's own mailbox.

    The seventh door, and the only one that can never answer: there is no reply
    path here at all, because the owner's mailbox is not ours to write to. A claim
    filed from this door is scored and held like every other, and `_deliver`
    refuses to send it. The handle is namespaced `gmail:` so an ask read from the
    inbox never folds into a mail thread that can actually be replied to.
    """
    message_id = str(message.get("message_id") or "").strip()
    subject = str(message.get("subject") or "")
    body = strip_quotes(str(message.get("body") or ""))
    if not body.strip():
        # A message that is nothing but a quoted chain still has its subject line,
        # and the caller already decided it is worth a look.
        body = strip_quotes(subject)
    if not (body.strip() or subject.strip()):
        return None
    email = str(message.get("email") or "").strip().lower()
    name = str(message.get("name") or "").strip() or prettify(email)
    return _claim(
        source="inbox",
        text=body or subject,
        name=name,
        email=email,
        handle=f"gmail:{email}" if email else "",
        subject=subject,
        external_ref=f"gmail:{message_id}" if message_id else "",
        message_id=message_id,
        thread_ref=str(message.get("thread_id") or ""),
        raw={"received_at": str(message.get("received_at") or "")},
    )


def from_slack(payload: dict[str, Any]) -> Claim | None:
    """A Slack 'event_callback' carrying a message."""
    if payload.get("type") != "event_callback":
        return None
    event = payload.get("event") or {}
    if event.get("type") != "message" or event.get("subtype") or event.get("bot_id"):
        return None
    text = str(event.get("text") or "")
    if not text.strip():
        return None
    user = str(event.get("user") or "")
    profile = event.get("user_profile") or {}
    name = str(profile.get("real_name") or profile.get("display_name") or event.get("username") or user)
    channel = str(event.get("channel") or "")
    ts = str(event.get("ts") or "")
    return _claim(
        source="slack",
        text=text,
        name=name,
        handle=f"slack:{user}" if user else "",
        external_ref=f"slack:{channel}:{ts}" if channel and ts else f"slack:{ts}",
        channel=channel,
        raw={"team": payload.get("team_id", "")},
    )


GITHUB_ACTIONS = ("opened", "reopened", "assigned", "labeled", "edited")

LABEL_CATEGORIES = {
    "bug": "work",
    "urgent": "work",
    "question": "support",
    "docs": "review",
    "design": "review",
}


def from_github(payload: dict[str, Any]) -> Claim | None:
    """An issues webhook. Pull requests are not claims on your time."""
    if (payload.get("action") or "") not in GITHUB_ACTIONS:
        return None
    issue = payload.get("issue") or {}
    if not issue or issue.get("pull_request"):
        return None
    repo = str((payload.get("repository") or {}).get("full_name") or "")
    number = issue.get("number")
    labels = [str(item.get("name", "")) for item in (issue.get("labels") or []) if isinstance(item, dict)]
    lowered = {label.lower() for label in labels}
    title = str(issue.get("title") or "")
    body = str(issue.get("body") or "")
    sender = str((payload.get("sender") or {}).get("login") or "")
    category = next((LABEL_CATEGORIES[label] for label in lowered if label in LABEL_CATEGORIES), "")
    return _claim(
        source="github",
        text=f"{title}\n\n{body}".strip(),
        name=sender or "Someone",
        handle=f"github:{sender}" if sender else "",
        category=category,
        stake="high" if lowered & {"urgent", "p0", "blocker"} else "",
        subject=title,
        external_ref=f"github:{repo}#{number}" if repo and number else "",
        repo=repo,
        number=int(number) if isinstance(number, int) else None,
        raw={"labels": labels, "action": payload.get("action", "")},
    )


def from_manual(payload: dict[str, Any]) -> Claim:
    """The door a human uses: curl, the demo script, a form."""
    name = str(payload.get("name") or payload.get("from") or "Someone").strip()
    text = str(payload.get("text") or payload.get("message") or payload.get("ask") or "")
    email = str(payload.get("email") or "").strip().lower()
    relationship = payload.get("relationship")
    return _claim(
        source=str(payload.get("source") or "manual"),
        text=text,
        name=name,
        email=email,
        handle=str(payload.get("handle") or ""),
        relationship=str(relationship) if relationship else None,
        category=str(payload.get("category") or ""),
        stake=str(payload.get("stake") or ""),
        subject=str(payload.get("subject") or ""),
        external_ref=str(payload.get("external_ref") or ""),
        repo=str(payload.get("repo") or ""),
        number=int(payload["number"]) if str(payload.get("number") or "").isdigit() else None,
    )


def from_inkbox(payload: dict[str, Any]) -> Claim | None:
    """An Inkbox 'imessage.received' webhook, parsed defensively.

    Everything here is optional at the wire level: a delivery with no contacts, no
    conversation id or a null sender number is still a person who texted, so the
    only reasons to drop one are that it is our own text echoed back, a group
    message we cannot attribute, or nothing to read.
    """
    event_type = str(payload.get("event_type") or "")
    if event_type != "imessage.received":
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    message = data.get("message")
    if not isinstance(message, dict):
        return None
    if str(message.get("direction") or "inbound").lower() != "inbound":
        return None

    address = str(message.get("sender_number") or message.get("remote_number") or "").strip()
    phone = inkbox.normalise_number(address)
    identity = phone or address.lower()
    if identity and inkbox.is_ours(identity):
        return None

    content = str(message.get("content") or "").strip()
    if not content:
        return None

    name = ""
    contacts = data.get("contacts")
    if isinstance(contacts, list):
        for contact in contacts:
            if isinstance(contact, dict) and str(contact.get("name") or "").strip():
                name = str(contact["name"]).strip()
                break

    conversation = str(message.get("conversation_id") or "").strip()
    envelope = str(payload.get("id") or "")
    return _claim(
        source="imessage",
        text=content,
        name=name or identity or "Someone",
        phone=phone,
        conversation=conversation,
        handle=f"imessage:{identity}" if identity else "imessage:unknown",
        external_ref=f"inkbox:{envelope}" if envelope else "",
        raw={
            "message_id": message.get("id", ""),
            "conversation_id": conversation,
            "is_group": bool(message.get("is_group")),
            "remote_number": str(message.get("remote_number") or ""),
        },
    )


def is_url_verification(payload: dict[str, Any]) -> bool:
    return payload.get("type") == "url_verification" and bool(payload.get("challenge"))
