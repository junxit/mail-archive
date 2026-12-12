-- Archive & delete (#14, docs/PLAN.md §5.6): the journal's guards for the one job that removes
-- mail from a server, what each message's copy was compared with, and where it put each message.
--
-- An archive & delete job's items go pending -> written -> verified -> deleted -> done, or end
-- failed or skipped (0001's job_items_move_forward keeps them moving forward). The triggers
-- below hold the journal's side of D9's invariant 1 in vault.db itself, whatever the code above
-- it writes. They can't tell where a sha256 came from: that server_sha256 is the sha256 of the
-- bytes the server sent, fetched in the run that deletes, is the code's to make true
-- (jobs._DeleteRun._verify), and its tests'. What they hold:
-- - an item reaches deleted only from verified, and only while its vault row still records its
--   server_sha256, so a row re-pointed or changed since the check can't be deleted on;
-- - an item reaches verified only with a server_sha256, and only when its vault row records
--   that same sha256;
-- - an item is journaled before it is verified or deleted, never in either state already;
-- - only an archive & delete job's items are ever verified or deleted, so an archive job,
--   archive-everything's included (#31), can't record a delete; and a job's kind never
--   changes;
-- - an item's job, folder, delimiter, UIDVALIDITY and UID never change once journaled, nor its
--   server_sha256 once recorded, so a delete always names the message verified, under the
--   UIDVALIDITY it was verified under.
--
-- job_items.server_sha256: the sha256 of the bytes the server sent for the message in its job,
-- under the item's UIDVALIDITY, as the run that first fetched them recorded it: what its vault
-- copy must hold before the delete. NULL until the job has fetched them. A later run fetches
-- them again before any delete, and must get these bytes.
--
-- job_items.trash_uidvalidity and trash_uid: where a delete to Trash put the message, as the
-- server's COPYUID named it, written with the deleted state so that a run resumed after a crash
-- can still write the message's row in the Trash folder of the header cache. NULL in expunge
-- mode, and when the server named no copy, as one without UIDPLUS doesn't.

-- Up

ALTER TABLE job_items ADD COLUMN server_sha256 TEXT;
ALTER TABLE job_items ADD COLUMN trash_uidvalidity INTEGER;
ALTER TABLE job_items ADD COLUMN trash_uid INTEGER
    CHECK ((trash_uid IS NULL) = (trash_uidvalidity IS NULL));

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

CREATE TRIGGER job_items_verify_against_the_server
BEFORE UPDATE OF state ON job_items
WHEN NEW.state = 'verified' AND OLD.state IS NOT 'verified' AND (
    NEW.server_sha256 IS NULL
    OR NEW.server_sha256 IS NOT (SELECT sha256 FROM messages WHERE id = NEW.message)
)
BEGIN
    SELECT RAISE(ABORT, 'a job item is verified only against the bytes the server sent in its job');
END;

CREATE TRIGGER job_items_journaled_unverified
BEFORE INSERT ON job_items
WHEN NEW.state IN ('verified', 'deleted')
BEGIN
    SELECT RAISE(ABORT, 'a job item is journaled before it is verified or deleted');
END;

CREATE TRIGGER job_items_delete_only_in_archive_delete
BEFORE UPDATE OF state ON job_items
WHEN NEW.state IN ('verified', 'deleted')
    AND (SELECT kind FROM jobs WHERE id = NEW.job_id) IS NOT 'archive-delete'
BEGIN
    SELECT RAISE(ABORT, 'only an archive & delete job verifies or deletes');
END;

CREATE TRIGGER job_items_keep_their_message
BEFORE UPDATE OF job_id, folder, delimiter, uidvalidity, uid, server_sha256 ON job_items
WHEN NEW.job_id IS NOT OLD.job_id OR NEW.folder IS NOT OLD.folder
    OR NEW.delimiter IS NOT OLD.delimiter OR NEW.uidvalidity IS NOT OLD.uidvalidity
    OR NEW.uid IS NOT OLD.uid
    OR (OLD.server_sha256 IS NOT NULL AND NEW.server_sha256 IS NOT OLD.server_sha256)
BEGIN
    SELECT RAISE(ABORT, 'a job item names the same message for good');
END;

CREATE TRIGGER jobs_keep_their_kind
BEFORE UPDATE OF kind ON jobs
WHEN NEW.kind IS NOT OLD.kind
BEGIN
    SELECT RAISE(ABORT, 'a job keeps its kind');
END;

-- Down

DROP TRIGGER jobs_keep_their_kind;
DROP TRIGGER job_items_keep_their_message;
DROP TRIGGER job_items_delete_only_in_archive_delete;
DROP TRIGGER job_items_journaled_unverified;
DROP TRIGGER job_items_verify_against_the_server;
DROP TRIGGER job_items_delete_only_verified;
ALTER TABLE job_items DROP COLUMN trash_uid;
ALTER TABLE job_items DROP COLUMN trash_uidvalidity;
ALTER TABLE job_items DROP COLUMN server_sha256;
