"""In-memory model of the ontology: objects, links, functions, actions, policies."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

Status = Literal["proposed", "approved", "deprecated"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- Layer 1: objects and links -------------------------------------------------


class Property(_Model):
    name: str
    column: str
    range: str = "string"
    description: str | None = None
    aliases: list[str] = []
    unit: str | None = None
    identifier: bool = False
    # label -> stored value, e.g. {"refunded": 3}. None when the column is not an enum.
    enum: dict[str, Any] | None = None
    status: Status = "proposed"


class Link(_Model):
    name: str
    to: str
    column: str  # foreign-key column on this object's table
    references: str | None = None  # column on the target table; defaults to its key
    cardinality: Literal["many_to_one", "one_to_one", "one_to_many"] = "many_to_one"
    description: str | None = None
    status: Status = "proposed"


class ObjectType(_Model):
    name: str
    table: str
    key: str  # name of the identifier property
    description: str | None = None
    aliases: list[str] = []
    properties: dict[str, Property] = {}
    links: dict[str, Link] = {}
    status: Status = "proposed"


# --- Layer 2: functions ---------------------------------------------------------


class Function(_Model):
    function: str
    over: str
    # SQL aggregate with {property} placeholders, resolved against `over`.
    sql: str
    description: str | None = None
    aliases: list[str] = []
    owner: str | None = None
    status: Status = "proposed"


# --- Layer 3: actions -----------------------------------------------------------

RuleOp = Literal["eq", "ne", "gt", "gte", "lt", "lte", "in", "not_in"]


class Rule(_Model):
    property: str
    op: RuleOp
    value: Any
    message: str | None = None


class Action(_Model):
    action: str
    on: str
    params: dict[str, Literal["string", "integer", "number", "boolean"]]
    calls: str  # name of a registered connector
    rules: list[Rule] = []
    risk: Literal["low", "high"] = "high"
    description: str | None = None
    status: Status = "proposed"


# --- Layer 4: policies ----------------------------------------------------------


class RowRule(_Model):
    property: str
    op: RuleOp
    value: Any  # a literal, or "$caller.<attr>"


class ObjectAccess(_Model):
    rows: list[RowRule] = []
    hide: list[str] = []


class Policy(_Model):
    role: str
    read: dict[str, ObjectAccess] = {}
    run: list[str] = []
    submit: list[str] = []


class Rejection(_Model):
    kind: str
    target: str
    reason: str | None = None
    rejected_by: str | None = None


class Ontology(_Model):
    objects: dict[str, ObjectType] = {}
    functions: dict[str, Function] = {}
    actions: dict[str, Action] = {}
    policies: dict[str, Policy] = {}
    rejections: list[Rejection] = []
    version: str = "unversioned"


# --- Callers --------------------------------------------------------------------


@dataclass(frozen=True)
class Caller:
    """Who is calling. An agent always carries its own identity and, when it acts
    for a person, that person's role as well. The stricter of the two applies."""

    role: str
    agent_id: str | None = None
    user: str | None = None
    user_role: str | None = None
    attrs: dict[str, Any] = field(default_factory=dict)

    @property
    def is_agent(self) -> bool:
        return self.agent_id is not None

    @property
    def name(self) -> str:
        if self.agent_id and self.user:
            return f"{self.agent_id} for {self.user}"
        return self.agent_id or self.user or "anonymous"


# --- Structured query (what an agent sends instead of SQL) ----------------------

FilterOp = Literal[
    "eq", "ne", "gt", "gte", "lt", "lte", "in", "not_in",
    "contains", "between", "is_null", "not_null", "in_last",
]


class Filter(_Model):
    property: str
    op: FilterOp
    value: Any = None


class OrderBy(_Model):
    by: str
    dir: Literal["asc", "desc"] = "asc"


class StructuredQuery(_Model):
    object: str
    select: list[str] = []
    measures: list[str] = []
    group_by: list[str] = []
    filters: list[Filter] = []
    order_by: list[OrderBy] = []
    limit: int = Field(default=100, ge=1)
