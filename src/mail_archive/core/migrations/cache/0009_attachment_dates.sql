-- has:attachment (#127, docs/PLAN.md §5.4): the present rows with an attachment, newest first,
-- which a search with has:attachment reads in that order until a page is full, as it reads
-- server_messages_present_by_date (0004) for a query without it. A common word with
-- has:attachment then costs about as many rows as have an attachment, a few in a hundred of most
-- mail, rather than every match of the word.
--
-- Only a header row says whether it has an attachment, and every header row has an INTERNALDATE
-- (0002): a row with one has a has_attachment that isn't NULL. A minimal row has neither, and
-- search reads such rows on their own, as it does every row without an INTERNALDATE.

-- Up

CREATE INDEX server_messages_present_with_attachment_by_date
    ON server_messages (internal_date DESC) WHERE present = 1 AND has_attachment = 1;

-- Down

DROP INDEX server_messages_present_with_attachment_by_date;
