"""Large researcher pages: fetch-size handling, chunked extraction, merging.

Covers the two places big pages used to lose information: the 1 MB fetch cap
(pages rejected and deactivated) and the CONTENT_MAX_CHARS text cut (papers
at the bottom of long lists never extracted).
"""
import os

os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_USER", "test")
os.environ.setdefault("DB_PASSWORD", "test")
os.environ.setdefault("DB_NAME", "test_econ_newsfeed")
os.environ.setdefault("GOOGLE_API_KEY", "test-google-key")
os.environ.setdefault("SCRAPE_API_KEY", "test-key")
os.environ.setdefault("CONTENT_MAX_CHARS", "20000")

import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from backend.pipeline import chunking
from backend.pipeline.chunking import Chunk, chunk_page, html_to_blocks, pack_blocks
from backend.pipeline.html_fetcher import (
    CONTENT_MAX_BYTES, FETCH_MAX_BYTES, HTMLFetcher, ResponseTooLarge, compact_html,
)
from backend.pipeline.publication import (
    ExtractionLLMResult, Publication, PublicationChange, PublicationChangeList,
    PublicationExtraction, PublicationExtractionList, merge_publications,
)

BUDGET = 20000


def _page(body: str) -> str:
    return f"<html><head><title>T</title></head><body><main>{body}</main></body></html>"


def _entry(i: int, pad: int = 0) -> str:
    extra = " lorem" * pad
    return (f"<li>Paper number {i} on trade and labor markets{extra}. "
            f"With Jane Coauthor{i}. Journal of Things {2000 + i % 25}.</li>")


def _text(html: str) -> str:
    return HTMLFetcher.normalize_text(HTMLFetcher.extract_text_content(html))


# ---------------------------------------------------------------------------
# Fetch side: compaction and size caps
# ---------------------------------------------------------------------------

class TestCompactHtml:
    def test_page_within_limit_is_returned_unchanged(self):
        html = _page("<style>p{color:red}</style><svg><path d='M0 0'/></svg><p>Hi</p>")
        assert compact_html(html) is html

    def test_strips_heavy_markup_without_changing_text(self):
        css = "<style>" + ".a{color:red}" * 50_000 + "</style>"
        svg = "<svg viewBox='0 0 1 1'><path d='" + "M0 0 L1 1 " * 20_000 + "'/></svg>"
        img = "<img src='data:image/png;base64," + "A" * 200_000 + "'>"
        attr = "<div data-current-styles='" + "{&quot;x&quot;:1}" * 20_000 + "'>Working Papers</div>"
        body = (css + svg + img + attr + "<!-- " + "c" * 100_000 + " -->"
                + "<p style='" + "color:red;" * 100 + "'><a href='https://x.org/p.pdf'>A Paper</a></p>")
        html = _page(body)
        assert len(html) > CONTENT_MAX_BYTES

        compacted = compact_html(html)

        assert len(compacted.encode()) < 10_000
        assert _text(compacted) == _text(html)
        assert "https://x.org/p.pdf" in compacted
        assert "data:," in compacted

    def test_scripts_kept_when_other_stripping_suffices(self):
        """Google Sites JSON in scripts feeds the feed-event snapshot guard."""
        html = _page("<style>" + "x" * 1_100_000 + "</style><script>var t='A Title';</script><p>Hi</p>")
        compacted = compact_html(html)
        assert "<script>var t='A Title';</script>" in compacted

    def test_scripts_dropped_when_still_too_large(self):
        html = _page("<script>" + "x" * 1_100_000 + "</script><noscript>no</noscript><p>Hi</p>")
        compacted = compact_html(html)
        assert "<script" not in compacted and "<noscript" not in compacted
        assert _text(compacted) == _text(html)

    @pytest.mark.parametrize("opener", ["<!--", "<style>", "<svg>", "<script>"])
    def test_unterminated_blocks_compact_in_linear_time(self, opener):
        """S3: lazy regexes rescanned to the end per unterminated opener
        (32k '<!--' in a 1 MB page took 96 s)."""
        import time
        filler = "<p>Paper text.</p>" * 60_000
        html = _page(filler + (opener + " x ") * 10_000)
        assert len(html) > CONTENT_MAX_BYTES
        start = time.perf_counter()
        compacted = compact_html(html)
        assert time.perf_counter() - start < 1.0
        assert "Paper text." in compacted

    def test_many_comments_with_late_svg_stay_linear(self):
        import time
        html = _page("<!-- c -->a" * 100_000 + "<svg><path d='M0'/></svg>" + "<style>" + "x" * 1_000_000 + "</style>")
        start = time.perf_counter()
        compacted = compact_html(html)
        assert time.perf_counter() - start < 1.0
        assert "<!--" not in compacted and "<svg" not in compacted and "a" * 3 in compacted

    def test_block_strip_respects_tag_names_and_case(self):
        from backend.pipeline.html_fetcher import _strip_blocks, _STYLE_BLOCKS
        html = "<svgfoo>keep</svgfoo><SVG viewBox='0'>drop</SVG >after<style>x</style>"
        assert _strip_blocks(html, _STYLE_BLOCKS) == "<svgfoo>keep</svgfoo>after"

    def test_unterminated_block_runs_to_end_of_page(self):
        from backend.pipeline.html_fetcher import _strip_blocks, _COMMENT_BLOCK
        assert _strip_blocks("before<!-- never closed <p>x</p>", (_COMMENT_BLOCK,)) == "before"

    def test_data_uri_strip_does_not_eat_following_text(self):
        html = _page("<p>data:image/png;base64,AAAA and the title</p>" + "<style>" + "x" * 1_100_000 + "</style>")
        assert "and the title" in _text(compact_html(html))


def _stream_response(body: bytes, headers=None):
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = headers or {}
    resp.iter_content.return_value = iter([body[i:i + 65536] for i in range(0, len(body), 65536)])
    resp.apparent_encoding = "utf-8"
    type(resp).text = property(lambda self: self._content.decode("utf-8"))
    return resp


def _fetch(resp):
    session = MagicMock()
    session.get.return_value = resp
    with patch.object(HTMLFetcher, "_rate_limit"), \
         patch.object(HTMLFetcher, "_get_session", return_value=session):
        result = HTMLFetcher.fetch_html("https://example.com")
    return result, session


class TestFetchHtmlSizes:
    def test_streams_with_stream_true_and_closes_response(self):
        resp = _stream_response(b"<html><p>Hello</p></html>")
        result, session = _fetch(resp)
        assert result == "<html><p>Hello</p></html>"
        assert session.get.call_args.kwargs["stream"] is True
        resp.close.assert_called_once()

    def test_bloated_page_over_old_cap_is_compacted_and_accepted(self):
        """1.2 MB of inline CSS used to deactivate the URL; now it is stored."""
        html = _page("<style>" + ".a{b:c}" * 200_000 + "</style><ul>" + _entry(1) + "</ul>")
        assert len(html) > CONTENT_MAX_BYTES
        result, _ = _fetch(_stream_response(html.encode()))
        assert result is not None
        assert len(result.encode()) <= CONTENT_MAX_BYTES
        assert "Paper number 1" in result

    def test_declared_length_over_download_cap_rejected_without_reading(self):
        resp = _stream_response(b"", headers={"Content-Length": str(FETCH_MAX_BYTES + 1)})
        with pytest.raises(ResponseTooLarge):
            _fetch(resp)
        resp.iter_content.assert_not_called()
        resp.close.assert_called_once()

    def test_text_still_too_large_after_compaction_rejected(self):
        html = _page("<p>" + "word " * 250_000 + "</p>")
        with pytest.raises(ResponseTooLarge):
            _fetch(_stream_response(html.encode()))

    def test_curl_filesize_exceeded_raises_too_large(self):
        completed = SimpleNamespace(returncode=63, stdout=b"", stderr=b"Maximum file size exceeded")
        with patch("backend.pipeline.html_fetcher.subprocess.run", return_value=completed):
            with pytest.raises(ResponseTooLarge):
                HTMLFetcher._fetch_with_curl("https://example.com")

    def test_curl_body_is_compacted(self):
        html = _page("<style>" + "x" * 1_100_000 + "</style><p>Body</p>")
        completed = SimpleNamespace(
            returncode=0, stdout=html.encode() + b"\n__econ_newsfeed_http_status__=200", stderr=b"")
        with patch("backend.pipeline.html_fetcher.subprocess.run", return_value=completed):
            result = HTMLFetcher._fetch_with_curl("https://example.com")
        assert "<style" not in result and "Body" in result


class TestFullTextStored:
    def test_text_beyond_content_max_chars_is_stored_and_hashed(self):
        html = _page("<ul>" + "".join(_entry(i) for i in range(400)) + "</ul>")
        full = _text(html)
        assert len(full) > BUDGET
        with patch.object(HTMLFetcher, "_was_fetched_recently", return_value=False), \
             patch.object(HTMLFetcher, "validate_url_with_pin", return_value=(True, "1.2.3.4")), \
             patch.object(HTMLFetcher, "is_allowed_by_robots", return_value=True), \
             patch.object(HTMLFetcher, "fetch_html", return_value=html), \
             patch("backend.pipeline.html_fetcher.record_url_fetch_success"), \
             patch.object(HTMLFetcher, "has_text_changed", return_value=True), \
             patch.object(HTMLFetcher, "save_text") as save:
            assert HTMLFetcher.fetch_and_save_if_changed(1, "https://example.com", 2)
        _, text, text_hash, _ = save.call_args.args[:4]
        assert text == full
        assert text_hash == HTMLFetcher.hash_text_content(full)
        assert "Paper number 399" in text


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------

class TestChunkPage:
    def test_page_within_budget_is_one_unchanged_chunk(self):
        assert chunk_page("short text", "<p>ignored</p>", BUDGET) == [Chunk("short text")]

    def test_long_list_splits_between_entries_only(self):
        html = _page("<h2>Working Papers</h2><ul>" + "".join(_entry(i) for i in range(500)) + "</ul>")
        text = _text(html)
        chunks = chunk_page(text, html, BUDGET)

        assert len(chunks) > 1
        assert all(len(c.text) <= BUDGET for c in chunks)
        positions = []
        for i in range(500):
            entry = HTMLFetcher.normalize_text(re.sub(r"<[^>]+>", "", _entry(i)))
            holders = [n for n, c in enumerate(chunks) if entry in c.text]
            assert 1 <= len(holders) <= 2, i  # whole somewhere; repeated at most at a seam
            positions.append(holders[0])
        assert positions == sorted(positions)  # page order kept
        overlap = sum(len(c.text) for c in chunks) - len(text)
        assert 0 <= overlap <= (len(chunks) - 1) * 1001

    def test_chunks_carry_section_heading(self):
        html = _page(
            "<h2>Publications</h2><ul>" + "".join(_entry(i) for i in range(150)) + "</ul>"
            "<h2>Working Papers</h2><ul>" + "".join(_entry(i) for i in range(150, 450)) + "</ul>"
            "<h2>Teaching</h2><p>" + "Course notes. " * 1500 + "</p>")
        chunks = chunk_page(_text(html), html, BUDGET)
        mid_working = [c for c in chunks if "Paper number 400" in c.text][0]
        assert mid_working.section == "Working Papers"
        # The non-publication heading "Teaching" ends the Working Papers section.
        assert "Course notes" in chunks[-1].text and chunks[-1].section is None
        assert chunks[0].section is None

    def test_breaks_early_before_section_title_not_paper_title(self):
        papers = "".join(f"<h3>Paper title {i} about things</h3><p>Abstract {'x' * 300}</p>" for i in range(40))
        html = _page("<h2>Working Papers</h2>" + papers + "<h2>Work in Progress</h2>" + papers)
        chunks = chunk_page(_text(html), html, BUDGET)
        assert any(c.text.startswith("Work in Progress") for c in chunks)
        # Paper-title headings never become the section context.
        assert all(c.section in (None, "Working Papers", "Work in Progress") for c in chunks)

    def test_bold_paragraph_counts_as_section_title(self):
        html = _page("<p><b>Working Papers</b></p><ul>" + "".join(_entry(i) for i in range(400)) + "</ul>")
        chunks = chunk_page(_text(html), html, BUDGET)
        assert chunks[-1].section == "Working Papers"

    def test_oversized_block_splits_between_lines_with_overlap(self):
        lines = [f"Title {i} of a long paper. Authors {i}. Venue {i}." for i in range(1200)]
        html = _page("<p>" + "<br>".join(lines) + "</p>")
        chunks = chunk_page(_text(html), html, BUDGET)
        assert len(chunks) > 1
        assert all(len(c.text) <= BUDGET for c in chunks)
        for line in lines:
            assert any(line in c.text for c in chunks), line
        # The seam repeats the last lines of the previous piece.
        tail = chunks[0].text[-200:].split(". ")[-1]
        assert tail in chunks[1].text

    @pytest.mark.parametrize("layout", ["li", "div"])
    def test_entry_split_into_blocks_is_whole_in_some_chunk(self, layout):
        """S2: title and venue in separate blocks must not be separated by a
        seam in every chunk that contains them."""
        def entry(i):
            title = f"Paper title {i} on wages and trade {'x' * 40}"
            venue = f"Accepted at Journal {i}, 2026"
            if layout == "li":
                return f"<li><p>{title}</p><p>{venue}</p></li>"
            return f"<div><div>{title}</div><div>{venue}</div></div>"
        wrap = ("<ul>{}</ul>" if layout == "li" else "{}")
        html = _page(wrap.format("".join(entry(i) for i in range(400))))
        chunks = chunk_page(_text(html), html, 5000)
        assert len(chunks) > 5
        for i in range(400):
            whole = f"Paper title {i} on wages and trade {'x' * 40} Accepted at Journal {i}, 2026"
            assert any(whole in c.text for c in chunks), i

    def test_no_carry_across_section_seam(self):
        html = _page("<h2>Working Papers</h2><ul>" + "".join(_entry(i) for i in range(170)) + "</ul>"
                     "<h2>Work in Progress</h2><ul>" + "".join(_entry(i) for i in range(170, 230)) + "</ul>")
        chunks = chunk_page(_text(html), html, BUDGET)
        assert len(chunks) == 2
        wip = [c for c in chunks if "Work in Progress" in c.text][0]
        assert wip.text.startswith("Work in Progress")

    def test_single_huge_line_is_hard_split(self):
        line = " ".join(f"w{i}" for i in range(20000))
        chunks = chunk_page(line, None, BUDGET)
        assert all(len(c.text) <= BUDGET for c in chunks)
        words = set(" ".join(c.text for c in chunks).split())
        assert words == set(line.split())

    def test_text_only_page_splits_on_sentences(self):
        text = " ".join(f"Sentence number {i} is here." for i in range(2000))
        chunks = chunk_page(text, None, BUDGET)
        assert len(chunks) > 1 and all(len(c.text) <= BUDGET for c in chunks)
        for i in range(2000):
            assert any(f"Sentence number {i} is here." in c.text for c in chunks), i

    def test_chunk_limit_drops_and_logs_the_rest(self, caplog):
        html = _page("<ul>" + "".join(_entry(i, pad=50) for i in range(400)) + "</ul>")
        with caplog.at_level("WARNING"):
            chunks = chunk_page(_text(html), html, BUDGET, max_chunks=2)
        assert len(chunks) == 2
        assert "extraction chunks" in caplog.text

    def test_blocks_exclude_site_chrome(self):
        html = ("<html><body><nav>Home Research CV</nav><main><p>Paper A</p></main>"
                "<footer>Copyright</footer><script>x</script></body></html>")
        assert [b.text for b in html_to_blocks(html)] == ["Paper A"]

    def test_pack_blocks_empty(self):
        assert pack_blocks([], BUDGET) == []


# ---------------------------------------------------------------------------
# Extraction and merging
# ---------------------------------------------------------------------------

def _pub(title, **kw):
    base = dict(title=title, authors=[["Jane", "Doe"]], year=None, venue=None, status=None,
                draft_url=None, abstract=None, status_evidence=None, authors_evidence=None)
    base.update(kw)
    return base


class TestMergePublications:
    def test_duplicate_titles_merge_to_fuller_record_in_page_order(self):
        pubs = [_pub("Trade and Jobs"), _pub("Other Paper"),
                _pub("Trade and jobs.", year="2020", venue="AER")]
        merged = merge_publications(pubs)
        assert [p["title"] for p in merged] == ["Trade and jobs.", "Other Paper"]
        assert merged[0]["venue"] == "AER"

    def test_missing_fields_filled_but_status_keeps_its_evidence(self):
        a = _pub("Trade and Jobs", year="2020", venue="AER", abstract="Long abstract")
        b = _pub("Trade and Jobs", status="revise_and_resubmit", status_evidence="Trade and Jobs R&R")
        merged = merge_publications([a, b])
        assert len(merged) == 1
        assert merged[0]["abstract"] == "Long abstract"
        assert merged[0]["status"] == "revise_and_resubmit"
        assert merged[0]["status_evidence"] == "Trade and Jobs R&R"

    def test_tie_prefers_status_with_evidence(self):
        """On equal richness the status backed by an evidence quote wins,
        whichever chunk returned it first."""
        bare = _pub("Trade and Jobs", year="2024", status="working_paper")
        backed = _pub("Trade and Jobs", year="2024", status="accepted",
                      status_evidence="Trade and Jobs. Accepted at the AER")
        for order in ([bare, backed], [backed, bare]):
            merged = merge_publications(order)
            assert len(merged) == 1
            assert merged[0]["status"] == "accepted"
            assert merged[0]["status_evidence"] == "Trade and Jobs. Accepted at the AER"

    def test_tie_without_evidence_prefers_venue(self):
        no_venue = _pub("Trade and Jobs", year="2024", status="working_paper", abstract="A")
        with_venue = _pub("Trade and Jobs", status="accepted", venue="AER", abstract="A")
        for order in ([no_venue, with_venue], [with_venue, no_venue]):
            assert merge_publications(order)[0]["status"] == "accepted"

    def test_richer_record_still_wins_over_evidence(self):
        backed = _pub("Trade and Jobs", status="accepted", status_evidence="Trade and Jobs accepted")
        fuller = _pub("Trade and Jobs", status="working_paper", year="2024", venue="NBER WP",
                      abstract="Long abstract")
        assert merge_publications([backed, fuller])[0]["status"] == "working_paper"

    def test_key_fields_keep_change_types_apart(self):
        changes = [dict(_pub("Paper"), change_type="new_paper"),
                   dict(_pub("Paper"), change_type="status_change")]
        assert len(merge_publications(changes, key_fields=("change_type",))) == 2


def _llm_result(titles):
    pubs = [PublicationExtraction(title=t, authors=[["Jane", "Doe"]], year="2020",
                                  venue=None, status="working_paper", draft_url=None, abstract=None)
            for t in titles]
    return SimpleNamespace(parsed=PublicationExtractionList(publications=pubs), usage=None, retry_after=None, truncated=False, provider_error=False)


class TestChunkedExtraction:
    def _chunks(self):
        return [Chunk("Working Papers Alpha Paper on Trade. Beta Paper on Labor.", None),
                Chunk("Beta Paper on Labor. Gamma Paper on Growth.", "Working Papers")]

    def test_one_call_per_chunk_merged_and_paced(self):
        results = [_llm_result(["Alpha Paper on Trade", "Beta Paper on Labor"]),
                   _llm_result(["Beta Paper on Labor", "Gamma Paper on Growth"])]
        with patch("backend.pipeline.publication.extract_json", side_effect=results) as ej, \
             patch("backend.pipeline.publication.time.sleep") as sleep, \
             patch("backend.pipeline.publication.log_llm_usage"):
            result = Publication.try_extract_publications("unused", "https://x.org", chunks=self._chunks())

        assert ej.call_count == 2
        assert sleep.call_count == 1
        assert [p["title"] for p in result.pubs] == [
            "Alpha Paper on Trade", "Beta Paper on Labor", "Gamma Paper on Growth"]
        second_prompt = ej.call_args_list[1].args[0]
        assert "This is part 2 of 2" in second_prompt
        assert '"Working Papers"' in second_prompt

    def test_titles_verified_against_their_own_chunk(self):
        """A title the model invents from another part of the page is dropped."""
        results = [_llm_result(["Alpha Paper on Trade"]), _llm_result(["Alpha Paper on Trade Again"])]
        with patch("backend.pipeline.publication.extract_json", side_effect=results), \
             patch("backend.pipeline.publication.time.sleep"), \
             patch("backend.pipeline.publication.log_llm_usage"):
            result = Publication.try_extract_publications("unused", "https://x.org", chunks=self._chunks())
        assert [p["title"] for p in result.pubs] == ["Alpha Paper on Trade"]

    def test_failed_chunk_fails_page(self):
        failed = SimpleNamespace(parsed=None, usage=None, retry_after=None, truncated=False, provider_error=False)
        with patch("backend.pipeline.publication.extract_json",
                   side_effect=[_llm_result(["Alpha Paper on Trade"]), failed]), \
             patch("backend.pipeline.publication.time.sleep"), \
             patch("backend.pipeline.publication.log_llm_usage"):
            result = Publication.try_extract_publications("unused", "https://x.org", chunks=self._chunks())
        assert result.pubs is None

    def test_rate_limited_chunk_is_retried_once_in_page(self):
        limited = SimpleNamespace(parsed=None, usage=None, retry_after=11.0, truncated=False, provider_error=False)
        results = [_llm_result(["Alpha Paper on Trade"]), limited, _llm_result(["Gamma Paper on Growth"])]
        with patch("backend.pipeline.publication.extract_json", side_effect=results) as ej, \
             patch("backend.pipeline.publication.time.sleep") as sleep, \
             patch("backend.pipeline.publication.log_llm_usage"):
            result = Publication.try_extract_publications("unused", "https://x.org", chunks=self._chunks())
        assert ej.call_count == 3
        assert 11.0 in [c.args[0] for c in sleep.call_args_list]
        assert [p["title"] for p in result.pubs] == ["Alpha Paper on Trade", "Gamma Paper on Growth"]

    def test_long_rate_limit_fails_page_for_worker_backoff(self):
        limited = SimpleNamespace(parsed=None, usage=None, retry_after=600.0, truncated=False, provider_error=False)
        with patch("backend.pipeline.publication.extract_json",
                   side_effect=[_llm_result(["Alpha Paper on Trade"]), limited]) as ej, \
             patch("backend.pipeline.publication.time.sleep"), \
             patch("backend.pipeline.publication.log_llm_usage"):
            result = Publication.try_extract_publications("unused", "https://x.org", chunks=self._chunks())
        assert ej.call_count == 2
        assert result.pubs is None and result.retry_after == 600.0

    def test_single_chunk_prompt_is_unchanged(self):
        prompt = Publication.build_extraction_prompt("Some text", "https://x.org")
        assert "part" not in prompt.split("For each publication")[0]
        with patch("backend.pipeline.publication.extract_json", return_value=_llm_result([])) as ej, \
             patch("backend.pipeline.publication.log_llm_usage"):
            Publication.try_extract_publications("Some text", "https://x.org", chunks=[Chunk("Some text")])
        assert ej.call_args.args[0] == prompt


class TestDiffOnLongPages:
    def _long(self, n, changed=None):
        entries = [f"Paper number {i} on trade and labor markets. With Jane Coauthor{i}." for i in range(n)]
        if changed is not None:
            entries[changed] = f"Brand new paper {changed} about growth. With New Coauthor."
        return " ".join(entries)

    def test_short_pages_keep_single_legacy_prompt(self):
        old, new = "Paper A. Paper B.", "Paper A. Paper B. Paper C."
        assert Publication._diff_prompts(old, new, "u") == [
            Publication.build_diff_extraction_prompt(old, new, "u")]

    def test_long_page_sends_only_changed_sections(self):
        old, new = self._long(600), self._long(600, changed=599)
        prompts = Publication._diff_prompts(old, new, "u")
        assert len(prompts) == 1
        assert "Brand new paper 599" in prompts[0]
        assert len(prompts[0]) < 20000

    def test_long_rewrite_requests_full_extraction(self):
        old = self._long(600)
        new = " ".join(f"Completely different entry {i} here." for i in range(1500))
        assert Publication._diff_prompts(old, new, "u") is None
        with patch("backend.pipeline.publication.extract_json") as ej:
            result = Publication.try_extract_changes(old, new, "u")
        assert result.needs_full_extraction and result.pubs is None
        ej.assert_not_called()

    def test_large_diff_split_into_parts_within_budget(self):
        hunks = "".join(f"@@ -{i},1 +{i},1 @@\n-old line {i} {'x' * 300}\n+new line {i} {'y' * 300}\n"
                        for i in range(200))
        diff = "--- OLD\n+++ NEW\n" + hunks
        parts = Publication._split_diff(diff, 20000)
        assert len(parts) > 1
        assert all(len(p) <= 20000 and p.startswith("--- OLD\n+++ NEW\n") for p in parts)
        body = "".join(p[len("--- OLD\n+++ NEW\n"):] for p in parts)
        assert body == hunks

    def test_over_long_diff_line_is_split_not_cut(self):
        diff = "--- OLD\n+++ NEW\n@@ -1 +1 @@\n+" + "z" * 50_000 + "\n"
        parts = Publication._split_diff(diff, 20000)
        assert all(len(p) <= 20000 for p in parts)
        assert sum(p.count("z") for p in parts) == 50_000
        assert all("\n@@ -1 +1 @@\n+" in p for p in parts)

    def test_multi_part_diff_results_are_merged(self):
        change = PublicationChange(change_type="new_paper", title="Brand new paper about growth",
                                   authors=[["New", "Coauthor"]], year=None, venue=None,
                                   status="working_paper", draft_url=None, abstract=None)
        reply = SimpleNamespace(parsed=PublicationChangeList(changes=[change]), usage=None, retry_after=None, truncated=False, provider_error=False)
        with patch.object(Publication, "_diff_prompts", return_value=["p1", "p2"]), \
             patch("backend.pipeline.publication.extract_json", side_effect=[reply, reply]) as ej, \
             patch("backend.pipeline.publication.time.sleep"):
            result = Publication.try_extract_changes(
                "old", "Brand new paper about growth. With New Coauthor.", "u")
        assert ej.call_count == 2
        assert len(result.pubs) == 1


def _extraction_patches(text, previous_text, raw_html, untruncated=False):
    payload = {"content": None, "raw_html": raw_html, "content_hash": "h1",
               "timestamp": None, "extracted_at": "2026-01-01",
               "extracted_untruncated": untruncated}
    return {
        "payload": patch("backend.pipeline.extraction.HTMLFetcher.get_extraction_payload", return_value=payload),
        "prev": patch("backend.pipeline.extraction.HTMLFetcher.get_previous_text", return_value=previous_text),
        "mark": patch("backend.pipeline.extraction.HTMLFetcher.mark_extracted"),
        "persist": patch("backend.pipeline.extraction.persist_extraction"),
    }


class TestExtractOneUrlLongPages:
    HTML = _page("<h2>Working Papers</h2><ul>" + "".join(_entry(i) for i in range(500)) + "</ul>")

    def _run(self, previous_text, try_extract=None, try_changes=None, untruncated=False):
        from backend.pipeline.extraction import extract_one_url
        patches = _extraction_patches(_text(self.HTML), previous_text, self.HTML, untruncated)
        patches["try_extract"] = patch(
            "backend.pipeline.extraction.Publication.try_extract_publications",
            return_value=try_extract or ExtractionLLMResult(pubs=[_pub("Paper number 499 on trade")]))
        patches["try_changes"] = patch(
            "backend.pipeline.extraction.Publication.try_extract_changes",
            return_value=try_changes or ExtractionLLMResult(pubs=[]))
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url({"id": 1, "researcher_id": 2, "url": "https://x.org", "page_type": "PUBLICATIONS"})
        finally:
            for p in patches.values():
                p.stop()
        return outcome, mocks

    def test_unchanged_long_page_is_backfilled_as_seed_in_chunks(self):
        """The hash of a long page changes once (full text is now hashed);
        its never-extracted tail is saved without feed events."""
        outcome, mocks = self._run(previous_text=_text(self.HTML))
        assert outcome.status == "extracted"
        chunks = mocks["try_extract"].call_args.kwargs["chunks"]
        assert len(chunks) > 1
        assert any("Paper number 499" in c.text for c in chunks)
        assert mocks["persist"].call_args.kwargs["is_seed"] is True
        mocks["try_changes"].assert_not_called()
        mocks["mark"].assert_called_once_with(1, "h1")

    def test_long_page_with_only_noise_changes_is_still_backfilled(self):
        """The insignificant-change skip (spacing/counters) must not hide the
        backfill of a previously truncated page: the backfill check runs first."""
        html = self.HTML.replace("</ul>", "</ul><p>Visitors: 42</p>")
        from backend.pipeline.extraction import extract_one_url
        patches = _extraction_patches(_text(html), _text(self.HTML.replace("</ul>", "</ul><p>Visitors: 41</p>")), html)
        patches["try_extract"] = patch(
            "backend.pipeline.extraction.Publication.try_extract_publications",
            return_value=ExtractionLLMResult(pubs=[_pub("Paper number 499 on trade")]))
        patches["try_changes"] = patch("backend.pipeline.extraction.Publication.try_extract_changes")
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url({"id": 1, "researcher_id": 2, "url": "https://x.org",
                                       "page_type": "PUBLICATIONS"})
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.status == "extracted"
        chunks = mocks["try_extract"].call_args.kwargs["chunks"]
        assert any("Paper number 499" in c.text for c in chunks)
        assert mocks["persist"].call_args.kwargs["is_seed"] is True
        mocks["try_changes"].assert_not_called()

    def test_long_page_with_only_noise_changes_and_full_extraction_is_skipped(self):
        html = self.HTML.replace("</ul>", "</ul><p>Visitors: 42</p>")
        from backend.pipeline.extraction import extract_one_url
        patches = _extraction_patches(_text(html), _text(self.HTML.replace("</ul>", "</ul><p>Visitors: 41</p>")),
                                      html, untruncated=True)
        patches["try_extract"] = patch("backend.pipeline.extraction.Publication.try_extract_publications")
        patches["try_changes"] = patch("backend.pipeline.extraction.Publication.try_extract_changes")
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url({"id": 1, "researcher_id": 2, "url": "https://x.org",
                                       "page_type": "PUBLICATIONS"})
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.status == "empty"
        mocks["try_extract"].assert_not_called()
        mocks["try_changes"].assert_not_called()

    def test_first_extraction_of_long_page_is_not_truncated(self):
        outcome, mocks = self._run(previous_text=None)
        text_arg = mocks["try_extract"].call_args.args[0]
        assert "Paper number 499" in text_arg
        assert mocks["persist"].call_args.kwargs["is_seed"] is False

    def test_unchanged_long_page_backfills_only_once(self):
        outcome, mocks = self._run(previous_text=_text(self.HTML), untruncated=True)
        assert outcome.status == "empty"
        mocks["try_extract"].assert_not_called()

    def test_changed_long_page_with_unextracted_tail_is_extracted_in_full(self):
        """S1: a diff would send only the changed hunks, and the never-extracted
        tail would stay missing for good."""
        previous = _text(self.HTML).replace("Paper number 3 on", "Paper number 3 about")
        outcome, mocks = self._run(previous_text=previous)
        assert outcome.status == "extracted"
        mocks["try_changes"].assert_not_called()
        chunks = mocks["try_extract"].call_args.kwargs["chunks"]
        assert any("Paper number 499" in c.text for c in chunks)
        assert mocks["persist"].call_args.kwargs["is_seed"] is False

    def test_changed_long_page_already_untruncated_uses_diff(self):
        previous = _text(self.HTML).replace("Paper number 3 on", "Paper number 3 about")
        outcome, mocks = self._run(previous_text=previous, untruncated=True)
        mocks["try_changes"].assert_called_once()
        mocks["try_extract"].assert_not_called()

    def test_long_rewrite_falls_back_to_non_seed_chunked_extraction(self):
        outcome, mocks = self._run(
            previous_text="An entirely different old page.", untruncated=True,
            try_changes=ExtractionLLMResult(pubs=None, needs_full_extraction=True))
        assert outcome.status == "extracted"
        assert len(mocks["try_extract"].call_args.kwargs["chunks"]) > 1
        assert mocks["persist"].call_args.kwargs["is_seed"] is False

    def test_unchanged_short_page_still_skips_llm(self):
        from backend.pipeline.extraction import extract_one_url
        html = _page("<p>Short page</p>")
        patches = _extraction_patches(_text(html), _text(html), html)
        patches["try_extract"] = patch("backend.pipeline.extraction.Publication.try_extract_publications")
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url({"id": 1, "researcher_id": 2, "url": "https://x.org", "page_type": "PUBLICATIONS"})
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.status == "empty"
        mocks["try_extract"].assert_not_called()


def test_chunk_limit_default_covers_sampled_pages():
    """The longest sampled page (141k chars) needs 8 chunks."""
    assert chunking.EXTRACTION_MAX_CHUNKS >= 8


# ---------------------------------------------------------------------------
# Output cut off at max_tokens (audit: pages retried 50-60 times)
# ---------------------------------------------------------------------------

_CUT_OFF = SimpleNamespace(parsed=None, usage=None, retry_after=None, truncated=True, provider_error=False)


class TestTruncatedOutput:
    TEXT = " ".join(f"Paper title number {i} about growth and trade." for i in range(200))

    def test_cut_off_page_is_split_and_merged(self):
        results = [_CUT_OFF, _llm_result(["Paper title number 1 about growth and trade"]),
                   _llm_result(["Paper title number 150 about growth and trade"])]
        with patch("backend.pipeline.publication.extract_json", side_effect=results) as ej, \
             patch("backend.pipeline.publication.time.sleep"), \
             patch("backend.pipeline.publication.log_llm_usage"):
            result = Publication.try_extract_publications(self.TEXT, "https://x.org")
        assert ej.call_count == 3
        halves = [c.args[0].split("Content:\n", 1)[1] for c in ej.call_args_list[1:]]
        assert all(len(h) < len(self.TEXT) * 0.6 for h in halves)
        assert " ".join(halves) == self.TEXT
        assert [p["title"] for p in result.pubs] == [
            "Paper title number 1 about growth and trade", "Paper title number 150 about growth and trade"]

    def test_splitting_stops_after_two_levels(self):
        with patch("backend.pipeline.publication.extract_json", return_value=_CUT_OFF) as ej, \
             patch("backend.pipeline.publication.time.sleep"), \
             patch("backend.pipeline.publication.log_llm_usage"):
            result = Publication.try_extract_publications(self.TEXT, "https://x.org")
        assert result.pubs is None and result.truncated
        assert ej.call_count == 3  # whole page, first half (cut off), its first quarter (cut off)

    def test_diff_uses_full_output_budget(self):
        reply = SimpleNamespace(parsed=PublicationChangeList(changes=[]), usage=None,
                                retry_after=None, truncated=False)
        with patch("backend.pipeline.publication.extract_json", return_value=reply) as ej:
            Publication.try_extract_changes("Paper A.", "Paper A. Paper B.", "u")
        assert ej.call_args.kwargs["max_tokens"] == 32000

    def test_cut_off_diff_falls_back_to_full_extraction(self):
        with patch("backend.pipeline.publication.extract_json", return_value=_CUT_OFF) as ej:
            result = Publication.try_extract_changes("Paper A.", "Paper A. Paper B.", "u")
        assert result.needs_full_extraction and result.pubs is None
        assert ej.call_count == 1

    def test_extract_one_url_runs_full_extraction_after_cut_off_diff(self):
        from backend.pipeline.extraction import extract_one_url
        html = _page("<p>Paper A. Paper B.</p>")
        patches = _extraction_patches(_text(html), "Paper A.", html)
        patches["changes"] = patch("backend.pipeline.extraction.Publication.try_extract_changes",
                                   return_value=ExtractionLLMResult(pubs=None, needs_full_extraction=True))
        patches["full"] = patch("backend.pipeline.extraction.Publication.try_extract_publications",
                                return_value=ExtractionLLMResult(pubs=[_pub("Paper B")]))
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url({"id": 1, "researcher_id": 2, "url": "https://x.org",
                                       "page_type": "PUBLICATIONS"})
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.status == "extracted"
        mocks["full"].assert_called_once()
        assert mocks["persist"].call_args.kwargs["is_seed"] is False


def _author_result(title, authors):
    pub = PublicationExtraction(title=title, authors=authors, year="2025", venue="Economics Letters",
                                status="published", draft_url=None, abstract=None)
    return SimpleNamespace(parsed=PublicationExtractionList(publications=[pub]), usage=None,
                           retry_after=None, truncated=False, provider_error=False)


_TIMED_OUT = SimpleNamespace(parsed=None, usage=None, retry_after=None, truncated=True,
                             provider_error=False, timed_out=True)


class TestOversizedPrompt:
    """A part refused as larger than the per-minute input quota is split like a
    cut-off answer; one too short to split fails as this page's failure."""
    _REFUSED = SimpleNamespace(parsed=None, usage=None, retry_after=None, truncated=False,
                               provider_error=False, oversized=True)

    def _run(self, results, text):
        with patch("backend.pipeline.publication.extract_json", side_effect=results) as ej, \
             patch("backend.pipeline.publication.time.sleep"), \
             patch("backend.pipeline.publication.log_llm_usage"):
            result = Publication.try_extract_publications(text, "https://x.org")
        return result, ej.call_count

    def test_refused_part_is_split_in_halves(self):
        text = "Paper title one, Jane Doe, 2020. " * 200
        result, calls = self._run([self._REFUSED, _llm_result([]), _llm_result([])], text)
        assert calls == 3 and result.pubs == []

    def test_refused_short_part_fails_without_retry_after(self):
        result, calls = self._run([self._REFUSED], "Paper title one, Jane Doe, 2020.")
        assert calls == 1
        assert result.pubs is None and result.retry_after is None


class TestEscapeLoopRetry:
    """Gemma can write a name's letter as a \\u escape and repeat it until the
    call times out (13 Dec 2026: "R\\u00F6\\u00F6..." for Rößler). Splitting
    never gets past the name; the same text with ASCII letters does."""
    TEXT = ("2025 Economics Letters Geopolitical risk and euro area bank CDS spreads "
            "Dieckelmann, D., Larkou, C., Pancaro, C., and Rößler, D. "
            "2022 The European Journal of Finance Bank funding costs and solvency "
            "Arnould, G., Pancaro, C., and Żochowski, D.")

    def _run(self, results, text=None):
        with patch("backend.pipeline.publication.extract_json", side_effect=results) as ej, \
             patch("backend.pipeline.publication.time.sleep"), \
             patch("backend.pipeline.publication.log_llm_usage"):
            result = Publication.try_extract_publications(text or self.TEXT, "https://x.org")
        return result, [c.args[0].split("Content:\n", 1)[1] for c in ej.call_args_list]

    def test_short_part_that_times_out_is_retried_in_ascii_and_spelling_restored(self):
        result, sent = self._run([_TIMED_OUT, _author_result(
            "Geopolitical risk and euro area bank CDS spreads",
            [["D.", "Dieckelmann"], ["C.", "Pancaro"], ["D.", "Rossler"], ["D.", "Zochowski"]])])
        assert len(sent) == 2
        assert "Rößler" in sent[0]
        assert "Rossler" in sent[1] and "Zochowski" in sent[1] and "ö" not in sent[1]
        assert result.pubs[0]["authors"] == [
            ["D.", "Dieckelmann"], ["C.", "Pancaro"], ["D.", "Rößler"], ["D.", "Żochowski"]]

    def test_ascii_retry_that_times_out_again_falls_back_to_halves(self):
        text = " ".join([self.TEXT] * 9)  # long enough to split (_MIN_SPLIT_CHARS)
        result, sent = self._run([_TIMED_OUT, _TIMED_OUT,
                                  _author_result("Geopolitical risk and euro area bank CDS spreads", [["D.", "Dieckelmann"]]),
                                  _author_result("Bank funding costs and solvency", [["G.", "Arnould"]])], text)
        assert len(sent) == 4
        # The halves are the page's own text, not the folded copy.
        assert "Rößler" in sent[2] + sent[3]
        assert [p["title"] for p in result.pubs] == [
            "Geopolitical risk and euro area bank CDS spreads", "Bank funding costs and solvency"]

    def test_halves_are_not_folded_again_when_the_ascii_retry_also_timed_out(self):
        text = " ".join([self.TEXT] * 9)
        result, sent = self._run([_TIMED_OUT, _TIMED_OUT, _TIMED_OUT], text)
        # whole, whole in ASCII, first half (too short to split): no ASCII retry of the half
        assert result.pubs is None
        assert len(sent) == 3
        assert "Rößler" in sent[2] and len(sent[2]) < len(text) * 0.6

    def test_long_text_is_split_not_folded(self):
        """Over _LOOP_SUSPECT_MAX_CHARS a timeout can be a genuinely long answer."""
        text = " ".join([self.TEXT] * 40)
        assert len(text) > 8000
        _result, sent = self._run([_TIMED_OUT, _llm_result([]), _llm_result([])], text)
        assert len(sent) == 3
        assert all("Rößler" in part for part in sent)
        assert len(sent[1]) < len(text) * 0.6

    def test_cyrillic_text_is_split_not_folded(self):
        """Folding leaves Cyrillic as it is (kleiner.ru, 14 Dec 2026: five ASCII
        retries that timed out again): go straight to halves."""
        from backend.pipeline.publication import _fold_to_ascii
        text = ("2024 Вопросы экономики № 5 Институциональные изменения и рост "
                "Клейнер, Г. Б., Рыбачук, М. А. (with Gérard Roland) ") * 30
        assert len(text) < 8000
        assert _fold_to_ascii(text)[0] != text  # folding would change it (№, é)
        _result, sent = self._run([_TIMED_OUT, _llm_result([]), _llm_result([])], text)
        assert len(sent) == 3
        assert all("Клейнер" in part for part in sent)
        assert len(sent[1]) < len(text) * 0.6

    def test_mostly_non_latin(self):
        from backend.pipeline.publication import _mostly_non_latin
        assert _mostly_non_latin("Клейнер, Г. Б. and Rößler, D.")
        assert _mostly_non_latin("経済学の研究 Müller")
        assert not _mostly_non_latin(self.TEXT)
        assert not _mostly_non_latin("Plain ASCII only")

    def test_ambiguous_spelling_is_left_as_written(self):
        from backend.pipeline.publication import _fold_to_ascii, _restore_spelling
        original = "Çelik, C. and Smith, C."
        folded, origin = _fold_to_ascii(original)
        assert folded == "Celik, C. and Smith, C."
        assert _restore_spelling("Celik", folded, origin, original) == "Çelik"
        assert _restore_spelling("C.", folded, origin, original) == "C."
        assert _restore_spelling("Not on the page", folded, origin, original) == "Not on the page"

    def _restore(self, original, title, authors):
        from backend.pipeline.publication import _fold_to_ascii, _restore_publication_spelling
        folded, origin = _fold_to_ascii(original)
        pub = {"title": title, "authors": authors, "venue": None, "abstract": None,
               "status_evidence": None, "authors_evidence": None}
        return _restore_publication_spelling(pub, folded, origin, original)

    def test_wrapped_title_is_restored_word_by_word(self):
        """The page breaks the line inside the title; the model joins it with a space."""
        original = "Über die Lohnentwicklung in Deutschland\nseit 1990: Löhne und Ökonomie. Jörg Schäfer, 2024."
        pub = self._restore(original, "Uber die Lohnentwicklung in Deutschland seit 1990: Lohne und Okonomie",
                            [["Jorg", "Schafer"]])
        assert pub["title"] == "Über die Lohnentwicklung in Deutschland seit 1990: Löhne und Ökonomie"
        assert pub["authors"] == [["Jörg", "Schäfer"]]

    def test_uppercased_title_is_restored_in_its_case(self):
        original = "Über die Lohnentwicklung (2024). Straße und Märkte. Jörg Schäfer."
        pub = self._restore(original, "UBER DIE LOHNENTWICKLUNG", [["Jorg", "Schafer"]])
        assert pub["title"] == "ÜBER DIE LOHNENTWICKLUNG"
        pub = self._restore(original, "Strasse und Markte", [])
        assert pub["title"] == "Straße und Märkte"

    def test_page_with_mueller_and_muller_fails_rather_than_guess(self):
        """"Muller" could be either person: storing the folded name could
        attach the paper to the wrong one, so the part fails."""
        original = ("Wage Dynamics. Thomas Müller and Anna Muller, 2024. "
                    "Trade Shocks. Thomas Müller, 2023.")
        assert self._restore(original, "Trade Shocks", [["Thomas", "Muller"]]) is None
        # A title word with two spellings fails the same way...
        assert self._restore("Muller Effects. Müller Effects.", "Muller Effects", []) is None
        # ...but an initial shared by Ç. and C. is left as written.
        pub = self._restore("Wage Dynamics. Ç. Yilmaz and C. Smith.", "Wage Dynamics", [["C.", "Smith"]])
        assert pub["authors"] == [["C.", "Smith"]]

    ENTRY = "Wage Dynamics. Thomas Müller and Anna Muller, 2024. Trade Shocks. Thomas Müller, 2023."

    def test_ambiguous_restore_reads_the_original_text_in_halves(self):
        """A page that really lists Müller and Muller can still finish: its
        halves are extracted in the page's own spelling, never folded."""
        text = " ".join([self.ENTRY] * 30)
        assert len(text) <= 8000
        result, sent = self._run([_TIMED_OUT, _author_result("Trade Shocks", [["Thomas", "Muller"]]),
                                  _author_result("Trade Shocks", [["Thomas", "Müller"]]),
                                  _author_result("Wage Dynamics", [["Thomas", "Müller"], ["Anna", "Muller"]])], text)
        assert len(sent) == 4
        assert "Müller" in sent[2] and "Müller" in sent[3]
        assert len(sent[2]) < len(text) * 0.6
        assert {p["title"]: p["authors"] for p in result.pubs} == {
            "Trade Shocks": [["Thomas", "Müller"]],
            "Wage Dynamics": [["Thomas", "Müller"], ["Anna", "Muller"]]}

    def test_ambiguous_restore_of_unsplittable_text_fails_the_part(self):
        result, sent = self._run([_TIMED_OUT, _author_result("Trade Shocks", [["Thomas", "Muller"]])], self.ENTRY)
        assert len(sent) == 2
        assert result.pubs is None

    def test_fold_keeps_scripts_without_ascii_form(self):
        from backend.pipeline.publication import _fold_to_ascii
        folded, origin = _fold_to_ascii("Straße Øre Иванов")
        assert folded == "Strasse Ore Иванов"
        assert len(origin) == len(folded)


class TestDensePages:
    """A chunk whose answer did not fit one call means the page's entries are
    dense (60-80 entries per 20k characters, ~10k+ output tokens): the other
    chunks are sent as halves rather than each spending a 300 s timeout first."""
    CHUNK = " ".join(f"Paper title number {i} about growth and trade." for i in range(60))

    def test_remaining_chunks_are_sent_in_halves_after_a_split(self):
        chunks = [Chunk(self.CHUNK, None), Chunk(self.CHUNK, None), Chunk(self.CHUNK, None)]
        results = [_CUT_OFF] + [_llm_result([]) for _ in range(6)]
        with patch("backend.pipeline.publication.extract_json", side_effect=results) as ej, \
             patch("backend.pipeline.publication.time.sleep"), \
             patch("backend.pipeline.publication.log_llm_usage"):
            result = Publication.try_extract_publications("unused", "https://x.org", chunks=chunks)
        assert result.pubs == []
        sent = [c.args[0].split("Content:\n", 1)[1] for c in ej.call_args_list]
        assert len(sent) == 7  # chunk 1 whole (cut off) + 2 halves; chunks 2 and 3 as 2 halves each
        assert sum(len(s) == len(self.CHUNK) for s in sent) == 1

    def test_chunks_are_sent_whole_when_nothing_was_cut_off(self):
        chunks = [Chunk(self.CHUNK, None), Chunk(self.CHUNK, None)]
        with patch("backend.pipeline.publication.extract_json", side_effect=[_llm_result([])] * 2) as ej, \
             patch("backend.pipeline.publication.time.sleep"), \
             patch("backend.pipeline.publication.log_llm_usage"):
            Publication.try_extract_publications("unused", "https://x.org", chunks=chunks)
        assert ej.call_count == 2

    def test_version_that_failed_before_gets_half_size_chunks(self):
        from backend.pipeline.extraction import extract_one_url
        html = _page("<p>Paper A on trade. Paper B on labor.</p>")
        patches = _extraction_patches(_text(html), None, html)
        payload = patches["payload"].kwargs["return_value"]
        payload.update(extraction_failures=3, extraction_failed_hash="h1", extracted_at=None)
        patches["chunks"] = patch("backend.pipeline.extraction.chunk_page", return_value=[Chunk("x", None)])
        patches["full"] = patch("backend.pipeline.extraction.Publication.try_extract_publications",
                                return_value=ExtractionLLMResult(pubs=[]))
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            extract_one_url({"id": 1, "researcher_id": 2, "url": "https://x.org", "page_type": "PUBLICATIONS"})
        finally:
            for p in patches.values():
                p.stop()
        args, kwargs = mocks["chunks"].call_args
        assert args[2] == BUDGET // 2
        assert kwargs["max_chunks"] == chunking.EXTRACTION_MAX_CHUNKS * 2

    @pytest.mark.parametrize("failures,failed_hash", [(0, None), (3, "older-version")])
    def test_other_pages_keep_full_size_chunks(self, failures, failed_hash):
        from backend.pipeline.extraction import extract_one_url
        html = _page("<p>Paper A on trade. Paper B on labor.</p>")
        patches = _extraction_patches(_text(html), None, html)
        payload = patches["payload"].kwargs["return_value"]
        payload.update(extraction_failures=failures, extraction_failed_hash=failed_hash, extracted_at=None)
        patches["chunks"] = patch("backend.pipeline.extraction.chunk_page", return_value=[Chunk("x", None)])
        patches["full"] = patch("backend.pipeline.extraction.Publication.try_extract_publications",
                                return_value=ExtractionLLMResult(pubs=[]))
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            extract_one_url({"id": 1, "researcher_id": 2, "url": "https://x.org", "page_type": "PUBLICATIONS"})
        finally:
            for p in patches.values():
                p.stop()
        args, kwargs = mocks["chunks"].call_args
        assert args[2] == BUDGET and kwargs["max_chunks"] is None


class TestPageBudgetPerChunk:
    def test_budget_grows_with_planned_calls_up_to_a_cap(self, monkeypatch):
        from backend.pipeline import publication
        clock = [1000.0]
        monkeypatch.setattr(publication.time, "monotonic", lambda: clock[0])
        with publication.page_deadline(1800):
            publication._extend_page_budget(4)       # 960 s wanted: base budget stays
            assert publication._page.deadline == 2800.0
            publication._extend_page_budget(12)      # 2880 s
            assert publication._page.deadline == 3880.0
            publication._extend_page_budget(100)     # capped at 2 x 1800 s
            assert publication._page.deadline == 4600.0
            publication._extend_page_budget(2)       # never shortened
            assert publication._page.deadline == 4600.0
        assert getattr(publication._page, "deadline", None) is None


# ---------------------------------------------------------------------------
# Persisted extraction poison-pill guard
# ---------------------------------------------------------------------------

class TestPersistedExtractionFailures:
    def test_failure_count_is_per_version_and_cooldown_escalates(self):
        from backend.database import researchers as r
        with patch.object(r, "execute_query") as ex, patch.object(r, "fetch_one", return_value=None):
            r.record_extraction_failure(7, "hash1")
        sql, params = ex.call_args.args
        flat = " ".join(sql.split())
        assert ("extraction_failures = GREATEST( IF(extraction_failed_hash <=> %s, "
                "extraction_failures + 1, 1), %s)") in flat
        assert "POW(2, extraction_failures - %s)" in flat
        # The count is assigned before retry_at reads it (MySQL SET is left to right).
        assert flat.index("extraction_failures = GREATEST") < flat.index("extraction_retry_at = IF")
        assert params == ("hash1", 1, "hash1", r.EXTRACTION_MAX_FAILURES, r.EXTRACTION_COOLDOWN_SECONDS,
                          r.EXTRACTION_MAX_FAILURES, r.EXTRACTION_MAX_COOLDOWN_SECONDS, 7)

    def test_timed_out_attempt_cools_down_at_once(self):
        """A page that ran out of time starts at the failure threshold, so
        extraction_retry_at is set by its first failed attempt."""
        from backend.database import researchers as r
        with patch.object(r, "execute_query") as ex, patch.object(r, "fetch_one", return_value=None):
            r.record_extraction_failure(7, "hash1", immediate=True)
        _sql, params = ex.call_args.args
        assert params[:2] == ("hash1", r.EXTRACTION_MAX_FAILURES)

    def test_queue_skips_cooled_down_version_by_id(self):
        """The cooldown lookup is a separate indexed query; the main queue query
        keeps only idx_extraction_state columns so it never reads MEDIUMTEXT rows."""
        from backend.database import researchers as r
        with patch.object(r, "fetch_all", side_effect=[[{"url_id": 7}, {"url_id": 9}], []]) as fa:
            r.get_urls_needing_extraction(exclude_url_ids=(3, 7))
        cooling_sql, (main_sql, params) = fa.call_args_list[0].args[0], fa.call_args_list[1].args
        assert "extraction_retry_at > NOW() AND extraction_failed_hash <=> content_hash" in cooling_sql
        assert "extraction_" not in main_sql.split("NOT IN")[0]
        assert "ru.id NOT IN (%s,%s,%s)" in main_sql
        assert params == (3, 7, 9)

    def test_retry_lookup_has_covering_index(self):
        import inspect
        from backend.database import schema
        src = inspect.getsource(schema._ensure_content_metadata)
        assert "'extraction_retry_at, url_id, extraction_failed_hash, content_hash'" in src

    @pytest.mark.parametrize("extracted_hash", [None, "h1"])
    def test_successful_extraction_clears_failure_state(self, extracted_hash):
        with patch("backend.pipeline.html_fetcher.execute_query") as ex:
            HTMLFetcher.mark_extracted(1, extracted_hash)
        sql = ex.call_args.args[0]
        for clause in ("extraction_failures = 0", "extraction_failed_hash = NULL", "extraction_retry_at = NULL",
                       "extracted_untruncated = TRUE"):
            assert clause in sql

    def test_worker_persists_page_failures_not_rate_limits(self):
        from backend.pipeline import scheduler
        from backend.pipeline.extraction import ExtractionOutcome
        outcomes = [ExtractionOutcome("failed"), ExtractionOutcome("failed", retry_after=30)]
        scheduler._extraction_stop_event.clear()

        def extract(row):
            outcome = outcomes.pop(0)
            if not outcomes:
                scheduler._extraction_stop_event.set()
            return outcome

        rows = [{"id": 1, "url": "https://x.org/1", "content_hash": "h1"},
                {"id": 2, "url": "https://x.org/2", "content_hash": "h2"}]
        try:
            with patch.object(scheduler, "get_urls_needing_extraction", return_value=rows), \
                 patch("backend.pipeline.extraction.extract_one_url", side_effect=extract), \
                 patch.object(scheduler, "record_extraction_failure", return_value=None) as rec, \
                 patch.object(scheduler._extraction_stop_event, "wait"):
                scheduler._extraction_worker_loop()
        finally:
            scheduler._extraction_stop_event.clear()
        rec.assert_called_once_with(1, "h1", immediate=False)

    @pytest.mark.parametrize("outcome", ["provider_error", "exception"])
    def test_worker_does_not_persist_outages_or_crashes(self, outcome):
        """S4: a Gemma outage or DB blip must not park pages across restarts."""
        from backend.pipeline import scheduler
        from backend.pipeline.extraction import ExtractionOutcome
        scheduler._extraction_stop_event.clear()

        def extract(row):
            scheduler._extraction_stop_event.set()
            if outcome == "exception":
                raise RuntimeError("db blip")
            return ExtractionOutcome("failed", provider_error=True)

        try:
            with patch.object(scheduler, "get_urls_needing_extraction",
                              return_value=[{"id": 1, "url": "u", "content_hash": "h"}]), \
                 patch("backend.pipeline.extraction.extract_one_url", side_effect=extract), \
                 patch.object(scheduler, "record_extraction_failure") as rec, \
                 patch.object(scheduler._extraction_stop_event, "wait"):
                scheduler._extraction_worker_loop()
        finally:
            scheduler._extraction_stop_event.clear()
        rec.assert_not_called()

    def test_provider_error_flows_from_client_to_outcome(self):
        from backend.pipeline.extraction import _extract_full
        failed = ExtractionLLMResult(pubs=None, provider_error=True)
        with patch("backend.pipeline.extraction.Publication.try_extract_publications", return_value=failed):
            outcome = _extract_full(1, "u", "short text", False, "h", None)
        assert outcome.status == "failed" and outcome.provider_error

    def test_worker_survives_failure_persistence_errors(self):
        from backend.pipeline import scheduler
        with patch.object(scheduler, "record_extraction_failure", side_effect=RuntimeError("db down")):
            scheduler._persist_extraction_failure({"id": 1, "url": "u", "content_hash": "h"})

    def test_ready_check_requires_failure_columns(self):
        from backend.database.schema import REQUIRED_SCHEMA_QUERY
        assert "extraction_retry_at" in REQUIRED_SCHEMA_QUERY
