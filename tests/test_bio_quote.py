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
    assert bq.clean_quote(named, named, last_name="Doe", first_name="Jane") == named
    assert bq.clean_quote(named, named, last_name="Doe", first_name="John") is None  # another Doe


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


def test_prompt_asks_for_a_passage_only_when_quotes_are_on():
    prompt = _build_prompt("text", "https://x.org", want_quote=True)
    assert '"quote"' in prompt and "word for word" in prompt
    off = _build_prompt("text", "https://x.org")
    assert '"quote"' not in off and "word for word" not in off and '"position"' in off


def test_request_uses_the_quote_schema_only_when_asked(monkeypatch):
    from backend.llm import client
    from backend.pipeline import description as d
    seen = []

    class Result:
        usage, retry_after = None, None
        parsed = d.ResearcherDescription(description=None)

    monkeypatch.setattr(client, "extract_json", lambda prompt, schema, **kw: seen.append(schema) or Result())
    d.request_description("text", "https://x.org")
    d.request_description("text", "https://x.org", want_quote=True)
    assert seen == [d.ResearcherDescription, d.ResearcherDescriptionWithQuote]


def test_extraction_asks_for_a_quote_only_when_quotes_are_on(monkeypatch):
    from backend.pipeline import extraction
    calls = []
    monkeypatch.setattr(extraction, "request_description",
                        lambda *a, **kw: calls.append(kw["want_quote"]) or DescriptionResult(failed=True))
    monkeypatch.delenv("BIO_QUOTES_ENABLED", raising=False)
    extraction._update_home_description(7, PAGE, "https://jane.org")
    monkeypatch.setenv("BIO_QUOTES_ENABLED", "true")
    extraction._update_home_description(7, PAGE, "https://jane.org")
    assert calls == [False, True]


# ---------------------------------------------------------------- whose introduction is it?

OWNER = ("Xi", "Li")


@pytest.mark.parametrize("passage", [
    # News: "li" is inside "policy".
    "Our paper on monetary policy was accepted at the AER. The workshop on macroeconomics will take place in "
    "Berlin next spring and is open to all PhD students.",
    # An abstract: "ma" is inside "Germany" and "many".
    "This paper studies the effect of minimum wages on employment in Germany, using many administrative "
    "records and a new identification strategy.",
    # A co-author's bio with an "I" later on.
    "John Smith is a professor at Yale who studies labor markets and I really admire his work on wages "
    "and inequality.",
    # A supervisor's bio, the supervisor sharing the owner's earlier surname.
    "My supervisor, Professor Anna Ma, is a leading expert in trade policy and I learned a great deal "
    "from her over the years.",
    "We study how firms set prices when demand is uncertain and information about rivals is scarce.",
    "Abstract: I use administrative data to study how firms set prices when demand is uncertain.",
])
def test_passages_about_something_or_someone_else_are_refused(passage):
    assert bq.clean_quote(passage, passage, last_name="Li", first_name="Xi") is None
    assert bq.clean_quote(passage, passage, last_name="Ma", first_name="Xi") is None


@pytest.mark.parametrize("passage", [
    # Round 3: the owner's own news and paper entries.
    "I am happy to announce that our paper with John Smith was accepted at the American Economic Review "
    "after three rounds of review.",
    "Xi Li and John Smith study the effect of minimum wages on employment using administrative data "
    "from Germany.",
    "Xi Li (with Anna Ma) received the best paper award at the 2025 meeting of the European Economic "
    "Association.",
    "I study the effect of minimum wages on employment. Joint with John Smith. Forthcoming at the "
    "American Economic Review, 2026.",
    "I'm thrilled to share that I will present my job market paper at the AEA meetings in January.",
    "Xi Li won the young economist award of the European Economic Association in 2024 for her work.",
    "I study minimum wages and employment. R&R at Econometrica. Published in the Journal of Labor Economics.",
    # Leftovers after #371.
    "I received my PhD from MIT in 2019 and the best paper award of the EEA in 2025 for my work on wages.",
    "I received my PhD from MIT in 2019. Our paper on minimum wages and employment was accepted at the AER "
    "this year.",
    "I am super happy to share that I will join Tilburg University as an assistant professor next fall.",
    "I'm incredibly proud to announce that my job market paper has been published in Econometrica this year.",
    "I received my PhD from MIT in 2019. My paper with Anna Ma has just been accepted at the Review of "
    "Economic Studies.",
])
def test_the_owners_news_and_papers_are_not_an_introduction(passage):
    assert bq.clean_quote(passage, passage, last_name="Li", first_name="Xi") is None


@pytest.mark.parametrize("passage", [
    "I received my PhD in economics from MIT in 2015 and I am now an associate professor at Bonn.",
    "Xi Li received her Ph.D. from Harvard University and is an assistant professor at the University of Bonn.",
    "I received my PhD from MIT in 2019, and I am now an associate professor at Bonn working on trade grants "
    "and aid.",
    "I am an assistant professor of economics at the University of Bonn and work on trade and migration.",
    "Welcome! I am an assistant professor of economics at the University of Bonn, working on trade.",
    "Since 2020, I have been an assistant professor of economics at the University of Bonn, working on trade.",
    "Xi Li is an assistant professor of economics at the University of Bonn who works on trade and migration.",
    "Prof. Xi Li is an assistant professor of economics at the University of Bonn who works on trade.",
    "My name is Xi Li and I am an assistant professor of economics at the University of Bonn.",
])
def test_the_owner_introducing_themselves_passes(passage):
    assert bq.clean_quote(passage, passage, last_name="Li", first_name="Xi") == passage


def test_last_name_alone_or_inside_a_word_is_not_the_owner():
    assert not bq.about_owner("Li is a common surname, and policy research matters a great deal to many.",
                              "Xi", "Li")
    assert not bq.about_owner("The policy team has twelve members working on many different topics.",
                              "Xi", "Li")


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
