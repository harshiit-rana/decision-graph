"""A landed Decision's lifecycle: append-only state events from explicit signals (issue #205).

ADR 0003 (accepted 2026-12-12): each Decision carries a list of state events, each with who, when,
the rule that fired and the evidence. Only explicit signals set a state. A state with no evidence
is shown as "not evidenced", never guessed. They are states of a Decision that LANDED, so
"Decision => landed" stays true: Reversed and Superseded Decisions are still Decisions, still
walkable.

The rules, each named in every output (RULES holds the sentences):

* proposed     `first_opened_in_thread`: the earliest issue or pull request opened in the
               Decision's thread; who is its author.
* accepted     `approving_review_with_standing`: the first APPROVED review on the thread's pull
               requests by a reviewer with standing by trace.CLOSER_RULE.
* implemented  `landing_merge` / `landing_commit`: the earliest landing of its implementing work;
               `revert_of_revert`: a landed commit reverting the commit that reversed it.
* superseded   `explicit_supersedes_edge`: an explicit, current `supersedes`/`superseded_by` edge
               (not one made from a revert: that is Reversed); `superseding_phrase`: another
               Decision that landed later, whose thread says "supersedes #N" or "replaces #N"
               naming this Decision's thread.
* reversed     `revert_trailer`: a commit on the default branch whose message says
               `This reverts commit <full sha>.` naming one of this Decision's own commits.
* deprecated   no rule can fire on this graph: it holds no label events, diffs or CHANGELOG text.

Refused rather than guessed: an event needs an actor login, a time and an evidence node. Where the
earliest artifact has no recorded author, Proposed is not recorded; the next-earliest is not used,
because that would misdate it.

What this never says: that a Decision was wrong, abandoned, or no longer applies, beyond the state
an explicit signal names.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable

from . import refs, reverts, trace
from .refs import prose, revert_targets  # noqa: F401 - moved to refs for #156; names kept here

STATES = ("proposed", "accepted", "implemented", "superseded", "deprecated", "reversed")
LABELS = {s: s.capitalize() for s in STATES}
# A later-stage state is the current one even if an earlier-stage signal is dated after it (an
# approving review submitted after the merge does not make a merged Decision "Accepted" again).
_EARLY = ("proposed", "accepted")

REVERT_EXTRACTOR = reverts.EXTRACTOR  # #156's revert edges: Reversed, not Superseded

RULES = {
    "first_opened_in_thread": "the earliest issue or pull request opened in the Decision's thread; "
                              "who is its author, standing is its author_association",
    "approving_review_with_standing": "the first APPROVED GitHub review on a pull request in the "
                                      "Decision's thread by a reviewer whose standing is "
                                      "member_or_above by the closer rule (" + trace.CLOSER_RULE + ")",
    "landing_merge": "the earliest landing of the Decision's implementing work: a pull request's "
                     "merge, by the login GitHub records as having closed the merged pull request",
    "landing_commit": "the earliest landing of the Decision's implementing work: a commit, by its "
                      "recorded author",
    "revert_of_revert": "a commit on the default branch whose message says it reverts the commit "
                        "that reversed this Decision",
    "explicit_supersedes_edge": "an explicit, current supersedes/superseded_by edge naming this "
                                "Decision, its thread or its commits; who is the superseding "
                                "artifact's author",
    "superseding_phrase": "another Decision that landed later, one of whose thread's issues or pull "
                          "requests says \"supersedes #N\" or \"replaces #N\" naming this "
                          "Decision's thread; when is that Decision's landing, who wrote the phrase",
    "revert_trailer": "a commit on the default branch whose message says \"This reverts commit "
                      "<full sha>.\" naming one of this Decision's own commits; who is its author",
}

NOT_EVIDENCED = {
    "proposed": "No issue or pull request in the Decision's thread has both an opening time and a "
                "recorded author.",
    "accepted": "No APPROVED review on the thread's pull requests is by a reviewer with standing by "
                "the closer rule. Accepted labels are not read: the graph does not record who "
                "applied a label.",
    "implemented": "The earliest landing of the implementing work has no recorded actor.",
    "superseded": "No explicit supersedes edge, and no later Decision's thread says \"supersedes "
                  "#N\" or \"replaces #N\" about this one.",
    "deprecated": "Not checked: the only evidence this state accepts (a deprecation label and who "
                  "applied it, a DeprecationWarning added in a diff, a CHANGELOG line) is not in "
                  "the graph.",
    "reversed": "No commit on the default branch says \"This reverts commit <sha>.\" about one of "
                "this Decision's commits.",
}
REVERTS_NOT_CHECKED = ("Not checked: TraceMind had no readable clone when the pass ran, so whether a "
                       "revert landed on the default branch couldn't be told. {detail}")

CAVEAT = ("Explicit signals only, each with its rule. A state shown as not evidenced was not "
          "found in the record; it is not a statement that it did not happen.")

_PHRASE_RE = re.compile(r"\b(supersedes|replaces)\s+#(\d+)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Event:
    state: str
    at: datetime
    actor_login: str
    actor_standing: str | None
    rule: str
    evidence_node_id: int
    evidence_quote: str | None = None

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.state, self.rule, self.evidence_node_id)


def superseding_phrases(body: str | None) -> list[tuple[int, str]]:
    """(number, the matched phrase) for each "supersedes #N" / "replaces #N" in visible prose."""
    return [(int(m.group(2)), m.group(0)) for m in _PHRASE_RE.finditer(prose(body))]


# ---------------------------------------------------------------------------
# Deriving events
# ---------------------------------------------------------------------------

_CUR = "{a}.valid_to IS NULL AND {a}.retracted_at IS NULL"

_THREAD_SQL = f"""
SELECT a.id, a.node_type::text AS node_type, a.external_id, a.source_created_at,
       a.raw->>'author_association' AS association, COALESCE(i.body, p.body) AS body
  FROM node a
  LEFT JOIN issue i ON i.node_id = a.id
  LEFT JOIN pull_request p ON p.node_id = a.id
 WHERE a.node_type IN ('issue', 'pull_request')
   AND (a.id IN (SELECT e.dst_node_id FROM edge e
                  WHERE e.src_node_id = %(d)s AND e.edge_type IN ('motivated_by', 'implemented_by')
                    AND {_CUR.format(a='e')})
        OR (a.thread_key IS NOT NULL
            AND (a.thread_key, a.repo_node_id) = (SELECT n.thread_key, n.repo_node_id
                                                    FROM node n WHERE n.id = %(d)s)))
"""

_AUTHOR_SQL = f"""
SELECT DISTINCT ON (e.dst_node_id) e.dst_node_id AS id, p.external_id AS login
  FROM edge e JOIN node p ON p.id = e.src_node_id AND p.node_type = 'person'
 WHERE e.dst_node_id = ANY(%(ids)s) AND e.edge_type = 'created' AND {_CUR.format(a='e')}
 ORDER BY e.dst_node_id, e.observed_at NULLS LAST, e.id
"""

_APPROVALS_SQL = f"""
SELECT e.dst_node_id AS pr, p.external_id AS login, e.observed_at AS at, e.source_ref
  FROM edge e JOIN node p ON p.id = e.src_node_id AND p.node_type = 'person'
 WHERE e.dst_node_id = ANY(%(prs)s) AND e.edge_type = 'reviewed' AND {_CUR.format(a='e')}
   AND e.source_ref LIKE 'review:%%:APPROVED' AND e.observed_at IS NOT NULL
 ORDER BY e.observed_at, e.id
"""

_LANDINGS_SQL = f"""
SELECT n.id, n.node_type::text AS node_type, p.merged_at, p.closed_by, c.committed_at
  FROM edge e JOIN node n ON n.id = e.dst_node_id
  LEFT JOIN pull_request p ON p.node_id = n.id
  LEFT JOIN commit c ON c.node_id = n.id
 WHERE e.src_node_id = %(d)s AND e.edge_type = 'implemented_by' AND {_CUR.format(a='e')}
   AND COALESCE(p.merged_at, c.committed_at) IS NOT NULL
 ORDER BY COALESCE(p.merged_at, c.committed_at), n.id
"""

_EDGE_SUPERSEDES_SQL = f"""
SELECT e.id, e.observed_at AS at,
       CASE WHEN e.edge_type = 'supersedes' THEN e.src_node_id ELSE e.dst_node_id END AS by_node,
       CASE WHEN e.edge_type = 'supersedes' THEN e.dst_node_id ELSE e.src_node_id END AS target
  FROM edge e
 WHERE e.edge_type IN ('supersedes', 'superseded_by') AND e.tag = 'explicit'
   AND {_CUR.format(a='e')} AND NOT (e.extractor = ANY(%(revert)s)) AND e.observed_at IS NOT NULL
   AND (CASE WHEN e.edge_type = 'supersedes' THEN e.dst_node_id ELSE e.src_node_id END) = ANY(%(targets)s)
 ORDER BY e.observed_at, e.id
"""

# #156's edges are the one source: reverts.refresh writes them from the trailer (default branch
# only), and this reads them back, so a Why answer's "was reverted by" and Reversed can't disagree.
_REVERTS_SQL = f"""
SELECT s.node_id, s.sha, s.committed_at, t.sha AS target
  FROM edge e
  JOIN commit s ON s.node_id = e.src_node_id
  JOIN commit t ON t.node_id = e.dst_node_id
  JOIN node n ON n.id = s.node_id
 WHERE e.edge_type = 'supersedes' AND e.extractor = %(extractor)s AND {_CUR.format(a='e')}
   AND n.repo_node_id IS NOT DISTINCT FROM %(repo)s AND s.committed_at IS NOT NULL
 ORDER BY s.committed_at, s.node_id, t.sha
"""


def _revert_edges(conn, repo: int | None) -> list[dict]:
    return [dict(r) for r in conn.execute(
        _REVERTS_SQL, {"repo": repo, "extractor": REVERT_EXTRACTOR}).fetchall()]


@dataclass
class _Decision:
    node_id: int
    repo: int | None
    thread: list[dict]
    own: dict[str, int]            # sha -> commit node id
    landed_at: datetime | None


def _own_commits(conn, decision_id: int) -> tuple[dict[str, int], datetime | None]:
    from . import drift  # the same three routes #158 counts as "its own commits"

    row = conn.execute(drift._OWN_SQL, {"d": decision_id}).fetchone()
    ids = [i for i in (row["own"] or []) if i is not None]
    shas = {r["sha"]: r["node_id"] for r in conn.execute(
        "SELECT node_id, sha FROM commit WHERE node_id = ANY(%s)", (ids,)).fetchall()} if ids else {}
    return shas, row["landed_at"]


def _authors(conn, ids: Iterable[int]) -> dict[int, str]:
    ids = sorted(set(ids))
    if not ids:
        return {}
    return {r["id"]: r["login"] for r in conn.execute(_AUTHOR_SQL, {"ids": ids}).fetchall()}


def _read(conn, decision_id: int) -> _Decision:
    repo = conn.execute("SELECT repo_node_id FROM node WHERE id = %s", (decision_id,)).fetchone()
    thread = [dict(r) for r in conn.execute(_THREAD_SQL, {"d": decision_id}).fetchall()]
    own, landed = _own_commits(conn, decision_id)
    return _Decision(decision_id, repo["repo_node_id"] if repo else None, thread, own, landed)


def _proposed(conn, d: _Decision) -> list[Event]:
    dated = sorted((a for a in d.thread if a["source_created_at"] is not None),
                   key=lambda a: (a["source_created_at"], a["id"]))
    if not dated:
        return []
    first = dated[0]
    login = _authors(conn, [first["id"]]).get(first["id"])
    if not login:
        return []  # refused: the earliest has no recorded author; the next would misdate it
    return [Event("proposed", first["source_created_at"], login, first["association"],
                  "first_opened_in_thread", first["id"])]


def _accepted(conn, d: _Decision) -> list[Event]:
    prs = [a["id"] for a in d.thread if a["node_type"] == "pull_request"]
    if not prs:
        return []
    for r in conn.execute(_APPROVALS_SQL, {"prs": prs}).fetchall():
        if trace.closer_standing(conn, r["login"], d.repo) == trace.MEMBER_OR_ABOVE:
            return [Event("accepted", r["at"], r["login"], trace.MEMBER_OR_ABOVE,
                          "approving_review_with_standing", r["pr"])]
    return []


def _implemented(conn, d: _Decision) -> list[Event]:
    rows = conn.execute(_LANDINGS_SQL, {"d": d.node_id}).fetchall()
    if not rows:
        return []
    first = rows[0]
    if first["node_type"] == "pull_request":
        if not first["closed_by"]:
            return []
        return [Event("implemented", first["merged_at"], first["closed_by"],
                      trace.closer_standing(conn, first["closed_by"], d.repo), "landing_merge",
                      first["id"])]
    login = _authors(conn, [first["id"]]).get(first["id"])
    if not login:
        return []
    return [Event("implemented", first["committed_at"], login, None, "landing_commit", first["id"])]


def _superseded_by_edge(conn, d: _Decision) -> list[Event]:
    targets = sorted({d.node_id, *(a["id"] for a in d.thread), *d.own.values()})
    rows = conn.execute(_EDGE_SUPERSEDES_SQL, {"targets": targets,
                                               "revert": list(reverts.EXTRACTORS)}).fetchall()
    own_side = set(targets)
    rows = [r for r in rows if r["by_node"] not in own_side]
    authors = _authors(conn, (r["by_node"] for r in rows))
    out = []
    for r in rows:
        login = authors.get(r["by_node"])
        if login:
            out.append(Event("superseded", r["at"], login, None, "explicit_supersedes_edge", r["by_node"]))
    return out


def _superseded_by_phrase(conn, d: _Decision, others: list[_Decision]) -> list[Event]:
    if d.landed_at is None:
        return []
    mine = {int(a["external_id"]) for a in d.thread if str(a["external_id"]).isdigit()}
    mine_ids = {a["id"] for a in d.thread}
    out = []
    for o in others:
        if o.node_id == d.node_id or o.repo != d.repo or o.landed_at is None or o.landed_at <= d.landed_at:
            continue
        for a in o.thread:
            if a["id"] in mine_ids:
                continue  # one artifact in both threads says nothing about one replacing the other
            hits = [(n, said) for n, said in superseding_phrases(a["body"]) if n in mine]
            if not hits:
                continue
            login = _authors(conn, [a["id"]]).get(a["id"])
            if login:
                out.append(Event("superseded", o.landed_at, login, a["association"],
                                 "superseding_phrase", a["id"], hits[0][1]))
    return out


def _reversals(conn, d: _Decision, edges: list[dict], mainline: set[str]) -> list[Event]:
    """Reversed by `This reverts commit <sha>.`, and re-implemented by a revert of that revert.

    Read from #156's `commit_message_revert` edges (one per trailer sentence naming a commit in
    the graph); the quoted sentence is the trailer as git writes it for that target.
    """
    landed = [r for r in edges if r["sha"] in mainline]
    by_target: dict[str, list[tuple[dict, str]]] = {}
    for r in landed:
        by_target.setdefault(r["target"], []).append((r, f"This reverts commit {r['target']}."))
    out: list[Event] = []
    seen: set[str] = set(d.own)
    frontier = [(sha, "reversed") for sha in d.own]
    while frontier:
        sha, state = frontier.pop(0)
        for r, said in by_target.get(sha, []):
            if r["sha"] in seen:
                continue
            seen.add(r["sha"])
            login = _authors(conn, [r["node_id"]]).get(r["node_id"])
            if login:
                out.append(Event(state, r["committed_at"], login, None,
                                 "revert_trailer" if state == "reversed" else "revert_of_revert",
                                 r["node_id"], said))
            # Its own revert flips the state back, whoever wrote this one.
            frontier.append((r["sha"], "implemented" if state == "reversed" else "reversed"))
    return out


def derive(conn, decision_id: int, *, mainline: set[str] | None,
           others: list[_Decision] | None = None, revert_edges: list[dict] | None = None) -> list[Event]:
    """Every event the record supports for one Decision. Deterministic for a given graph."""
    d = _read(conn, decision_id)
    events = _proposed(conn, d) + _accepted(conn, d) + _implemented(conn, d)
    events += _superseded_by_edge(conn, d)
    events += _superseded_by_phrase(conn, d, others if others is not None else [])
    if mainline is not None:
        if revert_edges is None:
            revert_edges = _revert_edges(conn, d.repo)
        events += _reversals(conn, d, revert_edges, mainline)
    return sorted(events, key=lambda e: (e.at, STATES.index(e.state), e.rule, e.evidence_node_id))


def refresh(conn, repo_node_id: int | None = None, *, mainline=None) -> dict[str, int]:
    """Re-derive every Decision's events and reconcile the table: add what is new, retract what the
    record no longer supports. Never deletes, never rewrites. Caller commits.

    `mainline` overrides the clone read (tests); by default it is drift.mainline for the repository.
    """
    from . import drift

    if conn.execute("SELECT to_regclass('public.decision_state_event') IS NULL AS m").fetchone()["m"]:
        return {"decisions": 0, "added": 0, "retracted": 0, "reverts_checked": 0}
    where = "" if repo_node_id is None else "WHERE n.repo_node_id = %(repo)s"
    ids = [r["node_id"] for r in conn.execute(
        f"SELECT d.node_id FROM decision d JOIN node n ON n.id = d.node_id {where} ORDER BY d.node_id",
        {"repo": repo_node_id}).fetchall()]
    read = {i: _read(conn, i) for i in ids}
    others = list(read.values())
    lines: dict[int | None, tuple[set[str] | None, dict[str, Any]]] = {}
    edges: dict[int | None, list[dict]] = {}
    stats = {"decisions": len(ids), "added": 0, "retracted": 0, "reverts_checked": 0,
             "revert_edges": 0}
    # #156: the revert edges first, against the same default branch, then read back. For the
    # named repository even when it has no Decision yet: Why answers read the edges too.
    repos = {d.repo for d in others} | ({repo_node_id} if repo_node_id is not None else set())
    for repo in sorted(repos, key=lambda r: (r is None, r or 0)):
        lines[repo] = (mainline, {}) if mainline is not None else drift.mainline(conn, repo)
        stats["revert_edges"] += reverts.refresh(conn, repo, mainline=lines[repo][0])["edges"]
        edges[repo] = _revert_edges(conn, repo)
    for i in ids:
        repo = read[i].repo
        shas, info = lines[repo]
        events = derive(conn, i, mainline=shas, others=others, revert_edges=edges[repo])
        done = _reconcile(conn, i, events)
        stats["added"] += done["added"]
        stats["retracted"] += done["retracted"]
        stats["reverts_checked"] += shas is not None
        conn.execute(
            "INSERT INTO decision_lifecycle_check (decision_node_id, checked_at, reverts_checked, "
            "reverts_detail) VALUES (%s, now(), %s, %s) ON CONFLICT (decision_node_id) DO UPDATE SET "
            "checked_at = now(), reverts_checked = EXCLUDED.reverts_checked, "
            "reverts_detail = EXCLUDED.reverts_detail",
            (i, shas is not None, None if shas is not None else info.get("detail")))
    return stats


def _reconcile(conn, decision_id: int, events: list[Event]) -> dict[str, int]:
    current = {(r["state"], r["rule"], r["evidence_node_id"]): r for r in conn.execute(
        "SELECT id, state, rule, evidence_node_id, at, actor_login, actor_standing, evidence_quote "
        "FROM decision_state_event WHERE decision_node_id = %s AND retracted_at IS NULL",
        (decision_id,)).fetchall()}
    wanted = {e.key: e for e in events}
    retracted = 0
    for key, row in current.items():
        e = wanted.get(key)
        same = e is not None and (row["at"], row["actor_login"], row["actor_standing"],
                                  row["evidence_quote"]) == (e.at, e.actor_login, e.actor_standing,
                                                             e.evidence_quote)
        if not same:
            conn.execute(
                "UPDATE decision_state_event SET retracted_at = clock_timestamp(), retraction_reason = %s "
                "WHERE id = %s",
                ("the record no longer supports this event as recorded" if e is None else
                 "re-derived with different who, when or text; the new row replaces it", row["id"]))
            retracted += 1
    added = 0
    for key, e in wanted.items():
        row = current.get(key)
        if row is not None and (row["at"], row["actor_login"], row["actor_standing"],
                                row["evidence_quote"]) == (e.at, e.actor_login, e.actor_standing,
                                                           e.evidence_quote):
            continue
        conn.execute(
            "INSERT INTO decision_state_event (decision_node_id, state, at, actor_login, "
            "actor_standing, rule, evidence_node_id, evidence_quote) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (decision_id, e.state, e.at, e.actor_login, e.actor_standing, e.rule,
             e.evidence_node_id, e.evidence_quote))
        added += 1
    return {"added": added, "retracted": retracted}


# ---------------------------------------------------------------------------
# Reading events (JSON `decision.lifecycle`, text, report, ADR export)
# ---------------------------------------------------------------------------

_EVENTS_SQL = """
SELECT e.decision_node_id, e.state, e.at, e.actor_login, e.actor_standing, e.rule,
       e.evidence_node_id, e.evidence_quote, n.node_type::text AS node_type, n.external_id, n.url
  FROM decision_state_event e JOIN node n ON n.id = e.evidence_node_id
 WHERE e.decision_node_id = ANY(%(ids)s)
   AND (%(as_of)s::timestamptz IS NULL OR e.at <= %(as_of)s::timestamptz)
   AND {recorded}
 ORDER BY e.decision_node_id, e.at, e.id
"""
# ADR 0009's two clocks: by default a retracted row is hidden at every time; --as-recorded asks
# what the table held then, including a row retracted since.
_CURRENT_ROWS = "e.retracted_at IS NULL"
_RECORDED_ROWS = ("e.recorded_at <= %(recorded)s::timestamptz AND "
                  "(e.retracted_at IS NULL OR e.retracted_at > %(recorded)s::timestamptz)")


def _iso(at) -> str | None:
    return at.isoformat() if at is not None else None


def current_of(events: list[dict]) -> dict | None:
    """The latest event, except that Proposed/Accepted never displace a later-stage state."""
    if not events:
        return None
    late = [e for e in events if e["state"] not in _EARLY]
    pool = late or events
    return max(pool, key=lambda e: (e["at"] or "", STATES.index(e["state"])))


def for_decisions(conn, decision_ids, *, as_of=None, as_recorded=None) -> dict[int, dict[str, Any]]:
    ids = sorted({int(i) for i in decision_ids})
    if not ids:
        return {}
    if conn.execute("SELECT to_regclass('public.decision_state_event') IS NULL AS m").fetchone()["m"]:
        return {d: {"computed": False, "reason": "not_migrated",
                    "detail": "This database has no lifecycle table (migration 0026, #205)."} for d in ids}
    checks = {r["decision_node_id"]: r for r in conn.execute(
        "SELECT decision_node_id, checked_at, reverts_checked, reverts_detail "
        "FROM decision_lifecycle_check WHERE decision_node_id = ANY(%s)", (ids,)).fetchall()}
    sql = _EVENTS_SQL.format(recorded=_CURRENT_ROWS if as_recorded is None else _RECORDED_ROWS)
    rows: dict[int, list[dict]] = {}
    for r in conn.execute(sql, {"ids": ids, "as_of": as_of, "recorded": as_recorded}).fetchall():
        rows.setdefault(r["decision_node_id"], []).append(dict(r))
    out: dict[int, dict[str, Any]] = {}
    for d in ids:
        check = checks.get(d)
        if check is None:
            out[d] = {"computed": False, "reason": "not_run",
                      "detail": "The lifecycle pass has not run for this Decision; `dg ingest` runs "
                                "it after synthesis."}
            continue
        events = [event_doc(r) for r in rows.get(d, [])]
        have = {e["state"] for e in events}
        missing = []
        for s in STATES:
            if s in have:
                continue
            detail = NOT_EVIDENCED[s]
            if s == "reversed" and not check["reverts_checked"]:
                detail = REVERTS_NOT_CHECKED.format(detail=check["reverts_detail"] or "").strip()
            missing.append({"state": s, "detail": detail})
        out[d] = {"computed": True, "as_of": _iso(as_of), "current": current_of(events),
                  "events": events, "not_evidenced": missing, "caveat": CAVEAT}
    return out


def event_doc(r: dict) -> dict[str, Any]:
    evidence: dict[str, Any] = {"node_id": r["evidence_node_id"],
                                "ref": trace.ref(r["node_type"], r["external_id"]), "url": r["url"]}
    if r["evidence_quote"] is not None:
        evidence["excerpt"] = r["evidence_quote"]  # repository text: labelled like any other
    return {"state": r["state"], "at": _iso(r["at"]), "login": r["actor_login"],
            "standing": r["actor_standing"], "rule": r["rule"], "detail": RULES.get(r["rule"]),
            "evidence": evidence}


def event_line(e: dict) -> str:
    """One event as fixed text. The quoted trailer or phrase is the only repository text."""
    day = (e["at"] or "")[:10] or "an unrecorded date"
    who = e["login"] + (f" ({e['standing']})" if e["standing"] else "")
    ev = e["evidence"]["ref"]
    said = f' "{e["evidence"]["excerpt"]}"' if e["evidence"].get("excerpt") else ""
    how = {
        "first_opened_in_thread": f"{ev} opened by {who}",
        "approving_review_with_standing": f"approving review on {ev} by {who}",
        "landing_merge": f"{ev} merged; closed by {who}",
        "landing_commit": f"{ev} committed by {who}",
        "revert_of_revert": f"{ev}{said} by {who}",
        "revert_trailer": f"{ev}{said} by {who}",
        "explicit_supersedes_edge": f"{ev} supersedes it (explicit edge), by {who}",
        "superseding_phrase": f"{ev}{said} by {who}, in a Decision that landed later",
    }.get(e["rule"], f"{ev} by {who}")
    return f"{LABELS[e['state']]:<12} {day}  {how}  [{e['rule']}]"


def current_line(doc: dict | None) -> str | None:
    """The Decision's state on one line: what a Why answer says first."""
    if not doc:
        return None
    if not doc["computed"]:
        return f"state not computed: {doc['detail']}"
    cur = doc["current"]
    when = f" as of {doc['as_of'][:10]}" if doc.get("as_of") else ""
    if cur is None:
        return f"state{when}: no state evidenced"
    return f"state{when}: {LABELS[cur['state']]} since {(cur['at'] or '')[:10]} [{cur['rule']}]"


def text_lines(doc: dict | None) -> list[str]:
    if not doc or not doc["computed"]:
        return []
    lines = [event_line(e) for e in doc["events"]]
    lines += [f"{LABELS[m['state']]:<12} not evidenced" for m in doc["not_evidenced"]]
    return lines


def main(argv: list[str] | None = None) -> int:
    """`python -m decision_graph.lifecycle [--repo owner/name]`: run the pass on an existing graph."""
    import argparse
    import os

    from . import db, retrieval

    parser = argparse.ArgumentParser(prog="dg-lifecycle", description=__doc__.splitlines()[0])
    parser.add_argument("--repo", help="owner/name; default every repository")
    args = parser.parse_args(argv)
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        print("error: DATABASE_URL is not set")
        return 2
    conn = db.connect(dsn)
    repo = None
    if args.repo:
        repo = retrieval.resolve_repo(conn, args.repo)
        if repo is None:
            print(f"error: repo {args.repo!r} has not been ingested")
            return 2
    stats = refresh(conn, repo)
    conn.commit()
    print(f"lifecycle: {stats['decisions']} Decisions, {stats['added']} events added, "
          f"{stats['retracted']} retracted, reverts checked for {stats['reverts_checked']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
