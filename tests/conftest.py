"""Test fixtures. The tests run against a real MySQL server configured in .env.

WARNING: the `db` fixture rebuilds the farm_market database from sql/farm_market.sql
before every test that uses it. Do not point the tests at data you want to keep.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import setup_db  # noqa: E402
from farm_market.services import common  # noqa: E402


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["setup_db.py"])
    assert setup_db.main() == 0, "could not rebuild the test database"
    yield


@pytest.fixture
def users(db):
    """Demonstration users from the seed data."""
    return {name: common.get_user(uid) for name, uid in
            {"admin": 1, "khalid": 2, "mariam": 3, "omar": 4, "fatima": 5, "saeed": 6, "layla": 7}.items()}


@pytest.fixture
def innodb(db):
    """Skip on servers that do not provide InnoDB row locks and full transactional rollback."""
    from farm_market import db as dbm
    try:
        dbm.query("SELECT dolt_version() AS v")
    except Exception:
        return
    pytest.skip("needs MySQL/InnoDB row locking and rollback semantics")
