"""Pre-edit decision manifest: what the record holds about the files an agent is about to change
(issue #178). `dg context --path a.py b.py --format json` and the MCP resource
`dg://manifest/{path}`, kind "manifest".

For each path it returns the Decisions behind the commits that touched it, the pull requests that
touched it and ended without merging, who reviewed that work, what owner rules are recorded, and
what the record is missing, within the context pack's budget (#138), every cut counted.

NO SECOND PATH ATTRIBUTION. Each file's part is built from `query.path_result_document`, the very
function `dg query --path FILE --format json` prints from, so `lifecycle`, `file_coverage`
(including the #219 default-branch counts), `renames`, `at_head`, `refusal` and each Decision's
`result` are that document's fields, copied. The manifest adds only:
- `attempts`: pull requests that list, in their own commit list (`implements`), a commit that
  changed the path, and that `attempts.ended` (#137's reading of `trace.closure_fact`) says ended
  without landing. Read as #137 reads every attempt: how it ended, never why;
- `reviewers`: the logins `reviewed` edges name on that work (`trace.decision_reviewers` for the
  Decisions, the same edge for the attempts). Names only, no ranking;
- `owners`: who CODEOWNERS names for the path (#152, `codeowners.owners_doc`, the one matcher):
  for a file the file, for a directory every file the record holds under it, each with the last
  rule that matches it (`owned`, `unassigned` by a rule naming no one, or `no_rule_matches`,
  never omitted), and the revision of the file that answered, checked against the clone for
  when it was in force;
- `missing`: the path document's `gaps`, then the manifest's own fixed codes;
- the ranking, the budget and `truncated`.

RANKING IS MECHANICAL: tier first (how the commit reaches the Decision, then the strongest evidence
tier of its paths), then recency (the newest commit on the path), then file overlap (how many of
the requested paths the same Decision or attempt touched), then node id. No score, no label, and
no word that reads as a safety judgement: a file with no history is "absent", which says what the
record holds and nothing about the code.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from . import attempts, codeowners, contract, coverage, path_query, query, reasoning
from .retrieval import Candidate

TIER_ORDER = {"explicit": 0, "corroborated": 1, "inferred": 2}

# record -> fixed sentence. None of them interpolates repository text.
RECORD_BY_REFUSAL = {
    None: "decisions",
    "no_rationale_recorded": "no_decision",
    "only_off_default_branch": "off_default_branch_only",
    "path_not_in_history": "absent",
    "file_history_not_ingested": "not_ingested",
}
STATEMENTS = {
    "decisions": "Decisions are recorded for commits that touched this path. They say what the "
    "record holds about why it looks this way, and nothing about whether to change it.",
    "no_decision": "Commits touched this path, but none of them reaches a Decision: no rationale "
    "is recorded. That is an absence in the record, not a judgement about the code.",
    "off_default_branch_only": "Only commits on pull request branches that never reached the "
    "default branch touched this path, so nothing on the default branch explains it.",
    "absent": "Absent: no commit in the ingested window touched this path. That is what the "
    "record holds, and it says nothing about the code; `coverage` and `file_coverage` say what "
    "the window could have contained.",
    "not_ingested": "Unknown: which files each commit changed has not been read, so the record "
    "can't say whether anything touched this path.",
    "error": "This path could not be answered as given; `error` says why.",
}
MISSING = {
    **codeowners.REASONS, **codeowners.MISSING,
    "no_review_recorded": "No review is recorded on the work any Decision here is credited to.",
    "no_failed_attempt_found": "No pull request that ended without merging lists a commit that "
    "changed this path. Only pull requests' own commit lists are read, so an attempt whose "
    "commits were never recorded, or that changed the file under another name, is missed.",
}
RANKING = [
    "Decisions: commits reaching them in their own thread first, then through another thread, "
    "then by inferred edges; within each, by the strongest evidence tier of their paths, then "
    "the newest commit on the path first, then the most requested paths they touched.",
    "Attempts: by the weakest evidence tier linking the pull request to the path, then the most "
    "recently closed first, then the most requested paths they touched.",
    "The order is mechanical. It is not a score and says nothing about risk.",
]
ATTEMPTS_CAVEAT = (
    "An attempt here is a pull request closed without merging whose own commit list holds a "
    "commit that changed the path. How it ended is recorded; why is not, unless someone wrote it."
)
CAVEATS = [ATTEMPTS_CAVEAT, attempts.NO_REASON_CAVEAT, path_query.RENAMES_CAVEAT,
           path_query.ATTRIBUTION_CAVEAT]

# The fields of a `dg query --path` document a manifest entry carries over unchanged.
COPIED = ("path", "match", "files", "renames", "at_head", "lifecycle", "file_coverage", "refusal")


def _ts(t: datetime | None) -> float:
    return t.timestamp() if t else float("-inf")


def _best_tier(result: dict[str, Any]) -> str | None:
    tiers = [p["tier"] for p in result["paths"] if p.get("tier") in TIER_ORDER]
    return min(tiers, key=TIER_ORDER.__getitem__) if tiers else None


def _cut(text: str | None, limit: int | None) -> tuple[str | None, int]:
    if text is None or limit is None or len(text) <= limit:
        return text, 0
    return text[:limit].rstrip() + "...", len(text) - limit


# ---------------------------------------------------------------------------
# Attempts that touched the path
# ---------------------------------------------------------------------------


def file_attempts(conn, r: path_query.Result) -> list[dict[str, Any]]:
    """Ended pull requests whose own commit list holds a commit that changed the path.

    Every commit that touched it counts, on the default branch or not (#219 keeps the latter out
    of the counts, but an unmerged pull request's commits are exactly those). With no clone the
    branch is unknown and `on_default_branch` is null.
    """
    checked = bool(r.branch_check.get("checked"))
    on = {t.node_id for t in r.touches}
    by_commit = {t.node_id: t for t in r.touches + r.off_branch}
    if not by_commit:
        return []
    rows = conn.execute(
        """
        SELECT e.id AS edge_id, e.src_node_id AS pr_id, e.dst_node_id AS commit_id,
               e.evidence_tier::text AS tier, n.external_id, n.title
          FROM edge e JOIN node n ON n.id = e.src_node_id
         WHERE e.edge_type = 'implements' AND n.node_type = 'pull_request'
           AND e.dst_node_id = ANY(%s)
           AND e.valid_to IS NULL AND e.retracted_at IS NULL
         ORDER BY e.src_node_id, e.dst_node_id, e.id
        """, (sorted(by_commit),)).fetchall()
    modifies = sorted({eid for t in by_commit.values() for _f, _c, eid in t.changes})
    mod_tier = {m["id"]: m["tier"] for m in conn.execute(
        "SELECT id, evidence_tier::text AS tier FROM edge WHERE id = ANY(%s)",
        (modifies,)).fetchall()} if modifies else {}

    by_pr: dict[int, list[dict]] = {}
    for row in rows:
        by_pr.setdefault(row["pr_id"], []).append(row)
    out = []
    for pr_id, items in by_pr.items():
        a = attempts.ended(conn, Candidate(pr_id, "pull_request", items[0]["external_id"],
                                           items[0]["title"], "path", 0.0))
        if a is None:
            continue
        via, chain_tiers = [], []
        for row in items:
            t = by_commit[row["commit_id"]]
            mods = [{"edge_id": eid, "edge_type": "modifies", "evidence_tier": mod_tier.get(eid),
                     "change": ch, "file_node_id": fid} for fid, ch, eid in t.changes]
            tiers = [row["tier"]] + [m["evidence_tier"] for m in mods]
            chain_tiers.append(max((x for x in tiers if x in TIER_ORDER),
                                   key=TIER_ORDER.__getitem__, default="inferred"))
            via.append({
                "commit": contract.node_doc(t.node_id, "commit", t.sha, t.title, t.url),
                "committed_at": t.committed_at,
                "on_default_branch": (t.node_id in on) if checked else None,
                "edges": [{"edge_id": row["edge_id"], "edge_type": "implements",
                           "evidence_tier": row["tier"]}] + mods,
            })
        out.append({
            "tier": min(chain_tiers, key=TIER_ORDER.__getitem__),
            "attempt": attempts.attempt_doc(a),
            "via": via,
            "_closed_at": a.closed_at,
        })
    return out


def _attempt_reviewers(conn, pr_ids: list[int]) -> dict[int, list[str]]:
    if not pr_ids:
        return {}
    rows = conn.execute(
        """
        SELECT e.dst_node_id AS pr_id, p.title AS login, min(e.observed_at) AS first_reviewed
          FROM edge e JOIN node p ON p.id = e.src_node_id AND p.node_type = 'person'
         WHERE e.edge_type = 'reviewed' AND e.dst_node_id = ANY(%s)
           AND e.valid_to IS NULL AND e.retracted_at IS NULL AND p.title IS NOT NULL
         GROUP BY 1, 2 ORDER BY 1, 3 NULLS LAST, 2
        """, (sorted(set(pr_ids)),)).fetchall()
    found: dict[int, list[str]] = {}
    for row in rows:
        names = found.setdefault(row["pr_id"], [])
        if row["login"] not in names:
            names.append(row["login"])
    return found


def owner_paths(r: path_query.Result) -> list[str]:
    """The paths CODEOWNERS is asked about: every file the record holds under a directory, else
    the path as asked (a rule applies to a path whether or not any commit touched it)."""
    if r.match == "directory":
        return sorted({f["path"] for f in r.files})
    return [r.path] if r.path else []


def owners(conn, r: path_query.Result, hist=None) -> dict[str, Any] | None:
    """Who CODEOWNERS names for this path, by the last matching rule (#152)."""
    times = [t.committed_at for t in r.touches + r.off_branch]
    return codeowners.owners_doc(conn, r.repo_node_id, owner_paths(r), times, hist=hist)


# ---------------------------------------------------------------------------
# One file, then the document
# ---------------------------------------------------------------------------


def _error_entry(text: str, message: str) -> dict[str, Any]:
    return {"query": text, "path": None, "match": None, "record": "error",
            "statement": STATEMENTS["error"], "error": message, "files": [], "renames": [],
            "at_head": None, "lifecycle": None, "file_coverage": None, "refusal": None,
            "decisions": [], "attempts": [], "owners": None, "reviewers": [], "missing": [],
            "truncated": None}


def _entry(conn, text: str, r: path_query.Result, path_doc: dict[str, Any],
           hist=None) -> dict[str, Any]:
    record = RECORD_BY_REFUSAL[r.refusal]
    entry = {"query": text, **{k: path_doc.get(k) for k in COPIED}, "record": record,
             "statement": STATEMENTS[record], "error": None}
    entry["decisions"] = [{"tier": _best_tier(g["result"]), "file_overlap": 1, "decision": g}
                          for g in path_doc["decisions"]]
    entry["attempts"] = file_attempts(conn, r)
    entry["owners"] = owners(conn, r, hist)
    missing = list(path_doc["gaps"]) + codeowners.missing(entry["owners"])
    if entry["decisions"] and not any(d["reviewers"] for e in entry["decisions"]
                                      for d in e["decision"]["result"]["decisions"]):
        missing.append({"code": "no_review_recorded", "detail": MISSING["no_review_recorded"]})
    if r.touches or r.off_branch:
        if not entry["attempts"]:
            missing.append({"code": "no_failed_attempt_found",
                            "detail": MISSING["no_failed_attempt_found"]})
    entry["missing"] = missing
    return entry


def _reviewers(conn, entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Every reviewer named on this file's Decisions and attempts, before any cut."""
    names: dict[str, dict[str, list[int]]] = {}
    for e in entry["decisions"]:
        did = e["decision"]["decision_node_id"]
        for d in e["decision"]["result"]["decisions"]:
            if d["node_id"] == did:
                for login in d["reviewers"]:
                    names.setdefault(login, {"decisions": [], "attempts": []})["decisions"].append(did)
    pr_ids = [a["attempt"]["start"]["node_id"] for a in entry["attempts"]]
    for pr, logins in _attempt_reviewers(conn, pr_ids).items():
        for login in logins:
            names.setdefault(login, {"decisions": [], "attempts": []})["attempts"].append(pr)
    return [{"login": k, "decision_node_ids": sorted(set(v["decisions"])),
             "attempt_node_ids": sorted(set(v["attempts"]))} for k, v in sorted(names.items())]


def rank(entries: list[dict[str, Any]]) -> None:
    """File overlap across the request, then the mechanical order, in place."""
    seen_d: dict[int, set[int]] = {}
    seen_a: dict[int, set[int]] = {}
    for i, e in enumerate(entries):
        for d in e["decisions"]:
            seen_d.setdefault(d["decision"]["decision_node_id"], set()).add(i)
        for a in e["attempts"]:
            seen_a.setdefault(a["attempt"]["start"]["node_id"], set()).add(i)
    for e in entries:
        for d in e["decisions"]:
            d["file_overlap"] = len(seen_d[d["decision"]["decision_node_id"]])
        for a in e["attempts"]:
            a["file_overlap"] = len(seen_a[a["attempt"]["start"]["node_id"]])
        e["decisions"].sort(key=lambda d: (
            path_query.KIND_ORDER[d["decision"]["attribution"]],
            TIER_ORDER.get(d["tier"], len(TIER_ORDER)),
            -_ts(d["decision"]["newest_touch_at"]), -d["file_overlap"],
            d["decision"]["decision_node_id"]))
        e["attempts"].sort(key=lambda a: (
            TIER_ORDER.get(a["tier"], len(TIER_ORDER)), -_ts(a["_closed_at"]),
            -a["file_overlap"], a["attempt"]["start"]["node_id"]))
        for a in e["attempts"]:
            del a["_closed_at"]


def apply_budget(entry: dict[str, Any], *, max_decisions: int | None, max_attempts: int | None,
                 max_quote_chars: int | None) -> dict[str, int]:
    """Cut one entry to the budget and count everything removed. Paths were capped per Decision
    by the walk and are counted from each result's own `truncated`."""
    cut = {"decisions_omitted": 0, "attempts_omitted": 0, "paths_omitted": 0,
           "quote_chars_cut": 0}
    if max_decisions is not None and len(entry["decisions"]) > max_decisions:
        cut["decisions_omitted"] = len(entry["decisions"]) - max_decisions
        entry["decisions"] = entry["decisions"][:max_decisions]
    if max_attempts is not None and len(entry["attempts"]) > max_attempts:
        cut["attempts_omitted"] = len(entry["attempts"]) - max_attempts
        entry["attempts"] = entry["attempts"][:max_attempts]
    for d in entry["decisions"]:
        result = d["decision"]["result"]
        cut["paths_omitted"] += (result["truncated"] or {}).get("paths_omitted", 0)
        if result.get("context"):
            result["context"]["excerpt"], n = _cut(result["context"]["excerpt"], max_quote_chars)
            cut["quote_chars_cut"] += n
    for a in entry["attempts"]:
        said = a["attempt"].get("last_word")
        if said:
            said["body"], n = _cut(said["body"], max_quote_chars)
            cut["quote_chars_cut"] += n
    entry["truncated"] = cut if any(cut.values()) else None
    return cut


def build(conn, paths: list[str], *, repo_node_id: int | None = None,
          max_depth: int = reasoning.DEFAULT_MAX_DEPTH, max_paths: int | None = None,
          max_quote_chars: int | None = None, max_decisions: int | None = None,
          max_attempts: int | None = None, quotes: str = "all",
          command: str = "context") -> dict[str, Any]:
    """The manifest for `paths`, in the order given. A path that can't be answered as given is an
    entry with `record: "error"`, not a failure of the whole document."""
    entries, repos = [], set()
    histories: dict[int | None, Any] = {}  # the clone's CODEOWNERS history, read once per repo
    for text in paths:
        try:
            # quotes "all" here: the mode is applied once, to the whole manifest, so its count
            # of suppressed fields is the manifest's own.
            r, doc, _code = query.path_result_document(
                conn, text, repo_node_id=repo_node_id, depth=max_depth, max_paths=max_paths,
                list_all=False, quotes="all", command=command)
        except path_query.PathError as exc:
            entries.append(_error_entry(text, str(exc)))
            continue
        repos.add(r.repo_node_id)
        entries.append(_entry(conn, text, r, doc, histories))
    for e in entries:
        if e["record"] != "error":
            e["reviewers"] = _reviewers(conn, e)
    rank(entries)
    totals = {"decisions_omitted": 0, "attempts_omitted": 0, "paths_omitted": 0,
              "quote_chars_cut": 0}
    for e in entries:
        for k, v in apply_budget(e, max_decisions=max_decisions, max_attempts=max_attempts,
                                 max_quote_chars=max_quote_chars).items():
            totals[k] += v
    doc = {
        "schema_version": contract.SCHEMA_VERSION,
        "kind": "manifest",
        "paths": list(paths),
        "repository_text_fields": list(contract.REPOSITORY_TEXT_FIELDS),
        "order": list(RANKING),  # the sort rule; no score exists
        "budget": {"max_paths": max_paths, "max_quote_chars": max_quote_chars,
                   "max_decisions": max_decisions, "max_attempts": max_attempts},
        "truncated": totals if any(totals.values()) else None,
        "entries": entries,
        "owners_coverage": _owners_coverage(entries),
        "caveats": list(CAVEATS),
    }
    doc = contract.finish_from_db(conn, doc, quotes, request={
        "command": command, "paths": list(paths), "manifest": True, "max_depth": max_depth,
        "max_paths": max_paths, "max_quote_chars": max_quote_chars,
        "max_decisions": max_decisions, "max_attempts": max_attempts, "quotes": quotes,
    })
    repo = next(iter(repos)) if len(repos) == 1 else repo_node_id
    doc["coverage"] = coverage.compute(conn, start_node_ids=[], repo_node_id=repo)
    return doc


def _owners_coverage(entries: list[dict[str, Any]]) -> dict[str, int] | None:
    """Across the request: k of n files have an owner rule. Each file counted once; None when no
    entry could be resolved."""
    seen: dict[str, str] = {}
    for e in entries:
        o = e.get("owners")
        if o and o["resolved"]:
            for p in o["paths"]:
                seen.setdefault(p["path"], p["status"])
    if not seen:
        return None
    return codeowners.coverage([{"status": v} for v in seen.values()])


def exit_code(doc: dict[str, Any]) -> int:
    """0 when every path was answered (an absence is an answer); 2 when one could not be read."""
    return 2 if any(e["record"] == "error" for e in doc["entries"]) else 0

