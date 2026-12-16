"""Shared helpers for search query construction."""
from __future__ import annotations

import os
import unicodedata

from backend.database.top_presets import journal_key, journal_key_sql


def escape_like(value: str) -> str:
    """Escape LIKE-special characters so user input is matched literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


FT_MIN_TOKEN_SIZE = int(os.environ.get("FT_MIN_TOKEN_SIZE", "3"))

_FT_BOOLEAN_OPERATORS = str.maketrans("", "", '+-~<>()@*"')


def escape_fulltext(value: str) -> str:
    """Strip BOOLEAN MODE operators so user input is matched literally."""
    return value.translate(_FT_BOOLEAN_OPERATORS)


def name_search_words(search: str | None) -> list[str]:
    """Split a person-name query into words ("Rieger, Thomas" -> Rieger, Thomas)."""
    normalized = unicodedata.normalize("NFC", search or "").replace(",", " ")
    return normalized.split()


def name_words_clause(name_expr: str, words: list[str]) -> tuple[str, list[str]]:
    """Require every query word somewhere in ``name_expr``, in any order.

    ``name_expr`` is an internal SQL expression, never a request parameter.
    """
    clause = " AND ".join([f"{name_expr} LIKE %s ESCAPE '\\\\'"] * len(words))
    return f"({clause})", [f"%{escape_like(w)}%" for w in words]


def name_relevance_sql(
    first_col: str,
    last_col: str,
    search: str | None,
    *,
    include_substring: bool = True,
) -> tuple[str, list[str]]:
    """Score how well a person's name matches a query (higher is better).

    4: the whole name, in either order ("Thomas Rieger", "rieger thomas")
    3: every query word is a whole word of the name ("Rieger")
    2: every query word starts a word of the name ("Thom Rie")
    1: every query word occurs inside the name ("rieger" in "Krieger");
       0 instead when ``include_substring`` is false
    0: otherwise

    LIKE follows the column collation (utf8mb4_unicode_ci), so matching is
    case- and accent-insensitive. Column names are internal identifiers.
    Returns an empty fragment when the query has no words.
    """
    words = name_search_words(search)
    if not words:
        return "", []
    full = f"CONCAT_WS(' ', {first_col}, {last_col})"
    reverse = f"CONCAT_WS(' ', {last_col}, {first_col})"
    esc = " ESCAPE '\\\\'"
    phrase = escape_like(" ".join(words))
    whole = " AND ".join([f"CONCAT(' ', {full}, ' ') LIKE %s{esc}"] * len(words))
    prefix = " AND ".join([f"CONCAT(' ', {full}) LIKE %s{esc}"] * len(words))
    sql = (
        f"(CASE WHEN {full} LIKE %s{esc} OR {reverse} LIKE %s{esc} THEN 4"
        f" WHEN {whole} THEN 3"
        f" WHEN {prefix} THEN 2"
    )
    params = [phrase, phrase]
    params.extend(f"% {escape_like(w)} %" for w in words)
    params.extend(f"% {escape_like(w)}%" for w in words)
    if include_substring:
        substring = " AND ".join([f"{full} LIKE %s{esc}"] * len(words))
        sql += f" WHEN {substring} THEN 1"
        params.extend(f"%{escape_like(w)}%" for w in words)
    sql += " ELSE 0 END)"
    return sql, params


# Curated product selection, not an official journal ranking. Keep each journal
# with its recognized aliases so that additions are explicit and reviewable.
# Full-name equality matters: substring matching would admit, for example,
# European Journal of Political Economy or Journal of Financial Econometrics.
TOP5_AND_FIELD_JOURNALS = (
    # Top 5
    ("American Economic Review", "AER"),
    ("Econometrica",),
    ("Journal of Political Economy", "JPE"),
    ("Quarterly Journal of Economics", "QJE"),
    ("Review of Economic Studies", "REStud"),
    # Other leading general-interest journals
    ("American Economic Review: Insights", "AER: Insights", "AERI"),
    ("Review of Economics and Statistics", "REStat"),
    ("Journal of the European Economic Association", "JEEA"),
    ("Economic Journal", "EJ"),
    # Applied economics and macroeconomics
    ("American Economic Journal: Applied Economics", "AEJ: Applied Economics", "AEJ: Applied"),
    ("American Economic Journal: Economic Policy", "AEJ: Economic Policy", "AEJ: Policy"),
    ("American Economic Journal: Macroeconomics", "AEJ: Macroeconomics", "AEJ: Macro"),
    ("American Economic Journal: Microeconomics", "AEJ: Microeconomics", "AEJ: Micro"),
    ("Journal of Monetary Economics", "JME"),
    # Development, labor, public, and international economics
    ("Journal of Development Economics", "JDE"),
    ("Journal of Labor Economics", "JLE"),
    ("Journal of Human Resources", "JHR"),
    ("Journal of Public Economics", "JPubE"),
    ("Journal of International Economics", "JIE"),
    # Theory, econometrics, and industrial organization
    ("Journal of Economic Theory", "JET"),
    ("Theoretical Economics", "TE"),
    ("Games and Economic Behavior", "Games & Economic Behavior", "GEB"),
    ("Journal of Econometrics", "JoE"),
    ("Quantitative Economics", "QE"),
    ("Econometric Theory", "ET"),
    ("RAND Journal of Economics", "RAND"),
    # Finance
    ("Journal of Finance", "JF"),
    ("Journal of Financial Economics", "JFE"),
    ("Review of Financial Studies", "RFS"),
    # Health, environmental, and urban economics
    ("Journal of Health Economics", "JHE"),
    ("Journal of Environmental Economics and Management", "JEEM"),
    ("Journal of the Association of Environmental and Resource Economists", "JAERE"),
    ("Journal of Urban Economics", "JUE"),
)


def normalize_venue(venue: str | None) -> str:
    """A journal name's identity: what ``normalized_venue_sql`` computes in SQL.

    Capitalization, periods, commas, colons, surrounding spaces, "&" for "and"
    and a leading "The" do not change a journal's identity. Keep the two in
    step: the SQL side is compared with values this function produces.
    """
    if not venue:
        return ""
    text = venue.replace(".", "").replace(",", "").replace(":", "").replace("&", "and")
    text = text.strip(" ").lower()
    if text.startswith("the "):
        text = text[4:].strip(" ")
    return text


def normalized_venue_sql(col: str) -> str:
    """SQL twin of ``normalize_venue`` (MySQL; also runs in SQLite for tests).

    ``col`` is an internal SQL expression, never a request parameter.
    """
    cleaned = (
        f"LOWER(TRIM(REPLACE(REPLACE(REPLACE(REPLACE({col}, '.', ''), ',', ''), "
        f"':', ''), '&', 'and')))"
    )
    return (
        f"(CASE WHEN SUBSTRING({cleaned}, 1, 4) = 'the ' THEN TRIM(SUBSTRING({cleaned}, 5)) "
        f"ELSE {cleaned} END)"
    )


def journal_set_clause(col: str, journals) -> tuple[str, list[str]]:
    """Match a venue against journal identities (each a tuple of aliases).

    Equality of normalized names, never substrings: a different journal whose
    name contains a selected journal's name must stay out.
    """
    params = sorted({normalize_venue(alias) for journal in journals for alias in journal})
    placeholders = ", ".join(["%s"] * len(params))
    return f"{normalized_venue_sql(col)} IN ({placeholders})", params


def journal_equals_clause(col: str, journal: str) -> tuple[str, list[str]]:
    """Match one journal, as named on a feed card (see ``top_presets.journal_key``).

    Equality of keys, never substrings, so "Journal of Finance" leaves out
    "Journal of Finance: Insights and Perspectives". A name with no key
    (punctuation only) matches nothing.
    """
    key = journal_key(journal)
    if not key:
        return "1 = 0", []
    expression, params = journal_key_sql(col)
    return f"{expression} = %s", [*params, key]


def top5_and_field_venue_clause(col: str = "p.venue") -> tuple[str, list[str]]:
    """Match curated journal identities, allowing common punctuation variants.

    See ``normalize_venue`` for what counts as the same name.
    ``col`` is an internal SQL identifier, never a request parameter.
    """
    return journal_set_clause(col, TOP5_AND_FIELD_JOURNALS)


TOP100_REPEC_KEYWORDS = [
    # Top 5
    "Econometrica",
    "Quarterly Journal of Economics",
    "American Economic Review",
    "Journal of Political Economy",
    "Review of Economic Studies",
    # 4-10
    "Journal of Financial Economics",
    "Journal of Economic Literature",
    "Brookings Papers on Economic Activity",
    "Journal of Economic Perspectives",
    "Journal of Finance",
    # 11-20 (American Economic Journal covers all 4 AEJ sub-journals + AER: Insights)
    "American Economic Journal",
    "Journal of Economic Growth",
    "Journal of Econometrics",
    "Annual Review of Economics",
    "Journal of Monetary Economics",
    "Journal of Labor Economics",
    "Review of Economics and Statistics",
    "Journal of the European Economic Association",
    # 21-30
    "The Economic Journal",
    "RAND Journal of Economics",
    "Journal of International Economics",
    "Journal of Accounting and Economics",
    "Journal of Public Economics",
    "Strategic Management Journal",
    "Journal of Business & Economic Statistics",
    "Journal of Applied Econometrics",
    # 31-40
    "Journal of Development Economics",
    "Journal of Economic Theory",
    "Journal of Money, Credit and Banking",
    "Journal of Financial Intermediation",
    "Review of Economic Dynamics",
    "European Economic Review",
    "International Economic Review",
    "Journal of Business Venturing",
    "Experimental Economics",
    "Research Policy",
    # 41-50
    "Journal of Human Resources",
    "Journal of Banking & Finance",
    "Journal of International Business Studies",
    "Management Science",
    "World Bank Economic Review",
    "Organization Science",
    "Journal of Accounting Research",
    "Journal of Law and Economics",
    "Journal of Economic Dynamics and Control",
    # 51-60
    "Annual Review of Financial Economics",
    "International Journal of Central Banking",
    "Journal of Environmental Economics and Management",
    "Journal of Financial and Quantitative Analysis",
    "Energy Economics",
    "Oxford Bulletin of Economics and Statistics",
    "Journal of Urban Economics",
    "IMF Economic Review",
    "Review of Finance",
    "Journal of Economic Surveys",
    # 61-70
    "Journal of Risk and Uncertainty",
    "World Bank Research Observer",
    "Journal of Law, Economics, and Organization",
    "Journal of Health Economics",
    "Econometrics Journal",
    "Journal of International Money and Finance",
    "Journal of Corporate Finance",
    "Journal of Consumer Research",
    "Quantitative Economics",
    "Review of Environmental Economics and Policy",
    # 71-80
    "Labour Economics",
    "Econometric Theory",
    "World Development",
    "Journal of Financial Markets",
    "Games and Economic Behavior",
    "Energy Policy",
    # 81-90
    "Marketing Science",
    "Economics Letters",
    "Journal of Economic Behavior & Organization",
    "Journal of Economic Geography",
    "Journal of Industrial Economics",
    "Mathematical Finance",
    "Journal of Empirical Finance",
    "Ecological Economics",
    # 91-100
    "Journal of Population Economics",
    "Scandinavian Journal of Economics",
    "Entrepreneurship Theory and Practice",
    "European Journal of Operational Research",
    "Journal of Economics & Management Strategy",
    "Journal of the Association of Environmental and Resource Economists",
    # Common abbreviations
    "QJE", "AER", "JPE", "REStud", "JFE", "RFS",
    "REStat", "JEEA", "AEJ",
]
