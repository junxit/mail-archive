-- Minimal rows threaded by their own header (#136, docs/PLAN.md §5.5): a reply whose header row
-- sync couldn't read joins its conversation by what its whole header says, which the minimal
-- fetch returns, rather than wait for the daily retry (0003) to read its header row.
--
-- A minimal row (0002) keeps in_reply_to, refs and date NULL, as its CHECK holds every column
-- that only a header row fills. What the minimal fetch reads for threading is kept beside them,
-- in columns of its own, so 0002's CHECK stays as it is and the table isn't rebuilt:
-- - minimal_in_reply_to and minimal_refs: the header's first In-Reply-To and References
--   fields, unfolded, as mail_archive.core.imap.threading_fields() reads them, as indexing reads
--   a vault file's for bodies (0008);
-- - minimal_date: its Date field, the sender's claim (D18), in Unix seconds, which orders it
--   among the messages JWZ threads, and dates its thread (threads.started, 0007).
-- Untrusted text, like every text column (D20); nothing shows them.
--
-- Only a minimal row holds them: each column's CHECK keeps it NULL on a header row, whose own
-- in_reply_to, refs and date say the same. So the daily retry, as it replaces a minimal row with
-- the header row it reads, clears them, and that header row's columns take over.
--
-- The minimal rows already cached hold none, since their headers weren't kept: each threads by
-- its Message-ID alone, as before, until the daily retry reads its header row, or a new
-- cache.db fetches it again (D8). Only cache.db changes.

-- Up

ALTER TABLE server_messages ADD COLUMN minimal_in_reply_to TEXT
    CHECK (unreadable_headers = 1 OR minimal_in_reply_to IS NULL);
ALTER TABLE server_messages ADD COLUMN minimal_refs TEXT
    CHECK (unreadable_headers = 1 OR minimal_refs IS NULL);
ALTER TABLE server_messages ADD COLUMN minimal_date INTEGER
    CHECK (unreadable_headers = 1 OR minimal_date IS NULL);

-- Down

-- Without these columns a minimal row threads by its Message-ID alone again, so the rows that
-- held any lose their threads, and the next update threads them as 0009 does.
UPDATE server_messages SET thread = NULL
WHERE minimal_in_reply_to IS NOT NULL OR minimal_refs IS NOT NULL OR minimal_date IS NOT NULL;

ALTER TABLE server_messages DROP COLUMN minimal_date;
ALTER TABLE server_messages DROP COLUMN minimal_refs;
ALTER TABLE server_messages DROP COLUMN minimal_in_reply_to;
