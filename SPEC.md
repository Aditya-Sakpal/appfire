# SPEC — Mock IT Onboarding Automator

## 1. Overview

A local automation system that provisions application access for newly hired employees:

1. An HRIS sends a webhook (`POST /webhooks/hris`) when an employee is hired.
2. The system maps the employee's role to a set of applications and records access grants.
3. All state (employees, grants, audit log, webhook event history) lives in SQLite.
4. An MCP server (stdio) exposes operational tools for inspection and retrying failed events.

## 2. Tech Stack

| Concern | Choice | Rationale |
|---|---|---|
| Language | Python 3.11 | Installed locally; first-class MCP SDK |
| Webhook server | FastAPI + Uvicorn | Minimal, typed, easy to test via TestClient |
| Database | SQLite via stdlib `sqlite3` | Assignment requirement; zero extra deps |
| MCP server | Official `mcp` Python SDK (FastMCP, stdio transport) | Assignment requires an official SDK |
| Tests | pytest | De-facto standard |

## 3. Architecture

```
HRIS ──POST /webhooks/hris──▶ FastAPI app (src/webhook_app.py)
                                   │
                                   ▼
                       provisioning core (src/provisioning.py)
                                   │
                                   ▼
                        SQLite (data/onboarding.db, src/db.py)
                                   ▲
                                   │
            MCP server, stdio (src/mcp_server.py)
            tools: get_employee_access, list_failed_events, retry_provision
```

The webhook app and the MCP server are two separate processes sharing the same
SQLite database. All business logic lives in `provisioning.py` so both entry
points (HTTP and MCP) reuse identical code paths — including retry.

## 4. Webhook Contract

`POST /webhooks/hris`

Expected payload (assumed shape, documented since the brief does not fix one):

```json
{
  "event_id": "evt_001",
  "event_type": "employee.hired",
  "employee": {
    "employee_id": "emp_001",
    "name": "Ada Lovelace",
    "email": "ada@example.com",
    "role": "engineer"
  }
}
```

Responses:

| Case | HTTP | Body `status` | Side effects |
|---|---|---|---|
| Valid hire, first time | 200 | `provisioned` | employee upserted, grants inserted, audit row, event `processed` |
| Duplicate `event_id` | 200 | `duplicate` | no new grants; audit row with `idempotent: true` |
| Unknown role | 200 | `failed` | event stored `failed` with error; retryable via MCP |
| `event_type` != `employee.hired` | 400 | `ignored` | event stored `ignored` |
| Malformed payload (missing fields) | 422 | — | rejected by validation, not stored (no trustworthy `event_id`) |

Design decisions:

- **200 for failed provisioning**: receipt is acknowledged so the HRIS does not
  re-deliver; recovery is owned by the operator through `retry_provision` (the
  assignment provides exactly that tool).
- **Idempotency** is keyed on `event_id` (UNIQUE in `webhook_events`). A replay
  never duplicates grants and is itself audited with `idempotent: true`.
- **Grant idempotency** is additionally enforced by `UNIQUE(employee_id, app_id)`
  on `access_grants`, so re-hiring or retries cannot double-grant.

## 5. Database Model (SQLite)

```sql
apps(id INTEGER PK, name TEXT UNIQUE NOT NULL)

role_app_grants(id INTEGER PK,
                role TEXT NOT NULL,
                app_id INTEGER NOT NULL REFERENCES apps(id),
                UNIQUE(role, app_id))

employees(id INTEGER PK,
          employee_id TEXT UNIQUE NOT NULL,   -- external HRIS id
          name TEXT NOT NULL,
          email TEXT NOT NULL,
          role TEXT NOT NULL,
          created_at TEXT NOT NULL)

access_grants(id INTEGER PK,
              employee_id INTEGER NOT NULL REFERENCES employees(id),
              app_id INTEGER NOT NULL REFERENCES apps(id),
              source_event_id TEXT NOT NULL,
              granted_at TEXT NOT NULL,
              UNIQUE(employee_id, app_id))

audit_log(id INTEGER PK,
          action TEXT NOT NULL,               -- 'provision' | 'retry_provision'
          employee_external_id TEXT,
          details_json TEXT NOT NULL,         -- {event_id, role, granted_apps, idempotent}
          created_at TEXT NOT NULL)

webhook_events(id INTEGER PK,
               event_id TEXT UNIQUE NOT NULL,
               event_type TEXT NOT NULL,
               payload_json TEXT NOT NULL,
               status TEXT NOT NULL,           -- 'processed' | 'failed' | 'ignored'
               error TEXT,
               attempts INTEGER NOT NULL DEFAULT 0,
               received_at TEXT NOT NULL,
               processed_at TEXT)
```

Seed data (idempotent, applied at schema init):

- apps: `slack`, `google_workspace`, `jira`, `salesforce`
- role_app_grants:
  - `engineer` → slack, google_workspace, jira
  - `sales` → slack, google_workspace, salesforce
  - `it_admin` → slack, google_workspace, jira, salesforce

DB path defaults to `data/onboarding.db`, overridable with `ONBOARDING_DB_PATH`
(used by tests for isolation).

## 6. Provisioning Flow

1. Insert row into `webhook_events`; UNIQUE violation on `event_id` ⇒ duplicate
   path: write audit row (`idempotent: true`, grants looked up from DB), return.
2. Upsert employee by `employee_id`.
3. Resolve `role` → apps via `role_app_grants`. Unknown role ⇒ mark event
   `failed` with error `unknown role 'X'`, return failure.
4. Insert grants (`INSERT OR IGNORE` honoring UNIQUE constraint).
5. Write `audit_log` row, `details_json` = `{event_id, role, granted_apps, idempotent: false}`.
6. Mark event `processed`, increment `attempts`.
7. Emit one structured JSON log line **to stderr**:
   `{"msg": "provisioned", "event_id": ..., "granted_app_count": N, ...}`.

All DB writes for an event run inside a single SQLite transaction.

## 7. MCP Server

Transport: **stdio**, via the official `mcp` Python SDK (`FastMCP`).
Nothing is written to stdout except MCP protocol traffic; application logging
goes to stderr.

Tools (names are exact):

| Tool | Args | Returns |
|---|---|---|
| `get_employee_access` | `employee_id` (external id) | employee record + granted apps |
| `list_failed_events` | — | failed webhook events (id, error, attempts, payload) |
| `retry_provision` | `event_id` | re-runs provisioning for a failed event; same core code path as webhook |

`retry_provision` only operates on events with status `failed`; retrying a
processed/unknown event returns a structured error, not an exception.

## 8. Testing Plan (pytest)

1. `test_valid_hire_flow` — POST valid hire ⇒ 200/provisioned, 3 grants for
   engineer, audit `details_json` contains the 4 required keys, stderr log line
   contains `event_id` and `granted_app_count`.
2. `test_duplicate_event_id_idempotent` — same event twice ⇒ `duplicate`,
   grant count unchanged, audit row with `idempotent: true`.
3. `test_invalid_role_then_retry` — unknown role ⇒ `failed` + listed by
   `list_failed_events`; after adding the role mapping, `retry_provision`
   succeeds and grants exist.
4. `test_mcp_tools` — calls the three MCP tools through the FastMCP tool
   interface and asserts on their structured results.

Each test uses an isolated temp database via `ONBOARDING_DB_PATH`.

## 9. Assumptions (made explicit in lieu of blocking questions)

- Payload shape as in §4 (nested `employee` object) — most common HRIS style.
- Re-delivery of a *failed* `event_id` does not auto-retry; recovery is explicit
  via `retry_provision` (clear operator semantics).
- "Provisioning" is simulated: a grant row + audit entry, no real API calls.
- Single-process webhook server; SQLite WAL not required at this scale.
- Roles are case-sensitive exact matches (`engineer`, `sales`, `it_admin`).

## 10. Milestones / Git Tags

- `v1-webhook` — DB layer + webhook endpoint + core tests passing.
- `v2-mcp` — MCP server with the three tools + MCP test.
- `v3-final` — README, VIBE_LOG, AI_TRANSCRIPT, final self-review.
