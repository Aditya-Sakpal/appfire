"""Shared pytest fixtures: an isolated temp database per test."""

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    """Point ONBOARDING_DB_PATH at a fresh temp DB and initialise it."""
    p = tmp_path / "onboarding.db"
    monkeypatch.setenv("ONBOARDING_DB_PATH", str(p))
    from src import db

    db.init_db().close()
    return p


@pytest.fixture
def client(db_path):
    from src import webhook_app

    with TestClient(webhook_app.app) as c:
        yield c
