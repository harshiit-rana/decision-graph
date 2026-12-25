"""Deterministic relationship candidates: `dg links propose --generator rules` (issue #196).

ADR 0001 (accepted 2026-12-12), option C: a deterministic proposer first, measured before any
model is asked. Each rule is its own generator (`rule:<name>`), so precision can be measured per
rule once the labelled set exists (#201). Every candidate goes to the quarantine through
`proposals.write()` and nowhere else: this module never writes an edge, and nothing that answers
a question reads what it writes. Whether a candidate becomes an `inferred` edge is the
validator's business (#199), not this module's.

Rules built:

- `rule:rare_terms`: words (3+ letters, case folded) shared by two artifacts, counting only
  terms whose document frequency is between 2 and max(2, floor(p * N)) over this repository's
  issues and pull requests (title + body + comments). Common vocabulary (`flask`, stop-words,
  template text) drops out by document frequency alone; there is no word list. A pair needs at
  least k such terms. Score: the sum of log(N / df) over the shared terms.
- `rule:error_signature`: the same exception name, the same error message (the text after
  `SomeError: `, or a quoted string of 20+ characters) or the same traceback frame
  (`File "...", line N, in func`, kept as the path's last two parts and the function) in both
  artifacts. Signatures are held to the same document-frequency cap as terms, so `TypeError`
  in a fifth of the tracker links nothing. Score: the number of shared signatures.
- `rule:shared_files`: an issue names a path (`src/flask/sessions.py`, a unique basename such
  as `sessions.py`, or a dotted module such as `flask.sessions`) that the graph records a pull
  request or a commit modifying (#148), within `window_days` of the issue being opened. A pull
  request's files are those of its own commits (`implements`) and of commits that reference
  it (a squash); merge commits' first-parent diffs are left out. An orphan commit (no pull
  request lists or is referenced by it) is a candidate itself. Score: the number of paths.
- `rule:same_author_window`: two artifacts created by the same (non-bot) author within
  `window_days` of each other, and only for a pair another rule in this run proposed. Never
  alone. Score: the number of other rules that proposed the pair.

Not built: `rule:identifier_mention` needs a symbol table (function and class names), and the
graph has none. The run says so rather than approximating one from prose.

Shared by every rule:

- A pair is skipped when an explicit path already joins it within the walk depth (both
  orientations, the edge types the Why and Impact walks follow, current edges only): proposing
  exists to bridge a gap, not to second-guess an answer (inference.py's contract).
- At most `max_per_node` candidates per node per rule, kept in rank order (score, then the
  closer in time, then node ids); the rest are counted as cut, not written.
- Deterministic: the same database and parameters give the same candidates and the same
  evidence. Every input is read in id order, and nothing depends on hash order or the clock.
- Repository text is data: it is tokenised with fixed regular expressions and nothing else.
- Evidence is a JSON object: `rule`, `features` (the exact tokens, signatures or paths that
  fired, with counts) and `spans`, each `{artifact, node_id, field, start, end, text}`, where
  `node_id` and `field` name the stored text (`title` or `body` of the artifact, or `body` of
  one of its comments, then `node_id` is the comment's) and `text == stored[start:end]`.

Edge type: `relates_to`, from the lower node id to the higher: the rules see a relationship,
not its direction or kind.
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable

import psycopg

from . import proposals, reasoning

log = logging.getLogger(__name__)

VERSION = "1"
EDGE_TYPE = "relates_to"
RULES = ("rare_terms", "error_signature", "shared_files", "same_author_window")
NOT_BUILT = {"identifier_mention": "the graph has no symbol table (function and class names) to match prose against"}
# Edges a walk follows. A candidate joined by these within max_depth already has an answer.
PATH_EDGES = tuple(sorted(set(reasoning.WHY_EDGES) | set(reasoning.IMPACT_EDGES)))
MERGE_EXTRACTOR = "git_merge_first_parent"  # files.EXTRACTOR_MERGE; not imported to keep this light
MAX_EVIDENCE_ITEMS = 25  # features listed per candidate; the total is always given


@dataclass(frozen=True)
class Params:
    max_depth: int = reasoning.DEFAULT_MAX_DEPTH
    min_shared_terms: int = 3      # k
    max_df_fraction: float = 0.02  # p
    min_quote_chars: int = 20
    window_days: int = 90
    max_per_node: int = 5

    def df_cap(self, n_docs: int) -> int:
        return max(2, math.floor(self.max_df_fraction * n_docs))

    def version(self, rule: str) -> str:
        own = {
            "rare_terms": f"k={self.min_shared_terms} p={self.max_df_fraction:g}",
            "error_signature": f"p={self.max_df_fraction:g} quote>={self.min_quote_chars}",
            "shared_files": f"window={self.window_days}d",
            "same_author_window": f"window={self.window_days}d",
        }[rule]
        return f"{VERSION} {own} depth={self.max_depth} cap={self.max_per_node}"


# ---------------------------------------------------------------------------
# What is read
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Text:
    artifact: int   # the issue / pull request this text belongs to
    node_id: int    # the node that stores it (the artifact, or one of its comments)
    field: str      # 'title' or 'body'
    text: str


@dataclass
class Artifact:
    id: int
    type: str
    number: str
    created: datetime | None
    texts: list[Text] = field(default_factory=list)


@dataclass
class Change:
    """A pull request, or a commit no pull request accounts for, and the files it modified."""

    id: int
    type: str
    when: datetime | None
    paths: dict[str, list[tuple[str, int]]] = field(default_factory=dict)  # path -> [(sha, edge id)]


@dataclass
class Graph:
    repo: str
    artifacts: dict[int, Artifact]
    changes: dict[int, Change]
    files: list[str]
    authors: dict[int, set[str]]
    adjacency: dict[int, set[int]]
    commits: int = 0


_CURRENT = "e.valid_to IS NULL AND e.retracted_at IS NULL"


def load(conn: psycopg.Connection, repo_node_id: int) -> Graph:
    """Everything the rules read, in id order. Reads only; writes nothing."""
    repo = conn.execute("SELECT external_id FROM node WHERE id = %s", (repo_node_id,)).fetchone()["external_id"]
    artifacts: dict[int, Artifact] = {}
    for r in conn.execute(
        """
        SELECT n.id, n.node_type::text AS type, n.external_id, n.title, n.source_created_at,
               COALESCE(i.body, p.body) AS body
          FROM node n
          LEFT JOIN issue i ON i.node_id = n.id
          LEFT JOIN pull_request p ON p.node_id = n.id
         WHERE n.repo_node_id = %s AND n.node_type IN ('issue', 'pull_request')
         ORDER BY n.id
        """, (repo_node_id,)):
        a = Artifact(r["id"], r["type"], r["external_id"], r["source_created_at"])
        if r["title"]:
            a.texts.append(Text(a.id, a.id, "title", r["title"]))
        if r["body"]:
            a.texts.append(Text(a.id, a.id, "body", r["body"]))
        artifacts[a.id] = a
    for r in conn.execute(
        """
        SELECT c.parent_node_id, c.node_id, c.body
          FROM comment c JOIN node n ON n.id = c.node_id
         WHERE n.repo_node_id = %s AND c.body IS NOT NULL AND c.body <> ''
         ORDER BY c.parent_node_id, c.node_id
        """, (repo_node_id,)):
        if r["parent_node_id"] in artifacts:
            artifacts[r["parent_node_id"]].texts.append(Text(r["parent_node_id"], r["node_id"], "body", r["body"]))

    # Files each commit modified (merges' first-parent diffs left out).
    commit_files: dict[int, list[tuple[str, int]]] = defaultdict(list)
    commit_meta: dict[int, tuple[str, datetime | None]] = {}
    for r in conn.execute(
        f"""
        SELECT e.id AS edge_id, e.src_node_id AS commit_id, COALESCE(f.path, fn.external_id) AS path,
               c.sha, COALESCE(c.committed_at, cn.source_created_at) AS at
          FROM edge e
          JOIN node fn ON fn.id = e.dst_node_id AND fn.node_type = 'file'
          LEFT JOIN file f ON f.node_id = fn.id
          JOIN node cn ON cn.id = e.src_node_id
          JOIN commit c ON c.node_id = e.src_node_id
         WHERE e.edge_type = 'modifies' AND {_CURRENT} AND e.extractor <> %s AND fn.repo_node_id = %s
         ORDER BY e.src_node_id, path, e.id
        """, (MERGE_EXTRACTOR, repo_node_id)):
        commit_files[r["commit_id"]].append((r["path"], r["edge_id"]))
        commit_meta[r["commit_id"]] = (r["sha"], r["at"])
    files = sorted({p for lst in commit_files.values() for p, _ in lst})

    # Which pull request accounts for each commit: its own list, or a commit that references it.
    pr_commits: dict[int, set[int]] = defaultdict(set)
    for r in conn.execute(
        f"""
        SELECT CASE WHEN e.edge_type = 'implements' THEN e.src_node_id ELSE e.dst_node_id END AS pr,
               CASE WHEN e.edge_type = 'implements' THEN e.dst_node_id ELSE e.src_node_id END AS commit
          FROM edge e
          JOIN node s ON s.id = e.src_node_id
          JOIN node d ON d.id = e.dst_node_id
         WHERE {_CURRENT} AND e.tag = 'explicit' AND s.repo_node_id = %s
           AND ((e.edge_type = 'implements' AND s.node_type = 'pull_request' AND d.node_type = 'commit')
             OR (e.edge_type = 'references' AND s.node_type = 'commit' AND d.node_type = 'pull_request'))
         ORDER BY 1, 2
        """, (repo_node_id,)):
        pr_commits[r["pr"]].add(r["commit"])
    accounted = {c for cs in pr_commits.values() for c in cs}

    changes: dict[int, Change] = {}
    pr_when = {r["node_id"]: r["at"] for r in conn.execute(
        "SELECT p.node_id, COALESCE(p.merged_at, n.source_created_at) AS at FROM pull_request p "
        "JOIN node n ON n.id = p.node_id WHERE n.repo_node_id = %s", (repo_node_id,))}
    for pr in sorted(pr_commits):
        ch = Change(pr, "pull_request", pr_when.get(pr))
        for c in sorted(pr_commits[pr]):
            for path, eid in commit_files.get(c, ()):
                ch.paths.setdefault(path, []).append((commit_meta[c][0], eid))
        if ch.paths:
            changes[pr] = ch
    for c in sorted(commit_files):
        if c not in accounted:
            ch = Change(c, "commit", commit_meta[c][1])
            for path, eid in commit_files[c]:
                ch.paths.setdefault(path, []).append((commit_meta[c][0], eid))
            changes[c] = ch

    authors: dict[int, set[str]] = defaultdict(set)
    for r in conn.execute(
        f"""
        SELECT e.dst_node_id AS artifact, p.external_id AS login
          FROM edge e JOIN node p ON p.id = e.src_node_id AND p.node_type = 'person'
          JOIN node d ON d.id = e.dst_node_id
         WHERE e.edge_type = 'created' AND {_CURRENT} AND d.repo_node_id = %s
           AND d.node_type IN ('issue', 'pull_request', 'commit')
         ORDER BY 1, 2
        """, (repo_node_id,)):
        if not r["login"].endswith("[bot]"):  # report.is_bot: GitHub App accounts
            authors[r["artifact"]].add(r["login"])

    adjacency: dict[int, set[int]] = defaultdict(set)
    for r in conn.execute(
        f"""
        SELECT e.src_node_id AS s, e.dst_node_id AS d
          FROM edge e JOIN node s ON s.id = e.src_node_id
         WHERE {_CURRENT} AND e.tag = 'explicit' AND e.edge_type = ANY(%s::edge_type[])
           AND s.repo_node_id = %s
         ORDER BY e.id
        """, (list(PATH_EDGES), repo_node_id)):
        adjacency[r["s"]].add(r["d"])
        adjacency[r["d"]].add(r["s"])
    return Graph(repo, artifacts, changes, files, dict(authors), dict(adjacency), commits=len(commit_files))


# ---------------------------------------------------------------------------
# Explicit-path exclusion
# ---------------------------------------------------------------------------

class Reach:
    """Nodes within `depth` hops of a node over the walk's explicit edges, cached per node."""

    def __init__(self, adjacency: dict[int, set[int]], depth: int) -> None:
        self.adjacency, self.depth, self._cache = adjacency, depth, {}

    def within(self, node: int) -> set[int]:
        if node not in self._cache:
            seen, frontier = {node}, {node}
            for _ in range(self.depth):
                frontier = {n for f in frontier for n in self.adjacency.get(f, ())} - seen
                if not frontier:
                    break
                seen |= frontier
            self._cache[node] = seen
        return self._cache[node]

    def connected(self, a: int, b: int) -> bool:
        return b in self.within(a)


# ---------------------------------------------------------------------------
# Tokenising (fixed expressions; repository text is never interpreted)
# ---------------------------------------------------------------------------

_HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_SHA_LIKE = re.compile(r"[0-9a-f]{7,40}")
_EXC_NAME = re.compile(r"\b([A-Z][A-Za-z0-9]*(?:Error|Exception|Warning))\b")
_EXC_MESSAGE = re.compile(r"\b[A-Z][A-Za-z0-9]*(?:Error|Exception|Warning):[ \t]+(\S[^\r\n]*)")
_DQUOTE = re.compile(r'"([^"\r\n]+)"')
_SQUOTE = re.compile(r"(?<![A-Za-z0-9])'([^'\r\n]+)'(?![A-Za-z0-9])")
_FRAME = re.compile(r'File "([^"\r\n]+)", line \d+, in ([A-Za-z_<][A-Za-z0-9_<>]*)')
_PATHISH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./\\-]*[./][A-Za-z0-9_./\\-]*[A-Za-z0-9_]")
_DOTTED = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+")


def masked(text: str) -> str:
    """HTML comments (issue templates' instructions) blanked out, offsets unchanged."""
    return _HTML_COMMENT.sub(lambda m: " " * len(m.group(0)), text)


def span(t: Text, start: int, end: int) -> dict:
    return {"artifact": t.artifact, "node_id": t.node_id, "field": t.field, "start": start, "end": end,
            "text": t.text[start:end]}


def terms(a: Artifact) -> dict[str, dict]:
    """Case-folded term -> the span of its first occurrence in the artifact."""
    out: dict[str, dict] = {}
    for t in a.texts:
        for m in _WORD.finditer(masked(t.text)):
            word = m.group(0)
            key = word.lower()
            if key in out or _SHA_LIKE.fullmatch(key) or key.strip("_") == "" or sum(ch.isdigit() for ch in key) * 2 > len(key):
                continue
            out[key] = span(t, m.start(), m.end())
    return out


def signatures(a: Artifact, min_quote: int) -> dict[str, dict]:
    """Error signature -> the span of its first occurrence: exception names, messages, frames."""
    out: dict[str, dict] = {}

    def add(key: str, t: Text, start: int, end: int) -> None:
        if key not in out:
            out[key] = span(t, start, end)

    for t in a.texts:
        text = masked(t.text)
        for m in _EXC_NAME.finditer(text):
            add(f"exception:{m.group(1)}", t, m.start(1), m.end(1))
        for m in _EXC_MESSAGE.finditer(text):
            msg = m.group(1).rstrip()
            if len(msg) >= min_quote:
                add(f"message:{msg}", t, m.start(1), m.start(1) + len(msg))
        for rx in (_DQUOTE, _SQUOTE):
            for m in rx.finditer(text):
                msg = m.group(1).strip()
                if len(msg) >= min_quote:
                    start = m.start(1) + (len(m.group(1)) - len(m.group(1).lstrip()))
                    add(f"message:{msg}", t, start, start + len(msg))
        for m in _FRAME.finditer(text):
            parts = [p for p in m.group(1).replace("\\", "/").split("/") if p]
            add(f"frame:{'/'.join(parts[-2:])}:{m.group(2)}", t, m.start(), m.end())
    return out


class PathIndex:
    """Resolve a mention to the repository's recorded file paths, or to nothing."""

    def __init__(self, files: Iterable[str]) -> None:
        self.files = sorted(set(files))
        self.exact = set(self.files)
        self.by_base: dict[str, list[str]] = defaultdict(list)
        for f in self.files:
            self.by_base[f.rsplit("/", 1)[-1]].append(f)

    def _suffix(self, tail: str) -> list[str]:
        base = tail.rsplit("/", 1)[-1]
        return [f for f in self.by_base.get(base, ()) if f == tail or f.endswith("/" + tail)]

    def resolve(self, token: str) -> list[str]:
        tok = token.replace("\\", "/").strip("/.")
        if not tok:
            return []
        if tok in self.exact:
            return [tok]
        if "/" in tok:
            # A URL or longer path that ends in a recorded path (.../blob/main/src/flask/x.py).
            longest = [f for f in self.files if tok.endswith("/" + f)]
            if longest:
                return [max(longest, key=len)]
            hits = self._suffix(tok)
            return hits if len(hits) == 1 else []
        hits = self.by_base.get(tok, [])
        if len(hits) == 1:
            return list(hits)
        if _DOTTED.fullmatch(tok) and tok.count(".") >= 1:
            mod = tok.replace(".", "/")
            for cand in (mod + ".py", mod + "/__init__.py"):
                hits = self._suffix(cand)
                if len(hits) == 1:
                    return hits
        return []

    def mentions(self, a: Artifact) -> dict[str, list[dict]]:
        """Recorded path -> spans in the artifact that name it (first three)."""
        out: dict[str, list[dict]] = {}
        for t in a.texts:
            for m in _PATHISH.finditer(masked(t.text)):
                for path in self.resolve(m.group(0)):
                    spans = out.setdefault(path, [])
                    if len(spans) < 3:
                        spans.append(span(t, m.start(), m.end()))
        return out


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

@dataclass
class Candidate:
    rule: str
    a: int
    b: int
    score: float
    gap_days: float | None
    features: dict
    spans: list[dict]

    @property
    def pair(self) -> tuple[int, int]:
        return (min(self.a, self.b), max(self.a, self.b))

    def proposal(self, params: Params) -> proposals.Proposal:
        lo, hi = self.pair
        return proposals.Proposal(
            src_node_id=lo, dst_node_id=hi, edge_type=EDGE_TYPE, generator=f"rule:{self.rule}",
            generator_version=params.version(self.rule), score=self.score,
            evidence={"rule": self.rule, "features": self.features, "spans": self.spans})


@dataclass
class RuleFigures:
    rule: str
    fired: int = 0       # pairs the rule matched
    connected: int = 0   # skipped: an explicit path already joins them
    cut: int = 0         # over the per-node cap
    kept: int = 0
    written: int = 0
    duplicate: int = 0
    suppressed: int = 0
    seconds: float = 0.0


def _gap(a: datetime | None, b: datetime | None) -> float | None:
    if a is None or b is None:
        return None
    return round(abs((a - b).total_seconds()) / 86400, 3)


def _df_postings(per_doc: dict[int, dict[str, dict]]) -> dict[str, list[int]]:
    postings: dict[str, list[int]] = defaultdict(list)
    for doc in sorted(per_doc):
        for key in per_doc[doc]:
            postings[key].append(doc)
    return postings


def rare_terms(g: Graph, p: Params) -> list[Candidate]:
    per_doc = {aid: terms(a) for aid, a in g.artifacts.items()}
    per_doc = {k: v for k, v in per_doc.items() if v}
    n = len(per_doc)
    cap = p.df_cap(n)
    shared: dict[tuple[int, int], list[str]] = defaultdict(list)
    postings = _df_postings(per_doc)
    for term in sorted(postings):
        docs = postings[term]
        if not 2 <= len(docs) <= cap:
            continue
        for i, x in enumerate(docs):
            for y in docs[i + 1:]:
                shared[(x, y)].append(term)
    out = []
    for (x, y), ts in sorted(shared.items()):
        if len(ts) < p.min_shared_terms:
            continue
        ts = sorted(ts, key=lambda t: (len(postings[t]), t))
        score = round(sum(math.log(n / len(postings[t])) for t in ts), 6)
        listed = ts[:MAX_EVIDENCE_ITEMS]
        spans = [s for t in listed for s in (per_doc[x][t], per_doc[y][t])]
        out.append(Candidate("rare_terms", x, y, score, _gap(g.artifacts[x].created, g.artifacts[y].created),
                             {"terms": [{"term": t, "df": len(postings[t])} for t in listed],
                              "shared_terms": len(ts), "documents": n, "df_cap": cap}, spans))
    return out


def error_signature(g: Graph, p: Params) -> list[Candidate]:
    per_doc = {aid: signatures(a, p.min_quote_chars) for aid, a in g.artifacts.items()}
    per_doc = {k: v for k, v in per_doc.items() if v}
    n = len(g.artifacts)
    cap = p.df_cap(n)
    shared: dict[tuple[int, int], list[str]] = defaultdict(list)
    postings = _df_postings(per_doc)
    for sig in sorted(postings):
        docs = postings[sig]
        if not 2 <= len(docs) <= cap:
            continue
        for i, x in enumerate(docs):
            for y in docs[i + 1:]:
                shared[(x, y)].append(sig)
    out = []
    for (x, y), sigs in sorted(shared.items()):
        listed = sigs[:MAX_EVIDENCE_ITEMS]
        spans = [s for sg in listed for s in (per_doc[x][sg], per_doc[y][sg])]
        out.append(Candidate("error_signature", x, y, float(len(sigs)),
                             _gap(g.artifacts[x].created, g.artifacts[y].created),
                             {"signatures": [{"kind": sg.split(":", 1)[0], "value": sg.split(":", 1)[1],
                                              "df": len(postings[sg])} for sg in listed],
                              "shared_signatures": len(sigs), "documents": n, "df_cap": cap}, spans))
    return out


def shared_files(g: Graph, p: Params) -> list[Candidate]:
    index = PathIndex(g.files)
    by_path: dict[str, list[int]] = defaultdict(list)
    for cid in sorted(g.changes):
        for path in g.changes[cid].paths:
            by_path[path].append(cid)
    out = []
    for aid in sorted(g.artifacts):
        a = g.artifacts[aid]
        if a.type != "issue" or a.created is None:
            continue
        named = index.mentions(a)
        hits: dict[int, list[str]] = defaultdict(list)
        for path in sorted(named):
            for cid in by_path.get(path, ()):
                if cid == aid:
                    continue
                gap = _gap(a.created, g.changes[cid].when)
                if gap is not None and gap <= p.window_days:
                    hits[cid].append(path)
        for cid in sorted(hits):
            ch = g.changes[cid]
            paths = hits[cid]
            spans = [s for path in paths[:MAX_EVIDENCE_ITEMS] for s in named[path]]
            out.append(Candidate(
                "shared_files", aid, cid, float(len(paths)), _gap(a.created, ch.when),
                {"paths": [{"path": path,
                            "commits": sorted({sha for sha, _ in ch.paths[path]})[:10],
                            "modifies_edges": sorted(e for _, e in ch.paths[path])[:10]}
                           for path in paths[:MAX_EVIDENCE_ITEMS]],
                 "shared_paths": len(paths), "issue": aid, "change": cid, "change_type": ch.type,
                 "issue_opened": a.created.isoformat(),
                 "change_at": ch.when.isoformat() if ch.when else None,
                 "window_days": p.window_days}, spans))
    return out


def same_author_window(g: Graph, p: Params, proposed: dict[tuple[int, int], list[str]]) -> list[Candidate]:
    def created(n: int) -> datetime | None:
        if n in g.artifacts:
            return g.artifacts[n].created
        return g.changes[n].when if n in g.changes else None

    out = []
    for (x, y), rules in sorted(proposed.items()):
        common = sorted(g.authors.get(x, set()) & g.authors.get(y, set()))
        gap = _gap(created(x), created(y))
        if not common or gap is None or gap > p.window_days:
            continue
        out.append(Candidate("same_author_window", x, y, float(len(rules)), gap,
                             {"authors": common, "gap_days": gap, "window_days": p.window_days,
                              "other_rules": [f"rule:{r}" for r in sorted(rules)]}, []))
    return out


def bound(cands: list[Candidate], reach: Reach, cap: int, fig: RuleFigures) -> list[Candidate]:
    """Drop already-joined pairs, then keep at most `cap` per node in rank order."""
    fig.fired = len(cands)
    open_ = []
    for c in cands:
        if reach.connected(*c.pair):
            fig.connected += 1
        else:
            open_.append(c)
    open_.sort(key=lambda c: (-c.score, c.gap_days if c.gap_days is not None else float("inf"), c.pair))
    per_node: dict[int, int] = defaultdict(int)
    kept = []
    for c in open_:
        x, y = c.pair
        if per_node[x] >= cap or per_node[y] >= cap:
            fig.cut += 1
            continue
        per_node[x] += 1
        per_node[y] += 1
        kept.append(c)
    kept.sort(key=lambda c: c.pair)
    fig.kept = len(kept)
    return kept


@dataclass
class RunResult:
    repo: str
    params: Params
    figures: list[RuleFigures]
    candidates: list[Candidate]
    artifacts: int
    issues: int
    pull_requests: int
    commits: int
    files: int
    read_seconds: float


def compute(conn: psycopg.Connection, repo_node_id: int, params: Params = Params(),
            rules: Iterable[str] = RULES) -> RunResult:
    """Every candidate the rules find, bounded. Reads only."""
    wanted = [r for r in RULES if r in set(rules)]
    t0 = time.perf_counter()
    g = load(conn, repo_node_id)
    read = time.perf_counter() - t0
    reach = Reach(g.adjacency, params.max_depth)
    figures, kept_all = [], []
    proposed: dict[tuple[int, int], list[str]] = defaultdict(list)
    fns = {"rare_terms": rare_terms, "error_signature": error_signature, "shared_files": shared_files}
    for rule in wanted:
        fig = RuleFigures(rule)
        t = time.perf_counter()
        if rule == "same_author_window":
            cands = same_author_window(g, params, proposed)
        else:
            cands = fns[rule](g, params)
        kept = bound(cands, reach, params.max_per_node, fig)
        for c in kept:
            proposed[c.pair].append(rule)
        fig.seconds = round(time.perf_counter() - t, 3)
        figures.append(fig)
        kept_all.extend(kept)
    types = [a.type for a in g.artifacts.values()]
    return RunResult(g.repo, params, figures, kept_all, len(g.artifacts), types.count("issue"),
                     types.count("pull_request"), g.commits, len(g.files), round(read, 3))


def write(conn: psycopg.Connection, result: RunResult) -> None:
    """Quarantine every kept candidate through `proposals.write()`, recording the outcome per rule."""
    by_rule: dict[str, list[Candidate]] = defaultdict(list)
    for c in result.candidates:
        by_rule[c.rule].append(c)
    for fig in result.figures:
        outcome = proposals.write(conn, [c.proposal(result.params) for c in by_rule[fig.rule]])
        fig.written, fig.duplicate, fig.suppressed = outcome.inserted, outcome.duplicate, outcome.suppressed


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------

CAVEAT = ("These are candidates in the quarantine, not relationships: nothing that answers a question "
          "reads them, and none becomes an edge without the validator (#199) and, by default, a "
          "reviewer. How many are right is not known until they are checked against labelled pairs (#201).")


def render(result: RunResult, dry_run: bool) -> list[str]:
    p = result.params
    lines = [f"dg links propose: deterministic rules (version {VERSION}) on {result.repo}"
             + (" -- dry run, nothing written" if dry_run else ""),
             f"  read: {result.artifacts:,} issues and pull requests ({result.issues:,} issues, "
             f"{result.pull_requests:,} pull requests), {result.commits:,} commits with recorded files, "
             f"{result.files:,} files, in {result.read_seconds:.2f} s",
             f"  parameters: k={p.min_shared_terms} shared rare terms, df <= max(2, {p.max_df_fraction:g} x documents), "
             f"quotes >= {p.min_quote_chars} chars, window {p.window_days} days, "
             f"skip pairs joined within {p.max_depth} hops, at most {p.max_per_node} per node per rule",
             ""]
    head = ("generator", "matched", "joined", "cut", "kept", "written", "already", "suppressed", "seconds")
    rows = [head]
    for f in result.figures:
        rows.append((f"rule:{f.rule}", f"{f.fired:,}", f"{f.connected:,}", f"{f.cut:,}", f"{f.kept:,}",
                     "-" if dry_run else f"{f.written:,}", "-" if dry_run else f"{f.duplicate:,}",
                     "-" if dry_run else f"{f.suppressed:,}", f"{f.seconds:.2f}"))
    widths = [max(len(r[i]) for r in rows) for i in range(len(head))]
    for r in rows:
        lines.append("  " + "  ".join(c.ljust(widths[0]) if i == 0 else c.rjust(widths[i])
                                      for i, c in enumerate(r)))
    lines += ["",
              "  matched: pairs the rule found; joined: skipped, an explicit path already joins them; "
              "cut: over the per-node cap",
              *(f"  not built: rule:{name} -- {why}" for name, why in NOT_BUILT.items()),
              "", "  " + CAVEAT]
    return lines


def main(argv: list[str] | None = None) -> int:
    from . import db, retrieval

    ap = argparse.ArgumentParser(prog="dg links", description="Propose relationship candidates into the "
                                 "quarantine (issue #196). Writes nothing but pending proposals.")
    ap.add_argument("action", choices=["propose"])
    ap.add_argument("--generator", choices=["rules"], required=True,
                    help="rules: the deterministic rules (the only generator built)")
    ap.add_argument("--rules", default=",".join(RULES),
                    help=f"comma-separated subset of {', '.join(RULES)} (default: all)")
    ap.add_argument("--repo", help="owner/name, when more than one repo is ingested")
    ap.add_argument("--dry-run", action="store_true",
                    help="compute and print the figures in a read-only transaction; write nothing")
    d = Params()
    ap.add_argument("--min-shared-terms", type=int, default=d.min_shared_terms)
    ap.add_argument("--max-df", type=float, default=d.max_df_fraction,
                    help="a term or signature counts as rare up to this fraction of documents")
    ap.add_argument("--window-days", type=int, default=d.window_days)
    ap.add_argument("--max-per-node", type=int, default=d.max_per_node)
    ap.add_argument("--depth", type=int, default=d.max_depth,
                    help="skip pairs an explicit path joins within this many hops")
    args = ap.parse_args(argv)

    chosen = [r.strip() for r in args.rules.split(",") if r.strip()]
    unknown = [r for r in chosen if r not in RULES]
    if unknown:
        print(f"dg links: unknown rule(s) {', '.join(unknown)}; built: {', '.join(RULES)}"
              + "".join(f"; {n} is not built ({w})" for n, w in NOT_BUILT.items() if n in unknown),
              file=sys.stderr)
        return 2
    if "same_author_window" in chosen and len(chosen) == 1:
        print("dg links: rule:same_author_window never fires alone; add another rule", file=sys.stderr)
        return 2
    if args.min_shared_terms < 1 or not 0 < args.max_df <= 1 or args.window_days < 0 \
            or args.max_per_node < 1 or args.depth < 1:
        print("dg links: parameters out of range", file=sys.stderr)
        return 2
    params = Params(max_depth=args.depth, min_shared_terms=args.min_shared_terms, max_df_fraction=args.max_df,
                    window_days=args.window_days, max_per_node=args.max_per_node)

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        print("dg links: DATABASE_URL is not set", file=sys.stderr)
        return 2
    conn = db.connect(dsn)
    try:
        conn.rollback()
        if args.dry_run:
            conn.execute("SET TRANSACTION READ ONLY")
        repos = [r["external_id"] for r in conn.execute(
            "SELECT external_id FROM node WHERE node_type = 'repository' ORDER BY external_id")]
        if args.repo:
            repo_id = retrieval.resolve_repo(conn, args.repo)
            if repo_id is None:
                print(f"dg links: repo {args.repo!r} has not been ingested", file=sys.stderr)
                return 2
        elif len(repos) == 1:
            repo_id = retrieval.resolve_repo(conn, repos[0])
        else:
            print("dg links: " + ("nothing is ingested" if not repos else
                                  f"{len(repos)} repositories are ingested; name one with --repo"), file=sys.stderr)
            return 2
        result = compute(conn, repo_id, params, chosen)
        if args.dry_run:
            conn.rollback()
        else:
            write(conn, result)
            conn.commit()
        print("\n".join(render(result, args.dry_run)))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
