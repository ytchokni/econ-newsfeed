"""Find the papers of a BibTeX file on the site, for "Track papers from a .bib file".

Each entry is matched in three steps, stopping at the first that finds one:

1. DOI: a paper with the entry's DOI.
2. Title: a paper whose normalized title equals the entry's
   (``find_papers_by_titles``: case, accents and punctuation ignored).
3. Similar title: FULLTEXT candidates for the title whose title names the
   same paper (``same_paper_title``: spelling variants, a revised sample
   period), or comes close and shares authors with the entry:
   ``_title_similarity`` >= SIMILAR_TITLE_MIN with one shared surname, or
   >= SAME_AUTHORS_TITLE_MIN when every author of the entry (two or more) is
   an author of the paper (a working paper retitled for the journal: "Asylum
   Judges" -> "Asylum Courts"). An entry without authors needs
   ``same_paper_title``: "Revisiting the impact of X" is not "The impact of X".

Title matches (steps 2 and 3) of an entry with authors also need a shared
surname: "Introduction" or "Essays in Macroeconomics" are the titles of many
papers. Without authors there is nothing to check, so a short or generic
title is matched but flagged ``review`` (the page does not tick it).

Surnames compare as folded words without particles (van, de, von, ...);
OpenAlex co-authors count only with their last name word, so first names
such as "James" never make two author lists overlap.

Step 3 runs at most MAX_SIMILAR_LOOKUPS FULLTEXT queries and stops at the
caller's deadline; the entries it did not reach are reported ``not_checked``.

The file itself is never stored: only matched paper ids leave this module.
"""
from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass

from backend.bibtex import BibEntry
from backend.database.connection import fetch_all
from backend.database.papers import find_papers_by_titles, has_title_identity

# How close a FULLTEXT candidate's title must be, with a shared author.
SIMILAR_TITLE_MIN = 0.9
# ... or this close when every author of the entry (at least two) is on the paper.
SAME_AUTHORS_TITLE_MIN = 0.8
# FULLTEXT lookups per file (one per entry not matched by DOI or title).
MAX_SIMILAR_LOOKUPS = 100
_CANDIDATES_PER_ENTRY = 5

_PARTICLES = frozenset({
    "van", "de", "der", "den", "von", "da", "di", "du", "le", "la", "del", "della",
    "des", "dos", "das", "ten", "ter", "zu", "af", "al", "el", "bin", "ibn", "st",
})
# Titles shared by many works: a match on these alone is only a guess.
_GENERIC_START = re.compile(
    r"^(essays?|introduction|chapter|preface|conclusions?|appendix|abstract|"
    r"foreword|editorial|comment|reply|discussion|book review|review of)\b",
    re.IGNORECASE,
)
_GENERIC_MAX_WORDS = 4


@dataclass(frozen=True)
class BibMatch:
    """How one entry was found: ``how`` is doi, title or similar_title with a
    ``paper_id``; not_checked (time or lookup limit) or None without one.
    ``review``: matched by a short or generic title alone, not preselected."""

    paper_id: int | None = None
    how: str | None = None
    review: bool = False


def _fold(name: str) -> str:
    text = unicodedata.normalize("NFKD", name or "")
    return "".join(c for c in text if not unicodedata.combining(c)).casefold().strip()


def surname_words(name: str) -> set[str]:
    """Comparable words of a surname: folded, hyphens split, no particles."""
    words = re.split(r"[\s,\-\u2010-\u2015'\u2019.]+", _fold(name))
    return {w for w in words if len(w) > 1 and w not in _PARTICLES}


def _display_name_surname(display_name: str) -> set[str]:
    """The last name word of an OpenAlex "First Middle Last" display name."""
    words = [w for w in re.split(r"[\s.]+", _fold(display_name)) if w]
    words = [w for w in words if w not in _PARTICLES and len(w) > 1]
    return surname_words(words[-1]) if words else set()


def is_generic_title(title: str) -> bool:
    words = re.findall(r"\w+", title or "")
    return len(words) <= _GENERIC_MAX_WORDS or bool(_GENERIC_START.match(title.strip()))


def _paper_surnames(paper_ids: list[int]) -> dict[int, set[str]]:
    if not paper_ids:
        return {}
    placeholders = ",".join(["%s"] * len(paper_ids))
    names: dict[int, set[str]] = {}
    for row in fetch_all(
        f"""SELECT a.publication_id AS paper_id, r.last_name AS name
            FROM authorship a JOIN researchers r ON r.id = a.researcher_id
            WHERE a.publication_id IN ({placeholders})""",
        tuple(paper_ids),
    ):
        names.setdefault(int(row["paper_id"]), set()).update(surname_words(row["name"] or ""))
    for row in fetch_all(
        f"""SELECT paper_id, display_name AS name FROM openalex_coauthors
            WHERE paper_id IN ({placeholders})""",
        tuple(paper_ids),
    ):
        names.setdefault(int(row["paper_id"]), set()).update(_display_name_surname(row["name"] or ""))
    return names


def _entry_surnames(entry: BibEntry) -> list[set[str]]:
    return [words for words in (surname_words(a) for a in entry.authors) if words]


def _shared_authors(bib_names: list[set[str]], paper_names: set[str]) -> int:
    return sum(1 for words in bib_names if words & paper_names)


def _match_dois(entries: list[BibEntry]) -> dict[int, int]:
    """Entry index -> paper id, by DOI (stored DOIs are lowercase)."""
    dois = sorted({e.doi for e in entries if e.doi})
    if not dois:
        return {}
    rows = fetch_all(
        f"SELECT id, title, doi FROM papers WHERE doi IN ({','.join(['%s'] * len(dois))}) ORDER BY id",
        tuple(dois),
    )
    by_doi: dict[str, list[dict]] = {}
    for row in rows:
        by_doi.setdefault(row["doi"], []).append(row)
    from backend.enrichment.paper_merge import same_paper_title

    found: dict[int, int] = {}
    for i, entry in enumerate(entries):
        papers = by_doi.get(entry.doi or "", [])
        if not papers:
            continue
        # Duplicate rows sharing a DOI: the one with the entry's title, else the oldest.
        titled = [p for p in papers if same_paper_title(p["title"], entry.title)]
        found[i] = (titled or papers)[0]["id"]
    return found


def _title_match(entry: BibEntry, paper_id: int, how: str, surnames: dict[int, set[str]]) -> BibMatch | None:
    """A title match, checked against the entry's authors when it has any."""
    bib_names = _entry_surnames(entry)
    if bib_names:
        if not _shared_authors(bib_names, surnames.get(paper_id, set())):
            return None
        return BibMatch(paper_id, how)
    return BibMatch(paper_id, how, review=is_generic_title(entry.title))


def _match_similar(entries: list[BibEntry], todo: list[int], deadline: float | None) -> dict[int, BibMatch]:
    from backend.enrichment.paper_merge import _title_similarity, same_paper_title

    candidates: dict[int, list[dict]] = {}
    found: dict[int, BibMatch] = {}
    for n, i in enumerate(todo):
        if n >= MAX_SIMILAR_LOOKUPS or (deadline is not None and time.monotonic() >= deadline):
            found[i] = BibMatch(how="not_checked")
            continue
        candidates[i] = fetch_all(
            """SELECT id, title FROM papers
               WHERE MATCH(title, abstract) AGAINST (%s IN NATURAL LANGUAGE MODE)
               LIMIT %s""",
            (entries[i].title, _CANDIDATES_PER_ENTRY),
        )
    surnames = _paper_surnames(sorted({c["id"] for rows in candidates.values() for c in rows}))
    for i, rows in candidates.items():
        entry = entries[i]
        bib_names = _entry_surnames(entry)
        for row in rows:
            paper_id = int(row["id"])
            if same_paper_title(row["title"], entry.title):
                match = _title_match(entry, paper_id, "similar_title", surnames)
                if match:
                    found[i] = match
                    break
                continue
            shared = _shared_authors(bib_names, surnames.get(paper_id, set()))
            if not shared:
                continue
            similarity = _title_similarity(row["title"], entry.title)
            all_authors = len(bib_names) >= 2 and shared == len(bib_names)
            if similarity >= SIMILAR_TITLE_MIN or (all_authors and similarity >= SAME_AUTHORS_TITLE_MIN):
                found[i] = BibMatch(paper_id, "similar_title")
                break
    return found


def match_bib_entries(entries: list[BibEntry], *, deadline: float | None = None) -> list[BibMatch]:
    """One BibMatch per entry. ``deadline`` (time.monotonic()) bounds step 3."""
    result = [BibMatch() for _ in entries]
    for i, paper_id in _match_dois(entries).items():
        result[i] = BibMatch(int(paper_id), "doi")

    todo = [i for i, m in enumerate(result) if m.paper_id is None and has_title_identity(entries[i].title)]
    by_title = find_papers_by_titles([entries[i].title for i in todo])
    title_ids = {i: int(by_title[entries[i].title]["id"]) for i in todo if by_title.get(entries[i].title)}
    surnames = _paper_surnames(sorted(set(title_ids.values())))
    for i, paper_id in title_ids.items():
        match = _title_match(entries[i], paper_id, "title", surnames)
        if match:
            result[i] = match

    todo = [i for i in todo if result[i].paper_id is None]
    for i, match in _match_similar(entries, todo, deadline).items():
        result[i] = match
    return result


def get_paper_summaries(paper_ids: list[int]) -> dict[int, dict]:
    """Current title, status, venue and year of the given papers."""
    if not paper_ids:
        return {}
    rows = fetch_all(
        f"""SELECT id, title, status, venue, year FROM papers
            WHERE id IN ({','.join(['%s'] * len(paper_ids))})""",
        tuple(paper_ids),
    )
    return {int(row["id"]): row for row in rows}
