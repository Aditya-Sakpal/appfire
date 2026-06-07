"""FastAPI webhook service for HRIS `employee.hired` events.

The HTTP layer is intentionally thin: it validates the payload shape and
delegates all business logic to :mod:`src.provisioning`.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import db, provisioning


class Employee(BaseModel):
    employee_id: str
    name: str
    email: str
    role: str


class WebhookPayload(BaseModel):
    event_id: str
    event_type: str
    # Optional so non-hire events can still be recorded as 'ignored';
    # required-ness for hires is enforced in the handler.
    employee: Employee | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db().close()
    yield


app = FastAPI(title="IT Onboarding Automator — Webhook", lifespan=lifespan)


def _record_ignored_event(payload: WebhookPayload) -> None:
    """Persist an unsupported event so history is complete. Idempotent."""
    conn = db.connect()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO webhook_events "
            "(event_id, event_type, payload_json, status, attempts, received_at) "
            "VALUES (?, ?, ?, 'ignored', 0, ?)",
            (
                payload.event_id,
                payload.event_type,
                payload.model_dump_json(),
                provisioning._now(),
            ),
        )
        conn.commit()
    finally:
        conn.close()


@app.post("/webhooks/hris")
def hris_webhook(payload: WebhookPayload):
    # Only employee.hired is provisioned; everything else is acknowledged
    # as ignored and stored for the record, with HTTP 400.
    if payload.event_type != "employee.hired":
        _record_ignored_event(payload)
        return JSONResponse(
            status_code=400,
            content={
                "status": "ignored",
                "event_id": payload.event_id,
                "reason": f"unsupported event_type '{payload.event_type}'",
            },
        )

    if payload.employee is None:
        # employee.hired with no employee object is malformed.
        return JSONResponse(
            status_code=422,
            content={"detail": "employee object is required for employee.hired"},
        )

    result = provisioning.process_hire_event(payload.model_dump())
    # Failed provisioning still returns 200: receipt acknowledged, the HRIS
    # must not re-deliver; recovery is the operator's via retry_provision.
    return JSONResponse(status_code=200, content=result)


def run() -> None:
    """Entry point for `python -m src.webhook_app`."""
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    run()
