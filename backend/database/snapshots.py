"""Append-only snapshot versioning for researchers and papers."""
from __future__ import annotations

import hashlib
import logging
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone

from backend.database.connection import get_connection, fetch_all
from backend.publication_rules import JOURNAL_STATUSES, is_working_paper_series


# Canonical publication-status progression, lowest to highest rank.
# schema.py derives its SQL FIELD() list from this — keep it the single source.
STATUS_ORDER = ('work_in_progress', 'working_paper', 'reject_and_resubmit', 'revise_and_resubmit',
                'accepted', 'published')
_STATUS_RANK = {status: rank for rank, status in enumerate(STATUS_ORDER)}


def _is_status_progression(old: str | None, new: str | None) -> bool:
    """Return True only if new status strictly outranks old status."""
    if not old or not new or old == new:
        return False
    return _STATUS_RANK.get(new, -1) > _STATUS_RANK.get(old, -1)


@dataclass
class PaperSnapshotResult:
    changed: bool
    old_status: str | None = None
    new_status: str | None = None
    venue: str | None = None
    source_url: str | None = None
    year: str | None = None
    # Whether an earlier snapshot of the paper recorded old_status (checked on
    # a progression only). The first full read of a once-truncated page uses it
    # to skip events from a status no snapshot recorded (_append_snapshots).
    old_status_observed: bool = True

    @property
    def status_changed(self) -> bool:
        return _is_status_progression(self.old_status, self.new_status)


# ── Researcher snapshots ──

def _compute_researcher_content_hash(position: str | None, affiliation: str | None,
                                     description: str | None) -> str:
    """Compute content hash for researcher change detection."""
    parts = '||'.join(str(v or '') for v in (position, affiliation, description))
    return hashlib.sha256(parts.encode('utf-8')).hexdigest()


def append_researcher_snapshot(researcher_id: int, position: str | None, affiliation: str | None,
                               description: str | None, source_url: str | None = None) -> bool:
    """Append a snapshot if profile changed. Updates denormalized researchers table.
    Hash check and insert run in a single transaction to prevent race conditions.
    Returns True if a new snapshot was inserted, False if no change."""
    content_hash = _compute_researcher_content_hash(position, affiliation, description)
    now = datetime.now(timezone.utc)

    with get_connection() as conn:
        with conn.cursor(dictionary=True) as cursor:
            cursor.execute(
                "SELECT content_hash FROM researcher_snapshots "
                "WHERE researcher_id = %s ORDER BY scraped_at DESC LIMIT 1",
                (researcher_id,),
            )
            prev = cursor.fetchone()
            if prev and prev['content_hash'] == content_hash:
                return False

            cursor.execute(
                """INSERT INTO researcher_snapshots
                   (researcher_id, position, affiliation, description, scraped_at, source_url, content_hash)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (researcher_id, position, affiliation, description, now, source_url, content_hash),
            )
            # The institution follows the affiliation (a move from Harvard to
            # MIT must not keep showing and filtering as Harvard).
            from backend.database.institutions import cursor_institution_id
            try:
                institution_id = cursor_institution_id(cursor, affiliation)
            except Exception as e:  # grouping only; the snapshot still saves
                logging.warning("Could not resolve institution for researcher %s: %s", researcher_id, e)
                institution_id = None
            cursor.execute(
                """UPDATE researchers
                   SET position = %s, affiliation = %s, institution_id = %s,
                       description = %s, description_updated_at = %s
                   WHERE id = %s""",
                (position, affiliation, institution_id, description, now, researcher_id),
            )
            conn.commit()
    logging.info(f"Researcher snapshot appended for id={researcher_id}")
    return True


def get_researcher_snapshots(researcher_id: int, limit: int = 20) -> list[dict]:
    """Return recent snapshots for a researcher, newest first."""
    return fetch_all(
        """SELECT position, affiliation, description, scraped_at, source_url
           FROM researcher_snapshots WHERE researcher_id = %s
           ORDER BY scraped_at DESC LIMIT %s""",
        (researcher_id, limit),
    )


# ── Paper snapshots ──

def _compute_paper_content_hash(status: str | None, venue: str | None, abstract: str | None,
                                draft_url: str | None, year: str | None,
                                title: str | None = None) -> str:
    """Compute content hash for paper change detection."""
    parts = '||'.join(str(v or '') for v in (title, status, venue, abstract, draft_url, year))
    return hashlib.sha256(parts.encode('utf-8')).hexdigest()


def append_paper_snapshot(paper_id: int, status: str | None, venue: str | None,
                          abstract: str | None, draft_url: str | None, year: str | None,
                          source_url: str | None = None, title: str | None = None,
                          *, conn=None) -> PaperSnapshotResult:
    """Append a paper snapshot if metadata changed. Updates denormalized papers table.
    Returns PaperSnapshotResult with status change info for explicit event emission;
    old_status is the paper's effective (monotone) status, not the latest raw snapshot.
    Hash check and insert run in a single transaction to prevent race conditions.
    When conn is supplied, the caller owns commit/rollback and connection lifetime."""
    content_hash = _compute_paper_content_hash(status, venue, abstract, draft_url, year, title=title)
    now = datetime.now(timezone.utc)

    owns_connection = conn is None
    with (get_connection() if owns_connection else nullcontext(conn)) as conn:
        with conn.cursor(dictionary=True) as cursor:
            # Lock before checking history so simultaneous coauthor updates serialize.
            cursor.execute(
                "SELECT status, venue, abstract, draft_url, draft_url_status, "
                "draft_url_checked_at, year FROM papers WHERE id = %s FOR UPDATE",
                (paper_id,),
            )
            paper_row = cursor.fetchone() or {}
            cursor.execute(
                "SELECT content_hash FROM paper_snapshots "
                "WHERE paper_id = %s ORDER BY scraped_at DESC, id DESC LIMIT 1",
                (paper_id,),
            )
            prev = cursor.fetchone()
            if prev and prev['content_hash'] == content_hash:
                return PaperSnapshotResult(changed=False)

            # Baseline is the paper's effective status, not the latest raw
            # snapshot: snapshots keep raw LLM output and flap when co-author
            # pages disagree, which would re-emit forward events every cycle.
            # FOR UPDATE serializes concurrent extractions of the same paper.
            old_status = paper_row.get('status')
            old_status_observed = True
            if _is_status_progression(old_status, status):
                cursor.execute(
                    "SELECT 1 AS seen FROM paper_snapshots WHERE paper_id = %s AND status = %s LIMIT 1",
                    (paper_id, old_status),
                )
                old_status_observed = cursor.fetchone() is not None

            # Always store raw LLM output in snapshots for audit
            cursor.execute(
                """INSERT INTO paper_snapshots
                   (paper_id, title, status, venue, abstract, draft_url, draft_url_status, year,
                    scraped_at, source_url, content_hash)
                   VALUES (%s, %s, %s, %s, %s, %s, 'unchecked', %s, %s, %s, %s)""",
                (paper_id, title, status, venue, abstract, draft_url, year, now, source_url, content_hash),
            )

            # Block status regressions on the denormalized papers table.
            if _is_status_progression(old_status, status) or old_status is None:
                effective_status = status
            else:
                effective_status = old_status
            lower_status = _STATUS_RANK.get(status, -1) < _STATUS_RANK.get(old_status, -1)
            incoming = {'venue': venue, 'abstract': abstract, 'draft_url': draft_url, 'year': year}
            if (_STATUS_RANK.get(effective_status, -1) > _STATUS_RANK['working_paper']
                    and is_working_paper_series(venue)):
                incoming['venue'] = None
            merged = {}
            for field, value in incoming.items():
                old_value = paper_row.get(field)
                value = value if value is not None and str(value).strip() else None
                merged[field] = (old_value or value) if lower_status else (value or old_value)
            # A stale working-paper listing cannot establish a journal venue.
            if lower_status:
                merged['venue'] = paper_row.get('venue')
            if (_STATUS_RANK.get(effective_status, -1) > _STATUS_RANK['working_paper']
                    and is_working_paper_series(merged['venue'])):
                merged['venue'] = None
            # The year stored with a working paper or an R&R is when it was
            # posted. Once a journal has the paper, only a year the page gives
            # with the new status is the journal's; a coauthor's stale listing
            # does not fill it either. The event check below still sees the
            # old year.
            stored_year = merged['year']
            if effective_status in JOURNAL_STATUSES and not incoming['year']:
                if old_status is not None and old_status not in JOURNAL_STATUSES:
                    stored_year = None
            elif effective_status in JOURNAL_STATUSES and lower_status:
                stored_year = paper_row.get('year')
            url_changed = merged['draft_url'] != paper_row.get('draft_url')
            cursor.execute(
                """UPDATE papers
                   SET status = %s, venue = %s, abstract = %s, draft_url = %s,
                       draft_url_status = %s, draft_url_checked_at = %s, year = %s
                   WHERE id = %s""",
                (effective_status, merged['venue'], merged['abstract'], merged['draft_url'],
                 'unchecked' if url_changed else (paper_row.get('draft_url_status') or 'unchecked'),
                 None if url_changed else paper_row.get('draft_url_checked_at'), stored_year, paper_id),
            )

            if owns_connection:
                conn.commit()
    logging.info(f"Paper snapshot appended for id={paper_id}")
    return PaperSnapshotResult(changed=True, old_status=old_status, new_status=effective_status,
                               venue=merged['venue'], source_url=source_url,
                               year=merged['year'], old_status_observed=old_status_observed)


def get_paper_snapshots(paper_id: int, limit: int = 20) -> list[dict]:
    """Return recent snapshots for a paper, newest first."""
    return fetch_all(
        """SELECT status, venue, abstract, draft_url, draft_url_status, year, scraped_at, source_url
           FROM paper_snapshots WHERE paper_id = %s
           ORDER BY scraped_at DESC LIMIT %s""",
        (paper_id, limit),
    )
