"""Order of the extraction queue (pages whose content_hash != extracted_hash).

The worker used to take pages in researcher_urls.id order, so the newest
URLs (mostly HOME pages added by site mining, ids at the end of the table)
waited behind every change to older pages. The order is now, highest first:

1. Changed pages that have waited at least CHANGED_PAGE_GRACE_HOURS.
   Diff extraction compares the page with the previous *fetched* version,
   so a change left waiting through a second change would be compared with
   the wrong baseline and lost. Changed pages are a small share of the
   capacity (a few hundred a day), and the feed shows them.
2. Pages never extracted (coverage backlog).
3. Changed pages that changed recently.

Within each tier, pages of researchers with a top-5 journal paper or a
recent feed event, and publication/research pages, come first, and
never-extracted pages whose text names a top-5 journal (`top5_venue`, see
mark_top5_venue_pages) get the largest head start; each hour
waited counts like an hour of head start, so nothing waits forever behind
newer pages of the same tier. Waiting is measured from content_changed_at;
rows that last changed before that column existed fall back to their last
fetch, which understates their wait until they next change. Ties go to the
lower URL id (old behaviour).

A researcher's never-extracted pages wait for that researcher's pending
changed pages (see prioritise), and while a backlog exists a fresh change
waits up to 12 h before it overtakes the never-extracted pages: a deliberate
trade of some feed latency for coverage.

Long-page re-reads (`long_reread`, see mark_long_rereads) are previously
extracted pages whose raw text is over CONTENT_MAX_CHARS and whose last
extraction predates chunking, so their tail was never read: the next extraction reads the whole
page in chunks (_backfill_long_page or the changed-long-page full read in
backend.pipeline.extraction). #283 re-queued about 760 of them at once on
27 Nov 2026; they were the oldest changed pages, took both worker slots and
starved the diffs that make the feed (diff calls fell from 700-1,100 a day to
4-65). They are mostly silent seed reads, several calls each, and a full read
needs no protection from a second change, so they get no head start and
count as having waited LONG_REREAD_DELAY_HOURS less than they have. They stay
in their tier, ahead of never-extracted pages and fresh changes, and waiting
still ages them past any ordinary page, so they never starve; the worker runs
at most EXTRACTION_LONG_REREAD_SLOTS of them at once
(backend.pipeline.scheduler), so the other loop keeps taking ordinary pages.

Because they outrank the never-extracted backlog, a few hundred re-reads
filled the worker's 200-row batch on their own (11 Dec 2026: 193 of 200);
with one slot for them the other loop found only the handful of other rows
left, most of them held behind a re-read of the same researcher, and waited.
The worker therefore asks for at most `max_long_rereads` of them per batch
(see prioritise): the rest, and the never-extracted pages of their
researchers, move behind everything else, so the batch is filled with work
any loop can take.

Top-5 venue pages: on 15 Dec 2026 11,600 active pages had never been
extracted and the worker read about 400 of them a day. 234 of the 757 top-5
articles (AER, Econometrica, JPE, QJE, REStud, since 2020) missing from the
About page's coverage were listed on such a page, and 171 of those 181 pages
name a top-5 journal in their text, against 1,700 of the 11,600. The
researcher-level top-5 signal cannot see them: it reads papers already
saved, and these pages were never read. A never-extracted page whose stored
text names one of the five journals therefore counts as having waited
TOP5_VENUE_BONUS_HOURS longer, so these ~1,700 pages are read within days
instead of a month. Changed pages are unaffected (tier 2 still goes first).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone

from backend.database.connection import fetch_all
from backend.database.top_presets import TOP5_JOURNALS

logger = logging.getLogger(__name__)

CHANGED_PAGE_GRACE_HOURS = 12
# Head start in hours of waiting.
TOP5_BONUS_HOURS = 48
RECENT_ACTIVITY_BONUS_HOURS = 24
PAPER_PAGE_BONUS_HOURS = 12
# Never-extracted pages naming a top-5 journal (see the module docstring).
# Two weeks: ahead of every other never-extracted page, whose wait is counted
# from a mass re-fetch on 9 Dec 2026 or understated by the last fetch.
TOP5_VENUE_BONUS_HOURS = 336
RECENT_ACTIVITY_DAYS = 365
SIGNALS_TTL_SECONDS = 3600
# A long-page re-read gets no head start and counts as having waited this many
# hours less: ordinary changed pages (the diffs that make the feed) go first
# unless the re-read has waited a week longer than they have. In November 2026
# the oldest ordinary changed page had waited about that long.
LONG_REREAD_DELAY_HOURS = 168
# Same threshold as backend.pipeline.html_fetcher (not imported at module
# level: that module imports this package).
CONTENT_MAX_CHARS = int(os.environ.get("CONTENT_MAX_CHARS") or 20000)

_PAPER_PAGE_TYPES = frozenset({"RESEARCH", "PUBLICATIONS", "WORKING_PAPERS", "PAPERS"})

# Maintained by #277's exact Top-5 rule (backend.database.researchers).
_TOP5_SQL = "SELECT id AS researcher_id FROM researchers WHERE has_top5_pub = TRUE"
_RECENT_SQL = """
    SELECT DISTINCT a.researcher_id
    FROM feed_events fe JOIN authorship a ON a.publication_id = fe.paper_id
    WHERE fe.event_type IN ('new_paper', 'status_change')
      AND fe.created_at >= NOW() - INTERVAL %s DAY
"""

_signals_lock = threading.Lock()
_signals: tuple[float, frozenset[int], frozenset[int]] | None = None


def researcher_signals() -> tuple[frozenset[int], frozenset[int]]:
    """(top-5 researcher ids, recently active researcher ids), cached for an hour.

    Two separate indexed queries take about a second on production; joined
    into the queue query as subqueries they took a minute. A failed refresh
    keeps the previous sets (or none): ordering is an optimisation and must
    never stop extraction.
    """
    global _signals
    now = time.monotonic()
    with _signals_lock:
        if _signals is not None and now - _signals[0] < SIGNALS_TTL_SECONDS:
            return _signals[1], _signals[2]
        try:
            top5 = frozenset(r["researcher_id"] for r in fetch_all(_TOP5_SQL))
            recent = frozenset(r["researcher_id"] for r in fetch_all(_RECENT_SQL, (RECENT_ACTIVITY_DAYS,)))
        except Exception as e:
            logger.warning("Extraction queue: researcher signals unavailable: %s: %s",
                           type(e).__name__, e)
            if _signals is not None:
                # Retry after a few minutes rather than on every poll.
                _signals = (now - SIGNALS_TTL_SECONDS + 300, _signals[1], _signals[2])
                return _signals[1], _signals[2]
            return frozenset(), frozenset()
        _signals = (now, top5, recent)
        return top5, recent


def reset_signals_cache() -> None:
    global _signals
    with _signals_lock:
        _signals = None


# url_id -> (content_hash, page text is over CONTENT_MAX_CHARS). Measuring a
# page reads its MEDIUMTEXT, so each page version is measured once per process.
_length_lock = threading.Lock()
_long_by_url: dict[int, tuple[str | None, bool]] = {}
_LENGTH_CACHE_MAX = 50000


# Stored HTML is parsed for at most this many pages per poll (~50 ms each on
# production); the rest are measured on later polls.
MAX_PARSES_PER_POLL = 300


def mark_long_rereads(rows: list[dict], chunk: int = 200, parse_chunk: int = 20) -> None:
    """Set row["long_reread"] on queue rows (see the module docstring).

    Rows need `extracted_untruncated` (html_content). Only previously
    extracted rows whose last extraction was not chunked are measured, with
    the test extraction uses (html_fetcher.page_cut_before_chunking): the
    length of the raw text extracted from the stored HTML, which earlier
    extractions cut, not of the stored text, which is normalized and can be
    shorter (4 Dec 2026: pages of 19.5-20k stored characters were re-read
    whole without counting against the re-read slot). Stored text over the
    limit settles it without parsing: normalization never lengthens text.
    A failed lookup leaves rows unmarked: ordering must never stop extraction.
    """
    from backend.pipeline.html_fetcher import page_cut_before_chunking

    candidates = []
    with _length_lock:
        for r in rows:
            r["long_reread"] = False
            if r.get("never_extracted") or r.get("extracted_untruncated"):
                continue
            cached = _long_by_url.get(r["id"])
            if cached is not None and cached[0] == r.get("content_hash"):
                r["long_reread"] = cached[1]
            else:
                candidates.append(r)
    if not candidates:
        return
    by_id = {r["id"]: r for r in candidates}
    ids = list(by_id)
    measured: dict[int, bool] = {}
    to_parse: list[int] = []
    try:
        for start in range(0, len(ids), chunk):
            part = ids[start:start + chunk]
            for f in fetch_all(
                "SELECT url_id, CHAR_LENGTH(content) > %s AS stored_long, "
                "(raw_html IS NOT NULL AND raw_html != '') AS has_html FROM html_content "
                "WHERE url_id IN (" + ",".join(["%s"] * len(part)) + ")",
                (CONTENT_MAX_CHARS, *part),
            ) or []:
                if f["url_id"] not in by_id:
                    continue
                if f["stored_long"] or not f["has_html"]:
                    measured[f["url_id"]] = bool(f["stored_long"])
                else:
                    to_parse.append(f["url_id"])
        for start in range(0, min(len(to_parse), MAX_PARSES_PER_POLL), parse_chunk):
            part = to_parse[start:min(start + parse_chunk, MAX_PARSES_PER_POLL)]
            for f in fetch_all(
                "SELECT url_id, raw_html FROM html_content "
                "WHERE url_id IN (" + ",".join(["%s"] * len(part)) + ")",
                tuple(part),
            ) or []:
                if f["url_id"] in by_id:
                    measured[f["url_id"]] = page_cut_before_chunking(f["raw_html"], None)
    except Exception as e:
        logger.warning("Extraction queue: page lengths unavailable: %s: %s", type(e).__name__, e)
    with _length_lock:
        if len(_long_by_url) + len(measured) > _LENGTH_CACHE_MAX:
            _long_by_url.clear()
        for url_id, is_long in measured.items():
            by_id[url_id]["long_reread"] = is_long
            _long_by_url[url_id] = (by_id[url_id].get("content_hash"), is_long)


def reset_length_cache() -> None:
    with _length_lock:
        _long_by_url.clear()
    with _venue_lock:
        _venue_by_url.clear()


# Lower-case full names; html_content.content is utf8mb4_unicode_ci, so LIKE
# ignores case. Plain LIKE rather than REGEXP_LIKE: ICU regexes hit MySQL's
# regexp_time_limit on some large pages (15 Dec 2026), and LIKE over the whole
# never-extracted backlog (11,600 pages) took 4 s on production.
TOP5_VENUE_PHRASES = tuple(name.lower() for name in TOP5_JOURNALS)

# url_id -> (content_hash, stored text names a top-5 journal). Like the length
# cache, each never-extracted page version is read once per process.
_venue_lock = threading.Lock()
_venue_by_url: dict[int, tuple[str | None, bool]] = {}


def mark_top5_venue_pages(rows: list[dict], chunk: int = 500) -> None:
    """Set row["top5_venue"] on queue rows (see the module docstring).

    Only never-extracted rows are checked; others stay False. A failed lookup
    leaves rows unmarked and uncached: ordering must never stop extraction.
    """
    candidates = []
    with _venue_lock:
        for r in rows:
            r["top5_venue"] = False
            if not r.get("never_extracted"):
                continue
            cached = _venue_by_url.get(r["id"])
            if cached is not None and cached[0] == r.get("content_hash"):
                r["top5_venue"] = cached[1]
            else:
                candidates.append(r)
    if not candidates:
        return
    by_id = {r["id"]: r for r in candidates}
    ids = list(by_id)
    named = " OR ".join(["content LIKE %s"] * len(TOP5_VENUE_PHRASES))
    patterns = tuple(f"%{phrase}%" for phrase in TOP5_VENUE_PHRASES)
    measured: dict[int, bool] = {}
    try:
        for start in range(0, len(ids), chunk):
            part = ids[start:start + chunk]
            hits = {f["url_id"] for f in fetch_all(
                "SELECT url_id FROM html_content WHERE url_id IN ("
                + ",".join(["%s"] * len(part)) + ") AND (" + named + ")",
                (*part, *patterns),
            ) or []}
            measured.update((url_id, url_id in hits) for url_id in part)
    except Exception as e:
        logger.warning("Extraction queue: top-5 venue check unavailable: %s: %s", type(e).__name__, e)
    with _venue_lock:
        if len(_venue_by_url) + len(measured) > _LENGTH_CACHE_MAX:
            _venue_by_url.clear()
        for url_id, named_top5 in measured.items():
            by_id[url_id]["top5_venue"] = named_top5
            _venue_by_url[url_id] = (by_id[url_id].get("content_hash"), named_top5)


def _hours_waiting(row: dict, now: datetime) -> float:
    since = row.get("pending_since")
    if since is None:
        return 0.0
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    return max((now - since).total_seconds() / 3600, 0.0)


def priority_key(row: dict, top5: frozenset[int], recent: frozenset[int],
                 now: datetime) -> tuple:
    """Sort key: ascending order is extraction order."""
    waited = _hours_waiting(row, now)
    never = bool(row.get("never_extracted"))
    if not never and waited >= CHANGED_PAGE_GRACE_HOURS:
        tier = 2
    elif never:
        tier = 1
    else:
        tier = 0
    researcher_id = row.get("researcher_id")
    bonus = 0.0
    if row.get("long_reread"):
        bonus -= LONG_REREAD_DELAY_HOURS
    else:
        if researcher_id in top5:
            bonus += TOP5_BONUS_HOURS
        if researcher_id in recent:
            bonus += RECENT_ACTIVITY_BONUS_HOURS
        if (row.get("page_type") or "").strip().upper() in _PAPER_PAGE_TYPES:
            bonus += PAPER_PAGE_BONUS_HOURS
        if never and row.get("top5_venue"):
            bonus += TOP5_VENUE_BONUS_HOURS
    return (-tier, -(bonus + waited), row.get("id") or 0)


def prioritise(rows: list[dict], limit: int | None = None,
               now: datetime | None = None,
               max_long_rereads: int | None = None) -> list[dict]:
    """Return rows in extraction order, at most `limit` of them.

    A researcher's never-extracted pages go after that researcher's pending
    changed pages: a seed extraction saves papers silently, so a new paper
    listed on both a new page and a changed page must reach the diff of the
    changed page first to get its new_paper event.

    With `max_long_rereads`, only the first that many long re-reads keep
    their place; the others, and the never-extracted pages of their
    researchers (which must still wait for them), go after every other row,
    in the same order. Nothing is dropped: they fill the batch only when
    there is too little other work.
    """
    if not rows:
        return []
    top5, recent = researcher_signals()
    now = now or datetime.now(timezone.utc)
    keys = {id(r): priority_key(r, top5, recent, now) for r in rows}
    last_change: dict = {}
    for r in rows:
        if not r.get("never_extracted") and r.get("researcher_id") is not None:
            key = keys[id(r)]
            rid = r["researcher_id"]
            if rid not in last_change or key > last_change[rid]:
                last_change[rid] = key
    for r in rows:
        after = last_change.get(r.get("researcher_id")) if r.get("never_extracted") else None
        if after is not None and keys[id(r)] < after:
            keys[id(r)] = (after[0], after[1], after[2], keys[id(r)][2])
    ordered = sorted(rows, key=lambda r: keys[id(r)])
    if max_long_rereads is not None:
        ordered = _defer_excess_long_rereads(ordered, max_long_rereads)
    return ordered[:limit] if limit is not None else ordered


def _defer_excess_long_rereads(ordered: list[dict], keep: int) -> list[dict]:
    """Move long re-reads past the first `keep`, and the never-extracted
    pages of their researchers, behind all other rows (order kept)."""
    deferred_researchers = set()
    seen = 0
    for r in ordered:
        if r.get("long_reread"):
            seen += 1
            if seen > keep and r.get("researcher_id") is not None:
                deferred_researchers.add(r["researcher_id"])
    if seen <= keep:
        return ordered
    front, back = [], []
    seen = 0
    for r in ordered:
        if r.get("long_reread"):
            seen += 1
            (front if seen <= keep else back).append(r)
        elif r.get("never_extracted") and r.get("researcher_id") in deferred_researchers:
            back.append(r)
        else:
            front.append(r)
    return front + back
