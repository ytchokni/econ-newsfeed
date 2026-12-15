"""Tests for API middleware: security headers and CORS."""
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


@contextmanager
def _noop_connection_scope():
    yield None


@pytest.fixture
def client():
    """Create a test client with mocked database and scheduler."""
    with (
        patch("backend.api.create_tables"),
        patch("backend.database.get_connection", return_value=None),
        patch("backend.api.start_scheduler"),
        patch("backend.api.shutdown_scheduler"),
        patch("backend.api.connection_scope", _noop_connection_scope),
        patch("backend.api.search_feed_events", return_value=([], 0)),
        patch("backend.api.get_authors_for_papers", return_value={}),
        patch("backend.api.get_coauthors_for_papers", return_value={}),
        patch("backend.api.get_links_for_papers", return_value={}),
        patch("backend.api.get_paper_detail", return_value=None),
    ):
        from backend.api import app

        with TestClient(app) as c:
            yield c


# ---------------------------------------------------------------------------
# Task 1.1: Security headers middleware
# ---------------------------------------------------------------------------

class TestSecurityHeaders:
    """All responses must include the four security headers from DESIGN.md 4.5."""

    def test_x_content_type_options(self, client):
        response = client.get("/api/publications")
        assert response.headers["X-Content-Type-Options"] == "nosniff"

    def test_x_frame_options(self, client):
        response = client.get("/api/publications")
        assert response.headers["X-Frame-Options"] == "DENY"

    def test_content_security_policy(self, client):
        response = client.get("/api/publications")
        assert response.headers["Content-Security-Policy"] == "default-src 'self'"

    def test_strict_transport_security(self, client):
        response = client.get("/api/publications")
        assert response.headers["Strict-Transport-Security"] == "max-age=63072000; includeSubDomains"

    def test_all_security_headers_present_on_error(self, client):
        """Security headers must be present even on error responses."""
        response = client.get("/api/publications/999999")
        assert response.headers.get("X-Content-Type-Options") == "nosniff"
        assert response.headers.get("X-Frame-Options") == "DENY"
        assert response.headers.get("Content-Security-Policy") == "default-src 'self'"
        assert response.headers.get("Strict-Transport-Security") == "max-age=63072000; includeSubDomains"

    def test_server_header_is_generic(self, client):
        """The Server header must not leak the server software/version (W3)."""
        response = client.get("/api/publications")
        server = response.headers.get("Server")
        assert server == "econ-newsfeed"
        # Never advertise uvicorn / gunicorn or any version number.
        assert "uvicorn" not in server.lower()
        assert "gunicorn" not in server.lower()
        assert not any(ch.isdigit() for ch in server)

    def test_server_header_generic_on_error(self, client):
        """The generic Server header must also apply to error responses."""
        response = client.get("/api/publications/999999")
        assert response.headers.get("Server") == "econ-newsfeed"


# ---------------------------------------------------------------------------
# W3: uvicorn Server banner suppressed at the worker level
# ---------------------------------------------------------------------------

class TestServerBannerWorker:
    """The prod gunicorn worker must disable uvicorn's own Server header.

    The protocol prepends uvicorn's ``Server: uvicorn`` default header before
    any ASGI middleware runs, so the middleware override above can only remove
    the leak if the worker suppresses uvicorn's banner — otherwise both headers
    go on the wire and a client reading the first still sees ``uvicorn``."""

    def test_worker_disables_server_header(self):
        from backend.uvicorn_worker import NoServerHeaderUvicornWorker

        assert NoServerHeaderUvicornWorker.CONFIG_KWARGS.get("server_header") is False

    def test_dockerfile_uses_the_custom_worker(self):
        from pathlib import Path

        dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile.api"
        text = dockerfile.read_text()
        assert "backend.uvicorn_worker.NoServerHeaderUvicornWorker" in text
        assert "--worker-class uvicorn.workers.UvicornWorker" not in text


# ---------------------------------------------------------------------------
# I2: NEXTAUTH_SECRET fail-fast at API startup
# ---------------------------------------------------------------------------

class TestNextauthSecretStartup:
    """The API must refuse to start with a missing/weak NEXTAUTH_SECRET.

    It signs user JWTs and unsubscribe tokens; an empty key makes them
    forgeable, so a misconfig should fail fast rather than degrade silently."""

    def _start(self):
        with (
            patch("backend.api.create_tables"),
            patch("backend.api.start_scheduler"),
            patch("backend.api.shutdown_scheduler"),
            patch("backend.api.warm_researcher_index"),
            patch("backend.api.connection_scope", _noop_connection_scope),
        ):
            from backend.api import app

            with TestClient(app):
                pass

    def test_empty_secret_rejected(self):
        with patch("backend.api._NEXTAUTH_SECRET", ""):
            with pytest.raises(RuntimeError, match="NEXTAUTH_SECRET"):
                self._start()

    def test_short_secret_rejected(self):
        with patch("backend.api._NEXTAUTH_SECRET", "short"):
            with pytest.raises(RuntimeError, match="NEXTAUTH_SECRET"):
                self._start()

    def test_strong_secret_starts(self):
        with patch("backend.api._NEXTAUTH_SECRET", "a" * 32):
            # Should not raise — a 32-char secret clears the min-16 gate.
            self._start()


# ---------------------------------------------------------------------------
# Task 1.2: CORS middleware
# ---------------------------------------------------------------------------

class TestCORS:
    """CORS must allow only the FRONTEND_URL origin."""

    def test_allowed_origin_returns_cors_headers(self, client):
        response = client.options(
            "/api/publications",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert response.headers.get("access-control-allow-origin") == "http://localhost:3000"

    def test_disallowed_origin_no_cors_header(self, client):
        response = client.options(
            "/api/publications",
            headers={
                "Origin": "http://evil.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert response.headers.get("access-control-allow-origin") != "http://evil.com"

    def test_no_wildcard_origin(self, client):
        response = client.options(
            "/api/publications",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert response.headers.get("access-control-allow-origin") != "*"


# ---------------------------------------------------------------------------
# Task 1.3: Standard error envelope
# ---------------------------------------------------------------------------

class TestErrorEnvelope:
    """All error responses must use the standard envelope from DESIGN.md 4.4."""

    def test_404_error_envelope(self, client):
        response = client.get("/api/publications/999999")
        assert response.status_code == 404
        body = response.json()
        assert "error" in body
        assert body["error"]["code"] == "not_found"
        assert "message" in body["error"]

    def test_400_error_envelope(self, client):
        response = client.get("/api/publications?page=-1")
        assert response.status_code == 400
        body = response.json()
        assert "error" in body
        assert body["error"]["code"] == "bad_request"
        assert "message" in body["error"]

    def test_422_validation_error_envelope(self, client):
        """FastAPI validation errors (e.g. type mismatch) get wrapped in our envelope as 400."""
        response = client.get("/api/publications?page=abc")
        assert response.status_code == 400
        body = response.json()
        assert "error" in body
        assert body["error"]["code"] == "bad_request"
        assert "message" in body["error"]

    def test_401_error_envelope(self, client):
        response = client.post("/api/scrape")
        assert response.status_code == 401
        body = response.json()
        assert "error" in body
        assert body["error"]["code"] == "unauthorized"
        assert "message" in body["error"]
