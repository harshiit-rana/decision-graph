"""Seed the accepted proposal an inferred edge needs since #195 (migration 0025).

An inferred edge must name a proposal for the same pair and type that the validator passed and a
reviewer accepted; only the schema owner or a superuser may play the validator. A fixture that
needs an inferred edge calls this first and passes the id as `edge.proposed_edge_id`. On CI's
second run, as `dg_app`, the test is skipped: that role is, by design, not the validator.
"""

from __future__ import annotations

import unittest

import psycopg


def accepted_proposal(conn, src: int, dst: int, edge_type: str) -> int:
    if not conn.execute("SELECT proposal_privileged() AS p").fetchone()["p"]:
        # Skipping from a setUp skips its tearDown too: give the fixture's rows (and their
        # locks) back now, or the next test's setUp waits on them forever.
        # Inside a `with conn.transaction()` block (a skip from a test body) psycopg refuses the
        # rollback; there the block's own exit and the tearDown clean up.
        try:
            conn.rollback()
        except psycopg.ProgrammingError:
            pass
        raise unittest.SkipTest("only the validator role may create an inferred edge (#195); needs a superuser")
    pid = conn.execute(
        "INSERT INTO proposed_edge (src_node_id, dst_node_id, edge_type, generator, "
        "generator_version, evidence) VALUES (%s, %s, %s, 'rule:test_fixture', '1', '{}') "
        "RETURNING id", (src, dst, edge_type)).fetchone()["id"]
    for status in ("validated", "accepted"):
        conn.execute("UPDATE proposed_edge SET status = %s, decided_by = 'test_fixture' WHERE id = %s",
                     (status, pid))
    return pid
