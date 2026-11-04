"""Exporter de métricas de Huawei Cloud (CES) al formato exposition de Prometheus.

Prometheus no puede scrapear CES directo (API propietaria con AK/SK). Este módulo
es el puente: lista los recursos de la cuenta, fetchea las métricas clave actuales
de CloudEye y las renderiza en texto Prometheus para que un server Prometheus las
scrapee vía `GET /api/obs/prometheus`.

Diseño:
  - Cache TTL 90s (`_CACHE_TTL`), 3x el scrape_interval: un scrape siempre
    encuentra cache tibio. Con TTL == intervalo no encontraba ninguno.
  - Single-flight (`_refresh_lock`): un solo fan-out a la vez.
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
from .observability_service import list_resources, resource_metrics

logger = logging.getLogger(__name__)

# TTL del cache de exportación.
#
# Estaba en 30.0, exactamente el `scrape_interval` de Prometheus, y la cuenta no
# cerraba por dos motivos a la vez: una entrada que vive 30s nunca llega tibia al
# scrape siguiente, que cae justo en el borde; y el `ts` se estampaba ANTES del
# fan-out, que acá tarda 20.4s medidos, así que la entrada nacía con dos tercios
# de su vida ya gastados. Resultado: casi todos los scrapes disparaban el fan-out
# completo, y como el `scrape_timeout` por defecto de Prometheus son 10s, el
# target `huawei_resources` quedaba en "context deadline exceeded" —caído, sin
# que nada en la app registrara un error.
#
# 90s es 3x el intervalo: dos de cada tres scrapes salen de cache en ~25ms y el
# tercero paga los 20s, que entran holgados en el `scrape_timeout: 25s` que ahora
# declara prometheus.yml. Los dos valores están atados: subir uno sin el otro
# vuelve a romper el target.
_CACHE_TTL = 90.0

# Tipos de recurso que tienen métricas CES exportables.
_EXPORTABLE_TYPES = ("ecs", "rds", "elb", "cce")

# Sufijo de métrica Prometheus según la unidad de CES.
_UNIT_SUFFIX: dict[str, str] = {
    "%": "_percent",
    "B/s": "_bytes_per_sec",
    "bit/s": "_bits_per_sec",
    "pkt/s": "_packets_per_sec",
    "ops/s": "_ops_per_sec",
    "count": "",
    "count/s": "_per_sec",
    "request/s": "_requests_per_sec",
}

# Normalización a nombres canónicos: los nombres de métrica CES varían entre
# cuentas/región (p. ej. red entrante puede ser net_bitRate_in,
# network_incoming_bytes_aggregate_rate o network_vm_bandwidth_in). Mapeamos por
# patrón a un nombre estable para que el dashboard de Grafana no dependa del
# nombre exacto. (regex, nombre_canónico). Primer match gana. Se evalúa sobre el
# metric_name en minúsculas.
_CANONICAL: dict[str, tuple[tuple[str, str], ...]] = {
    "ecs": (
        (r"cpu_util|.*cpu.*util", "huawei_ecs_cpu_percent"),
        (r"mem_used|.*mem.*percent|.*mem.*used", "huawei_ecs_mem_percent"),
        (r"disk_util.*", "huawei_ecs_disk_util_percent"),
        (r"disk_read_bytes.*", "huawei_ecs_disk_read_bytes_per_sec"),
        (r"disk_write_bytes.*", "huawei_ecs_disk_write_bytes_per_sec"),
        (r"disk_read_requests.*", "huawei_ecs_disk_read_iops"),
        (r"disk_write_requests.*", "huawei_ecs_disk_write_iops"),
        (r"network_incoming|net_bitrate_in|network_vm_bandwidth_in", "huawei_ecs_net_in_bytes_per_sec"),
        (r"network_outgoing|net_bitrate_out|network_vm_bandwidth_out", "huawei_ecs_net_out_bytes_per_sec"),
        (r"network_vm_pps_in|net_packetrate_in", "huawei_ecs_pps_in"),
        (r"network_vm_pps_out|net_packetrate_out", "huawei_ecs_pps_out"),
        (r"network_vm_connections", "huawei_ecs_net_connections"),
        (r"network_vm_newconnections", "huawei_ecs_net_new_connections"),
    ),
    "rds": (
        (r"cpu_util|.*cpu.*", "huawei_rds_cpu_percent"),
        (r"mem_util|.*mem.*", "huawei_rds_mem_percent"),
        (r"disk_util|.*disk.*", "huawei_rds_disk_util_percent"),
        (r"rds_connection_count|.*connection.*", "huawei_rds_connections"),
        (r"rds_iops|.*iops.*", "huawei_rds_iops"),
        (r"rds_inband_traffic_in|.*traffic.*in|.*in.*traffic", "huawei_rds_traffic_in_bytes_per_sec"),
        (r"rds_inband_traffic_out|.*traffic.*out|.*out.*traffic", "huawei_rds_traffic_out_bytes_per_sec"),
    ),
    "elb": (
        (r"l7_http_2xx", "huawei_elb_http_2xx"),
        (r"l7_http_3xx", "huawei_elb_http_3xx"),
        (r"l7_http_4xx", "huawei_elb_http_4xx"),
        (r"l7_http_5xx", "huawei_elb_http_5xx"),
        (r"m1_cps|.*cps.*", "huawei_elb_cps"),
        (r"m1_concurrent_connection|.*concurrent.*", "huawei_elb_connections"),
        (r"m1_net_in|.*net.*in", "huawei_elb_net_in_bits_per_sec"),
        (r"m1_net_out|.*net.*out", "huawei_elb_net_out_bits_per_sec"),
    ),
    "cce": (
        (r"cpu_usage.*|.*cpu.*", "huawei_cce_cpu_percent"),
        (r"mem_usage.*|.*mem.*", "huawei_cce_mem_percent"),
    ),
}

# Cache: (rendered_text, meta). Meta para el endpoint /status.
_cache: dict[str, Any] = {"key": None, "ts": 0.0, "text": "", "meta": {}}
_cache_lock = __import__("threading").Lock()
# Serializa el fan-out. `_cache_lock` sólo protege el dict y se suelta
# enseguida, así que sin esto N scrapes concurrentes que llegan con el cache
# vencido disparan N fan-outs contra CES en paralelo —y acá hay dos jobs de
# Prometheus pegándole al mismo endpoint.
_refresh_lock = __import__("threading").Lock()


def _metric_prom_name(resource_type: str, metric_name: str, unit: str) -> str:
    """Nombre Prometheus canónico: mapea el metric_name CES (variable entre
    cuentas) a un nombre estable via _CANONICAL. Si no matchea, usa
    huawei_<type>_<metric>_<suffix> con el sufijo de unidad."""
    import re  # noqa: PLC0415

    name_lc = (metric_name or "").lower()
    for pattern, canonical in _CANONICAL.get(resource_type, ()):
        if re.search(pattern, name_lc):
            return canonical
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
    """Fetchea TODAS las métricas CES del recurso (discovery dinámico) y devuelve
    líneas Prometheus. Usa resource_metrics (mismo path que la vista Ops) → misma
    data que CloudEye, con los nombres reales de la cuenta (no hardcodeados).

    Corre en un worker thread — las creds del request se re-publican vía bind_creds
    en el caller. Si una métrica falla o no tiene puntos, se saltea (no aborta).
    """
    rtype = resource.get("type", "")
    rid = resource.get("id", "")
    rname = resource.get("name", "")
    region = resource.get("region", "")
    if rtype not in _EXPORTABLE_TYPES:
        return []

    try:
        metrics = resource_metrics(rtype, rid, window_min=10, period=300)
    except Exception as e:  # noqa: BLE001
        logger.debug("exporter: resource_metrics %s/%s falló: %s", rtype, rid, e)
        return []

    labels = (
        f'instance_id="{_escape_label(rid)}", name="{_escape_label(rname)}", '
        f'type="{_escape_label(rtype)}", region="{_escape_label(region)}"'
    )
    lines: list[str] = []
    for m in metrics:
        val = _last_value(m.get("points", []))
        if val is None:
            continue
        unit = m.get("unit", "") or ""
        prom_name = _metric_prom_name(rtype, m.get("metric_name", ""), unit)
        lines.append(f"{prom_name}{{{labels}}} {val}")
    return lines


def export(force_refresh: bool = False) -> tuple[str, dict[str, Any]]:
    """Exporta las métricas en formato Prometheus text.

    Devuelve (texto, meta). Meta tiene: up, resource_count, metric_count,
    duration_ms, cached, error. Cachea 30s salvo force_refresh.
    """
    def _tibio() -> tuple[str, dict[str, Any]] | None:
        with _cache_lock:
            if _cache["text"] and time.time() - _cache["ts"] < _CACHE_TTL:
                return _cache["text"], {**_cache["meta"], "cached": True}
        return None

    if not force_refresh and (hit := _tibio()) is not None:
        return hit

    # Un solo fan-out a la vez. El que espera vuelve a mirar el cache al entrar:
    # si el que iba adelante ya refrescó, se lleva el resultado en vez de pedir
    # lo mismo de nuevo a CES.
    with _refresh_lock:
        if not force_refresh and (hit := _tibio()) is not None:
            return hit
        return _refrescar()


def _refrescar() -> tuple[str, dict[str, Any]]:
    """Hace el fan-out a CES y actualiza el cache. Se llama con `_refresh_lock`."""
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
            results = list(ex.map(lambda fn, r: fn(r), bound, resources))  # noqa: E731 — bind_creds devuelve un partial, map necesita el dispatch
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
    with _cache_lock:
        # `time.time()` acá y no al entrar a export(): el fan-out tarda ~20s y
        # estampar la hora previa hacía nacer la entrada vencida en dos tercios.
        _cache.update(key="default", ts=time.time(), text=text, meta=meta)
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
