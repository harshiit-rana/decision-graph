"""Why does this line look the way it does? `dg query --path FILE:LINE` (issue #179).

`git blame` names the commit that last changed the line, and that commit gets the ordinary Why
answer `dg query <sha>` gives it: a line is a start, nothing more (PRD §6).

Blame needs file contents, and TraceMind's own clone deliberately has none (#148, #149: blob-less,
nothing downloaded). So blame runs in a checkout the caller already has (`--checkout DIR`, default
the current directory), read-only, and against that checkout's committed HEAD, never its working
tree: uncommitted edits aren't anyone's recorded history, and blaming HEAD means no clean or
textconv filter ever runs. The command is `git blame --porcelain -w -M --no-textconv -L N,N HEAD
-- PATH`, plus `--ignore-revs-file .git-blame-ignore-revs` when the checkout has one (formatting
commits a project chose to skip).

What it refuses, with the commit named:
- `commit_not_in_graph`: blame named a commit the graph doesn't hold (older than the ingested
  window, on a branch never ingested, or the checkout is of another repository);
- `line_not_found`: the file has no such line at HEAD, or isn't tracked there.
A commit that is in the graph but reaches no Decision is not a refusal of this module: it is the
Why answer's own refusal, unchanged.

Squash and rebase merges: a squash commit on the default branch isn't in its pull request's
commit list, so it reaches the PR the way `dg query <sha>` already does, through the explicit
`(#N)` in its message. When the message names nothing, the answer refuses; nothing is guessed.
GitHub's `merge_commit_sha` would map it, but PRs are ingested from the issues endpoint, which
doesn't carry it (0 of 237 on flask).

The path is user input and repository text: it is confined to the checkout (no absolute path, no
`..` out of it, `GIT_LITERAL_PATHSPECS` so `*` is a character), sits only in `title` fields in the
JSON, and is printed through `render.one_line`.
"""

from __future__ import annotations

import os
import posixpath
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import conflicts, contract, coverage, gitclone, reasoning, render, trace
from .reasoning import Mode
from .retrieval import Candidate

_SPEC = re.compile(r"^(?P<path>.+):(?P<line>[0-9]+)$")
TIMEOUT = 60

REFUSALS = {
    "commit_not_in_graph": (
        "git blame names a commit the graph doesn't hold: it is older than the ingested window, "
        "on a branch that was never ingested, or the checkout is of another repository. Nothing "
        "is recorded about why it was made."
    ),
    "line_not_found": (
        "The file has no such line in the checkout's committed HEAD, or isn't tracked there."
    ),
}
BLAME_LABEL = ("git blame -w -M in the caller's checkout, at its committed HEAD; whitespace-only "
               "changes and moved lines are attributed to where the text came from")


class LineError(ValueError):
    """A sentence for an argument that can't be answered as given."""


@dataclass(frozen=True)
class Blame:
    sha: str
    original_path: str
    original_line: int
    head: str
    ignore_revs_file: bool


def parse_spec(text: str, line: int | None) -> tuple[str, int] | None:
    """(path, line), or None when this is a plain path. `--line` wins: with it, the path is
    taken literally even if it ends in `:N`."""
    if line is not None:
        path = text
    else:
        m = _SPEC.match(text)
        if not m:
            return None
        path, line = m["path"], int(m["line"])
    if line < 1:
        raise LineError("a line number starts at 1")
    return path, line


def confine(path: str) -> str:
    """The path as git should see it, relative to the checkout's root, or LineError."""
    p = path.replace("\\", "/") if "\\" in path and not os.path.sep == "/" else path
    if p.startswith("/") or re.match(r"^[A-Za-z]:", p):
        raise LineError("give the path relative to the repository root, such as src/flask/app.py")
    norm = posixpath.normpath(p)
    if norm in (".", "") or norm == ".." or norm.startswith("../"):
        raise LineError("the path must name a file inside the checkout")
    return norm


def _git(checkout: Path, *args: str) -> subprocess.CompletedProcess:
    env = gitclone.Clone._env()
    env["GIT_LITERAL_PATHSPECS"] = "1"
    cmd = ["git", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false",
           "-c", f"core.hooksPath={os.devnull}", "-C", str(checkout), *args]
    try:
        return subprocess.run(cmd, capture_output=True, env=env, timeout=TIMEOUT)
    except FileNotFoundError as exc:
        raise LineError("git is not installed; line-level why runs git blame") from exc
    except subprocess.TimeoutExpired as exc:
        raise LineError(f"git {args[0]} took over {TIMEOUT} s") from exc


def blame(checkout: str | os.PathLike, path: str, line: int) -> Blame | None:
    """Who last changed `line` of `path` at HEAD. None when there is no such line or file."""
    checkout = Path(checkout)
    top = _git(checkout, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise LineError(f"{checkout} is not inside a git checkout; pass --checkout DIR "
                        "(blame needs file contents, which TraceMind's own clone doesn't keep)")
    root = Path(top.stdout.decode("utf-8", "replace").strip())
    head = _git(root, "rev-parse", "--verify", "HEAD^{commit}")
    if head.returncode != 0:
        raise LineError("the checkout has no commits")
    args = ["blame", "--porcelain", "-w", "-M", "--no-textconv", "-L", f"{line},{line}"]
    ignore = (root / ".git-blame-ignore-revs").is_file()
    if ignore:
        args += ["--ignore-revs-file", str(root / ".git-blame-ignore-revs")]
    done = _git(root, *args, "HEAD", "--", path)
    if done.returncode != 0:
        return None  # no such path at HEAD, or fewer lines than asked; git's wording isn't kept
    lines = done.stdout.split(b"\n")
    first = lines[0].decode("ascii", "replace").split(" ")
    if len(first) < 3 or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", first[0]):
        raise LineError("unexpected git blame output")
    original = path
    for raw in lines[1:]:
        if raw.startswith(b"\t"):
            break  # the line's content: repository text, never read here
        if raw.startswith(b"filename "):
            original = gitclone.decode_path(raw[len(b"filename "):])
    return Blame(first[0], original, int(first[1]), head.stdout.decode().strip(), ignore)


@dataclass
class Result:
    query: str
    path: str
    line: int
    blame: Blame | None
    repo_node_id: int | None
    commit: dict[str, Any] | None
    answer: reasoning.Answer | None
    refusal: str | None


def query(conn, text: str, *, path: str, line: int, checkout, repo_node_id: int | None,
          max_depth: int, max_paths: int | None) -> Result:
    path = confine(path)
    b = blame(checkout, path, line)
    if repo_node_id is None:
        repo_node_id = coverage.single_repository(conn)
    if b is None:
        return Result(text, path, line, None, repo_node_id, None, None, "line_not_found")
    repo = "AND n.repo_node_id = %(repo)s" if repo_node_id is not None else ""
    commit = conn.execute(
        f"SELECT n.id, n.title, n.url, c.sha FROM commit c JOIN node n ON n.id = c.node_id "
        f"WHERE c.sha = %(sha)s {repo} ORDER BY n.id LIMIT 1",
        {"sha": b.sha, "repo": repo_node_id}).fetchone()
    if commit is None:
        return Result(text, path, line, b, repo_node_id, None, None, "commit_not_in_graph")
    answer = reasoning.reason(conn, commit["id"], Mode.WHY, max_depth=max_depth, max_paths=max_paths)
    return Result(text, path, line, b, repo_node_id, dict(commit), answer, None)


def exit_code(r: Result) -> int:
    if r.refusal is not None:
        return 1
    return 0 if r.answer is not None and r.answer.found else 1


def _file(title: str) -> dict[str, Any]:
    return {"type": "file", "external_id": None, "ref": "file", "title": title}


def document(conn, r: Result, *, quotes: str = "all", request: dict[str, Any]) -> dict[str, Any]:
    result = None
    if r.answer is not None:
        c = r.commit
        cand = Candidate(c["id"], "commit", c["sha"], c["title"], "line", 0.0)
        facts = contract.read_facts(conn, r.answer)
        closure = None if r.answer.found else trace.closure_fact(conn, c["id"])
        result = contract.result_doc(cand, r.answer, facts, closure=closure, url=c["url"],
                                     conflicts=conflicts.detect(conn, r.answer))
    b = r.blame
    doc = {
        "schema_version": contract.SCHEMA_VERSION,
        "kind": "line",
        "query": r.query,
        "repository_text_fields": list(contract.REPOSITORY_TEXT_FIELDS),
        "line": {
            "file": _file(r.path),
            "line": r.line,
            "commit_sha": b.sha if b else None,
            "original_file": _file(b.original_path) if b else None,
            "original_line": b.original_line if b else None,
            "checkout_head": b.head if b else None,
            "ignore_revs_file": b.ignore_revs_file if b else False,
            "label": BLAME_LABEL,
        },
        "found": bool(r.answer is not None and r.answer.found),
        "result": result,
        "refusal": None if r.refusal is None else {"kind": r.refusal, "message": REFUSALS[r.refusal]},
    }
    doc = contract.finish_from_db(conn, doc, quotes, request=request)
    start = [r.commit["id"]] if r.commit else []
    doc["coverage"] = coverage.compute(conn, start_node_ids=start, repo_node_id=r.repo_node_id)
    return doc


def render_text(conn, r: Result, *, verbose: bool = False, out=None) -> None:
    from . import query as query_module

    out = out or sys.stdout
    p = lambda s="": print(s, file=out)  # noqa: E731
    p(render.bold("Why does this line look the way it does?   ")
      + render.dim(repr(render.one_line(r.query))))
    p()
    where = f"{render.one_line(r.path)}:{r.line}"
    if r.refusal == "line_not_found":
        p(f"  line       {render.bold(where)}")
        p()
        p(render.bold("  No answer — and that is a result, not a failure"))
        p(f"    {REFUSALS[r.refusal]}")
        p()
        return
    b = r.blame
    p(f"  line       {render.bold(where)}  " + render.dim(f"last changed by {trace.ref('commit', b.sha)}"))
    if b.original_path != r.path or b.original_line != r.line:
        p(render.dim(f"             (it was line {b.original_line} of "
                     f"{render.one_line(b.original_path)} in that commit)"))
    p(render.dim(f"             {BLAME_LABEL}"))
    p(render.dim(f"             checkout HEAD {trace.ref('commit', b.head)}"
                 + ("; .git-blame-ignore-revs honoured" if b.ignore_revs_file else "")))
    p()
    if r.refusal == "commit_not_in_graph":
        p(render.bold(f"  No answer for {trace.ref('commit', b.sha)} — and that is a result, not a failure"))
        p(f"    {REFUSALS[r.refusal]}")
        p()
        return
    annotations, statuses, links, bodies, reviewers = query_module._decision_facts(conn, r.answer)
    render.render(r.answer, annotations=annotations, statuses=statuses, links=links, bodies=bodies,
                  reviewers=reviewers, verbose=verbose, out=out,
                  conflicts=conflicts.detect(conn, r.answer))
