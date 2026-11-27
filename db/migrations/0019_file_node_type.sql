-- 0019: `file` becomes a node type and `modifies` an edge type (issue #148, ADR 0005).
--
-- Split from 0020, which uses them, for the reason 0014 is split from 0015: Postgres will not let
-- a newly added enum value be USED (a CHECK, a default) in the transaction that added it.
--
-- WHAT THEY MEAN
--
-- A `file` node is a path within one repository: (repo, path) is its identity, as ADR 0005 says,
-- so a path is never re-pointed at different content. A `modifies` edge runs commit -> file and
-- states one fact Git records: that commit added, modified, deleted or changed the type of that
-- path. It is explicit by construction. No walk, Decision rule or corroboration rule reads it
-- (WHY_EDGES and IMPACT_EDGES in reasoning.py do not list it, and a test pins that), so adding it
-- changes no existing answer.

BEGIN;

ALTER TYPE node_type ADD VALUE IF NOT EXISTS 'file';
ALTER TYPE edge_type ADD VALUE IF NOT EXISTS 'modifies';

COMMIT;
