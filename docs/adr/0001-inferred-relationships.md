# 0001 — Inferred relationships: whether and how to build the proposer

**Status:** Accepted — 2026-12-12, by the project owner

## Facts

- `inference.propose()` returns `[]` unconditionally (`src/decision_graph/inference.py:55`).
  No model is called. `run.py:115` calls it on every ingestion.
- Everything *around* the proposer is built and enforced in the database, not in calling
  code: relevance ≥ 0.75, at most 4 inferred edges per node, and no inferred edge may touch a
  Decision (`edge_inferred_gate`, migration 0001).
- The traversal fallback (explicit pass, then inferred pass only if the first is
  disconnected) is implemented and tested against a seeded fixture
  (`tests/test_traversal_fallback.py`), because the real graph holds no inferred edges.
- The §9 run entered the fallback 6 times and found nothing each time. That is a
  consequence of the stub, not a property of flask. README and PRD §9 present it without
  saying so; only `eval/RESULTS.md:126` does.
- The recall audit (`eval/RECALL_AUDIT.md`) classified every non-Decision thread and found
  each rejection traceable to evidence the graph does not contain (no issue, nothing merged,
  singleton). It did **not** test whether a human would find a link the extractors missed.
- The 0.75 threshold and the cap of 4 were chosen, not measured.

## Hypotheses (unmeasured)

- H1. Some real "why" questions are unanswerable only because the motivating link is
  written in prose ("as discussed in the redirect thread") rather than as `#N`.
- H2. A proposer would mostly bridge gaps that a human does not consider real links,
  lowering trust more than it raises coverage.
- H3. A deterministic proposer (shared rare terms, same files touched, same author within
  days) recovers most of what an LLM would, at no cost and reproducibly.

None of these has any evidence for or against it in this repository.

## Options

| | Option | Cost | Risk |
|---|---|---|---|
| A | Keep the stub; disclose it plainly; remove "inferred" from user-facing claims until built | none | the third tier is permanently theoretical |
| B | Build an LLM proposer now, behind the existing gate | model cost per ingestion; prompt-injection surface from repository text; non-reproducible runs | builds the PRD's named failure mode ("inferred edges treated as fact") on unmeasured need |
| C | Build a **deterministic** proposer first (lexical + structural signals), evaluate it, add an LLM scorer only where it beats C | moderate; reproducible; no external service | may find little — which is itself the answer |
| D | **Gate the decision on evidence**: run the human-labelled recall audit first; build C only if it finds explicit-extraction misses; consider B only if C's measured precision is too low | delays the feature | none beyond delay |

## Recommendation

**D, then C if the evidence supports it.** The project's premise is that an assertion
needs evidence; the same applies to building a feature whose value nobody has measured.
The recall audit (issue: random-sample recall with human labels) produces exactly the
data needed: every sampled thread a human links but the graph does not is a training and
evaluation case for a proposer, and if there are none, the proposer is not needed on these
repositories.

If built, the proposer must:

1. Consider only pairs with **no** explicit path between them (`inference.py`'s own
   docstring contract).
2. Treat repository text as untrusted data if a model ever sees it (see the prompt-boundary
   issue).
3. Ship with a labelled precision figure and a threshold chosen from it — not 0.75 by
   default.

## Evidence that would change this

- The recall audit finds ≥ N human-confirmed links that are missing only because they are
  written in prose (owner to set N; a handful across two repositories would justify C).
- A user request where the explicit-only refusal was the wrong outcome.

## Consequences

- Short term, documentation must stop implying the fallback was exercised on real data.
- The inferred tier stays valid as a contract (tested on fixtures) but unclaimed as a
  capability.
- An LLM is not added to ingestion, which keeps ingestion offline-reproducible.

## Decision

**Accepted, 2026-12-12, by the project owner: build the proposer now, as a hybrid, behind a
quarantine.** This departs from the recommendation (D: measure before building): the owner
judges semantic relationship discovery one of the largest gaps and wants it built, with the
measurement done alongside rather than first. What is kept from the recommendation is every
safeguard on what may reach the trusted graph.

1. **Generators**: deterministic rules first (option C: rare terms, error signatures, shared
   files, identifier mentions); local embeddings as a second candidate source; a small LLM as
   a *judge* of candidates only (option B, limited), never searching the corpus itself.
2. **Quarantine**: every generator writes only to a `proposed_edge` table that no traversal,
   report, MCP tool or `dg ask` reads. The owner's rule, enforced in the database: *an LLM
   never directly inserts an unverified relationship into the trusted graph.*
3. **Validation**: one deterministic, versioned validator is the only path to an `inferred`
   edge: no explicit path already, verbatim quotes from both artifacts, agreement of at least
   two independent generators, per-generator thresholds chosen from labelled precision
   (replacing the unmeasured 0.75 once labels exist), the per-node cap, and never a Decision.
4. **Human feedback**: by default a validated proposal still needs a reviewer to accept it;
   a rejection suppresses the pair for every generator; promoted edges stay retractable
   (ADR 0009).
5. **Measurement**: each generator's precision and the prose-link recall are measured on a
   labelled set on two repositories before any generator is enabled by default. The LLM judge
   is off unless configured, and its cost is printed before large runs.

Ingestion stays offline-reproducible: proposing is a separate command, not part of `dg ingest`.

## Design of the quarantine (issue #195) — text drafted for the owner's approval

Built in migration 0025 and `src/decision_graph/proposals.py`. Not yet built: any generator
(`inference.propose()` still returns nothing), the validator (#199) and a review command.

- **`proposed_edge`**: pair, edge type, `generator` (`rule:` / `embedding:` / `llm:` + name),
  `generator_version`, a generator-native `score` (never compared across generators),
  `evidence` (a JSON object: verbatim spans with offsets, plus rule features), `status`,
  `decided_by`, `decided_at` (database clock), `reason`, `promoted_edge_id`. One row per
  (src, dst, type, generator).
- **Statuses and who may set them.** Created `pending`; what was proposed never changes
  afterwards. Transitions: pending → validated | rejected_by_validator | rejected_by_human |
  retracted; rejected_by_validator → validated | rejected_by_human | retracted; validated →
  accepted | promoted | rejected_by_human | retracted; accepted → promoted | rejected_by_human |
  retracted; promoted → retracted (only after its edge is retracted or ended).
  `rejected_by_human` and `retracted` are final. `validated`, `rejected_by_validator`,
  `promoted`, and creating an inferred edge, are allowed only to the schema owner or a
  superuser: with the #172 roles, `dg_app` can propose, accept and reject but not validate or
  promote; the validator will be a SECURITY DEFINER function owned by `dg_owner`. Without the
  roles every command runs as the superuser and this check separates nothing.
- **An inferred edge names its proposal** (`edge.proposed_edge_id`, required iff
  `tag = 'inferred'`, one edge per proposal), for the same pair and type, in status `accepted`
  — or `validated` when `graph_config.inferred_requires_human` = 0 (default 1). The 0001 gate
  (relevance, per-node cap, no Decision) still applies on top.
- **Suppression**: once a human rejects a pair, no generator may propose it again, in either
  direction and for any edge type. `dg_app` may not DELETE a proposal, so a rejection can't be
  erased to lift it.
- **Nobody answering a question reads it**: a test fails if any module other than the writer,
  migrations, roles and snapshots names the table. `dg_reader` (query, ask, MCP, report) may read
  only `id`, `generator` and `status` — enough for `dg status` to count by generator and status.
- **Snapshots** carry the table like any other. A reader-role export works while the table is
  empty and is refused once it isn't, rather than writing a snapshot without the evidence.

## Design of the validator (issue #199) — text drafted for the owner's approval

Built in migration 0028 and `src/decision_graph/validator.py` (`dg links validate | promote`).

- **Where the rules live**: SQL in the database, version `proposal_validator_version()` (now
  `1`), recorded on every decision as `decided_by = validator:<version>`. `validate_proposals()`
  and `promote_proposals()` are SECURITY DEFINER functions owned by the schema owner; `dg_app`
  may EXECUTE them and nothing else that validates. No model, no network.
- **Rules and reason codes**, first failure wins: `suppressed`, `not_decision`, `stale` (a
  `body_revision` of a quoted node after the proposal), `quotes_verbatim` (each span's
  `node_id`/`field`/`start`/`end` gives exactly its `text` in the stored title or body, the
  node is an end of the pair or a comment on one, and both ends are quoted), `threshold`,
  `no_explicit_path` (explicit current edges of the Why + Impact walk types, ≤
  `validator_max_depth` = 3 hops, either direction), `agreement`, `cap`.
- **Thresholds are measured or absent**: `validator_threshold:<generator>` in `graph_config`,
  whose note must name `labels=<set>` and a date. Absent means rejected. The score must be in
  [0, 1]; it becomes the edge's relevance, and the 0001 gate (≥ 0.75, cap 4, no Decision) still
  applies at promotion.
- **Agreement**: `validator_min_generators` (2) distinct generator *kinds* (rule, embedding,
  llm) — two rules count as one, unless `validator_agreement_by_kind` = 0.
  `validator_solo:<generator>` = 1 lets one generator stand alone once its precision is measured.
- **Cap**: pairs are ranked by number of supporting generators, then oldest proposal; a pair is
  cut when an end already holds `inferred_edge_max_per_node` validated/accepted/promoted pairs.
- **Promotion**: one edge per (unordered pair, type), from the lowest-id accepted proposal (or
  validated, when `inferred_requires_human` = 0), extractor `proposal:<id>`. Every rule is
  checked again first; a failure retracts the proposal.
- **Automatic retraction** (ADR 0009 `retract_edge`): a human rejecting any proposal of the pair
  (a promoted proposal may now move to `rejected_by_human`), or a new `body_revision` for a
  quoted node, retracts the promoted edge and its supporters at once; `dg links validate` also
  retracts what no longer quotes verbatim (a changed title). Retracting or ending an inferred
  edge is no longer subject to the 0001 gate's relevance and cap checks.
- **Not built**: showing an edge's generators and quotes in answers (the answering modules may
  not read the quarantine; a reader-visible copy of the support is still to be designed), and a
  review command (accept / reject).
