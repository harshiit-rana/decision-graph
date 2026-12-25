"""`dg serve` (issue #217): a local, read-only web interface over the JSON contract.

What is checked here:
- each page's embedded JSON (`<pre id="dg-json">`) equals what the CLI prints for the same input
  (`dg query ... --format json`, `dg query --path`, `dg context`, `dg context --path A B`,
  `dg report --format json`), run through the CLI's own `main` on the same fixture connection;
- the server binds loopback, answers only a loopback Host header, takes GET and HEAD only, sends
  a Content-Security-Policy that allows no script, and starts in well under 2 s;
- it refuses a role that can write, and its connections are read-only even when allowed one;
- a hostile file name reaches the page escaped. The full hostile corpus faces the page renderer in
  test_adversarial_corpus.py (WebPageTest).
"""

from __future__ import annotations

import contextlib
import html
import io
import json
import os
import re
import threading
import time
import unittest
import urllib.error
import urllib.request
from argparse import Namespace
from html.parser import HTMLParser
from unittest import mock

from decision_graph import cli, contract, roles, web
from tests.test_path_query import ESC, PathFixture

DSN = os.environ.get("DATABASE_URL")


class _Pre(HTMLParser):
    """The text of <pre id="dg-json">, and every internal link on the page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.json_text: str | None = None
        self.links: list[str] = []
        self._in = False

    def handle_starttag(self, tag, attrs) -> None:
        a = dict(attrs)
        if tag == "pre" and a.get("id") == "dg-json":
            self._in, self.json_text = True, ""
        if tag == "a" and (a.get("href") or "").startswith("/"):
            self.links.append(a["href"])

    def handle_endtag(self, tag) -> None:
        if tag == "pre":
            self._in = False

    def handle_data(self, data) -> None:
        if self._in:
            self.json_text += data


def embedded(page: str) -> tuple[dict, list[str]]:
    parsed = _Pre()
    parsed.feed(page)
    parsed.close()
    assert parsed.json_text is not None, "the page has no JSON block"
    return json.loads(parsed.json_text), parsed.links


class Borrowed:
    """The fixture's connection, lent to the server and the CLI: neither may end its transaction."""

    def __init__(self, conn) -> None:
        self._conn = conn

    def close(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def __getattr__(self, name):
        return getattr(self._conn, name)


@contextlib.contextmanager
def serving(app_connect, host="127.0.0.1"):
    httpd = web.make_server(app_connect, host, 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


def fetch(port: int, target: str, *, method: str = "GET", host: str | None = None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{target}", method=method)
    if host is not None:
        req.add_header("Host", host)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, dict(r.headers), r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode("utf-8")


def no_db():
    raise AssertionError("this request should not have needed the database")


class RenderTest(unittest.TestCase):
    def test_only_http_urls_become_links(self) -> None:
        for bad in ("javascript:alert(1)", " javascript:alert(1)", "JaVaScRiPt:x", "data:text/html,x",
                    "/relative", "//evil.example", "https://a.example/\u202e", "https://a b"):
            with self.subTest(url=bad):
                self.assertFalse(web.web_url(bad))
                self.assertNotIn("<a ", web.render_value("url", bad))
        self.assertIn('<a href="https://github.com/a/b/issues/5"',
                      web.render_value("url", "https://github.com/a/b/issues/5"))

    def test_a_node_links_to_its_own_answer_and_a_file_to_its_path_page(self) -> None:
        self.assertEqual(web.internal_link({"type": "pull_request", "ref": "pr #7"}), "/answer?q=pr%20%237")
        self.assertEqual(web.internal_link({"type": "file", "ref": "file", "title": "a/b&c.py"}),
                         "/path?p=a%2Fb%26c.py")
        self.assertIsNone(web.internal_link({"type": "decision", "ref": "x"}))

    def test_a_tier_class_comes_only_from_the_three_tiers(self) -> None:
        self.assertIn("tier-explicit", web.render_value("evidence_tier", "explicit"))
        self.assertNotIn("tier-", web.render_value("evidence_tier", 'x" onclick="y'))

    def test_invisible_characters_are_shown_not_obeyed(self) -> None:
        out = web.render_value("title", "a\u202eb\x1b[31mc")
        self.assertNotIn("\u202e", out)
        self.assertNotIn("\x1b", out)
        self.assertIn("\\u{202e}", out)

    def test_the_json_block_is_the_document_and_ascii(self) -> None:
        doc = contract.error_document("caf\u00e9 \u202e <b>")
        page = web.document_page("Answer", doc, ["dg", "query", "x"])
        got, _ = embedded(page)
        self.assertEqual(got, json.loads(contract.dumps(doc)))
        block = page[page.index('<pre id="dg-json">'):]
        self.assertNotIn("\u202e", block)
        self.assertNotIn("<b>", block)

    def test_the_index_says_what_is_not_built(self) -> None:
        page = web.index_page()
        for words in ("Mermaid", "FILE:LINE", "review queue"):
            self.assertIn(words, page)


class ServerTest(unittest.TestCase):
    def test_starts_on_loopback_in_under_two_seconds(self) -> None:
        started = time.monotonic()
        with serving(no_db) as port:
            status, headers, body = fetch(port, "/")
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(status, 200)
        self.assertIn("<form", body)

    def test_every_response_carries_a_policy_that_allows_no_script(self) -> None:
        with serving(no_db) as port:
            for target in ("/", "/style.css", "/nope", "/answer"):
                with self.subTest(target=target):
                    _s, headers, body = fetch(port, target)
                    csp = headers["Content-Security-Policy"]
                    self.assertIn("default-src 'none'", csp)
                    self.assertNotIn("script-src", csp)
                    self.assertNotIn("unsafe", csp)
                    self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                    self.assertNotIn("<script", body.lower())
                    self.assertNotRegex(body, r"https?://(?!127\.0\.0\.1)[^\s\"<]*\.(js|css)\b")

    def test_a_foreign_host_header_is_refused(self) -> None:
        # DNS rebinding: a page on evil.example resolving to 127.0.0.1 sends Host: evil.example.
        with serving(no_db) as port:
            status, _h, _b = fetch(port, "/", host="evil.example")
            self.assertEqual(status, 403)
            status, _h, _b = fetch(port, "/", host=f"evil.example:{port}")
            self.assertEqual(status, 403)
            self.assertEqual(fetch(port, "/", host=f"localhost:{port}")[0], 200)

    def test_only_get_and_head(self) -> None:
        with serving(no_db) as port:
            for method in ("POST", "PUT", "DELETE", "PATCH"):
                with self.subTest(method=method):
                    status, headers, _b = fetch(port, "/answer?q=x", method=method)
                    self.assertEqual(status, 405)
                    self.assertEqual(headers["Allow"], "GET, HEAD")
            self.assertEqual(fetch(port, "/", method="HEAD")[0], 200)

    def test_a_missing_argument_is_the_contracts_error_document(self) -> None:
        connect = mock.Mock(return_value=mock.Mock())
        with serving(connect) as port:
            status, _h, body = fetch(port, "/json/answer")
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(body)["kind"], "error")
            status, _h, body = fetch(port, "/answer?q=x&mode=bogus")
            self.assertEqual(status, 400)
            self.assertEqual(embedded(body)[0]["kind"], "error")
            status, _h, body = fetch(port, "/path?p=src/app.py:12")
            self.assertEqual(status, 400)
            self.assertIn("git blame", embedded(body)[0]["error"]["message"])
            long = "x" * (web.MAX_QUERY_CHARS + 1)
            self.assertEqual(fetch(port, f"/answer?q={long}")[0], 400)

    def test_a_failure_is_logged_not_shown(self) -> None:
        def broken():
            conn = mock.Mock()
            conn.execute.side_effect = RuntimeError("secret detail")
            return conn

        with serving(broken) as port, self.assertLogs("decision_graph.web", "ERROR"):
            status, _h, body = fetch(port, "/report")
        self.assertEqual(status, 500)
        self.assertNotIn("secret detail", body)


class CommandTest(unittest.TestCase):
    def test_dg_serve_is_a_reader_command(self) -> None:
        self.assertEqual(roles.role_for("serve"), roles.READER)
        args, _extra = cli.build_parser().parse_known_args(["serve", "--port", "0"])
        self.assertIs(args.fn, cli.cmd_serve)

    def test_it_needs_a_database_url(self) -> None:
        with mock.patch.dict(os.environ, {"DATABASE_URL": ""}), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(web.main(["--port", "0"]), 2)
        self.assertIn("DATABASE_URL", err.getvalue())

    def test_an_unreachable_database_fails_at_start(self) -> None:
        with mock.patch.dict(os.environ, {"DATABASE_URL": "postgresql://nobody@127.0.0.1:1/none?connect_timeout=2"}), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(web.main(["--port", "0"]), 2)
        self.assertIn("cannot reach the database", err.getvalue())


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class ReadOnlyConnectionTest(unittest.TestCase):
    def test_a_role_that_can_write_is_refused_and_the_connection_is_read_only_anyway(self) -> None:
        import psycopg

        from decision_graph.mcp_server import WritableRole, role_can_write

        probe = psycopg.connect(DSN, row_factory=__import__("psycopg.rows").rows.dict_row)
        try:
            writable = role_can_write(probe) is not None
        finally:
            probe.close()
        if writable:
            with self.assertRaises(WritableRole):
                web.make_connect(DSN)()
        conn = web.make_connect(DSN, allow_writable_role=True)()
        try:
            self.assertEqual(conn.execute("SHOW default_transaction_read_only").fetchone()
                             ["default_transaction_read_only"], "on")
            with self.assertRaises(psycopg.errors.ReadOnlySqlTransaction):
                conn.execute("CREATE TEMP TABLE web_probe (x int)")
        finally:
            conn.close()


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class PageEqualsCliTest(PathFixture):
    """Each page's JSON is the CLI's JSON for the same input, on the same rows."""

    REPO = "o/pathfix"

    def setUp(self) -> None:
        super().setUp()
        self.app = web.App(lambda: Borrowed(self.conn), allowed_hosts=None)

    def page(self, target: str) -> tuple[int, str]:
        status, _headers, body = self.app.handle(target, None)
        return status, body.decode("utf-8")

    def cli_json(self, main, argv) -> dict:
        out = io.StringIO()
        with mock.patch("decision_graph.db.connect", return_value=Borrowed(self.conn)), \
                mock.patch.dict(os.environ, {"DATABASE_URL": "postgresql://borrowed"}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            main(argv)
        return json.loads(out.getvalue())

    def assertSame(self, target: str, main, argv) -> dict:
        status, body = self.page(target)
        self.assertEqual(status, 200, body[:500])
        page_doc, _links = embedded(body)
        self.assertEqual(page_doc, self.cli_json(main, argv))
        return page_doc

    def test_the_answer_page_for_each_mode(self) -> None:
        from decision_graph import query

        for mode in web.MODES:
            with self.subTest(mode=mode):
                doc = self.assertSame(f"/answer?q=%23100&mode={mode}&repo={self.REPO}", query.main,
                                      ["#100", "--mode", mode, "--repo", self.REPO, "--format", "json"])
                self.assertNotEqual(doc["kind"], "error")

    def test_no_match_is_a_result_page(self) -> None:
        from decision_graph import query

        doc = self.assertSame(f"/answer?q=zzzz-nothing-like-it&repo={self.REPO}", query.main,
                              ["zzzz-nothing-like-it", "--repo", self.REPO, "--format", "json"])
        self.assertEqual(doc["kind"], "no_match")

    def test_the_path_page(self) -> None:
        from decision_graph import query

        doc = self.assertSame(f"/path?p=src/app.py&repo={self.REPO}", query.main,
                              ["--path", "src/app.py", "--repo", self.REPO, "--format", "json"])
        self.assertEqual(doc["kind"], "path")
        self.assertTrue(doc["found"])

    def test_the_context_page(self) -> None:
        from decision_graph import context

        doc = self.assertSame(f"/context?q=%23100&repo={self.REPO}", context.main,
                              ["#100", "--repo", self.REPO])
        self.assertEqual(doc["kind"], "context")

    def test_the_manifest_page_from_repeated_paths_and_from_the_text_area(self) -> None:
        from decision_graph import context

        argv = ["--path", "src/app.py", "src/helpers.py", "--repo", self.REPO]
        doc = self.assertSame(f"/manifest?p=src/app.py&p=src/helpers.py&repo={self.REPO}",
                              context.main, argv)
        self.assertEqual(doc["kind"], "manifest")
        self.assertSame(f"/manifest?paths=src/app.py%0D%0Asrc/helpers.py%0D%0A&repo={self.REPO}",
                        context.main, argv)

    def test_the_report_page_is_dg_report_format_json(self) -> None:
        status, body = self.page(f"/report?repo={self.REPO}")
        self.assertEqual(status, 200)
        page_doc, _ = embedded(body)
        cli_doc = self.cli_json(lambda _argv: cli.cmd_report(
            Namespace(repo=self.REPO, output=None, format="json")), [])
        page_doc.pop("generated_at")
        cli_doc.pop("generated_at")
        self.assertEqual(page_doc, cli_doc)
        self.assertEqual(page_doc["kind"], "report")

    def test_links_on_a_path_page_lead_to_answers(self) -> None:
        _status, body = self.page(f"/path?p=src/app.py&repo={self.REPO}")
        _doc, links = embedded(body)
        answers = [l for l in links if l.startswith("/answer?q=")]
        self.assertTrue(answers, "a path page with Decisions links to none of its artifacts")
        for link in answers[:5]:
            with self.subTest(link=link):
                status, followed = self.page(link + f"&repo={self.REPO}")
                self.assertEqual(status, 200)
                self.assertNotEqual(embedded(followed)[0]["kind"], "no_match",
                                    "a printed ref did not type back in")

    def test_a_hostile_file_name_reaches_the_page_escaped(self) -> None:
        status, body = self.page(f"/path?p=docs/&repo={self.REPO}")
        self.assertEqual(status, 200)
        self.assertNotIn(ESC, body)
        doc, _ = embedded(body)
        names = [f["title"] for f in doc.get("files", [])]
        self.assertIn(f"docs/{ESC}[31mred.md", names, "the hostile name round-trips in the JSON")

    def test_the_server_never_runs_a_write(self) -> None:
        seen: list[str] = []
        real = self.conn.execute

        def spy(sql, *a, **kw):
            seen.append(str(sql))
            return real(sql, *a, **kw)

        with mock.patch.object(self.conn, "execute", side_effect=spy):
            for target in (f"/answer?q=%23100&repo={self.REPO}", f"/path?p=src/app.py&repo={self.REPO}",
                           f"/context?q=%23100&repo={self.REPO}", f"/report?repo={self.REPO}",
                           f"/manifest?p=src/app.py&repo={self.REPO}"):
                self.assertEqual(self.page(target)[0], 200, target)
        self.assertTrue(seen)
        writes = [s for s in seen if re.match(r"\s*(INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|TRUNCATE)\b", s, re.I)]
        self.assertEqual(writes, [])


if __name__ == "__main__":
    unittest.main()
