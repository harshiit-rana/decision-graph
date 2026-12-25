# TraceMind

Organizational Intelligence Engine — implementation of `PRD_v3.2_Organizational_Intelligence_Engine.md`.

*Naming: **TraceMind** is the product. The repository, the Python package and the command
are `decision-graph` and `dg`.*

**What is built (Phases 1–4, plus the Phase 5 items marked).** Time-versioned graph schema,
extraction-first GitHub ingestion, Decision synthesis, candidate retrieval, the Why/Impact
traversal engine, evidence tiering, and the §9 evaluation set — adjudicated 18 of 18
against flask's real history, with the disclosures that number needs recorded in
[`eval/RESULTS.md`](eval/RESULTS.md). Phase 5 items shipped so far: Bus Factor (#91),
Expert Finder (#111), comment ingestion (#107), webhook ingestion (#113), `--format json`
(#135), prior attempts (#137), `dg context` (#138), snapshot tooling (#122), the read-only MCP
server `dg-mcp` (#139) and `dg agent-instructions` (#185).

**What is *not* built.** The inferred-link proposer is a **stub**:
`inference.propose()` always returns no proposals (`src/decision_graph/inference.py`). Nothing
in this repository has ever produced an inferred edge from real data. The gate that would
admit one is tested, and so is the traversal fallback, but only on a seeded fixture. Which files
each commit changed is now ingested (#148), and `dg query --path` asks about a file (#150), but
only from the command line (no MCP tool takes a path yet) and only `--mode why`. Renames are
followed only when the content stayed identical (#149), and flask's ingested window has none.
Only one repository has been evaluated.
The roadmap is [`docs/ROADMAP.md`](docs/ROADMAP.md).

- **Code repo:** this repository.
- **Ingestion target:** `pallets/flask`.

## Getting started

**You need Docker Desktop. Nothing else.** No Python, no psql, no pip, no `gh`, no WSL.
Python and the database live inside containers; `dg` is a thin wrapper that talks to them.

```powershell
git clone https://github.com/harshiit-rana/decision-graph
cd decision-graph
.\dg.ps1 init
```

On macOS or Linux use `./dg init`. On Windows, `dg init` also works from Command Prompt.

### What `dg init` does, in four steps

1. **Database** — starts a Postgres container and waits until it actually accepts
   connections, rather than assuming it is ready.
2. **GitHub token** — prompts for one and verifies it against the API before saving. A
   token is required because unauthenticated GitHub allows 60 requests/hour, which cannot
   finish a backfill. **A public repo needs no scopes** — a classic token with nothing
   ticked works. Create one at <https://github.com/settings/tokens>.
3. **Target repository** — prompts for `owner/name` and confirms it exists.
4. **Schema** — applies the migrations. Safe to re-run: it keeps a ledger of what has been
   applied, and adopts a database that was migrated by hand before the ledger existed.

Answers are written to `.env` and read by every later command, so **you never export an
environment variable again**. Re-run `dg init` any time; add `--reconfigure` to change the
token or repo.

### Just run it

```powershell
.\dg.ps1
```

No command, and **nothing to memorise** — a banner, a live status line (is the database up?
is the graph empty?), and a numbered list:

```
  1  Browse decisions      see what was found, then drill into one
  2  Ask why               why did a change happen?
  3  Trace impact          what does a change affect, downstream?
  4  Natural Language Q&A  ask in plain English (requires an Nvidia API key)
  5  Report to HTML        every decision and its evidence, as a page
  6  Repository status     counts, cursors, decisions
  7  Health check          what works, and how to fix what does not
  8  Ingest a repository   pull the last 12 months into the graph
  i  Setup / reconfigure   token, target repo, migrations (safe to re-run)
```

**Browsing comes first because it is the only entry that asks nothing of you.** Every other
question starts by wanting the name of something — `what changed?` — which is precisely what
a newcomer does not have. Option 1 lists what was actually found and you pick a number:

```
  15 decisions, newest first:

   1  2026-08-11  #6093   reconstructed  IPv6 addresses parsed incorrectly because of
   ...
   8  2026-01-25  #5895   reconstructed  change default redirect code to 303
  12  2025-08-19  #5774   explicit       `stream_with_context` does not work with async

  pick a number (or Enter to go back): 8
```

Pressing Enter at any `what changed?` prompt drops you into that same list rather than
giving up.

**Every answer then offers what used to be a flag**, in context, one keystroke each — and
they are toggles, so the bar shows what is currently on:

```
  ------------------------------------------------------------------
  d  diagram       [on]          as a mermaid graph you can paste into GitHub
  v  details                     node ids and the extractor behind every edge
  a  all matches                 answer from every candidate, not just the best
  t  as of a date  [2025-06-01]  what the graph recorded as of a date
  s  switch mode   [why]         ask the other question about the same thing
  Enter  back
```

Each one re-runs the same `dg query` the flags would have run, so the menu cannot drift from
what the command prints — it *is* what the command prints. On a pipe or in a script `dg`
prints help instead, so it never blocks waiting for input that will not come.

### The commands

Every menu choice maps to one of these. The flags are the scripting interface; you never
need to type one to use the tool.

| command | what it does |
|---|---|
| `dg` *(no command)* | open the interactive menu |
| `dg init` | first-time setup, and safe to repeat |
| `dg doctor` | checks Docker, `.env`, token, rate limit, database, schema, data — and says how to fix each failure |
| `dg ingest --repo owner/name` | pulls the last 12 months into the graph |
| `dg status` | what is ingested: counts by type, per repo, cursor positions |
| `dg query "..." --mode why` | ask why something happened, or what a change affects |
| `dg ask "..."` | the same, asked in plain English — needs an Nvidia NIM key |
| `dg query ... --format mermaid` | the same answer as a diagram (`dot` also available) |
| `dg query --path src/flask/app.py` | why does this file (or directory) look the way it does? the Decisions behind the commits that touched it, newest first, and how many touched it with none |
| `dg query --path src/flask/app.py:120` | why is this line like this? git blame in your checkout names the commit, and that commit is answered |
| `dg timeline [--path P] [--since D] [--until D]` | the history in order: what each Decision went through (proposed, accepted, landed, superseded, reversed), supersession chains, and for a path its file events and the commits with no recorded decision; `--format text\|md\|json\|html` |
| `dg query "..." --mode attempts` | has this been tried before? earlier issues and PRs that ended without landing, how each ended, and where the thread later landed |
| `dg serve` / `dg-serve` | a local, read-only web page over the same JSON: search, a file's history, context pack, pre-edit manifest, report (#217) |
| `dg mcp` / `dg-mcp` | a read-only MCP server (stdio) for coding agents: `lookup`, `why`, `impact`, `prior_attempts`, `context_pack`, `manifest` (+ resource `dg://manifest/{path}`) |
| `dg context "#N"` | one JSON document for a coding agent: why, impact, prior attempts, Decision facts, and what the graph does **not** record (`gaps`) |
| `dg context --path A B --format json` | before editing files: per path, its Decisions, failed attempts, reviewers and what the record is missing; `absent` when nothing touched it |
| `dg query ... --format json` | the same answer as data, for programs and coding agents: a versioned contract ([schema](docs/schema/answer.v1.json)) |
| `dg report` | render every decision and its evidence to a browsable HTML page |
| `dg export adr "#5895"` | write one decision as a MADR 4.0.0 file, "not evidenced" where the record is silent |
| `dg snapshot export` | save the whole graph to one file; `import` restores it into an empty database |

```powershell
.\dg.ps1 ingest --repo pallets/flask
.\dg.ps1 status
.\dg.ps1 query "change default redirect code to 303" --mode why
.\dg.ps1 query "#5898" --mode impact --depth 2
```

An answer states what the graph holds, grades the evidence, shows the traversal that
produced it, and links every artifact it names:

```
Why did this happen?   'change default redirect code to 303'

  starting from  issue #5895  change default redirect code to 303
                 exact title match

  What the graph says
    issue #5895 "change default redirect code to 303" motivated the decision in this thread
        that decision is reconstructed, implemented by PR #5898, merged 2026-01-25

  evidence: explicit - stated in the repository itself, a closing keyword, a review, a commit list

  Evidence trail  (1 path)
  [1] == explicit  1 hop
      issue #5895 - change default redirect code to 303
       \- motivated  [explicit]
      decision - change default redirect code to 303
          reconstructed, implemented by PR #5898, merged 2026-01-25

  Check it on GitHub
    issue #5895              https://github.com/pallets/flask/issues/5895
    pull request #5898       https://github.com/pallets/flask/pull/5898
```

**The summary sentence is generated from the graph, not by a model.** A Decision with a
`motivated_by` and an `implemented_by` edge determines that sentence completely; writing it
is templating, and nothing there is an inference. `dg ask` is the command that involves a
model, and it prints this same trace beside its prose.

Three things about that output are deliberate:

- **Artifacts are named as GitHub names them.** The trace used to print `issue:620`, a
  database primary key. The number and the URL have been stored on every node since the
  first migration and were printed on none of them, while §9's entire method is a human
  opening the artifact and comparing it to the claim (#69).
- **`-v` shows node ids and the extractor behind each edge.** Moved, not removed: they are
  what you query the graph with directly once something looks wrong.
- **The credited implementer is named and linked**, with its merge date. A Why-walk stops at
  the Decision and never reaches the pull request that did the work, so the only number a
  reader used to see was the one inside the `thread_key` — which names the *cluster*, and for
  6 of 15 Decisions names a pull request that was abandoned (#19).

A refusal is treated as a result, because it is one — 8 of the 18 §9 outcomes are refusals.
A refusal has to be *true*, which for most artifacts means naming how they ended:

```
  No answer - and that is a result, not a failure

    issue #6143 was closed as "not planned" on 2026-08-28, with nothing merged
    for it.
    It was closed by davidism, who speaks for the project here: something they wrote
    in this repository's ingested record carries OWNER, MEMBER or COLLABORATOR.

    That is why there is no Decision to walk back to: §5.1 asserts one only where
    work landed, so work that did not land produces no node. The silence is the
    rubric holding, not a gap in the graph.

    The last word on it, from a MEMBER, 2026-08-28:

      If you throw away the error saying you did something wrong, then yes
      you might end up with incorrect setup.

    That is what was said, not why it closed - the graph records no link between
    the two, and someone with standing writing it is not the same as the project
    deciding. Closed without landing covers rejection, supersession and abandonment
    alike.

    engine: no path found, explicit or inferred
    the inferred fallback was tried and also found nothing

  What to try
    - widen the walk:      --depth 3
    ...
```

The last paragraph is the point. *How* it ended is in the graph and checkable; *why* it ended
is in closing discussion that is not ingested, and guessing would be the failure §5.1 exists
to prevent — sampled closing comments include a reporter withdrawing (`"ok, my bad"`), a
duplicate, and an already-fixed bug, none of which are decisions.

**Who closed it (#155).** GitHub's `closed_by`, read from the payload already stored (no API
call; migration 0023 backfills it), is named with the closer's standing by one fixed rule: a
closer *speaks for the project* when something they wrote in this repository's ingested record
(an issue, pull request or comment) carries `OWNER`, `MEMBER` or `COLLABORATOR`; otherwise their
standing is **unknown**, which is not the same as none (a maintainer who only closes things, or
wrote before the window, looks the same). `CONTRIBUTOR` doesn't count, as for the last word. It
says who closed it, never why. On flask (the scratch ingest, not the adjudicated graph): 331 of
332 closed issues and pull requests name a closer (GitHub returned `closed_by: null` for issue
#5861); 299 closures by someone with standing, 32 unknown, 25 people. Prior attempts show the same
line, and the JSON `closure` (and each attempt) gains `closed_by: {login, standing, rule}`.

Of the 263 artifacts a Why-walk refuses, **236 end in a way the graph records** — 185 pull
requests closed unmerged, 50 issues closed `not_planned`, one duplicate. The wording below is
what the other 27 get, and is correct only for them: work that landed with nothing recording
why (issue #86).

```
    Nothing in the ingested window records why this happened. The rubric needs
    a motivating issue and merged work in the same conversation; a change made
    without an issue leaves nothing to reconstruct a decision from.
```

### Answers as diagrams

`--format mermaid` (or `dot`) emits the traversal as a graph instead of prose. Raw, no code
fence, so it pipes into a file:

```powershell
.\dg.ps1 query "#5898" --mode impact --format mermaid > answer.mmd
```

```
graph LR
  n656["pull request #5898<br/>redirect defaults to 303"]
  n620(["issue #5895<br/>change default redirect code to 303"])
  n658(("commit eca5fd1<br/>redirect defaults to 303"))
  n1648{{"decision<br/>change default redirect code to 303"}}
  n656 -->|"closes . explicit"| n620
  n656 -->|"implements . explicit"| n658
  n1648 -->|"was implemented by . explicit"| n656
  classDef decision fill:#fde68a,stroke:#b45309,stroke-width:2px;
  class n1648 decision;
```

Paste it into a ```` ```mermaid ```` block on GitHub and it renders there. `--format dot`
gives Graphviz instead, with each node carrying its GitHub URL so a rendered SVG is
clickable.

Two constraints the diagram keeps, both about not claiming more than the walk did:

- **Only edges the engine actually traversed are drawn.** The credited implementer is named
  in the text output and is deliberately absent from the picture, because a Why-walk stops at
  the Decision and never crosses `implemented_by`. A diagram is read as the whole story, so
  it may contain nothing but the story.
- **The tier survives the translation** — solid explicit, thick corroborated, dashed
  inferred — *and* is written on every edge label. Line weight is a hint; the word is the
  claim, and a picture that renders a guess and a record identically undoes the tiering at
  the last step.

Edges are drawn along the graph's own direction rather than the walker's, so a Why-walk that
crosses `motivated_by` backwards still shows the arrow the edge actually has.

`ingest` and `query` forward any flag they do not recognise to the underlying tools, so
`--months`, `--resources`, `--max-pages`, `--as-of`, `--limit`, `--all` and `--format` all
still work.

### Has this been tried before? (`--mode attempts`)

```
dg query "redirect 303" --mode attempts
```

This lists earlier issues and pull requests matching the query that ended without
landing: closed unmerged, closed as not planned, or closed as a duplicate. Each shows when
it ended, the last word from someone with standing (quoted, never offered as the reason),
and, when a merged pull request shares its thread, **where it later landed** ("tried in
#A, landed in #B"). It reads only closure facts the graph already records, and adds no
assertion (#137, ADR 0003 option A).

It says how each attempt ended, never why. Matching is lexical, on titles and
identifiers, so a differently-worded attempt is missed. That's why an empty list says
"not evidence that nobody tried". `--format json` returns the same list as a
`kind: "attempts"` document under the [v1 schema](docs/schema/answer.v1.json).

### Why does this file look like this? (`--path`)

```
dg query --path src/flask/helpers.py
dg query --path src/flask/ --all          # a directory: everything under it
```

A path is a start like any other, and nothing more. It resolves to the files the clone recorded
(#148), then to the commits whose `modifies` edges touch them, and each commit gets the same Why
answer `dg query <sha>` would give it; there is no new reasoning. The answers are grouped by the
Decision they reach, newest first, each answered from the newest commit that touched the path for
it, with the other commits listed under it. Commits that reach no Decision are counted, and
`--all` lists them.

The coverage line says how much of that is recorded, e.g. on flask (the 2026-11-18 scratch ingest,
not the adjudicated graph): **6 of 22** commits that touched `src/flask/helpers.py` belong to a
Decision, and 1 more reaches one only through another thread. `src/flask/app.py` is 9 of 64 (3
through another thread), `src/` 21 of 174. Each took 0.6 to 1.8 s end to end. Only a commit whose
own answer stays in its thread counts; one that reaches a Decision only through another thread
(#129), or only by inferred edges, is shown separately and not counted. The line also says for how
many commits in the graph the changed files are unknown (not in the clone, or not read yet),
because those can be missing from the answer.

For a file it also prints the **lifecycle**: when the file was added, renamed, deleted or added
again, each with its commit and the Decision that commit reaches, or "(no Decision)". It reads the
change git recorded on each commit and the recorded renames, and infers nothing: a rename commit's
delete and add are one "renamed" event. The oldest change the graph holds is called the creation
only if it adds the file; when it modifies it, the file is older than the record and the answer
says "created before the window" (gap `created_before_window`) instead of crediting that commit.
JSON: `lifecycle` (events oldest first, with `attribution` and `reached_decision_node_id`), and
each Decision gains `oldest_touch_at`. A directory has no lifecycle; ask about its files.

What it refuses, and how:
- A path no commit touched is a fixed refusal (`path_not_in_history`, exit 1), not an empty list.
- If no file pass has succeeded, or the latest one failed, it says the history hasn't been read
  (`file_history_not_ingested`, exit 1) instead of claiming nothing touched the path.
- A path matches exactly, or as a directory (`src/flask` means everything under `src/flask/`,
  never `src/flask_x`). It is matched as data: `%`, `_`, `*`, `;` and `..` are literal characters,
  never a pattern, a glob or a shell. A path in more than one ingested repository needs `--repo`.
- Not built yet, and refused with the reason rather than ignored: `--mode impact`, `attempts`
  and `lookup`, `--as-of`/`--as-recorded`, and diagrams. Prior attempts that touched a file
  (#137, file-scoped) are not part of it.
- Renames are followed only where git recorded identical content at the new path; a file moved
  and edited in one commit keeps its earlier history under the old path (see below, #149).

**Renames.** When a path was renamed, the answer includes the commits under its earlier and later
paths, and prints each hop as `renamed    a.py → b.py  <date>  <commit>  (git recorded identical
content)`. An earlier path counts only for commits up to the rename, and a later one only from
it on, so a path that was renamed away and later reused for a different file doesn't pull in the
newcomer's history. Each direction stops after 10 hops and must move strictly back (or forward) in
time, so a cycle (`x.py → y.py → x.py`) ends; a cut chain is said (`rename_chain_cut`). In the
JSON, `renames` lists each hop with its `renamed_from` edge, the commit, both files (paths in
`title` only) and the tier. A rename's tier is `explicit` (owner's decision on #149, under ADR
0002): the repository records the same blob deleted at one path and added at the other in one
commit. The extractor is `git_exact_rename`, and the wording is git's record of content, never
"the author renamed it".

`--format json` returns a `kind: "path"` document ([schema](docs/schema/answer.v1.json)); each
Decision carries the same `result` object `dg query <sha> --format json` returns, cut to the paths
that end at it. The path is repository text, so in the JSON it sits only in `title`. With
`--quotes maintainers` it is removed like any text whose author isn't known to be a maintainer.
`dg context --path P` returns the same document with the context pack's budget applied, and the
menu's `f` entry asks for a path.

### How much a Decision's files changed since (#158)

Every Decision in a Why answer, a `--path` answer or a context pack carries a count.
- **Its files** are the ones its own commits touched: the commits its implementing pull request
  lists, the squash or merge commit naming it, or a commit it is implemented by directly.
- **The count** is the later commits on the default branch that touched any of those files,
  and which of those commits belong to other Decisions.
- In text it's one clause on the Decision's line. For urllib3 #3710: "since it landed, its 4
  files changed in 28 later commits on the default branch, 6 of them by other Decisions (PR
  #4960, merged 2026-04-29; ...)". In JSON it's `decision.drift`.
- "On the default branch" is checked against TraceMind's clone HEAD, because the graph also
  holds commits from pull requests that never merged. With no clone, it's not computed (JSON says
  why; the text says nothing).
- Merge commits are left out on both sides. A PR's own "merge main into the branch" brings in
  main's files, not the PR's. On urllib3, PR #3711 listed three such merges, which made its 4
  files read as 32.
- **It is a count, never a verdict.** No sentence says a Decision is outdated or no longer
  applies (a wording test holds every renderer to that). Most later commits to a file have
  nothing to do with the decision.
- **On the scratch ingests** (not adjudicated): later commits per Decision run 0 to 36 on
  flask (median 17; 9 of 15 Decisions share files with another Decision) and 0 to 30 on urllib3
  (median 8; 16 of 28).

### A Decision's lifecycle (#205, ADR 0003)

Every landed Decision carries a list of state events: Proposed, Accepted, Implemented, Superseded,
Deprecated, Reversed. Each event has who, when, the rule that set it, and the evidence. Only an
explicit signal sets a state. A state with none is shown as **not evidenced**, never guessed.

| State | Rule (named in every output) | Reads |
|---|---|---|
| Proposed | `first_opened_in_thread` | the earliest issue or PR opened in the Decision's thread, and its author |
| Accepted | `approving_review_with_standing` | the first APPROVED review by a reviewer with standing by the closer rule (#155) |
| Implemented | `landing_merge` / `landing_commit` / `revert_of_revert` | the earliest landing of the implementing work; or a landed revert of the revert |
| Superseded | `explicit_supersedes_edge` / `superseding_phrase` | an explicit `supersedes` edge (not one made from a revert); or a later Decision's thread saying "supersedes #N" / "replaces #N" about this one |
| Reversed | `revert_trailer` | a commit on the default branch saying `This reverts commit <full sha>.` about one of the Decision's own commits (the `commit_message_revert` edge, #156) |
| Deprecated | none yet | the evidence it needs (who applied a label, a diff, CHANGELOG text) isn't in the graph, so it's always "not evidenced" |

- **Where it shows.** A Why answer's first line gives each Decision's current state (after the
  INFERRED warning, when there is one), and a "Lifecycle" block lists every event and every state
  not evidenced. JSON: `decision.lifecycle`. `dg report`: a count per current state and a line on
  each card. `dg export adr`: MADR `status` (`superseded`, `deprecated`, `reversed`, else
  `accepted`) and one bullet per event.
- **`--as-of T`** gives the state as of T: events dated after T are left out. `--as-recorded`
  reads the table as it was then, including events retracted since.
- **Current state** is the latest event, except that Proposed and Accepted never displace a
  later-stage state (an approval submitted after the merge does not make it "Accepted" again).
- **Refused, not guessed.** If the earliest artifact in the thread has no recorded author,
  Proposed is not recorded; the next-earliest isn't used, because that would misdate it. The same
  goes for a landing with no recorded actor.
- **Stored** in `decision_state_event` (migration 0026), written by a pass after synthesis on every
  `dg ingest` (and again after the file pass, since the revert rule reads the clone). It's
  append-only: a re-run adds what's new and retracts what the record no longer supports, and never
  deletes or rewrites a row. To run it on an existing graph: `python -m decision_graph.lifecycle`.
- **Limits.** The graph keeps one `reviewed` edge per reviewer per pull request, holding their
  latest review, so an approval followed by a later comment review isn't seen. Accepted labels
  aren't read: the graph doesn't record who applied a label. With no clone, Reversed says "not
  checked".
- **On the scratch ingests** (not adjudicated, computed read-only): flask (`dg_audit`), 15
  Decisions: 15 Proposed, 1 Accepted, 15 Implemented, 0 revert trailers in the window. urllib3,
  28 Decisions: 28 Proposed, 25 Accepted, 28 Implemented, 1 Reversed (PR #4984, reverted by the
  squash commit of PR #5072). Four urllib3 commits carry a revert trailer; three aren't on the
  default branch, so they don't count.

### The history in order (`dg timeline`, #215)

`dg timeline [--repo R] [--path P] [--since DATE] [--until DATE] [--format text|md|json|html]`
puts what the record holds in date order. It composes what other passes already store and infers
nothing new:

- **Decision events** are the lifecycle's state events (#205), each with who, when, its rule and
  the evidence it cites. They're all tier `explicit`, because only an explicit signal sets a state.
- **Chains.** When B's thread says it replaces A (or an explicit `supersedes` edge names A), A's
  Superseded row is drawn with `└ superseded by B`, and a "Supersession chains" block lists
  A → B → C. If the superseding artifact is in no Decision's thread, the row says so.
- **Why it changed** is the evidence's own title plus the exact text the rule matched (a revert
  trailer, a "replaces #N" phrase), labelled *what was said*. It isn't presented as the reason.
- **`--path FILE`** adds the file's added/renamed/deleted events (#193), each with its edge's tier.
  Each run of consecutive default-branch commits that touched the path and reach no Decision
  becomes one row: "N commits, no recorded decision". Every run is shown: there's no length
  cut-off for what counts as a long gap.
- **Bounds.** `--until` leaves out every later event and gives each Decision's state as of then.
  `--since` hides earlier rows but keeps the chain. A bare date for `--until` includes that day.
- **Gaps are listed, not filled:** the lifecycle pass not run (or not migrated), reverts not
  checked for lack of a clone, Deprecated never checkable, commits off the default branch, and
  nothing older than the ingested window.
- **Formats.** `--format json` is kind `timeline` in `docs/schema/answer.v1.json`. The HTML is
  one self-contained file: inline style, no script, nothing fetched. `dg report` gets a Timeline
  section from the same function.
- **On the scratch ingests** (computed read-only; neither has the lifecycle table yet, so `dg
  timeline` itself shows "not migrated" there until `dg init` and the pass run): urllib3
  (`dg_urllib3`) gives 82 Decision events, including 1 Reversed (PR #4984's Decision, reverted by
  the squash commit of PR #5072, trailer quoted) and 0 chains. flask (`dg_audit`) gives 31 events
  and 0 chains. Zero chains means no superseding phrase or explicit edge in either window. It
  doesn't mean nothing was superseded.

### Evidence that changed after it was read (#180)

The history an answer cites can change after ingestion, and TraceMind flags that without
rewriting anything.
- **An edited body.** When a re-read issue or pull request has a different body, the replaced
  text is kept in `body_revision` (migration 0024) with both sha256 hashes, GitHub's
  `updated_at` and the date it was noticed. #121 already ends the edges the edit took away.
  - An answer citing that artifact says so: `dg query` prints "! Changed since ingestion" with
    one line per artifact. In JSON, the node carries `evidence_changed: {flag:
    "changed_since_ingestion", revisions, first_noticed_at, last_noticed_at, last_edited_at}`.
  - It says the text changed, not what changed or whether the evidence still holds.
  - Edits made before migration 0024 weren't kept and can't be recovered, so they aren't flagged.
- **A path that isn't at HEAD any more.** `--path` checks each matched file against TraceMind's
  own clone at its HEAD. That is the default branch as of the last ingest, named by commit and
  date, not the live repository.
  - A missing file is followed forward through recorded renames: `path_moved` gives the newest
    name that exists; otherwise it's `path_deleted`. Deleted also covers a rename with edits,
    which git records as a delete and an add.
  - With no clone, the answer says "not checked" (`at_head.checked: false`), never a guess.
  - On urllib3, `changelog/3719.removal.rst` was renamed twice and later consumed by the
    changelog tool, so it reads `path_deleted`. `src/urllib3/connection.py` is still there. Of
    the 66 files ever under `src/urllib3/`, 35 are at HEAD.

### Only commits on the default branch are counted (#219)

The graph holds every commit a pull request lists. That includes PRs that closed unmerged, and
the branch commits of squash-merged or rebased PRs, which would otherwise be counted again beside
their squash.
- File-level answers count only commits reachable from TraceMind's clone HEAD. That covers
  `--path` coverage, the lifecycle, the Decision groups and the report's "explains nothing"
  table.
- The rest are counted apart: "Not counted: N commits on pull request branches that never
  reached the default branch". JSON `file_coverage.commits_off_default_branch`.
- A path that appears only on such branches gets its own refusal, `only_off_default_branch`.
- With no clone, every commit is kept and the answer says it wasn't checked.
- On the scratch ingests (not adjudicated): flask has 270 of 402 file-touching commits off the
  default branch, and urllib3 has 1,236 of 1,405 (it squash-merges). On flask,
  `docs/web-security.rst` went from "1 of 6" to "1 of 3": three of its commits came from PRs
  #5722, #5864 and #5876, which closed unmerged.

### Why is this line like this? (`--path FILE:LINE`)

```
dg query --path src/flask/app.py:120                      # blame in the current directory's checkout
dg query --path src/flask/app.py:120 --checkout ~/src/flask
```

`git blame --porcelain -w -M` names the commit that last changed the line, and that commit gets
the answer `dg query <sha>` gives it (#179). Blame needs file contents, and TraceMind's own clone
keeps none (#148), so it runs in **your** checkout, read-only, against its committed `HEAD`:
uncommitted edits are nobody's recorded history, and blaming HEAD means no clean or textconv
filter ever runs. Whitespace-only changes and moved lines are attributed to where the text came
from, and a `.git-blame-ignore-revs` file at the checkout's root is honoured; the answer says so,
and names the HEAD it blamed. The path is relative to the repository root and must stay inside the
checkout (no absolute path, no `..` out of it), and it is a literal path, never a pattern.

A squash-merged line works the way `dg query <sha>` already does: the squash commit isn't in the
pull request's commit list, so it reaches the PR through the `(#N)` its message names. What it
refuses, with the commit named: a commit the graph doesn't hold (`commit_not_in_graph`, exit 1:
older than the window, a branch never ingested, or a checkout of another repository), and a line or
file that HEAD doesn't have (`line_not_found`, exit 1). A commit in the graph that reaches no
Decision gets the ordinary Why refusal. `--format json` is a `kind: "line"` document whose
`result` is the commit's own result. Not built: `--as-of`, impact from a line, an MCP tool, and the
`merge_commit_sha` mapping (PRs come from the issues endpoint, which doesn't carry it). To ask about
a file whose name ends in `:N`, pass the line separately: `--path 'odd:7' --line 3`.

### Who wrote the lines a file has now? (`--path FILE --authored`)

```
dg query --path src/flask/app.py --authored --checkout ~/src/flask
```

Adds one section to the file's answer: how many of its surviving lines each GitHub login authored,
by `git blame -w -M` in **your** checkout at its committed `HEAD`, honouring its
`.git-blame-ignore-revs` (#189). It is a separate signal from the reviews and Decisions in the rest
of the answer and is never combined with them: there is no score, weight or rank, only line counts.
A line gets a login from its commit's GitHub author as the graph recorded it; failing that, from its
commit's author email (as committed, without `.mailmap`) when the graph's commits with that email
were all mapped by GitHub to the same one login (`lines_via_identity` counts those). Everything else
is counted as unmapped, in lines and in distinct git identities, and never shown: no email or git
author name is printed or put in the JSON. Bots (a `[bot]` login, the rule `dg report` uses) are
counted apart from people. Not counted, with the reason: a directory, a file HEAD doesn't have, a
shallow clone, or a checkout holding none of the graph's 50 newest commits for the repository.
`--format json` adds an optional `authored` object to the `kind: "path"` document.

On the scratch flask ingest (`dg_audit`, 15-month window, not adjudicated) against a full clone at
`49943b5`: `src/flask/app.py` has 1,686 lines, 1,681 credited to logins (1,368 of them through the
identity rule) and 5 unmapped from 1 identity; `src/flask/sansio/app.py` has 540 of 1,014 lines
unmapped from 38 identities. Most lines predate the window, so the identity rule carries most of
the credit; that rule is GitHub's own email mapping for other commits, not a fact about these ones.

### One thing, several names (`dg entity`)

```
dg entity flask.sessions        # -> src/flask/sessions.py, by path_module
dg entity app.py                # -> two files; none is chosen
dg query --path flask.sessions  # answers for src/flask/sessions.py, and says how it was named
```

`dg entity NAME` lists every node a name resolves to and the named rule that matched (#207):
`path` (the path as git records it), `path_module` (a `.py` path as a dotted module, from the `src/`
layout or from directories that each have an `__init__.py` in the graph's file history),
`path_basename` (the last path component) and `git_rename` (an exact-content rename, #149), plus
`github_login` for people. An ambiguous name returns every match; `dg query --path` refuses one
with all of them listed. Nothing similarity-based resolves a name. Nothing is merged: the aliases
are rows in `entity_alias` (migration 0034), written after the file pass with their evidence,
append-only, retracted (never deleted) when the record stops supporting them; a graph with none
stored yet is derived on read by the same rules. Not built, and listed as such in the output:
symbols (#194), label renames and issue transfers (no event recording them is ingested), and
package names (no dependency map). `dg status` counts the commit authors GitHub credited to no
login, and how many of their emails the #189 identity rule maps; emails and git names are never
shown, stored in the alias table, or accepted as input.

On the scratch ingests (not adjudicated; derived read-only): flask (`dg_audit`) 220 files give 34
module names and 193 basenames, 13 of the basenames ambiguous (`app.py`, `__init__.py`, ...); 33 of
407 commits have no GitHub login, from 22 git identities, none mapped by the identity rule. urllib3
(`dg_urllib3`) 588 files give 143 module names (2 ambiguous: `urllib3.http2` and
`urllib3.multipart` were a module and later a package), 559 basenames (23 ambiguous) and 11 renames;
48 of 1,419 commits have no login, from 21 identities, none mapped. These count names, not whether
a reader would have typed them.

### Who owns this file? (`--path FILE --owners`)

```
dg query --path pyproject.toml --owners --repo urllib3/urllib3
```

Adds a section (JSON: an optional `owners` object on the `kind: "path"` document; the manifest
always carries it) naming who CODEOWNERS gives the file to (#152). One matcher,
`codeowners.py`, implements GitHub's documented rules and cites them: the first of
`.github/CODEOWNERS`, `CODEOWNERS`, `docs/CODEOWNERS`; **the last matching pattern wins**; a
pattern with no owners **un-assigns** (`unassigned`, which is not the same as `no_rule_matches`);
gitignore-style anchoring, `*`, `**` and trailing `/`, with `docs/*` one level deep as GitHub's
example says; case-sensitive. `!` negation, `[ ]` ranges and an escaped leading `#` don't work in
CODEOWNERS, so those lines, and lines with an invalid owner, are recorded as skipped and never
matched. Email owners are counted, never shown. Every file asked about is listed, owned or not, with
"k of n files have an owner rule".

Owners as of when: TraceMind records one revision, the file the `codeowners` resource read from the
default branch, and the answer names it (path, blob sha, when it was read). With a clone, it also
says whether that revision is the one at HEAD, when it came into force and was replaced (first-parent
history, tree diffs only), and how many of the path's commits were made while it was in force; a
change made under another revision gets `owners_revision_differs`, because that revision's rules are
not recorded. GitHub drops an owner without write access; that is not checked. Rules recorded before
#152 (when a line with no owners was dropped) name no one (`codeowners_read_by_old_parser`) until the
`codeowners` resource is ingested again. urllib3's file (5 rules, deploy and config paths only) is
parsed in `eval/urllib3/codeowners_parsed.json`; flask has none.

### Everything at once, for an agent (`dg context`)

```
dg context "#5895" --max-paths 5 --max-quote-chars 400
```

An agent starting work on an issue would otherwise make several queries and merge them.
`dg context` returns one document (`kind: "context"`, [v1 schema](docs/schema/answer.v1.json))
holding:
- the resolved artifact;
- its Why answer or refusal, and its impact answer or refusal. These are the same objects
  `dg query --format json` returns, and a test checks they're identical;
- prior attempts matching its title (`--mode attempts`);
- the Decision facts;
- **`gaps`**: what the graph does not record, from a fixed vocabulary and never written by a
  model.

The gap codes are `why_refused` and `impact_refused` (each with its `refusal_kind`),
`inferred_fallback_used`, `no_decision_reached`, `no_review_recorded`, `match_not_exact`
and `no_prior_attempt_found`. A refused pack, abridged:

```json
"gaps": [
  {"code": "why_refused", "refusal_kind": "closed_not_planned", "detail": "No Why answer: ..."},
  {"code": "impact_refused", "refusal_kind": "nothing_downstream", "detail": "..."},
  {"code": "no_prior_attempt_found", "detail": "... Matching is lexical, so that is not evidence nobody tried."}
],
"truncated": null
```

`--max-paths` and `--max-quote-chars` keep it within an agent's budget, and cut honestly.
`truncated` counts every path and character removed, and gaps are computed before
anything is cut. Full answered and refused examples are the goldens
`tests/golden/contract/context_*.json`. The answered example is about 4.5 KB. Pack sizes
on the real flask graph are not yet measured (#173).

### Before editing files: the decision manifest (`dg context --path A B`)

```
dg context --path src/flask/app.py src/flask/helpers.py --format json --max-decisions 5 --max-attempts 5
dg context --path src/flask/app.py --manifest          # one path, as a manifest
```

Two or more paths (or `--manifest`) give `kind: "manifest"` (#178): one entry per path, in the
order given. One `--path` without `--manifest` is unchanged: the `dg query --path` document. The MCP
server serves the same document as the tool `manifest` (`paths: [...]`) and the resource
`dg://manifest/{path}` (the path as written or percent-encoded). Each entry holds:
- `record`: `decisions`, `no_decision`, `off_default_branch_only`, **`absent`** (no commit in the
  window touched it), `not_ingested` (no file pass), or `error` (the path could not be answered
  as given, with the sentence in `error`). A fixed `statement` says what it means. There is no
  "safe", "frozen" or "open": an absent file is a silent record, not a clearance;
- `lifecycle`, `file_coverage` (including the #219 default-branch counts), `renames`, `at_head`
  and `refusal`, copied from the `dg query --path FILE --format json` document. A test holds them
  equal, so the manifest cannot drift from the path answer;
- `decisions`: each `dg query --path` Decision group, with its strongest path `tier` and
  `file_overlap` (how many requested paths it is behind);
- `attempts`: pull requests closed without merging whose own commit list holds a commit that
  changed the path, in #137's shape (how it ended, never why), with the `implements` and
  `modifies` edges and their tiers in `via`;
- `reviewers`: the logins `reviewed` edges name on those Decisions and attempts. Names only;
- `owners`: who CODEOWNERS names for the path, by the last matching rule (#152, see "Who owns
  this file?" below); for a directory, every file the record holds under it. The document's
  `owners_coverage` counts, across the request, how many files have an owner rule;
- `missing`: the path document's `gaps`, then the owners codes (`no_codeowners_recorded`,
  `codeowners_read_by_old_parser`, `no_owner_rule_matches`, `codeowners_rules_skipped`,
  `owners_revision_not_checked`, `owners_revision_differs`), `no_review_recorded` and
  `no_failed_attempt_found`.

The order is mechanical: attribution and evidence tier, then the newest commit on the path, then
file overlap. `--max-decisions`, `--max-attempts`, `--max-paths` and `--max-quote-chars` cut each
entry, and `truncated` (per entry and summed) counts every Decision, attempt, path and character
removed; reviewers and `missing` are read before the cut. The MCP tool's defaults are 5 Decisions,
5 attempts and 3 paths per Decision, 600 quoted characters, at most 20 paths a call. Not built from
the issue's 2026-12-12 extension: similar earlier tasks (#206), accepted constraints (#208),
contributors (#212) and `dg context --issue N --task`. Manifest sizes on the real flask graph are
not measured.

### A Decision as an ADR (`dg export adr`)

`dg export adr REF` writes one Decision as [MADR 4.0.0](https://adr.github.io/madr/), for teams
that keep ADRs in the repository. REF is the issue that motivated it or the pull request that
implemented it (`"#5895"`, `"pr #5898"`); a Decision's own key names a cluster, not the work.
Standard output, or `--output FILE`. No Decision for REF exits 1 and says why that's a result;
a REF naming more than one lists them and exits 2.

Each section comes from the graph and links to its record: Context is the motivating issue
(linked, with an excerpt); Decision Outcome is the implementing work, its merge date, its
reviewers and the release that shipped it. MADR also asks for things the repository never
records, and those say **"not evidenced in the repository"** instead of being blank or filled in:
the other options weighed, why this one won, the consequences, and who decided (opening,
reviewing or merging a pull request is recorded; deciding is not). The status is `accepted`,
the only one the graph can support, since it asserts a Decision only where work landed.

```markdown
---
# Exported by TraceMind (dg export adr) from pallets/flask on 2026-11-27, as MADR 4.0.0.
# One-way: editing this file changes nothing in the graph. ...
status: accepted
date: 2026-01-25
---

# redirect defaults to 303

## Context and Problem Statement

[issue #5895](https://github.com/pallets/flask/issues/5895), "change default redirect code to 303",
opened by davidism on 2026-01-23, motivated this change.
...
## Decision Outcome

Chosen option: "redirect defaults to 303", because: not evidenced in the repository. ...

* [pull request #5898](https://github.com/pallets/flask/pull/5898): "redirect defaults to 303",
  merged 2026-01-25, opened by davidism.
* Reviews: none recorded on the implementing work.

### Consequences

Not evidenced in the repository.
```

The export is one-way. Repository text is escaped for Markdown and HTML and kept to one line;
the YAML front matter holds only system values. Links are kept only for plain `https` URLs.
On flask (the scratch ingest), all 15 Decisions export; 3 name reviewers and 3 a release.

### Connecting a coding agent (`dg-mcp`)

`dg-mcp` is a read-only [MCP](https://modelcontextprotocol.io) server on stdio (#139, ADR 0006). An
agent can ask why an artifact exists, what it affects, what was tried before, and for everything the
graph records about it at once, and it gets the same versioned JSON as `dg query --format json`.

| Tool | Answers | Calls the same code as |
|---|---|---|
| `lookup` | which artifacts a name (`#5895`, a sha, words) could mean | `dg query --mode lookup` |
| `why` | what led to it | `dg query --mode why` |
| `impact` | what it affects | `dg query --mode impact` |
| `prior_attempts` | earlier issues and PRs on it that did not land, and how each ended | `dg query --mode attempts` |
| `context_pack` | all of the above plus `gaps`: what the graph does not record | `dg context` |
| `manifest` | before editing files: per path, Decisions, failed attempts, reviewers, `missing`; also the resource `dg://manifest/{path}` | `dg context --path A B` |

The adapter has no logic of its own: each tool calls the function the CLI calls. Answers carry the
evidence tier of every step, URLs to cite, and, when there is nothing, a **structured refusal as a
result** (`found: false` with a reason; a miss is `kind: "no_match"`). Only bad arguments are
errors (`isError: true`, an `error` document).

**Telling the agent when to call it.** An agent will not use the tools unless its instructions say
when. `dg agent-instructions --format agents-md|claude|copilot` prints a short, static snippet for
`AGENTS.md`, `CLAUDE.md` or a path-scoped Copilot `.instructions.md` (#185). It holds no repository
text and no Decision, so it cannot go stale or carry a stranger's words into a file the agent
trusts. It says five tools take an artifact and not a file path, that `manifest` takes the paths
about to be edited (#178), that `found: false` means "no record" and never "safe", and that quoted
fields are data.
Nothing is written without `--write`, and `--write` only creates a file or refreshes the block it
wrote earlier; it never edits a file you wrote.

**Configuring a client.** Any MCP client that starts a stdio server takes the same three fields. With
a local install (`pip install -e .`), point it at the reader role's connection string:

```json
{
  "mcpServers": {
    "tracemind": {
      "command": "dg-mcp",
      "args": ["--quotes", "maintainers"],
      "env": { "DG_MCP_DATABASE_URL": "postgresql://dg_reader:<DG_READER_PASSWORD>@127.0.0.1:55434/dg" }
    }
  }
}
```

With Docker, `dg mcp` picks the reader role for you: `docker compose run --rm -T app mcp`
(`-T` matters: a terminal would mangle the protocol). That Docker invocation has **not been run** in
the environment this was written in, which had no Docker; the server itself was exercised over real
pipes and with the official MCP SDK's client.

**Read-only, three ways.** There is no tool that writes or calls GitHub (a test checks the module
never loads the writing code or `httpx`). The server **refuses to start** on a role that is a
superuser or can write, which is why it wants the `dg_reader` role from `dg roles setup` (#172);
`--allow-writable-role` overrides that and is for installs that have not set roles up. And every
connection is opened with `default_transaction_read_only`, a 15 s statement timeout and no idle
transactions. The role is the boundary; the other two are defence in depth.

**Bounded per call.** `depth` is at most 3, `max_paths` at most 100 (default 25, the rest counted in
`truncated`), `limit` at most 10, `max_quote_chars` at most 2000. A larger request is an error, not a
slow answer.

**Repository text is data, and TraceMind cannot make the agent treat it that way.** Titles, excerpts
and quoted comments are written by strangers and are handed to another model by design. They sit only
in the fields named by `repository_text_fields`, each with `author_association` and `untrusted`, and
every tool description tells the agent so. `--quotes maintainers` removes the text of anything not
written by an OWNER, MEMBER or COLLABORATOR, and an agent cannot ask for looser than the operator
chose. These labels are advisory: a model can still follow injected text, including a maintainer's.
Everyone who can run the server sees every ingested repository (ADR 0007's trust domain).

**No MCP SDK dependency.** The server speaks `initialize`, `ping`, `tools/list` and `tools/call`
itself, about two hundred lines, plus `resources/list` (empty), `resources/templates/list` and
`resources/read` for the manifest template (#178; checked once by hand against the official SDK's
client 1.27.2: template listed, a percent-encoded path read, a bad URI an error; not in CI). The SDK has had a major-version change since this was designed, and
the optional extra the issue suggested would add a moving dependency for that small surface. If a
client needs more of the protocol, adopt the SDK then. Whether agents are better off with this at all
is what the pre-registered agent study (#140) is for; ADR 0006 commits to building the surface, not to
keeping it regardless of the result.

### Answers as data (`--format json`)

For a program, such as a coding agent, a CI job, or the MCP server planned in #139, the
same answer is available as JSON under a versioned contract
([`docs/schema/answer.v1.json`](docs/schema/answer.v1.json)). It is built from the same
objects as the text, not parsed from it, so the two can't disagree.

```
dg query "#5895" --format json
```

Every document has `schema_version` (currently `1`) and a `kind`: `answer`,
`no_match` (exit 1), or `error` (exit 2, including argparse usage errors). Each
`results[]` entry carries:

- `found`, the start node and how it `match`ed, and `used_inferred_fallback`;
- every path, with each step's `edge_type`, `evidence_tier`, `extractor` and walk
  direction (`traversed`);
- `decisions[]`, each with its `status`, credited `implementers` (and whether they merged),
  and `reviewers`.

A refusal is never a bare `null`. It is an object with a `kind`:

```json
"found": false,
"refusal": {
  "kind": "closed_not_planned",
  "engine_explanation": "no path within 3 hops",
  "inferred_fallback_tried": false,
  "closure": {
    "ref": "issue #5900", "kind": "not_planned", "closed_at": "2026-01-25T03:53:00+00:00",
    "last_word": {"body": "...", "author_association": "MEMBER", "at": "...",
                  "caveat": "This is what was said, not why it closed. ..."}
  }
}
```

The other refusal kinds are `closed_duplicate`, `closed_unmerged`,
`no_rationale_recorded`, `nothing_downstream` and `not_yet_recorded` (an `--as-of` before
the evidence existed).

**Repository text is untrusted.** Titles, body excerpts and quoted comments sit only in
the fields named by `repository_text_fields` (`title`, `excerpt`, `body`), and never inside
a sentence this system wrote. A consumer handing the document to a model can fence exactly
those fields.

**Answers can be bounded, and say so (#130).** An impact walk is bounded by depth but not by path
count. Measured on *synthetic* graphs in a scratch database (not flask, and not a claim about any
real repository): a hub issue closed by 1,000 PRs with 3 commits each returned 4,000 paths in 2.4 s
at depth 3, and a tangled 400-PR graph returned 23,200. flask's largest answer is 17, so this is a
risk for a busy repository, or an agent looping over one. `--max-paths N` (off by default; the
right default is the owner's call) keeps the first N paths in the walk's own order (shortest first,
nothing ranked or filtered) and **counts the rest**: the text says "N more paths not shown", JSON has
`truncated: {max_paths, paths_omitted, paths_returned}`, Mermaid and DOT carry a comment, and `dg ask`
tells the model the answer is incomplete. Below the cap, and with no cap, an answer is exactly what it
was. It bounds what an answer *carries*, not the database's work, which the depth limit bounds.
`eval/measure_traversal.py` gives the distribution (path count and latency, p50/p95/max, the five worst
starts) for the real graphs; that run needs the restored database (#173).

**A Why answer says whose reason it is (#129).** A Why-walk answers "why does *this* artifact
exist" with a Decision, and `references` (a bare `#N` mention, the weakest explicit signal) is
in the Why edge set. So an unrelated PR that says "similar to #123" was answered with #123's
Decision, graded `explicit`, with nothing hinting at the mismatch: real edge, honest tier,
answer to a different question. Each path now carries `crosses_thread` (null, or where it left
the start artifact's own thread and on which edge), and each result a `scope`: `own_thread`,
`other_thread`, `mixed` or `none`. The text output says "Reached through a mention, in another
thread: not this artifact's own reason" before the summary and marks the path; Mermaid and DOT
label the crossing edge "other thread"; `dg ask` sends the field and tells the model never to
present such a Decision as the artifact's own reason. **No answer changed:** the walk, the paths
and the tiers are as they were. Which rule to apply (restrict to the artifact's own thread, or
keep and demote) needs the flask measurement (`eval/measure_cross_thread.py`, #173).

**Conflicting evidence is returned, never resolved (#175).** When the graph holds evidence
pointing two ways, each result carries a `conflicts` list: both (or all) sides, with their
tiers, extractors, sources and timestamps, and **no field names a winner**. This is a
contract guarantee. Memory and context products resolve contradictions silently (by recency,
by deletion, last-write-wins), and an agent then acts on the winner without knowing there
was a conflict. The types, detected mechanically from rows already in the graph:

| type | when |
|---|---|
| `multiple_implementers` | more than one current `implemented_by` edge on one Decision |
| `multiple_closing_prs` | more than one merged PR states it closes one issue |
| `superseded` | a current `supersedes` / `superseded_by` link touches a node on the trail |
| `reopened` | GitHub records an issue on the trail as reopened, while the trail reaches a Decision that treats it as resolved |
| `implementer_not_merged` | the PR credited with a Decision isn't merged (the rubric forbids it, so this is a canary) |

Sides are listed in the order they were recorded, which says nothing about which is right. A
conflict is never *concluded*: "this was later reverted" isn't asserted, only that a second
source disagrees with the first. A revert type arrives with #156. An empty list means the
graph holds no conflict for that answer. The text output shows a "Conflicting evidence"
block before the trail, and `dg ask` shows it too.

**And it says what the window could have contained (#174).** A refusal can be misread as
"nothing happened" when the evidence was simply outside what was ingested. Every document
carries `coverage`: the repository's pinned window (`window_floor`, `ingested_through`,
`last_ingested_at`, and the last run's status), and a `checks` list with one entry per start
node, or one for the query when nothing matched. Each check has a `status` and a fixed
`reason`:

| status | reasons |
|---|---|
| `complete` | `ingestion_complete`: the cursors that pulled it are in steady state and the last run finished |
| `partial` | `backfill_incomplete`, `last_run_failed`, `last_run_stopped_early` (the rate-limit stop and the interrupt are stored as `succeeded` with a note, and are read from it) |
| `outside_window` | `older_than_window`: the query names a number lower than every issue or PR created inside the window |
| `unknown` | `no_ingestion_record`, `no_repository`, `not_in_graph`. The fact isn't recorded, so it is never guessed |

There is **no numeric completeness score**: nothing could calibrate one (ADR 0002). `complete`
says the cursors reached steady state, not that GitHub holds nothing more, and nothing about
activity since the last run. The window is **360 days** for `BACKFILL_MONTHS=12`, because the
floor is pinned as `now - 30 x months` days at first contact. A text refusal prints one line
with the same facts, ending "No record is not the same as nothing happened."

**And it can be replayed (#176).** Every document carries `provenance`:
- `request`: the query's own arguments (command, query, mode, `as_of`, depth, limits, quotes);
- `engine`: the package version, the schema version, and the migration ledger (how many are
  applied, the last one and its checksum, and a digest of the whole ledger, so any schema
  change alters it);
- `used`: the node ids the document is built from, and for each edge it crossed its id, type,
  tier, `observed_at`, `valid_from` and `created_at`.

It holds no timestamp of its own, so two runs over an unchanged database give identical
provenance, and when an answer changes between two runs the difference says whether the
graph, the code or the question moved. It never holds the DSN, a token or any `.env` value:
`request` is built from query arguments only, and a test checks that no `postgresql://`
string can appear. It is plain fields, not a PROV-O serialisation; mapping them to PROV-O or
SLSA terms as a separate view remains optional (#176).

**And it says who wrote it (#177).** Every object carrying one of those fields also has
`author_association` (GitHub's word: OWNER, MEMBER, COLLABORATOR, CONTRIBUTOR, NONE, ...) and
`untrusted`, which is true unless the author is an OWNER, MEMBER or COLLABORATOR. GitHub
records the association for issues, pull requests and comments, and not for commits or
releases; a Decision's title is copied from its issue. Where it is unknown, it is `null` and
the text is `untrusted`. Unknown is never promoted. `--quotes maintainers` (on `dg query
--format json` and `dg context`) removes the text of every untrusted object, keeps the
object marked `suppressed: true`, and reports the count in `quotes.suppressed`. **These labels
are advisory.** A client model can still follow injected text from any author, and nothing
here stops it. They let a consumer fence or drop what it shouldn't trust, which is a
reduction, not a defence. Full examples of every kind are the goldens in `tests/golden/contract/`.
Removing or renaming a field fails `tests/test_contract.py` unless `schema_version` is
bumped.

### What to expect

**Ingestion is the slow part** — roughly **2 API requests per pull request**, because
reviews and commits are one call each. A repo with 200 PRs costs about 450 requests
against a budget of 5,000/hour. If it runs out it stops cleanly, commits its cursor, and
prints how to continue; **re-run the same command and it resumes from exactly there.**

Check `dg status` afterwards. A cursor watermark short of today means there is more to
fetch — that signal sat unnoticed through an entire evaluation cycle once, which is why
`dg status` now prints it.

**Few or no Decisions is a real answer, not a failure.** The rubric needs a motivating
issue *and* merged work in the same thread. On flask, 239 thread clusters yield 15
Decisions. A repo that does not reference issues from pull requests will yield fewer.

### When something breaks

Run `dg doctor` first. It reports each check as pass/warn/fail with a specific next step,
rather than a stack trace:

```
Database
────────
  ok   database reachable
 FAIL  2 migration(s) not applied
        0008_rubric_requires_landing.sql, 0009_decision_thread_identity.sql
        → run `dg init` — it is safe to re-run
```

- **"Docker is installed but not running"** — start Docker Desktop and wait for it to settle.
- **Port already in use** — the database is published on 55434 only so you *can* reach it
  with your own tools; nothing in `dg` uses it. Set `DG_DB_PORT=55444` to move it. It
  listens on `127.0.0.1` only. `DG_DB_BIND=0.0.0.0` exposes it to your network, which
  lets anyone there who knows the password rewrite the graph.
- **"database still uses the published default password"** — run `dg init`. It gives the
  database a random password, stores it in `.env` as `DG_DB_PASSWORD`, and keeps all your
  data. To connect with your own tools afterwards, use
  `postgresql://postgres:<DG_DB_PASSWORD>@localhost:55434/dg`.
- **"the database's password and DG_DB_PASSWORD in .env disagree"** — nothing is lost. Set
  the database back to the value in `.env`:
  `docker compose exec db psql -U postgres -c "ALTER ROLE postgres PASSWORD '<value>'"`
  (inside the container, the local socket needs no password). Don't delete the volume
  to fix this.
- **Rebuilding after a Dockerfile change** — `dg rebuild`.
- **Starting over** — `docker compose down -v` deletes the database volume and everything
  ingested. `.env` survives.

### Snapshots (`dg snapshot`)

```
dg snapshot export                 # snapshots/graph-<UTC time>.dgsnap
dg snapshot inspect FILE           # print its manifest
dg snapshot import FILE            # into an EMPTY database only
```

A snapshot is the whole graph in one file. It exists because every published figure was
measured on one graph that lived only in one Docker volume (#122). It is a zip:
- a manifest: the code commit, the migration ledger with checksums, repositories, counts
  by node type, and each table's row count and SHA-256;
- each table's rows in PostgreSQL's COPY format.

`pg_dump` isn't used, because the image's client is PostgreSQL 15 and the server is 16.

Import refuses:
- a snapshot taken with migrations this code doesn't have;
- one whose migration checksums differ;
- a target database that isn't empty.

It replays exactly the snapshot's migrations and loads the rows with triggers suspended,
so they're restored as they were, not re-judged. Then it re-hashes every table against
the manifest. Any mismatch fails the import, and nothing is left half-loaded. Newer
migrations then run through `dg init` as usual.

**`dg init` snapshots before it migrates a populated database**, into `snapshots/`, and
doesn't migrate if the snapshot fails (`--skip-snapshot` overrides that, for when you hold
a backup). `snapshots/` is git-ignored: a snapshot is a full copy of the ingested
repository's content. Adjudicated snapshots are published deliberately, as GitHub release
assets, and linked from `eval/RESULTS.md`. Export refuses if the configured `GITHUB_TOKEN`
appears anywhere in the data. Import uses `session_replication_role`, so it always runs as
the database superuser, even after `dg roles setup` (see below).

### Running the internals directly

The original entry points still exist inside the container if you want them:
`dg-ingest` and `dg-query` are the same code `dg ingest` and `dg query` call.

## Layout

```
dg / dg.ps1 / dg.bat  host wrappers — the only thing you run directly
Dockerfile            the toolchain: Python, psql, dependencies
docker-compose.yml    app + database; injects DATABASE_URL
db/migrations/        schema, applied in numeric order by `dg init`
db/tests/             behavioural checks — rubrics, gates, queue, tiering
src/decision_graph/   cli, ingestion, synthesis, retrieval, reasoning
tests/                unit tests + traversal-fallback integration tests
```

The wrappers do only what must happen on the host: confirm Docker is running, build the
image once, and hand the arguments to `src/decision_graph/cli.py`. Every other decision
lives in that one file rather than three times over in three shell dialects.

## Schema

Node registry + per-type detail tables + one adjacency-list `edge` table. A composite
FK on `(id, node_type)` keeps referential integrity — a row in `commit` cannot point at
a non-commit node — while leaving Engine 2 a single table to traverse instead of a
15-way UNION across per-relationship tables.

Two columns carry provenance, split deliberately:

| column | values | meaning |
|---|---|---|
| `edge.tag` | `explicit` \| `inferred` | how the edge came to exist; set at creation, never rewritten |
| `edge.evidence_tier` | `explicit` \| `corroborated` \| `inferred` | §5.4 presentation tier; derived, Phase 3 upgrades explicit → corroborated |

A CHECK ties them (`tag='inferred' ⟺ evidence_tier='inferred'`), so only explicit edges
are ever eligible for the corroborated upgrade and inference cannot launder itself into
a higher tier. §5.3's "explicit and corroborated first" pass is then just `tag='explicit'`.

### An edge has two different ends (ADR 0009)

| column | meaning | set when |
|---|---|---|
| `valid_to` | the **repository** stopped saying it (event time) | an author edits `Fixes #12` out of a PR body. Set to the payload's `updated_at` |
| `retracted_at` | **TraceMind** stopped believing it (system time) | the extractor no longer yields an edge from text that didn't change, or an explicit `retract_edge()`. Set once, by the database clock, with a `retraction_reason` |
| `valid_to_recorded_at` | when TraceMind *learned* `valid_to` | by trigger whenever `valid_to` is set |

Reusing `valid_to` for retraction would have made `--as-of T` answer "what we believe now
about T" instead of "what the repository said at T": an edge retracted today would vanish
from a query about last March, when the repository really did say it. What each query sees:

| query | an edge is visible when |
|---|---|
| current | `valid_to IS NULL AND retracted_at IS NULL` |
| `--as-of T` | the repository said it at T, as TraceMind now understands it: `valid_from <= T`, `valid_to` unset or after T, **and not retracted**. A retracted edge is hidden at *every* T |
| `--as-recorded R` | TraceMind's graph held it at R: created by R, not yet retracted at R, and either valid at T (default T = R) or its validity end was only learned after R. Reproduces an answer as it stood, including an edge retracted since |

Auditability is enforced in the database, not in calling code:
- **No `DELETE` on `edge`.** The one exception is the cascade when a *node* is deleted, which
  withdrawing a Decision depends on. A Decision withdrawn that way is first written to
  `decision_withdrawal` with its reason, so withdrawal erases the Decision but not the record
  that it existed.
- **Retraction is one way.** A retracted edge is frozen: it can't be edited or un-retracted.
- **Validity is append-only:** `valid_from` never changes, and `valid_to` can't change once set.
- **Re-asserting is a new row.** The retracted one stays, because the unique index on
  current edges excludes it.
- `v_edge_retraction_audit` lists every retraction.

Thread membership is *not* recomputed when an edge is withdrawn: `threads.union` has no
inverse. What does follow is the Decision: one whose thread no longer holds any current
closing edge is withdrawn by `retract_unsupported_decisions()`. The rubric alone wouldn't have
done that, since it doesn't read `closes`.

### The reconstructed-Decision rubric is executable

§5.1's rubric exists in three forms, all one implementation:

- `decision_rubric(node_id)` — as a query, returning each clause plus a failure reason
- `v_decision_rubric_audit` — as a standing invariant over every Decision
- `decision_rubric_guard` — as a **deferred constraint trigger**, on both `decision` and
  `edge`, so a reconstructed Decision cannot be stranded by later deleting the
  `motivated_by` edge that justified it

Motivation is mandatory; Implementation or Validation must also be present; all rubric
edges must share one PR/issue thread; and **something in that thread must have merged**.

That last clause is not an addition — §5.1 always defined Validation as "that it landed",
and §5.1's own worked example says "a *merged*, reviewed PR". The original implementation
accepted a `closes` edge as proof, but a closing keyword is typed by a contributor before
the outcome is known and survives rejection completely intact. 12 of the first 20
Decisions turned out to rest on pull requests that were never merged (issues #16/#17).
`thread_landed()` now checks merge state, and `retract_unsupported_decisions()` withdraws
Decisions whose evidence stops holding — the deferred guard only re-validates rows
something touches, so a claim made under an older rule would otherwise survive forever. `decision_status` has no `inferred` member — a
Decision that cannot reach explicit or reconstructed is simply not created.

**`thread_key` is the v1 stand-in for §5.1's "bounded time window"** and is the most
likely thing to be revisited. A thread is one conversation cluster (a PR, the issues it
closes, its commits, its reviews). Chosen over a literal time window because it is
mechanically checkable with no tunable magic number; the cost is that a decision
genuinely spanning two threads cannot reach `reconstructed`.

### Inferred edges are gated in the database

Three bounds, all enforced by the `edge_inferred_gate` trigger rather than by calling
code, so backfills and manual fixes stay bounded too:

1. relevance ≥ `graph_config.inferred_edge_min_relevance` (v1: 0.75)
2. at most `graph_config.inferred_edge_max_per_node` per node, both directions (v1: 4)
3. **no inferred edge may touch a Decision node**

### Proposed relationships wait in a quarantine (#195)

ADR 0001: an LLM (or any other generator) never inserts an unverified relationship into the
graph. Generators write only to `proposed_edge` (migration 0025), which no traversal, report,
MCP tool or `dg ask` reads; a test fails if one names it. An `inferred` edge must name a proposal
for the same pair that a reviewer **accepted** after the validator passed it (`validated` is
enough only if the owner sets `graph_config.inferred_requires_human` to 0). A pair a human
rejected can't be proposed again by any generator. `dg status` counts proposals by generator and
status. The deterministic rules below (#196) are the only generator, and the validator (#199)
validates nothing until a measured threshold is recorded for a generator, so no ingested graph has
inferred edges yet.

### Deterministic relationship candidates: `dg links propose` (#196)

`dg links propose --generator rules` runs fixed rules over the ingested record and writes what
they find to the quarantine as `pending` proposals, through `proposals.write()` only; it never
writes an edge, and ingestion does not run it. Each rule is its own generator, so precision can
be measured per rule: `rule:rare_terms` (≥ 3 shared words whose document frequency is at most
max(2, 2 % of the repository's issues and pull requests)), `rule:error_signature` (the same
exception name, error message or traceback frame, under the same frequency cap),
`rule:shared_files` (an issue names a path a pull request or commit modified within 90 days) and
`rule:same_author_window` (same author within 90 days, only alongside another rule). Pairs an
explicit path already joins within 3 hops are skipped; at most 5 candidates per node per rule are
kept and the rest are counted as cut. Every proposal's evidence holds the exact terms, signatures
or paths that fired and verbatim spans with offsets. Re-running writes nothing new. `--dry-run`
computes the figures in a read-only transaction. `rule:identifier_mention` is not built: the
graph has no symbol table. The figures are counts of candidates, not of relationships: how many
are right is unknown until they are checked against labelled pairs (#201).

### The validator: the only way a proposal becomes an inferred edge (#199)

`dg links validate` runs fixed rules, versioned in the database (migration 0028), with no model and
no network: the same proposals and graph give the same result. Each proposal moves to `validated`
or `rejected_by_validator` with a reason code, checked in this order: `suppressed` (a human
rejected the pair), `not_decision`, `stale` (a quoted body changed since, #180), `quotes_verbatim`
(every span is the current text at its offsets, and both ends are quoted), `threshold` (the
generator's own score against a threshold in `graph_config` that names its label set and date;
**none is measured yet, so today nothing passes**), `no_explicit_path` (no explicit path of up to 3
hops already joins the pair), `agreement` (two generators of different kinds), `cap` (per-node cap,
after ranking; the cut is recorded). A validated proposal waits for a reviewer; `dg links promote`
turns an accepted one into an `inferred` edge with extractor `proposal:<id>`. A human rejection of
the pair, or a changed quoted body, retracts a promoted edge at once (ADR 0009 retraction).
Both commands are SECURITY DEFINER functions: with the #172 roles `dg_app` runs them but still
cannot validate or promote by itself. `dg status` shows counts by status and reason code, and the
validator version. Answers do not yet show an edge's generators and quotes (part of #199 not built).

## Ingestion

Bounded backfill — 12 months by default — with resume as the primary mechanism, not a
recovery path. The same cursor drives the first backfill and every steady-state poll, so
the resume path runs on every single run and cannot quietly rot.

The transaction commits after each page, immediately after that page's cursor advances,
so the cursor on disk never claims more progress than the graph contains.

Three cursor strategies, because the endpoints genuinely differ:

| strategy | resources | why |
|---|---|---|
| `UPDATED_ASC` | issues, pulls | `since` + updated-ascending; backfill and steady poll are the same forward walk |
| `COMMITTED_DESC` | commits | always newest-first, so backfill pages *backwards* with `until`, then flips to `steady` |
| `FULL` | releases, workflows, CODEOWNERS | small and unwindowed; ETag makes the no-change case one request |

`window_floor` is pinned on first contact rather than recomputed, so resuming a backfill
days later cannot move the floor forward and leave an unfetched hole mid-window.

`phase` belongs to `COMMITTED_DESC` alone and is NULL for the other two strategies, because
a forward walker has no floor to reach and so no transition to record. It used to sit on
`backfill` forever for issues and pulls, which nothing could ever retract — and the recall
audit read exactly that as proof of a stalled ingestion (#47, migration 0012). Read
`steady_watermark` for progress; it is the field that moves.

**Resume has now been exercised for real.** The first backfill stopped a third of the way
short and sat that way through the whole §9 cycle — the graph held 54 of 80 issues and 145
of 219 PRs without anything noticing. Re-running picked up from the committed watermark and
completed the window in 167 requests; a third run was a no-op at 6 requests. The mechanism
worked, and the gap it left is what the recall audit found (`eval/RECALL_AUDIT.md`).

Rate limiting is first-class: a 12-month backfill of a repo flask's size sits close
enough to the 5,000 req/hour budget that exhaustion is expected. The client stops
cleanly at a configurable floor and the next run resumes.

### Which files each commit changed (#148)

The last resource, `files`, reads a local clone rather than the API (ADR 0005): no rate cost and
no pagination ceiling. It keeps one **bare, blob-less** clone per repository (commits and trees,
no file contents) in `DG_CLONE_DIR` (default `~/.cache/decision-graph/clones`; in Docker the
`dgclones` volume), and fetches branch heads plus every pull request's head, because a PR's
commits are in the graph but on no branch. Each commit gets a `modifies` edge to each path it
added, modified, deleted or changed the type of, timed at the commit, explicit by construction.
A merge is read against its first parent, under its own extractor name. It runs after Decision
synthesis, so nothing else in a run depends on it. Git must be installed; without it, or without
network access, the pass is recorded as failed and the run carries on. **An image built before
#148 has no git**: run `docker compose build` once, or every Docker ingest records the file pass as
failed ("git is not installed").

The clone and the graph are joined on sha, and every difference is counted, never dropped: a
graph commit missing from the clone (`not_in_clone`, retried every pass), and a default-branch
commit in the window missing from the graph (explained when it is newer than the last commits
poll). `dg status` shows the figures and `eval/figures.sql` prints them.

Measured on flask on 2026-11-27, against a fresh scratch ingest (not the adjudicated graph): the
first pass took 11.4 s including the clone and 2,938 PR heads, 8.7 MB on disk; all 407 graph
commits were in the clone, and all 103 default-branch commits since the window began were in
the graph, so 0 unexplained; 220 files, 1,133 `modifies` edges. A second pass wrote nothing.

What reads it: `dg query --path` (#150), to find the commits that touched a path. What doesn't:
no walk, Decision rule or corroboration rule reads `modifies`, and a query that names no type
never starts from a file. Measured on that same scratch ingest: all 18
evaluation queries print byte-identical text and JSON with the file data and without it (a copy
of the database with every `file` node removed). That is a fresh ingest, not the adjudicated
graph, which has not been checked. The webhook receiver does not run it; a delivered commit gets
its file edges on the next poll.

**Renames (#149).** A path's identity never changes: a rename is still a delete plus an add, and
a `renamed_from` edge (new file → old file) links the two, with the commit kept beside it in
`file_rename` (a merge that repeats its branch's rename adds a second commit, never replaces the
first). Only exact renames are detected: one deleted and one added path in a commit with the same
blob id, read from the trees the blob-less clone already has. Nothing is downloaded, and there
is no similarity score, so a file moved and edited in one commit is not linked. Never paired: the
empty file (every empty file has the same id), submodules, a file that became a symlink, and
content deleted or added more than once in one commit (two copies of a LICENSE), which is counted
as ambiguous instead of guessed. Commits read before rename detection existed are checked once
on the next pass.

Measured 2026-11-27. On flask's whole default-branch history (a copy of the clone, nothing
downloaded), git `-M100%` finds 146 renames in 21 commits. This rule finds 120 of them, all also
git's (0 that git doesn't call a rename); the other 26 are 17 duplicated-content and 9 empty-file
cases, which it refuses on purpose. On the scratch ingest (`dg_audit`, not the adjudicated graph)
the window has **no renames**: the newest on flask's default branch is 2024-11-08, nine months
before the window starts. The pass checked all 407 commits in 1.9 s, found 0, and the `--path`
figures above did not change. So on flask this changes no answer yet; the chain, cycle,
reused-path, merge and backfill behaviour is tested on a seeded repository.

### Which functions and classes each commit changed (#194, opt-in)

ADR 0005's option C, Python only, and **off unless asked for**: `dg ingest --resources symbols`
(with the usual resources, or after them). It reads only commits the file pass has already read.
For each changed `.py`/`.pyi` file, git states which lines changed (`git diff-tree -p -U0`, merges
against their first parent) and Python's own parser (`ast`, no new dependency) states which `def`
and `class` spans the file held before and after. A symbol is (repository, path, qualified name,
spelled like `__qualname__`: `Flask.route`, `make_app.<locals>.helper`). Present only after:
`added`; only before: `deleted`; on both sides: `modified` when a changed line falls inside its
span, decorators included (so a method's change is also its class's). Each is a `modifies_symbol`
edge from the commit, explicit. A symbol deleted from one file and added to another in one commit
with byte-identical source gets a `moved_from` edge; nothing fuzzier, the same rule as renames.

**It costs blobs.** The clone is blob-less, so the pass fetches exactly the blobs of the changed
Python files (one `git fetch` of those ids per batch; nothing is fetched lazily) and records how
many and how many bytes. Not read, and counted instead: files in other languages (by extension;
`dg status` shows them), Python the parser rejects (no symbol claim at all for that file in that
commit), and `.py` symlinks or submodules.

What reads it: nothing yet but `dg status`. No walk, Decision rule or corroboration rule reads the
new edges, tier counts leave them out, and a query that names no type never starts from a symbol.
`dg query --path FILE::SYMBOL` waits for the owner to look at the spike figures (#194).

Spike, 2026-12-25, on a copy of the flask clone and the 224 commits of the scratch ingest
(`dg_audit`, not the adjudicated graph) that changed Python: 504 Python file changes, 0 rejected
by the parser, 1,698 symbol changes (568 added, 948 modified, 182 deleted) on 730 distinct
symbols, 11 moves (8 more not linked: the same source moved more than once). 440 blobs needed,
417 fetched (the rest were already in the copy), the pack grew 555,724 bytes; 8.4 s in all, of
which 3.1 s fetching; 5.4 s again with every blob local (Windows, git 2.49; database writes not
included). Agreement: for 30 random (commit, file) pairs a separate reader, given only the diffs
and files and the written rule, listed the same 88 symbol changes (30 of 30 pairs identical).
That checks the code against its rule. It does not show the rule is what a reader of "why does
this function look like this" wants, and 30 pairs from one repository are not a measured error
rate.

### What the repository declares in files (#187)

The resource `declared`, after `files`, reads ADR files and import-linter contracts from the same
clone at the default branch's HEAD. ADRs: `*.md` directly under a directory named `adr`, `adrs`,
`decisions`, `decision-records` or `architecture-decisions` (not README, index or templates),
parsed as MADR or adr-tools for title, status and date, kept as written. Contracts:
`.importlinter`, `setup.cfg` and `pyproject.toml` at the top level. The clone is blob-less, so
reading a file downloads its blob: only those candidates' blobs are fetched, and counted.

Each becomes a `declared_decision` node, **not a Decision** (ADR 0003: a Decision is landed work;
a file saying "we decided" is a statement). Its status word is set only when the status text
begins with proposed, accepted, rejected, deprecated or superseded. Its links are only what the
text states: a full github.com URL to an issue, PR or commit of this repository, or a full sha,
as `mentions` edges. A bare `#N` is not read, because GitHub doesn't autolink it in a committed
file and "ADR #3" is not issue 3. Nothing is linked by similarity. Every different version seen is
kept in `declared_revision`, with the commit that last changed the file. An edit that drops a
link ends that edge, and a deleted file is marked absent.

No walk reads these nodes or `mentions`, and a query naming no type never starts from one, so
**no answer changes**. `dg status` shows counts only. Measured 2026-12-25 (`eval/DECLARED_PREVALENCE.md`):
0 of 27 candidate repositories, flask and urllib3 included, have an ADR directory or an
import-linter config, so on them the pass reads nothing. It is tested on a seeded repository.

### Edges follow edits (#121)

Re-reading an artifact re-derives the edges its text yields, and withdraws the ones it no
longer does, in two different ways because they mean different things:
- **The body was edited** (a closing keyword removed from a PR description): the repository
  stopped saying it. The edge's validity ends at the payload's `updated_at`. `--as-of` a moment
  before the edit still returns it.
- **The body is unchanged, but the extractor no longer yields the edge** (a parser change,
  found by `--reconcile`, or a commit message): TraceMind stopped believing it. It is
  *retracted* with a reason, hidden at every `--as-of`, and visible only to `--as-recorded` and
  the audit view.

Only the two extractors whose sole input is the text being re-read are touched
(`*_closing_keyword` and `*_issue_mention`); review edges, commit lists and release citations
never are. A stale delivery can't end an edge the current body states (#120). A Decision whose
thread no longer holds any closing edge is withdrawn, and written to `decision_withdrawal` with
its reason first. Thread membership is not recomputed: `threads.union` has no inverse. See "An
edge has two different ends" above.

### The reference queue can now be un-said

A `#N` whose target is not in the graph yet is queued rather than dropped (issue #3) —
issues and PRs are walked updated-ascending, so a PR can be processed before the issue it
closes. The queue was append-and-resolve: the only thing that ever happened to a row was
becoming an edge. So a reference that was **wrong when it was queued stayed queued, armed,
indefinitely**, and would resolve the moment its target happened to arrive.

That is not hypothetical. Stopping the parser reading closing keywords out of HTML comments
(#59) could not reach the row it was about — `<!-- Fixes #11 -->`, template boilerplate
above a docs typo fix, waiting to become a `closes` edge, which is Validation-grade evidence
under the §5.1 rubric, if the window ever widened far enough to ingest flask#11 (a 2010
issue).

`--reconcile` now **retracts** a queued reference when re-reading the same stored body with
the current extractors no longer yields it (#61). The test is about the parser, not the
target, and that distinction is the whole design:

| the row | verdict |
|---|---|
| the current parser no longer reads it from the body | retracted |
| the target is outside the 12-month window | **left open** — unresolvable is not wrong |
| the number belongs to another repository (author's error) | left open — the parser still reads it |
| the source body has no stored text | left open — silence is not evidence |

On the flask graph that retracts exactly **1 of 26** open references: the `#11` above, and
nothing else.

Retraction is a column, not a `DELETE`, and the difference is the answer to the obvious
objection — that a parser *regression* would now withdraw good references rather than
merely fail to add them. The row stays with the reason it was withdrawn, `dg status` counts
it, and the open-row unique index excludes retracted rows so fixing the parser and
re-running `--reconcile` queues the reference again. A wrong retraction is visible and
reversible; a wrong `DELETE` would be neither.

### References to other repositories (#202)

A body that names another repository's artifact in GitHub's own syntax (`pallets/werkzeug#2812`,
a `https://github.com/owner/repo/issues/N` or `/pull/N` URL, `owner/repo@sha` with 7 to 40 hex
digits, a `/commit/sha` URL, or a closing keyword before the short form or an `/issues/` URL)
becomes an explicit `references` edge, extractor `cross_repo_ref`, or
`cross_repo_closing_keyword` when a closing keyword wrote it. Same-repository forms are read by
the parsers above and not here, so nothing earns two edges.

| the target | what is recorded |
|---|---|
| its repository is ingested in this database and the artifact is in its window | an edge to the real node |
| anything else | an edge to an `external_ref` stub: `owner/repo#N` or `owner/repo@sha`, with only those coordinates (no title, no body) |

Stubs are never fetched. When the target repository is ingested later, the next run re-points
each stub edge at the real artifact and retracts the stub edge with a reason (ADR 0009).

The rules that keep one repository's reasoning its own (ADR 0007, migration 0011):

- A cross-repository closing keyword is **never a `closes` edge** and never unions threads, so it
  cannot help synthesise a Decision, satisfy the rubric, or corroborate anything.
- **Impact** walks cross-repository edges, and each such step is labelled (text: "cross-repository
  reference"; JSON: `steps[].cross_repository`). A stub prints as `pallets/werkzeug#2812 (not
  ingested)`.
- **Why** never crosses one, and drops any path that reaches a node of another repository
  whatever its edge says. The start's cross-repository references are listed beside the answer
  as "Related elsewhere" (JSON: `related_elsewhere`), not as part of it.
- `dg status` lists cross-repository edges and stub counts by target repository, most-referenced
  first: the list to choose a next repository to ingest from.

Measured over stored bodies (issue/PR bodies and commit messages, read-only, 2026-12-25): the flask
scratch ingest (`dg_audit`, 740 bodies) yields **14** cross-repository references to 10 target
repositories (5 to `pallets/werkzeug`); the urllib3 scratch ingest (`dg_urllib3`, 1,990 bodies)
yields **729** to 47, of which 678 are in bot-authored pull request bodies (dependency-update
release notes). These count what the parser reads, not what is correct: no reference was
adjudicated, renamed repositories (`kennethreitz/requests`, `requests/requests`,
`psf/requests`) count as different targets, and comment bodies are not read, as for same-repo
references.

### Explicit reverts (#156, ADR 0003)

`git revert` writes `This reverts commit <full sha>.` into the message, and GitHub's Revert button
writes `Reverts owner/repo#N` as the first line of the revert pull request's body. Each becomes an
explicit `supersedes` edge from the reverting side to the reverted one:

| extractor | read from | only when |
|---|---|---|
| `commit_message_revert` | a commit message | the reverting commit is on the default branch (the clone's HEAD), and the named full sha is a commit of this repository in the graph |
| `pr_body_revert` | a pull request body, at the start of a line | the reverting pull request is merged, `owner/repo` is this repository, and #N is a pull request in the graph |

Hidden (HTML comment), fenced and inline-code forms are not read, as for every other parser (#59).
Nothing is inferred: no abbreviated sha, no `Revert "<title>"` subject matched to a title, no
second sha in a hand-edited "This reverts commit X and Y.", no prose like "This reverts #N
because ...". The pass re-reads every stored message on each `dg ingest` (with the lifecycle pass,
after the clone is fresh), so a target that arrives later is linked then, and an edge the rule no
longer yields is retracted with a reason. With no clone the commit form is neither added nor
retracted.

Where it shows: a Why or Impact answer, and a context pack, list a `reverted` entry under
conflicting evidence ("reverted by: commit 8463f32 on <date> [explicit]"); a path step across
the edge reads "reverts" / "was reverted by"; the Decision's lifecycle reads the edge as Reversed
(#205); `--mode attempts` lists a merged pull request whose work was reverted as "landed, then
reverted" (JSON `ending: "reverted"`, `reverted_by`). A revert never removes the reverted work
from a trail, and is never Superseded.

Counted read-only on the scratch ingests (2026-12-25, not adjudicated): urllib3 (`dg_urllib3`,
1,419 commits) has 4 trailers, 3 of them on commits not on the default branch, so **1 edge**:
`8463f32` (PR #5072) reverts `577193c` (PR #4984). flask (`dg_audit`, 407 commits): **0**
trailers. Neither has a `Reverts owner/repo#N` body. These say how rare reverts are in two
windows, not that the parser misses none: one urllib3 commit names its target by a bare sha
without the sentence, and one names two shas ("X and Y"), of which only X is read.

**No Decision nodes are created by ingestion.** Phase 1 asserts artifacts and the links
between them; asserting that a *decision* occurred is gated by the rubric and belongs to
a later phase.

## Reasoning (Phase 2)

**Engine 1.5 — Candidate Retrieval.** Exact → identifier → prefix → trigram, in that
order, so an exact title always outranks a fuzzy match regardless of score. Deliberately
not ranked or embedding-based. It exists as a named seam because traversal stops working
past a toy graph without one, and adding a narrowing step after the traversal engine
assumes it can start anywhere touches every caller.

**Engine 2 — Graph Reasoning.** One `_walk` implementation, two modes. Only the start
node and edge set differ — sharing is a requirement, not an optimisation, since two
traversals would drift and §5.3's fallback rule would have to be correct twice.

The fallback order is written as an algorithm, not left as a principle for callers to
honour:

1. Walk `explicit` edges only. Thanks to the tag/tier invariant, `tag='explicit'` is
   exactly the "explicit and corroborated" set §5.3 names.
2. Only if that leaves the start disconnected from a plausible answer does the walk
   re-run with `inferred` edges admitted.
3. If an explicit path exists, inferred edges are excluded **entirely** — never fetched,
   not filtered out afterwards.

Clause 3 fails invisibly if implemented as a single pass that merely admits inferred
edges: the answers look fine and quietly blend tiers. The two-pass structure makes the
blend impossible, because the second pass runs only when the first returned nothing.

**A path's tier is its weakest link.** One inferred hop makes the whole answer inferred,
however many explicit edges surround it.

Two consequences worth knowing:

- Because no inferred edge may touch a Decision (§5.1), the Why fallback can never fire
  on its *first* hop from a Decision node. Any inferred bridge has to be further out.
- **What `--as-of` computes, exactly (#124).** It returns the edges that were *first
  observed* by T and not since ended or retracted. It does not return "the edges the
  repository had written by T". Two kinds of date are involved:
  - A **Decision's own edges** (`motivated_by`, `implemented_by`) are dated by the Decision's
    `decided_at`: the implementing pull request's merge time, falling back to its close time or
    the issue's. That is a real event time, so a Why query as of a date before the merge refuses.
  - **Edges extracted from text** (`closes`, `references`, ...) are dated by the artifact's
    `updated_at` *when it was first ingested*. A reference written when the issue was opened,
    but ingested after later edits or comments, therefore carries a **later** date than it
    deserves, so an `--as-of` between the artifact's creation and that update can miss an edge
    that already existed. The error runs toward refusal, never toward a false answer.
  - Correcting it needs the timeline API to date each edit, which is not ingested. How large
    the gap is on flask hasn't been measured (#173).
  - Retraction (ADR 0009) is separate: `--as-of` hides a retracted edge at every T, and
    `--as-recorded` replays what the graph held.

```bash
dg-query "change default redirect code to 303" --mode why
dg-query "#5898" --mode impact --depth 2
dg-query "send_file type annotations" --mode why --as-of 2026-03-01T00:00:00Z
```

## Browsing the graph (`dg report`)

`dg query` answers one question and `--format mermaid` draws one answer. `dg report` renders
the whole graph — every Decision, its status, its motivating issue, the pull request credited
with the work and when it merged, the evidence tier on every edge, and a diagram of each
thread:

```powershell
.\dg.ps1 report --open
```

`dg report --format json` prints the same data as a document instead, to stdout or `--output`.
It has the Decisions with their evidence and reviewers, the coverage and tier counts,
concentration, and the "explains nothing" table. Its schema is
[`docs/schema/report.v1.json`](docs/schema/report.v1.json), generated by
`scripts/gen_report_schema.py` (#173). It is one read (`report.collect`) rendered twice, so the
page and the document can't disagree. An empty graph is a valid document with no Decisions,
not an error.

```
wrote /work/decision-graph-report.html
  15 decisions from 239 clusters
```

The page is one self-contained file. It fetches exactly one script — the mermaid UMD build,
pinned — and if that fetch fails the diagram source stays on the page as readable text
instead of vanishing. **A classic `<script>` tag, not an ES module**: `dg report` writes a
file you open from disk, and Chrome refuses a module import from a remote origin on a
`file://` page, which would render every diagram as nothing on exactly the path this command
produces.

It states its own coverage at the top, because a page listing 15 Decisions and saying nothing
about the 224 clusters that produced none is a coverage claim made by omission:

> **This is not the repository's history.** It is what the §5.1 rubric could evidence: a
> motivating issue and merged work in one conversation. 224 clusters produced no decision,
> most because no issue is referenced from the work at all, and a refusal to assert is the
> intended outcome there rather than a gap.

It also states its **concentration**, which is the PRD's Phase 5 Bus Factor and needs no new
ingestion — only a query over authorship the graph already holds:

> **10 of 15** decisions by davidism · **6** authors across all decisions
> **16 of 29** merged pull requests by davidism · **13** authors of merged pull requests

Two thirds of everything the rubric could evidence traces to one person, and a page that
lists what was decided while staying silent on how few people decided it is leaving out the
more consequential half. What it counts is authorship of the pull request each Decision is
credited to — not who understands the code, which the graph does not hold, and not a risk
score, since it knows nothing about who is still available. It is not weighted by review
either, and says so: this repository records review on a small fraction of its pull requests,
so review would rank almost everyone equally at zero. Bot accounts are named separately
rather than folded into the human counts.

Where file history has been ingested (#148), it shows **where the record explains nothing**
(#186): the files and directories changed most often in the window by commits that reach no
Decision, ranked by that count. Each row is the coverage line `dg query --path` prints for the
same path, counted the same way (renames followed, a commit counted once per directory), so any
row can be checked with that command. The rule is printed beside the table. It measures the
record, not the code or the people: "without a Decision" means nothing was recorded, not that
there was no reason. There is no per-person breakdown. Without a complete file pass the section
says it was not computed rather than disappearing.

Its numbers come from the graph at the moment you run it, not from `eval/results.json` —
that file is the record of an evaluation run and stays one — and they agree with
`eval/figures.sql`, which is the script that exists so any figure here can be checked.

## A local web page (`dg serve`, #217)

`dg serve` starts a small web interface on `http://127.0.0.1:8765/` (`--port N`; `0` picks a free
one) for someone who would rather click than type:

| page | the same document as |
|---|---|
| `/answer?q=#5895&mode=why` (also `impact`, `attempts`, `lookup`) | `dg query "#5895" --mode why --format json` |
| `/path?p=src/flask/app.py` | `dg query --path src/flask/app.py --format json` |
| `/context?q=#5895` | `dg context "#5895"` |
| `/manifest?p=a.py&p=b.py` | `dg context --path a.py b.py --manifest` |
| `/report` | `dg report --format json` |

Every page takes `repo=owner/name` as `--repo`. It has **no logic of its own**: each page calls the
function the command calls and shows that one document twice, as nested lists to read (each
artifact links to its own answer, each file to its path page) and verbatim under "The JSON
document", which the tests compare with the command's output. `/json/answer?...` (and so on) returns
the document alone. A refusal is a page like any other: the record is silent, which is not a
statement that a change is safe.

What it is **not**: there is no login and no notion of users. Anyone who can reach the port reads
the whole graph, so it binds `127.0.0.1` and answers only requests addressed to that loopback name;
`--host` binds elsewhere and prints a warning that there is no authentication (ADR 0007). It is
read-only: GET and HEAD only, it refuses a database role that can write (`dg roles setup` makes the
reader role it uses), and its connections are opened read-only. It is `http.server` from the
standard library, for one person on their own machine, not a hosted dashboard.

Not built yet: drawing the Mermaid diagram (the pages run no JavaScript; `dg query --format mermaid`
prints it), a line's why (`FILE:LINE` needs git blame in your checkout), `--as-of`, `--all` and the
other CLI flags, the timeline, onboarding, what-if and architecture-explorer pages, and the review
queue. In Docker, `dg serve` binds the container's loopback and no port is published, so run it on
the host for now (`dg-serve` or `python -m decision_graph.web`, with `DATABASE_URL` set). No
screenshots yet.

## Reacting instead of polling (`dg-webhook`)

`dg ingest` polls: it walks cursors forward and asks GitHub what changed. `dg-webhook` reacts,
running the **same** extractors on a delivery — nothing here is a second ingestion path.

```bash
GITHUB_WEBHOOK_SECRET=... DATABASE_URL=... GITHUB_TOKEN=... dg-webhook --port 8000
```

It listens on `127.0.0.1` by default (#191): it is an authenticated write path into the graph, served
over plain HTTP, so it is reachable from this machine only unless you choose otherwise. Put a
TLS-terminating reverse proxy on the same machine in front of it. `--host 0.0.0.0` exposes it to the
network and logs a warning saying there is no TLS. A `Content-Length` over 25 MB (GitHub's delivery
limit) is refused with a 413 before the body is read.

It **refuses to start without a secret**, because a receiver with verification off is an
unauthenticated write endpoint into the graph, and the way that happens in practice is an unset
variable rather than a decision. Signatures are checked with `hmac.compare_digest` against the
raw body before it is parsed; missing, malformed and wrong all get the same 401, so the reply
does not tell a forger which attempt was closer.

Handled: `issues`, `pull_request`, `issue_comment`, `release`. Anything else is acknowledged
with 200 rather than refused — GitHub disables a hook after enough non-2xx replies, so erroring
on `star` would eventually switch off the deliveries that matter. **`push` is deliberately not
handled**: its commit objects are a different shape from the commits API, so `extract_commit`
would write subtly wrong nodes rather than fail.

**After a delivery (#162).** Extraction alone would leave new explicit edges with no Decision and
no corroboration pass, a state `dg ingest` never leaves the graph in. So after a handled delivery
is answered, the receiver runs the same `run.postprocess` the poller calls: queued references,
Decision synthesis, evidence tiers. A merged pull request that satisfies the rubric therefore
becomes a Decision without a poll, within about 30 seconds (the debounce window, so a burst of
deliveries is one pass, not one each) plus the pass itself. It runs on the server's one thread
between requests, so it never overlaps a write from this process, and a slow pass cannot hold up
the `200` GitHub is waiting for. Which deliveries still wait for a pass is recorded in the database
(migration 0018, no payloads), and `dg status` lists them per repository until a pass covers them:
the receiver's, or any `dg ingest` of that repository. The request to run the pass is held in
memory, so after a crash the next `dg ingest` runs it. **The reply waits for extraction**, which
calls GitHub, so a slow GitHub API is the receiver's latency; past GitHub's 10-second limit GitHub
shows the delivery as failed although it was applied. Replying first would need a queue, which ADR
0008 rules out, so this was deferred in #162 rather than overlooked. The pass takes the
repository's writer lock (below); if a poll holds it, the pass waits for the next window.

**One writer at a time (#163).** `dg ingest` and the receiver's post-processing each take a Postgres
advisory lock for the repository, and never wait for it. A second `dg ingest` logs that another run
is in progress, writes nothing and exits with code 3; the receiver defers its pass. The lock belongs
to the database connection, so a process that is killed frees it, with nothing to clean up. It
covers the poll and the post-processing pass, not webhook extraction: those writes are per artifact
and ordered by `updated_at` (#120), which is what makes them safe beside a poll.

**Polling on a schedule.** `dg ingest --every 1h` polls repeatedly (`3600`, `30m`, `1h`; at least a
minute). Every round is the ordinary resume path, so a rate-limit stop is picked up where it left
off; a round that finds another writer is skipped, and a failed round is logged and followed by the
next. There is also an opt-in compose service, `docker compose --profile scheduled up -d scheduler`
(interval from `DG_POLL_INTERVAL` in `.env`, default `1h`), which is its own process and not part
of the receiver. That service has **not been run**: Docker is not available in the environment this
was written in, and only `docker compose config` was used to check it parses. `dg status` shows the
last run, its outcome, its GitHub request count (from migration 0017 on) and how long ago the last
success was, and `dg doctor` warns when the latest run failed. A scheduled poll is what recovers
anything a webhook missed: polling is the completeness guarantee, and the receiver advances no cursor.

**A delivery is applied once (#164).** The receiver records each delivery's `X-GitHub-Delivery` id
and the SHA-256 of its body in `webhook_delivery`, in the same transaction as the extraction. GitHub's
retry or a maintainer's redelivery is then acknowledged with `200 already processed` and not applied
again; a delivery that fails half way is rolled back with its row, so its retry is applied. The key
includes the body hash because the signature covers the body and not the header: keyed by id alone,
a captured signed body replayed under a future delivery's id would make the real one look like a
duplicate. The table holds no payloads and is pruned after 30 days. A delivery with no id header is
processed every time, and a database that has not run migration 0017 yet processes deliveries
without de-duplication and logs that `dg init` is needed.

**Where each signal comes from (#190).** A pull request's commit list, which corroboration's
STRUCTURAL signal reads, is always fetched through the REST API, never taken from the delivery,
and a test fails if the receiver starts reading one (GitHub trimmed commit summaries from Events
API payloads in October 2025; whether webhook payloads are affected is unverified, so nothing
here depends on it). Reviews and comments are re-read the same way.

It advances **no cursor**. A delivery says one thing changed; it cannot say nothing else did,
and writing a watermark from one would claim a completeness no webhook can offer. `dg ingest`
remains the thing that guarantees the window. It is also not a production server —
`http.server` is single-threaded and terminates no TLS.

**Order of arrival doesn't matter for issues and pull requests (#120).** GitHub doesn't
order deliveries. It retries failed ones, and a maintainer can redeliver any past one. A
payload whose `updated_at` is older than what the graph already holds is skipped
entirely: node content, the detail row (`merged_at`, `state`, `state_reason`), and the
references in its body. So an "opened" delivery replayed after "merged" can't un-merge a
pull request, and a closing keyword since edited out can't come back. Equal timestamps
apply, so re-polling unchanged state is a no-op. A payload with no `updated_at` counts as
oldest. Only GitHub's own timestamps are compared, never this machine's clock. Every
other node type has the same rule on its node row. Comments, reviews and PR commits are
always re-read from the REST API rather than taken from the delivery, so they are current
by construction.

## Asking in English (`dg ask`)

`dg query` takes a title, a `#number`, or a sha — abbreviated or full, since `commit eca5fd1`
is the only form of a commit the tool prints. `dg ask` takes a sentence, uses a model to
turn it into one of those plus a mode, runs the *same* engines, and writes the result up in
prose:

```powershell
.\dg.ps1 ask "why did we change the default redirect code?"
```

It needs `NVIDIA_API_KEY` in `.env` (get one at <https://build.nvidia.com>) and calls
`nvidia/nemotron-3-ultra-550b-a55b` through Nvidia NIM. **Set `DG_NLP_MODEL` in `.env` to
use a different one** — a hosted model id has an end-of-life date the code cannot see, and
two earlier defaults were retired mid-project, so moving off a dead model must not require
editing Python and rebuilding an image. `dg doctor` reports whether the key and the
package are present, so you find out before typing a question rather than after.
Everything else works without it, and no other command in this repository calls any
service but GitHub.

**What leaves your machine.** `dg ask` makes two calls to the model. The first sends only
`question`, to turn it into a search term. The second sends one JSON document with these
fields, and nothing else:

| field | contents |
|---|---|
| `question` | your question, as typed |
| `paths` | the traversal: artifact references and **titles**, edge types, evidence tiers, extractor names |
| `evidence_tiers_present` | which tiers the paths carry |
| `inferred_fallback` | whether no explicit path existed |
| `paths_omitted` | how many further paths a path cap left out (0 unless `--max-paths` applied) |
| `decision_facts` | what each Decision is credited to (pull request numbers, merge dates) |
| `artifacts` | up to 1,500 characters of each issue, pull request or commit **body** on the paths |

Set `DG_ASK_SEND_BODIES=0` in `.env` to leave out `artifacts`. Explanations then lose the
motivation text, and only titles and structure are sent. This list was wrong until #119:
it used to say only the question and the paths left the machine, while bodies were sent
too. `tests/test_ask_boundary.py` now checks this table against the code.

**Repository text is treated as data, not instructions.** Titles and bodies are written by
anyone who can post to the repository, so they can contain text aimed at the model.
- The instructions sit alone in a system message.
- Everything above goes in the user message as JSON, each body in a field named
  `untrusted_artifact_text`. No delimiter in a body can close anything, and control and
  bidirectional-override characters are stripped.
- The system message tells the model the tiers come only from the `tier` fields.
- The adversarial bodies in `tests/fixtures/adversarial_bodies.json` (a fake tier claim, a
  delimiter break, chat-template tokens, forged JSON, an attacker link) all arrive intact
  as data in tests.

This **reduces** the risk; no prompt format removes it. The defence that doesn't depend on
the model is the trace printed above the prose.

**The paragraph is checked against the trace, mechanically (#125).** After the prose,
`dg ask` prints a citation check, from fixed sentences in the code. It uses regular
expressions and set comparison only: no second model call. It verifies:
- every issue or pull request number, commit sha (any prefix of 7 or more), release tag and
  GitHub URL the paragraph names is on the trail above it, or is credited by it;
- a number the paragraph calls an issue is an issue there, and likewise a pull request;
- GitHub links point at the trail's own repository, and any other link is one the trail
  printed (a link the model invented is how an injected instruction would try to send you
  somewhere);
- the paragraph doesn't claim a stronger tier than the trail grants ("corroborated" over
  explicit evidence, "explicit" over an inferred answer), skipping negations such as "not
  corroborated", and says "inferred" when the answer used the inferred fallback.

It does **not** verify whether the reasoning is right, sentences that name no artifact, or
people, teams, workflows and files, whose forms collide with ordinary English ("release
notes", "team members"). A clean result means nothing *recognisable* is unsupported. It is
not proof the paragraph is faithful. A warning never rewrites or hides the prose; it sits
beside it. A refusal is a fixed sentence and gets no check. The same result is available as
`cite_check.Report.to_dict()` for the JSON contract and the MCP server.

**The model does not decide anything.** Which paths exist, what tier each carries, and
whether there is an answer at all come from the graph. Three rules keep it that way (#65):

- **The trace prints with the prose**, in the same tier-marked form `dg query` uses, above
  it. §7 requires every answer to carry the traversal that produced it, and prose that
  cannot be checked against the graph is the one output this system should not print — an
  English paragraph reads identically whether it rests on four corroborated edges or one
  inferred guess.
- **A refusal is never generated.** When the engine finds nothing, the answer is a fixed
  sentence from the code and the model is never called. 8 of the 18 §9 outcomes are
  refusals; they are this system's most load-bearing output, and a model asked to *"politely
  state that the graph does not contain the answer"* is not making the same claim the engine
  is. It also means a missing key cannot turn a correct refusal into a crash.
- **The tier travels into the prompt**, which is told to name it and to use nothing but the
  paths — and an inferred fallback is flagged in the first sentence.

Installed by default in the Docker image. On a host install it is the optional extra:
`pip install 'decision-graph[nlp]'`.

## Evidence Ranking (Phase 3)

An explicit edge upgrades to `corroborated` iff (1) its `edge_type` is evidence-carrying,
(2) its endpoints share one thread cluster, and (3) that thread exhibits **≥3 of 4**
categories:

| category | edge + extractor | independent origin |
|---|---|---|
| DECLARED | `closes` via `pr_body_closing_keyword`/`commit_message_closing_keyword`, dst an issue | the author's prose |
| STRUCTURAL | `implements` via `pr_commit_list` | GitHub's PR↔commit structure |
| ATTESTED | `reviewed` via `pr_review` | a reviewer's action |
| PUBLISHED | `deployed_by` via `release_notes_reference` | a maintainer's release note |

**Only observed edges count.** Every `synthesis_*` extractor is excluded, because
`synthesis_closes_cluster` emits both `motivated_by` and `implemented_by` from a *single*
underlying `closes` edge — counting them as two converging signals would be one signal
wearing two hats. Note the deliberate asymmetry: synthesis edges are excluded from
*counting* categories but remain *eligible* for upgrade, since a `motivated_by` edge is
what a Why answer is made of and should carry the tier its thread earned.

`apply_corroboration()` is idempotent **and reversible** — it withdraws the tier from
threads whose evidence was later invalidated, not just grants it. It runs after every
ingestion, reading `v_edge_corroboration_audit` so the rubric lives in exactly one place.

A fifth category was drafted and rejected: "the same issue closed by ≥2 distinct source
artifacts". All `closes` edges come from one extractor, so that condition always implies
DECLARED and can never contribute an independent signal — nested, not independent. See
issue #12 for the provenance-label work that would make such a category meaningful.

## Known limitations on `pallets/flask`

Accepted deliberately rather than fixed by switching repos:

- **No CODEOWNERS** at `/CODEOWNERS`, `/.github/CODEOWNERS`, or `/docs/CODEOWNERS`. The
  `owns` extractor is built but no-ops; the graph gets no ownership edges. **The §9
  evaluation set cannot include ownership queries against flask.**
- **Comments are ingested as artifacts only** (migrations 0014/0015). The closing discussion
  is in the graph now, so a refusal no longer has to say it is absent — but it creates no
  Decision and satisfies no rubric clause. Sampled closing comments are the argument for
  stopping there: `"ok, my bad"` is the reporter withdrawing (`author_association: NONE`),
  `"Duplicate of ..."` is triage. `db/tests/0015_comment_checks.sql` enforces it, and the
  refusal counts are unchanged — 263 artifacts refused a Why-walk before comments and 263
  after.
- **`has_wiki: false`.** The `wiki_page` extractor no-ops. On this repo `motivated_by`
  therefore resolves only to issues and PR bodies, never wiki pages.
- **The `corroborated` tier is sparse: 8 of 239 threads.**
  flask merges largely without formal GitHub reviews — 14 `reviewed` edges across 226
  PRs, and only 8 threads carry any review at all; 3 threads appear in release notes.
  The rubric was chosen on independence grounds and not tuned to raise this number, so
  §9 should report the tier as under-exercised on this repo rather than as a rubric
  weakness. A repo with mandatory review would populate it heavily.
- **Explicit-status Decisions are limited to what release notes itemise** (3 of 15).
  flask's changelog lives in `CHANGES.rst`, a repo file, and file-content ingestion is not
  built — but building it would not move this number today, which is worth stating so
  nobody writes the parser to find out. `CHANGES.rst` carries 276 structured `:pr:` and
  `:issue:` refs across 63 version sections. Eleven resolve inside the 12-month window, and
  ten of those sit in a Decision thread; the question is which version cites them. Three are
  cited by 3.1.2 and are **already `explicit`**, caught by the release-body path. The other
  seven are cited by **3.2.0, which is "Unreleased"** — and §5.1 treats a release note as a
  formal artifact precisely because it records that something shipped, so upgrading on it
  would assert a decision reached users when it has not. The blocker is not the missing
  parser; it is that this repository has not cut a release since that work landed. (The graph
  is not merely behind: flask's newest release on the API is 3.1.3, which is exactly the
  releases watermark.)
- Cross-references to artifacts **outside** the 12-month window are skipped rather than
  fetched — fetching them would make the window unbounded by the back door. They are
  counted in the run summary under `*_target_not_ingested` rather than hidden.

## Evaluation (§9)

```bash
DATABASE_URL=... python -m decision_graph.evaluation   # runs eval/query_set.json
#   --output elsewhere.json  writes there instead of over the committed record
python eval/render_report.py                            # -> eval/report.html
psql "$DATABASE_URL" -f eval/figures.sql                # every figure quoted below
psql "$DATABASE_URL" -f eval/recall_audit.sql           # the coverage buckets
python eval/b2_landing_check.py                         # did any refused thread land anyway?
```

**Every repository figure in this README was measured on 2026-09-05 and is reproducible by
running `eval/figures.sql`.** It exists because they were not, and drifted: an ingestion run
moved the corpus and the README went on quoting a coverage ratio whose denominator was two
measurements out of date while its numerator was current (#67). A number produced by a query
nobody wrote down can only be re-derived, never checked — the argument `eval/recall_audit.sql`
already makes for the audit (#46), one level out.

18 queries — 2 flagship plus 16 harder cases spanning causal reconstruction, impact,
retrieval by identifier and by fuzzy title, point-in-time, and four **correct-refusal**
cases. **None of the answered queries tests paraphrase retrieval:** the one query that looks
like it (H5) is a bare `#5898` identifier lookup, and the one reworded query (H7) correctly
returns nothing. Paraphrase retrieval is unmeasured (#144).

**The runner grades nothing.** §9 requires answers checked against the repository's real
history; a system scoring its own output against its own graph measures self-consistency,
not correctness. `verdict` is emitted null for every query and filled in by a human. The
only automatic assertion is `contract` — mechanical properties of the engine such as
"must return no answer for an artifact outside the window" — which are claims about the
code rather than about flask.

**Scoring is computed from labels, not typed (#128).** `python -m decision_graph.evaluation score eval`
(no database needed) reads the human verdicts committed under `eval/labels/` and prints overall
correctness, precision on answered queries, abstention precision and recall, and precision by
tier, each with a Wilson 95% interval, the n behind it, and the always-refuse baseline beside the
overall figure. On flask it reproduces 18/18 (95% CI 82.4% to 100%) against a baseline of 8/18, and
flags `H6` as contested: counted wrong, 17/18. It refuses a label with no verdict, since it never
assigns one, and a label that contradicts what the runner recorded the engine returning. The flask
labels are transcribed from `eval/RESULTS.md` by the system's author, not re-judged and not
independent (#143).

**The agent study is pre-registered, not run (#140).** [`eval/agent_study/PROTOCOL.md`](eval/agent_study/PROTOCOL.md)
fixes the question (does recorded history reduce an agent's wrong assumptions, ADR 0006's H1), nine
tasks taken whole by a mechanical rule from flask and urllib3 history, the two conditions, the
metrics, the blinding, the sign-test threshold and what counts as no effect, before any agent has
been given a TraceMind tool. With nine tasks it can only find a large effect, and it says so; the
issue asked for twelve, and the protocol records why it has nine. It says nothing about design
rationale: five of the nine are "someone is already doing this".

**Adjudicated: 18 of 18 correct, no failures — see [`eval/RESULTS.md`](eval/RESULTS.md)
for the figure with its disclosures.** Read them before quoting the number. 8 of the 18
correct outcomes are the system returning nothing, so a degenerate engine that always
returned nothing would score 8/18 on this set; the query set was curated by the person who
built the system; and the graph holds zero inferred edges **because the proposer is a stub**
(`inference.propose()` returns nothing), not because flask has none, so nothing here
measures inference. 15 Decisions out of 239 threads — coverage, not precision, is the binding limit,
and this measures precision only. That ratio has now been taken three times against three
different corpora (#46, #48, #67), and the numerator has not moved once: the window grew by
45%, then by another 7 clusters, and produced no new Decision either time. The fourteenth and
fifteenth came instead from a parser fix (#50) — two merged PRs named their motivating issue
by URL rather than by `#N`, and the reference was being dropped. The 18 adjudicated outcomes
predate all of it and are unchanged by any of it.

Most usefully: **neither defect found during the evaluation cycle was caught by the
evaluation set.** Both #16/#17 and #19 were found by a human comparing a trace to GitHub,
which is what §9 is for — and which establishes that the automatic portion of the runner
has no power over correctness.

The point-in-time control is the load-bearing mechanical check: F1 returns 1 path and drops
to 0 when asked as of 2025-06, while F2 returns 17 both now and as of 2026-12 — so the time
filter restricts in one direction only, rather than being silently ignored. **What it does not
show:** T1 returns 0 whether the filter is exact or the edge is simply dated later than the
repository wrote it (see `--as-of` above), so it can't distinguish those. It establishes that the
filter isn't ignored, not that the dates are precise (#124).

**Every Decision in a trace names the artifact it is credited to.** A Why-walk reaching a
Decision across `motivated_by` stops there and never traverses `implemented_by`, so the
only PR number on the page used to be the one inside the `thread_key` — and that key names
the *cluster*, chosen order-independently as PR-preferring-then-lowest-number. Where a
change took two attempts it names the abandoned one: decision 928 sits in
`thread:30:pr-5867`, but 5867 was never merged and PR 5899 did the work. 6 of 15 Decisions
read that way today, and 3 of 13 did when this was found (#19) — the share grew with the
corpus rather than being a quirk of the first few. The graph was right and the report was misleading, which is the worse
failure of the two — it made a stale label and a stale edge indistinguishable on sight,
and telling those apart is the whole job during adjudication. Traces now carry the current
`implemented_by` target and its merge date, every one of them if there is more than one,
with an unmerged or absent implementer flagged rather than omitted (issue #19).

### Least-privilege database roles (`dg roles`)

Until you opt in, every command connects as the database superuser. `dg roles setup` creates
three roles, `dg_owner` (owns the schema, cannot log in), `dg_app` (reads and writes rows, for
`dg ingest`) and `dg_reader` (SELECT only, for `query`, `context`, `report`, `status`, `ask` and
`snapshot export`), and from then on each command connects as the one it needs. `dg_app` cannot
alter a table, drop a trigger or constraint or the rubric function, or truncate anything, so a bug
in ingestion cannot rewrite the rules that decide what counts as a Decision. A fresh install gets
this from `dg init`. An existing install is never switched silently: `dg init` tells you to run
`dg roles setup`, which saves a snapshot, changes the owner of the existing objects without
touching a row, and writes `DG_APP_PASSWORD` and `DG_READER_PASSWORD` to `.env`. To go back,
delete those two lines. `dg doctor` shows who each surface connects as. What this protects and
what it does not (a process that can read the container's environment still sees the superuser
URL) is in [`SECURITY.md`](SECURITY.md).

## Security

[`SECURITY.md`](SECURITY.md) states what TraceMind trusts (nothing written in the ingested
repository), what leaves your machine, what listens on the network, and how to report a
vulnerability. Every statement in it names the code it describes.

## Tests

```bash
for f in db/tests/*.sql; do psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f "$f"; done
DATABASE_URL=... python -m unittest discover -s tests -t .
```

Each command prints its own totals. This section states none, because a hand-typed count
drifted from 209 to 394 before anyone noticed (#117). CI runs both on every push.

`-t .` matters. It makes `tests/` a package, whose `__init__.py` puts `src/` on the path,
so the suite runs in a plain checkout without `pip install -e .` (#123). Without it,
discovery reports 17 import errors that look like broken code.

`.github/workflows/ci.yml` runs all of it on every push and pull request, against Postgres
16 on both ends of the supported Python range. That is recent: the 0009 suite had been
aborting on its first statement since migration 0011 added a CHECK its fixture violated,
and all five of its checks were silently dead until something finally ran them (#55).

**A failing check now fails the run.** CI passes `ON_ERROR_STOP=1`, which turns a SQL
*error* into a red build; a check that merely recorded `passed = false` was not an error,
so four of the five suites then existing printed `FAIL` inside a collapsed group and
exited 0 — most of their checks could not turn the build red (#62). Each suite now prints its results table and
then raises if anything failed, and `tests/test_sql_suites.py` asserts that every file in
`db/tests/` does, so a suite added later cannot quietly arrive without it.

All SQL suites run in a transaction and roll back. The Python suite runs standalone.
Setting `DATABASE_URL` adds integration tests that seed their own fixtures (the real graph
holds no inferred edges) and tests that run every `dg report` query against the real schema,
which is the half a fixture cannot check. Docker adds tests that compile the whole package
on the oldest Python `pyproject.toml` claims to support, because the Dockerfile pins a much
newer one and otherwise nothing ever exercises the declared floor.

A run without those is still reported as `OK`, with the database-gated tests listed as
*skipped* in the summary line, so a local pass and a complete pass look alike. Read that
number. CI sets both, and skips almost nothing there.

Three of the standalone tests assert the shell wrappers are pure ASCII. Windows PowerShell
5.1 decodes a BOM-less script using the system ANSI codepage, where an em-dash's last byte
becomes a closing quote and silently truncates the string it sits in.

These run on the host and still need Python. They are for working *on* the tool; using it
needs only Docker.

## License

MIT — see [LICENSE](LICENSE).
