"""FastAPI authentication dependencies for NextAuth.js JWT verification."""
import logging
import os

from fastapi import Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from jose import JWTError, jwt

from backend.database import Database, connection_scope

logger = logging.getLogger(__name__)

NEXTAUTH_SECRET = os.environ.get("NEXTAUTH_SECRET", "")
ALGORITHM = "HS256"

# Email-code sessions carry the account id instead of a Google subject
# (Google subjects are numeric, so the two never collide).
USER_ID_SUB_PREFIX = "user:"


def _user_id_from_sub(sub: str) -> int | None:
    """Return the account id from an email-code session subject, else None."""
    if not sub.startswith(USER_ID_SUB_PREFIX):
        return None
    raw = sub[len(USER_ID_SUB_PREFIX):]
    return int(raw) if raw.isdigit() else None


def _extract_token(request: Request) -> str | None:
    """Extract Bearer token from Authorization header."""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:]
    return None


def _decode_jwt(token: str) -> dict:
    """Decode and verify a NextAuth.js JWT."""
    return jwt.decode(token, NEXTAUTH_SECRET, algorithms=[ALGORITHM])


async def get_current_user(request: Request) -> dict:
    """FastAPI dependency: require a valid JWT and return the user record.

    On first valid JWT, lazily creates the user row in MySQL.
    Raises 401 if no token or invalid token. The database work runs in the
    thread pool: on the event loop, a wait for a pooled connection froze
    every request.
    """
    return await run_in_threadpool(current_user_sync, request)


def current_user_sync(request: Request) -> dict:
    """get_current_user for sync code (thread pool)."""
    token = _extract_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")

    try:
        payload = _decode_jwt(token)
    except JWTError as e:
        logger.debug("JWT verification failed: %s", e)
        raise HTTPException(status_code=401, detail="Invalid token")

    google_id = payload.get("sub")
    email = payload.get("email", "")
    name = payload.get("name")
    picture = payload.get("picture")

    if not google_id:
        raise HTTPException(status_code=401, detail="Invalid token payload")

    if google_id.startswith(USER_ID_SUB_PREFIX):
        user_id = _user_id_from_sub(google_id)
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid token payload")
        with connection_scope():
            user = Database.get_user_by_id(user_id)
        if not user:
            raise HTTPException(status_code=401, detail="Account no longer exists")
        return user

    with connection_scope():
        user = Database.get_or_create_user(
            google_id=google_id, email=email, name=name, picture_url=picture,
            email_verified=payload.get("email_verified") is True,
        )
    return user


async def get_optional_user(request: Request) -> dict | None:
    """FastAPI dependency: return user if valid JWT present, None otherwise.

    Never raises 401 — used for endpoints that behave differently when
    authenticated but don't require it.
    """
    return await run_in_threadpool(optional_user_sync, request)


def optional_user_sync(request: Request) -> dict | None:
    """get_optional_user for sync code (thread pool)."""
    token = _extract_token(request)
    if not token:
        return None

    try:
        payload = _decode_jwt(token)
    except JWTError:
        return None

    google_id = payload.get("sub")
    if not google_id:
        return None

    if google_id.startswith(USER_ID_SUB_PREFIX):
        user_id = _user_id_from_sub(google_id)
        if user_id is None:
            return None
        with connection_scope():
            return Database.get_user_by_id(user_id)

    with connection_scope():
        user = Database.get_user_by_google_id(google_id)
    return user
