"""The quarantine for proposed relationships (issue #195, ADR 0001 as accepted 2026-12-12).

Every generator -- deterministic rules, embeddings, an LLM judge -- writes here and nowhere
else. A proposal is a claim *about* the record, not part of it, so nothing that answers a
question reads this table: no traversal (`reasoning`, `path_query`, `line_query`), no report,
no MCP tool and not `dg ask`. `tests/test_quarantine.py` greps every module for the table's name
and allows only this one and the plumbing that has to know every table (migrations, roles,
snapshots).

A proposal becomes an `inferred` edge only through the validator (#199, not built yet), and the
database, not this module, decides whether it may:

- an inferred edge must name a proposal for the same pair and type, in status `accepted`
  (or `validated` when `graph_config.inferred_requires_human` = 0; default 1);
- only the schema owner or a superuser may set `validated`, `rejected_by_validator` or
  `promoted`, or create an inferred edge -- with the #172 roles, never `dg_app` directly;
- a pair a human rejected is refused for every generator, in both directions;
- what was proposed never changes; only the status moves, along fixed transitions.

See migration 0025 for the triggers. This module only writes pending proposals and counts them.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

import psycopg

log = logging.getLogger(__name__)

TABLE = "proposed_edge"
STATUSES = ("pending", "validated", "rejected_by_validator", "accepted",
            "rejected_by_human", "promoted", "retracted")
GENERATOR_KINDS = ("rule", "embedding", "llm")


@dataclass(frozen=True)
class Proposal:
    """One generator's claim that two artifacts are related.

    `generator` is `rule:<name>`, `embedding:<model>` or `llm:<model>`. `score` is the
    generator's own number and is never compared across generators. `evidence` holds the
    verbatim spans from each artifact, with their offsets, plus any rule features; the
    validator, not this module, checks that the quotes are really there.
    """

    src_node_id: int
    dst_node_id: int
    edge_type: str
    generator: str
    generator_version: str
    evidence: dict[str, Any]
    score: float | None = None


@dataclass
class WriteOutcome:
    inserted: int = 0
    duplicate: int = 0   # this generator already proposed this pair and type
    suppressed: int = 0  # a human rejected the pair; no generator may propose it again
    ids: list[int] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.inserted + self.duplicate + self.suppressed


def write(conn: psycopg.Connection, proposals: list[Proposal]) -> WriteOutcome:
    """Insert each proposal as `pending`. Duplicates and suppressed pairs are counted, not raised.

    Each insert runs in a SAVEPOINT, so a refusal costs one proposal, not the caller's
    transaction. The caller commits.
    """
    outcome = WriteOutcome()
    for p in proposals:
        kind = p.generator.split(":", 1)[0]
        if kind not in GENERATOR_KINDS:
            raise ValueError(f"generator {p.generator!r} must start with one of {GENERATOR_KINDS}")
        try:
            with conn.transaction():
                row = conn.execute(
                    """
                    INSERT INTO proposed_edge (src_node_id, dst_node_id, edge_type, generator,
                                               generator_version, score, evidence)
                    VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT (src_node_id, dst_node_id, edge_type, generator) DO NOTHING
                    RETURNING id
                    """,
                    (p.src_node_id, p.dst_node_id, p.edge_type, p.generator,
                     p.generator_version, p.score, json.dumps(p.evidence, sort_keys=True)),
                ).fetchone()
        except psycopg.errors.CheckViolation as exc:
            if "is suppressed" not in str(exc):
                raise
            outcome.suppressed += 1
            log.debug("proposal refused: %s", str(exc).strip())
            continue
        if row is None:
            outcome.duplicate += 1
        else:
            outcome.inserted += 1
            outcome.ids.append(row["id"] if isinstance(row, dict) else row[0])
    if outcome.total:
        log.info("proposals: %s quarantined, %s already proposed, %s suppressed by a human rejection",
                 outcome.inserted, outcome.duplicate, outcome.suppressed)
    return outcome


def counts(conn: psycopg.Connection) -> list[dict] | None:
    """Rows of {generator, status, n}, for `dg status`. None when the table doesn't exist yet.

    Reads only `generator` and `status`, which is all `dg_reader` may see of the table.
    """
    if conn.execute("SELECT to_regclass('public.proposed_edge') AS t").fetchone()["t"] is None:
        return None
    return conn.execute(
        "SELECT generator, status::text AS status, count(*) AS n FROM proposed_edge "
        "GROUP BY 1, 2 ORDER BY 1, array_position(%s::text[], status::text)",
        (list(STATUSES),),
    ).fetchall()


def status_lines(rows: list[dict]) -> list[str]:
    """Plain lines for `dg status`: one per generator, its counts in the fixed status order."""
    if not rows:
        return ["  none: no generator has written a proposal"]
    by_gen: dict[str, dict[str, int]] = {}
    for r in rows:
        by_gen.setdefault(r["generator"], {})[r["status"]] = r["n"]
    width = max(len(g) for g in by_gen)
    lines = []
    for gen, per in by_gen.items():
        parts = ", ".join(f"{per[s]:,} {s}" for s in STATUSES if s in per)
        lines.append(f"  {gen:<{width}}  {parts}")
    return lines
