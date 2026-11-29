"""Plant the cast: five people, one last slice, and a ledger with a past.

Run it before the demo. It wipes the data directory and rebuilds a week that
already has history in it, so the first screen a judge sees is a desk with a
real decision on it rather than an empty state.

    python scripts/seed.py
"""

from __future__ import annotations

import json
import pathlib
import shutil
import sys
from datetime import datetime, timedelta

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import actions, claimants, db, scoring, voice  # noqa: E402
from app.intake import from_manual  # noqa: E402

SETTINGS = {
    "thanksgiving_mode": "0",
    "weekly_slices": "3",
    "weekly_capacity_hours": "12",
    "preapproved_categories": "review",
    "auto_send": "0",
}

HISTORY: list[dict] = [
    {
        "name": "Tunde Bakare",
        "email": "tunde@northwind.example",
        "relationship": "cofounder",
        "notes": "Co-founder. Ships the roadmap with you, and is the reason the ledger exists.",
        "claims": [
            ("work", "Review the investor update before it goes out", 22, "grant"),
            ("money", "Can the company cover my flight to Lisbon", 15, "grant"),
            ("support", "I need an hour to think through the pricing mess", 8, "grant"),
            ("event", "Come to my cousin's wedding on Saturday", 5, "deny"),
        ],
    },
    {
        "name": "Dara Adeyemi",
        "email": "dara@halcyon.vc",
        "relationship": "investor",
        "notes": "Led the seed round. Careful with introductions: hers are real.",
        "claims": [
            ("time", "Quarterly check-in call, thirty minutes", 12, "deny"),
        ],
    },
    {
        "name": "Kola Martins",
        "email": "kola@talentloop.example",
        "relationship": "recruiter",
        "notes": "Recruiter. Persistent, cheerful, never quite the right role.",
        "claims": [
            ("time", "Quick call about a staff engineer role", 19, "grant"),
            ("time", "Following up on the role I mentioned", 11, "grant"),
            ("time", "One more role, this one is different", 4, "deny"),
        ],
    },
    {
        "name": "Chidi Obi",
        "email": "chidi@obiworks.example",
        "relationship": "colleague",
        "notes": "Former colleague from the payments team. Good taste, slow replies.",
        "claims": [
            ("review", "Look over my architecture doc when you can", 16, "grant"),
        ],
    },
    {
        "name": "Ngozi Omotade",
        "email": "ngozi@example.com",
        "relationship": "family",
        "notes": "Sister. Asks for nothing until it is actually something.",
        "claims": [],
    },
    {
        "name": "Bisi Adeleke",
        "email": "bisi@northwind.example",
        "relationship": "team",
        "notes": "Runs support. Never asks twice.",
        "claims": [],
    },
]

THIS_WEEK: dict = {
    "name": "Bisi Adeleke",
    "category": "review",
    "ask": "Could you review the support runbook before Thursday's on-call handover",
    "stake": "medium",
}

PENDING: list[tuple[str, str]] = [
    (
        "Tunde Bakare",
        "The payments webhook is still failing for three customers. I need you to fix it "
        "before Friday or we lose the pilot.",
    ),
    (
        "Ngozi Omotade",
        "Hi Tobi. Rent is due and I am 800 dollars short this month. I would not ask if it "
        "was not urgent.",
    ),
    (
        "Dara Adeyemi",
        "There is a founder I want to introduce you to. She built the logistics layer for "
        "two of your competitors and she is looking for a technical co-founder. Say the word "
        "and I will make the intro.",
    ),
    (
        "Kola Martins",
        "Do you have 30 minutes this week for a quick call about a role I am hiring for? It "
        "is a strong fit this time.",
    ),
    (
        "Chidi Obi",
        "Could you look over my pitch deck and give me feedback before I send it on Friday? "
        "Twenty minutes, no rush.",
    ),
]


def this_week_stamp(now: datetime) -> datetime:
    """A moment inside the current ISO week that is never in the future."""
    start = (now - timedelta(days=now.isoweekday() - 1)).replace(hour=9, minute=0, second=0, microsecond=0)
    return start if start < now else now - timedelta(minutes=30)


def wipe() -> None:
    directory = db.data_dir()
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True, exist_ok=True)


def insert_history(
    conn, claimant, category: str, ask: str, decided_at: datetime, outcome: str, source: str = "email"
) -> int:
    """A past claim, scored as it would have been scored on the day."""
    evaluation = scoring.evaluate(conn, claimant, category=category, stake="medium", now=decided_at)
    status = "sent" if outcome == "grant" else "denied"
    pack = voice.pack_for(conn)
    draft = voice.draft_reply(
        verdict=evaluation["verdict"],
        display_name=claimant["display_name"],
        signoff="- Tobi",
        factors=evaluation["factors"],
        pack=pack,
        seed=len(ask),
    )
    stamp = decided_at.isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO claims(claimant_id, source, raw_text, ask_summary, category, stake, score, factors, "
        "verdict, reason, draft_reply, status, public_label, subject, created_at, decided_at, decided_by, "
        "external_ref) VALUES(?, ?, ?, ?, ?, 'medium', ?, ?, ?, ?, ?, ?, ?, '', ?, ?, 'you', '')",
        (
            claimant["id"],
            source,
            ask,
            ask,
            category,
            evaluation["score"],
            json.dumps(evaluation["factors"], sort_keys=True),
            "grant" if outcome == "grant" else "deny",
            evaluation["reason"],
            draft,
            status,
            actions.public_label_for(claimant),
            (decided_at - timedelta(hours=6)).isoformat(timespec="seconds"),
            stamp,
        ),
    )
    conn.commit()
    row = actions._get(conn, int(cur.lastrowid or 0))
    assert row is not None
    actions._publish(conn, row)
    if outcome == "grant":
        conn.execute(
            "INSERT INTO commitments(claim_id, title, hours, week) VALUES(?, ?, ?, ?)",
            (row["id"], ask[:120], actions.hours_for(category, "medium"), scoring.week_key(decided_at)),
        )
        conn.commit()
    return int(cur.lastrowid or 0)


def main() -> None:
    wipe()
    db.init_db()
    conn = db.connect()
    now = db.utcnow()

    for key, value in SETTINGS.items():
        db.set_setting(conn, key, value)

    people: dict[str, object] = {}
    for person in HISTORY:
        people[person["name"]] = claimants.upsert_claimant(
            conn,
            name=person["name"],
            email=person["email"],
            relationship=person["relationship"],
            notes=person["notes"],
        )

    timeline: list[tuple[datetime, str, str, str, str]] = []
    for person in HISTORY:
        for category, ask, days_ago, outcome in person["claims"]:
            when = this_week_stamp(now) if person["name"] == "Bisi Adeleke" else now - timedelta(days=days_ago)
            timeline.append((when, person["name"], category, ask, outcome))
    timeline.sort(key=lambda item: item[0])
    for when, name, category, ask, outcome in timeline:
        insert_history(conn, people[name], category, ask, when, outcome)

    # A standing block of work that is already on this week's calendar.
    conn.execute(
        "INSERT INTO commitments(claim_id, title, hours, week) VALUES(NULL, ?, ?, ?)",
        ("Two client calls and the invoice run", 4.0, scoring.week_key(now)),
    )
    conn.commit()

    bisi = claimants.upsert_claimant(
        conn,
        name="Bisi Adeleke",
        email="bisi@northwind.example",
        relationship="team",
        notes="Runs support. Never asks twice.",
    )
    bisi_claim = from_manual(
        {
            "name": "Bisi Adeleke",
            "text": THIS_WEEK["ask"],
            "source": "email",
            "email": bisi["email"],
            "category": THIS_WEEK["category"],
            "stake": THIS_WEEK["stake"],
        }
    )
    bisi_result = actions.ingest(conn, bisi_claim, refine=False)

    held = []
    for name, text in PENDING:
        claim = from_manual({"name": name, "text": text, "source": "email", "email": people[name]["email"]})
        result = actions.ingest(conn, claim, refine=False)
        held.append(result)

    state = actions.week(conn)
    print(f"Last Slice seeded into {db.data_dir()}")
    print(
        f"week {state['week']}: {state['slices_left']} of {state['slices_per_week']} slices left, "
        f"{state['hours_committed']}h committed of {state['capacity_hours']}h"
    )
    print("")

    rows = conn.execute(
        "SELECT c.score, c.verdict, c.category, c.status, cl.display_name, cl.relationship "
        "FROM claims c JOIN claimants cl ON cl.id = c.claimant_id "
        "WHERE c.status = 'held' ORDER BY c.score DESC"
    ).fetchall()
    for row in rows:
        print(
            f"  {row['score']:5.1f}  {row['verdict']:<10}  {row['category']:<8}  "
            f"{row['display_name']:<16}  {row['relationship']}"
        )
    print("")
    print(f"  Bisi (this week, auto): {bisi_result['status']} - {bisi_result['delivery']}")
    stats = actions.stats(conn)
    print(f"  ledger rows: {stats['ledger']}   claimants: {stats['claimants']}   claims: {stats['claims']}")
    conn.close()


if __name__ == "__main__":
    main()
