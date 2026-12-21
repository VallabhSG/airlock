-- The data model from docs/DESIGN.md (draft 2). Constraints here are the last line of defence:
-- if application code gets a rule wrong, the database refuses the write.

-- One proposed change. This table is also the work queue (ADR 0001).
CREATE TABLE actions (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id         text NOT NULL,
    crm               text NOT NULL,     -- which CRM adapter serves it, e.g. 'fake'
    key_source        text NOT NULL CHECK (key_source IN ('agent', 'system')),  -- F15: agents never get 'system'
    idempotency_key   text NOT NULL,
    payload_hash      text NOT NULL,     -- F8: a reused key with a different hash is refused (409)
    kind              text NOT NULL,
    schema_version    integer NOT NULL,
    record_id         text NOT NULL,
    payload           jsonb NOT NULL,
    read_version      bigint,            -- the record version the agent saw; NULL for creates
    evidence_source   text,              -- where the agent got it, e.g. 'email:<id>'
    evidence_quote    text,              -- the line it came from, shown to the approver
    risk_tier         text NOT NULL CHECK (risk_tier IN ('low', 'medium', 'high')),
    mode              text NOT NULL CHECK (mode IN ('dry_run', 'live')),
    -- No 'proposed': propose commits the row in its first real state (F10).
    state             text NOT NULL CHECK (state IN (
                          'simulated', 'pending_approval', 'approved', 'rejected', 'claimed',
                          'stale', 'written', 'failed', 'unknown', 'needs_human', 'undone')),
    row_version       bigint NOT NULL DEFAULT 1,    -- F6: every UPDATE is "WHERE row_version = seen" and bumps it
    lease_owner       text,
    lease_epoch       bigint NOT NULL DEFAULT 0,    -- F1: +1 on every claim, so each claim is told apart
    lease_expires_at  timestamptz,
    claim_count       integer NOT NULL DEFAULT 0,   -- F9: claimed too often and it fails
    next_run_at       timestamptz NOT NULL DEFAULT now(),
    deadline_at       timestamptz,                  -- F10: when the current wait ends
    approved_deadline_at timestamptz,               -- S5: the `approved` deadline, kept aside while `unknown`
    parent_action_id  uuid REFERENCES actions (id), -- set on undo actions
    settled_by        text CHECK (settled_by IN ('worker', 'reconcile')),
    overwrote_edit    boolean NOT NULL DEFAULT false,  -- F5: someone else wrote between our re-read and our write
    created_at        timestamptz NOT NULL DEFAULT now(),

    -- A claimed row always has a lease, and only a claimed row has one.
    CONSTRAINT lease_only_while_claimed
        CHECK ((state = 'claimed') = (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)),
    -- Guarantee 3: every waiting state has a deadline. (`claimed` has its lease.)
    CONSTRAINT waiting_has_deadline
        CHECK (state NOT IN ('pending_approval', 'approved', 'unknown') OR deadline_at IS NOT NULL)
);

-- Guarantee 1: a repeated proposal hits this index and gets the existing row back.
-- key_source is part of it, so an agent's key can never collide with a system (undo) key (F15).
CREATE UNIQUE INDEX actions_idempotency_key ON actions (tenant_id, key_source, idempotency_key);
-- F4: at most one action per record may be in flight, ours or a possibly-landed one.
CREATE UNIQUE INDEX actions_one_in_flight_per_record ON actions (tenant_id, crm, record_id)
    WHERE state IN ('claimed', 'unknown');
-- What the claim query scans: due approved rows.
CREATE INDEX actions_due ON actions (next_run_at) WHERE state = 'approved';
-- What the reaper scans: leases that may have expired, and waits that may have run out.
CREATE INDEX actions_leases ON actions (lease_expires_at) WHERE state = 'claimed';
CREATE INDEX actions_deadlines ON actions (deadline_at) WHERE state IN ('pending_approval', 'approved', 'unknown');


-- One try at the CRM write. The 'sending' row is committed before the CRM call.
CREATE TABLE attempts (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    action_id          uuid NOT NULL REFERENCES actions (id),
    number             integer NOT NULL CHECK (number > 0),
    lease_epoch        bigint,          -- the claim that made this attempt
    phase              text NOT NULL CHECK (phase IN ('sending', 'finished')),
    -- 'not_applied' is the reconciler's verdict after the settle delay; it stays an assumption (F2).
    outcome            text CHECK (outcome IN ('ok', 'retryable', 'permanent', 'auth', 'stale', 'unknown', 'not_applied')),
    before_value       jsonb,           -- the undo record: what to put back...
    after_value        jsonb,           -- ...only if the field still equals this
    crm_version_after  bigint,
    started_at         timestamptz NOT NULL DEFAULT now(),
    -- F2, S1: the sending worker's send window + timeout + settle delay. The reconciler reads back only
    -- after started_at + settle_wait. NULL (a row not written by a worker) is never read back: the deadline ends it.
    settle_wait        interval,
    finished_at        timestamptz,
    UNIQUE (action_id, number),
    CONSTRAINT outcome_only_when_finished CHECK ((phase = 'finished') = (outcome IS NOT NULL))
);

-- Guarantee 1 again: while one attempt's outcome is open or unknown, no second attempt can start.
-- The reconciler must settle the attempt's outcome before the action can be tried again.
CREATE UNIQUE INDEX attempts_one_open_per_action ON attempts (action_id)
    WHERE phase = 'sending' OR outcome = 'unknown';


-- A request for a human decision, bound to the record version the diff was computed from (slice 3).
CREATE TABLE approvals (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    action_id      uuid NOT NULL REFERENCES actions (id),
    required_role  text NOT NULL CHECK (required_role IN ('rep', 'manager')),
    read_version   bigint NOT NULL,     -- if the record has moved past this, the approval is void
    diff           jsonb NOT NULL,      -- the before/after the approver was shown
    decision       text CHECK (decision IN ('approved', 'rejected')),
    decided_by     text,
    decided_at     timestamptz,
    expires_at     timestamptz NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT decision_is_complete
        CHECK ((decision IS NULL) = (decided_by IS NULL) AND (decision IS NULL) = (decided_at IS NULL))
);

CREATE INDEX approvals_action ON approvals (action_id);


-- Append-only. Written in the same transaction as the state change it describes.
CREATE TABLE audit_log (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT now(),
    tenant_id   text NOT NULL,
    action_id   uuid REFERENCES actions (id),   -- NULL for tenant-level events such as a pause
    actor       text NOT NULL,                  -- 'api', 'worker:<lease owner>', 'reaper', 'reconciler', a user id
    event       text NOT NULL,
    from_state  text,
    to_state    text,
    detail      jsonb NOT NULL DEFAULT '{}'     -- allowlisted keys only, see airlock/audit.py
);

CREATE INDEX audit_log_action ON audit_log (action_id, id);

CREATE FUNCTION audit_log_is_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only';
END
$$;

-- Row triggers do not fire on TRUNCATE, which the tests use to reset.
-- In production, revoke UPDATE, DELETE and TRUNCATE from the app's role as well.
CREATE TRIGGER audit_log_no_update_or_delete
    BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_is_append_only();


-- The API budget per tenant and CRM. Slice 2 counts reservations straight into `used`;
-- slice 4 adds windows, expiring reservation rows and pg_advisory_xact_lock.
CREATE TABLE budget_ledger (
    tenant_id       text NOT NULL,
    crm             text NOT NULL,
    window_start    timestamptz NOT NULL,
    window_seconds  integer NOT NULL CHECK (window_seconds > 0),
    call_limit      integer NOT NULL CHECK (call_limit >= 0),
    reserved        integer NOT NULL DEFAULT 0 CHECK (reserved >= 0),
    used            integer NOT NULL DEFAULT 0 CHECK (used >= 0),
    paused_until    timestamptz,        -- set by a 429; 'infinity' after a 401 until credentials are fixed
    PRIMARY KEY (tenant_id, crm),
    -- Fails closed: the database refuses to over-reserve even if the code is wrong.
    CONSTRAINT within_limit CHECK (reserved + used <= call_limit)
);
