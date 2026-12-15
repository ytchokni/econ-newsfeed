"""Institution names: variants of one institution share a key; distinct ones never do."""
import pytest

from backend.database.institutions import institution_filter, institution_id_for
from backend.institutions import CURATED, canonical_institution, institution_key, split_institution_list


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
    (["University of California, Berkeley, Department of Economics, Berkeley, CA 94720, USA",
      "University of California, Berkeley"], "University of California, Berkeley"),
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
    # A city or country after a generic name is part of the institution.
    ("Indian Institute of Management, Ahmedabad, India", "Indian Institute of Management, Bangalore, India"),
    ("Indian Institute of Technology, Delhi, India", "Indian Institute of Technology, Bombay, India"),
    ("IIT Delhi", "IIT Bombay"),
    ("Federal Reserve Bank, Dallas, TX", "Federal Reserve Bank"),
    ("Federal Reserve Bank, Dallas, TX", "Federal Reserve Bank, Boston, MA"),
    ("Columbia University, Columbia, SC", "Columbia University, New York, NY"),
    ("Columbia University, Columbia, SC", "Columbia University"),
    ("Ministry of Finance, Germany", "Ministry of Finance, Italy"),
    ("Ministry of Finance, Germany", "Ministry of Finance"),
    ("University of Economics, Bratislava", "University of Economics, Katowice"),
    ("Central Bank, Ireland", "Central Bank"),
    ("Central Bank, Ireland", "Central Bank, UK"),
    ("Universidad Católica, Chile", "Universidad Católica"),
    ("Universidad Católica, Chile", "Universidad Católica, Argentina"),
    ("Universidad de los Andes (UANDES)", "Universidad de los Andes (UNIANDES)"),
    # ORCID order ("Name, Country, City"): the city of a generic head is its campus.
    ("University of California, USA, Berkeley", "University of California, USA, Los Angeles"),
    ("Indian Institute of Technology, India, Delhi", "Indian Institute of Technology, India, Bombay"),
    ("Indian Institute of Management, India, Ahmedabad", "Indian Institute of Management, India, Bangalore"),
    ("Federal Reserve Bank, USA, Dallas", "Federal Reserve Bank, USA, Boston"),
    ("Federal Reserve Bank, USA, Dallas", "Federal Reserve Bank"),
    ("IIT, India, Delhi", "IIT, India, Bombay"),
    ("Indian Institute of Technology (IIT), India, Delhi", "Indian Institute of Technology (IIT), India, Bombay"),
    ("University of California (UC), USA, Berkeley", "University of California (UC), USA, Davis"),
    ("UC, USA, Davis", "UC, USA, Irvine"),
    ("Federal Reserve, USA, Dallas", "Federal Reserve, USA, Boston"),
    ("Federal Reserve System, USA, Dallas", "Federal Reserve System, USA, Boston"),
    # Names in other scripts keep their letters in the key.
    ("京都情報大学院大学, Japan, Kyoto", "芝浦工業大学, Japan, Saitama"),
    ("Самарский университет, Russia, Samara", "Высшая школа экономики, Russia, Moscow"),
    ("National University of Singapore, N.1 Institute for Health, Singapore", "National University of Singapore"),
])
def test_distinct_institutions_stay_apart(a, b):
    assert key(a) != key(b)


@pytest.mark.parametrize("raw,expected", [
    ("Department of Economics, Harvard University", "Harvard University"),
    # Only trailing states/countries go; a city stays and the country is kept.
    ("Harvard University, Boston, MA, USA", "Harvard University, Boston (USA)"),
    ("Federal Reserve Bank, Dallas, TX", "Federal Reserve Bank, Dallas"),
    ("Ministry of Finance, Germany", "Ministry of Finance (Germany)"),
    ("University of Essex, Department of Government, United Kingdom, Colchester", "University of Essex, Colchester (UK)"),
    ("Université Cote d'Azur, france, nice", "Université Cote d'Azur, Nice (France)"),
    ("University of California, USA, Berkeley", "University of California, Berkeley"),
    ("Indian Institute of Technology, India, Delhi", "Indian Institute of Technology, Delhi (India)"),
    ("Federal Reserve Bank, USA, Dallas", "Federal Reserve Bank, Dallas (USA)"),
    ("IIT, India, Delhi", "IIT, Delhi (India)"),
    # The city is kept for any uncurated name (a few needless splits, no list to maintain).
    ("Complexity Science Hub Vienna, Austria, Linz", "Complexity Science Hub Vienna, Linz (Austria)"),
    ("LMU, Germany, München", "LMU Munich"),
    # ... unless the rest is a curated name.
    ("Oxford University, UK, Oxford", "University of Oxford"),
    ("International Monetary Fund (IMF), United Kingdom, Cambridge", "International Monetary Fund (IMF)"),
    ("Dipartimento di Scienze Statistiche, Università degli Studi di Padova, Italy",
     "Università degli Studi di Padova (Italy)"),
    # The city is kept even when the name contains it ("Columbia University, Columbia, SC").
    ("Dipartimento di Scienze Statistiche, Università degli Studi di Padova, Padova, Italy",
     "Università degli Studi di Padova, Padova (Italy)"),
    ("Columbia University, School of Social Work, New York, NY", "Columbia University"),
    ("Columbia University, Columbia, SC", "Columbia University, Columbia"),
    ("Department of Economics, University of Massachusetts, Amherst, MA", "University of Massachusetts, Amherst"),
    ("Universidad de los Andes, Facultad de Ingeniería, Chile", "Universidad de los Andes (Chile)"),
    ("Universidad de los Andes (UANDES)", "Universidad de los Andes (UANDES)"),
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
    # A bracketed country is not an acronym, even in capitals.
    assert institution_key("Universidad de los Andes (Colombia)") != institution_key("Universidad de los Andes")
    assert institution_key("Central Bank (UK)") != institution_key("Central Bank")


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
    assert "r.institution_id IN (SELECT id FROM institutions WHERE ((name = %s OR name_key = %s)" in sql
    assert "NOT EXISTS (SELECT 1 FROM institutions x WHERE (x.name = %s OR x.name_key = %s)) AND name LIKE %s" in sql
    assert "r.institution_id IS NULL AND (r.affiliation LIKE %s)" in sql
    exact = ["German Institute for Economic Research", "diw berlin"]
    assert params == [*exact, *exact, "%German Institute for Economic Research%",
                      "%German Institute for Economic Research%"]
    assert sql.count("%s") == len(params)
    assert institution_filter([" ", ""]) == ("TRUE", [])


def test_old_unescaped_link_is_tried_as_one_name_first():
    values = split_institution_list("University of California, Berkeley")
    assert list(values) == ["University of California", "Berkeley"]
    assert values.whole == "University of California, Berkeley"
    sql, params = institution_filter(values)
    assert sql.startswith("((EXISTS (SELECT 1 FROM institutions WHERE (name = %s OR name_key = %s))")
    assert params[:2] == ["University of California, Berkeley", "university of california berkeley"]
    assert sql.count("%s") == len(params)
    assert split_institution_list("University of California\\, Berkeley").whole is None
    assert split_institution_list("DIW Berlin").whole is None
    assert split_institution_list("Harvard University,DIW Berlin").whole is None  # new-style list


@pytest.mark.parametrize("raw,expected", [
    # A one-word curated alias with a contradicting country is another place.
    ("LMU, USA, Los Angeles", "LMU, Los Angeles (USA)"),     # Loyola Marymount
    ("LMU, CA 90045", "LMU (USA)"),                           # a state code with a ZIP is the USA
    ("LMU, California", "LMU (USA)"),
    ("LMU, TX", "LMU (USA)"),                                 # TX is no country code
    ("BSE, Mumbai, IN", "BSE, Mumbai"),                       # IN is India, not Indiana
    ("BSE, India, Mumbai", "BSE, Mumbai (India)"),            # Bombay Stock Exchange
    ("BSE, India", "BSE (India)"),
    ("UCL, Belgium", "UCL (Belgium)"),                        # UCLouvain
    # A matching country, or an international body, keeps the curated name.
    ("LMU, Germany, München", "LMU Munich"),
    ("LMU, Deutschland", "LMU Munich"),
    ("BSE, Spain", "Barcelona School of Economics (BSE)"),
    ("UCL, United Kingdom", "University College London (UCL)"),
    ("MIT, MA", "Massachusetts Institute of Technology (MIT)"),
    ("IMF, USA", "International Monetary Fund (IMF)"),
    ("LMU", "LMU Munich"),
    # Full names are not guarded: they are not ambiguous.
    ("London School of Economics, USA", "London School of Economics (LSE)"),
])
def test_acronym_alias_with_contradicting_country(raw, expected):
    assert name(raw) == expected


def test_every_one_word_alias_has_a_country():
    from backend.institutions import CURATED_COUNTRY
    for canonical, aliases in CURATED.items():
        if any(" " not in institution_key(a) for a in (canonical, *aliases)):
            assert canonical in CURATED_COUNTRY, canonical


@pytest.mark.parametrize("raw,expected", [
    # A bare state code that is also an ISO country code (DE Germany/Delaware,
    # IN India/Indiana, CA Canada/California, MA Morocco/Massachusetts) says
    # nothing about the country, so the curated name stands.
    ("IZA, DE", "IZA Institute of Labor Economics"),
    ("IZA, 53113 Bonn, DE", "IZA Institute of Labor Economics"),
    ("DIW, DE", "DIW Berlin"),
    ("LMU, DE", "LMU Munich"),
    ("ifo, DE", "ifo Institute"),
    ("ZEW, DE", "ZEW Mannheim"),
    ("LMU, CA", "LMU Munich"),
    ("MIT, MA", "Massachusetts Institute of Technology (MIT)"),
])
def test_iso_country_code_is_not_a_us_state(raw, expected):
    assert name(raw) == expected
