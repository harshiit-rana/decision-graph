-- 0023: who closed each issue and pull request (issue #155).
--
-- A column on the detail row, not a `closed` edge: who closed an artifact is a fact about how it
-- ended, read beside state_reason and merged_at, and no walk, rubric or tier count should ever
-- follow it. An edge would have to be kept out of all of them by name, as `modifies` is.
--
-- The value is GitHub's `closed_by.login` from the payload already stored in node.raw (the
-- issues endpoint returns it for issues and pull requests alike), so the backfill below makes no
-- API call. NULL when the artifact is open, or when GitHub returned `closed_by: null` (an account
-- since deleted, or a closure GitHub doesn't attribute). It carries no author_association:
-- standing is derived at query time by a fixed rule (trace.closer_standing), never stored.

BEGIN;

ALTER TABLE issue        ADD COLUMN closed_by text;
ALTER TABLE pull_request ADD COLUMN closed_by text;

UPDATE issue i SET closed_by = n.raw->'closed_by'->>'login'
  FROM node n WHERE n.id = i.node_id AND i.closed_at IS NOT NULL
   AND jsonb_typeof(n.raw->'closed_by') = 'object';

UPDATE pull_request p SET closed_by = n.raw->'closed_by'->>'login'
  FROM node n WHERE n.id = p.node_id AND p.closed_at IS NOT NULL
   AND jsonb_typeof(n.raw->'closed_by') = 'object';

COMMENT ON COLUMN issue.closed_by IS
    'GitHub login that closed the issue (closed_by in the stored payload, #155). NULL: open, or GitHub named nobody.';
COMMENT ON COLUMN pull_request.closed_by IS
    'GitHub login that closed the pull request (closed_by in the stored payload, #155). NULL: open, or GitHub named nobody.';

COMMIT;
