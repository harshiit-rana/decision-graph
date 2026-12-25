"""References across repositories (issue #202, ADR 0007).

Two halves. The parser half runs without a database: each GitHub syntax (short form, URL,
commit form, closing keyword across repositories) and the forms that must NOT be read. The graph
half seeds two repositories in one database and rolls back: a resolved edge, a stub for a
repository that is not ingested, Impact crossing into the other repository, a Why walk that never
does, stubs resolving once the target is ingested, and the counts `dg status` prints.
"""

from __future__ import annotations

import io
import os
import unittest

from decision_graph import refs
from decision_graph.refs import CrossRef, cross_repo_refs

DSN = os.environ.get("DATABASE_URL")
HERE = "pallets/flask"


def keys(text: str, repo: str | None = HERE) -> dict[str, bool]:
    return {x.key: x.closing for x in cross_repo_refs(text, repo)}


class ParserTest(unittest.TestCase):
    def test_short_form(self) -> None:
        self.assertEqual(keys("See pallets/werkzeug#2812 for the cause."),
                         {"pallets/werkzeug#2812": False})

    def test_issue_and_pull_urls(self) -> None:
        self.assertEqual(
            keys("https://github.com/pallets/werkzeug/issues/12 and "
                 "https://github.com/psf/requests/pull/7005/files"),
            {"pallets/werkzeug#12": False, "psf/requests#7005": False},
        )

    def test_commit_forms(self) -> None:
        sha = "499b9a37a598e42d727b0ff03281e1101784c8c9"
        self.assertEqual(
            keys(f"python/cpython@3364E7E and https://github.com/other/fork/commit/{sha}"),
            {"python/cpython@3364e7e": False, f"other/fork@{sha}": False},
        )

    def test_closing_keyword_across_repositories(self) -> None:
        self.assertEqual(keys("Fixes pallets/werkzeug#5"), {"pallets/werkzeug#5": True})
        self.assertEqual(keys("closes: https://github.com/pallets/werkzeug/issues/6"),
                         {"pallets/werkzeug#6": True})
        # GitHub closes issues; a /pull/ URL after a keyword is a mention, as CLOSES_URL_RE has it.
        self.assertEqual(keys("fixes https://github.com/pallets/werkzeug/pull/7"),
                         {"pallets/werkzeug#7": False})

    def test_closing_wins_over_a_mention_of_the_same_target(self) -> None:
        self.assertEqual(keys("pallets/werkzeug#5 ... Fixes pallets/werkzeug#5"),
                         {"pallets/werkzeug#5": True})

    def test_same_repository_is_left_to_the_same_repo_parsers(self) -> None:
        self.assertEqual(keys("Pallets/Flask#5 and https://github.com/pallets/flask/issues/6"), {})

    def test_without_the_ingested_repository_nothing_is_read(self) -> None:
        self.assertEqual(keys("pallets/werkzeug#5", repo=None), {})

    def test_forms_that_are_not_references(self) -> None:
        for text in (
            "https://example.com/a/b#12",          # a URL path with a fragment
            "werkzeug#5",                          # no owner: GitHub does not resolve it
            "mail me@pallets/werkzeug#5",          # glued to an address
            "<!-- Fixes pallets/werkzeug#5 -->",   # hidden template text
            "pallets/werkzeug@abc12",              # sha too short to be one
            "pallets/werkzeug#readme",             # an anchor, not a number
        ):
            with self.subTest(text=text):
                self.assertEqual(keys(text), {})

    def test_same_repo_parsers_do_not_read_cross_repo_numbers(self) -> None:
        text = "Fixes pallets/werkzeug#5 and see psf/requests#9"
        self.assertEqual(refs.closing_refs(text, HERE), set())
        self.assertEqual(refs.mentioned_refs(text, HERE), set())

    def test_key_round_trips(self) -> None:
        for x in cross_repo_refs("a-b/c.d#12 and x/y@abcdef1", HERE):
            with self.subTest(key=x.key):
                self.assertEqual(CrossRef.from_key(x.key), CrossRef(x.slug, x.kind, x.ident))
        self.assertIsNone(CrossRef.from_key("42"))

    def test_a_printed_stub_types_back_in(self) -> None:
        from decision_graph import retrieval, trace

        printed = trace.ref("external_ref", "pallets/werkzeug#2812")
        self.assertEqual(printed, "pallets/werkzeug#2812 (not ingested)")
        self.assertEqual(retrieval.stub_identifier_of(printed), "pallets/werkzeug#2812")
        self.assertEqual(retrieval.stub_identifier_of("Pallets/Werkzeug@ABCDEF1"),
                         "pallets/werkzeug@abcdef1")
        self.assertIsNone(retrieval.stub_identifier_of("issue #2812"))

    def test_stub_coordinates_are_all_it_carries(self) -> None:
        (x,) = cross_repo_refs("pallets/werkzeug#2812", HERE)
        self.assertEqual(x.coordinates(),
                         {"owner": "pallets", "repo": "werkzeug", "kind": "number",
                          "number": "2812"})
        self.assertEqual(x.url, "https://github.com/pallets/werkzeug/issues/2812")


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class GraphTest(unittest.TestCase):
    A, B = "fixture-a202/alpha", "fixture-a202/beta"

    def setUp(self) -> None:
        from decision_graph import cross_repo, db

        self.conn = db.connect(DSN)
        if not cross_repo.available(self.conn):
            self.conn.close()
            self.skipTest("migration 0027 not applied")
        self.conn.execute("SET CONSTRAINTS ALL DEFERRED")
        self.repo_a = self.repository(self.A)
        self.repo_b = self.repository(self.B)

    def tearDown(self) -> None:
        self.conn.rollback()
        self.conn.close()

    # -- fixture helpers ---------------------------------------------------

    def repository(self, slug: str) -> int:
        return self.conn.execute(
            "INSERT INTO node (node_type, external_id) VALUES ('repository', %s) RETURNING id",
            (slug,)).fetchone()["id"]

    def artifact(self, repo: int, node_type: str, number: str, *, body: str | None = None,
                 thread: str | None = None) -> int:
        nid = self.conn.execute(
            "INSERT INTO node (node_type, external_id, repo_node_id, title, thread_key) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (node_type, number, repo, f"{node_type} {number}",
             thread or f"thread:{repo}:{node_type}-{number}"),
        ).fetchone()["id"]
        if node_type == "issue":
            self.conn.execute("INSERT INTO issue (node_id, number, state, body) "
                              "VALUES (%s, %s, 'open', %s)", (nid, int(number), body))
        elif node_type == "pull_request":
            self.conn.execute("INSERT INTO pull_request (node_id, number, state, body) "
                              "VALUES (%s, %s, 'closed', %s)", (nid, int(number), body))
        return nid

    def decision(self, repo: int, thread: str, implementer: int, motivator: int | None = None) -> int:
        nid = self.conn.execute(
            "INSERT INTO node (node_type, external_id, repo_node_id, title, thread_key) "
            "VALUES ('decision', %s, %s, 'a decision', %s) RETURNING id",
            (thread, repo, thread)).fetchone()["id"]
        self.edge(nid, implementer, "implemented_by", "synthesis_closes_cluster")
        if motivator is not None:
            self.edge(nid, motivator, "motivated_by", "synthesis_closes_cluster")
        return nid

    def edge(self, src: int, dst: int, edge_type: str, extractor: str) -> int:
        from decision_graph import db

        return db.upsert_explicit_edge(self.conn, src=src, dst=dst, edge_type=edge_type,
                                       extractor=extractor)[0]

    def ctx(self, repo_id: int, slug: str):
        from decision_graph import extractors
        from decision_graph.config import Settings

        return extractors.Context(
            conn=self.conn, client=None,  # type: ignore[arg-type]  -- nothing here calls GitHub
            settings=Settings(database_url=DSN, github_token="unused", target_repo=slug),
            repo_node_id=repo_id)

    def link(self, repo_id: int, slug: str, src: int, text: str) -> None:
        from decision_graph import extractors

        extractors._link_body_refs(self.ctx(repo_id, slug), src, text, source_ref="fixture",
                                   observed_at=None, source_type="pr_body")

    def cross_edges(self, src: int) -> list[dict]:
        return self.conn.execute(
            "SELECT e.id, e.dst_node_id, e.edge_type::text AS edge_type, e.extractor, "
            "e.tag::text AS tag, e.retracted_at, e.retraction_reason, e.valid_to "
            "FROM edge e WHERE e.src_node_id = %s AND e.extractor LIKE 'cross_repo%%' "
            "ORDER BY e.id", (src,)).fetchall()

    # -- resolved edges ----------------------------------------------------

    def two_repositories(self):
        """Issue alpha#5; PR beta#7 says `Fixes fixture-a202/alpha#5`, with beta's own Decision."""
        issue_a = self.artifact(self.repo_a, "issue", "5")
        pr_b = self.artifact(self.repo_b, "pull_request", "7",
                             body=f"Fixes {self.A}#5 on the beta side.")
        self.link(self.repo_b, self.B, pr_b, f"Fixes {self.A}#5 on the beta side.")
        decision_b = self.decision(self.repo_b, f"thread:{self.repo_b}:pr-7", pr_b)
        return issue_a, pr_b, decision_b

    def test_closing_keyword_across_repos_is_a_references_edge_that_unions_nothing(self) -> None:
        issue_a, pr_b, _ = self.two_repositories()
        (e,) = self.cross_edges(pr_b)
        self.assertEqual((e["dst_node_id"], e["edge_type"], e["extractor"], e["tag"]),
                         (issue_a, "references", "cross_repo_closing_keyword", "explicit"))
        closes = self.conn.execute("SELECT count(*) AS n FROM edge WHERE src_node_id = %s "
                                   "AND edge_type = 'closes'", (pr_b,)).fetchone()["n"]
        self.assertEqual(closes, 0)
        threads = self.conn.execute("SELECT id, thread_key FROM node WHERE id = ANY(%s)",
                                    ([issue_a, pr_b],)).fetchall()
        self.assertEqual({r["id"]: r["thread_key"] for r in threads},
                         {issue_a: f"thread:{self.repo_a}:issue-5",
                          pr_b: f"thread:{self.repo_b}:pull_request-7"})

    def test_impact_from_repo_a_reaches_the_pr_in_repo_b_labelled_as_such(self) -> None:
        from decision_graph import contract, render
        from decision_graph.reasoning import Mode, reason

        issue_a, pr_b, _ = self.two_repositories()
        answer = reason(self.conn, issue_a, Mode.IMPACT)
        (path,) = [p for p in answer.paths if p.target_id == pr_b]
        self.assertEqual(path.steps[0].extractor, "cross_repo_closing_keyword")
        self.assertEqual(path.ref(pr_b).repository, self.B)

        doc = contract.path_doc(path)
        self.assertEqual(doc["steps"][0]["cross_repository"],
                         {"repository": self.B, "ingested": True, "closing_keyword": True})

        buf = io.StringIO()
        render.render(answer, out=buf)
        text = buf.getvalue()
        self.assertIn("cross-repository reference, written with a closing keyword", text)
        self.assertIn(f"{self.B} pull request #7", text)

    def test_why_never_crosses_into_another_repositorys_decision(self) -> None:
        from decision_graph import contract
        from decision_graph.reasoning import Mode, reason

        issue_a, pr_b, decision_b = self.two_repositories()
        answer = reason(self.conn, issue_a, Mode.WHY)
        reached = {nid for p in answer.paths for nid in p.node_ids}
        self.assertNotIn(decision_b, reached)
        self.assertNotIn(pr_b, reached)
        self.assertFalse(answer.found)

        # Listed beside the refusal instead, as related elsewhere.
        (rel,) = answer.related_elsewhere
        self.assertEqual((rel.node_id, rel.outgoing, rel.closing_keyword, rel.ingested),
                         (pr_b, False, True, True))
        self.assertEqual(contract.related_doc(rel)["direction"], "incoming")

        # From the PR's side too: B's own Decision answers, nothing of A's is in the walk.
        from_b = reason(self.conn, pr_b, Mode.WHY)
        self.assertEqual({p.target_id for p in from_b.paths}, {decision_b})
        self.assertEqual([r.node_id for r in from_b.related_elsewhere], [issue_a])

    def test_why_guard_does_not_trust_the_edge_label(self) -> None:
        # A cross-repository edge mislabelled with a same-repo extractor (the #42 class of bug)
        # must still not carry a Why walk into repository B's Decision.
        from decision_graph.reasoning import Mode, reason

        issue_a = self.artifact(self.repo_a, "issue", "5")
        pr_b = self.artifact(self.repo_b, "pull_request", "7")
        decision_b = self.decision(self.repo_b, f"thread:{self.repo_b}:pr-7", pr_b)
        self.edge(pr_b, issue_a, "references", "pr_body_issue_mention")
        answer = reason(self.conn, issue_a, Mode.WHY)
        self.assertNotIn(decision_b, {nid for p in answer.paths for nid in p.node_ids})

        # Control: A's own Decision is still found through the same kind of edge.
        pr_a = self.artifact(self.repo_a, "pull_request", "9")
        decision_a = self.decision(self.repo_a, f"thread:{self.repo_a}:pr-9", pr_a)
        self.edge(pr_a, issue_a, "references", "pr_body_issue_mention")
        answer = reason(self.conn, issue_a, Mode.WHY)
        self.assertEqual({p.target_id for p in answer.paths}, {decision_a})

    def test_json_documents_validate_against_the_v1_schema(self) -> None:
        from decision_graph import query
        from tests.test_contract import SCHEMA, roundtrip, validate

        issue_a, pr_b, _ = self.two_repositories()
        self.link(self.repo_a, self.A, issue_a, "Upstream: fixture-a202/gamma#12")
        for mode in ("why", "impact"):
            with self.subTest(mode=mode):
                doc, code = query.json_document(
                    self.conn, query=f"#{5}", mode=mode, depth=3, as_of=None,
                    as_recorded=None, max_paths=None, limit=5, answer_all=False, quotes="all",
                    repo_node_id=self.repo_a)
                self.assertEqual(code, 0)
                self.assertEqual(validate(roundtrip(doc), SCHEMA["$defs"]["answer_document"]), [])
                result = doc["results"][0]
                if mode == "why":
                    self.assertEqual(
                        sorted((r["direction"], r["ingested"]) for r in result["related_elsewhere"]),
                        [("incoming", True), ("outgoing", False)])
                    stub = [r for r in result["related_elsewhere"] if not r["ingested"]][0]
                    self.assertEqual(stub["node"]["ref"], "fixture-a202/gamma#12 (not ingested)")
                    self.assertIsNone(stub["node"]["title"])
                else:
                    self.assertNotIn("related_elsewhere", result)
                    crossing = [s["cross_repository"] for p in result["paths"] for s in p["steps"]
                                if "cross_repository" in s]
                    self.assertIn({"repository": self.B, "ingested": True,
                                   "closing_keyword": True}, crossing)
                    self.assertIn({"repository": "fixture-a202/gamma", "ingested": False,
                                   "closing_keyword": False}, crossing)

    # -- stubs -------------------------------------------------------------

    def test_a_repository_not_ingested_gets_a_stub_with_coordinates_only(self) -> None:
        from decision_graph import render
        from decision_graph.reasoning import Mode, reason

        issue_a = self.artifact(self.repo_a, "issue", "5")
        self.link(self.repo_a, self.A, issue_a,
                  "Upstream: fixture-a202/gamma#12, fixed in fixture-a202/gamma@abcdef1.")
        stubs = self.conn.execute(
            "SELECT id, external_id, title, repo_node_id, raw FROM node "
            "WHERE node_type = 'external_ref' AND external_id LIKE 'fixture-a202/gamma%%' "
            "ORDER BY external_id").fetchall()
        self.assertEqual([s["external_id"] for s in stubs],
                         ["fixture-a202/gamma#12", "fixture-a202/gamma@abcdef1"])
        for s in stubs:
            self.assertIsNone(s["title"])
            self.assertIsNone(s["repo_node_id"])
            self.assertTrue(set(s["raw"]) <= {"owner", "repo", "kind", "number", "sha", "stub"})
        self.assertEqual({e["dst_node_id"] for e in self.cross_edges(issue_a)},
                         {s["id"] for s in stubs})

        answer = reason(self.conn, issue_a, Mode.IMPACT)
        self.assertEqual({p.target_id for p in answer.paths}, {s["id"] for s in stubs})
        buf = io.StringIO()
        render.render(answer, out=buf)
        self.assertIn("fixture-a202/gamma#12 (not ingested)", buf.getvalue())

        why = reason(self.conn, issue_a, Mode.WHY)
        self.assertEqual({r.ingested for r in why.related_elsewhere}, {False})

    def test_stubs_resolve_once_the_target_repository_is_ingested(self) -> None:
        from decision_graph import cross_repo

        issue_a = self.artifact(self.repo_a, "issue", "5")
        self.link(self.repo_a, self.A, issue_a, "See fixture-a202/gamma#12.")
        (stub_edge,) = self.cross_edges(issue_a)

        self.assertEqual(cross_repo.resolve_stubs(self.conn), 0)  # gamma is not ingested yet
        repo_g = self.repository("fixture-a202/Gamma")             # slugs are case-insensitive
        issue_g = self.artifact(repo_g, "issue", "12")
        self.assertEqual(cross_repo.resolve_stubs(self.conn), 1)

        rows = {r["id"]: r for r in self.cross_edges(issue_a)}
        self.assertIsNotNone(rows[stub_edge["id"]]["retracted_at"])
        self.assertIn("now ingested", rows[stub_edge["id"]]["retraction_reason"])
        (live,) = [r for r in rows.values() if r["retracted_at"] is None]
        self.assertEqual((live["dst_node_id"], live["extractor"]), (issue_g, "cross_repo_ref"))

        # Re-reading the unchanged body withdraws nothing: the real edge is what it yields now.
        from decision_graph import extractors
        self.assertEqual(extractors._withdraw_unsupported_edges(
            self.ctx(self.repo_a, self.A), issue_a, "See fixture-a202/gamma#12.", "pr_body",
            event_at=None, body_changed=False), (0, 0))

    def test_an_ambiguous_abbreviated_sha_stays_a_stub(self) -> None:
        from decision_graph import cross_repo

        for sha in ("abcdef1000", "abcdef1999"):
            self.conn.execute("INSERT INTO node (node_type, external_id, repo_node_id) "
                              "VALUES ('commit', %s, %s)", (sha, self.repo_b))
        (x,) = cross_repo_refs(f"{self.B}@abcdef1", self.A)
        self.assertIsNone(cross_repo.resolve(self.conn, x))

    def test_editing_the_reference_out_ends_the_edge(self) -> None:
        from decision_graph import extractors

        issue_a = self.artifact(self.repo_a, "issue", "5")
        self.link(self.repo_a, self.A, issue_a, "See fixture-a202/gamma#12.")
        ended, _ = extractors._withdraw_unsupported_edges(
            self.ctx(self.repo_a, self.A), issue_a, "No reference any more.", "pr_body",
            event_at=None, body_changed=True)
        self.assertEqual(ended, 1)
        (e,) = self.cross_edges(issue_a)
        self.assertIsNotNone(e["valid_to"])

    # -- status ------------------------------------------------------------

    def test_status_counts_edges_and_stubs_by_target_repository(self) -> None:
        from decision_graph import cross_repo

        issue_a = self.artifact(self.repo_a, "issue", "5")
        pr_b = self.artifact(self.repo_b, "pull_request", "7")
        self.link(self.repo_a, self.A, issue_a,
                  f"{self.B}#7, {self.B}#8, fixture-a202/gamma#1 and fixture-a202/gamma#1 again")
        self.link(self.repo_b, self.B, pr_b, "fixture-a202/gamma#2")
        rows = {t.repository: t for t in cross_repo.by_target(self.conn)
                if t.repository.startswith("fixture-a202/")}
        gamma, beta = rows["fixture-a202/gamma"], rows[self.B]
        self.assertEqual((gamma.ingested, gamma.edges, gamma.to_stubs, gamma.stubs,
                          gamma.from_repositories), (False, 2, 2, 2, 2))
        # beta is ingested: #7 resolved, #8 is outside what the graph holds, so a stub.
        self.assertEqual((beta.ingested, beta.edges, beta.to_stubs, beta.stubs),
                         (True, 2, 1, 1))
        lines = cross_repo.status_lines([gamma, beta])
        self.assertEqual(lines[0], "  fixture-a202/gamma  2 edge(s), not ingested; 2 to 2 stub(s)")
        self.assertEqual(lines[1], f"  {self.B}  2 edge(s), ingested here; 1 to 1 stub(s)")

        # And `dg status` prints them, on this (uncommitted) fixture connection.
        from contextlib import redirect_stdout
        from unittest import mock

        from decision_graph import cli

        conn = self.conn

        class Kept:  # cmd_status closes its connection; the fixture's must survive to roll back
            def __getattr__(self, name):
                return getattr(conn, name)

            def close(self) -> None:
                pass

        buf = io.StringIO()
        with mock.patch.object(cli, "_connect", lambda: Kept()), redirect_stdout(buf):
            self.assertEqual(cli.cmd_status(mock.Mock()), 0)
        out = buf.getvalue()
        self.assertIn("Cross-repository references (by target repository)", out)
        self.assertIn("fixture-a202/gamma  2 edge(s), not ingested; 2 to 2 stub(s)", out)


if __name__ == "__main__":
    unittest.main()
