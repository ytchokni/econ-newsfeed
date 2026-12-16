"""Ending sign-in sessions before their tokens expire.

Sessions are stateless JWTs minted by NextAuth (see ``app/src/lib/auth-options.ts``).
Two records make them revocable:

- ``revoked_sessions``: one row per signed-out session id (the token's
  ``sid``). Signing out adds it, so a copy of that session's API token
  stops working at once. A row is kept for ``REVOCATION_RETENTION``,
  longer than any session can last (the frontend refuses to renew one a
  year after its sign-in).
- ``users.sessions_revoked_at``: "Sign out of all devices". Every token
  whose sign-in (``auth_time``) is not later than this is refused.

Datetimes are naive UTC, matching the DATETIME columns.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from backend.database.connection import (
    _get_scoped_or_new_connection,
    execute_query,
    fetch_one,
)

# Sessions must sign in again 365 days after sign-in (ABSOLUTE_SESSION_SECONDS
# in app/src/lib/session-policy.ts), so a revoked id is never needed longer.
REVOCATION_RETENTION = timedelta(days=400)

MAX_SID_LENGTH = 64


def epoch_seconds(value: datetime) -> float:
    """A naive-UTC DATETIME as Unix seconds."""
    return value.replace(tzinfo=timezone.utc).timestamp()


def revoke_session(sid: str, user_id: int, now: datetime) -> None:
    """Record that session ``sid`` of ``user_id`` was signed out. Idempotent."""
    execute_query(
        "INSERT INTO revoked_sessions (sid, user_id, revoked_at) VALUES (%s, %s, %s) "
        "ON DUPLICATE KEY UPDATE revoked_at = revoked_at",
        (sid[:MAX_SID_LENGTH], user_id, now),
    )


def is_session_revoked(sid: str) -> bool:
    row = fetch_one(
        "SELECT 1 AS revoked FROM revoked_sessions WHERE sid = %s",
        (sid[:MAX_SID_LENGTH],),
    )
    return row is not None


def revoke_all_sessions(user_id: int, now: datetime) -> None:
    """Refuse every token of this account signed in at or before ``now``."""
    execute_query(
        "UPDATE users SET sessions_revoked_at = %s WHERE id = %s",
        (now.replace(microsecond=0), user_id),
    )


def purge_old_revocations(now: datetime) -> int:
    """Delete revocations older than REVOCATION_RETENTION. Returns rows deleted."""
    conn, should_close = _get_scoped_or_new_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM revoked_sessions WHERE revoked_at < %s",
                (now - REVOCATION_RETENTION,),
            )
            deleted = cursor.rowcount
        conn.commit()
        return deleted
    finally:
        if should_close:
            conn.close()
