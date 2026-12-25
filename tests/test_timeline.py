"""Decision timeline (#215): `dg timeline`, per repository or per path, and `dg report`'s section.

Standalone: the bounds parser, supersession chains, every gap and refusal sentence fixed text,
argument errors (as a JSON error document with --format json). Database-gated: one fixture with
Decision A superseded by B ("This replaces #2."), C reversed by a revert trailer, and two commits
on the path that reach no Decision; order, chains, labels, --since/--until, the not-run gap, the
schema, the goldens, the four formats, and the report section reading the same collect.
"""

from __future__ import annotations

import io
import json
import os
import re
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from decision_graph import contract, lifecycle, timeline
from tests.test_contract import SCHEMA, validate

DSN = os.environ.get("DATABASE_URL")
UTC = timezone.utc
T0 = datetime(2026, 1, 10, tzinfo=UTC)
GOLDEN = Path(__file__).resolve().parent / "golden" / "timeline"
SHA = {k: k * 40 for k in "0123456789abcdef"}


class BoundsTest(unittest.TestCase):
    def test_a_bare_until_date_includes_that_day_and_naive_times_are_utc(self) -> None:
        self.assertEqual(timeline.parse_bound("--until", "2026-01-31", end_of_day=True),
                         datetime(2026, 1, 31, 23, 59, 59, 999999, tzinfo=UTC))
        self.assertEqual(timeline.parse_bound("--since", "2026-01-31", end_of_day=False),
                         datetime(2026, 1, 31, tzinfo=UTC))
        self.assertEqual(timeline.parse_bound("--since", "2026-01-31T05:00:00Z", end_of_day=False),
                         datetime(2026, 1, 31, 5, tzinfo=UTC))
        self.assertIsNone(timeline.parse_bound("--since", None, end_of_day=False))

    def test_a_bad_date_is_a_sentence(self) -> None:
        with self.assertRaisesRegex(timeline.TimelineError, "is not a date"):
            timeline.parse_bound("--since", "last tuesday", end_of_day=False)

    def test_cli_errors_are_a_json_error_document_with_format_json(self) -> None:
        for argv, needle in ((["--since", "soon", "--format", "json"], "is not a date"),
                             (["--depth", "0", "--format", "json"], "--depth 0")):
            with self.subTest(argv=argv):
                out = io.StringIO()
                with redirect_stdout(out):
                    code = timeline.main(argv)
                doc = json.loads(out.getvalue())
                self.assertEqual((code, doc["kind"]), (2, "error"))
                self.assertIn(needle, doc["error"]["message"])
                self.assertEqual(validate(doc, SCHEMA), [])

    def test_the_dg_command_forwards_everything_after_its_word(self) -> None:
        from unittest import mock

        from decision_graph import cli

        got = []
        with mock.patch.object(timeline, "main", side_effect=lambda argv: got.append(argv) or 0), \
                mock.patch.object(cli, "use_role_dsn"):
            cli.main(["timeline", "--path", "src/app.py", "--format", "json"])
        self.assertEqual(got, [["--path", "src/app.py", "--format", "json"]])


class ChainTest(unittest.TestCase):
    def test_chains_follow_links_from_each_root(self) -> None:
        self.assertEqual(timeline._chains([(1, 2), (2, 3)]), [[1, 2, 3]])
        self.assertEqual(timeline._chains([(1, 2), (1, 3)]), [[1, 2], [1, 3]])
        self.assertEqual(timeline._chains([]), [])

    def test_a_cycle_ends_instead_of_looping(self) -> None:
        chains = timeline._chains([(1, 2), (2, 1)])
        self.assertTrue(chains)
        self.assertTrue(all(len(c) == len(set(c)) for c in chains))


class FixedTextTest(unittest.TestCase):
    def test_every_sentence_is_system_text(self) -> None:
        # No sentence interpolates repository text: the only placeholders are counts.
        for k, v in {**timeline.GAPS, **timeline.REFUSALS}.items():
            with self.subTest(code=k):
                self.assertEqual(set(re.findall(r"\{(\w*)\}", v)) - {"n"}, set())

    def test_every_event_kind_is_in_the_schema(self) -> None:
        enum = SCHEMA["$defs"]["timeline_event"]["properties"]["event"]["enum"]
        self.assertEqual(enum, list(timeline.EVENTS))
        codes = SCHEMA["$defs"]["timeline_document"]["properties"]["gaps"]["items"]["properties"]["code"]["enum"]
        self.assertEqual(codes, list(timeline.GAPS))


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class TimelineFixture(unittest.TestCase):
    def setUp(self) -> None:
        from decision_graph import db, threads

        self.conn = db.connect(DSN)
        c = self.conn
        if c.execute("SELECT to_regclass('public.decision_state_event') IS NULL AS m").fetchone()["m"]:
            self.skipTest("migration 0026 not applied")
        c.execute("SET CONSTRAINTS ALL DEFERRED")
        c.execute("SET TIME ZONE 'UTC'")
        self.repo = c.execute("INSERT INTO node (node_type, external_id, title) VALUES "
                              "('repository', 'o/timeline', 'o/timeline') RETURNING id").fetchone()["id"]
        repo = self.repo
        key = {"A": threads.issue_key(repo, 1), "B": threads.issue_key(repo, 5),
               "C": threads.issue_key(repo, 7), "S": threads.issue_key(repo, 9)}
        day = lambda n: T0 + timedelta(days=n)  # noqa: E731
        self.day = day

        def node(t, ext, title, thread=None, at=None, raw=None, owner=repo):
            return c.execute(
                "INSERT INTO node (node_type, external_id, repo_node_id, title, thread_key, "
                "source_created_at, raw, url) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (t, ext, owner, title, thread, at, json.dumps(raw) if raw else None,
                 None if t in ("decision", "file", "person") else f"https://github.com/o/timeline/{t}/{ext}")
            ).fetchone()["id"]

        def edge(s, d, t, at=T0):
            return c.execute(
                "INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, extractor, "
                "valid_from, observed_at) VALUES (%s, %s, %s, 'explicit', 'explicit', 'test_fixture', "
                "%s, %s) RETURNING id", (s, d, t, at, at)).fetchone()["id"]

        alice = node("person", "alice", "alice", owner=None)
        bob = node("person", "bob", "bob", owner=None)

        def issue(num, thread, at, title, author, assoc="MEMBER"):
            nid = node("issue", str(num), title, thread, at, {"author_association": assoc})
            c.execute("INSERT INTO issue (node_id, number, state) VALUES (%s, %s, 'closed')", (nid, num))
            edge(author, nid, "created", at)
            return nid

        def pr(num, thread, at, title, author, merged, body=None):
            nid = node("pull_request", str(num), title, thread, at, {"author_association": "MEMBER"})
            c.execute("INSERT INTO pull_request (node_id, number, state, merged_at, closed_by, body) "
                      "VALUES (%s, %s, 'closed', %s, 'bob', %s)", (nid, num, merged, body))
            edge(author, nid, "created", at)
            return nid

        def commit(sha, at, title, author, thread=None, message=None):
            nid = node("commit", sha, title, thread)
            c.execute("INSERT INTO commit (node_id, sha, message, committed_at) VALUES (%s, %s, %s, %s)",
                      (nid, sha, message or title, at))
            edge(author, nid, "created", at)
            c.execute("INSERT INTO commit_files (commit_node_id, outcome, parents, files) "
                      "VALUES (%s, 'extracted', 1, 1)", (nid,))
            return nid

        def decision(thread, title, motivated, implemented):
            nid = node("decision", thread, title, thread)
            c.execute("INSERT INTO decision (node_id, status, summary) VALUES (%s, 'reconstructed', 's')",
                      (nid,))
            edge(nid, motivated, "motivated_by")
            edge(nid, implemented, "implemented_by")
            return nid

        app = node("file", "src/app.py", "src/app.py")
        c.execute("INSERT INTO file (node_id, path) VALUES (%s, 'src/app.py')", (app,))

        def touch(cm, change="modified"):
            eid = edge(cm, app, "modifies")
            c.execute("INSERT INTO file_change (edge_id, change) VALUES (%s, %s)", (eid, change))

        issue(90, key["S"], day(-50), "standing", bob)  # gives bob standing by the closer rule

        # A: proposed day 0, landed day 4; adds the file.
        i1 = issue(1, key["A"], day(0), "use a registry for plugins", alice)
        p2 = pr(2, key["A"], day(1), "add a plugin registry", alice, day(4))
        c1 = commit(SHA["1"], day(1), "add a plugin registry", alice, key["A"])
        edge(p2, c1, "implements")
        touch(c1, "added")
        self.a = decision(key["A"], "use a registry for plugins", i1, p2)

        # Two commits on the path that reach no Decision.
        touch(commit(SHA["2"], day(20), "tidy imports", alice))
        touch(commit(SHA["3"], day(22), "fix a typo", alice))

        # B: lands later and says it replaces #2: A is superseded by B.
        i5 = issue(5, key["B"], day(30), "load plugins from entry points", alice)
        p6 = pr(6, key["B"], day(30), "entry point plugins", alice, day(31), body="This replaces #2.")
        c6 = commit(SHA["6"], day(31), "entry point plugins", alice, key["B"])
        edge(p6, c6, "implements")
        touch(c6)
        self.b = decision(key["B"], "load plugins from entry points", i5, p6)

        # C: landed day 42, reverted on day 50. Since #156 the revert is an explicit `supersedes`
        # edge (commit_message_revert) to C's commit, so the reverting commit reaches C and is
        # not a gap row.
        i7 = issue(7, key["C"], day(40), "cache plugin lookups", alice)
        p8 = pr(8, key["C"], day(40), "cache lookups", alice, day(42))
        c8 = commit(SHA["8"], day(41), "cache lookups", alice, key["C"])
        edge(p8, c8, "implements")
        touch(c8)
        self.c = decision(key["C"], "cache plugin lookups", i7, p8)
        self.revert = commit(SHA["a"], day(50), 'Revert "cache lookups"', bob,
                             message=f'Revert "cache lookups"\n\nThis reverts commit {SHA["8"]}.')
        touch(self.revert)
        c.execute("INSERT INTO file_ingestion_pass (repo_node_id, started_at, finished_at, outcome) "
                  "VALUES (%s, %s, %s, 'ok')", (repo, day(60), day(60)))
        self.main = {SHA[k] for k in "12368a"}

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    def refresh(self) -> None:
        lifecycle.refresh(self.conn, self.repo, mainline=self.main)

    def collect(self, **kw):
        return timeline.collect(self.conn, repo_node_id=self.repo, max_depth=4, **kw)

    def doc(self, **kw):
        data = self.collect(**kw)
        doc = json.loads(contract.dumps(timeline.document(self.conn, data, request={"command": "timeline"})))
        self.assertEqual(validate(doc, SCHEMA), [])
        return doc

    def text(self, **kw) -> str:
        out = io.StringIO()
        timeline.render_text(self.collect(**kw), out=out)
        return out.getvalue()

    @staticmethod
    def rows(data):
        return [(e["at"].isoformat()[:10] if e["at"] else None, e["event"], e["decision_node_id"])
                for e in data["events"]]


class TimelineTest(TimelineFixture):
    # -- order, chains, labels ------------------------------------------------------------------

    def test_order_chains_and_labels_for_the_repository(self) -> None:
        self.refresh()
        data = self.collect()
        a, b, c = self.a, self.b, self.c
        self.assertEqual(self.rows(data), [
            ("2026-01-10", "proposed", a), ("2026-01-14", "implemented", a),
            ("2026-02-09", "proposed", b), ("2026-02-10", "implemented", b),
            ("2026-02-10", "superseded", a),
            ("2026-02-19", "proposed", c), ("2026-02-21", "implemented", c),
            ("2026-03-01", "reversed", c)])
        sup = next(e for e in data["events"] if e["event"] == "superseded")
        self.assertEqual([n["node_id"] for n in sup["superseded_by"]], [b])
        self.assertEqual((sup["rule"], sup["evidence"]["excerpt"], sup["evidence"]["ref"]),
                         ("superseding_phrase", "replaces #2", "pull request #6"))
        rev = next(e for e in data["events"] if e["event"] == "reversed")
        self.assertEqual((rev["rule"], rev["evidence"]["node_id"], rev["evidence"]["title"]),
                         ("revert_trailer", self.revert, 'Revert "cache lookups"'))
        self.assertEqual(rev["evidence"]["excerpt"], f"This reverts commit {SHA['8']}.")
        self.assertTrue(all(e["evidence_tier"] == "explicit" for e in data["events"]))
        self.assertEqual([[n["node_id"] for n in ch["decisions"]] for ch in data["chains"]], [[a, b]])
        self.assertEqual({x["decision"]["node_id"]: x["current"] for x in data["decisions"]},
                         {a: "superseded", b: "implemented", c: "reversed"})
        self.assertIn("commits_without_decision_not_placed", [g["code"] for g in data["gaps"]])
        self.assertIn("deprecated_not_checked", [g["code"] for g in data["gaps"]])

        text = self.text()
        self.assertIn("└ superseded by [2] load plugins from entry points", text)
        self.assertIn('what was said: "replaces #2"', text)
        self.assertIn(f'what was said: "This reverts commit {SHA["8"]}."', text)
        self.assertIn("Supersession chains", text)
        self.assertIn("[explicit · revert_trailer]", text)

    def test_until_shows_nothing_after_it_and_the_state_then(self) -> None:
        self.refresh()
        until = timeline.parse_bound("--until", "2026-02-05", end_of_day=True)
        data = self.collect(until=until)
        self.assertTrue(data["events"])
        self.assertTrue(all(e["at"] <= until for e in data["events"]))
        cur = {x["decision"]["node_id"]: x.get("current") for x in data["decisions"]}
        self.assertEqual(cur[self.a], "implemented")  # not yet superseded then
        self.assertEqual(data["chains"], [])
        self.assertIn("after_until", [g["code"] for g in data["gaps"]])
        for path_data in (self.collect(path="src/app.py", until=until),):
            self.assertTrue(all(e["at"] <= until for e in path_data["events"]))

    def test_since_hides_earlier_events_but_keeps_the_chain(self) -> None:
        self.refresh()
        since = timeline.parse_bound("--since", "2026-02-10", end_of_day=False)
        data = self.collect(since=since)
        self.assertTrue(all(e["at"] >= since for e in data["events"]))
        self.assertIn(("2026-02-10", "superseded", self.a), self.rows(data))
        self.assertIn("before_since", [g["code"] for g in data["gaps"]])
        with self.assertRaises(timeline.TimelineError):
            self.collect(since=since, until=since - timedelta(days=1))

    # -- per path --------------------------------------------------------------------------------

    def test_a_path_gets_file_events_and_gap_rows(self) -> None:
        self.refresh()
        data = self.collect(path="src/app.py")
        rows = [(d, e, dec) for d, e, dec in self.rows(data)]
        self.assertEqual(rows[:3], [("2026-01-10", "proposed", self.a), ("2026-01-11", "added", None),
                                    ("2026-01-14", "implemented", self.a)])
        gaps = [e for e in data["events"] if e["event"] == "commits_without_decision"]
        self.assertEqual([(g["count"], g["at"].isoformat()[:10], g["through"].isoformat()[:10])
                          for g in gaps], [(2, "2026-01-30", "2026-02-01")])
        added = next(e for e in data["events"] if e["event"] == "added")
        self.assertEqual((added["evidence_tier"], added["rule"], added["decision_node_ids"]),
                         ("explicit", "git_recorded_change", [self.a]))
        self.assertEqual({x["decision"]["node_id"]: x["attribution"] for x in data["decisions"]},
                         {self.a: "own_thread", self.b: "own_thread", self.c: "own_thread"})
        self.assertIn("branch_not_checked", [g["code"] for g in data["gaps"]])
        text = self.text(path="src/app.py")
        self.assertIn("2 commits, no recorded decision (2026-01-30 .. 2026-02-01)", text)
        self.assertIn("file added", text)

    def test_a_path_the_history_does_not_hold_is_refused(self) -> None:
        data = self.collect(path="src/nope.py")
        self.assertEqual((data["refusal"]["kind"], data["events"]), ("path_not_in_history", []))
        self.assertEqual(timeline.exit_code(data), 1)
        self.assertIn("No timeline", self.text(path="src/nope.py"))

    # -- gaps ------------------------------------------------------------------------------------

    def test_a_pass_that_has_not_run_is_said_not_filled(self) -> None:
        data = self.collect()
        self.assertEqual(data["events"], [])
        self.assertFalse(data["found"])
        self.assertTrue(all(not x["computed"] for x in data["decisions"]))
        self.assertIn("lifecycle_not_run", [g["code"] for g in data["gaps"]])
        self.assertIn("The lifecycle pass has not run for 3 Decisions", self.text())

    def test_reverts_not_checked_without_a_clone(self) -> None:
        lifecycle.refresh(self.conn, self.repo)  # no clone for o/timeline: reverts not checked
        data = self.collect()
        self.assertNotIn("reversed", [e["event"] for e in data["events"]])
        self.assertIn("reverts_not_checked", [g["code"] for g in data["gaps"]])

    def test_no_decisions_is_a_refusal(self) -> None:
        empty = self.conn.execute("INSERT INTO node (node_type, external_id, title) VALUES "
                                  "('repository', 'o/empty', 'o/empty') RETURNING id").fetchone()["id"]
        data = timeline.collect(self.conn, repo_node_id=empty)
        self.assertEqual(data["refusal"]["kind"], "no_decisions")
        self.assertEqual(timeline.exit_code(data), 0)

    # -- formats ---------------------------------------------------------------------------------

    def test_every_document_validates(self) -> None:
        self.refresh()
        for kw in ({}, {"path": "src/app.py"}, {"path": "src"}, {"path": "src/nope.py"},
                   {"until": timeline.parse_bound("--until", "2026-02-01", end_of_day=True)}):
            with self.subTest(**{k: str(v) for k, v in kw.items()}):
                doc = self.doc(**kw)
                self.assertEqual(doc["kind"], "timeline")
        doc = json.loads(contract.dumps(timeline.document(
            self.conn, self.collect(), quotes="maintainers")))
        self.assertEqual(validate(doc, SCHEMA), [])

    def test_md_and_html(self) -> None:
        self.refresh()
        data = self.collect(path="src/app.py")
        md = timeline.render_md(data)
        self.assertIn("superseded by [2] load plugins from entry points", md)
        self.assertIn("[pull request #6](https://github.com/o/timeline/pull_request/6)", md)
        page = timeline.render_html(data, "o/timeline")
        self.assertTrue(page.startswith("<!DOCTYPE html>"))
        self.assertNotIn("<script", page)
        self.assertNotIn("src=", page)  # self-contained: nothing fetched
        self.assertIn('<ol class="tl">', page)
        self.assertIn('href="https://github.com/o/timeline/pull_request/6"', page)

    def test_the_report_draws_the_same_collect(self) -> None:
        from decision_graph import report

        self.refresh()
        got = report.collect(self.conn, self.repo)["timeline"]
        self.assertEqual(self.rows(got), self.rows(self.collect()))
        page = report.render_html(report.collect(self.conn, self.repo), "o/timeline")
        self.assertIn("<h2>Timeline</h2>", page)

    def test_goldens(self) -> None:
        from tests.test_path_query import canonical

        self.refresh()
        regen = os.environ.get("DG_REGEN_GOLDEN") == "1"
        GOLDEN.mkdir(parents=True, exist_ok=True)
        cases = {
            "repository.json": contract.dumps(canonical(self.doc())),
            "repository.txt": self.text(),
            "path.txt": self.text(path="src/app.py"),
            "path.md": timeline.render_md(self.collect(path="src/app.py")),
        }
        for name, text in cases.items():
            with self.subTest(golden=name):
                text = re.sub(r"thread:\d+:", "thread:R:", text).rstrip("\n") + "\n"
                path = GOLDEN / name
                if regen:
                    path.write_text(text, encoding="utf-8", newline="\n")
                self.assertTrue(path.exists(), f"{name} missing; run with DG_REGEN_GOLDEN=1")
                self.assertEqual(path.read_text(encoding="utf-8"), text)


if __name__ == "__main__":
    unittest.main()
