"""Page history end to end: fetch, wait in the queue, first extraction, backfill.

A page fetched while it waits for its first extraction keeps its earlier
versions (html_snapshots). Its first extraction announces the papers the
version first fetched did not list, dated when they appeared, and stays
silent about the rest; scripts/backfill_first_seen_events.py does the same
for pages the 15–16 Dec 2026 batch read as seeds.

Runs the real migrations, fetcher save, extract_one_url (only the LLM call
patched) and the backfill script against MySQL when TEST_MYSQL_HOST is set
(CI starts a mysql:8.0.40 service on 3307). Locally:

    docker run -d --rm --name econ-sql-test -e MYSQL_ROOT_PASSWORD=test \\
        -p 3307:3306 mysql:8.0.40
    TEST_MYSQL_HOST=127.0.0.1 TEST_MYSQL_PORT=3307 poetry run pytest tests/test_page_history_e2e_mysql.py
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from backend.pipeline.publication import ExtractionLLMResult
from tests.test_title_rename_collision_mysql import _exec, _q, _researcher, db  # noqa: F401

pytestmark = pytest.mark.real_page_history

PAGE = "https://janedoe.github.io/research"
OLD = ["Trade and Wages in Small Towns", "Monetary Policy Shocks and Firms",
       "Housing Booms and Household Debt", "Firm Dynamics over the Cycle"]
NEW = "Climate Risk and Regional Banks"
FIRST_FETCH = datetime(2026, 11, 2, 6, 0)
SECOND_FETCH = datetime(2026, 11, 20, 6, 0)


def _text(titles):
    return "Jane Doe. Research. " + " ".join(f"{t}. With A. Coauthor. Working paper, 2026." for t in titles)


def _pub(title):
    return dict(title=title, authors=["Jane Doe", "A. Coauthor"], year="2026", venue=None,
                status="working_paper", draft_url=None, abstract=None)


def _fetch(url_id, owner, titles, when):
    """What the fetcher does on a changed page, at a given time."""
    from backend.pipeline.html_fetcher import HTMLFetcher
    text = _text(titles)
    with patch("backend.pipeline.html_fetcher.datetime") as clock:
        clock.now.return_value = when.replace(tzinfo=timezone.utc)
        HTMLFetcher.save_text(url_id, text, HTMLFetcher.hash_text_content(text), owner,
                              raw_html=f"<html><body><p>{text}</p></body></html>")


def _waiting_page():
    owner = _researcher("Jane", "Doe")
    url_id = _exec("INSERT INTO researcher_urls (researcher_id, page_type, url) VALUES (%s, 'PUB', %s)",
                   (owner, PAGE))
    _fetch(url_id, owner, OLD, FIRST_FETCH)
    _fetch(url_id, owner, OLD + [NEW], SECOND_FETCH)   # archives the first version
    return owner, url_id


def _extract(url_id, owner, pubs):
    from backend.pipeline.extraction import extract_one_url
    with patch("backend.pipeline.extraction.Publication.try_extract_publications",
               return_value=ExtractionLLMResult(pubs=pubs)), \
            patch("backend.pipeline.extraction.match_and_save_paper_links"):
        return extract_one_url({"id": url_id, "url": PAGE, "researcher_id": owner, "page_type": "PUB"})


def test_first_extraction_announces_only_what_appeared_while_queued(db):
    owner, url_id = _waiting_page()
    snap = _q("SELECT first_seen_at, OCTET_LENGTH(raw_html_compressed) AS raw FROM html_snapshots")
    assert len(snap) == 1 and snap[0]["raw"] == 0 and snap[0]["first_seen_at"] == FIRST_FETCH

    outcome = _extract(url_id, owner, [_pub(t) for t in OLD + [NEW]])

    assert outcome.ok
    events = _q("SELECT p.title, fe.created_at, fe.first_seen_baseline FROM feed_events fe "
                "JOIN papers p ON p.id = fe.paper_id WHERE fe.event_type = 'new_paper'")
    assert events == [{"title": NEW, "created_at": SECOND_FETCH, "first_seen_baseline": 1}]
    seeds = {r["title"]: r["is_seed"] for r in _q("SELECT title, is_seed FROM papers")}
    assert seeds == {**{t: 1 for t in OLD}, NEW: 0}


def test_page_unchanged_since_first_fetch_stays_silent(db):
    owner = _researcher("Jane", "Doe")
    url_id = _exec("INSERT INTO researcher_urls (researcher_id, page_type, url) VALUES (%s, 'PUB', %s)",
                   (owner, PAGE))
    _fetch(url_id, owner, OLD + [NEW], FIRST_FETCH)
    assert _extract(url_id, owner, [_pub(t) for t in OLD + [NEW]]).ok
    assert _q("SELECT id FROM feed_events") == []


def test_backfill_announces_what_the_batch_absorbed_and_undoes(db, tmp_path):
    import scripts.backfill_first_seen_events as backfill

    owner, url_id = _waiting_page()
    # The batch: a first extraction as it ran before page history (all seed).
    with patch("backend.pipeline.extraction.first_extraction_history", return_value=None), \
            patch("backend.pipeline.extraction.prune_page_history"):
        assert _extract(url_id, owner, [_pub(t) for t in OLD + [NEW]]).ok
    assert _q("SELECT id FROM feed_events") == []
    batch_day = datetime(2026, 12, 15, 12, 0)
    _exec("UPDATE papers SET discovered_at = %s", (batch_day,))
    _exec("UPDATE paper_urls SET discovered_at = %s", (batch_day,))

    planned, stats = backfill.load_and_plan(datetime(2026, 12, 15), datetime(2026, 12, 17))
    assert [(e["title"], e["created_at"]) for e in planned] == [(NEW, SECOND_FETCH)]
    assert stats["pages_with_events"] == 1

    backup = tmp_path / "first-seen.jsonl"
    backfill.insert_events(planned, backup, "run")
    events = _q("SELECT paper_id, created_at, first_seen_baseline FROM feed_events")
    assert len(events) == 1 and events[0]["first_seen_baseline"] == 1
    assert _q("SELECT is_seed FROM papers WHERE title = %s", (NEW,)) == [{"is_seed": 0}]
    assert json.loads(backup.read_text())["cleared_is_seed"] is True

    assert backfill.undo(backup, apply=True) == 1
    assert _q("SELECT id FROM feed_events") == []
    assert _q("SELECT is_seed FROM papers WHERE title = %s", (NEW,)) == [{"is_seed": 1}]


def test_later_extraction_prunes_old_history_but_keeps_two(db):
    owner, url_id = _waiting_page()
    assert _extract(url_id, owner, [_pub(t) for t in OLD + [NEW]]).ok
    for n, when in enumerate((datetime(2026, 11, 25), datetime(2026, 11, 28)), 1):
        _fetch(url_id, owner, OLD + [NEW] + [f"Another Paper Number {n}"], when)
    assert len(_q("SELECT id FROM html_snapshots")) == 3
    from backend.pipeline.page_history import prune_page_history
    assert prune_page_history(url_id, now=datetime(2027, 3, 1, tzinfo=timezone.utc)) == 1
    assert len(_q("SELECT id FROM html_snapshots")) == 2


def test_prune_sweep_matches_the_extraction_rule(db):
    import scripts.prune_page_history as sweep

    owner, url_id = _waiting_page()
    for n, when in enumerate((datetime(2026, 11, 25), datetime(2026, 11, 28)), 1):
        _fetch(url_id, owner, OLD + [NEW] + [f"Another Paper Number {n}"], when)
    with patch.object(sweep, "datetime") as clock:
        clock.now.return_value = datetime(2027, 3, 1, tzinfo=timezone.utc)
        # Never extracted, then changed since its extraction: both still need
        # their old versions, so the sweep leaves them alone.
        for extracted in ("NULL", "'an older version'"):
            _exec(f"UPDATE html_content SET extracted_hash = {extracted}")
            assert sweep.main(["--apply", "--pause", "0"]) == 0
            assert len(_q("SELECT id FROM html_snapshots")) == 3
        _exec("UPDATE html_content SET extracted_hash = content_hash")
        assert sweep.main([]) == 0
        assert len(_q("SELECT id FROM html_snapshots")) == 3      # dry run
        pages = sweep.prunable(datetime(2027, 1, 30), with_bytes=True)
        assert [(p["url_id"], p["n"]) for p in pages] == [(url_id, 1)] and pages[0]["bytes"] > 0
        assert sweep.main(["--apply", "--pause", "0"]) == 0
    assert len(_q("SELECT id FROM html_snapshots")) == 2
