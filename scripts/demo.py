"""Airlock's story in seven short scenes, for a walkthrough video: about two minutes on screen.

    docker compose up -d --wait               # the compose Postgres
    uv run python -m scripts.demo             # every scene
    uv run python -m scripts.demo --scene 4   # one scene
    uv run python -m scripts.demo --quiet     # no pauses for the camera: seconds, not minutes (the test runs this)

It makes a throwaway database (airlock_demo_<pid>) on the server DATABASE_URL names, migrates it, and drops it at the
end whatever happens. Each tenant's CRM is a FakeCrm in this process, with its fault switches: no network call, and
nothing touches HubSpot. Every scene runs Airlock's own code in-process, as scripts/load.py does: propose, the approval
queue and its decision, the worker, the reconciler, undo and the budget. A scene prints its guarantee line only once it
has checked, in the database and the CRM, that the guarantee held; otherwise the demo stops with an error. So
tests/integration/test_demo.py fails if the story and the code part ways.

It runs the same every time: fixed records, keys and values, a seeded random (the worker's backoff jitter), and no ids
or times on screen. The only real waits are scene 2's settle wait and scene 6's 429 pause. Colour only on a terminal.
"""

import argparse
import os
import random
import signal
import sys
import threading
import time
from contextlib import contextmanager

import psycopg
from psycopg.conninfo import make_conninfo

from airlock import approvals, budget, reconciler, worker
from airlock.actions import Evidence, Proposal, Refused, propose, undo
from airlock.crm import ADAPTERS, FakeCrm
from airlock.db import connect, database_url
from airlock.migrate import migrate

WIDTH = 90  # no line on screen is wider
OLD = "2027-01-31"  # every deal's close date when its scene starts
EVIDENCE = Evidence(source="email:demo", quote="Legal needs two more weeks, so mid-March.")

# Each scene's last line, printed only once the scene has checked it. The test looks for every one.
HELD = {
    1: "Guarantee 4 held: every state change left its audit row, from proposal to write.",
    2: "Guarantee 1 held: nothing was resent blind; a read-back settled the unknown.",
    3: "Guarantee 2 held: a write goes out only if the record is as the agent read it.",
    4: "Guarantee 2 held: an undo writes only over Airlock's own value, checked just before.",
    5: "Guarantee 1 held: one key makes one action; a unique index decides the race.",
    6: "Guarantee 5 held: no call without a reservation; a 429 paused only its own tenant.",
}

pace = 1.0  # seconds per unit of pause; 0 with --quiet
colour = False


# --- The screen ---

def paint(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if colour else text


def show(text: str = "", pause: float = 0.0) -> None:
    print(text, flush=True)
    time.sleep(pause * pace)


def title(n: int, name: str, sentence: str) -> None:
    show()
    show(paint(f"── {n}/7  {name} ".ljust(WIDTH, "─"), "1;36"), 0.6)
    show(sentence, 1.8)
    show()


def event(who: str, what: str, pause: float = 1.3) -> None:
    show(f"  {paint(who.ljust(11), '1')}{what}", pause)


def tag(state: str) -> str:
    return paint(f"[{state}]", "33")


def held(n: int, ok: bool) -> None:
    if not ok:
        raise SystemExit(paint(f"✗ scene {n} did NOT hold: {HELD[n]}", "1;31"))
    show()
    show(paint(f"  ✓ {HELD[n]}", "1;32"), 3.0)


# --- Airlock, as the agents, the host application and the operator use it ---

def tenant(name: str, records: list[str], limit: int = 100, window: int = 3600) -> FakeCrm:
    """A tenant as an operator sets one up: its own CRM, registered for the worker and reconciler, and a budget."""
    crm = FakeCrm(records={record: {"close_date": OLD} for record in records}, timeout=0.2, settle_delay=0.5)
    ADAPTERS[(name, crm.name)] = crm
    budget.set_budget(name, crm.name, "ops", call_limit=limit, window_seconds=window)
    return crm


def change(tenant: str, crm: FakeCrm, record: str, close_date: str, key: str | None = None) -> Proposal:
    """An agent's proposal to move a deal's close date, from the version it has just read."""
    return Proposal(tenant_id=tenant, idempotency_key=key or f"agent:{record}:{close_date}", kind="update_close_date",
                    schema_version=1, record_id=record, payload={"close_date": close_date},
                    read_version=crm.read(record).version,  # the agent's own read (no reservation: not Airlock's)
                    evidence=EVIDENCE)


def note(tenant: str, record: str) -> Proposal:
    return Proposal(tenant_id=tenant, idempotency_key=f"note:{record}", kind="create_note", schema_version=1,
                    record_id=record, payload={"body": "Asked for the security review."}, evidence=EVIDENCE)


def show_and_approve(tenant: str, action_id) -> dict:
    """As the host application: open the approval queue, which reads the diff's before values from the CRM and marks
    it shown (T3), then the rep approves. Returns the queue's item."""
    [item] = [i for i in approvals.pending(tenant) if i["action_id"] == action_id]
    approvals.decide(action_id, tenant, "approved", "maya", "rep")
    return item


def written_change(tenant: str, crm: FakeCrm, record: str, close_date: str) -> dict:
    """Propose, approve and write a close-date change. Returns the action as proposed."""
    action, _ = propose(change(tenant, crm, record, close_date))
    show_and_approve(tenant, action["id"])
    worker.run_once()
    return action


def row(action_id) -> dict:
    with connect() as conn:
        return conn.execute("SELECT * FROM actions WHERE id = %s", (action_id,)).fetchone()


def states(tenant: str) -> dict[str, int]:
    with connect() as conn:
        return {r["state"]: r["n"] for r in conn.execute(
            "SELECT state, count(*) AS n FROM actions WHERE tenant_id = %s GROUP BY state", (tenant,))}


def writes(crm: FakeCrm) -> int:
    return sum(method == "write" for method, _ in crm.calls)


def close_date(crm: FakeCrm, record: str) -> str:
    return crm.read(record).fields["close_date"]  # as a person sees it in the CRM: not an API call


def diff(item: dict) -> str:
    return ", ".join(f"{field} {d['before']} -> {d['after']}" for field, d in item["diff"].items())


# --- The scenes ---

def happy_path() -> None:
    crm = tenant("acme", ["deal-42"])
    title(1, "The happy path", "An agent proposes a new close date; a rep approves the diff; Airlock writes it.")
    action, _ = propose(change("acme", crm, "deal-42", "2027-03-15"))
    event("agent", "reads deal-42 at v1 and proposes close_date 2027-03-15")
    event("", f'from the email: "{action["evidence_quote"]}"')
    event("airlock", f"risk {action['risk_tier']}: a close date needs a rep  {tag(action['state'])}")
    [item] = approvals.pending("acme")
    event("queue", f"shows maya the diff: {diff(item)}")
    decided = approvals.decide(action["id"], "acme", "approved", "maya", "rep")
    event("rep", f"maya approves  {tag(decided['state'])}")
    worker.run_once()
    now = row(action["id"])["state"]
    event("worker", f"re-reads deal-42 (still v1), records its intent, writes  {tag(now)}")
    event("crm", f"deal-42 close_date is now {close_date(crm, 'deal-42')}; {writes(crm)} write received")
    with connect() as conn:
        trail = conn.execute("SELECT event, from_state, to_state, actor FROM audit_log WHERE action_id = %s"
                             " ORDER BY id", (action["id"],)).fetchall()
    for i, a in enumerate(trail):
        actor = "worker" if a["actor"].startswith("worker:") else a["actor"]  # a worker's id differs every run
        event("audit" if i == 0 else "",
              f"{a['event']:<9}{a['from_state'] or '(new)':>16} -> {a['to_state']:<17}by {actor}", 0.6)
    unbroken = trail[0]["from_state"] is None and all(a["to_state"] == b["from_state"] for a, b in zip(trail, trail[1:]))
    held(1, unbroken and trail[-1]["to_state"] == now == "written" and writes(crm) == 1
         and close_date(crm, "deal-42") == "2027-03-15")


def lost_answer() -> None:
    crm = tenant("globex", ["deal-7"])
    title(2, "A lost answer", "The CRM applies the write, but its answer is lost on the way back.")
    action, _ = propose(change("globex", crm, "deal-7", "2027-04-30"))
    show_and_approve("globex", action["id"])
    event("agent", "proposes deal-7 close_date 2027-04-30; maya approves it")
    # Back to back, before any pause for the camera: the settle wait runs from the intent.
    crm.drop_answer = True  # the CRM applies the write, and its answer never reaches the worker
    worker.run_once()
    crm.drop_answer = False
    after_write = row(action["id"])["state"]
    polled = worker.run_once()
    early = reconciler.run_once()
    event("worker", f"writes; the CRM applies it, but no answer comes back  {tag(after_write)}")
    event("worker", "polls again and claims nothing: an unknown is never resent" if polled is None
          else "polls again and claims it again")
    event("reconciler", "too early to read back: the request could still be landing" if not early
          else "reads back at once")
    with connect() as conn:  # the wait the sending worker stored on its attempt (F2, S1)
        wait = float(conn.execute("SELECT extract(epoch FROM settle_wait) AS s FROM attempts WHERE action_id = %s",
                                  (action["id"],)).fetchone()["s"])
    event("airlock", f"settle wait {wait:g} s = send window {worker.SEND_WINDOW:g} s + timeout {crm.timeout:g} s"
                     f" + settle delay {crm.settle_delay:g} s", 0)
    time.sleep(wait + 0.2)  # counted from the intent, which came before this
    settled = reconciler.run_once()
    now = row(action["id"])
    event("reconciler", f"reads deal-7 back and finds our value  {tag(now['state'])}")
    event("crm", f"{writes(crm)} write received, {len(crm.applied)} applied")
    held(2, polled is None and early == {} and settled == {str(action["id"]): "written"}
         and now["settled_by"] == "reconcile" and writes(crm) == 1 and len(crm.applied) == 1)


def person_edits_first() -> None:
    crm = tenant("initech", ["deal-9"])
    title(3, "A person edits first", "A rep changes the close date in the CRM after the agent has read it.")
    action, _ = propose(change("initech", crm, "deal-9", "2027-04-30"))
    show_and_approve("initech", action["id"])
    event("agent", "reads deal-9 at v1, proposes close_date 2027-04-30; maya approves it")
    crm.person_edits("deal-9", {"close_date": "2027-05-15"})
    event("rep", f"types 2027-05-15 into the CRM by hand; deal-9 is now v{crm.read('deal-9').version}")
    worker.run_once()
    now = row(action["id"])["state"]
    event("worker", f"re-reads deal-9 just before writing: not v1 any more  {tag(now)}")
    event("crm", f"close_date is still {close_date(crm, 'deal-9')}, the rep's; {writes(crm)} writes received")
    held(3, now == "stale" and close_date(crm, "deal-9") == "2027-05-15" and writes(crm) == 0)


def undo_story() -> None:
    crm = tenant("umbrella", ["deal-3", "deal-4"])
    title(4, "Undo", "A written change is undone; then an undo meets a value a person typed since.")
    first = written_change("umbrella", crm, "deal-3", "2027-06-30")
    event("worker", f"writes deal-3 close_date {OLD} -> 2027-06-30  {tag(row(first['id'])['state'])}")
    first_undo, _ = undo(first["id"], "umbrella", "maya")
    event("rep", f"asks to undo it: a new action, approved like any other  {tag(first_undo['state'])}")
    item = show_and_approve("umbrella", first_undo["id"])
    event("queue", f"shows {diff(item)}; maya approves")
    worker.run_once()
    event("worker", f"re-reads: deal-3 still holds our 2027-06-30, so it writes  {tag(row(first_undo['id'])['state'])}")
    event("crm", f"deal-3 is back to {close_date(crm, 'deal-3')}; the agent's change is  {tag(row(first['id'])['state'])}")
    show()

    second = written_change("umbrella", crm, "deal-4", "2027-07-31")
    event("worker", f"writes deal-4 close_date {OLD} -> 2027-07-31  {tag(row(second['id'])['state'])}")
    crm.person_edits("deal-4", {"close_date": "2027-08-15"})
    event("rep", "then types 2027-08-15 into the CRM by hand")
    second_undo, _ = undo(second["id"], "umbrella", "maya")
    show_and_approve("umbrella", second_undo["id"])
    event("rep", "asks to undo the agent's change; maya approves the undo")
    worker.run_once()
    now = row(second_undo["id"])["state"]
    event("worker", f"re-reads: deal-4 holds 2027-08-15, not our 2027-07-31; refused  {tag(now)}")
    event("crm", f"close_date is still {close_date(crm, 'deal-4')}, the rep's; {writes(crm)} writes in all")
    held(4, row(first_undo["id"])["state"] == "written" and row(first["id"])["state"] == "undone"
         and close_date(crm, "deal-3") == OLD and now == "stale" and row(second["id"])["state"] == "written"
         and close_date(crm, "deal-4") == "2027-08-15" and writes(crm) == 3)


def same_key() -> None:
    crm = tenant("hooli", ["deal-5"])
    title(5, "A retry with the same key", "The agent's call times out, so it sends the same proposal again at once.")
    body = change("hooli", crm, "deal-5", "2027-09-30", key="run-81")
    start, answers = threading.Barrier(2), []

    def send() -> None:
        start.wait()
        answers.append(propose(body))

    threads = [threading.Thread(target=send) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    (first, created), (second, again) = sorted(answers, key=lambda answer: not answer[1])  # the creator first

    def keyed() -> int:
        with connect() as conn:
            return conn.execute("SELECT count(*) AS n FROM actions WHERE tenant_id = 'hooli'"
                                " AND idempotency_key = 'run-81'").fetchone()["n"]

    count = keyed()
    event("agent", "sends the same proposal (key run-81) twice, at the same moment")
    event("airlock", f"one call gets {201 if created else 200}, the other {201 if again else 200}"
                     f" and {'the same' if first['id'] == second['id'] else 'another'} action")
    event("database", f"actions with key run-81: {count}")
    try:
        propose(change("hooli", crm, "deal-5", "2027-10-31", key="run-81"))
        refused = None
    except Refused as e:
        refused = e
    event("agent", "sends key run-81 again, with a different close date")
    event("airlock", f"{refused.status} {refused.detail['reason']}" if refused else "accepts it")
    event("database", f"actions with key run-81: {keyed()}")
    held(5, created and not again and first["id"] == second["id"] and count == 1 and keyed() == 1
         and refused is not None and refused.status == 409)


def the_budget() -> None:
    deals = ["deal-1", "deal-2", "deal-3"]
    small = tenant("small-co", deals, limit=3, window=60)
    big = tenant("big-co", deals)
    title(6, "The budget", "small-co may make 3 CRM calls a minute, and its CRM answers the first with a 429.")
    for name in ("small-co", "big-co"):
        for record in deals:
            propose(note(name, record))
    event("agents", "propose 3 notes for small-co, then 3 for big-co: low risk, no approval")
    # Back to back, before any pause for the camera: the 429's pause is FakeCrm's 1 s.
    small.rate_limited = True  # the next call to small-co's CRM, the worker's first write, gets a 429
    worker.run_once()
    small.rate_limited = False
    while worker.run_once():
        pass
    during, big_states = len(small.calls), states("big-co")
    with connect() as conn:
        pauses = [float(r["s"]) for r in conn.execute("SELECT detail->>'retry_after' AS s FROM audit_log"
                                                     " WHERE tenant_id = 'small-co' AND event = 'paused'")]
    event("worker", f"small-co's first write gets a 429: small-co pauses for {pauses[0]:g} s")
    event("worker", f"meanwhile big-co: {big_states.get('written', 0)} written;"
                    f" small-co: {during - 1} more calls while paused")
    time.sleep(2.1)  # the pause, and the 429'd note's backoff (1 to 2 s)
    while worker.run_once():
        pass
    small_states = states("small-co")
    event("worker", f"after the pause, small-co: {small_states.get('written', 0)} written;"
                    f" {small_states.get('approved', 0)} waits for its next window")
    event("crm", f"small-co's CRM got {len(small.calls)} calls; its budget was 3 a minute")
    held(6, pauses == [1.0] and big_states == {"written": 3} and during == 1
         and small_states == {"written": 2, "approved": 1} and len(small.calls) == 3 and writes(big) == 3)


def close() -> None:
    title(7, "Close", "What the load runs measured (docs/LOAD.md, with the pool), and two stated limits.")
    event("measured", "230–265 actions/s: 20 tenants, 64 workers, fake CRM at 0 ms, one laptop")
    event("measured", "70–84 actions/s for one tenant; HubSpot allows one account 3.3 updates/s")
    event("measured", "30 proposals/s kept up in all 6 runs: p50 0.3–0.7 s, p99 1.0–1.6 s")
    event("limit", "without a conditional write, a last-millisecond edit is flagged, not stopped")
    event("limit", "the settle delay is measured, not proven: a later landing can double-apply")


SCENES = {1: happy_path, 2: lost_answer, 3: person_edits_first, 4: undo_story, 5: same_key, 6: the_budget, 7: close}


@contextmanager
def throwaway_database():
    """A database of its own on DATABASE_URL's server, migrated, with DATABASE_URL pointing at it; afterwards
    DATABASE_URL is put back and the database dropped, whatever happened."""
    admin, previous = database_url(), os.environ.get("DATABASE_URL")
    name = f"airlock_demo_{os.getpid()}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {name}")
    try:
        url = make_conninfo(admin, dbname=name)
        migrate(url)
        os.environ["DATABASE_URL"] = url
        yield
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def main() -> None:
    global pace, colour
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scene", type=int, choices=SCENES, help="run this scene only")
    parser.add_argument("--quiet", action="store_true", help="no pauses for the camera, no colour")
    args = parser.parse_args()
    pace = 0.0 if args.quiet else 1.0
    colour = sys.stdout.isatty() and not args.quiet and "NO_COLOR" not in os.environ
    random.seed(7)  # the worker's backoff jitter
    with throwaway_database():
        show(paint("Airlock", "1") + ": agents propose changes to a CRM; Airlock decides whether and how each")
        show("is written. Live on Airlock's own code, a throwaway database and a fake CRM.", 1.5)
        for n in [args.scene] if args.scene else SCENES:
            ADAPTERS.clear()  # each scene's worker and reconciler serve its own tenants only
            SCENES[n]()
        show()


if __name__ == "__main__":
    # Closing the terminal, or a kill, ends the run through main()'s cleanup as Ctrl-C does: the database is dropped.
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, lambda *_: sys.exit(1))
    main()
