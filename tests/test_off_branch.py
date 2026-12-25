"""Commits that never reached the default branch are kept out of file-level counts (#219).

The fixture is `test_path_query`'s repository. The clone's HEAD is replaced by a fixed set of
shas: the own-thread commit (a) and the bare one (d) are on the default branch; the commit that
reaches a Decision only through another thread (b) and the inferred-only one (c) are on pull
request branches that never merged. One more file is touched only by an off-branch commit.
"""

from __future__ import annotations

import io
import unittest
from unittest import mock

from decision_graph import drift, path_query, unexplained
from tests.test_path_query import DSN, PathFixture

ON = {"a" * 40, "d" * 40}


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class OffBranchTest(PathFixture):
    def seed(self) -> None:
        super().seed()
        only = self.file("src/never_merged.py")
        c = self.commit("9" * 40, "on a branch that never merged", "2026-06-05")
        self.touch(c, only, "added")
        self.conn.execute("INSERT INTO commit_files (commit_node_id, outcome, parents, files) "
                          "VALUES (%s, 'extracted', 1, 1)", (c,))

    def patched(self):
        return mock.patch.object(drift, "mainline", return_value=(ON, {"head": "f" * 40}))

    def test_off_branch_commits_leave_every_count_and_are_counted_apart(self) -> None:
        with self.patched():
            r = self.run_query("src/app.py")
        c = path_query.coverage_counts(r)
        self.assertEqual((c["commits_touching"], c["with_decision"], c["only_through_other_thread"],
                          c["only_inferred"], c["without_decision"]), (2, 1, 0, 0, 1))
        self.assertEqual((c["default_branch_checked"], c["commits_off_default_branch"],
                          c["off_default_branch_reaching_a_decision"]), (True, 2, 2))
        self.assertEqual([g.attribution for g in r.groups], ["own_thread"])
        self.assertIn("Not counted: 2 commits on pull request branches that never reached the "
                      "default branch (unmerged, or squashed or rebased into another commit); 2 of "
                      "them reach a Decision.", path_query.coverage_statement(r))

    def test_a_path_only_on_unmerged_branches_is_its_own_refusal(self) -> None:
        with self.patched():
            r = self.run_query("src/never_merged.py")
            out = io.StringIO()
            path_query.render_text(self.conn, r, list_all=False, out=out)
        self.assertEqual(r.refusal, "only_off_default_branch")
        self.assertEqual(path_query.exit_code(r), 0)  # the history holds the path
        self.assertIsNone(path_query.lifecycle(r))     # no event on the default branch
        self.assertIn("Only on pull request branches that never reached the default branch",
                      out.getvalue())
        self.assertNotIn("Commits touched this path, but none of them reaches", out.getvalue())

    def test_no_clone_keeps_every_commit_and_says_it_was_not_checked(self) -> None:
        r = self.run_query("src/app.py")  # 'o/pathfix' has no clone
        c = path_query.coverage_counts(r)
        self.assertEqual((c["commits_touching"], c["default_branch_checked"],
                          c["commits_off_default_branch"]), (4, False, 0))
        self.assertTrue(any(line.startswith("Not checked against the default branch")
                            for line in path_query.coverage_statement(r)))

    def test_the_report_uses_the_same_rule(self) -> None:
        with self.patched():
            got = unexplained.collect(self.conn, self.repo, limit=100)
            rows = {x["path"]: x for x in got["files"]}
            for path, row in rows.items():
                c = path_query.coverage_counts(self.run_query(path))
                with self.subTest(path=path):
                    self.assertEqual(row["commits"], c["commits_touching"])
                    self.assertEqual(row["with_decision"], c["with_decision"])
        self.assertNotIn("src/never_merged.py", rows)
        self.assertEqual((got["default_branch_checked"], got["commits_off_default_branch"]), (True, 3))

    def test_the_document_validates(self) -> None:
        import json

        from decision_graph import contract, query
        from tests.test_contract import SCHEMA, validate

        with self.patched():
            for path in ("src/app.py", "src/never_merged.py"):
                doc, _code = query.path_document(self.conn, path, repo_node_id=self.repo, depth=3,
                                                 max_paths=None, list_all=False, quotes="all")
                with self.subTest(path=path):
                    self.assertEqual(validate(json.loads(contract.dumps(doc)), SCHEMA), [])
