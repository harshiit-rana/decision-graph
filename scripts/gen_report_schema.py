"""Writes docs/schema/report.v1.json (#173). Run from the repository root; tests/test_report_json.py
checks the committed file equals its output."""

import json

S = {"type": "string"}
SN = {"type": ["string", "null"]}
I = {"type": "integer", "minimum": 0}


def obj(props, required=None):
    return {"type": "object", "additionalProperties": False,
            "required": list(props) if required is None else required, "properties": props}


row = obj({"path": S, "commits": I, "with_decision": I, "only_through_other_thread": I,
           "only_inferred": I, "without_decision": I, "url": SN},
          required=["path", "commits", "with_decision", "only_through_other_thread", "only_inferred", "without_decision"])
person = obj({"login": S, "n": I})
authors = obj({"total": I, "authors": I, "people": {"type": "array", "items": {"$ref": "#/$defs/person"}},
               "bots": {"type": "array", "items": {"$ref": "#/$defs/person"}},
               "top": {"oneOf": [{"type": "null"}, {"$ref": "#/$defs/person"}]}})
unexplained_on = obj({
    "computed": {"const": True}, "rule": S, "commits": I, "commits_without_decision": I,
    "files": {"type": "array", "items": {"$ref": "#/$defs/coverage_row"}}, "files_total": I,
    "directories": {"type": "array", "items": {"$ref": "#/$defs/coverage_row"}}, "directories_total": I,
    "commits_files_not_in_clone": I, "commits_files_not_read": I,
    "default_branch_checked": {"type": "boolean"}, "commits_off_default_branch": I,
})
unexplained_off = obj({"computed": {"const": False}, "rule": S, "detail": S})
evidence = obj({
    "edge_type": S, "evidence_tier": {"enum": ["explicit", "corroborated", "inferred"]},
    "extractor": SN, "direction": {"enum": ["out", "in"]},
    "other": obj({"type": S, "ref": SN, "title": SN, "url": SN}),
})
decision = obj({
    "node_id": {"type": "integer"}, "status": S, "title": SN, "thread_key": SN,
    "decided_at": SN,
    "source": {"oneOf": [{"type": "null"}, obj({"type": S, "ref": SN, "url": SN})]},
    "credited": SN,
    "reviewers": {"type": "array", "items": S},
    "evidence": {"type": "array", "items": {"$ref": "#/$defs/evidence"}},
})
schema = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://github.com/harshiit-rana/decision-graph/docs/schema/report.v1.json",
    "title": "TraceMind report document, version 1 (`dg report --format json`, #173)",
    "description": ("The same read `dg report` renders as a page (report.collect), as data. Counts "
                    "only; fields named in repository_text_fields carry text written in the "
                    "repository. Additions within v1 are optional fields only."),
    **obj({
        "schema_version": {"const": 1},
        "kind": {"const": "report"},
        "repository": S,
        "generated_at": S,
        "repository_text_fields": {"type": "array", "items": S},
        "coverage": obj({"clusters": I, "decisions": I, "pull_requests": I, "issues": I, "commits": I}),
        "tiers": {"type": "array", "items": obj({"tier": S, "edges": I})},
        "decisions": {"type": "array", "items": {"$ref": "#/$defs/decision"}},
        "concentration": obj({"decisions": {"$ref": "#/$defs/authors"},
                              "merged_prs": {"$ref": "#/$defs/authors"}}),
        "unexplained": {"oneOf": [{"type": "null"}, unexplained_on, unexplained_off]},
    }),
    "$defs": {"decision": decision, "evidence": evidence, "authors": authors, "person": person,
              "coverage_row": row},
}
defs = schema.pop("$defs")


def inline(o):
    if isinstance(o, dict):
        if "$ref" in o:
            return inline(defs[o["$ref"].rsplit("/", 1)[1]])
        return {k: inline(v) for k, v in o.items()}
    if isinstance(o, list):
        return [inline(v) for v in o]
    return o


schema = inline(schema)
open("docs/schema/report.v1.json", "wb").write((json.dumps(schema, indent=2, ensure_ascii=True) + "\n").encode())
print("ok")
