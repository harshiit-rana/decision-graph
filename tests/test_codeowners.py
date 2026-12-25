r"""CODEOWNERS matching (#152): GitHub's documented examples, the syntax GitHub says doesn't work,
the extractor recording every rule line, and who the manifest and `dg query --path --owners` name.

The standalone half needs no database. The vectors come from GitHub's "About code owners" page
(its example file and the comments in it); the cases GitHub's page does not spell out (escaping,
`?`, `/**`, `a/**/b`) follow gitignore and are marked as such. The DB half seeds its own rows on
`test_path_query`'s fixture and rolls back; the time-aware case builds a throwaway git clone.
"""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from decision_graph import codeowners as co

DSN = os.environ.get("DATABASE_URL")

# GitHub's example file, rule lines verbatim (comments shortened).
GITHUB_EXAMPLE = """\
# These owners will be the default owners for everything in the repo.
*       @global-owner1 @global-owner2
# Order is important; the last matching pattern takes the most precedence.
*.js    @js-owner #This is an inline comment.
*.go docs@example.com
*.txt @octo-org/octocats
/build/logs/ @doctocat
docs/*  docs@example.com
apps/ @octocat
/docs/ @doctocat
/scripts/ @doctocat @octocat
**/logs @octocat
/apps/ @octocat
/apps/github
"""


def owners_of(text: str, path: str):
    rule = co.governing(co.rules_from(co.parse(text)), path)
    return co.status(rule), (rule.line_number if rule else None), (rule.owners if rule else [])


def matches(pattern: str, path: str) -> bool:
    return bool(co.compile_pattern(pattern).match(path))


class GitHubExampleTest(unittest.TestCase):
    def test_the_default_owners_get_what_no_later_rule_takes(self) -> None:
        self.assertEqual(owners_of(GITHUB_EXAMPLE, "src/app.py"),
                         ("owned", 2, ["global-owner1", "global-owner2"]))

    def test_last_match_wins(self) -> None:
        # "When someone opens a pull request that only modifies JS files, only @js-owner and not
        # the global owner(s) will be requested for a review."
        self.assertEqual(owners_of(GITHUB_EXAMPLE, "web/index.js"), ("owned", 4, ["js-owner"]))

    def test_an_inline_comment_is_not_an_owner(self) -> None:
        line = co.parse(GITHUB_EXAMPLE)[1]
        self.assertEqual((line.pattern, line.owners, line.skipped), ("*.js", ["js-owner"], None))

    def test_an_email_owner_is_counted_never_named(self) -> None:
        self.assertEqual(owners_of(GITHUB_EXAMPLE, "main.go"), ("owned", 5, []))
        rule = co.governing(co.rules_from(co.parse(GITHUB_EXAMPLE)), "main.go")
        self.assertEqual(rule.unnamed_owners, 1)

    def test_a_team_owner(self) -> None:
        self.assertEqual(owners_of(GITHUB_EXAMPLE, "notes.txt"), ("owned", 6, ["octo-org/octocats"]))

    def test_build_logs_at_the_root_and_its_subdirectories(self) -> None:
        self.assertTrue(matches("/build/logs/", "build/logs/a.log"))
        self.assertTrue(matches("/build/logs/", "build/logs/2026/a.log"))
        self.assertFalse(matches("/build/logs/", "src/build/logs/a.log"))  # anchored
        self.assertFalse(matches("/build/logs/", "build/logs"))  # a file, not the directory

    def test_docs_star_is_one_level_only(self) -> None:
        # "will match files like `docs/getting-started.md` but not further nested files like
        # `docs/build-app/troubleshooting.md`."
        self.assertTrue(matches("docs/*", "docs/getting-started.md"))
        self.assertFalse(matches("docs/*", "docs/build-app/troubleshooting.md"))
        self.assertFalse(matches("docs/*", "src/docs/x.md"))  # a middle-or-leading slash anchors

    def test_apps_slash_is_any_apps_directory_anywhere(self) -> None:
        self.assertTrue(matches("apps/", "apps/a.rb"))
        self.assertTrue(matches("apps/", "deep/er/apps/a.rb"))
        self.assertFalse(matches("apps/", "apps"))  # trailing slash: a directory only
        self.assertFalse(matches("apps/", "myapps/a.rb"))

    def test_root_docs_directory_and_its_subdirectories(self) -> None:
        self.assertTrue(matches("/docs/", "docs/a/b/c.md"))
        self.assertFalse(matches("/docs/", "x/docs/a.md"))

    def test_double_star_logs_is_a_logs_directory_at_any_depth(self) -> None:
        for p in ("build/logs/a", "scripts/logs/b", "deeply/nested/logs/c", "logs/d"):
            self.assertTrue(matches("**/logs", p), p)
        for p in ("catalogs/a", "logsx/a", "a/blogs/b"):
            self.assertFalse(matches("**/logs", p), p)

    def test_a_pattern_with_no_owners_unassigns(self) -> None:
        # /apps/ @octocat, then /apps/github with no owner: "changes to `apps/github` can be made
        # with the approval of any user who has write access".
        self.assertEqual(owners_of(GITHUB_EXAMPLE, "apps/github/x.rb"), ("unassigned", 14, []))
        self.assertEqual(owners_of(GITHUB_EXAMPLE, "apps/other.rb"), ("owned", 13, ["octocat"]))

    def test_a_later_rule_gives_the_subdirectory_its_own_owner(self) -> None:
        text = "/apps/ @octocat\n/apps/github @doctocat\n"
        self.assertEqual(owners_of(text, "apps/github/x.rb"), ("owned", 2, ["doctocat"]))
        self.assertEqual(owners_of(text, "apps/x.rb"), ("owned", 1, ["octocat"]))

    def test_unassigned_is_not_no_rule(self) -> None:
        self.assertEqual(owners_of("/apps/ @a\n", "lib/x.py"), ("no_rule_matches", None, []))
        self.assertEqual(owners_of("/apps/ @a\n/apps/\n", "apps/x.py"), ("unassigned", 2, []))

    def test_order_decides_not_specificity(self) -> None:
        # A more specific rule earlier loses to a broader one later.
        self.assertEqual(owners_of("/apps/github/ @a\n* @b\n", "apps/github/x"), ("owned", 2, ["b"]))


class MatcherTest(unittest.TestCase):
    def test_leading_slash_anchors_a_bare_name_matches_at_any_depth(self) -> None:
        self.assertTrue(matches("/README.md", "README.md"))
        self.assertFalse(matches("/README.md", "docs/README.md"))
        self.assertTrue(matches("README.md", "docs/README.md"))

    def test_a_name_also_covers_everything_under_a_directory_of_that_name(self) -> None:
        self.assertTrue(matches("ci", "ci/run.sh"))
        self.assertTrue(matches("/apps/github", "apps/github/deep/x"))

    def test_star_never_crosses_a_slash(self) -> None:
        self.assertTrue(matches("src/*.py", "src/a.py"))
        self.assertFalse(matches("src/*.py", "src/sub/a.py"))
        self.assertTrue(matches("*.py", "src/sub/a.py"))  # unanchored: the last component
        self.assertTrue(matches("*", ".github/workflows/ci.yml"))  # dotfiles too

    def test_a_run_of_stars_inside_a_segment_is_one_star(self) -> None:
        self.assertTrue(matches("src/***.py", "src/a.py"))
        self.assertFalse(matches("src/***.py", "src/x/a.py"))

    def test_question_mark_is_one_character_but_slash(self) -> None:  # gitignore
        self.assertTrue(matches("file?.txt", "file1.txt"))
        self.assertFalse(matches("file?.txt", "file10.txt"))
        self.assertFalse(matches("a?b", "a/b"))

    def test_trailing_double_star_is_everything_inside(self) -> None:  # gitignore
        self.assertTrue(matches("a/**", "a/b"))
        self.assertTrue(matches("a/**", "a/b/c"))
        self.assertFalse(matches("a/**", "a"))
        self.assertFalse(matches("a/**", "x/a/b"))

    def test_middle_double_star_is_zero_or_more_directories(self) -> None:  # gitignore
        for p in ("a/b", "a/x/b", "a/x/y/b", "a/b/c"):
            self.assertTrue(matches("a/**/b", p), p)
        self.assertFalse(matches("a/**/b", "a/xb"))

    def test_case_sensitive(self) -> None:
        # "CODEOWNERS paths are case sensitive, because GitHub uses a case sensitive file system."
        self.assertFalse(matches("README.md", "readme.md"))

    def test_a_backslash_makes_the_next_character_literal(self) -> None:  # gitignore
        self.assertTrue(matches(r"\*literal", "*literal"))
        self.assertFalse(matches(r"\*literal", "xliteral"))
        line = co.parse("docs/my\\ file.md @a\n")[0]
        self.assertEqual((line.pattern, line.owners), ("docs/my\\ file.md", ["a"]))
        self.assertTrue(matches(line.pattern, "docs/my file.md"))

    def test_regex_metacharacters_are_literal(self) -> None:
        self.assertTrue(matches("a+b(c).txt", "a+b(c).txt"))
        self.assertFalse(matches("a.b", "axb"))


class UnsupportedSyntaxTest(unittest.TestCase):
    """GitHub: these gitignore rules don't work, and a line with invalid syntax is skipped.
    Recorded with a reason, never matched."""

    def test_each_is_kept_with_its_reason(self) -> None:
        text = "!*.py @a\n[ab].txt @a\n\\#notes @a\n*.md not-an-owner\n*.md @@x\n"
        self.assertEqual([(ln.line_number, ln.skipped) for ln in co.parse(text)],
                         [(1, "negation_unsupported"), (2, "character_range_unsupported"),
                          (3, "escaped_hash_unsupported"), (4, "invalid_owner"),
                          (5, "invalid_owner")])

    def test_a_skipped_line_never_takes_a_match_from_an_earlier_rule(self) -> None:
        self.assertEqual(owners_of("*.py @a\n!*.py @b\n", "x.py"), ("owned", 1, ["a"]))
        self.assertEqual(owners_of("* @a\n[xy].py @b\n", "x.py"), ("owned", 1, ["a"]))

    def test_an_escaped_bracket_is_a_literal_not_a_range(self) -> None:
        self.assertTrue(matches(r"\[draft\].md", "[draft].md"))

    def test_comments_and_blank_lines_are_not_rules(self) -> None:
        self.assertEqual(co.parse("# a\n\n   \n  # b @x\n"), [])

    def test_owner_forms(self) -> None:
        line = co.parse("* @user-1 @org/team_a.b x@example.com\n")[0]
        self.assertEqual((line.owners, line.skipped, line.email_owners),
                         (["user-1", "org/team_a.b", "x@example.com"], None, 1))


class PerformanceTest(unittest.TestCase):
    def test_precompiled_rules_stay_fast_on_a_large_file(self) -> None:
        # 3,000 rules x 2,000 paths, each path walked from the last rule back. A ceiling, not a
        # benchmark: it catches recompiling per path, which is ~100x slower.
        text = "".join(f"/dir{i}/**/*.py @team{i % 7}\n" for i in range(3000))
        rules = co.rules_from(co.parse(text))
        paths = [f"dir{i}/x/y/z{i}.py" for i in range(2000)]
        t = time.perf_counter()
        hits = [co.governing(rules, p) for p in paths]
        self.assertLess(time.perf_counter() - t, 30)
        self.assertEqual(hits[5].line_number, 6)


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

if DSN:
    from decision_graph import extractors, manifest, query
    from decision_graph.config import Settings
    from tests.test_contract import SCHEMA, validate
    from tests.test_path_query import PathFixture
else:  # pragma: no cover
    PathFixture = unittest.TestCase  # type: ignore[misc,assignment]


class _Client:
    def __init__(self, files: dict[str, str | None], size: int | None = None) -> None:
        self.files, self.size = files, size

    def get(self, url: str):
        for path, text in self.files.items():
            if url.endswith("/contents/" + path) and text is not None:
                data = text.encode()
                return {"sha": f"blob-{abs(hash(text)) % 10**8}", "size": self.size or len(data),
                        "content": base64.b64encode(data).decode()}
        return None


def _git(cwd, *args, env=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, **(env or {})})


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class ExtractorTest(PathFixture):
    def seed(self) -> None:
        self.settings = Settings(database_url=DSN, github_token="x", target_repo="o/pathfix")

    def run_extractor(self, text: str | None, size: int | None = None) -> bool:
        ctx = extractors.Context(conn=self.conn, client=_Client({".github/CODEOWNERS": text}, size),
                                 settings=self.settings, repo_node_id=self.repo)
        return extractors.extract_codeowners(ctx)

    def current(self):
        return self.conn.execute(
            """
            SELECT c.line_number, c.path_pattern, n.raw ->> 'skipped' AS skipped,
                   COALESCE((n.raw ->> 'superseded')::boolean, false) AS superseded,
                   (SELECT array_agg(o.title ORDER BY o.title) FROM edge e JOIN node o
                     ON o.id = e.src_node_id WHERE e.dst_node_id = n.id AND e.edge_type = 'owns'
                     AND e.valid_to IS NULL AND e.retracted_at IS NULL) AS owners
              FROM node n JOIN codeowners_scope c ON c.node_id = n.id
             WHERE n.repo_node_id = %s ORDER BY c.line_number
            """, (self.repo,)).fetchall()

    def test_every_rule_line_is_recorded_unassigning_and_skipped_ones_too(self) -> None:
        self.assertTrue(self.run_extractor("/apps/ @octocat\n/apps/github\n!x @a\n*.go a@b.org\n"))
        rows = [(r["line_number"], r["path_pattern"], r["skipped"], r["owners"])
                for r in self.current()]
        self.assertEqual(rows, [(1, "/apps/", None, ["octocat"]), (2, "/apps/github", None, None),
                                (3, "!x", "negation_unsupported", None), (4, "*.go", None, None)])
        # the email owner made no person node
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM node WHERE node_type = 'person' AND external_id = 'a@b.org'").fetchone())

    def test_a_new_revision_supersedes_lines_and_owners_it_no_longer_has(self) -> None:
        self.run_extractor("* @alice\n/docs/ @bob\n")
        self.run_extractor("* @carol\n")
        rows = self.current()
        self.assertEqual([(r["line_number"], r["superseded"], r["owners"]) for r in rows],
                         [(1, False, ["carol"]), (2, True, None)])
        ended = self.conn.execute(
            "SELECT count(*) AS n FROM edge e JOIN node o ON o.id = e.src_node_id "
            "WHERE e.edge_type = 'owns' AND e.valid_to IS NOT NULL AND o.title IN ('alice', 'bob')"
        ).fetchone()["n"]
        self.assertEqual(ended, 2)  # history kept, not deleted
        doc = co.owners_doc(self.conn, self.repo, ["docs/a.md"], hist=co.History(False, "no_clone"))
        self.assertEqual(doc["paths"][0]["owners"], ["carol"])

    def test_a_removed_file_leaves_no_rule_in_force(self) -> None:
        self.run_extractor("* @alice\n")
        self.assertFalse(self.run_extractor(None))
        doc = co.owners_doc(self.conn, self.repo, ["a.py"], hist=co.History(False, "no_clone"))
        self.assertEqual((doc["resolved"], doc["reason"]), (False, "no_codeowners_recorded"))

    def test_a_file_of_3_mb_or_more_is_not_loaded(self) -> None:
        self.run_extractor("* @alice\n")
        self.run_extractor("* @alice\n", size=co.MAX_BYTES)
        self.assertTrue(all(r["superseded"] for r in self.current()))


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class OwnersTest(PathFixture):
    """The manifest and `dg query --path --owners` over seeded rules."""

    def seed(self) -> None:
        super().seed()
        self.scopes = {}
        for line, pattern, owners in ((1, "*", ["alice"]), (2, "/src/", ["org/core"]),
                                      (3, "/src/app.py", []), (4, "*.md", ["bob"])):
            self.scopes[line] = self.scope(line, pattern, owners)

    def scope(self, line, pattern, owners, *, raw="new", sha="b" * 40, path=".github/CODEOWNERS"):
        raw_doc = ({"rule_format": co.RULE_FORMAT, "owners": len(owners), "email_owners": 0,
                    "skipped": None} if raw == "new" else raw)
        nid = self.conn.execute(
            "INSERT INTO node (node_type, external_id, repo_node_id, title, raw) "
            "VALUES ('codeowners_scope', %s, %s, %s, %s) RETURNING id",
            (f"{path}:{line}", self.repo, pattern,
             json.dumps(raw_doc) if raw_doc is not None else None)).fetchone()["id"]
        self.conn.execute("INSERT INTO codeowners_scope (node_id, path_pattern, source_path, "
                          "source_sha, line_number) VALUES (%s, %s, %s, %s, %s)",
                          (nid, pattern, path, sha, line))
        for o in owners:
            kind = "team" if "/" in o else "person"
            oid = self.node(kind, o, o, repo=None)
            self.edge(oid, nid, "owns")
        return nid

    def doc(self, paths, hist=None):
        return co.owners_doc(self.conn, self.repo, paths,
                             hist=hist or co.History(False, "no_clone", "no clone here"))

    def test_each_path_gets_its_last_matching_rule_and_unowned_ones_are_listed(self) -> None:
        d = self.doc(["src/app.py", "src/lib/x.py", "README.md", "setup.py"])
        self.assertTrue(d["resolved"])
        got = [(p["path"], p["status"], p["rule"] and p["rule"]["line_number"], p["owners"])
               for p in d["paths"]]
        self.assertEqual(got, [("src/app.py", "unassigned", 3, []),
                               ("src/lib/x.py", "owned", 2, ["org/core"]),
                               ("README.md", "owned", 4, ["bob"]),
                               ("setup.py", "owned", 1, ["alice"])])
        self.assertEqual(d["owners"], ["alice", "bob", "org/core"])
        self.assertEqual(d["path_coverage"], {"files": 4, "matched_by_a_rule": 4, "owned": 3,
                                              "unassigned": 1, "no_rule_matches": 0})
        self.assertEqual(d["revision"]["blob_sha"], "b" * 40)

    def test_no_rule_matches_is_listed_not_omitted(self) -> None:
        self.conn.execute("UPDATE node SET raw = raw || '{\"superseded\": true}' WHERE id = %s",
                          (self.scopes[1],))
        d = self.doc(["setup.py", "src/a.py"])
        self.assertEqual([(p["path"], p["status"]) for p in d["paths"]],
                         [("setup.py", "no_rule_matches"), ("src/a.py", "owned")])
        self.assertEqual(d["path_coverage"]["matched_by_a_rule"], 1)
        self.assertIn("no_owner_rule_matches", [m["code"] for m in co.missing(d)])

    def test_rules_read_by_the_old_parser_name_no_one(self) -> None:
        self.scope(9, "/docs/", ["carol"], raw=None)
        d = self.doc(["docs/a.md"])
        self.assertEqual((d["resolved"], d["owners"], d["reason"]),
                         (False, [], "codeowners_read_by_old_parser"))

    def test_the_manifest_names_owners_with_the_revision(self) -> None:
        doc = manifest.build(self.conn, ["src/app.py", "src/never.py"], repo_node_id=self.repo,
                             max_depth=3)
        self.assertEqual(validate(json.loads(json.dumps(doc, default=str)), SCHEMA), [])
        e = {x["query"]: x for x in doc["entries"]}
        self.assertEqual(e["src/app.py"]["owners"]["paths"][0]["status"], "unassigned")
        self.assertEqual(e["src/never.py"]["owners"]["paths"][0]["owners"], ["org/core"])
        self.assertEqual(doc["owners_coverage"]["files"], 2)
        codes = [m["code"] for m in e["src/app.py"]["missing"]]
        self.assertNotIn("owners_not_resolved", codes)
        # o/pathfix has no clone here (unless DG_CLONE_DIR happens to hold one: not in CI)
        if not e["src/app.py"]["owners"]["revision"]["checked"]:
            self.assertIn("owners_revision_not_checked", codes)
        # the rule rows are rows read
        self.assertIn(self.scopes[3], doc["provenance"]["used"]["nodes"])

    def test_a_directory_lists_every_file_under_it(self) -> None:
        r = __import__("decision_graph.path_query", fromlist=["x"]).query(
            self.conn, "src/", repo_node_id=self.repo, max_depth=3)
        d = manifest.owners(self.conn, r, co.History(False, "no_clone"))
        self.assertEqual(len(d["paths"]), len({f["path"] for f in r.files}))
        self.assertGreaterEqual(len(d["paths"]), 1)

    def run_query(self, argv):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"DATABASE_URL": DSN}), \
             mock.patch("decision_graph.db.connect", return_value=_NoClose(self.conn)), \
             redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = query.main(argv)
        return code, out.getvalue()

    def test_dg_query_path_owners_json_and_text(self) -> None:
        code, out = self.run_query(["--path", "src/app.py", "--owners", "--format", "json",
                                    "--repo", "o/pathfix"])
        doc = json.loads(out)
        self.assertEqual(validate(doc, SCHEMA), [])
        self.assertEqual(doc["owners"]["paths"][0]["status"], "unassigned")
        self.assertTrue(doc["provenance"]["request"]["owners"])
        self.assertIn(self.scopes[3], doc["provenance"]["used"]["nodes"])
        code, out = self.run_query(["--path", "src/app.py", "--owners", "--repo", "o/pathfix"])
        self.assertIn("src/app.py: unassigned by line 3 (/src/app.py), which names no owner", out)
        self.assertIn("1 of 1 files have an owner rule", out)
        # without the flag the document is unchanged
        code, out = self.run_query(["--path", "src/app.py", "--format", "json", "--repo",
                                    "o/pathfix"])
        self.assertNotIn("owners", json.loads(out))

    def test_owners_needs_a_path(self) -> None:
        code, out = self.run_query(["#1", "--owners", "--format", "json"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["kind"], "error")

    def test_time_aware_against_a_clone(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git not installed")
        tmp = tempfile.mkdtemp()
        try:
            work = os.path.join(tmp, "work")
            os.makedirs(os.path.join(work, ".github"))
            _git(work, "init", "-q", "-b", "main")
            _git(work, "config", "user.email", "t@example.invalid")
            _git(work, "config", "user.name", "t")

            def commit(text, when):
                with open(os.path.join(work, ".github", "CODEOWNERS"), "w", newline="\n") as f:
                    f.write(text)
                _git(work, "add", "-A")
                _git(work, "commit", "-q", "-m", when, env={"GIT_COMMITTER_DATE": when + "T00:00:00Z",
                                                           "GIT_AUTHOR_DATE": when + "T00:00:00Z"})
                return subprocess.run(["git", "rev-parse", "HEAD:.github/CODEOWNERS"], cwd=work,
                                      capture_output=True, text=True, check=True).stdout.strip()

            commit("* @old\n", "2026-01-01")
            blob = commit("* @alice\n", "2026-03-01")
            dest = os.path.join(tmp, "clones", "o", "pathfix.git")
            os.makedirs(os.path.dirname(dest))
            _git(tmp, "clone", "-q", "--bare", work, dest)
            self.conn.execute("UPDATE codeowners_scope SET source_sha = %s WHERE node_id = ANY(%s)",
                              (blob, list(self.scopes.values())))
            with mock.patch.dict(os.environ, {"DG_CLONE_DIR": os.path.join(tmp, "clones")}):
                hist = co.history(self.conn, self.repo)
            self.assertTrue(hist.checked, hist.detail)
            from datetime import datetime, timezone
            times = [datetime(2026, 2, 1, tzinfo=timezone.utc),
                     datetime(2026, 4, 1, tzinfo=timezone.utc), None]
            rev = co.revision_doc(co.recorded(self.conn, self.repo), hist, times)
            self.assertEqual((rev["at_head"], rev["commits_checked"], rev["commits_under_revision"]),
                             (True, 2, 1))
            self.assertTrue(rev["in_force_from"].startswith("2026-03-01"))
            self.assertIsNone(rev["in_force_until"])
            d = co.owners_doc(self.conn, self.repo, ["x.py"], times, hist=hist)
            self.assertIn("owners_revision_differs", [m["code"] for m in co.missing(d)])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class _NoClose:
    def __init__(self, conn) -> None:
        self._conn = conn

    def close(self) -> None:
        pass

    def __getattr__(self, name):
        return getattr(self._conn, name)
