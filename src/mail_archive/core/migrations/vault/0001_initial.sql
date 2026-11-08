-- The vault's custody records (docs/PLAN.md §5.3): which directory each server folder maps to,
-- where each vault file came from, the accounts retired with mail in the vault, and the journal
-- of the jobs that wrote them (decisions D9, invariant 6). Unlike the header cache this file
-- isn't disposable; rebuild-index restores what it can from the files, and never deletes a row.
-- Times are Unix seconds, UTC; lists are JSON arrays.

-- Up

-- Each server folder that mail was archived from, and each level above one, with the
-- directory it maps to under Maildir/<account>/ (decisions D2). A mapping is chosen once; only
-- rebuild-index changes it, to record a directory renamed in letter case, or by a character a
-- disk ignores, and its subfolders' paths with it. Two sibling folders that a case-insensitive
-- disk would treat as one, such as "Work" and "work", get directories that it keeps apart, and
-- this table is where that is recorded.
CREATE TABLE folders (
    id INTEGER PRIMARY KEY,
    account TEXT NOT NULL,
    parent_id INTEGER REFERENCES folders (id),  -- the level above; NULL at the top
    segments TEXT NOT NULL,     -- the name split at the server's hierarchy delimiter
    -- The name as the server lists it. NULL for a row that rebuild-index made from a directory,
    -- until a server folder confirms it; such a row's segments are what its directory decodes
    -- to, which a disk that lists names decomposed (HFS+, exFAT, FAT32) may have rewritten, so
    -- they can be another folder's exactly: which folder it belongs to is told from its files.
    name TEXT,
    path TEXT NOT NULL,         -- the directory, relative to Maildir/<account>/, "/" between levels
    path_key TEXT NOT NULL,     -- the path as a case- and normalization-insensitive disk sees it
    UNIQUE (account, path_key)
) STRICT;

-- One confirmed row per server folder; an unconfirmed one may share its levels until then.
CREATE UNIQUE INDEX folders_by_levels ON folders (account, segments) WHERE name IS NOT NULL;

-- One row per message file in the vault: where it came from, and what it held when written.
CREATE TABLE messages (
    id INTEGER PRIMARY KEY,
    account TEXT NOT NULL,
    folder_id INTEGER NOT NULL REFERENCES folders (id),
    uidvalidity INTEGER,        -- the server's; NULL, with uid, for mail with an L<hash> name
    uid INTEGER,
    gm_msgid INTEGER,           -- X-GM-MSGID, Gmail only
    message_id TEXT,            -- normalize_message_id() of the file's Message-ID header
    identity TEXT,              -- message_identity(), when what it needs is known
    rfc822_size INTEGER,        -- RFC822.SIZE as the server reported it; NULL when unknown
    size INTEGER NOT NULL,      -- the file's length in bytes, when written
    -- Of the bytes the file held when written, which are the bytes the server sent, in lowercase
    -- hex. Nothing replaces it, so a file changed since still reads as changed.
    sha256 TEXT NOT NULL,
    file_name TEXT NOT NULL,    -- in the folder's cur/
    internal_date INTEGER,      -- INTERNALDATE (D18); NULL when unknown
    -- X-GM-LABELS when archived, sorted. NULL off Gmail, and on Gmail while they aren't known,
    -- as for a message whose headers sync couldn't read (#56), until the header cache has them.
    labels TEXT,
    archived_at INTEGER NOT NULL,
    server_gone_at INTEGER,     -- when a complete sweep first found no server copy (#6)
    -- When rebuild-index first found the file gone; NULL while it is there. Such a row is kept,
    -- since what it records can't be re-derived, but it is no copy: archiving fetches the
    -- message again, and the copy written takes the row back.
    missing_since INTEGER,
    CHECK ((uidvalidity IS NULL) = (uid IS NULL)),
    UNIQUE (folder_id, file_name),
    UNIQUE (folder_id, uidvalidity, uid)
) STRICT;

CREATE INDEX messages_by_identity ON messages (account, identity);
CREATE INDEX messages_by_sha256 ON messages (folder_id, sha256);
-- Gmail keeps one vault copy per message, keyed by X-GM-MSGID (D2).
CREATE UNIQUE INDEX messages_by_gm_msgid ON messages (account, gm_msgid)
    WHERE gm_msgid IS NOT NULL;

-- Accounts taken out of the config file while the vault holds their mail (D7). The mail stays,
-- and the id stays theirs: loading the config doesn't ask for it, and an account added with the
-- id again carries on with that mail, but only for the same user on the same server, so that
-- two accounts' mail never mixes under one id.
CREATE TABLE retired_accounts (
    account TEXT PRIMARY KEY,
    host TEXT NOT NULL,         -- the IMAP server its mail came from
    username TEXT NOT NULL,     -- the login its mail came from
    retired_at INTEGER NOT NULL
) STRICT;

-- The job journal: every multi-message operation, recorded before it starts (D9, invariant 6).
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,         -- 'archive'; #14 adds archive & delete
    account TEXT NOT NULL,
    params TEXT NOT NULL,       -- what it was asked to do, as canonical JSON
    state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'done', 'cancelled')),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    finished_at INTEGER
) STRICT;

CREATE INDEX jobs_by_account ON jobs (account, kind, state);

-- One row per message a job works on, with what it needs to fetch and record the message, so
-- that resuming never depends on the header cache.
CREATE TABLE job_items (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES jobs (id),
    folder TEXT NOT NULL,       -- the server folder, as sync listed it
    delimiter TEXT,             -- its hierarchy delimiter
    uidvalidity INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    gm_msgid INTEGER,
    size INTEGER NOT NULL,      -- RFC822.SIZE, as sync cached it
    internal_date INTEGER,      -- INTERNALDATE, as sync cached it; NULL when it couldn't read it
    labels TEXT,
    -- pending -> fetched -> written -> verified -> deleted -> done, or failed or skipped.
    -- Archiving goes from pending to done; #14's delete steps use the states between.
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN (
        'pending', 'fetched', 'written', 'verified', 'deleted', 'done', 'failed', 'skipped'
    )),
    message INTEGER REFERENCES messages (id) ON DELETE SET NULL,  -- the vault copy, once done
    error TEXT,                 -- why it failed or was skipped; untrusted text (D20)
    UNIQUE (job_id, folder, uidvalidity, uid)
) STRICT;

CREATE INDEX job_items_by_state ON job_items (job_id, state);

-- Items move only forward, and a finished one never moves again.
CREATE TRIGGER job_items_move_forward
BEFORE UPDATE OF state ON job_items
WHEN NEW.state IS NOT OLD.state AND (
    OLD.state IN ('done', 'failed', 'skipped')
    OR (CASE NEW.state WHEN 'pending' THEN 0 WHEN 'fetched' THEN 1 WHEN 'written' THEN 2
        WHEN 'verified' THEN 3 WHEN 'deleted' THEN 4 ELSE 5 END)
     < (CASE OLD.state WHEN 'pending' THEN 0 WHEN 'fetched' THEN 1 WHEN 'written' THEN 2
        WHEN 'verified' THEN 3 WHEN 'deleted' THEN 4 ELSE 5 END)
)
BEGIN
    SELECT RAISE(ABORT, 'a job item moves only forward');
END;

-- Items are journaled while their job is active, never after it has finished.
CREATE TRIGGER job_items_join_active_jobs
BEFORE INSERT ON job_items
WHEN (SELECT state FROM jobs WHERE id = NEW.job_id) IS NOT 'active'
BEGIN
    SELECT RAISE(ABORT, 'items can join only an active job');
END;

-- Items move only while their job is active: a finished or cancelled job does nothing more.
-- Only a change of state counts, so ON DELETE SET NULL on message still works.
CREATE TRIGGER job_items_move_in_active_jobs
BEFORE UPDATE OF state ON job_items
WHEN NEW.state IS NOT OLD.state AND (SELECT state FROM jobs WHERE id = NEW.job_id) IS NOT 'active'
BEGIN
    SELECT RAISE(ABORT, 'items move only while their job is active');
END;

-- A job finishes once: done or cancelled, it stays so.
CREATE TRIGGER jobs_finish_once
BEFORE UPDATE OF state ON jobs
WHEN NEW.state IS NOT OLD.state AND OLD.state IS NOT 'active'
BEGIN
    SELECT RAISE(ABORT, 'a finished job stays finished');
END;

-- Down

DROP TRIGGER jobs_finish_once;
DROP TRIGGER job_items_move_in_active_jobs;
DROP TRIGGER job_items_join_active_jobs;
DROP TRIGGER job_items_move_forward;
DROP INDEX job_items_by_state;
DROP TABLE job_items;
DROP INDEX jobs_by_account;
DROP TABLE jobs;
DROP TABLE retired_accounts;
DROP INDEX messages_by_gm_msgid;
DROP INDEX messages_by_sha256;
DROP INDEX messages_by_identity;
DROP TABLE messages;
DROP INDEX folders_by_levels;
DROP TABLE folders;
