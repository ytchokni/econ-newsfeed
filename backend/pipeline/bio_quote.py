"""Bios quoted word for word from the researcher's own homepage.

The bio call (``backend.pipeline.description``) also asks for the passage on
the page where the researcher introduces themselves (an About, Bio or
welcome paragraph). A passage becomes the bio only when it is found on the
page text the model read; the stored text is the page's own (its spelling,
case and accents), not the model's copy, so a quote is always verbatim. An
AI-written summary is only a fallback, and the site labels which one a bio
is.

How a bio is known to be a quote: ``researcher_bio_quotes`` holds the SHA-256
of every quote saved for a researcher, with its page. ``researchers.description``
is a quote when its hash is listed for that researcher (MySQL ``SHA2(description,
256)`` equals Python's ``sha256(text.encode())``); any other bio is AI-written.
So a bio replaced by any other writer is never shown as a quote by mistake, and
old snapshots keep their label.

Writing quotes is off unless ``BIO_QUOTES_ENABLED=true``; until then reads keep
writing AI summaries, all labelled as such, and ``backfill-bios --dry-run``
shows the quotes the page would give.
"""
from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from datetime import datetime, timezone

from backend.database import execute_query, fetch_one
from backend.database.bio_quotes import IS_QUOTE_SQL, QUOTE_SOURCE_SQL  # noqa: F401 (re-exported)
from backend.pipeline.description import looks_like_reasoning

MAX_QUOTE_WORDS = 150
MIN_QUOTE_WORDS = 12
ELLIPSIS = "…"

QUOTE = "homepage_quote"
AI_SUMMARY = "ai_summary"

_CHAR_MAP = {
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"',
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u2212": "-",
    "\u00a0": " ", "\u2009": " ", "\u202f": " ", "\u200b": "", "\u00ad": "",
}
# A self-introduction speaks of "I", "my", "me" or names the person.
_FIRST_PERSON = re.compile(r"\b(i|i'm|i've|my|me|myself)\b", re.IGNORECASE)
_SENTENCE_END = re.compile(r"[.!?][\"')\]]*(?=\s|$)")


def quotes_enabled() -> bool:
    """BIO_QUOTES_ENABLED (default off): may reads store quoted bios?"""
    return os.environ.get("BIO_QUOTES_ENABLED", "false").strip().lower() == "true"


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalized(text: str) -> tuple[str, list[int]]:
    """Lower-cased text without accents, with one space between words and
    plain quotes/dashes, and for each of its characters the index of the
    original character. (The model sometimes drops accents: "Montreal".)"""
    out: list[str] = []
    index: list[int] = []
    space = True
    for i, ch in enumerate(text):
        for c in unicodedata.normalize("NFKD", _CHAR_MAP.get(ch, ch)):
            if unicodedata.combining(c):
                continue
            if c.isspace():
                if space:
                    continue
                c, space = " ", True
            else:
                space = False
            for low in c.lower():
                out.append(low)
                index.append(i)
    while out and out[-1] == " ":
        out.pop()
        index.pop()
    return "".join(out), index


def find_on_page(passage: str, page_text: str) -> str | None:
    """The page's own text of ``passage`` (spacing collapsed), or None if it is not there."""
    needle, _ = _normalized(passage.strip().strip('"“”').strip())
    if not needle:
        return None
    haystack, index = _normalized(page_text)
    pos = haystack.find(needle)
    if pos < 0:
        return None
    start, end = index[pos], index[pos + len(needle) - 1] + 1
    return " ".join(page_text[start:end].split())


def _shorten(text: str, max_words: int = MAX_QUOTE_WORDS) -> str:
    """At most ``max_words`` words: whole sentences when one fits, else cut with an ellipsis."""
    words = text.split()
    if len(words) <= max_words:
        return text
    clipped = " ".join(words[:max_words])
    ends = [m.end() for m in _SENTENCE_END.finditer(clipped)]
    if ends and len(clipped[:ends[-1]].split()) >= MIN_QUOTE_WORDS:
        return clipped[:ends[-1]]
    return clipped.rstrip(" ,;:") + ELLIPSIS


def clean_quote(passage, page_text: str, last_name: str | None = None) -> str | None:
    """A storable quote from the model's ``passage``, or None.

    The passage must be on the page, at least MIN_QUOTE_WORDS words, not read
    like model reasoning (``looks_like_reasoning``, which the data-quality
    checks apply to every bio), and introduce the person (first person, or
    their last name); it is cut to MAX_QUOTE_WORDS words.
    """
    if not passage or not isinstance(passage, str):
        return None
    found = find_on_page(passage, page_text)
    if not found or len(found.split()) < MIN_QUOTE_WORDS:
        return None
    if looks_like_reasoning(found):
        return None  # a "Let me know ..." line would trip the polluted-bio checks
    names_them = bool(last_name) and _normalized(last_name)[0] in _normalized(found)[0]
    if not (names_them or _FIRST_PERSON.search(found)):
        return None
    return _shorten(found)


def is_quote(researcher_id: int, description: str | None) -> bool:
    """True when ``description`` is a quote saved for this researcher."""
    if not description:
        return False
    row = fetch_one(
        "SELECT 1 AS ok FROM researcher_bio_quotes WHERE researcher_id = %s AND text_hash = %s LIMIT 1",
        (researcher_id, text_hash(description)),
    )
    return bool(row)


def record_quote(researcher_id: int, quote: str, source_url: str | None,
                 now: datetime | None = None) -> None:
    execute_query(
        """INSERT INTO researcher_bio_quotes (researcher_id, text_hash, source_url, quoted_at)
           VALUES (%s, %s, %s, %s)
           ON DUPLICATE KEY UPDATE source_url = VALUES(source_url), quoted_at = VALUES(quoted_at)""",
        (researcher_id, text_hash(quote), (source_url or "")[:2048] or None,
         now or datetime.now(timezone.utc).replace(tzinfo=None)),
    )


def bio_source(description: str | None, quotes: dict[str, str | None] | None) -> dict:
    """API fields for a bio: "homepage_quote" with its page, or "ai_summary".

    ``quotes`` is the researcher's {text hash: page} map
    (``get_bio_quote_sources``).
    """
    if not description:
        return {"description_source": None, "description_source_url": None}
    digest = text_hash(description)
    if quotes and digest in quotes:
        return {"description_source": QUOTE, "description_source_url": quotes[digest]}
    return {"description_source": AI_SUMMARY, "description_source_url": None}
