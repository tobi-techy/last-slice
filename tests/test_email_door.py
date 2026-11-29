"""The email door: mail into the agent's own mailbox, a reply back out of it.

Two things are pinned here. Mail files one claim and is answered inside its own
thread, quoting the inbound Message-ID so it lands in the conversation rather than
beside it. And a message that is only conversation is answered at once with no
human in the loop, while anything that reads as an ask waits for a person — the
failure that costs somebody their evening is auto-answering a request for time.
"""

from __future__ import annotations

import json

import httpx
import pytest

from app import actions, db, inkbox, intake, llm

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
    current = actions.week(conn)
    weeks = actions.stats(conn)
    left = int(current.get("slices_left", 0) or 0)
    assert str(left) in claim["draft_reply"]
    assert str(weeks.get("chatted", 0)) not in claim["draft_reply"]
    assert "\n" not in claim["draft_reply"]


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
