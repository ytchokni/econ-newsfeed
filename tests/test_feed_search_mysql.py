"""Feed free-text search against a real MySQL (FULLTEXT cannot be emulated).

Covers what a query matches (title, abstract, tracked authors, OpenAlex
co-authors, words spread over several of them), how names rank, how search
combines with the other feed filters, and that hostile input is matched
literally.

Runs when TEST_MYSQL_HOST is set (CI starts a mysql:8.0.40 service); locally:

    docker run -d --rm --name econ-sql-test -e MYSQL_ROOT_PASSWORD=test \\
        -p 3307:3306 mysql:8.0.40
    TEST_MYSQL_HOST=127.0.0.1 TEST_MYSQL_PORT=3307 poetry run pytest tests/test_feed_search_mysql.py
"""
import os
import time
import uuid
from unittest.mock import patch

import pytest

from backend.database import connection, papers
from backend.database.schema import _TABLE_DEFINITIONS

HOST = os.environ.get("TEST_MYSQL_HOST")

# id, first name, last name, hidden
PEOPLE = [
    (1, "Thomas", "Addoah", False),
    (3, "Thomas", "Rieger", False),
    (5, "Bastian", "Krieger", False),
    (7, "Thomas", "Riegert", False),
    (8, "Jane", "Smith", False),
    (9, "Daron", "Acemoglu", False),
    (10, "Wei", "Xu", False),
    (11, "Null", "Ghostly", True),     # hidden: never matched by name
    (12, "Jörg", "Müller", False),
]

# id, title, abstract, created_at (newest first), author ids, co-authors,
# event_type, status, venue
PAPERS = [
    (1, "Fertility decline and preventive care", None, "2026-11-20", [5], [],
     "new_paper", "working_paper", None),
    (2, "Rieger-type estimators revisited", None, "2026-11-19", [8], [],
     "new_paper", "working_paper", None),
    (3, "Trade shocks and voting", None, "2026-11-18", [7], [],
     "new_paper", "working_paper", None),
    (4, "Wealth taxes and migration", None, "2026-11-17", [3, 8], [],
     "new_paper", "working_paper", None),
    (5, "Housing and household debt", None, "2026-11-16", [1], [],
     "new_paper", "working_paper", None),
    (6, "Healthcare workers and life satisfaction during the pandemic", None, "2026-11-15", [8], [],
     "new_paper", "working_paper", None),
    (7, "Monetary transmission", "Healthcare workers and life satisfaction", "2026-11-14", [8], [],
     "new_paper", "working_paper", None),
    (8, "Limits on Banks' FX Forward Positions", "Hedging prices and real effects", "2026-11-13", [8], [],
     "new_paper", "working_paper", None),
    (9, "A 100% gain in sector_A", None, "2026-11-12", [8], [],
     "new_paper", "working_paper", None),
    (10, "A 1000 gain in sectorBA", None, "2026-11-11", [8], [],
     "new_paper", "working_paper", None),
    (11, "Institutions and growth", "Colonial origins of political institutions", "2026-11-10", [9], [],
     "status_change", "published", "American Economic Review"),
    (12, "Automation and wages", None, "2026-11-09", [8], ["Pascual Restrepo", "Jean-Pierre Dupont"],
     "status_change", "accepted", "Econometrica"),
    (13, "AI adoption in firms", None, "2026-11-08", [8], [],
     "new_paper", "working_paper", None),
    (14, "Effects of AIDS treatment", None, "2026-11-07", [8], [],
     "new_paper", "working_paper", None),
    (15, "Minimum wages and employment", "We use difference-in-differences.", "2026-11-06", [10], [],
     "new_paper", "working_paper", None),
    (16, "Ghost paper", None, "2026-11-05", [11], [],
     "new_paper", "working_paper", None),
    (17, "Labour supply of migrants", None, "2026-11-04", [12], [],
     "new_paper", "working_paper", None),
    (18, "Pension reform", "Minimum wage spillovers in pensions", "2026-11-03", [8], [],
     "status_change", "accepted", "Journal of Public Economics"),
]


def _connect(database=None):
    import mysql.connector

    params = dict(
        host=HOST, port=int(os.environ.get("TEST_MYSQL_PORT", "3306")),
        user=os.environ.get("TEST_MYSQL_USER", "root"),
        password=os.environ.get("TEST_MYSQL_PASSWORD", "test"),
        charset="utf8mb4", collation="utf8mb4_unicode_ci",
    )
    if database:
        params["database"] = database
    for _ in range(30):  # the service may still be starting
        try:
            return mysql.connector.connect(**params)
        except mysql.connector.Error:
            time.sleep(2)
    pytest.fail("could not reach TEST_MYSQL_HOST")


@pytest.fixture(scope="module")
def db():
    if not HOST:
        pytest.skip("TEST_MYSQL_HOST not set")
    name = f"feedsearch_{uuid.uuid4().hex[:8]}"
    admin = _connect()
    admin.cursor().execute(
        f"CREATE DATABASE {name} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
    )
    try:
        conn = _setup(name)
    except Exception:
        admin.cursor().execute(f"DROP DATABASE {name}")
        raise
    with patch.object(connection, "get_connection", side_effect=lambda: _connect(name)):
        try:
            yield conn
        finally:
            conn.close()
            admin.cursor().execute(f"DROP DATABASE {name}")
            admin.close()


def _setup(name):
    conn = _connect(name)
    cur = conn.cursor()
    for ddl in _TABLE_DEFINITIONS.values():
        cur.execute(ddl)
    cur.execute("ALTER TABLE researchers ADD COLUMN openalex_author_id VARCHAR(64) DEFAULT NULL")
    cur.execute("ALTER TABLE researchers ADD COLUMN has_top5_pub BOOLEAN NOT NULL DEFAULT FALSE")
    # The indexes create_tables' migrations add (and /api/ready requires).
    cur.execute("ALTER TABLE papers ADD FULLTEXT INDEX ft_title_abstract (title, abstract)")
    cur.execute("ALTER TABLE researchers ADD FULLTEXT INDEX ft_name (first_name, last_name)")
    cur.executemany(
        "INSERT INTO researchers (id, first_name, last_name, hidden) VALUES (%s, %s, %s, %s)",
        PEOPLE,
    )
    for pid, title, abstract, created, authors, coauthors, etype, status, venue in PAPERS:
        cur.execute(
            "INSERT INTO papers (id, title, abstract, status, venue, title_hash) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (pid, title, abstract, status, venue, f"h{pid}"),
        )
        cur.executemany(
            "INSERT INTO authorship (researcher_id, publication_id, author_order) VALUES (%s, %s, %s)",
            [(rid, pid, i) for i, rid in enumerate(authors, 1)],
        )
        cur.executemany(
            "INSERT INTO openalex_coauthors (paper_id, display_name) VALUES (%s, %s)",
            [(pid, n) for n in coauthors],
        )
        old_status = "working_paper" if etype == "status_change" else None
        cur.execute(
            "INSERT INTO feed_events (id, paper_id, event_type, old_status, new_status, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (pid, pid, etype, old_status, status if etype == "status_change" else None, f"{created} 12:00:00"),
        )
    cur.execute("INSERT INTO jel_codes (code, name) VALUES ('O', 'Economic Development'), ('J', 'Labor')")
    cur.execute("INSERT INTO researcher_jel_codes (researcher_id, jel_code, classified_at) VALUES (9, 'O', NOW())")
    conn.commit()
    return conn


def ids(query, **filters):
    rows, total = papers.search_feed_events(search=query, limit=100, **filters)
    found = [r["paper_id"] for r in rows]
    assert total == len(found)
    return found


# ---------------------------------------------------------------------------
# What a query matches
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("query", "expected"), [
    # Every word is required, in the title or the abstract, in any order.
    ("Healthcare workers and life satisfaction", {6, 7}),
    ("Healthcare satisfaction", {6, 7}),
    ("  Healthcare   satisfaction  ", {6, 7}),
    ("healthcare unrelatedword", set()),
    # Words match by prefix: "wage" finds "wages"; numbers match exactly.
    ("wage", {12, 15, 18}),
    ("100%", {9}),
    ("sector_A", {9}),
    # Words the index cannot hold match whole title words.
    ("FX banks", {8}),
    ("AI adoption", {13}),          # not "AIDS"
    ("AI", {13}),
    # Stopwords are dropped beside other words, kept alone.
    ("the pandemic", {6}),
    # Hyphenated words: every part that the index holds.
    ("difference-in-differences", {15}),
    ("nonexistent phrase", set()),
])
def test_text_matches(db, query, expected):
    assert set(ids(query)) == expected


def test_abstracts_are_searched(db):
    assert ids("colonial origins") == [11]


@pytest.mark.parametrize(("query", "expected"), [
    ("Acemoglu", {11}),
    ("acemoglu institutions", {11}),          # a name and a title word
    ("acemoglu automation", set()),
    ("Restrepo", {12}),                       # OpenAlex co-author
    ("restrepo wages", {12}),
    ("Jean-Pierre", {12}),
    ("pierre dupont", {12}),
    ("Xu", {15}),                             # two-letter name: no index
    ("muller", {17}),                         # accents ignored
    ("MÜLLER", {17}),
    ("Ghostly", set()),                       # hidden researchers are not names
])
def test_author_and_coauthor_names_match(db, query, expected):
    assert set(ids(query)) == expected


@pytest.mark.parametrize("query", ["Thomas Rieger", "thomas rieger", "Rieger Thomas"])
def test_full_name_lists_that_authors_papers_first(db, query):
    found = ids(query)
    assert found[0] == 4           # by Thomas Rieger
    assert set(found) == {4, 3}    # Thomas Riegert has words starting with both


def test_surname_ranks_whole_word_then_prefix_then_chronology(db):
    # Rieger (whole word) > Riegert (prefix) > a title word; "Krieger" is
    # not a name starting with "rieger" and stays out.
    assert ids("Rieger") == [4, 3, 2]


def test_topic_search_stays_chronological(db):
    # "household" also starts a word of paper 5's title; nobody is named so.
    assert ids("house") == [5]
    assert ids("growth institutions") == [11]
    found = ids("and")  # not an InnoDB stopword: titles and abstracts
    assert found == sorted(found) and {7, 8} < set(found)


def test_stopword_only_query_matches_whole_title_words(db):
    # "the" alone: titles with the word "the", not names such as Theo.
    assert ids("the") == [6]


def test_without_search_feed_is_chronological(db):
    found = ids(None)  # lower ids are newer in PAPERS
    assert found == sorted(found) and len(found) == len(PAPERS)


# ---------------------------------------------------------------------------
# Combining with filters
# ---------------------------------------------------------------------------

def test_search_combines_with_event_type_and_status(db):
    assert set(ids("wage")) == {12, 15, 18}
    assert ids("wage", event_type="status_change") == [12, 18]
    assert ids("wage", event_type="new_paper", status_list=["working_paper"]) == [15]
    assert ids("wage", event_type="status_change", status_list=["published"]) == []


def test_search_combines_with_presets(db):
    assert ids("acemoglu", preset="top5_journals") == [11]
    assert ids("automation", preset="top5_and_field",
               event_type="status_change") == [12]
    assert ids("pension", preset="top5_journals") == []
    # The default view: Econometrica and the Journal of Public Economics are
    # both in the RePEc Top 50.
    assert ids("wage", preset="repec_top50", event_type="status_change") == [12, 18]


def test_search_combines_with_a_journal(db):
    # The journal a card names, however its venue is written.
    assert ids("wage", journal="The Journal of Public Economics, vol. 230") == [18]
    assert ids("wage", journal="ECONOMETRICA (forthcoming)") == [12]
    assert ids("wage", journal="Journal of Public Economics: Insights") == []
    assert ids("institutions", journal="Econometrica") == []


@pytest.mark.parametrize("venue", [
    "İzleme Dergisi",
    "İktisat İşletme ve Finans",
    "Économie et Statistique, n° 510",
    "The Journal of Finance, vol. 79(2), April 2024",
    "Brookings Papers on Economic Activity, Spring 2024",
    "Journal of Human Resources (conditionally accepted)",
    # Abbreviations the journal filter groups with the full name.
    "JOLE",
    "AEJ: Macro",
    "Forthcoming, J. Finance",
    "Review of Financial Studies (RFS), 2024",
    "AER P&P",
])
def test_journal_key_sql_matches_python(db, venue):
    from backend.database.top_presets import journal_key, journal_key_sql

    expression, params = journal_key_sql("v.venue")
    cur = db.cursor()
    cur.execute(f"SELECT {expression} FROM (SELECT %s AS venue) v", [*params, venue])
    assert cur.fetchone()[0] == journal_key(venue)


@pytest.mark.parametrize(("journal", "venue", "wanted"), [
    ("Review of Economic Dynamics", "RED", True),
    ("Review of Economic Dynamics", "Red", False),
    ("Review of Economic Dynamics", "Review of Economic Dynamics", True),
    ("Theoretical Economics", "Forthcoming, TE", True),
    ("Theoretical Economics", "Te", False),
    ("Journal of Econometrics", "JoE", True),
    ("Journal of Econometrics", "Joe", False),
    ("Red", "Red", True),
    ("Red", "RED", False),
])
def test_short_abbreviations_match_only_in_capitals_in_mysql(db, journal, venue, wanted):
    from backend.database.search_helpers import journal_equals_clause

    clause, params = journal_equals_clause("v.venue", journal)
    cur = db.cursor()
    cur.execute(f"SELECT {clause} FROM (SELECT %s AS venue) v", [*params, venue])
    assert bool(cur.fetchone()[0]) is wanted


def test_search_combines_with_researcher_jel_and_dates(db):
    from datetime import datetime

    assert ids("wages", researcher_ids=[8]) == [12]
    assert ids("wages", researcher_ids=[10]) == [15]
    assert ids("institutions", jel_code="O") == [11]
    assert ids("institutions", jel_code="J") == []
    assert ids("wage", since=datetime(2026, 11, 5)) == [12, 15]
    assert ids("wage", until=datetime(2026, 11, 5)) == [18]


def test_search_combines_with_following(db):
    assert ids("wage", followed_ids=[10]) == [15]


def test_pagination_keeps_total(db):
    rows, total = papers.search_feed_events(search="healthcare satisfaction", limit=1, offset=1)
    assert total == 2 and [r["paper_id"] for r in rows] == [7]


# ---------------------------------------------------------------------------
# Hostile input
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("query", [
    "'; DROP TABLE papers; --",
    "\" OR 1=1 --",
    "\\",
    "%_%",
    "***",
    "+ - ~ < > ( ) @ \"",
    "wage* -wage",
    "') AGAINST ('x",
    "%s %s",
    "😀",
    "\u0000",
])
def test_hostile_queries_match_literally_and_never_fail(db, query):
    found = ids(query)
    assert len(found) <= len(PAPERS)
    # Still all there.
    assert papers.search_feed_events(limit=100)[1] == len(PAPERS)


def test_operators_are_not_boolean_syntax(db):
    # "-satisfaction" does not exclude it: both words are required.
    assert set(ids("+Healthcare -satisfaction")) == {6, 7}
    assert set(ids("wage* -wage")) == {12, 15, 18}


def test_symbol_only_query_matches_nothing(db):
    assert ids("***") == []
    assert ids("%_%") == []
