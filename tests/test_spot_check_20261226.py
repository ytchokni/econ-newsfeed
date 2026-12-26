"""Causes of the data bugs the daily spot-check logged 20-26 Dec 2026.

The page owner under an invented first name ("Brian Hickman" on Brent
Hickman's site), titles with a word cut in two by the page's markup, talks and
paper discussions read as papers, an R&R taken from the entry above, items
announced as new when a page got its list back, misspelled twins on one
paper, and social-media profiles crawled as home pages.
"""
import zlib
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from backend.database import researchers
from backend.database.identity import _norm_text, same_person
from backend.database.papers import compute_title_hash
from backend.database.researchers import is_bad_researcher_name, is_null_name, is_social_media_url
from backend.pipeline import paper_saver
from backend.pipeline.feed_events import (
    FeedEventEmitter, _normalize_for_matching, _title_in_previous_snapshot, _titles_on_earlier_versions,
)
from backend.pipeline.paper_saver import (
    PaperSaver, _author_id_cache, _merged_into, _PageText, _split_author, invented_owner_positions, same_paper_author,
)
from backend.pipeline.publication import _mostly_non_latin, clean_title, validate_publication
from backend.pipeline.section_filter import drop_media_items, drop_neighbour_decisions
from backend.pipeline.split_words import rejoin_publications, rejoin_split_words, rendered_text


@pytest.fixture(autouse=True)
def _clear_caches():
    _author_id_cache.clear()
    _merged_into.clear()
    yield
    _author_id_cache.clear()
    _merged_into.clear()


FILLER = " Research. Working papers. Publications and teaching materials for students of economics." * 4


def _page(text):
    page = _PageText(None, "")
    page._text, page._judged = _norm_text(text), not _mostly_non_latin(text)
    return page


def _owner(first, last, rid=1):
    return {"id": rid, "first_name": first, "last_name": last}


# ── The owner under an invented first name ──────────────────────────────────

@pytest.mark.parametrize("owner, url, text, name", [
    # researcher 153513: the page itself never spells the owner's name
    (("Brent", "Hickman"), "https://sites.google.com/view/hickmanbr/home/research", "with Aaron Bodoh-Creed", ("Brian", "Hickman")),
    # 106798
    (("Seunghoon", "Lee"), "https://sites.google.com/view/shoonlee/research", "with Siqi Zheng", ("Shoon", "Lee")),
    # 239580: "F. Fasani" is the owner's own initial
    (("Francesco", "Fasani"), "https://www.francescofasani.com/research", "Francesco Fasani. F. Fasani, T. Frattini", ("Filippo", "Fasani")),
    # 242983
    (("Hans H.", "Tung"), "https://example.edu/htung", "Hans H. Tung is Associate Dean", ("Han", "Tung")),
])
def test_a_first_name_the_page_does_not_have_is_the_owner(owner, url, text, name):
    byline = [(*name, False), ("Jane", "Doe", False)]
    assert invented_owner_positions(byline, [_owner(*owner)], url, _page(text + FILLER)) == {0: _owner(*owner)}


@pytest.mark.parametrize("text, byline", [
    # A relative named on the page, in full, split by markup, or by an initial
    ("Brent Hickman, with Brian Hickman", [("Brian", "Hickman", False)]),
    ("Brent Hickman, with B rian Hickman", [("Brian", "Hickman", False)]),
    ("Brent Hickman, with P. Hickman", [("Peter", "Hickman", False)]),
    ("Brent Hickman, with Hickman, P. and Doe, J.", [("Peter", "Hickman", False)]),
    # The owner is on the byline already
    ("Brent Hickman", [("Brent", "Hickman", False), ("Peter", "Hickman", False)]),
    # Initials only: nothing invented
    ("Brent Hickman", [("P.", "Hickman", False)]),
    # Another surname
    ("Brent Hickman", [("Peter", "Hickson", False)]),
])
def test_named_coauthors_with_the_owners_surname_stay(text, byline):
    assert invented_owner_positions(byline, [_owner("Brent", "Hickman")], "https://hickman.com", _page(text + FILLER)) == {}


def test_pages_in_another_script_or_without_text_are_not_judged():
    owner = [_owner("Igor", "Petrov")]
    byline = [("Ivan", "Petrov", False)]
    russian = "Игорь Петров, доцент. Публикации: Иван Петров и Игорь Петров. " * 10 + "Petrov"
    assert invented_owner_positions(byline, owner, "https://hse.ru/petrov", _page(russian)) == {}
    assert invented_owner_positions(byline, owner, "https://hse.ru/petrov", _page("Petrov")) == {}


# ── Names ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("a, b", [
    (("S. M. Sadegh", "Eshaghnia"), ("Sadegh S. M.", "Eshaghnia")),       # 73119 / 235295
    (("Krzyszto", "Bańkowski"), ("Krzysztof", "Bańkowski")),              # 140423 / 44651
    (("Iones Kalenemar", "Holban"), ("Iones Kelanemer", "Holban")),       # 125488 / 137717
    (("A. Justin", "Kirkpatrick"), ("Justin", "Kirpatrick")),             # 91557 / 153768
])
def test_misspelled_twins_on_one_paper_are_one_person(a, b):
    assert same_paper_author(*a, *b) and same_paper_author(*b, *a)


@pytest.mark.parametrize("a, b", [
    (("Alexandr", "Petrov"), ("Alexandra", "Petrov")),
    (("Daniel", "Weber"), ("Daniela", "Weber")),
    (("Marco Antonio", "Rossini"), ("Marco Umberto", "Rossini")),
    (("Anna", "Schneider"), ("Anne", "Schneidar")),
    (("Hiroaki", "Sawada"), ("Hiroto", "Sawada")),
    (("Peter", "Johansson"), ("Paul", "Johanssen")),
])
def test_different_people_on_one_paper_stay_apart(a, b):
    assert not same_paper_author(*a, *b)


@pytest.mark.parametrize("author, expected", [
    (["Munteanu", "A.R"], ("A.R", "Munteanu")),   # paper 218653
    (["Pavel", "A.P."], ("A.P.", "Pavel")),
    (["A.", "Pavel"], ("A.", "Pavel")),
    (["Gonzalez-Casasus", "First Name"], ("", "Gonzalez-Casasus")),  # researcher 238275
])
def test_split_author(author, expected):
    assert _split_author(author) == expected


def test_labels_and_work_streams_are_not_people():
    assert is_null_name("First Name") and is_null_name("last name")
    assert is_bad_researcher_name("Work stream", "On Monetary-Fiscal Policy Interactions")  # 223570
    assert not is_bad_researcher_name("Work", "Streamer")


@pytest.mark.parametrize("first, other, same", [
    ('Bernard J. "Jim"', "B. J.", True), ('Bernard J. "Jim"', "Jim", True), ('Bernard J. "Jim"', "Bernard", True),
    ('Bernard J. "Jim"', "Joan", False), ('S. "Vish"', "Vish", True), ('S. "Vish"', "Ria", False),
])
def test_a_quoted_nickname_is_a_second_given_name(first, other, same):  # researchers 29184, 17530
    assert same_person(first, "Jansen", other, "Jansen") is same
    assert same_person(other, "Jansen", first, "Jansen") is same


# ── Titles ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw, expected", [
    ("Behaviour Under Addiction (Job Marker Paper)", "Behaviour Under Addiction"),                # 724604
    ("Policy - 2014 The US and Action on Climate Change", "The US and Action on Climate Change"),  # 734688
    ("Policy - 2015 Carbon pricing: how best to use the revenue?", "Carbon pricing: how best to use the revenue?"),
    ("Policy in 2014 and After", "Policy in 2014 and After"),
    ("Fair allocation rules with limited use of information.", "Fair allocation rules with limited use of information"),
    ("Inflation since 1990.", "Inflation since 1990"),
    ("Wages in the U.S.", "Wages in the U.S."),
    ("Tariffs of Acme Inc.", "Tariffs of Acme Inc."),
    ("And then...", "And then..."),
])
def test_clean_title(raw, expected):
    assert clean_title(raw) == expected


def test_a_planned_book_is_not_a_paper():
    pub = {"title": "After a Decade: The Consequences of Women's Labour Bans (tentative book title)",
           "authors": [["Ana", "Silva"]]}
    assert not validate_publication(pub)  # 730959
    assert validate_publication(dict(pub, title="Tentative Agreements in Bargaining"))


@pytest.mark.parametrize("html, read, shown", [
    ("<p><span>Large E</span><span>lections and Interim Turnout</span></p>",
     "Large E lections and Interim Turnout", "Large Elections and Interim Turnout"),  # 701214
    ("<li>Does $1 m<b>att</b>er? Health c<i>are</i> d<i>emand</i></li>",
     "Does $1 m att er? Health c are d emand", "Does $1 matter? Health care demand"),  # 607294
    ("<p>tipping risk<span>s</span></p>", "tipping risk s", "tipping risks"),          # 725450
])
def test_words_split_by_markup_are_rejoined(html, read, shown):
    assert rejoin_split_words(read, rendered_text(html)) == shown


@pytest.mark.parametrize("html, read", [
    ("<p>Large Elections</p><p>and Turnout</p>", "Large Elections and Turnout"),
    # A space missing on the page, between two whole words
    ("<p><b>Trade and the</b><b>economy</b></p>", "Trade and the economy"),
    ("<p><b>Title Here</b><b>Another Author</b></p>", "Title Here Another"),
    ("<p>Unrelated</p>", "Large E lections"),
    # The page writes it both ways
    ("<p>risk<b>s</b> here</p><p>risk s here</p>", "risk s here"),
])
def test_titles_the_page_spells_that_way_are_left_alone(html, read):
    assert rejoin_split_words(read, rendered_text(html)) == read


def test_rejoined_publication_keeps_the_stored_form_and_fixes_names():
    pubs = [{"title": "Tipping risk s", "authors": [["R.", "van de n Ende"], ["Ana", "Silva"]]}]
    fixed = rejoin_publications(pubs, "<p>Tipping risk<b>s</b></p><p>R. van de<b>n Ende</b>, Ana Silva</p>")
    assert fixed[0]["title"] == "Tipping risks" and fixed[0]["_stored_titles"] == ["Tipping risk s"]
    assert fixed[0]["authors"] == [["R.", "van den Ende"], ["Ana", "Silva"]]
    assert pubs[0]["title"] == "Tipping risk s"


# ── Sections and entries ────────────────────────────────────────────────────

TALKS = """<h1>Research</h1><p><strong>Publications</strong></p><ul><li>Agglomeration and Local Taxes</li></ul>
<p><strong>Conference and Seminar Presentations</strong></p>
<ul><li>Conference Presentations<ul><li>SMU-Jinan Conference on Urban and Regional Economics</li>
<li>Agglomeration and Local Taxes</li></ul></li></ul>
<p><strong>Dormant projects</strong></p><ul><li>Commuting and Housing Supply in Kochi</li></ul>"""


def test_talks_under_a_bold_label_are_dropped():
    titles = ["Agglomeration and Local Taxes", "SMU-Jinan Conference on Urban and Regional Economics",
              "Commuting and Housing Supply in Kochi"]
    kept = drop_media_items([{"title": t} for t in titles], TALKS)
    assert [p["title"] for p in kept] == [titles[0], titles[2]]  # 708705


def test_paper_discussions_are_dropped():  # 729334
    html = ("<h2>Publications</h2><p>Default and Interest Rate Shocks</p>"
            "<h2>Paper discussions</h2><p>Macroeconomic Implications of Capital Budgeting</p>")
    kept = drop_media_items([{"title": "Default and Interest Rate Shocks"},
                             {"title": "Macroeconomic Implications of Capital Budgeting"}], html)
    assert [p["title"] for p in kept] == ["Default and Interest Rate Shocks"]


def test_presentations_named_inside_an_entry_head_no_section():  # majoarteaga.github.io
    entry = ("<ul><li><a>{}</a> (with N. Borri)</li></ul><p>Abstract: ...</p>"
             "<p><strong>Upcoming presentations:</strong> NBER Summer Institute (July 2025)</p>")
    html = "<h1>Working papers</h1>" + entry.format("Climate Lending and Leverage Caps") + entry.format("International Climate News")
    pubs = [{"title": "International Climate News"}]
    assert drop_media_items(pubs, html) == pubs
    html = "<h1>Working papers</h1><p>x</p><p><strong>Upcoming presentations:</strong></p><ul><li>International Climate News</li></ul>"
    assert drop_media_items(pubs, html) == []


GEOGRAPHY = ("<li>Geography and the Technique Effect: Evidence from Canada, with Kevin Andrew. Download "
             "(revise and resubmit, Canadian Journal of Economics)</li>")


def _claim(title):
    return {"title": title, "status": "revise_and_resubmit", "venue": "Canadian Journal of Economics"}


def test_a_decision_in_the_entry_above_is_not_this_papers():  # 317017
    html = f"<ul>{GEOGRAPHY}<li>Sample Bias in Decompositions, with Nouri Najjar</li></ul>"
    pubs = drop_neighbour_decisions([_claim("Geography and the Technique Effect"), _claim("Sample Bias in Decompositions")], html)
    assert [p["status"] for p in pubs] == ["revise_and_resubmit", None]
    assert pubs[1]["venue"] is None


@pytest.mark.parametrize("html", [
    f"<ul>{GEOGRAPHY}<li>Sample Bias in Decompositions. R&amp;R, Canadian Journal of Economics</li></ul>",
    # A status line of its own above or below the title
    "<p>Revise and resubmit, Canadian Journal of Economics</p><p>Sample Bias in Decompositions</p>",
    "<p>An older paper of mine with friends, forthcoming</p><p>Sample Bias in Decompositions</p><p>Revise and resubmit, CJE</p>",
    # Read as the neighbour's by the first version of the rule (production dry run)
    f"<ul>{GEOGRAPHY}<li>Sample Bias in Decompositions. January 2026. Revise and Resub mit, Canadian Journal of Economics</li></ul>",
    f"<ul>{GEOGRAPHY}<li>Sample Bias in Decompositions. Second revision submitted, Canadian Journal of Economics</li></ul>",
    "<div><p>Hedging and Global Cycles of Trade, Journal of Monetary Economics, forthcoming</p>"
    "<p>Sample Bias in Decompositions</p><p>N. Najjar and K. Andrew</p><p>Canadian Journal of Economics, forthcoming</p></div>",
    # The entry above names another journal
    "<ul><li>Hedging and Global Cycles of Trade, Journal of Monetary Economics, forthcoming</li><li>Sample Bias in Decompositions</li></ul>",
    # The paper's own line above its title, venue first
    "<p>Hedging and Global Cycles of Trade</p><p>Canadian Journal of Economics, Volume 42, 2024 (forthcoming)</p>"
    "<p>Sample Bias in Decompositions</p><p>with Nouri Najjar</p>",
    "<p>Accepted at the leading journal of our field in Canada, conditionally accepted</p><p>Sample Bias in Decompositions</p>",
    # One block for the whole list: cannot tell
    "<p>Geography and the Technique Effect with Kevin Andrew (R&amp;R)<br>Sample Bias in Decompositions</p>",
])
def test_a_papers_own_decision_is_kept(html):
    others = [{"title": t, "status": None} for t in ("Geography and the Technique Effect", "Hedging and Global Cycles of Trade")]
    assert drop_neighbour_decisions([_claim("Sample Bias in Decompositions"), *others], html)[0]["status"] == "revise_and_resubmit"


# ── Saving ──────────────────────────────────────────────────────────────────

class _Db:
    """A cursor that answers the saver's queries for one known paper."""

    def __init__(self, stored_title=None, authors=(), page="", other_urls=0):
        self.stored, self.authors, self.page, self.other_urls = stored_title, authors, page, other_urls
        self.log, self.rows, self.lastrowid, self.rowcount = [], [], 0, 0

    def execute(self, sql, params=()):
        sql = " ".join(sql.split())
        self.log.append((sql, params))
        self.rows, self.lastrowid, self.rowcount = [], 0, 0
        stored_hash = compute_title_hash(self.stored) if self.stored else None
        if sql.startswith("SELECT id FROM papers WHERE title_hash"):
            self.rows = [(7,)] if params[0] == stored_hash else []
        elif sql.startswith("SELECT id, title FROM papers WHERE title_hash"):
            self.rows = [(7, self.stored)] if params[0] == stored_hash else []
        elif sql.startswith("UPDATE papers SET title = %s, title_hash"):
            if params[2] == stored_hash:
                self.stored, self.rowcount = params[0], 1
        elif sql.startswith("INSERT IGNORE INTO papers"):
            if params[2] != stored_hash:
                self.stored, self.lastrowid = params[1], 7
        elif sql.startswith("SELECT abstract, year, venue, status"):
            self.rows = [(None, None, None, "working_paper")]
        elif "FROM authorship a JOIN researchers r" in sql:
            self.rows = list(self.authors)
        elif "FROM html_content" in sql:
            self.rows = [(self.page, None)]
        elif sql.startswith("SELECT COUNT(*) FROM paper_urls"):
            self.rows = [(self.other_urls,)]

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def close(self):
        pass


def _save(db, pub, owners=(), url="https://example.edu/papers"):
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    conn.cursor.return_value = db
    ids = {}
    with patch.object(paper_saver, "get_connection", return_value=conn), \
         patch.object(paper_saver, "_page_owners", return_value=(list(owners), None)), \
         patch.object(paper_saver, "prefetch_disambiguation"), \
         patch.object(paper_saver, "refresh_has_top5_for"), \
         patch.object(paper_saver, "_merge_compatible_authors"), \
         patch.object(paper_saver, "get_researcher_id",
                      side_effect=lambda f, l, **k: ids.setdefault((f, l), 900 + len(ids))):
        results = PaperSaver.save_publications(url, [pub])
    assert len(results) == 1
    return results[0], ids


def _authorship(db, verb):
    return [p for sql, p in db.log if sql.startswith(verb) and "authorship" in sql]


@pytest.mark.parametrize("stored, pub", [
    ("Large E lections and Interim Turnout",
     {"title": "Large Elections and Interim Turnout", "_stored_titles": ["Large E lections and Interim Turnout"]}),
    ("Behaviour Under Addiction (Job Marker Paper)", {"title": "Behaviour Under Addiction (Job Marker Paper)"}),
])
def test_a_row_stored_under_the_old_title_is_renamed_not_duplicated(stored, pub):
    db = _Db(stored_title=stored)
    result, _ = _save(db, dict(pub, authors=[["Ana", "Silva"]], status="working_paper"))
    assert not result.is_new and result.paper_id == 7
    assert db.stored == clean_title(pub["title"])


def test_the_invented_owner_name_is_saved_as_the_owner():
    db = _Db(page="with Aaron Bodoh-Creed" + FILLER)
    _, ids = _save(db, {"title": "College Admissions", "authors": [["Aaron", "Bodoh-Creed"], ["Brian", "Hickman"]],
                        "status": "working_paper"},
                   owners=[_owner("Brent", "Hickman", 2051)], url="https://sites.google.com/view/hickmanbr/home")
    assert ("Brian", "Hickman") not in ids
    assert (2051, 7, 2) in _authorship(db, "INSERT")


SAWADA = (213824, "Hiroto", "Sawada", 0)


@pytest.mark.parametrize("author, page, other_urls, removed", [
    (SAWADA, "Hiroaki Sawada", 0, True),
    ((213824, "Hiroto", "Sawada", 1), "Hiroaki Sawada", 0, False),       # tracks a page of his own
    (SAWADA, "Hiroaki Sawada and Hiroto Sawada", 0, False),              # named on this page
    (SAWADA, "Hiroaki Sawada", 1, False),                                # another page lists the paper
    ((213824, "Keiko", "Sawada", 0), "Hiroaki Sawada", 0, False),        # not the same initial
])
def test_a_namesake_matched_to_an_initial_gives_way_to_the_full_name(author, page, other_urls, removed):
    db = _Db(stored_title="Railway Transfer Penalties", authors=[author], page=page + FILLER, other_urls=other_urls)
    _save(db, {"title": "Railway Transfer Penalties", "authors": [["Hiroaki", "Sawada"]], "status": "working_paper"})
    assert ((213824, 7) in _authorship(db, "DELETE")) is removed


# ── Events ──────────────────────────────────────────────────────────────────

def test_split_title_is_found_on_the_previous_version():
    before = _normalize_for_matching("Large E lections and Interim Turnout, with Ana Silva")
    assert _title_in_previous_snapshot("Large Elections and Interim Turnout", before)
    assert not _title_in_previous_snapshot("Small Elections and Interim Turnout", before)


def test_titles_of_older_versions_are_read_from_text_and_html():
    cursor = MagicMock()
    cursor.fetchall.return_value = [(None, zlib.compress(b"2024 / Sobre los megaproyectos")),
                                    (zlib.compress(b"<p>Mejorar <b>la tasa</b></p>"), None), (b"broken", None)]
    found = _titles_on_earlier_versions(cursor, "u", ["Mejorar la tasa", "Sobre los megaproyectos", "Un papel nuevo"])
    assert found == {"Mejorar la tasa", "Sobre los megaproyectos"}


@pytest.mark.parametrize("relisted, events", [({"Old Item"}, 1), (set(), 2)])
def test_an_item_an_older_version_listed_is_not_announced(relisted, events):  # event 19999
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = False
    conn.cursor.return_value.fetchone.return_value = (3,)
    results = [SimpleNamespace(paper_id=i, title=t, is_new=True, new_to_this_url=True, status="working_paper")
               for i, t in enumerate(["Old Item", "New Item"], 1)]
    facts = {"is_seed": False, "discovered_at": datetime.now(), "year": None, "already_announced": False}
    with patch("backend.pipeline.feed_events.get_connection", return_value=conn), \
         patch("backend.pipeline.feed_events._load_paper_facts", return_value=facts), \
         patch("backend.pipeline.feed_events._get_previous_snapshot_html", return_value=None), \
         patch("backend.pipeline.feed_events._titles_on_earlier_versions", return_value=relisted) as lookup:
        assert FeedEventEmitter.emit_new_paper_events(results, "https://example.edu") == events
    lookup.assert_called_once()


# ── Social media ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("url, social", [
    ("https://twitter.com/someone", True), ("http://www.facebook.com/x", True), ("https://x.com/a", True),
    ("https://uk.linkedin.com/in/a", True), ("https://netflix.com/a", False), ("https://sites.google.com/view/x.com", False),
    ("", False),
])
def test_social_media_urls(url, social):
    assert is_social_media_url(url) is social


def test_social_media_urls_are_not_tracked():
    with patch.object(researchers, "fetch_one", return_value=None), \
         patch.object(researchers, "url_tracked_for_someone_else", return_value=False), \
         patch.object(researchers, "execute_query") as execute:
        researchers.add_researcher_url(1, "HOME", "https://twitter.com/someone")
        execute.assert_not_called()
        researchers.add_researcher_url(1, "HOME", "https://someone.org")
        execute.assert_called_once()
