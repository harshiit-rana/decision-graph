-- 0028: the validator -- the only path from a proposal to an `inferred` edge (issue #199, ADR 0001).
--
-- Migration 0025 built the quarantine and left one door: an inferred edge may be created only by
-- the schema owner or a superuser, for a proposal that was validated and (by default) accepted by a
-- human. This migration is that door. Its rules are code in the database, deterministic and
-- versioned (proposal_validator_version()); no model, no network, no caller-supplied judgement.
--
--   validate_proposals()  pending / rejected_by_validator -> validated | rejected_by_validator,
--                         each with a reason code; re-checks validated / accepted / promoted ones
--                         and retracts what went stale or was suppressed.
--   promote_proposals()   accepted (or validated, when graph_config.inferred_requires_human = 0)
--                         -> an inferred edge with extractor 'proposal:<id>' -> promoted.
--
-- Both are SECURITY DEFINER, owned by whoever owns the schema (dg_owner with the #172 roles), so
-- dg_app can run them but still cannot set `validated` or `promoted` itself. Without the roles
-- every command is the superuser and this separates nothing; that is stated, not hidden.
--
-- Rules, in the order checked; the first that fails is the reason (reason = '<code>: <detail>';
-- details hold ids, numbers and generator names only, never repository text):
--   suppressed        a human rejected the pair (either direction, any edge type).
--   not_decision      neither end is a Decision (the 0001 gate, re-checked).
--   stale             a quoted node's body changed after the proposal (#180 body_revision).
--   quotes_verbatim   every span in evidence.spans is the current text at its offsets, and both
--                     ends are quoted. Span (the #196 shape): {"node_id": id, "field": "body" |
--                     "title", "start": n, "end": n, "text": "..."} (other keys ignored; "node" is
--                     read when "node_id" is absent). node_id is an end of the pair or a comment
--                     on one. Offsets are 0-based characters (Python str), end exclusive.
--   threshold         the proposal's own score >= graph_config 'validator_threshold:<generator>',
--                     whose note must name its label set ('labels=...') and a date. No measured
--                     threshold -> no promotion. The score must lie in [0, 1]: it becomes the
--                     edge's relevance, and the 0001 gate (>= inferred_edge_min_relevance) still
--                     applies on top.
--   no_explicit_path  no explicit, current path of at most graph_config 'validator_max_depth'
--                     (3) hops, either direction, over the edge types the Why and Impact walks
--                     cross, already joins the two ends.
--   agreement         at least graph_config 'validator_min_generators' (2) independent generators
--                     propose the same pair and type and pass the rules above. Independent means
--                     different kinds (rule / embedding / llm) unless 'validator_agreement_by_kind'
--                     is 0. 'validator_solo:<generator>' = 1 lets that generator stand alone.
--   cap               after ranking (more supporting generators first, then the oldest proposal),
--                     a pair is cut when an end already holds inferred_edge_max_per_node validated,
--                     accepted or promoted pairs. The cut is recorded as the reason.
--
-- Automatic retraction: a promoted edge is retracted, and its proposal moved to `retracted` (or
-- `rejected_by_human`), when a human rejects any proposal for the pair, or when a quoted body
-- changes (a trigger on body_revision). validate_proposals() also catches a changed title.

BEGIN;

CREATE FUNCTION proposal_validator_version() RETURNS text
LANGUAGE sql IMMUTABLE AS $$ SELECT '1'::text $$;

COMMENT ON FUNCTION proposal_validator_version() IS
    'Version of the proposal validator rules (#199). Recorded as decided_by = validator:<version>.';

INSERT INTO graph_config (key, value, note) VALUES
    ('validator_max_depth', 3,
     '#199: no_explicit_path looks this many hops for an explicit path (reasoning.DEFAULT_MAX_DEPTH).'),
    ('validator_min_generators', 2,
     '#199 / ADR 0001: independent generators that must agree before a proposal is validated.'),
    ('validator_agreement_by_kind', 1,
     '#199: 1 = generators are independent only if of different kinds (rule/embedding/llm); 0 = by name.')
ON CONFLICT (key) DO NOTHING;

-- ---------------------------------------------------------------------------
-- Helpers (invoker rights; read only)
-- ---------------------------------------------------------------------------

-- The nodes evidence.spans quotes. Malformed entries are skipped here (quotes_verbatim refuses them).
CREATE FUNCTION proposal_quoted_nodes(p_evidence jsonb) RETURNS bigint[]
LANGUAGE sql IMMUTABLE AS $$
    SELECT COALESCE(array_agg(DISTINCT COALESCE(s ->> 'node_id', s ->> 'node')::bigint), '{}'::bigint[])
      FROM jsonb_array_elements(CASE WHEN jsonb_typeof(p_evidence -> 'spans') = 'array'
                                     THEN p_evidence -> 'spans' ELSE '[]'::jsonb END) s
     WHERE jsonb_typeof(s) = 'object' AND COALESCE(s ->> 'node_id', s ->> 'node', '') ~ '^[0-9]{1,18}$';
$$;

-- The current text a span may quote: a node's title, or its body (a commit's message).
CREATE FUNCTION proposal_node_text(p_node bigint, p_field text) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN p_field = 'title' THEN (SELECT title FROM node WHERE id = p_node)
                ELSE COALESCE((SELECT body FROM issue WHERE node_id = p_node),
                              (SELECT body FROM pull_request WHERE node_id = p_node),
                              (SELECT body FROM comment WHERE node_id = p_node),
                              (SELECT body FROM release WHERE node_id = p_node),
                              (SELECT body FROM wiki_page WHERE node_id = p_node),
                              (SELECT message FROM commit WHERE node_id = p_node))
           END;
$$;

-- NULL when every quote is verbatim; otherwise 'stale: ...' or 'quotes_verbatim: ...'.
CREATE FUNCTION proposal_quotes_check(p proposed_edge) RETURNS text
LANGUAGE plpgsql STABLE AS $$
DECLARE
    s jsonb;
    v_node bigint;
    v_end_node bigint;
    v_field text;
    v_start int;
    v_end int;
    v_text text;
    v_rev record;
    v_src_quoted boolean := false;
    v_dst_quoted boolean := false;
BEGIN
    IF jsonb_typeof(p.evidence -> 'spans') IS DISTINCT FROM 'array'
       OR jsonb_array_length(p.evidence -> 'spans') = 0 THEN
        RETURN 'quotes_verbatim: evidence holds no spans';
    END IF;
    SELECT r.id, r.node_id INTO v_rev FROM body_revision r
     WHERE r.node_id = ANY (proposal_quoted_nodes(p.evidence)) AND r.noticed_at > p.created_at
     ORDER BY r.id LIMIT 1;
    IF FOUND THEN
        RETURN format('stale: body of node %s changed after the proposal (body_revision %s)',
                      v_rev.node_id, v_rev.id);
    END IF;
    FOR s IN SELECT value FROM jsonb_array_elements(p.evidence -> 'spans') LOOP
        IF jsonb_typeof(s) IS DISTINCT FROM 'object'
           OR COALESCE(s ->> 'node_id', s ->> 'node', '') !~ '^[0-9]{1,18}$'
           OR COALESCE(s ->> 'start', '') !~ '^[0-9]{1,9}$'
           OR COALESCE(s ->> 'end', '') !~ '^[0-9]{1,9}$'
           OR jsonb_typeof(s -> 'text') IS DISTINCT FROM 'string'
           OR (s ->> 'text') = '' THEN
            RETURN 'quotes_verbatim: a span lacks a node, start, end or non-empty text';
        END IF;
        v_node := COALESCE(s ->> 'node_id', s ->> 'node')::bigint;
        v_start := (s ->> 'start')::int;
        v_end := (s ->> 'end')::int;
        v_field := COALESCE(s ->> 'field', 'body');
        IF v_field = 'message' THEN v_field := 'body'; END IF;
        IF v_field NOT IN ('body', 'title') THEN
            RETURN 'quotes_verbatim: a span names a field other than body or title';
        END IF;
        -- A span quotes an end itself, or a comment on an end (node_id is then the comment's).
        v_end_node := CASE WHEN v_node IN (p.src_node_id, p.dst_node_id) THEN v_node
                           ELSE (SELECT c.parent_node_id FROM comment c WHERE c.node_id = v_node
                                    AND c.parent_node_id IN (p.src_node_id, p.dst_node_id)) END;
        IF v_end_node IS NULL THEN
            RETURN format('quotes_verbatim: a span quotes node %s, which is neither an end of the pair '
                          'nor a comment on one', v_node);
        END IF;
        v_text := proposal_node_text(v_node, v_field);
        IF v_text IS NULL THEN
            RETURN format('quotes_verbatim: node %s has no %s to quote', v_node, v_field);
        END IF;
        IF v_end - v_start <> char_length(s ->> 'text')
           OR substr(v_text, v_start + 1, v_end - v_start) IS DISTINCT FROM (s ->> 'text') THEN
            RETURN format('quotes_verbatim: span [%s, %s) of node %s %s is not the quoted text',
                          v_start, v_end, v_node, v_field);
        END IF;
        IF v_end_node = p.src_node_id THEN v_src_quoted := true; END IF;
        IF v_end_node = p.dst_node_id THEN v_dst_quoted := true; END IF;
    END LOOP;
    IF NOT v_src_quoted THEN
        RETURN format('quotes_verbatim: no quote from node %s', p.src_node_id);
    END IF;
    IF NOT v_dst_quoted THEN
        RETURN format('quotes_verbatim: no quote from node %s', p.dst_node_id);
    END IF;
    RETURN NULL;
END;
$$;

-- The rules that hold for one proposal by itself, in order. NULL = passes.
CREATE FUNCTION proposal_individual_check(p proposed_edge) RETURNS text
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_id bigint;
    v_reason text;
    v_cfg record;
BEGIN
    SELECT q.id INTO v_id FROM proposed_edge q
     WHERE q.status = 'rejected_by_human'
       AND LEAST(q.src_node_id, q.dst_node_id) = LEAST(p.src_node_id, p.dst_node_id)
       AND GREATEST(q.src_node_id, q.dst_node_id) = GREATEST(p.src_node_id, p.dst_node_id)
     ORDER BY q.id LIMIT 1;
    IF FOUND THEN
        RETURN format('suppressed: a human rejected this pair (proposal %s)', v_id);
    END IF;

    SELECT n.id INTO v_id FROM node n
     WHERE n.id IN (p.src_node_id, p.dst_node_id) AND n.node_type = 'decision' ORDER BY n.id LIMIT 1;
    IF FOUND THEN
        RETURN format('not_decision: node %s is a Decision', v_id);
    END IF;

    v_reason := proposal_quotes_check(p);
    IF v_reason IS NOT NULL THEN
        RETURN v_reason;
    END IF;

    SELECT value, note INTO v_cfg FROM graph_config WHERE key = 'validator_threshold:' || p.generator;
    IF NOT FOUND THEN
        RETURN format('threshold: no threshold measured for %s', p.generator);
    END IF;
    IF v_cfg.note !~ 'labels=[^[:space:]]+' OR v_cfg.note !~ '[0-9]{4}-[0-9]{2}-[0-9]{2}' THEN
        RETURN format('threshold: the threshold for %s does not name its label set (labels=...) and date',
                      p.generator);
    END IF;
    IF p.score IS NULL THEN
        RETURN 'threshold: the proposal has no score';
    END IF;
    IF p.score < 0 OR p.score > 1 THEN
        RETURN format('threshold: score %s is outside [0, 1]', p.score);
    END IF;
    IF p.score < v_cfg.value THEN
        RETURN format('threshold: score %s is below %s, the threshold measured for %s',
                      p.score, v_cfg.value, p.generator);
    END IF;
    RETURN NULL;
END;
$$;

-- Is there already an explicit, current path between a and b of at most p_depth hops, over the
-- edge types the Why and Impact walks cross (reasoning.WHY_EDGES + IMPACT_EDGES; a test keeps the
-- two lists equal), in either direction? Breadth-first over visited sets, not paths.
CREATE FUNCTION explicit_path_exists(p_a bigint, p_b bigint, p_depth int) RETURNS boolean
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_types edge_type[] := ARRAY['motivated_by', 'implemented_by', 'implements', 'discussed_in',
                                 'references', 'supersedes', 'superseded_by',
                                 'depends_on', 'closes', 'deployed_by']::edge_type[];
    v_visited bigint[] := ARRAY[p_a];
    v_frontier bigint[] := ARRAY[p_a];
    v_next bigint[];
BEGIN
    FOR d IN 1 .. GREATEST(p_depth, 0) LOOP
        SELECT array_agg(DISTINCT nb) INTO v_next FROM (
            SELECT e.dst_node_id AS nb FROM edge e
             WHERE e.src_node_id = ANY (v_frontier) AND e.tag = 'explicit'
               AND e.valid_to IS NULL AND e.retracted_at IS NULL AND e.edge_type = ANY (v_types)
            UNION
            SELECT e.src_node_id FROM edge e
             WHERE e.dst_node_id = ANY (v_frontier) AND e.tag = 'explicit'
               AND e.valid_to IS NULL AND e.retracted_at IS NULL AND e.edge_type = ANY (v_types)
        ) s WHERE NOT (nb = ANY (v_visited));
        IF v_next IS NULL THEN
            RETURN false;
        END IF;
        IF p_b = ANY (v_next) THEN
            RETURN true;
        END IF;
        v_visited := v_visited || v_next;
        v_frontier := v_next;
    END LOOP;
    RETURN false;
END;
$$;

-- Distinct generators that propose p's pair and type (either direction) and pass the rules that
-- hold for a proposal by itself. Includes p's own generator when p passes.
CREATE FUNCTION proposal_supporters(p proposed_edge) RETURNS text[]
LANGUAGE sql STABLE AS $$
    SELECT COALESCE(array_agg(DISTINCT q.generator ORDER BY q.generator), '{}'::text[])
      FROM proposed_edge q
     WHERE LEAST(q.src_node_id, q.dst_node_id) = LEAST(p.src_node_id, p.dst_node_id)
       AND GREATEST(q.src_node_id, q.dst_node_id) = GREATEST(p.src_node_id, p.dst_node_id)
       AND q.edge_type = p.edge_type
       AND q.status IN ('pending', 'rejected_by_validator', 'validated', 'accepted', 'promoted')
       AND proposal_individual_check(q) IS NULL;
$$;

-- Every rule but the cap. NULL = passes.
CREATE FUNCTION proposal_check(p proposed_edge) RETURNS text
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_reason text;
    v_gens text[];
    v_needed int;
    v_have int;
BEGIN
    v_reason := proposal_individual_check(p);
    IF v_reason IS NOT NULL THEN
        RETURN v_reason;
    END IF;
    IF explicit_path_exists(p.src_node_id, p.dst_node_id,
                            COALESCE(graph_config_num('validator_max_depth'), 3)::int) THEN
        RETURN format('no_explicit_path: an explicit path of at most %s hops already joins nodes %s and %s',
                      COALESCE(graph_config_num('validator_max_depth'), 3)::int, p.src_node_id, p.dst_node_id);
    END IF;
    v_gens := proposal_supporters(p);
    IF EXISTS (SELECT 1 FROM unnest(v_gens) g JOIN graph_config c ON c.key = 'validator_solo:' || g
                WHERE c.value = 1) THEN
        RETURN NULL;
    END IF;
    v_needed := COALESCE(graph_config_num('validator_min_generators'), 2)::int;
    IF COALESCE(graph_config_num('validator_agreement_by_kind'), 1) = 1 THEN
        SELECT count(DISTINCT split_part(g, ':', 1)) INTO v_have FROM unnest(v_gens) g;
    ELSE
        v_have := cardinality(v_gens);
    END IF;
    IF v_have < v_needed THEN
        RETURN format('agreement: %s independent generator(s) support this pair (%s needed): %s',
                      v_have, v_needed, array_to_string(v_gens, ', '));
    END IF;
    RETURN NULL;
END;
$$;

-- The rules a validated, accepted or promoted proposal must keep passing.
CREATE FUNCTION proposal_integrity_check(p proposed_edge) RETURNS text
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_reason text;
BEGIN
    v_reason := proposal_individual_check(p);
    IF v_reason IS NULL OR v_reason LIKE 'threshold:%' THEN
        RETURN NULL;  -- a threshold raised later does not undo a reviewed decision
    END IF;
    RETURN v_reason;
END;
$$;

-- Retract a proposal (and its edge, if promoted). Used by the validator and the triggers below.
CREATE FUNCTION proposal_retract(p proposed_edge, p_reason text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF p.status = 'promoted' THEN
        PERFORM retract_edge(p.promoted_edge_id, format('proposal %s: %s', p.id, p_reason));
    END IF;
    UPDATE proposed_edge SET status = 'retracted', reason = p_reason,
                             decided_by = 'validator:' || proposal_validator_version()
     WHERE id = p.id;
END;
$$;

-- ---------------------------------------------------------------------------
-- The validator and promotion (SECURITY DEFINER: run as the schema owner)
-- ---------------------------------------------------------------------------

CREATE FUNCTION validate_proposals()
RETURNS TABLE (proposal_id bigint, outcome text, reason text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_by text := 'validator:' || proposal_validator_version();
    v_cap int := COALESCE(graph_config_num('inferred_edge_max_per_node'), 4)::int;
    r proposed_edge;
    v_reason text;
    v_ids bigint[] := '{}';
    v_nsup int[] := '{}';
    g record;
    v_rank int := 0;
    v_end bigint;
    v_load bigint;
    v_cut text;
BEGIN
    -- One validator at a time: the cap depends on what earlier groups were admitted.
    PERFORM pg_advisory_xact_lock(hashtext('decision_graph.validate_proposals'));

    -- 1. What already passed must keep passing (a human rejection, a changed body or title).
    FOR r IN SELECT * FROM proposed_edge q WHERE q.status IN ('validated', 'accepted', 'promoted')
              ORDER BY q.id FOR UPDATE LOOP
        v_reason := proposal_integrity_check(r);
        IF v_reason IS NOT NULL THEN
            PERFORM proposal_retract(r, v_reason);
            proposal_id := r.id; outcome := 'retracted'; reason := v_reason;
            RETURN NEXT;
        END IF;
    END LOOP;

    -- 2. Every rule but the cap, for what has not passed yet.
    FOR r IN SELECT * FROM proposed_edge q WHERE q.status IN ('pending', 'rejected_by_validator')
              ORDER BY q.id FOR UPDATE LOOP
        v_reason := proposal_check(r);
        IF v_reason IS NULL THEN
            v_ids := v_ids || r.id;
            v_nsup := v_nsup || cardinality(proposal_supporters(r));
        ELSIF r.status = 'pending' THEN
            UPDATE proposed_edge q SET status = 'rejected_by_validator', decided_by = v_by, reason = v_reason
             WHERE q.id = r.id;
            proposal_id := r.id; outcome := 'rejected_by_validator'; reason := v_reason;
            RETURN NEXT;
        END IF;
        -- An earlier rejection that still fails stays as it was (a status must change to update).
    END LOOP;

    -- 3. The cap, pair by pair: more supporting generators first, then the oldest proposal.
    FOR g IN
        SELECT LEAST(q.src_node_id, q.dst_node_id) AS lo, GREATEST(q.src_node_id, q.dst_node_id) AS hi,
               q.edge_type AS et, array_agg(q.id ORDER BY q.id) AS ids, max(c.nsup) AS nsup,
               min(q.id) AS first_id
          FROM unnest(v_ids, v_nsup) AS c(id, nsup) JOIN proposed_edge q ON q.id = c.id
         GROUP BY 1, 2, 3
         ORDER BY max(c.nsup) DESC, min(q.id)
    LOOP
        v_rank := v_rank + 1;
        v_cut := NULL;
        IF NOT EXISTS (
            SELECT 1 FROM proposed_edge q
             WHERE LEAST(q.src_node_id, q.dst_node_id) = g.lo AND GREATEST(q.src_node_id, q.dst_node_id) = g.hi
               AND q.edge_type = g.et AND q.status IN ('validated', 'accepted', 'promoted')
        ) THEN
            FOREACH v_end IN ARRAY ARRAY[g.lo, g.hi] LOOP
                SELECT count(DISTINCT (LEAST(q.src_node_id, q.dst_node_id), GREATEST(q.src_node_id, q.dst_node_id),
                                       q.edge_type))
                  INTO v_load FROM proposed_edge q
                 WHERE (q.src_node_id = v_end OR q.dst_node_id = v_end)
                   AND q.status IN ('validated', 'accepted', 'promoted');
                IF v_load >= v_cap THEN
                    v_cut := format('cap: node %s already holds %s validated, accepted or promoted pair(s) '
                                    '(cap %s); this pair ranked %s with %s generator(s)',
                                    v_end, v_load, v_cap, v_rank, g.nsup);
                    EXIT;
                END IF;
            END LOOP;
        END IF;
        FOR r IN SELECT * FROM proposed_edge q WHERE q.id = ANY (g.ids) ORDER BY q.id LOOP
            IF v_cut IS NULL THEN
                v_reason := 'passed: supported by ' || array_to_string(proposal_supporters(r), ', ');
                UPDATE proposed_edge q SET status = 'validated', decided_by = v_by, reason = v_reason
                 WHERE q.id = r.id;
                proposal_id := r.id; outcome := 'validated'; reason := v_reason;
                RETURN NEXT;
            ELSIF r.status = 'pending' THEN
                UPDATE proposed_edge q SET status = 'rejected_by_validator', decided_by = v_by, reason = v_cut
                 WHERE q.id = r.id;
                proposal_id := r.id; outcome := 'rejected_by_validator'; reason := v_cut;
                RETURN NEXT;
            END IF;
        END LOOP;
    END LOOP;
END;
$$;

COMMENT ON FUNCTION validate_proposals() IS
    'The proposal validator (#199): deterministic, versioned rules; the only writer of validated / '
    'rejected_by_validator. See migration 0028 for the rules and reason codes.';

CREATE FUNCTION promote_proposals()
RETURNS TABLE (proposal_id bigint, outcome text, edge_id bigint, reason text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_by text := 'validator:' || proposal_validator_version();
    v_human int := COALESCE(graph_config_num('inferred_requires_human'), 1)::int;
    r proposed_edge;
    v_reason text;
    v_edge bigint;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('decision_graph.validate_proposals'));
    FOR r IN
        SELECT DISTINCT ON (LEAST(q.src_node_id, q.dst_node_id), GREATEST(q.src_node_id, q.dst_node_id), q.edge_type) q.*
          FROM proposed_edge q
         WHERE (q.status = 'accepted' OR (q.status = 'validated' AND v_human = 0))
           AND NOT EXISTS (
               SELECT 1 FROM proposed_edge o
                WHERE LEAST(o.src_node_id, o.dst_node_id) = LEAST(q.src_node_id, q.dst_node_id)
                  AND GREATEST(o.src_node_id, o.dst_node_id) = GREATEST(q.src_node_id, q.dst_node_id)
                  AND o.edge_type = q.edge_type AND o.status = 'promoted')
         ORDER BY LEAST(q.src_node_id, q.dst_node_id), GREATEST(q.src_node_id, q.dst_node_id), q.edge_type, q.id
    LOOP
        -- Every rule again: a supporter may have been rejected, or an explicit path appeared.
        v_reason := proposal_check(r);
        IF v_reason IS NOT NULL THEN
            PERFORM proposal_retract(r, v_reason);
            proposal_id := r.id; outcome := 'retracted'; edge_id := NULL; reason := v_reason;
            RETURN NEXT;
            CONTINUE;
        END IF;
        BEGIN
            INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, extractor,
                              relevance, proposed_edge_id)
            VALUES (r.src_node_id, r.dst_node_id, r.edge_type, 'inferred', 'inferred',
                    'proposal:' || r.id, r.score, r.id)
            RETURNING id INTO v_edge;
            v_reason := 'passed: supported by ' || array_to_string(proposal_supporters(r), ', ');
            UPDATE proposed_edge q SET status = 'promoted', decided_by = v_by, reason = v_reason,
                                       promoted_edge_id = v_edge
             WHERE q.id = r.id;
            proposal_id := r.id; outcome := 'promoted'; edge_id := v_edge; reason := v_reason;
            RETURN NEXT;
        EXCEPTION WHEN check_violation OR unique_violation THEN
            -- The 0001 gate (relevance, per-node cap) or an edge already there: wait, unchanged.
            proposal_id := r.id; outcome := 'held'; edge_id := NULL; reason := 'gate: ' || SQLERRM;
            RETURN NEXT;
        END;
    END LOOP;
END;
$$;

COMMENT ON FUNCTION promote_proposals() IS
    'Promotion (#199): the only creator of inferred edges. accepted (or validated when '
    'inferred_requires_human = 0) -> edge with extractor proposal:<id> -> promoted.';

-- Counts for dg status: status and reason code only, never the evidence or a human's words.
CREATE FUNCTION proposal_reason_counts()
RETURNS TABLE (status text, reason_code text, n bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT q.status::text,
           CASE WHEN q.decided_by LIKE 'validator:%' THEN split_part(q.reason, ':', 1) END,
           count(*)
      FROM proposed_edge q
     GROUP BY 1, 2
     ORDER BY 1, 2;
$$;

-- ---------------------------------------------------------------------------
-- Automatic retraction
-- ---------------------------------------------------------------------------

-- 0025's guard, with one change: a promoted proposal may be rejected by a human, and its edge is
-- then retracted here, before the check that a proposal never leaves `promoted` with a live edge.
CREATE OR REPLACE FUNCTION proposed_edge_guard() RETURNS trigger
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
        WHEN 'promoted' THEN NEW.status IN ('retracted', 'rejected_by_human')  -- #199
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

    -- #199: a human rejecting a promoted proposal takes its edge out of the graph at once.
    IF OLD.status = 'promoted' AND NEW.status = 'rejected_by_human' THEN
        PERFORM retract_edge(OLD.promoted_edge_id, format('proposal %s rejected by a human', OLD.id));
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

-- A human rejection suppresses the whole pair: every other proposal for it that passed, or would
-- be checked, leaves the way to the graph now (promoted ones with their edge).
CREATE FUNCTION proposed_edge_rejection_spreads() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    r proposed_edge;
    v_reason text := format('suppressed: a human rejected this pair (proposal %s)', NEW.id);
BEGIN
    FOR r IN SELECT * FROM proposed_edge q
              WHERE q.id <> NEW.id
                AND LEAST(q.src_node_id, q.dst_node_id) = LEAST(NEW.src_node_id, NEW.dst_node_id)
                AND GREATEST(q.src_node_id, q.dst_node_id) = GREATEST(NEW.src_node_id, NEW.dst_node_id)
                AND q.status IN ('pending', 'validated', 'accepted', 'promoted')
              ORDER BY q.id FOR UPDATE LOOP
        IF r.status = 'pending' THEN
            UPDATE proposed_edge q SET status = 'rejected_by_validator', reason = v_reason,
                   decided_by = 'validator:' || proposal_validator_version()
             WHERE q.id = r.id;
        ELSE
            PERFORM proposal_retract(r, v_reason);
        END IF;
    END LOOP;
    RETURN NULL;
END;
$$;

CREATE TRIGGER proposed_edge_rejection_spreads
    AFTER UPDATE OF status ON proposed_edge
    FOR EACH ROW WHEN (NEW.status = 'rejected_by_human' AND OLD.status <> 'rejected_by_human')
    EXECUTE FUNCTION proposed_edge_rejection_spreads();

-- A quoted body changed (#180): every proposal quoting that node is stale, at once.
CREATE FUNCTION body_revision_stales_proposals() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    r proposed_edge;
    v_reason text := format('stale: body of node %s changed after the proposal (body_revision %s)',
                            NEW.node_id, NEW.id);
BEGIN
    FOR r IN SELECT * FROM proposed_edge q
              WHERE q.status IN ('pending', 'validated', 'accepted', 'promoted')
                AND NEW.node_id = ANY (proposal_quoted_nodes(q.evidence))
              ORDER BY q.id FOR UPDATE LOOP
        IF r.status = 'pending' THEN
            UPDATE proposed_edge q SET status = 'rejected_by_validator', reason = v_reason,
                   decided_by = 'validator:' || proposal_validator_version()
             WHERE q.id = r.id;
        ELSE
            PERFORM proposal_retract(r, v_reason);
        END IF;
    END LOOP;
    RETURN NULL;
END;
$$;

CREATE TRIGGER body_revision_stales_proposals
    AFTER INSERT ON body_revision
    FOR EACH ROW EXECUTE FUNCTION body_revision_stales_proposals();

-- The 0001 gate, with one change: ending or retracting an inferred edge is never refused. Before,
-- a later rise of inferred_edge_min_relevance would have blocked retracting an older edge.
CREATE OR REPLACE FUNCTION enforce_inferred_edge_gate() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_min_relevance numeric;
    v_max_per_node  numeric;
    v_endpoint      bigint;
    v_count         bigint;
BEGIN
    IF NEW.tag <> 'inferred' THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE' AND (NEW.retracted_at IS NOT NULL OR NEW.valid_to IS NOT NULL) THEN
        RETURN NEW;  -- #199: taking an edge out never widens the graph
    END IF;

    -- Decision nodes are exempt from the inferred path entirely (§5.1): the system
    -- must never assert a decision occurred on the strength of an inferred link.
    IF EXISTS (
        SELECT 1 FROM node
        WHERE id IN (NEW.src_node_id, NEW.dst_node_id)
          AND node_type = 'decision'
    ) THEN
        RAISE EXCEPTION
            'inferred edge may not touch a decision node (src=%, dst=%, type=%)',
            NEW.src_node_id, NEW.dst_node_id, NEW.edge_type
            USING ERRCODE = 'check_violation';
    END IF;

    v_min_relevance := graph_config_num('inferred_edge_min_relevance');

    IF NEW.relevance IS NULL THEN
        RAISE EXCEPTION 'inferred edge requires a relevance score'
            USING ERRCODE = 'check_violation';
    END IF;

    IF NEW.relevance < v_min_relevance THEN
        -- NB: plpgsql RAISE has no printf precision specifiers; % is a bare placeholder.
        RAISE EXCEPTION
            'inferred edge relevance % is below threshold %; no edge is created',
            NEW.relevance, v_min_relevance
            USING ERRCODE = 'check_violation';
    END IF;

    -- Per-node cap, counted over both directions on currently-valid inferred edges.
    v_max_per_node := graph_config_num('inferred_edge_max_per_node');

    FOREACH v_endpoint IN ARRAY ARRAY[NEW.src_node_id, NEW.dst_node_id] LOOP
        SELECT count(*) INTO v_count
        FROM edge e
        WHERE e.tag = 'inferred'
          AND e.valid_to IS NULL AND e.retracted_at IS NULL
          AND e.id IS DISTINCT FROM NEW.id
          AND (e.src_node_id = v_endpoint OR e.dst_node_id = v_endpoint);

        IF v_count >= v_max_per_node THEN
            RAISE EXCEPTION
                'node % already holds % inferred edges (cap %); no edge is created',
                v_endpoint, v_count, v_max_per_node
                USING ERRCODE = 'check_violation';
        END IF;
    END LOOP;

    RETURN NEW;
END;
$$;

-- ---------------------------------------------------------------------------
-- Privileges. roles.grant_existing() re-asserts the same.
-- ---------------------------------------------------------------------------

REVOKE EXECUTE ON FUNCTION validate_proposals() FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION promote_proposals() FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dg_app') THEN
        GRANT EXECUTE ON FUNCTION validate_proposals() TO dg_app;
        GRANT EXECUTE ON FUNCTION promote_proposals() TO dg_app;
    END IF;
END;
$$;

COMMIT;
