"""What the repository declares in files (#187): ADR files and import-linter contracts.

Parser checks run anywhere. The pass runs over a tiny repository on disk (neither flask nor
urllib3 has an ADR directory or an import-linter config at HEAD, checked 2026-12-25) and needs
DATABASE_URL; every test removes its own repository node, which cascades.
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

from decision_graph import declared, reasoning

DSN = os.environ.get("DATABASE_URL")

MADR4 = """---
status: "superseded by [ADR-0003](0003-use-y.md)"
date: 2024-01-02
---

# Use X for parsing

## Context and Problem Statement
See https://github.com/o/r/pull/5 and ADR #3.
"""

MADR2 = """# Use Y

* Status: accepted
* Date: 2024-03-04

Technical story: https://github.com/O/R/issues/7, not https://github.com/other/r/pull/5
<!-- https://github.com/o/r/pull/9 hidden -->

## Context
"""

ADR_TOOLS = """# 1. Record architecture decisions

Date: 2016-02-12

## Status

Accepted

## Context

We need to record decisions.
"""


class ParseTest(unittest.TestCase):
    def test_madr_front_matter(self) -> None:
        adr = declared.parse_adr(MADR4)
        self.assertEqual((adr.format, adr.title, adr.status_word, adr.date),
                         ("madr", "Use X for parsing", "superseded", "2024-01-02"))
        self.assertEqual(adr.status_text, "superseded by [ADR-0003](0003-use-y.md)")
        self.assertEqual(adr.superseded_by, ["0003-use-y.md"])

    def test_madr_bullets(self) -> None:
        adr = declared.parse_adr(MADR2)
        self.assertEqual((adr.format, adr.title, adr.status_word, adr.date),
                         ("madr", "Use Y", "accepted", "2024-03-04"))
        self.assertEqual(adr.superseded_by, [])

    def test_adr_tools(self) -> None:
        adr = declared.parse_adr(ADR_TOOLS)
        self.assertEqual((adr.format, adr.title, adr.status_text, adr.status_word, adr.date),
                         ("adr-tools", "1. Record architecture decisions", "Accepted", "accepted",
                          "2016-02-12"))

    def test_adr_tools_superseded(self) -> None:
        text = ADR_TOOLS.replace("Accepted", "Superseded by [2. Use Z](0002-use-z.md)")
        adr = declared.parse_adr(text)
        self.assertEqual((adr.status_word, adr.superseded_by), ("superseded", ["0002-use-z.md"]))

    def test_a_status_word_is_never_guessed(self) -> None:
        for text, want in [("Draft", None), ("Accepted ✅", "accepted"), ("not accepted", None),
                           ("**Rejected**", "rejected"), ("", None), (None, None),
                           ("Superseded", "superseded"), ("acceptedly", None)]:
            with self.subTest(text=text):
                self.assertEqual(declared.status_word(text), want)

    def test_other_layouts_keep_only_a_title(self) -> None:
        adr = declared.parse_adr("# Some notes\n\nWe chose Postgres.\n")
        self.assertEqual((adr.format, adr.title, adr.status_text, adr.status_word),
                         ("unrecognised", "Some notes", None, None))
        # A front matter that never closes is not front matter.
        self.assertEqual(declared.parse_adr("---\nstatus: accepted\n# T\n").format, "unrecognised")

    def test_a_link_resolves_only_inside_the_repository(self) -> None:
        self.assertEqual(declared.resolve_link("docs/adr/0002-x.md", "0003-y.md"), "docs/adr/0003-y.md")
        self.assertEqual(declared.resolve_link("docs/adr/0002-x.md", "./0003-y.md#ctx"), "docs/adr/0003-y.md")
        for bad in ("../../../etc/passwd.md", "https://e.com/x.md", "/abs.md", "0003-y.txt"):
            with self.subTest(bad=bad):
                self.assertIsNone(declared.resolve_link("docs/adr/0002-x.md", bad))

    def test_which_paths_are_adrs(self) -> None:
        yes = ["docs/adr/0001-x.md", "doc/adr/0002-y.md", "ADR/1.md", "architecture/decisions/0001.md",
               "docs/decision-records/a.md"]
        no = ["docs/adr/README.md", "docs/adr/template.md", "docs/adr/adr-template.md", "docs/adr/x.rst",
              "docs/adr/sub/0001.md", "src/adr.md", "docs/adrx/1.md"]
        for p in yes:
            self.assertTrue(declared.is_adr_path(p), p)
        for p in no:
            self.assertFalse(declared.is_adr_path(p), p)
        self.assertTrue(declared.adr_candidate("docs/adr/README.md"))  # counted as skipped

    def test_only_full_urls_and_shas_of_this_repository(self) -> None:
        sha = "a" * 40
        text = (f"#3 and ADR #4, https://github.com/o/r/pull/5, https://github.com/O/R/issues/7, "
                f"https://github.com/other/r/pull/8, https://github.com/o/r/commit/{'b' * 40}, "
                f"https://github.com/o/r/commit/abcdef1, {sha}, <!-- https://github.com/o/r/pull/9 -->")
        numbers, url_shas, bare = declared.explicit_targets(text, "o/r")
        self.assertEqual(numbers, {5, 7})
        self.assertEqual(url_shas, {"b" * 40})
        self.assertEqual(bare, {sha})

    def test_import_linter_contracts(self) -> None:
        toml = ('[tool.importlinter]\nroot_package = "app"\n\n[[tool.importlinter.contracts]]\n'
                'id = "no-db"\nname = "UI may not import db"\ntype = "forbidden"\n'
                'source_modules = ["app.ui"]\nforbidden_modules = ["app.db"]\n\n'
                '[[tool.importlinter.contracts]]\nname = "Layers"\ntype = "layers"\nlayers = ["a", "b"]\n')
        self.assertTrue(declared.mentions_linter("pyproject.toml", toml))
        got = declared.parse_contracts("pyproject.toml", toml)
        self.assertEqual([(c.ident, c.name, c.type) for c in got],
                         [("no-db", "UI may not import db", "forbidden"), ("Layers", "Layers", "layers")])
        ini = ("[importlinter]\nroot_package = app\n\n[importlinter:contract:one]\nname = One %(x)s\n"
               "type = independence\nmodules =\n    app.a\n    app.b\n")
        got = declared.parse_contracts("setup.cfg", ini)
        self.assertEqual([(c.ident, c.name, c.type) for c in got], [("one", "One %(x)s", "independence")])
        self.assertIsNone(declared.parse_contracts("pyproject.toml", "[tool.importlinter\n"))
        self.assertIsNone(declared.parse_contracts("setup.cfg", "no section header\n"))
        self.assertFalse(declared.mentions_linter("pyproject.toml", "[tool.black]\n"))
        self.assertFalse(declared.mentions_linter("setup.cfg", "[flake8]\n"))


class HostileCorpusTest(unittest.TestCase):
    """The #145 corpus as an ADR file and as config text: the parsers never raise, a status word
    comes only from the fixed list, and a link never leaves the repository."""

    def test_parsers_hold(self) -> None:
        import json

        fixtures = Path(__file__).parent / "fixtures"
        cases = json.loads((fixtures / "adversarial_surfaces.json").read_text(encoding="utf-8"))["cases"]
        bodies = json.loads((fixtures / "adversarial_bodies.json").read_text(encoding="utf-8"))["cases"]
        texts = [c["text"] * c.get("repeat", 1) for c in cases] + [c["body"] for c in bodies]
        self.assertGreater(len(texts), 10)
        for text in texts:
            for wrapped in (text, f"---\nstatus: {text}\n---\n# {text}\n",
                            f"# {text}\n\n## Status\n\nSuperseded by [x]({text}.md)\n"):
                adr = declared.parse_adr(wrapped)
                self.assertIn(adr.status_word, (None, *declared.STATUS_WORDS))
                self.assertLessEqual(len(adr.title or ""), declared.MAX_FIELD)
                for target in adr.superseded_by:
                    got = declared.resolve_link("docs/adr/0001-x.md", target)
                    self.assertTrue(got is None or not got.startswith(".."), got)
            for path in declared.LINTER_CONFIGS:
                declared.parse_contracts(path, f"[importlinter:contract:x]\nname = {text}\n")
                declared.parse_contracts(path, f'[[tool.importlinter.contracts]]\nname = "{text}"\n')
            declared.explicit_targets(text, "o/r")


class NoWalkReadsMentionsTest(unittest.TestCase):
    def test_neither_edge_set_lists_mentions(self) -> None:
        for mode, edges in reasoning.MODE_EDGES.items():
            with self.subTest(mode=mode):
                self.assertNotIn("mentions", edges)


class StatusLinesTest(unittest.TestCase):
    def test_counts_only(self) -> None:
        from datetime import datetime, timezone

        p = dict(repo="o/r", adrs=2, import_contracts=1, finished_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                 started_at=None, outcome="ok", error=None, adr_skipped=1, adr_unrecognised=0,
                 linter_unparsed=0, linter_configs=1, blobs_fetched=4, mentions_current=1,
                 mentions_unresolved=2)
        text = "\n".join(declared.status_lines([p], lambda t: t, lambda t: t))
        self.assertIn("2 ADR files, 1 import-linter contracts", text)
        self.assertIn("not Decisions", text)
        self.assertIn("4 blobs fetched", text)
        self.assertIn("1 explicit (full URL or sha), 2 naming nothing in the graph yet", text)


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
            (src / name).parent.mkdir(parents=True, exist_ok=True)
            (src / name).write_text(text, encoding="utf-8", newline="\n")
            _git(src, "add", name)
    _git(src, "commit", "-q", "--allow-empty", "-m", message)
    return _git(src, "rev-parse", "HEAD")


PYPROJECT = ('[project]\nname = "app"\n\n[[tool.importlinter.contracts]]\nid = "no-db"\n'
             'name = "UI may not import db"\ntype = "forbidden"\nsource_modules = ["app.ui"]\n'
             'forbidden_modules = ["app.db"]\n')
SETUP_CFG = "[flake8]\nmax-line-length = 100\n"
HOSTILE = "# \x1b[31mEvil\x00 title\u202e\n\n* Status: accepted\n\nhttps://github.com/o/r/pull/5\n"


@unittest.skipUnless(DSN, "DATABASE_URL not set")
@unittest.skipUnless(shutil.which("git"), "git not installed")
class DeclaredPassTest(unittest.TestCase):
    def setUp(self) -> None:
        from decision_graph import db, extractors
        from decision_graph.config import Settings

        self.tmp = tempfile.TemporaryDirectory()
        src = Path(self.tmp.name) / "src"
        src.mkdir()
        _git(src, "init", "-q")
        self.first = _commit(src, "adrs", {
            "docs/adr/0001-record.md": ADR_TOOLS,
            "docs/adr/0002-use-x.md": MADR4,
            "docs/adr/0003-use-y.md": MADR2,
            "docs/adr/README.md": "# ADRs\n",
            "docs/adr/template.md": "# Title\n\n* Status: proposed\n",
            "docs/adr/0004-bin.md": "\xff",  # written as UTF-8 here; replaced with bad bytes below
            "pyproject.toml": PYPROJECT,
            "setup.cfg": SETUP_CFG,
            "src/app.py": "x = 1\n",
        })
        (src / "docs/adr/0004-bin.md").write_bytes(b"# T\xff\xfe\n")
        _git(src, "add", "docs/adr/0004-bin.md")
        self.second = _commit(src, "binary adr", {})
        self.src = src

        self.conn = db.connect(DSN)
        self.repo = self.conn.execute(
            "INSERT INTO node (node_type, external_id) VALUES ('repository', %s) RETURNING id",
            (f"zz-declared-{uuid.uuid4().hex[:12]}",)).fetchone()["id"]
        self.pr5 = self.node("pull_request", "5")
        self.issue3 = self.node("issue", "3")  # named only as "ADR #3": must get no edge
        self.conn.commit()
        self.ctx = extractors.Context(
            conn=self.conn, client=None,  # type: ignore[arg-type]
            settings=Settings(database_url=DSN, github_token="x", target_repo="o/r",
                              clone_dir=str(Path(self.tmp.name) / "clones")),
            repo_node_id=self.repo)

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.execute("DELETE FROM node WHERE id = %s", (self.repo,))
        self.conn.commit()
        self.conn.close()
        self.tmp.cleanup()

    def node(self, node_type: str, ext: str, title: str = "t") -> int:
        return self.conn.execute(
            "INSERT INTO node (node_type, repo_node_id, external_id, title) VALUES (%s, %s, %s, %s) RETURNING id",
            (node_type, self.repo, ext, title)).fetchone()["id"]

    def run_pass(self, remote: str | None = None):
        return declared.ingest_declared(self.ctx, remote=remote or str(self.src))

    def rows(self) -> dict[str, dict]:
        return {r["external_id"]: r for r in self.conn.execute(
            "SELECT n.external_id, n.title, d.* FROM declared_decision d JOIN node n ON n.id = d.node_id "
            "WHERE n.repo_node_id = %s", (self.repo,)).fetchall()}

    def mentions(self, current: bool = True) -> list[tuple]:
        cond = "e.valid_to IS NULL AND e.retracted_at IS NULL" if current else "e.valid_to IS NOT NULL"
        return [tuple(r.values()) for r in self.conn.execute(
            f"SELECT s.external_id AS src, d.node_type::text AS t, d.external_id AS dst, e.extractor, "
            f"e.evidence_tier::text AS tier FROM edge e JOIN node s ON s.id = e.src_node_id "
            f"JOIN node d ON d.id = e.dst_node_id WHERE s.repo_node_id = %s AND e.edge_type = 'mentions' "
            f"AND {cond} ORDER BY 1, 3", (self.repo,)).fetchall()]

    def test_one_pass_reads_what_the_files_state(self) -> None:
        got = self.run_pass()
        self.assertEqual(got.outcome, "ok", got.error)
        rows = self.rows()
        self.assertEqual(sorted(rows), ["adr:docs/adr/0001-record.md", "adr:docs/adr/0002-use-x.md",
                                        "adr:docs/adr/0003-use-y.md", "import_contract:pyproject.toml:no-db"])
        # README, template and the non-UTF-8 file are skipped and counted; setup.cfg has no linter section.
        self.assertEqual((got.adr_files, got.adr_skipped, got.adr_unrecognised), (3, 3, 0))
        self.assertEqual((got.linter_configs, got.contracts, got.linter_unparsed), (1, 1, 0))
        self.assertEqual(got.head_sha, self.second)
        a1, a2, a3 = (rows[f"adr:docs/adr/{n}"] for n in ("0001-record.md", "0002-use-x.md", "0003-use-y.md"))
        self.assertEqual((a1["format"], a1["status_word"], a1["title"]),
                         ("adr-tools", "accepted", "1. Record architecture decisions"))
        self.assertEqual((a2["format"], a2["status_word"]), ("madr", "superseded"))
        self.assertEqual(a2["superseded_by_node_id"], a3["node_id"])  # the file links 0003 by path
        self.assertIsNone(a3["superseded_by_node_id"])
        for r in (a1, a2, a3):
            self.assertEqual((r["added_commit_sha"], r["last_commit_sha"], r["present_at_head"]),
                             (self.first, self.first, True))
        c = rows["import_contract:pyproject.toml:no-db"]
        self.assertEqual((c["kind"], c["format"], c["contract_type"], c["title"]),
                         ("import_contract", "pyproject", "forbidden", "UI may not import db"))
        self.assertIsNone(c["status_word"])
        # Only full URLs to this repository: PR 5 (from 0002). "ADR #3" is not issue 3; issue 7 and
        # the commented-out PR 9 are not in the graph / not read; other/r is another repository.
        self.assertEqual(self.mentions(), [("adr:docs/adr/0002-use-x.md", "pull_request", "5",
                                            "declared_file_url", "explicit")])
        self.assertEqual((got.mentions_current, got.mentions_unresolved), (1, 1))
        self.assertEqual(got.revisions_added, 4)

    def test_a_second_pass_changes_nothing_and_an_edit_is_a_revision(self) -> None:
        self.run_pass()
        again = self.run_pass()
        self.assertEqual((again.revisions_added, again.gone_at_head), (0, 0))
        # The repository edits 0002 (drops its URL) and deletes 0001.
        third = _commit(self.src, "edit", {
            "docs/adr/0002-use-x.md": MADR4.replace("https://github.com/o/r/pull/5", "nothing"),
            "docs/adr/0001-record.md": None})
        got = self.run_pass()
        self.assertEqual((got.revisions_added, got.gone_at_head), (2, 1))
        rows = self.rows()
        gone = rows["adr:docs/adr/0001-record.md"]
        self.assertFalse(gone["present_at_head"])
        self.assertEqual(rows["adr:docs/adr/0002-use-x.md"]["last_commit_sha"], third)
        revs = self.conn.execute(
            "SELECT blob_sha, commit_sha FROM declared_revision WHERE node_id = %s ORDER BY id",
            (gone["node_id"],)).fetchall()
        self.assertEqual([(r["blob_sha"] is None, r["commit_sha"]) for r in revs],
                         [(False, self.first), (True, third)])
        # The edge the edit took away ended; it was not deleted.
        self.assertEqual(self.mentions(), [])
        self.assertEqual(len(self.mentions(current=False)), 1)
        # Revisions are history.
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute("UPDATE declared_revision SET status_text = 'x' WHERE node_id = %s",
                              (gone["node_id"],))
        self.conn.rollback()

    def test_a_link_resolves_on_a_later_pass(self) -> None:
        self.run_pass()
        self.node("issue", "7")
        self.conn.commit()
        got = self.run_pass()
        self.assertEqual(got.mentions_unresolved, 0)
        self.assertIn(("adr:docs/adr/0003-use-y.md", "issue", "7", "declared_file_url", "explicit"),
                      self.mentions())

    def test_hostile_text_is_stored_as_written_minus_nul(self) -> None:
        _commit(self.src, "hostile", {"docs/adr/0009-evil.md": HOSTILE})
        self.run_pass()
        row = self.rows()["adr:docs/adr/0009-evil.md"]
        self.assertEqual(row["title"], "\x1b[31mEvil title\u202e")
        self.assertEqual(row["status_word"], "accepted")

    def test_untyped_retrieval_never_starts_from_one(self) -> None:
        from decision_graph import retrieval

        self.run_pass()
        got = retrieval.find_candidates(self.conn, "Use X for parsing", repo_node_id=self.repo)
        self.assertNotIn("declared_decision", [c.node_type for c in got])

    def test_a_blobless_clone_fetches_only_the_blobs_it_reads(self) -> None:
        server = Path(self.tmp.name) / "server.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(self.src), str(server)], check=True)
        _git(server, "config", "uploadpack.allowFilter", "true")
        _git(server, "config", "uploadpack.allowAnySHA1InWant", "true")
        got = self.run_pass(remote=server.as_uri())
        self.assertEqual(got.outcome, "ok", got.error)
        # 0001-0004 and the two configs: six blobs, never src/app.py or the README.
        self.assertEqual(got.blobs_fetched, 6)
        self.assertEqual(got.adr_files, 3)

    def test_a_clone_that_fails_is_recorded_not_raised(self) -> None:
        got = self.run_pass(remote=str(Path(self.tmp.name) / "no-such-repo"))
        self.assertEqual(got.outcome, "clone_failed")
        row = self.conn.execute("SELECT outcome, error FROM declared_pass WHERE repo_node_id = %s",
                                (self.repo,)).fetchone()
        self.assertEqual(row["outcome"], "clone_failed")
        self.assertTrue(row["error"])

    def test_dg_status_shows_counts(self) -> None:
        self.run_pass()
        mine = [p for p in declared.latest_passes(self.conn) if p["repo_node_id"] == self.repo]
        text = "\n".join(declared.status_lines(mine, lambda t: t, lambda t: t))
        self.assertIn("3 ADR files, 1 import-linter contracts", text)
        self.assertNotIn("Use X", text)

    def test_a_detail_row_needs_a_declared_node(self) -> None:
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute("INSERT INTO declared_decision (node_id, kind, path, format) "
                              "VALUES (%s, 'adr', 'x.md', 'madr')", (self.pr5,))
        self.conn.rollback()


if __name__ == "__main__":
    unittest.main()
