"""The MCP wrapper exposes the service's tools and enforces the same policy."""

import asyncio
import json

import pytest

pytest.importorskip("mcp")

from agent_ontology import demo_data  # noqa: E402
from agent_ontology.mcp_server import build_server  # noqa: E402


def _payload(result):
    """mcp 1.x and 2.x return tool results in different shapes; find the JSON text."""
    def walk(node):
        if isinstance(node, dict) and ("rows" in node or "error" in node):
            return node
        if hasattr(node, "structured_content") and isinstance(node.structured_content, dict):
            found = walk(node.structured_content) or walk(node.structured_content.get("result"))
            if found:
                return found
        if hasattr(node, "text"):
            return json.loads(node.text)
        if hasattr(node, "content"):
            return walk(node.content)
        if isinstance(node, (list, tuple)):
            for item in node:
                found = walk(item)
                if found:
                    return found
        return None
    return walk(result)


def test_tools_are_listed_and_policy_applies(db, ontology_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("AO_ROLE", "support_agent")
    monkeypatch.setenv("AO_AGENT_ID", "helpdesk-bot")
    monkeypatch.setenv("AO_REGION", "EU")
    server = build_server(ontology_dir, db, tmp_path / "ops.db", demo_data.connectors(db))

    names = {tool.name for tool in asyncio.run(server.list_tools())}
    assert names == {"search_ontology", "describe_object", "query", "explain", "list_actions",
                     "submit_action", "report_problem"}
    assert "approve_action" not in names  # approvals belong to a person

    request = {"object": "Order", "measures": ["order_count"], "group_by": ["region"]}
    out = _payload(asyncio.run(server.call_tool("query", {"request": request})))
    assert [row["region"] for row in out["rows"]] == ["EU"]
