"""Page history against a real MySQL server: the v3 snapshot guard, pruning
and the snapshot archive.

Runs when TEST_MYSQL_HOST is set (CI starts a mysql:8.0.40 service); see
tests/test_save_text_mysql.py for running it locally.
"""
import os
import re
import time
import uuid
import zlib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from backend.database.schema import _TABLE_DEFINITIONS, _ensure_snapshot_guard
from backend.pipeline import page_history
from backend.pipeline.html_fetcher import HTMLFetcher

HOST = os.environ.get("TEST_MYSQL_HOST")
URL = "https://example.org/research"


def _without_foreign_keys(name: str) -> str:
    return re.sub(r",\s*FOREIGN KEY[^,]*?ON DELETE CASCADE", "", _TABLE_DEFINITIONS[name])


@pytest.fixture
def db():
    if not HOST:
        pytest.skip("TEST_MYSQL_HOST not set")
    import mysql.connector

    conn = None
    for _ in range(30):
        try:
            conn = mysql.connector.connect(
                host=HOST, port=int(os.environ.get("TEST_MYSQL_PORT", "3306")),
                user=os.environ.get("TEST_MYSQL_USER", "root"),
                password=os.environ.get("TEST_MYSQL_PASSWORD", "test"),
            )
            break
        except mysql.connector.Error:
            time.sleep(2)
    if conn is None:
        pytest.fail("could not reach TEST_MYSQL_HOST")
    name = f"page_history_{uuid.uuid4().hex[:8]}"
    cur = conn.cursor()
    cur.execute(f"CREATE DATABASE {name}")
    cur.execute(f"USE {name}")
    cur.execute("CREATE TABLE researcher_urls (id INT PRIMARY KEY, url VARCHAR(2048)) "
                "DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci")
    cur.execute("CREATE TABLE papers (id INT PRIMARY KEY, source_url VARCHAR(2048), venue TEXT) "
                "DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci")
    for table in ("html_snapshots", "html_content", "feed_events"):
        cur.execute(_without_foreign_keys(table))
    cur.execute("ALTER TABLE html_content ADD COLUMN raw_html MEDIUMTEXT")  # added by a migration
    cur.execute("INSERT INTO researcher_urls VALUES (1, %s)", (URL,))
    cur.execute("INSERT INTO papers VALUES (1, %s, NULL)", (URL,))
    _ensure_snapshot_guard(cur)
    conn.commit()
    try:
        yield conn
    finally:
        cur.execute(f"DROP DATABASE {name}")
        conn.close()


def _snapshot(db, text_hash, snapshot_at):
    cur = db.cursor()
    cur.execute("INSERT INTO html_snapshots (url_id, text_content_hash, raw_html_hash, raw_html_compressed,"
                " text_compressed, snapshot_at) VALUES (1, %s, 'x', '', %s, %s)",
                (text_hash, zlib.compress(text_hash.encode()), snapshot_at))
    db.commit()
    cur.close()


def _new_paper(db, first_seen_baseline):
    cur = db.cursor()
    try:
        cur.execute("INSERT INTO feed_events (paper_id, event_type, event_source_url, first_seen_baseline)"
                    " VALUES (1, 'new_paper', %s, %s)", (URL, first_seen_baseline))
        db.commit()
    finally:
        cur.close()


def test_guard_needs_two_snapshots_unless_the_event_is_dated_from_the_first_seen_version(db):
    import mysql.connector

    with pytest.raises(mysql.connector.Error, match="lacks baseline"):
        _new_paper(db, True)                     # no history at all
    _snapshot(db, "v1", datetime(2026, 11, 1))
    with pytest.raises(mysql.connector.Error, match="lacks baseline"):
        _new_paper(db, False)                    # ordinary path: one snapshot is not enough
    _new_paper(db, True)                         # first-seen baseline: one is
    _snapshot(db, "v2", datetime(2026, 11, 2))
    _new_paper(db, False)


def test_guard_replaces_the_v2_trigger(db):
    cur = db.cursor()
    cur.execute("SELECT TRIGGER_NAME FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE()")
    assert [r[0] for r in cur.fetchall()] == ["trg_feed_events_snapshot_guard_v3"]


@contextmanager
def _db_helpers(db):
    """Route the backend's connection helpers to the test connection."""
    @contextmanager
    def connection():
        yield db

    def fetch_one(query, params=None):
        cur = db.cursor(dictionary=True, buffered=True)
        cur.execute(query, params)
        row = cur.fetchone()
        cur.close()
        return row

    def fetch_all(query, params=None):
        cur = db.cursor(dictionary=True)
        cur.execute(query, params)
        rows = cur.fetchall()
        cur.close()
        return rows

    def execute(query, params=None):
        cur = db.cursor()
        cur.execute(query, params)
        db.commit()
        cur.close()

    with patch("backend.pipeline.page_history.get_connection", connection), \
         patch("backend.pipeline.page_history.fetch_all", fetch_all), \
         patch("backend.pipeline.html_fetcher.fetch_one", fetch_one), \
         patch("backend.pipeline.html_fetcher.execute_query", execute):
        yield


def test_prune_keeps_the_newest_two_and_the_last_month(db):
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    for days, name in ((200, "a"), (120, "b"), (90, "c"), (60, "d"), (40, "e")):
        _snapshot(db, name, (now - timedelta(days=days)).replace(tzinfo=None))
    with _db_helpers(db):
        assert page_history.prune_page_history(1, now=now) == 3
        assert [v.text for v in page_history.load_versions(1)] == [" d ", " e "]
        _snapshot(db, "f", (now - timedelta(days=5)).replace(tzinfo=None))
        _snapshot(db, "g", (now - timedelta(days=2)).replace(tzinfo=None))
        # d is older than a month and not among the newest two (f, g); e is too.
        assert page_history.prune_page_history(1, now=now) == 2
        assert page_history.prune_page_history(1, now=now) == 0


def test_archive_then_first_extraction_history(db):
    cur = db.cursor()
    cur.execute("INSERT INTO html_content (url_id, researcher_id, content, content_hash, timestamp,"
                " content_changed_at) VALUES (1, 1, 'Trade and Wages. Housing Booms. Firm Dynamics.',"
                " 'h1', '2026-11-20 00:00:00', '2026-11-01 00:00:00')")
    db.commit()
    with _db_helpers(db):
        HTMLFetcher.archive_snapshot(1)
        HTMLFetcher.archive_snapshot(1)  # INSERT IGNORE: one row per version
        history = page_history.first_extraction_history(
            1, "Trade and Wages. Housing Booms. Firm Dynamics. Climate Risk.",
            datetime(2026, 11, 25), datetime(2026, 12, 1))
        late = history.late_titles(["Trade and Wages", "Housing Booms", "Firm Dynamics", "Climate Risk"])
        assert HTMLFetcher.get_previous_text(1, "h1") == "Trade and Wages. Housing Booms. Firm Dynamics."
    cur.execute("SELECT COUNT(*), MAX(first_seen_at), MAX(snapshot_at), MAX(OCTET_LENGTH(raw_html_compressed))"
                " FROM html_snapshots")
    assert cur.fetchone() == (1, datetime(2026, 11, 1), datetime(2026, 11, 20), 0)
    assert set(late.dates) == {"climate risk"}
    assert late.appeared_at("Climate Risk", None) == datetime(2026, 11, 25, tzinfo=timezone.utc)
