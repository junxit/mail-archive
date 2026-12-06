-- The vault bin's records beside its files (#130, docs/decisions.md D2 and D9, invariant 5).
--
-- An entry's row (0007, 0011) is what lists, restores and purges it, and the removal records it
-- made (0008) are what keep an archive from saving its mail again. A vault.db that is lost takes
-- them with it, and rebuild-index makes vault.db again from Maildir/ alone. So each entry's row,
-- with its removal records, is written beside its file too, as .bin/<id>/.entry.json, and
-- flushed before the entry is held: rebuild-index reads it to record the entry again, under its
-- old id (mail_archive.core.bin).
--
-- This column says whether that file says what the row does. An entry is held with it set, in
-- the transaction that ends its move into the bin; a change to what the file holds clears it, as
-- a recovery holding back a cut-short purge does, and the next bin operation writes the file
-- again and sets it.
--
-- Rows already here take 0, as no release before this one wrote the file: the next bin operation
-- writes it for each held entry. Down drops the column and keeps every row; the files stay, as
-- nothing but a bin operation deletes in .bin/.

-- Up

-- 1 while .bin/<id>/.entry.json says what this row and its removal records do; 0 until the next
-- bin operation writes it.
ALTER TABLE bin ADD COLUMN record_current INTEGER NOT NULL DEFAULT 0
    CHECK (record_current IN (0, 1));

-- The entries whose files to write, which every bin operation reads: almost always none.
CREATE INDEX bin_record_stale ON bin (id) WHERE record_current = 0;

-- Down

DROP INDEX bin_record_stale;
ALTER TABLE bin DROP COLUMN record_current;
