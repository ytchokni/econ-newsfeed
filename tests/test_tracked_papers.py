"""Tracked papers: API, feed preset, digest section, merge carry-over."""
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from backend import digest
from backend.database.schema import REQUIRED_SCHEMA_QUERY, _TABLE_DEFINITIONS
from backend.enrichment.paper_merge import _CHILD_TABLES
from tests.test_users_api import FAKE_USER, _auth_header


@contextmanager
def _noop_connection_scope():
    yield None


@pytest.fixture
def client():
    with (
        patch("backend.api.create_tables"),
        patch("backend.api.start_scheduler"),
        patch("backend.api.shutdown_scheduler"),
        patch("backend.api.connection_scope", _noop_connection_scope),
        patch("backend.auth.connection_scope", _noop_connection_scope),
    ):
        from backend.api import app
        from fastapi.testclient import TestClient
        with TestClient(app) as c:
            yield c


@pytest.fixture
def signed_in():
    with patch("backend.auth.Database") as auth_db, patch("backend.api.Database") as api_db:
        auth_db.get_or_create_user.return_value = FAKE_USER
        api_db.TRACKED_PAPERS_MAX = 500
        yield api_db


# --- schema ---------------------------------------------------------------

def test_table_is_created_after_users_and_papers_and_required_for_readiness():
    tables = list(_TABLE_DEFINITIONS)
    assert tables.index("users") < tables.index("user_tracked_papers")
    assert tables.index("papers") < tables.index("user_tracked_papers")
    ddl = _TABLE_DEFINITIONS["user_tracked_papers"]
    assert "CREATE TABLE IF NOT EXISTS" in ddl
    assert "PRIMARY KEY (user_id, paper_id)" in ddl
    assert ddl.count("ON DELETE CASCADE") == 2
    assert "'user_tracked_papers'" in REQUIRED_SCHEMA_QUERY


def test_merge_moves_tracking_to_the_surviving_paper():
    assert ("user_tracked_papers", "paper_id") in _CHILD_TABLES


# --- API ------------------------------------------------------------------

@pytest.mark.parametrize("method,path", [
    ("get", "/api/users/tracked-papers"),
    ("get", "/api/users/tracked-papers/details"),
    ("post", "/api/users/tracked-papers/5"),
    ("delete", "/api/users/tracked-papers/5"),
])
def test_tracking_needs_a_signed_in_user(client, method, path):
    assert getattr(client, method)(path).status_code == 401


def test_track_and_untrack(client, signed_in):
    signed_in.paper_exists.return_value = True
    signed_in.track_paper.return_value = True
    assert client.post("/api/users/tracked-papers/5", headers=_auth_header()).status_code == 204
    signed_in.track_paper.assert_called_once_with(1, 5)
    assert client.delete("/api/users/tracked-papers/5", headers=_auth_header()).status_code == 204
    signed_in.untrack_paper.assert_called_once_with(1, 5)


def test_tracking_an_unknown_paper_is_404(client, signed_in):
    signed_in.paper_exists.return_value = False
    assert client.post("/api/users/tracked-papers/999", headers=_auth_header()).status_code == 404
    signed_in.track_paper.assert_not_called()


def test_tracking_past_the_limit_is_409(client, signed_in):
    signed_in.paper_exists.return_value = True
    signed_in.track_paper.return_value = False
    resp = client.post("/api/users/tracked-papers/5", headers=_auth_header())
    assert resp.status_code == 409
    assert "500" in resp.json()["error"]["message"]


def test_tracked_ids(client, signed_in):
    signed_in.get_tracked_paper_ids.return_value = [7, 3]
    resp = client.get("/api/users/tracked-papers", headers=_auth_header())
    assert resp.status_code == 200
    assert resp.json() == {"paper_ids": [7, 3], "max": 500}


def test_tracked_details_show_current_state_only(client, signed_in):
    signed_in.get_tracked_papers.return_value = [{
        "id": 7, "title": "A paper", "status": "revise_and_resubmit", "venue": "JPE",
        "year": "2026", "doi": None, "draft_url": None, "draft_url_status": "unchecked",
    }]
    with patch("backend.api.get_authors_for_papers",
               return_value={7: [{"id": 2, "first_name": "Ana", "last_name": "Lee",
                                  "affiliation": "X"}]}):
        resp = client.get("/api/users/tracked-papers/details", headers=_auth_header())
    assert resp.status_code == 200
    item = resp.json()["items"][0]
    assert item == {
        "id": 7, "title": "A paper", "status": "revise_and_resubmit",
        "venue": "Journal of Political Economy", "year": "2026", "doi": None,
        "authors": [{"id": 2, "first_name": "Ana", "last_name": "Lee"}],
    }
    # No discovery date, event dates or history in the payload.
    assert not any("discovered" in key or "_at" in key or "history" in key for key in item)


def test_tracked_details_write_journal_abbreviations_out(client, signed_in):
    signed_in.get_tracked_papers.return_value = [{
        "id": 7, "title": "A paper", "status": "revise_and_resubmit", "venue": "ReStud",
        "year": "2026", "doi": None, "draft_url": None, "draft_url_status": "unchecked",
    }]
    with patch("backend.api.get_authors_for_papers", return_value={}):
        resp = client.get("/api/users/tracked-papers/details", headers=_auth_header())
    assert resp.json()["items"][0]["venue"] == "The Review of Economic Studies"


def test_writes_are_rate_limited(client, signed_in):
    signed_in.paper_exists.return_value = True
    signed_in.track_paper.return_value = True
    codes = [client.post("/api/users/tracked-papers/5", headers=_auth_header()).status_code
             for _ in range(31)]
    assert codes[:30] == [204] * 30
    assert codes[30] == 429


# --- feed preset ----------------------------------------------------------

def test_tracked_preset_signed_out_is_empty(client):
    with patch("backend.api.search_feed_events") as search:
        resp = client.get("/api/publications?preset=tracked")
    assert resp.status_code == 200
    assert resp.json()["items"] == []
    search.assert_not_called()


def test_tracked_preset_filters_to_tracked_papers(client, signed_in):
    signed_in.get_tracked_paper_ids.return_value = [7, 3]
    with patch("backend.api.optional_user_sync", return_value=FAKE_USER), \
         patch("backend.api.search_feed_events", return_value=([], 0)) as search:
        resp = client.get("/api/publications?preset=tracked", headers=_auth_header())
    assert resp.status_code == 200
    assert search.call_args.kwargs["paper_ids"] == [7, 3]


def test_search_feed_events_limits_to_paper_ids():
    from backend.database import papers
    with patch.object(papers, "fetch_all", return_value=[]) as fetch_all, \
         patch.object(papers, "fetch_one", return_value={"cnt": 1}):
        papers.search_feed_events(paper_ids=[7, 3])
    sql, params = fetch_all.call_args.args
    assert "p.id IN (%s,%s)" in sql
    assert 7 in params and 3 in params


# --- digest ---------------------------------------------------------------

def _tracked_event(paper_id=7, event_id=70, event_type="status_change", status="revise_and_resubmit",
                   venue="Journal of Political Economy", title="Paper Seven"):
    return {"event_id": event_id, "event_type": event_type, "paper_id": paper_id,
            "title": title, "status": status, "venue": venue, "year": "2026"}


def test_tracked_label_says_what_the_paper_is_now():
    items = digest._tracked_items([_tracked_event()], [])
    assert items[0]["label"] == "Now Revise & Resubmit at Journal of Political Economy"
    # Never the old status or a date.
    assert "→" not in items[0]["label"] and "Working" not in items[0]["label"]


def test_tracked_label_names_the_journal_in_full():
    label = digest._tracked_items([_tracked_event(venue="JPE")], [])[0]["label"]
    assert label == "Now Revise & Resubmit at Journal of Political Economy"


def test_tracked_label_for_title_and_links_keeps_current_state():
    items = digest._tracked_items(
        [_tracked_event(event_type="title_change", status="working_paper", venue=None)],
        [{"paper_id": 7, "link_type": "pdf", "title": "Tracked paper",
          "status": "working_paper", "venue": None, "year": "2026"}],
    )
    assert items[0]["label"] == "Working Paper · New title · New PDF link"


def test_tracked_label_with_several_links():
    links = [{"paper_id": 7, "link_type": t, "title": "T", "status": "working_paper",
              "venue": None, "year": None} for t in ("pdf", "ssrn")]
    assert digest._tracked_items([], links)[0]["label"] == "Working Paper · New links"


def _recipient(**extra):
    return {"id": 9, "email": "u@example.com", "name": "Uma",
            "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "last_digest_sent": datetime(2026, 12, 7, tzinfo=timezone.utc), **extra}


def test_digest_goes_to_a_user_who_only_tracks_papers():
    with patch.object(digest, "Database") as db, \
         patch.object(digest, "NEXTAUTH_SECRET", "s"), \
         patch.object(digest, "_send_email", return_value=True) as send, \
         patch.object(digest, "record_digest_delivery") as record:
        db.get_digest_recipients.return_value = [_recipient(researcher_ids=[], paper_ids=[7])]
        db.get_tracked_paper_updates.return_value = ([_tracked_event()], [])
        db.generate_unsubscribe_token.return_value = "tok"
        assert digest.run_weekly_digest() == 1
    db.get_feed_events_for_researchers.assert_not_called()
    html, text = send.call_args.args[2], send.call_args.args[3]
    assert "Papers you track" in html and "Papers you track" in text
    assert "Now Revise &amp; Resubmit at Journal of Political Economy" in html
    assert "what's new on the papers you track:" in text
    record.assert_called_once()
    assert record.call_args.args[1] == [70]


def test_tracked_update_is_listed_once_not_also_under_the_researcher():
    followed_row = {"event_id": 70, "event_type": "status_change", "old_status": "working_paper",
                    "new_status": "revise_and_resubmit", "created_at": datetime(2026, 12, 10),
                    "paper_id": 7, "title": "Paper Seven", "status": "revise_and_resubmit",
                    "year": "2026", "venue": "Journal of Political Economy",
                    "researcher_id": 1, "first_name": "Ana", "last_name": "Lee"}
    with patch.object(digest, "Database") as db, \
         patch.object(digest, "NEXTAUTH_SECRET", "s"), \
         patch.object(digest, "_send_email", return_value=True) as send, \
         patch.object(digest, "record_digest_delivery") as record:
        db.get_digest_recipients.return_value = [_recipient(researcher_ids=[1], paper_ids=[7])]
        db.get_feed_events_for_researchers.return_value = [followed_row]
        db.get_tracked_paper_updates.return_value = ([_tracked_event()], [])
        db.generate_unsubscribe_token.return_value = "tok"
        digest.run_weekly_digest()
    text = send.call_args.args[3]
    assert text.count("Paper Seven") == 1
    assert "Ana Lee" not in text
    assert "Working Paper → " not in text
    assert sorted(record.call_args.args[1]) == [70, 70]


def test_tracked_updates_use_the_window_and_last_send():
    with patch.object(digest, "Database") as db, \
         patch.object(digest, "NEXTAUTH_SECRET", "s"), \
         patch.object(digest, "_send_email", return_value=True):
        db.get_digest_recipients.return_value = [_recipient(researcher_ids=[], paper_ids=[7])]
        db.get_tracked_paper_updates.return_value = ([], [])
        assert digest.run_weekly_digest() == 0
    args, kwargs = db.get_tracked_paper_updates.call_args
    assert args[0] == 9
    assert args[1] == datetime(2026, 11, 30, tzinfo=timezone.utc)
    assert kwargs["links_since"] == datetime(2026, 12, 7, tzinfo=timezone.utc)


def test_tracked_updates_query_skips_delivered_and_pre_tracking_changes():
    from backend.database import tracked_papers
    with patch.object(tracked_papers, "fetch_all", return_value=[]) as fetch_all:
        tracked_papers.get_tracked_paper_updates(9, datetime(2026, 12, 1), links_since=datetime(2026, 12, 7))
    events_sql = fetch_all.call_args_list[0].args[0]
    links_sql = fetch_all.call_args_list[1].args[0]
    assert "digest_deliveries" in events_sql
    assert ">= t.created_at" in events_sql and ">= t.created_at" in links_sql
    assert "'status_change', 'title_change'" in events_sql
    assert "new_paper" not in events_sql


def test_track_paper_refuses_past_the_limit_but_keeps_existing():
    from backend.database import tracked_papers
    with patch.object(tracked_papers, "fetch_one", return_value={"n": 500, "already": 0}), \
         patch.object(tracked_papers, "execute_query") as execute:
        assert tracked_papers.track_paper(1, 5) is False
    execute.assert_not_called()
    with patch.object(tracked_papers, "fetch_one", return_value={"n": 500, "already": 1}), \
         patch.object(tracked_papers, "execute_query") as execute:
        assert tracked_papers.track_paper(1, 5) is True
    assert "INSERT IGNORE" in execute.call_args.args[0]


# --- .bib import -----------------------------------------------------------

from backend.database.bib_import import BibMatch  # noqa: E402

BIB = """
@article{a, title = {Firms and Workers}, author = {Lee, Ana}, doi = {10.1/x}}
@article{b, title = {Firms and workers}, author = {Lee, Ana}}
@misc{c, title = {Not Here}, year = {2020}}
"""


@pytest.mark.parametrize("path", ["/api/users/tracked-papers/import/preview", "/api/users/tracked-papers/bulk"])
def test_bib_import_needs_a_signed_in_user(client, path):
    assert client.post(path, json={"bibtex": BIB, "paper_ids": [1]}).status_code == 401


def test_bib_preview_lists_matches_once_with_full_journal_names(client, signed_in, caplog):
    signed_in.get_tracked_paper_ids.return_value = [8]
    summaries = {7: {"id": 7, "title": "Firms and Workers", "status": "revise_and_resubmit",
                     "venue": "ReStud", "year": "2026"}}
    with patch("backend.database.bib_import.match_bib_entries",
               return_value=[BibMatch(7, "doi"), BibMatch(7, "title"), BibMatch()]) as match, \
         patch("backend.database.bib_import.get_paper_summaries", return_value=summaries), \
         patch("backend.api.get_authors_for_papers",
               return_value={7: [{"id": 2, "first_name": "Ana", "last_name": "Lee", "affiliation": None}]}), \
         caplog.at_level("INFO"):
        resp = client.post("/api/users/tracked-papers/import/preview", json={"bibtex": BIB},
                           headers=_auth_header())
    assert resp.status_code == 200
    body = resp.json()
    assert [e.title for e in match.call_args.args[0]] == ["Firms and Workers", "Firms and workers", "Not Here"]
    assert body["entries"] == 3
    assert body["tracked_count"] == 1 and body["max"] == 500
    assert body["matched"] == [{
        "key": "a", "match": "doi", "review": False, "tracked": False,
        "paper": {"id": 7, "title": "Firms and Workers", "status": "revise_and_resubmit",
                  "venue": "The Review of Economic Studies", "year": "2026",
                  "authors": [{"id": 2, "first_name": "Ana", "last_name": "Lee"}]},
    }]
    assert body["unmatched"] == [{"key": "c", "title": "Not Here", "year": "2020", "checked": True}]
    assert match.call_args.kwargs["deadline"] > 0
    # Counts only: the file's titles never reach the log.
    assert "Not Here" not in caplog.text and "Firms" not in caplog.text


def test_bib_preview_refuses_a_body_over_the_proxy_limit(client, signed_in):
    resp = client.post("/api/users/tracked-papers/import/preview",
                       json={"bibtex": "x" * 1_000_001}, headers=_auth_header())
    assert resp.status_code == 400


def test_bulk_track_is_not_taken_for_a_paper_id(client, signed_in):
    signed_in.track_papers.return_value = {"tracked": [7], "already_tracked": 1, "over_limit": 0, "not_found": 0}
    resp = client.post("/api/users/tracked-papers/bulk", json={"paper_ids": [7, 8]}, headers=_auth_header())
    assert resp.status_code == 200
    assert resp.json() == {"tracked": [7], "already_tracked": 1, "over_limit": 0, "not_found": 0, "max": 500}
    signed_in.track_papers.assert_called_once_with(1, [7, 8])


def test_bulk_track_takes_at_most_the_limit_of_ids(client, signed_in):
    resp = client.post("/api/users/tracked-papers/bulk", json={"paper_ids": list(range(501))},
                       headers=_auth_header())
    assert resp.status_code == 400
    signed_in.track_papers.assert_not_called()


def test_bib_preview_reports_unchecked_entries_and_review_flags(client, signed_in):
    signed_in.get_tracked_paper_ids.return_value = []
    summaries = {7: {"id": 7, "title": "Introduction", "status": "working_paper", "venue": None, "year": None}}
    with patch("backend.database.bib_import.match_bib_entries",
               return_value=[BibMatch(7, "title", review=True), BibMatch(how="not_checked"), BibMatch()]), \
         patch("backend.database.bib_import.get_paper_summaries", return_value=summaries), \
         patch("backend.api.get_authors_for_papers", return_value={}):
        body = client.post("/api/users/tracked-papers/import/preview", json={"bibtex": BIB},
                           headers=_auth_header()).json()
    assert body["matched"][0]["review"] is True
    assert [u["checked"] for u in body["unmatched"]] == [False, True]


def test_bib_preview_runs_a_few_at_a_time(client, signed_in):
    import backend.api as api_module

    taken = [api_module._bib_import_slots.acquire(blocking=False) for _ in range(api_module.BIB_IMPORT_CONCURRENCY)]
    try:
        assert all(taken)
        resp = client.post("/api/users/tracked-papers/import/preview", json={"bibtex": BIB},
                           headers=_auth_header())
        assert resp.status_code == 429
        assert resp.headers["Retry-After"] == "10"
    finally:
        for _ in taken:
            api_module._bib_import_slots.release()
