# Decision timeline: src/app.py

* **2026-01-10** Proposed. [1] use a registry for plugins: [issue #1](https://github.com/o/timeline/issue/1) opened by alice (MEMBER). Tier explicit, rule `first_opened_in_thread`.
* **2026-01-11** file added. [commit 1111111](https://github.com/o/timeline/commit/1111111111111111111111111111111111111111), titled "add a plugin registry" (reaches [1]). Tier explicit, rule `git_recorded_change`.
* **2026-01-14** Implemented. [1] use a registry for plugins: [pull request #2](https://github.com/o/timeline/pull_request/2) merged; closed by bob (member\_or\_above). Tier explicit, rule `landing_merge`.
* **2026-01-30** 2 commits, no recorded decision (2026-01-30 .. 2026-02-01).
* **2026-02-09** Proposed. [2] load plugins from entry points: [issue #5](https://github.com/o/timeline/issue/5) opened by alice (MEMBER). Tier explicit, rule `first_opened_in_thread`.
* **2026-02-10** Implemented. [2] load plugins from entry points: [pull request #6](https://github.com/o/timeline/pull_request/6) merged; closed by bob (member\_or\_above). Tier explicit, rule `landing_merge`.
* **2026-02-10** Superseded. [1] use a registry for plugins: [pull request #6](https://github.com/o/timeline/pull_request/6) by alice (MEMBER), in a Decision that landed later, titled "entry point plugins". Tier explicit, rule `superseding_phrase`.
  * What was said: "replaces \#2"
  * └ superseded by [2] load plugins from entry points
* **2026-02-19** Proposed. [3] cache plugin lookups: [issue #7](https://github.com/o/timeline/issue/7) opened by alice (MEMBER). Tier explicit, rule `first_opened_in_thread`.
* **2026-02-21** Implemented. [3] cache plugin lookups: [pull request #8](https://github.com/o/timeline/pull_request/8) merged; closed by bob (member\_or\_above). Tier explicit, rule `landing_merge`.
* **2026-03-01** Reversed. [3] cache plugin lookups: [commit aaaaaaa](https://github.com/o/timeline/commit/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa) by bob, titled "Revert "cache lookups"". Tier explicit, rule `revert_trailer`.
  * What was said: "This reverts commit 8888888888888888888888888888888888888888."
* **2026-03-01** 1 commit, no recorded decision.

## Supersession chains

* [1] use a registry for plugins → superseded by [2] load plugins from entry points

## Decisions

* [1] use a registry for plugins: Superseded. Not evidenced: accepted, deprecated, reversed.
* [2] load plugins from entry points: Implemented. Not evidenced: accepted, superseded, deprecated, reversed.
* [3] cache plugin lookups: Reversed. Not evidenced: accepted, superseded, deprecated.

## What this can't show

* Not checked: the only evidence this state accepts (a deprecation label and who applied it, a DeprecationWarning added in a diff, a CHANGELOG line) is not in the graph.
* Not checked against the default branch (TraceMind has no clone here), so a gap row can include commits from pull requests that never merged.
* Nothing older than the ingested window is in the record: the earliest event shown is the earliest the graph holds, not the beginning.
* Some commits that touched this path reach no Decision.
* Renames are followed only where git recorded identical content at the new path in one commit (#149). A file moved and edited in the same commit is a delete plus an add, so its history before that is under the old path.

_Explicit signals only, each with its rule. A state shown as not evidenced was not found in the record; it is not a statement that it did not happen._

_Decision events are tier explicit: ADR 0003 lets only an explicit signal set a state, and each event names the rule that fired._

_Quoted text is what was said, as the record holds it; it is not offered as the reason._
