-- Per-message state (#6, docs/PLAN.md §5.4): the backup flag, indexes for the lookups that
-- match a header cache row to its vault copy, and the order search reads vault copies in.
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
-- other way, the UIDs that a vault copy was found for, which the index alone holds.
CREATE INDEX job_items_by_message ON job_items (folder, uidvalidity, uid) WHERE state = 'done';
CREATE INDEX job_items_by_copy ON job_items (message, folder, uidvalidity, uid)
    WHERE state = 'done';

-- The copies by identity, as 0001 has them, with the date that search reads beside each: the
-- index alone then gives the copies of the messages a word matches, newest first.
DROP INDEX IF EXISTS messages_by_identity;
CREATE INDEX messages_by_identity ON messages (account, identity, internal_date);

-- The copies whose identity isn't known, as one rebuild-index restored before its size was
-- filled in, by their Message-ID, which with their length is how state matches them to the
-- server's.
CREATE INDEX messages_without_identity ON messages (account, message_id) WHERE identity IS NULL;

-- The copies on the backup drive, so that state's backup probes run only once there is one.
CREATE INDEX messages_backed_up ON messages (account) WHERE backed_up_at IS NOT NULL;

-- The copies newest first by INTERNALDATE, which search reads in that order until a page is
-- full; and those without one, which it sorts apart.
CREATE INDEX messages_by_date ON messages (internal_date DESC) WHERE internal_date IS NOT NULL;
CREATE INDEX messages_undated ON messages (account) WHERE internal_date IS NULL;

-- Down

DROP INDEX messages_undated;
DROP INDEX messages_by_date;
DROP INDEX messages_backed_up;
DROP INDEX messages_without_identity;
DROP INDEX messages_by_identity;
CREATE INDEX messages_by_identity ON messages (account, identity);
DROP INDEX job_items_by_copy;
DROP INDEX job_items_by_message;
DROP INDEX folders_by_name;
ALTER TABLE messages DROP COLUMN backed_up_at;
