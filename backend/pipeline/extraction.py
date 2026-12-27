"""Per-URL publication extraction, shared by the background worker and CLI.

Decoupled from fetching: reads stored HTML, runs LLM extraction, persists
papers/links/snapshots, and marks the URL extracted with the content hash
read *before* the LLM call — so a fetch that updates the page mid-extraction
leaves the URL in the needs-extraction queue.

Two extraction paths:
  - **Diff path** (non-seed, previous snapshot available): compares old and new
    page text side-by-side, extracting only new/changed publications.
  - **Full path** (seed or no previous snapshot): extracts all publications from
    the full page text (original behaviour).

Pages longer than CONTENT_MAX_CHARS are never truncated: the full path splits
them into chunks (backend.pipeline.chunking) and merges the results, and the
diff path sends only the changed sections. Before chunking, text past that
length was cut off, so long pages carry papers that were never extracted;
see _backfill_long_page.
"""
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from backend.database import (
    fetch_one, fetch_all, compute_title_hash, append_paper_snapshot,
)
from backend.pipeline.change_filter import is_insignificant_change
from backend.pipeline.feed_events import FeedEventEmitter
from backend.database.identity import OWNER_NOT_NAMED, SHARED_PAGE, page_ownership_problem
from backend.pipeline.bio_quote import quotes_enabled
from backend.pipeline.description import request_description
from backend.pipeline.page_affiliation import save_page_profile
from backend.database.researchers import deactivate_unowned_url, flag_url_ownership, page_owners
from backend.database.papers import find_papers_by_titles
from backend.pipeline.chunking import chunk_page
from backend.pipeline.html_fetcher import CONTENT_MAX_CHARS, HTMLFetcher, page_cut_before_chunking
from backend.enrichment.link_extractor import match_and_save_paper_links
from backend.pipeline.page_history import (PageHistory, first_extraction_history, history_since_extraction,
                                           prune_page_history)
from backend.pipeline.paper_saver import PaperSaver, plausible_year, validate_title_change
from backend.pipeline.section_filter import demote_hal_talks, drop_media_items, drop_neighbour_decisions
from backend.pipeline.split_words import rejoin_publications
from backend.pipeline.publication import (Publication, extraction_chunk_size, note_earlier_failure,
                                          page_deadline, page_timed_out)
from backend.publication_rules import (
    BACKFILL_STATUS_CHANGE_MAX_AGE_YEARS, INTERESTING_STATUS_TRANSITIONS, status_change_suppression_reason,
)

logger = logging.getLogger(__name__)


@dataclass
class ExtractionOutcome:
    """Result of extracting one URL.

    status values:
      'extracted'  — publications found and saved; URL marked extracted
      'empty'      — no publications, or a decoded JPEG was skipped; URL marked extracted
      'failed'     — LLM call failed; URL NOT marked, will be retried
      'no_content' — no stored HTML/text; URL NOT marked
    """
    status: str
    pubs_count: int = 0
    retry_after: float | None = None
    # Failed on the provider's side (5xx/connection), not because of the page.
    provider_error: bool = False
    # Failed because a call timed out or the page budget ran out: the worker
    # puts the page into its cooldown at once.
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.status in ("extracted", "empty")


# researcher_urls.page_type has mixed case in production: older imports wrote
# 'home', the site miner writes 'HOME'. MySQL compares them equal, Python does not.
_HOME_PAGE_TYPES = frozenset({"HOME", "HOMEPAGE"})


def is_home_page(page_type: str | None) -> bool:
    """True for a researcher's home page, whatever the stored case."""
    return (page_type or "").strip().upper() in _HOME_PAGE_TYPES


def extract_one_url(url_row: dict, scrape_log_id: int | None = None) -> ExtractionOutcome:
    """Extract publications for one researcher URL from stored HTML.

    Uses diff-based extraction when a previous snapshot exists (non-seed),
    falling back to full extraction for seed URLs or when no snapshot is
    available. All LLM calls for the page share one wall-clock budget
    (EXTRACTION_PAGE_BUDGET_SECONDS); a page that fails after a timeout is
    marked timed_out.
    """
    with page_deadline():
        outcome = _extract_one_url(url_row, scrape_log_id)
        if outcome.status == "failed" and outcome.retry_after is None and page_timed_out():
            outcome.timed_out = True
    if outcome.ok:
        try:
            prune_page_history(url_row['id'])
        except Exception:
            logger.warning("Could not prune page history of URL ID %s", url_row['id'], exc_info=True)
    return outcome


def _extract_one_url(url_row: dict, scrape_log_id: int | None = None) -> ExtractionOutcome:
    url_id = url_row['id']
    url = url_row['url']
    researcher_id = url_row['researcher_id']
    page_type = url_row['page_type']

    payload = HTMLFetcher.get_extraction_payload(url_id)
    if not payload:
        return ExtractionOutcome("no_content")

    text = payload['content']
    raw_html = payload.get('raw_html')
    if not raw_html and not text:
        raw_html = HTMLFetcher.get_raw_html(url_id)
    raw_text = None
    if raw_html:
        # Re-clean caches written before boilerplate filtering was introduced.
        raw_text = HTMLFetcher.extract_text_content(raw_html)
        text = HTMLFetcher.normalize_text(raw_text)
    # Earlier extractions only saw raw_text[:CONTENT_MAX_CHARS]; the queue
    # applies the same test to rank long-page re-reads.
    was_truncated = page_cut_before_chunking(raw_html, text, raw_text=raw_text)
    content_hash = payload['content_hash']
    note_earlier_failure(bool(payload.get('extraction_failures'))
                         and payload.get('extraction_failed_hash') == content_hash)
    if not text:
        if raw_html:
            HTMLFetcher.mark_extracted(url_id, content_hash)
            return ExtractionOutcome("empty")
        return ExtractionOutcome("no_content")
    # Some researcher URLs serve a JPEG that was decoded and stored as text.
    # Recognize its explicit header, without treating non-ASCII prose as binary.
    header = text[:64]
    if 'JFIF\x00' in header or 'Exif\x00\x00' in header:
        logger.info("Skipping decoded JPEG for URL ID %s", url_id)
        HTMLFetcher.mark_extracted(url_id, content_hash)
        return ExtractionOutcome("empty")
    # Department, institute and news pages are not personal pages: their
    # items must not be credited to whoever tracks them (issue #262).
    # Shared pages stop being crawled. A page that never names its owner may
    # still be theirs (Google Sites, Cyrillic profiles): it is extracted, the
    # owner is not attached at position 0, and it is flagged for review.
    owners = page_owners(url)
    problem = page_ownership_problem(owners, text, raw_html, url, page_type) if owners else None
    if problem == SHARED_PAGE:
        deactivate_unowned_url(url, problem)
        HTMLFetcher.mark_extracted(url_id, content_hash)
        return ExtractionOutcome("empty")
    try:
        if owners:
            flag_url_ownership(url, problem)
    except Exception:
        logger.warning("Could not record ownership flag for %s", url, exc_info=True)
    is_seed = payload['extracted_at'] is None

    ts = payload.get('timestamp')
    if ts and ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    fetch_date = ts

    # The version the last extraction read: a page that changed twice while
    # queued is compared with it, not with the version fetched in between.
    previous_text = None if is_seed else HTMLFetcher.get_previous_text(
        url_id, payload.get('extracted_hash'))
    # The last extraction ran before chunking and saw only the first
    # CONTENT_MAX_CHARS characters: the rest of the page was never extracted.
    tail_never_extracted = (was_truncated and not is_seed
                            and not payload.get('extracted_untruncated'))

    if previous_text is not None and is_insignificant_change(
            HTMLFetcher.normalize_text(previous_text), HTMLFetcher.normalize_text(text)):
        # Checked before the skip below: an unchanged long page whose tail was
        # never extracted still needs its backfill.
        if tail_never_extracted:
            return _backfill_long_page(url_id, url, text, raw_html, content_hash,
                                       scrape_log_id, fetch_date)
        # Cleaning/hash changes, spacing and counters alone must not cost a
        # call or create fresh publication events.
        HTMLFetcher.mark_extracted(url_id, content_hash)
        return ExtractionOutcome("empty")

    # Versions since the last extraction: what this one finds is dated when
    # it first appeared (backend.pipeline.page_history).
    since = (history_since_extraction(url_id, payload.get('extracted_hash'), text,
                                      payload.get('content_changed_at'), fetch_date)
             if previous_text is not None else None)
    if previous_text is not None and tail_never_extracted:
        # A diff would send only the changed hunks and the old tail would
        # stay unextracted for good. Extract the whole page in chunks once,
        # as a non-seed extraction: new_paper events for tail papers are
        # suppressed because their titles are in the previous snapshot
        # (_title_in_previous_snapshot), and baseline-less URLs get none.
        logger.info("Long page %s changed before its tail was extracted; extracting in full", url)
        outcome = _extract_full(url_id, url, text, False, content_hash,
                                scrape_log_id, fetch_date, raw_html=raw_html,
                                first_full_read=True, previous_text=previous_text, history=since)
    elif previous_text is not None:
        outcome = _extract_via_diff(url_id, url, text, previous_text, content_hash,
                                    scrape_log_id, fetch_date, raw_html=raw_html, history=since)
    else:
        # A first extraction compares with the version first fetched, if the
        # page changed while it waited (backend.pipeline.page_history).
        history = (first_extraction_history(url_id, text, payload.get('content_changed_at'), fetch_date)
                   if is_seed else None)
        outcome = _extract_full(url_id, url, text, is_seed, content_hash,
                                scrape_log_id, fetch_date, raw_html=raw_html,
                                history=history)

    if outcome.ok and is_home_page(page_type):
        _update_home_description(researcher_id, text, url, scrape_log_id, url_id=url_id,
                                 content_hash=content_hash, owner_named=problem != OWNER_NOT_NAMED)

    return outcome


def persist_extraction(url: str, url_id: int, pubs: list[dict],
                       is_seed: bool = False, event_date=None,
                       reconcile_titles: bool = True,
                       existing_status_events: bool = False,
                       require_observed_old_status: bool | Callable[[str], bool] = False,
                       history: PageHistory | None = None) -> None:
    """Persist extraction results in one call.

    Absorbs the full post-extraction sequence: save papers, match/save links,
    emit feed events, reconcile title renames, append snapshots.  Both
    extract_one_url() delegates here.

    existing_status_events: on a seed extraction, still emit status_change
    events for papers that were in the database before this extraction
    (the long-page backfill, see _backfill_long_page). Papers it creates stay
    silent, and new_paper / title_change events are never emitted for a seed.

    require_observed_old_status: set by the first full read of a page earlier
    extractions saw cut at CONTENT_MAX_CHARS (see _append_snapshots).

    history: the page's earlier versions (backend.pipeline.page_history). On
    a seed extraction, titles the version first fetched did not list are
    saved as non-seed papers and announced as new_paper, dated when they
    appeared; the rest stay baseline. Otherwise it only dates new_paper
    events (the versions since the last extraction).
    """
    try:
        raw_html = HTMLFetcher.get_raw_html(url_id)
    except Exception as e:  # the media filter is optional; saving is not
        logging.warning("Could not read stored HTML of %s for the media filter: %s", url, e)
        raw_html = None
    pubs = drop_neighbour_decisions(drop_media_items(pubs, raw_html, url), raw_html, url)
    pubs = demote_hal_talks(pubs, raw_html, url)
    pubs = rejoin_publications(pubs, raw_html)
    for pub in pubs:
        pub['year'] = plausible_year(pub.get('year'))
    late = history.late_titles([p.get('title') for p in pubs], url=url) if (is_seed and history) else None
    if late:
        seed_pubs = [p for p in pubs if p.get('title') not in late]
        late_pubs = [p for p in pubs if p.get('title') in late]
        results = PaperSaver.save_publications(url, seed_pubs, is_seed=True) if seed_pubs else []
        late_results = PaperSaver.save_publications(url, late_pubs, is_seed=False)
        results += late_results
        logger.info("%d of %d titles on %s appeared after the page was first fetched",
                    len(late_pubs), len(pubs), url)
    else:
        results = PaperSaver.save_publications(url, pubs, is_seed=is_seed)
    # Links first: an SSRN/arXiv/NBER link dates a paper the page gives no
    # year for, and the new_paper check reads it.
    match_and_save_paper_links(url_id, pubs)
    if late:
        FeedEventEmitter.emit_new_paper_events(late_results, url, is_seed=False,
                                               event_date=event_date, first_seen=late)
    elif history is not None and not is_seed:
        FeedEventEmitter.emit_new_paper_events(results, url, is_seed=False, event_date=event_date,
                                               history=history)
    else:
        FeedEventEmitter.emit_new_paper_events(results, url, is_seed=is_seed, event_date=event_date)

    if reconcile_titles:
        renames = PaperSaver.reconcile_title_renames(url, pubs)
        for r in renames:
            if not is_seed:
                FeedEventEmitter.emit_title_change(r.paper_id, r.old_title, r.new_title,
                                                  event_date=event_date, source_url=url)

    if not is_seed:
        _append_snapshots(pubs, url, event_date, require_observed_old_status=require_observed_old_status)
    elif existing_status_events:
        _append_snapshots(pubs, url, event_date, event_paper_ids=_preexisting_paper_ids(results),
                          require_observed_old_status=require_observed_old_status)
    else:
        _append_snapshots(pubs, url, event_date, emit_events=False)


def _preexisting_paper_ids(results) -> set[int]:
    """Ids of saved papers that existed before this extraction created any.

    A title listed twice is saved twice: the first save creates the paper
    (is_new) and the second finds it. It is still new, so ids created by any
    save are excluded.
    """
    created = {r.paper_id for r in results if r.is_new}
    return {r.paper_id for r in results if r.paper_id not in created}


def _append_snapshots(pubs: list[dict], source_url: str, event_date=None, *, emit_events=True,
                      event_paper_ids: set[int] | None = None,
                      require_observed_old_status: bool | Callable[[str], bool] = False) -> None:
    """Append paper snapshots and emit status_change events when detected.

    event_paper_ids, when given, limits events to those papers (the
    long-page backfill); every paper still gets its snapshot. Those events
    also need a recent year for every status
    (BACKFILL_STATUS_CHANGE_MAX_AGE_YEARS), not only for "published".

    require_observed_old_status: the first full read of a page that earlier
    extractions saw cut off (the backfill and the changed-long-page read).
    It reads entries no snapshot recorded, so a paper whose stored status no
    snapshot ever recorded gets no event: its status was never seen on a page
    (prod, Dec 2026: a March seed stored as a working paper whose MIT page
    said "forthcoming, JPE" all along, announced as newly accepted). Other
    paths keep the stored status as the baseline: diffs snapshot only the
    changed entries, and many seeds have no snapshot at all. A callable
    decides per title (the changed-long-page read, see _unchanged_entry_check).
    """
    max_age_years = BACKFILL_STATUS_CHANGE_MAX_AGE_YEARS if event_paper_ids is not None else None
    title_to_pub = {}
    for pub in pubs:
        title = pub.get('title')
        if title:
            title_to_pub[title] = pub
    if not title_to_pub:
        return

    reference_year = (event_date or datetime.now(timezone.utc)).year

    for title, row in find_papers_by_titles(list(title_to_pub)).items():
        pub = title_to_pub[title]
        result = append_paper_snapshot(
            paper_id=row['id'],
            status=pub.get('status'),
            venue=pub.get('venue'),
            abstract=pub.get('abstract'),
            draft_url=pub.get('draft_url'),
            year=pub.get('year'),
            source_url=source_url,
            title=pub.get('title'),
        )
        if (result.status_changed and emit_events
                and (event_paper_ids is None or row['id'] in event_paper_ids)):
            if (result.old_status, result.new_status) not in INTERESTING_STATUS_TRANSITIONS:
                logger.debug(
                    "Suppressed uninteresting transition %s→%s: %s",
                    result.old_status, result.new_status, pub.get('title', '')[:60],
                )
                continue
            # Blog posts, policy briefs and long-published items are not news (#264).
            reason = status_change_suppression_reason(
                result.new_status, result.venue,
                pub.get('year') or getattr(result, 'year', None), reference_year,
                max_age_years=max_age_years,
                old_status_observed=(not _requires_observed(require_observed_old_status, title)
                                     or getattr(result, 'old_status_observed', True)),
            )
            if reason:
                logger.info(
                    "Suppressed status_change %s→%s (%s): %s",
                    result.old_status, result.new_status, reason, pub.get('title', '')[:60],
                )
                continue
            FeedEventEmitter.emit_status_change(
                row['id'], result.old_status, result.new_status, event_date=event_date,
                venue=result.venue, source_url=source_url,
            )


def _failed(retry_after: float | None, provider_error: bool = False) -> ExtractionOutcome:
    """Failed outcome; a provider refusal is recorded so JEL classification yields."""
    if retry_after is not None:
        from backend.database.llm import record_llm_quota_limit
        record_llm_quota_limit("extraction", retry_after)
    return ExtractionOutcome("failed", retry_after=retry_after, provider_error=provider_error)


def _backfill_long_page(url_id: int, url: str, text: str, raw_html: str | None,
                        content_hash: str, scrape_log_id: int | None,
                        fetch_date=None) -> ExtractionOutcome:
    """Extract a long page whose text has not changed, as a seed extraction.

    The fetcher used to store and hash only the first CONTENT_MAX_CHARS
    characters of extracted text, and extraction saw no more than that.
    Hashing the full text re-queues every longer page once, with
    text identical to its last snapshot, and papers past that point have
    never been extracted. They have been on the page all along, so papers
    this extraction creates are saved as seed papers with no events, and no
    new_paper event is emitted. A paper the database already had whose
    status advanced (a working paper now accepted at a journal) still gets its
    status_change event under the usual rules (_append_snapshots), except
    that every status, not only "published", must be at most
    BACKFILL_STATUS_CHANGE_MAX_AGE_YEARS old: the backfill is the first
    extraction to see the page's current entry for it, which may be old.
    It runs once per page: mark_extracted sets
    html_content.extracted_untruncated.
    """
    logger.info("Backfilling long unchanged page %s (%d chars) as seed", url, len(text))
    return _extract_full(url_id, url, text, True, content_hash, scrape_log_id,
                         fetch_date, raw_html=raw_html, existing_status_events=True,
                         first_full_read=True)


def _requires_observed(rule: bool | Callable[[str], bool], title: str) -> bool:
    return rule(title) if callable(rule) else bool(rule)


# An entry runs from its title to the next extracted title, at most this many
# words (byline, abstract, status; the last entry on a page has no next title).
_ENTRY_MAX_TOKENS = 160
# Words before a title that can carry its status ("Forthcoming, JPE: Title").
_ENTRY_PREFIX_TOKENS = 12
# Most edits are local: the diff runs on what lies between the pages' common
# start and end. Above this many words there it is not run (about 0.4 s for
# real text at this size, more for repetitive text): each entry is then
# compared with the same number of words at its old position instead, which
# keeps neighbours out but cannot see a moved entry.
_DIFF_MAX_TOKENS = 20000
# A page counts as putting statuses before titles only with this many gap
# votes for it, and twice as many as against it (_status_prefix_layout).
_PREFIX_LAYOUT_MIN_VOTES = 3

# Words that state a publication status or outlet. They end an entry's own
# text (_entry_end) and make a change just before a title count.
_STATUS_WORDS = frozenset({
    "forthcoming", "accepted", "acceptance", "published", "publication", "conditionally",
    "conditional", "revise", "revised", "resubmit", "resubmission", "rr", "rnr", "working",
    "wp", "submitted", "journal", "review", "press", "econometrica", "quarterly", "letters",
    "proceedings", "annals", "economica", "aer", "qje", "jpe", "restud", "aej",
})


def _entry_tokens(text: str) -> list[str]:
    """Words for comparing entries: punctuation of any kind (hyphens, dashes,
    slashes, apostrophes) separates words, so "Digital-Ads" reads like
    "Digital Ads". Not normalize_title, which drops punctuation and keeps the
    historical title hashes."""
    import unicodedata
    text = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", text or "").casefold())
    text = "".join(" " if not (c.isalnum() or unicodedata.category(c).startswith("M")) else c
                   for c in text)
    text = "".join(c for c in text if not unicodedata.category(c).startswith("M"))
    return text.split()


# Words that state each status (matched against the extracted status when
# deciding which entry a status word belongs to, _status_prefix_layout).
_STATUS_CUES = {
    "working_paper": frozenset({"working", "wp", "mimeo", "draft"}),
    "work_in_progress": frozenset({"progress", "working"}),
    "revise_and_resubmit": frozenset({"revise", "resubmit", "resubmission", "rr", "rnr", "revision"}),
    "reject_and_resubmit": frozenset({"reject", "resubmit"}),
    "accepted": frozenset({"forthcoming", "accepted", "acceptance", "conditionally", "press"}),
    "published": frozenset({"published", "journal", "review", "econometrica", "quarterly"}),
}
_VENUE_STOP = frozenset({"of", "the", "and", "in", "on", "for", "a", "an", "at"})


def _is_status_text(tokens: list[str]) -> bool:
    if any(t in _STATUS_WORDS for t in tokens):
        return True
    return any(a == "r" and b == "r" for a, b in zip(tokens, tokens[1:]))  # "R&R"


class _TokenIndex:
    """Positions of every word of a page, to find whole-word runs (titles)
    without scanning the page for each one."""

    def __init__(self, tokens: list[str]):
        self.tokens = tokens
        self.positions: dict[str, list[int]] = {}
        for i, tok in enumerate(tokens):
            self.positions.setdefault(tok, []).append(i)
        self._cache: dict[tuple[str, ...], list[int]] = {}

    def find(self, needle: list[str] | tuple[str, ...]) -> list[int]:
        """Start indices of needle as a whole-word run, from its rarest word."""
        key = tuple(needle)
        if key in self._cache:
            return self._cache[key]
        found: list[int] = []
        if key and all(tok in self.positions for tok in key):
            offset = min(range(len(key)), key=lambda k: len(self.positions[key[k]]))
            n, tokens = len(key), self.tokens
            found = [p - offset for p in self.positions[key[offset]]
                     if p >= offset and tuple(tokens[p - offset:p - offset + n]) == key]
        self._cache[key] = found
        return found


def _changed_ranges(old: list[str], new: list[str]) -> list[tuple[int, int, int, int]] | None:
    """Non-equal diff opcodes (i1, i2, j1, j2) between two word lists, or None
    when what differs between their common start and end is over
    _DIFF_MAX_TOKENS words."""
    from difflib import SequenceMatcher
    head = 0
    limit = min(len(old), len(new))
    while head < limit and old[head] == new[head]:
        head += 1
    tail = 0
    while tail < limit - head and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    old_mid, new_mid = old[head:len(old) - tail], new[head:len(new) - tail]
    if max(len(old_mid), len(new_mid)) > _DIFF_MAX_TOKENS:
        return None
    matcher = SequenceMatcher(None, old_mid, new_mid, autojunk=False)
    return [(i1 + head, i2 + head, j1 + head, j2 + head)
            for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != "equal"]


def _pub_anchors(pub: dict | None) -> frozenset[str]:
    """Words of a paper's own entry text: author surnames and its year."""
    if not pub:
        return frozenset()
    words = set()
    for author in pub.get("authors") or []:
        parts = _entry_tokens(author if isinstance(author, str) else "")
        if parts and len(parts[-1]) > 1:
            words.add(parts[-1])
    year = pub.get("year")
    if year:
        words.update(t for t in _entry_tokens(str(year)) if t.isdigit())
    return frozenset(words)


def _entry_end(tokens: list[str], begin: int, limit: int, anchors: frozenset[str],
               *, status_words: bool = True) -> int | None:
    """End of the entry text that starts at begin: just past its last author
    surname or year (or, with status_words, status word) before limit (the
    next title). Words after that belong to the next entry (on the MIT page
    its field tags precede its title). None when there is no such word."""
    for i in range(limit - 1, begin - 1, -1):
        tok = tokens[i]
        if tok in anchors or (status_words and (tok in _STATUS_WORDS or (
                tok == "r" and i > begin and tokens[i - 1] == "r"))):
            return i + 1
    return None


def _status_match(words: list[str], pub: dict | None) -> int:
    """How well status words fit a paper: its extracted status and venue."""
    if not pub:
        return 0
    found = set(words)
    score = 1 if found & _STATUS_CUES.get(pub.get("status") or "", frozenset()) else 0
    venue = {t for t in _entry_tokens(pub.get("venue") or "") if t not in _VENUE_STOP and len(t) > 1}
    return score + len(found & venue)


def _status_prefix_layout(tokens: list[str], placed: list[tuple[int, int, dict]]) -> bool:
    """Whether this page puts an entry's status before its title ("Forthcoming,
    JPE: Title. Authors (2025)."). Status words between one entry's last
    author/year and the next title belong to one of the two: each such gap
    votes for the entry whose extracted status and venue the words fit. A gap
    that fits both alike ("Working paper:" on every entry) does not vote, so
    the list's ends do: status words just before the first title vote
    "before", status words just after the last entry's last author or year
    vote "after". Without at least _PREFIX_LAYOUT_MIN_VOTES votes for "before" and twice as
    many as for "after", status follows the title (the MIT layout): a stray
    entry the extraction missed must not flip a page."""
    before = after = 0
    if placed:
        first_start = placed[0][0]
        if _is_status_text(tokens[max(0, first_start - _ENTRY_PREFIX_TOKENS):first_start]):
            before += 1
        _s, last_end, last = placed[-1]
        limit = min(last_end + _ENTRY_MAX_TOKENS, len(tokens))
        cut = _entry_end(tokens, last_end, limit, _pub_anchors(last), status_words=False)
        if cut is not None and _is_status_text(tokens[cut:min(cut + _ENTRY_PREFIX_TOKENS, limit)]):
            after += 1
    for (_s0, e0, prev), (s1, _e1, nxt) in zip(placed, placed[1:]):
        if s1 <= e0:
            continue
        cut = _entry_end(tokens, e0, s1, _pub_anchors(prev), status_words=False)
        gap = tokens[cut if cut is not None else e0:s1]
        if not _is_status_text(gap):
            continue
        fits_prev, fits_next = _status_match(gap, prev), _status_match(gap, nxt)
        if fits_next > fits_prev:
            before += 1
        elif fits_prev > fits_next:
            after += 1
    return before >= _PREFIX_LAYOUT_MIN_VOTES and before >= 2 * after


def _unchanged_entry_check(previous_text: str, text: str,
                           pubs: list[dict] | list[str] | None = None) -> Callable[[str], bool]:
    """Per-title rule for a changed long page read in full for the first time.

    pubs are this extraction's publications (or bare titles). Returns
    title -> True when a status change for that paper needs an earlier
    snapshot that recorded its old status:
    - the title was not in the text earlier extractions saw (the cut-off
      tail): nothing ever read its entry;
    - the title is not exactly once on the old and the new page (a "selected
      publications" list, a short title inside another entry): its entry
      cannot be told apart;
    - the edit changed nothing in its entry. A different status is then a
      re-read, not news (prod, Dec 2026: a JPE "forthcoming" entry near the
      top of a 48k-character page, stored as a working paper in March,
      announced as newly accepted).
    The entry is the title and the words after it up to its last author
    surname, year or status word before the next title (_entry_end; at most
    _ENTRY_MAX_TOKENS words): on the MIT page the next entry's field tags,
    which precede its title, are not part of it. On a page that puts each
    status before its title ("Forthcoming, JPE: Title. Authors (2025).",
    learned from the extraction by _status_prefix_layout) the entry ends at
    its last author or year, and also takes the words just before its title
    back to the previous entry's last author or year (at most
    _ENTRY_PREFIX_TOKENS); a change there counts only when the changed words
    state a status, so a paper added on top or the previous entry's year do
    not. Words compare with punctuation as spaces (_entry_tokens). An entry
    the edit changed, or one no longer on the page, keeps the stored status as
    its baseline.
    """
    import bisect

    pubs = [p if isinstance(p, dict) else {"title": p} for p in pubs or []]
    # Words of the previous page that earlier extractions read (the last one
    # may be cut in half, so it does not count).
    seen_count = max(0, len(_entry_tokens(previous_text[:CONTENT_MAX_CHARS])) - 1)
    old_index = _TokenIndex(_entry_tokens(previous_text))
    new_index = _TokenIndex(_entry_tokens(text))
    old_tokens, new_tokens = old_index.tokens, new_index.tokens
    by_title: dict[tuple[str, ...], dict] = {}
    for pub in pubs:
        key = tuple(_entry_tokens(pub.get("title") or ""))
        if key:
            by_title.setdefault(key, pub)
    changes: list[tuple[int, int, int, int]] | None = None
    diffed = False
    spans: list[tuple[int, int, tuple[str, ...]]] | None = None
    span_starts: list[int] = []
    prefix_layout: bool | None = None

    def changed_ranges() -> list[tuple[int, int, int, int]] | None:
        # Computed once, on the first paper whose status advanced.
        nonlocal changes, diffed
        if not diffed:
            diffed = True
            changes = _changed_ranges(old_tokens, new_tokens)
            if changes is None:
                logger.info("Page diff over %d words; comparing entries in place", _DIFF_MAX_TOKENS)
        return changes

    def title_spans(lo: int, hi: int, skip: tuple[str, ...]) -> list[tuple[int, int, tuple[str, ...]]]:
        """(start, end, key) of other titles of this extraction between lo and hi."""
        nonlocal spans, span_starts
        if spans is None:
            spans = sorted((i, i + len(key), key) for key in by_title for i in new_index.find(key))
            span_starts = [sp[0] for sp in spans]
        found = []
        for k in range(bisect.bisect_left(span_starts, max(lo, 0)), len(spans)):
            i, e, key = spans[k]
            if i >= hi:
                break
            if key != skip and e <= hi:
                found.append((i, e, key))
        return found

    def is_prefix_layout() -> bool:
        nonlocal prefix_layout
        if prefix_layout is None:
            placed = []
            for key, pub in by_title.items():
                at = new_index.find(key)
                if len(at) == 1:
                    placed.append((at[0], at[0] + len(key), pub))
            prefix_layout = _status_prefix_layout(new_tokens, sorted(placed, key=lambda x: x[0]))
        return prefix_layout

    def requires(title: str) -> bool:
        needle = _entry_tokens(title)
        key = tuple(needle)
        if not needle:
            return True
        old_at = old_index.find(key)
        if len(old_at) != 1 or old_at[0] + len(needle) > seen_count:
            return True  # in the never-extracted tail, or not exactly once
        at = new_index.find(key)
        if not at:
            return False  # the entry is gone or rewritten: a change
        if len(at) > 1:
            return True
        start, title_end = at[0], at[0] + len(needle)

        # After the title: up to the next title, then back to its own last
        # words. On a page with statuses before titles, status words there
        # belong to the next entry.
        prefix = is_prefix_layout()
        limit = min(title_end + _ENTRY_MAX_TOKENS, len(new_tokens))
        after = title_spans(title_end, limit, key)
        if after:
            limit = min(s for s, _e, _k in after)
        end = _entry_end(new_tokens, title_end, limit, _pub_anchors(by_title.get(key)),
                         status_words=not prefix)
        end = limit if end is None else end

        # Before the title, on such a page: back to the previous entry's last
        # author or year (at most _ENTRY_PREFIX_TOKENS words).
        prefix_start = start
        if prefix:
            prefix_start = max(0, start - _ENTRY_PREFIX_TOKENS)
            before = title_spans(prefix_start - _ENTRY_MAX_TOKENS, start, key)
            if before:
                _p_start, p_end, p_key = max(before)
                cut = _entry_end(new_tokens, p_end, start, _pub_anchors(by_title.get(p_key)),
                                 status_words=False)
                prefix_start = max(prefix_start, p_end if cut is None else cut)

        ranges = changed_ranges()
        if ranges is None:
            # No page diff: compare this entry's own words (and its status
            # prefix) with the same number of words at its old position.
            o = old_at[0]
            if new_tokens[start:end] != old_tokens[o:o + (end - start)]:
                return False
            width = start - prefix_start
            old_prefix = old_tokens[max(0, o - width):o]
            new_prefix = new_tokens[prefix_start:start]
            if old_prefix != new_prefix:
                from difflib import SequenceMatcher
                for _tag, i1, i2, j1, j2 in SequenceMatcher(
                        None, old_prefix, new_prefix, autojunk=False).get_opcodes():
                    if _tag != "equal" and _is_status_text(old_prefix[i1:i2] + new_prefix[j1:j2]):
                        return False
            return True
        for i1, i2, j1, j2 in ranges:
            if j1 == j2:  # words deleted at j1
                if start < j1 < end:
                    return False
                if prefix_start < j1 <= start and _is_status_text(old_tokens[i1:i2]):
                    return False
                continue
            if j1 < end and j2 > start:
                return False
            if j1 < start and j2 > prefix_start:
                words = new_tokens[max(j1, prefix_start):min(j2, start)]
                if j1 >= prefix_start:
                    words = words + old_tokens[i1:i2]
                if _is_status_text(words):
                    return False
        return True

    return requires


def _extract_full(url_id: int, url: str, text: str, is_seed: bool,
                  content_hash: str, scrape_log_id: int | None,
                  fetch_date=None, raw_html: str | None = None,
                  existing_status_events: bool = False,
                  first_full_read: bool = False,
                  previous_text: str | None = None,
                  history: PageHistory | None = None) -> ExtractionOutcome:
    """Full-page extraction path, in chunks for pages over CONTENT_MAX_CHARS.

    first_full_read: the first read of the whole of a page earlier
    extractions saw cut at CONTENT_MAX_CHARS. Unchanged (backfill): every
    status change needs an observed old status. Changed (previous_text
    given): only for entries the edit did not touch (_unchanged_entry_check).
    """
    budget, max_chunks = extraction_chunk_size()
    chunks = chunk_page(text, raw_html, budget, max_chunks=max_chunks)
    if len(chunks) > 1:
        result = Publication.try_extract_publications(text, url, scrape_log_id=scrape_log_id,
                                                      chunks=chunks)
    else:
        result = Publication.try_extract_publications(text, url, scrape_log_id=scrape_log_id)
    if result.pubs is None:
        return _failed(result.retry_after, result.provider_error)

    if result.pubs:
        require_observed: bool | Callable[[str], bool] = first_full_read
        if first_full_read and previous_text is not None:
            require_observed = _unchanged_entry_check(previous_text, text, result.pubs)
        persist_extraction(url, url_id, result.pubs, is_seed=is_seed, event_date=fetch_date,
                           existing_status_events=existing_status_events,
                           require_observed_old_status=require_observed,
                           **({'history': history} if history is not None else {}))

    HTMLFetcher.mark_extracted(url_id, content_hash)
    return ExtractionOutcome("extracted" if result.pubs else "empty", pubs_count=len(result.pubs))


def _extract_via_diff(url_id: int, url: str, new_text: str, old_text: str,
                      content_hash: str, scrape_log_id: int | None,
                      fetch_date=None, raw_html: str | None = None,
                      history: PageHistory | None = None) -> ExtractionOutcome:
    """Diff-based extraction: compare old and new page, extract only changes.

    A rewritten page too long to send as old + new text is extracted in full,
    in chunks, as a non-seed extraction. Feed events stay guarded there:
    new_paper needs baseline snapshots and is suppressed for titles found in
    the previous snapshot (FeedEventEmitter.emit_new_paper_events), and
    status changes go through the same snapshot comparison as the diff path.
    """
    result = Publication.try_extract_changes(old_text, new_text, url, scrape_log_id=scrape_log_id)
    if result.needs_full_extraction:
        return _extract_full(url_id, url, new_text, False, content_hash, scrape_log_id,
                             fetch_date, raw_html=raw_html, history=history)
    if result.pubs is None:
        return _failed(result.retry_after, result.provider_error)

    try:
        count = _process_diff_changes(result.pubs, url, url_id, fetch_date,
                                      old_text=old_text, new_text=new_text, history=history)
    except Exception as e:
        # A failed outcome (not an exception) lets the worker persist the
        # failure (html_content.extraction_*), so the page backs off across
        # restarts instead of paying for the same LLM answer after each one.
        logger.exception("Saving diff changes for %s failed: %s: %s", url, type(e).__name__, e)
        return _failed(None)

    HTMLFetcher.mark_extracted(url_id, content_hash)
    return ExtractionOutcome("extracted" if count > 0 else "empty", pubs_count=count)


def _process_diff_changes(changes: list[dict], url: str, url_id: int,
                          fetch_date=None, *, old_text: str | None = None,
                          new_text: str | None = None,
                          history: PageHistory | None = None) -> int:
    """Process structured change events from diff extraction.

    Handles new_paper, status_change, and title_change events. Returns
    the number of actionable changes processed.
    """
    new_pubs = [c for c in changes if c['change_type'] == 'new_paper']
    status_changes = [c for c in changes if c['change_type'] == 'status_change']
    title_changes = [c for c in changes if c['change_type'] == 'title_change']

    if new_pubs:
        persist_extraction(
            url, url_id, new_pubs, is_seed=False, event_date=fetch_date,
            reconcile_titles=False,
            **({'history': history} if history is not None else {}),
        )

    if status_changes:
        _append_snapshots(status_changes, url, event_date=fetch_date)

    for tc in title_changes:
        _apply_title_change(tc, url, fetch_date, old_text=old_text, new_text=new_text)

    return len(new_pubs) + len(status_changes) + len(title_changes)


def _rename_has_page_evidence(old_title: str, new_title: str,
                              old_text: str | None, new_text: str | None) -> bool:
    """Whether the page itself shows old_title replaced by new_title.

    The LLM sometimes reports a "rename" between two papers the page lists
    side by side. Only a page where the new title was absent before and the
    old title is gone now may merge two existing papers under the new title.
    """
    from backend.database.papers import normalize_title
    if not old_text or not new_text:
        return False
    old_page = f" {normalize_title(old_text)} "
    new_page = f" {normalize_title(new_text)} "
    return (f" {normalize_title(new_title)} " not in old_page
            and f" {normalize_title(old_title)} " not in new_page)


def _apply_title_change(change: dict, source_url: str, event_date, *,
                        old_text: str | None = None, new_text: str | None = None) -> None:
    """Apply a title change detected by diff extraction."""
    old_title = change.get('old_title')
    new_title = change.get('title')
    if not old_title or not new_title:
        return

    if not validate_title_change(old_title, new_title):
        logger.info("Suppressed spurious diff title change: '%s' → '%s'",
                     old_title[:50], new_title[:50])
        return

    row = find_papers_by_titles([old_title]).get(old_title)
    if not row:
        logger.warning("Title change for unknown paper: %s -> %s", old_title, new_title)
        return

    paper_id = row['id']
    # A collision with another paper's title is resolved inside (merge or
    # skip) and never raises; other errors fail the page with backoff.
    outcome = PaperSaver.apply_title_rename(
        paper_id, old_title, new_title, change, source_url,
        allow_merge=_rename_has_page_evidence(old_title, new_title, old_text, new_text),
    )
    if outcome == PaperSaver.RENAMED:
        FeedEventEmitter.emit_title_change(paper_id, old_title, new_title,
                                          event_date=event_date, source_url=source_url)


def _update_home_description(researcher_id: int, text: str, url: str,
                             scrape_log_id: int | None = None, *, url_id: int | None = None,
                             content_hash: str | None = None, owner_named: bool = True) -> None:
    """Best-effort refresh of the bio from a HOME page, and of the employer
    and job title when PAGE_AFFILIATION_ENABLED is on.

    One call; see backend.pipeline.page_affiliation for when the page's
    employer replaces the stored affiliation.
    """
    try:
        page_text = text[:CONTENT_MAX_CHARS]
        result = request_description(page_text, url, scrape_log_id=scrape_log_id,
                                     want_quote=quotes_enabled())
        save_page_profile(researcher_id, url=url, url_id=url_id, content_hash=content_hash,
                          page_text=page_text, result=result, owner_named=owner_named)
    except Exception as e:
        logger.error("Description update failed for %s: %s: %s", url, type(e).__name__, e)
