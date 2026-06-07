"""Stage 1 tests: webhook provisioning flow, idempotency, retry, ignored events."""

import json


def _hire_payload(event_id="evt_001", employee_id="emp_001", role="engineer"):
    return {
        "event_id": event_id,
        "event_type": "employee.hired",
        "employee": {
            "employee_id": employee_id,
            "name": "Ada Lovelace",
            "email": "ada@example.com",
            "role": role,
        },
    }


def _audit_rows(db_path):
    from src import db

    conn = db.connect()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM audit_log ORDER BY id"
        ).fetchall()]
    finally:
        conn.close()


def test_valid_hire_flow(client, db_path, capsys):
    resp = client.post("/webhooks/hris", json=_hire_payload())

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "provisioned"
    assert sorted(body["granted_apps"]) == ["google_workspace", "jira", "slack"]

    # audit_log details_json must contain EXACTLY the four required keys.
    rows = _audit_rows(db_path)
    assert len(rows) == 1
    details = json.loads(rows[0]["details_json"])
    assert set(details.keys()) == {"event_id", "role", "granted_apps", "idempotent"}
    assert details["idempotent"] is False
    assert details["role"] == "engineer"
    assert len(details["granted_apps"]) == 3

    # Structured provisioning log line on stderr with event_id + granted_app_count.
    err = capsys.readouterr().err
    assert "evt_001" in err
    assert "granted_app_count" in err
    logged = [json.loads(line) for line in err.splitlines() if "granted_app_count" in line]
    assert logged and logged[-1]["event_id"] == "evt_001"
    assert logged[-1]["granted_app_count"] == 3


def test_duplicate_event_id_idempotent(client, db_path):
    first = client.post("/webhooks/hris", json=_hire_payload())
    assert first.json()["status"] == "provisioned"

    from src import db

    conn = db.connect()
    grants_before = conn.execute("SELECT COUNT(*) AS c FROM access_grants").fetchone()["c"]
    conn.close()

    second = client.post("/webhooks/hris", json=_hire_payload())
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate"

    conn = db.connect()
    grants_after = conn.execute("SELECT COUNT(*) AS c FROM access_grants").fetchone()["c"]
    events = conn.execute("SELECT COUNT(*) AS c FROM webhook_events").fetchone()["c"]
    conn.close()

    assert grants_after == grants_before  # no new grants
    assert events == 1  # idempotency keyed on event_id

    # Last audit row records the replay as idempotent.
    rows = _audit_rows(db_path)
    last = json.loads(rows[-1]["details_json"])
    assert last["idempotent"] is True
    assert set(last.keys()) == {"event_id", "role", "granted_apps", "idempotent"}


def test_invalid_role_then_retry(client, db_path):
    payload = _hire_payload(event_id="evt_x", employee_id="emp_x", role="designer")
    resp = client.post("/webhooks/hris", json=payload)

    # Unknown role: 200 with status failed, retryable.
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "failed"
    assert body["retryable"] is True
    assert "designer" in body["error"]

    from src import provisioning, db

    failed = provisioning.list_failed_events()
    assert any(e["event_id"] == "evt_x" for e in failed)

    # Operator adds the missing role mapping, then retries.
    conn = db.connect()
    slack_id = conn.execute("SELECT id FROM apps WHERE name='slack'").fetchone()["id"]
    conn.execute(
        "INSERT OR IGNORE INTO role_app_grants (role, app_id) VALUES (?, ?)",
        ("designer", slack_id),
    )
    conn.commit()
    conn.close()

    result = provisioning.retry_provision("evt_x")
    assert result["status"] == "provisioned"
    assert result["granted_apps"] == ["slack"]

    access = provisioning.get_employee_access("emp_x")
    assert access is not None
    assert access["granted_apps"] == ["slack"]
    assert provisioning.list_failed_events() == []  # no longer failed


def test_unsupported_event_type(client, db_path):
    payload = {
        "event_id": "evt_term",
        "event_type": "employee.terminated",
        "employee": {
            "employee_id": "emp_t",
            "name": "Grace Hopper",
            "email": "grace@example.com",
            "role": "engineer",
        },
    }
    resp = client.post("/webhooks/hris", json=payload)

    assert resp.status_code == 400
    assert resp.json()["status"] == "ignored"

    from src import db

    conn = db.connect()
    row = conn.execute(
        "SELECT status FROM webhook_events WHERE event_id = 'evt_term'"
    ).fetchone()
    grants = conn.execute("SELECT COUNT(*) AS c FROM access_grants").fetchone()["c"]
    conn.close()

    assert row is not None and row["status"] == "ignored"
    assert grants == 0  # nothing provisioned
