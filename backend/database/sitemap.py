"""Queries behind the public XML sitemap (ids plus last-modified times).

Only pages worth indexing are listed:

* researchers we track (at least one row in ``researcher_urls``) who have at
  least one paper. Coauthor-only stubs and empty profiles are thin pages; the
  frontend marks them ``noindex`` with the same rule
  (``isIndexableResearcher`` in ``app/src/lib/seo.ts``).
* papers with at least one author.

Researchers' last-modified is when their bio was last refreshed; papers get
none. Paper dates (when a paper was found or changed status) are not published,
and a lastmod built from them would give them away.

Opted-out researchers: the opt-out flow deletes the researcher row (and papers
nobody else lists) and keeps only hashed tombstones, so they drop out of these
queries on their own. If opt-out ever switches to a soft flag instead of a
delete, add the filter to ``SITEMAP_RESEARCHER_EXCLUSION_SQL`` below; the
researcher detail endpoint must then 404 for the same rows.
"""
from __future__ import annotations

from backend.database.connection import fetch_all, fetch_one

# Hook for researchers that must never be listed (see module docstring).
# Appended to the WHERE clause of the researcher queries; ``r`` is the
# researchers alias.
SITEMAP_RESEARCHER_EXCLUSION_SQL = "TRUE"


_RESEARCHER_WHERE = (
    "r.hidden = FALSE AND EXISTS (SELECT 1 FROM researcher_urls ru WHERE ru.researcher_id = r.id) "
    f"AND ({SITEMAP_RESEARCHER_EXCLUSION_SQL})"
)

_PAPER_WHERE = "EXISTS (SELECT 1 FROM authorship a WHERE a.publication_id = p.id)"


def count_sitemap_researchers() -> int:
    row = fetch_one(
        "SELECT COUNT(DISTINCT r.id) AS n FROM researchers r "
        "JOIN authorship a ON a.researcher_id = r.id "
        f"WHERE {_RESEARCHER_WHERE}"
    )
    return int(row["n"]) if row else 0


def count_sitemap_papers() -> int:
    row = fetch_one(f"SELECT COUNT(*) AS n FROM papers p WHERE {_PAPER_WHERE}")
    return int(row["n"]) if row else 0


def get_sitemap_researchers(offset: int, limit: int) -> list[dict]:
    """[{id, lastmod}] ordered by id; lastmod may be None.

    lastmod is when the bio was last refreshed, never a paper's date: for a
    researcher with one paper, the newest paper or event time would publish
    when that paper was found or changed status.
    """
    return fetch_all(
        "SELECT r.id, r.description_updated_at AS lastmod "
        "FROM researchers r "
        f"WHERE {_RESEARCHER_WHERE} "
        "AND EXISTS (SELECT 1 FROM authorship a WHERE a.researcher_id = r.id) "
        "ORDER BY r.id LIMIT %s OFFSET %s",
        (limit, offset),
    )


def get_sitemap_papers(offset: int, limit: int) -> list[dict]:
    """[{id, lastmod}] ordered by id; lastmod is always None.

    A paper's dates (when it was found, when its status changed) are not
    published, and a per-paper lastmod would give them away.
    """
    return fetch_all(
        "SELECT p.id, NULL AS lastmod FROM papers p "
        f"WHERE {_PAPER_WHERE} "
        "ORDER BY p.id LIMIT %s OFFSET %s",
        (limit, offset),
    )
