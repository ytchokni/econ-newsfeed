"""The BibTeX reader behind "Track papers from a .bib file"."""
from backend import bibtex
from backend.bibtex import latex_to_text, parse_bibtex

ZOTERO = r"""
@comment{jabref-meta: databaseType:bibtex;}

@string{jpe = "Journal of Political Economy"}

@article{muller_wages_2024,
	title = {Wages and {Firms} in {M}{\"u}nster: {The} {Role} of \textit{Size}},
	volume = {12},
	journal = jpe,
	author = {M{\"u}ller, J{\"o}rg and Garc{\'\i}a, Ana and {World Bank}},
	year = {2024},
	doi = {10.1086/ABC.123},
	abstract = {A long abstract with {braces} and a = sign, and an "@article" lookalike.},
	file = {Full Text:/Users/x/Zotero/storage/ABC/paper.pdf:application/pdf},
}

@techreport{smith2023,
  title = "Trade " # "Shocks -- and Local {Labor} Markets",
  author = "John Smith and others",
  institution = {NBER},
  url = {https://doi.org/10.3386/W31234.},
  date = {2023-05-01},
}

@misc{notitle,
  author = {Nobody},
}

@book{noauthor_notitle_nodate,
}
"""


def test_reads_zotero_entries():
    entries = parse_bibtex(ZOTERO)
    assert [e.key for e in entries] == ["muller_wages_2024", "smith2023"]
    first, second = entries
    assert first.entry_type == "article"
    assert first.title == "Wages and Firms in Münster: The Role of Size"
    assert first.authors == ["Müller", "García", "World Bank"]
    assert first.year == "2024"
    assert first.doi == "10.1086/abc.123"
    assert second.entry_type == "techreport"
    assert second.title == "Trade Shocks – and Local Labor Markets"
    assert second.authors == ["Smith"]
    assert second.year == "2023"
    assert second.doi == "10.3386/w31234"


def test_one_line_google_scholar_entry_with_parentheses():
    text = "@article(x, title={Immigration and Voting},author={Dustmann, C},year=2019)"
    (entry,) = parse_bibtex(text)
    assert (entry.title, entry.authors, entry.year) == ("Immigration and Voting", ["Dustmann"], "2019")


def test_latex_to_text():
    assert latex_to_text(r"{\'E}cole \& {\ss}trasse") == "École & ßtrasse"
    assert latex_to_text(r"\v{S}koda, Ma\l{}ecki, {\o}stergaard") == "Škoda, Małecki, østergaard"
    assert latex_to_text(r"Does \$1 Matter?") == "Does $1 Matter?"
    assert latex_to_text(r"\emph{Ex ante}~vs.\ ex post---a \c{c}a") == "Ex ante vs. ex post—a ça"


def test_garbage_and_limits(monkeypatch):
    assert parse_bibtex("") == []
    assert parse_bibtex("not bibtex at all { } = ,") == []
    # An unterminated entry does not hang or raise.
    assert parse_bibtex("@article{k, title = {Open") == [bibtex.BibEntry("k", "article", "Open")]
    monkeypatch.setattr(bibtex, "MAX_ENTRIES", 2)
    many = "".join(f"@misc{{k{i}, title={{T{i}}}}}\n" for i in range(5))
    assert len(parse_bibtex(many)) == 2


def test_string_macros_that_double_stay_bounded_and_fast():
    """@string{a1 = a0 # a0}, @string{a2 = a1 # a1}, ... doubles per line:
    unbounded, 572 bytes expanded to 84 MB and 800 bytes to ~20 GB."""
    import time

    lines = ['@string{a0 = "xxxxxxxxxx"}']
    lines += [f"@string{{a{i} = a{i - 1} # a{i - 1}}}" for i in range(1, 60)]
    # Many fields and entries pasting the biggest macro in.
    fields = ", ".join(f"f{i} = a59 # a59" for i in range(200))
    lines += [f"@article{{k{j}, title = a59 # a59, author = a59, {fields}}}" for j in range(50)]
    text = "\n".join(lines)
    assert len(text) < 200_000
    started = time.monotonic()
    entries = parse_bibtex(text)
    assert time.monotonic() - started < 5
    # Entry 0 spends the file's expansion budget; later titles expand to
    # nothing and are skipped as entries without a title.
    assert 1 <= len(entries) <= 50
    assert all(len(e.title) <= bibtex.MAX_VALUE_CHARS for e in entries)
    assert entries[0].title == "x" * bibtex.MAX_VALUE_CHARS


def test_only_needed_fields_are_kept():
    reader = bibtex._Reader("@misc{k, title = {T}, abstract = {long}, file = {x.pdf}}")
    reader.pos = reader.text.index(",") + 1
    assert reader._fields("}", bibtex._KEEP_FIELDS) == {"title": "T"}
