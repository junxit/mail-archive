-- The vault bin's purges that a crash cut short, written down (#180, docs/decisions.md D2 and
-- D9, invariant 5).
--
-- A purge marks an entry purging, deletes its file, then drops its row (0007). A crash between
-- the two leaves the mark, and the next bin operation settles it by where the file is: one whose
-- file has gone has its purge ended, and one whose file is still in the bin is held back, whole,
-- rather than deleted, since only a purge deletes (#147). Only that operation knew the entry was
-- held back so: a restore of another entry, or a removal, left it a plain held entry, which the
-- next purge took for an unstarted one. This column keeps it, set in the transaction that holds
-- the entry back, so the next purge says so whichever bin operation held it back, and so do
-- `mail-archive bin list`, the bin screen and `doctor`. It goes with the row, when the entry is
-- purged or restored.
--
-- Rows already here take 0. One a crash left purging is still purging, and the bin operation
-- that holds it back sets the column; one an earlier release held back is a plain held entry, as
-- that release left it, since nothing recorded it. Down drops the column, marks and all, and
-- keeps every row.

-- Up

-- 1 for an entry whose own purge a crash cut short, which a recovery held back with its file
-- whole; 0 for any other.
ALTER TABLE bin ADD COLUMN purge_cut_short INTEGER NOT NULL DEFAULT 0
    CHECK (purge_cut_short IN (0, 1));

-- The entries it marks, which every purge reads to name them: almost always none.
CREATE INDEX bin_purge_cut_short ON bin (removed_at) WHERE purge_cut_short = 1;

-- Down

DROP INDEX bin_purge_cut_short;
ALTER TABLE bin DROP COLUMN purge_cut_short;
