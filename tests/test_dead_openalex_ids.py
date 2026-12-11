"""Dead OpenAlex IDs are re-resolved; supplement DOIs never become a paper's DOI."""
import json
from unittest.mock import MagicMock, patch

import pytest

from backend.enrichment import identifier_verification as iv
from backend.enrichment import openalex
from backend.enrichment.doi_resolver import extract_doi_from_url, is_component_doi, normalize_doi

CHOYEROS = ("The role of dispersal and school attendance on reproductive dynamics in small, dispersed "
            "populations: Choyeros of Baja California Sur, Mexico")


# --- supplement and component DOIs ----------------------------------------------

class TestComponentDois:
    @pytest.mark.parametrize("value, expected", [
        # 39294 stored a PLOS supporting-information DOI: the article is clear.
        ("10.1371/journal.pone.0239523.s001", "10.1371/journal.pone.0239523"),
        ("https://doi.org/10.1371/journal.pone.0239523.s012", "10.1371/journal.pone.0239523"),
        ("10.1371/journal.pmed.1003456.g001", "10.1371/journal.pmed.1003456"),  # figure
        ("10.1371/journal.pone.0239523.t002", "10.1371/journal.pone.0239523"),  # table
        # Elsewhere the parent is not reliably the article: dropped.
        ("10.5555/foo.bar.s001", None),
        ("10.1021/acs.est.0c01234/suppl_file/es0c01234_si_001.pdf", None),
        ("10.1093/qje/qjab001/suppl", None),
        ("10.7717/peerj.1234/supp-1", None),
        ("10.1234/abc.suppl.1", None),
        ("10.1257/aer.20181234.supp", None),     # AEA-style, like .suppl and /supp
        ("10.1257/aer.20181234.supp-1", None),
        # Article DOIs are untouched.
        ("10.1371/journal.pone.0239523", "10.1371/journal.pone.0239523"),
        ("10.1186/s12889-020-08123-5", "10.1186/s12889-020-08123-5"),
        ("10.1007/s00148-020-00789-1", "10.1007/s00148-020-00789-1"),
        ("10.1016/j.jpubeco.2020.104321", "10.1016/j.jpubeco.2020.104321"),
        ("10.1257/aer.20181234", "10.1257/aer.20181234"),
        ("10.1093/oso/9780198827948.003.0011", "10.1093/oso/9780198827948.003.0011"),
        ("10.1016/j.supply.2020.01.001", "10.1016/j.supply.2020.01.001"),
    ])
    def test_normalize(self, value, expected):
        assert normalize_doi(value) == expected

    def test_is_component_doi(self):
        assert is_component_doi("10.1371/journal.pone.0239523.s001")
        assert is_component_doi("https://doi.org/10.1021/x.0c01234/suppl_file/si.pdf")
        assert not is_component_doi("10.1371/journal.pone.0239523")
        assert not is_component_doi(None)

    def test_plos_supplement_link_gives_the_article_doi(self):
        url = ("https://journals.plos.org/plosone/article/file?type=supplementary"
               "&id=10.1371/journal.pone.0239523.s001")
        assert extract_doi_from_url(url) == "10.1371/journal.pone.0239523"

    @pytest.mark.parametrize("url", [
        "https://www.tandfonline.com/doi/suppl/10.1080/00220388.2020.1736282",
        "https://pubs.acs.org/doi/suppl/10.1021/acs.est.0c01234/suppl_file/es0c01234_si_001.pdf",
        "https://www.aeaweb.org/doi/suppl/10.1257/aer.20181234",
    ])
    def test_supplement_urls_give_no_doi(self, url):
        assert extract_doi_from_url(url) is None

    def test_supplement_work_never_matches_the_paper(self):
        supplement = {"title": CHOYEROS, "doi": "10.1371/journal.pone.0239523.s001", "type": "supplementary-materials",
                      "author_names": ["Jane Doe"]}
        assert not openalex.work_matches_paper(supplement, CHOYEROS, "Jane Doe")
        article = dict(supplement, doi="10.1371/journal.pone.0239523", type="article")
        assert openalex.work_matches_paper(article, CHOYEROS, "Jane Doe")

    def test_enrichment_looks_up_the_article_for_a_supplement_link(self):
        article = {"title": CHOYEROS, "doi": "10.1371/journal.pone.0239523", "openalex_id": "W3092347012",
                   "author_names": ["Jane Doe"], "coauthors": [], "abstract": None, "year": "2020",
                   "topics": [], "type": "article"}
        with patch.object(openalex, "lookup_by_doi", return_value=article) as lookup, \
             patch.object(openalex, "search_work") as search, \
             patch.object(openalex, "update_openalex_data") as update, \
             patch.object(openalex, "_backfill_researcher_openalex_ids"):
            assert openalex.enrich_publication(1, CHOYEROS, "Jane Doe", doi="10.1371/journal.pone.0239523.s001")
        lookup.assert_called_once_with("10.1371/journal.pone.0239523")
        search.assert_not_called()
        assert update.call_args.kwargs["doi"] == "10.1371/journal.pone.0239523"

    def test_parse_work_keeps_type(self):
        assert openalex._parse_work({"id": "https://openalex.org/W1", "type": "supplementary-materials"})["type"] \
            == "supplementary-materials"


# --- dead stored OpenAlex IDs ---------------------------------------------------

AUTHORS = [{"first_name": "Jane", "last_name": "Doe"}, {"first_name": "Wei", "last_name": "Zhang"}]
PAPER = {"id": 39294, "title": CHOYEROS, "doi": "10.1371/journal.pone.0239523.s001", "openalex_id": "W111",
         "abstract": None}


def parsed(oid, title=CHOYEROS, doi="10.1371/journal.pone.0239523", authors=("Wei Zhang",), type_="article"):
    return {"title": title, "doi": doi, "openalex_id": oid, "author_names": list(authors),
            "coauthors": [{"display_name": a, "openalex_author_id": f"A{i}"} for i, a in enumerate(authors)],
            "abstract": None, "year": "2020", "type": type_,
            "topics": [{"openalex_topic_id": "T1", "topic_name": "Demography", "subfield_name": None,
                        "field_name": None, "domain_name": None, "score": 0.9}]}


class TestReresolve:
    def test_doi_match_replaces_without_a_search(self):
        with patch.object(openalex, "lookup_by_doi", return_value=parsed("W222")) as lookup, \
             patch.object(openalex, "search_work") as search:
            found = iv.reresolve_dead_id(PAPER, AUTHORS)
        assert found["openalex_id"] == "W222"
        lookup.assert_called_once_with("10.1371/journal.pone.0239523")  # the supplement suffix is stripped
        search.assert_not_called()

    def test_unverified_doi_work_falls_back_to_title_search(self):
        other = parsed("W333", title="Supporting information 1 of " + CHOYEROS,
                       doi="10.1371/journal.pone.0239523.s001", type_="supplementary-materials")
        with patch.object(openalex, "lookup_by_doi", return_value=other), \
             patch.object(openalex, "search_work", return_value=parsed("W222")) as search:
            assert iv.reresolve_dead_id(PAPER, AUTHORS)["openalex_id"] == "W222"
        search.assert_called_once_with(CHOYEROS, ["Jane Doe", "Wei Zhang"])

    def test_wrong_author_or_title_is_not_a_replacement(self):
        stranger = parsed("W222", authors=("John Smith",))
        with patch.object(openalex, "lookup_by_doi", return_value=stranger), \
             patch.object(openalex, "search_work", return_value=None):
            assert iv.reresolve_dead_id(PAPER, AUTHORS) is None

    def test_the_dead_id_itself_is_not_a_replacement(self):
        with patch.object(openalex, "lookup_by_doi", return_value=parsed("w111")), \
             patch.object(openalex, "search_work", return_value=parsed("W111")):
            assert iv.reresolve_dead_id(PAPER, AUTHORS) is None

    def test_no_search_when_not_allowed_or_without_authors(self):
        with patch.object(openalex, "lookup_by_doi", return_value=None), \
             patch.object(openalex, "search_work") as search:
            assert iv.reresolve_dead_id(PAPER, AUTHORS, allow_search=False) is None
            assert iv.reresolve_dead_id(PAPER, [{"first_name": "", "last_name": "Doe"}]) is None
        search.assert_not_called()

    def test_title_search_matches_any_author_with_one_request(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {"results": [{
            "id": "https://openalex.org/W222", "title": CHOYEROS, "type": "article",
            "authorships": [{"author": {"display_name": "Wei Zhang"}}],
        }]}
        session = MagicMock()
        session.get.return_value = response
        with patch.object(openalex, "_get_session", return_value=session), \
             patch.object(openalex, "_check_budget", return_value=True), \
             patch.object(openalex, "_reserve_budget", return_value=True) as reserve:
            assert openalex.search_work(CHOYEROS, ["Jane Doe", "Wei Zhang"])["openalex_id"] == "W222"
        assert session.get.call_count == 1 and reserve.call_count == 1  # one budgeted request

    def test_dry_run_reports_a_needed_search_without_making_it(self):
        with patch.object(iv, "_fetch_single", return_value=None), \
             patch.object(iv.openalex, "_get_session"), \
             patch.object(openalex, "lookup_by_doi", return_value=None), \
             patch.object(openalex, "search_work") as search:
            assert iv.resolve_missing_work(PAPER, AUTHORS, allow_search=False) == ("search_needed", None)
            assert iv.resolve_missing_work(PAPER, [], allow_search=False) == ("missing", None)
        search.assert_not_called()

    @pytest.mark.parametrize("single, found, expected", [
        ({"id": "https://openalex.org/W111", "title": CHOYEROS, "authorships": []}, None, "exists"),
        (False, None, "error"),
        (None, parsed("W222"), "replacement"),
        (None, None, "missing"),
    ])
    def test_resolve_missing_work(self, single, found, expected):
        with patch.object(iv, "_fetch_single", return_value=single), \
             patch.object(iv.openalex, "_get_session"), \
             patch.object(iv, "reresolve_dead_id", return_value=found) as reresolve:
            status, work = iv.resolve_missing_work(PAPER, AUTHORS)
        assert status == expected
        assert reresolve.called == (single is None)
        if expected == "exists":
            assert work["title"] == CHOYEROS


class TestReplaceDeadId:
    @pytest.fixture
    def cursor(self):
        with patch.object(iv, "get_connection") as get_conn, \
             patch.object(iv.openalex, "_backfill_researcher_openalex_ids") as backfill:
            conn = MagicMock()
            conn.__enter__.return_value = conn
            get_conn.return_value = conn
            yield conn, conn.cursor.return_value, backfill

    def test_replaces_id_doi_coauthors_topics_and_records_both_ids(self, cursor):
        conn, cur, backfill = cursor
        cur.fetchone.return_value = {"openalex_id": "W111", "doi": "10.1371/journal.pone.0239523.s001",
                                     "year": None}
        cur.fetchall.side_effect = [[{"display_name": "Old Name", "openalex_author_id": "A9"}], []]
        assert iv.replace_dead_id(PAPER, parsed("W222"))
        calls = cur.execute.call_args_list
        update = next(c for c in calls if c.args[0].startswith("UPDATE papers"))
        assert update.args[1] == ("W222", "10.1371/journal.pone.0239523", "2020", 39294)
        checks = [c.args[1] for c in calls if "openalex_identifier_checks" in c.args[0]]
        old_row, new_row = checks
        assert old_row[1:5] == ("W111", None, "cleared", "dead_id_replaced")
        assert json.loads(old_row[6])["replaced_by"] == "W222"
        assert json.loads(old_row[6])["year"] is None
        assert json.loads(old_row[6])["coauthors"][0]["display_name"] == "Old Name"
        assert new_row[1:5] == ("W222", "10.1371/journal.pone.0239523", "verified", "replaced_dead_id")
        assert json.loads(new_row[6]) == {"replaced_openalex_id": "W111"}
        assert cur.executemany.call_count == 2  # new coauthors and topics
        conn.commit.assert_called_once()
        backfill.assert_called_once()

    def test_keeps_the_paper_doi_when_the_work_has_none_but_drops_a_supplement(self, cursor):
        conn, cur, _ = cursor
        cur.fetchone.return_value = {"openalex_id": "W111", "doi": "10.5555/foo.bar.s001"}
        cur.fetchall.side_effect = [[], []]
        assert iv.replace_dead_id(PAPER, parsed("W222", doi=None))
        update = next(c for c in cur.execute.call_args_list if c.args[0].startswith("UPDATE papers"))
        assert update.args[1][1] is None

    def test_skips_when_the_id_changed_since_planning(self, cursor):
        conn, cur, backfill = cursor
        cur.fetchone.return_value = {"openalex_id": "W999", "doi": None}
        assert iv.replace_dead_id(PAPER, parsed("W222")) is False
        conn.rollback.assert_called_once()
        conn.commit.assert_not_called()
        backfill.assert_not_called()


class TestUndoReplacement:
    BACKUP = json.dumps({
        "doi": "10.1371/journal.pone.0239523.s001", "year": None, "replaced_by": "W222",
        "coauthors": [{"display_name": "Old Name", "openalex_author_id": "A9"}],
        "topics": [{"openalex_topic_id": "T9", "topic_name": "Old", "subfield_name": None, "field_name": None,
                    "domain_name": None, "score": "0.5"}],
    })

    @pytest.fixture
    def cursor(self):
        with patch.object(iv, "get_connection") as get_conn:
            conn = MagicMock()
            conn.__enter__.return_value = conn
            get_conn.return_value = conn
            yield conn, conn.cursor.return_value

    def test_restores_the_dead_id_and_drops_the_replacement_row(self, cursor):
        conn, cur = cursor
        cur.fetchone.side_effect = [{"backup": self.BACKUP, "reason": "dead_id_replaced"}, {"openalex_id": "W222"}]
        assert iv.undo_clear(39294, "W111") == "restored"
        calls = [(c.args[0], c.args[1]) for c in cur.execute.call_args_list]
        update = next(args for sql, args in calls if sql.startswith("UPDATE papers"))
        assert update == ("W111", "10.1371/journal.pone.0239523.s001", None, 39294)
        assert any(sql.startswith("DELETE FROM openalex_coauthors") for sql, _ in calls)
        assert any(sql.startswith("DELETE FROM paper_topics") for sql, _ in calls)
        dropped = next(args for sql, args in calls if "DELETE FROM openalex_identifier_checks" in sql)
        assert dropped == (39294, "W222", "replaced_dead_id")
        marked = next(args for sql, args in calls if sql.lstrip().startswith("UPDATE openalex_identifier_checks"))
        assert marked == ("undone", 39294, "W111")
        inserted = [c.args[1] for c in cur.executemany.call_args_list]
        assert inserted[0] == [(39294, "Old Name", "A9")] and inserted[1][0][1] == "T9"
        conn.commit.assert_called_once()

    def test_skips_once_the_paper_moved_on(self, cursor):
        conn, cur = cursor
        cur.fetchone.side_effect = [{"backup": self.BACKUP, "reason": "dead_id_replaced"}, {"openalex_id": "W333"}]
        assert iv.undo_clear(39294, "W111") == "re_enriched"
        conn.rollback.assert_called_once()
        conn.commit.assert_not_called()


class TestSingletonCost:
    @pytest.mark.parametrize("headers, charged", [
        ({"x-ratelimit-cost-usd": "0"}, False),
        ({}, False),
        ({"x-ratelimit-cost-usd": "0.0001"}, True),
    ])
    def test_charged_singleton_is_counted_and_logged(self, headers, charged, caplog):
        resp = MagicMock(headers=headers, url="https://api.openalex.org/works/doi:10.1/x")
        with patch.object(openalex, "_reserve_budget", return_value=True) as reserve:
            openalex.account_singleton_cost(resp)
        assert reserve.called is charged
        assert ("singleton lookup" in caplog.text) is charged

    def test_mock_like_headers_are_ignored(self):
        with patch.object(openalex, "_reserve_budget") as reserve:
            openalex.account_singleton_cost(MagicMock())
        reserve.assert_not_called()

    def test_doi_lookup_and_id_refetch_check_the_cost(self):
        resp = MagicMock(status_code=404, headers={"x-ratelimit-cost-usd": "0.001"})
        session = MagicMock()
        session.get.return_value = resp
        with patch.object(openalex, "_get_session", return_value=session), \
             patch.object(openalex, "_reserve_budget", return_value=True) as reserve:
            assert openalex.lookup_by_doi("10.1257/aer.20181234") is None
            assert iv._fetch_single(session, "W111") is None
        assert reserve.call_count == 2


class TestScript:
    def _run(self, status_work, apply):
        from scripts import reverify_openalex_ids as script
        args = MagicMock(apply=apply, max_reresolve=5)
        with patch.object(iv, "get_missing_work_papers", return_value=[dict(PAPER)]) as get, \
             patch.object(iv, "_authors_for", return_value={39294: AUTHORS}), \
             patch.object(iv, "resolve_missing_work", return_value=status_work), \
             patch.object(iv, "replace_dead_id", return_value=True) as replace, \
             patch.object(iv, "apply_verdict") as apply_verdict, \
             patch.object(iv, "store_cached_works") as store, \
             patch.object(iv, "_title_owners", return_value={}):
            script._reresolve_missing(args)
        get.assert_called_once_with(5)
        return replace, apply_verdict, store

    def test_dry_run_writes_nothing(self, capsys):
        replace, apply_verdict, _ = self._run(("replacement", parsed("W222")), apply=False)
        replace.assert_not_called()
        apply_verdict.assert_not_called()
        assert "REPLACE  dead ID W111 -> W222" in capsys.readouterr().out

    def test_apply_replaces(self, capsys):
        replace, _, _ = self._run(("replacement", parsed("W222")), apply=True)
        replace.assert_called_once()
        assert "verified  replaced_dead_id" in capsys.readouterr().out

    def test_work_found_again_is_judged_normally(self, capsys):
        work = iv.compact_work({"id": "https://openalex.org/W111", "title": CHOYEROS, "type": "article",
                                "authorships": [{"author": {"display_name": "Jane Doe"}}]})
        _, apply_verdict, store = self._run(("exists", work), apply=True)
        store.assert_called_once()
        assert apply_verdict.call_args.args[2].verdict == "verified"

    def test_dry_run_reports_would_search(self, capsys):
        replace, apply_verdict, _ = self._run(("search_needed", None), apply=False)
        replace.assert_not_called()
        apply_verdict.assert_not_called()
        out = capsys.readouterr().out
        assert "--apply would try one title search" in out and "would_search_title" in out

    def test_dry_run_does_not_allow_the_search(self):
        from scripts import reverify_openalex_ids as script
        with patch.object(iv, "_authors_for", return_value={39294: AUTHORS}), \
             patch.object(iv, "resolve_missing_work", return_value=("missing", None)) as resolve:
            script._resolve_missing(dict(PAPER), MagicMock(apply=False))
            script._resolve_missing(dict(PAPER), MagicMock(apply=True))
        assert [c.kwargs["allow_search"] for c in resolve.call_args_list] == [False, True]

    def test_still_missing_stays_in_review(self, capsys):
        replace, apply_verdict, _ = self._run(("missing", None), apply=True)
        replace.assert_not_called()
        apply_verdict.assert_not_called()
        assert "review    work_not_found" in capsys.readouterr().out
