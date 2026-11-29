"""One record, whatever the door. Email, Slack, and GitHub live here; iMessage lives in test_inkbox.py."""

from __future__ import annotations

from app import intake


def test_email_webhook_normalises_an_agentmail_event():
    payload = {
        "event_type": "message.received",
        "message": {
            "message_id": "msg_123",
            "from": "Tunde Bakare <tunde@bakare.dev>",
            "subject": "Can you look at the deploy script before Friday?",
            "text": "Hey Tobi,\n\nThe deploy script keeps failing on the second run and it is urgent. "
            "Can you look at it before Friday?",
            "inbox_id": "inbox_1",
            "thread_id": "thread_9",
        },
    }
    claim = intake.from_email(payload)
    assert claim is not None
    assert claim.source == "email"
    assert claim.name == "Tunde Bakare"
    assert claim.email == "tunde@bakare.dev"
    assert claim.category == "work"
    assert claim.stake == "high"
    assert claim.subject.startswith("Can you look")
    assert claim.external_ref == "agentmail:msg_123"
    assert claim.ask_summary and len(claim.ask_summary) <= 200


def test_email_webhook_ignores_other_events_and_empty_messages():
    assert intake.from_email({"event_type": "message.delivered", "message": {}}) is None
    assert intake.from_email({"event_type": "message.received", "message": {}}) is None


def test_a_plain_from_subject_text_post_is_accepted():
    claim = intake.from_email(
        {
            "from": "Bisi Adeleke <bisi@example.com>",
            "name": "Bisi Adeleke",
            "subject": "Ride to the airport",
            "text": "Can you drive me to the airport on Saturday morning? It is a two hour round trip.",
        }
    )
    assert claim is not None
    assert claim.name == "Bisi Adeleke"
    assert claim.email == "bisi@example.com"
    assert claim.subject == "Ride to the airport"
    assert claim.source == "email"


def test_a_plain_post_with_only_a_name_and_body_still_counts():
    claim = intake.from_email({"from": "kola@example.com", "name": "Kola", "text": "Fifteen minutes on a call?"})
    assert claim is not None
    assert claim.name == "Kola"
    assert claim.email == "kola@example.com"


def test_email_address_without_a_display_name_is_prettified():
    claim = intake.from_email(
        {"message": {"from": "ngozi.omotade@example.com", "subject": "Sunday", "text": "Dinner at six?"}}
    )
    assert claim is not None
    assert claim.name == "Ngozi Omotade"
    assert claim.email == "ngozi.omotade@example.com"


def test_slack_event_callback_normalises():
    payload = {
        "type": "event_callback",
        "team_id": "T123",
        "event": {
            "type": "message",
            "user": "U456",
            "channel": "C789",
            "ts": "1764500000.000100",
            "text": "quick question about the pricing page, can we do a call now? It is urgent.",
            "user_profile": {"real_name": "Dara Adeyemi"},
        },
    }
    claim = intake.from_slack(payload)
    assert claim is not None
    assert claim.source == "slack"
    assert claim.name == "Dara Adeyemi"
    assert claim.handle == "slack:U456"
    assert claim.external_ref == "slack:C789:1764500000.000100"
    assert claim.category == "time"
    assert claim.stake == "high"


def test_slack_ignores_bots_edits_and_non_events():
    assert intake.from_slack({"type": "event_callback", "event": {"type": "message", "bot_id": "B1", "text": "hi"}}) is None
    assert intake.from_slack({"type": "event_callback", "event": {"type": "message", "subtype": "message_changed", "text": "hi"}}) is None
    assert intake.from_slack({"type": "event_callback", "event": {"type": "reaction_added"}}) is None
    assert intake.is_url_verification({"type": "url_verification", "challenge": "abc"}) is True
    assert intake.is_url_verification({"type": "event_callback"}) is False


def test_github_issue_normalises_and_reads_labels():
    payload = {
        "action": "opened",
        "issue": {
            "number": 42,
            "title": "Webhook 500s on replay",
            "body": "The endpoint dies when the same event arrives twice. This is a blocker for launch.",
            "labels": [{"name": "bug"}],
        },
        "repository": {"full_name": "tobi-techy/last-slice"},
        "sender": {"login": "tunde-bakare"},
    }
    claim = intake.from_github(payload)
    assert claim is not None
    assert claim.source == "github"
    assert claim.category == "work"
    assert claim.stake == "high"
    assert claim.external_ref == "github:tobi-techy/last-slice#42"
    assert claim.name == "tunde-bakare"
    assert claim.handle == "github:tunde-bakare"
    assert claim.number == 42


def test_github_ignores_pull_requests_and_other_actions():
    base = {
        "action": "opened",
        "issue": {"number": 1, "title": "x", "body": "y"},
        "repository": {"full_name": "tobi-techy/last-slice"},
    }
    assert intake.from_github({**base, "issue": {**base["issue"], "pull_request": {"url": "u"}}}) is None
    assert intake.from_github({**base, "action": "closed"}) is None


def test_manual_claim_keeps_what_a_human_typed():
    claim = intake.from_manual(
        {
            "name": "Chidi Obi",
            "text": "Could you review the API design doc? No rush.",
            "relationship": "colleague",
            "category": "review",
        }
    )
    assert claim.source == "manual"
    assert claim.name == "Chidi Obi"
    assert claim.relationship == "colleague"
    assert claim.category == "review"
    assert claim.stake == "low"
    assert claim.ask_summary.startswith("Could you review")


def test_summarise_drops_the_greeting_and_keeps_one_sentence():
    summary = intake.summarise("Hi Tobi,\n\nCan you introduce me to the Pinecone team this week? Thanks!")
    assert summary == "Can you introduce me to the Pinecone team this week?"
    assert intake.summarise("", "") == "No message body."


def test_category_and_stake_inference():
    assert intake.infer_category("Please introduce me to your investor") == "intro"
    assert intake.infer_category("I am short this month, can you cover my rent") == "money"
    assert intake.infer_category("Could you read my deck and give feedback") == "review"
    assert intake.infer_category("brb") == "favor"
    assert intake.infer_stake("urgent, today please") == "high"
    assert intake.infer_stake("whenever, no rush") == "low"
    assert intake.infer_stake("Thursday works") == "medium"


def test_parse_address_handles_the_shapes_that_arrive():
    assert intake.parse_address("Tunde Bakare <tunde@x.com>") == ("Tunde Bakare", "tunde@x.com")
    assert intake.parse_address("tunde@x.com") == ("Tunde", "tunde@x.com")
    assert intake.parse_address("") == ("", "")
    assert intake.parse_address('"Dara Adeyemi" <dara@x.com>') == ("Dara Adeyemi", "dara@x.com")
