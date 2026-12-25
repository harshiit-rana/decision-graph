# Security

TraceMind reads a GitHub repository into a local database and answers questions about it.
This page states what it trusts, what leaves your machine, what is exposed on the network,
and how to report a problem. Each statement names the code or configuration it describes.
They were checked against `main` on 2026-10-17. If one is wrong, that is a bug: report it.

## Reporting a vulnerability

Use GitHub's **private vulnerability reporting** on this repository (Security → Report a
vulnerability). Please don't open a public issue for anything exploitable. Private
reporting has to be enabled by the repository owner in Settings → Code security; until it
is, contact the owner through their GitHub profile and ask for a private channel.

## Trust boundaries

**Everything written in the ingested repository is untrusted**, including titles, bodies,
comments, commit messages, release notes and branch names. Anyone who can open an issue
can write it. It is treated as data wherever it goes.

| Where repository text goes | What protects it | Code |
|---|---|---|
| Your terminal (`dg query`, `dg ask`, `--mode attempts`) | Escape sequences (ANSI/OSC/CSI), other control characters and bidirectional overrides are removed before printing, so text can't create hidden hyperlinks, clear the screen or retitle the window | `render.safe`, `tests/test_terminal_safety.py` |
| The HTML report (`dg report`) | Every value is HTML-escaped. Diagrams render with Mermaid `securityLevel: "strict"`. The Mermaid script is pinned to one version **and** to its SHA-384 (Subresource Integrity), so a compromised CDN can't substitute it | `report._esc`, `report.MERMAID_SRI` |
| The JSON contract (`--format json`, `dg context`) | Repository text appears only in the fields named by `repository_text_fields` (`title`, `excerpt`, `body`), never inside a system-written sentence. Each object carrying such a field also carries `author_association` and `untrusted` (true unless OWNER, MEMBER or COLLABORATOR, and true when unknown). `--quotes maintainers` removes the text of every untrusted object and counts what it removed. **The labels are advisory**: a client model can still follow injected text, including a maintainer's, and GitHub records no association for commits or releases, so those are always untrusted | `contract.py` (`label_authors`, `suppress_untrusted`), `tests/test_contract.py`, `tests/test_author_standing.py` |
| An agent connected through `dg-mcp` (#139) | The same labelled fields as the JSON contract, in the same answers: no tool returns repository text outside `repository_text_fields`, every tool description says that text is data, and `--quotes maintainers` is an operator setting an agent cannot loosen. The server cannot write: it refuses to start on a role that can, opens read-only connections, and has no write tool. **TraceMind does not control the consuming agent**, which receives this text by design and may follow it | `mcp_server.py`, `tests/test_mcp_server.py` |
| A browser, through `dg serve` (#217) | Every string is HTML-escaped where it is written into the page; control and bidi characters are shown as `\u{...}`, not obeyed, and the verbatim JSON block is ASCII-escaped. A URL becomes a link only when it is `http(s)` with a host. The Content-Security-Policy is `default-src 'none'; style-src 'self'`: no script runs at all (so no Mermaid drawing), no inline style, nothing is fetched from anywhere but the server. Every page renders the same JSON documents as the CLI, so the contract's labels (`untrusted`, `author_association`) are shown beside the text | `web.py` (`esc`, `web_url`, `CSP`), `tests/test_web.py`, `WebPageTest` in `tests/test_adversarial_corpus.py` |
| The model behind `dg ask` | Instructions sit alone in a system message. Repository text arrives as JSON values in fields such as `untrusted_artifact_text`, with control and bidi characters stripped. **This reduces prompt injection; it does not prevent it.** The model's output is printed after the deterministic evidence trail and is itself terminal-sanitised. Checking the prose against the trail is #125 | `explain.py`, `tests/test_ask_boundary.py` |
| A mention in a PR body ("see #123") | A bare mention is an explicit `references` edge, and a Why answer can cross it into another thread's Decision. That Decision is real and its tier honest, but it is not the artifact's own reason, so a crafted mention could attach a legitimate Decision's authority to someone's own change. Each path says where it left the artifact's thread (`crosses_thread`) and each result its `scope`. **It labels the crossing; it does not yet change the answer** (#129) | `reasoning.Path.thread_crossing`, `tests/test_thread_scope.py` |
| The local clone (`files`, #148) | Bare and blob-less: no file in it is ever checked out, opened or run. Hooks point at a directory that doesn't exist; submodules and LFS filters are off. Paths are stored as data, decoded one-to-one (an undecodable byte becomes `\xNN`), and no path starts an answer unless a query names the `file` type | `gitclone.py` (`Clone._config`, `decode_path`), `retrieval.find_candidates`, `tests/test_file_changes.py` |
| The graph itself | Extraction is rule-based, and no model writes to the graph. Inferred edges pass a database gate (migration 0001). A stale or replayed payload can't overwrite newer state (#120). A NUL byte in repository text, which Postgres cannot store and which used to make the INSERT, and so the whole ingestion run, fail, is removed before storing, so a stranger cannot stop `dg ingest` with one (found by the adversarial corpus, #145) | `db.py`, `extractors.py` |

The adversarial bodies used by these tests are in `tests/fixtures/adversarial_bodies.json`.

## Database roles (#172)

A bug in `dg`, or a prompt-injected agent tool, should not be able to rewrite the evidence. Three
roles split the rights (`roles.py`):

| Role | Can | Used by |
|---|---|---|
| `dg_owner` (cannot log in) | Owns every object in `public`; migrations run as it | `dg init`, via `SET ROLE` |
| `dg_app` | SELECT, INSERT, UPDATE, DELETE and sequence USAGE. **Cannot** ALTER or DROP a table, trigger, constraint or the rubric function, TRUNCATE, create anything, or run a program through `COPY` | `dg ingest` |
| `dg_reader` | SELECT only | `dg query`, `context`, `report`, `status`, `ask`, `snapshot export` |

None of them is a superuser. Every migration applies from an empty database as `dg_owner`, which
CI checks, and CI also runs the whole test suite as `dg_app` and shows `dg_reader` refused a write.

- **A fresh install** gets the roles from `dg init`. **An existing install is never switched
  silently:** `dg init` prints `dg roles setup`, which saves a snapshot, moves ownership of the
  existing objects to `dg_owner` (no row changes) and writes `DG_APP_PASSWORD` and
  `DG_READER_PASSWORD` into `.env`. To undo it, delete those two lines: the superuser can do
  everything it could before. `dg doctor` shows who each surface connects as and warns while it is
  still a superuser.
- **What this does not do.** It limits what the connection `dg` opens can do. It does not hide the
  superuser from a process that can read the container's environment: `DATABASE_URL` there still
  names `postgres` (kept as `DG_ADMIN_URL`), because `dg init` and `dg snapshot import` need it. A
  tool that must not hold it, such as the MCP server (#139), has to be started with only the
  reader's DSN. A role can still read the whole graph, which is public repository content.
- **`dg snapshot import` and `dg init` stay on the superuser**: restoring needs
  `session_replication_role`, which only a superuser may set.

## What leaves your machine

| Destination | When | What is sent | Code |
|---|---|---|---|
| `api.github.com` | `dg init`, `dg doctor`, `dg ingest`, `dg-webhook` | Authenticated read requests for the target repository | `github.py` (`API_ROOT`), `cli._github` |
| Nvidia NIM (`integrate.api.nvidia.com`) | **Only** `dg ask` | The fields in README "Asking in English": your question, the traversal (references, titles, edge types, tiers), Decision facts, and up to 1,500 characters of each artifact body on the paths. Set `DG_ASK_SEND_BODIES=0` to leave out bodies | `explain.SENT_FIELDS`, `explain.get_client` |
| `github.com` (git over https) | `dg ingest`, the `files` resource (#148) | An **anonymous** git fetch of the target repository's commits and trees, never file contents (`--filter=blob:none`, `GIT_NO_LAZY_FETCH=1`). No token: TraceMind's GitHub token is never given to git, and git runs with no credential helper and no user or system config, so it can't pick one up. https only; the URL is built from the validated owner and name. The clone is bare, so nothing in it is checked out, and hooks, submodules and LFS filters are off | `gitclone.py` (`remote_url`, `Clone._config`, `Clone._env`) |
| `cdn.jsdelivr.net` | When **a browser opens** a saved report | A request for the Mermaid script; nothing from the graph | `report.MERMAID_CDN` |

Nothing else makes a network call. `dg query`, `dg context`, `dg report`, `dg status` and
`dg snapshot` read only your local database.

## Secrets

- **The GitHub token** lives in `.env` (git-ignored, `.gitignore` line 1), written by
  `dg init`. A public repository needs **no token scopes at all**: a classic token with
  nothing ticked, or a fine-grained read-only token (`.env.example`). `write_env` tries
  `chmod 600`. On a Windows bind mount that has no effect, so protect the project folder
  yourself.
- **The token is never logged.** It is sent only as an `Authorization` header set once on
  the HTTP client. `tests/test_secrets_not_logged.py` runs the success, retry and
  rate-limit paths with every logger at DEBUG and checks that no record contains the
  token, `Authorization` or `Bearer`.
- **Snapshots never contain secrets.** The database holds none, and `dg snapshot export`
  refuses if the configured token appears anywhere in the data (`snapshot.export`). A
  snapshot is still a full copy of the ingested repository's content, so treat one from a
  private repository as you would the repository.
- **The database password** is random, generated by `dg init` and stored in `.env` as
  `DG_DB_PASSWORD`. `dg doctor` fails while the public fallback `dg` is in use (#118).

## Network exposure

| Listener | Bound to | Notes | Code |
|---|---|---|---|
| PostgreSQL (published port) | `127.0.0.1:55434` by default | `DG_DB_BIND=0.0.0.0` exposes it deliberately. `dg` itself never uses this port; it talks to `db:5432` on the compose network. Commands connect as least-privilege roles once `dg roles setup` has run (see "Database roles" below) | `docker-compose.yml`, `roles.py` |
| `dg-webhook` | `127.0.0.1:8000` by default | Refuses to start without `GITHUB_WEBHOOK_SECRET`. Verifies the HMAC-SHA256 signature with `hmac.compare_digest` before parsing anything. Every bad signature gets the same 401. A `Content-Length` over 25 MB (GitHub's delivery limit) is a 413 before the body is read. It is `http.server`: single-threaded, **no TLS**, and not a production server. Every socket read and write times out after 10 seconds, so a client that connects and goes silent can't hold the one thread. `--host 0.0.0.0` exposes it to the network and logs a warning saying so. Run it behind a TLS-terminating reverse proxy on the same machine. A delivery is applied once: a repeat with the same delivery id and body is acknowledged and skipped (#164) | `webhook.py` (`DEFAULT_HOST`, `MAX_BODY_BYTES`, `_Handler.timeout`, `record_delivery`) |
| `dg serve` | `127.0.0.1:8765` by default | Read-only web pages over the whole graph, with **no authentication**: anyone who can reach the port can read everything ingested. Answers only when the `Host` header names the loopback address it is bound to (a site that rebinds its DNS name to 127.0.0.1 gets a 403). GET and HEAD only (anything else is a 405). Refuses to start on a database role that can write unless `--allow-writable-role`, and every connection has `default_transaction_read_only=on` and a 15 s statement timeout. Queries are capped at 500 characters and 20 manifest paths. `--host` anything else binds that interface and prints a warning; there is no TLS. The log records the method and path, not the query string | `web.py` (`DEFAULT_HOST`, `loopback_hosts`, `make_connect`), `tests/test_web.py` |

## Out of scope today

- **Per-user access control.** Anyone who can run `dg` or reach the database can read
  everything in it (ADR 0007, PRD §4).
- **Private repositories.** Ingesting one copies its content into the database and any
  snapshot. Treat them with the repository's own confidentiality.
- **Model behaviour.** `dg ask` output is a labelled paraphrase, not evidence. The evidence
  is the trail printed above it.
