# Findings: attacks on the Airlock design

Adversary, pass 1, 19 Dec 2026. Target: `docs/DESIGN.md` draft 1 and ADR 0001. These are attacks on the design as written, made before any code existed. Each finding names the guarantee it breaks, gives the exact sequence, a severity, the smallest design change that closes it, and the test that shows it (in `tests/failures/`).

Run them with `uv run pytest tests/failures -rxX`. A test marked `pending` is a strict xfail: it is expected to fail until the slice or design change named in its reason lands, and the run fails the moment it starts passing, so the marker comes off.

Severity scale: **wrong write** (the CRM ends up with a value nobody approved, or with a write sent twice), **stuck** (an action never reaches a terminal state or a deadline), **lost audit** (the record of what happened is missing or false), **cosmetic**.

"No conditional write" below means a CRM whose write API takes no expected version. The design leaves open whether HubSpot offers one; the attacks assume it does not, which is the case the design's Limits section plans for.

## Ranked summary

| # | Guarantee | Severity | One line |
|---|---|---|---|
| F1 | 1, 2 | wrong write | No lease fencing: a worker whose lease expired still commits its intent and sends, so two workers write one key. |
| F2 | 1 | wrong write | Reconcile reads "untouched" right after a timeout and requeues; the original request lands later and the key is written twice. |
| F3 | 1, 4 | wrong write | `retryable` includes "5xx with no side effect", which a client cannot observe; a 502 after apply re-sends a create. |
| F4 | 2 | wrong write | No per-record serialization: two of Airlock's own actions (undo against a new write, or any action against an `unknown` one) race in the gap. |
| F5 | 2 | wrong write | Guarantee 2 is false as worded, and a CRM-confirmed write is never read back, so a rep's edit in the gap is overwritten with nothing flagged. |
| F6 | 1 | wrong write | Transitions are not compare-and-set on a row version; two reconcilers (a session advisory lock lost with its connection) apply a stale decision (ABA). |
| F7 | 1, 3 | wrong write | Lease, approval and window times are not pinned to the database clock; a slow worker clock makes the reaper requeue a live claim (feeds F1). |
| F8 | 1 | stuck | Same key, different payload or mode returns the old row silently: a dry run then a live run with one key never writes. |
| F9 | 3 | stuck | Claim-crash-reap and claim-timeout-reconcile loops are not attempts, so a poison action loops forever and never fails. |
| F10 | 3 | stuck | Several waiting states have no owner or deadline: approval expiry has no sweeper, `unknown` and budget/auth waits have no deadline, a deleted record has no reconcile edge. |
| F11 | 5, 3 | stuck | Budget reserved by a worker that then crashes is never released; leaks drain the tenant's window. |
| F12 | 5 | stuck | Reconcile read-backs, marker searches and approval-page reads spend CRM quota outside the ledger. |
| F13 | 4 | lost audit | Reconcile settling `written` writes no undo record, so the write cannot be undone; tenant pause and budget changes have no audit rule. |
| F14 | 4 | lost audit | Our write landed, then a person overwrote it: reconcile records `stale`, so the audit says Airlock never wrote. |
| F15 | 1, 3 | stuck | Undo keys `undo:<id>` share the namespace with agent keys; an agent key `undo:42` captures the undo of action 42. |

---

## F1. No lease fencing: a worker past its lease still sends

**Breaks:** guarantee 1 (one key, at most one write), and guarantee 2 if a rep edits in between.

**Sequence A, a stall:**
1. W1 claims action A at T0. Lease runs to T0+L.
2. W1 reserves budget (step 4) and re-reads the record (step 5): version `v1` equals `read_version`.
3. W1 stalls for more than L before step 6. Causes: a GC pause, CPU starvation, a laptop sleeping, or step 5's CRM read taking longer than L. The design bounds step 7 with a hard timeout but bounds nothing in steps 4 and 5, and says nothing about how L relates to the timeout.
4. The reaper sees A `claimed`, lease expired, no `sending` attempt, and sets it `approved`.
5. W2 claims A, re-reads `v1`, commits a `sending` attempt, writes. The CRM moves to `v2`. Step 8 sets `written`.
6. W1 resumes. Nothing in step 6 checks that W1 still owns the lease, so it commits its own `sending` attempt and sends. With no conditional write the second write lands. If a rep edited between 5 and 6, W1 overwrites the rep. W1's step 8 then rewrites A's state and audit from its stale view.

**Sequence B, no stall needed:** the reaper reads "no `sending` attempt" and, before its UPDATE commits, W1 commits its intent. Under READ COMMITTED with no lock both sides share, A ends `approved` with a live `sending` attempt. The next claim sends again.

**Smallest change:** add a lease token (`lease_epoch`, incremented on every claim). Step 6, step 8 and the step-4 release each run `UPDATE actions … WHERE id = $1 AND state = 'claimed' AND lease_owner = $me AND lease_epoch = $n AND lease_expires_at > now() + $send_window`, and abort on zero rows. The attempt insert goes in that same transaction. The reaper takes the action row `FOR UPDATE` before it looks at attempts. Require `L > hard_timeout + margin`. A stall between the step-6 commit and the bytes leaving is then covered by F2's settle delay, not by the lease.

**Tests:** `test_findings.py::test_f1_worker_does_not_send_after_its_lease_expired`, `test_f1_zombie_worker_does_not_write_a_second_time`.

## F2. Reconcile mistakes "not applied yet" for "never applied"

**Breaks:** guarantee 1. This is the premise of failure case 6.

**Sequence:**
1. W1 commits the intent and sends. The CRM accepts the request but is slow; W1's hard timeout fires. A becomes `unknown`.
2. The reconciler runs at once, reads the record: still `v1`, field at `before_value`. Diagram edge `unknown → approved`.
3. W2 claims, re-reads `v1`, writes. The CRM moves to `v2`.
4. The CRM finishes W1's original request. With no conditional write it applies too: two writes for one key. For a note (a create) there are now two notes.

**Variant for creates:** `find_marker` uses CRM search. HubSpot's search index is updated asynchronously, so a note created a moment ago is not found; reconcile concludes "not written" and a second note is created.

**Smallest change:** `unknown → approved` is allowed only after `sending.started_at + hard_timeout + settle_delay`, where `settle_delay` is set per adapter to cover the CRM's in-flight processing and its search-index lag. Where the CRM offers a conditional write, always send `expected_version`; a late original then fails on version. Add to Limits: the settle delay is a bound assumed about the CRM, not a proof.

**Tests:** `test_failure_cases.py::test_case_06_timeout_without_apply_requeues_and_writes_once` (as designed), `test_findings.py::test_f2_unknown_is_not_requeued_before_settle_delay`.

## F3. "5xx with no side effect" cannot be observed

**Breaks:** guarantee 1, and guarantee 4 in effect (the record says "not written" when the CRM changed).

**Sequence:** the write is sent and applied. A gateway in front of the CRM returns 502 or 504 (or the app returns 500 after its commit). The adapter classes it `retryable`; A goes back to `approved`.
- For an update: W2's step 5 sees `v2`, which is Airlock's own write, differs from `read_version`, and marks A `stale`. The CRM holds the agent's value, the layer records it as not written, no undo record exists, and a reviewer is told a person changed the record.
- For a note: there is no version to check, so a second note is created.

This contradicts the design's own rule: "if the bytes may have left, it is `unknown`".

**Smallest change:** once the request may have left, every 5xx and every transport error is `unknown`. `retryable` is only: connect error or connect timeout, a TLS failure before the request is sent, 429, and statuses an adapter documents as "not processed". The adapter also turns off any retries inside its HTTP library.

**Test:** `test_findings.py::test_f3_5xx_after_apply_is_unknown_not_retryable`.

## F4. Airlock's own actions on one record race each other

**Breaks:** guarantee 2.

**Sequence 1, undo against a new write:** action A (close date Jan → Feb) is `written` at `v2`. The agent proposes B (Feb → Mar, `read_version = v2`). Someone requests undo of A: U writes Jan, guarded by "field still equals Feb". Both are approved. W1 claims U, W2 claims B.
1. W1 re-reads: the field is Feb, the guard passes.
2. W2 re-reads: the version is `v2`, the check passes.
3. W1 writes Jan (`v3`); W2 writes Mar (`v4`).

Both end `written`. The undo is erased with no flag (or, in the other order, B is), and each overwrote a value it never saw.

**Sequence 2, an action against an `unknown` one:** A is `unknown`; its request may still land. B targets the same record with another key, claims, re-reads (A has not landed), writes. A lands and overwrites B. Guarantee 1's "nothing re-sent while unknown" holds back only the same key.

The Limits section says the gap "cannot be closed by this layer alone". That is true for a person, but false for writes that all pass through Airlock.

**Smallest change:** allow one in-flight action per (tenant, CRM, record): a partial unique index on `actions (tenant_id, target_record) WHERE state IN ('claimed', 'unknown')`. The claim skips an action whose record already has one. This is a database constraint; it needs no lock in application code.

**Tests:** `test_findings.py::test_f4_second_action_on_record_not_claimed_while_first_in_flight`, `test_f4_no_claim_on_record_with_unknown_action`.

## F5. Guarantee 2 is false as worded, and confirmed writes are never read back

**Breaks:** guarantee 2.

**Sequence:** the agent read `v1`. Step 5 re-reads `v1` and passes. A rep saves a change (`v2`). Step 7 writes over it, and the CRM confirms (`v3`). Step 8 sets `written`. Only `unknown` actions are reconciled, so the confirmed path has no read-back, and the undo rule fires only if someone asks for an undo. The rep's value is gone and nothing is flagged. Limits says such an edit "is caught afterwards by read-back", but no step does that read-back.

**Smallest change:** (1) Reword guarantee 2: "A write goes out only if the record matched what the agent read at step 5. Where the CRM has no conditional write, an edit inside the gap is detected after the write and flagged for review, with undo offered." (2) In step 8, compare the version the CRM returns with `read_version`. If the CRM returns a counter, it must be `read_version + 1`. If it returns a timestamp (HubSpot's `updatedAt`), do one read of the field's history to check for a non-Airlock change between the read and the write. On a mismatch, set the flag `overwrote_edit`.

**Tests:** `test_failure_cases.py::test_case_07_rep_edit_between_read_and_write_goes_stale` (for an edit before step 5); `test_findings.py::test_f5_edit_inside_gap_is_not_silently_written`, `test_f5_overwrite_flag_has_an_audit_row` (draft 2 wording: the action stays `written` with `overwrote_edit` set).

## F6. Transitions are not compare-and-set: two reconcilers apply a stale decision

**Breaks:** guarantee 1.

**How two reconcilers run:** `pg_try_advisory_lock` is session-scoped. If R1's database connection drops (a pooler reset, a network blip, or PgBouncer in transaction mode, which does not support session locks), Postgres frees the lock while R1's process carries on through a fresh pooled connection, and R2 takes the lock. This is the "lock held by two after a pause" that the ADR rejects for Redis.

**Sequence:**
1. A is `unknown` (attempt 1). R1 and R2 both read back "untouched".
2. R1 settles `unknown → approved`. W claims, sends attempt 2, times out: A is `unknown` again, and attempt 2 may have applied.
3. R2 applies its stale decision. `WHERE state = 'unknown'` is true again, so A is `approved`.
4. W' claims. For an update, step 5 sees attempt 2's own write and marks `stale` (the wrong label). For a note, a third create is sent.

**Smallest change:** add `actions.row_version` (or use the attempt number). Every transition is `UPDATE … WHERE id = $1 AND row_version = $seen` and checks the row count. The reconciler holds the row (`FOR UPDATE SKIP LOCKED`) while it settles. The advisory lock saves work; it is not what makes this safe.

**Test:** `test_findings.py::test_f6_stale_reconcile_decision_is_refused_after_a_new_attempt`.

## F7. Time is not pinned to one clock

**Breaks:** guarantees 1 and 3, by way of F1 and F10.

**Sequence:** W1's clock runs 60 s slow. It sets `lease_expires_at = its_now + 30 s`, which is already 30 s in the past by the database clock. The reaper (which compares with the database's `now()`) requeues A at once while W1 works: this is F1's double send. The same skew lets an approval be accepted after it expired, and lets two workers each believe a new budget window has started and both reset `used`.

**Smallest change:** take every stored time (lease, `next_run_at`, approval expiry, budget window) from the database's `now()`. The worker tracks its remaining lease on a monotonic clock that starts when its claim commits.

**Test:** `test_findings.py::test_f7_lease_expiry_set_by_database_clock`.

## F8. Same key, different payload or mode, returns the old row with no error

**Breaks:** nothing in guarantee 1 (still one write), but the second intent is dropped silently, and in the dry-run case the live write never happens. The design itself creates the collision: "the agent may propose again from a fresh read".

**Sequences:**
- (a) The agent proposes K as `dry_run` and gets `simulated`. It proposes K as `live` and gets the `simulated` row back. The live write never happens, and the agent sees a terminal state.
- (b) K goes `stale`. The agent re-reads and proposes K again, as the design invites, and gets the `stale` row back.
- (c) K (close date 5 Jan) is waiting for approval. The agent resends K with 12 Jan and is told it was accepted. 5 Jan goes out.

**Smallest change:** store `payload_hash` = hash of (kind, schema_version, target, payload, read_version, mode). A duplicate with the same hash returns the existing row; a different hash returns 409 with the existing id. Document that a re-proposal after `stale` needs a new key.

**Tests:** `test_findings.py::test_f8_same_key_different_payload_is_refused`, `test_f8_dry_run_then_live_same_key_is_refused`.

## F9. Loops that are never counted as attempts

**Breaks:** guarantee 3.

**Sequences:**
- (a) A poison action: something in its payload crashes the worker between claim and intent (an adapter exception while parsing the re-read, an out-of-memory). The cycle claim, crash, reap (no `sending` attempt), `approved` repeats forever, and each pass leaks a budget reservation (F11).
- (b) A write that times out every time: `claimed → unknown →` reconcile reads "untouched" `→ approved → claimed → unknown` … The attempt cap is defined only for the `retryable` class.

**Smallest change:** add `claim_count` on `actions`, incremented in the claim transaction. Past N claims the action goes to `failed` (with audit), whatever the path.

**Test:** `test_findings.py::test_f9_poison_action_fails_after_bounded_claims`.

## F10. Waiting states with no owner or no deadline

**Breaks:** guarantee 3 ("waiting on a named thing with a deadline").

- `pending_approval`: the diagram has an "expired" edge, but no job takes it; the reaper looks only at `claimed`. The approve endpoint is not said to check expiry, so a late approval may be honoured.
- `approved` waiting on budget, on a 429 pause or on an auth pause has no deadline. "Pauses until credentials are fixed" names no way to lift the pause, and credentials are not in guarantee 3's list.
- `unknown` has no deadline, and nothing says what happens at one; it can safely go neither to `failed` nor to `approved`. Reconcile has no edge for a record that was deleted (a 404 on read-back) or for a read-back that gets 401 or 429.
- `proposed`: if propose commits a row in `proposed` and a later step moves it, nothing owns that step after a crash.

**Smallest change:** give every non-terminal state a `deadline_at`, and let the reaper act at the deadline: `pending_approval → rejected` (expired), `approved → failed` (expired; safe because it was never sent or was settled as not applied), `unknown → needs_human` (a new state that pages someone and is never resolved automatically). Add `read-back 404 → needs_human`. Propose leaves the row in its next state within the same transaction.

**Tests:** `test_findings.py::test_f10_late_approval_is_refused_and_swept`, `test_f10_unknown_on_deleted_record_does_not_hang`, `test_f10_propose_never_leaves_a_row_in_proposed`.

## F11. Budget reservations leak on a crash

**Breaks:** guarantee 5's accounting, and through it guarantee 3.

**Sequence:** W reserves 2 units at step 4 and commits, then crashes before step 6. The reaper requeues A. A reservation has no owner, and nothing in the reaper touches the ledger, so `reserved` is never decremented. Repeat that (F9a does it for you) until `reserved` reaches the limit: every claim is then released for lack of budget until the window rolls over, and forever if `reserved` carries across windows. An action that goes `stale` at step 5 also leaves its write unit reserved.

**Smallest change:** store reservations as rows (`action_id`, `lease_epoch`, `units`, `expires_at`). The ledger's `reserved` is the sum of live rows, or the reaper decrements it in the same transaction that requeues. A window rollover drops `reserved`.

**Test:** `test_findings.py::test_f11_crashed_reservation_is_released`.

## F12. CRM calls outside the ledger

**Breaks:** guarantee 5 (the outcome is a 429 that pauses the tenant).

**Sequence:** the budget is 10 per window, and workers reserve all 10. The reconciler reads back 5 `unknown` actions and runs `find_marker` searches without reserving anything. The approval page loads fresh before-values. That is 15 or more calls. Step 4 is the only reserve in the design.

**Smallest change:** every adapter call takes a reservation token, and the adapter refuses to call without one. The reconciler waits for budget the same way workers do.

**Test:** `test_findings.py::test_f12_reconciler_read_back_counts_against_budget`.

## F13. Reconcile's `written` leaves no undo record; tenant state is not audited

**Breaks:** guarantee 4 (and makes undo impossible).

**Sequence:** the CRM confirms a write, but the database is unavailable at step 8. The lease expires, the reaper sets `unknown`, and reconcile reads Airlock's value and sets `written` (`settled_by = reconcile`). Step 8 is the only place an undo record is written, so `POST /actions/{id}/undo` has nothing to apply.

Separately, a 429's `paused_until` and the auth pause change tenant state, but the audit rule covers only action state (`audit_log` holds from- and to-states).

**Smallest change:** settling as `written` calls the same outcome function as step 8, building the undo record from the `sending` attempt's `before_value`. Audit tenant pause and unpause, and ledger changes.

**Test:** `test_findings.py::test_f13_reconciled_write_can_be_undone`.

## F14. "We wrote, then a person overwrote" is recorded as "we never wrote"

**Breaks:** guarantee 4 (the audit is false, not missing).

**Sequence:** A's write lands but the answer is lost. A rep then changes the same field. Reconcile sees someone else's value and sets `stale`. The CRM did receive A's write, but the layer records it as not written. A post-incident review of "who changed this field" cannot find Airlock's write.

**Smallest change:** settle this case as `stale` with `outcome = indeterminate` rather than "not applied", or check the field's history on CRMs that keep one.

**Test:** `test_findings.py::test_f14_reconcile_does_not_claim_unwritten_when_indeterminate`.

## F15. Undo keys share the agents' key namespace

**Breaks:** guarantees 1 and 3 for undo. Severity: stuck (no undo happens and nobody is told), close to cosmetic.

**Sequence:** an agent proposes an ordinary action with key `undo:42`; keys are strings the agent chooses. Later a user asks to undo action 42. The unique index returns the agent's row as "the undo", so no undo happens. Also, once `undo:A` has gone `stale` (the rep changed the field), undo of A can never be requested again.

**Smallest change:** reject agent keys that start with a reserved prefix (or add a `key_source` column to the unique index). The undo endpoint checks that the row it gets back has `kind = undo` and the right parent.

**Tests:** `test_findings.py::test_f15_undo_shaped_agent_key_does_not_block_a_system_key`, `test_f15_agent_cannot_squat_an_undo_key` (draft 2 chose the `key_source` column).


## Status against the slice 1 code (19 Dec 2026, superseded by the second pass below)

The Builder's slice 1 already settles some of these points in code. The design should say the same, so that later slices keep them.

- **F7 holds in code.** `worker.claim` sets `lease_expires_at = now() + …` in the claim transaction, and `test_f7_lease_expiry_set_by_database_clock` passes. The design still does not pin the clock for approvals or budget windows.
- **F6 does not apply to the reaper.** It takes `pg_try_advisory_xact_lock` and does all its work in one transaction, so it cannot carry on without its lock. The reconciler is not built yet; it should follow the same pattern.
- **F1 is planned for, not yet built.** `worker.process_claimed`'s docstring commits slice 2 to locking the action row and checking `state`, `lease_owner` and `lease_expires_at > now()` in every later transaction, which is this finding's fix. The schema's `attempts_one_open_per_action` index narrows F1 but does not close it: in sequence A, W2's attempt is `finished` before the zombie inserts its own.
- **F8 and F15 are confirmed in code.** `actions.propose` returns the existing row for any duplicate key, whatever its payload or mode, and accepts agent keys that start with `undo:`.
- **F10's `proposed` item is closed.** Propose routes the row out of `proposed` in the same transaction, and `test_f10_propose_never_leaves_a_row_in_proposed` passes.
- **Guarantee 4 holds through the reaper.** `test_case_17_…[after_claim]` passes: the audit chain links end to end after a crash right after the claim.

---

## Where the design holds

- **Case 1, one action from concurrent duplicates.** This holds with the unique index, provided the endpoint uses `INSERT … ON CONFLICT DO NOTHING` and then a SELECT in a new statement (under READ COMMITTED the loser waits for the winner's commit and then sees its row).
- **Case 2, one claim among racing workers.** This holds with `FOR UPDATE SKIP LOCKED`, provided the SELECT and the claim UPDATE share one transaction.
- **Case 18, no CRM call without a committed intent.** This holds by the order of the steps, provided the worker sends only after its COMMIT is acknowledged. If the COMMIT's own result is unknown, not sending is safe: the reaper sets `unknown` and reconcile requeues.
- **Case 15, an approval on an old diff is void.** This holds through step 5's version check, apart from F5's gap.
- **Case 10, two undo requests write once.** This holds through the unique key, apart from F15.
- **Guarantee 5's core.** `reserve()` under `pg_advisory_xact_lock` serializes the workers correctly on the step-4 path. It breaks only through F11 and F12.
- **Guarantee 4's core.** Each transition the design names is one transaction that includes its audit row. It breaks only through F13, F14, and the false from-states that F1 and F6 produce.

## What the design leaves unspecified (a test has to pin each of these)

1. **Version semantics:** record-level or field-level; a counter or a timestamp. Who supplies `read_version` (the agent, trusted?) and whether propose checks it against the CRM. With a record-level version, an unrelated workflow update makes every action `stale`.
2. **Time budget:** lease length L, the CRM hard timeout, the settle delay, the bounded budget wait, the attempt cap, and backoff. L must be greater than the hard timeout plus a margin (F1).
3. **Budget units:** how many units one action reserves (the design says re-read plus write, so 2), whether case 11's "ten calls" counts reads, the window length, who creates the ledger row for a new tenant (failing closed with no row means the tenant waits forever), and whether an `unknown` call counts as used.
4. **Error mapping per transport error:** which of ConnectError, ConnectTimeout, WriteTimeout, ReadTimeout, RemoteProtocolError and each 5xx are `retryable` or `unknown`, and whether the HTTP client's built-in retries are off.
5. **The invalid-schema response:** a 4xx with no row, or a 2xx with a row in `rejected`. The diagram implies a row; step 1 reads as if validation happens before insert.
6. **The alarm in case 16:** no table, metric or interface exists for alarms. The window length is undefined, and so is whether "zero successes" counts only when work is waiting (an idle tenant has zero successes too).
7. **Approval authorization:** who may call `POST /actions/{id}/approve`. Nothing stops an agent from approving its own action, which would make the tiers moot. How a request proves it comes from "the rep" (the record owner, who can change) or "a manager". Which role an action that changes both close date and amount needs.
8. **Undo preconditions:** whether undo may be requested while the parent is `claimed` or `unknown`. Whether the parent's move to `undone` is in the undo's step-8 transaction, with its own audit row.
9. **Creates:** where the marker travels (note body or a custom property), what step 5 re-reads for a create, and what happens if a person edits the marker away.
10. **The API surface:** status codes for propose (new versus duplicate), the request bodies for approve and reject (role, approver id), and the JSON shape of `GET /actions/{id}` (state, attempts, audit).
11. **Whether `audit_log` is append-only by grant** (`REVOKE UPDATE, DELETE`) or only by convention.
12. **Fault-switch semantics in `FakeCrm`:** one-shot or sticky, and whether "delay" means a delay after which the write still applies (needed for F2) or one after which it does not.

---

# Second pass (slice 2 code)

Adversary, pass 2, 19 Dec 2026. Target: branch `slice-2` (draft-2 schema, the fenced write pipeline, `transitions.record_outcome` shared by step 8 and the reconciler, the reconciler with its settle delay), read against `docs/DESIGN.md` draft 2 and the rulings of 19 Dec. After this pass: **109 passed, 18 xfailed, 0 failed** (`uv run pytest -rxX`). New tests: `tests/failures/test_second_pass.py` (S1 to S5, S7) and `test_findings.py::test_f5_overwrite_flag_has_an_audit_row` (S6). A marker naming `slice 2 fix` is a target for the Builder; the others name slice 3 or 4.

## Tests brought in line with draft 2

- **Case 14 and `test_f10_…[invalid]`:** a 422 with the exact `reason`, and no row.
- **Case 11 and the two-reaper test** use one record per action. `test_racing_workers_claim_one_action_per_record` keeps the F4 rule: five actions on one record, twenty racing claims, exactly one claimed, and the losers' `claim_count` untouched. Case 11 now passes on slice 2's ledger, so its marker is off.
- **Every refusal asserts its status and body:** F8 (both), F10's late approval, F15. Cases 9 and 15 are refusals that happen at the action's own step 5 (the undo guard, the old-diff approval), so they pin the HTTP status (201, 200) and the end state `stale`. A 404 satisfies neither. The slice 3 shapes the tests assume are listed at the top of `tests/failures/adversary.py`: approve → 200; late approve → 409 `approval_expired`; undo → 201, then 200 on a repeat, with `key_source = system`. The Builder adopts them or tells me.
- **Case 18's stand-in** has the adapter signature `read(record, reservation)`. It passes: the intent commits before the write.
- **F5:** `written` with `overwrote_edit` set passes; the missing audit row is S6.
- **F15:** an agent's `undo:<id>` key is an ordinary agent key, and a system row with the same key still fits the index (passes). That it does not become the system undo waits for slice 3.
- **Budget releases (ruling):** `test_f9_release_for_lack_of_budget_does_not_count_toward_the_cap`, strict xfail, slice 4.

## Where I disagree with the rulings

None outright. Three consequences the rulings do not cover yet:

1. **A budget release that does not count toward the cap also stops the backoff from growing.** `worker.backoff()` is `2 ** claim_count`. If a release leaves `claim_count` where it was, a tenant whose window is spent re-claims each waiting action every 1 to 2 s until its 24 h deadline: about 57,000 claims and 115,000 audit rows per action per day, for no work. Sequence: ledger `used = limit`; N actions `approved`; each worker run claims one, fails to reserve, releases it with `next_run_at = now() + 1..2 s`; repeat. Smallest change: a release for lack of budget sets `next_run_at` to when the window refills, or the claim skips a tenant whose window is spent. No test yet, since slice 4 picks the mechanism.
2. **F5's "undo offered" restores the wrong value.** I agree the action stays `written`. But `before_value` is the step-5 read, from *before* the rep's edit, so undo of a flagged write erases the rep's value a second time. This is S2.
3. **A 422 leaves no trace.** I agree on no row. But nothing then records what an agent tried: 400 proposals of `delete_everything` vanish. Smallest change: an `audit_log` row with `action_id` NULL, event `refused`, and the reason. This is a design choice, so there is no test.

For slice 3: `move()` sets a deadline only on entering `unknown`, so `pending_approval → approved` keeps the 72 h approval deadline. Approve must start the 24 h `approved` one.

## New findings, ranked

| # | Guarantee | Severity | Blocks slice 2 | One line |
|---|---|---|---|---|
| S1 | 1 | wrong write | **yes** | The settle delay is counted from the intent, but the worker may send up to `lease − timeout − margin` later (49 s at design defaults, 57 s on FakeCrm), longer than `settle_delay` (30 s). |
| S2 | 2 | wrong write (design, slice 3) | no | Undo of an `overwrote_edit` write restores the value from before the rep's edit. |
| S3 | 3 | stuck | **yes** | One exception other than `CrmError` in a read-back aborts the reconciler's whole run, on every run. |
| S4 | 3 | stuck | no | The "every 5xx is `unknown`" rule covers the write only; a 503 an adapter classes `permanent` on a read fails the action or pages a human. |
| S5 | 3 | stuck (bounded) | no | `unknown → approved` keeps the unknown's fresh deadline, so a retry resets the 24 h `approved` deadline. |
| S6 | 4 | lost audit | **yes** | `overwrote_edit` is set on the row, and no audit row records it. |
| S7 | 4 | cosmetic | no | The reaper's `unknown → needs_human` leaves the attempt `sending` forever. |

### S1. The settle delay runs from the intent, not from the send

**Breaks:** guarantee 1. It reopens F2.

**Where:** `reconciler.settle` waits for `attempts.started_at + timeout + settle_delay`, and `started_at` is the intent transaction's `now()`. `worker.process_claimed` step 7 sends whenever `time.monotonic() <= lease_ends − crm.timeout`, that is, at any time up to `lease − timeout` after the claim.

**Sequence** (design defaults: lease 60 s, timeout 10 s, settle delay 30 s):
1. W claims at T and commits its intent at T+1, so `started_at = T+1`.
2. W stalls for 40 s (a GC pause, CPU starvation, a paused VM). At T+41 the step-7 guard sees 19 s of lease left, which is at least 10, and sends.
3. The CRM accepts the request but is slow, and W's transport gives up at T+51: `unknown`.
4. The reconciler may settle from `started_at + 40 = T+41`, so at T+51 it reads the record untouched and requeues it (`not_applied`).
5. W2 claims, re-reads and writes. The original request lands, which it may do until T+81. One key has two writes; for a note, two notes.

The same holds when the reaper makes the `unknown` (lease expired with a `sending` attempt). The protection shrinks from `settle_delay` to `settle_delay − stall`, and to nothing once the stall exceeds it. The worker's guard admits stalls of up to 49 s.

**Smallest change:** make the two clocks agree. Either the worker sends only within a small margin of its intent commit (measured on the monotonic clock; past it, record `retryable`, which is then true), or the attempt stores the latest moment it may be sent (`lease_expires_at − timeout` at intent) and the reconciler waits until that plus `timeout + settle_delay`.

**Test:** `test_second_pass.py::test_s1_settle_delay_runs_from_the_send_not_from_the_intent`. It models a 45 s stall by moving `started_at` and the lease back 45 s. Run without its first assert, it ends with two entries in `crm.applied`.

### S2 (design). Undo of a flagged overwrite restores the pre-edit value

**Breaks:** guarantee 2. Slice 3.

**Sequence:** the agent read v1 (Jan). Step 5 re-reads v1, so `before_value = Jan`. A rep types Jun (v2). Our write lands Feb (v3), and step 8 sets `overwrote_edit`. A reviewer sees the flag and clicks undo. The undo guard ("the field still equals Feb") passes and writes Jan. The rep's Jun is gone again, and Jan is a value nobody chose.

**Smallest change:** refuse undo of an `overwrote_edit` action (409 `overwrote_edit`) and leave the value to the reviewer. Where the CRM keeps field history, restore the value just before our write instead.

**Test:** `test_s2_undo_of_an_overwrite_does_not_restore_the_pre_edit_value`. It pins the 409 as a proposal.

### S3. One bad read-back stops all reconciliation

**Breaks:** guarantee 3, and through F4 it holds records.

**Where:** `reconciler.settle` catches only `CrmError`. `run_once` has no per-row guard and orders by `next_run_at`, and a failed settle does not move `next_run_at`.

**Sequence:** unknown A (deal-1) is the oldest. A's read-back raises `ValueError`: an adapter met an HTML 502 page where it expected JSON. A `KeyError` from `ADAPTERS[row["crm"]]` for an unregistered adapter does the same. `run_once` raises; `main` logs it, sleeps 5 s and runs again, and A comes first again. No unknown behind A is ever read back. Each reaches its 24 h deadline and goes to `needs_human`, and until then each blocks its record (F4), so every new action on those records waits as well.

**Smallest change:** in `run_once`, catch `Exception` per row, log it and go on. The row stays `unknown`, and its deadline is the backstop.

**Test:** `test_s3_one_bad_read_back_does_not_stall_the_other_unknowns`.

### S4. The 5xx rule is enforced on writes only

**Breaks:** guarantee 3, and the ruling of 19 Dec (every 5xx is `unknown`, with no adapter exception).

**Where:** step 7 maps `status >= 500` to `unknown` whatever class the adapter gave. Step 5 and `reconciler.settle` trust the class.

**Sequence:** an adapter returns `CrmError("permanent", status=503)` for a gateway's 503 on a GET. At step 5 the action goes `failed`. At read-back it goes `needs_human` through the "record deleted" edge and pages a person.

**Smallest change:** apply the rule once, where every caller passes: `CrmError.__init__` sets `error_class = "unknown"` when `status >= 500`. The special case in step 7 can then go.

**Test:** `test_s4_a_5xx_on_a_read_is_never_permanent`.

### S5. A retry through `unknown` resets the `approved` deadline

**Breaks:** guarantee 3 as ruled (24 h, not reset by a retry). Severity: stuck, bounded.

**Where:** `transitions.move` sets `deadline_at` only on entering `unknown` and otherwise keeps it, so `unknown → approved` keeps the unknown's deadline.

**Sequence:** proposed at T, with its deadline at T+24h. Sent at T+20h, it times out: `unknown`, deadline T+44h. Reconcile finds it not applied: `approved`, still with deadline T+44h. Each such pass adds up to 24 h, so with the claim cap the approved wait can last about five days.

**Smallest change:** keep the approved deadline in its own column, set once, and restore it on `→ approved`.

**Test:** `test_s5_retry_through_unknown_keeps_the_approved_deadline`.

### S6. The overwrite flag has no audit row (F5)

**Breaks:** guarantee 4. Severity: lost audit.

**Where:** `record_outcome` passes `overwrote_edit` to `move`, which sets the column. The audit row for `claimed → written` carries only `{attempt, status}`, and `audit.DETAIL_KEYS` has no `overwrote_edit`.

**Sequence:** a rep's edit is overwritten. The review list, a query on the mutable `actions.overwrote_edit`, shows it. An operator then clears the flag after review, or a later bug resets it, and the append-only log never said that a person's value was overwritten.

**Smallest change:** add `overwrote_edit` to `DETAIL_KEYS` and pass it in the `written` audit row (or write a separate `overwrote_edit` event in the same transaction).

**Test:** `test_findings.py::test_f5_overwrite_flag_has_an_audit_row`.

### S7. `needs_human` at the deadline leaves the attempt `sending`

**Severity:** cosmetic (the attempt row is false).

**Where:** the reaper's deadline sweep calls only `move`; only `record_outcome` finishes attempts.

**Sequence:** W dies after its intent, and the reaper makes the action `unknown`. The reconciler cannot settle it within 24 h (no budget, or a 401), so the reaper moves it to `needs_human`. `GET /actions/{id}` then shows a terminal action whose attempt is still `sending`.

**Smallest change:** at the `unknown` deadline, finish the open attempt as `unknown` in the same transaction.

**Test:** `test_s7_unknown_past_its_deadline_closes_its_attempt`.

## What I attacked and found holding

- **Compare-and-set:** the code writes `actions` in three places (`worker.claim`, the intent bump, `transitions.move`), and each is a compare-and-set with its audit row in the same transaction. The claim holds its row through `FOR UPDATE SKIP LOCKED`; the other two check `row_version`.
- **Intent before write:** the intent fence (`row_version` plus `lease_expires_at > clock_timestamp() + timeout + 1`) is the statement that locks the row, and the attempt insert is in the same transaction, which commits before `crm.write` because the `with` block closes first. Case 18 passes.
- **Reaper against intent:** the reaper locks the row before it reads attempts. A racing intent either committed first (the reaper sees it and moves to `unknown`) or waits and then finds `row_version` moved, and sends nothing.
- **Attempts left `sending`:** only two paths do it. Either the worker died or lost its row (the action stays `claimed` until the reaper makes it `unknown`), or S7.
- **Reconciler:** it holds the row lock across its read-back and decides with a compare-and-set. A reconciler whose connection dies cannot commit, so the F6 test passes.
- **The partial unique index matches the design:** `claimed` and `unknown` are the only states in which a write may still land. `stale` (indeterminate) and `approved` (not applied) are reached only after the settle delay, so S1 is the only hole in it.
- **Refused claims:** `worker.claim` turns the index's `UniqueViolation` into "nothing claimed", and a refused claim does not count toward the cap.

## Status of F1 to F15 against the slice 2 code

| # | Status | Note |
|---|---|---|
| F1 | closed in code | Intent fenced on row version and lease in one statement; the reaper locks first; step 7 does not send past `lease − timeout`. |
| F2 | partly closed | The settle delay exists but is counted from the intent (S1). |
| F3 | closed in code | At step 7, any status ≥ 500 and any exception other than `CrmError` is `unknown`. Reads do not apply the rule (S4). |
| F4 | closed in code | Partial unique index on `(tenant_id, crm, record_id)` for `claimed`/`unknown`; the claim skips such records; a violation means no claim. |
| F5 | partly closed | The version check and the `overwrote_edit` flag work; no audit row (S6); undo of the flagged write restores the wrong value (S2, slice 3). |
| F6 | closed in code | Compare-and-set on `row_version` for every transition; the reconciler holds the row lock. |
| F7 | closed in code | Lease, deadlines, `next_run_at` and `started_at` all come from the database clock; the worker tracks its lease on a monotonic clock started before the claim. |
| F8 | closed in code | `payload_hash` covers crm, kind, schema version, record, payload, `read_version` and mode; a mismatch is a 409 with `existing_id`. |
| F9 | closed in code | `claim_count` rises in the claim transaction, and every requeue fails at the cap. It over-counts budget releases, a gap you ruled for slice 4. |
| F10 | partly closed | Deadlines, the reaper sweep, read-back 404 → `needs_human`, no `proposed`. Still open: refusing a late approval (slice 3), S5, and the 401 and 429 pauses (slice 4). |
| F11 | open | Slice 4: reservations count straight into `used`, so a crash leaks them. |
| F12 | closed in code | The reconciler reserves one unit per read-back, and every adapter call spends a unit. Approval-page reads are slice 3. |
| F13 | partly closed | Before and after values are stored at intent, and one `record_outcome` serves both paths, so a reconciled write keeps its undo record. Auditing a tenant pause is slice 4. |
| F14 | closed in code | A third value settles `stale`, with the attempt left `unknown` and the event `indeterminate`. |
| F15 | closed in code | `key_source` is in the unique index, and agents cannot set it (422). The undo endpoint (slice 3) must insert `system`. |

Of the twelve unspecified items in pass 1, draft 2 and `docs/INTERFACES.md` settle 2, 4, 5, 11 and 12. Item 6 (alarms: no slice owns case 16, marked slice 4 here) and item 7 (who may approve) are still open.

---

# Third pass (slice 3 code)

Adversary, pass 3, 19 Dec 2026. Target: branch `slice-3` at 33de1e6 (risk tiers, approve and reject, the approval queue, undo as a system-keyed action, the reconciler's fix for an unfound note on a deleted record). Before this pass: 146 passed, 6 xfailed. After: **152 passed, 21 xfailed, 0 failed** (`uv run pytest -rxX`). New tests: `tests/failures/test_third_pass.py`, with T1 to T8 (15 new xfails, all `slice 3 fix`) and six attacks that held. A marker naming `slice 3 fix` is a target for the Builder before the pull request opens.

The theme of this pass is the one the external reviewer found last round: rules that hold only because every test runs one tenant in one process. T2 (host calls are not scoped by tenant) and T3 (the API process has no CRM adapter, so no approver is ever shown a "before") are both of that kind.

## The seven markers the Builder removed

All seven pass for the right reason. I changed the helpers so they now pass through the real path: `approved()` and `request_undo()` open the queue and approve over HTTP (`request_undo` used to approve undos by SQL, which skipped `decide` entirely). `approve_sql` stays only for F4, which approves from inside a CRM hook.

| Test | Right reason? | Note |
|---|---|---|
| case 9, undo after the rep changed the field | yes | Today the undo's step-5 version check. After T4 the field guard refuses it instead; the test stays valid. |
| case 10, undo requested twice writes once | yes | Parent row lock, then lookup by system key. Sequential; `test_undo_requested_at_once_makes_one_undo` covers ten at once. |
| case 15, approval on an old diff is void | yes | Now opens the queue first, which shows `before_version` 2 against `read_version` 1, then approve (200) and step 5 `stale`. |
| F10, late approval refused and swept | yes | `decide` checks `deadline_at` under the row lock, before the role; the reaper rejects. |
| F13, reconciled write can be undone | yes | The read-back's version becomes `crm_version_after`; the undo writes `before_value`. T1 is the same path with an edit in the gap. |
| F15, agent cannot squat an undo key | yes | The undo looks up `key_source = 'system'`. |
| S2, undo of an overwrite refused | yes, for the worker's flag | T1 is the same hole through the reconciler. |

Other test changes: F11 and F12 give budget after the approval, since the queue's read now costs a unit. Every host call in `tests/failures/` sends `tenant_id` as a query parameter, which slice 3 ignores, so T2's fix will not break them.

## Ranked

| # | Guarantee | Severity | Before the PR | One line |
|---|---|---|---|---|
| T1 | 2 | wrong write | **yes** | S2 again, through the reconciler: a write settled with an unattributed edit can be undone, which restores the value from before a rep's edit. |
| T2 | step 2, Limits | unauthorised action | **yes** | Host routes take an action id and no tenant, so a call for tenant-b's manager approves, rejects or undoes tenant-a's action; the queue lists every tenant by default. |
| T3 | step 2 | unauthorised action | **yes** | Approve never checks that the diff was shown, and outside tests the API process has no adapter, so every approval is given against `before: null`. |
| T4 | 3 (ruling) | stuck (undo lost) | **yes** | An edit to another field makes the undo `stale` for ever; the ruling says it applies while the field holds `after_value`. |
| T5 | 3 | stuck (undo lost) | yes (small) | An undo that ended without writing (rejected, expired, failed) is returned on every later request, so the parent can never be undone. |
| T6 | 4 | lost audit | yes, with T2 | The undo request's audit row says actor `host`; who asked for the CRM change is not recorded. |
| T7 | 4 | lost audit | no | A proposal refused by FastAPI's envelope check (a forged `key_source`, `parent_action_id` or `crm`) leaves no audit row, though the design audits every invalid proposal. |
| T8 | — | cosmetic | no | An undo's approval stores evidence `{"source": null, "quote": null}`; INTERFACES.md says null. |

### T1. A reconciled write over a rep's edit can be undone to the pre-edit value

**Breaks:** guarantee 2. It reopens S2.

**Where:** `actions.undo` refuses only `parent.overwrote_edit`. `transitions.record_outcome` sets that flag only when `settled_by == "worker"`; for the reconciler it writes `unattributed_edit` into the audit detail and nothing on the row.

**Sequence:**
1. The agent reads v1 (close date Jan) and proposes Feb; it is approved. Step 5 reads v1, so `before_value = Jan`.
2. A rep types Jun (v2). Our Feb lands over it (v3), and the answer is lost: `unknown`.
3. The reconciler reads v3 with the field at Feb: `written`, `settled_by = reconcile`, `unattributed_edit` in the audit, `overwrote_edit` false.
4. Someone asks for an undo: 201, payload Jan, `read_version` 3. The approver is shown "Feb → Jan" and nothing about Jun, and approves.
5. The undo's step 5 sees v3 and writes Jan. The rep's Jun is lost a second time, and Jan is a value nobody chose.

**Smallest change:** in `undo()`, refuse with 409 (`unattributed_edit`, or reuse `overwrote_edit`) when the parent's `ok` attempt has `crm_version_after ≠ parent.read_version + 1`. That one check covers S2 and T1, whoever settled the write. It also refuses the case where the other edit came after ours on another field; a read-back cannot tell the two apart, so a person decides, as S2 ruled.

**Test:** `test_t1_undo_of_a_reconciled_write_over_a_reps_edit_does_not_restore_the_pre_edit_value`.

### T2. Host calls are not scoped by tenant

**Breaks:** approval authority (step 2), and the design's own trust model: "Airlock trusts the host application to say who the tenant, the agent and the approver are". The host has no way to say the tenant.

**Where:** `api.py`: approve, reject and undo take only the action id; `Approver` has no tenant. `approvals.decide` and `actions.undo` look the action up by id alone. `approvals.pending` lists every tenant when `tenant_id` is missing. One `AIRLOCK_HOST_KEY` serves every tenant.

**Sequence:**
1. The host is one multi-tenant product. A manager of tenant-b sends an approval for an action id belonging to tenant-a: a leaked or shared link, or a routing bug in the host.
2. Airlock answers 200 and tenant-a's amount change goes to the worker. Undo and reject behave the same; the probe for this pass made an undo of tenant-a's write from a call that named tenant-b.
3. Separately, `GET /approvals/pending` with no parameter returns every tenant's diffs (CRM values) and evidence (lines from customer emails).

Every test ran as tenant-a, which is how this got through.

**Smallest change:** every host route takes a **required** `tenant_id` query parameter (the queue already has it, as optional). `decide` and `undo` look the action up with `WHERE id = %s AND tenant_id = %s` and answer 404 `not_found` otherwise, so they do not confirm that an id exists in another tenant. The queue refuses a missing `tenant_id` with 422. The same check on `GET /actions/{id}` would close the gap that DESIGN.md Limits leaves open ("per-tenant access control on reads is not built"); it is one line in the same change, and the reviewer flagged tenant scoping last round.

**Tests:** `test_t2_a_host_call_for_one_tenant_cannot_act_on_another_tenants_action`, `test_t2_the_queue_never_lists_two_tenants_at_once`.

### T3. An approval is accepted without the diff ever being shown

**Breaks:** step 2, "The approver sees the before/after diff".

**Where:** `approvals.decide` never looks at `approvals.before_version`. `approvals.read_before` needs `ADAPTERS[(tenant, crm)]` in the **API process**. Nothing in `airlock` registers adapters there: only the tests and `scripts/feed_actions.py` fill `ADAPTERS`, each in its own process, and `uvicorn airlock.api:app` starts with it empty. The demo script approves every action without opening the queue at all.

**Sequence:**
1. An agent proposes amount 900000 on a deal at 50000 (read at v1).
2. In a real deployment the queue shows "amount: null → 900000": there is no adapter, or no budget, or the CRM returned an error. Or the host calls approve without showing the queue, as the demo does.
3. A manager approves; the worker writes 900000 over a value nobody was shown.

The tests pass only because the test process and the API share one `ADAPTERS` dict.

**Smallest change:** (1) `decide` refuses approve with 409 `diff_not_shown` while `before_version` is null. Reject stays allowed, since refusing is safe. Check in this order: `not_found`, `not_pending_approval`, `approval_expired`, `role_not_allowed`, then `diff_not_shown`. `test_f10_late_approval_is_refused_and_swept` expects `approval_expired` for an expired action, whose "before" the queue never reads. (2) The API process registers its adapters at startup, from the same place the worker and reconciler use (e.g. one `register_adapters()`). Otherwise the queue's read can move into a job in the worker process. Without (2), (1) makes every update unapprovable in production, which at least fails closed.

**Tests:** `test_t3_an_approval_without_the_diff_shown_is_refused[never]`, `[read_failed]`.

### T4. Ruling: an undo applies while the field still holds the parent's `after_value`

**Breaks:** the ruling of 19 Dec, and through it guarantee 3 for undo. Severity: stuck (the undo is lost, nothing hangs).

**Where:** worker step 5 compares `current.version` with `read_version` for every kind, and an undo's `read_version` is the version the parent's write produced.

**Sequence:** A is written (Feb, v2). A rep edits the amount (v3). An undo of A is requested and approved; its step 5 sees v3 ≠ v2 and it ends `stale`. With T5, A can then never be undone.

**Smallest change:** at step 5, an undo checks each field it writes against the parent's `after_value`, not the record version. Then the version step 5 accepted must replace `read_version` in the three later checks, or the fix does not hold:
- the conditional write's `expected_version` (otherwise a CRM with conditional writes refuses the undo with 412);
- step 8's F5 check `version_after ≠ read_version + 1` (otherwise every such undo is flagged `overwrote_edit`);
- the reconciler's "untouched" check `record.version == read_version` (otherwise an undo that timed out unsent settles as `indeterminate`/`stale` instead of `not_applied`).

Store that version on the attempt (e.g. `attempts.expected_version`). For every action other than an undo it equals `read_version`, so the three checks keep one code path.

**Tests:** `test_t4_undo_applies_after_an_edit_to_another_field[plain]`, `[conditional]`, `test_t4_undo_that_timed_out_after_an_edit_to_another_field_is_retried`. Each catches one of the partial fixes above.

**Does the ruling open a hole?** No. For an undo the approver is shown exactly "field: `after_value` → `before_value`", and the field guard checks exactly that. What other fields hold was never part of what they approved. The race with a new agent action on the same record stays closed by the one-in-flight rule plus each side's own guard (`test_an_undo_and_a_new_agent_action_on_the_same_record_do_not_both_write`). One residual: comparing field values needs the adapter to return a value in the form Airlock wrote it (a date as `2027-02-15`, not a timestamp). If it does not, the guard fails closed (`stale`), which is safe. The reconciler already depends on this.

### T5. A dead undo blocks every later undo of its parent

**Breaks:** guarantee 3 in effect. Undo is lost, not hanging.

**Where:** `actions.undo` returns any existing `undo:<parent>` row, "whatever happened to it" (INTERFACES.md).

**Sequence:** an undo is requested on a Friday and nobody approves it within 72 h, so the reaper rejects it. On Monday the request answers 200 with the rejected row. The same happens after a misclick reject, an undo `failed` at its 24 h `approved` deadline (budget spent, workers down), or `stale` from a rep's edit that was later reverted. The parent can never be undone through Airlock.

**Smallest change:** return the existing undo only while it is live (`pending_approval`, `approved`, `claimed`, `unknown`) or ended `written` or `needs_human` (it may have landed, so a person decides). After `rejected`, `stale` or `failed`, insert a new undo keyed `undo:<parent>:<n>`; the parent row lock already serializes requests. Also make `record_outcome`'s move to `undone` require the parent to be `written`, so two undos of one parent can never both move it.

**Tests:** `test_t5_a_dead_undo_does_not_block_undo_for_ever[rejected]`, `[expired]`.

### T6. Who asked for an undo is not recorded

**Breaks:** guarantee 4 (the actor of a state change).

**Where:** `api.undo_action` ignores its body; `actions.undo` audits `actor = "host"`.

**Sequence:** an undo is requested and later approved, and it writes to the CRM. The audit says who approved it, but not who asked for it.

**Smallest change:** the undo body is `{"user_id"}` (like `Approver`, without the role), and the `undo_requested` row has actor `user:<user_id>`. Do it in the same change as T2.

**Test:** `test_t6_undo_request_records_who_asked`.

### T7. An envelope-level 422 is not audited

**Breaks:** guarantee 4 and DESIGN.md: "An invalid proposal gets a 422 and no action row; an audit row records the reason."

**Where:** `Proposal` has `extra="forbid"` and `crm: Literal["fake"]`, so FastAPI refuses these before `propose()` runs, and the refused-proposal audit never runs either. INTERFACES.md documents the envelope 422 as FastAPI's own, without an audit row.

**Sequence:** an agent sends `key_source: "system"` (reaching for F15's namespace), a `parent_action_id`, or `crm: "salesforce"`. It gets a 422, and nothing anywhere records the attempt.

**Smallest change:** a `RequestValidationError` handler for `POST /actions` that, when the body carries a string `tenant_id`, writes the same `refused` row with reason `invalid_envelope` and no agent text. Not blocking.

**Test:** `test_t7_a_forged_envelope_leaves_an_audit_row[key_source]`, `[parent_action_id]`, `[crm]`.

### T8. An undo's approval evidence is not null

**Severity:** cosmetic. `open_approval` stores `{"source": null, "quote": null}` for an undo; INTERFACES.md says null. Fix the code, or change the doc and tell me so I can change the test. **Test:** `test_t8_undo_approval_evidence_is_null`.

## What I attacked and found holding

- **Host key:** all four host routes come from one router with the `host_only` dependency. The key is read per request and compared in constant time, and every route is closed when no key is set. Agents have no route that changes a decision, cannot propose kind `undo`, and cannot set `key_source` or a parent.
- **Role against tier:** `required_role` is fixed on the approval when the action is created, from the tier of the validated payload's keys. `extra="forbid"` means the keys are exactly what `crm_change` sends, so a payload cannot be shaped to tier an amount change as a note. An undo's tier comes from the fields it writes: an amount undo needs a manager (`test_an_undo_of_an_amount_needs_a_manager`).
- **Decisions:** `decide` locks the row, so ten racing approves and rejects give one 200 and nine 409s, with the approval row, the state and the audit row agreeing (`test_racing_decisions_one_wins_and_the_record_agrees`). Against the reaper: the reaper skips a locked row, and a `decide` that waits re-reads the row and gets `not_pending_approval`.
- **Approval bound to `read_version`:** the payload, record and `read_version` are never updated, and versions only rise. So whenever the "before" shown is stale, step 5 voids the approval. Only a "before" that was never shown slips through (T3).
- **Undo:** ten requests at once make one undo with one audit row. Undo is refused while the parent is `claimed` or `unknown`. An undo racing a new agent action on the same record: one writes, the other goes `stale`. An undo whose answer is lost and which the reconciler later settles moves its parent to `undone` in the same transaction, with an `undone` audit row from the reconciler.
- **The reconciler fix:** a note's read-back reserves 2 units (the marker search, then a read), and both calls spend from that reservation. A 404 settles as `gone` and goes to `needs_human`. Cost: when the marker is found, the second unit stays counted in slice 2's ledger, where `used` only grows. Slice 4's reservation rows should give the unused unit back.
- **Audit:** every new transition is audited in its own transaction: approve and reject (actor `user:<id>`, detail `role`), `undo_requested`, `undone` (detail `undo_action_id`), and the reaper's expiry of an approval (`deadline_passed`).
- **Slices 1 and 2:** nothing is broken. The whole suite passes through the real approve endpoint, and approval starts the 24 h `approved` deadline without disturbing S5.
- **Noted, no test:** an undo of an undo (a redo) is allowed and needs approval like any change. Its grandparent stays `undone` although the grandparent's value is back; the audit chain shows the sequence, so this is cosmetic.

## Status of F1 to F15 and S1 to S7 against the slice 3 code

| # | Status | Note |
|---|---|---|
| F1 | closed in code | Unchanged since slice 2. |
| F2 | closed in code, limit stated | The sender's settle wait is stored on the attempt. A stall after the send check, on a CRM without a conditional write, is the documented limit (`test_s1_limit_*`). |
| F3 | closed in code | |
| F4 | closed in code | It also serializes an undo against a new agent action on the same record. |
| F5 | closed in code for the worker | Flag, audit row, and undo refused (S2). The reconciler path is T1. |
| F6 | closed in code | |
| F7 | closed in code | Approval deadlines come from the database clock as well. |
| F8 | closed in code | |
| F9 | closed in code | A release for lack of budget still counts toward the cap (slice 4). |
| F10 | partly closed | A late approval is refused and swept (slice 3). Still open: the 401 and 429 pauses (slice 4). |
| F11 | open | Slice 4. |
| F12 | closed in code | The queue's read is reserved. But outside tests that read never happens (T3). |
| F13 | partly closed | A reconciled write can be undone, but not safely after a gap (T1). Auditing a tenant pause is slice 4. |
| F14 | closed in code | |
| F15 | closed in code | Undo inserts `key_source = 'system'`; an agent's `undo:<id>` stays an ordinary agent key. |
| S1 | closed in code, limit pinned | |
| S2 | closed for the worker's flag | T1 reopens it through the reconciler. |
| S3 | closed in code | |
| S4 | closed in code | |
| S5 | closed in code | |
| S6 | closed in code | |
| S7 | closed in code | |

Of the unspecified items in pass 1, item 7 (who may approve) is now settled by the host key and the roles, apart from T2 and T3. Item 8 (undo preconditions) is settled: undo needs a `written` parent, and the parent moves to `undone` in the undo's step-8 transaction. Item 6 (alarms) is still unassigned; case 16 is marked slice 4.

---

# Fourth pass (slice 4 code)

Adversary, pass 4, 19 Dec 2026. Target: branch `slice-4` at 36dcaf4 (ledger windows with reservation rows under a per-(tenant, CRM) advisory lock, step 4's bounded wait and release, 429 and auth pauses with `POST /budget/unpause`, `alarms.check()`, the `read_before` fix). Before this pass: 206 passed, 1 xfailed. After: **210 passed, 15 xfailed, 0 failed** (`uv run pytest -rxX`). New tests: `tests/failures/test_fourth_pass.py`, with U1 to U9 (14 new xfails, all `slice 4 fix`) and four attacks that held. The external reviewer has found budget spent on calls whose result was thrown away, and time checks made before a lock wait; slice 4 is all budget, so that is where this pass looked hardest.

## The five markers the Builder removed

| Test | Right reason? | Note |
|---|---|---|
| case 12, a 429 pauses the tenant, others go on | yes | The claim skips a paused tenant and `reserve` refuses it; with neither gate, the drain would call deal-1. Its last assert read `paused_until > now()`, which a 1 s pause can fail on a slow machine; it now checks the `paused` audit row. |
| case 13, a 401 stops the queue | yes | a1 fails on the read's 401, the auth pause holds a2, and no call follows. |
| case 16, zero successes and zero errors alarm | yes | No worker ran, so there are no errors; three actions due for two hours. |
| F9, a release for lack of budget is not counted | **weak**, now fixed | The release calls `move()`, never `requeue()`, which is the only place the cap is checked, so `approved` held even if every release had counted. Now also asserts `claim_count == 0`. Passes. |
| F11, a crashed reservation comes back | yes today, **changed for ruling 1** | Under ruling 1 a dead claim's units count until the window ends, so retrying in the same window must fail. The test now ends the lease properly (lease and reservation together, `lease_runs_out`) and rolls the window before retrying: F11's real concern, no leak past the window. It passes today and under a ruled fix (checked with a throwaway `_try_reserve` that counts dead rows, loaded from a pytest plugin outside the repo). |

Tidied in my files: the unused `pending` imports in `test_failure_cases.py` and `test_findings.py`; `give_budget` no longer writes `reserved`, and it now also resets `window_start` and `window_seconds` (it kept the existing row's window, so a test asking for a one-second window got the fixture's hour).

## The three rulings

**1. A reservation whose claim ended without a release counts as spent.** Tested as U1. I agree with it. It holds only if the fix gets these right; each is a sequence a partial fix leaves open:
- **The re-claim path.** A worker dies after its re-read; the lease ends; the reaper requeues; the action is claimed again. The old row is then dead twice: by time and by `lease_epoch`. A fix that counts expired rows but still deletes rows whose action was claimed again gives the units back. U1's `[read]` variant goes through this path.
- **Which window.** Count a dead row in the window it died in. A row made before a rollover and dying after it must count in the new window; a row that died before the current window began must be dropped, or F11 comes back (the rewritten F11 checks this).
- **Holders with no lease.** The reconciler and the approval queue hold units for `HOLD_SECONDS`, and a process that dies after its call gives them back the same way. The ruling names a claim's lease only. I would extend it to every reservation; U1's reconciler test is marked to pass only if you do. `tests/integration/test_budget.py::test_a_reservation_never_given_back_stops_counting_when_it_expires` asserts the opposite, and it would keep passing only because it dates the expiry a second before its own window began.
- **The cost, accepted.** A crash loop now burns two units per claim for the rest of the window. The claim cap bounds that at 10 units per action; 100 poison actions burn 1000 and, on a daily window, starve the tenant until the next day, with `no_successes` as the only signal. A slow worker that was not dead, and releases late, adds its spent units on top of those already counted: an over-count, which is safe. `release` must never subtract.

**2. New tenants.** Nothing creates a ledger row. `grep` finds one insert outside the tests: `scripts/feed_actions.py`, which writes the row by SQL as the operator would. So a tenant onboarded after `0004`, or one that existed in slice 3 but had no actions when `0004` ran, is never served. Its notes sit `approved` for 24 h and fail. Its updates can never be shown, since the queue cannot reserve the read, so they cannot be approved, and are rejected after 72 h. For the first hour nothing at all is reported; then `alarms.check()` says `no_successes`, which does not say why. That is U4.

**3. Migrations are not atomic.** Half of this holds: each file and its `schema_migrations` row already run in one transaction, so a file that fails part way leaves none of its statements (pinned by `test_a_migration_that_fails_part_way_leaves_none_of_its_statements`). What does not hold is the bookkeeping around it. `ALTER TABLE schema_migrations ADD COLUMN checksum` and the backfill of missing checksums run in autocommit before any file, so a run whose first file fails leaves both behind. That is U6.

## Ranked

| # | Guarantee | Severity | Before the PR | One line |
|---|---|---|---|---|
| U1 | 5 | budget overrun | **yes** | Ruling 1: a claim that dies after its calls gives its units back when its lease ends, so one window admits more calls than the limit. |
| U2 | 5 | budget overrun | **yes** (small) | The pause is checked at the claim and the reservation only: a worker that reserved before a 429 or 401 still writes, and on a 401 the action fails instead of waiting for the operator. |
| U3 | 5 | budget overrun (design) | no, needs a ruling | A fixed window admits the whole limit at the end of one window and again at the start of the next: twice the limit to a CRM whose window is not Airlock's. |
| U4 | 3 | stuck action | **yes** | Ruling 2: nothing creates a ledger row, so a new tenant is never served and nothing says why for an hour, then only `no_successes`. |
| U5 | 3 | stuck action | **yes** (small) | An action released because of a pause waits for the window to refill: a 1 s 429 on a daily window holds it until its deadline, and a lifted auth pause still leaves it waiting. |
| U6 | — | cosmetic | **yes** (ruled) | Ruling 3: a migrate run that fails leaves the checksum column and a recorded checksum behind. |
| U7 | 4 | cosmetic | no | `alarms.check()` records an alarm on every call: two schedulers or a restart record one window two or three times. |
| U8 | — | cosmetic | no | Work still in flight counts as work that failed: a quiet tenant alarms while its one action is being written. |
| U9 | 5 | cosmetic (budget spent on an unused answer) | advisable, small | Step 5 re-reads the record for a note and uses nothing from the answer: every note costs two units for one write. |

### U1. A claim that dies after its calls gives its units back (ruling 1)

**Breaks:** guarantee 5. The window overruns the CRM's limit, which is what causes 429s.

**Where:** `budget._try_reserve` deletes a row once `expires_at` (the claim's lease end) has passed, or once its action has a new `lease_epoch`, and gives nothing to `used`. Only `release()` adds spent calls, and a worker that dies never gets there. `release()`'s own ponytail comment names the ceiling.

**Sequence** (limit 2 per window, two notes):
1. W1 claims note 1 and reserves 2. It re-reads (call 1) and writes (call 2), then dies before `release()`.
2. The lease ends; the reaper moves note 1 to `unknown`.
3. W2 claims note 2. The dead row is deleted, `used` is still 0, and 2 units are free: W2 re-reads and writes. That makes 4 calls in a window of 2.

In the `[read]` variant W1 dies after its re-read; the reaper requeues note 1, note 2 takes the freed units, and the window ends at 3 calls. In the reconciler variant the reconciler searches for the marker and reads (2 calls), commits, and dies before its `finally`; after `HOLD_SECONDS` a worker gets both units again.

**Smallest change:** when `_try_reserve` deletes a dead row (expired, or its action claimed again), add its units to `used` if it died inside the current window (`least(expires_at, t) >= window_start`), and drop it otherwise. A late `release()` of such a row then over-counts, which is safe. Do the same for rows with no lease if you extend the ruling. INTERFACES' Budget paragraph and the ponytail note change with it.

**Tests:** `test_u1_a_worker_that_dies_after_its_calls_does_not_give_its_units_back[write]`, `[read]`, `test_u1_a_reconciler_that_dies_after_its_read_back_does_not_give_its_units_back` (conditional on extending the ruling). A throwaway `_try_reserve` doing the above turns all three into passes and keeps F11 and the rest of the suite green.

### U2. A pause does not stop a worker that already reserved

**Breaks:** guarantee 5 in effect, and INTERFACES' "While paused, … no worker, reconciler or queue view calls its CRM".

**Where:** `worker.claim` and `budget._try_reserve` check `paused_until`; steps 5 to 7 never do.

**Sequence:**
1. W1 claims note 1, reserves, and re-reads deal-1.
2. Meanwhile W2's call for the same tenant gets a 401 (the credentials were revoked), and `pause_on` pauses the tenant until an operator lifts it.
3. W1 commits its intent and writes. The CRM answers 401, and note 1 goes `failed`. Had W1 checked the pause, note 1 would have waited for the operator and then been written.

With a 429 the same write goes into the rate limit and earns another 429. With twenty workers in flight when the first 429 lands, that is up to nineteen more calls into it.

**Smallest change:** in step 6's intent transaction (the row is already locked), check the ledger's `paused_until > clock_timestamp()`. If the tenant is paused, release the action as step 4 does (`approved`, not counted, back when the pause ends) and send nothing.

**Test:** `test_u2_no_write_goes_out_after_the_tenant_is_paused`.

### U3 (design). A fixed window admits twice its limit across a boundary

**Breaks:** guarantee 5 against any CRM whose window is not Airlock's. Salesforce counts its daily API limit over a rolling 24 h, and no CRM starts its window when Airlock's `_hold` happens to roll one.

**Sequence:** limit 2 an hour. Two calls in the last second of a window, then the window rolls (`_hold` sets `used = 0`), then two more calls. That is four calls within about two seconds on a limit of two an hour.

**Smallest change:** a ruling. Either document that `call_limit` is set to half the CRM's rolling limit, or make the window slide. A two-bucket sliding counter (this window's `used` plus the previous window's, weighted by the overlap) is one extra column and no extra writes.

**Test:** `test_u3_no_stretch_of_one_window_admits_more_than_the_limit`.

### U4. A new tenant is never served, and nothing says why (ruling 2)

**Breaks:** guarantee 3 in spirit. Every wait still has a deadline, but the wait has no owner who can end it, and it ends in `failed` or `rejected` without saying why.

**Where:** nothing in `airlock/` inserts into `budget_ledger`. `0004` backfills only (tenant, CRM) pairs that had actions when it ran. `alarms.check()` sees a missing row only as `no_successes`, and only for work that has been due for a whole window.

**Sequence:** a tenant is onboarded (its adapter registered) after `0004`. An agent proposes a note: 201, `approved`. No worker claims it, since the claim requires a ledger row. For an hour no alarm fires; then `no_successes` fires once an hour; at 24 h the reaper fails the note. An update proposed meanwhile shows `before: null` in the queue for ever, cannot be approved (`diff_not_shown`), and is rejected at 72 h. The same holds for a ledger row whose `call_limit` is below 2, the units every worker reserves.

**Smallest change:** a host route that sets a tenant's budget, upserting the ledger row and writing an audit row (`budget_set`, actor `user:<id>`) in one transaction under the tenant's advisory lock, and refusing a `call_limit` below one action's reservation. Plus a refusal at propose time (409 `no_budget`, audited as `refused`), which tells the agent at once for the cost of one indexed lookup; or, if you prefer to accept the proposal, an alarm of kind `no_budget` on the next `check()`. The shapes my tests assume are at the top of `tests/failures/adversary.py`; the tests accept any of the three signals.

**Tests:** `test_u4_an_operator_gives_a_new_tenant_a_budget_through_a_host_route`, `test_u4_a_tenant_with_no_budget_is_told_so_at_once[create_note]`, `[update_close_date]`.

### U5. An action released because of a pause waits for the window, not the pause

**Breaks:** guarantee 3. The action fails unsent.

**Where:** `worker.process_claimed` releases with `run_in = budget.refill_in()`, which is `greatest(window end, 429 pause end)`, whatever made `reserve` refuse. For an auth pause it drops `'infinity'` and returns the window end.

**Sequence:** a daily window (HubSpot's daily limit). W1 claims note 1. A moment later W2's call gets a 429 with `retry_after` 1 s, and the tenant is paused. W1's `reserve` sees the pause and refuses, so W1 releases note 1 with `next_run_at` at the window's end, 23 h 59 min away. Its 24 h `approved` deadline arrives at the same moment, so it fails, or squeaks through, after a one-second pause. With an auth pause the operator lifts it a few minutes later, and note 1 still waits out the window. This hits every worker that was waiting in step 4 when the pause landed, and a busy tenant has many.

**Smallest change:** `_try_reserve` says why it refused. The release then sets `next_run_at` to the pause's end for a 429, to now for an auth pause (the claim skips the tenant until it is lifted), and to the window's end only when the window is spent.

**Tests:** `test_u5_an_action_released_by_a_pause_waits_for_the_pause_not_the_window[429]`, `[401]`.

### U6. A failed migrate run leaves bookkeeping behind (ruling 3)

**Severity:** cosmetic (the leftovers are idempotent), but ruled.

**Where:** `migrate()` runs `ADD COLUMN IF NOT EXISTS checksum` and fills missing checksums in autocommit, before the per-file transactions.

**Sequence:** a database built by main's runner (`0001` recorded, no checksum column). The next file applied fails. The column is there, and `0001`'s checksum is recorded; the database is not as it was before the file that failed.

**Smallest change:** run that bookkeeping inside the transaction of the first file applied, or skip it when no file is pending.

**Test:** `test_u6_a_failed_migration_run_changes_nothing`.

### U7. One window's alarm is recorded on every call

**Where:** `alarms.check()` writes an audit row for each alarm it finds, every call; INTERFACES asks callers to call it about once per window.

**Sequence:** two alarm schedulers (two hosts, or one restarted) call `check()` at once, and one calls again a minute later: three `alarm` rows, and three pages once delivery exists, for one window.

**Smallest change:** take an advisory lock in `check()`, and skip recording a (tenant, CRM, kind) that already has an `alarm` row inside the window (still return it).

**Test:** `test_u7_one_window_is_alarmed_once`.

### U8. Work in flight counts as work that failed

**Where:** `alarms.NO_SUCCESSES` counts every `claimed` event in the window, including one whose worker is still on it.

**Sequence:** a quiet tenant writes one action an hour. `check()` runs while that action is claimed and before its write lands, and the last success was 61 minutes ago: it alarms, though nothing failed.

**Smallest change:** leave out actions still `claimed` under a live lease.

**Test:** `test_u8_work_in_flight_raises_no_alarm`.

### U9. A note's re-read is paid for and thrown away

**Severity:** cosmetic (no limit is broken), but it is the reviewer's "budget spent on calls whose result was thrown away".

**Where:** `steps_5_to_8` re-reads the record for every kind. A note has no `read_version` and no before value, so nothing in the answer is used. A 404, 401 or 429 comes back from the write the same way, with the same outcome.

**Sequence:** case 11's twenty workers on a budget of ten write five notes, not ten.

**Smallest change:** skip step 5 for a create, and reserve one unit for it.

**Test:** `test_u9_a_note_costs_one_call`.

## What I attacked and found holding

- **Arithmetic under concurrency.** Twenty workers on a limit of ten, with five records deleted so that some re-reads give a unit back: never more than ten calls, `used` ends equal to the calls made, and no reservation row is left (`test_twenty_workers_on_a_limit_of_ten_count_every_call_once`). `_hold` rolls the window under the advisory lock from a single clock reading, so two transactions cannot both roll it. A release after a rollover counts its calls in the new window (over-count, never negative). `used` goes back only at a rollover. Units are never returned twice: `release` deletes by id, and a dead row's late release only adds. A probe with a one-second window and twenty workers made 16 calls in 4 s, at most 5 in any one second: U3's boundary effect and nothing else.
- **The bounded wait** sleeps between tries outside any transaction. It holds neither the advisory lock nor the action's row (`test_a_worker_waiting_for_budget_holds_no_lock`). A waiter holds no units while it waits, since `reserve` is all or nothing, so two waiters cannot deadlock or livelock. The reconciler and the queue reserve without waiting while they hold a row lock; nothing that holds the advisory lock ever waits for a row lock.
- **Pauses.** They are per (tenant, CRM) (case 12) and never shortened. An unpause is scoped to the tenant it names (`test_an_unpause_for_one_tenant_leaves_another_tenants_pause`), answers 404 with no row, and is audited. `'infinity'` never reaches Python: every comparison is in SQL, and `refill_in` drops it with `nullif`. Any future `SELECT *` on `budget_ledger` would raise in psycopg, so an operator view must not select `paused_until` raw.
- **An auth pause lifted while a call is in flight.** If that call then answers 401, the tenant is paused again, with its own audit row. That is visible, the operator lifts it again, and the window is about twice the adapter's timeout. Not a finding.
- **Stored times compared after a lock wait.** `_hold` reads `clock_timestamp()` after the advisory lock; `decide` and `read_before` lock the row, then compare with `clock_timestamp()`. The claim, the reaper and the reconciler use `SKIP LOCKED`, so they never wait. Only two stored times come from a `now()` that may precede a wait: the `no_budget` release's `next_run_at`, and the `approved` deadline set by `decide`. Each is early by at most the wait, which is harmless.
- **Alarms.** An idle tenant raises none, nor does a tenant with a write in the window (the Builder's tests); errors play no part.
- **Migrations.** Each file is atomic with its bookkeeping row (`test_a_migration_that_fails_part_way_leaves_none_of_its_statements`).
- **Slices 1 to 3.** Nothing is broken; the whole suite passes. `read_before` now locks the action row, as `decide` and the reaper do, and checks state, deadline and "still unread" before it pays for the read.

## Status of F1 to F15, S1 to S7 and T1 to T8 against the slice 4 code

| # | Status | Note |
|---|---|---|
| F1–F8 | closed in code | Unchanged since slice 3. |
| F9 | closed in code | A release for lack of budget is no longer counted (F9's test now checks `claim_count`). |
| F10 | closed in code (2b46186) | The 429 and 401 pauses have owners: the pause's end, and `POST /budget/unpause`. A tenant with no ledger row is refused at propose (U4), and a release during a pause waits for the pause (U5). |
| F11 | closed in code (2b46186) | A crashed claim's units count until its window ends, then go (U1); F11's test passes with and without U1's fix, as it should. |
| F12 | closed in code | Worker, reconciler and queue all reserve. A note now reserves and spends one unit (U9). |
| F13 | closed in code | Pause and unpause are audited in their own transaction, with `crm` and `status` in the detail. |
| F14, F15 | closed in code | |
| S1 | closed in code, limit pinned | |
| S2–S7 | closed in code | |
| T1–T8 | closed in code | All of `test_third_pass.py` passes unmarked. |

Of the unspecified items in pass 1, item 3 (budget units) is now settled, apart from who creates a new tenant's ledger row (U4) and whether a note needs its re-read (U9). Item 6 (alarms) is settled by `alarms.check()`. Both are settled by 2b46186 (below).

## Status of U1 to U9 against the fixes (2b46186)

Suite: **232 passed, 2 xfailed, 0 failed** (`uv run pytest -rxX`). The two xfails are documented limits: U3 and S1.

U9 made three of my tests miss. A note is no longer re-read, and it costs one unit, so: U2's pause, injected into a note's re-read, was never reached; U1's worker variants on notes with a limit of 2 stayed within the limit even with the fix reverted; and U4's route test proposed before `PUT /budget`, which is now 409 `no_budget`. I rewrote all three:
- **U1, worker:** three variants, each on a limit of one action's worth: an update that dies after its write, one that dies after its re-read (only updates are re-read now), and a note that dies after its write (limit 1).
- **U2:** an update paused inside its re-read, and a note paused just after its reservation. In both, the worker must send nothing and leave the action `approved`.
- **U4:** the route test sets the budget first, then proposes and writes. It also checks that an agent gets 403 and a `call_limit` of 1 gets 422. The refusal test now requires exactly 409 `no_budget`, no action row, and a `refused` audit row with `reason`, `kind` and `crm`.

Each fix was checked by reverting it in `airlock/` and putting the file back from HEAD afterwards (`git diff -- airlock/` empty):

| # | Status | Fix reverted | Tests that then fail, and why |
|---|---|---|---|
| U1 | closed | dead rows deleted without adding to `used` | update after its write 4 calls on a limit of 2, after its re-read 3 on 2, note after its write 2 on 1; the reconciler variant 4 on 2; F11 still passes |
| U2 | closed | step 6's pause check | both variants: a write goes to the paused tenant |
| U3 | documented limit | — | still xfail (DESIGN.md, Limits) |
| U4 | closed | the propose check; the route | refusal: 201 accepted; route: 404 |
| U5 | closed | `refill_in` as before | both: held back 23 h 59 min |
| U6 | closed | `migrate.py` as before | the checksum column and 0001's checksum left behind |
| U7 | closed | dedup and lock; the lock alone | 3 alarm rows; the lock alone 6 of 6 runs |
| U8 | closed | the in-flight filter | `no_successes` while the claim is live |
| U9 | closed | 2 units and a re-read for notes | `read` before `write` |

No fix found incomplete.

---

# Fifth pass (HubSpot adapter)

Adversary, pass 5, 20 Dec 2026. Target: branch `slice-5-hubspot` at 53e6bbe (`airlock/hubspot.py`, `changed_by_others` and `attempts.edit_in_gap` through `transitions`, `worker`, `reconciler`, `actions` and `budget`, migration `0005`, `tests/hubspot_fake.py`, the opt-in live test), with the results of the one live run (`docs/live/2026-12-20-hubspot.txt`). Before this pass: 317 passed, 1 skipped, 2 xfailed. After: **320 passed, 1 skipped, 18 xfailed, 0 failed** (`uv run pytest -rxX`). New tests: `tests/failures/test_fifth_pass.py`, with V1 to V8 (16 new xfails, all `slice 5 fix`) and three attacks that held.

All offline. No network call was made; `.env` was not read; `AIRLOCK_LIVE_HUBSPOT` was never set (V7 calls the live test's function directly, against the fake). The transport attacks (V4, V8) run httpcore2's real HTTP/1.1 code over an in-memory stream: no socket, no DNS.

**The live run changes what the fake must do.** It measured that a write of a property's current value leaves no history entry, and that a note created on a deal moves the deal's `updatedAt`. `tests/hubspot_fake.py` does neither: `edit()` records every write, and `create_note()` leaves the deal alone. So `tests/unit/test_hubspot.py::test_a_person_who_typed_our_value_in_the_gap_is_seen_too` passes against a HubSpot that does not exist, and the ADR's sentence it pins ("two entries with our value, and only one is ours") is false. `MeasuredHubSpot` in `test_fifth_pass.py` is the fake with both changes; V1 and V3 use it. The fix for both is to update `tests/hubspot_fake.py` to match the measurement.

## Ranked

| # | Guarantee | Severity | Before | One line |
|---|---|---|---|---|
| V1 | 2 | wrong write | **the PR** | Our own history entry is picked out by its value alone. HubSpot leaves no entry for a same-value write, so a person who typed our value in the gap is taken for our write: no flag, undo offered, and the undo writes the pre-edit value over the person's. |
| V2 | 2, F4 | wrong write | **the PR** | The agent's `record_id` goes into the URL path as it is: `../contacts/5` writes a contact's `closedate`; `123#renewal` and `x/../123` are deal 123 under another name, which F4 does not serialize. |
| V3 | 3 | stuck action (frequent) | **the PR** | A note moves `updatedAt` (measured), so Airlock's own note voids its own pending update on the same deal, and the reconciler calls an unsent update `indeterminate`. |
| V4 | 3 | stuck action | **the PR** | The hard timeout is checked only as each network step starts. httpcore reads the response headers in many reads, each with the full per-read timeout, so a dripped answer outlasts `timeout`, and the row locks it was to bound are held as long. |
| V5 | 3 | stuck action | **the PR** (small) | A `DAILY` 429 refused just before HubSpot's midnight and read just after it, by the worker's clock, pauses the tenant for 24 h. |
| V6 | 4 | lost audit | the PR (small) | `find_marker` takes any note in the account that holds the token. An agent's note body can carry another action's marker, so a note that was never created is settled `written`. |
| V7 | — | wrong write (the test account's deal) | **the next live run** | The live test restores `close_date` as Airlock reads it, the UTC date only, and its restore is one call with no retry. |
| V8 | 3 | stuck action | the PR (small) | A service key with a trailing newline is refused by h11 before anything is sent; the adapter calls that `unknown`, so every write waits 24 h for a person, and the tenant is never paused. |

No finding of a cross-tenant call, a secret exposure or a budget overrun beyond the documented limits (see "Attacked and held" below).

### V1. A person who typed our value in the gap is taken for our write

**Breaks:** guarantee 2 (S2, T1). It is the case the ADR says it detects, and the live run measured the fact that defeats it.

**Where:** `HubSpotAdapter.changed_by_others` collects the field's history entries in `(since, ours.version]`, removes one entry equal to our value, and answers yes if any is left. `deal()` drops each entry's `sourceType` and `sourceId`.

**Sequence (worker):**
1. The agent reads close date Jan 31 at version `v0` and proposes Feb 15. The rep approves. Step 5 reads `v0`, so `before_value` is Jan 31.
2. The rep (or a workflow) sets Feb 15 in HubSpot: one history entry, `sourceType` `CRM_UI`.
3. Our PATCH of Feb 15 is now a same-value write and leaves no entry (measured).
4. The window holds one entry, the rep's, with our value. It is set aside as ours: `edited` false, `edit_in_gap` false, no `overwrote_edit`.
5. Someone asks for an undo: 201. The approver sees "Feb 15 → Jan 31" and approves. The undo's field guard passes, and Jan 31 is written over the date the rep chose.

**Sequence (reconciler):** our PATCH is refused unapplied (a 504 is `unknown`, F3); the rep then types Feb 15. The read-back shows our value, its history holds only the rep's entry, and it is set aside as ours. Undo is offered although Airlock never wrote. DESIGN.md's Limits says a reconciler cannot tell these apart; with HubSpot's history it can.

**Smallest change:** identify our own entry by its source, not its value: an entry with our value, `sourceType` `INTEGRATION` and our app's `sourceId` (for the worker also `timestamp == ours.version`, which the live run measured as exact). If no entry is ours, every entry in the window is someone else's. Keep the source in `CrmRecord.history`. Update the fake to record no entry for a same-value write.

**Tests:** `test_v1_a_person_who_typed_our_value_in_the_gap_is_not_taken_for_our_write[updatedAt-stays]`, `[updatedAt-moves]` (the run did not say whether a same-value write moves `updatedAt`; it fails either way), `test_v1_a_write_that_never_landed_is_not_taken_for_ours_when_a_person_typed_our_value`. A throwaway source-aware `changed_by_others`, loaded as a pytest plugin from outside the repo, turns all three into passes.

### V2. The agent's record id goes into the URL path unencoded

**Breaks:** guarantee 2 (a write to an object nobody approved), and F4.

**Where:** `read` and `write` build `f"{DEALS}/{record}"`. `Proposal.record_id` is any string of 1 to 200 characters. httpx resolves dot segments, drops a fragment, and keeps a `?` as the query.

**Sequences:**
- `record_id = "../contacts/5"`, kind `update_close_date`. The queue's read is `GET /crm/objects/2026-09/contacts/5`, which answers with that contact (contacts and companies have a `closedate` property). The approver is shown a "before"; on approval the worker PATCHes the contact's `closedate`. A prompt-injected agent only has to choose the string.
- `record_id = "123#renewal"` (or `x/../123`). F4's index is on the `record_id` string, so this action and one on `123` can both be in flight. While the first action's write is `unknown` and may still land, the second is claimed, passes step 5 and writes deal 123.
- `record_id = "123?idProperty=dealname"`: the agent sets HubSpot's own query parameters.

The live test's `AIRLOCK_LIVE_HUBSPOT_DEAL` takes the same path.

**Smallest change:** in the adapter, refuse a record id that is not all digits (HubSpot ids are numeric) with `CrmError("permanent")` before sending, and percent-encode the segment anyway. Better still, also refuse it at propose for `crm = hubspot` (422), so it never reaches a queue.

**Tests:** `test_v2_a_record_id_reaches_hubspot_as_that_one_deal_id_or_not_at_all[../contacts/5]`, `[123#renewal]`, `[x/../123]`, `[123?idProperty=dealname]`, and `test_v2_another_name_for_a_deal_is_not_written_while_an_action_on_that_deal_is_unknown`.

### V3. A note moves `updatedAt`, so a record-level version voids every pending update on the deal

**Breaks:** guarantee 3 in effect (the approved change ends `stale` and must be proposed and approved again). The ADR accepted record-level granularity as a cost; the measurement makes it the common case.

**Where:** step 5 (`worker.reread`) compares `current.version` with `read_version`, and the reconciler's "untouched" check compares the read-back's version with `expected_version`. Both versions are `updatedAt`.

**Sequences:**
1. One email, one read of the deal at `v0`, two proposals: a note (low risk, written at once) and a close date (waits for the rep). The note moves `updatedAt`. The close date, approved, fails step 5 and ends `stale`, although neither field it writes has changed. On an active deal, where reps log calls and emails all day, an update that waits hours for approval almost never survives.
2. An update's PATCH is refused unapplied (a 504, `unknown`). A rep logs a call on the deal. After the settle wait the read-back's version differs, the field does not hold our value, and it settles `stale` (`indeterminate`). The history shows no entry with our value after step 5, so the write did not land; the approved change is lost.

DESIGN.md's Limits says "Field-level where the CRM offers it". HubSpot offers it: the step-5 read and the read-back already carry each field's history, so no call is added.

**Smallest change:** on HubSpot, make the version field-level: for example, the latest history timestamp of the fields Airlock writes, instead of `updatedAt`. Step 5, the approval's `before_version` and the reconciler's "untouched" check then keep their equality tests. The alternative is to ask the adapter at step 5 and in the reconciler whether a field we write changed after the version, as `changed_by_others` does after a write. Either way the agent's `read_version` changes meaning, so INTERFACES.md and the ADR change with it. Update the fake so a note moves its deal's `updatedAt`.

**Tests:** `test_v3_airlocks_own_note_does_not_void_its_own_pending_update_on_the_same_deal`, `test_v3_an_update_that_never_landed_goes_back_to_the_queue_after_a_note_moved_the_deal`. The tests take `read_version` from the adapter's own read, so they hold whichever definition the fix picks. A throwaway adapter whose version is the latest field-history timestamp turns both into passes.

### V4. The hard timeout is per read, not total

**Breaks:** guarantee 3, and ADR 0002's bound on held row locks ("a hold lasts at most 2 × `timeout`, 20 s on HubSpot").

**Where:** `Deadline` checks its cutoff in the trace hook, which httpcore calls as each step starts and ends, and between body chunks. `receive_response_headers` is one step. Inside it, httpcore2 (`_sync/http11.py`, `_receive_event`) reads the socket again and again, each read with the full per-read timeout of `timeout / 2`.

**Sequence:** the request is sent. The answer's header lines arrive one every 4.9 s, a server or middlebox that drips. Each read is inside its 5 s timeout, so the headers can take minutes. Only then does the body check see the cutoff and raise `ReadTimeout`. Meanwhile the reconciler holds the action's row lock and an open transaction (and, as `run_once` is sequential, settles nothing else), or the approval queue holds the row so an approve waits, or the worker runs past its lease. The same holds, before anything is sent, for DNS resolution (not covered by any socket timeout), for a TLS handshake (many reads), and for a chunked body whose chunk-size lines are dripped (one `next()` is many reads).

**Smallest change:** bound each read by the time left, not by a fixed half. One way is a `NetworkBackend` wrapper whose stream passes `min(timeout, remaining)` to every `read` and `write`, with the deadline of the request in flight set per request (for example in a context variable set by `Deadline.handle_request`). The other is a fresh connection per request with a socket-level deadline.

**Test:** `test_v4_a_call_ends_within_its_timeout_when_the_answer_headers_are_dripped`: through httpcore2's real code, a 0.4 s timeout takes 1.05 s.

### V5. A `DAILY` 429 read just after HubSpot's midnight pauses the tenant for a day

**Breaks:** guarantee 3: every `approved` action of the tenant meets its 24 h deadline unsent.

**Where:** `_error` computes `until_midnight()` from `datetime.now()` on the worker, when the answer is read. The pause is then that many seconds from the database clock.

**Sequence:** HubSpot refuses at 23:59:59.98 in the account's zone (US/Eastern, measured), and the answer is read 50 ms later, at 00:00:00.03 by the worker's clock. That is latency, not skew. The pause runs to the next midnight: 24 h. A fast worker clock makes it likely rather than rare: the first `DAILY` pause of the day ends early by the skew, and the call that follows it gets this 429. The limit is shared by every app in the account, so another app can spend it and trigger the first pause.

**Smallest change:** take "now" from the answer's `Date` header, which is HubSpot's clock. Also wait a margin past midnight, and treat a computed wait of more than 23 h as "just reset": pause briefly.

**Test:** `test_v5_a_daily_429_refused_just_before_midnight_does_not_pause_the_tenant_for_a_day`.

### V6. Any note in the account that holds the marker settles the action

**Breaks:** guarantee 4 (the audit says `written`; the note does not exist). It is not a double write: a false hit can only stop a create, never repeat one.

**Where:** `find_marker` searches `hs_note_body` for the token across the whole account and returns the first note. The reconciler asks only whether the answer is `None`. Nothing stops an agent's note body from containing `airlock<32 hex>`.

**Sequence:** note A's create is refused unapplied (504: `unknown`). The agent, which was told A's id when it proposed it, writes note B on another deal quoting A's marker; B is low risk and written at once. After the settle wait the search for A's token finds B, and A is recorded `written` with `settled_by = reconcile`. A never exists.

**Smallest change:** refuse a note body that contains a marker-shaped token at propose (422 `invalid_payload`). Or have the reconciler accept a found note only if it is associated with the action's deal and its body is exactly what Airlock sent.

**Test:** `test_v6_an_unsent_note_is_not_settled_by_another_note_that_carries_its_marker`.

### V7. The live test does not always put the deal back

**Breaks:** the live test's own promise ("its close date and amount are put back at the end"). The run of 20 Dec reports "restored without error", which only says the restore call succeeded.

**Where:** step 12 writes `before.fields`, which is Airlock's view: `close_date` is the first ten characters of `closedate`. It is one call, and it raises on any error.

**Sequences:**
- The deal's `closedate` was `2027-01-31T17:45:00Z`. It is put back as `2027-01-31`, which HubSpot stores as midnight UTC. In a US/Eastern account that may show as Jan 30. **Check the test deal's close date in HubSpot now**: it holds midnight UTC of its original UTC date, which differs from what was there if the original had a time of day.
- The restore gets a 503 (or a 429, or a timeout). The deal is left at 2031-02-15 and 12345.67, and nothing tries again.

**Smallest change:** keep the raw `closedate` from the step-2 response (or the newest history entry's raw value) and write that back. Retry the restore a few times on anything but `auth` or `permanent` (it is idempotent), and on giving up print the values to put back by hand.

**Tests:** `test_v7_the_live_test_puts_the_deal_back_as_it_found_it`, `test_v7_the_live_test_puts_the_deal_back_after_one_refused_restore`. Both run `tests/live/test_hubspot_live.py`'s function against the fake.

### V8. A service key with a trailing newline makes every write `unknown`

**Breaks:** guarantee 3 in effect: each action makes one attempt, then waits 24 h for a person.

**Where:** `from_env` passes `HUBSPOT_TOKEN` through as it is. h11 refuses the header (`Illegal header value`) before a byte is sent, httpx raises `LocalProtocolError`, and `_call` maps every `HTTPError` that is not a connect error to `unknown`.

**Sequence:** the key is written with `echo key > file`, the usual way. Every write goes `unknown`. Every read-back fails the same way, so it stays `unknown` until the reaper moves it to `needs_human` at 24 h. It is not `auth`, so the tenant is never paused and the worker goes on claiming. This holds up one action per record at a time (F4) and pages a person for each.

**Smallest change:** strip the key in `from_env` and refuse to start if it is empty or still not a valid header value. Optionally map `httpx.LocalProtocolError` to `retryable` (nothing left).

**Test:** `test_v8_a_service_key_with_a_trailing_newline_is_refused_at_startup_or_trimmed`.

## Attacked and held

- **The version replacement, on FakeCrm.** `FakeCrm.changed_by_others` is `ours.version != since + 1`, the old rule on the same versions: the write's answer for the worker, the read-back for the reconciler. Every "+1" test keeps its meaning.
- **Every consumer of `edit_in_gap`.** The step-8 flag (`edited is True` and the worker), the audit detail, and the undo guard (`edit_in_gap is not False`) agree, and a check that fails or raises counts as not ruled out. The exceptions are step 5 and the reconciler's "untouched" check, which still compare `updatedAt` (V3).
- **Out-of-order history** does not matter: entries are filtered by timestamp, not position. **Our entry's timestamp** equals the `updatedAt` our write returned (measured), so the window's upper bound is right. **An edit after our write**, and a note after it, are outside the window (`test_an_edit_to_the_field_after_our_write_and_a_note_are_not_an_edit_in_the_gap`).
- **Error mapping.** Every status in ADR 0002's table maps as written. A read is classed `unknown` by the adapter, but every caller goes through `read_class()` (step 5, the reconciler, the post-write check) or catches everything (the queue). Retries are off (`retries=0`, the pool retries only before sending), redirects are not followed, and httpx2 ignores environment proxies when a transport is given (`allow_env_proxies = trust_env and transport is None`), so `Deadline` is always in the path. Through httpcore2's real connection code, a connect that ends past the cutoff raises `ConnectTimeout` before any header is sent: `retryable`, as designed (`test_a_cut_off_before_the_headers_through_httpcore_is_a_connect_timeout`). A 2xx body that is not JSON is `unknown`. JSON of the wrong shape raises outside `CrmError`: on a write it is `unknown` (the worker's catch-all), in the check it is "not ruled out", in the reconciler S3 catches it. At step 5 it escapes `reread` and the claim waits for the reaper, bounded by the claim cap (F9); cosmetic.
- **Secrets.** The key travels only in the `Authorization` header: never in a URL, an audit row (`DETAIL_KEYS`), a log line or a test file (the tests use `test-key`). h11's message for a refused key quotes it; `_call` raises `from None`, so neither `CrmError`'s message nor a formatted traceback carries it (`test_the_service_key_never_reaches_an_exception_message_or_a_formatted_traceback`). It stays on `__context__`, which an error reporter that ignores `__suppress_context__` would send.
- **Tenant scoping.** One adapter per (tenant, CRM), looked up by the action's own tenant in the worker, the reconciler and the queue. The search runs in that tenant's own account, and markers are action ids, unique across tenants.
- **Units against calls.** An update reserves 3 and makes at most 3 (re-read, write, the history read). A note reserves 1. The reconciler's check uses the read-back's history (no call), and the queue makes 1.
- **Migration 0005.** The backfill is `crm_version_after IS DISTINCT FROM expected_version + 1`, the expression `main`'s undo guard applied, including a NULL version after (refused both ways). The Builder's test runs `main`'s own code (0d9b8b0, which `main` still is) to write both cases, then migrates.
- **Search lag.** Measured 5.9 s once, against a 120 s settle delay. One sample.

## Could not test offline, or left as residuals

- **The close date a rep sees.** Airlock's `close_date` is the UTC date of `closedate`, and it writes `YYYY-MM-DD` (midnight UTC). The account is US/Eastern (measured). If HubSpot shows `closedate` in the account's zone, an approved "Feb 15" shows as Feb 14, and a before value set late in a US evening shows as the next day. The live test checks only the API round trip. Next live run: write a date, then look at the deal in HubSpot's UI.
- **The ledger's anchor across DST.** Anchored today (EST), the window rolls at 05:00 UTC, an hour after HubSpot's midnight from 14 Mar to 7 Nov 2027: most of the year, not a short stretch around the change. This is the U3 limit, as stated; the `DAILY` 429 is the backstop, and V5 is that backstop's own failure.
- **History length.** Unmeasured. A cheap way to fail closed: if a field's oldest returned entry is newer than `since`, entries may have been cut, so answer "cannot rule out".
- **Same-millisecond writes.** A person's edit stamped in the same millisecond as `since` falls outside `since < at`, and two states can share one `updatedAt`. Not reachable in practice; not tested.
- **The 5-per-second search limit.** A backlog of `unknown` notes makes the reconciler search back to back, and each burst 429s and pauses the whole tenant for 10 s. That is the documented path; it slows writes, but nothing is lost.
- **Cosmetic:** `Retry-After: 0` is falsy, so it becomes the 10 s or 2 s default; a 408 is `permanent` (refused before processing, so `retryable` fits better; it fails closed).

## Status of earlier findings against the slice 5 code

| # | Status | Note |
|---|---|---|
| F1–F3 | closed in code | Unchanged. On HubSpot, F2's settle delay is the only guard (no conditional write), as ADR 0002 states. |
| F4 | closed in code; **open on HubSpot** | Aliases of one deal id are distinct records (V2). |
| F5 | closed in code; **open on HubSpot** | The overwrite check misses a person who typed our value (V1). |
| F6–F15 | closed in code | Unchanged. |
| S1 | documented limit, pinned | Applies to HubSpot (`test_s1_limit_a_note_the_index_shows_only_after_the_settle_wait_is_made_twice`). |
| S2, T1 | closed in code; **open on HubSpot** | Through V1, by both the worker and the reconciler. |
| S3–S7, T2–T8 | closed in code | Unchanged. |
| U1, U2, U4–U9 | closed in code | Unchanged. |
| U3 | documented limit | The HubSpot anchor narrows it, apart from the DST hour (above). |

## Status of V1 to V8

| # | Status | Fix to land | Tests |
|---|---|---|---|
| V1 | open | identify our own history entry by source; fake records no entry for a same-value write | 3 xfail |
| V2 | open | digits-only record id (adapter and propose), encoded segment | 5 xfail |
| V3 | open | field-level version or field-level checks at step 5 and in the reconciler; fake moves `updatedAt` on a note | 2 xfail |
| V4 | open | per-read timeout from the time left | 1 xfail |
| V5 | open | midnight from the answer's `Date` header, plus a margin | 1 xfail |
| V6 | open | refuse marker-shaped tokens in note bodies, or check the found note | 1 xfail |
| V7 | open | restore the raw value, with retries | 2 xfail |
| V8 | open | strip and check the key at startup | 1 xfail |

---

# Sixth pass (connection pool)

Adversary, pass 6, 20 Dec 2026. Target: branch `slice-7-pool` at 63e6521 (the per-process pool in `airlock/db.py` and ADR 0003; the worker's `not_sent` path in `worker.py` and `transitions.py`; `tests/integration/test_pool.py`). Before this pass: 375 passed, 1 skipped, 2 xfailed. After: **380 passed, 1 skipped, 5 xfailed, 0 failed** (`uv run pytest -rxX`). New tests: `tests/failures/test_sixth_pass.py`, with W1 to W3 (3 new xfails, all `slice 7 fix`) and five attacks that held.

All local. To make a server stop answering without closing, the tests put `Relay`, a TCP relay on 127.0.0.1, in front of the test database. No network call; `.env`, `HANDOFF.md` and `private/` were not read; the only databases used are the suite's throwaway ones, which its session fixture drops. Each W test was also run against a throwaway fix, loaded as a pytest plugin from outside the repo (a deadline on the health check, a startup refusal, a fuller reset): all three pass, and the rest of the suite stays green.

**No wrong write, no cross-tenant access, no budget overrun and no lost audit found.** Those four categories are clean against the pool and the `not_sent` path (see "Attacked and held").

## Ranked

| # | Guarantee | Severity | Before the PR | One line |
|---|---|---|---|---|
| W1 | 3 (and T1 on HubSpot) | stuck action | **yes** | The health check has no time limit. A pooled connection whose server stops answering without closing (a host gone, a failover that moved the address, a NAT that dropped the idle flow) hangs its next borrower until TCP gives up, far past `AIRLOCK_POOL_WAIT`. A write that succeeded is then settled by the reconciler, not its worker. |
| W2 | 3 | stuck action (misconfiguration) | no (small) | With `AIRLOCK_POOL_SIZE=1`, which INTERFACES rules out but nothing checks, the reconciler starts and never settles anything: each settle waits for a second connection that cannot come. The approval queue has the same nested borrow. |
| W3 | — | cosmetic (latent) | no (small) | The reset is server-side only: `read_only`, `isolation_level` and `row_factory` set on the `Connection` object reach the next borrower. ADR 0003's "rolls back a connection given back inside a transaction" holds only after an exception. |

### W1. A borrow can hang far past `AIRLOCK_POOL_WAIT` on a server that stopped answering

**Breaks:** guarantee 3 in effect, and ADR 0003's own promise that a caller "waits, within `AIRLOCK_POOL_WAIT`, for a good one". On HubSpot it also costs the undo (T1).

**Where:** `db._check` runs `ConnectionPool.check_connection` (an empty query) with no deadline. psycopg_pool compares with the caller's deadline only between checks (`_getconn_with_check_loop`: a bounded wait for a connection, then an unbounded `_check_connection`). libpq bounds nothing here either: no `tcp_user_timeout`, keepalives at the OS default (2 h idle on Linux), and keepalives do not probe while a query waits for its answer.

**Sequence (a failover while a write is out):**
1. A worker claims an update, reserves, re-reads, commits its intent and sends the write. The connections it used for the claim, the reservation and the intent are idle in its pool.
2. The primary fails over. The old host stops answering (powered off, partitioned), or a NAT or firewall drops the idle flows without a reset.
3. The write succeeds. Step 8 borrows: the pool hands out an idle connection to the old host and sends the empty query. Nothing answers and nothing closes, so the check waits until TCP gives up: about 15 minutes on Linux (`tcp_retries2`) for a host that went away, and for ever for a server process that froze while its host still answers.
4. The lease (60 s) ends. The reaper makes the action `unknown` (if its own pool is not stuck the same way), and after the settle wait the reconciler reads our value back and settles `written` with `settled_by = reconcile`. On HubSpot that records `edit_in_gap` and undo is refused for good (T1). When the worker gets a connection at last, its outcome is fenced off. No double write: the intent's fence and the send window still hold.
5. Every process with an idle connection to the old host hangs the same way at its next borrow: API request threads, the reaper, the reconciler, `alarms.check()`. A connection being reset (`DISCARD ALL`) as the server goes silent also ties up one of the pool's three maintenance threads; with three tied up, the pool takes no returns and makes no connections, and every borrow times out until TCP gives up.

Before the pool, each transaction opened a new connection, which after a failover reached the new server at once, and no connection sat idle long enough for a NAT to drop it.

**Smallest change:** a client-side deadline on the check. Send the empty query (`pgconn.send_query`), wait on the socket with `select` for at most about a second (or the caller's time left), and raise on timeout. The existing `_check` then drains the pool, and the caller gets a new connection. A throwaway version is about fifteen lines and makes the test pass. Also set libpq's `keepalives_idle`, `keepalives_interval` and `keepalives_count` and, on Linux, `tcp_user_timeout` in the pool's `kwargs`, so that a reset or a borrowed connection that goes silent also gives up in seconds. ADR 0003 and INTERFACES should then say what bounds a borrow.

**Test:** `test_w1_a_write_that_succeeded_is_recorded_when_the_database_stops_answering_old_connections`. The relay goes silent for the connections made before the write; new ones still go through. With `AIRLOCK_POOL_WAIT` at 2 s, the worker is still inside step 8's borrow 5 s after its write.

### W2. A reconciler on a pool of one starts, and never settles anything

**Breaks:** guarantee 3: every `unknown` waits its 24 h and pages a person. The cause is a setting INTERFACES rules out ("At least 2 in any process that runs either"), but no process checks it.

**Where:** `reconciler._settle` holds the action's row on one connection and calls `budget.reserve`, which borrows a second. `approvals.read_before` does the same. `reconciler.main()` checks for adapters, not for the pool.

**Sequence:** an operator sets `AIRLOCK_POOL_SIZE=1` for the reconciler, since one thread seems to need one connection. Each settle locks its row, asks for a second connection, waits `AIRLOCK_POOL_WAIT`, gets `PoolTimeout`, logs it (S3) and moves on. Nothing is ever settled, and at 24 h each action goes to `needs_human`. In an API process on a pool of one, every queue view with an unread "before" fails after 5 s, so no update can be approved and each is rejected at 72 h.

**Smallest change:** `reconciler.main()` refuses to start (`SystemExit`, naming the setting) when `pool().max_size < 2`, as the worker refuses a lease that breaks its timing rule. The API's lifespan should do the same, or warn. The alternative is to reserve before taking the row lock, which removes the nested borrow but changes ADR 0003's reasoning.

**Test:** `test_w2_a_reconciler_on_a_pool_of_one_refuses_to_start_or_settles`. It passes if `main()` raises `SystemExit`, or if its first run settles the action.

### W3. What a borrower sets on the connection object reaches the next borrower

**Breaks:** ADR 0003's claim that the reset makes isolation hold "for whatever comes next, by construction". **Severity:** cosmetic and latent. Nothing in Airlock sets these attributes today, and each one fails loudly (a refused write, a `TypeError` on a tuple row) rather than writing something wrong.

**Where:** the pool's `reset` is `DISCARD ALL`, which resets the server's session. psycopg_pool lends the same `Connection` object again, with whatever a borrower set on it: `read_only`, `isolation_level`, `deferrable`, `row_factory`, `prepare_threshold`, adapters. In autocommit mode, `conn.transaction()` begins with `BEGIN` plus the connection's `isolation_level` and `read_only`.

**Sequence:** a future read-only report sets `conn.read_only = True` on its borrowed connection. The next borrower of that connection is a worker's step 8. Its transaction begins `READ ONLY`, the outcome's UPDATE fails, and a write that succeeded becomes `unknown` (T1 on HubSpot). Or a helper sets `row_factory = tuple_row`, and the next borrower's `row["id"]` raises.

Related wording: the ADR says "psycopg_pool rolls back a connection given back inside a transaction". Through `pool.connection()`, that holds only after an exception. At a normal end of the block, psycopg's `with conn:` commits a transaction left open (`conn.execute("BEGIN")` without `conn.transaction()`) before the pool sees it (checked). It worked the same way before the pool, so nothing changes, but the sentence should say so.

**Smallest change:** have the `reset` function put the attributes back (`read_only`, `isolation_level` and `deferrable` to None, `row_factory` to `dict_row`, `prepare_threshold` to None), or raise if any of them differs, so the pool closes that connection. Correct the ADR sentence.

**Test:** `test_w3_what_a_borrower_sets_on_its_connection_object_never_reaches_the_next`.

## Attacked and held

- **Server-side state between borrowers.** Every advisory lock Airlock takes is transaction-scoped, and every call that takes one runs inside `conn.transaction()`: `_hold` (in reserve, release, paused, refill_in, pause_on, unpause and set_budget), the reaper's lock and `alarms.check`'s. There is no `SET`, temporary table, `LISTEN`, server-side cursor or prepared statement. No caller uses `conn` after its `with` block or returns a cursor out of one. A `Refused` raised inside `decide`, `undo` or `get_action` rolls back with the block. A connection given back mid-query or broken is closed, not lent again, and one whose autocommit was turned off fails `DISCARD ALL` and is closed, as the ADR says.
- **Connections killed by Postgres.** Idle ones are covered by the Builder's test. For a borrowed one, a backend terminated mid-transaction raises in its borrower, and the pool replaces it (`test_a_connection_killed_while_borrowed_is_replaced_not_lent_again`). `drain()` closes only idle connections; a borrowed one is closed when it is given back, never under its borrower.
- **A COMMIT sent whose answer is lost.** No code treats an exception from a transaction as "nothing committed". The claim catches only `UniqueViolation`, which the UPDATE raises, not the commit. Every other error goes down the crash path, which handles either outcome: the lease and the reaper take back a claim or intent that did commit; an outcome that did commit stands; a reservation whose release never ran counts as spent (U1). Retrying `propose` or `undo` returns the row that was committed.
- **`PoolTimeout` at each step.** For each of the five borrows in an update's worker run (claim, step 4, step 6, step 8, release), a `PoolTimeout` acts as a crash at that step: one write, `written`, and a whole audit chain (`test_a_pool_timeout_at_any_borrow_of_a_worker_run_is_a_crash_at_that_step`). When step 8's borrow times out, the pause a 429 or 401 calls for is lost along with the outcome, as in a crash (INTERFACES, Pauses), and the reconciler's read-back pauses the tenant again.
- **Nested borrows.** Only the reconciler and the queue's `read_before` hold two connections at once; the worker never does. When N callers each hold one of N connections and wait for a second, all get `PoolTimeout` after `AIRLOCK_POOL_WAIT`, let go, and the pool lends again (`test_nested_borrows_that_fill_the_pool_fail_after_the_wait_and_the_pool_recovers`). When they arrive at different times, the first to time out frees its connection for the next waiter. The pool adds no lock-order deadlock: a caller that holds a row lock while it waits for a connection (the reconciler, the queue) lets go at its timeout, and whoever waits for that row then goes on.
- **The `not_sent` path.** The window is checked after the intent commits and before `crm.write`, with no borrow in between, and a write that is slow on the wire is recorded `ok`, never `not_sent` (`test_not_sent_is_decided_before_the_write_and_keeps_the_approved_deadline`). The requeue is fenced on the intent's `row_version`: if the reaper moved the action first, nothing changes and the attempt stays `sending` for the reconciler. A `not_sent` counts toward the claim cap (the Builder's test), keeps the `approved` deadline (`coalesce(approved_deadline_at, deadline_at)`), backs off by `claim_count`, and gives the write's unit back (`release` adds only what was spent). Undo's `maybe_written` check does not count it as a possible write, since the attempt is finished `retryable`. The alarm counts it as a failed try, which it is.
- **Budget locking, one in flight, the queue's claim of an unread approval, the alarm.** The pool changes none of these. Each is one transaction on one connection, the second connections (reserve, release) run transactions of their own as before, and the lock order is still row, then tenant.
- **Fork.** A child that exits through interpreter shutdown, as a gunicorn worker does, runs `atexit` and collects the pool it inherited. psycopg finishes a libpq connection only in the process that made it, so the parent's sessions live on (`test_a_forked_child_that_exits_normally_leaves_its_parents_sessions_alive`). The at-fork hook also replaces `_lock`, so a fork made while another thread held it cannot deadlock the child.
- **Shutdown.** `atexit` closes the idle connections and fails waiting callers with `PoolClosed`, an `OperationalError`. A borrow still in flight keeps its connection until the process exits, which is a crash at that step.

## Not tested, or left as residuals

- **A read-only server after a failover** (the old writer restarted as a reader and reached through a cached DNS answer). The empty query passes on it, so a pooled connection to it fails every write until `max_lifetime` (an hour) retires it. `target_session_attrs=read-write` in `DATABASE_URL` covers new connections only. Testing it needs two servers.
- **A fork inside a `with connect()` block.** The child holds the parent's borrowed connection object, and the block's exit would commit or roll back on the parent's session. Airlock never forks; this is a note for whoever adds a fork.
- INTERFACES says a connection "is not usable after" its block. psycopg_pool does not enforce that: the object still works, and by then it may be another thread's. Nothing in Airlock uses one after its block.

## Status of earlier findings against the slice 7 code

| # | Status | Note |
|---|---|---|
| F1–F15 | closed in code | Unchanged. A restart (F6's test) now goes through the pool, and the Builder's drain on the first failed check covers it. |
| S1 | documented limit, pinned | The `not_sent` path replaces "left for the reconciler" when the window has passed before the send. The limit, a stall after the check, is unchanged. |
| S2–S7, T1–T8 | closed in code | W1 adds a way to reach T1's cost: a write the reconciler settles is not undoable on HubSpot. |
| U1, U2, U4–U9 | closed in code | Unchanged. |
| U3 | documented limit | Unchanged. |
| V1–V8 | closed in code (5a423e8) | All of `test_fifth_pass.py` passes unmarked. |

## Status of W1 to W3

| # | Status | Fix to land | Tests |
|---|---|---|---|
| W1 | open | a client-side deadline on the health check; keepalives and `tcp_user_timeout` in the pool's connection settings | 1 xfail |
| W2 | open | the reconciler (and the API) refuse to start on a pool smaller than 2 | 1 xfail |
| W3 | open | the reset restores, or refuses, the connection's client-side settings; ADR wording | 1 xfail |
