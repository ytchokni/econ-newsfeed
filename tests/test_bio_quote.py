"""Bios quoted word for word from the homepage (backend.pipeline.bio_quote)."""
from unittest.mock import patch

import pytest

from backend.pipeline import bio_quote as bq
from backend.pipeline import page_affiliation as pa
from backend.pipeline.description import DescriptionResult, _build_prompt

INTRO = ("I am an Assistant Professor of Economics at the Université de Montréal. My research "
         "focuses on labor markets, migration and the economics of education.")
PAGE = f"Jane Doe\nWelcome!  {INTRO}\nPapers\n‘Migration and Wages’ (with A. Smith), 2024."


def test_page_spelling_is_kept_when_the_model_drops_accents_and_case():
    copied = INTRO.lower().replace("é", "e")
    assert bq.clean_quote(copied, PAGE) == INTRO


def test_spacing_and_typographic_quotes_aside():
    page = "Bio:  I’m an economist at the ECB.  My work is on monetary policy and banking supervision in Europe."
    quote = "I'm an economist at the ECB. My work is on monetary policy and banking supervision in Europe."
    assert bq.clean_quote(quote, page) == ("I’m an economist at the ECB. My work is on monetary policy "
                                           "and banking supervision in Europe.").replace(" ", " ")


@pytest.mark.parametrize("passage", [
    "I am an Assistant Professor of Economics at Harvard University. My research focuses on labor markets.",  # not on the page
    "My research focuses on labor markets, migration and the economics of teaching.",                         # changed a word
    "Welcome!",                                                                                                # too short
    None, "", 42,
])
def test_passages_not_on_the_page_are_refused(passage):
    assert bq.clean_quote(passage, PAGE) is None


def test_a_passage_about_someone_else_is_refused():
    page = ("Recent news: The central bank raised interest rates again this quarter, citing persistent "
            "inflation in services and a tight labour market across the euro area.")
    passage = page.split(": ", 1)[1]
    assert bq.clean_quote(passage, page) is None
    assert bq.clean_quote(passage, page + " Doe", last_name="Doe") is None  # name must be in the passage
    named = "Jane Doe is a professor of economics at the University of Bonn and works on banking."
    assert bq.clean_quote(named, named, last_name="Doe") == named


def test_passages_that_read_like_reasoning_are_refused():
    page = "I am an economist at the ECB. Let me know if you would like to discuss my work on banking."
    assert bq.clean_quote(page, page) is None


def test_long_passages_are_cut_at_a_sentence():
    sentence = "I study how firms set prices when demand is uncertain and information is scarce. "
    page = sentence * 20
    quote = bq.clean_quote(page, page)
    assert len(quote.split()) <= bq.MAX_QUOTE_WORDS and quote.endswith(".")
    assert quote in " ".join(page.split())


def test_one_endless_sentence_is_cut_with_an_ellipsis():
    page = "I study " + " and ".join(f"topic{i}" for i in range(200))
    quote = bq.clean_quote(page, page)
    assert quote.endswith(bq.ELLIPSIS) and len(quote.split()) == bq.MAX_QUOTE_WORDS


def test_prompt_asks_for_a_word_for_word_passage():
    prompt = _build_prompt("text", "https://x.org")
    assert '"quote"' in prompt and "word for word" in prompt


def test_hash_is_sha256_of_utf8_like_mysql_sha2():
    # MySQL SHA2(description, 256) hashes the utf8mb4 bytes; the API compares with this.
    import hashlib
    assert bq.text_hash("Université") == hashlib.sha256("Université".encode("utf-8")).hexdigest()


def test_bio_source_labels():
    digest = bq.text_hash(INTRO)
    assert bq.bio_source(INTRO, {digest: "https://jane.org"}) == {
        "description_source": "homepage_quote", "description_source_url": "https://jane.org"}
    assert bq.bio_source("Jane Doe is an economist.", {digest: "https://jane.org"}) == {
        "description_source": "ai_summary", "description_source_url": None}
    assert bq.bio_source(None, None) == {"description_source": None, "description_source_url": None}


# ---------------------------------------------------------------- saving


@pytest.fixture
def db():
    state = {"row": {"position": None, "affiliation": None, "description": None, "last_name": "Doe"},
             "quoted": False}
    with patch.object(pa, "fetch_one", side_effect=lambda sql, params: state["row"]), \
         patch.object(pa, "append_researcher_snapshot") as snap, \
         patch.object(pa, "record_check"), patch.object(pa, "record_change"), \
         patch.object(bq, "record_quote") as rec, \
         patch.object(bq, "is_quote", side_effect=lambda rid, d: state["quoted"]):
        state["snap"], state["rec"] = snap, rec
        yield state


def _save(result, page=PAGE, **kw):
    kw.setdefault("employer", False)
    return pa.save_page_profile(7, url="https://jane.org", url_id=70, content_hash="h",
                                page_text=page, result=result, **kw)


def test_quote_wins_over_the_ai_summary(db):
    _save(DescriptionResult(description="Jane Doe is an economist.", quote=INTRO), quotes=True)
    assert db["snap"].call_args.args[3] == INTRO
    db["rec"].assert_called_once_with(7, INTRO, "https://jane.org")


def test_quote_replaces_an_ai_bio_even_in_the_backfill(db):
    db["row"]["description"] = "Jane Doe is an economist."
    _save(DescriptionResult(quote=INTRO), quotes=True, keep_description=True)
    assert db["snap"].call_args.args[3] == INTRO


def test_without_a_quote_the_ai_summary_fills_in(db):
    _save(DescriptionResult(description="Jane Doe is an economist.", quote="Not on the page at all, really."),
          quotes=True)
    assert db["snap"].call_args.args[3] == "Jane Doe is an economist."
    db["rec"].assert_not_called()


def test_a_stored_quote_still_on_the_page_is_kept(db):
    db["row"]["description"], db["quoted"] = INTRO, True
    _save(DescriptionResult(description="Jane Doe is an economist."), quotes=True)
    db["snap"].assert_not_called()


def test_a_stored_quote_gone_from_the_page_gives_way(db):
    db["row"]["description"], db["quoted"] = INTRO, True
    _save(DescriptionResult(description="Jane Doe is an economist."), page="Jane Doe. Papers.", quotes=True)
    assert db["snap"].call_args.args[3] == "Jane Doe is an economist."


def test_quotes_off_keeps_writing_ai_summaries(db, monkeypatch):
    monkeypatch.delenv("BIO_QUOTES_ENABLED", raising=False)
    _save(DescriptionResult(description="Jane Doe is an economist.", quote=INTRO))
    assert db["snap"].call_args.args[3] == "Jane Doe is an economist."
    db["rec"].assert_not_called()


def test_dry_run_reports_the_quote_and_writes_nothing(db, monkeypatch):
    monkeypatch.delenv("BIO_QUOTES_ENABLED", raising=False)
    report = []
    _save(DescriptionResult(description="Jane Doe is an economist.", quote=INTRO), dry_run=True, report=report)
    assert report[0]["bio"] == "quote" and report[0]["bio_text"] == INTRO
    db["snap"].assert_not_called()
    db["rec"].assert_not_called()


def test_record_quote_sql(monkeypatch):
    calls = []
    monkeypatch.setattr(bq, "execute_query", lambda sql, params: calls.append((sql, params)))
    bq.record_quote(7, INTRO, "https://jane.org")
    sql, params = calls[0]
    assert "INSERT INTO researcher_bio_quotes" in sql and params[:3] == (7, bq.text_hash(INTRO), "https://jane.org")
