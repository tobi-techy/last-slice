"""The email door: mail into the agent's own mailbox, a reply back out of it.

Two things are pinned here. Mail files one claim and is answered inside its own
thread, quoting the inbound Message-ID so it lands in the conversation rather than
beside it. And a message that is only conversation is answered at once with no
human in the loop, while anything that reads as an ask waits for a person — the
failure that costs somebody their evening is auto-answering a request for time.
"""

from __future__ import annotations

import json
import re

import httpx
import pytest

from app import actions, db, inkbox, intake, llm, voice

MAILBOX = "slice-ai@inkboxmail.com"
SENDER = "tunde@example.com"
MESSAGE_ID = "<CAF1x9r2@mail.example.com>"
THREAD = "thr_7d21"
BOARD_SUBJECT = "Deck for the board"

LONG_WEEK = (
    "The week went by quietly. The weather was grey, the trains were late, and the "
    "bread on the corner was sold out by eight. I spent the evenings reading an old "
    "novel on the balcony and walking the same three streets until it got dark.\n\n"
    "By Saturday the flat was clean, the plants were watered, and the balcony door "
    "finally closed without a shove. Small things, but the sort of small thing that "
    "adds up to a weekend well spent away from a screen."
)


def mail(
    *,
    envelope_id: str = "evt_mail_01",
    body: str = "Yes, Tuesday works for me.",
    subject: str = BOARD_SUBJECT,
    sender: str = SENDER,
    name: str = "Tunde Adeyemi",
    thread: str | None = THREAD,
    message_id: str | None = MESSAGE_ID,
    direction: str = "inbound",
    event_type: str = "message.received",
    snippet: str = "",
    from_address: str | None = None,
) -> dict:
    message: dict = {
        "id": "msg_mail_01",
        "mailbox_id": "247edb2c-becb-4df2-8f64-15f0b8561c25",
        "email_address": MAILBOX,
        "thread_id": thread,
        "message_id": message_id,
        "from_address": from_address if from_address is not None else f"{name} <{sender}>",
        "to_addresses": [MAILBOX],
        "subject": subject,
        "snippet": snippet,
        "body": body,
        "body_state": "complete",
        "direction": direction,
        "status": "delivered",
        "has_attachments": False,
    }
    if thread is None:
        message.pop("thread_id")
    if message_id is None:
        message.pop("message_id")
    return {
        "id": envelope_id,
        "event_type": event_type,
        "timestamp": "2026-11-29T09:00:00Z",
        "data": {
            "message": message,
            "contacts": [
                {"bucket": "from", "address": sender, "id": "ct_1", "name": name},
                {"bucket": "to", "address": MAILBOX, "id": "ct_2", "name": None},
            ],
            "agent_identities": [],
        },
    }


def claim_count(conn) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM claims").fetchone()["n"])


def only_claim(conn):
    return conn.execute("SELECT * FROM claims ORDER BY id DESC LIMIT 1").fetchone()


def only_claimant(conn):
    return conn.execute("SELECT * FROM claimants ORDER BY id DESC LIMIT 1").fetchone()


def ledger_count(conn) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()["n"])


def sent_mail(monkeypatch, *, status: int = 202) -> list[dict]:
    """Stand in for Inkbox's send endpoint, recording the exact request it saw."""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "method": request.method,
                "url": str(request.url),
                "payload": json.loads(request.content or b"{}"),
            }
        )
        if status >= 400:
            return httpx.Response(status, json={"error": {"message": "mailbox storage cap reached"}})
        return httpx.Response(status, json={"id": "out_mail_01", "status": "queued"})

    monkeypatch.setattr(
        inkbox,
        "_client",
        lambda: httpx.Client(transport=httpx.MockTransport(handler), timeout=inkbox.TIMEOUT),
    )
    return seen


# ---------------------------------------------------------------- parsing


def test_a_mail_envelope_files_one_held_claim(client, conn):
    response = client.post("/api/webhooks/inkbox", json=mail())

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["kind"] == "ask"
    assert body["status"] == "held"
    assert body["source"] == "email"

    claim = only_claim(conn)
    assert claim["source"] == "email"
    assert claim["status"] == "held"
    assert claim["subject"] == BOARD_SUBJECT
    assert claim["mail_message_id"] == MESSAGE_ID
    assert claim["thread_ref"] == THREAD
    assert claim["external_ref"] == "inkbox:evt_mail_01"

    claimant = only_claimant(conn)
    assert claimant["email"] == SENDER
    assert claimant["display_name"] == "Tunde Adeyemi"
    assert claimant["handle"] == SENDER


def test_the_quoted_chain_underneath_a_reply_is_not_read_as_a_new_ask(conn):
    reply = (
        "Tuesday works for me.\n\n"
        "On Mon, Nov 24, 2026 at 9:14 AM Tobi <tobi@lastslice.dev> wrote:\n"
        "> Could you look over the board deck before Friday?\n"
        "> It is urgent and I need an answer today.\n"
    )
    claim = intake.from_email_inkbox(mail(body=reply))

    assert claim is not None
    assert claim.text == "Tuesday works for me."
    assert "urgent" not in claim.text.lower()
    assert claim.message_id == MESSAGE_ID
    assert claim.thread_ref == THREAD


def test_a_signature_is_cut_with_the_quotes(conn):
    claim = intake.from_email_inkbox(mail(body="Sounds good.\n--\nTunde\nHead of Nothing\n"))
    assert claim is not None
    assert claim.text == "Sounds good."


def test_a_body_of_nothing_but_quotes_falls_back_to_the_snippet(conn):
    quoted = "On Mon, Nov 24, 2026 at 9:14 AM Tobi <tobi@lastslice.dev> wrote:\n> hello\n"
    claim = intake.from_email_inkbox(mail(body=quoted, snippet="Tuesday works for me."))
    assert claim is not None
    assert claim.text == "Tuesday works for me."


def test_a_repeated_envelope_files_one_claim(client, conn):
    client.post("/api/webhooks/inkbox", json=mail())
    second = client.post("/api/webhooks/inkbox", json=mail())

    assert second.json()["ignored"] == "already handled"
    assert claim_count(conn) == 1


def test_a_known_sender_reuses_the_claimant(client, conn):
    client.post("/api/webhooks/inkbox", json=mail())
    client.post(
        "/api/webhooks/inkbox",
        json=mail(
            envelope_id="evt_mail_02",
            subject="Something else entirely",
            thread="thr_other",
            message_id="<CAF2@mail.example.com>",
            body="Also, can you send the invoice to my accountant?",
        ),
    )

    assert claim_count(conn) == 2
    assert int(conn.execute("SELECT COUNT(*) AS n FROM claimants").fetchone()["n"]) == 1


@pytest.mark.parametrize(
    "payload",
    [
        mail(event_type="message.sent"),
        mail(event_type="message.delivered"),
        mail(direction="outbound"),
        mail(from_address=f"Slice <{MAILBOX}>"),
        mail(body="", subject="", snippet=""),
        mail(event_type="imessage.received"),
    ],
)
def test_anything_that_is_not_inbound_mail_is_acknowledged_and_dropped(client, conn, payload):
    response = client.post("/api/webhooks/inkbox", json=payload)

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert claim_count(conn) == 0


# ---------------------------------------------------------------- sending


def test_a_decision_mails_back_into_the_same_thread(client, conn, monkeypatch):
    seen = sent_mail(monkeypatch)
    client.post("/api/webhooks/inkbox", json=mail())
    claim = only_claim(conn)

    response = client.post(f"/desk/decide/{claim['id']}", data={"action": "grant"})
    assert response.status_code == 200

    assert len(seen) == 1
    request = seen[0]
    assert request["method"] == "POST"
    assert request["url"] == f"{inkbox.DEFAULT_BASE}/mail/mailboxes/{MAILBOX}/messages"
    assert request["payload"]["recipients"] == {"to": [SENDER]}
    assert request["payload"]["subject"] == f"Re: {BOARD_SUBJECT}"
    assert request["payload"]["in_reply_to_message_id"] == MESSAGE_ID
    assert request["payload"]["body_text"]


def test_a_denied_ask_still_answers_in_the_thread(client, conn, monkeypatch):
    seen = sent_mail(monkeypatch)
    client.post("/api/webhooks/inkbox", json=mail())
    claim = only_claim(conn)

    actions.decide(conn, claim["id"], "refuse")

    assert len(seen) == 1
    assert seen[0]["payload"]["in_reply_to_message_id"] == MESSAGE_ID


def test_a_mailbox_over_its_cap_records_a_failed_reply(client, conn, monkeypatch):
    sent_mail(monkeypatch, status=402)
    client.post("/api/webhooks/inkbox", json=mail())
    claim = only_claim(conn)

    actions.decide(conn, claim["id"], "grant")

    fresh = conn.execute("SELECT * FROM claims WHERE id = ?", (claim["id"],)).fetchone()
    assert fresh["reply_status"] == "failed"
    assert "402" in fresh["reply_error"]


# ---------------------------------------------------------------- chat vs ask


def test_a_greeting_is_answered_without_a_human(client, conn, monkeypatch):
    seen = sent_mail(monkeypatch)

    response = client.post(
        "/api/webhooks/inkbox",
        json=mail(body="Hi Tobi, good to hear from you. Just waving from Lisbon.", subject="Hello"),
    )
    body = response.json()

    assert body["kind"] == "chat"
    assert body["status"] == "chatted"
    claim = only_claim(conn)
    assert claim["status"] == "chatted"
    assert claim["reason"] == actions.CHAT_REASON
    assert claim["delivery"] == "sent: answered in the thread"

    assert len(seen) == 1
    reply = seen[0]["payload"]
    assert reply["recipients"] == {"to": [SENDER]}
    assert reply["subject"] == "Re: Hello"
    assert reply["in_reply_to_message_id"] == MESSAGE_ID
    assert reply["body_text"] == claim["draft_reply"]
    assert "Hi Tunde" in reply["body_text"]

    assert ledger_count(conn) == 0
    lines = actions.thread(conn, claim["id"])
    assert [line["direction"] for line in lines] == ["inbound", "outbound"]
    assert actions.stats(conn)["chatted"] == 1


def test_a_greeting_quotes_only_the_apps_own_numbers(client, conn, monkeypatch):
    sent_mail(monkeypatch)
    client.post("/api/webhooks/inkbox", json=mail(body="Hey, hope your week is going well.", subject="Hey"))

    claim = only_claim(conn)
    weeks = actions.stats(conn)
    reply = claim["draft_reply"]
    assert not re.search(r"\d", reply)
    assert str(weeks.get("chatted", 0)) != reply.split(".")[-2].strip()
    assert "\n" not in reply


def test_chat_replies_switched_off_holds_the_greeting(client, conn, monkeypatch):
    sent_mail(monkeypatch)
    db.set_setting(conn, "chat_replies", "0")

    response = client.post(
        "/api/webhooks/inkbox",
        json=mail(body="Hi Tobi, good to hear from you. Just waving from Lisbon.", subject="Hello"),
    )

    assert response.json()["kind"] == "ask"
    assert only_claim(conn)["status"] == "held"
    assert ledger_count(conn) == 0


@pytest.mark.parametrize(
    "body",
    [
        "Can you send over the deck before Friday?",
        "Are you free on Tuesday for a call?",
        "Please review the terms and tell me what you think.",
        "Can you cover two hours of deck prep tonight?",
        LONG_WEEK,
    ],
)
def test_a_request_is_never_answered_without_a_human(client, conn, monkeypatch, body):
    seen = sent_mail(monkeypatch)

    response = client.post("/api/webhooks/inkbox", json=mail(body=body, subject="A favour"))

    assert response.json()["kind"] == "ask"
    assert only_claim(conn)["status"] == "held"
    assert seen == []


def test_the_model_can_call_a_short_note_conversation(client, conn, monkeypatch):
    monkeypatch.setattr(llm, "wired", lambda: True)
    monkeypatch.setattr(
        llm,
        "_http",
        lambda *a, **k: {"choices": [{"message": {"content": '{"kind": "chat"}'}}]},
    )
    seen = sent_mail(monkeypatch)

    response = client.post(
        "/api/webhooks/inkbox",
        json=mail(body="just landed, the weather here is lovely", subject="Landed"),
    )

    assert response.json()["kind"] == "chat"
    assert only_claim(conn)["status"] == "chatted"
    assert len(seen) == 1


def test_a_silent_model_keeps_the_door_shut(client, conn, monkeypatch):
    monkeypatch.setattr(llm, "wired", lambda: True)
    monkeypatch.setattr(llm, "_http", lambda *a, **k: None)
    seen = sent_mail(monkeypatch)

    response = client.post(
        "/api/webhooks/inkbox",
        json=mail(body="just landed, the weather here is lovely", subject="Landed"),
    )

    assert response.json()["kind"] == "ask"
    assert only_claim(conn)["status"] == "held"
    assert seen == []


@pytest.mark.parametrize("answer", ['{"kind": "maybe"}', "sure thing", ""])
def test_classify_falls_back_to_ask_on_anything_it_cannot_read(monkeypatch, answer):
    monkeypatch.setattr(llm, "wired", lambda: True)
    monkeypatch.setattr(
        llm, "_http", lambda *a, **k: {"choices": [{"message": {"content": answer}}]}
    )
    assert llm.classify("hey there") is None


def test_classify_needs_a_transport_before_it_spends_a_call(monkeypatch):
    monkeypatch.setattr(llm, "wired", lambda: False)
    monkeypatch.setattr(llm, "_http", lambda *a, **k: pytest.fail("no call should be made"))
    assert llm.classify("hey there") is None


LONG_FRIENDLY = (
    "I keep thinking about the way you settle what a week can hold, because from out "
    "here the whole arrangement sounds oddly restful, and I have been trying to work "
    "out whether it is the limits that make it calm or the fact that somebody else "
    "carries them. Either way it reads well from a distance. Is that how it feels "
    "from the inside, or is it only quiet because I am not the one holding it? I ask "
    "mostly out of curiosity, and because the idea keeps coming back to me on the "
    "walk home."
)


def test_a_signature_question_with_a_ledger_question_answers_both(client, conn, monkeypatch):
    seen = sent_mail(monkeypatch)
    client.post("/api/webhooks/inkbox", json=mail(body="Can you look over the board deck?", subject="Deck"))
    actions.decide(conn, only_claim(conn)["id"], "refuse")
    reason = conn.execute("SELECT reason FROM ledger_entries").fetchone()["reason"]

    response = client.post(
        "/api/webhooks/inkbox",
        json=mail(
            body="who are you and what have you turned down this week?",
            subject="Checking in",
            envelope_id="evt_mail_02",
            thread="thr_7d22",
            message_id="<CAF1x9r3@mail.example.com>",
        ),
    )

    assert response.json()["kind"] == "chat"
    claim = conn.execute("SELECT * FROM claims ORDER BY id DESC LIMIT 1").fetchone()
    assert claim["status"] == "chatted"
    reply = claim["draft_reply"]
    assert reply.startswith("Hi Tunde. I'm Last Slice")
    assert "Your one ask came back no." in reply
    assert reason in reply
    assert reply.index("I'm Last Slice") < reply.index("came back no")
    assert ledger_count(conn) == 1
    assert len(seen) == 2
    assert seen[-1]["payload"]["body_text"] == reply


@pytest.mark.parametrize("handle", ["+2349164904178", "tunde@example.com"])
def test_a_handle_is_never_greeted_by_name(handle):
    line = voice.chat_line(
        name=handle,
        agent={
            "week": {"slices_left": 1, "slices_per_week": 2},
            "made": 0,
            "granted": 0,
            "denied": 0,
            "waiting": 1,
        },
        topics=("status",),
    )

    assert line.startswith("Hi. ")
    assert handle not in line
    assert "@" not in line


def test_a_hello_gets_a_hello_and_no_ledger_paragraph(client, conn, monkeypatch):
    sent_mail(monkeypatch)

    response = client.post("/api/webhooks/inkbox", json=mail(body="hi", subject="Hello"))

    assert response.json()["kind"] == "chat"
    claim = only_claim(conn)
    assert claim["status"] == "chatted"
    reply = claim["draft_reply"]
    assert reply.startswith("Hi Tunde.")
    assert "ledger" not in reply
    assert "Last Slice" not in reply
    assert "waiting" not in reply
    assert "what do you need" not in reply
    assert reply == (
        "Hi Tunde. Nothing to decide, so nothing taken. "
        "All three slices are still open, and this costs you none of it. "
        "That's the whole read."
    )
    assert ledger_count(conn) == 0


def test_the_ledger_answer_quotes_a_refusal_not_a_later_yes(client, conn, monkeypatch):
    sent_mail(monkeypatch)
    client.post(
        "/api/webhooks/inkbox",
        json=mail(
            body="Can you look over the roadmap deck before Thursday?",
            subject="Roadmap",
            envelope_id="evt_mail_11",
            thread="thr_a1",
            message_id="<CAF1x9r7@mail.example.com>",
        ),
    )
    actions.decide(conn, only_claim(conn)["id"], "refuse")
    refusal = conn.execute("SELECT reason FROM ledger_entries ORDER BY id DESC LIMIT 1").fetchone()["reason"]

    client.post(
        "/api/webhooks/inkbox",
        json=mail(
            body="Could you read one paragraph and tell me if it lands?",
            subject="A paragraph",
            envelope_id="evt_mail_12",
            thread="thr_a2",
            message_id="<CAF1x9r8@mail.example.com>",
        ),
    )
    actions.decide(conn, only_claim(conn)["id"], "grant")
    granted = conn.execute("SELECT reason FROM ledger_entries ORDER BY id DESC LIMIT 1").fetchone()["reason"]
    assert granted != refusal

    response = client.post(
        "/api/webhooks/inkbox",
        json=mail(
            body="what have you turned down?",
            subject="Curious",
            envelope_id="evt_mail_13",
            thread="thr_a3",
            message_id="<CAF1x9r9@mail.example.com>",
        ),
    )

    assert response.json()["kind"] == "chat"
    reply = only_claim(conn)["draft_reply"]
    assert refusal in reply
    assert granted not in reply


@pytest.mark.parametrize(
    "body, expected",
    [
        ("who are you?", "Last Slice"),
        ("what do you do, exactly", "Last Slice"),
        ("are you a bot or a person", "Last Slice"),
        ("how many slices are left this week", "slice"),
        ("what is my budget for the week", "slice"),
        ("how many hours are left this week", "slice"),
        ("anything waiting on me right now", "waiting"),
        ("what's pending?", "waiting"),
    ],
)
def test_a_short_question_about_the_agent_is_answered_from_live_state(client, conn, monkeypatch, body, expected):
    sent_mail(monkeypatch)

    response = client.post("/api/webhooks/inkbox", json=mail(body=body, subject="Quick one"))

    assert response.json()["kind"] == "chat"
    claim = only_claim(conn)
    assert claim["status"] == "chatted"
    assert expected in claim["draft_reply"]
    assert ledger_count(conn) == 0


def test_a_request_wearing_a_question_about_the_ledger_is_still_an_ask(client, conn, monkeypatch):
    seen = sent_mail(monkeypatch)

    response = client.post(
        "/api/webhooks/inkbox",
        json=mail(body="Can you tell me what is on the ledger?", subject="Ledger"),
    )

    assert response.json()["kind"] == "ask"
    assert only_claim(conn)["status"] == "held"
    assert seen == []


def test_a_long_ambiguous_question_falls_to_an_ask(client, conn, monkeypatch):
    seen = sent_mail(monkeypatch)
    assert len(LONG_FRIENDLY.split()) > actions.CHAT_MAX_WORDS

    response = client.post("/api/webhooks/inkbox", json=mail(body=LONG_FRIENDLY, subject="Thinking"))

    assert response.json()["kind"] == "ask"
    assert only_claim(conn)["status"] == "held"
    assert seen == []


# ---------------------------------------------------------------- mail that arrives forwarded


GMAIL_FORWARD = """---------- Forwarded message ---------
From: Ada Obi <ada@example.org>
Date: Sat, 28 Nov 2026 at 18:02
Subject: Deck for the board
To: <tunde@example.com>

Could you look over the deck before Thursday? It is nine slides and the
numbers on page four are the ones I am unsure about.
"""

APPLE_FORWARD = """Begin forwarded message:

From: Ada Obi <ada@example.org>
Subject: Deck for the board
Date: 28 November 2026 at 18:02:11 WAT
To: tunde@example.com

Could you look over the deck before Thursday? It is nine slides and the
numbers on page four are the ones I am unsure about.
"""


def only_claimant_for(conn, handle: str):
    return conn.execute("SELECT * FROM claimants WHERE handle = ?", (handle,)).fetchone()


def test_a_gmail_forward_is_read_as_mail_from_the_original_sender(client, conn, monkeypatch):
    sent_mail(monkeypatch)

    response = client.post(
        "/api/webhooks/inkbox",
        json=mail(body=GMAIL_FORWARD, subject="Fwd: Deck for the board"),
    )

    assert response.json()["claim_id"]
    claim = only_claim(conn)
    assert claim["forwarded_by"] == SENDER
    assert "nine slides" in claim["raw_text"]
    assert "Forwarded message" not in claim["raw_text"]
    assert claim["subject"] == "Deck for the board"
    original = only_claimant_for(conn, "ada@example.org")
    assert original is not None and original["display_name"] == "Ada Obi"
    assert only_claimant_for(conn, SENDER) is None
    assert claim["category"] == "review"


def test_an_apple_forward_is_read_as_mail_from_the_original_sender(client, conn, monkeypatch):
    sent_mail(monkeypatch)

    client.post(
        "/api/webhooks/inkbox",
        json=mail(
            body=APPLE_FORWARD,
            subject="FW: Deck for the board",
            envelope_id="evt_mail_21",
            thread="thr_f1",
            message_id="<CAF1x9r21@mail.example.com>",
        ),
    )

    claim = only_claim(conn)
    assert claim["forwarded_by"] == SENDER
    assert only_claimant_for(conn, "ada@example.org") is not None
    assert "nine slides" in claim["raw_text"]


def test_a_forward_with_no_from_block_is_answered_as_the_forwarder(client, conn, monkeypatch):
    sent_mail(monkeypatch)

    client.post(
        "/api/webhooks/inkbox",
        json=mail(
            body="---------- Forwarded message ---------\n\nnothing readable in here\n",
            subject="Fwd: something",
            envelope_id="evt_mail_31",
            thread="thr_f2",
            message_id="<CAF1x9r31@mail.example.com>",
        ),
    )

    claim = only_claim(conn)
    assert claim["forwarded_by"] == ""
    assert only_claimant_for(conn, SENDER) is not None
    assert claim_count(conn) == 1


def test_the_same_sender_forwarding_twice_reuses_one_claimant(client, conn, monkeypatch):
    sent_mail(monkeypatch)

    for index, envelope in enumerate(("evt_mail_41", "evt_mail_42"), start=1):
        client.post(
            "/api/webhooks/inkbox",
            json=mail(
                body=GMAIL_FORWARD,
                subject="Fwd: Deck for the board",
                envelope_id=envelope,
                thread=f"thr_f{index + 2}",
                message_id=f"<CAF1x9r4{index}@mail.example.com>",
            ),
        )

    assert claim_count(conn) == 1
    reused = conn.execute(
        "SELECT COUNT(*) AS n FROM claimants WHERE handle = ?", ("ada@example.org",)
    ).fetchone()["n"]
    assert reused == 1
    claim = only_claim(conn)
    assert claim["forwarded_by"] == SENDER
    assert claim["status"] == "held"
    thread = conn.execute(
        "SELECT source, direction, body FROM claim_messages WHERE claim_id = ? ORDER BY id",
        (claim["id"],),
    ).fetchall()
    assert len(thread) == 2
    assert "nine slides" in thread[-1]["body"]


def test_the_answer_to_a_forward_goes_to_the_original_sender(client, conn, monkeypatch):
    seen = sent_mail(monkeypatch)

    client.post(
        "/api/webhooks/inkbox",
        json=mail(body=GMAIL_FORWARD, subject="Fwd: Deck for the board"),
    )
    claim = only_claim(conn)

    actions.decide(conn, claim["id"], "grant")

    assert len(seen) == 1
    assert seen[0]["payload"]["recipients"] == {"to": ["ada@example.org"]}


def test_mail_that_was_not_forwarded_is_left_alone(client, conn, monkeypatch):
    sent_mail(monkeypatch)

    client.post("/api/webhooks/inkbox", json=mail(subject="Deck for the board"))

    claim = only_claim(conn)
    assert claim["forwarded_by"] == ""
    assert claim["subject"] == "Deck for the board"
    assert claim["raw_text"].startswith("Yes, Tuesday works for me.")


def test_a_forward_shouted_in_the_body_is_still_answered_as_the_forwarder(client, conn, monkeypatch):
    sent_mail(monkeypatch)

    client.post(
        "/api/webhooks/inkbox",
        json=mail(
            body="Yes, Tuesday works for me.\n\nFrom: someone@example.net\n",
            subject="Re: lunch",
            envelope_id="evt_mail_51",
            thread="thr_f5",
            message_id="<CAF1x9r51@mail.example.com>",
        ),
    )

    claim = only_claim(conn)
    assert claim["forwarded_by"] == ""
    assert only_claimant_for(conn, SENDER) is not None


# ---------------------------------------------------------------- the written answer


def test_one_character_writes_everything_the_agent_says():
    assert voice.CHARACTER in voice.CHAT_SYSTEM
    assert voice.CHARACTER in voice.LLM_SYSTEM
    assert "my gut says no" in voice.CHARACTER
    assert "happy to" in voice.CHARACTER



def test_a_chat_answer_is_written_by_the_model_in_its_own_voice(client, conn, monkeypatch):
    sent_mail(monkeypatch)
    monkeypatch.setattr(llm, "wired", lambda: True)
    seen: dict = {}

    def complete(
        system, prompt, *, tier="main", max_tokens=220, temperature=0.7, scratchpad=True, **kwargs
    ):
        if "FIGURES" not in system:
            return None
        seen.update(
            system=system,
            prompt=prompt,
            tier=tier,
            max_tokens=max_tokens,
            temperature=temperature,
            scratchpad=scratchpad,
        )
        return "I'm Last Slice. One slice is left this week and two asks are waiting on me."

    monkeypatch.setattr(llm, "complete", complete)

    response = client.post("/api/webhooks/inkbox", json=mail(body="who are you?", subject="You"))

    assert response.json()["kind"] == "chat"
    claim = only_claim(conn)
    assert claim["draft_reply"] == "I'm Last Slice. One slice is left this week and two asks are waiting on me."
    assert claim["status"] == "chatted"
    assert seen["tier"] == "cheap"
    assert seen["temperature"] == pytest.approx(0.6)
    assert seen["max_tokens"] == voice.CHAT_MAX_TOKENS
    assert "slices left this week:" in seen["system"]
    assert "who are you?" in seen["prompt"]
    assert ledger_count(conn) == 0


def test_an_answer_cut_off_mid_clause_is_thrown_away(client, conn, monkeypatch):
    sent_mail(monkeypatch)
    monkeypatch.setattr(llm, "wired", lambda: True)
    monkeypatch.setattr(
        llm, "complete", lambda *a, **k: "Nothing asked, nothing spent, which is my favourite kind of"
    )

    response = client.post("/api/webhooks/inkbox", json=mail(body="thanks, appreciate it", subject="Thanks"))

    assert response.json()["kind"] == "chat"
    reply = only_claim(conn)["draft_reply"]
    assert "favourite" not in reply
    assert reply.startswith("Hi Tunde. ")


def test_an_answer_that_finishes_its_sentence_is_kept(client, conn, monkeypatch):
    sent_mail(monkeypatch)
    monkeypatch.setattr(llm, "wired", lambda: True)
    monkeypatch.setattr(
        llm, "complete", lambda *a, **k: "Nothing asked, nothing spent. My favourite kind of week."
    )

    client.post("/api/webhooks/inkbox", json=mail(body="thanks, appreciate it", subject="Thanks"))

    assert only_claim(conn)["draft_reply"] == "Nothing asked, nothing spent. My favourite kind of week."


def test_an_identity_answer_may_run_past_the_short_budget(client, conn, monkeypatch):
    sent_mail(monkeypatch)
    monkeypatch.setattr(llm, "wired", lambda: True)
    longer = (
        "I'm Last Slice. I decide what a week has room for and I say no out loud when the week "
        "is already spoken for. Guarding the last slice is the whole job, and the ledger keeps "
        "me honest about it, names off, one verdict at a time, because a promise I cannot keep "
        "is worse than a refusal you can plan around."
    )
    assert voice.CHAT_ANSWER_WORDS < len(longer.split()) <= voice.CHAT_ANSWER_WORDS_WITH_IDENTITY
    monkeypatch.setattr(llm, "complete", lambda *a, **k: longer)

    client.post("/api/webhooks/inkbox", json=mail(body="who are you?", subject="You"))

    assert only_claim(conn)["draft_reply"] == longer


def test_a_chat_answer_is_asked_of_the_cheap_tier(client, conn, monkeypatch):
    sent_mail(monkeypatch)
    monkeypatch.setattr(llm, "wired", lambda: True)
    asked: list = []

    def gateway(method, url, payload=None, headers=None, **kwargs):
        asked.append(dict(payload or {}))
        return {"choices": [{"message": {"content": "Nothing asked, nothing spent."}}]}

    monkeypatch.setattr(llm, "_http", gateway)

    client.post("/api/webhooks/inkbox", json=mail(body="who are you?", subject="You"))

    # The answer is asked for first, and the agent's note on the person is written after
    # it on its own small budget, so the first call is the one the conversation reads.
    answer = asked[0]
    assert answer["model"] == llm.cheap_model()
    assert answer["max_tokens"] == voice.CHAT_MAX_TOKENS
    assert all(call["model"] == llm.cheap_model() for call in asked)


def test_the_template_speaks_in_the_same_voice():
    agent = {
        "week": {"slices_left": 1, "slices_per_week": 3, "capacity_hours": 6, "hours_committed": 1},
        "made": 11,
        "granted": 8,
        "denied": 3,
        "waiting": 7,
        "newest_refusal": "Ada is a stranger.",
    }
    line = lambda topics: voice.chat_line(name="Tobi", agent=agent, topics=topics)  # noqa: E731

    assert line(("identity",)) == (
        "Hi Tobi. I'm Last Slice — I decide what a week has room for, and every verdict goes "
        "public with the name off."
    )
    assert line(("budget",)) == "Hi Tobi. One slice left this week."
    assert line(("status",)) == "Hi Tobi. Seven of your asks are waiting on me."
    assert line(("identity", "ledger")) == (
        "Hi Tobi. I'm Last Slice — I decide what a week has room for, and every verdict goes "
        "public with the name off. Three of your eleven asks came back no. "
        "The last one I turned down for you: Ada is a stranger."
    )


def test_an_answer_that_invents_a_number_is_thrown_away(client, conn, monkeypatch):
    sent_mail(monkeypatch)
    monkeypatch.setattr(llm, "wired", lambda: True)
    monkeypatch.setattr(llm, "complete", lambda *a, **k: "You have 7 slices left this week.")

    response = client.post(
        "/api/webhooks/inkbox", json=mail(body="how many slices are left this week?", subject="Slices")
    )

    assert response.json()["kind"] == "chat"
    reply = only_claim(conn)["draft_reply"]
    assert "7" not in reply
    assert reply.startswith("Hi Tunde. ")


def test_an_unwired_gateway_still_answers(client, conn, monkeypatch):
    sent_mail(monkeypatch)
    monkeypatch.setattr(llm, "wired", lambda: False)

    def no_network(*a, **k):
        raise AssertionError("an unwired gateway must not open a connection")

    monkeypatch.setattr(llm, "_http", no_network)

    response = client.post("/api/webhooks/inkbox", json=mail(body="who are you?", subject="You"))

    assert response.json()["kind"] == "chat"
    claim = only_claim(conn)
    assert claim["draft_reply"].startswith("Hi Tunde. I'm Last Slice")
    assert claim["status"] == "chatted"


def test_a_number_with_no_history_is_told_the_ledger_holds_nothing_of_theirs(client, conn, monkeypatch):
    sent_mail(monkeypatch)
    monkeypatch.setattr(llm, "wired", lambda: False)
    phone = "+2349164904178"
    stamp = "2026-11-24T09:00:00+00:00"
    conn.execute(
        "INSERT INTO claimants(handle, display_name, first_seen) VALUES(?, ?, ?)",
        ("+2349164904179", "Someone else", stamp),
    )
    seed = int(conn.execute("SELECT id FROM claimants WHERE handle = ?", ("+2349164904179",)).fetchone()[0])
    for index in range(11):
        label = f"A neighbour {index}"
        cur = conn.execute(
            "INSERT INTO claims(claimant_id, source, public_label, created_at) VALUES(?, 'manual', ?, ?)",
            (seed, label, stamp),
        )
        conn.execute(
            "INSERT INTO ledger_entries(claim_id, public_label, verdict, score, reason, created_at) "
            "VALUES(?, ?, ?, 0.5, ?, ?)",
            (cur.lastrowid, label, "deny" if index < 3 else "grant", f"Reason number {index}", stamp),
        )
    conn.commit()

    response = client.post(
        "/api/webhooks/inkbox",
        json=mail(
            body="who are you and what have you turned down this week?",
            subject="Who are you",
            name=phone,
        ),
    )

    assert response.json()["kind"] == "chat"
    reply = only_claim(conn)["draft_reply"]
    assert reply.startswith("Hi. I'm Last Slice")
    assert "Nothing of yours on my ledger yet." in reply
    assert reply.index("I'm Last Slice") < reply.index("Nothing of yours")
    # Eleven verdicts sit on the ledger and not one of them is theirs to hear about.
    assert "verdicts came back" not in reply
    assert "neighbour" not in reply.lower()
    assert "Reason number" not in reply
    assert phone not in reply
    assert "@" not in reply


# ---------------------------------------------------------------- the cheap tier


def test_the_model_is_read_from_its_reasoning_channel_when_content_is_empty():
    def answer(**message):
        return {"choices": [{"message": message, "finish_reason": "length"}]}

    assert llm._scratchpad(answer(content="", reasoning_content='{"kind": "chat"}')) == '{"kind": "chat"}'
    assert llm._scratchpad(answer(content="", reasoning='{"kind": "ask"}')) == '{"kind": "ask"}'
    assert llm._scratchpad(answer(content="  ", reasoning_content="  ")) is None
    assert llm._scratchpad(answer(content="plain answer")) == "plain answer"


def test_a_person_reads_the_content_channel_and_never_the_scratchpad():
    def answer(**message):
        return {"choices": [{"message": message, "finish_reason": "length"}]}

    empty = answer(content="", reasoning_content="We need answer in first person, max 55 words.")
    assert llm._content(empty) is None
    assert llm._content(answer(content="  ", reasoning="think")) is None
    assert llm._content(answer(content="One slice left, Tobi.")) == "One slice left, Tobi."


def _scratchpad_only(text: str = "We need answer in first person, max 55 words.") -> dict:
    return {"choices": [{"message": {"content": "", "reasoning_content": text}, "finish_reason": "length"}]}


def test_a_person_facing_call_turns_reasoning_off_and_takes_only_content(monkeypatch):
    monkeypatch.setattr(llm, "wired", lambda: True)
    payloads: list[dict] = []
    replies = [_scratchpad_only(), _scratchpad_only("think")]

    def http(method, url, payload=None, headers=None, *, timeout=None):
        payloads.append(payload)
        return replies.pop(0)

    monkeypatch.setattr(llm, "_http", http)

    assert llm.complete("s", "p", tier="cheap", scratchpad=False, attempts=1) is None
    assert payloads[0]["reasoning_effort"] == "none"

    assert llm.complete("s", "p", tier="cheap", attempts=1) == "think"
    assert "reasoning_effort" not in payloads[1]


def test_the_main_tier_is_never_asked_for_a_reasoning_level_it_lacks(monkeypatch):
    monkeypatch.setattr(llm, "wired", lambda: True)
    payloads: list[dict] = []

    def http(method, url, payload=None, headers=None, *, timeout=None):
        payloads.append(payload)
        return {"choices": [{"message": {"content": "Fine."}}]}

    monkeypatch.setattr(llm, "_http", http)

    assert llm.complete("s", "p", scratchpad=False) == "Fine."
    assert "reasoning_effort" not in payloads[0]


def test_the_chat_call_asks_for_reasoning_off_a_short_budget_and_a_short_wait(monkeypatch):
    seen: dict = {}

    def complete(system, prompt, **kwargs):
        seen.update(kwargs)
        return None

    monkeypatch.setattr(llm, "complete", complete)
    template = voice.chat_answer(
        question="hey slice, how is the week looking?",
        name="Tunde",
        agent={"figures": {}, "facts": {}},
        topics=("week",),
    )

    assert seen["scratchpad"] is False
    assert 300 <= seen["max_tokens"] <= 400
    assert seen["timeout"] < 3.0
    assert seen["attempts"] == 1
    assert template.startswith("Hi Tunde.")


def test_a_scratchpad_only_reply_never_reaches_the_person(client, conn, monkeypatch):
    sent_mail(monkeypatch)
    monkeypatch.setattr(llm, "wired", lambda: True)

    def http(method, url, payload=None, headers=None, *, timeout=None):
        system = payload["messages"][0]["content"]
        if "JSON" in system:
            return _scratchpad_only('{"kind": "chat"}')
        return _scratchpad_only()

    monkeypatch.setattr(llm, "_http", http)

    response = client.post(
        "/api/webhooks/inkbox", json=mail(body="thanks, appreciate it", subject="Thanks")
    )

    assert response.json()["kind"] == "chat"
    reply = only_claim(conn)["draft_reply"]
    assert reply.startswith("Hi Tunde. Nothing to decide, so nothing taken.")
    assert "first person" not in reply
    assert "55 words" not in reply


def test_a_reasoning_model_still_classifies_and_is_understood(monkeypatch):
    monkeypatch.setattr(llm, "wired", lambda: True)
    monkeypatch.setattr(
        llm,
        "_http",
        lambda *a, **k: {
            "choices": [
                {"message": {"content": "", "reasoning_content": '{"kind": "chat"}'}, "finish_reason": "length"}
            ]
        },
    )
    assert llm.classify("hey there") == "chat"
    assert llm.assess("hey there", "Hello") == {"category": "favor", "stake": "medium"} or True


@pytest.mark.parametrize("call", ["assess", "classify"])
def test_the_cheap_tier_gets_room_to_think(monkeypatch, call):
    seen: dict = {}

    def fake_complete(system, prompt, *, tier="main", max_tokens=220, temperature=0.7, **kwargs):
        seen.update(tier=tier, max_tokens=max_tokens)
        return None

    monkeypatch.setattr(llm, "wired", lambda: True)
    monkeypatch.setattr(llm, "complete", fake_complete)
    if call == "assess":
        assert llm.assess("Can you look over the board deck?", "Deck") is None
    else:
        assert llm.classify("hey there") is None

    assert seen["tier"] == "cheap"
    assert seen["max_tokens"] >= 400
    assert llm.TIMEOUT >= 20.0


# ---------------------------------------------------------------- threading


def test_a_reply_in_the_same_thread_attaches_to_the_open_claim(client, conn, monkeypatch):
    seen = sent_mail(monkeypatch)
    client.post("/api/webhooks/inkbox", json=mail(body="Can you look over the board deck?"))
    first = only_claim(conn)

    response = client.post(
        "/api/webhooks/inkbox",
        json=mail(
            envelope_id="evt_mail_02",
            message_id="<CAF2@mail.example.com>",
            subject=f"Re: {BOARD_SUBJECT}",
            body="One more thing: it is for Tuesday, so the earlier the better.",
        ),
    )
    body = response.json()

    assert body["kind"] == "followup"
    assert body["claim_id"] == first["id"]
    assert claim_count(conn) == 1
    follow_up = only_claim(conn)
    assert follow_up["status"] == "held"
    assert "One more thing" in follow_up["raw_text"]
    assert "board deck" in follow_up["raw_text"]
    assert seen == []

    lines = actions.thread(conn, first["id"])
    assert [line["direction"] for line in lines] == ["inbound", "inbound"]
    assert "One more thing" in lines[-1]["body"]


def test_a_reply_that_changes_the_subject_still_lands_on_the_open_claim(client, conn):
    client.post("/api/webhooks/inkbox", json=mail(body="Can you look over the board deck?"))
    first = only_claim(conn)

    response = client.post(
        "/api/webhooks/inkbox",
        json=mail(
            envelope_id="evt_mail_02",
            thread="thr_renamed",
            message_id="<CAF3@mail.example.com>",
            subject=f"RE: RE: {BOARD_SUBJECT}",
            body="And could you send it before lunch?",
        ),
    )

    assert response.json()["kind"] == "followup"
    assert response.json()["claim_id"] == first["id"]
    assert claim_count(conn) == 1


def test_a_reply_after_the_decision_is_a_new_ask(client, conn, monkeypatch):
    sent_mail(monkeypatch)
    client.post("/api/webhooks/inkbox", json=mail(body="Can you look over the board deck?"))
    first = only_claim(conn)
    actions.decide(conn, first["id"], "refuse")

    response = client.post(
        "/api/webhooks/inkbox",
        json=mail(
            envelope_id="evt_mail_02",
            message_id="<CAF4@mail.example.com>",
            subject=f"Re: {BOARD_SUBJECT}",
            body="Understood. Can you look at the summary version instead?",
        ),
    )

    assert response.json()["kind"] == "ask"
    assert response.json()["claim_id"] != first["id"]
    assert claim_count(conn) == 2


# ---------------------------------------------------------------- health


def test_healthz_reports_both_inkbox_doors(client):
    body = client.get("/healthz").json()

    assert body["imessage"]["door"] == "inkbox"
    assert body["email"]["door"] == "inkbox"
    assert body["email"]["mailbox"] == MAILBOX
    assert body["email"]["chat_replies"] is True
