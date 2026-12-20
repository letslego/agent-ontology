"""Score an ontology against a golden set of real business questions.

Each golden item has a question, the reference SQL an analyst wrote, and the
structured request a good agent would send. A run compiles and executes the
request through the ontology and compares result rows with the reference
(execution match, not string match).

Two things can be tested with the same file:
    the ontology and compiler   default: replay the stored request
    your agent                  pass `agent=`, a function that turns the question
                                into a request using the service's tools
CI runs the first on every pull request and blocks a drop against `main`.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Callable

import yaml

from .models import Caller
from .service import OntologyService

Agent = Callable[[str, OntologyService, Caller], dict]


def _normalise(rows: list[tuple]) -> list[tuple]:
    def cell(value):
        if isinstance(value, float):
            return round(value, 4)
        if isinstance(value, int) and not isinstance(value, bool):
            return round(float(value), 4)
        return value
    return sorted((tuple(cell(v) for v in row) for row in rows), key=repr)


def run_golden(service: OntologyService, db_path: str | Path, golden_path: str | Path,
               agent: Agent | None = None) -> dict:
    items = yaml.safe_load(Path(golden_path).read_text()) or []
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    results = []
    for item in items:
        caller = Caller(role=item.get("role", "analyst"), agent_id="golden-eval",
                        attrs=item.get("attrs") or {})
        expected = _normalise(conn.execute(item["reference_sql"]).fetchall())
        request = agent(item["question"], service, caller) if agent else item["request"]
        answer = service.query(caller, request)
        if "error" in answer:
            results.append({"id": item["id"], "passed": False, "reason": answer["error"]["message"]})
            continue
        got = _normalise([tuple(row[c] for c in answer["columns"]) for row in answer["rows"]])
        passed = got == expected
        results.append({"id": item["id"], "passed": passed,
                        "reason": None if passed else f"rows differ: got {len(got)}, expected {len(expected)}"})
    conn.close()
    passed = sum(r["passed"] for r in results)
    return {"total": len(results), "passed": passed,
            "accuracy": round(passed / len(results), 4) if results else 0.0, "results": results}
