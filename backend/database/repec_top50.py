"""The "RePEc Top 50" journal preset: the feed's default view.

Source: RePEc/IDEAS aggregate journal ranking,
https://ideas.repec.org/top/top.journals.all.html, retrieved 16 December 2026.
The list is ranks 1-54 of that page without the four entries that are not
current journals: three Federal Reserve "Proceedings" series (ranks 22, 49
and 50) and The Journal of Business (rank 52, ceased 2006). Management,
accounting and business journals in the ranking are kept as RePEc ranks them.
RePEc updates the ranking monthly; this snapshot changes only by editing it.

Matching uses the Top-5 preset's normalization and its rules for what may
surround a journal name (``top_presets``): a "Forthcoming in"-style lead, a
leading "The", and citation detail (volume, issue, pages, year, month) after
it, one name per ``;``-separated venue. Names are matched whole, so sister
journals stay out (JPE Microeconomics, AER: Papers and Proceedings, Journal of
Finance: Insights and Perspectives, European Journal of Political Economy).
Abbreviations shared by two journals (JAE, JLE, EJ, RES) are not aliases. The
five core journals use the Top-5 preset's own pattern, so every Top-5 item is
also a Top 50 item.

``repec_rank`` gives a venue's rank in the same list; researcher pages order
publications by it.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache

from backend.database.top_presets import (
    _KEY_TAIL,
    _PREFIX,
    TOP5_JOURNAL_PATTERNS,
    TOP5_JOURNALS,
    TOP5_VENUE_PATTERN,
    normalize_text,
    normalized_sql,
)

REPEC_TOP50_SOURCE = "https://ideas.repec.org/top/top.journals.all.html"
REPEC_TOP50_RETRIEVED = "2026-12-16"

# (RePEc rank, journal, aliases as they appear after normalization:
# lower case, "&" as "and", punctuation as spaces).
REPEC_TOP50: tuple[tuple[int, str, tuple[str, ...]], ...] = (
    (1, "Econometrica", TOP5_JOURNALS["Econometrica"]),
    (2, "American Economic Review", TOP5_JOURNALS["American Economic Review"]),
    (3, "Quarterly Journal of Economics", TOP5_JOURNALS["Quarterly Journal of Economics"]),
    (4, "Journal of Economic Literature", ("journal of economic literature", "j econ lit")),
    (5, "Journal of Financial Economics", ("journal of financial economics", "jfe", "j financ econ")),
    (6, "American Economic Journal: Applied Economics", (
        "american economic journal applied economics", "american economic journal applied",
        "aej applied economics", "aej applied", "am econ j appl econ",
    )),
    (7, "Review of Financial Studies", ("review of financial studies", "rfs", "rev financ stud")),
    (8, "Journal of Political Economy", TOP5_JOURNALS["Journal of Political Economy"]),
    (9, "Journal of Finance", ("journal of finance", "j finance")),
    (10, "Journal of Economic Perspectives", ("journal of economic perspectives", "jep", "j econ perspect")),
    (11, "Journal of Economic Growth", ("journal of economic growth", "j econ growth")),
    (12, "Review of Economic Studies", TOP5_JOURNALS["Review of Economic Studies"]),
    (13, "American Economic Journal: Macroeconomics", (
        "american economic journal macroeconomics", "american economic journal macro",
        "aej macroeconomics", "aej macro", "am econ j macroecon",
    )),
    (14, "Brookings Papers on Economic Activity", ("brookings papers on economic activity", "bpea")),
    (15, "Journal of Monetary Economics", (
        "journal of monetary economics", "jme", "j monet econ", "j monetary economics",
        # Its Carnegie-Rochester conference issues.
        "journal of monetary economics carnegie rochester",
        "journal of monetary economics carnegie rochester conference series on public policy",
        "j monetary economics carnegie rochester",
    )),
    (16, "Annual Review of Economics", ("annual review of economics", "annu rev econ")),
    (17, "Journal of Econometrics", ("journal of econometrics", "j econometrics")),
    (18, "Review of Economics and Statistics", (
        "review of economics and statistics", "restat", "rev econ stat",
    )),
    (19, "Economic Journal", ("economic journal", "econ j")),
    (20, "Journal of the European Economic Association", (
        "journal of the european economic association", "journal of european economic association",
        "jeea", "j eur econ assoc",
    )),
    (21, "RAND Journal of Economics", ("rand journal of economics", "rand j econ")),
    (23, "American Economic Journal: Economic Policy", (
        "american economic journal economic policy", "american economic journal policy",
        "aej economic policy", "aej policy", "am econ j econ policy",
    )),
    (24, "Journal of Accounting and Economics", ("journal of accounting and economics", "j account econ")),
    (25, "Journal of International Economics", ("journal of international economics", "jie", "j int econ")),
    (26, "Journal of Labor Economics", ("journal of labor economics", "jole", "j labor econ")),
    (27, "Strategic Management Journal", ("strategic management journal", "smj", "strateg manage j")),
    (28, "Journal of Business & Economic Statistics", (
        "journal of business and economic statistics", "jbes", "j bus econ stat",
    )),
    (29, "Economic Policy", (
        "economic policy", "econ policy", "economic policy pegi",
        "economic policy papers on european and global issues",
    )),
    (30, "Journal of Public Economics", ("journal of public economics", "jpube", "j public econ")),
    (31, "Journal of Applied Econometrics", ("journal of applied econometrics", "j appl econometrics")),
    (32, "Journal of Development Economics", ("journal of development economics", "jde", "j dev econ")),
    (33, "Journal of Money, Credit and Banking", (
        "journal of money credit and banking", "jmcb", "j money credit bank",
    )),
    (34, "Journal of Financial Intermediation", ("journal of financial intermediation", "jfi", "j financ intermed")),
    (35, "Journal of Economic Theory", ("journal of economic theory", "jet", "j econ theory")),
    (36, "International Economic Review", ("international economic review", "ier", "int econ rev")),
    (37, "Experimental Economics", ("experimental economics", "exp econ")),
    (38, "American Economic Review: Insights", (
        "american economic review insights", "aer insights", "aeri", "am econ rev insights",
    )),
    (39, "Review of Economic Dynamics", ("review of economic dynamics", "red", "rev econ dyn")),
    (40, "Journal of Business Venturing", ("journal of business venturing", "j bus venturing")),
    (41, "Journal of Human Resources", ("journal of human resources", "jhr", "j hum resour")),
    (42, "Research Policy", ("research policy", "res policy")),
    (43, "European Economic Review", ("european economic review", "eer", "eur econ rev")),
    (44, "Journal of Banking & Finance", ("journal of banking and finance", "jbf", "j bank financ")),
    (45, "Journal of Accounting Research", ("journal of accounting research", "jar", "j account res")),
    (46, "Management Science", ("management science", "manage sci", "manag sci")),
    (47, "Journal of International Business Studies", (
        "journal of international business studies", "jibs", "j int bus stud",
    )),
    (48, "Organization Science", ("organization science", "organ sci")),
    (51, "Journal of Law and Economics", ("journal of law and economics", "j law econ")),
    (53, "Journal of Economic Dynamics and Control", (
        "journal of economic dynamics and control", "jedc", "j econ dyn control",
    )),
    (54, "Journal of Financial and Quantitative Analysis", (
        "journal of financial and quantitative analysis", "jfqa", "j financ quant anal",
    )),
)

_TOP5_NAMES = frozenset(TOP5_JOURNALS)


def _with_abbreviation(aliases: tuple[str, ...]) -> list[str]:
    """The aliases plus "full name (ABBR)", as in "Journal of Applied Econometrics (JAE)".

    The abbreviation may follow the full name even where it is no alias of its
    own because another journal shares it (JAE).
    """
    full = aliases[0]
    abbreviations = [a for a in aliases[1:] if " " not in a]
    return [*aliases, *(f"{full} {a}" for a in abbreviations)]


# Shared abbreviations: never an alias alone, but fine after the full name.
_SHARED_ABBREVIATIONS = {
    "Journal of Accounting and Economics": "jae",
    "Journal of Applied Econometrics": "jae",
    "Journal of Labor Economics": "jle",
    "Journal of Law and Economics": "jle",
}


def _others_regex(journals: Iterable[str] | None = None) -> str:
    """The names of ``journals`` (default: all beyond the Top-5) as one group."""
    names = []
    for _, journal, aliases in REPEC_TOP50:
        if journal in _TOP5_NAMES or (journals is not None and journal not in journals):
            continue
        names.extend(_with_abbreviation(aliases))
        if journal in _SHARED_ABBREVIATIONS:
            names.append(f"{aliases[0]} {_SHARED_ABBREVIATIONS[journal]}")
    # Longest first: ICU and Python both take the first alternative that fits.
    names.sort(key=len, reverse=True)
    return "(" + "|".join(names) + ")"


# The 45 journals beyond the Top-5, with the Top-5 pattern's surroundings but
# whole-month tails only ("Management Science" must not lose "marketing").
def _others_pattern(names: str) -> str:
    return f"(^|;) *{_PREFIX}*(the )?{names}{_KEY_TAIL}* *(;|$)"


REPEC_TOP50_OTHERS_PATTERN = _others_pattern(_others_regex())

_TOP5_RE = re.compile(TOP5_VENUE_PATTERN)
_OTHERS_RE = re.compile(REPEC_TOP50_OTHERS_PATTERN)
# Best rank first, each journal with the preset's own pattern, so a venue has a
# rank exactly when the preset matches it.
_RANKED_RES = tuple(
    (rank, re.compile(
        TOP5_JOURNAL_PATTERNS[journal] if journal in _TOP5_NAMES
        else _others_pattern(_others_regex([journal]))
    ))
    for rank, journal, _ in sorted(REPEC_TOP50)
)


def is_repec_top50_venue(venue: str | None) -> bool:
    """True when the venue names one of the RePEc Top 50 journals."""
    text = normalize_text(venue)
    return bool(_TOP5_RE.search(text) or _OTHERS_RE.search(text))


@lru_cache(maxsize=4096)
def repec_rank(venue: str | None) -> int | None:
    """The venue's RePEc rank (1 is best), or None outside the Top 50 list.

    A venue naming several journals takes the best rank among them.
    """
    if not is_repec_top50_venue(venue):
        return None
    text = normalize_text(venue)
    return next((rank for rank, pattern in _RANKED_RES if pattern.search(text)), None)


def repec_top50_venue_clause(col: str = "p.venue") -> tuple[str, list[str]]:
    """SQL filter: ``col`` names one of the RePEc Top 50 journals.

    ``col`` is an internal SQL expression, never a request parameter.
    """
    normalized = normalized_sql(col)
    return (
        f"(REGEXP_LIKE({normalized}, %s) OR REGEXP_LIKE({normalized}, %s))",
        [TOP5_VENUE_PATTERN, REPEC_TOP50_OTHERS_PATTERN],
    )
