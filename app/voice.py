"""Two voices, both sendable.

``plain`` is short and unambiguous and never apologises for having limits.
``thanksgiving`` is the same agent at a dinner table for a week: folksy, a little
passive-aggressive, and back to normal when the flag flips.

Every draft leaves here under 90 words, because a refusal that needs a second
read is just another thing taking your time. Every public reason names the one
factor that decided it, so the ledger is an argument and not a mood.
"""

from __future__ import annotations

import logging
import sqlite3

from . import db

log = logging.getLogger("lastslice.voice")

MAX_WORDS = 90

CATEGORY_WORDS = {
    "money": "money",
    "intro": "an introduction",
    "review": "a review",
    "time": "an hour",
    "event": "a seat at something",
    "favor": "a favour",
    "work": "a piece of work",
    "support": "support",
}


def count_word(n: int) -> str:
    return {0: "never", 1: "once", 2: "twice"}.get(n, f"{n} times")


def _percent(factors: dict) -> int:
    return int(round(100 * float(factors.get("load", 0))))


def _left_phrase(factors: dict) -> str:
    left = int(factors.get("slices_left", 0))
    if left <= 0:
        return "there is nothing left this week"
    if left == 1:
        return "there is one slice left this week"
    return f"there are {left} slices left this week"


def _label(factors: dict) -> str:
    from . import claimants

    return claimants.public_label(factors.get("relationship", "stranger")).lower()


def _category(factors: dict) -> str:
    return CATEGORY_WORDS.get(factors.get("category", "favor"), "a favour")


def _record_phrase(factors: dict) -> str:
    if int(factors.get("decisions", 0)) <= 0:
        return "has nothing owed on either side of the ledger yet"
    return "has been turned down more often than served"


def _hours(factors: dict) -> str:
    committed = float(factors.get("hours_committed", 0) or 0)
    capacity = float(factors.get("capacity_hours", 0) or 0)
    return f"{committed:g} of {capacity:g} hours"


PLAIN = {
    "name": "plain",
    "label": "Plain",
    "reasons": {
        "deny": {
            "relationship": "{name} is {label} with nothing shared between you, and a first ask is not the one that takes the last slice.",
            "history": "{name} has had the last slice {times} this month, and the queue does not go to the same hand twice running.",
            "upside": "{name} is asking for {category}, which is the kind of ask that can wait for a quieter week.",
            "capacity": "{name} is asking in a week that is {load}% committed: {hours} already promised.",
        },
        "borderline": {
            "relationship": "{name} is close, because {label} is worth something, but it is a first ask in a week with {left}.",
            "history": "{name} has had the last slice {times} already, which is not a pattern yet and not nothing.",
            "upside": "{name} wants {category}, worth the hour and not the afternoon.",
            "capacity": "{name} fits only if nothing else lands this week: {hours} are already promised.",
        },
        "grant": {
            "relationship": "{name} is {label}, and that alone puts them ahead of this queue.",
            "history": "{name} {record}, so this one is bookkeeping rather than a favour.",
            "upside": "{name} is asking for {category} worth having, and worth the hour it costs.",
            "capacity": "{name} is asking while the week is still nearly empty: {hours} promised.",
        },
    },
    "drafts": {
        "deny": [
            "Hi {first},\n\nI'm going to pass on this. My week is already spoken for and I'd rather tell you no now than do it badly later. If it can wait until next week, ask me again and I'll give it a proper look.\n\n{signoff}",
            "Hi {first},\n\nYou've had the last slice {times} this month, so this one goes to somebody else. Nothing personal — I just can't keep handing it to the same person.\n\n{signoff}",
            "Hi {first},\n\nThanks for thinking of me. I don't take {category} on at short notice, so the honest answer is no. I'd rather be useless to you cleanly than half-useful for a fortnight.\n\n{signoff}",
        ],
        "borderline": [
            "Hi {first},\n\nI can take this, but not at full size. If the short version is enough, say yes and I'll start it this week; if it needs the whole thing, it waits until next week.\n\n{signoff}",
            "Hi {first},\n\nOne thing at a time this week, and you're in the queue. I can give it a couple of hours on Thursday. If that's no use, tell me and I'll hand it back rather than string you along.\n\n{signoff}",
        ],
        "grant": [
            "Hi {first},\n\nYes, I'll do this one. Send it over and I'll give it a proper block rather than whatever's left at the end of a day. One thing, though: this is my last slice this week, so don't stack anything behind it.\n\n{signoff}",
            "Hi {first},\n\nCount me in. Put it in front of me and I'll start {soon}. Good to hear from you.\n\n{signoff}",
        ],
    },
    "ledger_note": "One slice at a time, and the ledger says who got it.",
}

THANKSGIVING = {
    "name": "thanksgiving",
    "label": "Thanksgiving Mode",
    "reasons": {
        "deny": {
            "relationship": "{name} is a face at the table nobody can place yet, and the pie has been promised since Tuesday.",
            "history": "{name} has been back for the last slice {times} this month. The pie does not refill.",
            "upside": "{name} is asking for {category} at the wrong end of the meal.",
            "capacity": "{name} is asking after the plates are cleared: {hours} of the week already spoken for.",
        },
        "borderline": {
            "relationship": "{name} is family-adjacent on the seating chart, so this is a carve you should do in person.",
            "history": "{name} has had {times} slices this month and still brought a dish, so this is a conversation, not a ruling.",
            "upside": "{name} is asking for {category}: a sliver is defensible, a slice is not.",
            "capacity": "{name} fits only if nobody comes back for seconds, and {left}.",
        },
        "grant": {
            "relationship": "{name} is {label} and has not reached for the pie all month. That is the whole rule.",
            "history": "{name} {record}, and the plate has been clean all month.",
            "upside": "{name} is asking for {category} and brought something worth passing.",
            "capacity": "{name} asked before the table filled up: only {hours} promised all week.",
        },
    },
    "drafts": {
        "deny": [
            "Hi {first},\n\nWe've already passed you the gravy {times} this week. This year the last slice goes to the people who brought a dish. I'll save you a seat on Sunday — bring something.\n\n{signoff}",
            "Hi {first},\n\nNothing personal, but you're asking for the last piece of pie while still holding a fork from the first two. Come back next week and we'll see how it goes.\n\n{signoff}",
            "Hi {first},\n\nI'm going to say no out loud at the table rather than quietly after dessert. There's nothing left this week and I'd rather you heard it from me.\n\n{signoff}",
        ],
        "borderline": [
            "Hi {first},\n\nYou can have a sliver, not a slice, and I'll want to hear why it couldn't wait until Tuesday. Fair's fair.\n\n{signoff}",
            "Hi {first},\n\nThere's a spot on the table but not a whole plate. If you can take less, come and get it; if it has to be the full slice, we'll talk Sunday.\n\n{signoff}",
        ],
        "grant": [
            "Hi {first},\n\nCome and get it. You brought the dish, you earned the slice. One plate, though, and don't let the others see.\n\n{signoff}",
            "Hi {first},\n\nYes — you've been at this table all year and never once reached for the last piece. It's yours.\n\n{signoff}",
        ],
    },
    "ledger_note": "Thanksgiving Mode: everyone's feelings are read aloud, nobody gets extra pie.",
}

PACKS = {"plain": PLAIN, "thanksgiving": THANKSGIVING}


def pack_for(conn: sqlite3.Connection) -> dict:
    return THANKSGIVING if db.setting_bool(conn, "thanksgiving_mode") else PLAIN


def pack_by_name(name: str | None) -> dict:
    return PACKS.get(name or "plain", PLAIN)


def _pick(options: list[str], seed: int) -> str:
    return options[seed % len(options)] if options else ""


def deciding_factor(factors: dict) -> str:
    """Which of the four factors moved this score furthest, one way or the other."""
    contributions = factors.get("contributions") or {}
    if not contributions:
        return "capacity"
    return min(contributions, key=lambda key: contributions[key])


_SIMILAR = {
    "plain": "It reads like {label} asked for something close to this before.",
    "thanksgiving": "That reads like {label} with a different name on the invitation.",
}


def similar_line(recognised: dict, pack: dict) -> str:
    """One line when a new ask rhymes with someone already in the book."""
    label = recognised.get("label") or "SOMEONE"
    template = _SIMILAR.get(pack["name"], _SIMILAR["plain"])
    return " ".join(template.format(label=label).split())


def reason_line(name: str, factors: dict, pack: dict) -> str:
    """One sentence a human can read out. It names the factor that decided the case."""
    verdict = factors.get("verdict") or ""
    if not verdict:
        score = factors.get("score")
        from .scoring import verdict_for

        verdict = verdict_for(float(score)) if score is not None else "borderline"
    reasons = pack["reasons"].get(verdict) or pack["reasons"]["borderline"]

    contributions = factors.get("contributions") or {}
    key = max(contributions, key=contributions.get) if verdict == "grant" and contributions else deciding_factor(factors)
    template = reasons.get(key) or reasons["capacity"]

    times = int(factors.get("granted_in_window", 0))
    sentence = template.format(
        name=name,
        times=count_word(times),
        decisions=int(factors.get("decisions", 0)),
        record=_record_phrase(factors),
        left=_left_phrase(factors),
        load=_percent(factors),
        category=_category(factors),
        label=_label(factors),
        hours=_hours(factors),
    )
    sentence = " ".join(sentence.split())
    if not sentence.endswith("."):
        sentence += "."
    return sentence[0].upper() + sentence[1:]


def first_name(display_name: str) -> str:
    cleaned = (display_name or "").strip()
    return cleaned.split()[0] if cleaned else "there"


def draft_reply(
    *,
    verdict: str,
    display_name: str,
    signoff: str,
    factors: dict,
    pack: dict,
    seed: int = 0,
) -> str:
    templates = pack["drafts"].get(verdict) or pack["drafts"]["borderline"]
    times = int(factors.get("granted_in_window", 0))
    if verdict == "deny":
        if times >= 1:
            template = templates[1]
        elif factors.get("relationship") in {"stranger", "recruiter", "vendor"}:
            template = templates[2]
        else:
            template = templates[0]
    else:
        template = _pick(templates, seed)
    body = template.format(
        first=first_name(display_name),
        times=count_word(times),
        category=_category(factors),
        soon="Tuesday",
        signoff=signoff,
    )
    return trim_words(body)


def trim_words(text: str, limit: int = MAX_WORDS) -> str:
    parts = text.split()
    if len(parts) <= limit:
        return text
    return " ".join(parts[:limit]).rstrip(",;:") + "."


LLM_SYSTEM = (
    "You write one short email reply for a person protecting their own finite time. "
    "Keep the voice exactly as instructed. Under 90 words. No exclamation marks, no "
    "emoji, no apologies for having limits. Return only the email body, no subject line."
)

VOICE_HINTS = {
    "plain": "Short, warm, unambiguous, firm. Plain sentences.",
    "thanksgiving": (
        "Dinner-table voice: folksy, warm, slightly passive-aggressive, like a relative "
        "who has been keeping score of who brought a dish."
    ),
}


def refine(draft: str, *, pack: dict, name: str, ask: str) -> str:
    """Let a model sharpen the wording. Never required, never able to break intake."""
    from . import connectors, llm

    prompt = (
        f"Who: {name}. What they asked for: {ask}.\n\n"
        f"Rewrite this reply in the same spirit and the same decision:\n\n{draft}"
    )
    system = f"{LLM_SYSTEM} Voice: {VOICE_HINTS.get(pack['name'], VOICE_HINTS['plain'])}"
    refined = llm.complete(system, prompt, max_tokens=220) or connectors.openrouter_complete(
        system=system,
        prompt=prompt,
        max_tokens=220,
    )
    if not refined:
        return draft
    words = refined.split()
    if len(words) < 15 or len(words) > MAX_WORDS + 10:
        log.warning("llm refinement rejected, keeping template: %s words", len(words))
        return draft
    return refined.strip()


SELF_LINE = (
    "I'm Last Slice, the agent that decides what a week has room for. Every ask gets one "
    "public verdict on the ledger with the name taken off, and anything that costs real "
    "time waits for the person I work for."
)


def chat_line(
    *,
    name: str,
    week: dict,
    open_claims: int,
    url: str = "",
    topic: str = "",
    ledger: dict | None = None,
) -> str:
    """The immediate answer when a message is not an ask.

    Every number comes from the app's own state, because this is the one place the
    agent speaks before a human has read the draft, and a friendly reply carrying an
    invented figure would be worse than no reply at all. ``topic`` picks which of
    those numbers answers what was actually asked: a person asking what was turned
    down gets the ledger back, not a hello.
    """
    first = first_name(name)
    left = int(week.get("slices_left", 0) or 0)
    total = int(week.get("slices_per_week", 0) or 0)
    if left <= 0:
        week_line = "This week is full"
    elif total and left >= total:
        week_line = f"All {total} of this week's slices are still open"
    elif left == 1:
        week_line = "One slice is left this week"
    else:
        week_line = f"{left} of {total} slices are left this week"
    if open_claims <= 0:
        queue_line = "nothing is waiting on a decision"
    elif open_claims == 1:
        queue_line = "one message is waiting on a decision"
    else:
        queue_line = f"{open_claims} messages are waiting on a decision"
    hours_left = max(
        0.0,
        float(week.get("capacity_hours", 0) or 0) - float(week.get("hours_committed", 0) or 0),
    )
    hours_phrase = (
        f"{hours_left:g} hours of the week's capacity still open"
        if hours_left >= 0.5
        else "no hours of the week's capacity left"
    )
    record = ledger or {}
    record_total = int(record.get("total", 0) or 0)
    record_denied = int(record.get("denied", 0) or 0)
    if topic == "identity":
        body = f"Hi {first}. {SELF_LINE}"
    elif topic == "ledger":
        if record_total <= 0:
            body = f"Hi {first}. The ledger is empty: nothing has been granted or refused yet."
        else:
            if record_denied == 0:
                body = f"Hi {first}. The ledger's {record_total} verdicts so far all came back as a yes."
            elif record_total == 1:
                body = f"Hi {first}. The one verdict on the ledger so far came back as a no."
            else:
                body = f"Hi {first}. {record_denied} of the {record_total} verdicts on the ledger came back as a no."
            if record.get("last"):
                body += f" The most recent: {record['last']}"
    elif topic == "budget":
        body = f"Hi {first}. {week_line}, with {hours_phrase}."
    elif topic == "status":
        body = f"Hi {first}. Right now {queue_line}."
    else:
        body = f"Hi {first}. {week_line}, and {queue_line}."
    if url:
        body += f" If you want something from me, ask in a sentence and it lands at {url}."
    else:
        body += " If you want something from me, ask in a sentence and I'll put it in the queue."
    return trim_words(body)
