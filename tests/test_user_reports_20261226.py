"""User reports of 26 Dec 2026: Fouka, Rusche, preprint years in the feed."""
import pytest

from backend.database.identity import same_person
from backend.database.researcher_index import ResearcherIndex
from backend.enrichment.paper_merge import _same_article, same_article_title
from backend.pipeline.paper_saver import (
    _PageText, invented_owner_positions, same_paper_author, split_run_together, unreverse_byline,
)
from backend.pipeline.publication import validate_publication
from backend.publication_rules import is_preprint_doi
from backend.database.identity import _norm_text

FOUKA = [{"id": 32498, "first_name": "Vicky", "last_name": "Fouka"}]
URL = "https://vfouka.stanford.edu/research"
PAGE = ("Research Journal Articles Recognition of Collective Victimhood and Outgroup Prejudice (with Elias Dinas and "
        "Alain Schlaepfer), Public Opinion Quarterly, 85(2). Collective Remembrance (with Hans-Joachim Voth), American "
        "Political Science Review. Nationalist Education (with Karmen Misiou and Harris Mylonas). Maria Garcia Lopez Ruiz.")


FILLER = " Working papers and publications." * 8   # shorter pages are not judged


def page(text):
    p = _PageText(None, "")
    p._text, p._raw, p._judged = _norm_text(text), " ".join(text.split()).casefold(), True
    return p


def names(byline):
    return [f"{b[0]} {b[1]}" for b in byline]


# ── Fouka ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("first, last", [("Anastasia", "Fouka"), ("Fouka", "Anastasia")])
def test_an_invented_first_name_of_the_owner_is_the_owner(first, last):
    byline = [(first, last, False), ("Elias", "Dinas", False)]
    assert invented_owner_positions(byline, FOUKA, URL, page(PAGE)) == {0: FOUKA[0]}


def test_a_family_member_named_on_the_page_is_not_the_owner():
    byline = [("Anastasia", "Fouka", False), ("Elias", "Dinas", False)]
    assert invented_owner_positions(byline, FOUKA, URL, page(PAGE + " (with Anastasia Fouka)")) == {}


def test_names_run_together_are_taken_apart():
    byline = [("Vasiliki Fouka Elias Dinas", "Alain Schlaepfer", False)]
    assert names(split_run_together(byline, FOUKA, page(PAGE))) == ["Vicky Fouka", "Elias Dinas", "Alain Schlaepfer"]
    byline = [("Vasiliki Fouka", "Hans-Joachim Voth", False), ("Hans-Joachim", "Voth", False)]
    assert names(split_run_together(byline, FOUKA, page(PAGE))) == ["Vicky Fouka", "Hans-Joachim Voth"]


@pytest.mark.parametrize("first, last", [
    ("Maria Garcia", "Lopez Ruiz"),            # the page shows it as one name
    ("Juan Pablo de la", "Cruz Santos"),       # parts the page does not show
])
def test_a_long_name_stays_whole(first, last):
    byline = [(first, last, False)]
    assert split_run_together(byline, FOUKA, page(PAGE)) is byline


@pytest.mark.parametrize("name, text", [
    (("L.", "van der Werf"), "van der Werf, L. van (2020). der Werf"),
    (("L. E.", "Rossel Flores"), "Rossel Flores L. E."),
    (("Luis Eduardo", "Rossel Flores"), "Rossel Flores, Luis Eduardo"),
    (("Thomas J.", "J. Holmes"), "Thomas J. and J. Holmes"),
    (("Del Boca", "Del Boca"), "Del Boca, D."),
    (("NCD Risk", "Factor Collaboration"), "NCD Risk. Factor Collaboration"),
])
def test_one_persons_long_name_is_not_two_people(name, text):
    """All cut in two by the first version of the rule (production dry run)."""
    byline = [(*name, False), ("Anna", "Smith", False)]
    assert split_run_together(byline, FOUKA, page(text + FILLER), [name, ("Bo", "Lee")]) is byline


@pytest.mark.parametrize("text", [
    "Perez Garcia, Juan Carlos and Lopez, Maria (2021)",
    "J. C. Perez Garcia and M. Lopez. Juan Carlos. Perez Garcia",
    "Perez Garcia, J.C. and M. Lopez. Juan Carlos. Perez Garcia",
])
@pytest.mark.parametrize("owners", [[], [{"id": 1, "first_name": "Maria", "last_name": "Lopez"}],
                                    [{"id": 2, "first_name": "Ana", "last_name": "Carlos"}]])
def test_two_surnames_are_not_two_people(text, owners):
    byline = [("Juan Carlos", "Perez Garcia", False), ("Maria", "Lopez", False)]
    assert split_run_together(byline, owners, page(text + FILLER)) is byline


def test_a_split_never_adds_an_unknown_person():
    byline = [("Juan Carlos", "Perez Garcia", False), ("Maria", "Lopez", False)]
    assert split_run_together(byline, FOUKA, page("Juan Carlos. Perez Garcia. Maria Lopez" + FILLER)) is byline


def test_another_person_with_the_owners_surname_is_not_the_owner():
    byline = [("Maria Garcia", "Lopez Ruiz", False)]
    text = page("Maria Garcia. Lopez Ruiz." + FILLER)
    assert split_run_together(byline, [{"id": 1, "first_name": "Juan", "last_name": "Garcia"}], text) is byline


def test_a_hyphen_in_a_surname_counts_as_a_space():
    byline = [("Pedro Garcia", "Lopez Ruiz", False)]
    owner = [{"id": 1, "first_name": "Pablo", "last_name": "Garcia"}]
    assert split_run_together(byline, owner, page("P. Garcia-Lopez Ruiz. Lopez Ruiz" + FILLER)) is byline


def test_co_authors_run_together_are_split_only_when_the_paper_has_them_all():
    byline = [("Mina Cikara", "Marco Tabellini", False)]
    text = page("with Mina Cikara and Marco Tabellini" + FILLER)
    both = [("Marco", "Tabellini"), ("Mina", "Cikara")]
    assert names(split_run_together(byline, [], text, both)) == ["Mina Cikara", "Marco Tabellini"]
    assert split_run_together(byline, [], text, both[:1]) is byline


def test_initials_are_split_only_into_known_authors():
    byline = [("N. Woessmann", "S.O. Becker", False)]
    text = page("Becker (with N. Woessmann, S.O. Becker)" + FILLER)
    both = [("N.", "Woessmann"), ("S.O.", "Becker")]
    assert names(split_run_together(byline, [], text, both)) == ["N. Woessmann", "S.O. Becker"]
    assert split_run_together(byline, [], text, both[:1]) is byline


def test_formal_and_everyday_greek_names_are_one_person():
    assert same_person("Vicky", "Fouka", "Vasiliki", "Fouka")
    assert not same_person("Anastasia", "Fouka", "Vasiliki", "Fouka")
    assert not same_person("Haris", "Papadopoulos", "Charalampos", "Papadopoulos")  # a name of its own
    # Two researchers, each with pages of their own
    assert not same_person("George", "Georgiadis", "Georgios", "Georgiadis")


def test_search_finds_a_researcher_under_either_form_of_the_name():
    rows = [("Vicky", "Fouka", 31), ("Anna", "Fouka", 5), ("Vasiliki", "Other", 9), ("Bill", "Nordhaus", 50)]
    index = ResearcherIndex.build(
        {"id": i, "first_name": f, "last_name": l, "affiliation": "", "pubs": n, "validated": 1}
        for i, (f, l, n) in enumerate(rows, 1))
    for query in ("Vicky Fouka", "Vasiliki Fouka", "Fouka, Vasiliki"):
        assert index.search(query, listed_only=True).ids[0] == 1, query
    assert index.search("William Nordhaus", listed_only=False).ids[0] == 4
    assert 2 not in index.search("Vasiliki Fouka", listed_only=True).ids


# ── Rusche, and the 921-author paper ─────────────────────────────────────────

def test_a_link_label_is_not_a_paper():
    pub = {"title": "LinkedOut Paper", "authors": [["Wladislaw", "Mill"], ["Felix", "Rusche"]]}
    assert not validate_publication(pub)
    assert not validate_publication(dict(pub, title="Working papers"))
    assert validate_publication(dict(pub, year="2024"))
    assert validate_publication(dict(pub, title="The Cost of Paper"))


def test_a_byline_read_surname_first_is_turned():
    byline = [("Aczel", "Balazs", False), ("Szaszi", "Barnabas", False), ("Clelland", "Harry T.", False)]
    text = page("BibTeX author = {Aczel, Balazs and Szaszi, Barnabas and Clelland, Harry T.}")
    straight = ["Balazs Aczel", "Barnabas Szaszi", "Harry T. Clelland"]
    assert names(unreverse_byline(byline, [], text)) == straight
    stored = [{"id": i, "first_name": n.rsplit(" ", 1)[0], "last_name": n.rsplit(" ", 1)[1]} for i, n in enumerate(straight)]
    assert names(unreverse_byline(byline, stored, page(""))) == straight
    right = [(l, f, x) for f, l, x in byline]
    assert unreverse_byline(right, stored, text) is right


def test_one_reversed_name_is_not_enough_to_turn_a_byline():
    byline = [("Wei", "Wang", False), ("Anna", "Smith", False), ("Bo", "Li", False)]
    stored = [{"id": 1, "first_name": "Wang", "last_name": "Wei"}]
    assert unreverse_byline(byline, stored, page("Anna Smith, Bo Li")) is byline
    assert not same_paper_author("Wang", "Wei", "Wei", "Wang")
    assert not same_paper_author("Hassan", "Ali", "Ali", "Hassan")
    assert not same_paper_author("Rusche", "Felix", "Felix", "Rusche")


SCORE = "Investigating the Analytic Robustness of the Social and Behavioral Sciences with the SCORE collaboration"
NATURE = "Investigating the Analytical Robustness of the Social and Behavioural Sciences"


@pytest.mark.parametrize("a, b, same", [
    (SCORE, NATURE, True),
    ("Inequality of Opportunity in Wealth : Levels, Trends, and Drivers",
     "Inequality of Opportunity in Wealth: Levels, Trends and Drivers in Germany", True),
    ("Collective Remembrance and Private Choice: German-Greek Conflict and Consumer Behavior in Times of Crisis",
     "Collective Remembrance and Private Choice: German-Greek Conflict and Behavior in Times of Crisis", True),
    ("Labour Supply and Taxes", "Labor Supply and Taxes", True),
    ("Optimal Taxation of Labor Income and Capital", "Optimal Taxation of Labor Income and Capital: Reply", False),
    ("Trade, Wages and Growth of Nations in France", "Trade, Wages and Growth of Nations in Spain", False),
    ("Why Banks Do Lend to Small Firms in a Deep Financial Crisis",
     "Why Banks Do Not Lend to Small Firms in a Deep Financial Crisis", False),
    ("Survey of Consumer Finances in Europe 2019", "Survey of Consumer Finances in Europe 2021", False),
])
def test_titles_of_one_article(a, b, same):
    assert same_article_title(a, b) is same


def test_one_article_needs_journal_year_and_authors():
    a = {"title": SCORE, "status": "published", "venue": "Nature", "year": "2026", "doi": None, "author_ids": {8330}}
    b = {"title": NATURE, "status": "published", "venue": "Nature", "year": "2026", "doi": "10.31222/osf.io/twqsv_v1",
         "openalex_id": "W1", "author_ids": {8330, 1, 2}}
    assert _same_article(a, b)
    assert not _same_article(dict(a, venue="Science"), b)
    assert not _same_article(dict(a, year="2020"), dict(b, doi=None))
    assert not _same_article(dict(a, author_ids={99}), b)
    assert not _same_article(dict(a, status="working_paper"), b)
    assert not _same_article(dict(a, doi="10.1038/a"), dict(b, doi="10.1038/b"))
    assert not _same_article(dict(a, urls={"p"}), dict(b, urls={"p"})), "one page lists both: two papers"
    # The SSRN record's 2023 says nothing against the journal's 2026
    assert _same_article(dict(a, year="2023", doi="10.2139/ssrn.4593753"), dict(b, doi="10.1111/obes.70112"))


# ── Preprint years ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("doi, preprint", [
    ("10.2139/ssrn.4811511", True), ("10.31222/osf.io/twqsv_v1", True), ("10.3386/w24001", True),
    ("10.48550/arxiv.2101.00001", True), ("10.1111/obes.70112", False), ("10.1093/qje/qjae035", False), (None, False),
])
def test_preprint_dois(doi, preprint):
    assert is_preprint_doi(doi) is preprint


@pytest.mark.parametrize("status, year", [("accepted", None), ("revise_and_resubmit", None), ("working_paper", "2024"),
                                          (None, "2024")])
def test_openalex_does_not_date_a_journal_article_by_its_preprint(monkeypatch, status, year):
    from backend.enrichment import openalex
    work = {"doi": "10.2139/ssrn.4811511", "openalex_id": "W1", "coauthors": [], "abstract": None, "year": "2024",
            "type": "preprint", "topics": []}
    seen = {}
    monkeypatch.setattr(openalex, "lookup_by_doi", lambda doi: work)
    monkeypatch.setattr(openalex, "work_matches_paper", lambda *a: True)
    monkeypatch.setattr(openalex, "update_openalex_data", lambda **kw: seen.update(kw))
    assert openalex.enrich_publication(1, "T", "A B", doi=work["doi"], status=status)
    assert seen["year"] == year
