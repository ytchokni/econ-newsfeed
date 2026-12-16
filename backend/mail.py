"""Shared settings for outgoing email (digest and sign-in codes) and Resend webhooks.

Bulk-sender practice this module keeps in one place:
- every message comes from "Econ Newsfeed <address>", whatever form the
  address was configured in;
- replies go to a mailbox someone reads (EMAIL_REPLY_TO, else CONTACT_EMAIL);
- links point at the public site (FRONTEND_URL, https://www.econnewsfeed.org in
  production), never at the API host.

Resend reports bounces and spam complaints through a Svix-signed webhook
(``verify_webhook``); ``backend.database.email_suppressions`` stores them.
"""
import base64
import hashlib
import hmac
import os
import re
import time

SENDER_NAME = "Econ Newsfeed"

# Svix rejects replays older than five minutes; so do we.
WEBHOOK_TOLERANCE_SECONDS = 5 * 60


def site_url() -> str:
    """Origin every link in an email points at, without a trailing slash."""
    return os.environ.get("FRONTEND_URL", "http://localhost:3000").strip().rstrip("/")


def with_sender_name(value: str) -> str:
    """``"Econ Newsfeed <addr>"`` for a bare address; a named one is kept as is."""
    value = (value or "").strip()
    if not value or "<" in value:
        return value
    return f"{SENDER_NAME} <{value}>"


def _bare_address(value: str) -> str:
    match = re.search(r"<([^>]+)>", value)
    return (match.group(1) if match else value).strip()


def reply_to() -> str | None:
    """The address replies (and mailto unsubscribes) go to, or None.

    EMAIL_REPLY_TO wins; CONTACT_EMAIL (the Impressum address) is the
    fallback. A value without "@" is ignored.
    """
    for name in ("EMAIL_REPLY_TO", "CONTACT_EMAIL"):
        value = _bare_address(os.environ.get(name, ""))
        if "@" in value:
            return value
    return None


def webhook_secret() -> str:
    return os.environ.get("RESEND_WEBHOOK_SECRET", "").strip()


def _secret_bytes(secret: str) -> bytes | None:
    try:
        return base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    except (ValueError, TypeError):
        return None


def sign_webhook(secret: str, msg_id: str, timestamp: str, body: bytes) -> str:
    """Svix ``v1`` signature of one delivery (used by tests and verify_webhook)."""
    key = _secret_bytes(secret) or b""
    signed = f"{msg_id}.{timestamp}.".encode() + body
    return base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()


def verify_webhook(secret: str, headers, body: bytes, now: float | None = None) -> bool:
    """Check a Resend (Svix) webhook delivery: signature and timestamp.

    ``svix-signature`` holds space-separated ``v1,<base64>`` entries (several
    while a secret is being rotated); one match is enough.
    """
    if not secret or _secret_bytes(secret) is None:
        return False
    msg_id = headers.get("svix-id") or ""
    timestamp = headers.get("svix-timestamp") or ""
    signatures = headers.get("svix-signature") or ""
    if not msg_id or not timestamp or not signatures:
        return False
    try:
        sent_at = int(timestamp)
    except ValueError:
        return False
    now = time.time() if now is None else now
    if abs(now - sent_at) > WEBHOOK_TOLERANCE_SECONDS:
        return False
    expected = sign_webhook(secret, msg_id, timestamp, body)
    for entry in signatures.split():
        version, _, signature = entry.partition(",")
        # Bytes, not str: compare_digest raises TypeError on non-ASCII str.
        if version == "v1" and hmac.compare_digest(
                signature.encode("utf-8", "replace"), expected.encode()):
            return True
    return False
