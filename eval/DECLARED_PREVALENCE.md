# Declared decisions in files — prevalence (#187)

**Measured 2026-12-25** with `python eval/declared_prevalence.py <repos...>` (read the script's
docstring for exactly what is counted). Sample: the 27 repositories measured for the second-repo
selection (#127, `eval/SECOND_REPO_SELECTION.md`): flask, urllib3, the 8 others in that table and
the 17 listed under it. Default branch HEAD of each, read through the GitHub API.

| | repositories |
|---|---|
| with at least one ADR file (`adr/`, `adrs/`, `decisions/`, `decision-records/`, `architecture-decisions/`) | **0 of 27** |
| with an adr-tools `.adr-dir` or log4brains `.log4brains.yml` marker | **0 of 27** |
| with an import-linter config (`.importlinter`, `[tool.importlinter` in `pyproject.toml`, `[importlinter` in `setup.cfg` / `tox.ini`) | **0 of 27** |
| trees GitHub truncated (count would be a floor) | 0 of 27 |

Per repository (HEAD sha prefix as read):

| repository | HEAD | ADR files | import-linter |
|---|---|---|---|
| pallets/flask | 49943b5a9441 | 0 | no |
| urllib3/urllib3 | 2cb4be9effbd | 0 | no |
| scrapy/scrapy | 5a327c210739 | 0 | no |
| python-poetry/poetry | 1cc21e174537 | 0 | no |
| pypa/hatch | 8ba1ac26edf0 | 0 | no |
| pytest-dev/pytest | 083dabb1e5bd | 0 | no |
| tox-dev/tox | 9b921f9cf49d | 0 | no |
| getsentry/sentry-python | 5b827c434e20 | 0 | no |
| encode/django-rest-framework | 48c6f99ac694 | 0 | no |
| pypa/packaging | 51b50e70b51e | 0 | no |
| encode/httpx | e347fb5e93b9 | 0 | no |
| pydantic/pydantic | 836193d58ead | 0 | no |
| psf/black | 5e66582788b1 | 0 | no |
| python-attrs/attrs | bc28ba9b9903 | 0 | no |
| fastapi/typer | 22c3b597b15e | 0 | no |
| marshmallow-code/marshmallow | 91094c2c2ce0 | 0 | no |
| BurntSushi/ripgrep | 496a9db8afad | 0 | no |
| sharkdp/bat | 61398f0338a7 | 0 | no |
| go-chi/chi | 7a71d40988a6 | 0 | no |
| Kludex/starlette | a82d6354056b | 0 | no |
| aio-libs/aiohttp | 8d67a9e4d5ab | 0 | no |
| pypa/twine | ecad921d4a44 | 0 | no |
| pre-commit/pre-commit | e2d26b6868e6 | 0 | no |
| Textualize/rich | 7d1483398fac | 0 | no |
| sqlalchemy/alembic | adf1e1f9a95e | 0 | no |
| pydantic/pydantic-core | 383eb95a1943 | 0 | no |
| python-jsonschema/jsonschema | 2ab7295d3b30 | 0 | no |

Checked separately in TraceMind's own clones (`D:/dg-clones`): no path in the **whole history** of
flask or urllib3 is under an ADR-named directory or named `.importlinter`, and neither
`pyproject.toml` nor urllib3's `setup.cfg` at HEAD has an import-linter section.

## What this does not establish

- The sample is not random and not representative of "repositories TraceMind might serve": it is
  open-source Python (and three Rust/Go) libraries chosen in #127 for review rates and CODEOWNERS.
  ADRs are said to be more common in application and company repositories; this sample says
  nothing about those.
- The directory names are a floor. A repository recording decisions in `docs/design/`, `rfcs/`,
  `peps/`, a wiki or issues is counted as having none.
- HEAD only; deleted ADRs are not counted.
- 0 of 27 bounds the rate in this population loosely: by the rule of three, below about 11% at
  95% confidence, not "zero".

## Go / no-go

**Recommendation (for the owner to record): no-go for anything that changes answers.** The
reader (`dg ingest` resource `declared`, `src/decision_graph/declared.py`) was built anyway, at the
coordinator's request, behind these limits: it changes no answer (no walk reads its nodes or
edges), costs one tree listing per run on a repository without candidates, and on flask and urllib3
finds nothing. Whether a Why answer should cite a declared ADR is a product decision left open; a
repository that has ADRs is the evidence that would change this.
