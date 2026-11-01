-- Per-message state (#6, docs/PLAN.md §5.4): the backup flag, and indexes for the lookups that
-- match a header cache row to its vault copy by where it came from.
--
-- server_gone_at, from 0001, is now written: mail_archive.core.state.record_server_gone() sets it
-- to the time of the complete sweep that first found a vault message on no folder of its
-- account's server, and clears it once a sweep finds the message there again.
--
-- Nothing here names missing_since, so a vault.db that an earlier build made without that column
-- still migrates, and vault.check_records() then says to move it aside, as it did before.

-- Up

-- When the backup mirror (#16) last verified its copy of the file; NULL until it has. A row with
-- it set is "on backup drive" (•), whatever its other state.
ALTER TABLE messages ADD COLUMN backed_up_at INTEGER;

-- A server folder's directory, by the name the server lists it under.
CREATE INDEX folders_by_name ON folders (account, name) WHERE name IS NOT NULL;

-- The vault copy a job found a message's bytes in, by the message's folder, UIDVALIDITY and
-- UID, for a message whose copy came from another UID, as after a UIDVALIDITY change; and the
-- other way, the UIDs that a vault copy was found for.
CREATE INDEX job_items_by_message ON job_items (folder, uidvalidity, uid) WHERE state = 'done';
CREATE INDEX job_items_by_copy ON job_items (message) WHERE state = 'done';

-- Down

DROP INDEX job_items_by_copy;
DROP INDEX job_items_by_message;
DROP INDEX folders_by_name;
ALTER TABLE messages DROP COLUMN backed_up_at;
