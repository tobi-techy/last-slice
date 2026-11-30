"""Every test gets its own database and no connectors.

Nothing here talks to the network. If a test needs an outside door, it asserts
that the door was *not* opened, which is the behaviour that matters when the
Sprite has no keys configured.
"""

from __future__ import annotations

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import connectors, db, inbox  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch, tmp_path):
    monkeypatch.setenv("LAST_SLICE_DATA", str(tmp_path / "data"))
    for name in (
        "LAST_SLICE_TOKEN",
        "SPRITE_CONNECTORS",
        "SPRITE_GATEWAY_BASE",
        "LAST_SLICE_SIGNOFF",
        "LAST_SLICE_MODEL",
        "LAST_SLICE_EMAIL_FROM",
        "LAST_SLICE_EMAIL_INBOX",
        "OPENROUTER_API_KEY",
        "OPENROUTER_MODEL",
        "PINECONE_API_KEY",
        "PINECONE_HOST",
        "PINECONE_INDEX",
        "LLMAPI_BASE_URL",
        "LLMAPI_API_KEY",
        "LLM_API_KEY",
        "LAST_SLICE_CHEAP_MODEL",
        "INKBOX_BASE_URL",
        "INKBOX_API_KEY",
        "INKBOX_AGENT_ID",
        "INKBOX_MAILBOX",
        "INKBOX_OWN_NUMBERS",
        "LAST_SLICE_PUBLIC_URL",
        "COMPOSIO_BASE_URL",
        "COMPOSIO_CONNECTED_ACCOUNT_ID",
        "COMPOSIO_USER_ID",
        "INBOX_QUERY",
        "INBOX_POLL_SECONDS",
        "INBOX_OWN_ADDRESSES",
    ):
        monkeypatch.delenv(name, raising=False)
    connectors.reset_cache()
    inbox.reset()
    db.init_db()

    # A neutral baseline: nothing is pre-approved, so a human decides every claim
    # unless a test opts into the auto-grant path on purpose.
    connection = db.connect()
    try:
        db.set_setting(connection, "thanksgiving_mode", "0")
        db.set_setting(connection, "auto_send", "0")
        db.set_setting(connection, "preapproved_categories", "")
        db.set_setting(connection, "weekly_slices", "3")
        db.set_setting(connection, "weekly_capacity_hours", "12")
    finally:
        connection.close()
    yield
    connectors.reset_cache()
    inbox.reset()


@pytest.fixture()
def conn():
    connection = db.connect()
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from app.main import app as fastapi_app

    with TestClient(fastapi_app) as test_client:
        yield test_client


def add_history(conn, claimant_id: int, statuses: list[str]) -> None:
    """Write decided claims straight into the table, newest last."""
    for index, status in enumerate(statuses):
        conn.execute(
            "INSERT INTO claims(claimant_id, source, raw_text, ask_summary, category, stake, "
            "score, verdict, status, public_label, created_at, decided_at) "
            "VALUES(?, 'manual', 'history', 'history', 'favor', 'medium', 50.0, "
            "'borderline', ?, 'X (01)', ?, ?)",
            (
                claimant_id,
                status,
                db.now_iso(),
                db.now_iso(),
            ),
        )
    conn.commit()
