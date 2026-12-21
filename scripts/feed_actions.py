"""Play a few fake agents: send a mix of proposals to the Airlock API and print what came back.

    AIRLOCK_HOST_KEY=<key> uv run uvicorn airlock.api:app                    # in one terminal
    AIRLOCK_HOST_KEY=<key> uv run python -m scripts.feed_actions             # in another, from the repo root
    uv run python -m scripts.feed_actions --tenants tenant-a tenant-b        # tenants that already have a budget

    uv run python -m scripts.feed_actions --pipeline     # alone: it serves the API itself (see below)
    uv run python -m scripts.feed_actions --serve        # --pipeline, then the approval page (AIRLOCK_PAGE=1)

The mix includes duplicates (the same body sent again, as an agent retry would) and
invalid payloads (422, never stored), so the idempotency index and validation both get exercised.

Unless it is given --tenants without --pipeline (tenants an operator has set up, used as named), a run makes its
own tenants: ids with a fresh run tag (tenant-a-3f9c1e), so each run's actions are its own. As the operator, and
before proposing, it gives each a budget through PUT /budget with the host key (a tenant without one is never
served, and its proposals are refused): the first a large one, every other tenant --budget calls per 5 s window,
small enough that, with --pipeline, some of its actions are released until the window refills.

With --pipeline it then plays the host application too, over HTTP with the host key. Each tenant has its
own FakeCrm holding the same record ids. A FakeCrm lives in this process's memory, and the API's approval
queue must read it to show each diff's before values (T3), so --pipeline serves the API from this process,
with those FakeCrms as its only adapters (AIRLOCK_ADAPTERS is ignored). For each
tenant it opens the queue before every decision, rejects the first of this run's pending actions and approves
the rest. It writes and reconciles this run's actions only. The first tenant's CRM gets three faults on its
first three writes: a timeout whose request lands later, a 502 after the CRM applied the write, and a timeout
that never reached the CRM. The reconciler settles all three. The last tenant's CRM answers its first worker
call with a 429, which pauses that tenant while the others go on. Then it undoes the most recently written
update, approves the undo from the queue, and writes it; and waits (a few windows at most) for the actions
released for lack of budget.
"""

import argparse
import json
import os
import random
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter

from airlock.api import HOST_KEY_HEADER
from airlock.page import MIN_HOST_KEY

RECORDS = ["deal-1", "deal-2", "deal-3"]  # pretend every record was read at version 1
MANAGER = {"user_id": "demo-manager", "role": "manager"}  # a manager may decide every tier
BUDGET_WINDOW = 5  # seconds: the window of every tenant's budget but the first's


def fake_proposal(tenant: str, rng: random.Random) -> dict:
    record = rng.choice(RECORDS)
    kind = rng.choice(["create_note", "update_close_date", "update_amount"])
    body = {
        "tenant_id": tenant,
        "idempotency_key": f"agent-{uuid.UUID(int=rng.getrandbits(128))}",
        "kind": kind,
        "schema_version": 1,
        "record_id": record,
        "evidence": {"source": f"email:msg-{rng.randint(100, 999)}", "quote": "Let's revisit this next month."},
        "mode": "dry_run" if rng.random() < 0.1 else "live",
    }
    if kind == "create_note":
        body["payload"] = {"body": f"Follow-up logged on {record}."}
    elif kind == "update_close_date":
        body["payload"] = {"close_date": f"2027-0{rng.randint(1, 9)}-15"}
        body["read_version"] = 1
    else:
        body["payload"] = {"amount": f"{rng.randint(5, 90) * 1000}.00"}
        body["read_version"] = 1
    if rng.random() < 0.1:
        body["payload"] = {"unexpected": "field"}  # an agent bug: refused with a 422, never stored
    return body


def call(url: str, path: str, body: dict | None = None, headers: dict | None = None,
         method: str | None = None) -> tuple[int, dict | list]:
    """Send `body` as JSON (POST unless `method` says otherwise), or GET when there is no body.
    Returns (status, decoded answer)."""
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        f"{url}{path}", data=data, headers={"Content-Type": "application/json", **(headers or {})}, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def serve_api() -> str:
    """Serve the Airlock API from a thread of this process, on a free local port. Returns its URL."""
    import socket
    import threading

    import uvicorn

    from airlock.api import app

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    return f"http://127.0.0.1:{sock.getsockname()[1]}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default=None, help="a running Airlock API (default http://127.0.0.1:8000)")
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--tenants", nargs="+", default=None,
                        help="without --pipeline: tenants that have a budget, used as named (default: two new ones, "
                             "given a budget here); with --pipeline: names for this run's new tenants")
    parser.add_argument("--seed", type=int, default=None, help="repeat a run exactly")
    parser.add_argument("--pipeline", action="store_true",
                        help="serve the API here, then decide, write, reconcile and undo against FakeCrms")
    parser.add_argument("--budget", type=int, default=4,
                        help=f"calls per {BUDGET_WINDOW} s for every new tenant but the first (default 4, at least 2)")
    parser.add_argument("--serve", action="store_true",
                        help="--pipeline, then leave fresh proposals pending and keep the API and a worker running "
                             "for the approval page, until Ctrl-C (prints the host key if it makes one up)")
    args = parser.parse_args()
    args.pipeline |= args.serve
    own_key = "AIRLOCK_HOST_KEY" in os.environ
    if args.serve:
        if own_key and len(os.environ["AIRLOCK_HOST_KEY"]) < MIN_HOST_KEY:
            parser.error(f"--serve needs an AIRLOCK_HOST_KEY of at least {MIN_HOST_KEY} characters, or none (it then "
                         "makes one up)")
        os.environ["AIRLOCK_PAGE"] = "1"  # the API serves the approval page only when asked to (ADR 0004)
    if args.pipeline and args.url:
        parser.error("--pipeline serves its own API (its FakeCrms live in this process); drop --url")

    rng = random.Random(args.seed)
    new_tenants = args.pipeline or not args.tenants
    names = args.tenants or ["tenant-a", "tenant-b"]
    tenants = [f"{t}-{uuid.uuid4().hex[:6]}" for t in names] if new_tenants else names  # tags not seeded: a new run
    if args.pipeline:
        from airlock.crm import ADAPTERS, FakeCrm

        # Only this run's tenants get an adapter, so the queue, the worker and the reconciler touch nothing else.
        crms = {t: FakeCrm(records={r: {"close_date": "2027-01-31", "amount": "50000.00"} for r in RECORDS},
                           timeout=0.2, settle_delay=0.5) for t in tenants}
        for tenant, crm in crms.items():
            ADAPTERS[(tenant, crm.name)] = crm
        # The API's startup would add what AIRLOCK_ADAPTERS names to the same ADAPTERS, and the worker below
        # would then claim other tenants' queued actions against those CRMs.
        if os.environ.pop("AIRLOCK_ADAPTERS", None):
            print("--pipeline ignores AIRLOCK_ADAPTERS: it serves only this run's FakeCrms")
        os.environ.setdefault("AIRLOCK_HOST_KEY", secrets.token_urlsafe(32))  # this process is the host
        url = serve_api()
    else:
        url = args.url or "http://127.0.0.1:8000"
    if new_tenants:
        give_budgets(url, tenants, args.budget)

    sent: list[dict] = []
    ids: set[str] = set()  # this run's actions, the only ones --pipeline touches
    results = Counter()
    for _ in range(args.count):
        duplicate = sent and rng.random() < 0.2
        body = rng.choice(sent) if duplicate else fake_proposal(rng.choice(tenants), rng)
        sent.append(body)
        status, action = call(url, "/actions", body)  # an agent: no host key
        if "id" in action:
            ids.add(action["id"])
        label = "duplicate" if status == 200 else action.get("state", f"http {status}")
        results[label] += 1
        print(f"{status}  {body['tenant_id']:<16} {body['kind']:<18} {action.get('id', '-')}  {label}")
    print("\n" + ", ".join(f"{label}: {n}" for label, n in sorted(results.items())))
    if args.pipeline:
        run_pipeline(url, ids, crms)
    if args.serve:
        serve_page(url, crms, own_key)


def serve_page(url: str, crms: dict, own_key: bool) -> None:
    """--serve: as the agents, propose a few updates for each tenant and leave them pending (one on a record a rep
    then edits, one whose evidence holds markup), then keep the API up with a worker writing what is approved, so the
    approval page (ADR 0004) can decide, write and undo. Runs until Ctrl-C."""
    from airlock import worker

    for tenant, crm in crms.items():
        for record, kind, payload, quote in [
            ("deal-1", "update_close_date", {"close_date": "2027-06-15"}, "Let's push signing to mid-June."),
            ("deal-2", "update_amount", {"amount": "75000.00"}, "We'd like the bigger package: 75k works."),
            ("deal-3", "update_close_date", {"close_date": "2027-05-01"}, "Can we close on <b>May 1</b>?<script>x</script>"),
        ]:
            call(url, "/actions", {
                "tenant_id": tenant, "idempotency_key": f"page-{uuid.uuid4()}", "kind": kind, "schema_version": 1,
                "record_id": record, "payload": payload, "read_version": crm.read(record).version,
                "evidence": {"source": f"email:msg-{record}", "quote": quote}})
        crm.person_edits("deal-3", {"close_date": "2027-04-20"})  # after the agent read it: approving goes stale
        print(f"approval page for {tenant}: {url}/page/login?{urllib.parse.urlencode({'tenant_id': tenant})}")
    # A key made up for this run, never written down: the sign-in form asks for it.
    print("sign in with " + ("AIRLOCK_HOST_KEY" if own_key else f"this run's host key {os.environ['AIRLOCK_HOST_KEY']}")
          + "; Ctrl-C stops the API and the worker")
    try:
        while True:
            if not worker.run_once():
                time.sleep(1)
    except KeyboardInterrupt:
        pass


def give_budgets(url: str, tenants: list[str], calls: int) -> None:
    """As the operator, through PUT /budget with the host key: the first tenant 1000 calls an hour, every other
    `calls` per BUDGET_WINDOW s. Stops the run if the API refuses (no or a wrong AIRLOCK_HOST_KEY, a limit below 2)."""
    host = {HOST_KEY_HEADER: os.environ.get("AIRLOCK_HOST_KEY", "")}
    for tenant in tenants:
        window, limit = (3600, 1000) if tenant == tenants[0] else (BUDGET_WINDOW, calls)
        status, answer = call(url, f"/budget?tenant_id={tenant}&crm=fake",
                              {"user_id": "demo-operator", "call_limit": limit, "window_seconds": window}, host, "PUT")
        if status != 200:
            raise SystemExit(f"PUT /budget for {tenant}: {status} {answer}. Set AIRLOCK_HOST_KEY to the API's, "
                             "or pass --tenants that already have a budget.")
        print(f"budget: {tenant} {limit} calls per {window} s")


def decide_from_queue(url: str, host: dict, tenant: str, ids: set[str], first_verb: str = "approve") -> bool:
    """As an approver of `tenant`: open the queue, decide the first of this run's items in it, and repeat until
    none is left. The queue is opened before every decision, so each diff is shown with its before values.
    Returns whether anything was decided."""
    decided, verb = set(), first_verb
    while True:
        status, queue = call(url, f"/approvals/pending?tenant_id={tenant}", headers=host)
        items = [i for i in queue if i["action_id"] in ids and i["action_id"] not in decided] if status == 200 else []
        if not items:
            return bool(decided)
        item = items[0]
        decided.add(item["action_id"])
        shown = ", ".join(f"{field} {d['before']} -> {d['after']}" for field, d in item["diff"].items())
        status, answer = call(url, f"/actions/{item['action_id']}/{verb}?tenant_id={tenant}", MANAGER, host)
        print(f"{status}  {verb:<8} {item['action_id']}  {shown}  -> {answer.get('state', answer)}")
        verb = "approve"


def run_pipeline(url: str, ids: set[str], crms: dict) -> None:
    """Decide, write, reconcile and undo the actions in `ids`. `crms` maps each of this run's tenants to its
    FakeCrm, registered in ADAPTERS."""
    from airlock import reconciler, worker
    from airlock.db import connect

    tenants = list(crms)
    faulty = crms[tenants[0]]
    host = {HOST_KEY_HEADER: os.environ.get("AIRLOCK_HOST_KEY", "")}  # the host application's credential

    print("\n--- decisions (as the host application: the queue, then a decision, for each tenant)")
    verb = "reject"  # the first decision of the run; every other one approves
    for tenant in tenants:
        if decide_from_queue(url, host, tenant, ids, first_verb=verb):
            verb = "approve"

    def writes() -> int:
        return sum(1 for method, _ in faulty.calls if method == "write")

    limited = crms[tenants[-1]]
    limited.rate_limited, seen = True, len(limited.calls)  # its next call (a worker's) is answered with a 429

    def run_once() -> str | None:
        """One worker run; disarms the 429 once it has been answered."""
        ran = worker.run_once()
        if limited.rate_limited and len(limited.calls) > seen:
            limited.rate_limited = False
            print(f"injected: a 429 from {tenants[-1]}'s CRM; that tenant is paused, the others go on")
        return ran

    def run_until_a_write(fault: str) -> None:
        """Run the worker until one action reaches the faulty CRM's write (others may go stale at the re-read)."""
        before = writes()
        while writes() == before and run_once():
            pass
        print(f"injected: {fault}" if writes() > before else f"not injected (nothing left to write): {fault}")

    print(f"\n--- pipeline (faults on {tenants[0]}, a 429 on {tenants[-1]})")
    faulty.apply_after_timeout = True
    run_until_a_write("timeout; the CRM applies the request later")
    faulty.error_after_apply = 502
    run_until_a_write("502 after the CRM applied the write")
    faulty.fail_before_apply = "unknown"
    run_until_a_write("timeout; the request never reached the CRM")
    faulty.fail_before_apply = None
    faulty.apply_after_timeout, faulty.error_after_apply = False, None  # disarm a fault that found nothing to write
    while run_once():
        pass

    faulty.land_late_writes()
    time.sleep(worker.SEND_WINDOW + faulty.timeout + faulty.settle_delay)  # F2, S1: the wait each attempt stored
    with connect() as conn:
        unknown = conn.execute("SELECT id, tenant_id FROM actions WHERE state = 'unknown' AND id = ANY(%s::uuid[])",
                               (list(ids),)).fetchall()
    for row in unknown:
        print(f"reconciled {row['id']} -> {reconciler.settle(row['id'], crms[row['tenant_id']]) or 'not yet'}")
    while run_once():  # whatever the reconciler sent back to `approved`
        pass
    if limited.rate_limited:
        limited.rate_limited = False
        print(f"not injected (no worker call reached {tenants[-1]}'s CRM): the 429")

    print("\n--- undo (as the host application)")
    undo_last_update(url, ids, host)

    print("\n--- waiting: actions released for lack of budget come back when their tenant's window refills")
    for _ in range(3):  # a few windows at most
        with connect() as conn:
            waiting = conn.execute("SELECT count(*) AS n FROM actions WHERE state = 'approved' AND next_run_at > now()"
                                   " AND id = ANY(%s::uuid[])", (list(ids),)).fetchone()["n"]
        if not waiting:
            break
        print(f"{waiting} approved and not due yet (no budget, or a retry's backoff); running again in {BUDGET_WINDOW} s")
        time.sleep(BUDGET_WINDOW)
        while run_once():
            pass

    with connect() as conn:
        rows = conn.execute("SELECT tenant_id, state, settled_by, count(*) AS n FROM actions WHERE id = ANY(%s::uuid[])"
                            " GROUP BY tenant_id, state, settled_by ORDER BY tenant_id, state", (list(ids),)).fetchall()
        events = conn.execute("SELECT tenant_id, event, count(*) AS n FROM audit_log WHERE tenant_id = ANY(%s)"
                              " AND event IN ('no_budget', 'paused') GROUP BY tenant_id, event", (tenants,)).fetchall()
    for tenant, crm in crms.items():
        mine = [r for r in rows if r["tenant_id"] == tenant]
        written = sum(r["n"] for r in mine if r["state"] in ("written", "undone"))
        counts = {r["event"]: r["n"] for r in events if r["tenant_id"] == tenant}
        print(f"\n{tenant}: " + ", ".join(
            f"{r['state']}{'/' + r['settled_by'] if r['settled_by'] else ''}: {r['n']}" for r in mine))
        print(f"{tenant}: its CRM applied {len(crm.applied)} writes for {written} written or undone actions")
        print(f"{tenant}: released for lack of budget {counts.get('no_budget', 0)} times, paused {counts.get('paused', 0)}")


def undo_last_update(url: str, ids: set[str], host: dict) -> None:
    """Undo this run's most recently written update, approve the undo from the queue (an update always needs
    approval), and write it. Adds the undo's id to `ids`."""
    from airlock import worker
    from airlock.db import connect

    with connect() as conn:
        # The most recent one: nothing has written its record since, so its undo can apply. Only a write that
        # moved the version by exactly one can be undone (S2, T1).
        last = conn.execute(
            "SELECT a.id, a.tenant_id FROM actions a JOIN attempts t ON t.action_id = a.id AND t.outcome = 'ok'"
            " WHERE a.id = ANY(%s::uuid[]) AND a.state = 'written' AND a.kind <> 'create_note'"
            "   AND t.crm_version_after = t.expected_version + 1"
            " ORDER BY t.finished_at DESC LIMIT 1", (list(ids),)).fetchone()
    if last is None:
        print("nothing to undo: no update was written")
        return
    parent, tenant = str(last["id"]), last["tenant_id"]
    status, undo = call(url, f"/actions/{parent}/undo?tenant_id={tenant}", {"user_id": MANAGER["user_id"]}, host)
    print(f"{status}  undo     {parent}  {undo.get('state', undo)}")
    if status != 201:
        return
    ids.add(undo["id"])
    decide_from_queue(url, host, tenant, {undo["id"]})
    while worker.run_once():
        pass
    with connect() as conn:
        states = {str(r["id"]): r["state"] for r in conn.execute(
            "SELECT id, state FROM actions WHERE id = ANY(%s::uuid[])", ([parent, undo["id"]],))}
    print(f"undo action {undo['id']}: {states[undo['id']]}; parent {parent}: {states[parent]}")


if __name__ == "__main__":
    main()
