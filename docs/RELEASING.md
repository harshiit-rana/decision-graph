# Releasing

A version number has to carry evidence, not just code (#165). Each release says what was validated,
on which repositories, and what wasn't.

## The version

- It has one source: `__version__` in `src/decision_graph/__init__.py`. `pyproject.toml` reads it
  (`dynamic = ["version"]`).
- `tests/test_version.py` checks that the two agree, and that the newest released heading in
  `CHANGELOG.md` is this version.
- Below 1.0, a minor bump may break things. There is no 1.0 until the owner decides what it
  promises.

## Proposed criteria (the owner decides)

| Version | When | It must show |
|---|---|---|
| 0.2 | M1 is done (docs truth, security fixes) | Every M1 issue closed against its criteria; SECURITY.md current; the 18 flask answers re-verified against `eval/RESULTS.md` on the adjudicated graph |
| 0.3 | M2 is done (the second-repository proof) | #134 published: urllib3's adjudicated results, with intervals and sampled recall (#133) |
| 0.4 | M3 is done (agent interface and study) | #142 published: the pre-registered agent study, scored blind, including a null result if that's what it finds |

## Steps

1. Move the `[Unreleased]` entries in `CHANGELOG.md` under `## [X.Y.Z] - YYYY-MM-DD`. Link the
   evaluation pages that back each claim, and say what wasn't checked.
2. Set `__version__` to `X.Y.Z`, then run the tests.
3. **The owner** tags the release by hand: `git tag -a vX.Y.Z -m "..." && git push origin vX.Y.Z`.
   No automation creates a tag.
4. `.github/workflows/release.yml` runs on the pushed tag:
   - It checks the tag against `__version__` and the changelog heading.
   - It builds the sdist and the wheel, and attaches them to a GitHub release whose notes are
     that changelog section.
   - Its token can only write release contents (`contents: write`). There are no package-index
     or registry credentials, and no image is published.
