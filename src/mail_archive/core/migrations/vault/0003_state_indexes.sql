-- 0002's indexes again (#6), for a vault.db that an earlier commit of #6's pull request made.
-- 0002 changed in place before its first release, so such a file is at version 2 without some
-- of the indexes 0002 adds now, and with earlier definitions of job_items_by_copy and
-- messages_by_identity. Each index is made here where it is missing, and those two are made
-- again as 0002 defines them now, so the file ends up as a new one does. A vault.db that 0002
-- made as it is now gains nothing.
--
-- Nothing here names missing_since, as in 0002.

-- Up

CREATE INDEX IF NOT EXISTS
    folders_by_name ON folders (account, name) WHERE name IS NOT NULL;
CREATE INDEX IF NOT EXISTS
    job_items_by_message ON job_items (folder, uidvalidity, uid) WHERE state = 'done';
DROP INDEX IF EXISTS job_items_by_copy;
CREATE INDEX job_items_by_copy ON job_items (message, folder, uidvalidity, uid)
    WHERE state = 'done';
DROP INDEX IF EXISTS messages_by_identity;
CREATE INDEX messages_by_identity ON messages (account, identity, internal_date);
CREATE INDEX IF NOT EXISTS
    messages_without_identity ON messages (account, message_id) WHERE identity IS NULL;
CREATE INDEX IF NOT EXISTS
    messages_backed_up ON messages (account) WHERE backed_up_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS
    messages_by_date ON messages (internal_date DESC) WHERE internal_date IS NOT NULL;
CREATE INDEX IF NOT EXISTS
    messages_undated ON messages (account) WHERE internal_date IS NULL;

-- Down

-- Version 2 has every index Up makes, as 0002 makes them now, so they stay, for 0002's own Down
-- to drop: dropping them here would leave a version 2 that 0002's Down can't undo. The two that
-- Up made again are made as 0002 defines them, and IF EXISTS lets that run on any vault.db.
DROP INDEX IF EXISTS job_items_by_copy;
CREATE INDEX job_items_by_copy ON job_items (message, folder, uidvalidity, uid)
    WHERE state = 'done';
DROP INDEX IF EXISTS messages_by_identity;
CREATE INDEX messages_by_identity ON messages (account, identity, internal_date);
