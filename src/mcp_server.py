"""MCP server (stdio) exposing operational tools over the same provisioning
core used by the webhook service.

Run with:  python -m src.mcp_server

Transport is stdio: the MCP protocol owns STDOUT. Application logging and
diagnostics go to STDERR only (the provisioning success log in
:mod:`src.provisioning` already follows this rule), so nothing here may
``print`` to stdout.
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from . import db, provisioning

mcp = FastMCP("it-onboarding-automator")


@mcp.tool()
def get_employee_access(employee_id: str) -> dict:
    """Return an employee's record and the apps they have been granted.

    Args:
        employee_id: External HRIS employee id (e.g. ``emp_001``).
    """
    result = provisioning.get_employee_access(employee_id)
    if result is None:
        return {"found": False, "employee_id": employee_id}
    return {"found": True, **result}


@mcp.tool()
def list_failed_events() -> list[dict]:
    """List webhook events whose provisioning failed and can be retried."""
    return provisioning.list_failed_events()


@mcp.tool()
def retry_provision(event_id: str) -> dict:
    """Re-run provisioning for a single failed event.

    Only events currently in the ``failed`` state are retried; anything else
    returns a structured error rather than raising.

    Args:
        event_id: The ``event_id`` of the failed webhook event.
    """
    return provisioning.retry_provision(event_id)


def main() -> None:
    # Ensure the schema/seed exist. init_db writes nothing to stdout.
    db.init_db().close()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
