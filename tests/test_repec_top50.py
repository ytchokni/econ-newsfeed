"""The RePEc Top 50 preset (the feed's default) matches whole journal names."""
import re
import sqlite3
from unittest.mock import patch

import pytest

from backend.database.journal_names import display_venue
from backend.database.repec_top50 import (
    REPEC_TOP50,
    REPEC_TOP50_RETRIEVED,
    REPEC_TOP50_SOURCE,
    is_repec_top50_venue,
    repec_rank,
    repec_top50_venue_clause,
)
from backend.database.top_presets import TOP5_JOURNALS


def _sql_matches(venue):
    clause, params = repec_top50_venue_clause("v.venue")
    with sqlite3.connect(":memory:") as conn:
        conn.create_function(
            "REGEXP_LIKE", 2, lambda s, p: s is not None and re.search(p, s) is not None,
        )
        conn.create_function(
            "REGEXP_REPLACE", 3, lambda s, p, r: None if s is None else re.sub(p, r, s),
        )
        return conn.execute(
            f"SELECT 1 FROM (SELECT ? AS venue) v WHERE {clause.replace('%s', '?')}",
            [venue, *params],
        ).fetchone() is not None


def _matches(venue):
    python = is_repec_top50_venue(venue)
    assert _sql_matches(venue) == python, venue
    return python


def test_list_is_the_documented_snapshot_of_the_aggregate_ranking():
    assert REPEC_TOP50_SOURCE == "https://ideas.repec.org/top/top.journals.all.html"
    assert REPEC_TOP50_RETRIEVED == "2026-12-16"
    ranks = [rank for rank, _, _ in REPEC_TOP50]
    assert len(ranks) == 50 and ranks == sorted(set(ranks))
    # Ranks 1-54 without the three Fed "Proceedings" and The Journal of Business.
    assert set(range(1, 55)) - set(ranks) == {22, 49, 50, 52}
    assert set(TOP5_JOURNALS) <= {journal for _, journal, _ in REPEC_TOP50}


@pytest.mark.parametrize("journal", [journal for _, journal, _ in REPEC_TOP50])
def test_every_journal_matches_by_its_name(journal):
    assert _matches(journal)
    assert _matches(f"The {journal.upper()}")
    assert _matches(f"Forthcoming in the {journal}")
    assert _matches(f"{journal}, vol. 12(3), pp. 45-67, March 2026")


@pytest.mark.parametrize("venue", [
    "AEJ: Applied Economics",
    "AEJ-Applied",
    "AEJ: Macro",
    "AEJ: Economic Policy",
    "AEJ: Policy",
    "American Economic Journal: Applied",
    "AER: Insights",
    "JOLE",
    "JMCB",
    "IER",
    "RED",
    "JFQA",
    "EER",
    "JBF",
    "REStat",
    "RESTUD",
    "Journal of Money, Credit & Banking",
    "Journal of Banking and Finance",
    "Journal of Law & Economics",
    "European Economic Review 190",
    "Journal of Monetary Economics vol. 163",
    "Management Science (forthcoming)",
    "Journal of Applied Econometrics (JAE)",
    "Journal of Labor Economics (JLE)",
    "The Journal of the European Economic Association ( JEEA)",
    "Journal of European Economic Association",
    "Economic Policy: PEGI",
    "CEPR Discussion Paper 15539; The Review of Economic Studies",
    "Brookings Papers on Economic Activity, Spring 2024",
    "Brookings Papers on Economic Activity (Fall)",
    "J. Monetary Economics, Carnegie-Rochester",
    "Journal of Monetary Economics: Carnegie-Rochester Conference Series on Public Policy",
    "Journal of Human Resources (conditionally accepted)",
])
def test_abbreviations_and_citation_variants_match(venue):
    assert _matches(venue)


@pytest.mark.parametrize("venue", [
    # Sister journals and look-alikes.
    "Journal of Political Economy Microeconomics",
    "JPE Macro",
    "American Economic Review: Papers and Proceedings",
    "AER P&P",
    "Journal of Finance: Insights and Perspectives",
    "European Journal of Political Economy",
    "American Economic Journal: Microeconomics",
    "AEJ: Micro",
    "Oxford Review of Economic Policy",
    "Economic Policy Review",
    "Contemporary Economic Policy",
    "Journal of Law, Economics, and Organization",
    "European Journal of Law and Economics",
    "Journal of Financial Econometrics",
    "Annual Review of Financial Economics",
    "Review of Finance",
    "Labour Economics",
    "International Economics",
    "Journal of Economic Behavior & Organization",
    "Southern Economic Journal",
    "Carnegie-Rochester Conference Series on Public Policy",
    "Journal of Financial Economics Letters",
    # Abbreviations two ranked journals share.
    "JAE",
    "JLE",
    # Not journals.
    "NBER Working Paper 31234",
    "SSRN",
    "Brookings Institution report",
    "",
    None,
])
def test_other_journals_and_ambiguous_abbreviations_do_not_match(venue):
    assert not _matches(venue)


def test_feed_preset_filters_the_venue_each_card_shows(monkeypatch):
    from backend.database import papers

    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.create_function(
            "REGEXP_LIKE", 2, lambda s, p: s is not None and re.search(p, s) is not None,
        )
        conn.create_function(
            "REGEXP_REPLACE", 3, lambda s, p, r: None if s is None else re.sub(p, r, s),
        )
        conn.executescript("""
            CREATE TABLE papers (
                id INTEGER PRIMARY KEY, title TEXT, year TEXT, venue TEXT,
                source_url TEXT, discovered_at TEXT, status TEXT, draft_url TEXT,
                abstract TEXT, draft_url_status TEXT, doi TEXT
            );
            CREATE TABLE feed_events (
                id INTEGER PRIMARY KEY, paper_id INTEGER, event_type TEXT,
                old_status TEXT, new_status TEXT, old_title TEXT, new_title TEXT,
                created_at TEXT, event_metadata_captured INTEGER, event_venue TEXT,
                event_source_url TEXT
            );
            CREATE TABLE authorship (publication_id INTEGER, researcher_id INTEGER);
        """)
        ranked, other = "Management Science", "Labour Economics"
        # (paper id, paper venue, event venue, metadata captured)
        for paper_id, venue, event_venue, captured in [
            (1, ranked, other, 1),     # the card shows the event's venue
            (2, other, ranked, 1),
            (3, ranked, None, 0),      # no captured venue: the paper's
            (4, other, None, 0),
        ]:
            conn.execute("INSERT INTO papers (id, venue) VALUES (?, ?)", (paper_id, venue))
            conn.execute(
                "INSERT INTO feed_events (id, paper_id, event_type, old_status, new_status, "
                "event_metadata_captured, event_venue) "
                "VALUES (?, ?, 'status_change', 'working_paper', 'accepted', ?, ?)",
                (paper_id, paper_id, captured, event_venue),
            )
            conn.execute("INSERT INTO authorship VALUES (?, 1)", (paper_id,))

        def execute(sql, params):
            return conn.execute(sql.replace("%s", "?"), params)

        monkeypatch.setattr(papers, "fetch_one", lambda sql, params: dict(execute(sql, params).fetchone()))
        monkeypatch.setattr(papers, "fetch_all", lambda sql, params: [dict(r) for r in execute(sql, params)])

        rows, total = papers.search_feed_events(preset="repec_top50")

    assert {row["paper_id"] for row in rows} == {2, 3}
    assert total == 2


def test_publications_endpoint_accepts_the_preset(client):
    with (
        patch("backend.api.search_feed_events", return_value=([], 0)) as search,
        patch("backend.api.get_authors_for_papers", return_value={}),
        patch("backend.api.get_coauthors_for_papers", return_value={}),
        patch("backend.api.get_links_for_papers", return_value={}),
    ):
        response = client.get("/api/publications?preset=repec_top50&institution=Harvard")

    assert response.status_code == 200
    assert search.call_args.kwargs["preset"] == "repec_top50"


# --- repec_rank ---------------------------------------------------------------

@pytest.mark.parametrize("rank, journal, aliases", REPEC_TOP50)
def test_rank_follows_the_list_for_every_name_of_a_journal(rank, journal, aliases):
    for name in (journal, *aliases, f"Forthcoming in the {journal}", f"{journal}, vol. 79(2), April 2024"):
        assert repec_rank(name) == rank, name
        assert repec_rank(display_venue(name)) == rank, name


@pytest.mark.parametrize("venue, rank", [
    ("CEPR Discussion Paper 15539; The Review of Economic Studies", 12),
    ("Journal of Finance; Econometrica", 1),
    ("Nature", None),
    ("Journal of Political Economy Microeconomics", None),
    ("Scottish Journal of Political Economy", None),
    ("", None),
    (None, None),
])
def test_rank_of_other_venues(venue, rank):
    assert repec_rank(venue) == rank
    assert is_repec_top50_venue(venue) == (rank is not None)
