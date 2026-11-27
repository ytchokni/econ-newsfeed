"""Ingest working papers from email newsletters (NBER, CEPR, IZA, etc.).

Reads unread emails from a dedicated Gmail inbox via OAuth2, extracts
paper metadata with the LLM, saves to the database, and emits feed events.
"""
import base64
import logging
import os
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Optional

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from pydantic import BaseModel, field_validator

from backend.database import compute_title_hash, execute_query, fetch_one, get_connection, log_llm_usage
from backend.llm.client import extract_json, get_model
from backend.pipeline.publication import (
    clean_title,
    validate_publication,
    _coerce_year,
    _validate_url_scheme,
)
from backend.pipeline.paper_saver import SaveResult
from backend.config import guard_text_fields

logger = logging.getLogger(__name__)

GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]

class NewsletterPaper(BaseModel):
    title: str
    authors: list[list[str]]
    year: Optional[str] = None
    venue: Optional[str] = None
    abstract: Optional[str] = None
    draft_url: Optional[str] = None
    series: Optional[str] = None

    @field_validator("year", mode="before")
    @classmethod
    def coerce_year(cls, v: object) -> str | None:
        return _coerce_year(v)

    @field_validator("draft_url", mode="before")
    @classmethod
    def validate_url(cls, v: object) -> str | None:
        return _validate_url_scheme(v)


class NewsletterExtractionList(BaseModel):
    papers: list[NewsletterPaper]


def _get_gmail_service():
    client_id = os.environ.get("GMAIL_CLIENT_ID")
    client_secret = os.environ.get("GMAIL_CLIENT_SECRET")
    refresh_token = os.environ.get("GMAIL_REFRESH_TOKEN")

    if not all([client_id, client_secret, refresh_token]):
        raise EnvironmentError(
            "GMAIL_CLIENT_ID, GMAIL_CLIENT_SECRET, and GMAIL_REFRESH_TOKEN must be set"
        )

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=GMAIL_SCOPES,
    )
    creds.refresh(Request())
    return build("gmail", "v1", credentials=creds)


def _is_processed(gmail_msg_id: str) -> bool:
    """Check if this Gmail message has already been ingested."""
    row = fetch_one(
        "SELECT 1 FROM newsletter_emails WHERE gmail_msg_id = %s", (gmail_msg_id,),
    )
    return row is not None


def _mark_processed(gmail_msg_id: str, subject: str, papers_saved: int) -> None:
    """Record that this Gmail message has been ingested."""
    execute_query(
        """INSERT IGNORE INTO newsletter_emails (gmail_msg_id, subject, papers_saved, processed_at)
           VALUES (%s, %s, %s, %s)""",
        (gmail_msg_id, subject[:500], papers_saved, datetime.now(timezone.utc)),
    )


def _get_unprocessed_emails(service, max_results: int = 50) -> list[dict]:
    """Fetch emails, filtering out already-processed ones."""
    results = service.users().messages().list(
        userId="me", maxResults=max_results,
    ).execute()

    messages = results.get("messages", [])
    if not messages:
        return []

    full_messages = []
    for msg_stub in messages:
        if _is_processed(msg_stub["id"]):
            continue
        msg = service.users().messages().get(
            userId="me", id=msg_stub["id"], format="full",
        ).execute()
        full_messages.append(msg)

    return full_messages


def _extract_email_body(msg: dict) -> str:
    """Extract the text body from a Gmail message."""
    payload = msg.get("payload", {})

    def _decode_part(part: dict) -> str | None:
        body = part.get("body", {})
        data = body.get("data")
        if data:
            return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
        return None

    def _walk_parts(parts: list[dict], mime_pref: str) -> str | None:
        for part in parts:
            if part.get("mimeType") == mime_pref:
                decoded = _decode_part(part)
                if decoded:
                    return decoded
            sub_parts = part.get("parts", [])
            if sub_parts:
                result = _walk_parts(sub_parts, mime_pref)
                if result:
                    return result
        return None

    parts = payload.get("parts", [])
    if parts:
        for pref in ["text/plain", "text/html"]:
            result = _walk_parts(parts, pref)
            if result:
                return result

    direct = _decode_part(payload)
    if direct:
        return direct

    return ""


def _get_email_subject(msg: dict) -> str:
    headers = msg.get("payload", {}).get("headers", [])
    for h in headers:
        if h["name"].lower() == "subject":
            return h["value"]
    return "(no subject)"


def _get_email_date(msg: dict) -> datetime:
    headers = msg.get("payload", {}).get("headers", [])
    for h in headers:
        if h["name"].lower() == "date":
            try:
                return parsedate_to_datetime(h["value"]).astimezone(timezone.utc)
            except Exception:
                break
    ts_ms = int(msg.get("internalDate", 0))
    if ts_ms:
        return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
    return datetime.now(timezone.utc)


def _build_newsletter_prompt(body: str, subject: str) -> str:
    max_chars = int(os.environ.get("CONTENT_MAX_CHARS", "20000"))
    return f"""Extract all academic papers/working papers from this newsletter email.

Subject: {subject}

For each paper, extract:
- title: the full paper title, copied exactly as it appears
- authors: a list of [first_name, last_name] pairs
- year: the year as a 4-digit string, or null
- venue: journal name, working paper series (e.g. "NBER Working Paper", "CEPR Discussion Paper"), or null
- abstract: the abstract if included, or null
- draft_url: URL to the paper/PDF if included, or null
- series: the working paper series name (e.g. "NBER", "CEPR", "IZA"), or null

Only extract actual academic papers. Ignore email boilerplate, ads, footer links, unsubscribe text, and editorial commentary.

If no papers are found, return an empty list.

Email body:
{body[:max_chars]}"""


def _save_newsletter_paper(pub: dict, source: str, event_date: datetime) -> SaveResult | None:
    """Save a single newsletter paper to the database."""
    title = clean_title(pub["title"].strip()) if pub["title"] else ""
    pub = guard_text_fields(
        dict(pub, title=title),
        ["title", "abstract", "venue"],
        context=f"newsletter ({source})",
    )
    title = pub["title"]
    title_hash = compute_title_hash(title)

    with get_connection() as conn:
        cursor = conn.cursor(buffered=True)
        try:
            cursor.execute(
                """INSERT IGNORE INTO papers
                   (source_url, title, title_hash, year, venue, abstract,
                    discovered_at, status, draft_url, is_seed)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    f"newsletter://{source}",
                    title, title_hash,
                    pub.get("year"), pub.get("venue"), pub.get("abstract"),
                    event_date, "working_paper",
                    pub.get("draft_url"), False,
                ),
            )

            if cursor.lastrowid:
                paper_id = cursor.lastrowid
                is_new = True
            else:
                cursor.execute("SELECT id FROM papers WHERE title_hash = %s", (title_hash,))
                row = cursor.fetchone()
                if not row:
                    return None
                paper_id = row[0]
                is_new = False

            from backend.database import get_researcher_id

            for author_order, author in enumerate(pub.get("authors", []), start=1):
                if not author:
                    continue
                if len(author) == 1:
                    first_name, last_name = "", author[0]
                elif len(author) == 2:
                    first_name, last_name = author
                else:
                    first_name = " ".join(author[:-1])
                    last_name = author[-1]

                author_id = get_researcher_id(first_name, last_name, conn=conn)
                if author_id is not None:
                    cursor.execute(
                        "INSERT IGNORE INTO authorship (researcher_id, publication_id, author_order) VALUES (%s, %s, %s)",
                        (author_id, paper_id, author_order),
                    )

            conn.commit()
            return SaveResult(
                paper_id=paper_id,
                title=title,
                is_new=is_new,
                new_to_this_url=is_new,
                status="working_paper",
            )
        except Exception as e:
            conn.rollback()
            logger.error("Error saving newsletter paper '%s': %s", title[:60], e)
            return None
        finally:
            cursor.close()


def _emit_newsletter_events(results: list[SaveResult], event_date: datetime) -> int:
    """Create feed events for new newsletter papers (skip baseline checks)."""
    created = 0
    with get_connection() as conn:
        cursor = conn.cursor(buffered=True)
        for r in results:
            if not r.is_new:
                continue
            cursor.execute(
                """INSERT INTO feed_events (paper_id, event_type, new_status, created_at)
                   VALUES (%s, 'new_paper', %s, %s)""",
                (r.paper_id, r.status, event_date),
            )
            created += 1
        conn.commit()
        cursor.close()
    return created


def ingest_newsletters(max_emails: int = 50) -> dict:
    """Main entry point: fetch emails, extract papers, save, emit events.

    Returns a summary dict with counts.
    """
    service = _get_gmail_service()

    emails = _get_unprocessed_emails(service, max_results=max_emails)
    if not emails:
        logger.info("No unprocessed newsletter emails found")
        return {"emails": 0, "papers_extracted": 0, "papers_saved": 0, "events": 0}

    logger.info("Found %d unprocessed emails", len(emails))

    model = get_model()
    total_extracted = 0
    total_saved = 0
    total_events = 0

    for msg in emails:
        msg_id = msg["id"]
        subject = _get_email_subject(msg)
        email_date = _get_email_date(msg)
        body = _extract_email_body(msg)

        if not body or len(body.strip()) < 50:
            logger.info("Skipping empty email: %s", subject)
            _mark_processed(msg_id, subject, 0)
            continue

        logger.info("Processing: %s (%s)", subject, email_date.date())

        prompt = _build_newsletter_prompt(body, subject)
        result = extract_json(prompt, NewsletterExtractionList, max_tokens=32000)

        if result.usage is not None:
            log_llm_usage(
                "publication_extraction", model, result.usage,
                context_url=f"newsletter://{subject[:100]}",
            )

        if result.parsed is None:
            logger.warning("LLM extraction failed for email: %s", subject)
            continue

        papers = result.parsed.papers
        logger.info("Extracted %d papers from: %s", len(papers), subject)
        total_extracted += len(papers)

        save_results = []
        for paper in papers:
            d = paper.model_dump()
            if not validate_publication(d):
                logger.info("Validation dropped: %s", d.get("title", "<no title>"))
                continue
            series = d.pop("series", None) or subject[:50]
            sr = _save_newsletter_paper(d, series, email_date)
            if sr:
                save_results.append(sr)

        total_saved += len(save_results)

        events = _emit_newsletter_events(save_results, email_date)
        total_events += events

        _mark_processed(msg_id, subject, len(save_results))
        logger.info("Saved %d papers, %d events from: %s", len(save_results), events, subject)

    summary = {
        "emails": len(emails),
        "papers_extracted": total_extracted,
        "papers_saved": total_saved,
        "events": total_events,
    }
    logger.info("Newsletter ingestion complete: %s", summary)
    return summary
