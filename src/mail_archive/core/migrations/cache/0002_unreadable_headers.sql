-- Minimal rows (#56): a message whose header row can't be read still gets a row, so its folder
-- and its account's sweep can complete (decisions D9, invariant 3; docs/PLAN.md §5.5).
--
-- What a minimal row holds. Sync fetches only what the message's identity and presence need:
-- UID FETCH of RFC822.SIZE and BODY.PEEK[HEADER], the whole header, which it reads the
-- Message-ID from, plus X-GM-MSGID on Gmail. So a row with unreadable_headers = 1 holds:
-- - account, folder_id, uidvalidity and uid, as every row does: where the message is;
-- - identity, from mail_archive.core.identity.message_identity(), with the same RFC822.SIZE and
--   Message-ID as any other row for the message, so it matches the message's other rows and its
--   vault copy. NULL off Gmail when the message has no Message-ID, as for any row;
-- - message_id and size, and on Gmail gm_msgid;
-- - present and superseded, kept as for any row.
-- Every other column is NULL: gm_thrid, labels, flags, internal_date, subject, the From, To and
-- Cc columns, date, has_attachment, in_reply_to, refs, list_unsubscribe, precedence and
-- auto_submitted. Labels and flags are unknown, not empty, until the daily retry (0003) reads the
-- message's header row and replaces the minimal row with it.
--
-- unreadable_headers is 0 or 1, and a row with 0 is a header row, as before. Two CHECKs hold
-- each kind of row to that: a header row has every column that 0001 made NOT NULL, and a
-- minimal row has every column listed above NULL. SQLite can't drop a NOT NULL constraint in
-- place, so both sections rebuild the table: the old one is renamed aside, and the new one is
-- created under the real name, so its stored definition is exactly what is written here.

-- Up

ALTER TABLE server_messages RENAME TO server_messages_0001;

-- One row per message in a swept folder, under one UIDVALIDITY.
CREATE TABLE server_messages (
    id INTEGER PRIMARY KEY,
    account TEXT NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    folder_id INTEGER NOT NULL REFERENCES folders (id) ON DELETE CASCADE,
    uidvalidity INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    identity TEXT,                     -- mail_archive.core.identity.message_identity()
    message_id TEXT,                   -- normalize_message_id() of the Message-ID header
    gm_msgid INTEGER,                  -- X-GM-MSGID, Gmail only
    gm_thrid INTEGER,                  -- X-GM-THRID, Gmail only
    labels TEXT,                       -- X-GM-LABELS, sorted; NULL off Gmail
    flags TEXT,                        -- sorted, as normalize_flags() spells them
    internal_date INTEGER,             -- INTERNALDATE, which sorts and dates mail (D18)
    size INTEGER NOT NULL,             -- RFC822.SIZE, as the server reports it
    subject TEXT,                      -- decoded; untrusted, like every text column (D20)
    from_name TEXT,                    -- the first From mailbox
    from_address TEXT,                 -- normalize_address() of it
    to_names TEXT,                     -- names and normalized addresses, in step:
    to_addresses TEXT,                 -- to_names[i] goes with to_addresses[i]; a name can be null
    cc_names TEXT,
    cc_addresses TEXT,
    date INTEGER,                      -- the Date header, the sender's claim
    has_attachment INTEGER,
    in_reply_to TEXT,                  -- as written
    refs TEXT,                         -- the References header, unfolded
    list_unsubscribe TEXT,
    precedence TEXT,
    auto_submitted TEXT,
    -- 1 for a minimal row: the message's header row couldn't be read, so the row holds only
    -- where the message is, its identity, message_id and size, and gm_msgid on Gmail. Its
    -- other columns are NULL, flags and internal_date included (see the top of this file).
    unreadable_headers INTEGER NOT NULL DEFAULT 0 CHECK (unreadable_headers IN (0, 1)),
    present INTEGER NOT NULL DEFAULT 1,     -- 0 once expunged, superseded, or its folder is gone
    superseded INTEGER NOT NULL DEFAULT 0,  -- 1 once the folder's UIDVALIDITY has changed
    UNIQUE (folder_id, uidvalidity, uid),
    -- A header row has every column that 0001 made NOT NULL.
    CHECK (
        unreadable_headers = 1 OR (
            flags IS NOT NULL AND internal_date IS NOT NULL AND to_names IS NOT NULL
            AND to_addresses IS NOT NULL AND cc_names IS NOT NULL AND cc_addresses IS NOT NULL
            AND has_attachment IS NOT NULL
        )
    ),
    -- A minimal row has none of the columns that only a header row fills.
    CHECK (
        unreadable_headers = 0 OR (
            gm_thrid IS NULL AND labels IS NULL AND flags IS NULL AND internal_date IS NULL
            AND subject IS NULL AND from_name IS NULL AND from_address IS NULL
            AND to_names IS NULL AND to_addresses IS NULL AND cc_names IS NULL
            AND cc_addresses IS NULL AND date IS NULL AND has_attachment IS NULL
            AND in_reply_to IS NULL AND refs IS NULL AND list_unsubscribe IS NULL
            AND precedence IS NULL AND auto_submitted IS NULL
        )
    )
) STRICT;

INSERT INTO server_messages (
    id, account, folder_id, uidvalidity, uid, identity, message_id, gm_msgid, gm_thrid, labels,
    flags, internal_date, size, subject, from_name, from_address, to_names, to_addresses,
    cc_names, cc_addresses, date, has_attachment, in_reply_to, refs, list_unsubscribe,
    precedence, auto_submitted, present, superseded
)
SELECT
    id, account, folder_id, uidvalidity, uid, identity, message_id, gm_msgid, gm_thrid, labels,
    flags, internal_date, size, subject, from_name, from_address, to_names, to_addresses,
    cc_names, cc_addresses, date, has_attachment, in_reply_to, refs, list_unsubscribe,
    precedence, auto_submitted, present, superseded
FROM server_messages_0001;

DROP TABLE server_messages_0001;

CREATE INDEX server_messages_by_identity ON server_messages (account, identity);
CREATE INDEX server_messages_by_date ON server_messages (folder_id, internal_date);
-- Sync counts each folder's minimal rows on every run, a quiet one included.
CREATE INDEX server_messages_unreadable ON server_messages (folder_id) WHERE unreadable_headers = 1;

-- Down

ALTER TABLE server_messages RENAME TO server_messages_0002;

-- 0001 has no room for a minimal row, so they are dropped. Each stood for a message still on the
-- server, which the cache would no longer know, so whatever relied on them goes too: the folder
-- forgets its state and is stale, so the next sync looks in it again, and the account no longer
-- reads as completely swept until a sweep completes (D9, invariant 3).
UPDATE folders SET
    uidnext = NULL, messages = NULL, highest_modseq = NULL, last_complete_sweep = NULL, stale = 1
WHERE id IN (
    SELECT folder_id FROM server_messages_0002 WHERE unreadable_headers = 1 AND present = 1
);
UPDATE accounts SET dirty = 1
WHERE id IN (
    SELECT account FROM server_messages_0002 WHERE unreadable_headers = 1 AND present = 1
);

-- One row per message in a swept folder, under one UIDVALIDITY.
CREATE TABLE server_messages (
    id INTEGER PRIMARY KEY,
    account TEXT NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    folder_id INTEGER NOT NULL REFERENCES folders (id) ON DELETE CASCADE,
    uidvalidity INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    identity TEXT,                     -- mail_archive.core.identity.message_identity()
    message_id TEXT,                   -- normalize_message_id() of the Message-ID header
    gm_msgid INTEGER,                  -- X-GM-MSGID, Gmail only
    gm_thrid INTEGER,                  -- X-GM-THRID, Gmail only
    labels TEXT,                       -- X-GM-LABELS, sorted; NULL off Gmail
    flags TEXT NOT NULL,               -- sorted, as normalize_flags() spells them
    internal_date INTEGER NOT NULL,    -- INTERNALDATE, which sorts and dates mail (D18)
    size INTEGER NOT NULL,             -- RFC822.SIZE, as the server reports it
    subject TEXT,                      -- decoded; untrusted, like every text column (D20)
    from_name TEXT,                    -- the first From mailbox
    from_address TEXT,                 -- normalize_address() of it
    to_names TEXT NOT NULL,            -- names and normalized addresses, in step:
    to_addresses TEXT NOT NULL,        -- to_names[i] goes with to_addresses[i]; a name can be null
    cc_names TEXT NOT NULL,
    cc_addresses TEXT NOT NULL,
    date INTEGER,                      -- the Date header, the sender's claim
    has_attachment INTEGER NOT NULL,
    in_reply_to TEXT,                  -- as written
    refs TEXT,                         -- the References header, unfolded
    list_unsubscribe TEXT,
    precedence TEXT,
    auto_submitted TEXT,
    present INTEGER NOT NULL DEFAULT 1,     -- 0 once expunged, superseded, or its folder is gone
    superseded INTEGER NOT NULL DEFAULT 0,  -- 1 once the folder's UIDVALIDITY has changed
    UNIQUE (folder_id, uidvalidity, uid)
) STRICT;

INSERT INTO server_messages (
    id, account, folder_id, uidvalidity, uid, identity, message_id, gm_msgid, gm_thrid, labels,
    flags, internal_date, size, subject, from_name, from_address, to_names, to_addresses,
    cc_names, cc_addresses, date, has_attachment, in_reply_to, refs, list_unsubscribe,
    precedence, auto_submitted, present, superseded
)
SELECT
    id, account, folder_id, uidvalidity, uid, identity, message_id, gm_msgid, gm_thrid, labels,
    flags, internal_date, size, subject, from_name, from_address, to_names, to_addresses,
    cc_names, cc_addresses, date, has_attachment, in_reply_to, refs, list_unsubscribe,
    precedence, auto_submitted, present, superseded
FROM server_messages_0002
WHERE unreadable_headers = 0;

DROP TABLE server_messages_0002;

CREATE INDEX server_messages_by_identity ON server_messages (account, identity);
CREATE INDEX server_messages_by_date ON server_messages (folder_id, internal_date);
