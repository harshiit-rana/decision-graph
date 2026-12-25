"""The pre-edit decision manifest (#178): `dg context --path a.py b.py` and `dg://manifest/{path}`.

The fixture is `test_path_query`'s seeded repository plus `src/core.py`, touched by commits of two
Decisions (threads 600 and 700) and by a commit listed by a pull request closed without merging
(#801), with a reviewer on one Decision's pull request and one on the failed one. `src/never.py`
is in no commit. Everything is rolled back in tearDown.

What is pinned: the acceptance criteria (both Decisions and the attempt appear, each with a tier;
an absent file is an explicit absence with coverage; a small budget's cuts are counted), that the
manifest's `lifecycle` and `file_coverage` are `dg query --path`'s own (#193's open criterion),
the mechanical order, the schema, the CLI and the MCP resource.
"""

from __future__ import annotations

import io
import json
import os
import re
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from decision_graph import contract, manifest, mcp_server, query
from tests.test_contract import SCHEMA, validate
from tests.test_path_query import PathFixture

DSN = os.environ.get("DATABASE_URL")


def roundtrip(doc):
    return json.loads(contract.dumps(doc))


class ResourceUriTest(unittest.TestCase):
    def test_a_path_is_read_plain_or_percent_encoded(self) -> None:
        self.assertEqual(mcp_server.manifest_path("dg://manifest/src/flask/app.py"), "src/flask/app.py")
        self.assertEqual(mcp_server.manifest_path("dg://manifest/src%2Fflask%2Fapp.py"), "src/flask/app.py")

    def test_anything_else_is_refused(self) -> None:
        for uri in ("dg://manifest/", "file:///etc/passwd", "dg://other/x", None, "dg://manifest/" + "a" * 600):
            with self.subTest(uri=uri), self.assertRaises(mcp_server.BadArguments):
                mcp_server.manifest_path(uri)

    def test_the_template_is_listed_and_a_read_goes_through_the_manifest_tool(self) -> None:
        seen = {}
        tools = mcp_server.Tools(lambda: mock.MagicMock(closed=False))

        def run(conn, name, args, quotes, as_of, as_recorded):
            seen.update(name=name, args=args)
            return {"kind": "manifest"}, False

        tools._run = run  # type: ignore[method-assign]
        server = mcp_server.Server(tools, version="t")
        listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "resources/templates/list"})
        self.assertEqual(listed["result"]["resourceTemplates"][0]["uriTemplate"], "dg://manifest/{path}")
        read = server.handle({"jsonrpc": "2.0", "id": 2, "method": "resources/read",
                              "params": {"uri": "dg://manifest/src%2Fapp.py"}})
        self.assertEqual(seen, {"name": "manifest", "args": {"paths": ["src/app.py"]}})
        content = read["result"]["contents"][0]
        self.assertEqual(content["mimeType"], "application/json")
        self.assertEqual(json.loads(content["text"])["kind"], "manifest")
        bad = server.handle({"jsonrpc": "2.0", "id": 3, "method": "resources/read",
                             "params": {"uri": "dg://elsewhere"}})
        self.assertEqual(bad["error"]["code"], mcp_server.INVALID_PARAMS)

    def test_dg_forwards_several_paths_to_dg_context_intact(self) -> None:
        from decision_graph import cli

        seen = {}
        argv = ["--path", "src/a.py", "src/b.py", "--format", "json", "--max-decisions", "2"]
        with mock.patch("decision_graph.context.main", side_effect=lambda a: seen.setdefault("c", a) and 0), \
             mock.patch.object(cli, "load_env_into_os"), mock.patch.object(cli, "use_role_dsn"):
            cli.main(["context", *argv])
        self.assertEqual(seen["c"], argv)

    def test_paths_are_bounded(self) -> None:
        for args in ({"paths": []}, {"paths": "src/app.py"}, {"paths": [""]}, {"paths": [1]},
                     {"paths": ["x"] * (mcp_server.MAX_MANIFEST_PATHS + 1)}):
            with self.subTest(args=args), self.assertRaises(mcp_server.BadArguments):
                mcp_server.validate_arguments("manifest", args)
        mcp_server.validate_arguments("manifest", {"paths": ["a"] * mcp_server.MAX_MANIFEST_PATHS})


class FixedTextTest(unittest.TestCase):
    def test_no_fixed_sentence_carries_a_safety_label(self) -> None:
        text = " ".join([*manifest.STATEMENTS.values(), *manifest.MISSING.values(),
                         *manifest.RANKING, *manifest.CAVEATS])
        for word in ("safe", "FROZEN", "OPEN", "risky"):
            with self.subTest(word=word):
                self.assertNotRegex(text, rf"\b{word}\b")
        self.assertNotIn("{", text)


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class ManifestTest(PathFixture):
    def seed(self) -> None:
        super().seed()
        core = self.file("src/core.py")
        app = self.conn.execute("SELECT node_id FROM file WHERE path = 'src/app.py' "
                                "AND node_id IN (SELECT id FROM node WHERE repo_node_id = %s)",
                                (self.repo,)).fetchone()["node_id"]
        _, pr_f, self.dec_f = self.thread(600, "speed up the core")
        _, _pr_g, self.dec_g = self.thread(700, "clean up the core")
        c600 = self.commit("f" * 40, "faster core", "2026-03-15", thread=self.key(600))
        self.edge(pr_f, c600, "implements")
        self.touch(c600, core, "added")
        c700 = self.commit("7" * 40, "tidy core", "2026-04-15", thread=self.key(700))
        self.edge(_pr_g, c700, "implements")
        self.touch(c700, core)
        self.touch(c700, app)  # the same Decision on both requested files: overlap 2

        key = self.key(800)
        self.failed = self.node("pull_request", "801", "try to rewrite the core", thread=key)
        self.conn.execute("INSERT INTO pull_request (node_id, number, state, merged_at, closed_at) "
                          "VALUES (%s, 801, 'closed', NULL, '2026-05-05')", (self.failed,))
        c800 = self.commit("8" * 40, "rewrite core", "2026-05-01", thread=key)
        self.edge(self.failed, c800, "implements")
        self.touch(c800, core)
        for c in (c600, c700, c800):
            self.conn.execute("INSERT INTO commit_files (commit_node_id, outcome, parents, files) "
                              "VALUES (%s, 'extracted', 1, 1)", (c,))
        alice = self.node("person", "alice", "alice", repo=None)
        bob = self.node("person", "bob", "bob", repo=None)
        self.edge(alice, pr_f, "reviewed")
        self.edge(bob, self.failed, "reviewed")

    def build(self, paths, **kw):
        return manifest.build(self.conn, paths, repo_node_id=self.repo, max_depth=3, **kw)

    def entry(self, doc, path):
        return next(e for e in doc["entries"] if e["query"] == path)

    # -- the acceptance criteria -------------------------------------------------------------

    def test_two_decisions_and_a_failed_attempt_appear_with_tiers(self) -> None:
        e = self.entry(self.build(["src/core.py"]), "src/core.py")
        self.assertEqual(e["record"], "decisions")
        self.assertEqual([d["decision"]["decision_node_id"] for d in e["decisions"]],
                         [self.dec_g, self.dec_f])  # same tier, newest first
        self.assertEqual({d["tier"] for d in e["decisions"]}, {"explicit"})
        self.assertEqual(len(e["attempts"]), 1)
        a = e["attempts"][0]
        self.assertEqual(a["attempt"]["start"]["node_id"], self.failed)
        self.assertEqual(a["attempt"]["ending"], "unmerged")
        self.assertEqual(a["tier"], "explicit")
        self.assertEqual([x["edge_type"] for x in a["via"][0]["edges"]], ["implements", "modifies"])
        self.assertIsNone(a["via"][0]["on_default_branch"])  # no clone: not checked, said so
        logins = {r["login"]: r for r in e["reviewers"]}
        self.assertEqual(logins["alice"]["decision_node_ids"], [self.dec_f])
        self.assertEqual(logins["bob"]["attempt_node_ids"], [self.failed])
        self.assertEqual(e["owners"]["reason"], "no_codeowners_recorded")
        self.assertEqual(e["owners"]["owners"], [])

    def test_a_file_with_no_history_is_an_explicit_absence_with_coverage(self) -> None:
        doc = self.build(["src/never.py"])
        e = self.entry(doc, "src/never.py")
        self.assertEqual(e["record"], "absent")
        self.assertTrue(e["statement"].startswith("Absent:"))
        self.assertEqual(e["refusal"]["kind"], "path_not_in_history")
        self.assertEqual(e["decisions"], [])
        self.assertEqual(e["attempts"], [])
        self.assertIn("path_not_in_history", [m["code"] for m in e["missing"]])
        self.assertEqual(e["file_coverage"]["graph_commits"], 8)
        self.assertEqual(doc["coverage"]["repository"]["name"], "o/pathfix")
        self.assertEqual(manifest.exit_code(doc), 0)  # an absence is an answer

    def test_no_safety_label_anywhere_in_the_document(self) -> None:
        text = contract.dumps(self.build(["src/core.py", "src/never.py", "src/_x.py"]))
        for word in ("safe", "FROZEN", "OPEN"):
            self.assertIsNone(re.search(rf"\b{word}\b", text), word)

    def test_a_small_budget_cuts_and_counts_what_it_cut(self) -> None:
        doc = self.build(["src/core.py", "src/app.py"], max_decisions=1, max_attempts=1,
                         max_paths=1, max_quote_chars=3)
        core, app = self.entry(doc, "src/core.py"), self.entry(doc, "src/app.py")
        self.assertEqual(len(core["decisions"]), 1)
        self.assertEqual(core["truncated"]["decisions_omitted"], 1)
        self.assertGreater(app["truncated"]["decisions_omitted"], 0)
        self.assertEqual(doc["truncated"]["decisions_omitted"],
                         core["truncated"]["decisions_omitted"] + app["truncated"]["decisions_omitted"])
        self.assertEqual(doc["budget"], {"max_paths": 1, "max_quote_chars": 3,
                                         "max_decisions": 1, "max_attempts": 1})
        # Reviewers are read before the cut, so a dropped Decision can't hide its reviewer.
        self.assertIn("alice", [r["login"] for r in core["reviewers"]])
        self.assertIsNone(self.build(["src/core.py"])["truncated"])

    # -- built on `dg query --path`, not beside it -------------------------------------------

    def test_lifecycle_and_coverage_are_dg_query_paths_own(self) -> None:
        for path in ("src/core.py", "src/app.py", "src/helpers.py", "src/never.py", "src"):
            with self.subTest(path=path):
                e = roundtrip(self.entry(self.build([path]), path))
                plain, _ = query.path_document(self.conn, path, repo_node_id=self.repo, depth=3,
                                               max_paths=None, list_all=False, quotes="all")
                plain = roundtrip(plain)
                for key in manifest.COPIED:
                    self.assertEqual(e[key], plain[key], key)
                by_id = lambda gs: sorted(gs, key=lambda g: g["decision_node_id"])  # noqa: E731
                self.assertEqual(by_id(d["decision"] for d in e["decisions"]),
                                 by_id(plain["decisions"]))
        life = roundtrip(self.entry(self.build(["src/core.py"]), "src/core.py"))["lifecycle"]
        self.assertTrue(life["created_in_window"])
        self.assertEqual([x["event"] for x in life["events"]], ["added"])

    def test_file_overlap_counts_requested_paths_and_ranks_after_recency(self) -> None:
        doc = self.build(["src/core.py", "src/app.py"])
        overlap = {d["decision"]["decision_node_id"]: d["file_overlap"]
                   for e in doc["entries"] for d in e["decisions"]}
        self.assertEqual(overlap[self.dec_g], 2)
        self.assertEqual(overlap[self.dec_f], 1)
        for e in doc["entries"]:
            keys = [(d["decision"]["attribution"], d["tier"]) for d in e["decisions"]]
            order = [(mp, mt) for mp, mt in keys]
            self.assertEqual(order, sorted(order, key=lambda k: (
                manifest.path_query.KIND_ORDER[k[0]], manifest.TIER_ORDER[k[1]])))

    def test_a_bad_path_is_an_entry_not_a_failed_document(self) -> None:
        doc = self.build(["src/core.py", "/"])
        bad = self.entry(doc, "/")
        self.assertEqual(bad["record"], "error")
        self.assertIn("--path needs", bad["error"])
        self.assertEqual(self.entry(doc, "src/core.py")["record"], "decisions")
        self.assertEqual(manifest.exit_code(doc), 2)

    def test_maintainer_quotes_apply_once_to_the_whole_manifest(self) -> None:
        doc = self.build(["src/core.py"], quotes="maintainers")
        self.assertEqual(doc["quotes"]["mode"], "maintainers")
        self.assertGreater(doc["quotes"]["suppressed"], 0)
        self.assertEqual(validate(roundtrip(doc), SCHEMA), [])

    # -- the contract ------------------------------------------------------------------------

    def test_every_document_validates(self) -> None:
        for paths, kw in [(["src/core.py"], {}), (["src/never.py"], {}),
                          (["src/core.py", "src/app.py", "src"], {"max_decisions": 1}),
                          (["/", "src/_x.py"], {}), (["docs"], {"quotes": "maintainers"})]:
            with self.subTest(paths=paths):
                self.assertEqual(validate(roundtrip(self.build(paths, **kw)), SCHEMA), [])

    def test_the_validator_would_catch_a_wrong_record(self) -> None:
        doc = roundtrip(self.build(["src/core.py"]))
        doc["entries"][0]["record"] = "safe"
        self.assertTrue(validate(doc, SCHEMA))

    def test_provenance_lists_the_attempt_edges(self) -> None:
        doc = self.build(["src/core.py"])
        kinds = {e["edge_type"] for e in doc["provenance"]["used"]["edges"]}
        self.assertTrue({"implements", "modifies"} <= kinds)

    # -- surfaces ----------------------------------------------------------------------------

    def run_cli(self, argv):
        from decision_graph import context

        out = io.StringIO()
        with mock.patch.dict(os.environ, {"DATABASE_URL": DSN}), \
             mock.patch("decision_graph.db.connect", return_value=_NoClose(self.conn)), \
             redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = context.main(argv)
        return code, json.loads(out.getvalue())

    def test_the_cli_gives_a_manifest_for_two_paths_and_keeps_one_path_unchanged(self) -> None:
        code, doc = self.run_cli(["--path", "src/core.py", "src/never.py", "--format", "json",
                                  "--repo", "o/pathfix"])
        self.assertEqual((code, doc["kind"]), (0, "manifest"))
        self.assertEqual(doc["paths"], ["src/core.py", "src/never.py"])
        code, doc = self.run_cli(["--path", "src/core.py", "--repo", "o/pathfix"])
        self.assertEqual(doc["kind"], "path")
        code, doc = self.run_cli(["--path", "src/core.py", "--manifest", "--max-decisions", "1",
                                  "--repo", "o/pathfix"])
        self.assertEqual(doc["kind"], "manifest")
        self.assertEqual(doc["truncated"]["decisions_omitted"], 1)
        code, doc = self.run_cli(["--path", "src/core.py", "--max-decisions", "1"])
        self.assertEqual((code, doc["kind"]), (2, "error"))

    def test_the_mcp_tool_answers_with_the_same_document(self) -> None:
        tools = mcp_server.Tools(lambda: self.conn)
        args = mcp_server.validate_arguments("manifest", {"paths": ["src/core.py"], "repo": "o/pathfix"})
        doc, is_error = tools._run(self.conn, "manifest", args, "all", None, None)
        self.assertFalse(is_error)
        self.assertEqual(doc["kind"], "manifest")
        self.assertEqual(doc["budget"]["max_decisions"], mcp_server.DEFAULT_MANIFEST_DECISIONS)
        self.assertEqual(validate(roundtrip(doc), SCHEMA), [])
        cli = roundtrip(self.build(["src/core.py"], max_paths=mcp_server.DEFAULT_MANIFEST_MAX_PATHS,
                                   max_decisions=mcp_server.DEFAULT_MANIFEST_DECISIONS,
                                   max_attempts=mcp_server.DEFAULT_MANIFEST_ATTEMPTS,
                                   max_quote_chars=mcp_server.DEFAULT_QUOTE_CHARS))
        self.assertEqual(roundtrip(doc)["entries"], cli["entries"])


class _NoClose:
    """The fixture's connection, which the CLI must not close (tearDown rolls it back)."""

    def __init__(self, conn) -> None:
        self._conn = conn

    def close(self) -> None:
        pass

    def __getattr__(self, name):
        return getattr(self._conn, name)


if __name__ == "__main__":
    unittest.main()
