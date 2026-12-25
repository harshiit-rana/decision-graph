-- 0027: `external_ref` becomes a node type (issue #202, ADR 0007).
--
-- WHAT IT MEANS
--
-- An `external_ref` node is a stub for an artifact in a repository this database has NOT
-- ingested, named by a GitHub cross-reference in an ingested body: `pallets/werkzeug#2812`, a
-- full github.com issue/pull URL, `owner/repo@sha`, or a commit URL. It stores only the
-- coordinates the reference wrote (owner, repo, kind, number or sha, in `node.raw`) and a URL
-- built from them. It never stores a title or a body: nothing is fetched to make one, ever, and
-- for a private repository (ADR 0007) the coordinates are all that may be kept.
--
-- Identity is `owner/repo#N` or `owner/repo@sha` (lower case), with repo_node_id NULL: a stub
-- belongs to no ingested repository, and one stub serves every repository that names it.
--
-- Only `cross_repo_ref` / `cross_repo_closing_keyword` edges (type `references`) point at one.
-- No Decision rule, thread union or corroboration rule reads them: `references` is not a rubric
-- or corroboration edge type, and a Why walk does not cross them (reasoning.py). When the target
-- repository is later ingested, `cross_repo.resolve_stubs` links the real artifact and retracts
-- the stub edge with a reason; the stub node stays, as history.
--
-- Enum value only, like 0014, 0019 and 0021: nothing else here uses it.

BEGIN;

ALTER TYPE node_type ADD VALUE IF NOT EXISTS 'external_ref';

COMMIT;
