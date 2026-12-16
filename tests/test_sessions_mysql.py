"""Session revocation against a real MySQL server.

Runs when TEST_MYSQL_HOST is set (CI starts a mysql:8.0.40 service); see
tests/test_email_login_mysql.py for running it locally.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest

from backend.database.schema import _TABLE_DEFINITIONS
from tests.test_email_login_mysql import HOST, _admin_connection, _server_params

# users as production has it before this change: no sessions_revoked_at.
LEGACY_USERS = """
    CREATE TABLE users (
        id INT AUTO_INCREMENT PRIMARY KEY,
        google_id VARCHAR(255) NULL,
        email VARCHAR(255) NOT NULL,
        name VARCHAR(255),
        picture_url TEXT,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY uq_google_id (google_id),
        INDEX idx_email (email)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""


@pytest.fixture(params=["legacy", "fresh"])
def sessions_db(request, monkeypatch):
    if not HOST:
        pytest.skip("TEST_MYSQL_HOST not set")
    from mysql.connector.pooling import MySQLConnectionPool
    import backend.database.connection as connection

    db = f"sessions_{uuid.uuid4().hex[:8]}"
    admin = _admin_connection()
    cur = admin.cursor()
    cur.execute(f"CREATE DATABASE {db} CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    cur.execute(f"USE {db}")
    if request.param == "legacy":
        cur.execute(LEGACY_USERS)
        # The migration create_tables() runs (backend/database/schema.py _migrations).
        cur.execute("ALTER TABLE users ADD COLUMN sessions_revoked_at DATETIME DEFAULT NULL")
    else:
        cur.execute(_TABLE_DEFINITIONS["users"])
    cur.execute(_TABLE_DEFINITIONS["revoked_sessions"])
    cur.execute("INSERT INTO users (id, email) VALUES (1, 'a@example.com'), (2, 'b@example.com')")
    admin.commit()

    pool = MySQLConnectionPool(
        pool_name=f"se_{uuid.uuid4().hex[:8]}", pool_size=3,
        database=db, charset="utf8mb4", collation="utf8mb4_unicode_ci", **_server_params(),
    )
    monkeypatch.setattr(connection, "_pool", pool)
    try:
        yield
    finally:
        try:
            pool._remove_connections()
        except Exception:
            pass
        cur.execute(f"DROP DATABASE {db}")
        admin.close()


def test_revoke_and_check_a_session(sessions_db):
    from backend.database import sessions

    now = datetime(2026, 12, 16, 12, 0, 0)
    assert sessions.is_session_revoked("sid-1") is False
    sessions.revoke_session("sid-1", 1, now)
    sessions.revoke_session("sid-1", 1, now + timedelta(minutes=5))  # signing out twice is fine
    assert sessions.is_session_revoked("sid-1") is True
    assert sessions.is_session_revoked("sid-2") is False


def test_sign_out_everywhere_is_stored_per_user(sessions_db):
    from backend.database import fetch_one, sessions

    now = datetime(2026, 12, 16, 12, 0, 0, 750000)
    sessions.revoke_all_sessions(1, now)
    row = fetch_one("SELECT sessions_revoked_at FROM users WHERE id = 1")
    assert row["sessions_revoked_at"] == now.replace(microsecond=0)
    assert fetch_one("SELECT sessions_revoked_at FROM users WHERE id = 2")["sessions_revoked_at"] is None


def test_purge_keeps_recent_revocations(sessions_db):
    from backend.database import sessions

    now = datetime(2026, 12, 16, 12, 0, 0)
    sessions.revoke_session("old", 1, now - sessions.REVOCATION_RETENTION - timedelta(days=1))
    sessions.revoke_session("recent", 1, now - timedelta(days=30))
    assert sessions.purge_old_revocations(now) == 1
    assert sessions.is_session_revoked("old") is False
    assert sessions.is_session_revoked("recent") is True


def test_deleting_an_account_deletes_its_revocations(sessions_db):
    from backend.database import execute_query, fetch_one, sessions

    sessions.revoke_session("gone", 2, datetime(2026, 12, 16))
    execute_query("DELETE FROM users WHERE id = 2")
    assert fetch_one("SELECT COUNT(*) AS n FROM revoked_sessions")["n"] == 0
