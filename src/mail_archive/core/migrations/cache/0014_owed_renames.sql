-- The renames of vault files that a sync owes its flag changes (#420, docs/PLAN.md §5.5 step 8a).
--
-- While the server has a message, its vault file's name follows its flags (decisions D2): the
-- sync command, the TUI's sync job and each live-updates watcher rename the files of the flag
-- changes they read, under the vault's lock, which nothing waits for. Once a sync has written a
-- change into the cache, no later sync finds it changed, so a rename that the lock turned away,
-- because another command held the vault, would never be made. So each change is noted here
-- before it is renamed, and its row stays until the rename is made: by the same sync, once it has
-- the lock, or by whichever holds the lock next, a later sync, a watcher's, or the end of one of
-- the TUI's own jobs. It is made to the flags the message's row holds then, never the flags the
-- sync read, so that it can't put back flags older than a write's of the app's own; and a row
-- whose flags changed after they were read stays, for the next one.
--
-- One row per server_messages row that owes one; it goes with that row. The cache is disposable,
-- so these go with it too: a new cache.db owes nothing.

-- Up

CREATE TABLE owed_renames (
    message INTEGER PRIMARY KEY REFERENCES server_messages (id) ON DELETE CASCADE
) STRICT;

-- Down

DROP TABLE owed_renames;
