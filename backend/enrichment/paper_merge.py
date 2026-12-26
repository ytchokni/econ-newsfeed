"""Post-enrichment duplicate paper merging.

After OpenAlex enrichment assigns DOIs and OpenAlex IDs, this module finds papers
sharing the same identifier and merges them into a single canonical record.
Also finds matching normalized titles with identical author sets.
"""
import logging
import re
import unicodedata
from difflib import SequenceMatcher
from backend.database import fetch_all, get_connection
from backend.database.snapshots import STATUS_ORDER, _STATUS_RANK
from backend.database.papers import compute_title_hash, normalize_title, has_title_identity
from backend.publication_rules import JOURNAL_STATUSES, is_journal_venue, is_preprint_doi, is_working_paper_series

logger = logging.getLogger(__name__)

# Tables with paper_id FK that need row reassignment before deleting duplicates.
_CHILD_TABLES = [
    ("authorship", "publication_id"),
    ("paper_urls", "paper_id"),
    ("paper_links", "paper_id"),
    ("feed_events", "paper_id"),
    ("paper_snapshots", "paper_id"),
    ("openalex_coauthors", "paper_id"),
    ("paper_topics", "paper_id"),
    # A user tracking both copies keeps one row (the duplicate's cascades).
    ("user_tracked_papers", "paper_id"),
]


def find_duplicate_groups() -> list[list[int]]:
    """Find groups of papers sharing the same DOI or OpenAlex ID."""
    doi_groups = fetch_all(
        """SELECT doi, GROUP_CONCAT(id ORDER BY discovered_at) AS ids
           FROM papers WHERE doi IS NOT NULL
           GROUP BY doi HAVING COUNT(*) > 1"""
    )
    oa_groups = fetch_all(
        """SELECT openalex_id, GROUP_CONCAT(id ORDER BY discovered_at) AS ids
           FROM papers WHERE openalex_id IS NOT NULL
           GROUP BY openalex_id HAVING COUNT(*) > 1"""
    )

    raw_groups: list[set[int]] = []
    for row in doi_groups:
        raw_groups.append({int(x) for x in row['ids'].split(',')})
    for row in oa_groups:
        raw_groups.append({int(x) for x in row['ids'].split(',')})

    return _connected_groups(raw_groups)


def _connected_groups(groups):
    """Collapse every overlap, including bridges between previously separate groups."""
    merged = []
    for raw in groups:
        group = set(raw)
        while any(group & existing for existing in merged):
            overlaps = [existing for existing in merged if group & existing]
            for existing in overlaps:
                group.update(existing)
                merged.remove(existing)
        if len(group) > 1:
            merged.append(group)
    return [sorted(group) for group in merged]


def _compatible_identity(a, b, vocabulary: dict[str, int] | None = None):
    """Identifier equality alone is not evidence of a shared paper."""
    if not has_title_identity(a.get('title')) or not has_title_identity(b.get('title')):
        return False
    for key in ('doi', 'openalex_id'):
        if a.get(key) and b.get(key) and a[key].casefold() != b[key].casefold():
            return False
    aa, ba = set(a.get('author_ids') or []), set(b.get('author_ids') or [])
    if not aa or not ba or not (aa <= ba or ba <= aa):
        return False
    shared_id = any(a.get(key) and a.get(key) == b.get(key) for key in ('doi', 'openalex_id'))
    if not shared_id and (aa != ba or len(aa) < 2):
        return False
    # A single changed place, intervention, or negation can identify a different
    # paper despite near-perfect fuzzy similarity. Renames need source review;
    # only spelling variants and a revised sample period count as the same title.
    return same_paper_title(a['title'], b['title']) or spelling_variant_title(a['title'], b['title'], vocabulary)


# A four-digit sample-period range such as "1957-2020" or "1850–2020". Two-digit
# ends ("2018-19") are fiscal/edition labels and deliberately not matched.
_YEAR_RANGE = re.compile(
    r'(?<!\d)((?:1[5-9]|20)\d\d)\s*[-‐-―−]\s*((?:1[5-9]|20)\d\d)(?!\d)'
)
_MIN_SAMPLE_SPAN = 3


def _fold_latin_marks(text: str) -> str:
    """Drop accents on Latin letters (Naïve/Naive); keep marks other scripts need."""
    out = []
    for ch in unicodedata.normalize('NFD', text):
        if unicodedata.combining(ch) and out and 'LATIN' in unicodedata.name(out[-1], ''):
            continue
        out.append(ch)
    return unicodedata.normalize('NFC', ''.join(out))


def _title_identity(title: str) -> tuple[str, list[tuple[int, int]]]:
    """Spacing-, hyphen- and accent-insensitive title key plus its year ranges.

    normalize_title deletes hyphens, so "Infinite-Horizon" and "Infinite Horizon"
    differ only by a space; dropping spaces makes them equal without merging
    titles whose words differ.
    """
    text = unicodedata.normalize('NFKC', title or '')
    parts = _YEAR_RANGE.split(text)
    ranges = [(int(parts[i]), int(parts[i + 1])) for i in range(1, len(parts), 3)]
    key = '#'.join(normalize_title(_fold_latin_marks(p)).replace(' ', '') for p in parts[::3])
    return key, ranges


def _sample_period_revision(r1: tuple[int, int], r2: tuple[int, int]) -> bool:
    """One endpoint kept, the other moved: an updated sample, not a new report.

    Consecutive editions ("2020-2021" vs "2021-2022") move both endpoints.
    """
    if any(end - start < _MIN_SAMPLE_SPAN for start, end in (r1, r2)):
        return False
    return (r1[0] == r2[0]) != (r1[1] == r2[1])


def same_paper_title(t1: str | None, t2: str | None) -> bool:
    """Whether two titles name the same paper, given otherwise verified identity.

    Accepts normalize_title equality, hyphen/space/accent spelling variants, and
    at most one revised sample-period range. Any other wording or number change
    ("Part 1"/"Part 2", "Report 2022"/"Report 2023") is a different paper.
    """
    if not has_title_identity(t1) or not has_title_identity(t2):
        return False
    if normalize_title(t1) == normalize_title(t2):
        return True
    key1, ranges1 = _title_identity(t1)
    key2, ranges2 = _title_identity(t2)
    if key1 != key2 or len(ranges1) != len(ranges2):
        return False
    changed = [(r1, r2) for r1, r2 in zip(ranges1, ranges2) if r1 != r2]
    return len(changed) <= 1 and all(_sample_period_revision(r1, r2) for r1, r2 in changed)


_DIGITS = re.compile(r'\d+')
_TYPO_MIN_KEY = 30


def _variant_words(title: str) -> list[str]:
    """Title words with plural "s" and British/American "s"/"z" folded."""
    text = _fold_latin_marks(unicodedata.normalize('NFKC', title or ''))
    return [w.replace('z', 's').rstrip('s') or w for w in normalize_title(text).split()]


def _one_transposition_or_edit(a: str, b: str) -> bool:
    """Optimal string alignment distance of exactly one."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1
                                   and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]])
    short, long_ = sorted((a, b), key=len)
    i = next((k for k in range(len(short)) if short[k] != long_[k]), len(short))
    return short[i:] == long_[i + 1:]


_REAL_WORD_TITLES = 3


def title_vocabulary(titles) -> dict[str, int]:
    """In how many titles each word occurs: the words of real titles. A
    one-letter edit between two such words (Counties/Countries, Patent/
    Parent, Lending/Landing) is a different word, not a typo."""
    counts: dict[str, int] = {}
    for title in titles:
        for word in set(_variant_words(title)):
            counts[word] = counts.get(word, 0) + 1
    return counts


def spelling_variant_kind(t1: str | None, t2: str | None, vocabulary: dict[str, int] | None = None) -> str | None:
    """"spelling" or "typo" when two titles are spellings of one title (see
    spelling_variant_title), "real_words" when the one edit turns a word used
    in other titles into another such word, else None. Without a vocabulary
    the typo path is off."""
    if not has_title_identity(t1) or not has_title_identity(t2):
        return None
    if _DIGITS.findall(t1) != _DIGITS.findall(t2):
        return None
    w1, w2 = _variant_words(t1), _variant_words(t2)
    if ''.join(w1) == ''.join(w2):
        return "spelling"
    if len(w1) != len(w2) or len(''.join(w1)) < _TYPO_MIN_KEY:
        return None
    diff = [i for i, (x, y) in enumerate(zip(w1, w2)) if x != y]
    if len(diff) != 1:
        return None
    x, y = w1[diff[0]], w2[diff[0]]
    if not (min(len(x), len(y)) >= 5 and x[0] == y[0] and _one_transposition_or_edit(x, y)):
        return None
    if vocabulary is None:
        return "real_words"
    if min(vocabulary.get(x, 0), vocabulary.get(y, 0)) >= _REAL_WORD_TITLES:
        return "real_words"
    return "typo"


def spelling_variant_title(t1: str | None, t2: str | None, vocabulary: dict[str, int] | None = None) -> bool:
    """Two spellings of one title, for papers whose identity is otherwise
    verified (the same authors): plural "s" ("Credit Choice(s)"), British and
    American spelling ("digitalisation"), words written joined or apart
    ("rearview"), or one typo inside a word of a long title ("Migratio
    Pathways", "Entreprenuers"). Numbers must be equal, and a typo may not
    touch a word's first letter: "possible"/"impossible" and "typical"/
    "atypical" are different words, and so are two words that each occur in
    other titles (vocabulary from title_vocabulary: Counties/Countries).
    Without a vocabulary only the spelling folds apply, no typos."""
    return spelling_variant_kind(t1, t2, vocabulary) in ("spelling", "typo")


# ── One journal article under two titles ──
#
# Wording that differs is not enough to merge two papers (see
# _compatible_identity), but a second article by the same authors in the same
# journal and year whose title only adds "in Germany" or "with the SCORE
# collaboration" does not exist: one page shortened the title.

_COLLABORATION = re.compile(r"[\s,:(–—-]+(?:with|by|for)\s+(?:the\s+)?(?:[\w&.'’-]+\s+){1,5}"
                            r"(?:collaboration|consortium|study\s+group|research\s+group)\)?\s*$", re.IGNORECASE)
# Words that make a separate item of the same authors, journal and year.
_OTHER_ITEM_WORDS = frozenset(
    "comment comments reply replies rejoinder response corrigendum erratum correction addendum appendix supplement "
    "supplementary part i ii iii iv one two three first second third online discussion introduction editorial review "
    "not no non without un".split())
_SUFFIX_STARTS = frozenset("in for from across among during with within over at".split())
_MAX_SUFFIX_WORDS = 3


def _article_words(title: str) -> list[str]:
    """_variant_words with more British/American pairs folded: behavioural /
    behavioral, analytical / analytic, labour / labor."""
    out = []
    for w in _variant_words(_COLLABORATION.sub('', title or '')):
        if len(w) >= 6:
            w = re.sub(r'our(?=(?:al|ally|ism|able|ed|ing)?$)', 'or', w)
            w = re.sub(r'ical(?=(?:ly)?$)', 'ic', w)
        elif w == 'labour':
            w = 'labor'
        out.append(w)
    return out


def _title_parts(title: str | None) -> tuple | None:
    """What same_article_title compares, computed once per row."""
    if not has_title_identity(title):
        return None
    words = _article_words(title)
    return _DIGITS.findall(title), words, ''.join(words)


def same_article_title(t1: str | None, t2: str | None) -> bool:
    return _same_title_parts(_title_parts(t1), _title_parts(t2))


def _same_title_parts(a: tuple | None, b: tuple | None) -> bool:
    """Titles that can name one article of the same authors in one journal and
    year: spelling, a collaboration's name at the end, up to three words added
    at the end ("... in Germany"), or one word inserted in a long title."""
    if not a or not b or a[0] != b[0]:
        return False
    if a[2] == b[2]:
        return True
    short, long_ = sorted((a[1], b[1]), key=len)
    extra = len(long_) - len(short)
    if extra < 1 or extra > _MAX_SUFFIX_WORDS or len(short) < 6:
        return False
    if long_[:len(short)] == short:
        added = long_[len(short):]
        return added[0] in _SUFFIX_STARTS and not _OTHER_ITEM_WORDS & set(added)
    if extra != 1 or len(short) < 9:
        return False
    at = next(i for i in range(len(short)) if short[i] != long_[i])
    return long_[at + 1:] == short[at:] and long_[at] not in _OTHER_ITEM_WORDS


def _venue_key(venue: str | None) -> str:
    text = _fold_latin_marks(unicodedata.normalize('NFKC', venue or '')).casefold().replace('&', ' and ')
    return re.sub(r'^the ', '', ' '.join(re.sub(r'[\W_]+', ' ', re.sub(r'\([^)]*\)', ' ', text)).split()))


def _article_year(paper: dict) -> int | None:
    """The journal's year; None when the row's year is its preprint's."""
    year = str(paper.get('year') or '')
    return int(year) if re.fullmatch(r'\d{4}', year) and not is_preprint_doi(paper.get('doi')) else None


def _same_article(a: dict, b: dict) -> bool:
    """Two rows are one journal article: both accepted or published in the
    same journal, years at most one apart (one may be unknown, not both), the
    authors of one all among the other's, titles as in same_article_title, no
    two publisher DOIs, and no page that lists both."""
    for p in (a, b):
        if p.get('status') not in JOURNAL_STATUSES or not is_journal_venue(p.get('venue')):
            return False
    if _venue_key(a['venue']) != _venue_key(b['venue']):
        return False
    ya, yb = _article_year(a), _article_year(b)
    if (ya is None and yb is None and str(a.get('year')) != str(b.get('year'))) or (ya and yb and abs(ya - yb) > 1):
        return False
    if not (ya or yb or a.get('year')):
        return False
    publisher = {p['doi'].casefold() for p in (a, b) if p.get('doi') and not is_preprint_doi(p['doi'])}
    if len(publisher) > 1:
        return False
    if a.get('openalex_id') and b.get('openalex_id') and a['openalex_id'] != b['openalex_id'] and not any(
            is_preprint_doi(p.get('doi')) for p in (a, b)):
        return False
    aa, ba = set(a.get('author_ids') or []), set(b.get('author_ids') or [])
    if not aa or not ba or not (aa <= ba or ba <= aa):
        return False
    if set(a.get('urls') or []) & set(b.get('urls') or []):
        return False
    return same_article_title(a['title'], b['title'])


def find_article_variant_groups() -> list[list[int]]:
    """Pairs of rows that are one journal article (_same_article). Rows are
    compared within a journal and first title word; authors and pages are read
    only for pairs whose titles fit."""
    buckets: dict[tuple[str, str], list[dict]] = {}
    last_id = 0
    while True:
        rows = fetch_all(
            """SELECT id, title, doi, openalex_id, status, venue, year FROM papers
               WHERE id > %s AND status IN ('accepted', 'published') AND venue IS NOT NULL
               ORDER BY id LIMIT 20000""", (last_id,))
        if not rows:
            break
        last_id = rows[-1]['id']
        for row in rows:
            parts = _title_parts(row['title'])
            if parts and len(parts[1]) >= 3:
                buckets.setdefault((_venue_key(row['venue']), parts[1][0]), []).append((row, parts))
    pairs = [(a, b) for rows in buckets.values() for i, (a, pa) in enumerate(rows) for b, pb in rows[i + 1:]
             if _same_title_parts(pa, pb)]
    del buckets
    ids = sorted({p['id'] for pair in pairs for p in pair})
    authors: dict[int, set] = {}
    urls: dict[int, set] = {}
    for at in range(0, len(ids), 1000):
        chunk = tuple(ids[at:at + 1000])
        marks = ','.join(['%s'] * len(chunk))
        for r in fetch_all(f"SELECT publication_id AS p, researcher_id AS r FROM authorship "
                           f"WHERE publication_id IN ({marks})", chunk):
            authors.setdefault(r['p'], set()).add(r['r'])
        for r in fetch_all(f"SELECT paper_id AS p, url FROM paper_urls WHERE paper_id IN ({marks})", chunk):
            urls.setdefault(r['p'], set()).add(r['url'])
    found = [sorted((a['id'], b['id'])) for a, b in pairs
             if _same_article(*({**p, 'author_ids': authors.get(p['id']), 'urls': urls.get(p['id'])} for p in (a, b)))]
    # Three rows of one article wait for the first merge.
    return [g for g in _connected_groups(found) if len(g) == 2]


def highest_known_status(statuses) -> str | None:
    """Return the furthest valid current status among duplicate paper rows."""
    known = set(statuses).intersection(STATUS_ORDER)
    return next((status for status in reversed(STATUS_ORDER) if status in known), None)


def _rename_keys(cursor, paper_ids, placeholders):
    """Strong link identifiers per paper, minus those re-verification cleared."""
    from backend.enrichment.rename_merge import (
        CLEARED_EVIDENCE_SQL, identifier_key_from_doi, link_identifier_keys,
    )

    cursor.execute(
        f"SELECT paper_id, url, doi FROM paper_links WHERE paper_id IN ({placeholders}) FOR UPDATE",
        tuple(paper_ids),
    )
    keys = {pid: set() for pid in paper_ids}
    for link in cursor.fetchall():
        keys[link['paper_id']].update(link_identifier_keys(link['url'], link['doi']))
    cursor.execute(
        f"""SELECT paper_id, doi FROM openalex_identifier_checks
            WHERE paper_id IN ({placeholders}) AND {CLEARED_EVIDENCE_SQL}""",
        tuple(paper_ids),
    )
    cleared = {pid: set() for pid in paper_ids}
    for row in cursor.fetchall():
        if key := identifier_key_from_doi(row['doi']):
            cleared[row['paper_id']].add(key)
    return keys, cleared


def merge_paper_group(paper_ids: list[int], rename: bool = False,
                      as_title: str | None = None, article: bool = False) -> bool:
    """Merge verified identities only; preserve coherent metadata and every source.

    With rename=True, pairs that are not spelling variants may still merge when
    they share a strong link identifier (rename_merge.compatible_rename); the
    caller has checked that no page lists both titles. The canonical row then
    takes the most recently discovered title.

    With as_title, the caller has title evidence that the rows are one work
    under that title (a page renamed one row's title to another row's title):
    rows are compared as if they carried as_title, so authors and identifiers
    must still agree, and the canonical row takes as_title. A refusal is then
    left for the caller to report.

    With article=True, rows of one journal article under two titles merge
    (_same_article); the one with the publisher's DOI, else the one with more
    authors, gives title and identifiers.
    """
    paper_ids = sorted(set(paper_ids))
    if len(paper_ids) < 2:
        return False
    with get_connection() as conn:
        cursor = conn.cursor(dictionary=True)
        try:
            placeholders = ','.join(['%s'] * len(paper_ids))
            cursor.execute(
                f"SELECT * FROM papers WHERE id IN ({placeholders}) ORDER BY id FOR UPDATE",
                tuple(paper_ids),
            )
            papers = sorted(cursor.fetchall(), key=lambda p: (
                p['discovered_at'] is not None, p['discovered_at'], p['id'],
            ))
            if len(papers) != len(paper_ids):
                conn.rollback()
                return False
            cursor.execute(
                f"SELECT publication_id, researcher_id FROM authorship WHERE publication_id IN ({placeholders}) FOR UPDATE",
                tuple(paper_ids),
            )
            authors = cursor.fetchall()
            for paper in papers:
                paper['author_ids'] = {a['researcher_id'] for a in authors if a['publication_id'] == paper['id']}
            compatible = _compatible_identity
            if rename:
                from backend.enrichment.rename_merge import compatible_rename, identifier_key_from_doi
                keys, cleared = _rename_keys(cursor, paper_ids, placeholders)
                for paper in papers:
                    paper['keys'] = keys[paper['id']] - cleared[paper['id']]
                    paper_key = identifier_key_from_doi(paper.get('doi'))
                    paper['paper_keys'] = {paper_key} - cleared[paper['id']] if paper_key else set()
                compatible = lambda a, b: _compatible_identity(a, b) or compatible_rename(a, b)
            elif article:
                cursor.execute(f"SELECT paper_id, url FROM paper_urls WHERE paper_id IN ({placeholders})",
                               tuple(paper_ids))
                page_rows = cursor.fetchall()
                for paper in papers:
                    paper['urls'] = {r['url'] for r in page_rows if r['paper_id'] == paper['id']}
                compatible = _same_article
                best = max(papers, key=lambda p: (bool(p['doi']) and not is_preprint_doi(p['doi']), len(p['author_ids'])))
            elif as_title is not None:
                compatible = lambda a, b: _compatible_identity({**a, 'title': as_title}, {**b, 'title': as_title})
            if any(not compatible(a, b) for i, a in enumerate(papers) for b in papers[i + 1:]):
                logger.log(logging.INFO if as_title is not None else logging.WARNING,
                           'Refused incompatible duplicate candidate group: %s', paper_ids)
                conn.rollback()
                return False

            canonical_id = papers[0]['id']
            cursor.execute(
                f"""UPDATE feed_events fe JOIN papers p ON p.id = fe.paper_id
                    SET fe.event_venue = p.venue, fe.event_source_url = p.source_url,
                        fe.event_metadata_captured = TRUE
                    WHERE fe.paper_id IN ({placeholders}) AND fe.event_metadata_captured = FALSE""",
                tuple(paper_ids),
            )
            ranked = sorted(papers, key=lambda p: _STATUS_RANK.get(p['status'], -1), reverse=True)
            status = highest_known_status(p['status'] for p in papers)
            venues = [p for p in ranked if p.get('venue') and (
                _STATUS_RANK.get(status, -1) <= _STATUS_RANK['working_paper'] or
                (_STATUS_RANK.get(p['status'], -1) > _STATUS_RANK['working_paper'] and
                 not is_working_paper_series(p['venue'])))]
            metadata = venues[0] if venues else ranked[0]
            link = next((p for p in ranked if p.get('draft_url') and p.get('draft_url_status') == 'valid'),
                        next((p for p in ranked if p.get('draft_url')), {}))
            first = lambda key: next((p[key] for p in ranked if p.get(key)), None)
            year = metadata.get('year') or first('year')
            if status in JOURNAL_STATUSES:
                # Not the year of a working-paper row or of a preprint's record.
                dated = [p for p in (metadata, *ranked) if p.get('year') and p['status'] in JOURNAL_STATUSES]
                year = next((p['year'] for p in dated if not is_preprint_doi(p.get('doi'))),
                            dated[0]['year'] if dated else None)
            doi, openalex_id = first('doi'), first('openalex_id')
            if article and best.get('doi'):
                doi, openalex_id = best['doi'], best['openalex_id'] or openalex_id
            cursor.execute(
                """UPDATE papers SET status = %s, venue = %s, year = %s, source_url = %s,
                   abstract = %s, doi = %s, openalex_id = %s, draft_url = %s,
                   draft_url_status = %s, draft_url_checked_at = %s, is_seed = %s WHERE id = %s""",
                (status, metadata.get('venue') if venues else None, year,
                 metadata.get('source_url') or first('source_url'), first('abstract'), doi,
                 openalex_id, link.get('draft_url'), link.get('draft_url_status') or 'unchecked',
                 link.get('draft_url_checked_at'), all(p.get('is_seed') for p in papers), canonical_id),
            )
            for paper in papers:
                if paper.get('source_url'):
                    cursor.execute(
                        'INSERT IGNORE INTO paper_urls (paper_id, url, discovered_at) VALUES (%s, %s, %s)',
                        (canonical_id, paper['source_url'], paper['discovered_at']),
                    )
            for duplicate in papers[1:]:
                # Reconcile metadata for URLs already on the canonical record
                # before UPDATE IGNORE leaves their duplicate rows to cascade.
                cursor.execute(
                    """UPDATE paper_links c JOIN paper_links d ON c.url = d.url
                       SET c.doi = COALESCE(c.doi, d.doi),
                           c.link_type = IF(c.link_type = 'other', d.link_type, c.link_type),
                           c.discovered_at = LEAST(c.discovered_at, d.discovered_at)
                       WHERE c.paper_id = %s AND d.paper_id = %s""",
                    (canonical_id, duplicate['id']),
                )
                for table, col in _CHILD_TABLES:
                    cursor.execute(f"UPDATE IGNORE `{table}` SET `{col}` = %s WHERE `{col}` = %s",
                                   (canonical_id, duplicate['id']))
            # Existing enriched links win over these bare draft URL fallbacks.
            for paper in papers:
                if paper.get('draft_url'):
                    cursor.execute(
                        "INSERT IGNORE INTO paper_links (paper_id, url, link_type, discovered_at) VALUES (%s, %s, 'other', UTC_TIMESTAMP())",
                        (canonical_id, paper['draft_url']),
                    )
            cursor.execute(
                """SELECT id FROM feed_events WHERE paper_id = %s AND event_type = 'new_paper'
                   ORDER BY created_at, id FOR UPDATE""", (canonical_id,),
            )
            for event in cursor.fetchall()[1:]:
                cursor.execute('DELETE FROM feed_events WHERE id = %s', (event['id'],))
            for duplicate in papers[1:]:
                cursor.execute('DELETE FROM papers WHERE id = %s', (duplicate['id'],))
            if rename:
                newest = max(papers, key=lambda p: (p['discovered_at'] is not None, p['discovered_at'], p['id']))
                if newest['id'] != canonical_id and newest['title'] != papers[0]['title']:
                    # The duplicate rows are gone, so the unique title_hash is free.
                    cursor.execute('UPDATE papers SET title = %s, title_hash = %s WHERE id = %s',
                                   (newest['title'], newest['title_hash'] or compute_title_hash(newest['title']),
                                    canonical_id))
            elif article and best['id'] != canonical_id:
                cursor.execute('UPDATE papers SET title = %s, title_hash = %s WHERE id = %s',
                               (best['title'], best['title_hash'] or compute_title_hash(best['title']), canonical_id))
            elif as_title is not None and papers[0]['title'] != as_title:
                cursor.execute('UPDATE papers SET title = %s, title_hash = %s WHERE id = %s',
                               (as_title, compute_title_hash(as_title), canonical_id))
            conn.commit()
            logger.info('Merged %d verified duplicates into paper %s', len(papers) - 1, canonical_id)
            return True
        except Exception:
            conn.rollback()
            logger.exception('Failed to merge papers %s', paper_ids)
            raise
        finally:
            cursor.close()


_FUZZY_THRESHOLD = 0.85

_STOP_WORDS = frozenset({
    'the', 'a', 'an', 'of', 'on', 'in', 'at', 'to', 'for',
    'and', 'or', 'by', 'with', 'from', 'as', 'is', 'are',
})


def _normalize(title: str) -> str:
    return normalize_title(title.replace("'s", '').replace("’s", ''))


def _content_words(title: str) -> list[str]:
    return [w for w in _normalize(title).split() if w not in _STOP_WORDS]


def _content_overlap(t1: str, t2: str) -> float:
    """Overlap coefficient on content words: |intersection| / min(|A|, |B|)."""
    s1, s2 = set(_content_words(t1)), set(_content_words(t2))
    if not s1 or not s2:
        return 0.0
    return len(s1 & s2) / min(len(s1), len(s2))


_SEQ_FLOOR = 0.5


def _title_similarity(t1: str, t2: str) -> float:
    w1 = _normalize(t1).split()
    w2 = _normalize(t2).split()
    if not w1 or not w2:
        return 0.0
    seq_ratio = SequenceMatcher(None, w1, w2).ratio()
    overlap = _content_overlap(t1, t2)
    # Overlap is the primary signal, but require a minimum sequence agreement
    # to guard against same-topic-different-paper false positives.
    if overlap > seq_ratio and seq_ratio < _SEQ_FLOOR:
        return seq_ratio
    return max(seq_ratio, overlap)


def find_fuzzy_duplicate_groups() -> list[list[int]]:
    """Find papers with identical author sets and normalized titles.

    The historical function name is retained for callers. Loose fuzzy matches
    cannot authorize a destructive merge.  Skips pairs that
    already share a DOI or OpenAlex ID (handled by find_duplicate_groups).
    """
    candidates = fetch_all("""
        SELECT p.id, p.title, p.doi, p.openalex_id,
               GROUP_CONCAT(a.researcher_id ORDER BY a.researcher_id) AS author_ids
        FROM papers p
        JOIN authorship a ON a.publication_id = p.id
        GROUP BY p.id, p.title, p.doi, p.openalex_id
        HAVING COUNT(a.researcher_id) >= 2
    """)

    # Group by identical author set
    vocabulary = title_vocabulary(row['title'] for row in candidates)
    by_authors: dict[str, list[dict]] = {}
    for row in candidates:
        key = row['author_ids']
        by_authors.setdefault(key, []).append(row)

    groups: list[list[int]] = []
    for author_key, papers in by_authors.items():
        if len(papers) < 2:
            continue
        for i in range(len(papers)):
            for j in range(i + 1, len(papers)):
                pi, pj = papers[i], papers[j]
                # Skip pairs that share an identifier (handled by find_duplicate_groups)
                if (pi['doi'] and pj['doi'] and pi['doi'] == pj['doi']):
                    continue
                if (pi['openalex_id'] and pj['openalex_id'] and pi['openalex_id'] == pj['openalex_id']):
                    continue
                if _compatible_identity({**pi, 'author_ids': author_key.split(',')},
                                        {**pj, 'author_ids': author_key.split(',')}, vocabulary):
                    groups.append(sorted([pi['id'], pj['id']]))

    return _connected_groups(groups)


def merge_duplicate_papers() -> int:
    """Find and merge all duplicate paper groups. Returns count of merges."""
    id_groups = find_duplicate_groups()
    fuzzy_groups = find_fuzzy_duplicate_groups()
    groups = _connected_groups(id_groups + fuzzy_groups)
    articles = find_article_variant_groups()
    if not groups and not articles:
        logger.info("No duplicate papers found")
        return 0
    logger.info("Found %d ID-based + %d fuzzy duplicate groups", len(id_groups), len(fuzzy_groups))

    logger.info("Found %d duplicate paper groups to merge", len(groups))
    merged = 0
    for group in groups:
        try:
            if merge_paper_group(group):
                merged += 1
        except Exception:
            logger.exception("Skipping failed merge for group %s", group)
    for group in articles:
        try:
            if merge_paper_group(group, article=True):
                merged += 1
        except Exception:
            logger.exception("Skipping failed article merge for group %s", group)
    logger.info("Completed %d/%d merges", merged, len(groups) + len(articles))
    return merged
