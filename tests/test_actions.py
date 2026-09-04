"""Tests de actions: propose_from_finding + CRUD de ProposedAction."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")
_TEST_DB = Path("/tmp/hwc_iac_test_actions.db")
if _TEST_DB.exists():
    _TEST_DB.unlink()
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TEST_DB}")

import pytest

from app import actions
from app.database import Base, SessionLocal, engine
from app.models import ProposedAction


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


def test_propose_idle_severe_creates_stop_ecs():
    with SessionLocal() as db:
        a = actions.propose_from_finding(db, "idle", {"id": "ecs-1", "name": "web", "cpu_avg": 5.0}, "web ociosa", user_id=1)
        assert a is not None
        assert a.kind == "stop_ecs"
        assert a.target_type == "ecs"
        assert a.target_id == "ecs-1"
        assert a.status == "pending"


def test_propose_idle_moderate_skipped():
    """idle con cpu 10-20% no se auto-propone (solo severo < 10%)."""
    with SessionLocal() as db:
        a = actions.propose_from_finding(db, "idle", {"id": "ecs-1", "cpu_avg": 15.0}, "x", user_id=1)
        assert a is None


def test_propose_evs_unused_creates_delete():
    with SessionLocal() as db:
        a = actions.propose_from_finding(db, "evs_unused", {"id": "vol-1", "name": "disk"}, "vol sin uso", user_id=1)
        assert a.kind == "delete_evs"
        assert a.target_type == "evs"


def test_propose_elb_no_backends_creates_delete():
    with SessionLocal() as db:
        a = actions.propose_from_finding(db, "elb_no_backends", {"id": "lb-1", "name": "elb"}, "elb sin backends", user_id=1)
        assert a.kind == "delete_elb"


def test_propose_unmapped_kind_returns_none():
    with SessionLocal() as db:
        assert actions.propose_from_finding(db, "cpu_spike", {"id": "x"}, "x", 1) is None
        assert actions.propose_from_finding(db, "sg_open", {"id": "x"}, "x", 1) is None
        assert actions.propose_from_finding(db, "stopped_billable", {"id": "x"}, "x", 1) is None


def test_propose_no_id_returns_none():
    with SessionLocal() as db:
        assert actions.propose_from_finding(db, "idle", {"cpu_avg": 5.0}, "x", 1) is None


def test_propose_dedup_pending():
    with SessionLocal() as db:
        a1 = actions.propose_from_finding(db, "idle", {"id": "ecs-1", "cpu_avg": 5.0}, "x", 1)
        assert a1 is not None
        a2 = actions.propose_from_finding(db, "idle", {"id": "ecs-1", "cpu_avg": 5.0}, "x", 1)
        assert a2 is None  # ya hay pending


def test_propose_after_reject_allows_new():
    with SessionLocal() as db:
        actions.propose_from_finding(db, "evs_unused", {"id": "vol-1"}, "x", 1)
        actions.reject(db, 1, 1)
        # nuevo finding → nueva acción pending
        a = actions.propose_from_finding(db, "evs_unused", {"id": "vol-1"}, "x", 1)
        assert a is not None
        assert a.status == "pending"


def test_list_pending():
    with SessionLocal() as db:
        actions.propose_from_finding(db, "idle", {"id": "e1", "cpu_avg": 5.0}, "x", 1)
        actions.propose_from_finding(db, "evs_unused", {"id": "v1"}, "x", 1)
        pending = actions.list_pending(db, 1)
        assert len(pending) == 2


def test_approve_changes_status():
    with SessionLocal() as db:
        actions.propose_from_finding(db, "idle", {"id": "e1", "cpu_avg": 5.0}, "x", 1)
        a = actions.approve(db, 1, 1)
        assert a.status == "approved"


def test_approve_already_approved_returns_none():
    with SessionLocal() as db:
        actions.propose_from_finding(db, "idle", {"id": "e1", "cpu_avg": 5.0}, "x", 1)
        actions.approve(db, 1, 1)
        assert actions.approve(db, 1, 1) is None  # ya approved


def test_get_isolates_by_user():
    with SessionLocal() as db:
        actions.propose_from_finding(db, "idle", {"id": "e1", "cpu_avg": 5.0}, "x", 1)
        assert actions.get(db, 1, 1) is not None
        assert actions.get(db, 1, 2) is None  # otro user


def test_reject():
    with SessionLocal() as db:
        actions.propose_from_finding(db, "evs_unused", {"id": "v1"}, "x", 1)
        a = actions.reject(db, 1, 1)
        assert a.status == "rejected"
        assert a.resolved_at is not None
