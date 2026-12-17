"""'Suggested for you': ranking, exclusions, reason lines, cache and the API."""
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from backend.database import suggestions as sg
from tests.test_users_api import _auth_header
from tests.test_tracked_papers import client, signed_in  # noqa: F401 (fixtures)


def co(candidate, seed, paper):
    return {"candidate_id": candidate, "seed_id": seed, "paper_id": paper}


def tr(researcher, paper):
    return {"researcher_id": researcher, "paper_id": paper}


# --- ranking --------------------------------------------------------------

def test_joint_papers_count_distinct_papers_and_weight_by_follows():
    # Follows: 1 and 2. Candidate 10 wrote paper 100 with both and 101 with 1;
    # candidate 11 wrote three papers with 1 only; candidate 12 one with 2.
    rows = [
        co(10, 1, 100), co(10, 2, 100), co(10, 1, 101),
        co(11, 1, 200), co(11, 1, 201), co(11, 1, 202),
        co(12, 2, 300),
        # The follows co-author with each other: never suggested.
        co(1, 2, 100), co(2, 1, 100),
    ]
    ranked = sg.rank_candidates(rows, [], exclude_ids={1, 2})
    assert [c.researcher_id for c in ranked] == [10, 11, 12]
    first = ranked[0]
    assert first.joint_papers == 2  # paper 100 counted once
    assert first.coauthor_count == 2
    assert first.score == 4  # 2 papers x 2 follows; 11 scores 3 x 1


def test_tracked_paper_authors_are_a_weaker_signal():
    rows = [co(10, 1, 100)]
    tracked = [tr(10, 500), tr(20, 500), tr(20, 501), tr(1, 501)]
    ranked = sg.rank_candidates(rows, tracked, exclude_ids={1})
    assert [c.researcher_id for c in ranked] == [10, 20]
    assert ranked[0].score == 1.5 and ranked[1].score == 1.0
    assert ranked[1].joint_papers == 0 and len(ranked[1].tracked_papers) == 2


def test_large_consortium_papers_are_ignored():
    big = [co(100 + i, 1, 900) for i in range(sg.MAX_AUTHORS_PER_PAPER)]  # 16 authors
    small = [co(50, 1, 901)]
    ranked = sg.rank_candidates(big + small, [tr(100 + i, 902) for i in range(16)], exclude_ids={1})
    assert [c.researcher_id for c in ranked] == [50]


def test_ties_break_by_joint_papers_then_id():
    rows = [co(30, 1, 1), co(31, 1, 2), co(31, 2, 2)]  # both score 1 x ...: 30 -> 1, 31 -> 1 x 2
    assert [c.researcher_id for c in sg.rank_candidates(rows, [], {1, 2})] == [31, 30]
    rows = [co(41, 1, 1), co(40, 1, 2)]
    assert [c.researcher_id for c in sg.rank_candidates(rows, [], {1})] == [40, 41]


# --- reason line ----------------------------------------------------------

def test_reason_names_up_to_two_follows_and_counts_joint_papers():
    names = {1: "Ana Lee", 2: "Bo Kim", 3: "Cy Ode"}
    seeds = [3, 2, 1]  # most recently followed first
    c = sg.Candidate(10, papers_by_seed={1: {100, 101}, 2: {100}})
    assert sg.describe(c, seeds, names) == "Co-author of Ana Lee and Bo Kim · 2 joint papers"
    c = sg.Candidate(10, papers_by_seed={1: {100}, 2: {101}, 3: {102}})
    # Equal counts: the most recently followed first.
    assert sg.describe(c, seeds, names) == "Co-author of Cy Ode, Bo Kim and 1 more you follow · 3 joint papers"
    c = sg.Candidate(10, papers_by_seed={1: {100}})
    assert sg.describe(c, seeds, names) == "Co-author of Ana Lee · 1 joint paper"
    assert sg.describe(sg.Candidate(10, tracked_papers={7}), seeds, names) == "Author of a paper you track"
    assert sg.describe(sg.Candidate(10, tracked_papers={7, 8}), seeds, names) == "Author of 2 papers you track"
    # A hidden follow is not named.
    c = sg.Candidate(10, papers_by_seed={9: {100}})
    assert sg.describe(c, [9], {}) == "Co-author of 1 researcher you follow · 1 joint paper"


# --- end to end with the queries faked ------------------------------------

@pytest.fixture(autouse=True)
def _fresh_cache():
    sg.clear_cache()
    yield
    sg.clear_cache()


def _fake_db(*, coauthors, tracked=(), eligible, names):
    calls = []

    def fetch_all(sql, params=None):
        calls.append((sql, params))
        if "JOIN authorship a2" in sql:
            return list(coauthors)
        if "FROM authorship WHERE publication_id IN" in sql:
            return list(tracked)
        if "FROM researchers r" in sql:
            ids = set(params[-len([p for p in params if isinstance(p, int)]):])
            return [row for rid, row in eligible.items() if rid in ids]
        if "CONCAT_WS" in sql:
            return [{"id": i, "name": names[i]} for i in params if i in names]
        raise AssertionError(sql)

    return fetch_all, calls


def test_suggestions_exclude_follows_and_records_not_in_the_directory():
    rows = [co(10, 1, 100), co(10, 2, 100), co(11, 1, 200), co(11, 1, 201), co(12, 1, 300),
            co(2, 1, 100), co(1, 2, 100)]
    eligible = {
        10: {"id": 10, "first_name": "Cara", "last_name": "Diaz", "affiliation": "UZH"},
        # 11 is hidden or a junk/initials record: the directory guard drops it.
        12: {"id": 12, "first_name": "Dan", "last_name": "Eck", "affiliation": None},
    }
    fetch_all, calls = _fake_db(coauthors=rows, eligible=eligible, names={1: "Ana Lee", 2: "Bo Kim"})
    with (patch.object(sg, "fetch_all", fetch_all),
          patch.object(sg, "get_followed_researcher_ids", return_value=[2, 1]),
          patch.object(sg, "get_tracked_paper_ids", return_value=[])):
        items = sg.get_suggested_researchers(5)
    assert [i["id"] for i in items] == [10, 12]
    assert items[0] == {
        "id": 10, "first_name": "Cara", "last_name": "Diaz", "affiliation": "UZH",
        "reason": "Co-author of Bo Kim and Ana Lee · 1 joint paper",
        "coauthors": [{"id": 2, "name": "Bo Kim"}, {"id": 1, "name": "Ana Lee"}],
        "coauthor_count": 2, "joint_papers": 1, "tracked_papers": 0,
    }
    # Names and counts only: nothing dated.
    assert not any("_at" in key or "date" in key or "year" in key for key in items[0])
    guard_sql = next(sql for sql, _ in calls if "FROM researchers r" in sql)
    assert "r.hidden = FALSE" in guard_sql and "REGEXP_LIKE" in guard_sql
    assert "EXISTS (SELECT 1 FROM authorship a WHERE a.researcher_id = r.id)" in guard_sql


def test_no_follows_and_no_tracked_papers_means_no_queries():
    with (patch.object(sg, "fetch_all") as fetch_all,
          patch.object(sg, "get_followed_researcher_ids", return_value=[]),
          patch.object(sg, "get_tracked_paper_ids", return_value=[])):
        assert sg.get_suggested_researchers(5) == []
    fetch_all.assert_not_called()


def test_followed_set_is_capped(monkeypatch):
    monkeypatch.setattr(sg, "MAX_SEEDS", 3)
    fetch_all, calls = _fake_db(coauthors=[], eligible={}, names={})
    with (patch.object(sg, "fetch_all", fetch_all),
          patch.object(sg, "get_followed_researcher_ids", return_value=[9, 8, 7, 6, 5]),
          patch.object(sg, "get_tracked_paper_ids", return_value=[])):
        assert sg.get_suggested_researchers(5) == []
    coauthor_sql, params = calls[0]
    assert params == (9, 8, 7)


def test_results_are_cached_until_the_follows_change():
    rows = [co(10, 1, 100)]
    eligible = {10: {"id": 10, "first_name": "Cara", "last_name": "Diaz", "affiliation": None}}
    fetch_all, calls = _fake_db(coauthors=rows, eligible=eligible, names={1: "Ana Lee"})
    with (patch.object(sg, "fetch_all", fetch_all),
          patch.object(sg, "get_tracked_paper_ids", return_value=[])):
        with patch.object(sg, "get_followed_researcher_ids", return_value=[1]):
            first = sg.get_suggested_researchers(5)
            n = len(calls)
            assert sg.get_suggested_researchers(5) == first
            assert len(calls) == n
        with patch.object(sg, "get_followed_researcher_ids", return_value=[10, 1]):
            assert sg.get_suggested_researchers(5) == []  # 10 is now followed
        assert len(calls) > n
    assert len([k for k in sg._cache if k[0] == 5]) == 1


def test_limit_counts_only_eligible_candidates(monkeypatch):
    monkeypatch.setattr(sg, "_ELIGIBILITY_CHUNK", 2)
    rows = [co(100 + i, 1, 1000 + i) for i in range(6)]
    eligible = {rid: {"id": rid, "first_name": "X", "last_name": f"Y{rid}", "affiliation": None}
                for rid in (101, 104, 105)}
    fetch_all, _ = _fake_db(coauthors=rows, eligible=eligible, names={1: "Ana Lee"})
    with (patch.object(sg, "fetch_all", fetch_all),
          patch.object(sg, "get_followed_researcher_ids", return_value=[1]),
          patch.object(sg, "get_tracked_paper_ids", return_value=[])):
        items = sg.get_suggested_researchers(5, limit=2)
    assert [i["id"] for i in items] == [101, 104]


# --- API ------------------------------------------------------------------

def test_needs_a_signed_in_user(client):  # noqa: F811
    assert client.get("/api/users/suggested-researchers").status_code == 401


def test_returns_the_users_suggestions(client, signed_in):  # noqa: F811
    signed_in.get_suggested_researchers.return_value = [{"id": 10, "reason": "Co-author of Ana Lee · 1 joint paper"}]
    resp = client.get("/api/users/suggested-researchers", headers=_auth_header())
    assert resp.status_code == 200
    assert resp.json() == {"items": [{"id": 10, "reason": "Co-author of Ana Lee · 1 joint paper"}]}
    signed_in.get_suggested_researchers.assert_called_once_with(1)


def test_is_rate_limited():
    import backend.api as api

    route = next(r for r in api.app.routes if getattr(r, "path", "") == "/api/users/suggested-researchers")
    assert route.methods == {"GET"}
    assert api.SUGGESTED_RESEARCHERS_LIMIT == "30/minute;300/hour"
    marks = api.limiter._route_limits  # slowapi records decorated endpoints here
    assert any(name.endswith("get_suggested_researchers") for name in marks)
