"""Tests for researcher deduplication: initial matching and merge logic."""
import pytest
from unittest.mock import patch, MagicMock
from backend.database.researchers import (
    first_name_is_initial_match,
    is_compatible_name,
    get_researcher_id,
    merge_researchers,
)
from backend.database.identity import strip_repeated_surname


class TestIsCompatibleName:
    """is_compatible_name matches initials, multi-initials, and prefix first names."""

    # --- single initial ---
    def test_initial_with_period(self):
        assert is_compatible_name("L.", "Liam") is True

    def test_initial_without_period(self):
        assert is_compatible_name("L", "Liam") is True

    def test_initial_case_insensitive(self):
        assert is_compatible_name("l.", "Liam") is True

    def test_initial_reversed(self):
        assert is_compatible_name("Liam", "L.") is True

    def test_different_initial(self):
        assert is_compatible_name("J.", "Liam") is False

    def test_both_initials_same(self):
        assert is_compatible_name("L.", "L") is True

    def test_both_initials_different(self):
        assert is_compatible_name("L.", "J.") is False

    # --- multi-initial ---
    def test_multi_initial_matches(self):
        assert is_compatible_name("M. F.", "Max Friedrich") is True

    def test_multi_initial_second_mismatch(self):
        assert is_compatible_name("M. J.", "Max Friedrich") is False

    def test_multi_initial_reversed(self):
        assert is_compatible_name("Max Friedrich", "M. F.") is True

    # --- prefix ---
    def test_prefix_match(self):
        assert is_compatible_name("Max", "Max Friedrich") is True

    def test_prefix_reversed(self):
        assert is_compatible_name("Max Friedrich", "Max") is True

    def test_prefix_mismatch(self):
        assert is_compatible_name("Michael", "Max Friedrich") is False

    # --- exact ---
    def test_exact_match(self):
        assert is_compatible_name("Max Friedrich", "Max Friedrich") is True

    def test_exact_case_insensitive(self):
        assert is_compatible_name("max", "Max") is True

    # --- mixed ---
    def test_initial_plus_full_token(self):
        assert is_compatible_name("M. Friedrich", "Max Friedrich") is True

    def test_full_plus_initial(self):
        assert is_compatible_name("Max F.", "Max Friedrich") is True

    # --- edge cases ---
    def test_empty_returns_false(self):
        assert is_compatible_name("", "Liam") is False

    def test_both_empty_returns_false(self):
        assert is_compatible_name("", "") is False

    def test_different_full_names(self):
        assert is_compatible_name("Michael", "Max") is False

    def test_three_token_prefix(self):
        assert is_compatible_name("Anna Maria", "Anna Maria Garcia") is True

    def test_three_token_mismatch(self):
        assert is_compatible_name("Anna Carlos", "Anna Maria Garcia") is False

    # --- compound initials (R.A., T.F., J.M.C.) ---
    def test_compound_initial_ra(self):
        assert is_compatible_name("R.A.", "Ronald A.") is True

    def test_compound_initial_tf(self):
        assert is_compatible_name("T.F.", "Tim F.") is True

    def test_compound_initial_jmc(self):
        assert is_compatible_name("J.M.C.", "João M.C.") is True

    def test_compound_initial_kl(self):
        assert is_compatible_name("K.L.", "Kai-Lung") is True

    def test_compound_initial_hj(self):
        assert is_compatible_name("H.-J.", "Hung-Ju") is True

    def test_compound_initial_ji(self):
        assert is_compatible_name("J.I.", "José Ignacio") is True

    # --- accent normalization ---
    def test_accent_match(self):
        assert is_compatible_name("Gérard", "Gerard") is True

    def test_accent_full_name(self):
        assert is_compatible_name("Andrés", "Andres") is True

    # --- hyphen-vs-space ---
    def test_hyphen_vs_space(self):
        assert is_compatible_name("Pei-Tha", "Pei Tha") is True

    def test_hyphen_vs_space_accent(self):
        assert is_compatible_name("Félix-Fernando", "Félix Fernando") is True

    def test_hyphen_prefix(self):
        assert is_compatible_name("Pierre-Emmanuel", "Pierre") is True


class TestFirstNameIsInitialMatch:
    """first_name_is_initial_match returns True when one name is a single-char
    initial (with or without period) matching the other's first character."""

    def test_initial_with_period_matches_full_name(self):
        assert first_name_is_initial_match("L.", "Liam") is True

    def test_initial_without_period_matches_full_name(self):
        assert first_name_is_initial_match("L", "Liam") is True

    def test_case_insensitive(self):
        assert first_name_is_initial_match("l.", "Liam") is True

    def test_reversed_order(self):
        assert first_name_is_initial_match("Liam", "L.") is True

    def test_exact_match_returns_false(self):
        assert first_name_is_initial_match("Liam", "Liam") is False

    def test_two_char_prefix_returns_false(self):
        assert first_name_is_initial_match("Li", "Liam") is False

    def test_different_initial_returns_false(self):
        assert first_name_is_initial_match("J.", "Liam") is False

    def test_both_initials_same_letter(self):
        assert first_name_is_initial_match("L.", "L") is True

    def test_both_initials_different_letter(self):
        assert first_name_is_initial_match("L.", "J.") is False

    def test_empty_string_returns_false(self):
        assert first_name_is_initial_match("", "Liam") is False

    def test_both_empty_returns_false(self):
        assert first_name_is_initial_match("", "") is False


class TestGetResearcherIdInitialTier:
    """Tier 1.5: initial matching in get_researcher_id()."""

    @patch("backend.database.researchers.fetch_all")
    @patch("backend.database.researchers.fetch_one")
    @patch("backend.database.researchers.execute_query")
    def test_initial_matches_single_candidate(self, mock_exec, mock_one, mock_all):
        """'L.' + existing 'Liam' with same last name -> returns existing id."""
        # Tier 1 exact match fails
        mock_one.side_effect = [None]
        # Tier 1.5 same-last-name query returns one candidate
        mock_all.return_value = [{"id": 49, "first_name": "L.", "last_name": "Wren-Lewis"}]
        # UPDATE first_name returns None (no lastrowid needed)
        mock_exec.return_value = None

        result = get_researcher_id("Liam", "Wren-Lewis")
        assert result == 49
        # Should have updated first_name to the longer name
        update_call = mock_exec.call_args
        assert "UPDATE researchers SET first_name" in update_call[0][0]
        assert "Liam" in update_call[0][1]

    @patch("backend.database.researchers._disambiguate_researcher")
    @patch("backend.database.researchers.fetch_all")
    @patch("backend.database.researchers.fetch_one")
    def test_multiple_initial_matches_falls_through(self, mock_one, mock_all, mock_disamb):
        """Multiple initial matches -> skip Tier 1.5, fall through to LLM."""
        mock_one.side_effect = [None, None]  # Tier 1 + Tier 2 fail
        mock_all.return_value = [
            {"id": 10, "first_name": "L.", "last_name": "Smith"},
            {"id": 20, "first_name": "Liam", "last_name": "Smith"},
        ]
        mock_disamb.return_value = 10

        result = get_researcher_id("L", "Smith")
        assert result == 10
        mock_disamb.assert_called_once()

    @patch("backend.database.researchers._disambiguate_researcher", return_value=None)
    @patch("backend.database.researchers.fetch_all")
    @patch("backend.database.researchers.fetch_one")
    @patch("backend.database.researchers.execute_query")
    def test_no_initial_match_falls_through_to_insert(self, mock_exec, mock_one, mock_all, mock_disamb):
        """No initial match and no LLM match -> inserts new researcher."""
        mock_one.side_effect = [None, None]  # Tier 1 + Tier 2 fail
        mock_all.return_value = [
            {"id": 10, "first_name": "John", "last_name": "Smith"},
        ]
        mock_exec.return_value = 99  # new id from INSERT

        result = get_researcher_id("Robert", "Smith")
        assert result == 99

    def test_supplied_connection_does_not_commit_insert(self):
        """Caller-owned transactions should not be committed inside get_researcher_id."""
        conn = MagicMock()
        cursor = MagicMock()
        cursor.fetchone.return_value = None  # Tier 1 exact match fails
        cursor.fetchall.return_value = []  # no same-last-name candidates
        cursor.lastrowid = 99
        conn.cursor.return_value = cursor

        result = get_researcher_id("Ada", "Lovelace", conn=conn)

        assert result == 99
        conn.commit.assert_not_called()
        executed = [call[0][0] for call in cursor.execute.call_args_list]
        assert any("INSERT INTO researchers" in q for q in executed)


class TestMergeResearchers:
    """merge_researchers transfers authorship, JEL codes, metadata, then deletes duplicate."""

    def _make_mock_conn(self):
        conn = MagicMock()
        cursor = MagicMock()
        conn.cursor.return_value = cursor
        return conn, cursor

    def test_transfers_authorship_and_deletes_duplicate(self):
        conn, cursor = self._make_mock_conn()
        cursor.fetchone.side_effect = [
            {"first_name": "L.", "last_name": "Smith", "affiliation": None,
             "description": None, "position": None, "openalex_author_id": None},
            {"first_name": "Liam", "last_name": "Smith", "affiliation": "Oxford",
             "description": "Economist", "position": "Prof", "openalex_author_id": "A123"},
        ]
        merge_researchers(10, 20, conn)

        executed = [call[0][0] for call in cursor.execute.call_args_list]
        # Should delete overlapping authorship
        assert any("DELETE FROM authorship" in q for q in executed)
        # Should update remaining authorship
        assert any("UPDATE authorship SET researcher_id" in q for q in executed)
        # Should transfer JEL codes
        assert any("UPDATE IGNORE researcher_jel_codes" in q for q in executed)
        # Should transfer follows (UPDATE IGNORE, matching JEL pattern)
        assert any("UPDATE IGNORE user_follows" in q for q in executed)
        # Should update first_name to longer
        assert any("UPDATE researchers SET first_name" in q for q in executed)
        # Should backfill metadata
        assert any("affiliation" in q and "UPDATE researchers" in q for q in executed)
        # Should delete duplicate
        assert any("DELETE FROM researchers WHERE id" in q for q in executed)
        # Should commit
        conn.commit.assert_called_once()

    def test_keeps_longer_first_name(self):
        conn, cursor = self._make_mock_conn()
        cursor.fetchone.side_effect = [
            {"first_name": "L.", "last_name": "Smith", "affiliation": None,
             "description": None, "position": None, "openalex_author_id": None},
            {"first_name": "Liam", "last_name": "Smith", "affiliation": None,
             "description": None, "position": None, "openalex_author_id": None},
        ]
        merge_researchers(10, 20, conn)

        # Find the UPDATE first_name call
        for call in cursor.execute.call_args_list:
            query = call[0][0]
            if "UPDATE researchers SET first_name" in query:
                params = call[0][1]
                assert params[0] == "Liam"  # longer name
                break
        else:
            pytest.fail("UPDATE researchers SET first_name was never called")

    def test_raises_if_canonical_equals_duplicate(self):
        conn, _ = self._make_mock_conn()
        with pytest.raises(ValueError, match="same"):
            merge_researchers(10, 10, conn)


class TestStripRepeatedSurname:
    """PR #249: LLM author splits like ["Peter Hull", "Hull"] must not keep the surname twice."""

    @pytest.mark.parametrize("first,last,expected", [
        ("Peter Hull", "Hull", "Peter"),
        ("Peter hull", "Hull", "Peter"),
        ("Ann Marie Smith-Jones", "Smith-Jones", "Ann Marie"),
        ("Ana Pérez", "Perez", "Ana"),
        ("Ana van der Berg", "van der Berg", "Ana"),
        ("Peter", "Hull", "Peter"),
        ("Hull", "Hull", "Hull"),            # nothing left -> keep as-is
        ("Hullman", "Hull", "Hullman"),
        ("Peter Hullman", "Hull", "Peter Hullman"),
        ("Hull Peter", "Hull", "Hull Peter"),  # only a trailing copy is removed
        ("", "Hull", ""),
    ])
    def test_cases(self, first, last, expected):
        assert strip_repeated_surname(first, last) == expected


class TestRepeatedSurnameNeverOverwritesName:
    @patch("backend.database.researchers.fetch_all")
    @patch("backend.database.researchers.fetch_one")
    @patch("backend.database.researchers.execute_query")
    def test_get_researcher_id_matches_exact_name_without_update(self, mock_exec, mock_one, mock_all):
        """["Peter Hull", "Hull"] resolves to the existing "Peter Hull" by exact match."""
        mock_one.side_effect = [{"id": 6330}]
        result = get_researcher_id("Peter Hull", "Hull")
        assert result == 6330
        assert mock_one.call_args_list[0][0][1] == ("Peter", "Hull")
        assert not any("SET first_name" in c[0][0] for c in mock_exec.call_args_list)

    @patch("backend.database.researchers.fetch_all")
    @patch("backend.database.researchers.fetch_one")
    @patch("backend.database.researchers.execute_query")
    def test_get_researcher_id_heals_stored_repeated_surname(self, mock_exec, mock_one, mock_all):
        mock_one.side_effect = [None]
        mock_all.return_value = [{"id": 6330, "first_name": "Peter Hull", "last_name": "Hull"}]
        assert get_researcher_id("Peter", "Hull") == 6330
        updates = [c[0][1] for c in mock_exec.call_args_list if "SET first_name" in c[0][0]]
        assert updates == [("Peter", 6330)]

    def test_merge_does_not_upgrade_to_repeated_surname(self):
        conn = MagicMock()
        cursor = MagicMock()
        conn.cursor.return_value = cursor
        cursor.fetchone.side_effect = [
            {"first_name": "Peter", "last_name": "Hull", "affiliation": None,
             "description": None, "position": None, "openalex_author_id": None},
            {"first_name": "Peter Hull", "last_name": "Hull", "affiliation": None,
             "description": None, "position": None, "openalex_author_id": None},
        ]
        merge_researchers(10, 20, conn)
        assert not any("SET first_name" in c[0][0] for c in cursor.execute.call_args_list)

    def test_merge_repairs_canonical_with_repeated_surname(self):
        conn = MagicMock()
        cursor = MagicMock()
        conn.cursor.return_value = cursor
        cursor.fetchone.side_effect = [
            {"first_name": "Peter Hull", "last_name": "Hull", "affiliation": None,
             "description": None, "position": None, "openalex_author_id": None},
            {"first_name": "P.", "last_name": "Hull", "affiliation": None,
             "description": None, "position": None, "openalex_author_id": None},
        ]
        merge_researchers(10, 20, conn)
        updates = [c[0][1] for c in cursor.execute.call_args_list if "SET first_name" in c[0][0]]
        assert updates == [("Peter", 10)]


class TestIsBadResearcherName:
    """is_bad_researcher_name rejects empty first names and initial-only last names."""

    def test_empty_first_name(self):
        from backend.database.researchers import is_bad_researcher_name
        assert is_bad_researcher_name("", "Smith") is True

    def test_whitespace_first_name(self):
        from backend.database.researchers import is_bad_researcher_name
        assert is_bad_researcher_name("  ", "Smith") is True

    def test_initial_only_last_name_with_period(self):
        from backend.database.researchers import is_bad_researcher_name
        assert is_bad_researcher_name("Eric", "A.") is True

    def test_initial_only_last_name_without_period(self):
        from backend.database.researchers import is_bad_researcher_name
        assert is_bad_researcher_name("David", "K") is True

    def test_empty_last_name(self):
        from backend.database.researchers import is_bad_researcher_name
        assert is_bad_researcher_name("John", "") is True

    def test_whitespace_last_name(self):
        from backend.database.researchers import is_bad_researcher_name
        assert is_bad_researcher_name("John", "  ") is True

    def test_valid_name(self):
        from backend.database.researchers import is_bad_researcher_name
        assert is_bad_researcher_name("John", "Smith") is False

    def test_short_but_valid_last_name(self):
        from backend.database.researchers import is_bad_researcher_name
        assert is_bad_researcher_name("Yi", "Li") is False

    def test_initial_first_name_is_ok(self):
        """Single-letter first names like 'J.' are fine — it's last names we reject."""
        from backend.database.researchers import is_bad_researcher_name
        assert is_bad_researcher_name("J.", "Smith") is False


    def test_placeholder_parts(self):
        """The model writes "null" for a missing name part (1,298 "<name> Null" rows)."""
        from backend.database.researchers import is_bad_researcher_name
        for first, last in (("A. Kovacs", "Null"), ("Jane", "null"), ("Null", "Maltby"),
                            ("None", "None"), ("Jane", " NONE "), ("Jane", '"null"'),
                            ("Jane", "undefined"), ("Jane", "N/A")):
            assert is_bad_researcher_name(first, last) is True, (first, last)

    def test_nan_is_a_real_name(self):
        from backend.database.researchers import is_bad_researcher_name
        assert is_bad_researcher_name("Nan", "Chen") is False
        assert is_bad_researcher_name("Li", "Nan") is False

    def test_nil_is_a_real_name(self):
        """Nil is a common Turkish given name and an occasional surname."""
        from backend.database.researchers import is_bad_researcher_name, is_null_name
        assert is_bad_researcher_name("Nil", "Demir") is False
        assert is_bad_researcher_name("Ayse", "Nil") is False
        assert is_null_name("Nil") is False

    def test_bylines_that_are_not_a_person_get_no_researcher(self):
        """A lone byline is split into given + surname (_split_author); for
        these the result must still be refused, or the records the repair
        hides would come back as new, visible ones."""
        from unittest.mock import patch
        from backend.database import researchers
        from backend.pipeline.paper_saver import _split_author
        bylines = ["ISW Consult GbR", "29 Others", "Smith Et Al.", "World Bank Group",
                   "Harvard University", "Monitoring of Essential Health Services Team", "//",
                   "Center for Global Development", "Research Centre Jülich", "McKinsey & Company",
                   "Anged (asociación Nacional de Grandes Empresas de Distribución)",
                   "Federación Nacional de Mujeres Trabajadoras (FENAMUTRA)"]
        with patch.object(researchers, "fetch_one") as fetch_one, \
             patch.object(researchers, "execute_query") as insert:
            for byline in bylines:
                first, last = _split_author([byline, "null"])
                assert researchers.get_researcher_id(first, last) is None, byline
                assert researchers.get_researcher_id(*_split_author([byline])) is None, byline
        fetch_one.assert_not_called()
        insert.assert_not_called()

    def test_real_names_with_odd_characters_are_kept(self):
        from backend.database.researchers import is_bad_researcher_name
        for first, last in (("Battal", "Do&an"), ("Mich&le", "Dupont"), ("Yuan (Michael)", "Zhang"),
                            ("Jane", "Smith*"), ("Steffen", "Bank"), ("Mary", "Center"),
                            ("Jane", "Ng"), ("Ali", "Öz")):
            assert is_bad_researcher_name(first, last) is False, (first, last)

    def test_last_name_is_not_a_single_latin_letter_or_letterless(self):
        from backend.database.researchers import is_bad_researcher_name
        assert is_bad_researcher_name("Jane", "-") is True
        assert is_bad_researcher_name("Jane", "O.") is True
        assert is_bad_researcher_name("Jane", "..") is True

    def test_single_character_cjk_and_hangul_surnames_are_names(self):
        from backend.database.researchers import is_bad_researcher_name
        assert is_bad_researcher_name("Wei", "王") is False
        assert is_bad_researcher_name("Min-jun", "김") is False
        assert is_bad_researcher_name("伟", "王") is False

    def test_numeric_html_entities_are_repaired_before_the_guard(self):
        """The model copies "Jos&#233;"; its digits must not get the name refused."""
        from unittest.mock import patch
        from backend.database import researchers
        for first in ("Jos&#233;", "Jos&#xE9;", "Jos&eacute;"):
            with patch.object(researchers, "fetch_one",
                              return_value={"id": 7, "n": 1, "ids": "7"}) as fetch_one:
                assert researchers.get_researcher_id(first, "Garcia") == 7, first
            assert fetch_one.call_args[0][1] == ("José", "Garcia")
        asked = []
        with patch.object(researchers, "fetch_one", return_value=None), \
             patch.object(researchers, "fetch_all", side_effect=lambda sql, params=None: asked.append(params) or []):
            with researchers.disambiguation_prefetch():
                researchers.prefetch_disambiguation("Jos&#233;", "Garc&#237;a")
        assert asked == [("García",)]  # reached the candidate lookup, repaired


class TestSplitFullName:
    def test_splits_given_names_from_surname(self):
        from backend.database.researchers import split_full_name
        assert split_full_name("A. Kovacs") == ("A.", "Kovacs")
        assert split_full_name("Mary Jane Smith") == ("Mary Jane", "Smith")
        assert split_full_name("Ludwig van Beethoven") == ("Ludwig", "van Beethoven")
        assert split_full_name("Maria de la Cruz") == ("Maria", "de la Cruz")

    def test_needs_two_words(self):
        from backend.database.researchers import split_full_name
        assert split_full_name("Liina") is None
        assert split_full_name("  ") is None

    def test_surname_with_a_particle_is_not_split(self):
        from backend.database.researchers import split_full_name
        for surname in ("de Frahan", "Di Maro", "El Kadi", "van der List", "von Zedtwitz"):
            assert split_full_name(surname) is None, surname
        assert split_full_name("Cuong Le Van") == ("Cuong", "Le Van")

    def test_connector_joins_two_surnames(self):
        from backend.database.researchers import split_full_name
        assert split_full_name("Guillem Foucault i Llopart") == ("Guillem", "Foucault i Llopart")
        assert split_full_name("José Ortega y Gasset") == ("José", "Ortega y Gasset")
        assert split_full_name("Maria da Silva e Costa") == ("Maria", "da Silva e Costa")

    def test_capital_single_letter_is_an_initial_not_a_connector(self):
        from backend.database.researchers import split_full_name
        assert split_full_name("James E Rauch") == ("James E", "Rauch")
        assert split_full_name("Ming Y Chen") == ("Ming Y", "Chen")
        assert split_full_name("Sandra I McCoy") == ("Sandra I", "McCoy")

    def test_capital_single_letter_later_is_still_an_initial(self):
        from backend.database.researchers import split_full_name
        assert split_full_name("Mary Ann E Smith") == ("Mary Ann E", "Smith")
        assert split_full_name("Kai Wing Y Chan") == ("Kai Wing Y", "Chan")
        assert split_full_name("Jean Paul E Dupont") == ("Jean Paul E", "Dupont")

    def test_saint_starts_a_surname(self):
        from backend.database.researchers import split_full_name
        assert split_full_name("Travis St. Clair") == ("Travis", "St. Clair")
        assert split_full_name("Marie Ste. Croix") == ("Marie", "Ste. Croix")
        assert split_full_name("Md. S. Islam") == ("Md. S.", "Islam")


class TestSplitAuthor:
    """paper_saver._split_author drops placeholder parts instead of storing them."""

    def test_null_surname_splits_the_full_name(self):
        from backend.pipeline.paper_saver import _split_author
        assert _split_author(["A. Kovacs", "null"]) == ("A.", "Kovacs")
        assert _split_author(["Peter van der Berg", "None"]) == ("Peter", "van der Berg")

    def test_null_given_name_leaves_a_surname_only(self):
        from backend.pipeline.paper_saver import _split_author
        assert _split_author(["null", "Maltby"]) == ("", "Maltby")
        assert _split_author(["Liina", "null"]) == ("", "Liina")
        assert _split_author(["null", "null"]) == ("", "")
        assert _split_author(["de Frahan", "null"]) == ("", "de Frahan")

    def test_ordinary_authors_unchanged(self):
        from backend.pipeline.paper_saver import _split_author
        assert _split_author(["Peter Hull", "Hull"]) == ("Peter", "Hull")
        assert _split_author(["Jane", "Smith"]) == ("Jane", "Smith")
        assert _split_author(["Smith"]) == ("", "Smith")
        assert _split_author(["Mary", "Jane", "Smith"]) == ("Mary Jane", "Smith")
        assert _split_author(["Nan", "Chen"]) == ("Nan", "Chen")


class TestGetResearcherIdNameGuard:
    """get_researcher_id returns None for bad names instead of inserting."""

    @patch("backend.database.researchers._disambiguate_researcher", return_value=None)
    @patch("backend.database.researchers.fetch_all", return_value=[])
    @patch("backend.database.researchers.fetch_one", return_value=None)
    @patch("backend.database.researchers.execute_query")
    def test_rejects_empty_first_name(self, mock_exec, mock_one, mock_all, mock_disamb):
        result = get_researcher_id("", "Anastakis")
        assert result is None
        mock_exec.assert_not_called()

    @patch("backend.database.researchers._disambiguate_researcher", return_value=None)
    @patch("backend.database.researchers.fetch_all", return_value=[])
    @patch("backend.database.researchers.fetch_one", return_value=None)
    @patch("backend.database.researchers.execute_query")
    def test_rejects_initial_last_name(self, mock_exec, mock_one, mock_all, mock_disamb):
        result = get_researcher_id("Eric", "A.")
        assert result is None
        mock_exec.assert_not_called()

    @patch("backend.database.researchers.fetch_all", return_value=[])
    @patch("backend.database.researchers.fetch_one", return_value=None)
    @patch("backend.database.researchers.execute_query", return_value=99)
    def test_allows_valid_name(self, mock_exec, mock_one, mock_all):
        result = get_researcher_id("John", "Smith")
        assert result == 99
