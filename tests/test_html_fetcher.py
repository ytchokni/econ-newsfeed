"""Tests for HTMLFetcher: robots.txt caching, fetch, change detection, thread safety."""
import hashlib
import threading
import zlib
import pytest
from unittest.mock import patch, MagicMock

from backend.pipeline.html_fetcher import HTMLFetcher, ResponseTooLarge


class TestRobotsTxtCaching:
    def test_robots_txt_cached_per_domain(self):
        """robots.txt should be fetched once per domain, not per URL."""
        with patch("backend.pipeline.html_fetcher.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = "User-agent: *\nAllow: /"
            mock_get.return_value = mock_resp

            HTMLFetcher._robots_cache.clear()
            HTMLFetcher.is_allowed_by_robots("https://example.com/page1")
            HTMLFetcher.is_allowed_by_robots("https://example.com/page2")

        assert mock_get.call_count == 1

    def test_different_domains_fetched_separately(self):
        """Different domains should each get their own robots.txt fetch."""
        with patch("backend.pipeline.html_fetcher.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = "User-agent: *\nAllow: /"
            mock_get.return_value = mock_resp

            HTMLFetcher._robots_cache.clear()
            HTMLFetcher.is_allowed_by_robots("https://example.com/page1")
            HTMLFetcher.is_allowed_by_robots("https://other.com/page2")

        assert mock_get.call_count == 2

    def test_robots_txt_404_allows_access(self):
        """If robots.txt returns 404, all URLs should be allowed."""
        with patch("backend.pipeline.html_fetcher.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.status_code = 404
            mock_get.return_value = mock_resp

            HTMLFetcher._robots_cache.clear()
            assert HTMLFetcher.is_allowed_by_robots("https://example.com/page1") is True

    def test_robots_cache_evicts_oldest_entry(self):
        """Cache should not grow beyond _ROBOTS_CACHE_MAX entries."""
        from backend.pipeline.html_fetcher import _ROBOTS_CACHE_MAX
        with patch("backend.pipeline.html_fetcher.requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.text = "User-agent: *\nAllow: /"
            mock_get.return_value = mock_resp

            HTMLFetcher._robots_cache.clear()
            for i in range(_ROBOTS_CACHE_MAX + 10):
                HTMLFetcher.is_allowed_by_robots(f"https://domain{i}.com/page")

        assert len(HTMLFetcher._robots_cache) <= _ROBOTS_CACHE_MAX


class TestFetchHtml:
    def test_successful_fetch_returns_content(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = b"<html>Hello</html>"
        mock_resp.text = "<html>Hello</html>"
        mock_resp.apparent_encoding = "utf-8"

        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp
        with patch.object(HTMLFetcher, '_rate_limit'), \
             patch.object(HTMLFetcher, '_get_session', return_value=mock_session):
            result = HTMLFetcher.fetch_html("https://example.com")

        assert result == "<html>Hello</html>"

    def test_retry_on_server_error(self):
        error_resp = MagicMock()
        error_resp.status_code = 500
        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.content = b"ok"
        ok_resp.text = "ok"
        ok_resp.apparent_encoding = "utf-8"

        mock_session = MagicMock()
        mock_session.get.side_effect = [error_resp, ok_resp]
        with patch.object(HTMLFetcher, '_rate_limit'), \
             patch('time.sleep'), \
             patch.object(HTMLFetcher, '_get_session', return_value=mock_session):
            result = HTMLFetcher.fetch_html("https://example.com")

        assert result == "ok"

    def test_returns_none_after_max_retries(self):
        error_resp = MagicMock()
        error_resp.status_code = 500

        mock_session = MagicMock()
        mock_session.get.return_value = error_resp
        with patch.object(HTMLFetcher, '_rate_limit'), \
             patch('time.sleep'), \
             patch.object(HTMLFetcher, '_get_session', return_value=mock_session):
            result = HTMLFetcher.fetch_html("https://example.com", max_retries=2)

        assert result is None

    def test_rejects_oversized_response(self):
        """A body past FETCH_MAX_BYTES is abandoned while streaming."""
        from backend.pipeline.html_fetcher import FETCH_MAX_BYTES
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {}
        mock_resp.iter_content.return_value = iter([b"x" * (FETCH_MAX_BYTES // 2)] * 3)

        mock_session = MagicMock()
        mock_session.get.return_value = mock_resp
        with patch.object(HTMLFetcher, '_rate_limit'), \
             patch.object(HTMLFetcher, '_get_session', return_value=mock_session):
            with pytest.raises(ResponseTooLarge):
                HTMLFetcher.fetch_html("https://example.com")


class TestChangeDetection:
    def test_has_text_changed_returns_true_for_new_content(self):
        with patch("backend.pipeline.html_fetcher.fetch_one", return_value=None):
            assert HTMLFetcher.has_text_changed(1, "abc") is True

    def test_has_text_changed_returns_false_for_same_hash(self):
        with patch("backend.pipeline.html_fetcher.fetch_one", return_value={"content_hash": "abc"}):
            assert HTMLFetcher.has_text_changed(1, "abc") is False

    def test_has_text_changed_returns_true_for_different_hash(self):
        with patch("backend.pipeline.html_fetcher.fetch_one", return_value={"content_hash": "old"}):
            assert HTMLFetcher.has_text_changed(1, "new") is True


class TestThreadSafety:
    def test_sessions_are_thread_local(self):
        """Each thread should get its own Session instance."""
        sessions = {}

        def capture_session():
            sessions[threading.current_thread().name] = HTMLFetcher._get_session()

        t1 = threading.Thread(target=capture_session, name="t1")
        t2 = threading.Thread(target=capture_session, name="t2")
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        assert sessions["t1"] is not sessions["t2"]


class TestIsFirstExtraction:
    """Tests for HTMLFetcher.is_first_extraction()."""

    @patch("backend.pipeline.html_fetcher.fetch_one")
    def test_returns_true_when_never_extracted(self, mock_fetch):
        """extracted_at IS NULL means first extraction."""
        mock_fetch.return_value = {"extracted_at": None}
        assert HTMLFetcher.is_first_extraction(1) is True

    @patch("backend.pipeline.html_fetcher.fetch_one")
    def test_returns_false_when_previously_extracted(self, mock_fetch):
        """extracted_at is set means already extracted before."""
        mock_fetch.return_value = {"extracted_at": "2026-03-19 12:00:00"}
        assert HTMLFetcher.is_first_extraction(1) is False

    @patch("backend.pipeline.html_fetcher.fetch_one")
    def test_returns_false_when_no_html_content(self, mock_fetch):
        """No html_content row at all — nothing to extract."""
        mock_fetch.return_value = None
        assert HTMLFetcher.is_first_extraction(1) is False


class TestArchiveSnapshot:
    """Tests for HTMLFetcher.archive_snapshot()."""

    @patch("backend.pipeline.html_fetcher.fetch_one")
    @patch("backend.pipeline.html_fetcher.execute_query")
    def test_archives_text_when_prior_row_exists(self, mock_execute, mock_fetch):
        """Stores the old version's text, compressed, with when it was first and last fetched."""
        mock_fetch.return_value = {
            "content": "Old text of the page",
            "content_hash": "old_text_hash",
            "timestamp": "2026-03-01 12:00:00",
            "content_changed_at": "2026-02-01 08:00:00",
        }

        HTMLFetcher.archive_snapshot(url_id=1)

        mock_execute.assert_called_once()
        sql, params = mock_execute.call_args[0]
        assert "INSERT IGNORE INTO html_snapshots" in sql
        assert "raw_html" not in mock_fetch.call_args[0][0]  # the fetch path never reads raw HTML
        assert params[0] == 1  # url_id
        assert params[1] == "old_text_hash"  # text_content_hash
        assert params[2] == hashlib.sha256(b"Old text of the page").hexdigest()
        assert params[3] == b""  # raw_html_compressed: not kept any more
        assert zlib.decompress(params[4]).decode("utf-8") == "Old text of the page"
        assert params[5] == "2026-03-01 12:00:00"  # snapshot_at: last seen
        assert params[6] == "2026-02-01 08:00:00"  # first_seen_at

    @patch("backend.pipeline.html_fetcher.fetch_one")
    @patch("backend.pipeline.html_fetcher.execute_query")
    def test_no_archive_on_first_fetch(self, mock_execute, mock_fetch):
        """No prior row means no snapshot to archive."""
        mock_fetch.return_value = None

        HTMLFetcher.archive_snapshot(url_id=1)

        mock_execute.assert_not_called()

    @patch("backend.pipeline.html_fetcher.fetch_one")
    @patch("backend.pipeline.html_fetcher.execute_query")
    def test_legacy_row_without_text_archives_text_of_raw_html(self, mock_execute, mock_fetch):
        mock_fetch.return_value = {"content": None, "content_hash": "h", "timestamp": "t",
                                   "content_changed_at": None}
        with patch.object(HTMLFetcher, "get_raw_html", return_value="<html><body><p>Old paper</p></body></html>"):
            HTMLFetcher.archive_snapshot(url_id=1)
        params = mock_execute.call_args[0][1]
        assert zlib.decompress(params[4]).decode("utf-8") == "Old paper"

    @patch("backend.pipeline.html_fetcher.fetch_one")
    @patch("backend.pipeline.html_fetcher.execute_query")
    def test_no_archive_when_nothing_stored(self, mock_execute, mock_fetch):
        """Rows with neither text nor raw_html are skipped with a warning."""
        mock_fetch.return_value = {
            "content": None,
            "content_hash": "some_hash",
            "timestamp": "2026-03-01 12:00:00",
            "content_changed_at": None,
        }

        with patch.object(HTMLFetcher, "get_raw_html", return_value=None), \
             patch("backend.pipeline.html_fetcher.logging.warning") as mock_warn:
            HTMLFetcher.archive_snapshot(url_id=1)

        mock_execute.assert_not_called()
        mock_warn.assert_called_once()

    @patch("backend.pipeline.html_fetcher.fetch_one")
    @patch("backend.pipeline.html_fetcher.execute_query", side_effect=Exception("DB error"))
    def test_archive_failure_doesnt_raise(self, mock_execute, mock_fetch):
        """Archive errors should be logged, not raised."""
        mock_fetch.return_value = {
            "content": "old",
            "content_hash": "hash",
            "timestamp": "2026-03-01 12:00:00",
        }

        # Should not raise
        HTMLFetcher.archive_snapshot(url_id=1)

    @patch("backend.pipeline.html_fetcher.fetch_one")
    @patch("backend.pipeline.html_fetcher.execute_query")
    def test_duplicate_archive_ignored(self, mock_execute, mock_fetch):
        """Calling archive twice with same content should not error (INSERT IGNORE)."""
        mock_fetch.return_value = {
            "content": "old",
            "content_hash": "same_hash",
            "timestamp": "2026-03-01 12:00:00",
        }

        HTMLFetcher.archive_snapshot(url_id=1)
        HTMLFetcher.archive_snapshot(url_id=1)

        # Both calls execute INSERT IGNORE — no errors
        assert mock_execute.call_count == 2
        for call in mock_execute.call_args_list:
            assert "INSERT IGNORE" in call[0][0]

    @patch("backend.pipeline.html_fetcher.execute_query")
    def test_save_text_calls_archive_before_upsert(self, mock_execute):
        """save_text() should call archive_snapshot() before the upsert."""
        call_order = []

        def track_archive(url_id):
            call_order.append("archive")

        def track_execute(query, params=None):
            if "html_content" in query:
                call_order.append("upsert")
            return 0

        mock_execute.side_effect = track_execute

        with patch.object(HTMLFetcher, "archive_snapshot", side_effect=track_archive) as mock_archive:
            HTMLFetcher.save_text(url_id=1, text_content="new text", text_hash="new_hash", researcher_id=10, raw_html="<html>new</html>")

        mock_archive.assert_called_once_with(1)
        assert call_order == ["archive", "upsert"]

    @patch("backend.pipeline.html_fetcher.execute_query")
    def test_save_text_still_saves_when_archive_fails(self, mock_execute):
        """save_text() should still upsert html_content even if archive_snapshot() fails internally."""
        with patch.object(HTMLFetcher, "archive_snapshot", side_effect=Exception("archive boom")):
            HTMLFetcher.save_text(url_id=1, text_content="new text", text_hash="new_hash", researcher_id=10, raw_html="<html>new</html>")

        # The upsert into html_content should still have executed
        assert mock_execute.called
        assert "html_content" in mock_execute.call_args[0][0]


class TestSnapshotRetrieval:
    """Tests for HTMLFetcher.get_snapshot() and list_snapshots()."""

    @patch("backend.pipeline.html_fetcher.fetch_one")
    def test_get_snapshot_decompresses_and_verifies(self, mock_fetch):
        """Should decompress and return raw HTML after integrity check."""
        original_html = "<html><body>Test page</body></html>"
        compressed = zlib.compress(original_html.encode("utf-8"))
        html_hash = hashlib.sha256(original_html.encode("utf-8")).hexdigest()

        mock_fetch.return_value = {
            "raw_html_compressed": compressed,
            "raw_html_hash": html_hash,
        }

        result = HTMLFetcher.get_snapshot(url_id=1, snapshot_id=42)
        assert result == original_html

    @patch("backend.pipeline.html_fetcher.fetch_one")
    def test_get_snapshot_integrity_failure(self, mock_fetch):
        """Should raise ValueError when decompressed HTML doesn't match hash."""
        original_html = "<html>original</html>"
        compressed = zlib.compress(original_html.encode("utf-8"))

        mock_fetch.return_value = {
            "raw_html_compressed": compressed,
            "raw_html_hash": "wrong_hash_value",
        }

        with pytest.raises(ValueError, match="[Ii]ntegrity"):
            HTMLFetcher.get_snapshot(url_id=1, snapshot_id=42)

    @patch("backend.pipeline.html_fetcher.fetch_one")
    def test_get_snapshot_not_found(self, mock_fetch):
        """Should return None when snapshot doesn't exist."""
        mock_fetch.return_value = None
        result = HTMLFetcher.get_snapshot(url_id=1, snapshot_id=999)
        assert result is None

    @patch("backend.pipeline.html_fetcher.fetch_all")
    def test_list_snapshots(self, mock_fetch):
        """Should return snapshots ordered by snapshot_at DESC."""
        mock_fetch.return_value = [
            {"id": 2, "text_content_hash": "hash2", "raw_html_hash": "rhash2", "snapshot_at": "2026-03-15"},
            {"id": 1, "text_content_hash": "hash1", "raw_html_hash": "rhash1", "snapshot_at": "2026-03-01"},
        ]

        result = HTMLFetcher.list_snapshots(url_id=1)
        assert len(result) == 2
        assert result[0]["id"] == 2

    @patch("backend.pipeline.html_fetcher.fetch_all")
    def test_list_snapshots_empty(self, mock_fetch):
        """Should return empty list when no snapshots exist."""
        mock_fetch.return_value = []
        result = HTMLFetcher.list_snapshots(url_id=1)
        assert result == []


class TestNormalizeText:
    """Tests for normalize_text() using real false-positive fixtures."""

    def test_collapses_whitespace(self):
        """Trailing spaces before parens — Hye Young You case."""
        old = "Pamela Ban and Ju Yeon Park )"
        new = "Pamela Ban and Ju Yeon Park)"
        assert HTMLFetcher.normalize_text(old) == HTMLFetcher.normalize_text(new)

    def test_normalizes_curly_quotes(self):
        """Curly quotes to straight — Lars Svensson case."""
        old = '\u201cSwedish household debt\u201d and \u2018solvency\u2019'
        expected = '"Swedish household debt" and \'solvency\''
        result = HTMLFetcher.normalize_text(old)
        assert result == expected

    def test_collapses_google_sites_word_splitting(self):
        """Google Sites rendering splits digits — Laurence van Lent case."""
        old = "Zhang, 202 6, The Accounting Review (conditionally accepted)"
        new = "Zhang, 2026, The Accounting Review (conditionally accepted)"
        assert HTMLFetcher.normalize_text(old) == HTMLFetcher.normalize_text(new)

    def test_strips_google_sites_boilerplate(self):
        """Google Sites nav/chrome should be stripped."""
        text = "Search this site Embedded Files Skip to main content Skip to navigation Home Research CV"
        result = HTMLFetcher.normalize_text(text)
        assert "Search this site" not in result
        assert "Skip to main content" not in result
        assert "Skip to navigation" not in result
        assert "Embedded Files" not in result
        # Real content preserved
        assert "Home" in result
        assert "Research" in result

    def test_strips_cookie_consent(self):
        """Cookie consent boilerplate should be stripped."""
        text = "Research papers This site uses cookies from Google to deliver its services and to analyze traffic Learn more Got it"
        result = HTMLFetcher.normalize_text(text)
        assert "cookies from Google" not in result
        assert "Learn more Got it" not in result
        assert "Research papers" in result

    def test_boilerplate_removal_with_turkish_i(self):
        """Turkish İ (U+0130) expands under .lower(), must not cause infinite loop."""
        text = "İstanbul Research Google SitesReport abuseGoogle SitesReport abuseThis cookies"
        result = HTMLFetcher.normalize_text(text)
        assert "report abuse" not in result.lower()
        assert "İstanbul" in result

    def test_preserves_real_content_change(self):
        """Maria Silfa case — R&R status update must survive normalization."""
        old = 'How Crisis Reshapes Government Talent with Jacob R. Brown'
        new = 'How Crisis Reshapes Government Talent with Jacob R. Brown (R&R, American Political Science Review)'
        assert HTMLFetcher.normalize_text(old) != HTMLFetcher.normalize_text(new)

    def test_preserves_year_changes(self):
        """Year updates must not be normalized away."""
        old = "Working Paper, 2025"
        new = "Published, 2026"
        assert HTMLFetcher.normalize_text(old) != HTMLFetcher.normalize_text(new)

    def test_preserves_new_paper_title(self):
        """A new paper appearing must produce a different normalized result."""
        old = "Paper A, Paper B"
        new = "Paper A, Paper B, Paper C: New Findings"
        assert HTMLFetcher.normalize_text(old) != HTMLFetcher.normalize_text(new)

    def test_handles_empty_string(self):
        assert HTMLFetcher.normalize_text("") == ""

    def test_handles_whitespace_only(self):
        assert HTMLFetcher.normalize_text("   \n\t  ") == ""

    def test_non_breaking_space_collapsed(self):
        """Non-breaking spaces (\\u00a0) should be treated as whitespace."""
        text = "hello\u00a0\u00a0world"
        assert HTMLFetcher.normalize_text(text) == "hello world"


class TestNormalizationIntegration:
    """Integration: normalize_text is applied before hashing in fetch_and_save_if_changed."""

    def test_whitespace_only_change_not_detected(self):
        """Content differing only in whitespace should hash identically after normalization."""
        old_hash = HTMLFetcher.hash_text_content(HTMLFetcher.normalize_text("Paper A (with Author )"))
        new_hash = HTMLFetcher.hash_text_content(HTMLFetcher.normalize_text("Paper A (with Author)"))
        assert old_hash == new_hash

    def test_quote_only_change_not_detected(self):
        """Content differing only in quote style should hash identically after normalization."""
        old_text = '\u201cA Paper Title\u201d by Smith'
        new_text = '"A Paper Title" by Smith'
        assert HTMLFetcher.hash_text_content(HTMLFetcher.normalize_text(old_text)) == \
               HTMLFetcher.hash_text_content(HTMLFetcher.normalize_text(new_text))

    def test_real_change_still_detected(self):
        """Substantive changes must still produce different hashes."""
        old_text = "Paper A, working_paper"
        new_text = "Paper A, accepted at AER"
        assert HTMLFetcher.hash_text_content(HTMLFetcher.normalize_text(old_text)) != \
               HTMLFetcher.hash_text_content(HTMLFetcher.normalize_text(new_text))


class TestMarkExtractedWithHash:
    """mark_extracted records the hash read at extraction start, not mark time."""

    def test_explicit_hash_is_written(self):
        with patch("backend.pipeline.html_fetcher.execute_query") as mock_exec:
            HTMLFetcher.mark_extracted(7, "abc123")
        query, params = mock_exec.call_args[0]
        assert "extracted_hash = %s" in query
        assert params[1] == "abc123"
        assert params[2] == 7

    def test_no_hash_falls_back_to_content_hash(self):
        """Fallback copies current content_hash when no explicit hash given."""
        with patch("backend.pipeline.html_fetcher.execute_query") as mock_exec:
            HTMLFetcher.mark_extracted(7)
        query, params = mock_exec.call_args[0]
        assert "extracted_hash = content_hash" in query
        assert params[1] == 7


class TestGetExtractionPayload:
    def test_returns_row(self):
        row = {"content": "text", "content_hash": "h1",
               "timestamp": None, "extracted_at": None}
        with patch("backend.pipeline.html_fetcher.fetch_one", return_value=row) as mock_fetch:
            result = HTMLFetcher.get_extraction_payload(7)
        assert result == row
        assert mock_fetch.call_args[0][1] == (7,)

    def test_returns_none_when_no_html(self):
        with patch("backend.pipeline.html_fetcher.fetch_one", return_value=None):
            assert HTMLFetcher.get_extraction_payload(7) is None


class TestGetRawHtml:
    def test_returns_raw_html(self):
        with patch("backend.pipeline.html_fetcher.fetch_one", return_value={"raw_html": "<html>body</html>"}):
            assert HTMLFetcher.get_raw_html(7) == "<html>body</html>"

    def test_returns_none_when_no_row(self):
        with patch("backend.pipeline.html_fetcher.fetch_one", return_value=None):
            assert HTMLFetcher.get_raw_html(7) is None

    def test_returns_none_when_null_raw_html(self):
        with patch("backend.pipeline.html_fetcher.fetch_one", return_value={"raw_html": None}):
            assert HTMLFetcher.get_raw_html(7) is None


class TestUnchangedPathBackfill:
    """The unchanged-hash path must backfill missing bodies (data-quality finding
    2026-06-11: 4,536 prod rows had content_hash but NULL content — restored from
    a metadata-only dump — and extraction looped on no_content forever because
    the matching hash meant the save path never ran)."""

    @patch("backend.pipeline.html_fetcher.execute_query")
    def test_touch_unchanged_backfills_content_and_raw_html(self, mock_execute):
        HTMLFetcher._touch_unchanged(42, "<html>raw</html>", "page text")
        sql, params = mock_execute.call_args[0]
        assert "COALESCE(raw_html" in sql
        assert "content IS NULL OR content = ''" in sql
        assert "timestamp" in sql
        assert params[-1] == 42  # url_id is the WHERE param
        assert "<html>raw</html>" in params
        assert "page text" in params

    @patch("backend.pipeline.html_fetcher.execute_query")
    def test_touch_unchanged_preserves_existing_content(self, mock_execute):
        """Backfill must be conditional (IF/COALESCE), never an unconditional overwrite."""
        HTMLFetcher._touch_unchanged(42, "<html/>", "text")
        sql, _ = mock_execute.call_args[0]
        assert "SET timestamp" in sql
        assert "content = IF(content IS NULL OR content = ''" in sql



class TestRecentFetchWindow:
    """Consecutive scheduled passes must each fetch every URL.

    Prod (Nov-Dec 2026): passes started 24h apart, the previous pass reached
    its URLs 0-3h after it started and the next one reached them sooner, so
    with a 24h window they were all under 24h old: every other pass skipped
    nearly every URL and pages were fetched every 48h.
    """

    @staticmethod
    def _skipped(age_hours, interval_h):
        from datetime import datetime, timedelta, timezone
        fetched_at = datetime.now(timezone.utc) - timedelta(hours=age_hours)
        with patch.dict("os.environ", {"SCRAPE_INTERVAL_HOURS": str(interval_h)}), \
             patch.object(HTMLFetcher, "get_fetch_timestamp", return_value=fetched_at):
            return HTMLFetcher._was_fetched_recently(1)

    @pytest.mark.parametrize("interval_h", [24, 48])
    def test_next_pass_fetches_urls_the_previous_pass_reached_late(self, interval_h):
        # Previous pass reached URL i at offset prev[i] hours after it started;
        # the next pass starts interval_h later and, skipping nothing yet,
        # reaches them at nxt[i]. Prod passes took ~3h, a serial one ~17h.
        prev = [0.0, 1.0, 2.5, 3.0, 11.0]
        nxt = [0.0, 0.1, 0.2, 0.3, 0.5]
        for p, n in zip(prev, nxt):
            age = interval_h + n - p
            assert not self._skipped(age, interval_h), (p, n, age)

    def test_url_fetched_in_the_last_hours_is_still_skipped(self):
        # A manual /api/scrape right after a scheduled pass fetches nothing twice.
        assert self._skipped(1, 24)
        assert self._skipped(11.5, 24)
        assert not self._skipped(12.5, 24)

    def test_never_fetched_url_is_not_skipped(self):
        with patch.object(HTMLFetcher, "get_fetch_timestamp", return_value=None):
            assert not HTMLFetcher._was_fetched_recently(1)

    def test_fetch_and_save_goes_on_to_fetch_a_url_from_the_previous_pass(self):
        from datetime import datetime, timedelta, timezone
        fetched_at = datetime.now(timezone.utc) - timedelta(hours=21)
        with patch.dict("os.environ", {"SCRAPE_INTERVAL_HOURS": "24"}), \
             patch.object(HTMLFetcher, "get_fetch_timestamp", return_value=fetched_at), \
             patch.object(HTMLFetcher, "validate_url_with_pin",
                          return_value=(False, None)) as validate, \
             patch("backend.pipeline.html_fetcher.record_url_fetch_failure"):
            HTMLFetcher.fetch_and_save_if_changed(1, "https://example.com/", 1)
        validate.assert_called_once()


class TestForbiddenResponses:
    """403s: a CDN bot challenge is not retried; the curl fallback logs its outcome."""

    @staticmethod
    def _fetch_403(headers, curl_path="/usr/bin/curl", curl_stdout=None, curl_returncode=0):
        import backend.pipeline.html_fetcher as hf
        resp = MagicMock()
        resp.status_code = 403
        resp.headers = headers
        session = MagicMock()
        session.get.return_value = resp
        run = MagicMock(return_value=MagicMock(returncode=curl_returncode, stdout=curl_stdout or b"",
                                               stderr=b"curl: (6) Could not resolve host"))
        with patch.object(HTMLFetcher, '_rate_limit'), \
             patch.object(HTMLFetcher, '_get_session', return_value=session), \
             patch.object(HTMLFetcher, 'validate_url_with_pin', return_value=(True, "93.184.215.14")), \
             patch.object(hf, '_curl_path', curl_path), \
             patch('subprocess.run', run):
            return HTMLFetcher.fetch_html("https://research.example.edu/en/persons/a-b"), run

    def test_cloudflare_challenge_is_not_retried_with_curl(self, caplog):
        result, run = self._fetch_403({'cf-mitigated': 'challenge', 'Server': 'cloudflare'})
        assert result is None
        run.assert_not_called()
        assert "403 bot challenge (cloudflare) for https://research.example.edu" in caplog.text

    def test_plain_403_without_curl_says_so(self, caplog):
        result, run = self._fetch_403({'Server': 'nginx'}, curl_path=None)
        assert result is None
        run.assert_not_called()
        assert "curl fallback unavailable (curl not installed)" in caplog.text

    def test_image_installs_curl(self):
        """Without the binary the fallback never runs (production, until Dec 2026)."""
        import re
        from pathlib import Path
        dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile.api").read_text()
        assert re.search(r"apt-get install [^\n]*\bcurl\b", dockerfile)

    def test_curl_fallback_success_logs_status(self, caplog):
        import logging
        caplog.set_level(logging.INFO)
        stdout = b"<html><body>Papers</body></html>\n__econ_newsfeed_http_status__=200"
        result, run = self._fetch_403({'Server': 'nginx'}, curl_stdout=stdout)
        assert result == "<html><body>Papers</body></html>"
        assert "--write-out" in run.call_args[0][0]
        assert "curl fallback fetched https://research.example.edu/en/persons/a-b: HTTP 200" in caplog.text

    def test_curl_error_page_is_not_returned(self, caplog):
        """curl exits 0 on an HTTP error; its 403 page must not become the page."""
        stdout = b"<html>Forbidden</html>\n__econ_newsfeed_http_status__=403"
        result, _ = self._fetch_403({'Server': 'nginx'}, curl_stdout=stdout)
        assert result is None
        assert "curl fallback failed for https://research.example.edu/en/persons/a-b: HTTP 403" in caplog.text

    def test_curl_exit_code_is_logged(self, caplog):
        result, _ = self._fetch_403({'Server': 'nginx'}, curl_returncode=6)
        assert result is None
        assert "curl fallback failed for https://research.example.edu/en/persons/a-b (exit 6)" in caplog.text

    def test_split_curl_status(self):
        from backend.pipeline.html_fetcher import _split_curl_status
        assert _split_curl_status(b"a\nb\n__econ_newsfeed_http_status__=404") == (b"a\nb", 404)
        assert _split_curl_status(b"no marker") == (b"no marker", None)
        assert _split_curl_status(b"x\n__econ_newsfeed_http_status__=000") == (b"x", 0)

    def test_curl_lookup_is_cached(self):
        import backend.pipeline.html_fetcher as hf
        with patch.object(hf, '_curl_path', False), \
             patch('shutil.which', return_value=None) as which:
            assert hf.curl_available() is False
            assert hf.curl_available() is False
        which.assert_called_once_with("curl")
