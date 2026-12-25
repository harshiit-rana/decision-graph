"""`dg` — the single entry point.

This runs *inside* the container. The host-side wrapper (`dg.ps1`, `dg.bat`, `dg`) does
only what must happen on the host: confirm Docker is up, build the image once, and hand the
arguments here. Everything else — prompting, migrating, ingesting, querying — happens here,
so the logic exists once rather than three times in three shell dialects.

Two deliberate choices about configuration:

`DATABASE_URL` is **not** user-managed. It is a fixed property of the compose network and
compose injects it. Making people export it was never configuration; it was an
implementation detail leaking onto the host.

`GITHUB_TOKEN` and `TARGET_REPO` live in `.env` at the project root, which is bind-mounted.
They are read on every command, so they are set once and never exported again.
"""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

PROJECT_DIR = Path(os.environ.get("DG_PROJECT_DIR", "/work"))
ENV_FILE = PROJECT_DIR / ".env"

# ---------------------------------------------------------------------------
# Output. Plain, aligned, and honest about severity — a health check that renders
# everything the same colour is a health check nobody reads.
# ---------------------------------------------------------------------------

_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def bold(t: str) -> str:
    return _c("1", t)


def dim(t: str) -> str:
    return _c("2", t)


def green(t: str) -> str:
    return _c("32", t)


def yellow(t: str) -> str:
    return _c("33", t)


def red(t: str) -> str:
    return _c("31", t)


def cyan(t: str) -> str:
    return _c("36", t)


def heading(text: str) -> None:
    print(f"\n{bold(text)}")
    print(dim("─" * len(text)))


def step(n: int, total: int, text: str) -> None:
    print(f"\n{cyan(f'[{n}/{total}]')} {bold(text)}")


PASS, WARN, FAIL = "pass", "warn", "fail"
_MARK = {PASS: green("  ok  "), WARN: yellow(" warn "), FAIL: red(" FAIL ")}


def check(state: str, label: str, detail: str = "", fix: str = "") -> str:
    print(f"{_MARK[state]} {label}")
    if detail:
        print(f"        {dim(detail)}")
    if fix:
        print(f"        {yellow('→')} {fix}")
    return state


# ---------------------------------------------------------------------------
# .env
# ---------------------------------------------------------------------------


def read_env() -> dict[str, str]:
    """Parse .env. Deliberately minimal — KEY=value, `#` comments, optional quotes."""
    values: dict[str, str] = {}
    if not ENV_FILE.exists():
        return values
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def load_env_into_os() -> dict[str, str]:
    """Apply .env to the process. Real environment variables win, so a one-off
    `-e GITHUB_TOKEN=…` can still override the file without editing it."""
    values = read_env()
    for key, val in values.items():
        os.environ.setdefault(key, val)
    return values


def write_env(values: dict[str, str]) -> None:
    """Write `values` into .env, keeping every key already there that `values` omits.

    It used to write only what it was given, so `dg init --reconfigure` silently deleted
    NVIDIA_API_KEY, DG_NLP_MODEL, and anything else it did not ask about.
    """
    values = {**read_env(), **values}
    lines = [
        "# decision-graph configuration.",
        "# Read automatically by every `dg` command — never export these by hand.",
        "#",
        "# DATABASE_URL is deliberately absent: it is a property of the Docker network",
        "# and is injected by docker-compose.yml. Setting it here would be ignored.",
        "",
    ]
    for key, val in values.items():
        lines.append(f"{key}={val}")
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        ENV_FILE.chmod(0o600)  # it holds a token
    except OSError:
        pass  # bind-mounted from Windows; permissions are not ours to set


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def admin_dsn() -> str:
    """The superuser DSN compose injected, however `DATABASE_URL` has been rewritten since.

    Each command's `DATABASE_URL` is replaced by the least-privilege role it needs (#172), so
    the original is kept in `DG_ADMIN_URL`. A command that needs the superuser (setup, restore)
    reads it here.
    """
    from . import roles

    return os.environ.get(roles.ADMIN_ENV) or os.environ.get("DATABASE_URL", "")


def use_role_dsn(command: str | None, action: str | None = None) -> None:
    """Point `DATABASE_URL` at the role `command` needs, when the roles are set up.

    With no role passwords in `.env` this changes nothing, so an existing install keeps
    connecting exactly as it did until its owner runs `dg roles setup`.
    """
    from . import roles

    admin = admin_dsn()
    if not admin:
        return
    os.environ[roles.ADMIN_ENV] = admin
    os.environ["DATABASE_URL"] = roles.dsn_for(admin, roles.role_for(command, action), dict(os.environ))


def _env_writer(values: dict[str, str]):
    """Write `values` to .env and return a function that puts the old file back."""
    previous = ENV_FILE.read_text(encoding="utf-8") if ENV_FILE.exists() else None
    write_env(values)

    def undo() -> None:
        if previous is None:
            ENV_FILE.unlink(missing_ok=True)
        else:
            ENV_FILE.write_text(previous, encoding="utf-8")

    return undo


def _connect(dsn: str | None = None):
    from . import db

    dsn = dsn or os.environ.get("DATABASE_URL", "")
    if not dsn:
        raise RuntimeError("DATABASE_URL is not set — is this running through `dg`?")
    return db.connect(dsn)


def explain_db_error(exc: Exception) -> tuple[str, str]:
    """Translate a psycopg connection failure into something actionable.

    The raw text ("failed to resolve host 'db'", "Connection refused") describes the
    Docker network, which is an implementation detail the reader did not choose and
    cannot act on. Every one of these means the same thing in practice: the database
    container is not up yet.
    """
    text = str(exc).lower()
    if "resolve host" in text or "name resolution" in text:
        return (
            "the database container is not running",
            "run `dg init` — it starts the database and waits for it to be ready",
        )
    if "connection refused" in text or "could not connect" in text:
        return (
            "the database is starting but not accepting connections yet",
            "wait a few seconds and retry; if it persists, run `dg doctor`",
        )
    if "authentication" in text or "password" in text:
        # Never advise `docker compose down -v` here. It deletes the graph to fix what is
        # only a mismatch between two copies of a password (#118).
        return (
            "the database's password and DG_DB_PASSWORD in .env disagree — no data is lost",
            "set the database to match .env: docker compose exec db psql -U postgres -c "
            "\"ALTER ROLE postgres PASSWORD '<DG_DB_PASSWORD from .env>'\"",
        )
    if "does not exist" in text and "database" in text:
        return ("the database has not been created", "run `dg init`")
    return (str(exc).strip().splitlines()[0], "run `dg doctor`")


# The password docker-compose.yml falls back to. It is printed in a public repository, so a
# database still using it is protected by nothing except the network binding.
DEFAULT_DB_PASSWORD = "dg"


def uses_default_db_password(dsn: str) -> bool:
    """True when `dsn` is the compose-managed database still on the published password.

    Only the compose database (host `db`) is ours to change. A DATABASE_URL pointing
    anywhere else belongs to whoever set it, and rotating its superuser password would be
    a surprise, not a fix.
    """
    parts = urlsplit(dsn)
    return parts.hostname == "db" and parts.password == DEFAULT_DB_PASSWORD


def rotate_db_password(conn) -> str:
    """Give the connected role a random password and record it in .env — or do neither.

    ALTER ROLE is transactional, so the database change commits only once .env holds the
    new value, and .env is restored if the commit fails. Ending with the database on one
    password and .env on another is the lockout this ordering exists to prevent. It is
    recoverable even so: see explain_db_error.
    """
    from psycopg import sql

    new = secrets.token_urlsafe(24)  # [A-Za-z0-9_-]: safe in a DSN and in compose's .env
    previous = ENV_FILE.read_text(encoding="utf-8") if ENV_FILE.exists() else None
    conn.rollback()
    conn.execute(sql.SQL("ALTER ROLE CURRENT_USER PASSWORD {}").format(sql.Literal(new)))
    try:
        write_env({"DG_DB_PASSWORD": new})
    except BaseException:
        conn.rollback()
        raise
    try:
        conn.commit()
    except BaseException:
        if previous is None:
            ENV_FILE.unlink(missing_ok=True)
        else:
            ENV_FILE.write_text(previous, encoding="utf-8")
        raise
    return new


def _github(token: str, path: str) -> tuple[int, dict | list | None]:
    import httpx

    try:
        r = httpx.get(
            f"https://api.github.com{path}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
            },
            timeout=15,
        )
    except httpx.HTTPError as exc:
        return 0, {"message": str(exc)}
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, None


def _prompt(label: str, *, default: str = "", secret: bool = False) -> str:
    if not sys.stdin.isatty():
        raise RuntimeError(
            f"{label} is needed but there is no terminal to ask on. "
            f"Set it in .env, or re-run `dg init` from an interactive shell."
        )
    suffix = f" [{default}]" if default else ""
    if secret:
        import getpass

        val = getpass.getpass(f"  {label}{suffix}: ").strip()
    else:
        val = input(f"  {label}{suffix}: ").strip()
    return val or default


# ---------------------------------------------------------------------------
# dg init
# ---------------------------------------------------------------------------


def _prepare_roles(conn, *, populated: bool) -> str | None:
    """Make sure the least-privilege roles exist where they safely can, and say which role the
    migrations should run as (None: as the connected superuser, exactly as before).

    - A database with no graph yet, or a graph with no data in it, gets the roles now: there is
      nothing to lose by giving the schema an owner.
    - A populated database that predates the roles is never switched here. Moving its objects to
      another owner is the change #172 says the owner confirms, so init prints the command and
      carries on as it always did.
    """
    from . import roles

    if not roles.is_superuser(conn):
        print(dim("        connected as a non-superuser; leaving database roles alone"))
        return None
    env = read_env()
    state = roles.schema_owner_state(conn)
    if not (roles.configured(env) and roles.roles_exist(conn)):
        if populated:
            print(yellow("        the graph still connects as the database superuser"))
            print(f"        {yellow('→')} run `dg roles setup` to switch to least-privilege roles "
                  "(it saves a snapshot first)")
            return None
        roles.provision(conn, _env_writer, existing_env=env)
        print("        created least-privilege roles dg_owner, dg_app, dg_reader")
        print(dim("        their passwords are in .env as DG_APP_PASSWORD and DG_READER_PASSWORD"))
        if state == "legacy":
            roles.adopt(conn)
            conn.commit()
        return roles.OWNER
    if state == "legacy":
        # The roles exist but the schema was built before them (or `dg roles setup` stopped
        # half way). Migrating as the owner would fail on tables it doesn't own.
        print(yellow("        schema objects are still owned by the superuser"))
        print(f"        {yellow('→')} run `dg roles setup` to finish switching")
        return None
    return roles.OWNER


def cmd_roles(args: argparse.Namespace) -> int:
    """`dg roles setup | status`: least-privilege database roles (#172)."""
    from . import roles, snapshot

    conn = _connect(admin_dsn())
    if not roles.is_superuser(conn):
        print(red("error: `dg roles` needs the database superuser, which this connection is not"),
              file=sys.stderr)
        return 2

    if args.action == "status":
        state = roles.schema_owner_state(conn)
        env = read_env()
        print(f"roles in the database : {'yes' if roles.roles_exist(conn) else 'no'}")
        print(f"passwords in .env     : {'yes' if roles.configured(env) else 'no'}")
        print(f"schema ownership      : {state}")
        return 0

    populated = snapshot.is_populated(conn)
    if populated and not args.skip_snapshot:
        path = snapshot.default_path(PROJECT_DIR, "pre-roles")
        print(f"saving a snapshot first: {cyan(str(path))}")
        try:
            snapshot.export(conn, path, project_dir=PROJECT_DIR)
        except Exception as exc:
            print(red(f"could not snapshot the database: {exc}"), file=sys.stderr)
            print(f"{yellow('→')} nothing was changed. Fix the cause, or re-run with --skip-snapshot "
                  "if you have a backup", file=sys.stderr)
            return 1
    try:
        roles.provision(conn, _env_writer, existing_env=read_env())
        moved = roles.adopt(conn)
        conn.commit()
    except Exception as exc:
        conn.rollback()
        print(red(f"could not set up the roles: {exc}"), file=sys.stderr)
        return 1
    print(green("least-privilege roles are set up"))
    print(f"  moved to dg_owner: {moved['relations']} tables/views/sequences, "
          f"{moved['functions']} functions, {moved['types']} types")
    print("  ingest now connects as dg_app; query, report, status, context and ask as dg_reader")
    print(dim("  to undo: delete DG_APP_PASSWORD and DG_READER_PASSWORD from .env. The superuser"))
    print(dim("  can do everything it could before, and no data was changed."))
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    total = 4
    print(bold("\ndecision-graph setup"))
    print(dim("Four steps. Nothing is installed on your machine — it all runs in Docker."))

    existing = read_env()

    # --- 1. database -------------------------------------------------------
    step(1, total, "Database")
    dsn = admin_dsn()
    try:
        conn = _connect(dsn)
        server = conn.execute("SELECT version() AS v").fetchone()["v"].split(",")[0]
        print(f"        connected — {dim(server)}")
    except Exception as exc:
        why, fix = explain_db_error(exc)
        print(red(f"        cannot reach the database: {why}"))
        print(f"        {yellow('→')} {fix}")
        return 1

    if uses_default_db_password(dsn):
        try:
            rotate_db_password(conn)
        except Exception as exc:
            print(red(f"        could not replace the default database password: {exc}"))
            print(f"        {yellow('→')} nothing was changed; re-run `dg init`")
            return 1
        print("        replaced the published default password with a random one")
        print(dim("        stored in .env as DG_DB_PASSWORD; your data is untouched"))

    # --- 2. GitHub token ---------------------------------------------------
    step(2, total, "GitHub token")
    # Report where a value actually came from. Saying ".env" for something passed in the
    # environment sends people to edit a file that is not the one in effect.
    token = os.environ.get("GITHUB_TOKEN", "") or existing.get("GITHUB_TOKEN", "")
    token_src = ".env" if existing.get("GITHUB_TOKEN") == token and token else "the environment"

    if token and not args.reconfigure:
        code, _ = _github(token, "/user")
        if code == 200:
            print(f"        using the token from {token_src} {green('(valid)')}")
        else:
            print(yellow(f"        the token from {token_src} was rejected — asking again"))
            token = ""

    if not token or args.reconfigure:
        print(dim("        A token is required: unauthenticated GitHub allows 60 requests"))
        print(dim("        per hour, which cannot finish a backfill. Public repos need no"))
        print(dim("        scopes at all — a classic token with nothing ticked works."))
        print(dim("        Create one: https://github.com/settings/tokens"))
        print()
        while True:
            token = _prompt("GITHUB_TOKEN", secret=True)
            if not token:
                print(red("        a token is required to continue"))
                continue
            code, body = _github(token, "/user")
            if code == 200 and isinstance(body, dict):
                print(f"        {green('valid')} — authenticated as {bold(body.get('login', '?'))}")
                break
            if code == 401:
                print(red("        GitHub rejected that token (401). Check it and retry."))
            else:
                msg = body.get("message") if isinstance(body, dict) else code
                print(red(f"        could not verify the token: {msg}"))

    # --- 3. target repo ----------------------------------------------------
    step(3, total, "Target repository")
    repo = os.environ.get("TARGET_REPO", "") or existing.get("TARGET_REPO", "")

    if not repo or args.reconfigure:
        print(dim("        The repository to ingest. This is the default for `dg ingest`;"))
        print(dim("        you can always override it with `dg ingest --repo owner/name`."))
        print()
        while True:
            repo = _prompt("TARGET_REPO", default=repo or "pallets/flask")
            if "/" not in repo:
                print(red("        expected the form owner/name"))
                continue
            code, body = _github(token, f"/repos/{repo}")
            if code == 200 and isinstance(body, dict):
                print(f"        {green('found')} — {bold(repo)}, {body.get('stargazers_count', 0)} stars")
                break
            if code == 404:
                print(red(f"        GitHub has no repository {repo} visible to this token"))
            else:
                print(red(f"        could not reach GitHub (HTTP {code})"))
    else:
        repo_src = ".env" if existing.get("TARGET_REPO") == repo else "the environment"
        print(f"        using {bold(repo)} from {repo_src}")

    write_env(
        {
            "GITHUB_TOKEN": token,
            "TARGET_REPO": repo,
            "BACKFILL_MONTHS": existing.get("BACKFILL_MONTHS", "12"),
        }
    )
    print(f"        wrote {cyan('.env')}")

    # --- 4. migrations -----------------------------------------------------
    step(4, total, "Schema")
    from . import migrate, roles, snapshot

    # A migration over real data is the one step here that changes the graph, so the graph
    # is saved first (#122). If the snapshot fails, the migration doesn't run.
    try:
        outstanding = migrate.pending(conn)
        if outstanding and snapshot.is_populated(conn) and not args.skip_snapshot:
            path = snapshot.default_path(PROJECT_DIR, "pre-migrate")
            print(f"        {len(outstanding)} migration(s) to apply to a populated database;")
            print(f"        saving a snapshot first: {cyan(str(path))}")
            snapshot.export(conn, path, project_dir=PROJECT_DIR)
    except Exception as exc:
        print(red(f"        could not snapshot the database before migrating: {exc}"))
        print(f"        {yellow('→')} nothing was migrated. Fix the cause, or re-run with "
              "--skip-snapshot if you have a backup")
        return 1

    try:
        migrate_role = _prepare_roles(conn, populated=snapshot.is_populated(conn))
        result = migrate.apply_all(conn, role=migrate_role)
        if migrate_role:
            roles.grant_existing(conn)
            conn.commit()
    except Exception as exc:
        conn.rollback()
        print(red(f"        migration failed: {exc}"))
        return 1

    if result.applied:
        print(f"        applied {len(result.applied)}: {dim(', '.join(result.applied))}")
    if result.adopted:
        print(f"        adopted {len(result.adopted)} already present in this database")
    if result.up_to_date:
        print(f"        {green('already up to date')} — {len(result.skipped)} migrations")
    if result.changed:
        print(yellow(f"        {len(result.changed)} applied migration(s) have since changed:"))
        for name in result.changed:
            print(yellow(f"          {name}"))
        print(dim("        the database and the repository no longer agree on these"))

    conn.close()

    print(bold("\nReady.\n"))
    print("  Next:")
    # Pad the plain text, then colour — colouring first makes ljust count escape bytes
    # and the column drifts by exactly the width of the ANSI codes.
    nxt = [
        ("dg doctor", "check everything is healthy"),
        (f"dg ingest --repo {repo}", "pull the last 12 months of history"),
        ("dg status", "see what was ingested"),
        ('dg query "send_file" --mode why', "ask the graph a question"),
    ]
    width = max(len(cmd) for cmd, _ in nxt)
    for cmd, why in nxt:
        print(f"    {cyan(cmd)}{' ' * (width - len(cmd))}   {dim(why)}")
    print()
    print(dim("  Ingestion is the slow step — expect roughly 2 API requests per pull"))
    print(dim("  request. If it stops on the rate limit, just run it again; it resumes."))
    print()
    return 0


# ---------------------------------------------------------------------------
# dg doctor
# ---------------------------------------------------------------------------


def cmd_menu(args: argparse.Namespace) -> int:
    from . import menu

    return menu.run(args)


def cmd_doctor(args: argparse.Namespace) -> int:
    heading("Environment")
    states: list[str] = []

    states.append(
        check(PASS, f"Python {sys.version_info.major}.{sys.version_info.minor} in container")
    )

    if shutil.which("psql"):
        states.append(check(PASS, "psql available in container"))
    else:
        states.append(
            check(WARN, "psql not in the image", fix="only needed for manual SQL; `dg status` does not use it")
        )

    heading("Configuration")
    if ENV_FILE.exists():
        states.append(check(PASS, ".env found", str(ENV_FILE)))
    else:
        states.append(
            check(FAIL, ".env is missing", f"expected at {ENV_FILE}", "run `dg init`")
        )

    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("TARGET_REPO", "")

    if not token:
        states.append(check(FAIL, "GITHUB_TOKEN not set", fix="run `dg init`"))
    else:
        code, body = _github(token, "/user")
        if code == 200 and isinstance(body, dict):
            states.append(check(PASS, "GitHub token valid", f"authenticated as {body.get('login')}"))
            rc, rate = _github(token, "/rate_limit")
            if rc == 200 and isinstance(rate, dict):
                core = rate.get("resources", {}).get("core", {})
                remaining, limit = core.get("remaining", 0), core.get("limit", 0)
                if remaining < 200:
                    states.append(
                        check(
                            WARN,
                            f"rate limit low — {remaining}/{limit} left",
                            fix="ingestion will stop cleanly and resume next run",
                        )
                    )
                else:
                    states.append(check(PASS, f"rate limit — {remaining}/{limit} remaining"))
        elif code == 401:
            states.append(
                check(FAIL, "GitHub rejected the token (401)", fix="run `dg init --reconfigure`")
            )
        else:
            states.append(
                check(
                    FAIL,
                    "cannot reach the GitHub API",
                    f"HTTP {code}",
                    "check your network or proxy, then retry",
                )
            )

    if repo:
        states.append(check(PASS, f"target repo — {repo}"))
    else:
        states.append(check(WARN, "TARGET_REPO not set", fix="pass `--repo owner/name` per command"))

    # `dg ask` is optional, so both of these warn rather than fail — but they warn HERE,
    # rather than exiting after the user has typed a question, which is where the menu's
    # sixth option used to deliver the news (issue #65).
    try:
        import openai  # noqa: F401

        states.append(check(PASS, "openai package available (for `dg ask`)"))
    except ImportError:
        states.append(
            check(
                WARN,
                "openai not installed — `dg ask` unavailable",
                fix="run `dg rebuild`, or outside Docker: pip install 'decision-graph[nlp]'",
            )
        )
    if os.environ.get("NVIDIA_API_KEY"):
        states.append(check(PASS, "NVIDIA_API_KEY set (for `dg ask`)"))
    else:
        states.append(
            check(
                WARN,
                "NVIDIA_API_KEY not set — `dg ask` unavailable",
                "every other command works without it",
                "add it to .env; get one at https://build.nvidia.com",
            )
        )

    heading("Database")
    dsn = os.environ.get("DATABASE_URL", "")
    if not dsn:
        states.append(
            check(
                FAIL,
                "DATABASE_URL not set",
                "compose should inject this",
                "run through `dg`, not `python -m` directly",
            )
        )
        return _verdict(states)

    try:
        conn = _connect(dsn)
    except Exception as exc:
        why, fix = explain_db_error(exc)
        states.append(check(FAIL, "database unreachable", why, fix))
        return _verdict(states)

    states.append(check(PASS, "database reachable"))

    if uses_default_db_password(dsn):
        states.append(
            check(
                FAIL,
                "database still uses the published default password",
                "anyone who can reach its port can log in as superuser and rewrite the graph",
                "run `dg init` — it sets a random password and keeps your data",
            )
        )
    elif urlsplit(dsn).hostname == "db":
        states.append(check(PASS, "database password is not the published default"))

    from . import migrate, roles

    env = dict(os.environ)
    for row in roles.surface_report(dsn, env, _connect):
        label = f"{row['surface']} connects as {row['user'] or '?'}"
        if row["error"]:
            states.append(check(FAIL, f"{label}: cannot connect", row["error"], "run `dg roles setup`"))
        elif row["superuser"] and roles.configured(env):
            states.append(check(
                FAIL, f"{label}, a superuser, although the roles are set up",
                "DATABASE_URL or the role passwords are overridden", "unset the override, or re-run `dg roles setup`"))
        elif row["superuser"]:
            states.append(check(
                WARN, f"{label}, a superuser",
                "a bug here could rewrite the evidence or drop the rubric", "run `dg roles setup`"))
        else:
            states.append(check(PASS, f"{label}, not a superuser"))

    try:
        outstanding = migrate.pending(conn)
        if outstanding:
            states.append(
                check(
                    FAIL,
                    f"{len(outstanding)} migration(s) not applied",
                    ", ".join(outstanding),
                    "run `dg init` — it is safe to re-run",
                )
            )
        else:
            states.append(check(PASS, "schema up to date"))
    except Exception as exc:
        states.append(check(FAIL, "could not read the migration ledger", str(exc), "run `dg init`"))

    heading("Data")
    try:
        latest = last_runs(conn)["latest"]
        if latest and latest["status"] != "succeeded":
            states.append(check(
                WARN, "the last ingestion run failed", (latest["error"] or "")[:120],
                "re-run `dg ingest`; it resumes from the cursor"))
    except Exception:
        conn.rollback()
    try:
        nodes = conn.execute("SELECT count(*) AS n FROM node").fetchone()["n"]
        if nodes:
            states.append(check(PASS, f"{nodes:,} nodes ingested"))
        else:
            states.append(
                check(WARN, "the graph is empty", fix=f"run `dg ingest{f' --repo {repo}' if repo else ''}`")
            )
    except Exception:
        states.append(check(WARN, "no graph tables yet", fix="run `dg init`"))

    conn.close()
    return _verdict(states)


def age_text(delta) -> str:
    """`3 h 12 min ago`, for how stale the graph is."""
    seconds = max(int(delta.total_seconds()), 0)
    if seconds < 90:
        return "just now"
    minutes = seconds // 60
    if minutes < 120:
        return f"{minutes} min ago"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes} min ago"
    return f"{hours // 24} days ago"


def last_runs(conn) -> dict:
    """The newest ingestion run and the newest successful one, for `dg status` and `dg doctor`.

    `requests` exists from migration 0017; an older database reports None for it rather than failing.
    """
    has_requests = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'ingestion_run' AND column_name = 'requests') AS e"
    ).fetchone()["e"]
    cols = "status, started_at, finished_at, error, " + ("requests" if has_requests else "NULL::int AS requests")
    latest = conn.execute(f"SELECT {cols} FROM ingestion_run ORDER BY id DESC LIMIT 1").fetchone()
    success = conn.execute(
        "SELECT max(finished_at) AS t FROM ingestion_run WHERE status = 'succeeded'"
    ).fetchone()["t"]
    return {"latest": latest, "last_success": success}


def webhook_backlog(conn) -> list[dict] | None:
    """Per repository: webhook deliveries applied but not yet post-processed (#162, migration 0018).

    None when the database predates 0018 or no delivery has been recorded for any repository, so
    `dg status` says nothing about a receiver nobody runs rather than claiming "none pending".
    """
    tracked = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_name = 'webhook_delivery' AND column_name = 'postprocessed_at') AS e"
    ).fetchone()["e"]
    if not tracked:
        return None
    rows = conn.execute(
        """
        SELECT r.external_id AS repo,
               count(*) AS recorded,
               count(*) FILTER (WHERE d.postprocessed_at IS NULL) AS pending,
               min(d.received_at) FILTER (WHERE d.postprocessed_at IS NULL) AS oldest
        FROM webhook_delivery d
        JOIN node r ON r.id = d.repo_node_id
        GROUP BY r.external_id
        ORDER BY r.external_id
        """
    ).fetchall()
    return [dict(r) for r in rows] or None


def _webhook_lines(backlog: list[dict]) -> list[str]:
    from .webhook import POSTPROCESS_SECONDS

    lines = []
    for b in backlog:
        if b["pending"]:
            since = b["oldest"].astimezone(timezone.utc)
            lines.append(f"  {b['repo']}  {yellow(str(b['pending']))} applied, post-processing "
                         f"pending since {since:%Y-%m-%d %H:%M} UTC")
            lines.append(dim("    no Decision or evidence tier from them yet. The receiver runs the "
                             f"pass about {POSTPROCESS_SECONDS:.0f}s after a delivery; any "
                             "`dg ingest` of this repository runs it too"))
        else:
            recorded = b["recorded"]
            lines.append(f"  {b['repo']}  {green('none pending')}  "
                         + dim(f"({recorded} recorded deliveries, all post-processed)"))
    return lines


def file_ingestion(conn) -> list[dict] | None:
    """Per repository: what the file pass (#148) has read, and its last reconciliation.

    None when the database predates migration 0020 or no pass has run, so `dg status` says nothing
    about a resource that was never ingested rather than "0 files".
    """
    if conn.execute("SELECT to_regclass('public.file_ingestion_pass') IS NULL AS missing").fetchone()["missing"]:
        return None
    rows = conn.execute(
        """
        SELECT r.external_id AS repo, p.*,
               (SELECT count(*) FROM node n WHERE n.repo_node_id = r.id AND n.node_type = 'file') AS files,
               (SELECT count(*) FROM edge e JOIN node s ON s.id = e.src_node_id
                 WHERE s.repo_node_id = r.id AND e.edge_type = 'modifies'
                   AND e.valid_to IS NULL AND e.retracted_at IS NULL) AS changes,
               (SELECT count(*) FROM edge e JOIN node s ON s.id = e.src_node_id
                 WHERE s.repo_node_id = r.id AND e.edge_type::text = 'renamed_from'
                   AND e.valid_to IS NULL AND e.retracted_at IS NULL) AS renames,
               (SELECT count(*) FROM node n WHERE n.repo_node_id = r.id AND n.node_type = 'commit') AS commits,
               (SELECT count(*) FROM commit_files cf JOIN node n ON n.id = cf.commit_node_id
                 WHERE n.repo_node_id = r.id AND cf.outcome = 'extracted') AS commits_read
          FROM (SELECT DISTINCT ON (repo_node_id) * FROM file_ingestion_pass
                 ORDER BY repo_node_id, id DESC) p
          JOIN node r ON r.id = p.repo_node_id
         ORDER BY r.external_id
        """
    ).fetchall()
    return [dict(r) for r in rows] or None


def _file_lines(passes: list[dict]) -> list[str]:
    lines = []
    for p in passes:
        lines.append(f"  {p['repo']}  {p['files']} files, {p['changes']} file changes  "
                     + dim(f"({p['commits_read']} of {p['commits']} commits read)"))
        when = p["finished_at"] or p["started_at"]
        stamp = f"{when.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC"
        if p["outcome"] != "ok":
            lines.append(f"    last pass {stamp}: {yellow('failed')}: {p['error']}")
            continue
        unexplained = p["clone_only_in_window"] - p["clone_only_after_last_poll"]
        recon = (f"{p['not_in_clone']} graph commits not in the clone, "
                 f"{p['clone_only_in_window']} clone commits in the window not in the graph")
        if p["clone_only_after_last_poll"]:
            recon += f" ({p['clone_only_after_last_poll']} newer than the last commits poll)"
        mark = green("0 unexplained") if not unexplained else yellow(f"{unexplained} unexplained")
        lines.append(f"    last pass {stamp}: {recon}; {mark}")
        if p["not_in_clone"]:
            lines.append(dim("    a commit in the graph but not the clone is usually on a force-pushed or "
                             "deleted PR branch; it is retried every pass"))
        # #149. .get(): a pass recorded before migration 0022 has no rename columns.
        ambiguous = p.get("renames_ambiguous") or 0
        renames = f"    renames: {p['renames']} followed (identical content only)"
        if ambiguous:
            renames += f"; {ambiguous} not linked because the same content was moved more than once"
        lines.append(renames)
    return lines


def _verdict(states: list[str]) -> int:
    fails = states.count(FAIL)
    warns = states.count(WARN)
    print()
    if fails:
        print(red(bold(f"{fails} problem(s) need fixing.")) + dim(f"  ({warns} warning(s))"))
        return 1
    if warns:
        print(yellow(bold(f"Healthy, with {warns} warning(s).")))
        return 0
    print(green(bold("All checks passed.")))
    return 0


# ---------------------------------------------------------------------------
# dg status
# ---------------------------------------------------------------------------


def _confirmed_current(checked, watermark) -> bool | None:
    """Was this cursor polled after its own newest artifact?

    None when the question cannot be answered: either timestamp missing, or the two not
    comparable. Both columns are `timestamptz` so psycopg returns them aware and a mix
    should not arise -- but `dg status` is the command you run when something is already
    wrong, and a TypeError here would replace the diagnosis with a traceback (the shape of
    issue #82). None is the conservative answer: it warns rather than claiming current.
    """
    if checked is None or watermark is None:
        return None
    try:
        return checked > watermark
    except TypeError:
        return None


def _cursor_lines(cursors: list) -> list[str]:
    """Render the ingestion_cursor rows. Split out from cmd_status so the two things
    that were wrong here can be tested without a database (issue #47).

    Grouped by repository, because ordering by resource alone turns two ingested repos
    into pairs of identically-labelled rows with different watermarks, and nothing on
    screen says which row is which. The repo header is omitted for a single repository:
    the Repositories section above has already named it, and repeating it there would be
    noise for the common case.

    The footer was the same failure one line further down (issue #92). It read "a watermark
    short of today means there is more to fetch", which is a cause the row cannot support: a
    watermark is the newest artifact *seen*, and it sits short of today whenever the
    repository has simply been quiet. flask published no release between February and
    September, so `releases up to 2026-02-19` was complete, and the line sent readers to
    re-run a full ingest to fetch nothing. `updated_at` is what separates the two -- it is
    written on every poll, not only when the watermark advances, so a cursor checked after
    its own watermark is one GitHub was asked about and had nothing newer for.

    `phase` is printed for commits alone. It is owned by COMMITTED_DESC, the only strategy
    that pages backwards and therefore the only one with a transition to make. It used to
    hold its 'backfill' default forever for every other resource, whatever the true state
    was — which does not merely fail to inform, it misleads, and is how the recall audit
    came to cite `issues phase=backfill` as evidence of a stalled backfill that had in fact
    completed. Migration 0012 stores NULL there instead, so the suppression below and the
    stored value now agree rather than the display having to paper over the data.
    """
    from .cursors import RESOURCE_STRATEGY, Strategy

    lines: list[str] = []
    multi = len({c["repo"] for c in cursors}) > 1
    shown_repo = None
    phased = False
    unconfirmed = False
    for c in cursors:
        if multi and c["repo"] != shown_repo:
            lines.append(f"  {bold(c['repo'])}")
            shown_repo = c["repo"]
        indent = "    " if multi else "  "
        wm = f"{c['steady_watermark']:%Y-%m-%d}" if c["steady_watermark"] else "—"
        # Two gates on purpose. RESOURCE_STRATEGY is the authority; NULL is what 0012
        # writes for the rest. Either would do today, but keeping both means neither a
        # database still short of 0012 nor a future strategy can put a meaningless phase
        # back on screen.
        if RESOURCE_STRATEGY.get(c["resource"]) is Strategy.COMMITTED_DESC and c["phase"]:
            phase, phased = c["phase"], True
        else:
            phase = ""
        checked = c.get("updated_at")
        # A cursor polled after its own newest artifact was confirmed current at that
        # moment. One polled before it -- never advanced, or not reached because the run
        # stopped at the rate-limit floor -- has not been, and must not claim it was.
        confirmed = _confirmed_current(checked, c["steady_watermark"])
        if confirmed:
            note = f"  checked {checked:%Y-%m-%d}"
        elif checked is None:
            note = "  never checked"
            unconfirmed = True
        elif confirmed is None:
            note = f"  checked {checked:%Y-%m-%d}, not confirmed current"
            unconfirmed = True
        else:
            note = f"  checked {checked:%Y-%m-%d}, before this watermark"
            unconfirmed = True
        lines.append(f"{indent}{c['resource']:<10} {phase:<9} up to {wm}{dim(note)}")

    # Deliberately avoids repeating the phrase "up to": the resource rows are formatted
    # with it, and the test that counts those rows matches on it.
    lines.append(dim("\n  A watermark is the newest artifact seen; `checked` is when GitHub"))
    lines.append(dim("  last confirmed there was nothing newer. A gap between them is the"))
    lines.append(dim("  repository being quiet, not work left to fetch. Re-run `dg ingest`"))
    lines.append(dim("  to advance it."))
    if unconfirmed:
        lines.append(dim("  A resource whose `checked` is not past its watermark was not"))
        lines.append(dim("  confirmed current — that one may genuinely have more to fetch."))
    if multi:
        lines.append(dim("  `dg ingest` reads TARGET_REPO, so it advances that repository only."))
    if phased:
        lines.append(dim("  backfill/steady applies to commits alone: they page backwards and"))
        lines.append(dim("  have a floor to reach. The rest walk forward from the watermark."))
    return lines


def cmd_status(args: argparse.Namespace) -> int:
    try:
        conn = _connect()
    except Exception as exc:
        why, fix = explain_db_error(exc)
        print(red(f"Cannot reach the database: {why}"))
        print(f"{yellow('→')} {fix}")
        return 1

    try:
        conn.execute("SELECT 1 FROM node LIMIT 1")
    except Exception:
        conn.rollback()
        print(yellow("No schema yet.") + " Run `dg init`.")
        conn.close()
        return 1

    repos = conn.execute(
        """
        SELECT r.id, r.external_id AS name,
               (SELECT count(*) FROM node n WHERE n.repo_node_id = r.id) AS nodes
        FROM node r WHERE r.node_type = 'repository' ORDER BY r.external_id
        """
    ).fetchall()

    if not repos:
        print(yellow("Nothing ingested yet.") + " Run `dg ingest --repo owner/name`.")
        conn.close()
        return 0

    heading("Repositories")
    for r in repos:
        artifacts = f"{r['nodes']:,} artifacts"
        print(f"  {bold(r['name'])}  {dim(artifacts)}")
    # People carry no repo_node_id — a GitHub account is not owned by a repository — so
    # the per-repo counts deliberately do not sum to the total below. Say so, rather than
    # printing two numbers that look like they should reconcile and don't.
    # Stubs for artifacts in repositories not ingested (#202) carry no repo_node_id either, and
    # are counted in their own section below, not as people.
    unscoped = conn.execute(
        "SELECT count(*) AS n FROM node WHERE repo_node_id IS NULL AND node_type <> 'repository' "
        "AND node_type::text <> 'external_ref'"
    ).fetchone()["n"]
    if unscoped:
        print(dim(f"  + {unscoped:,} people, not owned by any single repository"))

    heading("Nodes by type")
    rows = conn.execute(
        "SELECT node_type::text AS t, count(*) AS n FROM node GROUP BY 1 ORDER BY 2 DESC"
    ).fetchall()
    width = max(len(r["t"]) for r in rows)
    for r in rows:
        print(f"  {r['t']:<{width}}  {r['n']:>6,}")
    print(f"  {dim('─' * (width + 9))}")
    print(f"  {'total':<{width}}  {sum(r['n'] for r in rows):>6,}")

    heading("Ingestion")
    runs = last_runs(conn)
    if runs["latest"]:
        r = runs["latest"]
        mark = green("succeeded") if r["status"] == "succeeded" else red(r["status"])
        when = r["finished_at"] or r["started_at"]
        made = f", {r['requests']:,} API requests" if r["requests"] is not None else ""
        print(f"  last run   {mark} at {when:%Y-%m-%d %H:%M} UTC{made}")
        if r["error"]:
            print(f"  {dim(r['error'][:100])}")
        if runs["last_success"]:
            now = datetime.now(timezone.utc)
            print(f"  last success {age_text(now - runs['last_success'])}"
                  + (dim(" (the graph is as of then; the later run did not finish)")
                     if r["status"] != "succeeded" else ""))
    else:
        print(dim("  no runs recorded"))

    cursors = conn.execute(
        """
        SELECT r.external_id AS repo, c.resource, c.phase, c.steady_watermark,
               c.updated_at
        FROM ingestion_cursor c
        JOIN node r ON r.id = c.repo_node_id
        ORDER BY r.external_id, c.resource
        """
    ).fetchall()
    if cursors:
        print()
        for line in _cursor_lines(cursors):
            print(line)

    backlog = webhook_backlog(conn)
    if backlog:
        heading("Webhook deliveries")
        for line in _webhook_lines(backlog):
            print(line)

    passes = file_ingestion(conn)
    if passes:
        heading("Files (from the local clone, #148)")
        for line in _file_lines(passes):
            print(line)

    from . import symbols

    symbol_passes = symbols.status(conn)
    if symbol_passes:
        heading("Symbols (Python functions and classes, #194)")
        for line in symbols.status_lines(symbol_passes, dim=dim, yellow=yellow):
            print(line)

    from . import declared  # #187

    declared_passes = declared.latest_passes(conn)
    if declared_passes:
        heading("Declared in the repository (ADR files, import-linter contracts, #187)")
        for line in declared.status_lines(declared_passes, dim, yellow):
            print(line)

    # The reference queue, where the two things that look alike are worth telling apart:
    # a row waiting for a target that has not been ingested is the bounded window working,
    # while a row the parser no longer produces is an obsolete claim that would fire if
    # that target ever arrived (issue #61). Printed because a queue nobody can see is how
    # the one in #61 stayed loaded for two months.
    refs_rows = conn.execute(
        """
        SELECT r.external_id AS repo, s.edge_type::text AS edge_type,
               s.open_refs, s.target_outside_window, s.retracted
        FROM v_pending_reference_status s
        JOIN node r ON r.id = s.repo_node_id
        WHERE s.open_refs > 0 OR s.retracted > 0
        ORDER BY r.external_id, s.edge_type
        """
    ).fetchall()
    if refs_rows:
        heading("Cross-references not yet linked")
        for r in refs_rows:
            print(f"  {r['repo']}  {bold(str(r['open_refs']))} {r['edge_type']} queued")
            if r["target_outside_window"]:
                print(
                    dim(
                        f"    {r['target_outside_window']} name a target the graph does "
                        "not hold; an out-of-window reference never resolves, correctly"
                    )
                )
            if r["retracted"]:
                print(
                    dim(
                        f"    {r['retracted']} retracted — the current parser no longer "
                        "reads them from the source body"
                    )
                )

    # References into other repositories (#202), by target, most-referenced first. A target not
    # ingested is held as stubs (coordinates only); this list is how to choose what to ingest.
    # Nothing here is fetched.
    from . import cross_repo

    targets = cross_repo.by_target(conn)
    if targets:
        heading("Cross-repository references (by target repository)")
        for line in cross_repo.status_lines(targets):
            print(line)
        print(dim("    stubs hold only owner/repo/number or sha; nothing is fetched. Ingest a"))
        print(dim("    target repository to resolve its stubs into edges on the next run."))

    import psycopg

    from . import proposals

    try:
        with conn.transaction():
            proposal_rows = proposals.counts(conn)
    except psycopg.errors.InsufficientPrivilege:
        proposal_rows = []
        print(dim("\n  relationship proposals: not readable by this database role"))
    if proposal_rows is not None:
        heading("Relationship proposals (quarantine, #195)")
        for line in proposals.status_lines(proposal_rows):
            print(line)
        print(dim("  Proposals are never walked: query, report, MCP and ask do not read them."))
        from . import validator

        try:
            with conn.transaction():
                reason_rows = validator.reason_counts(conn)
                validator_version = validator.version(conn) if reason_rows is not None else ""
        except psycopg.errors.InsufficientPrivilege:
            reason_rows = None
        if reason_rows is not None:
            heading("Proposal validator (#199): by status and reason code")
            for line in validator.status_lines(reason_rows, validator_version):
                print(line)

    _status_entities(conn, repos)

    decisions = conn.execute("SELECT count(*) AS n FROM decision").fetchone()["n"]
    threads = conn.execute(
        "SELECT count(DISTINCT thread_key) AS n FROM node WHERE thread_key IS NOT NULL"
    ).fetchone()["n"]
    heading("Graph")
    print(f"  {bold(str(decisions))} decisions from {threads:,} thread clusters")
    if threads and not decisions:
        print(dim("  No decisions yet. That is a real answer, not a failure: the rubric"))
        print(dim("  needs a motivating issue AND merged work in one thread."))

    conn.close()
    return 0


def _status_entities(conn, repos) -> None:
    """Git identities GitHub credited to no login, and stored entity aliases (#207). Counts only:
    no email or git author name is read out of the database."""
    from . import entities

    heading("Git identities (commit authors, #207)")
    for r in repos:
        for line in entities.identity_lines(r["name"], entities.git_identities(conn, r["id"])):
            print(line)
    print(dim("  Counted, never shown: no email or git author name is printed. One person with"))
    print(dim("  two emails counts as two identities."))
    rows = entities.counts(conn)
    if rows is not None:
        heading("Entity aliases (other names for files, #207)")
        if not rows:
            print("  none stored yet: they are written after the file pass of `dg ingest`")
        for row in rows:
            print(f"  {row['repository']}  {row['source']:<14} {row['n']:,}")
        print(dim("  `dg entity NAME` shows what a name resolves to, and by which rule."))


# ---------------------------------------------------------------------------
# passthrough
# ---------------------------------------------------------------------------


def cmd_entity(args: argparse.Namespace, extra: list[str]) -> int:
    from . import entities

    return entities.main(list(getattr(args, "rest", None) or extra))



def cmd_ingest(args: argparse.Namespace, extra: list[str]) -> int:
    from . import run

    argv = list(extra)
    if args.repo:
        argv += ["--repo", args.repo]
    return run.main(argv)


def cmd_snapshot(args: argparse.Namespace) -> int:
    from . import snapshot

    return snapshot.main([args.action] + ([args.file] if args.file else []))


def cmd_export(args: argparse.Namespace, extra: list[str]) -> int:
    from . import adr_export

    rest = list(getattr(args, "rest", None) or [])
    if rest and rest[0] == args.format:
        rest = rest[1:]
    return adr_export.main(rest)


def cmd_timeline(args: argparse.Namespace, extra: list[str]) -> int:
    from . import timeline

    return timeline.main(_forwarded(args, extra))


def cmd_context(args: argparse.Namespace, extra: list[str]) -> int:
    from . import context

    return context.main(_forwarded(args, extra))


def cmd_links(args: argparse.Namespace, extra: list[str]) -> int:
    """`propose` runs the #196 generators; `validate` / `promote` the #199 validator."""
    rest = list(getattr(args, "rest", None) or [args.action, *extra])
    if rest and rest[0] == "propose":
        from . import link_rules

        return link_rules.main(rest)
    from . import validator

    return validator.main(rest)


def cmd_agent_instructions(args: argparse.Namespace, extra: list[str]) -> int:
    from . import agent_instructions

    return agent_instructions.main(list(extra))


def cmd_mcp(args: argparse.Namespace, extra: list[str]) -> int:
    from . import mcp_server

    return mcp_server.main(list(extra))


def cmd_serve(args: argparse.Namespace, extra: list[str]) -> int:
    from . import web

    return web.main(list(extra))


def cmd_query(args: argparse.Namespace, extra: list[str]) -> int:
    from . import query

    return query.main(_forwarded(args, extra))


def _forwarded(args: argparse.Namespace, extra: list[str]) -> list[str]:
    """`main` sets `rest`; the menu builds its own Namespace with `text` and passes flags."""
    rest = getattr(args, "rest", None)
    if rest is not None:
        return rest
    text = getattr(args, "text", None)
    return ([] if text is None else [text]) + list(extra)


# Why a report cannot name its repository, in four cases that need four different
# sentences. This started as one branch that told a caller who had just passed
# `--repo pallets/flask` to pass `--repo owner/name`, and listed nothing after "ingested:"
# because nothing had been (issue #82 follow-up).
REPO_CHOICE_MESSAGE = {
    "empty": (
        "The graph is empty — nothing has been ingested yet.",
        "run `dg ingest --repo owner/name` first",
    ),
    "unknown": (
        "{repo!r} has not been ingested.",
        "ingested so far: {ingested}",
    ),
    "ambiguous": (
        "More than one repository is ingested, so this needs to be told which.",
        "pass --repo owner/name: {ingested}",
    ),
}


def choose_report_repo(requested: str, ingested: list[str]) -> tuple[str, str | None]:
    """Which repository to report on, or which of three problems to report instead.

    Pure, so the four outcomes can be tested without a database -- the branch that got this
    wrong was the one nobody could reach in a test.
    """
    if not ingested:
        return "empty", None
    if requested:
        return ("use", requested) if requested in ingested else ("unknown", None)
    if len(ingested) == 1:
        # No ambiguity to resolve, so resolve it. Only an unnamed choice between several is
        # a question for the caller.
        return "use", ingested[0]
    return "ambiguous", None


def cmd_report(args: argparse.Namespace) -> int:
    """Render the graph to a browsable HTML file (issue #73).

    Written next to `.env` in the project directory rather than into the container's
    filesystem, because the point of the file is that a human opens it, and only the
    bind-mounted project directory exists on both sides.
    """
    from . import report, retrieval

    try:
        conn = _connect()
    except Exception as exc:
        why, fix = explain_db_error(exc)
        print(red(f"Cannot reach the database: {why}"))
        print(f"{yellow('→')} {fix}")
        return 1

    repo = args.repo or os.environ.get("TARGET_REPO", "")
    repo_node_id = retrieval.resolve_repo(conn, repo) if repo else None
    if repo_node_id is None:  # noqa: PLR1702 - four outcomes, four sentences
        # Guessing which repository to report on would produce a page that looks complete
        # and describes a different corpus than the reader expects. But the three reasons a
        # repo cannot be resolved need three different sentences: this said "pass --repo
        # owner/name" to someone who had just passed it, and listed nothing after
        # "ingested:", which is the answer to a question they had not asked.
        ingested = [
            r["external_id"]
            for r in conn.execute(
                "SELECT external_id FROM node WHERE node_type = 'repository' "
                "ORDER BY external_id"
            ).fetchall()
        ]

        outcome, chosen = choose_report_repo(repo, ingested)
        if outcome == "use":
            repo = chosen
            repo_node_id = retrieval.resolve_repo(conn, repo)

    if repo_node_id is None:
        conn.close()
        headline, fix = REPO_CHOICE_MESSAGE[choose_report_repo(repo, ingested)[0]]
        paint = yellow if headline.startswith("The graph is empty") else red
        print(paint(headline.format(repo=repo)))
        print(f"  {yellow('→')} " + fix.format(ingested=", ".join(ingested)))
        return 2

    data = report.collect(conn, repo_node_id)
    conn.close()

    if getattr(args, "format", "html") == "json":
        # #173: the same read as the page, as a document (docs/schema/report.v1.json). An empty
        # graph is still a document, with no Decisions in it, not an error.
        from . import contract

        text = contract.dumps(report.document(data, repo))
        if args.output:
            Path(args.output).write_text(text, encoding="utf-8")
            print(f"{green('wrote')} {args.output}", file=sys.stderr)
        else:
            sys.stdout.write(text)
        return 0

    if not data["decisions"]:
        # Not an error. The rubric refusing to assert anything is a real state of this
        # system, and a page saying so is more useful than a failure that implies breakage.
        print(yellow("No decisions in the graph yet — the report would be empty."))
        print(dim("  That is a result, not a failure: the rubric needs a motivating issue"))
        print(dim("  and merged work in one thread. Run `dg status` to see what is ingested."))
        return 0

    out = Path(args.output) if args.output else PROJECT_DIR / "decision-graph-report.html"
    out.write_text(report.render_html(data, repo), encoding="utf-8")

    # `/work/decision-graph-report.html` is the path inside the container and means nothing
    # on the host, where the reader is. The bind mount makes it the project directory, so
    # say that instead of leaking a path they cannot open (issue #75).
    try:
        shown = out.relative_to(PROJECT_DIR)
        where = f"{shown}  {dim('(in your project folder, next to .env)')}"
    except ValueError:
        where = str(out)
    print(f"{green('wrote')} {where}")
    print(dim(f"  {len(data['decisions'])} decisions from "
              f"{data['coverage']['clusters']} clusters"))
    if args.open:
        _open_in_browser(out)
    else:
        print(dim("  open it in a browser, or re-run with --open"))
    return 0


def _open_in_browser(path: Path) -> None:
    """Open the report, and say what to do when that is not possible.

    `dg` runs inside a container with no browser and no display, which is the normal case
    rather than the exception, so a failure here is expected and must not read as an error.
    """
    import webbrowser

    try:
        if webbrowser.open(path.as_uri()):
            return
    except Exception:  # noqa: BLE001 - a headless container raises in several ways
        pass
    print(dim("  (no browser reachable from here — open the file above from your host)"))


def cmd_ask(args: argparse.Namespace, extra: list[str]) -> int:
    """Natural-language front door to the same engines `dg query` uses.

    The prose comes last and the trace comes first, in that order deliberately. §7 requires
    every Why/Impact answer to carry the traversal that produced it; an English paragraph
    with no evidence beside it is the one output this system should not print, since it
    reads identically whether it rests on four corroborated edges or one inferred guess
    (issue #65). The trace is the answer; the paragraph is a reading of it.
    """
    from . import conflicts, explain, db, query, render, retrieval, reasoning, trace

    if not (args.question or "").strip():
        # Rejected here rather than at the provider: an empty question spends a real API
        # request asking a model to extract a search term from nothing (issue #82).
        print("error: no question was asked.", file=sys.stderr)
        return 2

    print(f"Parsing intent for: {args.question!r}")
    try:
        query_str, mode = explain.parse_intent(args.question)
    except explain.ExplainError as exc:
        return explain._fail(exc)
    print(f"-> Parsed intent: Search for {query_str!r}, Mode: {mode}\n")

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        print("error: DATABASE_URL is not set", file=sys.stderr)
        return 2

    conn = db.connect(dsn)
    candidates = retrieval.find_candidates(conn, query_str, limit=1)
    if not candidates:
        print(f"No match found for extracted search term {query_str!r}.", file=sys.stderr)
        conn.close()
        return 1

    c = candidates[0]
    print(f"Found candidate: {trace.ref(c.node_type, c.external_id)} \"{render.one_line(c.title)[:56]}\"\n")
    print("Traversing the graph...\n")
    answer = reasoning.reason(conn, c.node_id, reasoning.Mode(mode))
    # Read the Decision facts before closing: they are a second query against the same
    # connection, and the whole point of them is that a Why-walk stops at the Decision and
    # never reaches the pull request that did the work (#19).
    annotations, statuses, links, bodies, reviewers = query._decision_facts(conn, answer)
    # The same lookup `dg query` does, for the same reason and before the same close: one
    # renderer means nothing if the two callers feed it different facts.
    closure = None if answer.found else trace.closure_fact(conn, c.node_id)
    evidence_conflicts = conflicts.detect(conn, answer)
    conn.close()

    # The evidence, in the same form `dg query` prints it -- one renderer, so the prose and
    # the trace beside it cannot describe the answer differently. `sys.stdout` is passed
    # rather than left to a default, which would bind at import and ignore any later
    # redirection, including the one the test for this uses.
    query.render_answer(
        answer, annotations=annotations, statuses=statuses, links=links, bodies=bodies,
        reviewers=reviewers, closure=closure, out=sys.stdout, conflicts=evidence_conflicts,
    )

    try:
        explanation = explain.summarize_answer(
            args.question, answer, bodies=bodies, annotations=annotations
        )


    except explain.ExplainError as exc:
        # The traversal is already on screen and is the part that carries evidence, so a
        # missing key or an unreachable endpoint costs the paragraph, not the answer.
        print(dim("(no plain-English summary: " + str(exc) + ")"))
        return 2

    heading("In plain English")
    # Model output can echo injected repository text, escape sequences included (#126).
    print(render.safe(explanation))
    print()
    if answer.found:
        # A refusal is a fixed sentence from the code, with no model output to check (#125).
        from . import cite_check

        report = cite_check.check_answer(explanation, answer, annotations=annotations, links=links)
        for n, line in enumerate(report.lines()):
            print(yellow(line) if report.findings and n < len(report.lines()) - 1 else dim(line))
        print()
    print(dim("Written by " + explain.model() + " from the trace above, which is the"))
    print(dim("evidence. Where the two disagree, the trace is what the graph holds."))
    return 0


# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="dg",
        description="Organizational Intelligence Engine — decision graph over a GitHub repo.",
        epilog="Every command runs in Docker. Nothing is installed on your machine.",
    )
    sub = p.add_subparsers(dest="command", metavar="<command>")

    i = sub.add_parser("init", help="first-time setup: configure, start the database, migrate")
    i.add_argument(
        "--reconfigure", action="store_true", help="re-prompt for token and repo even if set"
    )
    i.add_argument(
        "--skip-snapshot", action="store_true",
        help="migrate a populated database without saving a snapshot first (only with a backup)",
    )
    i.set_defaults(fn=cmd_init)

    sn = sub.add_parser(
        "snapshot",
        help="save the whole graph to one file, or restore one into an empty database",
        epilog="dg snapshot export [FILE] | import FILE | inspect FILE",
    )
    sn.add_argument("action", choices=["export", "import", "inspect"])
    sn.add_argument("file", nargs="?")
    sn.set_defaults(fn=cmd_snapshot)

    ex = sub.add_parser(
        "export",
        help="write a Decision out of the graph in another format (adr: a MADR file)",
        epilog="dg export adr REF [--repo owner/name] [--output FILE]. REF is the motivating "
               "issue or the implementing pull request, e.g. '#5895' or 'pr #5898'.",
    )
    ex.add_argument("format", choices=["adr"])
    ex.add_argument("ref", nargs="?")
    ex.set_defaults(fn=cmd_export, passthrough=True, forward_all=True)

    tl = sub.add_parser(
        "timeline",
        help="the history in order: what was proposed, landed, superseded and reversed (#215)",
        epilog="dg timeline [--repo owner/name] [--path P] [--since DATE] [--until DATE] "
               "[--format text|md|json|html] [--output FILE]",
    )
    tl.set_defaults(fn=cmd_timeline, passthrough=True, forward_all=True)

    ro = sub.add_parser(
        "roles",
        help="least-privilege database roles: owner for migrations, app for ingest, reader for queries",
        epilog="dg roles setup | status. Setup saves a snapshot first and never deletes data.",
    )
    ro.add_argument("action", choices=["setup", "status"])
    ro.add_argument("--skip-snapshot", action="store_true",
                    help="set up the roles on a populated database without a snapshot (only with a backup)")
    ro.set_defaults(fn=cmd_roles)

    m = sub.add_parser("menu", help="interactive launcher (also shown when you run dg with no command)")
    m.set_defaults(fn=cmd_menu)

    d = sub.add_parser("doctor", help="check everything is healthy and say how to fix it")
    d.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("status", help="what is currently ingested")
    s.set_defaults(fn=cmd_status)

    g = sub.add_parser(
        "ingest",
        help="pull a repository's history into the graph",
        epilog="Any other dg-ingest flag (--months, --resources, --max-pages) is passed through.",
    )
    g.add_argument("--repo", help="owner/name (defaults to TARGET_REPO from .env)")
    g.set_defaults(fn=cmd_ingest, passthrough=True)

    q = sub.add_parser(
        "query",
        help="ask why something happened, or what a change affects",
        epilog="Any other dg-query flag (--mode, --depth, --as-of, --limit) is passed through.",
    )
    q.add_argument("text", nargs="?", help="a title, #number, or commit sha")
    q.add_argument("--path", help="a file or directory instead: why does it look this way? (#150); "
                   "FILE:LINE for one line, blamed in your checkout (#179)")
    q.set_defaults(fn=cmd_query, passthrough=True, forward_all=True)

    c = sub.add_parser(
        "context",
        help="everything the graph evidences about one artifact, and its gaps, as JSON for agents",
        epilog="Any other flag (--depth, --max-paths, --max-quote-chars, --repo, --manifest, "
        "--max-decisions, --max-attempts, --format json) is passed through.",
    )
    c.add_argument("text", nargs="?", help="a #number, commit sha, or title")
    c.add_argument("--path", nargs="+", help="a file or directory instead (#150); two or more, or "
                   "--manifest, give the pre-edit manifest (#178)")
    c.set_defaults(fn=cmd_context, passthrough=True, forward_all=True)

    lk = sub.add_parser(
        "links",
        help="relationship proposals: propose candidates (pending only), validate them by fixed "
             "rules, promote accepted ones",
        epilog="dg links propose --generator rules [--dry-run] [--repo owner/name] [--rules a,b] "
               "(#196; other flags such as --min-shared-terms are passed through) | "
               "dg links validate | promote (#199; deterministic and versioned, no model runs).",
    )
    lk.add_argument("action", choices=["propose", "validate", "promote"])
    lk.set_defaults(fn=cmd_links, passthrough=True, forward_all=True)

    en = sub.add_parser(
        "entity",
        help="what a name (path, dotted module, file name, login) resolves to, and by which rule",
        epilog="dg entity NAME [--repo owner/name]. Every match is listed; none is chosen (#207).",
    )
    en.add_argument("text", nargs="?", help="e.g. flask.sessions, sessions.py, src/flask/app.py")
    en.set_defaults(fn=cmd_entity, passthrough=True, forward_all=True)

    ai = sub.add_parser(
        "agent-instructions",
        help="print the AGENTS.md / CLAUDE.md / Copilot text that tells a coding agent when to call TraceMind",
        epilog="--format agents-md|claude|copilot. Prints static text; --write PATH creates the file.",
    )
    ai.set_defaults(fn=cmd_agent_instructions, passthrough=True)

    mc = sub.add_parser(
        "mcp",
        help="read-only MCP server (stdio) for coding agents: lookup, why, impact, prior_attempts, "
        "context_pack",
        epilog="Start it from an MCP client's configuration. In Docker: "
        "`docker compose run --rm -T app mcp` (-T: no terminal, the protocol needs clean pipes). "
        "Flags such as --quotes maintainers are passed through.",
    )
    mc.set_defaults(fn=cmd_mcp, passthrough=True)

    sv = sub.add_parser(
        "serve",
        help="a local, read-only web interface over the same JSON the CLI prints (#217)",
        epilog="--port N (default 8765). Binds 127.0.0.1; --host anything else exposes the whole "
        "graph with no authentication. Connects as the reader role once `dg roles setup` has run.",
    )
    sv.set_defaults(fn=cmd_serve, passthrough=True)

    a = sub.add_parser("ask", help="ask a natural language question about the repository")
    a.add_argument("question", help="e.g. 'Why did we change the default redirect code?'")
    a.set_defaults(fn=cmd_ask, passthrough=True)

    r = sub.add_parser("report", help="render the whole graph to a browsable HTML page")
    r.add_argument("--repo", help="owner/name (defaults to TARGET_REPO from .env)")
    r.add_argument("--output", help="where to write it (default: decision-graph-report.html)")
    r.add_argument("--open", action="store_true", help="open it in a browser afterwards")
    r.add_argument("--format", choices=("html", "json"), default="html",
                   help="html (default) writes the page; json prints the same data as a document "
                        "(docs/schema/report.v1.json) to stdout, or to --output")
    r.set_defaults(fn=cmd_report)

    return p


def main(argv: list[str] | None = None) -> int:
    load_env_into_os()
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    args, extra = parser.parse_known_args(argv)
    if getattr(args, "forward_all", False):
        # Everything after the command word, in its original order. This parser can't split
        # it: with an optional positional, it takes the value of any forwarded flag for the
        # positional (`dg query --path p --format json` made `json` the query), and that
        # happened before #150 too whenever a flag came first (`dg query --format json foo`).
        # The command's own parser understands all of it.
        args.rest = argv[argv.index(args.command) + 1:]

    if not getattr(args, "command", None):
        # A bare `dg` on a real terminal opens the interactive menu -- the front door for
        # someone who does not yet know the commands. Piped or scripted, there is no one to
        # answer its prompts, so fall back to help rather than block reading stdin.
        if sys.stdin.isatty() and sys.stdout.isatty():
            from . import menu

            return menu.run(args)
        parser.print_help()
        return 0

    # Unknown flags are an error for our own commands, but ingest and query deliberately
    # forward theirs to the underlying tools rather than duplicating every option here.
    if extra and not getattr(args, "passthrough", False):
        parser.error(f"unrecognised arguments: {' '.join(extra)}")

    use_role_dsn(args.command, getattr(args, "action", None))
    try:
        if getattr(args, "passthrough", False):
            return args.fn(args, extra)
        return args.fn(args)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    except RuntimeError as exc:
        print(red(f"\nerror: {exc}"), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
