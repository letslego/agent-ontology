"""Turn a structured query into SQL.

The model never writes SQL. It names objects, properties, links and functions;
this module validates them, applies the caller's policy and writes the joins.

Order of work, which is also the order of trust:
    1. validate   every name must exist and be approved
    2. authorise  the policy removes hidden columns and adds row filters
    3. compile    links become joins, functions become their approved SQL
The executor then runs the result with a read-only role, a timeout and a row limit.

The SQL is ANSI with `?` parameters and double-quoted identifiers. It runs as-is
on SQLite and Postgres-family engines; `sqlglot.transpile` covers other dialects.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from .errors import OntologyError
from .loader import PLACEHOLDER
from .models import Caller, Filter, ObjectType, Ontology, Policy, Property, StructuredQuery
from .security import resolve_value

MAX_LIMIT = 1000
_PERIOD = re.compile(r"^\s*(\d+)?\s*(day|week|month|quarter|year)s?\s*$", re.I)
_DAYS = {"day": 1, "week": 7, "month": 30, "quarter": 91, "year": 365}
_COMPARE = {"eq": "=", "ne": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}


def quote(identifier: str) -> str:
    return ".".join('"' + part.replace('"', '""') + '"' for part in identifier.split("."))


@dataclass
class Compiled:
    sql: str
    params: list[Any]
    columns: list[str]
    decoders: dict[str, dict[Any, str]] = field(default_factory=dict)
    definitions_used: list[dict] = field(default_factory=list)
    policy_applied: dict = field(default_factory=dict)


@dataclass
class _Ref:
    alias: str
    obj: ObjectType
    prop: Property

    @property
    def sql(self) -> str:
        return f"{self.alias}.{quote(self.prop.column)}"


class Compiler:
    def __init__(self, ontology: Ontology):
        self.ontology = ontology

    # -- public ---------------------------------------------------------------

    def compile(self, query: StructuredQuery, policy: Policy, caller: Caller,
                today: date | None = None) -> Compiled:
        ctx = _Context(self.ontology, policy, caller, today or date.today())
        base = ctx.open(query.object)

        if not (query.select or query.measures or query.group_by):
            raise OntologyError("empty_query", "Ask for at least one of select, measures or group_by.")
        if query.select and (query.measures or query.group_by):
            raise OntologyError(
                "mixed_query",
                "Use select for row-level results, or measures with group_by for totals, not both.",
            )

        outputs: list[tuple[str, str]] = []  # (sql expression, output name)
        group_exprs: list[str] = []
        for path in query.select or query.group_by:
            ref = ctx.resolve(path)
            outputs.append((ref.sql, path))
            if ref.prop.enum:
                ctx.decoders[path] = {code: label for label, code in ref.prop.enum.items()}
            if query.group_by:
                group_exprs.append(ref.sql)
        for name in query.measures:
            outputs.append((ctx.measure(name, base), name))

        where = [ctx.predicate(f) for f in query.filters]
        where = ctx.base_row_rules + where

        names = [name for _, name in outputs]
        if len(set(names)) != len(names):
            raise OntologyError("duplicate_output", "Each selected property or measure may appear once.")
        order = []
        for item in query.order_by:
            if item.by not in names:
                raise OntologyError("unknown_order_by", f"Cannot order by {item.by!r}; it is not in the output.",
                                    valid=names)
            order.append(f"{quote_alias(item.by)} {item.dir.upper()}")

        limit = min(query.limit, MAX_LIMIT)
        sql = ["SELECT " + ", ".join(f"{expr} AS {quote_alias(name)}" for expr, name in outputs)]
        sql.append(f"FROM {quote(base.table)} AS t0")
        sql.extend(ctx.join_sql)
        if where:
            sql.append("WHERE " + " AND ".join(where))
        if group_exprs:
            sql.append("GROUP BY " + ", ".join(group_exprs))
        if order:
            sql.append("ORDER BY " + ", ".join(order))
        sql.append(f"LIMIT {int(limit)}")

        return Compiled(
            sql="\n".join(sql),
            params=ctx.join_params + ctx.where_params,
            columns=names,
            decoders=ctx.decoders,
            definitions_used=ctx.definitions,
            policy_applied={
                "role": policy.role,
                "row_filters": ctx.row_filter_notes,
                "limit": limit,
            },
        )


def quote_alias(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class _Context:
    def __init__(self, ontology: Ontology, policy: Policy, caller: Caller, today: date):
        self.ontology, self.policy, self.caller, self.today = ontology, policy, caller, today
        self.aliases: dict[tuple[str, ...], tuple[str, ObjectType]] = {}
        self.join_sql: list[str] = []
        self.join_params: list[Any] = []
        self.where_params: list[Any] = []
        self.base_row_rules: list[str] = []
        self.row_filter_notes: list[str] = []
        self.decoders: dict[str, dict] = {}
        self.definitions: list[dict] = []

    # -- objects and paths ------------------------------------------------------

    def _readable(self) -> list[str]:
        return [o for o in self.policy.read if o in self.ontology.objects]

    def _object(self, name: str) -> ObjectType:
        obj = self.ontology.objects.get(name)
        if obj is None:
            raise OntologyError("unknown_object", f"There is no object named {name!r}.", valid=self._readable())
        if name not in self.policy.read:
            raise OntologyError("forbidden", f"Role {self.policy.role!r} may not read {name}.",
                                valid=self._readable())
        return obj

    def open(self, name: str) -> ObjectType:
        base = self._object(name)
        self.aliases[()] = ("t0", base)
        self.definitions.append({"type": "object", "name": base.name, "table": base.table})
        preds, params = self._row_rules(base, "t0")
        self.base_row_rules = preds
        self.where_params.extend(params)
        return base

    def _row_rules(self, obj: ObjectType, alias: str) -> tuple[list[str], list[Any]]:
        preds, params = [], []
        for rule in self.policy.read[obj.name].rows:
            prop = obj.properties[rule.property]
            value = resolve_value(rule.value, self.caller)
            sql, vals = _comparison(f"{alias}.{quote(prop.column)}", rule.op, value, prop)
            preds.append(sql)
            params.extend(vals)
            self.row_filter_notes.append(f"{obj.name}.{rule.property} {rule.op} {value!r}")
        return preds, params

    def _join(self, parent_path: tuple[str, ...], link_name: str) -> tuple[str, ObjectType]:
        path = (*parent_path, link_name)
        if path in self.aliases:
            return self.aliases[path]
        parent_alias, parent = self.aliases[parent_path]
        link = parent.links[link_name]
        if link.cardinality == "one_to_many":
            raise OntologyError(
                "fan_out",
                f"{parent.name}.{link_name} is one-to-many and would multiply rows. "
                f"Query {link.to} directly and group by its link back to {parent.name}.",
            )
        target = self._object(link.to)
        alias = f"t{len(self.aliases)}"
        target_col = link.references or target.properties[target.key].column
        on = [f"{alias}.{quote(target_col)} = {parent_alias}.{quote(link.column)}"]
        # A joined object's row rules go in the ON clause: rows the caller may not
        # see come back as NULL instead of leaking or silently dropping base rows.
        preds, params = self._row_rules(target, alias)
        on.extend(preds)
        self.join_params.extend(params)
        self.join_sql.append(f"LEFT JOIN {quote(target.table)} AS {alias} ON " + " AND ".join(on))
        self.aliases[path] = (alias, target)
        self.definitions.append({"type": "link", "name": f"{parent.name}.{link_name}", "to": target.name})
        return alias, target

    def resolve(self, path: str) -> _Ref:
        parts = path.split(".")
        walked: tuple[str, ...] = ()
        alias, obj = self.aliases[()]
        for segment in parts[:-1]:
            if segment not in obj.links:
                raise OntologyError("unknown_link", f"{obj.name} has no link named {segment!r}.",
                                    valid=list(obj.links))
            alias, obj = self._join(walked, segment)
            walked = (*walked, segment)
        return self._property(alias, obj, parts[-1])

    def _property(self, alias: str, obj: ObjectType, name: str) -> _Ref:
        hidden = set(self.policy.read[obj.name].hide)
        visible = [p for p in obj.properties if p not in hidden]
        if name in obj.links:
            raise OntologyError(
                "link_not_property",
                f"{obj.name}.{name} is a link. Follow it to a property, for example "
                f"{name}.{self.ontology.objects[obj.links[name].to].key}.",
            )
        if name not in obj.properties:
            raise OntologyError("unknown_property", f"{obj.name} has no property named {name!r}.", valid=visible)
        if name in hidden:
            raise OntologyError("forbidden", f"Role {self.policy.role!r} may not read {obj.name}.{name}.",
                                valid=visible)
        return _Ref(alias, obj, obj.properties[name])

    # -- measures and filters ---------------------------------------------------

    def measure(self, name: str, base: ObjectType) -> str:
        fn = self.ontology.functions.get(name)
        allowed = [f for f in self.policy.run if f in self.ontology.functions
                   and self.ontology.functions[f].over == base.name]
        if fn is None:
            raise OntologyError("unknown_function", f"There is no function named {name!r}.", valid=allowed)
        if name not in self.policy.run:
            raise OntologyError("forbidden", f"Role {self.policy.role!r} may not run {name}.", valid=allowed)
        if fn.over != base.name:
            raise OntologyError("wrong_object",
                                f"{name} is defined over {fn.over}, not {base.name}. Query {fn.over} instead.",
                                valid=allowed)
        sql = PLACEHOLDER.sub(lambda m: self._property("t0", base, m.group(1)).sql, fn.sql)
        self.definitions.append({"type": "function", "name": fn.function, "owner": fn.owner,
                                 "description": fn.description})
        return f"({sql})"

    def predicate(self, flt: Filter) -> str:
        ref = self.resolve(flt.property)
        sql, params = _comparison(ref.sql, flt.op, flt.value, ref.prop, self.today)
        self.where_params.extend(params)
        return sql


def _encode(value: Any, prop: Property) -> Any:
    """Translate an enum label ('refunded') to its stored value (3)."""
    if prop.enum is None or value is None:
        return value
    if value in prop.enum:
        return prop.enum[value]
    if value in prop.enum.values():
        return value
    raise OntologyError("unknown_value", f"{value!r} is not a value of {prop.name}.", valid=list(prop.enum))


def _comparison(col: str, op: str, value: Any, prop: Property,
                today: date | None = None) -> tuple[str, list[Any]]:
    if op in _COMPARE:
        return f"{col} {_COMPARE[op]} ?", [_encode(value, prop)]
    if op in ("in", "not_in"):
        if not isinstance(value, list) or not value:
            raise OntologyError("bad_filter", f"{op} needs a non-empty list of values.")
        marks = ", ".join("?" for _ in value)
        keyword = "IN" if op == "in" else "NOT IN"
        return f"{col} {keyword} ({marks})", [_encode(v, prop) for v in value]
    if op == "between":
        if not isinstance(value, list) or len(value) != 2:
            raise OntologyError("bad_filter", "between needs a list of two values: [low, high].")
        return f"{col} BETWEEN ? AND ?", [_encode(v, prop) for v in value]
    if op == "contains":
        escaped = str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"{col} LIKE ? ESCAPE '\\'", [f"%{escaped}%"]
    if op == "is_null":
        return f"{col} IS NULL", []
    if op == "not_null":
        return f"{col} IS NOT NULL", []
    if op == "in_last":
        if prop.range not in ("date", "datetime"):
            raise OntologyError("bad_filter", f"in_last needs a date property; {prop.name} is {prop.range}.")
        match = _PERIOD.match(str(value))
        if not match:
            raise OntologyError("bad_filter", "in_last takes a period such as '30 days', '2 weeks' or 'quarter'.")
        days = int(match.group(1) or 1) * _DAYS[match.group(2).lower()]
        cutoff = (today or date.today()) - timedelta(days=days)
        return f"{col} >= ?", [cutoff.isoformat()]
    raise OntologyError("bad_filter", f"Unknown filter operator {op!r}.")
