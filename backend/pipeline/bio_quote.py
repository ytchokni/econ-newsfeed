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
# Who a passage is about is read from its first sentence (after a greeting
# such as "Welcome!"), folded: lower case, no accents, punctuation as spaces.
_GREETING = re.compile(r"^(welcome|hello|hi|hey|about me|about|bio|biography|short bio|home)\b")
# Openings of text that is not a self-introduction.
_NOT_AN_INTRO = re.compile(
    r"^(this|the|our|in this|in our) (paper|article|study|chapter|book|project|work|research|note)\b"
    r"|^(we|abstract|news|recent news|latest news|update|updates|announcement|call for papers"
    r"|our|joint with|with|forthcoming|published|accepted|keywords|jel)\b"
)
# "My supervisor ...", "My co-author ...": someone else is the subject.
_SOMEONE_ELSES = re.compile(
    r"^(my|our) (phd |doctoral |thesis |former |current )?(supervisor|supervisors|advisor|advisors|adviser"
    r"|advisers|co ?author|co ?authors|coauthor|coauthors|colleague|colleagues|mentor|mentors|student|students"
    r"|team|group|lab|friend|wife|husband|partner|father|mother)\b"
)
# "I" as the subject near the start: "I am", "Since 2020 I have", "Currently, I work".
_I_SUBJECT = re.compile(
    r"^(?:\S+ ){0,5}?i (?:am|m|was|have|ve|work|worked|study|studied|research|joined|received|hold|teach"
    r"|taught|completed|graduated|specialize|specialise|focus|use|lead|serve|currently|also|recently"
    r"|obtained|earned|did|do|investigate|analyze|analyse|apply|develop|combine)\b"
)
# The owner's own news rather than an introduction (on folded text).
_ANNOUNCEMENT = re.compile(
    r"^(?:\S+ ){0,3}?i (?:am|m) (?:\S+ )?(?:happy|pleased|excited|thrilled|delighted"
    r"|honored|honoured|proud|glad|grateful) to\b"
)
# News verbs in the first sentence. "received" only when not a degree
# ("I received my PhD from ..." opens many real introductions).
_NEWS_VERB = re.compile(
    r"\b(?:won|was awarded|has been awarded|have been awarded|is awarded|was accepted|has been accepted"
    r"|have been accepted|is accepted|got accepted|will present|will be presenting|is forthcoming"
    r"|are forthcoming|received (?!(?:\S+ ){0,2}(?:phd|ph d|doctorate|doctoral|degree|ba|b a|bsc|b sc|ma|m a"
    r"|msc|m sc|mphil|m phil|master|masters|bachelor|diploma|habilitation)\b))"
)
# After "received <degree>", the rest of its clause must not add an award
# ("I received my PhD from MIT in 2019 and the best paper award ...").
_HONOUR = re.compile(r"\b(?:award|awards|awarded|prize|prizes|grant|grants|medal|medals|fellowship|honou?rs?)\b")
# A paper's status, in any sentence.
_PAPER_NEWS = re.compile(
    r"\b(?:was|were|has been|have been|is|are|got|just been|will be) (?:\S+ )?(?:accepted|published)\b"
    r"|\b(?:is|are) (?:now )?forthcoming\b"
)
# A list of papers, anywhere in the passage (on folded text).
_PAPER_ENTRY = re.compile(r"\b(?:joint with|forthcoming|r r|r and r|revise and resubmit|published in)\b")
# The owner shares the subject with someone ("Xi Li and John Smith study",
# "Xi Li (with Anna Ma) received"): checked on the original first sentence.
_SHARED_SUBJECT = re.compile(
    r"^(?:(?:Prof|Professor|Dr)\.?\s+)?(?:[A-ZÀ-Þ][\w'’\-]*\.?\s+){0,3}[A-ZÀ-Þ][\w'’\-]*"
    r"(?:\s+(?:and|&)\s+[A-ZÀ-Þ]|\s*\(\s*(?:with|and|joint with)\b|\s*,?\s+with\s+[A-ZÀ-Þ])"
)
_MY_NAME = re.compile(r"^(?:\S+ ){0,3}?my name is\b")
# "<Capitalized words> is/was/has ...": a named subject (checked on the original text).
_NAMED_SUBJECT = re.compile(
    r"^(?:(?:Prof|Professor|Dr|Mr|Mrs|Ms)\.?\s+)?((?:[A-ZÀ-Þ][\w'’\-]*\.?\s+){0,4}[A-ZÀ-Þ][\w'’\-]*)"
    r",?\s+(?:is|was|has|holds|works|joined|received|studies|leads|teaches|serves)\b"
)
_ABBREVIATIONS = frozenset({
    "prof", "dr", "mr", "mrs", "ms", "st", "jr", "sr", "assoc", "asst", "dept", "univ", "inc", "co",
    "no", "vol", "e.g", "i.e", "ph.d", "u.s", "u.k", "b.a", "m.a", "b.sc", "m.sc", "vs", "etc",
})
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


def _sentences(text: str) -> list[str]:
    """Sentences of ``text``; a "." after an abbreviation or initial does not end one."""
    pieces: list[str] = []
    for piece in re.split(r"(?<=[.!?])\s+", text):
        last = pieces[-1].rsplit(None, 1)[-1].lower().rstrip(".") if pieces else ""
        if pieces and pieces[-1].endswith(".") and (len(last) <= 1 or last in _ABBREVIATIONS):
            pieces[-1] += " " + piece
        else:
            pieces.append(piece)
    return [p for p in pieces if p.strip()]


def _words(text: str) -> list[str]:
    return re.sub(r"[\W_]+", " ", _normalized(text)[0]).split()


def _names_owner(words: list[str], first_name: str | None, last_name: str | None) -> bool:
    """The owner's last name as whole word(s), with their first name or initial within 3 words."""
    last = _words(last_name or "")
    if not last:
        return False
    firsts = _words(first_name or "")
    near = set(firsts) | {f[0] for f in firsts}
    for i in range(len(words) - len(last) + 1):
        if words[i:i + len(last)] == last:
            window = words[max(0, i - 3):i] + words[i + len(last):i + len(last) + 1]
            if near & set(window):
                return True
    return False


def about_owner(text: str, first_name: str | None = None, last_name: str | None = None) -> bool:
    """Is ``text`` the owner introducing themselves (or introduced by name)?

    Read from its first sentence after a greeting: it must start with "I am",
    "I'm", "My name is", have "I" as its subject near the start, or name the
    owner (last name as a whole word, first name or initial next to it). A
    passage opening on someone else ("John Smith is ...", "My supervisor
    ..."), a paper ("This paper", "We", "Abstract") or news is not, nor the
    owner's own news or papers: "I am happy to ...", the owner sharing the
    subject ("Xi Li and John Smith study", "Xi Li (with ...)"), a news verb
    in the first sentence (won, was awarded, was accepted, will present, is
    forthcoming, received other than a degree, or a degree with an award in
    the same clause), a paper accepted or published in any sentence, or
    "Joint with", "Forthcoming", "R&R", "Published in" anywhere.
    """
    sentences = _sentences(text)
    while sentences and len(_words(sentences[0])) <= 6 and _GREETING.match(" ".join(_words(sentences[0]))):
        sentences = sentences[1:]
    if not sentences:
        return False
    first = sentences[0].strip().lstrip("\"“'‘(")
    words = _words(first)
    folded = " ".join(words)
    if not words or _NOT_AN_INTRO.match(folded) or _SOMEONE_ELSES.match(folded):
        return False
    # The owner's news or paper entries, not an introduction.
    if _ANNOUNCEMENT.match(folded) or _NEWS_VERB.search(folded) or _SHARED_SUBJECT.match(first):
        return False
    received = re.search(r"(?i)\breceived\b([^,;:]*)", first)
    if received and _HONOUR.search(" ".join(_words(received.group(1)))):
        return False
    if _PAPER_ENTRY.search(" ".join(_words(text))) or \
            any(_PAPER_NEWS.search(" ".join(_words(sentence))) for sentence in sentences):
        return False
    named = _NAMED_SUBJECT.match(first)
    if named and named.group(1) != "I":
        # Someone is the subject: only the owner, by first name or initial and last name.
        return _names_owner(_words(named.group(1)), first_name, last_name)
    if _I_SUBJECT.match(folded) or _MY_NAME.match(folded):
        return True
    return _names_owner(words[:8], first_name, last_name)


def clean_quote(passage, page_text: str, last_name: str | None = None,
                first_name: str | None = None) -> str | None:
    """A storable quote from the model's ``passage``, or None.

    The passage must be on the page, at least MIN_QUOTE_WORDS words, not read
    like model reasoning (``looks_like_reasoning``, which the data-quality
    checks apply to every bio), and be the owner introducing themselves
    (``about_owner``). It is cut to MAX_QUOTE_WORDS words: at a sentence end,
    else with a closing "…" (the site then says the quote is shortened).
    """
    if not passage or not isinstance(passage, str):
        return None
    found = find_on_page(passage, page_text)
    if not found or len(found.split()) < MIN_QUOTE_WORDS:
        return None
    if looks_like_reasoning(found):
        return None  # a "Let me know ..." line would trip the polluted-bio checks
    if not about_owner(found, first_name, last_name):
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
