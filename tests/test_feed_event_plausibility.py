"""Feed events must be real news: issues #261 (stale new_paper) and #264 (bogus "published")."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from backend.publication_rules import (
    is_journal_venue,
    is_stale_year,
    new_paper_suppression_reason,
    parse_year,
    status_change_suppression_reason,
)

EVENT_AT = datetime(2026, 11, 26, 14, 0, tzinfo=timezone.utc)


class TestParseYear:
    @pytest.mark.parametrize("value,expected", [
        ("2024", 2024), (2019, 2019), ("2023-24", 2023), ("forthcoming", None),
        ("", None), (None, None), ("null", None), ("12345", None),
    ])
    def test_parse_year(self, value, expected):
        assert parse_year(value) == expected

    def test_stale_year_unknown_is_not_stale(self):
        assert not is_stale_year("forthcoming", 2026, 2)
        assert not is_stale_year(None, 2026, 2)
        assert is_stale_year("2023", 2026, 2)
        assert not is_stale_year("2024", 2026, 2)


class TestIsJournalVenue:
    @pytest.mark.parametrize("venue", [
        "American Economic Review", "Journal of Political Economy", "Econometrica",
        "Labour Economics", "Management Science", "Nature", "AEJ: Applied Economics",
        "Brookings Papers on Economic Activity", "Oxford Economic Papers",
        "Review, Federal Reserve Bank of St. Louis, Vol. 10",
        "Journal of Finance (NBER Working Paper 31885)",
        "Handbook of Labor Economics", "The Sowell Legacy: Ideas, Impact, and Intellectual Freedom",
    ])
    def test_journals(self, venue):
        assert is_journal_venue(venue)

    @pytest.mark.parametrize("venue", [
        None, "", "   ", "NBER Working Paper 31885", "CEPR DP 20944", "BIS WP",
        "Marche Polytechnic University, Working Paper No. 445",
        "World Bank Research and Policy Brief", "SUERF Policy Brief No. 1604",
        "ZEW policy brief No. 26-12", "VoxEU column", "VoxEU", "Hiring Lab blog", "mimeo",
        "SSRN", "arxiv Working Paper 2508.05340", "MSc Thesis, University of Genoa",
        "ECB Occasional Paper Series No 396", "Discussion Papers (REL - Recherches Economiques de Louvain)",
        "IMF Working Paper WP/16/192", "FEDS Notes",
    ])
    def test_non_journals(self, venue):
        assert not is_journal_venue(venue)


class TestStatusChangeSuppression:
    def test_published_blog_post_without_venue(self):
        assert status_change_suppression_reason("published", None, "2026", 2026) == "no journal venue"

    def test_published_policy_brief(self):
        assert status_change_suppression_reason(
            "published", "SUERF Policy Brief", "2026", 2026) == "no journal venue"

    def test_accepted_requires_journal(self):
        assert status_change_suppression_reason("accepted", "NBER Working Paper", None, 2026)
        assert status_change_suppression_reason("accepted", "Econometrica", None, 2026) is None

    def test_published_long_ago_is_not_news(self):
        assert status_change_suppression_reason("published", "Journal of Politics", "2023", 2026)
        assert status_change_suppression_reason("published", "Journal of Politics", "2024", 2026)

    def test_published_this_or_last_year_is_news(self):
        assert status_change_suppression_reason("published", "Journal of Politics", "2025", 2026) is None
        assert status_change_suppression_reason("published", "Journal of Politics", "2027", 2026) is None
        assert status_change_suppression_reason("published", "Journal of Politics", None, 2026) is None

    def test_accepted_keeps_working_paper_year_window(self):
        # Accepted papers carry the working-paper year; a 2020 paper accepted in 2026 is news.
        assert status_change_suppression_reason("accepted", "Review of Financial Studies", "2020", 2026) is None
        assert status_change_suppression_reason("accepted", "Management Science", "2012", 2026)

    def test_revise_and_resubmit_needs_no_venue(self):
        assert status_change_suppression_reason("revise_and_resubmit", None, "2024", 2026) is None

    def test_max_age_years_bounds_every_status(self):
        """The long-page backfill passes one bound for all statuses."""
        assert status_change_suppression_reason(
            "accepted", "Review of Financial Studies", "2020", 2026, max_age_years=1) == "year 2020 older than 1y"
        assert status_change_suppression_reason("revise_and_resubmit", None, "2023", 2026, max_age_years=1)
        assert status_change_suppression_reason("revise_and_resubmit", None, "2025", 2026, max_age_years=1) is None
        assert status_change_suppression_reason("accepted", "Econometrica", None, 2026, max_age_years=1) is None
        assert status_change_suppression_reason("accepted", "NBER Working Paper", "2026", 2026,
                                                max_age_years=1) == "no journal venue"

    def test_unobserved_old_status_is_not_a_change(self):
        """Prod, Dec 2026: a legacy row stored as a working paper with no
        snapshot, its page saying "forthcoming, JPE" since 2025, was announced
        as newly accepted when the long page was first read in full."""
        assert status_change_suppression_reason(
            "accepted", "Journal of Political Economy", "2025", 2026,
            old_status_observed=False) == "old status never observed"
        assert status_change_suppression_reason(
            "accepted", "Journal of Political Economy", "2025", 2026, old_status_observed=True) is None


class TestNewPaperSuppression:
    def _reason(self, **kw):
        args = dict(is_new=True, is_seed=False, discovered_at=EVENT_AT.replace(tzinfo=None),
                    year="2026", already_announced=False, event_at=EVENT_AT)
        args.update(kw)
        return new_paper_suppression_reason(**args)

    def test_genuinely_new_paper(self):
        assert self._reason() is None

    def test_seed_paper_on_another_url(self):
        # Sakaguchi (#261): seed papers re-listed by a mined URL.
        assert self._reason(is_new=False, is_seed=True,
                            discovered_at=datetime(2026, 3, 19, 22, 31)) == "seed paper"

    def test_paper_known_for_months(self):
        reason = self._reason(is_new=False, discovered_at=datetime(2026, 6, 12))
        assert reason and reason.startswith("known since")

    def test_paper_discovered_days_ago_on_coauthor_page(self):
        assert self._reason(is_new=False, discovered_at=EVENT_AT - timedelta(days=3)) is None

    def test_new_row_for_old_paper(self):
        # Niebel (#261): 2002 ZEW papers created by a new URL's extraction.
        assert self._reason(year="2002") == "year 2002 older than 2y"

    def test_recent_year_kept(self):
        assert self._reason(year="2024") is None
        assert self._reason(year=None) is None

    def test_already_announced(self):
        assert self._reason(is_new=False, already_announced=True,
                            discovered_at=EVENT_AT - timedelta(days=1)) == "already announced"


@dataclass
class FakeSaveResult:
    paper_id: int
    title: str
    is_new: bool
    new_to_this_url: bool
    status: str | None


def _conn_with_baseline():
    conn = MagicMock()
    conn.__enter__ = MagicMock(return_value=conn)
    conn.__exit__ = MagicMock(return_value=False)
    cursor = MagicMock()
    cursor.fetchone.return_value = (3,)
    conn.cursor.return_value = cursor
    return conn, cursor


def _inserts(cursor):
    return [c for c in cursor.execute.call_args_list if "INSERT INTO feed_events" in str(c)]


class TestEmitterAppliesRules:
    def _emit(self, result, facts):
        from backend.pipeline.feed_events import FeedEventEmitter
        conn, cursor = _conn_with_baseline()
        with patch("backend.pipeline.feed_events.get_connection", return_value=conn), \
                patch("backend.pipeline.feed_events._get_previous_snapshot_html", return_value=None), \
                patch("backend.pipeline.feed_events._load_paper_facts", return_value=facts):
            n = FeedEventEmitter.emit_new_paper_events([result], url="https://example.com/new",
                                                       event_date=EVENT_AT)
        return n, cursor

    def test_seed_paper_new_to_url_gets_no_event(self):
        n, cursor = self._emit(
            FakeSaveResult(1, "Constrained Classification and Policy Learning", False, True, "working_paper"),
            {"is_seed": True, "discovered_at": datetime(2026, 3, 19), "year": "2023", "already_announced": False},
        )
        assert n == 0 and not _inserts(cursor)

    def test_new_paper_row_dated_2002_gets_no_event(self):
        n, cursor = self._emit(
            FakeSaveResult(2, "Competition in the German Broadband Access Market", True, True, "working_paper"),
            {"is_seed": False, "discovered_at": EVENT_AT, "year": "2002", "already_announced": False},
        )
        assert n == 0 and not _inserts(cursor)

    def test_known_paper_new_to_url_gets_no_event(self):
        n, _ = self._emit(
            FakeSaveResult(3, "Old Known Paper", False, True, "working_paper"),
            {"is_seed": False, "discovered_at": datetime(2026, 6, 1), "year": None, "already_announced": False},
        )
        assert n == 0

    def test_genuinely_new_paper_gets_event(self):
        n, cursor = self._emit(
            FakeSaveResult(4, "A Brand New Paper", True, True, "working_paper"),
            {"is_seed": False, "discovered_at": EVENT_AT, "year": "2026", "already_announced": False},
        )
        assert n == 1 and len(_inserts(cursor)) == 1

    def test_paper_already_on_url_is_skipped_without_lookup(self):
        from backend.pipeline.feed_events import FeedEventEmitter
        conn, _ = _conn_with_baseline()
        with patch("backend.pipeline.feed_events.get_connection", return_value=conn), \
                patch("backend.pipeline.feed_events._get_previous_snapshot_html", return_value=None), \
                patch("backend.pipeline.feed_events._load_paper_facts") as facts:
            n = FeedEventEmitter.emit_new_paper_events(
                [FakeSaveResult(5, "Same Url Paper", False, False, "working_paper")], url="https://x.org")
        assert n == 0
        facts.assert_not_called()


@dataclass
class FakeSnapshotResult:
    status_changed: bool
    old_status: str | None
    new_status: str | None
    venue: str | None = None
    year: str | None = None
    old_status_observed: bool = True


class TestAppendSnapshotsAppliesRules:
    def _run(self, pub, snapshot, event_date=EVENT_AT, **kw):
        from backend.pipeline.extraction import _append_snapshots
        with patch("backend.pipeline.extraction.find_papers_by_titles",
                   return_value={pub["title"]: {"id": 7}}), \
                patch("backend.pipeline.extraction.append_paper_snapshot", return_value=snapshot), \
                patch("backend.pipeline.extraction.FeedEventEmitter") as emitter:
            _append_snapshots([pub], "https://example.com/pubs", event_date=event_date, **kw)
        return emitter.emit_status_change

    def _pub(self, **kw):
        pub = {"title": "Some Paper Title Here", "status": "published", "year": "2026",
               "venue": None, "abstract": None, "draft_url": None}
        pub.update(kw)
        return pub

    def test_blog_post_marked_published_is_suppressed(self):
        emit = self._run(self._pub(title="Will Cambodia Commit to Protecting Its Forests?", year="2021"),
                         FakeSnapshotResult(True, "working_paper", "published"))
        emit.assert_not_called()

    def test_working_paper_series_venue_is_suppressed(self):
        emit = self._run(self._pub(venue="Marche Polytechnic University, Working Paper"),
                         FakeSnapshotResult(True, "working_paper", "published",
                                            venue="Marche Polytechnic University, Working Paper"))
        emit.assert_not_called()

    def test_long_published_article_is_suppressed(self):
        emit = self._run(self._pub(year="2019", venue="Journal of Political Economy"),
                         FakeSnapshotResult(True, "revise_and_resubmit", "published",
                                            venue="Journal of Political Economy"))
        emit.assert_not_called()

    def test_stored_year_used_when_page_omits_it(self):
        emit = self._run(self._pub(year=None, venue="Journal of Political Economy"),
                         FakeSnapshotResult(True, "working_paper", "published",
                                            venue="Journal of Political Economy", year="2018"))
        emit.assert_not_called()

    def test_fresh_journal_publication_is_emitted(self):
        emit = self._run(self._pub(venue="Journal of Applied Econometrics"),
                         FakeSnapshotResult(True, "working_paper", "published",
                                            venue="Journal of Applied Econometrics"))
        emit.assert_called_once()

    def test_reference_year_is_event_date(self):
        # A 2024 article seen in a fetch dated 2025 is news; seen in 2026 it is not.
        pub = self._pub(year="2024", venue="Economics Letters")
        snap = FakeSnapshotResult(True, "working_paper", "published", venue="Economics Letters")
        self._run(pub, snap, event_date=datetime(2025, 5, 1, tzinfo=timezone.utc)).assert_called_once()
        self._run(pub, snap).assert_not_called()

    def test_accepted_without_venue_is_suppressed(self):
        emit = self._run(self._pub(status="accepted"),
                         FakeSnapshotResult(True, "working_paper", "accepted"))
        emit.assert_not_called()

    def test_unobserved_old_status_suppressed_only_on_first_full_read(self):
        pub = self._pub(status="accepted", year="2025", venue="Journal of Political Economy")
        unobserved = FakeSnapshotResult(True, "working_paper", "accepted",
                                        venue="Journal of Political Economy", old_status_observed=False)
        self._run(pub, unobserved, require_observed_old_status=True).assert_not_called()
        # Diffs and other reads keep the stored status as the baseline.
        self._run(pub, unobserved).assert_called_once()
        observed = FakeSnapshotResult(True, "working_paper", "accepted", venue="Journal of Political Economy")
        self._run(pub, observed, require_observed_old_status=True).assert_called_once()


class TestCleanupScript:
    def _reason(self, row):
        from scripts.cleanup_spurious_feed_events import spurious_reason
        return spurious_reason(row)

    def test_flags_seed_new_paper(self):
        assert self._reason({"event_type": "new_paper", "created_at": EVENT_AT.replace(tzinfo=None),
                             "is_seed": 1, "discovered_at": datetime(2026, 3, 19), "year": "2023"})

    def test_keeps_genuine_new_paper(self):
        assert self._reason({"event_type": "new_paper", "created_at": datetime(2026, 11, 26, 14),
                             "is_seed": 0, "discovered_at": datetime(2026, 11, 26, 20), "year": None}) is None

    def test_flags_published_policy_brief(self):
        assert self._reason({"event_type": "status_change", "created_at": datetime(2026, 11, 5),
                             "new_status": "published", "venue": "World Bank Research and Policy Brief",
                             "year": "2017"}) == "no journal venue"

    def test_keeps_journal_publication(self):
        assert self._reason({"event_type": "status_change", "created_at": datetime(2026, 11, 26),
                             "new_status": "published", "venue": "Journal of Applied Econometrics",
                             "year": "2026"}) is None

    def test_unobserved_status_rule_is_opt_in_and_dated(self):
        from scripts.cleanup_spurious_feed_events import spurious_reason
        row = {"event_type": "status_change", "created_at": datetime(2026, 12, 1),
               "recorded_at": datetime(2026, 12, 2, 22, 55), "old_status": "working_paper",
               "new_status": "accepted", "venue": "Journal of Political Economy", "year": "2025",
               "old_status_observed": 0}
        assert spurious_reason(row) is None  # real events on the diff path look the same
        since = datetime(2026, 11, 27)
        assert spurious_reason(row, unobserved_since=since) == "old status never observed"
        assert spurious_reason(dict(row, old_status_observed=1), unobserved_since=since) is None
        assert spurious_reason(dict(row, recorded_at=datetime(2026, 9, 26)), unobserved_since=since) is None

    def test_reason_filter_keeps_matching_reasons_only(self):
        from scripts.cleanup_spurious_feed_events import find_spurious
        rows = [
            {"id": 1, "event_type": "status_change", "created_at": datetime(2026, 12, 1),
             "recorded_at": datetime(2026, 12, 2), "new_status": "accepted",
             "venue": "Journal of Political Economy", "year": "2025", "old_status_observed": 0},
            {"id": 2, "event_type": "status_change", "created_at": datetime(2026, 11, 5),
             "recorded_at": datetime(2026, 11, 5), "new_status": "published",
             "venue": "World Bank Research and Policy Brief", "year": "2017", "old_status_observed": 1},
        ]
        since = datetime(2026, 11, 27)
        assert [r["id"] for r, _ in find_spurious(rows)] == [2]
        assert [r["id"] for r, _ in find_spurious(rows, unobserved_since=since)] == [1, 2]
        assert [r["id"] for r, _ in find_spurious(rows, reason_filter="never observed",
                                                  unobserved_since=since)] == [1]

    def test_ignores_title_changes(self):
        assert self._reason({"event_type": "title_change", "created_at": datetime(2026, 11, 26)}) is None

    def test_backup_copies_every_source_column(self):
        from scripts.cleanup_spurious_feed_events import copied_columns
        cols = ["id", "paper_id", "created_at", "recorded_at"]
        assert copied_columns(cols, cols + ["cleanup_run", "cleanup_reason", "backed_up_at"]) == cols

    def test_backup_refuses_schema_drift(self):
        from scripts.cleanup_spurious_feed_events import copied_columns
        with pytest.raises(RuntimeError, match="new_col"):
            copied_columns(["id", "new_col"], ["id", "cleanup_run"])

    def test_backup_tables_cover_cascaded_children(self):
        from scripts.cleanup_spurious_feed_events import BACKED_UP_TABLES, _RESTORE_GUARDS
        assert [t for t, _ in BACKED_UP_TABLES] == ["feed_events", "digest_deliveries", "feed_event_reviews"]
        assert set(_RESTORE_GUARDS) == {t for t, _ in BACKED_UP_TABLES}


class TestUnchangedEntryCheck:
    """Which papers on a changed long page's first full read need a snapshot
    that recorded their old status (backend.pipeline.extraction._unchanged_entry_check).

    Pages are laid out like the MIT page behind event 16462: each entry reads
    "fields, title, venue, authors, date", so the previous entry's date and
    this entry's fields sit between two titles.
    """

    TITLE = "Online Business Models, Digital Ads, and User Welfare"
    PREV = "Automation and Rent Dissipation: Implications for Wages, Inequality, and Productivity"
    NEXT = "Eclipse of Rent-Sharing: The Effects of Managers Business Education on Wages"
    JPE = "forthcoming, Journal of Political Economy"
    BYLINE = "Daron Acemoglu, Daniel Huttenlocher, Asuman Ozdaglar, James Siderius"

    def _entries(self, *, prev_date="November 2025", target=None, next_title=None, above=None):
        entries = [f"Labor Economics, Macroeconomics {self.PREV} forthcoming, Quarterly Journal of "
                   f"Economics Daron Acemoglu and Pascual Restrepo {prev_date}"]
        if above:  # directly above the target entry
            entries.append(above)
        entries.append(target or f"Industrial Organization, Political Economy {self.TITLE} {self.JPE} "
                                 f"{self.BYLINE} October 2025")
        entries.append(f"Labor Economics, Organizational Economics {next_title or self.NEXT} American "
                       f"Economic Review Daron Acemoglu and others September 2025")
        return entries

    def _page(self, entries, tail=""):
        filler = " ".join(f"Growth Paper number {i} on trade and labor markets Mimeo 2019" for i in range(500))
        page = " ".join(entries) + " " + filler + (" " + tail if tail else "")
        assert len(page) > 20000
        return page

    def _titles(self, extra=()):
        return [self.PREV, self.TITLE, self.NEXT, *extra]

    def _requires(self, old, new, titles=None):
        from backend.pipeline.extraction import _unchanged_entry_check
        return _unchanged_entry_check(old, new, titles or self._titles())(self.TITLE)

    def test_unchanged_entry_on_an_edited_page(self):
        old = self._page(self._entries())
        new = self._page(self._entries(), tail="A brand new study of housing")
        assert self._requires(old, new) is True

    def test_previous_entry_date_edited(self):
        old = self._page(self._entries())
        new = self._page(self._entries(prev_date="January 2026"))
        assert self._requires(old, new) is True

    def test_paper_inserted_directly_above(self):
        added = "Political Economy Power and Progress in the Age of AI Econometrica Daron Acemoglu December 2026"
        old = self._page(self._entries())
        new = self._page(self._entries(above=added))
        assert self._requires(old, new, self._titles(["Power and Progress in the Age of AI"])) is True

    def test_next_entry_title_edited(self):
        renamed = "Eclipse of Rent-Sharing: How Business Education Lowers Wages"
        old = self._page(self._entries())
        new = self._page(self._entries(next_title=renamed))
        assert self._requires(old, new, [self.PREV, self.TITLE, renamed]) is True

    def test_status_changed_in_this_edit(self):
        old = self._page(self._entries(
            target=f"Industrial Organization {self.TITLE} Working paper {self.BYLINE} October 2025"))
        new = self._page(self._entries())
        assert self._requires(old, new) is False

    def test_status_after_a_long_abstract_changed(self):
        abstract = ("We study how advertising-based business models shape platform design, data collection "
                    "and the welfare of users who trade attention and privacy for free services. ") * 4
        assert len(abstract) > 240
        target = f"Industrial Organization {self.TITLE} {self.BYLINE} Abstract {abstract} {{}}"
        old = self._page(self._entries(target=target.format("Working paper 2024")))
        new = self._page(self._entries(target=target.format(self.JPE)))
        assert self._requires(old, new) is False

    def test_title_listed_twice(self):
        """A "selected publications" list above the full entry: the entry cannot be told apart."""
        selected = f"Selected publications {self.TITLE}"
        old = self._page([selected, *self._entries(
            target=f"Industrial Organization {self.TITLE} Working paper {self.BYLINE}")])
        new = self._page([selected, *self._entries()])
        assert self._requires(old, new) is True

    def test_short_title_inside_another_entry(self):
        from backend.pipeline.extraction import _unchanged_entry_check
        old = self._page(["Essays Working paper 2024", "Essays on Growth and Trade Mimeo 2023"])
        new = self._page(["Essays forthcoming, Journal of Political Economy", "Essays on Growth and Trade Mimeo 2023"])
        assert _unchanged_entry_check(old, new, ["Essays", "Essays on Growth and Trade"])("Essays") is True

    def test_title_in_the_never_extracted_tail(self):
        entry = f"Industrial Organization {self.TITLE} {self.JPE} {self.BYLINE}"
        old = self._page([], tail=entry)
        assert self._requires(old, old + " A new paper") is True

    def test_entry_no_longer_found(self):
        old = self._page(self._entries())
        new = self._page(self._entries(target=f"Online Business Models and Ads {self.JPE}"))
        assert self._requires(old, new) is False

    # ── The three limits left by #316 ──

    def _pubs(self, *, next_title=None, target_title=None):
        return [
            {"title": self.PREV, "authors": ["Daron Acemoglu", "Pascual Restrepo"], "year": "2025",
             "status": "accepted", "venue": "Review of Economic Studies"},
            {"title": target_title or self.TITLE,
             "authors": ["Daron Acemoglu", "Daniel Huttenlocher", "Asuman Ozdaglar", "James Siderius"],
             "year": "2025", "status": "accepted", "venue": "Journal of Political Economy"},
            {"title": next_title or self.NEXT, "authors": ["Daron Acemoglu"], "year": "2025",
             "status": "working_paper", "venue": None},
        ]

    @pytest.mark.parametrize("variant", [
        "Online Business Models, Digital-Ads, and User Welfare",
        "Online Business Models – Digital Ads, and User Welfare",
        "Online Business Models — Digital Ads and User Welfare",
        "Online Business Models/Digital Ads, and User Welfare",
    ])
    def test_punctuation_added_to_the_title(self, variant):
        """A hyphen, dash or slash added to the title is not a new entry."""
        from backend.pipeline.extraction import _unchanged_entry_check
        old = self._page(self._entries())
        new = self._page(self._entries(
            target=f"Industrial Organization, Political Economy {variant} {self.JPE} {self.BYLINE} October 2025"))
        pubs = self._pubs(target_title=variant)
        assert _unchanged_entry_check(old, new, pubs)(variant) is True

    def test_apostrophe_variants(self):
        from backend.pipeline.extraction import _unchanged_entry_check
        straight, curly = "Users' Welfare and Digital Ads", "Users’ Welfare and Digital Ads"
        old = self._page(self._entries(target=f"Industrial Organization {straight} {self.JPE} {self.BYLINE}"))
        new = self._page(self._entries(target=f"Industrial Organization {curly} {self.JPE} {self.BYLINE}"))
        assert _unchanged_entry_check(old, new, [self.PREV, curly, self.NEXT])(curly) is True

    def test_next_entry_field_tags_edited(self):
        """MIT layout: the next entry's field tags sit between this entry's date and the next title."""
        from backend.pipeline.extraction import _unchanged_entry_check
        old = self._page(self._entries())
        new = self._page(self._entries()).replace(
            "Labor Economics, Organizational Economics", "Labor Economics, Political Economy", 1)
        assert _unchanged_entry_check(old, new, self._pubs())(self.TITLE) is True

    def test_next_entry_field_tags_edited_without_a_year(self):
        """No year on the entry: its authors still end it."""
        from backend.pipeline.extraction import _unchanged_entry_check
        pubs = self._pubs()
        pubs[1] = dict(pubs[1], year=None)
        target = f"Industrial Organization {self.TITLE} {self.JPE} {self.BYLINE}"
        old = self._page(self._entries(target=target))
        new = self._page(self._entries(target=target)).replace(
            "Labor Economics, Organizational Economics", "Labor Economics, Political Economy", 1)
        assert _unchanged_entry_check(old, new, pubs)(self.TITLE) is True

    # Prefix layout: "Status: Title. Authors (year)."
    def _prefix_page(self, status, *, prev_year="2024", above=None):
        entries = [f"Forthcoming, Review of Economic Studies: {self.PREV}. Daron Acemoglu, Pascual Restrepo ({prev_year})."]
        if above:
            entries.append(above)
        entries.append(f"{status}: {self.TITLE}. {self.BYLINE} (2025).")
        entries.append(f"Working paper: {self.NEXT}. Daron Acemoglu (2025).")
        entries += [f"{prefix}: {title}. Jane Coauthor ({year})." for title, _s, _v, prefix, year in self.EXTRA]
        return self._page(entries)

    # More status-first entries: a page needs several gap votes to count as
    # putting statuses before titles.
    EXTRA = [
        ("Trade Wars and Firm Dynamics", "revise_and_resubmit", "Econometrica",
         "Revise and resubmit, Econometrica", "2024"),
        ("Banks and the Geography of Credit", "accepted", "Journal of Finance",
         "Forthcoming, Journal of Finance", "2023"),
        ("Labor Markets in the Long Run", "working_paper", None, "Working paper", "2022"),
    ]

    def _prefix_pubs(self):
        return self._pubs() + [{"title": t, "authors": ["Jane Coauthor"], "year": y, "status": st, "venue": v}
                               for t, st, v, _prefix, y in self.EXTRA]

    def test_status_before_the_title_changed(self):
        from backend.pipeline.extraction import _unchanged_entry_check
        old = self._prefix_page("Working paper")
        new = self._prefix_page("Forthcoming, Journal of Political Economy")
        assert _unchanged_entry_check(old, new, self._prefix_pubs())(self.TITLE) is False

    def test_status_before_the_title_rr(self):
        from backend.pipeline.extraction import _unchanged_entry_check
        old = self._prefix_page("Working paper")
        new = self._prefix_page("R&R at AER")
        assert _unchanged_entry_check(old, new, self._prefix_pubs())(self.TITLE) is False

    def test_prefix_layout_unchanged_entry_with_neighbour_edits(self):
        from backend.pipeline.extraction import _unchanged_entry_check
        status = "Forthcoming, Journal of Political Economy"
        old = self._prefix_page(status)
        pubs = self._prefix_pubs()
        assert _unchanged_entry_check(old, self._prefix_page(status, prev_year="2026"), pubs)(self.TITLE) is True
        added = "Working paper: Power and Progress in the Age of AI. Daron Acemoglu (2026)."
        pubs_added = pubs + [{"title": "Power and Progress in the Age of AI", "authors": ["Daron Acemoglu"],
                              "year": "2026", "status": "working_paper", "venue": None}]
        assert _unchanged_entry_check(old, self._prefix_page(status, above=added), pubs_added)(self.TITLE) is True

    def test_entry_moved_under_a_new_section_heading(self):
        """An entry moved from "Working papers" to "Publications" changed."""
        from backend.pipeline.extraction import _unchanged_entry_check
        entry = f"{self.TITLE} {self.BYLINE} 2025"
        others = [f"Growth Paper number {i} on trade Mimeo 2019" for i in range(10)]
        old = self._page(["Publications", *others[:5], "Working papers", entry, *others[5:]])
        new = self._page(["Publications", entry, *others[:5], "Working papers", *others[5:]])
        assert _unchanged_entry_check(old, new, self._pubs())(self.TITLE) is False

    def test_unchanged_entry_with_pubs(self):
        from backend.pipeline.extraction import _unchanged_entry_check
        old = self._page(self._entries())
        for new in (self._page(self._entries(), tail="A brand new study"),
                    self._page(self._entries(prev_date="January 2026"))):
            assert _unchanged_entry_check(old, new, self._pubs())(self.TITLE) is True

    def test_status_changed_with_pubs(self):
        from backend.pipeline.extraction import _unchanged_entry_check
        old = self._page(self._entries(
            target=f"Industrial Organization {self.TITLE} Working paper {self.BYLINE} October 2025"))
        new = self._page(self._entries())
        assert _unchanged_entry_check(old, new, self._pubs())(self.TITLE) is False

    def test_prefix_layout_next_entry_status_edited(self):
        """The next entry's "Working paper:" becoming "Forthcoming:" is its news, not this one's."""
        from backend.pipeline.extraction import _unchanged_entry_check
        status = "Forthcoming, Journal of Political Economy"
        old = self._prefix_page(status)
        new = old.replace(f"Working paper: {self.NEXT}", f"Forthcoming, Econometrica: {self.NEXT}", 1)
        assert new != old
        pubs = self._prefix_pubs()
        pubs[2] = dict(pubs[2], status="accepted", venue="Econometrica")
        assert _unchanged_entry_check(old, new, pubs)(self.TITLE) is True

    # Suffix-after-year layout: "Title. Authors (year). Status."
    def _suffix_page(self, status, next_status="Working paper"):
        return self._page([
            f"{self.PREV}. Daron Acemoglu, Pascual Restrepo (2025). Forthcoming, Review of Economic Studies.",
            f"{self.TITLE}. {self.BYLINE} (2025). {status}.",
            f"{self.NEXT}. Daron Acemoglu (2025). {next_status}.",
        ])

    def test_suffix_layout_status_after_the_year_changed(self):
        from backend.pipeline.extraction import _unchanged_entry_check
        old = self._suffix_page("Working paper")
        new = self._suffix_page("Forthcoming, Journal of Political Economy")
        assert _unchanged_entry_check(old, new, self._pubs())(self.TITLE) is False

    def test_suffix_layout_next_entry_status_changed(self):
        from backend.pipeline.extraction import _unchanged_entry_check
        status = "Forthcoming, Journal of Political Economy"
        old = self._suffix_page(status)
        new = self._suffix_page(status, next_status="Forthcoming, Econometrica")
        pubs = self._pubs()
        pubs[2] = dict(pubs[2], status="accepted", venue="Econometrica")
        assert _unchanged_entry_check(old, new, pubs)(self.TITLE) is True


class TestEntryCheckCostAndLayoutVote:
    """Follow-up review of #317: cost on large pages, and a stray gap vote."""

    def test_layout_vote_needs_three_votes_and_a_clear_majority(self):
        from backend.pipeline import extraction as e
        jpe = {"status": "accepted", "venue": "Journal of Political Economy", "authors": ["A Author"]}
        wp = {"status": "working_paper", "venue": None, "authors": ["B Author"]}

        def page(gaps):
            tokens, placed = [], []
            for gap in gaps:
                tokens += ["author"]
                start = len(tokens)
                tokens += ["some", "title", str(start)]
                placed.append((start, len(tokens), wp))
                tokens += e._entry_tokens(gap)
                placed.append((len(tokens), len(tokens) + 3, jpe))
            return tokens, placed

        def votes_before(n):  # gaps whose status words fit the next entry (JPE)
            return ["Forthcoming, Journal of Political Economy"] * n

        assert e._status_prefix_layout(*page(votes_before(1))) is False  # one stray gap
        assert e._status_prefix_layout(*page(votes_before(2))) is False
        assert e._status_prefix_layout(*page(votes_before(3))) is True

    def test_mit_page_with_a_stray_working_paper_entry_stays_suffix(self):
        """Review: one entry the extraction missed, saying "working paper",
        before a field tag that shares words with the JPE venue."""
        t = TestUnchangedEntryCheck()
        stray = "A stray working paper Mimeo"
        old = t._page(t._entries())
        new = t._page(t._entries()).replace(
            "Industrial Organization, Political Economy " + t.TITLE,
            stray + " Industrial Organization, Political Economy " + t.TITLE, 1)
        from backend.pipeline.extraction import _unchanged_entry_check
        # Suffix layout: the stray words before the title are not this entry's.
        assert _unchanged_entry_check(old, new, t._pubs())(t.TITLE) is True

    def test_diff_runs_on_the_differing_middle_only(self):
        from backend.pipeline.extraction import _changed_ranges
        old = [f"w{i}" for i in range(1000)]
        new = old[:500] + ["new", "paper"] + old[500:]
        assert _changed_ranges(old, new) == [(500, 500, 500, 502)]
        assert _changed_ranges(old, list(old)) == []

    def test_oversized_diff_compares_the_entry_in_place(self, monkeypatch):
        """Without a page diff, the entry's own words decide; neighbours stay outside."""
        from backend.pipeline import extraction as e
        t = TestUnchangedEntryCheck()
        changed_old = t._page(t._entries(
            target=f"Industrial Organization {t.TITLE} Working paper {t.BYLINE} October 2025"))
        new = "Top edit " + t._page(t._entries()) + " bottom edit"
        monkeypatch.setattr(e, "_DIFF_MAX_TOKENS", 100)
        assert e._changed_ranges(e._entry_tokens(changed_old), e._entry_tokens(new)) is None
        assert e._unchanged_entry_check(changed_old, new, t._pubs())(t.TITLE) is False
        unchanged_old = t._page(t._entries(prev_date="January 2026"))
        assert e._unchanged_entry_check(unchanged_old, new, t._pubs())(t.TITLE) is True
        renamed = new.replace(t.NEXT, "The " + t.NEXT, 1)
        assert e._unchanged_entry_check(unchanged_old, renamed, t._pubs(next_title="The " + t.NEXT))(t.TITLE) is True

    @staticmethod
    def _big_page(entry_status=None, footer="Last updated 1 November 2026", far_edit=False):
        """~100k words: 500 entries "Field, Title Working paper Authors 2024 abstract", a footer."""
        abstract = " ".join(f"word{k % 97} theme{k % 13}" for k in range(90))
        entries, pubs = [], []
        for i in range(500):
            title = f"Paper {i} on Topic {i * 7 % 101} and Markets {i % 17}"
            status = (entry_status or {}).get(i, "Working paper")
            year = "2025" if far_edit and i in (120, 400) else "2024"
            entries.append(f"Field {i % 9} {title} {status} Author{i} Coauthor {year} {abstract}")
            pubs.append({"title": title, "authors": [f"A Author{i}", "B Coauthor"], "year": year,
                         "status": "accepted" if status != "Working paper" else "working_paper",
                         "venue": "Econometrica" if status != "Working paper" else None})
        return " ".join(entries) + " " + footer, pubs

    def test_large_page_footer_date_and_far_edits(self):
        """Review of #318: a change near the top, a "last updated" footer and edits
        far down make the differing middle too long to diff; the change at
        entry 3 is still news, and its unchanged neighbours are not."""
        from backend.pipeline import extraction as e
        old, _ = self._big_page()
        new, pubs = self._big_page({3: "Forthcoming, Econometrica"}, footer="Last updated 2 December 2026",
                                   far_edit=True)
        assert len(new.split()) > 45_000
        assert e._changed_ranges(e._entry_tokens(old), e._entry_tokens(new)) is None
        check = e._unchanged_entry_check(old, new, pubs)
        assert check(pubs[3]["title"]) is False
        assert check(pubs[2]["title"]) is True
        assert check(pubs[4]["title"]) is True

    def test_large_page_cost_per_advanced_paper(self, monkeypatch):
        """600 entries, ~100k words, 120 advanced papers: the title index and
        the bounded diff keep this to seconds, not a minute (review: 58 s).
        Every entry counts as read before, so each call takes the full path."""
        import time
        from backend.pipeline import extraction
        from backend.pipeline.extraction import _unchanged_entry_check
        monkeypatch.setattr(extraction, "CONTENT_MAX_CHARS", 10_000_000)
        abstract = " ".join(f"word{k % 97} theme{k % 13}" for k in range(80))
        entries, pubs = [], []
        for i in range(600):
            title = f"Paper {i} on Topic {i * 7 % 101} and Markets {i % 17}"
            entries.append(f"Field {i % 9} {title} Working paper Author{i} Coauthor 2024 {abstract}")
            pubs.append({"title": title, "authors": [f"A Author{i}", "B Coauthor"], "year": "2024",
                         "status": "working_paper", "venue": None})
        old = " ".join(entries)
        assert len(old.split()) > 100_000
        new = old.replace(f"{pubs[300]['title']} Working paper", f"{pubs[300]['title']} Forthcoming, Econometrica", 1)
        t0 = time.time()
        check = _unchanged_entry_check(old, new, pubs)
        results = [check(p["title"]) for p in pubs[240:360]]
        elapsed = time.time() - t0
        assert results[60] is False and results.count(False) == 1
        assert elapsed < 10, elapsed


class TestPrefixLayoutProbe:
    """Review of #318: 12 "Working paper: Title. Authors (year)." entries, one
    changed. Gaps between two working papers fit both alike and do not vote;
    the list's first title (status just before it) does."""

    TITLES = [f"Essay {k} on Trade Credit and Firm Growth Number {k}" for k in range(12)]

    def _page(self, changed: int | None):
        entries = []
        for k, title in enumerate(self.TITLES):
            status = "Forthcoming, Journal of Political Economy" if k == changed else "Working paper"
            entries.append(f"{status}: {title}. Jane Author{k}, John Coauthor (2024).")
        filler = " ".join(f"Growth Paper number {i} on trade and labor markets Mimeo 2019" for i in range(500))
        return " ".join(entries) + " " + filler

    def _pubs(self, changed: int | None):
        return [{"title": t, "authors": [f"Jane Author{k}", "John Coauthor"], "year": "2024",
                 "status": "accepted" if k == changed else "working_paper",
                 "venue": "Journal of Political Economy" if k == changed else None}
                for k, t in enumerate(self.TITLES)]

    def test_own_prefix_status_change_is_news(self):
        from backend.pipeline.extraction import _unchanged_entry_check
        check = _unchanged_entry_check(self._page(None), self._page(5), self._pubs(5))
        assert check(self.TITLES[5]) is False

    def test_next_entry_prefix_change_is_not_this_entrys(self):
        from backend.pipeline.extraction import _unchanged_entry_check
        check = _unchanged_entry_check(self._page(None), self._page(6), self._pubs(6))
        assert check(self.TITLES[5]) is True
        assert check(self.TITLES[6]) is False
