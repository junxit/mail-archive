-- The dirty marks that writes set, counted (#265, docs/PLAN.md §5.5).
--
-- A move, a plain delete, which moves to Trash, and an undo whose move back the server names no
-- UID for each take a message's row out of its folder's list, so each sets accounts.dirty (0001)
-- in the same transaction, as sync does when it finds mail gone: the message may be in a folder
-- no sweep has found it in since. Sync's own marks are findings the sweep that set them goes on
-- to confirm. A write's comes from a connection of its own, maybe in another process, while a
-- sweep may be running, and that sweep may not have seen it: its last round may have read the
-- STATUS of the folders the message left and went to just before the move. So a write also adds
-- one to write_marks, in the same transaction. A sweep reads write_marks as its run begins,
-- before it reads anything from the server, and as it completes clears dirty only if write_marks
-- still holds that: a mark a write set since stays until a sweep that began after it completes.
-- It only ever grows.

-- Up

ALTER TABLE accounts ADD COLUMN write_marks INTEGER NOT NULL DEFAULT 0;

-- Down

-- Without write_marks, a sweep clears dirty whatever set it, and whenever.
ALTER TABLE accounts DROP COLUMN write_marks;
