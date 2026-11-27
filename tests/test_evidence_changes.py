"""Evidence that changed after ingestion is flagged, never rewritten (#180).

Standalone: hashing, labelling a JSON document, the text line, and the HEAD check against a real
git fixture (present, deleted, moved through a recorded rename, no clone). Database-gated: an
edited body keeps its original and is flagged in a `dg query` JSON answer.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from decision_graph import evidence_changes as ec

DSN = os.environ.get("DATABASE_URL")
UTC = timezone.utc
NOW = datetime.now(UTC)


class StandaloneTest(unittest.TestCase):
    def test_hash(self) -> None:
        self.assertEqual(ec.sha256(None), ec.sha256(""))
        self.assertNotEqual(ec.sha256("a"), ec.sha256("b"))
        self.assertRegex(ec.sha256("x"), r"^[0-9a-f]{64}$")

    def test_label_marks_only_changed_nodes(self) -> None:
        change = ec.BodyChange(2, NOW - timedelta(days=2), NOW, NOW - timedelta(days=3))
        doc = {"paths": [{"steps": [{"node_id": 7, "type": "issue"}, {"node_id": 8, "type": "pull_request"}]}],
               "start": {"node_id": 7, "type": "issue"}, "count": {"node_id": 7}}
        ec.label(doc, {7: change})
        self.assertEqual(doc["start"]["evidence_changed"]["flag"], ec.CHANGED)
        self.assertEqual(doc["paths"][0]["steps"][0]["evidence_changed"]["revisions"], 2)
        self.assertNotIn("evidence_changed", doc["paths"][0]["steps"][1])
        self.assertNotIn("evidence_changed", doc["count"])  # not a node document

    def test_text_line(self) -> None:
        change = ec.BodyChange(1, NOW, datetime(2026, 3, 2, tzinfo=UTC), datetime(2026, 3, 1, tzinfo=UTC))
        [line] = ec.text_lines({7: change}, {7: "issue #7"})
        self.assertEqual(line, "issue #7: body changed since ingestion (edited 2026-03-01, noticed "
                               "2026-03-02); the original is kept")


@unittest.skipUnless(shutil.which("git"), "git not installed")
class HeadCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        work = self.tmp / "work"
        work.mkdir()

        def git(*a):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@x", "-C", str(work), *a],
                           check=True, capture_output=True)

        git("init", "-q", "-b", "main")
        for name in ("keep.py", "gone.py", "old.py", "a b[1].py"):
            (work / name).write_text(name + "\n", encoding="utf-8")
        git("add", "-A")
        git("commit", "-q", "-m", "one")
        git("rm", "-q", "gone.py")
        git("mv", "old.py", "new.py")
        git("commit", "-q", "-m", "two")
        self.bare = self.tmp / "clone.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(work), str(self.bare)], check=True,
                       capture_output=True)

    def test_statuses(self) -> None:
        check = ec.head_check(self.bare, ["keep.py", "gone.py", "old.py", "a b[1].py"],
                              {"old.py": ["new.py"], "gone.py": ["never-existed.py"]})
        self.assertTrue(check["checked"])
        got = {s.path: (s.status, s.moved_to) for s in check["files"]}
        self.assertEqual(got, {"keep.py": (ec.PRESENT, None), "gone.py": (ec.DELETED, None),
                               "old.py": (ec.MOVED, "new.py"), "a b[1].py": (ec.PRESENT, None)})
        doc = ec.head_doc(check)
        self.assertEqual(doc["present"], 2)
        self.assertEqual(doc["changed"], [{"path": "gone.py", "flag": ec.DELETED, "moved_to": None},
                                          {"path": "old.py", "flag": ec.MOVED, "moved_to": "new.py"}])
        self.assertRegex(doc["head"], r"^[0-9a-f]{40}$")

    def test_no_clone_is_not_checked(self) -> None:
        doc = ec.head_doc(ec.head_check(self.tmp / "absent", ["x"], {}))
        self.assertEqual((doc["checked"], doc["reason"]), (False, "no_clone"))

    def test_an_unreadable_clone_is_not_checked(self) -> None:
        junk = self.tmp / "junk"
        junk.mkdir()
        doc = ec.head_doc(ec.head_check(junk, ["x"], {}))
        self.assertEqual((doc["checked"], doc["reason"]), (False, "clone_unreadable"))


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class EditedBodyTest(unittest.TestCase):
    REPO = "o/evchange"

    def setUp(self) -> None:
        from decision_graph import db, extractors
        from decision_graph.config import Settings

        self.conn = db.connect(DSN)
        self.conn.execute("SET CONSTRAINTS ALL DEFERRED")
        self.repo = self.conn.execute(
            "INSERT INTO node (node_type, external_id, title) VALUES ('repository', %s, %s) RETURNING id",
            (self.REPO, self.REPO)).fetchone()["id"]
        self.ctx = extractors.Context(conn=self.conn, client=None,  # type: ignore[arg-type]
                                      settings=Settings(database_url=DSN, github_token="x", target_repo=self.REPO),
                                      repo_node_id=self.repo)
        self.extractors = extractors

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    def payload(self, body: str, updated: datetime) -> dict:
        return {"number": 995501, "node_id": "I_x", "title": "a fixture issue", "html_url": "https://x/issues/1",
                "state": "open", "body": body, "created_at": (NOW - timedelta(days=9)).isoformat(),
                "updated_at": updated.isoformat(), "user": None}

    def test_an_edit_keeps_the_original_and_flags_the_answer(self) -> None:
        from decision_graph import query

        first, edited = NOW - timedelta(days=5), NOW - timedelta(days=1)
        node = self.extractors.extract_issue_or_pr(self.ctx, self.payload("the original text", first))
        self.extractors.extract_issue_or_pr(self.ctx, self.payload("the original text", first + timedelta(hours=1)))
        self.assertEqual(ec.original_bodies(self.conn, node), [], "an unchanged body is no revision")
        self.extractors.extract_issue_or_pr(self.ctx, self.payload("rewritten later", edited))

        [rev] = ec.original_bodies(self.conn, node)
        self.assertEqual(rev["old_body"], "the original text")
        self.assertEqual(rev["old_sha256"], ec.sha256("the original text"))
        self.assertEqual(rev["new_sha256"], ec.sha256("rewritten later"))
        self.assertEqual(rev["source_updated_at"], edited)
        self.assertEqual(self.conn.execute("SELECT body FROM issue WHERE node_id = %s", (node,)).fetchone()["body"],
                         "rewritten later", "the current text is still the repository's")

        doc, _ = query.json_document(self.conn, query="#995501", mode="why", depth=3, as_of=None, as_recorded=None,
                                     max_paths=None, limit=5, answer_all=False, quotes="all",
                                     repo_node_id=self.repo)
        self.assertEqual(doc["results"][0]["start"]["evidence_changed"]["flag"], ec.CHANGED)
        self.assertEqual(doc["results"][0]["start"]["evidence_changed"]["revisions"], 1)
        from tests.test_contract import SCHEMA, validate  # the published schema accepts the flag

        import json

        from decision_graph import contract

        self.assertEqual(validate(json.loads(contract.dumps(doc)), SCHEMA), [])

        import io

        from decision_graph.reasoning import Answer, Mode

        out = io.StringIO()
        query._print_changed_evidence(self.conn, Answer(Mode.WHY, node, [], False, "x"), node, out=out)
        self.assertIn("issue #995501: body changed since ingestion", out.getvalue())
        self.assertIn("the original is kept", out.getvalue())
