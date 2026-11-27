"""How much a Decision's files changed after it landed (issue #158). A count, never a verdict.

For each Decision: the files its own commits touched (`modifies`, #148), and the later commits on
the default branch that touched any of them (merge commits aside). "Its own commits" are the commits its implementing
pull requests list (`implements`), the commits that reference those pull requests (a squash merge
names its PR as `(#N)`), and any commit it is implemented by directly. "Later" is a committer date
after the Decision landed (the earliest merge or commit date of its implementers).

Only commits reachable from TraceMind's clone HEAD count. The graph also holds commits from pull
requests' own commit lists, including ones that never merged, and the graph alone can't tell
those apart; the clone can. No clone means not computed, said so.

What it never says: that a Decision is outdated, no longer applies, or was undone. A file
changing says nothing about whether the reasoning behind it still holds. The wording test in
tests/test_drift.py holds every renderer to that.
"""

from __future__ import annotations

from typing import Any

from . import trace

CAVEAT = ("A count of later commits on the default branch that touched the same files; merge commits "
          "are not counted, since the commits they merge are. It does not say the Decision is "
          "outdated: most later commits to a file have nothing to do with it.")

_OWN_SQL = """
WITH impl AS (
    SELECT e.dst_node_id AS id, n.node_type::text AS node_type
      FROM edge e JOIN node n ON n.id = e.dst_node_id
     WHERE e.src_node_id = %(d)s AND e.edge_type = 'implemented_by'
       AND e.valid_to IS NULL AND e.retracted_at IS NULL
), own AS (
    SELECT id FROM impl WHERE node_type = 'commit'
    UNION
    SELECT e.dst_node_id FROM edge e JOIN impl ON impl.id = e.src_node_id
     WHERE impl.node_type = 'pull_request' AND e.edge_type = 'implements'
       AND e.valid_to IS NULL AND e.retracted_at IS NULL
       -- "Merge branch 'main' into feature" on the PR's own branch: its first-parent diff is
       -- main's work, not this PR's (PR #3711 on urllib3 listed three, 31 files).
       AND NOT EXISTS (SELECT 1 FROM commit_files cf
                        WHERE cf.commit_node_id = e.dst_node_id AND cf.parents > 1)
    UNION
    SELECT e.src_node_id FROM edge e JOIN impl ON impl.id = e.dst_node_id
      JOIN node c ON c.id = e.src_node_id AND c.node_type = 'commit'
     WHERE impl.node_type = 'pull_request' AND e.edge_type = 'references'
       AND e.valid_to IS NULL AND e.retracted_at IS NULL
)
SELECT (SELECT array_agg(id) FROM own) AS own,
       (SELECT min(COALESCE(p.merged_at, c.committed_at)) FROM impl
          LEFT JOIN pull_request p ON p.node_id = impl.id
          LEFT JOIN commit c ON c.node_id = impl.id) AS landed_at
"""

_FILES_SQL = """
SELECT DISTINCT e.dst_node_id AS id FROM edge e
 WHERE e.src_node_id = ANY(%(own)s) AND e.edge_type = 'modifies'
   AND e.valid_to IS NULL AND e.retracted_at IS NULL
"""

_LATER_SQL = """
SELECT DISTINCT c.node_id, c.sha
  FROM edge e
  JOIN commit c ON c.node_id = e.src_node_id
 WHERE e.dst_node_id = ANY(%(files)s) AND e.edge_type = 'modifies'
   AND e.valid_to IS NULL AND e.retracted_at IS NULL
   AND c.committed_at > %(landed)s AND NOT c.node_id = ANY(%(own)s)
   AND NOT EXISTS (SELECT 1 FROM commit_files cf WHERE cf.commit_node_id = c.node_id AND cf.parents > 1)
"""

# Which Decision a commit belongs to: the same three routes as "its own commits", reversed.
_OWNER_SQL = """
SELECT DISTINCT d.node_id AS decision, c.id AS commit_id
  FROM node c
  JOIN edge x ON (x.dst_node_id = c.id AND x.edge_type = 'implements')
              OR (x.src_node_id = c.id AND x.edge_type = 'references')
  JOIN edge d0 ON d0.dst_node_id = CASE WHEN x.edge_type = 'implements' THEN x.src_node_id
                                        ELSE x.dst_node_id END
              AND d0.edge_type = 'implemented_by'
  JOIN decision d ON d.node_id = d0.src_node_id
 WHERE c.id = ANY(%(ids)s) AND c.node_type = 'commit'
   AND x.valid_to IS NULL AND x.retracted_at IS NULL
   AND d0.valid_to IS NULL AND d0.retracted_at IS NULL
UNION
SELECT d.node_id, e.dst_node_id FROM edge e JOIN decision d ON d.node_id = e.src_node_id
 WHERE e.dst_node_id = ANY(%(ids)s) AND e.edge_type = 'implemented_by'
   AND e.valid_to IS NULL AND e.retracted_at IS NULL
"""


def mainline(conn, repo_node_id: int | None) -> tuple[set[str] | None, dict[str, Any]]:
    """Shas reachable from the clone's HEAD, or None with the reason it couldn't be read."""
    from . import gitclone

    row = conn.execute("SELECT external_id FROM node WHERE id = %s AND node_type = 'repository'",
                       (repo_node_id,)).fetchone() if repo_node_id is not None else None
    name = (row["external_id"] if row else "") or ""
    if name.count("/") != 1:
        return None, {"reason": "no_clone", "detail": "The Decision's repository isn't named."}
    try:
        path = gitclone.clone_path(gitclone.default_clone_dir(), *name.split("/"))
    except gitclone.CloneError as exc:
        return None, {"reason": "no_clone", "detail": str(exc)}
    if not path.exists():
        return None, {"reason": "no_clone", "detail": "TraceMind has no clone of this repository "
                      "here, so later commits on the default branch were not counted."}
    clone = gitclone.Clone(path, "")
    try:
        head = clone.git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        shas = set(clone.git("rev-list", head).decode().split())
    except gitclone.CloneError as exc:
        return None, {"reason": "clone_unreadable", "detail": str(exc)}
    return shas, {"head": head}


def for_decisions(conn, decision_ids) -> dict[int, dict[str, Any]]:
    ids = sorted({int(i) for i in decision_ids})
    if not ids:
        return {}
    if conn.execute("SELECT to_regclass('public.commit_files') IS NULL AS missing").fetchone()["missing"]:
        return {d: {"computed": False, "reason": "no_file_history",
                    "detail": "This database has no file history (migration 0020, #148)."} for d in ids}
    repos = {r["id"]: r["repo_node_id"] for r in conn.execute(
        "SELECT id, repo_node_id FROM node WHERE id = ANY(%s)", (ids,)).fetchall()}
    lines: dict[int | None, tuple[set[str] | None, dict[str, Any]]] = {}
    out: dict[int, dict[str, Any]] = {}
    for d in ids:
        repo = repos.get(d)
        if repo not in lines:
            lines[repo] = mainline(conn, repo)
        shas, info = lines[repo]
        if shas is None:
            out[d] = {"computed": False, **info}
            continue
        own_row = conn.execute(_OWN_SQL, {"d": d}).fetchone()
        own = [i for i in (own_row["own"] or []) if i is not None]
        if not own or own_row["landed_at"] is None:
            out[d] = {"computed": False, "reason": "no_commits",
                      "detail": "The graph records no commit or landing date for this Decision's work."}
            continue
        file_ids = [r["id"] for r in conn.execute(_FILES_SQL, {"own": own}).fetchall()]
        files = len(file_ids)
        rows = conn.execute(_LATER_SQL, {"files": file_ids, "own": own,
                                         "landed": own_row["landed_at"]}).fetchall() if file_ids else []
        later = {r["node_id"]: r["sha"] for r in rows if r["sha"] in shas}
        owners: dict[int, set[int]] = {}
        if later:
            for r in conn.execute(_OWNER_SQL, {"ids": list(later)}).fetchall():
                if r["decision"] != d:
                    owners.setdefault(r["decision"], set()).add(r["commit_id"])
        notes = trace.decision_annotations(conn, list(owners)) if owners else {}
        out[d] = {
            "computed": True, "head": info["head"], "landed_at": own_row["landed_at"],
            "files": files, "later_commits": len(later),
            "later_commits_by_other_decisions": len(set().union(*owners.values())) if owners else 0,
            "other_decisions": [{"node_id": o, "commits": len(owners[o]), "credited": notes.get(o)}
                                for o in sorted(owners)],
            "caveat": CAVEAT,
        }
    return out


def sentence(doc: dict[str, Any] | None) -> str | None:
    """The text form. Counts and names only; None when not computed."""
    if not doc or not doc.get("computed"):
        return None
    n, files = doc["later_commits"], doc["files"]
    them = f"{files} file{'s' if files != 1 else ''}"
    if n == 0:
        return f"since it landed, {'none of its ' + them if files != 1 else 'its 1 file has not'} changed on the default branch"
    s = (f"since it landed, its {them} changed in {n} later commit{'s' if n != 1 else ''} "
         f"on the default branch")
    k = doc["later_commits_by_other_decisions"]
    if k:
        named = "; ".join((o["credited"] or f"decision {o['node_id']}").removeprefix("implemented by ") for o in doc["other_decisions"][:3])
        more = f" and {len(doc['other_decisions']) - 3} more" if len(doc["other_decisions"]) > 3 else ""
        s += f", {k} of them by other Decisions ({named}{more})"
    return s
