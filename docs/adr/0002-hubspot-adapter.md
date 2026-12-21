# ADR 0002: The HubSpot adapter

Date: 20 Dec 2026. Status: proposed (slice 5), revised the same day after the first live run and the Adversary's fifth pass (V1 to V8, `docs/FINDINGS.md`), and again after the second live run and an independent review (close dates in the account's time zone, `""` to clear a field, `sourceId` kept, search pages), and after the third live run and a review of the close-date change (noon, a close date that cannot be read, the search's backoff). Every HubSpot fact below was read from developers.hubspot.com on 19–20 Dec 2026, except those marked **measured**, which come from the two live runs (`docs/live/`), and those marked **not re-read**, which this last revision states from that reading without opening the page again (it was written offline); the sources are listed at the end, and the numbers in brackets point to them.

## What the live runs measured (20 Dec 2026, three runs)

- The account's time zone is `US/Eastern`; the account details call works with a service key.
- Our write's property-history entry has exactly the timestamp of the `updatedAt` the write returned.
- A write of the value a property already holds leaves **no** history entry and **does not move `updatedAt`** (second run).
- A service key's write is recorded with `sourceType` **`INTEGRATION`** (second run).
- A note created on a deal **moves the deal's `updatedAt`** (and, as a note sets no deal property, no field's history).
- Note search filtered by the deal's association finds the note, and its body comes back ending with the exact marker (second run).
- Search found a new note's marker after **5.9 s**, **5.8 s** and **8.6 s**.
- A close date sent as an instant in UTC is stored as that instant and read back so (third run).
- One deal `PATCH` took 0.63 s and 0.87 s.
- `closedate` and `amount`, written back exactly as read, read back exactly so (both runs' restore).

Each decision below that depends on one of these says so.

## Context

`CrmAdapter` (docs/INTERFACES.md) has three calls, `read`, `write` and `find_marker`, a hard `timeout`, a `settle_delay`, and a closed set of error classes. Four places in the core assume things about the CRM that HubSpot does not do:

1. Step 8's overwrite check and the undo guard (T1) assume a record's version is a counter: our write alone leaves exactly the version read plus one.
2. Step 7 uses a conditional write "where the CRM has one".
3. The reconciler finds a created note by a marker, after a settle delay that must cover search lag.
4. The budget ledger counts in fixed windows that start when an operator sets the budget.

## Decisions

### Auth and endpoints

- A **service key**, sent as `Authorization: Bearer <key>` [1]. Legacy private apps can no longer be created since 26 Oct 2026 [2]. Service keys have the limits of privately distributed apps [1].
- The **date-versioned** paths of the current version, `2026-09` (`/crm/objects/2026-09/deals/{id}` and so on) [3, 4]. The old `v3` paths still work [4].
- **Scopes:** `crm.objects.deals.read` to read a deal, `crm.objects.deals.write` to update one [5]. **Notes have no scope of their own in the scopes reference** [6], which lists no `crm.objects.notes.*` scope. The notes guide and the endpoint pages require **`crm.objects.contacts.write` to create a note** (the association to the deal goes in the same request) and **`crm.objects.contacts.read` to read or search notes** [7, 8, 9]. The account details endpoint lists only `oauth` [10]; a service key may call it (measured).
- **The key is checked at startup.** `from_env` strips the whitespace around `HUBSPOT_TOKEN` (`echo key > file` leaves a newline) and refuses to start if what is left is not a bearer token (RFC 6750's `token68`). A key h11 would refuse never leaves the process, so every write would be `unknown` and the tenant never paused (V8). A key HubSpot refuses is a 401: `auth`, which fails the action and pauses the tenant until an operator lifts it. The error message never holds the key.
- **Record ids.** A HubSpot object id is a positive integer. `crm.RECORD_IDS["hubspot"]` is `[1-9][0-9]*`: `POST /actions` refuses any other `record_id` for `hubspot` (422 `invalid_record_id`, audited), and the adapter sends nothing for one (`permanent`). Otherwise `../contacts/5` reaches a contact, and `123#x`, `x/../123` or `0123` name deal 123 under another string, which the one-in-flight rule (F4) keys on (V2). Percent-encoding the segment is not enough on its own: it leaves `..` as it is, and httpx resolves it.

### Records and versions

`read` is one `GET` of the deal with `properties` and `propertiesWithHistory` for the two fields Airlock writes, `closedate` and `amount` [5, 11]. `amount` is passed through as HubSpot returns it. `CrmRecord.raw` keeps each field exactly as HubSpot returned it, for the undo record (below).

**Close dates are dates in the account's time zone.** `closedate` is a datetime: HubSpot holds an instant. The first version wrote `YYYY-MM-DD` and read the UTC date. A date alone is presumably taken as midnight UTC (not measured), which is the evening before in US/Eastern, so the deal may show the day before; and the undo record kept only the date, so an undo lost the time of day a person had set. Now, with the adapter's `time_zone` (the account's setting, the one the daily limit uses):

- **An agent's date is written as noon that day in the account's zone**, sent in UTC as ISO 8601 with milliseconds: 15 Feb 2027 in US/Eastern is `2027-02-15T17:00:00.000Z`, 1 Jul 2027 is `2027-07-01T16:00:00.000Z`. That is the form of the deals guide's own example, `"closedate": "2019-12-07T16:50:06.678Z"` [3], and the properties guide says a datetime value is given in UTC, as an ISO 8601 string or Unix milliseconds [12] (both **not re-read**). The third live run, which wrote midnight, measured that HubSpot stores the instant sent (`2031-02-15T05:00:00Z`, returned without milliseconds) and that it reads back as the intended date. The live test now asserts the stored instant is noon of the intended date in the account's zone, and prints the stored value.
- **Noon, not midnight.** The previous revision wrote midnight. Midnight is exactly on the day boundary, so any disagreement between the configured zone and the account's real one (a wrong setting, an admin who changes the account's zone later, tz data a version apart) shows the day before in HubSpot, while Airlock's own read, in the same configured zone, agrees with itself and flags nothing. Noon keeps the day for any zone error under about 11 hours, and in UTC too: the date is right whether HubSpot shows it in UTC or in the account's zone, for any account zone within 11 hours of UTC.
- **A read gives the stored instant's date in the account's zone.** That is what the agent reads, the queue's "before", and what the undo guard and the reconciler compare.
- **A close date that cannot be read is an error of the closed set, not a `ValueError`.** A `closedate` (value or history entry) that is not an ISO 8601 time with a zone, such as epoch milliseconds, `02/15/2031`, or a time with no zone (whose day would hang on the server's own zone), is `permanent` on a read and `unknown` in a write's answer, its message naming the property, never the key. A `ValueError` escaped as an unexpected error instead: the worker left its action `claimed` with no audited reason until the lease and the claim cap ended it, and the reconciler's read-back failed every run. On a read, `permanent` fails the worker's action at step 5 (event `read_permanent`) and sends a reconciled one to `needs_human`: a person looks at the deal. A write's answer is `unknown` because the write applied (F3), as a 2xx whose body is not JSON is.
- **The undo record keeps the raw value.** Step 6 stores `CrmRecord.stored(field)`, the value exactly as read, as `before_value`, and `write` sends any `close_date` that is not `YYYY-MM-DD` as it is, so an undo puts back the same instant. An undo's value is then raw while an agent's is a date, so the two places that ask whether a field holds a value (step 5's undo guard, the reconciler's "our value is there") use `CrmRecord.holds(field, value)`, which accepts either form. `changed_by_others` compares the dates. FakeCrm keeps no `raw`: `stored` and `holds` are plain `fields` there.
- **`None` is sent as `""`.** HubSpot clears a property with an empty string, not `null` (as remembered from the update guides; **not re-read**); an undo of a field that was empty puts `None` back.

**The version an update depends on is field-level: the newest property-history timestamp, in epoch milliseconds, of the fields it changes** [5, 11]. Not the deal's `updatedAt`: a note moves that (measured), so Airlock's own note, or any rep's logged call, would make every pending update on the deal `stale`, and the reconciler would call an update that never landed "indeterminate" after one (V3). `CrmRecord.version_for(fields)` computes it from the history `read` already returns, so it costs no call. Every consumer uses it: an agent's `read_version` for a HubSpot update, step 5's "unchanged since the agent read it", the version step 5 accepts (`expected_version`, the `since` of step 8's check), the approval's `before_version`, the reconciler's "untouched since step 5", and `crm_version_after`, which an undo takes as its `read_version`. `CrmRecord.version` stays `updatedAt`: it is what a write answers, and our write's own timestamp (below). On FakeCrm, which reads no history, `version_for` is `version`, the counter: every existing test keeps its meaning.

What it detects: any change to a field the update writes, by anyone, between the agent's read and step 5, or between step 5 and the read-back. A change to another property (a note, the stage, the other of Airlock's two fields) does not count. What it cannot detect:

1. A change HubSpot records with no history entry, which is a write of the value the field already holds (measured). That leaves the field as it was, so it changes nothing the update depends on.
2. History HubSpot does not return. The docs give no cap; a field edited very many times could lose entries, though the newest is what counts here.
3. Two changes in the same millisecond as the version read: equality on a millisecond cannot tell them apart. Not reachable in practice.

**The "+1" rule is replaced by a question the adapter answers.** A new adapter call:

```python
changed_by_others(record, change, since, ours, reservation) -> bool
```

"Did a write other than ours change one of the fields in `change` after version `since`, up to version `ours.version`?"

- **FakeCrm** answers `ours.version != since + 1`, the old rule, with no call. Every existing test keeps its meaning.
- **HubSpot, after a write** (the worker), makes one `GET` with history and looks at each written field's entries with `since < timestamp <= ours.version`, where `since` is the field-level version step 5 accepted and `ours` is the write's answer. **Our own entry is recognised by its timestamp, not its value**: it is the entry at the `updatedAt` our write returned (measured: the two are equal), holding our value, with `sourceType` `INTEGRATION`. If there is no such entry, our write changed nothing, so the field already held our value: someone else set it in the gap, and the answer is yes. Any other entry in the window is someone else's: yes. Recognising our entry by value, as the first version did, took a person who typed our value in the gap for us, because HubSpot leaves no entry for our write then (measured), and undo would have written the step-5 value over theirs (V1).
- **Why the source as well.** A write that changes nothing does not move `updatedAt` (measured, second run), so the `updatedAt` our no-op write returns is that of the last change before it, which may be the person who typed our value, and their entry sits at "our" timestamp. A person's entry has a person's `sourceType` (`CRM_UI` from HubSpot's UI), so it is not taken for ours. A service key's write is `INTEGRATION` (measured, second run).
- **Each entry's `sourceId` is kept** in the history model, `(epoch ms, value, sourceType, sourceId)`, `None` where HubSpot gives none, but not yet compared: see the first limit below.
- **HubSpot, after a read-back** (the reconciler) answers yes, with no call. A read-back carries no timestamp of our write, so no entry can be told for ours: a person who typed our value while our write never landed looks exactly like our write landing (V1). Every reconciled HubSpot update is therefore `edit_in_gap` true and not undoable; a person picks the value (T1, DESIGN.md Limits: "Reconcile cannot tell").

Who asks, and what is kept:

- **The worker**, right after a write that succeeded (an update; a note has no before value). On HubSpot that is a third call, so an update reserves 3 units there (`crm.CHECK_CALLS`), and the lease and the intent's fence cover a third `timeout`. The window ends at the version our write returned, so a yes means the other edit came before ours: `overwrote_edit`, as today.
- **The reconciler**, after a read-back shows our value. No call. It cannot place an edit before or after ours: `unattributed_edit`, as today.
- The answer is stored on the attempt as **`edit_in_gap`** (migration `0005`). True means an edit in the gap was seen, or could not be ruled out. False means it was ruled out. **The undo guard refuses unless it is false.** `0005` fills in the rows already written with the old rule, `crm_version_after <> expected_version + 1`, so those rows keep the answer they had.

What it detects: any change to a field we wrote, by a person, a workflow or another integration, timed by HubSpot's own clock between step 5 and our write, including a person who typed exactly our value. What it cannot detect:

1. **Another app that typed our value in the gap passes for us.** The second live run showed a write that changes nothing leaves `updatedAt` where it was. So if another integration sets the value we are about to write, after step 5 and with no change to the deal after it, our write changes nothing and returns the timestamp of that app's entry, which holds our value and has our `sourceType`, `INTEGRATION`. The adapter takes it for ours: `edit_in_gap` is false, undo is offered, and an undo would write the step-5 value over the other app's (pinned by `test_limit_an_app_that_typed_our_value_in_the_gap_passes_for_us_if_a_same_value_write_keeps_updated_at`). A person, a workflow, or anything else not recorded as `INTEGRATION` is caught. **The planned fix is to require our `sourceId` too, once a live run shows that it identifies the service key**: the live test prints our entry's `sourceId` for that.
2. History it does not return (as above).
3. Edits to fields we did not write. This is by design (T4).
4. Anything on the reconciler's path: it always answers yes.

### Conditional write

**HubSpot has none.** The deal update takes only `idProperty` and a body of properties, with no `If-Match`, no ETag and no version precondition [13]. The note update is the same [14], and the contacts guide has none either. `write` therefore ignores `expected_version`, and **the S1 limit applies to HubSpot as documented**: a request that lands after the settle delay can double-apply, and the gap between step 5 and step 7 is detected at step 8, not closed. A 409 from HubSpot is a refusal (for example a unique value already taken), so it is `permanent`, never `stale`.

### Creates, markers and search lag

- **The create.** One `POST /crm/objects/2026-09/notes` with `hs_timestamp`, `hs_note_body` and an association to the deal (`HUBSPOT_DEFINED`, type id `214`, note to deal) in the same request [7, 15]. One call, so there is never a note without its deal.
- **The marker** lives in `hs_note_body` as one alphanumeric token, `airlock` + the action id's 32 hex digits, on its own line at the end of the body. Punctuation cannot split it, and the provenance is visible to the rep.
- **`find_marker(deal, key)`** is `POST /crm/objects/2026-09/notes/search` with two filters, `hs_note_body CONTAINS_TOKEN <token>` and `associations.deal EQ <deal>` [8, 16], 200 results a page, the most one search request returns [16] (**not re-read**), following `paging.next.after` until it finds the note or the pages end. **It accepts only a note whose body ends with `[<token>]`**, as `write` ends every note, and it looks at every result on every page, so notes that merely quote the marker cannot hide ours. The first version read only the first 10 results: ten notes on the deal quoting the marker hid ours, and the reconciler created the note again. It returns `{"note_id", "body", "marker"}` or `None`; the reconciler only asks whether it is `None`. Before, any note in the account holding the token settled the action, so an agent's note quoting another action's marker could settle a note that was never created as `written` (V6). Airlock always appends its own marker last, so no note Airlock made can end with another action's; what is left is a person who pastes the exact marker at the end of a note on the same deal. `CrmAdapter.find_marker` gains the record for this (FakeCrm checks it too).
- **Each page is a call, paid from the caller's reservation.** A page the reservation cannot pay for is not requested, and `find_marker` raises (`crm.NoReservation`, "no reservation, no call") instead of answering "not there". The reconciler reserves one unit for the search, so one run reads one page: an action whose note sits behind more than 200 notes on the deal that quote its marker stays `unknown` and goes to a person at its deadline. Never a second note.
- **That search backs off.** Tried every run, it spent a unit every 5 s until its 24-hour deadline, over 17,000 calls from the budget the tenant's other actions need. When the search cannot finish within its reservation, the reconciler sets the action's `next_run_at` 60 s later, doubled after each such miss (counted from the action's own audit rows) up to an hour, and audits it in the same transaction (event `search_unfinished`, `unknown` to `unknown`, detail `attempt` and `retry_after`): about 30 searches over the deadline. It is not a claim or an attempt, and the deadline does not move. The reconciler reads back an `unknown` action only once its `next_run_at` has come, which for every other one is when it became `unknown`. **Chosen over reserving a few pages:** more pages per run only moves the threshold and spends more on each failed try, and the backoff is needed either way, so the reservation stays at one page. Reserving a unit per page is the upgrade if this is ever more than a contrived case.
- **Settled by the second live run:** the `associations.deal` filter finds the note, and its body comes back ending with the exact marker. A false miss is the expensive direction (the reconciler would create the note again), so the live test's marker search goes through `find_marker` itself, and keeps doing so.
- **Lag.** Search says "it may take a few moments for newly created or updated CRM objects to appear in search results" [16]. The reconciler searches only after `settle_wait = send window + timeout + settle_delay`, and a miss after that is the answer (`marker_missed`, as today). So `settle_delay` must exceed the index lag. **Measured: 5.9 s, 5.8 s, then 8.6 s. The default stays 120 s for now**: three samples say nothing about the tail, and the cost of the margin is only that an `unknown` note waits about two minutes before it is settled. The live test measures it on every run: it creates a note, then searches for its marker every 2 s, at most 60 times, reports the seconds until found, and fails if it is not found within `settle_delay`.
- **Rejected for now:** a custom note property with unique values. It would make a duplicate create fail and replace the search with a direct read by `idProperty` [12], with no lag. But it needs a schema scope and a property made in every customer's account, and the docs do not say whether notes accept `hasUniqueValue`.

### Errors, into Airlock's closed set

| HubSpot answer | Class | Why |
|---|---|---|
| 2xx with a JSON body | success | |
| 2xx whose body is not JSON | `unknown` | the request was processed; we cannot read what happened |
| 429, `policyName` `DAILY` | `retryable`, `retry_after` = from when HubSpot refused (the answer's `Date` header, its own clock; else the moment the answer arrived) until the next midnight in the account's time zone, or `Retry-After` if longer | the daily limit "resets at midnight based on your time zone setting" [17]. Timed from Airlock's handling instead, a refusal at 23:59:59.98 read at 00:00:00.03 paused the tenant for 24 h (V5) |
| 429, any other policy (`TEN_SECONDLY_ROLLING`, search's 5 per second) | `retryable`, `retry_after` = `Retry-After` if given, else 10 s (one rolling window) | refused before applying [17, 16]; HubSpot documents no `Retry-After` on a 429, so it is used only if present |
| 401, 403 | `auth` | bad key, or a missing scope [18] |
| 423, 477 | `retryable`, `Retry-After` or 2 s | a 2-second lock, or the account is migrating [18]; refused, not applied |
| 404 | `permanent` | the deal is gone |
| 409, 400 and any other 4xx | `permanent` | HubSpot refused it. A 409 is a conflict, not a version mismatch (there is no conditional write), and 400 covers admin validation rules, which `2026-09` enforces on writes [12] |
| any 5xx | `unknown` | on a write, it may have applied (F3). `CrmError.read_class()` makes it retryable on a read (S4) |
| connect error, connect timeout, pool timeout | `retryable` | provably not sent |
| any other transport error: read or write timeout, dropped connection, protocol error | `unknown` | the bytes may have left. Retryable on a read (S4) |
| a record id that is not a HubSpot id | `permanent`, nothing sent | V2, above |
| a `closedate` that is not an ISO 8601 time with a zone | `permanent` on a read, `unknown` in a write's answer | it cannot be read; the write applied (above, under Records and versions) |

A 429 and an auth error pause the tenant through the existing `budget.pause_on`, in the same transaction as the outcome of the call that got them.

### Budget alignment

- **The daily limit** is 250,000 calls per account on Free and Starter, **shared by every app in the account** [17]. So Airlock's `call_limit` is the share of the day it may use, not the account's whole limit.
- **The day is the account's.** The adapter is built with the account's time zone, an IANA name such as `US/Eastern` (measured), which `GET /account-info/2026-09/details` returns as `timeZone` [10]. It is configuration (`AIRLOCK_HUBSPOT_TIME_ZONE`), not a call at startup, which would be a CRM call outside the ledger (F12). **The live test is where the configured zone is checked against the account's**: it reads `timeZone` and fails if `AIRLOCK_HUBSPOT_TIME_ZONE` is set to anything else. `from_env` compares nothing and calls nothing; it refuses to start with no `AIRLOCK_HUBSPOT_TIME_ZONE`, or one `zoneinfo` does not know, and never defaults. A zone that is wrong anyway, or that an admin changes later, puts the daily pause and the ledger's anchor off by the error, and, as close dates are written at noon, moves no close date's day for an error under about 11 hours. A `DAILY` 429 pauses the tenant until that zone's next midnight after HubSpot refused, computed with `zoneinfo`, so it is right on the days the clocks change.
- **The ledger's window is anchored to that midnight.** `PUT /budget` takes an optional `time_zone`. When it is given, the window starts at the last midnight in that zone instead of now, so a window of `86400` seconds rolls over with HubSpot's day; `date_bin` keeps later windows on that schedule. **Limit:** a fixed 86,400-second schedule is an hour off the local midnight between clock changes. During that hour calls count in the wrong day, an instance of U3. The `DAILY` 429 pause is the backstop. The upgrade path is to store the zone on the ledger row and roll by calendar day (`date_trunc('day', t, zone)`).
- **The 10-second burst limit** (100 per 10 s per app, rolling [17]) **is a 429 pause, not the ledger.** A fixed window cannot hold a rolling limit (U3), and a second ledger row per tenant would double the locking on every reservation. A burst costs one refused call, which was refused before applying, followed by a 10-second pause. Search's own limit of 5 per second [16] takes the same path.
- **Units.** A HubSpot update reserves 3 units (re-read, write, history check); a note reserves 1. `PUT /budget` refuses a `call_limit` below 3 for `hubspot` (422 `call_limit_too_low`), so no tenant is given a budget that can never serve an update.

### Database transactions held open during a CRM call

The reconciler holds the action's row lock across its read-back: up to two calls, plus `changed_by_others`, which needs no call there. The approval queue holds the row lock across one read of the "before". **Keep both, bounded by the adapter's hard timeout.**

- The lock is what keeps the decision and the move atomic. While we read, the reaper cannot end the wait and approve cannot decide on a diff still being read. Without the lock, the alternative is a "reading" mark committed before the call, a compare-and-set after it, and a recovery path for a process that dies in between. That is more state for nothing F6's compare-and-set does not already give.
- The hold is short and bounded. The transport enforces one total deadline per call (below), so a hold lasts at most 2 × `timeout`, 20 s on HubSpot. Nothing queues behind it: the reaper and other reconcilers skip a locked row, and only an approve or reject of that one action waits, for at most that long. The alarm's 300 s margin covers the transaction comfortably.
- No tenant (advisory) lock is held during a call. `reserve` and `release` run in their own transactions, and `pause_on` takes the tenant lock after the call has returned.
- The cost is one idle-in-transaction connection per read-back in flight. Revisit if read-backs per tenant grow large.

### The hard timeout, in the transport

Per-read timeouts are not a total bound. The first version checked the clock as each of httpcore's network steps started, but receiving the response headers is one step made of many socket reads, each with its own timeout, so headers dripped a line at a time outlasted `timeout` several times over, and the row locks above with them (V4). DNS resolution, a TLS handshake and a connect tried over several addresses have the same shape. A small transport wrapper around `HTTPTransport(retries=0)`, `Deadline`, enforces **one wall-clock deadline per call**:

- The whole request (DNS, connect, TLS, sending, the response headers and the whole body, read inside) runs in a thread of its own, and the caller waits for it with `join(timeout)`. When the time is up the caller stops waiting and raises, whatever the thread is doing.
- The thread cannot send late. Every network step gets half the timeout, and no step starts once the first half has gone (checked through httpcore's `trace` hook and before each body chunk). So once the caller has given up, the thread it left can no longer start sending, and it ends within half a timeout of its last step. Its answer is discarded.
- How the caller classifies the stop: if the request headers had not started (the trace hook marks it), `ConnectTimeout`: not sent, `retryable`. Otherwise `ReadTimeout`: may have left, `unknown`. Since nothing starts after the half and the caller decides at the full timeout, that mark cannot change under it.

The library's retries are off and redirects are not followed. Starting a thread per call is small next to the call itself (0.63 s, measured). DNS is covered too, as the caller does not wait on it, though a thread stuck in the resolver lingers until the resolver gives up. **Proof:** `test_an_answer_dripped_one_byte_at_a_time_ends_within_the_timeout` runs httpcore's own HTTP/1.1 code over an in-memory connection whose server sends one byte every 20 ms: the headers would take 4 s, and the call ends at its 0.4 s timeout as `unknown`. The Adversary's `test_v4_*` drips whole header lines the same way.

## Consequences

- New `airlock/hubspot.py`, registered with `AIRLOCK_ADAPTERS=airlock.hubspot:from_env` (one tenant per process for now). `httpx2` moves from the dev group to runtime dependencies. It is the maintained successor of `httpx`, already locked, and it is what Starlette's `TestClient` imports.
- `crm.NoReservation` (a `RuntimeError`) is what a call with no unit left raises, so the reconciler can back off a search that could not finish; `CrmError` takes an optional `detail` for its message (what could not be read).
- `CrmAdapter` gains `changed_by_others`, and `find_marker` takes the record. `CrmRecord` gains `history` (`(epoch ms, value, sourceType, sourceId)` entries), `version_for(fields)`, and `raw` with `stored(field)` and `holds(field, value)` (the undo record and its comparisons, above). `crm.CHECK_CALLS` says how many calls the check makes after a write, and `crm.RECORD_IDS` which record ids an adapter accepts.
- `record_outcome` takes the answer; `attempts.edit_in_gap` (`0005`) stores it; undo reads it. No schema change after `0005`.
- `PUT /budget` takes `time_zone` and checks the minimum per CRM. `Proposal.crm` accepts `hubspot`; `POST /actions` refuses a `record_id` outside the CRM's rule (422 `invalid_record_id`).
- **The live test** builds its adapter with the account's time zone, puts the deal's close date and amount back exactly as it read them (the raw `closedate`, with its time of day), retries that write up to three times, fails loudly with the values to set by hand if it cannot, and then reads the deal again and asserts it is as before (V7). The restore has a reservation of its own, so a search that used more pages than planned cannot leave it without calls.
- **Zone names.** The `postgres:17` image does not know `US/Eastern`, the form HubSpot's docs show (found by the tests), so the ledger's anchor is computed in Python's `zoneinfo`, the same database the adapter's daily pause uses. Python must know the name HubSpot gives. macOS does; a slim Linux image needs its legacy tz links or the `tzdata` package. The adapter is configured with HubSpot's `timeZone` string verbatim.
- DESIGN.md's sentences on "version read plus one" (the state machine notes, step 8) and on conditional writes should point here. That is the orchestrator's edit.
- Settled by the first live run: notes scopes with a service key; the account details call; that our note moves the deal's `updatedAt`; that a same-value write leaves no history entry; that `amount` and `closedate` round-trip as written; that our history entry's timestamp equals the `updatedAt` our write returned; one search lag (5.9 s).
- Settled by the second: a same-value write does not move `updatedAt`; our entry's `sourceType` is `INTEGRATION`; the `associations.deal` filter works and a note body comes back as sent; a note leaves the fields' version alone; a second search-lag sample (5.8 s).
- Settled by the third (`docs/live/2026-12-20-hubspot-run3.txt`): a close date sent as midnight in the account's zone, in UTC, is stored as that instant and reads back as the intended date; our entry's `sourceId` is printed (`67905260`; whether it identifies the key needs a second key to compare); a third search-lag sample, 8.6 s, through 200-result pages.
- Left for the next live run, which asserts it and prints the stored value: that a close date sent as noon in the account's zone is stored as that instant.

## Sources

1. Service keys: https://developers.hubspot.com/docs/apps/developer-platform/build-apps/authentication/account-service-keys.md
2. Legacy private apps (creation sunset 26 Oct 2026): https://developers.hubspot.com/docs/apps/legacy-apps/private-apps/overview.md
3. Deals guide: https://developers.hubspot.com/docs/api-reference/latest/crm/objects/deals/guide.md
4. Versioning: https://developers.hubspot.com/docs/developer-tooling/platform/versioning.md
5. Read a deal (scope `crm.objects.deals.read`, `propertiesWithHistory`, `ValueWithTimestamp`): https://developers.hubspot.com/docs/api-reference/latest/crm/objects/deals/get-deal
6. Scopes reference: https://developers.hubspot.com/docs/apps/developer-platform/build-apps/authentication/scopes.md
7. Notes guide (Required Scopes `crm.objects.contacts.read`, `crm.objects.contacts.write`): https://developers.hubspot.com/docs/api-reference/latest/crm/activities/notes/guide
8. Search notes (Required Scopes `crm.objects.contacts.read`): https://developers.hubspot.com/docs/api-reference/latest/crm/activities/notes/search/search-notes
9. Create a note (Required Scopes `crm.objects.contacts.write`): https://developers.hubspot.com/docs/api-reference/latest/crm/activities/notes/create-note
10. Account information (`timeZone`; Required Scopes `oauth`): https://developers.hubspot.com/docs/api-reference/latest/account/account-information/guide.md
11. Object APIs (`updatedAt`, `propertiesWithHistory`): https://developers.hubspot.com/docs/api-reference/latest/crm/using-object-apis.md
12. Properties (date formats, unique values, validation enforcement): https://developers.hubspot.com/docs/api-reference/latest/crm/properties/guide.md
13. Update a deal (scope `crm.objects.deals.write`; no precondition): https://developers.hubspot.com/docs/api-reference/latest/crm/objects/deals/update-deal
14. Update a note: https://developers.hubspot.com/docs/api-reference/latest/crm/activities/notes/update-note
15. Associations (214 note to deal): https://developers.hubspot.com/docs/api-reference/latest/crm/associations/associate-records/guide.md
16. CRM search (lag, 5 per second, `CONTAINS_TOKEN`): https://developers.hubspot.com/docs/api-reference/latest/crm/search-the-crm.md
17. Usage guidelines (limits, 429 body and `policyName`, daily reset): https://developers.hubspot.com/docs/developer-tooling/platform/usage-guidelines.md
18. Error handling: https://developers.hubspot.com/docs/api-reference/latest/error-handling.md
