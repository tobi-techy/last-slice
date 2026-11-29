"""The optional brain, tested from both sides.

One seam stands in for the gateway, so every assertion is about the request Last
Slice would have sent and what it does with the answer. The second half proves
the same thing that matters under pressure: with no key, the score, the row, and
the reply are exactly what the deterministic path produces on its own.
"""

from __future__ import annotations

import json

import pytest

from app import actions, db, llm, scoring, voice
from app.intake import Claim


class Seam:
    """Stands in for llm._http: replays scripted replies and records the asks."""

    def __init__(self, *replies: object) -> None:
        self.calls: list[dict] = []
        self.queue = list(replies)

    def __call__(self, method, url, payload=None, headers=None, *, timeout=None):
        self.calls.append(
            {"method": method, "url": url, "payload": payload, "headers": headers or {}, "timeout": timeout}
        )
        return self.queue.pop(0) if self.queue else None


def answer(text: str) -> dict:
    return {"choices": [{"message": {"content": text}}]}


@pytest.fixture()
def seam(monkeypatch):
    stub = Seam()
    monkeypatch.setattr(llm, "_http", stub)
    return stub


def wire(monkeypatch, key: str = "sk-llm-test") -> None:
    monkeypatch.setenv("LLMAPI_API_KEY", key)


def test_without_a_key_nothing_leaves_the_process(seam):
    assert llm.wired() is False
    assert llm.complete("system", "prompt") is None
    assert llm.assess("Can you review my deck?") is None
    assert seam.calls == []


def test_a_wired_key_sends_an_openai_shaped_request(monkeypatch, seam):
    wire(monkeypatch)
    monkeypatch.setenv("LLMAPI_BASE_URL", "https://api.llmapi.ai/v1/")
    seam.queue.append(answer("Short and warm."))

    assert llm.complete("You are the desk.", "Draft a refusal.") == "Short and warm."

    sent = seam.calls[0]
    assert sent["method"] == "POST"
    assert sent["url"] == "https://api.llmapi.ai/v1/chat/completions"
    assert sent["headers"]["Authorization"] == "Bearer sk-llm-test"
    assert sent["timeout"] == llm.TIMEOUT
    assert sent["payload"]["model"] == llm.DEFAULT_MODEL
    assert sent["payload"]["temperature"] == 0.7
    assert sent["payload"]["messages"][0] == {"role": "system", "content": "You are the desk."}
    assert sent["payload"]["messages"][1]["content"] == "Draft a refusal."


def test_the_key_can_come_from_the_alt_name(monkeypatch, seam):
    monkeypatch.setenv("LLM_API_KEY", "sk-alt")
    seam.queue.append(answer("ok"))
    assert llm.complete("s", "p") == "ok"
    assert seam.calls[0]["headers"]["Authorization"] == "Bearer sk-alt"


def test_the_cheap_tier_asks_for_the_cheap_model(monkeypatch, seam):
    wire(monkeypatch)
    monkeypatch.setenv("LAST_SLICE_CHEAP_MODEL", "deepseek/deepseek-v4.1-flash-1017")
    seam.queue.append(answer(json.dumps({"category": "intro", "stake": "high", "upside": 0.8})))

    reading = llm.assess("My friend is raising and would love an intro.", subject="Intro?")

    assert reading == {"category": "intro", "stake": "high", "upside": 0.8}
    assert seam.calls[0]["payload"]["model"] == "deepseek/deepseek-v4.1-flash-1017"
    assert seam.calls[0]["payload"]["temperature"] == 0.2


def test_one_retry_then_silence(monkeypatch, seam):
    wire(monkeypatch)
    assert llm.complete("s", "p") is None
    assert len(seam.calls) == llm.ATTEMPTS

    seam.calls.clear()
    seam.queue = [None, answer("Second time lucky.")]
    assert llm.complete("s", "p") == "Second time lucky."
    assert len(seam.calls) == 2


def test_assess_reads_fenced_json_and_drops_nonsense(monkeypatch, seam):
    wire(monkeypatch)
    fenced = '```json\n{"category": "money", "stake": "weird", "upside": 4}\n```'
    seam.queue.append(answer(fenced))

    reading = llm.assess("Can you lend me 500 for rent?", subject="")

    assert reading == {"category": "money", "stake": "medium", "upside": 1.0}

    seam.queue.append(answer('{"category": "pony", "stake": "high"}'))
    assert llm.assess("Something odd.") is None

    seam.queue.append(answer("not json at all"))
    assert llm.assess("Something odder.") is None


def test_refine_takes_the_provider_wording_when_it_is_wired(monkeypatch, seam):
    wire(monkeypatch)
    rewrite = "I can't take this one on this week, and I would rather say so now than drift. Ask me again after the holiday and it is yours."
    seam.queue.append(answer(rewrite))

    pack = {"name": "plain"}
    assert voice.refine("Template draft that should be replaced.", pack=pack, name="Bisi", ask="a review") == rewrite
    assert seam.calls[0]["payload"]["model"] == llm.DEFAULT_MODEL


def test_refine_keeps_the_template_when_the_rewrite_is_the_wrong_shape(monkeypatch, seam):
    wire(monkeypatch)
    seam.queue.append(answer("Too short."))
    draft = "A template draft of a reasonable length that says the decision plainly and kindly."
    assert voice.refine(draft, pack={"name": "plain"}, name="Bisi", ask="a review") == draft


def test_ingest_scores_with_the_reading_when_a_key_is_wired(monkeypatch, seam):
    wire(monkeypatch)
    seam.queue.append(answer(json.dumps({"category": "intro", "stake": "high", "upside": 0.95})))

    conn = db.connect()
    claim = Claim(
        source="manual",
        name="Dara",
        text="Would you introduce me to the partner at Northline?",
        category="favor",
        stake="low",
    )
    out = actions.ingest(conn, claim, refine=True)

    row = conn.execute("SELECT category, stake, factors FROM claims WHERE id = ?", (out["claim_id"],)).fetchone()
    factors = json.loads(row["factors"])
    assert (row["category"], row["stake"]) == ("intro", "high")
    assert factors["upside_source"] == "llm"
    assert factors["upside"] == 0.95
    claimant = conn.execute("SELECT * FROM claimants WHERE id = 1").fetchone()
    assert out["evaluation"]["score"] == scoring.evaluate(
        conn, claimant, category="intro", stake="high", upside_override=0.95
    )["score"]


def test_ingest_without_a_key_is_the_deterministic_path(monkeypatch, seam):
    conn = db.connect()
    claim = Claim(
        source="manual",
        name="Dara",
        text="Could you review the first chapter of my novel before Friday?",
        category="review",
        stake="medium",
    )
    out = actions.ingest(conn, claim, refine=True)

    row = conn.execute("SELECT category, stake, factors FROM claims WHERE id = ?", (out["claim_id"],)).fetchone()
    factors = json.loads(row["factors"])
    assert (row["category"], row["stake"]) == ("review", "medium")
    assert factors["upside_source"] == "heuristic"
    assert factors["upside"] == round(scoring.upside_for("review", "medium"), 3)
    assert seam.calls == []


GATEWAY = "https://api.sprites.dev/v1/gateway/custom_api/X2YGHCgzisOdcuLQueIr8g"


def test_a_connector_gateway_is_wired_with_no_key_at_all(monkeypatch, seam):
    monkeypatch.setenv("LLMAPI_BASE_URL", GATEWAY)
    seam.queue.append(answer("Through the connector."))

    assert llm.wired() is True
    assert llm.gateway_mode() is True
    assert llm.complete("s", "p") == "Through the connector."

    sent = seam.calls[0]
    assert sent["url"] == f"{GATEWAY}/v1/chat/completions"
    assert sent["headers"] == {}
    assert "announce" in dir(llm)
    assert "gateway" in llm.announce()


def test_a_direct_key_still_builds_the_same_request_as_before(monkeypatch, seam):
    wire(monkeypatch)
    monkeypatch.setenv("LLMAPI_BASE_URL", "https://api.llmapi.ai/v1")
    seam.queue.append(answer("Direct."))

    assert llm.complete("s", "p") == "Direct."
    assert llm.gateway_mode() is False
    assert seam.calls[0]["url"] == "https://api.llmapi.ai/v1/chat/completions"
    assert seam.calls[0]["headers"] == {"Authorization": "Bearer sk-llm-test"}


def test_a_gateway_error_falls_back_to_the_deterministic_path(monkeypatch, seam):
    monkeypatch.setenv("LLMAPI_BASE_URL", GATEWAY)
    seam.queue = [None] * llm.ATTEMPTS

    assert llm.complete("s", "p") is None
    draft = "A template draft of a reasonable length that says the decision plainly and kindly."
    assert voice.refine(draft, pack={"name": "plain"}, name="Bisi", ask="a review") == draft


def test_healthz_reports_which_door_is_open(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setenv("LLMAPI_BASE_URL", GATEWAY)
    with TestClient(app) as client:
        body = client.get("/healthz").json()
    assert body["llm"].startswith("gateway")

    monkeypatch.delenv("LLMAPI_BASE_URL")
    with TestClient(app) as client:
        body = client.get("/healthz").json()
    assert body["llm"].startswith("unwired")
