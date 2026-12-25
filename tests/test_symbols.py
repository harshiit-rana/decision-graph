"""Which functions and classes each commit changed (#194, ADR 0005 option C).

The parser and the mapping rule are pure and run anywhere. The schema checks need DATABASE_URL and
roll back. The pass runs over a tiny repository on disk, cloned blob-less over file:// so the blob
fetch is the real one.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
import uuid
from pathlib import Path

import psycopg

from decision_graph import reasoning, symbols
from decision_graph.symbols import Hunk

DSN = os.environ.get("DATABASE_URL")

TWO = b'''import os


def first(x):
    return x + 1


@decorated
def second(y):
    return y * 2
'''


class ParserTest(unittest.TestCase):
    def test_qualified_names_spans_and_kinds(self) -> None:
        src = (b"class A:\n"            # 1
               b"    @property\n"      # 2
               b"    def x(self):\n"   # 3
               b"        return 1\n"   # 4
               b"\n"                   # 5
               b"    @x.setter\n"      # 6
               b"    def x(self, v):\n"  # 7
               b"        pass\n"       # 8
               b"    class Inner:\n"   # 9
               b"        pass\n"       # 10
               b"\n"
               b"def outer():\n"       # 12
               b"    def inner():\n"   # 13
               b"        pass\n"       # 14
               b"    return inner\n"   # 15
               b"if True:\n"           # 16
               b"    async def cond():\n"  # 17
               b"        pass\n")      # 18
        got = symbols.python_symbols(src)
        self.assertEqual(sorted(got), ["A", "A.Inner", "A.x", "cond", "outer", "outer.<locals>.inner"])
        self.assertEqual(got["A"].spans, ((1, 10),))
        self.assertEqual(got["A.x"].spans, ((2, 4), (6, 8)))  # getter and setter: one symbol, decorators in
        self.assertEqual((got["A"].kind, got["cond"].kind), ("class", "function"))
        self.assertEqual(got["outer.<locals>.inner"].spans, ((13, 14),))

    def test_what_the_parser_rejects_makes_no_claim(self) -> None:
        self.assertIsNone(symbols.python_symbols(b"def f(:\n"))
        self.assertIsNone(symbols.python_symbols(b"print 'python 2'\n"))
        self.assertIsNone(symbols.python_symbols(b"x = 1\x00\n"))
        # A lone CR: Python counts a line there, git does not, so spans would be misplaced.
        self.assertIsNone(symbols.python_symbols(b"x = 1\rdef f():\n    pass\n"))
        self.assertEqual(sorted(symbols.python_symbols(b"def f():\r\n    pass\r\n")), ["f"])

    def test_body_hash_is_the_exact_source(self) -> None:
        a = symbols.python_symbols(b"def f():\n    return 1\n")["f"]
        b = symbols.python_symbols(b"import x\n\n\ndef f():\n    return 1\n")["f"]
        c = symbols.python_symbols(b"def f():\n    return 2\n")["f"]
        self.assertEqual(a.body_sha, b.body_sha)
        self.assertNotEqual(a.body_sha, c.body_sha)

    def test_languages(self) -> None:
        self.assertEqual(symbols.language_of("src/a.py"), "python")
        self.assertEqual(symbols.language_of("stubs/a.PYI"), "python")
        for path in ("README.md", "a.py/README", ".py", "dir.py/x", "Makefile", "x.pyc"):
            with self.subTest(path=path):
                self.assertIsNone(symbols.language_of(path))
        self.assertEqual(symbols.extension_label("docs/index.RST"), ".rst")
        self.assertEqual(symbols.extension_label("Makefile"), "(none)")
        self.assertEqual(symbols.extension_label(".gitignore"), "(none)")
        self.assertEqual(symbols.extension_label("x.\x1b[31mevil"), "(none)")


class MappingTest(unittest.TestCase):
    def test_a_change_to_one_of_two_functions_credits_only_that_one(self) -> None:
        old = symbols.python_symbols(TWO)
        new = symbols.python_symbols(TWO.replace(b"y * 2", b"y * 3"))
        got = symbols.symbol_changes(old, new, [Hunk(10, 1, 10, 1)])
        self.assertEqual([(c.qualname, c.change) for c in got], [("second", "modified")])

    def test_decorator_line_is_in_the_span(self) -> None:
        old = symbols.python_symbols(TWO)
        new = symbols.python_symbols(TWO.replace(b"@decorated", b"@other"))
        got = symbols.symbol_changes(old, new, [Hunk(8, 1, 8, 1)])
        self.assertEqual([(c.qualname, c.change) for c in got], [("second", "modified")])

    def test_module_level_and_moved_lines_credit_nothing(self) -> None:
        old = symbols.python_symbols(TWO)
        new = symbols.python_symbols(b"import os\nimport sys\n" + TWO[len(b"import os\n"):])
        # One line inserted at the top: every def moved down a line, none changed.
        self.assertEqual(symbols.symbol_changes(old, new, [Hunk(1, 0, 2, 1)]), [])

    def test_pure_insertion_and_deletion_inside_a_body(self) -> None:
        old = symbols.python_symbols(TWO)
        added = symbols.python_symbols(TWO.replace(b"    return x + 1\n", b"    x += 0\n    return x + 1\n"))
        self.assertEqual([c.qualname for c in symbols.symbol_changes(old, added, [Hunk(4, 0, 5, 1)])], ["first"])
        self.assertEqual([c.qualname for c in symbols.symbol_changes(added, old, [Hunk(5, 1, 4, 0)])], ["first"])

    def test_existence_comes_from_the_parser(self) -> None:
        old = symbols.python_symbols(b"class A:\n    def m(self):\n        pass\n")
        new = symbols.python_symbols(b"class B:\n    def m(self):\n        pass\n")
        got = symbols.symbol_changes(old, new, [Hunk(1, 1, 1, 1)])
        self.assertEqual([(c.qualname, c.change) for c in got],
                         [("A", "deleted"), ("A.m", "deleted"), ("B", "added"), ("B.m", "added")])
        self.assertEqual([c.change for c in symbols.symbol_changes({}, new, [Hunk(0, 0, 1, 3)])], ["added", "added"])

    def test_a_method_change_is_its_class_change(self) -> None:
        src = b"class A:\n    def m(self):\n        return 1\n    def n(self):\n        return 2\n"
        old = symbols.python_symbols(src)
        new = symbols.python_symbols(src.replace(b"return 2", b"return 3"))
        got = symbols.symbol_changes(old, new, [Hunk(5, 1, 5, 1)])
        self.assertEqual([c.qualname for c in got], ["A", "A.n"])

    def test_exact_moves_pair_only_unique_identical_bodies(self) -> None:
        f = symbols.python_symbols(b"def f():\n    return 1\n")["f"]
        g = symbols.python_symbols(b"def g():\n    return 1\n")["g"]

        def ch(q, change, sym):
            return symbols.SymbolChange(q, "function", change, sym if change == "deleted" else None,
                                        sym if change == "added" else None)

        pairs, amb = symbols.exact_moves([("a.py", ch("f", "deleted", f)), ("b.py", ch("f", "added", f)),
                                          ("a.py", ch("g", "deleted", g))])
        self.assertEqual((pairs, amb), ([(("a.py", "f"), ("b.py", "f"))], 0))
        pairs, amb = symbols.exact_moves([("a.py", ch("f", "deleted", f)), ("b.py", ch("f", "added", f)),
                                          ("c.py", ch("f", "added", f))])
        self.assertEqual((pairs, amb), ([], 2))


class PatchParseTest(unittest.TestCase):
    A, B, C = "a" * 40, "b" * 40, "c" * 40

    def test_only_headers_are_read(self) -> None:
        out = "\n".join([
            self.C,
            "diff --git a/x.py b/x.py",
            f"index {self.A}..{self.B} 100644",
            "--- a/x.py",
            "+++ b/x.py",
            "@@ -3,2 +3 @@ def f():",
            f"-index {self.B}..{self.A}",   # content that looks like a header
            f"-{self.A}",
            "+@@ -1 +1 @@",
            "\\ No newline at end of file",
            "diff --git a/new.py b/new.py",
            "new file mode 100644",
            f"index {'0' * 40}..{self.A}",
            "--- /dev/null",
            "+++ b/new.py",
            "@@ -0,0 +1,2 @@",
            "+++ b/evil",
            "+x",
        ]).encode() + b"\n"
        got = symbols.parse_patch(out)
        self.assertEqual(got, {(self.C, self.A, self.B): [Hunk(3, 2, 3, 1)],
                               (self.C, "0" * 40, self.A): [Hunk(0, 0, 1, 2)]})


class NoAnswerReadsSymbolsTest(unittest.TestCase):
    def test_no_walk_lists_the_edges(self) -> None:
        for mode, edges in reasoning.MODE_EDGES.items():
            for edge_type in ("modifies_symbol", "moved_from"):
                with self.subTest(mode=mode, edge_type=edge_type):
                    self.assertNotIn(edge_type, edges)

    def test_tier_counts_leave_them_out(self) -> None:
        from decision_graph import report

        self.assertIn("'modifies_symbol', 'moved_from'", report.TIERS_SQL)
        figures = (Path(__file__).resolve().parents[1] / "eval" / "figures.sql").read_text(encoding="utf-8")
        self.assertIn("'modifies_symbol', 'moved_from'", figures)

    def test_opt_in(self) -> None:
        from decision_graph import run

        self.assertNotIn("symbols", run.DEFAULT_RESOURCES)

    def test_asked_for_it_runs_after_the_file_pass(self) -> None:
        from decision_graph import run
        from decision_graph.config import Settings

        order: list[str] = []
        with unittest.mock.patch.object(run, "GitHubClient"), \
             unittest.mock.patch.object(run.extractors, "extract_repository", return_value=1), \
             unittest.mock.patch.object(run.db, "start_run", return_value=7), \
             unittest.mock.patch.object(run.db, "finish_run"), \
             unittest.mock.patch.object(run, "_report"), \
             unittest.mock.patch.object(run, "_lifecycle"), \
             unittest.mock.patch.object(run, "_ingest_resource", side_effect=lambda ctx, r, *a: order.append(r)), \
             unittest.mock.patch.object(run, "postprocess", side_effect=lambda ctx, **k: order.append("postprocess")), \
             unittest.mock.patch.object(run.files, "ingest_files", side_effect=lambda ctx, rid: order.append("files")), \
             unittest.mock.patch.object(run.symbols, "ingest_symbols",
                                        side_effect=lambda ctx, rid: order.append("symbols")):
            code = run._ingest_locked(unittest.mock.MagicMock(), Settings(database_url="x", github_token="x",
                                                                          target_repo="o/r"),
                                      resources=["symbols", *run.DEFAULT_RESOURCES], max_pages=None,
                                      reconcile=False, synthesize=True)
        self.assertEqual(code, 0)
        self.assertEqual(order[-3:], ["postprocess", "files", "symbols"])


class StatusLinesTest(unittest.TestCase):
    def test_unsupported_languages_are_shown(self) -> None:
        from datetime import datetime, timezone

        p = {"repo": "o/r\x1b[2J", "symbols": 4, "changes": 6, "moves": 1, "commits_read": 3, "file_commits": 3,
             "outcome": "ok", "finished_at": datetime(2026, 12, 25, tzinfo=timezone.utc), "started_at": None,
             "error": None, "blobs_fetched": 5, "blob_bytes_fetched": 1234, "python_total": 5,
             "parse_failed_total": 1, "unsupported": [[".md", 2], [".toml", 1]]}
        text = "\n".join(symbols.status_lines([p]))
        self.assertNotIn("\x1b", text)
        self.assertIn("4 Python functions and classes, 6 symbol changes, 1 moves", text)
        self.assertIn("1 of 5 Python file changes not parsed: no symbol claim is made for them", text)
        self.assertIn("language not supported: 3 file changes (.md 2, .toml 1)", text)


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class SymbolSchemaTest(unittest.TestCase):
    def setUp(self) -> None:
        from decision_graph import db

        self.conn = db.connect(DSN)
        self.repo = self.conn.execute(
            "INSERT INTO node (node_type, external_id) VALUES ('repository', %s) RETURNING id",
            (f"zz-symbols-{uuid.uuid4().hex[:12]}",)).fetchone()["id"]

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    def node(self, node_type: str, external_id: str) -> int:
        return self.conn.execute(
            "INSERT INTO node (node_type, repo_node_id, external_id, title) VALUES (%s, %s, %s, %s) RETURNING id",
            (node_type, self.repo, external_id, external_id)).fetchone()["id"]

    def file(self, path: str) -> int:
        nid = self.node("file", path)
        self.conn.execute("INSERT INTO file (node_id, path) VALUES (%s, %s)", (nid, path))
        return nid

    def symbol(self, path: str, qualname: str, language: str = "python") -> int:
        f = self.file(path)
        nid = self.node("symbol", f"{path}::{qualname}")
        self.conn.execute("INSERT INTO symbol (node_id, path, qualname, kind, language, file_node_id) "
                          "VALUES (%s, %s, %s, 'function', %s, %s)", (nid, path, qualname, language, f))
        return nid

    def edge(self, src: int, dst: int, edge_type: str) -> int:
        from decision_graph import db

        return db.upsert_explicit_edge(self.conn, src=src, dst=dst, edge_type=edge_type, extractor="test",
                                       source_ref="x")[0]

    def test_no_symbol_claim_for_another_language(self) -> None:
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.symbol("app.js", "handler", language="javascript")

    def test_edge_ends_and_side_tables(self) -> None:
        commit = self.node("commit", "a" * 40)
        s = self.symbol("a.py", "f")
        e = self.edge(commit, s, "modifies_symbol")
        self.conn.execute("INSERT INTO symbol_change (edge_id, change, new_start, new_end) VALUES (%s, 'added', 1, 2)",
                          (e,))
        issue = self.node("issue", "1")
        with self.assertRaises(psycopg.errors.CheckViolation), self.conn.transaction():
            self.edge(issue, s, "modifies_symbol")
        with self.assertRaises(psycopg.errors.CheckViolation), self.conn.transaction():
            self.edge(commit, self.symbol("b.py", "g"), "moved_from")
        other = self.edge(commit, issue, "references")
        with self.assertRaises(psycopg.errors.CheckViolation), self.conn.transaction():
            self.conn.execute("INSERT INTO symbol_change (edge_id, change, new_start, new_end) "
                              "VALUES (%s, 'added', 1, 2)", (other,))
        with self.assertRaises(psycopg.errors.CheckViolation), self.conn.transaction():
            # An added symbol has no "before" span.
            self.conn.execute("UPDATE symbol_change SET old_start = 1, old_end = 2 WHERE edge_id = %s", (e,))

    def test_retrieval_with_no_type_never_starts_from_a_symbol(self) -> None:
        from decision_graph import retrieval

        self.symbol("src/flask/app.py", "Flask.route")
        got = retrieval.find_candidates(self.conn, "src/flask/app.py::Flask.route", repo_node_id=self.repo)
        self.assertNotIn("symbol", [c.node_type for c in got])


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "user.name=t", "-c", "user.email=t@t",
                          "-c", "init.defaultBranch=main", *args],
                         cwd=cwd, capture_output=True, text=True, check=True)
    return out.stdout.strip()


def _commit(src: Path, message: str, files: dict[str, str | None]) -> str:
    for name, text in files.items():
        if text is None:
            _git(src, "rm", "-q", name)
        else:
            (src / name).write_text(text, encoding="utf-8", newline="\n")
            _git(src, "add", name)
    _git(src, "commit", "-q", "--allow-empty", "-m", message)
    return _git(src, "rev-parse", "HEAD")


H = "def h(z):\n    return [z, z]\n"


@unittest.skipUnless(DSN, "DATABASE_URL not set")
@unittest.skipUnless(shutil.which("git"), "git not installed")
class SymbolPassTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        src = Path(cls.tmp.name) / "src"
        src.mkdir()
        _git(src, "init", "-q")
        _git(src, "config", "uploadpack.allowFilter", "true")
        _git(src, "config", "uploadpack.allowAnySHA1InWant", "true")
        two = TWO.decode()
        s = {}
        s["root"] = _commit(src, "root", {"a.py": two + "\n\n" + H, "README.md": "x\n"})
        s["second"] = _commit(src, "change second only", {"a.py": two.replace("y * 2", "y * 3") + "\n\n" + H})
        s["move"] = _commit(src, "move h", {"a.py": two.replace("y * 2", "y * 3"), "c.py": H})
        s["broken"] = _commit(src, "broken and docs", {"broken.py": "def f(:\n", "README.md": "y\n",
                                                       "pyproject.toml": "[x]\n"})
        cls.src, cls.shas = src, s

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def setUp(self) -> None:
        from decision_graph import db, extractors
        from decision_graph.config import Settings

        self.conn = db.connect(DSN)
        self.repo = self.conn.execute(
            "INSERT INTO node (node_type, external_id) VALUES ('repository', %s) RETURNING id",
            (f"zz-symbols-run-{uuid.uuid4().hex[:12]}",)).fetchone()["id"]
        self.clones = Path(tempfile.mkdtemp(dir=self.tmp.name))
        self.ctx = extractors.Context(
            conn=self.conn, client=None,  # type: ignore[arg-type]
            settings=Settings(database_url=DSN, github_token="x", target_repo="o/r", clone_dir=str(self.clones)),
            repo_node_id=self.repo)
        self.nodes = {}
        for i, (k, sha) in enumerate(self.shas.items()):
            nid = self.conn.execute(
                "INSERT INTO node (node_type, repo_node_id, external_id, title) VALUES ('commit', %s, %s, %s) "
                "RETURNING id", (self.repo, sha, k)).fetchone()["id"]
            self.conn.execute("INSERT INTO commit (node_id, sha, committed_at) "
                              "VALUES (%s, %s, now() - make_interval(hours => %s))", (nid, sha, 10 - i))
            self.nodes[k] = nid
        self.conn.commit()
        self.remote = self.src.resolve().as_uri()  # file://, so --filter is honoured: a real partial clone

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.execute("DELETE FROM node WHERE id = %s", (self.repo,))
        self.conn.commit()
        self.conn.close()

    def passes(self):
        from decision_graph import files

        got = files.ingest_files(self.ctx, remote=self.remote)
        self.assertEqual(got.outcome, "ok", got.error)
        return symbols.ingest_symbols(self.ctx, remote=self.remote)

    def credited(self, key: str) -> list[tuple[str, str, str]]:
        return [tuple(r.values()) for r in self.conn.execute(
            """
            SELECT s.path, s.qualname, sc.change FROM edge e JOIN symbol s ON s.node_id = e.dst_node_id
              JOIN symbol_change sc ON sc.edge_id = e.id
             WHERE e.src_node_id = %s AND e.edge_type = 'modifies_symbol' ORDER BY 1, 2
            """, (self.nodes[key],)).fetchall()]

    def test_the_pass(self) -> None:
        got = self.passes()
        self.assertEqual(got.outcome, "ok", got.error)
        self.assertEqual(self.credited("root"), [("a.py", "first", "added"), ("a.py", "h", "added"),
                                                 ("a.py", "second", "added")])
        # The fixture #194 asks for: one of two functions changed, only that one credited.
        self.assertEqual(self.credited("second"), [("a.py", "second", "modified")])
        self.assertEqual(self.credited("move"), [("a.py", "h", "deleted"), ("c.py", "h", "added")])
        self.assertEqual(self.credited("broken"), [])
        moved = self.conn.execute(
            """
            SELECT n.external_id AS new, o.external_id AS old, e.evidence_tier::text AS tier, m.commit_node_id
              FROM edge e JOIN node n ON n.id = e.src_node_id JOIN node o ON o.id = e.dst_node_id
              JOIN symbol_move m ON m.edge_id = e.id
             WHERE e.edge_type = 'moved_from' AND n.repo_node_id = %s
            """, (self.repo,)).fetchall()
        self.assertEqual([tuple(r.values()) for r in moved], [("c.py::h", "a.py::h", "explicit", self.nodes["move"])])
        self.assertEqual((got.commits_read, got.python_files, got.parse_failed, got.moves_added), (4, 5, 1, 1))
        self.assertEqual(got.edges_added, 6)
        self.assertGreater(got.blobs_fetched, 0, "the clone is blob-less, so the blobs were fetched")
        self.assertGreater(got.blob_bytes_fetched, 0)
        # Not read, and counted: README.md twice, pyproject.toml once.
        self.assertEqual(got.unsupported_files, 3)
        # No symbol for any file that is not Python, nor for the one the parser rejected.
        paths = {r["path"] for r in self.conn.execute(
            "SELECT s.path FROM symbol s JOIN node n ON n.id = s.node_id WHERE n.repo_node_id = %s",
            (self.repo,)).fetchall()}
        self.assertEqual(paths, {"a.py", "c.py"})
        row = self.conn.execute("SELECT parse_failed, unsupported_files FROM commit_symbols WHERE commit_node_id = %s",
                                (self.nodes["broken"],)).fetchone()
        self.assertEqual((row["parse_failed"], row["unsupported_files"]), (1, 2))

    def test_dg_status_counts_unsupported_languages(self) -> None:
        self.passes()
        mine = [p for p in symbols.status(self.conn) if p["repo_node_id"] == self.repo]
        text = "\n".join(symbols.status_lines(mine))
        self.assertIn("4 Python functions and classes, 6 symbol changes, 1 moves", text)
        self.assertIn("(4 of 4 file-read commits read)", text)
        self.assertIn("language not supported: 3 file changes (.md 2, .toml 1)", text)
        self.assertIn("1 of 5 Python file changes not parsed", text)

    def test_a_second_pass_changes_nothing_and_fetches_nothing(self) -> None:
        self.passes()
        again = symbols.ingest_symbols(self.ctx, remote=self.remote)
        self.assertEqual((again.commits_read, again.already_read, again.edges_added, again.blobs_fetched),
                         (0, 4, 0, 0))

    def test_answers_are_unchanged(self) -> None:
        from decision_graph import files, query

        self.assertEqual(files.ingest_files(self.ctx, remote=self.remote).outcome, "ok")

        def answers():
            out = []
            for key in ("second", "move"):
                for mode in ("why", "impact"):
                    doc, code = query.json_document(
                        self.conn, query=self.shas[key], mode=mode, depth=3, as_of=None, as_recorded=None,
                        max_paths=None, limit=5, answer_all=False, quotes="all", repo_node_id=self.repo)
                    doc.pop("generated_at", None)
                    out.append((doc, code))
            return out

        before = answers()
        self.assertEqual(symbols.ingest_symbols(self.ctx, remote=self.remote).outcome, "ok")
        self.assertEqual(answers(), before)

    def test_no_clone_is_recorded_not_raised(self) -> None:
        got = symbols.ingest_symbols(self.ctx, remote=self.remote)  # the file pass never made the clone
        self.assertEqual(got.outcome, "clone_failed")
        self.assertIn("files pass", got.error)


if __name__ == "__main__":
    unittest.main()
