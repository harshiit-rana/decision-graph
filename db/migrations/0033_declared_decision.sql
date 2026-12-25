-- 0033: what the repository itself declares in files (issue #187): ADR files and import-linter
-- contracts, read from TraceMind's clone at the default branch's HEAD.
--
-- WHAT A DECLARED_DECISION IS, AND IS NOT
--
-- A `declared_decision` node is one ADR file (`kind = 'adr'`) or one import-linter contract
-- (`kind = 'import_contract'`), as the file at HEAD states it. It is NOT a `decision`: a Decision
-- exists only where recorded work landed (migrations 0002/0008, ADR 0003's "Decision => landed"),
-- and a file saying "we decided" is a statement, not landed work. So no Decision rule, thread union,
-- corroboration rule or walk reads these nodes; untyped retrieval skips them (retrieval.py), and the
-- only edges they carry are `mentions` (no walk follows it), so this changes no existing answer.
--
-- Identity is the path (`adr:<path>`) or the config path and contract id
-- (`import_contract:<path>:<id>`): an ADR renamed at HEAD is a new node, and the old one is marked
-- absent, not re-pointed.
--
-- Everything in `title`, `status_text`, `declared_date`, `contract_type` and `body` is repository
-- text, copied as written. `status_word` is set only when `status_text` begins with one of five fixed
-- words; anything else leaves it NULL ("not stated" / not recognised), never guessed.
--
-- EDGES. `mentions` from a declared_decision to an issue, pull request or commit of the same
-- repository, only where the file's text holds a full github.com URL to it (or a full 40-hex sha).
-- A bare `#N` is not read: GitHub does not autolink `#N` in a committed file, and "ADR #3" would
-- otherwise become an edge to issue 3. Explicit by construction; never by similarity.
--
-- TIME. `declared_revision` is append-only: one row each time a pass sees a different blob at the
-- path (or sees the path gone), with the commit that last changed the path as of that HEAD. The
-- detail row is the latest; history is the revisions.
--
-- Enum value only used in plpgsql bodies below (parsed at call time), so it can be added in this
-- same transaction (Postgres refuses a new value used in a CHECK or DEFAULT here).

BEGIN;

ALTER TYPE node_type ADD VALUE IF NOT EXISTS 'declared_decision';

CREATE TABLE declared_decision (
    node_id               bigint PRIMARY KEY REFERENCES node (id) ON DELETE CASCADE,
    kind                  text NOT NULL CHECK (kind IN ('adr', 'import_contract')),
    path                  text NOT NULL CHECK (path <> ''),
    -- adr: 'madr' | 'adr-tools' | 'unrecognised'; import_contract: 'pyproject' | 'ini'
    format                text NOT NULL CHECK (format IN ('madr', 'adr-tools', 'unrecognised',
                                                          'pyproject', 'ini')),
    status_text           text,
    status_word           text CHECK (status_word IN ('proposed', 'accepted', 'rejected',
                                                      'deprecated', 'superseded')),
    declared_date         text,
    contract_id           text,
    contract_type         text,
    body                  text,
    blob_sha              text CHECK (blob_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'),
    -- The commit that last changed the path as of the HEAD read, and the one that added it.
    last_commit_sha       text CHECK (last_commit_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'),
    added_commit_sha      text CHECK (added_commit_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'),
    -- An ADR whose status says "superseded by" and links to another ADR file read in the same pass.
    superseded_by_node_id bigint REFERENCES node (id) ON DELETE SET NULL,
    present_at_head       boolean NOT NULL DEFAULT true,
    head_sha              text CHECK (head_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'),
    read_at               timestamptz NOT NULL DEFAULT now(),
    CHECK ((kind = 'adr') = (format IN ('madr', 'adr-tools', 'unrecognised'))),
    CHECK (kind = 'adr' OR (status_word IS NULL AND superseded_by_node_id IS NULL)),
    CHECK (kind = 'import_contract' OR (contract_id IS NULL AND contract_type IS NULL))
);

CREATE INDEX declared_decision_path_idx ON declared_decision (path);

-- The detail row describes a declared_decision node and nothing else (the `file` table does this
-- with a typed foreign key; a new enum value can't be used in a DEFAULT in its own transaction).
CREATE FUNCTION declared_decision_is_declared() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    -- The node check only when the row is new or re-pointed: a cascade's SET NULL on
    -- superseded_by_node_id may run after this row's own node is already gone.
    IF (TG_OP = 'INSERT' OR NEW.node_id <> OLD.node_id) AND NOT EXISTS (
            SELECT 1 FROM node WHERE id = NEW.node_id AND node_type::text = 'declared_decision') THEN
        RAISE EXCEPTION 'declared_decision % must describe a declared_decision node', NEW.node_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.superseded_by_node_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM node WHERE id = NEW.superseded_by_node_id
               AND node_type::text = 'declared_decision') THEN
        RAISE EXCEPTION 'superseded_by_node_id % is not a declared_decision', NEW.superseded_by_node_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER declared_decision_on_declared
    BEFORE INSERT OR UPDATE ON declared_decision
    FOR EACH ROW EXECUTE FUNCTION declared_decision_is_declared();

CREATE TABLE declared_revision (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    node_id     bigint NOT NULL REFERENCES node (id) ON DELETE CASCADE,
    -- NULL: the path (or the contract) was gone at this HEAD.
    blob_sha    text CHECK (blob_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'),
    body_sha256 text CHECK (body_sha256 ~ '^[0-9a-f]{64}$'),
    status_text text,
    status_word text CHECK (status_word IN ('proposed', 'accepted', 'rejected',
                                            'deprecated', 'superseded')),
    commit_sha  text CHECK (commit_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'),
    head_sha    text NOT NULL CHECK (head_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'),
    observed_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((blob_sha IS NULL) = (body_sha256 IS NULL))
);

CREATE INDEX declared_revision_node_idx ON declared_revision (node_id, id);

-- Append-only: a revision, once seen, is history.
CREATE FUNCTION declared_revision_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'declared_revision is append-only'
        USING ERRCODE = 'check_violation';
END;
$$;

CREATE TRIGGER declared_revision_no_update
    BEFORE UPDATE ON declared_revision
    FOR EACH ROW EXECUTE FUNCTION declared_revision_append_only();

CREATE TABLE declared_pass (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repo_node_id       bigint NOT NULL REFERENCES node (id) ON DELETE CASCADE,
    run_id             bigint REFERENCES ingestion_run (id) ON DELETE SET NULL,
    started_at         timestamptz NOT NULL DEFAULT now(),
    finished_at        timestamptz,
    outcome            text NOT NULL CHECK (outcome IN ('ok', 'clone_failed')),
    error              text,
    head_sha           text CHECK (head_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'),
    adr_files          integer NOT NULL DEFAULT 0,  -- ADR files read at HEAD
    adr_skipped        integer NOT NULL DEFAULT 0,  -- candidates not read: README/index/template, too large, not UTF-8
    adr_unrecognised   integer NOT NULL DEFAULT 0,  -- of adr_files: neither MADR nor adr-tools layout
    linter_configs     integer NOT NULL DEFAULT 0,  -- config files holding an import-linter section
    linter_unparsed    integer NOT NULL DEFAULT 0,  -- of those: could not be parsed
    contracts          integer NOT NULL DEFAULT 0,  -- import-linter contracts read
    blobs_fetched      integer NOT NULL DEFAULT 0,  -- blobs the blob-less clone had to download
    revisions_added    integer NOT NULL DEFAULT 0,
    gone_at_head       integer NOT NULL DEFAULT 0,  -- declared nodes newly absent at HEAD
    mentions_current   integer NOT NULL DEFAULT 0,  -- current mentions edges from declared nodes
    mentions_unresolved integer NOT NULL DEFAULT 0, -- URLs/shas naming nothing in the graph (yet)
    CHECK (outcome = 'ok' OR error IS NOT NULL)
);

CREATE INDEX declared_pass_repo_idx ON declared_pass (repo_node_id, id DESC);

COMMENT ON TABLE declared_decision IS
    'An ADR file or import-linter contract as the repository states it at HEAD (#187). Not a '
    'Decision: no rule or walk reads it. Text columns are repository text.';
COMMENT ON TABLE declared_revision IS
    'Each different blob (or absence) seen at a declared path, with the commit that last changed '
    'it as of that HEAD (#187). Append-only.';
COMMENT ON TABLE declared_pass IS
    'One row per declared pass (#187): counts only, no paths or text. dg status reads it.';

COMMIT;
