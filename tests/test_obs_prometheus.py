"""Tests del exporter CES→Prometheus (app/obs_prometheus.py).

No toca CES real: monkeypatchea list_resources y get_metric para validar el
render del formato exposition, el cache, y la degradación sin creds.
"""
from __future__ import annotations

import app.obs_prometheus as exp
from app import observability_service as obs


def _patch(monkeypatch, resources, points_by_metric):
    """Parchea list_resources y get_metric para devolver datos de juguete."""
    monkeypatch.setattr(obs, "list_resources", lambda types=None: list(resources))

    def fake_get_metric(namespace, metric_name, dim_key, dim_value, **kw):
        return {
            "namespace": namespace,
            "metric_name": metric_name,
            "dim": f"{dim_key},{dim_value}",
            "unit": "%",
            "points": points_by_metric.get(metric_name, []),
        }

    monkeypatch.setattr(obs, "get_metric", fake_get_metric)
    # El modulo importa get_metric/list_resources al tope — parchear ahí también.
    monkeypatch.setattr(exp, "get_metric", fake_get_metric)
    monkeypatch.setattr(exp, "list_resources", lambda types=None: list(resources))


def test_export_renders_prometheus_format(monkeypatch):
    resources = [
        {"id": "i-1", "name": "web-1", "type": "ecs", "region": "la-south-2"},
        {"id": "i-2", "name": "db-1", "type": "rds", "region": "la-south-2"},
    ]
    points = {"cpu_util": [{"t": 1, "avg": 42.5}], "mem_usedPercent": [{"t": 1, "avg": 70.0}]}
    _patch(monkeypatch, resources, points)

    # Forzar refresh (sino cache de tests previos pega).
    text, meta = exp.export(force_refresh=True)

    assert "huawei_exporter_up 1" in text
    assert "huawei_resources_count{type=\"ecs\"} 1" in text
    assert "huawei_resources_count{type=\"rds\"} 1" in text
    assert "huawei_ecs_cpu_util_percent" in text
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

    def fake_get_metric(namespace, metric_name, dim_key, dim_value, **kw):
        return {"points": [{"t": 1, "avg": 10.0}], "unit": "%"}

    monkeypatch.setattr(exp, "get_metric", fake_get_metric)
    monkeypatch.setattr(obs, "get_metric", fake_get_metric)

    exp.export(force_refresh=True)  # primer call → dispara fan-out
    text2, meta2 = exp.export()  # segundo → cache

    assert meta2["cached"] is True
    assert calls["n"] == 1  # list_resources se llamó una sola vez
    assert "huawei_exporter_up 1" in text2


def test_export_degrades_when_no_creds(monkeypatch):
    """Sin creds → up=0, error presente, sin series de recursos."""
    def boom(types=None):
        raise RuntimeError("No hay credenciales Huawei configuradas")

    monkeypatch.setattr(exp, "list_resources", boom)
    monkeypatch.setattr(obs, "list_resources", boom)

    text, meta = exp.export(force_refresh=True)

    assert "huawei_exporter_up 0" in text
    assert meta["up"] is False
    assert meta["error"] is not None
    # Sin series de recursos (no hay huawei_ecs_* lines).
    assert "huawei_ecs_cpu_util_percent" not in text


def test_status_returns_metadata(monkeypatch):
    resources = [{"id": "i-1", "name": "w", "type": "ecs", "region": "r"}]
    _patch(monkeypatch, resources, {"cpu_util": [{"t": 1, "avg": 5.0}]})
    exp.export(force_refresh=True)

    s = exp.status()
    assert s["scrape_path"] == "/api/obs/prometheus"
    assert s["ttl_sec"] == exp._CACHE_TTL
    assert s["resource_count"] == 1
    assert s["age_sec"] is not None


def test_metric_prom_name_suffix(monkeypatch):
    """El sufijo de unidad se mapea: % → _percent, B/s → _bytes_per_sec."""
    assert exp._metric_prom_name("ecs", "cpu_util", "%") == "huawei_ecs_cpu_util_percent"
    assert exp._metric_prom_name("ecs", "disk_read_bytes_rate", "B/s") == "huawei_ecs_disk_read_bytes_rate_bytes_per_sec"
    assert exp._metric_prom_name("rds", "rds_connection_count", "count") == "huawei_rds_rds_connection_count"
