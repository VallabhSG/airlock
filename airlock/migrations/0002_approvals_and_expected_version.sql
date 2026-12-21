-- Slice 3: what the approver is shown and who decided, and the version step 5 accepted.
-- Migrations are append-only: this upgrades a database that 0001 built, in place. Run it with slice 2's processes
-- stopped: its backfills cover the rows that exist when it runs, not rows slice 2's code would write after.

-- The record version step 5 accepted (NULL for a create). The conditional write expects it, and step 8 and
-- the reconciler compare with it. It is read_version, except for an undo, whose guard is on its fields (T4).
ALTER TABLE attempts ADD COLUMN expected_version bigint;
-- Slice 2 had no undo, so every attempt it made expected the action's read_version: what its worker sent the CRM,
-- and what step 8 and the reconciler compared with. A note's read_version is NULL, as a note's expected_version is.
UPDATE attempts t SET expected_version = a.read_version FROM actions a WHERE a.id = t.action_id;

-- One approval per action, opened in the transaction that makes the action pending_approval (design step 2).
DROP INDEX approvals_action;  -- the unique constraint below indexes action_id
ALTER TABLE approvals
    ADD CONSTRAINT approvals_action_id_key UNIQUE (action_id),
    ADD COLUMN before_version bigint,        -- the record version "before" was read at; NULL until it is read
    ADD COLUMN shown_at       timestamptz,   -- when the queue first returned the diff with its before; approve needs it (T3)
    ADD COLUMN evidence       jsonb,         -- {"source", "quote"}: the line the change came from; NULL for an undo
    ADD COLUMN decided_role   text CHECK (decided_role IN ('rep', 'manager')),
    DROP CONSTRAINT decision_is_complete,
    ADD CONSTRAINT decision_is_complete
        CHECK ((decision IS NULL) = (decided_by IS NULL) AND (decision IS NULL) = (decided_role IS NULL)
               AND (decision IS NULL) = (decided_at IS NULL));

-- Slice 2 made actions pending_approval with no approval, and the queue joins on it. Each gets the approval
-- actions.open_approval would have opened: the role from the fields the change touches (actions.risk_tier: close_date
-- is medium, needing the rep; amount, and any field without a rule, high, needing a manager), its deadline, and a diff
-- whose before values are not read yet, so the queue reads and shows it before anyone can approve (T3).
-- Slice 2 made only its two update kinds pending. Any other payload (a note's body, or no field at all, which the
-- rule would not send for approval) gets the manager: the safe side.
INSERT INTO approvals (action_id, required_role, read_version, diff, evidence, expires_at)
SELECT a.id,
       (SELECT CASE WHEN bool_and(field = 'close_date') THEN 'rep' ELSE 'manager' END
          FROM jsonb_object_keys(a.payload) AS field),
       a.read_version,
       (SELECT jsonb_object_agg(field, jsonb_build_object('before', NULL, 'after', value))
          FROM jsonb_each(a.payload) AS f(field, value)),
       jsonb_build_object('source', a.evidence_source, 'quote', a.evidence_quote),
       a.deadline_at
  FROM actions a
 WHERE a.state = 'pending_approval';
