"""Tests unitarios del agente IA Insights (detectores puros + dedup).

Sin red ni LLM: los detectores son funciones puras sobre un snapshot fixture.
`craft_insight` y `generate_daily_report` se testean mockenado maas_client.
"""
import json
from datetime import datetime, timezone

import pytest

from app import insights_service as ins
from app.models import DailyReport, Insight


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


# --- Structured report KPIs (build_report_struct) -------------------------
def test_build_struct_partial_snapshot_no_raw_none():
    """El bug original: snapshot parcial (billing None) → el struct marca
    available=False y NUNCA embebe None crudos en campos de display."""
    snap = {
        "overview": None, "billing": None, "resources": None,
        "partial": True, "fetched_at": 1700000000000,
    }
    s = ins.build_report_struct(snap)
    assert s["partial"] is True
    assert s["cost"]["available"] is False
    assert s["cost"]["total_month"] is None  # interno, el front usa `available`
    assert s["fleet"]["total"] == 0
    assert s["anomalies_count"] == 0
    # El prompt narrativo no contiene la cadena "$None"
    assert "$None" not in ins._build_narrative_prompt(s)


def test_build_struct_real_kpis():
    snap = _snap(
        ecs=[_ecs("i-1", "web-1", "ACTIVE"), _ecs("i-2", "db-1", "STOPPED")],
        billing_rows=[
            {"id": "i-1", "name": "web-1", "mode": "pay_per_use",
             "spend_month": 42.5, "projected_month": 80.0, "hours_on_month": 120, "source": "bss"},
        ],
        top_cpu=[{"id": "i-1", "name": "web-1", "cpu_avg": 0.3}],
    )
    snap["overview"]["by_status"] = {"ACTIVE": 1, "STOPPED": 1}
    snap["billing"]["hours_total_month"] = 720
    s = ins.build_report_struct(snap)
    assert s["cost"]["available"] is True
    assert s["cost"]["total_month"] == 42.5
    assert s["cost"]["projected_month"] == 80.0
    assert s["cost"]["daily_run_rate"] == round(80.0 / 720 * 24, 2)
    assert s["fleet"]["running"] == 1 and s["fleet"]["stopped"] == 1
    assert s["top_spenders"][0]["name"] == "web-1"
    assert len(s["idle"]) == 1 and s["idle"][0]["name"] == "web-1"
    assert s["anomalies_count"] == 1


def test_build_struct_budget_over():
    snap = _snap(ecs=[], billing_rows=[{"id": "i-1", "spend_month": 80, "projected_month": 130}])
    ins.BUDGET_MONTHLY = 100.0
    try:
        s = ins.build_report_struct(snap)
        b = s["cost"]["budget"]
        assert b["status"] == "over" and b["over"] == 30.0 and b["pct"] == 130.0
    finally:
        ins.BUDGET_MONTHLY = None


def test_build_struct_exposes_all_resource_scope():
    """El billing con scope=all_resources propaga total/by_service/scope al struct."""
    snap = _snap(ecs=[_ecs("i-1", "web-1", "ACTIVE")])
    snap["billing"].update({
        "total_month": 250.0,        # todos los recursos
        "projected_month": 400.0,
        "scope": "all_resources",
        "ecs_total_month": 42.5,
        "by_service": [{"service_type": "hws.service.type.ec2", "amount": 42.5}],
        "resource_count": 7,
        "source": "bss",
        "hours_total_month": 720,
    })
    s = ins.build_report_struct(snap)
    assert s["cost"]["scope"] == "all_resources"
    assert s["cost"]["total_month"] == 250.0
    assert s["cost"]["ecs_total_month"] == 42.5
    assert s["cost"]["resource_count"] == 7
    assert len(s["cost"]["by_service"]) == 1


def test_top_spenders_include_maas_not_only_ecs():
    """top_spenders se arma desde by_service (todos los servicios): ModelArts/MaaS
    y RDS tienen que aparecer aunque no sean ECS."""
    snap = _snap(ecs=[_ecs("i-1", "web-1", "ACTIVE")])
    snap["billing"].update({
        "total_month": 500.0, "projected_month": 800.0,
        "scope": "all_resources", "source": "bss",
        "by_service": [
            {"service_type": "hws.service.type.ec2", "label": "ECS", "amount": 100.0,
             "resources": [{"id": "i-1", "name": "web-1", "amount": 100.0}]},
            {"service_type": "hws.service.type.modelarts", "label": "ModelArts / MaaS", "amount": 350.0,
             "resources": [{"id": "ma-1", "name": "notebook-gpu", "amount": 350.0}]},
            {"service_type": "hws.service.type.rds", "label": "RDS", "amount": 50.0,
             "resources": [{"id": "rds-1", "name": "db-prod", "amount": 50.0}]},
        ],
    })
    s = ins.build_report_struct(snap)
    names = [t["name"] for t in s["top_spenders"]]
    services = [t["service"] for t in s["top_spenders"]]
    assert "notebook-gpu" in names          # ModelArts aparece
    assert "ModelArts / MaaS" in services
    assert "db-prod" in names               # RDS aparece
    # Ordenado por spend desc: ModelArts (350) primero.
    assert s["top_spenders"][0]["name"] == "notebook-gpu"
    assert s["top_spenders"][0]["spend"] == 350.0


# --- billing_overview: todos los recursos, no solo ECS ---------------------
def test_billing_overview_aggregates_all_resources(monkeypatch):
    """billing_overview combina ECS detail con el total BSS de todos los servicios."""
    from app import obs_billing

    ecs_ov = {
        "cycle": "2026-09", "is_current_month": True,
        "total_month": 42.5, "projected_month": 80.0,
        "top_n": [], "by_mode": {}, "by_id": {},
        "hours_elapsed_month": 240.0, "hours_total_month": 720.0,
        "source": "bss", "estimated": False,
    }
    breakdown = {
        "cycle": "2026-09", "available": True, "total": 250.0,
        "resource_count": 7,
        "by_service": [{"service_type": "hws.service.type.ec2", "amount": 42.5}],
    }
    monkeypatch.setattr(obs_billing, "ecs_billing_overview", lambda cycle=None: ecs_ov)
    monkeypatch.setattr(obs_billing, "bss_cycle_breakdown", lambda cycle=None: breakdown)

    out = obs_billing.billing_overview("2026-09")
    assert out["scope"] == "all_resources"
    assert out["total_month"] == 250.0          # todos los recursos, no 42.5
    assert out["ecs_total_month"] == 42.5        # ECS-only preservado
    assert out["resource_count"] == 7
    # Proyección lineal: 250 / 240 * 720 = 750
    assert out["projected_month"] == 750.0
    assert out["source"] == "bss"


def test_billing_overview_degrades_to_ecs_only_when_bss_unavailable(monkeypatch):
    from app import obs_billing

    ecs_ov = {
        "cycle": "2026-09", "is_current_month": True,
        "total_month": 42.5, "projected_month": 80.0,
        "hours_elapsed_month": 240.0, "hours_total_month": 720.0,
        "source": "ces_estimate", "estimated": True,
    }
    monkeypatch.setattr(obs_billing, "ecs_billing_overview", lambda cycle=None: ecs_ov)
    monkeypatch.setattr(obs_billing, "bss_cycle_breakdown",
                        lambda cycle=None: {"available": False, "total": None})

    out = obs_billing.billing_overview("2026-09")
    assert out["scope"] == "ecs_only"
    assert out["total_month"] == 42.5  # sin BSS → queda el ECS
    assert out["ecs_total_month"] == 42.5


def test_fallback_narrative_never_empty():
    s = ins.build_report_struct({"overview": None, "billing": None, "resources": []})
    n = ins._fallback_narrative(s)
    assert "Análisis y recomendaciones" in n
    assert "no disponible" in n  # explica por qué no hay costo


# --- Cost anomaly + security detectors ------------------------------------
def test_cost_anomaly_warn(monkeypatch):
    monkeypatch.setattr(ins, "COST_ANOMALY_WARN_X", 1.5)
    monkeypatch.setattr(ins, "COST_ANOMALY_CRIT_X", 2.0)
    snap = {
        "billing": {"projected_month": 300.0, "hours_total_month": 720, "cycle": "2026-09"},
        # histórico: 2 meses cerrados a ~$50/mes → $1.67/día. Current $10/día → 6× → critical.
        "cost_history": {"series": [
            {"cycle": "2026-08", "total": 50.0},
            {"cycle": "2026-07", "total": 50.0},
        ]},
    }
    f = ins.det_cost_anomaly(snap)
    assert len(f) == 1 and f[0].severity == "critical"
    assert f[0].data["ratio"] > 6.0  # $10/día vs ~$1.6/día histórico


def test_cost_anomaly_no_baseline_skips():
    # Solo 1 mes cerrado → sin baseline suficiente.
    snap = {"billing": {"projected_month": 999, "hours_total_month": 720, "cycle": "2026-09"},
            "cost_history": {"series": [{"cycle": "2026-08", "total": 50.0}]}}
    assert ins.det_cost_anomaly(snap) == []


def test_sg_open_detects_ssh_to_world():
    snap = {"security_groups": [{
        "id": "sg-1", "name": "default",
        "rules": [
            {"id": "r-1", "direction": "ingress", "protocol": "tcp",
             "port_min": 22, "port_max": 22, "remote_ip_prefix": "0.0.0.0/0"},
            {"id": "r-2", "direction": "ingress", "protocol": "tcp",
             "port_min": 80, "port_max": 80, "remote_ip_prefix": "10.0.0.0/8"},  # no world
            {"id": "r-3", "direction": "egress", "protocol": "tcp",
             "port_min": 22, "port_max": 22, "remote_ip_prefix": "0.0.0.0/0"},  # egress
        ],
    }]}
    f = ins.det_sg_open(snap)
    assert len(f) == 1 and f[0].severity == "critical"
    assert "SSH" in f[0].title and f[0].fingerprint == "sg_open:sg-1:r-1"


def test_sg_open_all_ports():
    snap = {"security_groups": [{"id": "sg-2", "name": "wide", "rules": [
        {"id": "r-x", "direction": "ingress", "protocol": None,
         "port_min": None, "port_max": None, "remote_ip_prefix": "::/0"},
    ]}]}
    f = ins.det_sg_open(snap)
    assert len(f) == 1 and f[0].severity == "critical"
    assert "todos los puertos" in f[0].title


def test_elb_5xx_spike():
    snap = {"elb_signals": [
        {"id": "lb-1", "name": "api", "http_2xx": 100, "http_5xx": 50},  # 33% → warn
        {"id": "lb-2", "name": "ok", "http_2xx": 500, "http_5xx": 2},    # 0.4% → skip
        {"id": "lb-3", "name": "low", "http_2xx": 5, "http_5xx": 5},     # total < min → skip
    ]}
    f = ins.det_elb_5xx_spike(snap)
    assert len(f) == 1 and f[0].kind == "elb_5xx_spike"
    assert f[0].data["ratio_pct"] == 33.3


def test_cts_security_rare_ip(monkeypatch):
    monkeypatch.setattr(ins, "_ip_baseline", lambda: {"10.0.0.1", "10.0.0.2"})
    snap = {"cts": {"events": [
        {"source_ip": "10.0.0.1", "trace_name": "listServers", "code": 200, "trace_rating": "normal"},
        {"source_ip": "203.0.113.9", "trace_name": "createServer", "code": 200, "trace_rating": "normal"},
    ]}}
    f = ins.det_cts_security(snap)
    rare = [x for x in f if x.kind == "cts_rare_ip"]
    assert len(rare) == 1 and rare[0].data["ip"] == "203.0.113.9"


def test_cts_security_incident():
    # Sin baseline → no alerta por IP rara, pero incident sí.
    snap = {"cts": {"events": [
        {"source_ip": "1.2.3.4", "trace_name": "deleteServer", "code": 403, "trace_rating": "incident"},
    ]}}
    f = ins.det_cts_security(snap)
    inc = [x for x in f if x.kind == "cts_incident"]
    assert len(inc) == 1 and inc[0].severity == "critical"


def test_security_struct_in_report():
    snap = {"security_groups": [{"id": "sg-1", "name": "d", "rules": [
        {"id": "r", "direction": "ingress", "protocol": "tcp",
         "port_min": 3389, "port_max": 3389, "remote_ip_prefix": "0.0.0.0/0"}]}],
        "elb_signals": [], "cts": None, "cost_history": None,
        "overview": None, "billing": None, "resources": []}
    s = ins.build_report_struct(snap)
    assert s["security"]["sg_open_count"] == 1
    assert s["security"]["sg_open"][0]["data"]["port"] == "3389"


# --- Health detectors (disk / RDS+CCE CPU) --------------------------------
def test_disk_full_critical_and_warn(monkeypatch):
    monkeypatch.setattr(ins, "DISK_CRIT_PCT", 90.0)
    monkeypatch.setattr(ins, "DISK_WARN_PCT", 85.0)
    snap = {"health": [
        {"type": "ecs", "id": "i-1", "name": "web", "disk_pct": 94.0},
        {"type": "rds", "id": "r-1", "name": "db", "@disk_pct": 88.0, "disk_pct": 88.0},
        {"type": "ecs", "id": "i-2", "name": "ok", "disk_pct": 40.0},
    ]}
    f = ins.det_disk_full(snap)
    assert len(f) == 2
    crit = [x for x in f if x.severity == "critical"]
    warn = [x for x in f if x.severity == "warn"]
    assert len(crit) == 1 and crit[0].data["disk_pct"] == 94.0
    assert len(warn) == 1 and warn[0].data["disk_pct"] == 88.0


def test_rds_cpu_high():
    snap = {"health": [
        {"type": "rds", "id": "r-1", "name": "db", "cpu_pct": 95.0},
        {"type": "rds", "id": "r-2", "name": "ok", "cpu_pct": 40.0},
        {"type": "ecs", "id": "i-1", "name": "web", "cpu_pct": 99.0},  # no RDS → skip
    ]}
    f = ins.det_rds_cpu_high(snap)
    assert len(f) == 1 and f[0].kind == "rds_cpu_high"


def test_cce_cpu_high():
    snap = {"health": [{"type": "cce", "id": "c-1", "name": "k8s", "cpu_pct": 92.0}]}
    f = ins.det_cce_cpu_high(snap)
    assert len(f) == 1 and f[0].fingerprint == "cce_cpu_high:c-1"


def test_health_struct_in_report():
    snap = {"health": [{"type": "rds", "id": "r-1", "name": "db", "disk_pct": 91.0, "cpu_pct": 95.0}],
            "security_groups": [], "elb_signals": [], "cts": None, "cost_history": None,
            "overview": None, "billing": None, "resources": []}
    s = ins.build_report_struct(snap)
    assert s["health"]["disk_full_count"] == 1
    assert s["health"]["rds_cpu_high_count"] == 1


# --- DB helpers (sqlite real) ---------------------------------------------
def test_persist_and_dedup(tmp_path, monkeypatch):
    """_persist_finding + _recent_fingerprints: tras persistir, el fingerprint
    queda en la ventana de dedup."""
    from app.database import Base, SessionLocal, engine
    Base.metadata.create_all(bind=engine)
    f = ins.Finding("idle", "info", "web-1 ociosa", "idle:i-1", {"id": "i-1"})
    with SessionLocal() as db:
        ins._persist_finding(db, f, "cuerpo de prueba")
        seen = ins._recent_fingerprints(db)
    assert "idle:i-1" in seen


# --- Budget dinámico (DB override > env) + filtros + ack-all ---------------
def _init_db():
    from app.database import Base, engine
    Base.metadata.create_all(bind=engine)


def test_budget_falls_back_to_env(monkeypatch):
    _init_db()
    monkeypatch.setattr(ins, "BUDGET_MONTHLY", 250.0)
    # Sin override en DB → usa env.
    assert ins.current_budget() == 250.0


def test_budget_db_overrides_env(monkeypatch):
    _init_db()
    monkeypatch.setattr(ins, "BUDGET_MONTHLY", 250.0)
    ins.set_budget(500.0)
    try:
        assert ins.current_budget() == 500.0
        assert ins.get_budget()["source"] == "db"
    finally:
        ins.set_budget(None)  # limpia override


def test_budget_clear_returns_to_env(monkeypatch):
    _init_db()
    monkeypatch.setattr(ins, "BUDGET_MONTHLY", 250.0)
    ins.set_budget(500.0)
    ins.set_budget(None)
    assert ins.current_budget() == 250.0
    assert ins.get_budget()["source"] == "env"


def test_list_insights_filters(monkeypatch):
    _init_db()
    from app.database import SessionLocal
    # Kinds únicos para no colisionar con datos preexistentes del DB.
    fs = [
        ins.Finding("flt_idle", "info", "a", "flt:1", {}),
        ins.Finding("flt_spike", "warn", "b", "flt:2", {}),
        ins.Finding("flt_sg", "critical", "c", "flt:3", {}),
    ]
    with SessionLocal() as db:
        for f in fs:
            ins._persist_finding(db, f, "body")
    # Filtro por kind + severity (combo único). Tolerante a runs previos
    # que ya persistieron el mismo fingerprint.
    crit = ins.list_insights(kind="flt_sg", severity="critical")
    assert len(crit) >= 1 and all(x["title"] == "c" for x in crit)
    spikes = ins.list_insights(kind="flt_spike")
    assert any(x["title"] == "b" for x in spikes)
    # distinct_kinds trae los nuestros.
    kinds = set(ins.distinct_kinds())
    assert {"flt_idle", "flt_spike", "flt_sg"}.issubset(kinds)


def test_ack_all_marks_unread(monkeypatch):
    _init_db()
    from app.database import SessionLocal
    KIND = "ackall_test"
    for f in [ins.Finding(KIND, "info", "a", "ackall:1", {}),
              ins.Finding(KIND, "warn", "b", "ackall:2", {})]:
        with SessionLocal() as db:
            ins._persist_finding(db, f, "body")
    n = ins.ack_all(kind=KIND)
    assert n == 2
    assert ins.list_insights(kind=KIND, only_unread=True) == []


# --- Loop proactivo: backoff exponencial + last_tick persistido -------------
def test_last_tick_persist_and_load():
    """_persist_last_tick deja un ts en DB que _load_last_tick recupera."""
    _init_db()
    ins._persist_last_tick(True)
    ts = ins._load_last_tick()
    assert ts > 0
    # loop_status expone last_tick y campos de backoff.
    st = ins.loop_status()
    assert st["last_tick"] > 0
    assert "backoff_sec" in st and "consecutive_failures" in st
    assert st["max_backoff_sec"] == ins.MAX_BACKOFF_SEC


def test_backoff_math_grows_and_caps():
    """El delay crece exponencialmente con fallos consecutivos y toca el cap."""
    base = ins.TICK_SEC
    cap = ins.MAX_BACKOFF_SEC
    # delay tras N fallos = min(base * 2^N, cap)
    for n in range(1, 6):
        delay = min(int(base * (ins.BACKOFF_BASE ** n)), cap)
        assert delay >= base  # nunca menor al nominal
        assert delay <= cap
    # con fallos suficientes, pega contra el cap
    big = min(int(base * (ins.BACKOFF_BASE ** 50)), cap)
    assert big == cap


# --- Detectores adicionales (EVS/ELB/CTS/IAM) — 2026-09-04 ------------------
def test_det_evs_unused(monkeypatch):
    import app.observability_service as obs
    monkeypatch.setattr(obs, "evs_unused_volumes", lambda: [
        {"id": "v-1", "name": "vol-orphan", "size_gb": 100, "volume_type": "SSD"},
    ])
    fs = ins.det_evs_unused({})
    assert len(fs) == 1 and fs[0].kind == "evs_unused" and fs[0].severity == "warn"
    assert "100 GB" in fs[0].title and "vol-orphan" in fs[0].title
    assert fs[0].fingerprint == "evs_unused:v-1"


def test_det_elb_no_backends(monkeypatch):
    import app.observability_service as obs
    monkeypatch.setattr(obs, "elb_without_backends", lambda: [
        {"id": "lb-1", "name": "web-elb", "ip": "10.0.0.5", "status": "ACTIVE"},
    ])
    fs = ins.det_elb_no_backends({})
    assert len(fs) == 1 and fs[0].kind == "elb_no_backends"
    assert "10.0.0.5" in fs[0].title


def test_det_cts_disabled_absent(monkeypatch):
    import app.observability_service as obs
    monkeypatch.setattr(obs, "cts_tracker_status", lambda: {"available": False, "trackers": []})
    fs = ins.det_cts_disabled({})
    assert len(fs) == 1 and fs[0].severity == "critical"
    assert "ausente" in fs[0].title


def test_det_cts_disabled_ok(monkeypatch):
    import app.observability_service as obs
    monkeypatch.setattr(obs, "cts_tracker_status",
                        lambda: {"available": True, "trackers": [{"id": "t1", "status": "enabled"}]})
    assert ins.det_cts_disabled({}) == []


def test_det_cts_disabled_off(monkeypatch):
    import app.observability_service as obs
    monkeypatch.setattr(obs, "cts_tracker_status",
                        lambda: {"available": True, "trackers": [{"id": "t1", "name": "system", "status": "disabled"}]})
    fs = ins.det_cts_disabled({})
    assert len(fs) == 1 and fs[0].severity == "critical" and "system" in fs[0].title


def test_det_iam_disabled(monkeypatch):
    import app.observability_service as obs
    monkeypatch.setattr(obs, "iam_disabled_users", lambda: [
        {"id": "u-1", "name": "ex-admin", "pwd_status": "0"},
    ])
    fs = ins.det_iam_disabled({})
    assert len(fs) == 1 and fs[0].kind == "iam_disabled" and fs[0].severity == "info"
    assert "ex-admin" in fs[0].title
