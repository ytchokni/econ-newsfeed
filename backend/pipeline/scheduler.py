import logging
import os
import signal
import threading
import time
from datetime import datetime, timedelta, timezone

import mysql.connector
import mysql.connector.errors
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler

from backend.database import (
    execute_query,
    fetch_one,
    get_unchecked_draft_urls,
    get_urls_needing_extraction,
    update_draft_url_status,
)
from backend.config import db_config
from backend.database.connection import as_worker, current_pool_kind, mark_worker_thread, set_pool_kind
from backend.database.researchers import record_extraction_failure
from backend.researcher import Researcher
from backend.pipeline.html_fetcher import HTMLFetcher
from backend.pipeline.fetch_lanes import HostLanes
from backend.llm import throttle
logger = logging.getLogger(__name__)

_LOCK_NAME = 'econ_newsfeed_scrape'
_SCHEDULER_LOCK_NAME = 'econ_newsfeed_scheduler'
_lock_conn = None  # connection holding the advisory lock for the duration of a scrape
_lock_conn_guard = threading.Lock()
_scrape_lock_lost = False
_scheduler = None
_scheduler_lock_conn = None  # connection holding the advisory lock for the scheduler singleton

# Lock connections sit idle while the lock is held (nothing ever queries on
# them), so MySQL's default wait_timeout (8h) would kill them mid-scrape — the
# lock silently drops, the zombie cleanup falsely fails the live scrape row,
# and concurrent-scrape protection vanishes. A full scrape takes ~12h.
_LOCK_CONN_WAIT_TIMEOUT = 7 * 24 * 3600  # 7 days
_LOCK_KEEPALIVE_SECONDS = 60  # ping idle lock connections every 60s
_MAX_SCRAPE_DURATION_HOURS = 18  # force-release lock if scrape exceeds this

_keepalive_stop = threading.Event()
_keepalive_thread = None


def _acquire_db_lock() -> "mysql.connector.connection.MySQLConnection | None":
    """Try to acquire a MySQL advisory lock. Returns the connection if acquired, None otherwise."""
    conn = None
    try:
        conn = mysql.connector.connect(**db_config)
        cursor = conn.cursor()
        cursor.execute("SET SESSION wait_timeout = %s", (_LOCK_CONN_WAIT_TIMEOUT,))
        cursor.execute("SELECT GET_LOCK(%s, 0)", (_LOCK_NAME,))
        result = cursor.fetchone()
        cursor.close()
        if result and result[0] == 1:
            return conn
        conn.close()
        return None
    except Exception as e:
        logger.error(f"Failed to acquire DB advisory lock: {e}")
        _close_lock_connection(conn)
        return None


def _reacquire_lock(name: str, lock_name: str) -> "mysql.connector.connection.MySQLConnection | None":
    """Create a new connection and re-acquire an advisory lock after the old connection died."""
    conn = None
    try:
        conn = mysql.connector.connect(**db_config)
        cursor = conn.cursor()
        cursor.execute("SET SESSION wait_timeout = %s", (_LOCK_CONN_WAIT_TIMEOUT,))
        cursor.execute("SELECT GET_LOCK(%s, 0)", (lock_name,))
        result = cursor.fetchone()
        cursor.close()
        if result and result[0] == 1:
            logger.info("Re-acquired %s advisory lock on new connection", name)
            return conn
        conn.close()
        logger.warning("Could not re-acquire %s advisory lock (held by another process)", name)
        return None
    except Exception as e:
        logger.error("Failed to re-acquire %s advisory lock: %s", name, e)
        _close_lock_connection(conn)
        return None


def _close_lock_connection(conn: "mysql.connector.connection.MySQLConnection | None") -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        logger.debug("Failed to close stale lock connection", exc_info=True)


def _ensure_scrape_lock_held() -> None:
    with _lock_conn_guard:
        if _lock_conn is None:
            raise RuntimeError("Scrape advisory lock was lost")


def _lock_keepalive_loop() -> None:
    """Ping idle lock connections every 60s; exit on loss of scheduler ownership.

    Both _lock_conn (scrape) and _scheduler_lock_conn sit idle for hours/days.
    Connections can die from Docker networking, MySQL restarts, or disk pressure.
    A periodic ping resets the idle timer. Scrapes use their existing recovery
    path; a lost scheduler lease terminates all workers before they can overlap.
    """
    global _lock_conn, _scrape_lock_lost, _scheduler_lock_conn
    while not _keepalive_stop.wait(_LOCK_KEEPALIVE_SECONDS):
        with _lock_conn_guard:
            scrape_conn = _lock_conn
        if scrape_conn is not None:
            try:
                scrape_conn.ping(reconnect=False)
            except Exception as e:
                logger.warning("Lock keepalive ping failed (scrape): %s — attempting re-acquire", e)
                new_conn = _reacquire_lock("scrape", _LOCK_NAME)
                with _lock_conn_guard:
                    if _lock_conn is scrape_conn:
                        _lock_conn = new_conn
                        if new_conn is None:
                            _scrape_lock_lost = True
                        stale_conn = scrape_conn
                    else:
                        stale_conn = new_conn
                _close_lock_connection(stale_conn)

        with _lock_conn_guard:
            scheduler_conn = _scheduler_lock_conn
        if scheduler_conn is not None:
            try:
                scheduler_conn.ping(reconnect=False)
            except Exception as e:
                logger.critical("Scheduler lease connection lost: %s; restarting worker", type(e).__name__)
                _exit_without_scheduler_lease()
                return


def _exit_without_scheduler_lease() -> None:
    """Stop this worker before it can continue work without singleton ownership.

    Reacquiring a lost connection cannot fence already-running threads against a
    new owner. Gunicorn (or the production container restart policy) restarts the
    process, and startup must acquire a fresh lease before launching any jobs.
    Do not wait for in-flight jobs: they no longer have permission to write.
    """
    _enrichment_stop_event.set()
    _extraction_stop_event.set()
    _keepalive_stop.set()
    try:
        if _scheduler is not None:
            _scheduler.pause()
    finally:
        os._exit(1)


def _release_db_lock(conn: "mysql.connector.connection.MySQLConnection") -> None:
    """Release the MySQL advisory lock and close the connection."""
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT RELEASE_LOCK(%s)", (_LOCK_NAME,))
        cursor.fetchone()
        cursor.close()
        conn.close()
    except Exception as e:
        logger.error(f"Failed to release DB advisory lock: {e}")


def is_scrape_running() -> bool:
    """Return True if another worker currently holds the scrape advisory lock."""
    conn = None
    try:
        conn = mysql.connector.connect(**db_config)
        cursor = conn.cursor()
        cursor.execute("SELECT IS_USED_LOCK(%s)", (_LOCK_NAME,))
        result = cursor.fetchone()
        cursor.close()
        return result is not None and result[0] is not None
    except Exception as e:
        logger.error(f"Failed to check DB advisory lock: {e}")
        return False
    finally:
        _close_lock_connection(conn)

SCRAPE_INTERVAL_HOURS = int(os.environ.get('SCRAPE_INTERVAL_HOURS', '24'))
SCRAPE_ON_STARTUP = os.environ.get('SCRAPE_ON_STARTUP', 'false').lower() == 'true'
# false when the separate `scraper` Compose service (backend.pipeline.scrape_worker)
# owns the fetch pass: the API then schedules no scrape, so deploys never cut one off.
SCRAPE_IN_API = os.environ.get('SCRAPE_IN_API', 'true').lower() == 'true'


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        return min(high, max(low, int(os.environ.get(name, str(default)))))
    except ValueError:
        return default


# Parallel fetch workers. Each works on a different host (fetch_lanes), so
# per-host rate limits are unchanged; 6 workers bring a full pass from ~17 h
# to ~3 h (the sites.google.com lane alone needs ~2.2 h).
SCRAPE_CONCURRENCY = _env_int('SCRAPE_CONCURRENCY', 6, 1, 32)
_PROGRESS_FLUSH_SECONDS = 15
_PROGRESS_FLUSH_URLS = 25
# On a stop request, how long in-flight fetches may finish (a fetch is bounded
# by its timeouts and retries: ~70 s in the worst case). Keep below the
# scraper service's stop_grace_period (120 s).
_SCRAPE_STOP_GRACE_SECONDS = 90
_FAILED_RUN_RETRY_SECONDS = 300
_scrape_stop_event = threading.Event()
ENRICHMENT_WORKER_ENABLED = os.environ.get('ENRICHMENT_WORKER_ENABLED', 'false').lower() == 'true'
_ENRICHMENT_IDLE_SECONDS = 300  # 5 minutes
_ENRICHMENT_BATCH_SIZE = 50
_ENRICHMENT_BACKOFF_THRESHOLD = 5
_ENRICHMENT_BACKOFF_SECONDS = 600  # 10 minutes

_enrichment_thread = None
_enrichment_stop_event = threading.Event()

EXTRACTION_WORKER_ENABLED = os.environ.get('EXTRACTION_WORKER_ENABLED', 'false').lower() == 'true'
QUALITY_REVIEW_ENABLED = os.environ.get('QUALITY_REVIEW_ENABLED', 'false').lower() == 'true'
JEL_CLASSIFICATION_ENABLED = os.environ.get('JEL_CLASSIFICATION_ENABLED', 'false').lower() == 'true'
try:
    _JEL_INTERVAL_MINUTES = max(5, int(os.environ.get('JEL_CLASSIFICATION_INTERVAL_MINUTES', '60')))
except ValueError:
    _JEL_INTERVAL_MINUTES = 60
BIO_BACKFILL_ENABLED = os.environ.get('BIO_BACKFILL_ENABLED', 'false').lower() == 'true'
try:
    _BIO_BACKFILL_INTERVAL_MINUTES = max(5, int(os.environ.get('BIO_BACKFILL_INTERVAL_MINUTES', '60')))
except ValueError:
    _BIO_BACKFILL_INTERVAL_MINUTES = 60
DIGEST_ENABLED = os.environ.get('RESEND_API_KEY', '') != ''
# Weekly top-5 journal coverage for the About page (backend/coverage/top5_job.py).
TOP5_COVERAGE_ENABLED = os.environ.get('TOP5_COVERAGE_ENABLED', 'true').lower() == 'true'
_EXTRACTION_DELAY_SECONDS = float(os.environ.get('EXTRACTION_DELAY_SECONDS', '2'))
_EXTRACTION_IDLE_SECONDS = 300       # queue empty → re-poll every 5 min
_EXTRACTION_BACKOFF_SECONDS = 600    # 10 min (rides out free-tier quota exhaustion)
_EXTRACTION_MAX_URL_FAILURES = 3
_EXTRACTION_URL_COOLDOWN_SECONDS = 3600  # retry failed pages without a restart
# Parallel extraction loops. Calls are latency-bound, so throughput scales with
# this until the per-minute token budget (backend.llm.throttle) binds.
_EXTRACTION_CONCURRENCY = max(1, int(os.environ.get('EXTRACTION_CONCURRENCY', '2')))
# Share of the per-minute LLM budget extraction may use; the rest stays free
# for lower-priority jobs on the same key (JEL classification, discovery).
_EXTRACTION_BUDGET_SHARE = 0.8
# JEL classification and the bio backfill share this lane.
_BACKGROUND_BUDGET_SHARE = 0.2
_EXTRACTION_CLAIMED_WAIT_SECONDS = 30
# Long-page re-reads (backend.database.extraction_queue, `long_reread`) take
# several calls each and are mostly silent; at most this many run at once so
# the other loops keep extracting the changed pages that make the feed
# (3 Dec 2026: both loops on re-reads, diff extractions down to a trickle).
_EXTRACTION_LONG_REREAD_SLOTS = max(1, int(os.environ.get('EXTRACTION_LONG_REREAD_SLOTS', '1')))
# Long re-reads that keep their place in a batch: one per slot plus one spare,
# so a loop that finishes one finds the next in its batch. More would fill the
# batch with rows no free loop may take (11 Dec 2026: 193 of 200, the other
# loop idle).
_EXTRACTION_LONG_REREADS_PER_BATCH = _EXTRACTION_LONG_REREAD_SLOTS + 1
# A loop re-polls the queue after this long even mid-batch, so the order
# reflects pages that changed or aged since (a 200-page batch takes a day).
_EXTRACTION_REQUEUE_SECONDS = 900

_extraction_thread = None
_extraction_threads: list[threading.Thread] = []
_extraction_stop_event = threading.Event()


class _ExtractionClaims:
    """Pages being extracted by the parallel loops, shared between them.

    Each loop polls the same prioritised queue; a page is taken by one loop
    at a time, two pages of one researcher are never extracted at once (they
    often list the same papers), and a page another loop finished from a
    stale batch is skipped rather than extracted twice. At most
    `long_reread_slots` long-page re-reads run at once.

    A long re-read turned away because the slots are full blocks its
    researcher's never-extracted pages, in every loop, until it is claimed (or
    `_EXTRACTION_REQUEUE_SECONDS` pass without a loop meeting it again, e.g.
    it left the queue). The queue puts a researcher's never-extracted pages
    after its pending changed pages so the changed page's read emits the
    new_paper events; taking the new page first would seed those papers
    silently.
    """

    def __init__(self, long_reread_slots: int | None = None):
        self._lock = threading.Lock()
        self._urls: set[int] = set()
        self._researchers: set = set()
        self._done: dict[int, str | None] = {}
        self._long_slots = (long_reread_slots if long_reread_slots is not None
                            else _EXTRACTION_LONG_REREAD_SLOTS)
        self._long: set[int] = set()
        # researcher_id -> (url_id of the long re-read waiting for a slot,
        # monotonic time the block lapses unless a loop meets the row again).
        self._waiting: dict = {}

    def claim(self, row: dict) -> bool:
        url_id, researcher_id = row['id'], row.get('researcher_id')
        with self._lock:
            if url_id in self._urls or (researcher_id is not None and researcher_id in self._researchers):
                return False
            if url_id in self._done and self._done[url_id] == row.get('content_hash'):
                return False
            now = time.monotonic()
            waiting = self._waiting.get(researcher_id) if researcher_id is not None else None
            if waiting is not None and waiting[1] <= now:
                del self._waiting[researcher_id]
                waiting = None
            if row.get('long_reread') and len(self._long) >= self._long_slots:
                if researcher_id is not None:
                    self._waiting[researcher_id] = (url_id, now + _EXTRACTION_REQUEUE_SECONDS)
                return False
            if waiting is not None and row.get('never_extracted'):
                return False  # this researcher's long re-read goes first
            self._urls.add(url_id)
            if researcher_id is not None:
                self._researchers.add(researcher_id)
                if waiting is not None and waiting[0] == url_id:
                    del self._waiting[researcher_id]
            if row.get('long_reread'):
                self._long.add(url_id)
            return True

    def finished(self, row: dict) -> bool:
        """True if a loop already extracted this version of the page."""
        with self._lock:
            return self._done.get(row['id'], object()) == row.get('content_hash')

    def release(self, row: dict, completed: bool) -> None:
        with self._lock:
            self._urls.discard(row['id'])
            self._researchers.discard(row.get('researcher_id'))
            self._long.discard(row['id'])
            if completed:
                self._done[row['id']] = row.get('content_hash')


def create_scrape_log(fetch_run: bool = False, started_at: datetime | None = None) -> int:
    """Create a new scrape_log entry and return its ID.

    fetch_run marks a fetch pass (run_scrape_job): only those are resumed.
    """
    if fetch_run:
        return execute_query(
            "INSERT INTO scrape_log (started_at, status, is_fetch_run) VALUES (%s, 'running', TRUE)",
            (started_at or datetime.now(timezone.utc),),
        )
    query = """
        INSERT INTO scrape_log (started_at, status)
        VALUES (%s, 'running')
    """
    return execute_query(query, (started_at or datetime.now(timezone.utc),))


def _utc_naive(dt: datetime) -> datetime:
    """scrape_log stores UTC in DATETIME columns (naive)."""
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def _latest_fetch_run() -> dict | None:
    return fetch_one(
        """SELECT id, started_at, status, urls_checked, urls_changed
           FROM scrape_log WHERE is_fetch_run = TRUE ORDER BY id DESC LIMIT 1"""
    )


def _is_resumable(row: dict | None, now: datetime) -> bool:
    """An unfinished fetch pass still inside its duration budget.

    'interrupted' (stopped on SIGTERM), 'failed' (an error, or a zombie the
    sweep found after a SIGKILL) and 'running' (killed before the sweep ran;
    the caller holds the scrape lock, so no live process owns it).
    """
    if not row or row.get('status') == 'completed' or not row.get('started_at'):
        return False
    started = _utc_naive(row['started_at'])
    return _utc_naive(now) - started < timedelta(hours=_MAX_SCRAPE_DURATION_HOURS)


def scrape_due(now: datetime | None = None) -> tuple[bool, float]:
    """(due, seconds until due) for the next fetch pass.

    Due when an unfinished pass can be resumed, or SCRAPE_INTERVAL_HOURS after
    the last pass started. Read from scrape_log, so restarts and deploys do not
    shift the schedule (APScheduler intervals restart with the process).
    """
    now = now or datetime.now(timezone.utc)
    row = _latest_fetch_run()
    if row is None or _is_resumable(row, now):
        return True, 0.0
    next_at = _utc_naive(row['started_at']) + timedelta(hours=SCRAPE_INTERVAL_HOURS)
    wait = (next_at - _utc_naive(now)).total_seconds()
    return wait <= 0, max(wait, 0.0)


def _start_or_resume_run() -> dict:
    """Resume the newest unfinished fetch pass, or start a new one.

    Must be called with the scrape advisory lock held.
    """
    now = datetime.now(timezone.utc)
    row = _latest_fetch_run()
    if _is_resumable(row, now):
        execute_query(
            """UPDATE scrape_log
               SET status = 'running', finished_at = NULL, error_message = NULL,
                   resumed_count = resumed_count + 1
               WHERE id = %s""",
            (row['id'],),
        )
        logger.info("Resuming fetch pass #%d started %s (%s urls checked so far)",
                    row['id'], row['started_at'], row.get('urls_checked') or 0)
        return {
            'id': row['id'], 'started_at': _utc_naive(row['started_at']),
            'urls_checked': row.get('urls_checked') or 0,
            'urls_changed': row.get('urls_changed') or 0, 'resumed': True,
        }
    started_at = _utc_naive(now)
    log_id = create_scrape_log(fetch_run=True, started_at=started_at)
    return {'id': log_id, 'started_at': started_at, 'urls_checked': 0,
            'urls_changed': 0, 'resumed': False}


def _mark_urls_checked(url_ids: list[int], checked_at: datetime) -> None:
    """Record that this pass processed these URLs (resume skips them)."""
    if not url_ids:
        return
    placeholders = ", ".join(["%s"] * len(url_ids))
    execute_query(
        f"UPDATE researcher_urls SET scrape_checked_at = %s WHERE id IN ({placeholders})",
        (checked_at, *url_ids),
    )


def _mark_interrupted(log_id: int, urls_checked: int, urls_changed: int) -> None:
    execute_query(
        """UPDATE scrape_log
           SET finished_at = %s, status = 'interrupted', urls_checked = %s,
               urls_changed = %s, error_message = 'Stopped (shutdown); the next run resumes'
           WHERE id = %s""",
        (datetime.now(timezone.utc), urls_checked, urls_changed, log_id),
    )


def _update_progress(log_id: int, **counters) -> None:
    """Incrementally flush counter values to scrape_log so the dashboard updates live."""
    sets = ", ".join(f"{col} = %s" for col in counters)
    execute_query(
        f"UPDATE scrape_log SET {sets} WHERE id = %s",
        (*counters.values(), log_id),
    )


def update_scrape_log(log_id: int, status: str, urls_checked: int = 0, urls_changed: int = 0, pubs_extracted: int = 0, extraction_errors: int = 0, error_message: str | None = None) -> None:
    """Update an existing scrape_log entry with results."""
    # Aggregate token totals from llm_usage for this scrape run
    token_row = fetch_one(
        """SELECT COALESCE(SUM(prompt_tokens), 0) AS prompt_total,
                  COALESCE(SUM(completion_tokens), 0) AS completion_total
           FROM llm_usage WHERE scrape_log_id = %s""",
        (log_id,),
    )
    prompt_tokens_total = token_row['prompt_total'] if token_row else 0
    completion_tokens_total = token_row['completion_total'] if token_row else 0

    query = """
        UPDATE scrape_log
        SET finished_at = %s, status = %s, urls_checked = %s,
            urls_changed = %s, pubs_extracted = %s, extraction_errors = %s,
            error_message = %s,
            prompt_tokens_total = %s, completion_tokens_total = %s
        WHERE id = %s
    """
    execute_query(query, (
        datetime.now(timezone.utc), status, urls_checked,
        urls_changed, pubs_extracted, extraction_errors, error_message,
        prompt_tokens_total, completion_tokens_total, log_id
    ))


def _purge_email_login_codes() -> None:
    """Hourly: delete one-time login code rows older than a day, and old session revocations.

    Requests also purge, but only while people sign in; this bounds how long
    a code (stored as a hash) and its address stay in the database.
    """
    from backend.database.email_login import purge_old_codes
    from backend.database.sessions import purge_old_revocations
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        deleted = purge_old_codes(now)
        if deleted:
            logger.info("Purged %d email login code rows older than a day", deleted)
    except Exception as e:
        logger.warning("Email login code purge failed: %s", e)
    # Signed-out session ids outlive every session that could carry them.
    try:
        purged = purge_old_revocations(now)
        if purged:
            logger.info("Purged %d expired session revocations", purged)
    except Exception as e:
        logger.warning("Session revocation purge failed: %s", e)


def _cleanup_stale_scrape_logs() -> None:
    """Mark zombie 'running' scrape_log entries as 'failed'.

    The scrape advisory lock is the source of truth: if no connection holds
    it, every 'running' row is a leftover from a killed process (e.g. a
    deploy restarting the container mid-scrape). While the lock is held, the
    holder's row is the newest 'running' row — anything older is a zombie.
    The 5-minute grace window avoids racing a scrape that acquired the lock
    just after we checked it.

    Additionally, if ANY running entry exceeds _MAX_SCRAPE_DURATION_HOURS,
    the scrape thread likely hung (e.g. DNS resolution blocking). Force-
    release the advisory lock so the next scheduled run can proceed.
    """
    global _lock_conn

    _force_release_stale_lock()

    if is_scrape_running():
        where = """status = 'running'
             AND id < (SELECT mx FROM (SELECT MAX(id) AS mx FROM scrape_log
                                       WHERE status = 'running') AS newest)"""
    else:
        where = """status = 'running'
             AND started_at < DATE_SUB(NOW(), INTERVAL 5 MINUTE)"""
    affected = execute_query(
        f"""UPDATE scrape_log
           SET finished_at = NOW(), status = 'failed',
               error_message = 'Zombie running entry — process died mid-scrape'
           WHERE {where}"""
    )
    if affected:
        logger.info("Cleaned up %d zombie scrape_log entries", affected)


def _force_release_stale_lock() -> None:
    """Force-release the scrape advisory lock if the current scrape has exceeded
    _MAX_SCRAPE_DURATION_HOURS. Covers the case where the scrape thread hangs
    (e.g. blocking DNS) but the lock connection survives."""
    global _lock_conn
    if _lock_conn is None:
        return
    row = fetch_one(
        """SELECT id FROM scrape_log
           WHERE status = 'running'
             AND started_at < DATE_SUB(NOW(), INTERVAL %s HOUR)
           ORDER BY id DESC LIMIT 1""",
        (_MAX_SCRAPE_DURATION_HOURS,),
    )
    if not row:
        return
    logger.warning(
        "Scrape #%d exceeded %dh — force-releasing advisory lock",
        row['id'], _MAX_SCRAPE_DURATION_HOURS,
    )
    try:
        _release_db_lock(_lock_conn)
    except Exception as e:
        logger.error("Error force-releasing lock: %s", e)
    _lock_conn = None
    execute_query(
        """UPDATE scrape_log
           SET finished_at = NOW(), status = 'failed',
               error_message = %s
           WHERE id = %s AND status = 'running'""",
        (f"Force-killed: scrape exceeded {_MAX_SCRAPE_DURATION_HOURS}h limit", row['id']),
    )


_DRAFT_VALIDATION_BUDGET_SECONDS = 300  # 5-minute time budget
_DRAFT_VALIDATION_DELAY = 0.1  # 100ms between requests


def _validate_draft_urls() -> None:
    """Validate papers with unchecked draft URLs (rate-limited, time-budgeted)."""
    unchecked = get_unchecked_draft_urls()
    if not unchecked:
        return
    logger.info(f"Validating {len(unchecked)} unchecked draft URLs")
    start = time.time()
    validated = 0
    for row in unchecked:
        paper_id = row['id']
        draft_url = row['draft_url']
        if time.time() - start > _DRAFT_VALIDATION_BUDGET_SECONDS:
            logger.info(f"Draft URL validation time budget exceeded after {validated} URLs")
            break
        try:
            status = HTMLFetcher.validate_draft_url(draft_url)
            update_draft_url_status(paper_id, status)
            logger.info(f"Draft URL for paper {paper_id}: {status}")
            validated += 1
            time.sleep(_DRAFT_VALIDATION_DELAY)
        except Exception as e:
            logger.error(f"Error validating draft URL for paper {paper_id}: {e}")


_TRANSIENT_MYSQL_ERRORS = (
    mysql.connector.errors.OperationalError,
    mysql.connector.errors.InterfaceError,
)


def _with_db_retry(fn, *args, max_retries: int = 3, **kwargs):
    """Call *fn* and retry on transient MySQL connection errors.

    Retries up to *max_retries* times with exponential backoff (2s, 4s, 8s).
    Only catches OperationalError and InterfaceError — all other exceptions
    propagate immediately.
    """
    for attempt in range(max_retries + 1):
        try:
            return fn(*args, **kwargs)
        except _TRANSIENT_MYSQL_ERRORS:
            if attempt == max_retries:
                raise
            delay = 2 ** (attempt + 1)  # 2, 4, 8
            logger.warning(
                "Transient MySQL error in %s (attempt %d/%d), retrying in %ds",
                fn.__name__ if hasattr(fn, '__name__') else str(fn),
                attempt + 1, max_retries, delay,
                exc_info=True,
            )
            time.sleep(delay)


class _PassState:
    """Counters and not-yet-flushed URL ids shared by the fetch workers."""

    def __init__(self, urls_checked: int, urls_changed: int):
        self.lock = threading.Lock()
        self.urls_checked = urls_checked
        self.urls_changed = urls_changed
        self.unflushed: list[int] = []
        self.lock_lost = False

    def record(self, url_id: int, changed: bool) -> int:
        with self.lock:
            self.urls_checked += 1
            if changed:
                self.urls_changed += 1
            self.unflushed.append(url_id)
            return self.urls_checked

    def take_unflushed(self) -> tuple[list[int], int, int]:
        with self.lock:
            ids, self.unflushed = self.unflushed, []
            return ids, self.urls_checked, self.urls_changed


def _flush_progress(log_id: int, state: _PassState) -> None:
    """Persist processed URL ids and counters (dashboard + resume point)."""
    ids, checked, changed = state.take_unflushed()
    try:
        # Never before the pass's start (same clock), so a resume skips them.
        _with_db_retry(_mark_urls_checked, ids, _utc_naive(datetime.now(timezone.utc)))
        _with_db_retry(_update_progress, log_id, urls_checked=checked, urls_changed=changed)
    except Exception as e:
        # The URLs are fetched again if the pass is resumed; nothing is lost.
        logger.warning("Could not record scrape progress: %s: %s", type(e).__name__, e)


def _fetch_pass(urls: list[dict], log_id: int, state: _PassState,
                stop_event: threading.Event, deadline: float) -> str:
    """Fetch every URL with SCRAPE_CONCURRENCY workers, one host at a time each.

    Returns 'done', 'stopped' (stop_event set: URLs left for the resumed run)
    or 'deadline'. Progress is flushed every _PROGRESS_FLUSH_SECONDS or
    _PROGRESS_FLUSH_URLS, and once more at the end.
    """
    lanes = HostLanes(urls)
    total = state.urls_checked + len(urls)
    workers = min(SCRAPE_CONCURRENCY, max(1, len(urls)))
    finished = threading.Event()
    alive = [workers]
    alive_lock = threading.Lock()

    def should_stop() -> bool:
        return stop_event.is_set() or time.time() > deadline or state.lock_lost

    pool_kind = current_pool_kind()

    def worker() -> None:
        set_pool_kind(pool_kind)
        try:
            while not should_stop():
                row = lanes.take()
                if row is None:
                    return
                url_id, url = row['id'], row['url']
                changed = False
                try:
                    _ensure_scrape_lock_held()
                except RuntimeError:
                    state.lock_lost = True
                    lanes.close()
                    lanes.done(row)
                    return
                try:
                    t0 = time.time()
                    changed = bool(_with_db_retry(
                        HTMLFetcher.fetch_and_save_if_changed, url_id, url, row['researcher_id']))
                    n = state.record(url_id, changed)
                    logger.info("[%d/%d] fetch %s — %.0fms (changed=%s)",
                                n, total, url, (time.time() - t0) * 1000, changed)
                except _TRANSIENT_MYSQL_ERRORS as e:
                    state.record(url_id, False)
                    logger.error("MySQL connection error fetching URL %s (id=%s) after retries: %s", url, url_id, e)
                except Exception as e:
                    state.record(url_id, False)
                    logger.error("Error fetching URL %s (id=%s): %s", url, url_id, e)
                finally:
                    lanes.done(row)
        finally:
            with alive_lock:
                alive[0] -= 1
                if alive[0] == 0:
                    finished.set()

    threads = [threading.Thread(target=worker, name=f"scrape-fetch-{n + 1}", daemon=True)
               for n in range(workers)]
    for thread in threads:
        thread.start()

    last_flush = time.monotonic()
    while not finished.wait(1.0):
        with state.lock:
            pending = len(state.unflushed)
        if pending >= _PROGRESS_FLUSH_URLS or time.monotonic() - last_flush >= _PROGRESS_FLUSH_SECONDS:
            _flush_progress(log_id, state)
            last_flush = time.monotonic()
        if should_stop():
            break

    if not finished.is_set():
        # Stop handing out URLs; let in-flight fetches finish so their
        # results are saved and counted, then flush.
        lanes.close()
        if not finished.wait(_SCRAPE_STOP_GRACE_SECONDS):
            logger.warning("%d fetch(es) still running after %ds; they are fetched again on resume",
                           lanes.busy, _SCRAPE_STOP_GRACE_SECONDS)
    _flush_progress(log_id, state)

    if lanes.remaining == 0 and lanes.busy == 0:
        return 'done'
    if stop_event.is_set():
        return 'stopped'
    if time.time() > deadline:
        return 'deadline'
    return 'done'


def run_scrape_job(stop_event: threading.Event | None = None) -> str | None:
    """Fetch HTML for all researcher URLs (change detection via content hash).

    Extraction is owned by the continuous extraction worker — this job only
    downloads pages and validates draft URLs.

    The pass is resumable: every processed URL gets
    researcher_urls.scrape_checked_at, and an unfinished pass (interrupted,
    failed or killed) is continued by the next call instead of starting over.
    Setting stop_event ends it gracefully as 'interrupted'.

    Returns the final scrape_log status, or None if another process holds
    the scrape lock.
    """
    global _lock_conn, _scrape_lock_lost
    stop_event = stop_event if stop_event is not None else _scrape_stop_event
    lock_conn = _acquire_db_lock()
    if lock_conn is None:
        logger.warning("Scrape already in progress, skipping")
        return None
    with _lock_conn_guard:
        _lock_conn = lock_conn
        _scrape_lock_lost = False

    HTMLFetcher.clear_robots_cache()

    log_id = None
    status = None
    try:
        run = _start_or_resume_run()
        log_id = run['id']
        urls = Researcher.get_all_researcher_urls(checked_before=run['started_at'])
        state = _PassState(run['urls_checked'], run['urls_changed'])
        logger.info("Fetch pass #%d: %d URLs to check (%d already checked), %d workers",
                    log_id, len(urls), state.urls_checked, min(SCRAPE_CONCURRENCY, max(1, len(urls))))

        scrape_start = time.time()
        # The duration budget counts from the pass's first start, across resumes.
        started_epoch = run['started_at'].replace(tzinfo=timezone.utc).timestamp()
        deadline = started_epoch + _MAX_SCRAPE_DURATION_HOURS * 3600
        outcome = _fetch_pass(urls, log_id, state, stop_event, deadline)
        if outcome == 'deadline':
            logger.warning("Scrape deadline reached (%dh), stopping at %d/%d URLs",
                           _MAX_SCRAPE_DURATION_HOURS, state.urls_checked, state.urls_checked + len(urls))
        urls_checked, urls_changed = state.urls_checked, state.urls_changed
        fetch_phase_s = time.time() - scrape_start
        logger.info(f"Fetch phase done: {fetch_phase_s:.1f}s — {urls_checked} checked, {urls_changed} changed")

        _ensure_scrape_lock_held()
        if outcome == 'stopped':
            _mark_interrupted(log_id, urls_checked, urls_changed)
            status = 'interrupted'
            logger.info("Fetch pass #%d interrupted at %d URLs; the next run resumes it",
                        log_id, urls_checked)
        else:
            t0 = time.time()
            _validate_draft_urls()
            validate_s = time.time() - t0
            logger.info(f"Draft URL validation: {validate_s:.1f}s")

            total_s = time.time() - scrape_start
            update_scrape_log(log_id, "completed", urls_checked, urls_changed)
            status = 'completed'
            logger.info(f"Scrape completed: {urls_checked} checked, {urls_changed} changed — {total_s:.1f}s total")

    except Exception as e:
        logger.error("Scrape job failed: %s: %s", type(e).__name__, e)
        status = 'failed'
        if log_id:
            update_scrape_log(log_id, "failed", error_message=f"{type(e).__name__}: {e}")
    finally:
        with _lock_conn_guard:
            lock_to_release = _lock_conn
            lock_was_lost = _scrape_lock_lost
            _lock_conn = None
            _scrape_lock_lost = False
        if lock_to_release is not None:
            _release_db_lock(lock_to_release)
        elif not lock_was_lost:
            _release_db_lock(lock_conn)

    if status == 'interrupted':
        return status  # shutting down; the post-pass steps run after the resumed pass

    t0 = time.time()
    try:
        from backend.enrichment.paper_merge import merge_duplicate_papers
        merge_duplicate_papers()
    except Exception as e:
        logger.error("Paper merge failed: %s: %s", type(e).__name__, e)
    merge_s = time.time() - t0
    logger.info(f"Paper merge: {merge_s:.1f}s")
    try:
        # Merges, venue/status repairs and coauthor links all move the flag
        # behind the "Has Top-5" presets; a full recompute takes well under 1 s.
        from backend.database.researchers import refresh_all_has_top5
        changed = refresh_all_has_top5()
        if changed:
            logger.info("has_top5_pub refreshed for %d researchers", changed)
    except Exception as e:
        logger.error("has_top5_pub refresh failed: %s: %s", type(e).__name__, e)
    if os.environ.get("SITE_MINING_ENABLED", "false").lower() == "true" and _scheduler:
        _scheduler.add_job(run_site_mining_job, 'date', id='site_mining_after_scrape',
                           replace_existing=True, max_instances=1)
    return status


def _run_scrape_if_due() -> None:
    """API scheduler: resume an unfinished pass or start one that is due."""
    try:
        due, _ = scrape_due()
    except Exception as e:
        logger.error("Could not check scrape schedule: %s: %s", type(e).__name__, e)
        return
    if due:
        run_scrape_job()


def run_site_mining_job() -> dict:
    """Cheap mining owns a separate DB lock and bounded, durable work queue."""
    from backend.discovery.mining import run_site_mining_batch
    return run_site_mining_batch(apply=True)


def run_jel_classification_job() -> dict:
    """Scheduled, budgeted JEL classification batch (see backend.enrichment.jel_job)."""
    from backend.enrichment.jel_job import run_jel_classification_batch
    try:
        # The background lane (with the bio backfill): 20% of each minute's
        # LLM budget; extraction keeps 80%.
        with throttle.budget_share(_BACKGROUND_BUDGET_SHARE, "background"):
            return run_jel_classification_batch()
    except Exception as e:
        logger.error("JEL classification job failed: %s: %s", type(e).__name__, e)
        return {"stopped": "error"}


def run_top5_coverage_job(catchup: bool = False) -> None:
    """Top-5 coverage comparison. The weekly run always runs; the boot-time
    catch-up only when no result is a week old and nothing was tried in a day."""
    from backend.coverage.top5_job import run_top5_coverage_job as _run
    _run(force=not catchup, catchup=catchup)


def run_bio_backfill_job() -> dict:
    """Scheduled, budgeted bio backfill batch (see backend.pipeline.bio_backfill)."""
    from backend.pipeline.bio_backfill import run_bio_backfill_batch
    try:
        # Shares the background lane with JEL: together at most 20% of each
        # minute's LLM budget, so extraction keeps its 80%.
        with throttle.budget_share(_BACKGROUND_BUDGET_SHARE, "background"):
            return run_bio_backfill_batch()
    except Exception as e:
        logger.error("Bio backfill job failed: %s: %s", type(e).__name__, e)
        return {"stopped": "error"}


def _start_lock_keepalive() -> None:
    global _keepalive_thread
    if _keepalive_thread is not None and _keepalive_thread.is_alive():
        return
    _keepalive_stop.clear()
    _keepalive_thread = threading.Thread(
        target=_lock_keepalive_loop, name="lock-keepalive", daemon=True,
    )
    _keepalive_thread.start()
    logger.info("Lock keepalive thread started (interval=%ds)", _LOCK_KEEPALIVE_SECONDS)


def _stop_lock_keepalive() -> None:
    global _keepalive_thread
    if _keepalive_thread is None:
        return
    _keepalive_stop.set()
    _keepalive_thread.join(timeout=5)
    _keepalive_thread = None


def _handle_sigterm(signum: int, frame: object) -> None:
    """Handle SIGTERM/SIGINT for graceful shutdown in cloud environments.
    Waits for any running scrape job to complete before exiting."""
    logger.info("Received signal %s, shutting down scheduler gracefully...", signum)
    shutdown_scheduler()


def _enrichment_worker_loop() -> None:
    """Continuously enrich unenriched papers until stop event is set."""
    from backend.enrichment.openalex import enrich_new_publications

    logger.info("Enrichment worker started")
    consecutive_failures = 0
    enriched = 0

    while not _enrichment_stop_event.is_set():
        try:
            enriched = enrich_new_publications(limit=_ENRICHMENT_BATCH_SIZE)
            consecutive_failures = 0
            if enriched:
                logger.info("Enrichment cycle: %d papers enriched", enriched)
            else:
                logger.info("Enrichment cycle: no papers to enrich, sleeping %ds", _ENRICHMENT_IDLE_SECONDS)
        except Exception as e:
            enriched = 0
            consecutive_failures += 1
            logger.error("Enrichment cycle failed (%d consecutive): %s: %s",
                         consecutive_failures, type(e).__name__, e)

        if consecutive_failures >= _ENRICHMENT_BACKOFF_THRESHOLD:
            logger.warning("Enrichment backing off for %ds after %d consecutive failures",
                           _ENRICHMENT_BACKOFF_SECONDS, consecutive_failures)
            _enrichment_stop_event.wait(_ENRICHMENT_BACKOFF_SECONDS)
        elif enriched == 0:
            _enrichment_stop_event.wait(_ENRICHMENT_IDLE_SECONDS)

    logger.info("Enrichment worker stopped")


def start_enrichment_worker() -> None:
    """Start the enrichment background worker thread."""
    global _enrichment_thread
    if _enrichment_thread is not None and _enrichment_thread.is_alive():
        logger.warning("Enrichment worker already running")
        return

    _enrichment_stop_event.clear()
    _enrichment_thread = threading.Thread(
        target=as_worker(_enrichment_worker_loop),
        name="enrichment-worker",
        daemon=True,
    )
    _enrichment_thread.start()
    logger.info("Enrichment worker thread started")


def stop_enrichment_worker() -> None:
    """Stop the enrichment worker gracefully."""
    global _enrichment_thread
    if _enrichment_thread is None:
        return
    _enrichment_stop_event.set()
    _enrichment_thread.join(timeout=30)
    _enrichment_thread = None
    logger.info("Enrichment worker thread stopped")


def _persist_extraction_failure(row: dict, immediate: bool = False) -> None:
    """Record a page failure in the database so the poison-pill guard
    survives restarts (deploys restart the worker often). The in-memory
    counters in _extraction_worker_loop still pace retries within a process.
    immediate: the attempt ran out of time; the page cools down at once."""
    try:
        state = record_extraction_failure(row['id'], row.get('content_hash'), immediate=immediate)
    except Exception as e:
        logger.error("Could not persist extraction failure for url_id=%s: %s: %s",
                     row['id'], type(e).__name__, e)
        return
    if state and state.get('extraction_retry_at'):
        logger.warning("Extraction worker: url_id=%s (%s) failed %d times on this version; "
                       "skipped until %s", row['id'], row.get('url'),
                       state['extraction_failures'], state['extraction_retry_at'])


def _extraction_worker_loop(claims: "_ExtractionClaims | None" = None) -> None:
    """Continuously extract publications from changed pages until stopped.

    Free-tier Gemma pacing (measured 2026-06-09, see spec): calls take
    45-190s on real pages so the worker is latency-bound; the fixed delay
    only guards runs of tiny pages against the 30 RPM cap.
    """
    from backend.pipeline.extraction import extract_one_url

    # Parallel loops share one registry (start_extraction_worker); a loop
    # started on its own has nobody to share pages with.
    claims = claims if claims is not None else _ExtractionClaims()
    logger.info("Extraction worker started")
    url_failures: dict[int, int] = {}
    retry_at: dict[int, float] = {}
    failed_hashes: dict[int, str | None] = {}
    rate_limit_streak = 0
    processed = 0
    completed = 0
    pubs_total = 0

    while not _extraction_stop_event.is_set():
        # Expire all cooldowns, including rows found beyond the first batch.
        now = time.monotonic()
        for url_id in list(retry_at):
            if now >= retry_at[url_id]:
                retry_at.pop(url_id)
                failed_hashes.pop(url_id, None)
                url_failures.pop(url_id, None)
        try:
            queue = get_urls_needing_extraction(
                max_long_rereads=_EXTRACTION_LONG_REREADS_PER_BATCH)
        except Exception as e:
            logger.error("Extraction worker queue query failed: %s: %s", type(e).__name__, e)
            _extraction_stop_event.wait(_EXTRACTION_IDLE_SECONDS)
            continue

        for row in queue:
            url_id = row['id']
            if url_id in retry_at and (
                row.get('content_hash') != failed_hashes.get(url_id)
            ):
                retry_at.pop(url_id, None)
                failed_hashes.pop(url_id, None)
                url_failures.pop(url_id, None)
        pending = [r for r in queue if r['id'] not in retry_at]
        # Poisoned low IDs must not hide the rest of a queue larger than
        # the database's 200-row batch limit.
        if not pending and retry_at:
            try:
                pending = [r for r in get_urls_needing_extraction(
                               exclude_url_ids=tuple(retry_at),
                               max_long_rereads=_EXTRACTION_LONG_REREADS_PER_BATCH)
                           if r['id'] not in retry_at]
            except Exception:
                logger.exception("Extraction worker could not query past deferred pages")
        if not pending:
            _extraction_stop_event.wait(_EXTRACTION_IDLE_SECONDS)
            continue

        logger.info("Extraction worker: %d URLs pending (%d temporarily cooling down)",
                    len(pending), len(retry_at))

        attempted = 0
        polled_at = time.monotonic()
        finished_long_reread = False
        # Researchers whose changed page this loop passed over in this batch
        # (slot full, researcher busy): their never-extracted pages wait for
        # the next poll, see _ExtractionClaims.
        held_back: set = set()
        for row in pending:
            if _extraction_stop_event.is_set():
                break
            if attempted and time.monotonic() - polled_at >= _EXTRACTION_REQUEUE_SECONDS:
                break  # re-poll: pages changed or aged since this batch was ordered
            if finished_long_reread:
                # A batch holds only _EXTRACTION_LONG_REREADS_PER_BATCH of
                # them: re-poll so the freed slot gets the next one now, not
                # after _EXTRACTION_REQUEUE_SECONDS.
                break
            url_id = row['id']
            researcher_id = row.get('researcher_id')
            if row.get('never_extracted') and researcher_id in held_back:
                continue
            if not claims.claim(row):
                # A page another loop already finished holds nothing back.
                if (not row.get('never_extracted') and researcher_id is not None
                        and not claims.finished(row)):
                    held_back.add(researcher_id)
                continue  # another loop has this page or researcher
            attempted += 1
            finished_long_reread = bool(row.get('long_reread'))
            outcome = None
            try:
                with throttle.extraction_gate.hold(), throttle.budget_share(_EXTRACTION_BUDGET_SHARE, "extraction"):
                    outcome = extract_one_url(row)
            except Exception as e:
                logger.error("Extraction worker error on %s (id=%s): %s: %s",
                             row['url'], url_id, type(e).__name__, e)
            finally:
                claims.release(row, completed=outcome is not None and outcome.ok)

            processed += 1
            if outcome is not None and outcome.ok:
                rate_limit_streak = 0
                url_failures.pop(url_id, None)
                completed += 1
                pubs_total += outcome.pubs_count
                logger.info("Extraction worker completed url_id=%s (%s): %d pubs; %d/%d attempts successful",
                            url_id, outcome.status, outcome.pubs_count, completed, processed)
            elif outcome is not None and outcome.retry_after is not None:
                rate_limit_streak += 1
                delay = max(outcome.retry_after, min(60 * 2 ** min(rate_limit_streak - 1, 4), _EXTRACTION_BACKOFF_SECONDS))
                logger.warning("Extraction worker: quota limited (%d consecutive), sleeping %.0fs",
                               rate_limit_streak, delay)
                # Provider limits never count as a poisoned page.
                _extraction_stop_event.wait(delay)
                continue
            else:
                rate_limit_streak = 0
                # Only failures caused by the page persist across restarts:
                # an outage (5xx/connection) or an unexpected error (outcome
                # None, e.g. a database blip) must not park every page it
                # touches for hours. They still count in memory below.
                timed_out = outcome is not None and outcome.timed_out
                if outcome is not None and not outcome.provider_error:
                    _persist_extraction_failure(row, immediate=timed_out)
                url_failures[url_id] = url_failures.get(url_id, 0) + 1
                # An attempt that ran out of time held this loop for up to the
                # page budget: don't spend two more on it before cooling down.
                if timed_out or url_failures[url_id] >= _EXTRACTION_MAX_URL_FAILURES:
                    retry_at[url_id] = time.monotonic() + _EXTRACTION_URL_COOLDOWN_SECONDS
                    failed_hashes[url_id] = row.get('content_hash')
                    logger.warning("Extraction worker: cooling down url_id=%s (%s) after %d failures for %ds",
                                   url_id, row['url'], url_failures[url_id], _EXTRACTION_URL_COOLDOWN_SECONDS)

            if processed % 25 == 0:
                logger.info("Extraction worker progress: %d attempts, %d completed URLs, %d pubs total",
                            processed, completed, pubs_total)

            # Invalid output/timeouts affect this page; only explicit quota errors
            # pause the provider for every page.
            _extraction_stop_event.wait(_EXTRACTION_DELAY_SECONDS)

        if not attempted and not _extraction_stop_event.is_set():
            # Every pending page is with another loop: wait for them instead
            # of re-polling the queue in a tight loop.
            _extraction_stop_event.wait(_EXTRACTION_CLAIMED_WAIT_SECONDS)

    logger.info("Extraction worker stopped (%d attempts, %d completed URLs, %d pubs)",
                processed, completed, pubs_total)


def start_extraction_worker() -> None:
    """Start the extraction worker: _EXTRACTION_CONCURRENCY parallel loops."""
    global _extraction_thread, _extraction_threads
    if _extraction_thread is not None and _extraction_thread.is_alive():
        logger.warning("Extraction worker already running")
        return

    _extraction_stop_event.clear()
    claims = _ExtractionClaims()
    _extraction_threads = []
    for n in range(_EXTRACTION_CONCURRENCY):
        thread = threading.Thread(
            target=as_worker(_extraction_worker_loop),
            args=(claims,),
            name="extraction-worker" if n == 0 else f"extraction-worker-{n + 1}",
            daemon=True,
        )
        thread.start()
        _extraction_threads.append(thread)
    _extraction_thread = _extraction_threads[0]
    logger.info("Extraction worker started with %d parallel loops", _EXTRACTION_CONCURRENCY)


def stop_extraction_worker() -> None:
    """Stop the extraction worker gracefully."""
    global _extraction_thread, _extraction_threads
    if _extraction_thread is None:
        return
    _extraction_stop_event.set()
    threads = _extraction_threads or [_extraction_thread]
    deadline = time.monotonic() + 30
    threads[0].join(timeout=30)
    for thread in threads[1:]:  # all within the same 30 s
        thread.join(timeout=max(deadline - time.monotonic(), 0.1))
    _extraction_thread = None
    _extraction_threads = []
    logger.info("Extraction worker threads stopped")


def start_scheduler() -> None:
    """Start the APScheduler BackgroundScheduler with the configured interval.

    Uses a MySQL advisory lock to ensure only one Gunicorn worker runs the
    scheduler, preventing duplicate scrape triggers from multiple workers.
    """
    global _scheduler, _scheduler_lock_conn
    if _scheduler is not None:
        logger.warning("Scheduler already running")
        return

    # Acquire a non-blocking advisory lock so only one worker runs the scheduler.
    # The lock is held for the lifetime of the connection; if the worker dies,
    # the connection drops and another worker can acquire it.
    conn = None
    try:
        conn = mysql.connector.connect(**db_config)
        cursor = conn.cursor()
        cursor.execute("SET SESSION wait_timeout = %s", (_LOCK_CONN_WAIT_TIMEOUT,))
        cursor.execute("SELECT GET_LOCK(%s, 0)", (_SCHEDULER_LOCK_NAME,))
        result = cursor.fetchone()
        cursor.close()
        if not (result and result[0] == 1):
            conn.close()
            logger.info("Another worker owns the scheduler lock — this worker handles API requests only")
            return
        with _lock_conn_guard:
            _scheduler_lock_conn = conn  # keep connection alive to hold the lock
    except Exception as e:
        logger.warning("Could not acquire scheduler lock: %s — skipping scheduler", e)
        if _scheduler_lock_conn is not conn:
            _close_lock_connection(conn)
        return

    _cleanup_stale_scrape_logs()

    # Register signal handlers so cloud container SIGTERM completes the current job
    signal.signal(signal.SIGTERM, _handle_sigterm)
    signal.signal(signal.SIGINT, _handle_sigterm)

    _scrape_stop_event.clear()
    # Scheduler jobs are background work: their connections come from the
    # worker pool, so a stuck job cannot starve the API's request handlers.
    _scheduler = BackgroundScheduler(executors={
        'default': ThreadPoolExecutor(10, pool_kwargs={'initializer': mark_worker_thread}),
    })
    if SCRAPE_IN_API:
        _scheduler.add_job(
            run_scrape_job,
            'interval',
            hours=SCRAPE_INTERVAL_HOURS,
            id='scrape_job',
        )
    # Also with SCRAPE_IN_API=false: the advisory lock is shared across
    # processes, so the sweep stays correct for the scraper service's runs.
    _scheduler.add_job(
        _cleanup_stale_scrape_logs,
        'interval',
        hours=1,
        id='stale_scrape_cleanup',
    )
    _scheduler.add_job(
        _purge_email_login_codes,
        'interval',
        hours=1,
        id='email_login_code_purge',
        max_instances=1,
        coalesce=True,
    )
    _scheduler.start()
    if SCRAPE_IN_API:
        logger.info(f"Scheduler started: scraping every {SCRAPE_INTERVAL_HOURS} hours")
    else:
        logger.info("Scheduler started: SCRAPE_IN_API=false, the scraper service runs the fetch pass")

    _start_lock_keepalive()

    if os.environ.get("SITE_MINING_ENABLED", "false").lower() == "true":
        _scheduler.add_job(run_site_mining_job, 'interval', hours=1,
                           id='site_mining', max_instances=1, coalesce=True,
                           misfire_grace_time=600)
        logger.info("Cheap site mining scheduled hourly; department directories refresh weekly")

    if SCRAPE_ON_STARTUP and SCRAPE_IN_API:
        # Resumes a pass the last restart interrupted, or starts one if due;
        # a restart no longer begins a new full pass.
        logger.info("SCRAPE_ON_STARTUP is true, resuming or starting a due scrape in background")
        threading.Thread(target=as_worker(_run_scrape_if_due), name="startup-scrape").start()

    if ENRICHMENT_WORKER_ENABLED:
        start_enrichment_worker()

    if EXTRACTION_WORKER_ENABLED:
        start_extraction_worker()

    if DIGEST_ENABLED:
        from backend.digest import run_weekly_digest
        _scheduler.add_job(
            run_weekly_digest,
            'cron',
            day_of_week='mon',
            hour=8,
            minute=0,
            id='weekly_digest',
        )
        logger.info("Weekly digest job scheduled for Mondays 8:00 UTC")

    if os.environ.get("SEARLO_API_KEY"):
        from backend.discovery.engine import run_discovery_batch
        _scheduler.add_job(
            run_discovery_batch,
            'cron',
            hour=5,
            minute=0,
            id='url_discovery',
        )
        logger.info("URL discovery job scheduled for daily at 05:00 UTC")

    if JEL_CLASSIFICATION_ENABLED:
        _scheduler.add_job(
            run_jel_classification_job,
            'interval',
            minutes=_JEL_INTERVAL_MINUTES,
            id='jel_classification',
            max_instances=1,
            coalesce=True,
            misfire_grace_time=600,
        )
        logger.info("JEL classification scheduled every %d minutes", _JEL_INTERVAL_MINUTES)

    if BIO_BACKFILL_ENABLED:
        _scheduler.add_job(
            run_bio_backfill_job,
            'interval',
            minutes=_BIO_BACKFILL_INTERVAL_MINUTES,
            id='bio_backfill',
            max_instances=1,
            coalesce=True,
            misfire_grace_time=600,
        )
        logger.info("Bio backfill scheduled every %d minutes", _BIO_BACKFILL_INTERVAL_MINUTES)

    if TOP5_COVERAGE_ENABLED:
        # Sundays at a quiet hour, after the 03:00 UTC backup (always runs). The
        # boot-time run catches up when no result is newer than 8 days and nothing
        # was attempted in the last 24 h (failed attempts are recorded); it waits
        # 15 minutes so it does not compete with startup work.
        _scheduler.add_job(
            run_top5_coverage_job,
            'cron',
            day_of_week='sun',
            hour=4,
            minute=30,
            id='top5_coverage',
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )
        _scheduler.add_job(
            run_top5_coverage_job,
            'date',
            run_date=datetime.now(timezone.utc) + timedelta(minutes=15),
            kwargs={'catchup': True},
            id='top5_coverage_catchup',
        )
        logger.info("Top-5 coverage job scheduled for Sundays 04:30 UTC (catch-up check in 15 min)")

    if QUALITY_REVIEW_ENABLED:
        from backend.enrichment.review_batch import submit_review_batch, check_review_batches
        _scheduler.add_job(
            submit_review_batch,
            'cron',
            hour=10,
            minute=0,
            id='review_batch_submit',
            kwargs={'limit': 100},
        )
        _scheduler.add_job(
            check_review_batches,
            'interval',
            hours=3,
            id='review_batch_check',
        )
        logger.info("Quality review jobs scheduled: submit daily 10:00 UTC, check every 3h")


def shutdown_scheduler() -> None:
    """Shut down the scheduler gracefully, waiting for any running job to complete."""
    global _scheduler, _scheduler_lock_conn
    # A running fetch pass finishes its in-flight URLs, records its progress
    # and ends as 'interrupted'; the next run resumes it.
    _scrape_stop_event.set()
    _stop_lock_keepalive()
    stop_enrichment_worker()
    stop_extraction_worker()
    if _scheduler is not None:
        from backend.enrichment.jel_job import request_stop as _stop_jel
        _stop_jel()
        from backend.pipeline.bio_backfill import request_stop as _stop_bio_backfill
        _stop_bio_backfill()
        _scheduler.shutdown(wait=True)
        _scheduler = None
        logger.info("Scheduler shut down")
    with _lock_conn_guard:
        scheduler_lock_conn = _scheduler_lock_conn
        _scheduler_lock_conn = None
    if scheduler_lock_conn is not None:
        try:
            cursor = scheduler_lock_conn.cursor()
            cursor.execute("SELECT RELEASE_LOCK(%s)", (_SCHEDULER_LOCK_NAME,))
            cursor.fetchone()
            cursor.close()
            scheduler_lock_conn.close()
        except Exception:
            pass
