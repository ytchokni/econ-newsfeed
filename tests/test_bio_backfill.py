"""Paced backfill of missing bios (issue #258 follow-up)."""
import os

os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_USER", "test")
os.environ.setdefault("DB_PASSWORD", "test")
os.environ.setdefault("DB_NAME", "test_econ_newsfeed")
os.environ.setdefault("GOOGLE_API_KEY", "test-google-key")
os.environ.setdefault("SCRAPE_API_KEY", "test-key")
os.environ.setdefault("CONTENT_MAX_CHARS", "20000")

from unittest.mock import patch

import pytest

from backend.pipeline import bio_backfill
from backend.pipeline.description import DescriptionResult

BIO = "Jane Doe is a professor of economics at MIT who studies labor markets."


def _cand(rid, url_id=None):
    return {"researcher_id": rid, "url_id": url_id or rid * 10,
            "url": f"https://r{rid}.org", "content_hash": f"h{rid}", "n_pubs": 5}


@pytest.fixture
def env():
    """Patch DB access; yields the mocks and a results list for request_description."""
    results = []
    with patch.object(bio_backfill, "count_backfill_calls_since", return_value=0) as count, \
         patch.object(bio_backfill, "count_extraction_backlog", return_value=0) as backlog, \
         patch.object(bio_backfill, "get_last_llm_quota_limit", return_value=None) as quota, \
         patch.object(bio_backfill, "get_backfill_candidates") as cands, \
         patch.object(bio_backfill, "fetch_one") as fetch_one, \
         patch.object(bio_backfill, "_record_attempt") as record, \
         patch("backend.pipeline.page_affiliation.append_researcher_snapshot") as snap, \
         patch("backend.pipeline.page_affiliation.fetch_one") as profile_row, \
         patch("backend.pipeline.page_affiliation.record_check") as check, \
         patch("backend.pipeline.page_affiliation.record_change") as change, \
         patch.object(bio_backfill, "record_check") as check_failed, \
         patch("backend.pipeline.description.request_description",
               side_effect=lambda *a, **k: results.pop(0)) as req, \
         patch.object(bio_backfill._stop_event, "wait", return_value=False) as wait:
        def fake_fetch_one(sql, params):
            if "FROM html_content" in sql:
                return {"content": "Home page text about Jane Doe", "content_hash": f"h{params[0]}"}
            return {"position": "Professor", "affiliation": "MIT", "description": None}
        fetch_one.side_effect = fake_fetch_one
        profile_row.side_effect = lambda sql, params: fetch_one.side_effect(sql, params)
        yield {"quota": quota, "backlog": backlog, "count": count, "cands": cands, "record": record, "snap": snap,
               "req": req, "wait": wait, "results": results, "fetch_one": fetch_one, "check": check,
               "check_failed": check_failed, "change": change}


def _run(**kw):
    kw.setdefault("use_lock", False)
    return bio_backfill.run_bio_backfill_batch(**kw)


def test_saves_clean_bio_and_records_attempt(env):
    env["cands"].return_value = [_cand(1)]
    env["results"].append(DescriptionResult(description=BIO))
    stats = _run(max_calls=5, daily_limit=100, delay_seconds=0)
    assert stats["saved"] == 1 and stats["llm_calls"] == 1
    env["snap"].assert_called_once_with(1, "Professor", "MIT", BIO, source_url="https://r1.org")
    assert env["record"].call_args.args[3] == "saved"


def test_stops_at_first_quota_refusal(env):
    env["cands"].return_value = [_cand(1), _cand(2), _cand(3)]
    env["results"].extend([DescriptionResult(description=BIO),
                           DescriptionResult(retry_after=60.0, failed=True)])
    stats = _run(max_calls=5, daily_limit=100, delay_seconds=0)
    assert stats["stopped"] == "rate_limited"
    assert env["req"].call_count == 2
    # The refused researcher is not marked as tried, so it is picked up next run.
    assert [c.args[0] for c in env["record"].call_args_list] == [1]


def test_daily_limit_caps_the_batch(env):
    env["count"].return_value = 148
    env["cands"].return_value = [_cand(1), _cand(2)]
    env["results"].extend([DescriptionResult(), DescriptionResult()])
    _run(max_calls=10, daily_limit=150, delay_seconds=0)
    assert env["cands"].call_args.args[0] == 2


def test_daily_limit_reached_makes_no_calls(env):
    env["count"].return_value = 150
    stats = _run(max_calls=10, daily_limit=150, delay_seconds=0)
    assert stats["stopped"] == "daily_limit"
    env["cands"].assert_not_called()
    env["req"].assert_not_called()


def test_never_overwrites_a_bio_saved_meanwhile(env):
    env["cands"].return_value = [_cand(1)]
    env["results"].append(DescriptionResult(description=BIO))
    env["fetch_one"].side_effect = lambda sql, params: (
        {"content": "text", "content_hash": "h1"} if "FROM html_content" in sql
        else {"position": None, "affiliation": None, "description": "Existing bio."})
    stats = _run(max_calls=5, daily_limit=100, delay_seconds=0)
    env["snap"].assert_not_called()
    assert stats["skipped_has_bio"] == 1


def test_rejected_and_empty_answers_are_recorded_not_saved(env):
    env["cands"].return_value = [_cand(1), _cand(2)]
    env["results"].extend([DescriptionResult(rejected=True), DescriptionResult()])
    stats = _run(max_calls=5, daily_limit=100, delay_seconds=0)
    env["snap"].assert_not_called()
    assert [c.args[3] for c in env["record"].call_args_list] == ["rejected", "no_bio"]
    assert stats["rejected"] == 1 and stats["no_bio"] == 1


def test_consecutive_failures_stop_the_run(env):
    env["cands"].return_value = [_cand(i) for i in range(1, 6)]
    env["results"].extend([DescriptionResult(failed=True) for _ in range(5)])
    stats = _run(max_calls=5, daily_limit=100, delay_seconds=0)
    assert stats["stopped"] == "failures"
    assert env["req"].call_count == 3


def test_paces_calls_with_delay(env):
    env["cands"].return_value = [_cand(1), _cand(2)]
    env["results"].extend([DescriptionResult(), DescriptionResult()])
    _run(max_calls=5, daily_limit=100, delay_seconds=30)
    env["wait"].assert_called_once_with(30)


def test_candidates_read_one_fixed_page_per_researcher():
    # HOME before personal, lowest id first, chosen in SQL: a second page
    # never makes the researcher due again.
    rows = [_cand(1, 10), _cand(2, 20)]
    with patch.object(bio_backfill, "fetch_all", return_value=rows) as fetch_all:
        from datetime import datetime
        out = bio_backfill.get_backfill_candidates(5, datetime(2026, 11, 27))
    assert out == rows
    sql = fetch_all.call_args.args[0]
    assert "ORDER BY UPPER(TRIM(u2.page_type)) = 'PERSONAL', u2.id" in sql and "LIMIT 1" in sql
    assert "researcher_affiliation_checks" in sql and "owner_not_named" in sql


def test_reads_the_employer_for_researchers_with_a_bio(env, monkeypatch):
    monkeypatch.setenv("PAGE_AFFILIATION_ENABLED", "true")
    page = "Jane Doe. I am an assistant professor of economics at Johns Hopkins University."
    env["cands"].return_value = [_cand(1)]
    env["results"].append(DescriptionResult(description=BIO, affiliation="Johns Hopkins University",
                                            position="assistant professor of economics"))
    env["fetch_one"].side_effect = lambda sql, params: (
        {"content": page, "content_hash": "h1"} if "FROM html_content" in sql
        else {"position": None, "affiliation": "University of Pittsburgh", "description": "Existing bio."})
    stats = _run(max_calls=5, daily_limit=100, delay_seconds=0)
    # The bio stays; the page's employer replaces the stored one.
    env["snap"].assert_called_once_with(1, "assistant professor of economics", "Johns Hopkins University",
                                        "Existing bio.", source_url="https://r1.org")
    assert stats["affiliation_set"] == 1 and stats["skipped_has_bio"] == 1
    assert env["check"].call_args.args[3] == "set"
    assert env["change"].call_args.kwargs["previous_affiliation"] == "University of Pittsburgh"
    assert env["cands"].call_args.kwargs["include_employer"] is True


def test_flag_off_reads_bios_only(env, monkeypatch):
    monkeypatch.delenv("PAGE_AFFILIATION_ENABLED", raising=False)
    page = "Jane Doe. I am an assistant professor of economics at Johns Hopkins University."
    env["cands"].return_value = [_cand(1)]
    env["results"].append(DescriptionResult(description=BIO, affiliation="Johns Hopkins University"))
    env["fetch_one"].side_effect = lambda sql, params: (
        {"content": page, "content_hash": "h1"} if "FROM html_content" in sql
        else {"position": None, "affiliation": "University of Pittsburgh", "description": None})
    stats = _run(max_calls=5, daily_limit=100, delay_seconds=0)
    assert env["cands"].call_args.kwargs["include_employer"] is False
    env["snap"].assert_called_once_with(1, None, "University of Pittsburgh", BIO, source_url="https://r1.org")
    env["check"].assert_not_called()
    env["change"].assert_not_called()
    assert stats["saved"] == 1 and stats["affiliation_set"] == 0


def test_candidates_without_employer_reads_need_a_missing_bio():
    with patch.object(bio_backfill, "fetch_all", return_value=[]) as fetch_all:
        from datetime import datetime
        bio_backfill.get_backfill_candidates(5, datetime(2026, 11, 27), include_employer=False)
    assert "OR (FALSE AND NOT (u.ownership_flag" in fetch_all.call_args.args[0]


def test_failed_call_records_a_failed_employer_check(env, monkeypatch):
    monkeypatch.setenv("PAGE_AFFILIATION_ENABLED", "true")
    env["cands"].return_value = [_cand(1)]
    env["results"].append(DescriptionResult(failed=True))
    _run(max_calls=5, daily_limit=100, delay_seconds=0)
    assert env["check_failed"].call_args.args[3] == "failed"
    env["check"].assert_not_called()


def test_scheduler_job_is_off_by_default():
    from backend.pipeline import scheduler
    if os.environ.get("BIO_BACKFILL_ENABLED") is None:
        assert scheduler.BIO_BACKFILL_ENABLED is False


def test_yields_while_extraction_backlog_is_large(env):
    env["backlog"].return_value = 51
    stats = _run(max_calls=10, daily_limit=150, delay_seconds=0, max_backlog=50)
    assert stats["stopped"] == "extraction_backlog"
    env["cands"].assert_not_called()
    env["req"].assert_not_called()


def test_runs_when_backlog_is_small_or_check_disabled(env):
    env["backlog"].return_value = 5000
    env["cands"].return_value = [_cand(1)]
    env["results"].append(DescriptionResult(description=BIO))
    stats = _run(max_calls=10, daily_limit=150, delay_seconds=0, max_backlog=-1)
    assert stats["saved"] == 1
    env["backlog"].assert_not_called()


def test_yields_after_recent_extraction_quota_refusal(env):
    env["quota"].return_value = bio_backfill._utcnow()
    stats = _run(max_calls=10, daily_limit=150, delay_seconds=0, max_backlog=50)
    assert stats["stopped"] == "extraction_quota"
    env["req"].assert_not_called()


def test_stops_mid_run_when_extraction_is_refused(env):
    from datetime import timedelta
    env["cands"].return_value = [_cand(1), _cand(2)]
    env["results"].append(DescriptionResult(description=BIO))
    old = bio_backfill._utcnow() - timedelta(hours=2)
    env["quota"].side_effect = [old, bio_backfill._utcnow()]  # pre-run, then before call 2
    stats = _run(max_calls=10, daily_limit=150, delay_seconds=0, max_backlog=50)
    assert stats["stopped"] == "extraction_quota"
    assert env["req"].call_count == 1


def test_candidates_requote_ai_bios_only_when_asked():
    from datetime import datetime
    with patch.object(bio_backfill, "fetch_all", return_value=[]) as fetch_all:
        bio_backfill.get_backfill_candidates(5, datetime(2026, 11, 27), requote=True)
        bio_backfill.get_backfill_candidates(5, datetime(2026, 11, 27))
    with_requote, without = (c.args[0] for c in fetch_all.call_args_list)
    assert "OR NOT EXISTS (SELECT 1 FROM researcher_bio_quotes" in with_requote
    assert "researcher_bio_quotes" not in without


def test_quote_replaces_an_ai_bio(env, monkeypatch):
    monkeypatch.setenv("BIO_QUOTES_ENABLED", "true")
    intro = ("I am an assistant professor of economics at Johns Hopkins University and I work on "
             "labor markets and migration.")
    env["cands"].return_value = [_cand(1)]
    env["results"].append(DescriptionResult(description=BIO, quote=intro))
    env["fetch_one"].side_effect = lambda sql, params: (
        {"content": "Jane Doe. " + intro, "content_hash": "h1"} if "FROM html_content" in sql
        else {"position": None, "affiliation": "MIT", "description": "Old AI bio.", "last_name": "Doe"})
    with patch("backend.pipeline.bio_quote.record_quote") as rec, \
         patch("backend.pipeline.bio_quote.is_quote", return_value=False):
        stats = _run(max_calls=5, daily_limit=100, delay_seconds=0)
    assert env["cands"].call_args.kwargs["requote"] is True
    env["snap"].assert_called_once_with(1, None, "MIT", intro, source_url="https://r1.org")
    rec.assert_called_once_with(1, intro, "https://r1.org")
    assert stats["quoted"] == 1 and env["record"].call_args.args[3] == "quoted"


def test_dry_run_caps_its_calls(env):
    env["cands"].return_value = []
    _run(max_calls=500, daily_limit=1000, delay_seconds=0, dry_run=True)
    assert env["cands"].call_args.args[0] == bio_backfill.DRY_RUN_MAX_CALLS
    assert env["cands"].call_args.kwargs["include_employer"] is True


def test_dry_run_writes_nothing_and_lists_employers(env, monkeypatch):
    monkeypatch.delenv("PAGE_AFFILIATION_ENABLED", raising=False)
    page = "Jane Doe. I am an assistant professor of economics at Johns Hopkins University."
    env["cands"].return_value = [_cand(1)]
    env["results"].append(DescriptionResult(description=BIO, affiliation="Johns Hopkins University"))
    env["fetch_one"].side_effect = lambda sql, params: (
        {"content": page, "content_hash": "h1"} if "FROM html_content" in sql
        else {"position": None, "affiliation": "University of Pittsburgh", "description": None})
    stats = _run(max_calls=5, daily_limit=100, delay_seconds=0, dry_run=True)
    env["snap"].assert_not_called()
    env["check"].assert_not_called()
    env["change"].assert_not_called()
    env["record"].assert_not_called()
    assert stats["employers"] == [{"id": 1, "url": "https://r1.org", "outcome": "set",
                                   "before": "University of Pittsburgh", "page": "Johns Hopkins University",
                                   "after": "Johns Hopkins University", "bio": "ai", "bio_text": BIO}]
