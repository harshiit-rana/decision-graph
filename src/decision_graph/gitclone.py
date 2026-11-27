"""A local bare clone of the target repository, read for which files each commit changed (#148).

ADR 0005 chose a clone over the API: it costs nothing against the rate limit and has no pagination
ceiling. The clone is a partial one (`--filter=blob:none`): commits and trees only, no file
contents, which is all a list of changed paths needs (flask: 4.1 MB, 1.8 s, measured 2026-11-18).

The repository and the remote are untrusted, so git runs boxed in:
- the URL is built from a validated owner and name, never taken from an API field, and every
  positional argument follows `--`;
- only https is allowed (plus `file` when a test passes a local path), with no credential helper,
  no prompt (`GIT_TERMINAL_PROMPT=0`) and no user or system config, so git can't find a stored
  token, and a repository that won't clone anonymously fails fast instead of hanging. TraceMind's own
  GitHub token is never given to git: that would change the auth boundary ADR 0007 has yet to settle;
- hooks point at a directory that does not exist, submodules and LFS filters are off, and
  `GIT_NO_LAZY_FETCH=1` stops a partial clone from quietly downloading blobs. Nothing in the
  clone is ever checked out or executed: it is bare.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

# GitHub owners are letters, digits and hyphens; repository names add `.` and `_`.
_SAFE_PART = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SHA = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
# Without rename or copy detection, these are all diff-tree can report for a commit.
STATUS = {"A": "added", "M": "modified", "D": "deleted", "T": "type_changed"}
TIMEOUT = 600  # seconds, per git call: a hung network fetch must not hold the writer lock forever


class CloneError(RuntimeError):
    """The clone could not be made or refreshed. Recorded on the pass; the run carries on."""


def validate(owner: str, name: str) -> None:
    for part in (owner, name):
        if not _SAFE_PART.match(part) or part in (".", "..") or ".." in part:
            raise CloneError(f"refusing to clone: {part!r} is not a plain GitHub owner or name")


def remote_url(owner: str, name: str) -> str:
    validate(owner, name)
    return f"https://github.com/{owner}/{name}.git"


def clone_path(base: str | os.PathLike, owner: str, name: str) -> Path:
    validate(owner, name)
    return Path(base) / owner / f"{name}.git"


def default_clone_dir() -> str:
    return os.environ.get("DG_CLONE_DIR") or str(Path.home() / ".cache" / "decision-graph" / "clones")


def decode_path(raw: bytes) -> str:
    """A path as text, one-to-one: no two different byte strings give the same result.

    Valid UTF-8 decodes as itself. An undecodable byte becomes `\\xNN`, and a literal backslash
    becomes `\\\\`, so a real file named `a\\xff` can't collide with the byte path `a<0xff>`.
    (Plain backslashreplace, which migration 0020's comment names, escapes only the first half.)
    """
    out = []
    for ch in raw.decode("utf-8", "surrogateescape"):
        if ch == "\\":
            out.append("\\\\")
        elif "\udc80" <= ch <= "\udcff":
            out.append(f"\\x{ord(ch) - 0xDC00:02x}")
        else:
            out.append(ch)
    return "".join(out)


NULL_SHA = "0" * 40
# The empty file. Every empty file has this id, so two of them say nothing about each other (#149).
EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
SUBMODULE_MODE = "160000"


@dataclass(frozen=True)
class Change:
    status: str  # a value of STATUS
    path: str
    # From `--raw`: the blob ids and modes either side (all-zero / "000000" where there is none).
    old_blob: str = NULL_SHA
    new_blob: str = NULL_SHA
    old_mode: str = "000000"
    new_mode: str = "000000"


class Clone:
    def __init__(self, path: Path, remote: str) -> None:
        self.path = Path(path)
        self.remote = remote

    # -- running git ------------------------------------------------------------------

    def _config(self) -> list[str]:
        protocols = ["-c", "protocol.allow=never", "-c", "protocol.https.allow=always"]
        if not self.remote.startswith("https://"):
            protocols += ["-c", "protocol.file.allow=always"]  # tests only: a local path remote
        return [
            *protocols,
            "-c", f"core.hooksPath={self.path / 'dg-no-hooks'}",
            "-c", "credential.helper=",
            "-c", "core.askPass=",
            "-c", "core.fsmonitor=false",
            "-c", "core.quotePath=false",
            "-c", "submodule.recurse=false",
            "-c", "fetch.recurseSubmodules=false",
            "-c", "filter.lfs.smudge=",
            "-c", "filter.lfs.process=",
            "-c", "filter.lfs.required=false",
            "-c", "gc.auto=0",
        ]

    @staticmethod
    def _env() -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update({
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "GCM_INTERACTIVE": "never",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "LC_ALL": "C",
        })
        return env

    def git(self, *args: str, input: bytes | None = None, cwd_repo: bool = True) -> bytes:
        cmd = ["git", *self._config()]
        if cwd_repo:
            cmd += ["--git-dir", str(self.path)]
        cmd += list(args)
        try:
            done = subprocess.run(cmd, input=input, capture_output=True, env=self._env(), timeout=TIMEOUT)
        except FileNotFoundError as exc:
            raise CloneError("git is not installed (ADR 0005 needs it for file ingestion)") from exc
        except subprocess.TimeoutExpired as exc:
            raise CloneError(f"git {args[0]} took over {TIMEOUT} s") from exc
        if done.returncode != 0:
            err = done.stderr.decode("utf-8", "replace").strip().splitlines()
            raise CloneError(f"git {args[0]} failed: {err[-1] if err else done.returncode}")
        return done.stdout

    # -- clone and fetch --------------------------------------------------------------

    def sync(self) -> None:
        """Clone if absent, else fetch. Branch heads and every PR's head, never tags or blobs."""
        if self.path.exists():
            have = self.git("config", "--get", "remote.origin.url").decode().strip()
            if have != self.remote:
                raise CloneError(f"{self.path} is a clone of something else; not touching it")
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + f".partial-{os.getpid()}")
            shutil.rmtree(tmp, ignore_errors=True)
            try:
                self.git("clone", "--bare", "--filter=blob:none", "--no-tags", "--quiet",
                         "--", self.remote, str(tmp), cwd_repo=False)
                Clone(tmp, self.remote).git("config", "remote.origin.fetch", "+refs/heads/*:refs/heads/*")
                Clone(tmp, self.remote).git("config", "--add", "remote.origin.fetch",
                                            "+refs/pull/*/head:refs/pull/*/head")
                tmp.rename(self.path)  # a half-made clone is never mistaken for a whole one
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        # PR heads: commits on pull-request branches are in the graph (via /pulls/N/commits) but
        # not on any branch, so without these the reconciliation would be dominated by them.
        self.git("fetch", "--quiet", "--prune", "--no-tags", "--no-recurse-submodules", "origin")

    # -- reading ----------------------------------------------------------------------

    def present(self, shas: list[str]) -> set[str]:
        """Which of these commits the clone has. Never fetches a missing one."""
        if not shas:
            return set()
        out = self.git("cat-file", "--batch-check=%(objectname) %(objecttype)",
                       input=("\n".join(shas) + "\n").encode())
        found = set()
        for line in out.decode().splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == "commit":
                found.add(parts[0])
        return found

    def parents(self, shas: list[str]) -> dict[str, int]:
        if not shas:
            return {}
        out = self.git("rev-list", "--no-walk=unsorted", "--parents", "--stdin",
                       input=("\n".join(shas) + "\n").encode())
        return {p[0]: len(p) - 1 for p in (line.split() for line in out.decode().splitlines()) if p}

    def changes(self, shas: list[str]) -> dict[str, list[Change]]:
        """Each commit's changed paths: a merge against its first parent, a root against nothing.

        A commit that changed nothing is absent from git's output altogether (not even its
        header), so every requested sha is seeded with an empty list first.
        """
        result: dict[str, list[Change]] = {s: [] for s in shas}
        if not shas:
            return result
        out = self.git("diff-tree", "--stdin", "-z", "-r", "--root", "--no-renames",
                       "--diff-merges=first-parent", "--raw", "--no-abbrev",
                       input=("\n".join(shas) + "\n").encode())
        tokens = out.split(b"\0")
        current: str | None = None
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if not tok:
                i += 1
                continue
            # An entry is `:<old mode> <new mode> <old blob> <new blob> <status>` then the path; a
            # header is a bare sha. So even a path that looks like a sha is read as a path, because
            # it always follows an entry's metadata.
            if tok.startswith(b":") and current is not None:
                meta = tok[1:].decode().split(" ")
                if len(meta) != 5 or i + 1 >= len(tokens):
                    raise CloneError("diff-tree output ended inside an entry")
                old_mode, new_mode, old_blob, new_blob, status = meta
                path = decode_path(tokens[i + 1])
                if status not in STATUS:
                    raise CloneError(f"unexpected diff-tree status {status!r} for {path!r}")
                result.setdefault(current, []).append(
                    Change(STATUS[status], path, old_blob, new_blob, old_mode, new_mode))
                i += 2
                continue
            header = tok.decode()
            if not _SHA.match(header):
                raise CloneError(f"unexpected diff-tree output {header[:60]!r}")
            current = header
            i += 1
        return result

    def commits_since(self, since: datetime) -> dict[str, int]:
        """Commits reachable from HEAD (the default branch) committed since `since`, with their
        committer time (epoch seconds). The clone-side half of the reconciliation.

        `--since` here, like the API's `since` on /commits, filters by committer date.
        """
        stamp = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        out = self.git("log", "--format=%H %ct", f"--since={stamp}", "HEAD", "--")
        result = {}
        for line in out.decode().splitlines():
            sha, _, ts = line.partition(" ")
            if sha:
                result[sha] = int(ts)
        return result
