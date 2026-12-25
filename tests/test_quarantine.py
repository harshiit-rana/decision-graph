"""The quarantine for proposed relationships (issue #195, ADR 0001).

Two halves. Without a database: no module that answers a question names the quarantine table,
so nothing a traversal, report, MCP tool or `dg ask` returns can come from it. With one: the
database itself refuses an inferred edge that no accepted proposal backs, refuses a pair a human
rejected, and keeps proposals from being rewritten -- and a seeded proposal never shows up in a
Why walk, whatever its status, until an edge is promoted from it.

DB tests seed their own fixture and roll back.
"""

from __future__ import annotations

import io
import os
import re
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path

import psycopg
from psycopg import sql

from decision_graph import proposals, reasoning
from decision_graph.reasoning import Mode

DSN = os.environ.get("DATABASE_URL")
SRC = Path(__file__).resolve().parents[1] / "src" / "decision_graph"

# The modules allowed to name the table: the writer, and plumbing that must know every table
# (the migration sentinel, role grants, snapshots). The validator (#199) and the review module
# will be added here when they exist -- and nothing that answers a question ever is.
ALLOWED = {"proposals.py", "migrate.py", "roles.py", "snapshot.py"}
ANSWERING = {"reasoning.py", "query.py", "report.py", "mcp_server.py", "retrieval.py", "explain.py",
             "trace.py", "path_query.py", "line_query.py", "context.py", "render.py", "contract.py",
             "scoring.py", "cli.py", "menu.py", "unexplained.py", "attempts.py", "conflicts.py",
             "drift.py", "adr_export.py", "agent_instructions.py", "diagram.py", "coverage.py"}


class NoReaderNamesTheQuarantineTest(unittest.TestCase):
    def test_only_the_allow_list_names_proposed_edge(self) -> None:
        pattern = re.compile(r"proposed[_ ]?edge", re.IGNORECASE)
        offenders = sorted(p.name for p in SRC.glob("*.py")
                           if p.name not in ALLOWED and pattern.search(p.read_text(encoding="utf-8")))
        self.assertEqual(offenders, [], "these modules name the quarantine table")

    def test_the_answering_modules_exist_and_none_is_allow_listed(self) -> None:
        # Guards the test itself: a renamed module would silently drop out of the scan above.
        names = {p.name for p in SRC.glob("*.py")}
        self.assertEqual(ANSWERING - names, set())
        self.assertEqual(ANSWERING & ALLOWED, set())

    def test_no_answering_module_imports_the_writer(self) -> None:
        for name in sorted(ANSWERING - {"cli.py"}):
            with self.subTest(module=name):
                text = (SRC / name).read_text(encoding="utf-8")
                self.assertNotRegex(text, r"\bproposals\b|\binference\b.*import|import .*\binference\b")

    def test_dg_status_reads_only_counts(self) -> None:
        # cli.py may use proposals.counts() for `dg status`, and nothing else from the module.
        uses = set(re.findall(r"proposals\.(\w+)", (SRC / "cli.py").read_text(encoding="utf-8")))
        self.assertEqual(uses, {"counts", "status_lines"})


class StatusLinesTest(unittest.TestCase):
    def test_counts_print_in_the_fixed_status_order(self) -> None:
        rows = [{"generator": "rule:shared_files", "status": "rejected_by_human", "n": 1},
                {"generator": "rule:shared_files", "status": "pending", "n": 12},
                {"generator": "llm:x", "status": "validated", "n": 2}]
        self.assertEqual(proposals.status_lines(rows), [
            "  rule:shared_files  12 pending, 1 rejected_by_human",
            "  llm:x              2 validated",
        ])

    def test_none_says_none(self) -> None:
        self.assertEqual(proposals.status_lines([]), ["  none: no generator has written a proposal"])

    def test_a_generator_without_a_kind_is_refused_before_the_database(self) -> None:
        with self.assertRaises(ValueError):
            proposals.write(None, [proposals.Proposal(1, 2, "relates_to", "magic", "1", {})])


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class QuarantineDbTest(unittest.TestCase):
    def setUp(self) -> None:
        from decision_graph import db

        self.conn = db.connect(DSN)
        self.conn.execute("SET CONSTRAINTS ALL DEFERRED")
        self.privileged = self.conn.execute("SELECT proposal_privileged() AS p").fetchone()["p"]
        self._seq = 0

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    # -- fixture -------------------------------------------------------------------------

    def node(self, node_type: str = "issue", title: str = "") -> int:
        self._seq += 1
        return self.conn.execute(
            "INSERT INTO node (node_type, external_id, title) VALUES (%s, %s, %s) RETURNING id",
            (node_type, f"q195-{uuid.uuid4().hex[:8]}-{self._seq}", title)).fetchone()["id"]

    def propose(self, src: int, dst: int, edge_type: str = "relates_to",
                generator: str = "rule:test") -> int:
        out = proposals.write(self.conn, [proposals.Proposal(
            src, dst, edge_type, generator, "1", {"spans": [{"node": src, "start": 0, "end": 3, "text": "abc"}]},
            0.9)])
        self.assertEqual(out.inserted, 1, out)
        return out.ids[0]

    def move(self, pid: int, status: str, by: str = "tester", reason: str | None = None) -> None:
        self.conn.execute("UPDATE proposed_edge SET status = %s, decided_by = %s, reason = %s WHERE id = %s",
                          (status, by, reason, pid))

    def need_validator(self) -> None:
        if not self.privileged:
            self.skipTest("plays the validator, which only the schema owner or a superuser may")

    def inferred_edge(self, src: int, dst: int, pid: int | None, edge_type: str = "relates_to") -> int:
        return self.conn.execute(
            "INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, extractor, "
            "relevance, proposed_edge_id) VALUES (%s, %s, %s, 'inferred', 'inferred', 'test', 0.9, %s) "
            "RETURNING id", (src, dst, edge_type, pid)).fetchone()["id"]

    def refused(self, exc=psycopg.errors.CheckViolation):
        return _Refused(self, exc)

    # -- criterion 1: an inferred edge needs an accepted proposal -------------------------

    def test_an_inferred_edge_without_a_proposal_is_refused(self) -> None:
        a, b = self.node(), self.node()
        with self.refused():
            self.inferred_edge(a, b, None)

    def test_an_inferred_edge_on_a_pending_or_only_validated_proposal_is_refused(self) -> None:
        self.need_validator()
        a, b = self.node(), self.node()
        pid = self.propose(a, b)
        with self.refused():
            self.inferred_edge(a, b, pid)
        self.move(pid, "validated", by="validator:test")
        with self.refused():  # inferred_requires_human defaults to 1
            self.inferred_edge(a, b, pid)

    def test_an_accepted_proposal_can_be_promoted_and_the_edge_links_back(self) -> None:
        self.need_validator()
        a, b = self.node(), self.node()
        pid = self.propose(a, b)
        self.move(pid, "validated", by="validator:test")
        self.move(pid, "accepted", by="octocat")
        eid = self.inferred_edge(a, b, pid)
        self.conn.execute("UPDATE proposed_edge SET status = 'promoted', decided_by = 'validator:test', "
                          "promoted_edge_id = %s WHERE id = %s", (eid, pid))
        row = self.conn.execute("SELECT p.status, e.proposed_edge_id FROM proposed_edge p "
                                "JOIN edge e ON e.id = p.promoted_edge_id WHERE p.id = %s", (pid,)).fetchone()
        self.assertEqual((row["status"], row["proposed_edge_id"]), ("promoted", pid))
        with self.refused():  # one edge per proposal
            self.inferred_edge(a, b, pid, edge_type="relates_to")

    def test_validated_is_enough_only_when_the_owner_says_so(self) -> None:
        self.need_validator()
        a, b = self.node(), self.node()
        pid = self.propose(a, b)
        self.move(pid, "validated", by="validator:test")
        self.conn.execute("UPDATE graph_config SET value = 0 WHERE key = 'inferred_requires_human'")
        self.inferred_edge(a, b, pid)

    def test_the_edge_must_match_its_proposal(self) -> None:
        self.need_validator()
        a, b, c = self.node(), self.node(), self.node()
        pid = self.propose(a, b)
        self.move(pid, "validated", by="validator:test")
        self.move(pid, "accepted", by="octocat")
        with self.refused():
            self.inferred_edge(a, c, pid)
        with self.refused():
            self.inferred_edge(a, b, pid, edge_type="depends_on")

    def test_an_explicit_edge_may_not_name_a_proposal(self) -> None:
        a, b = self.node(), self.node()
        pid = self.propose(a, b)
        with self.refused():
            self.conn.execute(
                "INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, extractor, "
                "proposed_edge_id) VALUES (%s, %s, 'relates_to', 'explicit', 'explicit', 'test', %s)",
                (a, b, pid))

    # -- criterion 3: a human-rejected pair is suppressed for every generator ------------

    def test_a_human_rejected_pair_cannot_be_proposed_again_by_another_generator(self) -> None:
        a, b = self.node(), self.node()
        pid = self.propose(a, b, generator="rule:shared_terms")
        self.move(pid, "rejected_by_human", by="octocat", reason="not related")
        out = proposals.write(self.conn, [
            proposals.Proposal(a, b, "relates_to", "embedding:minilm", "1", {}),
            proposals.Proposal(b, a, "depends_on", "llm:judge", "1", {}),  # either direction, any type
        ])
        self.assertEqual((out.inserted, out.suppressed), (0, 2))
        with self.refused():  # and directly, not only through the writer
            self.conn.execute("INSERT INTO proposed_edge (src_node_id, dst_node_id, edge_type, generator, "
                              "generator_version, evidence) VALUES (%s, %s, 'references', 'rule:x', '1', '{}')",
                              (a, b))

    def test_a_rejection_is_final(self) -> None:
        a, b = self.node(), self.node()
        pid = self.propose(a, b)
        self.move(pid, "rejected_by_human", by="octocat", reason="no")
        for status in ("pending", "accepted", "retracted"):
            with self.subTest(status=status), self.refused():
                self.move(pid, status, by="octocat", reason="again")

    def test_the_same_generator_proposing_twice_is_a_duplicate_not_an_error(self) -> None:
        a, b = self.node(), self.node()
        self.propose(a, b)
        out = proposals.write(self.conn, [proposals.Proposal(a, b, "relates_to", "rule:test", "2", {})])
        self.assertEqual((out.inserted, out.duplicate), (0, 1))

    # -- the proposal itself ---------------------------------------------------------------

    def test_a_proposal_is_created_pending(self) -> None:
        a, b = self.node(), self.node()
        with self.refused():
            self.conn.execute("INSERT INTO proposed_edge (src_node_id, dst_node_id, edge_type, generator, "
                              "generator_version, evidence, status, decided_by) "
                              "VALUES (%s, %s, 'relates_to', 'llm:x', '1', '{}', 'accepted', 'llm')", (a, b))

    def test_what_was_proposed_never_changes(self) -> None:
        a, b = self.node(), self.node()
        pid = self.propose(a, b)
        for column, value in (("evidence", '{"spans": []}'), ("score", 1.0), ("generator", "rule:other")):
            with self.subTest(column=column), self.refused():
                self.conn.execute(sql.SQL("UPDATE proposed_edge SET {} = %s, status = 'retracted', "
                                          "decided_by = 'x', reason = 'x' WHERE id = %s")
                                  .format(sql.Identifier(column)), (value, pid))

    def test_a_human_cannot_accept_what_the_validator_has_not_validated(self) -> None:
        a, b = self.node(), self.node()
        pid = self.propose(a, b)
        with self.refused():
            self.move(pid, "accepted", by="octocat")

    def test_a_decision_needs_who_decided(self) -> None:
        a, b = self.node(), self.node()
        pid = self.propose(a, b)
        with self.refused():
            self.conn.execute("UPDATE proposed_edge SET status = 'rejected_by_human', reason = 'x' "
                              "WHERE id = %s", (pid,))

    def test_a_promoted_proposal_is_retracted_only_after_its_edge(self) -> None:
        self.need_validator()
        a, b = self.node(), self.node()
        pid = self.propose(a, b)
        self.move(pid, "validated", by="validator:test")
        self.move(pid, "accepted", by="octocat")
        eid = self.inferred_edge(a, b, pid)
        self.conn.execute("UPDATE proposed_edge SET status = 'promoted', decided_by = 'v', "
                          "promoted_edge_id = %s WHERE id = %s", (eid, pid))
        with self.refused():
            self.move(pid, "retracted", by="octocat", reason="wrong")
        self.conn.execute("SELECT retract_edge(%s, 'proposal withdrawn')", (eid,))
        self.move(pid, "retracted", by="octocat", reason="wrong")

    def test_only_the_validator_may_validate(self) -> None:
        # A role that holds every table privilege but does not own the schema: dg_app's position.
        # Created inside the test's transaction, so it disappears with the rollback.
        if not self.privileged:
            self.skipTest("creating a role needs a superuser")
        a, b = self.node(), self.node()
        pid = self.propose(a, b)
        role = "dg_q195_" + uuid.uuid4().hex[:8]
        self.conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        self.conn.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE ON proposed_edge, edge, node, graph_config "
                                  "TO {}").format(sql.Identifier(role)))
        self.conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
        for status in ("validated", "rejected_by_validator"):
            with self.subTest(status=status), self.refused(psycopg.errors.InsufficientPrivilege):
                self.move(pid, status, by="me", reason="r")
        with self.refused(psycopg.errors.InsufficientPrivilege):
            self.inferred_edge(a, b, pid)
        self.move(pid, "rejected_by_human", by="octocat", reason="a reviewer may still reject")
        self.conn.execute("RESET ROLE")

    # -- the guarantee: a proposal is never walked -----------------------------------------

    def test_a_seeded_proposal_never_appears_in_a_why_walk(self) -> None:
        # decision --implemented_by--> pr (explicit); orphan ~~> pr exists only as proposals.
        # The traversal-fallback tests show the same shape IS answered once an edge is promoted.
        decision_node = self.node("decision", "fixture decision")
        artifact = self.node("release", "formal artifact")
        self.conn.execute("INSERT INTO decision (node_id, status, source_artifact_node_id) "
                          "VALUES (%s, 'explicit', %s)", (decision_node, artifact))
        pr = self.node("pull_request", "implementing pr")
        orphan = self.node("commit", "orphan artifact")
        self.conn.execute(
            "INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, extractor) "
            "VALUES (%s, %s, 'implemented_by', 'explicit', 'explicit', 'test')", (decision_node, pr))
        # Since #199 a human rejection spreads at once: the still-pending supporters of the pair
        # become rejected_by_validator (suppressed).
        statuses = ["rejected_by_validator", "rejected_by_human"]
        ids = [self.propose(orphan, pr, "references", generator=f"rule:g{i}") for i in range(4)]
        self.move(ids[1], "rejected_by_human", by="octocat", reason="no")
        if self.privileged:
            self.move(ids[2], "validated", by="validator:test")
            self.move(ids[3], "validated", by="validator:test")
            self.move(ids[3], "accepted", by="octocat")
            statuses += ["validated", "accepted"]
        got = self.conn.execute("SELECT array_agg(DISTINCT status::text) AS s FROM proposed_edge "
                                "WHERE id = ANY(%s)", (ids,)).fetchone()["s"]
        self.assertEqual(sorted(got), sorted(statuses))

        for mode in (Mode.WHY, Mode.IMPACT):
            with self.subTest(mode=mode.name):
                answer = reasoning.reason(self.conn, orphan, mode, max_depth=3)
                self.assertFalse(answer.found, answer.explanation)
                reached = {n for p in answer.paths for n in p.node_ids}
                self.assertNotIn(pr, reached)
                self.assertNotIn(decision_node, reached)

    # -- criterion 4: dg status --------------------------------------------------------------

    def test_counts_group_by_generator_and_status(self) -> None:
        a, b, c = self.node(), self.node(), self.node()
        self.propose(a, b, generator="rule:one")
        p2 = self.propose(a, c, generator="rule:one")
        self.propose(b, c, generator="llm:two")
        self.move(p2, "rejected_by_human", by="octocat", reason="no")
        mine = {(r["generator"], r["status"]): r["n"] for r in proposals.counts(self.conn)
                if r["generator"] in ("rule:one", "llm:two")}
        self.assertEqual(mine, {("rule:one", "pending"): 1, ("rule:one", "rejected_by_human"): 1,
                                ("llm:two", "pending"): 1})

    def test_dg_status_prints_the_counts(self) -> None:
        import argparse
        from unittest import mock

        from decision_graph import cli

        self.conn.execute("INSERT INTO node (node_type, external_id, title) VALUES ('repository', %s, 'q/r')",
                          (f"q195/{uuid.uuid4().hex[:8]}",))
        a, b = self.node(), self.node()
        p = self.propose(a, b, generator="rule:q195_status")
        self.move(p, "rejected_by_human", by="octocat", reason="no")
        self.propose(b, self.node(), generator="rule:q195_status")

        class KeepOpen:
            def __init__(self, inner):
                self.inner = inner

            def close(self):
                pass

            def __getattr__(self, name):
                return getattr(self.inner, name)

        out = io.StringIO()
        with mock.patch.object(cli, "_connect", return_value=KeepOpen(self.conn)), redirect_stdout(out):
            self.assertEqual(cli.cmd_status(argparse.Namespace()), 0)
        text = re.sub(r"\x1b\[[0-9;]*m", "", out.getvalue())
        self.assertIn("Relationship proposals (quarantine, #195)", text)
        self.assertRegex(text, r"rule:q195_status\s+1 pending, 1 rejected_by_human")
        self.assertIn("Proposals are never walked", text)


class _Refused:
    """assertRaises inside a savepoint, so the test's transaction survives the refusal."""

    def __init__(self, test: unittest.TestCase, exc) -> None:
        self.test, self.exc = test, exc

    def __enter__(self):
        self.cm = self.test.assertRaises(self.exc)
        self.cm.__enter__()
        self.tx = self.test.conn.transaction()
        self.tx.__enter__()
        return self

    def __exit__(self, et, ev, tb):
        self.tx.__exit__(et, ev, tb)
        return self.cm.__exit__(et, ev, tb)


if __name__ == "__main__":
    unittest.main()
