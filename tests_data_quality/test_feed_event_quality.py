"""Feed event invariants against the real database.

These automate the manual spot-checks that found real production incidents:
PR #158 found 6 of 24 recent new_paper events were bogus; FE#3187 violated
the baseline guard; PR #153 found regression status_change events.
"""
import zlib

import os

from conftest import STATUS_ORDER, PROJECT_EPOCH, fmt_violations

# Events recorded from this date on must pass the #261/#264 rules; older rows
# are handled by scripts/cleanup_spurious_feed_events.py (run after deploy).
FEED_EVENT_RULES_SINCE = os.environ.get("FEED_EVENT_RULES_SINCE", "2026-11-28")


class TestNewPaperBaselineGuard:
    """Every new_paper event's source URL must have >= 2 HTML snapshots
    (one for an event dated from the page's first-seen version,
    feed_events.first_seen_baseline), as the snapshot guard trigger demands.

    Guards the FE#3187 incident: an event inserted for a URL with zero
    snapshots (the DB trigger did not exist in prod for months, PR #158).
    Snapshots are not compared with the event date: extraction prunes the
    older ones (backend.pipeline.page_history.prune_page_history, which
    keeps the newest two), and events are dated when their title appeared,
    which can be before the newest snapshot.
    """

    def test_no_new_paper_events_without_snapshot_baseline(self, db):
        rows = db.fetch_all(
            f"""
            SELECT fe.id, fe.paper_id, fe.created_at, p.source_url
            FROM feed_events fe
            JOIN papers p ON p.id = fe.paper_id
            WHERE fe.event_type = 'new_paper'
              AND NOT EXISTS (
                  SELECT 1
                  FROM researcher_urls ru
                  JOIN html_snapshots hs ON hs.url_id = ru.id
                  WHERE ru.url = p.source_url
                  GROUP BY ru.id
                  HAVING COUNT(*) >= IF(fe.first_seen_baseline, 1, 2)
              )
            ORDER BY fe.created_at DESC
            """
        )
        assert not rows, "new_paper events on URLs lacking a 2-snapshot baseline:\n" + fmt_violations(rows)


class TestStatusChangeProgression:
    """status_change events may only record forward progressions (PR #153)."""

    def test_no_regression_status_change_events(self, db):
        rows = db.fetch_all(
            f"""
            SELECT id, paper_id, old_status, new_status, created_at
            FROM feed_events
            WHERE event_type = 'status_change'
              AND old_status IS NOT NULL AND new_status IS NOT NULL
              AND FIELD(old_status, {STATUS_ORDER}) >= FIELD(new_status, {STATUS_ORDER})
            ORDER BY created_at DESC
            """
        )
        assert not rows, "status_change events that are regressions or no-ops:\n" + fmt_violations(rows)

    def test_status_change_events_have_both_statuses(self, db):
        """emit_status_change always writes both; NULLs mean a broken writer."""
        rows = db.fetch_all(
            """
            SELECT id, paper_id, old_status, new_status, created_at
            FROM feed_events
            WHERE event_type = 'status_change'
              AND (old_status IS NULL OR new_status IS NULL)
            """
        )
        assert not rows, "status_change events missing old/new status:\n" + fmt_violations(rows)


class TestNewPaperStatusGuard:
    """new_paper events are suppressed for published papers (issue #89 guard)."""

    def test_no_new_paper_events_with_published_status(self, db):
        rows = db.fetch_all(
            """
            SELECT id, paper_id, new_status, created_at
            FROM feed_events
            WHERE event_type = 'new_paper' AND new_status = 'published'
            """
        )
        assert not rows, "new_paper events for published papers:\n" + fmt_violations(rows)

    def test_no_new_paper_events_for_seed_papers(self, db):
        """is_seed papers are first-ever extractions; events for them are noise."""
        rows = db.fetch_all(
            """
            SELECT fe.id, fe.paper_id, fe.created_at
            FROM feed_events fe
            JOIN papers p ON p.id = fe.paper_id
            WHERE fe.event_type = 'new_paper' AND p.is_seed = TRUE
            """
        )
        assert not rows, "new_paper events for seed papers:\n" + fmt_violations(rows)


class TestEventDateSanity:
    """Event dates must be plausible (PR #144 changed event dating)."""

    def test_no_future_dated_events(self, db):
        rows = db.fetch_all(
            "SELECT id, paper_id, event_type, created_at FROM feed_events "
            "WHERE created_at > NOW() + INTERVAL 1 DAY"
        )
        assert not rows, "future-dated feed events:\n" + fmt_violations(rows)

    def test_no_events_before_project_epoch(self, db):
        rows = db.fetch_all(
            f"SELECT id, paper_id, event_type, created_at FROM feed_events "
            f"WHERE created_at < '{PROJECT_EPOCH}'"
        )
        assert not rows, "events dated before the project existed:\n" + fmt_violations(rows)


class TestNoDuplicateNewPaperEvents:
    """A paper gets at most one new_paper event (dedup guard in emitter)."""

    def test_no_paper_has_multiple_new_paper_events(self, db):
        rows = db.fetch_all(
            """
            SELECT paper_id, COUNT(*) AS event_count
            FROM feed_events
            WHERE event_type = 'new_paper'
            GROUP BY paper_id
            HAVING COUNT(*) > 1
            ORDER BY event_count DESC
            """
        )
        assert not rows, "papers with duplicate new_paper events:\n" + fmt_violations(rows)


class TestRecentNewPaperEventsAgainstSnapshots:
    """Automated version of the PR #158 spot check that found 6/24 bogus events.

    For the most recent new_paper events, decompress the HTML snapshot that
    was current just before the event and check whether the paper title was
    already on the page — using the same normalization as production
    (feed_events._normalize_html_for_matching / _normalize_for_matching).
    """

    SAMPLE_SIZE = 25

    def test_recent_new_paper_titles_absent_from_prior_snapshot(self, db):
        from backend.pipeline.feed_events import _normalize_for_matching, _normalize_html_for_matching

        events = db.fetch_all(
            f"""
            SELECT fe.id AS event_id, fe.paper_id, fe.created_at, p.title, p.source_url
            FROM feed_events fe
            JOIN papers p ON p.id = fe.paper_id
            WHERE fe.event_type = 'new_paper' AND p.source_url IS NOT NULL
            ORDER BY fe.created_at DESC
            LIMIT {self.SAMPLE_SIZE}
            """
        )
        bogus = []
        for ev in events:
            snap = db.fetch_one(
                """
                SELECT hs.raw_html_compressed, hs.text_compressed
                FROM html_snapshots hs
                JOIN researcher_urls ru ON ru.id = hs.url_id
                WHERE ru.url = %s AND hs.snapshot_at < %s
                ORDER BY hs.snapshot_at DESC
                LIMIT 1
                """,
                (ev["source_url"], ev["created_at"]),
            )
            if not snap or not (snap["text_compressed"] or snap["raw_html_compressed"]):
                continue
            try:
                # Snapshots written since page history keep the page text.
                page = (_normalize_for_matching(zlib.decompress(snap["text_compressed"]).decode(
                            "utf-8", errors="replace")) if snap["text_compressed"]
                        else _normalize_html_for_matching(zlib.decompress(
                            snap["raw_html_compressed"]).decode("utf-8", errors="replace")))
            except Exception:
                continue
            if _normalize_for_matching(ev["title"]) in page:
                bogus.append(
                    {"event_id": ev["event_id"], "paper_id": ev["paper_id"],
                     "created_at": ev["created_at"], "title": ev["title"][:80]}
                )
        assert not bogus, (
            f"{len(bogus)}/{len(events)} recent new_paper events have titles that were "
            "already on the page in the prior snapshot (bogus events):\n" + fmt_violations(bogus)
        )


class TestEventsFromDeadUrls:
    """Events created after their source URL was deactivated mean a zombie
    pipeline path kept writing (PR #137 lifecycle violation)."""

    def test_no_events_after_url_deactivation(self, db):
        rows = db.fetch_all(
            """SELECT fe.id, fe.event_type, fe.created_at, ru.deactivated_at, ru.url
               FROM feed_events fe
               JOIN papers p ON p.id = fe.paper_id
               JOIN researcher_urls ru ON ru.url = p.source_url
               WHERE ru.is_active = FALSE AND ru.deactivated_at IS NOT NULL
                 AND fe.created_at > ru.deactivated_at + INTERVAL 1 HOUR
               LIMIT 50"""
        )
        assert not rows, "events created after URL deactivation:\n" + fmt_violations(rows)


class TestEventEvidence:
    """Events must be backed by observable history."""

    def test_status_change_requires_snapshots(self, db):
        """A status change can only be OBSERVED between two extractions —
        a paper with zero snapshots cannot have one."""
        rows = db.fetch_all(
            """SELECT fe.id, fe.paper_id, fe.old_status, fe.new_status
               FROM feed_events fe
               WHERE fe.event_type = 'status_change'
                 AND NOT EXISTS (SELECT 1 FROM paper_snapshots ps WHERE ps.paper_id = fe.paper_id)
               LIMIT 50"""
        )
        assert not rows, "status_change events with zero snapshots:\n" + fmt_violations(rows)

    def test_no_noop_title_changes(self, db):
        rows = db.fetch_all(
            """SELECT id, paper_id, old_title FROM feed_events
               WHERE event_type = 'title_change' AND old_title = new_title
               LIMIT 50"""
        )
        assert not rows, "no-op title_change events:\n" + fmt_violations(rows)


class TestStatusChainCoherence:
    """papers.status keeps the highest rank ever seen (PR #153), so it can
    never be outranked by the newest status_change event's new_status.

    A violation usually means merge_paper_group moved a higher-status
    duplicate's events onto a canonical paper without reconciling status.
    """

    def test_paper_status_not_outranked_by_latest_event(self, db):
        from backend.database.snapshots import _STATUS_RANK

        rows = db.fetch_all(
            """SELECT fe.paper_id, fe.new_status AS event_status, p.status AS paper_status
               FROM feed_events fe
               JOIN (SELECT paper_id, MAX(id) AS max_id FROM feed_events
                     WHERE event_type = 'status_change' GROUP BY paper_id) latest
                 ON latest.max_id = fe.id
               JOIN papers p ON p.id = fe.paper_id"""
        )
        bad = [
            r for r in rows
            if r["event_status"] and _STATUS_RANK.get(r["event_status"], -1) > _STATUS_RANK.get(r["paper_status"], -1)
        ]
        assert not bad, (
            "papers outranked by their own latest status_change event:\n" + fmt_violations(bad)
        )


class TestNewPaperEventsAreGenuinelyNew:
    """new_paper events only for papers new to the database (issue #261).

    Seed papers, papers known for more than a week before the event, and
    papers dated years before it were posted as new when a second URL (often
    a mined site) first listed them. scripts/cleanup_spurious_feed_events.py
    removes existing violations.
    """

    def test_new_paper_events_pass_the_emitter_rules(self, db):
        from backend.publication_rules import new_paper_suppression_reason

        rows = db.fetch_all(
            """SELECT fe.id, fe.paper_id, fe.created_at, p.is_seed, p.discovered_at, p.year,
                      LEFT(p.title, 80) AS title
               FROM feed_events fe JOIN papers p ON p.id = fe.paper_id
               WHERE fe.event_type = 'new_paper' AND fe.recorded_at >= %s""",
            (FEED_EVENT_RULES_SINCE,),
        )
        bad = []
        for r in rows:
            reason = new_paper_suppression_reason(
                is_new=False, is_seed=bool(r["is_seed"]), discovered_at=r["discovered_at"],
                year=r["year"], already_announced=False, event_at=r["created_at"],
            )
            if reason:
                bad.append({"id": r["id"], "created_at": r["created_at"], "year": r["year"],
                            "reason": reason, "title": r["title"]})
        assert not bad, "new_paper events for papers that were not new:\n" + fmt_violations(bad)


class TestJournalStatusEventsArePlausible:
    """accepted/published events need a journal venue and a recent year (issue #264).

    Blog posts, policy briefs and working-paper series were shown as "now
    published", as were articles published years earlier.
    """

    def test_status_change_events_pass_the_emitter_rules(self, db):
        from backend.publication_rules import status_change_suppression_reason

        rows = db.fetch_all(
            """SELECT fe.id, fe.created_at, fe.old_status, fe.new_status, p.year,
                      CASE WHEN fe.event_metadata_captured THEN fe.event_venue ELSE p.venue END AS venue,
                      LEFT(p.title, 80) AS title
               FROM feed_events fe JOIN papers p ON p.id = fe.paper_id
               WHERE fe.event_type = 'status_change' AND fe.recorded_at >= %s""",
            (FEED_EVENT_RULES_SINCE,),
        )
        bad = []
        for r in rows:
            reason = status_change_suppression_reason(
                r["new_status"], r["venue"], r["year"], r["created_at"].year,
            )
            if reason:
                bad.append({"id": r["id"], "new_status": r["new_status"], "venue": r["venue"],
                            "year": r["year"], "reason": reason, "title": r["title"]})
        assert not bad, "implausible status_change events:\n" + fmt_violations(bad)
