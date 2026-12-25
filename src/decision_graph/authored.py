"""Authored surviving lines: who wrote the lines a file has now (issue #189).

`dg query --path FILE --authored` adds this as its own section. It is a separate signal from the
review and Decision evidence the rest of the answer carries, and it is never combined with them:
there is no score, weight or ranking anywhere in this module, only line counts per GitHub login.
Tools that blend authorship and review into one "expert" number hide which of the two carried it.

How a line gets a login (two rules, each counted on its own):
1. `git blame` at the checkout's committed HEAD names the commit that last changed the line. If
   the graph holds that commit and GitHub recorded its author's account (the explicit `created`
   edge from the `commit_author` extractor), that login.
2. Otherwise the commit's own author email (`%ae`, so `.mailmap` is not applied) is compared with
   the author emails of commits the graph holds. If every such graph commit that GitHub mapped to
   an account names the same login, that login, counted as `lines_via_identity`. Two or more
   logins for one email is ambiguous, and those lines stay unmapped.
Anything else is unmapped: counted in lines and in distinct git identities (author emails), never
dropped, and never shown. Emails are personal data, so no email or git author name is printed or
put in the JSON; only logins, which GitHub publishes, are.

Bots are counted apart from people by the existing rule (`report.is_bot`: a `[bot]` login).

Blame needs file contents and TraceMind's own clone is blob-less (#148), where blame would fetch
every blob over the network. So, as for `--path FILE:LINE` (#179, `line_query.py`), blame runs in
the caller's checkout (`--checkout DIR`, default the current directory), read-only, against HEAD,
with `-w -M --no-textconv` and the checkout's `.git-blame-ignore-revs` when it has one.

Not computed, with the reason:
- `not_a_file`: the path is a directory at HEAD (one file at a time; a directory isn't summed);
- `not_at_head`: the checkout's HEAD has no such file;
- `shallow_checkout`: a shallow clone credits every older line to its boundary commit;
- `checkout_not_this_repository`: none of the graph's newest commits for this repository is in
  the checkout, so the identity rule could credit people for another repository's lines.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import gitclone, line_query, render
from .report import is_bot

LABEL = (
    "Authored surviving lines: git blame -w -M at the checkout's committed HEAD, ignoring the revs "
    "in .git-blame-ignore-revs when the checkout has one. A separate signal: it is never combined "
    "with reviews or Decision evidence, and no score is computed from it."
)
IDENTITY_RULE = (
    "A line whose commit the graph doesn't hold, or holds without a GitHub account, is credited "
    "to a login only when its commit's author email belongs, in the graph, to commits GitHub "
    "mapped to exactly that one login."
)
REASONS = {
    "not_a_file": "this path is a directory, and lines are counted one file at a time",
    "not_at_head": "the checkout's committed HEAD has no such file",
    "shallow_checkout": ("the checkout is a shallow clone, where blame credits every older line "
                         "to the boundary commit"),
    "checkout_not_this_repository": ("none of the graph's newest commits for this repository is "
                                     "in the checkout"),
}
# How many of the graph's newest commits are looked for in the checkout before blaming it.
PROBE = 50
_HEADER = re.compile(rb"^([0-9a-f]{40}(?:[0-9a-f]{24})?) [0-9]+ [0-9]+(?: [0-9]+)?$")

DIRECT_SQL = """
SELECT c.sha, array_agg(DISTINCT p.title) FILTER (WHERE p.id IS NOT NULL) AS logins
FROM commit c
JOIN node n ON n.id = c.node_id
LEFT JOIN edge e ON e.dst_node_id = c.node_id AND e.edge_type = 'created'
                AND e.extractor = 'commit_author'
                AND e.valid_to IS NULL AND e.retracted_at IS NULL
LEFT JOIN node p ON p.id = e.src_node_id AND p.node_type = 'person'
WHERE c.sha = ANY(%(shas)s) AND n.repo_node_id = %(repo)s
GROUP BY c.sha
"""

# Emails are compared here, in the database, and never returned: only the login comes back.
IDENTITY_SQL = """
SELECT lower(n.raw->'commit'->'author'->>'email') AS email,
       array_agg(DISTINCT p.title) AS logins
FROM commit c
JOIN node n ON n.id = c.node_id
JOIN edge e ON e.dst_node_id = c.node_id AND e.edge_type = 'created'
           AND e.extractor = 'commit_author'
           AND e.valid_to IS NULL AND e.retracted_at IS NULL
JOIN node p ON p.id = e.src_node_id AND p.node_type = 'person'
WHERE n.repo_node_id = %(repo)s
  AND lower(n.raw->'commit'->'author'->>'email') = ANY(%(emails)s)
GROUP BY 1
"""

PROBE_SQL = """
SELECT c.sha FROM commit c JOIN node n ON n.id = c.node_id
WHERE n.repo_node_id = %(repo)s
ORDER BY c.committed_at DESC NULLS LAST, c.sha LIMIT %(n)s
"""


@dataclass(frozen=True)
class Blamed:
    head: str
    ignore_revs_file: bool
    lines: dict[str, int]          # commit sha -> surviving lines at HEAD
    emails: dict[str, str]         # commit sha -> lowercased author email (never output)


@dataclass
class Authored:
    computed: bool
    reason: str | None
    head: str | None = None
    ignore_revs_file: bool = False
    total: int = 0
    people: list[dict[str, Any]] = field(default_factory=list)
    bots: list[dict[str, Any]] = field(default_factory=list)
    unmapped_lines: int = 0
    unmapped_identities: int = 0
    unmapped_lines_commit_not_in_graph: int = 0


def _root(checkout) -> Path:
    top = line_query._git(Path(checkout), "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise line_query.LineError(
            f"{checkout} is not inside a git checkout; pass --checkout DIR (blame needs file "
            "contents, which TraceMind's own clone doesn't keep)")
    return Path(top.stdout.decode("utf-8", "replace").strip())


def blame_file(root: Path, path: str) -> Blamed | str:
    """Surviving lines per commit for `path` at HEAD, or the reason it can't be counted."""
    head = line_query._git(root, "rev-parse", "--verify", "HEAD^{commit}")
    if head.returncode != 0:
        raise line_query.LineError("the checkout has no commits")
    shallow = line_query._git(root, "rev-parse", "--is-shallow-repository")
    if shallow.stdout.strip() == b"true":
        return "shallow_checkout"
    kind = line_query._git(root, "cat-file", "-t", f"HEAD:{path}")
    if kind.returncode != 0:
        return "not_at_head"
    if kind.stdout.strip() != b"blob":
        return "not_a_file"
    args = ["blame", "--porcelain", "-w", "-M", "--no-textconv"]
    ignore = (root / ".git-blame-ignore-revs").is_file()
    if ignore:
        args += ["--ignore-revs-file", str(root / ".git-blame-ignore-revs")]
    done = line_query._git(root, *args, "HEAD", "--", path)
    if done.returncode != 0:
        raise line_query.LineError("git blame failed on that file")
    lines: Counter[str] = Counter()
    for raw in done.stdout.split(b"\n"):
        if raw.startswith(b"\t"):
            continue  # the line's content: repository text, never read here
        m = _HEADER.match(raw)
        if m:
            lines[m[1].decode("ascii")] += 1
    emails: dict[str, str] = {}
    if lines:
        # %ae, not %aE: the email as committed, which is what GitHub saw, without .mailmap.
        log = line_query._git(root, "-c", "log.showSignature=false", "log", "--no-walk=unsorted",
                              "--format=%H%x00%ae", *sorted(lines))
        if log.returncode != 0:
            raise line_query.LineError("git log failed reading the blamed commits")
        for row in log.stdout.split(b"\n"):
            sha, sep, mail = row.partition(b"\x00")
            if sep:
                emails[sha.decode("ascii")] = mail.decode("utf-8", "replace").strip().lower()
    return Blamed(head.stdout.decode().strip(), ignore, dict(lines), emails)


def _probe(conn, root: Path, repo_node_id: int) -> bool:
    """Is any of the graph's newest commits for this repository in the checkout?"""
    shas = [r["sha"] for r in conn.execute(PROBE_SQL, {"repo": repo_node_id, "n": PROBE}).fetchall()]
    if not shas:
        return False
    cmd = ["git", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
           "-C", str(root), "cat-file", "--batch-check"]
    try:
        out = subprocess.run(cmd, input=("\n".join(shas) + "\n").encode(), capture_output=True,
                             env=gitclone.Clone._env(), timeout=line_query.TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise line_query.LineError(f"git cat-file took over {line_query.TIMEOUT} s") from exc
    return any(row.strip() and not row.endswith(b" missing") for row in out.stdout.split(b"\n"))


def compute(conn, *, checkout, path: str, repo_node_id: int | None) -> Authored:
    """The authored section for one file. Raises line_query.LineError for an unusable checkout."""
    from . import coverage

    path = line_query.confine(path)
    root = _root(checkout)
    if repo_node_id is None:
        repo_node_id = coverage.single_repository(conn)
    blamed = blame_file(root, path)
    if isinstance(blamed, str):
        return Authored(False, blamed)
    if repo_node_id is None or not _probe(conn, root, repo_node_id):
        return Authored(False, "checkout_not_this_repository", blamed.head, blamed.ignore_revs_file)

    shas = sorted(blamed.lines)
    direct = {r["sha"]: (r["logins"] or []) for r in conn.execute(
        DIRECT_SQL, {"shas": shas, "repo": repo_node_id}).fetchall()}
    emails = sorted({e for e in blamed.emails.values() if e})
    by_email = {r["email"]: r["logins"] for r in conn.execute(
        IDENTITY_SQL, {"emails": emails, "repo": repo_node_id}).fetchall()} if emails else {}

    lines: Counter[str] = Counter()
    via: Counter[str] = Counter()
    unmapped_lines = unmapped_not_in_graph = 0
    unmapped_ids: set[str] = set()
    for sha in shas:
        n = blamed.lines[sha]
        logins = direct.get(sha, [])
        if len(logins) == 1:
            lines[logins[0]] += n
            continue
        email = blamed.emails.get(sha) or ""
        known = by_email.get(email, []) if email else []
        if len(logins) == 0 and len(known) == 1:
            lines[known[0]] += n
            via[known[0]] += n
            continue
        unmapped_lines += n
        if sha not in direct:
            unmapped_not_in_graph += n
        unmapped_ids.add(email or f"no-email:{sha}")

    rows = sorted(({"login": login, "lines": n, "lines_via_identity": via[login]}
                   for login, n in lines.items()), key=lambda r: (-r["lines"], r["login"]))
    return Authored(
        True, None, blamed.head, blamed.ignore_revs_file, sum(blamed.lines.values()),
        people=[r for r in rows if not is_bot(r["login"])],
        bots=[r for r in rows if is_bot(r["login"])],
        unmapped_lines=unmapped_lines, unmapped_identities=len(unmapped_ids),
        unmapped_lines_commit_not_in_graph=unmapped_not_in_graph,
    )


def statement(a: Authored) -> list[str]:
    """Fixed sentences with numbers. Logins only; no repository text, no email, no git name."""
    if not a.computed:
        return [f"Authored lines not counted: {REASONS[a.reason]}."]
    out = [f"{render.plural(a.total, 'line')} at HEAD."]
    for r in a.people:
        extra = f" ({r['lines_via_identity']} through the identity rule)" if r["lines_via_identity"] else ""
        out.append(f"{render.safe(r['login'])} authored {render.plural(r['lines'], 'surviving line')}{extra}.")
    if a.bots:
        out.append("Counted apart from people (bots): " + ", ".join(
            f"{render.safe(r['login'])} {render.plural(r['lines'], 'line')}" for r in a.bots) + ".")
    out.append(
        f"Unmapped: {render.plural(a.unmapped_lines, 'line')} from "
        f"{a.unmapped_identities} git {'identity' if a.unmapped_identities == 1 else 'identities'} that map to no "
        f"GitHub login ({a.unmapped_lines_commit_not_in_graph} of those lines come from commits "
        "the graph doesn't hold). Their names and emails are not shown.")
    return out


def doc(a: Authored) -> dict[str, Any]:
    return {
        "computed": a.computed,
        "reason": a.reason,
        "label": LABEL,
        "rule": IDENTITY_RULE,
        "checkout_head": a.head,
        "ignore_revs_file": a.ignore_revs_file,
        "lines": a.total,
        "people": [dict(r) for r in a.people],
        "bots": [dict(r) for r in a.bots],
        "unmapped": {
            "lines": a.unmapped_lines,
            "identities": a.unmapped_identities,
            "lines_commit_not_in_graph": a.unmapped_lines_commit_not_in_graph,
        },
        "statement": statement(a),
    }


def render_lines(a: Authored) -> list[str]:
    """The text section: a heading, the label, then the sentences."""
    from . import trace

    out = [render.bold("  Authored surviving lines (a separate signal, never combined with reviews)")]
    out.append(render.dim("    " + LABEL))
    if a.computed:
        out.append(render.dim(f"    checkout HEAD {trace.ref('commit', a.head)}"
                              + ("; .git-blame-ignore-revs honoured" if a.ignore_revs_file else "")))
    out += [f"    {s}" for s in statement(a)]
    if a.computed and any(r["lines_via_identity"] for r in a.people + a.bots):
        out.append(render.dim("    " + IDENTITY_RULE))
    return out
