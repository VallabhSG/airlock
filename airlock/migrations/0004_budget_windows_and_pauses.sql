-- Slice 4: the budget as windows with reservation rows (F11), and tenant pauses (F10, F13).
-- Migrations are append-only: this upgrades a database that 0001 to 0003 built, in place. Run it with slice 3's
-- processes stopped: its backfill covers the tenants that exist when it runs.

-- One caller's permission for `units` CRM calls. "Reserved" is the sum of the live rows: a row is live until
-- expires_at (a worker's claim's lease end; a minute for the reconciler and the approval queue) and while its
-- action's lease_epoch is still the one it was made under. A caller that finishes deletes its row and adds what it
-- spent to `used`. A dead row (its caller crashed) is deleted by the next reservation, which adds all its units to
-- `used` if it died in the current window (U1) and drops it otherwise, so it never outlives its window (F11).
-- No foreign key to actions: the reconciler and the approval queue reserve while they hold the action's row lock,
-- and the key check would wait for that lock.
CREATE TABLE budget_reservations (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id    text NOT NULL,
    crm          text NOT NULL,
    action_id    uuid NOT NULL,
    lease_epoch  bigint NOT NULL,
    units        integer NOT NULL CHECK (units > 0),
    expires_at   timestamptz NOT NULL
);

CREATE INDEX budget_reservations_ledger ON budget_reservations (tenant_id, crm);

-- `used` is now the calls spent in the current window, added when a reservation is given back; `reserved` is no
-- longer written (it is the sum of live budget_reservations rows). A call already made is recorded even if it takes
-- `used` past the limit (a reservation that outlived its lease and was handed out again), and an operator may lower
-- a limit below `used`, so the limit is enforced by budget.reserve() under the tenant's advisory lock, not here.
ALTER TABLE budget_ledger DROP CONSTRAINT within_limit;

-- Slice 3 gave a tenant with no ledger row no limit; from here a tenant with no row makes no call (fails closed).
-- Each tenant and CRM that already has actions keeps what it had, as an explicit row an operator can see and lower:
-- the largest limit an integer holds, per hour.
INSERT INTO budget_ledger (tenant_id, crm, window_start, window_seconds, call_limit)
SELECT DISTINCT tenant_id, crm, now(), 3600, 2147483647 FROM actions
ON CONFLICT (tenant_id, crm) DO NOTHING;
