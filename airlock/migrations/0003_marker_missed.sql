-- Slice 3: the reconciler records on the attempt that a note's marker search ran and missed. The search runs only
-- after the settle wait, so a miss is the answer acted on (F2). A later run then spends its unit on the record read
-- that settles the note, instead of paying for the same search again.
-- A new file rather than an edit to 0002: 0002 is pushed on this branch, and migrate refuses an applied file that has changed.
ALTER TABLE attempts ADD COLUMN marker_missed boolean NOT NULL DEFAULT false;
