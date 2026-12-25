"""Entity resolution: one identity for a thing named several ways (issue #207).

`src/flask/sessions.py`, `flask.sessions` and `sessions.py` name one file. `resolve(text)` returns
every node a name resolves to, and for each, which resolver matched and the fixed rule it applied.
An ambiguous name returns every match; none is ever chosen silently. `utils.py` in a repository
with two of them resolves to both.

Only explicit, mechanical rules resolve a name. Each is named:

- `path`          the path exactly as git records it (the file node itself);
- `path_module`   a `.py` path read as a dotted module, from the `src/` layout or from directories
                  that each hold an `__init__.py` in the graph's file history;
- `path_basename` the last component of a recorded path;
- `git_rename`    an exact-content rename git recorded (#149): the old path names the new file;
- `github_login`  a person's GitHub login, which is a person's identity in the graph.

The `path_module`, `path_basename` and `git_rename` names are stored in `entity_alias` (migration
0034) by `refresh`, after the file pass, with their evidence. Nothing is merged: no node is
rewritten or deleted, and a name the record stops supporting is retracted, never deleted.

Not built, and said so wherever resolution is shown (`UNAVAILABLE`): symbols (#194 owns the symbol
table; `register` is the hook it plugs a resolver into), label renames and issue transfers (no
event payload that records them is ingested), and package names (no dependency map is ingested).
Nothing similarity-based resolves a name: "the sessions module" matches nothing here. A
similarity-based generator would write proposals (#195), never aliases.

People: a person is their GitHub login. Git author emails are personal data, so they are never
stored here, never output, and never accepted as input to `resolve`. `git_identities` counts, for
`dg status`, how many commit authors GitHub credited to no login, and how many of those the #189
identity rule maps (the email belongs, in the graph, to commits GitHub credited to exactly one
login). Only counts leave the database; no per-person figure is computed.
"""

from __future__ import annotations

import keyword
from dataclasses import dataclass, field
from typing import Any, Callable

import psycopg
from psycopg.types.json import Jsonb

# Every rule, as the fixed sentence `dg entity` prints. The key is the resolver's name.
RULES: dict[str, str] = {
    "path": "the path exactly as git records it",
    "path_module": ("a .py path read as a dotted module: under src/ (the src layout), or under "
                    "directories that each have an __init__.py in the graph's file history"),
    "path_basename": "the last component of a path git records",
    "git_rename": ("git recorded an exact-content rename from this path to the file "
                   "(identical blob, #149)"),
    "github_login": "a GitHub login, which is a person's identity in the graph",
}

# Resolvers the issue names that are not built, and why. Shown whenever resolution is.
UNAVAILABLE: dict[str, str] = {
    "symbol_def": "symbols are not extracted yet (#194)",
    "label_rename": "no label-rename event is ingested",
    "issue_transfer": "no issue-transfer event is ingested",
    "package_repo": "no dependency map is ingested",
}

# The resolvers `refresh` writes to entity_alias, and the entity_kind each row gets.
STORED = {"path_module": "module", "path_basename": "file", "git_rename": "file"}

# Order of kinds in a result, then by canonical spelling.
_KIND_ORDER = ("file", "module", "symbol", "person", "label", "issue", "package")


@dataclass(frozen=True)
class EntityMatch:
    kind: str            # what the name named: file | module | person | ...
    node_id: int         # the canonical node
    node_type: str       # its node_type: file | person | ...
    canonical_ref: str   # the canonical spelling: a path, a login
    alias: str           # the text that matched, as stored
    source: str          # the resolver: a key of RULES
    rule: str            # RULES[source]
    evidence: dict[str, Any] = field(default_factory=dict)
    repo_node_id: int | None = None


# ---------------------------------------------------------------------------
# The hook for resolvers built elsewhere (#194: symbol_def)
# ---------------------------------------------------------------------------

Resolver = Callable[..., list[EntityMatch]]
_LIVE: dict[str, Resolver] = {}


def register(name: str, rule: str, fn: Resolver) -> None:
    """Add a live resolver: `fn(conn, text, repo_node_id=None) -> [EntityMatch]`.

    For a resolver whose evidence lives in another module's tables, such as `symbol_def` once the
    symbol table (#194) exists. It stops being listed as unavailable. It must be mechanical.
    """
    RULES[name] = rule
    UNAVAILABLE.pop(name, None)
    _LIVE[name] = fn


# ---------------------------------------------------------------------------
# Rules (pure)
# ---------------------------------------------------------------------------


def normalise(text: str) -> str:
    """The text as a path would be stored: `./`, leading `/`, doubled `/` and `\\` removed."""
    p = text.strip().replace("\\", "/")
    while "//" in p:
        p = p.replace("//", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.strip("/")


def basename(path: str) -> str | None:
    """`src/flask/sessions.py` -> `sessions.py`; None for a top-level path (it is its own name)."""
    if "/" not in path:
        return None
    name = path.rsplit("/", 1)[1]
    return name or None


def _identifier(part: str) -> bool:
    return part.isidentifier() and not keyword.iskeyword(part)


def module_of(path: str, init_dirs: frozenset[str] | set[str]) -> tuple[str, dict[str, Any]] | None:
    """(dotted module, evidence) for a `.py` path, or None when no rule reads it as a module.

    `src/flask/sessions.py` -> `flask.sessions` (src layout). `flask/json/__init__.py` ->
    `flask.json` only when `flask/__init__.py` and `flask/json/__init__.py` are both in
    `init_dirs`' history (given as their directories). A top-level script (`setup.py`) is not
    read as a module, and neither is any part that isn't a Python identifier.
    """
    if not path.endswith(".py") or path.endswith("/.py"):
        return None
    parts = path[:-3].split("/")
    if parts[0] == "src" and len(parts) >= 2:
        mod, evidence = parts[1:], {"layout": "src"}
    else:
        dirs = parts[:-1]
        if not dirs:
            return None
        needed = ["/".join(dirs[: i + 1]) for i in range(len(dirs))]
        if not all(d in init_dirs for d in needed):
            return None
        mod = parts
        evidence = {"layout": "package_init",
                    "init_files": [f"{d}/__init__.py" for d in needed]}
    if mod and mod[-1] == "__init__":
        mod = mod[:-1]
    if not mod or not all(_identifier(m) for m in mod):
        return None
    return ".".join(mod), evidence


# ---------------------------------------------------------------------------
# Deriving and storing aliases
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Alias:
    entity_kind: str
    node_id: int
    canonical_ref: str
    alias: str
    source: str
    evidence: dict[str, Any]

    @property
    def key(self) -> tuple[int, str, str]:
        return (self.node_id, self.alias, self.source)


def has_table(conn) -> bool:
    return conn.execute("SELECT to_regclass('public.entity_alias') AS t").fetchone()["t"] is not None


def derive(conn, repo_node_id: int) -> list[Alias]:
    """Every alias the rules give for one repository's files. Reads only; writes nothing."""
    files = conn.execute(
        "SELECT n.id, f.path FROM file f JOIN node n ON n.id = f.node_id "
        "WHERE n.node_type = 'file' AND n.repo_node_id = %s ORDER BY f.path, n.id",
        (repo_node_id,)).fetchall()
    init_dirs = {r["path"][: -len("/__init__.py")] for r in files
                 if r["path"].endswith("/__init__.py")}
    out: list[Alias] = []
    for r in files:
        path = r["path"]
        found = module_of(path, init_dirs)
        if found:
            out.append(Alias("module", r["id"], path, found[0], "path_module", found[1]))
        name = basename(path)
        if name:
            out.append(Alias("file", r["id"], path, name, "path_basename", {}))
    renames = conn.execute(
        """
        SELECT DISTINCT ON (e.id) e.id AS edge_id, e.src_node_id AS new_id, nf.path AS new_path,
               ofl.path AS old_path, e.dst_node_id AS old_id, c.sha, fr.renamed_at
          FROM edge e
          JOIN file_rename fr ON fr.edge_id = e.id
          JOIN commit c ON c.node_id = fr.commit_node_id
          JOIN file nf ON nf.node_id = e.src_node_id
          JOIN file ofl ON ofl.node_id = e.dst_node_id
          JOIN node n ON n.id = e.src_node_id
         WHERE e.edge_type = 'renamed_from' AND n.repo_node_id = %s
           AND e.valid_to IS NULL AND e.retracted_at IS NULL
         ORDER BY e.id, fr.renamed_at, c.sha
        """, (repo_node_id,)).fetchall()
    for r in renames:
        out.append(Alias("file", r["new_id"], r["new_path"], r["old_path"], "git_rename", {
            "edge_id": r["edge_id"], "old_file_node_id": r["old_id"], "commit": r["sha"],
            "renamed_at": r["renamed_at"].isoformat() if r["renamed_at"] else None}))
    return out


def refresh(conn, repo_node_id: int) -> dict[str, int]:
    """Bring entity_alias in line with `derive`: add what's new, retract what no longer holds.

    Never deletes and never rewrites a row. The caller commits. A database before migration 0034
    holds no table, and nothing is done.
    """
    stats = {"current": 0, "added": 0, "retracted": 0}
    if not has_table(conn):
        return stats
    wanted = {a.key: a for a in derive(conn, repo_node_id)}
    held = {(r["canonical_node_id"], r["alias"], r["source"]): r["id"] for r in conn.execute(
        "SELECT id, canonical_node_id, alias, source FROM entity_alias "
        "WHERE repo_node_id = %s AND retracted_at IS NULL AND source = ANY(%s)",
        (repo_node_id, list(STORED))).fetchall()}
    for key, a in wanted.items():
        if key in held:
            continue
        cur = conn.execute(
            """
            INSERT INTO entity_alias (entity_kind, canonical_node_id, canonical_ref, alias, source,
                                      confidence_rule, evidence, repo_node_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (canonical_node_id, alias, source) WHERE retracted_at IS NULL DO NOTHING
            """,
            (a.entity_kind, a.node_id, a.canonical_ref, a.alias, a.source, a.source,
             Jsonb(a.evidence), repo_node_id))
        stats["added"] += cur.rowcount
    gone = [rid for key, rid in held.items() if key not in wanted]
    if gone:
        cur = conn.execute(
            "UPDATE entity_alias SET retracted_at = now(), "
            "retraction_reason = 'the rule no longer derives this name from the record' "
            "WHERE id = ANY(%s) AND retracted_at IS NULL", (gone,))
        stats["retracted"] = cur.rowcount
    stats["current"] = len(wanted)
    return stats


def counts(conn) -> list[dict[str, Any]] | None:
    """Rows of {repository, source, n} of current aliases, for `dg status`. None before 0034."""
    if not has_table(conn):
        return None
    return conn.execute(
        "SELECT r.external_id AS repository, a.source, count(*) AS n FROM entity_alias a "
        "JOIN node r ON r.id = a.repo_node_id WHERE a.retracted_at IS NULL "
        "GROUP BY 1, 2 ORDER BY 1, 2").fetchall()


# ---------------------------------------------------------------------------
# Resolving a name
# ---------------------------------------------------------------------------


def _repo_filter(column: str, repo_node_id: int | None) -> str:
    return f"AND {column} = %(repo)s" if repo_node_id is not None else ""


def _repos_not_stored(conn, repo_node_id: int | None) -> list[int]:
    """Repositories (all, or the one given) with file nodes but no current alias stored."""
    stored = ("AND NOT EXISTS (SELECT 1 FROM entity_alias a WHERE a.repo_node_id = r.id "
              "AND a.retracted_at IS NULL)") if has_table(conn) else ""
    rows = conn.execute(
        "SELECT r.id FROM node r WHERE r.node_type = 'repository' "
        f"{_repo_filter('r.id', repo_node_id)} "
        "AND EXISTS (SELECT 1 FROM node f WHERE f.repo_node_id = r.id AND f.node_type = 'file') "
        f"{stored} ORDER BY r.id", {"repo": repo_node_id}).fetchall()
    return [r["id"] for r in rows]


def resolve(conn, text: str, *, repo_node_id: int | None = None,
            sources: tuple[str, ...] | None = None) -> list[EntityMatch]:
    """Every node `text` names, by every resolver that matches. Never one chosen silently.

    Exact and case-sensitive for paths and modules (git and Python both are); case-insensitive
    for a login (GitHub's are). `sources`, when given, limits the resolvers tried. An email is
    never read as a person: the login rule skips text with an `@` past its first character.
    """
    raw = (text or "").strip()
    if not raw:
        return []
    want = (lambda s: sources is None or s in sources)
    params = {"t": normalise(raw), "repo": repo_node_id}
    found: list[EntityMatch] = []
    if params["t"] and want("path"):
        for r in conn.execute(
                "SELECT n.id, f.path, n.repo_node_id FROM file f JOIN node n ON n.id = f.node_id "
                f"WHERE f.path = %(t)s {_repo_filter('n.repo_node_id', repo_node_id)}",
                params).fetchall():
            found.append(EntityMatch("file", r["id"], "file", r["path"], r["path"], "path",
                                     RULES["path"], {}, r["repo_node_id"]))
    stored = [s for s in STORED if want(s)]
    if params["t"] and stored and has_table(conn):
        for r in conn.execute(
                "SELECT a.entity_kind, a.canonical_node_id, n.node_type::text AS node_type, "
                "a.canonical_ref, a.alias, a.source, a.evidence, a.repo_node_id "
                "FROM entity_alias a JOIN node n ON n.id = a.canonical_node_id "
                "WHERE a.alias = %(t)s AND a.retracted_at IS NULL AND a.source = ANY(%(s)s) "
                f"{_repo_filter('a.repo_node_id', repo_node_id)}",
                {**params, "s": stored}).fetchall():
            found.append(EntityMatch(r["entity_kind"], r["canonical_node_id"], r["node_type"],
                                     r["canonical_ref"], r["alias"], r["source"],
                                     RULES[r["source"]], dict(r["evidence"] or {}),
                                     r["repo_node_id"]))
    if params["t"] and stored:
        # A repository whose file nodes have no alias stored yet (a graph from before 0034, or
        # one not ingested since) is derived on read, by the same rules, and marked so.
        for repo in _repos_not_stored(conn, repo_node_id):
            for a in derive(conn, repo):
                if a.alias == params["t"] and a.source in stored:
                    found.append(EntityMatch(a.entity_kind, a.node_id, "file", a.canonical_ref,
                                             a.alias, a.source, RULES[a.source],
                                             {**a.evidence, "derived_on_read": True}, repo))
    login = raw[1:] if raw.startswith("@") else raw
    if want("github_login") and login and "@" not in login and "/" not in login:
        # A person node isn't scoped to a repository; it's the same account everywhere.
        for r in conn.execute(
                "SELECT p.node_id, p.login FROM person p WHERE lower(p.login) = lower(%s)",
                (login,)).fetchall():
            found.append(EntityMatch("person", r["node_id"], "person", r["login"], r["login"],
                                     "github_login", RULES["github_login"], {}, None))
    for name, fn in _LIVE.items():
        if want(name):
            found.extend(fn(conn, raw, repo_node_id=repo_node_id))
    seen: set[tuple[int, str, str]] = set()
    unique = []
    for m in found:
        k = (m.node_id, m.source, m.alias)
        if k not in seen:
            seen.add(k)
            unique.append(m)
    unique.sort(key=lambda m: (_KIND_ORDER.index(m.kind) if m.kind in _KIND_ORDER else 99,
                               m.canonical_ref, m.source, m.node_id))
    return unique


def nodes_of(matches: list[EntityMatch]) -> list[int]:
    """The distinct canonical nodes, in result order."""
    out: list[int] = []
    for m in matches:
        if m.node_id not in out:
            out.append(m.node_id)
    return out


# ---------------------------------------------------------------------------
# Git identities: counted, never shown
# ---------------------------------------------------------------------------

# Emails are compared here, in the database, and never returned: only counts come back. The rule
# is #189's (authored.IDENTITY_SQL): an email GitHub credited to exactly one login, on some other
# commit in the graph, maps to that login.
_IDENTITY_SQL = """
WITH c AS (
    SELECT n.id,
           lower(nullif(btrim(n.raw->'commit'->'author'->>'email'), '')) AS email,
           array_remove(array_agg(DISTINCT p.login), NULL) AS logins
      FROM node n
      LEFT JOIN edge e ON e.dst_node_id = n.id AND e.edge_type = 'created'
                      AND e.extractor = 'commit_author'
                      AND e.valid_to IS NULL AND e.retracted_at IS NULL
      LEFT JOIN person p ON p.node_id = e.src_node_id
     WHERE n.node_type = 'commit' AND n.repo_node_id = %(repo)s
     GROUP BY n.id, 2
),
by_email AS (
    SELECT c.email, array_remove(array_agg(DISTINCT l), NULL) AS logins
      FROM c LEFT JOIN LATERAL unnest(c.logins) AS l ON true
     WHERE c.email IS NOT NULL
     GROUP BY c.email
),
without AS (SELECT DISTINCT email FROM c WHERE cardinality(logins) = 0 AND email IS NOT NULL)
SELECT (SELECT count(*) FROM c) AS commits,
       (SELECT count(*) FROM c WHERE cardinality(logins) > 0) AS commits_with_login,
       (SELECT count(*) FROM c WHERE cardinality(logins) = 0) AS commits_without_login,
       (SELECT count(*) FROM c WHERE cardinality(logins) = 0 AND email IS NULL)
           AS commits_without_login_or_email,
       (SELECT count(*) FROM without) AS identities_without_login,
       (SELECT count(*) FROM without w JOIN by_email b USING (email)
         WHERE cardinality(b.logins) = 1) AS identities_mapped_by_rule,
       (SELECT count(*) FROM without w JOIN by_email b USING (email)
         WHERE cardinality(b.logins) >= 2) AS identities_ambiguous
"""


def git_identities(conn, repo_node_id: int) -> dict[str, int]:
    """Counts of commit authors by how they map to a GitHub login. No email or name is returned.

    `identities_*` count distinct author emails among commits GitHub credited to no login;
    `identities_unmapped` is those neither the identity rule nor GitHub maps. A count of the
    record, never of people: one person with two emails is two identities here.
    """
    row = dict(conn.execute(_IDENTITY_SQL, {"repo": repo_node_id}).fetchone())
    row["identities_unmapped"] = (row["identities_without_login"]
                                  - row["identities_mapped_by_rule"] - row["identities_ambiguous"])
    return {k: int(v) for k, v in row.items()}


def identity_lines(repository: str, c: dict[str, int]) -> list[str]:
    """Fixed sentences for `dg status`. Numbers and a repository name only."""
    lines = [f"  {repository}: {c['commits']:,} commits; GitHub credited "
             f"{c['commits_with_login']:,} to a login and {c['commits_without_login']:,} to none"]
    if c["commits_without_login"]:
        lines.append(
            f"    those {c['commits_without_login']:,} come from {c['identities_without_login']:,} "
            f"git {'identity' if c['identities_without_login'] == 1 else 'identities'} (author "
            f"emails): {c['identities_mapped_by_rule']:,} map to one login by the identity rule, "
            f"{c['identities_ambiguous']:,} to several (left unmapped), "
            f"{c['identities_unmapped']:,} unmapped")
        if c["commits_without_login_or_email"]:
            lines.append(f"    {c['commits_without_login_or_email']:,} of those commits record "
                         "no author email")
    return lines


# ---------------------------------------------------------------------------
# `dg entity`
# ---------------------------------------------------------------------------


def render_lines(text: str, matches: list[EntityMatch], *, aliases_stored: bool) -> list[str]:
    """What `dg entity` prints. Repository text (paths, logins) is made inert first."""
    from .render import one_line

    shown = one_line(text)
    nodes = nodes_of(matches)
    out: list[str] = []
    if not matches:
        out.append(f"\"{shown}\" names nothing the graph holds, by any resolver below.")
        out.append("That is the answer about the record, not evidence the thing doesn't exist.")
    elif len(nodes) == 1:
        out.append(f"\"{shown}\" names 1 thing:")
    else:
        out.append(f"\"{shown}\" names {len(nodes)} things; none is chosen:")
    for nid in nodes:
        ms = [m for m in matches if m.node_id == nid]
        first = ms[0]
        out.append(f"  {first.node_type:<7} {one_line(first.canonical_ref)}")
        for m in ms:
            out.append(f"    by {m.source}: {m.rule}")
            ev = _evidence_text(m)
            if ev:
                out.append(f"      evidence: {ev}")
    out.append("")
    out.append("Resolvers not available:")
    for name, why in UNAVAILABLE.items():
        out.append(f"  {name}: {why}")
    out.append("No similarity rule resolves a name, and no email is accepted or shown.")
    if not aliases_stored:
        out.append("path_module, path_basename and git_rename were derived on read: no alias is "
                   "stored yet (they are written after the file pass of `dg ingest`).")
    return out


def _evidence_text(m: EntityMatch) -> str:
    from .render import one_line

    ev = m.evidence
    if m.source == "path_module":
        if ev.get("layout") == "src":
            return "src layout"
        files = ", ".join(one_line(f) for f in ev.get("init_files", []))
        return f"package directories ({files})"
    if m.source == "git_rename":
        when = (ev.get("renamed_at") or "")[:10]
        return (f"renamed from {one_line(m.alias)} in commit {str(ev.get('commit', ''))[:7]}"
                + (f" on {when}" if when else ""))
    return ""


def main(argv: list[str] | None = None) -> int:
    import argparse
    import os
    import sys

    from . import db, retrieval

    p = argparse.ArgumentParser(prog="dg entity",
                                description="what a name resolves to in the graph, and why")
    p.add_argument("text", help="a path, a dotted module, a file name, or a GitHub login")
    p.add_argument("--repo", help="owner/name, to limit paths and modules to one repository")
    args = p.parse_args(argv)
    conn = db.connect(os.environ.get("DATABASE_URL", ""))
    repo = None
    if args.repo:
        repo = retrieval.resolve_repo(conn, args.repo)
        if repo is None:
            print(f"repository {args.repo!r} is not ingested", file=sys.stderr)
            return 2
    matches = resolve(conn, args.text, repo_node_id=repo)
    stored = has_table(conn) and conn.execute(
        "SELECT EXISTS (SELECT 1 FROM entity_alias WHERE retracted_at IS NULL "
        + ("AND repo_node_id = %s" if repo is not None else "") + ") AS e",
        (repo,) if repo is not None else ()).fetchone()["e"]
    for line in render_lines(args.text, matches, aliases_stored=bool(stored)):
        print(line)
    conn.close()
    return 0 if matches else 1
