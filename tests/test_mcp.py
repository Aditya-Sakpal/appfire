"""Stage 2 tests: the MCP server layer.

These exercise the tools through the FastMCP tool interface (the same path a
real MCP client/stdio session drives), so the wiring between MCP and the
provisioning core is covered, not just the core itself.

FastMCP's ``call_tool`` is async and returns a ``(content_blocks, structured)``
tuple; we assert on the structured result.
"""

import asyncio
import json


def _call(tool_name, arguments):
    """Drive a FastMCP tool and return its structured result.

    FastMCP's ``call_tool`` returns a ``(content_blocks, structured)`` tuple
    for tools with a structured output schema (e.g. ``list[dict]`` ->
    ``{"result": [...]}``), but only a content-block sequence for tools that
    return a bare ``dict``. Normalise both to a Python object.
    """
    from src.mcp_server import mcp

    result = asyncio.run(mcp.call_tool(tool_name, arguments))
    if isinstance(result, tuple):
        return result[1]
    return json.loads(result[0].text)


def test_mcp_exposes_exactly_three_named_tools(db_path):
    from src.mcp_server import mcp

    tools = asyncio.run(mcp.list_tools())
    names = sorted(t.name for t in tools)
    assert names == ["get_employee_access", "list_failed_events", "retry_provision"]


def test_mcp_retry_provision_end_to_end(db_path):
    from src import provisioning, db

    # Arrange: a hire with an unknown role lands as a failed event.
    payload = {
        "event_id": "evt_mcp",
        "event_type": "employee.hired",
        "employee": {
            "employee_id": "emp_mcp",
            "name": "Katherine Johnson",
            "email": "kat@example.com",
            "role": "designer",
        },
    }
    assert provisioning.process_hire_event(payload)["status"] == "failed"

    # The MCP list_failed_events tool surfaces it (returns are wrapped as {result: [...]}).
    failed = _call("list_failed_events", {})["result"]
    assert any(e["event_id"] == "evt_mcp" for e in failed)

    # Operator adds the missing role mapping.
    conn = db.connect()
    slack_id = conn.execute("SELECT id FROM apps WHERE name='slack'").fetchone()["id"]
    conn.execute(
        "INSERT OR IGNORE INTO role_app_grants (role, app_id) VALUES (?, ?)",
        ("designer", slack_id),
    )
    conn.commit()
    conn.close()

    # Retry through the MCP tool -> provisioned.
    retry_result = _call("retry_provision", {"event_id": "evt_mcp"})
    assert retry_result["status"] == "provisioned"
    assert retry_result["granted_apps"] == ["slack"]

    # No longer failed, per the MCP list tool.
    assert _call("list_failed_events", {})["result"] == []

    # And the MCP access tool reflects the grant.
    access = _call("get_employee_access", {"employee_id": "emp_mcp"})
    assert access["found"] is True
    assert access["granted_apps"] == ["slack"]


def test_mcp_retry_non_failed_event_returns_structured_error(db_path):
    # Retrying something that was never a failed event must not raise.
    result = _call("retry_provision", {"event_id": "does_not_exist"})
    assert result["status"] == "error"
    assert "does_not_exist" in result["error"]
