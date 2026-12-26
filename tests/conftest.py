"""Shared fixtures for API tests.

Environment variables are set BEFORE any application imports to avoid
db_config.py's sys.exit() on missing vars.
"""
import os

# Set test environment variables before any app imports
os.environ.setdefault("CONTENT_MAX_CHARS", "20000")
os.environ.setdefault("LLM_MODEL", "gemma-4-31b-it")
os.environ.setdefault("GOOGLE_API_KEY", "test-google-key")
os.environ.setdefault("SCRAPE_API_KEY", "test-secret-key-for-ci-runs")
os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_USER", "test")
os.environ.setdefault("DB_PASSWORD", "test")
os.environ.setdefault("DB_NAME", "test_econ_newsfeed")
os.environ.setdefault("FRONTEND_URL", "http://localhost:3000")
os.environ.setdefault("SCRAPE_INTERVAL_HOURS", "24")
os.environ.setdefault("NEXTAUTH_SECRET", "test-nextauth-secret-for-ci")

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


@contextmanager
def _noop_connection_scope():
    """No-op replacement for connection_scope in tests."""
    yield None


@pytest.fixture(autouse=True)
def _no_page_owner_lookup(request):
    """extract_one_url checks page ownership against researcher_urls; tests
    that mock the fetcher have no researchers, so the page has no owners.
    Tests of the check itself patch page_owners explicitly."""
    if request.node.get_closest_marker("real_page_owners"):
        yield
        return
    with patch("backend.pipeline.extraction.page_owners", return_value=[]), \
         patch("backend.pipeline.extraction.flag_url_ownership"):
        yield


@pytest.fixture(autouse=True)
def _no_page_history(request):
    """extract_one_url reads a first extraction's earlier versions and prunes
    html_snapshots after each extraction; tests that mock the fetcher have no
    history. Tests of page history itself use @pytest.mark.real_page_history."""
    if request.node.get_closest_marker("real_page_history"):
        yield
        return
    with patch("backend.pipeline.extraction.first_extraction_history", return_value=None), \
         patch("backend.pipeline.extraction.history_since_extraction", return_value=None), \
         patch("backend.pipeline.extraction.prune_page_history", return_value=0):
        yield


@pytest.fixture(autouse=True)
def _no_bio_quotes():
    """API tests mock the researcher queries but not the quoted-bio lookup:
    no bio is a quote unless a test patches backend.api.get_bio_quote_sources."""
    with patch("backend.api.get_bio_quote_sources", return_value={}):
        yield


@pytest.fixture(autouse=True)
def _clear_api_caches():
    """Reset TTL caches between tests to prevent cross-test pollution."""
    import backend.api
    backend.api._filter_options_cache.clear()
    backend.api._fields_cache.clear()
    backend.api._jel_codes_cache.clear()
    backend.api._researcher_detail_cache.clear()
    backend.api._publication_detail_cache.clear()
    # Rate-limit counters are per process; tests must not inherit each other's hits.
    backend.api.limiter.reset()
    yield
    backend.api._filter_options_cache.clear()
    backend.api._fields_cache.clear()
    backend.api._jel_codes_cache.clear()
    backend.api._researcher_detail_cache.clear()
    backend.api._publication_detail_cache.clear()


@pytest.fixture
def client():
    """Test client with mocked DB and scheduler."""
    # Patch the names in api's namespace — api.py imports these directly
    # (`from backend.pipeline.scheduler import start_scheduler`), so patching the source
    # modules would miss them and the REAL scheduler would start against
    # whatever database .env points at.
    with (
        patch("backend.api.create_tables"),
        patch("backend.api.start_scheduler"),
        patch("backend.api.shutdown_scheduler"),
        patch("backend.api.warm_researcher_index"),
        patch("backend.api.connection_scope", _noop_connection_scope),
    ):
        from backend.api import app
        with TestClient(app) as c:
            yield c


@pytest.fixture(autouse=True)
def _fresh_saver_maps():
    """The saver's name cache and its map of merged researchers are
    process-wide: a merge of 7 into 6 in one test's database would turn
    another test's researcher 7 into 6."""
    from backend.pipeline import paper_saver
    paper_saver._author_id_cache.clear()
    paper_saver._merged_into.clear()
    yield
    paper_saver._author_id_cache.clear()
    paper_saver._merged_into.clear()


@pytest.fixture(autouse=True)
def _fresh_researcher_index():
    """The researcher search index is process-wide; each test builds its own."""
    from backend.database import researcher_index
    researcher_index.reset_index()
    yield
    researcher_index.reset_index()
