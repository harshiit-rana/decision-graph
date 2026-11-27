---
# Exported by TraceMind (dg export adr) from o/r on 2026-11-27, as MADR 4.0.0.
# One-way: editing this file changes nothing in the graph. Every statement links to the
# record it came from; "not evidenced" means the repository recorded nothing for it.
status: accepted
date: 2026-01-25
---

# redirect defaults to 303

## Context and Problem Statement

[issue #100](https://github.com/o/r/issues/100), "change default redirect code to 303", opened by maint on 2026-01-23, motivated this change.

> Redirect defaults to a 302. Use 303 instead.

## Considered Options

* redirect defaults to 303 ([pull request #101](https://github.com/o/r/pull/101))

Any other option: not evidenced in the repository. The graph records the work that landed, not the alternatives weighed against it. A pull request that was closed without merging is not shown here as a rejected option, because nothing records that it was one.

## Decision Outcome

Chosen option: "redirect defaults to 303", because: not evidenced in the repository. The graph records that this work landed, not why it was chosen.

* [pull request #101](https://github.com/o/r/pull/101): "redirect defaults to 303", merged 2026-01-25, opened by maint.
* Reviewed by rev1, rev2 (GitHub reviews on the implementing pull request).
* Released in [release 3.2.0](https://github.com/o/r/releases/3.2.0), "3.2.0", 2026-02-01.

### Consequences

Not evidenced in the repository.

## More Information

* How this Decision came to exist in the graph: `reconstructed`: rebuilt by the rubric from a motivating issue and merged work in one thread.
* Status `accepted` is the only MADR status the graph can support: it asserts a Decision only where work landed. Whether it was later deprecated or superseded is not evidenced in the repository.
* Decision makers, consulted, informed: not evidenced in the repository. Opening, reviewing or merging a pull request is recorded; deciding is not.
* Source: TraceMind, Decision node 42. Ask `dg query` about the issue or pull request above for the full evidence trail with tiers.
