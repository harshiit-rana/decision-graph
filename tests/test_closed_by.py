"""Who closed it (#155): the closer from the stored payload, and their standing by a fixed rule.

Standalone: the payload reader and the wording. Database-gated: the standing rule, the backfill
in migration 0023, and the closure the refusal and prior-attempt renderers read.
"""

from __future__ import annotations

import io
import os
import re
import unittest
from datetime import datetime, timezone
from pathlib import Path

from decision_graph import render, trace
from decision_graph.extractors import closed_by_login
from tests.test_refusal_closure import refusal

DSN = os.environ.get("DATABASE_URL")
ROOT = Path(__file__).resolve().parents[1]


def rendered(closer, kind="not_planned", last_word=None) -> str:
    c = trace.Closure(ref="issue #6143", kind=kind, closed_at=datetime(2026, 8, 28, tzinfo=timezone.utc),
                      last_word=last_word, closer=closer)
    out = io.StringIO()
    render.render(refusal(), out=out, closure=c)
    return out.getvalue()


class PayloadTest(unittest.TestCase):
    def test_only_a_closed_artifact_has_a_closer(self) -> None:
        self.assertEqual(closed_by_login({"state": "closed", "closed_by": {"login": "davidism"}}), "davidism")
        self.assertIsNone(closed_by_login({"state": "open", "closed_by": {"login": "davidism"}}))
        self.assertIsNone(closed_by_login({"state": "closed", "closed_by": None}))
        self.assertIsNone(closed_by_login({"state": "closed", "closed_by": "davidism"}))
        self.assertIsNone(closed_by_login({"state": "closed", "closed_by": {"login": ""}}))


class WordingTest(unittest.TestCase):
    def test_a_member_is_named_with_the_rule_and_no_reason(self) -> None:
        text = rendered(trace.Closer("davidism", trace.MEMBER_OR_ABOVE))
        self.assertIn("It was closed by davidism, who speaks for the project here", text)
        self.assertIn("OWNER, MEMBER or COLLABORATOR", text)
        # Still declines to state why (#109's line): who closed it is not why.
        self.assertIn("not why", text)
        self.assertNotIn("because", text)

    def test_unknown_is_not_none(self) -> None:
        text = rendered(trace.Closer("someone", trace.UNKNOWN))
        self.assertIn("Their standing is unknown", text)
        self.assertIn("which is not the same as none", text)

    def test_no_closer_changes_nothing(self) -> None:
        self.assertNotIn("closed by", rendered(None))

    def test_a_hostile_login_is_made_safe(self) -> None:
        text = rendered(trace.Closer("x\x1b[31mred", trace.UNKNOWN))
        self.assertNotIn("\x1b", text)


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class StandingTest(unittest.TestCase):
    def setUp(self) -> None:
        from decision_graph import db

        self.conn = db.connect(DSN)
        self.conn.execute("SET CONSTRAINTS ALL DEFERRED")
        self.repo = self.node("repository", f"o/closedby-{id(self)}", repo=None)
        self.other = self.node("repository", f"o/elsewhere-{id(self)}", repo=None)

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    def node(self, t, ext, *, repo="self", raw=None) -> int:
        import json

        return self.conn.execute(
            "INSERT INTO node (node_type, external_id, repo_node_id, title, raw) VALUES (%s, %s, %s, %s, %s) "
            "RETURNING id", (t, ext, self.repo if repo == "self" else repo, ext,
                             None if raw is None else json.dumps(raw))).fetchone()["id"]

    def person(self, login) -> int:
        pid = self.conn.execute("SELECT id FROM node WHERE node_type = 'person' AND external_id = %s",
                                (login,)).fetchone()
        return pid["id"] if pid else self.node("person", login, repo=None)

    _n = 0

    def wrote(self, login, *, association, repo="self", comment=False) -> None:
        StandingTest._n += 1
        n = StandingTest._n
        if comment:
            parent = self.node("issue", f"p{n}", repo=repo)
            a = self.node("comment", f"c{n}", repo=repo)
            self.conn.execute("INSERT INTO comment (node_id, parent_node_id, body, author_association) "
                              "VALUES (%s, %s, 'x', %s)", (a, parent, association))
        else:
            a = self.node("issue", f"i{n}", repo=repo, raw={"author_association": association})
        self.conn.execute("INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, "
                          "extractor, valid_from) VALUES (%s, %s, 'created', 'explicit', 'explicit', 't', now())",
                          (self.person(login), a))

    def standing(self, login) -> str:
        return trace.closer_standing(self.conn, login, self.repo)

    def test_the_rule(self) -> None:
        self.wrote("maint", association="MEMBER")
        self.wrote("commenter", association="COLLABORATOR", comment=True)
        self.wrote("contrib", association="CONTRIBUTOR")      # #109: not standing
        self.wrote("elsewhere", association="OWNER", repo=self.other)  # another repository's
        self.assertEqual(self.standing("maint"), trace.MEMBER_OR_ABOVE)
        self.assertEqual(self.standing("commenter"), trace.MEMBER_OR_ABOVE)
        self.assertEqual(self.standing("contrib"), trace.UNKNOWN)
        self.assertEqual(self.standing("elsewhere"), trace.UNKNOWN)
        self.assertEqual(self.standing("never-seen"), trace.UNKNOWN)

    def test_the_closure_carries_the_closer(self) -> None:
        self.wrote("maint", association="OWNER")
        issue = self.node("issue", "6143")
        self.conn.execute("INSERT INTO issue (node_id, number, state, state_reason, closed_at, closed_by) "
                          "VALUES (%s, 6143, 'closed', 'not_planned', now(), 'maint')", (issue,))
        c = trace.closure_fact(self.conn, issue)
        self.assertEqual(c.closer, trace.Closer("maint", trace.MEMBER_OR_ABOVE))
        from decision_graph import contract

        self.assertEqual(contract.closure_doc(c)["closed_by"],
                         {"login": "maint", "standing": "member_or_above", "rule": trace.CLOSER_RULE})

    def test_the_backfill_reads_the_stored_payload_only(self) -> None:
        closed = self.node("issue", "1", raw={"closed_by": {"login": "maint"}})
        nulled = self.node("issue", "2", raw={"closed_by": None})
        still_open = self.node("issue", "3", raw={"closed_by": {"login": "stale"}})
        pr = self.node("pull_request", "4", raw={"closed_by": {"login": "maint"}})
        for nid, n, closed_at in ((closed, 1, "now()"), (nulled, 2, "now()"), (still_open, 3, "NULL")):
            self.conn.execute(f"INSERT INTO issue (node_id, number, state, closed_at) VALUES (%s, %s, 'x', {closed_at})",
                              (nid, n))
        self.conn.execute("INSERT INTO pull_request (node_id, number, state, closed_at) VALUES (%s, 4, 'closed', now())",
                          (pr,))
        sql = (ROOT / "db" / "migrations" / "0023_closed_by.sql").read_text(encoding="utf-8")
        for stmt in re.findall(r"^UPDATE .*?;", sql, flags=re.S | re.M):
            self.conn.execute(stmt)
        got = {r["node_id"]: r["closed_by"] for r in self.conn.execute(
            "SELECT node_id, closed_by FROM issue WHERE node_id = ANY(%s) UNION ALL "
            "SELECT node_id, closed_by FROM pull_request WHERE node_id = %s",
            ([closed, nulled, still_open], pr)).fetchall()}
        self.assertEqual(got, {closed: "maint", nulled: None, still_open: None, pr: "maint"})


if __name__ == "__main__":
    unittest.main()
