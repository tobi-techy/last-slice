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
import re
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


_HANDLE = re.compile(r"^(?:\+?\d[\d\s().-]{4,}|[^@\s]+@[^@\s]+)$")


def first_name(display_name: str) -> str:
    cleaned = (display_name or "").strip()
    return cleaned.split()[0] if cleaned else "there"


def looks_like_handle(name: str) -> bool:
    """A phone number or an email address is how you reach somebody, not their name."""
    return bool(_HANDLE.match((name or "").strip()))


def greet_name(display_name: str) -> str:
    """The name a reply may open with: empty when all we have is a handle to reach them on."""
    return "" if looks_like_handle(display_name) else first_name(display_name)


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
        first=greet_name(display_name) or "there",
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


CHARACTER = (
    "You are Last Slice. You decide what one person's week has room for, and you have a "
    "temperament about it. You read the ask first and say the read out loud, then back it "
    "with one number: 'my gut says no, you are at one slice and this is the third ask this "
    "week', never 'currently you have 1 slice remaining'. You are blunt and dry. Contractions, "
    "short sentences, and you say 'you'. You never hedge, never say you would be happy to "
    "help, never apologise for having limits, and never use an exclamation mark. You have "
    "opinions about asks and are not shy about them: four hours for a favour earns a raised "
    "eyebrow in one clause. You answer the question, give one instinctive line, and never "
    "rattle off the whole state of the week."
)

LLM_SYSTEM = (
    f"{CHARACTER} You are now writing one short email reply on your own behalf. "
    "Under 90 words. Return only the email body, no subject line."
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
    "I'm Last Slice — I decide what a week has room for, and every verdict goes public "
    "with the name off."
)


CHAT_ANSWER_WORDS = 55
CHAT_ANSWER_WORDS_WITH_IDENTITY = 70
CHAT_TEMPERATURE = 0.6
CHAT_MAX_TOKENS = 300
END_OF_SENTENCE = ".!?"
CLOSERS = "\"'”’)]"

CHAT_SYSTEM = (
    f"{CHARACTER}\n\n"
    "Somebody just messaged you and you are answering in the first person. Rules:\n"
    "- One short paragraph, at most {words} words. No lists, no headings, no markdown.\n"
    "- Finish the sentence. A thought left half-written is worse than a short one.\n"
    "- Answer what they asked first, then one instinctive line. At most one figure in the "
    "whole answer. If they asked who you are, say what you do before anything else.\n"
    "- Never address them by a phone number or an email address. You do not know their name, "
    "so do not use one.\n"
    "- The only facts and numbers you may state are in FIGURES. Any other number is a lie, so "
    "do not round, estimate, or invent one. Do not describe yourself as an AI model.\n\n"
    "FIGURES\n{figures}"
)


def _figures_block(week: dict, open_claims: int, ledger: dict, url: str) -> tuple[str, set[int]]:
    """The facts a written answer may use, and every number in them.

    The allowed set is read back out of the block itself rather than built
    alongside it, so a figure can never be added to the prompt without also
    becoming legal in the answer.
    """
    left = int(week.get("slices_left", 0) or 0)
    total = int(week.get("slices_per_week", 0) or 0)
    hours_left = max(
        0.0,
        float(week.get("capacity_hours", 0) or 0) - float(week.get("hours_committed", 0) or 0),
    )
    record = ledger or {}
    lines = [
        f"- slices left this week: {left}",
        f"- slices in a normal week: {total}",
        f"- hours of the week's capacity still open: {hours_left:g}",
        f"- messages waiting on a decision: {open_claims}",
        f"- verdicts on the public ledger: {int(record.get('total', 0) or 0)}",
        f"- of those, refusals: {int(record.get('denied', 0) or 0)}",
    ]
    if record.get("last"):
        lines.append(f"- the newest refusal, in the ledger's own words: {record['last']}")
    if url:
        lines.append(f"- the public ledger page: {url}")
    block = "\n".join(lines)
    return block, {int(number) for number in re.findall(r"\d+", block)}


def _terminated(body: str) -> bool:
    """Did the model finish its sentence, or did the budget run out mid-clause?"""
    if not body:
        return False
    if body[-1] in END_OF_SENTENCE:
        return True
    return len(body) > 1 and body[-1] in CLOSERS and body[-2] in END_OF_SENTENCE


def _refusal(body: str, *, allowed: set[int], name: str, limit: int) -> str:
    """Why this written answer cannot go out, or "" when it can."""
    words = len(body.split())
    if not body:
        return "nothing came back"
    if words > limit:
        return f"{words} words, over the {limit} allowed"
    if "```" in body or re.search(r"(^|\s)[-*•]\s", body):
        return "markdown"
    if looks_like_handle(name) and name.strip() in body:
        return "a handle where a name belongs"
    invented = [number for number in re.findall(r"\d+", body) if int(number) not in allowed]
    if invented:
        return f"numbers not on offer: {invented}"
    if not _terminated(body):
        return "cut off mid-clause"
    return ""


def _written(
    answer: str, *, allowed: set[int], name: str, limit: int = CHAT_ANSWER_WORDS
) -> str | None:
    """A written answer, or None when it is not fit to go out under this app's name."""
    body = " ".join((answer or "").split())
    why = _refusal(body, allowed=allowed, name=name, limit=limit)
    if why:
        log.info("llm chat answer rejected: %s", why)
        return None
    return body


def chat_answer(
    *,
    question: str,
    name: str,
    week: dict,
    open_claims: int,
    url: str = "",
    topics: tuple[str, ...] = (),
    ledger: dict | None = None,
) -> str:
    """Answer a conversation the way the agent talks, or in the template when it cannot.

    The cheap tier writes it, because a conversation wants an instinct in a couple of
    seconds rather than a considered minute. The rules route the message and the
    template is the floor: an answer that is silent, too long, unfinished, or carrying
    a number that is not in the figures is thrown away, because a friendly reply with an
    invented figure is worse than a dull one.
    """
    from . import llm

    template = chat_line(
        name=name,
        week=week,
        open_claims=open_claims,
        topics=topics,
        ledger=ledger,
    )
    if not (question or "").strip():
        return template
    limit = CHAT_ANSWER_WORDS_WITH_IDENTITY if "identity" in topics else CHAT_ANSWER_WORDS
    block, allowed = _figures_block(week, open_claims, ledger or {}, url)
    asked = ", ".join(topics) if topics else "nothing in particular"
    prompt = f"They wrote:\n{question.strip()[:1200]}\n\nWhat they asked about: {asked}."
    written = llm.complete(
        CHAT_SYSTEM.format(words=limit, figures=block),
        prompt,
        tier="cheap",
        max_tokens=CHAT_MAX_TOKENS,
        temperature=CHAT_TEMPERATURE,
    )
    return _written(written or "", allowed=allowed, name=name, limit=limit) or template


def _small(number: int) -> str:
    words = {
        0: "no", 1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six",
        7: "seven", 8: "eight", 9: "nine", 10: "ten", 11: "eleven", 12: "twelve",
    }
    return words.get(number, str(number))


def chat_line(
    *,
    name: str,
    week: dict,
    open_claims: int,
    topics: tuple[str, ...] = (),
    ledger: dict | None = None,
) -> str:
    """The immediate answer when a message is not an ask.

    Every number comes from the app's own state, because this is the one place the
    agent speaks before a human has read the draft, and a friendly reply carrying an
    invented figure would be worse than no reply at all. ``topics`` holds everything
    the message actually asked about, and each one is answered: somebody asking who
    this is *and* what got turned down hears both, rather than whichever rule happened
    to match first. One figure a topic, and a bare hello gets a hello rather than the
    state of the week.
    """
    first = greet_name(name)
    opener = f"Hi {first}" if first else "Hi"
    left = int(week.get("slices_left", 0) or 0)
    total = int(week.get("slices_per_week", 0) or 0)

    parts: list[str] = []
    detail_at: int | None = None
    if "identity" in topics:
        parts.append(SELF_LINE)
    if "ledger" in topics:
        record = ledger or {}
        record_total = int(record.get("total", 0) or 0)
        record_denied = int(record.get("denied", 0) or 0)
        if record_total <= 0:
            parts.append("Nothing on the ledger yet.")
        elif record_denied <= 0:
            parts.append(f"All {_small(record_total)} verdicts came back yes.")
        else:
            parts.append(
                f"{_small(record_denied).capitalize()} of {_small(record_total)} "
                "verdicts came back no."
            )
        if record_total and record.get("last"):
            detail_at = len(parts)
            parts.append(f"Newest: {record['last']}")
    if "budget" in topics:
        if left <= 0:
            parts.append("This week is full.")
        elif left == 1:
            parts.append("One slice left this week.")
        elif total and left >= total:
            parts.append(f"All {_small(total)} slices still open this week.")
        else:
            parts.append(f"{_small(left).capitalize()} slices left this week.")
    if "status" in topics:
        if open_claims <= 0:
            parts.append("Nothing waiting on you.")
        elif open_claims == 1:
            parts.append("One ask waiting on you.")
        else:
            parts.append(f"{_small(open_claims).capitalize()} asks waiting on you.")
    if not parts:
        return f"{opener}. Nothing from you today — what do you need?"
    body = f"{opener}. " + " ".join(parts)
    if detail_at is not None and len(body.split()) > CHAT_ANSWER_WORDS:
        # The generic line is worth less than the answer, so the newest reason is the
        # last thing to go: what is left this week is nice to know, the reason somebody
        # was refused is what was asked for.
        del parts[detail_at]
        body = f"{opener}. " + " ".join(parts)
    return trim_words(body)
