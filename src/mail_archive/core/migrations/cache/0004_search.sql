-- Search (#6): full-text indexes over the mail the cache knows (docs/PLAN.md §4 and §5.4).
--
-- header_index holds one row per server_messages row, with the row's id as its rowid: its
-- subject, its sender's name and address, and every To and Cc name and address. Triggers keep it
-- in step with server_messages, so a sync indexes each header row in the transaction that writes
-- it, a minimal row (0002) included, which has none of those columns and so indexes nothing.
-- Only a write to those columns re-indexes a row: a change of flags, labels or presence doesn't.
--
-- body_index holds one row per row of bodies: what a message's own bytes say, its headers and
-- the text of its body, as mail_archive.core.search.index_body() reads them. Archived mail is
-- indexed from its vault file; #8 adds the bodies it fetches, and HTML parts. bodies keys each
-- message by its identity, else by where it was fetched from (search.BodyKey), so every copy of
-- a message shares one row, and it keeps the headers that search shows for mail the header
-- cache no longer has, such as mail only in the vault.
--
-- Both indexes are contentless (content=''): they hold the index alone, never a second copy of
-- what they index, and contentless_delete=1 lets a row be deleted or replaced by its rowid. The
-- trigram tokenizer matches any run of three or more characters, inside a word too ("isket"
-- finds "Brisket"), ignoring case, and remove_diacritics 1 folds accents away ("cafe" finds
-- "Café"). A term shorter than three characters matches nothing in them, so search falls back
-- to LIKE over the columns it can read, which bodies' text isn't among.

-- Up

CREATE VIRTUAL TABLE header_index USING fts5(
    subject, sender, recipients,
    content='', contentless_delete=1, tokenize='trigram remove_diacritics 1'
);

-- json_valid() guards each list, so that no value can fail the write that indexes it.
CREATE TRIGGER server_messages_indexed AFTER INSERT ON server_messages
BEGIN
    INSERT INTO header_index (rowid, subject, sender, recipients) VALUES (
        NEW.id,
        NEW.subject,
        concat_ws(' ', NEW.from_name, NEW.from_address),
        (
            SELECT group_concat(value, ' ') FROM (
                SELECT value FROM json_each(iif(json_valid(NEW.to_names), NEW.to_names, '[]'))
                UNION ALL
                SELECT value FROM json_each(
                    iif(json_valid(NEW.to_addresses), NEW.to_addresses, '[]')
                )
                UNION ALL
                SELECT value FROM json_each(iif(json_valid(NEW.cc_names), NEW.cc_names, '[]'))
                UNION ALL
                SELECT value FROM json_each(
                    iif(json_valid(NEW.cc_addresses), NEW.cc_addresses, '[]')
                )
            )
        )
    );
END;

CREATE TRIGGER server_messages_reindexed
AFTER UPDATE OF subject, from_name, from_address, to_names, to_addresses, cc_names, cc_addresses
ON server_messages
BEGIN
    DELETE FROM header_index WHERE rowid = OLD.id;
    INSERT INTO header_index (rowid, subject, sender, recipients) VALUES (
        NEW.id,
        NEW.subject,
        concat_ws(' ', NEW.from_name, NEW.from_address),
        (
            SELECT group_concat(value, ' ') FROM (
                SELECT value FROM json_each(iif(json_valid(NEW.to_names), NEW.to_names, '[]'))
                UNION ALL
                SELECT value FROM json_each(
                    iif(json_valid(NEW.to_addresses), NEW.to_addresses, '[]')
                )
                UNION ALL
                SELECT value FROM json_each(iif(json_valid(NEW.cc_names), NEW.cc_names, '[]'))
                UNION ALL
                SELECT value FROM json_each(
                    iif(json_valid(NEW.cc_addresses), NEW.cc_addresses, '[]')
                )
            )
        )
    );
END;

CREATE TRIGGER server_messages_unindexed AFTER DELETE ON server_messages
BEGIN
    DELETE FROM header_index WHERE rowid = OLD.id;
END;

-- The present rows by identity, for state's test of whether the server still has a message:
-- the index alone answers it, without reading the row.
CREATE INDEX server_messages_present_by_identity ON server_messages (account, identity)
    WHERE present = 1;

-- The present rows by Message-ID, for a vault copy whose identity isn't known, as one that
-- rebuild-index restored before its size was filled in: state matches it by Message-ID and the
-- file's length, and a row with its Message-ID and another size leaves it unknown.
CREATE INDEX server_messages_present_by_message_id ON server_messages (account, message_id)
    WHERE present = 1;

-- The present rows without a Message-ID, by size. A vault copy without one can't be traced once
-- it leaves the UID it was archived from, so state calls it only copy only when none of these
-- could be it.
CREATE INDEX server_messages_present_without_message_id ON server_messages (account, size)
    WHERE present = 1 AND message_id IS NULL;

-- The superseded rows without a Message-ID, by size. A server may report another size for what
-- it renumbered, so a vault copy without a Message-ID of the size of one of these could be any
-- present message without one, wherever another client moved it before the renumbering.
CREATE INDEX server_messages_superseded_without_message_id ON server_messages (account, size)
    WHERE superseded = 1 AND message_id IS NULL;

-- The present rows newest first, which search reads in that order until a page is full.
CREATE INDEX server_messages_present_by_date ON server_messages (internal_date DESC)
    WHERE present = 1;

-- The rows synced before this migration.
INSERT INTO header_index (rowid, subject, sender, recipients)
SELECT
    id,
    subject,
    concat_ws(' ', from_name, from_address),
    (
        SELECT group_concat(value, ' ') FROM (
            SELECT value FROM json_each(iif(json_valid(to_names), to_names, '[]'))
            UNION ALL
            SELECT value FROM json_each(iif(json_valid(to_addresses), to_addresses, '[]'))
            UNION ALL
            SELECT value FROM json_each(iif(json_valid(cc_names), cc_names, '[]'))
            UNION ALL
            SELECT value FROM json_each(iif(json_valid(cc_addresses), cc_addresses, '[]'))
        )
    )
FROM server_messages;

-- One row per message whose own bytes have been indexed, keyed by exactly one of: its identity;
-- for mail without one, the folder, UIDVALIDITY and UID it was fetched under; or, for a vault
-- file whose folder no server folder has confirmed, the sha256 of its bytes (search.BodyKey).
CREATE TABLE bodies (
    id INTEGER PRIMARY KEY,
    account TEXT NOT NULL,
    identity TEXT,               -- mail_archive.core.identity.message_identity()
    folder TEXT,                 -- the server folder's name, as sync lists it
    uidvalidity INTEGER,
    uid INTEGER,
    sha256 TEXT,                 -- of the file's bytes, in lowercase hex
    -- What the indexed text covers (search.BodyText): 1 for its text/plain parts. #8 adds 2,
    -- with its HTML parts converted to text, and indexes again each body below that.
    source INTEGER NOT NULL,
    -- The message's headers, as its bytes give them. Untrusted text, like every text column
    -- (D20); recipients holds every To and Cc name and address, separated by spaces.
    subject TEXT,
    from_name TEXT,
    from_address TEXT,           -- normalize_address() of it
    recipients TEXT,
    date INTEGER,                -- the Date header, the sender's claim (D18)
    has_attachment INTEGER NOT NULL,
    indexed_at INTEGER NOT NULL,
    CHECK ((identity IS NOT NULL) + (folder IS NOT NULL) + (sha256 IS NOT NULL) = 1),
    CHECK ((folder IS NULL) = (uidvalidity IS NULL) AND (folder IS NULL) = (uid IS NULL))
) STRICT;

CREATE UNIQUE INDEX bodies_by_identity ON bodies (account, identity) WHERE identity IS NOT NULL;
CREATE UNIQUE INDEX bodies_by_place ON bodies (account, folder, uidvalidity, uid)
    WHERE folder IS NOT NULL;
CREATE UNIQUE INDEX bodies_by_sha256 ON bodies (account, sha256) WHERE sha256 IS NOT NULL;

CREATE VIRTUAL TABLE body_index USING fts5(
    subject, sender, recipients, body,
    content='', contentless_delete=1, tokenize='trigram remove_diacritics 1'
);

CREATE TRIGGER bodies_unindexed AFTER DELETE ON bodies
BEGIN
    DELETE FROM body_index WHERE rowid = OLD.id;
END;

-- Down

DROP TRIGGER bodies_unindexed;
DROP TABLE body_index;
DROP INDEX bodies_by_sha256;
DROP INDEX bodies_by_place;
DROP INDEX bodies_by_identity;
DROP TABLE bodies;
DROP INDEX server_messages_present_by_date;
DROP INDEX server_messages_superseded_without_message_id;
DROP INDEX server_messages_present_without_message_id;
DROP INDEX server_messages_present_by_message_id;
DROP INDEX server_messages_present_by_identity;
DROP TRIGGER server_messages_unindexed;
DROP TRIGGER server_messages_reindexed;
DROP TRIGGER server_messages_indexed;
DROP TABLE header_index;
