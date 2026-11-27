# urllib3: figures from the first ingestion (#132), beside the predictions (#131)

**Measured 2026-11-27.** The predictions in `predictions.md` were registered on 2026-10-17. On
2026-11-27, before this run, an annotation was committed and pushed (`3a205d1`). It gives the
window this run would pin and the figures expected for it. Nothing in `predictions.md` is edited
here. Misses are explained, not adjusted.

**What the corpus is.** The database is `dg_urllib3` on a host scratch PostgreSQL 16 (`fsync=off`,
port 55499), not Docker and not a published service. It was populated by one `dg ingest --repo
urllib3/urllib3` at code `6f465ee`. Nobody has adjudicated it: no answer here has been checked by
a person against GitHub. That is #134. These are counts of what the extractors and rubric
produced, not claims that they are correct.

## The run

| | |
|---|---|
| Started / finished | 2026-11-27 17:01:44Z / 17:15:15Z (13.5 min), one run, exit 0 |
| Window floor pinned | 2025-12-02T17:01:45Z (`now - 360 days`), as the annotation said |
| Watermarks | issues and pull requests through 2026-11-27T14:44Z (the run date); commits 2026-11-25; releases 2026-09-15 (latest release) |
| GitHub API requests | **1,508** (the run's own count). The token's core budget went from 4,818 to 3,207, which includes this session's `gh` calls |
| Runs the rate limit required | **none**: completed in one run inside one hourly budget |
| Clone (#148) | `D:\dg-clones\urllib3\urllib3.git`; 1,419 commits read, 0 not in the clone, 588 files, 6,652 `modifies`, 11 exact renames |
| Snapshot (#122) | `urllib3-2026-11-27.dgsnap`, 2,833,534 bytes, 30,951 rows, sha256 `e35b2455d2203dc5a63b818ea9a4be8cef264956fed05b82486eebdc1fc0703c`. Restored into an empty database, every table matched the manifest. **Local only, not published yet** (the owner's decision) |

An aside on a run that came first. A previous attempt at 17:01:02Z exited before any request:
the CLI, called as a module on the host without `DG_PROJECT_DIR`, didn't read `.env`. It wrote
nothing: 0 nodes and 0 cursors, checked before the rerun. So the floor above is the only one
ever pinned.

## The four required predictions

| Quantity | Registered 2026-10-17 | Expected (annotation `3a205d1`) | **Measured** | Verdict |
|---|---|---|---|---|
| Decisions | 28 (accept 24 to 33) | 28 | **28** | inside the range, and matches the window-adjusted figure |
| Explicit / reconstructed | 14 / 14 (accept 12 to 16 explicit) | 12, or 13 | **12 / 16** | inside the range, at the low end, as the annotation said |
| Corroborated Decision threads | 27 of 28 (accept ≥ 25) | 26 of 28, or 27 if #1496's thread is | **27 of 28** | inside the range. The uncorroborated thread is PR #4990's, the one the registration named |
| `owns` edges | 20 | 20 | **20** | exact |

The total matches the registration (28), but not for the registered reasons. Three registered
Decision threads are outside this window, two came in by `updated_at`, and one is new:

- **Out:** #3697→#3693, #3705→#3700 and #3711→#3710 would have been out by merge date. But #3711
  was updated after the floor, so it is in (below). #3697 and #3705 are out: both were last
  updated before the floor.
- **In by `updated_at`:** #3711→#3710 (merged a day before the floor, updated after it), and
  #1496→#1368, a PR merged in **2019**. A bulk update on 2026-09-30 touched it and the issues it
  closes. It is a Decision about 2019 work and corroborated. It exists only because of that
  bulk update, and is an example of what the annotation's last paragraph warns about.
- **New:** #5347→#5346 (merged after registration).

The per-Decision list (PR, issue, status, corroborated) is in `results/decisions.txt` (from `eval/urllib3/decisions.sql`).

## The further predictions

| Prediction | Measured | |
|---|---|---|
| ~19% of merged PRs are in a Decision thread | 28 of 167 merged PRs ingested (**17%**): 160 merged in the window, plus the 7 pre-floor PRs pulled by `updated_at` that the annotation listed | close |
| 25% of merged PRs bot-authored; **no** Decision PR bot-authored | 34 of 167 (20%); **0** bot-authored Decision PRs | the second, which is the falsifiable one, holds |
| GitHub sidebar-only links don't become Decisions (#3799, #4954, #5020, #5093, #5140 in this window) | none of the five implements a Decision | holds |
| No closed-as-duplicate issue in the window | issue outcomes: 54 completed, 11 not_planned, 0 duplicate | holds |
| 1,000 to 3,000 requests, one run | 1,508, one run | holds |
| The 29 registered queries | **not run here.** Running them is #134, which adjudicates each against GitHub. The annotation records which ones the window changes (R6, I2, T1) | n/a |

## The four scripts, and the round trip

Each output is committed under `results/`. They were run against `dg_urllib3` with repository
node id 1:

```
psql -h 127.0.0.1 -p 55499 -U postgres -d dg_urllib3 -v repo=1 -f eval/figures.sql            > eval/urllib3/results/figures.txt
psql -h 127.0.0.1 -p 55499 -U postgres -d dg_urllib3 -v repo=1 -f eval/recall_audit.sql       > eval/urllib3/results/recall_audit.txt
psql -h 127.0.0.1 -p 55499 -U postgres -d dg_urllib3 -v repo=1 -f eval/thread_key_census.sql  > eval/urllib3/results/thread_key_census.txt
GITHUB_TOKEN=... DATABASE_URL=.../dg_urllib3 python eval/b2_landing_check.py                  > eval/urllib3/results/b2_landing_check.txt
DATABASE_URL=.../dg_urllib3 python eval/roundtrip_check.py --repo urllib3/urllib3            > eval/urllib3/results/roundtrip.txt
DATABASE_URL=.../dg_urllib3 python eval/measure_traversal.py --repo urllib3/urllib3           > eval/urllib3/results/traversal.json
DATABASE_URL=.../dg_urllib3 python eval/measure_cross_thread.py --repo urllib3/urllib3        > eval/urllib3/results/cross_thread.json
```

- **Corpus:** 458 PRs, 121 issues, 1,419 commits, 59 releases, 376 thread clusters. Decisions
  are 7.4% of threads, against flask's 15 of about 239. The corroborated tier holds 809 edges in 56
  threads.
- **B2 landing check:** no recall gap. Every B2 commit diverged from `main`, so the landing gate
  was right on all of them.
- **Round trip: 2,057 of 2,057 identifier forms resolve to the same node.** That covers 121
  issues, 458 pull requests, 1,419 commits and 59 release names. It passes only with #192's fix:
  the same check on the flask scratch ingest found release names resolving to other releases
  (762 of 781 before the fix). People, comments, files, workflows, CODEOWNERS scopes and Decisions
  aren't query starts and aren't scored.
- **Traversal size (#130), impact walk from every start:**

  | | depth 2 paths p50 / p95 / max | depth 3 paths p50 / p95 / max | depth 3 latency p50 / p95 / max |
  |---|---|---|---|
  | urllib3 | 7 / 42 / 195 | 15 / 180 / 529 | 19.7 / 98.1 / 428 ms |
  | flask (scratch ingest `dg_audit`) | 2 / 13 / 83 | 2 / 31 / 184 | 2.6 / 9.7 / 49 ms |

  The worst urllib3 start is release 2.8.0, which cites 29 artifacts: 529 paths in 428 ms. The
  latencies were measured on this laptop's scratch database and mean nothing about another
  machine. The flask figures come from the scratch ingest, not the adjudicated graph.
- **Cross-thread walks (#129), depth 3:** of 1,998 artifacts asked, 235 reach only their own
  thread's Decision, 92 reach only another thread's, 6 reach both, and 1,665 reach none. All 136
  crossing paths cross on `references`. On the flask scratch ingest the same counts are 57 / 23 /
  7 / 656 of 743, with 48 crossing paths on `references`. These are the inputs #129's rule needs;
  choosing the rule is the owner's.

## Bugs found

- **#192:** an exact title match lost to a fuzzy match scoring 1.0. Found by the round trip on
  flask before this run, fixed in `6f465ee`; this run is after the fix.
- Nothing else failed here. That isn't a claim of no bugs: no answer has been adjudicated yet (#134).
