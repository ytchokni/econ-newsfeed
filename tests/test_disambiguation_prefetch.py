"""LLM author disambiguation runs before the save transaction, not inside it."""
from contextlib import contextmanager
from unittest.mock import patch

from backend.database import researchers
from backend.pipeline.paper_saver import PaperSaver

CANDIDATES = [{"id": 1, "first_name": "John", "last_name": "Smith"},
              {"id": 2, "first_name": "Jane", "last_name": "Smith"}]


def _fake_lookup(exact=None):
    def fetch_one(sql, params=None):
        return exact
    def fetch_all(sql, params=None):
        return CANDIDATES
    return fetch_one, fetch_all


def test_prefetched_answer_is_reused_without_a_second_call():
    fetch_one, fetch_all = _fake_lookup()
    with patch.object(researchers, "fetch_one", side_effect=fetch_one), \
         patch.object(researchers, "fetch_all", side_effect=fetch_all), \
         patch.object(researchers, "_ask_disambiguation", return_value=2) as ask:
        with researchers.disambiguation_prefetch():
            researchers.prefetch_disambiguation("J.", "Smith")
            assert ask.call_count == 1
            assert researchers._disambiguate_researcher("J.", "Smith", CANDIDATES) == 2
            assert ask.call_count == 1  # served from the prefetch
        # Outside the prefetch scope the model is asked again.
        researchers._disambiguate_researcher("J.", "Smith", CANDIDATES)
        assert ask.call_count == 2


def test_changed_candidates_miss_the_prefetch():
    fetch_one, fetch_all = _fake_lookup()
    with patch.object(researchers, "fetch_one", side_effect=fetch_one), \
         patch.object(researchers, "fetch_all", side_effect=fetch_all), \
         patch.object(researchers, "_ask_disambiguation", return_value=None) as ask:
        with researchers.disambiguation_prefetch():
            researchers.prefetch_disambiguation("J.", "Smith")
            researchers._disambiguate_researcher("J.", "Smith", CANDIDATES + [{"id": 3, "first_name": "Joe", "last_name": "Smith"}])
        assert ask.call_count == 2


def test_exact_match_needs_no_model_call():
    fetch_one, fetch_all = _fake_lookup(exact={"id": 9})
    with patch.object(researchers, "fetch_one", side_effect=fetch_one), \
         patch.object(researchers, "fetch_all", side_effect=fetch_all), \
         patch.object(researchers, "_ask_disambiguation") as ask:
        with researchers.disambiguation_prefetch():
            researchers.prefetch_disambiguation("John", "Smith")
    ask.assert_not_called()


def test_save_publications_prefetches_before_opening_its_transaction():
    order = []

    @contextmanager
    def fake_connection():
        order.append("transaction")
        raise RuntimeError("stop here")
        yield

    pubs = [{"title": "A paper", "authors": [["Jo", "Smith"], ["Ann", "Lee"]]}]
    with patch("backend.pipeline.paper_saver.prefetch_disambiguation",
               side_effect=lambda f, l: order.append(f"prefetch {f} {l}")), \
         patch("backend.pipeline.paper_saver.get_connection", side_effect=fake_connection):
        try:
            PaperSaver.save_publications("https://x.org", pubs)
        except RuntimeError:
            pass
    assert order == ["prefetch Jo Smith", "prefetch Ann Lee", "transaction"]


def _lookup(candidates):
    return (lambda sql, params=None: None), (lambda sql, params=None: candidates)


def test_model_sees_only_candidates_with_the_same_initial_or_a_strong_match():
    candidates = [{"id": 1, "first_name": "John", "last_name": "Wang"},
                  {"id": 2, "first_name": "Jane", "last_name": "Wang"},
                  {"id": 3, "first_name": "Mary", "last_name": "Wang"},
                  {"id": 4, "first_name": "Yi", "last_name": "Wang"}]
    assert [c["id"] for c in researchers._llm_candidates("J.", "Wang", candidates)] == [1, 2]
    # Two full names that only share a letter are different people.
    jays = [{"id": 7, "first_name": "Jian", "last_name": "Wang"},
            {"id": 8, "first_name": "J.", "last_name": "Wang"},
            {"id": 9, "first_name": "Jun", "last_name": "Wang"},
            {"id": 10, "first_name": "Jun Hao", "last_name": "Wang"}]
    assert [c["id"] for c in researchers._llm_candidates("Jun", "Wang", jays)] == [8, 9, 10]
    # A short form is left to the model: "Sam" may be Samir, "Jun" may be Junjie.
    assert _ids("Sam", "Steinhardt", [{"id": 1, "first_name": "Samir", "last_name": "Steinhardt"},
                                      {"id": 2, "first_name": "Sandra", "last_name": "Steinhardt"}]) == [1]
    nick = [{"id": 5, "first_name": "William", "last_name": "Baumol"},
            {"id": 6, "first_name": "Mary", "last_name": "Baumol"}]
    assert [c["id"] for c in researchers._llm_candidates("Bill", "Baumol", nick)] == [5]


def test_no_plausible_candidate_means_no_model_call_and_a_new_researcher():
    fetch_one, fetch_all = _lookup(CANDIDATES)
    with patch.object(researchers, "fetch_one", side_effect=fetch_one), \
         patch.object(researchers, "fetch_all", side_effect=fetch_all), \
         patch.object(researchers, "execute_query", return_value=77) as insert, \
         patch.object(researchers, "_ask_disambiguation") as ask:
        with researchers.disambiguation_prefetch():
            researchers.prefetch_disambiguation("Mary", "Smith")
        assert researchers.get_researcher_id("Mary", "Smith") == 77
    ask.assert_not_called()
    assert "INSERT INTO researchers" in insert.call_args[0][0]


def test_prefetch_asks_nothing_that_the_nickname_tier_resolves():
    """Tier 2.5 matches "Andy" to Andrew with same_person; the prefetch used
    a stricter test and paid for a model answer nobody read."""
    candidates = [{"id": 1, "first_name": "Andrew", "last_name": "Smith"},
                  {"id": 2, "first_name": "Jane", "last_name": "Smith"}]
    fetch_one, fetch_all = _lookup(candidates)
    with patch.object(researchers, "fetch_one", side_effect=fetch_one), \
         patch.object(researchers, "fetch_all", side_effect=fetch_all), \
         patch.object(researchers, "_ask_disambiguation") as ask:
        with researchers.disambiguation_prefetch():
            researchers.prefetch_disambiguation("Andy", "Smith")
    ask.assert_not_called()


def test_prefetch_and_transaction_send_the_same_candidates():
    candidates = [{"id": 1, "first_name": "John", "last_name": "Smith"},
                  {"id": 2, "first_name": "James", "last_name": "Smith"},
                  {"id": 3, "first_name": "Mary", "last_name": "Smith"}]
    fetch_one, fetch_all = _lookup(candidates)
    with patch.object(researchers, "fetch_one", side_effect=fetch_one), \
         patch.object(researchers, "fetch_all", side_effect=fetch_all), \
         patch.object(researchers, "_ask_disambiguation", return_value=2) as ask:
        with researchers.disambiguation_prefetch():
            researchers.prefetch_disambiguation("J.", "Smith")
            assert researchers.get_researcher_id("J.", "Smith") == 2
    ask.assert_called_once()
    assert [c["id"] for c in ask.call_args[0][2]] == [1, 2]


def _ids(first, last, candidates):
    return [c["id"] for c in researchers._llm_candidates(first, last, candidates)]


def test_people_who_go_by_a_middle_name_reach_the_model():
    """Middle-name-first records ("H. Peyton Young") start with another
    letter than the bare form; both directions must still be asked about."""
    young = [{"id": 1, "first_name": "H. Peyton", "last_name": "Young"},
             {"id": 2, "first_name": "Alwyn", "last_name": "Young"}]
    assert _ids("Peyton", "Young", young) == [1]
    assert _ids("H. Peyton", "Young", [{"id": 3, "first_name": "Peyton", "last_name": "Young"}]) == [3]

    mankiw = [{"id": 4, "first_name": "N. Gregory", "last_name": "Mankiw"},
              {"id": 5, "first_name": "Mary", "last_name": "Mankiw"}]
    assert _ids("Greg", "Mankiw", mankiw) == [4]
    assert _ids("N. Gregory", "Mankiw", [{"id": 6, "first_name": "Greg", "last_name": "Mankiw"}]) == [6]

    cameron = [{"id": 7, "first_name": "A. Colin", "last_name": "Cameron"},
               {"id": 8, "first_name": "Lisa", "last_name": "Cameron"}]
    assert _ids("Colin", "Cameron", cameron) == [7]
    assert _ids("A. Colin", "Cameron", [{"id": 9, "first_name": "Colin", "last_name": "Cameron"}]) == [9]


def test_middle_name_first_byline_is_asked_about_not_created():
    fetch_one, fetch_all = _lookup([{"id": 1, "first_name": "H. Peyton", "last_name": "Young"},
                                    {"id": 2, "first_name": "Alwyn", "last_name": "Young"}])
    with patch.object(researchers, "fetch_one", side_effect=fetch_one), \
         patch.object(researchers, "fetch_all", side_effect=fetch_all), \
         patch.object(researchers, "execute_query") as insert, \
         patch.object(researchers, "_ask_disambiguation", return_value=1) as ask:
        assert researchers.get_researcher_id("Peyton", "Young") == 1
    insert.assert_not_called()
    assert [c["id"] for c in ask.call_args[0][2]] == [1]


def test_hundreds_of_unrelated_wangs_stay_out_of_the_prompt():
    given = ["Wei", "Yi", "Xiaoyu", "Hao", "Lei", "Ming", "Qian", "Tao", "Yan", "Zhen",
             "Fang", "Bo", "Chen", "Dan", "Gang", "Kai", "Na", "Rui", "Song", "Ping",
             "Xin Yu", "Yu Ting", "Zhi Hao", "Li Na", "Hai Feng"]
    wangs = [{"id": i, "first_name": f"{given[i % len(given)]}", "last_name": "Wang"}
             for i in range(750)]
    kept = researchers._llm_candidates("Jun", "Wang", wangs)
    assert kept == []
    kept = researchers._llm_candidates("Wei", "Wang", wangs)
    assert {c["first_name"] for c in kept} == {"Wei"}
    assert len(kept) <= 750 // len(given) + 1


def test_titles_are_not_given_names():
    profs = [{"id": 1, "first_name": "Dr. Maria", "last_name": "Lopez"},
             {"id": 2, "first_name": "Dr. Daniel", "last_name": "Lopez"}]
    assert _ids("Dr. Dolores", "Lopez", profs) == []
    assert _ids("M.", "Lopez", profs) == [1]
    assert _ids("Prof. Daniel", "Lopez", profs) == [2]
    assert not researchers._given_names_overlap("Prof.", "Lopez", "Prof. Daniel", "Lopez")
