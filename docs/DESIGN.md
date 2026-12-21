# Airlock: a safety layer between AI agents and a CRM

Status: draft 2, 19 Dec 2026. Draft 1 was attacked on paper and in tests; `docs/FINDINGS.md` lists the fifteen ways it failed (F1–F15), and this draft closes them. Python package `airlock`. First real CRM adapter: HubSpot (weeks 5–6); Salesforce second.

## Problem

An agent that can write to a live CRM can move a close date twice on a retry, overwrite a value a rep typed a second earlier, or drain the customer's API quota. Airlock sits between agents and the CRM. Agents never call the CRM; they **propose actions**, and Airlock decides whether, when and how each one is written.

The problem is general. Any agent runtime that retries a step can run it twice, and one that loses an answer cannot say whether the step ran or what it produced. One remedy for long-running agents is to record each tool call before executing it and to fence off stale writers. Airlock applies the same discipline to the CRM write path, where a human may be editing the same record.

## Guarantees

1. **No double write.** One idempotency key produces at most one CRM write. Nothing is sent for a record while any earlier write to that record has an unknown outcome.
2. **No silent overwrite of a person.** A write goes out only if the record matched what the agent read, checked immediately before sending. Where the CRM has no conditional write, an edit inside that last gap is detected after the write and flagged for review with undo offered. (F5)
3. **Nothing hangs.** Every waiting state has an owner and a deadline; at the deadline the action moves to a terminal state or to `needs_human`.
4. **Every state change is audited** in the same transaction as the change, including tenant pauses.
5. **The API budget holds** across all workers and jobs of one customer: no CRM call is made without a reservation.

## Data model (Postgres)

| Table | Holds | Key rules |
|---|---|---|
| `actions` | One proposed change: tenant, `crm`, `key_source` (`agent` or `system`), `idempotency_key`, `payload_hash`, `kind`, `schema_version`, target record, payload, `read_version`, evidence (source and quoted line), risk tier, mode (`dry_run` or `live`), `state`, `row_version`, `lease_owner`, `lease_epoch`, `lease_expires_at`, `claim_count`, `next_run_at`, `deadline_at`, `parent_action_id`, flags (`settled_by`, `overwrote_edit`) | Unique on (`tenant_id`, `key_source`, `idempotency_key`). Same key and same `payload_hash` returns the existing row; a different hash is refused with 409 (F8). **At most one action per record in `claimed` or `unknown`**, by a partial unique index (F4). Every transition is `UPDATE … WHERE row_version = seen` (F6). |
| `attempts` | One try at the CRM write: number, `lease_epoch`, `phase` (`sending` or `finished`), outcome, `started_at`, `before_value`, `after_value`, CRM version after | The `sending` row commits **before** the CRM call. One open attempt per action. |
| `approvals` | Required role (rep or manager), decision, who, when, the before/after diff shown, expiry | Bound to `read_version`: an approval of a stale diff is void. |
| `audit_log` | Append-only (enforced by trigger): actor, event, from and to state, allowlisted detail fields | Written in the transaction that changes state. Tenant pause and unpause are audited too (F13). |
| `budget_ledger` | Per tenant and CRM: window start, limit, used, `paused_until` | Updated under `pg_advisory_xact_lock`. Fails closed. |
| `budget_reservations` | `action_id`, `lease_epoch`, units, `expires_at` | "Reserved" is the sum of live rows, so a crashed worker's reservation expires on its own (F11). |

**All stored times come from the database's `now()`** (F7), except `attempts.finished_at`, which takes `clock_timestamp()` so it marks the end of the outcome's transaction. A worker tracks its remaining lease on a monotonic clock started when its claim commits.

## State machine

```mermaid
stateDiagram-v2
    [*] --> simulated: dry run (request recorded, not sent)
    [*] --> pending_approval: medium or high risk
    [*] --> approved: low risk
    pending_approval --> approved: right role approves in time
    pending_approval --> rejected: declined, or deadline passed
    approved --> claimed: worker lease (SKIP LOCKED), claim_count + 1
    approved --> failed: deadline passed, or claim_count over the cap
    claimed --> approved: no budget, or retryable error (next_run_at set)
    claimed --> stale: record changed since read
    claimed --> written: CRM confirmed
    claimed --> failed: permanent or auth error
    claimed --> unknown: may have been sent, no answer
    unknown --> written: after settle delay, read-back shows our value
    unknown --> approved: after settle delay, read-back shows record untouched
    unknown --> stale: read-back shows another value (outcome indeterminate)
    unknown --> needs_human: deadline passed, or record gone
    written --> undone: undo action written
```

Terminal: `simulated`, `rejected`, `failed`, `stale`, `undone`, `needs_human` (pages a person; never resolved automatically). An invalid proposal gets a 422 and no action row; an audit row records the reason (also when the web framework refuses the request before Airlock's code runs, T7), and the kind when it is a known one (an unknown kind is the agent's text and is not stored). Propose commits the row directly in its first real state, so nothing is ever stored as "proposed" (F10). After `stale`, the agent proposes again from a fresh read **with a new key**. Undo is an action with `key_source = system`, so an agent cannot take its key (F15); it is allowed only when the parent is `written`. A write flagged `overwrote_edit` is never undone automatically, because its `before_value` predates the rep's edit: a person picks the value (S2). The same refusal applies to any write for which the adapter cannot rule out an edit by someone else between the re-read and the write (`edit_in_gap`), including one settled by the reconciler (T1). How an adapter answers that is its own business: the fake CRM compares counters, HubSpot reads the field's property history (ADR 0002). The undo guard is on the field, not the record: an edit to another field does not block it, and the version accepted at the re-read is the one used for the conditional write, the overwrite check and the reconciler's "untouched" check (T4). An undo that ended rejected, expired, failed or stale does not block a later undo request (T5).

## Error classes (closed set)

| Class | Means | What happens |
|---|---|---|
| `retryable` | The request provably did not leave (connect error or timeout, TLS failure before sending, a 429), or it was a read, which has no side effect, so a 5xx or timeout on a read is retryable (S4) | Back to `approved` with backoff and jitter; a 429 also pauses the tenant. |
| `permanent` | The CRM rejected the request (validation, missing record) | `failed`. Never retried. |
| `auth` | 401 or 403 | `failed`, and the tenant's queue pauses until an operator lifts it. |
| `stale` | Record version differs from `read_version` | `stale`, to review. |
| `unknown` | The request may have left and no trustworthy answer came back: read or write timeout, dropped connection, **any 5xx** (F3) | `unknown`. Never retried; only the reconciler settles it. |

The adapter turns off its HTTP library's own retries.

## One write, step by step

1. **Propose.** Validate against the typed, versioned schema; compute `payload_hash`; insert in the first real state with its `deadline_at`; write audit. One transaction.
2. **Approve.** Host routes (approve, reject, undo, the queue) take the tenant, and another tenant's action answers 404 (T2). An approval counts only if the diff, with its "before" read from the CRM, was shown (T3), and the audit row names who decided (T6). Notes pass through. A close-date change needs the rep; an amount change needs a manager. The approver sees the before/after diff and the email or call line it came from. An approval after the deadline is refused.
3. **Claim.** A worker takes one `approved` row whose record has no action in flight, with `FOR UPDATE SKIP LOCKED`; sets `claimed`, a new `lease_epoch`, the lease expiry, `claim_count + 1`; writes audit; commits.
4. **Reserve budget** (one unit per CRM call) as reservation rows tied to this `lease_epoch`. If none is free after a short bounded wait, release to `approved`, uncounted toward the claim cap: `next_run_at` is when the window refills, or the end of a 429 pause, or now once an operator lifts an auth pause; `deadline_at` bounds the total wait. A reservation whose holder never finishes is never given back: it counts as spent in the window it died in (U1). The pause is checked again inside step 6's fenced transaction, so a worker that reserved before a pause sends nothing (U2). The release and that check both run under the tenant's budget lock, taken after the action's row lock (always row first, then tenant), so an operator's `PUT /budget` or unpause either wakes the action or is seen by it.
5. **Re-read the record.** If its version differs from `read_version`, mark `stale` and stop.
6. **Record intent, fenced.** In one transaction: lock the action row, check it is still `claimed` by this worker at this `lease_epoch` with enough lease left to cover the send timeout, then insert the attempt as `sending` with `before_value`. Zero rows means another worker owns it: stop without sending (F1).
7. **Write to the CRM**, starting within a short send window of the intent commit (default 5 s on the worker's monotonic clock), with a hard timeout enforced in the adapter's transport (a watchdog cannot stop a request already on the wire), using a conditional write where the CRM has one. A request that may have left is left for the reconciler (`unknown`). One known not to have been sent is not: a worker that finds itself past the send window, or out of lease, before sending sends nothing, finishes the attempt as `retryable` (audit `not_sent`) and requeues the action after a backoff, counting toward the claim cap, in one fenced transaction, instead of leaving it for the crash path.
8. **Record the outcome**, fenced the same way, with any pause the answer causes (429, 401, 403) and its audit row in the same transaction: attempt outcome, action state, audit row, and the undo record (`before_value`, "apply only if the field still equals `after_value`") in one transaction. Ask the adapter whether anyone else changed the field between the re-read and the write (`changed_by_others`, stored on the attempt as `edit_in_gap`); a yes from the write's own answer means a person edited in between (a gap seen later by the reconciler cannot be attributed and is only noted in the audit row): the action stays `written` (the write did happen, and undo needs that state) with `overwrote_edit` set, which puts it in the review list (F5).
9. **Reconcile unknowns.** Not before `started_at + send window + hard timeout + settle delay`, so the wait is measured from the last moment the request could have left, not from the intent (F2, S1). The wait is computed by the worker that sent and stored on the attempt, so a reconciler with different settings cannot read back early. Rows past their deadline are left to the reaper. One record's read-back failing must not stop the run for the others (S3). The reconciler locks the row, reserves budget for its read like any other caller (F12), and settles through **the same outcome function as step 8**, so a reconciled write also gets its undo record (F13).

**Reaper** (locks the row first): an expired `claimed` lease returns to `approved` only if it has no `sending` attempt; with one, it becomes `unknown`. It also enforces every `deadline_at`.

**Timing rule:** lease length > re-read timeout + send timeout + margin. Defaults: send timeout 10 s, lease 60 s, settle delay 30 s (set per adapter), claim cap 5, approval deadline 72 h, `approved` deadline 24 h (a retry does not reset it), `unknown` deadline 24 h.

## Limits stated up front

- **The gap between step 5 and step 7 cannot be closed against a person** unless the CRM offers a conditional write. Airlock narrows it to milliseconds and detects an edit inside it at step 8. Against Airlock's own other actions the gap is closed by the one-in-flight-per-record rule.
- **The send window bounds when the worker decides to send, not when the bytes leave.** A process pause after that last check can still deliver a request late. A conditional write refuses it; on a CRM without one, the late request can double-apply. Both cases are pinned by tests (`test_s1_*`).
- **The budget window is fixed, so it is exact only when the CRM's own limit is a fixed window that resets at the same moment.** Across a boundary a fixed window can admit up to twice its limit within one window's length of a CRM that counts over a rolling window (U3). Each real adapter declares how its CRM counts, and the ledger's window is aligned to that when the adapter is built.
- **A reservation whose holder never finishes counts as spent in the window it died in** (U1), and a claim whose lease has ended gets no reservation at all. Over-counting is the safe direction: it can only delay calls, never overrun the CRM's limit, and the window rollover clears it.
- **The zero-success alarm looks for failures over its window plus a five-minute margin,** because an audit row carries its transaction's start time and a long transaction can commit after a check. A failure is missed only if its transaction outlived that margin and the check ran less than once per window. **Successes get no margin:** a write counts by when its outcome was recorded, at the end of its transaction, so one that began before the window and committed in it counts, and one committed before it never hides the window's failures. A write recorded just before the window starts and committed just after is missed: a false alarm, never a hidden one.
- **The settle delay is an assumption about the CRM, not a proof.** A request that lands later than the delay can still double-apply on a CRM with no conditional write. The delay is set per adapter from measured behaviour, including search-index lag for creates.
- **Creates need a marker.** A note has no prior version, so the key travels with the note and the reconciler searches for it. Where the marker lives is decided per adapter.
- **Reconcile cannot tell "we wrote X" from "a person typed X"**; both settle as `written`, flagged `settled_by = reconcile`. If the field holds a third value, the outcome is recorded as indeterminate, not as "never written" (F14).
- **Identity is out of scope.** Airlock trusts the host application to say who the tenant, the agent and the approver are, and requires that agent credentials cannot call approve. Every route is scoped to the tenant it is called for, but Airlock does not verify that the caller belongs to that tenant.
- **Version granularity is per adapter.** Field-level where the CRM offers it; record-level otherwise, which makes unrelated edits cause `stale`.

## Interfaces

- `POST /actions` (201 new, 200 duplicate, 409 same key with a different body, 409 `no_budget` when the tenant has no budget for that CRM, 422 invalid), `PUT /budget` (host: an operator sets a tenant's budget for a CRM, audited, and wakes that tenant's waiting actions even while it is paused), `POST /budget/unpause` (host), `GET /actions/{id}`, `POST /actions/{id}/approve`, `POST /actions/{id}/reject`, `POST /actions/{id}/undo`. Exact shapes live in `docs/INTERFACES.md`.
- `worker.run_once()`, `reaper.run_once()`, `reconciler.run_once()`, `alarms.check()`.
- Adapters are looked up by (tenant, CRM): each customer has its own CRM account, and a worker claims only actions it has an adapter for.
- `CrmAdapter`: `read(record, reservation)`, `write(record, change, expected_version, reservation)`, `find_marker(record, key, reservation)` (only a note on that record whose body ends with the exact marker counts). No reservation, no call.
- `FakeCrm`: versioned records and one-shot fault switches: delay, fail with a given error class, **apply then drop the answer**, **apply after the caller has timed out**, answer 5xx after applying, 429, 401, record deleted, and "a person edits now".

## Failure cases to test

The original eighteen, plus one test per finding, live in `tests/failures/`. The eighteen:

1. The same proposal sent twice at once produces one action.
2. Two workers race for one action; one claims it.
3. A worker crashes after claim and before intent; the reaper requeues it.
4. A worker crashes after intent; the action becomes `unknown` and is never re-sent blind.
5. The CRM applies the write and the answer is lost; reconcile marks it `written` with no second write.
6. The CRM times out without applying; after the settle delay reconcile requeues and it is written once.
7. A rep edits between the agent's read and the write; the action goes `stale`.
8. A rep edits during `unknown`; reconcile marks `stale`, outcome indeterminate.
9. Undo after a rep changed the field again is refused.
10. Undo requested twice writes once.
11. Twenty workers with a budget of ten make ten calls; the rest wait and none are lost.
12. A 429 pauses the tenant and other tenants keep moving.
13. A 401 stops the tenant's queue and nothing is retried.
14. An invalid proposal is refused and never stored.
15. An approval given on an old diff is void once the record moves.
16. A window in which work was attempted and nothing succeeded raises an alarm, even with zero errors.
17. An audit row exists for every state change, including after a crash at each step.
18. The database is down between claim and write: no CRM call is made without a committed intent.

## Who does what

| Who | Does | Output |
|---|---|---|
| Orchestrator (master session) | Schedule, git, review, this document | `docs/DESIGN.md`, `docs/adr/` |
| Builder | Schema, queue, pipeline, fake CRM, adapters | the code |
| Adversary | Attacks the design, then writes each failure as a failing test | `tests/failures/`, `docs/FINDINGS.md` |
| Coach (from week 2) | First-principles study notes, write-up outline | private study notes (not in the repository), `docs/WRITEUP.md` outline |
| Vallabh | Name, first CRM, HubSpot sandbox account, reads and can explain every slice | decisions and walkthroughs |

Schedule: weeks 1–2 scaffold, queue, fake actions; 3–4 write pipeline, version checks, approval tiers, undo; 5–6 first real adapter and budget; 7–8 reconciliation against a real CRM and the approval page; 9–10 failure tests, load numbers, write-up.
