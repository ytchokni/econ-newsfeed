"""Feed event creation — new_paper, status_change, title_change.

Consolidates event logic previously scattered across publication.py
(save_publications, reconcile_title_renames) and database/snapshots.py.
"""
from backend.database import get_connection
from backend.database.papers import normalize_title, has_title_identity
from backend.publication_rules import earliest_identifier_year, new_paper_suppression_reason
from datetime import datetime, timezone
import html as html_module
import logging
import re
import zlib

_UNSET = object()


def _url_has_baseline(cursor, url: str, min_snapshots: int = 2) -> bool:
    """Return True if the URL has accumulated at least min_snapshots archived HTML states.

    Guards against emitting new_paper events on first-ever extractions of a URL,
    where all papers would appear 'new' even though they may be years old."""
    cursor.execute(
        """SELECT COUNT(*) FROM html_snapshots
           WHERE url_id = (SELECT id FROM researcher_urls WHERE url = %s LIMIT 1)""",
        (url,),
    )
    row = cursor.fetchone()
    return (row[0] if row else 0) >= min_snapshots


def _normalize_for_matching(text: str) -> str:
    """Collapse text to lowercase alphanumeric tokens separated by single spaces."""
    return normalize_title(text)


def _normalize_html_for_matching(raw_html: str) -> str:
    """Normalize raw page HTML so title substring matching is robust.

    Handles the three encodings that hide titles from a naive substring check:
    \\uXXXX JS escapes (Google Sites embeds content in JSON), HTML entities
    (&amp;, &#39;), and titles split across inline tags (<em>, <b>, ...).
    """
    def _decode_unicode_escape(m):
        try:
            return chr(int(m.group(1), 16))
        except ValueError:
            return m.group(0)

    text = re.sub(r"\\u([0-9a-fA-F]{4})", _decode_unicode_escape, raw_html)
    text = html_module.unescape(text)
    text = re.sub(r"<[^>]+>", " ", text)
    return _normalize_for_matching(text)


def _get_previous_snapshot_html(cursor, url: str) -> str | None:
    """Fetch, decompress, and normalize the previous version of a page.

    Returns normalized text (see _normalize_html_for_matching), or None if no
    previous snapshot exists. Designed to be called once per URL (before the
    publication loop), not once per publication.

    html_snapshots archives the version html_content held each time a fetch
    overwrites it (HTMLFetcher.archive_snapshot). The previous version is the
    one the last extraction read (its hash is html_content.extracted_hash,
    still unchanged while events are emitted), the same version the diff
    compares with (HTMLFetcher.get_previous_text); without one, the most
    recent snapshot. Rows written since page history hold text, older rows
    raw HTML.
    """
    cursor.execute(
        """SELECT hs.raw_html_compressed, hs.text_compressed
           FROM html_snapshots hs
           JOIN researcher_urls ru ON ru.id = hs.url_id
           LEFT JOIN html_content hc ON hc.url_id = hs.url_id
           WHERE ru.url = %s
           ORDER BY (hs.text_content_hash <=> hc.extracted_hash) DESC, hs.snapshot_at DESC, hs.id DESC
           LIMIT 1""",
        (url,),
    )
    row = cursor.fetchone()
    if not row:
        return None
    raw_compressed, text_compressed = row[0], row[1] if len(row) > 1 else None
    try:
        if text_compressed:
            return _normalize_for_matching(zlib.decompress(text_compressed).decode("utf-8", errors="replace"))
        if not raw_compressed:
            return None
        raw = zlib.decompress(raw_compressed).decode("utf-8", errors="replace")
        return _normalize_html_for_matching(raw)
    except Exception:
        return None


def _title_in_previous_snapshot(title: str, prev_html_normalized: str | None) -> bool:
    """Return True if the paper title appears in the previous HTML snapshot text.

    If the normalized title is found in the pre-fetched, normalized HTML, the
    paper was already on the page and should not generate a new_paper feed event.
    """
    if not prev_html_normalized or not has_title_identity(title):
        return False
    norm = _normalize_for_matching(title)
    if norm in prev_html_normalized:
        return True
    # A title whose word the markup split ("Large E lections" in the page
    # text, saved as "Large Elections", backend.pipeline.split_words).
    letters = norm.replace(" ", "")
    return len(letters) >= 20 and letters in prev_html_normalized.replace(" ", "")


def _titles_on_earlier_versions(cursor, url: str, titles: list[str]) -> set[str]:
    """Those titles that a version older than the last extracted one listed.

    A page can lose its list and get it back: camontenegro's publications
    page was cut to one entry for a day (24 Dec 2026) and restored, and two
    2024 items it had listed for weeks were announced as new. Versions
    fetched since the last extraction are not looked at: what first appears
    there is new.
    """
    wanted = {t: _normalize_for_matching(t) for t in titles if has_title_identity(t)}
    if not wanted:
        return set()
    cursor.execute(
        """SELECT hs.raw_html_compressed, hs.text_compressed
           FROM html_snapshots hs
           JOIN researcher_urls ru ON ru.id = hs.url_id
           JOIN html_content hc ON hc.url_id = hs.url_id
           WHERE ru.url = %s
             AND hs.id < (SELECT MAX(last.id) FROM html_snapshots last
                          WHERE last.url_id = hc.url_id AND last.text_content_hash = hc.extracted_hash)
           ORDER BY hs.id DESC LIMIT 20""",
        (url,),
    )
    found: set[str] = set()
    for raw_compressed, text_compressed in cursor.fetchall() or []:
        try:
            if text_compressed:
                page = _normalize_for_matching(zlib.decompress(text_compressed).decode("utf-8", errors="replace"))
            elif raw_compressed:
                page = _normalize_html_for_matching(zlib.decompress(raw_compressed).decode("utf-8", errors="replace"))
            else:
                continue
        except Exception:
            continue
        found |= {t for t, norm in wanted.items() if norm in page}
        if len(found) == len(wanted):
            break
    return found


def _load_paper_facts(cursor, paper_id: int) -> dict | None:
    """Facts that decide whether a saved paper is genuinely new (issue #261)."""
    cursor.execute(
        """SELECT p.is_seed, p.discovered_at, p.year,
                  EXISTS(SELECT 1 FROM feed_events fe
                         WHERE fe.paper_id = p.id AND fe.event_type = 'new_paper')
           FROM papers p WHERE p.id = %s""",
        (paper_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None
    is_seed, discovered_at, year, announced = row
    # Links matched to the paper before events are emitted (persist_extraction)
    # and its DOI/draft link: an SSRN, arXiv or NBER number dates the paper
    # when the page gives no year.
    cursor.execute(
        """SELECT url, doi FROM paper_links WHERE paper_id = %s
           UNION ALL SELECT draft_url, doi FROM papers WHERE id = %s""",
        (paper_id, paper_id),
    )
    identifiers = [v for link in cursor.fetchall() or [] for v in link if v]
    return {"is_seed": bool(is_seed), "discovered_at": discovered_at, "year": year,
            "already_announced": bool(announced),
            "identifier_year": earliest_identifier_year(identifiers)}


class FeedEventEmitter:
    @staticmethod
    def emit_new_paper_events(results, url: str, is_seed: bool = False, event_date: datetime | None = None,
                              *, first_seen=None, history=None) -> int:
        """Create new_paper feed events for save results. Returns count of events created.

        first_seen: on a page's first extraction, the titles that were not on
        the version first fetched (backend.pipeline.page_history.LateTitles).
        That version is then the baseline, each event is dated when its title
        first appeared, and the snapshot guard needs one archived version, not
        two (feed_events.first_seen_baseline).

        history: the page's versions since its last extraction
        (page_history.history_since_extraction): each event is dated when
        the first version listing its title was fetched, not at event_date.
        """
        if is_seed or not results:
            return 0

        default_created_at = event_date or datetime.now(timezone.utc)
        events_created = 0
        with get_connection() as conn:
            if first_seen is not None:
                has_baseline = True
                prev_html_normalized = first_seen.baseline_text
            else:
                cursor = conn.cursor(buffered=True)
                has_baseline = _url_has_baseline(cursor, url)
                prev_html_normalized = _get_previous_snapshot_html(cursor, url)
                cursor.close()
            relisted: set[str] | None = None  # read only when an event is about to be written

            for r in results:
                dating = first_seen if first_seen is not None else history
                created_at = (dating.appeared_at(r.title, default_created_at)
                              if dating is not None else default_created_at)
                if not r.status or r.status == 'published':
                    continue
                if not has_baseline:
                    logging.info("Suppressed new_paper event for '%s': source URL lacks baseline snapshots", r.title)
                    continue
                if first_seen is not None:
                    # late_titles already checked the first version, word by word.
                    if r.title not in first_seen:
                        logging.info("Suppressed new_paper event for '%s': listed when the page was first fetched",
                                     r.title)
                        continue
                elif _title_in_previous_snapshot(r.title, prev_html_normalized):
                    logging.info("Suppressed new_paper event for '%s': title found in previous HTML snapshot", r.title)
                    continue

                if not (r.is_new or r.new_to_this_url):
                    continue

                cursor = conn.cursor(buffered=True)
                facts = _load_paper_facts(cursor, r.paper_id)
                if facts is None:
                    cursor.close()
                    continue
                reason = new_paper_suppression_reason(
                    is_new=r.is_new, event_at=created_at, **facts,
                )
                if reason:
                    logging.info("Suppressed new_paper event for '%s': %s", r.title, reason)
                    cursor.close()
                    continue
                if first_seen is None:
                    if relisted is None:
                        relisted = _titles_on_earlier_versions(cursor, url, [x.title for x in results])
                    if r.title in relisted:
                        logging.info("Suppressed new_paper event for '%s': an earlier version of the page listed it",
                                     r.title)
                        cursor.close()
                        continue

                cursor.execute(
                    """INSERT INTO feed_events
                       (paper_id, event_type, new_status, created_at,
                        event_venue, event_source_url, event_metadata_captured, first_seen_baseline)
                       VALUES (%s, 'new_paper', %s, %s,
                               (SELECT venue FROM papers WHERE id = %s), %s, TRUE, %s)""",
                    (r.paper_id, r.status, created_at, r.paper_id, url, first_seen is not None),
                )
                events_created += 1
                cursor.close()

            conn.commit()
        return events_created

    @staticmethod
    def emit_status_change(paper_id: int, old_status: str, new_status: str,
                           event_date: datetime | None = None, *, venue=_UNSET,
                           source_url: str | None = None) -> None:
        """Create a status_change feed event."""
        created_at = event_date or datetime.now(timezone.utc)
        with get_connection() as conn:
            cursor = conn.cursor(buffered=True)
            cursor.execute(
                """INSERT INTO feed_events
                   (paper_id, event_type, old_status, new_status, created_at,
                    event_venue, event_source_url, event_metadata_captured)
                   SELECT %s, 'status_change', %s, %s, %s,
                          CASE WHEN %s THEN %s ELSE venue END,
                          COALESCE(%s, source_url), TRUE
                   FROM papers WHERE id = %s""",
                (paper_id, old_status, new_status, created_at, venue is not _UNSET,
                 None if venue is _UNSET else venue, source_url, paper_id),
            )
            conn.commit()
            cursor.close()

    @staticmethod
    def emit_title_change(paper_id: int, old_title: str, new_title: str,
                          event_date: datetime | None = None, *, source_url: str | None = None) -> None:
        """Create a title_change feed event."""
        created_at = event_date or datetime.now(timezone.utc)
        with get_connection() as conn:
            cursor = conn.cursor(buffered=True)
            cursor.execute(
                """INSERT INTO feed_events
                   (paper_id, event_type, old_title, new_title, created_at,
                    event_venue, event_source_url, event_metadata_captured)
                   SELECT %s, 'title_change', %s, %s, %s,
                          venue, COALESCE(%s, source_url), TRUE
                   FROM papers WHERE id = %s""",
                (paper_id, old_title, new_title, created_at, source_url, paper_id),
            )
            conn.commit()
            cursor.close()
