"""One agent per number: its own memory, its own view of the record, its own answer.

The claim these tests hold the app to is narrower than "the answer mentions their name".
It is that nothing a second person said, was granted, or was refused ever reaches the
first person's agent. So the assertions look for the *other* claimant's name, handle,
and figures inside the block, and for two different sentences when two different people
ask the same question with the model unavailable.
"""

from __future__ import annotations

import html
import re
import sqlite3

import pytest

from app import actions, agents, claimants, db, llm, voice
from tests.conftest import add_history


def _claimant(conn, name: str, **kwargs):
    return claimants.upsert_claimant(conn, name=name, **kwargs)


def _decided(conn, claimant_id: int, status: str, reason: str = "") -> None:
    """One decided ask, with the public ledger row it would have produced."""
    stamp = db.now_iso()
    granted = status in ("sent", "auto_granted")
    cur = conn.execute(
        "INSERT INTO claims(claimant_id, source, raw_text, ask_summary, category, stake, score, "
        "verdict, reason, status, public_label, created_at, decided_at) "
        "VALUES(?, 'manual', 'deck', 'the deck', 'review', 'medium', 40.0, ?, ?, ?, "
        "'A FRIEND (02)', ?, ?)",
        (claimant_id, "grant" if granted else "deny", reason, status, stamp, stamp),
    )
    conn.execute(
        "INSERT INTO ledger_entries(claim_id, public_label, verdict, score, reason, created_at) "
        "VALUES(?, 'A FRIEND (02)', ?, 40.0, ?, ?)",
        (cur.lastrowid, "grant" if granted else "deny", reason or "The week is full.", stamp),
    )
    conn.commit()


def test_two_numbers_get_two_agents_and_neither_sees_the_other(conn):
    ada = _claimant(
        conn, "Ada Nwosu", handle="+10000000001", relationship="friend", notes="ships on Fridays"
    )
    bode = _claimant(
        conn, "Bode Okafor", handle="+10000000002", relationship="vendor", phone="+10000000002"
    )
    _decided(conn, ada["id"], "denied", "Ada asked for a review I had no room for.")
    _decided(conn, ada["id"], "denied", "Ada asked again and the week was still full.")
    _decided(conn, ada["id"], "sent", "Ada got the review in the end.")
    _decided(conn, bode["id"], "sent", "Bode got the invoice paid.")

    view_a = agents.view(conn, ada)
    view_b = agents.view(conn, bode)

    assert view_a["id"] == agents.agent_id(ada["id"])
    assert view_a["id"] != view_b["id"]
    assert view_a["label"] == "Ada's agent"
    assert view_a["made"] == 3 and view_b["made"] == 1
    assert view_a["denied"] == 2 and view_b["denied"] == 0
    assert view_a["streak"] == {"verdict": "granted", "count": 1}
    assert view_a["newest_refusal"] == "Ada asked again and the week was still full."
    assert view_b["newest_refusal"] == ""
    assert [ask["category"] for ask in view_a["asks"]] == ["review"] * 3

    block_a, _ = agents.figures(view_a)
    block_b, _ = agents.figures(view_b)

    assert "Ada" in block_a and "Bode" not in block_a
    assert "Bode" in block_b and "Ada" not in block_b
    assert "vendor" not in block_a and "friend" not in block_b
    assert "+10000000002" not in block_a and "+10000000001" not in block_b
    assert "Ada asked again" in block_a and "Bode got the invoice paid" not in block_a
    # The week's budget is the only shared number, so it is the same block for both.
    assert f"slices left this week: {view_a['week']['slices_left']}" in block_a
    assert f"slices left this week: {view_b['week']['slices_left']}" in block_b


def test_the_same_question_gets_two_different_answers_from_two_numbers(conn):
    ada = _claimant(conn, "Ada Nwosu", handle="+10000000001", relationship="friend")
    bode = _claimant(conn, "Bode Okafor", handle="+10000000002", relationship="vendor")
    _decided(conn, ada["id"], "denied", "Ada asked for a review I had no room for.")
    _decided(conn, bode["id"], "sent", "Bode got the invoice paid.")

    assert llm.wired() is False, "this proof needs the model unreachable"
    question = "what have you turned down?"
    answer_a = voice.chat_answer(
        question=question, name=ada["display_name"], agent=agents.view(conn, ada), topics=("ledger",)
    )
    answer_b = voice.chat_answer(
        question=question, name=bode["display_name"], agent=agents.view(conn, bode), topics=("ledger",)
    )

    assert answer_a != answer_b
    assert "Ada asked for a review I had no room for." in answer_a
    assert "Bode got the invoice paid." not in answer_a
    assert "Ada asked for a review I had no room for." not in answer_b
    assert "Bode" not in answer_a and "Ada" not in answer_b
    assert "Your one ask came back no." in answer_a
    assert "Your one ask came back yes." in answer_b


def test_a_person_with_no_history_is_told_the_ledger_holds_nothing_of_theirs(conn):
    new = _claimant(conn, "Ada Nwosu", handle="+10000000001")

    answer = voice.chat_answer(
        question="what is on the ledger about me?",
        name=new["display_name"],
        agent=agents.view(conn, new),
        topics=("ledger",),
    )

    assert "Nothing of yours on my ledger yet." in answer
    assert "verdicts came back" not in answer


def test_the_agent_writes_its_own_note_and_counts_the_turn(conn, monkeypatch):
    ada = _claimant(conn, "Ada Nwosu", handle="+10000000001")
    monkeypatch.setattr(llm, "wired", lambda: True)
    monkeypatch.setattr(
        llm,
        "complete",
        lambda *args, **kwargs: "Ada asks for the deck about once a week.\nShe is patient.\n"
        "This third sentence is a ramble that should not survive.",
    )

    note = agents.remember(conn, ada["id"], "You turned this down their ask for review: the deck")

    assert note == "Ada asks for the deck about once a week. She is patient."
    row = conn.execute(
        "SELECT * FROM claimant_agents WHERE claimant_id = ?", (ada["id"],)
    ).fetchone()
    assert row["read"] == note
    assert row["turns"] == 1
    assert row["updated_at"]
    assert agents.card(conn, ada["id"])["read"] == note


def test_a_dead_model_costs_the_note_nothing_but_the_turn_still_counts(conn):
    ada = _claimant(conn, "Ada Nwosu", handle="+10000000001")
    assert llm.wired() is False

    assert agents.remember(conn, ada["id"], "You gave them this their ask for review: the deck") == ""

    row = conn.execute(
        "SELECT * FROM claimant_agents WHERE claimant_id = ?", (ada["id"],)
    ).fetchone()
    assert row["read"] == ""
    assert row["turns"] == 1


def test_a_failing_model_is_swallowed_rather_than_failing_the_app(conn, monkeypatch):
    ada = _claimant(conn, "Ada Nwosu", handle="+10000000001")

    def explode(*args, **kwargs):
        raise RuntimeError("gateway is down")

    monkeypatch.setattr(llm, "wired", lambda: True)
    monkeypatch.setattr(llm, "complete", explode)

    assert agents.remember(conn, ada["id"], "anything") == ""
    row = conn.execute(
        "SELECT * FROM claimant_agents WHERE claimant_id = ?", (ada["id"],)
    ).fetchone()
    assert row["turns"] == 1


def test_the_note_never_holds_how_to_reach_them(conn, monkeypatch):
    ada = _claimant(conn, "Ada Nwosu", handle="+10000000001")
    monkeypatch.setattr(llm, "wired", lambda: True)
    monkeypatch.setattr(
        llm,
        "complete",
        lambda *args, **kwargs: "Ada writes from ada@example.test or +10000000001.",
    )

    note = agents.remember(conn, ada["id"], "They wrote.")

    assert "@" not in note
    assert "10000000001" not in note
    assert note.startswith("Ada writes")


def test_looking_at_a_card_does_not_create_an_agent(conn):
    ada = _claimant(conn, "Ada Nwosu", handle="+10000000001")

    card = agents.card(conn, ada["id"])

    assert card["turns"] == 0 and card["read"] == ""
    assert agents.count(conn) == 0


def test_the_live_database_gains_agents_without_losing_a_row(monkeypatch, tmp_path):
    monkeypatch.setenv("LAST_SLICE_DATA", str(tmp_path / "old"))
    path = db.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    old = sqlite3.connect(path)
    try:
        for statement in db.MIGRATIONS[:5]:
            old.executescript(statement)
        old.execute("PRAGMA user_version = 5")
        old.execute(
            "INSERT INTO claimants(handle, display_name, first_seen) VALUES('someone', 'Ada Nwosu', ?)",
            (db.now_iso(),),
        )
        old.commit()
    finally:
        old.close()

    db.init_db()

    migrated = db.connect()
    try:
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
        tables = {
            row["name"]
            for row in migrated.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert "claimant_agents" in tables
        kept = migrated.execute("SELECT id, display_name FROM claimants").fetchone()
        assert kept["display_name"] == "Ada Nwosu"
        agents.ensure(migrated, kept["id"])
    finally:
        migrated.close()

    db.init_db()  # running it again on a migrated database is not an error

    again = db.connect()
    try:
        assert again.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
        assert again.execute("SELECT COUNT(*) FROM claimants").fetchone()[0] == 1
        assert again.execute("SELECT COUNT(*) FROM claimant_agents").fetchone()[0] == 1
    finally:
        again.close()


def test_healthz_counts_the_agents_that_have_taken_a_turn(client, conn):
    ada = _claimant(conn, "Ada Nwosu", handle="+10000000001")

    before = client.get("/healthz").json()
    assert before["agents"] == 0
    assert before["ok"] is True and "stats" in before and "week" in before

    agents.view(conn, ada)

    after = client.get("/healthz").json()
    assert after["agents"] == 1
    assert after["ok"] is True
    assert after["stats"] == before["stats"]
    assert after["week"]["slices_per_week"] == 3


def test_a_decision_grows_that_persons_agent_and_nobody_elses(client, conn, monkeypatch):
    monkeypatch.setattr(llm, "wired", lambda: True)
    monkeypatch.setattr(
        llm,
        "complete",
        lambda *args, **kwargs: "Ada asked for the deck and was turned down.",
    )

    filed = client.post(
        "/api/intake/manual",
        json={"name": "Ada Nwosu", "text": "Can you review the deck this week?", "relationship": "friend"},
    )
    assert filed.status_code == 200, filed.text
    claim_id = filed.json()["claim_id"]

    waiting = client.get("/desk")
    assert waiting.status_code == 200
    card = html.unescape(waiting.text)
    assert "Ada's agent" in card
    assert "0 turns" in card
    assert "Ada asked for the deck and was turned down." not in card

    client.post(f"/desk/decide/{claim_id}", data={"action": "refuse"}, follow_redirects=False)

    rows = conn.execute("SELECT * FROM claimant_agents").fetchall()
    assert len(rows) == 1
    assert rows[0]["read"] == "Ada asked for the deck and was turned down."
    assert rows[0]["turns"] == 1


def test_a_thanks_is_answered_like_an_instinct_and_not_a_helpdesk(conn):
    ada = _claimant(conn, "Ada Nwosu", handle="+10000000001", relationship="friend")
    db.set_setting(conn, "weekly_slices", "2")
    _decided(conn, ada["id"], "sent", "Ada got the review in the end.")

    view = agents.view(conn, ada)
    answer = voice.chat_line(name=ada["display_name"], agent=view, topics=())

    assert answer == (
        "Hi Ada. Nothing to decide, so nothing taken. "
        "You're at one slice left, and this costs you none of it. That's the whole read."
    )
    assert "what do you need" not in answer
    # The floor the owner judges on: a thank-you, with no model, still sounds like a person.
    assert (
        voice.chat_answer(question="thanks, appreciate it", name=ada["display_name"], agent=view)
        == answer
    )


def test_a_full_week_is_said_flatly_in_smalltalk(conn):
    ada = _claimant(conn, "Ada Nwosu", handle="+10000000001")
    db.set_setting(conn, "weekly_slices", "1")
    _decided(conn, ada["id"], "sent", "Ada got the review in the end.")

    answer = voice.chat_line(name=ada["display_name"], agent=agents.view(conn, ada), topics=())

    assert "Nothing to decide, so nothing taken." in answer
    assert "The week is full" in answer
    assert "That's the whole read." in answer
    # Every number in the sentence is one of this agent's own figures.
    _, allowed = agents.figures(agents.view(conn, ada))
    assert {int(number) for number in re.findall(r"\d+", answer)} <= allowed
