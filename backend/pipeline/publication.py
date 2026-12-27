from dataclasses import dataclass
from backend.database import log_llm_usage
from backend.database.papers import compute_title_hash, has_title_identity
from backend.llm import throttle
from backend.llm.client import get_model, extract_json
from backend.publication_rules import is_working_paper_series
from pydantic import BaseModel, field_validator
from typing import Literal, Optional
import contextlib
import difflib
import threading
import re
import logging
import os
import time
import unicodedata
from urllib.parse import urlparse

# Per-call content budget. Longer pages are split into chunks of at most this
# many characters (backend.pipeline.chunking); nothing is truncated.
CONTENT_MAX_CHARS = int(os.environ['CONTENT_MAX_CHARS'])
# Pause between the calls for one chunked page, as the worker does between
# pages, to stay under the free-tier requests-per-minute cap.
EXTRACTION_DELAY_SECONDS = float(os.environ.get('EXTRACTION_DELAY_SECONDS', '2'))
# A chunk rejected by a per-minute quota is retried once within the page if
# the provider asks for at most this long a wait.
_CHUNK_RATE_LIMIT_WAIT_SECONDS = 90
# Output budget for extraction calls (full and diff). A call whose output is
# still cut off is split, up to this many times, rather than retried as is.
EXTRACTION_MAX_OUTPUT_TOKENS = 32000
_MAX_TRUNCATION_SPLITS = 2
_MIN_SPLIT_CHARS = 2000
# Wall-clock budget for all LLM calls of one page (chunks, splits, diff
# parts). Every call may run into the 300 s client timeout, and a long page
# can make dozens of calls: without a budget two such pages held both
# extraction loops for hours (production, 2 Dec 2026). 0 disables it.
EXTRACTION_PAGE_BUDGET_SECONDS = float(os.environ.get('EXTRACTION_PAGE_BUDGET_SECONDS', '1800'))
# Don't start a call with less time than this left in the page budget.
_MIN_CALL_SECONDS = 60.0
_LLM_CALL_TIMEOUT_SECONDS = 300.0
# A long page needs one call per chunk, each up to a few minutes (~35 output
# tokens/s): the budget grows to this much per planned call, up to
# _PAGE_BUDGET_MAX_FACTOR times the base budget, so a 12-chunk page can finish.
_PAGE_BUDGET_SECONDS_PER_CALL = 240.0
_PAGE_BUDGET_MAX_FACTOR = 2
# Text this short cannot legitimately need more output than a call can write
# before the 300 s timeout (~10k tokens), so a timeout on it is a degenerate
# loop, not a long answer: Gemma sometimes writes a name's non-ASCII letter as
# a \uXXXX escape and then repeats that escape until the timeout ("Rö
# öö..." for Rößler, 13 Dec 2026). Such a part is retried once with
# its letters folded to ASCII (_fold_to_ascii), which avoids the loop, and the
# page's spelling is restored in the answer.
_LOOP_SUSPECT_MAX_CHARS = 8000

_page = threading.local()


@contextlib.contextmanager
def page_deadline(seconds: float | None = None):
    """Run one page's extraction under a wall-clock budget (see
    EXTRACTION_PAGE_BUDGET_SECONDS); page_timed_out() then says whether a call
    timed out or the budget ran out."""
    seconds = EXTRACTION_PAGE_BUDGET_SECONDS if seconds is None else seconds
    previous = (getattr(_page, "deadline", None), getattr(_page, "timed_out", False),
                getattr(_page, "started", None), getattr(_page, "budget", None),
                getattr(_page, "failed_before", False))
    now = time.monotonic()
    _page.deadline = now + seconds if seconds and seconds > 0 else None
    _page.started, _page.budget = now, seconds
    _page.timed_out = False
    _page.failed_before = False
    try:
        yield
    finally:
        (_page.deadline, _page.timed_out, _page.started, _page.budget,
         _page.failed_before) = previous


def page_timed_out() -> bool:
    return getattr(_page, "timed_out", False)


def note_earlier_failure(failed_before: bool) -> None:
    """Mark the page being extracted as one whose current version already
    failed (html_content.extraction_failures): extraction_chunk_size() then
    halves its chunks, since nearly all such failures are answers that did
    not fit one call."""
    _page.failed_before = failed_before


def extraction_chunk_size() -> tuple[int, int | None]:
    """(chunk budget in characters, max chunks or None for the default) for
    the page being extracted: half-size chunks, twice as many, after a failure."""
    if getattr(_page, "failed_before", False):
        from backend.pipeline.chunking import EXTRACTION_MAX_CHUNKS
        return CONTENT_MAX_CHARS // 2, EXTRACTION_MAX_CHUNKS * 2
    return CONTENT_MAX_CHARS, None


def _extend_page_budget(calls: int) -> None:
    """Give a page that needs `calls` calls _PAGE_BUDGET_SECONDS_PER_CALL each,
    up to _PAGE_BUDGET_MAX_FACTOR times its base budget (never shortened)."""
    deadline, started, budget = (getattr(_page, "deadline", None), getattr(_page, "started", None),
                                 getattr(_page, "budget", None))
    if deadline is None or started is None or not budget:
        return
    wanted = min(calls * _PAGE_BUDGET_SECONDS_PER_CALL, budget * _PAGE_BUDGET_MAX_FACTOR)
    _page.deadline = max(deadline, started + wanted)


def _call_timeout(url: str) -> tuple[bool, float | None]:
    """(may call, per-call timeout) under the current page budget."""
    deadline = getattr(_page, "deadline", None)
    if deadline is None:
        return True, None
    remaining = deadline - time.monotonic()
    if remaining < _MIN_CALL_SECONDS:
        _page.timed_out = True
        logging.warning("Extraction budget of %.0fs used up for %s; giving up on this page for now",
                        EXTRACTION_PAGE_BUDGET_SECONDS, url)
        return False, None
    return True, min(_LLM_CALL_TIMEOUT_SECONDS, remaining)


def _timeout_kwargs(timeout: float | None) -> dict:
    return {"timeout": timeout} if timeout is not None else {}


def _note_timeout(result) -> None:
    if getattr(result, "timed_out", False) is True:
        _page.timed_out = True


# Letters NFKD does not decompose into ASCII.
_ASCII_FOLD_EXTRA = {
    'ß': 'ss', 'ẞ': 'SS', 'ø': 'o', 'Ø': 'O', 'æ': 'ae', 'Æ': 'AE', 'œ': 'oe', 'Œ': 'OE',
    'đ': 'd', 'Đ': 'D', 'ł': 'l', 'Ł': 'L', 'þ': 'th', 'Þ': 'Th', 'ð': 'd', 'Ð': 'D', 'ı': 'i',
}


def _fold_to_ascii(text: str) -> tuple[str, list[int]]:
    """Text with Latin letters folded to ASCII (ö→o, ß→ss, Ż→Z), and for each
    character of the result the index of the character it came from.

    Other characters (Cyrillic, CJK, punctuation) are kept as they are.
    """
    import unicodedata
    out: list[str] = []
    origin: list[int] = []
    for index, ch in enumerate(text):
        if ord(ch) < 128:
            folded = ch
        elif ch in _ASCII_FOLD_EXTRA:
            folded = _ASCII_FOLD_EXTRA[ch]
        else:
            base = ''.join(c for c in unicodedata.normalize('NFKD', ch) if not unicodedata.combining(c))
            folded = base if base and base.isascii() else ch
        out.append(folded)
        origin.extend([index] * len(folded))
    return ''.join(out), origin


def _mostly_non_latin(text: str) -> bool:
    """True when most non-ASCII letters of text are not Latin (Cyrillic,
    Greek, CJK, ...): folding to ASCII would leave them as they are, so an
    ASCII retry cannot break a loop on them.
    """
    latin = other = 0
    for ch in text:
        if ord(ch) < 128 or not ch.isalpha():
            continue
        if _fold_to_ascii(ch)[0].isascii():
            latin += 1
        else:
            other += 1
    return other > latin


def _restore_spelling(value: str, folded: str, origin: list[int], original: str) -> str:
    """The page's own spelling of a string the model copied from folded text.

    Every place the string occurs in the folded text must map back to the same
    original spelling; otherwise ("C." standing for both "C." and "Ç.") the
    value is kept as written.
    """
    if not value:
        return value
    spellings = set()
    start = folded.find(value)
    while start != -1 and len(spellings) < 2:
        end = start + len(value)
        spellings.add(original[origin[start]:origin[end - 1] + 1])
        start = folded.find(value, start + 1)
    return spellings.pop() if len(spellings) == 1 else value


_WORD_RE = re.compile(r"\w+")


def _fold_word_map(original: str) -> dict[str, set[str]]:
    """The page's words keyed by their folded, lower-case form ("muller"):
    {"Müller"}, or {"Müller", "Muller"} when both appear."""
    spellings: dict[str, set[str]] = {}
    for word in _WORD_RE.findall(original):
        spellings.setdefault(_fold_to_ascii(word)[0].lower(), set()).add(word)
    return spellings


def _in_case_of(token: str, word: str) -> str:
    """word written in token's case pattern (UBER + Über -> ÜBER)."""
    if len(token) > 1 and token.isupper():
        return word.upper()
    if token.islower():
        return word.lower()
    return word[:1].upper() + word[1:]


def _restore_words(value: str, words: dict[str, set[str]]) -> tuple[str, bool]:
    """Restore folded words one at a time, where the exact-substring restore
    could not (a title the model re-wrapped, uppercased or re-punctuated).

    Returns (value, ambiguous): ambiguous when a word of two letters or more
    folds from more than one of the page's spellings, at least one of them
    with letters ASCII lacks ("Muller" on a page with Müller and Muller).
    A single letter (an initial) is left as written.
    """
    ambiguous = False

    def replace(match: re.Match) -> str:
        nonlocal ambiguous
        token = match.group(0)
        options = words.get(token.lower())
        if not options:
            return token
        distinct = {option.lower() for option in options}
        if len(distinct) > 1:
            if len(token) > 1 and any(not option.isascii() for option in distinct):
                ambiguous = True
            return token
        for option in options:
            if _fold_to_ascii(option)[0] == token:
                return option  # the page's own casing, inner capitals included
        return _in_case_of(token, next(iter(options)))

    return _WORD_RE.sub(replace, value), ambiguous


def _restore_publication_spelling(pub: dict, folded: str, origin: list[int],
                                  original: str) -> dict | None:
    """pub with the page's spelling restored, or None when a title or author
    name keeps a word whose spelling is ambiguous: storing the folded form
    would make a second paper (its title hash differs) or attach the paper to
    another person, so the page fails and is retried instead."""
    words = _fold_word_map(original)
    ambiguous = False

    def restore(value, guarded: bool):
        nonlocal ambiguous
        if not isinstance(value, str) or not value:
            return value
        exact = _restore_spelling(value, folded, origin, original)
        if exact != value:
            return exact
        restored, unclear = _restore_words(value, words)
        if guarded and unclear:
            ambiguous = True
        return restored

    pub = dict(pub)
    pub['title'] = restore(pub.get('title'), guarded=True)
    for field in ('venue', 'abstract', 'status_evidence', 'authors_evidence'):
        pub[field] = restore(pub.get(field), guarded=False)
    if isinstance(pub.get('authors'), list):
        pub['authors'] = [[restore(part, guarded=True) for part in author] if isinstance(author, list) else author
                          for author in pub['authors']]
    return None if ambiguous else pub


@dataclass
class ExtractionLLMResult:
    """Result of an LLM extraction call.

    pubs is None on failure, [] on success with no publications.
    retry_after is set when the failure was a rate limit.
    needs_full_extraction is set (with pubs None) when a page was rewritten
    and is too long to compare as old + new text in one call, or when the
    change list did not fit the output budget; the caller extracts the new
    page in chunks instead. truncated marks output cut off at max_tokens.
    """
    pubs: list[dict] | None
    retry_after: float | None = None
    needs_full_extraction: bool = False
    truncated: bool = False
    provider_error: bool = False
    # The text was split because an answer was cut off or timed out.
    split: bool = False
    # The prompt alone was larger than the key's per-minute input quota.
    oversized: bool = False


VALID_STATUSES = frozenset({
    'published', 'accepted', 'revise_and_resubmit', 'reject_and_resubmit', 'working_paper',
    'work_in_progress',
})

_VALID_STATUSES = Literal[
    'published', 'accepted', 'revise_and_resubmit', 'reject_and_resubmit', 'working_paper',
    'work_in_progress',
]


def _coerce_year(v: object) -> str | None:
    if v is None:
        return v
    s = str(v).strip()
    if not s:
        return None
    m = re.search(r'(19|20)\d{2}', s)
    if m:
        return m.group(0)
    return None


def _validate_url_scheme(v: object) -> str | None:
    if v is None:
        return v
    try:
        parsed = urlparse(str(v))
    except Exception:
        return None
    if parsed.scheme not in ('http', 'https'):
        return None
    return v


class PublicationExtraction(BaseModel):
    title: str
    authors: list[list[str]]  # [[first_name, last_name], ...]
    year: Optional[str] = None
    venue: Optional[str] = None
    status: Optional[_VALID_STATUSES] = None
    draft_url: Optional[str] = None
    abstract: Optional[str] = None
    status_evidence: Optional[str] = None
    authors_evidence: Optional[str] = None

    @field_validator('year', mode='before')
    @classmethod
    def coerce_year_to_str(cls, v: object) -> str | None:
        return _coerce_year(v)

    @field_validator('draft_url', mode='before')
    @classmethod
    def validate_draft_url(cls, v: object) -> str | None:
        return _validate_url_scheme(v)


class PublicationExtractionList(BaseModel):
    """Wrapper for structured output — OpenAI requires a top-level object."""
    publications: list[PublicationExtraction]


class PublicationChange(BaseModel):
    """A single detected change on a researcher's publication page."""
    change_type: Literal["new_paper", "status_change", "title_change", "removed"]
    title: str
    authors: list[list[str]]
    year: Optional[str] = None
    venue: Optional[str] = None
    status: Optional[_VALID_STATUSES] = None
    draft_url: Optional[str] = None
    abstract: Optional[str] = None
    old_status: Optional[str] = None
    old_title: Optional[str] = None
    status_evidence: Optional[str] = None
    authors_evidence: Optional[str] = None

    @field_validator('year', mode='before')
    @classmethod
    def coerce_year_to_str(cls, v: object) -> str | None:
        return _coerce_year(v)

    @field_validator('draft_url', mode='before')
    @classmethod
    def validate_draft_url(cls, v: object) -> str | None:
        return _validate_url_scheme(v)


class PublicationChangeList(BaseModel):
    """Structured output for diff-based extraction."""
    changes: list[PublicationChange]


# Words too common to count as author-title overlap
_STOPWORDS = frozenset({
    'a', 'an', 'the', 'of', 'on', 'in', 'and', 'or', 'for', 'to', 'at',
    'by', 'is', 'it', 'as', 'do', 'no', 'not', 'with', 'from', 'but',
})

# Multi-word title phrases indicating software, not academic papers.
_SOFTWARE_INDICATORS = (
    'python package', 'r package', 'npm package', 'pip install',
    'github repository', 'code repository', 'open source software',
)

# Website elements that LLMs sometimes extract as paper titles
_WEBSITE_NOISE = frozenset({
    'cv', 'feed', 'email', 'follow', 'sitemap', 'teaching', 'publications',
    'papers', 'research', 'home', 'contact', 'about', 'links', 'news',
    'jmp', 'bio', 'vita',
})

# Patterns that indicate an LLM hallucination or website snippet, not a paper
_GARBAGE_PATTERNS = (
    'no publications',
    'powered by',
    'welcome to my',
    'i will be on the job market',
    'i am a ',
    'i am an ',
    'my research interests',
    'site last updated',
    'academic webpage',
    'currently, i am',
)


_METADATA_KEYWORDS = (
    r'job\s+marke[tr]\s+paper'
    r'|jmp'
    r'|working\s+paper'
    r'|work\s+in\s+progress'
    r'|under\s+review'
    r'|submitted'
    r'|forthcoming'
    r'|accepted'
    r'|draft'
    r'|new(?:!)?'
    r'|revised'
    r'|updated'
    r'|r\s*&\s*r'
)

_TITLE_METADATA_SUFFIXES = re.compile(
    r'\s*(?:--|—|–|―)\s*(?:' + _METADATA_KEYWORDS + r')\s*$',
    re.IGNORECASE,
)

_TITLE_BRACKET_SUFFIXES = re.compile(
    r'\s*[\[\(]\s*(?:' + _METADATA_KEYWORDS + r')\s*[\]\)]\s*$',
    re.IGNORECASE,
)


_QUOTE_PAIRS = {'"': '"', '“': '”', '„': '“', '«': '»', '‘': '’', "'": "'", '”': '”'}
# Citation punctuation after a title ("Title," (2023) ...).
_TITLE_TRAILING_PUNCT = re.compile(r'(?:\s*[,;:]|\s+\.)+$')
# The period that ends a citation's title ("Optimal Tariffs."), after a whole
# word, a year or a closing bracket; an ellipsis, an acronym ("in the U.S.")
# and an abbreviation keep theirs. The title hash ignores punctuation, so a
# row stored with the period is found and healed when its page is next read.
_TITLE_FINAL_PERIOD = re.compile(r'(?:(?<![\w.])(?P<word>[^\W\d_]{3,})|(?<=\d{4})|(?<=[)\]?!]))\.$')
_ABBREVIATIONS = frozenset({
    'inc', 'ltd', 'etc', 'corp', 'dept', 'vol', 'vols', 'esq', 'approx', 'misc', 'incl', 'est', 'univ',
    'bros', 'assoc', 'ave', 'gov', 'govt', 'intl', 'natl', 'ser', 'pp', 'eds', 'cie', 'llc',
})
# A year archive that labels each entry with its kind (LSE staff pages:
# heading "Policy - 2014" run into the title below it).
_ARCHIVE_LABEL = re.compile(
    r'^(?:policy|research|publications?|articles?|reports?|books?|working\s+papers?|discussion\s+papers?)'
    r'\s*[-–—]\s*(?:19|20)\d{2}\s+(?=[^\W\d_])', re.IGNORECASE)


# A think tank's label for its summary of a paper: "Key Insights | Letting
# the Elephant Dance" is the paper listed right below it.
_SUMMARY_LABEL = re.compile(r'^key\s+(?:insights?|takeaways?|findings?)\s*\|\s*(?=\S)', re.IGNORECASE)


def strip_title_wrapping(title: str) -> str:
    """Remove the quotes a page puts around a title and the citation comma after it.

    '"Assessing Horizontal Mergers",' -> 'Assessing Horizontal Mergers'.
    Quotes are removed only as a pair around the whole title with no other
    quote of that kind inside ('"A" and "B"' is left alone).
    """
    title = (title or '').strip()
    for _ in range(2):
        title = _TITLE_TRAILING_PUNCT.sub('', title).strip()
        if len(title) >= 3 and title[0] in _QUOTE_PAIRS:
            close = _QUOTE_PAIRS[title[0]]
            inner = title[1:-1] if title[-1] == close else None
            if inner is not None and title[0] not in inner and close not in inner:
                title = inner.strip()
    return title


def _strip_final_period(title: str) -> str:
    m = _TITLE_FINAL_PERIOD.search(title)
    if not m or (m.group('word') or '').casefold() in _ABBREVIATIONS:
        return title
    return title[:-1].rstrip()


# Typographic ligatures (PDF copy-paste: "Justiﬁed") and invisible characters
# (soft hyphen, zero-width space/joiners, BOM) that pages leave in titles.
_LIGATURES = str.maketrans({'ﬀ': 'ff', 'ﬁ': 'fi', 'ﬂ': 'fl', 'ﬃ': 'ffi', 'ﬄ': 'ffl', 'ﬅ': 'st', 'ﬆ': 'st'})
_INVISIBLE = re.compile('[\u200b\u2060\ufeff]')
# A soft hyphen marks a possible line break; dropped between letters, or a
# written hyphen before a capital or a space ("No\u00adConfidence", "Ost\u00ad und"). After Â-ß or a C1/Latin-1
# symbol it is a byte of UTF-8 read as Latin-1 ("Ã\u00ad" is "í"): left for the
# mojibake repair.
_SOFT_HYPHEN = re.compile('(?<![\u0080-\u00df])\u00ad')
# Zero-width (non-)joiners spell words in Persian, Arabic and Indic scripts;
# between Latin letters, spaces or punctuation they are noise.
_ZW_JOINER = re.compile('(?<![^\x00-\u024f])[\u200c\u200d](?![^\x00-\u024f])')
# A co-author note the page appends to the title: "(joint with G. Bergantiños)".
_JOINT_WITH_SUFFIX = re.compile(r'\s*[\(\[]\s*joint\s+(?:work\s+)?with\s[^()\[\]]*[\)\]]\s*$', re.IGNORECASE)
_WITH_SUFFIX = re.compile(r'\s*\(\s*with\s+([^()]*)\)\s*$', re.IGNORECASE)


def normalize_title_characters(title: str) -> str:
    """Spell out ligatures and drop invisible characters."""
    title = _INVISIBLE.sub('', (title or '').translate(_LIGATURES))
    title = _ZW_JOINER.sub('', title)
    def soft(m):
        before = title[m.start() - 1] if m.start() > 0 else ''
        after = title[m.end()] if m.end() < len(title) else ''
        # "No\u00adConfidence", "Ost\u00ad und West": a written hyphen
        return '-' if before.isalpha() and (after.isupper() or after == ' ') else ''
    return _SOFT_HYPHEN.sub(soft, title)


def strip_coauthor_note(title: str, authors) -> str:
    """Drop a co-author note the page appends to a title: "(joint with
    G. Bergantiños)", or "(with Ryan Mather)" when every name word in it is
    an author's. "(with Stata package)" or "(with Chinese Characteristics)"
    stay: they are part of the title. Changes the title hash, so the saver
    renames a row stored with the note (PaperSaver).
    """
    stripped = _JOINT_WITH_SUFFIX.sub('', title or '')
    if stripped and stripped != title:
        return strip_title_wrapping(stripped)
    m = _WITH_SUFFIX.search(title or '')
    if not m or not authors:
        return title
    author_words = set()
    for author in authors:
        for part in author or ():
            author_words.update(re.findall(r'[^\W\d_]{2,}', unicodedata.normalize('NFC', part or '').casefold()))
    words = [w for w in re.findall(r'[^\W\d_]{2,}', m.group(1).casefold()) if w not in ('and', 'et', 'al')]
    if words and all(w in author_words for w in words) and m.start() > 0:
        return strip_title_wrapping(title[:m.start()])
    return title


def clean_title(title: str) -> str:
    """Strip metadata annotations and ensure title starts with uppercase."""
    title = normalize_title_characters(title)
    title = _TITLE_METADATA_SUFFIXES.sub('', title)
    title = _TITLE_BRACKET_SUFFIXES.sub('', title)
    title = _ARCHIVE_LABEL.sub('', title)
    title = _SUMMARY_LABEL.sub('', title)
    title = _strip_final_period(strip_title_wrapping(title))
    if title and title[0].islower():
        title = title[0].upper() + title[1:]
    return title


# An editorial or a special issue's introduction, not a paper:
# "Green Finance: The Macro Perspective — Editorial".
_EDITORIAL_TITLE = re.compile(
    r"(?:^|[\s:—–-])editorial(?:\s+introduction)?\s*$|^editorial\s*[:—–-]"
    r"|^(?:guest\s+)?editors?[’']?\s*(?:introduction|note|preface)\b"
    r"|^introduction\s+to\s+(?:the\s+)?special\s+(?:issue|section)\b",
    re.IGNORECASE,
)
# "The Economics of the Editorial" is a paper about editorials.
_EDITORIAL_AS_NOUN = re.compile(r"\b(?:the|an?|of|on|in|and|for|to|with)\s+editorial\s*$", re.IGNORECASE)


def is_editorial_title(title: str) -> bool:
    title = (title or '').strip()
    return bool(_EDITORIAL_TITLE.search(title)) and not _EDITORIAL_AS_NOUN.search(title)


# A planned book listed under a placeholder name: "After a Decade: ...
# (tentative book title)".
_TENTATIVE_BOOK = re.compile(r'[(\[]\s*(?:tentative|working|provisional)\s+book\s+title\s*[)\]]', re.IGNORECASE)


_LINK_LABEL = re.compile(r"[^\s:.?!]+[?!]?\s+paper|(?:published|working)\s+papers", re.IGNORECASE)


def validate_publication(pub: dict) -> bool:
    """Return False for garbage extractions that should be silently dropped."""
    title = pub.get('title', '')
    authors = pub.get('authors', [])
    draft_url = pub.get('draft_url') or ''

    title_lower = title.lower().strip()
    if not has_title_identity(title):
        return False

    if is_editorial_title(title) or _TENTATIVE_BOOK.search(title):
        return False

    # A link's label, not a title: "our LinkedOut Paper (with ...)"
    if (_LINK_LABEL.fullmatch(title.strip())
            and not any(pub.get(k) for k in ('venue', 'status', 'year', 'abstract'))):
        return False

    # Reject empty or very short titles (< 5 chars) unless they have venue/status
    if len(title_lower) < 5 and not pub.get('venue') and not pub.get('status'):
        return False

    # Reject titles that are website elements (exact match after stripping trailing period)
    if title_lower.rstrip('.') in _WEBSITE_NOISE:
        return False

    # Reject LLM hallucinations and website snippets
    if any(pattern in title_lower for pattern in _GARBAGE_PATTERNS):
        return False

    # Reject copyright notices
    if title_lower.startswith('©') or title_lower.startswith('(c)'):
        return False

    # Reject if any author has empty first name or initial-only last name
    for author in authors:
        if not author or len(author) < 2:
            continue
        first = author[0].strip() if author[0] else ""
        last = author[-1].strip() if author[-1] else ""
        if not first:
            return False
        if re.match(r'^[A-Za-z]\.?$', last):
            return False

    # Reject GitHub as venue
    venue = (pub.get('venue') or '').lower()
    if 'github' in venue:
        return False

    # GitHub exclusion: reject draft URLs pointing to github.com (not github.io)
    if 'github.com' in draft_url.lower() and 'github.io' not in draft_url.lower():
        return False

    # Software/package title indicators
    if any(indicator in title_lower for indicator in _SOFTWARE_INDICATORS):
        return False

    # Collect last names (stripped, lowered)
    last_names = []
    for author in authors:
        if not author:
            continue
        last = author[-1].strip().lower() if author else ''
        if last:
            last_names.append(last)

    # Minimum author quality: reject if ALL last names are < 2 chars
    if last_names and all(len(ln) < 2 for ln in last_names):
        return False

    # Author-title overlap: reject if 2+ non-stopword last names appear in the title
    title_words = set(re.sub(r'[^a-z\s]', '', title_lower).split())
    overlap_count = sum(
        1 for ln in last_names
        if ln in title_words and ln not in _STOPWORDS and len(ln) >= 2
    )
    if overlap_count >= 2:
        return False

    return True


def _normalize_for_token_match(text: str) -> str:
    from backend.pipeline.feed_events import _normalize_for_matching
    return _normalize_for_matching(text)


def verify_title_in_html(title: str, html_text: str, *, _norm_html: str | None = None) -> bool:
    """Return True if the extracted title plausibly appears in the source HTML.

    Pass _norm_html to avoid re-normalizing the same HTML for every title on a page.
    """
    norm_title = _normalize_for_token_match(title)
    norm_html = _norm_html if _norm_html is not None else _normalize_for_token_match(html_text)

    if not has_title_identity(title):
        return False

    if norm_title in norm_html:
        return True

    title_tokens = [t for t in norm_title.split() if len(t) >= 4]

    if len(title_tokens) <= 3:
        return False

    html_all_tokens = norm_html.split()
    window_size = len(title_tokens) + 1

    best_ratio = 0.0
    for i in range(max(0, len(html_all_tokens) - window_size + 1)):
        window = set(html_all_tokens[i:i + window_size])
        matches = sum(1 for t in title_tokens if t in window)
        ratio = matches / len(title_tokens)
        if ratio > best_ratio:
            best_ratio = ratio

    return best_ratio >= 0.80


_EDITORIAL_LABELS = {
    'revise_and_resubmit': re.compile(
        r'\br\s*&\s*r\b|\brevis(?:e|ed|ion)\s*(?:and|&)\s*resubmit\w*\b|'
        r'\brevisions?\s+requested\b', re.I),
    'reject_and_resubmit': re.compile(r'\breject(?:ed|ion)?\s*(?:and|&)\s*resubmit\w*\b', re.I),
    'accepted': re.compile(r'\b(?:accepted|forthcoming|in\s+press)\b', re.I),
}
_NEGATED_EDITORIAL_LABEL = re.compile(
    r'\b(?:not|never|no)\s+(?:(?:yet|received|given|been|invited|to|an?|for|under)\s+){0,5}'
    r'(?:r\s*&\s*r\b|revis(?:e|ed|ion)\s*(?:and|&)\s*resubmit\w*\b|'
    r'revisions?\s+requested\b|accepted\b|forthcoming\b|in\s+press\b)', re.I,
)


def _verified_entry_quote(pub: dict, key: str, source_text: str, other_titles: tuple[str, ...]) -> str:
    """Evidence must quote a short source entry containing this paper's title."""
    quote = pub.get(key) or ''
    if not quote or len(quote) > 1200:
        return ''
    norm_quote = _normalize_for_token_match(quote)
    norm_title = _normalize_for_token_match(pub.get('title') or '')
    if not norm_title or norm_title not in norm_quote:
        return ''
    if any(title != norm_title and title in norm_quote for title in other_titles if title):
        return ''
    if norm_quote not in _normalize_for_token_match(source_text):
        return ''
    return quote


def verify_publication_evidence(pub: dict, source_text: str, other_titles: tuple[str, ...] = ()) -> None:
    """Discard unsupported editorial claims without lowering existing DB status."""
    status = pub.get('status')
    if status in _EDITORIAL_LABELS:
        quote = _verified_entry_quote(pub, 'status_evidence', source_text, other_titles)
        decision = re.sub(re.escape(pub['title']), '', quote, count=1, flags=re.I)
        if not _EDITORIAL_LABELS[status].search(decision) or _NEGATED_EDITORIAL_LABEL.search(decision):
            logging.info("Suppressed unsupported %s claim: %s", status, pub['title'])
            pub['status'] = None
    if is_working_paper_series(pub.get('venue')):
        if pub.get('status') in _EDITORIAL_LABELS:
            # An explicit editorial decision can coexist with a working-paper copy.
            pub['venue'] = None
        elif pub.get('status') == 'published':
            pub['status'] = 'working_paper'

    quote = _verified_entry_quote(pub, 'authors_evidence', source_text, other_titles)
    norm_quote = _normalize_for_token_match(quote)
    norm_title = _normalize_for_token_match(pub.get('title') or '')
    after_title = norm_quote.partition(norm_title)[2].strip() if norm_title else ''
    # "with X" lists coauthors and deliberately does not exclude the page owner.
    if re.match(r'(?:(?:19|20)\d{2}\s+)?(?:by|authors)\s', after_title):
        pub['_authors_complete'] = True
        pub['authors'] = [
            author for author in pub.get('authors', [])
            if author and f" {_normalize_for_token_match(author[-1])} " in f" {after_title} "
        ]


_MERGE_FILL_FIELDS = ('year', 'venue', 'draft_url', 'abstract')


def _richness(pub: dict) -> tuple[int, int, int]:
    """Sort key for the record to keep: filled fields first, then on a tie
    a status backed by a verified evidence quote, then one with a venue.

    Without the tie-breaks the first record won a tie, so an extraction
    from a chunk that cut the entry before its "Accepted at ..." line could
    replace the supported status of the same paper from the next chunk.
    """
    fields = ('year', 'venue', 'status', 'draft_url', 'abstract')
    filled = sum(1 for f in fields if pub.get(f)) + (1 if pub.get('authors') else 0)
    evidenced = 1 if pub.get('status') and pub.get('status_evidence') else 0
    return filled, evidenced, 1 if pub.get('venue') else 0


def merge_publications(pubs: list[dict], key_fields: tuple[str, ...] = ()) -> list[dict]:
    """Merge duplicate extractions of one paper, keeping page order.

    Chunks overlap at seams and a page may list a paper twice, so the same
    title can come back from more than one call. Titles are matched by the
    title hash papers are stored under. The fuller record wins; it takes
    missing year/venue/link/abstract from the other, and a status (with its
    evidence) only if it has none, so a status is never paired with another
    entry's evidence. key_fields (e.g. 'change_type') keep records apart.
    """
    merged: dict[tuple, dict] = {}
    for index, pub in enumerate(pubs):
        title = clean_title(pub.get('title') or '')
        try:
            title_key = compute_title_hash(title)
        except ValueError:
            # No letters left after cleaning: keep the record, unmerged.
            title_key = ('unmerged', index)
        key = tuple(pub.get(f) for f in key_fields) + (title_key,)
        seen = merged.get(key)
        if seen is None:
            merged[key] = pub
            continue
        base, other = (pub, seen) if _richness(pub) > _richness(seen) else (seen, pub)
        base = dict(base)
        for field in _MERGE_FILL_FIELDS:
            if not base.get(field) and other.get(field):
                base[field] = other[field]
        if not base.get('status') and other.get('status'):
            base['status'] = other['status']
            base['status_evidence'] = other.get('status_evidence')
        if len(other.get('authors') or []) > len(base.get('authors') or []):
            base['authors'] = other['authors']
            base.pop('_authors_complete', None)
            if other.get('_authors_complete'):
                base['_authors_complete'] = True
        merged[key] = base
    return list(merged.values())


_EVIDENCE_INSTRUCTIONS = """\
- status_evidence: for accepted, revise_and_resubmit, or reject_and_resubmit, copy ONE CONTIGUOUS verbatim excerpt from THIS paper's entry containing BOTH its title and its explicit editorial decision. Include EVERY word between the title and decision, including any authors/byline, date, or other intervening text. Do not join separate excerpts, omit words, insert ellipses, or paraphrase. For example, if the source says "Title / Authors: Jane Example / R&R", the quote must include "Authors: Jane Example", not just "Title / R&R". Otherwise null. Generic "under revision", "revised", "under review", or "submitted" is NOT an R&R decision. Never infer R&R from these phrases. A journal may legitimately be undisclosed; preserve an explicit R&R even then, with venue null. Working paper series distribute papers and cannot issue journal R&R or acceptance decisions; do not use their names as the editorial venue.
- authors_evidence: quote a verbatim excerpt containing this paper's title and an explicit complete "Authors:" or "by" byline, if shown; otherwise null. A list introduced by "with" contains coauthors only, not a complete byline. Ignore unrelated publications in site navigation, footer recommendations, or news widgets."""


_CHANGE_OUTPUT_FIELDS = """\
For each change, provide:
- change_type: one of "new_paper", "status_change", "title_change", "removed"
- title: the publication title (current/new version), copied verbatim from the page
- authors: a list of [first_name, last_name] pairs, one per person, family name in last_name even when the page writes it first; only names from the paper's byline (never from the site's title or address), and no "Unknown" or "null" placeholders
- year, venue, draft_url, abstract: from the NEW version (or OLD version for "removed")
- status: one of "published", "accepted", "revise_and_resubmit", "reject_and_resubmit", "working_paper", "work_in_progress", or null. Use "work_in_progress" ONLY for early-stage research under explicit "Work in Progress" / "Research in Progress" sections without a working paper series. If a paper has a working paper series (e.g. "NBER WP", "CEPR Discussion Paper"), use "working_paper" unless a separate explicit journal decision is stated. Default to "working_paper" for unpublished papers when neither signal is present.
- old_status: previous status (for status_change only)
- old_title: previous title (for title_change only)""" + '\n' + _EVIDENCE_INSTRUCTIONS


class Publication:
    @staticmethod
    def extract_relevant_html(html_content: str) -> str:
        """Extract the relevant parts of the HTML, preserving hyperlinks as inline text.

        Converts <a href="URL">text</a> to 'text (URL)' before stripping HTML,
        so the LLM can see draft/paper URLs that would otherwise be lost.
        """
        from backend.pipeline.html_fetcher import HTMLFetcher
        return HTMLFetcher.extract_text_content(html_content, include_links=True)

    @staticmethod
    def build_extraction_prompt(text_content: str, url: str,
                                part: tuple[int, int, str | None] | None = None) -> str:
        """Build the LLM prompt for publication extraction.

        part is (index, total, section) when the page was split into chunks;
        section is the publication-section heading in effect where the chunk
        starts, which the status rules below rely on.
        """
        part_note = ''
        if part is not None:
            index, total, section = part
            part_note = (
                f"\nThe page is long, so its content is given in {total} consecutive parts, split between entries. "
                f"This is part {index} of {total}. Extract the publications whose entries appear in this part."
            )
            if section:
                part_note += (
                    f' The page section in effect at the start of this part is "{section}"; '
                    "treat it as the section header for entries before the next header in this part."
                )
            part_note += '\n'
        return f"""Extract all academic publications from the following researcher page content from {url}.
{part_note}
For each publication, extract:
- title: the full publication title, copied EXACTLY as it appears on the page. Do not add subtitles, correct spelling, or reword. Do not use your prior knowledge of the paper — only extract what is written in the content below.
- authors: a list of [first_name, last_name] pairs, one pair per person, in the order the page lists them. Use full first names when available (e.g., "John" not "J."). If only an initial appears, use it as given. When the page writes the family name first ("Tingley, D.", "Barbier E.B."), still put the family name in last_name. Take names only from the paper's byline: never build an author from the site's title, the page address or a handle, and leave out an author the page does not name (never write "Unknown" or "null").
- year: the year associated with this paper as a 4-digit string. Use the publication year, working paper release year, revision date, or most recent year shown near the paper entry. Only return null if no year appears anywhere near the paper entry.
- venue: journal or conference name, or null if unknown
- status: one of "published", "accepted", "revise_and_resubmit", "reject_and_resubmit", "working_paper", "work_in_progress", or null if unknown. Determine status using these rules in priority order:
  1. Paper-level labels FIRST (e.g., "Forthcoming" means "accepted", NOT "published"; "NBER Working Paper No. 12345" or "HBS Working Paper" means "working_paper" unless a separate explicit journal decision is stated).
  2. Section headers as FALLBACK if no paper-level label exists: "Working Papers" or "Discussion Papers" → "working_paper". "Work in Progress", "Works in Progress", "Research in Progress", "Selected Work in Progress" → "work_in_progress".
  3. When NEITHER signal is present (no working paper series AND no clear section header), default to "working_paper" for unpublished papers.
  Use "work_in_progress" ONLY for early-stage research that lacks a formal working paper series affiliation — papers listed under explicit "Work in Progress" sections, typically without a working paper number or institutional series. Use "reject_and_resubmit" ONLY if the page explicitly says rejected and invited to resubmit. Ordinary "R&R" means "revise_and_resubmit".
- draft_url: a URL to a PDF, SSRN, NBER, or working paper version, or null if not available
- abstract: the paper abstract, or null if not shown on the page
{_EVIDENCE_INSTRUCTIONS}

IMPORTANT: Extract titles VERBATIM from the page content. Do not use your knowledge of papers to add subtitles, correct titles, or fill in information not present on the page. If no publications are found, return an empty list.
Items listed under a Media, Press, Interviews, Blog or Op-eds heading (in any language, e.g. "Presse", "I media", "Columna de Opinión") are press coverage, not publications: skip them. Talks, lectures, presentations, papers by others the researcher discussed, chairing or moderating a session, newspaper articles, magazine articles and op-eds, news posts or announcements about a paper ("Our paper on ... is now published"), editorials and introductions to a special issue, and courses and teaching are not publication entries either: skip them.

Content:
{text_content[:CONTENT_MAX_CHARS]}"""

    _SEGMENT_RE = re.compile(
        r'(?<=[.!?])\s+(?=[^\W\d_])'  # sentence boundary before a Unicode letter
        r'|(?<=[。！？；])\s*'          # CJK punctuation need not be followed by spaces
        r'|(?<=\n)'                  # existing newline
        r'|(?<=\s)(?=(?:'            # before common section headers
        r'Abstract|Working [Pp]aper|Publications?|Research'
        r'|Forthcoming|Accepted|References|Slides|Codes'
        r')\b)',
    )

    @staticmethod
    def _segment_text(text: str) -> list[str]:
        """Split page text into diff-friendly segments.

        Stored page text is often a single long line. Splitting on sentence
        boundaries produces meaningful chunks so difflib can isolate the
        actual change instead of replacing the entire line.
        """
        parts = Publication._SEGMENT_RE.split(text)
        return [p + '\n' for p in parts if p]

    @staticmethod
    def _compute_compact_diff(old_text: str, new_text: str, context_lines: int = 10) -> str | None:
        """Compute a unified diff between old and new text.

        Returns the diff string, or None if the diff is larger than the new
        text alone (meaning the page was substantially rewritten and sending
        the full texts would be more token-efficient).

        Returns "" (empty string) when the texts are identical.
        """
        old_lines = Publication._segment_text(old_text)
        new_lines = Publication._segment_text(new_text)

        # Scale context down for short pages so it doesn't swallow the
        # whole document. For a 20-segment page, n=10 means 100% context.
        n_segments = max(len(old_lines), len(new_lines))
        ctx = min(context_lines, max(3, n_segments // 4))

        diff_lines = list(difflib.unified_diff(
            old_lines, new_lines,
            fromfile='OLD', tofile='NEW',
            n=ctx,
        ))

        if not diff_lines:
            return ""

        diff_text = "".join(diff_lines)

        # Fall back to full prompt if the diff is larger than the new text
        if len(diff_text) > len(new_text):
            return None

        return diff_text

    @staticmethod
    def _build_compact_diff_prompt(diff_text: str, url: str) -> str:
        """Build the LLM prompt using a compact unified diff."""
        return f"""I have a unified diff of changes to a researcher's publication page at {url}.

The diff is in unified diff format:
- Lines starting with "---" and "+++" are file headers (OLD and NEW versions)
- Lines starting with "@@" indicate the position of each change hunk
- Lines starting with "-" were REMOVED from the old version
- Lines starting with "+" were ADDED in the new version
- Lines with no prefix are unchanged context lines

Analyze this diff and identify ALL changes to academic publications:

1. **new_paper**: A publication that appears in added lines but not in removed/context lines.
2. **status_change**: A publication whose status or section changed (e.g. moved from "Working Papers" to "Publications", or gained "forthcoming"/"accepted"). Set old_status to the previous status.
3. **title_change**: A publication whose title was modified. Set old_title to the previous title.
4. **removed**: A publication that appears only in removed lines and is not present in added/context lines.

If a paper moved sections (e.g. "Working Papers" to "Refereed Publications", or "Work in Progress" to "Working Papers"), that is a status_change, NOT a new_paper.

IMPORTANT: Ignore changes to navigation, dates, layout, boilerplate, or non-publication content. Only report changes that affect academic publications.

Do NOT report publications that are unchanged (appearing only in context lines).

DIFF:
{diff_text[:CONTENT_MAX_CHARS]}

{_CHANGE_OUTPUT_FIELDS}

If no publication changes were detected, return an empty changes list."""

    @staticmethod
    def _build_full_diff_prompt(old_text: str, new_text: str, url: str) -> str:
        """Build the full old+new LLM prompt (fallback for large rewrites)."""
        return f"""I have two versions of a researcher's publication page at {url}.
Compare the OLD and NEW versions and identify ALL changes to publications:

1. **new_paper**: A publication that appears in NEW but is completely absent from OLD.
2. **status_change**: A publication that existed in OLD but moved sections (e.g. from "Working Papers" to "Publications", or "Work in Progress" to "Working Papers"), or gained a venue/status it didn't have before. Set old_status to the previous status. IMPORTANT: Determine status from paper-level labels FIRST (e.g., "Forthcoming" means "accepted", NOT "published"; a working paper series means "working_paper"). Only fall back to section headers if no paper-level label exists.
3. **title_change**: A publication whose title was modified. Set old_title to the previous title. Only report if the core title text actually changed — ignore differences in capitalization, punctuation, or bracketed annotations.
4. **removed**: A publication that was in OLD but is completely absent from NEW.

If a paper moved from "Working Papers" to "Refereed Publications", or from "Work in Progress" to "Working Papers", or gained "forthcoming"/"accepted", that is a status_change, NOT a new_paper.

IMPORTANT: Copy all titles EXACTLY as they appear on the page — verbatim. Do not use your prior knowledge of papers to add subtitles, correct titles, or fill in information not present. Do NOT report publications that are identical in both versions.

Use "reject_and_resubmit" ONLY if the page explicitly says rejected and invited to resubmit for the specific paper. Ordinary "R&R" means "revise_and_resubmit".

OLD VERSION:
{old_text[:CONTENT_MAX_CHARS]}

NEW VERSION:
{new_text[:CONTENT_MAX_CHARS]}

{_CHANGE_OUTPUT_FIELDS}

If no changes were detected, return an empty changes list."""

    @staticmethod
    def build_diff_extraction_prompt(old_text: str, new_text: str, url: str) -> str:
        """Build the LLM prompt for diff-based change detection.

        Tries a compact unified diff first (much smaller token footprint).
        Falls back to the full old+new prompt when the diff is larger than
        the new text (i.e. the page was substantially rewritten).
        """
        diff_text = Publication._compute_compact_diff(old_text, new_text)

        if diff_text is not None:
            if diff_text == "":
                # Texts are identical — tell the LLM there are no changes
                return (
                    f"The researcher's publication page at {url} has not changed. "
                    "The old and new versions are identical. "
                    "Return an empty changes list."
                )
            return Publication._build_compact_diff_prompt(diff_text, url)

        return Publication._build_full_diff_prompt(old_text, new_text, url)

    @staticmethod
    def try_extract_changes(old_text: str, new_text: str, url: str,
                            scrape_log_id: int | None = None) -> ExtractionLLMResult:
        """Detect publication changes by comparing old and new page text.

        Returns ExtractionLLMResult with pubs=None on LLM failure, pubs=[]
        when no changes detected. Each dict has a 'change_type' key.
        """
        prompts = Publication._diff_prompts(old_text, new_text, url)
        if prompts is None:
            logging.info("Rewritten page %s too large to compare in one call: "
                         "extracting the new version in chunks", url)
            return ExtractionLLMResult(pubs=None, needs_full_extraction=True)
        model = get_model()
        logging.info("Diff-extracting changes from %s using LLM (%s, %d call(s))", url, model, len(prompts))

        changes = []
        for index, prompt in enumerate(prompts):
            if index and EXTRACTION_DELAY_SECONDS > 0:
                time.sleep(EXTRACTION_DELAY_SECONDS)
            may_call, timeout = _call_timeout(url)
            if not may_call:
                return ExtractionLLMResult(pubs=None)
            result = extract_json(prompt, PublicationChangeList,
                                  max_tokens=EXTRACTION_MAX_OUTPUT_TOKENS, **_timeout_kwargs(timeout))
            _note_timeout(result)

            if result.usage is not None:
                log_llm_usage(
                    "diff_extraction", model, result.usage,
                    context_url=url, scrape_log_id=scrape_log_id,
                )

            if result.parsed is None and result.truncated:
                # The change list does not fit the output budget: re-extract
                # the new page in (smaller) parts instead of looping on it.
                logging.warning("Diff extraction output cut off for %s; extracting the page instead", url)
                return ExtractionLLMResult(pubs=None, needs_full_extraction=True)
            if result.parsed is None and getattr(result, "oversized", False):
                # Old + new text exceed the per-minute input quota: this
                # prompt is refused every time, so read the new page in chunks.
                logging.warning("Diff prompt for %s is over the input quota; extracting the page instead", url)
                return ExtractionLLMResult(pubs=None, needs_full_extraction=True)
            if result.parsed is None:
                logging.warning("Diff extraction returned no parsed result for %s", url)
                return ExtractionLLMResult(pubs=None, retry_after=result.retry_after,
                                           provider_error=result.provider_error)
            changes.extend(result.parsed.changes)

        validated = []
        norm_html = _normalize_for_token_match(new_text)
        entry_titles = tuple(_normalize_for_token_match(change.title) for change in changes)
        for change in changes:
            d = change.model_dump()
            if d['change_type'] == 'removed':
                validated.append(d)
            elif validate_publication(d):
                if not verify_title_in_html(d['title'], new_text, _norm_html=norm_html):
                    logging.info("HTML verification dropped change: '%s'",
                                 d.get('title', '<no title>')[:80])
                    continue
                verify_publication_evidence(d, new_text, entry_titles)
                validated.append(d)
            else:
                logging.info("Validation dropped change: %s", d.get('title', '<no title>'))
        if len(prompts) > 1:
            validated = merge_publications(validated, key_fields=('change_type',))
        return ExtractionLLMResult(pubs=validated)

    @staticmethod
    def _split_diff(diff_text: str, budget: int) -> list[str]:
        """Split a unified diff into parts of at most budget characters.

        Parts break between hunks; a hunk larger than the budget breaks
        between its lines, each piece keeping the file and hunk headers.
        """
        lines = diff_text.splitlines(keepends=True)
        header = ''.join(line for line in lines[:2] if line.startswith(('---', '+++')))
        hunks: list[list[str]] = []
        for line in lines[len(header.splitlines()):]:
            if line.startswith('@@') or not hunks:
                hunks.append([])
            hunks[-1].append(line)

        pieces: list[str] = []
        room = budget - len(header)
        for hunk in hunks:
            text = ''.join(hunk)
            if len(text) <= room:
                pieces.append(text)
                continue
            head = hunk[0] if hunk[0].startswith('@@') else ''
            body = hunk[1:] if head else hunk
            width = room - len(head) - 2
            split_body = []
            for line in body:
                # An over-long line is re-emitted as several lines with the same
                # +/-/space marker, so no text is cut.
                marker, content = line[:1], line[1:].rstrip('\n')
                while len(content) > width:
                    split_body.append(f"{marker}{content[:width]}\n")
                    content = content[width:]
                split_body.append(f"{marker}{content}\n")
            current = head
            for line in split_body:
                if len(current) + len(line) > room and current != head:
                    pieces.append(current)
                    current = head
                current += line
            pieces.append(current)

        parts: list[str] = []
        current = ''
        for piece in pieces:
            if current and len(current) + len(piece) > room:
                parts.append(header + current)
                current = ''
            current += piece
        if current:
            parts.append(header + current)
        return parts

    @staticmethod
    def _diff_prompts(old_text: str, new_text: str, url: str) -> list[str] | None:
        """Prompts for diff extraction, each within the per-call budget.

        A page within the budget gets the single prompt it always did. For a
        longer page only the changed sections are sent: the compact diff,
        split between hunks if needed. Returns None when the page was
        rewritten (diff larger than the page) and old + new do not fit one
        call, or when a prompt is over the per-minute input-token budget;
        extract_one_url then extracts the new page in chunks.
        """
        if len(old_text) <= CONTENT_MAX_CHARS and len(new_text) <= CONTENT_MAX_CHARS:
            prompts = [Publication.build_diff_extraction_prompt(old_text, new_text, url)]
        else:
            diff_text = Publication._compute_compact_diff(old_text, new_text)
            if diff_text is None:
                return None
            if diff_text == "":
                return [Publication.build_diff_extraction_prompt(old_text, new_text, url)]
            prompts = [Publication._build_compact_diff_prompt(part, url)
                       for part in Publication._split_diff(diff_text, CONTENT_MAX_CHARS)]
        # Old + new text of a rewritten page in a script that takes more
        # tokens per character (Cyrillic, CJK) can exceed the key's input
        # tokens per minute: the provider refuses such a prompt every time.
        if any(throttle.exceeds_minute_budget(throttle.estimate_prompt_tokens([{"content": p}]))
               for p in prompts):
            logging.info("Diff prompt for %s exceeds the per-minute input budget", url)
            return None
        return prompts

    @staticmethod
    def try_extract_publications(text_content: str, url: str, scrape_log_id: int | None = None,
                                 chunks: list | None = None) -> ExtractionLLMResult:
        """Extract publications via the LLM.

        chunks (backend.pipeline.chunking.Chunk) splits a long page into
        several calls whose results are merged; a page in one chunk, or no
        chunks, is a single call on text_content. Any failed call fails the
        whole page, so a partial list never reaches title reconciliation.

        Returns ExtractionLLMResult with pubs=None on LLM failure, pubs=[]
        when the page genuinely has no publications.
        """
        if not chunks or len(chunks) == 1:
            return Publication._extract_part(text_content, url, scrape_log_id, part=None)

        total = len(chunks)
        logging.info("Extracting %s in %d chunks", url, total)
        _extend_page_budget(total)
        pubs: list[dict] = []
        dense = False
        for index, chunk in enumerate(chunks, start=1):
            if index > 1 and EXTRACTION_DELAY_SECONDS > 0:
                time.sleep(EXTRACTION_DELAY_SECONDS)
            part = (index, total, chunk.section)
            extract = Publication._extract_part
            if dense and len(chunk.text) >= _MIN_SPLIT_CHARS:
                # An earlier chunk's answer did not fit one call: this page's
                # entries are dense, so don't spend a timeout finding out again.
                extract = Publication._extract_halves
            result = extract(chunk.text, url, scrape_log_id, part)
            if (result.pubs is None and result.retry_after is not None
                    and result.retry_after <= _CHUNK_RATE_LIMIT_WAIT_SECONDS):
                # A per-minute token limit hit mid-page: wait once rather than
                # discard the chunks already extracted.
                logging.info("Chunk %d/%d rate limited for %s; retrying in %.0fs",
                             index, total, url, result.retry_after)
                time.sleep(result.retry_after)
                result = extract(chunk.text, url, scrape_log_id, part)
            if result.pubs is None:
                logging.warning("Chunk %d/%d failed for %s; page will be retried", index, total, url)
                return result
            if result.split and not dense:
                dense = True
                _extend_page_budget(index + 2 * (total - index))
            pubs.extend(result.pubs)
        return ExtractionLLMResult(pubs=merge_publications(pubs))

    @staticmethod
    def _extract_part(text: str, url: str, scrape_log_id: int | None,
                      part: tuple[int, int, str | None] | None, depth: int = 0,
                      folded: bool = False) -> ExtractionLLMResult:
        """One extraction call; if its output is cut off at max_tokens or the
        call times out, split the text in two between sentences and extract
        both halves.

        Retrying the same input would be cut off again (the audit found pages
        retried 50-60 times this way). Each half is verified against its own
        text; the halves' results are merged by title.

        A timeout on short text is a degenerate loop rather than a long
        answer (see _LOOP_SUSPECT_MAX_CHARS): the text is first retried once
        with its letters folded to ASCII, unless most of its non-ASCII
        letters are not Latin (folding leaves Cyrillic or CJK as it is).
        A prompt refused as larger than the per-minute input quota is split
        the same way.
        """
        result = Publication._extract_publications_call(text, url, scrape_log_id, part=part)
        if not (result.truncated or getattr(result, "oversized", False)):
            return result
        if (result.truncated and not folded and len(text) <= _LOOP_SUSPECT_MAX_CHARS
                and not _mostly_non_latin(text)):
            ascii_text, origin = _fold_to_ascii(text)
            if ascii_text != text:
                logging.info("Output cut off for %s (%d chars), too short to be a long answer; "
                             "retrying with letters folded to ASCII", url, len(text))
                retry = Publication._extract_publications_call(ascii_text, url, scrape_log_id, part=part)
                restored = ([_restore_publication_spelling(pub, ascii_text, origin, text)
                             for pub in retry.pubs] if retry.pubs is not None else None)
                if restored is not None and all(pub is not None for pub in restored):
                    return ExtractionLLMResult(pubs=restored)
                if restored is None and not retry.truncated:
                    return retry
                if restored is not None:
                    # A title or author word has two spellings on the page
                    # (Müller and Muller): never store the ASCII form. The
                    # halves are read in the page's own spelling instead.
                    logging.warning("Could not restore the spelling of every title and author for %s; "
                                    "extracting the original text in halves", url)
                # Neither halves of a cut-off ASCII retry (not a loop on
                # letters) nor of an ambiguous one try folding again.
                folded = True
        if depth >= _MAX_TRUNCATION_SPLITS or len(text) < _MIN_SPLIT_CHARS:
            return result
        from backend.pipeline.chunking import split_in_two
        if len(split_in_two(text)) < 2:
            return result
        logging.info("Output cut off for %s (%d chars); extracting in 2 smaller parts", url, len(text))
        return Publication._extract_halves(text, url, scrape_log_id, part, depth, folded)

    @staticmethod
    def _extract_halves(text: str, url: str, scrape_log_id: int | None,
                        part: tuple[int, int, str | None] | None, depth: int = 0,
                        folded: bool = False) -> ExtractionLLMResult:
        """Extract the two halves of text (split between sentences) and merge them."""
        from backend.pipeline.chunking import split_in_two
        halves = split_in_two(text)
        if len(halves) < 2:
            return Publication._extract_part(text, url, scrape_log_id, part, depth, folded)
        section = part[2] if part else None
        pubs: list[dict] = []
        for index, half in enumerate(halves, start=1):
            if EXTRACTION_DELAY_SECONDS > 0:
                time.sleep(EXTRACTION_DELAY_SECONDS)
            sub_part = (index, len(halves), section)
            sub = Publication._extract_part(half, url, scrape_log_id, sub_part, depth + 1, folded)
            if sub.pubs is None:
                return sub
            pubs.extend(sub.pubs)
        return ExtractionLLMResult(pubs=merge_publications(pubs), split=True)

    @staticmethod
    def _extract_publications_call(text_content: str, url: str, scrape_log_id: int | None = None,
                                   part: tuple[int, int, str | None] | None = None) -> ExtractionLLMResult:
        """One extraction call; titles and evidence are verified against text_content."""
        prompt = Publication.build_extraction_prompt(text_content, url, part=part)
        model = get_model()
        logging.info(f"Extracting publications from {url} using LLM ({model})")

        may_call, timeout = _call_timeout(url)
        if not may_call:
            return ExtractionLLMResult(pubs=None)
        result = extract_json(prompt, PublicationExtractionList, max_tokens=EXTRACTION_MAX_OUTPUT_TOKENS,
                              **_timeout_kwargs(timeout))
        _note_timeout(result)

        if result.usage is not None:
            log_llm_usage(
                "publication_extraction", model, result.usage,
                context_url=url, scrape_log_id=scrape_log_id,
            )

        if result.parsed is None:
            logging.warning(f"Publication extraction returned no parsed result for {url}")
            return ExtractionLLMResult(pubs=None, retry_after=result.retry_after,
                                       truncated=result.truncated,
                                       provider_error=result.provider_error,
                                       oversized=getattr(result, "oversized", False))

        validated = []
        norm_html = _normalize_for_token_match(text_content)
        entry_titles = tuple(_normalize_for_token_match(pub.title) for pub in result.parsed.publications)
        for pub in result.parsed.publications:
            d = pub.model_dump()
            if not validate_publication(d):
                logging.info(f"Validation dropped: {d.get('title', '<no title>')}")
                continue
            if not verify_title_in_html(d['title'], text_content, _norm_html=norm_html):
                logging.info("HTML verification dropped: '%s' (not found in source)",
                             d.get('title', '<no title>')[:80])
                continue
            verify_publication_evidence(d, text_content, entry_titles)
            validated.append(d)
        return ExtractionLLMResult(pubs=validated)

    @staticmethod
    def extract_publications(text_content: str, url: str, scrape_log_id: int | None = None) -> list[dict]:
        """Legacy wrapper: failure collapses to [] (kept for scheduler/batch callers)."""
        result = Publication.try_extract_publications(text_content, url, scrape_log_id=scrape_log_id)
        return result.pubs if result.pubs is not None else []
