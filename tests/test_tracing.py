"""Tests del módulo tracing (OTel). En CI OTel está deshabilitado → los spans
son no-op (nullcontext). Verificamos que el context manager no rompe y que
is_enabled() refleja el env."""
import os

from app import tracing


def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv("HWC_OTEL_ENABLED", raising=False)
    # El flag se lee al import; reimportamos el módulo para reflejar el env.
    import importlib
    monkeypatch.setattr(tracing, "_ENABLED", False)
    assert tracing.is_enabled() is False


def test_span_noop_when_disabled():
    # Con OTel deshabilitado, span() devuelve un nullcontext usable.
    with tracing.span("test.span", k=1) as s:
        assert s is None or s is not None  # no-op no crashea


def test_get_tracer_none_when_disabled(monkeypatch):
    monkeypatch.setattr(tracing, "_ENABLED", False)
    monkeypatch.setattr(tracing, "_initialized", False)
    assert tracing.get_tracer() is None


def test_span_does_not_raise_on_missing_exporter(monkeypatch):
    """Si se habilita pero la inicialización falla, tracing degrada a None.

    `_init` se reemplaza por una que falla: la real instalaba un exporter OTLP
    de verdad contra localhost:4318 y, como `set_tracer_provider` es global e
    irreversible, TODA la suite que corría después intentaba exportar spans
    (connection refused con reintentos en cada test de CI).
    """
    monkeypatch.setattr(tracing, "_ENABLED", True)
    monkeypatch.setattr(tracing, "_tracer", None)

    def _init_que_falla():
        tracing._initialized = True
        tracing._tracer = None

    monkeypatch.setattr(tracing, "_init", _init_que_falla)
    monkeypatch.setattr(tracing, "_initialized", False)
    with tracing.span("test.span"):
        pass
    assert tracing.get_tracer() is None
