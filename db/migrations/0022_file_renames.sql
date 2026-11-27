-- 0022: which commit made each rename, and the bookkeeping to detect renames (issue #149).
--
-- file_rename      one row per (renamed_from edge, commit that made it). Kept beside the edge, not
--                  in its source_ref: the edge is unique while current, so a later sighting would
--                  overwrite source_ref. A merge's first-parent diff repeats the rename its branch
--                  made, and a path can be renamed away and back again; each commit gets its own
--                  row and none replaces another. renamed_at is that commit's committer time.
-- commit_files.renames_read
--                  whether this commit's renames were looked for. Commits read before 0022 were
--                  not, so the next file pass looks again (only those with a delete and an add need
--                  git; the rest are marked without it).
-- file_ingestion_pass.renames_*
--                  what the pass found: new rename edges, pairs it would not guess, and how many
--                  already-read commits it looked at again.

BEGIN;

CREATE TABLE file_rename (
    edge_id        bigint NOT NULL REFERENCES edge (id) ON DELETE CASCADE,
    commit_node_id bigint NOT NULL REFERENCES commit (node_id) ON DELETE CASCADE,
    renamed_at     timestamptz NOT NULL,
    PRIMARY KEY (edge_id, commit_node_id)
);

CREATE INDEX file_rename_commit_idx ON file_rename (commit_node_id);

-- A renamed_from edge joins two files of one repository, and is explicit: Git recorded it.
CREATE FUNCTION renamed_from_joins_files() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM node s JOIN node d ON d.id = NEW.dst_node_id
         WHERE s.id = NEW.src_node_id AND s.node_type = 'file' AND d.node_type = 'file'
           AND s.repo_node_id IS NOT DISTINCT FROM d.repo_node_id
    ) THEN
        RAISE EXCEPTION 'renamed_from edge % must join two files of one repository', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.tag <> 'explicit' THEN
        RAISE EXCEPTION 'renamed_from edge % must be explicit', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER edge_renamed_from_joins_files
    BEFORE INSERT OR UPDATE ON edge
    FOR EACH ROW WHEN (NEW.edge_type = 'renamed_from')
    EXECUTE FUNCTION renamed_from_joins_files();

CREATE FUNCTION file_rename_is_on_renamed_from() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM edge WHERE id = NEW.edge_id AND edge_type = 'renamed_from') THEN
        RAISE EXCEPTION 'file_rename % must describe a renamed_from edge', NEW.edge_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER file_rename_on_renamed_from
    BEFORE INSERT OR UPDATE ON file_rename
    FOR EACH ROW EXECUTE FUNCTION file_rename_is_on_renamed_from();

ALTER TABLE commit_files ADD COLUMN renames_read boolean NOT NULL DEFAULT false;

ALTER TABLE file_ingestion_pass
    ADD COLUMN renames_added      integer NOT NULL DEFAULT 0,
    ADD COLUMN renames_ambiguous  integer NOT NULL DEFAULT 0,
    ADD COLUMN renames_backfilled integer NOT NULL DEFAULT 0;

COMMENT ON TABLE file_change IS
    'What the commit of a modifies edge did to the path (#148). A rename stays deleted + added here; '
    'when the content is identical, a renamed_from edge links the two files (#149, file_rename).';
COMMENT ON COLUMN file_ingestion_pass.renames_ambiguous IS
    'Delete/add pairs not linked: the blob id appeared more than once on one side in that commit, '
    'so which path became which is a guess (#149).';

COMMIT;
