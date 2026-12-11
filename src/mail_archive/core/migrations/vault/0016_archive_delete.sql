-- Archive & delete (#14, docs/PLAN.md §5.6): the journal's guards for the one job that removes
-- mail from a server, and where it put each message.
--
-- An archive & delete job's items go pending -> written -> verified -> deleted -> done, or end
-- failed or skipped (0001's job_items_move_forward keeps them moving forward). The triggers
-- below hold D9's invariant 1 in vault.db itself, whatever the code above it does:
-- - an item reaches deleted only from verified: its vault copy checked against the disk in its
--   own job, before the server command was sent;
-- - only an archive & delete job's items are ever verified or deleted, so an archive job,
--   archive-everything's included (#31), can't record a delete;
-- - an item's folder, UIDVALIDITY and UID never change once journaled, so a delete always names
--   the message verified, under the UIDVALIDITY it was verified under.
--
-- job_items.trash_uidvalidity and trash_uid: where a delete to Trash put the message, as the
-- server's COPYUID named it, written with the deleted state so that a run resumed after a crash
-- can still write the message's row in the Trash folder of the header cache. NULL in expunge
-- mode, and when the server named no copy, as one without UIDPLUS doesn't.

-- Up

ALTER TABLE job_items ADD COLUMN trash_uidvalidity INTEGER;
ALTER TABLE job_items ADD COLUMN trash_uid INTEGER
    CHECK ((trash_uid IS NULL) = (trash_uidvalidity IS NULL));

CREATE TRIGGER job_items_delete_only_verified
BEFORE UPDATE OF state ON job_items
WHEN NEW.state = 'deleted' AND OLD.state IS NOT 'verified'
BEGIN
    SELECT RAISE(ABORT, 'a job item is deleted only once verified');
END;

CREATE TRIGGER job_items_delete_only_in_archive_delete
BEFORE UPDATE OF state ON job_items
WHEN NEW.state IN ('verified', 'deleted')
    AND (SELECT kind FROM jobs WHERE id = NEW.job_id) IS NOT 'archive-delete'
BEGIN
    SELECT RAISE(ABORT, 'only an archive & delete job verifies or deletes');
END;

CREATE TRIGGER job_items_keep_their_message
BEFORE UPDATE OF folder, uidvalidity, uid ON job_items
WHEN NEW.folder IS NOT OLD.folder OR NEW.uidvalidity IS NOT OLD.uidvalidity
    OR NEW.uid IS NOT OLD.uid
BEGIN
    SELECT RAISE(ABORT, 'a job item names the same message for good');
END;

-- Down

DROP TRIGGER job_items_keep_their_message;
DROP TRIGGER job_items_delete_only_in_archive_delete;
DROP TRIGGER job_items_delete_only_verified;
ALTER TABLE job_items DROP COLUMN trash_uid;
ALTER TABLE job_items DROP COLUMN trash_uidvalidity;
