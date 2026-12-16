"""The weekly digest is opt-in: a new account is asked once, and its answer is stored."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from jose import jwt

import backend.database.email_login as email_store
import backend.database.users as users_mod
from backend.database.schema import REQUIRED_SCHEMA_QUERY, _TABLE_DEFINITIONS

NEXTAUTH_SECRET = "test-nextauth-secret-for-ci"
PENDING_INSERT = (
    "INSERT IGNORE INTO user_notification_prefs "
    "(user_id, digest_enabled, digest_choice_pending) VALUES (%s, FALSE, TRUE)"
)


def _prefs_writes(execute):
    return [c for c in execute.call_args_list if "user_notification_prefs" in c.args[0]]


# ---------------------------------------------------------------------------
# Account creation records an open question with the digest off
# ---------------------------------------------------------------------------

def test_new_google_account_starts_with_digest_off_and_question_open():
    with patch.object(users_mod, "fetch_one", side_effect=[None, {"id": 7}]), \
         patch.object(users_mod, "execute_query", return_value=7) as execute:
        users_mod.get_or_create_user("g-new", "new@example.com", "New Person")
    writes = _prefs_writes(execute)
    assert len(writes) == 1
    assert writes[0].args == (PENDING_INSERT, (7,))


def test_returning_google_account_keeps_its_setting():
    with patch.object(users_mod, "fetch_one", return_value={"id": 3}), \
         patch.object(users_mod, "execute_query") as execute:
        users_mod.get_or_create_user("g-old", "old@example.com", "Old Person")
    assert _prefs_writes(execute) == []


def test_google_login_adopting_an_email_account_keeps_its_setting():
    with patch.object(users_mod, "fetch_one",
                      side_effect=[None, {"id": 4}, {"id": 4, "google_id": "g"}]), \
         patch.object(users_mod, "execute_query") as execute:
        users_mod.get_or_create_user("g", "a@example.com", email_verified=True)
    assert _prefs_writes(execute) == []


def test_new_email_account_starts_with_digest_off_and_question_open():
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    with patch.object(email_store, "fetch_one", side_effect=[None, {"id": 9}]), \
         patch.object(email_store, "execute_query", return_value=9) as store_exec, \
         patch.object(users_mod, "execute_query") as users_exec:
        email_store.get_or_create_email_user("new@example.com", now)
    assert "INSERT INTO users" in store_exec.call_args.args[0]
    assert users_exec.call_args.args == (PENDING_INSERT, (9,))


def test_existing_email_account_keeps_its_setting():
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    with patch.object(email_store, "fetch_one", return_value={"id": 2}), \
         patch.object(users_mod, "execute_query") as users_exec:
        email_store.get_or_create_email_user("old@example.com", now)
    users_exec.assert_not_called()


# ---------------------------------------------------------------------------
# Reading and answering
# ---------------------------------------------------------------------------

def test_reading_prefs_without_a_row_never_opts_in():
    with patch.object(users_mod, "fetch_one", return_value=None), \
         patch.object(users_mod, "execute_query") as execute:
        prefs = users_mod.get_notification_prefs(5)
    execute.assert_not_called()  # visiting settings no longer writes a TRUE row
    assert prefs["digest_enabled"] is False
    assert prefs["digest_choice_pending"] is False


@pytest.mark.parametrize("enabled", [True, False])
def test_any_answer_closes_the_question_and_records_when(enabled):
    with patch.object(users_mod, "execute_query") as execute:
        users_mod.update_notification_prefs(5, enabled)
    sql, params = execute.call_args_list[0].args
    assert "digest_choice_pending = FALSE" in sql
    assert "digest_choice_at = VALUES(digest_choice_at)" in sql
    assert params[:2] == (5, enabled)
    assert isinstance(params[2], datetime)
    # Opting in lifts an earlier spam complaint; opting out touches nothing else.
    assert execute.call_count == (2 if enabled else 1)
    if enabled:
        delete_sql, delete_params = execute.call_args_list[1].args
        assert "DELETE s FROM email_suppressions" in delete_sql
        assert "s.reason = 'complaint'" in delete_sql
        assert delete_params == (5,)


def test_schema_default_is_off_and_question_column_is_required():
    ddl = _TABLE_DEFINITIONS["user_notification_prefs"]
    assert "digest_enabled BOOLEAN DEFAULT FALSE" in ddl
    assert "digest_choice_pending BOOLEAN NOT NULL DEFAULT FALSE" in ddl
    assert "digest_choice_at DATETIME" in ddl
    assert "'digest_choice_pending'" in REQUIRED_SCHEMA_QUERY


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

@contextmanager
def _noop_connection_scope():
    yield None


@pytest.fixture
def client():
    with (
        patch("backend.api.create_tables"),
        patch("backend.api.start_scheduler"),
        patch("backend.api.shutdown_scheduler"),
        patch("backend.api.connection_scope", _noop_connection_scope),
        patch("backend.auth.connection_scope", _noop_connection_scope),
    ):
        from backend.api import app
        from fastapi.testclient import TestClient
        with TestClient(app) as c:
            yield c


def _auth_header():
    token = jwt.encode({"sub": "g123", "email": "t@example.com"}, NEXTAUTH_SECRET, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


USER = {"id": 1, "google_id": "g123", "email": "t@example.com"}


@pytest.mark.parametrize("pending", [1, 0])
def test_notifications_report_whether_the_question_is_open(client, pending):
    with patch("backend.auth.Database") as auth_db, patch("backend.api.Database") as api_db:
        auth_db.get_or_create_user.return_value = USER
        api_db.get_notification_prefs.return_value = {
            "digest_enabled": 0, "digest_choice_pending": pending, "last_digest_sent": None,
        }
        resp = client.get("/api/users/notifications", headers=_auth_header())
    assert resp.status_code == 200
    assert resp.json()["digest_enabled"] is False
    assert resp.json()["digest_choice_pending"] is bool(pending)


def test_answering_yes_stores_the_choice(client):
    with patch("backend.auth.Database") as auth_db, \
         patch("backend.api.Database") as api_db, \
         patch("backend.api.scheduler.DIGEST_ENABLED", True):
        auth_db.get_or_create_user.return_value = USER
        resp = client.patch("/api/users/notifications", json={"digest_enabled": True},
                            headers=_auth_header())
    assert resp.status_code == 200
    api_db.update_notification_prefs.assert_called_once_with(1, True)


def test_answering_no_is_stored_even_while_delivery_is_down(client):
    with patch("backend.auth.Database") as auth_db, \
         patch("backend.api.Database") as api_db, \
         patch("backend.api.scheduler.DIGEST_ENABLED", False):
        auth_db.get_or_create_user.return_value = USER
        resp = client.patch("/api/users/notifications", json={"digest_enabled": False},
                            headers=_auth_header())
    assert resp.status_code == 200
    api_db.update_notification_prefs.assert_called_once_with(1, False)
