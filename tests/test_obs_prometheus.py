"""Tests del exporter CES→Prometheus (app/obs_prometheus.py).

No toca CES real: monkeypatchea list_resources y resource_metrics para validar
el render del formato exposition, el cache, la degradación sin creds y la
normalización a nombres canónicos.
"""
from __future__ import annotations

import app.obs_prometheus as exp
from app import observability_service as obs


def _patch(monkeypatch, resources, metrics_by_id):
    """Parchea list_resources y resource_metrics para devolver datos de juguete.

    metrics_by_id: {resource_id: [ {metric_name, unit, points}, ... ]}.
    """
    monkeypatch.setattr(obs, "list_resources", lambda types=None: list(resources))
    monkeypatch.setattr(exp, "list_resources", lambda types=None: list(resources))

    def fake_resource_metrics(rtype, rid, **kw):
        return metrics_by_id.get(rid, [])

    monkeypatch.setattr(obs, "resource_metrics", fake_resource_metrics)
    monkeypatch.setattr(exp, "resource_metrics", fake_resource_metrics)


def test_export_renders_prometheus_format(monkeypatch):
    resources = [
        {"id": "i-1", "name": "web-1", "type": "ecs", "region": "la-south-2"},
        {"id": "i-2", "name": "db-1", "type": "rds", "region": "la-south-2"},
    ]
    metrics = {
        "i-1": [{"metric_name": "cpu_util", "unit": "%", "points": [{"t": 1, "avg": 42.5}]}],
        "i-2": [{"metric_name": "cpu_util", "unit": "%", "points": [{"t": 1, "avg": 11.0}]}],
    }
    _patch(monkeypatch, resources, metrics)

    text, meta = exp.export(force_refresh=True)

    assert "huawei_exporter_up 1" in text
    assert 'huawei_resources_count{type="ecs"} 1' in text
    assert 'huawei_resources_count{type="rds"} 1' in text
    assert "huawei_ecs_cpu_percent" in text  # canonizado
    assert 'instance_id="i-1"' in text
    assert "42.5" in text
    assert meta["up"] is True
    assert meta["resource_count"] == 2
    assert meta["metric_count"] >= 1


def test_export_cache_serves_twice(monkeypatch):
    resources = [{"id": "i-1", "name": "web-1", "type": "ecs", "region": "r"}]
    calls = {"n": 0}

    def list_res(types=None):
        calls["n"] += 1
        return list(resources)

    monkeypatch.setattr(exp, "list_resources", list_res)
    monkeypatch.setattr(obs, "list_resources", list_res)

    metrics = {"i-1": [{"metric_name": "cpu_util", "unit": "%", "points": [{"t": 1, "avg": 10.0}]}]}

    def fake_rm(rtype, rid, **kw):
        return metrics.get(rid, [])

    monkeypatch.setattr(exp, "resource_metrics", fake_rm)
    monkeypatch.setattr(obs, "resource_metrics", fake_rm)

    exp.export(force_refresh=True)
    text2, meta2 = exp.export()

    assert meta2["cached"] is True
    assert calls["n"] == 1
    assert "huawei_exporter_up 1" in text2


def test_export_degrades_when_no_creds(monkeypatch):
    def boom(types=None):
        raise RuntimeError("No hay credenciales Huawei configuradas")

    monkeypatch.setattr(exp, "list_resources", boom)
    monkeypatch.setattr(obs, "list_resources", boom)

    text, meta = exp.export(force_refresh=True)

    assert "huawei_exporter_up 0" in text
    assert meta["up"] is False
    assert meta["error"] is not None
    assert "huawei_ecs_cpu_percent" not in text


def test_status_returns_metadata(monkeypatch):
    resources = [{"id": "i-1", "name": "w", "type": "ecs", "region": "r"}]
    metrics = {"i-1": [{"metric_name": "cpu_util", "unit": "%", "points": [{"t": 1, "avg": 5.0}]}]}
    _patch(monkeypatch, resources, metrics)
    exp.export(force_refresh=True)

    s = exp.status()
    assert s["scrape_path"] == "/api/obs/prometheus"
    assert s["ttl_sec"] == exp._CACHE_TTL
    assert s["resource_count"] == 1
    assert s["age_sec"] is not None


def test_canonical_name_mapping():
    """Los nombres CES variables se mapean a nombres canónicos estables."""
    # CPU
    assert exp._metric_prom_name("ecs", "cpu_util", "%") == "huawei_ecs_cpu_percent"
    # Red entrante: varios nombres CES → mismo canónico
    assert exp._metric_prom_name("ecs", "network_incoming_bytes_aggregate_rate", "B/s") == "huawei_ecs_net_in_bytes_per_sec"
    assert exp._metric_prom_name("ecs", "net_bitRate_in", "bit/s") == "huawei_ecs_net_in_bytes_per_sec"
    assert exp._metric_prom_name("ecs", "network_vm_bandwidth_in", "B/s") == "huawei_ecs_net_in_bytes_per_sec"
    # PPS
    assert exp._metric_prom_name("ecs", "network_vm_pps_in", "count") == "huawei_ecs_pps_in"
    # Memoria
    assert exp._metric_prom_name("ecs", "mem_usedPercent", "%") == "huawei_ecs_mem_percent"
    # RDS
    assert exp._metric_prom_name("rds", "rds_connection_count", "count") == "huawei_rds_connections"
    # Métrica no listada → nombre crudo con sufijo
    assert exp._metric_prom_name("ecs", "some_weird_metric", "B/s") == "huawei_ecs_some_weird_metric_bytes_per_sec"
