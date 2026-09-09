"""Métricas Prometheus + error tracking (Sentry).

Métricas expuestas en `GET /api/metrics` (texto plano, formato Prometheus):
  - http_requests_total{method,path,status}        — counter
  - http_request_duration_seconds{method,path}     — histogram
  - insights_findings_total{kind,severity}         — counter (findings nuevos persistidos)
  - loop_ticks_total{ok}                           — counter (ticks del loop proactivo)
  - loop_backoff_seconds                           — gauge (backoff actual tras fallos)
  - llm_latency_seconds{op}                        — histogram (craft_insight / daily_report / ask)

Sentry es opcional (env SENTRY_DSN): si está seteado, se inicializa en el
startup y captura excepciones no manejadas + las del loop proactivo.
"""
from __future__ import annotations

import logging
import os

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

logger = logging.getLogger(__name__)

REGISTRY = CollectorRegistry()

HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP requests totales",
    ["method", "path", "status"], registry=REGISTRY,
)
HTTP_DURATION = Histogram(
    "http_request_duration_seconds", "Duración de HTTP requests",
    ["method", "path"], registry=REGISTRY,
)
INSIGHTS_FINDINGS = Counter(
    "insights_findings_total", "Findings nuevos persistidos por el agente",
    ["kind", "severity"], registry=REGISTRY,
)
LOOP_TICKS = Counter(
    "loop_ticks_total", "Ticks del loop proactivo",
    ["ok"], registry=REGISTRY,
)
LOOP_BACKOFF = Gauge(
    "loop_backoff_seconds", "Backoff actual del loop (0 = nominal)",
    registry=REGISTRY,
)
LLM_LATENCY = Histogram(
    "llm_latency_seconds", "Latencia de llamadas al LLM",
    ["op"], registry=REGISTRY,
)

# --- El agente ---------------------------------------------------------------
# Hasta acá se medía la app (requests, latencia del LLM) pero no el agente: no
# había forma de responder cuánto cuesta una conversación, qué herramienta falla
# más, ni si un cambio de prompt lo hizo dar más vueltas. Un turno de chat y una
# corrida en background emiten lo mismo — son la misma cosa.
AGENT_RUNS = Counter(
    "agent_runs_total", "Corridas del agente terminadas",
    ["status"], registry=REGISTRY,
)
AGENT_STEPS = Counter(
    "agent_steps_total", "Herramientas ejecutadas por el agente",
    ["tool", "ok"], registry=REGISTRY,
)
AGENT_TOKENS = Counter(
    "agent_tokens_total", "Tokens consumidos por el agente",
    ["model"], registry=REGISTRY,
)
AGENT_STEP_LATENCY = Histogram(
    "agent_step_duration_seconds", "Duración de cada herramienta del agente",
    ["tool"], registry=REGISTRY,
    # Las tools van de décimas de segundo (una lista cacheada) a decenas
    # (BSS paginando, o un sub-agente entero). Los buckets por default llegan
    # sólo hasta 10s y aplastarían todo lo interesante en el +Inf.
    buckets=(0.5, 1, 2, 5, 10, 20, 40, 80, 160),
)


def render_metrics() -> bytes:
    """Respuesta para el endpoint /metrics (formato texto Prometheus)."""
    return generate_latest(REGISTRY)


# --- Sentry (opcional) -----------------------------------------------------
SENTRY_DSN = os.getenv("SENTRY_DSN", "").strip()
_sentry_initialized = False


def init_sentry() -> bool:
    """Inicializa Sentry si SENTRY_DSN está seteado. Idempotente."""
    global _sentry_initialized
    if _sentry_initialized or not SENTRY_DSN:
        return False
    try:
        import sentry_sdk  # noqa: PLC0415
        from sentry_sdk.integrations.logging import LoggingIntegration  # noqa: PLC0415

        sentry_sdk.init(
            dsn=SENTRY_DSN,
            environment=os.getenv("SENTRY_ENV", "production"),
            traces_sample_rate=float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.0")),
            send_default_pii=False,
            integrations=[
                LoggingIntegration(level=None, event_level=logging.ERROR),
            ],
        )
        _sentry_initialized = True
        logger.info("Sentry inicializado (env=%s)", os.getenv("SENTRY_ENV", "production"))
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("Sentry no se pudo inicializar: %s", e)
        return False


def capture_exception(exc: BaseException) -> None:
    """Captura una excepción en Sentry si está inicializado; no-op si no."""
    if not _sentry_initialized:
        return
    try:
        import sentry_sdk  # noqa: PLC0415
        sentry_sdk.capture_exception(exc)
    except Exception:  # noqa: BLE001
        pass
