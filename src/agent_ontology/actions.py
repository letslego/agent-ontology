"""Layer 3: validated writes.

An action never writes to the warehouse. It calls the system of record through a
registered connector, and the change returns through normal pipelines.

Every submission passes the same gates, in order:
    policy       the caller may submit this action
    parameters   present and of the declared type
    visibility   the target row is one the caller is allowed to read
    rules        the action's own submission rules hold for that row
    dry run      stop here and report what would happen
    idempotency  a repeated key returns the first result and does nothing
    approval     a high-risk action from an agent waits for a person
    execute      call the connector, record the result
"""

from __future__ import annotations

from typing import Any, Callable

from .compiler import Compiler
from .errors import OntologyError
from .executor import SqliteExecutor
from .models import Action, Caller, Filter, Ontology, StructuredQuery
from .security import resolve_policy
from .store import Store

Connector = Callable[[dict], dict]
_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool}
_CHECKS = {
    "eq": lambda a, b: a == b, "ne": lambda a, b: a != b,
    "gt": lambda a, b: a > b, "gte": lambda a, b: a >= b,
    "lt": lambda a, b: a < b, "lte": lambda a, b: a <= b,
    "in": lambda a, b: a in b, "not_in": lambda a, b: a not in b,
}


class ActionRunner:
    def __init__(self, ontology: Ontology, executor: SqliteExecutor, store: Store,
                 connectors: dict[str, Connector]):
        self.ontology, self.executor, self.store, self.connectors = ontology, executor, store, connectors
        self.compiler = Compiler(ontology)

    # -- gates ------------------------------------------------------------------

    def _check(self, caller: Caller, name: str, params: dict) -> tuple[Action, dict]:
        policy = resolve_policy(self.ontology, caller)
        allowed = [a for a in policy.submit if a in self.ontology.actions]
        action = self.ontology.actions.get(name)
        if action is None:
            raise OntologyError("unknown_action", f"There is no action named {name!r}.", valid=allowed)
        if name not in policy.submit:
            raise OntologyError("forbidden", f"Role {policy.role!r} may not submit {name}.", valid=allowed)

        missing = [p for p in action.params if p not in params]
        extra = [p for p in params if p not in action.params]
        if missing or extra:
            raise OntologyError("bad_params", f"{name} takes exactly these parameters.",
                                valid=[f"{k}: {v}" for k, v in action.params.items()])
        for key, kind in action.params.items():
            value = params[key]
            if isinstance(value, bool) and kind != "boolean" or not isinstance(value, _TYPES[kind]):
                raise OntologyError("bad_params", f"Parameter {key!r} must be a {kind}.")

        obj = self.ontology.objects[action.on]
        hidden = set(policy.read.get(obj.name).hide) if obj.name in policy.read else set()
        wanted = sorted({obj.key, *(r.property for r in action.rules)} - hidden)
        query = StructuredQuery(object=obj.name, select=wanted, limit=2,
                                filters=[Filter(property=obj.key, op="eq", value=params[obj.key])])
        rows = self.executor.run(self.compiler.compile(query, policy, caller))["rows"]
        if not rows:
            # Same answer whether the row is missing or outside the caller's policy.
            raise OntologyError("not_found", f"No {obj.name} with {obj.key} = {params[obj.key]!r} is visible to you.")
        row = rows[0]

        for rule in action.rules:
            if rule.property not in row:
                raise OntologyError("forbidden", f"{name} checks {obj.name}.{rule.property}, which you may not read.")
            if not _CHECKS[rule.op](row[rule.property], rule.value):
                raise OntologyError("rule_failed", rule.message or
                                    f"{obj.name}.{rule.property} must be {rule.op} {rule.value!r}.")
        return action, row

    # -- public -----------------------------------------------------------------

    def submit(self, caller: Caller, name: str, params: dict, *, dry_run: bool = False,
               idempotency_key: str | None = None) -> dict:
        if not dry_run and idempotency_key:
            previous = self.store.get_run(idempotency_key)
            if previous is not None:
                if previous["action"] != name or previous["params"] != params:
                    raise OntologyError("idempotency_conflict",
                                        "This idempotency key was already used for a different request.")
                return {"status": previous["status"], "result": previous["result"],
                        "approval_id": previous["approval_id"], "replayed": True}

        action, row = self._check(caller, name, params)
        if dry_run:
            return {"status": "dry_run", "would_call": action.calls, "target": row, "params": params,
                    "needs_approval": action.risk == "high" and caller.is_agent}
        if not idempotency_key:
            raise OntologyError("idempotency_required",
                                "Send an idempotency_key so a retry cannot run the action twice.")

        if action.risk == "high" and caller.is_agent:
            who = {"agent_id": caller.agent_id, "user": caller.user,
                   "user_role": caller.user_role, "attrs": caller.attrs}
            approval_id = self.store.add_approval(name, params, caller.name, caller.role,
                                                  who, idempotency_key)
            self.store.save_run(idempotency_key, name, caller.name, params, "pending_approval",
                                approval_id=approval_id)
            return {"status": "pending_approval", "approval_id": approval_id, "replayed": False}

        result = self._execute(action, params)
        self.store.save_run(idempotency_key, name, caller.name, params, "done", result)
        return {"status": "done", "result": result, "replayed": False}

    def approve(self, approver: Caller, approval_id: int, approve: bool = True) -> dict:
        if approver.is_agent:
            raise OntologyError("forbidden", "Only a person can decide an approval.")
        approval = self.store.get_approval(approval_id)
        if approval is None or approval["status"] != "pending":
            raise OntologyError("not_found", f"There is no pending approval {approval_id}.")
        policy = resolve_policy(self.ontology, approver)
        if approval["action"] not in policy.submit:
            raise OntologyError("forbidden", f"Role {policy.role!r} may not approve {approval['action']}.")

        key = approval["idempotency_key"]
        if not approve:
            self.store.decide_approval(approval_id, "rejected", approver.name)
            self.store.save_run(key, approval["action"], approval["requested_by"], approval["params"],
                                "rejected", {"rejected_by": approver.name})
            return {"status": "rejected"}

        # Re-run every gate as the original requester: the row may have changed while waiting.
        who = approval["requester_attrs"]
        requester = Caller(role=approval["requester_role"], agent_id=who["agent_id"], user=who["user"],
                           user_role=who["user_role"], attrs=who["attrs"])
        action, _ = self._check(requester, approval["action"], approval["params"])
        result = self._execute(action, approval["params"])
        self.store.decide_approval(approval_id, "approved", approver.name)
        self.store.save_run(key, action.action, approval["requested_by"], approval["params"], "done", result)
        return {"status": "done", "result": result, "approved_by": approver.name}

    def _execute(self, action: Action, params: dict) -> dict:
        connector = self.connectors.get(action.calls)
        if connector is None:
            raise OntologyError("connector_missing", f"No connector is registered for {action.calls!r}.")
        return connector(params)
