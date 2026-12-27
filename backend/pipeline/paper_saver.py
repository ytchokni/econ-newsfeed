"""Paper persistence — upsert, dedup, author linking.

Returns SaveResult objects describing what changed.
Does NOT create feed events — that is FeedEventEmitter's responsibility.
"""
from dataclasses import dataclass
import re
import unicodedata
from backend.database import (
    append_paper_snapshot,
    compute_title_hash,
    fetch_all,
    get_connection,
    get_researcher_id,
    normalize_title,
)
from backend.database.researchers import (
    DisambiguationNeeded, allow_disambiguation_in_transaction, answer_disambiguation,
    disambiguation_prefetch, is_abbreviation_of, is_compatible_name, is_initials_only, is_null_name,
    merge_researchers,
    prefetch_disambiguation, refresh_has_top5_for, split_full_name,
)
from backend.database.garbled_names import garbled_match
from backend.database.identity import (
    SHARED_PAGE, _core, _dl1, _norm_text, given_tokens_match, match_score, on_merge, page_ownership_problem,
    same_person, split_name, strip_repeated_surname,
)
from backend.database.snapshots import _STATUS_RANK
from backend.database.papers import has_title_identity, title_hash_candidates
from backend.publication_rules import JOURNAL_STATUSES, is_working_paper_series
from backend.config import guard_text_fields
from backend.pipeline.publication import _mostly_non_latin, clean_title, strip_coauthor_note
from datetime import datetime, timezone
import logging

_author_id_cache: dict[tuple[str, str, bool], int] = {}
# Rounds of "roll back, ask the model outside the transaction, save the rest"
# per page; a page needing more saves its remaining papers without asking.
_MAX_DISAMBIGUATION_ROUNDS = 10


def _forget_cached(keys: list[tuple[str, str]]) -> None:
    """Drop names cached by a rolled-back transaction: a researcher it
    inserted does not exist, and a cached id would point nowhere."""
    for key in keys:
        _author_id_cache.pop(key, None)


class _SaveInterrupted(Exception):
    """A paper's transaction stopped for a model answer: papers before `index`
    are saved (`results`), the connection has been returned."""

    def __init__(self, results: list, index: int, need: DisambiguationNeeded):
        super().__init__(str(need))
        self.results = results
        self.index = index
        self.need = need


_merged_into: dict[int, int] = {}


def _forget_merged(duplicate_id: int, canonical_id: int) -> None:
    """Point cached names at the surviving record after a researcher merge."""
    _merged_into[duplicate_id] = canonical_id
    for key, rid in list(_author_id_cache.items()):
        if rid == duplicate_id:
            _author_id_cache[key] = canonical_id


on_merge(_forget_merged)


def _current_id(researcher_id: int) -> int:
    """Follow merges made since the ID was looked up (e.g. by a Layer 2 merge)."""
    seen = set()
    while researcher_id in _merged_into and researcher_id not in seen:
        seen.add(researcher_id)
        researcher_id = _merged_into[researcher_id]
    return researcher_id

_SHARED_PAPER_THRESHOLD = 2
_SHARED_PAPER_THRESHOLD_WEAK = 5

_SIMILARITY_THRESHOLD = 0.5


@dataclass
class SaveResult:
    paper_id: int
    title: str
    is_new: bool
    new_to_this_url: bool
    status: str | None


@dataclass
class TitleRename:
    paper_id: int
    old_title: str
    new_title: str
    similarity: float


def _title_similarity(title_a: str | None, title_b: str | None) -> float:
    """Jaccard similarity on normalized word tokens. Used to detect title renames."""
    tokens_a = set(normalize_title(title_a).split())
    tokens_b = set(normalize_title(title_b).split())
    if not tokens_a or not tokens_b:
        return 0.0
    return len(tokens_a & tokens_b) / len(tokens_a | tokens_b)


_BRACKET_PREFIX = re.compile(r'^\[.*?\]\s*')


def validate_title_change(old_title: str, new_title: str) -> bool:
    """Return True only for genuine title renames, filtering LLM extraction artifacts.

    Rejects: identical-after-normalization, bracket prefix diffs, subtitle
    addition/removal, single-word addition/removal, hyphenation-only changes.
    """
    norm_old = normalize_title(old_title)
    norm_new = normalize_title(new_title)

    if norm_old == norm_new:
        return False

    stripped_old = normalize_title(_BRACKET_PREFIX.sub('', old_title))
    stripped_new = normalize_title(_BRACKET_PREFIX.sub('', new_title))
    if stripped_old == stripped_new:
        return False

    old_tokens = norm_old.split()
    new_tokens = norm_new.split()
    if abs(len(old_tokens) - len(new_tokens)) <= 1:
        shorter, longer = sorted([old_tokens, new_tokens], key=len)
        diff_count = 0
        j = 0
        for tok in longer:
            if j < len(shorter) and tok == shorter[j]:
                j += 1
            else:
                diff_count += 1
        diff_count += len(shorter) - j
        if diff_count <= 1:
            return False

    dehyphen_old = norm_old.replace(' ', '')
    dehyphen_new = norm_new.replace(' ', '')
    if dehyphen_old == dehyphen_new:
        return False

    if norm_old.startswith(norm_new) or norm_new.startswith(norm_old):
        return False

    return True


def _have_conflicting_urls(rid_a: int, rid_b: int) -> bool:
    """True if both researchers have personal websites and none overlap."""
    urls = fetch_all(
        "SELECT researcher_id, url FROM researcher_urls WHERE researcher_id IN (%s, %s)",
        (rid_a, rid_b),
    )
    urls_a = {r['url'] for r in urls if r['researcher_id'] == rid_a}
    urls_b = {r['url'] for r in urls if r['researcher_id'] == rid_b}
    if not urls_a or not urls_b:
        return False
    return len(urls_a & urls_b) == 0


def _merge_compatible_authors(paper_id: int) -> None:
    """Layer 2: merge researcher pairs on this paper sharing enough papers.

    Compatible names (initials/prefixes): 2+ shared papers.
    Any same-last-name pair: 5+ shared papers, no conflicting personal websites.
    """
    authors = fetch_all(
        """SELECT a.researcher_id, r.first_name, r.last_name, r.openalex_author_id
           FROM authorship a JOIN researchers r ON r.id = a.researcher_id
           WHERE a.publication_id = %s""",
        (paper_id,),
    )
    if len(authors) < 2:
        return
    if _merge_openalex_twins(authors):
        return

    by_last: dict[str, list[dict]] = {}
    for a in authors:
        by_last.setdefault(a['last_name'].lower().strip(), []).append(a)

    for last_key, group in by_last.items():
        if len(group) < 2:
            continue
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                a, b = group[i], group[j]
                if a['researcher_id'] == b['researcher_id']:
                    continue
                compatible = is_compatible_name(a['first_name'], b['first_name'])
                threshold = _SHARED_PAPER_THRESHOLD if compatible else _SHARED_PAPER_THRESHOLD_WEAK
                shared = fetch_all(
                    """SELECT COUNT(*) AS cnt FROM authorship a1
                       JOIN authorship a2 ON a1.publication_id = a2.publication_id
                       WHERE a1.researcher_id = %s AND a2.researcher_id = %s""",
                    (a['researcher_id'], b['researcher_id']),
                )
                if not shared or shared[0]['cnt'] < threshold:
                    continue
                if not compatible:
                    if not is_abbreviation_of(a['first_name'], b['first_name']):
                        continue
                    if _have_conflicting_urls(a['researcher_id'], b['researcher_id']):
                        continue
                canonical = a if len(a['first_name']) >= len(b['first_name']) else b
                duplicate = b if canonical is a else a
                try:
                    with get_connection() as conn:
                        merge_researchers(canonical['researcher_id'], duplicate['researcher_id'], conn)
                    logging.info(
                        "Layer 2 merge: %s %s (id=%d) absorbed %s %s (id=%d) — %d shared papers",
                        canonical['first_name'], canonical['last_name'], canonical['researcher_id'],
                        duplicate['first_name'], duplicate['last_name'], duplicate['researcher_id'],
                        shared[0]['cnt'],
                    )
                except Exception:
                    logging.exception(
                        "Layer 2 merge failed: %d into %d",
                        duplicate['researcher_id'], canonical['researcher_id'],
                    )
                return


def _merge_openalex_twins(authors: list[dict]) -> bool:
    """Merge two authors of one paper that share an OpenAlex ID and a name.

    One person listed twice ("Andrew Garin" and "Andy Garin") because the
    paper came from several pages that spell the name differently.
    """
    by_oa: dict[str, list[dict]] = {}
    for a in authors:
        if a.get('openalex_author_id'):
            by_oa.setdefault(a['openalex_author_id'], []).append(a)
    for group in by_oa.values():
        if len(group) != 2:
            continue
        a, b = group
        # Default strength: OpenAlex itself conflates Zhang/Zheng, Meyer/Mayer.
        if not same_person(a['first_name'], a['last_name'], b['first_name'], b['last_name']):
            continue
        from backend.database.identity import canonical_order, merge_researcher_into, researcher_weights
        try:
            with get_connection() as conn:
                cursor = conn.cursor(dictionary=True, buffered=True)
                try:
                    ranked = sorted(researcher_weights(cursor, [a['researcher_id'], b['researcher_id']]),
                                    key=canonical_order)
                    if len(ranked) == 2:
                        merge_researcher_into(cursor, ranked[0]['id'], ranked[1]['id'])
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    cursor.close()
            return True
        except Exception:
            logging.exception("OpenAlex twin merge failed: %s / %s", a['researcher_id'], b['researcher_id'])
    return False


def _page_owners(cursor, url: str) -> tuple[list[dict], str | None]:
    """Researchers tracking this URL (lowest ID first) and why the page should
    not be credited to them (see identity.page_ownership_problem), if any."""
    cursor.execute(
        """SELECT DISTINCT r.id, r.first_name, r.last_name FROM researchers r
           JOIN researcher_urls ru ON ru.researcher_id = r.id
           WHERE ru.url = %s ORDER BY r.id""",
        (url,),
    )
    owners = [{"id": row[0], "first_name": row[1], "last_name": row[2]}
              for row in cursor.fetchall() or []]
    if not owners:
        return [], None
    cursor.execute(
        """SELECT hc.content, hc.raw_html, ru.page_type FROM html_content hc
           JOIN researcher_urls ru ON ru.id = hc.url_id
           WHERE ru.url = %s AND (hc.content IS NOT NULL OR hc.raw_html IS NOT NULL)
           ORDER BY hc.timestamp DESC LIMIT 1""",
        (url,),
    )
    page = cursor.fetchall() or []
    text, raw = (page[0][0], page[0][1]) if page else (None, None)
    page_type = page[0][2] if page and len(page[0]) > 2 else None
    return owners, page_ownership_problem(owners, text, raw, url, page_type)


def _garbled_owner(owner: dict, first: str, last: str) -> bool:
    """A byline that is the owner's name with a corrupted letter ("Battal
    Do&an" on battaldogan.com, "Jaanika Merik\"ll"). The page is the evidence,
    as for strong matching; a given name lost entirely ("‰. Fize") is not enough."""
    kinds = garbled_match(first, last, owner['first_name'], owner['last_name'])
    return bool(kinds) and "unknown_token" not in kinds


def _is_owner_name(owner: dict, first: str, last: str) -> bool:
    """A byline name the owner's page may use for the owner (see _owner_byline_index)."""
    return bool(first) and (same_person(owner['first_name'], owner['last_name'], first, last, strong=True)
                            or _garbled_owner(owner, first, last))


def _owner_byline_index(owners: list[dict], authors: list[tuple[str, str]]) -> dict[int, int]:
    """Map byline positions to the page owner they name ({index: owner_id}).

    Each owner takes at most one byline author: the most specific match
    ("Dora L. Costa" over a co-author "D. Costa" is impossible to tell apart,
    so an exact name beats a full first name, which beats initials).
    """
    routed: dict[int, int] = {}
    for owner in owners:
        best = None
        for idx, (first, last) in enumerate(authors):
            if idx in routed or not first:
                continue
            if not _is_owner_name(owner, first, last):
                continue
            score = match_score(owner['first_name'], owner['last_name'], first, last)
            if best is None or score > best[0]:
                best = (score, idx)
        if best is not None:
            routed[best[1]] = owner['id']
    return routed


_VANCOUVER_GIVEN = re.compile(r'[A-Z]{1,3}|[A-Z](?: [A-Z]){1,2}')


def _vancouver_positions(byline: list[tuple[str, str] | None]) -> set[int]:
    """Byline positions whose given name is Vancouver-style initials ("Wiebe M",
    "Kennedy ED": medical and science publication lists).

    The byline counts as Vancouver when at least two names, and at least half
    of them, give bare capital initials, one of them two or more letters
    ("ED" is Erin D., not Ed). Each such given name is an initials string, not
    a first name.
    """
    named = [(i, b) for i, b in enumerate(byline) if b]
    hits = {i for i, (first, _) in named if _VANCOUVER_GIVEN.fullmatch(first.strip())}
    multi = any(len(byline[i][0].replace(' ', '')) >= 2 for i in hits)
    if len(hits) >= 2 and multi and 2 * len(hits) >= len(named):
        return hits
    return set()


def _initials(given: str) -> str:
    """'AC' / 'A C' -> 'A. C.'"""
    return ' '.join(f'{c}.' for c in given.replace(' ', ''))


def reversed_name(first: str, last: str, other_first: str, other_last: str) -> bool:
    """"Aczel" / "Balazs" against "Balazs" / "Aczel": full names, nothing else differs."""
    a, b = _norm_text(first), _norm_text(last)
    return (len(a) >= 2 and len(b) >= 2 and a != b and _norm_text(other_first) == b and _norm_text(other_last) == a
            and any(len(w) >= 2 for w in a.split()) and any(len(w) >= 2 for w in b.split()))


def _surname_core(first: str, last: str) -> str:
    return ''.join(_core(split_name(first, last)[1]))


def same_paper_author(first: str, last: str, other_first: str, other_last: str) -> bool:
    """Two bylines of one paper name the same person.

    The paper itself is the evidence, so beyond the default name match this
    accepts a garbled letter ("C. Yalç¼¶n" / "Cihan Yalçın"), a one-letter
    surname typo ("Mario Carillo" / "M. Carrillo") and the other strong
    variants (a former surname kept among the given names), but only for
    surnames of six letters or more: Zhang/Zheng or Meyer/Mayer can be two
    co-authors of one paper. An initials-only name never has more initials
    than the other name has given names.
    """
    if not first or not other_first:
        return False
    # "Y.-L. Sun" is not "Yixin Sun": initials beyond the other name's given
    # names may belong to a second co-author with that surname.
    ga, gb = split_name(first, last)[0], split_name(other_first, other_last)[0]
    for g1, g2 in ((ga, gb), (gb, ga)):
        if g1 and all(len(t) == 1 for t in g1) and len(g1) > len(g2):
            return False
    if same_person(first, last, other_first, other_last) or _same_paper_typo(ga, first, last, gb, other_first, other_last):
        return True
    # One full name split in two places: "Mame Mor Anta" Syll / "Mame Mor"
    # "Anta Syll" on one paper is one person.
    if len(_letters(f"{first} {last}")) >= 8 and _letters(f"{first} {last}") == _letters(f"{other_first} {other_last}"):
        return True
    # The same two names in the other order are not enough: "Hassan Ali" and
    # "Ali Hassan" can be two co-authors (unreverse_byline reads the page).
    for args in ((first, last, other_first, other_last), (other_first, other_last, first, last)):
        kinds = garbled_match(*args)
        if kinds and 'unknown_token' not in kinds:
            return True
    if _glued_initials(first, last, other_first, other_last) or _glued_initials(other_first, other_last, first, last):
        return True
    # Family name first on one byline: "Tingley Dustin" is the "Dustin H.
    # Tingley" of the same paper. Only against a name with a middle name or
    # initial: "Wang Wei" and "Wei Wang" can be two co-authors.
    for (f1, l1), (f2, l2) in (((first, last), (other_first, other_last)),
                               ((other_first, other_last), (first, last))):
        g1, s1 = split_name(f1, l1)
        if (len(g1) == 1 and len(s1) == 1 and len(g1[0]) > 1 and len(s1[0]) > 1
                and len(split_name(f2, l2)[0]) >= 2 and same_person(l1, f1, f2, l2)):
            return True
    return (same_person(first, last, other_first, other_last, strong=True)
            and min(len(_surname_core(first, last)), len(_surname_core(other_first, other_last))) >= 6)


def _consonants(word: str) -> str:
    return re.sub(r'[aeiouy]', '', word)


def _same_paper_typo(ga: list[str], first: str, last: str, gb: list[str], other_first: str, other_last: str) -> bool:
    """Misspellings that only the shared paper makes safe to read as one person.

    - the given names in another order: "Sadegh S. M." / "S. M. Sadegh" Eshaghnia;
    - the last letter of a long given name lost: "Krzyszto" / "Krzysztof". Not
      a vowel: Alexandr and Alexandra are two people;
    - wrong vowels in a long middle name after an equal first name:
      "Iones Kalenemar" / "Iones Kelanemer" Holban;
    - one wrong letter in a surname of eight or more letters when one given
      name has an extra initial: "A. Justin Kirkpatrick" / "Justin Kirpatrick".
    """
    if not ga or not gb:
        return False
    sa, sb = _surname_core(first, last), _surname_core(other_first, other_last)
    if not sa or not sb:
        return False
    if sa == sb:
        if sorted(ga) == sorted(gb) and any(len(t) >= 3 for t in ga):
            return True
        short, long_ = sorted((ga[0], gb[0]), key=len)
        if (len(short) >= 7 and long_[:-1] == short and long_[-1] not in 'aeiouy'
                and all(given_tokens_match(x, y) for x, y in zip(ga[1:], gb[1:]))):
            return True
        return (len(ga) == len(gb) == 2 and ga[0] == gb[0] and len(ga[0]) >= 4 and len(sa) >= 5
                and min(len(ga[1]), len(gb[1])) >= 7 and ga[1][0] == gb[1][0] and ga[1][-1] == gb[1][-1]
                and len(ga[1]) == len(gb[1]) and _consonants(ga[1]) == _consonants(gb[1]))
    if min(len(sa), len(sb)) >= 8 and sa[0] == sb[0] and sa[-1] == sb[-1] and _dl1(sa, sb):
        full_a, full_b = [t for t in ga if len(t) > 1], [t for t in gb if len(t) > 1]
        return bool(full_a) and full_a == full_b
    return False


def _glued_initials(first: str, last: str, other_first: str, other_last: str) -> bool:
    """Initials read as one given name: "On" Skans is "O. N." Skans, the
    "Oskar Nordström Skans" of the same paper. The given name is exactly the
    other name's initials (two or three of them) and the surnames are equal."""
    given, surname = split_name(first, last)
    other_given, other_surname = split_name(other_first, other_last)
    if len(given) != 1 or not surname or _core(surname) != _core(other_surname):
        return False
    initials = ''.join(t[0] for t in other_given if t)
    return 2 <= len(initials) <= 3 and all(len(t) > 1 for t in other_given) and given[0] == initials


def _paper_authors(cursor, paper_id: int) -> list[dict]:
    """Authors a paper already has (from this or other pages), with whether
    each one has a tracked page."""
    cursor.execute(
        """SELECT DISTINCT r.id, r.first_name, r.last_name,
                  EXISTS(SELECT 1 FROM researcher_urls ru WHERE ru.researcher_id = r.id)
           FROM authorship a JOIN researchers r ON r.id = a.researcher_id
           WHERE a.publication_id = %s""",
        (paper_id,),
    )
    return [{"id": row[0], "first_name": row[1] or "", "last_name": row[2] or "", "tracked": bool(row[3])}
            for row in cursor.fetchall() or []]


def _existing_author_for(first: str, last: str, existing: list[dict], taken: set[int]) -> int | None:
    """The one author the paper already has under this byline name, if any.

    An exact name wins (it is what get_researcher_id would return); otherwise
    exactly one compatible author must be left, so "J. Smith" on a paper with
    Jonathan and Jessica Smith resolves as before.
    """
    free = [e for e in existing if e['id'] not in taken]
    exact = [e for e in free if e['first_name'].strip().casefold() == first.strip().casefold()
             and e['last_name'].strip().casefold() == last.strip().casefold()]
    if exact:
        return exact[0]['id']
    hits = [e for e in free if same_paper_author(first, last, e['first_name'], e['last_name'])]
    return hits[0]['id'] if len(hits) == 1 else None


def _pub_byline(authors) -> list[tuple[str, str, bool] | None]:
    """(given, surname, initials_only) per byline position, None for unusable names.

    Vancouver-style initials ("Kennedy ED") become "E. D." with initials_only set.
    """
    byline = []
    for author in authors or ():
        name = _split_author(author) if author else None
        byline.append(name if name and name[1] else None)
    vancouver = _vancouver_positions(byline)
    return [None if b is None else (_initials(b[0]), b[1], True) if i in vancouver else (b[0], b[1], False)
            for i, b in enumerate(byline)]


def plausible_year(year) -> str | None:
    """A paper year no later than next year. "2305" or "2411" are arXiv
    identifiers (YYMM) and "2082" a typo; storing them sorts the paper first
    and shows a year that cannot be right."""
    if year is None:
        return None
    text = str(year).strip()
    if re.fullmatch(r'\d{4}', text) and int(text) > datetime.now(timezone.utc).year + 1:
        return None
    return year


def _split_author(author) -> tuple[str, str]:
    """(given names, surname) of an extracted author; ["Peter Hull", "Hull"] -> Peter / Hull.

    Placeholder parts ("null", "None") are dropped. When that leaves only a
    full name, it is split: ["A. Kovacs", "null"] -> A. / Kovacs, instead of a
    researcher called "A. Kovacs Null". A lone word stays a surname with no
    given name, which get_researcher_id rejects.
    """
    parts = [p for p in author if p and p.strip() and not is_null_name(p)]
    if not parts:
        return "", ""
    if len(parts) == 1:
        split = split_full_name(parts[0]) if len(author) > 1 else None
        return split if split else ("", parts[0])
    if len(parts) == 2:
        first, last = parts[0], parts[1]
    else:
        first, last = " ".join(parts[:-1]), parts[-1]
    # Initials in the surname slot: "Barbier E.B." -> E.B. / Barbier. A
    # surname is never only dotted initials.
    if _DOTTED_INITIALS.fullmatch(last.strip()) and not _DOTTED_INITIALS.fullmatch(first.strip()):
        first, last = last.strip(), first.strip()
    # An initial with the full name in brackets, as Tinbergen Institute
    # bylines write it: "A (Anne) Opschoor" -> Anne.
    bracketed = _BRACKETED_GIVEN.fullmatch(first.strip())
    if bracketed:
        first = bracketed.group(1).strip()
    # A particle read as the given name ("De" + "Frahan"): a surname-only
    # byline, which get_researcher_id refuses. Particles that are also given
    # names (Ben, Di, Le, Van, Da) are not listed.
    if first.strip().casefold() in _PARTICLE_ONLY_GIVEN:
        return "", f"{first.strip()} {last}".strip()
    return strip_repeated_surname(first, last), last


_BRACKETED_GIVEN = re.compile(r'(?:[^\W\d_]\.?\s*){1,3}\(\s*([^\W\d_][^()]*?)\s*\)')
_PARTICLE_ONLY_GIVEN = frozenset({"de", "del", "della", "der", "von", "dos", "das", "ten", "ter"})
# "E.B.", "A. P." and, without the last period, "A.R".
_DOTTED_INITIALS = re.compile(r'(?:[^\W\d_]\.\s*-?\s*){1,3}|(?:[^\W\d_]\.\s*-?\s*){1,2}[^\W\d_]')


def _letters(text: str) -> str:
    return _norm_text(text).replace(' ', '').replace('?', '')


def _name_spellings(first: str, last: str) -> set[str]:
    """A person's name written without spaces, both orders, plus initial +
    surname: Jinfei Sheng -> jinfeisheng, shengjinfei, jsheng."""
    given, surname = _letters(first), _letters(last)
    if not given or not surname:
        return set()
    return {given + surname, surname + given, given[0] + surname}


_HANDLE_PARTICLES = frozenset({'van', 'von', 'der', 'den', 'del', 'des', 'dos', 'das', 'ten', 'ter', 'les', 'la', 'le'})


def _url_handles(url: str) -> set[str]:
    """Host labels and path segments of a page address that could be a
    personal handle ("oavilamo", "shengjinfei"), as bare letters."""
    m = re.match(r'^[a-z]+://([^/?#]+)([^?#]*)', (url or '').casefold())
    if not m:
        return set()
    pieces = m.group(1).split('.') + m.group(2).split('/')
    out = set()
    for piece in pieces:
        letters = re.sub(r'[^a-z]', '', piece)
        if len(letters) >= 6:
            out.add(letters)
    return out


def _handle_fits_owner(handle: str, owners: list[dict]) -> bool:
    """Whether what a URL handle holds besides the owner's surname can be the
    owner's given name or initials: "svemanfre" for Sveva Manfredi,
    "oavilamo" for Óscar Ávila. "yamingcao" tracked for Yongquan Cao, or
    "lombardimichele" for Maria Lombardi, is another person's page filed
    under the wrong record: the "Yaming Cao" on its byline is real.

    The surname (or its longest prefix in the handle, "manfre" of Manfredi)
    splits the handle in two. One side must be the given name, a prefix of
    it or its initials ("sve" of Sveva, "o" of Óscar), the other empty or a
    stub of at most two letters (the "mo" of "oavilamo"). "marcolombardi"
    for Maria, "danielaweber" for Daniel or "yongquancao" for Yong is
    another person's handle."""
    for owner in owners:
        surname_words = _norm_text(owner.get('last_name') or '').split()
        candidates = [''.join(surname_words)] + [w for w in surname_words
                                                 if len(w) >= 3 and w not in _HANDLE_PARTICLES]
        best = ''
        for word in candidates:
            for n in range(len(word), 2, -1):
                if n > len(best) and word[:n] in handle:
                    best = word[:n]
                    break
        if not best:
            continue
        before, _, after = handle.partition(best)
        given_words = [w for w in _norm_text(owner.get('first_name') or '').split() if w]
        if not given_words:
            continue
        full = ''.join(given_words)
        initials = ''.join(w[0] for w in given_words)

        def fits(piece: str) -> bool:
            return bool(piece) and (piece == initials or full.startswith(piece)
                                    or any(w.startswith(piece) for w in given_words))
        if not before and not after:
            return True
        for given_side, other_side in ((before, after), (after, before)):
            if fits(given_side) and len(other_side) <= 2:
                return True
    return False


def phantom_byline_positions(byline: list, owners: list[dict], url: str) -> dict[int, str]:
    """Byline positions that are not a person: {index: reason}.

    - "handle": the page owner's name or the page's URL handle split into a
      different name. The model reads the site title "Shengjin Fei" (owner
      Jinfei Sheng, sites.google.com/site/shengjinfei), "Emrehan Aktug" as
      "Emre Hanaktug", "evakulenko" (Elena Vakulenko) as "Eva Kulenko" and
      sites.google.com/view/oavilamo as "Oavi Lamo", zhaoguozhan as "Guozhan
      Zhao". Only names whose letters, in either order, are exactly one of
      those spellings, and that are not the owner's name.
    - "fused": several co-authors run into one name ("Verónica Amarante
      Andrés Rius Andrea Vigorito"): the name holds another author's (or the
      owner's) full name plus at least two more words.
    """
    names = [(i, b[0], b[1]) for i, b in enumerate(byline) if b and b[0] and b[1]]
    # A handle counts only if it holds one of the owner's surname words: a
    # page tracked for the wrong person must not drop a real co-author.
    # (its first five letters: "svemanfre" for Sveva Manfredi).
    surname_words = {w[:5] for o in owners for w in _norm_text(o.get('last_name') or '').split()
                     if len(w) >= 3 and w not in _HANDLE_PARTICLES}
    handles = {h for h in (_url_handles(url) if owners else set())
               if any(w in h for w in surname_words) and _handle_fits_owner(h, owners)}
    owner_spellings = set()
    for owner in owners:
        owner_spellings |= _name_spellings(owner.get('first_name') or '', owner.get('last_name') or '')
    tokens_of = {i: _norm_text(f"{first} {last}").split() for i, first, last in names}
    owner_tokens = [_norm_text(f"{o.get('first_name') or ''} {o.get('last_name') or ''}").split() for o in owners]
    # Only names of 2+ words can be fused into another; a fused name has 4+.
    full_names = [(j, t) for j, t in tokens_of.items() if len(t) >= 2] + [(None, t) for t in owner_tokens if len(t) >= 2]
    out: dict[int, str] = {}
    for i, first, last in names:
        if any(_is_owner_name(o, first, last) for o in owners):
            continue
        spelled = {_letters(first) + _letters(last), _letters(last) + _letters(first)}
        if min(map(len, spelled)) >= 6 and spelled & (owner_spellings | handles):
            out[i] = 'handle'
            continue
        tokens = tokens_of[i]
        if len(tokens) < 4:
            continue
        for j, other in full_names:
            n = len(other)
            if j != i and len(tokens) >= n + 2 and any(
                    tokens[k:k + n] == other and _split_leaves_people(tokens, k, n)
                    for k in range(len(tokens) - n + 1)):
                out[i] = 'fused'
                break
    return out


class _PageText:
    """The stored text of the page being saved, read only when a name check needs it."""

    def __init__(self, conn, url: str):
        self._conn, self._url, self._text = conn, url, None
        self._judged = False
        self._raw = ''

    @property
    def raw(self) -> str:
        """The page text with its punctuation, spaces collapsed, casefolded."""
        self.text
        return self._raw

    @property
    def judged(self) -> bool:
        """Whether a name missing from the page means anything: the page has
        real text, in the Latin script (the model transliterates others)."""
        return len(self.text) >= 200 and self._judged

    @property
    def text(self) -> str:
        """The page as normalized words (identity._norm_text)."""
        if self._text is None:
            cursor = self._conn.cursor(buffered=True)
            try:
                cursor.execute(
                    """SELECT hc.content, IF(hc.content IS NULL, hc.raw_html, NULL) FROM html_content hc
                       JOIN researcher_urls ru ON ru.id = hc.url_id WHERE ru.url = %s
                       ORDER BY hc.timestamp DESC LIMIT 1""", (self._url,))
                row = (cursor.fetchall() or [None])[0]
            finally:
                cursor.close()
            stored = (row[0] or row[1] or '') if row else ''
            self._text = _norm_text(stored)
            self._raw = ' '.join(stored.split()).casefold()
            self._judged = not _mostly_non_latin(stored)
        return self._text


def _on_page(word: str, page: str) -> bool:
    """A normalized word stands on the page, also with its letters set apart
    by the markup ("B rian")."""
    return re.search(r'(?<!\w)' + r'\s?'.join(map(re.escape, word)) + r'(?!\w)', page) is not None


def _name_not_on_page(first: str, surname: str, page: str, owner_first: str) -> bool:
    """No full given name of the byline is on the page, nor its initial next
    to the surname ("J. Hickman", "Hickman, J"): the model made it up. The
    owner's own initial ("F. Fasani" on Francesco Fasani's page) is the owner."""
    words = _norm_text(first).split()
    full = [w for w in words if len(w) >= 3]
    if not full or any(_on_page(w, page) for w in full):
        return False
    if _norm_text(owner_first)[:1] == full[0][0]:
        return True
    initial, sur = re.escape(full[0][0]), re.escape(surname)
    return not re.search(rf'(?<!\w){initial}(?:\s\w)*\s{sur}(?!\w)|(?<!\w){sur}\s{initial}(?!\w)', page)


def invented_owner_positions(byline: list, owners: list[dict], url: str, page: _PageText) -> dict[int, dict]:
    """Byline positions where the model guessed the page owner's first name.

    A page that signs its papers "with X and Y" may show the owner's surname
    only in its address, and the model fills in a plausible given name:
    "Brian Hickman" for Brent Hickman (sites.google.com/view/hickmanbr),
    "Filippo Fasani" for Francesco. Such a name has the owner's surname and a
    full given name that stands nowhere on the page. A co-author with that
    surname is named on the page, at least by an initial. Pages in another
    script are not judged: the model transliterates their names.
    """
    out: dict[int, dict] = {}
    for owner in owners:
        surname = ' '.join(_norm_text(owner.get('last_name') or '').split())
        if len(surname) < 2 or any(b and _is_owner_name(owner, b[0], b[1]) for b in byline):
            continue
        # "Anastasia Fouka", or the surname first: "Fouka Anastasia"
        given = {}
        for i, b in enumerate(byline):
            if b and i not in out:
                if ' '.join(_norm_text(b[1]).split()) == surname:
                    given[i] = b[0]
                elif ' '.join(_norm_text(b[0]).split()) == surname:
                    given[i] = b[1]
        same = list(given)
        if len(same) != 1 or not any(len(w) >= 3 for w in _norm_text(given[same[0]]).split()):
            continue
        if not page.judged:
            continue
        text = page.text
        if not _on_page(surname, text) and surname.replace(' ', '') not in re.sub(r'[^a-z]', '', url.casefold()):
            continue
        if _name_not_on_page(given[same[0]], surname, text, owner.get('first_name') or ''):
            out[same[0]] = owner
    return out


def page_spelling(name: str, page: _PageText) -> str:
    """name without accents the model added: "Krûger" where the page writes
    "Kruger" and nowhere "Krûger". Only whole words, and only when dropping
    the accents gives exactly the page's word ("Müller" on a page with
    "Mueller" stays)."""
    if not name or name.isascii() or not page.judged:
        return name
    raw = unicodedata.normalize('NFC', page.raw)

    def fix(m: re.Match) -> str:
        word = unicodedata.normalize('NFC', m.group())
        plain = ''.join(c for c in unicodedata.normalize('NFKD', word) if not unicodedata.combining(c))
        if plain == word or not plain.isascii():
            return m.group()
        on_page = [re.search(rf'(?<!\w){re.escape(w.casefold())}(?!\w)', raw) for w in (word, plain)]
        return plain if on_page[1] and not on_page[0] else m.group()
    return re.sub(r'[^\W\d_][\w\u0300-\u036f]*', fix, name)


def _split_leaves_people(tokens: list[str], k: int, n: int) -> bool:
    """Whether the words around another name at tokens[k:k+n] can be other
    people. Each side must be empty or hold at least two words: "Juan Carlos
    Perez Garcia" holds "Carlos Perez" but is one person, not "Juan" plus
    "Garcia". Before a name at the end the words must be two full words:
    "Mohammad R" + "Jahan Parvar" is one person's given names, "Michael
    Jeffrey Andrews" + "Lauren Russell" is two people."""
    before, after = tokens[:k], tokens[k + n:]
    if len(before) == 1 or len(after) == 1:
        return False
    if not after:
        return sum(1 for t in before if len(t) > 1) >= 2
    return True


def fused_remainder(byline: list, idx: int, owners: list[dict]) -> tuple[str, str] | None:
    """The one other person in a fused byline name: "Fabio Trojani C. Ortelli"
    next to Fabio Trojani -> ("C.", "Ortelli"). None unless what is left after
    removing another author's (or the owner's) full name is exactly two words
    naming nobody else on the byline ("Corinne Low Low Corinne" is one person
    twice)."""
    first, last = byline[idx][0], byline[idx][1]
    words = f"{first} {last}".split()
    norm = [_norm_text(w) for w in words]
    others = [f"{b[0]} {b[1]}" for j, b in enumerate(byline) if j != idx and b and b[0] and b[1]]
    others += [f"{o.get('first_name') or ''} {o.get('last_name') or ''}" for o in owners]
    for other in others:
        target = [_norm_text(w) for w in other.split()]
        n = len(target)
        if n < 2:
            continue
        for k in range(len(norm) - n + 1):
            if norm[k:k + n] == target and _split_leaves_people(norm, k, n):
                rest = words[:k] + words[k + n:]
                if len(rest) != 2 or not all(_norm_text(w) for w in rest):
                    return None
                rest_key = sorted(_norm_text(w) for w in rest)
                if any(sorted(_norm_text(w) for w in o.split()) == rest_key for o in others):
                    return None
                return rest[0], rest[1]
    return None


def _stands_on_page(name: str, page: _PageText) -> bool:
    """The words of name stand on the page side by side, nothing between them."""
    return re.search(rf'(?<!\w){re.escape(" ".join(name.split()).casefold())}(?!\w)', page.raw) is not None


_NAME_PARTICLES = frozenset("van von der den de del della di da dos das du la le el al bin ibn ben ter ten zu zur af av".split())


def _full_personal_name(given: str, last: str, known: bool = False) -> bool:
    """A given name written out and a surname: not "L. van", "S. S." or "der
    Werf". Initials ("N. Woessmann") only for a known author of the paper."""
    first, surname = _norm_text(given).split(), _norm_text(last).split()
    return (bool(first) and bool(surname) and (known or len(first[0]) >= 3) and len(surname[-1]) >= 3
            and first[0] not in _NAME_PARTICLES and surname[-1] not in _NAME_PARTICLES)


_HYPHENS = re.compile("[-\u2010\u2011]")


def _whole_name_on_page(words: list[str], page: _PageText) -> bool:
    """The page gives these words as one name: side by side, surname first
    ("Perez Garcia, Juan Carlos", "Perez Garcia J. C."), or with the given
    names as initials ("J. C. Perez Garcia"). A hyphen counts as a space
    ("P. Garcia-Lopez Ruiz")."""
    raw = _HYPHENS.sub(' ', page.raw)
    words = _HYPHENS.sub(' ', ' '.join(words)).split()
    if re.search(rf"(?<!\w){re.escape(' '.join(words).casefold())}(?!\w)", raw):
        return True
    for k in range(1, len(words)):
        given, last = words[:k], re.escape(' '.join(words[k:]).casefold())
        full = re.escape(' '.join(given).casefold())
        initials = r'[\s.-]*'.join(re.escape(w[0].casefold()) for w in given)
        if (re.search(rf'(?<!\w){last},?\s+(?:{full}|{initials})(?!\w)', raw)
                or re.search(rf'(?<!\w){initials}\.?\s*{last}(?!\w)', raw)):
            return True
    return False


def split_run_together(byline: list, owners: list[dict], page: _PageText, others: list | None = None) -> list:
    """byline with several people read as one name taken apart.

    ["Vasiliki Fouka Elias Dinas", "Alain Schlaepfer"] from "(with Elias Dinas
    and Alain Schlaepfer)" on Vicky Fouka's page is three people. A name of
    four or more words is split only when the page nowhere shows it as one
    name and every word belongs to a shorter name the page does show, or to
    the owner's ("Vasiliki Fouka": any given name before the owner's surname,
    as the page itself does not name the owner in a "with ..." byline).

    Two surnames look just the same ("Perez Garcia, Juan Carlos" shows "Juan
    Carlos" and "Perez Garcia" apart), so a split never adds an unknown
    person on the page's word alone: one part is the page owner, or every
    part is already an author of the paper by itself (the rest of the byline,
    or others: (given, surname) pairs). A page that gives the whole name in
    another form ("Perez Garcia, J. C.", "J. C. Perez Garcia") keeps it whole.
    """
    known = {(_norm_text(b[0]), _norm_text(b[1])) for b in [*byline, *(others or [])] if b}
    out = []
    for b in byline:
        words = f"{b[0]} {b[1]}".split() if b else []
        if len(words) < 4 or not page.judged or _whole_name_on_page(words, page):
            out.append(b)
            continue
        people, at, has_owner = [], 0, False
        while at < len(words):
            owner = next((o for o in owners if at + 1 < len(words) and o.get('last_name')
                          and _norm_text(words[at + 1]) == _norm_text(o['last_name'])
                          # "Maria Garcia" on the page of Juan Garcia is someone else
                          and (same_person(words[at], words[at + 1], o['first_name'], o['last_name'])
                               or not _stands_on_page(' '.join(words[at:at + 2]), page))), None)
            if owner:
                people.append((owner['first_name'], owner['last_name'], False))
                has_owner = True
                at += 2
                continue
            end = next((e for e in range(len(words), at + 1, -1) if _stands_on_page(' '.join(words[at:e]), page)), None)
            if end is None:
                break
            people.append((' '.join(words[at:end - 1]), words[end - 1], False))
            at = end
        keys = [(_norm_text(p[0]), _norm_text(p[1])) for p in people]
        if (at < len(words) or len(set(keys)) < 2 or not (has_owner or all(k in known for k in keys))
                or not all(_full_personal_name(p[0], p[1], k in known) for p, k in zip(people, keys))):
            out.append(b)
            continue
        logging.info("Split byline %r into %s", b[:2], [f"{p[0]} {p[1]}" for p in people])
        out.extend(people)
    if len(out) == len(byline):
        return byline
    seen, unique = set(), []
    for b in out:
        key = (_norm_text(b[0]), _norm_text(b[1])) if b else None
        if key is None or key not in seen:
            unique.append(b)
        seen.add(key)
    return unique


_MIN_REVERSED = 3


def unreverse_byline(byline: list, existing: list[dict], page: _PageText) -> list:
    """byline with names read surname first put in order.

    A page that writes "Aczel, Balazs and Szaszi, Barnabas" came back as
    ["Aczel", "Balazs"], ["Szaszi", "Barnabas"]: 326 records were added to
    paper 53042 next to the same people. Names are turned when the page shows
    them as "first, last" with a comma, or when the paper already has them the
    other way round, and at least three names of the byline, more than speak
    against it, say so: one name alone may be a real "Wei Wang".
    """
    names = [(i, b) for i, b in enumerate(byline) if b and not b[2] and len(_letters(b[0])) > 1 and len(_letters(b[1])) > 1]
    if len(names) < _MIN_REVERSED:
        return byline
    stored = {(_norm_text(e['first_name']), _norm_text(e['last_name'])) for e in existing}
    turned, straight = set(), 0
    for i, (first, last, _) in names:
        key = (_norm_text(first), _norm_text(last))
        listed, listed_reversed = key in stored, key[::-1] in stored
        if listed_reversed and not listed:
            turned.add(i)
        elif listed and not listed_reversed:
            straight += 1
        else:
            comma, comma_reversed = (f"{a}, {b}".casefold() in page.raw for a, b in ((first, last), (last, first)))
            if comma and not comma_reversed:
                turned.add(i)
            elif comma_reversed or _stands_on_page(f"{first} {last}", page):
                straight += 1
    if len(turned) < _MIN_REVERSED or len(turned) <= straight:
        return byline
    logging.info("Turned %d names read surname first", len(turned))
    return [(b[1], b[0], b[2]) if i in turned else b for i, b in enumerate(byline)]


def _displaced_namesakes(cursor, paper_id: int, url: str, byline: list, existing: list[dict],
                         linked: set[int], page: _PageText) -> list[dict]:
    """Authors an earlier save matched to an initial that the page now spells out.

    "H. Sawada" was matched to a stored Hiroto Sawada; the page now says
    "Hiroaki Sawada". Hiroto goes when he tracks no page, shares surname and
    initial with exactly one full byline name, stands nowhere on the page, and
    no other page lists the paper.
    """
    out = []
    for e in existing:
        given, surname = _norm_text(e['first_name']).split(), _norm_text(e['last_name'])
        if e['tracked'] or e['id'] in linked or not given or len(given[0]) < 3 or not surname:
            continue
        rivals = [b for b in byline if b and _norm_text(b[1]) == surname
                  and len((_norm_text(b[0]).split() or [''])[0]) >= 3 and _norm_text(b[0])[0] == given[0][0]]
        if len(rivals) != 1 or same_paper_author(rivals[0][0], rivals[0][1], e['first_name'], e['last_name']):
            continue
        if not page.judged or _on_page(given[0], page.text):
            continue
        cursor.execute("SELECT COUNT(*) FROM paper_urls WHERE paper_id = %s AND url <> %s", (paper_id, url))
        if (cursor.fetchone() or [1])[0] == 0:
            out.append(e)
    return out


class PaperSaver:
    # apply_title_rename outcomes
    RENAMED = 'renamed'
    MERGED = 'merged'      # the new title belonged to the same work: rows merged
    SKIPPED = 'skipped'    # the new title belongs to a different work: both kept

    @staticmethod
    def save_publications(
        url: str,
        publications: list[dict],
        is_seed: bool = False,
    ) -> list[SaveResult]:
        """Save extracted publications. Returns SaveResult per successfully saved paper.

        Authors that need an LLM disambiguation are asked about first, outside
        the save transaction, so the model call holds no row locks.
        """
        with disambiguation_prefetch():
            for pub in publications:
                for name in _pub_byline(pub.get('authors')):
                    if not name or name[2]:  # Vancouver initials never ask the model
                        continue
                    first_name, last_name = name[:2]
                    if (first_name, last_name, False) in _author_id_cache:
                        continue
                    try:
                        prefetch_disambiguation(first_name, last_name)
                    except Exception as e:  # the in-transaction path still works
                        logging.warning("Disambiguation prefetch failed for %s %s: %s",
                                        first_name, last_name, e)
            results: list[SaveResult] = []
            start = 0
            for _ in range(_MAX_DISAMBIGUATION_ROUNDS):
                try:
                    results += PaperSaver._save_publications(url, publications[start:], is_seed)
                    break
                except _SaveInterrupted as stop:
                    # The transaction is rolled back and the connection is
                    # back in the pool: ask now, then save from that paper on.
                    results += stop.results
                    start += stop.index
                    answer_disambiguation(stop.need)
            else:
                logging.warning("Too many disambiguation rounds for %s; saving the rest without asking", url)
                results += PaperSaver._save_publications(url, publications[start:], is_seed,
                                                         ask_in_transaction=True)
        PaperSaver._refresh_has_top5(url, results)
        return results

    @staticmethod
    def _save_publications(
        url: str,
        publications: list[dict],
        is_seed: bool = False,
        ask_in_transaction: bool = False,
    ) -> list[SaveResult]:
        """Save papers, one transaction each.

        Raises _SaveInterrupted when a paper needs a disambiguation answer that
        was not prefetched (unless ask_in_transaction, the last resort).
        """
        results = []
        interrupted: _SaveInterrupted | None = None
        with get_connection() as conn:
            lookup = conn.cursor(buffered=True)
            try:
                owners, ownership_problem = _page_owners(lookup, url)
            finally:
                lookup.close()
            if ownership_problem:
                logging.info("Not crediting page owner(s) %s with papers from %s: %s",
                             [o['id'] for o in owners], url, ownership_problem)
            page = _PageText(conn, url)
            for index, pub in enumerate(publications):
                cursor = None
                cached_here: list[tuple[str, str]] = []
                try:
                    read_title = (pub['title'] or '').strip()
                    noted_title = clean_title(read_title)
                    title = strip_coauthor_note(noted_title, pub.get('authors'))
                    pub = guard_text_fields(
                        dict(pub, title=title),
                        ["title", "abstract", "venue"],
                        context=f"papers (url={url})",
                    )
                    title = pub['title']
                    title_hash = compute_title_hash(title)
                    status = pub.get('status')
                    pub['year'] = plausible_year(pub.get('year'))

                    cursor = conn.cursor(buffered=True)

                    # Stored before a note ("(joint with ...)", "(Job Marker
                    # Paper)") was dropped or a split word rejoined: that row
                    # takes the clean title instead of a twin row.
                    former = {compute_title_hash(t) for t in (read_title, noted_title, *pub.get('_stored_titles', ()))
                              if has_title_identity(t)} - {title_hash}
                    if former:
                        cursor.execute("SELECT id FROM papers WHERE title_hash = %s", (title_hash,))
                        if not cursor.fetchall():
                            for old_hash in sorted(former):
                                cursor.execute("UPDATE papers SET title = %s, title_hash = %s WHERE title_hash = %s",
                                               (title, title_hash, old_hash))
                                if cursor.rowcount == 1:
                                    break

                    if not title.isascii():
                        hashes = title_hash_candidates(title)
                        cursor.execute(
                            f"SELECT id, title, title_hash FROM papers WHERE title_hash IN ({','.join(['%s'] * len(hashes))}) FOR UPDATE",
                            tuple(hashes),
                        )
                        matches = [row for row in cursor.fetchall()
                                   if normalize_title(row[1]) == normalize_title(title)]
                        if len(matches) > 1:
                            raise ValueError('Ambiguous legacy title identity; repair duplicates first')
                        if matches and matches[0][2] != title_hash:
                            cursor.execute('UPDATE papers SET title_hash = %s WHERE id = %s',
                                           (title_hash, matches[0][0]))

                    cursor.execute(
                        """INSERT IGNORE INTO papers
                           (source_url, title, title_hash, year, venue, abstract,
                            discovered_at, status, draft_url, is_seed)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                        (url, title, title_hash, pub.get('year'), pub.get('venue'),
                         pub.get('abstract'), datetime.now(timezone.utc), status,
                         pub.get('draft_url'), is_seed),
                    )

                    if cursor.lastrowid:
                        publication_id = cursor.lastrowid
                        cursor.execute(
                            "INSERT IGNORE INTO paper_urls (paper_id, url, discovered_at) VALUES (%s, %s, %s)",
                            (publication_id, url, datetime.now(timezone.utc)),
                        )
                        is_new = True
                        new_to_this_url = True
                    else:
                        cursor.execute("SELECT id, title FROM papers WHERE title_hash = %s", (title_hash,))
                        row = cursor.fetchone()
                        if not row:
                            logging.error(f"Could not find publication after INSERT IGNORE: {pub['title']}")
                            continue
                        publication_id = row[0]
                        if normalize_title(row[1]) != normalize_title(title):
                            raise ValueError('Title hash belongs to a different legacy title; repair identity first')
                        # A title stored with the page's quotes or citation
                        # comma ('"Title",') takes its clean form.
                        healed = clean_title(row[1])
                        if healed != row[1] and healed and normalize_title(healed) == normalize_title(row[1]):
                            cursor.execute("UPDATE papers SET title = %s WHERE id = %s", (healed, publication_id))

                        cursor.execute("SELECT abstract, year, venue, status FROM papers WHERE id = %s FOR UPDATE", (publication_id,))
                        existing = cursor.fetchone()
                        if existing:
                            existing_abstract, existing_year, existing_venue, existing_status = existing
                            new_abstract = pub.get('abstract')
                            new_year = pub.get('year')
                            new_venue = pub.get('venue')
                            if (_STATUS_RANK.get(status, -1) < _STATUS_RANK.get(existing_status, -1)
                                    or (_STATUS_RANK.get(existing_status, -1) > _STATUS_RANK['working_paper']
                                        and is_working_paper_series(new_venue))):
                                new_venue = None
                                if existing_status in JOURNAL_STATUSES:
                                    new_year = None  # the working paper's, not the journal's
                            needs_backfill = (
                                (not existing_abstract and new_abstract)
                                or (not existing_year and new_year)
                                or (not existing_venue and new_venue)
                            )
                            if needs_backfill:
                                cursor.execute(
                                    """UPDATE papers SET
                                        abstract = COALESCE(abstract, %s),
                                        year = COALESCE(year, %s),
                                        venue = COALESCE(venue, %s)
                                    WHERE id = %s""",
                                    (new_abstract, new_year, new_venue, publication_id),
                                )
                                logging.info(f"Backfilled metadata for duplicate: {pub['title']}")

                        cursor.execute(
                            "INSERT IGNORE INTO paper_urls (paper_id, url, discovered_at) VALUES (%s, %s, %s)",
                            (publication_id, url, datetime.now(timezone.utc)),
                        )
                        is_new = False
                        new_to_this_url = cursor.rowcount > 0
                        logging.info(f"Duplicate publication (title_hash match), added source URL: {pub['title']}")

                    # Authors — track resolved (last_name -> (researcher_id, first_name))
                    # for within-paper dedup of name variants
                    resolved_by_last: dict[str, list[tuple[int, str]]] = {}

                    # Authors the paper already has, from this page or others:
                    # "C. Gibbs" here is the "Chris Gibbs" another page listed.
                    existing = [] if is_new else _paper_authors(cursor, publication_id)
                    byline = split_run_together(_pub_byline(pub['authors']), owners, page,
                                                [(e['first_name'], e['last_name']) for e in existing])
                    byline = unreverse_byline(byline, existing, page)
                    byline = [b and (page_spelling(b[0], page), page_spelling(b[1], page), b[2]) for b in byline]
                    for idx, why in phantom_byline_positions(byline, owners, url).items():
                        rest = fused_remainder(byline, idx, owners) if why == 'fused' else None
                        logging.info("Skipped byline %r on %r from %s: %s%s", byline[idx][:2], title, url,
                                     "owner's name or URL handle" if why == 'handle' else 'several people in one name',
                                     f"; kept {rest[0]} {rest[1]}" if rest else "")
                        byline[idx] = (rest[0], rest[1], byline[idx][2]) if rest else None
                    for idx, owner in invented_owner_positions(byline, owners, url, page).items():
                        logging.info("Read byline %r on %r from %s as the page owner %s %s: the page has no such name",
                                     byline[idx][:2], title, url, owner['first_name'], owner['last_name'])
                        byline[idx] = (owner['first_name'], owner['last_name'], False)
                    # A byline name that is the page owner's resolves to the
                    # owner, never to a same-name stub record.
                    owner_at = _owner_byline_index(
                        owners, [b[:2] if b else ("", "") for b in byline]) if ownership_problem != SHARED_PAGE else {}
                    linked: set[int] = set()

                    for author_order, name in enumerate(byline, start=1):
                        if not name:
                            continue
                        first_name, last_name, initials_only = name

                        # Page owner named in the byline
                        last_key = last_name.lower().strip()
                        if (author_order - 1) in owner_at:
                            author_id = _current_id(owner_at[author_order - 1])
                            resolved_by_last.setdefault(last_key, []).append((author_id, first_name))
                            linked.add(author_id)
                            cursor.execute(
                                "INSERT IGNORE INTO authorship (researcher_id, publication_id, author_order) VALUES (%s, %s, %s)",
                                (author_id, publication_id, author_order),
                            )
                            continue

                        # Layer 1: check if a compatible-name author is already
                        # resolved for this paper (same last name, compatible first)
                        author_id = None
                        if first_name and last_key in resolved_by_last:
                            for rid, resolved_first in resolved_by_last[last_key]:
                                if is_compatible_name(first_name, resolved_first):
                                    author_id = rid
                                    break

                        # Layer 0: the same person already on this paper.
                        # Vancouver initials ("Acemoglu D") only reuse a tracked
                        # researcher: an untracked full name there may be a wrong
                        # match an earlier save made (Michael Wiebe for "Wiebe M").
                        stub = None
                        pool = [e for e in existing if e['tracked']] if initials_only else existing
                        if author_id is None and pool:
                            author_id = _existing_author_for(first_name, last_name, pool, linked)
                            hit = next((e for e in existing if e['id'] == author_id), None)
                            if (hit and not hit['tracked'] and is_initials_only(hit['first_name'])
                                    and not is_initials_only(first_name)):
                                # "C." Gibbs from another page, "Chris Gibbs" here:
                                # resolve the full name and let it replace the stub.
                                stub, author_id = hit, None

                        if author_id is None:
                            cache_key = (first_name, last_name, initials_only)
                            if cache_key in _author_id_cache:
                                author_id = _author_id_cache[cache_key]
                            else:
                                extra = {'initials_only': True} if initials_only else {}
                                if ask_in_transaction:
                                    with allow_disambiguation_in_transaction():
                                        author_id = get_researcher_id(first_name, last_name, conn=conn, **extra)
                                else:
                                    author_id = get_researcher_id(first_name, last_name, conn=conn, **extra)
                                _author_id_cache[cache_key] = author_id
                                cached_here.append(cache_key)

                        if stub is not None and author_id is not None and author_id != stub['id']:
                            cursor.execute("DELETE FROM authorship WHERE researcher_id = %s AND publication_id = %s",
                                           (stub['id'], publication_id))
                            linked.add(stub['id'])
                            logging.info("Replaced %s %s (id=%s) by %s %s (id=%s) on paper %s",
                                         stub['first_name'], stub['last_name'], stub['id'],
                                         first_name, last_name, author_id, publication_id)
                        if author_id is not None:
                            resolved_by_last.setdefault(last_key, []).append((author_id, first_name))
                            linked.add(author_id)
                            cursor.execute(
                                "INSERT IGNORE INTO authorship (researcher_id, publication_id, author_order) VALUES (%s, %s, %s)",
                                (author_id, publication_id, author_order),
                            )

                    # Page owner not in the byline: attach at position 0 when the
                    # extractor could not see the full author list. Never on a
                    # page that does not name its owner or that several
                    # unrelated researchers track (department/news pages).
                    credited = {_current_id(o['id']): o for o in owners if o['id'] in set(owner_at.values())}
                    if owners and not ownership_problem:
                        named = set(owner_at.values())
                        for owner in owners:
                            if owner['id'] in named:
                                continue
                            owner_last_key = owner['last_name'].lower().strip()
                            if any(is_compatible_name(owner['first_name'], resolved_first)
                                   for _, resolved_first in resolved_by_last.get(owner_last_key, [])
                                   if owner['first_name']):
                                continue
                            if not pub.get('_authors_complete'):
                                cursor.execute(
                                    "INSERT IGNORE INTO authorship (researcher_id, publication_id, author_order) VALUES (%s, %s, %s)",
                                    (_current_id(owner['id']), publication_id, 0),
                                )
                            else:
                                logging.info("Did not attach page owner %s to explicit byline for %s",
                                             owner['id'], title)

                    # The owner's own page is the evidence: when this byline
                    # names the owner, an untracked record with the owner's name
                    # (a co-author page's "C. Williamson" for Claudia Williamson
                    # Kramer) that the byline did not name is the owner listed
                    # twice. Not for an owner attached at position 0: a partial
                    # byline may have left out a same-initial co-author.
                    for owner_id, owner in credited.items():
                        for e in existing:
                            if (e['id'] == owner_id or e['id'] in linked or e['tracked']
                                    or not _is_owner_name(owner, e['first_name'], e['last_name'])):
                                continue
                            cursor.execute("DELETE FROM authorship WHERE researcher_id = %s AND publication_id = %s",
                                           (e['id'], publication_id))
                            logging.info("Replaced %s %s (id=%s) by page owner %s on paper %s",
                                         e['first_name'], e['last_name'], e['id'], owner_id, publication_id)

                    for e in _displaced_namesakes(cursor, publication_id, url, byline, existing, linked, page):
                        cursor.execute("DELETE FROM authorship WHERE researcher_id = %s AND publication_id = %s",
                                       (e['id'], publication_id))
                        logging.info("Removed %s %s (id=%s) from paper %s: its only page names another author",
                                     e['first_name'], e['last_name'], e['id'], publication_id)

                    conn.commit()

                    try:
                        _merge_compatible_authors(publication_id)
                    except Exception:
                        logging.exception("Layer 2 author merge failed for paper %d", publication_id)

                    results.append(SaveResult(
                        paper_id=publication_id,
                        title=title,
                        is_new=is_new,
                        new_to_this_url=new_to_this_url,
                        status=status,
                    ))
                    logging.info(f"Publication saved successfully: {pub['title']}")

                except DisambiguationNeeded as need:
                    conn.rollback()
                    _forget_cached(cached_here)
                    interrupted = _SaveInterrupted(results, index, need)
                    break
                except Exception as e:
                    logging.error(
                        "Error saving publication '%s': %s: %s",
                        pub.get('title', '<unknown>'), type(e).__name__, e,
                    )
                    conn.rollback()
                    # Researchers this transaction created are gone again.
                    _forget_cached(cached_here)
                finally:
                    if cursor:
                        cursor.close()

        if interrupted is not None:
            raise interrupted
        logging.info(f"{len(publications)} publications processed for {url}")
        return results

    @staticmethod
    def _refresh_has_top5(url: str, results: list[SaveResult]) -> None:
        if results:
            try:
                owner_rows = fetch_all(
                    "SELECT r.id FROM researchers r "
                    "JOIN researcher_urls ru ON ru.researcher_id = r.id "
                    "WHERE ru.url = %s", (url,),
                )
                paper_ids = sorted({r.paper_id for r in results})
                author_rows = fetch_all(
                    "SELECT DISTINCT researcher_id AS id FROM authorship "
                    f"WHERE publication_id IN ({', '.join(['%s'] * len(paper_ids))})",
                    tuple(paper_ids),
                )
                refresh_has_top5_for(row['id'] for row in [*owner_rows, *author_rows])
            except Exception as e:
                logging.warning("Failed to refresh has_top5_pub for %s: %s", url, e)

    @staticmethod
    def apply_title_rename(paper_id: int, old_title: str, new_title: str,
                           metadata: dict, source_url: str, *, allow_merge: bool = False) -> str:
        """Apply a known title rename. Returns RENAMED, MERGED or SKIPPED.

        A paper may already carry the new title (often from another
        researcher's page). That is not an error: see _resolve_rename_collision.
        allow_merge: the page text shows the old title replaced by the new one
        (extraction._rename_has_page_evidence); without it a collision is skipped.
        Only RENAMED changes this paper's title and warrants a title_change event.

        metadata should contain status, venue, abstract, draft_url, year.
        """
        new_hash = compute_title_hash(new_title)
        collision_id = None

        with get_connection() as conn:
            cursor = conn.cursor(buffered=True)
            try:
                # A paper with the target title may already exist (typically
                # saved from a coauthor's page). Never overwrite or delete it
                # here: _resolve_rename_collision decides after this
                # connection is back in the pool.
                hashes = title_hash_candidates(new_title)
                cursor.execute(
                    f"SELECT id FROM papers WHERE title_hash IN ({','.join(['%s'] * len(hashes))}) AND id != %s FOR UPDATE",
                    (*hashes, paper_id),
                )
                dup = cursor.fetchone()
                if dup:
                    collision_id = dup[0]
                    conn.rollback()
                else:
                    cursor.execute(
                        "UPDATE papers SET title = %s, title_hash = %s WHERE id = %s",
                        (new_title, new_hash, paper_id),
                    )
                    append_paper_snapshot(
                        paper_id=paper_id, status=metadata.get('status'),
                        venue=metadata.get('venue'), abstract=metadata.get('abstract'),
                        draft_url=metadata.get('draft_url'), year=metadata.get('year'),
                        source_url=source_url, title=old_title, conn=conn,
                    )
                    conn.commit()
            except Exception as e:
                conn.rollback()
                logging.error("Error applying title rename %s → %s: %s",
                              old_title[:50], new_title[:50], e)
                raise
            finally:
                cursor.close()

        if collision_id is not None:
            return PaperSaver._resolve_rename_collision(
                paper_id, collision_id, old_title, new_title, source_url, allow_merge,
            )
        return PaperSaver.RENAMED

    @staticmethod
    def _resolve_rename_collision(paper_id: int, other_id: int, old_title: str,
                                  new_title: str, source_url: str, allow_merge: bool) -> str:
        """The new title already belongs to another paper: merge or keep both.

        The page replacing this paper's title with the other paper's title
        (allow_merge) is the title evidence; merge_paper_group(as_title=...)
        still requires the same authors (or a shared identifier) before
        treating them as one work, and creates no feed events. Anything else
        keeps both papers unchanged. Never raises, so the page's other results
        are still saved.
        """
        merged = False
        if allow_merge:
            from backend.enrichment.paper_merge import merge_paper_group
            try:
                merged = merge_paper_group([paper_id, other_id], as_title=new_title)
            except Exception:
                logging.exception("Title rename merge of papers %d and %d failed", paper_id, other_id)
        if merged:
            logging.info(
                "Title rename '%s' → '%s' on %s matched paper %d; merged with paper %d",
                old_title[:50], new_title[:50], source_url, other_id, paper_id,
            )
            return PaperSaver.MERGED
        logging.warning(
            "Skipped title rename of paper %d to the title of paper %d (not verified as "
            "the same work) on %s: '%s' → '%s'",
            paper_id, other_id, source_url, old_title[:80], new_title[:80],
        )
        return PaperSaver.SKIPPED

    @staticmethod
    def reconcile_title_renames(source_url: str, extracted_pubs: list[dict]) -> list[TitleRename]:
        """Detect and apply title renames. Returns list of TitleRename for event emission.

        Handles: title update, duplicate cleanup, snapshot recording.
        Does NOT create feed events — caller emits via FeedEventEmitter.
        """
        existing = fetch_all(
            "SELECT id, title, title_hash FROM papers WHERE source_url = %s",
            (source_url,),
        )
        if not existing:
            return []

        existing_normalized = {normalize_title(p['title']): p for p in existing}
        extracted_normalized = {
            normalize_title(pub['title']): pub for pub in extracted_pubs if pub.get('title')
        }

        disappeared = set(existing_normalized.keys()) - set(extracted_normalized.keys())
        appeared = set(extracted_normalized.keys()) - set(existing_normalized.keys())

        if not disappeared or not appeared:
            return []

        matched_disappeared = set()
        renames_to_apply = []

        for app_norm in appeared:
            best_sim = 0.0
            best_dis = None
            for dis_norm in disappeared:
                if dis_norm in matched_disappeared:
                    continue
                sim = _title_similarity(
                    existing_normalized[dis_norm]['title'],
                    extracted_normalized[app_norm]['title'],
                )
                if sim > best_sim:
                    best_sim = sim
                    best_dis = dis_norm

            if best_dis is not None and best_sim >= _SIMILARITY_THRESHOLD:
                old_t = existing_normalized[best_dis]['title']
                new_t = extracted_normalized[app_norm]['title']
                if not validate_title_change(old_t, new_t):
                    logging.info(
                        "Suppressed spurious title rename (sim=%.2f): '%s' → '%s'",
                        best_sim, old_t[:50], new_t[:50],
                    )
                    continue
                matched_disappeared.add(best_dis)
                renames_to_apply.append((
                    existing_normalized[best_dis],
                    extracted_normalized[app_norm],
                    best_sim,
                ))

        if not renames_to_apply:
            return []

        renames = []
        for old_paper, new_pub, sim in renames_to_apply:
            old_id = old_paper['id']
            old_title = old_paper['title']
            new_title = new_pub['title'].strip()

            try:
                outcome = PaperSaver.apply_title_rename(
                    old_id, old_title, new_title, new_pub, source_url,
                )
            except Exception:
                continue
            if outcome != PaperSaver.RENAMED:
                continue

            renames.append(TitleRename(
                paper_id=old_id,
                old_title=old_title,
                new_title=new_title,
                similarity=sim,
            ))
            logging.info(
                "Title rename detected (sim=%.2f): '%s' → '%s' (paper_id=%d)",
                sim, old_title[:50], new_title[:50], old_id,
            )

        return renames
