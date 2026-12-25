# Changelog

All notable changes, in [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) style. Versions
follow [Semantic Versioning](https://semver.org/) while below 1.0, which means a minor bump may
break things. What each release must show before it is tagged is in
[docs/RELEASING.md](docs/RELEASING.md).

Backfilled on 2026-12-25 from the commit history (#165), grouped by area rather than one line per
commit. No version has been tagged yet. The owner makes the first tag, by hand, at the end of M1.

## [Unreleased]

Everything after 0.1.0. The evaluation figures behind the claims below live in
[eval/RESULTS.md](eval/RESULTS.md), [eval/RECALL_AUDIT.md](eval/RECALL_AUDIT.md) and
[eval/urllib3/FIGURES.md](eval/urllib3/FIGURES.md). Each figure there says which database it came
from and what it does not establish.

### Added
- **Reasoning.** Decision synthesis from qualifying clusters (#6), with explicit status read from
  release notes. Candidate retrieval and the traversal engine (#9). The explicit → corroborated
  evidence tier. A rule that work must have landed before a Decision is asserted (#16, #17).
- **Commands.**
  - The `dg` CLI (#29) and an interactive menu as the default front door (#37, #78).
  - `dg ask`, natural-language questions over the graph that show their evidence (#39, #65). It
    has a data boundary around repository text (#119) and checks its own paragraph against the
    trace (#125).
  - `dg query --format mermaid|dot` (#71), `dg report` (#73), `dg status`, and
    `dg snapshot export|import` (#122).
- **The JSON contract.** `dg query --format json`, a versioned contract with a published schema
  (#135). Provenance on every document (#176). The author's standing on every quoted span (#177).
  Coverage of what the window could have contained (#174). Conflicting evidence returned and
  never resolved (#175).
- **For agents.**
  - `dg query --mode attempts`: has this been tried before (#137).
  - `dg context`, a context pack with what the graph knows and what it doesn't (#138).
  - A read-only MCP server (#139).
  - `dg agent-instructions` (#185).
- **Ingestion.** Comments ingested as artifacts (#107). Webhook-driven ingestion (#113). A single
  writer, scheduled polling and each delivery applied once (ADR 0008).
- **File-level history.**
  - The files each commit changed, read from a local clone (#148).
  - `dg query --path` for a file or directory (#150), and `--path FILE:LINE` for a line (#179).
  - Renames followed where git recorded identical content (#149).
  - A file's lifecycle (added, renamed, deleted) in path answers (#193).
- **Decision history.**
  - Who closed each issue and pull request, and their standing (#155).
  - `dg export adr`, a Decision as a MADR 4.0.0 file (#188).
  - Evidence that changed after ingestion is flagged and never rewritten (#180).
  - How much a Decision's files changed since it landed, as a count (#158).
  - Where the record explains nothing, as a `dg report` section (#186).
- **Expertise.** Expert Finder names who reviewed the work (#111). Bus Factor says how few people
  the evidenced work traces to (#91).
- **Evaluation.** The §9 evaluation set and adjudication worksheet. The recall audit, which is
  re-runnable (#23, #48). Scoring from committed labels, with intervals and the always-refuse
  baseline (#128). urllib3 pre-registered (#131) and ingested into its own database (#132).
  `eval/roundtrip_check.py`.
- **Security and operations.** SECURITY.md (#126). Least-privilege database roles (#172). The
  database bound to localhost with its public password replaced (#118). `dg-webhook` on loopback
  by default (#191).
- **Decisions on record.** ADRs 0001–0009. Accepted: 0001, 0003, 0004, 0005, 0006, 0007, 0008
  and 0009. See [docs/adr/](docs/adr/).

### Changed
- An answer says whose reason it is, and labels a crossing into another thread (#129).
- An opt-in bound on how many paths an answer carries (#130).
- Retraction is its own column, and validity is never rewritten (ADR 0009, #121, #181).
- Newer data wins: a stale delivery can't move an artifact backwards (#120).
- File-level counts include only commits on the default branch (#219).

### Fixed
- **Wrong answers.** Duplicate Decisions found by the full backfill (#25). An exact title that
  lost to a fuzzy match (#101, #192). Abbreviated shas that resolved to nothing (#102).
  Identifiers inside phrases (#97). `--limit 0` claiming an empty graph (#100). Closing keywords
  read out of HTML comments (#59). Closing references written as full URLs ignored (#51).
- **Wrong wording.** Bad input printed a traceback or a false answer (#82). Refusals invented a
  reason, or hid what was said (#87, #109). A miss claimed nothing relevant exists. Point-in-time
  refusals didn't name their moment (#77).
- **Unsafe text.** A hostile corpus run through every renderer; five leaks fixed (#145).
- **Snapshots.** Import kept nothing until `56ab6c0`. It refused archives exported in another
  time zone until `4b8d11e`.
- **Operations.** `dg ask` used a retired model (#80, and again on 2026-11-18). A webhook client
  that went silent could hold the receiver. `dg status` mislabelled cursors and quiet
  repositories (#49, #93).

### Security
- See SECURITY.md. The hardening fixes were #118, #119, #126, #145 and #191.

## [0.1.0] - 2026-08-12 (never tagged)

### Added
- Phase 1: a time-versioned knowledge graph schema (PRD v3.1 §5.1), and GitHub polling ingestion
  with bounded backfill and resume (§8). Forward references are resolved through a pending queue
  (#3).
