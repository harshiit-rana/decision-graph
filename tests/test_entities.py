"""Entity resolution (#207): one identity for a thing named several ways.

Pure rules first (module names, basenames), then a seeded repository: a fixture per built
resolver, the ambiguous `utils.py` that names two files, the append-only alias table, `dg query
--path` taking a module name, and git identities counted for `dg status` without an email ever
leaving the database.
"""

from __future__ import annotations

import io
import json
import unittest
import uuid
from contextlib import redirect_stdout

import psycopg

from decision_graph import entities, path_query
from tests.test_path_query import DSN, ESC, PathFixture


class ModuleRuleTest(unittest.TestCase):
    def test_src_layout(self) -> None:
        self.assertEqual(entities.module_of("src/flask/sessions.py", set()),
                         ("flask.sessions", {"layout": "src"}))
        self.assertEqual(entities.module_of("src/flask/json/__init__.py", set())[0], "flask.json")
        self.assertEqual(entities.module_of("src/flask/__init__.py", set())[0], "flask")

    def test_package_directories_need_every_init_in_the_history(self) -> None:
        self.assertEqual(entities.module_of("tools/sub/run.py", {"tools", "tools/sub"}),
                         ("tools.sub.run", {"layout": "package_init",
                                            "init_files": ["tools/__init__.py",
                                                           "tools/sub/__init__.py"]}))
        self.assertIsNone(entities.module_of("tools/sub/run.py", {"tools/sub"}))
        self.assertIsNone(entities.module_of("scripts/run.py", set()))

    def test_what_is_never_read_as_a_module(self) -> None:
        for path in ("setup.py", "src/flask/py.typed", "src/my-pkg/x.py", "src/pkg/class.py",
                     "src/__init__.py", "src/pkg/.py", "docs/conf.py"):
            with self.subTest(path=path):
                self.assertIsNone(entities.module_of(path, set()))

    def test_basename_and_normalise(self) -> None:
        self.assertEqual(entities.basename("src/flask/sessions.py"), "sessions.py")
        self.assertIsNone(entities.basename("README.md"))
        self.assertEqual(entities.normalise(" ./src\\flask//app.py/ "), "src/flask/app.py")


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class EntityFixture(PathFixture):
    def setUp(self) -> None:
        super().setUp()
        if not entities.has_table(self.conn):
            self.skipTest("migration 0034 not applied")

    def seed(self) -> None:
        super().seed()
        # The ambiguous pair, a package with its __init__, a directory that isn't a package.
        self.pkg_init = self.file("src/pkg/__init__.py")
        self.pkg_utils = self.file("src/pkg/utils.py")
        self.test_utils = self.file("tests/utils.py")
        self.tools_init = self.file("tools/__init__.py")
        self.tools_run = self.file("tools/run.py")
        self.scripts_run = self.file("scripts/run.py")
        self.hostile_py = self.file(f"src/{ESC}[31mevil.py")
        # An exact rename: lib/old.py -> lib/new.py.
        self.old, self.new = self.file("lib/old.py"), self.file("lib/new.py")
        move = self.commit("9" * 40, "move it", "2026-02-10")
        self.rename_edge = self.edge(self.new, self.old, "renamed_from")
        self.conn.execute("INSERT INTO file_rename (edge_id, commit_node_id, renamed_at) "
                          "VALUES (%s, %s, '2026-02-10')", (self.rename_edge, move))
        self.stats = entities.refresh(self.conn, self.repo)

    def resolve(self, text, **kw):
        return entities.resolve(self.conn, text, repo_node_id=kw.pop("repo", self.repo), **kw)


class ResolverTest(EntityFixture):
    def test_path_module(self) -> None:
        got = self.resolve("pkg.utils")
        self.assertEqual([(m.canonical_ref, m.source) for m in got], [("src/pkg/utils.py", "path_module")])
        self.assertEqual(got[0].evidence, {"layout": "src"})
        self.assertEqual(self.resolve("pkg")[0].canonical_ref, "src/pkg/__init__.py")
        tools = self.resolve("tools.run")
        self.assertEqual(tools[0].node_id, self.tools_run)
        self.assertEqual(tools[0].evidence["init_files"], ["tools/__init__.py"])
        # No __init__.py for scripts/ in the history: not a module.
        self.assertEqual(self.resolve("scripts.run"), [])

    def test_ambiguous_utils_py_resolves_to_both_files(self) -> None:
        got = self.resolve("utils.py")
        self.assertEqual(sorted(m.canonical_ref for m in got), ["src/pkg/utils.py", "tests/utils.py"])
        self.assertEqual({m.source for m in got}, {"path_basename"})
        self.assertEqual(len(entities.nodes_of(got)), 2)

    def test_exact_path_and_git_rename(self) -> None:
        got = self.resolve("lib/old.py")
        self.assertEqual([(m.node_id, m.source) for m in got],
                         [(self.new, "git_rename"), (self.old, "path")])
        rename = got[0]
        self.assertEqual(rename.canonical_ref, "lib/new.py")
        self.assertEqual(rename.evidence["edge_id"], self.rename_edge)
        self.assertEqual(rename.evidence["commit"], "9" * 40)
        self.assertEqual([m.source for m in self.resolve("./lib\\new.py")], ["path"])

    def test_case_sensitive_for_paths_case_insensitive_for_logins(self) -> None:
        self.assertEqual(self.resolve("PKG.utils"), [])
        login = f"Someone-{uuid.uuid4().hex[:8]}"
        pid = self.node("person", login, login, repo=None)
        self.conn.execute("INSERT INTO person (node_id, login) VALUES (%s, %s)", (pid, login))
        for text in (login.lower(), "@" + login):
            with self.subTest(text=text):
                got = self.resolve(text, sources=("github_login",))
                self.assertEqual([(m.node_id, m.kind, m.source) for m in got],
                                 [(pid, "person", "github_login")])
        self.assertEqual(self.resolve(f"{login}@example.com", sources=("github_login",)), [])

    def test_no_similarity_rule(self) -> None:
        for text in ("the pkg utils module", "utils", "util.py", "pkg.util"):
            with self.subTest(text=text):
                self.assertEqual(self.resolve(text), [])

    def test_scoped_to_the_repository(self) -> None:
        other = self.node("repository", "o/other", "o/other", repo=None)
        self.assertEqual(self.resolve("pkg.utils", repo=other), [])

    def test_the_hook_for_symbol_def(self) -> None:
        def symbols(conn, text, repo_node_id=None):
            if text != "Helper":
                return []
            return [entities.EntityMatch("symbol", self.pkg_utils, "file", "src/pkg/utils.py",
                                         text, "symbol_def", entities.RULES["symbol_def"])]
        saved_rules, saved_un, saved_live = dict(entities.RULES), dict(entities.UNAVAILABLE), dict(entities._LIVE)
        try:
            entities.register("symbol_def", "a class or function the file defines", symbols)
            self.assertNotIn("symbol_def", entities.UNAVAILABLE)
            self.assertEqual([m.source for m in self.resolve("Helper")], ["symbol_def"])
        finally:
            entities.RULES.clear(); entities.RULES.update(saved_rules)
            entities.UNAVAILABLE.clear(); entities.UNAVAILABLE.update(saved_un)
            entities._LIVE.clear(); entities._LIVE.update(saved_live)


class AliasTableTest(EntityFixture):
    def held(self):
        return self.conn.execute(
            "SELECT alias, source, retracted_at FROM entity_alias WHERE repo_node_id = %s "
            "ORDER BY alias, source", (self.repo,)).fetchall()

    def test_refresh_is_idempotent(self) -> None:
        self.assertGreater(self.stats["added"], 0)
        again = entities.refresh(self.conn, self.repo)
        self.assertEqual((again["added"], again["retracted"]), (0, 0))
        self.assertEqual(again["current"], self.stats["current"])

    def test_a_name_the_record_stops_supporting_is_retracted_not_deleted(self) -> None:
        self.conn.execute("UPDATE edge SET retracted_at = now(), retraction_reason = 'test' "
                          "WHERE id = %s", (self.rename_edge,))
        stats = entities.refresh(self.conn, self.repo)
        self.assertEqual(stats["retracted"], 1)
        row = [r for r in self.held() if r["source"] == "git_rename"]
        self.assertEqual(len(row), 1)
        self.assertIsNotNone(row[0]["retracted_at"])
        self.assertEqual([m.source for m in self.resolve("lib/old.py")], ["path"])

    def test_rows_are_append_only(self) -> None:
        rid = self.conn.execute("SELECT id FROM entity_alias WHERE repo_node_id = %s LIMIT 1",
                                (self.repo,)).fetchone()["id"]
        with self.assertRaises(psycopg.errors.RaiseException):
            with self.conn.transaction():
                self.conn.execute("UPDATE entity_alias SET alias = 'x' WHERE id = %s", (rid,))
        self.conn.execute("UPDATE entity_alias SET retracted_at = now(), retraction_reason = 'r' "
                          "WHERE id = %s", (rid,))
        with self.assertRaises(psycopg.errors.RaiseException):
            with self.conn.transaction():
                self.conn.execute("UPDATE entity_alias SET retraction_reason = 'again' WHERE id = %s",
                                  (rid,))

    def test_counts(self) -> None:
        mine = {r["source"]: r["n"] for r in entities.counts(self.conn)
                if r["repository"] == "o/pathfix"}
        self.assertEqual(mine["git_rename"], 1)
        self.assertGreaterEqual(mine["path_module"], 5)


class PathQueryByNameTest(EntityFixture):
    def test_a_module_name_answers_as_its_file(self) -> None:
        r = self.run_query("app")
        self.assertEqual((r.match, r.path), ("file", "src/app.py"))
        self.assertEqual(r.resolution["source"], "path_module")
        self.assertEqual(path_query.coverage_counts(r), path_query.coverage_counts(self.run_query("src/app.py")))
        doc, _ = self.json_doc("app")
        self.assertEqual(doc["name_resolution"], {"name": "app", "resolved_path": "src/app.py",
                                                  "resolver": "path_module",
                                                  "rule": entities.RULES["path_module"]})
        self.assertIn("named 'app' by path_module", self.text("app"))

    def test_a_recorded_path_has_no_resolution(self) -> None:
        self.assertIsNone(self.run_query("src/app.py").resolution)
        self.assertNotIn("name_resolution", self.json_doc("src/app.py")[0])

    def test_an_ambiguous_name_is_refused_with_every_match(self) -> None:
        with self.assertRaises(path_query.PathError) as cm:
            self.run_query("utils.py")
        self.assertIn("src/pkg/utils.py", str(cm.exception))
        self.assertIn("tests/utils.py", str(cm.exception))
        self.assertIn("none is chosen", str(cm.exception))

    def test_an_unknown_name_is_still_not_in_history(self) -> None:
        self.assertEqual(self.run_query("nothing.here").refusal, "path_not_in_history")


class RenderTest(EntityFixture):
    def lines(self, text):
        matches = self.resolve(text)
        return "\n".join(entities.render_lines(text, matches, aliases_stored=True))

    def test_every_match_and_its_rule(self) -> None:
        out = self.lines("utils.py")
        self.assertIn("names 2 things; none is chosen", out)
        self.assertIn("src/pkg/utils.py", out)
        self.assertIn("tests/utils.py", out)
        self.assertIn("by path_basename: " + entities.RULES["path_basename"], out)
        for name in ("symbol_def", "label_rename", "issue_transfer", "package_repo"):
            self.assertIn(name + ":", out)

    def test_nothing_is_a_stated_answer(self) -> None:
        out = self.lines("the sessions module")
        self.assertIn("names nothing the graph holds", out)
        self.assertIn("not evidence the thing doesn't exist", out)

    def test_repository_text_is_inert(self) -> None:
        out = self.lines(f"{ESC}[31mevil.py")
        self.assertNotIn(ESC, out)
        self.assertIn("src/evil.py", out)


class GitIdentityTest(EntityFixture):
    def person(self, login):
        pid = self.node("person", login, login, repo=None)
        self.conn.execute("INSERT INTO person (node_id, login) VALUES (%s, %s)", (pid, login))
        return pid

    def authored(self, sha, email, login_node=None):
        nid = self.commit(sha, "c", "2026-01-05")
        self.conn.execute("UPDATE node SET raw = %s::jsonb WHERE id = %s",
                          (json.dumps({"commit": {"author": {"email": email}}}), nid))
        if login_node:
            self.conn.execute(
                "INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, extractor, "
                "valid_from) VALUES (%s, %s, 'created', 'explicit', 'explicit', 'commit_author', "
                "'2026-01-01')", (login_node, nid))
        return nid

    def test_counts_and_no_email_in_the_output(self) -> None:
        tag = uuid.uuid4().hex[:6]
        alice, bob, carol = (self.person(f"{n}-{tag}") for n in ("alice", "bob", "carol"))
        before = entities.git_identities(self.conn, self.repo)
        self.authored("1" * 40, "Alice@Example.org", alice)    # credited by GitHub
        self.authored("2" * 40, "alice@example.org")           # same email, no login: rule maps it
        self.authored("3" * 40, "shared@example.org", bob)
        self.authored("4" * 40, "shared@example.org", carol)   # one email, two logins
        self.authored("5" * 40, "shared@example.org")          # ambiguous: left unmapped
        self.authored("6" * 40, "nobody@example.org")          # unmapped
        self.authored("7" * 40, "nobody@example.org")          # same identity, counted once
        self.authored("8" * 40, "")                            # no email
        got = entities.git_identities(self.conn, self.repo)
        delta = {k: got[k] - before[k] for k in got}
        self.assertEqual(delta, {
            "commits": 8, "commits_with_login": 3, "commits_without_login": 5,
            "commits_without_login_or_email": 1, "identities_without_login": 3,
            "identities_mapped_by_rule": 1, "identities_ambiguous": 1, "identities_unmapped": 1})
        out = "\n".join(entities.identity_lines("o/pathfix", got))
        self.assertNotIn("@", out)
        self.assertNotIn("example", out.lower())
        self.assertIn("map to one login by the identity rule", out)

    def test_dg_status_reports_unmapped_identities(self) -> None:
        from decision_graph import cli

        self.authored("6" * 40, "nobody@example.org")
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli._status_entities(self.conn, [{"id": self.repo, "name": "o/pathfix"}])
        out = buf.getvalue()
        self.assertIn("Git identities", out)
        self.assertIn("unmapped", out)
        self.assertIn("Entity aliases", out)
        self.assertNotIn("nobody", out)


if __name__ == "__main__":
    unittest.main()
