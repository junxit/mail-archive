-- The message list (#7, docs/PLAN.md §6.1) reads a folder's vault copies a page at a time,
-- newest first by INTERNALDATE, from where the last page ended: mail_archive.core.listing walks
-- this index from that row and stops once it has a page, so a page costs about the same in a
-- folder of any size. Without it, each page would sort every copy the folder holds.
--
-- Nothing here names missing_since, as in 0002.

-- Up

CREATE INDEX messages_by_folder_date ON messages (folder_id, internal_date);

-- Down

DROP INDEX messages_by_folder_date;
