# ADR 0001: Postgres holds the queue, the budget ledger and the audit log

Date: 19 Dec 2026. Status: accepted.

## Context

One action's life touches four kinds of state: the action itself, the work queue that schedules it, the per-customer API budget, and the audit trail. The guarantees in `docs/DESIGN.md` need some of these to change together: a state change and its audit row, a claim and its lease, an outcome and its undo record.

## Decision

Keep all of it in one Postgres database.

- **Queue:** the `actions` table is the queue. Workers claim with `SELECT … FOR UPDATE SKIP LOCKED` and hold a lease with an expiry.
- **Budget:** a ledger row per customer and CRM, updated under `pg_advisory_xact_lock`.
- **Audit:** an append-only table written in the same transaction as each state change.
- **Background jobs** avoid duplicate work without a session-level lock, so a pooled connection never carries a lock to its next caller (ADR 0003). The reaper runs one at a time under a transaction-scoped advisory lock (`pg_try_advisory_xact_lock`; a second reaper finds it held and does nothing). The reconciler takes no advisory lock: it locks each `unknown` row with `FOR UPDATE SKIP LOCKED`, so two reconcilers never settle the same row at once. Neither lock is what makes the jobs safe: every transition is also a compare-and-set on `row_version` under a row lock (finding F6).

## Why

- A state change, its audit row and its place in the queue commit or roll back together. With a separate broker, "saved but not enqueued" and "enqueued but not saved" both become cases to handle.
- One system to run, back up and reason about in a project whose point is the failure handling, not the infrastructure.

## Rejected

- **Redis or RabbitMQ or SQS for the queue.** Faster, but the queue and the database can disagree, which needs an outbox to fix. The outbox is this design with an extra hop.
- **A Redis lock for the budget.** A lock that expires on a timer can be held by two workers at once after a pause; a transaction-scoped Postgres lock cannot outlive its transaction.
- **Temporal (or another durable-execution engine).** It would handle leases, retries and timers well, and a production version inside a company that already runs it would likely sit on it. It is rejected here for two reasons: it does not answer the central question (a timed-out call to an outside system still has an unknown outcome), and it would hide the mechanics this project exists to show.

## Consequences

- Throughput is bounded by one database; polling adds latency of up to the poll interval. Both are measured in weeks 9–10 and stated in the write-up.
- Frequent updates to `actions` rows need index and vacuum care.
- Moving to a broker later means adding an outbox; the state machine does not change.
