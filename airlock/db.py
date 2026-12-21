"""One way to get a database connection: borrowed from this process's pool (ADR 0003)."""

import atexit
import os
import threading

import psycopg
from psycopg import generators, pq
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

DEFAULT_URL = "postgresql://airlock:airlock@localhost:54329/airlock"

# The most connections one thread holds at once: the reconciler's settle and the approval queue's read_before hold the
# action's row on one while budget.reserve borrows a second. require_pool() refuses a pool smaller than this.
MOST_HELD_BY_ONE_THREAD = 2

CHECK_SECONDS = 1.0  # the longest the health check waits for the server's answer before the connection is discarded

# libpq's TCP settings for every pooled connection, unless DATABASE_URL sets its own: probe a connection after 30 s
# with nothing to say, and give up on a peer that has not answered for about a minute (ADR 0003). tcp_user_timeout
# exists on Linux only; elsewhere libpq ignores it.
TCP_SETTINGS = {"keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 3,
                "tcp_user_timeout": 60_000}

_pool: ConnectionPool | None = None
_lock = threading.Lock()
_inherited = []  # pools a forked child got from its parent: never used, closed or garbage-collected there


def database_url() -> str:
    # Read on every call so tests can point it somewhere else.
    return os.environ.get("DATABASE_URL", DEFAULT_URL)


def connect():
    """`with connect() as conn:` borrows an autocommit connection with dict rows from this process's pool, and gives it
    back at the end of the block. Group statements with `with conn.transaction():`. Waits AIRLOCK_POOL_WAIT seconds at
    most for a free connection, then raises psycopg_pool.PoolTimeout (a psycopg.OperationalError)."""
    return pool().connection()


def pool() -> ConnectionPool:
    """This process's pool for DATABASE_URL, made on first use; a new one if DATABASE_URL has changed (tests)."""
    global _pool
    url = database_url()
    with _lock:
        if _pool is None or _pool.conninfo != url:
            if _pool is not None:
                _pool.close()
            in_url = conninfo_to_dict(url)
            _pool = new = ConnectionPool(
                url, open=True, name="airlock", min_size=1,
                max_size=int(os.environ.get("AIRLOCK_POOL_SIZE", "10")),
                timeout=float(os.environ.get("AIRLOCK_POOL_WAIT", "5")),
                # No server-side prepared statements: the reset would drop them on every return.
                kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": None,
                        **{name: value for name, value in TCP_SETTINGS.items() if name not in in_url}},
                check=lambda conn: _check(new, conn),
                reset=_reset)
        return _pool


def require_pool() -> None:
    """Refuse to start a process whose pool cannot lend one thread all the connections it may hold at once: with fewer,
    that thread waits for a connection it is itself holding, and fails, every time (FINDINGS W2)."""
    size = pool().max_size
    if size < MOST_HELD_BY_ONE_THREAD:
        raise SystemExit(f"AIRLOCK_POOL_SIZE is {size}, below {MOST_HELD_BY_ONE_THREAD}: this process holds an action's"
                         f" row on one connection while it reserves budget on another (ADR 0003, Size)")


def _check(pool: ConnectionPool, conn) -> None:
    """Before a connection is handed out: an empty query, answered within CHECK_SECONDS. A connection that fails is
    closed here, so it is never lent, and the pool replaces it.

    The time limit is for a server that stopped answering without closing the connection (a host gone, a failover that
    moved the address, a NAT that dropped an idle flow): nothing else would end the wait until TCP gave up (W1). A
    failure usually means every idle connection is dead (a restart, or a failover), so all of them are replaced at
    once: the pool would otherwise back off (1 s, then 2 s, ...) on each dead one in turn, past AIRLOCK_POOL_WAIT."""
    try:
        conn.pgconn.send_query(b"")
        # psycopg's own wait loop (as conn.execute uses), with a deadline. On timeout it raises an OperationalError.
        for result in conn.wait(generators.execute(conn.pgconn), timeout=CHECK_SECONDS):
            if result.status != pq.ExecStatus.EMPTY_QUERY:
                raise psycopg.OperationalError(f"health check answered {pq.ExecStatus(result.status).name}")
    except Exception:
        conn.close()
        pool.drain()
        raise


def _reset(conn) -> None:
    """On return, after the pool has rolled back any transaction left open: what a borrower set on the connection object
    goes back to how the pool made it, then the server session does (DISCARD ALL: session locks, SETs, temporary
    tables, LISTEN, prepared statements). If this fails, the pool closes the connection instead of lending it."""
    conn.autocommit = True
    conn.read_only = conn.isolation_level = conn.deferrable = None
    conn.row_factory = dict_row
    conn.cursor_factory = psycopg.Cursor
    conn.prepare_threshold = None
    conn.execute("DISCARD ALL")


@atexit.register
def _close() -> None:
    # While the pool's threads still run: at interpreter shutdown they cannot be stopped, and each would be waited for.
    if _pool is not None:
        _pool.close()


def _forget_inherited_pool() -> None:
    # A forked child must not touch its parent's pool: the sockets are the parent's (closing one would end the parent's
    # session) and its threads did not survive the fork. Kept referenced so it is never collected; the child makes its
    # own on first use.
    global _pool, _lock
    _inherited.append(_pool)
    _pool, _lock = None, threading.Lock()


os.register_at_fork(after_in_child=_forget_inherited_pool)
