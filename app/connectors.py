"""Every outside action, through a Sprites connector or a direct key.

Last Slice runs *on* a Sprite, and a Sprite talks to the world through the
gateway at https://api.sprites.dev/v1/gateway/<provider>/<connection>/<path>.
There is no key in this process: the gateway knows which Sprite is calling,
which is the whole reason to put an agent on a Sprite instead of a laptop.

Connectors are named in one environment variable so nothing secret lands in a
file:

    SPRITE_CONNECTORS='{"openrouter":"conn_abc","github":"conn_ghi"}'

Two providers can also be wired directly, for the case where the key is simpler
than the connector: OPENROUTER_API_KEY/OPENROUTER_MODEL and
PINECONE_API_KEY/PINECONE_HOST. A direct key wins when both are present.

Everything here fails closed: if nothing is wired, or the call errors, the
function returns None/False and the deterministic path keeps working. No feature
in Last Slice requires an API key.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import httpx

log = logging.getLogger("lastslice.connectors")

DEFAULT_GATEWAY = "https://api.sprites.dev/v1/gateway"
DEFAULT_MODEL = "openai/gpt-4o-mini"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
PINECONE_NAMESPACE = "claims"
TIMEOUT = httpx.Timeout(15.0, connect=5.0)

_PROVIDERS = ("openrouter", "agentmail", "resend", "github", "slack", "pinecone", "box", "ollama")
_cache: dict[str, Any] | None = None


def gateway_base() -> str:
    return os.environ.get("SPRITE_GATEWAY_BASE", DEFAULT_GATEWAY).rstrip("/")


def _raw() -> dict[str, Any]:
    global _cache
    if _cache is None:
        blob = os.environ.get("SPRITE_CONNECTORS", "").strip()
        try:
            parsed = json.loads(blob) if blob else {}
        except json.JSONDecodeError:
            log.warning("SPRITE_CONNECTORS is not valid JSON; running with no connectors")
            parsed = {}
        _cache = parsed if isinstance(parsed, dict) else {}
    return _cache


def reset_cache() -> None:
    """Tests and the deploy flip env vars; the cache has to follow."""
    global _cache
    _cache = None


def config(provider: str) -> dict[str, Any]:
    entry = _raw().get(provider)
    if entry is None:
        return {}
    if isinstance(entry, str):
        return {"connection_id": entry}
    if isinstance(entry, dict):
        return dict(entry)
    return {}


def configured(provider: str) -> bool:
    return bool(config(provider).get("connection_id"))


def connection_id(provider: str) -> str:
    return str(config(provider).get("connection_id") or "")


def gateway_url(provider: str, path: str) -> str:
    connection = connection_id(provider)
    return f"{gateway_base()}/{provider}/{connection}/{path.lstrip('/')}"


def _http(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    *,
    timeout: float | None = None,
) -> dict[str, Any] | None:
    """One request. Returns decoded JSON, {} for an empty 2xx, or None.

    The single place Last Slice touches the network, so tests can stand in for
    every provider by patching this one function.
    """
    try:
        with httpx.Client(timeout=timeout or TIMEOUT) as client:
            response = client.request(method.upper(), url, json=payload, headers=headers or {})
    except httpx.HTTPError as exc:
        log.warning("%s %s failed: %s", method.upper(), url.split("?")[0], exc)
        return None
    if response.status_code >= 400:
        log.warning("%s returned %s: %s", url.split("?")[0], response.status_code, response.text[:200])
        return None
    if not response.content:
        return {}
    try:
        decoded = response.json()
    except ValueError:
        return {"text": response.text}
    return decoded if isinstance(decoded, dict) else {"value": decoded}


def call(
    provider: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float | None = None,
) -> dict[str, Any] | None:
    """One gateway request. Returns decoded JSON, {} for an empty 2xx, or None."""
    if not configured(provider):
        log.debug("connector %s is not configured", provider)
        return None
    return _http(method, gateway_url(provider, path), payload, timeout=timeout)


def openrouter_key() -> str:
    return os.environ.get("OPENROUTER_API_KEY", "").strip()


def pinecone_key() -> str:
    return os.environ.get("PINECONE_API_KEY", "").strip()


def pinecone_host() -> str:
    host = os.environ.get("PINECONE_HOST", "").strip().rstrip("/")
    if not host:
        return ""
    return host if host.startswith("http") else f"https://{host}"


def openrouter_model() -> str:
    for value in (
        os.environ.get("OPENROUTER_MODEL"),
        config("openrouter").get("model"),
        os.environ.get("LAST_SLICE_MODEL"),
        DEFAULT_MODEL,
    ):
        if value and str(value).strip():
            return str(value).strip()
    return DEFAULT_MODEL


def openrouter_wired() -> bool:
    return bool(openrouter_key()) or configured("openrouter")


def pinecone_wired() -> bool:
    return bool(pinecone_key() and pinecone_host()) or configured("pinecone")


def openrouter_complete(system: str, prompt: str, max_tokens: int = 220) -> str | None:
    """Wording only. The verdict is already decided by the time this is called."""
    body = {
        "model": openrouter_model(),
        "max_tokens": max_tokens,
        "temperature": 0.4,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
    }
    key = openrouter_key()
    if key:
        result = _http("POST", OPENROUTER_URL, body, {"Authorization": f"Bearer {key}"})
    else:
        result = call("openrouter", "POST", "chat/completions", body)
    if not result:
        return None
    choices = result.get("choices") or []
    if not isinstance(choices, list) or not choices:
        return None
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = (message or {}).get("content")
    return content.strip() if isinstance(content, str) and content.strip() else None


def send_email(to: str, subject: str, text: str) -> bool:
    """Deliver a drafted reply. AgentMail first, Resend as the second door.

    Both need a connector the deployed Sprite may not have; when neither is
    wired this returns False and the reply is recorded as held, not sent.
    """
    if not to or "@" not in to:
        return False
    sender = os.environ.get("LAST_SLICE_EMAIL_FROM", "").strip()

    if configured("agentmail"):
        inbox = str(config("agentmail").get("inbox") or os.environ.get("LAST_SLICE_EMAIL_INBOX") or sender)
        if inbox:
            body: dict[str, Any] = {"to": to, "subject": subject, "text": text}
            if sender:
                body["from"] = sender
            sent = call("agentmail", "POST", f"v0/inboxes/{inbox}/messages/send", body)
            if sent is not None:
                return True

    if configured("resend"):
        body = {"to": [to], "subject": subject, "text": text}
        if sender:
            body["from"] = sender
        sent = call("resend", "POST", "emails", body)
        if sent is not None:
            return True

    return False


def github_label(repo: str, number: int | str, label: str) -> bool:
    if not (repo and number):
        return False
    return call("github", "POST", f"repos/{repo}/issues/{number}/labels", {"labels": [label]}) is not None


def github_comment(repo: str, number: int | str, body: str) -> bool:
    if not (repo and number and body):
        return False
    return call("github", "POST", f"repos/{repo}/issues/{number}/comments", {"body": body}) is not None


def slack_message(channel: str, text: str) -> bool:
    if not (channel and text):
        return False
    return call("slack", "POST", "chat.postMessage", {"channel": channel, "text": text}) is not None


def pinecone_upsert_texts(records: list[dict[str, Any]]) -> bool:
    """Write records with Pinecone's own embedding model; we never ship vectors.

    Each record is {"_id": "claimant-3", "text": "<summary>", ...metadata}.
    """
    if not records:
        return False
    host = pinecone_host()
    key = pinecone_key()
    if host and key:
        url = f"{host}/records/namespaces/{PINECONE_NAMESPACE}/upsert"
        result = _http("POST", url, {"records": records}, {"Api-Key": key})
        return result is not None
    if not configured("pinecone"):
        return False
    return (
        call(
            "pinecone",
            "POST",
            f"records/namespaces/{PINECONE_NAMESPACE}/upsert",
            {"records": records},
        )
        is not None
    )


def pinecone_search_text(text: str, top_k: int = 3) -> list[dict[str, Any]]:
    """Nearest records to a piece of text. [] when nothing is wired or reachable."""
    if not text.strip():
        return []
    body = {"inputs": {"text": text}, "top_k": top_k}
    host = pinecone_host()
    key = pinecone_key()
    if host and key:
        url = f"{host}/records/namespaces/{PINECONE_NAMESPACE}/search"
        result = _http("POST", url, body, {"Api-Key": key})
    elif configured("pinecone"):
        result = call("pinecone", "POST", f"records/namespaces/{PINECONE_NAMESPACE}/search", body)
    else:
        return []
    if not result:
        return []
    hits = (result.get("result") or {}).get("hits") if isinstance(result.get("result"), dict) else None
    if not isinstance(hits, list):
        hits = result.get("hits") if isinstance(result.get("hits"), list) else []
    return [hit for hit in hits if isinstance(hit, dict)]


def status() -> dict[str, bool]:
    """What the desk and /healthz show. True means 'this door is wired'."""
    doors = {provider: configured(provider) for provider in _PROVIDERS}
    doors["openrouter"] = openrouter_wired()
    doors["pinecone"] = pinecone_wired()
    return doors
