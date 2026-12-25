"""`dg export adr`: write one Decision as a MADR 4.0.0 file (issue #188).

A template over facts the graph already holds: the motivating issue, the work it is credited
to, who reviewed that work, the release that shipped it. Every statement links to the record
it came from. Where MADR asks for something the repository never recorded (the options that
were weighed, why this one won, the consequences, who decided), the section says "not
evidenced in the repository" instead of being blank or filled in. That's the refusal discipline,
in a format teams already keep.

One-way. The file says so: editing it changes nothing in the graph, and exporting again
overwrites nothing unless `--output` names the same path.

Repository text (titles, the issue excerpt) is escaped for Markdown and HTML, kept to one
line, and never put in the YAML front matter, which holds only system values.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime

from . import render, trace

NOT_EVIDENCED = "Not evidenced in the repository."
MADR_VERSION = "4.0.0"

# A Decision is addressed by the artifacts it's built from, as the menu's browse list does:
# its own external_id is a cluster key (issue #19) and means nothing to a reader.
_REF = re.compile(r"^\s*(?:(issue|pr|pull|pull request|pull_request)\s*)?#?(\d+)\s*$", re.I)

_FIND_SQL = """
SELECT DISTINCT d.node_id
  FROM decision d
  JOIN node dn ON dn.id = d.node_id
  JOIN edge e  ON e.src_node_id = d.node_id
              AND e.valid_to IS NULL AND e.retracted_at IS NULL
  JOIN node a  ON a.id = e.dst_node_id
 WHERE a.external_id = %(number)s
   AND ((e.edge_type = 'motivated_by'   AND a.node_type = 'issue'        AND %(issue)s)
     OR (e.edge_type = 'implemented_by' AND a.node_type = 'pull_request' AND %(pr)s))
   AND (%(repo)s::bigint IS NULL OR dn.repo_node_id = %(repo)s::bigint)
 ORDER BY d.node_id
"""

_LINKED_SQL = """
SELECT e.edge_type::text AS edge_type, a.id, a.node_type::text AS node_type, a.external_id,
       a.title, a.url, a.source_created_at, i.body AS issue_body, p.merged_at,
       (SELECT person.title FROM edge c JOIN node person ON person.id = c.src_node_id
         WHERE c.dst_node_id = a.id AND c.edge_type = 'created' AND person.node_type = 'person'
           AND c.valid_to IS NULL AND c.retracted_at IS NULL
         ORDER BY c.observed_at, person.title LIMIT 1) AS author
  FROM edge e
  JOIN node a ON a.id = e.dst_node_id
  LEFT JOIN issue i ON i.node_id = a.id
  LEFT JOIN pull_request p ON p.node_id = a.id
 WHERE e.src_node_id = %s
   AND e.edge_type IN ('motivated_by', 'implemented_by', 'deployed_by')
   AND e.valid_to IS NULL AND e.retracted_at IS NULL
 ORDER BY e.edge_type, a.source_created_at NULLS LAST, a.external_id
"""


class RefError(ValueError):
    """The reference names no Decision, or more than one."""


@dataclass
class Linked:
    node_type: str
    external_id: str
    title: str | None
    url: str | None
    at: datetime | None = None
    merged_at: datetime | None = None
    author: str | None = None
    body: str | None = None

    @property
    def ref(self) -> str:
        return trace.ref(self.node_type, self.external_id)


@dataclass
class DecisionFacts:
    node_id: int
    status: str
    decided_at: datetime | None
    title: str | None
    repo: str | None
    motivated_by: list[Linked] = field(default_factory=list)
    implemented_by: list[Linked] = field(default_factory=list)
    released_in: list[Linked] = field(default_factory=list)
    reviewers: list[str] = field(default_factory=list)
    lifecycle: dict | None = None  # #205: lifecycle.for_decisions' document; None = not read


def parse_ref(text: str) -> tuple[str, bool, bool]:
    """(number, look at issues, look at pull requests)."""
    m = _REF.match(text or "")
    if not m:
        raise RefError(f"{text!r} is not an issue or pull request number (try '#5895' or 'pr #5898')")
    kind = (m.group(1) or "").lower()
    if kind == "issue":
        return m.group(2), True, False
    if kind:
        return m.group(2), False, True
    return m.group(2), True, True


def find(conn, text: str, repo_node_id: int | None = None) -> list[int]:
    number, issue, pr = parse_ref(text)
    rows = conn.execute(_FIND_SQL, {"number": number, "issue": issue, "pr": pr,
                                    "repo": repo_node_id}).fetchall()
    return [r["node_id"] for r in rows]


def read_facts(conn, node_id: int) -> DecisionFacts:
    row = conn.execute(
        "SELECT d.status::text AS status, d.decided_at, n.title, r.external_id AS repo "
        "FROM decision d JOIN node n ON n.id = d.node_id "
        "LEFT JOIN node r ON r.id = n.repo_node_id WHERE d.node_id = %s", (node_id,)).fetchone()
    facts = DecisionFacts(node_id, row["status"], row["decided_at"], row["title"], row["repo"])
    for r in conn.execute(_LINKED_SQL, (node_id,)).fetchall():
        linked = Linked(r["node_type"], r["external_id"], r["title"], r["url"],
                        r["source_created_at"], r["merged_at"], r["author"], r["issue_body"])
        {"motivated_by": facts.motivated_by, "implemented_by": facts.implemented_by,
         "deployed_by": facts.released_in}[r["edge_type"]].append(linked)
    facts.reviewers = trace.decision_reviewers(conn, [node_id]).get(node_id, [])
    from . import lifecycle

    facts.lifecycle = lifecycle.for_decisions(conn, [node_id]).get(node_id)
    return facts


# MADR's status names for the lifecycle states that end "accepted" (#205). MADR has no word for a
# revert, so the state's own name is written; MADR allows other values ("...").
_MADR_STATUS = {"superseded": "superseded", "deprecated": "deprecated", "reversed": "reversed"}


def madr_status(f: DecisionFacts) -> str:
    doc = f.lifecycle
    cur = doc.get("current") if doc and doc.get("computed") else None
    return _MADR_STATUS.get(cur["state"], "accepted") if cur else "accepted"


def _lifecycle_bullets(doc: dict) -> list[str]:
    from . import lifecycle

    out = [f"* Lifecycle. {lifecycle.CAVEAT}"]
    for e in doc["events"]:
        ev = e["evidence"]
        said = f', "{md(ev["excerpt"])}"' if ev.get("excerpt") else ""
        who = md(e["login"]) + (f" ({md(e['standing'])})" if e["standing"] else "")
        out.append(f"  * {lifecycle.LABELS[e['state']]}, {(e['at'] or '')[:10] or 'an unrecorded date'}: "
                   f"{link(ev['ref'], ev['url'])}{said}, by {who}. Rule `{e['rule']}`.")
    for m in doc["not_evidenced"]:
        out.append(f"  * {lifecycle.LABELS[m['state']]}: not evidenced. {m['detail']}")
    return out


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------

# Inline markup only. Block markers (`-`, `+`, `1.`, `>` at a line start) can't take effect:
# repository text is one line and never starts one here. `>` and `<` become entities below.
_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#!|~])")
_SAFE_URL = re.compile(r"^https://[^\s<>()\[\]\"'`\\]+$")


def md(text: str | None) -> str:
    """Repository text as inert one-line Markdown: no markup, no HTML, no line breaks."""
    flat = render.one_line(text)
    flat = flat.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return _MD_SPECIAL.sub(r"\\\1", flat)


def link(label: str, url: str | None) -> str:
    """`label` is system text. A URL that isn't a plain https URL is left out, not escaped."""
    return f"[{label}]({url})" if url and _SAFE_URL.match(url) else label


def _day(at: datetime | None) -> str:
    return f"{at:%Y-%m-%d}" if at else "an unrecorded date"


def _implementer_line(im: Linked) -> str:
    if im.node_type == "pull_request":
        when = f"merged {_day(im.merged_at)}" if im.merged_at else "NOT MERGED"
    else:
        when = f"committed {_day(im.at)}"
    by = f", opened by {md(im.author)}" if im.author else ""
    return f"* {link(im.ref, im.url)}: \"{md(im.title)}\", {when}{by}."


def render_madr(f: DecisionFacts, *, exported_on: str) -> str:
    implementers = f.implemented_by
    chosen = implementers[0] if implementers else None
    title = (chosen.title if chosen and chosen.title else None) or f.title
    landed = [im.merged_at or im.at for im in implementers if (im.merged_at or im.at)]
    date = min(landed) if landed else f.decided_at

    out: list[str] = []
    p = out.append
    p("---")
    p(f"# Exported by TraceMind (dg export adr) from {f.repo or 'an unnamed repository'} on "
      f"{exported_on}, as MADR {MADR_VERSION}.")
    p("# One-way: editing this file changes nothing in the graph. Every statement links to the")
    p("# record it came from; \"not evidenced\" means the repository recorded nothing for it.")
    p(f"status: {madr_status(f)}")
    if date:
        p(f"date: {date:%Y-%m-%d}")
    p("---")
    p("")
    p(f"# {md(title) or 'Untitled decision'}")
    p("")
    p("## Context and Problem Statement")
    p("")
    if f.motivated_by:
        for issue in f.motivated_by:
            by = f" by {md(issue.author)}" if issue.author else ""
            p(f"{link(issue.ref, issue.url)}, \"{md(issue.title)}\", opened{by} on "
              f"{_day(issue.at)}, motivated this change.")
            excerpt = render.context_excerpt(issue.body) if issue.body else ""
            if excerpt:
                p("")
                p(f"> {md(excerpt[:400] + ('...' if len(excerpt) > 400 else ''))}")
            p("")
    else:
        p(NOT_EVIDENCED + " No motivating issue is recorded for this Decision.")
        p("")
    p("## Considered Options")
    p("")
    if chosen:
        p(f"* {md(chosen.title)} ({link(chosen.ref, chosen.url)})")
        p("")
    p("Any other option: " + NOT_EVIDENCED.lower().rstrip(".") + ". The graph records the work "
      "that landed, not the alternatives weighed against it. A pull request that was closed "
      "without merging is not shown here as a rejected option, because nothing records that it "
      "was one.")
    p("")
    p("## Decision Outcome")
    p("")
    if chosen:
        p(f"Chosen option: \"{md(chosen.title)}\", because: {NOT_EVIDENCED.lower()} The graph "
          "records that this work landed, not why it was chosen.")
    else:
        p(f"Chosen option: {NOT_EVIDENCED.lower()} No current implementer is recorded.")
    p("")
    for im in implementers:
        p(_implementer_line(im))
    if f.reviewers:
        p(f"* Reviewed by {', '.join(md(r) for r in f.reviewers)} (GitHub reviews on the "
          "implementing pull request).")
    else:
        p("* Reviews: none recorded on the implementing work.")
    for rel in f.released_in:
        p(f"* Released in {link(rel.ref, rel.url)}, \"{md(rel.title)}\", {_day(rel.at)}.")
    p("")
    p("### Consequences")
    p("")
    p(NOT_EVIDENCED)
    p("")
    p("## More Information")
    p("")
    how = ("`explicit`: itemised in a release note" if f.status == "explicit" else
           "`reconstructed`: rebuilt by the rubric from a motivating issue and merged work in "
           "one thread")
    p(f"* How this Decision came to exist in the graph: {how}.")
    if f.lifecycle and f.lifecycle.get("computed"):
        out.extend(_lifecycle_bullets(f.lifecycle))
    else:
        p("* Status `accepted` is the only MADR status the graph can support: it asserts a Decision "
          "only where work landed. Whether it was later deprecated or superseded is "
          + NOT_EVIDENCED.lower())
    p("* Decision makers, consulted, informed: " + NOT_EVIDENCED.lower() + " Opening, reviewing "
      "or merging a pull request is recorded; deciding is not.")
    p(f"* Source: TraceMind, Decision node {f.node_id}. Ask `dg query` about the issue or pull "
      "request above for the full evidence trail with tiers.")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    from datetime import date

    from . import db, retrieval

    p = argparse.ArgumentParser(prog="dg export adr", description=__doc__.split("\n\n")[0])
    p.add_argument("ref", help="the issue that motivated it or the pull request that implemented it, "
                                "e.g. '#5895' or 'pr #5898'")
    p.add_argument("--repo", help="owner/name, when more than one repo is ingested")
    p.add_argument("--output", "-o", help="write to this file instead of standard output")
    args = p.parse_args(argv)

    def fail(msg: str, code: int = 2) -> int:
        print(f"dg export adr: {msg}", file=sys.stderr)
        return code

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return fail("DATABASE_URL is not set")
    conn = db.connect(dsn)
    try:
        repo_node_id = None
        if args.repo:
            repo_node_id = retrieval.resolve_repo(conn, args.repo)
            if repo_node_id is None:
                return fail(f"repo {args.repo!r} has not been ingested")
        try:
            found = find(conn, args.ref, repo_node_id)
        except RefError as exc:
            return fail(str(exc))
        if not found:
            return fail(f"no Decision is motivated by or implemented by {render.one_line(args.ref)}. "
                        "That is a result, not a failure: the rubric asserts a Decision only where a "
                        "motivating issue and merged work share a thread. `dg query` explains why.", 1)
        if len(found) > 1:
            facts = [read_facts(conn, n) for n in found]
            lines = []
            for f in facts:
                im = ", ".join(i.ref for i in f.implemented_by) or "no implementer"
                lines.append(f"  Decision {f.node_id} ({f.repo}): implemented by {im}")
            return fail(f"{render.one_line(args.ref)} names {len(found)} Decisions; pass the pull "
                        "request (or --repo) to pick one:\n" + "\n".join(lines))
        text = render_madr(read_facts(conn, found[0]), exported_on=f"{date.today():%Y-%m-%d}")
    finally:
        conn.close()
    if args.output:
        with open(args.output, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        print(f"wrote {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
