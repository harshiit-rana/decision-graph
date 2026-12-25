"""`dg query --path` (#150): a file or directory as the start.

Unit tests need no database. The fixture tests seed one small repository inside a transaction
that is rolled back: a file touched by a commit that implements a Decision (own thread), one that
reaches a Decision only through another thread, one only by an inferred edge, one with none, plus
files whose names are hostile (an escape sequence, `%`, `_`). The text and JSON goldens are built
from it, with database ids replaced by their order of appearance so they are byte-stable.
Regenerate with DG_REGEN_GOLDEN=1 and read the diff.
"""

from __future__ import annotations

import io
import json
import os
import unittest
from argparse import Namespace
from pathlib import Path

from decision_graph import contract, path_query, query
from tests.proposal_fixture import accepted_proposal
from tests.test_contract import SCHEMA, validate

DSN = os.environ.get("DATABASE_URL")
GOLDEN = Path(__file__).resolve().parent / "golden" / "path"
ESC = "\x1b"


class NormaliseTest(unittest.TestCase):
    def test_spelling_git_never_produces_is_removed(self) -> None:
        for given, want in [
            ("src/app.py", ("src/app.py", False)),
            ("./src/app.py", ("src/app.py", False)),
            ("/src/app.py", ("src/app.py", False)),
            ("src//app.py", ("src/app.py", False)),
            ("src/", ("src", True)),
            ("./././src/", ("src", True)),
        ]:
            with self.subTest(given=given):
                self.assertEqual(path_query.normalise(given), want)

    def test_nothing_is_resolved(self) -> None:
        # `..` is data: it matches a stored path containing `..` or nothing at all.
        self.assertEqual(path_query.normalise("../etc/passwd"), ("../etc/passwd", False))
        self.assertEqual(path_query.normalise("src/../x"), ("src/../x", False))

    def test_an_empty_or_root_path_is_refused_with_a_sentence(self) -> None:
        for given in ("", ".", "/", "./", "//"):
            with self.subTest(given=given):
                with self.assertRaisesRegex(path_query.PathError, "file or directory"):
                    path_query.normalise(given)


class ArgumentTest(unittest.TestCase):
    def args(self, **kw) -> Namespace:
        base = dict(mode="why", as_of=None, as_recorded=None, limit=None, format="text",
                    depth=3, max_paths=None, quotes="all")
        return Namespace(**{**base, **kw})

    def test_options_it_does_not_take_are_refused_not_ignored(self) -> None:
        for kw, says in [
            ({"mode": "impact"}, "--mode why only"),
            ({"mode": "attempts"}, "--mode why only"),
            ({"as_of": "2026-01-01"}, "--as-of"),
            ({"as_recorded": "2026-01-01"}, "--as-of or --as-recorded"),
            ({"limit": 2}, "--limit"),
            ({"format": "mermaid"}, "no mermaid diagram"),
            ({"depth": 0}, "--depth 0"),
            ({"max_paths": 0}, "--max-paths 0"),
            ({"quotes": "maintainers"}, "--quotes applies to --format json"),
        ]:
            with self.subTest(**kw):
                self.assertIn(says, query.path_argument_error(self.args(**kw)))
        self.assertIsNone(query.path_argument_error(self.args()))
        self.assertIsNone(query.path_argument_error(self.args(format="json", quotes="maintainers")))

    def test_exactly_one_start(self) -> None:
        for argv in (["--format", "json"], ["foo", "--path", "x", "--format", "json"]):
            with self.subTest(argv=argv):
                out = io.StringIO()
                with unittest.mock.patch("sys.stdout", out), \
                     unittest.mock.patch("sys.stderr", io.StringIO()), \
                     unittest.mock.patch.dict(os.environ, {"DATABASE_URL": "postgresql://x"}):
                    code = query.main(argv)
                self.assertEqual(code, 2)
                doc = json.loads(out.getvalue())  # JSON on every exit, as #82 requires
                self.assertEqual(doc["kind"], "error")
                self.assertIn("give one start", doc["error"]["message"])


class FixedTextTest(unittest.TestCase):
    def test_no_system_sentence_carries_a_placeholder_for_repository_text(self) -> None:
        # Rule 2 of the contract: repository text sits in its own fields. Every fixed sentence
        # here is fixed, so none has a slot a path could be put into.
        for table in (path_query.REFUSALS, path_query.GAPS):
            for code, text in table.items():
                with self.subTest(code=code):
                    self.assertNotIn("{", text)

    def test_the_cli_forwards_everything_in_order(self) -> None:
        # The `dg` parser used to take the value of a forwarded flag for the positional:
        # `dg query --path p --format json` became the query "json".
        from decision_graph import cli

        seen = {}
        with unittest.mock.patch("decision_graph.query.main",
                                 side_effect=lambda argv: seen.setdefault("q", argv) and 0), \
             unittest.mock.patch("decision_graph.context.main",
                                 side_effect=lambda argv: seen.setdefault("c", argv) and 0), \
             unittest.mock.patch.object(cli, "load_env_into_os"), \
             unittest.mock.patch.object(cli, "use_role_dsn"):
            cli.main(["query", "--path", "src/app.py", "--format", "json", "--all"])
            cli.main(["query", "--format", "json", "change default redirect"])
            cli.main(["context", "--path", "src/", "--max-paths", "2"])
        self.assertEqual(seen["q"], ["--path", "src/app.py", "--format", "json", "--all"])
        self.assertEqual(seen["c"], ["--path", "src/", "--max-paths", "2"])

    def test_a_flag_before_the_query_reaches_dg_query_intact(self) -> None:
        from decision_graph import cli

        got = []
        with unittest.mock.patch("decision_graph.query.main",
                                 side_effect=lambda argv: got.append(argv) or 0), \
             unittest.mock.patch.object(cli, "load_env_into_os"), \
             unittest.mock.patch.object(cli, "use_role_dsn"):
            cli.main(["query", "--format", "json", "change default redirect"])
        self.assertEqual(got, [["--format", "json", "change default redirect"]])


def canonical(doc):
    """Database ids replaced by their order of first appearance; the engine block fixed."""
    ids: dict[tuple[str, int], int] = {}

    def walk(v, key=None):
        if isinstance(v, dict):
            return {k: walk(x, k) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x, key) for x in v]
        if isinstance(v, int) and not isinstance(v, bool) and key and (
                key.endswith("node_id") or key.endswith("edge_id") or key == "nodes"):
            space = "edge" if "edge" in key else "node"
            return f"{space}#{ids.setdefault((space, v), sum(1 for s, _ in ids if s == space) + 1)}"
        return v

    import re

    # A thread key names its repository's node id (`thread:<id>:...`, migration 0011).
    doc = json.loads(re.sub(r"thread:\d+:", "thread:R:", contract.dumps(doc)))
    doc["provenance"]["engine"] = "(fixed)"
    for e in doc["provenance"]["used"]["edges"]:
        e["created_at"] = "(fixed)"
    doc = walk(doc)
    doc["provenance"]["used"]["edges"] = [{**e, "edge_id": e["edge_id"]} for e in
                                          doc["provenance"]["used"]["edges"]]
    return doc


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class PathFixture(unittest.TestCase):
    """The seeded repository, without tests of its own; `test_unexplained` reuses it (#186)."""

    def setUp(self) -> None:
        from decision_graph import db

        self.conn = db.connect(DSN)
        self.conn.execute("SET CONSTRAINTS ALL DEFERRED")
        # The goldens print timestamps; without this they'd carry this machine's zone (CI is UTC).
        self.conn.execute("SET TIME ZONE 'UTC'")
        self.repo =self.node("repository", "o/pathfix", "o/pathfix", repo=None)
        self.seed()

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    # -- fixture ---------------------------------------------------------------------------

    def node(self, node_type, external_id, title, *, repo="self", thread=None) -> int:
        repo_id = self.repo if repo == "self" else repo
        return self.conn.execute(
            "INSERT INTO node (node_type, external_id, repo_node_id, title, url, thread_key) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (node_type, external_id, repo_id, title,
             None if node_type in ("file", "decision")
             else f"https://example.invalid/{node_type}/{external_id}",
             thread)).fetchone()["id"]

    def edge(self, src, dst, edge_type, tier="explicit") -> int:
        tag = "inferred" if tier == "inferred" else "explicit"
        # ...and, since #195, an accepted proposal behind it (migration 0025).
        proposal = accepted_proposal(self.conn, src, dst, edge_type) if tag == "inferred" else None
        return self.conn.execute(
            "INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, extractor, "
            "relevance, valid_from, observed_at, proposed_edge_id) VALUES (%s, %s, %s, %s, %s, "
            "'test_fixture', %s, '2026-01-01', '2026-01-01', %s) RETURNING id",
            # An inferred edge needs a relevance over the configured threshold (migration 0001).
            (src, dst, edge_type, tag, tier, 0.99 if tag == "inferred" else None, proposal)).fetchone()["id"]

    def commit(self, sha, message, when, thread=None) -> int:
        nid = self.node("commit", sha, message, thread=thread)
        self.conn.execute("INSERT INTO commit (node_id, sha, message, committed_at) "
                          "VALUES (%s, %s, %s, %s)", (nid, sha, message, when))
        return nid

    def file(self, path, repo="self") -> int:
        nid = self.node("file", path, path, repo=repo)
        self.conn.execute("INSERT INTO file (node_id, path) VALUES (%s, %s)", (nid, path))
        return nid

    def touch(self, commit, file, change="modified") -> None:
        eid = self.edge(commit, file, "modifies")
        self.conn.execute("INSERT INTO file_change (edge_id, change) VALUES (%s, %s)", (eid, change))

    def key(self, n) -> str:
        # The real format: migration 0011 requires a Decision's key to name its repository.
        return f"thread:{self.repo}:{n}"

    def thread(self, n, title, *, decision=True):
        key = self.key(n)
        issue = self.node("issue", str(n), title, thread=key)
        self.conn.execute("INSERT INTO issue (node_id, number, state) VALUES (%s, %s, 'closed')",
                          (issue, n))
        pr = self.node("pull_request", str(n + 1), f"fix: {title}", thread=key)
        self.conn.execute("INSERT INTO pull_request (node_id, number, state, merged_at) "
                          "VALUES (%s, %s, 'closed', '2026-01-02')", (pr, n + 1))
        d = None
        if decision:
            d = self.node("decision", key, title, thread=key)
            self.conn.execute("INSERT INTO decision (node_id, status, summary) "
                              "VALUES (%s, 'reconstructed', 's')", (d,))
            self.edge(d, issue, "motivated_by")
            self.edge(d, pr, "implemented_by")
        return issue, pr, d

    def seed(self) -> None:
        _, pr_a, self.dec_a = self.thread(100, "make the app configurable")
        issue_b, _, self.dec_b = self.thread(200, "split the helpers module")
        _, pr_c, _ = self.thread(300, "an unrelated change", decision=False)
        _, pr_e, self.dec_e = self.thread(500, "a guessed reason")

        app = self.file("src/app.py")
        helpers = self.file("src/helpers.py")
        self.hostile = self.file(f"docs/{ESC}[31mred.md")
        pct = self.file("src/%.py")
        und = self.file("src/_x.py")

        own = self.commit("a" * 40, "configurable app", "2026-03-01", thread=self.key(100))
        self.edge(pr_a, own, "implements")
        self.touch(own, app)
        self.touch(own, helpers, "added")

        other = self.commit("b" * 40, "touch app on the way", "2026-04-01", thread=self.key(300))
        self.edge(pr_c, other, "implements")
        self.edge(pr_c, issue_b, "references")  # crosses into thread 200
        self.touch(other, app)

        guess = self.commit("c" * 40, "a guess", "2026-05-01", thread=self.key(400))
        self.edge(guess, pr_e, "references", tier="inferred")
        self.touch(guess, app)

        bare = self.commit("d" * 40, "no reason recorded", "2026-06-01")
        self.touch(bare, app)
        self.touch(bare, self.hostile, "deleted")
        self.touch(bare, pct)
        self.touch(bare, und)

        unread = self.commit("e" * 40, "not in the clone", "2026-06-02")
        self.conn.execute("INSERT INTO commit_files (commit_node_id, outcome, files) "
                          "VALUES (%s, 'not_in_clone', 0)", (unread,))
        for c in (own, other, guess, bare):
            self.conn.execute("INSERT INTO commit_files (commit_node_id, outcome, parents, files) "
                              "VALUES (%s, 'extracted', 1, 1)", (c,))
        self.conn.execute("INSERT INTO file_ingestion_pass (repo_node_id, started_at, finished_at, "
                          "outcome) VALUES (%s, '2026-07-01', '2026-07-01', 'ok')", (self.repo,))

    def run_query(self, path, **kw):
        return path_query.query(self.conn, path, repo_node_id=kw.pop("repo", self.repo), **kw)

    def json_doc(self, path, list_all=False, quotes="all", repo="self"):
        repo_id = self.repo if repo == "self" else repo
        return query.path_document(self.conn, path, repo_node_id=repo_id, depth=3,
                                   max_paths=None, list_all=list_all, quotes=quotes)

    def text(self, path, list_all=False) -> str:
        out = io.StringIO()
        path_query.render_text(self.conn, self.run_query(path), list_all=list_all, out=out)
        return out.getvalue()


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class PathQueryTest(PathFixture):
    # -- the acceptance criteria -------------------------------------------------------------

    def test_the_decision_behind_a_file_appears_with_its_trace(self) -> None:
        doc, code = self.json_doc("src/app.py")
        self.assertEqual(code, 0)
        self.assertTrue(doc["found"])
        first = doc["decisions"][0]
        self.assertEqual(first["decision_node_id"], self.dec_a)
        self.assertEqual(first["attribution"], "own_thread")
        self.assertTrue(first["result"]["paths"])
        self.assertTrue(all(p["nodes"][-1]["node_id"] == self.dec_a
                            for p in first["result"]["paths"]))
        self.assertIn("make the app configurable", self.text("src/app.py"))

    def test_the_coverage_line_is_computed_and_counts_only_own_thread(self) -> None:
        doc, _ = self.json_doc("src/app.py")
        c = doc["file_coverage"]
        self.assertEqual((c["commits_touching"], c["with_decision"], c["only_through_other_thread"],
                          c["only_inferred"], c["without_decision"]), (4, 1, 1, 1, 1))
        self.assertEqual((c["graph_commits"], c["commits_files_not_in_clone"],
                          c["commits_files_not_read"]), (5, 1, 0))
        self.assertEqual(c["statement"][0], "1 of 4 commits that touched this file in the window "
                         "belong to a Decision.")
        self.assertEqual([g["attribution"] for g in doc["decisions"]],
                         ["own_thread", "other_thread", "inferred"])

    def test_a_path_outside_the_history_is_a_fixed_refusal(self) -> None:
        for path in ("src/nope.py", "../src/app.py", "src/app.py; rm -rf /", "src/*", "src/a%",
                     "src/_pp.py", "sr", "src/app"):
            with self.subTest(path=path):
                doc, code = self.json_doc(path)
                self.assertEqual(code, 1)
                self.assertFalse(doc["found"])
                self.assertEqual(doc["refusal"]["kind"], "path_not_in_history")
                self.assertEqual(doc["refusal"]["message"], path_query.REFUSALS["path_not_in_history"])
                self.assertEqual(doc["decisions"], [])

    def test_no_file_history_is_not_reported_as_an_absence(self) -> None:
        self.conn.execute("DELETE FROM file_ingestion_pass WHERE repo_node_id = %s", (self.repo,))
        doc, code = self.json_doc("src/nope.py")
        self.assertEqual((code, doc["refusal"]["kind"]), (1, "file_history_not_ingested"))
        self.conn.execute("INSERT INTO file_ingestion_pass (repo_node_id, outcome, error) "
                          "VALUES (%s, 'ok', NULL), (%s, 'clone_failed', 'x')", (self.repo, self.repo))
        doc, _ = self.json_doc("src/nope.py")
        self.assertEqual(doc["refusal"]["kind"], "file_history_not_ingested")

    # -- matching ----------------------------------------------------------------------------

    def test_pattern_characters_are_literal(self) -> None:
        doc, _ = self.json_doc("src/%.py")
        self.assertEqual([f["title"] for f in doc["files"]], ["src/%.py"])
        doc, _ = self.json_doc("src/_x.py")
        self.assertEqual([f["title"] for f in doc["files"]], ["src/_x.py"])

    def test_a_directory_is_everything_under_it_and_not_a_name_prefix(self) -> None:
        doc, code = self.json_doc("src")
        self.assertEqual((code, doc["match"]), (0, "directory"))
        self.assertEqual(sorted(f["title"] for f in doc["files"]),
                         ["src/%.py", "src/_x.py", "src/app.py", "src/helpers.py"])
        self.assertEqual(self.json_doc("src/")[0]["match"], "directory")

    def test_a_windows_path_is_tried_after_the_stored_form(self) -> None:
        doc, _ = self.json_doc("src\\app.py")
        self.assertEqual((doc["match"], doc["path"]), ("file", "src/app.py"))

    def test_a_path_in_two_repositories_needs_repo(self) -> None:
        other = self.node("repository", "o/second", "o/second", repo=None)
        self.file("src/app.py", repo=other)
        with self.assertRaisesRegex(path_query.PathError, "o/pathfix, o/second.*--repo"):
            path_query.query(self.conn, "src/app.py")
        self.assertEqual(self.run_query("src/app.py").repo_node_id, self.repo)

    def test_a_failed_latest_pass_is_said_in_text_too(self) -> None:
        self.conn.execute("INSERT INTO file_ingestion_pass (repo_node_id, started_at, finished_at, "
                          "outcome, error) VALUES (%s, '2026-08-01', '2026-08-01', 'clone_failed', "
                          "'x')", (self.repo,))
        self.assertIn(path_query.GAPS["file_history_stale"], self.text("src/app.py"))
        doc, _ = self.json_doc("src/app.py")
        self.assertIn("file_history_stale", [g["code"] for g in doc["gaps"]])

    def test_coverage_names_the_repository_asked_about(self) -> None:
        # With two repositories, "the only repository" doesn't exist: coverage must come from the
        # one --repo named (finish_from_db alone would have fallen back to none).
        self.node("repository", "o/second", "o/second", repo=None)
        for path in ("src/app.py", "src/nope.py"):
            with self.subTest(path=path):
                doc, _ = self.json_doc(path)
                self.assertEqual(doc["coverage"]["repository"]["name"], "o/pathfix")

    def test_a_file_touched_only_by_commits_without_a_decision(self) -> None:
        doc, code = self.json_doc("src/_x.py", list_all=True)
        self.assertEqual((code, doc["found"], doc["refusal"]["kind"]), (0, False, "no_rationale_recorded"))
        self.assertEqual(doc["without_decision"]["count"], 1)
        self.assertEqual(doc["without_decision"]["commits"][0]["changes"][0]["change"], "modified")

    # -- safety ------------------------------------------------------------------------------

    def test_a_hostile_file_name_never_reaches_the_terminal_raw(self) -> None:
        for start in (f"docs/{ESC}[31mred.md", "docs"):
            with self.subTest(start=repr(start)):
                text = self.text(start, list_all=True)
                self.assertNotIn(ESC, text)
        self.assertIn("red.md", self.text(f"docs/{ESC}[31mred.md"))

    def test_a_commit_also_reaching_a_decision_otherwise_says_how(self) -> None:
        # The own-thread commit and an inferred one reach different Decisions here, so add an
        # inferred link to the first Decision's work and check the second commit is labelled.
        guess = self.conn.execute("SELECT node_id FROM commit WHERE sha = %s",
                                  ("c" * 40,)).fetchone()["node_id"]
        pr_a = self.conn.execute("SELECT id FROM node WHERE node_type = 'pull_request' AND "
                                 "external_id = '101' AND repo_node_id = %s",
                                 (self.repo,)).fetchone()["id"]
        self.edge(guess, pr_a, "references", tier="inferred")
        doc, _ = self.json_doc("src/app.py")
        own = next(g for g in doc["decisions"] if g["decision_node_id"] == self.dec_a)
        self.assertEqual(own["attribution"], "own_thread")
        self.assertEqual({c["external_id"]: c["attribution"] for c in own["commits"]},
                         {"a" * 40: "own_thread", "c" * 40: "inferred"})
        self.assertEqual(doc["file_coverage"]["with_decision"], 1)  # the inferred one isn't counted
        self.assertIn("(only by inferred edges)", self.text("src/app.py"))

    def test_the_path_is_repository_text_and_only_in_title(self) -> None:
        doc, _ = self.json_doc("docs")
        f = doc["files"][0]
        self.assertEqual((f["title"], f["external_id"], f["ref"]), (f"docs/{ESC}[31mred.md", None, "file"))
        self.assertTrue(f["untrusted"])
        for sentence in doc["file_coverage"]["statement"] + [g["detail"] for g in doc["gaps"]]:
            self.assertNotIn("red.md", sentence)
        sup, _ = self.json_doc("docs", quotes="maintainers")
        self.assertIsNone(sup["files"][0]["title"])
        self.assertTrue(sup["files"][0]["suppressed"])

    def test_provenance_lists_the_file_edges_it_read(self) -> None:
        doc, _ = self.json_doc("src/app.py")
        kinds = {e["edge_type"] for e in doc["provenance"]["used"]["edges"]}
        self.assertIn("modifies", kinds)

    # -- the contract ------------------------------------------------------------------------

    def test_every_document_validates(self) -> None:
        for path, kw in [("src/app.py", {}), ("src", {"list_all": True}), ("src/_x.py", {}),
                         ("src/nope.py", {}), ("docs", {"quotes": "maintainers"})]:
            with self.subTest(path=path):
                doc, _ = self.json_doc(path, **kw)
                self.assertEqual(validate(json.loads(contract.dumps(doc)), SCHEMA), [])

    def test_goldens(self) -> None:
        regen = os.environ.get("DG_REGEN_GOLDEN") == "1"
        GOLDEN.mkdir(parents=True, exist_ok=True)
        cases = {
            "file.json": contract.dumps(canonical(self.json_doc("src/app.py")[0])),
            "refused.json": contract.dumps(canonical(self.json_doc("src/nope.py")[0])),
            "file.txt": self.text("src/app.py", list_all=True),
            "directory.txt": self.text("src"),
            "refused.txt": self.text("src/nope.py"),
        }
        for name, text in cases.items():
            with self.subTest(golden=name):
                path = GOLDEN / name
                text = text.rstrip("\n") + "\n"
                if regen:
                    path.write_text(text, encoding="utf-8", newline="\n")
                self.assertTrue(path.exists(), f"{name} missing; run with DG_REGEN_GOLDEN=1")
                self.assertEqual(path.read_text(encoding="utf-8"), text)


import unittest.mock  # noqa: E402  (used above; imported here so the module reads top-down)
