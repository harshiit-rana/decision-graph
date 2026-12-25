-- 0025: the quarantine for proposed relationships (issue #195, ADR 0001 as accepted 2026-12-12).
--
-- The owner's rule: an LLM never directly inserts an unverified relationship into the trusted
-- graph. Every generator (rules, embeddings, an LLM judge) writes only to `proposed_edge`. No
-- traversal, report, MCP tool or `dg ask` reads it (a test greps the modules for the name). A
-- proposal reaches `edge` only as an `inferred` edge that names it, and the database refuses that
-- edge unless the proposal has been through the validator and, by default, a human.
--
-- What this migration enforces, in triggers rather than in calling code:
--   1. An `inferred` edge must name a proposal (`edge.proposed_edge_id`), for the same pair and
--      type, in status `accepted` -- or `validated` when graph_config.inferred_requires_human = 0.
--      Only the validator path may create such an edge (see 4).
--   2. A proposal is created `pending`. Its content (pair, type, generator, score, evidence) never
--      changes afterwards; only its status moves, along fixed transitions, each with who decided.
--   3. A pair a human rejected is suppressed for every generator, in either direction and for
--      every edge type: proposing it again is refused.
--   4. `validated`, `rejected_by_validator` and `promoted` (and an inferred edge) may be written
--      only by the schema owner or a superuser. With the #172 roles that means: not `dg_app`
--      directly, only a SECURITY DEFINER function owned by `dg_owner` -- the validator, #199,
--      which does not exist yet. Without the roles every `dg` command is the superuser and this
--      check separates nothing; that is stated, not hidden.
--   5. `dg_reader` sees only (id, generator, status): enough to count, not the evidence text or
--      the reasons. `dg_app` may not DELETE a proposal, so a rejection can't be erased to lift its
--      suppression.
--
-- Nothing is backfilled. The real graphs hold no inferred edges (inference.propose() is a stub);
-- if one does, the CHECK below fails the migration rather than inventing a proposal for it.

BEGIN;

CREATE TYPE proposal_status AS ENUM (
    'pending',
    'validated',
    'rejected_by_validator',
    'accepted',
    'rejected_by_human',
    'promoted',
    'retracted'
);

CREATE TABLE proposed_edge (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    src_node_id       bigint      NOT NULL REFERENCES node (id) ON DELETE CASCADE,
    dst_node_id       bigint      NOT NULL REFERENCES node (id) ON DELETE CASCADE,
    edge_type         edge_type   NOT NULL,
    generator         text        NOT NULL
        CHECK (generator ~ '^(rule|embedding|llm):[A-Za-z0-9._/@+-]+$'),
    generator_version text        NOT NULL CHECK (length(generator_version) BETWEEN 1 AND 200),
    -- Generator-native. Never compared across generators.
    score             double precision,
    -- Verbatim spans from each artifact with their offsets, plus rule features.
    evidence          jsonb       NOT NULL CHECK (jsonb_typeof(evidence) = 'object'),
    status            proposal_status NOT NULL DEFAULT 'pending',
    decided_by        text,
    decided_at        timestamptz,
    reason            text,
    promoted_edge_id  bigint      REFERENCES edge (id),
    created_at        timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT proposed_edge_no_self_loop CHECK (src_node_id <> dst_node_id),
    CONSTRAINT proposed_edge_decided
        CHECK (status = 'pending' OR (decided_by IS NOT NULL AND length(decided_by) > 0
                                      AND decided_at IS NOT NULL)),
    CONSTRAINT proposed_edge_promoted_has_edge
        CHECK (status <> 'promoted' OR promoted_edge_id IS NOT NULL),
    CONSTRAINT proposed_edge_rejection_has_reason
        CHECK (status NOT IN ('rejected_by_validator', 'rejected_by_human', 'retracted')
               OR (reason IS NOT NULL AND length(reason) > 0)),
    CONSTRAINT proposed_edge_one_per_generator UNIQUE (src_node_id, dst_node_id, edge_type, generator)
);

CREATE INDEX proposed_edge_status_idx ON proposed_edge (status, generator);
CREATE INDEX proposed_edge_suppressed_idx
    ON proposed_edge (LEAST(src_node_id, dst_node_id), GREATEST(src_node_id, dst_node_id))
    WHERE status = 'rejected_by_human';

COMMENT ON TABLE proposed_edge IS
    'Quarantine for proposed relationships (#195, ADR 0001). Read by no traversal, report, MCP tool '
    'or dg ask. Reaches edge only as an inferred edge naming it, through the validator (#199).';

INSERT INTO graph_config (key, value, note) VALUES
    ('inferred_requires_human', 1,
     'ADR 0001 (owner, 2026-12-12): 1 = an inferred edge needs a proposal a human accepted; '
     '0 = a validated proposal is enough. Default 1.');

-- The schema owner or a superuser: the only sessions the validator path runs as.
CREATE FUNCTION proposal_privileged() RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT current_user = pg_get_userbyid(c.relowner)
           OR COALESCE((SELECT rolsuper FROM pg_roles WHERE rolname = current_user), false)
      FROM pg_class c WHERE c.oid = 'public.proposed_edge'::regclass;
$$;

-- ---------------------------------------------------------------------------
-- proposed_edge: creation, immutable content, status transitions, suppression
-- ---------------------------------------------------------------------------

CREATE FUNCTION proposed_edge_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_allowed boolean;
    v_validator_only boolean;
    v_edge record;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'pending' OR NEW.decided_by IS NOT NULL OR NEW.decided_at IS NOT NULL
           OR NEW.reason IS NOT NULL OR NEW.promoted_edge_id IS NOT NULL THEN
            RAISE EXCEPTION 'a proposal is created pending and undecided; status moves only by update'
                USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (
            SELECT 1 FROM proposed_edge p
             WHERE p.status = 'rejected_by_human'
               AND LEAST(p.src_node_id, p.dst_node_id) = LEAST(NEW.src_node_id, NEW.dst_node_id)
               AND GREATEST(p.src_node_id, p.dst_node_id) = GREATEST(NEW.src_node_id, NEW.dst_node_id)
        ) THEN
            RAISE EXCEPTION 'pair (%, %) is suppressed: a human rejected it; no generator may propose it again',
                NEW.src_node_id, NEW.dst_node_id
                USING ERRCODE = 'check_violation';
        END IF;
        NEW.created_at := now();
        RETURN NEW;
    END IF;

    -- UPDATE: what was proposed never changes.
    IF NEW.src_node_id <> OLD.src_node_id OR NEW.dst_node_id <> OLD.dst_node_id
       OR NEW.edge_type <> OLD.edge_type OR NEW.generator <> OLD.generator
       OR NEW.generator_version <> OLD.generator_version
       OR NEW.score IS DISTINCT FROM OLD.score OR NEW.evidence <> OLD.evidence
       OR NEW.created_at <> OLD.created_at THEN
        RAISE EXCEPTION 'proposal % content is immutable; only its status moves', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.status = OLD.status THEN
        RAISE EXCEPTION 'proposal % update must change its status (now %)', OLD.id, OLD.status
            USING ERRCODE = 'check_violation';
    END IF;

    v_allowed := CASE OLD.status
        WHEN 'pending' THEN NEW.status IN ('validated', 'rejected_by_validator', 'rejected_by_human', 'retracted')
        WHEN 'rejected_by_validator' THEN NEW.status IN ('validated', 'rejected_by_human', 'retracted')
        WHEN 'validated' THEN NEW.status IN ('accepted', 'rejected_by_human', 'promoted', 'retracted')
        WHEN 'accepted' THEN NEW.status IN ('promoted', 'rejected_by_human', 'retracted')
        WHEN 'promoted' THEN NEW.status = 'retracted'
        ELSE false  -- rejected_by_human and retracted are final
    END;
    IF NOT v_allowed THEN
        RAISE EXCEPTION 'proposal % cannot move from % to %', OLD.id, OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;

    v_validator_only := NEW.status IN ('validated', 'rejected_by_validator', 'promoted');
    IF v_validator_only AND NOT proposal_privileged() THEN
        RAISE EXCEPTION 'only the validator may set a proposal to % (role % may not)', NEW.status, current_user
            USING ERRCODE = 'insufficient_privilege';
    END IF;

    IF NEW.status = 'promoted' THEN
        SELECT e.id, e.proposed_edge_id INTO v_edge FROM edge e WHERE e.id = NEW.promoted_edge_id;
        IF NOT FOUND OR v_edge.proposed_edge_id IS DISTINCT FROM NEW.id THEN
            RAISE EXCEPTION 'proposal % can be promoted only to an inferred edge that names it', NEW.id
                USING ERRCODE = 'check_violation';
        END IF;
    ELSIF NEW.promoted_edge_id IS DISTINCT FROM OLD.promoted_edge_id THEN
        RAISE EXCEPTION 'promoted_edge_id of proposal % is set only by promotion', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;

    IF OLD.status = 'promoted' AND EXISTS (
        SELECT 1 FROM edge e WHERE e.id = OLD.promoted_edge_id
           AND e.retracted_at IS NULL AND e.valid_to IS NULL
    ) THEN
        RAISE EXCEPTION 'retract or end edge % before retracting proposal %', OLD.promoted_edge_id, OLD.id
            USING ERRCODE = 'check_violation';
    END IF;

    NEW.decided_at := now();  -- the database clock, never the caller's
    RETURN NEW;
END;
$$;

CREATE TRIGGER proposed_edge_guard
    BEFORE INSERT OR UPDATE ON proposed_edge
    FOR EACH ROW EXECUTE FUNCTION proposed_edge_guard();

-- ---------------------------------------------------------------------------
-- edge: an inferred edge exists only as a promoted proposal
-- ---------------------------------------------------------------------------

ALTER TABLE edge ADD COLUMN proposed_edge_id bigint REFERENCES proposed_edge (id);
ALTER TABLE edge ADD CONSTRAINT edge_inferred_names_its_proposal
    CHECK ((tag = 'inferred') = (proposed_edge_id IS NOT NULL));
CREATE UNIQUE INDEX edge_proposed_edge_uidx ON edge (proposed_edge_id) WHERE proposed_edge_id IS NOT NULL;

COMMENT ON COLUMN edge.proposed_edge_id IS
    'For an inferred edge: the proposal it was promoted from (#195). Required iff tag = inferred.';

CREATE FUNCTION edge_inferred_needs_proposal() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    p record;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW.proposed_edge_id IS DISTINCT FROM OLD.proposed_edge_id OR NEW.tag <> OLD.tag
           OR (NEW.tag = 'inferred' AND (NEW.src_node_id <> OLD.src_node_id
               OR NEW.dst_node_id <> OLD.dst_node_id OR NEW.edge_type <> OLD.edge_type)) THEN
            RAISE EXCEPTION 'edge % cannot change its tag, its proposal or an inferred pair after creation', OLD.id
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;

    IF NEW.tag <> 'inferred' OR NEW.proposed_edge_id IS NULL THEN
        -- edge_inferred_names_its_proposal refuses a proposal id on any other edge, and an
        -- inferred edge without one, whoever inserts it.
        RETURN NEW;
    END IF;
    IF NOT proposal_privileged() THEN
        RAISE EXCEPTION 'only the validator may create an inferred edge (role % may not)', current_user
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT * INTO p FROM proposed_edge WHERE id = NEW.proposed_edge_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'inferred edge names proposal %, which does not exist', NEW.proposed_edge_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF p.src_node_id <> NEW.src_node_id OR p.dst_node_id <> NEW.dst_node_id OR p.edge_type <> NEW.edge_type THEN
        RAISE EXCEPTION 'inferred edge (%, %, %) does not match proposal % (%, %, %)',
            NEW.src_node_id, NEW.dst_node_id, NEW.edge_type, p.id, p.src_node_id, p.dst_node_id, p.edge_type
            USING ERRCODE = 'check_violation';
    END IF;
    IF NOT (p.status = 'accepted'
            OR (p.status = 'validated' AND COALESCE(graph_config_num('inferred_requires_human'), 1) = 0)) THEN
        RAISE EXCEPTION 'inferred edge needs an accepted proposal (inferred_requires_human = %); proposal % is %',
            COALESCE(graph_config_num('inferred_requires_human'), 1), p.id, p.status
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER edge_inferred_needs_proposal
    BEFORE INSERT OR UPDATE ON edge
    FOR EACH ROW EXECUTE FUNCTION edge_inferred_needs_proposal();

-- ---------------------------------------------------------------------------
-- Privileges, when the #172 roles exist. roles.grant_existing() re-asserts the same.
-- ---------------------------------------------------------------------------

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dg_reader') THEN
        REVOKE ALL ON proposed_edge FROM dg_reader;
        GRANT SELECT (id, generator, status) ON proposed_edge TO dg_reader;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dg_app') THEN
        REVOKE DELETE, TRUNCATE ON proposed_edge FROM dg_app;
    END IF;
END;
$$;

COMMIT;
