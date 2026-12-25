"""Where the record explains nothing: the most-changed files whose commits mostly reach no Decision
(issue #186). A `dg report` section. Coverage of the record, never of people.

For every file in the graph's file history, each commit that touched it is read the way
`dg query --path FILE` reads it, using the same functions:
- `path_query.touching_commits` over the file and the paths it had before or after an
  identical-content rename (`path_query.follow_renames`, time-windowed);
- `path_query.attribute`: the commit's own Why answer, classed `own_thread`, `other_thread`,
  `inferred` or none.
So the row for a file is the coverage line `dg query --path FILE` prints, and the test holds the
two to the same counts. The commit's answer is computed once and shared by every file it touched.

A directory row counts each commit once, however many of its files it touched, over the files
under it (renamed-in history included, as for a file).

Ranking: most commits without a Decision first, then most commits, then path. "Unexplained"
means the graph has no recorded rationale for it, not that none exists: the reason may be in a
commit message, a review comment, a chat or nobody's notes. No per-person breakdown, by rule.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from typing import Any

from . import path_query, reasoning

RULE = ("Each row counts the commits that touched the path in the ingested window, read exactly "
        "as `dg query --path` reads them: a commit belongs to a Decision only when its own Why "
        "answer reaches one without leaving its thread. Through another thread, or through an "
        "inferred link only, is counted apart and not as explained. Renames are followed where "
        "git recorded identical content. Ranked by commits without a Decision. It measures the "
        "record, not the code or the people who wrote it: \"without a Decision\" means nothing "
        "was recorded, not that there was no reason.")

KINDS = ("own_thread", "other_thread", "inferred")


@dataclass
class Row:
    path: str
    url: str | None
    commits: int
    with_decision: int
    only_through_other_thread: int
    only_inferred: int
    without_decision: int

    def doc(self) -> dict[str, Any]:
        return dict(self.__dict__)


def _row(path: str, touches, url: str | None = None) -> Row:
    best = [t.best for t in touches]
    return Row(path, url, len(best), best.count("own_thread"), best.count("other_thread"),
               best.count("inferred"), best.count(None))


def collect(conn, repo_node_id: int, *, limit: int = 15,
            max_depth: int = reasoning.DEFAULT_MAX_DEPTH) -> dict[str, Any]:
    history = path_query.file_history(conn, repo_node_id)
    if not history["ever_succeeded"] or history["last_pass_outcome"] != "ok":
        return {"computed": False, "rule": RULE,
                "detail": "No complete file pass in this database (#148), so which commits "
                          "touched which files is not known."}
    rows = conn.execute(
        "SELECT f.node_id, f.path, n.url FROM file f JOIN node n ON n.id = f.node_id "
        "WHERE n.repo_node_id = %s", (repo_node_id,)).fetchall()
    files = {r["node_id"]: r["path"] for r in rows}
    urls = {r["node_id"]: r["url"] for r in rows}
    touches = path_query.touching_commits(conn, list(files))
    touches, off_branch, branch_check = path_query.split_by_branch(conn, repo_node_id, touches)
    path_query.attribute(conn, touches, max_depth=max_depth, max_paths=None)
    by_id = {t.node_id: t for t in touches}
    direct: dict[int, set[int]] = {}
    for t in touches:
        for fid, _change, _edge in t.changes:
            direct.setdefault(fid, set()).add(t.node_id)

    renamed = {r["fid"] for r in conn.execute(
        "SELECT DISTINCT unnest(ARRAY[src_node_id, dst_node_id]) AS fid FROM edge "
        "WHERE edge_type = 'renamed_from' AND valid_to IS NULL AND retracted_at IS NULL").fetchall()}
    per_file: dict[int, set[int]] = {}
    for fid in files:
        ids = set(direct.get(fid, ()))
        if fid in renamed:
            _hops, windows, _cut = path_query.follow_renames(conn, [fid])
            for other, spans in windows.items():
                ids |= {c for c in direct.get(other, ())
                        if path_query._in_windows(by_id[c].committed_at, spans)}
        if ids:
            per_file[fid] = ids

    def ranked(rows):
        rows = [r for r in rows if r.commits]
        rows.sort(key=lambda r: (-r.without_decision, -r.commits, r.path))
        return rows

    file_rows = ranked(_row(files[f], [by_id[c] for c in ids], urls[f]) for f, ids in per_file.items())
    dirs: dict[str, set[int]] = {}
    for fid, ids in per_file.items():
        d = posixpath.dirname(files[fid])
        while d:
            dirs.setdefault(d, set()).update(ids)
            d = posixpath.dirname(d)
    dir_rows = ranked(_row(d + "/", [by_id[c] for c in ids]) for d, ids in dirs.items())
    return {
        "computed": True, "rule": RULE,
        "commits": len(touches),
        "commits_without_decision": sum(1 for t in touches if t.best is None),
        "files": [r.doc() for r in file_rows[:limit]], "files_total": len(file_rows),
        "directories": [r.doc() for r in dir_rows[:limit]], "directories_total": len(dir_rows),
        "commits_files_not_in_clone": history["not_in_clone"],
        "commits_files_not_read": history["not_read"],
        # #219: the same default-branch rule as `dg query --path`.
        "default_branch_checked": bool(branch_check.get("checked")),
        "commits_off_default_branch": len(off_branch),
    }
