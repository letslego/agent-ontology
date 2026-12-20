"""Read the ontology folder into an `Ontology`.

Layout:
    ontology/schema.yaml        objects and links, in LinkML
    ontology/functions/*.yaml   one approved metric or rule per file
    ontology/actions/*.yaml     one typed write per file
    ontology/policies/*.yaml    one role per file
    ontology/rejections.yaml    proposals a reviewer declined

Serving loads approved items only. The maintenance pipeline loads everything.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import yaml

from .models import (
    Action, Function, Link, ObjectType, Ontology, Policy, Property, Rejection,
)

IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")
PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _ann(node: dict | None, key: str, default: Any = None) -> Any:
    """LinkML annotations may be `key: value` or `key: {tag:, value:}`."""
    value = ((node or {}).get("annotations") or {}).get(key, default)
    if isinstance(value, dict) and "value" in value:
        return value["value"]
    return value


def _read(path: Path) -> dict:
    return yaml.safe_load(path.read_text()) or {}


def _enum_map(enums: dict, name: str) -> dict[str, Any] | None:
    spec = enums.get(name)
    if spec is None:
        return None
    out = {}
    for label, node in (spec.get("permissible_values") or {}).items():
        out[str(label)] = _ann(node, "code", str(label))
    return out


def _load_objects(schema: dict) -> dict[str, ObjectType]:
    classes = schema.get("classes") or {}
    enums = schema.get("enums") or {}
    objects: dict[str, ObjectType] = {}
    for cname, cls in classes.items():
        cls = cls or {}
        props: dict[str, Property] = {}
        links: dict[str, Link] = {}
        key = None
        for aname, attr in (cls.get("attributes") or {}).items():
            attr = attr or {}
            rng = attr.get("range", schema.get("default_range", "string"))
            status = _ann(attr, "status", "proposed")
            if attr.get("deprecated"):
                status = "deprecated"
            column = _ann(attr, "column", aname)
            if rng in classes:
                links[aname] = Link(
                    name=aname, to=rng, column=column,
                    references=_ann(attr, "references"),
                    cardinality=_ann(attr, "cardinality", "many_to_one"),
                    description=attr.get("description"), status=status,
                )
                continue
            props[aname] = Property(
                name=aname, column=column, range=rng,
                description=attr.get("description"),
                aliases=list(attr.get("aliases") or []),
                unit=_ann(attr, "unit"),
                identifier=bool(attr.get("identifier")),
                enum=_enum_map(enums, rng),
                status=status,
            )
            if attr.get("identifier"):
                key = aname
        status = _ann(cls, "status", "proposed")
        if cls.get("deprecated"):
            status = "deprecated"
        objects[cname] = ObjectType(
            name=cname, table=_ann(cls, "table", cname), key=key or "",
            description=cls.get("description"),
            aliases=list(cls.get("aliases") or []),
            properties=props, links=links, status=status,
        )
    return objects


def _version(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.yaml")):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def load_ontology(root: str | Path, include_proposed: bool = False) -> Ontology:
    """Load the ontology. By default only approved items are returned, and anything
    that depends on an unapproved item is dropped with it."""
    root = Path(root)
    objects = _load_objects(_read(root / "schema.yaml"))

    def served(status: str) -> bool:
        return status == "approved" or (include_proposed and status == "proposed")

    kept: dict[str, ObjectType] = {}
    for name, obj in objects.items():
        if not served(obj.status):
            continue
        obj.properties = {k: p for k, p in obj.properties.items() if served(p.status)}
        kept[name] = obj
    for obj in kept.values():
        obj.links = {
            k: link for k, link in obj.links.items()
            if served(link.status) and link.to in kept
        }

    functions = {}
    for path in sorted((root / "functions").glob("*.yaml")):
        fn = Function(**_read(path))
        if served(fn.status) and fn.over in kept:
            functions[fn.function] = fn

    actions = {}
    for path in sorted((root / "actions").glob("*.yaml")):
        act = Action(**_read(path))
        if served(act.status) and act.on in kept:
            actions[act.action] = act

    policies = {}
    for path in sorted((root / "policies").glob("*.yaml")):
        pol = Policy(**_read(path))
        policies[pol.role] = pol

    rejections = []
    rej_path = root / "rejections.yaml"
    if rej_path.exists():
        rejections = [Rejection(**r) for r in (_read(rej_path).get("rejections") or [])]

    return Ontology(
        objects=kept, functions=functions, actions=actions,
        policies=policies, rejections=rejections, version=_version(root),
    )


def validate_ontology(root: str | Path) -> list[str]:
    """Static checks run in CI. Returns a list of problems; empty means valid."""
    problems: list[str] = []
    try:
        full = load_ontology(root, include_proposed=True)
    except Exception as exc:  # malformed YAML or a file that fails its model
        return [f"cannot load ontology: {exc}"]

    for obj in full.objects.values():
        if not IDENT.match(obj.table):
            problems.append(f"{obj.name}: table name {obj.table!r} is not a plain identifier")
        if not obj.key:
            problems.append(f"{obj.name}: no attribute is marked `identifier: true`")
        for prop in obj.properties.values():
            if not IDENT.match(prop.column):
                problems.append(f"{obj.name}.{prop.name}: column {prop.column!r} is not a plain identifier")
        for link in obj.links.values():
            if not IDENT.match(link.column):
                problems.append(f"{obj.name}.{link.name}: column {link.column!r} is not a plain identifier")

    for fn in full.functions.values():
        obj = full.objects[fn.over]
        for ref in PLACEHOLDER.findall(fn.sql):
            if ref not in obj.properties:
                problems.append(f"function {fn.function}: {{{ref}}} is not a property of {fn.over}")
        if fn.status == "approved" and not fn.owner:
            problems.append(f"function {fn.function}: approved functions need an owner")
        if ";" in fn.sql:
            problems.append(f"function {fn.function}: sql must be a single expression")

    for act in full.actions.values():
        obj = full.objects[act.on]
        if obj.key not in act.params:
            problems.append(f"action {act.action}: params must include the key `{obj.key}` of {act.on}")
        for rule in act.rules:
            if rule.property not in obj.properties:
                problems.append(f"action {act.action}: rule property {rule.property!r} is not on {act.on}")

    for pol in full.policies.values():
        for oname, access in pol.read.items():
            obj = full.objects.get(oname)
            if obj is None:
                problems.append(f"policy {pol.role}: unknown object {oname!r}")
                continue
            for hidden in access.hide:
                if hidden not in obj.properties:
                    problems.append(f"policy {pol.role}: hides unknown property {oname}.{hidden}")
            for rule in access.rows:
                if rule.property not in obj.properties:
                    problems.append(f"policy {pol.role}: row rule on unknown property {oname}.{rule.property}")
        for name in pol.run:
            if name not in full.functions:
                problems.append(f"policy {pol.role}: unknown function {name!r}")
        for name in pol.submit:
            if name not in full.actions:
                problems.append(f"policy {pol.role}: unknown action {name!r}")
    return problems
