"""Authored surviving lines (#189): blame in the caller's checkout, a separate labelled signal.

Standalone (git only): the per-commit line counts, and each reason nothing is counted. Database-
gated: logins through the commit's own GitHub author and through the identity rule, bots counted
apart, unmapped identities counted and never shown, no combined score anywhere, reviews changing
nothing, the JSON validating, and the CLI.
"""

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

from decision_graph import authored, line_query

DSN = os.environ.get("DATABASE_URL")

# Each fixture commit: (key, git name, git email, lines it adds).
COMMITS = [
    ("c0", "Bob Builder", "bob@example.invalid", 0),       # other file only; teaches bob's login
    ("c1", "Alice Author", "alice@example.invalid", 3),
    ("c2", "Bob Builder", "bob@example.invalid", 2),       # in graph, GitHub recorded no account
    ("c3", "pre-commit-ci[bot]", "bot@example.invalid", 1),
    ("c4", "Carol Coder", "carol@example.invalid", 2),     # not in graph, unknown identity
    ("c5", "Alice Author", "alice@example.invalid", 1),    # not in graph, alice's identity
    ("c6", "Dave Dev", "dave@example.invalid", 1),         # in graph, no account anywhere
    ("e1", "Eve Ambiguous", "eve@example.invalid", 0),     # graph: eve -> eve-one
    ("e2", "Eve Ambiguous", "eve@example.invalid", 0),     # graph: eve -> eve-two
    ("c7", "Eve Ambiguous", "eve@example.invalid", 1),     # not in graph, ambiguous identity
]
IN_GRAPH = {"c0": "bob", "c1": "alice", "c2": None, "c3": "pre-commit-ci[bot]", "c6": None,
            "e1": "eve-one", "e2": "eve-two"}
FORBIDDEN_KEYS = ("score", "rank", "weight", "expert", "combined", "blend")


def _git(cwd: Path, *args: str, name: str = "t", email: str = "t@t", hour: int = 0) -> str:
    env = dict(os.environ)
    stamp = f"{1_700_000_000 + hour * 3600} +0000"
    env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
    return subprocess.run(["git", "-c", "core.autocrlf=false", "-c", f"user.name={name}",
                           "-c", f"user.email={email}", "-c", "init.defaultBranch=main", *args],
                          cwd=cwd, capture_output=True, text=True, check=True, env=env).stdout.strip()


def _keys(obj) -> set[str]:
    if isinstance(obj, dict):
        return set(obj) | set().union(*(_keys(v) for v in obj.values()))
    if isinstance(obj, list):
        return set().union(*(_keys(v) for v in obj)) if obj else set()
    return set()


@unittest.skipUnless(shutil.which("git"), "git not installed")
class AuthoredTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        src = cls.src = Path(cls.tmp.name) / "checkout"
        src.mkdir()
        _git(src, "init", "-q")
        cls.shas: dict[str, str] = {}
        body: list[str] = []
        for hour, (key, name, email, n) in enumerate(COMMITS, 1):
            if n:
                body += [f"{key} line {i}" for i in range(n)]
                (src / "src").mkdir(exist_ok=True)
                (src / "src" / "app.py").write_text("\n".join(body) + "\n", encoding="utf-8", newline="\n")
                _git(src, "add", "src/app.py")
            else:
                (src / "other.txt").write_text(key + "\n", encoding="utf-8", newline="\n")
                _git(src, "add", "other.txt")
            _git(src, "commit", "-q", "-m", key, name=name, email=email, hour=hour)
            cls.shas[key] = _git(src, "rev-parse", "HEAD")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    # -- git only ------------------------------------------------------------------------

    def test_blame_counts_surviving_lines_per_commit(self) -> None:
        b = authored.blame_file(self.src, "src/app.py")
        want = {self.shas[k]: n for k, _, _, n in COMMITS if n}
        self.assertEqual(b.lines, want)
        self.assertEqual(b.emails[self.shas["c4"]], "carol@example.invalid")
        self.assertEqual(b.head, self.shas["c7"])
        self.assertFalse(b.ignore_revs_file)

    def test_reasons_nothing_is_counted(self) -> None:
        self.assertEqual(authored.blame_file(self.src, "src"), "not_a_file")
        self.assertEqual(authored.blame_file(self.src, "src/nope.py"), "not_at_head")
        shallow = Path(self.tmp.name) / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "1", self.src.resolve().as_uri(), str(shallow)],
                       check=True, capture_output=True)
        self.assertEqual(authored.blame_file(shallow, "src/app.py"), "shallow_checkout")
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(line_query.LineError, "--checkout"):
            authored._root(tmp)

    def test_not_computed_says_why_in_a_fixed_sentence(self) -> None:
        a = authored.Authored(False, "shallow_checkout")
        d = authored.doc(a)
        self.assertEqual((d["computed"], d["reason"], d["people"], d["lines"]), (False, "shallow_checkout", [], 0))
        self.assertIn("shallow clone", d["statement"][0])

    # -- with the graph ------------------------------------------------------------------

    def with_graph(self, *, only=None):
        if not DSN:
            self.skipTest("DATABASE_URL not set")
        from decision_graph import db, extractors
        from decision_graph.config import Settings

        conn = db.connect(DSN)
        self.addCleanup(conn.close)
        self.addCleanup(conn.rollback)
        conn.execute("SET CONSTRAINTS ALL DEFERRED")
        conn.execute("SET TIME ZONE 'UTC'")
        name = "o/authored"
        repo = conn.execute("INSERT INTO node (node_type, external_id, title) VALUES "
                            "('repository', %s, %s) RETURNING id", (name, name)).fetchone()["id"]
        ctx = extractors.Context(conn=conn, client=None,  # type: ignore[arg-type]
                                 settings=Settings(database_url=DSN, github_token="x", target_repo=name),
                                 repo_node_id=repo)
        details = {k: (nm, em) for k, nm, em, _ in COMMITS}
        for key, login in IN_GRAPH.items():
            if only is not None and key not in only:
                continue
            nm, em = details[key]
            when = "2026-01-01T00:00:00Z"
            extractors.extract_commit(ctx, {
                "sha": self.shas[key], "node_id": f"C_{key}", "html_url": f"https://example.invalid/c/{key}",
                "commit": {"message": key, "author": {"name": nm, "email": em, "date": when},
                           "committer": {"name": nm, "email": em, "date": when}},
                "author": None if login is None else {"login": login, "node_id": f"U_{login}",
                                                      "html_url": f"https://example.invalid/{login}"},
            })
        return conn, repo

    def test_logins_bots_identity_rule_and_unmapped(self) -> None:
        conn, repo = self.with_graph()
        a = authored.compute(conn, checkout=self.src, path="src/app.py", repo_node_id=repo)
        self.assertTrue(a.computed, a.reason)
        self.assertEqual(a.total, 11)
        self.assertEqual(a.people, [
            {"login": "alice", "lines": 4, "lines_via_identity": 1},   # c1 direct, c5 by identity
            {"login": "bob", "lines": 2, "lines_via_identity": 2},     # c2 has no account; c0 teaches it
        ])
        self.assertEqual(a.bots, [{"login": "pre-commit-ci[bot]", "lines": 1, "lines_via_identity": 0}])
        # carol (not in graph), dave (no account anywhere), eve (two logins: ambiguous).
        self.assertEqual((a.unmapped_lines, a.unmapped_identities), (4, 3))
        self.assertEqual(a.unmapped_lines_commit_not_in_graph, 3)  # carol's 2 and eve's 1
        self.assertEqual(sum(r["lines"] for r in a.people + a.bots) + a.unmapped_lines, a.total)

    def test_no_email_or_git_name_is_shown(self) -> None:
        conn, repo = self.with_graph()
        a = authored.compute(conn, checkout=self.src, path="src/app.py", repo_node_id=repo)
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            shown = json.dumps(authored.doc(a)) + "\n".join(authored.render_lines(a))
        for _, nm, em, _ in COMMITS:
            self.assertNotIn(em, shown)
            if "[bot]" not in nm:
                self.assertNotIn(nm, shown)
        self.assertIn("Unmapped: 4 lines from 3 git identities", shown)

    def test_there_is_no_combined_score_anywhere(self) -> None:
        from decision_graph import query
        from tests.test_contract import SCHEMA

        # Nowhere in the contract: no field that could carry a blended authorship/review figure.
        for key in _keys(SCHEMA):
            for bad in FORBIDDEN_KEYS:
                self.assertNotIn(bad, key.lower(), key)
        conn, repo = self.with_graph()
        doc, _ = query.path_document(conn, "src/app.py", repo_node_id=repo, depth=4, max_paths=None,
                                     list_all=False, quotes="all", authored_checkout=self.src)
        for key in _keys(doc):
            for bad in FORBIDDEN_KEYS:
                self.assertNotIn(bad, key.lower(), key)
        for row in doc["authored"]["people"] + doc["authored"]["bots"]:
            self.assertEqual(set(row), {"login", "lines", "lines_via_identity"})
        # The module never reads review edges, so a review can't move a line count.
        text = Path(authored.__file__).read_text(encoding="utf-8")
        self.assertNotIn("'reviewed'", text)
        self.assertNotIn('"reviewed"', text)

    def test_a_review_changes_nothing(self) -> None:
        conn, repo = self.with_graph()
        before = authored.doc(authored.compute(conn, checkout=self.src, path="src/app.py", repo_node_id=repo))
        pr = conn.execute("INSERT INTO node (node_type, external_id, repo_node_id, title) VALUES "
                          "('pull_request', '9', %s, 'x') RETURNING id", (repo,)).fetchone()["id"]
        conn.execute("INSERT INTO pull_request (node_id, number, state) VALUES (%s, 9, 'closed')", (pr,))
        for login in ("alice", "reviewer-only"):
            row = conn.execute("SELECT id FROM node WHERE node_type = 'person' AND external_id = %s",
                               (login,)).fetchone()
            pid = row["id"] if row else conn.execute(
                "INSERT INTO node (node_type, external_id, title) VALUES ('person', %s, %s) RETURNING id",
                (login, login)).fetchone()["id"]
            conn.execute("INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, "
                         "extractor, valid_from, observed_at) VALUES (%s, %s, 'reviewed', 'explicit', "
                         "'explicit', 'test_fixture', now(), now())", (pid, pr))
        after = authored.doc(authored.compute(conn, checkout=self.src, path="src/app.py", repo_node_id=repo))
        self.assertEqual(before, after)
        self.assertNotIn("reviewer-only", json.dumps(after))

    def test_a_checkout_of_another_repository_is_not_counted(self) -> None:
        conn, repo = self.with_graph(only=set())
        conn.execute("INSERT INTO node (node_type, external_id, repo_node_id, title) VALUES "
                     "('commit', %s, %s, 'elsewhere') RETURNING id", ("f" * 40, repo))
        conn.execute("INSERT INTO commit (node_id, sha) SELECT id, external_id FROM node "
                     "WHERE external_id = %s", ("f" * 40,))
        a = authored.compute(conn, checkout=self.src, path="src/app.py", repo_node_id=repo)
        self.assertEqual((a.computed, a.reason), (False, "checkout_not_this_repository"))

    def test_json_validates_and_is_absent_unless_asked(self) -> None:
        from decision_graph import contract, query
        from tests.test_contract import SCHEMA, validate

        conn, repo = self.with_graph()
        for checkout, path in ((self.src, "src/app.py"), (None, "src/app.py"), (self.src, "src/nope.py")):
            with self.subTest(checkout=checkout, path=path):
                doc, _ = query.path_document(conn, path, repo_node_id=repo, depth=4, max_paths=None,
                                             list_all=False, quotes="all", authored_checkout=checkout)
                plain = json.loads(contract.dumps(doc))
                self.assertEqual(validate(plain, SCHEMA), [])
                if checkout is None:
                    self.assertNotIn("authored", plain)
                else:
                    self.assertEqual(plain["authored"]["computed"], path == "src/app.py")

    def test_the_cli(self) -> None:
        from decision_graph import query
        from tests.test_line_query import _NoClose

        conn, repo = self.with_graph()
        conn.commit = lambda: None  # keep the fixture inside this test's transaction
        with mock.patch.object(query.db, "connect", return_value=_NoClose(conn)), \
                mock.patch.object(query.retrieval, "resolve_repo", return_value=repo), \
                mock.patch.dict(os.environ, {"DATABASE_URL": DSN, "NO_COLOR": "1"}):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                query.main(["--path", "src/app.py", "--authored", "--checkout", str(self.src),
                            "--repo", "o/authored"])
        text = out.getvalue()
        self.assertIn("Authored surviving lines (a separate signal, never combined with reviews)", text, err.getvalue())
        self.assertIn("alice authored 4 surviving lines (1 through the identity rule).", text)
        self.assertIn("Counted apart from people (bots): pre-commit-ci[bot] 1 line.", text)


class ArgumentTest(unittest.TestCase):
    def test_bad_combinations_are_refused_with_a_sentence(self) -> None:
        from decision_graph import query

        for argv, wording in ((["flask", "--authored"], "needs --path FILE"),
                              (["--path", "src/app.py:2", "--authored"], "without a line")):
            with self.subTest(argv=argv), mock.patch.dict(os.environ, {"DATABASE_URL": "postgresql://x@127.0.0.1:1/x"}):
                err = io.StringIO()
                with mock.patch("sys.stderr", err), mock.patch("sys.stdout", io.StringIO()):
                    self.assertEqual(query.main(argv), 2)
                self.assertIn(wording, err.getvalue())


if __name__ == "__main__":
    unittest.main()
