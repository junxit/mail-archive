-- The header cache: each account's folders and the messages in them, as sync last saw them
-- (docs/PLAN.md §5.5). Times are Unix seconds, UTC; flags are 0 or 1; lists are JSON arrays.
-- The file is disposable: deleting it costs a full re-sync and nothing more.

-- Up

-- One row per synced account.
CREATE TABLE accounts (
    id TEXT PRIMARY KEY,
    -- When the last complete sweep of the account finished: LIST and every swept folder
    -- succeeded in one run, and a last round of STATUS found no mail had moved. Only a
    -- complete sweep can make a message "only copy" (decisions D9, invariant 3).
    last_complete_sweep INTEGER,
    -- 1 once a run that hasn't completed a sweep marks any message no longer present, in the
    -- same transaction; only a complete sweep sets it back to 0. A message that left one
    -- folder may be in another that run hasn't reached, so the account reads as completely
    -- swept only while last_complete_sweep IS NOT NULL AND dirty = 0.
    dirty INTEGER NOT NULL DEFAULT 0
) STRICT;

-- One row per folder a LIST has shown.
CREATE TABLE folders (
    id INTEGER PRIMARY KEY,
    account TEXT NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    name TEXT NOT NULL,                -- decoded from modified UTF-7
    delimiter TEXT,                    -- NULL when the server's namespace is flat
    special_use TEXT,                  -- such as \Sent, \Trash or \All
    selectable INTEGER NOT NULL,       -- 0 for \Noselect and \NonExistent
    swept INTEGER NOT NULL,            -- 1 when sync sweeps it: on Gmail, only \All, \Trash, \Junk
    listed INTEGER NOT NULL DEFAULT 1, -- 0 once a LIST no longer shows it
    -- What the cache holds, as of the folder's last complete sweep: the UIDVALIDITY of its
    -- rows, UIDNEXT and HIGHESTMODSEQ from the STATUS that began the sweep, and how many of
    -- its messages are present. A sync whose STATUS matches all four stops there.
    uidvalidity INTEGER,
    uidnext INTEGER,
    messages INTEGER,
    highest_modseq INTEGER,            -- NULL without CONDSTORE
    last_complete_sweep INTEGER,       -- when the folder last synced without an error
    last_flags_sweep INTEGER,          -- when every message's flags were last fetched
    stale INTEGER NOT NULL DEFAULT 0,  -- 1 while a sync changes the folder, and after one fails
    UNIQUE (account, name)
) STRICT;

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

CREATE INDEX server_messages_by_identity ON server_messages (account, identity);
CREATE INDEX server_messages_by_date ON server_messages (folder_id, internal_date);

-- Down

DROP INDEX server_messages_by_date;
DROP INDEX server_messages_by_identity;
DROP TABLE server_messages;
DROP TABLE folders;
DROP TABLE accounts;
