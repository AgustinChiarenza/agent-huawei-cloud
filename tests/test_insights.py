"""Tests unitarios del agente IA Insights (detectores puros + dedup).

Sin red ni LLM: los detectores son funciones puras sobre un snapshot fixture.
`craft_insight` y `generate_daily_report` se testean mockenado maas_client.
"""
import json
from datetime import datetime, timezone

import pytest

from app import insights_service as ins
from app.models import Insight, DailyReport


# --- Snapshots de fixture --------------------------------------------------
def _snap(ecs, billing_rows=None, top_cpu=None, budget=None):
    return {
        "overview": {
            "region": "la-south-2", "total": len(ecs),
            "by_type": {"ecs": len(ecs)}, "by_status": {},
            "top_cpu": top_cpu or [],
        },
        "billing": {
            "top_n": billing_rows or [],
            "total_month": sum((r.get("spend_month") or 0) for r in (billing_rows or [])),
            "projected_month": sum((r.get("projected_month") or 0) for r in (billing_rows or [])),
            "source": "bss",
        },
        "resources": ecs,
        "partial": False,
    }


def _ecs(id, name, status="ACTIVE", flavor="c7.xlarge"):
    return {"id": id, "name": name, "type": "ecs", "status": status, "flavor": flavor}


# --- Detectores ------------------------------------------------------------

def test_idle_running_detects_low_cpu(monkeypatch):
    monkeypatch.setattr(ins, "CPU_IDLE_PCT", 1.0)
    snap = _snap(
        ecs=[_ecs("i-1", "web-1", "ACTIVE")],
        top_cpu=[{"id": "i-1", "name": "web-1", "cpu_avg": 0.2}],
    )
    findings = ins.det_idle_running(snap)
    assert len(findings) == 1
    assert findings[0].kind == "idle"
    assert findings[0].fingerprint == "idle:i-1"


def test_idle_running_ignores_busy(monkeypatch):
    monkeypatch.setattr(ins, "CPU_IDLE_PCT", 1.0)
    snap = _snap(
        ecs=[_ecs("i-1", "web-1", "ACTIVE")],
        top_cpu=[{"id": "i-1", "name": "web-1", "cpu_avg": 45.0}],
    )
    assert ins.det_idle_running(snap) == []


def test_cpu_spike(monkeypatch):
    monkeypatch.setattr(ins, "CPU_SPIKE_PCT", 85.0)
    snap = _snap(
        ecs=[_ecs("i-1", "web-1"), _ecs("i-2", "web-2")],
        top_cpu=[
            {"id": "i-1", "name": "web-1", "cpu_avg": 92.0},
            {"id": "i-2", "name": "web-2", "cpu_avg": 10.0},
        ],
    )
    findings = ins.det_cpu_spike(snap)
    assert len(findings) == 1
    assert findings[0].severity == "warn"


def test_stopped_pay_per_use_flagged():
    snap = _snap(
        ecs=[_ecs("i-1", "old", "STOPPED")],
        billing_rows=[{"id": "i-1", "name": "old", "mode": "pay_per_use", "spend_month": 0}],
    )
    findings = ins.det_stopped_billable(snap)
    assert any(f.kind == "stopped_billable" for f in findings)


def test_running_without_metrics_flagged():
    snap = _snap(ecs=[_ecs("i-1", "ghost", "ACTIVE")], top_cpu=[])
    findings = ins.det_stopped_billable(snap)
    assert any(f.kind == "no_metrics" for f in findings)


def test_cost_projection_over_budget(monkeypatch):
    monkeypatch.setattr(ins, "BUDGET_MONTHLY", 100.0)
    snap = _snap(ecs=[], billing_rows=[{"id": "i-1", "spend_month": 80, "projected_month": 130}])
    findings = ins.det_cost_projection(snap)
    assert len(findings) == 1
    assert findings[0].severity == "critical"
    assert findings[0].data["over"] == 30.0


def test_cost_projection_no_budget_skips(monkeypatch):
    monkeypatch.setattr(ins, "BUDGET_MONTHLY", None)
    snap = _snap(ecs=[], billing_rows=[{"id": "i-1", "spend_month": 999, "projected_month": 9999}])
    assert ins.det_cost_projection(snap) == []


def test_fingerprints_stable_for_dedup():
    """Mismo ECS idle → mismo fingerprint en ticks sucesivos."""
    snap = _snap(
        ecs=[_ecs("i-1", "web-1")],
        top_cpu=[{"id": "i-1", "name": "web-1", "cpu_avg": 0.1}],
    )
    f1 = ins.det_idle_running(snap)
    f2 = ins.det_idle_running(snap)
    assert {x.fingerprint for x in f1} == {x.fingerprint for x in f2} == {"idle:i-1"}


# --- craft_insight con LLM mockeado ---------------------------------------
@pytest.mark.asyncio
async def test_craft_insight_calls_maas(monkeypatch):
    captured = {}

    async def fake_chat(messages, model=None, temperature=0.7):
        captured["messages"] = messages
        return "ECS ociosa: revisá si la podés apagar."

    monkeypatch.setattr(ins.maas_client, "chat_completion", fake_chat)
    f = ins.Finding("idle", "info", "web-1 ociosa", "idle:i-1", {"id": "i-1"})
    body = await ins.craft_insight(f)
    assert body == "ECS ociosa: revisá si la podés apagar."
    assert captured["messages"][0]["role"] == "system"
    assert "idle" in captured["messages"][1]["content"]


# --- DB helpers (sqlite real) ---------------------------------------------
def test_persist_and_dedup(tmp_path, monkeypatch):
    """_persist_finding + _recent_fingerprints: tras persistir, el fingerprint
    queda en la ventana de dedup."""
    from app.database import engine, Base, SessionLocal
    Base.metadata.create_all(bind=engine)
    f = ins.Finding("idle", "info", "web-1 ociosa", "idle:i-1", {"id": "i-1"})
    with SessionLocal() as db:
        ins._persist_finding(db, f, "cuerpo de prueba")
        seen = ins._recent_fingerprints(db)
    assert "idle:i-1" in seen
