"""Main-affiliation choice (backend.enrichment.affiliation) and its repair script.

Recorded/synthetic fixtures only (tests/fixtures/mining); no network, no DB.
"""
import json
from pathlib import Path

import pytest

from backend.enrichment import affiliation as aff
from backend.enrichment.affiliation import Workplace, choose_primary, same_institution
from scripts import repair_affiliations as repair

FIXTURES = Path(__file__).parent / "fixtures" / "mining"
IDEAS_URL = "https://ideas.repec.org/e/psa901.html"


def text(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def wp(label, share=None, homepage=None):
    return Workplace(label=label, lines=(label,), share=share, homepage=homepage)


# ---------------------------------------------------------------- parsing

def test_parse_shares_labels_and_homepages():
    places = aff.parse_ideas_affiliations(text("ideas_author_shares.html"), IDEAS_URL)
    assert [(w.share, w.label) for w in places] == [
        (10, "Example Institute for Economic Research (EIER)"), (90, "Example University")]
    assert places[1].lines == ("Department of Economics", "Faculty of Social Sciences", "Example University")
    assert places[0].homepage == "http://www.example-institute.de/"
    assert places[1].handle == "RePEc:edi:dexmpno"
    # The person tab's own homepage is not a workplace homepage.
    assert all("sites.google.com" not in (w.homepage or "") for w in places)


def test_parse_single_workplace_without_share():
    places = aff.parse_ideas_affiliations(text("ideas_author.html"), IDEAS_URL)
    assert [(w.share, w.label) for w in places] == [(None, "Example University")]


def test_parse_ignores_other_hosts():
    assert aff.parse_ideas_affiliations(text("ideas_author_shares.html"), "https://evil.example/e/x.html") == []


# ---------------------------------------------------------------- choice

def test_largest_share_wins_over_first_listed():
    # Anne Neumann on IDEAS: (10%) DIW Berlin, (90%) NTNU.
    choice = choose_primary([wp("DIW Berlin", 10), wp("NTNU", 90)])
    assert (choice.label, choice.reason) == ("NTNU", "top_share")


def test_tie_goes_to_the_homepage_domain():
    # Wenzel Matiaske: (50%) DIW SOEP, (50%) Helmut Schmidt University; homepage hsu-hh.de/ipa.
    places = [wp("DIW Berlin", 50, "http://www.diw.de/soep/"),
              wp("Helmut Schmidt Universität Hamburg", 50, "http://www.hsu-hh.de/fgbwl/")]
    choice = choose_primary(places, ["http://www.hsu-hh.de/ipa"])
    assert (choice.label, choice.reason) == ("Helmut Schmidt Universität Hamburg", "homepage_domain")


def test_unresolved_tie_is_unknown():
    places = [wp("University of Maryland", 50, "https://www.rhsmith.umd.edu/"),
              wp("Universidad de Chile", 50, "http://www.fen.uchile.cl/")]
    assert choose_primary(places, ["https://sites.google.com/view/someone"]).label is None
    assert choose_primary(places).reason == "tie"


def test_shared_hosting_never_decides_a_tie():
    places = [wp("A University", 50, "https://sites.google.com/a/x"), wp("B Institute", 50, "https://b.org/")]
    assert choose_primary(places, ["https://sites.google.com/view/me"]).label is None


def test_tie_between_departments_of_one_institution():
    places = [Workplace("Universidad Complutense de Madrid", ("Dpto", "Universidad Complutense de Madrid"), 50),
              Workplace("Universidad Complutense de Madrid", ("ICAE", "Universidad Complutense de Madrid"), 50)]
    assert choose_primary(places).label == "Universidad Complutense de Madrid"


def test_missing_shares_make_a_tie():
    places = [wp("Example Institute", 5), wp("Example University")]
    assert choose_primary(places).reason == "tie"


def test_records_without_shares_need_the_homepage():
    places = [wp("Example Institute", homepage="http://www.example-institute.de/"),
              wp("Example University", homepage="https://www.example-university.edu/")]
    assert choose_primary(places).label is None
    assert choose_primary(places, ["https://www.example-university.edu/~me"]).label == "Example University"
    assert choose_primary([wp("Only Place")]).reason == "only"


@pytest.mark.parametrize("a,b,expected", [
    ("University of East Anglia, Norwich", "University of East Anglia", True),
    ("Federal Institute (BIBB), Bonn, Germany", "Federal Institute (BIBB)", True),
    ("Università degli Studi di Roma \"Tor Vergata\"", "universita degli studi di roma tor vergata", True),
    ("University of California, Berkeley", "University of California, Davis", False),
    ("DIW Berlin", "Norwegian University of Science and Technology", False),
    (None, "X", False),
])
def test_same_institution(a, b, expected):
    assert same_institution(a, b) is expected


# ---------------------------------------------------------------- repair: resolve one researcher

INDEX = repair.build_index([
    {"first_name": "Ingrid", "last_name": "Sandberg", "url": IDEAS_URL, "short_id": "psa901"},
    {"first_name": "Bjorn", "last_name": "Sandberg", "url": "https://ideas.repec.org/e/psa902.html",
     "short_id": "psa902"},
])


def fetch_fixture(name):
    def fetch(url):
        assert url == IDEAS_URL, url
        return {"status": 200, "url": url, "html": text(name)}
    return fetch


def person(affiliation, first="Ingrid Maria", rid=7):
    return {"id": rid, "first_name": first, "last_name": "Sandberg", "affiliation": affiliation}


def test_minority_share_is_replaced_by_the_main_workplace():
    row = repair.resolve(person("Example Institute for Economic Research (EIER)"),
                         ["https://example.org/ingrid"], INDEX, fetch_fixture("ideas_author_shares.html"))
    assert row["outcome"] == "change"
    assert row["confirmed_by"] == "affiliation"
    assert (row["before"], row["after"]) == ("Example Institute for Economic Research (EIER)", "Example University")
    assert [w["share"] for w in row["workplaces"]] == [10, 90]


def test_value_the_profile_does_not_list_is_kept():
    # Confirmed by homepage, but the stored value is not one of the profile's
    # workplaces: it came from elsewhere (or the person moved), not from the
    # import's first-workplace bug, so it stays.
    urls = ["https://sites.google.com/view/ingridsandberg/home"]
    row = repair.resolve(person("Old College"), urls, INDEX, fetch_fixture("ideas_author.html"))
    assert (row["outcome"], row["confirmed_by"], row["after"]) == ("kept_other_source", "homepage", "Old College")
    with pytest.raises(SystemExit):
        repair.main(["scan", "--state", "x", "--include-moved"])


def test_stale_profile_never_replaces_a_value_it_does_not_list():
    # Stored "MIT" (say, from the homepage); IDEAS still lists only an old employer at 90%.
    html = text("ideas_author_shares.html")
    row = repair.resolve(person("Massachusetts Institute of Technology"),
                         ["https://sites.google.com/view/ingridsandberg/home"], INDEX,
                         lambda url: {"status": 200, "url": url, "html": html})
    assert row["outcome"] == "kept_other_source"
    assert row["after"] == "Massachusetts Institute of Technology"


def test_tie_break_uses_own_pages_only():
    html = text("ideas_author_shares.html").replace("(10%)", "(50%)").replace("(90%)", "(50%)")
    fetch = lambda url: {"status": 200, "url": url, "html": html}  # noqa: E731
    stored = "Example Institute for Economic Research (EIER)"
    institute_profile = "https://www.example-institute.de/people/sandberg"
    university_home = "https://www.example-university.edu/~sandberg"
    # The institute profile is tracked but is not her homepage: it confirms nothing and breaks no tie.
    row = repair.resolve(person(stored), [institute_profile, university_home], INDEX, fetch,
                         own_pages=[university_home])
    assert (row["outcome"], row["reason"], row["after"]) == ("change", "homepage_domain", "Example University")


def test_profile_that_cannot_be_confirmed_changes_nothing():
    row = repair.resolve(person("Old College"), ["https://example.org/other"], INDEX,
                         fetch_fixture("ideas_author.html"))
    assert row["outcome"] == "unconfirmed"
    assert row["after"] == "Old College"


def test_main_workplace_already_stored_is_unchanged():
    row = repair.resolve(person("Example University, Bergen"), [], INDEX, fetch_fixture("ideas_author_shares.html"))
    assert row["outcome"] == "unchanged"


def test_unit_of_the_main_workplace_is_unchanged():
    # Stored "Department of Economics" is a unit of the 90% workplace
    # (Department / Faculty / Example University): already right, not swapped
    # for the parent's name.
    for stored in ("Department of Economics", "Faculty of Social Sciences, Example University"):
        row = repair.resolve(person(stored), ["https://sites.google.com/view/ingridsandberg/home"], INDEX,
                             fetch_fixture("ideas_author_shares.html"))
        assert (row["outcome"], row["after"]) == ("unchanged", stored), stored


def test_unit_name_with_another_parent_is_not_on_the_profile():
    # "Department of Economics, Other University" shares only the unit's name.
    row = repair.resolve(person("Department of Economics, Other University"),
                         ["https://sites.google.com/view/ingridsandberg/home"], INDEX,
                         fetch_fixture("ideas_author_shares.html"))
    assert row["outcome"] == "kept_other_source"


def test_no_profile_and_fetch_errors():
    other = {"id": 8, "first_name": "Zed", "last_name": "Nobody", "affiliation": "X"}
    assert repair.resolve(other, [], INDEX, fetch_fixture("ideas_author.html"))["outcome"] == "no_profile"
    row = repair.resolve(person("X"), [], INDEX, lambda url: {"status": 503, "url": url, "html": ""})
    assert row["outcome"] == "fetch_error"


def test_middle_names_still_find_the_profile():
    assert [e["short_id"] for e in repair.name_candidates(person("X"), INDEX)] == ["psa901"]


def test_tie_keeps_the_stored_value(tmp_path):
    html = text("ideas_author_shares.html").replace("(10%)", "(50%)").replace("(90%)", "(50%)")
    row = repair.resolve(person("Example University"), [], INDEX,
                         lambda url: {"status": 200, "url": url, "html": html})
    # Stored value is one of the tied workplaces: confirmed, but not changed.
    assert (row["outcome"], row["after"]) == ("tie", "Example University")


# ---------------------------------------------------------------- repair: apply / undo

class FakeCursor:
    def __init__(self, db):
        self.db, self.row = db, None

    def execute(self, sql, params):
        rid = params[-1]
        if sql.startswith("SELECT"):
            self.row = ({"affiliation": self.db[rid], "institution_id": self.db.institutions.get(rid)}
                        if rid in self.db else None)
        else:
            assert sql.startswith("UPDATE researchers SET affiliation = %s, institution_id = %s")
            self.db.pending[rid] = params[:2]

    def fetchone(self):
        return self.row

    def close(self):
        pass


class FakeDB(dict):
    def __init__(self, *a):
        super().__init__(*a)
        self.pending, self.institutions = {}, {}

    def cursor(self, **_):
        return FakeCursor(self)

    def commit(self):
        for rid, (affiliation, institution_id) in self.pending.items():
            self[rid], self.institutions[rid] = affiliation, institution_id
        self.pending.clear()

    def rollback(self):
        self.pending.clear()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def fake_db(monkeypatch):
    db = FakeDB({1: "DIW Berlin", 2: "Moved Away", 3: "Same"})
    db.institutions[1] = 100
    import backend.database.connection as connection
    monkeypatch.setattr(connection, "get_connection", lambda: db)
    ids = {"DIW Berlin": 100, "NTNU": 200}
    monkeypatch.setattr(repair, "cursor_institution_id", lambda cursor, name: ids.get(name))
    monkeypatch.setattr(repair, "homepage_affiliation_ids", lambda ids: set())
    return db


def write_state(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_apply_writes_backup_first_and_skips_drift(tmp_path, fake_db):
    state = tmp_path / "scan.jsonl"
    write_state(state, [
        {"id": 1, "before": "DIW Berlin", "after": "NTNU", "outcome": "change"},
        {"id": 2, "before": "Old value", "after": "New", "outcome": "change"},   # changed since scan
        {"id": 3, "before": "Same", "after": "Same", "outcome": "unchanged"},
    ])
    backup = tmp_path / "backup.jsonl"
    assert repair.main(["apply", "--state", str(state), "--apply", "--backup", str(backup)]) == 0
    assert fake_db == {1: "NTNU", 2: "Moved Away", 3: "Same"}
    assert fake_db.institutions == {1: 200}
    lines = [json.loads(x) for x in backup.read_text().splitlines()]
    assert [(r["id"], r["before"], r["after"]) for r in lines] == [(1, "DIW Berlin", "NTNU")]
    assert (lines[0]["institution_id_before"], lines[0]["institution_id_after"]) == (100, 200)
    # An existing backup is never overwritten.
    with pytest.raises(FileExistsError):
        repair.main(["apply", "--state", str(state), "--apply", "--backup", str(backup)])
    assert repair.main(["undo", "--backup", str(backup), "--apply"]) == 0
    assert (fake_db[1], fake_db.institutions[1]) == ("DIW Berlin", 100)


def test_apply_requires_a_backup(tmp_path, fake_db):
    state = tmp_path / "scan.jsonl"
    write_state(state, [{"id": 1, "before": "DIW Berlin", "after": "NTNU", "outcome": "change"}])
    assert repair.main(["apply", "--state", str(state), "--apply"]) == 2
    assert fake_db[1] == "DIW Berlin"


def test_apply_dry_run_writes_nothing(tmp_path, monkeypatch, fake_db, capsys):
    import backend.database as database
    monkeypatch.setattr(database, "fetch_all",
                        lambda sql, ids: [{"id": i, "affiliation": fake_db[i]} for i in ids])
    state = tmp_path / "scan.jsonl"
    write_state(state, [{"id": 1, "before": "DIW Berlin", "after": "NTNU", "outcome": "change"}])
    assert repair.main(["apply", "--state", str(state)]) == 0
    assert fake_db[1] == "DIW Berlin"
    assert "would change: [1] DIW Berlin -> NTNU" in capsys.readouterr().out


# ---------------------------------------------------------------- import scripts

RDF_TWO_WORKPLACES = """Template-Type: ReDIF-Person 1.0
Name-First: Ingrid
Name-Last: Sandberg
Workplace-Name: Example Institute for Economic Research (EIER)
Workplace-Homepage: http://www.example-institute.de/
Workplace-Name: Example University
Workplace-Homepage: https://www.example-university.edu/econ/
Homepage: {homepage}
Last-Login-Date: 2026-01-01
Handle: REPEC:per:2020-01-01:ingrid_sandberg
"""


def test_match_repec_takes_the_homepage_workplace_not_the_first(tmp_path):
    from scripts.match_repec import parse_rdf_file
    rdf = tmp_path / "psa901.rdf"
    rdf.write_text(RDF_TWO_WORKPLACES.format(homepage="https://www.example-university.edu/~sandberg"))
    assert parse_rdf_file(str(rdf))["workplace"] == "Example University"
    rdf.write_text(RDF_TWO_WORKPLACES.format(homepage="https://sites.google.com/view/sandberg"))
    assert parse_rdf_file(str(rdf))["workplace"] == ""


def test_import_repec_urls_takes_the_homepage_workplace_not_the_first(tmp_path):
    from scripts.import_repec_urls import parse_rdf
    rdf = tmp_path / "psa901.rdf"
    rdf.write_text(RDF_TWO_WORKPLACES.format(homepage="https://www.example-university.edu/~sandberg"))
    assert parse_rdf(str(rdf))["workplace"] == "Example University"
    rdf.write_text(RDF_TWO_WORKPLACES.format(homepage="https://sites.google.com/view/sandberg"))
    assert parse_rdf(str(rdf))["workplace"] is None


def test_openalex_backfill_skips_several_current_institutions(monkeypatch):
    from scripts import backfill_affiliations as backfill

    class Response:
        status_code = 200

        def __init__(self, data):
            self.data = data

        def raise_for_status(self):
            pass

        def json(self):
            return self.data

    def answer(data):
        monkeypatch.setattr(backfill, "_get_with_retry", lambda *a, **k: Response(data))

    monkeypatch.setattr(backfill, "_get_session", lambda: None)
    answer({"last_known_institutions": [{"display_name": "NTNU"}, {"display_name": "MIT"}]})
    assert backfill.fetch_author_affiliation("A1") is None
    answer({"last_known_institutions": [{"display_name": "NTNU"}]})
    assert backfill.fetch_author_affiliation("A1") == "NTNU"


def test_apply_leaves_homepage_affiliations_alone(tmp_path, fake_db, monkeypatch):
    # Researcher 1's homepage states "DIW Berlin": RePEc's NTNU does not replace it.
    monkeypatch.setattr(repair, "homepage_affiliation_ids", lambda ids: {1} & set(ids))
    state = tmp_path / "scan.jsonl"
    write_state(state, [{"id": 1, "before": "DIW Berlin", "after": "NTNU", "outcome": "change"}])
    backup = tmp_path / "backup.jsonl"
    assert repair.main(["apply", "--state", str(state), "--apply", "--backup", str(backup)]) == 0
    assert fake_db[1] == "DIW Berlin"
    assert backup.read_text() == ""
