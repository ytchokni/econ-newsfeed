"""Full journal names in place of abbreviations ("JOLE", "ReStud", "AEJ: Macro").

Researchers' pages often cite journals by abbreviation, and extraction stores
the venue as written. The site never shows an abbreviation: every venue that
leaves the API passes through :func:`display_venue`, and the single-journal
filter (:func:`journal_filter_keys`) treats a journal's full name and its
abbreviations as one journal, so clicking "Journal of Labor Economics" on a
card also finds papers stored as "JOLE".

Only unambiguous abbreviations are listed: "JLE" (Labor Economics or Law and
Economics), "JAE" (Applied Econometrics or Accounting and Economics) and "CJE"
(Canadian or Cambridge) stay as written. A venue is expanded only when the
abbreviation is the whole journal name, give or take a "forthcoming in"
prefix and a volume/year tail (see ``top_presets.journal_key``), so "PNAS
Nexus" or "CESifo WP" are never touched. "Full Name (ABBR)" loses its bracket.
"""
from __future__ import annotations

import re

from backend.database.top_presets import journal_key

# (full title, abbreviations). Titles as the journals print them, "The"
# included. Abbreviations are written as they appear on pages; matching
# ignores case, punctuation and spacing ("AEJ: Macro", "AEJ Macro", "AEJ:Macro").
JOURNAL_ABBREVIATIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    # Top 5
    ("American Economic Review", ("AER", "Am Econ Rev")),
    ("Econometrica", ("ECMA", "ECTA")),
    ("Journal of Political Economy", ("JPE", "J Polit Econ")),
    ("The Quarterly Journal of Economics", ("QJE", "Q J Econ")),
    ("The Review of Economic Studies", ("REStud", "RES", "Rev Econ Stud")),
    # AEA journals
    ("American Economic Review: Insights", ("AER: Insights", "AERI", "AER Insights")),
    ("AEA Papers and Proceedings", ("AEA P&P", "AER P&P", "AER: P&P", "AEA PP", "AER PP")),
    ("American Economic Journal: Applied Economics", (
        "AEJ: Applied", "AEJ: Applied Economics", "AEJ Applied", "AEJ: Applied Econ", "AEJ-Applied",
    )),
    ("American Economic Journal: Economic Policy", (
        "AEJ: Policy", "AEJ: Economic Policy", "AEJ Policy", "AEJ: Econ Policy", "AEJ-Policy",
    )),
    ("American Economic Journal: Macroeconomics", (
        "AEJ: Macro", "AEJ: Macroeconomics", "AEJ Macro", "AEJ-Macro",
    )),
    ("American Economic Journal: Microeconomics", (
        "AEJ: Micro", "AEJ: Microeconomics", "AEJ Micro", "AEJ-Micro",
    )),
    ("American Economic Journal", ("AEJ",)),
    ("Journal of Economic Literature", ("JEL", "J Econ Lit")),
    ("Journal of Economic Perspectives", ("JEP", "J Econ Perspect")),
    # JPE family
    ("Journal of Political Economy Microeconomics", ("JPE Micro", "JPE: Micro", "JPE Microeconomics", "JPE: Microeconomics")),
    ("Journal of Political Economy Macroeconomics", ("JPE Macro", "JPE: Macro", "JPE Macroeconomics", "JPE: Macroeconomics")),
    # General interest
    ("The Review of Economics and Statistics", ("REStat", "Rev Econ Stat")),
    ("Journal of the European Economic Association", ("JEEA", "J Eur Econ Assoc")),
    ("The Economic Journal", ("EJ", "Econ J")),
    ("International Economic Review", ("IER", "Int Econ Rev")),
    ("European Economic Review", ("EER", "Eur Econ Rev")),
    ("Economic Inquiry", ("Econ Inq",)),
    ("Economics Letters", ("Econ Lett", "Econ Letters")),
    ("Scandinavian Journal of Economics", ("SJE", "Scand J Econ")),
    ("Southern Economic Journal", ("SEJ", "South Econ J")),
    ("Brookings Papers on Economic Activity", ("BPEA",)),
    # Field journals
    ("Journal of Labor Economics", ("JOLE", "J Labor Econ")),
    ("Journal of Human Resources", ("JHR", "J Hum Resour")),
    ("Journal of Public Economics", ("JPubE", "JPubEc", "J Public Econ")),
    ("Journal of Development Economics", ("JDE", "J Dev Econ")),
    ("Journal of International Economics", ("JIE", "J Int Econ")),
    ("Journal of Monetary Economics", ("JME", "J Monet Econ")),
    ("Journal of Economic Theory", ("JET", "J Econ Theory")),
    ("Theoretical Economics", ("TE", "Theor Econ")),
    ("Games and Economic Behavior", ("GEB", "Games Econ Behav")),
    ("Journal of Econometrics", ("JoE", "J Econom", "J Econometrics")),
    ("Quantitative Economics", ("QE", "Quant Econ")),
    ("Econometric Theory", ("Econom Theory",)),
    ("Economic Theory", ("Econ Theory",)),
    ("The RAND Journal of Economics", ("RJE", "RAND J Econ")),
    ("Journal of Business & Economic Statistics", ("JBES", "J Bus Econ Stat")),
    ("Journal of Economic Dynamics and Control", ("JEDC", "J Econ Dyn Control")),
    ("Review of Economic Dynamics", ("RED", "Rev Econ Dyn")),
    ("Journal of Economic Growth", ("JEG", "J Econ Growth")),
    ("Journal of Money, Credit and Banking", ("JMCB", "J Money Credit Bank")),
    ("Journal of Health Economics", ("JHE", "J Health Econ")),
    ("Journal of Environmental Economics and Management", ("JEEM", "J Environ Econ Manage")),
    ("Journal of the Association of Environmental and Resource Economists", ("JAERE",)),
    ("Journal of Urban Economics", ("JUE", "J Urban Econ")),
    ("Journal of Economic Behavior & Organization", ("JEBO", "J Econ Behav Organ")),
    ("Journal of Comparative Economics", ("J Comp Econ",)),
    ("Journal of Cultural Economics", ("J Cult Econ",)),
    ("Journal of Population Economics", ("JPopE", "JOPE", "J Popul Econ")),
    ("Journal of Risk and Uncertainty", ("JRU", "J Risk Uncertain")),
    ("Journal of Policy Analysis and Management", ("JPAM", "J Policy Anal Manage")),
    ("The Journal of Law, Economics, and Organization", ("JLEO", "J Law Econ Organ")),
    ("The Journal of Economic History", ("JEH", "J Econ Hist")),
    ("Explorations in Economic History", ("EEH", "Explor Econ Hist")),
    ("Economic Development and Cultural Change", ("EDCC", "Econ Dev Cult Change")),
    ("Journal of International Money and Finance", ("JIMF", "J Int Money Finance")),
    ("Management Science", ("MNSC", "Manage Sci", "Mgmt Sci")),
    # Finance
    ("The Journal of Finance", ("JF", "J Finance")),
    ("Journal of Financial Economics", ("JFE", "J Financ Econ")),
    ("The Review of Financial Studies", ("RFS", "Rev Financ Stud")),
    ("Journal of Financial and Quantitative Analysis", ("JFQA", "J Financ Quant Anal")),
    ("Journal of Banking & Finance", ("JBF", "J Bank Finance")),
    ("Journal of Corporate Finance", ("JCF", "J Corp Finance")),
    ("International Review of Financial Analysis", ("IRFA", "Int Rev Financ Anal")),
    ("The Review of Asset Pricing Studies", ("RAPS", "Rev Asset Pricing Stud")),
    ("International Journal of Central Banking", ("IJCB", "Int J Cent Bank")),
    # Journals whose abbreviation is shared (see AMBIGUOUS_ABBREVIATIONS)
    ("Journal of Applied Econometrics", ("J Appl Econom", "J Appl Econometrics")),
    ("Journal of Accounting and Economics", ("J Account Econ",)),
    ("The Journal of Law and Economics", ("J Law Econ",)),
    ("Canadian Journal of Economics", ("Can J Econ",)),
    ("Cambridge Journal of Economics", ("Camb J Econ",)),
    ("Journal of Mathematical Economics", ("J Math Econ",)),
    ("The Journal of Industrial Economics", ("J Ind Econ",)),
    # Neighbouring disciplines
    ("Proceedings of the National Academy of Sciences", ("PNAS", "Proc Natl Acad Sci", "Proc Natl Acad Sci USA")),
    ("American Political Science Review", ("APSR", "Am Polit Sci Rev")),
)

# Abbreviations two journals share: never expanded on their own, but dropped
# from "Journal of Applied Econometrics (JAE)" and grouped with that name by
# the journal filter.
AMBIGUOUS_ABBREVIATIONS: dict[str, tuple[str, ...]] = {
    "Journal of Labor Economics": ("JLE",),
    "The Journal of Law and Economics": ("JLE",),
    "Journal of Applied Econometrics": ("JAE",),
    "Journal of Accounting and Economics": ("JAE",),
    "Canadian Journal of Economics": ("CJE",),
    "Cambridge Journal of Economics": ("CJE",),
    "Econometric Theory": ("ET",),
    "Economic Theory": ("ET",),
    "Journal of Comparative Economics": ("JCE",),
    "Journal of Cultural Economics": ("JCE",),
    # JIE and JME on their own mean International and Monetary Economics
    # (every stored row checked so far); next to the full name they also name
    # these two, so "JME (Journal of Mathematical Economics)" is shown right.
    "Journal of Mathematical Economics": ("JME",),
    "The Journal of Industrial Economics": ("JIE",),
}


def _key(name: str) -> str:
    # Exactly what journal_key_sql computes in MySQL, so keys compare in SQL.
    return journal_key(name)


# abbreviation key -> full title; full-name key -> full title
_BY_ABBREVIATION: dict[str, str] = {}
_FULL_KEYS: dict[str, str] = {}
# full title -> every key that names it (full, abbreviations, "Full ABBR", "ABBR Full")
_GROUP_KEYS: dict[str, tuple[str, ...]] = {}

for _full, _abbreviations in JOURNAL_ABBREVIATIONS:
    _full_key = _key(_full)
    if _full_key in _FULL_KEYS or _full_key in _BY_ABBREVIATION:
        raise ValueError(f"duplicate journal: {_full}")
    _FULL_KEYS[_full_key] = _full
    _keys = [_full_key]
    for _abbreviation in _abbreviations:
        _abbr_key = _key(_abbreviation)
        if _BY_ABBREVIATION.get(_abbr_key, _full) != _full or _abbr_key in _FULL_KEYS:
            raise ValueError(f"ambiguous abbreviation: {_abbreviation}")
        _BY_ABBREVIATION[_abbr_key] = _full
        _keys += [_abbr_key, f"{_full_key} {_abbr_key}", f"{_abbr_key} {_full_key}"]
    # An ambiguous abbreviation names the journal only next to its full name.
    for _abbreviation in AMBIGUOUS_ABBREVIATIONS.get(_full, ()):
        _abbr_key = _key(_abbreviation)
        _keys += [f"{_full_key} {_abbr_key}", f"{_abbr_key} {_full_key}"]
    _GROUP_KEYS[_full] = tuple(dict.fromkeys(_keys))

_KEY_TO_FULL: dict[str, str] = {k: full for full, keys in _GROUP_KEYS.items() for k in keys}

_BRACKET = re.compile(r"\s*\(([^()]*)\)")


def full_name_for(name: str | None) -> str | None:
    """The full title a journal name or abbreviation stands for, if listed."""
    return _KEY_TO_FULL.get(_key(name or ""))


def short_case_pattern(abbr_key: str) -> str | None:
    """Case-sensitive regex a 2-3 letter abbreviation must match as written.

    Short abbreviations are also ordinary words ("Red", "Te", "Jet"), so they
    count only in capitals: "RED", "TE", or "JoE" style (first and last
    letter capital). Group 2 is the abbreviation. The same pattern runs in
    Python and in MySQL (``REGEXP_LIKE(col, pattern, 'c')``). None when the
    key is not such an abbreviation.
    """
    if not (abbr_key.isalpha() and 2 <= len(abbr_key) <= 3):
        return None
    upper = abbr_key.upper()
    casings = [upper]
    if len(upper) == 3:
        casings.append(upper[0] + upper[1].lower() + upper[2])
    return "(^|[^A-Za-z0-9])(" + "|".join(casings) + ")([^A-Za-z0-9]|$)"


def _span_pattern(abbr_key: str) -> re.Pattern[str]:
    words = [r"(?:and|&)" if w == "and" else re.escape(w) for w in abbr_key.split()]
    return re.compile(
        r"(?<![A-Za-z0-9])" + r"[^A-Za-z0-9;]*".join(words) + r"\.?(?![A-Za-z0-9])",
        re.IGNORECASE,
    )


def _drop_abbreviation_brackets(part: str) -> str:
    """"Review of Financial Studies (RFS), 2024" -> "Review of Financial Studies, 2024".

    "PNAS (Proceedings of the National Academy of Sciences)" keeps only the
    abbreviation, which the caller then expands. A bracket is dropped only when
    it names the same journal as the rest of the venue.
    """
    for match in list(_BRACKET.finditer(part)):
        rest = part[:match.start()] + part[match.end():]
        full = full_name_for(rest)
        if full and _KEY_TO_FULL.get(f"{_key(rest)} {_key(match.group(1))}") == full:
            return rest
    return part


def _display_part(part: str) -> str:
    part = _drop_abbreviation_brackets(part)
    key = _key(part)
    if not key or key in _FULL_KEYS:
        return part
    full = _BY_ABBREVIATION.get(key)
    if full is None:
        full = _KEY_TO_FULL.get(key)
        if full is None:
            return part
        # "JEEM Journal of Environmental Economics and Management": name once.
        return full
    case_pattern = short_case_pattern(key)
    if case_pattern is not None:
        cased = re.search(case_pattern, part)
        if cased is None:
            return part  # "Red", "Te": a word, not an abbreviation
        start, end = cased.span(2)
        if part[end:end + 1] == ".":
            end += 1
    else:
        match = _span_pattern(key).search(part)
        if match is None:
            return full
        start, end = match.span()
    before = part[:start]
    if full.startswith("The ") and re.search(r"\bthe\s+$", before, re.IGNORECASE):
        full = full[4:]  # "forthcoming in the QJE": no "the The"
    return before + full + part[end:]


def display_venue(venue: str | None) -> str | None:
    """``venue`` with journal abbreviations written out in full.

    Each ";"-separated venue is handled on its own. Anything that is not a
    listed abbreviation is returned exactly as stored.
    """
    if not venue:
        return venue
    return ";".join(_display_part(part) for part in venue.split(";"))


def journal_filter_terms(journal: str | None) -> list[tuple[str, str | None, bool]]:
    """What the single-journal filter accepts for ``journal``.

    A list of ``(key, case_pattern, wanted)``: a row matches a term when its
    journal key equals ``key`` and, if ``case_pattern`` is set, its venue
    matches that case-sensitive pattern (``wanted``) or does not (not
    ``wanted``). A listed journal, by full name or abbreviation, matches all
    its spellings, its 2-3 letter abbreviations only in capitals; any other
    name matches its own key only (nothing when it has none). The word "Red"
    matches "Red" but not "RED", which is the Review of Economic Dynamics.
    """
    key = _key(journal or "")
    if not key:
        return []
    full = _KEY_TO_FULL.get(key)
    if full is not None and key in _BY_ABBREVIATION:
        case_pattern = short_case_pattern(key)
        if case_pattern is not None and not re.search(case_pattern, journal or ""):
            return [(key, case_pattern, False)]
    if full is None:
        return [(key, None, True)]
    return [
        (k, short_case_pattern(k) if k in _BY_ABBREVIATION else None, True)
        for k in _GROUP_KEYS[full]
    ]


def journal_filter_keys(journal: str | None) -> list[str]:
    """The journal keys in :func:`journal_filter_terms`."""
    return [key for key, _, _ in journal_filter_terms(journal)]


def abbreviation_keys() -> dict[str, str]:
    """Abbreviation key -> full title (for reports and tests)."""
    return dict(_BY_ABBREVIATION)


