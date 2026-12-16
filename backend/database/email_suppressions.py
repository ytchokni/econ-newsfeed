"""Addresses the weekly digest must not be sent to (Resend bounces and complaints).

Resend reports them through its webhook (``POST /api/webhooks/resend``):
- a permanent bounce: the mailbox does not exist, so no digest is sent again;
- a spam complaint: the recipient marked a digest as spam, which counts as an
  unsubscribe (Gmail and Yahoo require honouring it).

Both also turn the account's digest setting off, so the settings page tells the
truth. Only an explicit new opt-in (settings, or the resubscribe button) lifts
a complaint (``users.lift_complaint_for_user``); a bounce stays until the row
is deleted by hand. Sign-in codes are not suppressed: each one is asked for by
the person who owns the address.
"""
from __future__ import annotations

from datetime import datetime, timezone

from backend.database.connection import get_connection

BOUNCE = "bounce"
COMPLAINT = "complaint"


def normalize(email: str) -> str:
    return (email or "").strip().lower()


def record_suppression(email: str, reason: str, *, detail: str | None = None,
                       resend_email_id: str | None = None,
                       now: datetime | None = None) -> bool:
    """Suppress the digest for this address and switch it off for its accounts.

    Idempotent (Resend may deliver an event more than once). A bounce is kept
    when a complaint follows it. Returns False for an empty address.
    """
    if reason not in (BOUNCE, COMPLAINT):
        raise ValueError(f"unknown suppression reason {reason!r}")
    address = normalize(email)
    if not address or "@" not in address:
        return False
    now = now or datetime.now(timezone.utc)
    detail = (detail or "")[:255] or None
    resend_email_id = (resend_email_id or "")[:64] or None
    with get_connection() as conn:
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO email_suppressions "
                    "(email, reason, detail, resend_email_id, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE "
                    "reason = IF(reason = 'bounce', reason, VALUES(reason)), "
                    "detail = VALUES(detail), resend_email_id = VALUES(resend_email_id), "
                    "updated_at = VALUES(updated_at)",
                    (address, reason, detail, resend_email_id, now, now),
                )
                cursor.execute(
                    "UPDATE user_notification_prefs np JOIN users u ON u.id = np.user_id "
                    "SET np.digest_enabled = FALSE, np.digest_choice_pending = FALSE, "
                    "np.digest_choice_at = %s "
                    "WHERE LOWER(u.email) = %s AND np.digest_enabled = TRUE",
                    (now, address),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return True

