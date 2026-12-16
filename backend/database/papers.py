"""Paper-related data access: title normalization, dedup hashing, draft URL operations."""
from __future__ import annotations

import hashlib
import re
import unicodedata
import logging
from datetime import datetime, timezone

from backend.database.connection import execute_query, fetch_all, fetch_one, get_connection
from backend.config import fix_encoding


def normalize_title(title: str | None) -> str:
    """Keep Unicode letters/numbers/marks while preserving historical ASCII hashes."""
    if not title:
        return ''
    t = unicodedata.normalize('NFKC', title).casefold()
    t = ''.join(c for c in t if c.isalnum() or c.isspace() or unicodedata.category(c).startswith('M'))
    t = re.sub(r'\s+', ' ', t).strip()
    return t


def has_title_identity(title: str | None) -> bool:
    return any(c.isalpha() for c in normalize_title(title))


def compute_title_hash(title: str | None) -> str:
    """SHA-256 hash of normalized title for cross-researcher dedup."""
    normalized = normalize_title(title)
    if not any(c.isalpha() for c in normalized):
        raise ValueError('A paper title must contain letters; empty/numeric identity is unsafe')
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()


def title_hash_candidates(title: str) -> list[str]:
    """Look up safe legacy hashes during migration, then verify the stored title."""
    hashes = [compute_title_hash(title)]
    for text in (title, unicodedata.normalize('NFKC', title)):
        legacy = re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9\s]', '', text.lower())).strip()
        # Empty/numeric legacy buckets are known collisions, never fallback identities.
        if any(c.isalpha() for c in legacy):
            digest = hashlib.sha256(legacy.encode('utf-8')).hexdigest()
            if digest not in hashes:
                hashes.append(digest)
    return hashes


def find_papers_by_titles(titles: list[str]) -> dict[str, dict]:
    """Return unambiguous title-verified matches, including unmigrated Unicode rows."""
    titles = list(dict.fromkeys(t for t in titles if has_title_identity(t)))
    hashes = list(dict.fromkeys(h for title in titles for h in title_hash_candidates(title)))
    if not hashes:
        return {}
    rows = fetch_all(
        f"SELECT id, title, title_hash FROM papers WHERE title_hash IN ({','.join(['%s'] * len(hashes))})",
        tuple(hashes),
    )
    matches = {}
    for title in titles:
        candidates = [row for row in rows if normalize_title(row['title']) == normalize_title(title)]
        if len(candidates) == 1:
            matches[title] = candidates[0]
        elif candidates:
            logging.warning('Ambiguous title identity; refusing automatic match: %s', title)
    return matches


def update_draft_url_status(paper_id: int, status: str) -> None:
    """Update draft URL validation status."""
    execute_query(
        "UPDATE papers SET draft_url_status = %s, draft_url_checked_at = %s WHERE id = %s",
        (status, datetime.now(timezone.utc), paper_id),
    )


def get_unchecked_draft_urls(limit: int = 100) -> list[dict]:
    """Get papers with unchecked draft URLs for validation."""
    return fetch_all(
        """SELECT id, draft_url FROM papers
           WHERE draft_url IS NOT NULL AND draft_url_status = 'unchecked'
           LIMIT %s""",
        (limit,),
    )


def update_openalex_data(paper_id, doi, openalex_id, coauthors, abstract=None, year=None):
    """Store OpenAlex enrichment data for a paper."""
    # Guard abstract against mojibake
    if abstract:
        abstract, _ = fix_encoding(abstract)

    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE papers SET doi = %s, openalex_id = %s, "
                "abstract = COALESCE(%s, abstract), "
                "year = COALESCE(year, %s) "
                "WHERE id = %s",
                (doi, openalex_id, abstract, year, paper_id),
            )
            cursor.execute(
                "DELETE FROM openalex_coauthors WHERE paper_id = %s", (paper_id,)
            )
            if coauthors:
                # Guard coauthor display names
                for ca in coauthors:
                    ca["display_name"], _ = fix_encoding(ca["display_name"])
                cursor.executemany(
                    "INSERT IGNORE INTO openalex_coauthors (paper_id, display_name, openalex_author_id) "
                    "VALUES (%s, %s, %s)",
                    [(paper_id, ca["display_name"], ca.get("openalex_author_id")) for ca in coauthors],
                )
            conn.commit()


def get_unenriched_papers(limit=50):
    """Get papers that haven't been enriched via OpenAlex yet.

    Return the canonical DOI and every linked candidate separately for validation.
    Papers with links get priority. Only published papers without links are included.
    """
    papers = fetch_all(
        """
        SELECT p.id, p.title, p.abstract, p.status,
               MIN(CONCAT(r.first_name, ' ', r.last_name)) AS author_name,
               p.doi AS link_doi
        FROM papers p
        JOIN authorship a ON a.publication_id = p.id
        JOIN researchers r ON r.id = a.researcher_id
        WHERE p.openalex_id IS NULL
          AND (p.enrichment_attempted_at IS NULL
               OR p.enrichment_attempted_at < UTC_TIMESTAMP() - INTERVAL 7 DAY)
          AND (
            EXISTS (SELECT 1 FROM paper_links pl2 WHERE pl2.paper_id = p.id)
            OR p.doi IS NOT NULL
            OR p.status = 'published'
          )
        GROUP BY p.id, p.title, p.abstract, p.status, p.doi, p.enrichment_attempted_at
        ORDER BY p.enrichment_attempted_at,
                 (p.doi IS NOT NULL OR EXISTS (
                     SELECT 1 FROM paper_links pl WHERE pl.paper_id = p.id AND pl.doi IS NOT NULL
                 )) DESC, p.id
        LIMIT %s
        """,
        (limit,),
    )
    if not papers:
        return []
    by_id = {paper['id']: paper for paper in papers}
    for paper in papers:
        paper['doi_candidates'] = []
    links = fetch_all(
        f"SELECT paper_id, doi FROM paper_links WHERE paper_id IN ({','.join(['%s'] * len(papers))}) "
        "AND doi IS NOT NULL ORDER BY id",
        tuple(by_id),
    )
    for link in links:
        candidates = by_id[link['paper_id']]['doi_candidates']
        if link['doi'] not in candidates:
            candidates.append(link['doi'])
    return papers


from backend.database.search_helpers import (
    escape_like as _escape_like,
    TOP100_REPEC_KEYWORDS as _TOP100_REPEC_KEYWORDS,
    top5_and_field_venue_clause as _top5_and_field_venue_clause,
    journal_equals_clause as _journal_equals_clause,
)
from backend.database.feed_search import (
    feed_search_clause as _feed_search_clause,
    name_rank_sql as _name_rank_sql,
)
from backend.database.institutions import institution_filter as _institution_filter
from backend.database.repec_top50 import repec_top50_venue_clause as _repec_top50_venue_clause
from backend.database.top_presets import (
    top5_venue_clause as _top5_venue_clause,
    top20_affiliation_clause as _top20_affiliation_clause,
)

_FEED_VISIBLE_EVENT_TYPES = ("new_paper", "status_change")

# The venue a feed card shows: the one recorded with a status change, else the
# paper's current venue. Journal filters and journal presets match this.
_FEED_EVENT_VENUE_SQL = (
    "CASE WHEN fe.event_type = 'status_change' AND fe.event_metadata_captured "
    "THEN fe.event_venue ELSE p.venue END"
)



def feed_visible_event_sql(alias: str = "fe") -> tuple[str, tuple]:
    """SQL condition and params for the feed events users are shown.

    The newsfeed and the weekly digest both use this, so an event hidden from
    the feed (title changes, accepted -> published) never reaches an email.
    """
    placeholders = ",".join(["%s"] * len(_FEED_VISIBLE_EVENT_TYPES))
    sql = (
        f"{alias}.event_type IN ({placeholders}) "
        f"AND NOT ({alias}.event_type = 'status_change' "
        f"AND {alias}.old_status = 'accepted' AND {alias}.new_status = 'published')"
    )
    return sql, _FEED_VISIBLE_EVENT_TYPES


def latest_visible_event_sql(alias: str = "fe") -> tuple[str, tuple]:
    """SQL condition and params: ``alias`` is its paper's latest visible event.

    Latest by (created_at, id), among the events feed_visible_event_sql()
    shows, whatever the other filters. Uses idx_paper_id: a paper has a
    handful of events.
    """
    later_sql, later_params = feed_visible_event_sql("fe_later")
    sql = (
        "NOT EXISTS (SELECT 1 FROM feed_events fe_later "
        f"WHERE fe_later.paper_id = {alias}.paper_id AND ({later_sql}) "
        f"AND (fe_later.created_at > {alias}.created_at "
        f"OR (fe_later.created_at = {alias}.created_at AND fe_later.id > {alias}.id)))"
    )
    return sql, later_params


# ---------------------------------------------------------------------------
# Batch-fetch helpers
# ---------------------------------------------------------------------------

def get_authors_for_papers(paper_ids: list[int]) -> dict[int, list[dict]]:
    """Batch-fetch authors for multiple papers via authorship+researchers JOIN.

    Returns {paper_id: [{id, first_name, last_name}, ...]}. Hidden
    researchers (placeholder or non-person records) are left out.
    Empty input returns {}.
    """
    if not paper_ids:
        return {}
    placeholders = ",".join(["%s"] * len(paper_ids))
    rows = fetch_all(
        f"""
        SELECT a.publication_id, r.id AS researcher_id, r.first_name, r.last_name,
               COALESCE(i.name, r.affiliation) AS affiliation
        FROM authorship a
        JOIN researchers r ON r.id = a.researcher_id AND r.hidden = FALSE
        LEFT JOIN institutions i ON i.id = r.institution_id
        WHERE a.publication_id IN ({placeholders})
        ORDER BY a.publication_id, a.author_order
        """,
        tuple(paper_ids),
    )
    result: dict[int, list[dict]] = {pid: [] for pid in paper_ids}
    for row in rows:
        result[row['publication_id']].append({
            "id": row['researcher_id'],
            "first_name": row['first_name'],
            "last_name": row['last_name'],
            "affiliation": row['affiliation'],
        })
    return result


def get_coauthors_for_papers(paper_ids: list[int]) -> dict[int, list[dict]]:
    """Batch-fetch OpenAlex coauthors from openalex_coauthors.

    Returns {paper_id: [{display_name, openalex_author_id}, ...]}.
    Empty input returns {}.
    """
    if not paper_ids:
        return {}
    placeholders = ",".join(["%s"] * len(paper_ids))
    rows = fetch_all(
        f"""
        SELECT paper_id, display_name, openalex_author_id
        FROM openalex_coauthors
        WHERE paper_id IN ({placeholders})
        ORDER BY paper_id, id
        """,
        tuple(paper_ids),
    )
    result: dict[int, list[dict]] = {pid: [] for pid in paper_ids}
    for row in rows:
        result[row['paper_id']].append({
            "display_name": row['display_name'],
            "openalex_author_id": row['openalex_author_id'],
        })
    return result


def get_links_for_papers(paper_ids: list[int]) -> dict[int, list[dict]]:
    """Batch-fetch paper links from paper_links.

    Returns {paper_id: [{url, link_type}, ...]}.
    Empty input returns {}.
    """
    if not paper_ids:
        return {}
    placeholders = ",".join(["%s"] * len(paper_ids))
    rows = fetch_all(
        f"SELECT paper_id, url, link_type FROM paper_links WHERE paper_id IN ({placeholders})",
        tuple(paper_ids),
    )
    result: dict[int, list[dict]] = {pid: [] for pid in paper_ids}
    for row in rows:
        result[row['paper_id']].append({"url": row['url'], "link_type": row['link_type']})
    return result


# ---------------------------------------------------------------------------
# Single-paper queries
# ---------------------------------------------------------------------------

def get_paper_detail(paper_id: int) -> dict | None:
    """Fetch a single paper by ID.

    Returns dict with columns: id, title, year, venue, source_url, discovered_at,
    status, draft_url, abstract, draft_url_status, doi, is_seed, title_hash, openalex_id.
    Returns None if not found.
    """
    return fetch_one(
        "SELECT id, title, year, venue, source_url, discovered_at, status, draft_url, "
        "abstract, draft_url_status, doi, is_seed, title_hash, openalex_id "
        "FROM papers WHERE id = %s",
        (paper_id,),
    )


def get_paper_history(paper_id: int) -> list[dict]:
    """Fetch feed events for a paper ordered by created_at DESC.

    Returns list of dicts with keys: id, event_type, old_status, new_status, created_at.
    """
    return fetch_all(
        "SELECT fe.id, fe.event_type, fe.old_status, fe.new_status, fe.created_at, "
        "CASE WHEN fe.event_metadata_captured THEN fe.event_venue ELSE p.venue END AS event_venue, "
        "CASE WHEN fe.event_metadata_captured THEN fe.event_source_url ELSE p.source_url END AS event_source_url "
        "FROM feed_events fe JOIN papers p ON p.id = fe.paper_id "
        "WHERE fe.paper_id = %s ORDER BY fe.created_at DESC",
        (paper_id,),
    )


# ---------------------------------------------------------------------------
# Feed event search
# ---------------------------------------------------------------------------

def search_feed_events(
    *,
    year=None,
    researcher_ids: list[int] | None = None,
    status_list=None,
    since: datetime | None = None,
    until: datetime | None = None,
    institution_list=None,
    preset=None,
    search=None,
    event_type=None,
    jel_code=None,
    offset: int = 0,
    limit: int = 20,
    followed_ids: list[int] | None = None,
    journal: str | None = None,
    paper_ids: list[int] | None = None,
) -> tuple[list[dict], int]:
    """Search feed_events with dynamic filters.

    Returns (rows, total_count). All filter params are optional.

    Filters:
    - year: match p.year
    - researcher_ids: EXISTS subquery on authorship (single or multi)
    - status_list: p.status IN (...)
    - since: fe.created_at >= datetime value
    - institution_list: affiliation LIKE match (composes with journal presets)
    - preset: 'top20' matches top-20 economics departments
    - search: every word in the title/abstract (FULLTEXT) or an author's or
      co-author's name (see feed_search); papers by authors whose name
      matches the query rank first
    - event_type: fe.event_type = ...
    - jel_code: comma-split, EXISTS on researcher_jel_codes
    - journal: the venue shown on the card, by normalized name (composes with
      every preset)
    - paper_ids: only events of these papers (the "tracked" preset)

    Each paper appears at most once, with its latest visible event
    (latest_visible_event_sql), so the feed never shows a status the paper
    had before.
    """
    conditions: list[str] = []
    params: list = []

    if year:
        conditions.append("p.year = %s")
        params.append(year)

    if researcher_ids:
        placeholders_r = ",".join(["%s"] * len(researcher_ids))
        conditions.append(
            f"EXISTS (SELECT 1 FROM authorship WHERE publication_id = p.id AND researcher_id IN ({placeholders_r}))"
        )
        params.extend(researcher_ids)

    if followed_ids:
        placeholders = ",".join(["%s"] * len(followed_ids))
        conditions.append(
            f"EXISTS (SELECT 1 FROM authorship WHERE publication_id = p.id "
            f"AND researcher_id IN ({placeholders}))"
        )
        params.extend(followed_ids)

    if paper_ids:
        placeholders = ",".join(["%s"] * len(paper_ids))
        conditions.append(f"p.id IN ({placeholders})")
        params.extend(paper_ids)

    if status_list:
        col = "fe.new_status" if event_type == "status_change" else "p.status"
        if len(status_list) == 1:
            conditions.append(f"{col} = %s")
            params.append(status_list[0])
        else:
            placeholders = ",".join(["%s"] * len(status_list))
            conditions.append(f"{col} IN ({placeholders})")
            params.extend(status_list)

    if since:
        conditions.append("fe.created_at >= %s")
        params.append(since)

    if until:
        conditions.append("fe.created_at <= %s")
        params.append(until)

    if institution_list and (not preset or preset in {
        "top5_rr_accepted", "top5_journals", "top5_and_field", "top100_repec", "repec_top50",
    }):
        inst_clause, inst_params = _institution_filter(institution_list)
        conditions.append(
            f"EXISTS (SELECT 1 FROM authorship a "
            f"JOIN researchers r ON r.id = a.researcher_id "
            f"WHERE a.publication_id = p.id AND {inst_clause})"
        )
        params.extend(inst_params)

    if preset == "top20":
        dept_clause, dept_params = _top20_affiliation_clause("r.affiliation")
        conditions.append(
            f"EXISTS (SELECT 1 FROM authorship a "
            f"JOIN researchers r ON r.id = a.researcher_id "
            f"WHERE a.publication_id = p.id AND {dept_clause})"
        )
        params.extend(dept_params)

    if preset == "top5_rr_accepted":
        conditions.append("p.status IN ('accepted', 'revise_and_resubmit')")
        venue_clause, venue_params = _top5_venue_clause("p.venue")
        conditions.append(venue_clause)
        params.extend(venue_params)

    if preset == "has_top5":
        # The directory's flag, kept current by refresh_has_top5*: an author
        # has a published or accepted paper in one of the five journals.
        conditions.append(
            "EXISTS (SELECT 1 FROM authorship a2 "
            "JOIN researchers r2 ON r2.id = a2.researcher_id "
            "WHERE a2.publication_id = p.id AND r2.has_top5_pub = TRUE)"
        )

    if preset == "top5_journals":
        venue_clause, venue_params = _top5_venue_clause("p.venue")
        conditions.append(venue_clause)
        params.extend(venue_params)

    if preset == "top5_and_field":
        venue_clause, venue_params = _top5_and_field_venue_clause(_FEED_EVENT_VENUE_SQL)
        conditions.append(venue_clause)
        params.extend(venue_params)

    if preset == "repec_top50":
        venue_clause, venue_params = _repec_top50_venue_clause(_FEED_EVENT_VENUE_SQL)
        conditions.append(venue_clause)
        params.extend(venue_params)

    if preset == "top100_repec":
        venue_likes = " OR ".join(["p.venue LIKE %s"] * len(_TOP100_REPEC_KEYWORDS))
        conditions.append(f"({venue_likes})")
        params.extend(f"%{_escape_like(kw)}%" for kw in _TOP100_REPEC_KEYWORDS)

    if journal and journal.strip():
        journal_clause, journal_params = _journal_equals_clause(_FEED_EVENT_VENUE_SQL, journal)
        conditions.append(journal_clause)
        params.extend(journal_params)

    order_sql = "fe.created_at DESC"
    order_params: list = []
    search_clause = _feed_search_clause(search)
    if search_clause is not None:
        search_sql, search_params = search_clause
        conditions.append(search_sql)
        params.extend(search_params)
        # Papers by an author named like the query come first, newest first
        # within each tier; other matches stay in chronological order.
        rank = _name_rank_sql(search)
        if rank is not None:
            rank_sql, order_params = rank
            order_sql = f"{rank_sql} DESC, {order_sql}"

    if event_type:
        conditions.append("fe.event_type = %s")
        params.append(event_type)

    visible_sql, visible_params = feed_visible_event_sql("fe")
    conditions.append(f"({visible_sql})")
    params.extend(visible_params)

    # One item per paper: its latest visible event. Earlier events would show
    # the paper's earlier statuses (an R&R before the acceptance), and a
    # paper's history is not published.
    latest_sql, latest_params = latest_visible_event_sql("fe")
    conditions.append(latest_sql)
    params.extend(latest_params)

    jel_list = [j.strip().upper() for j in jel_code.split(",") if j.strip()] if jel_code else []
    if jel_list:
        placeholders = ",".join(["%s"] * len(jel_list))
        conditions.append(
            f"EXISTS (SELECT 1 FROM authorship a "
            f"JOIN researcher_jel_codes rjc ON rjc.researcher_id = a.researcher_id "
            f"WHERE a.publication_id = p.id AND rjc.jel_code IN ({placeholders}))"
        )
        params.extend(jel_list)

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    count_row = fetch_one(
        f"""
        SELECT COUNT(*) AS cnt
        FROM feed_events fe
        JOIN papers p ON p.id = fe.paper_id
        {where}
        """,
        tuple(params),
    )
    total = count_row['cnt'] if count_row else 0

    rows = fetch_all(
        f"""
        SELECT fe.id AS event_id, fe.event_type, fe.old_status, fe.new_status,
               fe.old_title, fe.new_title, fe.created_at,
               CASE WHEN fe.event_metadata_captured THEN fe.event_venue ELSE p.venue END AS event_venue,
               CASE WHEN fe.event_metadata_captured THEN fe.event_source_url ELSE p.source_url END AS event_source_url,
               p.id AS paper_id, p.title, p.year, p.venue, p.source_url, p.discovered_at,
               p.status, p.draft_url, p.abstract, p.draft_url_status, p.doi
        FROM feed_events fe
        JOIN papers p ON p.id = fe.paper_id
        {where}
        ORDER BY {order_sql}, fe.id DESC
        LIMIT %s OFFSET %s
        """,
        (*params, *order_params, limit, offset),
    )
    return rows, total
