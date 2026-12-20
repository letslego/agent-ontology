"""Layer 4: one policy check for reads, functions and actions.

Deny by default. An object, function or action that the caller's policy does not
name is not reachable. When an agent acts for a person, the two policies are
intersected, so the agent can never do more than either of them alone.
"""

from __future__ import annotations

from typing import Any

from .errors import OntologyError
from .models import Caller, ObjectAccess, Ontology, Policy


def _intersect(a: Policy, b: Policy) -> Policy:
    read = {}
    for name in a.read.keys() & b.read.keys():
        read[name] = ObjectAccess(
            rows=[*a.read[name].rows, *b.read[name].rows],
            hide=sorted({*a.read[name].hide, *b.read[name].hide}),
        )
    return Policy(
        role=f"{a.role}+{b.role}",
        read=read,
        run=[f for f in a.run if f in b.run],
        submit=[s for s in a.submit if s in b.submit],
    )


def resolve_policy(ontology: Ontology, caller: Caller) -> Policy:
    policy = ontology.policies.get(caller.role)
    if policy is None:
        raise OntologyError("unknown_role", f"No policy is defined for role {caller.role!r}.",
                            valid=list(ontology.policies))
    if caller.user_role and caller.user_role != caller.role:
        other = ontology.policies.get(caller.user_role)
        if other is None:
            raise OntologyError("unknown_role", f"No policy is defined for role {caller.user_role!r}.",
                                valid=list(ontology.policies))
        policy = _intersect(policy, other)
    return policy


def resolve_value(value: Any, caller: Caller) -> Any:
    """Replace `$caller.<attr>` with the caller's attribute. A missing attribute
    denies the request; it never widens it."""
    if isinstance(value, str) and value.startswith("$caller."):
        attr = value.split(".", 1)[1]
        if attr not in caller.attrs or caller.attrs[attr] in (None, ""):
            raise OntologyError(
                "forbidden",
                f"This policy needs the caller attribute {attr!r}, which was not supplied.",
            )
        return caller.attrs[attr]
    return value
