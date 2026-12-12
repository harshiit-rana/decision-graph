"""File lifecycle in `dg query --path` (roadmap A, file-level intelligence).

When a file was created, renamed, deleted or added again, by which commit, and what Decision (if
any) that commit reaches. Read from the change git recorded on each `modifies` edge and from the
recorded renames; nothing inferred. The fixture is `test_path_query`'s repository, plus:
- `lib/old.py` added in thread 100 (a Decision), renamed with identical content to `lib/new.py`;
- `src/gone.py` added, deleted, then added again, by commits with no Decision.
"""

from __future__ import annotations

import io
import json
import unittest

from decision_graph import contract, path_query
from tests.test_contract import SCHEMA, validate
from tests.test_path_query import DSN, ESC, PathFixture


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class FileLifecycleTest(PathFixture):
    def seed(self) -> None:
        super().seed()
        pr_a = self.conn.execute(
            "SELECT id FROM node WHERE repo_node_id = %s AND node_type = 'pull_request' "
            "AND external_id = '101'", (self.repo,)).fetchone()["id"]
        old, new = self.file("lib/old.py"), self.file("lib/new.py")
        self.write = self.commit("f" * 40, "write old", "2026-02-01", thread=self.key(100))
        self.edge(pr_a, self.write, "implements")
        self.touch(self.write, old, "added")
        self.move = self.commit("1" * 40, "move it", "2026-02-10")
        self.touch(self.move, old, "deleted")
        self.touch(self.move, new, "added")
        rename = self.edge(new, old, "renamed_from")
        self.conn.execute("INSERT INTO file_rename (edge_id, commit_node_id, renamed_at) "
                          "VALUES (%s, %s, '2026-02-10')", (rename, self.move))
        gone = self.file("src/gone.py")
        made = self.commit("3" * 40, "add gone", "2026-01-10")
        self.touch(made, gone, "added")
        removed = self.commit("4" * 40, "remove gone", "2026-01-20")
        self.touch(removed, gone, "deleted")
        back = self.commit("5" * 40, "bring gone back", "2026-01-30")
        self.touch(back, gone, "added")
        for c in (self.write, self.move, made, removed, back):
            self.conn.execute("INSERT INTO commit_files (commit_node_id, outcome, parents, files) "
                              "VALUES (%s, 'extracted', 1, 1)", (c,))

    def life(self, path):
        doc, _ = self.json_doc(path)
        doc = json.loads(contract.dumps(doc))
        self.assertEqual(validate(doc, SCHEMA), [])
        return doc["lifecycle"], doc

    def text(self, path) -> str:
        out = io.StringIO()
        path_query.render_text(self.conn, self.run_query(path), list_all=False, out=out)
        return out.getvalue()

    # -- created ---------------------------------------------------------------------------------

    def test_a_file_created_in_a_decisions_thread_names_that_decision(self) -> None:
        life, _ = self.life("src/helpers.py")
        self.assertTrue(life["created_in_window"])
        [added] = life["events"]
        self.assertEqual((added["event"], added["attribution"]), ("added", "own_thread"))
        self.assertEqual(added["reached_decision_node_id"], [self.dec_a])
        self.assertEqual(added["commit"]["external_id"], "a" * 40)
        text = self.text("src/helpers.py")
        self.assertIn("Created in the window, on 2026-03-01.", text)
        self.assertIn("→ decision: make the app configurable", text)

    def test_a_file_whose_oldest_change_modifies_it_was_created_before_the_window(self) -> None:
        life, doc = self.life("src/app.py")
        self.assertFalse(life["created_in_window"])
        self.assertEqual(life["events"], [])
        self.assertIn("Created before the window", life["statement"][0])
        self.assertIn("created_before_window", [g["code"] for g in doc["gaps"]])

    # -- deleted, added again ---------------------------------------------------------------------

    def test_deleted_by_a_commit_with_no_decision(self) -> None:
        life, _ = self.life(f"docs/{ESC}[31mred.md")
        [deleted] = life["events"]
        self.assertEqual((deleted["event"], deleted["attribution"]), ("deleted", None))
        self.assertEqual(deleted["reached_decision_node_id"], [])
        # The only change the graph holds is the deletion: it was not created in the window.
        self.assertFalse(life["created_in_window"])
        text = self.text(f"docs/{ESC}[31mred.md")
        self.assertIn("(no Decision)", text)
        self.assertNotIn(ESC, text)

    def test_added_deleted_and_added_again(self) -> None:
        life, _ = self.life("src/gone.py")
        self.assertEqual([e["event"] for e in life["events"]], ["added", "deleted", "added"])
        self.assertTrue(life["created_in_window"])
        self.assertEqual(life["statement"], ["Created in the window, on 2026-01-10.",
                                             "Deleted 1 time, added again 1 time."])

    # -- renamed ---------------------------------------------------------------------------------

    def test_a_rename_is_one_event_not_a_deletion_and_a_creation(self) -> None:
        for path in ("lib/new.py", "lib/old.py"):
            with self.subTest(path=path):
                life, _ = self.life(path)
                self.assertEqual([e["event"] for e in life["events"]], ["added", "renamed"])
                added, renamed = life["events"]
                self.assertEqual(added["attribution"], "own_thread")
                self.assertTrue(life["created_in_window"])
                self.assertEqual(renamed["commit"]["external_id"], "1" * 40)
                self.assertIsNotNone(renamed["old_file_node_id"])
                self.assertEqual(life["statement"][-1], "Renamed 1 time with identical content.")
        self.assertIn("from lib/old.py", self.text("lib/new.py"))

    # -- not a file ------------------------------------------------------------------------------

    def test_a_directory_or_a_refusal_has_no_lifecycle(self) -> None:
        for path in ("src", "lib/", "src/nope.py"):
            with self.subTest(path=path):
                life, _ = self.life(path)
                self.assertIsNone(life)
        self.assertNotIn("Lifecycle", self.text("src"))

    def test_decisions_carry_their_oldest_touch(self) -> None:
        _, doc = self.life("lib/new.py")
        [g] = doc["decisions"]
        self.assertEqual(g["oldest_touch_at"][:10], "2026-02-01")


if __name__ == "__main__":
    unittest.main()
