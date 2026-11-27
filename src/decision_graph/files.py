"""Which files each commit changed: `file` nodes and `modifies` edges from the clone (#148).

Joins the clone to the graph on sha and accounts for every commit on both sides (ADR 0005):
- a graph commit is read once and marked `extracted` (with how many paths, possibly 0), or marked
  `not_in_clone` and tried again next pass (a force-pushed or deleted PR branch is the usual cause);
- a default-branch commit in the clone, committed since the commits window began, with no commit
  node, is counted as clone-only; if it was committed after the last commits poll, that poll could
  not have seen it, and it is counted as explained.

Every edge is explicit: Git states "commit X changed path Y". Edge time follows the commit's other
edges (`depends_on`): observed_at = valid_from = the commit's committer time. A merge is read against
its first parent under its own extractor name, so co-change work (#151) can leave merges out.

Renames (#149): a delete and an add in one commit with the same blob id are linked by a
`renamed_from` edge (new file -> old file), and the commit is kept in `file_rename`. Only that exact
case: no similarity score, and the clone stays blob-less. A blob id that appears more than once on
either side (two copies of one LICENSE) is not paired, because which became which is a guess; it is
counted instead. The empty blob, submodules, and a file that became a symlink (or back) are never
paired. Commits read before rename detection existed are looked at again once (`renames_read`).

No walk reads `modifies` or `renamed_from`, and untyped retrieval skips `file` nodes, so this
changes no answer except `dg query --path`'s.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass

from . import db, gitclone
from .extractors import Context

log = logging.getLogger(__name__)

EXTRACTOR = "git_diff_tree"
EXTRACTOR_MERGE = "git_merge_first_parent"
EXTRACTOR_RENAME = "git_exact_rename"
BATCH = 500  # commits per git call and per database commit


@dataclass
class PassFigures:
    outcome: str = "ok"
    error: str | None = None
    graph_commits: int = 0
    extracted: int = 0
    already_extracted: int = 0
    not_in_clone: int = 0
    merges: int = 0
    clone_only_in_window: int = 0
    clone_only_after_last_poll: int = 0
    files_added: int = 0
    edges_added: int = 0
    renames_added: int = 0
    renames_ambiguous: int = 0
    renames_backfilled: int = 0

    @property
    def unexplained(self) -> int:
        """Clone-only commits the last poll could have seen. #148 asks for 0."""
        return self.clone_only_in_window - self.clone_only_after_last_poll


def ingest_files(ctx: Context, run_id: int | None = None, *, clone_dir: str | None = None,
                 remote: str | None = None) -> PassFigures:
    """One pass. A clone that can't be made or refreshed is recorded on the pass, not raised.
    A database error does raise; `dg ingest` runs this after post-processing, so that costs the
    run its file edges, never its Decisions or tiers."""
    conn = ctx.conn
    owner, name = ctx.settings.owner, ctx.settings.name
    figures = PassFigures()
    started = conn.execute("SELECT now() AS t").fetchone()["t"]
    try:
        path = gitclone.clone_path(clone_dir or ctx.settings.clone_dir or gitclone.default_clone_dir(),
                                   owner, name)
        clone = gitclone.Clone(path, remote or gitclone.remote_url(owner, name))
        log.info("files: syncing clone at %s", path)
        clone.sync()
    except gitclone.CloneError as exc:
        figures.outcome, figures.error = "clone_failed", str(exc)
        log.warning("files: %s; no file edges this pass", exc)
        _record(ctx, run_id, started, figures)
        return figures

    files_before = _file_count(ctx)
    edges_before = ctx.stats.edges
    rename_edges = [0]  # new renamed_from edges, so edges_added stays "new modifies edges"

    rows = conn.execute(
        """
        SELECT n.id, c.sha, c.committed_at, cf.outcome, cf.renames_read
          FROM node n
          JOIN commit c ON c.node_id = n.id
          LEFT JOIN commit_files cf ON cf.commit_node_id = n.id
         WHERE n.repo_node_id = %s AND n.node_type = 'commit'
         ORDER BY c.committed_at NULLS LAST, n.id
        """,
        (ctx.repo_node_id,),
    ).fetchall()
    figures.graph_commits = len(rows)
    todo = [r for r in rows if r["outcome"] != "extracted"]
    figures.already_extracted = len(rows) - len(todo)

    for start in range(0, len(todo), BATCH):
        batch = todo[start:start + BATCH]
        try:
            present = clone.present([r["sha"] for r in batch])
            readable = [r["sha"] for r in batch if r["sha"] in present]
            parents = clone.parents(readable)
            changes = clone.changes(readable)
        except gitclone.CloneError as exc:
            figures.outcome, figures.error = "clone_failed", f"reading the clone: {exc}"
            log.warning("files: %s", figures.error)
            conn.rollback()
            break
        for r in batch:
            if r["sha"] not in present:
                _mark(ctx, r["id"], "not_in_clone")
                figures.not_in_clone += 1
                continue
            merge = parents.get(r["sha"], 0) > 1
            mine = changes.get(r["sha"], [])
            ids = {c.path: _write_change(ctx, r, c, EXTRACTOR_MERGE if merge else EXTRACTOR) for c in mine}
            _write_renames(ctx, r, mine, ids, figures, rename_edges)
            _mark(ctx, r["id"], "extracted", parents=parents.get(r["sha"]), files=len(mine))
            figures.extracted += 1
            figures.merges += merge
        conn.commit()

    if figures.outcome == "ok":
        _backfill_renames(ctx, clone, [r for r in rows if r["outcome"] == "extracted"
                                       and not r["renames_read"]], figures, rename_edges)
    if figures.outcome == "ok":
        _reconcile(ctx, clone, {r["sha"] for r in rows}, figures)
    figures.files_added = _file_count(ctx) - files_before
    figures.edges_added = ctx.stats.edges - edges_before - rename_edges[0]
    _record(ctx, run_id, started, figures)
    _log(figures)
    return figures


def _write_change(ctx: Context, commit: dict, change: gitclone.Change, extractor: str) -> int:
    file_id = _file_node(ctx, change.path)
    db.upsert_detail(ctx.conn, "file", file_id, path=change.path)
    edge_id = ctx.edge(src=commit["id"], dst=file_id, edge_type="modifies", extractor=extractor,
                       source_ref=commit["sha"], observed_at=commit["committed_at"])
    if edge_id is not None:
        ctx.conn.execute(
            "INSERT INTO file_change (edge_id, change) VALUES (%s, %s) "
            "ON CONFLICT (edge_id) DO UPDATE SET change = EXCLUDED.change",
            (edge_id, change.status),
        )
    return file_id


def _file_node(ctx: Context, path: str) -> int:
    return ctx.node(node_type="file", external_id=path, title=path)


def _kind(mode: str) -> str | None:
    """What a mode says the entry is: a file (any permission bits) or a symlink. Anything else
    (a submodule, nothing) is never one end of a rename."""
    if mode == gitclone.SUBMODULE_MODE:
        return None
    return {"100": "file", "120": "symlink"}.get(mode[:3])


def exact_renames(changes: list[gitclone.Change]) -> tuple[list[tuple[str, str]], int]:
    """(old path, new path) for each delete and add in one commit with the identical blob, and how
    many added paths were left unpaired because that blob was deleted or added more than once.

    Pure, so the rule is testable without git. A pair needs the blob exactly once on each side,
    the same kind on both (file stays file, symlink stays symlink; the executable bit may change),
    and not the empty blob, which every empty file shares.
    """
    deleted: dict[tuple[str, str], list[str]] = {}
    added: dict[tuple[str, str], list[str]] = {}
    for c in changes:
        if c.status == "deleted":
            blob, kind, side = c.old_blob, _kind(c.old_mode), deleted
        elif c.status == "added":
            blob, kind, side = c.new_blob, _kind(c.new_mode), added
        else:
            continue
        if kind is None or blob in (gitclone.NULL_SHA, gitclone.EMPTY_BLOB):
            continue
        side.setdefault((blob, kind), []).append(c.path)
    pairs, ambiguous = [], 0
    for key, new_paths in added.items():
        old_paths = deleted.get(key)
        if not old_paths:
            continue
        if len(old_paths) == 1 and len(new_paths) == 1:
            pairs.append((old_paths[0], new_paths[0]))
        else:
            ambiguous += len(new_paths)
    return sorted(pairs), ambiguous


def _write_renames(ctx: Context, commit: dict, changes: list[gitclone.Change], ids: dict[str, int],
                   figures: PassFigures, rename_edges: list[int]) -> None:
    pairs, ambiguous = exact_renames(changes)
    figures.renames_ambiguous += ambiguous
    for old, new in pairs:
        old_id = ids.get(old) or _file_node(ctx, old)
        new_id = ids.get(new) or _file_node(ctx, new)
        before = ctx.stats.edges
        edge_id = ctx.edge(src=new_id, dst=old_id, edge_type="renamed_from", extractor=EXTRACTOR_RENAME,
                           source_ref=commit["sha"], observed_at=commit["committed_at"])
        rename_edges[0] += ctx.stats.edges - before
        if edge_id is None:
            continue
        # The commit goes in file_rename, never only in source_ref: a second sighting (a merge
        # repeating its branch's rename, a path renamed away and back) would overwrite that.
        figures.renames_added += ctx.conn.execute(
            "INSERT INTO file_rename (edge_id, commit_node_id, renamed_at) VALUES (%s, %s, %s) "
            "ON CONFLICT DO NOTHING", (edge_id, commit["id"], commit["committed_at"])).rowcount


def _backfill_renames(ctx: Context, clone: gitclone.Clone, rows: list[dict], figures: PassFigures,
                      rename_edges: list[int]) -> None:
    """Commits read before rename detection existed. Only one with both a deleted and an added
    path can hold a rename, so only those cost a git call; the rest are marked without one."""
    if not rows:
        return
    both = {r["commit"] for r in ctx.conn.execute(
        """
        SELECT e.src_node_id AS commit FROM edge e JOIN file_change fc ON fc.edge_id = e.id
         WHERE e.edge_type = 'modifies' AND e.src_node_id = ANY(%s)
           AND e.valid_to IS NULL AND e.retracted_at IS NULL
         GROUP BY 1 HAVING bool_or(fc.change = 'deleted') AND bool_or(fc.change = 'added')
        """, ([r["id"] for r in rows],)).fetchall()}
    for start in range(0, len(rows), BATCH):
        batch = rows[start:start + BATCH]
        look = [r for r in batch if r["id"] in both]
        try:
            changes = clone.changes([r["sha"] for r in look])
        except gitclone.CloneError as exc:
            figures.outcome, figures.error = "clone_failed", f"reading the clone for renames: {exc}"
            log.warning("files: %s", figures.error)
            ctx.conn.rollback()
            return
        for r in look:
            _write_renames(ctx, r, changes.get(r["sha"], []), {}, figures, rename_edges)
        ctx.conn.execute("UPDATE commit_files SET renames_read = true WHERE commit_node_id = ANY(%s)",
                         ([r["id"] for r in batch],))
        figures.renames_backfilled += len(batch)
        ctx.conn.commit()


def _mark(ctx: Context, commit_node_id: int, outcome: str, *, parents: int | None = None,
          files: int = 0) -> None:
    ctx.conn.execute(
        """
        INSERT INTO commit_files (commit_node_id, outcome, parents, files, checked_at, renames_read)
        VALUES (%s, %s, %s, %s, now(), %s)
        ON CONFLICT (commit_node_id) DO UPDATE
           SET outcome = EXCLUDED.outcome, parents = EXCLUDED.parents,
               files = EXCLUDED.files, checked_at = now(), renames_read = EXCLUDED.renames_read
        """,
        (commit_node_id, outcome, parents, files, outcome == "extracted"),
    )


def _reconcile(ctx: Context, clone: gitclone.Clone, graph_shas: set[str], figures: PassFigures) -> None:
    cursor = ctx.conn.execute(
        "SELECT window_floor, updated_at FROM ingestion_cursor WHERE repo_node_id = %s AND resource = 'commits'",
        (ctx.repo_node_id,),
    ).fetchone()
    if not cursor or cursor["window_floor"] is None:
        log.info("files: commits never polled, so there is no window to reconcile the clone against")
        return
    try:
        in_window = clone.commits_since(cursor["window_floor"])
    except gitclone.CloneError as exc:
        figures.outcome, figures.error = "clone_failed", f"listing the clone: {exc}"
        return
    last_poll = cursor["updated_at"].timestamp() if cursor["updated_at"] else None
    for sha, committed in in_window.items():
        if sha in graph_shas:
            continue
        figures.clone_only_in_window += 1
        if last_poll is not None and committed > last_poll:
            figures.clone_only_after_last_poll += 1


def _file_count(ctx: Context) -> int:
    return ctx.conn.execute(
        "SELECT count(*) AS n FROM node WHERE repo_node_id = %s AND node_type = 'file'",
        (ctx.repo_node_id,),
    ).fetchone()["n"]


def _record(ctx: Context, run_id: int | None, started, figures: PassFigures) -> None:
    values = asdict(figures)
    cols = ", ".join(values)
    marks = ", ".join(f"%({k})s" for k in values)
    ctx.conn.execute(
        f"INSERT INTO file_ingestion_pass (repo_node_id, run_id, started_at, finished_at, {cols}) "
        f"VALUES (%(repo)s, %(run)s, %(started)s, now(), {marks})",
        {"repo": ctx.repo_node_id, "run": run_id, "started": started, **values},
    )
    ctx.conn.commit()


def _log(f: PassFigures) -> None:
    log.info("files: %s graph commits: %s read now, %s read before, %s not in the clone (%s merges "
             "read against their first parent)", f.graph_commits, f.extracted, f.already_extracted,
             f.not_in_clone, f.merges)
    log.info("files: %s new file nodes, %s new modifies edges", f.files_added, f.edges_added)
    log.info("files: %s renames recorded (identical content only); %s added paths not linked because "
             "that content was deleted or added more than once; %s earlier commits checked for renames",
             f.renames_added, f.renames_ambiguous, f.renames_backfilled)
    log.info("files: clone-only commits in the window: %s (%s committed after the last commits poll; "
             "%s unexplained)", f.clone_only_in_window, f.clone_only_after_last_poll, f.unexplained)
