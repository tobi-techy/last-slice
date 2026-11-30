"""The app, over HTTP: the doors, the desk, and the public ledger."""

from __future__ import annotations

import json

import pytest

from app import actions, db, intake

NAMES = ["Ngozi Omotade", "Tunde Bakare", "Kola Martins"]
EMAILS = ["ngozi@omotade.family", "tunde@bakare.dev", "kola@recruitco.io"]
BODIES = [
    "Dinner on Sunday? I can bring the jollof if you bring the wine.",
    "The deploy script dies on the second run — can you look before Friday? It is urgent.",
    "I have a role you would be perfect for. Fifteen minutes, whenever suits.",
]


def file_claims(conn):
    relationships = ["family", "cofounder", "recruiter"]
    ids = []
    for name, email, body, relationship in zip(NAMES, EMAILS, BODIES, relationships):
        claim = intake.from_manual({"name": name, "email": email, "text": body, "relationship": relationship})
        ids.append(actions.ingest(conn, claim, refine=False)["claim_id"])
    return ids


def test_ledger_is_anonymous(client, conn):
    for claim_id in file_claims(conn):
        actions.decide(conn, claim_id, "send")

    payload = client.get("/ledger.json")
    assert payload.status_code == 200
    body = payload.text
    entries = payload.json()["entries"]
    assert len(entries) == 3

    page = client.get("/")
    assert page.status_code == 200
    html = page.text

    leaks = NAMES + EMAILS + ["jollof", "deploy script dies", "fifteen minutes", "omotade", "bakare", "recruitco"]
    for fragment in leaks:
        assert fragment.lower() not in body.lower()
        assert fragment.lower() not in html.lower()

    for row in entries:
        assert set(row) == {"id", "public_label", "verdict", "score", "reason", "created_at"}
        assert row["verdict"] in ("grant", "deny")
        assert row["public_label"].startswith(("FAMILY", "THE CO-FOUNDER", "A RECRUITER", "A TEAMMATE"))
        assert "@" not in row["reason"]
        assert "tobi" not in row["reason"].lower()


def test_ledger_pseudonyms_are_stable_and_counted(client, conn):
    from app import claimants

    first = claimants.upsert_claimant(conn, name="Ngozi Omotade", relationship="family")
    label = actions.public_label_for(first)
    assert label == f"FAMILY ({first['id']:02d})"
    conn.execute(
        "INSERT INTO claims(claimant_id, source, raw_text, ask_summary, category, stake, score, "
        "verdict, status, public_label, created_at, decided_at) VALUES(?, 'manual', 'x', 'x', "
        "'favor', 'medium', 80.0, 'grant', 'sent', ?, ?, ?)",
        (first["id"], label, db.now_iso(), db.now_iso()),
    )
    conn.commit()
    actions.ingest(conn, intake.from_manual({"name": "Ngozi Omotade", "text": "Same person, new ask."}))
    row = conn.execute("SELECT public_label FROM claims ORDER BY id DESC LIMIT 1").fetchone()
    assert row["public_label"] == label


def test_held_claims_stay_out_of_the_ledger(client, conn):
    file_claims(conn)
    payload = client.get("/ledger.json").json()
    assert payload["entries"] == []
    assert payload["stats"]["held"] == 3
    desk = client.get("/desk")
    assert desk.status_code == 200
    assert "Ngozi Omotade" in desk.text


def test_intake_doors_are_open_when_no_token_is_set(client):
    response = client.post("/api/intake/manual", json={"name": "Dara Adeyemi", "text": "intro please"})
    assert response.status_code == 200
    assert response.json()["ok"] is True


def test_intake_doors_require_the_token_when_it_is_set(client, monkeypatch):
    monkeypatch.setenv("LAST_SLICE_TOKEN", "s3cret")
    body = {"name": "Dara Adeyemi", "text": "intro please"}

    assert client.post("/api/intake/manual", json=body).status_code == 401
    assert client.post("/api/intake/manual", json=body, headers={"X-Last-Slice-Token": "wrong"}).status_code == 401
    assert client.post("/api/intake/manual", json=body, headers={"X-Last-Slice-Token": "s3cret"}).status_code == 200
    assert client.post("/api/intake/manual?token=s3cret", json=body).status_code == 200

    assert client.get("/desk").status_code == 200
    assert client.get("/").status_code == 200


def test_slack_url_verification_answers_before_the_guard(client, monkeypatch):
    monkeypatch.setenv("LAST_SLICE_TOKEN", "s3cret")
    response = client.post("/api/intake/slack", json={"type": "url_verification", "challenge": "chal-1"})
    assert response.status_code == 200
    assert response.json() == {"challenge": "chal-1"}


def test_healthz_reports_state(client, conn):
    file_claims(conn)
    payload = client.get("/healthz").json()
    assert payload["ok"] is True
    assert payload["stats"]["claimants"] == 3
    assert payload["stats"]["held"] == 3
    assert payload["week"]["slices_per_week"] == 3
    assert set(payload["connectors"]) >= {"openrouter", "agentmail", "github"}
    assert payload["thanksgiving"] is False


def test_the_whole_loop_over_http(client, conn):
    filed = client.post(
        "/api/intake/manual",
        json={"name": "Bisi Adeleke", "text": "Could you review the pricing page copy?", "relationship": "team"},
    )
    assert filed.status_code == 200
    claim_id = filed.json()["claim_id"]
    assert filed.json()["status"] == "held"

    granted = client.post(f"/desk/decide/{claim_id}", data={"action": "send", "reply": ""}, follow_redirects=False)
    assert granted.status_code == 303
    assert granted.headers["location"] == "/desk"

    entries = client.get("/ledger.json").json()["entries"]
    assert len(entries) == 1
    assert entries[0]["verdict"] == "grant"

    row = conn.execute("SELECT status, decided_by, draft_reply FROM claims WHERE id = ?", (claim_id,)).fetchone()
    assert row["status"] == "sent"
    assert row["decided_by"] == "you"
    assert row["draft_reply"].strip()

    commitments = conn.execute("SELECT COUNT(*) AS n FROM commitments").fetchone()["n"]
    assert commitments == 1


def test_a_preapproved_category_is_granted_without_a_human(client, conn):
    db.set_setting(conn, "preapproved_categories", "review")
    filed = client.post(
        "/api/intake/manual",
        json={"name": "Ngozi Omotade", "text": "Could you review the deck?", "relationship": "family"},
    ).json()
    assert filed["status"] == "auto_granted"
    assert filed["delivery"].startswith("held:")
    assert client.get("/ledger.json").json()["entries"][0]["verdict"] == "grant"


def test_auto_send_refuses_without_a_human(client, conn):
    """With the week's single slice spent, the next claim scores below the deny line."""
    db.set_setting(conn, "weekly_slices", "1")
    db.set_setting(conn, "auto_send", "1")

    first = client.post(
        "/api/intake/manual",
        json={"name": "Ngozi Omotade", "text": "Could you review the deck?", "relationship": "family"},
    ).json()["claim_id"]
    client.post(f"/desk/decide/{first}", data={"action": "send"}, follow_redirects=False)

    filed = client.post(
        "/api/intake/manual",
        json={"name": "Kola Martins", "text": "Fifteen minutes on a call?", "relationship": "recruiter"},
    ).json()
    assert filed["verdict"] == "deny"
    assert filed["status"] == "denied"

    entries = client.get("/ledger.json").json()["entries"]
    assert [entry["verdict"] for entry in entries] == ["deny", "grant"]


def test_a_reply_nothing_could_carry_is_recorded_as_held(client, conn):
    claim_id = client.post(
        "/api/intake/manual",
        json={"name": "Tunde Bakare", "text": "Can you look at the deploy script?", "relationship": "work"},
    ).json()["claim_id"]

    client.post(f"/desk/decide/{claim_id}", data={"action": "send"}, follow_redirects=False)

    row = conn.execute("SELECT status, delivery FROM claims WHERE id = ?", (claim_id,)).fetchone()
    assert row["status"] == "sent"
    assert row["delivery"].startswith("held:")
    assert "reply held" in client.get("/desk").text


def test_decide_is_idempotent(client, conn):
    claim_id = file_claims(conn)[0]
    assert actions.decide(conn, claim_id, "send")["claim"]["status"] == "sent"
    again = actions.decide(conn, claim_id, "refuse")
    assert again["already"] is True
    ledger_rows = conn.execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()["n"]
    assert ledger_rows == 1


def test_decide_rejects_an_unknown_action(conn):
    claim_id = file_claims(conn)[0]
    with pytest.raises(ValueError):
        actions.decide(conn, claim_id, "maybe")


def test_refusal_publishes_a_deny_row(client, conn):
    claim_id = file_claims(conn)[2]
    actions.decide(conn, claim_id, "refuse")
    entries = client.get("/ledger.json").json()["entries"]
    assert [entry["verdict"] for entry in entries] == ["deny"]
    assert entries[0]["public_label"].startswith("A RECRUITER")


def test_relationship_change_rescores_held_claims(client, conn):
    claim = intake.from_manual({"name": "Kola Martins", "text": "Fifteen minutes on a call?", "relationship": "recruiter"})
    ingested = actions.ingest(conn, claim, refine=False)
    before = ingested["evaluation"]["score"]

    changed = actions.set_relationship(conn, ingested["claimant"]["id"], "key_customer")
    assert changed["rescored"] == 1

    row = conn.execute("SELECT score FROM claims WHERE id = ?", (ingested["claim_id"],)).fetchone()
    assert row["score"] > before


def test_thanksgiving_mode_changes_the_ledger_note(client, conn):
    page = client.get("/")
    assert "One slice at a time" in page.text

    response = client.post(
        "/desk/settings",
        data={
            "thanksgiving_mode": "1",
            "auto_send": "0",
            "weekly_slices": "3",
            "weekly_capacity_hours": "12",
            "preapproved_categories": "review",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    holiday = client.get("/").text
    assert "One slice at a time" not in holiday
    assert client.get("/ledger.json").json()["thanksgiving"] is True

    claim_id = file_claims(conn)[0]
    actions.decide(conn, claim_id, "send")
    reason = client.get("/ledger.json").json()["entries"][0]["reason"]
    assert reason


def test_add_form_files_a_claim(client, conn):
    response = client.post(
        "/desk/add",
        data={"name": "Chidi Obi", "text": "Review the API doc, no rush.", "relationship": "colleague", "category": "review"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    row = conn.execute("SELECT category, stake, status FROM claims ORDER BY id DESC LIMIT 1").fetchone()
    assert row["category"] == "review"
    assert row["stake"] == "low"
    assert row["status"] in ("held", "sent", "auto_granted")


def test_state_survives_a_new_process(client, conn):
    """The disk is the memory: a second app start reads the same file."""
    claim_id = file_claims(conn)[0]
    actions.decide(conn, claim_id, "send")
    conn.close()

    from app import db as fresh_db

    reopened = fresh_db.connect()
    try:
        assert reopened.execute("SELECT COUNT(*) AS n FROM ledger_entries").fetchone()["n"] == 1
        assert reopened.execute("SELECT COUNT(*) AS n FROM claimants").fetchone()["n"] == 3
    finally:
        reopened.close()
    assert json.dumps(client.get("/healthz").json()["stats"]) != "{}"


def test_an_inbox_claim_shows_no_sender_and_no_neighbours(client, conn):
    from app import inbox

    # A claimant with plenty of history, so a neighbour line would have something to say.
    file_claims(conn)
    message = {
        "message_id": "19a7c4f10be2d999",
        "thread_id": "19a7c4f10be2d999",
        "name": "Dara Adeyemi",
        "email": "dara@quiet.example",
        "subject": "Could you introduce me to a recruiter?",
        "body": "I am looking for work in the same space and would value an introduction.",
        "received_at": db.now_iso(),
    }
    result = inbox.poll_once(conn, messages=[message])
    assert result["filed"] == 1

    claim_id = conn.execute("SELECT id FROM claims ORDER BY id DESC LIMIT 1").fetchone()["id"]
    view = actions.claim_view(conn, actions._get(conn, claim_id))
    assert view["neighbours"] == []
    assert view["agent"] is None

    actions.decide(conn, claim_id, "send")
    for path in ("/desk", "/ledger.json"):
        body = client.get(path).text.lower()
        for fragment in ("dara", "quiet.example", "introduce", "looking for work"):
            assert fragment not in body, f"{path} leaked {fragment!r}"
