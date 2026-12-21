-- Slice 5: whether a written update may have overwritten someone else's edit, as the adapter answered it (ADR 0002).
-- Migrations are append-only: this upgrades a database that 0001 to 0004 built, in place. Run it with slice 4's
-- processes stopped: its backfill covers the attempts that exist when it runs. An attempt they write afterwards gets
-- NULL, which the undo guard treats as an edit it cannot rule out (it refuses: the safe side).

-- True: a write other than ours changed a field we wrote between step 5's read and our write, or that could not be
-- ruled out. False: ruled out. NULL: not a written update. Undo of the action is refused unless it is false (S2, T1).
ALTER TABLE attempts ADD COLUMN edit_in_gap boolean;

-- Until now the answer was computed from the versions, by the only adapter there was (FakeCrm, a counter): our write
-- alone leaves the version step 5 accepted plus one. Each written update keeps exactly the answer it had.
UPDATE attempts SET edit_in_gap = crm_version_after IS DISTINCT FROM expected_version + 1
 WHERE outcome = 'ok' AND expected_version IS NOT NULL;
