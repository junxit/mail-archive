-- Bulk Delete as a journaled job (#15; docs/decisions.md D9, invariants 1 and 6): a plain delete,
-- which needs no vault copy, journaled before any delete is sent to the server, so that a kill,
-- a crash or a dropped connection leaves the journal saying what may have happened, for the next
-- run of the job to settle from the server (docs/PLAN.md §5.6).
--
-- A plain delete job's items go pending -> deleted -> done, or end failed or skipped (0001's
-- job_items_move_forward keeps them moving forward):
-- - job_items.sent_at: when the run was about to send the item's delete, in Unix seconds; NULL
--   before. An item still pending with sent_at set may have left the server: the next run asks
--   the server (UID SEARCH, under the item's UIDVALIDITY) before it sends anything for it.
-- - job_items.bin_entry: the vault bin entry keeping a copy of the item's bytes, for mail that was
--   cached but never archived: made and flushed before its delete is sent, linked from its
--   deleted-mail row once the server has taken it, and dropped if the server keeps the message.
--
-- The triggers below hold, whatever the code above them writes:
-- - sent_at is set only on a plain delete's pending item, while its job is active, once: never
--   changed or cleared after; and no item is journaled with it, or with a bin entry;
-- - a plain delete's item reaches deleted only from pending, once sent_at is set, and done only
--   from deleted; it is never fetched, written or verified;
-- - only an archive & delete job verifies, as 0016 has it; and only an archive & delete or a
--   plain delete job deletes. 0016's job_items_delete_only_verified now holds for archive &
--   delete jobs alone, and its job_items_delete_only_in_archive_delete is split in two.
--
-- Numbered 0017 since the loader takes no gaps: #18's outbox (pull request #461) is 0017 too, and
-- whichever lands later renumbers.

-- Up

ALTER TABLE job_items ADD COLUMN sent_at INTEGER;
ALTER TABLE job_items ADD COLUMN bin_entry INTEGER REFERENCES bin (id) ON DELETE SET NULL;

DROP TRIGGER job_items_delete_only_verified;
DROP TRIGGER job_items_delete_only_in_archive_delete;

CREATE TRIGGER job_items_delete_only_verified
BEFORE UPDATE OF state ON job_items
WHEN NEW.state = 'deleted'
    AND (SELECT kind FROM jobs WHERE id = NEW.job_id) IS 'archive-delete' AND (
    OLD.state IS NOT 'verified'
    OR NEW.server_sha256 IS NULL
    OR NEW.server_sha256 IS NOT (SELECT sha256 FROM messages WHERE id = NEW.message)
)
BEGIN
    SELECT RAISE(ABORT, 'a job item is deleted only once verified, while its vault row records its server_sha256');
END;

CREATE TRIGGER job_items_verify_only_in_archive_delete
BEFORE UPDATE OF state ON job_items
WHEN NEW.state = 'verified'
    AND (SELECT kind FROM jobs WHERE id = NEW.job_id) IS NOT 'archive-delete'
BEGIN
    SELECT RAISE(ABORT, 'only an archive & delete job verifies');
END;

CREATE TRIGGER job_items_delete_only_in_delete_jobs
BEFORE UPDATE OF state ON job_items
WHEN NEW.state = 'deleted'
    AND (SELECT kind FROM jobs WHERE id = NEW.job_id) NOT IN ('archive-delete', 'plain-delete')
BEGIN
    SELECT RAISE(ABORT, 'only an archive & delete or a plain delete job deletes');
END;

CREATE TRIGGER job_items_plain_delete_steps
BEFORE UPDATE OF state ON job_items
WHEN NEW.state IS NOT OLD.state
    AND (SELECT kind FROM jobs WHERE id = NEW.job_id) IS 'plain-delete' AND (
    NEW.state IN ('fetched', 'written', 'verified')
    OR (NEW.state = 'deleted' AND (OLD.state IS NOT 'pending' OR NEW.sent_at IS NULL))
    OR (NEW.state = 'done' AND OLD.state IS NOT 'deleted')
)
BEGIN
    SELECT RAISE(ABORT, 'a plain delete''s item is deleted only once its delete was sent, and done only once deleted');
END;

CREATE TRIGGER job_items_sent_once
BEFORE UPDATE OF sent_at ON job_items
WHEN NEW.sent_at IS NOT OLD.sent_at AND (
    OLD.sent_at IS NOT NULL
    OR OLD.state IS NOT 'pending'
    OR (SELECT kind FROM jobs WHERE id = NEW.job_id) IS NOT 'plain-delete'
    OR (SELECT state FROM jobs WHERE id = NEW.job_id) IS NOT 'active'
)
BEGIN
    SELECT RAISE(ABORT, 'a plain delete''s pending item is marked sent once, while its job is active');
END;

CREATE TRIGGER job_items_journaled_unsent
BEFORE INSERT ON job_items
WHEN NEW.sent_at IS NOT NULL OR NEW.bin_entry IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'a job item is journaled before its delete is sent');
END;

-- Down

DROP TRIGGER job_items_journaled_unsent;
DROP TRIGGER job_items_sent_once;
DROP TRIGGER job_items_plain_delete_steps;
DROP TRIGGER job_items_delete_only_in_delete_jobs;
DROP TRIGGER job_items_verify_only_in_archive_delete;
DROP TRIGGER job_items_delete_only_verified;

CREATE TRIGGER job_items_delete_only_verified
BEFORE UPDATE OF state ON job_items
WHEN NEW.state = 'deleted' AND (
    OLD.state IS NOT 'verified'
    OR NEW.server_sha256 IS NULL
    OR NEW.server_sha256 IS NOT (SELECT sha256 FROM messages WHERE id = NEW.message)
)
BEGIN
    SELECT RAISE(ABORT, 'a job item is deleted only once verified, while its vault row records its server_sha256');
END;

CREATE TRIGGER job_items_delete_only_in_archive_delete
BEFORE UPDATE OF state ON job_items
WHEN NEW.state IN ('verified', 'deleted')
    AND (SELECT kind FROM jobs WHERE id = NEW.job_id) IS NOT 'archive-delete'
BEGIN
    SELECT RAISE(ABORT, 'only an archive & delete job verifies or deletes');
END;

ALTER TABLE job_items DROP COLUMN bin_entry;
ALTER TABLE job_items DROP COLUMN sent_at;
