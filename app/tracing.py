"""OpenTelemetry tracing del agente copilot.

Env-gated por `HWC_OTEL_ENABLED=1`. Exporta spans por OTLP (HTTP o gRPC) a
Jaeger/Tempo/etc. Instrumenta FastAPI (requests) y httpx (calls salientes a
MaaS / MCP / APIs Huawei).

Spans manuales en puntos clave del pipeline:
- `chat_service.run_terraform_pipeline` (plan / cost / guardrails / apply)
- `mcp_client` (cada tool call)
- `maas_client` (cada LLM call)

No-op silencioso si OTel no está habilitado o la exportación falla (no rompe la app).
"""
from __future__ import annotations

import logging
import os
from typing import Any, ContextManager

logger = logging.getLogger(__name__)

_ENABLED = os.getenv("HWC_OTEL_ENABLED", "0") == "1"
_tracer: Any = None
_initialized = False


def is_enabled() -> bool:
    return _ENABLED


def _init() -> None:
    """Inicializa provider + exporter OTLP. Idempotente. Best-effort."""
    global _tracer, _initialized
    if _initialized or not _ENABLED:
        _initialized = True
        return
    _initialized = True
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        service = os.getenv("OTEL_SERVICE_NAME", "huawei-iac-studio")
        resource = Resource.create({"service.name": service})
        provider = TracerProvider(resource=resource)
        endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
        # OTLP HTTP exporter espera la URL completa del path /v1/traces.
        if not endpoint.rstrip("/").endswith("/v1/traces"):
            endpoint = endpoint.rstrip("/") + "/v1/traces"
        exporter = OTLPSpanExporter(endpoint=endpoint)
        provider.add_span_processor(BatchSpanProcessor(exporter))
        trace.set_tracer_provider(provider)
        _tracer = trace.get_tracer("hwc.copilot")

        # Instrumentación automática: FastAPI (requests) + httpx (calls salientes).
        try:
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
            _instrument_fastapi = FastAPIInstrumentor.instrument_app
        except Exception:  # noqa: BLE001
            _instrument_fastapi = None
        try:
            from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
            HTTPXClientInstrumentor().instrument()
        except Exception:  # noqa: BLE001
            pass
        logger.info("OTel tracing habilitado (service=%s, endpoint=%s)", service, endpoint)
    except Exception as e:  # noqa: BLE001
        logger.warning("OTel init falló (tracing deshabilitado): %s", e)
        _tracer = None


def instrument_app(app: Any) -> None:
    """Instrumenta la app FastAPI (spans por request HTTP). No-op si disabled."""
    _init()
    if not _ENABLED or _tracer is None:
        return
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        FastAPIInstrumentor.instrument_app(app)
    except Exception as e:  # noqa: BLE001
        logger.debug("FastAPI instrument skip: %s", e)


def get_tracer() -> Any:
    """Devuelve el tracer OTel, o None si disabled/no-init."""
    _init()
    if not _ENABLED or _tracer is None:
        return None
    return _tracer


def span(name: str, **attrs: Any) -> ContextManager:
    """Context manager para un span manual. No-op (dummy) si OTel deshabilitado.

    Uso::
        with tracing.span("tf.plan", conversation_id=cid):
            ...
    """
    import contextlib

    tr = get_tracer()
    if tr is None:
        return contextlib.nullcontext()

    @contextlib.contextmanager
    def _real():
        with tr.start_as_current_span(name) as s:
            for k, v in attrs.items():
                try:
                    s.set_attribute(k, v)
                except Exception:  # noqa: BLE001
                    pass
            yield s

    return _real()
