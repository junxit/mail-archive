-- Linking by bytes (#78, docs/PLAN.md §5.4): what the header cache knows of each message's bytes,
-- and which rows sync fetched after their folder was renumbered.
--
-- sha256 is the sha256 of the message's bytes, in lowercase hex, once
-- mail_archive.core.links.link_by_bytes() has fetched them with BODY.PEEK[] to compare them with
-- the vault's copies; NULL until then. A message's bytes never change under its UID, so the hash
-- holds for as long as the row does, and no message is fetched for it twice. A row whose bytes
-- are known no longer keeps a vault copy's server copy unknown unless they are that copy's.
--
-- renumbered is 1 for a row that sync fetched after it found the folder's UIDVALIDITY changed, or
-- that link_by_bytes() found in a folder the vault's copies say was renumbered, as a new cache.db
-- can't tell from its own rows. A server may report another size for what it renumbers, so such
-- a row without a Message-ID could be any vault copy without one, wherever another client had
-- moved it before the renumbering, until its bytes say otherwise.

-- Up

ALTER TABLE server_messages ADD COLUMN sha256 TEXT;
ALTER TABLE server_messages ADD COLUMN renumbered INTEGER NOT NULL DEFAULT 0;

-- The present rows without a Message-ID whose bytes aren't known, by size: the ones that keep a
-- vault copy without a Message-ID unknown until their bytes are compared with it. They take the
-- place of 0004's index of every present row without a Message-ID, which state no longer reads.
DROP INDEX server_messages_present_without_message_id;
CREATE INDEX server_messages_unchecked_without_message_id ON server_messages (account, size)
    WHERE present = 1 AND message_id IS NULL AND sha256 IS NULL;

-- The same, of any size, among the rows sync fetched after a renumbering. renumbered is in the
-- key as well as the condition, so that a lookup of these rows reads this index, not the one
-- above.
CREATE INDEX server_messages_renumbered_without_message_id
    ON server_messages (account, renumbered)
    WHERE present = 1 AND message_id IS NULL AND renumbered = 1 AND sha256 IS NULL;

-- The present rows by the sha256 of their bytes, once known: a vault copy with those bytes is
-- on the server, whatever else its rows say.
CREATE INDEX server_messages_present_by_sha256 ON server_messages (account, sha256)
    WHERE present = 1 AND sha256 IS NOT NULL;

-- Down

DROP INDEX server_messages_present_by_sha256;
DROP INDEX server_messages_renumbered_without_message_id;
DROP INDEX server_messages_unchecked_without_message_id;
CREATE INDEX server_messages_present_without_message_id ON server_messages (account, size)
    WHERE present = 1 AND message_id IS NULL;
ALTER TABLE server_messages DROP COLUMN renumbered;
ALTER TABLE server_messages DROP COLUMN sha256;
