"""Resource extractors: GitHub payloads -> nodes + explicit edges.

Extraction-first (§5.1): every edge below is justified by a signal present in the
data — a closing keyword, a review event, a commit parent, a CODEOWNERS line. None
of them are guesses.

No extractor creates a Decision node. Phase 1 asserts artifacts and the links
between them; deciding that a *decision* occurred is a separate step gated by the
rubric, and doing it here would be exactly the "assert a decision without evidence"
failure the PRD's top risk row is about.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psycopg

from . import codeowners as codeowners_mod
from . import db, refs, threads
from .config import Settings
from .github import GitHubClient, parse_ts

log = logging.getLogger(__name__)


@dataclass
class Stats:
    nodes: int = 0
    edges: int = 0
    skipped: dict[str, int] = field(default_factory=dict)

    def note_skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


@dataclass
class Context:
    conn: psycopg.Connection
    client: GitHubClient
    settings: Settings
    repo_node_id: int
    stats: Stats = field(default_factory=Stats)

    def node(self, **kwargs: Any) -> int:
        node_id = db.upsert_node(self.conn, repo_node_id=self.repo_node_id, **kwargs)
        self.stats.nodes += 1
        return node_id

    def edge(self, **kwargs: Any) -> int | None:
        edge_id, created = db.upsert_explicit_edge(self.conn, **kwargs)
        if created:
            self.stats.edges += 1
        return edge_id


# ---------------------------------------------------------------------------
# Repository (the root node; everything else hangs off it)
# ---------------------------------------------------------------------------


def extract_repository(conn: psycopg.Connection, client: GitHubClient, settings: Settings) -> int:
    payload = client.get(f"/repos/{settings.target_repo}")
    if payload is None:
        raise RuntimeError(f"repository {settings.target_repo} not found or not visible")

    node_id = db.upsert_node(
        conn,
        node_type="repository",
        external_id=settings.target_repo,
        github_node_id=payload.get("node_id"),
        title=payload.get("full_name"),
        url=payload.get("html_url"),
        source_created_at=parse_ts(payload.get("created_at")),
        source_updated_at=parse_ts(payload.get("updated_at")),
        raw=payload,
    )
    db.upsert_detail(
        conn,
        "repository",
        node_id,
        owner=settings.owner,
        name=settings.name,
        default_branch=payload.get("default_branch"),
        visibility=payload.get("visibility"),
    )
    # repo_node_id stays NULL on the repository node itself. It must not self-reference:
    # repo_node_id is part of node_identity_uidx (via COALESCE(repo_node_id, 0)), so
    # writing the id back into it moves the row's identity key out from under the next
    # run's lookup, and every subsequent run creates a duplicate repository node.
    return node_id


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------


def _closed_by_column(ctx: Context) -> bool:
    """Whether the database has migration 0023's `closed_by` column. The webhook
    and an ingest can run against a database not yet migrated (BeforeMigration0017/0018 tests),
    and must keep writing everything else. Checked once per context."""
    has = getattr(ctx, "_has_closed_by", None)
    if has is None:
        has = ctx.conn.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'issue' "
            "AND column_name = 'closed_by') AS has").fetchone()["has"]
        ctx._has_closed_by = has  # type: ignore[attr-defined]
    return has


def closed_by_login(payload: dict[str, Any]) -> str | None:
    """Who GitHub says closed it (#155). Only for a closed artifact: a reopened one keeps a stale
    `closed_by` in some payloads, and an open artifact has no closer."""
    if payload.get("state") != "closed" and not payload.get("closed_at"):
        return None
    closer = payload.get("closed_by")
    login = closer.get("login") if isinstance(closer, dict) else None
    return login if isinstance(login, str) and login else None


def upsert_person(ctx: Context, payload: dict[str, Any] | None) -> int | None:
    """People are org-scoped, not repo-scoped, so repo_node_id stays NULL."""
    if not payload or not payload.get("login"):
        return None
    login = payload["login"]
    node_id = db.upsert_node(
        ctx.conn,
        node_type="person",
        repo_node_id=None,
        external_id=login,
        github_node_id=payload.get("node_id"),
        title=login,
        url=payload.get("html_url"),
    )
    db.upsert_detail(ctx.conn, "person", node_id, login=login)
    ctx.stats.nodes += 1
    return node_id


# ---------------------------------------------------------------------------
# Issues and pull requests
#
# One endpoint feeds both: GET /issues returns pull requests too, flagged by a
# "pull_request" key. Driving both off it keeps a single cursor and avoids paging
# the same conversation set twice.
# ---------------------------------------------------------------------------


def extract_issue_or_pr(ctx: Context, payload: dict[str, Any]) -> int:
    is_pr = "pull_request" in payload
    number = payload["number"]
    body = payload.get("body") or ""
    updated = parse_ts(payload.get("updated_at"))

    node_type = "pull_request" if is_pr else "issue"
    key = (
        threads.pr_key(ctx.repo_node_id, number)
        if is_pr
        else threads.issue_key(ctx.repo_node_id, number)
    )

    # Newest wins (#120). GitHub doesn't order webhook deliveries, retries failed ones,
    # and lets a maintainer redeliver any past one. A payload older than what is stored is
    # skipped entirely: not its node content, not its detail row (where merged_at lives,
    # and the rubric depends on it), and not the references in its body, which could
    # re-add a closing keyword since edited out. The poller can't repair a regression,
    # because its UPDATED_ASC cursor never revisits an artifact whose updated_at hasn't
    # moved. So the guard has to be here.
    stored = db.stored_node(
        ctx.conn, node_type=node_type, repo_node_id=ctx.repo_node_id, external_id=str(number)
    )
    if stored is not None and db.is_stale(updated, stored["source_updated_at"]):
        ctx.stats.note_skip("stale_payload")
        log.info(
            "skipped a stale payload for %s #%s: updated_at %s is older than stored %s",
            node_type, number, updated, stored["source_updated_at"],
        )
        return stored["id"]

    # The stored body, read before it is overwritten: whether the BODY changed decides whether a
    # vanished reference is the repository's edit (ends validity) or the extractor's change
    # (retracts). See _withdraw_unsupported_edges.
    old_body = None
    if stored is not None:
        row = ctx.conn.execute(
            f"SELECT body FROM {node_type} WHERE node_id = %s", (stored["id"],)  # noqa: S608
        ).fetchone()
        old_body = row["body"] if row else None

    node_id = ctx.node(
        node_type=node_type,
        external_id=str(number),
        github_node_id=payload.get("node_id"),
        title=payload.get("title"),
        url=payload.get("html_url"),
        thread_key=key,
        source_created_at=parse_ts(payload.get("created_at")),
        source_updated_at=updated,
        raw=payload,
    )

    if is_pr:
        # Merge state is nested under the `pull_request` sub-object on this endpoint,
        # NOT at the top level. Reading payload["merged_at"] silently yields None, which
        # is how 27 real merges were discarded for the whole of Phase 1-3 (issue #16).
        # merged_at is what distinguishes work that landed from work that was refused,
        # and the §5.1 rubric depends on it.
        db.upsert_detail(
            ctx.conn,
            "pull_request",
            node_id,
            number=number,
            state=payload.get("state") or "unknown",
            body=body,
            closed_at=parse_ts(payload.get("closed_at")),
            merged_at=parse_ts((payload.get("pull_request") or {}).get("merged_at")),
            **({"closed_by": closed_by_login(payload)} if _closed_by_column(ctx) else {}),
        )
    else:
        # state_reason separates an issue that was resolved (`completed`) from one the
        # maintainers declined (`not_planned`). Without it, a refusal is indistinguishable
        # from a fix.
        db.upsert_detail(
            ctx.conn,
            "issue",
            node_id,
            number=number,
            state=payload.get("state") or "unknown",
            body=body,
            closed_at=parse_ts(payload.get("closed_at")),
            state_reason=payload.get("state_reason"),
            **({"closed_by": closed_by_login(payload)} if _closed_by_column(ctx) else {}),
        )

    # created: author -> artifact
    author_id = upsert_person(ctx, payload.get("user"))
    if author_id:
        ctx.edge(
            src=author_id,
            dst=node_id,
            edge_type="created",
            extractor="issue_author",
            source_ref=payload.get("html_url"),
            observed_at=parse_ts(payload.get("created_at")),
        )

    # Keep the text an edit replaced (#180): edges were extracted from it, and an answer citing
    # this artifact should say the text changed. Never on first sight, and never without a change.
    if old_body is not None and old_body != (body or ""):
        from . import evidence_changes

        evidence_changes.record(ctx.conn, node_id, old_body, body, updated)

    _link_body_refs(
        ctx, node_id, body, source_ref=payload.get("html_url"), observed_at=updated,
        source_type="pr_body",
    )
    _withdraw_unsupported_edges(
        ctx, node_id, body, "pr_body", event_at=updated,
        body_changed=old_body is not None and (old_body or "") != body,
    )
    return node_id


def _parsed_references(
    text: str | None, repo: str | None, source_type: str
) -> list[tuple[int, str, str]]:
    """Every reference the CURRENT extractors read out of one body.

    Returns (number, edge_type, extractor). One definition, three callers: the inline
    extraction path, `reconcile_stored_bodies`, and `retract_stale_references`. Retraction
    withdraws a queued row precisely when this function no longer yields it, so the two
    must be the same code or a retraction would be measuring a second implementation's
    disagreement with the first rather than a parser change (issue #61).
    """
    return [
        *((n, "closes", f"{source_type}_closing_keyword") for n in refs.closing_refs(text, repo)),
        *(
            (n, "references", f"{source_type}_issue_mention")
            for n in refs.mentioned_refs(text, repo)
        ),
    ]


# Where a queued reference can have come from. Both `_enqueue_reference` call sites parse
# one of these three bodies, so this is the complete set of text a retraction can re-read.
# `source_type` matches _link_body_refs: an issue body and a PR body are both "pr_body",
# which is #12's split between an author's prose and a committer's, not a node-type label.
_BODY_SOURCES = (
    ("pull_request", "body", "pr_body"),
    ("issue", "body", "pr_body"),
    ("commit", "message", "commit_message"),
)


def _stored_bodies(ctx: Context):
    """Yield (node_id, text, source_type) for every stored body that has text.

    Scoped to this run's repository. `_lookup_by_number` resolves "#N" against one repo's
    numbers, so re-parsing another repository's bodies here would offer them this repo's
    artifacts to link to — the cross-repo edge #42 went and closed elsewhere.

    Bodies with no text are skipped rather than yielded as empty. The difference matters
    only to retraction, and there it is the whole safety margin: "this body no longer says
    that" is evidence, while "there is no body here to read" is not, and a NULL that came
    from an ingestion gap would otherwise read as a licence to withdraw the reference.
    """
    for table, column, source_type in _BODY_SOURCES:
        rows = ctx.conn.execute(
            f"SELECT d.node_id AS id, d.{column} AS text "  # noqa: S608 - fixed literals
            f"FROM {table} d JOIN node n ON n.id = d.node_id "
            "WHERE n.repo_node_id = %s",
            (ctx.repo_node_id,),
        ).fetchall()
        for row in rows:
            if row["text"]:
                yield row["id"], row["text"], source_type


def _withdraw_unsupported_edges(
    ctx: Context,
    src_node_id: int,
    text: str,
    source_type: str,
    *,
    event_at: datetime | None,
    body_changed: bool,
) -> tuple[int, int]:
    """Withdraw body-derived edges the body no longer yields (issues #121, ADR 0009).

    When an artifact is re-read, a reference that has DISAPPEARED from its text used to leave
    its `closes` edge standing: it kept counting as Validation under the section 5.1 rubric,
    and the Decision it had promoted outlived the evidence for it. Webhooks make it routine:
    `edited` deliveries re-run extraction on the new body.

    Two different events, two different columns, because they mean different things:

    - **The body was edited** (`body_changed`): the REPOSITORY stopped saying it. The edge's
      validity ends at the payload's `updated_at` (event time). It stays visible to
      `--as-of` a moment before the edit, because it was true then.
    - **The body is unchanged**: so the EXTRACTOR changed its mind. TraceMind stopped
      believing the edge, and it is retracted with a reason (system time). It is hidden at
      every `--as-of`, because the repository never said it, as far as we now know.

    Scoped to the two extractors whose only input is the text being re-read
    (`<source>_closing_keyword` and `<source>_issue_mention`). Review edges, commit lists and
    release citations come from other sources and are never touched here. A reference to a
    target not yet in the graph is queued, not an edge, so it is not considered.

    Thread membership is NOT recomputed. A merge `threads.union` made on the strength of a
    withdrawn edge stays; there is no inverse, and splitting a thread is a larger decision
    than this one. `retract_unsupported_decisions()` withdraws any Decision whose thread no
    longer holds a closing edge, which is where the consequence lands.

    Returns (validity ended, retracted).
    """
    produced: set[tuple[int, str, str]] = set()
    for number, edge_type, extractor in _parsed_references(
        text, ctx.settings.target_repo, source_type
    ):
        target = _lookup_by_number(ctx, number)
        if target is not None:
            produced.add((target, edge_type, extractor))
    extractor_names = [f"{source_type}_closing_keyword", f"{source_type}_issue_mention"]
    if _cross_repo_on(ctx):
        # Cross-repository edges (#202) come from the same text, so the same rule withdraws
        # them. Lookup only: a stub that does not exist yet cannot have an edge to withdraw.
        from . import cross_repo

        extractor_names += list(refs.CROSS_REPO_EXTRACTORS)
        for xref in refs.cross_repo_refs(text, ctx.settings.target_repo):
            # The stub too, even once the real target is ingested: re-pointing a stub edge is
            # `cross_repo.resolve_stubs`'s, with a reason that says so, not an extractor change.
            for target in (cross_repo.resolve(ctx.conn, xref),
                           cross_repo.existing_stub(ctx.conn, xref)):
                if target is not None:
                    produced.add((target, "references", xref.extractor))

    rows = ctx.conn.execute(
        """
        SELECT e.id, e.dst_node_id, e.edge_type::text AS edge_type, e.extractor,
               n.external_id AS dst_ref
          FROM edge e JOIN node n ON n.id = e.dst_node_id
         WHERE e.src_node_id = %s
           AND e.extractor = ANY(%s)
           AND e.edge_type IN ('closes', 'references')
           AND e.valid_to IS NULL AND e.retracted_at IS NULL
        """,
        (src_node_id, extractor_names),
    ).fetchall()

    ended = retracted = 0
    for row in rows:
        if (row["dst_node_id"], row["edge_type"], row["extractor"]) in produced:
            continue
        dst_ref = row["dst_ref"] or ""
        mark = "" if "/" in dst_ref else "#"  # a stub's ref is already owner/repo#N
        what = f"{row['edge_type']} {mark}{dst_ref} (was {row['extractor']})"
        if body_changed:
            # valid_to must exceed valid_from (migration 0001). The edit time normally does;
            # the GREATEST only matters when a re-read carries the same timestamp.
            ctx.conn.execute(
                "UPDATE edge SET valid_to = GREATEST(COALESCE(%s::timestamptz, now()), "
                "valid_from + interval '1 microsecond') WHERE id = %s",
                (event_at, row["id"]),
            )
            ended += 1
            ctx.stats.note_skip("edge_ended_by_body_edit")
            log.info("ended %s: the body was edited and no longer says it", what)
        else:
            ctx.conn.execute(
                "SELECT retract_edge(%s, %s)",
                (
                    row["id"],
                    "re-parsing the source text with the current extractors no longer "
                    f"yields {what}",
                ),
            )
            retracted += 1
            ctx.stats.note_skip("edge_retracted_by_extractor_change")
            log.info("retracted %s: the current extractors no longer yield it", what)
    return ended, retracted


def retract_unsupported_edges(ctx: Context) -> int:
    """Under --reconcile: retract resolved edges the current extractors no longer yield.

    The edge-level sibling of `retract_stale_references`, which does the same for queued
    references. It re-reads STORED text, so the body is by definition unchanged: every
    difference is the extractor's, which is retraction and not a validity end. Costs no API
    calls. A body with no stored text is skipped: silence is not evidence.
    """
    total = 0
    for src_node_id, text, source_type in _stored_bodies(ctx):
        _, retracted = _withdraw_unsupported_edges(
            ctx, src_node_id, text, source_type, event_at=None, body_changed=False
        )
        total += retracted
    log.info("unsupported edges: %s retracted", total)
    return total


def _link_body_refs(
    ctx: Context,
    src_node_id: int,
    text: str,
    *,
    source_ref: str | None,
    observed_at: datetime | None,
    source_type: str,
) -> None:
    """Turn #-references in body text into edges.

    A closing keyword yields `closes` and unions the two threads — that union is what
    later lets a Decision satisfy rubric clause 3 across a PR and the issue it closed.
    A bare mention yields `references` and deliberately does NOT union: mentioning a
    neighbouring issue is not the same conversation, and merging on it would let
    clause 3 pass on unrelated work.

    A reference whose target is not in the graph yet is QUEUED, not dropped (issue #3).

    `source_type` ("pr_body" or "commit_message") is folded into the extractor label so a
    `closes` edge's provenance says which artifact it came from — a PR author's claim and a
    committer's claim are different evidence (issue #12).
    """
    for number, edge_type, extractor in _parsed_references(
        text, ctx.settings.target_repo, source_type
    ):
        target = _lookup_by_number(ctx, number)
        if target is None:
            _enqueue_reference(
                ctx,
                src_node_id=src_node_id,
                number=number,
                edge_type=edge_type,
                extractor=extractor,
                source_ref=source_ref,
                observed_at=observed_at,
            )
            continue
        _link(ctx, src_node_id, target, edge_type, extractor, source_ref, observed_at)
    _link_cross_repo_refs(ctx, src_node_id, text, source_ref=source_ref, observed_at=observed_at)


def _cross_repo_on(ctx: Context) -> bool:
    """Cross-repository links need migration 0027's stub type. Checked once per context."""
    has = getattr(ctx, "_has_cross_repo", None)
    if has is None:
        from . import cross_repo

        has = cross_repo.available(ctx.conn)
        ctx._has_cross_repo = has  # type: ignore[attr-defined]
    return has


def _link_cross_repo_refs(
    ctx: Context,
    src_node_id: int,
    text: str | None,
    *,
    source_ref: str | None,
    observed_at: datetime | None,
) -> int:
    """Turn references to OTHER repositories into edges (issue #202). Returns edges written.

    Always a `references` edge, never `closes`, and never a thread union: threads and Decisions
    stay within one repository (migration 0011). A closing keyword is kept in the extractor
    label (`cross_repo_closing_keyword`). A target this database does not hold gets a stub
    node with its coordinates only; nothing is fetched (`cross_repo`).
    """
    if not text or not _cross_repo_on(ctx):
        return 0
    from . import cross_repo

    written = 0
    for xref in refs.cross_repo_refs(text, ctx.settings.target_repo):
        dst = cross_repo.target(ctx.conn, xref, create=True)
        if dst is None:
            continue
        before = ctx.stats.edges
        ctx.edge(
            src=src_node_id,
            dst=dst,
            edge_type="references",
            extractor=xref.extractor,
            source_ref=source_ref,
            observed_at=observed_at,
        )
        written += ctx.stats.edges - before
    return written


def _link(
    ctx: Context,
    src: int,
    dst: int,
    edge_type: str,
    extractor: str,
    source_ref: str | None,
    observed_at: datetime | None,
) -> int | None:
    """Create one reference edge, unioning threads for `closes` only."""
    edge_id = ctx.edge(
        src=src,
        dst=dst,
        edge_type=edge_type,
        extractor=extractor,
        source_ref=source_ref,
        observed_at=observed_at,
    )
    if edge_type == "closes":
        threads.union(ctx.conn, src, dst)
    return edge_id


def _enqueue_reference(
    ctx: Context,
    *,
    src_node_id: int,
    number: int,
    edge_type: str,
    extractor: str,
    source_ref: str | None,
    observed_at: datetime | None,
) -> None:
    """Record the intent to link, for the end-of-run drain (issue #3).

    Stores the reference NUMBER rather than a target id, because the target does not
    exist yet — that is the whole reason this row is being written.
    """
    ctx.conn.execute(
        """
        INSERT INTO pending_reference (repo_node_id, src_node_id, ref_number, edge_type,
                                       extractor, source_ref, observed_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (src_node_id, ref_number, edge_type)
            WHERE resolved_at IS NULL AND retracted_at IS NULL
        DO NOTHING
        """,
        (
            ctx.repo_node_id,
            src_node_id,
            number,
            edge_type,
            extractor,
            source_ref,
            observed_at,
        ),
    )
    ctx.stats.note_skip(f"{edge_type}_ref_queued_for_resolution")


def drain_pending_references(ctx: Context) -> tuple[int, int]:
    """Retry queued references now the rest of the window has landed (issue #3).

    Returns (resolved, still_pending). Only the LOOKUP is retried — the missing target
    is never fetched — so the bounded backfill window stays bounded. A reference to an
    artifact genuinely outside the window simply never resolves, which is correct, and
    stays visible as a row with a climbing attempts count.

    Retracted rows are excluded (issue #61). A reference the current parser no longer
    produces must not resolve into an edge on the run where its target finally arrives —
    that arrival is exactly when an obsolete row does its damage.
    """
    rows = ctx.conn.execute(
        """
        SELECT id, src_node_id, ref_number, edge_type, extractor, source_ref, observed_at
        FROM pending_reference
        WHERE repo_node_id = %s AND resolved_at IS NULL AND retracted_at IS NULL
        ORDER BY id
        """,
        (ctx.repo_node_id,),
    ).fetchall()

    resolved = 0
    for row in rows:
        target = _lookup_by_number(ctx, row["ref_number"])
        if target is None:
            ctx.conn.execute(
                "UPDATE pending_reference SET attempts = attempts + 1, "
                "last_attempt_at = now() WHERE id = %s",
                (row["id"],),
            )
            continue

        edge_id = _link(
            ctx,
            row["src_node_id"],
            target,
            row["edge_type"],
            row["extractor"],
            row["source_ref"],
            row["observed_at"],
        )
        if edge_id is None:
            # Self-reference; it will never resolve to a real edge. Count the attempt
            # rather than looping on it every run.
            ctx.conn.execute(
                "UPDATE pending_reference SET attempts = attempts + 1, "
                "last_attempt_at = now() WHERE id = %s",
                (row["id"],),
            )
            continue

        ctx.conn.execute(
            "UPDATE pending_reference SET resolved_at = now(), resolved_edge_id = %s, "
            "attempts = attempts + 1, last_attempt_at = now() WHERE id = %s",
            (edge_id, row["id"]),
        )
        resolved += 1

    still_pending = len(rows) - resolved
    if rows:
        log.info(
            "pending references: %s resolved, %s still open", resolved, still_pending
        )
    return resolved, still_pending


def reconcile_stored_bodies(ctx: Context) -> int:
    """Re-parse already-ingested bodies and queue any reference that has no edge.

    Recovery path for references dropped before the queue existed. Costs no API calls:
    the bodies are already in the graph, so this re-derives the links purely from stored
    text. Also a safety net if a parser rule is ever widened — reconcile picks up what
    the new rule now matches, without re-polling GitHub.
    """
    queued = 0
    for src_node_id, text, source_type in _stored_bodies(ctx):
        for number, edge_type, extractor in _parsed_references(
            text, ctx.settings.target_repo, source_type
        ):
            target = _lookup_by_number(ctx, number)
            if target is not None:
                # Idempotent: an edge that already exists is refreshed, not doubled.
                before = ctx.stats.edges
                _link(ctx, src_node_id, target, edge_type, extractor, None, None)
                queued += ctx.stats.edges - before
                continue
            _enqueue_reference(
                ctx,
                src_node_id=src_node_id,
                number=number,
                edge_type=edge_type,
                extractor=extractor,
                source_ref=None,
                observed_at=None,
            )
        # References to other repositories (#202): linked or stubbed, never queued, because the
        # stub IS the record that the target is not here.
        queued += _link_cross_repo_refs(ctx, src_node_id, text, source_ref=None, observed_at=None)

    log.info("reconciled stored bodies: %s reference(s) linked", queued)
    return queued


def retract_stale_references(ctx: Context) -> int:
    """Withdraw queued references the current parser no longer produces (issue #61).

    The queue is append-and-resolve. A row written under an older parser rule stays armed
    forever, and resolves into a real edge the moment its target happens to arrive — which
    is how `<!-- Fixes #11 -->`, HTML-commented template boilerplate that GitHub honours as
    nothing at all, remained a `closes` edge waiting to happen after #59 stopped the parser
    reading it.

    The test is deliberately narrow, and it is a claim about the extractor rather than
    about the target: retract iff re-reading the SAME stored body with the CURRENT
    extractors no longer yields that (number, edge_type). It says nothing about whether the
    reference could ever resolve. An out-of-window target is unresolvable and entirely
    correct, and stays open — 5 of flask's 7 open `closes` references are that case.

    Three things bound the damage a parser regression could do here, because the obvious
    objection to this function is that a broken parser now deletes good references rather
    than merely failing to add them:

    1. **Retraction is a column, not a DELETE.** The row stays, with its reason, and is
       counted in `v_pending_reference_status`.
    2. **It is reversible.** The open-row unique index excludes retracted rows (migration
       0013), so fixing the parser and re-running `--reconcile` queues the reference again.
    3. **Silence is not evidence.** A body with no stored text is skipped, so a missing
       body cannot be read as the parser declining to produce anything.

    Returns the number retracted. Runs only under `--reconcile`, which is the command that
    already re-derives from stored bodies and costs no API calls.
    """
    produced: dict[int, set[tuple[int, str]]] = {}
    for src_node_id, text, source_type in _stored_bodies(ctx):
        produced.setdefault(src_node_id, set()).update(
            (number, edge_type)
            for number, edge_type, _ in _parsed_references(
                text, ctx.settings.target_repo, source_type
            )
        )

    rows = ctx.conn.execute(
        """
        SELECT id, src_node_id, ref_number, edge_type, extractor, source_ref
        FROM pending_reference
        WHERE repo_node_id = %s AND resolved_at IS NULL AND retracted_at IS NULL
        ORDER BY id
        """,
        (ctx.repo_node_id,),
    ).fetchall()

    retracted = 0
    for row in rows:
        current = produced.get(row["src_node_id"])
        if current is None:
            # No text to re-read. Not evidence either way; see point 3 above.
            ctx.stats.note_skip("pending_ref_source_body_absent")
            continue
        if (row["ref_number"], row["edge_type"]) in current:
            continue

        reason = (
            f"re-parsing the source body with the current extractors no longer yields "
            f"{row['edge_type']} #{row['ref_number']} (was {row['extractor']})"
        )
        ctx.conn.execute(
            "UPDATE pending_reference SET retracted_at = now(), retraction_reason = %s "
            "WHERE id = %s",
            (reason, row["id"]),
        )
        retracted += 1
        log.info(
            "retracted queued %s #%s from %s: %s",
            row["edge_type"],
            row["ref_number"],
            row["source_ref"] or f"node {row['src_node_id']}",
            reason,
        )

    log.info(
        "stale references: %s retracted, %s still open", retracted, len(rows) - retracted
    )
    return retracted


def _lookup_by_number(ctx: Context, number: int) -> int | None:
    """Resolve #N to an already-ingested issue or PR.

    Returns None for two different situations, which the caller must not conflate:
    the target is outside the backfill window (permanent, correct), or it is inside the
    window but has not been written yet (transient — issues are walked
    updated-ascending, so a PR can be processed before the issue it closes).

    Callers therefore queue rather than drop; drain_pending_references sorts out which
    was which by retrying once the window has landed. We never fetch the missing target,
    as that would make the window unbounded by the back door.
    """
    row = ctx.conn.execute(
        """
        SELECT id FROM node
        WHERE repo_node_id = %s AND external_id = %s
          AND node_type IN ('issue', 'pull_request')
        ORDER BY node_type
        LIMIT 1
        """,
        (ctx.repo_node_id, str(number)),
    ).fetchone()
    return row["id"] if row else None


# ---------------------------------------------------------------------------
# Reviews (per PR; no independent cursor)
# ---------------------------------------------------------------------------


def extract_reviews(ctx: Context, pr_number: int, pr_node_id: int) -> None:
    for page in ctx.client.paginate(
        f"/repos/{ctx.settings.target_repo}/pulls/{pr_number}/reviews"
    ):
        for review in page.items:
            reviewer_id = upsert_person(ctx, review.get("user"))
            if not reviewer_id:
                continue
            # `reviewed` is one of the two Validation signals in the rubric, so it is
            # recorded for every review state, not just APPROVED — a CHANGES_REQUESTED
            # review is still evidence the change was scrutinised.
            ctx.edge(
                src=reviewer_id,
                dst=pr_node_id,
                edge_type="reviewed",
                extractor="pr_review",
                source_ref=f"review:{review.get('id')}:{review.get('state')}",
                observed_at=parse_ts(review.get("submitted_at")),
            )


def extract_comments(ctx: Context, number: int, parent_node_id: int) -> int:
    """Ingest the comments on an issue or pull request. Returns how many were stored.

    Artifacts and nothing else. No Decision is created, no rubric clause is satisfied, and
    the edges carry provenance rather than a claim: `created` from the author, and
    `discussed_in` from the artifact to the comment, which reads "issue #5895 was discussed
    in ...". `discussed_in` has been in the edge enum since 0001 with no producer.

    The PRD roadmap note is why this stops here. Adding a `rejected` outcome without
    rejection-rationale extraction "would reintroduce exactly the failure §5.1 exists to
    prevent", and the sampled closing comments bear that out -- "ok, my bad" is a reporter
    withdrawing, "Duplicate of ..." is triage. Storing the prose lets a reader judge that;
    concluding from it is a different feature with a different evidence burden.

    Driven per-artifact by the issues cursor, like `extract_reviews`, so there is no
    independent cursor to advance and a re-run costs the same calls the issues page did.
    """
    stored = 0
    for page in ctx.client.paginate(
        f"/repos/{ctx.settings.target_repo}/issues/{number}/comments"
    ):
        for payload in page.items:
            comment_id = payload.get("id")
            if comment_id is None:
                # No stable identity means no idempotent upsert, and a comment that
                # re-inserts on every run is worse than one that is absent.
                ctx.stats.note_skip("comment_without_id")
                continue

            created = parse_ts(payload.get("created_at"))
            node_id = ctx.node(
                node_type="comment",
                external_id=str(comment_id),
                github_node_id=payload.get("node_id"),
                # The body is the title's job here: a comment has no title of its own, and
                # `trace.ref` would otherwise render it as a bare id a reader cannot place.
                title=_comment_title(payload.get("body")),
                url=payload.get("html_url"),
                source_created_at=created,
                source_updated_at=parse_ts(payload.get("updated_at")),
                raw=payload,
            )
            db.upsert_detail(
                ctx.conn,
                "comment",
                node_id,
                parent_node_id=parent_node_id,
                body=payload.get("body") or "",
                created_at=created,
                author_association=payload.get("author_association"),
            )
            stored += 1

            author_id = upsert_person(ctx, payload.get("user"))
            if author_id:
                ctx.edge(
                    src=author_id,
                    dst=node_id,
                    edge_type="created",
                    extractor="issue_comment",
                    source_ref=f"comment:{comment_id}",
                    observed_at=created,
                )

            ctx.edge(
                src=parent_node_id,
                dst=node_id,
                edge_type="discussed_in",
                extractor="issue_comment",
                source_ref=f"comment:{comment_id}",
                observed_at=created,
            )
    return stored


# A comment has no title. One line of its body is what makes it identifiable in a trace,
# and the whole body is on the node anyway -- this is a label, not a summary.
_COMMENT_TITLE_CHARS = 72


def _comment_title(body: str | None) -> str:
    first = (body or "").strip().splitlines()
    if not first:
        return "(empty comment)"
    line = first[0].strip()
    return line[:_COMMENT_TITLE_CHARS] if len(line) <= _COMMENT_TITLE_CHARS else (
        line[: _COMMENT_TITLE_CHARS - 1] + "\u2026"
    )


# ---------------------------------------------------------------------------
# Commits
# ---------------------------------------------------------------------------


def extract_commit(ctx: Context, payload: dict[str, Any]) -> int:
    sha = payload["sha"]
    commit = payload.get("commit") or {}
    message = commit.get("message") or ""
    authored = parse_ts((commit.get("author") or {}).get("date"))
    committed = parse_ts((commit.get("committer") or {}).get("date"))

    node_id = ctx.node(
        node_type="commit",
        external_id=sha,
        github_node_id=payload.get("node_id"),
        title=message.split("\n", 1)[0][:200],
        url=payload.get("html_url"),
        source_created_at=authored,
        source_updated_at=committed,
        raw=payload,
    )
    db.upsert_detail(
        ctx.conn,
        "commit",
        node_id,
        sha=sha,
        message=message,
        authored_at=authored,
        committed_at=committed,
    )

    author_id = upsert_person(ctx, payload.get("author"))
    if author_id:
        ctx.edge(
            src=author_id,
            dst=node_id,
            edge_type="created",
            extractor="commit_author",
            source_ref=sha,
            observed_at=authored,
        )

    # Commit messages carry the same closing keywords as PR bodies, and on flask this
    # is a primary source of issue linkage.
    _link_body_refs(
        ctx, node_id, message, source_ref=sha, observed_at=committed,
        source_type="commit_message",
    )
    # A commit message cannot be edited, so a reference it no longer yields is the extractor's
    # change and not the repository's: retraction, not a validity end (ADR 0009).
    _withdraw_unsupported_edges(
        ctx, node_id, message, "commit_message", event_at=None, body_changed=False
    )

    for parent in payload.get("parents") or []:
        parent_row = ctx.conn.execute(
            "SELECT id FROM node WHERE repo_node_id = %s AND node_type = 'commit' "
            "AND external_id = %s",
            (ctx.repo_node_id, parent.get("sha")),
        ).fetchone()
        if parent_row:
            ctx.edge(
                src=node_id,
                dst=parent_row["id"],
                edge_type="depends_on",
                extractor="commit_parent",
                source_ref=parent.get("sha"),
                observed_at=committed,
            )
        else:
            # Expected at the window boundary: the oldest commits in the window have
            # parents outside it.
            ctx.stats.note_skip("commit_parent_outside_window")

    return node_id


def link_pr_commits(ctx: Context, pr_number: int, pr_node_id: int) -> None:
    """`implements` edges PR -> its commits, and pull those commits into the thread."""
    for page in ctx.client.paginate(
        f"/repos/{ctx.settings.target_repo}/pulls/{pr_number}/commits"
    ):
        for payload in page.items:
            commit_node_id = extract_commit(ctx, payload)
            ctx.edge(
                src=pr_node_id,
                dst=commit_node_id,
                edge_type="implements",
                extractor="pr_commit_list",
                source_ref=payload.get("sha"),
            )
            threads.union(ctx.conn, pr_node_id, commit_node_id)


# ---------------------------------------------------------------------------
# Releases
# ---------------------------------------------------------------------------


def extract_release(ctx: Context, payload: dict[str, Any]) -> int:
    tag = payload.get("tag_name") or str(payload.get("id"))
    published = parse_ts(payload.get("published_at"))
    body = payload.get("body") or ""

    node_id = ctx.node(
        node_type="release",
        external_id=tag,
        github_node_id=payload.get("node_id"),
        title=payload.get("name") or tag,
        url=payload.get("html_url"),
        source_created_at=parse_ts(payload.get("created_at")),
        source_updated_at=published,
        raw=payload,
    )
    db.upsert_detail(
        ctx.conn,
        "release",
        node_id,
        tag_name=tag,
        body=body,
        is_prerelease=bool(payload.get("prerelease")),
        published_at=published,
    )

    # Release notes referencing a PR are a `deployed_by` signal: this is where the
    # change reached users. Release notes are also the classic source of an *explicit*
    # Decision in §5.1 — but creating that node is Phase 2+, not here.
    repo = ctx.settings.target_repo
    for number in refs.mentioned_refs(body, repo) | refs.closing_refs(body, repo):
        target = _lookup_by_number(ctx, number)
        if target is None:
            ctx.stats.note_skip("release_ref_target_not_ingested")
            continue
        ctx.edge(
            src=target,
            dst=node_id,
            edge_type="deployed_by",
            extractor="release_notes_reference",
            source_ref=tag,
            observed_at=published,
        )
    return node_id


# ---------------------------------------------------------------------------
# Workflows
# ---------------------------------------------------------------------------


def extract_workflow(ctx: Context, payload: dict[str, Any]) -> int:
    path = payload.get("path") or str(payload.get("id"))
    node_id = ctx.node(
        node_type="workflow",
        external_id=path,
        github_node_id=payload.get("node_id"),
        title=payload.get("name"),
        url=payload.get("html_url"),
        source_created_at=parse_ts(payload.get("created_at")),
        source_updated_at=parse_ts(payload.get("updated_at")),
        raw=payload,
    )
    db.upsert_detail(
        ctx.conn, "workflow", node_id, path=path, name=payload.get("name"), state=payload.get("state")
    )
    return node_id


# ---------------------------------------------------------------------------
# CODEOWNERS  —  no-op on pallets/flask (issue #1)
# ---------------------------------------------------------------------------

CODEOWNERS_PATHS = codeowners_mod.LOCATIONS


def extract_codeowners(ctx: Context) -> bool:
    """Build `owns` edges from CODEOWNERS. Returns False when the repo has no such file.

    KNOWN LIMITATION: pallets/flask ships no CODEOWNERS at any of the three canonical
    paths, so this returns False every run and the graph gets no `owns` edges. The
    parser is still built and exercised by unit tests because the gap belongs to the
    target repo, not the system. Consequence for §9: the evaluation set cannot include
    ownership queries against flask.

    Since #152 every rule line is recorded, in `codeowners.parse`'s terms: a line with no
    owners (it un-assigns) and a line GitHub skips (`raw.skipped`, never matched) included.
    Email owners are counted in `raw.email_owners` and never become person nodes. A scope row
    this read did not produce is marked `raw.superseded`, and an `owns` edge it did not produce
    ends (`valid_to`): what the file says now replaces what it said, and the old rows stay.
    """
    import base64

    for path in CODEOWNERS_PATHS:
        payload = ctx.client.get(f"/repos/{ctx.settings.target_repo}/contents/{path}")
        if payload is None:
            continue
        if (payload.get("size") or 0) >= codeowners_mod.MAX_BYTES:
            # GitHub does not load a file of 3 MB or more; neither do we.
            log.warning("%s is %s bytes; GitHub ignores CODEOWNERS of 3 MB or more", path,
                        payload.get("size"))
            ctx.stats.note_skip("codeowners_over_3mb")
            _supersede_codeowners(ctx, set(), set())
            return True

        content = base64.b64decode(payload.get("content", "")).decode("utf-8", "replace")
        nodes: set[int] = set()
        edges: set[int] = set()
        for line in codeowners_mod.parse(content):
            scope_id = ctx.node(
                node_type="codeowners_scope",
                external_id=f"{path}:{line.line_number}",
                title=line.pattern,
                raw={"rule_format": codeowners_mod.RULE_FORMAT, "owners": len(line.owners),
                     "email_owners": line.email_owners, "skipped": line.skipped},
            )
            nodes.add(scope_id)
            db.upsert_detail(
                ctx.conn,
                "codeowners_scope",
                scope_id,
                path_pattern=line.pattern,
                source_path=path,
                source_sha=payload.get("sha"),
                line_number=line.line_number,
            )
            if line.skipped:
                ctx.stats.note_skip(f"codeowners_line_{line.skipped}")
                continue
            for owner in line.owners:
                if codeowners_mod.is_email(owner):
                    continue  # counted on the scope row; never a person node
                if "/" in owner:  # org/team
                    org, slug = owner.split("/", 1)
                    owner_id = ctx.node(
                        node_type="team", repo_node_id=None, external_id=owner, title=owner
                    )
                    db.upsert_detail(ctx.conn, "team", owner_id, org=org, slug=slug)
                else:
                    owner_id = upsert_person(ctx, {"login": owner})
                if owner_id:
                    edge_id = ctx.edge(
                        src=owner_id,
                        dst=scope_id,
                        edge_type="owns",
                        extractor="codeowners_parse",
                        source_ref=f"{path}:{line.line_number}",
                    )
                    if edge_id:
                        edges.add(edge_id)
        _supersede_codeowners(ctx, nodes, edges)
        return True

    log.info("no CODEOWNERS file in %s — `owns` extractor no-ops", ctx.settings.target_repo)
    ctx.stats.note_skip("codeowners_absent")
    _supersede_codeowners(ctx, set(), set())
    return False


def _supersede_codeowners(ctx: Context, nodes: set[int], edges: set[int]) -> None:
    """Rules and owners this read did not produce stop being current (#152)."""
    ctx.conn.execute(
        """
        UPDATE node SET raw = COALESCE(raw, '{}'::jsonb) || '{"superseded": true}'::jsonb
         WHERE repo_node_id = %s AND node_type = 'codeowners_scope' AND id <> ALL(%s)
           AND COALESCE(raw ->> 'superseded', 'false') <> 'true'
        """, (ctx.repo_node_id, sorted(nodes)))
    ctx.conn.execute(
        """
        UPDATE edge SET valid_to = clock_timestamp()  -- after valid_from even in one transaction
         WHERE edge_type = 'owns' AND valid_to IS NULL AND retracted_at IS NULL
           AND id <> ALL(%s)
           AND dst_node_id IN (SELECT id FROM node WHERE repo_node_id = %s
                                  AND node_type = 'codeowners_scope')
        """, (sorted(edges), ctx.repo_node_id))


def extract_wiki(ctx: Context) -> bool:
    """Wiki pages are not exposed by the REST API and require cloning `<repo>.wiki.git`.

    KNOWN LIMITATION: pallets/flask has has_wiki=false, so there is nothing to clone.
    Left as an explicit no-op rather than an unimplemented gap. Consequence for §5.1:
    on this repo `motivated_by` resolves only to issues and PR bodies, never wiki pages.
    """
    log.info("wiki ingestion unsupported for %s — no-op", ctx.settings.target_repo)
    ctx.stats.note_skip("wiki_unsupported")
    return False
