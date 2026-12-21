"""Causes of the data bugs the daily spot-check logged 14-19 Dec 2026.

Phantom co-authors built from the page owner's name or URL handle ("Shengjin
Fei" on Jinfei Sheng's site), several people run into one name, placeholder
names ("Zhiwei Unknown"), surname-first bylines ("Barbier E.B.", "Tingley
Dustin"), a particle read as the given name ("De" Frahan), glued initials
("On" Skans), particle spacing ("Lebarbanchon"), title characters (ﬁ, soft
hyphen), co-author notes in titles, arXiv numbers read as years, and talks on
Cristin profile pages.
"""
from unittest.mock import MagicMock, patch

from pathlib import Path

import pytest

from backend.database.identity import same_person
from backend.database.researchers import is_bad_researcher_name, is_null_name
from backend.pipeline.paper_saver import (
    PaperSaver, _author_id_cache, _merged_into, _split_author, phantom_byline_positions,
    plausible_year, same_paper_author,
)
from backend.pipeline.publication import clean_title, strip_coauthor_note
from backend.pipeline.section_filter import drop_media_items


@pytest.fixture(autouse=True)
def _clear_caches():
    _author_id_cache.clear()
    _merged_into.clear()
    yield
    _author_id_cache.clear()
    _merged_into.clear()


def _byline(*names):
    return [(f, l, False) for f, l in names]


# ── Phantom bylines ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("owner, url, phantom", [
    # researcher 196248 on paper 549438
    (("Jinfei", "Sheng"), "https://sites.google.com/site/shengjinfei/", ("Shengjin", "Fei")),
    # 198288 on paper 550809: the site title "Emrehan Aktug" split wrongly
    (("Emrehan", "Aktuğ"), "https://sites.google.com/view/emrehanaktug/research", ("Emre", "Hanaktug")),
    # 145347 on paper 365858
    (("Zhaoguo", "Zhan"), "https://sites.google.com/site/zhaoguozhan", ("Guozhan", "Zhao")),
    # 181040 on paper 497483: "E. Vakulenko" read as a name
    (("Elena", "Vakulenko"), "https://www.hse.ru/en/staff/vakulenko", ("Eva", "Kulenko")),
    # 228628 on paper 675425: the URL handle
    (("Óscar", "Ávila"), "https://sites.google.com/view/oavilamo/home/work-in-progress", ("Oavi", "Lamo")),
])
def test_owner_name_or_url_handle_split_into_a_coauthor_is_dropped(owner, url, phantom):
    owners = [{"id": 1, "first_name": owner[0], "last_name": owner[1]}]
    byline = _byline(owner, phantom, ("Frank", "Kleibergen"))
    assert phantom_byline_positions(byline, owners, url) == {1: "handle"}


def test_real_coauthors_and_the_owner_are_kept():
    owners = [{"id": 1, "first_name": "Can", "last_name": "Sever"}]
    byline = _byline(("Can", "Sever"), ("Ata", "Cansever"), ("Ruud", "de Mooij"))
    assert phantom_byline_positions(byline, owners, "https://sites.google.com/view/cansever/research") == {}
    # A tracked URL that is not the owner's own handle (here a co-author's
    # site tracked under the wrong person) is no evidence either.
    owners = [{"id": 1, "first_name": "Patrick", "last_name": "Agte"}]
    byline = _byline(("Patrick", "Agte"), ("Nano", "Ochoa"))
    assert phantom_byline_positions(byline, owners, "https://sites.google.com/view/nanoochoa") == {}
    # A handle holding another given name is that person's page filed under
    # the wrong record (126222 Yongquan Cao tracks yamingcao; paper 620610).
    owners = [{"id": 1, "first_name": "Yongquan", "last_name": "Cao"}]
    byline = _byline(("Yongquan", "Cao"), ("Yaming", "Cao"), ("Sarra", "Ben Yahmed"))
    assert phantom_byline_positions(byline, owners, "https://sites.google.com/view/yamingcao/research") == {}
    owners = [{"id": 1, "first_name": "Maria", "last_name": "Lombardi"}]
    byline = _byline(("Maria", "Lombardi"), ("Michele", "Lombardi"))
    assert phantom_byline_positions(byline, owners, "https://sites.google.com/site/lombardimichele1975/") == {}
    # So an English given name in the handle is not evidence either: Conroy
    # Lau (949) is Chun Pong Lau (415), merged by review (same OpenAlex ID).
    owners = [{"id": 1, "first_name": "Chun Pong", "last_name": "Lau"}]
    byline = _byline(("Chun Pong", "Lau"), ("Conroy", "Lau"))
    assert phantom_byline_positions(byline, owners, "https://www.conroylau.com/research") == {}
    # No owner: the URL is not evidence of anything.
    assert phantom_byline_positions(_byline(("Oavi", "Lamo")), [], "https://x.org/oavilamo") == {}


def test_several_people_in_one_name_are_dropped():
    # researcher 199745 on paper 554285, 200745 on paper 506510
    owners = [{"id": 27322, "first_name": "Verónica", "last_name": "Amarante"}]
    byline = _byline(("Verónica", "Amarante"), ("Verónica Amarante Andrés Rius", "Andrea Vigorito"))
    assert phantom_byline_positions(byline, owners, "https://example.org") == {1: "fused"}
    byline = _byline(("Ramón", "Adalid"), ("Ramón Adalid Álvaro", "Álvarez-Blázquez"),
                     ("Álvaro", "Álvarez-Blázquez"))
    assert phantom_byline_positions(byline, [], "https://example.org") == {1: "fused"}
    # A longer name of one person is not two people.
    byline = _byline(("Ana", "Lopez"), ("Ana Lopez", "Garcia"))
    assert phantom_byline_positions(byline, [], "https://example.org") == {}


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


def _save(authors, owners=(), existing=(), resolve=(500, 501, 502), title="A Paper",
          url="https://sites.google.com/site/shengjinfei/"):
    conn, cursor = _existing_paper_conn()
    with patch("backend.pipeline.paper_saver.get_connection", return_value=conn), \
         patch("backend.pipeline.paper_saver._page_owners", return_value=(list(owners), None)), \
         patch("backend.pipeline.paper_saver._paper_authors", return_value=list(existing)), \
         patch("backend.pipeline.paper_saver._merge_compatible_authors"), \
         patch("backend.pipeline.paper_saver.prefetch_disambiguation"), \
         patch("backend.pipeline.paper_saver.get_researcher_id", side_effect=list(resolve)) as rid:
        PaperSaver.save_publications(url, [{"title": title, "authors": authors, "status": "working_paper"}])
    inserted = [c.args[1] for c in cursor.execute.call_args_list if "INSERT IGNORE INTO authorship" in c.args[0]]
    return inserted, rid, cursor


def test_saver_skips_the_phantom_and_keeps_the_rest():
    owner = {"id": 43762, "first_name": "Jinfei", "last_name": "Sheng"}
    inserted, rid, _ = _save([["Jinfei", "Sheng"], ["Shengjin", "Fei"], ["Longjiang", "He"]],
                             owners=[owner], resolve=[178237])
    assert inserted == [(43762, 7, 1), (178237, 7, 3)]
    rid.assert_called_once()


# ── Name parts ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("author, expected", [
    (["Barbier", "E.B."], ("E.B.", "Barbier")),        # researcher 224652
    (["Umanskaya", "V.I."], ("V.I.", "Umanskaya")),    # 224667
    (["E. B.", "Barbier"], ("E. B.", "Barbier")),
    (["De", "Frahan"], ("", "De Frahan")),             # 787: surname only
    (["Des", "Lee"], ("Des", "Lee")),                  # "Des" is also a given name
    (["Ben", "Jones"], ("Ben", "Jones")),              # particles that are given names
    (["Di", "Wang"], ("Di", "Wang")),
    (["Van", "Nguyen"], ("Van", "Nguyen")),
    (["Zhiwei", "Unknown"], ("", "Zhiwei")),           # 224963: surname-less, refused
    (["Author", "Unknown"], ("", "Author")),           # 230445
])
def test_split_author(author, expected):
    assert _split_author(author) == expected


def test_unknown_is_a_placeholder():
    assert is_null_name("Unknown") and is_null_name(" anonymous ")
    assert is_bad_researcher_name("Zhiwei", "Unknown")
    assert is_bad_researcher_name("Unknown", "Farber")
    assert not is_bad_researcher_name("Nan", "Li")


# ── One person twice on a paper ─────────────────────────────────────────────

@pytest.mark.parametrize("a, b", [
    (("On", "Skans"), ("Oskar Nordström", "Skans")),        # 84618 / 12186
    (("Tingley", "Dustin"), ("Dustin H.", "Tingley")),      # 225172 / 4812
    (("T.", "Lebarbanchon"), ("Thomas", "Le Barbanchon")),  # 225069 / 20236
])
def test_same_paper_author_accepts_the_reported_twins(a, b):
    assert same_paper_author(*a, *b) and same_paper_author(*b, *a)


@pytest.mark.parametrize("a, b", [
    (("Wang", "Wei"), ("Wei", "Wang")),          # two co-authors are possible
    (("Li", "Wang"), ("Lei", "Wang")),
    (("Jo", "Ara"), ("Jonathan", "Ara")),        # a given name, not two initials
    (("Ma", "Golding"), ("Mary", "Golding")),
    (("Danilo", "Olivei"), ("Giovanni P.", "Olivei")),
])
def test_same_paper_author_keeps_different_people_apart(a, b):
    assert not same_paper_author(*a, *b)


def test_particle_written_together_is_the_same_surname():
    assert same_person("T.", "Lebarbanchon", "Thomas", "Le Barbanchon")
    assert same_person("Anna", "Vandenberg", "Anna", "van den Berg")
    assert not same_person("Anna", "Vandenberg", "Anna", "Berg")


# ── Titles and years ────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw, expected", [
    ("Matching Mechanisms and Justiﬁed Envy", "Matching Mechanisms and Justified Envy"),   # paper 672874
    ("Personal- und Drittmittelausstattung im Ver\u00adgleich", "Personal- und Drittmittelausstattung im Vergleich"),
    ("A\u200bB Testing", "AB Testing"),
    ("Cabinet Reshuffles and Parliamentary No\u00adConfidence Motions",
     "Cabinet Reshuffles and Parliamentary No-Confidence Motions"),
    ("Lohnlücke zwischen Ost\u00ad und Westdeutschland", "Lohnlücke zwischen Ost- und Westdeutschland"),
    ("Survey Response and Observed Behavior\u200d: Values", "Survey Response and Observed Behavior: Values"),
    # mojibake ("Ã\u00ad" is "í") and Persian joiners are left alone
    ("K prostorovÃ©mu zabezpeÄ\x8denÃ\u00ad VÅ\xa0E", "K prostorovÃ©mu zabezpeÄ\x8denÃ\u00ad VÅ\xa0E"),
    ("CÃ³ cáº§n khÃ\u00ad háº\u00adu", "CÃ³ cáº§n khÃ\u00ad háº\u00adu"),
    ("بی\u200cثباتی سیاستهای پولی", "بی\u200cثباتی سیاستهای پولی"),
])
def test_clean_title_spells_out_ligatures_and_drops_invisible_characters(raw, expected):
    assert clean_title(raw) == expected


@pytest.mark.parametrize("title, authors, expected", [
    ("Monotonicity in streaming problems (joint with G. Bergantiños)", [],     # paper 672905
     "Monotonicity in streaming problems"),
    ("Home Town Labor Markets and Degree Choice (with Ryan Mather)", [["Ryan", "Mather"]],
     "Home Town Labor Markets and Degree Choice"),
    ("Numerical Methods for Macroeconomists (with Julia and Matlab codes)", [["Ana", "Julia"]],
     "Numerical Methods for Macroeconomists (with Julia and Matlab codes)"),
    ("Relocation from China (with Chinese Characteristics)", [["Wei", "Chen"]],
     "Relocation from China (with Chinese Characteristics)"),
    ("A Paper (with Ryan Mather)", [], "A Paper (with Ryan Mather)"),
    ("Policies in a Heterogeneous World: (with Robert John McCann)", [["Robert John", "McCann"]],
     "Policies in a Heterogeneous World"),
    ("Many-to-Many Matchings, (with Zhenhua Jiao)", [["Zhenhua", "Jiao"]], "Many-to-Many Matchings"),
])
def test_strip_coauthor_note(title, authors, expected):
    assert strip_coauthor_note(title, authors) == expected


def test_title_stored_with_its_note_is_renamed_not_duplicated():
    _, _, cursor = _save([["Juan D.", "Moreno-Ternero"]], resolve=[14863],
                         title="Monotonicity in streaming problems (joint with G. Bergantiños)")
    renames = [c.args for c in cursor.execute.call_args_list
               if c.args[0].startswith("UPDATE papers SET title = %s, title_hash = %s WHERE title_hash")]
    assert len(renames) == 1 and renames[0][1][0] == "Monotonicity in streaming problems"


@pytest.mark.parametrize("year, expected", [
    ("2082", None), ("2305", None), ("2411", None), (2050, None),   # paper 67547; arXiv YYMM
    ("2024", "2024"), (None, None), ("n.d.", "n.d."),
])
def test_plausible_year(year, expected):
    assert plausible_year(year) == expected


# ── Cristin profile categories ──────────────────────────────────────────────

UIB = """<html><body><h2>Publications</h2>
<h3>Academic article</h3><ul><li>Smith (2020). Competition law through an Ordoliberal Lens.</li></ul>
<h3>Media interview</h3><ul><li>(2023). Knuser håp om egen strømpris for utenlandskabler.</li></ul>
<h3>Other presentation</h3><ul><li>(2026). Introduction to the 10th Athens Conference on EU Energy Law.</li></ul>
<h3>Lecture</h3><ul><li>(2020). Moderation and Chairing of the Role and Scope of Energy Regulation.</li></ul>
</body></html>"""


def test_cristin_talks_and_interviews_are_dropped():
    pubs = [{"title": "Competition law through an Ordoliberal Lens"},
            {"title": "Knuser håp om egen strømpris for utenlandskabler"},
            {"title": "Introduction to the 10th Athens Conference on EU Energy Law"},
            {"title": "Moderation and Chairing of the Role and Scope of Energy Regulation"}]
    kept = [p["title"] for p in drop_media_items(pubs, UIB, "https://www4.uib.no/x")]
    assert kept == ["Competition law through an Ordoliberal Lens"]


def test_repair_script_spaces_initials():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "repair_spot_check_20261219",
        Path(__file__).resolve().parent.parent / "scripts" / "repair_spot_check_20261219.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod._spaced_initials("M.E.") == "M. E."
    assert mod._spaced_initials("G. R.") == "G. R."
    assert mod._spaced_initials("E.-M.") == "E.-M."
    assert "initials_surnames" in mod.STEPS
    assert mod.STEPS.index("initials_surnames") < mod.STEPS.index("paper_author_twins")


# ── 20-21 Dec findings ──────────────────────────────────────────────────────

def test_owner_handle_contracted_from_the_surname_is_a_phantom():
    # 234206 "Sveman Fre" on paper 699983, svemanfre.github.io (Sveva Manfredi)
    owners = [{"id": 37815, "first_name": "Sveva", "last_name": "Manfredi"}]
    byline = _byline(("Sveva", "Manfredi"), ("Sveman", "Fre"), ("Julia", "Cagé"))
    assert phantom_byline_positions(byline, owners, "https://svemanfre.github.io/research/") == {1: "handle"}


def test_given_names_before_another_record_are_not_a_second_person():
    # paper 11859: "Mohammad R Jahan-Parvar" next to a "Jahan Parvar" record
    byline = _byline(("Mohammad R", "Jahan-Parvar"), ("Jahan", "Parvar"), ("Anna", "Smith"))
    assert phantom_byline_positions(byline, [], "https://x.org") == {}
    byline = _byline(("Michael Jeffrey Andrews", "Lauren Russell"), ("Lauren", "Russell"))
    assert phantom_byline_positions(byline, [], "https://x.org") == {0: "fused"}


@pytest.mark.parametrize("byline,owners", [
    ([("Juan Carlos", "Perez Garcia"), ("Carlos", "Perez")], []),
    ([("Ana Paula", "Silva Santos"), ("Paula", "Silva")], []),
    ([("Maria Jose", "Garcia Lopez"), ("Jose", "Garcia")], [{"first_name": "Jose", "last_name": "Garcia"}]),
    ([("Jean Pierre", "Dupont Martin"), ("Pierre", "Dupont")], []),
    ([("Juan Carlos", "Perez Garcia"), ("Ana", "Smith")], [{"first_name": "Carlos", "last_name": "Perez"}]),
])
def test_a_name_in_the_middle_does_not_split_a_real_name(byline, owners):
    from backend.pipeline.paper_saver import fused_remainder
    byline = _byline(*byline)
    assert 0 not in phantom_byline_positions(byline, owners, "https://x.org")
    assert fused_remainder(byline, 0, owners) is None


def test_fused_name_keeps_the_one_other_person():
    from backend.pipeline.paper_saver import fused_remainder
    # 233696 "Fabio Trojani C. Ortelli" on paper 695591
    byline = _byline(("Fabio", "Trojani"), ("Fabio Trojani", "C. Ortelli"))
    assert phantom_byline_positions(byline, [], "https://x.org") == {1: "fused"}
    assert fused_remainder(byline, 1, []) == ("C.", "Ortelli")
    # The leftover is the same person reversed, or another author: nothing to keep.
    byline = _byline(("Corinne", "Low"), ("Corinne Low Low", "Corinne"))
    assert fused_remainder(byline, 1, []) is None
    byline = _byline(("Dimitris", "Papanikolaou"), ("Dimitris Papanikolaou Andrea", "Eisfeldt"),
                     ("Andrea", "Eisfeldt"))
    assert fused_remainder(byline, 1, []) is None
    # Two people left over: nothing to keep.
    byline = _byline(("Verónica", "Amarante"), ("Verónica Amarante Andrés Rius", "Andrea Vigorito"))
    assert fused_remainder(byline, 1, []) is None


def test_bracketed_given_name():
    # 67852 "A (Anne) Opschoor" on paper 275330
    assert _split_author(["A (Anne)", "Opschoor"]) == ("Anne", "Opschoor")
    assert _split_author(["A. (Anne)", "Opschoor"]) == ("Anne", "Opschoor")
    assert _split_author(["Anne (Annie)", "Opschoor"])[0] == "Anne (Annie)"


@pytest.mark.parametrize("title, venue, ok", [
    ("Green Finance: The Macro Perspective — Editorial", "Vierteljahreshefte zur Wirtschaftsforschung", False),
    ("Editorial: Climate Risk and Central Banks", None, False),
    ("Introduction to the Special Issue on Inequality", None, False),
    ("Editorial Boards and Gender", None, True),
    ("Der österreichische Sozialstaat in der Covid-19-Krise Editorial", None, False),
    ("The Economics of the Editorial", None, True),
    # Theses stay (a thesis venue never makes a "published" event).
    ("Electricity Networks and Generation Market Power", "PhD dissertation, Dept. of Economics, K.U.Leuven", True),
])
def test_editorials_are_not_papers(title, venue, ok):
    from backend.pipeline.publication import validate_publication
    assert validate_publication({"title": title, "venue": venue, "authors": [["Anna", "Smith"]]}) is ok


def test_course_lists_are_not_papers():
    html = """<h2>Working Papers</h2><p>The benefits and costs of agricultural R&D as climate mitigation</p>
              <h2>Teaching</h2><p>Energy Economics and Policy (undergraduate and masters)</p>
              <p>Dynamic Optimization workshops (PhD)</p>"""
    pubs = [{"title": "Dynamic Optimization workshops (PhD)"},
            {"title": "The benefits and costs of agricultural R&D as climate mitigation"}]
    kept = drop_media_items(pubs, html, "https://www.diegoscardoso.com/")
    assert [p["title"] for p in kept] == ["The benefits and costs of agricultural R&D as climate mitigation"]


def test_edited_volume_chapter_is_not_a_journal_outcome():
    from backend.publication_rules import is_journal_venue, status_change_suppression_reason
    venue = ("In Natasha Loges and Joe Davies (eds.). In a New Key: Studies of Women Pianists . "
             "Oxford: Oxford University Press")
    assert not is_journal_venue(venue)
    assert status_change_suppression_reason("accepted", venue, "2027", 2026) == "no journal venue"
    assert is_journal_venue("Information Economics and Policy")
    assert is_journal_venue("Inflation Report") is True


@pytest.mark.parametrize("venue, series", [
    ("KRTK-KTI Working Papers", True),
    ("Kiel Working Paper No. 2201", True),
    ("Bank of Italy Working Papers, 1234", True),
    ("Review of Economic Studies; NBER Working Paper 123", False),
    ("Journal of Finance", False),
    ("Tinbergen Institute 24-049/III", False),
])
def test_any_institutions_working_paper_series(venue, series):
    from backend.publication_rules import is_working_paper_series
    assert is_working_paper_series(venue) is series


# ── Review of #401: handles and the OpenAlex gate ───────────────────────────

@pytest.mark.parametrize("owner, url, coauthor", [
    (("Maria", "Lombardi"), "https://sites.google.com/view/marcolombardi", ("Marco", "Lombardi")),
    (("Daniel", "Weber"), "https://sites.google.com/view/danielaweber", ("Daniela", "Weber")),
    (("Yong", "Cao"), "https://sites.google.com/view/yongquancao", ("Yongquan", "Cao")),
])
def test_a_handle_must_be_the_owners_given_name_not_share_its_start(owner, url, coauthor):
    owners = [{"id": 1, "first_name": owner[0], "last_name": owner[1]}]
    byline = _byline(owner, coauthor)
    assert phantom_byline_positions(byline, owners, url) == {}


@pytest.mark.parametrize("owner, url", [
    (("Sveva", "Manfredi"), "https://svemanfre.github.io/research/"),
    (("Óscar", "Ávila"), "https://sites.google.com/view/oavilamo/home"),
    (("Sarra", "Ben Yahmed"), "https://sites.google.com/site/sarrabenyahmed/"),
    (("Chun Pong", "Laurent"), "https://cplaurent.github.io/"),
])
def test_owner_handles_still_fit(owner, url):
    from backend.pipeline.paper_saver import _handle_fits_owner, _url_handles
    owners = [{"id": 1, "first_name": owner[0], "last_name": owner[1]}]
    assert any(_handle_fits_owner(h, owners) for h in _url_handles(url))


def _repair_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "repair_spot_check_20261219",
        Path(__file__).resolve().parent.parent / "scripts" / "repair_spot_check_20261219.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_openalex_names_in_last_first_order_match():
    mod = _repair_module()
    assert mod._same_display_name("C. Ortelli", "Ortelli, Claudio")
    assert mod._same_display_name("Claudio Ortelli", "Ortelli, Claudio")
    assert mod._same_display_name("James A. Schmitz", "James A. Schmitz, Jr.")
    assert not mod._same_display_name("Da Silva", "Anibal Emiliano da Silva")


def test_fused_rows_are_unlinked_only_with_openalex_evidence():
    mod = _repair_module()
    ev = mod._fused_evidence
    assert ev("Basit Zafar Theresa Kuchler", ["Basit Zafar", "Kuchler, Theresa"]) == "unlink"
    assert ev("Basit Zafar Theresa Kuchler", []) == "no_openalex"
    assert ev("Bernhard Clemm von Hohenberg", ["Bernhard Clemm von Hohenberg", "A. Smith"]) == "one_author"
    # A partial OpenAlex name is not two people
    assert ev("Bernhard Clemm von Hohenberg", ["Bernhard Clemm", "A. Smith"]) == "unconfirmed"
    assert ev("Natalie Bau Bau Natalie", []) == "unlink"
    assert ev("Anton Tsoy Anton Tsoy", ["Anton Tsoy"]) == "unlink"
