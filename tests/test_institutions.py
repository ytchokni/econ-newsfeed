"""Institution names: variants of one institution share a key; distinct ones never do."""
import pytest

from backend.database.institutions import institution_filter, institution_id_for
from backend.institutions import CURATED, canonical_institution, institution_key


def key(raw):
    return canonical_institution(raw)[1]


def name(raw):
    return canonical_institution(raw)[0]


@pytest.mark.parametrize("variants,expected", [
    (["DIW", "DIW Berlin", "German Institute for Economic Research",
      "DIW Berlin (Deutsches Institut für Wirtschaftsforschung)",
      "German Institute for Economic Research (DIW Berlin)",
      "Deutsches Institut für Wirtschaftsforschung", "diw berlin"], "DIW Berlin"),
    (["Universität Zürich", "University of Zurich", "UZH"], "University of Zurich"),
    (["Federal Reserve Board (Board of Governors of the Federal Reserve System)",
      "Federal Reserve Board of Governors", "Board of Governors of the Federal Reserve System"],
     "Federal Reserve Board"),
    (["University of California-Berkeley", "University of California, Berkeley",
      "University of California at Berkeley, Department of Economics, United States, Berkeley, CA",
      "UC Berkeley"], "University of California, Berkeley"),
    (["National Bureau of Economic Research (NBER)", "National Bureau of Economic Research", "NBER"],
     "National Bureau of Economic Research (NBER)"),
    (["ifo Institut - Leibniz-Institut für Wirtschaftsforschung an der Universität München e.V.",
      "Ifo Institute for Economic Research"], "ifo Institute"),
    (["Oxford University", "University of Oxford", "Oxford University, UK, Oxford"], "University of Oxford"),
    (["IZA", "IZA - Institute of Labor Economics", "Institute of Labor Economics"],
     "IZA Institute of Labor Economics"),
])
def test_variants_share_one_institution(variants, expected):
    results = {canonical_institution(v) for v in variants}
    assert len(results) == 1, results
    assert results.pop()[0] == expected


@pytest.mark.parametrize("a,b", [
    ("University of York", "York University"),
    ("Universidad de los Andes (Colombia)", "Universidad de los Andes (Chile)"),
    ("University of California, Berkeley", "University of California, San Diego"),
    ("University of California, Berkeley", "University of California"),
    ("Federal Reserve Board", "Federal Reserve Bank of New York"),
    ("Federal Reserve Bank of New York", "Federal Reserve Bank of Boston"),
    ("Federal Reserve", "Federal Reserve Board"),
    ("Kiel University", "Kiel Institute for the World Economy"),
    ("Centre for Economic Policy Research (CEPR)", "Center for Economic and Policy Research"),
    ("University of Massachusetts, Amherst", "University of Massachusetts, Boston"),
    ("Queen's University Belfast", "Queen's University"),
    ("New York University", "University of New York"),
    ("Monash University, Melbourne", "University of Melbourne"),
])
def test_distinct_institutions_stay_apart(a, b):
    assert key(a) != key(b)


@pytest.mark.parametrize("raw,expected", [
    ("Department of Economics, Harvard University, Boston, MA, USA", "Harvard University"),
    ("Harvard University, Boston, MA, USA", "Harvard University"),
    ("Dipartimento di Scienze Statistiche, Università degli Studi di Padova, Padova, Italy",
     "Università degli Studi di Padova"),
    ("Columbia University, School of Social Work, New York, NY", "Columbia University"),
    ("Department of Economics, University of Massachusetts, Amherst, MA", "University of Massachusetts, Amherst"),
    ("Universidad de los Andes, Chile, Facultad de Ingeniería", "Universidad de los Andes (Chile)"),
    ("The University of Melbourne", "University of Melbourne"),
    # A tail that is not a known place or department is kept: it may be a campus.
    ("Monash University, Melbourne", "Monash University, Melbourne"),
    ('Università degli Studi di Roma "Tor Vergata"', 'Università degli Studi di Roma "Tor Vergata"'),
])
def test_departments_and_places_are_dropped(raw, expected):
    assert name(raw) == expected


def test_automatic_key_rules():
    assert institution_key("University of Wisconsin-Madison") == institution_key("University of Wisconsin–Madison")
    assert institution_key("Frankfurt School of Finance & Management") == \
        institution_key("Frankfurt School of Finance and Management")
    assert institution_key("University of Illinois at Chicago") == institution_key("University of Illinois Chicago")
    assert institution_key("International Food Policy Research Institute (IFPRI)") == \
        institution_key("International Food Policy Research Institute")
    # A bracketed country is not an acronym.
    assert institution_key("Universidad de los Andes (Colombia)") != institution_key("Universidad de los Andes")


def test_empty_and_blank():
    assert canonical_institution(None) is None
    assert canonical_institution("  ") is None
    assert canonical_institution(" , ") is None


def test_curated_aliases_do_not_collide():
    # _curated_index raises at import on a collision; check every alias resolves to its own entry.
    for canonical, aliases in CURATED.items():
        for alias in aliases:
            assert canonical_institution(alias)[0] == canonical, alias


def test_institution_id_for_reuses_existing_row():
    calls = []

    def fetch(sql, params):
        calls.append(("select", params))
        return {"id": 7}

    def execute(sql, params):  # pragma: no cover - must not run
        raise AssertionError("no insert expected")

    assert institution_id_for("German Institute for Economic Research", fetch_one_fn=fetch, execute_fn=execute) == 7
    assert calls == [("select", ("diw berlin",))]


def test_institution_id_for_creates_missing_row():
    rows = iter([None, (12,)])
    inserts = []

    def execute(sql, params):
        inserts.append(params)
        return 12

    result = institution_id_for("DIW", fetch_one_fn=lambda sql, params: next(rows), execute_fn=execute)
    assert result == 12
    assert inserts == [("DIW Berlin", "diw berlin", True)]
    assert institution_id_for(None, fetch_one_fn=None, execute_fn=None) is None


def test_institution_filter_matches_name_key_and_unresolved_rows():
    sql, params = institution_filter(["German Institute for Economic Research"])
    assert "r.institution_id IN (SELECT id FROM institutions WHERE name IN (%s) OR name_key IN (%s))" in sql
    assert "r.institution_id IS NULL AND (r.affiliation LIKE %s)" in sql
    assert params == ["German Institute for Economic Research", "diw berlin",
                      "%German Institute for Economic Research%"]
    assert institution_filter([" ", ""]) == ("TRUE", [])
