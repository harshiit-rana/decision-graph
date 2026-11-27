"""Decision drift (#158): later commits on the default branch to a Decision's files. A count only.

Standalone: the sentence, and the wording rule (no rendered sentence calls a Decision outdated).
Database-gated: the figure on a seeded graph, with the clone's HEAD set replaced by a fixed set.
"""

from __future__ import annotations

import os
import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from decision_graph import drift

DSN = os.environ.get("DATABASE_URL")
UTC = timezone.utc
T0 = datetime(2026, 1, 10, tzinfo=UTC)

# A verdict, not a count. None of these may appear in anything drift renders.
VERDICT = re.compile(r"outdated|obsolete|no longer|stale|superseded|undone|revert|may not|still appl|"
                     r"invalid|out of date", re.I)


def doc(later=3, files=2, by_others=0, others=()):
    return {"computed": True, "head": "a" * 40, "landed_at": T0, "files": files, "later_commits": later,
            "later_commits_by_other_decisions": by_others, "other_decisions": list(others),
            "caveat": drift.CAVEAT}


class SentenceTest(unittest.TestCase):
    def test_counts(self) -> None:
        self.assertEqual(drift.sentence(doc()),
                         "since it landed, its 2 files changed in 3 later commits on the default branch")
        self.assertEqual(drift.sentence(doc(later=1, files=1)),
                         "since it landed, its 1 file changed in 1 later commit on the default branch")
        self.assertEqual(drift.sentence(doc(later=0, files=1)),
                         "since it landed, its 1 file has not changed on the default branch")
        self.assertEqual(drift.sentence(doc(later=0, files=4)),
                         "since it landed, none of its 4 files changed on the default branch")

    def test_other_decisions_are_named_by_what_they_are_credited_to(self) -> None:
        others = [{"node_id": i, "commits": 1, "credited": f"implemented by PR #{i}, merged 2026-02-0{i}"}
                  for i in range(1, 6)]
        said = drift.sentence(doc(later=9, by_others=5, others=others))
        self.assertIn("5 of them by other Decisions (PR #1, merged 2026-02-01; PR #2, merged 2026-02-02; "
                      "PR #3, merged 2026-02-03 and 2 more)", said)

    def test_not_computed_says_nothing_in_text(self) -> None:
        self.assertIsNone(drift.sentence({"computed": False, "reason": "no_clone", "detail": "x"}))
        self.assertIsNone(drift.sentence(None))

    def test_no_sentence_is_a_verdict(self) -> None:
        cases = [doc(), doc(later=0), doc(later=500, files=90, by_others=40,
                                          others=[{"node_id": 1, "commits": 40, "credited": None}])]
        for d in cases:
            self.assertIsNone(VERDICT.search(drift.sentence(d)), drift.sentence(d))
        # The caveat names the inference only to refuse it.
        self.assertIn("does not say the Decision is outdated", drift.CAVEAT)


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class GraphTest(unittest.TestCase):
    def setUp(self) -> None:
        from decision_graph import db

        self.conn = db.connect(DSN)
        self.conn.execute("SET CONSTRAINTS ALL DEFERRED")
        c = self.conn
        self.repo = c.execute("INSERT INTO node (node_type, external_id, title) VALUES "
                              "('repository', 'o/drift', 'o/drift') RETURNING id").fetchone()["id"]
        self.n = 0

        def node(t, ext):
            return c.execute("INSERT INTO node (node_type, external_id, repo_node_id, title) VALUES "
                             "(%s, %s, %s, %s) RETURNING id", (t, ext, self.repo, ext)).fetchone()["id"]

        def edge(s, d, t):
            c.execute("INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, extractor, "
                      "valid_from, observed_at) VALUES (%s, %s, %s, 'explicit', 'explicit', 't', %s, %s)",
                      (s, d, t, T0, T0))

        def commit(sha, at, *files):
            nid = node("commit", sha)
            c.execute("INSERT INTO commit (node_id, sha, message, committed_at) VALUES (%s, %s, 'm', %s)",
                      (nid, sha, at))
            for f in files:
                edge(nid, f, "modifies")
            return nid

        def pr(num, merged):
            nid = node("pull_request", str(num))
            c.execute("INSERT INTO pull_request (node_id, number, state, merged_at) VALUES (%s, %s, 'closed', %s)",
                      (nid, num, merged))
            return nid

        def decision(key, implementer):
            nid = node("decision", key)
            c.execute("INSERT INTO decision (node_id, status, summary) VALUES (%s, 'reconstructed', 's')", (nid,))
            edge(nid, implementer, "implemented_by")
            return nid

        f1, f2, other = node("file", "a.py"), node("file", "b.py"), node("file", "c.py")
        pr1, pr2 = pr(1, T0), pr(2, T0 + timedelta(days=5))
        own = commit("1" * 40, T0 - timedelta(hours=1), f1, f2)
        edge(pr1, own, "implements")
        squash = commit("2" * 40, T0, f1)            # the squash on main, naming the PR
        edge(squash, pr1, "references")
        commit("0" * 40, T0 - timedelta(days=3), f1)  # before it landed: not later
        commit("3" * 40, T0 + timedelta(days=1), f2)  # later, on main
        theirs = commit("4" * 40, T0 + timedelta(days=5), f1)
        edge(pr2, theirs, "implements")               # later, on main, another Decision's
        commit("5" * 40, T0 + timedelta(days=2), f1)  # later but only on an unmerged branch
        commit("6" * 40, T0 + timedelta(days=2), other)  # later, on main, an unrelated file
        # "Merge branch 'main' into feature" in PR 1's own list: main's work, not PR 1's files.
        branch_merge = commit("7" * 40, T0 - timedelta(minutes=30), other)
        edge(pr1, branch_merge, "implements")
        # A merge on main touching a.py: its changes are counted in the commits it merges.
        main_merge = commit("8" * 40, T0 + timedelta(days=3), f1)
        for m in (branch_merge, main_merge):
            c.execute("INSERT INTO commit_files (commit_node_id, outcome, parents, files) "
                      "VALUES (%s, 'extracted', 2, 1)", (m,))
        self.d1 = decision("k1", pr1)
        self.d2 = decision("k2", pr2)
        self.main = {s * 40 for s in "0123468"}

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    def figures(self):
        with mock.patch.object(drift, "mainline", return_value=(self.main, {"head": "f" * 40})):
            return drift.for_decisions(self.conn, [self.d1, self.d2])

    def test_the_figure(self) -> None:
        got = self.figures()[self.d1]
        self.assertEqual((got["computed"], got["files"], got["later_commits"],
                          got["later_commits_by_other_decisions"]), (True, 2, 2, 1))
        self.assertEqual([o["node_id"] for o in got["other_decisions"]], [self.d2])
        self.assertEqual(got["landed_at"], T0)

    def test_no_clone_is_not_computed(self) -> None:
        got = drift.for_decisions(self.conn, [self.d1])[self.d1]  # 'o/drift' has no clone
        self.assertEqual((got["computed"], got["reason"]), (False, "no_clone"))

    def test_the_json_validates(self) -> None:
        import json

        from decision_graph import contract
        from tests.test_contract import SCHEMA, validate

        for d in self.figures().values():
            wrapped = {"$defs": SCHEMA["$defs"], "$ref": "#/$defs/drift"}
            self.assertEqual(validate(json.loads(contract.dumps(d)), wrapped), [])
