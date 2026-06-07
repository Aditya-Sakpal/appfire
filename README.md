# Mock IT Onboarding Automator

A local automation system that provisions application access for newly hired
employees. An HRIS posts a webhook when someone is hired; the system maps the
employee's role to a set of apps, records the grants and a full audit trail in
SQLite, and exposes an MCP server with operational tools for inspecting access
and retrying failed events.

- **Webhook service** — FastAPI, `POST /webhooks/hris`
- **Provisioning core** — shared business logic (one code path for HTTP and MCP)
- **Persistence** — SQLite via the stdlib `sqlite3` module
- **MCP server** — official `mcp` Python SDK (FastMCP), stdio transport

See [SPEC.md](SPEC.md) for the full design, database model, and assumptions.

---

## Architecture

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

The webhook app and the MCP server are separate processes that share the same
SQLite database. All business logic lives in `provisioning.py`, so the HTTP
path and the operator retry path are identical code.

---

## Requirements

- Python 3.11+
- The dependencies in [requirements.txt](requirements.txt)

---

## Setup

```bash
# from the repository root
python -m venv .venv
# Windows (PowerShell):
.venv\Scripts\Activate.ps1
# macOS / Linux:
source .venv/bin/activate

pip install -r requirements.txt
```

The database is created automatically on first use at `data/onboarding.db`
(seeded with the apps and role mappings). Override the location with the
`ONBOARDING_DB_PATH` environment variable — the test suite uses this for
isolation. To initialise the DB explicitly:

```bash
python -m src.db
```

---

## Running the webhook service

```bash
python -m src.webhook_app
# serves on http://127.0.0.1:8000
```

Interactive API docs are available at `http://127.0.0.1:8000/docs`.

### Sample requests

The `curl` examples below are written for **bash** (macOS, Linux, Git Bash) —
single-quoted JSON with `\` line continuation. On **Windows PowerShell**, that
quoting does not carry over; use `Invoke-RestMethod` instead, e.g. the valid
hire:

```powershell
$body = @{
  event_id   = "evt_001"
  event_type = "employee.hired"
  employee   = @{
    employee_id = "emp_001"
    name        = "Ada Lovelace"
    email       = "ada@example.com"
    role        = "engineer"
  }
} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/webhooks/hris `
  -ContentType "application/json" -Body $body
# -> status provisioned, granted_apps {google_workspace, jira, slack}
```

Valid hire (engineer → slack, google_workspace, jira):

```bash
curl -X POST http://127.0.0.1:8000/webhooks/hris \
  -H "Content-Type: application/json" \
  -d '{
    "event_id": "evt_001",
    "event_type": "employee.hired",
    "employee": {
      "employee_id": "emp_001",
      "name": "Ada Lovelace",
      "email": "ada@example.com",
      "role": "engineer"
    }
  }'
# -> 200 {"status":"provisioned","event_id":"evt_001","granted_apps":["google_workspace","jira","slack"]}
```

Re-posting the **same `event_id`** is idempotent — no new grants, audited as a replay:

```bash
# (repeat the call above) -> 200 {"status":"duplicate", ...}
```

An unsupported event type is acknowledged but not provisioned:

```bash
curl -X POST http://127.0.0.1:8000/webhooks/hris \
  -H "Content-Type: application/json" \
  -d '{"event_id":"evt_002","event_type":"employee.terminated","employee":{"employee_id":"emp_001","name":"Ada","email":"a@b.c","role":"engineer"}}'
# -> 400 {"status":"ignored", ...}
```

An **unknown role** is stored as a failed event (HTTP 200, so the HRIS does not
re-deliver) and is then retryable by an operator via the MCP `retry_provision`
tool:

```bash
curl -X POST http://127.0.0.1:8000/webhooks/hris \
  -H "Content-Type: application/json" \
  -d '{"event_id":"evt_003","event_type":"employee.hired","employee":{"employee_id":"emp_003","name":"Pat","email":"pat@example.com","role":"designer"}}'
# -> 200 {"status":"failed","error":"unknown role 'designer'","retryable":true, ...}
```

On every successful provisioning the service emits one structured JSON log line
to **stderr**, e.g.:

```json
{"msg": "provisioned", "event_id": "evt_001", "granted_app_count": 3, "role": "engineer", "employee_id": "emp_001"}
```

### Response summary

| Case | HTTP | Body `status` |
|---|---|---|
| Valid hire, first time | 200 | `provisioned` |
| Duplicate `event_id` | 200 | `duplicate` |
| Unknown role | 200 | `failed` (retryable) |
| `event_type` != `employee.hired` | 400 | `ignored` |
| Malformed payload (missing fields) | 422 | — (rejected by validation) |

---

## Running the MCP server

The MCP server speaks the Model Context Protocol over **stdio**. It is launched
by an MCP client (Claude Desktop / Claude Code), not run by hand, but you can
start it directly to confirm it loads:

```bash
python -m src.mcp_server
```

It writes nothing to **stdout** except MCP protocol traffic; all diagnostics go
to stderr.

### Tools

| Tool | Args | Returns |
|---|---|---|
| `get_employee_access` | `employee_id` | employee record + granted apps |
| `list_failed_events` | — | failed webhook events (id, error, attempts, payload) |
| `retry_provision` | `event_id` | re-runs provisioning for a failed event |

`retry_provision` only acts on events in the `failed` state; retrying anything
else returns a structured error rather than raising.

### Register in Claude Desktop / Claude Code

A ready-to-use config is in [.mcp.json](.mcp.json):

```json
{
  "mcpServers": {
    "it-onboarding-automator": {
      "command": "python",
      "args": ["-m", "src.mcp_server"],
      "env": {
        "ONBOARDING_DB_PATH": "data/onboarding.db"
      }
    }
  }
}
```

- **Claude Code** — place `.mcp.json` at the project root (already present); Claude
  Code discovers project-scoped MCP servers automatically. Run Claude Code from
  the repository root so the relative paths resolve.
- **Claude Desktop** — copy the `it-onboarding-automator` block into
  `claude_desktop_config.json` (Settings → Developer → Edit Config). Use an
  **absolute** path to the Python interpreter (ideally the venv's, e.g.
  `/path/to/repo/.venv/bin/python` or `...\.venv\Scripts\python.exe`) and an
  absolute `ONBOARDING_DB_PATH`, since Claude Desktop does not launch from the
  project directory. Restart Claude Desktop after editing.

Once registered, ask the assistant to e.g. *"list failed onboarding events"* or
*"retry provisioning for evt_003"*.

---

## Running the tests

```bash
pytest
```

The suite (7 tests) covers, each against an isolated temp database:

- **`tests/test_webhook.py`**
  - valid hire flow — 200/`provisioned`, 3 grants, `audit_log.details_json`
    carries exactly `{event_id, role, granted_apps, idempotent}`, and the
    structured stderr log line is asserted
  - duplicate `event_id` idempotency — `duplicate`, grant count unchanged,
    audit row marked `idempotent: true`
  - invalid role → `failed` + listed by `list_failed_events`, then
    `retry_provision` succeeds after the role mapping is added
  - unsupported `event_type` → 400/`ignored`, nothing provisioned
- **`tests/test_mcp.py`**
  - the MCP server exposes exactly the three named tools
  - `retry_provision` end-to-end through the MCP tool interface
  - retrying a non-failed event returns a structured error

---

## Project layout

```
SPEC.md              design, DB model, contract, assumptions (written first)
README.md            this file
VIBE_LOG.md          how the project was built with AI, stage by stage
AI_TRANSCRIPT.md     exported AI collaboration transcript
.mcp.json            MCP server registration snippet
requirements.txt     dependencies
pytest.ini           pytest config (pythonpath, testpaths)
src/
  db.py              SQLite schema, connection helper, idempotent seed
  provisioning.py    core logic shared by webhook and MCP
  webhook_app.py     FastAPI webhook service
  mcp_server.py      MCP server (stdio) with the three tools
tests/
  conftest.py        isolated temp-DB fixtures
  test_webhook.py    webhook + provisioning tests
  test_mcp.py        MCP-layer tests
```

---

## Design notes

- **200 for failed provisioning** — the receipt is acknowledged so the HRIS
  does not re-deliver; recovery is the operator's job via `retry_provision`.
- **Idempotency** is keyed on `event_id` (UNIQUE in `webhook_events`); a replay
  never duplicates grants and is itself audited with `idempotent: true`.
  `UNIQUE(employee_id, app_id)` on `access_grants` additionally prevents
  double-granting on re-hire or retry.
- **Roles** are case-sensitive exact matches: `engineer`, `sales`, `it_admin`.
- **Provisioning is simulated** — a grant row plus an audit entry; no real
  third-party API calls.

## Git milestones

| Tag | Contents |
|---|---|
| `v1-webhook` | DB layer + webhook endpoint + core tests |
| `v2-mcp` | MCP server with the three tools + MCP tests |
| `v3-final` | README, VIBE_LOG, AI_TRANSCRIPT, final self-review |
