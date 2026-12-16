"""Page history: titles added while a page waited for its first extraction."""
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from backend.pipeline import page_history
from backend.pipeline.html_fetcher import HTMLFetcher
from backend.pipeline.page_history import LateTitles, PageHistory, page_version

T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
T1 = datetime(2026, 11, 10, tzinfo=timezone.utc)
T2 = datetime(2026, 11, 20, tzinfo=timezone.utc)
T3 = datetime(2026, 12, 1, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)

OLD = ["Trade and Wages", "Monetary Policy Shocks", "Housing Booms", "Firm Dynamics"]


def _page(*titles):
    return "Research. " + " ".join(f"{t} (with A. Coauthor), working paper." for t in titles)


def _history(versions, current_titles, current_first_seen=T3):
    return PageHistory(versions, page_version(_page(*current_titles), current_first_seen),
                       fallback_date=NOW)


class TestLateTitles:
    def test_title_added_while_queued_is_late_and_dated_when_it_appeared(self):
        history = _history(
            [page_version(_page(*OLD), T0, T1),
             page_version(_page(*OLD, "Climate Risk and Banks"), T2, T2)],
            OLD + ["Climate Risk and Banks"])
        late = history.late_titles(OLD + ["Climate Risk and Banks"])
        assert set(late.dates) == {"climate risk and banks"}
        assert "Climate risk and banks!" in late  # membership normalizes
        assert "Trade and Wages" not in late
        assert late.appeared_at("Climate Risk and Banks", NOW) == T2

    def test_title_only_on_the_current_page_dated_when_that_version_was_first_fetched(self):
        history = _history([page_version(_page(*OLD), T0, T1)], OLD + ["New Paper on Tariffs"])
        late = history.late_titles(OLD + ["New Paper on Tariffs"])
        assert late.appeared_at("New Paper on Tariffs", NOW) == T3

    def test_rows_without_first_seen_fall_back_to_when_the_version_before_was_last_seen(self):
        history = _history([page_version(_page(*OLD), None, T1)], OLD + ["New Paper on Tariffs"],
                           current_first_seen=None)
        late = history.late_titles(OLD + ["New Paper on Tariffs"])
        assert late.appeared_at("New Paper on Tariffs", NOW) == T1

    def test_never_dated_before_the_previous_version_was_last_seen(self):
        # An A -> B -> A flip keeps A's first archive (INSERT IGNORE), so a
        # version's first_seen_at can be older than its predecessor's last sighting.
        history = _history([page_version(_page(*OLD), T0, T2)], OLD + ["New Paper on Tariffs"],
                           current_first_seen=T1)
        late = history.late_titles(OLD + ["New Paper on Tariffs"])
        assert late.appeared_at("New Paper on Tariffs", NOW) == T2

    def test_nothing_late_when_every_title_was_there(self):
        history = _history([page_version(_page(*OLD), T0, T1)], OLD)
        assert history.late_titles(OLD) is None

    def test_no_history_no_late_titles(self):
        assert _history([], OLD).late_titles(OLD) is None

    @pytest.mark.parametrize("first_text", [
        "Please enable cookies to continue.",                 # a cookie wall
        _page("Trade and Wages", "Housing Booms"),             # lists only 2 titles
    ])
    def test_first_version_that_does_not_look_like_the_page_keeps_everything_baseline(self, first_text):
        history = _history([page_version(first_text, T0, T1)], OLD + ["New Paper on Tariffs"])
        assert history.late_titles(OLD + ["New Paper on Tariffs"]) is None

    def test_under_two_thirds_found_keeps_everything_baseline(self):
        new = [f"Brand New Paper Number {w}" for w in ("One", "Two", "Three")]
        history = _history([page_version(_page(*OLD), T0, T1)], OLD + new)
        assert history.late_titles(OLD + new) is None  # 4 of 7 found

    def test_too_many_late_titles_keep_everything_baseline(self):
        old = [f"Old Study of Topic {w}" for w in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
        new = [f"New Study of Area {w}" for w in "ABCDEFGHIJK"]  # 11 > FIRST_SEEN_MAX_LATE
        history = _history([page_version(_page(*old), T0, T1)], old + new)
        assert history.late_titles(old + new) is None
        assert len(_history([page_version(_page(*old), T0, T1)], old + new[:10])
                   .late_titles(old + new[:10])) == 10

    def test_titles_the_page_does_not_spell_out_are_not_judged(self):
        # The model reworded a title: it is on neither version as written.
        history = _history([page_version(_page(*OLD), T0, T1)], OLD)
        assert history.late_titles(OLD + ["Trade & Wages: Revisited"]) is None

    def test_matches_whole_words_only(self):
        # "Banking Trade" is inside "Banking Tradeoffs Revisited" as letters, not as words.
        history = _history([page_version(_page(*OLD, "Banking Tradeoffs Revisited"), T0, T1)],
                           OLD + ["Banking Tradeoffs Revisited", "Banking Trade"])
        late = history.late_titles(OLD + ["Banking Tradeoffs Revisited", "Banking Trade"])
        assert set(late.dates) == {"banking trade"}


class TestSnapshotText:
    def test_reads_text_rows(self):
        assert HTMLFetcher.snapshot_text(zlib.compress("Paper  One".encode()), b"") == "Paper One"

    def test_reads_raw_html_rows_as_the_fetcher_cleans_them(self):
        raw = zlib.compress(b"<html><body><p>Paper One</p><script>x()</script></body></html>")
        assert HTMLFetcher.snapshot_text(None, raw) == "Paper One"

    def test_empty_row(self):
        assert HTMLFetcher.snapshot_text(None, b"") is None


class TestPreviousText:
    def test_prefers_the_version_last_extracted(self):
        row = {"raw_html_compressed": b"", "text_compressed": zlib.compress(b"Extracted version")}
        with patch("backend.pipeline.html_fetcher.fetch_one", return_value=row) as fetch:
            assert HTMLFetcher.get_previous_text(7, "hash-x") == "Extracted version"
        sql, params = fetch.call_args[0]
        assert "ORDER BY (text_content_hash <=> %s) DESC, snapshot_at DESC" in sql
        assert params == (7, "hash-x")


def test_load_versions_decodes_both_formats_oldest_first():
    rows = [
        {"text_compressed": None, "raw_html_compressed": zlib.compress(b"<p>Old Paper</p>"),
         "first_seen_at": None, "snapshot_at": datetime(2026, 11, 1)},
        {"text_compressed": zlib.compress(b"Old Paper New Paper"), "raw_html_compressed": b"",
         "first_seen_at": datetime(2026, 11, 5), "snapshot_at": datetime(2026, 11, 9)},
        {"text_compressed": b"garbage", "raw_html_compressed": b"",
         "first_seen_at": None, "snapshot_at": datetime(2026, 11, 10)},
    ]
    with patch("backend.pipeline.page_history.fetch_all", return_value=rows) as fetch:
        versions = page_history.load_versions(3)
    assert "ORDER BY snapshot_at, id" in fetch.call_args[0][0]
    assert [v.text for v in versions] == [" old paper ", " old paper new paper "]
    assert versions[1].first_seen_at == datetime(2026, 11, 5, tzinfo=timezone.utc)
    assert versions[0].last_seen_at == datetime(2026, 11, 1, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# persist_extraction and the new_paper emitter
# ---------------------------------------------------------------------------

@dataclass
class _Saved:
    paper_id: int
    title: str
    is_new: bool
    new_to_this_url: bool
    status: str | None


def _persist_with_history(pubs, history, is_seed=True):
    from backend.pipeline import extraction
    saves = []

    def save(url, batch, is_seed=False):
        saves.append(([p["title"] for p in batch], is_seed))
        return [_Saved(len(saves) * 100 + i, p["title"], True, True, "working_paper")
                for i, p in enumerate(batch)]

    with patch.object(extraction.HTMLFetcher, "get_raw_html", return_value=None), \
         patch.object(extraction.PaperSaver, "save_publications", side_effect=save), \
         patch.object(extraction.PaperSaver, "reconcile_title_renames", return_value=[]), \
         patch.object(extraction.FeedEventEmitter, "emit_new_paper_events") as emit, \
         patch.object(extraction, "match_and_save_paper_links"), \
         patch.object(extraction, "_append_snapshots") as snaps:
        extraction.persist_extraction("https://x.org/pubs", 5, pubs, is_seed=is_seed,
                                      event_date=NOW, history=history)
    return saves, emit, snaps


class TestPersistWithHistory:
    def test_late_titles_saved_as_new_papers_and_announced(self):
        pubs = [{"title": t} for t in OLD + ["Climate Risk and Banks"]]
        history = _history([page_version(_page(*OLD), T0, T1)], OLD + ["Climate Risk and Banks"])
        saves, emit, snaps = _persist_with_history(pubs, history)
        assert saves == [(OLD, True), (["Climate Risk and Banks"], False)]
        emit.assert_called_once()
        results, url = emit.call_args[0]
        assert [r.title for r in results] == ["Climate Risk and Banks"]
        assert emit.call_args[1]["is_seed"] is False
        assert isinstance(emit.call_args[1]["first_seen"], LateTitles)
        # Paper snapshots are recorded for the whole page, without status events.
        assert snaps.call_args[1] == {"emit_events": False}

    def test_later_extraction_only_dates_events(self):
        history = _history([page_version(_page(*OLD), T0, T1)], OLD + ["Climate Risk and Banks"])
        pubs = [{"title": "Climate Risk and Banks"}]
        saves, emit, _ = _persist_with_history(pubs, history, is_seed=False)
        assert saves == [(["Climate Risk and Banks"], False)]
        assert emit.call_args[1]["history"] is history
        assert emit.call_args[1].get("first_seen") is None

    def test_without_late_titles_the_page_stays_a_seed(self):
        pubs = [{"title": t} for t in OLD]
        saves, emit, _ = _persist_with_history(pubs, _history([page_version(_page(*OLD), T0, T1)], OLD))
        assert saves == [(OLD, True)]
        assert emit.call_args[1].get("first_seen") is None
        assert emit.call_args[1]["is_seed"] is True


def _conn_with_cursor():
    conn = MagicMock()
    conn.__enter__ = MagicMock(return_value=conn)
    conn.__exit__ = MagicMock(return_value=False)
    cursor = MagicMock()
    conn.cursor.return_value = cursor
    return conn, cursor


class TestEmitterWithFirstSeen:
    def _emit(self, results, late, facts=None):
        from backend.pipeline.feed_events import FeedEventEmitter
        conn, cursor = _conn_with_cursor()
        facts = facts or {"is_seed": False, "discovered_at": NOW, "year": "2026", "already_announced": False}
        with patch("backend.pipeline.feed_events.get_connection", return_value=conn), \
             patch("backend.pipeline.feed_events._load_paper_facts", return_value=facts), \
             patch("backend.pipeline.feed_events._url_has_baseline") as baseline, \
             patch("backend.pipeline.feed_events._get_previous_snapshot_html") as previous:
            count = FeedEventEmitter.emit_new_paper_events(results, "https://x.org/pubs",
                                                           event_date=NOW, first_seen=late)
        baseline.assert_not_called()
        previous.assert_not_called()
        inserts = [c for c in cursor.execute.call_args_list if "INSERT INTO feed_events" in c.args[0]]
        return count, inserts

    def _late(self):
        return LateTitles(" trade and wages ", {"climate risk and banks": T2})

    def test_event_dated_when_the_title_appeared_and_flagged(self):
        count, inserts = self._emit([_Saved(9, "Climate Risk and Banks", True, True, "working_paper")],
                                    self._late())
        assert count == 1
        params = inserts[0].args[1]
        assert params[2] == T2           # created_at
        assert params[-1] is True        # first_seen_baseline

    def test_late_title_inside_a_longer_title_of_the_first_version_still_announced(self):
        late = LateTitles(" banking tradeoffs revisited ", {"banking trade": T2})
        count, _ = self._emit([_Saved(9, "Banking Trade", True, True, "working_paper")], late)
        assert count == 1

    def test_titles_listed_when_first_fetched_get_no_event(self):
        count, inserts = self._emit([_Saved(9, "Trade and Wages", True, True, "working_paper")],
                                    self._late())
        assert count == 0 and not inserts

    def test_plausibility_rules_still_apply(self):
        stale = {"is_seed": False, "discovered_at": NOW, "year": "2015", "already_announced": False}
        count, _ = self._emit([_Saved(9, "Climate Risk and Banks", True, True, "working_paper")],
                              self._late(), facts=stale)
        assert count == 0
        count, _ = self._emit([_Saved(9, "Climate Risk and Banks", True, True, "published")],
                              self._late())
        assert count == 0


# ---------------------------------------------------------------------------
# extract_one_url wiring
# ---------------------------------------------------------------------------

def _run_extract(payload, pubs, *, outcome_pubs=True):
    from backend.pipeline import extraction
    from backend.pipeline.publication import ExtractionLLMResult as Result
    with patch.object(extraction.HTMLFetcher, "get_extraction_payload", return_value=payload), \
         patch.object(extraction.HTMLFetcher, "get_raw_html", return_value=None), \
         patch.object(extraction.HTMLFetcher, "mark_extracted"), \
         patch.object(extraction.Publication, "try_extract_publications",
                      return_value=Result(pubs=pubs if outcome_pubs else None)), \
         patch.object(extraction, "persist_extraction") as persist, \
         patch.object(extraction, "first_extraction_history", return_value="HISTORY") as history, \
         patch.object(extraction, "prune_page_history") as prune:
        outcome = extraction.extract_one_url({"id": 4, "url": "https://x.org/pubs",
                                              "researcher_id": 1, "page_type": "PUBLICATIONS"})
    return outcome, persist, history, prune


@pytest.mark.real_page_history
class TestExtractOneUrlWiring:
    payload = {"content": "Trade and Wages", "content_hash": "h2", "timestamp": T3,
               "extracted_at": None, "content_changed_at": T3}

    def test_first_extraction_reads_history_and_prunes(self):
        outcome, persist, history, prune = _run_extract(dict(self.payload), [{"title": "Trade and Wages"}])
        assert outcome.ok
        history.assert_called_once_with(4, "Trade and Wages", T3, T3)
        assert persist.call_args[1]["history"] == "HISTORY"
        prune.assert_called_once_with(4)

    def test_failed_extraction_keeps_history(self):
        outcome, _, _, prune = _run_extract(dict(self.payload), None, outcome_pubs=False)
        assert not outcome.ok
        prune.assert_not_called()

    def test_later_extractions_compare_with_the_version_last_extracted(self):
        from backend.pipeline import extraction
        payload = dict(self.payload, extracted_at=T1, extracted_hash="h0")
        with patch.object(extraction.HTMLFetcher, "get_previous_text", return_value=None) as prev:
            _, _, history, _ = _run_extract(payload, [{"title": "Trade and Wages"}])
        prev.assert_called_once_with(4, "h0")
        history.assert_not_called()


class TestHistorySinceExtraction:
    def _rows(self):
        return [
            {"text_content_hash": "h0", "text_compressed": zlib.compress(_page(*OLD).encode()),
             "raw_html_compressed": b"", "first_seen_at": T0, "snapshot_at": T1},
            {"text_content_hash": "h1", "text_compressed": zlib.compress(_page(*OLD, "Added Earlier").encode()),
             "raw_html_compressed": b"", "first_seen_at": T2, "snapshot_at": T2},
        ]

    def test_dates_a_paper_added_two_versions_ago_when_that_version_was_fetched(self):
        with patch("backend.pipeline.page_history.fetch_all", return_value=self._rows()):
            history = page_history.history_since_extraction(
                1, "h0", _page(*OLD, "Added Earlier", "Added Now"), T3, NOW)
        assert history.appeared_at("Added Earlier", NOW) == T2
        assert history.appeared_at("Added Now", NOW) == T3
        assert history.appeared_at("Trade and Wages", NOW) == NOW   # was there: default
        assert history.appeared_at("Reworded by the Model", NOW) == NOW

    def test_none_without_the_extracted_version(self):
        with patch("backend.pipeline.page_history.fetch_all", return_value=self._rows()):
            assert page_history.history_since_extraction(1, "other", "x", T3, NOW) is None
        assert page_history.history_since_extraction(1, None, "x", T3, NOW) is None


def test_diff_events_are_dated_by_history():
    from backend.pipeline import extraction
    history = MagicMock()
    with patch.object(extraction, "persist_extraction") as persist:
        extraction._process_diff_changes(
            [{"change_type": "new_paper", "title": "Added Now"}], "https://x.org", 1, NOW,
            history=history)
    assert persist.call_args[1]["history"] is history
