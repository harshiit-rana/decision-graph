-- 0034: one identity for a thing named several ways (issue #207).
--
-- `src/flask/sessions.py`, `flask.sessions` and `sessions.py` name one file. A row here says so,
-- and says why: which deterministic resolver wrote it, the fixed rule it applied, and the evidence
-- it read. Nothing is merged: no node is rewritten, renamed or deleted, and an alias never stands
-- in for a relationship. Only explicit, mechanical rules write rows; anything similarity-based is
-- a proposal (#195, proposed_edge), never an alias.
--
-- Written by entities.refresh after the file pass. Re-runnable: a row the record no longer
-- supports is RETRACTED (retracted_at, retraction_reason), never deleted or rewritten -- the same
-- contract as decision_state_event (0026) and edges under ADR 0009. The only UPDATE allowed is
-- setting retracted_at once. A row disappears only with its canonical node.
--
-- People are NOT stored here. A person's identity is their GitHub login (person.login); git author
-- emails are personal data, so the git_identity resolver is computed on read and only counted,
-- never written to this table or shown.

BEGIN;

CREATE TABLE entity_alias (
    id                bigserial   PRIMARY KEY,
    entity_kind       text        NOT NULL CHECK (entity_kind IN ('file', 'module', 'symbol',
                                                                  'label', 'issue', 'package')),
    -- The thing the alias names: a node (a file, an issue), and its canonical spelling.
    canonical_node_id bigint      NOT NULL REFERENCES node(id) ON DELETE CASCADE,
    canonical_ref     text        NOT NULL CHECK (btrim(canonical_ref) <> ''),
    alias             text        NOT NULL CHECK (btrim(alias) <> ''),
    -- The deterministic resolver that wrote the row, and the fixed rule it applied
    -- (the issue's `confidence_rule`): a key into entities.RULES, never a score.
    source            text        NOT NULL CHECK (source IN ('path_module', 'path_basename',
                                                             'git_rename', 'symbol_def',
                                                             'label_rename', 'issue_transfer',
                                                             'package_repo')),
    confidence_rule   text        NOT NULL CHECK (btrim(confidence_rule) <> ''),
    evidence          jsonb       NOT NULL DEFAULT '{}'::jsonb,
    repo_node_id      bigint      REFERENCES node(id) ON DELETE CASCADE,
    recorded_at       timestamptz NOT NULL DEFAULT now(),
    retracted_at      timestamptz,
    retraction_reason text,
    CHECK ((retracted_at IS NULL) = (retraction_reason IS NULL)),
    CHECK (retracted_at IS NULL OR retracted_at >= recorded_at)
);

-- One current row per (thing, alias, resolver): a re-run adds nothing it already holds.
CREATE UNIQUE INDEX entity_alias_current_uq
    ON entity_alias (canonical_node_id, alias, source)
    WHERE retracted_at IS NULL;
-- Lookups are exact: git paths and Python module names are case-sensitive.
CREATE INDEX entity_alias_lookup_idx ON entity_alias (alias) WHERE retracted_at IS NULL;
CREATE INDEX entity_alias_canonical_idx ON entity_alias (canonical_node_id);

CREATE OR REPLACE FUNCTION entity_alias_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.retracted_at IS NOT NULL THEN
        RAISE EXCEPTION 'entity_alias % is retracted; it cannot change again', OLD.id;
    END IF;
    IF NEW.retracted_at IS NULL
       OR (NEW.entity_kind, NEW.canonical_node_id, NEW.canonical_ref, NEW.alias, NEW.source,
           NEW.confidence_rule, NEW.evidence, NEW.repo_node_id, NEW.recorded_at)
          IS DISTINCT FROM
          (OLD.entity_kind, OLD.canonical_node_id, OLD.canonical_ref, OLD.alias, OLD.source,
           OLD.confidence_rule, OLD.evidence, OLD.repo_node_id, OLD.recorded_at) THEN
        RAISE EXCEPTION 'entity_alias is append-only: the only change allowed is retracting a row';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER entity_alias_append_only
    BEFORE UPDATE ON entity_alias
    FOR EACH ROW EXECUTE FUNCTION entity_alias_append_only();

COMMENT ON TABLE entity_alias IS
    'Another name for a node (#207): which deterministic resolver wrote it, the rule, the evidence. '
    'Append-only; a row the record stops supporting is retracted, not deleted. No people, no emails.';

COMMIT;
