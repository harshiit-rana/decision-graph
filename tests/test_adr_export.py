"""`dg export adr` (#188): one Decision as MADR 4.0.0, "not evidenced" where the record is silent.

Standalone: the reference parser, Markdown escaping, the MADR shape, and a golden of a fixed
Decision. Database-gated: finding a Decision by its issue or pull request, and the CLI.
"""

from __future__ import annotations

import io
import os
import re
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from decision_graph import adr_export as ax

DSN = os.environ.get("DATABASE_URL")
GOLDEN = Path(__file__).resolve().parent / "golden" / "adr" / "decision.md"
UTC = timezone.utc


def facts(**over) -> ax.DecisionFacts:
    f = ax.DecisionFacts(
        node_id=42, status="reconstructed", decided_at=datetime(2026, 1, 25, tzinfo=UTC),
        title="change default redirect code to 303", repo="o/r",
        motivated_by=[ax.Linked("issue", "100", "change default redirect code to 303",
                                "https://github.com/o/r/issues/100", datetime(2026, 1, 23, tzinfo=UTC),
                                author="maint", body="Redirect defaults to a 302.\n\nUse 303 instead.")],
        implemented_by=[ax.Linked("pull_request", "101", "redirect defaults to 303",
                                  "https://github.com/o/r/pull/101", datetime(2026, 1, 24, tzinfo=UTC),
                                  merged_at=datetime(2026, 1, 25, tzinfo=UTC), author="maint")],
        released_in=[ax.Linked("release", "3.2.0", "3.2.0", "https://github.com/o/r/releases/3.2.0",
                               datetime(2026, 2, 1, tzinfo=UTC))],
        reviewers=["rev1", "rev2"],
    )
    for k, v in over.items():
        setattr(f, k, v)
    return f


MADR_SECTIONS = ["Context and Problem Statement", "Considered Options", "Decision Outcome",
                 "Consequences", "More Information"]


class RefTest(unittest.TestCase):
    def test_forms(self) -> None:
        self.assertEqual(ax.parse_ref("#5895"), ("5895", True, True))
        self.assertEqual(ax.parse_ref("5895"), ("5895", True, True))
        self.assertEqual(ax.parse_ref("issue #5895"), ("5895", True, False))
        self.assertEqual(ax.parse_ref("PR #5898"), ("5898", False, True))
        self.assertEqual(ax.parse_ref("pull request 5898"), ("5898", False, True))
        for bad in ("", "abc", "#12a", "commit abc1234", "#1; rm"):
            with self.assertRaises(ax.RefError):
                ax.parse_ref(bad)


class EscapeTest(unittest.TestCase):
    def test_repository_text_is_inert(self) -> None:
        self.assertEqual(ax.md("[x](javascript:1) <script> *b* `c` & d\n# e"),
                         r"\[x\]\(javascript:1\) &lt;script&gt; \*b\* \`c\` &amp; d \# e")
        self.assertNotIn("\x1b", ax.md("a\x1b[31mb"))

    def test_only_plain_https_urls_are_linked(self) -> None:
        self.assertEqual(ax.link("issue #1", "https://github.com/o/r/issues/1"),
                         "[issue #1](https://github.com/o/r/issues/1)")
        for url in ("javascript:alert(1)", "http://x", "https://x/a)b", "https://x/ y", None):
            self.assertEqual(ax.link("issue #1", url), "issue #1")


class ShapeTest(unittest.TestCase):
    def text(self, f=None) -> str:
        return ax.render_madr(f or facts(), exported_on="2026-11-27")

    def test_it_is_madr(self) -> None:
        text = self.text()
        front = re.match(r"^---\n(.*?)\n---\n", text, flags=re.S)
        self.assertIsNotNone(front, "MADR files open with YAML front matter")
        keys = [l.split(":")[0] for l in front.group(1).splitlines() if l and not l.startswith("#")]
        self.assertEqual(keys, ["status", "date"])
        self.assertIn("status: accepted", front.group(1))
        heads = re.findall(r"^#{2,3} (.+)$", text, flags=re.M)
        self.assertEqual([h for h in heads if h in MADR_SECTIONS], MADR_SECTIONS)
        self.assertEqual(len(re.findall(r"^# ", text[front.end():], flags=re.M)), 1)
        self.assertRegex(text, r'Chosen option: "redirect defaults to 303", because:')

    def test_the_silent_sections_say_so(self) -> None:
        text = self.text()
        for section in ("Consequences",):
            body = text.split(f"### {section}\n\n", 1)[1].split("\n\n", 1)[0]
            self.assertEqual(body, ax.NOT_EVIDENCED)
        self.assertIn("Any other option: not evidenced in the repository", text)
        self.assertIn("because: not evidenced in the repository", text)
        self.assertIn("Decision makers, consulted, informed: not evidenced", text)
        self.assertNotIn("decision-makers", text)  # never filled in from authorship

    def test_every_fact_links_to_its_record(self) -> None:
        text = self.text()
        for url in ("issues/100", "pull/101", "releases/3.2.0"):
            self.assertIn(f"(https://github.com/o/r/{url})", text)

    def test_nothing_recorded(self) -> None:
        text = self.text(facts(motivated_by=[], implemented_by=[], released_in=[], reviewers=[]))
        self.assertIn("No motivating issue is recorded", text)
        self.assertIn("Chosen option: not evidenced in the repository. No current implementer", text)
        self.assertIn("Reviews: none recorded", text)

    def test_hostile_titles_stay_out_of_the_front_matter(self) -> None:
        im = facts().implemented_by[0]
        im.title = "x\n---\nstatus: rejected\n# owned"
        text = self.text(facts(implemented_by=[im]))
        self.assertEqual(text.count("\n---\n"), 1)
        self.assertNotIn("status: rejected\n", text)

    def test_golden(self) -> None:
        text = self.text()
        if os.environ.get("DG_REGEN_GOLDEN"):
            GOLDEN.parent.mkdir(parents=True, exist_ok=True)
            GOLDEN.write_text(text, encoding="utf-8", newline="\n")
        self.assertEqual(text, GOLDEN.read_text(encoding="utf-8"))


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class GraphTest(unittest.TestCase):
    def setUp(self) -> None:
        from decision_graph import db

        self.conn = db.connect(DSN)
        self.conn.execute("SET CONSTRAINTS ALL DEFERRED")
        c = self.conn
        self.repo = c.execute("INSERT INTO node (node_type, external_id, title) VALUES "
                              "('repository', 'o/adr', 'o/adr') RETURNING id").fetchone()["id"]
        key = f"thread:{self.repo}:100"

        def node(t, ext, title):
            return c.execute("INSERT INTO node (node_type, external_id, repo_node_id, title, url, thread_key) "
                             "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                             (t, ext, self.repo, title, f"https://github.com/o/adr/{t}/{ext}", key)).fetchone()["id"]

        def edge(s, d, t):
            c.execute("INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, extractor, "
                      "valid_from, observed_at) VALUES (%s, %s, %s, 'explicit', 'explicit', 't', "
                      "'2026-01-01', '2026-01-01')", (s, d, t))

        issue = node("issue", "100", "make it configurable")
        c.execute("INSERT INTO issue (node_id, number, state, body) VALUES (%s, 100, 'closed', 'please')", (issue,))
        pr = node("pull_request", "101", "fix: make it configurable")
        c.execute("INSERT INTO pull_request (node_id, number, state, merged_at) "
                  "VALUES (%s, 101, 'closed', '2026-01-02')", (pr,))
        self.dec = node("decision", key, "make it configurable")
        c.execute("INSERT INTO decision (node_id, status, summary) VALUES (%s, 'reconstructed', 's')", (self.dec,))
        edge(self.dec, issue, "motivated_by")
        edge(self.dec, pr, "implemented_by")
        author = c.execute("INSERT INTO node (node_type, external_id, title) VALUES "
                           "('person', 'adr-author', 'adr-author') RETURNING id").fetchone()["id"]
        edge(author, pr, "created")

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    def test_found_by_issue_or_pull_request_only(self) -> None:
        self.assertEqual(ax.find(self.conn, "#100", self.repo), [self.dec])
        self.assertEqual(ax.find(self.conn, "pr #101", self.repo), [self.dec])
        self.assertEqual(ax.find(self.conn, "issue #101", self.repo), [])  # 101 is a pull request
        self.assertEqual(ax.find(self.conn, "pr #100", self.repo), [])
        self.assertEqual(ax.find(self.conn, "#999", self.repo), [])

    def test_facts(self) -> None:
        f = ax.read_facts(self.conn, self.dec)
        self.assertEqual([m.ref for m in f.motivated_by], ["issue #100"])
        self.assertEqual([(i.ref, i.author) for i in f.implemented_by], [("pull request #101", "adr-author")])
        text = ax.render_madr(f, exported_on="2026-11-27")
        self.assertIn("from o/adr on 2026-11-27", text)
        self.assertIn("merged 2026-01-02, opened by adr-author", text)

    def test_cli_refuses_and_writes(self) -> None:
        from decision_graph import cli

        # Same connection, so the uncommitted fixture is visible; closing it is the test's job.
        with mock.patch("decision_graph.db.connect", return_value=self.conn), \
                mock.patch.object(self.conn, "close"):
            err, out = io.StringIO(), io.StringIO()
            with redirect_stderr(err), redirect_stdout(out):
                code = cli.main(["export", "adr", "#999", "--repo", "o/adr"])
            self.assertEqual(code, 1)
            self.assertIn("That is a result, not a failure", err.getvalue())
            out = io.StringIO()
            with redirect_stdout(out):
                code = cli.main(["export", "adr", "--repo", "o/adr", "#100"])
            self.assertEqual(code, 0)
            self.assertTrue(out.getvalue().startswith("---\n# Exported by TraceMind"))


if __name__ == "__main__":
    unittest.main()
