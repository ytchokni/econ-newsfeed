"""Page history: what a researcher page looked like before it was extracted.

Every fetch that changes a page first archives the version it replaces in
html_snapshots (HTMLFetcher.archive_snapshot), whether or not the page was
extracted, so a page that waits in the extraction queue keeps every version it
went through. New rows hold the normalized page text, zlib-compressed (about
3 KB; older rows hold the raw HTML, about 24 KB), with when the version was
first fetched (first_seen_at) and last seen (snapshot_at).

A page's first extraction used to be all baseline: nothing on it could be
told apart from what was there when the page was first fetched, so papers
added while it waited (weeks during the December 2026 backlog) never reached
the feed. With its history, the first extraction compares the titles it
found with the version first fetched (late_titles): titles that version did
not list appeared later and are announced, dated when they first appeared,
under the usual rules (publication_rules.new_paper_suppression_reason).

Later extractions use the same history to date what they find: a paper is
dated when the first version listing it was fetched (history_since_extraction).

History is pruned after each extraction (prune_page_history): the next diff
compares with the version just extracted, which is html_content until the
page changes again, so only the newest rows (the snapshot guard counts two)
and the last month are kept.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from backend.database import fetch_all, get_connection
from backend.database.papers import has_title_identity, normalize_title

logger = logging.getLogger(__name__)

# The version first fetched must already list most of the page's titles: a
# first fetch that caught an error page, a cookie wall or a page since
# rebuilt would otherwise make everything on it look new.
FIRST_SEEN_MIN_FOUND = 3
FIRST_SEEN_MIN_FOUND_SHARE = 2 / 3
# More late titles than this is a restructured or merged page, not news.
FIRST_SEEN_MAX_LATE = 10

# Pruning keeps the newest rows of a URL (the snapshot guard and
# _url_has_baseline count two) and every row seen in the last KEEP_DAYS.
KEEP_SNAPSHOTS = 2
KEEP_DAYS = 30


def _as_utc(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _matchable(text: str | None) -> str:
    """Page text as normalized title tokens, padded so matches end on word boundaries."""
    return f" {normalize_title(text)} "


@dataclass
class PageVersion:
    """One version of a page: its text as title tokens, and when it was fetched."""
    text: str
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    text_hash: str | None = None

    def lists(self, norm_title: str) -> bool:
        return f" {norm_title} " in self.text


def page_version(text: str | None, first_seen_at=None, last_seen_at=None, text_hash=None) -> PageVersion:
    return PageVersion(_matchable(text), _as_utc(first_seen_at), _as_utc(last_seen_at), text_hash)


def load_versions(url_id: int) -> list[PageVersion]:
    """The archived versions of a page, oldest first (the first one is the version first fetched)."""
    from backend.pipeline.html_fetcher import HTMLFetcher

    rows = fetch_all(
        "SELECT text_content_hash, text_compressed, raw_html_compressed, first_seen_at, snapshot_at"
        " FROM html_snapshots WHERE url_id = %s ORDER BY snapshot_at, id",
        (url_id,),
    )
    versions = []
    for row in rows:
        try:
            text = HTMLFetcher.snapshot_text(row.get("text_compressed"), row.get("raw_html_compressed"))
        except Exception as e:
            logger.warning("Unreadable snapshot of URL ID %s: %s", url_id, e)
            continue
        if text:
            versions.append(page_version(text, row.get("first_seen_at"), row.get("snapshot_at"),
                                         row.get("text_content_hash")))
    return versions


@dataclass
class LateTitles:
    """Titles a page did not list when first fetched, with when each appeared."""
    baseline_text: str
    dates: dict[str, datetime] = field(default_factory=dict)

    def __contains__(self, title: str | None) -> bool:
        return normalize_title(title) in self.dates

    def __len__(self) -> int:
        return len(self.dates)

    def appeared_at(self, title: str | None, default: datetime) -> datetime:
        return self.dates.get(normalize_title(title), default)


@dataclass
class PageHistory:
    """A page at its first extraction: its archived versions and the version being extracted."""
    versions: list[PageVersion]
    current: PageVersion
    fallback_date: datetime | None = None

    def late_titles(self, titles, *, url: str = "") -> LateTitles | None:
        """Titles that appeared after the page was first fetched, or None.

        Only titles the current page spells out are judged (the model may
        reword one). None when nothing is late, or when the first version
        does not look like the same page (it lists fewer than
        FIRST_SEEN_MIN_FOUND, or under FIRST_SEEN_MIN_FOUND_SHARE, of the
        titles) or too many titles are late (FIRST_SEEN_MAX_LATE): then the
        whole page stays baseline, as before.
        """
        if not self.versions:
            return None
        norms = {normalize_title(t) for t in titles if has_title_identity(t)}
        norms = {n for n in norms if self.current.lists(n)}
        first = self.versions[0]
        late = {n for n in norms if not first.lists(n)}
        if not late:
            return None
        found = len(norms) - len(late)
        if found < FIRST_SEEN_MIN_FOUND or found < FIRST_SEEN_MIN_FOUND_SHARE * len(norms):
            logger.info("First-seen version of %s lists %d of %d titles: page kept as baseline",
                        url, found, len(norms))
            return None
        if len(late) > FIRST_SEEN_MAX_LATE:
            logger.info("%d titles on %s are not in its first-seen version: page kept as baseline",
                        len(late), url)
            return None
        return LateTitles(first.text, {n: self._appeared_at(n) for n in late})

    def appeared_at(self, title: str | None, default: datetime) -> datetime:
        """When a title the first version did not list appeared; default otherwise."""
        norm = normalize_title(title)
        if not self.versions or not norm or self.versions[0].lists(norm):
            return default
        return self._appeared_at(norm, default)

    def _appeared_at(self, norm_title: str, default: datetime | None = None) -> datetime:
        """When the first version listing the title was fetched.

        Its first_seen_at (rows archived before page history have none: then
        the last time the version before it was seen, within a scrape
        interval of the change). Never before the version before it was last
        seen.
        """
        later = self.versions[1:] + [self.current]
        previous = self.versions[0]
        for version in later:
            if version.lists(norm_title):
                candidates = [d for d in (version.first_seen_at, previous.last_seen_at) if d]
                if candidates:
                    return max(candidates)
                break
            previous = version
        return default or self.fallback_date or datetime.now(timezone.utc)


def first_extraction_history(url_id: int, current_text: str, current_first_seen=None,
                             fetch_date=None) -> PageHistory | None:
    """History for a page's first extraction, or None when it never changed since first fetched."""
    versions = load_versions(url_id)
    if not versions:
        return None
    return PageHistory(versions, page_version(current_text, current_first_seen),
                       fallback_date=_as_utc(fetch_date))


def history_since_extraction(url_id: int, extracted_hash: str | None, current_text: str,
                             current_first_seen=None, fetch_date=None) -> PageHistory | None:
    """The versions since the last extraction, to date what a later extraction finds.

    Starts at the version that extraction read (its hash is extracted_hash):
    a paper added two versions ago is dated when that version was fetched,
    not at the latest fetch. None without that version.
    """
    if not extracted_hash:
        return None
    versions = load_versions(url_id)
    start = next((i for i in range(len(versions) - 1, -1, -1)
                  if versions[i].text_hash == extracted_hash), None)
    if start is None:
        return None
    return PageHistory(versions[start:], page_version(current_text, current_first_seen),
                       fallback_date=_as_utc(fetch_date))


def prune_page_history(url_id: int, now: datetime | None = None) -> int:
    """Drop snapshots an extraction no longer needs; returns how many rows went.

    Called after a page version is extracted: the next diff compares with
    that version, which stays in html_content until the page changes again
    (and is archived then). Keeps the newest KEEP_SNAPSHOTS rows, which the
    snapshot guard counts, and everything seen in the last KEEP_DAYS.
    """
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=KEEP_DAYS)
    with get_connection() as conn:
        cursor = conn.cursor()
        try:
            # LIMIT keeps the derived table materialized, so MySQL accepts it
            # next to the table the DELETE writes (no ERROR 1093).
            cursor.execute(
                f"""DELETE hs FROM html_snapshots hs
                    LEFT JOIN (SELECT id FROM html_snapshots WHERE url_id = %s
                               ORDER BY snapshot_at DESC, id DESC LIMIT {KEEP_SNAPSHOTS}) keep
                      ON keep.id = hs.id
                    WHERE hs.url_id = %s AND hs.snapshot_at < %s AND keep.id IS NULL""",
                (url_id, url_id, cutoff.replace(tzinfo=None)),
            )
            conn.commit()
            return cursor.rowcount or 0
        finally:
            cursor.close()
