"""Query parsing for the feed search (no database)."""
from backend.database.feed_search import (
    MAX_QUERY_CHARS,
    MAX_QUERY_TERMS,
    feed_search_clause,
    name_rank_sql,
    parse_query,
)


def test_words_split_into_index_tokens_and_short_title_words():
    terms = parse_query("AI adoption")
    assert [(t.name, t.indexed, t.title_words) for t in terms] == [
        ("AI", (), ("ai",)),
        ("adoption", ("adoption",), ()),
    ]


def test_stopwords_are_dropped_beside_other_words_and_kept_alone():
    assert [t.name for t in parse_query("the effect of tariffs")] == ["effect", "tariffs"]
    assert [t.title_words for t in parse_query("the")] == [("the",)]


def test_hyphenated_word_is_one_term_with_several_tokens():
    (term,) = parse_query("difference-in-differences")
    assert term.indexed == ("difference", "differences")
    assert term.title_words == ("in",)


def test_search_syntax_never_reaches_boolean_mode():
    sql, params = feed_search_clause('+wage* -"minimum" ~x <y> (z) @3')
    boolean = [p for p in params if isinstance(p, str) and p.startswith("+")]
    for expr in boolean:
        assert all(ch.isalnum() or ch in "+* _" for ch in expr), expr
    assert sql.count("%s") == len(params)


def test_numbers_match_exactly_and_are_not_names():
    sql, params = feed_search_clause("2020")
    assert params == ["+2020"]
    assert "authorship" not in sql and "openalex_coauthors" not in sql


def test_query_is_capped_in_length_and_words():
    assert len(parse_query("a" * 500)[0].name) == MAX_QUERY_CHARS
    assert len(parse_query(" ".join(f"word{i}" for i in range(20)))) == MAX_QUERY_TERMS


def test_like_patterns_escape_wildcards():
    _, params = feed_search_clause("Xu%_")
    assert "% Xu\\%\\_%" in params


def test_empty_and_symbol_only_queries():
    assert feed_search_clause(None) is None
    assert feed_search_clause("   ") is None
    assert feed_search_clause("***") == ("FALSE", [])
    assert feed_search_clause("😀") == ("FALSE", [])


def test_name_ranking_only_for_name_like_queries():
    assert name_rank_sql("Li") is None          # no index token
    assert name_rank_sql("2020") is None
    assert name_rank_sql("the") is None
    sql, params = name_rank_sql("Thomas Rieger")
    assert params == ["+thomas +rieger", "+thomas* +rieger*"]
    assert sql.count("%s") == 2
