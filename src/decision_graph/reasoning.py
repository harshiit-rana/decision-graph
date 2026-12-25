"""Engine 2 — Graph Reasoning (PRD v3.1 §5.3).

ONE traversal implementation, exposed through two directional modes. Only the starting
node and the edge set differ; `_walk` is shared. That sharing is a requirement rather
than an optimisation — two separate traversals would drift, and §5.3's fallback rule
would then have to be correct twice.

The fallback order is the delicate part, so it is written as an explicit algorithm here
rather than left as a principle for callers to honour:

  1. Walk using `explicit` edges only. Because of the tag/tier invariant in migration
     0001, `tag = 'explicit'` is exactly the "explicit and corroborated" set §5.3 names
     — `corroborated` is an upgraded explicit edge, never an upgraded inferred one.
  2. Only if that leaves the start node disconnected from any plausible answer does the
     walk re-run with `inferred` edges admitted.
  3. If an explicit path exists, inferred edges are excluded from the answer ENTIRELY.

Clause 3 is the one that is easy to get wrong invisibly. A single-pass traversal that
merely admits inferred edges produces answers that look fine and quietly blend tiers.
The two-pass structure below makes the blend impossible: the second pass runs only when
the first returned nothing, so no answer can ever contain both.

A path's tier is the WEAKEST tier along it. A chain is only as strong as its weakest
link, so a route that traverses one inferred edge is an inferred answer no matter how
many explicit edges surround it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Sequence

import psycopg

from .refs import CROSS_REPO_EXTRACTORS

log = logging.getLogger(__name__)

DEFAULT_MAX_DEPTH = 3  # §5.1: v1 traversals are shallow (2-3 hops)

TIER_ORDER = {"explicit": 0, "corroborated": 1, "inferred": 2}


class Mode(Enum):
    """Which question is being asked. Determines the edge set, not the algorithm."""

    WHY = "why"
    IMPACT = "impact"


# §5.3 backward: motivation -> discussion -> decision -> implementation -> follow-ups.
# implemented_by is included because the PRD's own description of the causal chain ends
# at implementation, even though the prose list omits it. implements is the same argument
# one hop further down the chain (issue #14): synthesis picks exactly one implementer per
# thread via DISTINCT ON, so a thread's other commits -- the vast majority of commit nodes,
# 213 vs 20 implemented_by edges on flask -- are never the target of implemented_by and
# were dead ends for Why without it. commit <- implements <- PR <- implemented_by <-
# decision is the chain that answers "why" for one of those commits; without this edge
# backward traversal had nothing to walk from most commits at all.
WHY_EDGES: tuple[str, ...] = (
    "motivated_by",
    "implemented_by",
    "implements",
    "discussed_in",
    "references",
    "supersedes",
    "superseded_by",
)

# §5.3 forward: what is affected. Traversed in both orientations so one edge set answers
# "what does this depend on" and "what would reverting this affect".
IMPACT_EDGES: tuple[str, ...] = (
    "depends_on",
    "implements",
    "closes",
    "deployed_by",
    "implemented_by",
)

MODE_EDGES = {Mode.WHY: WHY_EDGES, Mode.IMPACT: IMPACT_EDGES}

# References to another repository (#202) are `references` edges carrying one of these
# extractors. Impact walks them whatever the mode's edge set says (what one repository affects
# in another is the question multi-repository use asks). A Why walk never crosses them: a
# reason in repository B is not why an artifact in repository A exists, and threads and
# Decisions stay within one repository (migration 0011). They are listed beside a Why answer
# instead, as `related_elsewhere`.
#
# Expressed as an extra clause beside the tag filter, with `references` added to Impact's types
# for that walk only, so `_WALK_SQL` keeps its shape (tests format it directly).
_CROSS_CLAUSE = {
    Mode.WHY: "AND NOT (e.extractor = ANY(%(cross)s::text[]))",
    Mode.IMPACT: "AND (e.edge_type <> 'references' OR e.extractor = ANY(%(cross)s::text[]))",
}


@dataclass(frozen=True)
class Step:
    edge_id: int
    edge_type: str
    tag: str
    evidence_tier: str
    from_node_id: int
    to_node_id: int
    extractor: str
    source_ref: str | None


@dataclass(frozen=True)
class NodeRef:
    """What a path knows about one node it passed through.

    `external_id` and `url` are carried because every renderer needs them and none had
    them: a trace printed `issue:620` while the graph held `#5895` and the issue's URL
    (issue #69). They are read in the same query as the title, so this costs nothing.
    """

    node_type: str | None = None
    title: str | None = None
    external_id: str | None = None
    url: str | None = None
    # The conversation cluster this node belongs to (nodes.thread_key). Carried so a path can say
    # where it LEFT the start artifact's own thread (issue #129).
    thread_key: str | None = None
    # Which repository the node belongs to (#202): its repo_node_id, and that repository's
    # "owner/name". For an `external_ref` stub, repository is the slug it names and
    # repo_node_id is None.
    repo_node_id: int | None = None
    repository: str | None = None


@dataclass(frozen=True)
class ThreadCrossing:
    """Where a path leaves the start artifact's own thread, and what it crossed."""

    step_index: int
    from_node_id: int
    to_node_id: int
    edge_type: str
    from_thread: str
    to_thread: str


@dataclass
class Path:
    """One route from the start node to a reached node, with its evidence trail."""

    node_ids: list[int]
    steps: list[Step]
    nodes: dict[int, NodeRef] = field(default_factory=dict)

    # `titles` and `types` were two parallel dicts, and adding external_id and url would
    # have made four. They stay as views over `nodes` rather than being deleted, because
    # every caller reads them by `.get()` and a rename would touch three renderers and the
    # evaluation runner to no benefit.
    @property
    def titles(self) -> dict[int, str | None]:
        return {nid: n.title for nid, n in self.nodes.items()}

    @property
    def types(self) -> dict[int, str | None]:
        return {nid: n.node_type for nid, n in self.nodes.items()}

    def ref(self, node_id: int) -> NodeRef:
        return self.nodes.get(node_id, NodeRef())

    @property
    def target_id(self) -> int:
        return self.node_ids[-1]

    @property
    def thread_crossing(self) -> ThreadCrossing | None:
        """The first step that moves between two different known threads, or None.

        A Why-walk answers "why does THIS artifact exist" with a Decision, and a Decision belongs
        to one thread. When the path reaches it by crossing into a different thread (typically
        across a `references` edge: a bare `#N` mention), the Decision is real and the tier is
        honest, but it is the answer to a different question: the mentioned artifact's, not the
        start's. Nodes with no thread (people, releases) are skipped, not treated as a break
        (issue #129).
        """
        known = [
            (i, nid, self.ref(nid).thread_key)
            for i, nid in enumerate(self.node_ids)
            if self.ref(nid).thread_key
        ]
        for (i, a, ta), (j, b, tb) in zip(known, known[1:]):
            if ta != tb:
                step = self.steps[j - 1]
                return ThreadCrossing(j - 1, a, b, step.edge_type, ta, tb)
        return None

    @property
    def depth(self) -> int:
        return len(self.steps)

    @property
    def tier(self) -> str:
        """Weakest tier along the path. A chain is as strong as its weakest link."""
        if not self.steps:
            return "explicit"
        return max((s.evidence_tier for s in self.steps), key=lambda t: TIER_ORDER[t])


@dataclass(frozen=True)
class Related:
    """One cross-repository reference touching a Why answer's start node (#202).

    Listed beside the answer, never part of it: the walk did not cross it, and nothing in it is
    a reason for the start artifact. `outgoing` means the start's own text wrote the reference.
    """

    edge_id: int
    edge_type: str
    extractor: str
    evidence_tier: str
    source_ref: str | None
    outgoing: bool
    node_id: int
    node: NodeRef
    ingested: bool

    @property
    def closing_keyword(self) -> bool:
        return self.extractor == "cross_repo_closing_keyword"


@dataclass
class Answer:
    mode: Mode
    start_node_id: int
    paths: list[Path]
    used_inferred_fallback: bool
    explanation: str
    # An opt-in bound on how many paths an answer carries (issue #130). When it applies, the
    # paths kept are the first `max_paths` in the walk's own (depth, node) order, and the rest are
    # COUNTED here rather than dropped silently. Every renderer says so.
    max_paths: int | None = None
    paths_omitted: int = 0
    # Cross-repository references at the start node, for a Why answer only (#202). Empty for
    # Impact, which walks them as ordinary steps.
    related_elsewhere: list[Related] = field(default_factory=list)

    @property
    def found(self) -> bool:
        return bool(self.paths)

    def foreign_decision_paths(self) -> list[Path]:
        """Paths that reach a Decision belonging to a different thread than the start (#129).

        Only a Why answer has the problem: it is the one that says "this is the reason". The start
        must have a thread of its own, or there is nothing to compare, and a path that begins at
        a Decision is its own answer.
        """
        if self.mode is not Mode.WHY:
            return []
        return [
            p for p in self.paths
            if p.ref(p.node_ids[0]).node_type != "decision"
            and p.ref(p.target_id).node_type == "decision"
            and p.thread_crossing is not None
        ]

    @property
    def scope(self) -> str:
        """Whose reason a Why answer is: `own_thread`, `other_thread`, `mixed`, or `none`."""
        why = [p for p in self.paths if p.ref(p.target_id).node_type == "decision"]
        if not why or self.mode is not Mode.WHY:
            return "none"
        foreign = {id(p) for p in self.foreign_decision_paths()}
        mine = [p for p in why if id(p) not in foreign]
        if foreign and mine:
            return "mixed"
        return "other_thread" if foreign else "own_thread"


# Which edges a walk may cross, as ADR 0009 defines it. An edge has two different ends:
# `valid_to` (the repository stopped saying it, event time) and `retracted_at` (TraceMind
# stopped believing it, system time).
#
# CURRENT and --as-of T: what the repository said at T, as TraceMind now understands it.
# A retracted edge is hidden at EVERY T, because we now believe the repository never said it.
_CURRENT_CLAUSE = """e.valid_from <= COALESCE(%(as_of)s::timestamptz, now())
          AND (e.valid_to IS NULL OR e.valid_to > COALESCE(%(as_of)s::timestamptz, now()))
          AND e.retracted_at IS NULL"""

# --as-recorded R [--as-of T]: what TraceMind's graph held at moment R. T defaults to R. An
# edge retracted AFTER R is visible (we believed it then). An edge whose validity end we only
# LEARNED after R is still valid as far as R is concerned: we had not seen the edit yet.
_RECORDED_CLAUSE = """e.created_at <= %(recorded)s::timestamptz
          AND (e.retracted_at IS NULL OR e.retracted_at > %(recorded)s::timestamptz)
          AND e.valid_from <= COALESCE(%(as_of)s::timestamptz, %(recorded)s::timestamptz)
          AND (e.valid_to IS NULL
               OR e.valid_to > COALESCE(%(as_of)s::timestamptz, %(recorded)s::timestamptz)
               OR e.valid_to_recorded_at > %(recorded)s::timestamptz)"""


# Recursive walk. Both orientations are followed in one CTE so a single implementation
# serves "what led to this" and "what does this affect"; the mode's edge set is what
# gives the walk its direction of meaning.
#
# "Now" is resolved by the DATABASE, not the client. `valid_from` is written by the server
# clock, so comparing it against a client-side timestamp makes the query correct only while
# the two clocks agree. They routinely do not -- a containerised Postgres drifting a second
# ahead of its host is enough to make every edge written in the last second invisible, which
# is exactly the state a query runs in immediately after an ingest. An explicit --as-of is
# still honoured; only the default is server-side.
_WALK_SQL = """
WITH RECURSIVE walk AS (
    SELECT %(start)s::bigint AS node_id,
           0                 AS depth,
           ARRAY[%(start)s::bigint] AS path_nodes,
           ARRAY[]::bigint[] AS path_edges

    UNION ALL

    SELECT nxt.next_id,
           w.depth + 1,
           w.path_nodes || nxt.next_id,
           w.path_edges || nxt.edge_id
    FROM walk w
    CROSS JOIN LATERAL (
        SELECT e.id AS edge_id, e.dst_node_id AS next_id
        FROM edge e
        WHERE e.src_node_id = w.node_id
          AND e.edge_type = ANY(%(types)s::edge_type[])
          AND {time_clause}
          {tag_clause}
        UNION ALL
        SELECT e.id, e.src_node_id
        FROM edge e
        WHERE e.dst_node_id = w.node_id
          AND e.edge_type = ANY(%(types)s::edge_type[])
          AND {time_clause}
          {tag_clause}
    ) nxt
    WHERE w.depth < %(max_depth)s
      AND NOT nxt.next_id = ANY(w.path_nodes)   -- cycle guard
)
SELECT depth, path_nodes, path_edges
FROM walk
WHERE depth > 0
ORDER BY depth, path_nodes
"""


def _walk(
    conn: psycopg.Connection,
    start: int,
    edge_types: Sequence[str],
    *,
    allow_inferred: bool,
    max_depth: int,
    as_of: datetime | None,
    as_recorded: datetime | None = None,
    mode: Mode = Mode.WHY,
) -> list[Path]:
    """One pass of the traversal. `allow_inferred` is the ONLY difference between passes."""
    # Explicit-only is expressed as tag = 'explicit'. Per the 0001 invariant that is
    # exactly {explicit, corroborated} by tier, which is what §5.3 step 1 asks for.
    tag_clause = "" if allow_inferred else "AND e.tag = 'explicit'"
    types = list(edge_types)
    if mode is Mode.IMPACT and "references" not in types:
        types.append("references")  # cross-repository ones only, by _CROSS_CLAUSE
    sql = _WALK_SQL.format(
        tag_clause=f"{tag_clause} {_CROSS_CLAUSE[mode]}",
        time_clause=_CURRENT_CLAUSE if as_recorded is None else _RECORDED_CLAUSE,
    )

    rows = conn.execute(
        sql,
        {
            "start": start,
            "types": types,
            "max_depth": max_depth,
            "as_of": as_of,
            "recorded": as_recorded,
            "cross": list(CROSS_REPO_EXTRACTORS),
        },
    ).fetchall()

    if not rows:
        return []

    edge_ids = {eid for r in rows for eid in r["path_edges"]}
    node_ids = {nid for r in rows for nid in r["path_nodes"]}

    edges = {
        e["id"]: Step(
            edge_id=e["id"],
            edge_type=e["edge_type"],
            tag=e["tag"],
            evidence_tier=e["evidence_tier"],
            from_node_id=e["src_node_id"],
            to_node_id=e["dst_node_id"],
            extractor=e["extractor"],
            source_ref=e["source_ref"],
        )
        for e in conn.execute(
            "SELECT id, edge_type, tag, evidence_tier, src_node_id, dst_node_id, "
            "extractor, source_ref FROM edge WHERE id = ANY(%s)",
            (list(edge_ids),),
        ).fetchall()
    }
    nodes = node_refs(conn, node_ids)

    return [
        Path(
            node_ids=list(r["path_nodes"]),
            steps=[edges[eid] for eid in r["path_edges"]],
            nodes={nid: nodes.get(nid, NodeRef()) for nid in r["path_nodes"]},
        )
        for r in rows
    ]


_NODE_SQL = """
SELECT n.id, n.node_type::text AS node_type, n.title, n.external_id, n.url, n.thread_key,
       n.repo_node_id, r.external_id AS repository
FROM node n LEFT JOIN node r ON r.id = n.repo_node_id
WHERE n.id = ANY(%s)
"""


def _repository_of(n) -> str | None:
    if n["node_type"] == "external_ref":
        # A stub names its repository in its own identity: owner/repo#N or owner/repo@sha.
        key = n["external_id"] or ""
        return key.split("#", 1)[0].split("@", 1)[0] or None
    if n["node_type"] == "repository":
        return n["external_id"]
    return n["repository"]


def node_refs(conn: psycopg.Connection, node_ids) -> dict[int, NodeRef]:
    return {
        n["id"]: NodeRef(
            node_type=n["node_type"],
            title=n["title"],
            external_id=n["external_id"],
            url=n["url"],
            thread_key=n["thread_key"],
            repo_node_id=n["repo_node_id"],
            repository=_repository_of(n),
        )
        for n in conn.execute(_NODE_SQL, (list(node_ids),)).fetchall()
    }


def _within_repository(path: Path, repo_node_id: int | None) -> bool:
    """Does a Why path stay in the start's repository? (#202)

    The walk already refuses cross-repository edges; this is the guard that does not trust
    the edge's label. Nodes with no repository (people, the repository node) are not a
    crossing. A start with no repository has nothing to compare, so everything passes.
    """
    if repo_node_id is None:
        return True
    return all(
        path.ref(nid).repo_node_id in (None, repo_node_id)
        and path.ref(nid).node_type != "external_ref"
        for nid in path.node_ids
    )


_RELATED_SQL = """
SELECT e.id, e.edge_type::text AS edge_type, e.extractor, e.evidence_tier::text AS evidence_tier,
       e.source_ref, e.src_node_id = %(start)s AS outgoing,
       CASE WHEN e.src_node_id = %(start)s THEN e.dst_node_id ELSE e.src_node_id END AS other
FROM edge e
WHERE (e.src_node_id = %(start)s OR e.dst_node_id = %(start)s)
  AND e.extractor = ANY(%(cross)s::text[])
  AND e.tag = 'explicit'
  AND {time_clause}
ORDER BY e.id
"""


def related_elsewhere(
    conn: psycopg.Connection,
    start_node_id: int,
    *,
    as_of: datetime | None = None,
    as_recorded: datetime | None = None,
) -> list[Related]:
    """Cross-repository references at `start_node_id`, one hop, both directions (#202)."""
    rows = conn.execute(
        _RELATED_SQL.format(
            time_clause=_CURRENT_CLAUSE if as_recorded is None else _RECORDED_CLAUSE),
        {"start": start_node_id, "cross": list(CROSS_REPO_EXTRACTORS), "as_of": as_of,
         "recorded": as_recorded},
    ).fetchall()
    if not rows:
        return []
    refs = node_refs(conn, {r["other"] for r in rows})
    return [
        Related(
            edge_id=r["id"], edge_type=r["edge_type"], extractor=r["extractor"],
            evidence_tier=r["evidence_tier"], source_ref=r["source_ref"],
            outgoing=r["outgoing"], node_id=r["other"], node=refs.get(r["other"], NodeRef()),
            ingested=refs.get(r["other"], NodeRef()).node_type != "external_ref",
        )
        for r in rows
    ]


def _is_answer(mode: Mode, start_type: str | None, path: Path) -> bool:
    """Does this path reach a plausible answer, as §5.3 step 2 means it?

    Defined per mode rather than "reached anything", because the fallback decision hangs
    on it: too loose a definition means the inferred fallback never fires, and too tight
    means it fires when an explicit answer was available.
    """
    target_type = path.types.get(path.target_id)

    if mode is Mode.WHY:
        if start_type == "decision":
            # Asking why a decision was taken: motivation is the answer.
            return target_type in ("issue", "pull_request", "wiki_page")
        # Asking why an artifact exists: the decision that produced it is the answer.
        return target_type == "decision"

    # Impact: anything reachable is affected.
    return True


def _bounded(paths: list[Path], max_paths: int | None) -> tuple[list[Path], int]:
    """Keep the first `max_paths` paths, in the walk's own order, and COUNT the rest.

    The walk is ordered by (depth, node path), so the paths kept are the shortest, and the same
    ones every time. The cap bounds what an answer carries (its rendering, its JSON, an agent's
    context). It does not bound the database's work: that is bounded by the depth limit, and
    measured (issue #130).
    """
    if max_paths is None or len(paths) <= max_paths:
        return paths, 0
    return paths[:max_paths], len(paths) - max_paths


def reason(
    conn: psycopg.Connection,
    start_node_id: int,
    mode: Mode,
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    as_of: datetime | None = None,
    as_recorded: datetime | None = None,
    max_paths: int | None = None,
) -> Answer:
    """Answer a Why or Impact query, honouring the §5.3 explicit-first fallback order."""
    row = conn.execute(
        "SELECT node_type, repo_node_id FROM node WHERE id = %s", (start_node_id,)
    ).fetchone()
    start_type = row["node_type"] if row else None
    start_repo = row["repo_node_id"] if row else None

    edge_types = MODE_EDGES[mode]
    related = (
        related_elsewhere(conn, start_node_id, as_of=as_of, as_recorded=as_recorded)
        if mode is Mode.WHY else []
    )

    def keep(paths: list[Path]) -> list[Path]:
        return [
            p for p in paths
            if _is_answer(mode, start_type, p)
            and (mode is not Mode.WHY or _within_repository(p, start_repo))
        ]

    # Pass 1 — explicit (and corroborated) only.
    explicit_paths = _walk(
        conn,
        start_node_id,
        edge_types,
        allow_inferred=False,
        max_depth=max_depth,
        as_of=as_of,
        as_recorded=as_recorded,
        mode=mode,
    )
    answers = keep(explicit_paths)

    if answers:
        # §5.3 step 3: an explicit route exists, so inferred edges are excluded from
        # this answer entirely. Not filtered out afterwards -- never fetched.
        kept, omitted = _bounded(answers, max_paths)
        return Answer(
            mode=mode,
            start_node_id=start_node_id,
            paths=kept,
            used_inferred_fallback=False,
            explanation=(
                f"{len(answers)} explicit path(s) found; inferred edges not consulted"
            ),
            max_paths=max_paths,
            paths_omitted=omitted,
            related_elsewhere=related,
        )

    # Pass 2 — the gap-bridging fallback. Reached only because pass 1 found nothing.
    log.debug("no explicit path from %s; expanding to inferred edges", start_node_id)
    fallback_paths = _walk(
        conn,
        start_node_id,
        edge_types,
        allow_inferred=True,
        max_depth=max_depth,
        as_of=as_of,
        as_recorded=as_recorded,
        mode=mode,
    )
    fallback_answers = keep(fallback_paths)

    if not fallback_answers:
        return Answer(
            mode=mode,
            start_node_id=start_node_id,
            paths=[],
            used_inferred_fallback=True,
            explanation="no path found, explicit or inferred",
            related_elsewhere=related,
        )

    kept, omitted = _bounded(fallback_answers, max_paths)
    return Answer(
        mode=mode,
        start_node_id=start_node_id,
        paths=kept,
        used_inferred_fallback=True,
        explanation=(
            f"no explicit path existed; {len(fallback_answers)} path(s) found only by "
            "admitting inferred edges"
        ),
        max_paths=max_paths,
        paths_omitted=omitted,
        related_elsewhere=related,
    )
