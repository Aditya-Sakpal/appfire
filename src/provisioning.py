"""Core provisioning logic shared by the webhook service and the (future)
MCP server.

Both entry points call into this module so that the HTTP path and the
operator retry path are byte-for-byte the same business logic.

Public functions:
    process_hire_event(payload)   -- handle an `employee.hired` event
    retry_provision(event_id)     -- re-run provisioning for a failed event
    get_employee_access(emp_id)   -- employee record + granted apps
    list_failed_events()          -- failed webhook events for operators
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone

from . import db


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _granted_apps_for_employee(conn: sqlite3.Connection, employee_id: str) -> list[str]:
    rows = conn.execute(
        """
        SELECT a.name
          FROM access_grants g
          JOIN apps a      ON a.id = g.app_id
          JOIN employees e ON e.id = g.employee_id
         WHERE e.employee_id = ?
         ORDER BY a.name
        """,
        (employee_id,),
    ).fetchall()
    return [r["name"] for r in rows]


def _emit_provision_log(event_id: str, granted_app_count: int, role: str, employee_id: str) -> None:
    """One structured JSON line to STDERR on successful provisioning."""
    line = json.dumps(
        {
            "msg": "provisioned",
            "event_id": event_id,
            "granted_app_count": granted_app_count,
            "role": role,
            "employee_id": employee_id,
        }
    )
    print(line, file=sys.stderr, flush=True)


def _provision(conn: sqlite3.Connection, event_id: str, employee: dict, action: str) -> dict:
    """Resolve role -> apps, upsert employee, insert grants, audit, mark event.

    Shared by both the first-time webhook path (action='provision') and the
    operator retry path (action='retry_provision'). Commits on success and on
    the unknown-role failure (so the failed event is durably retryable).
    """
    role = employee["role"]
    now = _now()

    app_rows = conn.execute(
        """
        SELECT a.id, a.name
          FROM role_app_grants r
          JOIN apps a ON a.id = r.app_id
         WHERE r.role = ?
         ORDER BY a.name
        """,
        (role,),
    ).fetchall()

    if not app_rows:
        error = f"unknown role '{role}'"
        conn.execute(
            "UPDATE webhook_events "
            "SET status = 'failed', error = ?, attempts = attempts + 1, processed_at = ? "
            "WHERE event_id = ?",
            (error, now, event_id),
        )
        conn.commit()
        return {"status": "failed", "event_id": event_id, "error": error, "retryable": True}

    # Upsert employee by external id.
    conn.execute(
        """
        INSERT INTO employees (employee_id, name, email, role, created_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(employee_id) DO UPDATE SET
            name  = excluded.name,
            email = excluded.email,
            role  = excluded.role
        """,
        (employee["employee_id"], employee["name"], employee["email"], role, now),
    )
    emp_pk = conn.execute(
        "SELECT id FROM employees WHERE employee_id = ?", (employee["employee_id"],)
    ).fetchone()["id"]

    # Insert grants; UNIQUE(employee_id, app_id) makes this idempotent.
    for app in app_rows:
        conn.execute(
            "INSERT OR IGNORE INTO access_grants "
            "(employee_id, app_id, source_event_id, granted_at) VALUES (?, ?, ?, ?)",
            (emp_pk, app["id"], event_id, now),
        )

    granted_apps = [a["name"] for a in app_rows]

    # Audit row -- details_json carries EXACTLY these four keys.
    details = {
        "event_id": event_id,
        "role": role,
        "granted_apps": granted_apps,
        "idempotent": False,
    }
    conn.execute(
        "INSERT INTO audit_log (action, employee_external_id, details_json, created_at) "
        "VALUES (?, ?, ?, ?)",
        (action, employee["employee_id"], json.dumps(details), now),
    )

    conn.execute(
        "UPDATE webhook_events "
        "SET status = 'processed', error = NULL, attempts = attempts + 1, processed_at = ? "
        "WHERE event_id = ?",
        (now, event_id),
    )
    conn.commit()

    _emit_provision_log(event_id, len(granted_apps), role, employee["employee_id"])
    return {"status": "provisioned", "event_id": event_id, "granted_apps": granted_apps}


def _handle_duplicate(conn: sqlite3.Connection, event_id: str, employee: dict) -> dict:
    """A previously seen event_id: change nothing, but audit the replay."""
    granted_apps = _granted_apps_for_employee(conn, employee["employee_id"])
    details = {
        "event_id": event_id,
        "role": employee["role"],
        "granted_apps": granted_apps,
        "idempotent": True,
    }
    conn.execute(
        "INSERT INTO audit_log (action, employee_external_id, details_json, created_at) "
        "VALUES (?, ?, ?, ?)",
        ("provision", employee["employee_id"], json.dumps(details), _now()),
    )
    conn.commit()
    return {"status": "duplicate", "event_id": event_id, "granted_apps": granted_apps}


def process_hire_event(payload: dict) -> dict:
    """Handle one `employee.hired` event end to end.

    Idempotency is gated on the UNIQUE `event_id` in `webhook_events`: a
    replay performs no new writes beyond an audit row marked
    ``idempotent: true`` and returns status ``duplicate``.
    """
    event_id = payload["event_id"]
    event_type = payload["event_type"]
    employee = payload["employee"]

    conn = db.connect()
    try:
        try:
            conn.execute(
                "INSERT INTO webhook_events "
                "(event_id, event_type, payload_json, status, attempts, received_at) "
                "VALUES (?, ?, ?, 'received', 0, ?)",
                (event_id, event_type, json.dumps(payload), _now()),
            )
        except sqlite3.IntegrityError:
            # UNIQUE(event_id) violated -> duplicate delivery.
            conn.rollback()
            return _handle_duplicate(conn, event_id, employee)

        return _provision(conn, event_id, employee, action="provision")
    finally:
        conn.close()


def retry_provision(event_id: str) -> dict:
    """Re-run provisioning, but only for events currently in `failed` state.

    Retrying an unknown, processed, or ignored event returns a structured
    error rather than raising.
    """
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT status, payload_json FROM webhook_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if row is None:
            return {"status": "error", "error": f"unknown event_id '{event_id}'"}
        if row["status"] != "failed":
            return {
                "status": "error",
                "error": f"event '{event_id}' is not retryable (status: {row['status']})",
            }
        payload = json.loads(row["payload_json"])
        return _provision(conn, event_id, payload["employee"], action="retry_provision")
    finally:
        conn.close()


def get_employee_access(employee_id: str) -> dict | None:
    """Return the employee record plus their granted apps, or None."""
    conn = db.connect()
    try:
        emp = conn.execute(
            "SELECT employee_id, name, email, role, created_at "
            "FROM employees WHERE employee_id = ?",
            (employee_id,),
        ).fetchone()
        if emp is None:
            return None
        return {
            "employee_id": emp["employee_id"],
            "name": emp["name"],
            "email": emp["email"],
            "role": emp["role"],
            "created_at": emp["created_at"],
            "granted_apps": _granted_apps_for_employee(conn, employee_id),
        }
    finally:
        conn.close()


def list_failed_events() -> list[dict]:
    """Return failed webhook events for operator inspection."""
    conn = db.connect()
    try:
        rows = conn.execute(
            "SELECT event_id, event_type, error, attempts, payload_json, received_at "
            "FROM webhook_events WHERE status = 'failed' ORDER BY received_at"
        ).fetchall()
        return [
            {
                "event_id": r["event_id"],
                "event_type": r["event_type"],
                "error": r["error"],
                "attempts": r["attempts"],
                "payload": json.loads(r["payload_json"]),
                "received_at": r["received_at"],
            }
            for r in rows
        ]
    finally:
        conn.close()
