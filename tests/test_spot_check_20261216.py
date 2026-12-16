"""Causes of the data bugs the 16 Dec 2026 spot-check confirmed.

Duplicate researchers from name variants on one paper, Vancouver initials
matched to namesakes, a 2017 SSRN paper shown as new, a news item from a
"Media" column, titles kept with their quotes or citation comma, and a first
name split after its capital ("M onica").
"""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from backend.database import researchers
from backend.database.garbled_names import fix_utf8_mojibake, garbled_match
from backend.database.identity import same_person
from backend.database.researchers import is_initials_only, join_split_capital
from backend.pipeline.feed_events import _load_paper_facts
from backend.pipeline.paper_saver import (
    PaperSaver, _author_id_cache, _existing_author_for, _merged_into, _pub_byline, same_paper_author,
)
from backend.pipeline.publication import clean_title
from backend.pipeline.section_filter import drop_media_items
from backend.publication_rules import identifier_year, new_paper_suppression_reason


@pytest.fixture(autouse=True)
def _clear_caches():
    _author_id_cache.clear()
    _merged_into.clear()
    yield
    _author_id_cache.clear()
    _merged_into.clear()


# ── Name matching ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("a, b", [
    (("M", "Carrillo"), ("Mario", "Carillo")),          # researchers 88525 / 210457
    (("C.", "Gibbs"), ("Chris", "Gibbs")),              # 108249 / 80843
    (("C.", "Yalç¼¶n"), ("Cihan", "Yalçın")),            # 160401 / 123475
    (("Claudia", "Williamson"), ("Claudia Williamson", "Kramer")),  # 33620 / 22175
])
def test_same_paper_author_accepts_the_confirmed_twins(a, b):
    assert same_paper_author(*a, *b)
    assert same_paper_author(*b, *a)


@pytest.mark.parametrize("a, b", [
    (("J.", "Zhang"), ("J.", "Zheng")),       # short surnames: two co-authors
    (("Wei", "Meyer"), ("Wei", "Mayer")),
    (("Trine", "Schack"), ("J.", "Schack")),
    (("Ben", "Jones"), ("Chad", "Jones")),
    (("", "Gibbs"), ("Chris", "Gibbs")),
    (("Y-L", "Sun"), ("Yixin", "Sun")),      # initials beyond the given names
    (("S.W.K.", "Chan"), ("Stacey", "Chan")),
])
def test_same_paper_author_keeps_different_people_apart(a, b):
    assert not same_paper_author(*a, *b)


def test_surname_like_middle_name_routes_initial_byline_in_strong_mode_only():
    """Known side effect: on Robert Kennedy Smith's page, "R. Kennedy" routes to him."""
    assert same_person("Robert Kennedy", "Smith", "R.", "Kennedy", strong=True)
    assert not same_person("Robert Kennedy", "Smith", "R.", "Kennedy")


def test_former_surname_among_given_names_is_a_strong_match_only():
    assert same_person("Claudia C.", "Williamson", "Claudia Williamson", "Kramer", strong=True)
    assert same_person("Claudia Williamson", "Kramer", "Claudia R.", "Williamson", strong=True)
    assert not same_person("Claudia C.", "Williamson", "Claudia Williamson", "Kramer")
    # The moved word must be the other record's surname.
    assert not same_person("Dr. Dolores", "Lopez", "Dr. Maria", "Lopez", strong=True)
    assert not same_person("Claudia Williamson", "Kramer", "Charles", "Williamson", strong=True)


def test_cjk_letter_inside_a_latin_word_is_not_a_mojibake_repair():
    assert fix_utf8_mojibake("Yalç¼¶n") == "Yalç¼¶n"
    assert fix_utf8_mojibake("Ã…smund") == "Åsmund"
    assert garbled_match("C.", "Yalç¼¶n", "Cihan", "Yalçın") == {"wildcard"}


def test_existing_author_needs_an_exact_or_a_single_compatible_match():
    existing = [{"id": 1, "first_name": "Jonathan Acosta", "last_name": "Smith", "tracked": False},
                {"id": 2, "first_name": "Jessica G.", "last_name": "Smith", "tracked": False},
                {"id": 3, "first_name": "Chris", "last_name": "Gibbs", "tracked": False}]
    assert _existing_author_for("J.", "Smith", existing, set()) is None
    assert _existing_author_for("Jessica G.", "Smith", existing, set()) == 2
    assert _existing_author_for("C.", "Gibbs", existing, set()) == 3
    assert _existing_author_for("C.", "Gibbs", existing, {3}) is None


# ── Saving a paper another page already listed ────────────────────────────

def _existing_paper_conn():
    cursor = MagicMock()
    cursor.lastrowid = 0
    cursor.rowcount = 0
    cursor.fetchall.return_value = []
    cursor.fetchone.side_effect = [(7, "A Paper"), (None, None, None, "working_paper")]
    conn = MagicMock()
    conn.cursor.return_value = cursor
    conn.__enter__ = MagicMock(return_value=conn)
    conn.__exit__ = MagicMock(return_value=False)
    return conn, cursor


def _save_existing(authors, existing, owners=(), resolve=(500, 501, 502)):
    conn, cursor = _existing_paper_conn()
    with patch("backend.pipeline.paper_saver.get_connection", return_value=conn), \
         patch("backend.pipeline.paper_saver._page_owners", return_value=(list(owners), None)), \
         patch("backend.pipeline.paper_saver._paper_authors", return_value=existing), \
         patch("backend.pipeline.paper_saver.compute_title_hash", return_value="h"), \
         patch("backend.pipeline.paper_saver._merge_compatible_authors"), \
         patch("backend.pipeline.paper_saver.prefetch_disambiguation"), \
         patch("backend.pipeline.paper_saver.get_researcher_id", side_effect=list(resolve)) as rid:
        PaperSaver.save_publications("https://example.org/research",
                                     [{"title": "A Paper", "authors": authors, "status": "working_paper"}])
    inserted = [c.args[1] for c in cursor.execute.call_args_list if "INSERT IGNORE INTO authorship" in c.args[0]]
    deleted = [c.args[1] for c in cursor.execute.call_args_list if c.args[0].startswith("DELETE FROM authorship")]
    return inserted, deleted, rid


def test_garbled_byline_reuses_the_author_the_paper_already_has():
    """Paper 300918: Akarsu's page gave Cihan Yalçın, Aktuğ's "C. Yalç¼¶n"."""
    existing = [{"id": 123475, "first_name": "Cihan", "last_name": "Yalçın", "tracked": False}]
    inserted, deleted, rid = _save_existing([["Okan", "Akarsu"], ["C.", "Yalç¼¶n"]], existing)
    assert inserted == [(500, 7, 1), (123475, 7, 2)]
    assert deleted == []
    rid.assert_called_once()


def test_full_name_replaces_an_untracked_initial_stub_on_the_paper():
    """Paper 254437: Preston's page made "C. Gibbs"; Eusepi's page says Chris Gibbs."""
    existing = [{"id": 108249, "first_name": "C.", "last_name": "Gibbs", "tracked": False}]
    inserted, deleted, _ = _save_existing([["Chris", "Gibbs"]], existing, resolve=[80843])
    assert inserted == [(80843, 7, 1)]
    assert deleted == [(108249, 7)]


def test_surname_typo_with_initial_resolves_to_the_full_name():
    """Paper 560168: "M. Carrillo" (Murro's page) and "Mario Carillo" (Mamonov's)."""
    existing = [{"id": 88525, "first_name": "M", "last_name": "Carrillo", "tracked": False}]
    inserted, deleted, _ = _save_existing([["Mario", "Carillo"]], existing, resolve=[210457])
    assert inserted == [(210457, 7, 1)] and deleted == [(88525, 7)]
    # The other page again: its initial now finds the full name on the paper.
    existing = [{"id": 210457, "first_name": "Mario", "last_name": "Carillo", "tracked": False}]
    inserted, deleted, rid = _save_existing([["M.", "Carrillo"]], existing)
    assert inserted == [(210457, 7, 1)] and deleted == []
    rid.assert_not_called()


def test_owner_byline_under_former_surname_routes_to_owner_and_drops_stub():
    """Paper 656247: owner Claudia Williamson Kramer, byline "Claudia Williamson"."""
    owner = {"id": 22175, "first_name": "Claudia Williamson", "last_name": "Kramer"}
    existing = [{"id": 33620, "first_name": "Claudia C.", "last_name": "Williamson", "tracked": False},
                {"id": 22175, "first_name": "Claudia Williamson", "last_name": "Kramer", "tracked": True}]
    inserted, deleted, _ = _save_existing(
        [["Claudia", "Williamson"], ["Vincent", "Geloso"]], existing, owners=[owner])
    assert inserted == [(22175, 7, 1), (500, 7, 2)]
    assert deleted == [(33620, 7)]


def test_owner_attached_at_zero_keeps_records_from_other_pages():
    """A partial byline may leave out a same-initial co-author: nothing is removed."""
    owner = {"id": 22175, "first_name": "Claudia Williamson", "last_name": "Kramer"}
    existing = [{"id": 198955, "first_name": "Claudia R.", "last_name": "Williamson", "tracked": False},
                {"id": 41, "first_name": "Russell S.", "last_name": "Sobel", "tracked": True}]
    inserted, deleted, _ = _save_existing([["Russell S.", "Sobel"]], existing, owners=[owner])
    assert (22175, 7, 0) in inserted
    assert deleted == []


def test_vancouver_initials_reuse_a_tracked_author_already_on_the_paper():
    """"Acemoglu D, Johnson S" on a health economist's page: Daron is already credited."""
    existing = [{"id": 1, "first_name": "Daron", "last_name": "Acemoglu", "tracked": True},
                {"id": 2, "first_name": "Simon", "last_name": "Johnson", "tracked": False}]
    inserted, _, rid = _save_existing([["D", "Acemoglu"], ["SH", "Johnson"], ["JA", "Robinson"]], existing,
                                      resolve=[600, 601])
    assert inserted[0] == (1, 7, 1)                  # tracked: reused
    assert (600, 7, 2) in inserted                   # untracked full name: not reused
    assert [c.kwargs.get("initials_only") for c in rid.call_args_list] == [True, True]


def test_tracked_namesake_is_never_dropped():
    owner = {"id": 22175, "first_name": "Claudia Williamson", "last_name": "Kramer"}
    existing = [{"id": 9, "first_name": "Claudia R.", "last_name": "Williamson", "tracked": True}]
    _, deleted, _ = _save_existing([["Joshua", "Ammons"]], existing, owners=[owner])
    assert deleted == []


# ── Vancouver-style bylines ───────────────────────────────────────────────

BAXTER = [["AC", "Wei"], ["DR", "Urbach"], ["KS", "Devitt"], ["M", "Wiebe"], ["OF", "Bathe"],
          ["RS", "McLeod"], ["ED", "Kennedy"], ["NN", "Baxter"]]


def test_vancouver_byline_becomes_initials():
    byline = _pub_byline(BAXTER)
    assert byline[0] == ("A. C.", "Wei", True)
    assert byline[3] == ("M.", "Wiebe", True)
    assert byline[6] == ("E. D.", "Kennedy", True)


@pytest.mark.parametrize("authors", [
    [["John", "Smith"], ["M", "Wiebe"]],                  # one bare initial
    [["M", "Carrillo"], ["J", "Peydro"], ["Raoul", "Minetti"]],  # no multi-letter initials
    [["Ed", "Kennedy"], ["Al", "Roth"]],                  # mixed case: given names
])
def test_ordinary_bylines_are_not_vancouver(authors):
    assert not any(name[2] for name in _pub_byline(authors))


def test_vancouver_names_never_match_a_full_name_namesake():
    """Paper 549826: "Wiebe M" is not the economist Michael Wiebe (86202)."""
    conn, cursor = _existing_paper_conn()
    cursor.lastrowid = 7
    cursor.fetchone.side_effect = None
    cursor.fetchone.return_value = None
    with patch("backend.pipeline.paper_saver.get_connection", return_value=conn), \
         patch("backend.pipeline.paper_saver._page_owners",
               return_value=([{"id": 80344, "first_name": "Nancy N.", "last_name": "Baxter"}], None)), \
         patch("backend.pipeline.paper_saver.compute_title_hash", return_value="h"), \
         patch("backend.pipeline.paper_saver._merge_compatible_authors"), \
         patch("backend.pipeline.paper_saver.prefetch_disambiguation") as prefetch, \
         patch("backend.pipeline.paper_saver.get_researcher_id", side_effect=range(900, 950)) as rid:
        PaperSaver.save_publications("https://www.nancybaxter.ca/publications.html",
                                     [{"title": "Improving quality", "authors": BAXTER, "status": "published"}])
    prefetch.assert_not_called()
    calls = [(c.args, c.kwargs.get("initials_only")) for c in rid.call_args_list]
    assert (("M.", "Wiebe"), True) in calls and (("E. D.", "Kennedy"), True) in calls
    inserted = [c.args[1] for c in cursor.execute.call_args_list if "INSERT IGNORE INTO authorship" in c.args[0]]
    assert (80344, 7, 8) in inserted  # "Baxter NN" is the page owner


def _lookup(rows):
    def fetch_one(query, params=None):
        return None
    def fetch_all(query, params=None):
        return [r for r in rows if r["last_name"] == params[0]]
    return fetch_one, fetch_all


def test_initials_only_lookup_skips_full_name_records():
    fetch_one, fetch_all = _lookup([{"id": 86202, "first_name": "Michael", "last_name": "Wiebe"}])
    with patch.object(researchers, "fetch_one", side_effect=fetch_one), \
         patch.object(researchers, "fetch_all", side_effect=fetch_all), \
         patch.object(researchers, "execute_query", return_value=999) as insert, \
         patch.object(researchers, "_ask_disambiguation") as ask:
        assert researchers.get_researcher_id("M.", "Wiebe", initials_only=True) == 999
        assert researchers.get_researcher_id("M.", "Wiebe") == 86202
    ask.assert_not_called()
    assert insert.call_count == 1


def test_initials_only_lookup_reuses_an_initials_record():
    fetch_one, fetch_all = _lookup([{"id": 5, "first_name": "E.", "last_name": "Kennedy"},
                                    {"id": 108482, "first_name": "Edward", "last_name": "Kennedy"}])
    with patch.object(researchers, "fetch_one", side_effect=fetch_one), \
         patch.object(researchers, "fetch_all", side_effect=fetch_all), \
         patch.object(researchers, "execute_query") as execute:
        assert researchers.get_researcher_id("E. D.", "Kennedy", initials_only=True) == 5
    assert all("INSERT" not in c.args[0] for c in execute.call_args_list)


@pytest.mark.parametrize("given, expected", [
    ("M.", True), ("A. C.", True), ("J.-P.", True), ("M", True), ("Mario", False), ("Claudia C.", False), ("", False),
])
def test_is_initials_only(given, expected):
    assert is_initials_only(given) is expected


# ── Names and titles ──────────────────────────────────────────────────────

@pytest.mark.parametrize("name, expected", [
    ("M onica", "Monica"),          # researcher 10607
    ("T rine", "Trine"),
    ("Jose M aria", "Jose Maria"),
    ("J a mes", "James"),
    ("M ue ller", "Mueller"),
    ("Dong W oo", "Dong Woo"),
    ("P aul de", "Paul de"),
    ("A paricio Fenoll", "Aparicio Fenoll"),
    ("J van der Weele", "J van der Weele"),
    ("E zu", "E zu"),
    ("A de", "A de"),
    ("J van", "J van"),
    ("M. J.", "M. J."),
    ("D R", "D R"),
])
def test_join_split_capital(name, expected):
    assert join_split_capital(name) == expected


def test_researcher_lookup_repairs_split_capital():
    with patch.object(researchers, "fetch_one", return_value={"id": 10607, "n": 1}) as fetch_one:
        assert researchers.get_researcher_id("M onica", "Tran-Xuan") == 10607
    assert fetch_one.call_args.args[1] == ("Monica", "Tran-Xuan")


@pytest.mark.parametrize("raw, expected", [
    ('"Do Central Banks Shape Expectations? Evidence From Households, Firms and Market Participants"',
     "Do Central Banks Shape Expectations? Evidence From Households, Firms and Market Participants"),  # 300918
    ("The Effect of Trade on Unemployment: Propagation across Labor Markets,",
     "The Effect of Trade on Unemployment: Propagation across Labor Markets"),  # 444185
    ("Private Governance and the Limits of State Antiquity .",
     "Private Governance and the Limits of State Antiquity"),  # 656245
    ('"Assessing Horizontal Mergers under Uncertain Efficiency Gains",',
     "Assessing Horizontal Mergers under Uncertain Efficiency Gains"),  # 340361
    ("“Curly Quoted”", "Curly Quoted"),
    ('"Taxes" and "Transfers"', '"Taxes" and "Transfers"'),
    ("Ends With A Period.", "Ends With A Period."),
    ("Why?", "Why?"),
    ("It's a Title", "It's a Title"),
])
def test_clean_title_strips_page_quotes_and_citation_punctuation(raw, expected):
    assert clean_title(raw) == expected


def test_stored_quoted_title_is_healed_when_the_paper_is_seen_again():
    conn, cursor = _existing_paper_conn()
    cursor.fetchone.side_effect = [(7, '"A Paper"'), (None, None, None, "working_paper")]
    with patch("backend.pipeline.paper_saver.get_connection", return_value=conn), \
         patch("backend.pipeline.paper_saver._page_owners", return_value=([], None)), \
         patch("backend.pipeline.paper_saver._paper_authors", return_value=[]), \
         patch("backend.pipeline.paper_saver.compute_title_hash", return_value="h"), \
         patch("backend.pipeline.paper_saver._merge_compatible_authors"):
        PaperSaver.save_publications("https://example.org", [{"title": "A Paper", "authors": []}])
    updates = [c.args[1] for c in cursor.execute.call_args_list if c.args[0].startswith("UPDATE papers SET title =")]
    assert updates == [("A Paper", 7)]


# ── new_paper plausibility ────────────────────────────────────────────────

@pytest.mark.parametrize("value, year", [
    ("https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2978127", 2017),  # paper 656235
    ("10.2139/ssrn.2978127", 2017),
    ("https://ssrn.com/abstract=5018430", None),   # too recent to date
    ("https://arxiv.org/abs/1705.01234", 2017),
    ("https://arxiv.org/pdf/2511.01234v2", 2025),
    ("10.48550/arXiv.2101.00001", 2021),
    ("https://www.nber.org/papers/w23000", 2017),
    ("10.3386/w33500", None),
    ("https://example.com/w123", None),
    (None, None),
])
def test_identifier_year(value, year):
    assert identifier_year(value) == year


def _facts(**over):
    args = dict(is_new=True, is_seed=False, discovered_at=None, year=None, already_announced=False,
                event_at=datetime(2026, 12, 16, tzinfo=timezone.utc))
    args.update(over)
    return new_paper_suppression_reason(**args)


def test_new_paper_with_old_ssrn_link_and_no_year_is_suppressed():
    assert _facts(identifier_year=2017) == "identifier from 2017 older than 2y"
    assert _facts(identifier_year=2025) is None
    assert _facts() is None


def test_paper_facts_read_links_doi_and_draft_url():
    cursor = MagicMock()
    cursor.fetchone.return_value = (0, datetime(2026, 12, 16), None, 0)
    cursor.fetchall.return_value = [("https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2978127", None),
                                    (None, None)]
    facts = _load_paper_facts(cursor, 656235)
    assert facts["identifier_year"] == 2017


def test_links_are_matched_before_new_paper_events():
    from backend.pipeline import extraction
    order = []
    with patch.object(extraction.HTMLFetcher, "get_raw_html", return_value=None), \
         patch.object(extraction.PaperSaver, "save_publications", side_effect=lambda *a, **k: order.append("save") or []), \
         patch.object(extraction, "match_and_save_paper_links", side_effect=lambda *a: order.append("links")), \
         patch.object(extraction.FeedEventEmitter, "emit_new_paper_events",
                      side_effect=lambda *a, **k: order.append("events")), \
         patch.object(extraction.PaperSaver, "reconcile_title_renames", return_value=[]), \
         patch.object(extraction, "_append_snapshots"):
        extraction.persist_extraction("https://x.org", 1, [{"title": "T", "authors": []}])
    assert order == ["save", "links", "events"]


# ── Media sections ────────────────────────────────────────────────────────

FORUM = """<div class="col-3"><h3>Publikationer</h3>
<p><span>08 december 2026</span><a href="WP_80.pdf">Paying for the Real Thing? – Generative AI and the Value of Authentici</a></p></div>
<div class="col-3"><h3 class="text-uppercase">Media</h3>
<p><span>13 december 2026</span><a href="https://efn.se/x">Saab vänder sig till startups – scoutat över 500 bolag</a></p></div>"""


def test_items_under_a_media_heading_are_dropped():
    """Event 17814 / paper 576075 (entreprenorskapsforum.se/publications)."""
    pubs = [{"title": "Paying for the Real Thing? – Generative AI and the Value of Authentici"},
            {"title": "Saab vänder sig till startups – scoutat över 500 bolag"},
            {"title": "A title the HTML does not contain"}]
    kept = [p["title"] for p in drop_media_items(pubs, FORUM, "u")]
    assert kept == [pubs[0]["title"], pubs[2]["title"]]


def test_paper_also_listed_outside_the_news_is_kept():
    html = ("<h2>News</h2><p>New paper: Trade and Wages in the Long Run</p>"
            "<h2>Working Papers</h2><p>Trade and Wages in the Long Run (with A. B.)</p>")
    pubs = [{"title": "Trade and Wages in the Long Run"}]
    assert drop_media_items(pubs, html) == pubs


def test_page_without_media_headings_is_untouched():
    pubs = [{"title": "Social Media and Political Polarization"}]
    html = "<h2>Publications</h2><p>Social Media and Political Polarization, AER 2024</p>"
    assert drop_media_items(pubs, html) == pubs


@pytest.mark.parametrize("heading", ["News", "Latest news", "NEWS", "Actualités", "Nyheter"])
def test_paper_announced_under_news_is_kept(heading):
    """donghaizhang.com, jansauermann.github.io: new papers announced under "News"."""
    html = f"<h2>{heading}</h2><p>New paper: Exchange-Rate Limit Cycles: A New Forecasting Benchmark</p>"
    pubs = [{"title": "Exchange-Rate Limit Cycles: A New Forecasting Benchmark"}]
    assert drop_media_items(pubs, html) == pubs


@pytest.mark.parametrize("heading", ["Media", "In the Media", "Press", "Interviews", "Op-eds", "Blog posts", "I media"])
def test_press_headings_drop_their_items(heading):
    html = (f"<h3>Publications</h3><p>A Real Working Paper Title</p>"
            f"<h3>{heading}</h3><p>Saab vänder sig till startups – scoutat över 500 bolag</p>")
    assert drop_media_items([{"title": "Saab vänder sig till startups – scoutat över 500 bolag"}], html) == []


TITLE = "Exchange-Rate Limit Cycles: A New Forecasting Benchmark"


@pytest.mark.parametrize("html", [
    # A bold label ends the media section.
    f"<h2>Media</h2><p>Interview in the FT</p><p><b>Working Papers</b></p><ul><li>{TITLE}</li></ul>",
    # A menu heading in the site chrome heads nothing.
    f"<nav><h3>Press</h3><a>Events</a></nav><h2>Publications</h2><div><ul><li>{TITLE}</li></ul></div>",
    f"<header><h3>Media</h3></header><div><ul><li>{TITLE}</li></ul></div>",
    # A paragraph label ends the media section.
    f"<h1>Jane Doe</h1><h2>Blog</h2><p>post</p><p>Papers:</p><p>{TITLE}</p>",
    f"<h2>Interviews</h2><p>x</p><div><strong>Publications</strong><p>{TITLE}</p></div>",
    f"<h2>Media</h2><ul><li>Interview on TV</li></ul><p><b>Working Papers</b></p><ul><li>{TITLE}</li></ul>",
    f"<nav><h3>Media</h3><a>x</a></nav><div><ul><li>{TITLE}</li></ul></div>",
    # No publications heading or label on the page: nothing is filtered.
    f"<h2>Blog</h2><p>post</p><p>{TITLE}</p>",
])
def test_papers_after_a_media_heading_are_kept_when_their_own_section_has_no_heading(html):
    pubs = [{"title": TITLE}]
    assert drop_media_items(pubs, html) == pubs


@pytest.mark.parametrize("label", ["Job Market Paper", "Job market papers", "Ongoing projects",
                                   "Ongoing research", "Current projects", "Current work",
                                   "Research projects", "Selected work", "Selected Works"])
@pytest.mark.parametrize("tag", ["h2", "b"])
def test_research_labels_end_a_media_section(label, tag):
    """A Media/Press heading directly above "Job Market Paper" or "Ongoing
    projects" on a page that also has a Publications heading."""
    html = (f"<h2>Publications</h2><p>A Real Working Paper Title</p>"
            f"<h2>In the Press</h2><p>Interview in the FT</p><p><{tag}>{label}</{tag}></p><p>{TITLE}</p>")
    pubs = [{"title": TITLE}]
    assert drop_media_items(pubs, html) == pubs


def test_bold_media_section_after_publications_label_still_drops():
    html = (f"<p><b>Publications</b></p><p>{TITLE}</p>"
            "<h3>In the Media</h3><p>Saab vänder sig till startups – scoutat över 500 bolag</p>")
    pubs = [{"title": TITLE}, {"title": "Saab vänder sig till startups – scoutat över 500 bolag"}]
    assert drop_media_items(pubs, html) == pubs[:1]
