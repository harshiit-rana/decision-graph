"""Evidence that changed after it was ingested (issue #180). Flagged, never rewritten.

Two kinds:

- **A body edited after ingestion** (`changed_since_ingestion`). Re-reading an issue or pull
  request overwrites its stored body; #121 ends or retracts the edges an edit took away. The
  replaced text goes to `body_revision` (migration 0024) with both sha256 hashes, so the basis an
  edge was extracted from stays retrievable, and an answer citing that artifact says the text
  changed and when it was noticed. It doesn't say what changed or whether it matters.
- **A path that isn't at HEAD any more** (`path_moved`, `path_deleted`), for `--path` answers.
  Checked against TraceMind's own clone (#148), whose HEAD is the default branch as of the last
  ingest's fetch, not the live repository. A missing path is followed forward through recorded
  renames (#149, identical content only): if a later name exists at HEAD, it moved there; if
  none does, it is reported deleted, which can also mean it was renamed with edits (git records
  no rename for those). No clone means not checked, said so, never guessed.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

CHANGED = "changed_since_ingestion"
MOVED = "path_moved"
DELETED = "path_deleted"
PRESENT = "present"

BODY_CAVEAT = ("The repository edited this text after TraceMind first read it. Answers use the "
               "current text; the replaced text is kept (body_revision). This says it changed, "
               "not what changed or whether the evidence still holds.")
HEAD_CAVEAT = ("Checked against TraceMind's clone at the commit shown, which is the default "
               "branch as of the last ingest, not the live repository. \"Deleted\" also covers a "
               "rename with edits, which git records as a delete and an add.")


def sha256(text: str | None) -> str:
    return hashlib.sha256((text or "").encode("utf-8", "surrogatepass")).hexdigest()


def has_table(conn) -> bool:
    return conn.execute("SELECT to_regclass('public.body_revision') IS NOT NULL AS t").fetchone()["t"]


def record(conn, node_id: int, old_body: str | None, new_body: str | None,
           source_updated_at: datetime | None) -> bool:
    """Keep the replaced body when the repository's text changed. False when it didn't, or the
    database predates migration 0024 (the extractor must keep working there)."""
    old, new = sha256(old_body), sha256(new_body)
    if old == new or not has_table(conn):
        return False
    conn.execute(
        "INSERT INTO body_revision (node_id, old_body, old_sha256, new_sha256, source_updated_at) "
        "VALUES (%s, %s, %s, %s, %s)", (node_id, old_body, old, new, source_updated_at))
    return True


@dataclass(frozen=True)
class BodyChange:
    revisions: int
    first_noticed_at: datetime
    last_noticed_at: datetime
    last_edited_at: datetime | None

    def doc(self) -> dict[str, Any]:
        return {"flag": CHANGED, "revisions": self.revisions,
                "first_noticed_at": self.first_noticed_at, "last_noticed_at": self.last_noticed_at,
                "last_edited_at": self.last_edited_at, "caveat": BODY_CAVEAT}


def body_changes(conn, node_ids) -> dict[int, BodyChange]:
    ids = sorted({int(n) for n in node_ids if n is not None})
    if not ids or not has_table(conn):
        return {}
    rows = conn.execute(
        "SELECT node_id, count(*) AS n, min(noticed_at) AS first, max(noticed_at) AS last, "
        "max(source_updated_at) AS edited FROM body_revision WHERE node_id = ANY(%s) GROUP BY node_id",
        (ids,)).fetchall()
    return {r["node_id"]: BodyChange(r["n"], r["first"], r["last"], r["edited"]) for r in rows}


def original_bodies(conn, node_id: int) -> list[dict[str, Any]]:
    """Every replaced text for one node, oldest first: the evidence basis, retrievable."""
    if not has_table(conn):
        return []
    return [dict(r) for r in conn.execute(
        "SELECT old_body, old_sha256, new_sha256, source_updated_at, noticed_at FROM body_revision "
        "WHERE node_id = %s ORDER BY noticed_at, id", (node_id,)).fetchall()]


def label(doc: Any, changes: dict[int, BodyChange]) -> None:
    """Add `evidence_changed` beside every node in a JSON answer that has a revision, in place."""
    if not changes:
        return
    if isinstance(doc, dict):
        nid = doc.get("node_id")
        if isinstance(nid, int) and nid in changes and "type" in doc:
            doc["evidence_changed"] = changes[nid].doc()
        for v in list(doc.values()):
            label(v, changes)
    elif isinstance(doc, list):
        for v in doc:
            label(v, changes)


def text_lines(changes: dict[int, BodyChange], refs: dict[int, str]) -> list[str]:
    """One line per changed artifact an answer cites, for the text renderers."""
    out = []
    for nid in sorted(changes, key=lambda n: refs.get(n, "")):
        c = changes[nid]
        edited = f"edited {c.last_edited_at:%Y-%m-%d}, " if c.last_edited_at else ""
        out.append(f"{refs.get(nid, f'node {nid}')}: body changed since ingestion ({edited}noticed "
                   f"{c.last_noticed_at:%Y-%m-%d}); the original is kept")
    return out


# ---------------------------------------------------------------------------
# Paths at HEAD
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PathStatus:
    path: str
    status: str  # PRESENT | MOVED | DELETED
    moved_to: str | None = None


def head_check(clone_dir: str | Path, paths: list[str],
               later_names: dict[str, list[str]]) -> dict[str, Any]:
    """Which of `paths` exist at the clone's HEAD; for each missing one, whether a later name
    (from recorded renames, nearest first) does. Never raises: a problem is `checked: false`."""
    from . import gitclone

    path = Path(clone_dir)
    if not path.exists():
        return {"checked": False, "reason": "no_clone",
                "detail": "TraceMind has no clone of this repository here, so paths at HEAD were "
                          "not checked."}
    clone = gitclone.Clone(path, "")
    try:
        head = clone.git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        when = clone.git("show", "-s", "--format=%cI", head).decode().strip()
        listing = clone.git("ls-tree", "-r", "-z", "--name-only", "--full-tree", head)
    except gitclone.CloneError as exc:
        return {"checked": False, "reason": "clone_unreadable", "detail": str(exc)}
    at_head = {gitclone.decode_path(p) for p in listing.split(b"\0") if p}
    statuses = []
    for p in paths:
        if p in at_head:
            statuses.append(PathStatus(p, PRESENT))
            continue
        to = next((n for n in later_names.get(p, []) if n in at_head), None)
        statuses.append(PathStatus(p, MOVED, to) if to else PathStatus(p, DELETED))
    return {"checked": True, "head": head, "head_committed_at": when, "files": statuses,
            "caveat": HEAD_CAVEAT}


def head_doc(check: dict[str, Any]) -> dict[str, Any]:
    if not check.get("checked"):
        return {"checked": False, "reason": check["reason"], "detail": check["detail"]}
    changed = [s for s in check["files"] if s.status != PRESENT]
    return {
        "checked": True, "head": check["head"], "head_committed_at": check["head_committed_at"],
        "present": sum(1 for s in check["files"] if s.status == PRESENT),
        "changed": [{"path": s.path, "flag": s.status, "moved_to": s.moved_to} for s in changed],
        "caveat": HEAD_CAVEAT,
    }
