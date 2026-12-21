# Load: how Airlock's write path behaves under load

**Since slice 7, Airlock pools its connections (ADR 0003), and a worker that knows it sent nothing requeues the action after a backoff instead of waiting out its lease.** The section "With the pool" re-measures the rows the pool affects, side by side with the figures below. Everything from here to that section is as measured before the pool, in slice 6, and reads in that past tense: "as Airlock is" there means a new connection per transaction, and "pooled" means the what-if the real pool has replaced.

Measured on 20 Dec 2026 on one laptop with `scripts/load.py`, against `FakeCrm`. Every figure below comes from one run of `uv run python -m scripts.load` (18.2 minutes, "the main run"), whose full output is the appendix, unless it is marked as a re-run. Twice, an earlier run of the harness (larger backlogs, otherwise the same runs) said something this one did not. Both times this file says so and gives its numbers. After a review, the two settings whose results had differed most between those two runs were run three more times each, interleaved, in one 4.2-minute session ("the re-runs"; appendix, "Re-runs"): the open loop at 30/s with 64 workers and a 300 ms CRM, and 64 workers on one tenant. Every other figure is from a single run.

## The answer in brief

1. **The first thing that breaks is the new database connection that Airlock opens for every transaction** (`db.connect()`, "a connection per call").
   - A worker opens 5 connections per action, and a proposal 2 more. Each costs 9.3 ms (p50), where a query on an open connection costs 0.4 ms.
   - That cost is CPU on both ends: 68 ms of the machine's CPU per written action, against 18 ms with reused connections.
   - Throughput stops rising at 16 workers (50.3 actions/s; 47.0 at 64), once the roughly 3.7 cores that were free before the runs are in use (4.3 of the 8 were already busy; 7.9 of 8 during the run).
   - On this laptop it also hits a hard wall. Docker's VM holds each closed connection's port for 60 s, out of 10,536 ports, which caps a sustained rate near 175 connections/s, about 25 actions/s.
2. **The second is one tenant's budget lock** (`pg_advisory_xact_lock` on the ledger), taken three times per action.
   - With reused connections, one tenant reached 62.8 actions/s with 16 workers and 80.0/s with 64, the only two worker counts run: four times the workers gave 27% more, with 56.7 of the 64 workers' connections waiting on that lock. Twenty tenants reached 185.8 and 213.5/s.
   - Without pooling, one tenant ran 32.9/s with 16 workers (one run) and anywhere from 16.2 to 50.1/s with 64 over five runs, with 54–57 of the 64 connections waiting on the lock in each run that recorded it. Whether more workers help or hurt one tenant is not settled here.
   - In the earlier run, 38 actions were left `claimed` when the run stopped. By elimination in `worker.py` they had missed the 5 s send window and sent nothing (section 2). They would take the safe detour through `unknown` and the reconciler; that run stopped before their lease ended and ran no reconciler, so it did not see the detour.
3. **For a HubSpot customer, HubSpot's own limit binds long before either.**
   - 100 calls per 10 s per app, at 3 calls per update, is 3.3 updates/s per account.
   - On Free and Starter accounts the daily limit is 250,000 calls (ADR 0002, which does not record other tiers' limits): 0.96 updates/s averaged over the day, and that is if Airlock has the account's whole quota.
   - Every single-tenant drain here with a record per action, from 16.2/s (64 workers, the earlier run) to 80.0/s (pooled), ran 5 to 83 times faster than those limits. So scale is a question of how many tenants, not how busy one is.

Headline numbers:
- **Best throughput:** 213.5 actions/s, in the pooled what-if (64 workers, 20 tenants, CRM 0 ms). As Airlock is today, 50.3/s (16 workers, 20 tenants, CRM 0 ms), and 45.7/s with a 300 ms CRM (64 workers).
- **Latency at that point**, closed loop, p50 / p99 per phase, pooled at 64 workers:
  - claim 14 / 175 ms
  - reserve 53 / 558 ms
  - intent 57 / 552 ms
  - outcome 16 / 150 ms
  - release 42 / 491 ms

  End to end in the open loop, as Airlock is, at 30/s (64 workers, CRM 300 ms): p50 760–1,449 ms and p99 2.1–3.0 s over three re-runs. The main run gave 930 ms and 2.8 s; an earlier run fell behind (18.2/s written) with a p50 of 2.0 s.
- **One tenant:** as Airlock is, 32.9/s with 16 workers (one run), and 16.2 to 50.1/s with 64 over five runs (25.2 in the main run, 38.8–50.1 in the re-runs). Pooled, 62.8/s with 16 workers and 80.0/s with 64, one run each.

Nothing got stuck: every action of the main run and the re-runs ended `written`, and none was left waiting past its deadline (deadlines are 24 h, so that only rules out a broken reaper).
- **Double writes** were checked within each worker process, because each has its own `FakeCrm`. In the main run, then, only the four failure runs, which use one process, could see a write repeated by another worker; they saw none. The re-runs sum the check over all processes (`double_writes` in `scripts/load.py`, added after review) and saw none in six runs of 8 processes each.
- **Locks:** nothing here reads `pg_locks`. What this file says about locks comes from the waits sampled in `pg_stat_activity`.

The rest of this file is the evidence, and what it does not show.

## Machine

- **Hardware:** Apple M1 Pro, 8 cores (6 performance, 2 efficiency), 16 GB, macOS 26.6.2, Python 3.13.15.
- **Database:** Postgres 17.12 in Docker Desktop (the compose service; its VM has 8 CPUs and 7.7 GB), with its defaults: `max_connections` 100, `shared_buffers` 128 MB, `synchronous_commit` on.
- **Shared, and busy:** the harness, Postgres and the owner's desktop share the laptop. Before the runs, with nothing of the harness running, **4.3 of the 8 cores were already busy** (desktop apps, the Docker VM); before the re-runs, 3.7.
- **Client-side cost of one query:** a new connection plus one query takes 9.3 / 14 / 33 ms (p50 / p95 / p99), through SCRAM password authentication and Docker's published port (6.9 / 10.0 / 21 ms before the re-runs). One query on an open connection takes 0.4 / 1.1 / 7.1 ms.

## How to reproduce

```sh
docker compose up -d --wait              # the compose Postgres (127.0.0.1:54329); the harness never touches its data
uv sync
uv run python -m scripts.load            # every section; prints the tables below
uv run python -m scripts.load --only depth --only failure   # sections: throughput, open, hotspots, depth, failure, connections
uv run pytest tests/unit/test_load_arithmetic.py            # the harness's percentiles, rates, parsing and double-write count
```

The re-runs come from the short script in the appendix's "Re-runs", which calls the harness's own `run()`. Since slice 7 the harness runs Airlock with its pool, so the figures before "With the pool" come from `main` at `942a075` (slice 6); the pooled runs from the script in the appendix "With the pool: the runs".

The harness creates its own database (`airlock_load_<pid>`) on the compose server, migrates it, and drops it at the end, even when a run fails. It reads no `.env` and makes no network call: the CRM is in memory. It needs the `docker` CLI and the local `postgres:17` image, to read the Docker VM's port table from a throwaway container. Expect the numbers to move with whatever else the machine is doing (see "What the numbers do not say").

## Method

**What runs.** Airlock's own code, unchanged: `actions.propose`, `worker.run_once` (claim, reserve, re-read, intent, write, outcome, release), `reaper.run_once`, `reconciler.run_once`, `budget`. The harness changes none of it. It does three things around it:

- **It times the phases** by wrapping `worker.process_claimed`, `budget.reserve`, `worker.reread`, `budget.release` and the CRM's `write`, and reads the marks they leave.
- **It turns approvals off**: every live action starts `approved`, as a low-risk one does, so the numbers are the write path, not a person's reaction time.
- **The runs marked "pooled" were a what-if**: they handed out reused connections where `db.connect()` opened a new one. It was unbounded, checked no connection and reset nothing. The real pool (ADR 0003) replaced it in slice 7; "With the pool" measures that, and `scripts/load.py` no longer has the what-if.

**The CRM** is `LoadCrm`, a `FakeCrm` subclass in the harness:

- a sleep on every call: fixed, or uniform in a range;
- any record id, made at version 1 on first use;
- for the failure runs, faults drawn independently per call.

Its timeout is 1 s and its settle delay 2 s, so an `unknown` can settle within a run; HubSpot's are 10 s and 120 s. An update makes 2 CRM calls here (re-read and write); on HubSpot it makes 3.

**The actions.** Each update (`update_close_date`) has a record of its own and read version 1, so nothing goes `stale` and the one-in-flight rule never makes one wait for another. The one exception is the run that puts every action on one record on purpose; it uses notes, which are not re-read, on one tenant. Tenants take turns. Every tenant has a budget far too large to run out, so the ledger is locked and read on every reservation but never says no.

**Workers** run `worker.main()`'s loop: `run_once()`, and `POLL_SECONDS` (1 s) of sleep when nothing was due.

- They are threads spread over up to 8 processes. One Python process tops out near 375 new connections a second (measured while building the harness), so with threads in one process the harness would have measured itself.
- The reaper runs its own loop (5 s) in every run.
- The reconciler runs its loop (5 s) only in the failure runs. It must read back the same in-memory CRM the workers wrote to, so those runs use one worker process.
- About 9 idle connections in every run are the harness's own (its parked proposer connections and its monitor), not Airlock's.

**Closed loop and open loop.**

- **Closed loop** (the throughput, hot-spot and pooled tables): a backlog is proposed first, then the workers drain it as fast as they can. The rate is written actions over the time from the start to the last write. These tables say what the system can do flat out, and their latencies are per phase only: there is no end-to-end figure, which in a drain would only measure the queue. The backlog is proposed over reused connections, because it is setup and not measured.
- **Open loop** (the open-loop and failure tables): proposals arrive at a fixed rate from 8 threads calling `actions.propose`, as Airlock does it, whatever the system is doing. Each one's latency runs from when it was *due*, so a proposer that fell behind cannot hide a slow system. It ends at the database time its write committed: the `ok` attempt's `finished_at`.

**Phases** (per worker run, in ms):

- **claim**: from the start of `run_once` to the start of step 4: connect, the claim transaction, close.
- **reserve**: step 4, `budget.reserve`.
- **re-read**: step 5, one CRM read.
- **intent**: from the re-read to the write starting: connect, the fenced intent transaction (row lock, the tenant lock for the pause check, the attempt).
- **CRM call**: the write.
- **outcome**: from the write's end to `budget.release` starting: connect and the outcome transaction.
- **release**: `budget.release`.

**Evidence.**

- **What each connection was doing**: `pg_stat_activity`, sampled every 0.1 s; the tables give the mean number of connections in each state. "Idle in transaction" means Postgres is waiting on the client between statements, the round trip.
- **CPU, all as cores busy on average over the run**:
  - Postgres: its container's cgroup counter, read with `pg_read_file`.
  - Docker's VM and its port-forwarding proxy (`com.docker.backend`, which every query crosses): their CPU time from `ps`.
  - The harness: `getrusage` in each of its processes.
  - The whole machine: macOS `host_statistics`.
- **Connections and commits per written action**: `pg_stat_database`. A new backend commits a transaction of its own while it starts, so unpooled runs show about 5 more commits per action than they make.
- **The Docker VM's ports held in TIME_WAIT** after each run, read from `/proc/net/sockstat`.

**Not measured:**

- the HTTP layer (propose is called in-process);
- approvals;
- the HubSpot adapter's third call per update;
- alarms;
- runs longer than a minute, so nothing here says anything about vacuum or bloat;
- more than one machine.

## 1. Throughput and latency of the write path

Closed loop, 20 tenants, as Airlock is (appendix, "Throughput"):

| workers | CRM 0 ms: actions/s | whole machine busy (of 8 cores) | CRM 300 ms: actions/s | whole machine busy |
|---|---|---|---|---|
| 1 | 9.1 | 6.2 | 1.3 | 4.8 |
| 4 | 31.8 | 7.5 | 5.2 | 5.4 |
| 16 | 50.3 | 7.9 | 15.6 | 5.9 |
| 64 | 47.0 | 8.0 | 45.7 | 7.3 |

Phases, p50 / p95 / p99 in ms:

| run | claim | reserve | re-read | intent | CRM call | outcome | release |
|---|---|---|---|---|---|---|---|
| 1 worker, 0 ms | 15 / 46 / 83 | 17 / 82 / 126 | 0.0 | 17 / 53 / 103 | 0.0 | 15 / 43 / 94 | 15 / 51 / 92 |
| 16 workers, 0 ms | 36 / 177 / 215 | 48 / 249 / 349 | 0.0 | 48 / 268 / 339 | 0.0 | 37 / 170 / 265 | 40 / 184 / 245 |
| 64 workers, 300 ms | 105 / 328 / 542 | 130 / 612 / 744 | 303 / 307 / 309 | 85 / 355 / 736 | 303 / 309 / 314 | 80 / 497 / 592 | 88 / 584 / 831 |
| pooled, 1 worker, 0 ms | 2.2 / 6.9 / 13 | 3.9 / 14 / 27 | 0.0 | 4.2 / 14 / 25 | 0.0 | 2.6 / 7.9 / 16 | 3.0 / 10 / 22 |

What the tables say:

- **One worker spends almost all its database time connecting.** Each of its five transactions takes 15–17 ms p50 as Airlock is, and 2.2–4.2 ms with a reused connection: 9.1 against 45.5 actions/s.
- **With a 0 ms CRM, throughput stops rising at 16 workers** (50.3/s, then 47.0/s at 64) because the machine is out of CPU: the roughly 3.7 cores that were free before the runs are in use (4.3 of 8 were busy before; 7.9 and 8.0 of 8 during these runs). The phases grow with the workers (claim p50 15 → 36 → 149 ms) while the CRM call stays at 0. The time goes to waiting for a CPU and, at 64 workers, to 7.9 connections waiting on `Lock:advisory` (20 tenants, so about 3 workers per tenant collide).
- **With a 300 ms CRM, workers are what limit it**, as Little's law says. An action holds a worker for two CRM calls (re-read and write, 606 ms) plus its five transactions.
  - 1, 4 and 16 workers give 1.3, 5.2 and 15.6/s. One and four workers come close to workers ÷ (0.6 s + database time); at 16, the five transactions already take about 235 ms p50 together.
  - 64 workers give 45.7/s: about 1.4 s per action, of which 0.6 s is the CRM. The rest is the same CPU and lock contention as at 0 ms (machine 7.3 of 8).
  - A worker holds no database connection during a CRM call, so slow CRM calls cost workers, not connections.

**Open loop** (proposals at a fixed rate for 15 s; latency from when each was due to `written`; appendix, "Open loop"):

| run | offered/s | written/s in the window | propose to written p50 / p95 / p99 (ms) | connections per action |
|---|---|---|---|---|
| 16 workers, CRM 0 ms | 30 | 19.9 | 3536 / 5168 / 5321 | 7.1 |
| 16 workers, CRM 0 ms | 60 | 30.5 | 7371 / 10347 / 10414 | 7.0 |
| 64 workers, CRM 300 ms | 30 | 28.7 | 930 / 2568 / 2785 | 8.2 |

- **In an open loop each action costs 7.0–8.2 connections, not 5.** Its proposal opens 2, and idle workers poll with a new connection every second. So the open loop gets less than the closed loop's capacity out of the same machine.
- **30/s is at this laptop's edge, and the machine decides which side a run lands on.**
  - In this run, 16 workers at 0 ms fell behind at 30/s (19.9/s written, p50 3.5 s), while 64 workers at 300 ms kept up (28.7/s, p50 930 ms, p99 2.8 s).
  - The earlier run had them the other way round: 16 workers at 0 ms kept up (29.7/s, p50 194 ms, p99 1.9 s), and 64 workers at 300 ms did not (18.2/s, p50 2.0 s).
  - **Re-runs.** After review, the 64-worker, 300 ms case ran three more times (appendix, "Re-runs"): 28.7, 28.4 and 24.7/s written in the window, p50 812, 760 and 1,449 ms, p99 2.2, 2.1 and 3.0 s. Over its five runs, p50 ran from 760 ms to 2.0 s. The 16-worker case was not re-run: its two runs are all there is.
  - At 60/s nothing kept up in either run.
  - 30/s at 7 connections is 210 connections/s, above the 175/s this laptop's Docker can sustain (see "Connection churn"). A 15-s burst fits in its port table; a sustained minute would not.

## 2. Hot spots

Closed loop, CRM 0 ms, 400 actions each (appendix, "Hot spots" and "What-if: pooled connections"):

| run | actions/s | connections waiting on `Lock:advisory` (mean) | reserve p50 / p99 (ms) | intent p50 / p99 (ms) |
|---|---|---|---|---|
| 16 workers, 1 tenant | 32.9 | 11.6 | 98 / 1185 | 102 / 1171 |
| 16 workers, 20 tenants | 46.3 | 0.0 | 50 / 327 | 51 / 250 |
| 64 workers, 1 tenant | 25.2 | 57.1 | 422 / 4235 | 484 / 4081 |
| 64 workers, 20 tenants | 47.7 | 8.1 | 213 / 1073 | 224 / 1087 |
| pooled, 16 workers, 1 tenant | 62.8 | 13.7 | 54 / 641 | 59 / 638 |
| pooled, 16 workers, 20 tenants | 185.8 | 0.0 | 14 / 139 | 14 / 139 |
| pooled, 64 workers, 1 tenant | 80.0 | 56.7 | 193 / 1234 | 219 / 1845 |
| pooled, 64 workers, 20 tenants | 213.5 | 25.7 | 53 / 558 | 57 / 552 |

- **One tenant against many.** One tenant's reservations queue behind its advisory lock. Each action takes it three times: `reserve`, the pause check inside the intent, and `release`. Each time it holds the lock across 3–6 statements, each a round trip.
  - **Pooled**, where connecting costs nothing, that lock is what limits it: 62.8/s at 16 workers and 80.0/s at 64 (the only two counts run, one run each), against 185.8 and 213.5/s for 20 tenants. Postgres is nearly idle while it happens (0.43 and 0.53 cores) and the connections wait on `Lock:advisory` (13.7 and 56.7).
  - **As Airlock is**, in this run 64 workers on one tenant were slower than 16 (25.2 against 32.9/s), with 57.1 connections queued on the lock and each hand-off waiting for a CPU on a saturated machine. That comparison rests on one run of each, and the 64-worker rate does not repeat: the earlier run gave 16.2/s, and three re-runs after review gave 46.1, 38.8 and 50.1/s (appendix, "Re-runs"), on a machine less busy before they started (3.7 cores against 4.3). The 16-worker case was not re-run. So these runs do not show whether more workers help or hurt one tenant; what every run that recorded it shows is the queue on the lock: 54.2–57.1 of the 64 connections waiting on it.
- **Contention turns into `unknown`.** The intent's wait for the tenant lock counts against the 5 s send window (S1). Its p99 was 4.1 s in this run, and 1.3, 1.8 and 1.3 s in the re-runs.
  - In the earlier run, the same 64-worker, one-tenant case ran at 16.2/s and **38 actions were left `claimed`** when it stopped (its output: "not finished 38, ended claimed 38", and no worker errors). That output did not keep the worker logs, so why is an inference from the code: within a 60 s lease, in a run shorter than that, the only path in `worker.py` that leaves an action `claimed` without an error is step 7's send-window check. Past the window the worker logs "too late to send", sends nothing, and leaves the attempt `sending`.
  - That is the safe outcome by design, but these runs did not see it play out: they stop before the lease ends, and only the failure runs have a reconciler. The lease would expire, the reaper would make the action `unknown`, and the reconciler would read back "not applied" and requeue it. Each such detour would cost a lease (60 s), a settle wait and a claim toward the cap of 5.
- **One record against many** (16 workers, one tenant, notes): one record ran 9.5/s against 34.7/s for a record per action. One in flight per record serialises them: 9.5/s is one action every 105 ms, about the sum of its five transactions' p50 (83 ms) plus the claim race. The 15 idle workers poll every second, each with a new connection: 6.7 connections per action against 5.1.
- **Approvals were off** in every run here; with them on, a person's decision sits between propose and claim.

**The first bottleneck as worker count rises**, with its evidence:

- **It is the connection per transaction.**
  - Connecting is 9.3 ms against 0.4 ms for a query.
  - 5.0–5.2 connections per action in the worker, 7.0–8.2 with the proposal.
  - Pooling multiplies the rate by 3.7–5.0: one worker 9.1 → 45.5/s (5.0×; with one worker, the number of tenants does not matter), and 16 workers with 20 tenants 50.3 → 185.8/s (3.7×).
- **It shows as CPU.**
  - The machine sits at 7.9–8.0 of 8 cores from 16 workers on, about 4.3 of them busy with other things before the runs.
  - Per written action, Docker VM plus proxy plus harness spend 68 ms of CPU as Airlock is (3.42 cores ÷ 50.3/s, 16 workers) against 18 ms pooled (3.39 cores ÷ 185.8/s).
  - The Postgres container's own counter, read from inside the VM, says more (3.72 cores at 64 workers against 2.13 for the whole VM as the Mac sees it): when the Mac is saturated, the VM's CPUs wait for real ones and count that time as their own.
- **It ends in a hard wall on this laptop** (next section).

**The second bottleneck is one tenant's budget lock**: 62.8/s at 16 workers and 80.0/s at 64 with connections free, Postgres idle and the connections waiting on `Lock:advisory`. With many tenants and pooled connections, the next limit is the laptop's CPU again (7.8–7.9 of 8 cores at 185.8–213.5/s, about 4.3 of them busy before the runs), which a dedicated database would move. Postgres itself showed little I/O waiting even then: 0.8 connections on `IO:WalSync` and 3.7 on `LWLock:WALWrite`, out of 73.

### Connection churn

Appendix, "Connection churn":

- **The experiment.** 8 processes opening connections as fast as they can made 8,068 connections in 16.1 s (501/s). Then the next one failed with "server closed the connection unexpectedly".
- **Where the limit is.** At that moment the Docker VM held **10,526 ports in TIME_WAIT, of its 10,536** (ephemeral range 55000–65535). Docker's port forwarder opens a connection into the container for each one we open; Linux keeps each closed one's port for 60 s.
- **The sustained limit.** So this laptop sustains about 10,536 ÷ 60 ≈ **175 new connections a second**. At 7 per action that is about 25 actions/s. Anything faster is a burst that lasts until the table fills: a standalone run while building the harness failed after 10,532 connections in 23.3 s.
- **It did happen.** It is not hypothetical: the first attempt at this suite failed this way, mid-run, and the harness now waits for the table to drain before each run.
- **The production analogue.** It is the client's own ports. Linux's default range of 28,232 ports and a 60 s TIME_WAIT allow about 470 new connections a second from one worker host to one database address: about 67 actions/s per host at 7 connections each, however large the database.

## 3. The claim query at depth

Rows in `actions` of which some are due (`approved`, `next_run_at` passed). The rest of the table:

- 1% approved and backing off, 1% pending approval, 0.5% unknown, 0.1% claimed;
- 5.4% failed; the others written;
- created over 30 days, each keeping its last deadline as `transitions.move` leaves it.

There are 20 tenants and every row is its own record. EXPLAIN (ANALYZE, BUFFERS) times; claim latency is 100 claims on one open connection (appendix, "The claim, reaper and reconciler queries at depth", with the plans):

| rows | due | claim, `budget_ledger` never analyzed | claim, analyzed | claim with sorting off | claim latency p50 / p95 / p99 (ms) | reaper: expired leases | reaper: deadlines | reconciler: unknown rows |
|---|---|---|---|---|---|---|---|---|
| 10,000 | 1,000 | 2.4 ms (bitmap, then sorts) | 0.21 ms (`actions_due`) | 0.18 ms | 2.8 / 13 / 24 | 0.011 ms | 0.015 ms | 0.07 ms |
| 100,000 | 1,000 | 2.8 ms (bitmap, then sorts) | 0.24 ms | 0.18 ms | 2.5 / 3.7 / 6.8 | 0.010 ms | 0.010 ms | 0.41 ms |
| 1,000,000 | 1,000 | 5.1 ms (bitmap, then sorts) | 0.16 ms | 0.14 ms | 2.2 / 3.4 / 3.6 | 0.016 ms | 0.014 ms | 3.8 ms |
| 1,000,000 | 10,000 | **52.4 ms** (bitmap, then sorts) | 0.31 ms | 0.18 ms | 12 / 29 / 42 | 0.022 ms | 0.016 ms | 5.2 ms |
| 1,000,000 | 100,000 | 0.28 ms (`actions_due`) | 0.32 ms | 0.16 ms | 2.4 / 4.4 / 6.3 | 0.011 ms | 0.015 ms | 5.2 ms |

- **No index is missing.** With both tables analyzed, the claim walks `actions_due` in `next_run_at` order and stops at the first row it can lock: 0.16–0.32 ms from 10,000 to 1,000,000 rows and from 1,000 to 100,000 due. The reaper's two queries stay on `actions_leases` and `actions_deadlines` (0.010–0.022 ms). The reconciler's list of `unknown` rows grows with how many there are (4,500–5,000 at 1M rows: 3.8–5.2 ms, every 5 s). No `0006` migration was added.
- **The claim is slow only while `budget_ledger` has never been analyzed**: in a new database, or one restored without statistics.
  - Then Postgres underestimates the matching rows (3 estimated against 9,999 at 10,000 due). It collects every due row with a bitmap scan, runs the one-in-flight check on each, sorts them all, and locks one.
  - The cost grows with the queue's depth, not the table's size: 2.4–5.1 ms at 1,000 due and 52.4 ms at 10,000. At 100,000 due the estimate grows large enough that it switches to the ordered scan by itself (0.28 ms).
  - One `ANALYZE budget_ledger` fixes it on the same data. Autovacuum analyzes the ledger once it has seen about 50 changes, and every reservation and release changes it, so a running system leaves this state within its first minute of traffic.
  - It matters because the claim runs once per worker per action: 52 ms of database CPU per claim with 10,000 due is a backlog that slows its own draining. **Analyze after creating or restoring the database**; the query itself could also be written so that the plan cannot depend on it.
  - An index cannot fix it: Postgres estimates the matching rows per table, not per index. Two candidate indexes on `approved` rows, tried while building this harness, left the plan as it was.
- **The timed claims** (query, audit row and commit, no connecting) took 2.2–2.8 ms p50 at every depth, except 12 ms at 1,000,000 rows with 10,000 due. The plan cannot explain that 12 ms: EXPLAIN gives the same claim 0.31 ms. They ran right after a fresh 1M-row load, whose pages were still being written out (`written=160` in the buffers of the EXPLAIN just before), on a machine already half busy. Read these latencies as including the machine; the EXPLAIN times are the plan's own cost.

## 4. Failure load

Open loop for 30 s, CRM latency uniform in 100–800 ms, the reconciler and reaper running, 20 tenants unless marked. Faults are drawn per CRM call: 5% time out (after the 1 s timeout; half before the CRM got the call, half after it applied the write) and 2% answer 429 (`retry_after` 1 s). Appendix, "Failure load":

| run | offered/s | written/s in the window | propose to written p50 / p95 / p99 (ms) | ended | written by the reconciler | time in `unknown` p50 / p95 / max (s) | 429 pauses | no-budget releases | double writes | not finished | past deadline |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 16 workers, no faults | 8 | 7.7 | 1201 / 1982 / 2181 | written 240 | 0 | – | 0 | 0 | 0 | 0 | 0 |
| 16 workers, faults | 8 | 7.3 | 1565 / 11845 / 17163 | written 240 | 11 | 9.4 / 12.0 / 12.5 | 11 | 0 | 0 | 0 | 0 |
| 64 workers, faults | 20 | 18.7 | 1369 / 5332 / 15863 | written 600 | 10 | 10.7 / 14.0 / 19.0 | 27 | 5 | 0 | 0 | 0 |
| 16 workers, faults, 1 tenant | 8 | 6.8 | 3051 / 13570 / 23017 | written 240 | 5 | 16.8 / 19.3 / 19.3 | 11 | 73 | 0 | 0 | 0 |

- **Does throughput hold?**
  - **Across tenants, yes**: 7.3/s written at 8/s offered (7.7 without faults), and 18.7/s at 20/s. The cost is in the tail: p99 2.2 s without faults, 17.2 s with them, as retries back off and `unknown`s wait out their settle.
  - **For one tenant, no**: 6.8/s at 8/s offered, p50 3.1 s, p99 23 s. Every 429 pauses the whole tenant for its `retry_after`. Here that was 11 pauses, and 73 releases of actions that had been claimed but found the tenant paused.
- **Does the reconciler keep up?** Yes, at these rates.
  - Nothing was left `unknown` at the end. The longest stay was 12.5 s at 8/s: the 8 s settle wait (5 s send window + 1 s timeout + 2 s settle delay) plus up to one 5 s reconciler poll.
  - At 20/s it was 19.0 s, one extra pass. A read-back that times out or meets a pause is tried again on the next run.
  - It reads back one action at a time, so its capacity is about 1 ÷ the CRM's latency. At 0.45 s mean that is about 2 a second. With 5% of writes timing out, one reconciler covers about 40 writes/s. That is arithmetic from these numbers, not measured above 20/s.
- **Did anything get stuck past its deadline?** No. None of the four runs left an action unfinished, and none waited past its deadline. The deadlines are 24 h, so in a run of minutes that column can only catch a broken reaper; the time in `unknown` above is the telling measure.
- **Were any written twice?** No. These runs use one worker process, so one `FakeCrm` saw every write. Every update has its own record, so a record the CRM applied twice would be a double write; there were none, including the timeouts where the CRM applied the write and the worker never heard.

## What would change at a larger scale

- **Pool connections first, inside each worker process.** Done in slice 7 (ADR 0003): see "With the pool". What was measured here is the what-if: an unbounded pool in each process, where a thread takes an idle connection or opens a new one, so in effect every thread keeps its own. A reused connection also lets psycopg prepare a statement on the server once it has run 5 times on that connection, which a new connection per transaction never reaches; the gain below includes that, and the two were not measured apart.
  - The what-if gives 3.7–5.0 times the throughput on the same machine and a quarter of the CPU per action.
  - It removes the port wall (0.0 connections per action).
  - The real change is `psycopg_pool` in each worker process. With a `max_size` below the number of worker threads, threads would wait for a connection, which this did not measure. `db.py` already marks the spot: "add psycopg_pool when connection setup shows up in latency". Nothing else in Airlock changes.
  - PgBouncer alone would not do the same. While each transaction still opens a new connection to PgBouncer, the churn of client ports and of connecting (TCP and authentication) stays, now against PgBouncer; it spares Postgres only the new backend. Behind an in-process pool it can still share connections across hosts: Airlock's advisory locks are all transaction-scoped, which transaction pooling allows, but server-side prepared statements then need PgBouncer's support for them switched on.
- **Then shorten what holds the tenant lock**, but only for a tenant that needs more than about 60 actions/s, which no HubSpot tenant can use.
  - At 80/s with the lock as the limit (56.7 connections waiting on it), each action holds its tenant's lock for at most about 12.5 ms in total: 1000 ÷ 80, a calculation, not a measurement. That is across three transactions of 3–6 round trips each.
  - Folding `reserve` into one statement, or the release into the outcome's transaction, cuts the round trips. A database closer to the workers cuts the time of each.
- **A bigger Postgres** helps once connections are pooled and tenants are many. At 185.8–213.5/s the laptop's cores were full (7.8–7.9 of 8, about 4.3 of them busy before the runs) while the Postgres container used 1.66–1.85 cores, waiting little on I/O. A dedicated database machine would move that limit. The next limits would be the commit rate (5.3–5.5 commits per action pooled, 20 tenants) and, for any one tenant, its lock.
- **Partitioning by tenant**: these numbers do not call for it.
  - Table size from 10,000 to 1,000,000 rows changed the claim by tenths of a millisecond and the reaper not at all, and the lock is already per tenant.
  - What partitioning would buy is dropping old months of `actions` and `audit_log` (3 audit rows per written action without retries) without a long `DELETE`, and vacuuming per partition. Runs of minutes cannot show whether that is needed.
- **A broker** (a queue service instead of the `actions` table): these numbers do not call for one either.
  - The claim is 2.2–14 ms p50 of an action's database time with pooled connections. The cost is in `reserve`, `intent` and `release` (the tenant lock) and in connecting.
  - A broker would replace the claim but keep the budget, intent and outcome transactions and their audit rows, which are the guarantees, and it would add an outbox (ADR 0001).
- **Workers scale with the CRM's latency, not the database.** Throughput is about workers ÷ (the CRM calls + database time). The live runs timed two HubSpot deal writes, at 0.63 s and 0.87 s (ADR 0002): two calls, not a distribution. If all 3 calls of an update took as long, one worker would manage about 0.4–0.5 updates a second. Because a worker holds no connection while it waits on the CRM, a pool can be far smaller than the number of workers.

## What the numbers do not say

- **A laptop is not production.**
  - About half the machine was busy with other things before the runs started (4.3 of 8 cores; 3.7 before the re-runs).
  - Postgres runs in Docker Desktop's VM with its defaults (`shared_buffers` 128 MB), and every query crosses Docker's port forwarder (0.04–0.52 cores of its own).
  - Its port table is the wall in "Connection churn".
  - The same runs gave different numbers an hour apart: 16 workers, 0 ms, 30/s kept up in one run (29.7/s) and not in the other (19.9/s), and 64 workers on one tenant ran anywhere from 16.2 to 50.1/s over five runs. Only two settings were repeated; every other figure is one run. Read the figures as an order of magnitude and a shape, not as capacity planning.
- **FakeCrm is not HubSpot.**
  - Its latency is a sleep, fixed or uniform. HubSpot took 0.63 s and 0.87 s for the two deal writes the live runs timed: two calls, not a distribution.
  - An update makes 2 calls here and 3 on HubSpot (the history check after the write).
  - Its timeout and settle delay (1 s, 2 s) are much shorter than HubSpot's (10 s, 120 s). There, an `unknown` waits at least 135 s before the reconciler reads it back, not 8 s.
  - Faults here are independent coin flips at fixed rates. A real 429 means the account is over its limit, comes in bursts, and pauses the tenant for 10 s by default (the adapter's), not 1 s. With 10 s, the one-tenant failure run's 11 pauses would have stopped it for longer than the run lasted.
- **HubSpot's limits cap one tenant long before Postgres does.**
  - 100 calls per 10 s per app is 10 calls/s; at 3 calls per update, **3.3 updates/s** per account.
  - On Free and Starter accounts, 250,000 calls a day per account (ADR 0002; it does not record other tiers' limits) is 2.9 calls/s, or **0.96 updates/s** averaged over a day, and that is if Airlock has the account's whole quota, which every app in the account shares.
  - Airlock's single-tenant drains here (a record per action) ran 16.2–50.1/s as it is and 62.8–80.0/s pooled: 5–24 times the burst limit and 17–83 times that daily average.
  - So for HubSpot customers, the tenant lock and the reconciler never bind first. The question at scale is how many tenants one database serves.
  - **An extrapolation, not a measurement:** dividing this laptop's rates by about 1 update/s per tenant (a Free or Starter account's whole daily quota) gives about 50 tenants as Airlock is, about 25 if sustained under its port wall, and about 190–220 pooled. Those rates come from drains of a backlog across 20 tenants with a 0 ms CRM: 50.3/s from 400 actions in about 8 s, 185.8–213.5/s from 2,000 actions in 9–11 s. No run had that many tenants, a real CRM's latency, or lasted more than a minute. On a real database host, with pooled connections, more: not measured.
- **Not measured:**
  - the HTTP API;
  - approvals and the people behind them;
  - alarms;
  - runs longer than a minute (vacuum, bloat, the growth of `audit_log`);
  - more than one machine;
  - a worker or the database dying under load.

## Findings for the orchestrator

No Airlock code was changed, and no `0006` migration was added. None of these is a correctness bug: nothing was lost or left stuck, and no double write was seen where the harness could see one (see "The answer in brief").

1. **A new connection per transaction is the first limit** (sections 1 and 2, "Connection churn"): cost, CPU, and a hard port wall at about 175 connections/s on this laptop and about 470/s per worker host on Linux defaults. Pooling is the measured fix. *Done in slice 7 (ADR 0003, "With the pool").*
2. **Contention on one tenant's lock can push the intent past the 5 s send window.** In the earlier run, 38 actions were left `claimed` without having been sent (inferred from the code, section 2). Each would take the `unknown` detour. That is safe, but each detour would cost a lease, a settle wait and one of the 5 claims. A sustained overload of one tenant could fail actions at the claim cap without sending them. Not seen here.
3. **Before `budget_ledger` is first analyzed, the claim sorts every due row** (52.4 ms at 10,000 due against 0.31 ms after). Operational: analyze after creating or restoring the database, or make the claim's plan independent of it.
4. **Idle workers poll with a new connection every second** (6.7 against 5.1 connections per action when 15 of 16 workers had nothing to do). That adds to the churn in finding 1.
5. **A 429 pauses the whole tenant**, by design. Under a steady trickle of 429s one tenant's throughput falls (6.8/s at 8/s offered, 73 no-budget releases).
6. **Candidate improvement, not a bug:** a worker that knows it sent nothing (for example, it missed the send window) still leaves its attempt for the 60-second crash path. Recording "not sent" and requeuing behind the same fence would remove that wait. *Done in slice 7: the attempt is finished `retryable` and the action requeued with backoff (event `not_sent`), in one transaction fenced on `row_version`, counting toward the claim cap.*

## With the pool (slice 7)

Airlock now borrows every connection from a pool in each process (ADR 0003): a check on each borrow, `DISCARD ALL` on each return, no server-side prepared statements. A worker that knows it sent nothing requeues the action after a backoff instead of waiting out its lease. The rows the pool affects were measured again on 20 Dec 2026, on the same laptop, three runs of each, interleaved by round, by the script in the appendix "With the pool: the runs" (6.1 minutes of machine time for 24 runs). Its full output is in that appendix. Every "with the pool" figure below is a range or a list over those three runs. Every "as Airlock was" figure is from slice 6 above, and says how many runs it rests on.

**Machine load.** These figures are the operator's observations during the session, not the harness's output: about 20 minutes before these runs, another job on the laptop (an Android build and two emulators, not this project's) kept all 8 cores busy, with a load average over 300, and a new connection took 164 ms; the harness was started only once two 15-second samples read under 5 of 8 cores busy (4.6 and 4.7). The harness's own 5-second sample just before its runs read **5.7 of 8 cores busy**, against 4.3 before the main run and 3.7 before the re-runs. So the machine was busier before these runs than before the ones they are compared with, which counts against the pool. On this machine at that moment:
- a new connection and one query took 9.6 / 29 / 34 ms (p50 / p95 / p99);
- borrowing a pooled connection (with its check), one query and giving it back took 0.9 / 1.2 / 1.3 ms;
- one query on an open connection took 0.4 / 0.5 / 0.7 ms.

**What changed in the runs.**
- Each worker process's pool is its threads + 2, opened in full before the run, as a long-running process's pool has grown. The main process (proposers, reaper) uses the default of 10.
- The 0 ms closed loops drain the what-if's backlogs (2,000 actions for 20 tenants, 1,000 for one) instead of slice 6's 400, so that a drain lasts seconds. The 300 ms rows keep 150 and 400.

### Before and after

Closed loop, actions/s:

| row | as Airlock was | pooled what-if (one run) | with the pool (three runs) | with the pool ÷ as Airlock was |
|---|---|---|---|---|
| 20 tenants, 16 w, CRM 0 ms | 50.3 (one run) | 185.8 | 168.3, 209.8, 218.3 | 3.3–4.3 |
| 20 tenants, 64 w, CRM 0 ms | 47.0 (one run) | 213.5 | 229.8, 264.9, 234.8 | 4.9–5.6 |
| 20 tenants, 16 w, CRM 300 ms | 15.6 (one run) | – | 21.4, 21.9, 22.2 | 1.4 |
| 20 tenants, 64 w, CRM 300 ms | 45.7 (one run) | – | 74.8, 81.9, 82.5 | 1.6–1.8 |
| 1 tenant, 16 w, CRM 0 ms | 32.9 (one run) | 62.8 | 83.5, 72.8, 83.2 | 2.2–2.5 |
| 1 tenant, 64 w, CRM 0 ms | 25.2–50.1 (four runs: the main run and three re-runs) | 80.0 | 69.7, 77.1, 84.4 | 1.4–3.3 |

An earlier run of 64 workers on one tenant, not in the appendix and with a larger backlog, gave 16.2/s as Airlock was.

Open loop, 30 proposals a second for 15 s, latency from when each was due to `written`:

| row | as Airlock was: written/s in the window; p50; p99 | with the pool (three runs): written/s; p50; p99 |
|---|---|---|
| 16 w, CRM 0 ms | main run: 19.9/s; 3,536 ms; 5,321 ms. Earlier run: 29.7/s; 194 ms; 1.9 s | 28.3, 29.0, 29.7/s; 498, 466, 298 ms; 1,053, 1,023, 1,067 ms |
| 64 w, CRM 300 ms | five runs: 18.2–28.7/s; 760 ms–2.0 s; 2.1–3.0 s (four runs) | 28.7, 28.7, 28.6/s; 679, 705, 700 ms; 1,427, 1,573, 1,348 ms |

Phases at 64 workers, 20 tenants, CRM 0 ms, p50 / p99 in ms:

| phase | as Airlock was (main run) | pooled what-if (one run) | with the pool (three runs) |
|---|---|---|---|
| claim | 149 / 554 | 14 / 175 | 16–19 / 74–169 |
| reserve | 244 / 1,056 | 53 / 558 | 50–58 / 240–318 |
| intent | 258 / 1,016 | 57 / 552 | 54–63 / 294–360 |
| outcome | 158 / 552 | 16 / 150 | 18–21 / 109–133 |
| release | 218 / 923 | 42 / 491 | 41–47 / 234–354 |

What the tables say:

- **The pool did what the what-if said, with its safety on.** Throughput across 20 tenants at 0 ms is 3.3–5.6 times what it was, on a machine busier before the runs. Against the what-if's single run it is 168–218/s against 185.8/s at 16 workers (one of the three runs below it) and 230–265/s against 213.5/s at 64 workers. These runs cannot price the check, the reset and the missing prepared statements separately. Each borrow does cost a round trip more than the what-if's: 0.9 ms against 0.4 ms for a query, above. The check and the reset each count as a transaction, so the database records 15.4–18.2 commits per written action in the closed loops, against 5.3–5.5 in the what-if, and 7.3 in its run of 64 workers on one tenant.
- **No more churn.** 0.0 new connections per action in every run, and 86–309 of the Docker VM's ports in TIME_WAIT after a run, against thousands before. The port wall in "Connection churn" no longer applies to Airlock.
- **The pool itself was never the wait.** Workers waited for a pooled connection at most 0.68 times per action (64 w, 20 tenants, 0 ms: 8 threads per process sharing 10), for 1.6–2.2 ms each on average, and no borrow timed out in any run.
- **With a 300 ms CRM, workers are the limit, as Little's law says.** 16 workers can do at most 16 ÷ 0.61 s ≈ 26/s and did 21.4–22.2/s. 64 workers can do about 105/s and did 74.8–82.5/s, with the machine at 5.6–6.5 of 8.
- **The open loop now keeps up at 30/s in every run,** at both settings. Its latency at 0 ms is no longer the database. Summing the phases' p50 from the claim to the release gives 55–72 ms, and proposing takes 6–7 ms. The rest of the 298–498 ms p50 is waiting to be claimed: a worker that finds nothing sleeps `POLL_SECONDS` (1 s). The earlier unpooled run's 194 ms p50 is below these. A likely reason, not checked: workers that all start together and connect in a few milliseconds stay in step and poll together, where connecting at 9 ms each spread them out. At 300 ms the p50 of 679–705 ms is the two CRM calls (610 ms) plus 70–95 ms.
- **The not-sent change was not exercised here.** No worker missed its send window in any of the 24 runs: the intent's p99 was at most 1.43 s. In slice 6's main run of 64 workers on one tenant it was 4.1 s, and at that setting the earlier run had left 38 actions `claimed`. The tests cover it (`tests/integration/test_pipeline.py`).

### The new first bottleneck

- **For one tenant: its budget lock.** This is slice 6's second bottleneck, now first.
  - 16 workers did 72.8–83.5/s and 64 workers 69.7–84.4/s: four times the workers gave nothing.
  - 13.5 of the 16 connections, and 57.4–60.4 of the 64, waited on `Lock:advisory`, while Postgres used 0.5–0.6 cores.
  - Each action takes the lock three times (`reserve`, the pause check inside the intent, `release`). At about 80/s that is about 12.5 ms of lock-holding per action, across three transactions of 3–6 round trips each. That is a calculation, not a measurement.
  - The fix is unchanged from "What would change at a larger scale": fewer round trips under the lock (one statement for `reserve`, the release folded into the outcome's transaction). It matters only for a tenant that needs more than about 70/s, which no HubSpot tenant can use (3.3 updates/s at HubSpot's burst limit).
- **Across 20 tenants, on this laptop: its CPU, with the tenant locks next.**
  - At 0 ms the machine sat at 7.8–8.0 of 8 cores, about 5.7 of them busy before the runs. Docker's VM took 2.5–2.8 cores (the Postgres container 1.7–2.5 of them, by its own counter), Docker's port proxy 0.5–0.7 and the harness 0.7–1.0.
  - At 64 workers, 20.8–21.9 connections waited on `Lock:advisory`: with 20 tenants, about 3 workers per tenant collide.
  - Postgres waited little on I/O: at 64 workers, 0.7–0.8 connections on `IO:WalSync` and 2.8–3.1 on `LWLock:WALWrite`, out of 90.
  - A dedicated database host would move this limit. These runs do not say where it would stop.
- **For a HubSpot customer, HubSpot's limits still bind first.** That is 3.3 updates/s per account at the burst limit, and about 1/s averaged over a day on Free and Starter. One tenant's 70–85/s here is over 20 times that, so scale is still a question of how many tenants one database serves.
  - An extrapolation, not a measurement: dividing 20 tenants' 168–265/s by about 1 update/s per tenant gives roughly 170–260 tenants on this laptop, from drains of 2,000 actions with a 0 ms CRM lasting 8–12 s. No run had that many tenants, a real CRM's latency, or lasted more than a minute.

### What these runs do not say

Everything in "What the numbers do not say" still holds: one laptop, busy before the runs, Postgres in Docker with its defaults, FakeCrm and not HubSpot, runs of seconds to a minute. In addition:
- **Single runs.** Each "with the pool" row is three runs. Each "as Airlock was" row is slice 6's single run unless it says otherwise, so a ratio against it rests on that one run.
- **Not re-measured:** the failure-load section, the claim at depth (which runs on one open connection and does not change) and connection churn (which measures raw connections). The failure runs put up to 64 worker threads in one process, whose pool the harness sizes to 66, within the server's 100 connections; `scripts/load.py --only failure` has not been run since the pool.
- **The pool's defaults were not load-tested as an operator would deploy them.** The harness packs worker threads into 8 processes and sizes each pool to its threads + 2. A deployment of one-thread worker processes at the default `AIRLOCK_POOL_SIZE` of 10, or an API process at 10 with 40 request threads, was not measured.
- **A database restart under load** was not measured. The tests cover it: a dead idle connection is replaced on the next borrow, and the Adversary's F6 test kills every backend mid-run.

## Appendix: the run's output

The complete output of `uv run python -m scripts.load` that the main run's numbers come from: the tables, the wait-state samples and the query plans. The re-runs are in the next appendix.

Machine: Apple M1 Pro, 8 cores (6 performance, 2 efficiency), 16 GB, macOS 26.6.2, Python 3.13.15. Postgres 17.12 (Debian 17.12-1.pgdg13+1) in Docker (VM: 8 CPUs, 7.7 GB), max_connections 100, shared_buffers 128MB, synchronous_commit on. Before the runs, with nothing of this harness running, 4.3 of 8 cores were busy (desktop apps, the Docker VM).

A new connection and one query (db.connect(), SCRAM password auth over Docker's published port): 9.3 / 14 / 33 ms p50 / p95 / p99. One query on an open connection: 0.4 / 1.1 / 7.1 ms.

### Throughput, closed loop (a backlog proposed first, then drained)

| run | workers | tenants | CRM latency | written | actions/s | Postgres CPU | Docker VM | Docker proxy | harness CPU | whole machine (of 8) | connections per action | commits per action | VM ports in TIME_WAIT after |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 w, 0 ms | 1 | 20 | 0 ms | 150 | 9.1 | 0.34 | 0.80 | 0.12 | 0.19 | 6.2 | 5.1 | 13.7 | 836 |
| 4 w, 0 ms | 4 | 20 | 0 ms | 250 | 31.8 | 1.07 | 1.79 | 0.28 | 0.59 | 7.5 | 5.0 | 10.5 | 2,116 |
| 16 w, 0 ms | 16 | 20 | 0 ms | 400 | 50.3 | 2.17 | 2.18 | 0.26 | 0.98 | 7.9 | 5.1 | 11.9 | 4,138 |
| 64 w, 0 ms | 64 | 20 | 0 ms | 400 | 47.0 | 3.72 | 2.13 | 0.22 | 0.98 | 8.0 | 5.2 | 12.7 | 2,095 |
| 1 w, 300 ms | 1 | 20 | 300 ms | 15 | 1.3 | 0.10 | 0.25 | 0.04 | 0.04 | 4.8 | 5.5 | 23.7 | 2,199 |
| 4 w, 300 ms | 4 | 20 | 300 ms | 40 | 5.2 | 0.25 | 0.48 | 0.06 | 0.13 | 5.4 | 5.2 | 13.1 | 2,430 |
| 16 w, 300 ms | 16 | 20 | 300 ms | 150 | 15.6 | 0.79 | 0.97 | 0.13 | 0.35 | 5.9 | 5.2 | 13.2 | 3,230 |
| 64 w, 300 ms | 64 | 20 | 300 ms | 400 | 45.7 | 2.66 | 2.20 | 0.25 | 0.97 | 7.3 | 5.2 | 12.7 | 3,139 |

CPU columns are cores busy on average over the run: Postgres is its container (inside the Docker VM).

| run | propose | claim | reserve | re-read | intent | CRM call | outcome | release |
|---|---|---|---|---|---|---|---|---|
| 1 w, 0 ms | - / - / - | 15 / 46 / 83 | 17 / 82 / 126 | 0.0 / 0.2 / 0.3 | 17 / 53 / 103 | 0.0 / 0.2 / 0.9 | 15 / 43 / 94 | 15 / 51 / 92 |
| 4 w, 0 ms | - / - / - | 15 / 45 / 177 | 16 / 78 / 256 | 0.0 / 0.1 / 0.3 | 18 / 96 / 178 | 0.0 / 0.1 / 0.2 | 14 / 110 / 131 | 14 / 79 / 192 |
| 16 w, 0 ms | - / - / - | 36 / 177 / 215 | 48 / 249 / 349 | 0.0 / 0.1 / 0.5 | 48 / 268 / 339 | 0.0 / 0.1 / 0.2 | 37 / 170 / 265 | 40 / 184 / 245 |
| 64 w, 0 ms | - / - / - | 149 / 394 / 554 | 244 / 637 / 1056 | 0.0 / 0.2 / 0.9 | 258 / 805 / 1016 | 0.0 / 0.2 / 1.0 | 158 / 438 / 552 | 218 / 604 / 923 |
| 1 w, 300 ms | - / - / - | 23 / 42 / 42 | 25 / 102 / 102 | 304 / 309 / 309 | 41 / 67 / 67 | 305 / 316 / 316 | 32 / 56 / 56 | 24 / 47 / 47 |
| 4 w, 300 ms | - / - / - | 23 / 111 / 166 | 23 / 61 / 62 | 304 / 311 / 312 | 39 / 71 / 87 | 305 / 309 / 313 | 26 / 41 / 43 | 26 / 45 / 53 |
| 16 w, 300 ms | - / - / - | 44 / 167 / 213 | 51 / 166 / 340 | 303 / 316 / 320 | 43 / 113 / 264 | 304 / 322 / 332 | 51 / 339 / 376 | 46 / 312 / 377 |
| 64 w, 300 ms | - / - / - | 105 / 328 / 542 | 130 / 612 / 744 | 303 / 307 / 309 | 85 / 355 / 736 | 303 / 309 / 314 | 80 / 497 / 592 | 88 / 584 / 831 |

Mean connections in each state, sampled every 0.1 s (pg_stat_activity), and the most at once:

| run | max connections | active | connecting | idle | idle in transaction | waiting on Client:ClientRead | waiting on IO:DataFileExtend | waiting on IO:WalSync | waiting on IO:WalWrite | waiting on LWLock:BufferContent | waiting on LWLock:LockManager | waiting on LWLock:ProcArray | waiting on LWLock:WALInsert | waiting on LWLock:WALWrite | waiting on Lock:advisory | waiting on Lock:extend |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 w, 0 ms | 10 | 0.2 | 0.0 | 9.1 | 0.3 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| 4 w, 0 ms | 13 | 0.3 | 0.0 | 9.5 | 1.1 | 0.0 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| 16 w, 0 ms | 25 | 1.1 | 0.0 | 10.9 | 5.8 | 0.0 | 0.0 | 0.3 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.4 | 0.0 | 0.0 |
| 64 w, 0 ms | 66 | 2.6 | 0.1 | 15.6 | 18.8 | 0.1 | 0.0 | 0.7 | 0.0 | 0.1 | 0.1 | 0.1 | 0.0 | 2.9 | 7.9 | 0.0 |
| 1 w, 300 ms | 10 | 0.0 | 0.0 | 9.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| 4 w, 300 ms | 13 | 0.1 | 0.0 | 9.2 | 0.2 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| 16 w, 300 ms | 24 | 0.4 | 0.0 | 9.4 | 1.9 | 0.0 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.1 | 0.0 | 0.0 |
| 64 w, 300 ms | 66 | 1.5 | 0.0 | 12.6 | 10.0 | 0.1 | 0.0 | 0.5 | 0.0 | 0.0 | 0.1 | 0.0 | 0.0 | 1.2 | 1.9 | 0.0 |

(throughput: 2.9 minutes)

### Open loop (proposals arrive at a fixed rate; latency from when each was due to `written`)

| run | offered/s | written/s in the window | propose to written p50 / p95 / p99 (ms) | written | left at the end |
|---|---|---|---|---|---|
| 16 w, 0 ms, 30/s | 30 | 19.9 | 3536 / 5168 / 5321 | 450 | 0 |
| 16 w, 0 ms, 60/s | 60 | 30.5 | 7371 / 10347 / 10414 | 900 | 0 |
| 64 w, 300 ms, 30/s | 30 | 28.7 | 930 / 2568 / 2785 | 450 | 0 |

| run | workers | tenants | CRM latency | written | actions/s | Postgres CPU | Docker VM | Docker proxy | harness CPU | whole machine (of 8) | connections per action | commits per action | VM ports in TIME_WAIT after |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 16 w, 0 ms, 30/s | 16 | 20 | 0 ms | 450 | 24.9 | 2.45 | 1.78 | 0.19 | 0.72 | 7.9 | 7.1 | 14.5 | 5,256 |
| 16 w, 0 ms, 60/s | 16 | 20 | 0 ms | 900 | 36.0 | 2.53 | 2.17 | 0.25 | 1.03 | 7.9 | 7.0 | 14.4 | 6,280 |
| 64 w, 300 ms, 30/s | 64 | 20 | 300 ms | 450 | 28.8 | 1.99 | 2.14 | 0.29 | 0.95 | 6.9 | 8.2 | 16.8 | 3,707 |

CPU columns are cores busy on average over the run: Postgres is its container (inside the Docker VM).

| run | propose | claim | reserve | re-read | intent | CRM call | outcome | release |
|---|---|---|---|---|---|---|---|---|
| 16 w, 0 ms, 30/s | 168 / 529 / 646 | 70 / 312 / 444 | 89 / 414 / 730 | 0.1 / 0.3 / 3.0 | 94 / 435 / 521 | 0.0 / 0.2 / 1.6 | 72 / 280 / 409 | 80 / 329 / 469 |
| 16 w, 0 ms, 60/s | 101 / 393 / 646 | 50 / 230 / 340 | 68 / 308 / 525 | 0.0 / 0.2 / 1.0 | 68 / 302 / 450 | 0.0 / 0.1 / 1.1 | 52 / 223 / 354 | 58 / 251 / 407 |
| 64 w, 300 ms, 30/s | 37 / 458 / 710 | 29 / 314 / 564 | 38 / 386 / 469 | 302 / 305 / 307 | 30 / 368 / 696 | 302 / 305 / 308 | 22 / 333 / 522 | 24 / 330 / 437 |

Mean connections in each state, sampled every 0.1 s (pg_stat_activity), and the most at once:

| run | max connections | active | connecting | idle | idle in transaction | waiting on Client:ClientRead | waiting on IO:WalSync | waiting on IO:WalWrite | waiting on IPC:ProcarrayGroupUpdate | waiting on LWLock:BufferContent | waiting on LWLock:LockManager | waiting on LWLock:ProcArray | waiting on LWLock:WALWrite | waiting on Lock:advisory |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 16 w, 0 ms, 30/s | 30 | 0.9 | 0.0 | 11.3 | 6.3 | 0.1 | 0.5 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.6 | 0.0 |
| 16 w, 0 ms, 60/s | 27 | 1.1 | 0.0 | 11.4 | 6.5 | 0.0 | 0.5 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.5 | 0.0 |
| 64 w, 300 ms, 30/s | 57 | 1.0 | 0.0 | 10.3 | 4.3 | 0.0 | 0.2 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.4 | 0.2 |

(open: 3.3 minutes)

### Hot spots (closed loop, CRM latency 0)

| run | workers | tenants | CRM latency | written | actions/s | Postgres CPU | Docker VM | Docker proxy | harness CPU | whole machine (of 8) | connections per action | commits per action | VM ports in TIME_WAIT after |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 16 w, 1 tenant | 16 | 1 | 0 ms | 400 | 32.9 | 1.26 | 1.97 | 0.28 | 0.66 | 7.6 | 5.1 | 12.5 | 2,023 |
| 16 w, 20 tenants | 16 | 20 | 0 ms | 400 | 46.3 | 2.20 | 2.12 | 0.27 | 0.94 | 7.9 | 5.1 | 12.4 | 4,039 |
| 64 w, 1 tenant | 64 | 1 | 0 ms | 400 | 25.2 | 1.19 | 1.64 | 0.23 | 0.56 | 7.7 | 5.2 | 12.9 | 2,068 |
| 64 w, 20 tenants | 64 | 20 | 0 ms | 400 | 47.7 | 3.70 | 2.33 | 0.22 | 1.02 | 8.0 | 5.1 | 12.5 | 4,130 |
| 16 w, 1 tenant, notes, one record | 16 | 1 | 0 ms | 100 | 9.5 | 0.45 | 0.92 | 0.14 | 0.28 | 5.6 | 6.7 | 16.7 | 676 |
| 16 w, 1 tenant, notes, own records | 16 | 1 | 0 ms | 400 | 34.7 | 1.34 | 2.10 | 0.30 | 0.69 | 7.6 | 5.1 | 12.5 | 2,697 |

CPU columns are cores busy on average over the run: Postgres is its container (inside the Docker VM).

| run | propose | claim | reserve | re-read | intent | CRM call | outcome | release |
|---|---|---|---|---|---|---|---|---|
| 16 w, 1 tenant | - / - / - | 17 / 91 / 208 | 98 / 295 / 1185 | 0.0 / 0.1 / 0.3 | 102 / 352 / 1171 | 0.0 / 0.1 / 0.9 | 16 / 37 / 191 | 93 / 219 / 998 |
| 16 w, 20 tenants | - / - / - | 38 / 204 / 364 | 50 / 232 / 327 | 0.0 / 0.1 / 0.3 | 51 / 206 / 250 | 0.0 / 0.1 / 0.4 | 43 / 149 / 337 | 43 / 226 / 374 |
| 64 w, 1 tenant | - / - / - | 19 / 323 / 396 | 422 / 4055 / 4235 | 0.0 / 0.1 / 0.4 | 484 / 3007 / 4081 | 0.0 / 0.1 / 0.5 | 16 / 117 / 179 | 440 / 3424 / 3531 |
| 64 w, 20 tenants | - / - / - | 140 / 502 / 704 | 213 / 792 / 1073 | 0.0 / 0.2 / 2.0 | 224 / 911 / 1087 | 0.0 / 0.2 / 1.6 | 131 / 520 / 657 | 206 / 811 / 939 |
| 16 w, 1 tenant, notes, one record | - / - / - | 16 / 39 / 72 | 18 / 62 / 98 | - / - / - | 19 / 51 / 77 | 0.1 / 0.3 / 2.7 | 15 / 61 / 67 | 15 / 47 / 69 |
| 16 w, 1 tenant, notes, own records | - / - / - | 18 / 80 / 123 | 99 / 331 / 884 | - / - / - | 104 / 400 / 967 | 0.0 / 0.1 / 0.2 | 16 / 41 / 109 | 98 / 237 / 907 |

Mean connections in each state, sampled every 0.1 s (pg_stat_activity), and the most at once:

| run | max connections | active | connecting | idle | idle in transaction | waiting on Client:ClientRead | waiting on IO:WalSync | waiting on IO:WalWrite | waiting on LWLock:BufferContent | waiting on LWLock:LockManager | waiting on LWLock:ProcArray | waiting on LWLock:WALInsert | waiting on LWLock:WALWrite | waiting on Lock:advisory |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 16 w, 1 tenant | 25 | 0.5 | 0.0 | 9.4 | 1.0 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 11.6 |
| 16 w, 20 tenants | 24 | 1.0 | 0.0 | 11.0 | 5.6 | 0.0 | 0.4 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.4 | 0.0 |
| 64 w, 1 tenant | 73 | 0.5 | 0.0 | 9.4 | 1.2 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 57.1 |
| 64 w, 20 tenants | 64 | 2.7 | 0.1 | 16.4 | 19.9 | 0.1 | 0.8 | 0.0 | 0.0 | 0.1 | 0.0 | 0.1 | 3.1 | 8.1 |
| 16 w, 1 tenant, notes, one record | 18 | 0.2 | 0.0 | 9.2 | 0.3 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| 16 w, 1 tenant, notes, own records | 25 | 0.6 | 0.0 | 9.4 | 1.0 | 0.0 | 0.2 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 11.6 |

(hotspots: 3.9 minutes)

### What-if: pooled connections (closed loop, CRM latency 0)

*Relabelled in slice 7: this section of the harness is gone. The real pool replaced the what-if; "With the pool" measures it.*

| run | workers | tenants | CRM latency | written | actions/s | Postgres CPU | Docker VM | Docker proxy | harness CPU | whole machine (of 8) | connections per action | commits per action | VM ports in TIME_WAIT after |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| pooled, 1 w, 1 tenant | 1 | 1 | 0 ms | 300 | 45.5 | 0.19 | 0.92 | 0.22 | 0.13 | 5.8 | 0.0 | 5.4 | 1,389 |
| pooled, 16 w, 1 tenant | 16 | 1 | 0 ms | 1000 | 62.8 | 0.43 | 1.28 | 0.30 | 0.21 | 6.7 | 0.0 | 5.5 | 35 |
| pooled, 16 w, 20 tenants | 16 | 20 | 0 ms | 2000 | 185.8 | 1.66 | 2.26 | 0.48 | 0.65 | 7.8 | 0.0 | 5.5 | 79 |
| pooled, 64 w, 1 tenant | 64 | 1 | 0 ms | 1000 | 80.0 | 0.53 | 1.44 | 0.32 | 0.27 | 5.3 | 0.1 | 7.3 | 150 |
| pooled, 64 w, 20 tenants | 64 | 20 | 0 ms | 2000 | 213.5 | 1.85 | 2.06 | 0.52 | 0.79 | 7.9 | 0.0 | 5.3 | 229 |

CPU columns are cores busy on average over the run: Postgres is its container (inside the Docker VM).

| run | propose | claim | reserve | re-read | intent | CRM call | outcome | release |
|---|---|---|---|---|---|---|---|---|
| pooled, 1 w, 1 tenant | - / - / - | 2.2 / 6.9 / 13 | 3.9 / 14 / 27 | 0.0 / 0.1 / 0.2 | 4.2 / 14 / 25 | 0.0 / 0.1 / 0.3 | 2.6 / 7.9 / 16 | 3.0 / 10 / 22 |
| pooled, 16 w, 1 tenant | - / - / - | 4.0 / 14 / 94 | 54 / 127 / 641 | 0.0 / 0.1 / 0.3 | 59 / 143 / 638 | 0.0 / 0.1 / 0.2 | 2.9 / 11 / 32 | 54 / 128 / 804 |
| pooled, 16 w, 20 tenants | - / - / - | 11 / 41 / 96 | 14 / 58 / 139 | 0.0 / 0.1 / 0.2 | 14 / 58 / 139 | 0.0 / 0.1 / 0.2 | 8.5 / 32 / 77 | 11 / 46 / 93 |
| pooled, 64 w, 1 tenant | - / - / - | 3.8 / 96 / 146 | 193 / 344 / 1234 | 0.0 / 0.1 / 0.2 | 219 / 1225 / 1845 | 0.0 / 0.1 / 0.2 | 2.6 / 7.6 / 35 | 200 / 532 / 968 |
| pooled, 64 w, 20 tenants | - / - / - | 14 / 99 / 175 | 53 / 261 / 558 | 0.0 / 0.1 / 0.3 | 57 / 291 / 552 | 0.0 / 0.1 / 0.3 | 16 / 82 / 150 | 42 / 205 / 491 |

Mean connections in each state, sampled every 0.1 s (pg_stat_activity), and the most at once:

| run | max connections | active | connecting | idle | idle in transaction | waiting on Client:ClientRead | waiting on IO:DataFileExtend | waiting on IO:WalSync | waiting on IO:WalWrite | waiting on IPC:ProcarrayGroupUpdate | waiting on LWLock:BufferContent | waiting on LWLock:LockManager | waiting on LWLock:ProcArray | waiting on LWLock:WALInsert | waiting on LWLock:WALWrite | waiting on Lock:advisory | waiting on Lock:extend | waiting on Lock:transactionid |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| pooled, 1 w, 1 tenant | 10 | 0.1 | 0.0 | 9.1 | 0.7 | 0.0 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| pooled, 16 w, 1 tenant | 26 | 0.3 | 0.0 | 9.5 | 1.2 | 0.0 | 0.0 | 0.2 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 13.7 | 0.0 | 0.0 |
| pooled, 16 w, 20 tenants | 25 | 1.0 | 0.0 | 11.4 | 10.6 | 0.2 | 0.0 | 0.6 | 0.0 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.8 | 0.0 | 0.0 | 0.0 |
| pooled, 64 w, 1 tenant | 73 | 0.4 | 0.0 | 12.8 | 1.2 | 0.1 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 56.7 | 0.0 | 0.0 |
| pooled, 64 w, 20 tenants | 73 | 1.2 | 0.0 | 15.7 | 24.3 | 0.5 | 0.0 | 0.8 | 0.0 | 0.0 | 0.1 | 0.1 | 0.0 | 0.1 | 3.7 | 25.7 | 0.0 | 0.0 |

(pooled: 2.0 minutes)

### The claim, reaper and reconciler queries at depth

Rows in `actions` (rows, of which due): the due rows are `approved` with `next_run_at` passed; of the rest, 1% approved and backing off, 1% pending approval, 0.5% unknown, 0.1% claimed, 5.4% failed, the others written, created over 30 days and each keeping its last deadline, as `transitions.move` leaves it. 20 tenants, each row its own record. Each claim is EXPLAINed twice: with `budget_ledger` never analyzed, as in a new database (no `pg_statistic` rows, `reltuples` -1), and after `ANALYZE budget_ledger`, as autovacuum does once it has seen about 50 changes to it. Everything after that runs with both tables analyzed. Claim latency is 100 claims in a row on one open connection: the query, its audit row and the commit, without connecting.

| rows | due | fill + vacuum (s) | claim, ledger never analyzed (EXPLAIN) | reads | claim (EXPLAIN) | reads | claim p50 / p95 / p99 (ms) | claim, sorting off (EXPLAIN) | reaper: expired leases | reaper: deadlines | reconciler: unknown rows |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 10,000 | 1,000 | 0.2 | 2.430 ms | bitmap heap scan, then sorts | 0.210 ms | actions_due | 2.8 / 13 / 24 | 0.176 ms | 0.011 ms | 0.015 ms | 0.066 ms |
| 100,000 | 1,000 | 1.4 | 2.848 ms | bitmap heap scan, then sorts | 0.242 ms | actions_due | 2.5 / 3.7 / 6.8 | 0.183 ms | 0.010 ms | 0.010 ms | 0.405 ms |
| 1,000,000 | 1,000 | 15.9 | 5.077 ms | bitmap heap scan, then sorts | 0.159 ms | actions_due | 2.2 / 3.4 / 3.6 | 0.140 ms | 0.016 ms | 0.014 ms | 3.819 ms |
| 1,000,000 | 10,000 | 14.3 | 52.421 ms | bitmap heap scan, then sorts | 0.310 ms | actions_due | 12 / 29 / 42 | 0.176 ms | 0.022 ms | 0.016 ms | 5.163 ms |
| 1,000,000 | 100,000 | 14.2 | 0.283 ms | actions_due | 0.322 ms | actions_due | 2.4 / 4.4 / 6.3 | 0.163 ms | 0.011 ms | 0.015 ms | 5.189 ms |

`claim, ledger never analyzed`, 1,000,000 rows, 10,000 due:

```
Update on actions  (cost=462.60..470.63 rows=1 width=98) (actual time=52.259..52.265 rows=1 loops=1)
  Buffers: shared hit=20011 read=387 dirtied=3 written=160
  InitPlan 2
    ->  Limit  (cost=462.16..462.17 rows=1 width=42) (actual time=52.021..52.025 rows=1 loops=1)
          Buffers: shared hit=19997 read=383 written=160
          ->  LockRows  (cost=462.16..462.20 rows=3 width=42) (actual time=52.020..52.023 rows=1 loops=1)
                Buffers: shared hit=19997 read=383 written=160
                ->  Sort  (cost=462.16..462.17 rows=3 width=42) (actual time=51.793..51.797 rows=1 loops=1)
                      Sort Key: a.next_run_at
                      Sort Method: quicksort  Memory: 931kB
                      Buffers: shared hit=19996 read=383 written=160
                      ->  Nested Loop Anti Join  (cost=246.58..462.15 rows=3 width=42) (actual time=1.461..46.619 rows=9999 loops=1)
                            Buffers: shared hit=19996 read=383 written=160
                            ->  Nested Loop  (cost=246.30..439.58 rows=4 width=57) (actual time=1.449..16.365 rows=9999 loops=1)
                                  Buffers: shared hit=43 read=338 written=160
                                  ->  Bitmap Heap Scan on actions a  (cost=246.14..418.32 rows=641 width=51) (actual time=1.431..10.607 rows=9999 loops=1)
                                        Recheck Cond: ((deadline_at > now()) AND (state = ANY ('{pending_approval,approved,unknown}'::text[])) AND (next_run_at <= now()) AND (state = 'approved'::text))
                                        Filter: (ANY ((tenant_id = (hashed SubPlan 1).col1) AND (crm = (hashed SubPlan 1).col2)))
                                        Heap Blocks: exact=303
                                        Buffers: shared hit=3 read=338 written=160
                                        ->  BitmapAnd  (cost=245.89..245.89 rows=44 width=0) (actual time=1.350..1.351 rows=0 loops=1)
                                              Buffers: shared hit=2 read=36
                                              ->  Bitmap Index Scan on actions_deadlines  (cost=0.00..29.41 rows=2282 width=0) (actual time=1.103..1.103 rows=34750 loops=1)
                                                    Index Cond: (deadline_at > now())
                                                    Buffers: shared read=29
                                              ->  Bitmap Index Scan on actions_due  (cost=0.00..215.91 rows=19149 width=0) (actual time=0.183..0.183 rows=10000 loops=1)
                                                    Index Cond: (next_run_at <= now())
                                                    Buffers: shared hit=2 read=7
                                        SubPlan 1
                                          ->  Function Scan on unnest  (cost=0.01..0.21 rows=20 width=64) (actual time=0.015..0.016 rows=20 loops=1)
                                  ->  Memoize  (cost=0.16..0.26 rows=1 width=70) (actual time=0.000..0.000 rows=1 loops=9999)
                                        Cache Key: a.tenant_id, a.crm
                                        Cache Mode: logical
                                        Hits: 9979  Misses: 20  Evictions: 0  Overflows: 0  Memory Usage: 3kB
                                        Buffers: shared hit=40
                                        ->  Index Scan using budget_ledger_pkey on budget_ledger l  (cost=0.15..0.25 rows=1 width=70) (actual time=0.002..0.002 rows=1 loops=20)
                                              Index Cond: ((tenant_id = a.tenant_id) AND (crm = a.crm))
                                              Filter: ((paused_until IS NULL) OR (paused_until <= now()))
                                              Buffers: shared hit=40
                            ->  Index Scan using actions_one_in_flight_per_record on actions b  (cost=0.28..4.57 rows=1 width=27) (actual time=0.003..0.003 rows=0 loops=9999)
                                  Index Cond: ((tenant_id = a.tenant_id) AND (crm = a.crm) AND (record_id = a.record_id))
                                  Filter: (state = ANY ('{claimed,unknown}'::text[]))
                                  Buffers: shared hit=19953 read=45
  ->  Index Scan using actions_pkey on actions  (cost=0.42..8.46 rows=1 width=98) (actual time=52.084..52.085 rows=1 loops=1)
        Index Cond: (id = (InitPlan 2).col1)
        Buffers: shared hit=19999 read=385 written=160
Planning:
  Buffers: shared hit=32
Planning Time: 0.463 ms
Execution Time: 52.421 ms
```

`claim`, 1,000,000 rows, 10,000 due:

```
Update on actions  (cost=21.61..29.64 rows=1 width=98) (actual time=0.231..0.233 rows=1 loops=1)
  Buffers: shared hit=26 read=2 dirtied=2
  InitPlan 2
    ->  Limit  (cost=0.83..21.18 rows=1 width=42) (actual time=0.080..0.081 rows=1 loops=1)
          Buffers: shared hit=9
          ->  LockRows  (cost=0.83..12968.39 rows=637 width=42) (actual time=0.079..0.080 rows=1 loops=1)
                Buffers: shared hit=9
                ->  Nested Loop  (cost=0.83..12962.02 rows=637 width=42) (actual time=0.073..0.074 rows=1 loops=1)
                      Join Filter: ((l.tenant_id = a.tenant_id) AND (l.crm = a.crm))
                      Rows Removed by Join Filter: 2
                      Buffers: shared hit=8
                      ->  Nested Loop Anti Join  (cost=0.83..12747.86 rows=637 width=50) (actual time=0.060..0.060 rows=1 loops=1)
                            Buffers: shared hit=7
                            ->  Index Scan using actions_due on actions a  (cost=0.54..9814.71 rows=641 width=51) (actual time=0.052..0.052 rows=1 loops=1)
                                  Index Cond: (next_run_at <= now())
                                  Filter: ((state = 'approved'::text) AND (deadline_at > now()) AND (ANY ((tenant_id = (hashed SubPlan 1).col1) AND (crm = (hashed SubPlan 1).col2))))
                                  Buffers: shared hit=5
                                  SubPlan 1
                                    ->  Function Scan on unnest  (cost=0.01..0.21 rows=20 width=64) (actual time=0.007..0.009 rows=20 loops=1)
                            ->  Index Scan using actions_one_in_flight_per_record on actions b  (cost=0.28..4.58 rows=1 width=27) (actual time=0.007..0.007 rows=0 loops=1)
                                  Index Cond: ((tenant_id = a.tenant_id) AND (crm = a.crm) AND (record_id = a.record_id))
                                  Filter: (state = ANY ('{claimed,unknown}'::text[]))
                                  Buffers: shared hit=2
                      ->  Materialize  (cost=0.00..1.40 rows=20 width=20) (actual time=0.011..0.012 rows=3 loops=1)
                            Buffers: shared hit=1
                            ->  Seq Scan on budget_ledger l  (cost=0.00..1.30 rows=20 width=20) (actual time=0.006..0.006 rows=3 loops=1)
                                  Filter: ((paused_until IS NULL) OR (paused_until <= now()))
                                  Buffers: shared hit=1
  ->  Index Scan using actions_pkey on actions  (cost=0.42..8.46 rows=1 width=98) (actual time=0.110..0.111 rows=1 loops=1)
        Index Cond: (id = (InitPlan 2).col1)
        Buffers: shared hit=12 read=1
Planning:
  Buffers: shared hit=4
Planning Time: 0.556 ms
Execution Time: 0.310 ms
```

`reaper: expired leases`, 1,000,000 rows, 100,000 due:

```
LockRows  (cost=0.15..4.18 rows=1 width=326) (actual time=0.002..0.002 rows=0 loops=1)
  Buffers: shared hit=1
  ->  Index Scan using actions_leases on actions  (cost=0.15..4.17 rows=1 width=326) (actual time=0.002..0.002 rows=0 loops=1)
        Index Cond: (lease_expires_at <= now())
        Filter: (state = 'claimed'::text)
        Buffers: shared hit=1
Planning:
  Buffers: shared hit=54
Planning Time: 0.124 ms
Execution Time: 0.011 ms
```

`reaper: deadlines`, 1,000,000 rows, 100,000 due:

```
LockRows  (cost=1123.54..34361.80 rows=102096 width=326) (actual time=0.005..0.005 rows=0 loops=1)
  Buffers: shared hit=2
  ->  Bitmap Heap Scan on actions  (cost=1123.54..33340.84 rows=102096 width=326) (actual time=0.005..0.005 rows=0 loops=1)
        Recheck Cond: ((deadline_at <= now()) AND (state = ANY ('{pending_approval,approved,unknown}'::text[])))
        Buffers: shared hit=2
        ->  Bitmap Index Scan on actions_deadlines  (cost=0.00..1098.02 rows=102096 width=0) (actual time=0.004..0.004 rows=0 loops=1)
              Index Cond: (deadline_at <= now())
              Buffers: shared hit=2
Planning Time: 0.041 ms
Execution Time: 0.015 ms
```

`reconciler: unknown rows`, 1,000,000 rows, 100,000 due:

```
Sort  (cost=3784.13..3795.38 rows=4500 width=38) (actual time=4.770..4.979 rows=4500 loops=1)
  Sort Key: next_run_at
  Sort Method: quicksort  Memory: 439kB
  Buffers: shared hit=1149
  ->  Bitmap Heap Scan on actions  (cost=1205.24..3511.07 rows=4500 width=38) (actual time=2.397..4.218 rows=4500 loops=1)
        Recheck Cond: ((state = ANY ('{claimed,unknown}'::text[])) AND (state = ANY ('{pending_approval,approved,unknown}'::text[])))
        Filter: (state = 'unknown'::text)
        Heap Blocks: exact=1008
        Buffers: shared hit=1149
        ->  BitmapAnd  (cost=1205.24..1205.24 rows=651 width=0) (actual time=2.308..2.308 rows=0 loops=1)
              Buffers: shared hit=141
              ->  Bitmap Index Scan on actions_one_in_flight_per_record  (cost=0.00..207.28 rows=5400 width=0) (actual time=0.306..0.306 rows=5502 loops=1)
                    Buffers: shared hit=44
              ->  Bitmap Index Scan on actions_deadlines  (cost=0.00..995.46 rows=120633 width=0) (actual time=1.972..1.973 rows=122500 loops=1)
                    Buffers: shared hit=97
Planning Time: 0.042 ms
Execution Time: 5.189 ms
```

(depth: 0.9 minutes)

### Failure load (open loop, CRM latency 100-800 ms, reconciler and reaper running)

| run | offered/s | written/s in the window | propose to written p50 / p95 / p99 (ms) | states | settled by the reconciler | time in unknown p50 / p95 / max (s) | 429 pauses | no-budget releases | double writes | not finished | waiting past deadline |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 16 w, 8/s, no faults | 8 | 7.7 | 1201 / 1982 / 2181 | written 240 | 0 | 0.0 / 0.0 / 0.0 | 0 | 0 | 0 | 0 | 0 |
| 16 w, 8/s, faults | 8 | 7.3 | 1565 / 11845 / 17163 | written 240 | 11 | 9.4 / 12.0 / 12.5 | 11 | 0 | 0 | 0 | 0 |
| 64 w, 20/s, faults | 20 | 18.7 | 1369 / 5332 / 15863 | written 600 | 10 | 10.7 / 14.0 / 19.0 | 27 | 5 | 0 | 0 | 0 |
| 16 w, 8/s, faults, 1 tenant | 8 | 6.8 | 3051 / 13570 / 23017 | written 240 | 5 | 16.8 / 19.3 / 19.3 | 11 | 73 | 0 | 0 | 0 |

| run | workers | tenants | CRM latency | written | actions/s | Postgres CPU | Docker VM | Docker proxy | harness CPU | whole machine (of 8) | connections per action | commits per action | VM ports in TIME_WAIT after |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 16 w, 8/s, no faults | 16 | 20 | 100-800 ms | 240 | 7.8 | 0.55 | 0.88 | 0.13 | 0.31 | 4.9 | 8.0 | 17.3 | 1,968 |
| 16 w, 8/s, faults | 16 | 20 | 100-800 ms | 240 | 4.9 | 0.60 | 0.75 | 0.11 | 0.24 | 5.6 | 9.8 | 21.8 | 2,849 |
| 64 w, 20/s, faults | 64 | 20 | 100-800 ms | 600 | 14.0 | 1.16 | 1.57 | 0.22 | 0.78 | 5.0 | 10.8 | 22.5 | 6,544 |
| 16 w, 8/s, faults, 1 tenant | 16 | 1 | 100-800 ms | 240 | 6.2 | 0.40 | 0.84 | 0.13 | 0.36 | 3.6 | 10.4 | 22.5 | 2,499 |

CPU columns are cores busy on average over the run: Postgres is its container (inside the Docker VM).

| run | propose | claim | reserve | re-read | intent | CRM call | outcome | release |
|---|---|---|---|---|---|---|---|---|
| 16 w, 8/s, no faults | 30 / 190 / 432 | 18 / 136 / 324 | 20 / 165 / 332 | 426 / 769 / 793 | 20 / 169 / 393 | 466 / 783 / 797 | 18 / 133 / 326 | 14 / 118 / 282 |
| 16 w, 8/s, faults | 41 / 451 / 567 | 24 / 261 / 411 | 26 / 348 / 433 | 434 / 797 / 1073 | 27 / 387 / 510 | 475 / 1002 / 1005 | 23 / 311 / 449 | 21 / 287 / 420 |
| 64 w, 20/s, faults | 21 / 394 / 560 | 16 / 273 / 377 | 19 / 344 / 520 | 483 / 797 / 1028 | 17 / 437 / 599 | 469 / 801 / 1004 | 14 / 279 / 436 | 15 / 285 / 502 |
| 16 w, 8/s, faults, 1 tenant | 25 / 106 / 161 | 14 / 62 / 104 | 16 / 187 / 365 | 478 / 1011 / 1042 | 18 / 241 / 449 | 447 / 801 / 1005 | 14 / 73 / 121 | 13 / 202 / 329 |

Mean connections in each state, sampled every 0.1 s (pg_stat_activity), and the most at once:

| run | max connections | active | connecting | idle | idle in transaction | waiting on Client:ClientRead | waiting on IO:WalSync | waiting on IO:WalWrite | waiting on LWLock:BufferContent | waiting on LWLock:WALWrite | waiting on Lock:advisory |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 16 w, 8/s, no faults | 18 | 0.2 | 0.0 | 8.4 | 0.6 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 |
| 16 w, 8/s, faults | 21 | 0.3 | 0.0 | 8.7 | 1.0 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 |
| 64 w, 20/s, faults | 55 | 0.5 | 0.0 | 9.4 | 2.7 | 0.0 | 0.1 | 0.0 | 0.0 | 0.1 | 0.1 |
| 16 w, 8/s, faults, 1 tenant | 20 | 0.2 | 0.0 | 8.4 | 0.4 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.4 |

(failure: 3.8 minutes)

### Connection churn (new connections as fast as 8 processes go, until the first one fails)

| connections made | seconds | per second | first failure after (s) | VM ports in TIME_WAIT before | after | VM ephemeral port range |
|---|---|---|---|---|---|---|
| 8,068 | 16.1 | 501 | 16.1 | 2,499 | 10,526 | 55000-65535 |

(connections: 1.3 minutes)

Took 18.2 minutes.

## Appendix: Re-runs

After a review, the two settings whose results had differed most between the main run and the earlier one were run three more times each, interleaved, in one session on the same machine. This script, kept out of the repo, calls the harness's own `run()` with the settings `section_open` and `section_hotspots` give them. Run from the repo's root with `PYTHONPATH=. uv run python rerun.py`. The worker processes are spawned, so the `__main__` guard is needed. Its double-write column sums the check over all 8 worker processes (`double_writes`), which the main run did not. Its stderr was empty: no worker logged "too late to send".

```python
"""Re-run two settings of scripts/load.py three times each, interleaved (review item 2)."""
import os
import time

from scripts.load import describe, instrument, run, spread, summary, table, throwaway_database

if __name__ == "__main__":
    os.environ.setdefault("PGCONNECT_TIMEOUT", "10")
    instrument()
    began = time.time()
    opens, hots = [], []
    with throwaway_database() as url:
        describe(url)
        for k in (1, 2, 3):
            opens.append(run(url, f"64 w, 300 ms, 30/s, #{k}", workers=64, latency=(0.3, 0.3), rate=30, seconds=15))
            hots.append(run(url, f"64 w, 1 tenant, #{k}", workers=64, tenants=1, backlog=400))
            print(f"(after round {k}: {(time.time() - began) / 60:.1f} minutes)", flush=True)
    print("## Open loop, 64 w, 300 ms, 30/s\n")
    table(["run", "offered/s", "written/s in the window", "propose to written p50 / p95 / p99 (ms)", "written",
           "left at the end", "double writes (all processes)"],
          [[r["label"], r["rate"], f"{r['in_window']:.1f}", spread(r["e2e"]), r["written"], r["unfinished"],
            r["double_writes"]] for r in opens])
    summary(opens)
    print("## Hot spot, 64 w, 1 tenant\n")
    table(["run", "actions/s", "states", "double writes (all processes)"],
          [[r["label"], f"{r['per_second']:.1f}", dict(r["states"]), r["double_writes"]] for r in hots])
    summary(hots)
    print(f"Took {(time.time() - began) / 60:.1f} minutes.")
```

Its complete output:

Machine: Apple M1 Pro, 8 cores (6 performance, 2 efficiency), 16 GB, macOS 26.6.2, Python 3.13.15. Postgres 17.12 (Debian 17.12-1.pgdg13+1) in Docker (VM: 8 CPUs, 7.7 GB), max_connections 100, shared_buffers 128MB, synchronous_commit on. Before the runs, with nothing of this harness running, 3.7 of 8 cores were busy (desktop apps, the Docker VM).

A new connection and one query (db.connect(), SCRAM password auth over Docker's published port): 6.9 / 10.0 / 21 ms p50 / p95 / p99. One query on an open connection: 0.4 / 0.4 / 0.5 ms.

(after round 1: 1.4 minutes)
(after round 2: 2.8 minutes)
(after round 3: 4.2 minutes)
### Open loop, 64 w, 300 ms, 30/s

| run | offered/s | written/s in the window | propose to written p50 / p95 / p99 (ms) | written | left at the end | double writes (all processes) |
|---|---|---|---|---|---|---|
| 64 w, 300 ms, 30/s, #1 | 30 | 28.7 | 812 / 1954 / 2166 | 450 | 0 | 0 |
| 64 w, 300 ms, 30/s, #2 | 30 | 28.4 | 760 / 1971 / 2095 | 450 | 0 | 0 |
| 64 w, 300 ms, 30/s, #3 | 30 | 24.7 | 1449 / 2670 / 2953 | 450 | 0 | 0 |

| run | workers | tenants | CRM latency | written | actions/s | Postgres CPU | Docker VM | Docker proxy | harness CPU | whole machine (of 8) | connections per action | commits per action | VM ports in TIME_WAIT after |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 64 w, 300 ms, 30/s, #1 | 64 | 20 | 300 ms | 450 | 28.7 | 1.67 | 2.15 | 0.33 | 0.97 | 5.9 | 8.3 | 17.0 | 3,806 |
| 64 w, 300 ms, 30/s, #2 | 64 | 20 | 300 ms | 450 | 28.7 | 1.59 | 2.21 | 0.32 | 0.95 | 5.6 | 8.4 | 17.1 | 5,850 |
| 64 w, 300 ms, 30/s, #3 | 64 | 20 | 300 ms | 450 | 28.1 | 2.29 | 2.08 | 0.26 | 0.98 | 6.9 | 8.0 | 16.4 | 5,672 |

CPU columns are cores busy on average over the run: Postgres is its container (inside the Docker VM).

| run | propose | claim | reserve | re-read | intent | CRM call | outcome | release |
|---|---|---|---|---|---|---|---|---|
| 64 w, 300 ms, 30/s, #1 | 24 / 335 / 466 | 19 / 227 / 287 | 24 / 321 / 426 | 303 / 310 / 311 | 20 / 263 / 470 | 304 / 310 / 312 | 16 / 284 / 387 | 18 / 263 / 367 |
| 64 w, 300 ms, 30/s, #2 | 21 / 336 / 555 | 16 / 229 / 419 | 19 / 283 / 496 | 304 / 310 / 311 | 19 / 291 / 545 | 303 / 309 / 311 | 15 / 209 / 421 | 14 / 249 / 343 |
| 64 w, 300 ms, 30/s, #3 | 81 / 551 / 908 | 56 / 642 / 787 | 67 / 364 / 544 | 303 / 311 / 316 | 51 / 345 / 610 | 304 / 312 / 329 | 38 / 610 / 787 | 41 / 462 / 704 |

Mean connections in each state, sampled every 0.1 s (pg_stat_activity), and the most at once:

| run | max connections | active | connecting | idle | idle in transaction | waiting on Client:ClientRead | waiting on IO:DataFileExtend | waiting on IO:WalSync | waiting on IO:WalWrite | waiting on LWLock:BufferContent | waiting on LWLock:LockManager | waiting on LWLock:WALWrite | waiting on Lock:advisory |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 64 w, 300 ms, 30/s, #1 | 44 | 0.7 | 0.0 | 1.7 | 3.2 | 0.0 | 0.0 | 0.2 | 0.0 | 0.0 | 0.0 | 0.3 | 0.2 |
| 64 w, 300 ms, 30/s, #2 | 43 | 0.7 | 0.0 | 9.5 | 2.7 | 0.0 | 0.0 | 0.2 | 0.0 | 0.0 | 0.0 | 0.2 | 0.1 |
| 64 w, 300 ms, 30/s, #3 | 68 | 1.0 | 0.1 | 11.3 | 6.6 | 0.0 | 0.0 | 0.4 | 0.0 | 0.0 | 0.0 | 0.7 | 0.4 |

### Hot spot, 64 w, 1 tenant

| run | actions/s | states | double writes (all processes) |
|---|---|---|---|
| 64 w, 1 tenant, #1 | 46.1 | {'written': 400} | 0 |
| 64 w, 1 tenant, #2 | 38.8 | {'written': 400} | 0 |
| 64 w, 1 tenant, #3 | 50.1 | {'written': 400} | 0 |

| run | workers | tenants | CRM latency | written | actions/s | Postgres CPU | Docker VM | Docker proxy | harness CPU | whole machine (of 8) | connections per action | commits per action | VM ports in TIME_WAIT after |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 64 w, 1 tenant, #1 | 64 | 1 | 0 ms | 400 | 46.1 | 1.48 | 2.59 | 0.42 | 0.89 | 7.4 | 5.2 | 12.7 | 2,589 |
| 64 w, 1 tenant, #2 | 64 | 1 | 0 ms | 400 | 38.8 | 1.44 | 2.31 | 0.35 | 0.78 | 7.2 | 5.2 | 12.7 | 2,069 |
| 64 w, 1 tenant, #3 | 64 | 1 | 0 ms | 400 | 50.1 | 1.54 | 2.66 | 0.43 | 0.95 | 6.8 | 5.2 | 12.6 | 2,068 |

CPU columns are cores busy on average over the run: Postgres is its container (inside the Docker VM).

| run | propose | claim | reserve | re-read | intent | CRM call | outcome | release |
|---|---|---|---|---|---|---|---|---|
| 64 w, 1 tenant, #1 | - / - / - | 14 / 196 / 216 | 353 / 1311 / 1440 | 0.0 / 0.1 / 0.2 | 370 / 1013 / 1250 | 0.0 / 0.1 / 0.1 | 14 / 21 / 29 | 343 / 528 / 542 |
| 64 w, 1 tenant, #2 | - / - / - | 15 / 265 / 360 | 355 / 2108 / 2320 | 0.0 / 0.1 / 0.5 | 354 / 1420 / 1842 | 0.0 / 0.1 / 0.1 | 13 / 26 / 33 | 366 / 651 / 810 |
| 64 w, 1 tenant, #3 | - / - / - | 14 / 229 / 285 | 319 / 1385 / 1423 | 0.0 / 0.1 / 0.2 | 328 / 959 / 1273 | 0.0 / 0.1 / 0.1 | 12 / 17 / 23 | 319 / 526 / 561 |

Mean connections in each state, sampled every 0.1 s (pg_stat_activity), and the most at once:

| run | max connections | active | connecting | idle | idle in transaction | waiting on Client:ClientRead | waiting on IO:WalSync | waiting on LWLock:BufferContent | waiting on LWLock:WALWrite | waiting on Lock:advisory |
|---|---|---|---|---|---|---|---|---|---|---|
| 64 w, 1 tenant, #1 | 73 | 0.5 | 0.0 | 9.5 | 1.0 | 0.0 | 0.2 | 0.0 | 0.1 | 54.2 |
| 64 w, 1 tenant, #2 | 73 | 0.6 | 0.0 | 9.6 | 1.3 | 0.1 | 0.1 | 0.0 | 0.1 | 56.3 |
| 64 w, 1 tenant, #3 | 73 | 0.6 | 0.0 | 9.6 | 1.5 | 0.0 | 0.2 | 0.0 | 0.1 | 54.6 |

Took 4.2 minutes.

## Appendix: With the pool: the runs

The runs behind "With the pool", on 20 Dec 2026. This script is kept out of the repo, like the re-runs' script. It calls the harness's own `run()` with the settings its sections give, except the 0 ms backlogs (the what-if's), and runs each row once per round, three rounds. Run it from the repo's root with `PYTHONPATH=. uv run python pool_rerun.py`. The operator saw nothing on its stderr during the run, so no worker logged "too late to send"; that is an observation, not part of the output below, whose "not sent, requeued" column (counted from the audit rows) is 0 in every run.

```python
"""Re-measure, with the connection pool (ADR 0003), the rows of docs/LOAD.md the pool affects: three rounds, interleaved."""
import os
import sys
import time

from scripts.load import describe, instrument, percentile, run, summary, table, throwaway_database

# As section_throughput, section_open and section_hotspots set them; 0 ms backlogs as the pooled what-if had them
# (2000 and 1000), so a drain lasts seconds, not a fraction of one.
ROWS = [
    ("20 tenants, 16 w, 0 ms", dict(workers=16, backlog=2000)),
    ("20 tenants, 64 w, 0 ms", dict(workers=64, backlog=2000)),
    ("20 tenants, 16 w, 300 ms", dict(workers=16, latency=(0.3, 0.3), backlog=150)),
    ("20 tenants, 64 w, 300 ms", dict(workers=64, latency=(0.3, 0.3), backlog=400)),
    ("open, 16 w, 0 ms, 30/s", dict(workers=16, rate=30, seconds=15)),
    ("open, 64 w, 300 ms, 30/s", dict(workers=64, latency=(0.3, 0.3), rate=30, seconds=15)),
    ("1 tenant, 16 w, 0 ms", dict(workers=16, tenants=1, backlog=1000)),
    ("1 tenant, 64 w, 0 ms", dict(workers=64, tenants=1, backlog=1000)),
]

if __name__ == "__main__":
    smoke = "--smoke" in sys.argv
    os.environ.setdefault("PGCONNECT_TIMEOUT", "10")
    instrument()
    began = time.time()
    results = {label: [] for label, _ in ROWS}
    with throwaway_database() as url:
        describe(url)
        for k in (1,) if smoke else (1, 2, 3):
            for label, settings in ROWS:
                if smoke:
                    settings = settings | {"backlog": min(settings.get("backlog", 0), 60), "seconds": 3} \
                        if "backlog" in settings else settings | {"seconds": 3}
                results[label].append(run(url, f"{label}, #{k}", **settings))
            print(f"(after round {k}: {(time.time() - began) / 60:.1f} minutes)", flush=True)
    def p50_p99(values):
        return "-" if not values else f"{percentile(values, 50):.0f}/{percentile(values, 99):.0f}"

    print("## Each row, three runs (separated by ;)\n")
    table(["row", "actions/s (open loop: written/s in the window)", "propose to written p50/p99 (ms)",
           "reserve p50/p99 (ms)", "intent p50/p99 (ms)", "waiting on Lock:advisory (mean)",
           "waits for a pooled connection per action (mean ms)", "not sent, requeued", "whole machine busy"],
          [[label, "; ".join(f"{r['in_window'] if r['rate'] else r['per_second']:.1f}" for r in rs),
            "; ".join(p50_p99(r["e2e"]) for r in rs),
            "; ".join(p50_p99(r["phases"]["reserve"]) for r in rs),
            "; ".join(p50_p99(r["phases"]["intent"]) for r in rs),
            "; ".join(f"{r['seen']['waiting on Lock:advisory'] / max(r['seen']['samples'], 1):.1f}" for r in rs),
            "; ".join(f"{r['pool_waits'] / max(r['written'], 1):.2f} ({r['pool_wait_ms'] / max(r['pool_waits'], 1):.0f})"
                      for r in rs),
            "; ".join(str(r["audit"]["not_sent"]) for r in rs),
            "; ".join("-" if r["host"] is None else f"{r['host']:.1f}" for r in rs)]
           for label, rs in results.items()])
    print("## Every run\n")
    summary([r for rs in results.values() for r in rs])
    print(f"Took {(time.time() - began) / 60:.1f} minutes.")
```

Its complete output:

Machine: Apple M1 Pro, 8 cores (6 performance, 2 efficiency), 16 GB, macOS 26.6.2, Python 3.13.15. Postgres 17.12 (Debian 17.12-1.pgdg13+1) in Docker (VM: 8 CPUs, 7.7 GB), max_connections 100, shared_buffers 128MB, synchronous_commit on. Before the runs, with nothing of this harness running, 5.7 of 8 cores were busy (desktop apps, the Docker VM).

A new connection and one query (SCRAM password auth over Docker's published port; db.connect() before the pool): 9.6 / 29 / 34 ms p50 / p95 / p99. A pooled connection and one query (db.connect(): the pool's check, the query, the return): 0.9 / 1.2 / 1.3 ms. One query on an open connection: 0.4 / 0.5 / 0.7 ms.

(after round 1: 2.1 minutes)
(after round 2: 4.1 minutes)
(after round 3: 6.1 minutes)
### Each row, three runs (separated by ;)

| row | actions/s (open loop: written/s in the window) | propose to written p50/p99 (ms) | reserve p50/p99 (ms) | intent p50/p99 (ms) | waiting on Lock:advisory (mean) | waits for a pooled connection per action (mean ms) | not sent, requeued | whole machine busy |
|---|---|---|---|---|---|---|---|---|
| 20 tenants, 16 w, 0 ms | 168.3; 209.8; 218.3 | -; -; - | 16/119; 13/98; 13/78 | 16/119; 13/106; 13/73 | 0.0; 0.0; 0.0 | 0.00 (0); 0.00 (3); 0.00 (0) | 0; 0; 0 | 7.9; 7.9; 7.8 |
| 20 tenants, 64 w, 0 ms | 229.8; 264.9; 234.8 | -; -; - | 58/316; 50/240; 54/318 | 63/334; 54/294; 58/360 | 21.9; 20.8; 21.6 | 0.68 (2); 0.63 (2); 0.67 (2) | 0; 0; 0 | 7.8; 8.0; 7.9 |
| 20 tenants, 16 w, 300 ms | 21.4; 21.9; 22.2 | -; -; - | 19/39; 13/45; 13/26 | 24/44; 14/30; 18/55 | 0.0; 0.0; 0.0 | 0.00 (0); 0.00 (0); 0.00 (0) | 0; 0; 0 | 4.9; 4.9; 4.0 |
| 20 tenants, 64 w, 300 ms | 74.8; 81.9; 82.5 | -; -; - | 19/133; 29/122; 23/70 | 17/109; 14/45; 15/81 | 0.4; 0.8; 0.9 | 0.03 (8); 0.12 (3); 0.08 (2) | 0; 0; 0 | 6.5; 5.6; 6.2 |
| open, 16 w, 0 ms, 30/s | 28.3; 29.0; 29.7 | 498/1053; 466/1023; 298/1067 | 15/88; 14/55; 18/96 | 16/93; 13/67; 19/97 | 0.0; 0.0; 0.0 | 0.00 (0); 0.00 (0); 0.00 (0) | 0; 0; 0 | 4.9; 4.8; 5.6 |
| open, 64 w, 300 ms, 30/s | 28.7; 28.7; 28.6 | 679/1427; 705/1573; 700/1348 | 7/76; 7/197; 8/166 | 7/76; 7/159; 8/172 | 0.0; 0.0; 0.0 | 0.00 (0); 0.00 (0); 0.00 (0) | 0; 0; 0 | 4.9; 5.8; 5.8 |
| 1 tenant, 16 w, 0 ms | 83.5; 72.8; 83.2 | -; -; - | 47/280; 47/279; 50/143 | 55/312; 56/332; 60/159 | 13.5; 13.5; 13.5 | 0.00 (0); 0.00 (0); 0.00 (0) | 0; 0; 0 | 6.3; 6.6; 6.6 |
| 1 tenant, 64 w, 0 ms | 69.7; 77.1; 84.4 | -; -; - | 201/1291; 205/420; 219/497 | 232/622; 241/1427; 243/502 | 60.4; 57.4; 59.9 | 0.01 (1); 0.00 (3); 0.00 (1) | 0; 0; 0 | 6.7; 6.5; 6.3 |

### Every run

| run | workers | tenants | CRM latency | written | actions/s | Postgres CPU | Docker VM | Docker proxy | harness CPU | whole machine (of 8) | connections per action | commits per action | VM ports in TIME_WAIT after | workers' waits for a pooled connection (per action, mean ms) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 20 tenants, 16 w, 0 ms, #1 | 16 | 20 | 0 ms | 2000 | 168.3 | 2.10 | 2.84 | 0.54 | 0.71 | 7.9 | 0.0 | 16.2 | 86 | 0.00, 0.0 |
| 20 tenants, 16 w, 0 ms, #2 | 16 | 20 | 0 ms | 2000 | 209.8 | 1.68 | 2.74 | 0.70 | 0.88 | 7.9 | 0.0 | 16.7 | 225 | 0.00, 3.0 |
| 20 tenants, 16 w, 0 ms, #3 | 16 | 20 | 0 ms | 2000 | 218.3 | 1.68 | 2.83 | 0.70 | 0.90 | 7.8 | 0.0 | 15.6 | 228 | 0.00, 0.0 |
| 20 tenants, 64 w, 0 ms, #1 | 64 | 20 | 0 ms | 2000 | 229.8 | 2.24 | 2.52 | 0.60 | 0.90 | 7.8 | 0.0 | 16.8 | 167 | 0.68, 2.2 |
| 20 tenants, 64 w, 0 ms, #2 | 64 | 20 | 0 ms | 2000 | 264.9 | 2.46 | 2.77 | 0.68 | 1.03 | 8.0 | 0.0 | 15.4 | 225 | 0.63, 1.6 |
| 20 tenants, 64 w, 0 ms, #3 | 64 | 20 | 0 ms | 2000 | 234.8 | 2.34 | 2.58 | 0.62 | 0.93 | 7.9 | 0.0 | 15.7 | 228 | 0.67, 2.0 |
| 20 tenants, 16 w, 300 ms, #1 | 16 | 20 | 300 ms | 150 | 21.4 | 0.24 | 0.61 | 0.12 | 0.11 | 4.9 | 0.0 | 17.8 | 200 | 0.00, 0.0 |
| 20 tenants, 16 w, 300 ms, #2 | 16 | 20 | 300 ms | 150 | 21.9 | 0.24 | 0.61 | 0.12 | 0.11 | 4.9 | 0.0 | 18.0 | 258 | 0.00, 0.0 |
| 20 tenants, 16 w, 300 ms, #3 | 16 | 20 | 300 ms | 150 | 22.2 | 0.23 | 0.56 | 0.12 | 0.11 | 4.0 | 0.0 | 18.1 | 261 | 0.00, 0.0 |
| 20 tenants, 64 w, 300 ms, #1 | 64 | 20 | 300 ms | 400 | 74.8 | 0.95 | 1.44 | 0.28 | 0.33 | 6.5 | 0.0 | 18.2 | 281 | 0.03, 8.0 |
| 20 tenants, 64 w, 300 ms, #2 | 64 | 20 | 300 ms | 400 | 81.9 | 0.95 | 1.52 | 0.31 | 0.34 | 5.6 | 0.0 | 18.1 | 306 | 0.12, 2.9 |
| 20 tenants, 64 w, 300 ms, #3 | 64 | 20 | 300 ms | 400 | 82.5 | 0.78 | 1.50 | 0.30 | 0.34 | 6.2 | 0.0 | 17.9 | 308 | 0.08, 2.3 |
| open, 16 w, 0 ms, 30/s, #1 | 16 | 20 | 0 ms | 450 | 29.4 | 0.35 | 0.84 | 0.18 | 0.18 | 4.9 | 0.0 | 22.8 | 261 | 0.00, 0.0 |
| open, 16 w, 0 ms, 30/s, #2 | 16 | 20 | 0 ms | 450 | 29.8 | 0.37 | 0.85 | 0.18 | 0.19 | 4.8 | 0.0 | 22.7 | 261 | 0.00, 0.0 |
| open, 16 w, 0 ms, 30/s, #3 | 16 | 20 | 0 ms | 450 | 29.9 | 0.50 | 0.96 | 0.21 | 0.19 | 5.6 | 0.0 | 22.6 | 260 | 0.00, 0.0 |
| open, 64 w, 300 ms, 30/s, #1 | 64 | 20 | 300 ms | 450 | 28.8 | 0.46 | 1.03 | 0.22 | 0.20 | 4.9 | 0.0 | 26.3 | 309 | 0.00, 0.0 |
| open, 64 w, 300 ms, 30/s, #2 | 64 | 20 | 300 ms | 450 | 28.8 | 0.55 | 1.10 | 0.23 | 0.21 | 5.8 | 0.0 | 26.1 | 309 | 0.00, 0.0 |
| open, 64 w, 300 ms, 30/s, #3 | 64 | 20 | 300 ms | 450 | 28.8 | 0.55 | 1.06 | 0.21 | 0.20 | 5.8 | 0.0 | 26.2 | 227 | 0.00, 0.0 |
| 1 tenant, 16 w, 0 ms, #1 | 16 | 1 | 0 ms | 1000 | 83.5 | 0.53 | 1.80 | 0.45 | 0.31 | 6.3 | 0.0 | 17.9 | 261 | 0.00, 0.0 |
| 1 tenant, 16 w, 0 ms, #2 | 16 | 1 | 0 ms | 1000 | 72.8 | 0.54 | 1.68 | 0.40 | 0.27 | 6.6 | 0.0 | 16.2 | 228 | 0.00, 0.0 |
| 1 tenant, 16 w, 0 ms, #3 | 16 | 1 | 0 ms | 1000 | 83.2 | 0.50 | 1.79 | 0.44 | 0.31 | 6.6 | 0.0 | 17.9 | 227 | 0.00, 0.0 |
| 1 tenant, 64 w, 0 ms, #1 | 64 | 1 | 0 ms | 1000 | 69.7 | 0.58 | 1.67 | 0.39 | 0.28 | 6.7 | 0.0 | 15.9 | 225 | 0.01, 1.2 |
| 1 tenant, 64 w, 0 ms, #2 | 64 | 1 | 0 ms | 1000 | 77.1 | 0.57 | 1.71 | 0.40 | 0.28 | 6.5 | 0.0 | 17.0 | 228 | 0.00, 2.7 |
| 1 tenant, 64 w, 0 ms, #3 | 64 | 1 | 0 ms | 1000 | 84.4 | 0.57 | 1.92 | 0.46 | 0.33 | 6.3 | 0.0 | 15.6 | 228 | 0.00, 1.0 |

CPU columns are cores busy on average over the run: Postgres is its container (inside the Docker VM).

| run | propose | claim | reserve | re-read | intent | CRM call | outcome | release |
|---|---|---|---|---|---|---|---|---|
| 20 tenants, 16 w, 0 ms, #1 | - / - / - | 14 / 46 / 81 | 16 / 61 / 119 | 0.0 / 0.1 / 0.2 | 16 / 64 / 119 | 0.0 / 0.1 / 0.2 | 10 / 37 / 87 | 12 / 53 / 100 |
| 20 tenants, 16 w, 0 ms, #2 | - / - / - | 7.7 / 27 / 60 | 13 / 52 / 98 | 0.0 / 0.1 / 0.2 | 13 / 57 / 106 | 0.0 / 0.1 / 0.2 | 8.5 / 38 / 76 | 10 / 42 / 94 |
| 20 tenants, 16 w, 0 ms, #3 | - / - / - | 7.9 / 26 / 47 | 13 / 50 / 78 | 0.0 / 0.1 / 0.2 | 13 / 49 / 73 | 0.0 / 0.1 / 0.2 | 8.5 / 28 / 53 | 10 / 37 / 65 |
| 20 tenants, 64 w, 0 ms, #1 | - / - / - | 19 / 68 / 103 | 58 / 213 / 316 | 0.0 / 0.1 / 0.2 | 63 / 219 / 334 | 0.0 / 0.1 / 0.3 | 21 / 76 / 116 | 47 / 169 / 278 |
| 20 tenants, 64 w, 0 ms, #2 | - / - / - | 16 / 48 / 74 | 50 / 153 / 240 | 0.0 / 0.1 / 0.2 | 54 / 168 / 294 | 0.0 / 0.1 / 0.2 | 18 / 61 / 109 | 41 / 138 / 234 |
| 20 tenants, 64 w, 0 ms, #3 | - / - / - | 17 / 82 / 169 | 54 / 197 / 318 | 0.0 / 0.1 / 0.2 | 58 / 226 / 360 | 0.0 / 0.1 / 0.3 | 19 / 82 / 133 | 43 / 163 / 354 |
| 20 tenants, 16 w, 300 ms, #1 | - / - / - | 12 / 20 / 23 | 19 / 37 / 39 | 305 / 310 / 312 | 24 / 42 / 44 | 306 / 319 / 323 | 18 / 29 / 39 | 14 / 31 / 35 |
| 20 tenants, 16 w, 300 ms, #2 | - / - / - | 10 / 26 / 30 | 13 / 37 / 45 | 304 / 310 / 314 | 14 / 26 / 30 | 306 / 310 / 312 | 13 / 26 / 29 | 13 / 24 / 28 |
| 20 tenants, 16 w, 300 ms, #3 | - / - / - | 9.1 / 19 / 22 | 13 / 25 / 26 | 304 / 310 / 310 | 18 / 52 / 55 | 306 / 312 / 314 | 10 / 15 / 18 | 11 / 15 / 18 |
| 20 tenants, 64 w, 300 ms, #1 | - / - / - | 11 / 92 / 108 | 19 / 113 / 133 | 304 / 310 / 310 | 17 / 88 / 109 | 303 / 310 / 315 | 10 / 96 / 121 | 16 / 129 / 162 |
| 20 tenants, 64 w, 300 ms, #2 | - / - / - | 18 / 61 / 83 | 29 / 112 / 122 | 303 / 310 / 311 | 14 / 40 / 45 | 303 / 309 / 311 | 10 / 57 / 66 | 14 / 63 / 126 |
| 20 tenants, 64 w, 300 ms, #3 | - / - / - | 13 / 55 / 62 | 23 / 57 / 70 | 302 / 306 / 312 | 15 / 72 / 81 | 302 / 306 / 312 | 14 / 29 / 35 | 16 / 50 / 83 |
| open, 16 w, 0 ms, 30/s, #1 | 6.9 / 33 / 54 | 10 / 31 / 44 | 15 / 50 / 88 | 0.0 / 0.2 / 0.7 | 16 / 50 / 93 | 0.0 / 0.1 / 0.2 | 9.4 / 29 / 56 | 11 / 41 / 54 |
| open, 16 w, 0 ms, 30/s, #2 | 6.9 / 37 / 63 | 9.4 / 25 / 34 | 14 / 43 / 55 | 0.0 / 0.2 / 0.6 | 13 / 52 / 67 | 0.0 / 0.1 / 0.3 | 8.5 / 49 / 73 | 10 / 45 / 83 |
| open, 16 w, 0 ms, 30/s, #3 | 6.0 / 51 / 71 | 12 / 41 / 62 | 18 / 79 / 96 | 0.0 / 0.2 / 1.1 | 19 / 78 / 97 | 0.0 / 0.2 / 0.3 | 11 / 43 / 55 | 12 / 59 / 75 |
| open, 64 w, 300 ms, 30/s, #1 | 5.3 / 41 / 71 | 4.8 / 29 / 50 | 6.7 / 53 / 76 | 305 / 310 / 310 | 7.4 / 57 / 76 | 305 / 310 / 315 | 4.9 / 30 / 54 | 4.9 / 39 / 65 |
| open, 64 w, 300 ms, 30/s, #2 | 5.7 / 77 / 123 | 5.0 / 67 / 103 | 6.9 / 163 / 197 | 305 / 310 / 314 | 7.4 / 96 / 159 | 305 / 310 / 313 | 5.1 / 53 / 99 | 5.2 / 67 / 182 |
| open, 64 w, 300 ms, 30/s, #3 | 5.5 / 85 / 137 | 5.6 / 69 / 108 | 8.4 / 86 / 166 | 302 / 305 / 306 | 7.7 / 109 / 172 | 302 / 305 / 306 | 5.4 / 61 / 123 | 5.8 / 68 / 128 |
| 1 tenant, 16 w, 0 ms, #1 | - / - / - | 3.4 / 9.6 / 20 | 47 / 103 / 280 | 0.0 / 0.1 / 0.1 | 55 / 106 / 312 | 0.0 / 0.1 / 0.1 | 3.3 / 7.5 / 22 | 49 / 97 / 258 |
| 1 tenant, 16 w, 0 ms, #2 | - / - / - | 3.5 / 15 / 25 | 47 / 170 / 279 | 0.0 / 0.1 / 0.1 | 56 / 196 / 332 | 0.0 / 0.1 / 0.1 | 3.3 / 13 / 28 | 50 / 233 / 315 |
| 1 tenant, 16 w, 0 ms, #3 | - / - / - | 3.5 / 10.0 / 35 | 50 / 110 / 143 | 0.0 / 0.1 / 0.1 | 60 / 99 / 159 | 0.0 / 0.1 / 0.1 | 3.5 / 6.9 / 17 | 51 / 85 / 296 |
| 1 tenant, 64 w, 0 ms, #1 | - / - / - | 3.5 / 53 / 65 | 201 / 1108 / 1291 | 0.0 / 0.1 / 0.3 | 232 / 467 / 622 | 0.0 / 0.1 / 0.2 | 3.3 / 10 / 24 | 208 / 1218 / 1350 |
| 1 tenant, 64 w, 0 ms, #2 | - / - / - | 3.5 / 34 / 47 | 205 / 331 / 420 | 0.0 / 0.1 / 0.1 | 241 / 684 / 1427 | 0.0 / 0.1 / 0.2 | 3.4 / 18 / 34 | 212 / 791 / 1341 |
| 1 tenant, 64 w, 0 ms, #3 | - / - / - | 3.6 / 20 / 28 | 219 / 422 / 497 | 0.0 / 0.1 / 0.1 | 243 / 381 / 502 | 0.0 / 0.1 / 0.1 | 3.4 / 5.6 / 11 | 218 / 340 / 353 |

Mean connections in each state, sampled every 0.1 s (pg_stat_activity), and the most at once:

| run | max connections | active | idle | idle in transaction | waiting on Client:ClientRead | waiting on IO:DataFileExtend | waiting on IO:WalSync | waiting on IO:WalWrite | waiting on IPC:ProcarrayGroupUpdate | waiting on IPC:XactGroupUpdate | waiting on LWLock:BufferContent | waiting on LWLock:LockManager | waiting on LWLock:ProcArray | waiting on LWLock:WALInsert | waiting on LWLock:WALWrite | waiting on LWLock:XactSLRU | waiting on LWLock:XidGen | waiting on Lock:advisory | waiting on Lock:transactionid |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 20 tenants, 16 w, 0 ms, #1 | 42 | 1.6 | 29.1 | 9.3 | 0.3 | 0.0 | 0.7 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.8 | 0.0 | 0.0 | 0.0 | 0.0 |
| 20 tenants, 16 w, 0 ms, #2 | 42 | 1.2 | 29.3 | 9.4 | 0.2 | 0.0 | 0.7 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.8 | 0.0 | 0.0 | 0.0 | 0.0 |
| 20 tenants, 16 w, 0 ms, #3 | 42 | 1.1 | 29.5 | 9.5 | 0.2 | 0.0 | 0.6 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.8 | 0.0 | 0.0 | 0.0 | 0.0 |
| 20 tenants, 64 w, 0 ms, #1 | 90 | 1.7 | 37.1 | 23.6 | 0.7 | 0.0 | 0.8 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.1 | 3.1 | 0.0 | 0.0 | 21.9 | 0.0 |
| 20 tenants, 64 w, 0 ms, #2 | 90 | 1.8 | 37.8 | 23.9 | 0.6 | 0.0 | 0.8 | 0.0 | 0.0 | 0.0 | 0.2 | 0.0 | 0.0 | 0.1 | 3.1 | 0.0 | 0.0 | 20.8 | 0.0 |
| 20 tenants, 64 w, 0 ms, #3 | 90 | 2.3 | 35.4 | 25.0 | 0.8 | 0.0 | 0.7 | 0.0 | 0.0 | 0.0 | 0.0 | 0.1 | 0.0 | 0.1 | 2.8 | 0.0 | 0.1 | 21.6 | 0.0 |
| 20 tenants, 16 w, 300 ms, #1 | 42 | 0.1 | 39.9 | 1.4 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| 20 tenants, 16 w, 300 ms, #2 | 42 | 0.2 | 40.1 | 0.8 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| 20 tenants, 16 w, 300 ms, #3 | 42 | 0.1 | 40.8 | 0.4 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| 20 tenants, 64 w, 300 ms, #1 | 90 | 0.4 | 80.6 | 5.9 | 0.2 | 0.0 | 0.3 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.6 | 0.0 | 0.0 | 0.4 | 0.0 |
| 20 tenants, 64 w, 300 ms, #2 | 90 | 0.3 | 81.5 | 4.4 | 0.2 | 0.0 | 0.2 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 1.1 | 0.0 | 0.0 | 0.8 | 0.0 |
| 20 tenants, 64 w, 300 ms, #3 | 90 | 0.5 | 81.2 | 4.3 | 0.1 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.2 | 0.0 | 0.0 | 0.9 | 0.0 |
| open, 16 w, 0 ms, 30/s, #1 | 42 | 0.3 | 39.7 | 1.4 | 0.0 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 |
| open, 16 w, 0 ms, 30/s, #2 | 42 | 0.2 | 39.8 | 1.4 | 0.0 | 0.0 | 0.2 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.2 | 0.0 | 0.0 | 0.0 | 0.0 |
| open, 16 w, 0 ms, 30/s, #3 | 42 | 0.3 | 39.5 | 1.7 | 0.1 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 |
| open, 64 w, 300 ms, 30/s, #1 | 90 | 0.3 | 87.8 | 1.3 | 0.1 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 |
| open, 64 w, 300 ms, 30/s, #2 | 90 | 0.5 | 86.2 | 2.0 | 0.1 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 |
| open, 64 w, 300 ms, 30/s, #3 | 90 | 0.2 | 87.2 | 1.7 | 0.1 | 0.0 | 0.2 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 |
| 1 tenant, 16 w, 0 ms, #1 | 42 | 0.3 | 26.4 | 1.1 | 0.1 | 0.0 | 0.2 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 13.5 | 0.0 |
| 1 tenant, 16 w, 0 ms, #2 | 42 | 0.3 | 26.6 | 1.2 | 0.1 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 13.5 | 0.0 |
| 1 tenant, 16 w, 0 ms, #3 | 42 | 0.3 | 26.7 | 1.1 | 0.1 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 13.5 | 0.0 |
| 1 tenant, 64 w, 0 ms, #1 | 90 | 0.4 | 27.3 | 1.1 | 0.1 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 60.4 | 0.0 |
| 1 tenant, 64 w, 0 ms, #2 | 90 | 0.3 | 29.6 | 1.1 | 0.1 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 57.4 | 0.0 |
| 1 tenant, 64 w, 0 ms, #3 | 90 | 0.3 | 27.8 | 1.1 | 0.1 | 0.0 | 0.1 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 59.9 | 0.0 |

Took 6.1 minutes.
