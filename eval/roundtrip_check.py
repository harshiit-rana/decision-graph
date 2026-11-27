"""Round-trip check (#132): every identifier form the tool prints, typed back in.

For every node of a type that a reader can type back into a query, take the form
`trace.ref(node_type, external_id)` prints, give it to `retrieval.find_candidates` (what `dg
query` resolves a start with), and check that the FIRST candidate is the same node, with the same
type. On flask this kind of check found four bugs (#96, #98, #102, #114).

Types `trace.ref` prints but no query resolves are listed with their count and not scored: a
Decision prints as "decision" (its key names a cluster, issue #19), and people, comments,
files, releases and CODEOWNERS scopes aren't query starts. Release names are also tried, as a
title, since a release is a node a Why answer can name.

    DATABASE_URL=... python eval/roundtrip_check.py [--repo owner/name] [--json OUT]

Read-only. Prints "k of n identifier forms resolve to the same node", per type, with every
failure listed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, defaultdict

from decision_graph import db, retrieval, trace

SCORED = ("issue", "pull_request", "commit", "release")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--repo", help="owner/name (default: every repository in the database)")
    p.add_argument("--json", help="write the full result here")
    args = p.parse_args(argv)
    conn = db.connect(os.environ["DATABASE_URL"])
    repo_id = retrieval.resolve_repo(conn, args.repo) if args.repo else None
    if args.repo and repo_id is None:
        print(f"repo {args.repo!r} has not been ingested", file=sys.stderr)
        return 2

    rows = conn.execute(
        "SELECT id, node_type::text AS t, external_id, title, repo_node_id FROM node "
        "WHERE (%(r)s::bigint IS NULL OR repo_node_id = %(r)s::bigint OR node_type = 'person') "
        "ORDER BY node_type, id", {"r": repo_id}).fetchall()
    unscored = Counter(r["t"] for r in rows if r["t"] not in SCORED)
    results: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r["t"] not in SCORED:
            continue
        form = r["title"] if r["t"] == "release" else trace.ref(r["t"], r["external_id"])
        found = retrieval.find_candidates(conn, form, repo_node_id=r["repo_node_id"], limit=5)
        top = found[0] if found else None
        ok = top is not None and top.node_id == r["id"] and top.node_type == r["t"]
        results[r["t"]].append({"node_id": r["id"], "form": form, "ok": ok,
                                "got": None if top is None else
                                {"node_id": top.node_id, "type": top.node_type, "match": top.match}})

    k = sum(x["ok"] for v in results.values() for x in v)
    n = sum(len(v) for v in results.values())
    print(f"{k} of {n} identifier forms resolve to the same node")
    for t in SCORED:
        v = results.get(t, [])
        print(f"  {t:13} {sum(x['ok'] for x in v)} of {len(v)}")
    for t in SCORED:
        for x in results.get(t, []):
            if not x["ok"]:
                print(f"  FAIL {t} node {x['node_id']} form {x['form']!r} -> {x['got']}")
    print("not scored (not a query start): " + ", ".join(f"{t} {c}" for t, c in sorted(unscored.items())))
    if args.json:
        with open(args.json, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"resolved": k, "total": n, "by_type": results, "not_scored": unscored},
                      fh, indent=1, default=str)
            fh.write("\n")
    return 0 if k == n else 1


if __name__ == "__main__":
    raise SystemExit(main())
