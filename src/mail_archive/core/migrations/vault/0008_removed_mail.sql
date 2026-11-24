-- What the user has removed from the vault (#124, docs/decisions.md D2 and D9): one row per
-- server copy a removed file stood for, which an archive of a folder, an account or a date
-- range, and anything automatic, doesn't save again while the server still has it.
--
-- A removal is recorded in the transaction that makes its bin entry (mail_archive.core.bin),
-- and a file that held the same bytes for several copies (D2, "Copies with the same bytes")
-- records each of them: the one its messages row named, and the ones the journal's job_items
-- linked to that row.
--
-- The records outlive the bin's purge of the entry, so that mail removed long ago still isn't
-- saved again. They go when the message comes back: when an archive of the message itself, or
-- of a selection that holds it, saves it again, or when the entry is restored.

-- Up

CREATE TABLE removed_mail (
    id INTEGER PRIMARY KEY,
    -- The bin entry the removal made, which groups the copies that removal covered: archiving
    -- any of them by hand drops them all. Not a reference to bin (id), because a record stays
    -- once its entry is purged.
    entry INTEGER NOT NULL,
    account TEXT NOT NULL,
    -- Its server folder's name split at the hierarchy delimiter, as JSON, as folders.segments
    -- keys a folder, and composed (NFC), so that a folder a disk spells decomposed (HFS+,
    -- exFAT, FAT32) is the same folder here. Untrusted text (D20).
    segments TEXT NOT NULL,
    uidvalidity INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    gm_msgid INTEGER,           -- X-GM-MSGID, Gmail only, which survives a UIDVALIDITY change
    removed_at INTEGER NOT NULL -- when it was removed, in Unix seconds
) STRICT;

-- The records an archive reads before it selects anything, and the ones a restore, or an
-- archive by hand, drops.
CREATE INDEX removed_mail_by_account ON removed_mail (account);
CREATE INDEX removed_mail_by_entry ON removed_mail (entry);

-- Down

DROP INDEX removed_mail_by_entry;
DROP INDEX removed_mail_by_account;
DROP TABLE removed_mail;
