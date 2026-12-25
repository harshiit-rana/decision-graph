"""The proposal validator (#199, migration 0028): the only path from a proposal to an inferred edge.

One test per rule shows its reason code; promotion waits for a human by default; a promoted edge
is retracted automatically when a human rejects the pair or a quoted body changes; and the
explicit-first walk is unchanged when its inferred edges are real promoted ones
(`PromotedEdgeTraversalTest` re-runs tests/test_traversal_fallback.py that way).

The validator runs as a SECURITY DEFINER function, so these tests run both as the superuser and,
on CI's second pass, as dg_app; only the test that creates a role needs a superuser. DB tests seed
their own fixture and roll back.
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

import tests.test_traversal_fallback as fallback
from decision_graph import proposals, reasoning, validator

DSN = os.environ.get("DATABASE_URL")
MIGRATION = Path(__file__).resolve().parents[1] / "db" / "migrations" / "0028_proposal_validator.sql"
LABELS = "labels=fixture-199; measured 2026-12-25"


class WithoutDatabaseTest(unittest.TestCase):
    def test_the_path_rule_crosses_exactly_the_edges_the_walks_cross(self) -> None:
        text = MIGRATION.read_text(encoding="utf-8")
        block = re.search(r"v_types edge_type\[\] := ARRAY\[(.*?)\]::edge_type\[\]", text, re.S).group(1)
        in_sql = set(re.findall(r"'([a-z_]+)'", block))
        self.assertEqual(in_sql, set(reasoning.WHY_EDGES) | set(reasoning.IMPACT_EDGES))

    def test_the_default_depth_is_the_walks_default(self) -> None:
        text = MIGRATION.read_text(encoding="utf-8")
        self.assertRegex(text, rf"\('validator_max_depth', {reasoning.DEFAULT_MAX_DEPTH},")

    def test_no_model_and_no_network(self) -> None:
        source = (Path(validator.__file__)).read_text(encoding="utf-8")
        for word in ("requests", "urllib", "httpx", "openai", "anthropic", "nim", "llm_client"):
            self.assertNotRegex(source, rf"\bimport {word}\b|\bfrom {word}\b")

    def test_summary_lines_count_outcome_and_reason_code(self) -> None:
        rows = [{"outcome": "rejected_by_validator", "reason": "threshold: no threshold measured for rule:a"},
                {"outcome": "rejected_by_validator", "reason": "threshold: score 0.1 is below 0.5"},
                {"outcome": "validated", "reason": "passed: supported by embedding:b, rule:a"}]
        self.assertEqual(validator.summary_lines(rows), [
            "  2 rejected_by_validator (threshold)", "  1 validated (passed)"])
        self.assertEqual(validator.summary_lines([]), ["  nothing to do: no proposal changed"])

    def test_status_lines_show_the_version_and_reason_codes(self) -> None:
        rows = [{"status": "accepted", "reason_code": None, "n": 3},
                {"status": "rejected_by_validator", "reason_code": "agreement", "n": 2}]
        self.assertEqual(validator.status_lines(rows, "1"), [
            "  validator version 1", "  2 rejected_by_validator (agreement)"])


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class ValidatorDbTest(unittest.TestCase):
    def setUp(self) -> None:
        from decision_graph import db

        self.conn = db.connect(DSN)
        self.conn.execute("SET CONSTRAINTS ALL DEFERRED")
        self._seq = 0
        self.measured("rule:v199_a")
        self.measured("embedding:v199_b")
        self.measured("llm:v199_c")

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    # -- fixture -------------------------------------------------------------------------

    def node(self, title: str | None = None, node_type: str = "issue", body: str | None = None) -> int:
        self._seq += 1
        nid = self.conn.execute(
            "INSERT INTO node (node_type, external_id, title) VALUES (%s, %s, %s) RETURNING id",
            (node_type, f"v199-{uuid.uuid4().hex[:8]}-{self._seq}",
             title if title is not None else f"node {self._seq} about the redirect cache")).fetchone()["id"]
        if body is not None:
            self.conn.execute("INSERT INTO issue (node_id, number, state, body) VALUES (%s, %s, 'open', %s)",
                              (nid, 90000 + self._seq, body))
        return nid

    def text_of(self, nid: int, field: str) -> str:
        if field == "comment":
            return self.conn.execute("SELECT body FROM comment WHERE node_id = %s", (nid,)).fetchone()["body"]
        if field == "title":
            return self.conn.execute("SELECT title FROM node WHERE id = %s", (nid,)).fetchone()["title"]
        return self.conn.execute("SELECT body FROM issue WHERE node_id = %s", (nid,)).fetchone()["body"]

    def span(self, nid: int, phrase: str = "redirect cache", field: str = "title") -> dict:
        start = self.text_of(nid, field).index(phrase)
        field = "body" if field == "comment" else field
        # The #196 shape: {artifact, node_id, field, start, end, text}; artifact is not read.
        return {"artifact": f"node {nid}", "node_id": nid, "field": field, "start": start,
                "end": start + len(phrase), "text": phrase}

    def measured(self, generator: str, value: float = 0.5, note: str = LABELS) -> None:
        self.conn.execute(
            "INSERT INTO graph_config (key, value, note) VALUES (%s, %s, %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, note = EXCLUDED.note",
            ("validator_threshold:" + generator, value, note))

    def config(self, key: str, value: float) -> None:
        self.conn.execute(
            "INSERT INTO graph_config (key, value, note) VALUES (%s, %s, 'test') "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (key, value))

    def propose(self, src: int, dst: int, generator: str = "rule:v199_a", score: float | None = 0.9,
                spans: list | None = None, edge_type: str = "relates_to") -> int:
        if spans is None:
            spans = [self.span(src), self.span(dst)]
        out = proposals.write(self.conn, [proposals.Proposal(
            src, dst, edge_type, generator, "1", {"spans": spans}, score)])
        self.assertEqual(out.inserted, 1, out)
        return out.ids[0]

    def agreed(self, src: int, dst: int, score: float = 0.9) -> tuple[int, int]:
        return (self.propose(src, dst, "rule:v199_a", score),
                self.propose(src, dst, "embedding:v199_b", score))

    def validate(self) -> dict[int, tuple[str, str]]:
        return {r["proposal_id"]: (r["outcome"], r["reason"]) for r in validator.validate(self.conn)}

    def promote(self) -> list[dict]:
        return validator.promote(self.conn)

    def row(self, pid: int) -> dict:
        return self.conn.execute(
            "SELECT status::text AS status, reason, decided_by, promoted_edge_id FROM proposed_edge WHERE id = %s",
            (pid,)).fetchone()

    def edge(self, eid: int) -> dict:
        return self.conn.execute("SELECT * FROM edge WHERE id = %s", (eid,)).fetchone()

    def human(self, pid: int, status: str, reason: str | None = None) -> None:
        self.conn.execute("UPDATE proposed_edge SET status = %s, decided_by = 'reviewer', reason = %s WHERE id = %s",
                          (status, reason, pid))

    def rejected_for(self, pid: int) -> str:
        r = self.row(pid)
        self.assertEqual(r["status"], "rejected_by_validator", r)
        return validator.code(r["reason"])

    def promoted_pair(self) -> tuple[int, int, int, int, int]:
        a, b = self.node(), self.node()
        p1, p2 = self.agreed(a, b)
        self.validate()
        self.human(p1, "accepted")
        (out,) = self.promote()
        self.assertEqual(out["outcome"], "promoted", out)
        return a, b, p1, p2, out["edge_id"]

    # -- the passing path ----------------------------------------------------------------

    def test_two_kinds_agreeing_are_validated_and_then_wait_for_a_reviewer(self) -> None:
        a, b = self.node(), self.node()
        p1, p2 = self.agreed(a, b)
        outcome = self.validate()
        self.assertEqual({outcome[p1][0], outcome[p2][0]}, {"validated"})
        self.assertEqual(outcome[p1][1], "passed: supported by embedding:v199_b, rule:v199_a")
        self.assertEqual(self.row(p1)["decided_by"], "validator:" + validator.version(self.conn))
        self.assertEqual(self.promote(), [], "inferred_requires_human = 1: validated is not enough")
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM edge WHERE tag = 'inferred' AND src_node_id = %s", (a,)).fetchone())

    def test_an_accepted_proposal_is_promoted_once_with_extractor_proposal_id(self) -> None:
        a, b, p1, p2, eid = self.promoted_pair()
        e = self.edge(eid)
        self.assertEqual((e["src_node_id"], e["dst_node_id"], e["tag"], e["evidence_tier"]),
                         (a, b, "inferred", "inferred"))
        self.assertEqual(e["extractor"], f"proposal:{p1}")
        self.assertEqual(e["proposed_edge_id"], p1)
        self.assertEqual(float(e["relevance"]), 0.9)
        self.assertEqual(self.row(p1)["status"], "promoted")
        self.human(p2, "accepted")
        self.assertEqual(self.promote(), [], "one edge per pair: the second supporter is not promoted again")

    def test_validated_is_promoted_directly_only_when_the_owner_turns_off_human_review(self) -> None:
        a, b = self.node(), self.node()
        p1, _ = self.agreed(a, b)
        self.validate()
        self.config("inferred_requires_human", 0)
        (out,) = self.promote()
        self.assertEqual((out["proposal_id"], out["outcome"]), (p1, "promoted"))

    def test_running_it_again_changes_nothing(self) -> None:
        a, b = self.node(), self.node()
        self.agreed(a, b)
        self.propose(self.node(), self.node())  # a lone generator: rejected, stays rejected
        first = self.validate()
        self.assertEqual(len(first), 3)
        self.assertEqual(self.validate(), {})

    def test_a_rejection_for_agreement_is_lifted_when_a_second_generator_arrives(self) -> None:
        a, b = self.node(), self.node()
        p1 = self.propose(a, b, "rule:v199_a")
        self.validate()
        self.assertEqual(self.rejected_for(p1), "agreement")
        p2 = self.propose(b, a, "llm:v199_c")  # the other direction is the same pair
        outcome = self.validate()
        self.assertEqual(outcome[p1][0], "validated")
        self.assertEqual(outcome[p2][0], "validated")

    # -- one test per rule ----------------------------------------------------------------

    def test_rule_suppressed(self) -> None:
        a, b = self.node(), self.node()
        p1, p2 = self.agreed(a, b)
        self.human(p1, "rejected_by_human", "not related")
        self.assertEqual(self.rejected_for(p2), "suppressed")
        self.assertIn(f"proposal {p1}", self.row(p2)["reason"])

    def test_rule_not_decision(self) -> None:
        a, d = self.node(), self.node(node_type="decision")
        p1, _ = self.agreed(a, d)
        self.validate()
        self.assertEqual(self.rejected_for(p1), "not_decision")

    def test_rule_stale(self) -> None:
        a = self.node(body="The redirect cache keeps the old target.")
        b = self.node(body="Clear the redirect cache on reload.")
        spans = [self.span(a, field="body"), self.span(b, field="body")]
        p1 = self.propose(a, b, "rule:v199_a", spans=spans)
        p2 = self.propose(a, b, "embedding:v199_b", spans=spans)
        self.conn.execute("UPDATE issue SET body = 'edited' WHERE node_id = %s", (b,))
        self.conn.execute("INSERT INTO body_revision (node_id, old_body, old_sha256, new_sha256) "
                          "VALUES (%s, 'x', %s, %s)", (b, "a" * 64, "b" * 64))
        self.assertEqual(self.rejected_for(p1), "stale")
        self.assertEqual(self.rejected_for(p2), "stale")

    def test_rule_quotes_verbatim(self) -> None:
        cases = {
            "a quote that is not the text": lambda a, b: [self.span(a), dict(self.span(b), text="redirect CACHE")],
            "an offset that is off by one": lambda a, b: [self.span(a), dict(self.span(b), start=self.span(b)["start"] + 1,
                                                                             end=self.span(b)["end"] + 1)],
            "only one end quoted": lambda a, b: [self.span(a)],
            "a third node quoted": lambda a, b: [self.span(a), self.span(b), self.span(self.node())],
            "no spans": lambda a, b: [],
        }
        for label, spans in cases.items():
            with self.subTest(label):
                src, dst = self.node(), self.node()
                pid = self.propose(src, dst, "rule:v199_a", spans=spans(src, dst))
                self.propose(src, dst, "embedding:v199_b")
                self.validate()
                self.assertEqual(self.rejected_for(pid), "quotes_verbatim")

    def test_a_comment_on_an_end_may_carry_its_quote(self) -> None:
        a, b = self.node(), self.node()
        c = self.node(node_type="comment", title="")
        self.conn.execute("INSERT INTO comment (node_id, parent_node_id, body) VALUES (%s, %s, %s)",
                          (c, b, "I think the redirect cache is the culprit."))
        spans = [self.span(a), self.span(c, field="comment")]
        p1 = self.propose(a, b, "rule:v199_a", spans=spans)
        self.propose(a, b, "embedding:v199_b", spans=spans)
        self.assertEqual(self.validate()[p1][0], "validated")

    def test_rule_threshold(self) -> None:
        self.measured("rule:v199_unlabelled", note="chosen by hand")
        cases = {"rule:v199_a": 0.2, "rule:v199_unmeasured": 0.99, "rule:v199_unlabelled": 0.99}
        for generator, score in cases.items():
            with self.subTest(generator):
                a, b = self.node(), self.node()
                pid = self.propose(a, b, generator, score)
                self.propose(a, b, "embedding:v199_b")
                self.validate()
                self.assertEqual(self.rejected_for(pid), "threshold")

    def test_rule_no_explicit_path(self) -> None:
        a, x, b = self.node(), self.node(), self.node()
        for s, d in ((a, x), (x, b)):
            self.conn.execute("INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, extractor) "
                              "VALUES (%s, %s, 'references', 'explicit', 'explicit', 'test_fixture')", (s, d))
        p1, _ = self.agreed(a, b)
        self.validate()
        self.assertEqual(self.rejected_for(p1), "no_explicit_path")

    def test_rule_agreement(self) -> None:
        a, b = self.node(), self.node()
        alone = self.propose(a, b, "rule:v199_a")
        c, d = self.node(), self.node()
        self.measured("rule:v199_other")
        same_kind = (self.propose(c, d, "rule:v199_a"), self.propose(c, d, "rule:v199_other"))
        self.validate()
        self.assertEqual(self.rejected_for(alone), "agreement")
        for pid in same_kind:
            self.assertEqual(self.rejected_for(pid), "agreement", "two rules are one kind")

    def test_rule_cap_cuts_the_lower_ranked_pair_and_says_so(self) -> None:
        self.config("inferred_edge_max_per_node", 1)
        hub, x, y = self.node(), self.node(), self.node()
        two = self.agreed(hub, x)                                       # 2 generators, older
        three = self.agreed(hub, y) + (self.propose(hub, y, "llm:v199_c"),)  # 3 generators
        self.validate()
        for pid in three:
            self.assertEqual(self.row(pid)["status"], "validated")
        for pid in two:
            self.assertEqual(self.rejected_for(pid), "cap")
        self.assertIn(f"node {hub} already holds 1", self.row(two[0])["reason"])

    # -- automatic retraction ----------------------------------------------------------------

    def test_a_human_rejecting_the_promoted_proposal_retracts_its_edge(self) -> None:
        _, _, p1, p2, eid = self.promoted_pair()
        self.human(p1, "rejected_by_human", "these are unrelated")
        self.assertIsNotNone(self.edge(eid)["retracted_at"])
        self.assertIn(f"proposal {p1} rejected by a human", self.edge(eid)["retraction_reason"])
        self.assertEqual(self.row(p2)["status"], "retracted")

    def test_a_human_rejecting_another_supporter_retracts_the_promoted_edge(self) -> None:
        _, _, p1, p2, eid = self.promoted_pair()
        self.human(p2, "rejected_by_human", "no")
        self.assertIsNotNone(self.edge(eid)["retracted_at"])
        self.assertEqual(self.row(p1)["status"], "retracted")
        self.assertEqual(validator.code(self.row(p1)["reason"]), "suppressed")

    def test_a_changed_quoted_body_retracts_the_promoted_edge(self) -> None:
        a = self.node(body="The redirect cache keeps the old target.")
        b = self.node(body="Clear the redirect cache on reload.")
        spans = [self.span(a, field="body"), self.span(b, field="body")]
        p1 = self.propose(a, b, "rule:v199_a", spans=spans)
        self.propose(a, b, "embedding:v199_b", spans=spans)
        self.validate()
        self.human(p1, "accepted")
        (out,) = self.promote()
        self.conn.execute("INSERT INTO body_revision (node_id, old_body, old_sha256, new_sha256) "
                          "VALUES (%s, 'x', %s, %s)", (a, "a" * 64, "b" * 64))
        self.assertIsNotNone(self.edge(out["edge_id"])["retracted_at"])
        self.assertEqual(validator.code(self.row(p1)["reason"]), "stale")

    def test_a_changed_quoted_title_is_retracted_on_the_next_run(self) -> None:
        a, _, p1, _, eid = self.promoted_pair()
        self.conn.execute("UPDATE node SET title = 'renamed' WHERE id = %s", (a,))
        outcome = self.validate()
        self.assertEqual(outcome[p1][0], "retracted")
        self.assertEqual(validator.code(outcome[p1][1]), "quotes_verbatim")
        self.assertIsNotNone(self.edge(eid)["retracted_at"])

    def test_promotion_checks_again_and_retracts_what_no_longer_passes(self) -> None:
        a, x, b = self.node(), self.node(), self.node()
        p1, _ = self.agreed(a, b)
        self.validate()
        self.human(p1, "accepted")
        for s, d in ((a, x), (x, b)):
            self.conn.execute("INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, extractor) "
                              "VALUES (%s, %s, 'implements', 'explicit', 'explicit', 'test_fixture')", (s, d))
        (out,) = self.promote()
        self.assertEqual((out["outcome"], validator.code(out["reason"])), ("retracted", "no_explicit_path"))

    # -- roles and status -------------------------------------------------------------------

    def test_an_unprivileged_role_runs_the_validator_but_cannot_validate_by_itself(self) -> None:
        if not self.conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()["rolsuper"]:
            self.skipTest("creating a role needs a superuser")
        a, b = self.node(), self.node()
        p1, p2 = self.agreed(a, b)
        role = "dg_v199_" + uuid.uuid4().hex[:8]
        ident = sql.Identifier(role)
        self.conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(ident))
        self.conn.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO {}").format(ident))
        self.conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION validate_proposals(), promote_proposals() TO {}")
                          .format(ident))
        self.conn.execute(sql.SQL("SET LOCAL ROLE {}").format(ident))
        with self.assertRaises(psycopg.errors.InsufficientPrivilege), self.conn.transaction():
            self.conn.execute("UPDATE proposed_edge SET status = 'validated', decided_by = 'me' WHERE id = %s", (p1,))
        self.assertEqual(self.validate()[p1][0], "validated")
        self.human(p1, "accepted")
        (out,) = self.promote()
        self.assertEqual(out["outcome"], "promoted")
        self.conn.execute("RESET ROLE")

    def test_dg_status_shows_reason_codes_and_the_version(self) -> None:
        import argparse
        from unittest import mock

        from decision_graph import cli

        self.conn.execute("INSERT INTO node (node_type, external_id, title) VALUES ('repository', %s, 'v/r')",
                          (f"v199/{uuid.uuid4().hex[:8]}",))
        self.propose(self.node(), self.node())
        self.validate()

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
        self.assertIn("Proposal validator (#199): by status and reason code", text)
        self.assertIn(f"validator version {validator.version(self.conn)}", text)
        self.assertRegex(text, r"\d+ rejected_by_validator \(agreement\)")


class ValidatorRefused(Exception):
    pass


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class PromotedEdgeTraversalTest(fallback.TraversalFallbackTest):
    """tests/test_traversal_fallback.py again, its inferred edges made the only legitimate way:
    two generators propose, the validator passes them, a reviewer accepts, promotion writes."""

    GENERATORS = ("rule:v199_walk", "embedding:v199_walk")

    def setUp(self) -> None:
        super().setUp()
        for g in self.GENERATORS:
            self.conn.execute("INSERT INTO graph_config (key, value, note) VALUES (%s, 0.5, %s) "
                              "ON CONFLICT (key) DO NOTHING", ("validator_threshold:" + g, LABELS))

    def node(self, node_type: str, title: str = "") -> int:
        return super().node(node_type, title or f"untitled {node_type}")

    def edge(self, src: int, dst: int, edge_type: str, *, inferred: bool = False, relevance=None) -> int:
        if not inferred:
            return super().edge(src, dst, edge_type)
        spans = []
        for nid in (src, dst):
            title = self.conn.execute("SELECT title FROM node WHERE id = %s", (nid,)).fetchone()["title"]
            spans.append({"node_id": nid, "field": "title", "start": 0, "end": len(title), "text": title})
        out = proposals.write(self.conn, [proposals.Proposal(src, dst, edge_type, g, "1", {"spans": spans}, relevance)
                                          for g in self.GENERATORS])
        for row in validator.validate(self.conn):
            if row["proposal_id"] in out.ids and row["outcome"] != "validated":
                raise ValidatorRefused(row["reason"])
        self.conn.execute("UPDATE proposed_edge SET status = 'accepted', decided_by = 'reviewer' WHERE id = %s",
                          (out.ids[0],))
        promoted = [r for r in validator.promote(self.conn) if r["proposal_id"] in out.ids]
        if not promoted or promoted[0]["outcome"] != "promoted":
            raise ValidatorRefused(promoted[0]["reason"] if promoted else "not promoted")
        e = self.conn.execute("SELECT extractor FROM edge WHERE id = %s", (promoted[0]["edge_id"],)).fetchone()
        assert e["extractor"] == f"proposal:{out.ids[0]}"
        return promoted[0]["edge_id"]

    # The three gate tests: the validator now refuses before the 0001 gate is reached.

    def test_gate_refuses_inferred_edge_below_threshold(self) -> None:
        a, b = self.node("commit"), self.node("issue")
        with self.assertRaisesRegex(ValidatorRefused, r"^threshold:"):
            self.edge(a, b, "depends_on", inferred=True, relevance=0.10)

    def test_gate_refuses_inferred_edge_touching_a_decision(self) -> None:
        commit, decision_node = self.node("commit"), self.node("decision", "guarded decision")
        with self.assertRaisesRegex(ValidatorRefused, r"^not_decision:"):
            self.edge(commit, decision_node, "references", inferred=True, relevance=0.99)

    def test_per_node_cap_binds(self) -> None:
        hub = self.node("commit", "hub")
        landed = 0
        for _ in range(6):
            try:
                self.edge(hub, self.node("issue"), "relates_to", inferred=True, relevance=0.9)
                landed += 1
            except ValidatorRefused as exc:
                self.assertRegex(str(exc), r"^cap:")
                break
        cap = self.conn.execute(
            "SELECT value FROM graph_config WHERE key = 'inferred_edge_max_per_node'").fetchone()["value"]
        self.assertEqual(landed, int(cap))


if __name__ == "__main__":
    unittest.main()
