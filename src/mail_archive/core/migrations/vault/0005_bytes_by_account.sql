-- Bytes already anywhere in an account's vault count as archived (#90, docs/PLAN.md §5.6): the
-- archive job looks a fetched message's sha256 up among the account's vault rows, in any
-- folder, so a message another client moved or copied to another folder is linked to the file
-- that holds its bytes rather than written a second time. 0001's messages_by_sha256 is per
-- folder, on (folder_id, sha256), so it can't serve that lookup.
--
-- Nothing here names missing_since, as in 0002.

-- Up

CREATE INDEX messages_by_account_sha256 ON messages (account, sha256);

-- Down

DROP INDEX messages_by_account_sha256;
