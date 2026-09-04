"""Tests del endpoint de métricas Prometheus + módulo metrics."""
from fastapi.testclient import TestClient

from app import main, metrics


def test_metrics_endpoint_exposes_counters():
    """GET /api/metrics devuelve texto Prometheus con las métricas instrumentadas."""
    client = TestClient(main.app)
    # Forzamos algún tráfico para que los counters existan.
    r = client.get("/api/health")
    assert r.status_code == 200
    r = client.get("/api/metrics")
    assert r.status_code == 200
    assert "text/plain" in r.headers.get("content-type", "")
    body = r.text
    # Métricas HTTP presentes tras el get /api/health.
    assert "http_requests_total" in body
    assert "http_request_duration_seconds" in body
    # Métricas del loop/insights declaradas (al menos los # HELP/# TYPE).
    assert "loop_ticks_total" in body
    assert "insights_findings_total" in body
    assert "llm_latency_seconds" in body
    assert "loop_backoff_seconds" in body


def test_sentry_no_op_without_dsn(monkeypatch):
    """Sin SENTRY_DSN, init_sentry retorna False y capture_exception es no-op."""
    monkeypatch.setattr(metrics, "SENTRY_DSN", "")
    monkeypatch.setattr(metrics, "_sentry_initialized", False)
    assert metrics.init_sentry() is False
    # capture_exception no debe levantar aunque Sentry no esté inicializado.
    metrics.capture_exception(ValueError("x"))


def test_findings_counter_increments():
    """Al persistir un finding, insights_findings_total{kind,severity} sube."""
    from app.database import Base, SessionLocal, engine
    Base.metadata.create_all(bind=engine)
    before = metrics.render_metrics().decode()
    # Contamos ocurrencias de insights_findings_total antes/después.
    import re
    m_before = re.search(r'insights_findings_total\{kind="evs_unused",severity="warn"\} (\d+)', before)
    n_before = int(m_before.group(1)) if m_before else 0
    from app import insights_service as ins
    f = ins.Finding("evs_unused", "warn", "test vol", "evs_unused:test-metric", {"id": "t1"})
    with SessionLocal() as db:
        ins._persist_finding(db, f, "body")
    after = metrics.render_metrics().decode()
    m_after = re.search(r'insights_findings_total\{kind="evs_unused",severity="warn"\} (\d+)', after)
    n_after = int(m_after.group(1)) if m_after else 0
    assert n_after == n_before + 1
