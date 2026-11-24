-- The deleted-mail bin (#9, docs/decisions.md D9, invariant 1): every plain delete, recorded.
--
-- A plain delete (`#` in the TUI, Bulk Delete in #15, discarding a draft in #20) is the user's
-- explicit choice and needs no vault copy. It moves the mail to the server's Trash, and this
-- table is where it is written down, so the user can see what was deleted and find it again:
-- which account and folder it came from, its UID there, what identified it, what the list row
-- said, when it went, and the UID the server's COPYUID gave it in Trash.
--
-- The copy of the bytes, for mail that was cached but never archived, is a `deleted` entry of
-- the vault bin (0007), through core.bin.put_bytes; `bin_entry` links the two. Mail already in
-- the vault keeps its vault file, and has no entry.
--
-- Rows are kept: what a delete took off the server can't be re-derived. #15's bulk deletes and
-- #14's archive & delete journal their work in `jobs` instead; this table is for the deletes
-- that aren't journaled jobs.
--
-- Nothing here names missing_since, as in 0002.

-- Up

CREATE TABLE deleted_mail (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL,
    folder TEXT NOT NULL,        -- the server folder it was deleted from, as sync lists it
    uidvalidity INTEGER NOT NULL,
    uid INTEGER NOT NULL,        -- its UID in that folder, which the delete made void
    message_id TEXT,             -- normalize_message_id() of its Message-ID; NULL when it had none
    identity TEXT,               -- message_identity(), when what it needs was known
    gm_msgid INTEGER,            -- X-GM-MSGID, Gmail only
    flags TEXT NOT NULL,         -- its IMAP flags when it went, sorted, as a JSON array
    subject TEXT,                -- what the list row said; untrusted text (D20)
    from_name TEXT,
    from_address TEXT,
    internal_date INTEGER,       -- INTERNALDATE (D18); NULL when it wasn't known
    size INTEGER,                -- RFC822.SIZE as the server reported it; NULL when unknown
    deleted_at INTEGER NOT NULL, -- when it was deleted, in Unix seconds
    -- Where it went: the Trash folder, and the UID the server's COPYUID gave it there, which
    -- undo and "find it again" need. The UID is NULL when the server sent no COPYUID, as one
    -- without UIDPLUS can for a UID MOVE; the delete still happened.
    trash_folder TEXT,
    trash_uidvalidity INTEGER,
    trash_uid INTEGER,
    -- 1 once the mail was put back on the server by undo, so a row stays as a record of both.
    undone_at INTEGER,
    -- The vault bin entry (0007) holding a copy of the bytes, for mail that was cached but never
    -- archived; NULL when there was nothing to copy.
    bin_entry INTEGER REFERENCES bin (id) ON DELETE SET NULL,
    -- Whether the vault held the message when it was deleted, which the confirmation says (D9).
    in_vault INTEGER NOT NULL CHECK (in_vault IN (0, 1)),
    CHECK ((trash_uidvalidity IS NULL) = (trash_uid IS NULL)),
    CHECK (trash_uid IS NULL OR trash_folder IS NOT NULL)
) STRICT;

-- The deletes newest first, which the TUI and `mail-archive deleted` list; and the lookup undo
-- makes for the mail it is to put back.
CREATE INDEX deleted_mail_by_time ON deleted_mail (account, deleted_at);
CREATE INDEX deleted_mail_by_uid ON deleted_mail (account, folder, uidvalidity, uid);

-- Down

DROP INDEX deleted_mail_by_uid;
DROP INDEX deleted_mail_by_time;
DROP TABLE deleted_mail;
