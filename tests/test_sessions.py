"""Session revocation: signing out ends a session's API token, and
"Sign out of all devices" ends every session signed in before it."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from jose import jwt

from backend.auth import current_user_sync, optional_user_sync, session_is_live
from backend.database import sessions as session_store
from backend.database.schema import REQUIRED_SCHEMA_QUERY, _TABLE_DEFINITIONS

NEXTAUTH_SECRET = "test-nextauth-secret-for-ci"
REVOKED_AT = datetime(2026, 12, 16, 12, 0, 0)  # naive UTC, as stored
REVOKED_EPOCH = REVOKED_AT.replace(tzinfo=timezone.utc).timestamp()


def _token(**claims) -> str:
    payload = {"sub": "user:1", "email": "a@example.com", **claims}
    return jwt.encode(payload, NEXTAUTH_SECRET, algorithm="HS256")


class FakeRequest:
    def __init__(self, token: str | None):
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}


@contextmanager
def _noop_scope():
    yield None


def _user(revoked_at=None) -> dict:
    return {"id": 1, "google_id": None, "email": "a@example.com", "sessions_revoked_at": revoked_at}


@pytest.fixture
def no_db():
    with patch("backend.auth.connection_scope", _noop_scope):
        yield


class TestSessionIsLive:
    def test_live_without_any_revocation(self, no_db):
        with patch.object(session_store, "is_session_revoked", return_value=False) as check:
            assert session_is_live({"sid": "s1", "auth_time": 100}, _user()) is True
        check.assert_called_once_with("s1")

    def test_signed_out_session_is_refused(self, no_db):
        with patch.object(session_store, "is_session_revoked", return_value=True):
            assert session_is_live({"sid": "s1", "auth_time": 100}, _user()) is False

    def test_sign_out_everywhere_refuses_earlier_sign_ins(self, no_db):
        with patch.object(session_store, "is_session_revoked", return_value=False):
            user = _user(REVOKED_AT)
            assert session_is_live({"sid": "s", "auth_time": REVOKED_EPOCH - 3600}, user) is False
            assert session_is_live({"sid": "s", "auth_time": REVOKED_EPOCH}, user) is False
            assert session_is_live({"sid": "s", "auth_time": REVOKED_EPOCH + 1}, user) is True

    def test_tokens_from_before_session_ids_end_with_sign_out_everywhere(self, no_db):
        with patch.object(session_store, "is_session_revoked") as check:
            assert session_is_live({}, _user()) is True
            assert session_is_live({}, _user(REVOKED_AT)) is False
            assert session_is_live({"auth_time": "soon"}, _user(REVOKED_AT)) is False
        check.assert_not_called()


    def test_legacy_session_renewed_after_sign_out_everywhere_is_refused(self, no_db):
        # The frontend gives sessions from before auth_time existed this fixed
        # time on renewal (LEGACY_AUTH_TIME in app/src/lib/session-policy.ts),
        # never the renewal time, so a sign-out-all made later still ends them.
        legacy_auth_time = 1797379200  # 2026-12-16 00:00 UTC
        revoked = datetime(2026, 12, 20, 9, 0, 0)
        with patch.object(session_store, "is_session_revoked", return_value=False):
            renewed = {"sid": "renewed-later", "auth_time": legacy_auth_time}
            assert session_is_live(renewed, _user(revoked)) is False
            assert session_is_live(renewed, _user()) is True


class TestAuthDependencies:
    def test_current_user_refuses_an_ended_session(self, no_db):
        with patch("backend.auth.Database") as db, \
             patch.object(session_store, "is_session_revoked", return_value=True):
            db.get_user_by_id.return_value = _user()
            with pytest.raises(HTTPException) as exc:
                current_user_sync(FakeRequest(_token(sid="s1", auth_time=100)))
        assert exc.value.status_code == 401
        assert exc.value.detail == "Session ended"

    def test_current_user_accepts_a_live_session(self, no_db):
        with patch("backend.auth.Database") as db, \
             patch.object(session_store, "is_session_revoked", return_value=False):
            db.get_user_by_id.return_value = _user()
            assert current_user_sync(FakeRequest(_token(sid="s1", auth_time=100)))["id"] == 1

    def test_google_session_ended_everywhere(self, no_db):
        with patch("backend.auth.Database") as db:
            db.get_or_create_user.return_value = {**_user(REVOKED_AT), "google_id": "g1"}
            with pytest.raises(HTTPException) as exc:
                current_user_sync(FakeRequest(_token(sub="g1", auth_time=REVOKED_EPOCH - 10)))
        assert exc.value.status_code == 401

    def test_optional_user_treats_an_ended_session_as_anonymous(self, no_db):
        with patch("backend.auth.Database") as db, \
             patch.object(session_store, "is_session_revoked", return_value=True):
            db.get_user_by_id.return_value = _user()
            assert optional_user_sync(FakeRequest(_token(sid="s1"))) is None
            db.get_user_by_google_id.return_value = {**_user(), "google_id": "g1"}
            assert optional_user_sync(FakeRequest(_token(sub="g1", sid="s1"))) is None


@pytest.fixture
def client():
    with (
        patch("backend.api.create_tables"),
        patch("backend.api.start_scheduler"),
        patch("backend.api.shutdown_scheduler"),
        patch("backend.api.connection_scope", _noop_scope),
        patch("backend.auth.connection_scope", _noop_scope),
    ):
        from backend.api import app
        from fastapi.testclient import TestClient
        with TestClient(app) as c:
            yield c


class TestEndpoints:
    def test_sign_out_records_the_session_id(self, client):
        with patch("backend.auth.Database") as db, \
             patch.object(session_store, "is_session_revoked", return_value=False), \
             patch.object(session_store, "revoke_session") as revoke:
            db.get_user_by_id.return_value = _user()
            resp = client.post("/api/users/sessions/end",
                               headers={"Authorization": f"Bearer {_token(sid='s1', auth_time=1)}"})
        assert resp.status_code == 204
        sid, user_id, when = revoke.call_args.args
        assert (sid, user_id) == ("s1", 1)
        assert abs((datetime.now(timezone.utc).replace(tzinfo=None) - when).total_seconds()) < 60

    def test_sign_out_without_session_id_changes_nothing(self, client):
        with patch("backend.auth.Database") as db, \
             patch.object(session_store, "revoke_session") as revoke:
            db.get_user_by_id.return_value = _user()
            resp = client.post("/api/users/sessions/end",
                               headers={"Authorization": f"Bearer {_token()}"})
        assert resp.status_code == 204
        revoke.assert_not_called()

    def test_sign_out_everywhere(self, client):
        with patch("backend.auth.Database") as db, \
             patch.object(session_store, "is_session_revoked", return_value=False), \
             patch.object(session_store, "revoke_all_sessions") as revoke_all:
            db.get_user_by_id.return_value = _user()
            resp = client.post("/api/users/sessions/revoke-all",
                               headers={"Authorization": f"Bearer {_token(sid='s1', auth_time=1)}"})
        assert resp.status_code == 204
        assert revoke_all.call_args.args[0] == 1

    @pytest.mark.parametrize("path", ["/api/users/sessions/end", "/api/users/sessions/revoke-all"])
    def test_need_a_session(self, client, path):
        assert client.post(path).status_code == 401
        bad = jwt.encode({"sub": "user:1"}, "another-secret", algorithm="HS256")
        assert client.post(path, headers={"Authorization": f"Bearer {bad}"}).status_code == 401


def test_schema_and_readiness_cover_revocation():
    assert "revoked_sessions" in _TABLE_DEFINITIONS
    assert "sessions_revoked_at" in _TABLE_DEFINITIONS["users"]
    assert "'revoked_sessions'" in REQUIRED_SCHEMA_QUERY
    assert "COLUMN_NAME = 'sessions_revoked_at'" in REQUIRED_SCHEMA_QUERY
    # Created in dict order: the foreign key needs users first.
    tables = list(_TABLE_DEFINITIONS)
    assert tables.index("users") < tables.index("revoked_sessions")


def test_revocations_are_kept_longer_than_any_session():
    # app/src/lib/session-policy.ts: ABSOLUTE_SESSION_SECONDS = 365 days.
    assert session_store.REVOCATION_RETENTION > timedelta(days=365)
