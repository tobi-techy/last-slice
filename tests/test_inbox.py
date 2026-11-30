"""The read-only inbox: what it reads, what it files, and what it refuses to say.

Every test here runs on the three recorded Composio responses under
``tests/fixtures/inbox``. Nothing in this file touches the wire, and nothing in it
needs a connected account: the point of the module is that it behaves the same way
when the gateway is missing, broken, or answering with mail.
"""

from __future__ import annotations

import asyncio
import json
import pathlib

import pytest

from app import actions, db, inbox

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "inbox"

# Not one of these may appear on a page an unauthenticated caller can load.
MAIL_WORDS = (
    "Tunde Bakare",
    "Call before Friday about the deck",
    "could you spare 40 minutes",
    "Halima Yusuf",
    "Hello from Yaba",
    "hope Lagos is treating you",
    "Bisi Adeleke",
    "Count me out of the panel",
    "speaking at the summit",
    "Kola Martins",
    "Pricing page copy",
    "Run failed: tests",
    "Security alert",
    "A new sign-in on Linux",
)


class Seam:
    """Stands in for inbox._http and remembers exactly what was asked.

    Replies are (status, body), the same shape the real seam returns, so a test
    can stand in for a refusal with a code in it and not only for silence.
    """

    def __init__(self, *replies):
        self.calls: list[dict] = []
        self.replies = list(replies)

    def __call__(self, method, url, payload=None, headers=None, *, timeout=None):
        self.calls.append(
            {"method": method, "url": url, "payload": payload, "headers": headers or {}, "timeout": timeout}
        )
        return self.replies.pop(0) if self.replies else (0, None)


def ok(body) -> tuple[int, dict]:
    return 200, body


@pytest.fixture()
def seam(monkeypatch):
    stub = Seam()
    monkeypatch.setattr(inbox, "_http", stub)
    return stub


def wire(monkeypatch, base: str = "https://gateway.test/composio/conn_1/api/v3", user: str = "") -> None:
    monkeypatch.setenv("COMPOSIO_BASE_URL", base)
    monkeypatch.setenv("COMPOSIO_CONNECTED_ACCOUNT_ID", "ca_gmail_1")
    if user:
        monkeypatch.setenv("COMPOSIO_USER_ID", user)
    inbox.reset()


def recorded(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def messages_in(name: str) -> list[dict]:
    """The fixture's messages as the reader would keep them."""
    listed = inbox._listed(inbox._payload(recorded(name)))
    return [kept for kept in (inbox.normalise(raw) for raw in listed) if kept is not None]


# ---------------------------------------------------------------- silence


def test_the_reader_is_silent_when_nothing_is_wired(seam, conn):
    assert inbox.wired() is False

    read, error = inbox.fetch()

    assert (read, error) == ([], "not wired")
    assert seam.calls == []
    assert inbox.start_poller() is None
    assert inbox.poll_once(conn)["error"] == "not wired"


def test_the_poll_loop_is_off_when_the_interval_is_zero(monkeypatch):
    wire(monkeypatch)
    monkeypatch.setenv("INBOX_POLL_SECONDS", "0")

    assert inbox.poll_seconds() == 0
    assert inbox.start_poller() is None


# ---------------------------------------------------------------- the wire


def test_the_reader_calls_the_tool_the_gateway_reports(monkeypatch, seam):
    wire(monkeypatch)
    seam.replies = [ok({"items": [{"slug": "GMAIL_FETCH_EMAILS"}]}), ok(recorded("gmail_asks"))]

    messages, error = inbox.fetch()

    assert error == ""
    assert [message["message_id"] for message in messages] == ["18f2c1a4d9b7e001", "18f2c1a4d9b7e002"]
    discovery, execution = seam.calls
    assert discovery["method"] == "GET"
    assert discovery["url"] == "https://gateway.test/composio/conn_1/api/v3/tools?tool_slugs=GMAIL_FETCH_EMAILS"
    assert execution["method"] == "POST"
    assert execution["url"].endswith("/tools/execute/GMAIL_FETCH_EMAILS")
    assert execution["payload"] == {
        "connected_account_id": "ca_gmail_1",
        "arguments": {"max_results": inbox.MAX_PER_POLL, "query": inbox.DEFAULT_QUERY, "verbose": True},
    }


def test_the_execute_call_carries_the_user_id_the_mailbox_belongs_to(monkeypatch, seam):
    wire(monkeypatch, user="pg-test-8f21")
    seam.replies = [ok(None), ok(recorded("gmail_live"))]

    messages, error = inbox.fetch()

    assert error == ""
    assert len(messages) == 3
    assert seam.calls[1]["payload"] == {
        "connected_account_id": "ca_gmail_1",
        "user_id": "pg-test-8f21",
        "arguments": {"max_results": inbox.MAX_PER_POLL, "query": inbox.DEFAULT_QUERY, "verbose": True},
    }


def test_a_missing_user_id_is_reported_rather_than_switched_off(monkeypatch):
    wire(monkeypatch)

    assert inbox.wired() is True
    assert inbox.user_id() == ""
    assert "user_id" not in inbox._body(inbox.MAX_PER_POLL, None)


def test_a_refused_call_keeps_the_provider_code_and_names_the_missing_variable(monkeypatch, seam, conn):
    wire(monkeypatch)
    refusal = {
        "code": 1811,
        "slug": "ActionExecute_ConnectedAccountEntityIdRequired",
        "message": "User ID is required with connected account. Please provide a user ID to identify the connected account.",
    }
    seam.replies = [ok(None), (400, refusal)]

    result = inbox.poll_once(conn)

    assert result["read"] == 0
    assert "400" in result["error"]
    assert "1811" in result["error"]
    assert "COMPOSIO_USER_ID" in result["error"]
    assert "User ID is required" in result["error"]
    assert inbox.panel(conn)["last_error"] == result["error"]
    assert inbox.status(conn)["last_error"] == result["error"]


def test_a_refusal_without_a_code_still_reports_the_status_and_the_words(monkeypatch, seam, conn):
    wire(monkeypatch)
    seam.replies = [ok(None), (429, {"message": "rate limit exceeded"})]

    assert inbox.poll_once(conn)["error"] == "the gateway refused (429): rate limit exceeded"


def test_a_failed_discovery_falls_back_to_the_known_slug(monkeypatch, seam):
    wire(monkeypatch)
    seam.replies = [ok(None), ok(recorded("gmail_quiet"))]

    messages, error = inbox.fetch()

    assert (messages, error) == ([], "")
    assert seam.calls[1]["url"].endswith("/tools/execute/GMAIL_FETCH_EMAILS")


@pytest.mark.parametrize(
    "wrapped",
    [
        pytest.param({"data": {"messages": ["<message>"]}}, id="data"),
        pytest.param({"response_data": {"data": {"messages": ["<message>"]}}}, id="response-data"),
        pytest.param({"result": {"messages": ["<message>"]}}, id="result"),
        pytest.param({"response": {"data": {"messages": ["<message>"]}}}, id="response"),
    ],
)
def test_every_envelope_shape_unwraps_to_the_same_messages(wrapped):
    message = recorded("gmail_asks")["data"]["messages"][0]
    answer = json.loads(json.dumps(wrapped).replace('"<message>"', json.dumps(message)))

    assert inbox._listed(inbox._payload(answer)) == [message]


def test_a_gateway_failure_is_one_short_line(monkeypatch, seam, conn):
    wire(monkeypatch)
    seam.replies = [
        ok(None),
        ok({"successful": False, "error": {"message": "connected account expired"}, "data": None}),
    ]

    result = inbox.poll_once(conn)

    assert result["read"] == 0
    assert result["error"] == "connected account expired"
    assert inbox.panel(conn)["last_error"] == "connected account expired"
    assert inbox.status(conn)["last_error"] == "connected account expired"


def test_a_gateway_answer_that_is_not_json_is_a_line_too(monkeypatch, seam, conn):
    wire(monkeypatch)
    seam.replies = [ok(None), (200, None)]

    assert inbox.poll_once(conn)["error"] == "the gateway answered with a body this reader cannot read"


def test_a_refusal_whose_body_is_not_json_still_names_its_status(monkeypatch, seam, conn):
    wire(monkeypatch)
    seam.replies = [ok(None), (503, None)]

    result = inbox.poll_once(conn)

    assert result["error"] == "the gateway refused (503): it sent no error this reader could read"
    assert inbox.panel(conn)["last_error"] == result["error"]


def test_a_successful_answer_this_reader_cannot_unwrap_is_not_an_empty_inbox(monkeypatch, seam, conn):
    wire(monkeypatch)
    seam.replies = [ok(None), ok({"successful": True, "data": {"harness": []}})]

    result = inbox.poll_once(conn)

    assert result["read"] == 0
    assert result["error"] == "the gateway answered with a shape this reader does not know"


def test_an_inbox_that_is_genuinely_empty_is_not_an_error(monkeypatch, seam, conn):
    wire(monkeypatch)
    seam.replies = [ok(None), ok({"successful": True, "data": {"messages": []}})]

    assert inbox.poll_once(conn) == {"read": 0, "filed": 0, "ignored": 0, "skipped": 0, "error": ""}


def test_status_reads_the_tool_without_discovering_it(monkeypatch, seam, conn):
    wire(monkeypatch)

    assert inbox.status(conn)["tool"] == inbox.DEFAULT_TOOL
    assert seam.calls == []


def test_a_long_message_is_cut_before_it_reaches_the_scorer(conn):
    long_body = "Monday standup notes. " * 3000
    assert len(long_body) > inbox.MAX_BODY

    messages = [
        {
            "messageId": "19a7c4f10be2d999",
            "threadId": "19a7c4f10be2d999",
            "sender": "Kola Martins <kola@recruitco.io>",
            "subject": "A role",
            "messageText": long_body,
            "messageTimestamp": "2026-11-29T09:00:00Z",
            "labelIds": ["INBOX"],
        }
    ]

    record = inbox.normalise(messages[0])

    assert len(record["body"]) == inbox.MAX_BODY
    assert record["body"].startswith("Monday standup notes.")


# ---------------------------------------------------------------- one pass


def test_an_ask_is_filed_and_a_greeting_is_not(conn):
    result = inbox.poll_once(conn, messages=messages_in("gmail_asks"))

    assert result == {"read": 2, "filed": 1, "ignored": 1, "skipped": 0, "error": ""}
    filed = conn.execute("SELECT * FROM claims WHERE source = 'inbox' AND status = 'held'").fetchone()
    assert filed is not None
    assert filed["external_ref"] == "gmail:18f2c1a4d9b7e001"
    assert filed["subject"] == "Call before Friday about the deck"
    assert filed["score"] > 0
    assert filed["draft_reply"]
    greeted = conn.execute("SELECT * FROM claims WHERE source = 'inbox' AND status != 'held'").fetchone()
    assert greeted is not None
    assert greeted["delivery"] == "held: no channel takes a quick reply"
    assert inbox.panel(conn)["read"] == 2
    assert inbox.panel(conn)["filed"] == 1


def test_a_second_pass_over_the_same_mail_files_nothing(conn):
    first = inbox.poll_once(conn, messages=messages_in("gmail_asks"))
    before = conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0]

    second = inbox.poll_once(conn, messages=messages_in("gmail_asks"))

    assert first["read"] == 2
    assert second == {"read": 0, "filed": 0, "ignored": 0, "skipped": 2, "error": ""}
    assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == before


def test_our_own_mail_and_anything_sent_is_never_filed(conn):
    listed = inbox._listed(inbox._payload(recorded("gmail_messy")))
    kept = messages_in("gmail_messy")

    assert len(listed) == 3
    assert [message["message_id"] for message in kept] == ["18f3a77b21c4d110"]
    assert inbox.poll_once(conn, messages=kept)["filed"] == 1
    claims = conn.execute("SELECT * FROM claims WHERE source = 'inbox'").fetchall()
    assert len(claims) == 1
    assert claims[0]["external_ref"] == "gmail:18f3a77b21c4d110"
    # The quoted chain underneath the reply is not the reply.
    assert claims[0]["raw_text"] == "Count me out of the panel on Thursday, please."


def test_mail_without_a_body_or_an_id_is_dropped():
    assert inbox.normalise({"messageId": "x", "subject": "", "preview": {}}) is None
    assert inbox.normalise({"subject": "no id", "preview": {"body": "hello"}}) is None
    assert inbox.normalise({"messageId": "x", "labelIds": ["DRAFT"], "preview": {"body": "hi"}}) is None


def test_the_live_shape_files_the_human_and_only_records_the_machines(conn):
    messages = messages_in("gmail_live")
    assert [m["automated"] for m in messages] == [True, True, False]

    result = inbox.poll_once(conn, messages=messages)

    assert result == {"read": 3, "filed": 1, "ignored": 2, "skipped": 0, "error": ""}
    filed = conn.execute("SELECT * FROM claims WHERE source = 'inbox'").fetchall()
    assert [row["subject"] for row in filed] == ["Pricing page copy"]
    assert filed[0]["external_ref"] == "gmail:19a7b8de5510a733"
    machines = conn.execute(
        "SELECT * FROM inbox_messages WHERE message_id IN ('19a7c4f10be2d881', '19a7c1b0a44c9f02')"
    ).fetchall()
    assert [row["filed"] for row in machines] == [0, 0]
    assert [row["claim_id"] for row in machines] == [None, None]
    assert inbox.poll_once(conn, messages=messages)["read"] == 0


# ---------------------------------------------------------------- what leaves the process


def test_no_word_of_the_mail_reaches_a_public_page(conn, client):
    inbox.poll_once(conn, messages=messages_in("gmail_asks"))
    inbox.poll_once(conn, messages=messages_in("gmail_messy"))
    inbox.poll_once(conn, messages=messages_in("gmail_live"))

    for path in ("/", "/ledger.json", "/desk", "/desk?token=guess"):
        body = client.get(path).text
        for word in MAIL_WORDS:
            assert word not in body, f"{word!r} showed up on {path}"
    ledger = client.get("/ledger.json").json()
    assert ledger["entries"] == []
    assert ledger["stats"]["held"] == 3


def test_the_operator_token_is_what_reveals_the_mail(conn, client, monkeypatch):
    inbox.poll_once(conn, messages=messages_in("gmail_asks"))
    monkeypatch.setenv("LAST_SLICE_TOKEN", "ops-secret")

    hidden = client.get("/desk").text
    assert "Tunde Bakare" not in hidden
    assert "Call before Friday about the deck" not in hidden
    assert "Read-only mail" in hidden

    shown = client.get("/desk", headers={"X-Last-Slice-Token": "ops-secret"}).text
    assert "Tunde Bakare" in shown
    assert "Call before Friday about the deck" in shown
    assert client.get("/desk?token=ops-secret").status_code == 200
    assert "Tunde Bakare" in client.get("/desk?token=ops-secret").text


def test_the_panel_counts_without_quoting_anything(conn):
    inbox.poll_once(conn, messages=messages_in("gmail_asks"))

    panel = inbox.panel(conn)

    assert panel["read"] == 2
    assert panel["filed"] == 1
    assert panel["last_poll"]
    assert len(panel["rows"]) == 2
    top = max(panel["rows"], key=lambda row: row["score"])
    assert set(top) == {"n", "score", "filed", "hours", "when"}
    assert top["score"] > 0
    assert top["filed"] is True
    assert top["hours"] > 0
    assert top["when"]
    assert "Tunde" not in json.dumps(panel) and "Lagos" not in json.dumps(panel)


def test_a_redacted_card_keeps_what_a_decision_needs(conn):
    inbox.poll_once(conn, messages=messages_in("gmail_asks"))
    held = actions.pending(conn)[0]

    cut = inbox.redact(held)

    assert cut["redacted"] is True
    assert cut["name"] == "Inbox"
    for field in ("email", "subject", "ask_summary", "raw_text", "draft_reply", "reason", "conversation"):
        assert "Tunde" not in str(cut[field]) and "Friday" not in str(cut[field])
    for field in ("thread", "neighbours"):
        assert cut[field] == []
    assert cut["agent"] is None
    for field in ("id", "score", "category", "stake", "hours", "verdict", "public_label"):
        assert cut[field] == held[field]


def test_healthz_reports_the_reader_without_reading_anything(conn, client):
    inbox.poll_once(conn, messages=messages_in("gmail_quiet"))

    reader = client.get("/healthz").json()["inbox"]

    assert reader["reader"] == "composio"
    assert reader["wired"] is False
    assert reader["tool"] == ""
    assert reader["poll_seconds"] == inbox.DEFAULT_POLL_SECONDS
    assert reader["messages_read"] == 0


# ---------------------------------------------------------------- it cannot answer


def test_deciding_a_read_message_never_sends_it(conn, monkeypatch):
    monkeypatch.setattr(
        "app.inkbox.send_mail",
        lambda *args, **kwargs: pytest.fail("the reader must never send mail"),
    )
    inbox.poll_once(conn, messages=messages_in("gmail_asks"))
    held = conn.execute("SELECT id FROM claims WHERE source = 'inbox' AND status = 'held'").fetchone()

    result = actions.decide(conn, held["id"], "send")

    assert result is not None
    assert result["delivery"] == "held: drafted only, channel not connected"
    assert result["claim"]["status"] == actions.SENT


def test_deciding_a_read_message_publishes_a_pseudonym_only(conn, client):
    inbox.poll_once(conn, messages=messages_in("gmail_asks"))
    held = conn.execute("SELECT id FROM claims WHERE source = 'inbox' AND status = 'held'").fetchone()

    actions.decide(conn, held["id"], "send")

    entries = client.get("/ledger.json").json()["entries"]
    assert len(entries) == 1
    assert entries[0]["reason"]
    body = json.dumps(entries)
    for word in MAIL_WORDS:
        assert word not in body


def test_a_read_message_never_writes_a_memory_line(conn):
    inbox.poll_once(conn, messages=messages_in("gmail_asks"))

    for row in conn.execute("SELECT id FROM claimants").fetchall():
        read = conn.execute(
            "SELECT read FROM claimant_agents WHERE claimant_id = ?", (row["id"],)
        ).fetchone()
        assert read is None or not read["read"]


def test_the_reader_never_writes_to_the_mailbox(seam, monkeypatch, conn):
    wire(monkeypatch)
    seam.replies = [ok({"items": [{"slug": "GMAIL_FETCH_EMAILS"}]}), ok(recorded("gmail_asks"))]

    inbox.poll_once(conn)

    assert [call["method"] for call in seam.calls] == ["GET", "POST"]
    assert all("execute" in call["url"] for call in seam.calls[1:])
    slugs = {call["url"].rsplit("/", 1)[-1] for call in seam.calls[1:]}
    assert slugs == {"GMAIL_FETCH_EMAILS"}


def test_the_loop_reads_the_inbox_when_it_starts(monkeypatch, seam):
    wire(monkeypatch)
    monkeypatch.setenv("INBOX_POLL_SECONDS", "0.01")
    seam.replies = [ok(None), ok(recorded("gmail_asks"))]

    async def run():
        task = inbox.start_poller()
        assert task is not None
        await asyncio.sleep(0.5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())

    conn = db.connect()
    try:
        panel = inbox.panel(conn)
        assert panel["read"] == 2
        assert panel["filed"] == 1
    finally:
        conn.close()


def test_a_poll_records_when_it_looked(conn):
    inbox.poll_once(conn, messages=messages_in("gmail_quiet"))

    assert db.get_setting(conn, "inbox_last_poll")
    assert db.get_setting(conn, "inbox_last_filed") == "0"
    assert db.get_setting(conn, "inbox_last_error") == ""
