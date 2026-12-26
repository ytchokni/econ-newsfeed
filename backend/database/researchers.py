"""Researcher data access: find/create, URL management, CSV import, search."""
from __future__ import annotations

import csv
import json
import logging
import os
import re
import threading
import unicodedata
from contextlib import contextmanager

from backend.database.connection import execute_query, fetch_one, fetch_all, get_connection
from backend.database.garbled_names import repair_text
from backend.database.identity import (
    given_tokens_match, merge_researcher_into, same_person, split_name, strip_repeated_surname,
)
from backend.database.llm import log_llm_usage
from backend.database.optouts import name_optout_query, url_not_opted_out_sql, url_optout_query
from backend.database.extraction_queue import mark_long_rereads, mark_top5_venue_pages, prioritise
from backend.config import fix_encoding


from backend.database.search_helpers import (
    escape_like as _escape_like,
)
from backend.database import researcher_index as _researcher_index
from backend.database.institutions import institution_filter as _institution_filter
from backend.database.institutions import institution_id_for as _institution_id_for
from backend.institutions import split_institution_list
from backend.database.top_presets import (
    top5_publication_clause as _top5_publication_clause,
    top5_venue_clause as _top5_venue_clause,
    top20_affiliation_clause as _top20_affiliation_clause,
)


def refresh_has_top5_for(researcher_ids) -> None:
    """Recompute has_top5_pub for the given researchers.

    A researcher has a top-5 when they author a published or accepted paper in
    one of the five core journals (see ``backend.database.top_presets``).
    """
    ids = sorted({int(i) for i in researcher_ids})
    if not ids:
        return
    clause, params = _top5_publication_clause("p.venue", "p.status")
    placeholders = ", ".join(["%s"] * len(ids))
    execute_query(
        f"""UPDATE researchers r SET r.has_top5_pub = EXISTS(
                SELECT 1 FROM authorship a
                JOIN papers p ON p.id = a.publication_id
                WHERE a.researcher_id = r.id AND {clause}
            ) WHERE r.id IN ({placeholders})""",
        (*params, *ids),
    )


def _has_top5_target_sql() -> tuple[str, list[str]]:
    clause, params = _top5_publication_clause("p.venue", "p.status")
    return (
        "researchers r LEFT JOIN ("
        "SELECT DISTINCT a.researcher_id FROM authorship a "
        f"JOIN papers p ON p.id = a.publication_id WHERE {clause}"
        ") t5 ON t5.researcher_id = r.id"
    ), params


def has_top5_flag_changes() -> dict:
    """Count researchers whose stored has_top5_pub differs from the rule (read-only)."""
    from_sql, params = _has_top5_target_sql()
    tracked = "EXISTS (SELECT 1 FROM researcher_urls ru WHERE ru.researcher_id = r.id)"
    row = fetch_one(
        f"""SELECT
                COALESCE(SUM(r.has_top5_pub), 0) AS flagged_before,
                COALESCE(SUM(t5.researcher_id IS NOT NULL), 0) AS flagged_after,
                COALESCE(SUM(r.has_top5_pub AND t5.researcher_id IS NULL), 0) AS cleared,
                COALESCE(SUM(NOT r.has_top5_pub AND t5.researcher_id IS NOT NULL), 0) AS newly_set,
                COALESCE(SUM(r.has_top5_pub AND {tracked}), 0) AS tracked_before,
                COALESCE(SUM(t5.researcher_id IS NOT NULL AND {tracked}), 0) AS tracked_after
            FROM {from_sql}""",
        tuple(params),
    )
    return {k: int(v) for k, v in (row or {}).items()}


def refresh_all_has_top5() -> int:
    """Recompute has_top5_pub for every researcher; return the rows changed."""
    from_sql, params = _has_top5_target_sql()
    target = "(t5.researcher_id IS NOT NULL)"
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"UPDATE {from_sql} SET r.has_top5_pub = {target} "
                f"WHERE r.has_top5_pub <> {target}",
                tuple(params),
            )
            changed = cursor.rowcount
        conn.commit()
    return changed


def _strip_accents(s: str) -> str:
    """Remove diacritical marks: Gérard -> Gerard, Andrés -> Andres, Ø -> O."""
    return ''.join(
        c for c in unicodedata.normalize('NFKD', s)
        if not unicodedata.combining(c)
    )


_COMPOUND_INITIAL_RE = re.compile(r'([A-Za-z])\.(?=[A-Za-z])')


def _tokenize_name(name: str) -> list[str]:
    """Normalize and tokenize a first name for comparison.

    Strips accents, replaces hyphens with spaces, and splits compound
    initials (R.A. -> R. A.) before whitespace-tokenizing.
    """
    s = _strip_accents(name)
    s = s.replace('-', ' ')
    s = _COMPOUND_INITIAL_RE.sub(r'\1. ', s)
    return s.split()


_LOWERCASE_PARTICLES = frozenset({
    "de", "del", "della", "di", "du", "da", "das", "dos", "do",
    "el", "al", "la", "le", "les", "lo", "los", "las",
    "van", "von", "den", "der", "het", "ten", "ter",
    "bin", "ibn", "ben", "bint",
    "y", "e", "i",
    "af", "av", "op", "zu", "zum", "zur", "vom",
})


_INITIALS_RE = re.compile(r'^([^\W\d_]\.)+[^\W\d_]?\.?$', re.UNICODE)


def _capitalize_word(word: str) -> str:
    """Capitalize a single word, handling Mc/Mac/O' prefixes and initials."""
    if _INITIALS_RE.match(word):
        return word.upper()
    low = word.lower()
    if low.startswith("mc") and len(word) > 2:
        return "Mc" + word[2:].capitalize()
    if low.startswith("mac") and len(word) > 3 and word[3:4].isalpha():
        return "Mac" + word[3:].capitalize()
    if len(word) >= 2 and word[1] == "'":
        return word[0].upper() + "'" + word[2:].capitalize()
    return word.capitalize()


def join_split_capital(name: str) -> str:
    """Rejoin a word whose letters were spaced apart: "M onica" -> "Monica",
    "J a mes" -> "James", "M ue ller" -> "Mueller", "Dong W oo" -> "Dong Woo".

    Page text taken from drop caps or letter-spaced spans puts spaces inside a
    word. A lone capital followed by lowercase fragments is one word; joining
    stops at a capital or a particle, so "A de", "J van" and "P aul de" keep
    their particle.
    """
    if not name:
        return name
    tokens = name.split()
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if len(tok) == 1 and tok.isalpha() and tok.isupper():
            j = i + 1
            while (j < len(tokens) and tokens[j][:1].islower() and tokens[j][:1].isalpha()
                   and tokens[j].casefold() not in _LOWERCASE_PARTICLES):
                j += 1
            if j > i + 1:
                out.append(tok + "".join(tokens[i + 1:j]))
                i = j
                continue
        out.append(tok)
        i += 1
    joined = " ".join(out)
    return joined if joined != " ".join(tokens) else name


def is_initials_only(given: str | None) -> bool:
    """True for a given name made only of initials ("M.", "A. C.", "J.-P.")."""
    parts = [p for p in re.split(r"[\s.\-]+", given or "") if p]
    return bool(parts) and all(len(p) == 1 for p in parts)


def normalize_name_case(name: str) -> str:
    """Normalize capitalization of a researcher name component.

    Handles: ALL CAPS, all lowercase, Mc/Mac/O' prefixes,
    lowercase particles (van, de, von, …), hyphenated names.
    Leaves already-mixed-case names unchanged (e.g. "LeBlanc").
    """
    if not name or not name.strip():
        return name

    stripped = name.strip()

    if any('一' <= c <= '鿿' or '぀' <= c <= 'ヿ' or '가' <= c <= '힯' for c in stripped):
        return stripped

    if stripped == stripped.upper() or stripped == stripped.lower():
        parts = stripped.split()
        result = []
        for idx, part in enumerate(parts):
            hyph_parts = part.split("-")
            capitalized_hyph = []
            for hp in hyph_parts:
                if idx > 0 and hp.lower() in _LOWERCASE_PARTICLES:
                    capitalized_hyph.append(hp.lower())
                else:
                    capitalized_hyph.append(_capitalize_word(hp))
            result.append("-".join(capitalized_hyph))
        return " ".join(result)

    return stripped


def _strip_initial(name: str) -> str | None:
    """If name is a single letter optionally followed by '.', return that letter lowercase. Else None."""
    stripped = name.strip()
    if len(stripped) == 1 and stripped.isalpha():
        return stripped.lower()
    if len(stripped) == 2 and stripped[0].isalpha() and stripped[1] == '.':
        return stripped[0].lower()
    return None


def _tokens_match(a: str, b: str) -> bool:
    """True if two first-name tokens are compatible: equal, or one is an initial matching the other's first char."""
    if a.lower() == b.lower():
        return True
    init_a = _strip_initial(a)
    init_b = _strip_initial(b)
    if init_a is not None and init_b is not None:
        return init_a == init_b
    if init_a is not None:
        return init_a == b[0].lower()
    if init_b is not None:
        return init_b == a[0].lower()
    return False


def is_compatible_name(name_a: str, name_b: str) -> bool:
    """True if two first names are plausibly the same person.

    Tokenizes both (with accent stripping, hyphen normalization, and compound
    initial splitting), aligns shorter to longer positionally. Each token pair
    must be equal or one must be a single-char initial matching the other's
    first char. Prefix semantics: if all tokens in the shorter name match,
    returns True.

    Examples:
        is_compatible_name("M.", "Max")                  -> True
        is_compatible_name("R.A.", "Ronald A.")          -> True
        is_compatible_name("Gérard", "Gerard")           -> True
        is_compatible_name("Pei-Tha", "Pei Tha")        -> True
        is_compatible_name("Michael", "Max")             -> False
    """
    if not name_a or not name_b:
        return False
    tokens_a = _tokenize_name(name_a)
    tokens_b = _tokenize_name(name_b)
    if not tokens_a or not tokens_b:
        return False
    shorter, longer = (tokens_a, tokens_b) if len(tokens_a) <= len(tokens_b) else (tokens_b, tokens_a)
    for i, short_tok in enumerate(shorter):
        if i >= len(longer):
            return False
        if not _tokens_match(short_tok, longer[i]):
            return False
    return True


def is_abbreviation_of(name_a: str, name_b: str) -> bool:
    """True if one first name is a substring of the other (accent-insensitive).

    Catches nickname pairs like Chris/Christopher, Jon/Jonathan, Max/Maximilian
    where one form is literally contained in the other.
    """
    a = _strip_accents(name_a).lower().strip()
    b = _strip_accents(name_b).lower().strip()
    if not a or not b:
        return False
    return a in b or b in a


def matches_author_name(first_name: str, last_name: str, display_name: str) -> bool:
    """Match given names and the complete surname, never a surname alone.

    OpenAlex may include middle names or initials. Require its surname suffix
    to agree with the local surname before comparing the remaining given names.
    """
    surname = [s.casefold() for s in _tokenize_name(last_name)]
    display = _tokenize_name(display_name)
    if not surname or len(display) <= len(surname):
        return False
    if [s.casefold() for s in display[-len(surname):]] != surname:
        return False
    return is_compatible_name(first_name, ' '.join(display[:-len(surname)]))


# Placeholder words a model writes for a missing name part. The extraction
# schema asks for strings, so a missing surname comes back as the string
# "null": 1,298 researchers were stored as "<full name> Null" (Dec 2026).
# "Nan" is a real given name and surname, so it is not listed. A byline the
# page does not give is sometimes written as "Unknown" ("Zhiwei Unknown",
# "Author Unknown", Dec 2026) or "Anonymous"; neither is anyone's surname.
_NULL_NAMES = frozenset({"null", "none", "undefined", "n/a", "unknown", "anonymous",
                         # The field's own label, for an author the page names by surname only.
                         "first name", "last name", "firstname", "lastname", "first_name", "last_name", "given name"})


def is_null_name(value) -> bool:
    """True for None or a placeholder string such as "null" or "None"."""
    if value is None:
        return True
    return str(value).strip().strip("\"'").casefold() in _NULL_NAMES


# "y", "i" and "e" join two surnames ("Ortega y Gasset", "Foucault i
# Llopart", "Silva e Costa") only in lower case; a capital one is an initial
# ("James E Rauch", "Ming Y Chen", "Mary Ann E Smith").
_NAME_CONNECTORS = frozenset({"y", "i", "e"})

# "St. Clair", "Ste. Marie", "Sta. Cruz": a saint's name starts a surname and
# is never an initial ("Travis St. Clair" is not "Travis S. T. | Clair").
_SAINT_PARTICLES = frozenset({"st.", "st", "ste.", "ste", "sta.", "sta"})


def is_name_particle(token: str) -> bool:
    """A surname particle ("van", "de", "Di", "bin", "St.") or a lower-case connector ("y")."""
    low = token.lower()
    if low in _NAME_CONNECTORS:
        return token in _NAME_CONNECTORS
    return low in _LOWERCASE_PARTICLES or low in _SAINT_PARTICLES


def split_full_name(full_name: str) -> tuple[str, str] | None:
    """("A. Kovacs") -> ("A.", "Kovacs"); ("Ludwig van Beethoven") -> ("Ludwig",
    "van Beethoven"). None unless there is a given name and a surname: a
    surname with a particle ("de Frahan", "Di Maro", "El Kadi") is not split,
    and a lower-case connector keeps two surnames together ("Guillem Foucault
    i Llopart" -> "Foucault i Llopart"); a capital "E" or "Y" is an initial;
    "St." starts a surname ("Travis St. Clair" -> "St. Clair").
    Double surnames without a particle ("Mendez Acosta") cannot be told from
    a given name and surname: backend.name_split.resolve_split settles them
    from the person's own records, or holds them for review."""
    tokens = (full_name or "").split()
    if len(tokens) < 2:
        return None
    i = len(tokens) - 1
    while i > 1:
        if is_name_particle(tokens[i - 1]):
            i -= 1
        elif tokens[i] in _NAME_CONNECTORS:
            # "Foucault i Llopart", "Ortega y Gasset": the connector joins
            # two surnames, so the word before it belongs to the surname.
            i -= 1
        else:
            break
    if all(is_name_particle(t) for t in tokens[:i]):
        return None
    return " ".join(tokens[:i]), " ".join(tokens[i:])


# Bylines that are not a person: digits and stray symbols ("29 Others",
# "//"), "et al.", institutions and teams. `&` is left out (garbled real
# names such as "Battal Do&an"), and so are `( )` and `*`, which real
# bylines carry ("Yuan (Michael) Zhang", "Jane Smith*"). "Bank" and "Center" alone
# are surnames; only bank and centre names are refused.
NOT_A_PERSON_RE = re.compile(
    r"[\d/@#=+_<>\[\]{}|\\]|\bet\.?\s*al\b|\bothers\b"
    r"|universi|institut|\bteam\b|\bgroup\b|consult|\bgbr\b|\binc\b|\bltd\b|council|committee"
    r"|ministry|department|\bcent(?:er|re)\s+(?:for|of)\b|\bresearch\s+cent(?:er|re)\b"
    r"|associa|asociaci|federa(?:tion|ci)|foundation|consortium|collaborative|commission"
    r"|\b(?:company|corporation|agency|organi[sz]ation)\b|\bwork\s*streams?\b"
    r"|\b(?:world|central|national|development|reserve)\s+bank\b|\bbank\s+(?:group|of)\b",
    re.IGNORECASE)


def is_bad_researcher_name(first_name: str, last_name: str) -> bool:
    """Return True if the name is too malformed to create a researcher record.

    Rejects: empty/whitespace first or last names, placeholder parts ("null",
    "None"), last names that are one Latin letter ("K.") or have no letters
    ("-"), and bylines
    that are not a person (NOT_A_PERSON_RE: "29 Others", "Smith Et Al.",
    "Harvard University", "World Bank Group", "ISW Consult GbR").
    """
    if not first_name or not first_name.strip():
        return True
    if not last_name or not last_name.strip():
        return True
    if is_null_name(first_name) or is_null_name(last_name):
        return True
    # A single Latin letter with optional period ("A", "A.", "K"), or no
    # letters at all ("-"). One CJK or Hangul character is a whole surname
    # ("王", "김").
    stripped_last = last_name.strip()
    if re.fullmatch(r'[A-Za-z]\.?', stripped_last) or not any(ch.isalpha() for ch in stripped_last):
        return True
    if NOT_A_PERSON_RE.search(f"{first_name} {last_name}"):
        return True
    return False


def first_name_is_initial_match(name_a: str, name_b: str) -> bool:
    """Deprecated: use is_compatible_name instead.

    Kept for backward compatibility — returns True only for the single-initial
    subset (exact matches return False, unlike is_compatible_name).
    """
    if not name_a or not name_b:
        return False
    init_a = _strip_initial(name_a)
    init_b = _strip_initial(name_b)
    # Both are full names (no initial) — not an initial match
    if init_a is None and init_b is None:
        return False
    # Both are initials — compare them
    if init_a is not None and init_b is not None:
        return init_a == init_b
    # One is initial, one is full name — compare initial to first char
    if init_a is not None:
        return init_a == name_b[0].lower()
    return init_b == name_a[0].lower()


def _longer_first_name(a: str, b: str) -> str:
    """Return whichever first name is longer, ignoring trailing periods."""
    return a if len(a.rstrip('.')) > len(b.rstrip('.')) else b


_prefetch_local = threading.local()


def _disambiguation_key(first_name: str, last_name: str, candidates: list[dict]) -> tuple:
    return (first_name, last_name, tuple(sorted(c['id'] for c in candidates)))


@contextmanager
def disambiguation_prefetch():
    """Collect LLM disambiguation answers made before a save transaction.

    Inside, prefetch_disambiguation() asks the model and remembers the answer;
    get_researcher_id() inside the transaction then reuses it instead of
    calling the model while holding row locks (and the extraction gate). A
    candidate list that changed in between misses the cache and is asked again.
    """
    previous = getattr(_prefetch_local, "answers", None)
    _prefetch_local.answers = {}
    try:
        yield
    finally:
        _prefetch_local.answers = previous


_NAME_TITLES = frozenset({"dr", "prof", "mr", "mrs", "ms"})


def _given_names_overlap(first_a: str, last_a: str, first_b: str, last_b: str) -> bool:
    """Some given-name token on one side names the same person as some
    given-name token on the other (given_tokens_match: equal, a bare initial
    of it, or a nickname). Order is ignored, so people who go by a middle
    name ("Peyton" / "H. Peyton" Young, "Colin" / "A. Colin" Cameron) still
    count, while two full names that merely share a letter ("Jun" / "Jian")
    do not. A short form of at least three letters ("Sam" / "Samir") is left
    to the model too. Titles ("Dr.", "Prof.") are not names."""
    given_a = [t for t in split_name(first_a or '', last_a or '')[0] if t not in _NAME_TITLES]
    given_b = [t for t in split_name(first_b or '', last_b or '')[0] if t not in _NAME_TITLES]
    return any(given_tokens_match(a, b) or _is_short_form(a, b)
               for a in given_a for b in given_b)


def _is_short_form(a: str, b: str) -> bool:
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 3 and long_.startswith(short)


def _llm_candidates(first_name: str, last_name: str, candidates: list[dict]) -> list[dict]:
    """The same-last-name candidates worth asking the model about.

    Those with a given-name token, in any position, that equals, is a bare
    initial of, or is a nickname of one of ours ("J. Smith" / "John A.
    Smith", "Peyton" / "H. Peyton", "Bill" / "William"), plus any that
    same_person(strong=True) accepts (typos). The rest could only be noise
    in the prompt: on 11-12 Dec 2026 disambiguation took 70% of all input
    tokens (4.8M of 6.8M a day), a third of them in prompts listing every
    Wang, Zhang or Lee (600-770 each, up to 18.7k tokens a call), all
    charged to extraction's per-minute budget. No candidate left means a
    new researcher, no call. Transliterations with different initials
    ("Iouri" / "Yuri") are dropped on purpose.
    """
    return [c for c in candidates
            if _given_names_overlap(first_name, last_name, c['first_name'], c['last_name'])
            or same_person(first_name, last_name, c['first_name'], c['last_name'], strong=True)]


def prefetch_disambiguation(first_name: str, last_name: str) -> None:
    """Run get_researcher_id's read-only steps and, where it would ask the
    model (tier 3), ask now and cache the answer. Writes nothing."""
    answers = getattr(_prefetch_local, "answers", None)
    if answers is None:
        return
    first_name = join_split_capital(repair_text(fix_encoding(first_name)[0]))
    last_name = join_split_capital(repair_text(fix_encoding(last_name)[0]))
    if is_bad_researcher_name(first_name, last_name):  # after repair, as in get_researcher_id
        return
    first_name = normalize_name_case(first_name)
    last_name = normalize_name_case(last_name)
    if exact_name_match(fetch_one(_EXACT_NAME_SQL, (first_name, last_name)), first_name, last_name):
        return  # tier 1 resolves it
    candidates = fetch_all("SELECT id, first_name, last_name FROM researchers "
                           "WHERE last_name = %s AND hidden = FALSE", (last_name,))
    if not candidates:
        return
    # The same test as get_researcher_id's tier 2.5, so nothing is asked
    # that the transaction would resolve without the model.
    initial_matches = [c for c in candidates
                       if same_person(first_name, last_name, c['first_name'], c['last_name'])
                       and first_name.lower() != c['first_name'].lower()]
    if len(initial_matches) == 1:
        return
    candidates = _llm_candidates(first_name, last_name, candidates)
    if not candidates:
        return  # tier 3 asks nothing either: a new researcher
    key = _disambiguation_key(first_name, last_name, candidates)
    if key not in answers:
        answers[key] = _ask_disambiguation(first_name, last_name, candidates)


# One row however many records share the name, so nothing is ever left
# unread on the connection; HAVING drops the all-NULL row when none match.
_EXACT_NAME_SQL = """SELECT MIN(id) AS id, COUNT(*) AS n, GROUP_CONCAT(id ORDER BY id) AS ids
                     FROM researchers WHERE first_name = %s AND last_name = %s AND hidden = FALSE
                     HAVING COUNT(*) > 0"""
_duplicate_names_logged: set[tuple[str, str]] = set()


def exact_name_match(row: dict | None, first_name: str, last_name: str) -> int | None:
    """The researcher id for an exact-name lookup (_EXACT_NAME_SQL): the oldest record.

    Duplicate exact names are real (263 groups in production, Dec 2026: one
    person split into two records, or two people). The oldest record is
    used, as before by accident of row order, and each name is logged once
    so scripts/repair_researcher_identity.py can merge the split ones.
    Reading only the first row of a several-row result on an unbuffered
    cursor lost a pooled connection each time (2 Dec 2026 outage).
    """
    if not row or row.get('id') is None:
        return None
    if int(row.get('n') or 1) > 1 and (first_name, last_name) not in _duplicate_names_logged:
        _duplicate_names_logged.add((first_name, last_name))
        logging.info("Several researchers named %s %s (ids %s); using id %s",
                     first_name, last_name, row.get('ids'), row['id'])
    return row['id']


class DisambiguationNeeded(Exception):
    """get_researcher_id() inside a save transaction needs a model answer
    that was not prefetched. The caller rolls back, gives its connection back,
    asks (answer_disambiguation) and saves again: a model call (up to 300 s)
    never runs while a pooled connection and row locks are held."""

    def __init__(self, first_name: str, last_name: str, candidates: list[dict]):
        super().__init__(f"disambiguation needed for {first_name} {last_name}")
        self.first_name = first_name
        self.last_name = last_name
        self.candidates = candidates


@contextmanager
def allow_disambiguation_in_transaction():
    """Last resort for a page that keeps needing answers: ask inside the
    transaction as before rather than loop."""
    previous = getattr(_prefetch_local, "allow_in_transaction", False)
    _prefetch_local.allow_in_transaction = True
    try:
        yield
    finally:
        _prefetch_local.allow_in_transaction = previous


def answer_disambiguation(need: DisambiguationNeeded) -> None:
    """Ask the model the question a save transaction stopped for, outside any
    transaction, and cache the answer in the current disambiguation_prefetch()."""
    answers = getattr(_prefetch_local, "answers", None)
    if answers is None:
        return
    key = _disambiguation_key(need.first_name, need.last_name, need.candidates)
    if key not in answers:
        answers[key] = _ask_disambiguation(need.first_name, need.last_name, need.candidates)


def _disambiguate_researcher(first_name: str, last_name: str, candidates: list[dict],
                             in_transaction: bool = False) -> int | None:
    """Return the matching researcher id among same-last-name candidates, or None.

    Uses an answer prefetched before the save transaction when there is one.
    Inside a prefetch context, a transaction that misses the cache raises
    DisambiguationNeeded instead of calling the model with its connection held.
    """
    answers = getattr(_prefetch_local, "answers", None)
    if answers is not None:
        key = _disambiguation_key(first_name, last_name, candidates)
        if key in answers:
            return answers[key]
        if in_transaction and not getattr(_prefetch_local, "allow_in_transaction", False):
            raise DisambiguationNeeded(first_name, last_name, candidates)
    return _ask_disambiguation(first_name, last_name, candidates)


def _ask_disambiguation(first_name: str, last_name: str, candidates: list[dict]) -> int | None:
    """Use LLM to check if any same-last-name candidate is the same person.
    Returns the matching researcher id (int) or None if no match.
    candidates: list of dicts with keys id, first_name, last_name."""
    candidates_text = "\n".join(f"- ID {c['id']}: {c['first_name']} {c['last_name']}" for c in candidates)
    prompt = (
        f'You are disambiguating researcher names. A publication lists the author as: '
        f'"{first_name} {last_name}"\n\n'
        f'The database contains these existing researchers with the same last name:\n'
        f'{candidates_text}\n\n'
        f'Is the author the same person as any of these researchers? Consider:\n'
        f'- "J. Smith" and "John Smith" are likely the same person\n'
        f'- An abbreviated first name may match a full first name\n'
        f'- Only match if you are confident\n\n'
        f'Respond with JSON only: {{"match_id": <id or null>}}'
    )
    try:
        from backend.llm import throttle
        from backend.llm.client import get_client, get_model
        client = get_client()
        model = get_model()
        # An extraction worker holds the save gate; the call may wait for the
        # per-minute token budget, so let the other workers save meanwhile.
        # PaperSaver prefetches answers before its transaction, so this
        # normally holds no row locks (a cache miss still can).
        with throttle.extraction_gate.released():
            response = client.chat.completions.create(
                messages=[{"role": "user", "content": prompt}],
                model=model,
                max_tokens=256,  # {"match_id": N} is ~10 tokens; 256 headroom covers any preamble leak
            )
        log_llm_usage("researcher_disambiguation", model, response.usage)
        content = response.choices[0].message.content or ""
        match = re.search(r'\{.*?\}', content, re.DOTALL)
        if match:
            data = json.loads(match.group(0))
            match_id = data.get('match_id')
            if match_id is not None:
                candidate_ids = {c['id'] for c in candidates}
                match_id_int = int(match_id)
                if match_id_int in candidate_ids:
                    return match_id_int
                logging.warning(
                    f"LLM returned match_id={match_id} not in candidate IDs {candidate_ids}; ignoring"
                )
    except Exception as e:
        logging.error(f"LLM researcher disambiguation error: {e}")
    return None


def get_researcher_id(first_name: str, last_name: str, position: str | None = None,
                      affiliation: str | None = None,
                      openalex_author_id: str | None = None,
                      conn: "mysql.connector.connection.MySQLConnection | None" = None,
                      initials_only: bool = False) -> int:
    """Get the researcher ID based on name.

    initials_only: the given name is a bare initials string from a
    Vancouver-style byline ("Wiebe M"). It then matches only records whose
    given name is initials too: "M." Wiebe on a surgery paper is not the
    economist Michael Wiebe, and no model is asked.

    Matching priority:
    1. Exact first_name + last_name match
    2. Unambiguous OpenAlex author ID match with compatible names
    2.5. Initial match — single-char initial matches full first name (same last name)
    3. LLM disambiguation for same-last-name candidates
    4. Insert new researcher
    """
    # Fix any mojibake in name/affiliation fields; also HTML entities the
    # model copied ("J&aacutecome", "Jos&#233;") and UTF-8 read as Latin-1
    # ("Ã…smund") that ftfy leaves alone in short strings. Done before the
    # name guard, which would otherwise refuse "&#233;" for its digits.
    first_name = join_split_capital(repair_text(fix_encoding(first_name)[0]))
    last_name = join_split_capital(repair_text(fix_encoding(last_name)[0]))

    # Name validation guard — reject bad names before any DB interaction
    if is_bad_researcher_name(first_name, last_name):
        logging.warning(
            "Rejected bad researcher name: first_name=%r last_name=%r", first_name, last_name
        )
        return None

    if position:
        position, _ = fix_encoding(position)
    if affiliation:
        affiliation, _ = fix_encoding(affiliation)

    # Normalize capitalization (fixes ALL CAPS / all lowercase from LLM / HTML)
    first_name = normalize_name_case(first_name)
    last_name = normalize_name_case(last_name)
    first_name = strip_repeated_surname(first_name.strip(), last_name.strip())

    def _fetch_one(query, params):
        if conn is not None:
            c = conn.cursor(dictionary=True, buffered=True)
            c.execute(query, params)
            row = c.fetchone()
            c.close()
            return row
        return fetch_one(query, params)

    def _fetch_all(query, params):
        if conn is not None:
            c = conn.cursor(dictionary=True, buffered=True)
            c.execute(query, params)
            rows = c.fetchall()
            c.close()
            return rows
        return fetch_all(query, params)

    def _execute(query, params):
        if conn is not None:
            c = conn.cursor(buffered=True)
            c.execute(query, params)
            lid = c.lastrowid
            c.close()
            return lid
        return execute_query(query, params)

    # 1. Exact match (several records can share a name: see exact_name_match)
    exact = exact_name_match(_fetch_one(_EXACT_NAME_SQL, (first_name, last_name)), first_name, last_name)
    if exact is not None:
        return exact

    if initials_only:
        openalex_author_id = None

    # Existing IDs can be contaminated by old surname-only backfills. Never
    # treat an ID as stronger evidence than a conflicting person's name.
    if openalex_author_id:
        id_candidates = _fetch_all(
            "SELECT id, first_name, last_name FROM researchers "
            "WHERE openalex_author_id = %s AND hidden = FALSE",
            (openalex_author_id,),
        )
        compatible = [c for c in id_candidates if same_person(
            first_name, last_name, c['first_name'], c['last_name'])]
        if len(compatible) == 1:
            logging.info(
                "OpenAlex ID and name matched '%s %s' to researcher id=%s",
                first_name, last_name, compatible[0]['id'],
            )
            return compatible[0]['id']
        if id_candidates:
            logging.warning("Ignoring conflicting or ambiguous OpenAlex author ID %s for %s %s",
                            openalex_author_id, first_name, last_name)
            openalex_author_id = None

    # Fetch same-last-name candidates (shared by Tier 2.5 and Tier 3)
    candidates = _fetch_all(
        "SELECT id, first_name, last_name FROM researchers WHERE last_name = %s AND hidden = FALSE",
        (last_name,),
    )
    if initials_only:
        candidates = [c for c in candidates if is_initials_only(c['first_name'])]

    # 2.5. Compatible name match — initials, prefixes, multi-initials,
    # nicknames ("Andy" for an existing "Andrew"), accent variants
    if candidates:
        initial_matches = [
            c for c in candidates
            if same_person(first_name, last_name, c['first_name'], c['last_name'])
            and first_name.lower() != c['first_name'].lower()
        ]
        if len(initial_matches) == 1:
            match = initial_matches[0]
            stored = strip_repeated_surname(match['first_name'], last_name)
            longer_name = _longer_first_name(first_name, stored)
            if longer_name != match['first_name'] and is_compatible_name(first_name, stored):
                _execute(
                    "UPDATE researchers SET first_name = %s WHERE id = %s",
                    (longer_name, match['id']),
                )
            logging.info(
                f"Initial matched '{first_name} {last_name}' to researcher id={match['id']} ('{match['first_name']} {match['last_name']}')"
            )
            return match['id']

    # 3. Same-last-name candidates — let LLM decide if any is the same person
    llm_candidates = _llm_candidates(first_name, last_name, candidates) if candidates and not initials_only else []
    if llm_candidates:
        match_id = _disambiguate_researcher(first_name, last_name, llm_candidates,
                                            in_transaction=conn is not None)
        if match_id is not None:
            logging.info(
                f"LLM matched '{first_name} {last_name}' to existing researcher id={match_id}"
            )
            # Backfill openalex_author_id if we have it
            matched = next((c for c in candidates if c['id'] == match_id), None)
            if openalex_author_id and matched and is_compatible_name(first_name, matched['first_name']):
                _execute(
                    "UPDATE researchers SET openalex_author_id = %s WHERE id = %s AND openalex_author_id IS NULL",
                    (openalex_author_id, match_id),
                )
            return match_id

    # 4. No match found — insert new researcher, unless this person opted out.
    # Co-author extraction would otherwise re-create a removed researcher.
    if _fetch_one(*name_optout_query(first_name, last_name)):
        logging.info("Not re-creating opted-out researcher (name matches a removal request)")
        return None
    institution_id = None
    if affiliation:
        try:
            institution_id = _institution_id_for(affiliation, fetch_one_fn=_fetch_one, execute_fn=_execute)
        except Exception as e:  # grouping only; never block creating the researcher
            logging.warning("Could not resolve institution for %r: %s", affiliation, e)
    new_id = _execute(
        "INSERT INTO researchers (first_name, last_name, position, affiliation, institution_id, openalex_author_id) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (first_name, last_name, position, affiliation, institution_id, openalex_author_id),
    )
    return new_id


def merge_researchers(canonical_id: int, duplicate_id: int, conn) -> None:
    """Merge duplicate researcher into canonical and commit.

    Moves authorship, URLs, follows, JEL codes and the rest (see
    identity.merge_researcher_into), then deletes the duplicate. The caller
    is responsible for rollback on exception.
    """
    if canonical_id == duplicate_id:
        raise ValueError(f"Cannot merge researcher into itself (same id={canonical_id})")
    c = conn.cursor(dictionary=True, buffered=True)
    try:
        if not merge_researcher_into(c, canonical_id, duplicate_id):
            raise ValueError(f"Researcher not found: canonical={canonical_id} duplicate={duplicate_id}")
    finally:
        c.close()
    conn.commit()


def update_researcher_bio(researcher_id: int, bio: str) -> None:
    """Legacy: update researcher description only if the current description is NULL."""
    bio, _ = fix_encoding(bio)
    execute_query(
        "UPDATE researchers SET description = %s WHERE id = %s AND description IS NULL",
        (bio, researcher_id),
    )


_SOCIAL_MEDIA_HOSTS = ("twitter.com", "x.com", "facebook.com", "instagram.com", "linkedin.com",
                       "youtube.com", "tiktok.com", "threads.net", "bsky.app")


def is_social_media_url(url: str | None) -> bool:
    """A profile or post on a social network, never a researcher's own page
    (twitter.com/... rows were crawled as home pages until Dec 2026)."""
    m = re.match(r'^(?:https?:)?//([^/?#:]+)', (url or '').strip().casefold())
    host = m.group(1) if m else ''
    return any(host == h or host.endswith('.' + h) for h in _SOCIAL_MEDIA_HOSTS)


def add_researcher_url(researcher_id: int, page_type: str, url: str) -> None:
    """Insert a new URL for a researcher into the researcher_urls table.

    URLs of researchers who opted out are refused (Searlo approvals, imports).
    A URL already tracked for someone with a different name is a shared
    (department, institute or news) page, not a personal page: refused.
    """
    if researcher_id is None or fetch_one(*url_optout_query(url)):
        logging.info("Skipping URL that belongs to an opted-out researcher or no researcher")
        return
    if is_social_media_url(url):
        logging.info("Skipping %s: a social-media profile lists no papers", url)
        return
    if url_tracked_for_someone_else(researcher_id, url):
        logging.warning("Not adding %s for researcher %s: tracked for another researcher",
                        url, researcher_id)
        return
    execute_query(
        "INSERT IGNORE INTO researcher_urls (researcher_id, page_type, url) VALUES (%s, %s, %s)",
        (researcher_id, page_type, url),
    )


def url_tracked_for_someone_else(researcher_id: int, url: str) -> bool:
    """True if another researcher whose name differs tracks this URL."""
    rows = fetch_all(
        """SELECT r.id, r.first_name, r.last_name FROM researcher_urls ru
           JOIN researchers r ON r.id = ru.researcher_id
           WHERE ru.url = %s AND ru.researcher_id != %s""",
        (url, researcher_id),
    )
    me = fetch_one("SELECT first_name, last_name FROM researchers WHERE id = %s", (researcher_id,))
    if not me:
        return False
    return any(not same_person(me['first_name'], me['last_name'], r['first_name'], r['last_name'], strong=True)
               for r in rows)


def page_owners(url: str) -> list[dict]:
    """Researchers tracking a URL, lowest ID first."""
    return fetch_all(
        """SELECT DISTINCT r.id, r.first_name, r.last_name FROM researchers r
           JOIN researcher_urls ru ON ru.researcher_id = r.id
           WHERE ru.url = %s ORDER BY r.id""",
        (url,),
    )


def deactivate_unowned_url(url: str, reason: str) -> None:
    """Stop crawling a page that is not its owners' personal page (every row of it)."""
    execute_query(
        """UPDATE researcher_urls
           SET is_active = FALSE, deactivated_at = NOW(), deactivation_reason = %s
           WHERE url = %s AND is_active = TRUE""",
        (reason, url),
    )
    logging.warning("Deactivated %s: %s", url, reason)


def flag_url_ownership(url: str, flag: str | None) -> None:
    """Mark (or, with None, clear) a page whose owner it never names.

    Flagged pages stay active; their owner is not credited by position-0
    attachment, and they are listed for review in the admin Health tab.
    """
    if flag:
        execute_query(
            """UPDATE researcher_urls SET ownership_flag = %s, ownership_flagged_at = NOW()
               WHERE url = %s AND (ownership_flag IS NULL OR ownership_flag != %s)""",
            (flag, url, flag),
        )
    else:
        execute_query(
            "UPDATE researcher_urls SET ownership_flag = NULL, ownership_flagged_at = NULL "
            "WHERE url = %s AND ownership_flag IS NOT NULL",
            (url,),
        )


def get_ownership_review_urls() -> list[dict]:
    """Active URLs flagged because the page never names its owner."""
    return fetch_all(
        """SELECT ru.id, ru.url, ru.page_type, ru.ownership_flag, ru.ownership_flagged_at,
                  CONCAT(r.first_name, ' ', r.last_name) AS researcher_name,
                  r.id AS researcher_id
           FROM researcher_urls ru
           JOIN researchers r ON r.id = ru.researcher_id
           WHERE ru.is_active = TRUE AND ru.ownership_flag IS NOT NULL
           ORDER BY ru.ownership_flagged_at DESC
           LIMIT 500"""
    )


_URL_DEACTIVATION_THRESHOLD = 3
# A URL deactivated for one of these reasons is fetched again after this many
# days (see Researcher.get_all_researcher_urls); sites get rebuilt, moved or
# made public again. Both are a property of the site's current build, so they
# deactivate on the first failure rather than after _URL_DEACTIVATION_THRESHOLD.
TOO_LARGE_RECHECK_DAYS = 30
RECHECK_REASONS = ("response_too_large", "login_required")
# SQL list of RECHECK_REASONS (constants, not user input).
RECHECK_REASONS_SQL = ", ".join(f"'{r}'" for r in RECHECK_REASONS)
# A URL deactivated after _URL_DEACTIVATION_THRESHOLD failures is fetched
# again FAILURE_RECHECK_DAYS later. Before, it was dropped for good: on 10-12
# Dec 2026 a Cloudflare challenge in front of Elsevier Pure portals cost 266
# URLs (~120 researchers' profile pages) in three passes. Each failed recheck
# counts as one more failure and doubles the wait, up to
# FAILURE_RECHECK_MAX_DAYS, so a dead page costs a few fetches a year. A pass
# rechecks at most FAILURE_RECHECKS_PER_PASS of them, most recently
# deactivated first, so the 8,743 URLs deactivated before rechecks existed
# (Dec 2026) are worked through over a few weeks, not in one pass.
FAILURE_RECHECK_DAYS = 7
FAILURE_RECHECK_MAX_DAYS = 90
FAILURE_RECHECKS_PER_PASS = 500
FAILURE_REASON = "consecutive_failures"
# Days a failure-deactivated URL waits before its next recheck (SQL, constants).
FAILURE_RECHECK_INTERVAL_SQL = (
    f"LEAST({FAILURE_RECHECK_MAX_DAYS}, {FAILURE_RECHECK_DAYS} * "
    f"POW(2, GREATEST(ru.consecutive_failures - {_URL_DEACTIVATION_THRESHOLD}, 0)))"
)
# Every reason the scrape job rechecks (see Researcher.get_all_researcher_urls).
RECHECKED_REASONS = RECHECK_REASONS + (FAILURE_REASON,)
RECHECKED_REASONS_SQL = ", ".join(f"'{r}'" for r in RECHECKED_REASONS)


def record_url_fetch_failure(url_id: int, error_type: str) -> None:
    """Record a fetch failure for a URL. Deactivates immediately for RECHECK_REASONS,
    or after _URL_DEACTIVATION_THRESHOLD consecutive failures for other errors."""
    if error_type in RECHECK_REASONS:
        execute_query(
            """UPDATE researcher_urls
               SET is_active = FALSE, deactivated_at = NOW(), deactivation_reason = %s
               WHERE id = %s""",
            (error_type, url_id),
        )
        logging.warning("Deactivated URL %d: %s", url_id, error_type)
        return

    # Atomic increment + conditional deactivation (no TOCTOU race).
    #
    # A URL inactive for a RECHECKED_REASONS reason is only fetched as a
    # recheck (TOO_LARGE_RECHECK_DAYS, FAILURE_RECHECK_DAYS). Any failure
    # there restarts its recheck clock and keeps the reason; treating it as
    # an ordinary failure would relabel a too-large URL consecutive_failures
    # and leave deactivated_at old, so every scrape would fetch it again. A
    # failure-deactivated URL's failed recheck is counted (consecutive_failures
    # sets its next interval, FAILURE_RECHECK_INTERVAL_SQL); a too-large or
    # login-required URL's is not.
    #
    # MySQL applies SET assignments left to right, each seeing the values
    # already assigned. So consecutive_failures is incremented last (the
    # threshold tests see the old count: deactivation on the
    # _URL_DEACTIVATION_THRESHOLD-th failure, not one earlier), and the
    # recheck test stays true or false throughout because the clauses
    # before it change is_active/deactivation_reason only when it is false.
    recheck = f"(is_active = FALSE AND deactivation_reason IN ({RECHECKED_REASONS_SQL}))"
    uncounted = f"(is_active = FALSE AND deactivation_reason IN ({RECHECK_REASONS_SQL}))"
    reached = "consecutive_failures + 1 >= %s"
    execute_query(
        f"""UPDATE researcher_urls
           SET deactivated_at = IF({recheck}, NOW(),
                   IF({reached} AND is_active = TRUE, NOW(), deactivated_at)),
               deactivation_reason = IF({recheck}, deactivation_reason,
                   IF({reached}, %s, deactivation_reason)),
               is_active = IF({recheck}, is_active, IF({reached}, FALSE, is_active)),
               consecutive_failures = IF({uncounted}, consecutive_failures, consecutive_failures + 1)
           WHERE id = %s""",
        (_URL_DEACTIVATION_THRESHOLD, _URL_DEACTIVATION_THRESHOLD, FAILURE_REASON,
         _URL_DEACTIVATION_THRESHOLD, url_id),
    )
    row = fetch_one(
        "SELECT consecutive_failures FROM researcher_urls WHERE id = %s", (url_id,),
    )
    if row and row["consecutive_failures"] >= _URL_DEACTIVATION_THRESHOLD:
        logging.warning("Deactivated URL %d after %d consecutive failures", url_id, row["consecutive_failures"])


def record_url_fetch_success(url_id: int) -> None:
    """Reset failure tracking on a successful fetch (no-op if nothing to reset).

    A URL deactivated for a RECHECKED_REASONS reason that now fetches (within
    the size limit, without a sign-in redirect; see TOO_LARGE_RECHECK_DAYS and
    FAILURE_RECHECK_DAYS) is reactivated. URLs deactivated for other reasons
    are not fetched, so they are never reactivated here.

    MySQL applies single-table SET assignments left to right, so is_active is
    assigned last: the IF()s must see its value before the update.
    """
    execute_query(
        f"""UPDATE researcher_urls
           SET consecutive_failures = 0,
               deactivated_at = IF(is_active, deactivated_at, NULL),
               deactivation_reason = IF(is_active, deactivation_reason, NULL),
               is_active = TRUE
           WHERE id = %s
             AND (consecutive_failures > 0
                  OR (is_active = FALSE AND deactivation_reason IN ({RECHECKED_REASONS_SQL})))""",
        (url_id,),
    )


def get_deactivated_urls() -> list[dict]:
    """Return all deactivated URLs with researcher info."""
    return fetch_all(
        """SELECT ru.id, ru.url, ru.page_type, ru.deactivation_reason, ru.deactivated_at,
                  ru.consecutive_failures,
                  CONCAT(r.first_name, ' ', r.last_name) AS researcher_name,
                  r.id AS researcher_id
           FROM researcher_urls ru
           JOIN researchers r ON r.id = ru.researcher_id
           WHERE ru.is_active = FALSE
           ORDER BY ru.deactivated_at DESC"""
    )


def get_at_risk_urls() -> list[dict]:
    """Return active URLs with 2+ consecutive failures (about to be deactivated)."""
    return fetch_all(
        """SELECT ru.id, ru.url, ru.page_type, ru.consecutive_failures,
                  CONCAT(r.first_name, ' ', r.last_name) AS researcher_name,
                  r.id AS researcher_id
           FROM researcher_urls ru
           JOIN researchers r ON r.id = ru.researcher_id
           WHERE ru.is_active = TRUE AND ru.consecutive_failures >= 2
           ORDER BY ru.consecutive_failures DESC"""
    )


def get_urls_needing_extraction(exclude_url_ids: tuple[int, ...] = (),
                                limit: int | None = 200,
                                max_long_rereads: int | None = None) -> list[dict]:
    """Active researcher URLs whose stored HTML changed since last extraction.

    A URL needs extraction when its content_hash differs from extracted_hash
    (changed since last LLM run, or never extracted). URLs with no stored
    HTML are excluded (nothing to extract).

    Returns at most `limit` rows (all of them for None) in priority order, see
    backend.database.extraction_queue — the worker processes a batch and
    re-polls when it is done, so the order is recomputed every batch.
    `max_long_rereads` caps the long-page re-reads that keep their place in
    it (see prioritise).
    """
    # Only columns of idx_extraction_state (plus researcher_urls): reading any
    # other html_content column makes MySQL fetch every stored page (~60 s on
    # production) instead of answering from the index (~0.2 s).
    query = """
        SELECT ru.id, ru.researcher_id, ru.url, ru.page_type, hc.content_hash,
               hc.extracted_hash IS NULL AS never_extracted
        FROM researcher_urls ru
        JOIN html_content hc ON hc.url_id = ru.id
        WHERE ru.is_active = TRUE
          AND hc.content_hash IS NOT NULL
          AND hc.has_stored_content = TRUE
          AND (hc.extracted_hash IS NULL OR hc.extracted_hash != hc.content_hash)
          AND """ + url_not_opted_out_sql("ru.url") + """
    """
    # Pages cooling down after repeated failures (record_extraction_failure)
    # are found separately and excluded by id: any other html_content column
    # in the query above takes it off idx_extraction_state and makes MySQL
    # read every MEDIUMTEXT row (~60 s on prod instead of 0.09 s).
    cooling = fetch_all(
        "SELECT url_id FROM html_content"
        " WHERE extraction_retry_at > NOW() AND extraction_failed_hash <=> content_hash"
    ) or []
    exclude_url_ids = tuple(dict.fromkeys(
        tuple(exclude_url_ids) + tuple(row['url_id'] for row in cooling)))
    if exclude_url_ids:
        query += " AND ru.id NOT IN (" + ",".join(["%s"] * len(exclude_url_ids)) + ")"
    query += " ORDER BY ru.id"
    rows = fetch_all(query, exclude_url_ids) if exclude_url_ids else fetch_all(query)
    _attach_pending_since(rows)
    mark_long_rereads(rows)
    mark_top5_venue_pages(rows)
    return prioritise(rows, limit=limit, max_long_rereads=max_long_rereads)


def _attach_pending_since(rows: list[dict], chunk: int = 500) -> None:
    """Add when each page's text last changed, and whether its last
    extraction read it whole (extracted_untruncated, for mark_long_rereads),
    by url_id lookups (~0.7 s for 12k pages on production; reading these
    columns in the queue query instead scans every stored page).
    content_changed_at is NULL on rows last changed before it existed; their
    last fetch time stands in."""
    by_id = {r['id']: r for r in rows}
    ids = list(by_id)
    for start in range(0, len(ids), chunk):
        part = ids[start:start + chunk]
        found = fetch_all(
            "SELECT url_id, COALESCE(content_changed_at, timestamp) AS pending_since, "
            "extracted_untruncated FROM html_content WHERE url_id IN (" + ",".join(["%s"] * len(part)) + ")",
            tuple(part),
        )
        for f in found:
            by_id[f['url_id']]['pending_since'] = f['pending_since']
            by_id[f['url_id']]['extracted_untruncated'] = f.get('extracted_untruncated')


EXTRACTION_MAX_FAILURES = 3
EXTRACTION_COOLDOWN_SECONDS = 3600
EXTRACTION_MAX_COOLDOWN_SECONDS = 7 * 24 * 3600


def record_extraction_failure(url_id: int, content_hash: str | None,
                              immediate: bool = False) -> dict | None:
    """Count a failed extraction of one page version, persisted across restarts.

    The count is per content hash: a new page version starts again at one.
    From EXTRACTION_MAX_FAILURES failures on, the page is left out of
    get_urls_needing_extraction until extraction_retry_at, with the cooldown
    doubling per further failure up to EXTRACTION_MAX_COOLDOWN_SECONDS, so a
    page that always fails costs a few calls a week instead of one per poll.
    mark_extracted clears the state.

    immediate: the attempt ran out of time (LLM timeouts, the page budget).
    Each such attempt holds an extraction loop for up to
    EXTRACTION_PAGE_BUDGET_SECONDS, so the page cools down at once instead of
    after EXTRACTION_MAX_FAILURES attempts (2 Dec 2026: two pages whose calls
    kept timing out held both loops for hours).

    MySQL applies SET clauses left to right: the count is updated first, and
    extraction_retry_at deliberately reads the new count.
    """
    floor = EXTRACTION_MAX_FAILURES if immediate else 1
    execute_query(
        """UPDATE html_content
           SET extraction_failures = GREATEST(
                   IF(extraction_failed_hash <=> %s, extraction_failures + 1, 1), %s),
               extraction_failed_hash = %s,
               extraction_retry_at = IF(extraction_failures >= %s,
                   NOW() + INTERVAL LEAST(%s * POW(2, extraction_failures - %s), %s) SECOND,
                   NULL)
           WHERE url_id = %s""",
        (content_hash, floor, content_hash, EXTRACTION_MAX_FAILURES, EXTRACTION_COOLDOWN_SECONDS,
         EXTRACTION_MAX_FAILURES, EXTRACTION_MAX_COOLDOWN_SECONDS, url_id),
    )
    return fetch_one(
        "SELECT extraction_failures, extraction_retry_at FROM html_content WHERE url_id = %s",
        (url_id,),
    )


def reactivate_url(url_id: int) -> None:
    """Re-activate a deactivated URL and reset all failure tracking."""
    execute_query(
        """UPDATE researcher_urls
           SET is_active = TRUE, consecutive_failures = 0,
               deactivated_at = NULL, deactivation_reason = NULL
           WHERE id = %s""",
        (url_id,),
    )


def import_data_from_file(file_path: str) -> None:
    """Import data from a CSV or TXT file into the database."""
    try:
        with open(file_path, mode='r', encoding='utf-8-sig') as file:
            reader = csv.reader(file)
            next(reader, None)  # Skip header
            for row in reader:
                if len(row) < 6:
                    logging.warning(f"Skipping incomplete row: {row}")
                    continue
                first_name, last_name, position, affiliation, page_type, url = row
                first_name, _ = fix_encoding(first_name)
                last_name, _ = fix_encoding(last_name)
                position, _ = fix_encoding(position)
                affiliation, _ = fix_encoding(affiliation)
                researcher_id = get_researcher_id(first_name, last_name, position, affiliation)
                add_researcher_url(researcher_id, page_type, url)
        logging.info("Data imported successfully from file")
    except Exception as e:
        logging.error("Error importing data from file: %s", type(e).__name__)


# ---------------------------------------------------------------------------
# Batch-fetch helpers
# ---------------------------------------------------------------------------

def get_urls_for_researchers(researcher_ids: list[int]) -> dict[int, list[dict]]:
    """Batch-fetch URLs for multiple researchers from researcher_urls.

    Returns {researcher_id: [{id, page_type, url}, ...]}.
    Empty input returns {}.
    """
    if not researcher_ids:
        return {}
    placeholders = ",".join(["%s"] * len(researcher_ids))
    rows = fetch_all(
        f"SELECT researcher_id, id, page_type, url FROM researcher_urls "
        f"WHERE researcher_id IN ({placeholders})",
        tuple(researcher_ids),
    )
    result: dict[int, list[dict]] = {rid: [] for rid in researcher_ids}
    for row in rows:
        result[row['researcher_id']].append({
            "id": row['id'],
            "page_type": row['page_type'],
            "url": row['url'],
        })
    return result


def get_pub_counts_for_researchers(researcher_ids: list[int]) -> dict[int, int]:
    """Batch-fetch publication counts for multiple researchers via authorship GROUP BY.

    Returns {researcher_id: count}. Missing IDs default to 0.
    Empty input returns {}.
    """
    if not researcher_ids:
        return {}
    placeholders = ",".join(["%s"] * len(researcher_ids))
    rows = fetch_all(
        f"SELECT researcher_id, COUNT(*) AS cnt FROM authorship "
        f"WHERE researcher_id IN ({placeholders}) GROUP BY researcher_id",
        tuple(researcher_ids),
    )
    result: dict[int, int] = {rid: 0 for rid in researcher_ids}
    for row in rows:
        result[row['researcher_id']] = row['cnt']
    return result


def get_fields_for_researchers(researcher_ids: list[int]) -> dict[int, list[dict]]:
    """Batch-fetch research fields for multiple researchers via researcher_fields JOIN research_fields.

    Returns {researcher_id: [{id, name, slug}, ...]} ordered by rf.name.
    Empty input returns {}.
    """
    if not researcher_ids:
        return {}
    placeholders = ",".join(["%s"] * len(researcher_ids))
    rows = fetch_all(
        f"""SELECT rf_link.researcher_id, rf.id, rf.name, rf.slug
            FROM researcher_fields rf_link
            JOIN research_fields rf ON rf.id = rf_link.field_id
            WHERE rf_link.researcher_id IN ({placeholders})
            ORDER BY rf.name""",
        tuple(researcher_ids),
    )
    result: dict[int, list[dict]] = {rid: [] for rid in researcher_ids}
    for row in rows:
        result[row['researcher_id']].append({
            "id": row['id'],
            "name": row['name'],
            "slug": row['slug'],
        })
    return result


# ---------------------------------------------------------------------------
# Single-researcher queries
# ---------------------------------------------------------------------------

def get_researcher_detail(researcher_id: int) -> dict | None:
    """Fetch a single researcher by ID.

    Returns dict with columns: id, first_name, last_name, position, affiliation,
    description, openalex_author_id. Returns None if not found or hidden.
    """
    return fetch_one(
        "SELECT r.id, r.first_name, r.last_name, r.position, "
        "COALESCE(i.name, r.affiliation) AS affiliation, r.description, r.openalex_author_id "
        "FROM researchers r LEFT JOIN institutions i ON i.id = r.institution_id "
        "WHERE r.id = %s AND r.hidden = FALSE",
        (researcher_id,),
    )


def get_bio_quote_sources(researcher_ids) -> dict[int, dict[str, str | None]]:
    """{researcher id: {SHA-256 of a quoted bio: its page}} (backend/pipeline/bio_quote.py).

    A bio is a quote when the hash of researchers.description is listed for
    its researcher; any other bio was written by the LLM.
    """
    ids = sorted({int(i) for i in researcher_ids})
    out: dict[int, dict[str, str | None]] = {}
    for start in range(0, len(ids), 1000):
        chunk = ids[start:start + 1000]
        rows = fetch_all(
            "SELECT researcher_id, text_hash, source_url FROM researcher_bio_quotes "
            f"WHERE researcher_id IN ({', '.join(['%s'] * len(chunk))})",
            tuple(chunk),
        )
        for row in rows:
            out.setdefault(int(row["researcher_id"]), {})[row["text_hash"]] = row["source_url"]
    return out


def get_researcher_papers(researcher_id: int) -> list[dict]:
    """Fetch papers for a researcher via papers JOIN authorship, newest year first.

    Papers without a year come last; ties go by title. Never by discovery
    date: the API publishes this order, and when a paper was found is private.

    Returns list of dicts with keys:
    id, title, year, venue, source_url, discovered_at, status, draft_url,
    abstract, draft_url_status, doi.
    """
    return fetch_all(
        """
        SELECT p.id, p.title, p.year, p.venue, p.source_url, p.discovered_at, p.status,
               p.draft_url, p.abstract, p.draft_url_status, p.doi
        FROM papers p
        JOIN authorship a ON a.publication_id = p.id
        WHERE a.researcher_id = %s
        ORDER BY NULLIF(p.year, '') DESC, p.title, p.id
        """,
        (researcher_id,),
    )


# ---------------------------------------------------------------------------
# Researcher search
# ---------------------------------------------------------------------------

def search_researchers(
    *,
    search: str | None = None,
    institution: str | None = None,
    field_slug: str | None = None,
    position: str | None = None,
    preset: str | None = None,
    offset: int = 0,
    limit: int = 20,
) -> tuple[list[dict], int]:
    """Search researchers with dynamic WHERE filters.

    Returns (rows, total_count). All filter params are optional.

    Base conditions (always applied):
    - Only validated researchers: have openalex_author_id OR researcher_urls entry
    - Hide initials-only stubs ("A.", "A. Y.", "HTT Tran"); short names like Li stay

    Filters:
    - institution: r.affiliation LIKE %value%
    - position: r.position LIKE %value%
    - preset='top20': affiliation matches top-20 economics department keywords
    - field_slug: single slug uses =, comma-separated uses IN
    - search: matched and ranked by the in-process name index
      (see backend/database/researcher_index.py); each row then carries
      ``match``: "name", "affiliation" or "similar" (typo fallback)
    """
    conditions, params = _directory_conditions(
        institution=institution, field_slug=field_slug, position=position, preset=preset,
    )
    if _researcher_index.query_words(search):
        return _search_ranked(search, conditions, params, offset=offset, limit=limit)

    where = "WHERE " + " AND ".join(conditions)

    count_row = fetch_one(
        f"SELECT COUNT(*) AS cnt FROM researchers r {where}",
        tuple(params),
    )
    total = count_row['cnt'] if count_row else 0

    rows = fetch_all(
        f"""
        SELECT r.id, r.first_name, r.last_name, r.position,
               COALESCE(i.name, r.affiliation) AS affiliation, r.description
        FROM researchers r
        LEFT JOIN institutions i ON i.id = r.institution_id
        {where}
        ORDER BY r.last_name, r.first_name, r.id
        LIMIT %s OFFSET %s
        """,
        (*params, limit, offset),
    )
    return rows, total


_BASE_CONDITION_COUNT = 4
_ID_CHUNK = 2000


def _directory_conditions(
    *,
    institution: str | None,
    field_slug: str | None,
    position: str | None,
    preset: str | None,
) -> tuple[list[str], list]:
    """WHERE fragments for the directory: the base guards, then user filters."""
    conditions: list[str] = []
    params: list = []

    # Base conditions: not hidden, validated, with at least one publication
    conditions.append("r.hidden = FALSE")
    conditions.append(
        "(r.openalex_author_id IS NOT NULL OR EXISTS "
        "(SELECT 1 FROM researcher_urls ru WHERE ru.researcher_id = r.id))"
    )
    conditions.append(
        "EXISTS (SELECT 1 FROM authorship a WHERE a.researcher_id = r.id)"
    )

    # Hide initials-only stubs ("A.", "A. Y.", "HTT Tran") but not short real
    # names (Li, Wu, Xu); same rule as researcher_index.is_initials_stub.
    conditions.append(
        "r.first_name IS NOT NULL AND TRIM(r.first_name) <> '' "
        "AND r.last_name IS NOT NULL AND TRIM(r.last_name) <> '' "
        "AND NOT REGEXP_LIKE(TRIM(r.first_name), %s, 'c') "
        "AND NOT REGEXP_LIKE(TRIM(r.last_name), %s, 'c') "
        "AND NOT (REGEXP_LIKE(TRIM(r.first_name), %s, 'c') "
        "AND REGEXP_LIKE(TRIM(r.last_name), %s, 'c'))"
    )
    params.extend([
        _researcher_index.INITIALS_ONLY, _researcher_index.INITIALS_ONLY,
        _researcher_index.CAPITAL_INITIALS, _researcher_index.HAS_LOWERCASE,
    ])

    if institution:
        inst_clause, inst_params = _institution_filter(split_institution_list(institution))
        conditions.append(inst_clause)
        params.extend(inst_params)

    if position:
        conditions.append("r.position LIKE %s")
        params.append(f"%{_escape_like(position)}%")

    if preset == "top20":
        dept_clause, dept_params = _top20_affiliation_clause("r.affiliation")
        conditions.append(dept_clause)
        params.extend(dept_params)

    if preset == "top5_rr_accepted":
        venue_clause, venue_params = _top5_venue_clause("p.venue")
        conditions.append(
            f"EXISTS (SELECT 1 FROM authorship a "
            f"JOIN papers p ON p.id = a.publication_id "
            f"WHERE a.researcher_id = r.id "
            f"AND p.status IN ('accepted', 'revise_and_resubmit') "
            f"AND {venue_clause})"
        )
        params.extend(venue_params)

    if preset == "has_top5":
        conditions.append("r.has_top5_pub = TRUE")

    if field_slug:
        field_slugs = [f.strip() for f in field_slug.split(",") if f.strip()]
        if len(field_slugs) == 1:
            conditions.append(
                "EXISTS (SELECT 1 FROM researcher_fields rf "
                "JOIN research_fields f ON f.id = rf.field_id "
                "WHERE rf.researcher_id = r.id AND f.slug = %s)"
            )
            params.append(field_slugs[0])
        elif len(field_slugs) > 1:
            placeholders = ",".join(["%s"] * len(field_slugs))
            conditions.append(
                f"EXISTS (SELECT 1 FROM researcher_fields rf "
                f"JOIN research_fields f ON f.id = rf.field_id "
                f"WHERE rf.researcher_id = r.id AND f.slug IN ({placeholders}))"
            )
            params.extend(field_slugs)

    return conditions, params


def _fetch_all_late(sql: str, params=()) -> list[dict]:
    # Look fetch_all up at call time so tests can swap the module attribute.
    return fetch_all(sql, params)


def _name_index() -> _researcher_index.ResearcherIndex:
    return _researcher_index.get_index(_fetch_all_late)


def warm_researcher_index() -> None:
    """Build the search index in the background at API start-up."""
    _researcher_index.warm_index(_fetch_all_late)


def _match_label(match: _researcher_index.Match) -> str:
    if match.similar:
        return "similar"
    affiliation_only = (_researcher_index.TIER_AFFILIATION, _researcher_index.TIER_AFFILIATION_WORD)
    return "affiliation" if match.tier in affiliation_only else "name"


def _search_ranked(
    search: str, conditions: list[str], params: list, *, offset: int, limit: int,
) -> tuple[list[dict], int]:
    """Directory search: the index ranks, SQL applies filters and loads the page.

    The index already holds the base guards (``listed``); user filters are
    checked in SQL for the ranked ids. The page query repeats every condition,
    so a researcher changed since the index was built is never shown wrongly.
    """
    matches = list(_name_index().search(search, listed_only=True).matches)
    if matches and len(conditions) > _BASE_CONDITION_COUNT:
        allowed = _ids_matching(conditions, params, [m.researcher_id for m in matches])
        matches = [m for m in matches if m.researcher_id in allowed]
    total = len(matches)
    page = matches[offset:offset + limit]
    if not page:
        return [], total
    placeholders = ",".join(["%s"] * len(page))
    found = fetch_all(
        f"""
        SELECT r.id, r.first_name, r.last_name, r.position,
               COALESCE(i.name, r.affiliation) AS affiliation, r.description
        FROM researchers r
        LEFT JOIN institutions i ON i.id = r.institution_id
        WHERE {" AND ".join(conditions)} AND r.id IN ({placeholders})
        """,
        (*params, *[m.researcher_id for m in page]),
    )
    by_id = {row["id"]: row for row in found}
    rows = []
    for match in page:
        row = by_id.get(match.researcher_id)
        if row is not None:
            rows.append({**row, "match": _match_label(match)})
    return rows, total


def _ids_matching(conditions: list[str], params: list, ids: list[int]) -> set[int]:
    where = " AND ".join(conditions)
    allowed: set[int] = set()
    for start in range(0, len(ids), _ID_CHUNK):
        chunk = ids[start:start + _ID_CHUNK]
        placeholders = ",".join(["%s"] * len(chunk))
        allowed.update(
            row["id"]
            for row in fetch_all(
                f"SELECT r.id FROM researchers r WHERE {where} AND r.id IN ({placeholders})",
                (*params, *chunk),
            )
        )
    return allowed


def researcher_search_suggestion(search: str | None, *, listed_only: bool = True) -> str | None:
    """"Did you mean ...?" text when ``search`` only matched by similar spelling.

    Uses the index's cached result for the same query, so calling it after
    search_researchers costs one primary-key lookup.
    """
    if not _researcher_index.query_words(search):
        return None
    result = _name_index().search(search, listed_only=listed_only)
    if not result.corrections or result.corrected_from is None:
        return None
    row = fetch_one(
        "SELECT first_name, last_name FROM researchers WHERE id = %s",
        (result.corrected_from,),
    )
    if not row:
        return None
    return _researcher_index.suggest_query(
        search, dict(result.corrections), f"{row['first_name'] or ''} {row['last_name'] or ''}",
    )


def search_researcher_options(*, search: str = "", researcher_ids: list[int] | None = None) -> list[dict]:
    """Return a bounded name chooser, or names for an existing selection."""
    if researcher_ids:
        placeholders = ",".join(["%s"] * len(researcher_ids))
        return fetch_all(
            f"SELECT r.id, CONCAT_WS(' ', r.first_name, r.last_name) AS name, "
            f"COALESCE(i.name, r.affiliation) AS affiliation "
            f"FROM researchers r LEFT JOIN institutions i ON i.id = r.institution_id "
            f"WHERE r.id IN ({placeholders}) AND r.hidden = FALSE "
            f"ORDER BY r.last_name, r.first_name LIMIT 50",
            tuple(researcher_ids),
        )
    words = _researcher_index.query_words(search)
    if len(" ".join(words)) < 2:
        return []
    ids = _name_index().search(search, listed_only=False).ids[:20]
    if not ids:
        return []
    placeholders = ",".join(["%s"] * len(ids))
    rows = fetch_all(
        f"SELECT r.id, CONCAT_WS(' ', r.first_name, r.last_name) AS name, "
        f"COALESCE(i.name, r.affiliation) AS affiliation "
        f"FROM researchers r LEFT JOIN institutions i ON i.id = r.institution_id "
        f"WHERE r.id IN ({placeholders}) AND r.hidden = FALSE",
        tuple(ids),
    )
    by_id = {row["id"]: row for row in rows}
    return [by_id[i] for i in ids if i in by_id]
