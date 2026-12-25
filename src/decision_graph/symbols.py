"""Which functions and classes each commit changed: `symbol` nodes and `modifies_symbol` edges (#194).

ADR 0005 option C, Python first, built on the file pass (#148): only commits whose file list is
already read, and only their changed paths, are looked at. Two sources state each fact:
- git states which lines changed: `git diff-tree -p -U0` (the same first-parent rule for merges
  as the file pass), keyed by the blob ids either side, so no path in the patch is ever parsed;
- Python's own parser (`ast`, the standard library; no new dependency) states which `def` and
  `class` spans exist in the blob before and the blob after.

A symbol is (repository, path, qualified name), the qualified name as Python's `__qualname__`
spells it (`Flask.route`, `make_app.<locals>.helper`). Per changed Python file:
- present only after: `added`; present only before: `deleted` (existence is the parser's
  statement, so a class rename deletes the old methods' names and adds the new ones);
- present on both sides: `modified` if a changed line falls inside its span on either side
  (decorators included). A method's change is also its class's change: the class's span holds it.

Every edge is explicit. No walk, Decision rule or corroboration rule reads `modifies_symbol` or
`moved_from`, tier counts leave them out, and untyped retrieval never starts from a `symbol`, so
this changes no existing answer. Nothing prints a symbol yet except `dg status`'s counts: the
query surface waits for the spike figures (#194).

Blob cost. The clone is blob-less (`--filter=blob:none`), so the contents this needs are fetched,
explicitly and only for Python files that changed: one `git fetch` of exactly those blob ids per
batch (`GIT_NO_LAZY_FETCH=1` stays on, so nothing else is ever fetched behind our back). The pass
records how many blobs and bytes that cost.

Not read, and counted instead of skipped silently:
- a file in a language without a parser (anything but .py/.pyi): per extension, in
  `commit_symbol_unsupported`, and `dg status` shows it;
- a Python blob the parser rejects, or one whose line breaks git and Python count differently
  (a lone CR): no symbol claim at all for that file in that commit (`parse_failed`);
- a symlink or submodule with a .py name (`not_regular`).
"""

from __future__ import annotations

import ast
import hashlib
import logging
import re
import time
import warnings
from dataclasses import asdict, dataclass, field

from . import db, gitclone
from .extractors import Context

log = logging.getLogger(__name__)

EXTRACTOR = "git_diff_symbol_span"
EXTRACTOR_MERGE = "git_merge_first_parent_symbol_span"
EXTRACTOR_MOVE = "git_exact_symbol_move"
BATCH = 200  # commits per git call and per database commit

# Languages with a parser. A file whose extension is not here is counted, never read.
LANGUAGES = {".py": "python", ".pyi": "python"}
_EXT = re.compile(r"\.([A-Za-z0-9_+-]{1,16})$")
_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_INDEX = re.compile(rb"^index ([0-9a-f]{40})\.\.([0-9a-f]{40})(?: [0-7]{6})?$")
_SHA_LINE = re.compile(rb"^[0-9a-f]{40}$")


def language_of(path: str) -> str | None:
    dot = path.rfind(".")
    if dot <= path.rfind("/") + 1:  # no dot in the name, or only a leading one (".py" is a dotfile)
        return None
    return LANGUAGES.get(path[dot:].lower())


def extension_label(path: str) -> str:
    """What `dg status` groups an unsupported file under: its extension, lower-cased, or a fixed
    label. Only [A-Za-z0-9_+-] ever reaches the output, so a path can't put text on screen."""
    name = path.rsplit("/", 1)[-1]
    m = _EXT.search(name)
    if not m or m.start() == 0:
        return "(none)"
    return "." + m.group(1).lower()


# -- the parser ------------------------------------------------------------------------


@dataclass(frozen=True)
class Symbol:
    qualname: str
    kind: str  # 'function' or 'class'
    spans: tuple[tuple[int, int], ...]  # 1-based, inclusive, decorators included
    body_sha: str  # sha1 of the exact bytes of its span(s): the move rule's "identical body"


def python_symbols(source: bytes) -> dict[str, Symbol] | None:
    """Every def and class in a Python blob, nested ones too, by qualified name. None when the
    parser rejects the blob, or when git's line numbers could disagree with Python's."""
    if b"\r" in source.replace(b"\r\n", b""):
        return None  # Python counts a lone CR as a line break; git does not
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    lines = source.splitlines(keepends=True)
    found: dict[str, tuple[str, list[tuple[int, int]]]] = {}

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qualname = scope + child.name
                kind = "class" if isinstance(child, ast.ClassDef) else "function"
                start = min([child.lineno] + [d.lineno for d in child.decorator_list])
                end = child.end_lineno or child.lineno
                entry = found.setdefault(qualname, (kind, []))
                entry[1].append((start, end))
                visit(child, qualname + ("." if kind == "class" else ".<locals>."))
            else:
                visit(child, scope)

    visit(tree, "")
    out = {}
    for qualname, (kind, spans) in found.items():
        digest = hashlib.sha1()
        for start, end in spans:
            digest.update(b"".join(lines[start - 1:end]))
            digest.update(b"\0")
        out[qualname] = Symbol(qualname, kind, tuple(spans), digest.hexdigest())
    return out


@dataclass(frozen=True)
class Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int


@dataclass(frozen=True)
class SymbolChange:
    qualname: str
    kind: str
    change: str  # 'added', 'modified' or 'deleted'
    old: Symbol | None
    new: Symbol | None


def _touches(spans: tuple[tuple[int, int], ...], changed: list[tuple[int, int]]) -> bool:
    return any(a <= e and s <= b for s, e in spans for a, b in changed)


def symbol_changes(old: dict[str, Symbol], new: dict[str, Symbol], hunks: list[Hunk]) -> list[SymbolChange]:
    """Pure, so the rule is testable without git. `old`/`new` are the parser's symbols either
    side ({} for a file that did not exist there); `hunks` are git's changed line ranges."""
    old_lines = [(h.old_start, h.old_start + h.old_count - 1) for h in hunks if h.old_count]
    new_lines = [(h.new_start, h.new_start + h.new_count - 1) for h in hunks if h.new_count]
    out = []
    for q in sorted(old.keys() | new.keys()):
        o, n = old.get(q), new.get(q)
        if o is None:
            change = "added"
        elif n is None:
            change = "deleted"
        elif _touches(o.spans, old_lines) or _touches(n.spans, new_lines):
            change = "modified"
        else:
            continue
        out.append(SymbolChange(q, (n or o).kind, change, o, n))
    return out


def exact_moves(changes: list[tuple[str, SymbolChange]]) -> tuple[list[tuple[tuple[str, str], tuple[str, str]]], int]:
    """((old path, qualname), (new path, qualname)) for each symbol deleted in one file and added
    in another in one commit with byte-identical source, and how many added symbols were left
    unpaired because that body was deleted or added more than once. Same rule as #149's renames."""
    deleted: dict[tuple[str, str], list[tuple[str, str]]] = {}
    added: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for path, c in changes:
        if c.change == "deleted" and c.old:
            deleted.setdefault((c.old.body_sha, c.kind), []).append((path, c.qualname))
        elif c.change == "added" and c.new:
            added.setdefault((c.new.body_sha, c.kind), []).append((path, c.qualname))
    pairs, ambiguous = [], 0
    for key, news in added.items():
        olds = deleted.get(key)
        if not olds:
            continue
        if len(olds) == 1 and len(news) == 1 and olds[0][0] != news[0][0]:
            pairs.append((olds[0], news[0]))
        elif len(olds) > 1 or len(news) > 1:
            ambiguous += len(news)
    return sorted(pairs), ambiguous


# -- reading the clone ------------------------------------------------------------------


def parse_patch(out: bytes) -> dict[tuple[str, str, str], list[Hunk]]:
    """Hunks from `git diff-tree --stdin -p -U0 --full-index`, keyed (commit, old blob, new blob).

    Only three kinds of line are read: a bare sha (the commit header), `index A..B` and `@@`.
    Every line of patch content starts with '+', '-', ' ' or '\\', so none is mistaken for one
    of those; paths in `diff --git` headers are never parsed (a file's blob pair names it)."""
    result: dict[tuple[str, str, str], list[Hunk]] = {}
    commit = None
    key = None
    for line in out.split(b"\n"):
        if not line or line[:1] in (b"+", b"-", b" ", b"\\"):
            continue
        if _SHA_LINE.match(line):
            commit, key = line.decode(), None
        elif line.startswith(b"diff --git "):
            key = None
        elif line.startswith(b"index "):
            m = _INDEX.match(line)
            key = (commit, m.group(1).decode(), m.group(2).decode()) if m and commit else None
            if key:
                result.setdefault(key, [])
        elif line.startswith(b"@@ ") and key:
            m = _HUNK.match(line)
            if m:
                a, b, c, d = m.groups()
                result[key].append(Hunk(int(a), 1 if b is None else int(b), int(c), 1 if d is None else int(d)))
    return result


def hunks(clone: gitclone.Clone, shas: list[str]) -> dict[tuple[str, str, str], list[Hunk]]:
    if not shas:
        return {}
    out = clone.git("diff-tree", "--stdin", "-r", "--root", "--no-renames", "--diff-merges=first-parent",
                    "-p", "-U0", "--full-index", "--text", "--no-color", "--no-ext-diff", "--no-textconv",
                    "--", *[f"*{ext}" for ext in LANGUAGES],
                    input=("\n".join(shas) + "\n").encode())
    return parse_patch(out)


def missing(clone: gitclone.Clone, oids: list[str]) -> set[str]:
    if not oids:
        return set()
    out = clone.git("cat-file", "--batch-check=%(objectname) %(objecttype)", input=("\n".join(oids) + "\n").encode())
    have = {p[0] for p in (line.split() for line in out.decode().splitlines()) if len(p) == 2 and p[1] == "blob"}
    return set(oids) - have


def fetch_blobs(clone: gitclone.Clone, oids: list[str]) -> None:
    """Exactly these blobs from the clone's remote, the way git's own lazy fetch asks for them
    (noop negotiation, the clone's filter kept), so a partial clone stays partial otherwise."""
    if oids:
        clone.git("-c", "fetch.negotiationAlgorithm=noop", "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                  "--recurse-submodules=no", "--filter=blob:none", "--stdin", "origin",
                  input=("\n".join(oids) + "\n").encode())


def read_blobs(clone: gitclone.Clone, oids: list[str]) -> dict[str, bytes]:
    if not oids:
        return {}
    out = clone.git("cat-file", "--batch", input=("\n".join(oids) + "\n").encode())
    result, i = {}, 0
    while i < len(out):
        nl = out.index(b"\n", i)
        head = out[i:nl].split()
        i = nl + 1
        if len(head) == 3 and head[1] == b"blob":
            size = int(head[2])
            result[head[0].decode()] = out[i:i + size]
            i += size + 1
    return result


def _pack_bytes(clone: gitclone.Clone) -> int:
    pack = clone.path / "objects" / "pack"
    try:
        return sum(p.stat().st_size for p in pack.iterdir() if p.suffix == ".pack")
    except OSError:
        return 0


def _regular(mode: str) -> bool:
    return mode.startswith("100")


@dataclass
class FileResult:
    path: str
    changes: list[SymbolChange] = field(default_factory=list)
    parse_failed: bool = False
    not_regular: bool = False


def extract(clone: gitclone.Clone, shas: list[str], figures: PassFigures | None = None
            ) -> dict[str, list[FileResult]]:
    """Each commit's Python file changes, with the symbols each changed. Fetches the blobs it
    needs (and counts them on `figures`). DB-free, so the spike can run it on a copy of a clone."""
    figures = figures or PassFigures()
    file_changes = clone.changes(shas)
    wanted: dict[str, list[gitclone.Change]] = {}
    oids: set[str] = set()
    for sha in shas:
        for c in file_changes.get(sha, []):
            if language_of(c.path) is None:
                continue
            wanted.setdefault(sha, []).append(c)
            for blob, mode in ((c.old_blob, c.old_mode), (c.new_blob, c.new_mode)):
                if blob != gitclone.NULL_SHA and _regular(mode):
                    oids.add(blob)
    need = sorted(oids)
    figures.blobs_needed += len(need)
    absent = sorted(missing(clone, need))
    if absent:
        before, started = _pack_bytes(clone), time.monotonic()
        fetch_blobs(clone, absent)
        figures.fetch_seconds += time.monotonic() - started
        figures.blobs_fetched += len(absent)
        figures.blob_bytes_fetched += max(0, _pack_bytes(clone) - before)
    still = missing(clone, absent)
    if still:
        raise gitclone.CloneError(f"the remote did not send {len(still)} of {len(absent)} blobs")
    started = time.monotonic()
    patch = hunks(clone, list(wanted))
    blobs = read_blobs(clone, need)
    parsed: dict[str, dict[str, Symbol] | None] = {}

    def parse(blob: str, mode: str) -> dict[str, Symbol] | None:
        if blob == gitclone.NULL_SHA or not _regular(mode):
            return {}
        if blob not in parsed:
            parsed[blob] = python_symbols(blobs[blob])
        return parsed[blob]

    result: dict[str, list[FileResult]] = {}
    for sha, mine in wanted.items():
        files = result.setdefault(sha, [])
        for c in mine:
            fr = FileResult(c.path)
            files.append(fr)
            if not (_regular(c.old_mode) or _regular(c.new_mode)):
                fr.not_regular = True
                continue
            old, new = parse(c.old_blob, c.old_mode), parse(c.new_blob, c.new_mode)
            if old is None or new is None:
                fr.parse_failed = True
                continue
            fr.changes = symbol_changes(old, new, patch.get((sha, c.old_blob, c.new_blob), []))
    figures.parse_seconds += time.monotonic() - started
    return result


# -- the pass ---------------------------------------------------------------------------


@dataclass
class PassFigures:
    outcome: str = "ok"
    error: str | None = None
    commits_read: int = 0          # marked extracted this pass
    already_read: int = 0          # extracted by an earlier pass, skipped
    files_not_read_yet: int = 0    # graph commits whose file list the file pass has not read
    python_files: int = 0          # Python file changes looked at
    parse_failed: int = 0          # of those: no symbol claim made
    not_regular: int = 0           # .py symlinks / submodules: not parsed
    unsupported_files: int = 0     # file changes in a language without a parser
    blobs_needed: int = 0
    blobs_fetched: int = 0
    blob_bytes_fetched: int = 0    # growth of the clone's packs
    fetch_seconds: float = 0.0
    parse_seconds: float = 0.0     # diff + blob read + parse
    symbols_added: int = 0
    edges_added: int = 0           # new modifies_symbol edges
    moves_added: int = 0
    moves_ambiguous: int = 0


def ingest_symbols(ctx: Context, run_id: int | None = None, *, clone_dir: str | None = None,
                   remote: str | None = None) -> PassFigures:
    """One pass, after the file pass. A clone or fetch failure is recorded on the pass, not raised;
    the commits it did not reach are read next time."""
    conn = ctx.conn
    owner, name = ctx.settings.owner, ctx.settings.name
    figures = PassFigures()
    started = conn.execute("SELECT now() AS t").fetchone()["t"]
    try:
        path = gitclone.clone_path(clone_dir or ctx.settings.clone_dir or gitclone.default_clone_dir(), owner, name)
        clone = gitclone.Clone(path, remote or gitclone.remote_url(owner, name))
        if not path.exists():
            raise gitclone.CloneError(f"no clone at {path}; the files pass makes it")
    except gitclone.CloneError as exc:
        figures.outcome, figures.error = "clone_failed", str(exc)
        log.warning("symbols: %s; no symbol edges this pass", exc)
        _record(ctx, run_id, started, figures)
        return figures

    rows = conn.execute(
        """
        SELECT n.id, c.sha, c.committed_at, cf.outcome AS files_outcome, cs.outcome
          FROM node n
          JOIN commit c ON c.node_id = n.id
          LEFT JOIN commit_files cf ON cf.commit_node_id = n.id
          LEFT JOIN commit_symbols cs ON cs.commit_node_id = n.id
         WHERE n.repo_node_id = %s AND n.node_type = 'commit'
         ORDER BY c.committed_at NULLS LAST, n.id
        """, (ctx.repo_node_id,)).fetchall()
    figures.already_read = sum(1 for r in rows if r["outcome"] == "extracted")
    figures.files_not_read_yet = sum(1 for r in rows if r["files_outcome"] != "extracted")
    todo = [r for r in rows if r["files_outcome"] == "extracted" and r["outcome"] != "extracted"]
    symbols_before = _symbol_count(ctx)
    edges_before = ctx.stats.edges
    move_edges = [0]

    for start in range(0, len(todo), BATCH):
        batch = todo[start:start + BATCH]
        paths = _paths(ctx, [r["id"] for r in batch])
        python = [r for r in batch if any(language_of(p) for p in paths.get(r["id"], []))]
        try:
            parents = clone.parents([r["sha"] for r in python])
            got = extract(clone, [r["sha"] for r in python], figures)
        except gitclone.CloneError as exc:
            figures.outcome, figures.error = "clone_failed", f"reading the clone: {exc}"
            log.warning("symbols: %s", figures.error)
            conn.rollback()
            break
        for r in batch:
            unsupported: dict[str, int] = {}
            for p in paths.get(r["id"], []):
                if language_of(p) is None:
                    label = extension_label(p)
                    unsupported[label] = unsupported.get(label, 0) + 1
            results = got.get(r["sha"], [])
            extractor = EXTRACTOR_MERGE if parents.get(r["sha"], 0) > 1 else EXTRACTOR
            written = _write_commit(ctx, r, results, extractor, figures, move_edges)
            _mark(ctx, r["id"], results, unsupported, written)
            figures.commits_read += 1
            figures.python_files += len(results)
            figures.parse_failed += sum(f.parse_failed for f in results)
            figures.not_regular += sum(f.not_regular for f in results)
            figures.unsupported_files += sum(unsupported.values())
        conn.commit()

    figures.symbols_added = _symbol_count(ctx) - symbols_before
    figures.edges_added = ctx.stats.edges - edges_before - move_edges[0]
    _record(ctx, run_id, started, figures)
    _log(figures)
    return figures


def _paths(ctx: Context, commit_ids: list[int]) -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    for r in ctx.conn.execute(
            """
            SELECT e.src_node_id AS commit, f.path FROM edge e JOIN file f ON f.node_id = e.dst_node_id
             WHERE e.edge_type = 'modifies' AND e.src_node_id = ANY(%s)
               AND e.valid_to IS NULL AND e.retracted_at IS NULL
            """, (commit_ids,)).fetchall():
        out.setdefault(r["commit"], []).append(r["path"])
    return out


def _symbol_node(ctx: Context, path: str, c: SymbolChange) -> int:
    external_id = f"{path}::{c.qualname}"
    node_id = ctx.node(node_type="symbol", external_id=external_id, title=external_id)
    file_id = ctx.node(node_type="file", external_id=path, title=path)
    db.upsert_detail(ctx.conn, "symbol", node_id, path=path, qualname=c.qualname, kind=c.kind,
                     language=language_of(path), file_node_id=file_id)
    return node_id


def _write_commit(ctx: Context, commit: dict, results: list[FileResult], extractor: str,
                  figures: PassFigures, move_edges: list[int]) -> int:
    ids: dict[tuple[str, str], int] = {}
    written = 0
    for fr in results:
        for c in fr.changes:
            sid = _symbol_node(ctx, fr.path, c)
            ids[(fr.path, c.qualname)] = sid
            edge_id = ctx.edge(src=commit["id"], dst=sid, edge_type="modifies_symbol", extractor=extractor,
                               source_ref=commit["sha"], observed_at=commit["committed_at"])
            if edge_id is None:
                continue
            written += 1
            o, n = c.old, c.new
            ctx.conn.execute(
                """
                INSERT INTO symbol_change (edge_id, change, old_start, old_end, new_start, new_end,
                                           old_body_sha, new_body_sha)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (edge_id) DO UPDATE SET change = EXCLUDED.change,
                    old_start = EXCLUDED.old_start, old_end = EXCLUDED.old_end,
                    new_start = EXCLUDED.new_start, new_end = EXCLUDED.new_end,
                    old_body_sha = EXCLUDED.old_body_sha, new_body_sha = EXCLUDED.new_body_sha
                """,
                (edge_id, c.change,
                 o.spans[0][0] if o else None, max(e for _s, e in o.spans) if o else None,
                 n.spans[0][0] if n else None, max(e for _s, e in n.spans) if n else None,
                 o.body_sha if o else None, n.body_sha if n else None))
    pairs, ambiguous = exact_moves([(fr.path, c) for fr in results for c in fr.changes])
    figures.moves_ambiguous += ambiguous
    for old, new in pairs:
        before = ctx.stats.edges
        edge_id = ctx.edge(src=ids[new], dst=ids[old], edge_type="moved_from", extractor=EXTRACTOR_MOVE,
                           source_ref=commit["sha"], observed_at=commit["committed_at"])
        move_edges[0] += ctx.stats.edges - before
        if edge_id is not None:
            figures.moves_added += ctx.conn.execute(
                "INSERT INTO symbol_move (edge_id, commit_node_id, moved_at) VALUES (%s, %s, %s) "
                "ON CONFLICT DO NOTHING", (edge_id, commit["id"], commit["committed_at"])).rowcount
    return written


def _mark(ctx: Context, commit_node_id: int, results: list[FileResult], unsupported: dict[str, int],
          written: int) -> None:
    ctx.conn.execute(
        """
        INSERT INTO commit_symbols (commit_node_id, outcome, python_files, parse_failed, not_regular,
                                    unsupported_files, symbol_changes, checked_at)
        VALUES (%s, 'extracted', %s, %s, %s, %s, %s, now())
        ON CONFLICT (commit_node_id) DO UPDATE SET outcome = EXCLUDED.outcome,
            python_files = EXCLUDED.python_files, parse_failed = EXCLUDED.parse_failed,
            not_regular = EXCLUDED.not_regular, unsupported_files = EXCLUDED.unsupported_files,
            symbol_changes = EXCLUDED.symbol_changes, checked_at = now()
        """,
        (commit_node_id, len(results), sum(f.parse_failed for f in results),
         sum(f.not_regular for f in results), sum(unsupported.values()), written))
    ctx.conn.execute("DELETE FROM commit_symbol_unsupported WHERE commit_node_id = %s", (commit_node_id,))
    for label, n in sorted(unsupported.items()):
        ctx.conn.execute("INSERT INTO commit_symbol_unsupported (commit_node_id, extension, files) "
                         "VALUES (%s, %s, %s)", (commit_node_id, label, n))


def _symbol_count(ctx: Context) -> int:
    return ctx.conn.execute("SELECT count(*) AS n FROM node WHERE repo_node_id = %s AND node_type::text = 'symbol'",
                            (ctx.repo_node_id,)).fetchone()["n"]


def _record(ctx: Context, run_id: int | None, started, figures: PassFigures) -> None:
    values = asdict(figures)
    cols = ", ".join(values)
    marks = ", ".join(f"%({k})s" for k in values)
    ctx.conn.execute(
        f"INSERT INTO symbol_ingestion_pass (repo_node_id, run_id, started_at, finished_at, {cols}) "
        f"VALUES (%(repo)s, %(run)s, %(started)s, now(), {marks})",
        {"repo": ctx.repo_node_id, "run": run_id, "started": started, **values})
    ctx.conn.commit()


def _log(f: PassFigures) -> None:
    log.info("symbols: %s commits read now, %s before; %s graph commits wait for the file pass",
             f.commits_read, f.already_read, f.files_not_read_yet)
    log.info("symbols: %s Python file changes (%s not parsed: no symbol claims for them; %s not regular "
             "files); %s file changes in languages without a parser", f.python_files, f.parse_failed,
             f.not_regular, f.unsupported_files)
    log.info("symbols: %s blobs needed, %s fetched (%s bytes of pack, %.1f s); diff and parse %.1f s",
             f.blobs_needed, f.blobs_fetched, f.blob_bytes_fetched, f.fetch_seconds, f.parse_seconds)
    log.info("symbols: %s new symbol nodes, %s new modifies_symbol edges, %s moves (identical source only), "
             "%s not linked because that source was moved more than once",
             f.symbols_added, f.edges_added, f.moves_added, f.moves_ambiguous)


# -- dg status ----------------------------------------------------------------------------


def status(conn) -> list[dict] | None:
    """Per repository: the last symbol pass and what the symbol data holds. None before migration
    0031 or before any pass, so `dg status` says nothing about a pass that never ran."""
    if conn.execute("SELECT to_regclass('public.symbol_ingestion_pass') IS NULL AS missing").fetchone()["missing"]:
        return None
    rows = conn.execute(
        """
        SELECT r.external_id AS repo, p.*,
               (SELECT count(*) FROM node n WHERE n.repo_node_id = r.id AND n.node_type::text = 'symbol') AS symbols,
               (SELECT count(*) FROM edge e JOIN node s ON s.id = e.src_node_id
                 WHERE s.repo_node_id = r.id AND e.edge_type::text = 'modifies_symbol'
                   AND e.valid_to IS NULL AND e.retracted_at IS NULL) AS changes,
               (SELECT count(*) FROM edge e JOIN node s ON s.id = e.src_node_id
                 WHERE s.repo_node_id = r.id AND e.edge_type::text = 'moved_from'
                   AND e.valid_to IS NULL AND e.retracted_at IS NULL) AS moves,
               (SELECT count(*) FROM commit_files cf JOIN node n ON n.id = cf.commit_node_id
                 WHERE n.repo_node_id = r.id AND cf.outcome = 'extracted') AS file_commits,
               (SELECT count(*) FROM commit_symbols cs JOIN node n ON n.id = cs.commit_node_id
                 WHERE n.repo_node_id = r.id AND cs.outcome = 'extracted') AS commits_read,
               (SELECT coalesce(sum(cs.python_files), 0) FROM commit_symbols cs JOIN node n ON n.id = cs.commit_node_id
                 WHERE n.repo_node_id = r.id) AS python_total,
               (SELECT coalesce(sum(cs.parse_failed), 0) FROM commit_symbols cs JOIN node n ON n.id = cs.commit_node_id
                 WHERE n.repo_node_id = r.id) AS parse_failed_total,
               (SELECT coalesce(jsonb_agg(jsonb_build_array(u.extension, u.files) ORDER BY u.files DESC, u.extension), '[]')
                  FROM (SELECT cu.extension, sum(cu.files)::int AS files FROM commit_symbol_unsupported cu
                          JOIN node n ON n.id = cu.commit_node_id WHERE n.repo_node_id = r.id
                         GROUP BY 1) u) AS unsupported
          FROM (SELECT DISTINCT ON (repo_node_id) * FROM symbol_ingestion_pass
                 ORDER BY repo_node_id, id DESC) p
          JOIN node r ON r.id = p.repo_node_id
         ORDER BY r.external_id
        """).fetchall()
    return [dict(r) for r in rows] or None


def status_lines(passes: list[dict], *, dim=lambda s: s, yellow=lambda s: s) -> list[str]:
    from .render import safe

    lines = []
    for p in passes:
        lines.append(f"  {safe(p['repo'])}  {p['symbols']} Python functions and classes, {p['changes']} symbol "
                     f"changes, {p['moves']} moves  "
                     + dim(f"({p['commits_read']} of {p['file_commits']} file-read commits read)"))
        when = p["finished_at"] or p["started_at"]
        if p["outcome"] != "ok":
            lines.append(f"    last pass {when:%Y-%m-%d %H:%M}: {yellow('failed')}: {safe(p['error'] or '')}")
        else:
            lines.append(f"    last pass {when:%Y-%m-%d %H:%M}: {p['commits_read']} commits read, "
                         f"{p['blobs_fetched']} blobs fetched ({p['blob_bytes_fetched']:,} bytes)")
        if p["parse_failed_total"]:
            lines.append(f"    {yellow(str(p['parse_failed_total']))} of {p['python_total']} Python file changes "
                         "not parsed: no symbol claim is made for them")
        unsupported = p["unsupported"] or []
        total = sum(n for _e, n in unsupported)
        if total:
            top = ", ".join(f"{e} {n}" for e, n in unsupported[:6])
            more = f", {len(unsupported) - 6} more" if len(unsupported) > 6 else ""
            lines.append(f"    language not supported: {total} file changes ({top}{more}); "
                         "no symbol claim is made for them")
    return lines
