-- 0031: which functions and classes each commit changed (issue #194, ADR 0005 option C), Python first.
--
-- Two transactions in one file. Postgres will not let an enum value be USED (a CHECK, a default,
-- a trigger's WHEN) in the transaction that added it; 0014/0015, 0019/0020 and 0021/0022 split
-- that across two files, and one number was assigned here, so the split is inside the file. The
-- runner applies a file with autocommit on and each part manages its own transaction. If the
-- second part fails, the sentinel (`symbol_ingestion_pass`) is absent and the file is applied
-- again; `ADD VALUE IF NOT EXISTS` makes the first part a no-op that time.
--
-- WHAT THEY MEAN
--
-- A `symbol` node is a def or class in one file of one repository: (repo, path, qualified name)
-- is its identity, node.external_id = '<path>::<qualname>' (a qualname never holds '::', so the
-- last '::' splits it). The qualified name is Python's __qualname__ spelling
-- (`Flask.route`, `make_app.<locals>.helper`). Only languages with a parser get symbols: the
-- language column admits 'python' alone, so no row can make a symbol claim about a file in any
-- other language.
--
-- A `modifies_symbol` edge runs commit -> symbol and states what two sources record: git, which
-- lines the commit changed (`git diff-tree -p -U0`, merges against the first parent like the
-- file pass), and Python's parser, which def/class spans the blobs either side hold. A symbol
-- present only after is 'added', only before 'deleted', on both sides 'modified' when a changed
-- line falls in its span. Explicit by construction. No walk, Decision rule or corroboration
-- rule reads it, and tier counts leave it out, so it changes no existing answer.
--
-- A `moved_from` edge runs new symbol -> old symbol: in one commit the old one was deleted from
-- one file and the new one added in another with byte-identical source. Only that exact case,
-- the same rule as `renamed_from` (#149); anything fuzzier is not recorded.
--
-- TABLES
-- symbol                    detail row per symbol node, with the file node it lives in.
-- symbol_change             what a modifies_symbol edge's commit did, and the span extents
--                           (first line, last line) and body hashes either side.
-- symbol_move               one row per (moved_from edge, commit that made it), as file_rename.
-- commit_symbols            per graph commit: read or not, and what was not read: Python file
--                           changes the parser rejected (no claim for them), non-regular
--                           files, and file changes in languages without a parser.
-- commit_symbol_unsupported those file changes per extension, which `dg status` shows.
-- symbol_ingestion_pass     one row per pass: counts, blobs fetched and their bytes, seconds.
--                           Counts only; no paths, no content.

BEGIN;

ALTER TYPE node_type ADD VALUE IF NOT EXISTS 'symbol';
ALTER TYPE edge_type ADD VALUE IF NOT EXISTS 'modifies_symbol';
ALTER TYPE edge_type ADD VALUE IF NOT EXISTS 'moved_from';

COMMIT;

BEGIN;

CREATE TABLE symbol (
    node_id      bigint PRIMARY KEY REFERENCES node (id) ON DELETE CASCADE,
    node_type    node_type NOT NULL DEFAULT 'symbol' CHECK (node_type = 'symbol'),
    path         text NOT NULL CHECK (path <> ''),
    qualname     text NOT NULL CHECK (qualname <> '' AND position('::' IN qualname) = 0),
    kind         text NOT NULL CHECK (kind IN ('function', 'class')),
    language     text NOT NULL CHECK (language IN ('python')),
    file_node_id bigint NOT NULL REFERENCES file (node_id) ON DELETE CASCADE,
    FOREIGN KEY (node_id, node_type) REFERENCES node (id, node_type)
);

CREATE INDEX symbol_file_idx ON symbol (file_node_id);

CREATE TABLE symbol_change (
    edge_id      bigint PRIMARY KEY REFERENCES edge (id) ON DELETE CASCADE,
    change       text NOT NULL CHECK (change IN ('added', 'modified', 'deleted')),
    old_start    integer CHECK (old_start > 0),
    old_end      integer CHECK (old_end >= old_start),
    new_start    integer CHECK (new_start > 0),
    new_end      integer CHECK (new_end >= new_start),
    old_body_sha text,
    new_body_sha text,
    CHECK ((old_start IS NULL) = (change = 'added')),
    CHECK ((new_start IS NULL) = (change = 'deleted'))
);

CREATE TABLE symbol_move (
    edge_id        bigint NOT NULL REFERENCES edge (id) ON DELETE CASCADE,
    commit_node_id bigint NOT NULL REFERENCES commit (node_id) ON DELETE CASCADE,
    moved_at       timestamptz NOT NULL,
    PRIMARY KEY (edge_id, commit_node_id)
);

CREATE INDEX symbol_move_commit_idx ON symbol_move (commit_node_id);

-- modifies_symbol: commit -> symbol of one repository. moved_from: symbol -> symbol of one
-- repository. Both explicit.
CREATE FUNCTION symbol_edge_ends() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    want_src node_type := CASE WHEN NEW.edge_type = 'modifies_symbol' THEN 'commit' ELSE 'symbol' END;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM node s JOIN node d ON d.id = NEW.dst_node_id
         WHERE s.id = NEW.src_node_id AND s.node_type = want_src AND d.node_type = 'symbol'
           AND s.repo_node_id IS NOT DISTINCT FROM d.repo_node_id
    ) THEN
        RAISE EXCEPTION '% edge % must run % -> symbol within one repository', NEW.edge_type, NEW.id, want_src
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.tag <> 'explicit' THEN
        RAISE EXCEPTION '% edge % must be explicit', NEW.edge_type, NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER edge_symbol_ends
    BEFORE INSERT OR UPDATE ON edge
    FOR EACH ROW WHEN (NEW.edge_type IN ('modifies_symbol', 'moved_from'))
    EXECUTE FUNCTION symbol_edge_ends();

CREATE FUNCTION symbol_change_is_on_modifies_symbol() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM edge WHERE id = NEW.edge_id AND edge_type = 'modifies_symbol') THEN
        RAISE EXCEPTION 'symbol_change % must describe a modifies_symbol edge', NEW.edge_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER symbol_change_on_modifies_symbol
    BEFORE INSERT OR UPDATE ON symbol_change
    FOR EACH ROW EXECUTE FUNCTION symbol_change_is_on_modifies_symbol();

CREATE FUNCTION symbol_move_is_on_moved_from() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM edge WHERE id = NEW.edge_id AND edge_type = 'moved_from') THEN
        RAISE EXCEPTION 'symbol_move % must describe a moved_from edge', NEW.edge_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER symbol_move_on_moved_from
    BEFORE INSERT OR UPDATE ON symbol_move
    FOR EACH ROW EXECUTE FUNCTION symbol_move_is_on_moved_from();

CREATE TABLE commit_symbols (
    commit_node_id    bigint PRIMARY KEY REFERENCES commit (node_id) ON DELETE CASCADE,
    outcome           text NOT NULL CHECK (outcome IN ('extracted')),
    python_files      integer NOT NULL DEFAULT 0 CHECK (python_files >= 0),
    parse_failed      integer NOT NULL DEFAULT 0 CHECK (parse_failed >= 0),
    not_regular       integer NOT NULL DEFAULT 0 CHECK (not_regular >= 0),
    unsupported_files integer NOT NULL DEFAULT 0 CHECK (unsupported_files >= 0),
    symbol_changes    integer NOT NULL DEFAULT 0 CHECK (symbol_changes >= 0),
    checked_at        timestamptz NOT NULL DEFAULT now(),
    CHECK (parse_failed + not_regular <= python_files)
);

CREATE TABLE commit_symbol_unsupported (
    commit_node_id bigint NOT NULL REFERENCES commit_symbols (commit_node_id) ON DELETE CASCADE,
    -- '.<extension>' lower-cased, [a-z0-9_+-] only, or '(none)'. Never a path.
    extension      text NOT NULL CHECK (extension ~ '^(\.[a-z0-9_+-]{1,16}|\(none\))$'),
    files          integer NOT NULL CHECK (files > 0),
    PRIMARY KEY (commit_node_id, extension)
);

CREATE TABLE symbol_ingestion_pass (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repo_node_id       bigint NOT NULL REFERENCES node (id) ON DELETE CASCADE,
    run_id             bigint REFERENCES ingestion_run (id) ON DELETE SET NULL,
    started_at         timestamptz NOT NULL DEFAULT now(),
    finished_at        timestamptz,
    outcome            text NOT NULL CHECK (outcome IN ('ok', 'clone_failed')),
    error              text,
    commits_read       integer NOT NULL DEFAULT 0,   -- read this pass
    already_read       integer NOT NULL DEFAULT 0,   -- read by an earlier pass, skipped
    files_not_read_yet integer NOT NULL DEFAULT 0,   -- graph commits the file pass has not read
    python_files       integer NOT NULL DEFAULT 0,
    parse_failed       integer NOT NULL DEFAULT 0,
    not_regular        integer NOT NULL DEFAULT 0,
    unsupported_files  integer NOT NULL DEFAULT 0,
    blobs_needed       integer NOT NULL DEFAULT 0,
    blobs_fetched      integer NOT NULL DEFAULT 0,
    blob_bytes_fetched bigint  NOT NULL DEFAULT 0,   -- growth of the clone's pack files
    fetch_seconds      double precision NOT NULL DEFAULT 0,
    parse_seconds      double precision NOT NULL DEFAULT 0,
    symbols_added      integer NOT NULL DEFAULT 0,
    edges_added        integer NOT NULL DEFAULT 0,   -- new modifies_symbol edges
    moves_added        integer NOT NULL DEFAULT 0,
    moves_ambiguous    integer NOT NULL DEFAULT 0,
    CHECK (outcome = 'ok' OR error IS NOT NULL)
);

CREATE INDEX symbol_ingestion_pass_repo_idx ON symbol_ingestion_pass (repo_node_id, id DESC);

COMMENT ON TABLE symbol IS
    'A def or class in one file (#194). Identity: node.external_id = path || ''::'' || qualname. '
    'Python only: no symbol row exists for a file in a language without a parser.';
COMMENT ON TABLE commit_symbols IS
    'Whether a commit''s symbol changes were read (#194). No row: not looked at yet (or its file '
    'list is not read). parse_failed: Python file changes with no symbol claim.';
COMMENT ON COLUMN symbol_ingestion_pass.blob_bytes_fetched IS
    'Bytes the clone''s pack files grew by while fetching the Python blobs this pass read.';

COMMIT;
