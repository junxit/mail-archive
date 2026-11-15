-- Conversations (#10, docs/PLAN.md §5.5): the thread each message belongs to, as
-- mail_archive.core.conversations works it out with the JWZ algorithm, or from Gmail's
-- X-GM-THRID.
--
-- threads holds one row per conversation of an account. Its id is the conversation's thread id,
-- which the list, the thread view, Explorer (#11), saved views (#12), compose (#19) and the chat
-- view (#22) key on, with the account. It stays the same across syncs: a message that joins a
-- thread takes its id, and when JWZ joins two threads into one, the joined thread keeps the id of
-- the one whose root is older (started). A Gmail conversation keeps Gmail's X-GM-THRID beside its
-- id, and is never joined with another. No id is given twice (AUTOINCREMENT): the id of a thread
-- that a join removes, the newest's too, names no later one.
--
-- server_messages.thread is each row's thread: every row of the account, present or not, since a
-- vault copy shows in its message's thread through the rows that are its server copies, by
-- identity or by provenance, as state matches them (docs/PLAN.md §5.4). It is NULL until
-- mail_archive.core.conversations.update() threads the row, which sync does after each folder;
-- until then the list shows the row as a conversation of its own. A row whose headers sync reads
-- again has its thread set back to NULL, so it is threaded again with what it now says.
--
-- thread_mentions is JWZ's table of Message-IDs, kept: every Message-ID that a thread's messages
-- carry or refer to, with the thread. A message that arrives later and names one of them, as a
-- reply names its parent, or a parent that a reply named before it arrived, is threaded again with
-- those threads' messages alone, so a sync recomputes only the threads it touches. An ID that
-- messages of two threads name is kept under both, since JWZ can leave them apart (two replies
-- whose References disagree), and recomputing either must take the other into account.

-- Up

CREATE TABLE threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    gm_thrid INTEGER,           -- X-GM-THRID, for a Gmail conversation; NULL for one JWZ made
    -- The earliest INTERNALDATE among its messages, else their earliest Date header: which of
    -- two threads that JWZ joins has the older root, whose id the joined thread keeps. NULL when
    -- none of its messages has a date.
    started INTEGER
) STRICT;

CREATE INDEX threads_by_account ON threads (account);
CREATE UNIQUE INDEX threads_by_gm_thrid ON threads (account, gm_thrid) WHERE gm_thrid IS NOT NULL;

ALTER TABLE server_messages ADD COLUMN thread INTEGER REFERENCES threads (id) ON DELETE SET NULL;

-- A thread's rows, for its messages and for a merge, which gives them another thread; and the
-- index the foreign key above needs.
CREATE INDEX server_messages_by_thread ON server_messages (thread);

-- A folder's present rows by thread, newest last: the list shows a conversation once in a folder,
-- at its newest row there, and finds whether a row has a newer one in its thread with one lookup.
CREATE INDEX server_messages_conversations ON server_messages (folder_id, thread, internal_date)
    WHERE present = 1;

-- The rows that have no thread yet, which the next update threads.
CREATE INDEX server_messages_unthreaded ON server_messages (account) WHERE thread IS NULL;

CREATE TABLE thread_mentions (
    account TEXT NOT NULL,
    message_id TEXT NOT NULL,   -- normalize_message_id() of the ID
    thread INTEGER NOT NULL REFERENCES threads (id) ON DELETE CASCADE,
    PRIMARY KEY (account, message_id, thread)
) STRICT, WITHOUT ROWID;

CREATE INDEX thread_mentions_by_thread ON thread_mentions (thread);

-- Down

DROP INDEX thread_mentions_by_thread;
DROP TABLE thread_mentions;
DROP INDEX server_messages_unthreaded;
DROP INDEX server_messages_conversations;
DROP INDEX server_messages_by_thread;
ALTER TABLE server_messages DROP COLUMN thread;
DROP INDEX threads_by_gm_thrid;
DROP INDEX threads_by_account;
DROP TABLE threads;
