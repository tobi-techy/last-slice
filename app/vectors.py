"""Memory: who has asked for something like this before.

The clever part is deliberately small. Text becomes a hashed bag of words in 256
dimensions, normalised, and stored nowhere but the SQLite file that already holds
the claims. Similarity is computed on the fly, so the desk can say "this is the
third person to ask for an intro this month" without an external index and
without an API key.

When a Pinecone key is wired, each claimant's summary is also written there and
new asks are matched against it with the index's own embedding model. Similarity
never depends on it: if Pinecone is absent or the call fails, the local hashing
below answers instead and one line says so.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import sqlite3
from typing import Any

from . import claimants, connectors

log = logging.getLogger("lastslice.vectors")

DIM = 256
MIN_SIMILARITY = 0.08

STOPWORDS = frozenset(
    """a an and are as at be but by can could do does for from had has have he her his
    i if in into is it its me my of on or our she so than that the their them there
    these they this to was we were what when which who will with would you your
    just really very much about after again all also any because been before being
    """.split()
)

WORD = re.compile(r"[a-z0-9']+")


def tokens(text: str) -> list[str]:
    return [word for word in WORD.findall((text or "").lower()) if word not in STOPWORDS and len(word) > 2]


def _bucket(token: str) -> tuple[int, float]:
    digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
    value = int.from_bytes(digest, "big")
    return value % DIM, 1.0 if (value >> 8) & 1 else -1.0


def embed(text: str) -> list[float]:
    """Signed hashing keeps collisions from piling up, which is why this works at 256 dims."""
    vector = [0.0] * DIM
    words = tokens(text)
    if not words:
        return vector
    counts: dict[str, int] = {}
    for word in words:
        counts[word] = counts.get(word, 0) + 1
    for word, count in counts.items():
        index, sign = _bucket(word)
        vector[index] += sign * (1.0 + math.log(count))
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0:
        return vector
    return [value / norm for value in vector]


def cosine(left: list[float], right: list[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    return sum(a * b for a, b in zip(left, right))


def claimant_corpus(conn: sqlite3.Connection, claimant_id: int, limit: int = 6) -> str:
    claimant = conn.execute("SELECT notes FROM claimants WHERE id = ?", (claimant_id,)).fetchone()
    parts = [claimant["notes"] if claimant else ""]
    for row in conn.execute(
        "SELECT category, ask_summary FROM claims WHERE claimant_id = ? AND source != 'inbox' "
        "ORDER BY id DESC LIMIT ?",
        (claimant_id, limit),
    ):
        parts.append(f"{row['category']} {row['ask_summary']}")
    return " ".join(part for part in parts if part)


def mail_only(conn: sqlite3.Connection) -> set[int]:
    """Claimants who exist only because the reader pulled their mail.

    They never asked to be remembered, and everything that would describe them came
    out of the owner's own mailbox, so they are never anyone's closest memory.
    """
    return {
        int(row["claimant_id"])
        for row in conn.execute(
            "SELECT claimant_id FROM claims GROUP BY claimant_id "
            "HAVING SUM(CASE WHEN source != 'inbox' THEN 1 ELSE 0 END) = 0"
        )
    }


def neighbours(
    conn: sqlite3.Connection,
    text: str,
    *,
    limit: int = 3,
    exclude_claimant: int | None = None,
) -> list[dict[str, Any]]:
    """The closest memories, for the desk. Names appear here; the ledger never sees them."""
    target = embed(text)
    if not any(target):
        return []
    scored: list[dict[str, Any]] = []
    hidden = mail_only(conn)
    for row in conn.execute("SELECT id, display_name, relationship, notes FROM claimants"):
        if row["id"] in hidden:
            continue
        if exclude_claimant is not None and row["id"] == exclude_claimant:
            continue
        corpus = claimant_corpus(conn, row["id"])
        if not corpus.strip():
            continue
        similarity = cosine(target, embed(corpus))
        if similarity >= MIN_SIMILARITY:
            scored.append(
                {
                    "claimant_id": row["id"],
                    "name": row["display_name"],
                    "relationship": row["relationship"],
                    "similarity": round(similarity, 3),
                    "note": (row["notes"] or "").strip(),
                }
            )
    scored.sort(key=lambda item: (-item["similarity"], item["claimant_id"]))
    return scored[:limit]


PINECONE_MIN = 0.45
_warned_fallback = False


def _note_fallback(reason: str) -> None:
    """One line, once, so an operator can see why memory went local."""
    global _warned_fallback
    if _warned_fallback:
        return
    _warned_fallback = True
    log.info("memory: falling back to local similarity (%s)", reason)


def remember(conn: sqlite3.Connection, claimant: sqlite3.Row) -> bool:
    """Copy a claimant's summary into Pinecone under its own embedding model.

    The record is text, not a vector: the index does the embedding with
    llama-text-embed-v2, so this process never ships an embedding model.
    """
    text = claimant_corpus(conn, claimant["id"]).strip()
    if not text:
        return False
    if not connectors.pinecone_wired():
        _note_fallback("no Pinecone key or connector")
        return False
    return connectors.pinecone_upsert_texts(
        [
            {
                "_id": f"claimant-{claimant['id']}",
                "text": text,
                "relationship": claimant["relationship"],
                "claims_made": int(claimant["claims_made"] or 0),
                "claims_granted": int(claimant["claims_granted"] or 0),
            }
        ]
    )


def recognise(
    conn: sqlite3.Connection,
    text: str,
    *,
    exclude_claimant: int | None = None,
) -> dict[str, Any] | None:
    """Does this ask read like something from someone we already know?

    Pinecone answers when it is wired, local hashing when it is not, so the
    desk never loses the note.
    """
    source = "pinecone"
    best: dict[str, Any] | None = None
    if connectors.pinecone_wired():
        for hit in connectors.pinecone_search_text(text, top_k=4):
            identity = str(hit.get("_id") or hit.get("id") or "")
            if not identity.startswith("claimant-"):
                continue
            try:
                claimant_id = int(identity.split("-", 1)[1])
            except ValueError:
                continue
            score = hit.get("_score", hit.get("score"))
            if claimant_id == exclude_claimant or not isinstance(score, (int, float)):
                continue
            if score < PINECONE_MIN:
                continue
            best = {"claimant_id": claimant_id, "similarity": round(float(score), 3)}
            break
    else:
        _note_fallback("no Pinecone key or connector")
        source = "local"
        close = neighbours(conn, text, limit=3, exclude_claimant=exclude_claimant)
        if close:
            best = {"claimant_id": close[0]["claimant_id"], "similarity": close[0]["similarity"]}

    if not best:
        return None
    row = conn.execute(
        "SELECT id, relationship FROM claimants WHERE id = ?", (best["claimant_id"],)
    ).fetchone()
    if row is None:
        return None
    return {
        "claimant_id": row["id"],
        "relationship": row["relationship"],
        "label": f"{claimants.public_label(row['relationship'])} ({row['id']:02d})",
        "similarity": best["similarity"],
        "source": source,
    }
