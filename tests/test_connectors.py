"""The two doors a key can open directly, and the gateway behind them.

Every test patches the single network seam, so nothing here touches the wire and
each assertion is about the request Last Slice would have sent.
"""

from __future__ import annotations

import json

import pytest

from app import connectors


class Seam:
    """Stands in for connectors._http and remembers exactly what was asked."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.reply: object = {}

    def __call__(self, method, url, payload=None, headers=None, *, timeout=None):
        self.calls.append(
            {"method": method, "url": url, "payload": payload, "headers": headers or {}, "timeout": timeout}
        )
        return self.reply


@pytest.fixture()
def seam(monkeypatch):
    stub = Seam()
    monkeypatch.setattr(connectors, "_http", stub)
    return stub


def test_openrouter_prefers_a_direct_key_over_the_gateway(monkeypatch, seam):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("OPENROUTER_MODEL", "anthropic/claude-haiku-5-5")
    monkeypatch.setenv("SPRITE_CONNECTORS", json.dumps({"openrouter": "conn_or"}))
    connectors.reset_cache()
    seam.reply = {"choices": [{"message": {"content": "  Yes, Thursday works.  "}}]}

    answer = connectors.openrouter_complete("system", "prompt")

    assert answer == "Yes, Thursday works."
    assert len(seam.calls) == 1
    call = seam.calls[0]
    assert call["url"] == connectors.OPENROUTER_URL
    assert call["headers"]["Authorization"] == "Bearer sk-or-test"
    assert call["payload"]["model"] == "anthropic/claude-haiku-5-5"


def test_openrouter_falls_back_to_the_gateway_connector(monkeypatch, seam):
    monkeypatch.setenv("SPRITE_CONNECTORS", json.dumps({"openrouter": "conn_or"}))
    connectors.reset_cache()
    seam.reply = {"choices": [{"message": {"content": "Fine."}}]}

    assert connectors.openrouter_complete("system", "prompt") == "Fine."
    call = seam.calls[0]
    assert call["url"].endswith("/openrouter/conn_or/chat/completions")
    assert "Authorization" not in call["headers"]
    assert call["payload"]["model"] == connectors.DEFAULT_MODEL


def test_openrouter_is_silent_when_nothing_is_wired(monkeypatch, seam):
    connectors.reset_cache()
    assert connectors.openrouter_complete("system", "prompt") is None
    assert seam.calls == []


def test_pinecone_writes_text_records_with_its_own_embedding(monkeypatch, seam):
    monkeypatch.setenv("PINECONE_API_KEY", "pc-test")
    monkeypatch.setenv("PINECONE_HOST", "last-slice-jlk1lyx.svc.aped-4627-b74a.pinecone.io")

    wrote = connectors.pinecone_upsert_texts([{"_id": "claimant-3", "text": "investor intro"}])

    assert wrote is True
    call = seam.calls[0]
    assert call["url"] == (
        "https://last-slice-jlk1lyx.svc.aped-4627-b74a.pinecone.io/records/namespaces/claims/upsert"
    )
    assert call["headers"]["Api-Key"] == "pc-test"
    record = call["payload"]["records"][0]
    assert record["_id"] == "claimant-3"
    assert record["text"] == "investor intro"
    assert "values" not in record and "vector" not in record


def test_pinecone_search_reads_both_response_shapes(monkeypatch, seam):
    monkeypatch.setenv("PINECONE_API_KEY", "pc-test")
    monkeypatch.setenv("PINECONE_HOST", "https://example.pinecone.io/")

    seam.reply = {"result": {"hits": [{"_id": "claimant-2", "_score": 0.71}]}}
    hits = connectors.pinecone_search_text("intro to an investor", top_k=2)
    assert hits == [{"_id": "claimant-2", "_score": 0.71}]
    call = seam.calls[0]
    assert call["url"] == "https://example.pinecone.io/records/namespaces/claims/search"
    assert call["payload"] == {"inputs": {"text": "intro to an investor"}, "top_k": 2}

    seam.reply = {"hits": [{"id": "claimant-4", "score": 0.5}]}
    assert connectors.pinecone_search_text("same again") == [{"id": "claimant-4", "score": 0.5}]


def test_pinecone_is_silent_when_nothing_is_wired(monkeypatch, seam):
    assert connectors.pinecone_search_text("anything") == []
    assert connectors.pinecone_upsert_texts([{"_id": "claimant-1", "text": "x"}]) is False
    assert seam.calls == []


def test_status_reports_a_door_as_wired_whichever_way_it_was_wired(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("PINECONE_API_KEY", "pc-test")
    monkeypatch.setenv("PINECONE_HOST", "example.pinecone.io")
    monkeypatch.setenv("SPRITE_CONNECTORS", json.dumps({"github": "conn_gh"}))
    connectors.reset_cache()

    doors = connectors.status()

    assert doors["openrouter"] is True
    assert doors["pinecone"] is True
    assert doors["github"] is True
    assert doors["agentmail"] is False


def test_status_is_all_closed_on_a_bare_sprite(monkeypatch):
    connectors.reset_cache()
    assert set(connectors.status().values()) == {False}
