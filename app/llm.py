"""The optional brain: an OpenAI-compatible gateway, on two tiers.

Everything here returns None when no key is wired or the call fails. The
deterministic score and the template voice are the tested default; a model only
ever sharpens what they already decided, so a dead gateway costs one log line
and nothing else.

Two tiers, because they are asked for different work:

* the main model words the replies and the one-sentence ledger reason,
* the cheap model reads the ask and reports category, stakes, and upside.

The cheap tier is a reasoning model, which spends its budget thinking before it
answers. That is worth it when the answer is JSON nobody reads: those callers get
room to finish, and read the reasoning channel when the content channel is empty.
Anything a person will read is the other way round. It asks for reasoning off,
because a thinking model that is allowed to think spends its budget doing that and
hands back an empty or half-written answer, and it reads the content channel only,
because the scratchpad is where a model talks to itself ("we need answer in first
person…") and that must never reach somebody's phone.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import httpx

from .scoring import CATEGORY_UPSIDE, STAKES

log = logging.getLogger("lastslice.llm")

DEFAULT_BASE = "https://api.llmapi.ai/v1"
DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_CHEAP_MODEL = "deepseek-v4.1-flash-1017"
TIMEOUT = 20.0
ATTEMPTS = 2
CHEAP_MAX_TOKENS = 400

_ASSESS_SYSTEM = (
    "You classify one request sent to a busy person. Reply with JSON only, no prose: "
    '{"category": "<one of %s>", "stake": "<low|medium|high>", "upside": <0.0-1.0>}. '
    "Upside is how much the person asking stands to gain, not how much they want it."
) % ", ".join(sorted(CATEGORY_UPSIDE))

_CLASSIFY_SYSTEM = (
    "You read one message sent to a busy person and decide what it is. Reply with JSON "
    'only, no prose: {"kind": "chat"} or {"kind": "ask"}. A message is an ask when it '
    "wants a yes or a no, a slot on their calendar, money, work, an opinion, or anything "
    "they would have to stop and decide about. Greetings, thanks, congratulations, "
    "quick confirmations and small talk are chat. If you cannot tell, answer ask."
)


def base_url() -> str:
    return (os.environ.get("LLMAPI_BASE_URL") or DEFAULT_BASE).rstrip("/")


def api_key() -> str:
    return (os.environ.get("LLMAPI_API_KEY") or os.environ.get("LLM_API_KEY") or "").strip()


def gateway_mode() -> bool:
    """A Sprites Custom API connector: the Sprite identifies itself, so no key."""
    return "/v1/gateway/" in base_url()


def wired() -> bool:
    return bool(api_key()) or gateway_mode()


def chat_url() -> str:
    base = base_url()
    if gateway_mode() and not base.endswith("/v1"):
        return f"{base}/v1/chat/completions"
    return f"{base}/chat/completions"


def headers() -> dict[str, str]:
    """A gateway call carries no credential; a direct call carries the key."""
    return {} if gateway_mode() else {"Authorization": f"Bearer {api_key()}"}


_announced = False


def mode() -> str:
    """Which door is open, in words a deploy can read back over HTTP."""
    if gateway_mode():
        return "gateway (connector, no key)"
    if api_key():
        return "direct key"
    return "unwired (deterministic path)"


def announce() -> str:
    """Say once, at startup, which door is open, so a deploy can prove it."""
    global _announced
    line = f"llm: {mode()}, base {base_url()}"
    if not _announced:
        _announced = True
        log.info("%s", line)
    return line


def model() -> str:
    return (os.environ.get("LAST_SLICE_MODEL") or DEFAULT_MODEL).strip() or DEFAULT_MODEL


def cheap_model() -> str:
    return (os.environ.get("LAST_SLICE_CHEAP_MODEL") or DEFAULT_CHEAP_MODEL).strip() or DEFAULT_CHEAP_MODEL


def _http(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    *,
    timeout: float | None = None,
) -> dict[str, Any] | None:
    """The single network seam, so a test can stand in for the gateway."""
    try:
        with httpx.Client(timeout=timeout or TIMEOUT) as client:
            response = client.request(method.upper(), url, json=payload, headers=headers or {})
    except httpx.HTTPError as exc:
        log.info("llm: %s failed: %s", url, exc)
        return None
    if response.status_code >= 400:
        log.info("llm: %s returned %s: %s", url, response.status_code, response.text[:160])
        return None
    if not response.content:
        return {}
    try:
        decoded = response.json()
    except ValueError:
        return None
    return decoded if isinstance(decoded, dict) else None


def _message(result: dict[str, Any] | None) -> dict[str, Any] | None:
    if not result:
        return None
    choices = result.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    message = choices[0].get("message")
    return message if isinstance(message, dict) else None


def _field(message: dict[str, Any] | None, *names: str) -> str | None:
    if not message:
        return None
    for field in names:
        value = message.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _content(result: dict[str, Any] | None) -> str | None:
    """The answer itself, and nothing else.

    Empty content is empty. A caller that writes to a person gets None and falls
    back to the template, because the reasoning channel is not an answer.
    """
    return _field(_message(result), "content")


def _scratchpad(result: dict[str, Any] | None) -> str | None:
    """The answer, or the model's thinking when it spent the content budget doing that.

    Only for callers that parse JSON out of it: a classifier that reasons its way to
    ``{"kind": "chat"}`` has still answered.
    """
    return _field(_message(result), "content", "reasoning_content", "reasoning")


def complete(
    system: str,
    prompt: str,
    *,
    tier: str = "main",
    max_tokens: int = 220,
    temperature: float = 0.7,
    timeout: float = TIMEOUT,
    attempts: int = ATTEMPTS,
    scratchpad: bool = True,
) -> str | None:
    """One completion, one retry, then silence.

    ``timeout`` and ``attempts`` are for callers that cannot afford the full retry
    window, such as an aside that may simply be skipped.

    ``scratchpad`` is the whole difference between a call whose answer somebody reads
    and one whose answer is parsed. Off, only the content channel counts, so silence
    is silence rather than the model's notes to itself, and the cheap tier is also
    asked to skip reasoning, because that Tier is the one that thinks its budget away.
    The main tier is not sent the field: it has no "none", and a provider that rejects
    the value would cost the reply rather than sharpen it.
    """
    if not wired():
        return None
    body = {
        "model": cheap_model() if tier == "cheap" else model(),
        "max_tokens": max_tokens,
        "temperature": temperature,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
    }
    if not scratchpad and tier == "cheap":
        body["reasoning_effort"] = "none"
    read = _scratchpad if scratchpad else _content
    for attempt in range(1, max(1, attempts) + 1):
        answer = read(_http("POST", chat_url(), body, headers(), timeout=timeout))
        if answer:
            return answer
        log.info("llm: %s tier came back empty (attempt %s/%s)", tier, attempt, attempts)
    return None


def _parsed(text: str | None) -> dict[str, Any] | None:
    if not text:
        return None
    body = text.strip()
    if body.startswith("```"):
        body = body.strip("`")
        if body.lower().startswith("json"):
            body = body[4:]
    start, end = body.find("{"), body.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        decoded = json.loads(body[start : end + 1])
    except ValueError:
        return None
    return decoded if isinstance(decoded, dict) else None


def assess(text: str, subject: str = "") -> dict[str, Any] | None:
    """Cheap tier: category, stakes, and how much the ask is actually worth.

    Returns only values the deterministic scorer already understands, or None.
    """
    if not wired() or not (text or subject):
        return None
    prompt = f"Subject: {subject}\n\nMessage:\n{text}"[:4000]
    raw = _parsed(complete(_ASSESS_SYSTEM, prompt, tier="cheap", max_tokens=CHEAP_MAX_TOKENS, temperature=0.2))
    if not raw:
        return None
    category = str(raw.get("category") or "").strip().lower()
    stake = str(raw.get("stake") or "").strip().lower()
    if category not in CATEGORY_UPSIDE:
        log.info("llm: dropped unknown category %r", category[:40])
        return None
    if stake not in STAKES:
        stake = "medium"
    verdict: dict[str, Any] = {"category": category, "stake": stake}
    try:
        upside = float(raw.get("upside"))
    except (TypeError, ValueError):
        upside = None
    if upside is not None:
        verdict["upside"] = max(0.0, min(1.0, upside))
    return verdict


def classify(text: str, subject: str = "") -> str | None:
    """Cheap tier: is this somebody talking, or somebody asking for something?

    Returns ``"chat"`` or ``"ask"``, and None whenever the model is silent or
    unsure. None is the answer that keeps the door shut: the caller treats it as
    an ask, so an unreadable message is still held for a person to decide.
    """
    if not wired() or not (text or subject):
        return None
    prompt = f"Subject: {subject}\n\nMessage:\n{text}"[:4000]
    raw = _parsed(complete(_CLASSIFY_SYSTEM, prompt, tier="cheap", max_tokens=CHEAP_MAX_TOKENS, temperature=0.0))
    kind = str((raw or {}).get("kind") or "").strip().lower()
    if kind not in ("chat", "ask"):
        if kind:
            log.info("llm: dropped unknown message kind %r", kind[:40])
        return None
    return kind
