-- Saved views' names, unique ignoring letter case in any script (#135, docs/PLAN.md §6.1).
--
-- 0006 made views_by_name, a unique index on the name COLLATE NOCASE, so that Starred and
-- starred are one name. SQLite's NOCASE folds ASCII letters alone, though: Äpfel and äpfel, or
-- a name with an accent composed and the same name with it decomposed, got past it. Folding
-- the rest takes Python, so mail_archive.core.views compares a name with every other view's,
-- casefolded and normalized, inside the write transaction that saves it. That check refuses
-- every name the index did, since two names NOCASE takes for one fold alike too, so the index
-- goes and the rule has one home.
--
-- Views that already clash once folded, as a vault.db an earlier release wrote can hold, are
-- kept as they are: nothing here reads a name, so this can't fail on them, and only a new
-- clash is refused. Down puts the index back, which the views saved since can't clash under,
-- for the same reason.

-- Up

DROP INDEX views_by_name;

-- Down

CREATE UNIQUE INDEX views_by_name ON views (name COLLATE NOCASE);
