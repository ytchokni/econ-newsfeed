"""User accounts, follows, and notification preferences."""
from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timezone

from backend.database.connection import execute_query, fetch_all, fetch_one, get_connection
from backend.database.papers import feed_visible_event_sql


def clean_user_name(name: str | None) -> str | None:
    """The display name to store, or None.

    Some Google accounts report their email address as the profile name; an
    address is never stored as a name (it would greet people by their email).
    """
    name = (name or "").strip()
    if not name or "@" in name:
        return None
    return name


def get_or_create_user(google_id: str, email: str, name: str | None = None,
                       picture_url: str | None = None, email_verified: bool = False) -> dict:
    """Find user by google_id or create one. Returns the user row as a dict.

    With ``email_verified``, a first Google login adopts an existing
    email-code account for the same address instead of creating a duplicate.
    """
    name = clean_user_name(name)
    row = fetch_one("SELECT * FROM users WHERE google_id = %s", (google_id,))
    if row:
        execute_query(
            "UPDATE users SET email = %s, name = %s, picture_url = %s, "
            "updated_at = %s WHERE id = %s",
            (email, name, picture_url, datetime.now(timezone.utc), row['id']),
        )
        row['email'] = email
        row['name'] = name
        row['picture_url'] = picture_url
        return row

    if email_verified and email:
        # An account created by email code becomes this Google account's,
        # but only when Google has verified that the person owns the address.
        email_row = fetch_one(
            "SELECT * FROM users WHERE email = %s AND google_id IS NULL ORDER BY id LIMIT 1",
            (email,),
        )
        if email_row:
            execute_query(
                "UPDATE users SET google_id = %s, name = COALESCE(name, %s), "
                "picture_url = COALESCE(picture_url, %s), updated_at = %s "
                "WHERE id = %s AND google_id IS NULL",
                (google_id, name, picture_url, datetime.now(timezone.utc), email_row['id']),
            )
            linked = fetch_one("SELECT * FROM users WHERE google_id = %s", (google_id,))
            if linked:
                return linked

    user_id = execute_query(
        "INSERT INTO users (google_id, email, name, picture_url, created_at) "
        "VALUES (%s, %s, %s, %s, %s)",
        (google_id, email, name, picture_url, datetime.now(timezone.utc)),
    )
    create_signup_notification_prefs(user_id)
    return fetch_one("SELECT * FROM users WHERE id = %s", (user_id,))


def get_user_by_google_id(google_id: str) -> dict | None:
    """Look up a user by Google ID."""
    return fetch_one("SELECT * FROM users WHERE google_id = %s", (google_id,))


def add_follow(user_id: int, researcher_id: int) -> None:
    """Follow a researcher. Idempotent."""
    execute_query(
        "INSERT IGNORE INTO user_follows (user_id, researcher_id) VALUES (%s, %s)",
        (user_id, researcher_id),
    )


def remove_follow(user_id: int, researcher_id: int) -> None:
    """Unfollow a researcher. Idempotent."""
    execute_query(
        "DELETE FROM user_follows WHERE user_id = %s AND researcher_id = %s",
        (user_id, researcher_id),
    )


def get_followed_researcher_ids(user_id: int) -> list[int]:
    """Return list of researcher IDs the user follows."""
    rows = fetch_all(
        "SELECT researcher_id FROM user_follows WHERE user_id = %s ORDER BY created_at DESC",
        (user_id,),
    )
    return [r['researcher_id'] for r in rows]


def create_signup_notification_prefs(user_id: int) -> None:
    """Record a new account's digest setting: off, and the sign-up question still open.

    Called right after the ``users`` row is inserted. The weekly digest is
    opt-in: it stays off until the user answers the question shown after
    their first sign-in (or turns it on in settings).
    """
    execute_query(
        "INSERT IGNORE INTO user_notification_prefs "
        "(user_id, digest_enabled, digest_choice_pending) VALUES (%s, FALSE, TRUE)",
        (user_id,),
    )


def get_notification_prefs(user_id: int) -> dict:
    """Get notification prefs; a user without a row has the digest off.

    Reading never creates a row: a row is written only when the account is
    created or the user makes a choice, so no one is opted in by visiting
    the settings page.
    """
    row = fetch_one(
        "SELECT * FROM user_notification_prefs WHERE user_id = %s", (user_id,),
    )
    if row:
        return row
    return {
        "user_id": user_id,
        "digest_enabled": False,
        "digest_choice_pending": False,
        "digest_choice_at": None,
        "last_digest_sent": None,
    }


def update_notification_prefs(user_id: int, digest_enabled: bool) -> None:
    """Store the user's digest choice (sign-up question or settings). Creates row if missing."""
    execute_query(
        "INSERT INTO user_notification_prefs "
        "(user_id, digest_enabled, digest_choice_pending, digest_choice_at) "
        "VALUES (%s, %s, FALSE, %s) "
        "ON DUPLICATE KEY UPDATE digest_enabled = VALUES(digest_enabled), "
        "digest_choice_pending = FALSE, digest_choice_at = VALUES(digest_choice_at)",
        (user_id, digest_enabled, datetime.now(timezone.utc)),
    )
    if digest_enabled:
        lift_complaint_for_user(user_id)


def lift_complaint_for_user(user_id: int) -> None:
    """The user opted in again: forget an earlier spam complaint (not a bounce).

    See backend/database/email_suppressions.py.
    """
    execute_query(
        "DELETE s FROM email_suppressions s JOIN users u ON LOWER(u.email) = s.email "
        "WHERE u.id = %s AND s.reason = 'complaint'",
        (user_id,),
    )


def get_digest_recipients() -> list[dict]:
    """Users with the digest on who follow a researcher or track a paper.

    Each row carries ``researcher_ids`` (followed, newest first) and
    ``paper_ids`` (tracked, newest first). Addresses in email_suppressions
    (bounces, spam complaints) are left out.
    """
    from backend.database.tracked_papers import get_tracked_paper_ids_by_user

    rows = fetch_all(
        """SELECT u.id, u.email, u.name, np.last_digest_sent, u.created_at
           FROM users u
           JOIN user_notification_prefs np ON np.user_id = u.id
           WHERE np.digest_enabled = TRUE
             -- Bounced or spam-reported addresses (email_suppressions.py).
             AND NOT EXISTS (SELECT 1 FROM email_suppressions s
                             WHERE s.email = LOWER(u.email))
             AND (EXISTS (SELECT 1 FROM user_follows uf WHERE uf.user_id = u.id)
                  OR EXISTS (SELECT 1 FROM user_tracked_papers tp WHERE tp.user_id = u.id))
           ORDER BY u.id""",
    )
    if not rows:
        return []
    user_ids = [int(row["id"]) for row in rows]
    placeholders = ",".join(["%s"] * len(user_ids))
    follows: dict[int, list[int]] = {}
    for row in fetch_all(
        f"""SELECT user_id, researcher_id FROM user_follows
            WHERE user_id IN ({placeholders})
            ORDER BY created_at DESC, researcher_id DESC""",
        tuple(user_ids),
    ):
        follows.setdefault(int(row["user_id"]), []).append(int(row["researcher_id"]))
    tracked = get_tracked_paper_ids_by_user(user_ids)
    return [
        {**row, "researcher_ids": follows.get(int(row["id"]), []),
         "paper_ids": tracked.get(int(row["id"]), [])}
        for row in rows
    ]


def get_feed_events_for_researchers(
    researcher_ids: list[int], since: datetime, *, user_id: int | None = None,
    legacy_since: datetime | None = None,
) -> list[dict]:
    """Get undelivered activity by ingestion time, including delayed extraction.

    Source/fetch dates can precede insertion by days. A per-event ledger avoids
    advancing a global timestamp past results committed after an earlier send.
    Historical rows without ingestion metadata fall back to their source date.
    Only events the newsfeed shows are returned (``feed_visible_event_sql``).
    """
    if not researcher_ids:
        return []
    placeholders = ",".join(["%s"] * len(researcher_ids))
    visible_sql, visible_params = feed_visible_event_sql("fe")
    delivery_filter = ""
    legacy_filter = ""
    params = (*researcher_ids, since, *visible_params)
    if legacy_since is not None:
        # Pre-migration events have no ledger entries. Retain their old send
        # boundary without suppressing newly ingested, backdated events.
        legacy_filter = "AND (fe.recorded_at IS NOT NULL OR fe.created_at >= %s)"
        params += (legacy_since,)
    if user_id is not None:
        delivery_filter = """AND NOT EXISTS (
            SELECT 1 FROM digest_deliveries dd
            WHERE dd.event_id = fe.id AND dd.user_id = %s)"""
        params += (user_id,)
    return fetch_all(
        f"""SELECT fe.id AS event_id, fe.event_type, fe.old_status, fe.new_status, fe.created_at,
                   p.id AS paper_id, p.title, p.status, p.year,
                   CASE WHEN fe.event_metadata_captured THEN fe.event_venue ELSE p.venue END AS venue,
                   r.id AS researcher_id, r.first_name, r.last_name
            FROM feed_events fe
            JOIN papers p ON p.id = fe.paper_id
            JOIN authorship a ON a.publication_id = p.id
            JOIN researchers r ON r.id = a.researcher_id
            WHERE a.researcher_id IN ({placeholders})
              AND r.hidden = FALSE
              AND COALESCE(fe.recorded_at, fe.created_at) >= %s
              AND ({visible_sql})
              {legacy_filter}
              {delivery_filter}
            ORDER BY r.last_name, r.first_name, fe.created_at DESC""",
        params,
    )


def record_digest_delivery(user_id: int, event_ids: list[int], sent_at: datetime) -> None:
    """Record exactly the sent events and the display timestamp in one commit."""
    with get_connection() as conn:
        try:
            with conn.cursor() as cursor:
                cursor.executemany(
                    "INSERT IGNORE INTO digest_deliveries (user_id, event_id, sent_at) VALUES (%s, %s, %s)",
                    [(user_id, event_id, sent_at) for event_id in sorted(set(event_ids))],
                )
                cursor.execute(
                    "UPDATE user_notification_prefs SET last_digest_sent = %s WHERE user_id = %s",
                    (sent_at, user_id),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def update_last_digest_sent(user_id: int, sent_at: datetime) -> None:
    """Update the last_digest_sent timestamp after sending a digest."""
    execute_query(
        "UPDATE user_notification_prefs SET last_digest_sent = %s WHERE user_id = %s",
        (sent_at, user_id),
    )


def researcher_exists(researcher_id: int) -> bool:
    """Check if a researcher exists and is not hidden."""
    row = fetch_one("SELECT 1 FROM researchers WHERE id = %s AND hidden = FALSE", (researcher_id,))
    return row is not None


# Unsubscribe tokens are long-lived on purpose: links in old digests must keep
# working for months. They carry no expiry and authorize exactly one thing --
# switching the weekly digest for that user on or off. The purpose label keeps
# the HMAC from matching any other value signed with the same secret.
_UNSUBSCRIBE_PURPOSE = b"econ-newsfeed:digest-unsubscribe:v2:"
_UNSUBSCRIBE_PREFIX = "u2."


def _unsubscribe_signature(user_id: int, secret: str, *, legacy: bool = False) -> str:
    message = str(user_id).encode() if legacy else _UNSUBSCRIBE_PURPOSE + str(user_id).encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def generate_unsubscribe_token(user_id: int, secret: str) -> str:
    """Generate a purpose-bound HMAC token that can only toggle the digest."""
    if not secret:
        raise ValueError("An unsubscribe secret is required")
    return f"{_UNSUBSCRIBE_PREFIX}{int(user_id)}.{_unsubscribe_signature(user_id, secret)}"


def verify_unsubscribe_token(token: str, secret: str) -> int | None:
    """Return the user_id for a valid unsubscribe token, else None.

    Accepts the current ``u2.<id>.<sig>`` tokens and the legacy ``<id>.<sig>``
    tokens that already-sent digests contain.
    """
    if not secret or not token or len(token) > 200:
        return None
    legacy = not token.startswith(_UNSUBSCRIBE_PREFIX)
    body = token if legacy else token[len(_UNSUBSCRIBE_PREFIX):]
    parts = body.split(".", 1)
    if len(parts) != 2:
        return None
    user_id_str, signature = parts
    if not user_id_str.isdigit():
        return None
    user_id = int(user_id_str)
    if user_id <= 0 or str(user_id) != user_id_str:
        return None
    expected = _unsubscribe_signature(user_id, secret, legacy=legacy)
    if hmac.compare_digest(signature.encode(), expected.encode()):
        return user_id
    return None


def set_digest_enabled_by_token(user_id: int, enabled: bool) -> None:
    """Set only the weekly-digest flag for a token holder.

    The INSERT ... SELECT is a no-op for deleted accounts instead of failing
    the foreign key, so stale links still get a friendly answer.
    """
    now = datetime.now(timezone.utc)
    execute_query(
        "INSERT INTO user_notification_prefs "
        "(user_id, digest_enabled, digest_choice_pending, digest_choice_at) "
        "SELECT id, %s, FALSE, %s FROM users WHERE id = %s "
        "ON DUPLICATE KEY UPDATE digest_enabled = %s, digest_choice_pending = FALSE, "
        "digest_choice_at = %s",
        (enabled, now, user_id, enabled, now),
    )
    if enabled:
        lift_complaint_for_user(user_id)
