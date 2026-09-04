"""Tests de tf_drift: state list/show, plan -detailed-exitcode, detect_drift, reconcile."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

import pytest

from app import terraform_executor, tf_drift


def _tfresult(command, success, stdout="", stderr="", rc=0, wd="/tmp"):
    return terraform_executor.TFResult(command, success, stdout, stderr, rc, wd)


@pytest.mark.asyncio
async def test_state_list_empty(monkeypatch):
    async def fake_run(cmd, wd, extra_args=None):
        return _tfresult("state", False, stderr="no state", rc=1)
    monkeypatch.setattr(terraform_executor, "run_terraform", fake_run)
    assert await tf_drift.state_list(999) == []


@pytest.mark.asyncio
async def test_state_list_parses_addresses(monkeypatch):
    async def fake_run(cmd, wd, extra_args=None):
        return _tfresult("state", True, stdout="huaweicloud_compute_instance.web\nhuaweicloud_vpc.main\n")
    monkeypatch.setattr(terraform_executor, "run_terraform", fake_run)
    addrs = await tf_drift.state_list(1)
    assert addrs == ["huaweicloud_compute_instance.web", "huaweicloud_vpc.main"]


@pytest.mark.asyncio
async def test_state_show_json_parses(monkeypatch):
    async def fake_run(cmd, wd, extra_args=None):
        return _tfresult("state", True, stdout='{"values":{"name":"web","id":"i-1"}}')
    monkeypatch.setattr(terraform_executor, "run_terraform", fake_run)
    obj = await tf_drift.state_show_json(1, "huaweicloud_compute_instance.web")
    assert obj["values"]["id"] == "i-1"


@pytest.mark.asyncio
async def test_state_show_json_invalid(monkeypatch):
    async def fake_run(cmd, wd, extra_args=None):
        return _tfresult("state", True, stdout="not json")
    monkeypatch.setattr(terraform_executor, "run_terraform", fake_run)
    assert await tf_drift.state_show_json(1, "x") is None


@pytest.mark.asyncio
async def test_plan_drift_no_changes(monkeypatch):
    async def fake_run(cmd, wd, extra_args=None):
        return _tfresult("plan", True, stdout="Plan: 0 to add, 0 to change, 0 to destroy.", rc=0)
    monkeypatch.setattr(terraform_executor, "run_terraform", fake_run)
    res = await tf_drift.plan_drift(1)
    assert res["drift"] is False
    assert res["exit_code"] == 0
    assert res["changes"] == {"add": 0, "change": 0, "destroy": 0}


@pytest.mark.asyncio
async def test_plan_drift_detected_exit2(monkeypatch):
    async def fake_run(cmd, wd, extra_args=None):
        return _tfresult("plan", False, stdout="Plan: 1 to add, 0 to change, 0 to destroy.", rc=2)
    monkeypatch.setattr(terraform_executor, "run_terraform", fake_run)
    res = await tf_drift.plan_drift(1)
    assert res["drift"] is True
    assert res["error"] is False
    assert res["changes"]["add"] == 1


@pytest.mark.asyncio
async def test_plan_drift_error_exit1(monkeypatch):
    async def fake_run(cmd, wd, extra_args=None):
        return _tfresult("plan", False, stderr="bad config", rc=1)
    monkeypatch.setattr(terraform_executor, "run_terraform", fake_run)
    res = await tf_drift.plan_drift(1)
    assert res["drift"] is False
    assert res["error"] is True


def test_parse_plan_summary():
    s = "Terraform will perform the following actions:\n\nPlan: 2 to add, 1 to change, 3 to destroy."
    assert tf_drift._parse_plan_summary(s) == {"add": 2, "change": 1, "destroy": 3}
    assert tf_drift._parse_plan_summary("no plan here") == {"add": 0, "change": 0, "destroy": 0}


def test_addr_type():
    assert tf_drift._addr_type("huaweicloud_compute_instance.web") == "huaweicloud_compute_instance"
    assert tf_drift._addr_type("bare") == "bare"


@pytest.mark.asyncio
async def test_detect_drift_empty_state(monkeypatch):
    async def fake_run(cmd, wd, extra_args=None):
        return _tfresult("state", False, rc=1)
    monkeypatch.setattr(terraform_executor, "run_terraform", fake_run)
    res = await tf_drift.detect_drift(1)
    assert res["summary"]["empty_state"] is True
    assert res["resources"] == []


@pytest.mark.asyncio
async def test_detect_drift_in_sync(monkeypatch):
    """State con 1 ECS, live con el mismo ECS → in_sync."""
    state_json = '{"values":{"root_module":{"resources":[{"values":{"id":"i-1","name":"web","flavor":"s6.large.2","status":"ACTIVE","image":"img"}}]}}}'

    async def fake_run(cmd, wd, extra_args=None):
        if cmd == "state" and extra_args and extra_args[0] == "list":
            return _tfresult("state", True, stdout="huaweicloud_compute_instance.web\n")
        if cmd == "state" and extra_args and extra_args[0] == "show":
            return _tfresult("state", True, stdout=state_json)
        return _tfresult(cmd, False, rc=1)

    monkeypatch.setattr(terraform_executor, "run_terraform", fake_run)

    def fake_live(types):
        return [{"type": "ecs", "id": "i-1", "name": "web", "flavor": "s6.large.2", "status": "ACTIVE", "image": "img"}]
    monkeypatch.setattr(tf_drift, "_live_index", lambda types: {"ecs": {"i-1": fake_live(None)[0]}})

    res = await tf_drift.detect_drift(1)
    assert res["summary"]["in_sync"] == 1
    assert res["summary"]["drifted"] == 0
    assert res["resources"][0]["status"] == "in_sync"


@pytest.mark.asyncio
async def test_detect_drift_drifted(monkeypatch):
    """State dice flavor s6.large.2, live dice s6.small.1 → drifted."""
    state_json = '{"values":{"root_module":{"resources":[{"values":{"id":"i-1","name":"web","flavor":"s6.large.2","status":"ACTIVE","image":"img"}}]}}}'

    async def fake_run(cmd, wd, extra_args=None):
        if cmd == "state" and extra_args and extra_args[0] == "list":
            return _tfresult("state", True, stdout="huaweicloud_compute_instance.web\n")
        if cmd == "state" and extra_args and extra_args[0] == "show":
            return _tfresult("state", True, stdout=state_json)
        return _tfresult(cmd, False, rc=1)

    monkeypatch.setattr(terraform_executor, "run_terraform", fake_run)
    monkeypatch.setattr(tf_drift, "_live_index", lambda types: {
        "ecs": {"i-1": {"id": "i-1", "name": "web", "flavor": "s6.small.1", "status": "ACTIVE", "image": "img"}}
    })

    res = await tf_drift.detect_drift(1)
    assert res["summary"]["drifted"] == 1
    r = res["resources"][0]
    assert r["status"] == "drifted"
    flavors = [d for d in r["diffs"] if d["attr"] == "flavor"]
    assert flavors and flavors[0]["state"] == "s6.large.2"
    assert flavors[0]["live"] == "s6.small.1"


@pytest.mark.asyncio
async def test_detect_drift_missing_live(monkeypatch):
    """Recurso en state, no en live → missing_live (borrado a mano)."""
    state_json = '{"values":{"root_module":{"resources":[{"values":{"id":"i-1","name":"web","flavor":"s6.large.2","status":"ACTIVE","image":"img"}}]}}}'

    async def fake_run(cmd, wd, extra_args=None):
        if cmd == "state" and extra_args and extra_args[0] == "list":
            return _tfresult("state", True, stdout="huaweicloud_compute_instance.web\n")
        if cmd == "state" and extra_args and extra_args[0] == "show":
            return _tfresult("state", True, stdout=state_json)
        return _tfresult(cmd, False, rc=1)

    monkeypatch.setattr(terraform_executor, "run_terraform", fake_run)
    monkeypatch.setattr(tf_drift, "_live_index", lambda types: {})

    res = await tf_drift.detect_drift(1)
    assert res["summary"]["missing_live"] == 1
    assert res["resources"][0]["status"] == "missing_live"


@pytest.mark.asyncio
async def test_detect_drift_unknown_type(monkeypatch):
    """Tipo no mapeado (ej. huaweicloud_cce_cluster) → unknown, no rompe."""
    async def fake_run(cmd, wd, extra_args=None):
        if cmd == "state" and extra_args and extra_args[0] == "list":
            return _tfresult("state", True, stdout="huaweicloud_cce_cluster.prod\n")
        return _tfresult(cmd, False, rc=1)
    monkeypatch.setattr(terraform_executor, "run_terraform", fake_run)
    res = await tf_drift.detect_drift(1)
    assert res["summary"]["unknown"] == 1


@pytest.mark.asyncio
async def test_reconcile_no_drift(monkeypatch):
    async def fake_run(cmd, wd, extra_args=None):
        if cmd == "state" and extra_args and extra_args[0] == "list":
            return _tfresult("state", False, rc=1)  # state vacío
        if cmd == "plan":
            return _tfresult("plan", True, stdout="Plan: 0 to add, 0 to change, 0 to destroy.", rc=0)
        return _tfresult(cmd, False, rc=1)
    monkeypatch.setattr(terraform_executor, "run_terraform", fake_run)
    res = await tf_drift.reconcile(1)
    assert res["recommendation"] == "none"
    assert "vacío" in res["reason"]
