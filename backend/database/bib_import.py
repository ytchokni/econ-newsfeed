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

The file itself is never stored: only matched paper ids leave this module.
"""
from __future__ import annotations

import unicodedata

from backend.bibtex import BibEntry
from backend.database.connection import fetch_all
from backend.database.papers import find_papers_by_titles, has_title_identity

# How close a FULLTEXT candidate's title must be, with a shared author.
SIMILAR_TITLE_MIN = 0.9
# ... or this close when every author of the entry (at least two) is on the paper.
SAME_AUTHORS_TITLE_MIN = 0.8
# FULLTEXT lookups per file (one per entry not matched by DOI or title).
MAX_SIMILAR_LOOKUPS = 500
_CANDIDATES_PER_ENTRY = 5


def _fold(name: str) -> str:
    text = unicodedata.normalize("NFKD", name or "")
    return "".join(c for c in text if not unicodedata.combining(c)).casefold().strip()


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


def _author_surnames(paper_ids: list[int]) -> dict[int, set[str]]:
    if not paper_ids:
        return {}
    placeholders = ",".join(["%s"] * len(paper_ids))
    rows = fetch_all(
        f"""SELECT a.publication_id AS paper_id, r.last_name AS name
            FROM authorship a JOIN researchers r ON r.id = a.researcher_id
            WHERE a.publication_id IN ({placeholders})
            UNION ALL
            SELECT paper_id, display_name AS name FROM openalex_coauthors
            WHERE paper_id IN ({placeholders})""",
        tuple(paper_ids) * 2,
    )
    names: dict[int, set[str]] = {}
    for row in rows:
        words = _fold(row["name"] or "").replace("-", " ").split()
        names.setdefault(int(row["paper_id"]), set()).update(words)
    return names


def _match_similar(entries: list[BibEntry], todo: list[int]) -> dict[int, int]:
    from backend.enrichment.paper_merge import _title_similarity, same_paper_title

    candidates: dict[int, list[dict]] = {}
    for i in todo[:MAX_SIMILAR_LOOKUPS]:
        candidates[i] = fetch_all(
            """SELECT id, title FROM papers
               WHERE MATCH(title, abstract) AGAINST (%s IN NATURAL LANGUAGE MODE)
               LIMIT %s""",
            (entries[i].title, _CANDIDATES_PER_ENTRY),
        )
    surnames = _author_surnames(sorted({c["id"] for rows in candidates.values() for c in rows}))
    found: dict[int, int] = {}
    for i, rows in candidates.items():
        entry = entries[i]
        bib_words = [set(_fold(name).replace("-", " ").split()) for name in entry.authors]
        for row in rows:
            if same_paper_title(row["title"], entry.title):
                found[i] = row["id"]
                break
            names = surnames.get(row["id"], set())
            shared = [words for words in bib_words if words & names]
            if not shared:
                continue
            similarity = _title_similarity(row["title"], entry.title)
            all_authors = len(bib_words) >= 2 and len(shared) == len(bib_words)
            if similarity >= SIMILAR_TITLE_MIN or (all_authors and similarity >= SAME_AUTHORS_TITLE_MIN):
                found[i] = row["id"]
                break
    return found


def match_bib_entries(entries: list[BibEntry]) -> list[tuple[int | None, str | None]]:
    """For each entry, ``(paper_id, how)`` with how in doi/title/similar_title,
    or ``(None, None)`` when the site does not have the paper."""
    result: list[tuple[int | None, str | None]] = [(None, None)] * len(entries)
    for i, paper_id in _match_dois(entries).items():
        result[i] = (paper_id, "doi")

    todo = [i for i, (pid, _) in enumerate(result) if pid is None and has_title_identity(entries[i].title)]
    by_title = find_papers_by_titles([entries[i].title for i in todo])
    for i in todo:
        row = by_title.get(entries[i].title)
        if row:
            result[i] = (int(row["id"]), "title")

    todo = [i for i in todo if result[i][0] is None]
    for i, paper_id in _match_similar(entries, todo).items():
        result[i] = (int(paper_id), "similar_title")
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
