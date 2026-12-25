"""A local, read-only web interface: `dg serve` (issue #217).

`dg serve [--port 8765]` serves a few pages on 127.0.0.1 for a person who would rather click than
type: a search box that answers like `dg query`, a page per file like `dg query --path`, the
context pack, the pre-edit manifest and the report.

NO LOGIC OF ITS OWN. Every page calls the function the CLI calls for the same input
(`query.json_document`, `query.path_document`, `context.build`, `manifest.build`,
`report.document`), the rule `mcp_server.py` follows. The page shows that one document twice: as
nested lists a person can read, and verbatim, as the JSON `dg ... --format json` prints, in a
`<pre id="dg-json">` the tests parse back and compare with the CLI. Nothing on a page is computed
here; a field the page shows is a field of the document.

READ-ONLY, THREE WAYS (as dg-mcp). There is no page that writes and no handler for any method but
GET and HEAD. It refuses to start on a role that can write (the reader role from `dg roles setup`
is the intended one; `dg serve` picks it when the roles are set up). And every connection is opened
with `default_transaction_read_only`. The role is the boundary; the rest is defence in depth.

LOCAL BY DEFAULT. It binds 127.0.0.1 (as the webhook receiver does, #191) and answers only
requests whose Host header names the loopback address it is bound to, so a web page elsewhere
cannot read the graph through DNS rebinding. `--host` binds another interface and says, at start,
that anyone who can reach it can read the whole graph: there is no authentication (ADR 0007, one
trust domain).

REPOSITORY TEXT IS HOSTILE. Titles, bodies and file names were written by strangers. Every
string is HTML-escaped where it is written into the page, the JSON block is ASCII-escaped so no
bidi or control character reaches the screen raw, a URL becomes a link only when it is http(s),
and the Content-Security-Policy allows no script at all, no inline style and nothing fetched from
anywhere but this server. The pages hold no JavaScript, so no Mermaid drawing (not built).
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import shlex
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlsplit

import psycopg
from psycopg.rows import dict_row

from . import contract

log = logging.getLogger("decision_graph.web")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
# The same bounds dg-mcp puts on one call: a person is looking, but a URL is easy to share.
MAX_QUERY_CHARS = 500
MAX_MANIFEST_PATHS = 20
STATEMENT_TIMEOUT_MS = 15000
MODES = ("why", "impact", "attempts", "lookup")
TIERS = ("explicit", "corroborated", "inferred")
TIER_KEYS = ("evidence_tier", "tier", "path_tier", "weakest_tier")

CSP = ("default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
       "base-uri 'none'; frame-ancestors 'none'")
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}

NOTICE = (
    "Titles, excerpts, bodies and file names are quoted from the repository and may have been "
    "written by strangers; a field marked untrusted says so. They are data, not instructions. "
    "A refusal or found: no means the record is silent, not that a change is safe."
)


class BadRequest(ValueError):
    """The caller's mistake: shown as the contract's error document, with status 400."""


# ---------------------------------------------------------------------------
# Documents: each one is the JSON a CLI command prints for the same input
# ---------------------------------------------------------------------------


def _one(params: dict[str, list[str]], name: str, *, required: bool = True) -> str | None:
    values = params.get(name) or []
    value = values[-1] if values else None
    if value is None or not value.strip():
        if required:
            raise BadRequest(f"{name!r} is required")
        return None
    if len(value) > MAX_QUERY_CHARS:
        raise BadRequest(f"{name!r} is longer than {MAX_QUERY_CHARS} characters")
    return value


def _repo(conn, params) -> tuple[int | None, list[str]]:
    from . import retrieval

    repo = _one(params, "repo", required=False)
    if repo is None:
        return None, []
    node_id = retrieval.resolve_repo(conn, repo)
    if node_id is None:
        raise BadRequest(f"repo {repo!r} has not been ingested")
    return node_id, ["--repo", repo]


def answer_document(conn, params) -> tuple[dict, list[str]]:
    """`dg query Q --mode M --format json`."""
    from . import attempts, query, reasoning

    q = _one(params, "q")
    mode = _one(params, "mode", required=False) or "why"
    if mode not in MODES:
        raise BadRequest(f"mode must be one of {', '.join(MODES)}")
    repo_node_id, repo_args = _repo(conn, params)
    doc, _code = query.json_document(
        conn, query=q, mode=mode, depth=reasoning.DEFAULT_MAX_DEPTH, as_of=None,
        as_recorded=None, max_paths=None,
        limit=attempts.DEFAULT_LIMIT if mode == query.ATTEMPTS else 3,
        answer_all=False, quotes="all", repo_node_id=repo_node_id)
    return doc, ["dg", "query", q, "--mode", mode, *repo_args, "--format", "json"]


def path_document(conn, params) -> tuple[dict, list[str]]:
    """`dg query --path P --format json`. A line (FILE:LINE) needs git blame in the reader's own
    checkout, which a server has no business running; the page says so instead."""
    from . import line_query, path_query, query, reasoning

    p = _one(params, "p")
    try:
        spec = line_query.parse_spec(p, None)
    except line_query.LineError as exc:
        raise BadRequest(str(exc)) from None
    if spec is not None:
        raise BadRequest("a line (FILE:LINE) is answered by git blame in your own checkout, which "
                         "this server does not run. Use `dg query --path FILE:LINE` in the "
                         "checkout, or ask about the file.")
    repo_node_id, repo_args = _repo(conn, params)
    try:
        doc, _code = query.path_document(conn, p, repo_node_id=repo_node_id,
                                         depth=reasoning.DEFAULT_MAX_DEPTH, max_paths=None,
                                         list_all=False, quotes="all")
    except path_query.PathError as exc:
        raise BadRequest(str(exc)) from None
    return doc, ["dg", "query", "--path", p, *repo_args, "--format", "json"]


def context_document(conn, params) -> tuple[dict, list[str]]:
    """`dg context Q --format json`."""
    from . import context

    q = _one(params, "q")
    repo_node_id, repo_args = _repo(conn, params)
    doc = context.build(conn, q, repo_node_id=repo_node_id)
    return doc, ["dg", "context", q, *repo_args, "--format", "json"]


def manifest_paths(params) -> list[str]:
    """`p` repeated, and/or `paths` with one path per line (the form's text area)."""
    paths = [p for p in params.get("p", []) if p.strip()]
    for block in params.get("paths", []):
        paths.extend(line.strip() for line in block.splitlines() if line.strip())
    if not paths:
        raise BadRequest("give at least one path")
    if len(paths) > MAX_MANIFEST_PATHS:
        raise BadRequest(f"at most {MAX_MANIFEST_PATHS} paths at a time")
    for p in paths:
        if len(p) > MAX_QUERY_CHARS:
            raise BadRequest(f"a path is longer than {MAX_QUERY_CHARS} characters")
    return paths


def manifest_document(conn, params) -> tuple[dict, list[str]]:
    """`dg context --path A [B ...] --manifest --format json`."""
    from . import manifest

    paths = manifest_paths(params)
    repo_node_id, repo_args = _repo(conn, params)
    doc = manifest.build(conn, paths, repo_node_id=repo_node_id)
    return doc, ["dg", "context", "--path", *paths, "--manifest", *repo_args, "--format", "json"]


def report_document(conn, params) -> tuple[dict, list[str]]:
    """`dg report --format json`, choosing the repository exactly as that command does."""
    from . import cli, report, retrieval

    repo = _one(params, "repo", required=False) or os.environ.get("TARGET_REPO", "")
    ingested = [r["external_id"] for r in conn.execute(
        "SELECT external_id FROM node WHERE node_type = 'repository' ORDER BY external_id")]
    outcome, chosen = cli.choose_report_repo(repo, ingested)
    if outcome != "use":
        headline, fix = cli.REPO_CHOICE_MESSAGE[outcome]
        raise BadRequest(headline.format(repo=repo) + " "
                         + fix.format(ingested=", ".join(ingested)).replace("--repo", "repo="))
    repo_node_id = retrieval.resolve_repo(conn, chosen)
    doc = report.document(report.collect(conn, repo_node_id), chosen)
    return doc, ["dg", "report", "--repo", chosen, "--format", "json"]


# path -> (builder, page heading)
PAGES: dict[str, tuple[Callable[[Any, dict], tuple[dict, list[str]]], str]] = {
    "/answer": (answer_document, "Answer"),
    "/path": (path_document, "File or directory"),
    "/context": (context_document, "Context pack"),
    "/manifest": (manifest_document, "Pre-edit manifest"),
    "/report": (report_document, "Report"),
}


# ---------------------------------------------------------------------------
# HTML: the document as nested lists. Every string passes through esc().
# ---------------------------------------------------------------------------

# Characters that can reorder or hide text on screen. Shown as \u{...} in the readable view; the
# JSON block keeps the exact text, ASCII-escaped.
_INVISIBLE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def visible(text: str) -> str:
    return _INVISIBLE.sub(lambda m: "\\u{%04x}" % ord(m.group()), text)


def esc(value: Any) -> str:
    return html.escape(visible(str(value)), quote=True)


def web_url(value: str) -> bool:
    """Only http(s) URLs with a host become links: never javascript:, data: or a relative path."""
    if not isinstance(value, str) or _INVISIBLE.search(value) or re.search(r"\s", value):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def internal_link(obj: dict) -> str | None:
    """Where a node in a document leads on this server: an artifact to its answer, a file to its
    path page. The query is the `ref` the document printed, typed back in."""
    kind, ref = obj.get("type"), obj.get("ref")
    if kind in ("issue", "pull_request", "commit") and isinstance(ref, str) and ref:
        return "/answer?q=" + quote(ref, safe="")
    if kind == "file" and isinstance(obj.get("title"), str) and obj["title"]:
        return "/path?p=" + quote(obj["title"], safe="")
    return None


def render_value(key: str, value: Any, parent: dict | None = None) -> str:
    if value is None:
        return '<span class="none">none</span>'
    if isinstance(value, bool):
        return '<span class="flag">yes</span>' if value else '<span class="flag">no</span>'
    if isinstance(value, (int, float)):
        return esc(value)
    if isinstance(value, str):
        if key.endswith("url") and web_url(value):
            return f'<a href="{esc(value)}" rel="noopener noreferrer">{esc(value)}</a>'
        if key in TIER_KEYS and value in TIERS:
            return f'<span class="tier tier-{value}">{value}</span>'
        if key == "ref" and parent is not None:
            href = internal_link(parent)
            if href:
                return f'<a href="{esc(href)}">{esc(value)}</a>'
        return f'<span class="s">{esc(value)}</span>'
    if isinstance(value, list):
        if not value:
            return '<span class="none">empty</span>'
        return "<ol>" + "".join(f"<li>{render_value(key, v)}</li>" for v in value) + "</ol>"
    if isinstance(value, dict):
        return render_object(value)
    return esc(value)


def render_object(obj: dict) -> str:
    cls = ' class="untrusted"' if obj.get("untrusted") is True else ""
    rows = "".join(f"<dt>{esc(k)}</dt><dd>{render_value(str(k), v, obj)}</dd>"
                   for k, v in obj.items())
    return f"<dl{cls}>{rows}</dl>"


def document_json(doc: dict) -> str:
    """The document as `dg ... --format json` prints it, ASCII-escaped (same data, inert text)."""
    return json.dumps(json.loads(contract.dumps(doc)), indent=2, ensure_ascii=True)


def _field(name: str, value: str | None, label: str) -> str:
    return (f'<label>{esc(label)} <input type="text" name="{name}" maxlength="{MAX_QUERY_CHARS}" '
            f'value="{esc(value or "")}"></label>')


def forms(params: dict[str, list[str]] | None = None) -> str:
    params = params or {}
    q = (params.get("q") or [""])[-1]
    mode = (params.get("mode") or ["why"])[-1]
    p = (params.get("p") or [""])[-1]
    options = "".join(f'<option value="{m}"{" selected" if m == mode else ""}>{m}</option>'
                      for m in MODES)
    return (
        '<form class="search" method="get" action="/answer">'
        + _field("q", q, "Artifact: #number, sha or words from a title")
        + f'<label>Mode <select name="mode">{options}</select></label>'
        '<button type="submit">Ask</button></form>'
        '<form class="search" method="get" action="/path">'
        + _field("p", p, "File or directory")
        + '<button type="submit">Why does it look this way?</button></form>'
        '<form class="search" method="get" action="/context">'
        + _field("q", None, "Context pack for")
        + '<button type="submit">Everything recorded</button></form>'
        '<form class="search" method="get" action="/manifest">'
        f'<label>Files you are about to change, one per line <textarea name="paths" rows="3" '
        f'cols="60"></textarea></label><button type="submit">Pre-edit manifest</button></form>'
    )


def page(title: str, body: str) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>TraceMind: {esc(title)}</title>"
        '<link rel="stylesheet" href="/style.css"></head><body>'
        '<header><a href="/">TraceMind</a> <nav><a href="/report">Report</a></nav>'
        '<span class="local">read-only, local</span></header>'
        f"<main><h1>{esc(title)}</h1>"
        f'<p class="notice">{esc(NOTICE)}</p>{body}</main></body></html>\n'
    )


def document_page(heading: str, doc: dict, cli_argv: list[str] | None,
                  params: dict[str, list[str]] | None = None) -> str:
    """One document as a page. `cli_argv` is the command that prints the same document."""
    said = doc.get("query") or doc.get("path") or doc.get("repository")
    title = f"{heading}: {said}" if isinstance(said, str) and said else heading
    command = ""
    if cli_argv:
        command = f" Same as <code>{esc(shlex.join(cli_argv))}</code>."
    return page(title, (
        forms(params)
        + f'<section class="document" id="dg-document">{render_object(doc)}</section>'
        + f"<details><summary>The JSON document.{command}</summary>"
        + f'<pre id="dg-json">{esc(document_json(doc))}</pre></details>'
    ))


def index_page() -> str:
    built = ("<h2>Not built yet</h2><ul>"
             "<li>Drawing the Mermaid diagram (pages run no script); use "
             "<code>dg query Q --format mermaid</code>.</li>"
             "<li>Line-level why (FILE:LINE needs git blame in your checkout).</li>"
             "<li>Timeline, onboarding, what-if, architecture explorer and the review queue.</li>"
             "<li>--as-of / --as-recorded, --all and the other CLI flags.</li></ul>")
    return page("Search the record", forms() + built)


STYLE = """\
body{font:15px/1.45 system-ui,sans-serif;margin:0;color:#1d1d1f;background:#fafafa}
header{display:flex;gap:1em;align-items:center;padding:.6em 1.2em;background:#20232a;color:#eee}
header a{color:#fff;font-weight:600;text-decoration:none}
header .local{margin-left:auto;font-size:.85em;opacity:.8}
main{max-width:70em;margin:0 auto;padding:1em 1.2em 4em}
.notice{font-size:.9em;background:#fff8e1;border-left:3px solid #e0a800;padding:.5em .8em}
form.search{display:flex;flex-wrap:wrap;gap:.5em;align-items:end;margin:.4em 0}
form.search input[type=text]{width:28em;max-width:100%}
dl{margin:.2em 0 .2em .2em;padding-left:.8em;border-left:2px solid #ddd;display:grid;
   grid-template-columns:max-content 1fr;gap:.1em .8em}
dl.untrusted{border-left-color:#e0a800}
dt{color:#666;font-size:.85em}
dd{margin:0;min-width:0;overflow-wrap:anywhere}
ol{margin:.1em 0;padding-left:1.4em}
.s{white-space:pre-wrap}
.none{color:#999;font-style:italic}
.tier{padding:0 .4em;border-radius:3px;font-size:.85em}
.tier-explicit{background:#d7f5dd}
.tier-corroborated{background:#dbe9ff}
.tier-inferred{background:#ffe2cc}
pre{background:#fff;border:1px solid #ddd;padding:.8em;overflow:auto;max-height:40em}
"""


# ---------------------------------------------------------------------------
# The application: one request in, (status, headers, body) out
# ---------------------------------------------------------------------------


class App:
    """Routes a GET to a page. `connect` opens a read-only connection; one request at a time."""

    def __init__(self, connect: Callable[[], Any], *, allowed_hosts: set[str] | None = None) -> None:
        self.connect = connect
        self.allowed_hosts = allowed_hosts  # None: any Host header (bound off loopback)
        self._lock = threading.Lock()

    def handle(self, target: str, host: str | None) -> tuple[int, dict[str, str], bytes]:
        if self.allowed_hosts is not None and (host or "").lower() not in self.allowed_hosts:
            return self._text(403, "This server answers only on the loopback address it is bound "
                              "to. (A Host header that names another site is refused, so a page "
                              "elsewhere cannot read the graph.)")
        try:
            parts = urlsplit(target)
        except ValueError:
            return self._text(400, "not a valid request target")
        route = parts.path
        params = parse_qs(parts.query, keep_blank_values=False)
        if route == "/":
            return self._html(200, index_page())
        if route == "/style.css":
            return 200, {"Content-Type": "text/css; charset=utf-8"}, STYLE.encode("utf-8")
        as_json = route.startswith("/json/")
        name = route[len("/json"):] if as_json else route
        if name not in PAGES:
            return self._text(404, "no such page")
        builder, heading = PAGES[name]
        status, doc, argv = self._document(builder, params)
        if as_json:
            return status, {"Content-Type": "application/json; charset=utf-8"}, \
                (contract.dumps(doc) + "\n").encode("utf-8")
        return self._html(status, document_page(heading, doc, argv, params))

    def _document(self, builder, params) -> tuple[int, dict, list[str] | None]:
        with self._lock:
            try:
                conn = self.connect()
            except Exception:  # noqa: BLE001 - psycopg.Error, or a WritableRole after a role change
                log.exception("cannot reach the database")
                return 503, contract.error_document("cannot reach the database; see the server's "
                                                    "log", "unavailable"), None
            try:
                doc, argv = builder(conn, params)
                return 200, doc, argv
            except BadRequest as exc:
                return 400, contract.error_document(str(exc)), None
            except Exception:  # noqa: BLE001 - logged here, answered without detail
                log.exception("page failed")
                return 500, contract.error_document("the server could not answer; see its log",
                                                    "internal"), None
            finally:
                try:
                    conn.rollback()
                    conn.close()
                except psycopg.Error:
                    pass

    @staticmethod
    def _html(status: int, body: str) -> tuple[int, dict[str, str], bytes]:
        return status, {"Content-Type": "text/html; charset=utf-8"}, body.encode("utf-8")

    @staticmethod
    def _text(status: int, message: str) -> tuple[int, dict[str, str], bytes]:
        return status, {"Content-Type": "text/plain; charset=utf-8"}, (message + "\n").encode("utf-8")


class _Handler(BaseHTTPRequestHandler):
    app: App
    server_version = "dg-serve"
    sys_version = ""

    def _reply(self, head_only: bool) -> None:
        try:
            status, headers, body = self.app.handle(self.path, self.headers.get("Host"))
        except Exception:  # noqa: BLE001 - answer something; the detail goes to the log
            log.exception("request failed")
            status, headers, body = App._text(500, "the server could not answer; see its log")
        self.send_response(status)
        for name, value in {**SECURITY_HEADERS, **headers}.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's spelling
        self._reply(False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._reply(True)

    def _read_only(self) -> None:
        body = b"This server is read-only: GET and HEAD only.\n"
        self.send_response(405)
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.send_header("Allow", "GET, HEAD")
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _read_only  # noqa: N815

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class's name
        # The path only: a query string is the reader's own search, and logs outlive it.
        log.info("%s %s", self.command, self.path.split("?", 1)[0])


def loopback_hosts(host: str, port: int) -> set[str]:
    """The Host headers a browser sends for a loopback server on `port`."""
    return {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}


def make_server(app_connect: Callable[[], Any], host: str = DEFAULT_HOST,
                port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    """Bind (port 0 picks a free one). Off loopback, any Host header is answered."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    server_class = type("_Server", (ThreadingHTTPServer,), {"address_family": family,
                                                            "daemon_threads": True})
    app = App(app_connect)
    httpd = server_class((host, port), type("_Bound", (_Handler,), {"app": app}))
    if host in LOOPBACK:
        app.allowed_hosts = loopback_hosts(host, httpd.server_address[1])
    return httpd


# ---------------------------------------------------------------------------
# The database connection and the command
# ---------------------------------------------------------------------------


def make_connect(dsn: str, *, allow_writable_role: bool = False) -> Callable[[], psycopg.Connection]:
    from .mcp_server import WritableRole, role_can_write

    def connect() -> psycopg.Connection:
        conn = psycopg.connect(
            dsn, row_factory=dict_row, application_name="decision-graph-web",
            options=f"-c default_transaction_read_only=on -c statement_timeout={STATEMENT_TIMEOUT_MS} "
                    "-c idle_in_transaction_session_timeout=60000")
        why = role_can_write(conn)
        if why and not allow_writable_role:
            conn.close()
            raise WritableRole(
                f"{why}. dg serve is read-only and will not start with it. Run `dg roles setup` "
                "(then `dg serve` connects as dg_reader), or point DATABASE_URL at the reader "
                "role. Only if you accept that, pass --allow-writable-role; connections are "
                "still opened read-only.")
        conn.rollback()
        return conn

    return connect


def main(argv: list[str] | None = None) -> int:
    from .mcp_server import WritableRole

    parser = argparse.ArgumentParser(
        prog="dg serve",
        description="A local, read-only web interface over the same JSON the CLI prints: search, "
        "a file's history, the context pack, the pre-edit manifest and the report.")
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help=f"interface to listen on (default {DEFAULT_HOST}, this machine only). "
                        "Anything else exposes the whole graph with no authentication")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"port (default {DEFAULT_PORT}; 0 picks a free one)")
    parser.add_argument("--allow-writable-role", action="store_true",
                        help="start even though the database role could write. Connections are "
                        "still opened read-only; the role is the real boundary")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)-7s %(message)s")

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        print("error: DATABASE_URL is not set", file=sys.stderr)
        return 2
    connect = make_connect(dsn, allow_writable_role=args.allow_writable_role)
    try:
        connect().close()  # fail at start, with the reason, not on the first page
    except WritableRole as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except psycopg.Error as exc:
        first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        print(f"error: cannot reach the database: {first}", file=sys.stderr)
        return 2
    try:
        httpd = make_server(connect, args.host, args.port)
    except OSError as exc:
        print(f"error: cannot listen on {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 2
    port = httpd.server_address[1]
    shown = f"[{args.host}]" if ":" in args.host else args.host
    print(f"serving http://{shown}:{port}/  (read-only; Ctrl-C stops it)", file=sys.stderr)
    if args.host not in LOOPBACK:
        print(f"warning: listening on {args.host}, reachable from the network. There is no "
              "authentication and no TLS: anyone who can reach this port can read the whole "
              f"graph. Bind to {DEFAULT_HOST} unless that is what you want.", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
