"""Relationship proposal -- STUBBED, and since #195 it can only reach the quarantine.

`propose()` returns nothing: ingestion runs no rule, embedding or model. The deterministic rules
(#196) are their own command, `dg links propose --generator rules` (`link_rules.py`), run after
ingestion and writing to the same quarantine through `proposals.write()`. What is built here is everything
around it, because that is the part that carries risk. An ungated inference path is the failure
mode the PRD calls out by name -- inferred edges treated as fact.

ADR 0001 (accepted 2026-12-12) puts every generator behind a quarantine: `persist()` writes
proposals to the table in `proposals.py`, never to `edge`. Nothing that answers a question reads
that table. A proposal becomes an `inferred` edge only through the validator (#199), and the
database refuses the edge unless the proposal is accepted (or validated, if the owner turns off
`graph_config.inferred_requires_human`). The older bounds still hold on the edge itself, in the
`edge_inferred_gate` trigger (migration 0001):

1. Relevance threshold (graph_config.inferred_edge_min_relevance, v1 0.75)
2. Per-node cap (graph_config.inferred_edge_max_per_node, v1 4)
3. Decision nodes may never be touched by an inferred edge

None of these lives only in Python, so a future caller that forgets to check cannot widen the
blast radius.
"""

from __future__ import annotations

import logging

import psycopg

from .proposals import Proposal, WriteOutcome, write

log = logging.getLogger(__name__)

__all__ = ["Proposal", "WriteOutcome", "propose", "persist"]


def propose(conn: psycopg.Connection, repo_node_id: int) -> list[Proposal]:
    """STUB (Phase 1): always returns no proposals.

    Intended contract when implemented: consider only pairs of entities that are
    plausibly related but have NO explicit path between them -- per §5.1, inference
    exists to bridge a gap, not to add a second opinion where the graph already has
    an answer. Candidate generation must therefore run *after* explicit extraction
    and must exclude already-connected pairs.
    """
    log.debug("inference proposal path is stubbed in Phase 1; no edges proposed")
    return []


def persist(conn: psycopg.Connection, proposals: list[Proposal]) -> WriteOutcome:
    """Quarantine each proposal (status pending). Never writes an edge."""
    return write(conn, proposals)
