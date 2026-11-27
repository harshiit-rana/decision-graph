"""Following files across renames (#149): exact-content renames from the clone, and --path history.

The pairing rule is pure and runs anywhere. The rest is a seeded git repository on disk, one file
pass over matching commit nodes, and `dg query --path` against what it wrote.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from unittest import mock

from decision_graph import gitclone
from decision_graph.files import exact_renames

DSN = os.environ.get("DATABASE_URL")

BLOB_A = "a" * 40
BLOB_B = "b" * 40


def deleted(path, blob=BLOB_A, mode="100644"):
    return gitclone.Change("deleted", path, blob, gitclone.NULL_SHA, mode, "000000")


def added(path, blob=BLOB_A, mode="100644"):
    return gitclone.Change("added", path, gitclone.NULL_SHA, blob, "000000", mode)


class PairingRuleTest(unittest.TestCase):
    def test_one_delete_and_one_add_of_the_same_blob_is_a_rename(self) -> None:
        self.assertEqual(exact_renames([deleted("a.py"), added("b.py")]), ([("a.py", "b.py")], 0))

    def test_different_content_is_never_paired(self) -> None:
        # Moved and edited in one commit: git -M might call it a rename; this rule doesn't.
        self.assertEqual(exact_renames([deleted("a.py"), added("b.py", BLOB_B)]), ([], 0))

    def test_a_blob_on_one_side_more_than_once_is_counted_not_guessed(self) -> None:
        got = exact_renames([deleted("LICENSE"), deleted("docs/LICENSE"), added("LICENSE.txt")])
        self.assertEqual(got, ([], 1))
        got = exact_renames([deleted("LICENSE"), added("a/LICENSE"), added("b/LICENSE")])
        self.assertEqual(got, ([], 2))

    def test_the_empty_file_and_submodules_are_never_paired(self) -> None:
        empty = gitclone.EMPTY_BLOB
        self.assertEqual(exact_renames([deleted("x/__init__.py", empty), added("y/__init__.py", empty)]),
                         ([], 0))
        self.assertEqual(exact_renames([deleted("vendor/lib", mode="160000"),
                                        added("third_party/lib", mode="160000")]), ([], 0))

    def test_a_file_stays_a_file(self) -> None:
        # The executable bit may change; a file becoming a symlink is not a rename.
        self.assertEqual(exact_renames([deleted("run.sh", mode="100644"), added("bin/run", mode="100755")]),
                         ([("run.sh", "bin/run")], 0))
        self.assertEqual(exact_renames([deleted("a"), added("b", mode="120000")]), ([], 0))

    def test_modified_paths_play_no_part(self) -> None:
        m = gitclone.Change("modified", "a.py", BLOB_B, BLOB_A, "100644", "100644")
        self.assertEqual(exact_renames([m, added("b.py")]), ([], 0))


class RawParsingTest(unittest.TestCase):
    """`Clone.changes` reads `--raw -z`; a path that looks like a sha or like metadata is a path."""

    def test_blob_ids_modes_and_hostile_paths(self) -> None:
        sha = "1" * 40
        out = (f"{sha}\0:000000 100644 {gitclone.NULL_SHA} {BLOB_A} A\0{'2' * 40}\0"
               f":100644 000000 {BLOB_A} {gitclone.NULL_SHA} D\0:odd name\0").encode()
        clone = gitclone.Clone(Path("unused"), "https://github.com/o/r.git")
        with mock.patch.object(gitclone.Clone, "git", return_value=out):
            got = clone.changes([sha])
        self.assertEqual(got[sha], [
            gitclone.Change("added", "2" * 40, gitclone.NULL_SHA, BLOB_A, "000000", "100644"),
            gitclone.Change("deleted", ":odd name", BLOB_A, gitclone.NULL_SHA, "100644", "000000"),
        ])


def _git(cwd: Path, *args: str, when: int | None = None) -> str:
    env = dict(os.environ)
    if when is not None:
        stamp = f"{1_700_000_000 + when * 3600} +0000"
        env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
    out = subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "user.name=t", "-c", "user.email=t@t",
                          "-c", "init.defaultBranch=main", *args],
                         cwd=cwd, capture_output=True, text=True, check=True, env=env)
    return out.stdout.strip()


@unittest.skipUnless(DSN, "DATABASE_URL not set")
@unittest.skipUnless(shutil.which("git"), "git not installed")
class RenameHistoryTest(unittest.TestCase):
    """A repository whose history has every shape the rule has to get right."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        src = Path(cls.tmp.name) / "src"
        src.mkdir()
        _git(src, "init", "-q")
        cls.src, cls.shas, cls.hour = src, {}, 0

        def write(name, text):
            (src / name).parent.mkdir(parents=True, exist_ok=True)
            (src / name).write_text(text, encoding="utf-8", newline="\n")
            _git(src, "add", name)

        def commit(key, *ops):
            for op in ops:
                op()
            cls.hour += 1
            _git(src, "commit", "-q", "--allow-empty", "-m", key, when=cls.hour)
            cls.shas[key] = _git(src, "rev-parse", "HEAD")

        mv = lambda a, b: (lambda: _git(src, "mv", a, b))  # noqa: E731
        rm = lambda a: (lambda: _git(src, "rm", "-q", a))  # noqa: E731
        w = lambda a, t: (lambda: write(a, t))  # noqa: E731
        commit("root", w("a.py", "the original a\n"), w("d.py", "d one\n"), w("x.py", "x\n"),
               w("L1", "license\n"), w("L2", "license\n"), w("e1", ""), w("m.py", "m\n"))
        commit("a_to_b", mv("a.py", "b.py"))                     # A -> B
        commit("edit_b", w("b.py", "the original a\nand more\n"))
        commit("b_to_c", mv("b.py", "c.py"))                     # B -> C
        commit("new_a", w("a.py", "a different file at the old path\n"))  # the old path, reused
        commit("move_edit", rm("d.py"), w("e.py", "d one, edited\n"))     # moved and edited
        commit("dupes", rm("L1"), rm("L2"), w("L3", "license\n"), w("L4", "license\n"))
        commit("empty", rm("e1"), w("e2", ""))
        commit("x_to_y", mv("x.py", "y.py"))                     # a cycle: x -> y ...
        commit("y_to_x", mv("y.py", "x.py"))                     # ... -> x
        _git(src, "checkout", "-q", "-b", "feat")
        commit("m_to_n", mv("m.py", "n.py"))                     # a branch rename...
        _git(src, "checkout", "-q", "main")
        commit("main_side", w("c.py", "the original a\nand more\nmain\n"))
        cls.hour += 1
        _git(src, "merge", "-q", "--no-ff", "feat", "-m", "merge", when=cls.hour)  # ...repeated here
        cls.shas["merge"] = _git(src, "rev-parse", "HEAD")
        cls.times = {k: datetime.fromisoformat(_git(src, "log", "-1", "--format=%cI", v))
                     for k, v in cls.shas.items()}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def setUp(self) -> None:
        from decision_graph import db

        self.conn = db.connect(DSN)
        self.conn.execute("SET TIME ZONE 'UTC'")
        self.seed()

    def seed(self) -> None:
        from decision_graph import extractors
        from decision_graph.config import Settings

        self.repo = self.conn.execute(
            "INSERT INTO node (node_type, external_id) VALUES ('repository', %s) RETURNING id",
            (f"zz-renames-{uuid.uuid4().hex[:12]}",)).fetchone()["id"]
        self.nodes = {}
        for key, sha in self.shas.items():
            nid = self.conn.execute(
                "INSERT INTO node (node_type, repo_node_id, external_id, title) VALUES ('commit', %s, %s, %s) "
                "RETURNING id", (self.repo, sha, key)).fetchone()["id"]
            self.conn.execute("INSERT INTO commit (node_id, sha, committed_at) VALUES (%s, %s, %s)",
                              (nid, sha, self.times[key]))
            self.nodes[key] = nid
        self.conn.commit()
        self.ctx = extractors.Context(
            conn=self.conn, client=None,  # type: ignore[arg-type]
            settings=Settings(database_url=DSN, github_token="x", target_repo="o/r",
                              clone_dir=tempfile.mkdtemp(dir=self.tmp.name)),
            repo_node_id=self.repo)
        self.figures = self.run_pass()
        self.assertEqual(self.figures.outcome, "ok", self.figures.error)

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.execute("DELETE FROM node WHERE id = %s", (self.repo,))
        self.conn.commit()
        self.conn.close()

    def run_pass(self):
        from decision_graph import files

        return files.ingest_files(self.ctx, remote=str(self.src))

    def renames(self) -> list[tuple[str, str, str, str]]:
        """(old path, new path, commit key, extractor), every file_rename row."""
        keys = {v: k for k, v in self.nodes.items()}
        return sorted((r["old"], r["new"], keys[r["commit_node_id"]], r["extractor"]) for r in self.conn.execute(
            """
            SELECT o.path AS old, n.path AS new, fr.commit_node_id, e.extractor
              FROM edge e JOIN file_rename fr ON fr.edge_id = e.id
              JOIN file o ON o.node_id = e.dst_node_id JOIN file n ON n.node_id = e.src_node_id
              JOIN node s ON s.id = e.src_node_id
             WHERE e.edge_type = 'renamed_from' AND s.repo_node_id = %s
            """, (self.repo,)).fetchall())

    def query(self, path):
        from decision_graph import path_query

        return path_query.query(self.conn, path, repo_node_id=self.repo, max_depth=3)

    def touched(self, path) -> set[str]:
        keys = {v: k for k, v in self.nodes.items()}
        return {keys[t.node_id] for t in self.query(path).touches}

    # -- what the pass records ------------------------------------------------------------

    def test_exact_renames_only_each_with_its_commit(self) -> None:
        self.assertEqual(self.renames(), [
            ("a.py", "b.py", "a_to_b", "git_exact_rename"),
            ("b.py", "c.py", "b_to_c", "git_exact_rename"),
            # The branch's rename, and the merge's first-parent diff repeating it: one edge, two
            # commits, neither overwriting the other.
            ("m.py", "n.py", "m_to_n", "git_exact_rename"),
            ("m.py", "n.py", "merge", "git_exact_rename"),
            ("x.py", "y.py", "x_to_y", "git_exact_rename"),
            ("y.py", "x.py", "y_to_x", "git_exact_rename"),
        ])
        # Moved-and-edited (d -> e), duplicate content (L1, L2 -> L3, L4) and the empty file
        # (e1 -> e2) are not renames here; the duplicates are counted.
        self.assertEqual(self.figures.renames_ambiguous, 2)
        self.assertEqual(self.figures.renames_added, 6)
        row = self.conn.execute(
            "SELECT bool_and(e.evidence_tier = 'explicit' AND e.tag = 'explicit') AS ok, count(*) AS n "
            "FROM edge e JOIN node s ON s.id = e.src_node_id "
            "WHERE e.edge_type = 'renamed_from' AND s.repo_node_id = %s", (self.repo,)).fetchone()
        self.assertEqual((row["ok"], row["n"]), (True, 5))

    def test_edges_added_still_means_modifies_edges(self) -> None:
        n = self.conn.execute(
            "SELECT count(*) AS n FROM edge e JOIN node s ON s.id = e.src_node_id "
            "WHERE e.edge_type = 'modifies' AND s.repo_node_id = %s", (self.repo,)).fetchone()["n"]
        self.assertEqual(self.figures.edges_added, n)

    def test_a_second_pass_adds_nothing(self) -> None:
        again = self.run_pass()
        self.assertEqual((again.renames_added, again.renames_backfilled, again.edges_added), (0, 0, 0))

    def test_commits_read_before_rename_detection_are_looked_at_once(self) -> None:
        # As a database migrated past 0022 with commits read under #148 looks: every commit read,
        # no renames, renames_read false. (Edges can't be deleted (ADR 0009), so start over.)
        from decision_graph import files

        self.conn.execute("DELETE FROM node WHERE id = %s", (self.repo,))
        self.conn.commit()
        with mock.patch.object(files, "_write_renames"):
            self.seed()
        self.conn.execute("UPDATE commit_files SET renames_read = false WHERE commit_node_id = ANY(%s)",
                          (list(self.nodes.values()),))
        self.conn.commit()
        self.assertEqual(self.renames(), [])
        real = gitclone.Clone.changes
        with mock.patch.object(gitclone.Clone, "changes", autospec=True, side_effect=real) as spy:
            got = self.run_pass()
        self.assertEqual(got.renames_backfilled, len(self.nodes))
        self.assertEqual(got.renames_added, 6)
        self.assertEqual(got.extracted, 0)
        # Only commits with both a deleted and an added path were sent to git.
        asked = {s for call in spy.call_args_list for s in call.args[1]}
        both = {"a_to_b", "b_to_c", "move_edit", "dupes", "empty", "x_to_y", "y_to_x", "m_to_n", "merge"}
        self.assertEqual(asked, {self.shas[k] for k in both})
        self.assertEqual(len(self.renames()), 6)
        self.assertEqual(self.run_pass().renames_backfilled, 0)

    def test_a_rename_needs_two_files_of_one_repository(self) -> None:
        import psycopg

        from decision_graph import db

        a = self.conn.execute("SELECT node_id FROM file f JOIN node n ON n.id = f.node_id "
                              "WHERE n.repo_node_id = %s AND f.path = 'c.py'", (self.repo,)).fetchone()["node_id"]
        with self.assertRaises(psycopg.errors.CheckViolation):
            db.upsert_explicit_edge(self.conn, src=a, dst=self.nodes["root"], edge_type="renamed_from",
                                    extractor="test")

    def test_a_snapshot_keeps_the_renames(self) -> None:
        # #122's snapshot is how the only graph copy is protected; it must carry file_rename,
        # the renamed_from edges, and get past both 0022 triggers on import.
        import psycopg

        from decision_graph import db, snapshot
        from tests.test_snapshot import MIGRATIONS, ROOT, _dsn_for

        if not self.conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()["rolsuper"]:
            self.skipTest("needs a superuser to create a scratch database")
        name = "dg_snapshot_renames_dst"
        admin = psycopg.connect(DSN, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        admin.execute(f"CREATE DATABASE {name}")
        self.addCleanup(lambda: admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
        archive = Path(self.tmp.name) / f"renames-{uuid.uuid4().hex[:8]}.dgsnap"
        snapshot.export(self.conn, archive, project_dir=ROOT)
        dst = db.connect(_dsn_for(name))
        try:
            snapshot.import_(dst, archive, directory=MIGRATIONS)
            mine = """
                SELECT count(*) AS n FROM file_rename fr JOIN edge e ON e.id = fr.edge_id
                  JOIN node s ON s.id = e.src_node_id
                 WHERE e.edge_type = 'renamed_from' AND s.repo_node_id = %s"""
            self.assertEqual(dst.execute(mine, (self.repo,)).fetchone()["n"], 6)
            self.assertEqual(dst.execute(mine, (self.repo,)).fetchone(),
                             self.conn.execute(mine, (self.repo,)).fetchone())
        finally:
            dst.close()

    def test_documents_from_before_149_still_validate(self) -> None:
        # v1 only gains. Kind "path" shipped (2f02f4a) without `renames` or `renames_followed`,
        # and with the gap code renames_not_followed; such a document must still validate.
        from decision_graph import contract, query
        from tests.test_contract import SCHEMA, validate

        for path in ("c.py", "no/such.py"):
            with self.subTest(path=path):
                doc, _ = query.path_document(self.conn, path, repo_node_id=self.repo, depth=3,
                                             max_paths=None, list_all=False, quotes="all")
                old = json.loads(contract.dumps(doc))
                del old["renames"]
                del old["file_coverage"]["renames_followed"]
                for gap in old["gaps"]:
                    if gap["code"] == "renames_exact_only":
                        gap["code"] = "renames_not_followed"
                self.assertIn("renames_not_followed", [g["code"] for g in old["gaps"]])
                self.assertEqual(validate(old, SCHEMA), [])

    # -- dg query --path ------------------------------------------------------------------

    def test_a_chain_resolves_from_its_newest_path(self) -> None:
        r = self.query("c.py")
        self.assertEqual([(x.direction, x.hop) for x in r.renames], [("earlier", 1), ("earlier", 2)])
        self.assertEqual(sorted(f["path"] for f in r.renamed_files.values()), ["a.py", "b.py"])
        # Everything the file went through, and not the later, unrelated file at its old path.
        self.assertEqual(self.touched("c.py"), {"root", "a_to_b", "edit_b", "b_to_c", "main_side"})

    def test_a_chain_resolves_from_its_oldest_path(self) -> None:
        r = self.query("a.py")
        self.assertEqual([(x.direction, x.hop) for x in r.renames], [("later", 1), ("later", 2)])
        # a.py's own history (both lives of the path) plus where the original went from a_to_b on.
        self.assertEqual(self.touched("a.py"), {"root", "a_to_b", "new_a", "edit_b", "b_to_c", "main_side"})

    def test_a_middle_path_goes_both_ways(self) -> None:
        r = self.query("b.py")
        self.assertEqual(sorted((x.direction, x.hop) for x in r.renames), [("earlier", 1), ("later", 1)])
        # a.py only up to the rename (not new_a), c.py only from its rename on.
        self.assertEqual(self.touched("b.py"), {"root", "a_to_b", "edit_b", "b_to_c", "main_side"})

    def test_a_cycle_ends(self) -> None:
        r = self.query("x.py")
        self.assertEqual(sorted((x.direction, x.hop) for x in r.renames), [("earlier", 1), ("later", 1)])
        self.assertEqual([f["path"] for f in r.renamed_files.values()], ["y.py"])
        self.assertFalse(r.rename_chain_cut)
        self.assertEqual(self.touched("x.py"), {"root", "x_to_y", "y_to_x"})

    def test_the_hop_bound_is_said(self) -> None:
        from decision_graph import path_query

        with mock.patch.object(path_query, "MAX_RENAME_HOPS", 1):
            r = self.query("c.py")
            self.assertNotIn("root", self.touched("c.py"))
        self.assertEqual(len(r.renames), 1)
        self.assertTrue(r.rename_chain_cut)
        self.assertIn("rename_chain_cut", [g["code"] for g in path_query.gaps(r)])

    def test_moved_and_edited_is_not_followed(self) -> None:
        self.assertEqual(self.query("e.py").renames, [])
        self.assertEqual(self.touched("e.py"), {"move_edit"})

    def test_text_shows_each_rename_as_gits_record(self) -> None:
        from decision_graph import path_query

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            path_query.render_text(self.conn, self.query("c.py"), list_all=False, out=out)
        text = out.getvalue()
        self.assertIn("renamed    a.py → b.py", text)
        self.assertIn("renamed    b.py → c.py", text)
        self.assertIn(path_query.RENAME_LABEL, text)
        self.assertIn("Counted with the commits under its 2 other paths, through 2 renames", text)
        self.assertIn(path_query.RENAMES_CAVEAT, text.replace("\n    ", " "))

    def test_json_carries_the_rename_edges_and_validates(self) -> None:
        from decision_graph import contract, query
        from tests.test_contract import SCHEMA, validate

        doc, _ = query.path_document(self.conn, "c.py", repo_node_id=self.repo, depth=3, max_paths=None,
                                     list_all=True, quotes="all")
        plain = json.loads(contract.dumps(doc))
        self.assertEqual(validate(plain, SCHEMA), [])
        self.assertEqual([(x["old_file"]["title"], x["new_file"]["title"], x["evidence_tier"], x["extractor"])
                          for x in plain["renames"]],
                         [("b.py", "c.py", "explicit", "git_exact_rename"),
                          ("a.py", "b.py", "explicit", "git_exact_rename")])
        # Paths stay in `title` only.
        for x in plain["renames"]:
            for f in (x["old_file"], x["new_file"]):
                self.assertEqual((f["external_id"], f["ref"]), (None, "file"))
        self.assertEqual(plain["file_coverage"]["renames_followed"], 2)
        used = {e["edge_id"]: e["edge_type"] for e in plain["provenance"]["used"]["edges"]}
        for x in plain["renames"]:
            self.assertEqual(used.get(x["edge_id"]), "renamed_from")


if __name__ == "__main__":
    unittest.main()
