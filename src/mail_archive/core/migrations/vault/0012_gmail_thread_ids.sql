-- Gmail's conversations, kept with the mail (#157, docs/PLAN.md §5.3 and §5.5).
--
-- On Gmail a conversation is its messages' X-GM-THRID (cache migration 0007), which the header
-- cache knows only while it has a row of the message. Once the message has left Gmail, a
-- cache.db that never saw it, as a new one or another machine's, has no row of it, and nothing
-- can tell the id again: a file's own headers don't carry it. The vault keeps what can't be
-- re-derived (docs/PLAN.md §5.3), so vault.db keeps it too:
-- - messages.gm_thrid: the X-GM-THRID of the message a file holds, Gmail only. An archive
--   records what sync cached of it. A row recorded before this migration, or by rebuild-index
--   after vault.db was lost, gets it at the start of an archive of the account, from the header
--   cache's rows of its message, while this cache.db has one; rebuild-index keeps it, as it
--   keeps the X-GM-MSGID. NULL while it isn't known, and for good once no cache.db that saw the
--   message is left: when the header cache has no row of its message, such a copy threads by
--   its own file's headers (#103), as every Gmail copy did before.
-- - job_items.gm_thrid: the same, as sync cached it when the item was journaled, so that a job
--   resumed once cache.db is gone still records it.
-- Each is set only beside an X-GM-MSGID, as its CHECK holds.
--
-- Indexing for search keeps a copy's in its row of cache.db's bodies (cache migration 0012),
-- which threads it. Every row is kept as it is: the columns start NULL, and Down drops them
-- alone.

-- Up

ALTER TABLE messages ADD COLUMN gm_thrid INTEGER
    CHECK (gm_thrid IS NULL OR gm_msgid IS NOT NULL);
ALTER TABLE job_items ADD COLUMN gm_thrid INTEGER
    CHECK (gm_thrid IS NULL OR gm_msgid IS NOT NULL);

-- Down

ALTER TABLE job_items DROP COLUMN gm_thrid;
ALTER TABLE messages DROP COLUMN gm_thrid;
