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

No walk reads `modifies` and untyped retrieval skips `file` nodes, so this changes no answer.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass

from . import db, gitclone
from .extractors import Context

log = logging.getLogger(__name__)

EXTRACTOR = "git_diff_tree"
EXTRACTOR_MERGE = "git_merge_first_parent"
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

    rows = conn.execute(
        """
        SELECT n.id, c.sha, c.committed_at, cf.outcome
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
            for change in changes.get(r["sha"], []):
                _write_change(ctx, r, change, EXTRACTOR_MERGE if merge else EXTRACTOR)
            _mark(ctx, r["id"], "extracted", parents=parents.get(r["sha"]),
                  files=len(changes.get(r["sha"], [])))
            figures.extracted += 1
            figures.merges += merge
        conn.commit()

    if figures.outcome == "ok":
        _reconcile(ctx, clone, {r["sha"] for r in rows}, figures)
    figures.files_added = _file_count(ctx) - files_before
    figures.edges_added = ctx.stats.edges - edges_before
    _record(ctx, run_id, started, figures)
    _log(figures)
    return figures


def _write_change(ctx: Context, commit: dict, change: gitclone.Change, extractor: str) -> None:
    file_id = ctx.node(node_type="file", external_id=change.path, title=change.path)
    db.upsert_detail(ctx.conn, "file", file_id, path=change.path)
    edge_id = ctx.edge(src=commit["id"], dst=file_id, edge_type="modifies", extractor=extractor,
                       source_ref=commit["sha"], observed_at=commit["committed_at"])
    if edge_id is not None:
        ctx.conn.execute(
            "INSERT INTO file_change (edge_id, change) VALUES (%s, %s) "
            "ON CONFLICT (edge_id) DO UPDATE SET change = EXCLUDED.change",
            (edge_id, change.status),
        )


def _mark(ctx: Context, commit_node_id: int, outcome: str, *, parents: int | None = None,
          files: int = 0) -> None:
    ctx.conn.execute(
        """
        INSERT INTO commit_files (commit_node_id, outcome, parents, files, checked_at)
        VALUES (%s, %s, %s, %s, now())
        ON CONFLICT (commit_node_id) DO UPDATE
           SET outcome = EXCLUDED.outcome, parents = EXCLUDED.parents,
               files = EXCLUDED.files, checked_at = now()
        """,
        (commit_node_id, outcome, parents, files),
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
    log.info("files: clone-only commits in the window: %s (%s committed after the last commits poll; "
             "%s unexplained)", f.clone_only_in_window, f.clone_only_after_last_poll, f.unexplained)
