-- The daily retry (#65). Once a day at most, a sync that examines a folder anyway fetches the
-- header rows of the folder's minimal rows (0002) again, so a message whose headers can be read
-- now gets its header row in place of its minimal one (docs/PLAN.md §5.5). Each folder keeps
-- when it last did, as it keeps last_flags_sweep for the hourly flags fetch.

-- Up

-- When sync last fetched the header rows of the folder's minimal rows again. It is written as
-- the retry starts, so a folder retries at most once a day even when the retry fails or drops
-- the connection. NULL until the folder's first retry, and again once it is no longer listed or
-- swept.
ALTER TABLE folders ADD COLUMN last_header_retry INTEGER;

-- Down

ALTER TABLE folders DROP COLUMN last_header_retry;
