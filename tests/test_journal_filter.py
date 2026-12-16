"""Clicking a card's journal filters the feed to that one journal.

The key is computed by the same SQL in MySQL (ICU) and here in SQLite, with
REGEXP_REPLACE supplied by Python's ``re``; the patterns use no syntax on which
the two differ.
"""
import re
import sqlite3
from unittest.mock import patch

import pytest

from backend.database import papers
from backend.database.search_helpers import journal_equals_clause
from backend.database.top_presets import journal_key, journal_key_sql


def _connection():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.create_function(
        "REGEXP_REPLACE", 3, lambda s, p, r: None if s is None else re.sub(p, r, s),
    )
    # MySQL's match type 'c' is case-sensitive, as Python's re is by default.
    conn.create_function(
        "REGEXP_LIKE", 3,
        lambda s, p, f: None if s is None else int(re.search(p, s, 0 if "c" in f else re.I) is not None),
    )
    return conn


def _sql_key(venue):
    expression, params = journal_key_sql("v.venue")
    with _connection() as conn:
        row = conn.execute(
            f"SELECT {expression.replace('%s', '?')} AS k FROM (SELECT ? AS venue) v",
            [*params, venue],
        ).fetchone()
    return row["k"]


@pytest.mark.parametrize(("venue", "key"), [
    ("Journal of Finance", "journal of finance"),
    ("The Journal of Finance", "journal of finance"),
    ("  THE JOURNAL OF FINANCE.  ", "journal of finance"),
    ("Journal of Finance, vol. 79(2), April 2024", "journal of finance"),
    ("Forthcoming in the Journal of Finance", "journal of finance"),
    ("Journal of Finance (forthcoming)", "journal of finance"),
    ("European Economic Review 190", "european economic review"),
    ("Journal of Monetary Economics vol. 163", "journal of monetary economics"),
    ("Journal of Money, Credit & Banking", "journal of money credit and banking"),
    ("Journal of Money, Credit and Banking", "journal of money credit and banking"),
    ("American Economic Journal: Applied Economics", "american economic journal applied economics"),
    # Words that start like a month are part of the name.
    ("Marketing Science", "marketing science"),
    ("Brookings Papers on Economic Activity, Spring 2024", "brookings papers on economic activity"),
    ("Journal of Human Resources (conditionally accepted)", "journal of human resources"),
    ("Journal of Economic Behavior & Organization", "journal of economic behavior and organization"),
])
def test_key_ignores_case_punctuation_article_and_citation_detail(venue, key):
    assert journal_key(venue) == key
    assert _sql_key(venue) == key


@pytest.mark.parametrize(("clicked", "other"), [
    ("Journal of Finance", "Journal of Finance: Insights and Perspectives"),
    ("Journal of Political Economy", "Journal of Political Economy Microeconomics"),
    ("American Economic Review", "American Economic Review: Papers and Proceedings"),
    ("Journal of Political Economy", "European Journal of Political Economy"),
    ("Economic Journal", "American Economic Journal: Macroeconomics"),
])
def test_other_journals_containing_the_name_have_another_key(clicked, other):
    assert journal_key(clicked) != journal_key(other)
    assert _sql_key(clicked) != _sql_key(other)


def test_dotted_capital_i_lowercases_to_a_plain_i():
    # As MySQL's LOWER does; tests/test_feed_search_mysql.py checks the SQL side.
    assert journal_key("İktisat İşletme ve Finans") == "iktisat i letme ve finans"
    assert journal_key("İzleme Dergisi") == journal_key("Izleme Dergisi") == "izleme dergisi"


def test_a_name_without_letters_matches_nothing():
    assert journal_equals_clause("p.venue", " . , ") == ("1 = 0", [])


@pytest.fixture
def feed(monkeypatch):
    conn = _connection()
    conn.executescript("""
        CREATE TABLE papers (
            id INTEGER PRIMARY KEY, title TEXT, abstract TEXT, year TEXT,
            venue TEXT, source_url TEXT, discovered_at TEXT, status TEXT,
            draft_url TEXT, draft_url_status TEXT, doi TEXT
        );
        CREATE TABLE feed_events (
            id INTEGER PRIMARY KEY, paper_id INTEGER, event_type TEXT,
            old_status TEXT, new_status TEXT, old_title TEXT, new_title TEXT,
            created_at TEXT, event_metadata_captured INTEGER, event_venue TEXT,
            event_source_url TEXT
        );
        CREATE TABLE researchers (id INTEGER PRIMARY KEY, first_name TEXT, last_name TEXT,
                                  hidden INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE authorship (publication_id INTEGER, researcher_id INTEGER);
        INSERT INTO researchers (id, first_name, last_name) VALUES (1, 'Jane', 'Smith');
    """)
    # (paper id, event type, paper venue, event venue, metadata captured, title)
    fixtures = [
        (1, "status_change", "Journal of Finance", None, 0, "Bank runs and deposits"),
        (2, "status_change", "Working paper", "The Journal of Finance, 2025", 1, "Trade credit"),
        # The card shows the event's venue, not the paper's current one.
        (3, "status_change", "Journal of Finance", "Review of Finance", 1, "Bank runs again"),
        (4, "new_paper", "Journal of Finance: Insights and Perspectives", None, 0, "Bank runs explained"),
        (5, "new_paper", "Forthcoming in the Journal of Finance", None, 0, "Housing and wages"),
        (6, "new_paper", None, None, 0, "No venue yet"),
        # Abbreviations: the card shows "The Journal of Finance" for all three.
        (7, "status_change", "JF", None, 0, "Deposit insurance"),
        (8, "status_change", "Working paper", "Forthcoming, J. Finance", 1, "Credit lines"),
        (9, "new_paper", "Journal of Finance (JF), 2025", None, 0, "Payment systems"),
        # Short abbreviations count only in capitals: "Red" is a word.
        (10, "status_change", "RED", None, 0, "Search frictions"),
        (11, "status_change", "Red", None, 0, "A colour"),
        (12, "status_change", "Review of Economic Dynamics, 2024", None, 0, "Business cycles"),
        # "ET" is Econometric Theory or Economic Theory: never grouped alone.
        (13, "status_change", "ET", None, 0, "Selective disclosure in contests"),
        (14, "status_change", "Economic Theory", None, 0, "Bayesian-Walrasian equilibria"),
    ]
    for paper_id, event_type, venue, event_venue, captured, title in fixtures:
        conn.execute(
            "INSERT INTO papers (id, title, venue) VALUES (?, ?, ?)", (paper_id, title, venue),
        )
        conn.execute(
            "INSERT INTO feed_events (id, paper_id, event_type, old_status, new_status, "
            "event_metadata_captured, event_venue) "
            "VALUES (?, ?, ?, 'working_paper', 'accepted', ?, ?)",
            (paper_id, paper_id, event_type, captured, event_venue),
        )
        conn.execute("INSERT INTO authorship VALUES (?, 1)", (paper_id,))

    def execute(sql, params):
        return conn.execute(
            sql.replace("%s", "?").replace("ESCAPE '\\\\'", "ESCAPE '\\'"), params,
        )

    monkeypatch.setattr(papers, "fetch_one", lambda sql, params: dict(execute(sql, params).fetchone()))
    monkeypatch.setattr(papers, "fetch_all", lambda sql, params: [dict(r) for r in execute(sql, params)])
    yield papers.search_feed_events
    conn.close()


def test_journal_filter_matches_the_venue_each_card_shows(feed):
    rows, total = feed(journal="The Journal of Finance")

    assert {row["paper_id"] for row in rows} == {1, 2, 5, 7, 8, 9}
    assert total == 6


@pytest.mark.parametrize("journal", ["JF", "J Finance", "Journal of Finance (JF)"])
def test_an_abbreviated_journal_link_matches_the_whole_journal(feed, journal):
    rows, _ = feed(journal=journal)

    assert {row["paper_id"] for row in rows} == {1, 2, 5, 7, 8, 9}


@pytest.mark.parametrize("journal", ["Review of Economic Dynamics", "RED"])
def test_a_short_abbreviation_matches_only_in_capitals(feed, journal):
    rows, _ = feed(journal=journal)

    assert {row["paper_id"] for row in rows} == {10, 12}


def test_the_word_matches_only_the_word(feed):
    rows, _ = feed(journal="Red")

    assert {row["paper_id"] for row in rows} == {11}


def test_an_ambiguous_abbreviation_matches_only_itself(feed):
    assert {r["paper_id"] for r in feed(journal="ET")[0]} == {13}
    assert {r["paper_id"] for r in feed(journal="Economic Theory")[0]} == {14}
    assert feed(journal="Econometric Theory")[1] == 0


def test_an_unlisted_name_still_matches_only_itself(feed):
    rows, _ = feed(journal="Journal of Finance: Insights and Perspectives")

    assert {row["paper_id"] for row in rows} == {4}


@pytest.mark.parametrize("journal", [None, "", "   "])
def test_no_journal_means_no_journal_filter(feed, journal):
    _, total = feed(journal=journal)

    assert total == 14


def test_publications_endpoint_forwards_journal_and_search(client):
    with (
        patch("backend.api.search_feed_events", return_value=([], 0)) as search,
        patch("backend.api.get_authors_for_papers", return_value={}),
        patch("backend.api.get_coauthors_for_papers", return_value={}),
        patch("backend.api.get_links_for_papers", return_value={}),
    ):
        response = client.get("/api/publications?journal=Journal%20of%20Finance&search=bank")

    assert response.status_code == 200
    assert search.call_args.kwargs["journal"] == "Journal of Finance"
    assert search.call_args.kwargs["search"] == "bank"


def test_publications_endpoint_rejects_an_overlong_journal(client):
    response = client.get("/api/publications?journal=" + "x" * 301)

    assert response.status_code in (400, 422)
