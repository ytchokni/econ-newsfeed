"""Free-text search over the publication feed: titles, abstracts and authors.

Every query word must match the paper somewhere: a word of its title or
abstract (the ``papers.ft_title_abstract`` FULLTEXT index), the name of a
researcher we track who wrote it (``researchers.ft_name``), or the name of an
OpenAlex co-author. Words may match in different places, so "acemoglu
institutions" finds Acemoglu's papers about institutions.

Index words match by prefix ("wage" finds "wages"), numbers exactly. Words
the index cannot hold (shorter than ``innodb_ft_min_token_size``, such as
"AI" or "IV") match whole words of the title instead; InnoDB stopwords ("the",
"of") are dropped unless the query has nothing else. Abstracts are only ever
read through the index: no ``LIKE '%...%'`` over abstracts.

Matching follows the columns' utf8mb4_unicode_ci collation, so case and
accents are ignored ("muller" finds "Müller"). Every value reaches MySQL as a
parameter, and BOOLEAN MODE expressions are built from word characters only,
so a query cannot inject operators.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from backend.database.search_helpers import FT_MIN_TOKEN_SIZE, escape_like

MAX_QUERY_CHARS = 100
MAX_QUERY_TERMS = 8

# INFORMATION_SCHEMA.INNODB_FT_DEFAULT_STOPWORD (MySQL 8.0). A required
# stopword in BOOLEAN MODE matches nothing, so these never reach MATCH().
INNODB_STOPWORDS = frozenset(
    "a about an are as at be by com de en for from how i in is it la of on or "
    "that the this to was what when where who will with und www".split()
)

_WORD = re.compile(r"\w+")
# Characters around a query word that are search syntax, not part of a name.
_EDGE_SYNTAX = "+-~<>()@*\"'.,;:!?"


@dataclass(frozen=True)
class SearchTerm:
    """One whitespace-separated query word."""

    name: str                       # as typed, minus surrounding syntax: matched against names
    indexed: tuple[str, ...]        # lowercase tokens the FULLTEXT index holds
    title_words: tuple[str, ...]    # tokens it cannot hold: whole words of the title

    @property
    def stopword_only(self) -> bool:
        return not self.indexed and all(t in INNODB_STOPWORDS for t in self.title_words)


def normalize_query(search: str | None) -> str:
    """The query as matched: NFC, surrounding spaces gone, at most MAX_QUERY_CHARS."""
    return unicodedata.normalize("NFC", search or "").strip()[:MAX_QUERY_CHARS]


def parse_query(search: str | None) -> list[SearchTerm]:
    """Split a feed query into terms; words without letters or digits are dropped.

    Stopword-only words ("the", "of") are left out when the query has other
    words, and kept (as whole title words) when it has nothing else.
    """
    terms: list[SearchTerm] = []
    for word in normalize_query(search).replace(",", " ").split():
        tokens = [t.lower() for t in _WORD.findall(word)]
        if not tokens:
            continue
        indexed = tuple(
            t for t in tokens if len(t) >= FT_MIN_TOKEN_SIZE and t not in INNODB_STOPWORDS
        )
        title_words = tuple(t for t in tokens if t not in indexed)
        terms.append(SearchTerm(word.strip(_EDGE_SYNTAX) or word, indexed, title_words))
        if len(terms) == MAX_QUERY_TERMS:
            break
    if any(not t.stopword_only for t in terms):
        terms = [t for t in terms if not t.stopword_only]
    return terms


def _boolean_expr(tokens: tuple[str, ...]) -> str:
    """'+wage* +2020': every token required; words by prefix, numbers exactly."""
    return " ".join(f"+{t}" if t.isdigit() else f"+{t}*" for t in tokens)


def _title_word_pattern(token: str) -> str:
    # Tokens are \w+ only, so they carry no regex syntax of their own.
    return rf"\b{token}\b"


def _term_clause(term: SearchTerm, paper: str) -> tuple[str, list]:
    """SQL for one term: (text match) OR (author match) OR (co-author match)."""
    text_parts: list[str] = []
    params: list = []
    if term.indexed:
        text_parts.append(f"MATCH({paper}.title, {paper}.abstract) AGAINST (%s IN BOOLEAN MODE)")
        params.append(_boolean_expr(term.indexed))
    for token in term.title_words:
        if term.indexed and token in INNODB_STOPWORDS:
            continue  # "in" of "difference-in-differences": the index has the rest
        text_parts.append(f"REGEXP_LIKE({paper}.title, %s, 'i')")
        params.append(_title_word_pattern(token))
    alternatives = ["(" + " AND ".join(text_parts) + ")"]

    # Names: not for stopwords ("the") or numbers ("2020").
    if term.stopword_only or all(t.isdigit() for t in term.indexed + term.title_words):
        return "(" + " OR ".join(alternatives) + ")", params

    # Tracked researchers: through the name index where it can help,
    # otherwise (two-letter names such as Xu or Li) a word-prefix LIKE on the
    # authors of this paper only.
    name_tokens = tuple(t for t in term.indexed if not t.isdigit())
    if name_tokens:
        alternatives.append(
            f"{paper}.id IN (SELECT a_q.publication_id FROM researchers r_q "
            "JOIN authorship a_q ON a_q.researcher_id = r_q.id "
            "WHERE MATCH(r_q.first_name, r_q.last_name) AGAINST (%s IN BOOLEAN MODE) "
            "AND r_q.hidden = FALSE)"
        )
        params.append(_boolean_expr(name_tokens))
    else:
        alternatives.append(
            "EXISTS (SELECT 1 FROM authorship a_q JOIN researchers r_q "
            "ON r_q.id = a_q.researcher_id AND r_q.hidden = FALSE "
            f"WHERE a_q.publication_id = {paper}.id "
            "AND CONCAT(' ', r_q.first_name, ' ', r_q.last_name) LIKE %s ESCAPE '\\\\')"
        )
        params.append(f"% {escape_like(term.name)}%")
    # OpenAlex co-authors: a word of the name starts with the term. Feed
    # papers have a handful each, read through idx_paper_id.
    alternatives.append(
        "EXISTS (SELECT 1 FROM openalex_coauthors oc_q "
        f"WHERE oc_q.paper_id = {paper}.id "
        "AND CONCAT(' ', REPLACE(oc_q.display_name, '-', ' ')) LIKE %s ESCAPE '\\\\')"
    )
    params.append(f"% {escape_like(term.name.replace('-', ' '))}%")
    return "(" + " OR ".join(alternatives) + ")", params


def feed_search_clause(search: str | None, paper: str = "p") -> tuple[str, list] | None:
    """WHERE fragment requiring every query term, or None for an empty query.

    A query with no searchable word ("***") yields a clause that matches
    nothing rather than None, so it never lists the whole feed. ``paper`` is
    the internal alias of the papers table, never a request value.
    """
    if not normalize_query(search):
        return None
    terms = parse_query(search)
    if not terms:
        return "FALSE", []
    clauses, params = [], []
    for term in terms:
        sql, term_params = _term_clause(term, paper)
        clauses.append(sql)
        params.extend(term_params)
    return "(" + " AND ".join(clauses) + ")", params


def _name_tokens(search: str | None) -> tuple[str, ...]:
    if any(t.stopword_only for t in parse_query(search)):
        return ()
    return tuple(
        tok for term in parse_query(search) for tok in term.indexed if not tok.isdigit()
    )


def name_rank_sql(search: str | None, paper: str = "p") -> tuple[str, list] | None:
    """ORDER BY expression putting papers by a researcher named like the query first.

    2: an author has every query word as a whole word of their name, in any
       order ("Thomas Rieger", "rieger thomas")
    1: every query word starts a word of an author's name ("Rieger" -> Riegert)
    0: otherwise; these keep their chronological order

    Each tier is one lookup in the name index, run once per query rather than
    per row. None when the query has no word the name index holds (two-letter
    names, numbers, stopwords): the feed then stays chronological.
    """
    tokens = _name_tokens(search)
    if not tokens:
        return None
    by_name = (
        f"{paper}.id IN (SELECT a_r.publication_id FROM researchers r_r "
        "JOIN authorship a_r ON a_r.researcher_id = r_r.id "
        "WHERE MATCH(r_r.first_name, r_r.last_name) AGAINST (%s IN BOOLEAN MODE) "
        "AND r_r.hidden = FALSE)"
    )
    whole_words = " ".join(f"+{t}" for t in tokens)
    return f"(({by_name}) + ({by_name}))", [whole_words, _boolean_expr(tokens)]
