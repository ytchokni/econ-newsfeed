"""Affiliation from the researcher's own homepage (backend.pipeline.page_affiliation)."""
from unittest.mock import patch

import pytest

from backend.pipeline import page_affiliation as pa
from backend.pipeline.description import DescriptionResult, _build_prompt

PAGE = ("Cuimin Ba Assistant Professor of Economics Johns Hopkins University Welcome! I am the "
        "Steven M. Kaye Assistant Professor of Economics at Johns Hopkins University. I received my "
        "Ph.D. in economics from the University of Pennsylvania. Département d'économie, Université "
        "de Montréal (visiting).")


# ---------------------------------------------------------------- checks on the model's answer

@pytest.mark.parametrize("answer, expected", [
    ("Johns Hopkins University", "Johns Hopkins University"),
    ("  johns hopkins university. ", "johns hopkins university"),       # case and punctuation aside
    ("Universite de Montreal", None),                                   # "(visiting)" right after
    ("Universite de Montreal ", None),
    ("Harvard University", None),                                       # not on the page: invented
    ("Johns Hopkins", "Johns Hopkins"),                                 # words on the page
    ("Hopkins Univ", None),                                             # a paraphrase
    ("Department of Economics", None),                                  # a bare unit
    (None, None), ("null", None), ("N/A", None), ("", None),
    ("<thought>Johns Hopkins University", None),
])
def test_clean_page_affiliation(answer, expected):
    page = PAGE + " Department of Economics"
    assert pa.clean_page_affiliation(answer, page) == expected


def test_accents_aside():
    page = "Je suis professeure à l'Université de Montréal."
    assert pa.clean_page_affiliation("Universite de Montreal", page) == "Universite de Montreal"


@pytest.mark.parametrize("answer, page", [
    ("University", "I am a professor at the University of Mannheim."),          # generic words only
    ("Economics", "I am a professor of Economics."),
    ("Research", "I am a professor. Research: labor."),
    ("School of Economics", "I am a lecturer at the School of Economics."),
    ("Mannheim", "I am a professor at the University of Mannheim."),            # a lone city
    ("Germany", "I am a professor in Mannheim, Germany."),                      # a country
    ("Stanford", "I am a professor at Stanford."),                              # one ordinary word
    ("Harvard University", "I am a professor at UCL. B.A., Harvard University."),  # a degree
    ("NBER", "I am a professor at UCL and a visiting scholar at the NBER."),    # a visiting post
    ("Deutsche Bundesbank", "Professor at Mannheim. Previously, Deutsche Bundesbank."),  # a past job
    ("Deutsche Bundesbank", "Professor at Mannheim. Deutsche Bundesbank (formerly)."),
])
def test_wrong_picks_are_rejected(answer, page):
    assert pa.clean_page_affiliation(answer, page) is None


@pytest.mark.parametrize("answer, page", [
    ("NBER", "I am a research economist at NBER."),                             # an acronym
    ("ifo", "I am an economist at ifo."),                                       # a curated name
    ("Bundesbank", "I am an economist at the Bundesbank."),
    ("Harvard University", "Jane Doe, PhD candidate, Harvard University"),      # nearest cue: candidate
    ("Deutsche Bundesbank", "Jane Doe. Deutsche Bundesbank, Frankfurt."),       # no cue: fills
])
def test_right_picks_pass(answer, page):
    assert pa.clean_page_affiliation(answer, page) == answer


def test_unit_with_its_institution_is_kept():
    page = "I teach at the Department of Economics, University of Nottingham."
    assert pa.clean_page_affiliation("Department of Economics, University of Nottingham", page) \
        == "Department of Economics, University of Nottingham"


def test_whole_words_only():
    assert not pa.on_page("MIT", "Smith is at Mitsubishi")
    assert pa.on_page("MIT", "Smith is at MIT.")


def test_position_must_be_on_the_page():
    assert pa.clean_page_position("Assistant Professor of Economics", PAGE) == "Assistant Professor of Economics"
    assert pa.clean_page_position("Associate Professor", PAGE) is None


def test_prompt_asks_for_the_current_employer_verbatim():
    prompt = _build_prompt("text", "https://x.org")
    assert '"affiliation"' in prompt and "copied exactly" in prompt and "past employer" in prompt


# ---------------------------------------------------------------- saving

@pytest.fixture
def db():
    """Fake researchers row; records snapshots and checks."""
    state = {"row": {"position": None, "affiliation": "University of Pittsburgh", "description": "Bio."}}
    with patch.object(pa, "fetch_one", side_effect=lambda sql, params: state["row"]), \
         patch.object(pa, "append_researcher_snapshot") as snap, \
         patch.object(pa, "record_check") as check, \
         patch.object(pa, "record_change") as change, \
         patch.object(pa.bio_quote, "is_quote", return_value=False):
        state["snap"], state["check"], state["change"] = snap, check, change
        yield state


def _save(result, page=PAGE, **kw):
    kw.setdefault("employer", True)
    return pa.save_page_profile(7, url="https://cuiminba.com", url_id=70, content_hash="h",
                                page_text=page, result=result, **kw)


def test_page_employer_replaces_a_different_stored_one(db):
    out = _save(DescriptionResult(affiliation="Johns Hopkins University",
                                  position="Assistant Professor of Economics"))
    assert out == pa.SET
    db["snap"].assert_called_once_with(7, "Assistant Professor of Economics", "Johns Hopkins University",
                                       "Bio.", source_url="https://cuiminba.com")
    args, kwargs = db["check"].call_args
    assert args[:4] == (7, 70, "h", "set")
    assert kwargs["homepage_affiliation"] == "Johns Hopkins University"
    db["change"].assert_called_once_with(
        7, 70, "h", previous_affiliation="University of Pittsburgh", new_affiliation="Johns Hopkins University",
        previous_position=None, new_position="Assistant Professor of Economics")


def test_weak_mention_does_not_replace(db):
    page = "Links: Johns Hopkins University library, JSTOR."
    assert _save(DescriptionResult(affiliation="Johns Hopkins University"), page=page) == pa.KEPT
    db["snap"].assert_not_called()
    db["change"].assert_not_called()
    assert db["check"].call_args.args[3] == "kept"


def test_weak_mention_fills_an_empty_one(db):
    db["row"] = {"position": None, "affiliation": None, "description": "Bio."}
    page = "Links: Johns Hopkins University library, JSTOR."
    assert _save(DescriptionResult(affiliation="Johns Hopkins University"), page=page) == pa.SET


def test_part_of_the_stored_name_never_replaces_it():
    stored = "Johns Hopkins University School of Advanced International Studies"
    assert not pa.strong_enough_to_replace("Johns Hopkins University", stored, PAGE)
    assert pa.strong_enough_to_replace("Johns Hopkins University", "University of Pittsburgh", PAGE)


def test_network_fills_but_never_replaces(db):
    page = "I am a research associate at the NBER."
    assert _save(DescriptionResult(affiliation="NBER"), page=page) == pa.KEPT
    db["row"] = {"position": None, "affiliation": None, "description": "Bio."}
    assert _save(DescriptionResult(affiliation="NBER"), page=page) == pa.SET


def test_flag_off_changes_only_the_bio(db, monkeypatch):
    monkeypatch.delenv("PAGE_AFFILIATION_ENABLED", raising=False)
    out = pa.save_page_profile(7, url="https://cuiminba.com", url_id=70, content_hash="h", page_text=PAGE,
                               result=DescriptionResult(description="New bio.",
                                                        affiliation="Johns Hopkins University",
                                                        position="Assistant Professor of Economics"))
    assert out == pa.OFF
    db["snap"].assert_called_once_with(7, None, "University of Pittsburgh", "New bio.",
                                       source_url="https://cuiminba.com")
    db["check"].assert_not_called()
    db["change"].assert_not_called()


def test_flag_on_from_the_environment(db, monkeypatch):
    monkeypatch.setenv("PAGE_AFFILIATION_ENABLED", "true")
    out = pa.save_page_profile(7, url="https://cuiminba.com", url_id=70, content_hash="h", page_text=PAGE,
                               result=DescriptionResult(affiliation="Johns Hopkins University"))
    assert out == pa.SET


def test_dry_run_reads_the_employer_with_the_flag_off(db, monkeypatch):
    monkeypatch.delenv("PAGE_AFFILIATION_ENABLED", raising=False)
    report = []
    out = pa.save_page_profile(7, url="u", url_id=70, content_hash="h", page_text=PAGE, dry_run=True,
                               report=report, result=DescriptionResult(affiliation="Johns Hopkins University"))
    assert out == pa.SET and report[0]["after"] == "Johns Hopkins University"
    db["snap"].assert_not_called()


def test_page_employer_fills_an_empty_one(db):
    db["row"] = {"position": None, "affiliation": None, "description": None}
    assert _save(DescriptionResult(description="New bio.", affiliation="Johns Hopkins University")) == pa.SET
    db["snap"].assert_called_once_with(7, None, "Johns Hopkins University", "New bio.",
                                       source_url="https://cuiminba.com")


def test_same_institution_keeps_the_stored_spelling(db):
    db["row"] = {"position": None, "affiliation": "DIW Berlin", "description": "Bio."}
    page = "Jane is a researcher at the German Institute for Economic Research."
    assert _save(DescriptionResult(affiliation="German Institute for Economic Research"), page=page) == pa.SAME
    db["snap"].assert_not_called()
    assert db["check"].call_args.args[3] == "same"


def test_same_institution_with_a_location_tail(db):
    db["row"] = {"position": None, "affiliation": "Johns Hopkins University, Baltimore", "description": "Bio."}
    assert _save(DescriptionResult(affiliation="Johns Hopkins University")) == pa.SAME
    db["snap"].assert_not_called()


def test_no_employer_on_the_page_keeps_the_stored_one(db):
    assert _save(DescriptionResult(description="Bio.")) == pa.NONE
    db["snap"].assert_not_called()


def test_invented_employer_is_rejected(db):
    assert _save(DescriptionResult(affiliation="Harvard University")) == pa.REJECTED
    db["snap"].assert_not_called()
    assert db["check"].call_args.kwargs["page_affiliation"] == "Harvard University"


def test_page_that_does_not_name_its_owner_sets_nothing(db):
    assert _save(DescriptionResult(affiliation="Johns Hopkins University"), owner_named=False) == pa.SKIPPED
    db["snap"].assert_not_called()


def test_backfill_keeps_an_existing_bio(db):
    _save(DescriptionResult(description="Other bio.", affiliation="Johns Hopkins University"),
          keep_description=True)
    assert db["snap"].call_args.args[3] == "Bio."


def test_live_refresh_replaces_the_bio(db):
    db["row"] = {"position": None, "affiliation": "Johns Hopkins University", "description": "Old bio."}
    assert _save(DescriptionResult(description="New bio.", affiliation="Johns Hopkins University")) == pa.SAME
    assert db["snap"].call_args.args[3] == "New bio."


def test_failed_call_records_nothing(db):
    assert _save(DescriptionResult(failed=True)) == pa.FAILED
    db["snap"].assert_not_called()
    db["check"].assert_not_called()


# ---------------------------------------------------------------- live path (HOME page extraction)

def _extract_home(problem, result):
    from backend.pipeline import extraction
    with patch.object(extraction, "request_description", return_value=result) as req, \
         patch.object(extraction, "save_page_profile") as save:
        extraction._update_home_description(7, PAGE, "https://cuiminba.com", url_id=70, content_hash="h",
                                            owner_named=problem != extraction.OWNER_NOT_NAMED)
    return req, save


def test_home_refresh_passes_owner_check_and_page_text():
    result = DescriptionResult(affiliation="Johns Hopkins University")
    _, save = _extract_home(None, result)
    kwargs = save.call_args.kwargs
    assert (kwargs["owner_named"], kwargs["page_text"], kwargs["url_id"], kwargs["content_hash"]) \
        == (True, PAGE, 70, "h")
    _, save = _extract_home("owner_not_named", result)
    assert save.call_args.kwargs["owner_named"] is False


def test_homepage_mark_lasts_while_the_affiliation_is_unchanged(monkeypatch):
    seen = {}

    def fake_fetch_all(sql, params):
        seen["sql"] = sql
        return [{"researcher_id": 2}]
    monkeypatch.setattr("backend.database.fetch_all", fake_fetch_all)
    assert pa.homepage_affiliation_ids([1, 2, 2]) == {2}
    assert "c.homepage_affiliation = r.affiliation" in seen["sql"]
    assert "outcome" not in seen["sql"]  # a later none/rejected read keeps the mark


def test_record_check_keeps_the_mark_on_other_outcomes(monkeypatch):
    calls = []
    monkeypatch.setattr(pa, "execute_query", lambda sql, params: calls.append((sql, params)))
    pa.record_check(7, 70, "h", pa.NONE, homepage_affiliation="X")
    pa.record_check(7, 70, "h", pa.SET, homepage_affiliation="X")
    sql = calls[0][0]
    assert "homepage_affiliation = IF(VALUES(outcome) IN ('set', 'same')" in sql
    assert calls[0][1][5] is None and calls[1][1][5] == "X"


def test_record_change_appends(monkeypatch):
    calls = []
    monkeypatch.setattr(pa, "execute_query", lambda sql, params: calls.append((sql, params)))
    pa.record_change(7, 70, "h", previous_affiliation="A", new_affiliation="B",
                     previous_position=None, new_position="Prof")
    assert calls[0][0].strip().startswith("INSERT INTO researcher_affiliation_changes")
    assert "ON DUPLICATE" not in calls[0][0]
    assert calls[0][1][:7] == (7, 70, "h", "A", "B", None, "Prof")


def test_dry_run_reports_without_writing(db):
    report = []
    assert _save(DescriptionResult(affiliation="Johns Hopkins University"), dry_run=True, report=report) == pa.SET
    db["snap"].assert_not_called()
    db["check"].assert_not_called()
    assert report[0]["before"] == "University of Pittsburgh" and report[0]["after"] == "Johns Hopkins University"


# ---------------------------------------------------------------- review round 2: past and other ties

STORED = "University of Mannheim"


@pytest.mark.parametrize("value, page", [
    ("Bundesbank", "Previously, I was a research assistant at the Bundesbank."),
    ("Boston University", "Before coming here I was an assistant professor at Boston University."),
    ("Boston University", "From 2015 to 2020 I was Assistant Professor at Boston University."),
    ("Princeton University", "I was a postdoc at Princeton University (2019-2021)."),
    ("Princeton University", "My PhD advisor was Professor Smith at Princeton University."),
    ("Yale University", "I am a professor at Tilburg University. Co-authors: John Smith (Yale University), Ann Lee."),
    ("IZA", "I am also a member of IZA."),
    ("IZA", "Research fellow at IZA and CESifo."),
    ("Boston University", "Assistant Professor, Boston University, 2016-2021."),
])
def test_past_and_other_ties_never_replace(value, page):
    assert not pa.strong_enough_to_replace(value, STORED, page)


def test_a_cue_in_the_next_sentence_does_not_reach_back():
    page = "I am a PhD student at the University of Mannheim. Previously: Deutsche Bundesbank (2018-2020)."
    assert pa.clean_page_affiliation("University of Mannheim", page) == "University of Mannheim"
    assert pa.strong_enough_to_replace("University of Mannheim", "Deutsche Bundesbank", page)
    assert pa.clean_page_affiliation("Deutsche Bundesbank", page) is None


def test_job_title_line_above_the_employer_line():
    page = "Jane Doe\nAssistant Professor of Economics\nUniversity of Mannheim\nResearch | Teaching"
    assert pa.strong_enough_to_replace("University of Mannheim", "Deutsche Bundesbank", page)
    old = "Jane Doe\nFormer Assistant Professor\nBoston University\nResearch"
    assert not pa.strong_enough_to_replace("Boston University", STORED, old)


def test_abbreviations_do_not_end_a_sentence():
    page = "Previously Prof. at Boston University."
    assert not pa.strong_enough_to_replace("Boston University", STORED, page)
    assert pa.strong_enough_to_replace("Boston University", STORED, "I am an Asst. Prof. at Boston University.")


def test_a_running_appointment_is_current():
    page = "Assistant Professor at Boston University (2021-present)."
    assert pa.strong_enough_to_replace("Boston University", STORED, page)


def test_iza_fills_an_empty_affiliation_but_never_replaces():
    page = "I am a research economist at IZA."
    assert pa.clean_page_affiliation("IZA", page) == "IZA"
    assert not pa.strong_enough_to_replace("IZA", STORED, page)


# ---------------------------------------------------------------- review round 3

@pytest.mark.parametrize("value, page", [
    ("Boston University", "Jane Doe\nAssistant Professor\nBoston University\n2015-2020\nResearch"),
    ("Boston University", "I joined Tilburg University in 2020 after five years at Boston University."),
    ("Boston University", "I spent two years at Boston University before moving on."),
    ("Tilburg University", "I am a Professor at the Bundesbank (on leave from Tilburg University)."),
])
def test_round3_past_ties_never_replace(value, page):
    assert not pa.strong_enough_to_replace(value, STORED, page)


def test_current_employer_in_the_same_sentence_still_counts():
    page = "I joined Tilburg University in 2020 after five years at Boston University."
    assert pa.strong_enough_to_replace("Tilburg University", STORED, page)
    leave = "I am a Professor at the Bundesbank (on leave from Tilburg University)."
    assert pa.strong_enough_to_replace("Bundesbank", STORED, leave)


def test_a_degree_before_the_title_does_not_hide_the_job():
    page = "Dr. J. Doe, Ph.D. (MIT), is Professor at Tilburg University."
    assert pa.strong_enough_to_replace("Tilburg University", STORED, page)
    assert pa.clean_page_affiliation("MIT", page) is None  # the degree's school


def test_title_line_with_a_running_appointment_below_is_current():
    page = "Jane Doe\nAssistant Professor\nBoston University\n2019-present"
    assert pa.strong_enough_to_replace("Boston University", STORED, page)


# ---------------------------------------------------------------- leftovers after #371

@pytest.mark.parametrize("value, page", [
    ("Princeton University", "I spent two years as a postdoc at Princeton University before joining Tilburg."),
    ("Princeton University", "I was at Princeton University until moving to Tilburg in 2021."),
    ("Princeton University", "Postdoc at Princeton University, before joining Tilburg University."),
    ("Princeton University", "I spent 18 months at Princeton University as a research fellow."),
])
def test_time_spent_and_left_for_never_replace(value, page):
    assert not pa.strong_enough_to_replace(value, STORED, page)


def test_the_place_joined_still_counts():
    page = "I am an assistant professor at Tilburg University, which I joined in 2021."
    assert pa.strong_enough_to_replace("Tilburg University", STORED, page)
