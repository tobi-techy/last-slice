"""The score has to be arithmetic a judge could redo on paper."""

from __future__ import annotations

import pytest

from app import claimants, db, scoring


def make_claimant(conn, name="Tunde Bakare", relationship="cofounder", email=""):
    return claimants.upsert_claimant(conn, name=name, relationship=relationship, email=email)


def test_clamp_holds_the_range():
    assert scoring.clamp(-2) == 0.0
    assert scoring.clamp(2) == 1.0
    assert scoring.clamp(0.42) == 0.42


@pytest.mark.parametrize(
    "score,expected",
    [
        (100.0, "grant"),
        (65.0, "grant"),
        (64.9, "borderline"),
        (35.0, "borderline"),
        (34.9, "deny"),
        (0.0, "deny"),
    ],
)
def test_verdict_thresholds(score, expected):
    assert scoring.verdict_for(score) == expected
    assert scoring.GRANT_AT == 65.0
    assert scoring.DENY_AT == 35.0


def test_scarcity_multiplier_is_bounded_and_falls_with_use():
    full = scoring.scarcity_multiplier(3, 3)
    half = scoring.scarcity_multiplier(1, 3)
    none = scoring.scarcity_multiplier(0, 3)
    assert full == 1.0
    assert none == 0.6
    assert full > half > none
    assert scoring.scarcity_multiplier(5, 0) == 0.6


def test_upside_is_bounded():
    for category in ("money", "intro", "review", "time", "work", "nonsense"):
        for stake in ("low", "medium", "high"):
            value = scoring.upside_for(category, stake)
            assert 0.0 <= value <= 1.0


def test_score_is_the_sum_of_its_factors(conn):
    claimant = make_claimant(conn)
    result = scoring.evaluate(conn, claimant, category="review", stake="medium")
    factors = result["factors"]
    contributions = factors["contributions"]
    expected = round(scoring.clamp(sum(contributions.values()) * factors["scarcity"]) * 100, 1)
    assert result["score"] == expected
    assert 0.0 <= result["score"] <= 100.0


def test_relationship_decides_when_everything_else_is_equal(conn):
    family = make_claimant(conn, name="Ngozi Omotade", relationship="family")
    recruiter = make_claimant(conn, name="Kola Martins", relationship="recruiter")
    family_result = scoring.evaluate(conn, family, category="intro", stake="medium")
    recruiter_result = scoring.evaluate(conn, recruiter, category="intro", stake="medium")
    assert family_result["score"] > recruiter_result["score"]
    assert (
        family_result["factors"]["contributions"]["relationship"]
        > recruiter_result["factors"]["contributions"]["relationship"]
    )


def test_repeat_taker_score_falls(conn):
    from conftest import add_history

    fresh = make_claimant(conn, name="Bisi Adeleke", relationship="team")
    taker = make_claimant(conn, name="Tunde Bakare", relationship="team")
    add_history(conn, taker["id"], ["sent", "sent", "sent"])

    fresh_result = scoring.evaluate(conn, fresh, category="review", stake="medium")
    taker_result = scoring.evaluate(conn, taker, category="review", stake="medium")

    assert taker_result["factors"]["take_rate"] > fresh_result["factors"]["take_rate"]
    assert taker_result["score"] < fresh_result["score"]


def test_a_full_week_costs_points(conn):
    claimant = make_claimant(conn, name="Chidi Obi", relationship="colleague")
    empty = scoring.evaluate(conn, claimant, category="time", stake="medium")

    week = db.utcnow()
    conn.execute(
        "INSERT INTO commitments(claim_id, title, hours, week) VALUES(NULL, 'standing', 10.0, ?)",
        (scoring.week_key(week),),
    )
    conn.commit()
    loaded = scoring.evaluate(conn, claimant, category="time", stake="medium")

    assert loaded["score"] < empty["score"]
    assert loaded["factors"]["load"] > empty["factors"]["load"]
    assert loaded["factors"]["contributions"]["capacity"] < empty["factors"]["contributions"]["capacity"]


def test_week_state_counts_slices_and_hours(conn):
    state = scoring.week_state(conn)
    assert state["slices_per_week"] == 3
    assert state["slices_left"] == 3
    assert state["capacity_hours"] == 12.0
    assert state["load"] == 0.0

    claimant = make_claimant(conn)
    conn.execute(
        "INSERT INTO claims(claimant_id, source, raw_text, ask_summary, category, stake, score, "
        "verdict, status, created_at, decided_at) VALUES(?, 'manual', 'x', 'x', 'review', "
        "'medium', 80.0, 'grant', 'sent', ?, ?)",
        (claimant["id"], db.now_iso(), db.now_iso()),
    )
    conn.execute(
        "INSERT INTO commitments(claim_id, title, hours, week) VALUES(NULL, 'x', 2.0, ?)",
        (scoring.week_key(),),
    )
    conn.commit()

    state = scoring.week_state(conn)
    assert state["slices_used"] == 1
    assert state["slices_left"] == 2
    assert state["hours_committed"] == 2.0
    assert 0.0 < state["load"] < 1.0


def test_take_rate_decays_with_age(conn):
    claimant = make_claimant(conn)
    assert claimants.take_rate(conn, claimant["id"]) == (0.0, 0, 0)

    conn.execute(
        "INSERT INTO claims(claimant_id, source, raw_text, ask_summary, category, stake, score, "
        "verdict, status, created_at, decided_at) VALUES(?, 'manual', 'x', 'x', 'favor', "
        "'medium', 80.0, 'grant', 'sent', ?, '2026-01-05T12:00:00+00:00')",
        (claimant["id"], db.now_iso()),
    )
    conn.commit()

    rate, granted, decisions = claimants.take_rate(conn, claimant["id"])
    assert (granted, decisions) == (1, 1)
    assert 0.0 < rate < 0.2, "a grant from eleven months ago is barely evidence"


def test_relationship_aliases_normalise():
    assert claimants.normalize_relationship("co-founder") == "cofounder"
    assert claimants.normalize_relationship("Sister") == "family"
    assert claimants.normalize_relationship("ex-colleague") == "colleague"
    assert claimants.normalize_relationship("emperor") == "stranger"
    assert claimants.public_label("cofounder") == "THE CO-FOUNDER"
    assert claimants.weight_for("family") == 1.0
