-- The TUI's state on this machine (#91, decisions D19), so that it opens as it was left: the
-- scope switch, and later the last folder for each account (#12), Explorer's mode and position,
-- and pane sizes. Losing it is harmless, as for the rest of the cache: an entry that is missing,
-- or holds a value the app doesn't know, reads as the default (core/ui_state.py).

-- Up

-- One row per entry: its key, such as 'scope', and its value, as text; JSON for anything more
-- than a word. An entry kept for each account, such as #12's last folder, can have the account
-- id in its key.
CREATE TABLE ui_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
) STRICT;

-- Down

DROP TABLE ui_state;
