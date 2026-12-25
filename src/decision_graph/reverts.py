"""Explicit reverts as `supersedes` edges (issue #156; ADR 0003, supersession option A).

`git revert` writes `This reverts commit <full sha>.` into the message. That sentence, and only
that sentence, becomes an edge: the reverting commit `supersedes` the reverted commit,
`tag='explicit'`, extractor `commit_message_revert`. Read only where

* the reverting commit is on the repository's default branch (reachable from the clone's HEAD,
  `drift.mainline`): a revert sitting on a side branch has not reverted anything that shipped;
* the sentence is visible prose (no HTML comment, no fenced or inline code: #59's rule, the same
  `refs.prose` the lifecycle rule (#205) used);
* the named sha is a commit of the same repository already in the graph. Nothing is inferred:
  no abbreviated sha, no "Revert \"<title>\"" subject matched to a title, no second sha in
  "This reverts commit X and Y." (a hand-edited form git never writes).

The pull-request form GitHub's Revert button writes, a body line `Reverts owner/repo#N`, gives the
same edge between the two pull requests, extractor `pr_body_revert`, only when the reverting pull
request is merged, `owner/repo` is this repository, and #N is a pull request in the graph. A body
that says "This reverts #N because ..." is prose, not that form, and is not read.

Why no `pending_reference` row for a target not yet in the graph (the issue's scope asked for one):
this pass re-reads every stored message and body on every run, so a target that arrives later is
linked on that run. The queue exists for parsers that read a body once; it keys on an issue number,
and a sha does not fit it. Unresolved targets are counted in the pass's figures instead.

The lifecycle pass (#205) reads these edges for Reversed, so there is one source of truth; Why
answers say "reverts" / "was reverted by" for them (render.phrase), and conflicts lists them as
type `reverted`, not `superseded`.

Re-runnable: an edge the current rule no longer yields is retracted with a reason (ADR 0009), never
deleted. Without a readable clone the commit form is neither added nor retracted: "not checked" is
not evidence either way.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import db, refs

EXTRACTOR = refs.REVERT_EXTRACTOR  # "commit_message_revert"
PR_EXTRACTOR = refs.PR_REVERT_EXTRACTOR  # "pr_body_revert"
EXTRACTORS = refs.REVERT_EXTRACTORS

RULE = ("a commit on the default branch whose message says \"This reverts commit <full sha>.\" "
        "naming a commit of the same repository in the graph")
PR_RULE = ("a merged pull request whose body has a line \"Reverts owner/repo#N\" (GitHub's revert "
           "button) naming a pull request of the same repository in the graph")


@dataclass(frozen=True)
class Link:
    src: int
    dst: int
    extractor: str
    source_ref: str | None
    observed_at: datetime | None
    said: str


_COMMITS_SQL = """
SELECT c.node_id, c.sha, c.message, c.committed_at
  FROM commit c JOIN node n ON n.id = c.node_id
 WHERE n.repo_node_id IS NOT DISTINCT FROM %(repo)s AND c.message LIKE '%%This reverts commit %%'
 ORDER BY c.committed_at NULLS LAST, c.node_id
"""

_PRS_SQL = """
SELECT p.node_id, p.number, p.body, p.merged_at
  FROM pull_request p JOIN node n ON n.id = p.node_id
 WHERE n.repo_node_id IS NOT DISTINCT FROM %(repo)s AND p.body LIKE '%%Reverts %%'
 ORDER BY p.merged_at NULLS LAST, p.node_id
"""


def _repo_name(conn, repo_node_id: int | None) -> str | None:
    if repo_node_id is None:
        return None
    row = conn.execute("SELECT external_id FROM node WHERE id = %s AND node_type = 'repository'",
                       (repo_node_id,)).fetchone()
    return row["external_id"] if row else None


def derive(conn, repo_node_id: int | None, *, mainline: set[str] | None,
           stats: dict[str, int] | None = None) -> list[Link]:
    """Every revert edge the record supports for one repository. Deterministic for a graph."""
    stats = stats if stats is not None else {}
    for k in ("trailers", "not_on_default_branch", "target_not_in_graph", "pr_lines",
              "pr_not_merged", "pr_target_not_in_graph"):
        stats.setdefault(k, 0)
    out: list[Link] = []
    if mainline is not None:
        rows = conn.execute(_COMMITS_SQL, {"repo": repo_node_id}).fetchall()
        wanted = {sha for r in rows for sha, _ in refs.revert_targets(r["message"])}
        have = {r["sha"]: r["node_id"] for r in conn.execute(
            "SELECT c.node_id, c.sha FROM commit c JOIN node n ON n.id = c.node_id "
            "WHERE n.repo_node_id IS NOT DISTINCT FROM %s AND c.sha = ANY(%s)",
            (repo_node_id, sorted(wanted))).fetchall()} if wanted else {}
        for r in rows:
            for sha, said in refs.revert_targets(r["message"]):
                stats["trailers"] += 1
                if r["sha"] not in mainline:
                    stats["not_on_default_branch"] += 1
                    continue
                dst = have.get(sha)
                if dst is None:
                    stats["target_not_in_graph"] += 1
                    continue
                out.append(Link(r["node_id"], dst, EXTRACTOR, r["sha"], r["committed_at"], said))
    name = _repo_name(conn, repo_node_id)
    if name:
        for r in conn.execute(_PRS_SQL, {"repo": repo_node_id}).fetchall():
            for number, said in refs.pr_revert_targets(r["body"], name):
                stats["pr_lines"] += 1
                if r["merged_at"] is None:
                    stats["pr_not_merged"] += 1
                    continue
                dst = conn.execute(
                    "SELECT n.id FROM node n WHERE n.repo_node_id = %s AND n.node_type = 'pull_request' "
                    "AND n.external_id = %s", (repo_node_id, str(number))).fetchone()
                if dst is None:
                    stats["pr_target_not_in_graph"] += 1
                    continue
                out.append(Link(r["node_id"], dst["id"], PR_EXTRACTOR, said, r["merged_at"], said))
    return out


def refresh(conn, repo_node_id: int | None, *, mainline: set[str] | None) -> dict[str, int]:
    """Write the edges `derive` yields and retract the ones it no longer yields. Caller commits.

    `mainline` is the set of shas on the default branch (drift.mainline), or None when there is no
    readable clone: then the commit form is left exactly as it was.
    """
    stats: dict[str, int] = {"edges": 0, "added": 0, "retracted": 0}
    links = derive(conn, repo_node_id, mainline=mainline, stats=stats)
    keep: set[int] = set()
    for link in links:
        edge_id, created = db.upsert_explicit_edge(
            conn, src=link.src, dst=link.dst, edge_type="supersedes", extractor=link.extractor,
            source_ref=link.source_ref, observed_at=link.observed_at)
        if edge_id is not None:
            keep.add(edge_id)
            stats["edges"] += 1
            stats["added"] += bool(created)
    checked = [PR_EXTRACTOR] + ([EXTRACTOR] if mainline is not None else [])
    src_type = {EXTRACTOR: "commit", PR_EXTRACTOR: "pull_request"}
    for row in conn.execute(
        """
        SELECT e.id, e.extractor, s.node_type::text AS t FROM edge e JOIN node s ON s.id = e.src_node_id
         WHERE e.edge_type = 'supersedes' AND e.extractor = ANY(%s)
           AND e.valid_to IS NULL AND e.retracted_at IS NULL
           AND s.repo_node_id IS NOT DISTINCT FROM %s
        """, (checked, repo_node_id)).fetchall():
        if row["id"] in keep:
            continue
        # Only the edges this pass could have made: a commit's for the trailer rule, a pull
        # request's for the body rule. Anything else carrying the label is not ours to judge.
        if row["t"] != src_type[row["extractor"]]:
            continue
        conn.execute("SELECT retract_edge(%s, %s)", (row["id"], (
            "re-reading the stored text with the current revert rule"
            + (" against the clone's default branch" if row["extractor"] == EXTRACTOR else "")
            + f" no longer yields this edge (was {row['extractor']})")))
        stats["retracted"] += 1
    return stats


def reverted_by(conn, node_ids) -> dict[int, list[dict[str, Any]]]:
    """For each node, the current revert edges that name it as reverted: who reverted it, when."""
    ids = sorted({int(i) for i in node_ids})
    if not ids:
        return {}
    out: dict[int, list[dict[str, Any]]] = {}
    for r in conn.execute(
        """
        SELECT e.id AS edge_id, e.dst_node_id, e.src_node_id, e.extractor, e.observed_at
          FROM edge e
         WHERE e.edge_type = 'supersedes' AND e.extractor = ANY(%s) AND e.dst_node_id = ANY(%s)
           AND e.valid_to IS NULL AND e.retracted_at IS NULL
         ORDER BY e.observed_at NULLS LAST, e.id
        """, (list(EXTRACTORS), ids)).fetchall():
        out.setdefault(r["dst_node_id"], []).append(dict(r))
    return out
