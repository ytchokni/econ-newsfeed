"""Tests for extraction.extract_one_url — shared per-URL extraction logic."""
import os

os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_USER", "test")
os.environ.setdefault("DB_PASSWORD", "test")
os.environ.setdefault("DB_NAME", "test_econ_newsfeed")
os.environ.setdefault("GOOGLE_API_KEY", "test-google-key")
os.environ.setdefault("SCRAPE_API_KEY", "test-key")
os.environ.setdefault("CONTENT_MAX_CHARS", "20000")

from unittest.mock import patch

import pytest

from backend.pipeline.description import DescriptionResult

from backend.pipeline.publication import ExtractionLLMResult


def _row(url_id=1, researcher_id=10, url="https://example.com/pubs", page_type="PUBLICATIONS"):
    return {"id": url_id, "researcher_id": researcher_id, "url": url, "page_type": page_type}


def _patches(payload=None, pubs=None, is_seed=False):
    """Common patch set. pubs=None simulates LLM failure."""
    if payload is None:
        payload = {
            "content": "page text", "content_hash": "h1",
            "timestamp": None, "extracted_at": None if is_seed else "2026-01-01",
        }
    return {
        "payload": patch("backend.pipeline.extraction.HTMLFetcher.get_extraction_payload", return_value=payload),
        "get_raw_html": patch("backend.pipeline.extraction.HTMLFetcher.get_raw_html", return_value=None),
        "prev_text": patch("backend.pipeline.extraction.HTMLFetcher.get_previous_text", return_value=None),
        "mark": patch("backend.pipeline.extraction.HTMLFetcher.mark_extracted"),
        "extract_text": patch("backend.pipeline.extraction.HTMLFetcher.extract_text_content", return_value="from raw html"),
        "extract_desc": patch("backend.pipeline.extraction.request_description", return_value=DescriptionResult()),
        "try_extract": patch("backend.pipeline.extraction.Publication.try_extract_publications",
                             return_value=ExtractionLLMResult(pubs=pubs)),
        "persist": patch("backend.pipeline.extraction.persist_extraction"),
        "fetch_one": patch("backend.pipeline.extraction.fetch_one", return_value=None),
        "researcher_snap": patch("backend.pipeline.page_affiliation.append_researcher_snapshot"),
        "profile_row": patch("backend.pipeline.page_affiliation.fetch_one", return_value=None),
        "record_check": patch("backend.pipeline.page_affiliation.record_check"),
    }


class TestExtractOneUrl:
    def test_happy_path_saves_and_marks_with_start_hash(self):
        from backend.pipeline.extraction import extract_one_url
        pubs = [{"title": "Paper A"}, {"title": "Paper B"}]
        patches = _patches(pubs=pubs)
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url(_row())
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.status == "extracted"
        assert outcome.pubs_count == 2
        assert outcome.ok
        mocks["persist"].assert_called_once_with(
            "https://example.com/pubs", 1, pubs, is_seed=False, event_date=None, existing_status_events=False,
            require_observed_old_status=False,
        )
        mocks["mark"].assert_called_once_with(1, "h1")

    def test_llm_failure_returns_failed_and_does_not_mark(self):
        from backend.pipeline.extraction import extract_one_url
        patches = _patches(pubs=None)  # try_extract returns None = LLM failure
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url(_row())
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.status == "failed"
        assert not outcome.ok
        mocks["mark"].assert_not_called()
        mocks["persist"].assert_not_called()

    def test_genuinely_empty_page_marks_extracted(self):
        from backend.pipeline.extraction import extract_one_url
        patches = _patches(pubs=[])
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url(_row())
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.status == "empty"
        assert outcome.ok
        mocks["mark"].assert_called_once_with(1, "h1")
        mocks["persist"].assert_not_called()

    @pytest.mark.parametrize('header', [
        '\ufffd\ufffd\ufffd\ufffd\x00\x10JFIF\x00\x01\x01',
        '\ufffd\ufffd\ufffd\ufffd\x00\x10Exif\x00\x00MM\x00*',
    ])
    @pytest.mark.parametrize('is_seed', [True, False])
    def test_decoded_jpeg_marks_exact_hash_without_llm_or_paper_changes(self, header, is_seed):
        from backend.pipeline.extraction import extract_one_url
        payload = {
            'content': header + 'decoded image bytes', 'content_hash': 'jpeg-start-hash',
            'timestamp': None, 'extracted_at': None if is_seed else '2026-01-01',
        }
        patches = _patches(payload=payload)
        patches['prev_text'] = patch(
            'backend.pipeline.extraction.HTMLFetcher.get_previous_text', return_value='Previous paper')
        patches['try_changes'] = patch('backend.pipeline.extraction.Publication.try_extract_changes')
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url(_row(page_type='HOME'))
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.status == 'empty'
        assert outcome.ok
        assert outcome.pubs_count == 0
        mocks['mark'].assert_called_once_with(1, 'jpeg-start-hash')
        for name in ('try_extract', 'try_changes', 'extract_desc', 'persist', 'researcher_snap', 'prev_text'):
            mocks[name].assert_not_called()

    @pytest.mark.parametrize('text', [
        '研究論文：国際貿易と雇用。日本語の要旨。',
        'Исследование международной торговли и занятости.',
        'Research on JFIF and Exif image formats.',
        'An ordinary academic publication about trade.',
        'Résumé\x00Trade and wages',
        'Ordinary publication text. ' * 4 + 'JFIF\x00',
    ])
    def test_unicode_and_ordinary_text_continue_through_extraction(self, text):
        from backend.pipeline.extraction import extract_one_url
        pubs = [{'title': 'Paper A'}]
        payload = {'content': text, 'content_hash': 'text-hash', 'timestamp': None, 'extracted_at': None}
        patches = _patches(payload=payload, pubs=pubs)
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url(_row())
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.status == 'extracted'
        assert outcome.pubs_count == 1
        mocks['try_extract'].assert_called_once_with(text, 'https://example.com/pubs', scrape_log_id=None)
        mocks['persist'].assert_called_once()
        mocks['mark'].assert_called_once_with(1, 'text-hash')

    def test_no_stored_html_returns_no_content(self):
        from backend.pipeline.extraction import extract_one_url
        patches = _patches(pubs=[])
        patches["payload"] = patch("backend.pipeline.extraction.HTMLFetcher.get_extraction_payload", return_value=None)
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url(_row())
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.status == "no_content"
        assert not outcome.ok
        mocks["mark"].assert_not_called()

    def test_null_content_falls_back_to_raw_html(self):
        from backend.pipeline.extraction import extract_one_url
        payload = {"content": None, "content_hash": "h2",
                   "timestamp": None, "extracted_at": "2026-01-01"}
        patches = _patches(payload=payload, pubs=[])
        patches["get_raw_html"] = patch(
            "backend.pipeline.extraction.HTMLFetcher.get_raw_html", return_value="<html>x</html>")
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url(_row())
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.ok
        mocks["extract_text"].assert_called_once_with("<html>x</html>")
        mocks["try_extract"].assert_called_once()
        assert mocks["try_extract"].call_args[0][0] == "from raw html"

    def test_stored_raw_html_is_cleaned_even_when_cached_text_exists(self):
        from backend.pipeline.extraction import extract_one_url
        payload = {"content": "old text including footer", "raw_html": "<main>paper</main>",
                   "content_hash": "h2", "timestamp": None, "extracted_at": "2026-01-01"}
        patches = _patches(payload=payload, pubs=[])
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url(_row())
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.ok
        mocks["get_raw_html"].assert_not_called()  # raw HTML and queue hash came from one read
        mocks["try_extract"].assert_called_once_with(
            "from raw html", "https://example.com/pubs", scrape_log_id=None)
        mocks["mark"].assert_called_once_with(1, "h2")

    def test_cleaning_only_change_does_not_call_llm_or_generate_events(self):
        from backend.pipeline.extraction import extract_one_url
        patches = _patches(pubs=[])
        patches['prev_text'] = patch(
            'backend.pipeline.extraction.HTMLFetcher.get_previous_text', return_value='page   text')
        patches['try_changes'] = patch('backend.pipeline.extraction.Publication.try_extract_changes')
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url(_row())
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.ok
        for key in ('try_extract', 'try_changes', 'persist'):
            mocks[key].assert_not_called()
        mocks['mark'].assert_called_once_with(1, 'h1')

    def test_page_with_only_removed_boilerplate_is_completed_without_llm(self):
        from backend.pipeline.extraction import extract_one_url
        payload = {"content": "footer publication links", "raw_html": "<footer>links</footer>",
                   "content_hash": "h2", "timestamp": None, "extracted_at": "2026-01-01"}
        patches = _patches(payload=payload, pubs=[])
        patches['extract_text'] = patch(
            'backend.pipeline.extraction.HTMLFetcher.extract_text_content', return_value='')
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url(_row())
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.ok
        mocks['try_extract'].assert_not_called()
        mocks['mark'].assert_called_once_with(1, 'h2')

    def test_seed_flag_passed_through(self):
        from backend.pipeline.extraction import extract_one_url
        payload = {
            "content": "text", "content_hash": "h1",
            "timestamp": None, "extracted_at": None,
        }
        patches = _patches(payload=payload, pubs=[{"title": "P"}])
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            extract_one_url(_row())
        finally:
            for p in patches.values():
                p.stop()
        assert mocks["persist"].call_args[1]["is_seed"] is True
        assert mocks["persist"].call_args[1]["event_date"] is None

    def test_home_page_updates_description(self):
        from backend.pipeline.extraction import extract_one_url
        patches = _patches(pubs=[])
        patches["extract_desc"] = patch(
            "backend.pipeline.extraction.request_description",
            return_value=DescriptionResult(description="An economist."))
        patches["profile_row"] = patch(
            "backend.pipeline.page_affiliation.fetch_one",
            return_value={"position": "Prof", "affiliation": "MIT", "description": None})
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url(_row(page_type="HOME"))
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.ok
        mocks["researcher_snap"].assert_called_once_with(
            10, "Prof", "MIT", "An economist.", source_url="https://example.com/pubs")

    @pytest.mark.parametrize("page_type", ["home", "Home", "HOMEPAGE", "homepage"])
    def test_home_page_type_is_case_insensitive(self, page_type):
        """Older rows store page_type 'home' (lowercase); the description must
        still refresh for them, or bios go stale forever (Thomas Rieger)."""
        from backend.pipeline.extraction import extract_one_url
        patches = _patches(pubs=[])
        patches["extract_desc"] = patch(
            "backend.pipeline.extraction.request_description",
            return_value=DescriptionResult(description="Updated bio."))
        patches["profile_row"] = patch(
            "backend.pipeline.page_affiliation.fetch_one",
            return_value={"position": "PhD", "affiliation": "DIW", "description": None})
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url(_row(page_type=page_type))
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.ok
        mocks["researcher_snap"].assert_called_once_with(
            10, "PhD", "DIW", "Updated bio.", source_url="https://example.com/pubs")

    def test_empty_description_keeps_existing_bio(self):
        """An LLM 'null'/empty answer must not overwrite the stored bio."""
        from backend.pipeline.extraction import extract_one_url
        patches = _patches(pubs=[])  # the bio call finds nothing
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            extract_one_url(_row(page_type="home"))
        finally:
            for p in patches.values():
                p.stop()
        mocks["extract_desc"].assert_called_once()
        mocks["researcher_snap"].assert_not_called()

    def test_description_failure_does_not_fail_extraction(self):
        from backend.pipeline.extraction import extract_one_url
        patches = _patches(pubs=[])
        patches["extract_desc"] = patch(
            "backend.pipeline.extraction.request_description", side_effect=RuntimeError("boom"))
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            outcome = extract_one_url(_row(page_type="HOME"))
        finally:
            for p in patches.values():
                p.stop()
        assert outcome.ok
        mocks["mark"].assert_called_once()

    def test_non_home_page_skips_description(self):
        from backend.pipeline.extraction import extract_one_url
        patches = _patches(pubs=[])
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            extract_one_url(_row(page_type="PUBLICATIONS"))
        finally:
            for p in patches.values():
                p.stop()
        mocks["extract_desc"].assert_not_called()

    def test_persist_exception_propagates_and_does_not_mark(self):
        """Mid-sequence persistence errors propagate (caller counts a failure);
        the URL stays unmarked so it is retried. Retry is safe: saves dedup
        via INSERT IGNORE + title_hash."""
        from backend.pipeline.extraction import extract_one_url
        patches = _patches(pubs=[{"title": "P"}])
        patches["persist"] = patch(
            "backend.pipeline.extraction.persist_extraction", side_effect=RuntimeError("db down"))
        mocks = {k: p.start() for k, p in patches.items()}
        try:
            with pytest.raises(RuntimeError):
                extract_one_url(_row())
        finally:
            for p in patches.values():
                p.stop()
        mocks["mark"].assert_not_called()


class TestIsHomePage:
    @pytest.mark.parametrize("page_type,expected", [
        ("HOME", True), ("home", True), (" Home ", True), ("homepage", True),
        ("PUBLICATIONS", False), ("research", False), ("personal", False),
        (None, False), ("", False),
    ])
    def test_is_home_page(self, page_type, expected):
        from backend.pipeline.extraction import is_home_page
        assert is_home_page(page_type) is expected
