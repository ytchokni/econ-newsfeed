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
            return [{"url_id": 1, "stored_long": 0, "has_html": 0}]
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
        return [{"url_id": 1, "stored_long": 1, "has_html": 1},
                {"url_id": 2, "stored_long": 0, "has_html": 0}]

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
            return [{"url_id": 1, "stored_long": 1, "has_html": 1},
                    {"url_id": 2, "stored_long": 0, "has_html": 0}]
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


# --- one 20k test for the queue and extraction (#319 review, nit 2) ---

def _spaced_page(words: int) -> str:
    """HTML whose raw extracted text keeps runs of spaces that normalize_text
    collapses: the raw text is far longer than the stored text."""
    return "<html><body><p>" + "paper     " * words + "</p></body></html>"


def test_page_over_the_limit_raw_but_under_it_normalized_is_a_long_reread():
    """4 Dec 2026: pages of 19.5-20k stored characters were read whole as
    backfills (extraction measures the raw text) but did not count as
    re-reads (the queue measured the stored text), so they took both slots."""
    from backend.pipeline.html_fetcher import CONTENT_MAX_CHARS, HTMLFetcher, page_cut_before_chunking
    html = _spaced_page(CONTENT_MAX_CHARS // 10 + 100)
    raw = HTMLFetcher.extract_text_content(html)
    stored = HTMLFetcher.normalize_text(raw)
    assert len(stored) <= CONTENT_MAX_CHARS < len(raw)
    assert page_cut_before_chunking(html, stored)

    rows = [dict(_row(1), extracted_untruncated=0)]

    def fake_fetch(sql, params=None):
        if "CHAR_LENGTH" in sql:
            return [{"url_id": 1, "stored_long": 0, "has_html": 1}]
        assert "raw_html" in sql and params == (1,)
        return [{"url_id": 1, "raw_html": html}]

    with patch.object(eq, "fetch_all", side_effect=fake_fetch):
        eq.mark_long_rereads(rows)
    assert rows[0]["long_reread"] is True


def test_page_under_the_limit_raw_is_not_a_long_reread():
    from backend.pipeline.html_fetcher import CONTENT_MAX_CHARS, HTMLFetcher, page_cut_before_chunking
    html = "<html><body><p>" + "paper " * (CONTENT_MAX_CHARS // 6 - 100) + "</p></body></html>"
    assert len(HTMLFetcher.extract_text_content(html)) <= CONTENT_MAX_CHARS
    assert not page_cut_before_chunking(html, None)
    rows = [dict(_row(1), extracted_untruncated=0)]

    def fake_fetch(sql, params=None):
        if "CHAR_LENGTH" in sql:
            return [{"url_id": 1, "stored_long": 0, "has_html": 1}]
        return [{"url_id": 1, "raw_html": html}]

    with patch.object(eq, "fetch_all", side_effect=fake_fetch):
        eq.mark_long_rereads(rows)
    assert rows[0]["long_reread"] is False


def test_without_stored_html_the_stored_text_decides():
    """Extraction reads the stored text when no HTML is stored."""
    from backend.pipeline.html_fetcher import CONTENT_MAX_CHARS, page_cut_before_chunking
    assert page_cut_before_chunking(None, "x" * (CONTENT_MAX_CHARS + 1))
    assert not page_cut_before_chunking(None, "x" * CONTENT_MAX_CHARS)
    rows = [dict(_row(1), extracted_untruncated=0), dict(_row(2), extracted_untruncated=0)]

    def fake_fetch(sql, params=None):
        assert "CHAR_LENGTH" in sql  # nothing to parse
        return [{"url_id": 1, "stored_long": 1, "has_html": 0},
                {"url_id": 2, "stored_long": 0, "has_html": 0}]

    with patch.object(eq, "fetch_all", side_effect=fake_fetch):
        eq.mark_long_rereads(rows)
    assert [r["long_reread"] for r in rows] == [True, False]


def test_parsing_is_capped_per_poll_and_resumes_later():
    rows = [dict(_row(i), extracted_untruncated=0) for i in (1, 2, 3)]
    parsed = []

    def fake_fetch(sql, params=None):
        if "CHAR_LENGTH" in sql:
            return [{"url_id": i, "stored_long": 0, "has_html": 1} for i in params[1:]]
        parsed.extend(params)
        return [{"url_id": i, "raw_html": "<p>short</p>"} for i in params]

    with patch.object(eq, "fetch_all", side_effect=fake_fetch), \
         patch.object(eq, "MAX_PARSES_PER_POLL", 2):
        eq.mark_long_rereads(rows, parse_chunk=1)
        assert parsed == [1, 2]
        eq.mark_long_rereads([dict(r) for r in rows], parse_chunk=1)
        assert parsed == [1, 2, 3]  # measured ones come from the cache


def test_extraction_reads_the_same_page_whole():
    """The other side of the same test: extraction backfills that page."""
    from backend.pipeline import extraction
    from backend.pipeline.html_fetcher import CONTENT_MAX_CHARS, HTMLFetcher
    html = _spaced_page(CONTENT_MAX_CHARS // 10 + 100)
    stored = HTMLFetcher.normalize_text(HTMLFetcher.extract_text_content(html))
    payload = {"content": stored, "raw_html": html, "content_hash": "h2", "timestamp": None,
               "extracted_at": NOW.replace(tzinfo=None), "extracted_untruncated": 0}
    row = {"id": 1, "url": "https://example.org/pubs", "researcher_id": 7, "page_type": "PUBLICATIONS"}
    with patch.object(extraction.HTMLFetcher, "get_extraction_payload", return_value=payload), \
         patch.object(extraction.HTMLFetcher, "get_previous_text", return_value=stored), \
         patch.object(extraction, "page_owners", return_value=[]), \
         patch.object(extraction, "_backfill_long_page",
                      return_value=extraction.ExtractionOutcome("extracted")) as backfill:
        extraction._extract_one_url(row)
    backfill.assert_called_once()


# --- long re-reads per batch (11 Dec 2026: 193 of the 200-row batch) ---

def _long_heavy_backlog():
    """Prod on 11 Dec 2026, scaled: 193 long re-reads (stale changed pages),
    never-extracted pages held behind some of them, one ordinary changed
    page past the grace period, and the never-extracted backlog."""
    rows = [_row(i, waited_h=200 + i, long_reread=True, researcher_id=i) for i in range(1, 194)]
    rows += [_row(300 + i, never=True, waited_h=500, researcher_id=i) for i in range(1, 7)]
    rows.append(_row(400, waited_h=20, researcher_id=400))
    rows += [_row(1000 + i, never=True, waited_h=300) for i in range(300)]
    return rows


def _kinds(rows):
    return {"long": sum(1 for r in rows if r["long_reread"]),
            "never": sum(1 for r in rows if r["never_extracted"]),
            "ordinary": sum(1 for r in rows if not r["long_reread"] and not r["never_extracted"])}


def _prioritise(rows, **kwargs):
    with patch.object(eq, "researcher_signals", return_value=(frozenset(), frozenset())):
        return eq.prioritise(rows, now=NOW, **kwargs)


def test_uncapped_long_rereads_fill_the_batch():
    """What the worker saw: almost no row a second loop could take."""
    assert _kinds(_prioritise(_long_heavy_backlog(), limit=200))["long"] == 193


def test_batch_keeps_only_the_capped_long_rereads_and_fills_up_with_other_work():
    batch = _prioritise(_long_heavy_backlog(), limit=200, max_long_rereads=2)
    assert _kinds(batch) == {"long": 2, "never": 197, "ordinary": 1}
    # The two kept are the most overdue re-reads, in their usual place.
    assert [r["id"] for r in batch if r["long_reread"]] == [193, 192]
    assert [r["id"] for r in batch[:3]] == [193, 192, 400]


def test_never_extracted_pages_still_wait_for_their_researchers_deferred_rereads():
    batch = _prioritise(_long_heavy_backlog(), limit=200, max_long_rereads=2)
    ids = [r["id"] for r in batch]
    # Researchers 1-6 have a deferred re-read: their new pages stay behind it.
    assert not any(300 + i in ids for i in range(1, 7))


def test_cap_drops_nothing_and_keeps_deferred_rows_in_order():
    rows = _long_heavy_backlog()
    full = _prioritise(rows, max_long_rereads=2)
    assert sorted(r["id"] for r in full) == sorted(r["id"] for r in rows)
    deferred = [r["id"] for r in full if r["long_reread"]][2:]
    assert deferred == list(range(191, 0, -1))
    # A researcher's never-extracted page still comes after its re-read.
    pos = {r["id"]: n for n, r in enumerate(full)}
    assert all(pos[300 + i] > pos[i] for i in range(1, 7))


def test_cap_changes_nothing_when_few_long_rereads_wait():
    rows = [_row(1, waited_h=200, long_reread=True), _row(2, waited_h=20),
            _row(3, never=True, waited_h=50)]
    assert ([r["id"] for r in _prioritise(rows, max_long_rereads=2)]
            == [r["id"] for r in _prioritise(rows)])


def test_get_urls_needing_extraction_passes_the_cap_through():
    from backend.database import researchers
    with patch.object(researchers, "fetch_all", return_value=[]), \
         patch.object(researchers, "_attach_pending_since"), \
         patch.object(researchers, "mark_long_rereads"), \
         patch.object(researchers, "prioritise", return_value=[]) as prio:
        researchers.get_urls_needing_extraction(max_long_rereads=2)
    assert prio.call_args.kwargs["max_long_rereads"] == 2


# --- never-extracted pages naming a top-5 journal ---

def test_top5_venue_page_goes_first_among_never_extracted_pages():
    plain_paper_page = _row(1, never=True, waited_h=150, researcher_id=10, page_type="RESEARCH")
    top5_researcher = _row(2, never=True, waited_h=150, researcher_id=20)
    venue_page = dict(_row(3, never=True, waited_h=0, researcher_id=30), top5_venue=True)
    assert _order([plain_paper_page, top5_researcher, venue_page], top5={20}, recent={20}) == [3, 2, 1]


def test_top5_venue_page_stays_behind_overdue_changes_and_its_researchers_changes():
    overdue_change = _row(1, waited_h=eq.CHANGED_PAGE_GRACE_HOURS + 1)
    venue_page = dict(_row(2, never=True, researcher_id=7), top5_venue=True)
    own_change = _row(3, waited_h=1, researcher_id=7)
    assert _order([venue_page, own_change, overdue_change]) == [1, 3, 2]


def test_top5_venue_flag_on_a_changed_page_adds_nothing():
    changed_with_flag = dict(_row(1, waited_h=2), top5_venue=True)
    changed = _row(2, waited_h=3)
    assert _order([changed_with_flag, changed]) == [2, 1]


def test_mark_top5_venue_pages_checks_never_extracted_pages_once_per_version():
    rows = [_row(1, never=True), _row(2, never=True), _row(3)]
    calls = []

    def fake_fetch(sql, params=None):
        calls.append((sql, params))
        assert sql.count("content LIKE %s") == len(eq.TOP5_VENUE_PHRASES)
        return [{"url_id": 1}]

    with patch.object(eq, "fetch_all", side_effect=fake_fetch):
        eq.mark_top5_venue_pages(rows)
        assert [r["top5_venue"] for r in rows] == [True, False, False]
        sql, params = calls[0]
        assert params[:2] == (1, 2)  # the changed page is not read
        assert "%econometrica%" in params and "%quarterly journal of economics%" in params
        again = [dict(r) for r in rows]
        eq.mark_top5_venue_pages(again)  # same versions: served from the cache
        assert len(calls) == 1 and again[0]["top5_venue"] is True
        eq.mark_top5_venue_pages([dict(rows[0], content_hash="new")])
        assert calls[-1][1][:1] == (1,) and len(calls) == 2


def test_mark_top5_venue_pages_reads_in_chunks():
    rows = [_row(i, never=True) for i in range(1, 6)]
    seen = []

    def fake_fetch(sql, params=None):
        seen.append(params[:-len(eq.TOP5_VENUE_PHRASES)])
        return [{"url_id": 5}]

    with patch.object(eq, "fetch_all", side_effect=fake_fetch):
        eq.mark_top5_venue_pages(rows, chunk=2)
    assert seen == [(1, 2), (3, 4), (5,)]
    assert [r["top5_venue"] for r in rows] == [False, False, False, False, True]


def test_mark_top5_venue_pages_failure_leaves_rows_unmarked_and_uncached():
    rows = [_row(1, never=True)]
    with patch.object(eq, "fetch_all", side_effect=RuntimeError("db down")):
        eq.mark_top5_venue_pages(rows)
    assert rows[0]["top5_venue"] is False
    with patch.object(eq, "fetch_all", return_value=[{"url_id": 1}]):
        eq.mark_top5_venue_pages(rows)
    assert rows[0]["top5_venue"] is True


def test_get_urls_needing_extraction_puts_top5_venue_pages_first():
    from backend.database.researchers import get_urls_needing_extraction
    plain = {k: v for k, v in _row(1, never=True).items() if k not in ("pending_since", "long_reread")}
    venue = {k: v for k, v in _row(2, never=True).items() if k not in ("pending_since", "long_reread")}
    old = (NOW - timedelta(hours=200)).replace(tzinfo=None)

    def fake_fetch(sql, params=None):
        if "extraction_retry_at" in sql:
            return []
        if "content LIKE" in sql:
            return [{"url_id": 2}]
        if "IN (" in sql:
            return [{"url_id": 1, "pending_since": old, "extracted_untruncated": 0},
                    {"url_id": 2, "pending_since": NOW.replace(tzinfo=None), "extracted_untruncated": 0}]
        return [dict(plain), dict(venue)]

    with patch("backend.database.researchers.fetch_all", side_effect=fake_fetch), \
         patch.object(eq, "fetch_all", side_effect=fake_fetch), \
         patch.object(eq, "researcher_signals", return_value=(frozenset(), frozenset())), \
         patch.object(eq, "datetime") as fake_dt:
        fake_dt.now.return_value = NOW
        result = get_urls_needing_extraction()
    assert [(r["id"], r["top5_venue"]) for r in result] == [(2, True), (1, False)]
