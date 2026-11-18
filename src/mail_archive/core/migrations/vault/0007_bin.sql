-- The vault bin (#33, docs/decisions.md D2 and D9, invariant 5): what leaves the vault waits in
-- .bin/ until it is purged, as mail_archive.core.bin keeps it.
--
-- Each row is an entry: one file, kept at .bin/<id>/<path>, where <path> is where it was in the
-- vault, or, for a copy of plain-deleted mail that was never archived, where its caller (#9) says
-- it belongs. So two entries of one path never meet. AUTOINCREMENT gives no id twice, a purged
-- entry's included, so an id names one directory for good.
--
-- A file goes into the bin, and out of it, in two transactions around a rename: the first marks
-- the entry moving, restoring or purging, and the second ends the move. A crash between them
-- leaves the mark, which the next bin operation finishes or undoes by where the file is.
--
-- Nothing here names missing_since, as in 0002.

-- Up

CREATE TABLE bin (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- removed: from the vault, on request; draft: a superseded draft revision (#20); deleted: a
    -- copy of plain-deleted mail that was cached but never archived (#9).
    reason TEXT NOT NULL CHECK (reason IN ('removed', 'draft', 'deleted')),
    -- held while it waits; moving, restoring or purging only between a move's two transactions.
    state TEXT NOT NULL DEFAULT 'moving'
        CHECK (state IN ('moving', 'held', 'restoring', 'purging')),
    account TEXT,               -- the account it came from, when it came from one
    path TEXT NOT NULL,         -- where it was in the vault, relative to it, "/" between levels
    size INTEGER NOT NULL,      -- the file's length in bytes, as it came in
    sha256 TEXT NOT NULL,       -- of its bytes as it came in, in lowercase hex
    removed_at INTEGER NOT NULL, -- when it came in, in Unix seconds; its retention counts from it
    -- 1 for a copy whose bytes the bin was given to write (put_bytes), which has no file in the
    -- vault to go back to while it is being written; 0 for a file moved in from the vault.
    written INTEGER NOT NULL DEFAULT 0 CHECK (written IN (0, 1)),
    -- The messages row that recorded the file, which goes into the bin with it: its id, as soon
    -- as the entry is made; its columns, as a JSON object, and the ids of the job_items that
    -- linked it, as a JSON array, once the row has left messages. Restoring puts them all back.
    -- NULL for a file vault.db didn't record, such as a draft revision or a deleted-mail copy.
    message_row INTEGER,
    message TEXT,
    links TEXT,
    -- What its caller says about it, as a JSON object, such as a deleted-mail copy's folder and
    -- UID (#9); NULL when it says nothing.
    note TEXT,
    CHECK ((message IS NULL) = (links IS NULL)),
    CHECK (message IS NULL OR message_row IS NOT NULL)
) STRICT;

-- The held entries oldest first, which purging reads until one is too young; and the entries a
-- crash left between a move's two transactions, which every bin operation looks for first.
CREATE INDEX bin_by_removed ON bin (removed_at) WHERE state = 'held';
CREATE INDEX bin_unsettled ON bin (id) WHERE state IS NOT 'held';

-- Down

DROP INDEX bin_unsettled;
DROP INDEX bin_by_removed;
DROP TABLE bin;
