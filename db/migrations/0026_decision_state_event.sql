-- 0026: a landed Decision's lifecycle, as append-only state events (issue #205, ADR 0003).
--
-- ADR 0003 (accepted 2026-12-12): a landed Decision carries an append-only list of state events,
-- each with who, when, the rule that fired and the evidence. Only explicit signals set a state; a
-- state with no evidence is shown as "not evidenced", never guessed. These are states of a
-- Decision that LANDED, so "Decision => landed" stays true.
--
-- Computed by a deterministic pass (lifecycle.refresh) after synthesis. Re-runnable: a row the
-- record no longer supports is RETRACTED (retracted_at, retraction_reason), never deleted or
-- rewritten, the same contract as edges under ADR 0009. The only UPDATE allowed is setting
-- retracted_at once. A row disappears only with its Decision node (a withdrawn Decision is
-- recorded in decision_withdrawal) or its evidence node.
--
-- decision_lifecycle_check says the pass ran for a Decision, so "no events" can be told apart
-- from "never computed", and whether the revert rule could be checked (it needs the clone).

BEGIN;

CREATE TABLE decision_state_event (
    id                bigserial   PRIMARY KEY,
    decision_node_id  bigint      NOT NULL REFERENCES decision(node_id) ON DELETE CASCADE,
    state             text        NOT NULL CHECK (state IN ('proposed', 'accepted', 'implemented',
                                                            'superseded', 'deprecated', 'reversed')),
    at                timestamptz NOT NULL,
    -- Who: a GitHub login. Required: an event without an actor is not recorded (refused).
    actor_login       text        NOT NULL CHECK (btrim(actor_login) <> ''),
    -- The actor's standing as the rule read it (an author_association, or trace.CLOSER_RULE's
    -- member_or_above / unknown). NULL only where the rule reads none.
    actor_standing    text,
    rule              text        NOT NULL CHECK (btrim(rule) <> ''),
    evidence_node_id  bigint      NOT NULL REFERENCES node(id) ON DELETE CASCADE,
    -- The exact text the rule matched, when it matched text (repository-authored, untrusted).
    evidence_quote    text,
    recorded_at       timestamptz NOT NULL DEFAULT now(),
    retracted_at      timestamptz,
    retraction_reason text,
    CHECK ((retracted_at IS NULL) = (retraction_reason IS NULL)),
    CHECK (retracted_at IS NULL OR retracted_at >= recorded_at)
);

-- One current row per (decision, state, rule, evidence): a re-run adds nothing it already holds.
CREATE UNIQUE INDEX decision_state_event_current_uq
    ON decision_state_event (decision_node_id, state, rule, evidence_node_id)
    WHERE retracted_at IS NULL;
CREATE INDEX decision_state_event_decision_idx ON decision_state_event (decision_node_id, at);

CREATE OR REPLACE FUNCTION decision_state_event_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.retracted_at IS NOT NULL THEN
        RAISE EXCEPTION 'decision_state_event % is retracted; it cannot change again', OLD.id;
    END IF;
    IF NEW.retracted_at IS NULL
       OR (NEW.decision_node_id, NEW.state, NEW.at, NEW.actor_login, NEW.actor_standing, NEW.rule,
           NEW.evidence_node_id, NEW.evidence_quote, NEW.recorded_at)
          IS DISTINCT FROM
          (OLD.decision_node_id, OLD.state, OLD.at, OLD.actor_login, OLD.actor_standing, OLD.rule,
           OLD.evidence_node_id, OLD.evidence_quote, OLD.recorded_at) THEN
        RAISE EXCEPTION 'decision_state_event is append-only: the only change allowed is retracting a row';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER decision_state_event_append_only
    BEFORE UPDATE ON decision_state_event
    FOR EACH ROW EXECUTE FUNCTION decision_state_event_append_only();

CREATE TABLE decision_lifecycle_check (
    decision_node_id bigint      PRIMARY KEY REFERENCES decision(node_id) ON DELETE CASCADE,
    checked_at       timestamptz NOT NULL DEFAULT now(),
    -- False when TraceMind had no readable clone, so whether a revert landed couldn't be checked.
    reverts_checked  boolean     NOT NULL,
    reverts_detail   text
);

COMMENT ON TABLE decision_state_event IS
    'A landed Decision''s lifecycle (#205, ADR 0003): one row per explicit signal, with who, when, '
    'the rule and the evidence. Append-only; a row the record stops supporting is retracted, not deleted.';
COMMENT ON TABLE decision_lifecycle_check IS
    'When the lifecycle pass last ran for a Decision, and whether the revert rule could be checked.';

COMMIT;
