-- Minimal rows threaded on Gmail, and those cached before (#242, docs/PLAN.md §5.5).
--
-- On Gmail a conversation is the message's X-GM-THRID (0007), which the minimal fetch now asks
-- for too. 0002's CHECK keeps a minimal row's gm_thrid NULL, with every column only a header
-- row fills, so a minimal row keeps it beside the row, as 0010 keeps what threads it there,
-- and the table isn't rebuilt:
-- - minimal_gm_thrid: the message's X-GM-THRID, Gmail only. NULL when it can't be read or
--   stored, and the row then threads as before: by its message's other rows, else by JWZ.
--
-- A minimal row cached before lacks some of what the minimal fetch now reads: one cached before
-- 0010 all of its header, one cached before this its X-GM-THRID. Its columns can't tell it from
-- a row whose header names nothing, or whose X-GM-THRID couldn't be read: NULL either way. So
-- each minimal row also says which version of the minimal fetch read it:
-- - minimal_fetch: mail_archive.core.sync.MINIMAL_FETCH as sync wrote the row; NULL for every
--   minimal row cached before this migration, 0010's included.
-- The daily retry (0003) fetches a minimal row of another version again with the minimal
-- fetch, if its header row still can't be read, and fills what it lacks in place, at most once
-- a day per folder, and only in a sync that examines the folder anyway. Whatever later adds a
-- column to the minimal fetch raises MINIMAL_FETCH, and the retry fills that column the same
-- way, with no migration of the rows.
--
-- Only a minimal row holds either: each column's CHECK keeps it NULL on a header row. So the
-- daily retry, as it replaces a minimal row with the header row it reads, clears them, as it
-- clears 0010's. Only cache.db changes.

-- Up

ALTER TABLE server_messages ADD COLUMN minimal_gm_thrid INTEGER
    CHECK (unreadable_headers = 1 OR minimal_gm_thrid IS NULL);
ALTER TABLE server_messages ADD COLUMN minimal_fetch INTEGER
    CHECK (unreadable_headers = 1 OR minimal_fetch IS NULL);

-- Down

-- Without minimal_gm_thrid a Gmail minimal row threads by its message's other rows or by JWZ
-- again, so the rows that held one lose their threads, and the next update threads them as 0010
-- does.
UPDATE server_messages SET thread = NULL WHERE minimal_gm_thrid IS NOT NULL;

ALTER TABLE server_messages DROP COLUMN minimal_fetch;
ALTER TABLE server_messages DROP COLUMN minimal_gm_thrid;
