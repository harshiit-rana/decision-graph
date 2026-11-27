-- 0020: which files each commit changed (issue #148, ADR 0005), and how complete that is.
--
-- Read from a local bare clone (`git diff-tree`), not the API: ADR 0005 chose the clone for its
-- cost (none against the rate limit) and completeness. The clone is a second source, so the join
-- between it and the API-ingested `commit` nodes is on sha, and every disagreement is recorded
-- with a reason (commit_files, file_ingestion_pass) instead of being dropped.
--
-- FILE. One row per (repository, path). The path is also node.external_id, which is the node's
-- identity. Paths are stored as Git gives them with `core.quotePath=false`, decoded as UTF-8;
-- a path that is not valid UTF-8 keeps its undecodable bytes as \xNN escapes (Python's
-- backslashreplace), so two different byte paths can never become one node.
--
-- FILE_CHANGE. What a `modifies` edge's commit did to the path. A side table rather than a column
-- on `edge`, so the edge table every trigger and walk reads stays as it is. Rename detection is
-- OFF until #149 (it would make the partial clone download blobs), so a rename arrives as a delete
-- of the old path plus an add of the new one, and nothing here says they are related. Copies
-- likewise arrive as adds.
--
-- COMMIT_FILES. Per graph commit: whether its file list was read, and if not, why. A commit with
-- no row has not been looked at yet. 'extracted' with files = 0 is a real answer (an empty commit,
-- or a merge whose first-parent diff is empty), distinct from "not looked at".
--
-- MERGES. A merge commit's changes are read against its FIRST parent: what the merge brought into
-- the branch it landed on. Its edges carry their own extractor ('git_merge_first_parent'), so
-- co-change work (#151) can leave merges out and not count a PR's files twice (once on the PR's
-- commits, once on the merge).
--
-- FILE_INGESTION_PASS. One row per pass: the reconciliation figures #148 requires, which
-- `dg status` reads. Counts only; no paths, no content.

BEGIN;

CREATE TABLE file (
    node_id   bigint PRIMARY KEY REFERENCES node (id) ON DELETE CASCADE,
    node_type node_type NOT NULL DEFAULT 'file' CHECK (node_type = 'file'),
    path      text NOT NULL CHECK (path <> ''),
    FOREIGN KEY (node_id, node_type) REFERENCES node (id, node_type)
);

CREATE TABLE file_change (
    edge_id bigint PRIMARY KEY REFERENCES edge (id) ON DELETE CASCADE,
    change  text NOT NULL CHECK (change IN ('added', 'modified', 'deleted', 'type_changed'))
);

-- A change describes a `modifies` edge and nothing else.
CREATE FUNCTION file_change_is_on_modifies() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM edge WHERE id = NEW.edge_id AND edge_type = 'modifies') THEN
        RAISE EXCEPTION 'file_change % must describe a modifies edge', NEW.edge_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER file_change_on_modifies
    BEFORE INSERT OR UPDATE ON file_change
    FOR EACH ROW EXECUTE FUNCTION file_change_is_on_modifies();

CREATE TABLE commit_files (
    commit_node_id bigint PRIMARY KEY REFERENCES commit (node_id) ON DELETE CASCADE,
    outcome        text NOT NULL CHECK (outcome IN ('extracted', 'not_in_clone')),
    -- Parents as the clone records them; > 1 means the list is the first-parent diff.
    parents        smallint CHECK (parents IS NULL OR parents >= 0),
    files          integer NOT NULL DEFAULT 0 CHECK (files >= 0),
    checked_at     timestamptz NOT NULL DEFAULT now(),
    CHECK (outcome = 'extracted' OR (files = 0 AND parents IS NULL))
);

CREATE TABLE file_ingestion_pass (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repo_node_id      bigint NOT NULL REFERENCES node (id) ON DELETE CASCADE,
    run_id            bigint REFERENCES ingestion_run (id) ON DELETE SET NULL,
    started_at        timestamptz NOT NULL DEFAULT now(),
    finished_at       timestamptz,
    outcome           text NOT NULL CHECK (outcome IN ('ok', 'clone_failed')),
    error             text,
    -- Graph side: commit nodes of this repository, and what became of each this pass.
    graph_commits     integer NOT NULL DEFAULT 0,
    extracted         integer NOT NULL DEFAULT 0,   -- read this pass
    already_extracted integer NOT NULL DEFAULT 0,   -- read by an earlier pass, skipped
    not_in_clone      integer NOT NULL DEFAULT 0,   -- in the graph, absent from the clone
    merges            integer NOT NULL DEFAULT 0,   -- of `extracted`: read against the first parent
    -- Clone side: commits on the default branch since the commits window began, not in the graph.
    clone_only_in_window      integer NOT NULL DEFAULT 0,
    -- ...of which committed after the last commits poll, so the poll could not have seen them.
    clone_only_after_last_poll integer NOT NULL DEFAULT 0,
    files_added       integer NOT NULL DEFAULT 0,   -- new file nodes
    edges_added       integer NOT NULL DEFAULT 0,   -- new modifies edges
    CHECK (outcome = 'ok' OR error IS NOT NULL)
);

CREATE INDEX file_ingestion_pass_repo_idx ON file_ingestion_pass (repo_node_id, id DESC);

COMMENT ON TABLE file_change IS
    'What the commit of a modifies edge did to the path (#148). Renames arrive as deleted + added '
    'until #149 turns rename detection on.';
COMMENT ON TABLE commit_files IS
    'Whether a commit''s file list was read from the clone, and if not, why (#148). No row: not '
    'looked at yet.';
COMMENT ON COLUMN file_ingestion_pass.clone_only_in_window IS
    'Default-branch commits in the clone, committed since the commits window_floor, with no commit '
    'node. Unexplained unless counted in clone_only_after_last_poll.';

COMMIT;
