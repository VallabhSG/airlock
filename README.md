# Airlock

Airlock is a safety layer between AI agents and a CRM. Agents never call the CRM: they propose changes, and Airlock decides whether, when and how each one is written, so a retry, a crash or a person editing the same record does not become a wrong write.

**Walkthrough video** (2 min 51 s, narrated with a synthetic voice): attached to the [latest release](https://github.com/VallabhSG/airlock/releases/latest).

## What it guarantees

1. **No double write.** One idempotency key gives at most one CRM write, and nothing is sent to a record while an earlier write to it has an unknown outcome.
2. **No silent overwrite of a person.** A write goes out only if the record still matches what the agent read; where the CRM has no conditional write, an edit in the last gap is detected and flagged.
3. **Nothing hangs.** Every waiting state has an owner and a deadline.
4. **Every state change is audited**, in the same transaction as the change.
5. **The API budget holds** across all workers of one customer: no CRM call is made without a reservation.

## How it fits together

```mermaid
flowchart LR
    agent["AI agent"] -- "propose (POST /actions)" --> pg[("Postgres: queue, approvals, budget, audit")]
    person["Rep or manager"] -- "approve, reject, undo" --> page["Approval page"]
    page --> pg
    worker["Worker"] -- "claim, reserve, record intent" --> pg
    worker -- "re-read, then write" --> crm[("CRM: HubSpot or a fake")]
    reconciler["Reconciler"] -- "settle unknown outcomes" --> pg
    reconciler -- "read back, never resend" --> crm
```

- Low-risk proposals go straight to the queue; a close date needs the rep and an amount needs a manager.
- A worker records its intent before every CRM write. If the answer is lost, the action becomes `unknown`, and only the reconciler settles it, by reading the record back.
- Queue, approvals, budget ledger and audit log live in one Postgres, so a state change and its audit row commit together.

## Run it

You need Docker, Python 3.13 and [uv](https://docs.astral.sh/uv/). From the repository root:

```sh
docker compose up -d --wait          # Postgres 17 on 127.0.0.1:54329
uv sync
uv run python -m airlock.migrate     # applies airlock/migrations/*.sql in order
uv run pytest                        # each run makes and drops its own throwaway database
uv run python -m scripts.demo        # short scenes, each checking a guarantee (fake CRMs, no network)
```

### The approval page

```sh
uv run python -m scripts.feed_actions --serve
```

This runs the pipeline demo against fake CRMs (with injected faults), then leaves updates for each tenant waiting for approval. It makes up a random host key for the run and prints it with one sign-in link per tenant. Open a link and enter that key, any user id and a role: `manager` may decide anything, `rep` only close dates. Approve an item, and once the worker has written it, it appears under recent outcomes with an Undo button. Sign out ends the session in that browser; Ctrl-C stops the demo. Nothing leaves your machine.

Outside the demo the API serves the page only with `AIRLOCK_PAGE=1`, and then only with an `AIRLOCK_HOST_KEY` of at least 32 characters (it refuses to start otherwise; generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`). Behind a proxy that terminates TLS, set `AIRLOCK_PAGE_SECURE_COOKIE=1`, or start uvicorn with `--forwarded-allow-ips=<proxy address>`, so the session cookie is marked `Secure` ([ADR 0004](docs/adr/0004-approval-page.md)).

### The live HubSpot test (opt-in)

> **Warning: this writes to a real HubSpot account.** Use a HubSpot developer test account, never one with real customers. The test changes one deal's close date and amount, puts them back and checks them, and leaves a note on that deal.

```sh
HUBSPOT_TOKEN=<service key> \
AIRLOCK_LIVE_HUBSPOT=1 \
AIRLOCK_LIVE_HUBSPOT_DEAL=<deal id> \
uv run pytest tests/live -s
```

- The test is skipped unless all three variables are set.
- The service key needs `crm.objects.deals.read`, `crm.objects.deals.write`, `crm.objects.contacts.read` and `crm.objects.contacts.write` (HubSpot's notes use the contacts scopes).
- `AIRLOCK_HUBSPOT_TIME_ZONE` is optional here; if you set it, the test fails unless it matches the account's time zone.
- Its docstring lists every API call it makes. Past results are in [`docs/live/`](docs/live/).

## Measured

- With the connection pool, on one laptop against a fake CRM: 168–265 actions/s across 20 tenants, 69.7–84.4/s for one tenant (its budget lock is the limit), and at 30 proposals/s with a 300 ms CRM, 679–705 ms p50 and 1,348–1,573 ms p99 from proposal to write.
- These are runs of under a minute on a busy laptop, without the HTTP layer or approvals; HubSpot's own limit (3.3 updates/s per account) binds long before any of them. Method and caveats: [`docs/LOAD.md`](docs/LOAD.md).

## Documented limits

- **A late request on a CRM without a conditional write**, such as HubSpot: a process pause after the worker's last send check can deliver the request after the reconciler has requeued it, so it can apply twice (pinned by `test_s1_limit_*`).
- **A fixed budget window** can admit up to twice the limit across a window boundary, against a CRM that counts over a rolling window (pinned by `test_u3_*`).

## Read next

- [`docs/WRITEUP.md`](docs/WRITEUP.md): one page on the choices, what broke, the numbers and how it was built.
- [`docs/DESIGN.md`](docs/DESIGN.md): guarantees, data model, state machine and each write step by step.
- [`docs/adr/`](docs/adr/): Postgres for everything, the HubSpot adapter, the connection pool, the approval page.
- [`docs/FINDINGS.md`](docs/FINDINGS.md): every break the adversarial passes found, each with its test.
- [`docs/LOAD.md`](docs/LOAD.md): load numbers, method and what they do not show.
- [`docs/INTERFACES.md`](docs/INTERFACES.md): the HTTP routes, Python interfaces and the fake CRM's fault switches.

Most of the design and code was written by AI agents under Vallabh's direction; [`docs/WRITEUP.md`](docs/WRITEUP.md) says how.
