"""Unit tests for new query functions in database/researchers.py.

Mocks database.researchers.fetch_all and database.researchers.fetch_one so no
real DB is required.
"""
import os

os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_USER", "test")
os.environ.setdefault("DB_PASSWORD", "test")
os.environ.setdefault("DB_NAME", "test_econ_newsfeed")
os.environ.setdefault("GOOGLE_API_KEY", "test-google-key")
os.environ.setdefault("SCRAPE_API_KEY", "test-key")

from unittest.mock import MagicMock, patch
import pytest


# ---------------------------------------------------------------------------
# get_urls_for_researchers
# ---------------------------------------------------------------------------

class TestGetUrlsForResearchers:
    def test_empty_input_returns_empty_dict(self):
        from backend.database.researchers import get_urls_for_researchers
        result = get_urls_for_researchers([])
        assert result == {}

    def test_groups_by_researcher_id(self):
        rows = [
            {"researcher_id": 1, "id": 10, "page_type": "home", "url": "https://alice.com"},
            {"researcher_id": 1, "id": 11, "page_type": "cv", "url": "https://alice.com/cv"},
            {"researcher_id": 2, "id": 20, "page_type": "home", "url": "https://bob.com"},
        ]
        with patch("backend.database.researchers.fetch_all", return_value=rows):
            from backend.database.researchers import get_urls_for_researchers
            result = get_urls_for_researchers([1, 2])

        assert len(result[1]) == 2
        assert result[1][0] == {"id": 10, "page_type": "home", "url": "https://alice.com"}
        assert result[1][1] == {"id": 11, "page_type": "cv", "url": "https://alice.com/cv"}
        assert len(result[2]) == 1
        assert result[2][0] == {"id": 20, "page_type": "home", "url": "https://bob.com"}

    def test_sql_uses_parameterized_in_clause(self):
        with patch("backend.database.researchers.fetch_all", return_value=[]) as mock_fetch:
            from backend.database.researchers import get_urls_for_researchers
            get_urls_for_researchers([3, 7, 9])

        sql, params = mock_fetch.call_args[0]
        assert "IN (%s,%s,%s)" in sql
        assert params == (3, 7, 9)

    def test_researcher_with_no_urls_returns_empty_list(self):
        with patch("backend.database.researchers.fetch_all", return_value=[]):
            from backend.database.researchers import get_urls_for_researchers
            result = get_urls_for_researchers([42])
        assert result == {42: []}

    def test_returns_id_page_type_url_fields(self):
        rows = [
            {"researcher_id": 5, "id": 99, "page_type": "home", "url": "https://example.com"},
        ]
        with patch("backend.database.researchers.fetch_all", return_value=rows):
            from backend.database.researchers import get_urls_for_researchers
            result = get_urls_for_researchers([5])
        assert result[5][0] == {"id": 99, "page_type": "home", "url": "https://example.com"}


# ---------------------------------------------------------------------------
# get_pub_counts_for_researchers
# ---------------------------------------------------------------------------

class TestGetPubCountsForResearchers:
    def test_empty_input_returns_empty_dict(self):
        from backend.database.researchers import get_pub_counts_for_researchers
        result = get_pub_counts_for_researchers([])
        assert result == {}

    def test_groups_by_researcher_id(self):
        rows = [
            {"researcher_id": 1, "cnt": 5},
            {"researcher_id": 2, "cnt": 12},
        ]
        with patch("backend.database.researchers.fetch_all", return_value=rows):
            from backend.database.researchers import get_pub_counts_for_researchers
            result = get_pub_counts_for_researchers([1, 2, 3])

        assert result[1] == 5
        assert result[2] == 12
        # researcher 3 has no rows — defaults to 0
        assert result[3] == 0

    def test_missing_ids_default_to_zero(self):
        with patch("backend.database.researchers.fetch_all", return_value=[]):
            from backend.database.researchers import get_pub_counts_for_researchers
            result = get_pub_counts_for_researchers([10, 11])
        assert result == {10: 0, 11: 0}

    def test_sql_uses_group_by(self):
        with patch("backend.database.researchers.fetch_all", return_value=[]) as mock_fetch:
            from backend.database.researchers import get_pub_counts_for_researchers
            get_pub_counts_for_researchers([1, 2])

        sql, params = mock_fetch.call_args[0]
        assert "GROUP BY researcher_id" in sql
        assert "authorship" in sql
        assert params == (1, 2)

    def test_sql_uses_parameterized_in_clause(self):
        with patch("backend.database.researchers.fetch_all", return_value=[]) as mock_fetch:
            from backend.database.researchers import get_pub_counts_for_researchers
            get_pub_counts_for_researchers([4, 5])

        sql, params = mock_fetch.call_args[0]
        assert "IN (%s,%s)" in sql


# ---------------------------------------------------------------------------
# get_fields_for_researchers
# ---------------------------------------------------------------------------

class TestGetFieldsForResearchers:
    def test_empty_input_returns_empty_dict(self):
        from backend.database.researchers import get_fields_for_researchers
        result = get_fields_for_researchers([])
        assert result == {}

    def test_groups_by_researcher_id(self):
        rows = [
            {"researcher_id": 1, "id": 100, "name": "Labor Economics", "slug": "labor"},
            {"researcher_id": 1, "id": 101, "name": "Macro", "slug": "macro"},
            {"researcher_id": 2, "id": 102, "name": "Finance", "slug": "finance"},
        ]
        with patch("backend.database.researchers.fetch_all", return_value=rows):
            from backend.database.researchers import get_fields_for_researchers
            result = get_fields_for_researchers([1, 2])

        assert len(result[1]) == 2
        assert result[1][0] == {"id": 100, "name": "Labor Economics", "slug": "labor"}
        assert result[2][0] == {"id": 102, "name": "Finance", "slug": "finance"}

    def test_researcher_with_no_fields_returns_empty_list(self):
        with patch("backend.database.researchers.fetch_all", return_value=[]):
            from backend.database.researchers import get_fields_for_researchers
            result = get_fields_for_researchers([7])
        assert result == {7: []}

    def test_sql_joins_research_fields_and_orders_by_name(self):
        with patch("backend.database.researchers.fetch_all", return_value=[]) as mock_fetch:
            from backend.database.researchers import get_fields_for_researchers
            get_fields_for_researchers([1, 2, 3])

        sql, params = mock_fetch.call_args[0]
        assert "research_fields" in sql
        assert "researcher_fields" in sql
        assert "ORDER BY rf.name" in sql
        assert params == (1, 2, 3)

    def test_sql_uses_parameterized_in_clause(self):
        with patch("backend.database.researchers.fetch_all", return_value=[]) as mock_fetch:
            from backend.database.researchers import get_fields_for_researchers
            get_fields_for_researchers([8, 9])

        sql, params = mock_fetch.call_args[0]
        assert "IN (%s,%s)" in sql


# ---------------------------------------------------------------------------
# get_researcher_detail
# ---------------------------------------------------------------------------

class TestGetResearcherDetail:
    def test_returns_row_when_found(self):
        expected = {
            "id": 1, "first_name": "Alice", "last_name": "Smith",
            "position": "Professor", "affiliation": "MIT", "description": "Economist.",
        }
        with patch("backend.database.researchers.fetch_one", return_value=expected):
            from backend.database.researchers import get_researcher_detail
            result = get_researcher_detail(1)
        assert result == expected

    def test_returns_none_when_not_found(self):
        with patch("backend.database.researchers.fetch_one", return_value=None):
            from backend.database.researchers import get_researcher_detail
            result = get_researcher_detail(999)
        assert result is None

    def test_sql_selects_all_expected_columns(self):
        with patch("backend.database.researchers.fetch_one", return_value=None) as mock_fetch:
            from backend.database.researchers import get_researcher_detail
            get_researcher_detail(42)

        sql, params = mock_fetch.call_args[0]
        for col in ("id", "first_name", "last_name", "position", "affiliation", "description"):
            assert col in sql, f"Column {col!r} missing from SQL"
        assert params == (42,)

    def test_sql_filters_by_researcher_id(self):
        with patch("backend.database.researchers.fetch_one", return_value=None) as mock_fetch:
            from backend.database.researchers import get_researcher_detail
            get_researcher_detail(7)

        sql, params = mock_fetch.call_args[0]
        assert "WHERE r.id = %s" in sql
        assert params == (7,)


# ---------------------------------------------------------------------------
# get_researcher_papers
# ---------------------------------------------------------------------------

class TestGetResearcherPapers:
    def test_returns_list_of_papers(self):
        rows = [
            {"id": 1, "title": "Paper A", "year": "2024", "venue": "AER",
             "source_url": "http://x.com", "discovered_at": None, "status": "published",
             "draft_url": None, "abstract": None, "draft_url_status": None, "doi": None},
        ]
        with patch("backend.database.researchers.fetch_all", return_value=rows):
            from backend.database.researchers import get_researcher_papers
            result = get_researcher_papers(1)
        assert result == rows

    def test_returns_empty_list_when_no_papers(self):
        with patch("backend.database.researchers.fetch_all", return_value=[]):
            from backend.database.researchers import get_researcher_papers
            result = get_researcher_papers(42)
        assert result == []

    def test_sql_joins_authorship_and_filters_by_researcher(self):
        with patch("backend.database.researchers.fetch_all", return_value=[]) as mock_fetch:
            from backend.database.researchers import get_researcher_papers
            get_researcher_papers(5)

        sql, params = mock_fetch.call_args[0]
        assert "authorship" in sql
        assert "a.researcher_id = %s" in sql
        assert params == (5,)

    def test_sql_orders_by_discovered_at_desc(self):
        with patch("backend.database.researchers.fetch_all", return_value=[]) as mock_fetch:
            from backend.database.researchers import get_researcher_papers
            get_researcher_papers(5)

        sql, _ = mock_fetch.call_args[0]
        assert "ORDER BY p.discovered_at DESC" in sql

    def test_sql_selects_expected_columns(self):
        with patch("backend.database.researchers.fetch_all", return_value=[]) as mock_fetch:
            from backend.database.researchers import get_researcher_papers
            get_researcher_papers(1)

        sql, _ = mock_fetch.call_args[0]
        for col in ("id", "title", "year", "venue", "source_url", "discovered_at",
                    "status", "draft_url", "abstract", "draft_url_status", "doi"):
            assert col in sql, f"Column {col!r} missing from SQL"


# ---------------------------------------------------------------------------
# search_researchers
# ---------------------------------------------------------------------------

class TestSearchResearchers:
    """Tests for search_researchers dynamic SQL builder."""

    def _call(self, mock_rows=None, **kwargs):
        """Helper: call search_researchers with mocked fetch_one + fetch_all."""
        if mock_rows is None:
            mock_rows = []
        count_result = {'cnt': len(mock_rows)}
        with patch("backend.database.researchers.fetch_one", return_value=count_result), \
             patch("backend.database.researchers.fetch_all", return_value=mock_rows) as mock_fetch:
            from backend.database.researchers import search_researchers
            result = search_researchers(**kwargs)
        return result, mock_fetch

    def test_no_filters_returns_all(self):
        rows = [{"id": 1, "first_name": "Alice", "last_name": "Smith",
                 "position": "Prof", "affiliation": "MIT", "description": None}]
        (result_rows, total), mock_fetch = self._call(mock_rows=rows)
        assert total == 1
        assert result_rows == rows

    def test_empty_results_returns_zero_total(self):
        (rows, total), _ = self._call()
        assert rows == []
        assert total == 0

    def test_base_condition_openalex_or_urls_always_present(self):
        (_, _), mock_fetch = self._call()
        sql, _ = mock_fetch.call_args[0]
        assert "openalex_author_id IS NOT NULL" in sql
        assert "researcher_urls" in sql

    def test_base_condition_requires_at_least_one_publication(self):
        (_, _), mock_fetch = self._call()
        sql, _ = mock_fetch.call_args[0]
        assert "authorship" in sql

    def test_base_condition_initials_guard_always_present(self):
        (_, _), mock_fetch = self._call()
        sql, _ = mock_fetch.call_args[0]
        assert "REGEXP_LIKE(TRIM(r.first_name)" in sql
        assert "REGEXP_LIKE(TRIM(r.last_name)" in sql

    def test_base_condition_regexp_filter_always_present(self):
        (_, _), mock_fetch = self._call()
        sql, _ = mock_fetch.call_args[0]
        assert "REGEXP" in sql

    def test_institution_filter_adds_like_condition(self):
        (_, _), mock_fetch = self._call(institution="MIT")
        sql, params = mock_fetch.call_args[0]
        assert "r.affiliation LIKE %s" in sql
        assert any("MIT" in str(p) for p in params)

    def test_position_filter_adds_like_condition(self):
        (_, _), mock_fetch = self._call(position="Professor")
        sql, params = mock_fetch.call_args[0]
        assert "r.position LIKE %s" in sql
        assert any("Professor" in str(p) for p in params)

    def test_preset_top20_adds_dept_keywords(self):
        (_, _), mock_fetch = self._call(preset="top20")
        sql, params = mock_fetch.call_args[0]
        # Whole-word department matching, not substring LIKEs
        assert "r.affiliation LIKE %s" not in sql
        assert "REGEXP_LIKE" in sql
        from backend.database.top_presets import TOP20_DEPARTMENT_PATTERN
        assert TOP20_DEPARTMENT_PATTERN in params and "(mit|" in TOP20_DEPARTMENT_PATTERN

    def test_field_slug_single_uses_equals(self):
        (_, _), mock_fetch = self._call(field_slug="labor")
        sql, params = mock_fetch.call_args[0]
        assert "f.slug = %s" in sql
        assert "f.slug IN" not in sql
        assert "labor" in params

    def test_field_slug_multiple_uses_in_clause(self):
        (_, _), mock_fetch = self._call(field_slug="labor, macro")
        sql, params = mock_fetch.call_args[0]
        assert "f.slug IN (%s,%s)" in sql
        assert "labor" in params
        assert "macro" in params

    def test_field_slug_joins_research_fields(self):
        (_, _), mock_fetch = self._call(field_slug="finance")
        sql, _ = mock_fetch.call_args[0]
        assert "researcher_fields" in sql
        assert "research_fields" in sql

    def _call_search(self, matches, page_rows, **kwargs):
        """search_researchers with a stubbed name index and mocked SQL."""
        from backend.database.researcher_index import SearchResult
        index = MagicMock()
        index.search.return_value = SearchResult(tuple(matches))
        with patch("backend.database.researchers._name_index", return_value=index), \
             patch("backend.database.researchers.fetch_one") as mock_count, \
             patch("backend.database.researchers.fetch_all", side_effect=page_rows) as mock_fetch:
            from backend.database.researchers import search_researchers
            result = search_researchers(**kwargs)
        mock_count.assert_not_called()  # the index supplies the total
        return result, mock_fetch, index

    def test_search_pages_index_ranking_and_keeps_guards(self):
        """The index orders the ids; SQL only loads the requested page."""
        from backend.database.researcher_index import Match
        matches = [Match(3, 100), Match(9, 75), Match(4, 30), Match(5, 20, similar=True)]
        db_rows = [{"id": i, "first_name": "F", "last_name": f"L{i}", "position": None,
                    "affiliation": None, "description": None} for i in (4, 9)]
        (rows, total), mock_fetch, index = self._call_search(
            matches, [db_rows], search="Thomas Rieger", offset=1, limit=2,
        )
        index.search.assert_called_once_with("Thomas Rieger", listed_only=True)
        assert total == 4
        assert [(r["id"], r["match"]) for r in rows] == [(9, "name"), (4, "affiliation")]
        sql, params = mock_fetch.call_args[0]
        assert "EXISTS (SELECT 1 FROM authorship" in sql
        assert "LIMIT" not in sql and " LIKE " not in sql  # no name LIKE scan
        assert list(params[-2:]) == [9, 4]
        assert sql.count("%s") == len(params)

    def test_search_skips_rows_that_no_longer_pass_the_guards(self):
        from backend.database.researcher_index import Match
        (rows, total), _, _ = self._call_search(
            [Match(1, 95), Match(2, 95)],
            [[{"id": 2, "first_name": "A", "last_name": "B", "position": None,
               "affiliation": None, "description": None}]],
            search="B",
        )
        assert [r["id"] for r in rows] == [2]
        assert total == 2

    def test_search_with_filters_checks_ranked_ids_in_sql(self):
        """Institution etc. are applied by SQL to the index's candidates, in order."""
        from backend.database.researcher_index import Match
        matches = [Match(i, 95) for i in (5, 6, 7)]
        page = [{"id": i, "first_name": "F", "last_name": "L", "position": None,
                 "affiliation": "MIT", "description": None} for i in (5, 7)]
        (rows, total), mock_fetch, _ = self._call_search(
            matches, [[{"id": 7}, {"id": 5}], page], search="L", institution="MIT",
        )
        assert total == 2
        assert [r["id"] for r in rows] == [5, 7]
        filter_sql, filter_params = mock_fetch.call_args_list[0][0]
        assert "r.affiliation LIKE %s" in filter_sql
        assert list(filter_params[-3:]) == [5, 6, 7]

    def test_search_without_matches_runs_no_sql(self):
        (rows, total), mock_fetch, _ = self._call_search([], [], search="zzzz")
        assert rows == [] and total == 0
        mock_fetch.assert_not_called()

    def test_punctuation_only_search_lists_alphabetically(self):
        (rows, total), mock_fetch = self._call(search=" %_ ")
        sql, _ = mock_fetch.call_args[0]
        assert "ORDER BY r.last_name, r.first_name" in sql

    def test_pagination_params_are_last_in_tuple(self):
        """LIMIT and OFFSET must be the final params."""
        (_, _), mock_fetch = self._call(institution="Harvard", limit=10, offset=20)
        _, params = mock_fetch.call_args[0]
        assert params[-2] == 10
        assert params[-1] == 20

    def test_count_query_separate_from_main(self):
        """COUNT is via a separate fetch_one call, not a window function."""
        with patch("backend.database.researchers.fetch_one", return_value={'cnt': 0}) as mock_count, \
             patch("backend.database.researchers.fetch_all", return_value=[]):
            from backend.database.researchers import search_researchers
            _, total = search_researchers()
        count_sql, _ = mock_count.call_args[0]
        assert "COUNT(*)" in count_sql
        assert "OVER" not in count_sql

    def test_order_by_last_name_first_name(self):
        (_, _), mock_fetch = self._call()
        sql, _ = mock_fetch.call_args[0]
        assert "ORDER BY r.last_name, r.first_name" in sql

    def test_escape_like_helper(self):
        from backend.database.researchers import _escape_like
        assert _escape_like("50% off") == "50\\% off"
        assert _escape_like("a_b") == "a\\_b"
        assert _escape_like("a\\b") == "a\\\\b"

    def test_escape_fulltext_helper(self):
        from backend.database.search_helpers import escape_fulltext as _escape_fulltext
        assert _escape_fulltext("+inflation -recession") == "inflation recession"
        assert _escape_fulltext('"monetary policy"') == "monetary policy"

    def test_where_clause_present_when_filters_active(self):
        (_, _), mock_fetch = self._call(institution="Princeton")
        sql, _ = mock_fetch.call_args[0]
        assert "WHERE" in sql

    def test_base_conditions_always_in_where(self):
        """Even with no user filters, WHERE is present for base conditions."""
        (_, _), mock_fetch = self._call()
        sql, _ = mock_fetch.call_args[0]
        assert "WHERE" in sql


# ---------------------------------------------------------------------------
# get_urls_needing_extraction
# ---------------------------------------------------------------------------

class TestGetUrlsNeedingExtraction:
    def test_queries_active_urls_with_hash_mismatch(self):
        from backend.database.researchers import get_urls_needing_extraction
        rows = [{"id": 1, "researcher_id": 10, "url": "https://a.com", "page_type": "PUBLICATIONS",
                 "never_extracted": 1}]
        # Calls: cooled-down pages (none), the queue itself, wait times.
        with patch("backend.database.researchers.fetch_all",
                   side_effect=[[], rows, [{"url_id": 1, "pending_since": None}]]) as mock_fetch, \
             patch("backend.database.extraction_queue.researcher_signals",
                   return_value=(frozenset(), frozenset())):
            result = get_urls_needing_extraction()
        assert result == rows
        query = next(c[0][0] for c in mock_fetch.call_args_list if "FROM researcher_urls" in c[0][0])
        assert "is_active = TRUE" in query
        assert "content_hash IS NOT NULL" in query
        assert "extracted_hash IS NULL" in query
        assert "extracted_hash != hc.content_hash" in query

    def test_package_reexports_it(self):
        """Callers import from `backend.database` directly (the facade is gone)."""
        import backend.database
        assert hasattr(backend.database, "get_urls_needing_extraction")
