"""Exporter de métricas de Huawei Cloud (CES) al formato exposition de Prometheus.

Prometheus no puede scrapear CES directo (API propietaria con AK/SK). Este módulo
es el puente: lista los recursos de la cuenta, fetchea las métricas clave actuales
de CloudEye y las renderiza en texto Prometheus para que un server Prometheus las
scrapee vía `GET /api/obs/prometheus`.

Diseño:
  - Cache TTL 30s (`_CACHE_TTL`): un scrape cada 30s → 1 fan-out CES, no N×M.
  - Paralelismo por recurso (`ThreadPoolExecutor` + `bind_creds`): ContextVars
    no se propagan a threads, hay que re-publicar las creds del request.
  - Cardinalidad controlada: labels `instance_id`, `name`, `type`, `region`.
  - Subset curado de métricas por tipo (no discovery dinámico) para velocidad.
  - Gauges del exporter: `huawei_exporter_up`, `huawei_resources_count`,
    `huawei_exporter_scrape_duration_seconds`, `huawei_exporter_last_scrape_time`.

Módulo hoja: no importa nada de `app` salvo `observability_service` (facade) y
`credentials` (bind_creds).
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import credentials
from .observability_service import get_metric, list_resources, metric_specs

logger = logging.getLogger(__name__)

# TTL del cache de exportación. Prometheus scrapea cada 30s → con 30s de cache
# cada scrape sirve desde cache salvo el primero, que dispara el fan-out CES.
_CACHE_TTL = 30.0

# Métricas a exportar por tipo (subset de los specs curados). Se eligen las que
# sirven para alertar/dashear: CPU, mem, disco/conexiones. No se hace discovery
# dinámico (lento y variable entre cuentas) — se usan los nombres conocidos.
_EXPORT_METRICS: dict[str, tuple[str, ...]] = {
    "ecs": ("cpu_util", "mem_usedPercent", "disk_util_inband"),
    "rds": ("cpu_util", "mem_util", "rds_connection_count"),
    "elb": ("l7_http_5xx", "m1_concurrent_connection"),
    "cce": ("cpu_usage_rate", "mem_usage_rate"),
}

# Sufijo de métrica Prometheus según la unidad de CES.
_UNIT_SUFFIX: dict[str, str] = {
    "%": "_percent",
    "B/s": "_bytes_per_sec",
    "bit/s": "_bits_per_sec",
    "pkt/s": "_packets_per_sec",
    "ops/s": "_ops_per_sec",
    "count": "",
    "count/s": "_per_sec",
}

# Cache: (rendered_text, meta). Meta para el endpoint /status.
_cache: dict[str, Any] = {"key": None, "ts": 0.0, "text": "", "meta": {}}


def _metric_prom_name(resource_type: str, metric_name: str, unit: str) -> str:
    """Nombre Prometheus: huawei_<type>_<metric>_<suffix>."""
    suffix = _UNIT_SUFFIX.get(unit, "")
    return f"huawei_{resource_type}_{metric_name}{suffix}"


def _escape_label(value: Any) -> str:
    """Escapa un valor de label Prometheus (\\, ", \\n)."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _last_value(points: list[dict]) -> float | None:
    """Toma el último datapoint de una serie CES (avg, fallback max/min)."""
    if not points:
        return None
    p = points[-1]
    for k in ("avg", "max", "min"):
        v = p.get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return None


def _fetch_resource_metrics(resource: dict) -> list[str]:
    """Fetchea las métricas clave de un recurso y devuelve líneas Prometheus.

    Corre en un worker thread — las creds del request se re-publican vía bind_creds
    en el caller. Si una métrica falla o no tiene puntos, se saltea (no aborta).
    """
    rtype = resource.get("type", "")
    rid = resource.get("id", "")
    rname = resource.get("name", "")
    region = resource.get("region", "")
    wanted = _EXPORT_METRICS.get(rtype)
    if not wanted:
        return []

    # specs conocidos → namespace + dim_key + unit por metric_name.
    specs_by_name = {s.metric_name: s for s in metric_specs(rtype)}
    labels = (
        f'instance_id="{_escape_label(rid)}", name="{_escape_label(rname)}", '
        f'type="{_escape_label(rtype)}", region="{_escape_label(region)}"'
    )
    lines: list[str] = []
    for name in wanted:
        spec = specs_by_name.get(name)
        if not spec:
            continue
        try:
            m = get_metric(
                spec.namespace, name, spec.dim_key, rid,
                period=300, window_min=5,
            )
        except Exception as e:  # noqa: BLE001
            logger.debug("exporter: metric %s/%s falló: %s", rtype, name, e)
            continue
        val = _last_value(m.get("points", []))
        if val is None:
            continue
        prom_name = _metric_prom_name(rtype, name, spec.unit)
        lines.append(f"{prom_name}{{{labels}}} {val}")
    return lines


def export(force_refresh: bool = False) -> tuple[str, dict[str, Any]]:
    """Exporta las métricas en formato Prometheus text.

    Devuelve (texto, meta). Meta tiene: up, resource_count, metric_count,
    duration_ms, cached, error. Cachea 30s salvo force_refresh.
    """
    now = time.time()
    if not force_refresh and _cache["text"] and now - _cache["ts"] < _CACHE_TTL:
        meta = {**_cache["meta"], "cached": True}
        return _cache["text"], meta

    t0 = time.monotonic()
    up = True
    error: str | None = None
    resources: list[dict] = []
    try:
        resources = list_resources()
    except Exception as e:  # noqa: BLE001
        up = False
        error = str(e)
        logger.warning("exporter: list_resources falló: %s", e)

    # Paralelizar el fetch por recurso (bind_creds re-publica las creds del ctx).
    if resources:
        bound = [credentials.bind_creds(_fetch_resource_metrics) for _ in resources]
        with ThreadPoolExecutor(max_workers=min(8, len(resources))) as ex:
            results = list(ex.map(lambda fn, r: fn(r), bound, resources))
    else:
        results = []

    duration = time.monotonic() - t0

    # _render vuelve a llamar _fetch_resource_metrics por recurso → para no
    # fetchar dos veces, reusamos los resultados ya obtenidos.
    text = _render_from_results(up, resources, results, duration, error)
    metric_count = sum(1 for r in results for _ in r)
    meta = {
        "up": up,
        "resource_count": len(resources),
        "metric_count": metric_count,
        "duration_ms": round(duration * 1000, 1),
        "cached": False,
        "error": error,
        "ttl_sec": _CACHE_TTL,
    }
    _cache.update(key="default", ts=now, text=text, meta=meta)
    return text, meta


def _render_from_results(
    up: bool,
    resources: list[dict],
    results: list[list[str]],
    duration: float,
    error: str | None,
) -> str:
    """Render sin re-fetchar: usa las líneas ya obtenidas por worker."""
    ts = int(time.time())
    out: list[str] = []
    out.append("# HELP huawei_exporter_up 1 si las creds Huawei están configuradas y el export corrió, 0 si no.")
    out.append("# TYPE huawei_exporter_up gauge")
    out.append(f"huawei_exporter_up {1 if up else 0}")

    out.append("# HELP huawei_resources_count Cantidad de recursos Huawei exportados por tipo.")
    out.append("# TYPE huawei_resources_count gauge")
    by_type: dict[str, int] = {}
    for r in resources:
        by_type[r.get("type", "unknown")] = by_type.get(r.get("type", "unknown"), 0) + 1
    for t, n in sorted(by_type.items()):
        out.append(f'huawei_resources_count{{type="{_escape_label(t)}"}} {n}')

    out.append("# HELP huawei_exporter_scrape_duration_seconds Duración del último fan-out CES.")
    out.append("# TYPE huawei_exporter_scrape_duration_seconds gauge")
    out.append(f"huawei_exporter_scrape_duration_seconds {duration:.4f}")

    out.append("# HELP huawei_exporter_last_scrape_time Unix timestamp del último scrape exitoso.")
    out.append("# TYPE huawei_exporter_last_scrape_time gauge")
    out.append(f"huawei_exporter_last_scrape_time {ts}")

    if error:
        out.append("# HELP huawei_exporter_last_error Error del último scrape (0 = sin error).")
        out.append("# TYPE huawei_exporter_last_error gauge")
        out.append("huawei_exporter_last_error 1")

    seen_help: set[str] = set()
    for lines in results:
        for line in lines:
            mname = line.split("{", 1)[0] if "{" in line else line.split()[0]
            if mname not in seen_help:
                out.append(f"# HELP {mname} Métrica CES {mname} exportada desde Huawei Cloud.")
                out.append(f"# TYPE {mname} gauge")
                seen_help.add(mname)
            out.append(line)
    return "\n".join(out) + "\n"


def status() -> dict[str, Any]:
    """Metadata del exporter para el endpoint /status (sin disparar fan-out)."""
    meta = dict(_cache["meta"]) if _cache["meta"] else {}
    meta["ttl_sec"] = _CACHE_TTL
    meta["age_sec"] = round(time.time() - _cache["ts"], 1) if _cache["ts"] else None
    meta["scrape_path"] = "/api/obs/prometheus"
    return meta
