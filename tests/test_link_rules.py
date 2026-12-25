"""Deterministic relationship candidates (#196): rules, bounds, evidence, quarantine only.

Standalone: the tokenisers, path resolution, the per-node cap and the explicit-path exclusion.
Database-gated: a seeded repository with a prose-only link (an issue about authentication after a
refresh, a pull request about session state, both touching sessions.py) that `shared_files`
proposes and control pairs it does not; evidence quotes are verbatim; a second run writes nothing;
two runs compute identical candidates; no edge is ever written.
"""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone

from decision_graph import link_rules
from decision_graph.link_rules import Artifact, Candidate, Params, PathIndex, Reach, RuleFigures, Text

DSN = os.environ.get("DATABASE_URL")
UTC = timezone.utc
T0 = datetime(2026, 3, 1, tzinfo=UTC)


def art(aid, *texts, type_="issue"):
    a = Artifact(aid, type_, str(aid), T0)
    for i, t in enumerate(texts):
        a.texts.append(Text(aid, aid if i < 2 else 1000 + i, "title" if i == 0 else "body", t))
    return a


class TokeniseTest(unittest.TestCase):
    def test_terms_fold_case_skip_shas_and_template_comments(self) -> None:
        a = art(1, "Fix Blueprint", "see deadbeef1234 and <!-- please describe hiddenword --> blueprint x1")
        got = link_rules.terms(a)
        self.assertIn("blueprint", got)
        self.assertEqual(got["blueprint"]["text"], "Blueprint")   # first occurrence, verbatim
        self.assertNotIn("deadbeef1234", got)
        self.assertNotIn("hiddenword", got)
        self.assertNotIn("x1", got)  # under three characters

    def test_signatures(self) -> None:
        body = ('Traceback (most recent call last):\n'
                '  File "/usr/lib/site-packages/flask/app.py", line 12, in wsgi_app\n'
                "KeyError: 'session token missing from the store'\n"
                "it's a problem, isn't it, that doesn't go away\n"
                'and "a double quoted message that is long" too')
        sig = link_rules.signatures(art(1, "t", body), 20)
        self.assertIn("exception:KeyError", sig)
        self.assertIn("frame:flask/app.py:wsgi_app", sig)
        self.assertIn("message:'session token missing from the store'", sig)
        self.assertIn("message:session token missing from the store", sig)
        self.assertIn("message:a double quoted message that is long", sig)
        # Apostrophes in prose never open a quote.
        self.assertFalse(any("isn" in k or "doesn" in k for k in sig), sorted(sig))
        for s in sig.values():
            self.assertEqual(body[s["start"]:s["end"]], s["text"])

    def test_short_quotes_are_not_messages(self) -> None:
        sig = link_rules.signatures(art(1, "t", 'use "short one" here'), 20)
        self.assertEqual(sig, {})


class PathIndexTest(unittest.TestCase):
    def setUp(self) -> None:
        self.ix = PathIndex(["src/flask/sessions.py", "src/flask/app.py", "examples/app.py",
                             "src/flask/json/__init__.py", "CHANGES.rst"])

    def test_resolution(self) -> None:
        r = self.ix.resolve
        self.assertEqual(r("src/flask/sessions.py"), ["src/flask/sessions.py"])
        self.assertEqual(r("flask/sessions.py"), ["src/flask/sessions.py"])
        self.assertEqual(r("sessions.py"), ["src/flask/sessions.py"])
        self.assertEqual(r("github.com/pallets/flask/blob/main/src/flask/sessions.py"), ["src/flask/sessions.py"])
        self.assertEqual(r("flask.sessions"), ["src/flask/sessions.py"])
        self.assertEqual(r("flask.json"), ["src/flask/json/__init__.py"])
        self.assertEqual(r("app.py"), [])          # two files share the basename: ambiguous, nothing
        self.assertEqual(r("e.g"), [])
        self.assertEqual(r("request.args"), [])

    def test_mentions_strip_sentence_punctuation(self) -> None:
        a = art(1, "t", "It breaks in sessions.py. Also https://github.com/pallets/flask/blob/main/CHANGES.rst#L3")
        got = self.ix.mentions(a)
        self.assertEqual(sorted(got), ["CHANGES.rst", "src/flask/sessions.py"])
        self.assertEqual(got["src/flask/sessions.py"][0]["text"], "sessions.py")


class BoundTest(unittest.TestCase):
    def cand(self, a, b, score):
        return Candidate("rare_terms", a, b, score, 1.0, {}, [])

    def test_joined_pairs_are_skipped_and_the_cap_keeps_the_best(self) -> None:
        reach = Reach({1: {9}, 9: {1, 2}, 2: {9}}, depth=3)
        cands = [self.cand(1, 2, 9.0)] + [self.cand(1, n, float(n)) for n in range(3, 10)]
        fig = RuleFigures("rare_terms")
        kept = link_rules.bound(cands, reach, cap=2, fig=fig)
        self.assertEqual(fig.fired, 8)
        self.assertEqual(fig.connected, 2)  # (1,2) via 9, and (1,9) itself
        self.assertEqual([c.pair for c in kept], [(1, 7), (1, 8)])
        self.assertEqual(fig.cut, 4)

    def test_depth_limits_the_exclusion(self) -> None:
        chain = {1: {2}, 2: {1, 3}, 3: {2, 4}, 4: {3, 5}, 5: {4}}
        self.assertTrue(Reach(chain, 3).connected(1, 4))
        self.assertFalse(Reach(chain, 3).connected(1, 5))

    def test_version_names_the_parameters(self) -> None:
        self.assertEqual(Params().version("rare_terms"), "1 k=3 p=0.02 depth=3 cap=5")
        self.assertEqual(Params(window_days=30).version("shared_files"), "1 window=30d depth=3 cap=5")


class CommandTest(unittest.TestCase):
    def test_unknown_and_unbuilt_rules_are_refused(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = link_rules.main(["propose", "--generator", "rules", "--rules", "identifier_mention"])
        self.assertEqual(code, 2)
        self.assertIn("not built", err.getvalue())

    def test_same_author_window_never_runs_alone(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = link_rules.main(["propose", "--generator", "rules", "--rules", "same_author_window"])
        self.assertEqual(code, 2)
        self.assertIn("never fires alone", err.getvalue())

    def test_cli_forwards_to_the_module(self) -> None:
        from decision_graph import cli

        args, extra = cli.build_parser().parse_known_args(["links", "propose", "--generator", "rules"])
        self.assertEqual((args.command, args.action, args.passthrough), ("links", "propose", True))

    def test_the_module_never_names_the_edge_table_for_writing(self) -> None:
        src = (link_rules.__file__ and open(link_rules.__file__, encoding="utf-8").read())
        self.assertNotRegex(src, r"(?i)INSERT\s+INTO\s+edge|UPDATE\s+edge|DELETE\s+FROM\s+edge")
        self.assertNotRegex(src, r"(?i)proposed[_ ]?edge")


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class GraphTest(unittest.TestCase):
    def setUp(self) -> None:
        from decision_graph import db

        self.conn = db.connect(DSN)
        if self.conn.execute("SELECT to_regclass('public.proposed_edge') AS t").fetchone()["t"] is None:
            self.conn.close()
            self.skipTest("migration 0025 not applied")
        self.conn.execute("SET CONSTRAINTS ALL DEFERRED")
        c = self.conn
        self.repo = c.execute("INSERT INTO node (node_type, external_id, title) VALUES "
                              "('repository', 'o/links196', 'o/links196') RETURNING id").fetchone()["id"]

        def node(t, ext, title=None, at=None):
            return c.execute("INSERT INTO node (node_type, external_id, repo_node_id, title, source_created_at) "
                             "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                             (t, ext, self.repo, title, at)).fetchone()["id"]

        def edge(s, d, t, extractor="t"):
            c.execute("INSERT INTO edge (src_node_id, dst_node_id, edge_type, tag, evidence_tier, extractor, "
                      "valid_from, observed_at) VALUES (%s, %s, %s, 'explicit', 'explicit', %s, %s, %s)",
                      (s, d, t, extractor, T0, T0))

        def issue(num, title, body, at):
            nid = node("issue", str(num), title, at)
            c.execute("INSERT INTO issue (node_id, number, state, body) VALUES (%s, %s, 'open', %s)",
                      (nid, num, body))
            return nid

        def pr(num, title, body, merged, *commits):
            nid = node("pull_request", str(num), title, merged)
            c.execute("INSERT INTO pull_request (node_id, number, state, body, merged_at) "
                      "VALUES (%s, %s, 'closed', %s, %s)", (nid, num, body, merged))
            for cm in commits:
                edge(nid, cm, "implements")
            return nid

        def file(path):
            nid = node("file", path)
            c.execute("INSERT INTO file (node_id, path) VALUES (%s, %s)", (nid, path))
            return nid

        def commit(sha, at, *files):
            nid = node("commit", sha, None, at)
            c.execute("INSERT INTO commit (node_id, sha, message, committed_at) VALUES (%s, %s, 'm', %s)",
                      (nid, sha, at))
            for f in files:
                edge(nid, f, "modifies", "git_diff_tree")
            return nid

        def person(login):
            return node("person", login)

        sessions, cli_py = file("src/flask/sessions.py"), file("src/flask/cli.py")
        alice, bob = person("alice"), person("bob")
        self.body_a = ("After a token refresh the user is logged out. I traced it to sessions.py, "
                       "where the cookie is rewritten.")
        self.a = issue(1, "authentication fails after refresh", self.body_a, T0)
        self.b = pr(2, "preserve session state during token rotation", "Keeps the state.",
                    T0 + timedelta(days=6), commit("a" * 40, T0 + timedelta(days=5), sessions))
        # Controls: an issue naming no path, and a pull request touching another file.
        self.c = issue(3, "docs typo in the tutorial", "A word is misspelt in the quickstart page.", T0)
        self.d = pr(4, "tidy the command line help", "Wording only.", T0 + timedelta(days=3),
                    commit("b" * 40, T0 + timedelta(days=2), cli_py))
        # Names sessions.py but already closed by PR 2: an explicit path joins them.
        self.e = issue(5, "cookie lost on refresh", "Also in src/flask/sessions.py.", T0 + timedelta(days=1))
        edge(self.b, self.e, "closes")
        # Names sessions.py, but a year before the change: outside the window.
        self.f = issue(6, "old report", "sessions.py misbehaves.", T0 - timedelta(days=400))
        for who, what in ((alice, self.a), (alice, self.b), (bob, self.c), (bob, self.d)):
            edge(who, what, "created")

    def tearDown(self) -> None:
        if not self.conn.closed:
            self.conn.rollback()
            self.conn.close()

    def pairs(self, result, rule):
        return {c.pair for c in result.candidates if c.rule == rule}

    def test_the_prose_only_link_is_proposed_and_the_controls_are_not(self) -> None:
        r = link_rules.compute(self.conn, self.repo)
        got = self.pairs(r, "shared_files")
        self.assertIn(tuple(sorted((self.a, self.b))), got)
        for x, y in ((self.c, self.b), (self.a, self.d), (self.c, self.d), (self.e, self.b), (self.f, self.b)):
            self.assertNotIn(tuple(sorted((x, y))), got)
        fig = {f.rule: f for f in r.figures}["shared_files"]
        self.assertEqual(fig.connected, 1)  # issue 5, closed by PR 2
        # Same author, close in time, and another rule fired: same_author_window rides along.
        self.assertIn(tuple(sorted((self.a, self.b))), self.pairs(r, "same_author_window"))
        self.assertNotIn(tuple(sorted((self.c, self.d))), self.pairs(r, "same_author_window"))

    def test_evidence_holds_the_exact_path_and_a_verbatim_span(self) -> None:
        r = link_rules.compute(self.conn, self.repo, rules=["shared_files"])
        (cand,) = [c for c in r.candidates if c.pair == tuple(sorted((self.a, self.b)))]
        ev = cand.proposal(Params()).evidence
        self.assertEqual(ev["rule"], "shared_files")
        self.assertEqual([p["path"] for p in ev["features"]["paths"]], ["src/flask/sessions.py"])
        self.assertEqual(ev["features"]["paths"][0]["commits"], ["a" * 40])
        (sp,) = ev["spans"]
        self.assertEqual((sp["node_id"], sp["field"], sp["text"]), (self.a, "body", "sessions.py"))
        self.assertEqual(self.body_a[sp["start"]:sp["end"]], "sessions.py")

    def test_every_span_of_every_rule_is_verbatim(self) -> None:
        r = link_rules.compute(self.conn, self.repo)
        for cand in r.candidates:
            for sp in cand.spans:
                col = "title" if sp["field"] == "title" else "body"
                if col == "title":
                    stored = self.conn.execute("SELECT title AS t FROM node WHERE id = %s",
                                               (sp["node_id"],)).fetchone()["t"]
                else:
                    stored = self.conn.execute(
                        "SELECT COALESCE(i.body, p.body, c.body) AS t FROM node n "
                        "LEFT JOIN issue i ON i.node_id = n.id LEFT JOIN pull_request p ON p.node_id = n.id "
                        "LEFT JOIN comment c ON c.node_id = n.id WHERE n.id = %s", (sp["node_id"],)).fetchone()["t"]
                self.assertEqual(stored[sp["start"]:sp["end"]], sp["text"])

    def test_rerun_writes_nothing_new_and_no_edge_is_written(self) -> None:
        edges = self.conn.execute("SELECT count(*) AS n FROM edge").fetchone()["n"]
        first = link_rules.compute(self.conn, self.repo)
        link_rules.write(self.conn, first)
        written = sum(f.written for f in first.figures)
        self.assertGreater(written, 0)
        second = link_rules.compute(self.conn, self.repo)
        link_rules.write(self.conn, second)
        self.assertEqual(sum(f.written for f in second.figures), 0)
        self.assertEqual(sum(f.duplicate for f in second.figures), written)
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM edge").fetchone()["n"], edges)
        from decision_graph import proposals

        rows = {(r["generator"], r["status"]): r["n"] for r in proposals.counts(self.conn)}
        self.assertGreaterEqual(rows.get(("rule:shared_files", "pending"), 0), 1)
        # Written pending, and nothing else: no rule decides a status.
        self.assertEqual({k[1] for k in rows if k[0] in {f"rule:{n}" for n in link_rules.RULES}}, {"pending"})

    def test_deterministic(self) -> None:
        def snapshot():
            r = link_rules.compute(self.conn, self.repo)
            return json.dumps([(p.src_node_id, p.dst_node_id, p.generator, p.generator_version, p.score,
                                p.evidence) for p in (c.proposal(r.params) for c in r.candidates)],
                              sort_keys=True, default=str)

        self.assertEqual(snapshot(), snapshot())

    def test_error_signature_and_rare_terms_on_the_fixture(self) -> None:
        c = self.conn
        trace = ('Traceback:\n  File "/x/flask/sessions.py", line 3, in save_session\n'
                 'RuntimeError: the session interface refused to serialise the token\n')
        ids = []
        for num in (7, 8):
            nid = c.execute("INSERT INTO node (node_type, external_id, repo_node_id, title, source_created_at) "
                            "VALUES ('issue', %s, %s, 'crash', %s) RETURNING id",
                            (str(num), self.repo, T0)).fetchone()["id"]
            c.execute("INSERT INTO issue (node_id, number, state, body) VALUES (%s, %s, 'open', %s)",
                      (nid, num, trace + " zorbulate frobnicator quuxinate"))
            ids.append(nid)
        r = link_rules.compute(c, self.repo, rules=["rare_terms", "error_signature"])
        pair = tuple(sorted(ids))
        (sig,) = [x for x in r.candidates if x.rule == "error_signature" and x.pair == pair]
        kinds = {(s["kind"], s["value"]) for s in sig.features["signatures"]}
        self.assertIn(("frame", "flask/sessions.py:save_session"), kinds)
        self.assertIn(("message", "the session interface refused to serialise the token"), kinds)
        (rare,) = [x for x in r.candidates if x.rule == "rare_terms" and x.pair == pair]
        self.assertTrue({"zorbulate", "frobnicator", "quuxinate"} <= {t["term"] for t in rare.features["terms"]})

    def test_dry_run_through_the_command_writes_nothing(self) -> None:
        # The command opens its own connection, so it can't see this test's uncommitted fixture;
        # it runs over whatever is committed, read-only, and must leave the quarantine unchanged.
        from decision_graph import db

        other = db.connect(DSN)
        try:
            before = other.execute("SELECT count(*) AS n FROM proposed_edge").fetchone()["n"]
            other.rollback()
            repos = other.execute("SELECT count(*) AS n FROM node WHERE node_type = 'repository'").fetchone()["n"]
            other.rollback()
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                code = link_rules.main(["propose", "--generator", "rules", "--dry-run"])
            self.assertEqual(code, 0 if repos == 1 else 2)
            if code == 0:
                self.assertIn("dry run, nothing written", out.getvalue())
            self.assertEqual(other.execute("SELECT count(*) AS n FROM proposed_edge").fetchone()["n"], before)
        finally:
            other.close()


if __name__ == "__main__":
    unittest.main()
