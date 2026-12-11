"""opt_out_researcher against a real MySQL: no plaintext name or page address survives.

The privacy policy promises that after an objection only one-way hashes of the
researcher's name and page addresses are kept. This builds the production
schema, fills every table that held the person's name or URLs, opts them out,
and then searches every text column of every table for them.

Runs when TEST_MYSQL_HOST is set (CI starts a mysql:8.0.40 service); locally:

    docker run -d --rm --name econ-sql-test -e MYSQL_ROOT_PASSWORD=test \\
        -p 3307:3306 mysql:8.0.40
    TEST_MYSQL_HOST=127.0.0.1 TEST_MYSQL_PORT=3307 poetry run pytest tests/test_optout_mysql.py
"""
import json
import os
import time
import uuid
from unittest.mock import patch

import pytest

from backend import optout
from backend.database.schema import _TABLE_DEFINITIONS
from backend.discovery.mining_store import ensure_mining_tables, source_key

HOST = os.environ.get("TEST_MYSQL_HOST")

JANE_URLS = ["https://janedoe.example/", "https://janedoe.example/papers"]
JANE_IDEAS = "https://ideas.repec.org/e/pdo999.html"
BOB_URL = "https://bobsmith.example/"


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
    name = f"optout_{uuid.uuid4().hex[:8]}"
    admin = _connect()
    admin.cursor().execute(f"CREATE DATABASE {name}")
    conn = _connect(name)
    cur = conn.cursor()
    for ddl in _TABLE_DEFINITIONS.values():
        cur.execute(ddl)
    cur.execute("ALTER TABLE researchers ADD COLUMN openalex_author_id VARCHAR(64) DEFAULT NULL")
    ensure_mining_tables(cur)
    conn.commit()
    try:
        yield name, conn
    finally:
        conn.close()
        admin.cursor().execute(f"DROP DATABASE {name}")
        admin.close()


def _seed(conn) -> tuple[int, int]:
    cur = conn.cursor()
    cur.execute("INSERT INTO researchers (first_name, last_name, openalex_author_id)"
                " VALUES ('Jane', 'Doe', 'A5000000001')")
    jane = cur.lastrowid
    cur.execute("INSERT INTO researchers (first_name, last_name) VALUES ('Bob', 'Smith')")
    bob = cur.lastrowid
    cur.executemany(
        "INSERT INTO researcher_urls (researcher_id, page_type, url) VALUES (%s, %s, %s)",
        [(jane, "HOME", JANE_URLS[0]), (jane, "PUBLICATIONS", JANE_URLS[1]), (bob, "HOME", BOB_URL)],
    )
    cur.execute("INSERT INTO papers (title, source_url) VALUES ('Solo paper', %s)", (JANE_URLS[1],))
    solo = cur.lastrowid
    cur.execute("INSERT INTO papers (title, source_url) VALUES ('Joint paper', %s)", (JANE_URLS[1],))
    joint = cur.lastrowid
    cur.executemany(
        "INSERT INTO authorship (researcher_id, publication_id, author_order) VALUES (%s, %s, %s)",
        [(jane, solo, 1), (jane, joint, 1), (bob, joint, 2)],
    )
    cur.executemany(
        "INSERT INTO paper_urls (paper_id, url, discovered_at) VALUES (%s, %s, UTC_TIMESTAMP())",
        [(solo, JANE_URLS[1]), (joint, JANE_URLS[1]), (joint, BOB_URL)],
    )
    cur.execute("INSERT INTO paper_snapshots (paper_id, title, source_url, scraped_at)"
                " VALUES (%s, 'Joint paper', %s, UTC_TIMESTAMP())", (joint, JANE_URLS[1]))
    cur.execute("INSERT INTO feed_events (paper_id, event_type, event_source_url)"
                " VALUES (%s, 'new_paper', %s)", (joint, JANE_URLS[1]))
    cur.execute("INSERT INTO llm_usage (called_at, call_type, model, context_url)"
                " VALUES (UTC_TIMESTAMP(), 'publication_extraction', 'm', %s)", (JANE_URLS[0],))

    def candidate(key, rid, name, url, source_url, urls, status="review", evidence=None):
        cur.execute(
            "INSERT INTO site_mining_candidates (candidate_key, researcher_id, name, url, source_url,"
            " source_kind, evidence, status, urls) VALUES (%s, %s, %s, %s, %s, 'cached', %s, %s, %s)",
            (key, rid, name, url, source_url, json.dumps(evidence or {}), status, json.dumps(urls)),
        )

    candidate("1" * 64, jane, "Jane Doe", JANE_URLS[0], JANE_IDEAS,
              [{"url": JANE_URLS[1], "page_type": "PUBLICATIONS"}], status="approved")
    # Unknown-person rows: an alias of her page, her name.
    candidate("2" * 64, None, "J. Doe", "http://www.janedoe.example/papers/", BOB_URL, [])
    candidate("3" * 64, None, "jane  DOE", "https://janedoe-lab.example/", BOB_URL, [])
    # Bundles for someone else listing her page: kept, without her pages.
    candidate("4" * 64, None, "Lab group", "https://lab.example/", BOB_URL,
              [{"url": JANE_URLS[0], "page_type": "HOME"}],
              evidence={"checks": [{"url": "https://lab.example/", "identity": True},
                                   {"url": JANE_URLS[0], "identity": False}]})
    # Other people found on her pages: kept, without her page as source_url.
    candidate("5" * 64, None, "Carol White", "https://carolwhite.example/", JANE_URLS[1], [])
    candidate("6" * 64, bob, "Bob Smith", "https://bobsmith.example/cv", "http://www.janedoe.example/", [])
    candidate("7" * 64, bob, "Bob Smith", "https://bobsmith.example/", "https://econ.example/people",
              [{"url": "https://bobsmith.example/", "page_type": "HOME"},
               {"url": "http://janedoe.example/papers/", "page_type": "PUBLICATIONS"}])
    # Another researcher's candidate proposing her page as its url: deleted.
    candidate("8" * 64, bob, "Bob Smith", "https://www.janedoe.example/", "https://econ.example/people", [])

    def checkpoint(kind, url):
        cur.execute(
            "INSERT INTO site_mining_sources (source_key, kind, url, checked_at, next_check_at)"
            " VALUES (%s, %s, %s, UTC_TIMESTAMP(), UTC_TIMESTAMP())",
            (source_key(kind, url), kind, url),
        )

    checkpoint("cached", JANE_URLS[0])
    checkpoint("repec_author", JANE_IDEAS)
    checkpoint("openalex_orcid", "openalex:A5000000001")
    checkpoint("cached", BOB_URL)
    checkpoint("cached", "https://lab.example/")
    checkpoint("directory", "https://econ.example/people")
    conn.commit()
    return jane, bob


def _text_hits(conn, schema, needles) -> list[tuple[str, str, int]]:
    """(table, column, rows) for every text column containing any needle."""
    cur = conn.cursor()
    cur.execute(
        """SELECT table_name, column_name FROM information_schema.columns
           WHERE table_schema = %s
             AND data_type IN ('char','varchar','text','mediumtext','longtext','json')""",
        (schema,),
    )
    hits = []
    for table, column in cur.fetchall():
        conditions = " OR ".join([f"LOWER(CAST(`{column}` AS CHAR)) LIKE %s"] * len(needles))
        cur.execute(f"SELECT COUNT(*) FROM `{table}` WHERE {conditions}",
                    [f"%{n.lower()}%" for n in needles])
        n = cur.fetchone()[0]
        if n:
            hits.append((table, column, n))
    return hits


def test_opt_out_leaves_no_plaintext_name_or_page_address(db):
    schema, conn = db
    jane, bob = _seed(conn)
    needles = ["Jane", "janedoe.example", "pdo999", "A5000000001"]
    assert _text_hits(conn, schema, needles)  # the search does see the seeded data

    with patch.object(optout, "get_connection", side_effect=lambda: _connect(schema)):
        summary = optout.opt_out_researcher(jane, apply=True)
    assert summary["applied"] and summary["miner_candidates_deleted"] == 4
    assert summary["miner_bundles_trimmed"] == 2 and summary["miner_source_urls_cleared"] == 2
    assert summary["urls_also_tracked_by_others"] == []

    conn.rollback()  # end the fixture connection's snapshot before reading
    assert _text_hits(conn, schema, needles) == []

    cur = conn.cursor()
    # Hashes are kept; the co-author and unrelated data are untouched.
    cur.execute("SELECT COUNT(*) FROM researcher_optout_urls")
    assert cur.fetchone()[0] == 2
    cur.execute("SELECT first_name FROM researchers")
    assert [r[0] for r in cur.fetchall()] == ["Bob"]
    cur.execute("SELECT title FROM papers")
    assert [r[0] for r in cur.fetchall()] == ["Joint paper"]
    cur.execute("SELECT url FROM paper_urls")
    assert [r[0] for r in cur.fetchall()] == [BOB_URL]
    cur.execute("SELECT name, source_url, urls, evidence FROM site_mining_candidates ORDER BY id")
    kept = [(name, src, json.loads(urls), json.loads(ev)) for name, src, urls, ev in cur.fetchall()]
    assert kept == [
        ("Lab group", BOB_URL, [], {"checks": [{"url": "https://lab.example/", "identity": True}]}),
        ("Carol White", "", [], {}),
        ("Bob Smith", "", [], {}),
        ("Bob Smith", "https://econ.example/people",
         [{"url": "https://bobsmith.example/", "page_type": "HOME"}], {}),
    ]
    cur.execute("SELECT url FROM site_mining_sources ORDER BY url")
    assert [r[0] for r in cur.fetchall()] == [BOB_URL, "https://econ.example/people", "https://lab.example/"]


def test_dry_run_lists_her_pages_another_researcher_tracks(db):
    schema, conn = db
    jane, bob = _seed(conn)
    cur = conn.cursor()
    cur.execute("INSERT INTO researcher_urls (researcher_id, page_type, url) VALUES (%s, 'HOME', %s)",
                (bob, "http://www.janedoe.example/papers/"))
    cur.execute("INSERT INTO researcher_urls (researcher_id, page_type, url) VALUES (%s, 'HOME', %s)",
                (bob, "https://janedoe.example/teaching"))
    conn.commit()
    with patch.object(optout, "get_connection", side_effect=lambda: _connect(schema)):
        summary = optout.opt_out_researcher(jane)
    assert not summary["applied"]
    assert summary["urls_also_tracked_by_others"] == [
        {"researcher_id": bob, "url": "http://www.janedoe.example/papers/"},
    ]
