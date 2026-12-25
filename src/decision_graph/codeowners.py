r"""CODEOWNERS: parse a file, match a path to the rule that governs it, and say who that rule names
(issue #152). One implementation: the extractor records lines with `parse`, and every answer that
names an owner (the #178 manifest, `dg query --path FILE --owners`) resolves through `governing`.

GITHUB'S SEMANTICS, as documented in "About code owners" (docs.github.com, Repositories >
Customizing your repository > About code owners; read 2026-12-25):

- Location: "create a new file called `CODEOWNERS` in the `.github/`, root, or `docs/` directory of
  the repository"; "If `CODEOWNERS` files exist in more than one of those locations, GitHub will
  search for them in that order and use the first one it finds." (`LOCATIONS`)
- "CODEOWNERS files must be under 3 MB in size." A larger file is not loaded. (`MAX_BYTES`)
- "A CODEOWNERS file uses a pattern that follows most of the same rules used in gitignore files."
- "CODEOWNERS paths are case sensitive, because GitHub uses a case sensitive file system."
- "If any line in your CODEOWNERS file contains invalid syntax, that line will be skipped." Skipped
  lines are recorded with a reason, never matched, and counted in every answer.
- Gitignore rules that do NOT work in CODEOWNERS: escaping a pattern starting with `#` using `\`;
  `!` negation; `[ ]` character ranges. What GitHub does with such a line instead is not
  documented, so each is recorded as skipped (`escaped_hash_unsupported`, `negation_unsupported`,
  `character_range_unsupported`) and the answer says rules were skipped: no owner is guessed.
- From the documented example file: "Order is important; the last matching pattern takes the most
  precedence." A pattern with no owners (`/apps/github` after `/apps/ @octocat`) leaves the files it
  matches with no code owner: un-assignment (`unassigned`), which is different from no rule
  matching at all (`no_rule_matches`).
- From the same example: `docs/*` "will match files like `docs/getting-started.md` but not further
  nested files like `docs/build-app/troubleshooting.md`", `apps/` matches "any file in an apps
  directory anywhere", `/build/logs/` the root's build/logs "and any of its subdirectories",
  `**/logs` "any file in a `/logs` directory such as `/build/logs`, `/scripts/logs`, and
  `/deeply/nested/logs`", and an inline comment follows owners (`@js-owner #This is an inline
  comment.`).
- "For code owners to receive review requests, the CODEOWNERS file must be on the base branch of
  the pull request." TraceMind reads the file once per ingestion, from the default branch through
  the contents API; that revision (path + blob sha + when it was read) is the only one recorded,
  and every answer names it.

MATCHING (gitignore rules as GitHub's example constrains them):
- a pattern with a `/` at the start or in the middle is anchored to the repository root; otherwise
  it matches at any depth;
- a trailing `/` matches only a directory, so only files under it;
- `*` matches anything but `/`, `?` one character but `/`; `\x` is the literal x;
- `**` as a whole segment: leading `**/` any depth, `/**/` zero or more directories, trailing
  `/**` everything inside; any other run of `*` is one `*`;
- a pattern also matches every file under a directory it matches, except an anchored pattern
  whose last segment has a wildcard (`docs/*`), which matches one level only, as the example says.
  That exception is read from GitHub's example, not from a stated rule.

Tokens are split on unescaped whitespace; `#` at the start of a line or after whitespace starts a
comment. An owner is `@login`, `@org/team`, or an email address. Email owners are counted, never
output (GitHub maps them to accounts; TraceMind can't). GitHub also drops an owner who lacks write
access; that is not checked here, and every resolved answer says so.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

LOCATIONS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
MAX_BYTES = 3 * 1024 * 1024
RULE_FORMAT = 2  # node.raw marker: lines recorded by this parser (un-assigning lines included)

_LOGIN = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
USER_RE = re.compile(rf"@({_LOGIN})")
TEAM_RE = re.compile(rf"@({_LOGIN})/([A-Za-z0-9_.-]+)")
EMAIL_RE = re.compile(r"[^@\s/]+@[^@\s/]+\.[^@\s/]+")

SKIP_REASONS = {
    "negation_unsupported": "`!` negation does not work in CODEOWNERS.",
    "character_range_unsupported": "`[ ]` character ranges do not work in CODEOWNERS.",
    "escaped_hash_unsupported": "Escaping a leading `#` with `\\` does not work in CODEOWNERS.",
    "invalid_owner": "An owner is not @login, @org/team or an email address.",
    "invalid_pattern": "The pattern matches no path.",
}


class Unsupported(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Line:
    """One rule line. `owners` keeps tokens without the leading @; `skipped` names why GitHub
    would skip the line (then it never matches)."""
    line_number: int
    pattern: str
    owners: list[str] = field(default_factory=list)
    skipped: str | None = None

    @property
    def email_owners(self) -> int:
        return sum(1 for o in self.owners if is_email(o))


def is_email(owner: str) -> bool:
    return "@" in owner and "/" not in owner


def _tokens(raw: str) -> list[str]:
    """Split on unescaped whitespace, stopping at a comment. Backslashes are kept, for `compile`."""
    out: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and i + 1 < len(raw):
            cur.append(raw[i:i + 2])
            i += 2
            continue
        if ch.isspace():
            if cur:
                out.append("".join(cur))
                cur = []
        elif ch == "#" and not cur:
            break
        else:
            cur.append(ch)
        i += 1
    if cur:
        out.append("".join(cur))
    return out


def _owner(token: str) -> str | None:
    if TEAM_RE.fullmatch(token) or USER_RE.fullmatch(token):
        return token[1:]
    if not token.startswith("@") and EMAIL_RE.fullmatch(token):
        return token
    return None


def parse(text: str) -> list[Line]:
    """Every rule line, in file order: blank and comment lines dropped, lines GitHub would skip
    kept with `skipped` set, and a pattern with no owners kept (it un-assigns)."""
    lines: list[Line] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if stripped.startswith("\\#"):
            lines.append(Line(lineno, stripped.split()[0], [], "escaped_hash_unsupported"))
            continue
        toks = _tokens(raw)
        if not toks:
            continue
        pattern, rest = toks[0], toks[1:]
        owners = [_owner(t) for t in rest]
        line = Line(lineno, pattern, [o for o in owners if o is not None])
        if any(o is None for o in owners):
            line.owners = []
            line.skipped = "invalid_owner"
        else:
            try:
                compile_pattern(pattern)
            except Unsupported as exc:
                line.skipped = exc.reason
        lines.append(line)
    return lines


def _has_unescaped(pattern: str, chars: str) -> bool:
    i = 0
    while i < len(pattern):
        if pattern[i] == "\\":
            i += 2
            continue
        if pattern[i] in chars:
            return True
        i += 1
    return False


def _segment(seg: str) -> tuple[str, bool]:
    """(regex, has_wildcard) for one path segment that is not exactly `**`."""
    out: list[str] = []
    wild = False
    i = 0
    while i < len(seg):
        ch = seg[i]
        if ch == "\\" and i + 1 < len(seg):
            out.append(re.escape(seg[i + 1]))
            i += 2
            continue
        if ch == "*":
            while i + 1 < len(seg) and seg[i + 1] == "*":
                i += 1
            out.append("[^/]*")
            wild = True
        elif ch == "?":
            out.append("[^/]")
            wild = True
        else:
            out.append(re.escape(ch))
        i += 1
    return "".join(out), wild


def compile_pattern(pattern: str) -> re.Pattern[str]:
    """The regex a repository-relative file path (no leading `/`) must fully match."""
    if pattern.startswith("!"):
        raise Unsupported("negation_unsupported")
    if _has_unescaped(pattern, "[]"):
        raise Unsupported("character_range_unsupported")
    body = pattern
    dir_only = body.endswith("/") and not body.endswith("\\/")
    if dir_only:
        body = body.rstrip("/")
    anchored = body.startswith("/")
    body = body.lstrip("/")
    if not body:
        raise Unsupported("invalid_pattern")
    segs = body.split("/")
    if any(s == "" for s in segs):
        raise Unsupported("invalid_pattern")
    anchored = anchored or len(segs) > 1
    parts = ["^"]
    if not anchored:
        parts.append("(?:.*/)?")
    last_wild = False
    for i, seg in enumerate(segs):
        last = i == len(segs) - 1
        if seg == "**":
            parts.append(".+" if last else "(?:.*/)?")
            continue
        rx, wild = _segment(seg)
        parts.append(rx)
        if not last:
            parts.append("/")
        last_wild = wild
    if dir_only:
        parts.append("/.+" if segs[-1] != "**" else "")
    elif segs[-1] == "**" or (anchored and last_wild):
        pass  # everything inside already, or one level only (`docs/*`)
    else:
        parts.append("(?:/.*)?")
    parts.append("$")
    return re.compile("".join(parts))


@dataclass
class Rule:
    line_number: int
    pattern: str
    regex: re.Pattern[str] | None
    owners: list[str] = field(default_factory=list)  # names shown: logins and org/team
    unnamed_owners: int = 0  # email owners: counted, never shown
    skipped: str | None = None
    node_id: int | None = None


def rules_from(lines: list[Line]) -> list[Rule]:
    """Precompiled rules from parsed lines (standalone, no database)."""
    out = []
    for ln in lines:
        rx = None if ln.skipped else compile_pattern(ln.pattern)
        out.append(Rule(ln.line_number, ln.pattern, rx,
                        sorted(o for o in ln.owners if not is_email(o)),
                        ln.email_owners, ln.skipped))
    return out


def governing(rules: list[Rule], path: str) -> Rule | None:
    """The last rule that matches `path`; skipped lines never match."""
    path = path.lstrip("/")
    for rule in reversed(rules):
        if rule.regex is not None and rule.regex.match(path):
            return rule
    return None


def status(rule: Rule | None) -> str:
    if rule is None:
        return "no_rule_matches"
    return "owned" if (rule.owners or rule.unnamed_owners) else "unassigned"


# ---------------------------------------------------------------------------
# What the graph recorded
# ---------------------------------------------------------------------------

REASONS = {
    "owners_resolved": "Each path is matched to the last CODEOWNERS rule that matches it, in the "
    "revision named in `revision`. GitHub also drops an owner without write access; that is not "
    "checked.",
    "no_codeowners_recorded": "No CODEOWNERS rule is recorded for this repository, so no owner "
    "is named. That is not a statement that nobody owns the path.",
    "codeowners_read_by_old_parser": "The CODEOWNERS rules recorded were read before #152, when a "
    "line with no owners (which un-assigns) was not recorded, so no owner is named. Ingesting the "
    "`codeowners` resource again records them.",
    "codeowners_revisions_mixed": "The CODEOWNERS rules recorded come from more than one revision, "
    "so no owner is named.",
}


@dataclass
class Recorded:
    reason: str
    rules: list[Rule] = field(default_factory=list)
    source_path: str | None = None
    blob_sha: str | None = None
    read_at: datetime | None = None


def recorded(conn, repo_node_id: int | None) -> Recorded:
    """The rule set in force as last read: scope rows of this repository not superseded by a
    later read. Owners come from the current `owns` edges into each row."""
    if repo_node_id is None:
        return Recorded("no_codeowners_recorded")
    rows = conn.execute(
        """
        SELECT n.id, n.raw, n.last_polled_at, c.path_pattern, c.source_path, c.source_sha,
               c.line_number
          FROM node n JOIN codeowners_scope c ON c.node_id = n.id
         WHERE n.repo_node_id = %s AND n.node_type = 'codeowners_scope'
           AND COALESCE(n.raw ->> 'superseded', 'false') <> 'true'
         ORDER BY c.line_number, n.id
        """, (repo_node_id,)).fetchall()
    if not rows:
        return Recorded("no_codeowners_recorded")
    if any(not isinstance(r["raw"], dict) or r["raw"].get("rule_format") != RULE_FORMAT
           for r in rows):
        return Recorded("codeowners_read_by_old_parser")
    revisions = {(r["source_path"], r["source_sha"]) for r in rows}
    if len(revisions) != 1:
        return Recorded("codeowners_revisions_mixed")
    (source_path, blob_sha), = revisions
    owner_rows = conn.execute(
        """
        SELECT e.dst_node_id AS scope_id, o.node_type::text AS kind, o.title, o.external_id
          FROM edge e JOIN node o ON o.id = e.src_node_id
         WHERE e.edge_type = 'owns' AND e.dst_node_id = ANY(%s)
           AND e.valid_to IS NULL AND e.retracted_at IS NULL
        """, ([r["id"] for r in rows],)).fetchall()
    names: dict[int, set[str]] = {}
    for o in owner_rows:
        names.setdefault(o["scope_id"], set()).add(
            o["external_id"] if o["kind"] == "team" else (o["title"] or o["external_id"]))
    rules = []
    for r in rows:
        raw = r["raw"]
        skipped = raw.get("skipped")
        rx = None
        if not skipped:
            try:
                rx = compile_pattern(r["path_pattern"])
            except Unsupported as exc:
                skipped = exc.reason
        rules.append(Rule(r["line_number"], r["path_pattern"], rx,
                          sorted(names.get(r["id"], ())), int(raw.get("email_owners") or 0),
                          skipped, r["id"]))
    return Recorded("owners_resolved", rules, source_path, blob_sha,
                    max(r["last_polled_at"] for r in rows))


# ---------------------------------------------------------------------------
# When the recorded revision was in force (TraceMind's clone, if there is one)
# ---------------------------------------------------------------------------


@dataclass
class History:
    checked: bool
    reason: str | None = None
    detail: str | None = None
    head: str | None = None
    # oldest first: (committed_at, commit sha, the file GitHub would use then: (path, blob) | None)
    states: list[tuple[datetime, str, tuple[str, str] | None]] = field(default_factory=list)

    def in_force_at(self, when: datetime | None) -> tuple[str, str] | None | bool:
        """The CODEOWNERS file on the default branch at `when`; False when it can't be said."""
        if not self.checked or when is None:
            return False
        found: tuple[str, str] | None = None
        seen = False
        for at, _sha, state in self.states:
            if at <= when:
                found, seen = state, True
        return found if seen else None


def _first_found(state: dict[str, str]) -> tuple[str, str] | None:
    for loc in LOCATIONS:
        if loc in state:
            return loc, state[loc]
    return None


def history(conn, repo_node_id: int | None) -> History:
    """How the CODEOWNERS files changed along the clone's HEAD, first parent only. Tree diffs
    only: no file content is read, so the blob-less clone suffices."""
    from . import gitclone

    row = conn.execute("SELECT external_id FROM node WHERE id = %s AND node_type = 'repository'",
                       (repo_node_id,)).fetchone() if repo_node_id is not None else None
    name = (row["external_id"] if row else "") or ""
    if name.count("/") != 1:
        return History(False, "no_clone", "The repository isn't named, so no clone was read.")
    try:
        path = gitclone.clone_path(gitclone.default_clone_dir(), *name.split("/"))
    except gitclone.CloneError as exc:
        return History(False, "no_clone", str(exc))
    if not path.exists():
        return History(False, "no_clone", "TraceMind has no clone of this repository here, so "
                       "when the recorded CODEOWNERS revision was in force was not checked.")
    clone = gitclone.Clone(path, "")
    try:
        head = clone.git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        out = clone.git("log", "--first-parent", "--diff-merges=first-parent", "--no-renames",
                        "--raw", "--no-abbrev", "--reverse", "--format=%x00%H %cI", head,
                        "--", *LOCATIONS).decode("utf-8", "replace")
    except gitclone.CloneError as exc:
        return History(False, "clone_unreadable", str(exc))
    state: dict[str, str] = {}
    states = []
    for chunk in out.split("\0")[1:]:
        lines = chunk.strip("\n").splitlines()
        if not lines:
            continue
        sha, when = lines[0].split(" ", 1)
        for ln in lines[1:]:
            if not ln.startswith(":") or "\t" not in ln:
                continue
            meta, p = ln.split("\t", 1)
            new_blob = meta.split()[3]
            if set(new_blob) == {"0"}:
                state.pop(p, None)
            else:
                state[p] = new_blob
        states.append((datetime.fromisoformat(when), sha, _first_found(state)))
    return History(True, head=head, states=states)


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t else None


def revision_doc(rec: Recorded, hist: History,
                 commit_times: list[datetime | None]) -> dict[str, Any]:
    """Which revision answered, and whether it was the one in force at HEAD and when each given
    commit was made. Counts only; a commit made under another revision is not answered for."""
    mine = (rec.source_path, rec.blob_sha)
    doc: dict[str, Any] = {"source_path": rec.source_path, "blob_sha": rec.blob_sha,
                           "read_at": _iso(rec.read_at), "checked": hist.checked}
    if not hist.checked:
        doc.update({"reason": hist.reason, "detail": hist.detail})
        return doc
    at_head = hist.states[-1][2] if hist.states else None
    since = until = None
    for at, _sha, state in hist.states:
        if state == mine and since is None:
            since = at
        elif state != mine and since is not None and until is None:
            until = at
    times = [t for t in commit_times if t is not None]
    doc.update({
        "head": hist.head, "at_head": at_head == mine,
        "in_force_from": _iso(since), "in_force_until": _iso(until),
        "commits_checked": len(times),
        "commits_under_revision": sum(1 for t in times if hist.in_force_at(t) == mine),
    })
    return doc


def path_entries(rec: Recorded, paths: list[str]) -> list[dict[str, Any]]:
    out = []
    for p in paths:
        rule = governing(rec.rules, p)
        out.append({
            "path": p, "status": status(rule),
            "rule": None if rule is None else {"node_id": rule.node_id,
                                               "line_number": rule.line_number,
                                               "pattern": rule.pattern},
            "owners": list(rule.owners) if rule else [],
            "unnamed_owners": rule.unnamed_owners if rule else 0,
        })
    return out


def coverage(entries: list[dict[str, Any]]) -> dict[str, int]:
    """`k of n` paths: matched by a rule (owned + unassigned), and the rest. Never folded."""
    n = {s: sum(1 for e in entries if e["status"] == s)
         for s in ("owned", "unassigned", "no_rule_matches")}
    return {"files": len(entries), "matched_by_a_rule": n["owned"] + n["unassigned"], **n}


def owners_doc(conn, repo_node_id: int | None, paths: list[str],
               commit_times: list[datetime | None] | None = None,
               hist: History | dict | None = None) -> dict[str, Any] | None:
    """The `owners` object: for each path, the rule that governs it and who it names. `hist` is
    a History, or a dict used as a per-repository cache; the clone is read only when rules are."""
    if repo_node_id is None:
        return None
    rec = recorded(conn, repo_node_id)
    n_rules = len(rec.rules)
    if rec.reason != "owners_resolved":
        n_rules = conn.execute(
            "SELECT count(*) AS n FROM node WHERE node_type = 'codeowners_scope' "
            "AND repo_node_id = %s AND COALESCE(raw ->> 'superseded', 'false') <> 'true'",
            (repo_node_id,)).fetchone()["n"]
        return {"resolved": False, "rules_recorded": n_rules, "owners": [],
                "reason": rec.reason, "detail": REASONS[rec.reason]}
    if isinstance(hist, dict):
        if repo_node_id not in hist:
            hist[repo_node_id] = history(conn, repo_node_id)
        hist = hist[repo_node_id]
    elif hist is None:
        hist = history(conn, repo_node_id)
    entries = path_entries(rec, paths)
    return {
        "resolved": True, "rules_recorded": n_rules,
        "rules_skipped": sum(1 for r in rec.rules if r.skipped),
        "owners": sorted({o for e in entries for o in e["owners"]}),
        "reason": "owners_resolved", "detail": REASONS["owners_resolved"],
        "revision": revision_doc(rec, hist, commit_times or []),
        "paths": entries,
        "path_coverage": coverage(entries),
    }


MISSING = {
    "no_owner_rule_matches": "No CODEOWNERS rule matches a path listed in `owners.paths` with "
    "status no_rule_matches. That says what the recorded file holds, not that nobody owns it.",
    "codeowners_rules_skipped": "Some CODEOWNERS lines use syntax GitHub skips; they were "
    "recorded and never matched, so owners named here assume GitHub skips them too.",
    "owners_revision_not_checked": "When the recorded CODEOWNERS revision was in force was not "
    "checked (no clone), so the owners named are those of the revision read at ingestion.",
    "owners_revision_differs": "Some commits that touched this path were made while another "
    "CODEOWNERS revision was in force, or none. Only the revision read at ingestion is recorded, "
    "so the owners named are that revision's, not those commits'.",
}


def missing(doc: dict[str, Any] | None) -> list[dict[str, str]]:
    """The gap codes an `owners` object implies, in a fixed order."""
    if doc is None:
        return []
    if not doc["resolved"]:
        return [{"code": doc["reason"], "detail": doc["detail"]}]
    out = []
    if doc["path_coverage"]["no_rule_matches"]:
        out.append("no_owner_rule_matches")
    if doc["rules_skipped"]:
        out.append("codeowners_rules_skipped")
    rev = doc["revision"]
    if not rev["checked"]:
        out.append("owners_revision_not_checked")
    elif rev["commits_under_revision"] < rev["commits_checked"]:
        out.append("owners_revision_differs")
    return [{"code": c, "detail": MISSING[c]} for c in out]


def render_lines(doc: dict[str, Any] | None) -> list[str]:
    """Text section. Repository text shown: paths, patterns and owner names only."""
    if doc is None:
        return []
    from .render import one_line as t

    lines = ["Code owners (CODEOWNERS, last matching rule wins):"]
    if not doc["resolved"]:
        return lines + [f"  {doc['detail']}"]
    rev = doc["revision"]
    lines.append(f"  revision: {t(rev['source_path'])} blob {(rev['blob_sha'] or '')[:12]}, read "
                 f"{rev['read_at']}")
    if rev["checked"]:
        lines.append("  " + ("it is the revision at the clone's HEAD." if rev["at_head"] else
                             "it is NOT the revision at the clone's HEAD."))
        if rev["commits_checked"]:
            lines.append(f"  {rev['commits_under_revision']} of {rev['commits_checked']} commits "
                         "that touched this path were made while it was in force.")
    else:
        lines.append(f"  {rev['detail']}")
    for e in doc["paths"]:
        if e["status"] == "no_rule_matches":
            lines.append(f"  {t(e['path'])}: no owner rule matches")
            continue
        r = e["rule"]
        if e["status"] == "unassigned":
            lines.append(f"  {t(e['path'])}: unassigned by line {r['line_number']} "
                         f"({t(r['pattern'])}), which names no owner")
            continue
        names = ", ".join("@" + t(o) for o in e["owners"])
        if e["unnamed_owners"]:
            names += (", " if names else "") + f"{e['unnamed_owners']} by email (not shown)"
        lines.append(f"  {t(e['path'])}: {names} (line {r['line_number']}: {t(r['pattern'])})")
    c = doc["path_coverage"]
    lines.append(f"  {c['matched_by_a_rule']} of {c['files']} files have an owner rule "
                 f"({c['owned']} owned, {c['unassigned']} unassigned); {c['no_rule_matches']} "
                 "match none.")
    if doc["rules_skipped"]:
        lines.append(f"  {doc['rules_skipped']} line(s) use syntax GitHub skips; never matched.")
    lines.append("  Owners without write access are dropped by GitHub; not checked here.")
    return lines
