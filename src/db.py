"""SQLite schema, connection helper, and idempotent seed data.

The database location defaults to ``data/onboarding.db`` relative to the
repository root, and can be overridden via the ``ONBOARDING_DB_PATH``
environment variable. Tests use the override to get an isolated temp DB.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

# --- Seed configuration -----------------------------------------------------

APPS = ["slack", "google_workspace", "jira", "salesforce"]

ROLE_APP_GRANTS: dict[str, list[str]] = {
    "engineer": ["slack", "google_workspace", "jira"],
    "sales": ["slack", "google_workspace", "salesforce"],
    "it_admin": ["slack", "google_workspace", "jira", "salesforce"],
}

# --- Schema -----------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS apps (
    id   INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS role_app_grants (
    id     INTEGER PRIMARY KEY,
    role   TEXT NOT NULL,
    app_id INTEGER NOT NULL REFERENCES apps(id),
    UNIQUE(role, app_id)
);

CREATE TABLE IF NOT EXISTS employees (
    id          INTEGER PRIMARY KEY,
    employee_id TEXT UNIQUE NOT NULL,
    name        TEXT NOT NULL,
    email       TEXT NOT NULL,
    role        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS access_grants (
    id              INTEGER PRIMARY KEY,
    employee_id     INTEGER NOT NULL REFERENCES employees(id),
    app_id          INTEGER NOT NULL REFERENCES apps(id),
    source_event_id TEXT NOT NULL,
    granted_at      TEXT NOT NULL,
    UNIQUE(employee_id, app_id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id                   INTEGER PRIMARY KEY,
    action               TEXT NOT NULL,
    employee_external_id TEXT,
    details_json         TEXT NOT NULL,
    created_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS webhook_events (
    id           INTEGER PRIMARY KEY,
    event_id     TEXT UNIQUE NOT NULL,
    event_type   TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status       TEXT NOT NULL,
    error        TEXT,
    attempts     INTEGER NOT NULL DEFAULT 0,
    received_at  TEXT NOT NULL,
    processed_at TEXT
);
"""


def get_db_path() -> Path:
    """Resolve the active DB path (env override wins over the default)."""
    override = os.environ.get("ONBOARDING_DB_PATH")
    if override:
        return Path(override)
    # repo_root/data/onboarding.db  (this file lives in repo_root/src/)
    return Path(__file__).resolve().parent.parent / "data" / "onboarding.db"


def connect() -> sqlite3.Connection:
    """Open a connection with foreign keys on and row access by name."""
    path = get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def seed(conn: sqlite3.Connection) -> None:
    """Insert apps and role mappings. Idempotent via INSERT OR IGNORE."""
    conn.executemany(
        "INSERT OR IGNORE INTO apps (name) VALUES (?)",
        [(name,) for name in APPS],
    )
    app_ids = {row["name"]: row["id"] for row in conn.execute("SELECT id, name FROM apps")}
    rows = [
        (role, app_ids[app])
        for role, apps in ROLE_APP_GRANTS.items()
        for app in apps
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO role_app_grants (role, app_id) VALUES (?, ?)",
        rows,
    )


def init_db(conn: sqlite3.Connection | None = None) -> sqlite3.Connection:
    """Create the schema and apply seed data. Safe to call repeatedly.

    If ``conn`` is omitted a new connection is opened, initialised, and
    returned. The caller owns closing it.
    """
    own = conn is None
    if conn is None:
        conn = connect()
    conn.executescript(SCHEMA)
    seed(conn)
    conn.commit()
    return conn


if __name__ == "__main__":
    c = init_db()
    print(f"Initialised database at {get_db_path()}")
    c.close()
