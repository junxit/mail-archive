-- Saved views (#12, docs/PLAN.md §6.1): named queries in search's syntax, which the sidebar
-- lists under Views and runs through the search engine. They are vault data, not UI state
-- (decisions D19), so they live here and travel with the vault.
--
-- A view's name is what the sidebar shows it as, unique in any letter case. Its query is kept
-- as typed: a later release that reads it otherwise, or adds operators, reads it again each time
-- it runs. Views are listed in the order they were made, by id; the defaults below come first.
-- No id is given twice (AUTOINCREMENT), so a deleted view's id never names a later one.

-- Up

CREATE TABLE views (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    query TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX views_by_name ON views (name COLLATE NOCASE);

INSERT INTO views (name, query) VALUES
    ('Needs reply', 'is:needs-reply after:30d'),
    ('Starred', 'is:starred'),
    ('Attachments', 'has:attachment');

-- Down

DROP INDEX views_by_name;
DROP TABLE views;
