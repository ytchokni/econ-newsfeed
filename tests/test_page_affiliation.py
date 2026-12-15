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
    ("Universite de Montreal", "Universite de Montreal"),               # accents aside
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
         patch.object(pa, "record_check") as check:
        state["snap"], state["check"] = snap, check
        yield state


def _save(result, page=PAGE, **kw):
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
    assert kwargs["previous_affiliation"] == "University of Pittsburgh"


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


def test_homepage_affiliation_ids_reads_set_and_same(monkeypatch):
    seen = {}

    def fake_fetch_all(sql, params):
        seen["sql"] = sql
        return [{"researcher_id": 2}]
    monkeypatch.setattr("backend.database.fetch_all", fake_fetch_all)
    assert pa.homepage_affiliation_ids([1, 2, 2]) == {2}
    assert "outcome IN ('set', 'same')" in seen["sql"]


def test_dry_run_reports_without_writing(db):
    report = []
    assert _save(DescriptionResult(affiliation="Johns Hopkins University"), dry_run=True, report=report) == pa.SET
    db["snap"].assert_not_called()
    db["check"].assert_not_called()
    assert report[0]["before"] == "University of Pittsburgh" and report[0]["after"] == "Johns Hopkins University"
