"""What the repository itself declares in files (#187): ADR files and import-linter contracts.

Read from TraceMind's own clone (gitclone.py) at the default branch's HEAD. The clone is bare
and blob-less, so the tree (which paths exist) costs nothing, but reading a file's text means
downloading its blob: this pass fetches exactly the blobs of the candidate files below, by id,
in one explicit `git fetch`, and counts them (`blobs_fetched`). Nothing is checked out or run.

What is read, and nothing looser:
- ADR files: `*.md` directly under a directory named `adr`, `adrs`, `decisions`,
  `decision-records` or `architecture-decisions` (any depth, any case), except README / index /
  toc / anything named like a template. Parsed as MADR (front matter, or `* Status:` bullets) or
  adr-tools (a `## Status` section); any other layout is kept as `unrecognised` with its title only.
- import-linter contracts: `.importlinter`, `setup.cfg` (`[importlinter:contract:ID]` sections)
  and `pyproject.toml` (`[[tool.importlinter.contracts]]`), at the top level, which is where
  import-linter looks by default. A config passed with `--config` from elsewhere is not seen.

What a node is: a `declared_decision`, never a `decision` (ADR 0003: a Decision exists only where
work landed; a file saying "we decided" is a statement). No Decision rule, walk or corroboration
rule reads it, untyped retrieval skips it, and its only edges are `mentions`, which no walk follows,
so no existing answer changes. Its links are only what the file's text states: a full github.com
URL to an issue, pull request or commit of this repository, or a full 40-hex sha. A bare `#N` is not
read (GitHub does not autolink it in a committed file, and "ADR #3" is not issue 3), and nothing is
linked by similarity (ADR 0001).

Everything taken from a file is repository text: untrusted, stored as written, rendered only as
counts by this module. `status_word` is one of five fixed words, set only when the status text
begins with it; otherwise it stays None, never guessed.
"""

from __future__ import annotations

import configparser
import hashlib
import json
import logging
import posixpath
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from . import db, gitclone, refs
from .extractors import Context

log = logging.getLogger(__name__)

EXTRACTOR_URL = "declared_file_url"
EXTRACTOR_SHA = "declared_file_sha"
EXTRACTORS = (EXTRACTOR_URL, EXTRACTOR_SHA)

MAX_BYTES = 256 * 1024   # a larger candidate is skipped and counted, not read
MAX_ADR_FILES = 1000     # past this, the rest are skipped and counted
MAX_FIELD = 300          # title / status text kept up to this many characters

ADR_PATH = re.compile(
    r"(?:^|/)(?:adr|adrs|decisions|decision-records|architecture-decisions)/([^/]+\.md)$",
    re.IGNORECASE)
NOT_AN_ADR = re.compile(r"^(?:readme|index|toc)\.md$|template", re.IGNORECASE)
LINTER_CONFIGS = (".importlinter", "setup.cfg", "pyproject.toml")
STATUS_WORDS = ("proposed", "accepted", "rejected", "deprecated", "superseded")
_SHA = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_LINK = re.compile(r"\[[^\]\n]*\]\(([^)\s]+)\)")


# ---------------------------------------------------------------------------
# Pure parsing: testable without git or a database
# ---------------------------------------------------------------------------


@dataclass
class Adr:
    format: str                        # 'madr' | 'adr-tools' | 'unrecognised'
    title: str | None = None
    status_text: str | None = None
    status_word: str | None = None
    date: str | None = None
    superseded_by: list[str] = field(default_factory=list)  # link targets as written


@dataclass
class Contract:
    ident: str
    name: str | None
    type: str | None
    fields: dict


def is_adr_path(path: str) -> bool:
    m = ADR_PATH.search(path)
    return bool(m) and not NOT_AN_ADR.search(m.group(1))


def adr_candidate(path: str) -> bool:
    """Under an ADR directory at all (read or skipped), so skips can be counted."""
    return bool(ADR_PATH.search(path))


def _clip(text: str | None) -> str | None:
    if text is None:
        return None
    text = text.strip()
    return text[:MAX_FIELD] if text else None


def status_word(status_text: str | None) -> str | None:
    """One of STATUS_WORDS when the text begins with it (any case), else None."""
    if not status_text:
        return None
    m = re.match(r"[\W_]*([A-Za-z]+)", status_text)
    word = m.group(1).lower() if m else ""
    return word if word in STATUS_WORDS else None


def _front_matter(lines: list[str]) -> tuple[dict[str, str], int]:
    """`key: value` lines between a leading `---` and the next `---`; no YAML library, on purpose:
    the file is untrusted and only flat string values are wanted."""
    if not lines or lines[0].strip() != "---":
        return {}, 0
    found: dict[str, str] = {}
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return found, i + 1
        key, sep, value = lines[i].partition(":")
        if sep and key.strip() and not key.startswith((" ", "\t")):
            found.setdefault(key.strip().lower(), value.strip().strip("'\""))
    return {}, 0  # never closed: not front matter


def parse_adr(text: str) -> Adr:
    lines = text.splitlines()
    front, start = _front_matter(lines)
    body = lines[start:]
    title = next((ln[2:].strip() for ln in body if ln.startswith("# ")), None)
    if not title:
        title = _clip(front.get("title"))

    def superseded(text_: str | None) -> list[str]:
        if not text_ or status_word(text_) != "superseded":
            return []
        return _LINK.findall(text_)

    if front.get("status"):
        st = _clip(front["status"])
        return Adr("madr", _clip(title), st, status_word(st), _clip(front.get("date")), superseded(st))

    # MADR 2: `* Status: ...` / `- Date: ...` bullets before the first `## ` heading.
    bullets: dict[str, str] = {}
    for ln in body:
        if ln.startswith("## "):
            break
        m = re.match(r"^\s*[*-]\s+(status|date|deciders)\s*:\s*(.*)$", ln, re.IGNORECASE)
        if m:
            bullets.setdefault(m.group(1).lower(), m.group(2))
    if bullets.get("status"):
        st = _clip(bullets["status"])
        return Adr("madr", _clip(title), st, status_word(st), _clip(bullets.get("date")), superseded(st))

    # adr-tools: `Date: ...` line, then a `## Status` section of short paragraphs.
    date = None
    for ln in body:
        if ln.startswith("## "):
            break
        m = re.match(r"^\s*Date:\s*(.+)$", ln)
        if m and date is None:
            date = m.group(1)
    section: list[str] | None = None
    for ln in body:
        if re.match(r"^##\s+Status\s*$", ln, re.IGNORECASE):
            section = []
            continue
        if section is not None:
            if ln.startswith("#"):
                break
            if ln.strip():
                section.append(ln.strip())
    if section is not None:
        st = _clip(section[0]) if section else None
        links = [t for ln in section for t in superseded(ln)]
        return Adr("adr-tools", _clip(title), st, status_word(st), _clip(date), links)
    return Adr("unrecognised", _clip(title))


def resolve_link(adr_path: str, target: str) -> str | None:
    """A relative `.md` link from an ADR to another file in the repository, as a repository path;
    None for anything else (a URL, an absolute path, a link out of the repository)."""
    target = target.split("#", 1)[0]
    if not target.lower().endswith(".md") or ":" in target or target.startswith("/"):
        return None
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(adr_path), target))
    if joined.startswith("..") or joined.startswith("/"):
        return None
    return joined


def _ini_contracts(text: str) -> list[Contract] | None:
    parser = configparser.ConfigParser(interpolation=None, strict=False,
                                       default_section="\x00no-default", delimiters=("=", ":"))
    try:
        parser.read_string(text)
    except configparser.Error:
        return None
    out = []
    for section in parser.sections():
        if not section.startswith("importlinter:contract:"):
            continue
        values = {k: v for k, v in parser.items(section)}
        out.append(Contract(section[len("importlinter:contract:"):].strip(), values.get("name"),
                            values.get("type"), values))
    return out


def _toml_contracts(text: str) -> list[Contract] | None:
    try:
        import tomllib  # Python 3.11+
        data = tomllib.loads(text)
    except Exception:  # noqa: BLE001 - any parse failure is counted as unparsed, never raised
        return None
    tool = data.get("tool")
    linter = tool.get("importlinter") if isinstance(tool, dict) else None
    contracts = linter.get("contracts") if isinstance(linter, dict) else None
    if not isinstance(contracts, list):
        return []
    out = []
    for i, c in enumerate(contracts, 1):
        if not isinstance(c, dict):
            continue
        # Identity: the declared id, else the name, else the position (which a reorder changes).
        ident = c.get("id") if isinstance(c.get("id"), str) else None
        ident = ident or (c.get("name") if isinstance(c.get("name"), str) else None) or f"#{i}"
        name = c.get("name") if isinstance(c.get("name"), str) else None
        ctype = c.get("type") if isinstance(c.get("type"), str) else None
        out.append(Contract(ident, name, ctype, c))
    return out


def mentions_linter(path: str, text: str) -> bool:
    if path == ".importlinter":
        return True
    if path == "pyproject.toml":
        return re.search(r"^\s*\[\[?\s*tool\.importlinter", text, re.MULTILINE) is not None
    return re.search(r"^\s*\[importlinter", text, re.MULTILINE) is not None


def parse_contracts(path: str, text: str) -> list[Contract] | None:
    """The contracts a config declares; None when the file can't be parsed."""
    return _toml_contracts(text) if path == "pyproject.toml" else _ini_contracts(text)


_URL = re.compile(
    r"https?://(?:www\.)?github\.com/([\w.-]+)/([\w.-]+)/(issues|pull|commit)/([0-9a-fA-F]+)\b")


def explicit_targets(text: str | None, repo: str) -> tuple[set[int], set[str], set[str]]:
    """(issue/PR numbers from full URLs, commit shas from full URLs, bare 40-hex shas), for this
    repository only. HTML comments are not read (refs.visible). Abbreviated shas are not read."""
    if not text:
        return set(), set(), set()
    text = refs.visible(text)
    here = repo.casefold()
    numbers: set[int] = set()
    url_shas: set[str] = set()
    for owner, name, kind, ident in _URL.findall(text):
        if f"{owner}/{name}".casefold() != here:
            continue
        if kind == "commit":
            if len(ident) == 40:
                url_shas.add(ident.lower())
        elif ident.isdigit():
            numbers.add(int(ident))
    return numbers, url_shas, refs.commit_refs(text) - url_shas


# ---------------------------------------------------------------------------
# Reading the clone
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    path: str
    oid: str


def head(clone: gitclone.Clone) -> str:
    sha = clone.git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    if not _SHA.match(sha):
        raise gitclone.CloneError(f"unexpected rev-parse output {sha[:60]!r}")
    return sha


def tree(clone: gitclone.Clone, commit: str) -> list[Entry]:
    """Every regular file at `commit` (no submodules, no symlinks). Trees only: no blob is read."""
    out = clone.git("ls-tree", "-r", "-z", "--full-tree", commit)
    entries = []
    for item in out.split(b"\0"):
        if not item:
            continue
        meta, _, raw_path = item.partition(b"\t")
        parts = meta.decode().split(" ")
        if len(parts) != 3:
            raise gitclone.CloneError("ls-tree output ended inside an entry")
        mode, kind, oid = parts
        if kind == "blob" and mode.startswith("100"):
            entries.append(Entry(gitclone.decode_path(raw_path), oid))
    return entries


def history(clone: gitclone.Clone, commit: str, path: str) -> list[tuple[str, int]]:
    """Commits (newest first, with committer time) that changed `path`, reachable from `commit`.
    Trees only (`--no-renames`), so no blob is downloaded."""
    out = clone.git("log", "--no-renames", "--format=%H %ct", commit, "--", f":(literal){path}")
    found = []
    for line in out.decode().splitlines():
        sha, _, ts = line.partition(" ")
        if _SHA.match(sha):
            found.append((sha, int(ts)))
    return found


def read_blobs(clone: gitclone.Clone, oids: list[str]) -> tuple[dict[str, bytes], int]:
    """The contents of these blobs, fetching the ones the blob-less clone lacks in one explicit
    fetch, and how many that was. A blob still missing afterwards is left out."""
    oids = sorted(set(oids))
    if not oids:
        return {}, 0
    check = clone.git("cat-file", "--batch-check", input=("\n".join(oids) + "\n").encode())
    missing = [ln.split(" ")[0] for ln in check.decode().splitlines() if ln.endswith(" missing")]
    if missing:
        clone.git("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
                  "origin", *missing)
    out = clone.git("cat-file", "--batch", input=("\n".join(oids) + "\n").encode())
    found: dict[str, bytes] = {}
    i = 0
    while i < len(out):
        nl = out.index(b"\n", i)
        header = out[i:nl].decode().split(" ")
        i = nl + 1
        if len(header) == 3 and header[1] == "blob":
            size = int(header[2])
            found[header[0]] = out[i:i + size]
            i += size + 1  # content, then a newline
        elif len(header) == 2 and header[1] == "missing":
            continue
        else:
            raise gitclone.CloneError(f"unexpected cat-file output {out[i:nl][:60]!r}")
    return found, len(missing)


# ---------------------------------------------------------------------------
# The pass
# ---------------------------------------------------------------------------


@dataclass
class PassFigures:
    outcome: str = "ok"
    error: str | None = None
    head_sha: str | None = None
    adr_files: int = 0
    adr_skipped: int = 0
    adr_unrecognised: int = 0
    linter_configs: int = 0
    linter_unparsed: int = 0
    contracts: int = 0
    blobs_fetched: int = 0
    revisions_added: int = 0
    gone_at_head: int = 0
    mentions_current: int = 0
    mentions_unresolved: int = 0


@dataclass
class _Read:
    """One declared thing as read this pass."""
    external_id: str
    kind: str
    path: str
    format: str
    title: str | None
    body: str
    blob: str
    status_text: str | None = None
    status_word: str | None = None
    date: str | None = None
    contract_id: str | None = None
    contract_type: str | None = None
    superseded_by: list[str] = field(default_factory=list)


def ingest_declared(ctx: Context, run_id: int | None = None, *, clone_dir: str | None = None,
                    remote: str | None = None, sync: bool = True) -> PassFigures:
    """One pass. A clone that can't be made, refreshed or read is recorded, not raised. `sync`
    False when the files pass has just fetched the same clone this run."""
    owner, name = ctx.settings.owner, ctx.settings.name
    figures = PassFigures()
    started = ctx.conn.execute("SELECT now() AS t").fetchone()["t"]
    try:
        path = gitclone.clone_path(clone_dir or ctx.settings.clone_dir or gitclone.default_clone_dir(),
                                   owner, name)
        clone = gitclone.Clone(path, remote or gitclone.remote_url(owner, name))
        if sync or not path.exists():
            clone.sync()
        figures.head_sha = head(clone)
        reads = _read_head(clone, figures)
        dates = {}
        for r in reads:
            if r.path not in dates:
                dates[r.path] = history(clone, figures.head_sha, r.path)
        gone_history = {}
        for row in _present(ctx):
            if row["external_id"] not in {r.external_id for r in reads} and row["path"] not in gone_history:
                gone_history[row["path"]] = history(clone, figures.head_sha, row["path"])
    except gitclone.CloneError as exc:
        ctx.conn.rollback()
        figures.outcome, figures.error = "clone_failed", str(exc)
        log.warning("declared: %s; nothing read this pass", exc)
        _record(ctx, run_id, started, figures)
        return figures

    _write(ctx, reads, dates, gone_history, figures)
    _record(ctx, run_id, started, figures)
    log.info("declared: %s ADR files (%s skipped, %s unrecognised layout), %s import-linter contracts "
             "in %s configs (%s unparsed); %s blobs fetched; %s mentions, %s naming nothing in the graph",
             figures.adr_files, figures.adr_skipped, figures.adr_unrecognised, figures.contracts,
             figures.linter_configs, figures.linter_unparsed, figures.blobs_fetched,
             figures.mentions_current, figures.mentions_unresolved)
    return figures


def _read_head(clone: gitclone.Clone, figures: PassFigures) -> list[_Read]:
    entries = tree(clone, figures.head_sha)
    adrs = sorted((e for e in entries if adr_candidate(e.path)), key=lambda e: e.path)
    wanted = [e for e in adrs if is_adr_path(e.path)]
    figures.adr_skipped = len(adrs) - len(wanted)
    if len(wanted) > MAX_ADR_FILES:
        figures.adr_skipped += len(wanted) - MAX_ADR_FILES
        wanted = wanted[:MAX_ADR_FILES]
    configs = [e for e in entries if e.path in LINTER_CONFIGS]
    blobs, figures.blobs_fetched = read_blobs(clone, [e.oid for e in wanted + configs])

    def text(e: Entry) -> str | None:
        raw = blobs.get(e.oid)
        if raw is None or len(raw) > MAX_BYTES:
            return None
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None

    reads: list[_Read] = []
    for e in wanted:
        t = text(e)
        if t is None:
            figures.adr_skipped += 1
            continue
        adr = parse_adr(t)
        figures.adr_files += 1
        figures.adr_unrecognised += adr.format == "unrecognised"
        reads.append(_Read(f"adr:{e.path}", "adr", e.path, adr.format, adr.title, t, e.oid,
                           adr.status_text, adr.status_word, adr.date,
                           superseded_by=adr.superseded_by))
    for e in configs:
        t = text(e)
        if t is None or not mentions_linter(e.path, t):
            continue
        figures.linter_configs += 1
        contracts = parse_contracts(e.path, t)
        if contracts is None:
            figures.linter_unparsed += 1
            continue
        seen: set[str] = set()
        for c in contracts:
            if c.ident in seen:  # two contracts with one id: neither is the one the id names
                continue
            seen.add(c.ident)
            body = json.dumps(c.fields, ensure_ascii=False, sort_keys=True, default=str)
            reads.append(_Read(f"import_contract:{e.path}:{c.ident}", "import_contract", e.path,
                               "pyproject" if e.path == "pyproject.toml" else "ini",
                               _clip(c.name), body, e.oid, contract_id=c.ident[:MAX_FIELD],
                               contract_type=_clip(c.type)))
            figures.contracts += 1
    return reads


def _present(ctx: Context) -> list[dict]:
    return ctx.conn.execute(
        """
        SELECT n.id, n.external_id, d.path FROM node n JOIN declared_decision d ON d.node_id = n.id
         WHERE n.repo_node_id = %s AND d.present_at_head
        """, (ctx.repo_node_id,)).fetchall()


def _ts(epoch: int | None) -> datetime | None:
    return datetime.fromtimestamp(epoch, timezone.utc) if epoch is not None else None


def _sha256(text: str) -> str:
    return hashlib.sha256(db.storable(text).encode("utf-8")).hexdigest()


def _write(ctx: Context, reads: list[_Read], dates: dict, gone_history: dict, figures: PassFigures) -> None:
    conn = ctx.conn
    ids: dict[str, int] = {}
    for r in reads:
        hist = dates.get(r.path) or []
        last = hist[0] if hist else (None, None)
        first = hist[-1] if hist else (None, None)
        node_id = ctx.node(node_type="declared_decision", external_id=r.external_id, title=r.title,
                           source_created_at=_ts(first[1]), source_updated_at=_ts(last[1]))
        ids[r.path if r.kind == "adr" else r.external_id] = node_id
        db.upsert_detail(conn, "declared_decision", node_id, kind=r.kind, path=r.path, format=r.format,
                         status_text=r.status_text, status_word=r.status_word, declared_date=r.date,
                         contract_id=r.contract_id, contract_type=r.contract_type, body=r.body,
                         blob_sha=r.blob, last_commit_sha=last[0], added_commit_sha=first[0],
                         superseded_by_node_id=None, present_at_head=True, head_sha=figures.head_sha,
                         read_at=datetime.now(timezone.utc))
        figures.revisions_added += _revise(conn, node_id, r.blob, r.body, r.status_text, r.status_word,
                                           last[0], figures.head_sha)
        _mentions(ctx, node_id, r.body, r.blob, _ts(last[1]), figures)

    for r in reads:  # supersession, once every ADR read this pass has a node
        if r.kind != "adr" or not r.superseded_by:
            continue
        targets = {ids.get(resolve_link(r.path, t) or "") for t in r.superseded_by} - {None, ids[r.path]}
        if len(targets) == 1:  # one named successor; two would be a choice this pass won't make
            conn.execute("UPDATE declared_decision SET superseded_by_node_id = %s WHERE node_id = %s",
                         (targets.pop(), ids[r.path]))

    seen = {r.external_id for r in reads}
    for row in _present(ctx):
        if row["external_id"] in seen:
            continue
        hist = gone_history.get(row["path"]) or []
        conn.execute("UPDATE declared_decision SET present_at_head = false, head_sha = %s, read_at = now() "
                     "WHERE node_id = %s", (figures.head_sha, row["id"]))
        conn.execute("INSERT INTO declared_revision (node_id, commit_sha, head_sha) VALUES (%s, %s, %s)",
                     (row["id"], hist[0][0] if hist else None, figures.head_sha))
        figures.revisions_added += 1
        figures.gone_at_head += 1
        _end_mentions(ctx, row["id"], set(), _ts(hist[0][1]) if hist else None)
    conn.commit()


def _revise(conn, node_id: int, blob: str, body: str, status_text: str | None, word: str | None,
            commit: str | None, head_sha: str) -> int:
    digest = _sha256(body)
    last = conn.execute("SELECT body_sha256 FROM declared_revision WHERE node_id = %s ORDER BY id DESC LIMIT 1",
                        (node_id,)).fetchone()
    if last and last["body_sha256"] == digest:
        return 0
    conn.execute(
        "INSERT INTO declared_revision (node_id, blob_sha, body_sha256, status_text, status_word, "
        "commit_sha, head_sha) VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (node_id, blob, digest, db.storable(status_text), word, commit, head_sha))
    return 1


def _mentions(ctx: Context, node_id: int, body: str, blob: str, at: datetime | None,
              figures: PassFigures) -> None:
    numbers, url_shas, bare_shas = explicit_targets(body, ctx.settings.target_repo)
    produced: set[tuple[int, str]] = set()
    for number in sorted(numbers):
        row = ctx.conn.execute(
            "SELECT id FROM node WHERE repo_node_id = %s AND node_type IN ('issue', 'pull_request') "
            "AND external_id = %s", (ctx.repo_node_id, str(number))).fetchone()
        _link(ctx, node_id, row, EXTRACTOR_URL, blob, at, produced, figures)
    for shas, extractor in ((url_shas, EXTRACTOR_URL), (bare_shas, EXTRACTOR_SHA)):
        for sha in sorted(shas):
            row = ctx.conn.execute(
                "SELECT id FROM node WHERE repo_node_id = %s AND node_type = 'commit' AND external_id = %s",
                (ctx.repo_node_id, sha)).fetchone()
            _link(ctx, node_id, row, extractor, blob, at, produced, figures)
    _end_mentions(ctx, node_id, produced, at)


def _link(ctx: Context, node_id: int, row, extractor: str, blob: str, at, produced, figures) -> None:
    if row is None:
        figures.mentions_unresolved += 1  # read again next pass, from the stored text
        return
    ctx.edge(src=node_id, dst=row["id"], edge_type="mentions", extractor=extractor, source_ref=blob,
             observed_at=at)
    produced.add((row["id"], extractor))
    figures.mentions_current += 1


def _end_mentions(ctx: Context, node_id: int, produced: set[tuple[int, str]], at: datetime | None) -> None:
    """The file no longer says it (edited, or gone): the edge ends, as an edit ends one (#121)."""
    for row in ctx.conn.execute(
            "SELECT id, dst_node_id, extractor FROM edge WHERE src_node_id = %s AND edge_type = 'mentions' "
            "AND extractor = ANY(%s) AND valid_to IS NULL AND retracted_at IS NULL",
            (node_id, list(EXTRACTORS))).fetchall():
        if (row["dst_node_id"], row["extractor"]) in produced:
            continue
        ctx.conn.execute("UPDATE edge SET valid_to = GREATEST(COALESCE(%s::timestamptz, now()), "
                         "valid_from + interval '1 microsecond') WHERE id = %s", (at, row["id"]))


def _record(ctx: Context, run_id: int | None, started, figures: PassFigures) -> None:
    values = asdict(figures)
    cols = ", ".join(values)
    marks = ", ".join(f"%({k})s" for k in values)
    ctx.conn.execute(
        f"INSERT INTO declared_pass (repo_node_id, run_id, started_at, finished_at, {cols}) "
        f"VALUES (%(repo)s, %(run)s, %(started)s, now(), {marks})",
        {"repo": ctx.repo_node_id, "run": run_id, "started": started, **values},
    )
    ctx.conn.commit()


def latest_passes(conn) -> list[dict] | None:
    """The newest declared pass per repository, for `dg status`. Counts only. None when the
    database predates migration 0033 or no pass has run."""
    if conn.execute("SELECT to_regclass('public.declared_pass') IS NULL AS missing").fetchone()["missing"]:
        return None
    rows = conn.execute(
        """
        SELECT DISTINCT ON (p.repo_node_id) p.*, r.external_id AS repo,
               (SELECT count(*) FROM declared_decision d JOIN node n ON n.id = d.node_id
                 WHERE n.repo_node_id = p.repo_node_id AND d.present_at_head AND d.kind = 'adr') AS adrs,
               (SELECT count(*) FROM declared_decision d JOIN node n ON n.id = d.node_id
                 WHERE n.repo_node_id = p.repo_node_id AND d.present_at_head
                   AND d.kind = 'import_contract') AS import_contracts
          FROM declared_pass p JOIN node r ON r.id = p.repo_node_id
         ORDER BY p.repo_node_id, p.id DESC
        """).fetchall()
    return [dict(r) for r in rows] or None


def status_lines(passes: list[dict], dim, yellow) -> list[str]:
    """`dg status` lines: counts and fixed sentences only, no repository text (a git error message
    is printed as the files section prints one)."""
    lines = []
    for p in passes:
        lines.append(f"  {p['repo']}  {p['adrs']} ADR files, {p['import_contracts']} import-linter contracts "
                     + dim("(at HEAD; declared by the repository, not Decisions)"))
        when = p["finished_at"] or p["started_at"]
        stamp = f"{when.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC"
        if p["outcome"] != "ok":
            lines.append(f"    last pass {stamp}: {yellow('failed')}: {p['error']}")
            continue
        detail = (f"{p['adr_skipped']} ADR-directory files not read, {p['adr_unrecognised']} in neither "
                  f"MADR nor adr-tools layout, {p['linter_unparsed']} of {p['linter_configs']} "
                  f"import-linter configs unparsed, {p['blobs_fetched']} blobs fetched")
        lines.append(f"    last pass {stamp}: {detail}")
        lines.append(f"    links: {p['mentions_current']} explicit (full URL or sha), "
                     f"{p['mentions_unresolved']} naming nothing in the graph yet")
    return lines
