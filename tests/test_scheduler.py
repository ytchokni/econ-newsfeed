"""Tests for backend.pipeline.scheduler.run_scrape_job() and related helpers.

Covers the scrape orchestration logic: locking, log creation/update,
URL processing with change detection, error handling, and lock release.
All external dependencies (DB, network, LLM) are mocked.
"""
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch, call

import pytest

import backend.pipeline.scheduler
scheduler = backend.pipeline.scheduler
from backend.pipeline.scheduler import (
    run_scrape_job, create_scrape_log, update_scrape_log,
    _cleanup_stale_scrape_logs,
    _enrichment_worker_loop, start_enrichment_worker, stop_enrichment_worker,
    _extraction_worker_loop, start_extraction_worker, stop_extraction_worker,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_persisted_extraction_failures():
    """The worker persists page failures (record_extraction_failure); these
    tests exercise the in-process guard without a database."""
    with patch("backend.pipeline.scheduler.record_extraction_failure", return_value=None):
        yield


def _make_url_row(url_id=1, researcher_id=10, url="https://example.com/pubs",
                  page_type="PUBLICATIONS"):
    """Return a dict that mimics Researcher.get_all_researcher_urls() rows."""
    return {
        "id": url_id,
        "researcher_id": researcher_id,
        "url": url,
        "page_type": page_type,
    }


def _base_patches():
    """Return a dict of common patch targets pre-configured with safe defaults."""
    return {
        "acquire": patch("backend.pipeline.scheduler._acquire_db_lock", return_value=MagicMock(name="lock_conn")),
        "release": patch("backend.pipeline.scheduler._release_db_lock"),
        "create_log": patch("backend.pipeline.scheduler.create_scrape_log", return_value=42),
        "update_log": patch("backend.pipeline.scheduler.update_scrape_log"),
        "update_progress": patch("backend.pipeline.scheduler._update_progress"),
        "get_urls": patch("backend.pipeline.scheduler.Researcher.get_all_researcher_urls", return_value=[]),
        "validate": patch("backend.pipeline.scheduler._validate_draft_urls"),
        "fetch": patch("backend.pipeline.scheduler.HTMLFetcher.fetch_and_save_if_changed", return_value=False),
        "fetch_one": patch("backend.pipeline.scheduler.fetch_one", return_value=None),
        "mark_checked": patch("backend.pipeline.scheduler._mark_urls_checked"),
    }


# ---------------------------------------------------------------------------
# 1. Happy path
# ---------------------------------------------------------------------------

class TestRunScrapeJobHappyPath:
    """Full scrape completes with no errors; log status is 'completed'."""

    def test_happy_path_no_urls(self):
        """Scrape with zero URLs still creates log and marks completed."""
        patches = _base_patches()
        mocks = {name: p.start() for name, p in patches.items()}
        try:
            run_scrape_job()

            mocks["acquire"].assert_called_once()
            mocks["create_log"].assert_called_once()
            mocks["update_log"].assert_called_once_with(42, "completed", 0, 0)
            mocks["validate"].assert_called_once()
            mocks["release"].assert_called_once()
        finally:
            for p in patches.values():
                p.stop()

    def test_scrape_does_not_call_enrichment(self):
        """run_scrape_job no longer triggers OpenAlex enrichment."""
        patches = _base_patches()
        mocks = {name: p.start() for name, p in patches.items()}
        try:
            with patch("backend.enrichment.openalex.enrich_new_publications") as mock_enrich:
                run_scrape_job()
                mock_enrich.assert_not_called()
        finally:
            for p in patches.values():
                p.stop()

    def test_happy_path_with_changed_url(self):
        """A changed URL increments urls_changed; no extraction happens in the scrape job."""
        patches = _base_patches()
        patches["get_urls"] = patch(
            "backend.pipeline.scheduler.Researcher.get_all_researcher_urls",
            return_value=[_make_url_row()])
        patches["fetch"] = patch(
            "backend.pipeline.scheduler.HTMLFetcher.fetch_and_save_if_changed", return_value=True)
        mocks = {name: p.start() for name, p in patches.items()}
        try:
            run_scrape_job()
        finally:
            for p in patches.values():
                p.stop()
        args = mocks["update_log"].call_args[0]
        assert args[1] == "completed"
        assert args[2] == 1  # urls_checked
        assert args[3] == 1  # urls_changed


# ---------------------------------------------------------------------------
# 2. Lock already held
# ---------------------------------------------------------------------------

class TestLockAlreadyHeld:
    """When the advisory lock cannot be acquired, scrape is skipped entirely."""

    def test_skips_when_lock_unavailable(self):
        with patch("backend.pipeline.scheduler._acquire_db_lock", return_value=None) as mock_acq, \
             patch("backend.pipeline.scheduler.create_scrape_log") as mock_log, \
             patch("backend.pipeline.scheduler._release_db_lock") as mock_rel:

            run_scrape_job()

            mock_acq.assert_called_once()
            mock_log.assert_not_called()
            mock_rel.assert_not_called()


# ---------------------------------------------------------------------------
# 2b. Lock connection keepalive
# ---------------------------------------------------------------------------

class TestLockConnectionKeepalive:
    """The lock connection idles while held — it must outlive MySQL's default
    8h wait_timeout or the lock drops mid-scrape and the zombie cleanup
    falsely fails the live scrape row."""

    @patch("backend.pipeline.scheduler.mysql.connector.connect")
    def test_acquire_raises_session_wait_timeout(self, mock_connect):
        cursor = mock_connect.return_value.cursor.return_value
        cursor.fetchone.return_value = (1,)

        conn = backend.pipeline.scheduler._acquire_db_lock()

        assert conn is mock_connect.return_value
        executed = [c.args[0] for c in cursor.execute.call_args_list]
        assert any("wait_timeout" in q for q in executed)
        # keepalive must be set before the lock is taken
        assert "wait_timeout" in executed[0]
        assert "GET_LOCK" in executed[1]

    def test_keepalive_replaces_dead_scrape_lock_connection(self):
        old_conn = MagicMock(name="old_lock_conn")
        new_conn = MagicMock(name="new_lock_conn")
        old_conn.ping.side_effect = RuntimeError("connection died")
        backend.pipeline.scheduler._lock_conn = old_conn

        try:
            with patch.object(backend.pipeline.scheduler._keepalive_stop, "wait", side_effect=[False, True]), \
                 patch("backend.pipeline.scheduler._reacquire_lock", return_value=new_conn):
                backend.pipeline.scheduler._lock_keepalive_loop()

            assert backend.pipeline.scheduler._lock_conn is new_conn
            assert backend.pipeline.scheduler._scrape_lock_lost is False
            old_conn.close.assert_called_once()
        finally:
            backend.pipeline.scheduler._lock_conn = None
            backend.pipeline.scheduler._scrape_lock_lost = False

    def test_keepalive_marks_scrape_lock_lost_when_reacquire_fails(self):
        old_conn = MagicMock(name="old_lock_conn")
        old_conn.ping.side_effect = RuntimeError("connection died")
        backend.pipeline.scheduler._lock_conn = old_conn

        try:
            with patch.object(backend.pipeline.scheduler._keepalive_stop, "wait", side_effect=[False, True]), \
                 patch("backend.pipeline.scheduler._reacquire_lock", return_value=None):
                backend.pipeline.scheduler._lock_keepalive_loop()

            assert backend.pipeline.scheduler._lock_conn is None
            assert backend.pipeline.scheduler._scrape_lock_lost is True
            old_conn.close.assert_called_once()
        finally:
            backend.pipeline.scheduler._lock_conn = None
            backend.pipeline.scheduler._scrape_lock_lost = False

    def test_scheduler_connection_loss_exits_without_reacquiring(self):
        old_conn = MagicMock()
        old_conn.ping.side_effect = RuntimeError("connection died")
        with patch.object(scheduler, '_scheduler_lock_conn', old_conn), \
             patch.object(scheduler, '_lock_conn', None), \
             patch.object(scheduler._keepalive_stop, 'wait', return_value=False), \
             patch.object(scheduler, '_exit_without_scheduler_lease') as exit_worker, \
             patch.object(scheduler, '_reacquire_lock') as reacquire:
            scheduler._lock_keepalive_loop()
        exit_worker.assert_called_once()
        reacquire.assert_not_called()

    def test_lease_loss_stops_workers_even_if_pausing_dispatch_fails(self):
        fake_scheduler = MagicMock()
        fake_scheduler.pause.side_effect = RuntimeError("dispatcher failed")
        with patch.object(scheduler, '_scheduler', fake_scheduler), \
             patch.object(scheduler, '_enrichment_stop_event') as enrichment, \
             patch.object(scheduler, '_extraction_stop_event') as extraction, \
             patch.object(scheduler, '_keepalive_stop') as keepalive, \
             patch.object(scheduler.os, '_exit', side_effect=SystemExit(1)) as exit_process:
            with pytest.raises(SystemExit):
                scheduler._exit_without_scheduler_lease()
        enrichment.set.assert_called_once()
        extraction.set.assert_called_once()
        keepalive.set.assert_called_once()
        exit_process.assert_called_once_with(1)


# ---------------------------------------------------------------------------
# 3. Error propagation — log updated to "failed"
# ---------------------------------------------------------------------------

class TestErrorPropagation:
    """If an unhandled exception occurs, the scrape log is marked 'failed'."""

    def test_exception_in_get_urls_marks_failed(self):
        patches = _base_patches()
        patches["get_urls"] = patch(
            "backend.pipeline.scheduler.Researcher.get_all_researcher_urls",
            side_effect=RuntimeError("DB connection lost"),
        )
        mocks = {name: p.start() for name, p in patches.items()}
        try:
            run_scrape_job()

            mocks["update_log"].assert_called_once_with(
                42, "failed", error_message="RuntimeError: DB connection lost"
            )
        finally:
            for p in patches.values():
                p.stop()

    def test_exception_before_log_created(self):
        """If create_scrape_log itself fails, update_scrape_log is NOT called
        (because log_id is None)."""
        patches = _base_patches()
        patches["create_log"] = patch(
            "backend.pipeline.scheduler.create_scrape_log", side_effect=RuntimeError("insert failed"),
        )
        mocks = {name: p.start() for name, p in patches.items()}
        try:
            run_scrape_job()

            mocks["update_log"].assert_not_called()
            # Lock should still be released
            mocks["release"].assert_called_once()
        finally:
            for p in patches.values():
                p.stop()


# ---------------------------------------------------------------------------
# 4. Lock release on error
# ---------------------------------------------------------------------------

class TestLockReleaseOnError:
    """The advisory lock must always be released, even when the scrape fails."""

    def test_lock_released_on_exception(self):
        lock_conn = MagicMock(name="lock_conn")
        patches = _base_patches()
        patches["acquire"] = patch("backend.pipeline.scheduler._acquire_db_lock", return_value=lock_conn)
        patches["get_urls"] = patch(
            "backend.pipeline.scheduler.Researcher.get_all_researcher_urls",
            side_effect=RuntimeError("boom"),
        )
        mocks = {name: p.start() for name, p in patches.items()}
        try:
            run_scrape_job()

            mocks["release"].assert_called_once_with(lock_conn)
        finally:
            for p in patches.values():
                p.stop()

    def test_lock_released_on_success(self):
        lock_conn = MagicMock(name="lock_conn")
        patches = _base_patches()
        patches["acquire"] = patch("backend.pipeline.scheduler._acquire_db_lock", return_value=lock_conn)
        mocks = {name: p.start() for name, p in patches.items()}
        try:
            run_scrape_job()

            mocks["release"].assert_called_once_with(lock_conn)
        finally:
            for p in patches.values():
                p.stop()

    def test_releases_reacquired_lock_connection_on_success(self):
        original_conn = MagicMock(name="original_lock_conn")
        replacement_conn = MagicMock(name="replacement_lock_conn")

        def replace_lock_conn(**_kwargs):
            backend.pipeline.scheduler._lock_conn = replacement_conn
            return []

        patches = _base_patches()
        patches["acquire"] = patch("backend.pipeline.scheduler._acquire_db_lock", return_value=original_conn)
        patches["get_urls"] = patch(
            "backend.pipeline.scheduler.Researcher.get_all_researcher_urls",
            side_effect=replace_lock_conn,
        )
        mocks = {name: p.start() for name, p in patches.items()}
        try:
            run_scrape_job()

            mocks["release"].assert_called_once_with(replacement_conn)
        finally:
            backend.pipeline.scheduler._lock_conn = None
            for p in patches.values():
                p.stop()

    def test_lost_lock_aborts_before_draft_validation(self):
        lock_conn = MagicMock(name="lock_conn")
        url = _make_url_row()

        def lose_lock(*args, **kwargs):
            with backend.pipeline.scheduler._lock_conn_guard:
                backend.pipeline.scheduler._lock_conn = None
                backend.pipeline.scheduler._scrape_lock_lost = True
            return False

        patches = _base_patches()
        patches["acquire"] = patch("backend.pipeline.scheduler._acquire_db_lock", return_value=lock_conn)
        patches["get_urls"] = patch(
            "backend.pipeline.scheduler.Researcher.get_all_researcher_urls",
            return_value=[url],
        )
        patches["fetch"] = patch(
            "backend.pipeline.scheduler.HTMLFetcher.fetch_and_save_if_changed",
            side_effect=lose_lock,
        )
        mocks = {name: p.start() for name, p in patches.items()}
        try:
            run_scrape_job()

            mocks["validate"].assert_not_called()
            assert mocks["update_log"].call_args[0][1] == "failed"
            assert "Scrape advisory lock was lost" in mocks["update_log"].call_args.kwargs["error_message"]
            mocks["release"].assert_not_called()
        finally:
            backend.pipeline.scheduler._lock_conn = None
            backend.pipeline.scheduler._scrape_lock_lost = False
            for p in patches.values():
                p.stop()

    def test_lock_released_on_validate_error(self):
        """Even if _validate_draft_urls raises, lock is still released."""
        lock_conn = MagicMock(name="lock_conn")
        patches = _base_patches()
        patches["acquire"] = patch("backend.pipeline.scheduler._acquire_db_lock", return_value=lock_conn)
        patches["validate"] = patch(
            "backend.pipeline.scheduler._validate_draft_urls", side_effect=RuntimeError("validation exploded"),
        )
        mocks = {name: p.start() for name, p in patches.items()}
        try:
            run_scrape_job()

            mocks["release"].assert_called_once_with(lock_conn)
            # Should have been marked failed because the exception bubbles up
            mocks["update_log"].assert_called_once()
            args = mocks["update_log"].call_args
            assert args[0][1] == "failed"
        finally:
            for p in patches.values():
                p.stop()


# ---------------------------------------------------------------------------
# 5. URL processing — changed vs unchanged
# ---------------------------------------------------------------------------

class TestURLProcessing:
    """Changed URLs trigger extraction; unchanged URLs do not."""

    def test_per_url_exception_continues_to_next(self):
        """An exception processing one URL should not abort the whole scrape."""
        url1 = _make_url_row(url_id=1, url="https://example.com/a")
        url2 = _make_url_row(url_id=2, url="https://example.com/b")

        patches = _base_patches()
        patches["get_urls"] = patch(
            "backend.pipeline.scheduler.Researcher.get_all_researcher_urls", return_value=[url1, url2]
        )
        patches["fetch"] = patch(
            "backend.pipeline.scheduler.HTMLFetcher.fetch_and_save_if_changed",
            side_effect=[RuntimeError("timeout"), False],
        )
        mocks = {name: p.start() for name, p in patches.items()}
        try:
            run_scrape_job()

            # fetch was attempted for both urls; url1 raised, url2 succeeded
            assert mocks["fetch"].call_count == 2
            # Log should show completed (per-URL errors are caught)
            args = mocks["update_log"].call_args[0]
            assert args[1] == "completed"
            assert args[2] == 2  # urls_checked
        finally:
            for p in patches.values():
                p.stop()


# ---------------------------------------------------------------------------
# 6. create_scrape_log / update_scrape_log
# ---------------------------------------------------------------------------

class TestCreateScrapeLog:
    """Basic coverage for the create_scrape_log helper."""

    @patch("backend.pipeline.scheduler.execute_query", return_value=7)
    def test_returns_inserted_id(self, mock_exec):
        result = create_scrape_log()
        assert result == 7
        mock_exec.assert_called_once()
        query_arg = mock_exec.call_args[0][0]
        assert "INSERT INTO scrape_log" in query_arg


class TestUpdateScrapeLog:
    """Basic coverage for the update_scrape_log helper."""

    @patch("backend.pipeline.scheduler.execute_query")
    @patch("backend.pipeline.scheduler.fetch_one", return_value={
        "prompt_total": 1500, "completion_total": 300,
    })
    def test_updates_with_token_totals(self, mock_fetch, mock_exec):
        update_scrape_log(42, "completed", urls_checked=5, urls_changed=2, pubs_extracted=10)

        mock_fetch.assert_called_once()
        assert "llm_usage" in mock_fetch.call_args[0][0]

        mock_exec.assert_called_once()
        params = mock_exec.call_args[0][1]
        # prompt_tokens_total and completion_tokens_total should be in the params
        assert 1500 in params
        assert 300 in params
        assert 42 in params  # log_id

    @patch("backend.pipeline.scheduler.execute_query")
    @patch("backend.pipeline.scheduler.fetch_one", return_value=None)
    def test_handles_no_token_row(self, mock_fetch, mock_exec):
        """When fetch_one returns None (no llm_usage rows), totals default to 0."""
        update_scrape_log(42, "failed", error_message="kaboom")

        mock_exec.assert_called_once()
        params = mock_exec.call_args[0][1]
        # prompt_tokens_total=0, completion_tokens_total=0
        assert 0 in params
        assert "kaboom" in params

    @patch("backend.pipeline.scheduler.execute_query")
    @patch("backend.pipeline.scheduler.fetch_one", return_value={
        "prompt_total": 0, "completion_total": 0,
    })
    def test_extraction_errors_parameter(self, mock_fetch, mock_exec):
        """extraction_errors is written to the scrape_log query."""
        update_scrape_log(42, "completed", extraction_errors=5)
        params = mock_exec.call_args[0][1]
        assert 5 in params


# ---------------------------------------------------------------------------
# 7. Scrape job is fetch-only
# ---------------------------------------------------------------------------

class TestScrapeJobIsFetchOnly:
    def test_scrape_never_calls_llm_extraction(self):
        """run_scrape_job must not extract — the worker owns extraction."""
        patches = _base_patches()
        patches["get_urls"] = patch(
            "backend.pipeline.scheduler.Researcher.get_all_researcher_urls",
            return_value=[_make_url_row()])
        patches["fetch"] = patch(
            "backend.pipeline.scheduler.HTMLFetcher.fetch_and_save_if_changed", return_value=True)
        mocks = {name: p.start() for name, p in patches.items()}
        try:
            with patch("backend.pipeline.publication.Publication.try_extract_publications") as mock_llm:
                run_scrape_job()
                mock_llm.assert_not_called()
        finally:
            for p in patches.values():
                p.stop()


# ---------------------------------------------------------------------------
# 8. Stale scrape_log cleanup
# ---------------------------------------------------------------------------

class TestStaleLogCleanup:
    """Verify zombie running scrape_log entries get cleaned up."""

    @patch("backend.pipeline.scheduler.is_scrape_running", return_value=False)
    @patch("backend.pipeline.scheduler.execute_query")
    def test_lock_free_marks_running_entries_as_failed(self, mock_exec, mock_lock):
        mock_exec.return_value = 2

        _cleanup_stale_scrape_logs()

        mock_exec.assert_called_once()
        query = mock_exec.call_args[0][0]
        assert "UPDATE scrape_log" in query
        assert "status = 'failed'" in query
        assert "INTERVAL 5 MINUTE" in query

    @patch("backend.pipeline.scheduler.is_scrape_running", return_value=True)
    @patch("backend.pipeline.scheduler.execute_query")
    def test_lock_held_spares_newest_running_entry(self, mock_exec, mock_lock):
        mock_exec.return_value = 1

        _cleanup_stale_scrape_logs()

        mock_exec.assert_called_once()
        query = mock_exec.call_args[0][0]
        assert "MAX(id)" in query
        assert "status = 'failed'" in query

    @patch("backend.pipeline.scheduler.is_scrape_running", return_value=False)
    @patch("backend.pipeline.scheduler.execute_query")
    def test_skips_when_none_stale(self, mock_exec, mock_lock):
        mock_exec.return_value = 0

        _cleanup_stale_scrape_logs()

        mock_exec.assert_called_once()


# ---------------------------------------------------------------------------
# 9. Enrichment worker
# ---------------------------------------------------------------------------

class TestEnrichmentWorkerLoop:
    """Tests for the continuous enrichment background worker."""

    def setup_method(self):
        """Clear the stop event before each test."""
        import backend.pipeline.scheduler
        backend.pipeline.scheduler._enrichment_stop_event.clear()

    def test_enriches_and_sleeps_when_papers_found(self):
        """Worker calls enrich_new_publications, then sleeps IDLE interval."""
        call_count = [0]
        def enrich_then_stop(limit):
            call_count[0] += 1
            if call_count[0] >= 2:
                import backend.pipeline.scheduler
                backend.pipeline.scheduler._enrichment_stop_event.set()
            return 5

        with patch("backend.enrichment.openalex.enrich_new_publications", side_effect=enrich_then_stop) as mock_enrich, \
             patch("backend.pipeline.scheduler._ENRICHMENT_IDLE_SECONDS", 0), \
             patch("backend.pipeline.scheduler._ENRICHMENT_BACKOFF_SECONDS", 0):
            _enrichment_worker_loop()

        assert mock_enrich.call_count == 2

    def test_sleeps_idle_interval_when_no_papers(self):
        """Worker sleeps the idle interval when no papers to enrich."""
        call_count = [0]
        def enrich_then_stop(limit):
            call_count[0] += 1
            if call_count[0] >= 1:
                import backend.pipeline.scheduler
                backend.pipeline.scheduler._enrichment_stop_event.set()
            return 0

        with patch("backend.enrichment.openalex.enrich_new_publications", side_effect=enrich_then_stop), \
             patch("backend.pipeline.scheduler._ENRICHMENT_IDLE_SECONDS", 0), \
             patch("backend.pipeline.scheduler._ENRICHMENT_BACKOFF_SECONDS", 0):
            _enrichment_worker_loop()

    def test_backs_off_on_consecutive_errors(self):
        """Worker extends sleep after consecutive failures."""
        call_count = [0]
        def fail_then_stop(limit):
            call_count[0] += 1
            if call_count[0] >= 6:
                import backend.pipeline.scheduler
                backend.pipeline.scheduler._enrichment_stop_event.set()
                return 0
            raise RuntimeError("OpenAlex down")

        with patch("backend.enrichment.openalex.enrich_new_publications", side_effect=fail_then_stop) as mock_enrich, \
             patch("backend.pipeline.scheduler._ENRICHMENT_BACKOFF_THRESHOLD", 3), \
             patch("backend.pipeline.scheduler._ENRICHMENT_IDLE_SECONDS", 0), \
             patch("backend.pipeline.scheduler._ENRICHMENT_BACKOFF_SECONDS", 0):
            _enrichment_worker_loop()

        assert mock_enrich.call_count == 6

    def test_resets_backoff_on_success(self):
        """Consecutive failure count resets after a successful enrichment."""
        call_count = [0]
        def fail_succeed_stop(limit):
            call_count[0] += 1
            if call_count[0] <= 2:
                raise RuntimeError("transient error")
            if call_count[0] == 3:
                return 5
            if call_count[0] <= 5:
                raise RuntimeError("transient error again")
            import backend.pipeline.scheduler
            backend.pipeline.scheduler._enrichment_stop_event.set()
            return 0

        with patch("backend.enrichment.openalex.enrich_new_publications", side_effect=fail_succeed_stop), \
             patch("backend.pipeline.scheduler._ENRICHMENT_IDLE_SECONDS", 0), \
             patch("backend.pipeline.scheduler._ENRICHMENT_BACKOFF_SECONDS", 0):
            _enrichment_worker_loop()


class TestStartStopEnrichmentWorker:
    """Tests for starting and stopping the enrichment worker thread."""

    def teardown_method(self):
        import backend.pipeline.scheduler
        backend.pipeline.scheduler._enrichment_thread = None
        backend.pipeline.scheduler._enrichment_stop_event.clear()

    def test_start_creates_daemon_thread(self):
        """start_enrichment_worker creates a daemon thread."""
        with patch("backend.pipeline.scheduler.threading.Thread") as mock_thread_cls:
            mock_thread = MagicMock()
            mock_thread_cls.return_value = mock_thread

            start_enrichment_worker()

            mock_thread_cls.assert_called_once()
            assert mock_thread_cls.call_args[1]["daemon"] is True
            mock_thread.start.assert_called_once()

    def test_start_is_idempotent(self):
        """Calling start twice doesn't create a second thread."""
        import backend.pipeline.scheduler
        backend.pipeline.scheduler._enrichment_thread = MagicMock(is_alive=MagicMock(return_value=True))
        with patch("backend.pipeline.scheduler.threading.Thread") as mock_thread_cls:
            start_enrichment_worker()
            mock_thread_cls.assert_not_called()

    def test_stop_sets_event_and_joins(self):
        """stop_enrichment_worker signals the thread and waits for it."""
        import backend.pipeline.scheduler
        mock_thread = MagicMock()
        backend.pipeline.scheduler._enrichment_thread = mock_thread

        stop_enrichment_worker()

        assert backend.pipeline.scheduler._enrichment_stop_event.is_set()
        mock_thread.join.assert_called_once_with(timeout=30)
        assert backend.pipeline.scheduler._enrichment_thread is None

    def test_stop_when_not_running_is_noop(self):
        """stop_enrichment_worker does nothing if no thread is running."""
        import backend.pipeline.scheduler
        backend.pipeline.scheduler._enrichment_thread = None
        stop_enrichment_worker()  # should not raise


class TestSchedulerStartsEnrichmentWorker:
    """Enrichment worker starts/stops with the scheduler when enabled."""

    def teardown_method(self):
        import backend.pipeline.scheduler
        backend.pipeline.scheduler._scheduler = None
        backend.pipeline.scheduler._scheduler_lock_conn = None

    def test_starts_enrichment_worker_when_enabled(self):
        """start_scheduler starts the enrichment worker if ENRICHMENT_WORKER_ENABLED=true."""
        import backend.pipeline.scheduler
        with patch("backend.pipeline.scheduler.mysql.connector.connect") as mock_connect, \
             patch("backend.pipeline.scheduler._cleanup_stale_scrape_logs"), \
             patch("backend.pipeline.scheduler.BackgroundScheduler") as mock_bg, \
             patch("backend.pipeline.scheduler.start_enrichment_worker") as mock_start_worker, \
             patch("backend.pipeline.scheduler.signal.signal"), \
             patch.object(scheduler, 'ENRICHMENT_WORKER_ENABLED', True), \
             patch.object(scheduler, '_scheduler', None), \
             patch.object(scheduler, '_scheduler_lock_conn', None):

            mock_conn = MagicMock()
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = (1,)
            mock_conn.cursor.return_value = mock_cursor
            mock_connect.return_value = mock_conn

            from backend.pipeline.scheduler import start_scheduler
            start_scheduler()

            mock_start_worker.assert_called_once()

    def test_skips_enrichment_worker_when_disabled(self):
        """start_scheduler does NOT start enrichment worker if ENRICHMENT_WORKER_ENABLED=false."""
        import backend.pipeline.scheduler
        with patch("backend.pipeline.scheduler.mysql.connector.connect") as mock_connect, \
             patch("backend.pipeline.scheduler._cleanup_stale_scrape_logs"), \
             patch("backend.pipeline.scheduler.BackgroundScheduler") as mock_bg, \
             patch("backend.pipeline.scheduler.start_enrichment_worker") as mock_start_worker, \
             patch("backend.pipeline.scheduler.signal.signal"), \
             patch.object(scheduler, 'ENRICHMENT_WORKER_ENABLED', False), \
             patch.object(scheduler, '_scheduler', None), \
             patch.object(scheduler, '_scheduler_lock_conn', None):

            mock_conn = MagicMock()
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = (1,)
            mock_conn.cursor.return_value = mock_cursor
            mock_connect.return_value = mock_conn

            from backend.pipeline.scheduler import start_scheduler
            start_scheduler()

            mock_start_worker.assert_not_called()

    def test_shutdown_stops_enrichment_worker(self):
        """shutdown_scheduler also stops the enrichment worker."""
        import backend.pipeline.scheduler
        with patch("backend.pipeline.scheduler.stop_enrichment_worker") as mock_stop_worker:
            backend.pipeline.scheduler._scheduler = MagicMock()
            backend.pipeline.scheduler._scheduler_lock_conn = MagicMock()

            from backend.pipeline.scheduler import shutdown_scheduler
            shutdown_scheduler()

            mock_stop_worker.assert_called_once()


# ---------------------------------------------------------------------------
# 11. Extraction worker
# ---------------------------------------------------------------------------

def _outcome(status, pubs_count=0):
    from backend.pipeline.extraction import ExtractionOutcome
    return ExtractionOutcome(status, pubs_count=pubs_count)


class TestExtractionWorkerLoop:
    """Tests for the continuous extraction background worker."""

    def setup_method(self):
        backend.pipeline.scheduler._extraction_stop_event.clear()

    def teardown_method(self):
        backend.pipeline.scheduler._extraction_stop_event.clear()

    def test_processes_pending_urls(self):
        rows = [_make_url_row(url_id=1), _make_url_row(url_id=2)]
        processed = []

        def fake_extract(row, scrape_log_id=None):
            processed.append(row["id"])
            if len(processed) >= 2:
                backend.pipeline.scheduler._extraction_stop_event.set()
            return _outcome("extracted", pubs_count=3)

        with patch("backend.pipeline.scheduler.get_urls_needing_extraction", return_value=rows), \
             patch("backend.pipeline.extraction.extract_one_url", side_effect=fake_extract), \
             patch.object(scheduler, "_EXTRACTION_DELAY_SECONDS", 0):
            _extraction_worker_loop()

        assert processed == [1, 2]

    def test_idles_when_queue_empty(self):
        calls = [0]

        def empty_then_stop(**_kwargs):
            calls[0] += 1
            if calls[0] >= 2:
                backend.pipeline.scheduler._extraction_stop_event.set()
            return []

        waits = []

        def record_wait(timeout=None):
            waits.append(timeout)
            return backend.pipeline.scheduler._extraction_stop_event.is_set()

        with patch("backend.pipeline.scheduler.get_urls_needing_extraction", side_effect=empty_then_stop), \
             patch.object(backend.pipeline.scheduler._extraction_stop_event, "wait", side_effect=record_wait):
            _extraction_worker_loop()

        assert backend.pipeline.scheduler._EXTRACTION_IDLE_SECONDS in waits

    def test_skips_url_after_max_failures(self):
        """A URL that fails 3 times is excluded until its cooldown expires."""
        rows = [_make_url_row(url_id=1)]
        attempts = [0]
        scans = [0]

        def failing(row, scrape_log_id=None):
            attempts[0] += 1
            return _outcome("failed")

        def get_queue(**_kwargs):
            scans[0] += 1
            if scans[0] >= 6:
                backend.pipeline.scheduler._extraction_stop_event.set()
            return rows

        with patch("backend.pipeline.scheduler.get_urls_needing_extraction", side_effect=get_queue), \
             patch("backend.pipeline.extraction.extract_one_url", side_effect=failing), \
             patch.object(scheduler, "_EXTRACTION_DELAY_SECONDS", 0), \
             patch.object(scheduler, "_EXTRACTION_IDLE_SECONDS", 0):
            _extraction_worker_loop()

        assert attempts[0] == 3  # 4th+ scans filter the URL out

    def test_page_failures_do_not_pause_unrelated_successful_pages(self):
        rows = [_make_url_row(url_id=i) for i in range(1, 13)]
        count = [0]

        def failing(row, scrape_log_id=None):
            count[0] += 1
            if count[0] >= 12:
                backend.pipeline.scheduler._extraction_stop_event.set()
                return _outcome("extracted", pubs_count=1)
            return _outcome("failed")

        waits = []

        def record_wait(timeout=None):
            waits.append(timeout)
            return backend.pipeline.scheduler._extraction_stop_event.is_set()

        with patch("backend.pipeline.scheduler.get_urls_needing_extraction", return_value=rows), \
             patch("backend.pipeline.extraction.extract_one_url", side_effect=failing), \
             patch.object(scheduler, "_EXTRACTION_MAX_URL_FAILURES", 99), \
             patch.object(backend.pipeline.scheduler._extraction_stop_event, "wait", side_effect=record_wait):
            _extraction_worker_loop()

        assert count[0] == 12
        assert waits == [backend.pipeline.scheduler._EXTRACTION_DELAY_SECONDS] * 12

    def test_successful_page_continues_without_global_backoff(self):
        rows = [_make_url_row(url_id=i) for i in range(1, 5)]
        count = [0]

        def fail_fail_succeed(row, scrape_log_id=None):
            count[0] += 1
            if count[0] >= 4:
                backend.pipeline.scheduler._extraction_stop_event.set()
            if count[0] == 3:
                return _outcome("extracted", pubs_count=1)
            return _outcome("failed")

        waits = []

        def record_wait(timeout=None):
            waits.append(timeout)
            return backend.pipeline.scheduler._extraction_stop_event.is_set()

        with patch("backend.pipeline.scheduler.get_urls_needing_extraction", return_value=rows), \
             patch("backend.pipeline.extraction.extract_one_url", side_effect=fail_fail_succeed), \
             patch.object(scheduler, "_EXTRACTION_MAX_URL_FAILURES", 99), \
             patch.object(backend.pipeline.scheduler._extraction_stop_event, "wait", side_effect=record_wait):
            _extraction_worker_loop()

        assert backend.pipeline.scheduler._EXTRACTION_BACKOFF_SECONDS not in waits

    def test_unexpected_exception_counts_as_failure(self):
        rows = [_make_url_row(url_id=1)]
        count = [0]

        def exploding(row, scrape_log_id=None):
            count[0] += 1
            if count[0] >= 2:
                backend.pipeline.scheduler._extraction_stop_event.set()
            raise RuntimeError("DB down")

        with patch("backend.pipeline.scheduler.get_urls_needing_extraction", return_value=rows), \
             patch("backend.pipeline.extraction.extract_one_url", side_effect=exploding), \
             patch.object(scheduler, "_EXTRACTION_DELAY_SECONDS", 0), \
             patch.object(scheduler, "_EXTRACTION_IDLE_SECONDS", 0), \
             patch.object(scheduler, "_EXTRACTION_MAX_URL_FAILURES", 99):
            _extraction_worker_loop()  # must not raise

        assert count[0] == 2


class TestStartStopExtractionWorker:
    def test_start_creates_daemon_thread(self):
        with patch("backend.pipeline.scheduler.threading.Thread") as mock_thread_cls, \
             patch.object(scheduler, "_EXTRACTION_CONCURRENCY", 1):
            mock_thread = MagicMock()
            mock_thread_cls.return_value = mock_thread

            start_extraction_worker()

            mock_thread_cls.assert_called_once()
            assert mock_thread_cls.call_args[1]["daemon"] is True
            assert mock_thread_cls.call_args[1]["name"] == "extraction-worker"
            mock_thread.start.assert_called_once()

            backend.pipeline.scheduler._extraction_thread = None
            backend.pipeline.scheduler._extraction_threads = []
            backend.pipeline.scheduler._extraction_stop_event.clear()

    def test_start_runs_parallel_loops_sharing_claims(self):
        with patch("backend.pipeline.scheduler.threading.Thread") as mock_thread_cls, \
             patch.object(scheduler, "_EXTRACTION_CONCURRENCY", 3):
            start_extraction_worker()
            try:
                assert mock_thread_cls.call_count == 3
                names = [c[1]["name"] for c in mock_thread_cls.call_args_list]
                assert names == ["extraction-worker", "extraction-worker-2", "extraction-worker-3"]
                claims = {id(c[1]["args"][0]) for c in mock_thread_cls.call_args_list}
                assert len(claims) == 1
                assert len(backend.pipeline.scheduler._extraction_threads) == 3
            finally:
                stop_extraction_worker()
        assert backend.pipeline.scheduler._extraction_threads == []
        backend.pipeline.scheduler._extraction_stop_event.clear()

    def test_start_is_idempotent(self):
        backend.pipeline.scheduler._extraction_thread = MagicMock(is_alive=MagicMock(return_value=True))
        try:
            with patch("backend.pipeline.scheduler.threading.Thread") as mock_thread_cls:
                start_extraction_worker()
                mock_thread_cls.assert_not_called()
        finally:
            backend.pipeline.scheduler._extraction_thread = None

    def test_stop_sets_event_and_joins(self):
        mock_thread = MagicMock()
        backend.pipeline.scheduler._extraction_thread = mock_thread
        backend.pipeline.scheduler._extraction_stop_event.clear()

        stop_extraction_worker()

        assert backend.pipeline.scheduler._extraction_stop_event.is_set()
        mock_thread.join.assert_called_once_with(timeout=30)
        assert backend.pipeline.scheduler._extraction_thread is None
        backend.pipeline.scheduler._extraction_stop_event.clear()

    def test_stop_when_not_running_is_noop(self):
        backend.pipeline.scheduler._extraction_thread = None
        stop_extraction_worker()  # should not raise


# ---------------------------------------------------------------------------
# 12. Scheduler lifecycle — extraction worker
# ---------------------------------------------------------------------------

class TestSchedulerStartsExtractionWorker:
    """Extraction worker starts/stops with the scheduler when enabled."""

    def teardown_method(self):
        import backend.pipeline.scheduler
        backend.pipeline.scheduler._scheduler = None
        backend.pipeline.scheduler._scheduler_lock_conn = None

    def test_starts_extraction_worker_when_enabled(self):
        with patch("backend.pipeline.scheduler.mysql.connector.connect") as mock_connect, \
             patch("backend.pipeline.scheduler._cleanup_stale_scrape_logs"), \
             patch("backend.pipeline.scheduler.BackgroundScheduler"), \
             patch("backend.pipeline.scheduler.start_extraction_worker") as mock_start_worker, \
             patch("backend.pipeline.scheduler.signal.signal"), \
             patch.object(scheduler, 'EXTRACTION_WORKER_ENABLED', True), \
             patch.object(scheduler, 'ENRICHMENT_WORKER_ENABLED', False), \
             patch.object(scheduler, '_scheduler', None), \
             patch.object(scheduler, '_scheduler_lock_conn', None):

            mock_conn = MagicMock()
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = (1,)
            mock_conn.cursor.return_value = mock_cursor
            mock_connect.return_value = mock_conn

            from backend.pipeline.scheduler import start_scheduler
            start_scheduler()

            mock_start_worker.assert_called_once()

            backend.pipeline.scheduler._scheduler = None
            backend.pipeline.scheduler._scheduler_lock_conn = None

    def test_skips_extraction_worker_when_disabled(self):
        with patch("backend.pipeline.scheduler.mysql.connector.connect") as mock_connect, \
             patch("backend.pipeline.scheduler._cleanup_stale_scrape_logs"), \
             patch("backend.pipeline.scheduler.BackgroundScheduler"), \
             patch("backend.pipeline.scheduler.start_extraction_worker") as mock_start_worker, \
             patch("backend.pipeline.scheduler.signal.signal"), \
             patch.object(scheduler, 'EXTRACTION_WORKER_ENABLED', False), \
             patch.object(scheduler, 'ENRICHMENT_WORKER_ENABLED', False), \
             patch.object(scheduler, '_scheduler', None), \
             patch.object(scheduler, '_scheduler_lock_conn', None):

            mock_conn = MagicMock()
            mock_cursor = MagicMock()
            mock_cursor.fetchone.return_value = (1,)
            mock_conn.cursor.return_value = mock_cursor
            mock_connect.return_value = mock_conn

            from backend.pipeline.scheduler import start_scheduler
            start_scheduler()

            mock_start_worker.assert_not_called()

            backend.pipeline.scheduler._scheduler = None
            backend.pipeline.scheduler._scheduler_lock_conn = None

    def test_shutdown_stops_extraction_worker(self):
        with patch("backend.pipeline.scheduler.stop_extraction_worker") as mock_stop_worker, \
             patch("backend.pipeline.scheduler.stop_enrichment_worker"):
            backend.pipeline.scheduler._scheduler = MagicMock()
            backend.pipeline.scheduler._scheduler_lock_conn = MagicMock()

            from backend.pipeline.scheduler import shutdown_scheduler
            shutdown_scheduler()

            mock_stop_worker.assert_called_once()


# ---------------------------------------------------------------------------
# Parallel extraction loops
# ---------------------------------------------------------------------------

class TestParallelExtractionLoops:
    def setup_method(self):
        backend.pipeline.scheduler._extraction_stop_event.clear()

    def teardown_method(self):
        backend.pipeline.scheduler._extraction_stop_event.clear()

    def test_claims_keep_pages_and_researchers_exclusive(self):
        claims = scheduler._ExtractionClaims()
        a = {"id": 1, "researcher_id": 10, "content_hash": "x"}
        b = {"id": 2, "researcher_id": 10, "content_hash": "y"}
        c = {"id": 3, "researcher_id": 11, "content_hash": "z"}
        assert claims.claim(a)
        assert not claims.claim(a)
        assert not claims.claim(b)  # same researcher
        assert claims.claim(c)
        claims.release(a, completed=True)
        assert not claims.claim(a)  # finished by another loop from a stale batch
        assert claims.claim(dict(a, content_hash="changed-again"))
        claims.release(c, completed=False)
        assert claims.claim(c)  # failures may be retried

    def test_parallel_loops_extract_each_page_once_and_overlap_model_calls(self):
        """Four loops over one queue: every page once, calls overlap, saves never do."""
        from backend.llm import throttle as llm_throttle
        rows = [_make_url_row(url_id=i, researcher_id=100 + i) for i in range(1, 9)]
        done, lock = [], threading.Lock()
        in_call, max_in_call, in_save, max_in_save = [0], [0], [0], [0]

        def queue(**_kwargs):
            with lock:
                return [r for r in rows if r["id"] not in done]

        def fake_extract(row, scrape_log_id=None):
            with llm_throttle.extraction_gate.released():  # the model call
                with lock:
                    in_call[0] += 1
                    max_in_call[0] = max(max_in_call[0], in_call[0])
                time.sleep(0.05)
                with lock:
                    in_call[0] -= 1
            with lock:  # saving runs under the gate
                in_save[0] += 1
                max_in_save[0] = max(max_in_save[0], in_save[0])
            time.sleep(0.005)
            with lock:
                in_save[0] -= 1
                done.append(row["id"])
                if len(done) == len(rows):
                    backend.pipeline.scheduler._extraction_stop_event.set()
            return _outcome("extracted", pubs_count=1)

        claims = scheduler._ExtractionClaims()
        with patch("backend.pipeline.scheduler.get_urls_needing_extraction", side_effect=queue), \
             patch("backend.pipeline.extraction.extract_one_url", side_effect=fake_extract), \
             patch.object(scheduler, "_EXTRACTION_DELAY_SECONDS", 0), \
             patch.object(scheduler, "_EXTRACTION_IDLE_SECONDS", 0.01), \
             patch.object(scheduler, "_EXTRACTION_CLAIMED_WAIT_SECONDS", 0.01):
            threads = [threading.Thread(target=_extraction_worker_loop, args=(claims,)) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

        assert sorted(done) == list(range(1, 9))
        assert max_in_call[0] > 1
        assert max_in_save[0] == 1

    def test_at_most_one_long_reread_at_a_time(self):
        """3 Dec 2026: both loops sat on long-page re-reads while ordinary
        changed pages, the source of feed events, waited for days."""
        claims = scheduler._ExtractionClaims(long_reread_slots=1)
        long_a = {"id": 1, "researcher_id": 10, "content_hash": "a", "long_reread": True}
        long_b = {"id": 2, "researcher_id": 11, "content_hash": "b", "long_reread": True}
        plain = {"id": 3, "researcher_id": 12, "content_hash": "c", "long_reread": False}
        assert claims.claim(long_a)
        assert not claims.claim(long_b)  # the other loop takes an ordinary page
        assert claims.claim(plain)
        claims.release(long_a, completed=False)
        assert claims.claim(long_b)  # the slot frees when the re-read ends

    def test_parallel_loops_never_run_two_long_rereads_at_once(self):
        rows = [dict(_make_url_row(url_id=i, researcher_id=100 + i), long_reread=i <= 4)
                for i in range(1, 9)]
        done, lock = [], threading.Lock()
        long_now, max_long = [0], [0]

        def queue(**_kwargs):
            with lock:
                return [r for r in rows if r["id"] not in done]

        def fake_extract(row, scrape_log_id=None):
            with llm_throttle_gate_released():
                with lock:
                    long_now[0] += row["long_reread"]
                    max_long[0] = max(max_long[0], long_now[0])
                time.sleep(0.03)
                with lock:
                    long_now[0] -= row["long_reread"]
            with lock:
                done.append(row["id"])
                if len(done) == len(rows):
                    backend.pipeline.scheduler._extraction_stop_event.set()
            return _outcome("extracted", pubs_count=1)

        claims = scheduler._ExtractionClaims(long_reread_slots=1)
        with patch("backend.pipeline.scheduler.get_urls_needing_extraction", side_effect=queue), \
             patch("backend.pipeline.extraction.extract_one_url", side_effect=fake_extract), \
             patch.object(scheduler, "_EXTRACTION_DELAY_SECONDS", 0), \
             patch.object(scheduler, "_EXTRACTION_IDLE_SECONDS", 0.01), \
             patch.object(scheduler, "_EXTRACTION_CLAIMED_WAIT_SECONDS", 0.01):
            threads = [threading.Thread(target=_extraction_worker_loop, args=(claims,)) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

        assert sorted(done) == list(range(1, 9))
        assert max_long[0] == 1

    def test_second_loop_keeps_working_through_a_long_reread_heavy_backlog(self):
        """11 Dec 2026: long re-reads filled the batch, one ran, and the other
        loop found nothing it could take. With the per-batch cap, the other
        loop works through the rest of the queue while the re-reads run one
        at a time."""
        from backend.database import extraction_queue as eq
        now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)

        def row(url_id, researcher_id, waited_h, *, long_reread=False, never=False):
            return dict(_make_url_row(url_id=url_id, researcher_id=researcher_id),
                        long_reread=long_reread, never_extracted=int(never),
                        page_type="HOME", content_hash=f"h{url_id}",
                        pending_since=(now - timedelta(hours=waited_h)).replace(tzinfo=None))

        rows = [row(i, i, 300 + i, long_reread=True) for i in range(1, 9)]
        rows += [row(100 + i, 100 + i, 100, never=True) for i in range(1, 11)]
        done, finished_long, lock = [], [], threading.Lock()
        never_done_when_long_finished = []

        def queue(max_long_rereads=None, **_kwargs):
            with lock:
                remaining = [r for r in rows if r["id"] not in done]
            with patch.object(eq, "researcher_signals", return_value=(frozenset(), frozenset())):
                return eq.prioritise(remaining, limit=5, now=now,
                                     max_long_rereads=max_long_rereads)

        def fake_extract(row, scrape_log_id=None):
            with llm_throttle_gate_released():
                time.sleep(0.05 if row["long_reread"] else 0.002)
            with lock:
                done.append(row["id"])
                if row["long_reread"]:
                    finished_long.append(row["id"])
                    never_done_when_long_finished.append(
                        sum(1 for i in done if i > 100))
                if len(done) == len(rows):
                    backend.pipeline.scheduler._extraction_stop_event.set()
            return _outcome("extracted", pubs_count=1)

        claims = scheduler._ExtractionClaims(long_reread_slots=1)
        with patch("backend.pipeline.scheduler.get_urls_needing_extraction", side_effect=queue), \
             patch("backend.pipeline.extraction.extract_one_url", side_effect=fake_extract), \
             patch.object(scheduler, "_EXTRACTION_LONG_REREADS_PER_BATCH", 2), \
             patch.object(scheduler, "_EXTRACTION_DELAY_SECONDS", 0), \
             patch.object(scheduler, "_EXTRACTION_IDLE_SECONDS", 0.01), \
             patch.object(scheduler, "_EXTRACTION_CLAIMED_WAIT_SECONDS", 0.01):
            threads = [threading.Thread(target=_extraction_worker_loop, args=(claims,)) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

        assert sorted(done) == sorted(r["id"] for r in rows)
        # Re-reads still go first and in order of waiting...
        assert finished_long == list(range(8, 0, -1))
        # ...but every never-extracted page is done before the second one ends
        # (uncapped, the 5-row batch held only re-reads until 3 were left).
        assert never_done_when_long_finished[1] == 10

    # --- a researcher's new pages wait for its passed-over changed page ---

    @staticmethod
    def _row(url_id, researcher_id, *, long_reread=False, never=False):
        return dict(_make_url_row(url_id=url_id, researcher_id=researcher_id),
                    long_reread=long_reread, never_extracted=int(never),
                    content_hash=f"h{url_id}")

    def test_long_reread_waiting_for_a_slot_blocks_its_researchers_other_pages(self):
        claims = scheduler._ExtractionClaims(long_reread_slots=1)
        running = self._row(1, 10, long_reread=True)
        waiting = self._row(2, 20, long_reread=True)
        new_page = self._row(3, 20, never=True)
        other = self._row(4, 30, never=True)
        assert claims.claim(running)
        assert not claims.claim(waiting)    # slot full
        assert not claims.claim(new_page)   # would seed before the re-read
        assert claims.claim(other)
        claims.release(running, completed=True)
        assert claims.claim(waiting)        # the re-read itself may go
        assert not claims.claim(new_page)   # researcher busy
        claims.release(waiting, completed=True)
        assert claims.claim(new_page)

    def test_waiting_reread_blocks_only_new_pages_not_changed_ones(self):
        """Ordinary changed pages make the feed's diffs and need not wait."""
        claims = scheduler._ExtractionClaims(long_reread_slots=1)
        assert claims.claim(self._row(1, 10, long_reread=True))
        assert not claims.claim(self._row(2, 20, long_reread=True))
        changed = self._row(3, 20)
        assert claims.claim(changed)
        claims.release(changed, completed=True)
        # Taking the changed page did not lift the block on the new page.
        assert not claims.claim(self._row(4, 20, never=True))

    def test_block_lapses_when_no_loop_meets_the_reread_again(self):
        claims = scheduler._ExtractionClaims(long_reread_slots=1)
        assert claims.claim(self._row(1, 10, long_reread=True))
        with patch.object(scheduler, "_EXTRACTION_REQUEUE_SECONDS", 0):
            assert not claims.claim(self._row(2, 20, long_reread=True))
        assert claims.claim(self._row(3, 20, never=True))

    def _run_one_batch(self, claims, batch, on_extract=None):
        polls, done = [], []

        def queue(**_kwargs):
            polls.append(list(done))
            if len(polls) > 1:
                backend.pipeline.scheduler._extraction_stop_event.set()
                return []
            return [dict(r) for r in batch]

        def fake_extract(row, scrape_log_id=None):
            done.append(row["id"])
            if on_extract:
                on_extract(row)
            return _outcome("extracted")

        with patch("backend.pipeline.scheduler.get_urls_needing_extraction", side_effect=queue), \
             patch("backend.pipeline.extraction.extract_one_url", side_effect=fake_extract), \
             patch.object(scheduler, "_EXTRACTION_DELAY_SECONDS", 0), \
             patch.object(scheduler, "_EXTRACTION_IDLE_SECONDS", 0.01), \
             patch.object(scheduler, "_EXTRACTION_CLAIMED_WAIT_SECONDS", 0.01):
            _extraction_worker_loop(claims)
        return done, polls

    def test_loop_does_not_seed_a_new_page_past_its_researchers_waiting_reread(self):
        """#319 review: the slot was full, the loop skipped the researcher's
        long re-read and then extracted the researcher's new page further down
        the same batch, so papers on both lost their new_paper events."""
        claims = scheduler._ExtractionClaims(long_reread_slots=1)
        assert claims.claim(self._row(99, 990, long_reread=True))  # other loop
        batch = [self._row(1, 10, long_reread=True), self._row(2, 10, never=True),
                 self._row(3, 30, never=True)]
        done, _ = self._run_one_batch(claims, batch)
        assert done == [3]

    def test_loop_holds_back_a_new_page_after_passing_over_a_busy_researcher(self):
        """The researcher was busy when the loop met its changed page and free
        again by the time it reached the new page: the new page still waits."""
        claims = scheduler._ExtractionClaims(long_reread_slots=1)
        elsewhere = self._row(98, 10)
        assert claims.claim(elsewhere)  # another loop has researcher 10
        batch = [self._row(1, 10), self._row(3, 30, never=True), self._row(2, 10, never=True)]
        done, _ = self._run_one_batch(
            claims, batch, on_extract=lambda row: claims.release(elsewhere, completed=True))
        assert done == [3]

    def test_page_another_loop_finished_holds_nothing_back(self):
        claims = scheduler._ExtractionClaims(long_reread_slots=1)
        finished = self._row(1, 10)
        assert claims.claim(finished)
        claims.release(finished, completed=True)
        batch = [finished, self._row(2, 10, never=True), self._row(3, 30, never=True)]
        done, _ = self._run_one_batch(claims, batch)
        assert done == [2, 3]

    def test_loop_repolls_after_a_long_reread_so_the_slot_takes_the_next(self):
        claims = scheduler._ExtractionClaims(long_reread_slots=1)
        batch = [self._row(1, 10, long_reread=True), self._row(2, 20), self._row(3, 30)]
        done, polls = self._run_one_batch(claims, batch)
        assert done == [1]
        assert polls == [[], [1]]  # re-polled straight after the re-read

    def test_loop_repolls_the_queue_mid_batch(self):
        """A 200-page batch takes about a day; pages that changed or aged since
        must not wait for the whole batch to finish."""
        rows = [_make_url_row(url_id=i, researcher_id=100 + i) for i in range(1, 4)]
        polls, done = [], []

        def queue(**_kwargs):
            polls.append(len(done))
            return [r for r in rows if r["id"] not in done]

        def fake_extract(row, scrape_log_id=None):
            done.append(row["id"])
            if len(done) == len(rows):
                backend.pipeline.scheduler._extraction_stop_event.set()
            return _outcome("extracted")

        with patch("backend.pipeline.scheduler.get_urls_needing_extraction", side_effect=queue), \
             patch("backend.pipeline.extraction.extract_one_url", side_effect=fake_extract), \
             patch.object(scheduler, "_EXTRACTION_DELAY_SECONDS", 0), \
             patch.object(scheduler, "_EXTRACTION_REQUEUE_SECONDS", 0):
            _extraction_worker_loop(scheduler._ExtractionClaims())

        assert done == [1, 2, 3]
        assert polls == [0, 1, 2]  # one page per poll when the batch is always stale


def llm_throttle_gate_released():
    from backend.llm import throttle as llm_throttle
    return llm_throttle.extraction_gate.released()
