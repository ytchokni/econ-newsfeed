"""Garbled-name twins: the matcher, the repair step and the runtime guards."""
import importlib.util
import sys
from pathlib import Path

import pytest

from backend.database.garbled_names import garbled_match, is_garbled, mask, repair_text
from backend.pipeline.paper_saver import _owner_byline_index

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "repair_researcher_identity.py"
if "repair_researcher_identity" in sys.modules:
    repair = sys.modules["repair_researcher_identity"]
else:
    _spec = importlib.util.spec_from_file_location("repair_researcher_identity", _SCRIPT)
    repair = importlib.util.module_from_spec(_spec)
    sys.modules["repair_researcher_identity"] = repair
    _spec.loader.exec_module(repair)


def _split(name: str) -> tuple[str, str]:
    first, _, last = name.rpartition(" ")
    return first, last


def _match(garbled: str, clean: str):
    return garbled_match(*_split(garbled), *_split(clean))


# ---------------------------------------------------------------- matcher

@pytest.mark.parametrize("garbled, clean, kind", [
    ("Mich&le Tertilt", "Michèle Tertilt", "wildcard"),
    ("Jos� V. Ramirez", "José V. Ramirez", "wildcard"),
    ("Jos? V. Ramirez", "José V. Ramirez", "wildcard"),
    ("Karsten M&uller", "Karsten Müller", "wildcard"),  # BibTeX M\"uller
    ('Jaanika Merik"ll', "Jaanika Meriküll", "wildcard"),
    ("Battal Do&an", "Battal Doğan", "wildcard"),
    ("Y±ld±z Akkaya", "Yıldız Akkaya", "wildcard"),
    ("Jean-Michel ‰tienne", "Jean-Michel Étienne", "wildcard"),
    ("Mich&le Tertilt", "Michele Tertilt", "wildcard"),  # clean record stored without accent
    ("Renaud Bourlè", "Renaud Bourlès", "dropped_letter"),
    ("Ã…smund Hermansen", "Åsmund Hermansen", "repaired"),
    ("Elisa J&aacutecome", "Elisa Jácome", "repaired"),
    ("// K. Desmet", "Klaus Desmet", "repaired"),
])
def test_garbled_names_match_their_clean_twin(garbled, clean, kind):
    assert kind in (_match(garbled, clean) or set())


@pytest.mark.parametrize("garbled, clean", [
    ("Bo Li", "Bo Lu"),                       # different people, nothing garbled
    ("Bo L?", "Bo Lu"),                       # too few known letters to stand for a name
    ("Bo Li", "Bo Li"),                       # same name: not a garbled twin
    ("Mich&le Tertilt", "Michael Tertilt"),   # the wildcard is one letter, not two
    ("Mich&le Tertilt", "Michèle Terti"),
    ("Xavier Giné", "Xavier Giner"),          # Giné is a complete name
    ("Francisco Martí", "Francisco Martin"),
    ("Macarena Montané", "Macarena Montañés"),  # the letter before the lost one differs
    ("Zoran Ivković", "Zoran Ivkovich"),
    ("Mich&le Tertilt", "Mich&le Tertilt"),   # the "clean" side must itself be clean
    ("Karsten M&uller", "Karsten Muhler"),
    ("Ma&k Smith", "Mahk Smith"),             # 'h' is never an accented letter
])
def test_garbled_matcher_rejects_different_names(garbled, clean):
    assert _match(garbled, clean) is None


@pytest.mark.parametrize("garbled, clean", [
    ("Battal Do&an", "Battal Dogan"),   # clean twin stored without the accent
    ("J. Da±vila", "Julio Davila"),     # the symbol stood for no letter
    ("Yener Altunba±", "Yener Altunbas"),
])
def test_wildcard_still_matches_unaccented_twins(garbled, clean):
    assert "wildcard" in (_match(garbled, clean) or set())


def test_bo_li_and_bo_lu_never_match_in_either_direction():
    assert garbled_match("Bo", "Li", "Bo", "Lu") is None
    assert garbled_match("Bo", "Lu", "Bo", "Li") is None
    assert garbled_match("Bo", "L&", "Bo", "Lu") is None


def test_lost_given_name_is_reported_as_its_own_kind():
    assert _match("‰. Fize", "É. Fize") == {"unknown_token"}
    assert _match("? Kroencke", "Tobin Kroencke") == {"unknown_token"}
    assert garbled_match("M.", "?", "M.", "Smith") is None  # a surname is never guessed


def test_given_name_dropped_letter_still_matches_by_name():
    """André/Andrés match by name; the repair step holds them for review."""
    assert _match("André Silva", "Andrés Silva") == {"dropped_letter"}


def test_repair_text_and_mask():
    assert repair_text("J&aacutecome") == "Jácome"
    assert repair_text("S&eacute;bastián") == "Sébastián"
    assert repair_text("Ã…smund") == "Åsmund"
    assert repair_text("forÃªt") == "forêt"
    assert repair_text("Michèle") == "Michèle"
    assert repair_text("McKinsey & Company") == "McKinsey & Company"
    assert mask("Mich&le") == "Mich?le"
    assert mask("Casta~neda") == "Castaneda"
    assert mask("// K.") == "K."
    assert mask("Amiresla­­m") == "Amireslam"


def test_is_garbled():
    assert is_garbled("Mich&le", "Tertilt")
    assert is_garbled("Elisa", "J&aacutecome")
    assert not is_garbled("Natália", "Monteiro")
    assert not is_garbled("Natália", "Monteiro")  # decomposed accent
    assert not is_garbled("Chad", " Carson")             # extra space
    assert not is_garbled("Renaud", "Bourlès")
    assert not is_garbled("Pedro C.", "Sant’Anna")


# ---------------------------------------------------------------- runtime guards

def test_owner_routing_accepts_a_garbled_byline_of_the_owner():
    owners = [{"id": 7, "first_name": "Battal", "last_name": "Doğan"}]
    assert _owner_byline_index(owners, [("Battal", "Do&an"), ("Sinan", "Ertemel")]) == {0: 7}
    assert _owner_byline_index(owners, [("Bo", "Li")]) == {}
    # A lost given name alone does not name the owner.
    fize = [{"id": 8, "first_name": "Étienne", "last_name": "Fize"}]
    assert _owner_byline_index(fize, [("‰.", "Fize")]) == {}


# ---------------------------------------------------------------- repair step

@pytest.fixture
def dry_run(monkeypatch):
    monkeypatch.setattr(repair, "APPLY", False)
    repair.REPORT.clear()
    yield
    repair.REPORT.clear()


def _person(rid, first, last, oa=None):
    return {"id": rid, "first_name": first, "last_name": last, "openalex_author_id": oa}


PEOPLE = [
    _person(1, "Michèle", "Tertilt", "A1"),
    _person(2, "Mich&le", "Tertilt"),            # shares paper 10 with 1
    _person(3, "Renaud", "Bourlès"),
    _person(4, "Renaud", "Bourlè"),              # shares a personal site with 3
    _person(5, "Bo", "Li"),
    _person(6, "Bo", "Lu"),                      # shares a paper with 5: never merged
    _person(7, "Karsten", "M&uller"),            # no evidence: review only
    _person(8, "Karsten", "Müller"),
    _person(9, "Gernot", 'M"ller'),              # two clean twins with evidence: review
    _person(11, "Gernot", "Müller"),
    _person(12, "Gernot J.", "Müller"),
    _person(13, "André", "Silva"),               # given-name dropped letter: review
    _person(14, "Andrés", "Silva"),
    _person(15, "Yener", "Altunba±", "A15"),     # same OpenAlex ID as 16
    _person(16, "Yener", "Altunbas", "A15"),
]
PAPERS = {1: {10}, 2: {10}, 5: {20}, 6: {20}, 9: {30, 31}, 11: {30}, 12: {31}, 13: {40}, 14: {40}}
URLS = {3: ["https://sites.google.com/view/rbourles/home"],
        4: ["http://sites.google.com/view/rbourles/research"],
        8: ["https://sites.google.com/view/other"], 7: ["https://sites.google.com/view/someone"]}
WEIGHTS = {1: (2, 30), 2: (0, 1), 3: (0, 5), 4: (1, 2), 15: (0, 1), 16: (1, 9)}


def _routes(monkeypatch, people=PEOPLE, papers=PAPERS):
    def fetch_all(sql, params=None):
        if "SELECT id, first_name, last_name, openalex_author_id FROM researchers" in sql:
            return people
        if "SELECT researcher_id, publication_id FROM authorship" in sql:
            return [{"researcher_id": r, "publication_id": p} for r in params for p in papers.get(r, ())]
        if "SELECT researcher_id, url FROM researcher_urls" in sql:
            return [{"researcher_id": r, "url": u} for r in params for u in URLS.get(r, ())]
        if "AS n_urls" in sql:
            by_id = {p["id"]: p for p in people}
            return [{**by_id[r], "n_urls": WEIGHTS.get(r, (0, 0))[0], "n_follows": 0,
                     "n_pubs": WEIGHTS.get(r, (0, 0))[1]} for r in params]
        raise AssertionError(f"unexpected query: {sql[:120]}")
    monkeypatch.setattr(repair, "fetch_all", fetch_all)


def test_step_merges_only_with_evidence_and_lists_the_rest(monkeypatch, dry_run):
    _routes(monkeypatch)
    counts = repair.merge_garbled_name_twins()
    plan = {m["keep"]: m for m in repair.REPORT["merge_garbled_name_twins"]}
    assert set(plan) == {1, 4, 16}
    assert plan[1]["merge"] == [{"id": 2, "name": "Mich&le Tertilt"}]
    assert plan[1]["evidence"] == {"2": ["shared_papers=1"]}
    # The corrupted record survives (it tracks the URL) but takes the clean name.
    assert plan[4]["name"] == "Renaud Bourlès" and plan[4]["merge"] == [{"id": 3, "name": "Renaud Bourlès"}]
    # Evidence is listed under the merged record, here the clean one.
    assert plan[4]["evidence"] == {"3": ["shared_site=sites.google.com/view/rbourles"]}
    assert plan[16]["evidence"] == {"15": ["same_openalex_id"]}
    assert counts["records_merged"] == 3 and counts["applied"] == 0
    review = repair.REPORT
    assert [e["garbled"]["id"] for e in review["merge_garbled_name_twins_review_no_evidence"]] == [7]
    assert {e["clean"]["id"] for e in review["merge_garbled_name_twins_review_several_clean_records"]} == {11, 12}
    assert [e["garbled"]["id"] for e in review["merge_garbled_name_twins_review_given_name_dropped_letter"]] == [13]
    merged = {d["id"] for m in plan.values() for d in m["merge"]} | set(plan)
    assert not merged & {5, 6}  # Bo Li / Bo Lu share a paper but never match by name


MULLERS = [
    _person(21, "Max", "Müller"),
    _person(22, "Gernot", "Müller"),
    _person(23, "M.", 'M"ller'),
]


def test_initials_with_only_some_papers_shared_go_to_review(monkeypatch, dry_run):
    """'M. M"ller' sits on paper 50 with Max and Gernot Müller, plus paper 51
    Max is not on: one shared paper does not make the initial Max."""
    _routes(monkeypatch, MULLERS, {21: {50}, 22: {50}, 23: {50, 51}})
    counts = repair.merge_garbled_name_twins()
    assert counts["records_merged"] == 0
    held = repair.REPORT["merge_garbled_name_twins_review_initials_some_papers_shared"]
    assert [(e["garbled"]["id"], e["clean"]["id"]) for e in held] == [(23, 21)]


def test_initials_merge_when_all_their_papers_are_shared(monkeypatch, dry_run):
    _routes(monkeypatch, MULLERS, {21: {50, 51, 52}, 22: {50}, 23: {50, 51}})
    counts = repair.merge_garbled_name_twins()
    assert counts["records_merged"] == 1
    assert repair.REPORT["merge_garbled_name_twins"][0]["merge"] == [{"id": 23, "name": 'M. M"ller'}]


def test_step_apply_merges_with_backup_and_renames_survivor(monkeypatch, dry_run):
    _routes(monkeypatch)
    names = {p["id"]: {"first_name": p["first_name"], "last_name": p["last_name"]} for p in PEOPLE}
    groups, merged = [], []

    class Cursor:
        def execute(self, sql, params=()):
            self.last = None
            if sql.startswith("SELECT first_name, last_name FROM researchers"):
                self.last = dict(names[params[0]])
            elif sql.startswith("UPDATE researchers SET"):
                col = sql.split("SET ")[1].split(" ")[0]
                names[params[1]][col] = params[0]

        def fetchone(self):
            return self.last

        def close(self):
            pass

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def cursor(self, **kw):
            return Cursor()

        def commit(self):
            groups.append(list(repair._GROUPS))

        def rollback(self):
            pass

    monkeypatch.setattr(repair, "APPLY", True)
    monkeypatch.setattr(repair, "BACKUP", None)
    monkeypatch.setattr(repair, "get_connection", lambda: Conn())
    monkeypatch.setattr(repair, "_merge_with_backup",
                        lambda cur, keep, dup: (merged.append((keep, dup)), names.pop(dup)))
    counts = repair.merge_garbled_name_twins()
    assert counts["applied"] == 3
    assert sorted(merged) == [(1, 2), (4, 3), (16, 15)]
    assert names[4] == {"first_name": "Renaud", "last_name": "Bourlès"}
    assert names[1] == {"first_name": "Michèle", "last_name": "Tertilt"}
    # The rename is recorded so --undo restores the corrupted spelling too.
    assert ["set", "researchers", "last_name", [[4, "Bourlè", "Bourlès"]]] in [op for g in groups for grp in g
                                                                              for op in grp]


def test_clean_spelling_keeps_a_spelled_out_given_name():
    clean = {"first_name": "Juan", "last_name": "Muñoz"}
    assert repair._clean_spelling({"first_name": "Juan S&eacute;bastián"}, clean) == {
        "first_name": "Juan Sébastián", "last_name": "Muñoz"}
    assert repair._clean_spelling({"first_name": "Jos� V."}, {"first_name": "José V.", "last_name": "R"}) == {
        "first_name": "José V.", "last_name": "R"}
    assert repair._clean_spelling({"first_name": "Renaud"}, {"first_name": "R.", "last_name": "Bourlès"}) == {
        "first_name": "Renaud", "last_name": "Bourlès"}


def test_site_key():
    assert repair.site_key("https://sites.google.com/view/rbourles/home") == "sites.google.com/view/rbourles"
    assert repair.site_key("https://www.econ.example.edu/people/x") == "econ.example.edu"
    assert repair.site_key("https://papers.ssrn.com/sol3/x") is None
    assert repair.site_key("https://scholar.google.com/citations?user=1") is None
