"""Files each commit changed (#148, ADR 0005): the schema, and that it changes no existing answer.

The pure checks run anywhere. The schema checks need only DATABASE_URL and roll back.
"""

from __future__ import annotations

import os
import unittest

import psycopg

from decision_graph import reasoning

DSN = os.environ.get("DATABASE_URL")


class NoWalkReadsModifiesTest(unittest.TestCase):
    """#148's acceptance: the 18 answers stay the same because no walk follows `modifies`."""

    def test_neither_edge_set_lists_it(self) -> None:
        for mode, edges in reasoning.MODE_EDGES.items():
            with self.subTest(mode=mode):
                self.assertNotIn("modifies", edges)


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class FileSchemaTest(unittest.TestCase):
    def setUp(self) -> None:
        from decision_graph import db

        self.conn = db.connect(DSN)
        self.repo = self.conn.execute(
            "INSERT INTO node (node_type, external_id) VALUES ('repository', %s) RETURNING id",
            (f"zz-files-{id(self)}",)).fetchone()["id"]

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    def node(self, node_type: str, external_id: str, title: str | None = None) -> int:
        return self.conn.execute(
            "INSERT INTO node (node_type, repo_node_id, external_id, title) VALUES (%s, %s, %s, %s) "
            "RETURNING id", (node_type, self.repo, external_id, title)).fetchone()["id"]

    def file(self, path: str) -> int:
        nid = self.node("file", path, path)
        self.conn.execute("INSERT INTO file (node_id, path) VALUES (%s, %s)", (nid, path))
        return nid

    def edge(self, src: int, dst: int, edge_type: str) -> int:
        from decision_graph import db

        edge_id, _ = db.upsert_explicit_edge(self.conn, src=src, dst=dst, edge_type=edge_type,
                                             extractor="test", source_ref="x")
        return edge_id

    def test_a_file_row_needs_a_file_node(self) -> None:
        issue = self.node("issue", "1")
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            self.conn.execute("INSERT INTO file (node_id, path) VALUES (%s, 'a.py')", (issue,))

    def test_a_change_describes_a_modifies_edge_only(self) -> None:
        commit = self.node("commit", "a" * 40)
        path = self.file("src/app.py")
        modifies = self.edge(commit, path, "modifies")
        self.conn.execute("INSERT INTO file_change (edge_id, change) VALUES (%s, 'added')", (modifies,))
        other = self.edge(commit, self.node("issue", "2"), "references")
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute("INSERT INTO file_change (edge_id, change) VALUES (%s, 'added')", (other,))

    def test_renamed_is_not_a_change_yet(self) -> None:
        # Rename detection is #149's; until then a rename must not be claimable.
        commit = self.node("commit", "b" * 40)
        modifies = self.edge(commit, self.file("new.py"), "modifies")
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute("INSERT INTO file_change (edge_id, change) VALUES (%s, 'renamed')", (modifies,))

    def test_a_commit_not_in_the_clone_claims_no_files(self) -> None:
        commit = self.node("commit", "c" * 40)
        self.conn.execute("INSERT INTO commit (node_id, sha) VALUES (%s, %s)", (commit, "c" * 40))
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute(
                "INSERT INTO commit_files (commit_node_id, outcome, files) VALUES (%s, 'not_in_clone', 3)",
                (commit,))

    def test_a_failed_pass_says_why(self) -> None:
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute(
                "INSERT INTO file_ingestion_pass (repo_node_id, outcome) VALUES (%s, 'clone_failed')",
                (self.repo,))

    def test_retrieval_with_no_type_never_starts_from_a_file(self) -> None:
        from decision_graph import retrieval

        self.file("src/flask/app.py")
        issue = self.node("issue", "77", "src/flask/app.py is slow")
        got = retrieval.find_candidates(self.conn, "src/flask/app.py", repo_node_id=self.repo)
        self.assertEqual([c.node_type for c in got], ["issue"])
        self.assertEqual(got[0].node_id, issue)
        named = retrieval.find_candidates(self.conn, "src/flask/app.py", repo_node_id=self.repo,
                                          node_types=("file",))
        self.assertEqual([c.node_type for c in named], ["file"])


if __name__ == "__main__":
    unittest.main()
