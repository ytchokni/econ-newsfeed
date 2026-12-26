"""A paper's history is not published.

When we found a paper, its earlier statuses and its earlier events stay in the
database for the pipeline and admin views. A feed item gives the day of the
one event it shows; no other public answer carries a date: not the paper and
researcher pages, the Atom feed or the paper sitemap.
"""
import json
import re
import sqlite3
from datetime import datetime
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.api import _build_atom_feed, _format_feed_event


def _row(**overrides):
    row = {
        "event_id": 7, "event_type": "status_change", "paper_id": 3,
        "old_status": "working_paper", "new_status": "revise_and_resubmit",
        "old_title": "An Older Title", "new_title": "Names and Assimilation",
        "created_at": datetime(2026, 3, 20, 12, 0), "title": "Names and Assimilation",
        "year": "2026", "venue": "Econometrica", "source_url": "https://example.com/p",
        "discovered_at": datetime(2025, 1, 2, 3, 4), "status": "revise_and_resubmit",
        "draft_url": None, "draft_url_status": "unchecked", "abstract": None, "doi": None,
        "event_venue": "Econometrica", "event_source_url": "https://example.com/p",
    }
    row.update(overrides)
    return row


def test_feed_item_carries_only_the_current_state():
    item = _format_feed_event(_row(), [])
    for private in ("discovered_at", "created_at", "old_status", "old_title", "new_title"):
        assert private not in item
    assert "2025-01-02" not in str(item)  # when we found the paper
    assert item["event_date"] == "2026-03-20"  # the day, without the time
    assert item["new_status"] == "revise_and_resubmit"
    assert item["event_venue"] == "Econometrica"


@contextmanager
def _scope():
    yield None


@pytest.fixture
def client():
    from backend import api

    with (
        patch("backend.api.create_tables"),
        patch("backend.api.start_scheduler"),
        patch("backend.api.shutdown_scheduler"),
        patch("backend.api.connection_scope", _scope),
        patch("backend.api.get_authors_for_papers", return_value={}),
        patch("backend.api.get_coauthors_for_papers", return_value={}),
        patch("backend.api.get_links_for_papers", return_value={}),
        TestClient(api.app) as c,
    ):
        for cache in (api._publication_detail_cache, api._researcher_detail_cache):
            cache.clear()
        yield c
        for cache in (api._publication_detail_cache, api._researcher_detail_cache):
            cache.clear()


def _assert_no_dates_or_events(payload: dict):
    """No event keys anywhere, and nothing that looks like a day or a time."""
    text = json.dumps(payload)
    assert not re.search(r"\d{4}-\d{2}-\d{2}", text), text
    for key in ("event", "history", "snapshot", "discovered", "created_at", "recorded_at", "old_status"):
        assert key not in text.lower(), key


def test_feed_items_have_the_day_of_their_one_event(client):
    with patch("backend.api.search_feed_events", return_value=([_row()], 1)):
        [item] = client.get("/api/publications").json()["items"]
    assert item["event_date"] == "2026-03-20"
    assert "12:00" not in json.dumps(item) and "2025-01-02" not in json.dumps(item)


@pytest.mark.parametrize("query", ["", "?include_history=true"])
def test_paper_endpoint_has_no_event_dates_or_event_list(client, query):
    # Even if the row carried them, the answer must not.
    row = {**_row(), "id": 3, "openalex_id": "W1"}
    with patch("backend.api.get_paper_detail", return_value=row):
        response = client.get(f"/api/publications/3{query}")
    assert response.status_code == 200
    _assert_no_dates_or_events(response.json())


def test_researcher_endpoint_has_no_event_dates_or_event_list(client):
    person = {"id": 1, "first_name": "Ran", "last_name": "Abramitzky", "position": None,
              "affiliation": None, "description": None}
    with (
        patch("backend.api.get_researcher_detail", return_value=person),
        patch("backend.api.get_urls_for_researchers", return_value={}),
        patch("backend.api.get_pub_counts_for_researchers", return_value={}),
        patch("backend.api.get_fields_for_researchers", return_value={}),
        patch("backend.api.get_jel_codes_for_researcher", return_value=[]),
        patch("backend.api.get_bio_quote_sources", return_value={}),
        patch("backend.api.get_researcher_papers", return_value=[{**_row(), "id": 3}]),
    ):
        response = client.get("/api/researchers/1")
    assert len(response.json()["publications"]) == 1
    _assert_no_dates_or_events(response.json())


def test_atom_entries_have_no_event_time_and_no_earlier_status():
    items = [
        _format_feed_event(_row(), [{"id": 1, "first_name": "Ran", "last_name": "Abramitzky"}]),
        _format_feed_event(_row(event_id=8, event_type="new_paper", old_status=None,
                                new_status="working_paper", created_at=datetime(2026, 3, 1)), []),
    ]
    xml = _build_atom_feed(items, "https://api.example/api/feed.xml")
    assert "2026-03-20" not in xml and "2026-03-01" not in xml and "2025-01-02" not in xml
    assert "→" not in xml and "working paper →" not in xml.lower()
    assert "Revise and resubmit | Econometrica" in xml
    assert "New paper" in xml
    # Every <updated> is the hour the feed was built.
    stamps = set(re.findall(r"<updated>([^<]+)</updated>", xml))
    assert len(stamps) == 1
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:00:00Z", stamps.pop())


def test_paper_sitemap_has_no_lastmod():
    from backend.database import sitemap

    with patch.object(sitemap, "fetch_all", return_value=[{"id": 1, "lastmod": None}]) as fetch:
        rows = sitemap.get_sitemap_papers(0, 10)
    sql = fetch.call_args.args[0]
    assert "discovered_at" not in sql and "feed_events" not in sql
    assert rows == [{"id": 1, "lastmod": None}]


# ---------------------------------------------------------------------------
# One feed item per paper: only its latest event is public. Earlier events
# would show the statuses it had before (an R&R before the acceptance).

_FEED_SCHEMA = """
    CREATE TABLE papers(id INTEGER, title TEXT, year TEXT, venue TEXT, source_url TEXT,
      discovered_at TEXT, status TEXT, draft_url TEXT, abstract TEXT,
      draft_url_status TEXT, doi TEXT);
    CREATE TABLE authorship(publication_id INTEGER, researcher_id INTEGER);
    CREATE TABLE feed_events(id INTEGER, paper_id INTEGER, event_type TEXT,
      old_status TEXT, new_status TEXT, old_title TEXT, new_title TEXT, created_at TEXT,
      event_metadata_captured INTEGER, event_venue TEXT, event_source_url TEXT);
    INSERT INTO papers VALUES
      (1,'Names and Assimilation','2026','Econometrica','https://a.example','2025-01-01','accepted',NULL,NULL,'unchecked',NULL),
      (2,'Trade Shocks','2026',NULL,'https://b.example','2026-11-02','working_paper',NULL,NULL,'unchecked',NULL),
      (3,'Published Later','2025','Journal of Political Economy','https://c.example','2025-01-01','published',NULL,NULL,'unchecked',NULL);
    INSERT INTO authorship VALUES (1,10),(2,10),(3,11);
    INSERT INTO feed_events VALUES
      (1,1,'new_paper',NULL,'working_paper',NULL,NULL,'2026-10-01 10:00:00',1,NULL,'https://a.example'),
      (2,1,'status_change','working_paper','revise_and_resubmit',NULL,NULL,'2026-10-20 10:00:00',1,'Econometrica','https://a.example'),
      (3,1,'title_change',NULL,NULL,'Old Name','Names and Assimilation','2026-11-10 10:00:00',1,NULL,'https://a.example'),
      (4,1,'status_change','revise_and_resubmit','accepted',NULL,NULL,'2026-11-15 10:00:00',1,'Econometrica','https://a.example'),
      (5,2,'new_paper',NULL,'working_paper',NULL,NULL,'2026-11-02 10:00:00',1,NULL,'https://b.example'),
      (6,3,'status_change','working_paper','accepted',NULL,NULL,'2026-09-01 10:00:00',1,'Journal of Political Economy','https://c.example'),
      (7,3,'status_change','accepted','published',NULL,NULL,'2026-12-01 10:00:00',1,'Journal of Political Economy','https://c.example'),
      -- Two events at the same second: the higher id is the latest.
      (8,2,'status_change','working_paper','revise_and_resubmit',NULL,NULL,'2026-11-02 10:00:00',1,NULL,'https://b.example');
"""


@pytest.fixture
def feed_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(_FEED_SCHEMA)

    def fetch_all(sql, params=()):
        return [dict(r) for r in conn.execute(sql.replace("%s", "?"), params)]

    def fetch_one(sql, params=()):
        rows = fetch_all(sql, params)
        return rows[0] if rows else None

    with patch("backend.database.papers.fetch_all", side_effect=fetch_all), \
            patch("backend.database.papers.fetch_one", side_effect=fetch_one):
        yield conn
    conn.close()


def _search(**kw):
    from backend.database.papers import search_feed_events
    return search_feed_events(limit=50, **kw)


def test_feed_shows_each_paper_once_at_its_latest_visible_event(feed_db):
    rows, total = _search()
    # Paper 1: the acceptance, not the R&R before it; paper 2: the newer of two
    # events at the same second; paper 3: accepted → published is hidden from
    # the feed, so its latest visible event (accepted) is shown, once.
    assert [(r["paper_id"], r["event_id"]) for r in rows] == [(1, 4), (2, 8), (3, 6)]
    assert total == 3


def test_paper_with_hidden_newest_event_still_shows_once(feed_db):
    rows, total = _search(researcher_ids=[11])
    assert [(r["paper_id"], r["event_id"]) for r in rows] == [(3, 6)]
    assert total == 1


def test_earlier_events_never_come_back_through_filters(feed_db):
    """Asking for the earlier event's kind or status does not surface it."""
    for kw in (
        {"event_type": "new_paper"},
        {"event_type": "status_change", "status_list": ["revise_and_resubmit"]},
        {"researcher_ids": [10]},
        {"paper_ids": [1]},
        {"followed_ids": [10]},
    ):
        rows, total = _search(**kw)
        ids = {r["event_id"] for r in rows}
        assert not ids & {1, 2, 3, 5}, kw
        assert total == len(rows), kw


def test_paging_counts_papers_not_events(feed_db):
    from backend.database.papers import search_feed_events
    rows, total = search_feed_events(offset=1, limit=1)
    assert total == 3
    assert [(r["paper_id"], r["event_id"]) for r in rows] == [(2, 8)]


def test_researcher_sitemap_lastmod_is_the_bio_date_only():
    """A researcher's lastmod built from paper dates would give away when
    their only paper was found or changed status."""
    from backend.database import sitemap

    with patch.object(sitemap, "fetch_all", return_value=[]) as fetch:
        sitemap.get_sitemap_researchers(0, 10)
    sql = fetch.call_args.args[0]
    assert "description_updated_at AS lastmod" in sql
    assert "discovered_at" not in sql and "feed_events" not in sql


class _Cursor:
    """Records SQL; answers the index check and @@lock_wait_timeout."""

    def __init__(self, existing, fail_alter=False):
        self.existing, self.fail_alter, self.sql = existing, fail_alter, []

    def execute(self, sql, params=None):
        self.sql.append((sql, params))
        if self.fail_alter and sql.startswith("ALTER"):
            err = RuntimeError("Lock wait timeout exceeded")
            err.errno = 1205
            raise err

    def fetchone(self):
        last = self.sql[-1][0]
        return (31536000,) if "lock_wait_timeout" in last else (self.existing,)


@pytest.mark.parametrize("existing, altered", [(0, True), (1, False)])
def test_latest_event_index_is_added_once(existing, altered):
    from backend.database import schema
    cursor = _Cursor(existing)
    schema._ensure_feed_latest_event_index(cursor)
    alters = [s for s, _ in cursor.sql if s.startswith("ALTER TABLE feed_events")]
    assert bool(alters) is altered
    if altered:
        assert "ADD INDEX idx_paper_latest (paper_id, created_at, id, event_type, old_status, new_status)" in alters[0]
        assert "LOCK=NONE" in alters[0]
    else:
        assert not any("lock_wait_timeout" in s for s, _ in cursor.sql)


@pytest.mark.parametrize("fail_alter", [False, True])
def test_latest_event_index_waits_30s_at_most_and_restores_the_timeout(fail_alter):
    """A long transaction on feed_events must not queue every feed query
    behind the ALTER's metadata lock: 30 s, then a logged warning; the
    session's own timeout is restored either way."""
    from backend.database import schema
    cursor = _Cursor(0, fail_alter=fail_alter)
    schema._ensure_feed_latest_event_index(cursor)  # never raises
    statements = [s for s, _ in cursor.sql]
    alter_at = next(i for i, s in enumerate(statements) if s.startswith("ALTER"))
    assert statements[alter_at - 1] == "SET SESSION lock_wait_timeout = 30"
    assert cursor.sql[alter_at + 1] == ("SET SESSION lock_wait_timeout = %s", (31536000,))
    assert len(statements) == alter_at + 2


def test_latest_event_index_is_optional_for_readiness():
    from backend.database import schema
    assert schema.FEED_LATEST_EVENT_INDEX not in schema.REQUIRED_SCHEMA_QUERY


def test_index_matches_the_latest_event_probe():
    """The probe filters on paper_id and orders by (created_at, id); the index
    leads with exactly those and covers the visibility columns."""
    from backend.database import schema
    from backend.database.papers import latest_visible_event_sql
    sql, _ = latest_visible_event_sql("fe")
    cols = [c.strip() for c in schema.FEED_LATEST_EVENT_INDEX_COLUMNS.split(",")]
    assert cols[:3] == ["paper_id", "created_at", "id"]
    for col in cols:
        assert f"fe_later.{col}" in sql
