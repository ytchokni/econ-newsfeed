"""Paced read of researchers' own homepages: missing bios (issue #258) and
the employer the page states (backend.pipeline.page_affiliation).

The #258 cleanup sets about 3,500 bios to NULL, and affiliations came from
RePEc/OpenAlex, never from the homepage. Normal extraction only re-reads a
HOME page when it changes, so without this job most of them would stay as
they are. One call per researcher answers both. Each run:

1. picks researchers whose active own page (HOME/HOMEPAGE, else the
   RePEc-registered ``personal`` page) has stored text and is due: no bio
   (or, when ``BIO_QUOTES_ENABLED`` is on or in a dry run, an AI-written bio
   that a quote from the page could replace) and not tried at this content
   hash, or, when ``PAGE_AFFILIATION_ENABLED``
   is on (or in a dry run), its employer not yet read at this content hash
   (``researcher_affiliation_checks``; not for pages flagged
   ``owner_not_named``). A page is not asked again until it changes; failed
   calls retry after ``RETRY_FAILED_AFTER_HOURS``. Missing bios go first,
   then researchers with more papers;
2. makes at most ``BIO_BACKFILL_BATCH_CALLS`` LLM calls, one at a time, with
   ``BIO_BACKFILL_DELAY_SECONDS`` between them, and at most
   ``BIO_BACKFILL_DAILY_LIMIT`` per UTC day (counted in
   ``researcher_bio_backfill``, so CLI and scheduled runs share it);
3. stops at the first quota/account refusal, so the extraction worker, which
   uses the same free-tier key, gets the quota back at once;
4. yields to extraction like the JEL job (#286): no run (and no further
   call) within ``BIO_BACKFILL_YIELD_AFTER_QUOTA_MINUTES`` of an extraction
   quota refusal recorded in ``llm_quota_signals``, and no run while more
   than ``BIO_BACKFILL_MAX_BACKLOG`` pages wait for extraction, so it only
   uses quota once the extraction backlog is cleared.

Bios are only written while the researcher still has none, so a bio that
normal extraction saved in the meantime is never replaced, except that a
passage quoted from the page (``backend.pipeline.bio_quote``) replaces an
AI-written bio. The employer is
saved by the rules of ``backend.pipeline.page_affiliation`` and only while
``PAGE_AFFILIATION_ENABLED`` is on. A dry run (``--dry-run``) makes the LLM
calls (logged in ``llm_usage`` like any call) but writes no researcher data
and no attempt or check records, so its calls do not count against the
daily limit; it is capped at ``DRY_RUN_MAX_CALLS`` calls. The job is off by
default (``BIO_BACKFILL_ENABLED``); a MySQL advisory lock keeps CLI and
scheduled runs apart.
"""
from __future__ import annotations

import logging
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone

import mysql.connector

from backend.config import db_config
from backend.database import execute_query, fetch_all, fetch_one
from backend.database.llm import count_extraction_backlog, get_last_llm_quota_limit
from backend.pipeline.bio_quote import IS_QUOTE_SQL, quotes_enabled
from backend.pipeline.page_affiliation import (
    FAILED, KEPT, NONE, OWNER_NOT_NAMED, SAME, SET, employer_writes_enabled, record_check,
    save_page_profile,
)

logger = logging.getLogger(__name__)

_LOCK_NAME = "econ_bio_backfill"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


BATCH_CALLS = _env_int("BIO_BACKFILL_BATCH_CALLS", 10)
DAILY_LIMIT = _env_int("BIO_BACKFILL_DAILY_LIMIT", 150)
DELAY_SECONDS = _env_float("BIO_BACKFILL_DELAY_SECONDS", 30.0)
MAX_BACKLOG = _env_int("BIO_BACKFILL_MAX_BACKLOG", 50)
YIELD_AFTER_QUOTA_MINUTES = _env_int("BIO_BACKFILL_YIELD_AFTER_QUOTA_MINUTES", 15)
RETRY_FAILED_AFTER_HOURS = 24
# Dry-run calls are not counted against DAILY_LIMIT, so they get their own cap.
DRY_RUN_MAX_CALLS = 50
_MAX_CONSECUTIVE_FAILURES = 3

_stop_event = threading.Event()


def request_stop() -> None:
    """Ask a running batch to stop after its current call (scheduler shutdown)."""
    _stop_event.set()


@dataclass
class BioBackfillStats:
    considered: int = 0
    llm_calls: int = 0
    saved: int = 0
    no_bio: int = 0
    rejected: int = 0
    failed: int = 0
    skipped_has_bio: int = 0
    affiliation_set: int = 0
    affiliation_same: int = 0
    affiliation_kept: int = 0
    quoted: int = 0
    dry_run: bool = False
    employers: list = field(default_factory=list)  # dry runs: what each page said
    calls_today_before: int = 0
    extraction_backlog: int = 0
    stopped: str = "done"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _acquire_lock():
    conn = None
    try:
        conn = mysql.connector.connect(**db_config)
        cursor = conn.cursor()
        cursor.execute("SELECT GET_LOCK(%s, 0)", (_LOCK_NAME,))
        row = cursor.fetchone()
        cursor.close()
        if row and row[0] == 1:
            return conn
        conn.close()
    except Exception as e:
        logger.error("Bio backfill: could not take advisory lock: %s", e)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return None


def _release_lock(conn) -> None:
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT RELEASE_LOCK(%s)", (_LOCK_NAME,))
        cursor.fetchone()
        cursor.close()
    except Exception:
        logger.debug("Bio backfill: lock release failed", exc_info=True)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def count_backfill_calls_since(since: datetime) -> int:
    row = fetch_one(
        "SELECT COUNT(*) AS n FROM researcher_bio_backfill WHERE attempted_at >= %s",
        (since,),
    )
    return int(row["n"]) if row else 0


def _extraction_refused_recently() -> bool:
    """True when extraction hit a provider refusal within the yield window."""
    if YIELD_AFTER_QUOTA_MINUTES <= 0:
        return False
    last = get_last_llm_quota_limit("extraction")
    return last is not None and last > _utcnow() - timedelta(minutes=YIELD_AFTER_QUOTA_MINUTES)


def get_backfill_candidates(limit: int, now: datetime, include_employer: bool = True,
                            requote: bool = False) -> list[dict]:
    """Researchers whose own page is due for a read (see the module docstring).

    One row per researcher, for one page: their first HOME page if they have
    one, else their first ``personal`` page (always the same page, so a
    second page never makes the first due again). Without
    ``include_employer`` only missing bios make a researcher due; with
    ``requote`` so does an AI-written bio (not a quote) not yet read at this
    page version.
    """
    retry_before = now - timedelta(hours=RETRY_FAILED_AFTER_HOURS)
    employer_due = "" if include_employer else "FALSE AND "
    bio_due = f"(r.description IS NULL OR NOT {IS_QUOTE_SQL})" if requote else "r.description IS NULL"
    rows = fetch_all(
        f"""SELECT r.id AS researcher_id, u.id AS url_id, u.url, h.content_hash,
                  u.ownership_flag, (r.description IS NULL) AS needs_bio,
                  (SELECT COUNT(*) FROM authorship a WHERE a.researcher_id = r.id) AS n_pubs
           FROM researchers r
           JOIN researcher_urls u
             ON u.id = (SELECT u2.id FROM researcher_urls u2
                        JOIN html_content h2 ON h2.url_id = u2.id AND h2.content_hash IS NOT NULL
                        WHERE u2.researcher_id = r.id AND u2.is_active
                          AND UPPER(TRIM(u2.page_type)) IN ('HOME', 'HOMEPAGE', 'PERSONAL')
                        ORDER BY UPPER(TRIM(u2.page_type)) = 'PERSONAL', u2.id
                        LIMIT 1)
           JOIN html_content h ON h.url_id = u.id
           LEFT JOIN researcher_bio_backfill b ON b.researcher_id = r.id
           LEFT JOIN researcher_affiliation_checks c ON c.researcher_id = r.id
           WHERE r.hidden = 0
             AND (({bio_due}
                   AND (b.researcher_id IS NULL
                        OR NOT (b.content_hash <=> h.content_hash)
                        OR (b.outcome = 'failed' AND b.attempted_at < %s)))
               OR ({employer_due}NOT (u.ownership_flag <=> 'owner_not_named')
                   AND (c.researcher_id IS NULL
                        OR NOT (c.content_hash <=> h.content_hash)
                        OR (c.outcome = 'failed' AND c.checked_at < %s))))
           ORDER BY needs_bio DESC, n_pubs DESC, r.id
           LIMIT %s""",
        (retry_before, retry_before, limit),
    )
    return list(rows)


def _record_attempt(researcher_id: int, url_id: int, content_hash: str | None,
                    outcome: str, now: datetime) -> None:
    execute_query(
        """INSERT INTO researcher_bio_backfill
               (researcher_id, url_id, content_hash, outcome, attempted_at, attempts)
           VALUES (%s, %s, %s, %s, %s, 1)
           ON DUPLICATE KEY UPDATE url_id = VALUES(url_id), content_hash = VALUES(content_hash),
               outcome = VALUES(outcome), attempted_at = VALUES(attempted_at),
               attempts = attempts + 1""",
        (researcher_id, url_id, content_hash, outcome, now),
    )


def run_bio_backfill_batch(
    *,
    max_calls: int | None = None,
    daily_limit: int | None = None,
    delay_seconds: float | None = None,
    max_backlog: int | None = None,
    use_lock: bool = True,
    dry_run: bool = False,
) -> dict:
    """Run one bounded backfill batch. Returns run statistics.

    ``max_backlog`` < 0 disables both yield checks (extraction backlog and
    recent extraction quota refusals) for manual CLI runs. ``dry_run`` makes
    the calls (logged in ``llm_usage``) but writes no researcher data and no
    attempt or check record, so the calls do not count against the daily
    limit; it is capped at DRY_RUN_MAX_CALLS calls and lists what each page
    said in ``employers``, as the employer rules would apply it.
    """
    max_backlog = MAX_BACKLOG if max_backlog is None else max_backlog
    max_calls = BATCH_CALLS if max_calls is None else max_calls
    daily_limit = DAILY_LIMIT if daily_limit is None else daily_limit
    delay_seconds = DELAY_SECONDS if delay_seconds is None else delay_seconds
    if dry_run:
        max_calls = min(max_calls, DRY_RUN_MAX_CALLS)
    stats = BioBackfillStats(dry_run=dry_run)

    lock_conn = _acquire_lock() if use_lock else None
    if use_lock and lock_conn is None:
        stats.stopped = "locked"
        logger.info("Bio backfill: another run holds the lock; skipping")
        return asdict(stats)
    _stop_event.clear()
    try:
        _run(stats, max_calls, daily_limit, delay_seconds, max_backlog)
    finally:
        if lock_conn is not None:
            _release_lock(lock_conn)
    logger.info("Bio backfill run: %s", asdict(stats))
    return asdict(stats)


def _run(stats: BioBackfillStats, max_calls: int, daily_limit: int, delay_seconds: float,
         max_backlog: int = -1) -> None:
    from backend.pipeline.description import request_description
    from backend.pipeline.html_fetcher import CONTENT_MAX_CHARS

    now = _utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    stats.calls_today_before = count_backfill_calls_since(day_start)
    budget = min(max_calls, max(0, daily_limit - stats.calls_today_before))
    if budget <= 0:
        stats.stopped = "daily_limit"
        return
    yield_to_extraction = max_backlog >= 0
    if yield_to_extraction:
        if _extraction_refused_recently():
            stats.stopped = "extraction_quota"
            logger.info("Bio backfill: extraction was refused by the provider recently; yielding")
            return
        stats.extraction_backlog = count_extraction_backlog()
        if stats.extraction_backlog > max_backlog:
            stats.stopped = "extraction_backlog"
            logger.info("Bio backfill: %d pages wait for extraction (> %d); yielding",
                        stats.extraction_backlog, max_backlog)
            return

    employer = employer_writes_enabled()
    quotes = quotes_enabled()
    candidates = get_backfill_candidates(budget, now, include_employer=employer or stats.dry_run,
                                         requote=quotes or stats.dry_run)
    if not candidates:
        stats.stopped = "nothing_due"
        return

    consecutive_failures = 0
    for idx, cand in enumerate(candidates):
        if _stop_event.is_set():
            stats.stopped = "stop_requested"
            break
        if yield_to_extraction and idx and _extraction_refused_recently():
            stats.stopped = "extraction_quota"
            break
        rid, url_id, url = cand["researcher_id"], cand["url_id"], cand["url"]
        stats.considered += 1
        page = fetch_one(
            "SELECT content, content_hash FROM html_content WHERE url_id = %s", (url_id,),
        )
        text = (page or {}).get("content") or ""
        content_hash = (page or {}).get("content_hash") or cand["content_hash"]
        if not text.strip():
            if not stats.dry_run:
                _record_attempt(rid, url_id, content_hash, "no_bio", now)
                if employer:
                    record_check(rid, url_id, content_hash, NONE, now=now)
            stats.no_bio += 1
            continue

        page_text = text[:CONTENT_MAX_CHARS]
        result = request_description(page_text, url, want_quote=quotes or stats.dry_run)
        if result.retry_after is not None:
            # Quota/account refusal: hand the shared key back to extraction.
            stats.stopped = "rate_limited"
            logger.warning(
                "Bio backfill: provider refused the call (retry after %.0fs); "
                "stopping this run so extraction keeps the quota", result.retry_after,
            )
            break
        stats.llm_calls += 1

        if result.failed:
            outcome = "failed"
            stats.failed += 1
            consecutive_failures += 1
            if not stats.dry_run and employer:
                record_check(rid, url_id, content_hash, FAILED, now=now)
        else:
            consecutive_failures = 0
            seen: list[dict] = []
            employer_outcome = save_page_profile(
                rid, url=url, url_id=url_id, content_hash=content_hash, page_text=page_text,
                result=result, owner_named=cand.get("ownership_flag") != OWNER_NOT_NAMED,
                keep_description=True, dry_run=stats.dry_run, report=seen, employer=employer,
                quotes=quotes,
            )
            if stats.dry_run:
                stats.employers.extend(seen)
            bio = seen[-1]["bio"] if seen else None
            stats.affiliation_set += employer_outcome == SET
            stats.affiliation_same += employer_outcome == SAME
            stats.affiliation_kept += employer_outcome == KEPT
            if bio == "quote":
                outcome = "quoted"
                stats.quoted += 1
            elif bio == "ai":
                outcome = "saved"
                stats.saved += 1
            elif result.description:
                outcome = "saved"
                stats.skipped_has_bio += 1
            elif result.rejected:
                outcome = "rejected"
                stats.rejected += 1
            else:
                outcome = "no_bio"
                stats.no_bio += 1
        if not stats.dry_run:
            _record_attempt(rid, url_id, content_hash, outcome, now)

        if consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
            stats.stopped = "failures"
            logger.warning("Bio backfill: %d consecutive failures; stopping run",
                           consecutive_failures)
            break
        if idx + 1 < len(candidates) and _stop_event.wait(delay_seconds):
            stats.stopped = "stop_requested"
            break
