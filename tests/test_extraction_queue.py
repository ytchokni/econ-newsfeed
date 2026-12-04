"""Order of the extraction queue (backend.database.extraction_queue)."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from backend.database import extraction_queue as eq

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)


def _row(url_id, *, never=False, waited_h=0.0, researcher_id=None, page_type="HOME",
         long_reread=False):
    return {
        "long_reread": long_reread,
        "id": url_id,
        "researcher_id": researcher_id if researcher_id is not None else 1000 + url_id,
        "url": f"https://example.org/{url_id}",
        "page_type": page_type,
        "content_hash": f"h{url_id}",
        "never_extracted": 1 if never else 0,
        # MySQL DATETIME comes back naive (UTC).
        "pending_since": (NOW - timedelta(hours=waited_h)).replace(tzinfo=None),
    }


@pytest.fixture(autouse=True)
def _fresh_signals():
    eq.reset_signals_cache()
    eq.reset_length_cache()
    yield
    eq.reset_signals_cache()
    eq.reset_length_cache()


def _order(rows, top5=(), recent=(), limit=None):
    with patch.object(eq, "researcher_signals", return_value=(frozenset(top5), frozenset(recent))):
        return [r["id"] for r in eq.prioritise(rows, limit=limit, now=NOW)]


def test_never_extracted_pages_come_before_recent_changes():
    rows = [_row(1, waited_h=2), _row(2, never=True, waited_h=1), _row(3, waited_h=3)]
    assert _order(rows) == [2, 3, 1]


def test_changed_page_waiting_past_grace_goes_first():
    # A pending change waiting through a second change would lose the first
    # (diffs compare with the previous *fetched* version).
    rows = [_row(1, never=True, waited_h=500), _row(2, waited_h=eq.CHANGED_PAGE_GRACE_HOURS + 1)]
    assert _order(rows) == [2, 1]


def test_top5_and_active_researchers_and_paper_pages_rank_first_within_tier():
    rows = [
        _row(1, never=True, researcher_id=10),
        _row(2, never=True, researcher_id=20),
        _row(3, never=True, researcher_id=30),
        _row(4, never=True, researcher_id=40, page_type="publications"),
    ]
    assert _order(rows, top5={20}, recent={30}) == [2, 3, 4, 1]


def test_waiting_ages_pages_past_bonus_so_none_starves():
    plain_old = _row(1, never=True, waited_h=eq.TOP5_BONUS_HOURS + 1, researcher_id=10)
    top5_new = _row(2, never=True, waited_h=0, researcher_id=20)
    assert _order([top5_new, plain_old], top5={20}) == [1, 2]


def test_researchers_changed_pages_go_before_their_never_extracted_pages():
    """A new paper on both a fresh page and a changed page must get its event
    from the changed page's diff, not be saved silently by the seed."""
    fresh_page = _row(1, never=True, researcher_id=7)
    changed_page = _row(2, waited_h=1, researcher_id=7)
    other_never = _row(3, never=True, researcher_id=8)
    assert _order([fresh_page, changed_page, other_never]) == [3, 2, 1]


def test_ties_keep_url_id_order_and_limit_applies():
    rows = [_row(i, never=True) for i in (5, 3, 4, 1, 2)]
    assert _order(rows, limit=3) == [1, 2, 3]


def test_missing_timestamp_counts_as_no_wait():
    rows = [dict(_row(1, never=True), pending_since=None), _row(2, never=True, waited_h=1)]
    assert _order(rows) == [2, 1]


def test_signals_are_cached_and_failures_fall_back():
    calls = []

    def fake_fetch(sql, params=None):
        calls.append(sql)
        if "has_top5_pub" in sql:
            return [{"researcher_id": 7}]
        return [{"researcher_id": 8}]

    with patch.object(eq, "fetch_all", side_effect=fake_fetch):
        assert eq.researcher_signals() == (frozenset({7}), frozenset({8}))
        assert eq.researcher_signals() == (frozenset({7}), frozenset({8}))
    assert len(calls) == 2  # second call served from the cache

    eq.reset_signals_cache()
    with patch.object(eq, "fetch_all", side_effect=RuntimeError("db down")):
        assert eq.researcher_signals() == (frozenset(), frozenset())


def test_failed_refresh_keeps_previous_signals():
    with patch.object(eq, "fetch_all", return_value=[{"researcher_id": 7}]):
        eq.researcher_signals()
    with patch.object(eq, "fetch_all", side_effect=RuntimeError("db down")), \
         patch.object(eq.time, "monotonic", return_value=eq.time.monotonic() + 2 * eq.SIGNALS_TTL_SECONDS):
        assert eq.researcher_signals() == (frozenset({7}), frozenset({7}))


def test_get_urls_needing_extraction_orders_all_pending_rows():
    from backend.database.researchers import get_urls_needing_extraction
    changed = {k: v for k, v in _row(1).items() if k != "pending_since"}
    never = {k: v for k, v in _row(2, never=True).items() if k != "pending_since"}
    waited = (NOW - timedelta(hours=eq.CHANGED_PAGE_GRACE_HOURS + 1)).replace(tzinfo=None)

    def fake_fetch(sql, params=None):
        if "extraction_retry_at" in sql:
            return []  # pages cooling down after failures (none here)
        if "CHAR_LENGTH" in sql:
            return [{"url_id": 1, "is_long": 0}]
        if "IN (" in sql:
            assert params == (1, 2)
            return [{"url_id": 1, "pending_since": waited}, {"url_id": 2, "pending_since": None}]
        return [dict(changed), dict(never)]

    with patch("backend.database.researchers.fetch_all", side_effect=fake_fetch) as mock_fetch, \
         patch.object(eq, "researcher_signals", return_value=(frozenset(), frozenset())):
        result = get_urls_needing_extraction(limit=1)
    assert [r["id"] for r in result] == [1]  # overdue change before the never-extracted page
    queue_sql = next(c[0][0] for c in mock_fetch.call_args_list if "FROM researcher_urls" in c[0][0])
    assert "LIMIT" not in queue_sql  # ordering needs the whole queue
    # Index-only columns: reading timestamp here scans every stored page.
    assert "timestamp" not in queue_sql and "extracted_at" not in queue_sql


# --- long-page re-reads (#283 re-queued ~760 pages over CONTENT_MAX_CHARS) ---

def test_long_reread_goes_after_ordinary_changed_pages():
    """3 Dec 2026: the oldest changed pages were long re-reads, so they took
    both worker slots and the diffs that make the feed waited for days."""
    long_old = _row(1, waited_h=150, long_reread=True, page_type="publications", researcher_id=10)
    ordinary = _row(2, waited_h=20)
    assert _order([long_old, ordinary], top5={10}) == [2, 1]


def test_long_reread_still_ages_past_ordinary_pages():
    long_page = _row(1, waited_h=eq.LONG_REREAD_DELAY_HOURS + 30, long_reread=True)
    ordinary = _row(2, waited_h=20)
    assert _order([ordinary, long_page]) == [1, 2]


def test_long_reread_stays_ahead_of_never_extracted_pages():
    """The never-extracted backlog is thousands of pages: below it, the
    re-reads would never run."""
    long_page = _row(1, waited_h=eq.CHANGED_PAGE_GRACE_HOURS + 1, long_reread=True)
    never = _row(2, never=True, waited_h=500, researcher_id=20)
    assert _order([never, long_page], top5={20}) == [1, 2]


def test_mark_long_rereads_measures_only_unchunked_extractions_once_per_version():
    rows = [
        dict(_row(1), extracted_untruncated=0),            # long, last read cut at 20k
        dict(_row(2), extracted_untruncated=0),            # short page
        dict(_row(3), extracted_untruncated=1),            # already read whole
        dict(_row(4, never=True), extracted_untruncated=0),  # seed, not a re-read
    ]
    calls = []

    def fake_fetch(sql, params=None):
        calls.append(params)
        assert "CHAR_LENGTH(content) > %s" in sql
        return [{"url_id": 1, "is_long": 1}, {"url_id": 2, "is_long": 0}]

    with patch.object(eq, "fetch_all", side_effect=fake_fetch):
        eq.mark_long_rereads(rows)
        assert [r["long_reread"] for r in rows] == [True, False, False, False]
        assert calls == [(eq.CONTENT_MAX_CHARS, 1, 2)]
        again = [dict(r) for r in rows]
        eq.mark_long_rereads(again)  # same versions: served from the cache
        assert len(calls) == 1 and again[0]["long_reread"] is True
        changed = [dict(rows[0], content_hash="new")]
        eq.mark_long_rereads(changed)
        assert calls[-1] == (eq.CONTENT_MAX_CHARS, 1)


def test_mark_long_rereads_failure_leaves_rows_unmarked():
    rows = [dict(_row(1), extracted_untruncated=0)]
    with patch.object(eq, "fetch_all", side_effect=RuntimeError("db down")):
        eq.mark_long_rereads(rows)
    assert rows[0]["long_reread"] is False


def test_get_urls_needing_extraction_puts_long_rereads_after_changed_pages():
    from backend.database.researchers import get_urls_needing_extraction
    long_row = {k: v for k, v in _row(1).items() if k not in ("pending_since", "long_reread")}
    plain = {k: v for k, v in _row(2).items() if k not in ("pending_since", "long_reread")}
    old = (NOW - timedelta(hours=150)).replace(tzinfo=None)
    recent = (NOW - timedelta(hours=20)).replace(tzinfo=None)

    def fake_fetch(sql, params=None):
        if "extraction_retry_at" in sql:
            return []
        if "CHAR_LENGTH" in sql:
            return [{"url_id": 1, "is_long": 1}, {"url_id": 2, "is_long": 0}]
        if "IN (" in sql:
            return [{"url_id": 1, "pending_since": old, "extracted_untruncated": 0},
                    {"url_id": 2, "pending_since": recent, "extracted_untruncated": 0}]
        return [dict(long_row), dict(plain)]

    with patch("backend.database.researchers.fetch_all", side_effect=fake_fetch), \
         patch.object(eq, "fetch_all", side_effect=fake_fetch), \
         patch.object(eq, "researcher_signals", return_value=(frozenset(), frozenset())), \
         patch.object(eq, "datetime") as fake_dt:
        fake_dt.now.return_value = NOW
        result = get_urls_needing_extraction()
    assert [(r["id"], r["long_reread"]) for r in result] == [(2, False), (1, True)]
