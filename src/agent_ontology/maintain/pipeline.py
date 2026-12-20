"""One maintenance run: find gaps, gather evidence, draft, check, write a reviewable change.

The run edits files in the ontology folder and writes `proposals/PR_BODY.md`.
It does not commit, push or merge. A scheduler (see .github/workflows/maintain.yml)
runs it on a branch and opens the pull request; a person merges it.
"""

from __future__ import annotations

import json
from pathlib import Path

from ruamel.yaml import YAML

from ..loader import load_ontology
from ..store import Store
from . import extractors, snapshot
from .jointest import test_join
from .worker import Drafter, HeuristicDrafter, Proposal, guarded_draft

# A dropped and an added column count as a rename only at or above this score:
# same type and same position. Below it they are reported as a drop and an add.
RENAME_MIN = 0.4
_ORDER = {"class": 0, "attribute": 1, "rename": 2, "deprecate": 3, "link": 4}


def find_gaps(db_snapshot: dict, previous: dict, ontology, statements: list[str], store: Store) -> dict:
    """Compare the catalog and query history with the ontology and queue what is missing."""
    by_table = {obj.table: obj for obj in ontology.objects.values()}
    diff = snapshot.diff_snapshots(previous, db_snapshot) if previous else None

    for table, meta in db_snapshot.items():
        obj = by_table.get(table)
        if obj is None:
            store.add_gap("class", table, "schema_diff", {"table": table})
            continue
        modelled = {p.column for p in obj.properties.values()} | {l.column for l in obj.links.values()}
        missing = [(p.name, p.column) for p in obj.properties.values() if p.column not in meta["columns"]
                   and p.status != "deprecated"]
        unmodelled = [c for c in meta["columns"] if c not in modelled]
        columns = list(meta["columns"])
        for name, old_column in missing:
            old_meta = (previous.get(table) or {}).get("columns", {}).get(old_column)
            match = None
            for candidate in unmodelled:
                if old_meta is None:
                    break
                score = extractors.rename_score(
                    {"type": old_meta["type"], "ordinal": old_meta.get("ordinal")},
                    {"type": meta["columns"][candidate]["type"], "ordinal": columns.index(candidate)})
                if score >= RENAME_MIN and (match is None or score > match[1]):
                    match = (candidate, score)
            if match:
                unmodelled.remove(match[0])
                store.add_gap("rename", f"{table}.{old_column}", "schema_diff", {
                    "class": obj.name, "attribute": name, "table": table,
                    "old_column": old_column, "new_column": match[0], "score": match[1]})
            else:
                store.add_gap("deprecate", f"{table}.{old_column}", "schema_diff", {
                    "class": obj.name, "attribute": name,
                    "note": f"Column {table}.{old_column} was not found in the database."})
        for column in unmodelled:
            store.add_gap("attribute", f"{table}.{column}", "schema_diff",
                          {"class": obj.name, "table": table, "column": column})

    for obj in ontology.objects.values():
        if obj.table not in db_snapshot and obj.status != "deprecated":
            store.add_gap("deprecate", obj.table, "schema_diff", {
                "class": obj.name, "note": f"Table {obj.table} was not found in the database."})

    known = {(o.table, l.column, ontology.objects[l.to].table)
             for o in ontology.objects.values() for l in o.links.values() if l.to in ontology.objects}
    for mined in extractors.mine_joins(statements):
        join = extractors.orient_join(mined["pair"], db_snapshot)
        if join is None or (join["from_table"], join["from_column"], join["to_table"]) in known:
            continue
        target = f"{join['from_table']}.{join['from_column']}->{join['to_table']}.{join['to_column']}"
        store.add_gap("link", target, "query_log",
                      {"join": join, "count": mined["count"], "example": mined["example"]})
    return diff or {}


def apply_proposal(schema_path: Path, proposal: Proposal) -> None:
    """Write one proposal into schema.yaml as `status: proposed`, keeping comments and order."""
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 120
    yaml.indent(mapping=2, sequence=4, offset=2)
    doc = yaml.load(schema_path.read_text())
    classes = doc.setdefault("classes", {})
    change = proposal.change
    stamp = {"status": "proposed", "proposed_by": proposal.drafted_by,
             "confidence": proposal.confidence, "evidence": " | ".join(proposal.evidence)}

    def attribute(spec: dict, column: str) -> dict:
        out = {}
        if spec.get("identifier"):
            out["identifier"] = True
        if spec.get("description"):
            out["description"] = spec["description"]
        if spec.get("aliases"):
            out["aliases"] = list(spec["aliases"])
        if spec.get("range") and spec["range"] != "string":
            out["range"] = spec["range"]
        out["annotations"] = {"column": column, "status": "proposed"}
        return out

    if proposal.kind == "class":
        node = {}
        if change.get("description"):
            node["description"] = change["description"]
        if change.get("aliases"):
            node["aliases"] = list(change["aliases"])
        node["annotations"] = {"table": change["table"], **stamp}
        node["attributes"] = {spec["name"]: attribute(spec, column)
                              for column, spec in change["attributes"].items()}
        classes[change["name"]] = node
    elif proposal.kind == "attribute":
        node = attribute(change, change["column"])
        node["annotations"].update(stamp)
        classes[change["class"]].setdefault("attributes", {})[change["name"]] = node
    elif proposal.kind == "link":
        node = {"range": change["to"]}
        if change.get("description"):
            node["description"] = change["description"]
        node["annotations"] = {"column": change["column"], "references": change["references"],
                               "cardinality": change["cardinality"], **stamp}
        classes[change["class"]].setdefault("attributes", {})[change["name"]] = node
    elif proposal.kind == "rename":
        # Meaning is kept; only the column moves. The attribute goes back to
        # `proposed` so it is not served until a person confirms the rename.
        ann = classes[change["class"]]["attributes"][change["attribute"]].setdefault("annotations", {})
        ann["column"] = change["new_column"]
        ann.update(stamp)
    elif proposal.kind == "deprecate":
        # Nothing is deleted. A reviewer decides whether the item should go.
        node = classes[change["class"]]
        if change.get("attribute"):
            node = node["attributes"][change["attribute"]]
        node["deprecated"] = change["note"]
    with schema_path.open("w") as handle:
        yaml.dump(doc, handle)


def _evidence(gap: dict, db_path: Path, db_snapshot: dict) -> dict:
    payload = gap["payload"]
    if gap["kind"] == "class":
        return {"table": db_snapshot[payload["table"]]}
    if gap["kind"] == "attribute":
        return {"column": db_snapshot[payload["table"]]["columns"][payload["column"]],
                "profile": {k: v for k, v in extractors.profile_column(
                    db_path, payload["table"], payload["column"]).items() if k != "values"}}
    if gap["kind"] == "link":
        join = payload["join"]
        check = test_join(db_path, join["from_table"], join["from_column"], join["to_table"], join["to_column"])
        if join["cardinality"] == "one_to_one":
            # Two primary keys: the match has to hold in both directions.
            back = test_join(db_path, join["to_table"], join["to_column"], join["from_table"], join["from_column"])
            check["match_rate"] = min(check["match_rate"], back["match_rate"])
            check["duplicate_keys"] += back["duplicate_keys"]
            check["reasons"] += back["reasons"]
            check["passed"] = check["passed"] and back["passed"]
        check["name_affinity"] = extractors.name_affinity(join)
        return {"join_test": check}
    return {"payload": payload}


def run_once(db_path: str | Path, ontology_dir: str | Path, store: Store, drafter: Drafter | None = None,
             query_log: str = "", out_dir: str | Path = "proposals", max_proposals: int = 50) -> dict:
    db_path, ontology_dir, out_dir = Path(db_path), Path(ontology_dir), Path(out_dir)
    drafter = drafter or HeuristicDrafter()
    schema_path, snap_path = ontology_dir / "schema.yaml", ontology_dir / "snapshot.json"

    db_snapshot = snapshot.take_snapshot(db_path)
    for meta in db_snapshot.values():  # remember column positions for rename scoring
        for ordinal, info in enumerate(meta["columns"].values()):
            info["ordinal"] = ordinal
    previous = snapshot.load(snap_path)
    ontology = load_ontology(ontology_dir, include_proposed=True)
    diff = find_gaps(db_snapshot, previous, ontology, extractors.split_statements(query_log), store)

    report = {"diff": diff, "proposed": [], "failed_checks": [], "skipped": [], "needs_person": []}
    gaps = sorted(store.ranked_gaps(limit=10_000), key=lambda g: (_ORDER.get(g["kind"], 9), -g["priority"]))
    for gap in gaps:
        if gap["kind"] == "user_report":
            report["needs_person"].append({"target": gap["target"], **gap["payload"]})
            continue
        if len(report["proposed"]) >= max_proposals:
            break  # the rest stay open and are picked up by the next run
        ontology = load_ontology(ontology_dir, include_proposed=True)  # sees earlier proposals

        if gap["kind"] == "link":
            tables = {o.table: o.name for o in ontology.objects.values()}
            join = gap["payload"]["join"]
            if join["from_table"] not in tables or join["to_table"] not in tables:
                report["skipped"].append({"target": gap["target"], "reason": "a table is not modelled yet"})
                continue
            gap["payload"]["from_class"] = tables[join["from_table"]]
            gap["payload"]["to_class"] = tables[join["to_table"]]

        evidence = _evidence(gap, db_path, db_snapshot)
        if gap["kind"] == "link" and not evidence["join_test"]["passed"]:
            store.close_gap(gap["id"], "failed_check")
            report["failed_checks"].append({"target": gap["target"], "count": gap["payload"]["count"],
                                            "reasons": evidence["join_test"]["reasons"]})
            continue

        proposal, reason = guarded_draft(drafter, gap, evidence, ontology)
        if proposal is None:
            store.close_gap(gap["id"], "skipped")
            report["skipped"].append({"target": gap["target"], "reason": reason})
            continue
        apply_proposal(schema_path, proposal)
        store.close_gap(gap["id"], "proposed")
        report["proposed"].append(proposal.model_dump())

    snapshot.save(db_snapshot, snap_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "proposals.json").write_text(json.dumps(report, indent=2, default=str) + "\n")
    (out_dir / "PR_BODY.md").write_text(pr_body(report))
    return report


def pr_body(report: dict) -> str:
    """The pull request description. A template, not a model call: every proposal
    already carries its evidence."""
    lines = ["# Ontology update", ""]
    if not report["proposed"]:
        lines += ["No changes proposed in this run.", ""]
    else:
        lines += [f"{len(report['proposed'])} proposed change(s). Everything below is `status: proposed` "
                  "and is not served until it is approved.", "",
                  "| Kind | Target | Confidence | Drafted by | Evidence |", "| --- | --- | --- | --- | --- |"]
        for p in report["proposed"]:
            evidence = "<br>".join(e.replace("|", "\\|") for e in p["evidence"])
            lines.append(f"| {p['kind']} | `{p['target']}` | {p['confidence']:.2f} | {p['drafted_by']} | {evidence} |")
        lines.append("")
    if report["failed_checks"]:
        lines += ["## Dropped by checks", "",
                  "These joins appear in query history but failed the join test, so they were not proposed.", ""]
        lines += [f"- `{f['target']}` (seen {f['count']} time(s)): {'; '.join(f['reasons'])}"
                  for f in report["failed_checks"]]
        lines.append("")
    if report["needs_person"]:
        lines += ["## Reported problems", "", "Wrong or missing answers reported by users. These need a person.", ""]
        lines += [f"- **{n['target']}**: {n.get('question')}" + (f" ({n['note']})" if n.get("note") else "")
                  for n in report["needs_person"]]
        lines.append("")
    if report["skipped"]:
        lines += ["## Skipped", ""] + [f"- `{s['target']}`: {s['reason']}" for s in report["skipped"]] + [""]
    lines += ["## To approve", "",
              "Change `status: proposed` to `status: approved` on each item you accept, edit any wording, "
              "and merge. To decline one for good, delete it and add it to `ontology/rejections.yaml`.", ""]
    return "\n".join(lines)
