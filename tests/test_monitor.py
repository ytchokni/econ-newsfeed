"""Tests for the pure decision logic in scripts/monitor.py."""
import json
import subprocess
import os
from datetime import datetime, timedelta, timezone

import pytest

from scripts import monitor

HEALTHY = {
    "scrape_age_h": 3, "stuck_scrapes": 0, "pending": 400,
    "extracted_6h": 300, "feed_recent": 250, "enrich_age_h": 12,
    "snapshot_guard": 1, "never_extracted": 350, "oldest_changed_h": 10, "stale_changed": 0,
    "scrape_completed_h": 20,
}


def _failing(results):
    return [r["name"] for r in results if not r["ok"]]


class TestEvaluatePipeline:
    def test_healthy_pipeline_passes_every_check(self):
        assert _failing(monitor.evaluate_pipeline(HEALTHY)) == []

    def test_billing_outage_trickle_counts_as_stalled(self):
        """2026-11 outage: 14,659 pages waiting while ~15 completed per 6h."""
        stats = {**HEALTHY, "pending": 14659, "extracted_6h": 15}
        assert _failing(monitor.evaluate_pipeline(stats)) == ["extraction_throughput"]

    def test_large_backlog_that_is_draining_is_healthy(self):
        stats = {**HEALTHY, "pending": 14659, "extracted_6h": 360}
        assert _failing(monitor.evaluate_pipeline(stats)) == []

    def test_a_few_permanently_failing_pages_do_not_alert(self):
        stats = {**HEALTHY, "oldest_changed_h": 400, "stale_changed": 3}
        assert _failing(monitor.evaluate_pipeline(stats)) == []

    def test_no_changed_page_waiting_is_healthy(self):
        stats = {**HEALTHY, "oldest_changed_h": None}
        assert _failing(monitor.evaluate_pipeline(stats)) == []

    def test_throughput_detail_reports_clear_time(self):
        stats = {**HEALTHY, "pending": 12000, "extracted_6h": 600}
        detail = next(r for r in monitor.evaluate_pipeline(stats)
                      if r["name"] == "extraction_throughput")["detail"]
        assert "350 never extracted" in detail and "clears in ~5.0 days" in detail

    def test_small_leftover_queue_does_not_alert(self):
        """A few hundred permanently failing pages are not an outage."""
        stats = {**HEALTHY, "pending": 280, "extracted_6h": 0}
        assert _failing(monitor.evaluate_pipeline(stats)) == []

    @pytest.mark.parametrize("override, expected", [
        ({"scrape_age_h": 37}, "scrape_recent"),
        ({"scrape_age_h": None}, "scrape_recent"),
        ({"stuck_scrapes": 1}, "scrape_not_stuck"),
        # 2026-11-27: deploys kept restarting the scrape; passes started, none finished.
        ({"scrape_completed_h": 37}, "scrape_completed"),
        ({"scrape_completed_h": None}, "scrape_completed"),
        ({"feed_recent": 0}, "feed_fresh"),
        ({"enrich_age_h": 49}, "enrichment_active"),
        ({"enrich_age_h": None}, "enrichment_active"),
        ({"snapshot_guard": 0}, "snapshot_guard_trigger"),
        ({"stale_changed": 21, "oldest_changed_h": 80}, "extraction_backlog_age"),
    ])
    def test_each_stage_alerts_on_its_own(self, override, expected):
        assert _failing(monitor.evaluate_pipeline({**HEALTHY, **override})) == [expected]


class TestSnapshotGuardName:
    def test_monitor_checks_the_trigger_the_schema_installs(self):
        """#282 looked for the pre-#244 name, so the check failed from 27 Nov
        2026 while the guard was in place."""
        from backend.database.schema import SNAPSHOT_GUARD_TRIGGER
        assert monitor.SNAPSHOT_GUARD_TRIGGER == SNAPSHOT_GUARD_TRIGGER
        assert f"TRIGGER_NAME = '{SNAPSHOT_GUARD_TRIGGER}'" in monitor.PIPELINE_SQL


def _volume(recent, baseline):
    """{days_ago: count}: `recent` per day for the window, `baseline` per day before."""
    counts = {d: recent for d in range(monitor.FEED_VOLUME_RECENT_DAYS)}
    counts.update({d: baseline for d in range(
        monitor.FEED_VOLUME_RECENT_DAYS,
        monitor.FEED_VOLUME_RECENT_DAYS + monitor.FEED_VOLUME_BASELINE_DAYS)})
    return counts


class TestFeedVolume:
    def test_parse_rows(self):
        assert monitor.parse_feed_volume("0\t31\n1\t7\n5\t120\n") == {0: 31, 1: 7, 5: 120}

    def test_normal_volume_passes(self):
        assert monitor.evaluate_feed_volume(_volume(90, 100))["ok"]

    def test_trickle_fails(self):
        result = monitor.evaluate_feed_volume(_volume(10, 100))
        assert not result["ok"]
        assert "10 feed events a day" in result["detail"] and "usual 100" in result["detail"]

    def test_3_dec_2026_trickle_fails_despite_earlier_outages(self):
        """The 7-day median (29) would have passed; this does not."""
        result = monitor.evaluate_feed_volume(dict(enumerate(_PROD_DAILY_NEWEST_FIRST)))
        assert not result["ok"]

    def test_replay_of_production_counts(self):
        """Every day with 30 days of history: normal days pass, and the
        trickle of 29 Nov-3 Dec 2026 (days 0-4 back from 3 Dec) fails."""
        failing = []
        for start in range(len(_PROD_DAILY_NEWEST_FIRST) - 29):
            window = _PROD_DAILY_NEWEST_FIRST[start:start + 30]
            if not monitor.evaluate_feed_volume(dict(enumerate(window)))["ok"]:
                failing.append(start)
        assert failing == [0, 1, 2, 3, 4]

    def test_quiet_weekend_dip_passes(self):
        """45 a day after a usual ~120 (22-23 Nov 2026) is not an outage."""
        assert monitor.evaluate_feed_volume(_volume(45, 120))["ok"]

    def test_missing_days_count_as_zero(self):
        counts = {d: 100 for d in range(2, 30)}
        assert not monitor.evaluate_feed_volume(counts)["ok"]

    def test_long_trickle_cannot_become_its_own_baseline(self):
        """8 a day for over three weeks: the usual is 8, the floor still alerts."""
        assert not monitor.evaluate_feed_volume(_volume(8, 8))["ok"]
        assert monitor.evaluate_feed_volume(_volume(monitor.FEED_VOLUME_MIN_PER_DAY, 8))["ok"]

    def test_long_burst_cannot_raise_the_bar(self):
        """8 days at 350 and 20 at 100: the quartile is 350, the median cap 200."""
        counts = _volume(60, 100)
        counts.update({d: 350 for d in range(2, 10)})
        assert monitor.evaluate_feed_volume(counts)["ok"]
        counts.update({0: 40, 1: 40})
        assert not monitor.evaluate_feed_volume(counts)["ok"]


# feed_events per day by recorded_at on production, 3 Dec 2026 back to 20 Oct.
_PROD_DAILY_NEWEST_FIRST = [
    31, 7, 0, 5, 7, 14, 131, 66, 169, 29, 69, 21, 121, 113, 123, 228, 342, 180, 10, 2,
    2, 7, 1, 1, 0, 1, 0, 56, 170, 85, 142, 59, 73, 49, 113, 85, 114, 87, 20, 81,
    63, 114, 99, 92, 81,
]


class TestDefaultView:
    NOW = datetime(2026, 12, 3, 14, 0, tzinfo=timezone.utc)

    def test_recent_item_passes(self):
        assert monitor.evaluate_default_view("2026-12-02T10:00:00Z", now=self.NOW)["ok"]

    def test_stale_item_fails(self):
        """3 Dec 2026: the homepage's newest item was from 29 Nov."""
        result = monitor.evaluate_default_view("2026-11-29T01:28:43Z", now=self.NOW)
        assert not result["ok"] and "109h old" in result["detail"]

    @pytest.mark.parametrize("value", [None, "", "not a date"])
    def test_missing_or_unreadable_date_fails(self, value):
        assert not monitor.evaluate_default_view(value, now=self.NOW)["ok"]

    def test_check_reads_the_default_view_through_the_frontend(self, monkeypatch):
        """The site's answer has no event dates: the check takes the event id
        from the public default view and the event's time from the database."""
        seen, asked = [], []

        def fake_get(url, attempts=3, pause=10.0):
            seen.append(url)
            return 200, json.dumps({"items": [{"event_id": 4711}]}).encode()

        monkeypatch.setattr(monitor, "http_get", fake_get)
        monkeypatch.setattr(monitor, "event_time",
                            lambda event_id: asked.append(event_id) or "2026-11-29T01:28:43Z")
        result = monitor.default_view_check()
        assert result["name"] == "homepage_default_view" and not result["ok"]
        assert seen == [monitor.FRONTEND_URL + monitor.DEFAULT_VIEW_QUERY]
        assert asked == [4711]
        assert "preset=repec_top50" in seen[0] and "event_type=status_change" in seen[0]

    def test_event_time_queries_the_database(self, monkeypatch):
        calls = []

        def fake_run(cmd, stdin=None, **kw):
            calls.append((cmd, stdin))
            return subprocess.CompletedProcess(cmd, 0, "2026-12-02T10:00:00Z\n", "")

        monkeypatch.setattr(monitor, "run", fake_run)
        assert monitor.event_time(4711) == "2026-12-02T10:00:00Z"
        cmd, sql = calls[0]
        assert monitor.DB_CONTAINER in cmd and "WHERE id = 4711" in sql

    def test_item_without_event_id_fails(self, monkeypatch):
        monkeypatch.setattr(monitor, "http_get",
                            lambda url, **kw: (200, json.dumps({"items": [{"id": 1}]}).encode()))
        assert not monitor.default_view_check()["ok"]

    def test_empty_view_fails(self, monkeypatch):
        monkeypatch.setattr(monitor, "http_get",
                            lambda url, **kw: (200, json.dumps({"items": []}).encode()))
        assert not monitor.default_view_check()["ok"]

    def test_database_error_fails(self, monkeypatch):
        monkeypatch.setattr(monitor, "http_get",
                            lambda url, **kw: (200, json.dumps({"items": [{"event_id": 1}]}).encode()))
        monkeypatch.setattr(monitor, "run",
                            lambda cmd, stdin=None, **kw: subprocess.CompletedProcess(cmd, 1, "", "err"))
        result = monitor.default_view_check()
        assert not result["ok"] and "could not read event 1" in result["detail"]

    def test_runs_on_the_server_not_the_runner(self, monkeypatch):
        monkeypatch.setattr(monitor, "http_get", lambda url, **kw: (200, b'{"items": []}'))
        monkeypatch.setattr(monitor, "tls_check", lambda url=None, name="tls_certificate", **kw:
                            {"name": name, "ok": True})
        assert "homepage_default_view" not in [r["name"] for r in monitor.external_checks()]

    def test_http_failure_fails(self, monkeypatch):
        monkeypatch.setattr(monitor, "http_get", lambda url, **kw: (None, b""))
        assert not monitor.default_view_check()["ok"]


class TestParsePipelineRow:
    def test_parses_integers_and_nulls(self):
        row = monitor.parse_pipeline_row("3\t0\t14658\t17\t29\tNULL\t1\t11594\tNULL\t0\t26\n")
        assert row == {
            "scrape_age_h": 3, "stuck_scrapes": 0, "pending": 14658,
            "extracted_6h": 17, "feed_recent": 29, "enrich_age_h": None,
            "snapshot_guard": 1, "never_extracted": 11594, "oldest_changed_h": None,
            "stale_changed": 0, "scrape_completed_h": 26,
        }

    def test_rejects_unexpected_shape(self):
        with pytest.raises(ValueError):
            monitor.parse_pipeline_row("3\t0\n")


class TestLlmAccountErrors:
    def test_counts_only_billing_and_credential_rejections(self):
        base = 'httpx INFO HTTP Request: POST https://x/v1beta/openai/chat/completions "HTTP/1.1 '
        log = "\n".join([
            base + '402 Payment Required"',
            base + '403 Forbidden"',
            base + '401 Unauthorized"',
            base + '429 Too Many Requests"',
            base + '200 OK"',
            base + '503 Service Unavailable"',
        ])
        assert monitor.count_account_errors(log) == 3


class TestApiTraffic:
    LINES = [
        "2026-11-27 10:00:00 backend.api WARNING rate_limited ip=203.0.113.9 tier=visitor path=/api/researchers/1 limit=60 per 1 minute retry_after=12",
        "2026-11-27 10:00:01 backend.api WARNING rate_limited ip=203.0.113.9 tier=visitor path=/api/researchers/2 limit=60 per 1 minute retry_after=11",
        "2026-11-27 10:00:02 backend.api WARNING rate_limited ip=198.51.100.4 tier=direct path=/api/publications limit=20 per 1 minute retry_after=30",
        "2026-11-27 10:00:03 backend.api_protection INFO api_blocked reason=user_agent ip=198.51.100.4 path=/api/publications ua='curl/8'",
        "2026-11-27 10:00:04 backend.api_protection WARNING internal_key_invalid ip=76.76.21.21 path=/api/publications: request carried a wrong X-Internal-Api-Key",
        'INFO:     172.18.0.1:5000 - "GET /api/publications?page=1 HTTP/1.1" 200 OK',
        'INFO:     172.18.0.1:5001 - "GET /api/health HTTP/1.1" 200 OK',
    ]

    def test_summarize(self):
        stats = monitor.summarize_api_traffic(self.LINES)
        assert stats["rate_limited"] == 3
        assert stats["by_ip"] == {"203.0.113.9": 2, "198.51.100.4": 1}
        assert stats["blocked"] == 1
        assert stats["invalid_key"] == 1
        assert stats["requests"] == 2

    def test_quiet_day_passes_and_names_top_ip(self):
        result = monitor.evaluate_api_traffic(monitor.summarize_api_traffic(self.LINES))
        assert result["ok"]
        assert "203.0.113.9 x2" in result["detail"]

    def test_request_count_shown_only_when_the_log_has_request_lines(self):
        assert "2 API GETs in 24h" in monitor.evaluate_api_traffic(
            monitor.summarize_api_traffic(self.LINES))["detail"]
        # Production: gunicorn writes no access log, so there are no request
        # lines and "0 API GETs" read like an outage (11 Dec 2026).
        no_access_log = [line for line in self.LINES if '"GET /api/' not in line]
        detail = monitor.evaluate_api_traffic(monitor.summarize_api_traffic(no_access_log))["detail"]
        assert "API GETs" not in detail
        assert detail.endswith("1 wrong-internal-key warnings")

    def test_429_flood_fails(self):
        lines = ["rate_limited ip=203.0.113.9 tier=visitor"] * monitor.API_RATE_LIMITED_PER_DAY
        assert not monitor.evaluate_api_traffic(monitor.summarize_api_traffic(lines))["ok"]

    def test_email_login_circuit_open_fails(self):
        lines = self.LINES + [
            "2026-11-27 10:05:00 backend.email_login ERROR email_login_circuit_open failures=104 "
            "limit=100 window=1h: email sign-in paused (possible code guessing)",
        ]
        stats = monitor.summarize_api_traffic(lines)
        assert stats["email_login_paused"] == 1
        result = monitor.evaluate_api_traffic(stats)
        assert not result["ok"]
        assert "email sign-in paused 1x" in result["detail"]

    def test_pool_exhaustion_is_counted_and_a_flood_fails(self):
        lines = [
            "2026-11-27 10:06:00 backend.email_login WARNING Email login: database connection pool exhausted",
            "mysql.connector.errors.PoolError: Failed getting connection; pool exhausted",
        ]
        stats = monitor.summarize_api_traffic(self.LINES + lines)
        assert stats["pool_exhausted"] == 2
        result = monitor.evaluate_api_traffic(stats)
        assert result["ok"]  # an occasional burst is tolerated
        assert "2 requests found the DB connection pool exhausted" in result["detail"]
        flood = lines * monitor.API_POOL_EXHAUSTED_PER_DAY
        assert not monitor.evaluate_api_traffic(monitor.summarize_api_traffic(flood))["ok"]

    def test_wrong_frontend_key_fails(self):
        lines = ["internal_key_invalid ip=76.76.21.21"] * monitor.API_INVALID_KEY_WARNINGS
        assert not monitor.evaluate_api_traffic(monitor.summarize_api_traffic(lines))["ok"]


class TestBackupCheck:
    NOW = 1_800_000_000.0

    def _dump(self, tmp_path, age_hours, size=monitor.BACKUP_MIN_BYTES, ext="gz"):
        path = tmp_path / f"econ_newsfeed_20261116_030001.sql.{ext}"
        with open(path, "wb") as f:
            f.truncate(size)  # sparse: no real disk use
        mtime = self.NOW - age_hours * 3600
        os.utime(path, (mtime, mtime))
        return path

    def test_recent_full_size_backup_passes(self, tmp_path):
        self._dump(tmp_path, age_hours=10)
        assert monitor.backup_check(tmp_path, now=self.NOW)["ok"]

    def test_zstd_backup_counts(self, tmp_path):
        self._dump(tmp_path, age_hours=40)
        self._dump(tmp_path, age_hours=10, ext="zst")
        assert monitor.backup_check(tmp_path, now=self.NOW)["ok"]

    def test_missing_backup_fails(self, tmp_path):
        assert not monitor.backup_check(tmp_path, now=self.NOW)["ok"]

    def test_stale_backup_fails(self, tmp_path):
        self._dump(tmp_path, age_hours=31)
        result = monitor.backup_check(tmp_path, now=self.NOW)
        assert not result["ok"] and "31h old" in result["detail"]

    def test_truncated_backup_fails(self, tmp_path):
        self._dump(tmp_path, age_hours=1, size=1024)
        assert not monitor.backup_check(tmp_path, now=self.NOW)["ok"]

    def test_error_in_latest_run_fails(self, tmp_path):
        self._dump(tmp_path, age_hours=20)
        (tmp_path / "backup.log").write_text(
            "2026-11-15T03:00:01Z Starting backup\nBackup created\n"
            "2026-11-16T03:00:01Z Starting backup\nERROR: not enough free space, skipping\n"
        )
        result = monitor.backup_check(tmp_path, now=self.NOW)
        assert not result["ok"] and "not enough free space" in result["detail"]

    def test_stale_backup_says_why_the_last_run_was_skipped(self, tmp_path):
        self._dump(tmp_path, age_hours=250)
        (tmp_path / "backup.log").write_text(
            "2026-12-26T03:00:01Z Starting backup\nERROR: only 6654MB free in /backups\n"
        )
        detail = monitor.backup_check(tmp_path, now=self.NOW)["detail"]
        assert "250h old" in detail and "only 6654MB free" in detail

    def test_error_from_an_earlier_run_is_ignored(self, tmp_path):
        self._dump(tmp_path, age_hours=2)
        (tmp_path / "backup.log").write_text(
            "2026-11-15T03:00:01Z Starting backup\nERROR: not enough free space, skipping\n"
            "2026-11-16T03:00:01Z Starting backup\nBackup created\n"
        )
        assert monitor.backup_check(tmp_path, now=self.NOW)["ok"]


class TestLoadResults:
    def test_merges_result_files(self, tmp_path):
        a, b = tmp_path / "external.json", tmp_path / "host.json"
        a.write_text(json.dumps([monitor.check("frontend", True, "ok")]))
        b.write_text(json.dumps([monitor.check("backup", False, "stale")]))
        assert [r["name"] for r in monitor.load_results([str(a), str(b)])] == ["frontend", "backup"]

    @pytest.mark.parametrize("content", [None, "", "ssh: connect to host timed out", "[]"])
    def test_unreadable_host_results_mean_the_server_is_unreachable(self, tmp_path, content):
        path = tmp_path / "host.json"
        if content is not None:
            path.write_text(content)
        results = monitor.load_results([str(path)])
        assert _failing(results) == ["server_reachable"]


class TestAlertIssue:
    NOW = datetime(2026, 11, 17, 7, 17, tzinfo=timezone.utc)

    def _issue(self, *failing, stage="alerted", asked_hours_ago=None, alerted_hours_ago=23.5):
        def ago(hours):
            return None if hours is None else (self.NOW - timedelta(hours=hours)).isoformat()
        state = {"failing": list(failing), "stage": stage, "asked_at": ago(asked_hours_ago),
                 "alerted_at": ago(alerted_hours_ago)}
        return {"number": 7, "body": f"text\n<!-- monitor-state: {json.dumps(state)} -->"}

    def _plan(self, failing, issue, can_ask=True):
        return monitor.plan_issue_action(failing, issue, can_ask, self.NOW)

    def test_no_failures_and_no_issue_does_nothing(self):
        assert self._plan([], None) == "none"

    def test_new_failure_asks_claude_before_alerting(self):
        assert self._plan(["backup"], None) == "ask_claude"

    def test_new_failure_alerts_directly_when_claude_cannot_be_asked(self):
        assert self._plan(["backup"], None, can_ask=False) == "open"

    def test_same_day_rerun_gives_claude_time(self):
        issue = self._issue("backup", stage="claude", asked_hours_ago=3)
        assert self._plan(["backup"], issue) == "none"

    def test_still_failing_next_day_alerts_the_owner(self):
        issue = self._issue("backup", stage="claude", asked_hours_ago=23.5)
        assert self._plan(["backup"], issue) == "escalate"

    def test_unreadable_ask_time_alerts_rather_than_waits(self):
        issue = self._issue("backup", stage="claude")
        assert self._plan(["backup"], issue) == "escalate"

    def test_fixed_by_next_day_closes_without_alerting(self):
        issue = self._issue("backup", stage="claude", asked_hours_ago=24)
        assert self._plan([], issue) == "close"

    @pytest.mark.parametrize("hours", [23.5, 49])
    def test_same_failures_stay_quiet_for_the_next_two_runs(self, hours):
        issue = self._issue("disk_space", "backup", alerted_hours_ago=hours)
        assert self._plan(["backup", "disk_space"], issue) == "none"

    def test_same_failures_remind_the_owner_on_the_third_day(self):
        """17-26 Dec 2026: backups were skipped every night after a single alert."""
        assert self._plan(["backup"], self._issue("backup", alerted_hours_ago=70)) == "remind"

    def test_reminder_is_not_put_off_by_another_check_recovering(self):
        issue = self._issue("backup", "llm_provider", alerted_hours_ago=70)
        assert self._plan(["backup"], issue) == "remind"

    def test_issue_opened_before_alert_times_were_recorded_reminds(self):
        assert self._plan(["backup"], self._issue("backup", alerted_hours_ago=None)) == "remind"

    def test_recovered_checks_update_an_alerted_issue_quietly(self):
        assert self._plan(["backup"], self._issue("backup", "llm_provider")) == "update"

    def test_new_failure_on_an_alerted_issue_asks_claude_again(self):
        """28 Nov - 2 Dec 2026: extraction_throughput and the API's pool
        exhaustion only got a quiet note on an issue open for another check."""
        issue = self._issue("snapshot_guard_trigger")
        failing = ["snapshot_guard_trigger", "extraction_throughput", "api_ready"]
        assert self._plan(failing, issue) == "reask"
        assert monitor.new_failures(failing, monitor.read_state(issue["body"])) == [
            "extraction_throughput", "api_ready"]

    def test_new_failure_on_an_alerted_issue_alerts_the_owner_without_claude(self):
        issue = self._issue("snapshot_guard_trigger")
        assert self._plan(["snapshot_guard_trigger", "extraction_throughput"], issue,
                          can_ask=False) == "alert_new"

    def test_reasked_issue_escalates_the_next_day(self):
        issue = self._issue("snapshot_guard_trigger", "extraction_throughput",
                            stage="claude", asked_hours_ago=24)
        assert self._plan(["snapshot_guard_trigger", "extraction_throughput"], issue) == "escalate"

    def test_recovery_closes_the_issue(self):
        assert self._plan([], self._issue("backup")) == "close"

    def _results(self):
        return [
            monitor.check("backup", False, "newest backup is 31h old"),
            monitor.check("frontend", True, "ok"),
        ]

    def test_claude_stage_body_does_not_mention_anyone(self):
        """No owner mention means no alert email; no @claude means the ask is the comment."""
        body = monitor.issue_body(self._results(), self.NOW, "https://example.invalid/run/1",
                                  "claude", asked_at=self.NOW.isoformat())
        assert "@" not in body
        assert "| `backup` | newest backup is 31h old |" in body
        assert "Passing: frontend" in body
        assert monitor.read_state(body) == {
            "failing": ["backup"], "stage": "claude", "asked_at": self.NOW.isoformat(),
            "alerted_at": None,
        }

    def test_direct_alert_body_mentions_the_owner(self):
        body = monitor.issue_body(self._results(), self.NOW, "", "alerted", notify="octocat")
        assert body.startswith("@octocat Production monitoring found 1 failing check(s)")
        assert monitor.read_state(body)["stage"] == "alerted"

    def test_request_addresses_claude(self):
        assert monitor.CLAUDE_REQUEST.startswith("@claude ")

    def test_title_truncates_long_lists(self):
        title = monitor.issue_title(["a", "b", "c", "d", "e"])
        assert title == "Production alert: a, b, c (+2 more)"


class TestReportFlow:
    """Which GitHub calls a run makes, and with which token."""

    def _run(self, tmp_path, monkeypatch, *, failing, open_issue=None, ask_token="pat",
             reject_ask=False):
        results = [monitor.check("backup", not failing, "detail"), monitor.check("frontend", True, "ok")]
        path = tmp_path / "host.json"
        path.write_text(json.dumps(results))
        calls = []

        def fake_gh(*args, token=None):
            calls.append((args[:2], token, args))
            if args[:2] == ("issue", "list"):
                return json.dumps([open_issue] if open_issue else [])
            if args[:2] == ("issue", "create"):
                return "https://github.com/o/r/issues/12\n"
            if args[:2] == ("issue", "comment") and token and reject_ask:
                raise RuntimeError("gh issue comment failed: Bad credentials")
            return ""

        monkeypatch.setattr(monitor, "gh", fake_gh)
        monkeypatch.setenv("MONITOR_ASK_TOKEN", ask_token)
        monkeypatch.setenv("MONITOR_NOTIFY", "octocat")
        assert monitor.report([str(path)], dry_run=False) == 0
        return [c for c in calls if c[0] not in (("label", "create"), ("issue", "list"))]

    @staticmethod
    def _body(call):
        return call[2][call[2].index("--body") + 1]

    def test_new_failure_opens_quietly_then_asks_claude_as_the_user(self, tmp_path, monkeypatch):
        create, comment = self._run(tmp_path, monkeypatch, failing=True)
        assert create[0] == ("issue", "create") and create[1] is None
        assert "@" not in self._body(create)
        assert comment[0] == ("issue", "comment") and comment[1] == "pat"
        assert comment[2][2] == "12"
        assert self._body(comment) == monitor.CLAUDE_REQUEST

    def test_rejected_token_falls_back_to_alerting_the_owner(self, tmp_path, monkeypatch):
        calls = self._run(tmp_path, monkeypatch, failing=True, reject_ask=True)
        alert = calls[-1]
        assert alert[0] == ("issue", "comment") and alert[1] is None
        assert self._body(alert).startswith("@octocat ")
        assert "@claude" not in self._body(alert)

    def test_without_a_token_the_owner_is_alerted_in_the_new_issue(self, tmp_path, monkeypatch):
        (create,) = self._run(tmp_path, monkeypatch, failing=True, ask_token="")
        assert create[1] is None and self._body(create).startswith("@octocat ")

    def test_escalation_mentions_the_owner_from_the_bot_and_not_claude(self, tmp_path, monkeypatch):
        state = {"failing": ["backup"], "stage": "claude", "asked_at": "2020-01-01T00:00:00+00:00"}
        issue = {"number": 7, "body": f"<!-- monitor-state: {json.dumps(state)} -->"}
        edit, comment = self._run(tmp_path, monkeypatch, failing=True, open_issue=issue)
        assert edit[0] == ("issue", "edit") and monitor.read_state(self._body(edit))["stage"] == "alerted"
        assert comment[1] is None, "a mention posted with the owner's own token sends no email"
        assert self._body(comment).startswith("@octocat ")
        assert "@claude" not in self._body(comment), "would start another Claude run"

    def test_new_failure_on_an_open_issue_asks_claude_as_the_user(self, tmp_path, monkeypatch):
        state = {"failing": ["snapshot_guard_trigger"], "stage": "alerted", "asked_at": None}
        issue = {"number": 7, "body": f"<!-- monitor-state: {json.dumps(state)} -->"}
        edit, comment = self._run(tmp_path, monkeypatch, failing=True, open_issue=issue)
        state = monitor.read_state(self._body(edit))
        assert state["stage"] == "claude" and state["asked_at"]
        assert comment[0] == ("issue", "comment") and comment[1] == "pat"
        assert self._body(comment).startswith(monitor.CLAUDE_REQUEST)
        assert "Newly failing" in self._body(comment) and "backup" in self._body(comment)

    def test_new_failure_without_a_token_alerts_the_owner(self, tmp_path, monkeypatch):
        state = {"failing": ["snapshot_guard_trigger"], "stage": "alerted", "asked_at": None}
        issue = {"number": 7, "body": f"<!-- monitor-state: {json.dumps(state)} -->"}
        edit, comment = self._run(tmp_path, monkeypatch, failing=True, open_issue=issue, ask_token="")
        assert comment[1] is None and self._body(comment).startswith("@octocat New failing checks")
        assert "backup" in self._body(comment)

    def _alerted_issue(self, *failing, alerted_at):
        state = {"failing": list(failing), "stage": "alerted", "asked_at": None, "alerted_at": alerted_at}
        return {"number": 7, "body": f"<!-- monitor-state: {json.dumps(state)} -->"}

    def test_reminder_mentions_the_owner_and_restarts_the_clock(self, tmp_path, monkeypatch):
        old = "2020-01-01T00:00:00+00:00"
        edit, comment = self._run(tmp_path, monkeypatch, failing=True,
                                  open_issue=self._alerted_issue("backup", alerted_at=old))
        assert monitor.hours_since(monitor.read_state(self._body(edit))["alerted_at"],
                                   datetime.now(timezone.utc)) < 1
        assert comment[1] is None, "a mention posted with the owner's own token sends no email"
        assert self._body(comment).startswith("@octocat Still failing")
        assert "`backup`: detail" in self._body(comment)
        assert "@claude" not in self._body(comment)

    def test_quiet_update_keeps_the_reminder_clock(self, tmp_path, monkeypatch):
        alerted = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        edit, comment = self._run(tmp_path, monkeypatch, failing=True,
                                  open_issue=self._alerted_issue("backup", "tls_certificate",
                                                                 alerted_at=alerted))
        assert monitor.read_state(self._body(edit))["alerted_at"] == alerted
        assert "@" not in self._body(comment)

    @pytest.mark.parametrize("token,stage", [("", "alerted"), ("pat", "claude")])
    def test_only_an_alert_starts_the_reminder_clock(self, tmp_path, monkeypatch, token, stage):
        create = self._run(tmp_path, monkeypatch, failing=True, ask_token=token)[0]
        state = monitor.read_state(self._body(create))
        assert state["stage"] == stage and bool(state["alerted_at"]) == (stage == "alerted")

    def test_recovery_closes_with_a_single_call(self, tmp_path, monkeypatch):
        issue = {"number": 7, "body": '<!-- monitor-state: {"failing": ["backup"], "stage": "alerted"} -->'}
        (close,) = self._run(tmp_path, monkeypatch, failing=False, open_issue=issue)
        assert close[2][:3] == ("issue", "close", "7")


class TestOptionalContainer:
    def test_skipped_until_the_service_exists(self, monkeypatch):
        class Result:
            def __init__(self, code, out=""):
                self.returncode, self.stdout = code, out
        monkeypatch.setattr(monitor, "run", lambda cmd, **kw: Result(1))
        assert monitor.optional_container_check(monitor.SCRAPER_CONTAINER) == []

    def test_checked_once_created(self, monkeypatch):
        class Result:
            def __init__(self, code, out=""):
                self.returncode, self.stdout = code, out
        monkeypatch.setattr(monitor, "run", lambda cmd, **kw: Result(0, "false\n"))
        [result] = monitor.optional_container_check(monitor.SCRAPER_CONTAINER)
        assert result["name"] == "container_scraper" and result["ok"] is False


class TestSelfHostedFrontend:
    """The frontend left Vercel for the Hetzner host behind Caddy (Dec 2026)."""

    def test_probes_the_canonical_host_and_the_apex(self, monkeypatch):
        seen = []

        def fake_get(url, attempts=3, pause=10.0):
            seen.append(url)
            return 200, json.dumps({"items": [{"event_id": 1}]}).encode()

        tls_hosts = []
        monkeypatch.setattr(monitor, "http_get", fake_get)
        monkeypatch.setattr(monitor, "tls_check",
                            lambda url=None, name="tls_certificate", **kw:
                            tls_hosts.append((url, name)) or {"name": name, "ok": True})
        names = [r["name"] for r in monitor.external_checks()]
        assert monitor.FRONTEND_URL == "https://www.econnewsfeed.org"
        assert "vercel" not in " ".join(seen)
        assert "https://econnewsfeed.org/" in seen and "frontend_apex" in names
        assert (monitor.FRONTEND_URL, "tls_certificate_frontend") in tls_hosts

    def test_tls_check_reports_under_its_own_name(self, monkeypatch):
        def refuse(*args, **kwargs):
            raise OSError("refused")
        monkeypatch.setattr(monitor.socket, "create_connection", refuse)
        result = monitor.tls_check(url="https://www.econnewsfeed.org", name="tls_certificate_frontend")
        assert result["name"] == "tls_certificate_frontend" and not result["ok"]
        assert "www.econnewsfeed.org" in result["detail"]

    def test_frontend_container_is_checked_once_created(self, monkeypatch):
        class Result:
            def __init__(self, code, out=""):
                self.returncode, self.stdout = code, out
        monkeypatch.setattr(monitor, "run", lambda cmd, **kw: Result(0, "true\n"))
        [result] = monitor.optional_container_check(monitor.FRONTEND_CONTAINER)
        assert result["name"] == "container_frontend"
