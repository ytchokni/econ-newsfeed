"""FastAPI REST API for econ-newsfeed."""
import asyncio
import hmac
import json
import logging

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
import math
import os
import threading
import time
from collections import OrderedDict
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from urllib.parse import urlencode
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, HTTPException, Query, Request, Response, Depends
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded

from backend.institutions import split_institution_list
from backend.database.journal_names import display_venue
from backend.database.identity import names_beyond_byline
from backend.database.repec_top50 import repec_rank
from backend.database.connection import as_worker
from backend.database import (
    connection_scope,
    create_tables,
    fetch_all,
    fetch_one,
    get_admin_dashboard_stats,
    get_all_jel_codes,
    get_at_risk_urls as db_get_at_risk_urls,
    get_authors_for_papers,
    get_coauthors_for_papers,
    get_deactivated_urls as db_get_deactivated_urls,
    get_fields_for_researchers,
    get_jel_codes_for_researcher,
    get_jel_codes_for_researchers,
    get_links_for_papers,
    get_paper_detail,
    get_pub_counts_for_researchers,
    get_researcher_detail,
    get_researcher_papers,
    get_urls_for_researchers,
    reactivate_url as db_reactivate_url,
    search_feed_events,
    search_researchers,
    Database,
    get_or_create_user,
    get_user_by_google_id,
    add_follow,
    remove_follow,
    get_followed_researcher_ids,
    get_notification_prefs,
    update_notification_prefs,
    verify_unsubscribe_token,
    get_pending_discoveries as db_get_pending_discoveries,
    approve_discovery as db_approve_discovery,
    reject_discovery as db_reject_discovery,
    get_recent_discoveries as db_get_recent_discoveries,
)
from backend.auth import current_session_sync, get_current_user, optional_user_sync
from backend.database import sessions as session_store
import backend.email_login as email_login
from backend import mail
from backend.database import email_suppressions
import mysql.connector
from backend import api_protection
from backend.api_protection import (
    cap_pages,
    data_limit,
    enforce_paging,
    is_internal,
    is_internal_or_not_search,
    options_limit,
    rate_limit_key,
    search_limit,
)
from backend.database.feed_search import MAX_QUERY_CHARS
from backend.database.snapshots import STATUS_ORDER
from backend.database.researchers import (
    get_bio_quote_sources,
    researcher_search_suggestion,
    search_researcher_options,
    warm_researcher_index,
)
from backend.database.users import set_digest_enabled_by_token
from backend.database.site_stats import get_site_stats
from backend.database.sitemap import (
    count_sitemap_papers,
    count_sitemap_researchers,
    get_sitemap_papers,
    get_sitemap_researchers,
)
from backend.pipeline.bio_quote import bio_source
from backend.pipeline.publication import VALID_STATUSES

FILTER_VALID_STATUSES = frozenset(STATUS_ORDER)
import backend.pipeline.scheduler as scheduler
from backend.pipeline.scheduler import (
    start_scheduler,
    shutdown_scheduler,
    run_scrape_job,
)

FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://localhost:3000")

# Keys on the resolved client (real visitor IP, signed-in user, or the
# frontend itself); see backend/api_protection.py.
limiter = Limiter(key_func=rate_limit_key)

# ---------------------------------------------------------------------------
# Server-side TTL cache for /api/filter-options
# ---------------------------------------------------------------------------
class _TTLCache:
    """Thread-safe TTL cache for expensive-but-stable DB queries."""

    def __init__(self, ttl: float):
        self._data = None
        self._expires_at = 0.0
        self._lock = threading.Lock()
        self._ttl = ttl

    def get_or_set(self, factory):
        now = time.time()
        with self._lock:
            if self._data is not None and now < self._expires_at:
                return self._data
            self._data = factory()
            self._expires_at = now + self._ttl
            return self._data

    def clear(self):
        with self._lock:
            self._data = None
            self._expires_at = 0.0


class _KeyedTTLCache:
    """Thread-safe per-key TTL cache with bounded size (LRU eviction)."""

    def __init__(self, ttl: float, max_keys: int = 200):
        self._data: OrderedDict = OrderedDict()
        self._lock = threading.Lock()
        self._ttl = ttl
        self._max_keys = max_keys

    def get_or_set(self, key: str, factory):
        now = time.time()
        with self._lock:
            entry = self._data.get(key)
            if entry is not None and now < entry[1]:
                self._data.move_to_end(key)
                return entry[0]
        value = factory()
        if value is None:
            return None
        with self._lock:
            self._data[key] = (value, time.time() + self._ttl)
            self._data.move_to_end(key)
            while len(self._data) > self._max_keys:
                self._data.popitem(last=False)
        return value

    def clear(self):
        with self._lock:
            self._data.clear()


_filter_options_cache = _TTLCache(600)   # 10 minutes
_fields_cache = _TTLCache(3600)          # 1 hour
_jel_codes_cache = _TTLCache(3600)       # 1 hour
_admin_dashboard_cache = _TTLCache(300)  # 5 minutes
_researcher_detail_cache = _KeyedTTLCache(300)   # 5 minutes
_publication_detail_cache = _KeyedTTLCache(300)  # 5 minutes


# ---------------------------------------------------------------------------
# Pydantic models — error envelope
# ---------------------------------------------------------------------------

class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorDetail


# ---------------------------------------------------------------------------
# Pydantic response models — OpenAPI docs
# ---------------------------------------------------------------------------

class AuthorResponse(BaseModel):
    id: int
    first_name: str
    last_name: str
    affiliation: str | None = None

class CoAuthorResponse(BaseModel):
    display_name: str
    openalex_author_id: str | None = None

class PaperLinkResponse(BaseModel):
    url: str
    link_type: str | None

class PublicationResponse(BaseModel):
    id: int
    title: str
    authors: list[AuthorResponse]
    year: str | None
    venue: str | None
    source_url: str | None
    status: str | None
    draft_url: str | None
    draft_available: bool
    abstract: str | None
    draft_url_status: str | None
    doi: str | None = None
    coauthors: list[CoAuthorResponse] = []
    event_id: int | None = None
    event_type: str | None = None
    # Day (UTC, YYYY-MM-DD) of this event; feed items only.
    event_date: str | None = None
    new_status: str | None = None
    event_venue: str | None = None
    event_source_url: str | None = None
    links: list[PaperLinkResponse] = []

class PaginatedPublications(BaseModel):
    items: list[PublicationResponse]
    total: int
    page: int
    per_page: int
    pages: int
    researcher_count: int = 0
    # The ``journal`` filter as received, and as the site shows it (full name,
    # never an abbreviation), so the filter chip can name it.
    journal: str | None = None
    journal_name: str | None = None

class ResearcherUrlResponse(BaseModel):
    id: int
    page_type: str
    url: str

class ResearchFieldResponse(BaseModel):
    id: int
    name: str
    slug: str

class JelCodeResponse(BaseModel):
    code: str
    name: str

class ResearcherResponse(BaseModel):
    id: int
    first_name: str
    last_name: str
    position: str | None
    affiliation: str | None
    description: str | None
    # "homepage_quote" (word for word from description_source_url) or
    # "ai_summary" (written by the LLM from their homepage); None without a bio.
    description_source: str | None = None
    description_source_url: str | None = None
    urls: list[ResearcherUrlResponse]
    website_url: str | None
    publication_count: int
    fields: list[ResearchFieldResponse]
    jel_codes: list[JelCodeResponse]
    # Set when searching: "name", "affiliation", or "similar" (spelling fallback).
    match: str | None = None

class PaginatedResearchers(BaseModel):
    items: list[ResearcherResponse]
    total: int
    page: int
    per_page: int
    pages: int
    # "Did you mean ...?" query when the search matched only by similar spelling.
    suggestion: str | None = None

class HealthResponse(BaseModel):
    status: str


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

_SCRAPE_API_KEY = os.environ.get("SCRAPE_API_KEY", "")
_NEXTAUTH_SECRET = os.environ.get("NEXTAUTH_SECRET", "")


def _require_api_key(request: Request) -> None:
    """Constant-time API key check to prevent timing oracle attacks."""
    api_key = request.headers.get("X-API-Key", "")
    if not api_key or not hmac.compare_digest(api_key, _SCRAPE_API_KEY):
        raise HTTPException(status_code=401, detail="Missing or invalid API key")


VALID_EVENT_TYPES = frozenset({"new_paper", "status_change"})


def _parse_feed_filters(
    *, status: str | None, institution: str | None,
    preset: str | None, event_type: str | None,
) -> tuple[list[str], list[str]]:
    """Parse and validate shared filter params. Returns (status_list, institution_list).

    There is no date filter: when a paper appeared or changed status is not
    published (an event's date could be narrowed down to the day with one).
    """
    status_list = [s.strip() for s in status.split(",") if s.strip()] if status else []
    institution_list = split_institution_list(institution)

    for s in status_list:
        if s not in FILTER_VALID_STATUSES:
            raise HTTPException(status_code=400, detail=f"Invalid status value '{s}'. Must be one of: {', '.join(sorted(FILTER_VALID_STATUSES))}")
    if event_type and event_type not in VALID_EVENT_TYPES:
        raise HTTPException(status_code=400, detail=f"Invalid event_type value '{event_type}'. Must be one of: {', '.join(sorted(VALID_EVENT_TYPES))}")

    return status_list, institution_list


@asynccontextmanager
async def lifespan(app: FastAPI):
    if len(_SCRAPE_API_KEY) < 16:
        raise RuntimeError(
            "SCRAPE_API_KEY env var is missing or too short (min 16 chars). "
            "Set a strong key before starting the API."
        )

    # NEXTAUTH_SECRET signs user-session JWTs (backend/auth.py) and digest
    # unsubscribe tokens; an empty/weak key makes them forgeable. Fail fast
    # at API startup rather than degrade silently (red-team I2). Validated
    # here — not in backend/config.py's import-time required set — because it
    # is an API-server secret only: the scraping/enrichment CLIs and workers
    # import backend without ever verifying a JWT, mirroring SCRAPE_API_KEY.
    if len(_NEXTAUTH_SECRET) < 16:
        raise RuntimeError(
            "NEXTAUTH_SECRET env var is missing or too short (min 16 chars). "
            "It signs user JWTs and unsubscribe tokens; an empty key makes "
            "them forgeable. Set a strong secret before starting the API."
        )

    max_attempts = 10
    for attempt in range(1, max_attempts + 1):
        try:
            create_tables()
            break
        except Exception as e:
            if attempt == max_attempts:
                raise
            wait = 2 ** (attempt - 1)
            logging.warning(
                f"create_tables failed (attempt {attempt}/{max_attempts}), retrying in {wait}s: {e}"
            )
            await asyncio.sleep(wait)
    start_scheduler()
    warm_researcher_index()
    yield
    shutdown_scheduler()


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(
    title="econ-newsfeed API",
    version="0.1.0",
    lifespan=lifespan,
)

app.state.limiter = limiter


async def _rate_limit_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    retry_after = api_protection.retry_after_seconds(request)
    try:
        info = api_protection.resolve_client(request)
        tier, ip = info.tier, info.ip
    except Exception:
        tier, ip = "unknown", "unknown"
    logging.getLogger("backend.api").warning(
        "rate_limited ip=%s tier=%s path=%s limit=%s retry_after=%s",
        ip, tier, request.url.path, exc.detail, retry_after,
    )
    return JSONResponse(
        status_code=429,
        content={"error": {"code": "rate_limit_exceeded", "message": str(exc.detail)}},
        headers={"Retry-After": str(retry_after)},
    )


app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)

# CORS — only allow the frontend origin
app.add_middleware(
    CORSMiddleware,
    allow_origins=[FRONTEND_URL],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key", "Authorization"],
)


# ---------------------------------------------------------------------------
# Anti-scraping gate (User-Agent blocklist, direct-access policy)
# ---------------------------------------------------------------------------

@app.middleware("http")
async def gate_data_endpoints(request: Request, call_next):
    blocked = api_protection.gate_request(request)
    if blocked is not None:
        return blocked
    return await call_next(request)


# ---------------------------------------------------------------------------
# Security headers middleware
# ---------------------------------------------------------------------------

@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    # Overwrite any Server banner with a generic value (W3). The prod worker
    # (backend.uvicorn_worker.NoServerHeaderUvicornWorker) disables uvicorn's
    # own "Server: uvicorn" header, so this leaves a single generic value
    # rather than leaking the server software/version for fingerprinting.
    response.headers["Server"] = "econ-newsfeed"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = "default-src 'self'"
    response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    # API responses (JSON, the Atom feed) are not pages: keep them out of
    # search results on every host that serves them (www via the Vercel
    # rewrite, vercel.app, and the API's own domain).
    response.headers["X-Robots-Tag"] = "noindex"
    return response


# ---------------------------------------------------------------------------
# Exception handlers — standard error envelope
# ---------------------------------------------------------------------------

@app.exception_handler(400)
async def bad_request_handler(request: Request, exc):
    msg = exc.detail if isinstance(exc, HTTPException) else "Bad request"
    return JSONResponse(
        status_code=400,
        content={"error": {"code": "bad_request", "message": str(msg)}},
    )


@app.exception_handler(401)
async def unauthorized_handler(request: Request, exc):
    msg = exc.detail if isinstance(exc, HTTPException) else "Unauthorized"
    return JSONResponse(
        status_code=401,
        content={"error": {"code": "unauthorized", "message": str(msg)}},
    )


@app.exception_handler(404)
async def not_found_handler(request: Request, exc):
    msg = exc.detail if isinstance(exc, HTTPException) else "Not found"
    return JSONResponse(
        status_code=404,
        content={"error": {"code": "not_found", "message": str(msg)}},
    )


@app.exception_handler(409)
async def conflict_handler(request: Request, exc):
    msg = exc.detail if isinstance(exc, HTTPException) else "Conflict"
    return JSONResponse(
        status_code=409,
        content={"error": {"code": "scrape_in_progress", "message": str(msg)}},
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    messages = "; ".join(
        f"{'.'.join(str(l) for l in e['loc'])}: {e['msg']}" for e in exc.errors()
    )
    return JSONResponse(
        status_code=400,
        content={"error": {"code": "bad_request", "message": messages}},
    )


@app.exception_handler(422)
async def unprocessable_handler(request: Request, exc):
    msg = exc.detail if isinstance(exc, HTTPException) else "Unprocessable entity"
    return JSONResponse(
        status_code=422,
        content={"error": {"code": "validation_error", "message": str(msg)}},
    )


@app.exception_handler(500)
async def internal_error_handler(request: Request, exc):
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "internal_error", "message": "An unexpected error occurred."}},
    )


@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception):
    """Catch-all handler to prevent stack traces leaking in API responses."""
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "internal_error", "message": "An unexpected error occurred."}},
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _iso_z(dt: datetime | str | None) -> str | None:
    """Format a datetime as ISO 8601 with trailing Z, or None."""
    if not dt:
        return None
    if isinstance(dt, str):
        return dt if dt.endswith("Z") else dt + "Z"
    return dt.isoformat() + "Z"



def _utc_day(dt: datetime | None) -> str | None:
    """The day of a stored (naive UTC) time, without the time of day."""
    return dt.strftime("%Y-%m-%d") if dt else None


def _coauthors_beyond(authors: list[dict], coauthors: list[dict] | None) -> list[dict]:
    if not coauthors:
        return []
    return [coauthors[n] for n in names_beyond_byline(authors, [c["display_name"] for c in coauthors])]


def _format_publication(row: dict, authors: list[dict], coauthors: list[dict] | None = None, links: list[dict] | None = None) -> dict:
    """Format a publication DB row + authors into the API response shape.

    ``coauthors`` keeps only the OpenAlex names missing from ``authors``.
    """
    return {
        "id": row['id'],
        "title": row['title'],
        "authors": authors,
        "year": row['year'],
        "venue": display_venue(row['venue']),
        "source_url": row['source_url'],
        "status": row.get('status'),
        "draft_url": row.get('draft_url'),
        "draft_available": row.get('draft_url_status') == 'valid',
        "abstract": row.get('abstract'),
        "draft_url_status": row.get('draft_url_status'),
        "doi": row.get('doi'),
        "coauthors": _coauthors_beyond(authors, coauthors),
        "links": links or [],
    }


# Large collaborations list hundreds of authors (paper 53042 has 920). A
# researcher's page holds up to all their papers, so above LONG_AUTHOR_LIST
# names it gets the first few, the researcher, and the full counts; the paper's
# own endpoint has everyone.
LONG_AUTHOR_LIST = 50
AUTHORS_IN_LONG_LIST = 10


def _format_researcher_publication(
    row: dict, researcher_id: int, authors: list[dict], coauthors: list[dict], links: list[dict],
) -> dict:
    """A paper on a researcher's page: long author lists cut, journal rank added."""
    result = _format_publication(row, authors, coauthors, links)
    coauthors = result["coauthors"]
    author_count, coauthor_count = len(authors), len(coauthors)
    if author_count > LONG_AUTHOR_LIST:
        result["authors"] = [a for i, a in enumerate(authors)
                             if i < AUTHORS_IN_LONG_LIST or a["id"] == researcher_id]
    if coauthor_count > LONG_AUTHOR_LIST:
        result["coauthors"] = coauthors[:AUTHORS_IN_LONG_LIST]
    result.update({
        "author_count": author_count,
        "coauthor_count": coauthor_count,
        # Ranked by the venue as stored, like the feed's Top-50 preset: "EJ" and
        # "RES" are written out for display but could be either of two journals.
        "journal_rank": repec_rank(row["venue"]),
    })
    return result


def _format_feed_event(row: dict, authors: list[dict], coauthors: list[dict] | None = None, links: list[dict] | None = None) -> dict:
    """Format a feed_events + papers joined row into the API response shape.

    A paper's history stays private: no earlier status or title, no discovery
    date. The item carries what the paper is now (new_status, event_venue) and
    the day of this one event, the time the feed is ordered by. Paper and
    researcher pages use _format_publication, which has no date at all.
    """
    # Remap column names to match _format_publication expectations
    pub_row = {**row, "id": row["paper_id"]}
    result = _format_publication(pub_row, authors, coauthors, links)
    result.update({
        "id": row['paper_id'],
        "event_id": row['event_id'],
        "event_type": row['event_type'],
        "event_date": _utc_day(row.get('created_at')),
        "new_status": row.get('new_status'),
        "event_venue": display_venue(row.get('event_venue', row.get('venue'))),
        "event_source_url": row.get('event_source_url', row.get('source_url')),
    })
    return result


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

@app.get("/api/health", response_model=HealthResponse)
def health_check():
    """Health check endpoint for load balancers and monitoring."""
    return {"status": "ok"}


@app.get("/robots.txt", include_in_schema=False)
def robots_txt():
    """The API host is not for crawlers; the site itself has its own robots.txt."""
    return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")


@app.get("/api/ready")
def readiness_check():
    """Database and mandatory schema readiness, separate from process liveness."""
    from backend.database.schema import REQUIRED_SCHEMA_QUERY, SNAPSHOT_GUARD_TRIGGER
    try:
        row = fetch_one(
            REQUIRED_SCHEMA_QUERY,
            (SNAPSHOT_GUARD_TRIGGER,),
        )
    except Exception:
        raise HTTPException(status_code=503, detail="Database is unavailable")
    if not row or row["schema_ready"] != 1:
        raise HTTPException(status_code=503, detail="Required publication schema is unavailable")
    return {"status": "ready"}


@app.get("/api/capabilities")
def capabilities(response: Response):
    """Only advertise delivery features that this deployment can run."""
    response.headers["Cache-Control"] = "public, max-age=60"
    return {
        "weekly_digest_available": scheduler.DIGEST_ENABLED,
        "email_login_available": email_login.is_available(),
    }


@app.get("/api/metrics")
def metrics(request: Request, response: Response):
    """Basic application metrics for monitoring."""
    _require_api_key(request)
    row = fetch_one(
        "SELECT "
        "(SELECT COUNT(*) FROM papers) AS publications, "
        "(SELECT COUNT(*) FROM researchers) AS researchers, "
        "(SELECT COUNT(*) FROM scrape_log) AS scrapes"
    )
    response.headers["Cache-Control"] = "public, max-age=60"
    return {
        "publications": row['publications'] if row else 0,
        "researchers": row['researchers'] if row else 0,
        "scrapes": row['scrapes'] if row else 0,
    }


@app.get("/api/admin/dashboard")
def admin_dashboard(request: Request):
    """Admin dashboard metrics — all stats in one response."""
    _require_api_key(request)
    return _admin_dashboard_cache.get_or_set(get_admin_dashboard_stats)


@app.get("/api/admin/deactivated-urls")
def get_deactivated_urls(request: Request):
    """List all deactivated researcher URLs."""
    _require_api_key(request)
    return db_get_deactivated_urls()


@app.get("/api/admin/at-risk-urls")
def get_at_risk_urls(request: Request):
    """List active URLs with 2+ consecutive failures."""
    _require_api_key(request)
    return db_get_at_risk_urls()


@app.get("/api/admin/ownership-review-urls")
def get_ownership_review_urls(request: Request):
    """Active pages that never name their owner (owner not credited; review)."""
    _require_api_key(request)
    from backend.database.researchers import get_ownership_review_urls as db_review
    return db_review()


@app.post("/api/admin/reactivate-url/{url_id}")
def reactivate_url(url_id: int, request: Request):
    """Re-activate a deactivated URL."""
    _require_api_key(request)
    db_reactivate_url(url_id)
    return {"status": "ok"}


@app.get("/api/admin/discoveries")
def get_discoveries(request: Request):
    """List pending URL discoveries for review."""
    _require_api_key(request)
    return {
        "pending": db_get_pending_discoveries(),
        "recent": db_get_recent_discoveries(),
    }


@app.post("/api/admin/discoveries/{discovery_id}/approve")
def approve_discovery_endpoint(discovery_id: int, request: Request):
    """Approve a URL discovery — copies to researcher_urls."""
    _require_api_key(request)
    result = db_approve_discovery(discovery_id)
    _admin_dashboard_cache.clear()
    if not result["approved"]:
        raise HTTPException(status_code=409, detail=result["reason"])
    return {"status": "ok"}


@app.post("/api/admin/discoveries/{discovery_id}/reject")
def reject_discovery_endpoint(discovery_id: int, request: Request):
    """Reject a URL discovery."""
    _require_api_key(request)
    db_reject_discovery(discovery_id)
    _admin_dashboard_cache.clear()
    return {"status": "ok"}


@app.post("/api/admin/discoveries/bulk-approve")
def bulk_approve_discoveries_endpoint(request: Request):
    """Disabled: search-confidence scores are not an identity check (a manual
    review found wrong-person pages at confidence 1.0). Review and approve one
    at a time, or apply a reviewed file with `apply-searlo-review`."""
    _require_api_key(request)
    raise HTTPException(
        status_code=410,
        detail="Bulk approval is disabled; approve individually or use apply-searlo-review",
    )


@app.get("/api/admin/reviews")
def get_reviews(
    request: Request,
    has_corrections: bool = False,
    limit: int = 50,
    offset: int = 0,
    since: str | None = None,
):
    """Quality review audit log with correction stats."""
    _require_api_key(request)

    where_clauses = []
    params: list = []

    if has_corrections:
        where_clauses.append("r.corrections_applied IS NOT NULL")

    if since:
        where_clauses.append("r.reviewed_at >= %s")
        params.append(since)

    where_sql = " AND ".join(where_clauses) if where_clauses else "1=1"

    items = fetch_all(
        f"""
        SELECT r.id, r.feed_event_id, r.model, r.issues, r.corrections_applied,
               r.reviewed_at,
               fe.event_type, p.id AS paper_id, p.title AS paper_title
        FROM feed_event_reviews r
        JOIN feed_events fe ON fe.id = r.feed_event_id
        JOIN papers p ON p.id = fe.paper_id
        WHERE {where_sql}
        ORDER BY r.reviewed_at DESC
        LIMIT %s OFFSET %s
        """,
        tuple(params + [limit, offset]),
    )

    count_row = fetch_one(
        f"SELECT COUNT(*) AS cnt FROM feed_event_reviews r WHERE {where_sql}",
        tuple(params) if params else None,
    )
    total = count_row["cnt"] if count_row else 0

    for item in items:
        if isinstance(item.get("issues"), str):
            item["issues"] = json.loads(item["issues"])
        if isinstance(item.get("corrections_applied"), str):
            item["corrections_applied"] = json.loads(item["corrections_applied"])

    stats_row = fetch_one(
        """
        SELECT
            COUNT(*) AS total_reviewed,
            SUM(CASE WHEN issues IS NOT NULL AND issues != '[]' THEN 1 ELSE 0 END) AS total_with_issues
        FROM feed_event_reviews
        """,
    )

    type_rows = fetch_all(
        """
        SELECT jt.correction_type, COUNT(*) AS cnt
        FROM feed_event_reviews
        CROSS JOIN JSON_TABLE(corrections_applied, '$[*]'
            COLUMNS (correction_type VARCHAR(50) PATH '$.type')
        ) AS jt
        WHERE corrections_applied IS NOT NULL
        GROUP BY jt.correction_type
        """,
    )
    corrections_by_type = {r["correction_type"]: r["cnt"] for r in type_rows}
    total_corrections = sum(corrections_by_type.values())

    return {
        "items": items,
        "total": total,
        "stats": {
            "total_reviewed": stats_row["total_reviewed"] if stats_row else 0,
            "total_with_issues": stats_row["total_with_issues"] if stats_row else 0,
            "total_corrections": total_corrections,
            "corrections_by_type": corrections_by_type,
        },
    }


# ---------------------------------------------------------------------------
# User endpoints (require authentication)
# ---------------------------------------------------------------------------

class NotificationPrefsUpdate(BaseModel):
    digest_enabled: bool


@app.get("/api/users/me")
async def get_me(user: dict = Depends(get_current_user)):
    """Return the current user's profile."""
    return {
        "id": user["id"],
        "email": user["email"],
        "name": user.get("name"),
        "picture_url": user.get("picture_url"),
        "created_at": user.get("created_at"),
    }


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@app.post("/api/users/sessions/end", status_code=204)
def end_session(request: Request):
    """Sign-out: refuse this session's tokens from now on.

    The frontend calls it server-side when NextAuth signs a session out, so
    a copy of the API token (it is readable by the page) stops working at
    once instead of when it expires.
    """
    user, payload = current_session_sync(request)
    sid = payload.get("sid")
    if isinstance(sid, str) and sid:
        with connection_scope():
            session_store.revoke_session(sid, user["id"], _utcnow_naive())


@app.post("/api/users/sessions/revoke-all", status_code=204)
def revoke_all_sessions(request: Request):
    """"Sign out of all devices": refuse every session signed in until now."""
    user, _payload = current_session_sync(request)
    with connection_scope():
        session_store.revoke_all_sessions(user["id"], _utcnow_naive())
    logging.getLogger("backend.api").info("User %s signed out of all devices", user["id"])


@app.get("/api/users/following")
def get_following(user: dict = Depends(get_current_user)):
    """List researcher IDs the current user follows."""
    with connection_scope():
        ids = Database.get_followed_researcher_ids(user["id"])
    return {"researcher_ids": ids}


@app.post("/api/users/follow/{researcher_id}", status_code=204)
def follow_researcher(researcher_id: int, user: dict = Depends(get_current_user)):
    """Follow a researcher. Idempotent."""
    with connection_scope():
        if not Database.researcher_exists(researcher_id):
            raise HTTPException(status_code=404, detail="Researcher not found")
        Database.add_follow(user["id"], researcher_id)


@app.delete("/api/users/follow/{researcher_id}", status_code=204)
def unfollow_researcher(researcher_id: int, user: dict = Depends(get_current_user)):
    """Unfollow a researcher. Idempotent."""
    with connection_scope():
        Database.remove_follow(user["id"], researcher_id)


# "Suggested for you" on /researchers: frequent co-authors of the researchers
# the user follows (backend/database/suggestions.py). Names and counts only.
SUGGESTED_RESEARCHERS_LIMIT = "30/minute;300/hour"


@app.get("/api/users/suggested-researchers")
@limiter.limit(SUGGESTED_RESEARCHERS_LIMIT)
def get_suggested_researchers(request: Request, user: dict = Depends(get_current_user)):
    """Researchers who often co-author with the ones the user follows."""
    with connection_scope():
        items = Database.get_suggested_researchers(user["id"])
    return {"items": items}


# Tracked papers: a user follows one paper ("Track"). Only the paper's current
# state is returned; never when it was found or when its status changed.
TRACKED_PAPERS_READ_LIMIT = "60/minute;1000/hour"
TRACKED_PAPERS_WRITE_LIMIT = "30/minute;300/hour"


@app.get("/api/users/tracked-papers")
@limiter.limit(TRACKED_PAPERS_READ_LIMIT)
def get_tracked_paper_ids(request: Request, user: dict = Depends(get_current_user)):
    """Ids of the papers the current user tracks (for Track buttons)."""
    with connection_scope():
        ids = Database.get_tracked_paper_ids(user["id"])
    return {"paper_ids": ids, "max": Database.TRACKED_PAPERS_MAX}


@app.get("/api/users/tracked-papers/details")
@limiter.limit(TRACKED_PAPERS_READ_LIMIT)
def get_tracked_papers(request: Request, user: dict = Depends(get_current_user)):
    """The tracked papers as they are now: title, authors, status, venue, year."""
    with connection_scope():
        rows = Database.get_tracked_papers(user["id"])
        authors_by_pub = get_authors_for_papers([row["id"] for row in rows])
    items = [
        {
            "id": row["id"],
            "title": row["title"],
            "status": row["status"],
            # Full journal name, never an abbreviation (as everywhere else).
            "venue": display_venue(row["venue"]),
            "year": row["year"],
            "doi": row["doi"],
            "authors": [
                {"id": a["id"], "first_name": a["first_name"], "last_name": a["last_name"]}
                for a in authors_by_pub.get(row["id"], [])
            ],
        }
        for row in rows
    ]
    return {"items": items, "max": Database.TRACKED_PAPERS_MAX}


# Track papers from a BibTeX file: preview the matches, then track the chosen
# ones in one call. The file is read in memory and never stored or logged.
BIB_IMPORT_MAX_CHARS = 1_000_000  # Caddy takes request bodies up to 1 MB
BIB_IMPORT_LIMIT = "10/minute;60/hour"
# Matching holds one request-pool connection for up to the time budget, so a
# process runs at most this many previews at once (the others get 429 and
# retry); DB_POOL_SIZE stays free for page requests.
BIB_IMPORT_CONCURRENCY = 2
BIB_IMPORT_TIME_BUDGET_SECONDS = 10.0
_bib_import_slots = threading.BoundedSemaphore(BIB_IMPORT_CONCURRENCY)


class BibImportRequest(BaseModel):
    bibtex: str = Field(max_length=BIB_IMPORT_MAX_CHARS)


class BulkTrackRequest(BaseModel):
    paper_ids: list[int] = Field(max_length=Database.TRACKED_PAPERS_MAX)


@app.post("/api/users/tracked-papers/import/preview")
@limiter.limit(BIB_IMPORT_LIMIT)
def preview_bib_import(request: Request, body: BibImportRequest,
                       user: dict = Depends(get_current_user)):
    """Which entries of a .bib file are papers on the site, as they are now.

    Nothing is tracked yet: the client sends the chosen ids to
    ``/api/users/tracked-papers/bulk``.
    """
    from backend.bibtex import parse_bibtex
    from backend.database.bib_import import get_paper_summaries, match_bib_entries

    if not _bib_import_slots.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="Other imports are running; try again in a moment",
                            headers={"Retry-After": "10"})
    try:
        entries = parse_bibtex(body.bibtex)
        deadline = time.monotonic() + BIB_IMPORT_TIME_BUDGET_SECONDS
        with connection_scope():
            matches = match_bib_entries(entries, deadline=deadline)
            ids = list(dict.fromkeys(m.paper_id for m in matches if m.paper_id))
            papers = get_paper_summaries(ids)
            authors_by_pub = get_authors_for_papers(ids)
            tracked = set(Database.get_tracked_paper_ids(user["id"]))
    finally:
        _bib_import_slots.release()
    matched, unmatched, seen = [], [], set()
    for entry, match in zip(entries, matches):
        paper_id = match.paper_id
        paper = papers.get(paper_id) if paper_id else None
        if paper is None:
            unmatched.append({"key": entry.key, "title": entry.title, "year": entry.year,
                              "checked": match.how != "not_checked"})
            continue
        if paper_id in seen:
            continue  # the file lists the paper twice
        seen.add(paper_id)
        matched.append({
            "key": entry.key,
            "match": match.how,
            "review": match.review,
            "tracked": paper_id in tracked,
            "paper": {
                "id": paper_id,
                "title": paper["title"],
                "status": paper["status"],
                "venue": display_venue(paper["venue"]),
                "year": paper["year"],
                "authors": [
                    {"id": a["id"], "first_name": a["first_name"], "last_name": a["last_name"]}
                    for a in authors_by_pub.get(paper_id, [])
                ],
            },
        })
    logging.getLogger("backend.api").info(
        "bib import preview user=%s entries=%d matched=%d not_checked=%d", user["id"], len(entries),
        len(matched), sum(1 for u in unmatched if not u["checked"]))
    return {
        "entries": len(entries),
        "matched": matched,
        "unmatched": unmatched,
        "tracked_count": len(tracked),
        "max": Database.TRACKED_PAPERS_MAX,
    }


@app.post("/api/users/tracked-papers/bulk")
@limiter.limit(BIB_IMPORT_LIMIT)
def track_papers_bulk(request: Request, body: BulkTrackRequest,
                      user: dict = Depends(get_current_user)):
    """Track several papers at once, up to the account's limit."""
    with connection_scope():
        result = Database.track_papers(user["id"], body.paper_ids)
    return {**result, "max": Database.TRACKED_PAPERS_MAX}


@app.post("/api/users/tracked-papers/{paper_id}", status_code=204)
@limiter.limit(TRACKED_PAPERS_WRITE_LIMIT)
def track_paper(request: Request, paper_id: int, user: dict = Depends(get_current_user)):
    """Track a paper. Idempotent."""
    with connection_scope():
        if not Database.paper_exists(paper_id):
            raise HTTPException(status_code=404, detail="Publication not found")
        if not Database.track_paper(user["id"], paper_id):
            raise HTTPException(
                status_code=409,
                detail=f"You can track at most {Database.TRACKED_PAPERS_MAX} papers",
            )


@app.delete("/api/users/tracked-papers/{paper_id}", status_code=204)
@limiter.limit(TRACKED_PAPERS_WRITE_LIMIT)
def untrack_paper(request: Request, paper_id: int, user: dict = Depends(get_current_user)):
    """Stop tracking a paper. Idempotent."""
    with connection_scope():
        Database.untrack_paper(user["id"], paper_id)


@app.get("/api/users/notifications")
def get_notifications(user: dict = Depends(get_current_user)):
    """Get the current user's notification preferences."""
    with connection_scope():
        prefs = Database.get_notification_prefs(user["id"])
    return {
        "digest_enabled": bool(prefs["digest_enabled"]),
        # A new account has not yet answered the weekly-digest question.
        "digest_choice_pending": bool(prefs.get("digest_choice_pending")),
        "last_digest_sent": prefs.get("last_digest_sent"),
    }


@app.patch("/api/users/notifications")
def update_notifications(
    body: NotificationPrefsUpdate,
    user: dict = Depends(get_current_user),
):
    """Store the user's weekly-digest choice (sign-up question or settings).

    Any answer, including "no", closes the sign-up question.
    """
    if body.digest_enabled and not scheduler.DIGEST_ENABLED:
        raise HTTPException(status_code=503, detail="Weekly email delivery is temporarily unavailable")
    with connection_scope():
        Database.update_notification_prefs(user["id"], body.digest_enabled)
    return {"digest_enabled": body.digest_enabled}


def _digest_token_user(token: str) -> int:
    """Resolve an unsubscribe token to its user, or raise 400.

    The token authorizes only the weekly-digest setting of that one user.
    """
    user_id = Database.verify_unsubscribe_token(token, os.environ.get("NEXTAUTH_SECRET", ""))
    if user_id is None:
        raise HTTPException(status_code=400, detail="This unsubscribe link is invalid.")
    return user_id


def _set_digest_by_token(user_id: int, enabled: bool) -> None:
    with connection_scope():
        set_digest_enabled_by_token(user_id, enabled)


@app.get("/api/users/unsubscribe")
async def unsubscribe_landing(token: str = Query("", max_length=200)):
    """Email-link landing: redirect to the confirmation page without changing anything.

    Link scanners and prefetchers issue GET requests, so GET must never
    unsubscribe. Old digests link here too, so they keep working.
    """
    return RedirectResponse(
        f"{FRONTEND_URL}/unsubscribe?{urlencode({'token': token})}",
        status_code=303,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@app.post("/api/users/unsubscribe")
@limiter.limit("30/minute")
def unsubscribe(request: Request, token: str = Query(..., max_length=200)):
    """RFC 8058 one-click unsubscribe; also used by the confirmation page.

    Mail clients POST ``List-Unsubscribe=One-Click`` as a form body to the
    List-Unsubscribe URL; the body carries nothing we need, so it is ignored.
    No login is required: the signed token is the authorization.
    """
    user_id = _digest_token_user(token)
    _set_digest_by_token(user_id, False)
    return JSONResponse(
        {"digest_enabled": False, "message": "You have been unsubscribed from the weekly digest."},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/users/resubscribe")
@limiter.limit("30/minute")
def resubscribe(request: Request, token: str = Query(..., max_length=200)):
    """Undo an unsubscribe from the confirmation page, using the same token."""
    user_id = _digest_token_user(token)
    if not scheduler.DIGEST_ENABLED:
        raise HTTPException(status_code=503, detail="Weekly email delivery is temporarily unavailable")
    _set_digest_by_token(user_id, True)
    return JSONResponse(
        {"digest_enabled": True, "message": "You are subscribed to the weekly digest again."},
        headers={"Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------------------
# Resend webhook: bounces and spam complaints suppress the digest
# ---------------------------------------------------------------------------

# Only a permanent bounce (the mailbox does not exist) suppresses an address:
# that suppression never lifts, so a transient, undetermined or unlabelled
# bounce is logged and the next digest is tried as usual.
_SUPPRESSING_BOUNCE_TYPE = "permanent"
_webhook_log = logging.getLogger("backend.api")


def _webhook_recipients(data: dict) -> list[str]:
    to = data.get("to")
    if isinstance(to, str):
        to = [to]
    return [addr for addr in (to or []) if isinstance(addr, str)]


@app.post("/api/webhooks/resend")
@limiter.limit("120/minute")
async def resend_webhook(request: Request):
    """Resend delivery events (Svix-signed). Register this URL at Resend with
    the ``email.bounced`` and ``email.complained`` events, and put its signing
    secret in RESEND_WEBHOOK_SECRET.

    A permanent bounce or a spam complaint adds the address to
    email_suppressions and switches its digest off. Transient, Undetermined
    and unlabelled bounces are only logged. Other events are
    acknowledged and ignored, so Resend does not retry them.
    """
    secret = mail.webhook_secret()
    if not secret:
        raise HTTPException(status_code=503, detail="Webhook is not configured")
    body = await request.body()
    if not mail.verify_webhook(secret, request.headers, body):
        _webhook_log.warning("resend_webhook rejected: bad or stale signature")
        raise HTTPException(status_code=401, detail="Invalid signature")
    try:
        event = json.loads(body)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    if not isinstance(event, dict):
        raise HTTPException(status_code=400, detail="Invalid event")
    event_type = event.get("type")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}

    reason = detail = None
    if event_type == "email.complained":
        reason = email_suppressions.COMPLAINT
        detail = "spam complaint"
    elif event_type == "email.bounced":
        bounce = data.get("bounce") if isinstance(data.get("bounce"), dict) else {}
        bounce_type = str(bounce.get("type") or "").strip()
        if bounce_type.lower() != _SUPPRESSING_BOUNCE_TYPE:
            _webhook_log.info(
                "resend_webhook non-permanent bounce not suppressed type=%r email_id=%s",
                bounce_type or None, data.get("email_id"),
            )
            return {"ok": True, "suppressed": 0}
        reason = email_suppressions.BOUNCE
        detail = " / ".join(
            str(part) for part in (bounce_type, bounce.get("subType"), bounce.get("message")) if part
        )
    if reason is None:
        return {"ok": True, "suppressed": 0}

    recipients = _webhook_recipients(data)
    await asyncio.to_thread(_record_suppressions, recipients, reason, detail, data.get("email_id"))
    _webhook_log.info(
        "resend_webhook %s suppressed=%d email_id=%s", event_type, len(recipients), data.get("email_id"),
    )
    return {"ok": True, "suppressed": len(recipients)}


def _record_suppressions(recipients: list[str], reason: str, detail: str | None,
                         email_id: str | None) -> None:
    # One short transaction per address (record_suppression checks out its own).
    for address in recipients:
        email_suppressions.record_suppression(
            address, reason, detail=detail, resend_email_id=email_id,
        )


# ---------------------------------------------------------------------------
# Email-code login (NextAuth's credentials provider calls verify-code)
# ---------------------------------------------------------------------------

class EmailCodeRequestBody(BaseModel):
    email: str = Field(max_length=320)


class EmailCodeVerifyBody(BaseModel):
    email: str = Field(max_length=320)
    code: str = Field(max_length=32)


def _email_login_error(exc: "email_login.EmailLoginError") -> JSONResponse:
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
    return JSONResponse(
        status_code=exc.status,
        content={"error": {"code": exc.code, "message": exc.message}},
        headers=headers,
    )


# Both limits use the limiter's resolved client (api_protection.py): the visitor
# IP the frontend vouches for with INTERNAL_API_KEY, else the edge IP Caddy saw.
# Forwarding headers a caller sets itself are ignored. Keyless requests in the
# fail-open tier share a few Vercel egress IPs, so strict per-IP limits there
# would throttle sign-in site-wide; they get coarse limits instead, and the
# per-address and global caps in the database stay the binding controls.
_SHARED_IP_TIERS = (api_protection.LEGACY, api_protection.INTERNAL)


def _shared_ip(key: str) -> bool:
    return key.split(":", 1)[0] in _SHARED_IP_TIERS


def email_code_request_limit(key: str) -> str:
    return "60/minute" if _shared_ip(key) else "5/minute;30/hour"


def email_code_verify_limit(key: str) -> str:
    return "240/minute" if _shared_ip(key) else "20/minute"


@app.post("/api/email-login/request-code", status_code=202)
@limiter.limit(email_code_request_limit)
def request_email_login_code(request: Request, body: EmailCodeRequestBody):
    """Email a one-time sign-in code. Same response whether or not an account exists."""
    try:
        with connection_scope():
            result = email_login.request_code(body.email)
    except email_login.EmailLoginError as exc:
        return _email_login_error(exc)
    except mysql.connector.errors.PoolError:
        # Opening the scope found no free pooled connection: a 503, not a 500.
        return _email_login_error(email_login.pool_busy_error())
    return {
        "message": "If that address can receive email, a sign-in code is on its way.",
        "expires_in": result.expires_in,
        "resend_after": result.resend_after,
    }


@app.post("/api/email-login/verify-code")
@limiter.limit(email_code_verify_limit)
def verify_email_login_code(request: Request, body: EmailCodeVerifyBody):
    """Check a code; on success return the account it signs into."""
    try:
        with connection_scope():
            user = email_login.verify_code(body.email, body.code)
    except email_login.EmailLoginError as exc:
        return _email_login_error(exc)
    except mysql.connector.errors.PoolError:
        # Opening the scope found no free pooled connection: a 503, not a 500.
        return _email_login_error(email_login.pool_busy_error())
    return {
        "id": user["id"],
        "email": user["email"],
        "name": user.get("name"),
        "picture_url": user.get("picture_url"),
    }


# ---------------------------------------------------------------------------
# Publication endpoints
# ---------------------------------------------------------------------------

@app.get("/api/publications", response_model=PaginatedPublications)
@limiter.shared_limit(data_limit, scope="data", exempt_when=is_internal)
@limiter.limit(search_limit, exempt_when=is_internal_or_not_search)
def list_publications(
    request: Request,
    response: Response,
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    year: str | None = Query(None),
    researcher_id: str | None = Query(None),
    status: str | None = Query(None),
    institution: str | None = Query(None),
    preset: str | None = Query(None),
    search: str | None = Query(None, max_length=MAX_QUERY_CHARS),
    event_type: str | None = Query(None),
    jel_code: str | None = Query(None),
    journal: str | None = Query(None, max_length=300),
):
    """List feed events (new papers and status changes).

    ``search`` finds words in titles, abstracts and author names (see
    backend/database/feed_search.py); it has its own rate limit on top of the
    shared data budget.

    Queries the feed_events table joined to papers. Only non-seed,
    non-published papers with known status generate events, so no
    include_seed parameter is needed.
    """
    paging = enforce_paging(request, page, per_page)
    per_page = paging.per_page
    researcher_ids = None
    if researcher_id:
        try:
            researcher_ids = [int(x) for x in researcher_id.split(",") if x.strip()]
        except ValueError:
            raise HTTPException(status_code=400, detail="researcher_id must be comma-separated integers")
    valid_presets = {"top20", "top5_rr_accepted", "has_top5", "following", "tracked", "top5_journals", "top5_and_field", "top100_repec", "repec_top50"}
    if preset and preset not in valid_presets:
        raise HTTPException(status_code=400, detail=f"Invalid preset value. Must be one of: {', '.join(sorted(valid_presets))}")

    followed_ids = None
    if preset == "following":
        opt_user = optional_user_sync(request)
        if opt_user:
            with connection_scope():
                followed_ids = get_followed_researcher_ids(opt_user["id"])
            if not followed_ids:
                return {"items": [], "total": 0, "page": page, "per_page": per_page, "pages": 0}
        else:
            return {"items": [], "total": 0, "page": page, "per_page": per_page, "pages": 0}

    # preset=tracked: updates on papers the signed-in user tracks.
    tracked_paper_ids = None
    if preset == "tracked":
        opt_user = optional_user_sync(request)
        if opt_user:
            with connection_scope():
                tracked_paper_ids = Database.get_tracked_paper_ids(opt_user["id"])
        if not tracked_paper_ids:
            return {"items": [], "total": 0, "page": page, "per_page": per_page, "pages": 0}

    status_list, institution_list = _parse_feed_filters(
        status=status, institution=institution, preset=preset,
        event_type=event_type,
    )

    offset = paging.offset
    with connection_scope():
        rows, total = search_feed_events(
            year=year, researcher_ids=researcher_ids,
            status_list=status_list or None,
            institution_list=institution_list or None,
            preset=preset, search=search, event_type=event_type,
            jel_code=jel_code, offset=offset, limit=per_page,
            followed_ids=followed_ids, journal=journal,
            paper_ids=tracked_paper_ids,
        )
        pages = cap_pages(math.ceil(total / per_page) if total else 0, paging)

        pub_ids = [row['paper_id'] for row in rows]
        authors_by_pub = get_authors_for_papers(pub_ids)
        coauthors_by_pub = get_coauthors_for_papers(pub_ids)
        links_by_pub = get_links_for_papers(pub_ids)
    items = [
        _format_feed_event(row, authors_by_pub.get(row['paper_id'], []),
                           coauthors_by_pub.get(row['paper_id'], []),
                           links_by_pub.get(row['paper_id'], []))
        for row in rows
    ]

    researcher_ids_set: set[int] = set()
    for author_list in authors_by_pub.values():
        for author in author_list:
            researcher_ids_set.add(author["id"])
    researcher_count = len(researcher_ids_set)

    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=600"
    # Signed-in callers are not capped, so shared caches must not mix them up.
    response.headers["Vary"] = "Authorization"
    return {
        "items": items,
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "researcher_count": researcher_count,
        "journal": journal,
        "journal_name": display_venue(journal.strip()) if journal and journal.strip() else None,
    }


def _build_publication_detail(publication_id: int) -> dict | None:
    """Build full publication detail response (all DB queries). Returns None if not found.

    Only the paper as it is now: its history (when it was found, earlier
    statuses, snapshots) is not published; admin views read it directly.
    """
    with connection_scope():
        row = get_paper_detail(publication_id)
        if not row:
            return None

        authors_map = get_authors_for_papers([publication_id])
        coauthors_map = get_coauthors_for_papers([publication_id])
        links_map = get_links_for_papers([publication_id])

    result = _format_publication(
        row, authors_map.get(publication_id, []),
        coauthors_map.get(publication_id, []),
        links_map.get(publication_id, []),
    )
    result["openalex_id"] = row.get('openalex_id')
    return result


@app.get("/api/publications/{publication_id}")
@limiter.shared_limit(data_limit, scope="data", exempt_when=is_internal)
def get_publication(request: Request, publication_id: int):
    # A former ?include_history=true is ignored (FastAPI drops unknown params).
    result = _publication_detail_cache.get_or_set(
        str(publication_id),
        lambda: _build_publication_detail(publication_id),
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Publication not found")
    return result


# ---------------------------------------------------------------------------
# Atom feed
# ---------------------------------------------------------------------------

ATOM_NS = "http://www.w3.org/2005/Atom"
ET.register_namespace("", ATOM_NS)
ATOM_MAX_AUTHORS = 10


def _build_atom_feed(items: list[dict], self_url: str) -> str:
    """Build an Atom XML feed string from formatted publication dicts."""
    feed = ET.Element("feed", xmlns=ATOM_NS)

    ET.SubElement(feed, "title").text = "Econ Newsfeed"
    ET.SubElement(feed, "id").text = FRONTEND_URL + "/"
    ET.SubElement(feed, "link", href=self_url, rel="self", type="application/atom+xml")
    ET.SubElement(feed, "link", href=FRONTEND_URL, rel="alternate", type="text/html")

    # Entries carry no event time (a paper's history is not published): every
    # <updated> is the hour the feed was built, which a reader learns anyway
    # when it polls. Readers tell entries apart by <id>.
    updated_at = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    updated_at = updated_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    ET.SubElement(feed, "updated").text = updated_at

    for item in items:
        entry = ET.SubElement(feed, "entry")
        paper_url = f"{FRONTEND_URL}/papers/{item['id']}"

        ET.SubElement(entry, "id").text = f"urn:econ-newsfeed:event:{item.get('event_id', item['id'])}"
        ET.SubElement(entry, "title").text = item["title"]
        ET.SubElement(entry, "link", href=paper_url, rel="alternate", type="text/html")
        ET.SubElement(entry, "updated").text = updated_at

        author_names = [f"{a['first_name']} {a['last_name']}" for a in item.get("authors", [])]
        if author_names:
            author_el = ET.SubElement(entry, "author")
            more = len(author_names) - ATOM_MAX_AUTHORS
            ET.SubElement(author_el, "name").text = (
                f"{', '.join(author_names[:ATOM_MAX_AUTHORS])} and {more} more"
                if more > 0 else ", ".join(author_names))

        parts = []
        # What the paper is now, never what it was before.
        status = item.get("new_status") or item.get("status")
        if item.get("event_type") == "new_paper":
            parts.append("New paper")
        elif status:
            parts.append(status.replace("_", " ").capitalize())
        event_venue = item.get("event_venue", item.get("venue"))
        if event_venue:
            parts.append(event_venue)
        if item.get("year"):
            parts.append(str(item["year"]))
        if item.get("abstract"):
            parts.append(item["abstract"][:500])

        if parts:
            ET.SubElement(entry, "summary").text = " | ".join(parts)

        if item.get("doi"):
            ET.SubElement(entry, "link", href=f"https://doi.org/{item['doi']}", rel="related", title="DOI")

    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(feed, encoding="unicode")


@app.get("/api/feed.xml")
@limiter.limit("30/minute;300/hour")
def atom_feed(
    request: Request,
    response: Response,
    status: str | None = Query(None),
    institution: str | None = Query(None),
    preset: str | None = Query(None),
    year: str | None = Query(None),
    search: str | None = Query(None, max_length=200),
    event_type: str | None = Query(None),
    jel_code: str | None = Query(None),
    journal: str | None = Query(None, max_length=300),
):
    """Atom feed of recent publications, supports same filters as /api/publications."""
    status_list, institution_list = _parse_feed_filters(
        status=status, institution=institution, preset=preset,
        event_type=event_type,
    )

    with connection_scope():
        rows, _ = search_feed_events(
            year=year, status_list=status_list or None,
            institution_list=institution_list or None,
            preset=preset, search=search, event_type=event_type,
            jel_code=jel_code, offset=0, limit=50, journal=journal,
        )
        pub_ids = [row['paper_id'] for row in rows]
        authors_by_pub = get_authors_for_papers(pub_ids)

    items = [
        _format_feed_event(row, authors_by_pub.get(row['paper_id'], []))
        for row in rows
    ]

    self_url = str(request.url)
    xml = _build_atom_feed(items, self_url)

    response.headers["Cache-Control"] = "public, max-age=900, stale-while-revalidate=1800"
    return Response(content=xml, media_type="application/atom+xml; charset=utf-8")


# ---------------------------------------------------------------------------
# Researcher helpers
# ---------------------------------------------------------------------------


def _get_website_url(urls: list[dict]) -> str | None:
    """Return the homepage URL from a researcher's URL list, or None."""
    for u in urls:
        if u["page_type"].upper() in ("HOME", "HOMEPAGE"):
            return u["url"]
    # Fallback: return first URL if no homepage found
    return urls[0]["url"] if urls else None



# ---------------------------------------------------------------------------
# Researcher endpoints
# ---------------------------------------------------------------------------

@app.get("/api/fields")
@limiter.limit("60/minute", exempt_when=is_internal)
def list_fields(request: Request, response: Response):
    def _fetch():
        rows = fetch_all("SELECT id, name, slug FROM research_fields ORDER BY name")
        return {"items": [{"id": r['id'], "name": r['name'], "slug": r['slug']} for r in rows]}

    response.headers["Cache-Control"] = "public, max-age=3600"
    return _fields_cache.get_or_set(_fetch)


@app.get("/api/jel-codes")
@limiter.limit("60/minute", exempt_when=is_internal)
def list_jel_codes(request: Request, response: Response):
    def _fetch():
        return {"items": get_all_jel_codes()}

    response.headers["Cache-Control"] = "public, max-age=3600"
    return _jel_codes_cache.get_or_set(_fetch)


@app.get("/api/filter-options")
@limiter.limit("30/minute", exempt_when=is_internal)
def get_filter_options(request: Request, response: Response):
    def _fetch():
        # One entry per canonical institution; affiliations not resolved yet
        # (before scripts/harmonize_institutions.py has run) are listed as found.
        institutions = fetch_all(
            "SELECT DISTINCT i.name AS affiliation FROM institutions i "
            "JOIN researchers r ON r.institution_id = i.id AND r.hidden = FALSE "
            "UNION "
            "SELECT DISTINCT affiliation FROM researchers "
            "WHERE institution_id IS NULL AND affiliation IS NOT NULL AND affiliation != '' "
            "AND hidden = FALSE "
            "ORDER BY affiliation"
        )
        positions = fetch_all(
            "SELECT DISTINCT position FROM researchers "
            "WHERE position IS NOT NULL AND position != '' AND hidden = FALSE "
            "ORDER BY position"
        )
        fields = fetch_all(
            "SELECT id, name, slug FROM research_fields ORDER BY name"
        )
        return {
            "institutions": [r['affiliation'] for r in institutions],
            "positions": [r['position'] for r in positions],
            "fields": [{"id": r['id'], "name": r['name'], "slug": r['slug']} for r in fields],
            "researchers": [],  # Legacy shape; names are loaded by the capped chooser endpoint.
        }

    response.headers["Cache-Control"] = "public, max-age=600"
    return _filter_options_cache.get_or_set(_fetch)


@app.get("/api/researcher-options")
@limiter.limit(options_limit, exempt_when=is_internal)
def get_researcher_options(
    request: Request,
    response: Response,
    search: str = Query("", max_length=200),
    ids: str | None = Query(None, max_length=600),
):
    selected_ids = None
    if ids:
        try:
            selected_ids = list(dict.fromkeys(int(value) for value in ids.split(",")))
        except ValueError:
            raise HTTPException(status_code=400, detail="ids must be comma-separated positive integers")
        if len(selected_ids) > 50 or any(value <= 0 or value > 2147483647 for value in selected_ids):
            raise HTTPException(status_code=400, detail="Choose at most 50 valid researcher IDs")
    search = search.strip()
    if selected_ids and search:
        raise HTTPException(status_code=400, detail="Use search or ids, not both")
    if not selected_ids and len(search) < 2:
        return {"items": []}
    with connection_scope():
        rows = search_researcher_options(search=search, researcher_ids=selected_ids)
    response.headers["Cache-Control"] = "public, max-age=60"
    return {"items": rows}


@app.get("/api/researchers", response_model=PaginatedResearchers)
@limiter.shared_limit(data_limit, scope="data", exempt_when=is_internal)
def list_researchers(
    request: Request,
    response: Response,
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    institution: str | None = Query(None),
    field: str | None = Query(None),
    position: str | None = Query(None),
    preset: str | None = Query(None),
    search: str | None = Query(None, max_length=200),
):
    valid_presets = {"top20", "top5_rr_accepted", "has_top5"}
    if preset and preset not in valid_presets:
        raise HTTPException(status_code=400, detail=f"Invalid preset value. Must be one of: {', '.join(sorted(valid_presets))}")

    paging = enforce_paging(request, page, per_page)
    per_page = paging.per_page
    offset = paging.offset
    with connection_scope():
        rows, total = search_researchers(
            search=search, institution=institution, field_slug=field,
            position=position, preset=preset,
            offset=offset, limit=per_page,
        )
        pages = cap_pages(math.ceil(total / per_page) if total else 0, paging)

        researcher_ids = [r['id'] for r in rows]
        urls_by_researcher = get_urls_for_researchers(researcher_ids)
        pub_counts = get_pub_counts_for_researchers(researcher_ids)
        fields_by_researcher = get_fields_for_researchers(researcher_ids)
        jel_map = get_jel_codes_for_researchers(researcher_ids)
        bio_quotes = get_bio_quote_sources(researcher_ids)
        # Similar-spelling matches rank after every strict one, so they reach
        # the first page whenever they matter.
        suggestion = (
            researcher_search_suggestion(search)
            if search and any(r.get('match') == "similar" for r in rows) else None
        )
    items = [
        {
            "id": r['id'],
            "first_name": r['first_name'],
            "last_name": r['last_name'],
            "position": r['position'],
            "affiliation": r['affiliation'],
            "description": r['description'],
            **bio_source(r['description'], bio_quotes.get(r['id'])),
            "urls": urls_by_researcher.get(r['id'], []),
            "website_url": _get_website_url(urls_by_researcher.get(r['id'], [])),
            "publication_count": pub_counts.get(r['id'], 0),
            "fields": fields_by_researcher.get(r['id'], []),
            "jel_codes": jel_map.get(r['id'], []),
            "match": r.get('match'),
        }
        for r in rows
    ]
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=600"
    # Signed-in callers are not capped, so shared caches must not mix them up.
    response.headers["Vary"] = "Authorization"
    return {
        "items": items,
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "suggestion": suggestion,
    }


def _build_researcher_detail(researcher_id: int) -> dict | None:
    """Build full researcher detail response (all DB queries). Returns None if not found."""
    with connection_scope():
        row = get_researcher_detail(researcher_id)
        if not row:
            return None

        urls_map = get_urls_for_researchers([researcher_id])
        urls = urls_map.get(researcher_id, [])
        pub_counts = get_pub_counts_for_researchers([researcher_id])
        pub_count = pub_counts.get(researcher_id, 0)
        fields_map = get_fields_for_researchers([researcher_id])
        fields = fields_map.get(researcher_id, [])
        jel_codes = get_jel_codes_for_researcher(researcher_id)

        pub_rows = get_researcher_papers(researcher_id)
        pub_ids = [pr['id'] for pr in pub_rows]
        authors_by_pub = get_authors_for_papers(pub_ids)
        coauthors_by_pub = get_coauthors_for_papers(pub_ids)
        links_by_pub = get_links_for_papers(pub_ids)

        bio_quotes = get_bio_quote_sources([researcher_id]).get(researcher_id, {})

    publications = [
        _format_researcher_publication(pr, researcher_id, authors_by_pub.get(pr['id'], []),
                                       coauthors_by_pub.get(pr['id'], []),
                                       links_by_pub.get(pr['id'], []))
        for pr in pub_rows
    ]

    result = {
        "id": row['id'],
        "first_name": row['first_name'],
        "last_name": row['last_name'],
        "position": row['position'],
        "affiliation": row['affiliation'],
        "description": row['description'],
        **bio_source(row['description'], bio_quotes),
        "openalex_author_id": row.get('openalex_author_id'),
        "urls": urls,
        "website_url": _get_website_url(urls),
        "publication_count": pub_count,
        "fields": fields,
        "jel_codes": jel_codes,
        "publications": publications,
    }

    return result


@app.get("/api/researchers/{researcher_id}")
@limiter.shared_limit(data_limit, scope="data", exempt_when=is_internal)
def get_researcher(request: Request, researcher_id: int):
    # No ?include_history: past affiliations, positions and bios are not published.
    result = _researcher_detail_cache.get_or_set(
        str(researcher_id),
        lambda: _build_researcher_detail(researcher_id),
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Researcher not found")
    return result


# ---------------------------------------------------------------------------
# Sitemap data (ids + last-modified times for the frontend's sitemap.xml)
# ---------------------------------------------------------------------------

# A sitemap file may hold 50,000 URLs; smaller chunks keep each query and
# response light.
SITEMAP_PAGE_SIZE = 10_000
_SITEMAP_KINDS = {
    "researchers": (count_sitemap_researchers, get_sitemap_researchers),
    "papers": (count_sitemap_papers, get_sitemap_papers),
}
_sitemap_cache = _KeyedTTLCache(3600, max_keys=64)  # 1 hour


def _build_sitemap_index() -> dict:
    with connection_scope():
        counts = {kind: count() for kind, (count, _) in _SITEMAP_KINDS.items()}
    return {
        "page_size": SITEMAP_PAGE_SIZE,
        **{
            kind: {"count": n, "pages": math.ceil(n / SITEMAP_PAGE_SIZE)}
            for kind, n in counts.items()
        },
    }


def _sitemap_lastmod(value: datetime | str | None) -> str | None:
    """W3C datetime (UTC) for <lastmod>. GREATEST() over mixed operands can
    come back from MySQL as a 'YYYY-MM-DD HH:MM:SS' string."""
    if not value:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().rstrip("Z"))
        except ValueError:
            return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.replace(microsecond=0).isoformat() + "Z"


def _build_sitemap_page(kind: str, page: int) -> dict:
    _, fetch = _SITEMAP_KINDS[kind]
    with connection_scope():
        rows = fetch(page * SITEMAP_PAGE_SIZE, SITEMAP_PAGE_SIZE)
    return {
        "items": [
            {"id": r["id"], "lastmod": _sitemap_lastmod(r["lastmod"])}
            for r in rows
        ]
    }


_site_stats_cache = _TTLCache(900)  # 15 minutes


@app.get("/api/stats")
@limiter.limit("30/minute", exempt_when=is_internal)
def site_stats(request: Request, response: Response):
    """Aggregate coverage and activity numbers for the About page (no per-item data)."""
    def _fetch():
        with connection_scope():
            return get_site_stats()

    response.headers["Cache-Control"] = "public, max-age=900"
    return _site_stats_cache.get_or_set(_fetch)


@app.get("/api/sitemap")
@limiter.limit("30/minute", exempt_when=is_internal)
def sitemap_index(request: Request, response: Response):
    """How many sitemap chunks of each kind exist (for /sitemap.xml)."""
    result = _sitemap_cache.get_or_set("index", _build_sitemap_index)
    response.headers["Cache-Control"] = "public, max-age=3600"
    return result


@app.get("/api/sitemap/{kind}")
@limiter.limit("30/minute", exempt_when=is_internal)
def sitemap_page(request: Request, response: Response, kind: str, page: int = Query(0, ge=0, le=1000)):
    """One chunk of ids with last-modified times, ordered by id."""
    if kind not in _SITEMAP_KINDS:
        raise HTTPException(status_code=404, detail="Unknown sitemap")
    # Pages past the end 404 from the (cached) counts without running the
    # chunk query, so arbitrary page numbers can't be used to load the DB.
    index = _sitemap_cache.get_or_set("index", _build_sitemap_index)
    if page >= index[kind]["pages"]:
        raise HTTPException(status_code=404, detail="Sitemap page out of range")
    result = _sitemap_cache.get_or_set(f"{kind}:{page}", lambda: _build_sitemap_page(kind, page))
    response.headers["Cache-Control"] = "public, max-age=3600"
    return result


# ---------------------------------------------------------------------------
# Scrape endpoints
# ---------------------------------------------------------------------------

@app.post("/api/scrape", status_code=201)
async def trigger_scrape(request: Request):
    _require_api_key(request)

    # Check if a scrape is already running (DB advisory lock, works across workers)
    if scheduler.is_scrape_running():
        raise HTTPException(
            status_code=409,
            detail="A scrape is already running. Wait for it to complete.",
        )

    # run_scrape_job() creates its own scrape_log entry (and acquires the
    # advisory lock).  Do NOT create one here — that produces an orphan
    # "running" row that never gets updated.
    t = threading.Thread(
        target=as_worker(run_scrape_job), daemon=False, name="manual-scrape"
    )
    t.start()

    return {
        "status": "running",
        "started_at": _iso_z(datetime.now(timezone.utc)),
    }


@app.get("/api/scrape/status")
@limiter.limit("60/minute")
def scrape_status(request: Request):
    _require_api_key(request)
    row = fetch_one(
        """
        SELECT id, status, started_at, finished_at,
               urls_checked, urls_changed, pubs_extracted
        FROM scrape_log
        ORDER BY id DESC
        LIMIT 1
        """
    )

    interval = scheduler.SCRAPE_INTERVAL_HOURS

    if not row:
        return {"last_scrape": None, "next_scrape_at": None, "interval_hours": interval}

    started_at = row['started_at']
    next_scrape = _iso_z(started_at + timedelta(hours=interval)) if started_at else None

    return {
        "last_scrape": {
            "id": row['id'],
            "status": row['status'],
            "started_at": _iso_z(row['started_at']),
            "finished_at": _iso_z(row['finished_at']),
            "urls_checked": row['urls_checked'],
            "urls_changed": row['urls_changed'],
            "pubs_extracted": row['pubs_extracted'],
        },
        "next_scrape_at": next_scrape,
        "interval_hours": interval,
    }
