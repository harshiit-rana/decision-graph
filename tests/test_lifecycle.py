"""A landed Decision's lifecycle (#205, ADR 0003): append-only state events from explicit signals.

Standalone: the revert-trailer and superseding-phrase parsers (hidden and fenced forms ignored), the
current-state rule, the fixed sentences. Database-gated: one fixture per state and per rule, a
refused event (no actor), `--as-of`, re-running (idempotent, retracts, never deletes), the
append-only trigger, and the Why answer's first line.
"""

from __future__ import annotations

import io
import json
import os
import re
import unittest
from datetime import datetime, timedelta, timezone

from decision_graph import lifecycle

DSN = os.environ.get("DATABASE_URL")
UTC = timezone.utc
T0 = datetime(2026, 1, 10, tzinfo=UTC)
SHA = {k: k * 40 for k in "abcdef0123"}


class ParserTest(unittest.TestCase):
    def test_revert_trailer(self) -> None:
        msg = f'Revert "x"\n\nThis reverts commit {SHA["a"]}.\n'
        self.assertEqual(lifecycle.revert_targets(msg),
                         [(SHA["a"], f"This reverts commit {SHA['a']}.")])

    def test_hidden_fenced_and_abbreviated_forms_are_ignored(self) -> None:
        for msg in (f"<!-- This reverts commit {SHA['a']}. -->",
                    f"```\nThis reverts commit {SHA['a']}.\n```",
                    f"~~~text\nThis reverts commit {SHA['a']}.\n~~~",
                    f"`This reverts commit {SHA['a']}.`",
                    "This reverts commit abcdef1.",
                    None, ""):
            self.assertEqual(lifecycle.revert_targets(msg), [], msg)

    def test_superseding_phrases(self) -> None:
        self.assertEqual(lifecycle.superseding_phrases("This replaces #12 and Supersedes #3."),
                         [(12, "replaces #12"), (3, "Supersedes #3")])
        for body in ("<!-- replaces #12 -->", "```\nreplaces #12\n```", "`supersedes #3`",
                     "replaces the old one (#12)", "superseded #4"):
            self.assertEqual(lifecycle.superseding_phrases(body), [], body)


def ev(state, day, rule="r"):
    return {"state": state, "at": (T0 + timedelta(days=day)).isoformat(), "rule": rule}


class CurrentStateTest(unittest.TestCase):
    def test_latest_event(self) -> None:
        events = [ev("proposed", 0), ev("implemented", 2), ev("reversed", 5)]
        self.assertEqual(lifecycle.current_of(events)["state"], "reversed")

    def test_an_approval_after_the_merge_does_not_make_it_accepted_again(self) -> None:
        events = [ev("proposed", 0), ev("implemented", 2), ev("accepted", 3)]
        self.assertEqual(lifecycle.current_of(events)["state"], "implemented")
        self.assertEqual(lifecycle.current_of([ev("proposed", 0), ev("accepted", 1)])["state"],
                         "accepted")
        self.assertIsNone(lifecycle.current_of([]))

    def test_every_state_has_a_not_evidenced_sentence_and_every_rule_a_meaning(self) -> None:
        self.assertEqual(set(lifecycle.NOT_EVIDENCED), set(lifecycle.STATES))
        self.assertTrue(all(lifecycle.RULES.values()))

    def test_lines_are_fixed_text(self) -> None:
        doc = {"computed": True, "as_of": None, "caveat": lifecycle.CAVEAT,
               "current": None, "events": [], "not_evidenced": [
                   {"state": s, "detail": lifecycle.NOT_EVIDENCED[s]} for s in lifecycle.STATES]}
        self.assertEqual(lifecycle.current_line(doc), "state: no state evidenced")
        self.assertIn("Accepted     not evidenced", lifecycle.text_lines(doc))
        self.assertEqual(lifecycle.current_line({"computed": False, "reason": "not_run", "detail": "x"}),
                         "state not computed: x")
        self.assertIsNone(lifecycle.current_line(None))


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class GraphTest(unittest.TestCase):
    def setUp(self) -> None:
        from decision_graph import db

        self.conn = db.connect(DSN)
        c = self.conn
        if c.execute("SELECT to_regclass('public.decision_state_event') IS NULL AS m").fetchone()["m"]:
            self.skipTest("migration 0026 not applied")
        c.execute("SET CONSTRAINTS ALL DEFERRED")
        self.repo = c.execute("INSERT INTO node (node_type, external_id, title) VALUES "
                              "('repository', 'o/life', 'o/life') RETURNING id").fetchone()["id"]

        from decision_graph import threads

        keys = {"k1": threads.pr_key(self.repo, 2), "k2": threads.pr_key(self.repo, 6),
                "k3": threads.issue_key(self.repo, 7), "k8": threads.pr_key(self.repo, 8),
                "k9": threads.issue_key(self.repo, 9), "k10": threads.pr_key(self.repo, 10)}

        def node(t, ext, thread=None, at=None, raw=None, repo=self.repo):
            return c.execute(
                "INSERT INTO node (node_type, external_id, repo_node_id, title, thread_key, "
                "source_created_at, raw, url) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (t, keys.get(ext, ext), repo, f"{t} {ext}", keys.get(thread, thread), at, json.dumps(raw) if raw else None,
                 f"https://github.com/o/life/{t}/{ext}")).fetchone()["id"]

        def edge(s, d, t, at=T0, extractor="t", source_ref=None, tag="explicit"):
            return c.execute(
                "INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, extractor, "
                "source_ref, valid_from, observed_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "RETURNING id", (s, d, t, tag, tag, extractor, source_ref, at, at)).fetchone()["id"]

        def person(login):
            return node("person", login, repo=None)

        def issue(num, thread, at, author=None, assoc="NONE", body=None):
            nid = node("issue", str(num), thread, at, {"author_association": assoc})
            c.execute("INSERT INTO issue (node_id, number, state, body) VALUES (%s, %s, 'closed', %s)",
                      (nid, num, body))
            if author:
                edge(author, nid, "created", at)
            return nid

        def pr(num, thread, at, author, merged=None, closed_by=None, body=None, assoc="NONE"):
            nid = node("pull_request", str(num), thread, at, {"author_association": assoc})
            c.execute("INSERT INTO pull_request (node_id, number, state, merged_at, closed_by, body) "
                      "VALUES (%s, %s, 'closed', %s, %s, %s)", (nid, num, merged, closed_by, body))
            edge(author, nid, "created", at)
            return nid

        def commit(sha, at, author, message="m"):
            nid = node("commit", sha)
            c.execute("INSERT INTO commit (node_id, sha, message, committed_at) VALUES (%s, %s, %s, %s)",
                      (nid, sha, message, at))
            if author:
                edge(author, nid, "created", at)
            return nid

        def decision(thread, motivated, implemented):
            nid = node("decision", thread, thread)
            c.execute("INSERT INTO decision (node_id, status, summary) VALUES (%s, 'reconstructed', 's')",
                      (nid,))
            if motivated:
                edge(nid, motivated, "motivated_by")
            edge(nid, implemented, "implemented_by")
            return nid

        day = lambda n: T0 + timedelta(days=n)  # noqa: E731
        alice, bob, carol = person("alice"), person("bob"), person("carol")
        issue(9, "k9", day(-50), bob, "MEMBER")  # gives bob standing by the closer rule

        # D1: proposed, accepted, implemented, reversed, re-implemented, superseded.
        self.i1 = issue(1, "k1", day(0), alice, "MEMBER")
        self.p2 = pr(2, "k1", day(1), carol, merged=day(4), closed_by="bob")
        edge(carol, self.p2, "reviewed", day(2), "pr_review", "review:11:APPROVED")  # no standing
        self.approval = edge(bob, self.p2, "reviewed", day(3), "pr_review", "review:12:APPROVED")
        c1 = commit(SHA["1"], day(1), carol)
        edge(self.p2, c1, "implements")
        self.d1 = decision("k1", self.i1, self.p2)
        self.r1 = commit(SHA["a"], day(10), alice, f'Revert "x"\n\nThis reverts commit {SHA["1"]}.')
        self.r2 = commit(SHA["b"], day(20), bob, f'Reapply\n\nThis reverts commit {SHA["a"]}.')
        commit(SHA["c"], day(11), alice, f"```\nThis reverts commit {SHA['1']}.\n```")  # fenced
        commit(SHA["d"], day(12), alice, f"This reverts commit {SHA['1']}.")  # never landed

        # D2: lands later and says it replaces #2; no approving review (Accepted: not evidenced).
        i5 = issue(5, "k2", day(30), alice, "MEMBER")
        self.p6 = pr(6, "k2", day(30), alice, merged=day(31), closed_by="bob",
                     body="This replaces #2.\n\n<!-- supersedes #1 -->")
        self.d2 = decision("k2", i5, self.p6)

        # D3: an explicit supersedes edge; implemented by a commit directly; its only thread
        # issue has no recorded author, so Proposed is refused rather than guessed.
        i7 = issue(7, "k3", day(40))
        c3 = commit(SHA["3"], day(41), alice)
        self.d3 = decision("k3", i7, c3)
        p8 = pr(8, "k8", day(42), alice)
        edge(p8, i7, "supersedes", day(43))
        p10 = pr(10, "k10", day(44), alice)
        edge(p10, i7, "supersedes", day(44), extractor=lifecycle.REVERT_EXTRACTOR)  # Reversed's, not this
        self.p8 = p8
        self.day = day
        self.main = {SHA[k] for k in "1ab3c"}

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    def refresh(self, **kw):
        return lifecycle.refresh(self.conn, self.repo, mainline=self.main, **kw)

    def docs(self, **kw):
        return lifecycle.for_decisions(self.conn, [self.d1, self.d2, self.d3], **kw)

    def states(self, doc):
        return [(e["state"], e["rule"], e["at"][:10]) for e in doc["events"]]

    def test_one_fixture_per_state_and_rule(self) -> None:
        self.refresh()
        d1, d2, d3 = (self.docs()[d] for d in (self.d1, self.d2, self.d3))
        self.assertEqual(self.states(d1), [
            ("proposed", "first_opened_in_thread", "2026-01-10"),
            ("accepted", "approving_review_with_standing", "2026-01-13"),
            ("implemented", "landing_merge", "2026-01-14"),
            ("reversed", "revert_trailer", "2026-01-20"),
            ("implemented", "revert_of_revert", "2026-01-30"),
            ("superseded", "superseding_phrase", "2026-02-10"),
        ])
        by = {e["rule"]: e for e in d1["events"]}
        self.assertEqual((by["first_opened_in_thread"]["login"],
                          by["first_opened_in_thread"]["standing"]), ("alice", "MEMBER"))
        self.assertEqual((by["approving_review_with_standing"]["login"],
                          by["approving_review_with_standing"]["standing"]), ("bob", "member_or_above"))
        self.assertEqual(by["landing_merge"]["login"], "bob")
        self.assertEqual(by["revert_trailer"]["evidence"]["excerpt"], f"This reverts commit {SHA['1']}.")
        self.assertEqual(by["superseding_phrase"]["evidence"]["excerpt"], "replaces #2")
        self.assertEqual(by["superseding_phrase"]["evidence"]["node_id"], self.p6)
        self.assertEqual(d1["current"]["state"], "superseded")
        self.assertEqual([m["state"] for m in d1["not_evidenced"]], ["deprecated"])

        self.assertEqual(self.states(d2), [("proposed", "first_opened_in_thread", "2026-02-09"),
                                           ("implemented", "landing_merge", "2026-02-10")])
        self.assertIn("accepted", [m["state"] for m in d2["not_evidenced"]])
        self.assertIn("Accepted     not evidenced", lifecycle.text_lines(d2))

        self.assertEqual(self.states(d3), [("implemented", "landing_commit", "2026-02-20"),
                                           ("superseded", "explicit_supersedes_edge", "2026-02-22")])
        self.assertEqual(d3["events"][1]["evidence"]["node_id"], self.p8)
        self.assertIn("proposed", [m["state"] for m in d3["not_evidenced"]])  # refused: no author

    def test_as_of(self) -> None:
        self.refresh()
        cur = lambda t: self.docs(as_of=self.day(t))[self.d1]["current"]  # noqa: E731
        self.assertIsNone(cur(-1))
        self.assertEqual(cur(3.5)["state"], "accepted")
        self.assertEqual(cur(15)["state"], "reversed")
        self.assertEqual(cur(25)["state"], "implemented")
        self.assertEqual(cur(35)["state"], "superseded")
        self.assertEqual(lifecycle.current_line(self.docs(as_of=self.day(15))[self.d1]),
                         "state as of 2026-01-25: Reversed since 2026-01-20 [revert_trailer]")

    def test_without_a_clone_reverts_are_not_checked_and_say_so(self) -> None:
        from unittest import mock

        from decision_graph import drift

        with mock.patch.object(drift, "mainline", return_value=(None, {"detail": "no clone here"})):
            lifecycle.refresh(self.conn, self.repo)
        d1 = self.docs()[self.d1]
        self.assertNotIn("reversed", [e["state"] for e in d1["events"]])
        missing = {m["state"]: m["detail"] for m in d1["not_evidenced"]}
        self.assertTrue(missing["reversed"].startswith("Not checked"))
        self.assertIn("no clone here", missing["reversed"])

    def test_not_run_is_not_no_events(self) -> None:
        doc = self.docs()[self.d1]
        self.assertEqual((doc["computed"], doc["reason"]), (False, "not_run"))

    def test_rerun_is_idempotent_and_retracts_without_deleting(self) -> None:
        first = self.refresh()
        self.assertEqual(first["retracted"], 0)
        again = self.refresh()
        self.assertEqual((again["added"], again["retracted"]), (0, 0))
        before = self.conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]
        self.conn.execute("UPDATE edge SET retracted_at = now() + interval '1 second', "
                          "retraction_reason = 'test' WHERE id = %s", (self.approval,))
        third = lifecycle.refresh(self.conn, self.repo, mainline=self.main)
        self.assertEqual(third["retracted"], 1)
        rows = self.conn.execute(
            "SELECT state, retracted_at IS NOT NULL AS gone, retraction_reason FROM decision_state_event "
            "WHERE decision_node_id = %s AND state = 'accepted'", (self.d1,)).fetchall()
        self.assertEqual([(r["state"], r["gone"]) for r in rows], [("accepted", True)])
        self.assertIn("no longer supports", rows[0]["retraction_reason"])
        self.assertNotIn("accepted", [e["state"] for e in self.docs()[self.d1]["events"]])
        held = self.docs(as_recorded=before)[self.d1]
        self.assertIn("accepted", [e["state"] for e in held["events"]])

    def test_append_only(self) -> None:
        import psycopg

        self.refresh()
        row = self.conn.execute("SELECT id FROM decision_state_event WHERE decision_node_id = %s "
                                "LIMIT 1", (self.d1,)).fetchone()
        self.conn.execute("SAVEPOINT s")
        with self.assertRaises(psycopg.Error):
            self.conn.execute("UPDATE decision_state_event SET at = at - interval '1 day' WHERE id = %s",
                              (row["id"],))
        self.conn.execute("ROLLBACK TO SAVEPOINT s")
        with self.assertRaises(psycopg.Error):
            self.conn.execute("INSERT INTO decision_state_event (decision_node_id, state, at, actor_login, "
                              "rule, evidence_node_id) VALUES (%s, 'accepted', now(), '', 'x', %s)",
                              (self.d1, self.i1))
        self.conn.execute("ROLLBACK TO SAVEPOINT s")

    def test_why_answer_states_the_current_state_first_and_stays_walkable(self) -> None:
        from decision_graph import query, reasoning
        from decision_graph.reasoning import Mode

        self.refresh()
        answer = reasoning.reason(self.conn, self.i1, Mode.WHY)
        self.assertTrue(answer.found)  # superseded and reversed, still walkable
        out = io.StringIO()
        query.render_answer(answer, lifecycle=query._lifecycle_of(self.conn, answer), out=out)
        first = re.sub(r"\x1b\[[0-9;]*m", "", out.getvalue()).splitlines()[0]
        self.assertIn("state: Superseded since 2026-02-10 [superseding_phrase]", first)
        self.assertIn("Lifecycle", out.getvalue())
        self.assertIn("Deprecated   not evidenced", re.sub(r"\x1b\[[0-9;]*m", "", out.getvalue()))

        old = io.StringIO()
        query.render_answer(answer, lifecycle=query._lifecycle_of(self.conn, answer, as_of=self.day(15)),
                            out=old)
        self.assertIn("Reversed since 2026-01-20", re.sub(r"\x1b\[[0-9;]*m", "", old.getvalue()).splitlines()[0])

    def test_json_lifecycle_and_as_of(self) -> None:
        from decision_graph import query, retrieval

        self.refresh()
        cands = [c for c in retrieval.find_candidates(self.conn, "#1", repo_node_id=self.repo, limit=1)]
        doc = query.answer_document(self.conn, query="#1", mode="why", candidates=cands,
                                    as_of=self.day(15), max_depth=6)
        decisions = {d["node_id"]: d for d in doc["results"][0]["decisions"]}
        life = decisions[self.d1]["lifecycle"]
        self.assertEqual(life["current"]["state"], "reversed")
        self.assertTrue(life["as_of"].startswith("2026-01-25"))
        trailer = next(e for e in life["events"] if e["rule"] == "revert_trailer")
        # Repository text, labelled like any other: a commit has no association, so untrusted.
        self.assertEqual((trailer["evidence"]["untrusted"], trailer["evidence"]["author_association"]),
                         (True, None))

    def test_adr_export_and_report(self) -> None:
        from decision_graph import adr_export, report

        self.refresh()
        text = adr_export.render_madr(adr_export.read_facts(self.conn, self.d1), exported_on="2026-12-25")
        self.assertIn("\nstatus: superseded\n", text)
        self.assertIn("* Lifecycle. Explicit signals only", text)
        self.assertIn("Reversed, 2026-01-20", text)
        self.assertIn("  * Deprecated: not evidenced. Not checked", text)
        self.assertNotIn("Whether it was later deprecated or superseded", text)
        d2 = adr_export.render_madr(adr_export.read_facts(self.conn, self.d2), exported_on="2026-12-25")
        self.assertIn("\nstatus: accepted\n", d2)  # MADR's word for a landed Decision, not the state
        self.assertIn("  * Accepted: not evidenced.", d2)

        data = report.collect(self.conn, self.repo)
        html = report.render_html(data, "o/life")
        self.assertIn("<h2>Decision states</h2>", html)
        self.assertIn("state: Superseded since 2026-02-10 [superseding_phrase]", html)
        self.assertIn("<b>1</b><span>implemented</span></div><div class=\"stat\"><b>2</b><span>superseded</span>", html)

    def test_no_sentence_claims_more_than_the_state(self) -> None:
        self.refresh()
        said = " ".join(" ".join(lifecycle.text_lines(d)) + " " + str(lifecycle.current_line(d))
                        for d in self.docs().values())
        said += " ".join(lifecycle.NOT_EVIDENCED.values()) + lifecycle.CAVEAT
        self.assertIsNone(re.search(r"outdated|obsolete|wrong|abandoned|no longer appl|still appl|"
                                    r"invalid|out of date|because", said, re.I), said)


if __name__ == "__main__":
    unittest.main()
