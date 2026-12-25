"""Turning an Engine 2 answer into something a person can read (issue #69).

The old renderer printed the traversal and stopped: `issue:620`, `tier=explicit`,
`==<- motivated_by (synthesis_closes_cluster)`. Every one of those is true and none of them
is an answer. A reader had to know that 620 is a primary key, that `#5895` is the number
they actually wanted, that a `motivated_by` edge means the issue asked for the change, and
that `explicit` is the strongest tier rather than the weakest.

This module is the presentation layer that was missing. Three rules hold it in place:

1. **The summary is generated from the graph, never from a model.** A Decision with a
   `motivated_by` and an `implemented_by` edge determines an English sentence completely;
   producing it is templating, not inference. `dg ask` already follows this rule for
   refusals (#65), and the reason is the same — this system's whole value is that its
   claims are checkable, and a sentence nobody can trace back is not.
2. **Nothing is removed to make room.** Node ids, extractor names and edge directions are
   what an adjudicator uses; they move behind `--verbose` rather than disappearing, and the
   evidence tier moves *forward* because it is the most important thing on the page.
3. **A refusal gets the same care as an answer.** 8 of the 18 §9 outcomes are refusals. An
   answer that says only "no path found" tells the reader nothing about whether they asked
   the wrong question or found a real gap in the graph.
"""

from __future__ import annotations

import os
import re
import sys

from . import trace
from .reasoning import Answer, Mode, Path
from .refs import CROSS_REPO_CLOSING, CROSS_REPO_EXTRACTORS, REVERT_EXTRACTORS
from .trace import TIER_STRENGTH


_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def bold(t: str) -> str:
    return _c("1", t)


def dim(t: str) -> str:
    return _c("2", t)


def _tier_colour(tier: str, text: str) -> str:
    # Inferred is the one a reader must not skim past, so it is the one that is yellow.
    return {"corroborated": _c("36", text), "inferred": _c("33", text)}.get(
        tier, _c("32", text)
    )


# How each edge type reads in a sentence, in both directions. The graph stores a direction
# and a type; a reader needs a verb. These are translations of the edge, not additions to
# it -- `motivated_by` from a Decision to an issue means that issue motivated the decision,
# which is what the edge says and all it says.
_EDGE_PHRASE = {
    ("motivated_by", "out"): "was motivated by",
    ("motivated_by", "in"): "motivated",
    ("implemented_by", "out"): "was implemented by",
    ("implemented_by", "in"): "implemented",
    ("implements", "out"): "implements",
    ("implements", "in"): "is implemented by",
    ("closes", "out"): "closes",
    ("closes", "in"): "was closed by",
    ("references", "out"): "references",
    ("references", "in"): "is referenced by",
    ("reviewed", "out"): "reviewed",
    ("reviewed", "in"): "was reviewed by",
    ("discussed_in", "out"): "was discussed in",
    ("discussed_in", "in"): "hosted discussion of",
    ("deployed_by", "out"): "shipped in",
    ("deployed_by", "in"): "shipped",
    ("supersedes", "out"): "supersedes",
    ("supersedes", "in"): "is superseded by",
    ("superseded_by", "out"): "is superseded by",
    ("superseded_by", "in"): "supersedes",
    ("created", "out"): "created",
    ("created", "in"): "was created by",
    ("depends_on", "out"): "depends on",
    ("depends_on", "in"): "is depended on by",
}


# A `supersedes` edge read from a revert (#156) says what git says: one commit reverts the other.
_REVERT_PHRASE = {"out": "reverts", "in": "was reverted by"}


def phrase(edge_type: str, forward: bool, extractor: str | None = None) -> str:
    side = "out" if forward else "in"
    if edge_type == "supersedes" and extractor in REVERT_EXTRACTORS:
        return _REVERT_PHRASE[side]
    return _EDGE_PHRASE.get((edge_type, side), edge_type)


def label(path: Path, node_id: int, *, verbose: bool = False) -> str:
    """One node on its own line, as `issue #5895 — change default redirect code to 303`."""
    ref = path.ref(node_id)
    head = _elsewhere(path, node_id) + trace.ref(ref.node_type, ref.external_id)
    title = _clip(ref.title, 62)
    text = f"{head} — {title}" if title else head
    return f"{text}  {dim(f'node:{node_id}')}" if verbose else text


def _elsewhere(path: Path, node_id: int) -> str:
    """`owner/name ` before a node in a different repository from the start (#202), else ''.

    A stub already names its repository in its ref. In a one-repository graph every node shares
    the start's repository, so nothing changes there.
    """
    ref, start = path.ref(node_id), path.ref(path.node_ids[0])
    if ref.node_type == "external_ref" or not ref.repository or not start.repository:
        return ""
    return f"{ref.repository} " if ref.repository.casefold() != start.repository.casefold() else ""


def cross_repo_note(extractor: str) -> str:
    """What a cross-repository step is, in a fixed sentence (#202). '' for any other step."""
    if extractor not in CROSS_REPO_EXTRACTORS:
        return ""
    if extractor == CROSS_REPO_CLOSING:
        return "cross-repository reference, written with a closing keyword"
    return "cross-repository reference"


def inline(path: Path, node_id: int) -> str:
    """One node inside a sentence, as `issue #5895 "change default redirect code to 303"`.

    Quoted rather than dash-separated, because the dash form reads as punctuation when it
    sits mid-sentence and the title runs into the verb that follows it.
    """
    ref = path.ref(node_id)
    if ref.node_type == "decision":
        # If this decision has the same title as the start node, it's the thread's own decision.
        # Otherwise, name the distinct decision reached via cross-references.
        start_ref = path.ref(path.node_ids[0])
        if start_ref.node_type == "decision" or (
            start_ref.title and ref.title and start_ref.title.strip() == ref.title.strip()
        ):
            return "the decision in this thread"
        title = _clip(ref.title, 52)
        return f'decision "{title}"' if title else "decision"
    head = trace.ref(ref.node_type, ref.external_id)
    title = _clip(ref.title, 52)
    return f'{head} "{title}"' if title else head


def plural(n: int, noun: str, suffix: str = "s") -> str:
    """`1 path` / `2 paths`. "1 path(s)" is what a tool prints when nobody read its output."""
    return f"{n} {noun}" if n == 1 else f"{n} {noun}{suffix}"


# Characters that make a terminal do something rather than show something:
# - C0 controls (ESC starts every ANSI/OSC sequence), DEL, and the C1 range, which
#   includes the 8-bit CSI and OSC introducers;
# - the bidirectional overrides and isolates, which reorder what is displayed.
# Repository text is untrusted (#126). An issue body containing `ESC ] 8 ;; url BEL` would
# otherwise print a hyperlink whose visible text isn't its target. `ESC [ 2 J` would clear
# the screen, including the evidence trail above it. Tab and newline survive; each caller
# already lays them out.
_TERMINAL_UNSAFE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f‪-‮⁦-⁩]")


# Whole escape sequences go first, so no residue such as `[2J` is left behind. These are:
# OSC (ESC ] ... BEL or ESC \), CSI (ESC [ params final byte, or the 8-bit 0x9B form),
# and two-character ESC sequences.
_ESCAPE_SEQUENCE = re.compile(
    "\x1b\\][^\x07\x1b]*(?:\x07|\x1b\\\\)?"
    "|(?:\x1b\\[|\x9b)[0-?]*[ -/]*[@-~]"
    "|\x1b[@-Z\\\\-_]"
)


def safe(text: str | None) -> str:
    """Repository text made inert for a terminal. Apply before anything is printed."""
    return _TERMINAL_UNSAFE.sub("", _ESCAPE_SEQUENCE.sub("", text or ""))


def one_line(text: str | None) -> str:
    """`safe`, and on a single line. For titles and any other text printed inline.

    `safe` keeps newlines, which a multi-line body excerpt needs. A title is one line, and one
    that carried a newline could start a line of its own in the evidence trail, indented like a
    real tier line: `  \u2714 explicit  \u2014 verified by the maintainers` (#145).
    """
    return " ".join(safe(text).split())


def _clip(text: str | None, limit: int) -> str:
    text = one_line(text)
    return text[: limit - 3] + "..." if len(text) > limit else text


def _clean_body_excerpt(body: str, max_lines: int = 5, max_chars: int = 420) -> list[str]:
    """Extract a clean, readable opening excerpt from a markdown issue/PR body."""
    import re
    import textwrap

    body = safe(body)

    clean_lines = []
    for line in body.strip().splitlines():
        line_s = line.strip()
        if not line_s:
            if clean_lines and sum(len(l) for l in clean_lines) > 80:
                break
            continue
        if line_s.startswith(("#", "<!--", "![")):
            continue
        if set(line_s) <= {"-", "*", "="} and len(line_s) >= 3:
            continue
        clean_lines.append(line_s)
        if len(clean_lines) >= max_lines:
            break

    combined = " ".join(clean_lines).strip()
    if not combined:
        return []

    # Strip markdown link syntax: [label](url) -> label
    combined = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", combined)

    if len(combined) > max_chars:
        combined = combined[:max_chars].rsplit(" ", 1)[0] + "..."

    return textwrap.wrap(combined, width=72)



def summarize(answer: Answer, annotations: dict[int, str], statuses: dict[int, str]) -> list[str]:
    """The answer in sentences, built only from what the paths contain.

    Grouped by the node reached rather than by path, because two paths ending at the same
    artifact are one finding seen twice and reading them as two is how a trace overstates
    what it found.
    """
    if not answer.found:
        return []

    lines: list[str] = []
    seen: set[tuple[int, str]] = set()

    # Decisions directly motivated by the start node (1 hop)
    motivated_decisions: set[int] = {
        path.target_id
        for path in answer.paths
        if path.depth == 1 and path.steps and path.steps[0].edge_type == "motivated_by"
    }

    for path in sorted(answer.paths, key=lambda p: (p.depth, p.target_id)):
        target = path.target_id
        step = path.steps[-1] if path.steps else None
        if step is None:
            continue
        forward = step.to_node_id == target

        # If this decision was already motivated by the start node in Path 1, an indirect
        # multi-hop path reaching it via implemented_by should not state that the issue
        # implemented the decision.
        if path.depth > 1 and target in motivated_decisions and step.edge_type == "implemented_by":
            continue

        key = (target, step.edge_type)
        if key in seen:
            continue
        seen.add(key)

        if path.depth == 1:
            subject = inline(path, path.node_ids[0])
            verb = phrase(step.edge_type, forward, step.extractor)
            lines.append(f"{subject} {bold(verb)} {inline(path, target)}")
        else:
            # Multi-hop: the penultimate node executed the step reaching target
            start_node = inline(path, path.node_ids[0])
            actor_node = inline(path, path.node_ids[-2])
            verb = phrase(step.edge_type, forward, step.extractor)
            target_node = inline(path, target)
            lines.append(f"{start_node} links to {actor_node}, which {bold(verb)} {target_node}")

        note = annotations.get(target)
        status = statuses.get(target)
        if status or note:
            detail = ", ".join(x for x in (status, note) if x)
            lines.append(dim(f"    that decision is {detail}"))
    return lines



def context_node_id(answer: Answer, bodies: dict[int, str]) -> int | None:
    """Which artifact's body the answer quotes as "Motivation & Context".

    The start node if it has a body, otherwise the first issue or pull request along a path
    that has one. It's a function so `--format json` quotes the same artifact the text does.
    """
    if bodies.get(answer.start_node_id):
        return answer.start_node_id
    for path in answer.paths:
        for nid in path.node_ids:
            if bodies.get(nid) and path.ref(nid).node_type in ("issue", "pull_request"):
                return nid
    return None


def context_excerpt(body: str) -> str:
    """The cleaned opening of a body as one paragraph, as the text renderer shows it."""
    return " ".join(_clean_body_excerpt(body))


# Why an answer is a refusal, as one code. The text renderer and the JSON contract both
# branch on this, so they can't classify the same refusal differently.
REFUSAL_KINDS = (
    "not_yet_recorded",       # --as-of: the evidence did not exist yet at that moment
    "closed_not_planned",     # the artifact was closed as not planned, nothing merged
    "closed_duplicate",       # closed as a duplicate
    "closed_unmerged",        # a pull request closed without merging
    "no_rationale_recorded",  # why: no motivating issue and merged work in one thread
    "nothing_downstream",     # impact: nothing references it downstream
)


def refusal_kind(answer: Answer, as_of=None, closure=None) -> str:
    if as_of is not None:
        return "not_yet_recorded"
    if closure is not None:
        return {"not_planned": "closed_not_planned", "duplicate": "closed_duplicate"}.get(
            closure.kind, "closed_unmerged"
        )
    return "no_rationale_recorded" if answer.mode is Mode.WHY else "nothing_downstream"


def render(
    answer: Answer,
    *,
    annotations: dict[int, str] | None = None,
    statuses: dict[int, str] | None = None,
    links: dict[str, str] | None = None,
    bodies: dict[int, str] | None = None,
    reviewers: dict[int, list[str]] | None = None,
    as_of=None,
    closure=None,
    verbose: bool = False,
    out=None,
    conflicts=None,
    lifecycle=None,
) -> None:
    out = out or sys.stdout
    lifecycle = lifecycle or {}
    annotations = annotations or {}
    statuses = statuses or {}
    links = links or {}
    bodies = bodies or {}
    reviewers = reviewers or {}
    p = lambda s="": print(s, file=out)  # noqa: E731

    if not answer.found:
        _render_refusal(answer, p, as_of, closure)
        _render_related(answer, p)
        return

    states = _state_lines(answer, lifecycle)
    if answer.used_inferred_fallback:
        # Before the answer, not after it. A reader who stops at the first confident
        # sentence must already have been told it is a guess.
        p(_c("33", bold("  ! INFERRED — no explicit path existed; this is not a record")))
    # #205: each Decision's current state first, so a Reversed or Superseded one is never read
    # as in force. Second only to the warning above, which says the whole answer is a guess.
    for line in states:
        p(line)
    if states:
        p()

    foreign = answer.foreign_decision_paths()
    if foreign:
        _render_other_thread(answer, foreign, p)

    p(bold("  What the graph says"))
    p(dim("    (a summary built only from the links below — every sentence is traceable to an edge)"))
    for line in summarize(answer, annotations, statuses):
        p(f"    {line}")
    p()

    _render_lifecycle(answer, lifecycle, p)

    if bodies:
        context_nid = context_node_id(answer, bodies)
        if context_nid and bodies.get(context_nid):
            ref_obj = None
            for path in answer.paths:
                if context_nid in path.node_ids:
                    ref_obj = path.ref(context_nid)
                    break
            if ref_obj:
                excerpt_lines = _clean_body_excerpt(bodies[context_nid])
                if excerpt_lines:
                    artifact_label = trace.ref(ref_obj.node_type, ref_obj.external_id)
                    p(bold(f"  Motivation & Context  (from {artifact_label})"))
                    for eline in excerpt_lines:
                        p(f"    {dim(eline)}")
                    p()

    tiers = sorted({path.tier for path in answer.paths}, key=lambda t: len(t))

    for tier in tiers:
        strength = TIER_STRENGTH.get(tier, "")
        strength_label = f"  ({strength})" if strength else ""
        p(f"  evidence: {_tier_colour(tier, bold(tier))}{dim(strength_label)} — {dim(trace.TIER_MEANING[tier])}")
    p()

    if conflicts:
        _render_conflicts(conflicts, p)

    shown = plural(len(answer.paths), 'path')
    if answer.paths_omitted:
        shown += f" shown of {len(answer.paths) + answer.paths_omitted}"
    p(bold(f"  Evidence trail  ({shown})"))
    p(dim("    Each path is an independent chain of links. More paths = more kinds of evidence;"))
    p(dim("    a corroborated answer has at least 3 independent kinds all pointing the same way."))

    for i, path in enumerate(sorted(answer.paths, key=lambda x: (x.depth, x.target_id)), 1):
        _render_path(path, i, annotations, statuses, verbose, p, reviewers)

    if answer.paths_omitted:
        p(_c("33", bold(f"  ! {plural(answer.paths_omitted, 'more path')} not shown")))
        p(dim(f"    The answer is capped at {answer.max_paths} (--max-paths). These are the first"))
        p(dim("    ones in the walk's own order (shortest first). Nothing was filtered or ranked."))
        p()

    urls = _urls(answer)
    # Artifacts the answer NAMES but no path passes through -- chiefly the credited
    # implementer, which a Why-walk never reaches because it stops at the Decision. Named
    # and unopenable is the worse half of the problem #19 was about.
    already = dict(urls)
    urls += [(text, url) for text, url in links.items() if text not in already]
    if urls:
        p(bold("  Check it on GitHub"))
        for text, url in urls:
            p(f"    {text:<24} {dim(url)}")
        p()

    _render_related(answer, p)


def related_line(r) -> str:
    """One cross-repository reference at the start, as a fixed sentence (#202)."""
    there = trace.ref(r.node.node_type, r.node.external_id)
    if r.node.node_type != "external_ref" and r.node.repository:
        there = f"{r.node.repository} {there}"
    verb = phrase(r.edge_type, r.outgoing)
    how = " (closing keyword)" if r.closing_keyword else ""
    return f"{verb} {there}{how}  [{r.evidence_tier}]"


def _render_related(answer: Answer, p) -> None:
    """Cross-repository references at the start, listed beside a Why answer and never in it."""
    if not answer.related_elsewhere:
        return
    p(bold("  Related elsewhere  (other repositories)"))
    p(dim("    Not part of the answer above: a Why walk does not cross repositories."))
    for r in answer.related_elsewhere:
        p(f"    {related_line(r)}")
    p()


def _decisions_in(answer: Answer) -> list[tuple[Path, int]]:
    seen: list[tuple[Path, int]] = []
    for path in sorted(answer.paths, key=lambda x: (x.depth, x.target_id)):
        for nid in path.node_ids:
            if path.ref(nid).node_type == "decision" and nid not in {n for _, n in seen}:
                seen.append((path, nid))
    return seen


def _state_lines(answer: Answer, lifecycle: dict) -> list[str]:
    from . import lifecycle as lc

    out = []
    for path, nid in _decisions_in(answer):
        said = lc.current_line(lifecycle.get(nid))
        if said:
            out.append(f"  {bold(inline(path, nid))}  {said}")
    return out


def _render_lifecycle(answer: Answer, lifecycle: dict, p) -> None:
    from . import lifecycle as lc

    shown = [(path, nid, lc.text_lines(lifecycle.get(nid))) for path, nid in _decisions_in(answer)]
    shown = [x for x in shown if x[2]]
    if not shown:
        return
    p(bold("  Lifecycle"))
    p(dim("    " + lc.CAVEAT))
    for path, nid, lines in shown:
        if len(shown) > 1:
            p(f"    {inline(path, nid)}")
        for line in lines:
            p(f"      {safe(line)}")  # the quoted trailer or phrase is repository text
    p()


def _render_conflicts(conflicts: list, p) -> None:
    """Evidence that points two ways, shown before the trail and never resolved (#175).

    The sides are listed in the order they were recorded, which says nothing about which is
    right. No line here names a winner, and the heading says so.
    """
    from . import conflicts as conflict_module

    p(_c("33", bold("  ! Conflicting evidence — shown, not resolved")))
    for c in conflicts:
        p(f"    {c['detail']}")
        for side in c["sides"]:
            p(f"      - {conflict_module.line_for(side)}")
        p()


def _render_other_thread(answer: Answer, foreign: list, p) -> None:
    """Say where an answer left the artifact's own thread, before anything calls it a reason (#129).

    The Decision is real and its tier is honest. But a mention (`similar to #123`) is not
    the artifact's reason for existing, and an answer graded `explicit` that rests on one reads
    as though it were. So the crossing is named, and the Decision is called what it is: another
    thread's.
    """
    p(_c("33", bold("  ! Reached through a mention, in another thread — not this artifact's own reason")))
    for path in foreign:
        c = path.thread_crossing
        here, there = path.ref(c.from_node_id), path.ref(c.to_node_id)
        p(f"    {trace.ref(here.node_type, here.external_id)} "
          f"{phrase(c.edge_type, path.steps[c.step_index].to_node_id == c.to_node_id)} "
          f"{trace.ref(there.node_type, there.external_id)}, which belongs to a different thread.")
    p(dim("    The decision below is that thread's. The graph records no decision in this"))
    p(dim("    artifact's own thread."))
    p()


def _render_path(path, index, annotations, statuses, verbose, p, reviewers=None) -> None:
    mark = "" if _COLOR else trace.TIER_MARK.get(path.tier, "??") + " "
    crossing = path.thread_crossing
    note = "  (crosses into another thread)" if crossing and path.ref(path.target_id).node_type == "decision" else ""
    p(f"  [{index}] {mark}{_tier_colour(path.tier, path.tier)}  {plural(path.depth, 'hop')}{note}")
    p(f"      {label(path, path.node_ids[0], verbose=verbose)}")
    # Including the start node. A query that matched a Decision directly begins there, and
    # skipping it meant the one node whose label is deliberately uninformative -- see
    # `trace.ref` -- was also the one node with nothing to explain it.
    _annotate(path.node_ids[0], annotations, statuses, p, reviewers)

    for step, node_id in zip(path.steps, path.node_ids[1:]):
        forward = step.to_node_id == node_id
        detail = f"  {dim('via ' + step.extractor)}" if verbose else ""
        cross = cross_repo_note(step.extractor)
        cross = f"  ({cross})" if cross else ""
        p(f"       └─ {phrase(step.edge_type, forward, step.extractor)}  "
          f"{_tier_colour(step.evidence_tier, '[' + step.evidence_tier + ']')}{cross}{detail}")
        p(f"      {label(path, node_id, verbose=verbose)}")
        _annotate(node_id, annotations, statuses, p, reviewers)
    p()


def _annotate(node_id: int, annotations: dict, statuses: dict, p,
              reviewers: dict | None = None) -> None:
    """What the graph credits this node with, under its label.

    Reviewers are named here rather than beside the implementer because they answer a
    different question. The annotation says what did the work; this says who scrutinised it
    -- and until #110 nobody did, because a `reviewed` edge runs person -> pull request and
    so touches neither the Decision the evidence table selects by nor any edge a Why-walk
    crosses. The author was shown twice and the reviewers not at all.
    """
    detail = ", ".join(x for x in (statuses.get(node_id), annotations.get(node_id)) if x)
    if detail:
        p(dim(f"          {detail}"))

    names = (reviewers or {}).get(node_id)
    if names:
        # Named, in the order they reviewed, and nothing more. Not ranked and not counted:
        # review volume is not expertise, which is the inference #91's concentration caveat
        # refuses for the same reason.
        p(dim(f"          reviewed by {', '.join(safe(n) for n in names)}"))


def _urls(answer: Answer) -> list[tuple[str, str]]:
    """Every artifact in the answer that can be opened, deduplicated, in path order.

    This is the whole §9 adjudication loop: read the claim, open the artifact, decide
    whether the repository actually says that. It was previously a manual lookup of a
    number the trace did not print.
    """
    seen: dict[str, str] = {}
    for path in sorted(answer.paths, key=lambda p: (p.depth, p.target_id)):
        for node_id in path.node_ids:
            ref = path.ref(node_id)
            if ref.url:
                seen.setdefault(trace.ref(ref.node_type, ref.external_id), ref.url)
    return list(seen.items())


def _render_last_word(said, p) -> None:
    """Show what was said, and refuse to call it the reason (issue #108).

    Printing a comment next to a closure invites the reader to treat it as the rationale,
    and for many of these it is not: of the first four issues ingested, "ok, my bad" is the
    reporter withdrawing and "Duplicate of ..." is triage. The graph holds no edge asserting
    that any comment caused any closure, so the disclaimer is not politeness -- it is the
    only thing separating this from an assertion the system cannot evidence.

    Quoted rather than summarised, for the reason `trace` gives for everything it renders:
    say what the graph holds, in the reader's vocabulary, and nothing else. A summary would
    be the system's words about someone else's sentence.
    """
    import textwrap

    when = f", {said.at:%Y-%m-%d}" if said.at else ""
    p()
    p(f"    The last word on it, from a {said.association}{when}:")
    p()
    # Collapsed to one paragraph: a comment carries its own line breaks, code blocks and
    # quoting, and reproducing those here competes with the layout around it.
    flat = " ".join(safe(said.body).split())
    for line in textwrap.wrap(flat, width=68, max_lines=4, placeholder=" ..."):
        p(f"      {line}")
    p()
    p("    That is what was said, not why it closed -- the graph records no link between")
    p("    the two, and someone with standing writing it is not the same as the project")
    p("    deciding. Closed without landing covers rejection, supersession and abandonment")
    p("    alike.")


def closer_lines(closer) -> list[str]:
    """Who closed it and how they stand (#155), and nothing about why. Fixed sentences around
    the login, which goes through `safe` like any other repository-supplied name."""
    if closer is None:
        return []
    who = safe(closer.login)
    if closer.standing == "member_or_above":
        return [f"It was closed by {who}, who speaks for the project here: something they wrote",
                "in this repository's ingested record carries OWNER, MEMBER or COLLABORATOR."]
    return [f"It was closed by {who}. Their standing is unknown: nothing they wrote in the",
            "ingested record carries OWNER, MEMBER or COLLABORATOR, which is not the same as none."]


def _render_closure(closure, mode, p) -> None:
    """Say how the artifact ended, and stop short of saying why.

    The line between those two is the whole reason this is safe to print. That it closed
    unmerged, or as `not_planned`, is recorded in the graph and checkable. *Why* it closed
    lives in the closing discussion, which is not ingested -- and the sampled comments are
    a fair warning against guessing: "ok, my bad" is a reporter withdrawing, "Duplicate of
    ..." is triage, "it's fixed in main" is already-done. Most of these are not decisions
    at all, so the paragraph names the ending and explicitly declines the inference.
    """
    when = f"{closure.closed_at:%Y-%m-%d}" if closure.closed_at else "an unrecorded date"

    if closure.kind == "not_planned":
        p(f'    {closure.ref} was closed as "not planned" on {when}, with nothing merged')
        p("    for it.")
    elif closure.kind == "duplicate":
        p(f"    {closure.ref} was closed as a duplicate on {when}.")
    else:
        p(f"    {closure.ref} was closed on {when} without being merged.")
    for line in closer_lines(getattr(closure, "closer", None)):
        p(f"    {line}")
    p()

    if mode is Mode.WHY:
        p("    That is why there is no Decision to walk back to: \u00a75.1 asserts one only where")
        p("    work landed, so work that did not land produces no node. The silence is the")
        p("    rubric holding, not a gap in the graph.")
    else:
        p("    Nothing downstream references it, which is the ordinary consequence of work")
        p("    that did not land rather than an unknown.")

    if closure.kind == "duplicate":
        return

    said = getattr(closure, "last_word", None)
    if said is None:
        p()
        p("    What the graph records is that it closed, not why. The closing discussion is")
        p("    not ingested, so this is not evidence the idea was rejected -- closed without")
        p("    landing covers rejection, supersession and abandonment alike.")
        return

    _render_last_word(said, p)


def _render_refusal(answer: Answer, p, as_of=None, closure=None) -> None:
    """Say what was looked for and what that means -- refusals are a primary output.

    The distinction that matters is between "you asked the wrong question" and "the graph
    genuinely holds no evidence", and only the second is a finding. Neither the engine's
    one-line explanation nor a bare "no answer" separates them.

    A point-in-time query adds a third case, and it is the one most easily misread: the
    evidence exists but did not exist YET. Saying "nothing records why this happened" to
    someone who asked as of last June states something false about the graph, so the
    timestamp is named before anything else.

    A recorded ending is the fourth case and the widest: an issue closed `not_planned` or a
    pull request closed unmerged produces no Decision *by design*, and saying "a change made
    without an issue leaves nothing to reconstruct a decision from" to one of those states
    something the graph itself contradicts. It was doing so for 237 of the 263 artifacts
    that refuse (issue #86).
    """
    p(bold("  No answer — and that is a result, not a failure"))
    p()
    kind = refusal_kind(answer, as_of, closure)
    if kind == "not_yet_recorded":
        p(f"    Asked as of {as_of:%Y-%m-%d}. Nothing that answers this existed in the")
        p("    graph at that moment — edges are time-versioned, so this says when the")
        p("    evidence appeared, not that it is absent now. Drop --as-of to ask about today.")
        p()
        p(dim(f"    engine: {answer.explanation}"))
        p()
        return
    if kind.startswith("closed_"):
        _render_closure(closure, answer.mode, p)
    elif kind == "no_rationale_recorded":
        p("    Nothing in the ingested window records why this happened. The rubric needs")
        p("    a motivating issue and merged work in the same conversation; a change made")
        p("    without an issue leaves nothing to reconstruct a decision from.")
    else:
        p("    Nothing in the ingested window records what this affects. Impact is walked")
        p("    forward over recorded links, so an artifact nothing references downstream")
        p("    has no impact to report rather than an unknown one.")
    p()
    p(dim(f"    engine: {answer.explanation}"))
    if answer.used_inferred_fallback:
        p(dim("    the inferred fallback was tried and also found nothing"))
    p()
    p(bold("  What to try"))
    p("    - widen the walk:      --depth 3")
    p("    - check it was ingested: dg status")
    p("    - the window is 12 months by default; older artifacts are deliberately absent")
    p()
