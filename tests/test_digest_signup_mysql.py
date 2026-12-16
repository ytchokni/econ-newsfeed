"""Weekly-digest opt-in against a real MySQL server: migration and account creation.

Runs when TEST_MYSQL_HOST is set (CI starts a mysql:8.0.40 service); see
tests/test_email_login_mysql.py for running it locally.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone

import pytest

from backend.database.schema import _TABLE_DEFINITIONS, _ensure_digest_opt_in_schema
from tests.test_email_login_mysql import HOST, _admin_connection, _server_params

# The table as production has it before this change: opt-out default, no question columns.
LEGACY_PREFS = """
    CREATE TABLE user_notification_prefs (
        user_id INT PRIMARY KEY,
        digest_enabled BOOLEAN DEFAULT TRUE,
        last_digest_sent DATETIME
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""


def _without_fks(ddl: str) -> str:
    return re.sub(r",\s*FOREIGN KEY[^,]*?ON DELETE CASCADE", "", ddl)


@pytest.fixture(params=["legacy", "fresh"])
def prefs_db(request, monkeypatch):
    if not HOST:
        pytest.skip("TEST_MYSQL_HOST not set")
    from mysql.connector.pooling import MySQLConnectionPool
    import backend.database.connection as connection

    db = f"digest_optin_{uuid.uuid4().hex[:8]}"
    admin = _admin_connection()
    cur = admin.cursor()
    cur.execute(f"CREATE DATABASE {db} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    cur.execute(f"USE {db}")
    for table in ("users", "user_follows", "user_tracked_papers", "email_suppressions"):
        cur.execute(_without_fks(_TABLE_DEFINITIONS[table]))
    if request.param == "legacy":
        cur.execute(LEGACY_PREFS)
        # The one existing user who has a row, with the digest on.
        cur.execute("INSERT INTO users (id, google_id, email) VALUES (1, 'g-legacy', 'legacy@example.com')")
        cur.execute("INSERT INTO user_notification_prefs (user_id, digest_enabled) VALUES (1, TRUE)")
        cur.execute("INSERT INTO user_follows (user_id, researcher_id) VALUES (1, 100)")
        # An existing user without a row.
        cur.execute("INSERT INTO users (id, google_id, email) VALUES (2, 'g-norow', 'norow@example.com')")
    else:
        cur.execute(_without_fks(_TABLE_DEFINITIONS["user_notification_prefs"]))
    # Runs twice: the migration must be idempotent on every startup.
    _ensure_digest_opt_in_schema(cur)
    _ensure_digest_opt_in_schema(cur)
    admin.commit()

    pool = MySQLConnectionPool(
        pool_name=f"do_{uuid.uuid4().hex[:8]}", pool_size=3,
        database=db, charset="utf8mb4", collation="utf8mb4_unicode_ci", **_server_params(),
    )
    monkeypatch.setattr(connection, "_pool", pool)
    try:
        yield request.param
    finally:
        try:
            pool._remove_connections()
        except Exception:
            pass
        cur.execute(f"DROP DATABASE {db}")
        admin.close()


def _prefs(user_id):
    from backend.database import fetch_one
    return fetch_one("SELECT * FROM user_notification_prefs WHERE user_id = %s", (user_id,))


def test_migration_keeps_existing_choices_and_asks_no_existing_user(prefs_db):
    if prefs_db != "legacy":
        pytest.skip("legacy table only")
    from backend.database import fetch_all
    from backend.database.users import get_digest_recipients, get_notification_prefs

    row = _prefs(1)
    assert row["digest_enabled"] == 1 and row["digest_choice_pending"] == 0
    assert row["digest_choice_at"] is None
    assert [r["id"] for r in get_digest_recipients()] == [1]
    # The user without a row stays without one and is not asked.
    assert get_notification_prefs(2)["digest_choice_pending"] is False
    assert _prefs(2) is None
    assert len(fetch_all("SELECT * FROM user_notification_prefs")) == 1


def test_new_accounts_start_off_with_the_question_open_and_store_the_answer(prefs_db):
    from backend.database import execute_query
    from backend.database.email_login import get_or_create_email_user
    from backend.database.users import (
        get_digest_recipients,
        get_or_create_user,
        update_notification_prefs,
    )

    google = get_or_create_user("g-new", "new@example.com", "New Person")
    email = get_or_create_email_user("code@example.com", datetime.now(timezone.utc))
    for user in (google, email):
        row = _prefs(user["id"])
        assert row["digest_enabled"] == 0 and row["digest_choice_pending"] == 1
        execute_query("INSERT INTO user_follows (user_id, researcher_id) VALUES (%s, 100)",
                      (user["id"],))
    # A pending account follows researchers but gets no digest.
    assert {r["id"] for r in get_digest_recipients()} == ({1} if prefs_db == "legacy" else set())

    update_notification_prefs(google["id"], True)
    update_notification_prefs(email["id"], False)
    yes, no = _prefs(google["id"]), _prefs(email["id"])
    assert (yes["digest_enabled"], yes["digest_choice_pending"]) == (1, 0)
    assert (no["digest_enabled"], no["digest_choice_pending"]) == (0, 0)
    assert yes["digest_choice_at"] is not None and no["digest_choice_at"] is not None
    assert google["id"] in {r["id"] for r in get_digest_recipients()}
    assert email["id"] not in {r["id"] for r in get_digest_recipients()}

    # Signing in again does not reopen the question or change the answer.
    get_or_create_user("g-new", "new@example.com", "New Person")
    get_or_create_email_user("code@example.com", datetime.now(timezone.utc))
    assert _prefs(google["id"])["digest_choice_pending"] == 0
    assert _prefs(email["id"])["digest_enabled"] == 0


def test_bounces_and_complaints_stop_the_digest(prefs_db):
    """email_suppressions: a complaint or bounce turns the digest off and keeps
    the address out of the recipients; a new opt-in lifts only a complaint."""
    from backend.database import execute_query, fetch_one
    from backend.database.email_suppressions import record_suppression
    from backend.database.users import (
        get_digest_recipients,
        get_or_create_user,
        set_digest_enabled_by_token,
        update_notification_prefs,
    )

    def recipients():
        return {r["id"] for r in get_digest_recipients()}

    users = {}
    for key in ("complains", "bounces"):
        user = get_or_create_user(f"g-{key}", f"{key.title()}@Example.com", key)
        execute_query("INSERT INTO user_follows (user_id, researcher_id) VALUES (%s, 100)",
                      (user["id"],))
        update_notification_prefs(user["id"], True)
        users[key] = user["id"]
    assert {users["complains"], users["bounces"]} <= recipients()

    # Addresses are matched case-insensitively and stored lower-cased.
    assert record_suppression(" COMPLAINS@example.com ", "complaint", resend_email_id="e1")
    assert record_suppression("bounces@example.com", "bounce", detail="Permanent / General")
    # A complaint after a bounce keeps the bounce; repeats are idempotent.
    assert record_suppression("bounces@example.com", "complaint")
    assert record_suppression("complains@example.com", "complaint")
    assert fetch_one("SELECT reason FROM email_suppressions WHERE email = %s",
                     ("bounces@example.com",))["reason"] == "bounce"
    assert fetch_one("SELECT email FROM email_suppressions WHERE email = %s",
                     ("complains@example.com",))["email"] == "complains@example.com"
    for user_id in users.values():
        assert _prefs(user_id)["digest_enabled"] == 0
        assert user_id not in recipients()

    # Opting in again (settings, or the resubscribe link) lifts the complaint...
    update_notification_prefs(users["complains"], True)
    assert users["complains"] in recipients()
    # ...but never a bounce: the mailbox does not exist.
    set_digest_enabled_by_token(users["bounces"], True)
    assert _prefs(users["bounces"])["digest_enabled"] == 1
    assert users["bounces"] not in recipients()


def test_suppressed_tracked_only_user_gets_no_digest(prefs_db):
    """A user who only tracks papers (#389) is a recipient until the address
    bounces; the suppression applies to tracked-only users too."""
    from backend.database import execute_query
    from backend.database.email_suppressions import record_suppression
    from backend.database.users import get_digest_recipients, get_or_create_user, update_notification_prefs

    tracker = get_or_create_user("g-tracker", "Tracker@Example.com", "Tracker")
    execute_query("INSERT INTO user_tracked_papers (user_id, paper_id) VALUES (%s, 500)",
                  (tracker["id"],))
    update_notification_prefs(tracker["id"], True)
    row = next(r for r in get_digest_recipients() if r["id"] == tracker["id"])
    assert (row["researcher_ids"], row["paper_ids"]) == ([], [500])

    assert record_suppression("tracker@example.com", "bounce", detail="Permanent")
    assert tracker["id"] not in {r["id"] for r in get_digest_recipients()}
