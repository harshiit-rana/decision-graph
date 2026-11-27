"""Line-level why (#179): git blame in the caller's checkout, then the commit's own Why answer."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from decision_graph import line_query

DSN = os.environ.get("DATABASE_URL")


class ArgumentTest(unittest.TestCase):
    def test_file_colon_line(self) -> None:
        self.assertEqual(line_query.parse_spec("src/app.py:12", None), ("src/app.py", 12))
        self.assertIsNone(line_query.parse_spec("src/app.py", None))
        self.assertIsNone(line_query.parse_spec("src/app.py:", None))
        # With --line the path is literal, colon and all.
        self.assertEqual(line_query.parse_spec("odd:7", 3), ("odd:7", 3))
        with self.assertRaises(line_query.LineError):
            line_query.parse_spec("src/app.py:0", None)

    def test_the_path_stays_inside_the_checkout(self) -> None:
        for bad in ("/etc/passwd", "../outside.py", "src/../../x", "C:/Windows/win.ini", ".", ".."):
            with self.subTest(path=bad), self.assertRaises(line_query.LineError):
                line_query.confine(bad)
        self.assertEqual(line_query.confine("./src//app.py"), "src/app.py")
        self.assertEqual(line_query.confine("src/a/../app.py"), "src/app.py")

    def test_not_a_checkout_is_said(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(line_query.LineError, "--checkout"):
            line_query.blame(tmp, "app.py", 1)


def _git(cwd: Path, *args: str, when: int | None = None) -> str:
    env = dict(os.environ)
    if when is not None:
        stamp = f"{1_700_000_000 + when * 3600} +0000"
        env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
    return subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "user.name=t", "-c", "user.email=t@t",
                           "-c", "init.defaultBranch=main", *args], cwd=cwd, capture_output=True,
                          text=True, check=True, env=env).stdout.strip()


@unittest.skipUnless(shutil.which("git"), "git not installed")
class BlameTest(unittest.TestCase):
    """The repository: who last changed each line, as -w, -M and ignore-revs see it."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        src = cls.src = Path(cls.tmp.name) / "checkout"
        src.mkdir()
        _git(src, "init", "-q")
        cls.shas = {}

        def commit(key, files, hour):
            for name, text in files.items():
                (src / name).parent.mkdir(parents=True, exist_ok=True)
                (src / name).write_text(text, encoding="utf-8", newline="\n")
                _git(src, "add", name)
            _git(src, "commit", "-q", "-m", key, when=hour)
            cls.shas[key] = _git(src, "rev-parse", "HEAD")

        commit("add app", {"src/app.py": "one\ntwo\nthree\n"}, 1)
        commit("fix: make it configurable (#101)", {"src/app.py": "one\nTWO configurable\nthree\n"}, 2)
        commit("not ingested", {"src/app.py": "one\nTWO configurable\nthree, later\n"}, 3)
        commit("whitespace only", {"src/app.py": "one\nTWO   configurable\nthree, later\n"}, 4)
        commit("reformat", {"src/app.py": "ONE\nTWO   configurable\nthree, later\n"}, 5)
        commit("ignore the reformat", {".git-blame-ignore-revs": cls.shas["reformat"] + "\n"}, 6)
        (src / "src" / "app.py").write_text("uncommitted\n", encoding="utf-8")  # HEAD is what's read

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def blame(self, path, line):
        return line_query.blame(self.src, path, line)

    def test_whitespace_moves_and_ignored_revisions(self) -> None:
        self.assertEqual(self.blame("src/app.py", 2).sha, self.shas["fix: make it configurable (#101)"])
        self.assertEqual(self.blame("src/app.py", 3).sha, self.shas["not ingested"])
        b = self.blame("src/app.py", 1)
        self.assertEqual(b.sha, self.shas["add app"])  # the reformat is listed as ignored
        self.assertTrue(b.ignore_revs_file)
        self.assertEqual(b.head, self.shas["ignore the reformat"])

    def test_missing_lines_and_paths_are_none_and_patterns_are_characters(self) -> None:
        self.assertIsNone(self.blame("src/app.py", 99))
        self.assertIsNone(self.blame("src/nope.py", 1))
        self.assertIsNone(self.blame("src/*.py", 1))   # literal pathspec: no glob
        self.assertIsNone(self.blame(":(glob)**/app.py", 1))  # no pathspec magic either

    def test_a_subdirectory_of_the_checkout_works(self) -> None:
        self.assertEqual(line_query.blame(self.src / "src", "src/app.py", 2).sha,
                         self.shas["fix: make it configurable (#101)"])

    # -- with the graph ------------------------------------------------------------------

    def with_graph(self):
        if not DSN:
            self.skipTest("DATABASE_URL not set")
        from decision_graph import db

        conn = db.connect(DSN)
        self.addCleanup(conn.close)
        self.addCleanup(conn.rollback)
        conn.execute("SET CONSTRAINTS ALL DEFERRED")
        conn.execute("SET TIME ZONE 'UTC'")
        repo = conn.execute("INSERT INTO node (node_type, external_id, title) VALUES "
                            "('repository', 'o/linefix', 'o/linefix') RETURNING id").fetchone()["id"]
        key = f"thread:{repo}:100"

        def node(t, ext, title, thread=None):
            return conn.execute(
                "INSERT INTO node (node_type, external_id, repo_node_id, title, url, thread_key) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (t, ext, repo, title, None if t == "decision" else f"https://example.invalid/{t}/{ext}",
                 thread)).fetchone()["id"]

        def edge(s, d, t):
            conn.execute("INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, "
                         "extractor, valid_from, observed_at) VALUES (%s, %s, %s, 'explicit', 'explicit', "
                         "'test_fixture', '2026-01-01', '2026-01-01')", (s, d, t))

        issue = node("issue", "100", "make it configurable", key)
        conn.execute("INSERT INTO issue (node_id, number, state) VALUES (%s, 100, 'closed')", (issue,))
        pr = node("pull_request", "101", "fix: make it configurable", key)
        conn.execute("INSERT INTO pull_request (node_id, number, state, merged_at) "
                     "VALUES (%s, 101, 'closed', '2026-01-02')", (pr,))
        dec = node("decision", key, "make it configurable", key)
        conn.execute("INSERT INTO decision (node_id, status, summary) VALUES (%s, 'reconstructed', 's')", (dec,))
        edge(dec, issue, "motivated_by")
        edge(dec, pr, "implemented_by")
        ids = {}
        for k in ("add app", "fix: make it configurable (#101)"):
            ids[k] = node("commit", self.shas[k], k)
            conn.execute("INSERT INTO commit (node_id, sha, message, committed_at) VALUES (%s, %s, %s, now())",
                         (ids[k], self.shas[k], k))
        # The squash commit is in no PR's commit list; its message names the PR, as on GitHub.
        edge(ids["fix: make it configurable (#101)"], pr, "references")
        return conn, repo, dec, ids

    def run_line(self, conn, repo, path, line):
        return line_query.query(conn, f"{path}:{line}", path=path, line=line, checkout=self.src,
                                repo_node_id=repo, max_depth=4, max_paths=None)

    def test_a_squash_merged_line_reaches_its_decision(self) -> None:
        conn, repo, dec, ids = self.with_graph()
        r = self.run_line(conn, repo, "src/app.py", 2)
        self.assertIsNone(r.refusal)
        self.assertEqual(r.commit["id"], ids["fix: make it configurable (#101)"])
        self.assertTrue(r.answer.found)
        self.assertIn(dec, {p.target_id for p in r.answer.paths})
        self.assertEqual(line_query.exit_code(r), 0)

    def test_a_commit_outside_the_graph_is_refused_by_name(self) -> None:
        conn, repo, _, _ = self.with_graph()
        r = self.run_line(conn, repo, "src/app.py", 3)
        self.assertEqual(r.refusal, "commit_not_in_graph")
        self.assertEqual(line_query.exit_code(r), 1)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            line_query.render_text(conn, r, out=out)
        from decision_graph import trace

        self.assertIn(f"No answer for {trace.ref('commit', self.shas['not ingested'])}", out.getvalue())

    def test_a_commit_with_no_decision_is_the_answers_own_refusal(self) -> None:
        conn, repo, _, ids = self.with_graph()
        r = self.run_line(conn, repo, "src/app.py", 1)
        self.assertIsNone(r.refusal)
        self.assertEqual(r.commit["id"], ids["add app"])
        self.assertFalse(r.answer.found)
        self.assertEqual(line_query.exit_code(r), 1)

    def test_the_printed_commit_reference_round_trips(self) -> None:
        from decision_graph import retrieval, trace

        conn, repo, _, ids = self.with_graph()
        ref = trace.ref("commit", self.shas["fix: make it configurable (#101)"])
        got = retrieval.find_candidates(conn, ref, repo_node_id=repo)
        self.assertEqual(got[0].node_id, ids["fix: make it configurable (#101)"])

    def test_json_validates_and_keeps_the_path_in_title(self) -> None:
        from decision_graph import contract, query
        from tests.test_contract import SCHEMA, validate

        conn, repo, _, _ = self.with_graph()
        for line, found in ((2, True), (3, False), (99, False)):
            with self.subTest(line=line):
                doc, code = query.line_document(conn, f"src/app.py:{line}", path="src/app.py", line=line,
                                                checkout=self.src, repo_node_id=repo, depth=4,
                                                max_paths=None, quotes="all")
                plain = json.loads(contract.dumps(doc))
                self.assertEqual(validate(plain, SCHEMA), [])
                self.assertEqual(plain["kind"], "line")
                self.assertEqual(plain["found"], found)
                self.assertEqual(code, 0 if found else 1)
                self.assertEqual(plain["line"]["file"], {"type": "file", "external_id": None,
                                                         "ref": "file", "title": "src/app.py"})

    def test_the_cli_takes_file_colon_line(self) -> None:
        from decision_graph import query

        conn, repo, _, _ = self.with_graph()
        conn.commit = lambda: None  # keep the fixture inside this test's transaction
        with mock.patch.object(query.db, "connect", return_value=_NoClose(conn)), \
                mock.patch.object(query.retrieval, "resolve_repo", return_value=repo), \
                mock.patch.dict(os.environ, {"DATABASE_URL": DSN, "NO_COLOR": "1"}):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                code = query.main(["--path", "src/app.py:2", "--checkout", str(self.src), "--repo", "o/linefix"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("Why does this line look the way it does?", out.getvalue())
        for argv, wording in ((["--path", "src/app.py", "--checkout", "."], "--checkout is for a line"),
                              (["--path", "src/app.py:2", "--all"], "a line has one commit"),
                              (["--path", "src/app.py:2", "--mode", "impact"], "--mode why only")):
            with self.subTest(argv=argv), mock.patch.dict(os.environ, {"DATABASE_URL": DSN}):
                err = io.StringIO()
                with mock.patch("sys.stderr", err), mock.patch("sys.stdout", io.StringIO()):
                    self.assertEqual(query.main(argv), 2)
                self.assertIn(wording, err.getvalue())


class _NoClose:
    def __init__(self, conn):
        self._conn = conn

    def close(self):
        pass

    def __getattr__(self, name):
        return getattr(self._conn, name)


if __name__ == "__main__":
    unittest.main()
