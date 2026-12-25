"""Decision timeline: `dg timeline [--repo R] [--path P] [--since D] [--until D]` (issue #215).

The story in order: what was proposed, accepted, implemented, superseded and reversed, and, for a
file, when it was added, renamed and deleted. A thin view over what other passes already record;
nothing here infers anything:

* Decision events are #205's state events (`lifecycle.for_decisions`), each with its rule, who,
  when and the evidence node. Every rule fires on an explicit signal only (ADR 0003), so every
  such event is tier `explicit`.
* File events (`--path FILE`) are #193's file lifecycle (`path_query.lifecycle`): the change git
  recorded on a `modifies` edge, and the identical-content renames of #149, with that edge's tier.
* Chains: a Superseded event names the artifact that superseded it. When that artifact is in
  another Decision's thread (or is one of its commits), the two are drawn connected; when it is in
  no Decision's thread, that is said, not filled in.
* "Why it changed" is the evidence's own title and, where a rule matched text, the exact text it
  matched (a revert trailer, a "replaces #N" phrase), labelled as what was said, never as the
  reason.
* Gaps (`--path`): consecutive commits on the default branch that touched the path and reach no
  Decision are one row, "N commits, no recorded decision". Every run is shown, however short:
  choosing a length that counts as "long" would be a judgment the record doesn't make.

What it can't see is stated: the lifecycle pass not run, reverts not checked for want of a clone,
Deprecated never checkable, events outside --since/--until, and nothing older than the ingested
window. `dg report` draws the same `collect` as its Timeline section.
"""

from __future__ import annotations

import argparse
import html
import os
import sys
from datetime import datetime, time, timezone
from typing import Any

from . import contract, coverage, lifecycle, path_query, reasoning, render

FORMATS = ("text", "md", "json", "html")
FILE_EVENTS = ("added", "renamed", "deleted")
GAP_EVENT = "commits_without_decision"
EVENTS = lifecycle.STATES + FILE_EVENTS + (GAP_EVENT,)
_ORDER = {e: i for i, e in enumerate(EVENTS)}

FILE_RULES = {
    "git_recorded_change": "the change git recorded for this commit and path (#148): added or "
                           "deleted",
    "git_exact_rename": "git recorded identical content at the new path in one commit (#149)",
}
GAP_DETAIL = ("Consecutive commits on the default branch that touched this path and reach no "
              "Decision: nothing in the ingested window records why they were made.")
LIFECYCLE_TIER_NOTE = ("Decision events are tier explicit: ADR 0003 lets only an explicit signal "
                       "set a state, and each event names the rule that fired.")

REFUSALS = {
    "no_decisions": "The graph holds no Decision for this repository, so there is no history of "
                    "Decisions to put in order. That is a result, not a failure: the rubric asserts "
                    "a Decision only where a motivating issue and merged work share a thread.",
    **path_query.REFUSALS,
}

GAPS = {
    "lifecycle_not_migrated": "This database has no lifecycle table (migration 0026, #205), so no "
                              "Decision event can be shown.",
    "lifecycle_not_run": "The lifecycle pass has not run for {n}: their events are not shown. "
                         "`dg ingest` runs it after synthesis.",
    "reverts_not_checked": "Reverts were not checked for {n} (TraceMind had no readable clone when "
                           "the pass ran), so a Reversed event can be missing for them.",
    "deprecated_not_checked": lifecycle.NOT_EVIDENCED["deprecated"],
    "superseded_by_no_decision": "{n} names an artifact that is in no Decision's thread, so it is "
                                 "drawn without a successor.",
    "commits_without_decision_not_placed": "For a whole repository, commits that reach no Decision "
                                           "are not placed on the timeline; `dg timeline --path` "
                                           "shows them for a path, and `dg report` counts them.",
    "file_lifecycle_file_only": "File events (added, renamed, deleted) are shown for a file, not "
                                "a directory; `dg timeline --path FILE` shows them for each.",
    "before_since": "Events before --since are not shown.",
    "after_until": "Events after --until are not shown, and each Decision's state is the one it "
                   "had then.",
    "branch_not_checked": "Not checked against the default branch (TraceMind has no clone here), "
                          "so a gap row can include commits from pull requests that never merged.",
    "commits_off_default_branch": "Not shown: {n} on pull request branches that never reached the "
                                  "default branch.",
    "outside_window": "Nothing older than the ingested window is in the record: the earliest event "
                      "shown is the earliest the graph holds, not the beginning.",
    **{k: v for k, v in path_query.GAPS.items()},
}

CAVEATS = (lifecycle.CAVEAT, LIFECYCLE_TIER_NOTE,
           "Quoted text is what was said, as the record holds it; it is not offered as the reason.")


_NOT_RUN = ("The lifecycle pass has not run for this Decision; `dg ingest` runs it after "
            "synthesis.")


class TimelineError(ValueError):
    """A sentence for an argument that can't be answered as given."""


# ---------------------------------------------------------------------------
# Bounds
# ---------------------------------------------------------------------------


def parse_bound(name: str, text: str | None, *, end_of_day: bool) -> datetime | None:
    """A date or ISO instant; a bare date means the start of that day (--since) or its end
    (--until), so `--until 2026-01-31` includes that day. A time without a zone is UTC."""
    if not text:
        return None
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise TimelineError(f"{name} {render.one_line(text)!r} is not a date. Use YYYY-MM-DD, or a "
                            "full ISO instant like 2026-03-01T00:00:00Z.") from None
    if len(text.strip()) == 10 and end_of_day:
        value = datetime.combine(value.date(), time.max)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def _at(value) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def _inside(at: datetime | None, since: datetime | None, until: datetime | None) -> bool:
    if at is None:
        return since is None and until is None  # an undated event can't be placed in a bound
    return (since is None or at >= since) and (until is None or at <= until)


# ---------------------------------------------------------------------------
# Collecting
# ---------------------------------------------------------------------------


def _decisions(conn, repo_node_id: int | None) -> dict[int, dict]:
    rows = conn.execute(
        "SELECT d.node_id, n.external_id, n.title, n.url FROM decision d JOIN node n ON n.id = d.node_id "
        "WHERE n.repo_node_id IS NOT DISTINCT FROM %s ORDER BY d.node_id", (repo_node_id,)).fetchall()
    return {r["node_id"]: contract.node_doc(r["node_id"], "decision", r["external_id"], r["title"],
                                            r["url"]) for r in rows}


def _members(conn, decision_ids) -> dict[int, set[int]]:
    """artifact node id -> the Decisions whose thread (or own commits) hold it, as #205 reads them."""
    out: dict[int, set[int]] = {}
    for d in decision_ids:
        read = lifecycle._read(conn, d)
        for nid in {d, *(a["id"] for a in read.thread), *read.own.values()}:
            out.setdefault(nid, set()).add(d)
    return out


def _nodes(conn, ids) -> dict[int, dict]:
    ids = sorted({i for i in ids if i is not None})
    if not ids:
        return {}
    return {r["id"]: contract.node_doc(r["id"], r["node_type"], r["external_id"], r["title"], r["url"])
            for r in conn.execute("SELECT id, node_type::text AS node_type, external_id, title, url "
                                  "FROM node WHERE id = ANY(%s)", (ids,)).fetchall()}


def _commit_doc(t) -> dict[str, Any]:
    doc = contract.node_doc(t.node_id, "commit", t.sha, t.title, t.url)
    doc["committed_at"] = t.committed_at
    return doc


def _tiers(conn, edge_ids) -> dict[int, str]:
    ids = sorted(set(edge_ids))
    if not ids:
        return {}
    return {r["id"]: r["t"] for r in conn.execute(
        "SELECT id, evidence_tier::text AS t FROM edge WHERE id = ANY(%s)", (ids,)).fetchall()}


def _file_events(conn, r, since, until) -> list[dict]:
    life = path_query.lifecycle(r)
    if life is None:
        return []
    renames = {(x.commit_id, x.new_id): x for x in r.renames}
    edges = {}
    for t in r.touches:
        for fid, _change, eid in t.changes:
            edges[(t.node_id, fid)] = eid
    tiers = _tiers(conn, edges.values())
    out = []
    for e in life["events"]:
        if not _inside(e.at, since, until):
            continue
        if e.event == "renamed":
            x = renames.get((e.commit_id, e.file_id))
            edge_id, tier, rule = (x.edge_id, x.tier, "git_exact_rename") if x else (None, None, "git_exact_rename")
        else:
            edge_id = edges.get((e.commit_id, e.file_id))
            tier, rule = tiers.get(edge_id), "git_recorded_change"
        t = e.touch
        evidence = (_commit_doc(t) if t is not None else
                    contract.node_doc(e.commit_id, "commit", e.sha, None, None))
        out.append({
            "at": e.at, "event": e.event, "decision_node_id": None,
            "decision_node_ids": sorted(t.decisions) if t is not None else [],
            "attribution": t.best if t is not None else None,
            "rule": rule, "detail": FILE_RULES[rule], "evidence_tier": tier, "edge_id": edge_id,
            "evidence": evidence, "file_node_id": e.file_id, "old_file_node_id": e.old_file_id,
        })
    return out


def _gap_rows(touches, since, until) -> list[dict]:
    """Runs of consecutive commits (oldest first) that reach no Decision."""
    dated = sorted((t for t in touches if _inside(t.committed_at, since, until)),
                   key=lambda t: (t.committed_at is None, t.committed_at or datetime.min.replace(
                       tzinfo=timezone.utc), t.node_id))
    rows, run = [], []

    def close():
        if run:
            rows.append({"at": run[0].committed_at, "through": run[-1].committed_at,
                         "event": GAP_EVENT, "decision_node_id": None, "rule": None,
                         "detail": GAP_DETAIL, "evidence_tier": None, "evidence": None,
                         "count": len(run), "commits": [_commit_doc(t) for t in run]})
            run.clear()

    for t in dated:
        if t.best is None:
            run.append(t)
        else:
            close()
    close()
    return rows


def _chains(links: list[tuple[int, int]]) -> list[list[int]]:
    """Every maximal path A -> B -> C through "A superseded by B" links, roots first."""
    nxt: dict[int, list[int]] = {}
    for a, b in links:
        if b not in nxt.setdefault(a, []):
            nxt[a].append(b)
    targets = {b for _, b in links}
    roots = sorted(a for a in nxt if a not in targets) or sorted(nxt)[:1]
    out: list[list[int]] = []

    def walk(path):
        here = path[-1]
        onward = [b for b in sorted(nxt.get(here, [])) if b not in path]
        if not onward:
            if len(path) > 1:
                out.append(path)
            return
        for b in onward:
            walk(path + [b])

    for r in roots:
        walk([r])
    covered = {(p[i], p[i + 1]) for p in out for i in range(len(p) - 1)}
    for a, b in sorted(set(links)):
        if (a, b) not in covered:  # a link only reachable inside a cycle
            out.append([a, b])
    return out


def collect(conn, *, repo_node_id: int | None, path: str | None = None,
            since: datetime | None = None, until: datetime | None = None,
            max_depth: int = reasoning.DEFAULT_MAX_DEPTH,
            lifecycle_docs: dict[int, dict] | None = None) -> dict[str, Any]:
    """The timeline as plain data. `lifecycle_docs` (as `lifecycle.for_decisions` returns them)
    replaces the table read: `dg report` passes the ones it already has."""
    if since is not None and until is not None and since > until:
        raise TimelineError("--since is after --until, so no event could be shown.")
    r = None
    if path is not None:
        r = path_query.query(conn, path, repo_node_id=repo_node_id, max_depth=max_depth)
        repo_node_id = r.repo_node_id
    everyone = _decisions(conn, repo_node_id)
    gaps: dict[str, str] = {}
    refusal = None
    events: list[dict] = []
    if r is not None:
        scope = {g.decision_id: g.attribution for g in r.groups}
        if r.refusal is not None:
            refusal = r.refusal
        if r.refusal not in ("path_not_in_history", "file_history_not_ingested"):
            events += _file_events(conn, r, since, until)
            events += _gap_rows(r.touches, since, until)
            if r.match == "directory":
                gaps["file_lifecycle_file_only"] = GAPS["file_lifecycle_file_only"]
            if (r.touches or r.off_branch) and not r.branch_check.get("checked"):
                gaps["branch_not_checked"] = GAPS["branch_not_checked"]
            if r.off_branch:
                gaps["commits_off_default_branch"] = GAPS["commits_off_default_branch"].format(
                    n=render.plural(len(r.off_branch), "commit"))
        for g in path_query.gaps(r):
            gaps[g["code"]] = g["detail"]
    else:
        scope = {d: None for d in everyone}
        if not everyone:
            refusal = "no_decisions"
        else:
            gaps["commits_without_decision_not_placed"] = GAPS["commits_without_decision_not_placed"]

    if lifecycle_docs is None:
        lifecycle_docs = lifecycle.for_decisions(conn, scope, as_of=until) if scope else {}
    docs = {d: lifecycle_docs.get(d) for d in scope}

    raw: list[tuple[int, dict]] = []
    for d, doc in docs.items():
        if doc and doc.get("computed"):
            raw += [(d, e) for e in doc["events"] if _inside(_at(e["at"]), None, until)]
    members = _members(conn, everyone) if any(e["state"] == "superseded" for _, e in raw) else {}
    nodes = _nodes(conn, [e["evidence"]["node_id"] for _, e in raw])
    links: list[tuple[int, int]] = []
    orphaned = 0
    decisions: list[dict] = []
    for d, doc in docs.items():
        entry: dict[str, Any] = {"decision": everyone.get(d) or contract.node_doc(d, "decision", None, None, None),
                                 "attribution": scope[d]}
        if not doc or not doc.get("computed"):
            doc = doc or {"reason": "not_run", "detail": _NOT_RUN}
            entry.update({"computed": False, "reason": doc["reason"], "detail": doc["detail"]})
            decisions.append(entry)
            continue
        mine = [e for dd, e in raw if dd == d]
        cur = lifecycle.current_of(mine)
        entry.update({"computed": True, "current": cur["state"] if cur else None,
                      "not_evidenced": [dict(m) for m in doc["not_evidenced"]]})
        decisions.append(entry)
    for d, e in raw:
        at = _at(e["at"])
        if e["state"] == "superseded":
            by = sorted(members.get(e["evidence"]["node_id"], set()) - {d})
            links += [(d, b) for b in by]
        else:
            by = None
        if not _inside(at, since, None):
            continue
        if by == []:
            orphaned += 1
        ev = dict(nodes.get(e["evidence"]["node_id"]) or {
            "node_id": e["evidence"]["node_id"], "type": None, "external_id": None,
            "ref": e["evidence"]["ref"], "url": e["evidence"]["url"], "title": None})
        if e["evidence"].get("excerpt") is not None:
            ev["excerpt"] = e["evidence"]["excerpt"]
        row = {"at": at, "event": e["state"], "decision_node_id": d, "rule": e["rule"],
               "detail": e["detail"], "evidence_tier": "explicit", "login": e["login"],
               "standing": e["standing"], "evidence": ev}
        if by is not None:
            row["superseded_by"] = [everyone[b] for b in by if b in everyone]
        events.append(row)

    first = {}
    for e in events:
        if e["decision_node_id"] is not None and e["at"] is not None:
            first.setdefault(e["decision_node_id"], e["at"])
    far = datetime.max.replace(tzinfo=timezone.utc)
    decisions.sort(key=lambda x: (first.get(x["decision"]["node_id"], far), x["decision"]["node_id"]))
    events.sort(key=lambda e: (e["at"] is None, e["at"] or far, _ORDER[e["event"]],
                               e["decision_node_id"] or 0, (e.get("evidence") or {}).get("node_id") or 0))

    not_migrated = [x for x in decisions if not x["computed"] and x.get("reason") == "not_migrated"]
    not_run = [x for x in decisions if not x["computed"] and x.get("reason") != "not_migrated"]
    if not_migrated:
        gaps["lifecycle_not_migrated"] = GAPS["lifecycle_not_migrated"]
    if not_run:
        gaps["lifecycle_not_run"] = GAPS["lifecycle_not_run"].format(
            n=render.plural(len(not_run), "Decision"))
    unchecked = sum(1 for x in decisions if x["computed"] and any(
        m["state"] == "reversed" and m["detail"] != lifecycle.NOT_EVIDENCED["reversed"]
        for m in x["not_evidenced"]))
    if unchecked:
        gaps["reverts_not_checked"] = GAPS["reverts_not_checked"].format(
            n=render.plural(unchecked, "Decision"))
    if any(x["computed"] for x in decisions):
        gaps["deprecated_not_checked"] = GAPS["deprecated_not_checked"]
    if orphaned:
        gaps["superseded_by_no_decision"] = GAPS["superseded_by_no_decision"].format(
            n=render.plural(orphaned, "Superseded event"))
    if since is not None:
        gaps["before_since"] = GAPS["before_since"]
    if until is not None:
        gaps["after_until"] = GAPS["after_until"]
    gaps["outside_window"] = GAPS["outside_window"]

    chains = [{"decisions": [everyone[d] for d in c if d in everyone]} for c in _chains(links)]
    return {
        "repo_node_id": repo_node_id,
        "path": None if r is None else r.path,
        "match": None if r is None else r.match,
        "since": since, "until": until,
        "found": bool(events),
        "events": events,
        "chains": chains,
        "decisions": decisions,
        "refusal": None if refusal is None else {"kind": refusal, "message": REFUSALS[refusal]},
        "gaps": [{"code": k, "detail": gaps[k]} for k in GAPS if k in gaps],
        "caveats": list(CAVEATS),
    }


def document(conn, data: dict[str, Any], *, quotes: str = "all",
             request: dict[str, Any] | None = None) -> dict[str, Any]:
    """`collect`'s data as a v1 document, kind "timeline"."""
    repo = data["repo_node_id"]
    row = conn.execute("SELECT external_id, title, url FROM node WHERE id = %s",
                       (repo,)).fetchone() if repo is not None else None
    doc = {
        "schema_version": contract.SCHEMA_VERSION,
        "kind": "timeline",
        "repository": None if row is None else contract.node_doc(repo, "repository", row["external_id"],
                                                                 None, row["url"]),
        "path": data["path"],
        "match": data["match"],
        "since": data["since"],
        "until": data["until"],
        "repository_text_fields": list(contract.REPOSITORY_TEXT_FIELDS),
        **{k: data[k] for k in ("found", "events", "chains", "decisions", "refusal", "gaps", "caveats")},
    }
    doc = contract.finish_from_db(conn, doc, quotes, request=request or {"command": "timeline"})
    doc["coverage"] = coverage.compute(conn, start_node_ids=[], repo_node_id=repo)
    return doc


def exit_code(data: dict[str, Any]) -> int:
    r = data.get("refusal") or {}
    return 1 if r.get("kind") in ("path_not_in_history", "file_history_not_ingested") else 0


# ---------------------------------------------------------------------------
# Rendering: every renderer reads the same data; repository text only through one_line/md/escape
# ---------------------------------------------------------------------------


def _day(at) -> str:
    at = _at(at)
    return f"{at:%Y-%m-%d}" if at else "date unknown"


def _labels(data) -> dict[int, str]:
    return {x["decision"]["node_id"]: f"[{i}]" for i, x in enumerate(data["decisions"], 1)}


def _parts(e: dict, labels: dict[int, str], esc) -> dict[str, Any]:
    """One event as fixed words around escaped repository text. `esc` makes text inert for the
    format; everything else here is system text."""
    ev = e.get("evidence") or {}
    ref = ev.get("ref") or "?"
    if e["event"] == GAP_EVENT:
        span = "" if e["through"] == e["at"] else f" ({_day(e['at'])} .. {_day(e['through'])})"
        return {"what": f"{render.plural(e['count'], 'commit')}, no recorded decision{span}",
                "who": "", "said": None, "title": None, "tail": ""}
    if e["event"] in FILE_EVENTS:
        names = [labels.get(d, "a Decision") for d in e.get("decision_node_ids") or []]
        how = {"own_thread": "", "other_thread": " only through another thread",
               "inferred": " only by inferred edges", None: ""}[e.get("attribution")]
        tail = (f"reaches {', '.join(names)}{how}" if names else "no Decision")
        return {"what": f"file {e['event']}", "who": f"{ref}", "said": None,
                "title": ev.get("title"), "tail": tail}
    who = esc(e["login"]) + (f" ({esc(e['standing'])})" if e.get("standing") else "")
    how = {
        "first_opened_in_thread": f"{ref} opened by {who}",
        "approving_review_with_standing": f"approving review on {ref} by {who}",
        "landing_merge": f"{ref} merged; closed by {who}",
        "landing_commit": f"{ref} committed by {who}",
        "explicit_supersedes_edge": f"{ref} supersedes it (explicit edge), by {who}",
        "superseding_phrase": f"{ref} by {who}, in a Decision that landed later",
    }.get(e["rule"], f"{ref} by {who}")
    return {"what": lifecycle.LABELS[e["event"]], "who": how, "said": ev.get("excerpt"),
            "title": ev.get("title") if e["event"] in ("superseded", "reversed") else None, "tail": ""}


def _heading(data) -> str:
    scope = "the whole repository" if data["path"] is None else (
        ("directory " if data["match"] == "directory" else "") + render.one_line(data["path"]))
    win = ""
    if data["since"] or data["until"]:
        win = f"  from {_day(data['since']) if data['since'] else 'the start'} to " \
              f"{_day(data['until']) if data['until'] else 'now'}"
    return scope + win


def render_text(data: dict[str, Any], out=None) -> None:
    out = out or sys.stdout
    p = lambda s="": print(s, file=out)  # noqa: E731
    labels = _labels(data)
    titles = {x["decision"]["node_id"]: x["decision"]["title"] for x in data["decisions"]}
    p(render.bold("Decision timeline   ") + render.dim(_heading(data)))
    p()
    if data["refusal"]:
        p(render.bold("  No timeline — and that is a result, not a failure"
                      if data["refusal"]["kind"] != "no_rationale_recorded"
                      else "  No Decision behind this path — and that is a result, not a failure"))
        for line in path_query._wrap(data["refusal"]["message"]):
            p(f"    {line}")
        p()
    for e in data["events"]:
        parts = _parts(e, labels, render.one_line)
        d = e["decision_node_id"]
        whose = f"{labels.get(d, '')} {render.one_line(titles.get(d))[:56]}  " if d is not None else ""
        tier = f"  [{e['evidence_tier']} · {e['rule']}]" if e["rule"] else ""
        title = f', titled "{render.one_line(parts["title"])[:56]}"' if parts["title"] else ""
        line = f"  {_day(e['at'])}  {parts['what']:<12} {whose}{parts['who']}{title}".rstrip()
        if parts["tail"]:
            line += render.dim(f"  → {parts['tail']}")
        p(line + render.dim(tier))
        if parts["said"]:
            p(render.dim("                what was said: ") + f'"{render.one_line(parts["said"])}"')
        for b in e.get("superseded_by", []) or []:
            p(f"                └ superseded by {labels.get(b['node_id'], 'decision')} "
              f"{render.one_line(b['title'])[:60]}")
        if e["event"] == "superseded" and not e.get("superseded_by"):
            p(render.dim("                └ superseded by an artifact in no Decision's thread"))
    if not data["events"] and not data["refusal"]:
        p("  No event in this window.")
    p()
    if data["chains"]:
        p(render.bold("  Supersession chains"))
        for c in data["chains"]:
            for depth, node in enumerate(c["decisions"]):
                name = f"{labels.get(node['node_id'], 'decision')} {render.one_line(node['title'])[:60]}"
                p(f"    {'  ' * depth}{'└ superseded by ' if depth else ''}{name}")
        p()
    if data["decisions"]:
        p(render.bold("  Decisions"))
        for x in data["decisions"]:
            d = x["decision"]
            head = f"    {labels[d['node_id']]} {render.one_line(d['title'])[:64]}"
            if x["attribution"] in ("other_thread", "inferred"):
                head += render.dim("  (only through another thread)" if x["attribution"] == "other_thread"
                                   else "  (only by inferred edges: a lead, not a record)")
            p(head)
            if not x["computed"]:
                p(render.dim(f"        lifecycle not computed: {x['detail']}"))
                continue
            state = lifecycle.LABELS[x["current"]] if x["current"] else "no state evidenced"
            missing = ", ".join(m["state"] for m in x["not_evidenced"])
            p(render.dim(f"        state: {state}" + (f"; not evidenced: {missing}" if missing else "")))
        p()
    p(render.bold("  What this can't show"))
    for g in data["gaps"]:
        for i, line in enumerate(path_query._wrap(g["detail"], 84)):
            p(f"    {'-' if i == 0 else ' '} {line}")
    for c in data["caveats"]:
        p(render.dim(f"    {c}"))


def render_md(data: dict[str, Any]) -> str:
    from .adr_export import link, md

    labels = _labels(data)
    titles = {x["decision"]["node_id"]: x["decision"]["title"] for x in data["decisions"]}
    heading = md(data["path"]) if data["path"] is not None else "the whole repository"
    out = [f"# Decision timeline: {heading}", ""]
    if data["since"] or data["until"]:
        out += [f"Window: {_day(data['since']) if data['since'] else 'the start'} to "
                f"{_day(data['until']) if data['until'] else 'now'}.", ""]
    if data["refusal"]:
        out += [f"**No timeline.** {data['refusal']['message']}", ""]
    for e in data["events"]:
        parts = _parts(e, labels, md)
        ev = e.get("evidence") or {}
        d = e["decision_node_id"]
        whose = f"{labels.get(d, '')} {md(titles.get(d))}: " if d is not None else ""
        who = parts["who"]
        if ev.get("ref") and ev.get("url") and ev["ref"] in who:
            who = who.replace(ev["ref"], link(ev["ref"], ev["url"]), 1)
        line = f"* **{_day(e['at'])}** {parts['what']}" + (f". {whose}{who}" if who else "")
        if parts["title"]:
            line += f', titled "{md(parts["title"])}"'
        if parts["tail"]:
            line += f" ({parts['tail']})"
        if e["rule"]:
            line += f". Tier {e['evidence_tier'] or 'unknown'}, rule `{e['rule']}`"
        out.append(line + ".")
        if parts["said"]:
            out.append(f"  * What was said: \"{md(parts['said'])}\"")
        for b in e.get("superseded_by", []) or []:
            out.append(f"  * └ superseded by {labels.get(b['node_id'], 'decision')} {md(b['title'])}")
        if e["event"] == "superseded" and not e.get("superseded_by"):
            out.append("  * └ superseded by an artifact in no Decision's thread")
    if not data["events"] and not data["refusal"]:
        out.append("No event in this window.")
    out.append("")
    if data["chains"]:
        out += ["## Supersession chains", ""]
        for c in data["chains"]:
            out.append("* " + " → superseded by ".join(
                f"{labels.get(n['node_id'], 'decision')} {md(n['title'])}" for n in c["decisions"]))
        out.append("")
    if data["decisions"]:
        out += ["## Decisions", ""]
        for x in data["decisions"]:
            d = x["decision"]
            if not x["computed"]:
                out.append(f"* {labels[d['node_id']]} {md(d['title'])}: lifecycle not computed. {x['detail']}")
                continue
            state = lifecycle.LABELS[x["current"]] if x["current"] else "no state evidenced"
            missing = ", ".join(m["state"] for m in x["not_evidenced"]) or "none"
            out.append(f"* {labels[d['node_id']]} {md(d['title'])}: {state}. Not evidenced: {missing}.")
        out.append("")
    out += ["## What this can't show", ""] + [f"* {g['detail']}" for g in data["gaps"]] + [""]
    out += [x for c in data["caveats"] for x in (f"_{c}_", "")]
    return "\n".join(out).rstrip("\n") + "\n"


_PAGE_CSS = """
body{font:15px/1.5 system-ui,sans-serif;max-width:960px;margin:2rem auto;padding:0 1rem;color:#222}
h1{font-size:1.4rem}h2{font-size:1.1rem;margin-top:2rem}.meta{color:#666;font-size:.85rem}
.caveat{color:#555;font-size:.9rem}
@media (prefers-color-scheme: dark){body{background:#111;color:#ddd}.meta,.caveat{color:#aaa}}
"""
# The timeline's own classes, carried with the fragment so `dg report` draws it the same way.
_TL_CSS = """
ol.tl{list-style:none;margin:0;padding:0 0 0 1.2rem;border-left:2px solid #bbb}
ol.tl li{position:relative;margin:0 0 .9rem;padding-left:.6rem}
ol.tl li::before{content:"";position:absolute;left:-1.62rem;top:.45rem;width:.7rem;height:.7rem;
border-radius:50%;background:#888}
ol.tl li.superseded::before,ol.tl li.reversed::before{background:#b35}
ol.tl li.gap::before{background:#fff;border:2px dashed #999}
.tl .when{font-variant-numeric:tabular-nums;opacity:.75;margin-right:.5rem}.tl .what{font-weight:600}
.tl .said{margin:.2rem 0 0 1rem;opacity:.85}.tl .chain{margin:.2rem 0 0 1rem}.tl .meta{opacity:.7;font-size:.85rem}
"""


def _a(url: str | None, text: str) -> str:
    """Escaped `text`, linked only when `url` is a plain https URL."""
    from .adr_export import _SAFE_URL

    t = html.escape(text, quote=True)
    return f'<a href="{html.escape(url, quote=True)}">{t}</a>' if url and _SAFE_URL.match(url) else t


def section_html(data: dict[str, Any] | None, *, heading: str = "h2") -> str:
    """The timeline as an HTML fragment: a vertical list, oldest first, with links."""
    if not data:
        return ""
    esc = lambda s: html.escape(render.one_line(s), quote=True)  # noqa: E731
    labels = _labels(data)
    titles = {x["decision"]["node_id"]: x["decision"] for x in data["decisions"]}
    out = [f"<style>{_TL_CSS}</style>", f"<{heading}>Timeline</{heading}>"]
    if data["refusal"]:
        out.append(f'<p class="caveat"><strong>No timeline.</strong> {html.escape(data["refusal"]["message"])}</p>')
    items = []
    for e in data["events"]:
        parts = _parts(e, labels, render.one_line)
        ev = e.get("evidence") or {}
        d = e["decision_node_id"]
        cls = "gap" if e["event"] == GAP_EVENT else e["event"]
        whose = ""
        if d is not None:
            dec = titles.get(d) or {}
            whose = f' {html.escape(labels.get(d, ""))} {_a(dec.get("url"), render.one_line(dec.get("title")))}:'
        who = html.escape(parts["who"])
        if ev.get("ref") and ev.get("url"):
            who = who.replace(html.escape(ev["ref"]), _a(ev["url"], ev["ref"]), 1)
        body = (f'<span class="when">{_day(e["at"])}</span><span class="what">{html.escape(parts["what"])}</span>'
                f'{whose} {who}')
        if parts["title"]:
            body += f", titled &ldquo;{esc(parts['title'])}&rdquo;"
        if parts["tail"]:
            body += f" <span class=\"meta\">&rarr; {html.escape(parts['tail'])}</span>"
        if e["rule"]:
            body += (f' <span class="meta">[{html.escape(e["evidence_tier"] or "unknown")} &middot; '
                     f'{html.escape(e["rule"])}]</span>')
        if parts["said"]:
            body += f'<div class="said">what was said: &ldquo;{esc(parts["said"])}&rdquo;</div>'
        for b in e.get("superseded_by", []) or []:
            body += (f'<div class="chain">&#9492; superseded by {html.escape(labels.get(b["node_id"], "decision"))} '
                     f'{_a(b.get("url"), render.one_line(b["title"]))}</div>')
        if e["event"] == "superseded" and not e.get("superseded_by"):
            body += '<div class="chain">&#9492; superseded by an artifact in no Decision&#39;s thread</div>'
        items.append(f'<li class="{cls}">{body}</li>')
    if items:
        out.append('<ol class="tl">' + "".join(items) + "</ol>")
    elif not data["refusal"]:
        out.append("<p>No event in this window.</p>")
    if data["chains"]:
        out.append("<h3>Supersession chains</h3><ul>")
        for c in data["chains"]:
            out.append("<li>" + " &rarr; superseded by ".join(
                f"{html.escape(labels.get(n['node_id'], 'decision'))} {_a(n.get('url'), render.one_line(n['title']))}"
                for n in c["decisions"]) + "</li>")
        out.append("</ul>")
    out.append('<h3>What this can&#39;t show</h3><ul class="caveat">'
               + "".join(f"<li>{html.escape(g['detail'])}</li>" for g in data["gaps"]) + "</ul>")
    out.append('<p class="caveat">' + " ".join(html.escape(c) for c in data["caveats"]) + "</p>")
    return "\n".join(out) + "\n"


def render_html(data: dict[str, Any], repo: str | None) -> str:
    """A self-contained page: inline style, no script, nothing fetched."""
    title = "Decision timeline: " + render.one_line(repo or "repository") + (
        "" if data["path"] is None else " — " + render.one_line(data["path"]))
    return (f"<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>{html.escape(title)}</title><style>{_PAGE_CSS}</style></head><body>\n"
            f"<h1>{html.escape(title)}</h1>\n<p class=\"meta\">{html.escape(_heading(data))}</p>\n"
            f"{section_html(data)}</body></html>\n")


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    from . import db, retrieval

    p = argparse.ArgumentParser(prog="dg timeline", description=__doc__.splitlines()[0])
    p.add_argument("--repo", help="owner/name, when more than one repository is ingested")
    p.add_argument("--path", help="a file or directory: its Decisions, file events and gaps")
    p.add_argument("--since", help="show events from this date or instant on (YYYY-MM-DD)")
    p.add_argument("--until", help="show events up to this date or instant (YYYY-MM-DD, inclusive)")
    p.add_argument("--format", choices=FORMATS, default="text")
    p.add_argument("--quotes", choices=contract.QUOTE_MODES, default="all",
                   help="json only: maintainers removes text by untrusted authors")
    p.add_argument("--depth", type=int, default=reasoning.DEFAULT_MAX_DEPTH, help=argparse.SUPPRESS)
    p.add_argument("--output", "-o", help="write to this file instead of standard output")
    args = p.parse_args(argv)

    def fail(msg: str, code: int = 2) -> int:
        if args.format == "json":
            print(contract.dumps(contract.error_document(msg)))
        else:
            print(f"dg timeline: {msg}", file=sys.stderr)
        return code

    try:
        since = parse_bound("--since", args.since, end_of_day=False)
        until = parse_bound("--until", args.until, end_of_day=True)
    except TimelineError as exc:
        return fail(str(exc))
    if args.depth < 1:
        return fail(f"--depth {args.depth} cannot reach anything. Use 1 or more.")
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return fail("DATABASE_URL is not set")
    conn = db.connect(dsn)
    try:
        repo = None
        if args.repo:
            repo = retrieval.resolve_repo(conn, args.repo)
            if repo is None:
                return fail(f"repo {render.one_line(args.repo)!r} has not been ingested")
        elif args.path is None:
            repo = coverage.single_repository(conn)
            if repo is None:
                n = conn.execute("SELECT count(*) AS n FROM node WHERE node_type = 'repository'").fetchone()["n"]
                return fail("the graph is empty: nothing has been ingested yet" if not n
                            else "more than one repository is ingested; pass --repo owner/name")
        try:
            data = collect(conn, repo_node_id=repo, path=args.path, since=since, until=until,
                           max_depth=args.depth)
        except (TimelineError, path_query.PathError) as exc:
            return fail(str(exc))
        name = None
        if data["repo_node_id"] is not None:
            row = conn.execute("SELECT external_id FROM node WHERE id = %s", (data["repo_node_id"],)).fetchone()
            name = row["external_id"] if row else None
        if args.format == "json":
            text = contract.dumps(document(conn, data, quotes=args.quotes, request={
                "command": "timeline", "repo": args.repo, "path": args.path, "since": args.since,
                "until": args.until, "max_depth": args.depth, "quotes": args.quotes})) + "\n"
        elif args.format == "md":
            text = render_md(data)
        elif args.format == "html":
            text = render_html(data, name)
        else:
            import io

            buf = io.StringIO()
            render_text(data, out=buf)
            text = buf.getvalue()
    finally:
        conn.close()
    if args.output:
        with open(args.output, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        print(f"wrote {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return exit_code(data)


if __name__ == "__main__":
    raise SystemExit(main())
