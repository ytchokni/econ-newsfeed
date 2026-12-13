"""Connection pools under a misbehaving extraction worker, on a real MySQL.

Production, 2 Dec 2026: the extraction worker's LLM calls kept timing out on
two long pages, the API process's one connection pool ran dry ("pool
exhausted") and every public request failed until a restart. These tests run
the app's pools (backend.database.connection) and the real extraction code
against a throwaway database:

- a connection dropped without close() is reclaimed instead of shrinking
  the pool for good; a second close() does not add a connection;
- an exhausted pool logs who holds its connections;
- background threads use their own pool: with every worker connection held,
  the public API still answers;
- extraction with an LLM that times out returns every connection, holds none
  during the call, and puts the page into its cooldown at once;
- a save that needs a researcher-disambiguation answer it did not prefetch
  asks the model with no connection held.

Runs when TEST_MYSQL_HOST is set (CI starts a mysql:8.0.40 service on 3307).
Locally:

    docker run -d --rm --name econ-sql-test -e MYSQL_ROOT_PASSWORD=test \\
        -p 3307:3306 mysql:8.0.40
    TEST_MYSQL_HOST=127.0.0.1 TEST_MYSQL_PORT=3307 poetry run pytest tests/test_db_pool_mysql.py
"""
from __future__ import annotations

import gc
import logging
import os
import threading
import time
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from mysql.connector.errors import PoolError

HOST = os.environ.get("TEST_MYSQL_HOST")
API_POOL_SIZE = 3
WORKER_POOL_SIZE = 3

pytestmark = pytest.mark.skipif(not HOST, reason="TEST_MYSQL_HOST not set")


def _server_params() -> dict:
    return {
        "host": HOST,
        "port": int(os.environ.get("TEST_MYSQL_PORT", "3306")),
        "user": os.environ.get("TEST_MYSQL_USER", "root"),
        "password": os.environ.get("TEST_MYSQL_PASSWORD", "test"),
    }


def _admin_connection():
    import mysql.connector
    for _ in range(30):  # the service may still be starting
        try:
            return mysql.connector.connect(**_server_params())
        except mysql.connector.Error:
            time.sleep(2)
    pytest.fail("could not reach TEST_MYSQL_HOST")


@pytest.fixture
def pools(monkeypatch):
    """A throwaway database with the app's schema, and both app pools on it."""
    from backend.database import connection
    from backend.database.schema import create_tables

    db = f"pool_test_{uuid.uuid4().hex[:8]}"
    admin = _admin_connection()
    cur = admin.cursor()
    cur.execute(f"CREATE DATABASE {db} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    params = dict(database=db, charset="utf8mb4", collation="utf8mb4_unicode_ci", **_server_params())
    api = connection.TrackedPool(pool_size=API_POOL_SIZE, pool_name=f"api_{db}",
                                 kind=connection.API_POOL, **params)
    worker = connection.TrackedPool(pool_size=WORKER_POOL_SIZE, pool_name=f"wk_{db}",
                                    kind=connection.WORKER_POOL, **params)
    monkeypatch.setattr(connection, "_pool", api)
    monkeypatch.setattr(connection, "_worker_pool", worker)
    monkeypatch.setattr(connection, "_WORKER_POOL_SIZE", WORKER_POOL_SIZE)
    monkeypatch.setattr(connection, "_POOL_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(connection, "_WORKER_POOL_WAIT_SECONDS", 0.3)
    create_tables()
    try:
        yield SimpleNamespace(api=api, worker=worker, db=db, admin=admin)
    finally:
        for pool in (api, worker):
            try:
                pool._remove_connections()
            except Exception:
                pass
        cur.execute(f"DROP DATABASE {db}")
        admin.close()


def _all_returned(pools) -> bool:
    gc.collect()
    for pool in (pools.api, pools.worker):
        pool.reclaim_orphans()
    return pools.api.checked_out() == 0 and pools.worker.checked_out() == 0


def _in_worker_thread(fn):
    """Run fn in a thread marked like the app's background workers."""
    from backend.database.connection import as_worker
    result, error = [], []

    def run():
        try:
            result.append(fn())
        except BaseException as e:  # re-raised in the test thread
            error.append(e)

    thread = threading.Thread(target=as_worker(run), name="extraction-worker-test")
    thread.start()
    thread.join(60)
    assert not thread.is_alive(), "worker thread hung"
    if error:
        raise error[0]
    return result[0]


# ---------------------------------------------------------------------------
# Pool mechanics
# ---------------------------------------------------------------------------

def test_dropped_connection_is_reclaimed(pools, caplog):
    from backend.database.connection import get_connection

    def leak():
        conn = get_connection()
        conn.cursor().close()
        # Dropped without close(): before, its socket closed on garbage
        # collection and the pool was one connection short for good.

    leak()
    gc.collect()
    with caplog.at_level(logging.WARNING, logger="backend.database.connection"):
        held = [get_connection() for _ in range(API_POOL_SIZE)]  # needs the leaked one back
    for conn in held:
        conn.close()
    assert pools.api.checked_out() == 0
    assert any("never closed" in r.getMessage() and "leak" in r.getMessage() for r in caplog.records)


def test_second_close_does_not_add_a_connection(pools):
    from backend.database.connection import get_connection
    conn = get_connection()
    conn.close()
    conn.close()  # the library's close() added a fresh connection, or raised once the queue was full
    assert pools.api._cnx_queue.qsize() == API_POOL_SIZE
    with get_connection() as again:
        again.close()
    assert pools.api._cnx_queue.qsize() == API_POOL_SIZE


def test_exhausted_pool_names_the_holders(pools, caplog):
    from backend.database.connection import get_connection
    held = [get_connection() for _ in range(API_POOL_SIZE)]
    try:
        with caplog.at_level(logging.ERROR, logger="backend.database.connection"):
            with pytest.raises(PoolError):
                get_connection()
    finally:
        for conn in held:
            conn.close()
    message = next(r.getMessage() for r in caplog.records if "exhausted" in r.getMessage())
    assert f"{API_POOL_SIZE} of {API_POOL_SIZE}" in message
    assert "test_db_pool_mysql.py" in message and threading.current_thread().name in message


def _duplicate_names(n: int = 2) -> None:
    from backend.database.connection import execute_query
    for _ in range(n):
        execute_query("INSERT INTO researchers (first_name, last_name) VALUES ('Mariana', 'Macedo')")


def test_fetch_one_matching_several_rows_does_not_leak(pools):
    """The production leak (2 Dec 2026): two researchers share an exact name,
    fetch_one read one row, closing raised "Unread result found", and the
    connection was lost on its next checkout. ~40 of them emptied a pool of 20."""
    from backend.database.connection import fetch_one
    _duplicate_names()
    for _ in range(API_POOL_SIZE * 4):
        row = fetch_one("SELECT id FROM researchers WHERE first_name = %s AND last_name = %s",
                        ("Mariana", "Macedo"))
        assert row is not None
    assert pools.api.checked_out() == 0
    assert pools.api._cnx_queue.qsize() == API_POOL_SIZE


def test_connection_returned_with_unread_rows_is_not_lost(pools, caplog):
    """Any caller leaving rows unread (an unbuffered cursor and one fetchone)
    gets the rows discarded (or, failing that, a reconnect), never loses the
    connection."""
    from backend.database.connection import fetch_one, get_connection
    _duplicate_names()
    with caplog.at_level(logging.WARNING, logger="backend.database.connection"):
        for _ in range(API_POOL_SIZE * 4):
            conn = get_connection()
            cur = conn.cursor()
            cur.execute("SELECT id FROM researchers WHERE last_name = 'Macedo'")
            cur.fetchone()
            conn.close()  # rows left unread; the cursor is never closed
    assert fetch_one("SELECT COUNT(*) AS n FROM researchers")["n"] == 2
    assert pools.api.checked_out() == 0
    assert pools.api._cnx_queue.qsize() == API_POOL_SIZE


def test_disambiguation_prefetch_with_duplicate_names_keeps_the_pool(pools):
    """The call site from the production logs ("Disambiguation prefetch
    failed for ...: Unread result found" on the cesarhidalgo.com coauthors)."""
    from backend.database.researchers import disambiguation_prefetch, prefetch_disambiguation
    _duplicate_names()
    with disambiguation_prefetch():
        for _ in range(WORKER_POOL_SIZE * 4):
            _in_worker_thread(lambda: prefetch_disambiguation("Mariana", "Macedo"))
    assert _all_returned(pools)
    assert pools.worker._cnx_queue.qsize() == WORKER_POOL_SIZE


@pytest.fixture
def pool_of_two(pools, monkeypatch):
    """The reviewer's repro: a pool of 2 and two researchers with one name."""
    from backend.database import connection
    params = dict(database=pools.db, charset="utf8mb4", collation="utf8mb4_unicode_ci", **_server_params())
    small = connection.TrackedPool(pool_size=2, pool_name=f"two_{pools.db}", kind=connection.API_POOL, **params)
    monkeypatch.setattr(connection, "_pool", small)
    monkeypatch.setattr(connection, "_WORKER_POOL_SIZE", 0)  # workers share it: one pool to watch
    _duplicate_names()
    try:
        yield small
    finally:
        small._remove_connections()


def _pool_intact(pool) -> bool:
    from backend.database.connection import fetch_one
    assert fetch_one("SELECT COUNT(*) AS n FROM researchers")["n"] >= 2  # a following query works
    return pool.checked_out() == 0 and pool._cnx_queue.qsize() == pool.pool_size


def test_reviewer_repro_fetch_one_ten_times_on_a_pool_of_two(pool_of_two):
    from backend.database.connection import fetch_one
    for _ in range(10):
        assert fetch_one("SELECT id FROM researchers WHERE last_name = %s", ("Macedo",)) is not None
    assert _pool_intact(pool_of_two)


def test_reviewer_repro_prefetch_on_a_pool_of_two(pool_of_two):
    from backend.database.researchers import disambiguation_prefetch, prefetch_disambiguation
    with disambiguation_prefetch():
        for _ in range(10):
            prefetch_disambiguation("Mariana", "Macedo")
    assert _pool_intact(pool_of_two)


def test_reviewer_repro_get_researcher_id_on_a_pool_of_two(pool_of_two):
    """Tier 1 with duplicate names returns the oldest record, every time."""
    from backend.database.connection import fetch_all
    from backend.database.researchers import get_researcher_id
    oldest = min(r["id"] for r in fetch_all(
        "SELECT id FROM researchers WHERE first_name = 'Mariana' AND last_name = 'Macedo'"))
    for _ in range(10):
        assert get_researcher_id("Mariana", "Macedo") == oldest
    assert _pool_intact(pool_of_two)


def test_nested_scope_reuses_the_outer_connection(pools):
    from backend.database.connection import connection_scope, fetch_one
    with connection_scope() as outer:
        with connection_scope() as inner:
            assert inner is outer
        # The outer scope is still active after the inner one ends.
        fetch_one("SELECT 1 AS one")
        assert pools.api.checked_out() == 1
    assert pools.api.checked_out() == 0


# ---------------------------------------------------------------------------
# A stuck worker cannot take the public API down
# ---------------------------------------------------------------------------

def test_worker_pool_exhaustion_leaves_the_api_working(pools):
    from fastapi.testclient import TestClient
    import backend.api as api_module
    from backend.database.connection import fetch_one, get_connection

    release = threading.Event()
    holding = threading.Barrier(WORKER_POOL_SIZE + 1)

    def stuck_worker():
        conn = get_connection()  # a worker thread: the worker pool
        holding.wait()
        release.wait(30)
        conn.close()

    from backend.database.connection import as_worker
    threads = [threading.Thread(target=as_worker(stuck_worker)) for _ in range(WORKER_POOL_SIZE)]
    for t in threads:
        t.start()
    holding.wait()
    try:
        assert pools.worker.checked_out() == WORKER_POOL_SIZE
        # More background work fails on its own pool...
        with pytest.raises(PoolError):
            _in_worker_thread(lambda: fetch_one("SELECT 1 AS one"))
        # ...while request handlers keep theirs.
        client = TestClient(api_module.app)
        response = client.get("/api/ready")
        assert response.status_code == 200, response.text
        assert pools.api.checked_out() == 0
    finally:
        release.set()
        for t in threads:
            t.join(10)
    assert _all_returned(pools)


# ---------------------------------------------------------------------------
# Extraction with a misbehaving LLM
# ---------------------------------------------------------------------------

PAGE_TEXT = (
    "Jane Doe - Research\n"
    "Working papers\n"
    "Wages and Labor Market Frictions in Rural Areas. With Anna Smith. Working paper, 2025.\n"
    "Trade Policy and Regional Employment Effects. With A. Smith. Working paper, 2024.\n"
)


def _seed_page(text: str = PAGE_TEXT) -> dict:
    from backend.database.connection import execute_query
    rid = execute_query("INSERT INTO researchers (first_name, last_name) VALUES ('Jane', 'Doe')")
    for first in ("Alice", "Adam"):
        execute_query("INSERT INTO researchers (first_name, last_name) VALUES (%s, 'Smith')", (first,))
    url = "https://example.org/~jdoe/research"
    url_id = execute_query(
        "INSERT INTO researcher_urls (researcher_id, page_type, url) VALUES (%s, 'RESEARCH', %s)",
        (rid, url))
    execute_query(
        "INSERT INTO html_content (url_id, content, content_hash, timestamp, researcher_id) "
        "VALUES (%s, %s, 'hash-v1', UTC_TIMESTAMP(), %s)", (url_id, text, rid))
    return {"id": url_id, "url": url, "researcher_id": rid, "page_type": "RESEARCH",
            "content_hash": "hash-v1"}


def test_timed_out_llm_call_returns_every_connection_and_cools_the_page_down(pools):
    from backend.database.connection import connections_held_by_current_thread, fetch_one
    from backend.llm.client import StructuredResponse
    from backend.pipeline import scheduler

    row = _seed_page()
    held_during_calls = []

    def timing_out_llm(prompt, model_class, **kwargs):
        held_during_calls.append(connections_held_by_current_thread())
        time.sleep(0.05)
        return StructuredResponse(parsed=None, usage=None, truncated=True, timed_out=True)

    scheduler._extraction_stop_event.clear()
    from backend.pipeline import extraction
    real_extract = extraction.extract_one_url
    outcomes = []

    def extract_then_stop(r, *a, **k):
        outcomes.append(real_extract(r, *a, **k))
        scheduler._extraction_stop_event.set()
        return outcomes[-1]

    try:
        with patch("backend.pipeline.publication.extract_json", side_effect=timing_out_llm), \
             patch("backend.pipeline.extraction.extract_one_url", side_effect=extract_then_stop), \
             patch.object(scheduler, "get_urls_needing_extraction", return_value=[row]):
            _in_worker_thread(lambda: scheduler._extraction_worker_loop())
    finally:
        scheduler._extraction_stop_event.clear()

    assert held_during_calls and all(h == [] for h in held_during_calls)
    outcome = outcomes[0]
    assert outcome.status == "failed" and outcome.timed_out
    assert _all_returned(pools)
    # Cooled down after this one attempt, persisted for the next restart.
    state = fetch_one("SELECT extraction_failures, extraction_retry_at, extracted_hash "
                      "FROM html_content WHERE url_id = %s", (row["id"],))
    assert state["extraction_retry_at"] is not None
    assert state["extracted_hash"] is None


def test_page_budget_stops_a_long_page_early(pools, monkeypatch):
    """Chunks after the budget runs out are not sent: one slow page cannot
    hold a loop for hours."""
    from backend.llm.client import StructuredResponse
    from backend.pipeline import extraction, publication

    long_text = "Jane Doe - Research\n" + "\n".join(
        f"Paper number {i} on wages, trade and labor market policy. Working paper, 2024." for i in range(900))
    row = _seed_page(long_text)
    calls = []
    clock = [0.0]

    def slow_timeouts(prompt, model_class, **kwargs):
        calls.append(kwargs.get("timeout"))
        clock[0] += 300.0  # each call runs into the client timeout
        return StructuredResponse(parsed=None, usage=None, truncated=True, timed_out=True)

    monkeypatch.setattr(publication, "EXTRACTION_PAGE_BUDGET_SECONDS", 900.0)
    # The page's 4 chunks would earn it 4 x 240 s; keep the base budget here.
    monkeypatch.setattr(publication, "_PAGE_BUDGET_SECONDS_PER_CALL", 0.0)
    monkeypatch.setattr(publication, "EXTRACTION_DELAY_SECONDS", 0)
    monkeypatch.setattr(publication.time, "monotonic", lambda: clock[0])
    with patch("backend.pipeline.publication.extract_json", side_effect=slow_timeouts):
        outcome = _in_worker_thread(lambda: extraction.extract_one_url(row))
    assert outcome.status == "failed" and outcome.timed_out
    # 900 s budget, 300 s per call, none started with under 60 s left.
    assert len(calls) == 3
    assert all(t is not None and t <= 300.0 for t in calls)
    assert _all_returned(pools)


def test_disambiguation_needed_inside_a_save_asks_without_a_connection(pools):
    """The second paper's "A. Smith" meets a candidate list the first paper
    changed (it adds Anna Smith), so the prefetched answer misses. The save
    rolls back, returns its connection, asks, and resumes. "Anna Smith"
    itself needs no call: neither Alice nor Adam can be Anna."""
    from backend.database.connection import connections_held_by_current_thread, fetch_all
    from backend.llm.client import StructuredResponse
    from backend.pipeline import extraction
    from backend.pipeline.publication import PublicationExtractionList

    row = _seed_page()
    parsed = PublicationExtractionList.model_validate({"publications": [
        {"title": "Wages and Labor Market Frictions in Rural Areas",
         "authors": [["Jane", "Doe"], ["Anna", "Smith"]], "year": "2025", "status": "working_paper"},
        {"title": "Trade Policy and Regional Employment Effects",
         "authors": [["Jane", "Doe"], ["A.", "Smith"]], "year": "2024", "status": "working_paper"},
    ]})
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=10, total_tokens=20)
    asked = []

    def disambiguate(**kwargs):
        asked.append((kwargs["messages"][0]["content"].split('"')[1],
                      connections_held_by_current_thread()))
        return SimpleNamespace(usage=usage, choices=[SimpleNamespace(
            message=SimpleNamespace(content='{"match_id": null}'))])

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=disambiguate)))
    with patch("backend.pipeline.publication.extract_json",
               return_value=StructuredResponse(parsed=parsed, usage=usage)), \
         patch("backend.llm.client.get_client", return_value=fake_client), \
         patch("backend.pipeline.paper_saver._author_id_cache", {}):
        outcome = _in_worker_thread(lambda: extraction.extract_one_url(row))

    assert outcome.status == "extracted" and outcome.pubs_count == 2
    # Once before the save (Alice, Adam), once inside it after Anna appeared.
    assert [name for name, _ in asked] == ["A. Smith", "A. Smith"]
    assert all(held == [] for _, held in asked), asked
    titles = {r["title"] for r in fetch_all("SELECT title FROM papers")}
    assert titles == {"Wages and Labor Market Frictions in Rural Areas",
                      "Trade Policy and Regional Employment Effects"}
    assert _all_returned(pools)


def test_hidden_column_migration_works_on_a_table_with_a_fulltext_index(pools):
    """12 Dec 2026: researchers has a FULLTEXT index (ft_name), so InnoDB
    refused ALTER ... ADD COLUMN hidden ..., ALGORITHM=INSTANT (1846) and the
    API could not start. Re-run the migration on a schema without the column."""
    from backend.database.schema import create_tables
    cur = pools.admin.cursor()
    cur.execute(f"USE {pools.db}")
    cur.execute("SELECT COUNT(*) FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'researchers' AND INDEX_TYPE = 'FULLTEXT'")
    assert cur.fetchone()[0] >= 1  # as in production
    cur.execute("ALTER TABLE researchers DROP COLUMN hidden")
    create_tables()
    cur.execute("SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'researchers' AND COLUMN_NAME = 'hidden'")
    assert cur.fetchone()[0] == 1
    assert _all_returned(pools)
