"""Explicit reverts as `supersedes` edges (issue #156; ADR 0003 supersession option A).

Standalone: both parsed forms (`This reverts commit <sha>.`, `Reverts owner/repo#N`), with the
hidden, fenced, inline-code, abbreviated and other-repository forms ignored; the Why wording.
DB-gated: a seeded repository with a commit and its revert, a revert off the default branch, a
revert naming a sha the graph doesn't hold, a revert pull request (merged and not): the edges,
their figures, idempotence, retraction, no change without a clone, and every place a revert is
said: the conflict list (Why, Impact, context packs), the lifecycle (#205), prior attempts (#137).
"""

from __future__ import annotations

import io
import json
import os
import re
import unittest
from datetime import datetime, timedelta, timezone

from decision_graph import refs, render

DSN = os.environ.get("DATABASE_URL")
T0 = datetime(2026, 3, 1, tzinfo=timezone.utc)
SHA = {k: (k * 40)[:40] for k in "abcdef"}


class ParserTest(unittest.TestCase):
    def test_commit_trailer(self) -> None:
        msg = f'Revert "x"\n\nThis reverts commit {SHA["a"]}.\n'
        self.assertEqual(refs.revert_targets(msg), [(SHA["a"], f"This reverts commit {SHA['a']}.")])
        merge = f"Revert \"Merge\"\n\nThis reverts commit {SHA['a']}, reversing\nchanges made to {SHA['b']}.\n"
        self.assertEqual([s for s, _ in refs.revert_targets(merge)], [SHA["a"]])

    def test_commit_trailer_hidden_fenced_or_abbreviated_is_not_read(self) -> None:
        for msg in (f"<!-- This reverts commit {SHA['a']}. -->",
                    f"```\nThis reverts commit {SHA['a']}.\n```",
                    f"`This reverts commit {SHA['a']}.`",
                    "This reverts commit abcdef1.",
                    f"Revert \"x\"\n\n{SHA['a']}",  # a bare sha is not the sentence
                    None, ""):
            self.assertEqual(refs.revert_targets(msg), [], msg)

    def test_pr_body_form(self) -> None:
        self.assertEqual(refs.pr_revert_targets("Reverts o/rev#12\n\nwhy", "o/rev"),
                         [(12, "Reverts o/rev#12")])
        self.assertEqual(refs.pr_revert_targets("Reverts O/Rev#12", "o/rev"), [(12, "Reverts O/Rev#12")])
        for body in ("Reverts other/rev#12",           # another repository's number
                     "This reverts #12 because x",     # prose, not the button's form
                     "We should revert it. Reverts o/rev#12",  # not at the start of a line
                     "<!-- Reverts o/rev#12 -->",
                     "```\nReverts o/rev#12\n```",
                     "`Reverts o/rev#12`",
                     "Reverts #12"):
            self.assertEqual(refs.pr_revert_targets(body, "o/rev"), [], body)
        self.assertEqual(refs.pr_revert_targets("Reverts o/rev#12", None), [])

    def test_why_wording_says_reverted(self) -> None:
        self.assertEqual(render.phrase("supersedes", False, "commit_message_revert"), "was reverted by")
        self.assertEqual(render.phrase("supersedes", True, "pr_body_revert"), "reverts")
        self.assertEqual(render.phrase("supersedes", False, "other"), "is superseded by")
        self.assertEqual(render.phrase("supersedes", False), "is superseded by")

    def test_lifecycle_keeps_its_names(self) -> None:
        from decision_graph import lifecycle, reverts

        self.assertIs(lifecycle.revert_targets, refs.revert_targets)
        self.assertEqual(lifecycle.REVERT_EXTRACTOR, "commit_message_revert")
        self.assertEqual(reverts.EXTRACTORS, ("commit_message_revert", "pr_body_revert"))


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class GraphTest(unittest.TestCase):
    TOPIC = "zz-fixture-reverts frobnicate"

    def setUp(self) -> None:
        from decision_graph import db, threads

        self.conn = db.connect(DSN)
        c = self.conn
        c.execute("SET CONSTRAINTS ALL DEFERRED")
        self.repo = c.execute("INSERT INTO node (node_type, external_id, title) VALUES "
                              "('repository', 'o/rev', 'o/rev') RETURNING id").fetchone()["id"]
        day = lambda n: T0 + timedelta(days=n)  # noqa: E731
        self.day = day

        def node(t, ext, title, thread=None, repo=self.repo):
            return c.execute(
                "INSERT INTO node (node_type, external_id, repo_node_id, title, thread_key, url) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (t, ext, repo, title, thread, f"https://github.com/o/rev/{t}/{ext}")).fetchone()["id"]

        def edge(s, d, t, at=T0, extractor="t"):
            return c.execute(
                "INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, extractor, "
                "valid_from, observed_at) VALUES (%s, %s, %s, 'explicit', 'explicit', %s, %s, %s) "
                "RETURNING id", (s, d, t, extractor, at, at)).fetchone()["id"]

        def commit(sha, at, message, author=None):
            nid = node("commit", sha, message.splitlines()[0])
            c.execute("INSERT INTO commit (node_id, sha, message, committed_at) VALUES (%s, %s, %s, %s)",
                      (nid, sha, message, at))
            if author:
                edge(author, nid, "created", at)
            return nid

        def pr(num, title, merged=None, body=None, thread=None):
            nid = node("pull_request", str(num), title, thread)
            c.execute("INSERT INTO pull_request (node_id, number, state, merged_at, closed_at, body) "
                      "VALUES (%s, %s, 'closed', %s, %s, %s)", (nid, num, merged, merged or T0, body))
            return nid

        self.edge = edge
        alice = node("person", "zz-rev-alice", "zz-rev-alice", repo=None)
        k = threads.pr_key(self.repo, 10)
        self.issue = node("issue", "9", f"{self.TOPIC} issue", k)
        c.execute("INSERT INTO issue (node_id, number, state) VALUES (%s, 9, 'closed')", (self.issue,))
        self.pr10 = pr(10, f"{self.TOPIC} the change", merged=day(1), thread=k)
        self.a = commit(SHA["a"], day(1), f"{self.TOPIC} the change (#10)", alice)
        edge(self.pr10, self.a, "implements")
        self.d = node("decision", k, f"{self.TOPIC} decision", k)
        c.execute("INSERT INTO decision (node_id, status, summary) VALUES (%s, 'reconstructed', 's')",
                  (self.d,))
        edge(self.d, self.issue, "motivated_by")
        edge(self.d, self.pr10, "implemented_by")

        self.r = commit(SHA["b"], day(5), f'Revert "the change"\n\nThis reverts commit {SHA["a"]}.', alice)
        commit(SHA["c"], day(6), f"```\nThis reverts commit {SHA['a']}.\n```")          # fenced
        commit(SHA["d"], day(7), f"This reverts commit {SHA['a']}.")                     # side branch
        commit(SHA["e"], day(8), "This reverts commit " + "9" * 40 + ".")                # not in graph
        self.pr11 = pr(11, "Revert the change", merged=day(5), body="Reverts o/rev#10\n\nCI broke.")
        self.pr12 = pr(12, "Revert, not merged", body="Reverts o/rev#10")
        self.pr13 = pr(13, "Revert elsewhere", merged=day(5), body="Reverts other/rev#10")
        self.main = {SHA[x] for x in "abce"}

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    def current(self):
        return self.conn.execute(
            "SELECT src_node_id, dst_node_id, edge_type::text AS t, tag::text AS tag, extractor, source_ref "
            "FROM edge WHERE extractor IN ('commit_message_revert', 'pr_body_revert') "
            "AND valid_to IS NULL AND retracted_at IS NULL ORDER BY extractor").fetchall()

    def refresh(self, mainline="default"):
        from decision_graph import reverts

        return reverts.refresh(self.conn, self.repo, mainline=self.main if mainline == "default" else mainline)

    def test_edges_and_figures(self) -> None:
        stats = self.refresh()
        self.assertEqual([(r["src_node_id"], r["dst_node_id"], r["t"], r["tag"], r["extractor"])
                          for r in self.current()],
                         [(self.r, self.a, "supersedes", "explicit", "commit_message_revert"),
                          (self.pr11, self.pr10, "supersedes", "explicit", "pr_body_revert")])
        self.assertEqual((stats["trailers"], stats["not_on_default_branch"], stats["target_not_in_graph"]),
                         (3, 1, 1))  # the fenced one is not a trailer at all
        self.assertEqual((stats["pr_lines"], stats["pr_not_merged"], stats["edges"], stats["added"]),
                         (2, 1, 2, 2))
        again = self.refresh()
        self.assertEqual((again["added"], again["retracted"]), (0, 0))

    def test_without_a_clone_the_commit_form_is_left_alone(self) -> None:
        self.refresh()
        stats = self.refresh(mainline=None)
        self.assertEqual(stats["retracted"], 0)
        self.assertEqual(len(self.current()), 2)

    def test_a_revert_no_longer_derived_is_retracted_not_deleted(self) -> None:
        self.refresh()
        stats = self.refresh(mainline={SHA["a"]})  # the revert is no longer on the default branch
        self.assertEqual(stats["retracted"], 1)
        row = self.conn.execute(
            "SELECT retraction_reason FROM edge WHERE src_node_id = %s AND extractor = "
            "'commit_message_revert'", (self.r,)).fetchone()
        self.assertIn("no longer yields", row["retraction_reason"])
        self.assertEqual([r["extractor"] for r in self.current()], ["pr_body_revert"])

    def test_why_answer_says_reverted_by_and_lists_the_conflict(self) -> None:
        from decision_graph import conflicts, query, reasoning
        from decision_graph.reasoning import Mode

        self.refresh()
        answer = reasoning.reason(self.conn, self.a, Mode.WHY)
        self.assertTrue(answer.found)
        found = conflicts.detect(self.conn, answer)
        rev = [c for c in found if c["type"] == "reverted"]
        self.assertTrue(rev)
        self.assertFalse([c for c in found if c["type"] == "superseded"], "a revert is not 'superseded'")
        mine = next(c for c in rev if c["subject"]["node_id"] == self.a)
        self.assertEqual([s["node"]["node_id"] for s in mine["sides"]], [self.r, self.a])
        self.assertEqual(conflicts.line_for(mine["sides"][0]),
                         f"reverted by: commit {SHA['b'][:7]} on 2026-03-06 [explicit]")
        out = io.StringIO()
        query.render_answer(answer, conflicts=found, out=out)
        text = re.sub(r"\x1b\[[0-9;]*m", "", out.getvalue())
        self.assertIn("reverted by: commit bbbbbbb on 2026-03-06", text)
        steps = [s for p in answer.paths for s in p.steps if s.extractor == "commit_message_revert"]
        if steps:  # the walk crossed the revert edge itself: it reads as git says it
            self.assertIn("was reverted by", text)
        impact = reasoning.reason(self.conn, self.pr10, Mode.IMPACT)
        self.assertIn("reverted", {c["type"] for c in conflicts.detect(self.conn, impact)})

    def test_lifecycle_reads_the_edge(self) -> None:
        from decision_graph import lifecycle

        if self.conn.execute("SELECT to_regclass('public.decision_state_event') IS NULL AS m").fetchone()["m"]:
            self.skipTest("migration 0026 not applied")
        lifecycle.refresh(self.conn, self.repo, mainline=self.main)
        doc = lifecycle.for_decisions(self.conn, [self.d])[self.d]
        rev = [e for e in doc["events"] if e["state"] == "reversed"]
        self.assertEqual([(e["rule"], e["evidence"]["node_id"]) for e in rev], [("revert_trailer", self.r)])
        self.assertNotIn("superseded", [e["state"] for e in doc["events"]],
                         "the revert pull request's edge is Reversed's evidence, not Superseded's")
        # One source of truth: retract the edge and Reversed goes with it on the next pass.
        self.conn.execute("SELECT retract_edge(id, 'test') FROM edge WHERE extractor = "
                          "'commit_message_revert' AND src_node_id = %s", (self.r,))
        from decision_graph import reverts
        from unittest import mock

        with mock.patch.object(reverts, "refresh", return_value={"edges": 0}):
            lifecycle.refresh(self.conn, self.repo, mainline=self.main)
        doc = lifecycle.for_decisions(self.conn, [self.d])[self.d]
        self.assertNotIn("reversed", [e["state"] for e in doc["events"]])

    def test_prior_attempts_list_landed_then_reverted(self) -> None:
        from decision_graph import attempts, contract

        from tests.test_contract import SCHEMA, finished, validate

        self.refresh()
        found = attempts.find_attempts(self.conn, self.TOPIC, repo_node_id=self.repo, limit=20)
        a = next(x for x in found if x.candidate.node_id == self.pr10)
        self.assertEqual(a.ending, "reverted")
        self.assertEqual(sorted((r["by"]["node_id"], r["reverted"]["node_id"]) for r in a.reverted_by),
                         sorted([(self.r, self.a), (self.pr11, self.pr10)]))
        out = io.StringIO()
        attempts.render(self.TOPIC, [a], out=out)
        text = out.getvalue()
        self.assertIn("merged on 2026-03-02, then reverted:", text)
        self.assertIn(f"commit {SHA['a'][:7]} was reverted by commit {SHA['b'][:7]} on 2026-03-06", text)
        self.assertIn("pull request #10 was reverted by pull request #11 on 2026-03-06", text)
        doc = json.loads(contract.dumps(finished(attempts.document(self.TOPIC, [a]), {})))
        self.assertEqual(validate(doc, SCHEMA), [])
        self.assertEqual(doc["attempts"][0]["ending"], "reverted")

        # A revert of the revert is said, one level down, not hidden.
        back = self.conn.execute(
            "INSERT INTO node (node_type, external_id, repo_node_id, title) VALUES "
            "('commit', %s, %s, 'Reapply') RETURNING id", (SHA["f"], self.repo)).fetchone()["id"]
        self.conn.execute("INSERT INTO commit (node_id, sha, message, committed_at) VALUES (%s, %s, %s, %s)",
                          (back, SHA["f"], f"Reapply\n\nThis reverts commit {SHA['b']}.", self.day(9)))
        self.main.add(SHA["f"])
        self.refresh()
        a = attempts.reverted(self.conn, a.candidate)
        out = io.StringIO()
        attempts.render(self.TOPIC, [a], out=out)
        self.assertIn(f"that revert was itself reverted by commit {SHA['f'][:7]} on 2026-03-10", out.getvalue())

    def test_unmerged_and_unreverted_prs_are_not_reverted_attempts(self) -> None:
        from decision_graph import attempts, retrieval

        self.refresh()
        c = retrieval.Candidate(self.pr13, "pull_request", "13", "x", "fuzzy", 0.5)
        self.assertIsNone(attempts.reverted(self.conn, c))  # merged, nobody reverted it
        c = retrieval.Candidate(self.pr12, "pull_request", "12", "x", "fuzzy", 0.5)
        self.assertIsNone(attempts.reverted(self.conn, c))  # not merged: an ordinary attempt


if __name__ == "__main__":
    unittest.main()
