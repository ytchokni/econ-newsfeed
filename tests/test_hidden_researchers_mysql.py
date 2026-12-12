"""Hidden researchers (#340) against a real MySQL: kept, but shown nowhere.

repair_null_surnames hides placeholder and non-person records ("Null de
Frahan", "29 Others") instead of deleting them. Their papers and feed events
stay; the records themselves must not appear in author lists, the directory,
detail pages, search, filter options, follows, the digest or name matching.

Runs when TEST_MYSQL_HOST is set (CI starts a mysql:8.0.40 service); locally:

    docker run -d --rm --name econ-sql-test -e MYSQL_ROOT_PASSWORD=test \\
        -p 3307:3306 mysql:8.0.40
    TEST_MYSQL_HOST=127.0.0.1 TEST_MYSQL_PORT=3307 poetry run pytest tests/test_hidden_researchers_mysql.py
"""
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from backend.database import connection, papers, researchers, sitemap, users
from backend.database import researcher_index
from backend.database.schema import _TABLE_DEFINITIONS

HOST = os.environ.get("TEST_MYSQL_HOST")


def _connect(database=None):
    import mysql.connector

    params = dict(
        host=HOST, port=int(os.environ.get("TEST_MYSQL_PORT", "3306")),
        user=os.environ.get("TEST_MYSQL_USER", "root"),
        password=os.environ.get("TEST_MYSQL_PASSWORD", "test"),
    )
    if database:
        params["database"] = database
    for _ in range(30):  # the service may still be starting
        try:
            return mysql.connector.connect(**params)
        except mysql.connector.Error:
            time.sleep(2)
    pytest.fail("could not reach TEST_MYSQL_HOST")


@pytest.fixture
def db():
    if not HOST:
        pytest.skip("TEST_MYSQL_HOST not set")
    name = f"hidden_{uuid.uuid4().hex[:8]}"
    admin = _connect()
    admin.cursor().execute(f"CREATE DATABASE {name}")
    conn = _connect(name)
    cur = conn.cursor()
    for ddl in _TABLE_DEFINITIONS.values():
        cur.execute(ddl)
    cur.execute("ALTER TABLE researchers ADD COLUMN openalex_author_id VARCHAR(64) DEFAULT NULL")
    cur.execute("ALTER TABLE researchers ADD COLUMN has_top5_pub BOOLEAN NOT NULL DEFAULT FALSE")
    cur.execute("INSERT INTO researchers (first_name, last_name) VALUES ('Jane', 'Frahan')")
    jane = cur.lastrowid
    cur.execute("INSERT INTO researchers (first_name, last_name, hidden) VALUES ('Null', 'Frahan', TRUE)")
    ghost = cur.lastrowid
    cur.execute("INSERT INTO researcher_urls (researcher_id, page_type, url) "
                "VALUES (%s, 'HOME', 'https://jane.example/')", (jane,))
    cur.execute("INSERT INTO papers (title, source_url) VALUES ('Joint paper', 'https://jane.example/')")
    paper = cur.lastrowid
    cur.executemany("INSERT INTO authorship (researcher_id, publication_id, author_order) VALUES (%s, %s, %s)",
                    [(jane, paper, 1), (ghost, paper, 2)])
    cur.execute("INSERT INTO feed_events (paper_id, event_type) VALUES (%s, 'new_paper')", (paper,))
    conn.commit()
    with patch.object(connection, "get_connection", side_effect=lambda: _connect(name)):
        try:
            yield {"jane": jane, "ghost": ghost, "paper": paper}
        finally:
            conn.close()
            admin.cursor().execute(f"DROP DATABASE {name}")
            admin.close()


def test_hidden_researcher_is_left_out_of_author_lists_and_pages(db):
    jane, ghost, paper = db["jane"], db["ghost"], db["paper"]
    authors = papers.get_authors_for_papers([paper])[paper]
    assert [a["id"] for a in authors] == [jane]
    assert researchers.get_researcher_detail(ghost) is None
    assert researchers.get_researcher_detail(jane)["id"] == jane
    assert users.researcher_exists(ghost) is False  # cannot be followed
    assert researchers.search_researcher_options(researcher_ids=[jane, ghost]) == [
        {"id": jane, "name": "Jane Frahan", "affiliation": None}]
    index_ids = {r["id"] for r in connection.fetch_all(researcher_index.INDEX_SQL)}
    assert ghost not in index_ids and jane in index_ids
    assert [r["id"] for r in sitemap.get_sitemap_researchers(0, 10)] == [jane]
    listed, total = researchers.search_researchers(limit=10, offset=0)
    assert ghost not in {r["id"] for r in listed}


def test_hidden_researcher_events_stay_but_not_under_their_name(db):
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    rows = users.get_feed_events_for_researchers([db["jane"], db["ghost"]], since)
    assert {r["researcher_id"] for r in rows} == {db["jane"]}
    assert connection.fetch_one("SELECT COUNT(*) AS n FROM feed_events")["n"] == 1


def test_bylines_never_match_a_hidden_record(db):
    # "N." would match "Null" by initial if the hidden record were a candidate.
    with patch.object(researchers, "_ask_disambiguation", return_value=None):
        rid = researchers.get_researcher_id("N.", "Frahan")
    assert rid not in (db["ghost"], db["jane"])
    assert researchers.get_researcher_id("Jane", "Frahan") == db["jane"]
