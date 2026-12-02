"""Re-verify OpenAlex identifiers set before the title check (#244, #266).

Before 16 Oct 2026, enrich_publication accepted a DOI from the page's links
without checking the work's title, and the link extractor attaches a link to
the nearest title. Some papers therefore carry the DOI/OpenAlex ID of a
neighbouring entry. get_unenriched_papers never revisits a paper once it has
an openalex_id, so those rows need a one-off re-check.

Each candidate's work is fetched by ID (50 per filter request, charged to the
shared daily OpenAlex budget) and classified:

- verified: the work's title and an author match the paper.
- cleared: clear evidence the work is another one: no shared author surname
  (unless the titles differ only by typos/spelling, or the paper is a thesis's
  main title), a book whose title is not the paper's (a variant of the paper's
  title, up to two respelled/inflected words, goes to review when the book
  shares an author surname or lists no authors), or a
  title that exactly matches a different paper in the database. The DOI, OpenAlex ID, OpenAlex coauthors
  and topics, an abstract copied from the work, and the matching
  paper_links.doi are removed; the paper becomes eligible for enrichment again.
- review: anything else (OpenAlex often keeps a working-paper title).

Every decision is recorded in openalex_identifier_checks, which doubles as the
review list and makes the job resumable.
"""
from __future__ import annotations

import logging
import re
import time
import unicodedata
from dataclasses import dataclass

import requests

from backend.database import fetch_all, get_connection
from backend.database.papers import find_papers_by_titles, has_title_identity, normalize_title
from backend.database.researchers import matches_author_name
from backend.enrichment import openalex
from backend.enrichment.doi_resolver import normalize_doi

logger = logging.getLogger(__name__)

# #244 (title check before accepting a DOI) deployed on 15 Oct 2026.
CUTOFF = '2026-10-16'
BATCH_SIZE = 50
_SELECT = 'id,doi,title,display_name,type,authorships,abstract_inverted_index,publication_year'
# Clears whose rules changed after they were applied (title variants, #306 and
# later); belongs_to_other_paper is left alone, its owners may since be merged.
RECLASSIFY_REASONS = ('book_mismatch', 'no_author_overlap')
_BOOK_TYPES = {'book', 'edited-book', 'monograph', 'reference-book', 'book-set', 'book-series'}


@dataclass
class Verdict:
    verdict: str  # 'verified' | 'cleared' | 'review'
    reason: str
    matched_paper_id: int | None = None
    clear_abstract: bool = False


def _fold(text: str) -> str:
    text = unicodedata.normalize('NFKD', text or '')
    return ''.join(c for c in text if not unicodedata.combining(c)).casefold()


_GERMAN = str.maketrans({'ä': 'ae', 'ö': 'oe', 'ü': 'ue', 'ß': 'ss', 'Ä': 'Ae', 'Ö': 'Oe', 'Ü': 'Ue'})


def _name_tokens(name: str) -> set[str]:
    """Tokens under both foldings: Müller -> {muller, mueller}."""
    tokens = set()
    for text in (name or '', (name or '').translate(_GERMAN)):
        tokens |= {t for t in re.split(r'[^\w]+', _fold(text)) if len(t) > 1}
    return tokens


def _romanisation_ambiguous(authors: list[dict], work_names: list[str]) -> bool:
    """A work author with our author's first name, or initial plus a similar
    surname (Chou/Zhou), may be the same person under another spelling."""
    from difflib import SequenceMatcher
    for author in authors:
        first = sorted(_name_tokens((author.get('first_name') or '').split(' ')[0]) or {''})[0]
        last = _fold(author.get('last_name') or '')
        for name in work_names:
            parts = _fold(name).replace('.', ' ').split()
            if len(parts) < 2 or not first:
                continue
            if parts[0] == first:
                return True
            if parts[0][0] == first[0] and SequenceMatcher(None, parts[-1], last).ratio() >= 0.5:
                return True
    return False


_FUNCTION_WORDS = {'and', 'for', 'of', 'the', 'in', 'on', 'a', 'an', 'to', 'with'}
# British/American spellings, applied to both words: decentralised/decentralized,
# organisation/organization, analyse/analyze, labour/labor, modelling/modeling.
_SPELLING = [
    (re.compile(r'isation(s?)$'), r'ization\1'),
    (re.compile(r'is(e|ed|es|ing|er|ers)$'), r'iz\1'),
    (re.compile(r'ys(e|ed|es|ing)$'), r'yz\1'),
    (re.compile(r'our(s?)$'), r'or\1'),
    (re.compile(r'll(ed|ing|er|ers)$'), r'l\1'),
]


def _spelling_key(word: str) -> str:
    if len(word) < 6:
        return word
    for pattern, repl in _SPELLING:
        word = pattern.sub(repl, word)
    return word


def _same_spelling(x: str, y: str) -> bool:
    """The same word up to accents or British/American spelling."""
    return _fold(x) == _fold(y) or _spelling_key(_fold(x)) == _spelling_key(_fold(y))


def _garbled_variant(x: str, y: str) -> bool:
    """Same word with accented letters garbled (mojibake): forât/forêt.
    Every differing position holds a non-ASCII letter on both sides."""
    if len(x) != len(y) or len(x) < 4:
        return False
    diffs = [(c, d) for c, d in zip(x, y) if c != d]
    return bool(diffs) and all(not c.isascii() and not d.isascii() for c, d in diffs)


_INFLECTIONS = ('s', 'es', 'ed', 'ing')


def _inflected(x: str, y: str) -> bool:
    """One word is the other plus an inflection suffix (rule/rules,
    market/markets), -ies/-y (policies/policy) or -is/-es (crisis/crises)."""
    short, long_ = sorted((x, y), key=len)
    if long_.endswith('ies') and short == long_[:-3] + 'y':
        return True
    if len(x) == len(y) >= 5 and {x[-2:], y[-2:]} == {'is', 'es'} and x[:-2] == y[:-2]:
        return True  # crisis/crises, analysis/analyses
    return len(short) >= 3 and any(long_ == short + suffix for suffix in _INFLECTIONS)


def _one_letter_dropped(x: str, y: str) -> bool:
    """One word is the other with one letter left out (Developmen). A swapped
    letter is not accepted: Content/Context, Health/Wealth are real words."""
    if abs(len(x) - len(y)) != 1:
        return False
    short, long_ = sorted((x, y), key=len)
    i = next((k for k, (c, d) in enumerate(zip(short, long_)) if c != d), len(short))
    return short[i:] == long_[i + 1:]


def _word_variant(x: str, y: str) -> bool:
    """One word replaced by an inflection, spelling variant or typo of itself
    (rule/rules, labor/labour, decentralized/decentralised, forât/forêt,
    Developmen). A typo is one dropped letter in words of 6+ letters that keep
    their first four letters, so Health/Wealth, Micro/Macroeconomic,
    Content/Context, Trade/Track and Risk/Rise stay different words."""
    if _same_spelling(x, y) or _garbled_variant(x, y) or _inflected(x, y):
        return True
    return min(len(x), len(y)) >= 6 and x[:4] == y[:4] and _one_letter_dropped(x, y)


_MAX_WORD_CHANGES = 2


def _main_titles_variant(a: str, b: str) -> bool:
    """Two titles that differ only in function words, respellings
    (labor/labour, -ized/-ised, accents) and at most two inflections or typos
    (rule/rules, Developmen, forât/forêt, Industrialisierun g). At least one
    content word must stay the same up to spelling."""
    from difflib import SequenceMatcher
    wa, wb = a.split(), b.split()
    changes = 0
    shared_content = False
    for op, i1, i2, j1, j2 in SequenceMatcher(None, wa, wb, autojunk=False).get_opcodes():
        x, y = wa[i1:i2], wb[j1:j2]
        if op == 'equal':
            shared_content = shared_content or any(w not in _FUNCTION_WORDS for w in x)
            continue
        if all(w in _FUNCTION_WORDS for w in x + y):
            continue
        if op != 'replace':
            return False  # a content word added or dropped
        if ''.join(x) == ''.join(y):
            changes += 1  # a word split in two
            continue
        x = [w for w in x if w not in _FUNCTION_WORDS]
        y = [w for w in y if w not in _FUNCTION_WORDS]
        if len(x) != len(y) or not all(_word_variant(p, q) for p, q in zip(x, y)):
            return False
        for p, q in zip(x, y):
            if _same_spelling(p, q):
                shared_content = True  # labor/labour, accents: the same word
            else:
                changes += 1  # an inflection or typo
    return shared_content and changes <= _MAX_WORD_CHANGES


def _clean_title(title: str | None) -> str:
    return normalize_title((title or '').replace('&', ' and '))


def _main_title(title: str | None) -> str:
    """The title before a subtitle (':' or a spaced dash)."""
    return _clean_title(re.split(r':|\s[-\u2013\u2014]\s', title or '', maxsplit=1)[0])


def _book_title_variant(title: str | None, book_title: str | None, allow_one_word: bool = False) -> bool:
    """The paper names the book itself: equal heads before ':'/',' or one a prefix,
    or main titles (before ':' or a dash) that differ only in function words or
    inflected/respelled words. With allow_one_word (the book shares an author
    surname), a one-word title equal to the book's main title counts too."""
    head = lambda t: _clean_title(re.split(r'[:,]', t or '', maxsplit=1)[0])
    a, b = head(title), head(book_title)
    if len(a.split()) >= 2 and len(b.split()) >= 2 and (a.startswith(b) or b.startswith(a)):
        return True
    a, b = _main_title(title), _main_title(book_title)
    if allow_one_word and a and a == b and has_title_identity(a):
        return True
    if len(a.split()) < 2 or len(b.split()) < 2:
        return False
    return a.startswith(b) or b.startswith(a) or _main_titles_variant(a, b)


def _title_variant(title: str | None, work_title: str | None) -> bool:
    """Whole titles that differ only by typos, spelling or inflection."""
    a, b = _clean_title(title), _clean_title(work_title)
    return len(a.split()) >= 2 and len(b.split()) >= 2 and _main_titles_variant(a, b)


# Words that make thesis-like titles look alike without naming a topic: with no
# shared author, "Essays in Labor Economics" is someone else's thesis.
_GENERIC_TITLE_WORDS = {
    'essays', 'essay', 'two', 'three', 'four', 'five', 'topics', 'studies', 'dissertation',
    'thesis', 'chapters', 'evidence', 'from',
}
_FIELD_WORDS = {
    'economics', 'economic', 'economy', 'labor', 'labour', 'development', 'public', 'finance',
    'financial', 'macroeconomics', 'microeconomics', 'macroeconomic', 'microeconomic', 'applied',
    'empirical', 'theoretical', 'international', 'trade', 'monetary', 'political', 'health',
    'environmental', 'urban', 'industrial', 'organization', 'organisation', 'behavioral',
    'behavioural', 'experimental', 'econometrics', 'policy', 'policies', 'markets', 'market',
    'history', 'growth', 'theory',
}


_THESIS_WORDS = {'essay', 'essays', 'thesis', 'dissertation'}


def _specific_title(title: str | None) -> bool:
    """A title that a typo-level or main-title match without a shared author can
    rest on: not thesis-like ("Essays on Firm Dynamics" is a common thesis title)
    and with at least two words that are neither function, generic nor field words."""
    words = _clean_title(title).split()
    if _THESIS_WORDS & set(words):
        return False
    words = [w for w in words
             if w not in _FUNCTION_WORDS and w not in _GENERIC_TITLE_WORDS and w not in _FIELD_WORDS]
    return len(words) >= 2


def _is_dissertation_main_title(title: str | None, work_title: str | None) -> bool:
    """The paper's whole title is the thesis's main title ("AI at work")."""
    return _clean_title(title) == _main_title(work_title)


def _surname_overlap(authors: list[dict], work_names: list[str]) -> bool:
    """Any of our authors' surname tokens in any OpenAlex author name."""
    work_tokens = set().union(*(_name_tokens(n) for n in work_names)) if work_names else set()
    for author in authors:
        surname = _name_tokens(author.get('last_name') or '')
        if surname and surname <= work_tokens:
            return True
        if surname & work_tokens and len(surname) > 1:
            return True  # compound surnames: "García López" vs "Garcia"
    return False


def _full_name_match(authors: list[dict], work_names: list[str]) -> bool:
    return any(matches_author_name(a.get('first_name') or '', a.get('last_name') or '', name)
               for a in authors for name in work_names if name)


def titles_match(title: str | None, work_title: str | None) -> bool:
    """The same comparison work_matches_paper applies to new enrichments."""
    if not has_title_identity(title) or not has_title_identity(work_title):
        return False
    clean = lambda value: normalize_title(value.replace('&', ' and ')).replace(' ', '')
    return clean(title) == clean(work_title)


def _near_identical(a: str | None, b: str | None) -> bool:
    """Typo-level difference (a dropped or swapped letter, a split word)."""
    from difflib import SequenceMatcher
    na, nb = normalize_title(a), normalize_title(b)
    return bool(na and nb) and SequenceMatcher(None, na, nb).ratio() >= 0.9


def abstract_hash(text: str | None) -> str | None:
    """Whitespace- and case-insensitive fingerprint of an abstract."""
    import hashlib
    norm = re.sub(r'\s+', ' ', text or '').strip().casefold()
    return hashlib.sha256(norm.encode('utf-8')).hexdigest() if norm else None


def compact_work(work: dict) -> dict:
    """The fields re-verification needs (cached in openalex_work_cache).

    The abstract is kept only as a hash: it is compared, never stored.
    """
    if 'author_names' in work and 'authorships' not in work:
        return work
    parsed = openalex._parse_work(work)
    return {
        'id': parsed['openalex_id'],
        'doi': parsed['doi'],
        'title': parsed['title'],
        'type': (work.get('type') or '').lower() or None,
        'author_names': [n for n in parsed['author_names'] if n],
        'abstract_hash': abstract_hash(parsed.get('abstract')),
    }


def classify(paper: dict, work: dict | None, authors: list[dict],
             title_owner_id: int | None = None) -> Verdict:
    """Decide what to do with a paper's identifier, given the work it points to.

    `work` is a raw or compact OpenAlex work (None when OpenAlex has no such work);
    `authors` are the paper's researchers ({first_name, last_name});
    `title_owner_id` is another paper in our database whose title equals the
    work's title.
    """
    if work is None:
        return Verdict('review', 'work_not_found')
    work = compact_work(work)
    work_title = work['title']
    work_names = [n for n in work['author_names'] if n]
    title_ok = titles_match(paper.get('title'), work_title)
    abstract_from_work = bool(work.get('abstract_hash')) and \
        abstract_hash(paper.get('abstract')) == work['abstract_hash']

    if title_ok and _full_name_match(authors, work_names):
        return Verdict('verified', 'title_and_author_match')
    if not title_ok and (work.get('type') or '') in _BOOK_TYPES:
        if not work_names:
            # No authors to compare: a book named like the paper may be the
            # author's own, so review it; an unrelated title is still cleared.
            if _book_title_variant(paper.get('title'), work_title):
                return Verdict('review', 'book_has_no_authors')
            return Verdict('cleared', 'book_mismatch', clear_abstract=abstract_from_work)
        if _surname_overlap(authors, work_names) and \
                _book_title_variant(paper.get('title'), work_title, allow_one_word=True):
            # The author's own book or volume with a subtitle/volume number.
            return Verdict('review', 'book_title_variant')
        return Verdict('cleared', 'book_mismatch', clear_abstract=abstract_from_work)
    if not title_ok and title_owner_id and title_owner_id != paper['id']:
        if _near_identical(paper.get('title'), work_title):
            # A typo of the owner's title: a duplicate for the merge, not a wrong ID.
            return Verdict('review', 'near_duplicate_of_other_paper', title_owner_id)
        return Verdict('cleared', 'belongs_to_other_paper', title_owner_id, abstract_from_work)
    if not work_names:
        return Verdict('review', 'work_has_no_authors')
    if not authors:
        return Verdict('review', 'paper_has_no_authors')
    if not _surname_overlap(authors, work_names):
        if title_ok:
            # Same title, no shared surname: a namesake work or a name we cannot match.
            return Verdict('review', 'title_match_no_author_overlap')
        specific = _specific_title(paper.get('title'))
        if specific and _title_variant(paper.get('title'), work_title):
            # A typo or respelling of the title (Developmen/Development): a
            # corporate or unmatched author name, not another work.
            return Verdict('review', 'title_variant_no_author_overlap')
        if specific and (work.get('type') or '') == 'dissertation' and \
                _is_dissertation_main_title(paper.get('title'), work_title):
            # The paper is the thesis's main title ("AI at work: how AI reshapes ...").
            return Verdict('review', 'dissertation_title_no_author_overlap')
        if _romanisation_ambiguous(authors, work_names):
            return Verdict('review', 'possible_name_variant')
        return Verdict('cleared', 'no_author_overlap', clear_abstract=abstract_from_work)
    if title_ok:
        return Verdict('verified', 'title_match_surname_overlap')
    return Verdict('review', 'title_differs')


# --- data access ----------------------------------------------------------------

def get_papers_to_verify(limit: int, after_id: int = 0) -> list[dict]:
    """Papers whose OpenAlex ID predates the title check and was never re-checked."""
    return fetch_all(
        """SELECT p.id, p.title, p.doi, p.openalex_id, p.abstract
           FROM papers p
           WHERE p.openalex_id IS NOT NULL AND p.id > %s
             AND (p.enrichment_attempted_at IS NULL OR p.enrichment_attempted_at < %s)
             AND NOT EXISTS (
                 SELECT 1 FROM openalex_identifier_checks c
                 WHERE c.paper_id = p.id AND c.openalex_id = p.openalex_id)
           ORDER BY p.id
           LIMIT %s""",
        (after_id, CUTOFF, limit),
    )


def count_papers_to_verify() -> int:
    rows = fetch_all(
        """SELECT COUNT(*) AS n FROM papers p
           WHERE p.openalex_id IS NOT NULL
             AND (p.enrichment_attempted_at IS NULL OR p.enrichment_attempted_at < %s)
             AND NOT EXISTS (
                 SELECT 1 FROM openalex_identifier_checks c
                 WHERE c.paper_id = p.id AND c.openalex_id = p.openalex_id)""",
        (CUTOFF,),
    )
    return int(rows[0]['n']) if rows else 0


def _authors_for(paper_ids: list[int]) -> dict[int, list[dict]]:
    if not paper_ids:
        return {}
    rows = fetch_all(
        f"""SELECT a.publication_id, r.first_name, r.last_name
            FROM authorship a JOIN researchers r ON r.id = a.researcher_id
            WHERE a.publication_id IN ({','.join(['%s'] * len(paper_ids))})""",
        tuple(paper_ids),
    )
    result: dict[int, list[dict]] = {pid: [] for pid in paper_ids}
    for row in rows:
        result[row['publication_id']].append(row)
    return result


def _title_owners(work_titles: list[str]) -> dict[str, int]:
    """Map a work title to the one paper in our database with exactly that title."""
    return {title: row['id'] for title, row in find_papers_by_titles(work_titles).items()}


# --- OpenAlex and the work cache ------------------------------------------------

class BudgetExhausted(Exception):
    pass


def load_cached_works(openalex_ids: list[str]) -> dict[str, dict | None]:
    """Works already fetched (None = OpenAlex has no such work)."""
    import json
    ids = list(dict.fromkeys(openalex_ids))
    found: dict[str, dict | None] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        rows = fetch_all(
            f"SELECT openalex_id, work FROM openalex_work_cache WHERE openalex_id IN ({','.join(['%s'] * len(chunk))})",
            tuple(chunk),
        )
        for row in rows:
            found[row['openalex_id']] = json.loads(row['work']) if row['work'] else None
    return found


def store_cached_works(works: dict[str, dict | None]) -> None:
    import json
    if not works:
        return
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.executemany(
                """INSERT INTO openalex_work_cache (openalex_id, work, fetched_at)
                   VALUES (%s, %s, UTC_TIMESTAMP())
                   ON DUPLICATE KEY UPDATE work = VALUES(work), fetched_at = VALUES(fetched_at)""",
                [(oid, json.dumps(work) if work else None) for oid, work in works.items()],
            )
        conn.commit()


def purge_work_cache() -> int:
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute('DELETE FROM openalex_work_cache')
            deleted = cursor.rowcount
        conn.commit()
    return deleted


def fetch_works(openalex_ids: list[str], cache: dict | None = None,
                persist: bool = False) -> dict[str, dict | None]:
    """Compact works by ID, 50 per budgeted filter request.

    IDs the filter does not return (merged or deleted works) fall back to a
    singleton lookup, which follows OpenAlex's merge redirect and, like
    lookup_by_doi, is not charged to the daily budget. `cache` maps ID -> work
    (or None) and is filled in place. With persist=True the cache is also read
    from and written to openalex_work_cache after every request, so budget spent
    survives a crash, a deploy, and the dry run before --apply.
    """
    cache = {} if cache is None else cache
    if persist:
        cache.update(load_cached_works([oid for oid in openalex_ids if oid not in cache]))
    wanted = [oid for oid in dict.fromkeys(openalex_ids) if oid not in cache]
    session = openalex._get_session() if wanted else None
    for start in range(0, len(wanted), BATCH_SIZE):
        chunk = wanted[start:start + BATCH_SIZE]
        params = {
            'filter': 'openalex:' + '|'.join(chunk),
            'per_page': BATCH_SIZE,
            'select': _SELECT,
        }
        if openalex.MAILTO:
            params['mailto'] = openalex.MAILTO
        try:
            resp = openalex._get_with_retry(session, f'{openalex.OPENALEX_BASE_URL}/works', params)
            resp.raise_for_status()
            results = resp.json().get('results', [])
        except openalex._BudgetExhausted as exc:
            raise BudgetExhausted from exc
        found = {}
        for work in results:
            oid = openalex._strip_prefix(work.get('id'), openalex._OPENALEX_PREFIX)
            if oid:
                found[oid.upper()] = work
        fetched = {}
        for oid in chunk:
            work = found.get(oid.upper())
            if work is None:
                work = _fetch_single(session, oid)
            if work is not False:
                fetched[oid] = compact_work(work) if work else None
        cache.update(fetched)
        if persist:
            store_cached_works(fetched)
        time.sleep(0.2)
    return {oid: cache.get(oid) for oid in openalex_ids if oid in cache}


def _fetch_single(session, oid: str):
    """Work dict, None when OpenAlex has no such work, False on a transient error."""
    try:
        resp = session.get(f'{openalex.OPENALEX_BASE_URL}/works/{oid}',
                           params={'select': _SELECT}, timeout=10)
        openalex.account_singleton_cost(resp)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning('OpenAlex lookup failed for %s: %s', oid, exc)
        return False


# --- planning and applying ------------------------------------------------------

def plan_batch(papers: list[dict], works: dict[str, dict | None]) -> list[tuple[dict, dict | None, Verdict]]:
    """Classify a batch of papers against their fetched works."""
    works = {oid: compact_work(w) if w else None for oid, w in works.items()}
    authors = _authors_for([p['id'] for p in papers])
    owners = _title_owners([w['title'] for w in works.values() if w and has_title_identity(w['title'])])
    plan = []
    for paper in papers:
        if paper['openalex_id'] not in works:
            continue  # transient fetch failure: retry on the next run
        work = works[paper['openalex_id']]
        owner = owners.get(work['title']) if work else None
        plan.append((paper, work, classify(paper, work, authors.get(paper['id'], []), owner)))
    return plan


def _json(value) -> str:
    import json
    return json.dumps(value, default=str)


def apply_verdict(paper: dict, work: dict | None, verdict: Verdict) -> bool:
    """Record the decision; on 'cleared', remove the identifier and what came with it.

    Everything a clear removes (DOI, abstract, enrichment_attempted_at, the
    OpenAlex coauthor and topic rows, nulled link DOIs) is saved as JSON in the
    check row's `backup`, which undo_clear restores. Skips (returns False) when
    the paper's identifier changed since planning.
    """
    work = compact_work(work) if work else None
    work_title = work['title'] if work else None
    work_doi = normalize_doi(work['doi']) if work else None
    paper_doi = normalize_doi(paper.get('doi'))
    # Clear the paper's DOI only when it is this work's DOI (it came from this match).
    clear_doi = bool(paper_doi and work_doi and paper_doi.casefold() == work_doi.casefold())
    with get_connection() as conn:
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute('SELECT openalex_id, doi, abstract, enrichment_attempted_at FROM papers '
                           'WHERE id = %s FOR UPDATE', (paper['id'],))
            row = cursor.fetchone()
            if not row or row['openalex_id'] != paper['openalex_id']:
                conn.rollback()
                return False
            backup = None
            if verdict.verdict == 'cleared':
                cursor.execute('SELECT display_name, openalex_author_id FROM openalex_coauthors '
                               'WHERE paper_id = %s ORDER BY id FOR UPDATE', (paper['id'],))
                coauthors = cursor.fetchall()
                cursor.execute('SELECT openalex_topic_id, topic_name, subfield_name, field_name, domain_name, score '
                               'FROM paper_topics WHERE paper_id = %s ORDER BY id FOR UPDATE', (paper['id'],))
                topics = cursor.fetchall()
                nulled_links = []
                if work_doi:
                    # Only the work's (cleared) DOI: the paper's own kept DOI stays on its links.
                    cursor.execute('SELECT id, doi FROM paper_links WHERE paper_id = %s AND doi IS NOT NULL FOR UPDATE',
                                   (paper['id'],))
                    nulled_links = [link for link in cursor.fetchall()
                                    if (normalize_doi(link['doi']) or '').casefold() == work_doi.casefold()]
                backup = {
                    'doi': row['doi'], 'abstract': row['abstract'],
                    'enrichment_attempted_at': row.get('enrichment_attempted_at'),
                    'doi_cleared': clear_doi, 'abstract_cleared': verdict.clear_abstract,
                    'coauthors': coauthors, 'topics': topics, 'links': nulled_links,
                }
                cursor.execute(
                    """UPDATE papers SET openalex_id = NULL, doi = IF(%s, NULL, doi),
                           abstract = IF(%s, NULL, abstract), enrichment_attempted_at = NULL
                       WHERE id = %s""",
                    (clear_doi, verdict.clear_abstract, paper['id']),
                )
                cursor.execute('DELETE FROM openalex_coauthors WHERE paper_id = %s', (paper['id'],))
                cursor.execute('DELETE FROM paper_topics WHERE paper_id = %s', (paper['id'],))
                for link in nulled_links:
                    cursor.execute('UPDATE paper_links SET doi = NULL WHERE id = %s', (link['id'],))
            cursor.execute(
                """INSERT INTO openalex_identifier_checks
                       (paper_id, openalex_id, doi, verdict, reason, work_title, matched_paper_id,
                        cleared_abstract, backup, restored_at, checked_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, UTC_TIMESTAMP())
                   ON DUPLICATE KEY UPDATE doi = VALUES(doi), verdict = VALUES(verdict),
                       reason = VALUES(reason), work_title = VALUES(work_title),
                       matched_paper_id = VALUES(matched_paper_id),
                       cleared_abstract = VALUES(cleared_abstract), backup = VALUES(backup),
                       restored_at = NULL, checked_at = VALUES(checked_at)""",
                # doi names the work's DOI: for a cleared row it is no longer this
                # paper's evidence (rename_merge excludes it).
                (paper['id'], paper['openalex_id'], work_doi, verdict.verdict, verdict.reason,
                 (work_title or '')[:1000] or None, verdict.matched_paper_id,
                 verdict.verdict == 'cleared' and verdict.clear_abstract,
                 _json(backup) if backup is not None else None),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()


def get_undo_candidates(paper_ids: list[int] | None = None, reason: str | None = None) -> list[dict]:
    """Cleared, not yet restored checks, optionally narrowed by paper or reason."""
    where, params = ["verdict = 'cleared'", 'restored_at IS NULL', 'backup IS NOT NULL'], []
    if paper_ids:
        where.append(f"paper_id IN ({','.join(['%s'] * len(paper_ids))})")
        params.extend(paper_ids)
    if reason:
        where.append('reason = %s')
        params.append(reason)
    return fetch_all(
        f"SELECT paper_id, openalex_id, reason FROM openalex_identifier_checks WHERE {' AND '.join(where)} "
        'ORDER BY paper_id', tuple(params),
    )


def get_cleared_for_reclassification(reasons: tuple[str, ...] = RECLASSIFY_REASONS) -> list[dict]:
    """Cleared, not restored checks with these reasons, shaped like plan_batch's papers
    (openalex_id is the cleared ID, which the paper itself no longer carries)."""
    return fetch_all(
        f"""SELECT p.id, p.title, p.doi, c.openalex_id, p.abstract, c.reason AS cleared_reason
            FROM openalex_identifier_checks c JOIN papers p ON p.id = c.paper_id
            WHERE c.verdict = 'cleared' AND c.restored_at IS NULL AND c.backup IS NOT NULL
              AND c.reason IN ({','.join(['%s'] * len(reasons))})
            ORDER BY p.id""",
        tuple(reasons),
    )


def undo_clear(paper_id: int, openalex_id: str, reason: str = 'undone') -> str:
    """Restore a clear from its backup. Returns 'restored' or why it was skipped.

    Only while the paper is still unenriched; the check becomes review/`reason`
    so later runs skip it and it stays on the review list. A dead-ID
    replacement (dead_id_replaced) is undone while the paper still holds the
    replacement: see _undo_replacement.
    """
    import json
    with get_connection() as conn:
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute(
                """SELECT backup, reason FROM openalex_identifier_checks
                   WHERE paper_id = %s AND openalex_id = %s AND verdict = 'cleared'
                     AND restored_at IS NULL FOR UPDATE""", (paper_id, openalex_id))
            check = cursor.fetchone()
            if not check or not check['backup']:
                conn.rollback()
                return 'no_backup'
            cursor.execute('SELECT openalex_id FROM papers WHERE id = %s FOR UPDATE', (paper_id,))
            row = cursor.fetchone()
            if not row:
                conn.rollback()
                return 'paper_gone'
            backup = json.loads(check['backup']) if isinstance(check['backup'], (str, bytes)) else check['backup']
            if check.get('reason') == DEAD_ID_REASON:
                return _undo_replacement(conn, cursor, paper_id, openalex_id, row, backup, reason)
            if row['openalex_id']:
                conn.rollback()
                return 're_enriched'
            cursor.execute(
                """UPDATE papers SET openalex_id = %s, doi = COALESCE(doi, %s),
                       abstract = COALESCE(abstract, %s), enrichment_attempted_at = %s
                   WHERE id = %s""",
                (openalex_id, backup.get('doi'), backup.get('abstract'),
                 backup.get('enrichment_attempted_at'), paper_id),
            )
            if backup.get('coauthors'):
                cursor.executemany(
                    'INSERT IGNORE INTO openalex_coauthors (paper_id, display_name, openalex_author_id) '
                    'VALUES (%s, %s, %s)',
                    [(paper_id, c['display_name'], c.get('openalex_author_id')) for c in backup['coauthors']],
                )
            if backup.get('topics'):
                cursor.executemany(
                    """INSERT IGNORE INTO paper_topics (paper_id, openalex_topic_id, topic_name, subfield_name,
                           field_name, domain_name, score) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    [(paper_id, t['openalex_topic_id'], t['topic_name'], t.get('subfield_name'),
                      t.get('field_name'), t.get('domain_name'), t.get('score')) for t in backup['topics']],
                )
            for link in backup.get('links') or []:
                cursor.execute('UPDATE paper_links SET doi = %s WHERE id = %s AND paper_id = %s AND doi IS NULL',
                               (link['doi'], link['id'], paper_id))
            cursor.execute(
                """UPDATE openalex_identifier_checks SET verdict = 'review', reason = %s,
                       restored_at = UTC_TIMESTAMP() WHERE paper_id = %s AND openalex_id = %s""",
                (reason, paper_id, openalex_id))
            conn.commit()
            return 'restored'
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()


def _undo_replacement(conn, cursor, paper_id, old_id, row, backup, reason) -> str:
    """Put the dead ID back: the paper's ID, DOI, year, OpenAlex coauthors and
    topics as they were, and drop the replacement's verified check row. Only
    while the paper still holds the replacement (otherwise 're_enriched')."""
    new_id = backup.get('replaced_by')
    if not new_id or row['openalex_id'] != new_id:
        conn.rollback()
        return 're_enriched'
    cursor.execute('UPDATE papers SET openalex_id = %s, doi = %s, year = %s WHERE id = %s',
                   (old_id, backup.get('doi'), backup.get('year'), paper_id))
    cursor.execute('DELETE FROM openalex_coauthors WHERE paper_id = %s', (paper_id,))
    if backup.get('coauthors'):
        cursor.executemany(
            'INSERT IGNORE INTO openalex_coauthors (paper_id, display_name, openalex_author_id) VALUES (%s, %s, %s)',
            [(paper_id, c['display_name'], c.get('openalex_author_id')) for c in backup['coauthors']],
        )
    cursor.execute('DELETE FROM paper_topics WHERE paper_id = %s', (paper_id,))
    if backup.get('topics'):
        cursor.executemany(
            """INSERT IGNORE INTO paper_topics (paper_id, openalex_topic_id, topic_name, subfield_name,
                   field_name, domain_name, score) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            [(paper_id, t['openalex_topic_id'], t['topic_name'], t.get('subfield_name'),
              t.get('field_name'), t.get('domain_name'), t.get('score')) for t in backup['topics']],
        )
    cursor.execute("""DELETE FROM openalex_identifier_checks
                      WHERE paper_id = %s AND openalex_id = %s AND reason = %s""",
                   (paper_id, new_id, REPLACED_ID_REASON))
    cursor.execute(
        """UPDATE openalex_identifier_checks SET verdict = 'review', reason = %s,
               restored_at = UTC_TIMESTAMP() WHERE paper_id = %s AND openalex_id = %s""",
        (reason, paper_id, old_id))
    conn.commit()
    return 'restored'


# --- dead identifiers -----------------------------------------------------------
# OpenAlex merges and deletes works; the old ID then answers 404 on /works/{id}
# (not just missing from the filter index, which lags for new works). Such a
# paper is re-resolved once by its DOI, then by title search, and the ID is
# replaced only on a verified match: exact title and an author's full name.

DEAD_ID_REASON = 'dead_id_replaced'          # check row of the old, dead ID
REPLACED_ID_REASON = 'replaced_dead_id'      # check row of the new ID


def get_missing_work_papers(limit: int) -> list[dict]:
    """Papers that still hold an ID the re-check could not fetch (review/work_not_found)."""
    return fetch_all(
        """SELECT p.id, p.title, p.doi, p.openalex_id, p.abstract
           FROM openalex_identifier_checks c
           JOIN papers p ON p.id = c.paper_id AND p.openalex_id = c.openalex_id
           WHERE c.verdict = 'review' AND c.reason = 'work_not_found'
           ORDER BY p.id
           LIMIT %s""",
        (limit,),
    )


def _author_names(authors: list[dict]) -> list[str]:
    names = [f"{a.get('first_name') or ''} {a.get('last_name') or ''}".strip() for a in authors]
    return [n for n in names if len(n.split()) >= 2]


def reresolve_dead_id(paper: dict, authors: list[dict], allow_search: bool = True) -> dict | None:
    """The paper's current OpenAlex work (openalex._parse_work form), or None.

    First the paper's own DOI (a free singleton lookup), then one title search
    (one request from the daily budget). Only a work that passes
    openalex.work_matches_paper for one of the paper's authors, and is not the
    dead ID itself, counts.
    """
    title = paper.get('title')
    names = _author_names(authors)
    if not names or not has_title_identity(title):
        return None
    old = (paper.get('openalex_id') or '').upper()
    doi = normalize_doi(paper.get('doi'))
    if doi:
        found = openalex.lookup_by_doi(doi)
        if found and (found.get('openalex_id') or '').upper() not in ('', old) and \
                any(openalex.work_matches_paper(found, title, name) for name in names):
            return found
    if allow_search:
        found = openalex.search_work(title, names)
        if found and (found.get('openalex_id') or '').upper() not in ('', old):
            return found
    return None


def resolve_missing_work(paper: dict, authors: list[dict], allow_search: bool = True) -> tuple[str, dict | None]:
    """For a paper whose stored work was not found:

    ('exists', compact work) when OpenAlex now returns it after all (index lag),
    ('replacement', parsed work) on a verified match under a new ID,
    ('search_needed', None) when the DOI gave nothing and allow_search is
    False (a dry run: the budgeted search is left to --apply),
    ('missing', None) when it is gone and nothing verified replaces it,
    ('error', None) on a transient failure (retry later).
    """
    work = _fetch_single(openalex._get_session(), paper['openalex_id'])
    if work is False:
        return 'error', None
    if work:
        return 'exists', compact_work(work)
    found = reresolve_dead_id(paper, authors, allow_search)
    if found:
        return 'replacement', found
    if not allow_search and _author_names(authors) and has_title_identity(paper.get('title')):
        return 'search_needed', None
    return 'missing', None


def replace_dead_id(paper: dict, found: dict) -> bool:
    """Swap a dead OpenAlex ID for its verified replacement, in one transaction.

    The paper takes the new work's ID, DOI (kept if the work has none; a
    supplement DOI is dropped), OpenAlex coauthors and topics; its abstract is
    kept. Two check rows record it: the old ID as cleared/dead_id_replaced
    (with the replaced data as backup, which undo_clear restores) and the new
    ID as verified/replaced_dead_id (naming the old ID). Skips (False) when
    the paper's ID changed since it was read.
    """
    from backend.config import fix_encoding

    old_id, new_id = paper['openalex_id'], found['openalex_id']
    new_doi = normalize_doi(found.get('doi'))
    with get_connection() as conn:
        cursor = conn.cursor(dictionary=True)
        try:
            cursor.execute('SELECT openalex_id, doi, year FROM papers WHERE id = %s FOR UPDATE', (paper['id'],))
            row = cursor.fetchone()
            if not row or row['openalex_id'] != old_id:
                conn.rollback()
                return False
            cursor.execute('SELECT display_name, openalex_author_id FROM openalex_coauthors '
                           'WHERE paper_id = %s ORDER BY id FOR UPDATE', (paper['id'],))
            old_coauthors = cursor.fetchall()
            cursor.execute('SELECT openalex_topic_id, topic_name, subfield_name, field_name, domain_name, score '
                           'FROM paper_topics WHERE paper_id = %s ORDER BY id FOR UPDATE', (paper['id'],))
            old_topics = cursor.fetchall()
            doi = new_doi or normalize_doi(row['doi'])
            cursor.execute('UPDATE papers SET openalex_id = %s, doi = %s, year = COALESCE(year, %s) WHERE id = %s',
                           (new_id, doi, found.get('year'), paper['id']))
            cursor.execute('DELETE FROM openalex_coauthors WHERE paper_id = %s', (paper['id'],))
            coauthors = found.get('coauthors') or []
            if coauthors:
                cursor.executemany(
                    'INSERT IGNORE INTO openalex_coauthors (paper_id, display_name, openalex_author_id) '
                    'VALUES (%s, %s, %s)',
                    [(paper['id'], fix_encoding(c['display_name'])[0], c.get('openalex_author_id'))
                     for c in coauthors],
                )
            cursor.execute('DELETE FROM paper_topics WHERE paper_id = %s', (paper['id'],))
            topics = found.get('topics') or []
            if topics:
                cursor.executemany(
                    """INSERT IGNORE INTO paper_topics (paper_id, openalex_topic_id, topic_name, subfield_name,
                           field_name, domain_name, score) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    [(paper['id'], t['openalex_topic_id'], t['topic_name'], t.get('subfield_name'),
                      t.get('field_name'), t.get('domain_name'), t.get('score')) for t in topics],
                )
            backup = {'doi': row['doi'], 'year': row.get('year'), 'coauthors': old_coauthors,
                      'topics': old_topics, 'replaced_by': new_id}
            upsert = """INSERT INTO openalex_identifier_checks
                           (paper_id, openalex_id, doi, verdict, reason, work_title, matched_paper_id,
                            cleared_abstract, backup, restored_at, checked_at)
                       VALUES (%s, %s, %s, %s, %s, %s, NULL, FALSE, %s, NULL, UTC_TIMESTAMP())
                       ON DUPLICATE KEY UPDATE doi = VALUES(doi), verdict = VALUES(verdict),
                           reason = VALUES(reason), work_title = VALUES(work_title),
                           matched_paper_id = NULL, cleared_abstract = FALSE, backup = VALUES(backup),
                           restored_at = NULL, checked_at = VALUES(checked_at)"""
            cursor.execute(upsert, (paper['id'], old_id, None, 'cleared', DEAD_ID_REASON, None, _json(backup)))
            cursor.execute(upsert, (paper['id'], new_id, new_doi, 'verified', REPLACED_ID_REASON,
                                    (found.get('title') or '')[:1000] or None,
                                    _json({'replaced_openalex_id': old_id})))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.close()
    try:
        openalex._backfill_researcher_openalex_ids(paper['id'], coauthors)
    except Exception:
        logger.warning('Could not backfill author IDs for paper %s', paper['id'], exc_info=True)
    return True
