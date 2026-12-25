"""Files each commit changed (#148, ADR 0005): the schema, and that it changes no existing answer.

The pure checks run anywhere. The schema checks need only DATABASE_URL and roll back.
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

from decision_graph import reasoning

DSN = os.environ.get("DATABASE_URL")


class NoWalkReadsModifiesTest(unittest.TestCase):
    """#148's acceptance: the 18 answers stay the same because no walk follows `modifies`."""

    def test_neither_edge_set_lists_it(self) -> None:
        for mode, edges in reasoning.MODE_EDGES.items():
            for edge_type in ("modifies", "renamed_from"):  # renamed_from: #149, read by --path only
                with self.subTest(mode=mode, edge_type=edge_type):
                    self.assertNotIn(edge_type, edges)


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

    def test_renamed_is_never_a_change(self) -> None:
        # A rename stays deleted + added here; #149 links the two files with a renamed_from edge
        # instead, so a path's identity is never rewritten.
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


class RunOrderTest(unittest.TestCase):
    """The file pass runs after post-processing, so it can never cost a run its Decisions."""

    def run_ingest(self, files_side_effect=None) -> list[str]:
        from decision_graph import run
        from decision_graph.config import Settings

        order: list[str] = []
        conn = unittest.mock.MagicMock()
        settings = Settings(database_url="x", github_token="x", target_repo="o/r")
        with unittest.mock.patch.object(run, "GitHubClient"), \
             unittest.mock.patch.object(run.extractors, "extract_repository", return_value=1), \
             unittest.mock.patch.object(run.db, "start_run", return_value=7), \
             unittest.mock.patch.object(run.db, "finish_run"), \
             unittest.mock.patch.object(run, "_report"), \
             unittest.mock.patch.object(run, "_ingest_resource",
                                        side_effect=lambda ctx, r, *a: order.append(r)), \
             unittest.mock.patch.object(run, "postprocess",
                                        side_effect=lambda ctx, **k: order.append("postprocess")), \
             unittest.mock.patch.object(run.files, "ingest_files",
                                        side_effect=files_side_effect or (lambda ctx, rid: order.append("files"))), \
             unittest.mock.patch.object(run.declared, "ingest_declared",
                                        side_effect=lambda ctx, rid, **k: order.append("declared")):
            code = run._ingest_locked(conn, settings, resources=list(run.DEFAULT_RESOURCES),
                                      max_pages=None, reconcile=False, synthesize=True)
        order.append(f"exit {code}")
        return order

    def test_files_comes_last(self) -> None:
        order = self.run_ingest()
        # The declared pass (#187) reads the same clone, after it.
        self.assertEqual(order[-4:], ["postprocess", "files", "declared", "exit 0"])
        self.assertNotIn("files", order[:-4])
        self.assertNotIn("declared", order[:-4])

    def test_a_failing_file_pass_still_had_its_decisions(self) -> None:
        def boom(ctx, rid):
            raise psycopg.errors.InsufficientPrivilege("no grant on file_change")

        order = self.run_ingest(boom)
        self.assertIn("postprocess", order)
        self.assertEqual(order[-1], "exit 1")  # reported as a failed run, not hidden


class DecodePathTest(unittest.TestCase):
    def test_one_to_one(self) -> None:
        from decision_graph.gitclone import decode_path

        self.assertEqual(decode_path("café/é.py".encode()), "café/é.py")
        # A literal backslash-x name and an undecodable byte must not become the same node.
        self.assertNotEqual(decode_path(b"a\\xff"), decode_path(b"a\xff"))
        self.assertEqual(decode_path(b"a\xff"), "a\\xff")


class CloneRefusesTest(unittest.TestCase):
    def test_owner_and_name_are_plain(self) -> None:
        from decision_graph import gitclone

        for owner, name in [("..", "r"), ("o", "../r"), ("-o", "r"), ("o", "a b"), ("o", "r;rm"),
                            ("o", "a..b"), ("", "r")]:
            with self.subTest(owner=owner, name=name), self.assertRaises(gitclone.CloneError):
                gitclone.clone_path("/x", owner, name)
        self.assertEqual(gitclone.remote_url("pallets", "flask"), "https://github.com/pallets/flask.git")

    def test_git_gets_no_credentials_and_no_prompt(self) -> None:
        from decision_graph import gitclone

        with unittest.mock.patch.dict(os.environ, {"GIT_DIR": "/elsewhere", "GITHUB_TOKEN": "t"}):
            env = gitclone.Clone._env()
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_NO_LAZY_FETCH"], "1")
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertNotIn("GIT_DIR", env)
        config = gitclone.Clone(Path("/x/r.git"), "https://github.com/o/r.git")._config()
        self.assertIn("credential.helper=", config)
        self.assertIn("protocol.allow=never", config)
        self.assertNotIn("protocol.file.allow=always", config)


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


@unittest.skipUnless(DSN, "DATABASE_URL not set")
@unittest.skipUnless(shutil.which("git"), "git not installed")
class FileIngestionTest(unittest.TestCase):
    """A tiny repository on disk, matching commit nodes, and one pass over them."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        src = Path(cls.tmp.name) / "src"
        src.mkdir()
        _git(src, "init", "-q")
        s = {}
        s["root"] = _commit(src, "root", {"a.py": "1\n", "b.py": "1\n"})
        s["two"] = _commit(src, "two", {"a.py": "1\n2\n", "b.py": None})
        _git(src, "checkout", "-q", "-b", "feat")
        s["feat"] = _commit(src, "feat", {"sp ace.txt": "x\n"})
        _git(src, "checkout", "-q", "main")
        s["three"] = _commit(src, "three", {"a.py": "1\n2\n3\n"})
        _git(src, "merge", "-q", "--no-ff", "feat", "-m", "merge")
        s["merge"] = _git(src, "rev-parse", "HEAD")
        s["empty"] = _commit(src, "empty", {})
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
            (f"zz-files-run-{uuid.uuid4().hex[:12]}",)).fetchone()["id"]
        self.conn.commit()
        self.clones = Path(tempfile.mkdtemp(dir=self.tmp.name))
        self.ctx = extractors.Context(
            conn=self.conn, client=None,  # type: ignore[arg-type]
            settings=Settings(database_url=DSN, github_token="x", target_repo="o/r",
                              clone_dir=str(self.clones)),
            repo_node_id=self.repo)
        # In the graph: everything but `three`; plus one sha the clone has never had.
        self.nodes = {k: self.commit_node(v) for k, v in self.shas.items() if k != "three"}
        self.ghost = self.commit_node("f" * 40)
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.execute("DELETE FROM node WHERE id = %s", (self.repo,))  # cascades to all of it
        self.conn.commit()
        self.conn.close()

    def commit_node(self, sha: str) -> int:
        nid = self.conn.execute(
            "INSERT INTO node (node_type, repo_node_id, external_id, title) VALUES ('commit', %s, %s, 'c') "
            "RETURNING id", (self.repo, sha)).fetchone()["id"]
        self.conn.execute("INSERT INTO commit (node_id, sha, committed_at) VALUES (%s, %s, now())", (nid, sha))
        return nid

    def cursor(self, last_poll_offset: str) -> None:
        self.conn.execute(
            "INSERT INTO ingestion_cursor (repo_node_id, resource, window_floor, updated_at) "
            f"VALUES (%s, 'commits', now() - interval '1 day', now() + interval '{last_poll_offset}')",
            (self.repo,))
        self.conn.commit()

    def run_pass(self):
        from decision_graph import files

        return files.ingest_files(self.ctx, remote=str(self.src))

    def changes(self, key: str) -> list[tuple[str, str, str]]:
        return [tuple(r.values()) for r in self.conn.execute(
            """
            SELECT f.path, fc.change, e.extractor FROM edge e
              JOIN file f ON f.node_id = e.dst_node_id JOIN file_change fc ON fc.edge_id = e.id
             WHERE e.src_node_id = %s AND e.edge_type = 'modifies' ORDER BY f.path
            """, (self.nodes[key],)).fetchall()]

    def test_edges_statuses_and_merges(self) -> None:
        self.cursor("-1 hour")
        got = self.run_pass()
        self.assertEqual(got.outcome, "ok", got.error)
        self.assertEqual(self.changes("root"), [("a.py", "added", "git_diff_tree"),
                                                ("b.py", "added", "git_diff_tree")])
        self.assertEqual(self.changes("two"), [("a.py", "modified", "git_diff_tree"),
                                               ("b.py", "deleted", "git_diff_tree")])
        # The merge brought in what feat added, against its first parent, under its own name.
        self.assertEqual(self.changes("merge"), [("sp ace.txt", "added", "git_merge_first_parent")])
        self.assertEqual(self.changes("empty"), [])
        self.assertEqual(got.merges, 1)
        self.assertEqual(got.files_added, 3)
        self.assertEqual(got.edges_added, 6)
        # The edge's time is the commit's, like every other commit edge.
        row = self.conn.execute(
            "SELECT bool_and(e.valid_from = c.committed_at AND e.observed_at = c.committed_at "
            "AND e.source_ref = c.sha AND e.evidence_tier = 'explicit') AS ok "
            "FROM edge e JOIN commit c ON c.node_id = e.src_node_id WHERE e.edge_type = 'modifies' "
            "AND c.node_id = ANY(%s)", (list(self.nodes.values()),)).fetchone()
        self.assertTrue(row["ok"])

    def test_every_commit_is_accounted_for_on_both_sides(self) -> None:
        self.cursor("-1 hour")
        got = self.run_pass()
        outcomes = dict((r["commit_node_id"], (r["outcome"], r["files"])) for r in self.conn.execute(
            "SELECT commit_node_id, outcome, files FROM commit_files WHERE commit_node_id = ANY(%s)",
            ([*self.nodes.values(), self.ghost],)).fetchall())
        self.assertEqual(outcomes[self.ghost], ("not_in_clone", 0))
        self.assertEqual(outcomes[self.nodes["empty"]], ("extracted", 0))  # looked at, nothing changed
        self.assertEqual(len(outcomes), len(self.nodes) + 1)
        self.assertEqual((got.graph_commits, got.extracted, got.not_in_clone), (6, 5, 1))
        # `three` is on main in the clone and not in the graph, and was committed after the
        # (back-dated) last poll, so it is clone-only and explained.
        self.assertEqual((got.clone_only_in_window, got.clone_only_after_last_poll, got.unexplained), (1, 1, 0))
        recorded = self.conn.execute(
            "SELECT outcome, graph_commits, not_in_clone, clone_only_in_window, edges_added "
            "FROM file_ingestion_pass WHERE repo_node_id = %s", (self.repo,)).fetchone()
        self.assertEqual(tuple(recorded.values()), ("ok", 6, 1, 1, 6))

    def test_a_clone_only_commit_the_poll_could_have_seen_is_unexplained(self) -> None:
        self.cursor("+1 hour")  # the last poll ran after every commit was made
        self.assertEqual(self.run_pass().unexplained, 1)

    def test_a_second_pass_changes_nothing(self) -> None:
        self.cursor("-1 hour")
        self.run_pass()
        before = self.conn.execute("SELECT count(*) AS n FROM edge e JOIN node n ON n.id = e.src_node_id "
                                   "WHERE n.repo_node_id = %s AND e.edge_type = 'modifies'", (self.repo,)).fetchone()
        again = self.run_pass()
        self.assertEqual((again.extracted, again.already_extracted, again.not_in_clone), (0, 5, 1))
        self.assertEqual((again.files_added, again.edges_added), (0, 0))
        after = self.conn.execute("SELECT count(*) AS n FROM edge e JOIN node n ON n.id = e.src_node_id "
                                  "WHERE n.repo_node_id = %s AND e.edge_type = 'modifies'", (self.repo,)).fetchone()
        self.assertEqual(before, after)

    def test_dg_status_shows_the_figures(self) -> None:
        from decision_graph import cli

        self.cursor("+1 hour")
        self.run_pass()
        mine = [p for p in cli.file_ingestion(self.conn) if p["repo_node_id"] == self.repo]
        self.assertEqual(len(mine), 1)
        with unittest.mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            text = "\n".join(cli._file_lines(mine))
        self.assertIn("3 files, 6 file changes", text)
        self.assertIn("(5 of 6 commits read)", text)
        self.assertIn("1 graph commits not in the clone", text)
        self.assertIn("1 unexplained", text)
        self.assertIn("force-pushed or deleted PR branch", text)

    def test_a_clone_that_fails_is_recorded_not_raised(self) -> None:
        from decision_graph import files

        got = files.ingest_files(self.ctx, remote=str(Path(self.tmp.name) / "no-such-repo"))
        self.assertEqual(got.outcome, "clone_failed")
        self.assertTrue(got.error)
        row = self.conn.execute("SELECT outcome, error FROM file_ingestion_pass WHERE repo_node_id = %s",
                                (self.repo,)).fetchone()
        self.assertEqual(row["outcome"], "clone_failed")
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM commit_files WHERE commit_node_id = ANY(%s)",
                                           (list(self.nodes.values()),)).fetchone()["n"], 0)


if __name__ == "__main__":
    unittest.main()
