-- 0021: `renamed_from` becomes an edge type (issue #149).
--
-- Split from 0022, which uses it, for the reason 0019 is split from 0020: Postgres will not let a
-- newly added enum value be USED (a trigger's WHEN, a CHECK) in the transaction that added it.
--
-- WHAT IT MEANS
--
-- A `renamed_from` edge runs new file -> old file. It states one fact Git records: in one commit
-- the old path was deleted and the new path added with the identical blob, the same content
-- byte for byte. It is git's record of content, not an author saying "I renamed this", and
-- files.py detects only that exact case (no similarity score). Identity stays the path: a rename
-- links two file nodes, it never re-points one. No walk, Decision rule or corroboration rule reads
-- it; only `dg query --path` follows it.

BEGIN;

ALTER TYPE edge_type ADD VALUE IF NOT EXISTS 'renamed_from';

COMMIT;
