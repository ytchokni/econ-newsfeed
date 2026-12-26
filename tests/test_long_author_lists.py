"""Long author lists and the journal rank in API responses.

A large collaboration (paper 53042 has 920 authors) is listed on every
author's page: there the API sends the first names, that researcher and the
full counts. The paper's own endpoint and the feed still name everyone.
"""
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend import api
from backend.database.repec_top50 import is_repec_top50_venue

ME = 685


@contextmanager
def _scope():
    yield None


@pytest.fixture
def client():
    with (
        patch("backend.api.create_tables"),
        patch("backend.api.start_scheduler"),
        patch("backend.api.shutdown_scheduler"),
        patch("backend.api.connection_scope", _scope),
        TestClient(api.app) as c,
    ):
        api._researcher_detail_cache.clear()
        api._publication_detail_cache.clear()
        yield c
        api._researcher_detail_cache.clear()
        api._publication_detail_cache.clear()


def _authors(n):
    return [{"id": i, "first_name": "A", "last_name": f"N{i}", "affiliation": None} for i in range(1, n + 1)]


def _coauthors(n):
    """Authors only OpenAlex names."""
    return [{"display_name": f"Cora Extra{i}", "openalex_author_id": None} for i in range(1, n + 1)]


def _paper(pid, venue="Nature"):
    return {"id": pid, "title": f"Paper {pid}", "year": "2026", "venue": venue, "source_url": None,
            "status": "published", "draft_url": None, "abstract": None, "draft_url_status": None, "doi": None}


def _researcher_page(client, papers, authors, coauthors):
    with (
        patch("backend.api.get_researcher_detail", return_value={
            "id": ME, "first_name": "A", "last_name": f"N{ME}", "position": None,
            "affiliation": None, "description": None}),
        patch("backend.api.get_urls_for_researchers", return_value={}),
        patch("backend.api.get_pub_counts_for_researchers", return_value={}),
        patch("backend.api.get_fields_for_researchers", return_value={}),
        patch("backend.api.get_jel_codes_for_researcher", return_value=[]),
        patch("backend.api.get_bio_quote_sources", return_value={}),
        patch("backend.api.get_links_for_papers", return_value={}),
        patch("backend.api.get_researcher_papers", return_value=papers),
        patch("backend.api.get_authors_for_papers", return_value=authors),
        patch("backend.api.get_coauthors_for_papers", return_value=coauthors),
    ):
        response = client.get(f"/api/researchers/{ME}")
    assert response.status_code == 200
    return response.json()["publications"]


def test_researcher_page_cuts_a_long_list_and_keeps_the_researcher(client):
    [pub] = _researcher_page(client, [_paper(1)], {1: _authors(920)}, {1: _coauthors(492)})
    assert [a["id"] for a in pub["authors"]] == [*range(1, 11), ME]
    assert pub["author_count"] == 920
    assert len(pub["coauthors"]) == 10
    assert pub["coauthor_count"] == 492


def test_researcher_page_sends_ordinary_lists_whole(client):
    n = api.LONG_AUTHOR_LIST
    [pub] = _researcher_page(client, [_paper(1)], {1: _authors(n)}, {1: _coauthors(n)})
    assert len(pub["authors"]) == pub["author_count"] == n
    assert len(pub["coauthors"]) == pub["coauthor_count"] == n


def test_names_already_in_the_byline_are_not_repeated(client):
    openalex = _coauthors(60) + [{"display_name": f"A {a['last_name']}", "openalex_author_id": None}
                                 for a in _authors(920)]
    [pub] = _researcher_page(client, [_paper(1)], {1: _authors(920)}, {1: openalex})
    assert pub["coauthor_count"] == 60
    assert pub["coauthors"] == openalex[:10]


def test_researcher_page_gives_each_journal_its_repec_rank(client):
    papers = [_paper(1, "QJE"), _paper(2, "Nature"), _paper(3, None)]
    pubs = _researcher_page(client, papers, {}, {})
    assert [p["journal_rank"] for p in pubs] == [3, None, None]


@pytest.mark.parametrize("venue", ["EJ", "RES", "JAE", "JLE", "QJE", "Economic Journal", "Econometrica", "Nature"])
def test_a_journal_is_ranked_exactly_when_the_feed_preset_has_it(client, venue):
    [pub] = _researcher_page(client, [_paper(1, venue)], {}, {})
    assert (pub["journal_rank"] is not None) == is_repec_top50_venue(venue)


@pytest.mark.parametrize("venue", ["EJ", "RES"])
def test_an_ambiguous_abbreviation_is_not_ranked(client, venue):
    [pub] = _researcher_page(client, [_paper(1, venue)], {}, {})
    assert pub["journal_rank"] is None


def test_paper_endpoint_names_every_author(client):
    with (
        patch("backend.api.get_paper_detail", return_value=_paper(1)),
        patch("backend.api.get_links_for_papers", return_value={}),
        patch("backend.api.get_authors_for_papers", return_value={1: _authors(920)}),
        patch("backend.api.get_coauthors_for_papers", return_value={1: _coauthors(492)}),
    ):
        body = client.get("/api/publications/1").json()
    assert len(body["authors"]) == 920
    assert len(body["coauthors"]) == 492


@pytest.mark.parametrize("n, name", [
    (2, "A N1, A N2"),
    (12, ", ".join(f"A N{i}" for i in range(1, 11)) + " and 2 more"),
])
def test_atom_feed_cuts_long_author_lists(n, name):
    item = {**_paper(1), "event_id": 5, "event_type": "new_paper", "authors": _authors(n)}
    assert f"<name>{name}</name>" in api._build_atom_feed([item], self_url="https://x/feed")
