"""Memory: Pinecone when it is wired, local hashing when it is not.

The promise these tests hold the code to is that a missing index changes nothing
except one log line.
"""

from __future__ import annotations

import json

import pytest

from app import claimants, connectors, vectors


class Seam:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.reply: object = {}

    def __call__(self, method, url, payload=None, headers=None, *, timeout=None):
        self.calls.append({"method": method, "url": url, "payload": payload, "headers": headers or {}})
        return self.reply


@pytest.fixture()
def seam(monkeypatch):
    stub = Seam()
    monkeypatch.setattr(connectors, "_http", stub)
    return stub


@pytest.fixture()
def wired(monkeypatch):
    monkeypatch.setenv("PINECONE_API_KEY", "pc-test")
    monkeypatch.setenv("PINECONE_HOST", "example.pinecone.io")
    connectors.reset_cache()


def _person(conn, name: str, relationship: str, notes: str = ""):
    return claimants.upsert_claimant(conn, name=name, relationship=relationship, notes=notes)


def test_remember_writes_text_the_index_can_embed(conn, wired, seam):
    person = _person(conn, "Dele Okafor", "investor", notes="warm intro to a fintech fund")

    assert vectors.remember(conn, person) is True

    record = seam.calls[0]["payload"]["records"][0]
    assert record["_id"] == f"claimant-{person['id']}"
    assert "warm intro" in record["text"]
    assert record["relationship"] == "investor"
    assert isinstance(record["claims_made"], int)


def test_remember_is_a_no_op_without_an_index(conn, monkeypatch, seam):
    person = _person(conn, "Dele Okafor", "investor", notes="warm intro")
    connectors.reset_cache()

    assert vectors.remember(conn, person) is False
    assert seam.calls == []


def test_recognise_answers_with_a_pseudonym_not_a_name(conn, wired, seam):
    person = _person(conn, "Dele Okafor", "investor", notes="warm intro to a fund")
    seam.reply = {"result": {"hits": [{"_id": f"claimant-{person['id']}", "_score": 0.81}]}}

    found = vectors.recognise(conn, "could you introduce me to an investor")

    assert found is not None
    assert found["claimant_id"] == person["id"]
    assert found["label"] == f"{claimants.public_label('investor')} ({person['id']:02d})"
    assert found["source"] == "pinecone"
    assert found["similarity"] == 0.81


def test_recognise_ignores_a_weak_hit_and_the_claimant_themselves(conn, wired, seam):
    person = _person(conn, "Dele Okafor", "investor", notes="warm intro")
    seam.reply = {"result": {"hits": [{"_id": f"claimant-{person['id']}", "_score": 0.9}]}}
    assert vectors.recognise(conn, "intro", exclude_claimant=person["id"]) is None

    seam.reply = {"result": {"hits": [{"_id": f"claimant-{person['id']}", "_score": 0.12}]}}
    assert vectors.recognise(conn, "intro") is None


def test_recognise_falls_back_to_local_memory(conn, monkeypatch):
    person = _person(conn, "Dele Okafor", "investor", notes="warm intro to a fintech fund in Lagos")
    connectors.reset_cache()

    found = vectors.recognise(conn, "do you know an investor with a fintech fund in Lagos")

    assert found is not None
    assert found["source"] == "local"
    assert found["claimant_id"] == person["id"]


def test_recognise_names_even_a_stranger_only_by_pseudonym(conn, wired, seam):
    person = _person(conn, "Anonymous Caller", "unknown", notes="something vague")
    seam.reply = {"result": {"hits": [{"_id": f"claimant-{person['id']}", "_score": 0.9}]}}

    found = vectors.recognise(conn, "vague ask")

    assert found is not None
    assert found["label"] == claimants.public_label("stranger") + f" ({person['id']:02d})"
    assert "Anonymous" not in found["label"]


def test_the_fallback_line_is_written_once_per_process(caplog):
    vectors._warned_fallback = False
    with caplog.at_level("INFO", logger="lastslice.vectors"):
        vectors._note_fallback("no Pinecone key or connector")
        vectors._note_fallback("no Pinecone key or connector")
    assert sum("falling back to local similarity" in record.message for record in caplog.records) == 1


def test_neighbours_still_need_nothing_but_sqlite(conn, monkeypatch):
    person = _person(conn, "Dele Okafor", "investor", notes="introductions to fintech investors")
    connectors.reset_cache()

    close = vectors.neighbours(conn, "fintech investor introduction", exclude_claimant=0)

    assert close and close[0]["claimant_id"] == person["id"]


def test_pinecone_payloads_are_json_serialisable_for_the_deploy(conn, wired, seam):
    person = _person(conn, "Dele Okafor", "investor", notes="warm intro")
    vectors.remember(conn, person)
    assert json.loads(json.dumps(seam.calls[0]["payload"])) == seam.calls[0]["payload"]
