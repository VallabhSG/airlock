"""Load numbers for Airlock's write path. docs/LOAD.md is this script's output, with the reading of it.

    uv run python -m scripts.load                      # every section, in the order of docs/LOAD.md
    uv run python -m scripts.load --only depth         # one section (see SECTIONS); repeat --only for more

It makes a throwaway database (airlock_load_<pid>) on the server DATABASE_URL names (the compose Postgres by default),
migrates it and drops it at the end, so the dev database's data is never touched. The CRM is FakeCrm with an
artificial latency: nothing leaves the machine but the connections to Postgres.

Airlock's code runs as it is, with its connection pool (ADR 0003). The harness only wraps functions to time them and
turns approvals off (every live action starts `approved`, as a low-risk one does). Workers run worker.main()'s loop
(run_once, then POLL_SECONDS of sleep when nothing was due) as threads spread over up to 8 processes, so that one
Python process (one GIL) does not measure the harness instead of Airlock. Each process has a pool of AIRLOCK_POOL_SIZE =
its threads + 2 (the reconciler's nested reservation, and a connection still being reset), as an operator would size
one per process, opened in full before the run starts, as a long-running process's pool has grown. The reaper runs its
main() loop in this process; the reconciler runs its loop only in the failure runs, inside their single worker process,
because it must read back the same in-memory FakeCrm the workers wrote to.

Every connection into the container takes one of the Docker VM's 10,536 ephemeral ports for the 60 s of TIME_WAIT
after it closes, so before each run the harness waits until fewer than PORTS_FREE_BELOW are held (docs/LOAD.md,
"Connection churn"). It reads that count with a throwaway container from the local postgres:17 image.

Every wait is bounded: a connect (PGCONNECT_TIMEOUT), a wait for a pooled connection (AIRLOCK_POOL_WAIT), each join
and queue read (TimeoutError or queue.Empty), the wait for ports (PORTS_WAIT_MAX). A run that hangs fails loudly, and
its processes and threads are daemons, so nothing is left behind; the throwaway database is dropped WITH (FORCE).
"""

import argparse
import ctypes
import itertools
import math
import multiprocessing as mp
import os
import platform
import random
import re
import resource
import subprocess
import threading
import time
from collections import Counter
from contextlib import contextmanager

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from airlock import actions, budget, db, reaper, reconciler, worker
from airlock.actions import Evidence, Proposal
from airlock.crm import ADAPTERS, CrmError, CrmRecord, FakeCrm
from airlock.migrate import migrate

PROCESSES = 8  # worker processes at most: one per core of the machine in docs/LOAD.md
PROPOSERS = 8  # threads proposing in this process
RETRY_AFTER = 1.0  # what a LoadCrm 429 asks for: FakeCrm's own value (HubSpot's adapter uses 10 s when none is given)
TAIL = 60.0  # seconds an open-loop run waits after its last arrival for the work left
PORTS_FREE_BELOW = 2500  # a run starts once fewer of the Docker VM's ports than this are held in TIME_WAIT
PORTS_WAIT_MAX = 150.0  # seconds; past this the run starts anyway (and may fail to connect, loudly)
JOIN_MAX = 120.0  # seconds any process, thread or queue read may take once it has been told to stop
TABLES = "audit_log, attempts, approvals, budget_reservations, budget_ledger, actions"
WAITING = ("approved", "claimed", "unknown")  # not finished (pending_approval never occurs: approvals are off)
EVIDENCE = Evidence(source="email:load", quote="Load test.")
PHASES = ["claim", "reserve", "re-read", "intent", "CRM call", "outcome", "release"]  # phases(), in order


# --- Arithmetic (tests/unit/test_load_arithmetic.py) ---

def percentile(values, p):
    """Nearest rank: the smallest value with at least p% of the values at or below it. None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(1, math.ceil(p / 100 * len(ordered))) - 1]


def spread(values) -> str:
    """'p50 / p95 / p99' of values in ms."""
    def ms(v):
        return "-" if v is None else f"{v:.1f}" if v < 10 else f"{v:.0f}"
    return " / ".join(ms(percentile(values, p)) for p in (50, 95, 99))


def throughput(finished: list[float], start: float) -> float:
    """Actions a second: how many finished, over the time from the start to the last of them."""
    return len(finished) / (max(finished) - start) if finished and max(finished) > start else 0.0


def double_writes(applied: list[Counter]) -> int:
    """Keys applied more than once, counted over every worker process's CRM together: each process has its own
    FakeCrm, so a write repeated by another process shows only in the sum."""
    return sum(n > 1 for n in sum(applied, Counter()).values())


def phases(marks: dict) -> dict:
    """How long each phase of one worker run took, in ms, from the marks it left (perf_counter seconds). A note is not
    re-read (U9), so its intent starts at its reservation. A phase whose end was not reached is left out."""
    intent_from = "reread" if "reread" in marks else "reserved"
    spans = {"claim": ("start", "claimed"), "reserve": ("claimed", "reserved"), "re-read": ("reserved", "reread"),
             "intent": (intent_from, "sending"), "CRM call": ("sending", "sent"), "outcome": ("sent", "releasing"),
             "release": ("releasing", "released")}
    return {name: 1000 * (marks[b] - marks[a]) for name, (a, b) in spans.items() if a in marks and b in marks}


# --- Timing marks: the harness wraps Airlock's functions; it changes none ---

_local = threading.local()


def mark(name: str) -> None:
    marks = getattr(_local, "marks", None)
    if marks is not None:  # only a worker loop's thread keeps marks
        marks[name] = time.perf_counter()


def timed(fn, *, before=None, after=None):
    def wrapper(*args, **kwargs):
        if before:
            mark(before)
        try:
            return fn(*args, **kwargs)
        finally:
            if after:
                mark(after)
    return wrapper


def instrument() -> None:
    """Once per process. Marks: claimed (steps 4-8 start), reserved, reread, sending/sent (LoadCrm.write), releasing,
    released. And approvals off: a live action starts `approved` whatever its risk tier."""
    worker.process_claimed = timed(worker.process_claimed, before="claimed")
    budget.reserve = timed(budget.reserve, after="reserved")
    worker.reread = timed(worker.reread, after="reread")
    budget.release = timed(budget.release, before="releasing", after="released")
    actions.first_state = lambda mode, tier: "simulated" if mode == "dry_run" else "approved"


class LoadCrm(FakeCrm):
    """FakeCrm with a latency on every call, uniform in `latency` (low, high) seconds; any record id, made at version 1
    on first use; and faults drawn per call: a share `rate_limits` answers 429, and a share `timeouts` times out after
    the adapter's 1 s timeout, half of them before the CRM got the call and half (a write) after it applied it."""

    def __init__(self, latency=(0.0, 0.0), timeouts=0.0, rate_limits=0.0):
        super().__init__(timeout=1.0, settle_delay=2.0)
        self.latency, self.timeouts, self.rate_limits = latency, timeouts, rate_limits
        self._call = threading.local()

    def _get(self, record):  # FakeCrm calls it with its lock held
        return self._records.setdefault(record, CrmRecord(record, 1, {"close_date": "2027-01-31"}))

    def _arrive(self, method, key, reservation):
        super()._arrive(method, key, reservation)
        draw = random.random()
        if draw < self.rate_limits:
            raise CrmError("retryable", status=429, retry_after=RETRY_AFTER)  # refused before applying
        if draw < self.rate_limits + self.timeouts / 2:
            time.sleep(self.timeout)
            raise CrmError("unknown")  # timed out; the call never reached the CRM
        self._call.timed_out = draw < self.rate_limits + self.timeouts  # FakeCrm applies a write, then times out

    def _wait(self):
        if self._call.timed_out:
            time.sleep(self.timeout)
            return True
        time.sleep(random.uniform(*self.latency))
        return False

    def write(self, *args):
        mark("sending")
        try:
            return super().write(*args)
        finally:
            mark("sent")


# --- Worker processes ---

def cpu_seconds() -> float:
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return usage.ru_utime + usage.ru_stime


def work_loop(stop, runs: list, errors: list) -> None:
    """worker.main()'s loop, timed: run_once, and sleep POLL_SECONDS when nothing was due."""
    while not stop.is_set():
        _local.marks = {"start": time.perf_counter()}
        try:
            claimed = worker.run_once()
        except Exception as e:  # worker.main() logs it and sleeps; here it is counted (there should be none)
            errors.append(repr(e))
            claimed = None
        if claimed is None:
            stop.wait(worker.POLL_SECONDS)
        else:
            runs.append(phases(_local.marks))


def poll(run_once, every: float, stop, errors: list) -> None:
    """reaper.main()'s and reconciler.main()'s loop: run, then sleep `every` seconds."""
    while not stop.is_set():
        try:
            run_once()
        except Exception as e:
            errors.append(repr(e))
        stop.wait(every)


def work_process(config: dict, threads: int, out, go, stop) -> None:
    """One worker process: `threads` worker loops, and the reconciler's if asked, from `go` until `stop`. Each tenant
    has its own LoadCrm. Puts "ready" on `out`, then what it measured, with its pool's counters."""
    os.environ["DATABASE_URL"] = config["url"]
    os.environ["AIRLOCK_POOL_SIZE"] = str(threads + 2)
    instrument()
    crms = [LoadCrm(config["latency"], config["timeouts"], config["rate_limits"]) for _ in config["tenants"]]
    ADAPTERS.update({(tenant, "fake"): crm for tenant, crm in zip(config["tenants"], crms)})
    runs, errors = [], []
    loops = [threading.Thread(target=work_loop, args=(stop, runs, errors), daemon=True) for _ in range(threads)]
    if config["reconcile"]:
        loops.append(threading.Thread(target=poll, args=(reconciler.run_once, reconciler.POLL_SECONDS, stop, errors),
                                      daemon=True))
    pool = db.pool()  # grown to its size, as a long-running process's pool is: setup, not measured
    pool.resize(pool.max_size, pool.max_size)
    pool.wait()
    out.put("ready")
    go.wait()
    db.pool().pop_stats()
    cpu = cpu_seconds()
    for loop in loops:
        loop.start()
    stop.wait()
    join(loops)
    # Every action writes a record of its own (or a note with its own marker), so a key applied twice is a double write.
    applied = Counter(change["note"]["marker"] if "note" in change else record
                      for crm in crms for record, change, _ in crm.applied)
    out.put({"runs": runs, "errors": errors, "cpu": cpu_seconds() - cpu, "applied": applied,
             "pool": db.pool().pop_stats()})


# --- One run ---

def proposal(i: int, tenants: list[str], kind: str, records: int | None) -> Proposal:
    """Proposal i: the tenants in turn; record r<i>, its own, or with `records` one of that many. An update read
    version 1, which holds as each record is written once; a note reads nothing."""
    common = dict(tenant_id=tenants[i % len(tenants)], idempotency_key=f"load-{i}", schema_version=1,
                  record_id=f"r{i if records is None else i % records}", evidence=EVIDENCE)
    if kind == "note":
        return Proposal(kind="create_note", payload={"body": "Load test note."}, **common)
    return Proposal(kind="update_close_date", payload={"close_date": "2027-02-15"}, read_version=1, **common)


def arrive(n: int, rate: float | None, make) -> tuple[dict, list]:
    """Propose n actions through actions.propose from PROPOSERS threads. With `rate`, open loop: proposal i is due at
    start + i / rate whatever the system is doing, and latency is counted from then, so a late proposer cannot hide a
    slow system. Without, as fast as the threads go. Returns ({action id: when it was due}, [ms per propose])."""
    start, counter, due, took = time.time(), itertools.count(), {}, []

    def propose():
        while (i := next(counter)) < n:
            at = start + i / rate if rate else time.time()
            time.sleep(max(0.0, at - time.time()))
            began = time.perf_counter()
            row, _ = actions.propose(make(i))
            took.append(1000 * (time.perf_counter() - began))
            due[str(row["id"])] = at

    threads = [threading.Thread(target=propose, daemon=True) for _ in range(PROPOSERS)]
    for t in threads:
        t.start()
    join(threads, (n / rate if rate else 0) + JOIN_MAX)
    return due, took


ACTIVITY = """
    SELECT CASE WHEN state = 'active' AND wait_event_type IS NOT NULL
                THEN 'waiting on ' || wait_event_type || ':' || wait_event
                ELSE coalesce(state, 'connecting') END AS what, count(*) AS n
      FROM pg_stat_activity
     WHERE datname = current_database() AND backend_type = 'client backend' AND pid <> pg_backend_pid()
     GROUP BY 1"""


def sample(url: str, stop: threading.Event, seen: Counter) -> None:
    """Every 0.1 s until `stop`: how many of the database's other connections are in each state (pg_stat_activity):
    active on CPU, waiting on a lock or I/O, idle in a transaction (the client's turn), or idle."""
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        while not stop.wait(0.1):
            rows = conn.execute(ACTIVITY).fetchall()
            seen["samples"] += 1
            seen["max connections"] = max(seen["max connections"], sum(r["n"] for r in rows))
            for r in rows:
                seen[r["what"]] += r["n"]


def server(conn) -> dict:
    """Postgres's CPU seconds (its container's cgroup), and the database's sessions and commits so far."""
    stats = conn.execute("SELECT sessions, xact_commit FROM pg_stat_database WHERE datname = current_database()"
                         ).fetchone()
    cpu = conn.execute("SELECT pg_read_file('/sys/fs/cgroup/cpu.stat') AS s").fetchone()["s"]
    return stats | {"cpu": int(cpu.split()[1]) / 1e6}  # first line: usage_usec N


def host_ticks() -> list[int] | None:
    """The whole machine's CPU ticks so far, [user, system, idle, nice] (macOS host_statistics), or None elsewhere.
    Docker's VM and its network proxy, the harness, and everything else running on the laptop are in it."""
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.dylib")
        ticks, count = (ctypes.c_uint * 4)(), ctypes.c_uint(4)
        return list(ticks) if libc.host_statistics(libc.mach_host_self(), 3, ticks, ctypes.byref(count)) == 0 else None
    except OSError:
        return None


def busy_cores(before, after) -> float | None:
    """Cores busy on average between two host_ticks() readings."""
    if not before or not after:
        return None
    spent = [b - a for a, b in zip(before, after)]
    return (1 - spent[2] / sum(spent)) * os.cpu_count()


DOCKER = {"Docker VM": "Virtualization.VirtualMachine", "Docker proxy": "com.docker.backend"}


def ps_seconds(t: str) -> float:
    """ps's cumulative CPU time, [[dd-]hh:]mm:ss.cc, in seconds."""
    days, _, clock = t.rpartition("-")
    return int(days or 0) * 86400 + sum(float(part) * 60 ** i for i, part in enumerate(reversed(clock.split(":"))))


def docker_cpu() -> dict:
    """CPU seconds so far of Docker Desktop's processes on the Mac: the VM Postgres runs in (its whole Linux, so more
    than the container) and the backend that forwards the published port into it, which every query crosses."""
    out = subprocess.run(["ps", "-A", "-o", "time=,comm="], capture_output=True, text=True).stdout
    found = dict.fromkeys(DOCKER, 0.0)
    for line in out.splitlines():
        t, _, comm = line.strip().partition(" ")
        for name, part in DOCKER.items():
            if part in comm:
                found[name] += ps_seconds(t)
    return found


def docker_vm_ports() -> tuple[int, str] | None:
    """(connections in TIME_WAIT, ephemeral port range) inside Docker Desktop's VM, where its port forwarder opens a
    connection into the container for every one we open. Read by a throwaway container on the VM's network from the
    local postgres:17 image (nothing is pulled). None if that fails."""
    try:
        out = subprocess.run(["docker", "run", "--rm", "--pull=never", "--net=host", "postgres:17", "sh", "-c",
                              "cat /proc/net/sockstat /proc/sys/net/ipv4/ip_local_port_range"],
                             capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    held = re.search(r"\btw (\d+)", out)
    return (int(held.group(1)), "-".join(out.split()[-2:])) if held else None


def wait_for_ports() -> None:
    """Wait, PORTS_WAIT_MAX at most, until fewer than PORTS_FREE_BELOW of the VM's ports are held in TIME_WAIT, so a
    run has room to connect."""
    give_up = time.time() + PORTS_WAIT_MAX
    while time.time() < give_up and (vm := docker_vm_ports()) and vm[0] >= PORTS_FREE_BELOW:
        time.sleep(5)


def join(workers: list, timeout: float = JOIN_MAX) -> None:
    """Join threads or processes, all within `timeout`. One still running then is killed if it is a process, and
    raises TimeoutError either way: a hung wait fails the run instead of stalling the set."""
    give_up = time.time() + timeout
    for w in workers:
        w.join(max(0.0, give_up - time.time()))
        if w.is_alive():
            if isinstance(w, mp.process.BaseProcess):
                w.kill()
            raise TimeoutError(f"{w.name} still running {timeout:.0f} s after it was told to stop")


def clock_offset(conn) -> float:
    """The database's clock minus this machine's, in seconds."""
    before = time.time()
    t = conn.execute("SELECT extract(epoch FROM clock_timestamp()) AS t").fetchone()["t"]
    return float(t) - (before + time.time()) / 2


def run(url: str, label: str, *, workers: int, tenants: int = 20, kind: str = "update", records: int | None = None,
        backlog: int = 0, rate: float = 0.0, seconds: float = 30.0, latency=(0.0, 0.0),
        timeouts: float = 0.0, rate_limits: float = 0.0, reconcile: bool = False) -> dict:
    """One run on emptied tables. Closed loop with `backlog`: the actions are proposed first, then the workers drain
    them, for `seconds` at most. Open loop with `rate`: proposals arrive at `rate` a second for `seconds`, whatever
    the system does, then the workers get TAIL seconds at most to finish what is left. Every tenant gets a budget
    too large to run out: the ledger is still locked and read on every reservation."""
    wait_for_ports()
    names = [f"tenant-{i}" for i in range(tenants)]
    with db.connect() as conn:
        conn.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
    for tenant in names:
        budget.set_budget(tenant, "fake", "load", call_limit=2_000_000_000, window_seconds=3600)

    def make(i):
        return proposal(i, names, kind, records)

    due, took = {}, []
    if backlog:  # setup, not measured
        arrive(backlog, None, make)
    processes = 1 if reconcile else min(workers, PROCESSES)  # the reconciler must see the workers' FakeCrm
    config = dict(url=url, tenants=names, latency=latency, timeouts=timeouts, rate_limits=rate_limits,
                  reconcile=reconcile)
    ctx = mp.get_context("spawn")
    out, go, stop = ctx.Queue(), ctx.Event(), ctx.Event()
    procs = [ctx.Process(target=work_process, daemon=True,
                         args=(config, workers // processes + (i < workers % processes), out, go, stop))
             for i in range(processes)]
    for p in procs:
        p.start()
    for _ in procs:
        out.get(timeout=JOIN_MAX)  # ready

    done, seen, errors = threading.Event(), Counter(), []
    helpers = [threading.Thread(target=sample, args=(url, done, seen), daemon=True),
               threading.Thread(target=poll, args=(reaper.run_once, reaper.POLL_SECONDS, done, errors), daemon=True)]
    with db.connect() as conn:
        before, offset = server(conn), clock_offset(conn)
    cpu, ticks, docker, start = cpu_seconds(), host_ticks(), docker_cpu(), time.time()
    for h in helpers:
        h.start()
    go.set()
    if rate:
        due, took = arrive(int(rate * seconds), rate, make)
    until = time.time() + (TAIL if rate else seconds)
    with db.connect() as conn:
        while time.time() < until and conn.execute("SELECT count(*) AS n FROM actions WHERE state = ANY(%s)",
                                                   (list(WAITING),)).fetchone()["n"]:
            time.sleep(0.25)
    stop.set()
    results = [out.get(timeout=JOIN_MAX) for _ in procs]
    join(procs)
    done.set()
    join(helpers)
    cpu = cpu_seconds() - cpu + sum(r["cpu"] for r in results)
    host, docker = busy_cores(ticks, host_ticks()), {k: v - docker[k] for k, v in docker_cpu().items()}
    elapsed = time.time() - start
    time.sleep(1.0)  # backends report their counters at most once a second
    with db.connect() as conn:
        after = server(conn)
        rows = conn.execute("SELECT a.id::text AS id, a.state, a.settled_by, extract(epoch FROM t.finished_at) AS at"
                            "  FROM actions a LEFT JOIN attempts t ON t.action_id = a.id AND t.outcome = 'ok'"
                            ).fetchall()
        audit = Counter(r["event"] for r in conn.execute("SELECT event FROM audit_log"))
        in_unknown = [float(r["secs"]) for r in conn.execute(
            "SELECT extract(epoch FROM (SELECT min(l.at) FROM audit_log l WHERE l.action_id = e.action_id"
            "                            AND l.id > e.id AND l.from_state = 'unknown') - e.at) AS secs"
            "  FROM audit_log e WHERE e.to_state = 'unknown'") if r["secs"] is not None]
        overdue = conn.execute("SELECT count(*) AS n FROM actions WHERE state = ANY(%s) AND deadline_at <= now()",
                               (list(WAITING),)).fetchone()["n"]
    vm = docker_vm_ports()
    written = {r["id"]: float(r["at"]) - offset for r in rows if r["state"] == "written"}
    runs = [r for result in results for r in result["runs"]]
    return dict(
        label=label, workers=workers, tenants=tenants, rate=rate, latency=latency,
        written=len(written), per_second=throughput(list(written.values()), start),
        states=Counter(r["state"] for r in rows), reconciled=sum(r["settled_by"] == "reconcile" for r in rows),
        e2e=[1000 * (at - due[i]) for i, at in written.items() if i in due] if rate else [],
        in_window=sum(at <= start + seconds for at in written.values()) / seconds if rate else None,
        propose=took, phases={name: [r[name] for r in runs if name in r] for name in PHASES},
        runs=len(runs), seen=seen, pg_cpu=(after["cpu"] - before["cpu"]) / elapsed, harness_cpu=cpu / elapsed,
        host=host, docker={k: v / elapsed for k, v in docker.items()}, time_wait=vm[0] if vm else None,
        sessions=(after["sessions"] - before["sessions"]) / max(len(written), 1),
        commits=(after["xact_commit"] - before["xact_commit"]) / max(len(written), 1),
        errors=errors + [e for r in results for e in r["errors"]],
        double_writes=double_writes([r["applied"] for r in results]), audit=audit, in_unknown=in_unknown,
        unfinished=sum(r["state"] in WAITING for r in rows), overdue=overdue, elapsed=elapsed,
        pool_waits=sum(r["pool"].get("requests_queued", 0) for r in results),
        pool_wait_ms=sum(r["pool"].get("requests_wait_ms", 0) for r in results),
        pool_timeouts=sum(r["pool"].get("requests_errors", 0) for r in results))


# --- Output ---

def table(headers: list[str], rows: list[list]) -> None:
    print("| " + " | ".join(headers) + " |")
    print("|" + "---|" * len(headers))
    for row in rows:
        print("| " + " | ".join(str(c) for c in row) + " |")
    print()


def latency_label(latency) -> str:
    low, high = latency
    return f"{low * 1000:.0f} ms" if low == high else f"{low * 1000:.0f}-{high * 1000:.0f} ms"


def summary(results: list[dict]) -> None:
    """Throughput, where the time went (pg_stat_activity, mean connections per state), and the cost per action."""
    table(["run", "workers", "tenants", "CRM latency", "written", "actions/s", "Postgres CPU", *DOCKER,
           "harness CPU", f"whole machine (of {os.cpu_count()})", "connections per action", "commits per action",
           "VM ports in TIME_WAIT after", "workers' waits for a pooled connection (per action, mean ms)"],
          [[r["label"], r["workers"], r["tenants"], latency_label(r["latency"]), r["written"],
            f"{r['per_second']:.1f}", f"{r['pg_cpu']:.2f}", *(f"{r['docker'][k]:.2f}" for k in DOCKER),
            f"{r['harness_cpu']:.2f}", "-" if r["host"] is None else f"{r['host']:.1f}", f"{r['sessions']:.1f}",
            f"{r['commits']:.1f}", "-" if r["time_wait"] is None else f"{r['time_wait']:,}",
            f"{r['pool_waits'] / max(r['written'], 1):.2f}, {r['pool_wait_ms'] / max(r['pool_waits'], 1):.1f}"]
           for r in results])
    print("CPU columns are cores busy on average over the run: Postgres is its container (inside the Docker VM).\n")
    table(["run", "propose", *PHASES], [[r["label"], spread(r["propose"]), *(spread(r["phases"][p]) for p in PHASES)]
                                        for r in results])
    print("Mean connections in each state, sampled every 0.1 s (pg_stat_activity), and the most at once:\n")
    keys = sorted({k for r in results for k in r["seen"]} - {"samples", "max connections"})
    table(["run", "max connections", *keys],
          [[r["label"], r["seen"]["max connections"],
            *(f"{r['seen'][k] / max(r['seen']['samples'], 1):.1f}" for k in keys)] for r in results])
    check(results)


def check(results: list[dict]) -> None:
    """Anything that should not happen, said out loud."""
    for r in results:
        problems = {"worker or reaper errors": len(r["errors"]), "double writes": r["double_writes"],
                    "pool timeouts": r["pool_timeouts"],
                    "not finished": r["unfinished"], "waiting past deadline": r["overdue"]}
        problems |= {f"ended {s}": n for s, n in r["states"].items() if s != "written"}
        if any(problems.values()):
            print(f"**{r['label']}:** " + ", ".join(f"{k} {v}" for k, v in problems.items() if v)
                  + (f" (first error: {r['errors'][0]})" if r["errors"] else "") + "\n")


# --- Sections ---

def section_throughput(url: str) -> None:
    print("## Throughput, closed loop (a backlog proposed first, then drained)\n")
    results = []
    for latency, backlogs in ((0.0, {1: 150, 4: 250, 16: 400, 64: 400}), (0.3, {1: 15, 4: 40, 16: 150, 64: 400})):
        for workers, backlog in backlogs.items():
            results.append(run(url, f"{workers} w, {latency * 1000:.0f} ms", workers=workers,
                               latency=(latency, latency), backlog=backlog))
    summary(results)


def section_open(url: str) -> None:
    print("## Open loop (proposals arrive at a fixed rate; latency from when each was due to `written`)\n")
    results = [run(url, f"{w} w, {lat * 1000:.0f} ms, {rate}/s", workers=w, latency=(lat, lat), rate=rate, seconds=15)
               for w, lat, rate in ((16, 0.0, 30), (16, 0.0, 60), (64, 0.3, 30))]
    table(["run", "offered/s", "written/s in the window", "propose to written p50 / p95 / p99 (ms)", "written",
           "left at the end"],
          [[r["label"], r["rate"], f"{r['in_window']:.1f}", spread(r["e2e"]), r["written"], r["unfinished"]]
           for r in results])
    summary(results)


def section_hotspots(url: str) -> None:
    print("## Hot spots (closed loop, CRM latency 0)\n")
    results = [run(url, f"{w} w, {t} tenant{'s' * (t > 1)}", workers=w, tenants=t, backlog=400)
               for w in (16, 64) for t in (1, 20)]
    # One tenant, so "one record" is one record: each tenant has a CRM of its own, where r0 is another record.
    results += [run(url, f"16 w, 1 tenant, notes, {name}", workers=16, tenants=1, kind="note", records=records,
                    backlog=n) for name, records, n in (("one record", 1, 100), ("own records", None, 400))]
    summary(results)


def section_failure(url: str) -> None:
    print("## Failure load (open loop, CRM latency 100-800 ms, reconciler and reaper running)\n")
    base = dict(latency=(0.1, 0.8), seconds=30, reconcile=True)
    results = [run(url, "16 w, 8/s, no faults", workers=16, rate=8, **base),
               run(url, "16 w, 8/s, faults", workers=16, rate=8, timeouts=0.05, rate_limits=0.02, **base),
               run(url, "64 w, 20/s, faults", workers=64, rate=20, timeouts=0.05, rate_limits=0.02, **base),
               run(url, "16 w, 8/s, faults, 1 tenant", workers=16, rate=8, tenants=1, timeouts=0.05,
                   rate_limits=0.02, **base)]
    table(["run", "offered/s", "written/s in the window", "propose to written p50 / p95 / p99 (ms)", "states",
           "settled by the reconciler", "time in unknown p50 / p95 / max (s)", "429 pauses", "no-budget releases",
           "double writes", "not finished", "waiting past deadline"],
          [[r["label"], r["rate"], f"{r['in_window']:.1f}", spread(r["e2e"]),
            ", ".join(f"{s} {n}" for s, n in sorted(r["states"].items())), r["reconciled"],
            " / ".join(f"{v:.1f}" for v in (percentile(r["in_unknown"], 50) or 0, percentile(r["in_unknown"], 95) or 0,
                                              max(r["in_unknown"], default=0))),
            r["audit"]["paused"], r["audit"]["no_budget"], r["double_writes"], r["unfinished"], r["overdue"]]
           for r in results])
    summary(results)


# --- Claim and reaper queries at depth ---

FILL = """
    INSERT INTO actions (tenant_id, crm, key_source, idempotency_key, payload_hash, kind, schema_version, record_id,
                         payload, read_version, risk_tier, mode, state, next_run_at, deadline_at, lease_owner,
                         lease_expires_at, created_at)
    SELECT 'tenant-' || mod(i, 20), 'fake', 'agent', 'fill-' || i, 'fill', 'update_close_date', 1, 'f' || i,
           '{"close_date": "2027-02-15"}', 1, 'medium', 'live', s,
           CASE WHEN i <= %(due)s THEN now() - interval '1 minute'
                WHEN s = 'approved' THEN now() + interval '1 hour' ELSE t END,
           CASE WHEN s IN ('approved', 'pending_approval', 'unknown', 'claimed') THEN now() + interval '1 day'
                ELSE t + interval '1 day' END,
           CASE WHEN s = 'claimed' THEN 'fill' END,
           CASE WHEN s = 'claimed' THEN now() + interval '1 hour' END,
           t
      FROM generate_series(1, %(rows)s) AS i,
           LATERAL (SELECT now() - interval '30 days' * (%(rows)s - i) / %(rows)s) AS created(t),
           LATERAL (SELECT CASE WHEN i <= %(due)s OR mod(i, 1000) < 10 THEN 'approved'
                                WHEN mod(i, 1000) < 20 THEN 'pending_approval' WHEN mod(i, 1000) < 25 THEN 'unknown'
                                WHEN mod(i, 1000) < 26 THEN 'claimed' WHEN mod(i, 1000) < 80 THEN 'failed'
                                ELSE 'written' END) AS state(s)"""


class Recorder:
    """A connection that notes each statement it runs, so the harness can EXPLAIN Airlock's own SQL."""

    def __init__(self, conn, statements: list):
        self.conn, self.statements = conn, statements

    def execute(self, query, params=None):
        self.statements.append((query, params))
        return self.conn.execute(query, params)

    def transaction(self):
        return self.conn.transaction()


def explain(conn, query, params, *settings) -> list[str]:
    """EXPLAIN (ANALYZE, BUFFERS), in a transaction rolled back after: an UPDATE or FOR UPDATE runs, and is undone.
    `settings` (SET LOCAL ...) hold for that transaction only."""
    with conn.transaction(force_rollback=True):
        for setting in settings:
            conn.execute(setting)
        return [r["QUERY PLAN"] for r in conn.execute("EXPLAIN (ANALYZE, BUFFERS) " + query, params)]


def statements_of(module, run_once) -> list:
    """The statements run_once() sends, through a Recorder in place of the module's connect()."""
    statements, original = [], module.connect

    @contextmanager
    def recording():
        with original() as conn:
            yield Recorder(conn, statements)

    module.connect = recording
    try:
        run_once()
    finally:
        module.connect = original
    return statements


DEPTHS = [(10_000, 1_000), (100_000, 1_000), (1_000_000, 1_000), (1_000_000, 10_000), (1_000_000, 100_000)]


def section_depth(url: str) -> None:
    print("## The claim, reaper and reconciler queries at depth\n")
    print("Rows in `actions` (rows, of which due): the due rows are `approved` with `next_run_at` passed; of the rest, "
          "1% approved and backing off, 1% pending approval, 0.5% unknown, 0.1% claimed, 5.4% failed, the others "
          "written, created over 30 days and each keeping its last deadline, as `transitions.move` leaves it. "
          "20 tenants, each row its own record. Each claim is EXPLAINed twice: with `budget_ledger` never analyzed, as in "
          "a new database (no `pg_statistic` rows, `reltuples` -1), and after `ANALYZE budget_ledger`, as autovacuum "
          "does once it has seen about 50 changes to it. Everything after that runs with both tables analyzed. Claim latency is 100 "
          "claims in a row on one open connection: the query, its audit row and the commit, without connecting.\n")
    names = [f"tenant-{i}" for i in range(20)]
    served = [(t, "fake") for t in names]
    rows, plans = [], {}
    for n, due in DEPTHS:
        with db.connect() as conn:
            conn.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
            for t in names:
                budget.set_budget(t, "fake", "load", call_limit=2_000_000_000, window_seconds=3600)
            began = time.perf_counter()
            conn.execute(FILL, {"rows": n, "due": due})
            conn.execute("VACUUM ANALYZE actions")
            fill = time.perf_counter() - began
            claim_sql = []
            worker.claim(Recorder(conn, claim_sql), worker_id="depth", lease_seconds=60, served=served)
            # The ledger as a new database has it, never analyzed: TRUNCATE has reset reltuples to -1, and the column
            # statistics an earlier ANALYZE left (TRUNCATE keeps them) are dropped. Then analyzed, as autovacuum does
            # once it has seen about 50 changes to it.
            conn.execute("DELETE FROM pg_statistic WHERE starelid = 'budget_ledger'::regclass")
            ledger = conn.execute("SELECT reltuples FROM pg_class WHERE oid = 'budget_ledger'::regclass").fetchone()
            unanalyzed = explain(conn, *claim_sql[0])
            conn.execute("ANALYZE budget_ledger")
            settle, reconciler.settle = reconciler.settle, lambda *args: None  # its list query only, no read-backs
            try:
                recon_sql = statements_of(reconciler, lambda: reconciler.run_once(crm=LoadCrm()))
            finally:
                reconciler.settle = settle
            claims = []
            for _ in range(100):
                began = time.perf_counter()
                worker.claim(conn, worker_id="depth", lease_seconds=60, served=served)
                claims.append(1000 * (time.perf_counter() - began))
            reaper_sql = statements_of(reaper, reaper.run_once)
            queries = {"claim": claim_sql[0], "reaper: expired leases": reaper_sql[1],
                       "reaper: deadlines": reaper_sql[3], "reconciler: unknown rows": recon_sql[0]}
            plans[n, due] = {"claim, ledger never analyzed": unanalyzed}
            plans[n, due] |= {name: explain(conn, *q) for name, q in queries.items()}
            # Sorting off, the planner must walk actions_due in next_run_at order and stop at the first row it can
            # lock: what the index that exists could give the claim.
            plans[n, due]["claim, sort off"] = explain(conn, *claim_sql[0], "SET LOCAL enable_sort = off")
        times = {name: next(line for line in plan if line.startswith("Execution Time")).split(": ")[1]
                 for name, plan in plans[n, due].items()}
        never = "" if ledger["reltuples"] < 0 else f" (reltuples {ledger['reltuples']:.0f}: analyzed already)"
        rows.append([f"{n:,}", f"{due:,}", f"{fill:.1f}", times["claim, ledger never analyzed"] + never,
                     how_claim_reads(plans[n, due]["claim, ledger never analyzed"]), times["claim"],
                     how_claim_reads(plans[n, due]["claim"]), spread(claims), times["claim, sort off"],
                     times["reaper: expired leases"], times["reaper: deadlines"], times["reconciler: unknown rows"]])
    table(["rows", "due", "fill + vacuum (s)", "claim, ledger never analyzed (EXPLAIN)", "reads", "claim (EXPLAIN)",
           "reads", "claim p50 / p95 / p99 (ms)", "claim, sorting off (EXPLAIN)", "reaper: expired leases",
           "reaper: deadlines", "reconciler: unknown rows"], rows)
    shown = [(10_000, "claim, ledger never analyzed"), (10_000, "claim")]
    shown += [(100_000, name) for name in ("reaper: expired leases", "reaper: deadlines", "reconciler: unknown rows")]
    for due, name in shown:
        plan = "\n".join(plans[1_000_000, due][name])
        print(f"`{name}`, 1,000,000 rows, {due:,} due:\n\n```\n{plan}\n```\n")


def how_claim_reads(plan: list[str]) -> str:
    """How a claim plan reads `actions a`: the index it walks, or a bitmap; and whether it then sorts every row it
    found by next_run_at instead of stopping at the first."""
    node = next(line for line in plan if " on actions a " in line).split("->")[-1].split(" on actions a")[0].strip()
    how = node.split(" using ")[1] if " using " in node else node.lower()  # "actions_due", or "bitmap heap scan"
    return how + (", then sorts" if any("Sort Key: a.next_run_at" in line for line in plan) else "")


# --- Connection churn ---

def churn_process(url: str, start: float, seconds: float, failed, out) -> None:
    """Open a connection and run one query, as db.connect() did for every transaction before the pool, until `seconds`
    pass or any process sees a connection fail. Puts (connections made, seconds to its first failure or None)."""
    time.sleep(max(0.0, start - time.time()))
    made, first = 0, None
    while time.time() < start + seconds and not failed.is_set():
        try:
            with psycopg.connect(url) as conn:
                conn.execute("SELECT 1")
            made += 1
        except psycopg.OperationalError:
            first = time.time() - start
            failed.set()
    out.put((made, first))


def section_connections(url: str) -> None:
    print("## Connection churn (new connections as fast as 8 processes go, until the first one fails)\n")
    wait_for_ports()
    before = docker_vm_ports()
    ctx = mp.get_context("spawn")
    failed, out, start = ctx.Event(), ctx.Queue(), time.time() + 3  # 3 s to spawn
    procs = [ctx.Process(target=churn_process, args=(url, start, 60, failed, out), daemon=True)
             for _ in range(PROCESSES)]
    for p in procs:
        p.start()
    results = [out.get(timeout=60 + JOIN_MAX) for _ in procs]
    join(procs)
    after = docker_vm_ports()
    made = sum(m for m, _ in results)
    first = min((f for _, f in results if f is not None), default=None)
    took = first or 60
    table(["connections made", "seconds", "per second", "first failure after (s)", "VM ports in TIME_WAIT before",
           "after", "VM ephemeral port range"],
          [[f"{made:,}", f"{took:.1f}", f"{made / took:.0f}", "none" if first is None else f"{first:.1f}",
            f"{before[0]:,}" if before else "-", f"{after[0]:,}" if after else "-", after[1] if after else "-"]])
    wait_for_ports()  # leave the port free for whatever runs next


# --- Machine, database, main ---

def describe(url: str) -> None:
    def sysctl(name):
        try:
            return subprocess.run(["sysctl", "-n", name], capture_output=True, text=True).stdout.strip()
        except OSError:
            return "?"
    with psycopg.connect(url, autocommit=True) as conn:
        def one(sql):
            return conn.execute(sql).fetchone()[0]
        vm_cpus = one(r"SELECT count(*) FROM regexp_matches(pg_read_file('/proc/cpuinfo'), '^processor', 'gm')")
        vm_mem = one(r"SELECT substring(pg_read_file('/proc/meminfo') from 'MemTotal:\s+(\d+)')")
        settings = {s: one(f"SHOW {s}") for s in ("max_connections", "shared_buffers", "synchronous_commit")}
        version = one("SHOW server_version")
    ticks = host_ticks()
    time.sleep(5)
    idle = busy_cores(ticks, host_ticks())
    new, pooled, reused = [], [], []
    for _ in range(50):
        began = time.perf_counter()
        with psycopg.connect(url) as conn:  # what Airlock did for every transaction before the pool
            conn.execute("SELECT 1")
        new.append(1000 * (time.perf_counter() - began))
    for _ in range(500):
        began = time.perf_counter()
        with db.connect() as conn:  # what it does now: borrow (the pool's check), query, give back
            conn.execute("SELECT 1")
        pooled.append(1000 * (time.perf_counter() - began))
    with db.connect() as conn:
        for _ in range(500):
            began = time.perf_counter()
            conn.execute("SELECT 1")
            reused.append(1000 * (time.perf_counter() - began))
    print(f"Machine: {sysctl('machdep.cpu.brand_string')}, {sysctl('hw.ncpu')} cores "
          f"({sysctl('hw.perflevel0.physicalcpu')} performance, {sysctl('hw.perflevel1.physicalcpu')} efficiency), "
          f"{int(sysctl('hw.memsize') or 0) / 2**30:.0f} GB, macOS {platform.mac_ver()[0]}, Python "
          f"{platform.python_version()}. Postgres {version} in Docker (VM: {vm_cpus} CPUs, "
          f"{int(vm_mem) / 2**20:.1f} GB), " + ", ".join(f"{k} {v}" for k, v in settings.items()) + ". "
          + ("" if idle is None else f"Before the runs, with nothing of this harness running, {idle:.1f} of "
                                     f"{os.cpu_count()} cores were busy (desktop apps, the Docker VM).") + "\n")
    print(f"A new connection and one query (SCRAM password auth over Docker's published port; db.connect() before "
          f"the pool): {spread(new)} ms p50 / p95 / p99. A pooled connection and one query (db.connect(): the pool's "
          f"check, the query, the return): {spread(pooled)} ms. One query on an open connection: "
          f"{spread(reused)} ms.\n")


@contextmanager
def throwaway_database():
    """A database of its own on DATABASE_URL's server, migrated; dropped at the end, whatever happens."""
    admin = db.database_url()
    name = f"airlock_load_{os.getpid()}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {name}")
    url = make_conninfo(admin, dbname=name)
    try:
        migrate(url)
        os.environ["DATABASE_URL"] = url
        yield url
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


SECTIONS = {"throughput": section_throughput, "open": section_open, "hotspots": section_hotspots,
            "depth": section_depth, "failure": section_failure, "connections": section_connections}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", choices=list(SECTIONS), action="append", help="run this section (repeatable)")
    args = parser.parse_args()
    os.environ.setdefault("PGCONNECT_TIMEOUT", "10")  # libpq's: a connect that hangs fails; worker processes inherit it
    instrument()
    began = time.time()
    with throwaway_database() as url:
        describe(url)
        for name in args.only or SECTIONS:
            section = time.time()
            SECTIONS[name](url)
            print(f"({name}: {(time.time() - section) / 60:.1f} minutes)\n")
    print(f"Took {(time.time() - began) / 60:.1f} minutes.")


if __name__ == "__main__":
    main()
