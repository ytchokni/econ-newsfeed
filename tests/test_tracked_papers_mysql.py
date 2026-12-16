"""Tracked papers against a real MySQL server: queries, digest recipients, merges.

Runs when TEST_MYSQL_HOST is set (CI starts a mysql:8.0.40 service); see
tests/test_email_login_mysql.py for running it locally.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest

from backend.database.bib_import import BibMatch
from backend.database.papers import compute_title_hash
from backend.database.schema import _TABLE_DEFINITIONS
from tests.test_email_login_mysql import HOST, _admin_connection, _server_params

NOW = datetime(2026, 12, 14, 12, 0, 0)


@pytest.fixture
def db(monkeypatch):
    if not HOST:
        pytest.skip("TEST_MYSQL_HOST not set")
    from mysql.connector.pooling import MySQLConnectionPool
    import backend.database.connection as connection

    name = f"tracked_{uuid.uuid4().hex[:8]}"
    admin = _admin_connection()
    cur = admin.cursor()
    cur.execute(f"CREATE DATABASE {name} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    cur.execute(f"USE {name}")
    for ddl in _TABLE_DEFINITIONS.values():
        cur.execute(ddl)
    cur.execute("INSERT INTO researchers (id, first_name, last_name, position) VALUES "
                "(1, 'Ana', 'Lee', 'Professor'), (2, 'Bo', 'Kim', 'Professor')")
    cur.execute("INSERT INTO users (id, google_id, email) VALUES "
                "(1, 'g1', 'one@example.com'), (2, 'g2', 'two@example.com'), (3, 'g3', 'three@example.com')")
    cur.execute("INSERT INTO user_notification_prefs (user_id, digest_enabled) VALUES "
                "(1, TRUE), (2, TRUE), (3, FALSE)")
    for pid, title, title_hash in (
        (10, "Firms and Workers in Space", "h10"),
        (11, "Firms and workers in space", "h11"),
        # Ids 10 and 11 normalize alike (the unique title_hash needs stand-ins); 12 has its real hash.
        (12, "Another Paper on Trade", compute_title_hash("Another Paper on Trade")),
    ):
        cur.execute(
            "INSERT INTO papers (id, title, title_hash, status, venue, year, doi, discovered_at) "
            "VALUES (%s, %s, %s, 'working_paper', NULL, '2026', '10.1/x' , %s)",
            (pid, title, title_hash, NOW - timedelta(days=30 - pid)),
        )
        cur.execute("INSERT INTO authorship (researcher_id, publication_id, author_order) "
                    "VALUES (1, %s, 1), (2, %s, 2)", (pid, pid))
    cur.execute("UPDATE papers SET doi = NULL WHERE id = 12")
    admin.commit()
    admin.autocommit = True  # the tests' own writes are visible to the pool at once

    pool = MySQLConnectionPool(
        pool_name=f"tp_{uuid.uuid4().hex[:8]}", pool_size=3,
        database=name, charset="utf8mb4", collation="utf8mb4_unicode_ci", **_server_params(),
    )
    monkeypatch.setattr(connection, "_pool", pool)
    try:
        yield cur
    finally:
        try:
            pool._remove_connections()
        except Exception:
            pass
        cur.execute(f"DROP DATABASE {name}")
        admin.close()


def test_track_untrack_and_list_current_state(db):
    from backend.database import tracked_papers as tp

    assert tp.paper_exists(12) and not tp.paper_exists(999)
    assert tp.track_paper(1, 12) and tp.track_paper(1, 12)  # idempotent
    assert tp.track_paper(1, 10)
    assert set(tp.get_tracked_paper_ids(1)) == {10, 12}
    rows = tp.get_tracked_papers(1)
    assert {r["id"] for r in rows} == {10, 12}
    assert set(rows[0]) == {"id", "title", "status", "venue", "year", "doi",
                            "draft_url", "draft_url_status"}
    tp.untrack_paper(1, 12)
    tp.untrack_paper(1, 12)
    assert tp.get_tracked_paper_ids(1) == [10]


def test_limit(db, monkeypatch):
    from backend.database import tracked_papers as tp

    monkeypatch.setattr(tp, "TRACKED_PAPERS_MAX", 1)
    assert tp.track_paper(1, 10)
    assert not tp.track_paper(1, 12)
    assert tp.track_paper(1, 10)  # already tracked: still fine
    assert tp.get_tracked_paper_ids(1) == [10]


def test_digest_recipients_include_users_who_only_track_papers(db):
    from backend.database import tracked_papers as tp
    from backend.database.users import add_follow, get_digest_recipients

    add_follow(1, 1)
    tp.track_paper(2, 12)
    tp.track_paper(3, 12)  # digest off
    recipients = {r["id"]: r for r in get_digest_recipients()}
    assert set(recipients) == {1, 2}
    assert recipients[1]["researcher_ids"] == [1] and recipients[1]["paper_ids"] == []
    assert recipients[2]["researcher_ids"] == [] and recipients[2]["paper_ids"] == [12]


def test_updates_since_tracking_and_not_yet_delivered(db):
    from backend.database import tracked_papers as tp
    from backend.database.users import record_digest_delivery

    db.execute("INSERT INTO user_tracked_papers (user_id, paper_id, created_at) VALUES (1, 12, %s)",
               (NOW - timedelta(days=3),))
    events = [
        # Before the user tracked the paper: left out.
        (1, "status_change", NOW - timedelta(days=5)),
        (2, "status_change", NOW - timedelta(days=1)),
        (3, "title_change", NOW - timedelta(days=1)),
        (4, "new_paper", NOW - timedelta(days=1)),
    ]
    for eid, etype, at in events:
        db.execute(
            "INSERT INTO feed_events (id, paper_id, event_type, old_status, new_status, created_at, recorded_at) "
            "VALUES (%s, 12, %s, 'working_paper', 'revise_and_resubmit', %s, %s)",
            (eid, etype, at, at),
        )
    db.execute("INSERT INTO paper_links (paper_id, url, link_type, discovered_at) VALUES "
               "(12, 'https://ssrn.com/abstract=1', 'ssrn', %s), (12, 'https://x.org/old.pdf', 'pdf', %s)",
               (NOW - timedelta(days=1), NOW - timedelta(days=6)))

    since = NOW - timedelta(days=7)
    found, links = tp.get_tracked_paper_updates(1, since, links_since=since)
    assert sorted(e["event_id"] for e in found) == [2, 3]
    assert [link["link_type"] for link in links] == ["ssrn"]
    assert "created_at" not in found[0]

    record_digest_delivery(1, [2], NOW)
    found, _ = tp.get_tracked_paper_updates(1, since, links_since=since)
    assert [e["event_id"] for e in found] == [3]
    # Another user's updates are their own.
    assert tp.get_tracked_paper_updates(2, since, links_since=since) == ([], [])


def test_merge_carries_tracking_to_the_surviving_paper(db):
    from backend.database import tracked_papers as tp
    from backend.enrichment.paper_merge import merge_paper_group

    tp.track_paper(1, 11)           # only the duplicate
    tp.track_paper(2, 10)           # both copies
    tp.track_paper(2, 11)
    assert merge_paper_group([10, 11])
    assert not tp.paper_exists(11)
    assert tp.get_tracked_paper_ids(1) == [10]
    assert tp.get_tracked_paper_ids(2) == [10]


def test_deleting_a_paper_or_user_removes_tracking(db):
    from backend.database import tracked_papers as tp

    tp.track_paper(1, 12)
    tp.track_paper(2, 12)
    db.execute("DELETE FROM users WHERE id = 1")
    db.execute("SELECT COUNT(*) FROM user_tracked_papers WHERE user_id = 1")
    assert db.fetchone()[0] == 0
    db.execute("DELETE FROM papers WHERE id = 12")
    assert tp.get_tracked_paper_ids(2) == []


def _with_fulltext(db):
    db.execute("SELECT COUNT(*) FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
               "AND TABLE_NAME = 'papers' AND INDEX_NAME = 'ft_title_abstract'")
    if not db.fetchone()[0]:
        db.execute("ALTER TABLE papers ADD FULLTEXT INDEX ft_title_abstract (title, abstract)")


def test_bib_entries_match_by_doi_title_and_similar_title_with_authors(db):
    from backend.bibtex import BibEntry
    from backend.database.bib_import import match_bib_entries

    _with_fulltext(db)
    entries = [
        BibEntry("a", "article", "Firms and workers in space", ["Lee"], doi="10.1/x"),
        BibEntry("b", "misc", "Another paper on trade!"),
        # Close title, but nobody of ours wrote it: not the same paper.
        BibEntry("c", "misc", "Another Paper on Trade Revisited", ["Nobody"]),
        # Close title by the same author: a retitled version.
        BibEntry("d", "misc", "Another Paper on Trade Revisited", ["Kim"]),
        # No authors to check: only a same-paper title counts.
        BibEntry("e", "misc", "Another Paper on Trade Revisited"),
        BibEntry("f", "misc", "A Paper We Do Not Have"),
    ]
    assert match_bib_entries(entries) == [
        BibMatch(10, "doi"),
        # Four words and no authors to check: matched, but not ticked for the user.
        BibMatch(12, "title", review=True),
        BibMatch(), BibMatch(12, "similar_title"), BibMatch(), BibMatch(),
    ]


def _add_paper(db, pid, title, researcher_ids=(), openalex=()):
    db.execute("INSERT INTO papers (id, title, title_hash, status, year) VALUES (%s, %s, %s, 'working_paper', '2026')",
               (pid, title, compute_title_hash(title)))
    for order, rid in enumerate(researcher_ids, 1):
        db.execute("INSERT INTO authorship (researcher_id, publication_id, author_order) VALUES (%s, %s, %s)",
                   (rid, pid, order))
    for name in openalex:
        db.execute("INSERT INTO openalex_coauthors (paper_id, display_name) VALUES (%s, %s)", (pid, name))


def test_exact_titles_need_a_shared_author_and_generic_ones_are_not_ticked(db):
    from backend.bibtex import BibEntry
    from backend.database.bib_import import match_bib_entries

    _with_fulltext(db)
    _add_paper(db, 13, "Introduction", [1])
    _add_paper(db, 14, "Essays in Macroeconomics", [2])
    entries = [
        BibEntry("a", "incollection", "Introduction", ["Nobody", "Else"]),
        BibEntry("b", "phdthesis", "Essays in Macroeconomics", ["Someone"]),
        BibEntry("c", "incollection", "Introduction", ["Lee"]),
        BibEntry("d", "incollection", "Introduction"),
        BibEntry("e", "phdthesis", "Essays in macroeconomics"),
    ]
    assert match_bib_entries(entries) == [
        BibMatch(), BibMatch(), BibMatch(13, "title"),
        BibMatch(13, "title", review=True), BibMatch(14, "title", review=True),
    ]


def test_particles_and_openalex_first_names_do_not_make_authors_overlap(db):
    from backend.bibtex import BibEntry
    from backend.database.bib_import import match_bib_entries

    _with_fulltext(db)
    db.execute("INSERT INTO researchers (id, first_name, last_name, position) VALUES (3, 'Jan', 'van der Berg', 'Professor')")
    title = "Monetary Policy and Housing Markets in the Euro Area"
    _add_paper(db, 15, title, [3], openalex=["James Smith", "Maria de la Cruz"])
    entries = [
        # "van" and "James" used to count as shared names.
        BibEntry("a", "article", title, ["van Leeuwen", "James"]),
        BibEntry("b", "article", title, ["Van Der Berg"]),   # the researcher's surname
        BibEntry("c", "article", title, ["Smith, John"]),    # an OpenAlex co-author's last name
        BibEntry("d", "article", title, ["De La Cruz"]),
        BibEntry("e", "article", title, ["Maria"]),          # an OpenAlex first name: no
    ]
    assert [m.paper_id for m in match_bib_entries(entries)] == [None, 15, 15, 15, None]


def test_similar_title_lookups_stop_at_the_limit_and_the_deadline(db, monkeypatch):
    import time

    from backend.bibtex import BibEntry
    from backend.database import bib_import

    _with_fulltext(db)
    entries = [BibEntry(str(i), "misc", f"A Paper We Do Not Have Number {i}") for i in range(4)]
    monkeypatch.setattr(bib_import, "MAX_SIMILAR_LOOKUPS", 2)
    assert [m.how for m in bib_import.match_bib_entries(entries)] == [None, None, "not_checked", "not_checked"]
    monkeypatch.setattr(bib_import, "MAX_SIMILAR_LOOKUPS", 100)
    past = time.monotonic() - 1
    assert {m.how for m in bib_import.match_bib_entries(entries, deadline=past)} == {"not_checked"}


def test_track_papers_in_bulk(db, monkeypatch):
    from backend.database import tracked_papers as tp

    assert tp.track_papers(1, [12, 10, 999, 12]) == {
        "tracked": [12, 10], "already_tracked": 0, "over_limit": 0, "not_found": 1}
    assert tp.track_papers(1, [10, 11]) == {
        "tracked": [11], "already_tracked": 1, "over_limit": 0, "not_found": 0}
    assert set(tp.get_tracked_paper_ids(1)) == {10, 11, 12}
    monkeypatch.setattr(tp, "TRACKED_PAPERS_MAX", 2)
    tp.track_paper(2, 10)
    assert tp.track_papers(2, [11, 12]) == {
        "tracked": [11], "already_tracked": 0, "over_limit": 1, "not_found": 0}
    assert tp.track_papers(2, []) == {"tracked": [], "already_tracked": 0, "over_limit": 0, "not_found": 0}
