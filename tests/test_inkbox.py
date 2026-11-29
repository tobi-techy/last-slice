"""The iMessage door: an Inkbox envelope in, a text back out.

No test here touches the network. The send path is proved against a mock
transport, which is enough to pin the one thing that matters on stage — the exact
request the Sprite makes, and what the claim records when Inkbox says no.
"""

from __future__ import annotations

import json
import sqlite3

import httpx
import pytest

from app import actions, db, inkbox, intake

ROUTER = "+16504849720"
STRANGER = "+16505550142"
GATEWAY = "https://api.sprites.dev/v1/gateway/custom_api/qNAi4434nlbmmg0Mt2Tv2w/api/v1"


def envelope(
    *,
    envelope_id: str = "evt_01",
    event_type: str = "imessage.received",
    content: str = "Can you review the deck by Friday? It is urgent.",
    conversation_id: str | None = "conv_9f2",
    sender_number: str | None = STRANGER,
    remote_number: str = STRANGER,
    direction: str = "inbound",
    is_group: bool = False,
    contacts: list[dict] | None = None,
) -> dict:
    message: dict = {
        "id": "msg_01",
        "conversation_id": conversation_id,
        "direction": direction,
        "remote_number": remote_number,
        "sender_number": sender_number,
        "content": content,
        "is_group": is_group,
    }
    if conversation_id is None:
        message.pop("conversation_id")
    data: dict = {"message": message}
    if contacts is not None:
        data["contacts"] = contacts
    return {
        "id": envelope_id,
        "event_type": event_type,
        "timestamp": "2026-11-29T09:00:00Z",
        "data": data,
    }


def claim_count(conn) -> int:
    return int(conn.execute("SELECT COUNT(*) AS n FROM claims").fetchone()["n"])


def only_claim(conn):
    return conn.execute("SELECT * FROM claims ORDER BY id DESC LIMIT 1").fetchone()


def only_claimant(conn):
    return conn.execute("SELECT * FROM claimants ORDER BY id DESC LIMIT 1").fetchone()


def fake_transport(monkeypatch, handler) -> None:
    """Point the door's own client at a mock transport, keeping the real request shape."""
    monkeypatch.setattr(
        inkbox,
        "_client",
        lambda: httpx.Client(transport=httpx.MockTransport(handler), timeout=inkbox.TIMEOUT),
    )


# ---------------------------------------------------------------- parsing


def test_full_envelope_files_one_held_claim(client, conn):
    response = client.post(
        "/api/webhooks/inkbox",
        json=envelope(contacts=[{"id": "c1", "name": "Tunde Bakare", "memories": []}]),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["name"] == "Tunde Bakare"
    assert body["status"] == "held"

    row = only_claim(conn)
    assert row["source"] == "imessage"
    assert row["status"] == "held"
    assert row["category"] == "review"
    assert row["stake"] == "high"
    assert row["public_label"] == "A STRANGER (01)"

    claimant = only_claimant(conn)
    assert claimant["display_name"] == "Tunde Bakare"
    assert claimant["phone"] == STRANGER
    assert claimant["imessage_conversation_id"] == "conv_9f2"
    assert claimant["relationship"] == "stranger"


def test_partial_envelope_still_files_the_ask(client, conn):
    payload = envelope(conversation_id=None, sender_number=None, contacts=None)
    response = client.post("/api/webhooks/inkbox", json=payload)
    assert response.status_code == 200
    assert response.json()["status"] == "held"
    assert claim_count(conn) == 1
    claimant = only_claimant(conn)
    assert claimant["phone"] == STRANGER
    assert claimant["imessage_conversation_id"] == ""


def test_junk_payload_is_a_200_no_op(client, conn):
    for payload in ({}, {"event_type": "imessage.received"}, {"event_type": "imessage.received", "data": []}):
        response = client.post("/api/webhooks/inkbox", json=payload)
        assert response.status_code == 200
        assert response.json()["ok"] is True
    assert claim_count(conn) == 0


def test_empty_text_is_not_a_claim(client, conn):
    response = client.post("/api/webhooks/inkbox", json=envelope(content="   "))
    assert response.status_code == 200
    assert claim_count(conn) == 0


def test_duplicate_delivery_files_one_claim(client, conn):
    payload = envelope(envelope_id="evt_same")
    first = client.post("/api/webhooks/inkbox", json=payload)
    second = client.post("/api/webhooks/inkbox", json=payload)
    assert first.json()["ok"] is True
    assert second.json()["ignored"] == "already handled"
    assert claim_count(conn) == 1
    assert inkbox.seen_events(conn) == 1


def test_events_are_capped(client, conn):
    for index in range(inkbox.RECENT_EVENTS + 5):
        inkbox.remember_event(conn, f"evt_{index:04d}", "imessage.received")
    assert inkbox.seen_events(conn) == inkbox.RECENT_EVENTS
    assert inkbox.remember_event(conn, "evt_9999", "imessage.received") is True


def test_outbound_echo_is_ignored(client, conn):
    response = client.post("/api/webhooks/inkbox", json=envelope(direction="outbound"))
    assert response.status_code == 200
    assert "ignored" in response.json()
    assert claim_count(conn) == 0


def test_our_own_number_is_not_an_ask(client, conn):
    response = client.post("/api/webhooks/inkbox", json=envelope(sender_number=ROUTER, remote_number=STRANGER))
    assert response.status_code == 200
    assert "ignored" in response.json()
    assert claim_count(conn) == 0


def test_unrelated_event_type_is_ignored(client, conn):
    response = client.post("/api/webhooks/inkbox", json=envelope(event_type="imessage.delivered"))
    assert response.status_code == 200
    assert "delivered" in response.json()["ignored"]
    assert claim_count(conn) == 0


def test_group_message_is_attributed_to_the_sender(client, conn):
    response = client.post(
        "/api/webhooks/inkbox",
        json=envelope(
            is_group=True,
            sender_number="+16505550199",
            remote_number="+16505550100",
            content="Can you look over the plan before tomorrow?",
        ),
    )
    assert response.status_code == 200
    claimant = only_claimant(conn)
    assert claimant["phone"] == "+16505550199"
    assert only_claim(conn)["status"] == "held"


def test_known_number_reuses_the_claimant(client, conn):
    client.post("/api/webhooks/inkbox", json=envelope(envelope_id="evt_a", content="Can you review my CV?"))
    client.post(
        "/api/webhooks/inkbox",
        json=envelope(envelope_id="evt_b", content="Also, can you wire the deposit today?", contacts=None),
    )
    assert claim_count(conn) == 2
    assert int(conn.execute("SELECT COUNT(*) AS n FROM claimants").fetchone()["n"]) == 1


def test_non_phone_address_keeps_its_identity(client, conn):
    client.post(
        "/api/webhooks/inkbox",
        json=envelope(sender_number="friend@example.com", remote_number="friend@example.com"),
    )
    claimant = only_claimant(conn)
    assert claimant["handle"] == "imessage:friend@example.com"
    assert claimant["phone"] == ""


# ---------------------------------------------------------------- the first text back


def test_first_contact_draft_is_only_a_receipt(client, conn):
    client.post("/api/webhooks/inkbox", json=envelope(content="Pay me the 500 dollars you owe me."))
    draft = only_claim(conn)["draft_reply"]
    assert "ledger" in draft
    assert inkbox.public_url() in draft
    assert STRANGER not in draft
    assert "Hi" not in draft
    assert len(draft.split()) <= 40


def test_a_named_stranger_is_greeted_by_name(client, conn):
    client.post("/api/webhooks/inkbox", json=envelope(contacts=[{"id": "c1", "name": "Tunde Bakare"}]))
    draft = only_claim(conn)["draft_reply"]
    assert draft.startswith("Hi Tunde. ")
    assert "ledger" in draft


def test_later_texts_get_a_normal_draft(client, conn):
    client.post("/api/webhooks/inkbox", json=envelope(envelope_id="evt_1", content="Can you review my CV?"))
    client.post("/api/webhooks/inkbox", json=envelope(envelope_id="evt_2", content="Can you review my CV again?"))
    latest = only_claim(conn)
    assert "ledger" not in latest["draft_reply"]


def test_imessage_claim_is_held_even_when_preapproved(client, conn):
    db.set_setting(conn, "preapproved_categories", "work,review")
    client.post("/api/webhooks/inkbox", json=envelope(content="The build is failing, can you fix the bug today?"))
    assert only_claim(conn)["status"] == "held"


# ---------------------------------------------------------------- sending


def test_grant_texts_back_through_inkbox(client, conn, monkeypatch):
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"id": "msg_out_1"})

    fake_transport(monkeypatch, handler)
    client.post("/api/webhooks/inkbox", json=envelope(contacts=[{"id": "c1", "name": "Tunde Bakare"}]))
    claim_id = int(only_claim(conn)["id"])

    response = client.post(
        f"/desk/decide/{claim_id}",
        data={"action": "grant", "reply": "**Yes** — send it over and I will read it tonight."},
        follow_redirects=False,
    )
    assert response.status_code == 303

    assert len(sent) == 1
    request = sent[0]
    assert request.method == "POST"
    assert str(request.url).startswith("https://inkbox.ai/api/v1/imessage/messages")
    assert request.url.params["agent_identity_id"] == inkbox.DEFAULT_AGENT_ID
    assert "x-api-key" not in request.headers
    body = json.loads(request.content)
    assert body["conversation_id"] == "conv_9f2"
    assert body["text"] == "Yes — send it over and I will read it tonight."

    row = only_claim(conn)
    assert row["status"] == "sent"
    assert row["reply_status"] == "sent"
    assert row["reply_error"] == ""
    assert row["delivery"] == "sent: texted back"


def test_direct_key_is_the_only_case_that_sends_one(client, conn, monkeypatch):
    sent: list[httpx.Request] = []
    fake_transport(monkeypatch, lambda request: sent.append(request) or httpx.Response(200, json={}))
    monkeypatch.setenv("INKBOX_API_KEY", "test-key-not-a-secret")
    client.post("/api/webhooks/inkbox", json=envelope())
    client.post(f"/desk/decide/{only_claim(conn)['id']}", data={"action": "refuse"})
    assert sent[0].headers["x-api-key"] == "test-key-not-a-secret"


def test_gateway_base_sends_no_key(client, conn, monkeypatch):
    sent: list[httpx.Request] = []
    fake_transport(monkeypatch, lambda request: sent.append(request) or httpx.Response(200, json={}))
    monkeypatch.setenv("INKBOX_BASE_URL", GATEWAY)
    monkeypatch.setenv("INKBOX_API_KEY", "test-key-not-a-secret")
    client.post("/api/webhooks/inkbox", json=envelope())
    client.post(f"/desk/decide/{only_claim(conn)['id']}", data={"action": "send"})
    assert inkbox.gateway_mode() is True
    assert sent[0].headers.get("x-api-key") is None
    assert str(sent[0].url).startswith(GATEWAY + "/imessage/messages")


def test_a_failed_send_is_recorded_and_the_desk_still_answers(client, conn, monkeypatch):
    fake_transport(monkeypatch, lambda request: httpx.Response(502, json={"detail": {"error": "provider down"}}))
    client.post("/api/webhooks/inkbox", json=envelope())
    claim_id = int(only_claim(conn)["id"])

    response = client.post(f"/desk/decide/{claim_id}", data={"action": "send"}, follow_redirects=False)
    assert response.status_code == 303

    row = only_claim(conn)
    assert row["status"] == "sent"
    assert row["reply_status"] == "failed"
    assert row["reply_error"] == "inkbox 502: provider down"
    assert row["delivery"] == "failed: inkbox 502: provider down"

    desk = client.get("/desk")
    assert desk.status_code == 200
    assert "reply failed" in desk.text


def test_a_dead_transport_is_a_failed_reply_not_a_500(client, conn, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("no route", request=request)

    fake_transport(monkeypatch, handler)
    client.post("/api/webhooks/inkbox", json=envelope())
    response = client.post(f"/desk/decide/{only_claim(conn)['id']}", data={"action": "send"})
    assert response.status_code == 200
    row = only_claim(conn)
    assert row["reply_status"] == "failed"
    assert row["reply_error"] == "transport error: ConnectTimeout"


def test_no_conversation_on_file_holds_the_draft(client, conn, monkeypatch):
    called: list[httpx.Request] = []
    fake_transport(monkeypatch, lambda request: called.append(request) or httpx.Response(200, json={}))
    client.post("/api/webhooks/inkbox", json=envelope(conversation_id=None))
    client.post(f"/desk/decide/{only_claim(conn)['id']}", data={"action": "grant"})
    assert called == []
    row = only_claim(conn)
    assert row["reply_status"] == ""
    assert row["delivery"] == "held: drafted only, no iMessage thread on file"


# ---------------------------------------------------------------- the surfaces


def test_healthz_reports_the_imessage_door(client, monkeypatch):
    body = client.get("/healthz").json()
    assert body["imessage"]["door"] == "inkbox"
    assert body["imessage"]["gateway"] is False
    assert body["imessage"]["mode"].startswith("unwired")

    monkeypatch.setenv("INKBOX_BASE_URL", GATEWAY)
    body = client.get("/healthz").json()
    assert body["imessage"]["gateway"] is True
    assert body["imessage"]["mode"] == "gateway (connector, no key)"
    assert body["imessage"]["identity"] == inkbox.DEFAULT_AGENT_ID


def test_desk_shows_the_text_and_the_number(client, conn):
    client.post("/api/webhooks/inkbox", json=envelope(contacts=[{"id": "c1", "name": "Tunde Bakare"}]))
    desk = client.get("/desk")
    assert desk.status_code == 200
    assert "via iMessage" in desk.text
    assert STRANGER in desk.text
    assert "texted" not in desk.text


def test_public_ledger_keeps_the_number_out_of_it(client, conn):
    client.post("/api/webhooks/inkbox", json=envelope(contacts=[{"id": "c1", "name": "Tunde Bakare"}]))
    claim_id = int(only_claim(conn)["id"])
    actions.decide(conn, claim_id, "grant", reply="Not this week.")

    payload = client.get("/ledger.json").json()
    assert payload["entries"], "a decision should reach the public ledger"
    assert set(payload["entries"][0]) == {
        "id",
        "public_label",
        "verdict",
        "score",
        "reason",
        "created_at",
    }
    blob = json.dumps(payload)
    assert STRANGER not in blob
    assert "5501" not in blob
    assert "Tunde" not in blob
    assert "deck" not in blob


def test_transport_helpers_are_defensive():
    assert inkbox.normalise_number("+1 (650) 484-9720") == ROUTER
    assert inkbox.normalise_number("tunde@example.com") == ""
    assert inkbox.plain("**Yes** — that works ✅") == "Yes — that works"
    ok, error = inkbox.send_reply("", "hello")
    assert ok is False and error == "no iMessage conversation on file"
    ok, error = inkbox.send_reply("conv_1", "```")
    assert ok is False and error == "empty reply"


@pytest.mark.parametrize(
    "event_type,expected",
    [
        ("imessage.received", 1),
        ("imessage.sent", 0),
        ("message.received", 0),
    ],
)
def test_only_received_texts_become_claims(client, conn, event_type, expected):
    client.post("/api/webhooks/inkbox", json=envelope(event_type=event_type))
    assert claim_count(conn) == expected


def test_a_v2_database_upgrades_without_losing_claimants():
    path = db.db_path()
    for leftover in (path, path.with_suffix(".db-wal"), path.with_suffix(".db-shm")):
        leftover.unlink(missing_ok=True)

    raw = sqlite3.connect(path)
    raw.executescript(db.SCHEMA_V1)
    raw.executescript(db.SCHEMA_V2)
    raw.execute("PRAGMA user_version=2")
    raw.execute("INSERT INTO claimants(handle, display_name, first_seen) VALUES('x', 'Tunde', '2026-11-01')")
    raw.commit()
    raw.close()

    db.init_db()
    connection = db.connect()
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
        row = connection.execute(
            "SELECT display_name, phone, imessage_conversation_id FROM claimants"
        ).fetchone()
        assert dict(row) == {"display_name": "Tunde", "phone": "", "imessage_conversation_id": ""}
        connection.execute("SELECT reply_status, reply_error FROM claims").fetchall()
        connection.execute("SELECT mail_message_id, thread_ref, forwarded_by FROM claims").fetchall()
        connection.execute("SELECT claim_id, direction FROM claim_messages").fetchall()
    finally:
        connection.close()
