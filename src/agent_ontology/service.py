"""The serving layer: the eight tools an agent calls.

Every tool takes a `Caller`, checks the policy, writes an audit row, and returns
plain dicts. Errors come back as `{"error": {code, message, valid}}` so an agent
can read what is valid and try again. Nothing here calls a model.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .actions import ActionRunner, Connector
from .compiler import Compiler
from .errors import OntologyError
from .executor import SqliteExecutor
from .loader import load_ontology
from .models import Caller, ObjectType, Policy, StructuredQuery
from .security import resolve_policy
from .store import Store

_WORD = re.compile(r"[a-z0-9]+")


def _tokens(text: str | None) -> set[str]:
    return set(_WORD.findall((text or "").lower().replace("_", " ")))


class OntologyService:
    def __init__(self, ontology_dir: str | Path, db_path: str | Path, store: Store | None = None,
                 connectors: dict[str, Connector] | None = None, today: date | None = None):
        self.ontology = load_ontology(ontology_dir)  # approved items only
        self.executor = SqliteExecutor(db_path)
        self.store = store or Store()
        self.compiler = Compiler(self.ontology)
        self.actions = ActionRunner(self.ontology, self.executor, self.store, connectors or {})
        self.today = today  # fixed "today" for reproducible tests and evaluation

    # -- plumbing ---------------------------------------------------------------

    def _call(self, caller: Caller, tool: str, request: Any, fn) -> dict:
        try:
            result = fn(resolve_policy(self.ontology, caller))
        except OntologyError as exc:
            self.store.audit(caller.name, caller.role, tool, request, f"error:{exc.code}",
                             version=self.ontology.version)
            return exc.to_dict()
        self.store.audit(caller.name, caller.role, tool, request, "ok", sql=result.get("sql"),
                         row_count=result.get("row_count"), version=self.ontology.version)
        return result

    def _parse(self, request: dict) -> StructuredQuery:
        try:
            return StructuredQuery.model_validate(request)
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
            raise OntologyError("bad_request", f"The request does not match the query schema: {problems}",
                                valid=list(StructuredQuery.model_fields)) from exc

    def _describe(self, obj: ObjectType, policy: Policy) -> dict:
        hidden = set(policy.read[obj.name].hide)
        return {
            "object": obj.name,
            "description": obj.description,
            "aliases": obj.aliases,
            "key": obj.key,
            "properties": [
                {"name": p.name, "type": p.range, "description": p.description, "aliases": p.aliases,
                 **({"unit": p.unit} if p.unit else {}),
                 **({"values": list(p.enum)} if p.enum else {})}
                for p in obj.properties.values() if p.name not in hidden
            ],
            "links": [
                {"name": l.name, "to": l.to, "cardinality": l.cardinality, "description": l.description}
                for l in obj.links.values() if l.to in policy.read
            ],
            "functions": [
                {"name": f.function, "description": f.description, "owner": f.owner}
                for f in self.ontology.functions.values() if f.over == obj.name and f.function in policy.run
            ],
        }

    # -- read tools -------------------------------------------------------------

    def search_ontology(self, caller: Caller, text: str, limit: int = 8) -> dict:
        """Find objects, properties and functions that match a phrase."""
        def run(policy: Policy) -> dict:
            want, hits = _tokens(text), []
            for obj in self.ontology.objects.values():
                if obj.name not in policy.read:
                    continue
                hidden = set(policy.read[obj.name].hide)
                score = len(want & (_tokens(obj.name) | _tokens(" ".join(obj.aliases)))) * 3 \
                    + len(want & _tokens(obj.description))
                if score:
                    hits.append((score, {"type": "object", "name": obj.name, "description": obj.description}))
                for prop in obj.properties.values():
                    if prop.name in hidden:
                        continue
                    score = len(want & (_tokens(prop.name) | _tokens(" ".join(prop.aliases)))) * 3 \
                        + len(want & _tokens(prop.description))
                    if score:
                        hits.append((score, {"type": "property", "name": f"{obj.name}.{prop.name}",
                                             "description": prop.description}))
            for fn in self.ontology.functions.values():
                if fn.function not in policy.run or fn.over not in policy.read:
                    continue
                score = len(want & (_tokens(fn.function) | _tokens(" ".join(fn.aliases)))) * 3 \
                    + len(want & _tokens(fn.description))
                if score:
                    hits.append((score, {"type": "function", "name": fn.function, "over": fn.over,
                                         "description": fn.description}))
            hits.sort(key=lambda h: (-h[0], h[1]["name"]))
            return {"matches": [h for _, h in hits[:limit]]}
        return self._call(caller, "search_ontology", {"text": text}, run)

    def describe_object(self, caller: Caller, name: str) -> dict:
        """Return one object's properties, links, value meanings and functions."""
        def run(policy: Policy) -> dict:
            readable = [o for o in policy.read if o in self.ontology.objects]
            if name not in self.ontology.objects:
                raise OntologyError("unknown_object", f"There is no object named {name!r}.", valid=readable)
            if name not in policy.read:
                raise OntologyError("forbidden", f"Role {policy.role!r} may not read {name}.", valid=readable)
            return self._describe(self.ontology.objects[name], policy)
        return self._call(caller, "describe_object", {"name": name}, run)

    def explain(self, caller: Caller, request: dict) -> dict:
        """Compile a request to SQL without running it."""
        def run(policy: Policy) -> dict:
            compiled = self.compiler.compile(self._parse(request), policy, caller, self.today)
            return {"sql": compiled.sql, "params": compiled.params,
                    "definitions_used": compiled.definitions_used,
                    "policy_applied": compiled.policy_applied}
        return self._call(caller, "explain", request, run)

    def query(self, caller: Caller, request: dict) -> dict:
        """Run a structured request. Returns rows, the SQL and the definitions used."""
        def run(policy: Policy) -> dict:
            compiled = self.compiler.compile(self._parse(request), policy, caller, self.today)
            result = self.executor.run(compiled)
            return {**result, "sql": compiled.sql, "params": compiled.params,
                    "definitions_used": compiled.definitions_used,
                    "policy_applied": compiled.policy_applied,
                    "ontology_version": self.ontology.version}
        return self._call(caller, "query", request, run)

    # -- write tools ------------------------------------------------------------

    def list_actions(self, caller: Caller, object_name: str | None = None) -> dict:
        """List the actions the caller may submit, optionally for one object."""
        def run(policy: Policy) -> dict:
            out = []
            for name in policy.submit:
                action = self.ontology.actions.get(name)
                if action is None or (object_name and action.on != object_name):
                    continue
                out.append({"action": action.action, "on": action.on, "description": action.description,
                            "params": action.params, "risk": action.risk,
                            "needs_approval": action.risk == "high" and caller.is_agent})
            return {"actions": out}
        return self._call(caller, "list_actions", {"object": object_name}, run)

    def submit_action(self, caller: Caller, action: str, params: dict, dry_run: bool = False,
                      idempotency_key: str | None = None) -> dict:
        """Validate and run an action, or preview it with dry_run."""
        request = {"action": action, "params": params, "dry_run": dry_run, "idempotency_key": idempotency_key}
        return self._call(caller, "submit_action", request, lambda _policy: self.actions.submit(
            caller, action, params, dry_run=dry_run, idempotency_key=idempotency_key))

    def approve_action(self, approver: Caller, approval_id: int, approve: bool = True) -> dict:
        """A person approves or rejects a pending high-risk action."""
        request = {"approval_id": approval_id, "approve": approve}
        return self._call(approver, "approve_action", request,
                          lambda _policy: self.actions.approve(approver, approval_id, approve))

    # -- feedback ---------------------------------------------------------------

    def report_problem(self, caller: Caller, question: str, request: dict | None = None,
                       note: str | None = None) -> dict:
        """File a wrong or missing answer as a gap for the maintenance pipeline."""
        def run(_policy: Policy) -> dict:
            target = (request or {}).get("object") or "unknown"
            new = self.store.add_gap("user_report", target, "user_report",
                                     {"question": question, "request": request, "note": note,
                                      "reported_by": caller.name})
            return {"status": "filed" if new else "added_to_existing", "target": target}
        return self._call(caller, "report_problem", {"question": question, "request": request}, run)
