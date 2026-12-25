"""How many candidate repositories declare decisions in files (#187): ADR directories and
import-linter contracts, at the default branch's HEAD.

Read-only, through the `gh` CLI: one recursive tree call per repository, then the text of
`pyproject.toml`, `setup.cfg`, `tox.ini` and `.importlinter` where they exist at the top level.

    python eval/declared_prevalence.py pallets/flask urllib3/urllib3 ...

What the columns are, and are not:

- `adr_files` counts paths under a directory named `adr`, `adrs`, `decisions`,
  `decision-records` or `architecture-decisions` (any depth, any case) ending `.md`, `.rst`,
  `.txt` or `.adoc`, plus whether an adr-tools `.adr-dir` or a log4brains `.log4brains.yml`
  file exists. A directory with another name (`docs/design/`, `rfcs/`) is not counted, so this
  is a floor, not the number of repositories that record decisions somewhere.
- `import_linter` is yes when `.importlinter` exists, `pyproject.toml` has a
  `[tool.importlinter` table, or `setup.cfg` / `tox.ini` has an `[importlinter` section.
  A configuration passed with `--config` from somewhere else is not seen.
- HEAD only: a repository that had ADRs and deleted them counts as having none.
- A tree GitHub truncated (`truncated` in the output) was not read whole; its `adr_files` is
  a floor.
"""
import base64
import json
import re
import subprocess
import sys

ADR_DIR = re.compile(
    r"(?:^|/)(?:adr|adrs|decisions|decision-records|architecture-decisions)/[^/]+\.(?:md|rst|txt|adoc)$",
    re.IGNORECASE)
CONFIGS = ("pyproject.toml", "setup.cfg", "tox.ini", ".importlinter")
LINTER = {
    "pyproject.toml": re.compile(r"^\s*\[\[?\s*tool\.importlinter", re.MULTILINE),
    "setup.cfg": re.compile(r"^\s*\[importlinter", re.MULTILINE),
    "tox.ini": re.compile(r"^\s*\[importlinter", re.MULTILINE),
}


def gh(*args):
    out = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    if out.returncode:
        raise RuntimeError(out.stderr.strip())
    return json.loads(out.stdout)


def text_of(full, path):
    blob = gh("api", f"repos/{full}/contents/{path}")
    return base64.b64decode(blob["content"]).decode("utf-8", "replace")


def main(repos):
    print("repo\thead\tadr_files\tadr_dir_marker\timport_linter\ttruncated")
    for full in repos:
        try:
            repo = gh("api", f"repos/{full}")
            branch = repo["default_branch"]
            tree = gh("api", f"repos/{full}/git/trees/{branch}?recursive=1")
            paths = [t["path"] for t in tree["tree"] if t["type"] == "blob"]
            adr = [p for p in paths if ADR_DIR.search(p)]
            marker = [p for p in paths if p in (".adr-dir", ".log4brains.yml")]
            linter = ".importlinter" in paths
            for name, pattern in LINTER.items():
                if not linter and name in paths and pattern.search(text_of(full, name)):
                    linter = True
            print(f"{repo['full_name']}\t{tree['sha'][:12]}\t{len(adr)}\t{','.join(marker) or '-'}\t"
                  f"{'yes' if linter else 'no'}\t{'yes' if tree.get('truncated') else 'no'}")
        except Exception as exc:  # report and keep going; one bad name should not lose the rest
            print(f"{full}\tERROR {exc}")


if __name__ == "__main__":
    main(sys.argv[1:])
