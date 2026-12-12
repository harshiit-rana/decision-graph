"""Where the record explains nothing (#186): a `dg report` section.

The fixture is `test_path_query`'s repository: one file touched by commits of every attribution
(own thread, through another thread, inferred only, none), files touched only by a commit with no
Decision, and a hostile file name. Added here: an identical-content rename, so a renamed file's
row has to count the commits under its old path, as `dg query --path` does.

Acceptance criteria: the counts reconcile with `dg query --path` (every file and directory, not
only three sampled), and the rule is printed beside the table.
"""

from __future__ import annotations

import unittest

from decision_graph import path_query, report, unexplained
from tests.test_path_query import DSN, ESC, PathFixture

KEYS = ("commits", "with_decision", "only_through_other_thread", "only_inferred",
        "without_decision")


def path_counts(r) -> tuple[int, ...]:
    c = path_query.coverage_counts(r)
    return (c["commits_touching"], c["with_decision"], c["only_through_other_thread"],
            c["only_inferred"], c["without_decision"])


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class UnexplainedTest(PathFixture):
    def seed(self) -> None:
        super().seed()
        # lib/old.py is written in thread 100 (a Decision), renamed with identical content to
        # lib/new.py by a bare commit, then changed again by another bare commit.
        old, new = self.file("lib/old.py"), self.file("lib/new.py")
        write = self.commit("f" * 40, "write old", "2026-02-01", thread=self.key(100))
        pr_a = self.conn.execute(
            "SELECT id FROM node WHERE repo_node_id = %s AND node_type = 'pull_request' "
            "AND external_id = '101'", (self.repo,)).fetchone()["id"]
        self.edge(pr_a, write, "implements")
        self.touch(write, old, "added")
        move = self.commit("1" * 40, "move it", "2026-02-10")
        self.touch(move, old, "deleted")
        self.touch(move, new, "added")
        rename = self.edge(new, old, "renamed_from")
        self.conn.execute("INSERT INTO file_rename (edge_id, commit_node_id, renamed_at) "
                          "VALUES (%s, %s, '2026-02-10')", (rename, move))
        later = self.commit("2" * 40, "change it", "2026-02-20")
        self.touch(later, new)
        for c in (write, move, later):
            self.conn.execute("INSERT INTO commit_files (commit_node_id, outcome, parents, files) "
                              "VALUES (%s, 'extracted', 1, 1)", (c,))

    def collect(self, **kw):
        return unexplained.collect(self.conn, self.repo, limit=kw.pop("limit", 100), **kw)

    # -- reconciliation ------------------------------------------------------------------------

    def test_every_row_reconciles_with_dg_query_path(self) -> None:
        got = self.collect()
        self.assertTrue(got["computed"])
        rows = got["files"] + got["directories"]
        self.assertGreaterEqual(len(got["files"]), 7)
        for row in rows:
            with self.subTest(path=row["path"]):
                r = self.run_query(row["path"])
                self.assertEqual(tuple(row[k] for k in KEYS), path_counts(r))

    def test_the_mixed_file_and_the_renamed_file(self) -> None:
        rows = {r["path"]: r for r in self.collect()["files"]}
        self.assertEqual(tuple(rows["src/app.py"][k] for k in KEYS), (4, 1, 1, 1, 1))
        # Three commits: the write under the old path (own thread), the move and the later change.
        self.assertEqual(tuple(rows["lib/new.py"][k] for k in KEYS), (3, 1, 0, 0, 2))
        # Renames are followed both ways, as `dg query --path lib/old.py` follows them.
        self.assertEqual(tuple(rows["lib/old.py"][k] for k in KEYS), (3, 1, 0, 0, 2))

    def test_a_directory_counts_each_commit_once(self) -> None:
        dirs = {r["path"]: r for r in self.collect()["directories"]}
        # src/: own, other, guess, bare (bare touched three files under src/, counted once).
        self.assertEqual(tuple(dirs["src/"][k] for k in KEYS), (4, 1, 1, 1, 1))

    def test_ranked_by_commits_without_a_decision_then_commits_then_path(self) -> None:
        files = self.collect()["files"]
        keys = [(-r["without_decision"], -r["commits"], r["path"]) for r in files]
        self.assertEqual(keys, sorted(keys))

    def test_the_limit_keeps_the_totals(self) -> None:
        got = self.collect(limit=2)
        self.assertEqual(len(got["files"]), 2)
        self.assertGreater(got["files_total"], 2)
        self.assertEqual(got["commits_without_decision"], self.collect()["commits_without_decision"])

    def test_no_complete_file_pass_is_not_computed(self) -> None:
        self.conn.execute("DELETE FROM file_ingestion_pass WHERE repo_node_id = %s", (self.repo,))
        got = self.collect()
        self.assertFalse(got["computed"])
        self.assertIn("#148", got["detail"])
        html = report._unexplained_html(got)
        self.assertIn("Not computed", html)

    # -- the page --------------------------------------------------------------------------------

    def test_the_rule_is_printed_beside_the_table(self) -> None:
        html = report._unexplained_html(self.collect())
        self.assertIn("Where the record explains nothing", html)
        rule_at = html.index("<strong>Rule.</strong>")
        self.assertLess(rule_at, html.index("<table>"))
        self.assertIn("not that there was no reason", html)
        self.assertIn("dg query --path", html)

    def test_no_people_and_no_raw_repository_text(self) -> None:
        html = report._unexplained_html(self.collect())
        self.assertNotIn(ESC, html)
        self.assertIn("red.md", html)
        for word in ("author", "login", "by @"):
            self.assertNotIn(word, html.lower())

    def test_the_report_collects_it(self) -> None:
        data = report.collect(self.conn, self.repo)
        self.assertTrue(data["unexplained"]["computed"])
        self.assertIn("Where the record explains nothing", report.render_html(data, "o/pathfix"))


if __name__ == "__main__":
    unittest.main()
