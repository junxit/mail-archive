-- Vault copies threaded from their own files (#103, docs/PLAN.md §5.5): a vault copy whose
-- message the header cache has no row for, as one that left the server before this cache.db was
-- made, is threaded into its conversation by the Message-ID, References and In-Reply-To its own
-- bytes hold, which its row of bodies keeps.
--
-- message_id, in_reply_to and refs are what mail_archive.core.search.read_document() reads of a
-- message's own header, as sync reads a header row's: the first Message-ID field, normalized as
-- normalize_message_id() does, and the first In-Reply-To and References fields, unfolded.
-- Untrusted text, like every text column (D20); nothing shows them.
--
-- thread is the conversation of a body that mail_archive.core.conversations threaded: one whose
-- key no row of server_messages has, by identity, nor by the folder, UIDVALIDITY and UID it was
-- archived from (search.BodyKey), the ways a vault copy is in its server copies' thread
-- (conversations.VAULT_THREAD). Every other body's is NULL: its vault copies are in the thread
-- of the rows that are their server copies. A body that a new row of server_messages turns out
-- to be a copy of loses its thread, and the thread it leaves is worked out again.
--
-- to_thread is 1 until conversations.update() has seen the body: threaded it, or found the rows
-- of its message in the header cache. A body takes 1 as it is written, so a sync, or the TUI's
-- indexing, threads what was indexed since, once the account has had a complete sweep: before
-- it, the header cache can't tell a copy of mail in a folder not synced yet from mail only in
-- the vault.
--
-- The bodies indexed before this migration hold no such headers. Those of mail the header cache
-- has rows for don't need them, so they stay. The others, as those that a new cache.db indexed
-- for mail only in the vault, are deleted with their rows of body_index, so that the next
-- indexing reads their files again, as it does for a new cache.db, and they are threaded then.
-- Only cache.db changes: it is disposable (D8), and vault.db and the vault's files never do.

-- Up

ALTER TABLE bodies ADD COLUMN message_id TEXT;
ALTER TABLE bodies ADD COLUMN in_reply_to TEXT;
ALTER TABLE bodies ADD COLUMN refs TEXT;
ALTER TABLE bodies ADD COLUMN thread INTEGER REFERENCES threads (id) ON DELETE SET NULL;
ALTER TABLE bodies ADD COLUMN to_thread INTEGER NOT NULL DEFAULT 1;

-- A thread's bodies, for its messages, for the list's grouping, and for a merge, which gives them
-- another thread; and the index the foreign key above needs.
CREATE INDEX bodies_by_thread ON bodies (thread);

-- The bodies that conversations.update() hasn't seen yet.
CREATE INDEX bodies_to_thread ON bodies (account) WHERE to_thread = 1;

DELETE FROM bodies
WHERE NOT EXISTS (
    SELECT 1 FROM server_messages s WHERE s.account = bodies.account AND s.identity = bodies.identity
) AND NOT EXISTS (
    SELECT 1 FROM folders g JOIN server_messages s ON s.folder_id = g.id
    WHERE g.account = bodies.account AND g.name = bodies.folder
        AND s.uidvalidity = bodies.uidvalidity AND s.uid = bodies.uid
);

UPDATE bodies SET to_thread = 0;

-- Down

DROP INDEX bodies_to_thread;
DROP INDEX bodies_by_thread;
ALTER TABLE bodies DROP COLUMN to_thread;
ALTER TABLE bodies DROP COLUMN thread;
ALTER TABLE bodies DROP COLUMN refs;
ALTER TABLE bodies DROP COLUMN in_reply_to;
ALTER TABLE bodies DROP COLUMN message_id;
