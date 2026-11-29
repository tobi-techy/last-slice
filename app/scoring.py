"""The score: four weighted factors, then scarcity.

Every number here is deterministic and inspectable, so the agent can always say
why. If an LLM refines anything, it refines the wording and the upside estimate,
never the verdict.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from . import claimants, db, voice

GRANT_AT = 65.0
DENY_AT = 35.0

WEIGHTS = {"relationship": 0.35, "history": 0.25, "upside": 0.20, "capacity": 0.20}

CATEGORY_UPSIDE: dict[str, float] = {
    "money": 0.55,
    "intro": 0.60,
    "review": 0.35,
    "time": 0.30,
    "event": 0.40,
    "favor": 0.30,
    "work": 0.45,
    "support": 0.45,
}

STAKES: dict[str, float] = {"low": 0.70, "medium": 1.00, "high": 1.25}


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def week_key(moment: datetime | None = None) -> str:
    moment = moment or db.utcnow()
    calendar = moment.isocalendar()
    return f"{calendar[0]}-W{calendar[1]:02d}"


def committed_hours(conn: sqlite3.Connection, week: str) -> float:
    row = conn.execute("SELECT COALESCE(SUM(hours), 0) AS total FROM commitments WHERE week = ?", (week,)).fetchone()
    return float(row["total"] or 0.0)


def slices_used(conn: sqlite3.Connection, week: str) -> int:
    used = 0
    rows = conn.execute(
        "SELECT decided_at FROM claims "
        "WHERE status IN ('auto_granted', 'sent') AND decided_at IS NOT NULL"
    )
    for row in rows:
        stamp = db.parse_ts(row["decided_at"])
        if stamp is not None and week_key(stamp) == week:
            used += 1
    return used


def week_state(conn: sqlite3.Connection, moment: datetime | None = None) -> dict:
    """This week's numbers: the two limits the agent refuses to pretend away."""
    moment = moment or db.utcnow()
    week = week_key(moment)
    slices_per_week = max(1, db.setting_int(conn, "weekly_slices"))
    capacity_hours = max(0.5, db.setting_float(conn, "weekly_capacity_hours"))
    used = slices_used(conn, week)
    committed = committed_hours(conn, week)
    slices_left = max(0, slices_per_week - used)
    return {
        "week": week,
        "slices_per_week": slices_per_week,
        "slices_used": used,
        "slices_left": slices_left,
        "capacity_hours": capacity_hours,
        "hours_committed": committed,
        "load": clamp(committed / capacity_hours),
    }


def upside_for(category: str, stake: str) -> float:
    base = CATEGORY_UPSIDE.get((category or "favor").lower(), CATEGORY_UPSIDE["favor"])
    return clamp(base * STAKES.get((stake or "medium").lower(), 1.0))


def scarcity_multiplier(slices_left: int, slices_per_week: int) -> float:
    if slices_per_week <= 0:
        return 0.6
    return clamp(0.6 + 0.4 * (slices_left / slices_per_week), 0.6, 1.0)


def verdict_for(score: float) -> str:
    if score >= GRANT_AT:
        return "grant"
    if score >= DENY_AT:
        return "borderline"
    return "deny"


def evaluate(
    conn: sqlite3.Connection,
    claimant: sqlite3.Row,
    *,
    category: str,
    stake: str = "medium",
    upside_override: float | None = None,
    now: datetime | None = None,
) -> dict:
    """Score one claim against this person's history and this week's limits."""
    now = now or db.utcnow()
    category = (category or "favor").lower()
    stake = (stake or "medium").lower()

    rate, grants, decisions = claimants.take_rate(conn, claimant["id"], now)
    relationship = claimants.normalize_relationship(claimant["relationship"])
    rel = claimants.weight_for(relationship)
    upside = clamp(upside_override) if upside_override is not None else upside_for(category, stake)
    state = week_state(conn, now)
    load = state["load"]
    scarcity = scarcity_multiplier(state["slices_left"], state["slices_per_week"])

    contributions = {
        "relationship": WEIGHTS["relationship"] * rel,
        "history": WEIGHTS["history"] * (1 - rate),
        "upside": WEIGHTS["upside"] * upside,
        "capacity": WEIGHTS["capacity"] * (1 - load),
    }
    raw = sum(contributions.values())
    score = round(clamp(raw * scarcity) * 100, 1)
    verdict = verdict_for(score)

    factors = {
        "relationship": relationship,
        "rel_weight": round(rel, 3),
        "take_rate": round(rate, 3),
        "decisions": decisions,
        "grants": grants,
        "granted_in_window": claimants.times_granted(conn, claimant["id"], now),
        "category": category,
        "stake": stake,
        "upside": round(upside, 3),
        "load": round(load, 3),
        "hours_committed": round(state["hours_committed"], 1),
        "capacity_hours": state["capacity_hours"],
        "scarcity": round(scarcity, 3),
        "slices_left": state["slices_left"],
        "slices_per_week": state["slices_per_week"],
        "raw": round(raw, 4),
        "contributions": {key: round(value, 4) for key, value in contributions.items()},
        "upside_source": "llm" if upside_override is not None else "heuristic",
    }
    factors["verdict"] = verdict
    pack = voice.pack_for(conn)
    reason = voice.reason_line(claimant["display_name"], factors, pack)

    return {"score": score, "verdict": verdict, "factors": factors, "reason": reason}
