# ADR 0003: A connection pool in each process

Date: 20 Dec 2026. Status: proposed (slice 7).

## Context

`docs/LOAD.md` found the first limit. `db.connect()` opened a new Postgres connection for every transaction, at 9.3 ms p50 against 0.4 ms for a query on an open one. A worker made 5 per action and a proposal 2 more. The cost was CPU on both ends: 68 ms of the machine's CPU per action, against 18 ms with reused connections. On that laptop it also hit a hard wall of about 175 new connections a second (Docker's port table). A what-if that reused connections gave 3.7–5 times the throughput. That what-if was unbounded, never checked a connection and reset nothing, and this ADR is about those three things.

## Decisions

### The pool: psycopg_pool

`psycopg-pool` from PyPI (`ConnectionPool`), the psycopg project's own pool. On PyPI (20 Dec 2026) it has the same maintainer as psycopg (Daniele Varrazzo), the same repository (github.com/psycopg/psycopg) and its docs on psycopg.org. Locked at 3.3.4. Its one dependency, `typing-extensions`, was already installed. It is the only new dependency.

Rejected:
- **Keeping the harness's what-if.** Twenty lines, but unbounded, with no health check and no reset: everything below would be written again.
- **PgBouncer.** With a new connection per transaction to PgBouncer, the client-side connect and the port churn stay (LOAD.md), and it is one more process to run.
- **SQLAlchemy's pool.** A large dependency for one of its parts.

### One pool per process, behind `db.connect()`

- `with connect() as conn:` still gives an autocommit connection with dict rows. It is now borrowed from the process's pool and given back at the end of the block. Every caller already used it this way. `db.pool()` returns the pool.
- The pool is made on first use, for the URL that `DATABASE_URL` names. If `DATABASE_URL` changes (tests do this), the old pool is closed and a new one made. It is closed at exit (`atexit`), while its threads still run. Left to interpreter shutdown, each of its four threads would be waited for 5 s.

### Size

- **`AIRLOCK_POOL_SIZE`** (default 10) is the most connections one process holds. A pool opens one at start, grows on demand and shrinks back after 10 idle minutes (`max_idle`). It replaces each connection after an hour (`max_lifetime`).
- **Against Postgres:** the sum of `AIRLOCK_POOL_SIZE` over every process must stay below `max_connections` (100 by default, 3 of them reserved for superusers), less what migrations, `psql` and monitoring need. Ten processes at the default already take a default server. Raise `max_connections` or lower the size; never let pools compete for the last slots. A pool that cannot connect makes its callers wait, then fail.
- **Against threads:** a worker thread uses one connection at a time. Two callers hold two at once:
  - the reconciler, which holds the action's row while it reserves budget in a transaction of its own (by design: the reservation must commit before the call);
  - the approval queue's read of a "before", for the same reason.

  So the most connections one thread holds at once is **2**, `db.MOST_HELD_BY_ONE_THREAD`: `reconciler.settle` → `budget.reserve`, and `approvals.read_before` → `budget.reserve` (each releases only after its transaction, so never a third). On a smaller pool that thread waits for a connection it is itself holding, fails after `AIRLOCK_POOL_WAIT`, and does so on every try: a reconciler on a pool of one settles nothing (FINDINGS W2). **`db.require_pool()` refuses to start** (`SystemExit`, naming `AIRLOCK_POOL_SIZE` and the reason) a process whose pool is smaller; `reconciler.main()` and the API's startup call it. The worker and the reaper never hold two, so they do not.

  A returned connection is also reset in the background before it is lent again, so a thread that gives one back and asks again at once may need another. Plan for two per busy thread. `worker.main()`, the reaper and the reconciler are one thread each, and the default leaves them room. The API serves its sync routes from a thread pool of 40 (anyio's default, which Starlette uses): at size 10, at most 10 requests use the database at once and the rest wait (below). Size an API process to its concurrent requests.
- The load harness packs worker threads into processes, so it sets threads + 2 for each.

### When the pool is exhausted

- **Bounded wait, then a clear error.** A caller waits at most **`AIRLOCK_POOL_WAIT`** (default 5 s), then gets `psycopg_pool.PoolTimeout` ("couldn't get a connection after 5.00 sec"). That is a `psycopg.OperationalError`, so everything that handles a lost database handles it. The one overrun is a health check begun just before the deadline, which may finish its second (below, "A server that stops answering"): a borrow ends within 6 s at the defaults.
- **The queue is bounded by the threads.** Each waiting caller is one blocked thread, waiting at most `AIRLOCK_POOL_WAIT`. Airlock is synchronous, so the queue cannot outgrow the process's threads. `max_waiting` (refuse at once past a count) is left off: it would be a second limit with nothing more to protect. The queue in front of the API's thread pool is a different one, and this ADR leaves it as it was.
- **Why 5 s:** it is the send window. A worker that waits longer for its intent's connection would decide not to send anyway. Any other wait that long means the process is overloaded, and failing loudly beats queueing.
- **A timeout acts as a crash at that step,** which the design already covers:
  - at the claim, nothing is claimed;
  - at step 4 or 6, the action stays `claimed` with no attempt, and the reaper requeues it when its lease ends;
  - at step 8, after the write, the attempt stays `sending`, and the reaper makes the action `unknown` for the reconciler;
  - at release, the reservation counts as spent until its window ends (U1).
- **Every time check stays right,** because a wait for a connection comes before the check or inside a time the check already counts:
  - the lease's clock starts before the claim asks for its connection;
  - the send window starts before the intent asks for its connection;
  - the intent compares the lease with `clock_timestamp()` after its row lock, and approve and the reconciler compare after theirs.

  A wait can make a worker give up. It can never make it send late.
- **A known stall.** If every connection in a pool is held by a caller waiting for its second (the reconciler, the queue's read of a before), none gets one. Each fails after `AIRLOCK_POOL_WAIT` and lets go: bounded, not permanent. It needs as many of those at once as the pool holds, for example 10 queue reads in one API process at the default size. The upgrade is the read in a background job, which `approvals.py` already marks.

### Reset on return

What happens at the end of `with connect() as conn:`, in order:

1. **psycopg's own end of `with conn:`**, which psycopg_pool's `connection()` wraps around the block, in the caller's thread:
   - **The block ended normally:** a transaction still open is **committed**, not rolled back. `with conn.transaction():` blocks inside have already committed at their own end, so this is only a transaction begun by hand (`conn.execute("BEGIN")`, or statements run after turning autocommit off). With none open, the usual case under autocommit, nothing is sent. Before the pool, `psycopg.connect()`'s `with` did the same.
   - **The block raised:** a transaction still open is **rolled back** (a `conn.transaction()` block the exception passed through has already rolled back its own). If that rollback fails, psycopg logs it and the exception goes on.
2. **psycopg_pool takes it back**, in one of its background threads, by the connection's state:
   - still inside a transaction, or in an aborted one: **rolled back**, and closed if that fails. After step 1 this is only a connection whose rollback failed there but which still works.
   - in the middle of a query: **closed**;
   - broken (the server or the network ended it): **replaced** by a new one, never reset or lent.
3. **Airlock's reset (`db._reset`)**, in the same thread:
   - **The connection object goes back to how the pool made it:** `autocommit` on; `read_only`, `isolation_level` and `deferrable` unset (the server's defaults); `row_factory` `dict_row`; `cursor_factory` psycopg's `Cursor`; `prepare_threshold` off. These live in psycopg, not in the server's session, so `DISCARD ALL` cannot reset them, and the pool lends the same object again. psycopg sends `read_only`, `isolation_level` and `deferrable` with every `BEGIN` of `conn.transaction()`: one left `read_only` would fail the next borrower's writes, at step 8 turning a write that succeeded into an `unknown`, and a tuple `row_factory` would break its `row["id"]` (FINDINGS W3). Each assignment is client-side only and sends nothing.
   - **Then `DISCARD ALL`**, which PgBouncer runs between clients in session mode. It:
     - releases session advisory locks;
     - undoes every `SET`, back to the connection's startup values (options in the URL are kept);
     - drops temporary tables;
     - stops any `LISTEN`;
     - closes cursors;
     - deallocates prepared statements.

   If any of it fails, the pool closes that connection rather than lend it. A connection given back with autocommit off used to fail here (`DISCARD ALL` cannot run inside the transaction psycopg would open) and be closed; autocommit now goes back on first, and it is kept.
- The background thread runs steps 2 and 3 after the return, so the caller does not wait. The connection is lent again once the reset is done.
- **Server-side prepared statements are off** (`prepare_threshold=None`). psycopg prepares a query it has run five times on one connection, and the reset would drop them on every return. Off, each query is planned each time. Off also means a migration that adds a column under running processes cannot break a cached `SELECT *` plan.
- **Not reset:** type adapters a borrower registers on `conn.adapters`, and notice or notify handlers it adds. psycopg has no way to put the adapters back short of a new connection. Nothing in Airlock registers any of them.

### Session state in Airlock's code, as found

Every use that could outlive a transaction on a pooled connection:

- **Advisory locks:** all transaction-scoped. `budget._hold` takes the tenant's with `pg_advisory_xact_lock`, the reaper takes one-reaper-at-a-time with `pg_try_advisory_xact_lock`, and `alarms.check` takes `pg_advisory_xact_lock`. None is a session lock. The reconciler takes no advisory lock: it locks each `unknown` row with `FOR UPDATE SKIP LOCKED`, and `row_version` decides. Until slice 7, ADR 0001 said the single-leader jobs "take an advisory lock" and reasoned about a session lock; it now says what the code has always done.
- **`SET`:** only `SET LOCAL`, in one Adversary test and in the harness's EXPLAIN. The failure tests' `lock_timeout` and `statement_timeout` arrive as connection options in `DATABASE_URL`, so every connection of that pool starts with them, and the reset keeps them.
- **Temporary tables, `LISTEN`, cursors that outlive a transaction:** none.
- **Autocommit and the other client-side settings:** set as the pool makes each connection, and nothing changes them (the reset puts them back regardless). `migrate` and the tests' admin connections use connections of their own, outside the pool.
- **Prepared statements:** psycopg's automatic ones are the only session state pooling would have added. They are off (above).

So nothing had to change to be correct with pooling. The reset makes that true for whatever comes next, on the server and on the connection object (but for the adapters and handlers above), by construction instead of by review. `tests/integration/test_pool.py` leaves a session advisory lock, a `SET` and a temporary table on a connection, then checks that the next borrower of the same connection has none of them and still has the URL's startup options. It fails without the reset. A second test turns autocommit off and `deferrable` and prepared statements on, and checks that the next borrower gets the same connection with all three put back; it fails without the client-side half. The Adversary's W3 test does the same for `read_only`, `isolation_level` and `row_factory`.

### Health checks, and a database restart

- Before lending a connection, the pool runs an empty query on it and waits at most 1 s for the answer (`db._check`; the next section says why the limit). One that fails is closed there, never lent, and replaced, and the caller waits, within `AIRLOCK_POOL_WAIT`, for a good one.
- **On the first failed check, every idle connection is replaced at once** (`pool.drain()`). A restart kills them all, and psycopg_pool backs off after each failed check (none after the first, then 1 s, 2 s, 4 s), so with four or more dead idle connections the caller ran out its 5 s, and with two or three it waited seconds. The Adversary's F6 test found it: it kills every backend mid-run, and failed until this was added.
- **Why check at all:** without the check, each dead idle connection fails one caller, as a crash at that step. At step 8 that turns a write that succeeded into an `unknown`, and a HubSpot update the reconciler settles is never undoable (T1). Before the pool, a new connection after a restart simply worked.
- It costs one round trip per borrow (LOAD.md, "With the pool"). It is not a guarantee: a server that dies between the check and the query is a crash at that step, as it always was.

### A server that stops answering

A server can stop answering without closing the connection: its host lost power or was cut off, a failover moved the address to another machine, or a NAT or firewall dropped an idle flow. Nothing comes back and nothing is closed, so the client waits until TCP gives up: about 15 minutes on Linux for data sent and never acknowledged (`tcp_retries2`), two hours before a quiet connection is even probed (the OS's keepalive default, on Linux and macOS), and never for a server process that froze while its host still answers. Before the pool, every transaction opened a new connection, which after a failover reached the new server. A pooled connection can sit idle pointing at the old one, and the check, with no time limit, waited on it far past `AIRLOCK_POOL_WAIT` (FINDINGS W1). Three settings, each for a different part of that:

- **A time limit on the health check: 1 s** (`db.CHECK_SECONDS`). The check sends its empty query and waits for the answer in psycopg's own wait loop, given a timeout (`Connection.wait` over `psycopg.generators.execute`, the pair `cursor.execute` uses). No answer in time, and the connection is closed there and never lent, and the drain above replaces every idle one, all made before the move. The caller then gets a new connection to whatever the address reaches now. This is the only one of the three that also covers a frozen server, and it works the same on every platform.
  - psycopg_pool looks at the caller's deadline only between checks, so a check begun just before it can run its full second past it: a borrow ends within `AIRLOCK_POOL_WAIT` + 1 s.
  - Why 1 s: an empty query is answered in one round trip, well under a millisecond here; a server that takes a second to answer one is overloaded or gone. A false alarm costs reconnecting the idle connections, once.
  - psycopg is locked at 3.3.10. If an upgrade changed `Connection.wait` or `generators.execute`, every check would fail, and every borrow with it: loudly, at once, in the first test.
- **TCP keepalives on every pooled connection** (libpq's `keepalives_idle` 30 s, `keepalives_interval` 10 s, `keepalives_count` 3, in `db.TCP_SETTINGS`). The OS probes a connection that has had nothing to say for 30 s and drops it after three unanswered probes, about a minute in all. A probe goes out while nothing sent waits for its acknowledgment: on an idle pooled connection, and on a borrowed one waiting for the answer to a query the server's host has acknowledged. That does two things the check cannot:
  - it keeps a NAT or firewall from dropping an idle pooled connection in the first place (cloud NAT gateways and load balancers drop a flow after as little as 4 idle minutes);
  - it ends a borrowed query, or a reset, whose server's host went away, which before waited until TCP gave up.

  A host that still answers probes, as one with a frozen server process does, is not caught.
- **`tcp_user_timeout` 60 s:** the longest data sent may go unacknowledged before the kernel drops the connection. It covers what keepalives skip, data in flight to a host that went away (a query, a `COMMIT`, the reset's `DISCARD ALL`): 60 s instead of about 15 minutes. It equals the keepalives' total (30 + 3 × 10 s), the usual pairing, because on Linux it also decides when unanswered keepalives drop the connection.
- **Linux and macOS.** Airlock runs on Linux (Docker), where all four apply. On macOS, the development laptop, libpq maps the keepalive settings to `TCP_KEEPALIVE`, `TCP_KEEPINTVL` and `TCP_KEEPCNT` and they apply: `tests/integration/test_pool.py` reads them back from the socket. macOS has no `TCP_USER_TIMEOUT`, and libpq ignores `tcp_user_timeout` there, so data in flight to a host that went away waits for macOS's own retransmission limit. The check's time limit is the same on both. None of the TCP settings applies to a Unix-socket connection, which has no network to lose.
- **`DATABASE_URL` wins.** A setting the URL names (`?keepalives_idle=60`) is used instead of Airlock's, so an operator can fit them to a network without a code change.

Not set, and why:

- **`statement_timeout`.** The server enforces it, so it does nothing for a server that has stopped answering, which is this problem. As a cap on slow statements it would have to exceed every legitimate wait: `decide` waits for an action's row lock, which the reconciler and the approval queue hold across a CRM call. A cap short enough to matter would turn a slow but correct wait into a crash at that step. An operator who wants one sets it in the URL's `options` or on the role.
- **`idle_in_transaction_session_timeout`.** Also server-side, so also nothing for W1. It covers the mirror case: a client that dies inside a transaction while the server lives on. The server holds that client's row locks until its own keepalive notices (two hours by default), and the reaper and the reconciler skip the locked row meanwhile. But Airlock sits idle inside a transaction by design while the reconciler and the queue make CRM calls holding the action's row (up to two calls, each up to the adapter's timeout), so the limit would have to exceed that. It is about how the server watches its clients, which the pool neither caused nor changes, and it belongs on the server or the role, with the server's `tcp_keepalives_idle`: a residual, noted here.

Still not bounded: a borrowed query, the reset and the rollback on return have no client-side time limit, because psycopg has no per-statement one to give them. Against a host that went away, the TCP settings end them in about a minute on Linux. Against a server process that froze while its host still answers, nothing does, as before the pool.

### Fork

- The pool is made on first use, so a process that forks before touching the database has nothing to share. The harness spawns its processes, and Airlock's own processes do not fork.
- A child forked after the pool has connections (gunicorn's `--preload`, `multiprocessing` with fork) must not use its parent's pool:
  - the connections' sockets are shared with the parent, so the child's queries would interleave with the parent's on one session;
  - closing one would end the parent's session;
  - the pool's threads did not survive the fork.

  `os.register_at_fork` makes the child drop it and make its own on first use. The child keeps a reference to the old pool, so it is never garbage-collected, and nothing is ever sent on those sockets. A test forks a child after the pool has connections and checks that the child's backend is not one of the parent's.

## Consequences

- `airlock/db.py`: `connect()` borrows from the pool, `pool()` returns it, and `require_pool()` refuses a pool too small for a thread that holds two. `docs/INTERFACES.md`: `connect()`'s new contract, `AIRLOCK_POOL_SIZE` and `AIRLOCK_POOL_WAIT`, what bounds a borrow.
- Tests: the test process holds up to 21 connections at once (20 racing workers and the `db` fixture), so `tests/conftest.py` sets `AIRLOCK_POOL_SIZE=25`. The suite takes about half the time it did.
- `scripts/load.py`: the what-if is gone, because `db.connect()` is the pool. A raw connection is measured directly where the old cost is still the point (the machine line, the connection-churn section).
- Not done: PgBouncer, to share connections across hosts. Its transaction pooling would work as is, because every lock Airlock takes is transaction-scoped and no prepared statement is used. Also not done: a bound on the queue in front of the API's thread pool.
