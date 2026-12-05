-- Vault copies threaded on Gmail by their X-GM-THRID (#157, docs/PLAN.md §5.5).
--
-- A vault copy whose message the header cache has no row for is threaded by its row of bodies
-- (0008), by JWZ over its own file's headers. On Gmail a conversation is the X-GM-THRID of its
-- messages (0007), which a file's headers don't carry; vault.db keeps it beside each copy whose
-- id it knows (vault migration 0012), and indexing keeps it here:
-- - gm_thrid: the X-GM-THRID that vault.db records for the copy this body is of, Gmail only.
--   NULL off Gmail, and while vault.db records none. Indexing writes it with the body, and gives
--   it to a body indexed before vault.db recorded it without reading the file again, as it does
--   for each body indexed before this migration once vault.db has the id.
-- A body with one is threaded by it alone, never by JWZ, as a Gmail row of the header cache is,
-- so the copy is in Gmail's conversation with the mail of it still on Gmail, and a
-- conversation that has left Gmail whole is one thread too. A body that gets one is threaded
-- again (to_thread). Only cache.db changes, and every body is kept.

-- Up

ALTER TABLE bodies ADD COLUMN gm_thrid INTEGER;

-- Down

-- Without gm_thrid such a copy threads by its file's headers again, so the bodies that held one
-- lose their threads, and the next update threads them as 0011 does.
UPDATE bodies SET thread = NULL, to_thread = 1 WHERE gm_thrid IS NOT NULL AND thread IS NOT NULL;

ALTER TABLE bodies DROP COLUMN gm_thrid;
