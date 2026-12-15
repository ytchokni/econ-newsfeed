"""One name per institution: "DIW", "DIW Berlin (Deutsches Institut für
Wirtschaftsforschung)" and "German Institute for Economic Research" all show
and filter as "DIW Berlin".

Researchers' ``affiliation`` strings come from RePEc (often in the local
language: "Universität Zürich"), OpenAlex ("University of Zurich") and ORCID
free text ("Department of Economics, Harvard University, Boston, MA, USA").
:func:`canonical_institution` maps one to a display name and a match key; the
database keeps one ``institutions`` row per key (``backend/database/institutions.py``).

The rules are conservative, because merging two institutions is worse than
showing one twice:

* Automatic: case, accents, punctuation and dashes, a leading "The", "&" for
  "and", "at" ("University of Illinois at Urbana-Champaign"), and a trailing
  acronym in brackets ("(NBER)"; "(Chile)" is not an acronym and stays).
* A department in front of the institution is dropped, and so are trailing
  departments, US states, postcodes and countries, but only up to the first
  segment that is none of these: a city may be a campus ("University of
  California, Berkeley", "Federal Reserve Bank, Dallas, TX" -> "Federal
  Reserve Bank, Dallas"). A dropped country is kept in brackets
  ("Ministry of Finance, Germany" -> "Ministry of Finance (Germany)") unless
  the rest is a curated name. Splitting "Harvard University, USA" from
  "Harvard University" is the accepted cost.
* Word order never changes: "University of York" and "York University"
  (Toronto) are different places. Only the curated :data:`CURATED` list joins
  names across word order or languages ("Universität Mannheim" = "University
  of Mannheim").
"""
from __future__ import annotations

import re
import unicodedata

from backend.config import fix_encoding

# ---------------------------------------------------------------------------
# Curated names: canonical display name -> other names it goes by. Matching is
# on the whole key (see institution_key), never a substring, so a bare acronym
# such as "IZA" only matches an affiliation that is exactly "IZA".
# ---------------------------------------------------------------------------

CURATED: dict[str, tuple[str, ...]] = {
    # German research institutes
    "DIW Berlin": (
        "DIW", "DIW Berlin", "German Institute for Economic Research",
        "Deutsches Institut für Wirtschaftsforschung", "Deutsches Institut für Wirtschaftsforschung Berlin",
        "DIW Berlin (Deutsches Institut für Wirtschaftsforschung)",
        "DIW Berlin - Deutsches Institut für Wirtschaftsforschung",
        "DIW Berlin – German Institute for Economic Research",
        "German Institute for Economic Research (DIW Berlin)",
    ),
    "ifo Institute": (
        "ifo", "ifo Institut", "Ifo Institute for Economic Research", "ifo Institute Munich",
        "ifo Institut - Leibniz-Institut für Wirtschaftsforschung an der Universität München e.V.",
        "ifo Institut - Leibniz-Institut für Wirtschaftsforschung an der Universität München",
        "Leibniz Institute for Economic Research at the University of Munich",
        "ifo Institute - Leibniz Institute for Economic Research at the University of Munich",
    ),
    "CESifo": ("CESifo", "CESifo Group", "CESifo Network", "CESifo Group Munich"),
    "IZA Institute of Labor Economics": (
        "IZA", "IZA Bonn", "IZA - Institute of Labor Economics", "IZA Institute of Labor Economics",
        "Institute of Labor Economics", "Institute for the Study of Labor",
        "Forschungsinstitut zur Zukunft der Arbeit",
    ),
    "ZEW Mannheim": (
        "ZEW", "ZEW Mannheim", "Leibniz-Zentrum für Europäische Wirtschaftsforschung",
        "Zentrum für Europäische Wirtschaftsforschung", "ZEW - Leibniz Centre for European Economic Research",
        "Leibniz Centre for European Economic Research", "Centre for European Economic Research",
        "ZEW – Leibniz Centre for European Economic Research",
    ),
    "Kiel Institute for the World Economy (IfW Kiel)": (
        "IfW", "IfW Kiel", "Kiel Institute", "Kiel Institute for the World Economy", "Institut für Weltwirtschaft",
        "Institut für Weltwirtschaft an der Universität Kiel",
        "Kiel Institut für Weltwirtschaft",
        "Kiel Institut für Weltwirtschaft - Leibniz Zentrum zur Erforschung globaler ökonomischer Herausforderungen",
    ),
    "Halle Institute for Economic Research (IWH)": (
        "IWH", "Halle Institute for Economic Research", "Leibniz-Institut für Wirtschaftsforschung Halle",
        "Leibniz Institute for Economic Research Halle", "Institut für Wirtschaftsforschung Halle",
    ),
    "RWI – Leibniz Institute for Economic Research": (
        "RWI", "RWI Essen", "RWI - Leibniz-Institut für Wirtschaftsforschung", "RWI Leibniz Institute for Economic Research",
        "Rheinisch-Westfälisches Institut für Wirtschaftsforschung",
    ),
    "WZB Berlin Social Science Center": (
        "WZB", "WZB Berlin", "Berlin Social Science Center", "WZB Berlin Social Science Center",
        "Wissenschaftszentrum Berlin für Sozialforschung",
    ),
    "Deutsche Bundesbank": ("Bundesbank", "Deutsche Bundesbank", "German Central Bank"),
    # International organisations and central banks
    "National Bureau of Economic Research (NBER)": ("NBER", "National Bureau of Economic Research"),
    "Centre for Economic Policy Research (CEPR)": (
        "CEPR", "Centre for Economic Policy Research",
    ),
    "International Monetary Fund (IMF)": ("IMF", "International Monetary Fund"),
    "World Bank": ("World Bank", "World Bank Group", "The World Bank", "The World Bank Group"),
    "European Central Bank": ("ECB", "European Central Bank"),
    "Bank for International Settlements (BIS)": ("BIS", "Bank for International Settlements"),
    "OECD": (
        "OECD", "OCDE", "Organisation for Economic Co-operation and Development",
        "Organization for Economic Cooperation and Development",
        "Organisation for Economic Cooperation and Development",
        "Organisation de Coopération et de Développement Économiques",
    ),
    "Federal Reserve Board": (
        "Federal Reserve Board", "Federal Reserve Board of Governors", "FRB",
        "Board of Governors of the Federal Reserve System", "Board of Governors of the Federal Reserve",
        "Federal Reserve Board (Board of Governors of the Federal Reserve System)",
        "Federal Reserve System Board of Governors",
    ),
    "Federal Reserve Bank of New York": ("New York Fed", "FRBNY", "Federal Reserve Bank of New York"),
    "Federal Reserve Bank of St. Louis": (
        "St. Louis Fed", "Federal Reserve Bank of St. Louis", "Federal Reserve Bank of Saint Louis",
    ),
    "Bank of England": ("Bank of England", "BoE"),
    "Banca d'Italia": ("Banca d'Italia", "Bank of Italy"),
    "Banco de España": ("Banco de España", "Bank of Spain"),
    "Banque de France": ("Banque de France", "Bank of France"),
    # Universities and schools
    "London School of Economics (LSE)": (
        "LSE", "London School of Economics", "London School of Economics and Political Science",
    ),
    "University College London (UCL)": ("UCL", "University College London"),
    "Massachusetts Institute of Technology (MIT)": ("MIT", "Massachusetts Institute of Technology"),
    "New York University (NYU)": ("NYU", "New York University"),
    "University of Oxford": ("University of Oxford", "Oxford University"),
    "University of Cambridge": ("University of Cambridge", "Cambridge University"),
    "Imperial College London": ("Imperial College London", "Imperial College"),
    "University of California, Berkeley": (
        "UC Berkeley", "University of California Berkeley", "University of California-Berkeley",
    ),
    "University of California, Los Angeles (UCLA)": (
        "UCLA", "University of California Los Angeles", "UC Los Angeles",
    ),
    "University of California, San Diego (UCSD)": ("UCSD", "UC San Diego", "University of California San Diego"),
    "University of California, Santa Barbara (UCSB)": (
        "UCSB", "UC Santa Barbara", "University of California Santa Barbara",
    ),
    "University of California, Davis": ("UC Davis", "University of California Davis"),
    "University of California, Irvine": ("UC Irvine", "University of California Irvine"),
    "University of California, Santa Cruz": ("UC Santa Cruz", "University of California Santa Cruz"),
    "University of California, Riverside": ("UC Riverside", "University of California Riverside"),
    "University of Illinois Urbana-Champaign": (
        "UIUC", "University of Illinois Urbana-Champaign", "University of Illinois at Urbana Champaign",
    ),
    "University of Wisconsin–Madison": ("UW Madison", "University of Wisconsin Madison"),
    "University of Michigan": ("University of Michigan", "University of Michigan Ann Arbor"),
    "University of Pennsylvania": ("UPenn", "University of Pennsylvania"),
    "Toulouse School of Economics (TSE)": ("TSE", "Toulouse School of Economics"),
    "Paris School of Economics (PSE)": ("PSE", "Paris School of Economics"),
    "Sciences Po": ("Sciences Po", "Sciences Po Paris", "Institut d'Études Politiques de Paris"),
    "European University Institute": ("EUI", "European University Institute"),
    "Barcelona School of Economics (BSE)": (
        "BSE", "Barcelona School of Economics", "Barcelona GSE", "Barcelona Graduate School of Economics",
    ),
    "CEMFI": ("CEMFI", "Centro de Estudios Monetarios y Financieros"),
    "Institute for Fiscal Studies (IFS)": ("IFS", "Institute for Fiscal Studies"),
    "ETH Zurich": (
        "ETH Zurich", "ETH Zürich", "ETHZ", "Eidgenössische Technische Hochschule Zürich",
        "Swiss Federal Institute of Technology Zurich",
    ),
    "University of Zurich": ("University of Zurich", "Universität Zürich", "UZH"),
    "University of Mannheim": ("University of Mannheim", "Universität Mannheim"),
    "University of Bonn": (
        "University of Bonn", "Universität Bonn", "Rheinische Friedrich-Wilhelms-Universität Bonn",
    ),
    "LMU Munich": (
        "LMU Munich", "LMU München", "LMU", "Ludwig-Maximilians-Universität München",
        "Ludwig Maximilian University of Munich", "University of Munich",
    ),
    "Technical University of Munich": ("Technical University of Munich", "Technische Universität München", "TUM"),
    "Goethe University Frankfurt": (
        "Goethe University Frankfurt", "Goethe Universität Frankfurt am Main", "Goethe University Frankfurt am Main",
        "Goethe-Universität Frankfurt", "Johann Wolfgang Goethe-Universität Frankfurt am Main",
        "Goethe University",
    ),
    "Humboldt University of Berlin": (
        "Humboldt University of Berlin", "Humboldt-Universität zu Berlin", "Humboldt-Universität Berlin",
        "Humboldt University Berlin",
    ),
    "Free University of Berlin": ("Free University of Berlin", "Freie Universität Berlin", "FU Berlin"),
    "Technical University of Berlin": ("Technical University of Berlin", "Technische Universität Berlin", "TU Berlin"),
    "University of Cologne": ("University of Cologne", "Universität zu Köln"),
    "University of Hamburg": ("University of Hamburg", "Universität Hamburg"),
    "Kiel University": ("Kiel University", "Christian-Albrechts-Universität Kiel", "Christian-Albrechts-Universität zu Kiel"),
    "University of Vienna": ("University of Vienna", "Universität Wien"),
    "Vienna University of Economics and Business (WU)": (
        "Vienna University of Economics and Business", "WU Wirtschaftsuniversität Wien", "Wirtschaftsuniversität Wien",
        "WU Vienna",
    ),
    "TU Wien": ("TU Wien", "Technische Universität Wien", "Vienna University of Technology"),
    "Tilburg University": ("Tilburg University", "Universiteit van Tilburg"),
    "University of Amsterdam": ("University of Amsterdam", "Universiteit van Amsterdam"),
    "Vrije Universiteit Amsterdam": ("Vrije Universiteit Amsterdam", "VU Amsterdam", "VU University Amsterdam"),
    "Erasmus University Rotterdam": ("Erasmus University Rotterdam", "Erasmus Universiteit Rotterdam"),
    "Utrecht University": ("Utrecht University", "Universiteit Utrecht"),
    "University of Groningen": ("University of Groningen", "Rijksuniversiteit Groningen"),
    "University of Copenhagen": ("University of Copenhagen", "Københavns Universitet"),
    "Aarhus University": ("Aarhus University", "Aarhus Universitet"),
    "Stockholm University": ("Stockholm University", "Stockholms Universitet"),
    "University of Oslo": ("University of Oslo", "Universitetet i Oslo"),
    "NHH Norwegian School of Economics": (
        "NHH", "Norwegian School of Economics", "Norges Handelshøyskole", "NHH Norwegian School of Economics",
    ),
    "Pompeu Fabra University": ("Pompeu Fabra University", "Universitat Pompeu Fabra", "UPF"),
    "Bocconi University": ("Bocconi University", "Università Commerciale Luigi Bocconi", "Università Bocconi"),
    "University of Bologna": ("University of Bologna", "Alma Mater Studiorum - Università di Bologna", "Università di Bologna"),
    "KU Leuven": ("KU Leuven", "Katholieke Universiteit Leuven"),
}

# Country of each curated institution that a one-word alias ("LMU", "BSE")
# can match. Such an acronym means another place when the affiliation names a
# different country ("LMU, USA, Los Angeles" is Loyola Marymount, "BSE, India"
# the Bombay Stock Exchange), so the match is then ignored. "*": international.
CURATED_COUNTRY: dict[str, str] = {
    "DIW Berlin": "germany", "ifo Institute": "germany", "CESifo": "germany",
    "IZA Institute of Labor Economics": "germany", "ZEW Mannheim": "germany",
    "Kiel Institute for the World Economy (IfW Kiel)": "germany",
    "Halle Institute for Economic Research (IWH)": "germany",
    "RWI – Leibniz Institute for Economic Research": "germany", "WZB Berlin Social Science Center": "germany",
    "Deutsche Bundesbank": "germany", "LMU Munich": "germany", "Technical University of Munich": "germany",
    "National Bureau of Economic Research (NBER)": "usa", "Federal Reserve Board": "usa",
    "Federal Reserve Bank of New York": "usa", "Massachusetts Institute of Technology (MIT)": "usa",
    "New York University (NYU)": "usa", "University of California, Los Angeles (UCLA)": "usa",
    "University of California, San Diego (UCSD)": "usa", "University of California, Santa Barbara (UCSB)": "usa",
    "University of Illinois Urbana-Champaign": "usa", "University of Pennsylvania": "usa",
    "Centre for Economic Policy Research (CEPR)": "uk", "Bank of England": "uk",
    "London School of Economics (LSE)": "uk", "University College London (UCL)": "uk",
    "Institute for Fiscal Studies (IFS)": "uk",
    "Toulouse School of Economics (TSE)": "france", "Paris School of Economics (PSE)": "france",
    "European University Institute": "italy",
    "Barcelona School of Economics (BSE)": "spain", "CEMFI": "spain", "Pompeu Fabra University": "spain",
    "ETH Zurich": "switzerland", "University of Zurich": "switzerland",
    "NHH Norwegian School of Economics": "norway",
    "International Monetary Fund (IMF)": "*", "European Central Bank": "*",
    "Bank for International Settlements (BIS)": "*", "OECD": "*",
}

_COUNTRY_SYNONYMS = {
    **dict.fromkeys(("usa", "us", "u s a", "u s", "united states", "united states of america", "america"), "usa"),
    **dict.fromkeys(("uk", "u k", "united kingdom", "england", "scotland", "wales", "northern ireland"), "uk"),
    "deutschland": "germany", "schweiz": "switzerland", "suisse": "switzerland", "osterreich": "austria",
    "espana": "spain", "italia": "italy", "brasil": "brazil", "holland": "netherlands",
    "the netherlands": "netherlands", "turkiye": "turkey", "prc": "china", "pr china": "china",
    "p r china": "china", "viet nam": "vietnam", "south korea": "korea", "republic of korea": "korea",
    "russian federation": "russia", "czech republic": "czechia",
}


def _norm_country(name: str) -> str:
    folded = _fold(name)
    return _COUNTRY_SYNONYMS.get(folded, folded)


# Names shared by unrelated places in different countries: their bracketed
# acronym is part of the key ("(UANDES)" Chile, "(UNIANDES)" Colombia).
_NEEDS_COUNTRY = ("universidad de los andes", "queens university")

# Leading sub-units dropped when a parent institution follows them.
_SUBUNIT = re.compile(
    r"^(the )?(department|dept|dep|dipartimento|departamento|departement|departament|faculty|faculdade|facultad"
    r"|faculte|fakultat|school of|division|chair|lehrstuhl|unit|programme|program|graduate school of|institute of"
    r"|institut fur|centre for|center for|research group|laboratory|lab|group|cluster|section|area)\b"
)
_PARENT = re.compile(
    r"universi|college|hochschule|ecole|politecnico|polytechnic|institute of technology|school of economics"
    r"|business school|school of management|school of business"
)

_COUNTRIES = frozenset("""
usa us uk germany deutschland france italy italia spain espana portugal netherlands holland belgium luxembourg
switzerland schweiz suisse austria osterreich denmark sweden norway finland iceland poland czechia slovakia
hungary romania bulgaria greece turkey turkiye cyprus malta croatia slovenia serbia estonia latvia lithuania
ukraine russia israel canada mexico brazil brasil argentina chile colombia peru venezuela ecuador uruguay
paraguay bolivia china prc japan korea taiwan singapore india pakistan bangladesh nepal indonesia malaysia
thailand vietnam philippines australia nigeria kenya ghana ethiopia egypt morocco tunisia algeria uganda
tanzania rwanda uae qatar kuwait iran lebanon jordan ireland england scotland wales
""".split()) | frozenset((
    "united states", "united states of america", "united kingdom", "northern ireland", "czech republic",
    "russian federation", "new zealand", "south africa", "south korea", "republic of korea", "hong kong",
    "sri lanka", "saudi arabia", "united arab emirates", "viet nam", "the netherlands", "u s a", "u s", "u k",
    "p r china", "pr china",
))
_US_STATES = frozenset("""
alabama alaska arizona arkansas california colorado connecticut delaware florida georgia hawaii idaho illinois
indiana iowa kansas kentucky louisiana maine maryland massachusetts michigan minnesota mississippi missouri
montana nebraska nevada ohio oklahoma oregon pennsylvania tennessee texas utah vermont virginia washington
wisconsin wyoming al ak az ar ca co ct de dc fl ga hi id il in ia ks ky la me md ma mi mn ms mo mt ne nv nh nj
nm ny nc nd oh ok or pa ri sc sd tn tx ut vt va wa wv wi wy
""".split())
_MULTIWORD_STATES = (
    "new hampshire", "new jersey", "new mexico", "new york", "north carolina", "north dakota", "rhode island",
    "south carolina", "south dakota", "west virginia", "washington dc", "washington d c", "district of columbia",
)

_DASHES = re.compile(r"[‐-―−]")
_ACRONYM_TAIL = re.compile(r"\s*\(([^()]*)\)\s*$")
_FOLD = str.maketrans({"ß": "ss", "æ": "ae", "Æ": "ae", "ø": "o", "Ø": "o", "ł": "l", "Ł": "l", "đ": "d", "ı": "i"})


def _fold(text: str) -> str:
    """Lower-case words: accents off, punctuation and "&" to spaces."""
    text = unicodedata.normalize("NFKD", text.translate(_FOLD))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    text = text.replace("&", " and ").replace("'", "").replace("’", "")
    # Letters of every script stay ("東北大学", "Высшая школа"), not just a-z.
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


def _is_acronym(text: str) -> bool:
    """"NBER", "LISER, CEPS/INSTEAD", "IfW", "DIW Berlin": a word with two capitals."""
    return any(sum(ch.isupper() for ch in word) >= 2 for word in re.split(r"[\s,/;-]+", text))


def institution_key(name: str | None) -> str:
    """Match key: folded, no leading "the", no "at", no trailing acronym in brackets."""
    if not name:
        return ""
    text = name.strip()
    tail = _ACRONYM_TAIL.search(text)
    # "(NBER)" goes; a country ("(UK)", "(Chile)") stays, and so does the
    # acronym of a name shared across countries ("Universidad de los Andes
    # (UNIANDES)" in Colombia, "(UANDES)" in Chile).
    if (tail and tail.start() > 0 and _is_acronym(tail.group(1))
            and not _is_country(_fold(tail.group(1)))
            and _fold(text[:tail.start()]) not in _NEEDS_COUNTRY):
        text = text[:tail.start()]
    words = _fold(text).split()
    if words and words[0] == "the":
        words = words[1:]
    words = ["st" if w == "saint" else w for w in words if w != "at"]
    return " ".join(words)


def _clean(raw: str) -> str:
    text, _ = fix_encoding(raw)
    text = unicodedata.normalize("NFC", text)
    text = _DASHES.sub("-", text)
    text = " ".join(text.replace(" ", " ").split())
    text = text.strip(" ,;")
    if text.lower().startswith("the "):
        text = text[4:]
    return text


def _split_segments(text: str) -> list[str]:
    """Split on commas outside brackets."""
    parts, depth, current = [], 0, []
    for ch in text:
        if ch in "([":
            depth += 1
        elif ch in ")]" and depth:
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    parts.append("".join(current).strip())
    return [p for p in parts if p]


def _is_country(folded: str) -> bool:
    return folded in _COUNTRIES


# ISO 3166-1 alpha-2 codes. A bare "DE", "IN" or "CA" is as likely Germany,
# India or Canada as Delaware, Indiana or California, so such a code alone
# never implies the USA (it still counts as a place tag to drop).
_ISO_ALPHA2 = frozenset("""
ad ae af ag ai al am ao aq ar as at au aw ax az ba bb bd be bf bg bh bi bj bl
bm bn bo bq br bs bt bv bw by bz ca cc cd cf cg ch ci ck cl cm cn co cr cu cv
cw cx cy cz de dj dk dm do dz ec ee eg eh er es et fi fj fk fm fo fr ga gb gd
ge gf gg gh gi gl gm gn gp gq gr gs gt gu gw gy hk hm hn hr ht hu id ie il im
in io iq ir is it je jm jo jp ke kg kh ki km kn kp kr kw ky kz la lb lc li lk
lr ls lt lu lv ly ma mc md me mf mg mh mk ml mm mn mo mp mq mr ms mt mu mv mw
mx my mz na nc ne nf ng ni nl no np nr nu nz om pa pe pf pg ph pk pl pm pn pr
ps pt pw py qa re ro rs ru rw sa sb sc sd se sg sh si sj sk sl sm sn so sr ss
st sv sx sy sz tc td tf tg th tj tk tl tm tn to tr tt tv tw tz ua ug um us uy
uz va vc ve vg vi vn vu wf ws ye yt za zm zw uk
""".split())


def _implies_usa(folded: str) -> bool:
    """A dropped segment that places the affiliation in the USA: a state's
    name ("California", "New York"), a state code that is not also a country
    code ("NY", "Boston MA" is not: MA is Morocco), or any state code with a
    ZIP ("CA 94305", "Stanford, CA 94305")."""
    if folded in _MULTIWORD_STATES or (folded in _US_STATES and len(folded) > 2):
        return True
    words = folded.split()
    if not words:
        return False
    if len(words) >= 2 and words[-2] in _US_STATES and len(words[-2]) == 2 and re.fullmatch(r"\d{5}(\d{4})?", words[-1]):
        return True
    code = words[-1]
    return len(code) == 2 and code in _US_STATES and code not in _ISO_ALPHA2


def _is_place_tag(folded: str) -> bool:
    """A country, a US state or its code, a postcode-like segment."""
    if not folded:
        return True
    if _is_country(folded) or folded in _US_STATES or folded in _MULTIWORD_STATES:
        return True
    words = folded.split()
    # "Boston MA", "Stanford CA 94305", "New York NY"
    if len(words) >= 2 and words[-1] in _US_STATES and len(words[-1]) == 2 and len(words) <= 4:
        return True
    # A postcode or street address ("20122 Milano", "Bilbao 48300"), not "N.1 Institute".
    return bool(re.search(r"\d{4,}", folded))


def _is_subunit(folded: str) -> bool:
    return bool(_SUBUNIT.match(folded))


_COUNTRY_DISPLAY = {
    **dict.fromkeys(("usa", "us", "u s a", "u s", "united states", "united states of america", "america"), "USA"),
    **dict.fromkeys(("uk", "u k", "united kingdom"), "UK"),
}


def _country_name(segment: str) -> str:
    folded = _fold(segment)
    if folded in _COUNTRY_DISPLAY:
        return _COUNTRY_DISPLAY[folded]
    return segment.title() if segment.islower() else segment


def _head(text: str) -> tuple[str, str, str | None, str | None]:
    """(institution part, same without an ORCID-order city, country, country
    implied by the dropped places, a US state counting as "usa") of
    "Department of X, Some University, City, Country".

    From the end, segments are dropped only while each is a recognised
    sub-unit or place: a country, a US state, a postcode, or a city right
    after a country (ORCID writes "University, Country, City"). The first
    unrecognised segment and everything before it stay ("Federal Reserve Bank,
    Dallas, TX" -> "Federal Reserve Bank, Dallas"), minus sub-units in between.
    A dropped country is returned so the caller can keep it: "Ministry of
    Finance, Germany" and "Ministry of Finance, Italy" stay two institutions.
    A city after its country is kept too ("IIT, India, Delhi" is not "IIT,
    India, Bombay"); the caller drops it only when the rest is a curated name.
    """
    segments = _split_segments(text)
    if len(segments) <= 1:
        return text, text, None, None
    folded = [_fold(s) for s in segments]
    start = 0
    if _is_subunit(folded[0]):
        for i in range(1, len(segments)):
            if _PARENT.search(folded[i]) and not _is_subunit(folded[i]):
                start = i
                break
        else:
            return text, text, None, None
    head = segments[start]
    tail, tail_folded = segments[start + 1:], folded[start + 1:]
    country = campus = None
    us_state = False
    while tail:
        last = tail_folded[-1]
        if _is_subunit(last) or _is_place_tag(last):
            if _is_country(last):
                country = country or tail[-1]
            elif _implies_usa(last):
                us_state = True
        elif len(tail) >= 2 and _is_country(tail_folded[-2]):
            # A city after its country (ORCID order): may be the campus.
            if campus is None:
                campus = tail[-1].title() if tail[-1].islower() else tail[-1]
        else:
            break
        tail, tail_folded = tail[:-1], tail_folded[:-1]
    kept, seen = [], set()
    for seg, f in zip(tail, tail_folded):
        # "University of California, Berkeley, Dept..., Berkeley": one Berkeley.
        if not _is_subunit(f) and f not in seen:
            kept.append(seg)
            seen.add(f)
    core = ", ".join([head, *kept])
    full = ", ".join([core, campus]) if campus and _fold(campus) not in seen else core
    place = _norm_country(country) if country else ("usa" if us_state else None)
    return full, core, (_country_name(country) if country else None), place


def _curated_index() -> dict[str, str]:
    index: dict[str, str] = {}
    for canonical, aliases in CURATED.items():
        for name in (canonical, *aliases):
            key = institution_key(name)
            existing = index.get(key)
            if existing and existing != canonical:
                raise ValueError(f"Institution alias {name!r} maps to both {existing!r} and {canonical!r}")
            index[key] = canonical
    return index


_CURATED_BY_KEY = _curated_index()

_missing_country = sorted({
    canonical for key, canonical in _CURATED_BY_KEY.items() if " " not in key and canonical not in CURATED_COUNTRY
})
if _missing_country:
    raise ValueError(f"CURATED_COUNTRY lacks one-word-alias institutions: {_missing_country}")


def canonical_institution(raw: str | None) -> tuple[str, str] | None:
    """(display name, match key) for an affiliation string, or None when empty.

    Variants of one institution get the same key. The display name is the
    curated name when there is one, otherwise the cleaned affiliation; the
    database keeps the first display name it sees for a key.
    """
    if not raw or not raw.strip():
        return None
    text = _clean(raw)
    if not text:
        return None
    head, core, country, place = _head(text)
    guarded = False
    for candidate in (text, head, core):
        candidate_key = institution_key(candidate)
        curated = _CURATED_BY_KEY.get(candidate_key)
        if curated and place and " " not in candidate_key and CURATED_COUNTRY.get(curated) not in ("*", place):
            guarded = True  # an acronym of somewhere else ("LMU, USA")
            continue
        if curated:
            return curated, institution_key(curated)
    if country:
        head = f"{head} ({country})"
    elif guarded:
        head = f"{head} ({place.upper() if place in ('usa', 'uk') else place.title()})"
    key = institution_key(head)
    if not key:
        return None
    return head[:255], key[:255]


class InstitutionList(list):
    """Names from the ``institution`` parameter. ``whole`` is the unsplit value
    when it has commas but no escapes: a link from before escaping, where
    "University of California, Berkeley" may be one name."""
    whole: str | None = None


def split_institution_list(value: str | None) -> InstitutionList:
    """Split the ``institution`` query parameter: names joined by commas, a
    comma inside a name written as "\\," (frontend ``joinInstitutions``)."""
    result = InstitutionList()
    if not value:
        return result
    # The frontend joins names with "," and never ", ", so only a list with
    # ", " and no escapes can be an old link holding one comma name.
    if ", " in value and "\\" not in value:
        result.whole = value.strip()
    out, current, i = [], [], 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            current.append(value[i + 1])
            i += 2
            continue
        if ch == ",":
            out.append("".join(current))
            current = []
        else:
            current.append(ch)
        i += 1
    out.append("".join(current))
    result.extend(s.strip() for s in out if s.strip())
    return result
