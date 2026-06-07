# VIBE_LOG — Building the Mock IT Onboarding Automator with AI

This log documents how the project was built collaboratively with Claude
(Claude Code). It captures the working method, the decisions made at each
stage, and the issues that came up and how they were resolved. The brief asked
for a *directed collaborator*, not a one-shot code generator — so work was
broken into discrete, reviewable stages, each ending in a commit and a git tag.

---

## Stage 0 — Spec first, code later

The assignment explicitly required `SPEC.md` *before* any application code, so
that came first. The spec fixed the things the brief left open:

- **Webhook payload shape.** The brief never pins one down, so the spec
  documents an assumed shape — a nested `employee` object
  (`{event_id, event_type, employee{employee_id, name, email, role}}`) — as the
  common HRIS style, and records it as an explicit assumption.
- **What "failed but retryable" means at the HTTP layer.** Decision: a failed
  provisioning still returns **HTTP 200** with `status: failed`. The receipt is
  acknowledged so the HRIS does not re-deliver; recovery is the operator's job
  through the `retry_provision` MCP tool (which the brief mandates). Auto-retry
  on re-delivery was deliberately rejected in favour of explicit operator
  semantics.
- **Idempotency strategy.** Keyed on `event_id` via a UNIQUE constraint in
  `webhook_events`, with a second safety net of `UNIQUE(employee_id, app_id)` on
  `access_grants` so retries/re-hires can never double-grant.
- **Two processes, one core.** The webhook app and the MCP server are separate
  processes sharing one SQLite DB, with all business logic in
  `provisioning.py` so both entry points run identical code — including retry.

The database model, the response table, and the milestone tags
(`v1-webhook`, `v2-mcp`, `v3-final`) were all agreed in the spec before coding.

---

## Stage 1 — Webhook service + persistence + tests  (tag `v1-webhook`)

**Goal:** the DB layer, the provisioning core, the FastAPI webhook, and the
required tests — no MCP server yet.

There were leftover files from an earlier aborted attempt (`src/`, `tests/`,
`requirements.txt`, `.gitignore`). These were deleted and everything was
re-implemented from scratch against the spec, to avoid inheriting unseen
decisions.

### What was built

- **`src/db.py`** — schema for all six tables (`apps`, `role_app_grants`,
  `employees`, `access_grants`, `audit_log`, `webhook_events`), a connection
  helper (foreign keys on, `Row` factory), and **idempotent seed** data via
  `INSERT OR IGNORE` (4 apps; engineer/sales/it_admin role mappings). DB path
  defaults to `data/onboarding.db`, overridable with `ONBOARDING_DB_PATH`.
- **`src/provisioning.py`** — the shared core:
  `process_hire_event`, `retry_provision`, `get_employee_access`,
  `list_failed_events`. Duplicate detection is gated on the UNIQUE `event_id`:
  the insert is attempted and an `IntegrityError` routes to the duplicate path,
  which writes an audit row marked `idempotent: true` and changes nothing else.
  Unknown role marks the event `failed` (retryable). Every provisioning audit
  row's `details_json` carries **exactly** the four keys
  `{event_id, role, granted_apps, idempotent}`. On success it emits one
  structured JSON line to **stderr** with `event_id` and `granted_app_count`.
- **`src/webhook_app.py`** — thin FastAPI layer. Pydantic validates the shape
  (missing fields → 422). Non-`employee.hired` events → HTTP 400, stored as
  `ignored`. Failed provisioning → HTTP 200 with `status: failed`.
- **`tests/`** — four pytest tests plus isolated temp-DB fixtures.

### Issues encountered and fixes

- **Package imports under pytest.** `tests/` has no `__init__.py`, so pytest's
  default "prepend" import mode inserts `tests/` onto `sys.path` but *not* the
  repo root — which would break `from src import ...`. Fixed by adding
  `pytest.ini` with `pythonpath = .`.
- **Single-transaction semantics.** The `webhook_events` insert and the grant
  writes must be atomic. Solved by committing only at the end of the provision
  (or at the failure update), so the whole event is one SQLite transaction; an
  exception mid-flight rolls back on connection close.
- **Test-isolation via env var.** `get_db_path()` reads `ONBOARDING_DB_PATH`
  on *every* call rather than caching, so a `monkeypatch.setenv` in a fixture
  gives each test a clean temp database.

Result: `pytest` → 4 passed. Committed and tagged `v1-webhook`.

---

## Stage 2 — MCP server over stdio  (tag `v2-mcp`)

**Goal:** an MCP server using the official `mcp` SDK (FastMCP, stdio),
exposing exactly the three required tools as thin wrappers over the existing
core, with at least one MCP-layer test.

### What was built

- **`src/mcp_server.py`** — `FastMCP("it-onboarding-automator")` with three
  `@mcp.tool()` functions named **exactly** `get_employee_access`,
  `list_failed_events`, `retry_provision`, each delegating to
  `provisioning.py`. `main()` initialises the DB (stdout-silent) and runs the
  stdio transport. Runnable via `python -m src.mcp_server`.
- **`.mcp.json`** — registration snippet for Claude Desktop / Claude Code.
- **`tests/test_mcp.py`** — asserts the three exact tool names and drives
  `retry_provision` end-to-end through the FastMCP tool interface (failed event
  → add mapping → retry succeeds → access reflects the grant), plus a
  structured-error check for retrying a non-failed event.

### Issues encountered and fixes

- **The "no stdout" rule.** The brief forbids the MCP process writing anything
  to stdout except protocol traffic. Verified empirically by capturing
  `sys.stdout` around `db.init_db()` on startup and asserting zero bytes; all
  app logging already targets stderr.
- **`call_tool` return shape is not uniform.** Probing FastMCP 1.27 showed that
  a tool annotated `-> list[dict]` returns a `(content_blocks, structured)`
  tuple with the list wrapped as `{"result": [...]}`, while a tool annotated
  `-> dict` returns only a content-block sequence (no structured tuple). The
  first test run failed with *"not enough values to unpack"* on the dict-return
  tools. Fixed the test helper to normalise both shapes — use the structured
  element when a tuple is returned, otherwise parse the content block's JSON
  text.

Result: full `pytest` → 7 passed. Committed and tagged `v2-mcp`.

---

## Stage 3 — Docs and final self-review  (tag `v3-final`)

**Goal:** `README.md`, `VIBE_LOG.md`, `AI_TRANSCRIPT.md`, and a final pass over
the brief to confirm every requirement is met.

### What was built / changed

- Added a `run()` entry point and `__main__` block to `webhook_app.py` so the
  server starts cleanly with `python -m src.webhook_app`.
- **Validated the real running system**, not just the tests: started the
  server and exercised it with `curl` — valid hire (200/`provisioned`),
  duplicate (200/`duplicate`), and unsupported type (400/`ignored`) — and
  confirmed the structured provisioning line appears on **stderr**.
- Wrote `README.md` (setup, run webhook, run + register MCP server, tests,
  sample curls), this `VIBE_LOG.md`, and `AI_TRANSCRIPT.md`.

### Issues encountered and fixes

- **MCP stdio smoke test on Windows git-bash.** Launching the server with stdin
  redirected from a FIFO produced `AttributeError: 'NoneType' object has no
  attribute 'buffer'` inside the SDK's `stdio_server`. This is a shell/OS
  artifact — under that redirection Python's `sys.stdin` had no binary
  `.buffer` — not a code defect. Launching against `/dev/null` showed a clean
  import, stdio engagement, and zero stdout bytes; real MCP clients supply a
  proper binary stdin pipe, and the 7 tool-layer tests confirm behaviour.

### Final self-review against the brief

Every brief requirement was checked off (see the checklist at the end of this
log). No functional gaps were found in the review; the only changes in Stage 3
were the documentation deliverables and the convenience `python -m
src.webhook_app` runner.

Result: committed and tagged `v3-final`.

---

## How AI was used (working method)

- **Directed, staged collaboration.** Each stage was scoped, implemented,
  tested to green, then committed and tagged before moving on — never a single
  bulk dump of code.
- **Spec-driven.** Ambiguities (payload shape, failure semantics) were resolved
  in `SPEC.md` up front and treated as the contract for the code.
- **Verify, don't assume.** API specifics were probed rather than guessed —
  e.g. inspecting FastMCP's `call_tool` return shape before writing assertions,
  and capturing stdout to prove the no-stdout rule. The running system was
  exercised with real HTTP calls, not only the test client.
- **Idempotency and retry were validated behaviourally**, both in tests
  (duplicate event, invalid-role-then-retry) and by hand with `curl`.

---

## Requirements checklist (final)

| Requirement | Status |
|---|---|
| `SPEC.md` created before code | ✅ |
| `VIBE_LOG.md` | ✅ (this file) |
| `README.md` with setup/run/test | ✅ |
| `AI_TRANSCRIPT.md` | ✅ |
| ≥ 2 automated tests | ✅ (7) |
| Meaningful commits & tags | ✅ |
| Accept only `event_type = employee.hired` | ✅ |
| Endpoint `POST /webhooks/hris` | ✅ |
| Idempotency via `event_id` | ✅ |
| Store employees, grants, audit logs, webhook history | ✅ |
| Failed events retryable | ✅ |
| SQLite local DB | ✅ |
| MCP server over stdio | ✅ |
| Tables: apps, role_app_grants, employees, access_grants, audit_log, webhook_events | ✅ |
| Seed role mapping (engineer / sales / it_admin) | ✅ |
| MCP tools exactly: get_employee_access, list_failed_events, retry_provision | ✅ |
| Official MCP SDK | ✅ (`mcp` FastMCP) |
| No stdout from MCP except protocol | ✅ (verified) |
| Test: valid hire flow | ✅ |
| Test: duplicate event_id idempotency | ✅ |
| Test: invalid role handling | ✅ |
| Test: ≥ 1 MCP tool test | ✅ (3) |
| Tags `v1-webhook`, `v2-mcp`, `v3-final` | ✅ |
| Structured stderr log with event_id + granted app count | ✅ |
| `audit_log.details_json` has event_id, role, granted_apps, idempotent | ✅ |
| Retry tool named exactly `retry_provision` | ✅ |
