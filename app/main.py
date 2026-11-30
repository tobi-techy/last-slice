"""The Sprite's one process: a desk, a ledger, six doors.

FastAPI on a single port, Jinja templates rendered on the server, one small CSS
file, and a few lines of JavaScript for the ledger's live rows. There is no build
step, because a demo that needs a build step is a demo that breaks on stage.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import actions, agents, claimants, connectors, db, inbox, inkbox, intake, llm, scoring, voice
from . import __version__

log = logging.getLogger("lastslice")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

BASE = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE / "templates"))


def _clock(value: Any) -> str:
    try:
        return db.parse_ts(str(value)).strftime("%H:%M")
    except Exception:
        return ""


def _day(value: Any) -> str:
    try:
        return db.parse_ts(str(value)).strftime("%a %d %b").upper()
    except Exception:
        return ""


def _when(value: Any) -> str:
    try:
        moment = db.parse_ts(str(value))
    except Exception:
        return ""
    today = db.utcnow().date()
    if moment.date() == today:
        return "TODAY " + moment.strftime("%H:%M")
    if moment.year == today.year:
        return moment.strftime("%d %b %H:%M").upper()
    return moment.strftime("%d %b %Y").upper()


templates.env.filters["clock"] = _clock
templates.env.filters["day"] = _day
templates.env.filters["when"] = _when


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    llm.announce()
    reader = inbox.start_poller()
    log.info("last slice ready at %s", db.db_path())
    try:
        yield
    finally:
        if reader is not None:
            reader.cancel()


app = FastAPI(title="Last Slice", version=__version__, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")


# ---------------------------------------------------------------- helpers


def _revealed(request: Request) -> bool:
    """Whether this request may see what the inbox reader read.

    The desk is public by design, so mail content is the one thing it will not
    render unless the caller presents the operator token. With no token set there
    is nothing to prove against, and the safe default wins: redacted.
    """
    expected = os.environ.get("LAST_SLICE_TOKEN", "").strip()
    if not expected:
        return False
    supplied = request.headers.get("X-Last-Slice-Token") or request.query_params.get("token") or ""
    return secrets.compare_digest(supplied, expected)


def _guard(request: Request) -> None:
    """Intake doors are guarded when a token is set. The desk never is."""
    expected = os.environ.get("LAST_SLICE_TOKEN", "").strip()
    if not expected:
        return
    supplied = request.headers.get("X-Last-Slice-Token") or request.query_params.get("token") or ""
    if not secrets.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="missing or wrong X-Last-Slice-Token")


async def _payload(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="body must be JSON")
    if not isinstance(decoded, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    return decoded


def _ingested(claim: intake.Claim) -> dict[str, Any]:
    conn = db.connect()
    try:
        return _record(conn, claim)
    finally:
        conn.close()


def _record(conn, claim: intake.Claim) -> dict[str, Any]:
    """One inbound message, whatever shape it took: a new ask, a chat, or a follow-up."""
    result = actions.ingest(conn, claim)
    row = result["claim"]
    body: dict[str, Any] = {
        "ok": True,
        "claim_id": result["claim_id"],
        "name": claim.name,
        "source": claim.source,
        "status": result["status"],
        "draft": row["draft_reply"],
        "delivery": result["delivery"],
    }
    if result.get("chat"):
        body["kind"] = "chat"
        return body
    if result.get("followup"):
        body["kind"] = "followup"
        body["subject"] = row["subject"]
        return body
    body.update(
        {
            "kind": "ask",
            "category": row["category"],
            "stake": row["stake"],
            "score": row["score"],
            "verdict": row["verdict"],
            "reason": row["reason"],
        }
    )
    return body


def _breakdown(factors: dict[str, Any]) -> list[dict[str, Any]]:
    """The four factors, as points, so the desk can show the arithmetic and not a magic number."""
    scarcity = float(factors.get("scarcity", 1.0) or 1.0)
    contributions = factors.get("contributions") or {}
    labels = {
        "relationship": f"{str(factors.get('relationship', 'stranger')).replace('_', ' ')} x{factors.get('rel_weight', 0)}",
        "history": f"{int(factors.get('grants', 0))} of {int(factors.get('decisions', 0))} granted, rate {factors.get('take_rate', 0)}",
        "upside": f"{factors.get('category', 'favor')} at {factors.get('stake', 'medium')} stakes",
        "capacity": f"{factors.get('hours_committed', 0)}h of {factors.get('capacity_hours', 0)}h committed",
    }
    titles = {
        "relationship": "Relationship",
        "history": "Their history",
        "upside": "What it is worth",
        "capacity": "Room this week",
    }
    rows = []
    for key in ("relationship", "history", "upside", "capacity"):
        points = round(float(contributions.get(key, 0)) * scarcity * 100, 1)
        rows.append(
            {
                "key": key,
                "title": titles[key],
                "detail": labels[key],
                "points": points,
                "width": round(min(100.0, points / 35.0 * 100.0), 1),
            }
        )
    return rows


def _settings_payload(conn) -> dict[str, Any]:
    return {
        "settings": db.all_settings(conn),
        "thanksgiving": db.setting_bool(conn, "thanksgiving_mode"),
        "auto_send": db.setting_bool(conn, "auto_send"),
        "preapproved": db.setting_list(conn, "preapproved_categories"),
        "chat_replies": db.setting_bool(conn, "chat_replies"),
        "voice": voice.pack_for(conn)["label"],
        "signoff": actions.signoff(),
    }


def _desk_context(conn, *, reveal: bool = False) -> dict[str, Any]:
    pending = _for_the_page(actions.pending(conn), reveal)
    for claim in pending:
        claim["breakdown"] = _breakdown(claim["factors"])
    return {
        "pending": pending,
        "recent": _for_the_page(actions.recent(conn), reveal),
        "stats": actions.stats(conn),
        "week": actions.week(conn),
        "connectors": {**connectors.status(), "imessage": inkbox.wired()},
        "inbox": inbox.panel(conn),
        "chats": _for_the_page(actions.chats(conn), reveal),
        "relationships": sorted(claimants.RELATIONSHIP_WEIGHTS),
        "version": __version__,
        **_settings_payload(conn),
    }


def _for_the_page(claims: list[dict[str, Any]], reveal: bool) -> list[dict[str, Any]]:
    """Mail read by the inbox reader leaves this process without its content."""
    if reveal:
        return claims
    return [inbox.redact(claim) if claim["source"] == "inbox" else claim for claim in claims]


# ---------------------------------------------------------------- public


@app.get("/", response_class=HTMLResponse)
def ledger_page(request: Request):
    conn = db.connect()
    try:
        entries = actions.ledger(conn, limit=80)
        context = {
            "request": request,
            "entries": entries,
            "stats": actions.stats(conn),
            "agents": agents.count(conn),
            "week": actions.week(conn),
            "version": __version__,
            "thanksgiving": db.setting_bool(conn, "thanksgiving_mode"),
            "note": voice.pack_for(conn)["ledger_note"],
            "top": entries[0]["id"] if entries else 0,
        }
        return templates.TemplateResponse(request, "ledger.html", context)
    finally:
        conn.close()


@app.get("/ledger.json")
def ledger_json(since: int = 0):
    conn = db.connect()
    try:
        entries = actions.ledger(conn, limit=80, since_id=since)
        return {
            "version": actions.ledger_version(conn),
            "entries": entries,
            "stats": actions.stats(conn),
            "agents": agents.count(conn),
            "week": actions.week(conn),
            "thanksgiving": db.setting_bool(conn, "thanksgiving_mode"),
        }
    finally:
        conn.close()


@app.get("/healthz")
def healthz():
    conn = db.connect()
    try:
        return {
            "ok": True,
            "version": __version__,
            "data": str(db.db_path()),
            "stats": actions.stats(conn),
            "agents": agents.count(conn),
            "week": actions.week(conn),
            "connectors": connectors.status(),
            "llm": llm.mode(),
            "imessage": {
                "door": "inkbox",
                "gateway": inkbox.gateway_mode(),
                "mode": inkbox.mode(),
                "identity": inkbox.agent_id(),
                "events_remembered": inkbox.seen_events(conn),
            },
            "email": {
                "door": "inkbox",
                "mailbox": inkbox.mailbox(),
                "wired": inkbox.mail_wired(),
                "chat_replies": db.setting_bool(conn, "chat_replies"),
            },
            "inbox": inbox.status(conn),
            "thanksgiving": db.setting_bool(conn, "thanksgiving_mode"),
        }
    finally:
        conn.close()


# ---------------------------------------------------------------- the desk


@app.get("/desk", response_class=HTMLResponse)
def desk(request: Request):
    conn = db.connect()
    try:
        context = {"request": request, **_desk_context(conn, reveal=_revealed(request))}
        return templates.TemplateResponse(request, "desk.html", context)
    finally:
        conn.close()


@app.post("/desk/decide/{claim_id}")
def desk_decide(claim_id: int, action: str = Form(...), reply: str = Form("")):
    conn = db.connect()
    try:
        actions.decide(conn, claim_id, action, actor="you", reply=reply)
        return RedirectResponse("/desk", status_code=303)
    finally:
        conn.close()


@app.post("/desk/relationship/{claimant_id}")
def desk_relationship(claimant_id: int, relationship: str = Form(...)):
    conn = db.connect()
    try:
        actions.set_relationship(conn, claimant_id, relationship)
        return RedirectResponse("/desk", status_code=303)
    finally:
        conn.close()


@app.post("/desk/add")
def desk_add(
    name: str = Form(...),
    text: str = Form(...),
    relationship: str = Form(""),
    category: str = Form(""),
):
    conn = db.connect()
    try:
        claim = intake.from_manual(
            {"name": name, "text": text, "relationship": relationship or None, "category": category}
        )
        actions.ingest(conn, claim)
        return RedirectResponse("/desk", status_code=303)
    finally:
        conn.close()


@app.post("/desk/settings")
def desk_settings(
    thanksgiving_mode: str = Form("0"),
    auto_send: str = Form("0"),
    chat_replies: str = Form("0"),
    weekly_slices: int = Form(3),
    weekly_capacity_hours: float = Form(12.0),
    preapproved_categories: str = Form(""),
):
    conn = db.connect()
    try:
        db.set_setting(conn, "thanksgiving_mode", "1" if thanksgiving_mode in ("1", "on", "true") else "0")
        db.set_setting(conn, "auto_send", "1" if auto_send in ("1", "on", "true") else "0")
        db.set_setting(conn, "chat_replies", "1" if chat_replies in ("1", "on", "true") else "0")
        db.set_setting(conn, "weekly_slices", max(1, int(weekly_slices)))
        db.set_setting(conn, "weekly_capacity_hours", max(0.5, float(weekly_capacity_hours)))
        db.set_setting(conn, "preapproved_categories", preapproved_categories.strip())
        return RedirectResponse("/desk", status_code=303)
    finally:
        conn.close()


# ---------------------------------------------------------------- the doors


@app.post("/api/intake/email")
async def intake_email(request: Request):
    _guard(request)
    claim = intake.from_email(await _payload(request))
    if claim is None:
        return {"ok": True, "ignored": "not a message.received event"}
    return _ingested(claim)


@app.post("/api/intake/slack")
async def intake_slack(request: Request):
    payload = await _payload(request)
    if intake.is_url_verification(payload):
        return {"challenge": payload.get("challenge")}
    _guard(request)
    claim = intake.from_slack(payload)
    if claim is None:
        return {"ok": True, "ignored": "not a message event"}
    return _ingested(claim)


@app.post("/api/intake/github")
async def intake_github(request: Request):
    _guard(request)
    claim = intake.from_github(await _payload(request))
    if claim is None:
        return {"ok": True, "ignored": "not an issue claim"}
    return _ingested(claim)


@app.post("/api/intake/manual")
async def intake_manual(request: Request):
    _guard(request)
    return _ingested(intake.from_manual(await _payload(request)))


@app.post("/api/webhooks/inkbox")
async def webhook_inkbox(request: Request):
    """Inkbox's callback for both of its channels. Unsigned, so the envelope id is the guard.

    One subscription, one URL, two event types: `imessage.received` files a text and
    `message.received` files mail. Anything else is acknowledged and dropped, because a
    provider that retries an event we answer with an error keeps retrying it.
    """
    payload = await _payload(request)
    envelope = str(payload.get("id") or "")
    event_type = str(payload.get("event_type") or "")
    conn = db.connect()
    try:
        if not inkbox.remember_event(conn, envelope, event_type):
            return {"ok": True, "ignored": "already handled", "envelope": envelope}
        if event_type == "message.received":
            claim = intake.from_email_inkbox(payload)
        elif event_type == "imessage.received":
            claim = intake.from_inkbox(payload)
        else:
            claim = None
        if claim is None:
            return {"ok": True, "ignored": f"not a message we file ({event_type or 'no event_type'})"}
        return _record(conn, claim)
    finally:
        conn.close()
