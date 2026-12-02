"""Connection pools and low-level query execution.

Two pools per process (production incident, 2 Dec 2026: the extraction
worker exhausted the one shared pool and every public request failed):

- ``api``: request handlers and anything not marked as background work
  (DB_POOL_SIZE, default 5; compose sets 20).
- ``worker``: background threads (extraction and enrichment workers,
  scheduler jobs, in-process scrapes) mark themselves with
  ``mark_worker_thread()`` or ``worker_connections()`` and draw from their own
  pool (DB_WORKER_POOL_SIZE, default 8; 0 shares the api pool). Whatever the
  workers do, request handlers keep their connections.

Every checkout is tracked: an exhausted pool logs which threads hold its
connections and where they took them, and a connection whose wrapper is
garbage-collected without close() is reclaimed into its pool (with a warning
naming the leaking call site) instead of shrinking the pool for good.
"""
from __future__ import annotations

import collections
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager

from mysql.connector.errors import PoolError
from mysql.connector.pooling import CONNECTION_POOL_LOCK, MySQLConnectionPool, PooledMySQLConnection

from backend.config import db_config

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        logger.warning("Ignoring non-numeric %s", name)
        value = default
    return min(max(value, low), high)


# mysql-connector allows at most 32 connections per pool.
_DB_POOL_SIZE = _env_int('DB_POOL_SIZE', 5, 1, 32)
_WORKER_POOL_SIZE = _env_int('DB_WORKER_POOL_SIZE', 8, 0, 32)

API_POOL = "api"
WORKER_POOL = "worker"

_pool: MySQLConnectionPool | None = None
_worker_pool: MySQLConnectionPool | None = None
_pool_init_lock = threading.Lock()

# Thread-local storage: the connection_scope() connection and the pool kind.
_local = threading.local()

# Request handlers fail fast (a 503 beats a hung request); background work
# can wait longer for one of its own connections.
_POOL_WAIT_SECONDS = 5.0
_WORKER_POOL_WAIT_SECONDS = 30.0
_POOL_RETRY_INTERVAL = 0.05
_EXHAUSTED_LOG_INTERVAL = 60.0

_THIS_FILE = os.path.normcase(os.path.abspath(__file__))
_SKIP_FILES = (_THIS_FILE, os.path.normcase(os.path.abspath(sys.modules['contextlib'].__file__)))


_skip_cache: dict[str, bool] = {}


def _skipped(filename: str) -> bool:
    skip = _skip_cache.get(filename)
    if skip is None:
        skip = _skip_cache[filename] = os.path.normcase(os.path.abspath(filename)) in _SKIP_FILES
    return skip


def _caller_site() -> str:
    """file:line (function) of the first caller outside this module."""
    frame = sys._getframe(2)
    while frame is not None and _skipped(frame.f_code.co_filename):
        frame = frame.f_back
    if frame is None:
        return "?"
    path = frame.f_code.co_filename
    marker = f"{os.sep}backend{os.sep}"
    short = path[path.rfind(marker) + 1:] if marker in path else os.path.basename(path)
    return f"{short}:{frame.f_lineno} ({frame.f_code.co_name})"


class _Checkout:
    __slots__ = ("thread", "thread_id", "site", "at")

    def __init__(self, site: str):
        current = threading.current_thread()
        self.thread = current.name
        self.thread_id = current.ident
        self.site = site
        self.at = time.monotonic()

    def describe(self, now: float | None = None) -> str:
        held = (now or time.monotonic()) - self.at
        return f"{self.thread} for {held:.0f}s from {self.site}"


class TrackedConnection(PooledMySQLConnection):
    """A pooled connection that knows who checked it out.

    close() is idempotent (the library's second close() would add a brand-new
    connection to the pool), and a wrapper dropped without close() hands its
    connection back to the pool on the next checkout.
    """

    def __init__(self, pool: "TrackedPool", cnx, checkout: _Checkout):
        super().__init__(pool, cnx)
        self._checkout = checkout

    def close(self) -> None:
        """Return the connection to the pool; never raises, never loses it.

        The library's close() resets the session and re-queues the connection
        even when the reset fails, e.g. on "Unread result found" after a
        fetchone() that left rows behind. That dirty connection then failed
        its health check on the next checkout, after leaving the queue, and
        was lost: production lost ~40 such connections in a minute on
        2 Dec 2026. A connection that cannot be reset is disconnected before
        it goes back, so the next checkout reconnects it.
        """
        cnx = self.__dict__.get("_cnx")
        if cnx is None:
            return
        pool = self._cnx_pool
        pool._forget(self)
        self._cnx = None
        try:
            # Rows a caller left unread make the reset fail: discard them first.
            if getattr(cnx, "unread_result", False):
                cnx.consume_results()
            if pool.reset_session:
                cnx.reset_session()
        except Exception as e:
            logger.warning("DB pool %s: could not reset a returned connection (%s: %s); reconnecting it "
                           "(checked out from %s)", pool.kind, type(e).__name__, e,
                           self._checkout.site if self._checkout else "?")
            try:
                cnx.disconnect()
            except Exception:
                pass
        pool.add_connection(cnx)

    def __del__(self):
        cnx = self.__dict__.get("_cnx")
        if cnx is None:
            return
        pool = self.__dict__.get("_cnx_pool")
        self.__dict__["_cnx"] = None
        if pool is not None:
            # No I/O or locks in a finalizer: the next checkout reclaims it.
            pool._orphaned(id(self), cnx, self.__dict__.get("_checkout"))


class TrackedPool(MySQLConnectionPool):
    """MySQLConnectionPool that tracks checkouts and reclaims dropped ones."""

    def __init__(self, *args, kind: str = API_POOL, **kwargs):
        self.kind = kind
        self._holders: dict[int, _Checkout] = {}
        self._holders_lock = threading.Lock()
        self._orphans: collections.deque = collections.deque()
        self._last_exhausted_log = 0.0
        super().__init__(*args, **kwargs)

    def get_connection(self) -> TrackedConnection:  # type: ignore[override]
        self.reclaim_orphans()
        site = _caller_site()
        with CONNECTION_POOL_LOCK:
            try:
                cnx = self._cnx_queue.get(block=False)
            except Exception as err:  # queue.Empty
                raise PoolError("Failed getting connection; pool exhausted") from err
            try:
                healthy = cnx.is_connected()
            except Exception:
                # The ping itself can raise (unread results): never let the
                # connection escape the pool here, reconnect it instead.
                healthy = False
                try:
                    cnx.disconnect()
                except Exception:
                    pass
            if not healthy or self._config_version != cnx.pool_config_version:
                cnx.config(**self._cnx_config)
                try:
                    cnx.reconnect()
                except BaseException:
                    # Back to the queue whatever the error: the library only
                    # did so for InterfaceError and lost the connection otherwise.
                    self._queue_connection(cnx)
                    raise
                cnx.pool_config_version = self._config_version
            checkout = _Checkout(site)
            wrapper = TrackedConnection(self, cnx, checkout)
            with self._holders_lock:
                self._holders[id(wrapper)] = checkout
            return wrapper

    def _forget(self, wrapper: TrackedConnection) -> None:
        with self._holders_lock:
            self._holders.pop(id(wrapper), None)

    def _orphaned(self, wrapper_id: int, cnx, checkout: _Checkout | None) -> None:
        # Called from __del__: deque.append and dict.pop are atomic, no lock.
        self._holders.pop(wrapper_id, None)
        self._orphans.append((cnx, checkout))

    def reclaim_orphans(self) -> int:
        """Return connections whose wrappers were dropped without close()."""
        reclaimed = 0
        while True:
            try:
                cnx, checkout = self._orphans.popleft()
            except IndexError:
                return reclaimed
            logger.warning(
                "DB pool %s: reclaimed a connection that was never closed (checked out by %s)",
                self.kind, checkout.describe() if checkout else "unknown",
            )
            try:
                cnx.reset_session()
            except Exception:
                try:
                    cnx.disconnect()  # get_connection() reconnects it
                except Exception:
                    pass
            try:
                self.add_connection(cnx)
                reclaimed += 1
            except PoolError:
                logger.exception("DB pool %s: could not return a reclaimed connection", self.kind)

    def checked_out(self) -> int:
        return self.pool_size - self._cnx_queue.qsize()

    def holders(self) -> list[_Checkout]:
        with self._holders_lock:
            # list() copies in one step: a finalizer may pop entries meanwhile.
            current = list(self._holders.values())
        return sorted(current, key=lambda c: c.at)

    def held_by_current_thread(self) -> list[_Checkout]:
        me = threading.get_ident()
        return [c for c in self.holders() if c.thread_id == me]

    def log_exhausted(self) -> None:
        now = time.monotonic()
        if now - self._last_exhausted_log < _EXHAUSTED_LOG_INTERVAL:
            return
        self._last_exhausted_log = now
        holders = self.holders()
        logger.error(
            "DB pool %s exhausted (%d of %d connections checked out, %d tracked): %s",
            self.kind, self.checked_out(), self.pool_size, len(holders),
            "; ".join(c.describe(now) for c in holders[:self.pool_size]) or "no tracked holders",
        )


def _new_pool(kind: str, size: int) -> TrackedPool:
    name = "econ_pool" if kind == API_POOL else "econ_worker_pool"
    return TrackedPool(pool_size=size, pool_name=name, kind=kind, **db_config)


def _get_pool(kind: str = API_POOL) -> MySQLConnectionPool:
    """The pool for `kind`, created once (under a lock: a race at start-up
    used to build several pools, each opening pool_size connections)."""
    global _pool, _worker_pool
    if kind == WORKER_POOL and _WORKER_POOL_SIZE > 0:
        if _worker_pool is None:
            with _pool_init_lock:
                if _worker_pool is None:
                    _worker_pool = _new_pool(WORKER_POOL, _WORKER_POOL_SIZE)
        return _worker_pool
    if _pool is None:
        with _pool_init_lock:
            if _pool is None:
                _pool = _new_pool(API_POOL, _DB_POOL_SIZE)
    return _pool


def current_pool_kind() -> str:
    return getattr(_local, 'pool_kind', API_POOL)


def mark_worker_thread() -> None:
    """Route this thread's connections to the worker pool for its lifetime.

    Background threads call it first thing (also usable as a
    ThreadPoolExecutor initializer)."""
    _local.pool_kind = WORKER_POOL


def set_pool_kind(kind: str) -> None:
    """Give a thread its parent's pool kind (thread-locals are not inherited)."""
    _local.pool_kind = kind


def as_worker(fn):
    """Wrap a thread target so the thread uses the worker pool."""
    import functools

    @functools.wraps(fn)
    def run(*args, **kwargs):
        mark_worker_thread()
        return fn(*args, **kwargs)
    return run


@contextmanager
def worker_connections():
    """Use the worker pool inside this block."""
    previous = current_pool_kind()
    _local.pool_kind = WORKER_POOL
    try:
        yield
    finally:
        _local.pool_kind = previous


def connections_held_by_current_thread() -> list[str]:
    """Descriptions of pooled connections this thread has checked out.

    Used to catch connections held across slow calls (LLM requests)."""
    held = []
    for pool in (_pool, _worker_pool):
        if isinstance(pool, TrackedPool):
            held.extend(c.describe() for c in pool.held_by_current_thread())
    return held


def pool_status() -> dict:
    """Checked-out / size per pool, for health endpoints and tests."""
    status = {}
    for kind, pool in ((API_POOL, _pool), (WORKER_POOL, _worker_pool)):
        if isinstance(pool, TrackedPool):
            status[kind] = {"size": pool.pool_size, "checked_out": pool.checked_out()}
    return status


def get_connection() -> PooledMySQLConnection:
    """Checkout and return a connection from this thread's pool.

    mysql-connector's pool raises PoolError at once when every connection is
    checked out; a burst of requests then failed instead of waiting a moment
    (production, 2026-11-27). Retry for a few seconds first (longer for
    background threads, which have their own pool).
    """
    kind = current_pool_kind()
    pool = _get_pool(kind)
    wait = _WORKER_POOL_WAIT_SECONDS if kind == WORKER_POOL else _POOL_WAIT_SECONDS
    deadline = time.monotonic() + wait
    while True:
        try:
            return pool.get_connection()
        except PoolError:
            if time.monotonic() >= deadline:
                if isinstance(pool, TrackedPool):
                    pool.log_exhausted()
                raise
            time.sleep(_POOL_RETRY_INTERVAL)


def _get_scoped_or_new_connection():
    """Return the thread-local scoped connection if inside connection_scope(), else checkout a new one."""
    scoped = getattr(_local, 'conn', None)
    if scoped is not None:
        return scoped, False  # (connection, should_close)
    return get_connection(), True


@contextmanager
def connection_scope():
    """Hold a single pooled connection for all queries in this scope.

    While inside this context manager, fetch_all() and fetch_one() will
    automatically reuse the same connection instead of checking out new ones.
    A nested scope reuses the outer one (it used to replace it and then clear
    it, so the rest of the outer scope checked out extra connections).
    """
    outer = getattr(_local, 'conn', None)
    if outer is not None:
        yield outer
        return
    conn = get_connection()
    _local.conn = conn
    try:
        yield conn
    finally:
        _local.conn = None
        conn.close()


def execute_query(query: str, params: tuple | list | None = None) -> int:
    """Execute a query with optional parameters and commit. Returns lastrowid."""
    conn, should_close = _get_scoped_or_new_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(query, params)
            conn.commit()
            return cursor.lastrowid
    finally:
        if should_close:
            conn.close()


def fetch_all(query: str, params: tuple | list | None = None) -> list[dict]:
    """Execute a query and fetch all results as a list of dicts."""
    conn, should_close = _get_scoped_or_new_connection()
    try:
        with conn.cursor(dictionary=True) as cursor:
            cursor.execute(query, params)
            return cursor.fetchall()
    finally:
        if should_close:
            conn.close()


def fetch_one(query: str, params: tuple | list | None = None) -> dict | None:
    """Execute a query and fetch one result as a dict, or None.

    The cursor is buffered: with an unbuffered cursor a query matching more
    than one row left rows unread, closing raised "Unread result found", and
    the connection was lost to the pool (production, 2 Dec 2026: duplicate
    researcher names). A query that may match several rows should still say
    which one it wants (ORDER BY ... LIMIT 1).
    """
    conn, should_close = _get_scoped_or_new_connection()
    try:
        with conn.cursor(dictionary=True, buffered=True) as cursor:
            cursor.execute(query, params)
            return cursor.fetchone()
    finally:
        if should_close:
            conn.close()
