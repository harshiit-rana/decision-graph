"""Cross-reference parsing — the core of extraction-first edge construction (§5.1).

Every edge produced here comes from a signal literally present in the text. Nothing
in this module guesses; guessing is inference.py's job and is gated separately.

Deliberately conservative: a missed edge leaves an artifact queryable on its own,
whereas a false edge corrupts a traversal and, worse, can push a Decision over the
reconstructed rubric bar on evidence that was never really there.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# GitHub's own closing keywords. Anything else that mentions an issue is a plain
# reference — the distinction matters because `closes` counts as Validation in the
# §5.1 rubric while `references` does not.
CLOSING_KEYWORDS = r"clos(?:e|es|ed)|fix(?:|es|ed)|resolv(?:e|es|ed)"

# The two patterns resist URL fragments (`.../changes/#5448`) by DIFFERENT mechanisms,
# which is worth stating because it is not obvious and one of them is implicit:
#
#   ISSUE_REF_RE  — explicit (?<![\w/]) lookbehind.
#   CLOSES_RE     — no lookbehind, but `\s*:?\s+` makes whitespace before '#' MANDATORY,
#                   so a '#' glued to '/' or a word character cannot match.
#
# Audited over 447 stored bodies: 39 CLOSES_RE matches, the preceding character was
# whitespace in every one, and there were zero refs it accepted that the lookbehind-
# guarded pattern rejected. Relaxing that `\s+` to `\s*` would silently reintroduce the
# false-positive class, so test_closing_keyword_rejects_url_fragments pins it.
CLOSES_RE = re.compile(rf"\b(?:{CLOSING_KEYWORDS})\b\s*:?\s+#(\d+)", re.IGNORECASE)
ISSUE_REF_RE = re.compile(r"(?<![\w/])#(\d+)\b")

# GitHub honours `fixes https://github.com/owner/repo/issues/N` exactly as it honours
# `fixes #N` -- it closes the issue on merge either way. The `\s+#` mechanism above
# rejects a docs anchor and this alike, because neither has whitespace before the
# digits: right for the anchor, wrong for a real reference. Two Decisions were lost to
# that (issue #50).
#
# The owner/repo is captured rather than skipped, because the URL carries its own and it
# is not always the repo being ingested -- a body reading `.../pallets/werkzeug/pull/3219`
# would otherwise resolve 3219 against THIS repo's numbers and invent an edge to an
# unrelated issue. The caller supplies the repo to compare against; a caller that does
# not know it gets the old behaviour, which is why `repo` defaults to None and not to a
# guess.
#
# `/issues/` only. A `/pull/` URL is a PR closing a PR, which is not the
# Motivation-Implementation shape clause 3 is about.
CLOSES_URL_RE = re.compile(
    rf"\b(?:{CLOSING_KEYWORDS})\b\s*:?\s+https?://(?:www\.)?github\.com/"
    r"([\w.-]+/[\w.-]+)/issues/(\d+)\b",
    re.IGNORECASE,
)

# Pull request templates ship closing-keyword scaffolding commented out -- flask's PR 6106
# is `<!-- Fixes #11 -->` above a docs typo fix, and issue 11 is from 2010. GitHub does not
# honour a closing keyword inside an HTML comment: issue 11's timeline has five events and
# not one references 6106. We did, and queued a `closes` that only had no effect because the
# target sits outside the ingestion window (issue #59).
#
# Text a reader cannot see is not a claim the author made. Stripping is safe in a way that
# guessing at cross-repo numbers is not: this is not inferring what was meant, it is
# declining to read what was hidden.
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

# Only full 40-character SHAs. Abbreviated SHAs are indistinguishable from ordinary
# hex strings in prose and produced false edges in early testing.
SHA_RE = re.compile(r"\b([0-9a-f]{40})\b")


def visible(text: str) -> str:
    """Body text with HTML comments removed.

    Deleted rather than replaced with a space, which is the less obvious of the two and
    was got wrong first. A space would make `closes<!-- x -->#11` read as `closes #11`
    and match -- manufacturing the whitespace that CLOSES_RE deliberately requires, and so
    relaxing across a comment boundary exactly the `\\s+` guard documented above as the
    thing standing between this parser and the URL-fragment false positives. Deleting also
    reproduces GitHub, which sees `closes#11` there and closes nothing.

    The mirror-image hazard -- a comment mid-word, `clos<!-- x -->es #11`, fusing into a
    match -- is real but needs a comment inside a word, which no template or human writes.
    """
    return HTML_COMMENT_RE.sub("", text)

# "Co-authored-by: Name <email>" — an explicit authorship signal git itself defines.
COAUTHOR_RE = re.compile(r"^Co-authored-by:\s*(.+?)\s*<(.+?)>\s*$", re.IGNORECASE | re.MULTILINE)


def closing_refs(text: str | None, repo: str | None = None) -> set[int]:
    """Issue/PR numbers this text explicitly closes.

    `repo` is the "owner/name" being ingested. Pass it to also honour the full-URL form,
    `fixes https://github.com/owner/name/issues/N`, which GitHub treats as closing. Slugs
    are compared case-insensitively because GitHub's are, and a URL naming a DIFFERENT
    repository is ignored: its numbers are not this repository's numbers.
    """
    if not text:
        return set()
    text = visible(text)
    found = {int(m) for m in CLOSES_RE.findall(text)}
    if repo:
        target = repo.casefold()
        found |= {
            int(number)
            for slug, number in CLOSES_URL_RE.findall(text)
            if slug.casefold() == target
        }
    return found


def mentioned_refs(text: str | None, repo: str | None = None) -> set[int]:
    """Issue/PR numbers mentioned but not closed.

    Takes `repo` for the same reason: a number that is a *closing* reference in URL form
    must not also be reported as a bare mention, or one artifact would earn both a `closes`
    and a `references` edge and the weaker one would muddy its provenance.
    """
    if not text:
        return set()
    # `closing_refs` strips comments itself; strip here too so a `#N` that appears ONLY
    # inside one does not survive as a bare mention after the closing set fails to cancel it.
    return {int(m) for m in ISSUE_REF_RE.findall(visible(text))} - closing_refs(text, repo)


# ---------------------------------------------------------------------------
# References to ANOTHER repository (issue #202, ADR 0007)
# ---------------------------------------------------------------------------
#
# GitHub's own cross-reference syntax, and nothing looser: `owner/repo#N`, a full
# `https://github.com/owner/repo/issues/N` or `/pull/N` URL, `owner/repo@sha` (7 to 40 hex),
# a `/commit/sha` URL, and a closing keyword before the short form or an `/issues/` URL. A
# bare `repo#N` without the owner is NOT read: GitHub does not resolve it either.
#
# Same-repository forms are deliberately left to the parsers above and NOT read here, so a
# reference cannot earn two edges: `owner/thisrepo#N` (which ISSUE_REF_RE does not match,
# because a word character precedes the '#') stays unread, exactly as before #202.
#
# The lookbehind `(?<![\w/.@-])` keeps the short and commit forms from matching inside a URL
# path or an e-mail address (`github.com/a/b#1`, `me@a/b`).
_OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})"
_REPO = r"[A-Za-z0-9_.-]{1,100}"
_SHORT = rf"({_OWNER})/({_REPO})#(\d+)\b"
_ISSUE_URL = rf"https?://(?:www\.)?github\.com/({_OWNER})/({_REPO})/(?:issues|pull)/(\d+)\b"

CROSS_SHORT_RE = re.compile(rf"(?<![\w/.@-]){_SHORT}")
CROSS_URL_RE = re.compile(_ISSUE_URL, re.IGNORECASE)
CROSS_COMMIT_RE = re.compile(rf"(?<![\w/.@-])({_OWNER})/({_REPO})@([0-9a-fA-F]{{7,40}})\b")
CROSS_COMMIT_URL_RE = re.compile(
    rf"https?://(?:www\.)?github\.com/({_OWNER})/({_REPO})/commit/([0-9a-fA-F]{{7,40}})\b",
    re.IGNORECASE,
)
# The whitespace before the target is mandatory, as in CLOSES_RE. Only `/issues/` URLs close,
# as in CLOSES_URL_RE.
CROSS_CLOSES_RE = re.compile(
    rf"\b(?:{CLOSING_KEYWORDS})\b\s*:?\s+(?:{_SHORT}|"
    rf"https?://(?:www\.)?github\.com/({_OWNER})/({_REPO})/issues/(\d+)\b)",
    re.IGNORECASE,
)

# Which extractor label a cross-repository edge carries. Both are `references` edges: a
# closing keyword aimed at another repository is recorded as what it says, but it is never a
# `closes` edge, because every Decision, rubric and corroboration rule keys on `closes` and
# threads stay within one repository (migration 0011).
CROSS_REPO_MENTION = "cross_repo_ref"
CROSS_REPO_CLOSING = "cross_repo_closing_keyword"
CROSS_REPO_EXTRACTORS = (CROSS_REPO_MENTION, CROSS_REPO_CLOSING)


@dataclass(frozen=True)
class CrossRef:
    """One reference to an artifact in another repository, as the text wrote it.

    `slug` is "owner/repo", lower case (GitHub's slugs are case-insensitive). `kind` is
    "number" (an issue or a pull request: GitHub numbers them in one sequence, and an
    `/issues/N` URL redirects to `/pull/N`, so the text cannot say which) or "commit".
    """

    slug: str
    kind: str
    ident: str
    closing: bool = False

    @property
    def key(self) -> str:
        """The stub node's external_id: `owner/repo#N` or `owner/repo@sha`."""
        return f"{self.slug}#{self.ident}" if self.kind == "number" else f"{self.slug}@{self.ident}"

    @property
    def url(self) -> str:
        """Built from the coordinates. Never fetched."""
        if self.kind == "number":
            return f"https://github.com/{self.slug}/issues/{self.ident}"
        return f"https://github.com/{self.slug}/commit/{self.ident}"

    @property
    def extractor(self) -> str:
        return CROSS_REPO_CLOSING if self.closing else CROSS_REPO_MENTION

    def coordinates(self) -> dict[str, str]:
        owner, repo = self.slug.split("/", 1)
        out = {"owner": owner, "repo": repo, "kind": self.kind}
        out["number" if self.kind == "number" else "sha"] = self.ident
        return out

    @classmethod
    def from_key(cls, key: str) -> "CrossRef | None":
        """The inverse of `key`, for a stub node already stored. None if it is not one."""
        m = re.fullmatch(rf"({_OWNER}/{_REPO})(?:#(\d+)|@([0-9a-f]{{7,40}}))", key or "")
        if not m:
            return None
        if m.group(2):
            return cls(m.group(1).casefold(), "number", m.group(2))
        return cls(m.group(1).casefold(), "commit", m.group(3))


def cross_repo_refs(text: str | None, repo: str | None) -> list[CrossRef]:
    """References in `text` to artifacts in a repository other than `repo`.

    `repo` is the "owner/name" being ingested, and it is required: without it a same-repo
    `owner/name#N` cannot be told from a cross-repo one, so nothing is returned rather than a
    guess. One CrossRef per target; a target written both with and without a closing keyword is
    the closing one, as `mentioned_refs` does for same-repo numbers. Sorted, so callers are
    deterministic. HTML comments are stripped first, for the reason `visible` gives.
    """
    if not text or not repo:
        return []
    text = visible(text)
    here = repo.casefold()
    found: dict[tuple[str, str, str], bool] = {}

    def add(owner: str, name: str, kind: str, ident: str, closing: bool) -> None:
        slug = f"{owner}/{name}".casefold()
        if slug == here:
            return
        if kind == "number":
            ident = str(int(ident))
        else:
            ident = ident.lower()
        k = (slug, kind, ident)
        found[k] = found.get(k, False) or closing

    for m in CROSS_CLOSES_RE.finditer(text):
        if m.group(1):
            add(m.group(1), m.group(2), "number", m.group(3), True)
        else:
            add(m.group(4), m.group(5), "number", m.group(6), True)
    for owner, name, number in CROSS_SHORT_RE.findall(text):
        add(owner, name, "number", number, False)
    for owner, name, number in CROSS_URL_RE.findall(text):
        add(owner, name, "number", number, False)
    for owner, name, sha in CROSS_COMMIT_RE.findall(text):
        add(owner, name, "commit", sha, False)
    for owner, name, sha in CROSS_COMMIT_URL_RE.findall(text):
        add(owner, name, "commit", sha, False)
    return [CrossRef(s, k, i, c) for (s, k, i), c in sorted(found.items())]


def commit_refs(text: str | None) -> set[str]:
    if not text:
        return set()
    return set(SHA_RE.findall(text.lower()))


# ---------------------------------------------------------------------------
# Reverts (#205's trailer parser, moved here unchanged for #156's edges; #156's PR-body form)
# ---------------------------------------------------------------------------

# The extractor labels of #156's `supersedes` edges (reverts.py writes them).
REVERT_EXTRACTOR = "commit_message_revert"
PR_REVERT_EXTRACTOR = "pr_body_revert"
REVERT_EXTRACTORS = (REVERT_EXTRACTOR, PR_REVERT_EXTRACTOR)

_REVERT_RE = re.compile(r"\bThis reverts commit ([0-9a-f]{40})\b")
# What GitHub's "Revert" button writes as the first line of the revert pull request's body. Only
# at the start of a line, and only owner/repo#N: a bare "reverts #N" in prose is not this form.
_PR_REVERT_RE = re.compile(rf"^[ \t]*Reverts[ \t]+{_SHORT}", re.MULTILINE)
_FENCE_RE = re.compile(r"^[ \t]*(```|~~~).*?^[ \t]*\1[^\n]*$", re.DOTALL | re.MULTILINE)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")


def prose(text: str | None) -> str:
    """Text a reader sees as the author's own words: no HTML comments, no code (#59's rule)."""
    if not text:
        return ""
    text = _FENCE_RE.sub("", visible(text))
    return _INLINE_CODE_RE.sub("", text)


def revert_targets(message: str | None) -> list[tuple[str, str]]:
    """(full sha, the matched sentence) for each `This reverts commit <sha>` in visible prose."""
    return [(m.group(1), m.group(0) + ".") for m in _REVERT_RE.finditer(prose(message))]


def pr_revert_targets(body: str | None, repo: str | None) -> list[tuple[int, str]]:
    """(number, the matched line) for each `Reverts owner/repo#N` naming `repo`, in visible prose.

    Another repository's number is never read as this one's; no repo given -> nothing read.
    """
    if not repo:
        return []
    want = repo.casefold()
    return [(int(m.group(3)), m.group(0).strip()) for m in _PR_REVERT_RE.finditer(prose(body))
            if f"{m.group(1)}/{m.group(2)}".casefold() == want]


def coauthors(message: str | None) -> list[tuple[str, str]]:
    if not message:
        return []
    return [(name, email) for name, email in COAUTHOR_RE.findall(message)]


def parse_codeowners(text: str) -> list[tuple[int, str, list[str]]]:
    """Parse CODEOWNERS into (line_number, path_pattern, owners).

    Built and tested even though pallets/flask ships no CODEOWNERS file (issue #1),
    so the `owns` extractor no-ops there. Kept because the parser is repo-independent
    and the gap is a property of the target repo, not of the system.
    """
    rules: list[tuple[int, str, list[str]]] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        pattern, owners = parts[0], [o.lstrip("@") for o in parts[1:]]
        rules.append((lineno, pattern, owners))
    return rules
