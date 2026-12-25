"""References to another repository: resolved edges and honest stubs (issue #202, ADR 0007).

A body in one ingested repository can name an artifact in another: `pallets/werkzeug#2812`, a
github.com URL, `owner/repo@sha`. `refs.cross_repo_refs` reads them. This module decides what
each one points at, and nothing here guesses:

- **The target repository is ingested in this database and holds that artifact**: an explicit
  `references` edge to the real node, extractor `cross_repo_ref` (or
  `cross_repo_closing_keyword` when a closing keyword wrote it).
- **Otherwise**: the same edge to a stub `external_ref` node (migration 0027) that stores only
  the coordinates the text wrote. No title, no body, nothing fetched, ever. An answer can then
  say "pallets/werkzeug#2812 (not ingested)" instead of dropping it or inventing it.

Cross-repository edges are walked for Impact and listed beside a Why answer as "related
elsewhere"; a Why walk never crosses one (reasoning.py), and they never union threads or count
for a Decision: they are `references`, which no rubric, synthesis or corroboration rule reads.

When the target repository is ingested later, `resolve_stubs` links the real artifact and
retracts the stub edge with a reason (ADR 0009: never a DELETE).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import psycopg

from . import db
from .refs import CROSS_REPO_EXTRACTORS, CrossRef

log = logging.getLogger(__name__)

STUB_TYPE = "external_ref"


def available(conn: psycopg.Connection) -> bool:
    """Whether migration 0027's node type exists. An ingest or a webhook can run against a
    database not yet migrated, and must keep writing everything else."""
    return bool(conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid "
        "WHERE t.typname = 'node_type' AND e.enumlabel = %s) AS ok", (STUB_TYPE,)
    ).fetchone()["ok"])


def repository_id(conn: psycopg.Connection, slug: str) -> int | None:
    row = conn.execute(
        "SELECT id FROM node WHERE node_type = 'repository' AND lower(external_id) = %s "
        "ORDER BY id LIMIT 1",
        (slug.casefold(),),
    ).fetchone()
    return row["id"] if row else None


def resolve(conn: psycopg.Connection, xref: CrossRef) -> int | None:
    """The ingested artifact `xref` names, or None.

    None when the repository is not ingested, when the artifact is outside its window, and for
    an abbreviated sha that matches no commit or more than one: an ambiguous prefix is not a
    reference to any one of them.
    """
    repo = repository_id(conn, xref.slug)
    if repo is None:
        return None
    if xref.kind == "number":
        row = conn.execute(
            "SELECT id FROM node WHERE repo_node_id = %s AND external_id = %s "
            "AND node_type IN ('issue', 'pull_request') ORDER BY node_type LIMIT 1",
            (repo, xref.ident),
        ).fetchone()
        return row["id"] if row else None
    rows = conn.execute(
        "SELECT id FROM node WHERE repo_node_id = %s AND node_type = 'commit' "
        "AND external_id LIKE %s LIMIT 2",
        (repo, xref.ident + "%"),
    ).fetchall()
    return rows[0]["id"] if len(rows) == 1 else None


def existing_stub(conn: psycopg.Connection, xref: CrossRef) -> int | None:
    row = conn.execute(
        "SELECT id FROM node WHERE node_type::text = %s AND repo_node_id IS NULL "
        "AND external_id = %s",
        (STUB_TYPE, xref.key),
    ).fetchone()
    return row["id"] if row else None


def stub(conn: psycopg.Connection, xref: CrossRef) -> int:
    """The stub node for `xref`, created if absent. Coordinates only (ADR 0007)."""
    return db.upsert_node(
        conn,
        node_type=STUB_TYPE,
        external_id=xref.key,
        url=xref.url,
        raw={**xref.coordinates(), "stub": True},
    )


def target(conn: psycopg.Connection, xref: CrossRef, *, create: bool) -> int | None:
    """The real artifact if ingested, else the stub (created only when `create`)."""
    found = resolve(conn, xref)
    if found is not None:
        return found
    return stub(conn, xref) if create else existing_stub(conn, xref)


def resolve_stubs(conn: psycopg.Connection) -> int:
    """Re-point stub edges whose target has since been ingested. Returns how many.

    Database-wide, because the referring repository and the referenced one are different
    repositories: ingesting B is what resolves A's stubs. The real edge keeps the stub edge's
    extractor, source_ref and observed_at; the stub edge is retracted with a reason naming the
    new edge, so `--as-recorded` before now still shows what the graph held then.
    """
    if not available(conn):
        return 0
    rows = conn.execute(
        """
        SELECT e.id, e.src_node_id, e.edge_type::text AS edge_type, e.extractor, e.source_ref,
               e.observed_at, n.external_id AS key
          FROM edge e JOIN node n ON n.id = e.dst_node_id
         WHERE n.node_type::text = %s
           AND e.extractor = ANY(%s)
           AND e.valid_to IS NULL AND e.retracted_at IS NULL
         ORDER BY e.id
        """,
        (STUB_TYPE, list(CROSS_REPO_EXTRACTORS)),
    ).fetchall()
    resolved = 0
    for row in rows:
        xref = CrossRef.from_key(row["key"])
        real = resolve(conn, xref) if xref else None
        if real is None:
            continue
        edge_id, _ = db.upsert_explicit_edge(
            conn, src=row["src_node_id"], dst=real, edge_type=row["edge_type"],
            extractor=row["extractor"], source_ref=row["source_ref"],
            observed_at=row["observed_at"],
        )
        if edge_id is None:
            continue
        conn.execute(
            "SELECT retract_edge(%s, %s)",
            (row["id"], f"target {row['key']} is now ingested; replaced by edge {edge_id}"),
        )
        resolved += 1
    if resolved:
        log.info("cross-repository stubs resolved: %s", resolved)
    return resolved


@dataclass(frozen=True)
class TargetCount:
    """Current cross-repository edges into one target repository."""

    repository: str
    ingested: bool
    edges: int
    to_stubs: int
    stubs: int
    from_repositories: int


def by_target(conn: psycopg.Connection) -> list[TargetCount]:
    """Cross-repository edges grouped by the repository they point into, most-referenced first.

    `to_stubs` counts edges whose target is a stub (not ingested, or outside the ingested
    window); `stubs` counts distinct stub artifacts. Reads only current edges.
    """
    if not available(conn):
        return []
    rows = conn.execute(
        """
        WITH x AS (
            SELECT e.id, s.repo_node_id AS from_repo, d.id AS dst,
                   d.node_type::text = %(stub)s AS is_stub,
                   CASE WHEN d.node_type::text = %(stub)s
                        THEN lower((d.raw->>'owner') || '/' || (d.raw->>'repo'))
                        ELSE lower(r.external_id) END AS target_repo
              FROM edge e
              JOIN node s ON s.id = e.src_node_id
              JOIN node d ON d.id = e.dst_node_id
              LEFT JOIN node r ON r.id = d.repo_node_id
             WHERE e.extractor = ANY(%(extractors)s)
               AND e.valid_to IS NULL AND e.retracted_at IS NULL
        )
        SELECT x.target_repo,
               EXISTS (SELECT 1 FROM node r WHERE r.node_type = 'repository'
                        AND lower(r.external_id) = x.target_repo) AS ingested,
               count(*) AS edges,
               count(*) FILTER (WHERE is_stub) AS to_stubs,
               count(DISTINCT dst) FILTER (WHERE is_stub) AS stubs,
               count(DISTINCT from_repo) AS from_repositories
          FROM x
         GROUP BY x.target_repo
         ORDER BY count(*) DESC, x.target_repo
        """,
        {"stub": STUB_TYPE, "extractors": list(CROSS_REPO_EXTRACTORS)},
    ).fetchall()
    return [
        TargetCount(r["target_repo"], r["ingested"], r["edges"], r["to_stubs"], r["stubs"],
                    r["from_repositories"])
        for r in rows
    ]


def status_lines(rows: list[TargetCount], *, limit: int = 10) -> list[str]:
    """Plain lines for `dg status`. Fixed sentences; the slugs are the only repository text."""
    out = []
    for t in rows[:limit]:
        where = "ingested here" if t.ingested else "not ingested"
        line = f"  {t.repository}  {t.edges} edge(s), {where}"
        if t.to_stubs:
            line += f"; {t.to_stubs} to {t.stubs} stub(s)"
        out.append(line)
    if len(rows) > limit:
        out.append(f"  + {len(rows) - limit} more target repositories")
    return out
