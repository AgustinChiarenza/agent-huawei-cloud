"""Entrega del daily report.

El reporte ya se generaba y se guardaba, pero se quedaba adentro de la app.
Lo que se prueba acá es sobre todo el aislamiento: un canal caído no puede
afectar a los otros ni cortar el loop que genera los reportes.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("JWT_SECRET", "test-jwt-secret-1234567890abcdef")
os.environ.setdefault("HWC_CRED_MASTER_KEY", "s08u3v3W2hYSA4vXcZ4yd5xr05jhjfSRjC51Dm02O1s=")

import pytest

from app import notify

REPORTE = {
    "date": "2026-09-08",
    "body_md": "Gastaste 412 USD. 2 ECS ociosas.",
    "data": {"total": 412},
}


@pytest.fixture
def sin_canales(monkeypatch):
    for attr in ("SMTP_HOST", "SLACK_WEBHOOK_URL", "NOTIFY_WEBHOOK_URL"):
        monkeypatch.setattr(notify, attr, "")


@pytest.fixture
def http_falso(monkeypatch):
    """Registra los POST sin salir a la red."""
    enviados = []

    class _Resp:
        def raise_for_status(self): pass

    class _Client:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json=None):
            enviados.append((url, json))
            return _Resp()

    monkeypatch.setattr(notify.httpx, "AsyncClient", _Client)
    return enviados


def test_sin_configurar_no_hay_canales(sin_canales):
    assert notify.canales_activos() == []


async def test_sin_canales_no_manda_nada(sin_canales, http_falso):
    assert await notify.enviar_reporte(REPORTE, "ana@example.com") == {}
    assert http_falso == []


async def test_manda_a_slack(monkeypatch, sin_canales, http_falso):
    monkeypatch.setattr(notify, "SLACK_WEBHOOK_URL", "https://hooks.slack/abc")
    r = await notify.enviar_reporte(REPORTE)

    assert r["slack"] is True
    url, payload = http_falso[0]
    assert url == "https://hooks.slack/abc"
    assert "2026-09-08" in payload["text"]
    assert "412 USD" in payload["text"]


async def test_el_webhook_lleva_los_datos_estructurados(monkeypatch, sin_canales, http_falso):
    """El webhook genérico cubre DingTalk, Teams o lo que el cliente ya tenga:
    va el markdown y también los datos, para que del otro lado puedan formatear."""
    monkeypatch.setattr(notify, "NOTIFY_WEBHOOK_URL", "https://cliente/hook")
    await notify.enviar_reporte(REPORTE)

    _, payload = http_falso[0]
    assert payload["tipo"] == "daily_report"
    assert payload["fecha"] == "2026-09-08"
    assert payload["datos"] == {"total": 412}


async def test_un_canal_caido_no_afecta_a_los_otros(monkeypatch, sin_canales):
    monkeypatch.setattr(notify, "SLACK_WEBHOOK_URL", "https://hooks.slack/abc")
    monkeypatch.setattr(notify, "NOTIFY_WEBHOOK_URL", "https://cliente/hook")

    async def slack_roto(*a, **kw):
        raise RuntimeError("slack caído")

    ok = []

    async def webhook_ok(payload):
        ok.append(payload)
        return True

    monkeypatch.setattr(notify, "_enviar_slack", slack_roto)
    monkeypatch.setattr(notify, "_enviar_webhook", webhook_ok)

    r = await notify.enviar_reporte(REPORTE)
    assert r["slack"] is False
    assert r["webhook"] is True
    assert ok, "el webhook tenía que salir igual"


async def test_el_email_necesita_destinatario(monkeypatch, sin_canales):
    """Con SMTP configurado pero sin email del usuario, no intenta mandar."""
    monkeypatch.setattr(notify, "SMTP_HOST", "smtp.example.com")
    llamadas = []
    monkeypatch.setattr(notify, "_enviar_email", lambda *a: llamadas.append(a) or True)

    assert await notify.enviar_reporte(REPORTE, destino_email=None) == {}
    assert llamadas == []


async def test_un_smtp_caido_no_lanza(monkeypatch, sin_canales):
    monkeypatch.setattr(notify, "SMTP_HOST", "smtp.example.com")

    def roto(*a):
        raise OSError("connection refused")

    monkeypatch.setattr(notify, "_enviar_email", roto)
    r = await notify.enviar_reporte(REPORTE, destino_email="ana@example.com")
    assert r["email"] is False


def test_canales_activos_refleja_la_configuracion(monkeypatch, sin_canales):
    monkeypatch.setattr(notify, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(notify, "SLACK_WEBHOOK_URL", "https://hooks.slack/abc")
    assert set(notify.canales_activos()) == {"email", "slack"}
