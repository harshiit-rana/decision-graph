"""`dg report --format json` validates against its published schema (#173, criterion 3).

The document is `report.document(report.collect(...))`: the same read the HTML page renders, so the
two can't disagree. The fixture is `test_path_query`'s repository, which has Decisions, evidence
edges, reviewers-free PRs and a file pass, so every block of the document is populated.
"""

from __future__ import annotations

import json
import runpy
import tempfile
import unittest
from pathlib import Path

from decision_graph import contract, report
from tests.test_contract import validate
from tests.test_path_query import DSN, PathFixture

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = json.loads((ROOT / "docs" / "schema" / "report.v1.json").read_text(encoding="utf-8"))


class SchemaFileTest(unittest.TestCase):
    def test_the_committed_schema_is_the_generators_output(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "docs" / "schema").mkdir(parents=True)
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                runpy.run_path(str(ROOT / "scripts" / "gen_report_schema.py"))
            finally:
                os.chdir(cwd)
            made = (Path(tmp) / "docs" / "schema" / "report.v1.json").read_bytes()
        self.assertEqual(made.replace(b"\r\n", b"\n"),
                         (ROOT / "docs" / "schema" / "report.v1.json").read_bytes().replace(b"\r\n", b"\n"))

    def test_an_empty_graph_is_still_a_valid_document(self) -> None:
        from datetime import datetime, timezone

        empty = {"decisions": [], "evidence": {}, "annotations": {}, "reviewers": {},
                 "coverage": {"clusters": 0, "decisions": 0, "pull_requests": 0, "issues": 0, "commits": 0},
                 "tiers": [],
                 "concentration": {k: {"total": 0, "authors": 0, "people": [], "bots": [], "top": None}
                                   for k in ("decisions", "merged_prs")},
                 "unexplained": {"computed": False, "rule": "r", "detail": "d"},
                 "generated_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}
        doc = json.loads(contract.dumps(report.document(empty, "o/r")))
        self.assertEqual(validate(doc, SCHEMA), [])


@unittest.skipUnless(DSN, "DATABASE_URL not set")
class ReportJsonTest(PathFixture):
    def test_the_document_validates_and_matches_the_page_data(self) -> None:
        data = report.collect(self.conn, self.repo)
        doc = json.loads(contract.dumps(report.document(data, "o/pathfix")))
        self.assertEqual(validate(doc, SCHEMA), [])
        self.assertEqual((doc["kind"], doc["schema_version"]), ("report", 1))
        self.assertEqual([d["node_id"] for d in doc["decisions"]],
                         [d["node_id"] for d in data["decisions"]])
        self.assertTrue(doc["decisions"])
        self.assertTrue(all(d["evidence"] for d in doc["decisions"]))
        self.assertTrue(doc["unexplained"]["computed"])
        self.assertEqual(doc["unexplained"]["files_total"], data["unexplained"]["files_total"])

    def test_the_cli_prints_it(self) -> None:
        import argparse
        import io
        import os
        from contextlib import redirect_stdout
        from unittest import mock

        from decision_graph import cli

        with mock.patch.object(cli, "_connect", return_value=self.conn), \
                mock.patch.object(self.conn, "close"), mock.patch.dict(os.environ, {"TARGET_REPO": ""}):
            out = io.StringIO()
            with redirect_stdout(out):
                code = cli.cmd_report(argparse.Namespace(repo="o/pathfix", output=None, open=False,
                                                         format="json"))
        self.assertEqual(code, 0)
        self.assertEqual(validate(json.loads(out.getvalue()), SCHEMA), [])
