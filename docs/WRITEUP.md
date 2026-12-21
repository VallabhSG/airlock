# Airlock: a safety layer between AI agents and a CRM

## The problem

An AI agent that writes to a live CRM can apply one decision twice on a retry, overwrite a value a person just typed, or spend the customer's API quota. Airlock sits in between: agents propose changes, and Airlock decides whether, when and how each is written.

## What it promises

1. **No double write**, and nothing sent to a record while an earlier write to it has an unknown outcome.
2. **No silent overwrite of a person**: a write goes out only if the record still matches what the agent read, and an edit in the last gap is flagged.
3. **Nothing hangs**: every wait has an owner and a deadline.
4. **Every state change is audited** in the transaction that makes it.
5. **The API budget holds** across all of a customer's workers.

## The central choices

- **One Postgres for queue, budget ledger and audit log** (ADR 0001): a state change and its audit row commit together.
- **`unknown` is a state.** A write that timed out or got a 5xx may have applied (F3), so it is never resent, only read back after the sender's settle wait.
- **Fencing and compare-and-set.** A record of intent commits before the CRM call, fenced on the claim's lease (F1); every transition is `UPDATE … WHERE row_version = seen` (F6).
- **One action in flight per record**, by a partial unique index (F4).
- **Approvals bound to the version read** and to a diff actually shown (T3).
- **Field-level versions from property history, forced by HubSpot**: it has no conditional write, and a note moves a deal's `updatedAt` (measured), which voided pending updates (V3).
- **Budget as reservation rows**; a hold whose holder died counts as spent (U1): over-counting only delays calls.
- **A connection pool per process** (ADR 0003), after load runs found a new connection per transaction to be the first limit.

## Rejected

Retrying a timeout can duplicate a write. A broker needs an outbox to agree with the database. A Redis lock with a TTL can have two holders after a pause. Temporal would hide the mechanics, and a timed-out call stays unknown. Giving a dead hold's units back allowed four calls on a limit of two (U1).

## What broke, and how it was found

Before each pull request, an adversary agent wrote each break as a failing test and an independent reviewer read the change; every fix was checked by reverting it. That found F1–F15 on paper, then S1–S7, T1–T8, U1–U9, V1–V8 and W1–W3 in code. Four stories:

- **S1: the settle wait started too early.** It ran from the intent, but a stalled worker could send 49 s later, past the 30 s settle delay, so the reconciler could requeue a write still on its way: one key, two writes. A worker now sends within 5 s of its intent or not at all, and the reconciler uses the sender's stored settings (from the first review).
- **T2, T3: one tenant, one process.** That review found adapters keyed by CRM, not tenant. The adversary found more: host routes took no tenant, so one tenant's manager could approve another's action (T2); outside tests the API had no adapter, so approvals went through against `before: null` (T3). Tests passed because they shared one process.
- **V1: the fake agreed with the code, not HubSpot.** The first live run measured that writing a field's current value leaves no history entry; the fake recorded one. So a person who typed our value in the gap passed for our write, and undo would overwrite them. Our entry is now matched by timestamp and source, and the fake behaves as measured.
- **W1: the speed fix opened a hang.** After a failover, the pool's health check waited on a silent server until TCP gave up, about 15 minutes on Linux, so a successful write fell to the reconciler and, on HubSpot, could never be undone. The check now gives up after about a second.

The bugs lived where every test shared one assumption: one tenant, one process, one clock, one fake.

## Measured

On one laptop against a fake CRM, with the pool, three runs per row (`docs/LOAD.md`): 168–265 actions/s across 20 tenants; 69.7–84.4/s for one tenant, limited by its budget lock; 679–705 ms p50 and 1,348–1,573 ms p99 from proposal to write at 30 proposals/s with a 300 ms CRM. Under injected faults (5% timeouts, 2% 429s, before the pool), nothing got stuck and nothing was written twice. Caveats: a laptop already busy, Postgres in Docker with defaults, runs under a minute, no HTTP layer or approvals. HubSpot's own limit, 3.3 updates/s per account, binds first.

## Two documented limits

Both are pinned by expected-failure tests.

1. **A late request without a conditional write**, as on HubSpot: a process pause after the worker's last send check can deliver the request after the reconciler requeued it, so it can apply twice (`test_s1_limit_*`).
2. **A fixed budget window** can admit up to twice the limit across a boundary against a CRM that counts over a rolling window (`test_u3_*`).

## How it was built

AI agents did most of the design and the code. An orchestrating Claude Code session planned slices, kept the design documents and ran git; builder and adversary agents (briefs in `.claude/agents/`) wrote the code and attacked it; independent AI reviewers, shown the code but not the orchestrator's conclusions, reviewed each pull request. Vallabh chose the problem, the constraints (one Postgres, few dependencies, one slice at a time, no real CRM call without his approval) and the process, approved each live HubSpot run, and decided every merge. The direction and decisions are his; most of the code and prose is the agents'.
