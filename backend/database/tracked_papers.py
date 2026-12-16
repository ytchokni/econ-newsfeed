"""Papers a signed-in user tracks ("Track" on a paper card or page).

Tracking shows the user a paper's current state only: its status, venue and
links as they are now. Nothing here returns when a paper was discovered or
when its status changed, so the tracked list and the digest never become a
dated timeline of a paper (researchers may not want that disclosed).

Rows move to the surviving paper when duplicates are merged
(``backend/enrichment/paper_merge.py`` lists the table in ``_CHILD_TABLES``)
and disappear with the paper or the user (ON DELETE CASCADE).
"""
from __future__ import annotations

from datetime import datetime

from backend.database.connection import execute_query, fetch_all, fetch_one

# Most papers one account can track. Generous for a person following their
# field; it bounds the digest query and the ids sent to every feed page.
TRACKED_PAPERS_MAX = 500


def paper_exists(paper_id: int) -> bool:
    return fetch_one("SELECT 1 AS ok FROM papers WHERE id = %s", (paper_id,)) is not None


def track_paper(user_id: int, paper_id: int) -> bool:
    """Track a paper. Idempotent. False when the account is at the limit."""
    row = fetch_one(
        """SELECT COUNT(*) AS n,
                  SUM(paper_id = %s) AS already
           FROM user_tracked_papers WHERE user_id = %s""",
        (paper_id, user_id),
    )
    if row and not row.get("already") and int(row.get("n") or 0) >= TRACKED_PAPERS_MAX:
        return False
    execute_query(
        "INSERT IGNORE INTO user_tracked_papers (user_id, paper_id) VALUES (%s, %s)",
        (user_id, paper_id),
    )
    return True


def track_papers(user_id: int, paper_ids: list[int]) -> dict:
    """Track several papers at once (the .bib import), up to the limit.

    Returns the ids newly tracked, how many were tracked already, how many
    did not fit under TRACKED_PAPERS_MAX and how many are not papers.
    """
    wanted = list(dict.fromkeys(int(pid) for pid in paper_ids))
    if not wanted:
        return {"tracked": [], "already_tracked": 0, "over_limit": 0, "not_found": 0}
    placeholders = ",".join(["%s"] * len(wanted))
    existing = {int(r["id"]) for r in fetch_all(
        f"SELECT id FROM papers WHERE id IN ({placeholders})", tuple(wanted))}
    current = set(get_tracked_paper_ids(user_id))
    new = [pid for pid in wanted if pid in existing and pid not in current]
    room = max(0, TRACKED_PAPERS_MAX - len(current))
    to_add = new[:room]
    if to_add:
        values = ",".join(["(%s, %s)"] * len(to_add))
        execute_query(
            f"INSERT IGNORE INTO user_tracked_papers (user_id, paper_id) VALUES {values}",
            tuple(v for pid in to_add for v in (user_id, pid)),
        )
    return {
        "tracked": to_add,
        "already_tracked": sum(1 for pid in wanted if pid in current),
        "over_limit": len(new) - len(to_add),
        "not_found": sum(1 for pid in wanted if pid not in existing),
    }


def untrack_paper(user_id: int, paper_id: int) -> None:
    """Stop tracking a paper. Idempotent."""
    execute_query(
        "DELETE FROM user_tracked_papers WHERE user_id = %s AND paper_id = %s",
        (user_id, paper_id),
    )


def get_tracked_paper_ids(user_id: int) -> list[int]:
    """The user's tracked paper ids, most recently tracked first."""
    rows = fetch_all(
        "SELECT paper_id FROM user_tracked_papers WHERE user_id = %s "
        "ORDER BY created_at DESC, paper_id DESC",
        (user_id,),
    )
    return [int(r["paper_id"]) for r in rows]


def get_tracked_papers(user_id: int) -> list[dict]:
    """The tracked papers with their current state, most recently tracked first.

    Only what the paper is now: title, status, venue, year and its links.
    """
    return fetch_all(
        """SELECT p.id, p.title, p.status, p.venue, p.year, p.doi,
                  p.draft_url, p.draft_url_status
           FROM user_tracked_papers t
           JOIN papers p ON p.id = t.paper_id
           WHERE t.user_id = %s
           ORDER BY t.created_at DESC, p.id DESC""",
        (user_id,),
    )


def get_tracked_paper_updates(
    user_id: int, since: datetime, *, links_since: datetime,
) -> tuple[list[dict], list[dict]]:
    """What changed on the user's tracked papers, for the weekly digest.

    Returns ``(events, links)``:

    - events: status and title changes of tracked papers ingested since
      ``since`` that this user's digest has not delivered yet (the
      ``digest_deliveries`` ledger) and that happened after the user started
      tracking the paper. Every status change counts here, accepted ->
      published included, which the public feed leaves out.
    - links: links found for a tracked paper since ``links_since`` and since
      it was tracked.

    Each row carries the paper's current title, status and venue; callers
    describe the paper as it is now, not the change itself.
    """
    events = fetch_all(
        """SELECT fe.id AS event_id, fe.event_type,
                  p.id AS paper_id, p.title, p.status, p.venue, p.year
           FROM user_tracked_papers t
           JOIN feed_events fe ON fe.paper_id = t.paper_id
           JOIN papers p ON p.id = t.paper_id
           WHERE t.user_id = %s
             AND fe.event_type IN ('status_change', 'title_change')
             AND COALESCE(fe.recorded_at, fe.created_at) >= %s
             AND COALESCE(fe.recorded_at, fe.created_at) >= t.created_at
             AND NOT EXISTS (
                 SELECT 1 FROM digest_deliveries dd
                 WHERE dd.event_id = fe.id AND dd.user_id = t.user_id)
           ORDER BY t.created_at DESC, p.id DESC""",
        (user_id, since),
    )
    links = fetch_all(
        """SELECT pl.paper_id, pl.link_type,
                  p.title, p.status, p.venue, p.year
           FROM user_tracked_papers t
           JOIN paper_links pl ON pl.paper_id = t.paper_id
           JOIN papers p ON p.id = t.paper_id
           WHERE t.user_id = %s
             AND pl.discovered_at >= %s
             AND pl.discovered_at >= t.created_at
           ORDER BY t.created_at DESC, p.id DESC""",
        (user_id, links_since),
    )
    return events, links


def get_tracked_paper_ids_by_user(user_ids: list[int]) -> dict[int, list[int]]:
    """Tracked paper ids per user, for the digest's recipients."""
    if not user_ids:
        return {}
    placeholders = ",".join(["%s"] * len(user_ids))
    rows = fetch_all(
        f"""SELECT user_id, paper_id FROM user_tracked_papers
            WHERE user_id IN ({placeholders})
            ORDER BY created_at DESC, paper_id DESC""",
        tuple(user_ids),
    )
    result: dict[int, list[int]] = {}
    for row in rows:
        result.setdefault(int(row["user_id"]), []).append(int(row["paper_id"]))
    return result
