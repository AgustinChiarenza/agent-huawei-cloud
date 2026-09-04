"""Regresiones de NameError: código que sólo explotaba en el camino "hay algo
que reportar", y cuyo error quedaba tapado por un except amplio.

Los detectó ruff (F821) — ninguno tenía test que ejercitara esa rama.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")
os.environ.setdefault("INSIGHTS_ENABLED", "0")

# insights_service PRIMERO: insights_service e insights_detectors se importan
# mutuamente y sólo resuelve si arranca insights_service (igual que
# observability_service ↔ obs_billing). Un `import x` va antes que los
# `from x import` para isort, así que el orden sobrevive a `ruff --fix`.
import app.insights_service  # noqa: F401
import app.observability_service  # noqa: F401
from app import credentials, insights_report, obs_signals


def _snapshot_con_ips_raras() -> dict:
    return {
        "security": {"rare_ip_count": 3, "sg_open_count": 0, "elb_5xx_count": 0},
        "idle": [], "spikes": [], "no_metrics": [], "health": {},
    }


def test_narrativa_de_fallback_con_ips_nuevas_en_cts():
    """Antes: NameError CTS_BASELINE_DAYS. El daily report se caía justo cuando
    detectaba IPs de origen nuevas."""
    out = insights_report._fallback_narrative(_snapshot_con_ips_raras())
    assert "3 IPs de origen nuevas" in out


def test_prompt_de_narrativa_con_ips_nuevas_en_cts():
    out = insights_report._build_narrative_prompt(_snapshot_con_ips_raras())
    assert "IPs de origen nuevas en CTS: 3" in out


def test_health_signals_devuelve_senales(monkeypatch):
    """Antes: cada worker moría con NameError (_TYPE_NAMESPACE), el except lo
    tragaba en debug y la función devolvía [] siempre — los detectores de disco
    lleno y CPU alta nunca recibieron nada."""
    credentials.set_credentials("AKTEST1234", "sk-test", "la-south-2")

    monkeypatch.setattr(
        obs_signals, "list_resources",
        lambda *a, **k: [{"type": "ecs", "id": "ecs-1", "name": "vm-1"}],
    )

    def fake_metric(namespace, metric_name, dim_key, rid, period=300, window_min=15):
        assert namespace and dim_key  # lo que antes venía del módulo faltante
        return {"points": [{"avg": 91.5}, {"avg": 88.5}]}

    monkeypatch.setattr(obs_signals, "get_metric", fake_metric)

    out = obs_signals.health_signals(window_min=15)
    assert len(out) == 1, out
    assert out[0]["id"] == "ecs-1"
    assert out[0]["disk_pct"] == 90.0
    credentials.clear()
