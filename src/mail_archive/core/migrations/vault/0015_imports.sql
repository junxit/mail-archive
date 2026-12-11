-- Imports (#17): mail brought into the vault from an MBOX file or a directory of .eml files,
-- which exists only on this machine (docs/decisions.md D2, D9 invariant 6, D18).
--
-- Each source's mail is a Maildir of its own, <vault>/Local/Imported/<directory>/, with L<hash>
-- names, outside Maildir/<account>/, so no server folder or account can collide with it (D2).
-- None of it is an account's: these tables are apart from folders, messages and jobs, whose
-- rows are a server's mail, and whose jobs' accounts the config file must keep listing (D7).
--
-- An import is a job like an archive (mail_archive.core.jobs): journaled before any work on its
-- messages starts, each message an item that moves only forward, so a run that is killed carries
-- on where it stopped when run again. The same bytes are one file in a source (D2), so running an
-- import again, or two that overlap, adds no second copy.
--
-- Down drops the tables; the files under Local/Imported/ stay, as nothing deletes a vault file
-- but the bin (D9, invariant 5).

-- Up

-- Each source an import has brought mail from: a Maildir of its own under Local/Imported/.
CREATE TABLE import_sources (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,         -- as given, or the file's or directory's own name; untrusted (D20)
    directory TEXT NOT NULL,    -- its directory under Local/Imported/, the name encoded as D2 says
    -- The directory as a case- and normalization-insensitive disk sees it: a source whose
    -- directory such a disk would take for this one's is this one.
    directory_key TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL
) STRICT;

-- One row per imported file: one file for the same bytes in a source (D2).
CREATE TABLE imported_messages (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES import_sources (id),
    file_name TEXT NOT NULL,    -- in the source's cur/, an L<hash> name
    sha256 TEXT NOT NULL,       -- of the bytes written, in lowercase hex
    size INTEGER NOT NULL,      -- their length
    message_id TEXT,            -- normalize_message_id() of the file's Message-ID header
    -- Imported mail has no INTERNALDATE: the date on its MBOX From line, else its Date header,
    -- else its source file's modification time (D18). Unix seconds, UTC.
    internal_date INTEGER,
    imported_at INTEGER NOT NULL,
    UNIQUE (source_id, sha256),
    UNIQUE (source_id, file_name)
) STRICT;

-- The import jobs: what each was asked to import, recorded before it starts (D9, invariant 6).
CREATE TABLE imports (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES import_sources (id),
    kind TEXT NOT NULL CHECK (kind IN ('mbox', 'eml')),
    path TEXT NOT NULL,         -- the MBOX file or the directory, absolute; untrusted (D20)
    params TEXT NOT NULL,       -- what it was asked to do, as canonical JSON
    state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'done', 'cancelled')),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    finished_at INTEGER
) STRICT;

CREATE INDEX imports_by_path ON imports (path, state);

-- One row per message an import works on: where it is in its source, journaled before it is read.
CREATE TABLE import_items (
    id INTEGER PRIMARY KEY,
    import_id INTEGER NOT NULL REFERENCES imports (id),
    position INTEGER,           -- in an MBOX, where its From line starts, in bytes
    length INTEGER,             -- and its length, to the next From line or the end
    file TEXT,                  -- in a directory, the file's path below it, "/" between levels
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'done', 'failed', 'skipped')),
    message INTEGER REFERENCES imported_messages (id),  -- its file, once done
    error TEXT,                 -- why it failed or was skipped; untrusted text (D20)
    CHECK ((position IS NULL) = (length IS NULL) AND (position IS NULL) != (file IS NULL)),
    UNIQUE (import_id, position),
    UNIQUE (import_id, file)
) STRICT;

CREATE INDEX import_items_by_state ON import_items (import_id, state);

-- As for archive jobs' items (0001): an item moves only forward, and once ended, never again.
CREATE TRIGGER import_items_move_forward
BEFORE UPDATE OF state ON import_items
WHEN NEW.state IS NOT OLD.state AND OLD.state IN ('done', 'failed', 'skipped')
BEGIN
    SELECT RAISE(ABORT, 'an import item moves only forward');
END;

-- Items are journaled while their import is active, never after it has finished.
CREATE TRIGGER import_items_join_active_imports
BEFORE INSERT ON import_items
WHEN (SELECT state FROM imports WHERE id = NEW.import_id) IS NOT 'active'
BEGIN
    SELECT RAISE(ABORT, 'items can join only an active import');
END;

-- Items move only while their import is active: a finished or cancelled one does nothing more.
CREATE TRIGGER import_items_move_in_active_imports
BEFORE UPDATE OF state ON import_items
WHEN NEW.state IS NOT OLD.state
    AND (SELECT state FROM imports WHERE id = NEW.import_id) IS NOT 'active'
BEGIN
    SELECT RAISE(ABORT, 'items move only while their import is active');
END;

-- An import finishes once: done or cancelled, it stays so.
CREATE TRIGGER imports_finish_once
BEFORE UPDATE OF state ON imports
WHEN NEW.state IS NOT OLD.state AND OLD.state IS NOT 'active'
BEGIN
    SELECT RAISE(ABORT, 'a finished import stays finished');
END;

-- Down

DROP TRIGGER imports_finish_once;
DROP TRIGGER import_items_move_in_active_imports;
DROP TRIGGER import_items_join_active_imports;
DROP TRIGGER import_items_move_forward;
DROP INDEX import_items_by_state;
DROP TABLE import_items;
DROP INDEX imports_by_path;
DROP TABLE imports;
DROP TABLE imported_messages;
DROP TABLE import_sources;
