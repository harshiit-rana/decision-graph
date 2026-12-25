"""Why does this file look the way it does? `dg query --path` (issue #150).

A path is a new kind of start, nothing more. It resolves to `file` nodes (#148), then to the
commits whose current `modifies` edges touch them, and each commit gets the ordinary Why answer
`dg query <sha>` would give it (PRD §6: a feature is a thin view; there is no new reasoning).
Those answers are grouped by the Decision they reach, so the reader sees each Decision once,
answered from the newest commit that touched the path for it, with the other commits listed.

What a commit's answer counts as is the engine's own reading, unchanged:
- `own_thread`: an explicit path to the Decision that doesn't leave the commit's thread;
- `other_thread`: the only paths cross into another thread first (#129), so the Decision is that
  thread's reason, not this commit's;
- `inferred`: no explicit path existed and the answer uses inferred edges (a lead, not a record).
Only `own_thread` counts toward the coverage line's "belong to a Decision". The other two are
counted beside it and shown separately, never folded in.

What it can't see is said, not guessed:
- no successful file pass, or a failed latest one, is a refusal of its own
  (`file_history_not_ingested`), never "no commit touched this path";
- commits whose changed files aren't known (not in the clone, or not read yet) are counted on
  every answer, because they can be missing from it;
- renames are followed only where git recorded identical content at the new path (#149, files.py);
  a file moved and edited in one commit stays a delete plus an add.

Following renames (`follow_renames`): from each matched file, back through `renamed_from` to the
paths it had before, and forward to the paths it had after, at most MAX_RENAME_HOPS each way. Each
hop keeps its direction and moves strictly back (or forward) in time, and an earlier path only
contributes the commits made up to the rename (a later one, from the rename on). So a path that
was renamed away and later reused for something else doesn't pull in the newcomer's history, and
a cycle (A -> B -> A) ends instead of looping.

Paths are repository text. They're matched as data (equality and `starts_with`, never LIKE, a
glob or a shell), they sit only in `title` fields in the JSON, and the text output prints them
through `render.one_line`.
"""

from __future__ import annotations

import dataclasses
import sys
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import conflicts, contract, coverage, evidence_changes, reasoning, render, trace
from .reasoning import Answer, Mode
from .retrieval import Candidate

KIND_ORDER = {"own_thread": 0, "other_thread": 1, "inferred": 2}

# Fixed sentences. None of them interpolates a path; the path is in its own field.
REFUSALS = {
    "file_history_not_ingested": (
        "Which files each commit changed has not been read for this repository (no successful "
        "file pass, or the latest one failed), so the graph can't say whether any commit touched "
        "this path. Run `dg ingest`; `dg status` shows the file pass."
    ),
    "path_not_in_history": (
        "No commit in the ingested window touched this path, as the local clone records it. "
        "Paths are matched exactly, or as a directory prefix. A file moved and edited in one "
        "commit is under its new name only (#149), and work older than the window isn't ingested."
    ),
    "no_rationale_recorded": (
        "Commits touched this path, but none of them reaches a Decision: nothing in the ingested "
        "window records why they were made. The rubric needs a motivating issue and merged work "
        "in the same conversation."
    ),
    "only_off_default_branch": (
        "Every commit the graph holds for this path is on a pull request branch that never reached "
        "the default branch (it was not merged, or was squashed or rebased into another commit "
        "that didn't touch this path), as TraceMind's clone records it. So nothing on the default "
        "branch, in the ingested window, explains it."
    ),
}
RENAMES_CAVEAT = (
    "Renames are followed only where git recorded identical content at the new path in one "
    "commit (#149). A file moved and edited in the same commit is a delete plus an add, so its "
    "history before that is under the old path."
)
RENAME_LABEL = "git recorded identical content"
MAX_RENAME_HOPS = 10
ATTRIBUTION_CAVEAT = (
    "Each commit gets the answer `dg query <sha>` gives it. A commit that is in no thread of its "
    "own and names an issue or pull request in its message counts as that thread's."
)
GAPS = {
    "path_not_in_history": "No commit in the ingested window touched this path.",
    "file_history_not_ingested": "The repository's changed files have not been read, so nothing "
    "here says whether the path was touched.",
    "file_history_stale": "The latest file pass failed, so commits since the last successful "
    "one may be missing.",
    "commit_files_unknown": "For some commits in the graph the changed files aren't known (not in "
    "the clone, or not read yet), so they can be missing here.",
    "commits_without_decision": "Some commits that touched this path reach no Decision.",
    "decision_only_through_other_thread": "Some commits reach a Decision only through another "
    "thread: that thread's reason, not theirs.",
    "inferred_only": "Some commits reach a Decision only by inferred edges: a lead, not a record.",
    "renames_exact_only": RENAMES_CAVEAT,
    "rename_chain_cut": f"A chain of renames is longer than {MAX_RENAME_HOPS} hops; the paths "
    "beyond that are not included.",
    "created_before_window": "No commit in the graph added this file, so it was created before "
    "the earliest change the graph holds; who created it and why is outside the record.",
}


class PathError(ValueError):
    """A sentence for a path argument that can't be answered as given."""


@dataclass
class Touch:
    """One commit that touched the path, and its Why answer."""

    node_id: int
    sha: str
    title: str | None
    url: str | None
    committed_at: datetime | None
    changes: list[tuple[int, str, int]]  # (file node id, change, modifies edge id)
    answer: Answer | None = None
    # Decision node id -> the best attribution this commit has to it.
    decisions: dict[int, str] = field(default_factory=dict)

    @property
    def best(self) -> str | None:
        return min(self.decisions.values(), key=KIND_ORDER.__getitem__) if self.decisions else None


@dataclass
class Group:
    """One Decision, every commit on the path that reaches it, and the answer shown for it."""

    decision_id: int
    attribution: str
    touches: list[Touch]
    representative: Touch
    answer: Answer  # the representative's own answer, cut to the paths ending at this Decision

    @property
    def newest(self) -> datetime | None:
        return self.representative.committed_at


@dataclass(frozen=True)
class Rename:
    """One hop: `new` was `old` until the commit that renamed it."""

    edge_id: int
    old_id: int
    new_id: int
    commit_id: int
    sha: str
    url: str | None
    renamed_at: datetime
    direction: str  # earlier | later: which way from the matched path this hop went
    hop: int
    tier: str
    extractor: str


@dataclass
class Result:
    query: str
    path: str | None
    match: str | None  # file | directory | None
    repo_node_id: int | None
    files: list[dict[str, Any]]
    history: dict[str, Any]
    touches: list[Touch]
    groups: list[Group]
    refusal: str | None
    renames: list["Rename"] = field(default_factory=list)
    renamed_files: dict[int, dict[str, Any]] = field(default_factory=dict)  # node id -> file row
    rename_chain_cut: bool = False
    at_head: dict[str, Any] | None = None  # evidence_changes.head_check (#180)
    # #219: commits that touched the path but aren't reachable from the clone's HEAD (an unmerged
    # pull request, or the branch commits of a squash-merged or rebased one). Kept apart: never
    # in `touches`, so never in a count, a lifecycle event or a Decision group.
    off_branch: list[Touch] = field(default_factory=list)
    branch_check: dict[str, Any] = field(default_factory=lambda: {"checked": False, "reason": "not_run"})
    # #207: the query was a name (a dotted module, a file name), resolved to one path by a rule.
    resolution: dict[str, Any] | None = None

    def count(self, kind: str | None) -> int:
        return sum(1 for t in self.touches if t.best == kind)


# ---------------------------------------------------------------------------
# Resolving the path
# ---------------------------------------------------------------------------


def normalise(text: str) -> tuple[str, bool]:
    """The path as stored, and whether the caller marked it a directory (a trailing `/`).

    Only spelling git never produces is removed: a leading `./` or `/`, a trailing `/`, a doubled
    `/`. Nothing is resolved: `..` stays `..` and matches nothing, which is the answer.
    """
    p = text
    while "//" in p:
        p = p.replace("//", "/")
    while p.startswith("./"):
        p = p[2:]
    p = p.lstrip("/")
    directory = p.endswith("/")
    p = p.rstrip("/")
    if p in ("", "."):
        raise PathError("--path needs a file or directory inside the repository, such as "
                        "src/flask/app.py or src/flask/")
    return p, directory


def _matching_files(conn, path: str, *, directory: bool, repo_node_id: int | None):
    """(match, rows). Exact first, then everything under `path/`. Parameters, never patterns."""
    repo = "AND n.repo_node_id = %(repo)s" if repo_node_id is not None else ""
    base = f"""
        SELECT n.id AS node_id, n.repo_node_id, f.path, n.url
          FROM file f JOIN node n ON n.id = f.node_id
         WHERE n.node_type = 'file' {repo} AND """
    if not directory:
        rows = conn.execute(base + "f.path = %(p)s ORDER BY n.repo_node_id, f.path, n.id",
                            {"p": path, "repo": repo_node_id}).fetchall()
        if rows:
            return "file", rows
    rows = conn.execute(base + "starts_with(f.path, %(p)s) ORDER BY n.repo_node_id, f.path, n.id",
                        {"p": path + "/", "repo": repo_node_id}).fetchall()
    return ("directory", rows) if rows else (None, [])


def resolve(conn, text: str, *, repo_node_id: int | None = None):
    """(path, match, repo_node_id, file rows). Raises PathError for an unanswerable argument."""
    return resolve_named(conn, text, repo_node_id=repo_node_id)[:4]


# Resolvers that may turn a name that isn't a recorded path into one (#207). Not git_rename: an
# old path is a file node of its own, matched exactly, and its renames are followed below.
NAME_SOURCES = ("path_module", "path_basename")


def _by_name(conn, path: str, repo_node_id: int | None):
    """(rows, resolution) for a dotted module or a bare file name, or ([], None).

    Two or more files is a PathError that lists them all: an ambiguous name is never answered
    for one file chosen silently.
    """
    from . import entities

    matches = entities.resolve(conn, path, repo_node_id=repo_node_id, sources=NAME_SOURCES)
    ids = entities.nodes_of(matches)
    if not ids:
        return [], None
    if len(ids) > 1:
        refs = sorted({m.canonical_ref for m in matches})
        shown = ", ".join(render.one_line(r) for r in refs[:10])
        more = f" and {len(refs) - 10} more" if len(refs) > 10 else ""
        raise PathError(f"{render.one_line(path)!r} names {len(ids)} files in the history "
                        f"({shown}{more}); none is chosen. Pass one path (see `dg entity`)")
    m = matches[0]
    rows = conn.execute(
        "SELECT n.id AS node_id, n.repo_node_id, f.path, n.url FROM file f "
        "JOIN node n ON n.id = f.node_id WHERE n.id = %s", (m.node_id,)).fetchall()
    return rows, {"text": path, "path": m.canonical_ref, "source": m.source, "rule": m.rule}


def resolve_named(conn, text: str, *, repo_node_id: int | None = None):
    """`resolve`, plus how a name that isn't a path was resolved to one (#207), or None."""
    path, directory = normalise(text)
    resolution = None
    match, rows = _matching_files(conn, path, directory=directory, repo_node_id=repo_node_id)
    if not rows and not directory and "/" not in path and "\\" not in path:
        rows, resolution = _by_name(conn, path, repo_node_id)
        if rows:
            match, path = "file", rows[0]["path"]
    if not rows and "\\" in path:
        # A Windows-style path, typed with backslashes. Tried only after the stored form missed,
        # because a stored backslash is a real character (doubled, by gitclone.decode_path).
        alt, _ = normalise(path.replace("\\", "/"))
        match, rows = _matching_files(conn, alt, directory=directory, repo_node_id=repo_node_id)
        if rows:
            path = alt
    repos = sorted({r["repo_node_id"] for r in rows})
    if len(repos) > 1:
        names = conn.execute("SELECT external_id FROM node WHERE id = ANY(%s) ORDER BY external_id",
                             (repos,)).fetchall()
        raise PathError("this path exists in more than one ingested repository ("
                        + ", ".join(r["external_id"] for r in names)
                        + "); pass --repo owner/name")
    if repos:
        repo_node_id = repos[0]
    elif repo_node_id is None:
        repo_node_id = coverage.single_repository(conn)
    return path, match, repo_node_id, rows, resolution


def file_history(conn, repo_node_id: int | None) -> dict[str, Any]:
    """What the file passes have and haven't read for this repository."""
    empty = {"last_pass_at": None, "last_pass_outcome": None, "ever_succeeded": False,
             "graph_commits": 0, "commits_read": 0, "not_in_clone": 0, "not_read": 0}
    if repo_node_id is None:
        return empty
    if conn.execute("SELECT to_regclass('public.file_ingestion_pass') AS t").fetchone()["t"] is None:
        return empty
    last = conn.execute(
        "SELECT finished_at, outcome FROM file_ingestion_pass WHERE repo_node_id = %s "
        "ORDER BY finished_at DESC NULLS LAST, id DESC LIMIT 1", (repo_node_id,)).fetchone()
    ok = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM file_ingestion_pass WHERE repo_node_id = %s "
        "AND outcome = 'ok') AS e", (repo_node_id,)).fetchone()["e"]
    counts = conn.execute(
        """
        SELECT count(*) AS graph_commits,
               count(*) FILTER (WHERE cf.outcome = 'extracted') AS commits_read,
               count(*) FILTER (WHERE cf.outcome = 'not_in_clone') AS not_in_clone,
               count(*) FILTER (WHERE cf.commit_node_id IS NULL) AS not_read
          FROM node n LEFT JOIN commit_files cf ON cf.commit_node_id = n.id
         WHERE n.repo_node_id = %s AND n.node_type = 'commit'
        """, (repo_node_id,)).fetchone()
    return {"last_pass_at": last["finished_at"] if last else None,
            "last_pass_outcome": last["outcome"] if last else None,
            "ever_succeeded": bool(ok), **{k: counts[k] for k in empty if k in counts}}


_HOP_SQL = {
    # From X back to the path it had before: X renamed_from Y, renamed before `bound`.
    "earlier": """
        SELECT e.id AS edge_id, e.dst_node_id AS other, e.evidence_tier::text AS tier, e.extractor,
               fr.commit_node_id, c.sha, n.url, fr.renamed_at
          FROM edge e JOIN file_rename fr ON fr.edge_id = e.id
          JOIN commit c ON c.node_id = fr.commit_node_id JOIN node n ON n.id = c.node_id
         WHERE e.edge_type = 'renamed_from' AND e.src_node_id = %(x)s
           AND e.valid_to IS NULL AND e.retracted_at IS NULL
           AND (%(bound)s::timestamptz IS NULL OR fr.renamed_at < %(bound)s)
         ORDER BY e.id, fr.renamed_at DESC, fr.commit_node_id""",
    # From X forward to the path it had after: Z renamed_from X, renamed after `bound`.
    "later": """
        SELECT e.id AS edge_id, e.src_node_id AS other, e.evidence_tier::text AS tier, e.extractor,
               fr.commit_node_id, c.sha, n.url, fr.renamed_at
          FROM edge e JOIN file_rename fr ON fr.edge_id = e.id
          JOIN commit c ON c.node_id = fr.commit_node_id JOIN node n ON n.id = c.node_id
         WHERE e.edge_type = 'renamed_from' AND e.dst_node_id = %(x)s
           AND e.valid_to IS NULL AND e.retracted_at IS NULL
           AND (%(bound)s::timestamptz IS NULL OR fr.renamed_at > %(bound)s)
         ORDER BY e.id, fr.renamed_at ASC, fr.commit_node_id""",
}


def follow_renames(conn, start_ids: list[int]):
    """(renames, windows, cut). `windows` maps each file reached through a rename to the time
    spans whose commits count for it: up to the rename for an earlier path, from it for a later one.

    Bounded three ways: MAX_RENAME_HOPS per direction, a direction that never turns round, and
    time that must move strictly on at every hop. Any of them alone ends a cycle.
    """
    if not start_ids or conn.execute(
            "SELECT to_regclass('public.file_rename') IS NULL AS missing").fetchone()["missing"]:
        return [], {}, False
    starts = set(start_ids)
    renames: list[Rename] = []
    windows: dict[int, list[tuple[datetime | None, datetime | None]]] = {}
    seen: set[tuple[int, str]] = set()
    cut = False
    frontier = [(fid, d, None, 0) for fid in start_ids for d in ("earlier", "later")]
    while frontier:
        fid, direction, bound, hop = frontier.pop(0)
        rows = conn.execute(_HOP_SQL[direction], {"x": fid, "bound": bound}).fetchall()
        first: dict[int, dict] = {}
        for row in rows:  # the nearest sighting of each edge in this direction
            first.setdefault(row["edge_id"], row)
        for row in first.values():
            if row["other"] in starts or (row["edge_id"], direction) in seen:
                continue
            if hop >= MAX_RENAME_HOPS:
                cut = True
                continue
            seen.add((row["edge_id"], direction))
            t = row["renamed_at"]
            old, new = (row["other"], fid) if direction == "earlier" else (fid, row["other"])
            renames.append(Rename(row["edge_id"], old, new, row["commit_node_id"], row["sha"],
                                  row["url"], t, direction, hop + 1, row["tier"], row["extractor"]))
            windows.setdefault(row["other"], []).append((None, t) if direction == "earlier" else (t, None))
            frontier.append((row["other"], direction, t, hop + 1))
    renames.sort(key=lambda r: (r.direction != "earlier", r.hop, r.renamed_at, r.edge_id))
    return renames, windows, cut


def _in_windows(t: datetime | None, spans) -> bool:
    return t is not None and any((lo is None or t >= lo) and (hi is None or t <= hi) for lo, hi in spans)


def touching_commits(conn, file_ids: list[int],
                     windows: dict[int, list[tuple[datetime | None, datetime | None]]] | None = None
                     ) -> list[Touch]:
    """Commits whose current `modifies` edges reach these files, newest first. A file in
    `windows` (reached through a rename) counts only for commits inside its spans."""
    windows = windows or {}
    file_ids = list(file_ids) + [f for f in windows if f not in file_ids]
    if not file_ids:
        return []
    rows = conn.execute(
        """
        SELECT n.id, c.sha, n.title, n.url, c.committed_at,
               array_agg(m.dst_node_id ORDER BY m.dst_node_id) AS file_ids,
               array_agg(fc.change ORDER BY m.dst_node_id) AS changes,
               array_agg(m.id ORDER BY m.dst_node_id) AS edge_ids
          FROM edge m
          JOIN node n ON n.id = m.src_node_id
          JOIN commit c ON c.node_id = n.id
          LEFT JOIN file_change fc ON fc.edge_id = m.id
         WHERE m.edge_type = 'modifies' AND m.dst_node_id = ANY(%s)
           AND m.valid_to IS NULL AND m.retracted_at IS NULL
         GROUP BY n.id, c.sha, n.title, n.url, c.committed_at
         ORDER BY c.committed_at DESC NULLS LAST, n.id DESC
        """, (file_ids,)).fetchall()
    touches = []
    for r in rows:
        changes = [c for c in zip(r["file_ids"], r["changes"], r["edge_ids"])
                   if c[0] not in windows or _in_windows(r["committed_at"], windows[c[0]])]
        if changes:
            touches.append(Touch(r["id"], r["sha"], r["title"], r["url"], r["committed_at"], changes))
    return touches


# ---------------------------------------------------------------------------
# Attribution: the engine's answers, grouped
# ---------------------------------------------------------------------------


def _path_kind(answer: Answer, path) -> str:
    if answer.used_inferred_fallback:
        return "inferred"
    return "other_thread" if path.thread_crossing is not None else "own_thread"


def attribute(conn, touches: list[Touch], *, max_depth: int,
              max_paths: int | None) -> list[Group]:
    for t in touches:
        t.answer = reasoning.reason(conn, t.node_id, Mode.WHY, max_depth=max_depth)
        for p in t.answer.paths:
            if p.ref(p.target_id).node_type != "decision":
                continue
            kind = _path_kind(t.answer, p)
            old = t.decisions.get(p.target_id)
            if old is None or KIND_ORDER[kind] < KIND_ORDER[old]:
                t.decisions[p.target_id] = kind

    by_decision: dict[int, list[Touch]] = {}
    for t in touches:  # already newest first
        for d in t.decisions:
            by_decision.setdefault(d, []).append(t)

    groups = []
    for d, ts in by_decision.items():
        kind = min((t.decisions[d] for t in ts), key=KIND_ORDER.__getitem__)
        rep = next(t for t in ts if t.decisions[d] == kind)
        paths = [p for p in rep.answer.paths
                 if p.target_id == d and _path_kind(rep.answer, p) == kind]
        kept, omitted = reasoning._bounded(paths, max_paths)
        answer = dataclasses.replace(rep.answer, paths=kept, paths_omitted=omitted,
                                     max_paths=max_paths)
        groups.append(Group(d, kind, ts, rep, answer))
    groups.sort(key=lambda g: (KIND_ORDER[g.attribution],
                               -(g.newest.timestamp() if g.newest else float("-inf")),
                               g.decision_id))
    return groups


def query(conn, text: str, *, repo_node_id: int | None = None,
          max_depth: int = reasoning.DEFAULT_MAX_DEPTH, max_paths: int | None = None) -> Result:
    path, match, repo_node_id, rows, resolution = resolve_named(conn, text,
                                                                repo_node_id=repo_node_id)
    history = file_history(conn, repo_node_id)
    files = [{"node_id": r["node_id"], "path": r["path"], "url": r["url"]} for r in rows]
    if not rows:
        unknown = not history["ever_succeeded"] or history["last_pass_outcome"] != "ok"
        refusal = "file_history_not_ingested" if unknown else "path_not_in_history"
        return Result(text, path, None, repo_node_id, [], history, [], [], refusal)
    renames, windows, cut = follow_renames(conn, [f["node_id"] for f in files])
    renamed_files = {}
    if windows:
        renamed_files = {r["node_id"]: dict(r) for r in conn.execute(
            "SELECT n.id AS node_id, f.path, n.url FROM file f JOIN node n ON n.id = f.node_id "
            "WHERE n.id = ANY(%s)", (list(windows),)).fetchall()}
    touches = touching_commits(conn, [f["node_id"] for f in files], windows)
    touches, off_branch, branch_check = split_by_branch(conn, repo_node_id, touches)
    groups = attribute(conn, touches, max_depth=max_depth, max_paths=max_paths)
    attribute(conn, off_branch, max_depth=max_depth, max_paths=None)  # for their own count only
    refusal = None if groups else ("only_off_default_branch" if off_branch and not touches
                                   else "no_rationale_recorded")
    at_head = check_head(conn, repo_node_id, files, renames, renamed_files)
    return Result(text, path, match, repo_node_id, files, history, touches, groups, refusal,
                  renames, renamed_files, cut, at_head, off_branch, branch_check, resolution)


def split_by_branch(conn, repo_node_id: int | None, touches: list[Touch]
                    ) -> tuple[list[Touch], list[Touch], dict[str, Any]]:
    """(on the default branch, not on it, what was checked), by TraceMind's clone HEAD (#219).

    The graph holds every commit a pull request lists, merged or not, and the branch commits of
    a squash-merged PR beside the squash. Only the clone can tell them apart. With no clone,
    every commit is kept and the check says it wasn't made: a count that may be high, said so.
    """
    from . import drift

    if not touches:
        return touches, [], {"checked": False, "reason": "no_commits"}
    shas, info = drift.mainline(conn, repo_node_id)
    if shas is None:
        return touches, [], {"checked": False, **info}
    on = [t for t in touches if t.sha in shas]
    off = [t for t in touches if t.sha not in shas]
    return on, off, {"checked": True, "head": info["head"]}


def check_head(conn, repo_node_id, files, renames, renamed_files) -> dict[str, Any]:
    """Is each matched file still at the clone's HEAD, and if not, did it move (#180)? A later
    name comes only from a recorded rename, followed forward hop by hop, nearest first."""
    from . import evidence_changes, gitclone

    row = conn.execute("SELECT external_id FROM node WHERE id = %s AND node_type = 'repository'",
                       (repo_node_id,)).fetchone() if repo_node_id is not None else None
    name = (row["external_id"] if row else "") or ""
    if name.count("/") != 1:
        return {"checked": False, "reason": "no_clone",
                "detail": "No single repository is named, so paths at HEAD were not checked."}
    owner, repo = name.split("/")
    paths = {f["node_id"]: f["path"] for f in files} | {k: v["path"] for k, v in renamed_files.items()}
    forward = {x.old_id: x.new_id for x in renames if x.direction == "later"}
    later: dict[str, list[str]] = {}
    for f in files:
        chain, cur, seen = [], f["node_id"], {f["node_id"]}
        while cur in forward and forward[cur] not in seen:
            cur = forward[cur]
            seen.add(cur)
            chain.append(paths[cur])
        later[f["path"]] = list(reversed(chain))  # the newest name first
    try:
        base = gitclone.clone_path(gitclone.default_clone_dir(), owner, repo)
    except gitclone.CloneError as exc:
        return {"checked": False, "reason": "no_clone", "detail": str(exc)}
    return evidence_changes.head_check(base, [f["path"] for f in files], later)


# ---------------------------------------------------------------------------
# Lifecycle: when the file appeared, moved and disappeared (roadmap A, file-level intelligence)
# ---------------------------------------------------------------------------


@dataclass
class Event:
    """One lifecycle event: a commit that added, deleted or renamed the file."""

    event: str  # added | deleted | renamed
    at: datetime | None
    touch: Touch | None  # the commit as it touched the path; None when it is not among them
    commit_id: int
    sha: str
    file_id: int  # the file it happened to (for a rename, the path it became)
    old_file_id: int | None = None  # renames only: the path it had before


_EVENT_ORDER = {"added": 0, "renamed": 1, "deleted": 2}


def _when(t: datetime | None) -> tuple[bool, float]:
    """Oldest first, an unknown date last."""
    return (t is None, t.timestamp() if t else 0.0)


def lifecycle(r: Result) -> dict[str, Any] | None:
    """Added, deleted and renamed events for a matched file, oldest first. A file only: a directory
    holds many lifecycles, and listing them is `dg query --path FILE` for each.

    Read from the change git recorded on each `modifies` edge (#148) and from the recorded
    renames (#149), so nothing is inferred. A rename commit's delete+add pair is one `renamed`
    event, not a deletion and a creation. `created_in_window` is true only when the oldest event
    the graph holds adds the file: when the oldest change is a modification, the file is older
    than the record and the document says so instead of calling that commit its creation.
    """
    if r.match != "file" or not r.touches:
        return None
    by_commit = {t.node_id: t for t in r.touches}
    paired = {(x.commit_id, f) for x in r.renames for f in (x.old_id, x.new_id)}
    events: list[Event] = []
    for x in r.renames:
        t = by_commit.get(x.commit_id)
        events.append(Event("renamed", x.renamed_at, t, x.commit_id, x.sha, x.new_id, x.old_id))
    for t in r.touches:
        for fid, change, _edge in t.changes:
            if change in ("added", "deleted") and (t.node_id, fid) not in paired:
                events.append(Event(change, t.committed_at, t, t.node_id, t.sha, fid))
    oldest = min(r.touches, key=lambda t: (_when(t.committed_at), t.node_id))
    events.sort(key=lambda e: (_when(e.at), _EVENT_ORDER[e.event], e.commit_id))
    created = any(e.event == "added" and e.commit_id == oldest.node_id for e in events)
    return {"events": events, "created_in_window": created, "earliest": oldest}


def lifecycle_statement(life: dict[str, Any]) -> list[str]:
    """Fixed sentences with numbers and dates only: no repository text."""
    oldest = life["earliest"]
    when = f"{oldest.committed_at:%Y-%m-%d}" if oldest.committed_at else "an unknown date"
    n = {k: sum(1 for e in life["events"] if e.event == k) for k in ("added", "deleted", "renamed")}
    lines = [f"Created in the window, on {when}." if life["created_in_window"] else
             f"Created before the window: the earliest change the graph holds is from {when}, "
             "and it modifies the file."]
    if n["deleted"]:
        lines.append(f"Deleted {render.plural(n['deleted'], 'time')}"
                     + (f", added again {render.plural(n['added'] - int(life['created_in_window']), 'time')}."
                        if n["added"] - int(life["created_in_window"]) > 0 else "."))
    if n["renamed"]:
        lines.append(f"Renamed {render.plural(n['renamed'], 'time')} with identical content.")
    return lines


def _event_doc(e: Event) -> dict[str, Any]:
    t = e.touch
    return {
        "event": e.event,
        "at": e.at,
        "commit": contract.node_doc(e.commit_id, "commit", e.sha, t.title if t else None,
                                    t.url if t else None),
        "file_node_id": e.file_id,
        "old_file_node_id": e.old_file_id,
        "attribution": t.best if t else None,
        "reached_decision_node_id": sorted(t.decisions) if t else [],
    }


def lifecycle_doc(r: Result) -> dict[str, Any] | None:
    life = lifecycle(r)
    if life is None:
        return None
    return {"created_in_window": life["created_in_window"],
            "earliest_change_at": life["earliest"].committed_at,
            "events": [_event_doc(e) for e in life["events"]],
            "statement": lifecycle_statement(life)}


# ---------------------------------------------------------------------------
# The coverage line, and the JSON
# ---------------------------------------------------------------------------


def coverage_counts(r: Result) -> dict[str, int]:
    h = r.history
    return {
        "commits_touching": len(r.touches),
        "with_decision": r.count("own_thread"),
        "only_through_other_thread": r.count("other_thread"),
        "only_inferred": r.count("inferred"),
        "without_decision": r.count(None),
        "graph_commits": h["graph_commits"],
        "commits_files_not_in_clone": h["not_in_clone"],
        "commits_files_not_read": h["not_read"],
        "renames_followed": len(r.renames),
        "default_branch_checked": bool(r.branch_check.get("checked")),
        "commits_off_default_branch": len(r.off_branch),
        "off_default_branch_reaching_a_decision": sum(1 for t in r.off_branch if t.best is not None),
    }


def branch_statement(r: Result) -> list[str]:
    """#219, fixed sentences: what the count leaves out for not being on the default branch."""
    if not r.touches and not r.off_branch:
        return []
    if not r.branch_check.get("checked"):
        return ["Not checked against the default branch (TraceMind has no clone here), so the count "
                "can include commits from pull requests that never merged, or the branch commits "
                "of a squash-merged one."]
    n = len(r.off_branch)
    if not n:
        return []
    k = sum(1 for t in r.off_branch if t.best is not None)
    return [f"Not counted: {render.plural(n, 'commit')} on pull request branches that never reached "
            f"the default branch (unmerged, or squashed or rebased into another commit); "
            f"{k} of them reach a Decision."]


def coverage_statement(r: Result) -> list[str]:
    """The coverage lines. Numbers only, in fixed sentences: no repository text."""
    c = coverage_counts(r)
    what = "this directory" if r.match == "directory" else "this file"
    lines = [f"{c['with_decision']} of {c['commits_touching']} commits that touched {what} in the "
             "window belong to a Decision."]
    if r.renames:
        lines.append(f"Counted with the commits under its {render.plural(len(r.renamed_files), 'other path')}, "
                     f"through {render.plural(len(r.renames), 'rename')} git recorded with identical content.")
    if c["only_through_other_thread"] or c["only_inferred"]:
        lines.append(f"Not counted: {c['only_through_other_thread']} that reach one only through "
                     f"another thread, {c['only_inferred']} only by inferred edges.")
    lines.extend(branch_statement(r))
    unknown = c["commits_files_not_in_clone"] + c["commits_files_not_read"]
    lines.append(f"Changed files unknown for {unknown} of the {c['graph_commits']} commits in the "
                 f"graph ({c['commits_files_not_in_clone']} not in the clone, "
                 f"{c['commits_files_not_read']} not read yet)"
                 + (", so the count above can be low." if unknown else "."))
    return lines


def gaps(r: Result) -> list[dict[str, str]]:
    codes = set()
    if r.refusal in ("path_not_in_history", "file_history_not_ingested"):
        codes.add(r.refusal)
    if r.history["ever_succeeded"] and r.history["last_pass_outcome"] != "ok":
        codes.add("file_history_stale")
    if r.history["not_in_clone"] or r.history["not_read"]:
        codes.add("commit_files_unknown")
    if r.count(None):
        codes.add("commits_without_decision")
    if r.count("other_thread"):
        codes.add("decision_only_through_other_thread")
    if r.count("inferred"):
        codes.add("inferred_only")
    codes.add("renames_exact_only")
    if r.rename_chain_cut:
        codes.add("rename_chain_cut")
    life = lifecycle(r)
    if life is not None and not life["created_in_window"]:
        codes.add("created_before_window")
    return [{"code": k, "detail": v} for k, v in GAPS.items() if k in codes]


def _commit_doc(t: Touch) -> dict[str, Any]:
    doc = contract.node_doc(t.node_id, "commit", t.sha, t.title, t.url)
    doc["committed_at"] = t.committed_at
    # `edge_id` is the `modifies` edge, so provenance lists the file edges this was built from.
    doc["changes"] = [{"file_node_id": fid, "change": ch, "edge_id": eid}
                      for fid, ch, eid in t.changes]
    doc["attribution"] = t.best
    return doc


def _file_doc(f: dict[str, Any]) -> dict[str, Any]:
    # Not `node_doc`'s `ref`/`external_id`: for a file both would be the path, and the path is
    # repository text, which the contract confines to `title` (rule 2).
    return {"node_id": f["node_id"], "type": "file", "external_id": None, "ref": "file",
            "url": f["url"], "title": f["path"]}


def _rename_doc(r: Result, x: Rename) -> dict[str, Any]:
    files = {f["node_id"]: f for f in r.files} | r.renamed_files
    # `edge_id` is the renamed_from edge, so provenance lists it.
    return {"edge_id": x.edge_id, "direction": x.direction, "hop": x.hop, "renamed_at": x.renamed_at,
            "evidence_tier": x.tier, "extractor": x.extractor, "label": RENAME_LABEL,
            "old_file": _file_doc(files[x.old_id]), "new_file": _file_doc(files[x.new_id]),
            "commit": contract.node_doc(x.commit_id, "commit", x.sha, None, x.url)}


def document(conn, r: Result, *, list_all: bool, quotes: str = "all",
             request: dict[str, Any]) -> dict[str, Any]:
    groups = []
    for g in r.groups:
        rep = g.representative
        facts = contract.read_facts(conn, g.answer)
        cand = Candidate(rep.node_id, "commit", rep.sha, rep.title, "path", 0.0)
        groups.append({
            "decision_node_id": g.decision_id,
            "attribution": g.attribution,
            "newest_touch_at": g.newest,
            "oldest_touch_at": min((t.committed_at for t in g.touches if t.committed_at), default=None),
            "commits": [_commit_doc(t) for t in g.touches],
            "result": contract.result_doc(cand, g.answer, facts, url=rep.url,
                                          conflicts=conflicts.detect(conn, g.answer)),
        })
    without = [t for t in r.touches if t.best is None]
    doc = {
        "schema_version": contract.SCHEMA_VERSION,
        "kind": "path",
        "query": r.query,
        "path": r.path,
        "match": r.match,
        "repository_text_fields": list(contract.REPOSITORY_TEXT_FIELDS),
        "files": [_file_doc(f) for f in r.files],
        "renames": [_rename_doc(r, x) for x in r.renames],
        "at_head": None if r.at_head is None else evidence_changes.head_doc(r.at_head),
        "lifecycle": lifecycle_doc(r),
        "found": bool(r.groups),
        "file_coverage": {
            **coverage_counts(r),
            "last_file_pass_at": r.history["last_pass_at"],
            "last_file_pass_outcome": r.history["last_pass_outcome"],
            "statement": coverage_statement(r) if r.files else [],
        },
        "decisions": groups,
        "without_decision": {
            "count": len(without),
            "listed": list_all,
            "commits": [_commit_doc(t) for t in without] if list_all else [],
        },
        "refusal": None if r.refusal is None else {"kind": r.refusal,
                                                   "message": REFUSALS[r.refusal]},
        "gaps": gaps(r),
        "caveats": [RENAMES_CAVEAT, ATTRIBUTION_CAVEAT],
    }
    if r.resolution is not None:
        # Only when a name was resolved (#207), so every existing document is byte-identical.
        doc["name_resolution"] = {"name": r.resolution["text"], "resolved_path": r.resolution["path"],
                                  "resolver": r.resolution["source"],
                                  "rule": r.resolution["rule"]}
    doc = contract.finish_from_db(conn, doc, quotes, request=request)
    # After, not before: finish_from_db computes coverage from `results`/`start`, which a path
    # document has neither of, so it falls back to "the only repository" and ignores --repo.
    doc["coverage"] = coverage.compute(conn, start_node_ids=[], repo_node_id=r.repo_node_id)
    return doc


def exit_code(r: Result) -> int:
    """0 for an answer or a refusal about a path the history holds; 1 when it holds no such path."""
    return 1 if r.refusal in ("path_not_in_history", "file_history_not_ingested") else 0


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------


_ATTRIBUTION_HEADING = {
    "own_thread": "Decisions behind the commits that touched it, newest first",
    "other_thread": "Reached only through another thread (that thread's reason, not counted)",
    "inferred": "Reached only by inferred edges (a lead, not a record; not counted)",
}


# How a listed commit reaches the group's Decision, when that differs from its own thread.
_ALSO = {"other_thread": "  (only through another thread)",
         "inferred": "  (only by inferred edges)"}


def _short(t: Touch) -> str:
    when = f"{t.committed_at:%Y-%m-%d}" if t.committed_at else "date unknown"
    return f"{trace.ref('commit', t.sha)}  {render.dim(when)}  {render.one_line(t.title)[:56]}"


def _event_line(e: "Event", paths: dict[int, str], titles: dict[int, str | None]) -> str:
    when = f"{e.at:%Y-%m-%d}" if e.at else "date unknown"
    title = render.one_line(e.touch.title)[:48] if e.touch else ""
    line = f"{render.dim(when)}  {trace.ref('commit', e.sha)}  {title}"
    if e.event == "renamed" and e.old_file_id is not None:
        line += render.dim(f"  from {render.one_line(paths.get(e.old_file_id, '?'))}")
    t = e.touch
    if t is None or t.best is None:
        return line + render.dim("  (no Decision)")
    names = [render.one_line(titles.get(d))[:40] for d in sorted(t.decisions) if titles.get(d)]
    how = {"own_thread": "", "other_thread": " only through another thread",
           "inferred": " only by inferred edges"}[t.best]
    tail = f"  → decision{how}: " + "; ".join(names) if names else f"  → a Decision{how}"
    return line + render.dim(tail)


def head_lines(check: dict[str, Any] | None, limit: int = 10) -> list[str]:
    """#180: what the clone's HEAD says about the matched paths. Flagged, never rewritten."""
    if check is None:
        return []
    if not check.get("checked"):
        return [render.dim(f"  at HEAD    not checked: {check['detail']}")]
    where = f"clone at {check['head'][:7]}, {check['head_committed_at'][:10]}"
    changed = [s for s in check["files"] if s.status != "present"]
    if not changed:
        return [render.dim(f"  at HEAD    still there  ({where})")]
    out = []
    for s in changed[:limit]:
        what = (f"moved to {render.one_line(s.moved_to)}" if s.moved_to
                else "no longer exists (deleted, or renamed with edits)")
        out.append(render.bold(f"  ! at HEAD  {render.one_line(s.path)} {what}") + render.dim(f"  ({where})"))
    if len(changed) > limit:
        out.append(render.dim(f"  ! at HEAD  {len(changed) - limit} more paths changed (see --format json)"))
    return out


def render_text(conn, r: Result, *, list_all: bool, verbose: bool = False, out=None) -> None:
    from . import query as query_module

    out = out or sys.stdout
    p = lambda s="": print(s, file=out)  # noqa: E731
    p(render.bold("Why does this path look the way it does?   ")
      + render.dim(repr(render.one_line(r.query))))
    p()
    if r.refusal in ("path_not_in_history", "file_history_not_ingested"):
        p(render.bold("  No answer — and that is a result, not a failure"))
        p()
        for line in _wrap(REFUSALS[r.refusal]):
            p(f"    {line}")
        p()
        if r.history["graph_commits"]:
            p(render.dim(f"    file passes: last {r.history['last_pass_outcome'] or 'never run'}; "
                         f"changed files read for {r.history['commits_read']} of "
                         f"{r.history['graph_commits']} commits in the graph"))
            p()
        return

    if r.match == "file":
        p(f"  file       {render.bold(render.one_line(r.files[0]['path']))}")
        if r.resolution is not None:
            p(render.dim(f"             named {render.one_line(r.resolution['text'])!r} by "
                         f"{r.resolution['source']}: {r.resolution['rule']}"))
    else:
        p(f"  directory  {render.bold(render.one_line(r.path) + '/')}  "
          f"{render.dim(render.plural(len(r.files), 'file') + ' under it in the history')}")
    paths = {f["node_id"]: f["path"] for f in r.files} | {k: v["path"] for k, v in r.renamed_files.items()}
    for x in r.renames:
        when = f"{x.renamed_at:%Y-%m-%d}"
        p(f"  renamed    {render.one_line(paths[x.old_id])} → {render.one_line(paths[x.new_id])}  "
          + render.dim(f"{when}  {trace.ref('commit', x.sha)}  ({RENAME_LABEL})"))
    for line in head_lines(r.at_head):
        p(line)
    p()
    life = lifecycle(r)
    if life is not None:
        titles = {g.decision_id: (g.answer.paths[0].ref(g.decision_id).title if g.answer.paths else None)
                  for g in r.groups}
        p(render.bold("  Lifecycle"))
        for line in lifecycle_statement(life):
            p(f"    {line}")
        for e in life["events"]:
            p(f"    {e.event:<8} " + _event_line(e, paths, titles))
        p()
    p(render.bold("  Coverage"))
    for line in coverage_statement(r):
        p(f"    {line}")
    if r.history["ever_succeeded"] and r.history["last_pass_outcome"] != "ok":
        p(render.bold(f"    ! {GAPS['file_history_stale']}"))
    p(render.dim(f"    {RENAMES_CAVEAT}"))
    p()

    if r.refusal in ("no_rationale_recorded", "only_off_default_branch"):
        p(render.bold("  No Decision — and that is a result, not a failure"
                      if r.refusal == "no_rationale_recorded"
                      else "  Only on pull request branches that never reached the default branch"))
        for line in _wrap(REFUSALS[r.refusal]):
            p(f"    {line}")
        p()

    heading = None
    for i, g in enumerate(r.groups, 1):
        if g.attribution != heading:
            heading = g.attribution
            p(render.bold(f"  {_ATTRIBUTION_HEADING[heading]}"))
            p()
        rep = g.representative
        others = [t for t in g.touches if t is not rep]
        title = g.answer.paths[0].ref(g.decision_id).title if g.answer.paths else None
        p(render.bold(f"  [{i}] decision  {render.one_line(title)[:72]}"))
        p(render.dim("      answered from    ") + _short(rep))
        for t in others:
            how = _ALSO.get(t.decisions[g.decision_id], "")
            p(render.dim("      also touched by  ") + _short(t) + (render.dim(how) if how else ""))
        p()
        annotations, statuses, links, bodies, reviewers = query_module._decision_facts(conn, g.answer)
        render.render(g.answer, annotations=annotations, statuses=statuses, links=links,
                      bodies=bodies, reviewers=reviewers, verbose=verbose, out=out,
                      conflicts=conflicts.detect(conn, g.answer))

    without = [t for t in r.touches if t.best is None]
    if without:
        p(render.bold(f"  {render.plural(len(without), 'commit')} touched it with no Decision: "
                      "no rationale recorded"))
        if list_all:
            for t in without:
                p(f"    {_short(t)}")
        else:
            p(render.dim("    `--all` lists them."))
        p()


def _wrap(text: str, width: int = 88) -> list[str]:
    import textwrap

    return textwrap.wrap(text, width)
