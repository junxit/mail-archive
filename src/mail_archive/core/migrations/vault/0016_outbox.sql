-- The outbox (#18): mail the user asked to send, staged in the vault before it goes, and kept
-- there once it has gone (docs/decisions.md D2, D9; docs/PLAN.md §7, Phase 4).
--
-- Each message is a file in its identity's account's Local/<account>/Outbox/cur/, with an L<hash>
-- name and the S flag (D2), written once, in tmp/ and then linked into cur/. Its bytes never
-- change: the server is handed them less their Bcc field, and the Sent folder gets them whole.
-- The file is never rewritten, renamed or removed but by Discard, which the user asks for and
-- which moves it to the vault bin (D9, invariant 5). Once filed, it is the vault's copy of the
-- sent message.
--
-- A message moves only forward, each state recorded before the step it starts:
--   staged    it waits out its undo window, or, after a run stopped during the window, for the
--             user, who sends it (Retry) or discards it;
--   sending   recorded before each attempt hands it to a server, so a run that stops meanwhile
--             leaves it here: it may have been sent, and nothing sends it again by itself;
--   failed    it wasn't sent, and waits for the user's Retry or Discard;
--   sent      the server took it (SMTP 250), recorded before the APPEND to the Sent folder;
--   filed     it is in the Sent folder, or the provider filed it itself, as Gmail does with
--             what its own SMTP server sends for a Gmail account;
--   discarded the user discarded it: its file is in the vault bin.
--
-- Down drops the table; the files under Local/<account>/Outbox/ stay, as nothing deletes a vault
-- file but the bin.

-- Up

CREATE TABLE outbox (
    id INTEGER PRIMARY KEY,
    account TEXT NOT NULL,      -- its identity's account; the file is in Local/<account>/Outbox/
    sender TEXT NOT NULL,       -- its identity's address: the envelope sender (MAIL FROM)
    smtp_server TEXT NOT NULL,  -- the SMTP server it is sent through, by name, as when staged
    recipients TEXT NOT NULL,   -- RCPT TO, as a JSON array: To, Cc and Bcc, each once
    file_name TEXT NOT NULL,    -- in Local/<account>/Outbox/cur/, an L<hash> name
    sha256 TEXT NOT NULL,       -- of the bytes staged, in lowercase hex
    size INTEGER NOT NULL,      -- their length
    -- Of the message as the user gave it, its lines ending CRLF, before a Message-ID or Date was
    -- added, in lowercase hex: the same file staged again has it, though its added Message-ID
    -- differs.
    source_sha256 TEXT NOT NULL,
    message_id TEXT NOT NULL,   -- normalize_message_id() of its Message-ID
    subject TEXT,               -- for lists; untrusted (D20)
    state TEXT NOT NULL DEFAULT 'staged' CHECK (
        state IN ('staged', 'sending', 'failed', 'sent', 'filed', 'discarded')
    ),
    send_after INTEGER NOT NULL,    -- when its undo window ends, in Unix seconds
    attempts INTEGER NOT NULL DEFAULT 0,    -- how many times it was handed to a server
    error TEXT,                 -- why its last attempt, or its filing, failed; untrusted (D20)
    reply TEXT,                 -- what the server said once it took it; untrusted (D20)
    sent_folder TEXT,           -- the Sent folder it was added to; NULL where the provider files it
    sent_uidvalidity INTEGER,   -- that folder's UIDVALIDITY and the message's UID, from APPENDUID
    sent_uid INTEGER,
    bin_entry INTEGER,          -- its vault bin entry, once discarded
    staged_at INTEGER NOT NULL,
    sent_at INTEGER,
    filed_at INTEGER,
    updated_at INTEGER NOT NULL
) STRICT;

-- One message for each Message-ID, and for each file the user gave, until it is discarded, so
-- the same message is never staged, and sent, twice by mistake: a file without a Message-ID
-- gets a new one each time it is staged, so only its bytes tell it is the same.
CREATE UNIQUE INDEX outbox_one_message ON outbox (message_id) WHERE state != 'discarded';
CREATE UNIQUE INDEX outbox_one_source ON outbox (source_sha256) WHERE state != 'discarded';

CREATE INDEX outbox_by_state ON outbox (state, staged_at);

-- Only forward: sending, failed and sent come only as the life cycle above says, and filed and
-- discarded are where it ends. Sending again from sending is the user's Retry of a message that
-- may have been sent.
CREATE TRIGGER outbox_moves_forward
BEFORE UPDATE OF state ON outbox
WHEN NEW.state IS NOT OLD.state AND NOT (
    (OLD.state = 'staged' AND NEW.state IN ('sending', 'discarded'))
    OR (OLD.state = 'sending' AND NEW.state IN ('failed', 'sent', 'discarded'))
    OR (OLD.state = 'failed' AND NEW.state IN ('sending', 'discarded'))
    OR (OLD.state = 'sent' AND NEW.state = 'filed')
)
BEGIN
    SELECT RAISE(ABORT, 'an outbox message moves only forward');
END;

-- What was staged never changes: the bytes, and who they go from and to.
CREATE TRIGGER outbox_staged_stays
BEFORE UPDATE OF account, sender, smtp_server, recipients, file_name, sha256, size, source_sha256,
    message_id
ON outbox
BEGIN
    SELECT RAISE(ABORT, 'a staged message never changes');
END;

-- Down

DROP TRIGGER outbox_staged_stays;
DROP TRIGGER outbox_moves_forward;
DROP INDEX outbox_by_state;
DROP INDEX outbox_one_source;
DROP INDEX outbox_one_message;
DROP TABLE outbox;
