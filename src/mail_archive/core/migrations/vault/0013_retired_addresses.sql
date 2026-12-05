-- A retired account's own address, kept with its record (#223, docs/PLAN.md §5.3 and §6.1).
--
-- Search takes my addresses as "me", in from:me, to:me and is:needs-reply: those of the
-- accounts the config file lists. Retiring an account (D7) takes its entry out of the file, and
-- its address with it, while its mail stays in the vault: the record keeps the server and the
-- login its mail came from, and a login is the address only on some servers. So
-- retired_accounts.email keeps the address the entry gave when the account was retired, as the
-- entry wrote it, and search takes it as mine while the id stays retired. The record's other
-- columns keep their meaning.
--
-- A record made before this migration has none: it stays NULL, and that account searches as it
-- did, its address nobody's, since nothing the vault holds tells the address for sure. Every row
-- is kept as it is; Down drops the column alone, keeping every row too.

-- Up

ALTER TABLE retired_accounts ADD COLUMN email TEXT;

-- Down

ALTER TABLE retired_accounts DROP COLUMN email;
