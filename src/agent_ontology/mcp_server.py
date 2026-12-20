"""Expose the service over MCP (stdio).

    pip install "agent-ontology[mcp]"
    AO_ROLE=support_agent AO_AGENT_ID=helpdesk-bot AO_REGION=EU \
        agent-ontology serve --ontology ontology --db demo/source.db

Identity: this sample reads the caller from environment variables, which suits a
local stdio server started for one agent. A shared HTTP deployment must derive
the caller from the authenticated token instead and never from a tool argument,
because an agent can put anything in a tool argument.

`approve_action` is deliberately not exposed here: approvals belong to a person,
through a review UI or the CLI, not to the agent that asked.
"""

from __future__ import annotations

import os
from pathlib import Path

from .models import Caller
from .service import OntologyService
from .store import Store


def caller_from_env() -> Caller:
    attrs = {key[len("AO_ATTR_"):].lower(): value
             for key, value in os.environ.items() if key.startswith("AO_ATTR_")}
    if os.environ.get("AO_REGION"):
        attrs["region"] = os.environ["AO_REGION"]
    return Caller(
        role=os.environ.get("AO_ROLE", ""),
        agent_id=os.environ.get("AO_AGENT_ID", "unnamed-agent"),
        user=os.environ.get("AO_USER"),
        user_role=os.environ.get("AO_USER_ROLE"),
        attrs=attrs,
    )


def build_server(ontology_dir: str | Path, db_path: str | Path, ops_path: str | Path,
                 connectors: dict | None = None):
    try:
        try:
            from mcp.server.mcpserver import MCPServer as FastMCP  # mcp 2.x
        except ImportError:
            from mcp.server.fastmcp import FastMCP  # mcp 1.x
    except ImportError as exc:  # pragma: no cover
        raise SystemExit('MCP support is optional. Install it with: pip install "agent-ontology[mcp]"') from exc

    service = OntologyService(ontology_dir, db_path, store=Store(ops_path), connectors=connectors)
    caller = caller_from_env()
    server = FastMCP("agent-ontology")

    @server.tool()
    def search_ontology(text: str) -> dict:
        """Find business objects, properties and metrics that match a phrase. Start here."""
        return service.search_ontology(caller, text)

    @server.tool()
    def describe_object(name: str) -> dict:
        """Return an object's properties, links, allowed values and metrics."""
        return service.describe_object(caller, name)

    @server.tool()
    def query(request: dict) -> dict:
        """Run a structured query: {object, select | measures + group_by, filters, order_by, limit}.
        Property paths may follow links, for example "customer.region". Returns rows and the SQL used."""
        return service.query(caller, request)

    @server.tool()
    def explain(request: dict) -> dict:
        """Compile a structured query to SQL without running it."""
        return service.explain(caller, request)

    @server.tool()
    def list_actions(object_name: str | None = None) -> dict:
        """List the actions you may submit, with their parameters and risk."""
        return service.list_actions(caller, object_name)

    @server.tool()
    def submit_action(action: str, params: dict, dry_run: bool = True,
                      idempotency_key: str | None = None) -> dict:
        """Submit an action. Defaults to a dry run; pass dry_run=false and an idempotency_key to execute.
        High-risk actions return pending_approval and wait for a person."""
        return service.submit_action(caller, action, params, dry_run=dry_run, idempotency_key=idempotency_key)

    @server.tool()
    def report_problem(question: str, request: dict | None = None, note: str | None = None) -> dict:
        """Report a wrong or unanswerable question so the ontology can be fixed."""
        return service.report_problem(caller, question, request, note)

    return server
