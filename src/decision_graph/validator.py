"""The proposal validator: the only path from a proposal to an `inferred` edge (#199, ADR 0001).

The rules are not here. They are SQL in migration 0028, run by two SECURITY DEFINER functions
owned by the schema owner, so the role `dg` connects as (`dg_app` with the #172 roles) can run
them but cannot set `validated` or `promoted` itself, nor write an inferred edge. This module
calls them, prints what they did and counts the outcome for `dg status`. No model runs and
nothing is fetched: the same proposals and the same graph give the same result, and every
decision records the rule version (`decided_by = validator:<version>`).

    dg links validate   pending -> validated | rejected_by_validator (with a reason code);
                        re-checks what already passed and retracts what went stale or was
                        suppressed by a human rejection
    dg links promote    accepted (or validated, if graph_config.inferred_requires_human = 0)
                        -> an inferred edge, extractor 'proposal:<id>'

Reason codes, in the order checked: suppressed, not_decision, stale, quotes_verbatim, threshold,
no_explicit_path, agreement, cap. A proposal's evidence must quote both ends verbatim:

    {"spans": [{"node": <id>, "field": "body" | "title", "start": <int>, "end": <int>,
                "text": "<exact characters [start, end) of that field>"}, ...]}

A threshold counts only once it is measured: graph_config `validator_threshold:<generator>`,
whose note names its label set (`labels=...`) and a date. Until then nothing is validated.

Output holds ids, counts, generator names and reason codes, never repository text.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter

import psycopg

REASON_CODES = ("suppressed", "not_decision", "stale", "quotes_verbatim", "threshold",
                "no_explicit_path", "agreement", "cap")


def available(conn: psycopg.Connection) -> bool:
    return conn.execute(
        "SELECT to_regprocedure('public.validate_proposals()') IS NOT NULL AS t").fetchone()["t"]


def version(conn: psycopg.Connection) -> str:
    return conn.execute("SELECT proposal_validator_version() AS v").fetchone()["v"]


def validate(conn: psycopg.Connection) -> list[dict]:
    """Run the validator once. Rows of {proposal_id, outcome, reason}. The caller commits."""
    return conn.execute("SELECT proposal_id, outcome, reason FROM validate_proposals()").fetchall()


def promote(conn: psycopg.Connection) -> list[dict]:
    """Promote what may be. Rows of {proposal_id, outcome, edge_id, reason}. The caller commits."""
    return conn.execute("SELECT proposal_id, outcome, edge_id, reason FROM promote_proposals()").fetchall()


def code(reason: str | None) -> str:
    return (reason or "").split(":", 1)[0] or "none"


def summary_lines(rows: list[dict]) -> list[str]:
    """One line per (outcome, reason code), most frequent first, then by name."""
    if not rows:
        return ["  nothing to do: no proposal changed"]
    counts = Counter((r["outcome"], code(r["reason"])) for r in rows)
    return [f"  {n:,} {outcome} ({reason_code})"
            for (outcome, reason_code), n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def reason_counts(conn: psycopg.Connection) -> list[dict] | None:
    """Rows of {status, reason_code, n}, for `dg status`. None before migration 0028."""
    if not available(conn):
        return None
    return conn.execute("SELECT status, reason_code, n FROM proposal_reason_counts()").fetchall()


def status_lines(rows: list[dict], validator_version: str) -> list[str]:
    lines = [f"  validator version {validator_version}"]
    decided = [r for r in rows if r["reason_code"]]
    if not decided:
        lines.append("  no proposal has been decided by the validator")
        return lines
    for r in decided:
        lines.append(f"  {r['n']:,} {r['status']} ({r['reason_code']})")
    return lines


def main(argv: list[str] | None = None) -> int:
    import os

    from . import db

    p = argparse.ArgumentParser(prog="dg links", description="validate and promote relationship proposals")
    p.add_argument("action", choices=["validate", "promote"])
    args = p.parse_args(argv)

    dsn = os.environ.get("DATABASE_URL", "")
    if not dsn:
        print("DATABASE_URL is not set: run this through dg", file=sys.stderr)
        return 2
    conn = db.connect(dsn)
    try:
        if not available(conn):
            print("the validator needs migration 0028: run dg init", file=sys.stderr)
            return 2
        rows = validate(conn) if args.action == "validate" else promote(conn)
        conn.commit()
        print(f"validator version {version(conn)}: {args.action}")
        for line in summary_lines(rows):
            print(line)
        if args.action == "validate":
            human = conn.execute("SELECT COALESCE(graph_config_num('inferred_requires_human'), 1) AS h"
                                 ).fetchone()["h"]
            if human == 1:
                print("  validated proposals wait for a reviewer (inferred_requires_human = 1);"
                      " only accepted ones are promoted")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
