"""One version, stated once (#165): `__version__` is the source, pyproject reads it, and the newest
released section of CHANGELOG.md names it."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


def source_version() -> str:
    text = (ROOT / "src" / "decision_graph" / "__init__.py").read_text(encoding="utf-8")
    found = re.findall(r'^__version__ = "([^"]+)"', text, re.M)
    assert len(found) == 1, found
    return found[0]


class VersionTest(unittest.TestCase):
    def test_version_is_semver(self) -> None:
        self.assertRegex(source_version(), SEMVER)

    def test_pyproject_reads_the_source_instead_of_restating_it(self) -> None:
        text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        project = text.split("[project]", 1)[1].split("\n[", 1)[0]
        self.assertNotRegex(project, r'(?m)^version\s*=')
        self.assertRegex(project, r'(?m)^dynamic\s*=\s*\[\s*"version"\s*\]')
        self.assertIn('version = {attr = "decision_graph.__version__"}', text)

    def test_the_newest_released_changelog_section_is_this_version(self) -> None:
        text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        headings = re.findall(r"^## \[([^\]]+)\]", text, re.M)
        self.assertEqual(headings[0], "Unreleased")
        released = [h for h in headings if h != "Unreleased"]
        self.assertTrue(released)
        self.assertEqual(released[0], source_version())

    def test_the_release_workflow_checks_the_tag_and_cannot_publish_packages(self) -> None:
        wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertIn("tags:", wf)
        self.assertIn("contents: write", wf)
        self.assertNotIn("id-token", wf)          # no trusted publishing to a package index
        self.assertNotRegex(wf, r"(?i)pypi|twine|docker push|packages: write")
        self.assertIn("__version__", wf)          # the tag is checked against the source


if __name__ == "__main__":
    unittest.main()
