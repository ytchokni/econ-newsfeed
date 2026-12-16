"""Bulk-sender practice for outgoing email: sender name, Reply-To, plain text,
link domains, List-Unsubscribe with mailto, and the Resend bounce/complaint
webhook that suppresses the digest."""
import json
import re
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import unquote, urlparse

import pytest

import backend.database.email_suppressions as suppressions
import backend.database.users as users_mod
import backend.digest as digest
import backend.email_login as email_login
from backend import mail

ROOT = Path(__file__).resolve().parent.parent
WEBHOOK_SECRET = "whsec_" + "MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"  # base64 of 24 test bytes
SITE = "http://localhost:3000"


# ---------------------------------------------------------------------------
# Sender, Reply-To
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    ("digest@econnewsfeed.org", "Econ Newsfeed <digest@econnewsfeed.org>"),
    ("  digest@econnewsfeed.org ", "Econ Newsfeed <digest@econnewsfeed.org>"),
    ("Econ Newsfeed <login@econnewsfeed.org>", "Econ Newsfeed <login@econnewsfeed.org>"),
    ("", ""),
])
def test_sender_always_carries_the_site_name(value, expected):
    assert mail.with_sender_name(value) == expected


def test_reply_to_prefers_email_reply_to_then_contact_email(monkeypatch):
    monkeypatch.delenv("EMAIL_REPLY_TO", raising=False)
    monkeypatch.delenv("CONTACT_EMAIL", raising=False)
    assert mail.reply_to() is None
    monkeypatch.setenv("CONTACT_EMAIL", "owner@example.org")
    assert mail.reply_to() == "owner@example.org"
    monkeypatch.setenv("EMAIL_REPLY_TO", "Econ Newsfeed <hello@example.org>")
    assert mail.reply_to() == "hello@example.org"
    monkeypatch.setenv("EMAIL_REPLY_TO", "not-an-address")
    assert mail.reply_to() == "owner@example.org"


def test_site_url_drops_trailing_slash(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://www.econnewsfeed.org/")
    assert mail.site_url() == "https://www.econnewsfeed.org"


def test_send_email_sets_named_sender_reply_to_and_text(monkeypatch):
    monkeypatch.setenv("CONTACT_EMAIL", "owner@example.org")
    monkeypatch.delenv("EMAIL_REPLY_TO", raising=False)
    with patch.object(digest, "RESEND_API_KEY", "re_test"), \
         patch.object(digest, "DIGEST_FROM_EMAIL", "digest@econnewsfeed.org"), \
         patch("backend.digest.resend.Emails.send") as send:
        assert digest._send_email("a@example.test", "Subject", "<p>x</p>", "x")
    params = send.call_args.args[0]
    assert params["from"] == "Econ Newsfeed <digest@econnewsfeed.org>"
    assert params["reply_to"] == "owner@example.org"
    assert params["text"] == "x"


def test_send_email_without_reply_mailbox_sets_no_reply_to(monkeypatch):
    monkeypatch.delenv("CONTACT_EMAIL", raising=False)
    monkeypatch.delenv("EMAIL_REPLY_TO", raising=False)
    with patch.object(digest, "RESEND_API_KEY", "re_test"), \
         patch("backend.digest.resend.Emails.send") as send:
        assert digest._send_email("a@example.test", "S", "<p>x</p>", "x")
    assert "reply_to" not in send.call_args.args[0]


def test_send_email_refuses_html_only_mail():
    with patch.object(digest, "RESEND_API_KEY", "re_test"), \
         patch("backend.digest.resend.Emails.send") as send, \
         pytest.raises(ValueError):
        digest._send_email("a@example.test", "S", "<p>x</p>")
    send.assert_not_called()


# ---------------------------------------------------------------------------
# List-Unsubscribe
# ---------------------------------------------------------------------------

def test_list_unsubscribe_has_https_first_then_mailto():
    url = "https://www.econnewsfeed.org/api/users/unsubscribe?token=u2.1.abc"
    headers = digest.unsubscribe_headers(url, "owner@example.org")
    https_part, mailto_part = headers["List-Unsubscribe"].split(", ")
    assert https_part == f"<{url}>"
    assert mailto_part.startswith("<mailto:owner@example.org?subject=Unsubscribe%20")
    assert url in unquote(mailto_part)
    assert headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


def test_weekly_digest_adds_mailto_when_a_reply_mailbox_exists(monkeypatch):
    monkeypatch.setenv("CONTACT_EMAIL", "owner@example.org")
    recipient = {
        "id": 42, "email": "user@example.test", "name": "Ann Lee",
        "last_digest_sent": None,
        "created_at": datetime(2026, 5, 1, tzinfo=timezone.utc),
        "researcher_ids": [1],
    }
    event = {
        "paper_id": 100, "event_id": 10, "title": "Trade", "status": "working_paper",
        "first_name": "Alice", "last_name": "Smith", "created_at": datetime.now(timezone.utc),
    }
    with patch("backend.digest.Database") as db, \
         patch("backend.digest._send_email", return_value=True) as send, \
         patch("backend.digest.record_digest_delivery"):
        db.get_digest_recipients.return_value = [recipient]
        db.get_feed_events_for_researchers.return_value = [event]
        db.generate_unsubscribe_token.return_value = "u2.42.sig"
        assert digest.run_weekly_digest() == 1
    _to, _subject, html, text, headers = send.call_args.args
    assert "<mailto:owner@example.org?" in headers["List-Unsubscribe"]
    assert "Hi Ann," in text and "Hi Ann," in html


# ---------------------------------------------------------------------------
# Link domains: every link points at the site, never at the API host
# ---------------------------------------------------------------------------

def _links(body: str) -> list[str]:
    hrefs = re.findall(r'href="([^"]+)"', body)
    bare = re.findall(r"https?://[^\s\"<>)]+", body)
    return hrefs + bare


def _assert_site_links_only(body: str):
    links = _links(body)
    assert links
    for link in links:
        link = link.replace("&amp;", "&")
        assert urlparse(link).netloc == urlparse(SITE).netloc, link
        assert "duckdns" not in link


def test_digest_links_only_point_at_the_site():
    event = {
        "paper_id": 100, "event_id": 10, "title": "Trade", "status": "working_paper",
        "first_name": "Alice", "last_name": "Smith",
    }
    url = digest.unsubscribe_link("u2.1.sig")
    since, until = datetime(2026, 6, 1, tzinfo=timezone.utc), datetime(2026, 6, 8, tzinfo=timezone.utc)
    html = digest._render_digest_html([event], "Ann", url, since, until, more=3)
    text = digest._render_digest_text([event], "Ann", url, since, until, more=3)
    _assert_site_links_only(html)
    _assert_site_links_only(text)
    assert "<img" not in html  # no images, so no image-to-text ratio to worry about


def test_login_email_links_only_point_at_the_site_and_has_text():
    subject, text, html = email_login._render_email("123456")
    assert "123456" in text and "123456" in html
    _assert_site_links_only(html)
    _assert_site_links_only(text)
    assert '<html lang="en">' in html


# ---------------------------------------------------------------------------
# Svix signature
# ---------------------------------------------------------------------------

def _signed_headers(body: bytes, *, secret=WEBHOOK_SECRET, ts=None, msg_id="msg_1"):
    ts = str(int(time.time()) if ts is None else ts)
    return {
        "svix-id": msg_id,
        "svix-timestamp": ts,
        "svix-signature": "v1," + mail.sign_webhook(secret, msg_id, ts, body),
    }


def test_webhook_signature_round_trip_and_rotation():
    body = b'{"type":"email.delivered"}'
    headers = _signed_headers(body)
    assert mail.verify_webhook(WEBHOOK_SECRET, headers, body)
    # During a secret rotation Svix sends several signatures; one match is enough.
    headers["svix-signature"] = "v1,bogus " + headers["svix-signature"]
    assert mail.verify_webhook(WEBHOOK_SECRET, headers, body)


def test_webhook_signature_rejects_tampering_staleness_and_missing_parts():
    body = b'{"type":"email.complained"}'
    headers = _signed_headers(body)
    assert not mail.verify_webhook(WEBHOOK_SECRET, headers, body + b" ")
    assert not mail.verify_webhook("whsec_" + "QUJDREVGR0g=", headers, body)
    assert not mail.verify_webhook("", headers, body)
    assert not mail.verify_webhook("whsec_not base64!", headers, body)
    stale = _signed_headers(body, ts=int(time.time()) - 600)
    assert not mail.verify_webhook(WEBHOOK_SECRET, stale, body)
    # A garbage non-ASCII signature is a mismatch, not an exception.
    assert not mail.verify_webhook(WEBHOOK_SECRET, {**headers, "svix-signature": "v1,ünïcödé"}, body)
    for missing in ("svix-id", "svix-timestamp", "svix-signature"):
        partial = {k: v for k, v in headers.items() if k != missing}
        assert not mail.verify_webhook(WEBHOOK_SECRET, partial, body)


# ---------------------------------------------------------------------------
# Webhook endpoint
# ---------------------------------------------------------------------------

@contextmanager
def _noop_connection_scope():
    yield None


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("RESEND_WEBHOOK_SECRET", WEBHOOK_SECRET)
    with (
        patch("backend.api.create_tables"),
        patch("backend.api.start_scheduler"),
        patch("backend.api.shutdown_scheduler"),
        patch("backend.api.connection_scope", _noop_connection_scope),
        patch("backend.auth.connection_scope", _noop_connection_scope),
    ):
        from backend.api import app, limiter
        from fastapi.testclient import TestClient
        limiter.reset()
        with TestClient(app) as c:
            yield c


@pytest.fixture
def record():
    with patch("backend.api.email_suppressions.record_suppression") as mock_record:
        yield mock_record


def _post(client, event: dict, **kwargs):
    body = json.dumps(event).encode()
    return client.post("/api/webhooks/resend", content=body,
                       headers={**_signed_headers(body, **kwargs), "content-type": "application/json"})


def test_complaint_suppresses_the_recipient(client, record):
    resp = _post(client, {"type": "email.complained",
                          "data": {"email_id": "e1", "to": ["Reader@Example.com"]}})
    assert resp.status_code == 200 and resp.json()["suppressed"] == 1
    record.assert_called_once_with("Reader@Example.com", "complaint",
                                   detail="spam complaint", resend_email_id="e1")


def test_permanent_bounce_suppresses(client, record):
    bounce = {"type": "Permanent", "subType": "General", "message": "No such user"}
    resp = _post(client, {"type": "email.bounced",
                          "data": {"email_id": "e2", "to": "gone@example.com", "bounce": bounce}})
    assert resp.status_code == 200 and resp.json()["suppressed"] == 1
    args, kwargs = record.call_args
    assert args == ("gone@example.com", "bounce")
    assert "No such user" in kwargs["detail"]


@pytest.mark.parametrize("bounce", [
    {"type": "Transient"},
    {"type": "Undetermined", "message": "Unknown failure"},
    {"type": "SomethingNew"},
    {},
    None,
])
def test_non_permanent_or_unlabelled_bounce_changes_nothing(client, record, bounce):
    """A bounce suppression never lifts, so only an explicit Permanent counts."""
    data = {"to": ["maybe@example.com"]}
    if bounce is not None:
        data["bounce"] = bounce
    resp = _post(client, {"type": "email.bounced", "data": data})
    assert resp.status_code == 200 and resp.json()["suppressed"] == 0
    record.assert_not_called()


def test_other_events_change_nothing(client, record):
    for event_type in ("email.delivered", "email.opened", "email.sent"):
        assert _post(client, {"type": event_type, "data": {"to": ["a@example.com"]}}).status_code == 200
    record.assert_not_called()


def test_bad_or_stale_signature_is_rejected(client, record):
    body = json.dumps({"type": "email.complained", "data": {"to": ["a@example.com"]}}).encode()
    headers = _signed_headers(body)
    headers["svix-signature"] = "v1,AAAA"
    assert client.post("/api/webhooks/resend", content=body, headers=headers).status_code == 401
    headers["svix-signature"] = "v1,ünïcödé"
    assert client.post("/api/webhooks/resend", content=body,
                       headers={k: v.encode() for k, v in headers.items()}).status_code == 401
    resp = _post(client, {"type": "email.complained", "data": {"to": ["a@example.com"]}},
                 ts=int(time.time()) - 3600)
    assert resp.status_code == 401
    record.assert_not_called()


def test_webhook_unconfigured_answers_503(client, record, monkeypatch):
    monkeypatch.delenv("RESEND_WEBHOOK_SECRET")
    resp = _post(client, {"type": "email.complained", "data": {"to": ["a@example.com"]}})
    assert resp.status_code == 503
    record.assert_not_called()


# ---------------------------------------------------------------------------
# Suppression storage (SQL shape; tests/test_digest_signup_mysql.py runs it)
# ---------------------------------------------------------------------------

def test_record_suppression_upserts_and_turns_the_digest_off():
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    with patch.object(suppressions, "get_connection") as get_conn:
        get_conn.return_value.__enter__.return_value = conn
        assert suppressions.record_suppression(" Reader@Example.COM ", "complaint")
    insert_sql, insert_params = cursor.execute.call_args_list[0].args
    assert "INSERT INTO email_suppressions" in insert_sql
    assert "reason = IF(reason = 'bounce', reason, VALUES(reason))" in insert_sql
    assert insert_params[:2] == ("reader@example.com", "complaint")
    update_sql, update_params = cursor.execute.call_args_list[1].args
    assert "SET np.digest_enabled = FALSE" in update_sql
    assert update_params[1] == "reader@example.com"
    conn.commit.assert_called_once()


def test_record_suppression_ignores_empty_and_rejects_unknown_reason():
    with patch.object(suppressions, "get_connection") as get_conn:
        assert not suppressions.record_suppression("", "bounce")
        get_conn.assert_not_called()
    with pytest.raises(ValueError):
        suppressions.record_suppression("a@example.com", "unsubscribed")


def test_digest_recipients_skip_suppressed_addresses():
    with patch.object(users_mod, "fetch_all", return_value=[]) as fetch:
        users_mod.get_digest_recipients()
    sql = fetch.call_args.args[0]
    assert "NOT EXISTS (SELECT 1 FROM email_suppressions s" in sql
    assert "s.email = LOWER(u.email)" in sql


def test_resubscribe_by_token_lifts_a_complaint_only():
    with patch.object(users_mod, "execute_query") as execute:
        users_mod.set_digest_enabled_by_token(7, True)
        users_mod.set_digest_enabled_by_token(7, False)
    deletes = [c for c in execute.call_args_list if "DELETE" in c.args[0]]
    assert len(deletes) == 1
    assert "s.reason = 'complaint'" in deletes[0].args[0]
    assert deletes[0].args[1] == (7,)


# ---------------------------------------------------------------------------
# Caddy: one-click unsubscribe and the webhook pass the User-Agent block
# ---------------------------------------------------------------------------

def test_caddy_user_agent_block_exempts_unsubscribe_and_webhook():
    text = (ROOT / "Caddyfile").read_text()
    for matcher in ("@blocked_agent", "@no_agent"):
        block = text[text.index(matcher + " {"):]
        first_line = block.splitlines()[1].strip()
        assert first_line.startswith("not path ")
        assert "/api/users/unsubscribe" in first_line
        assert "/api/webhooks/resend" in first_line
