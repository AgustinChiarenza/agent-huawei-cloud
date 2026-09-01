"""
Servicio de observabilidad en tiempo real de Huawei Cloud.

Capa de alto nivel sobre `obs_client`: inventario de recursos (no solo listar,
también traer métricas live de CloudEye/CES), resumen de cuenta y overview
agregado para el dashboard.

Todas las funciones son síncronas (el SDK es síncrono); los endpoints de FastAPI
las envuelven en `run_in_executor` para no bloquear el event loop.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from . import obs_client
from . import ecs_pricing
from .obs_client import ObsError, require_creds

logger = logging.getLogger(__name__)

# Ventana por defecto: últimos 15 min, granularidad 5 min (300 s).
DEFAULT_WINDOW_MIN = 15
DEFAULT_PERIOD_SEC = 300


# --- Specs de métricas por tipo de recurso ----------------------------------
# (namespace, metric_name, dim_key, label, unit_hint)
@dataclass(frozen=True)
class MetricSpec:
    namespace: str
    metric_name: str
    dim_key: str
    label: str
    unit: str = "%"


_ECS_METRICS = (
    MetricSpec("SYS.ECS", "cpu_util", "instance_id", "CPU", "%"),
    MetricSpec("SYS.ECS", "mem_usedPercent", "instance_id", "Memoria", "%"),
    MetricSpec("SYS.ECS", "disk_util_inband", "instance_id", "Disco", "%"),
    MetricSpec("SYS.ECS", "disk_read_bytes_rate", "instance_id", "Disco lectura", "B/s"),
    MetricSpec("SYS.ECS", "disk_write_bytes_rate", "instance_id", "Disco escritura", "B/s"),
    MetricSpec("SYS.ECS", "net_bitRate_in", "instance_id", "Red entrada", "bit/s"),
    MetricSpec("SYS.ECS", "net_bitRate_out", "instance_id", "Red salida", "bit/s"),
    MetricSpec("SYS.ECS", "net_packetRate_in", "instance_id", "Paquetes in", "pkt/s"),
    MetricSpec("SYS.ECS", "net_packetRate_out", "instance_id", "Paquetes out", "pkt/s"),
)
_RDS_METRICS = (
    MetricSpec("SYS.RDS", "cpu_util", "rds_cluster_id", "CPU", "%"),
    MetricSpec("SYS.RDS", "mem_util", "rds_cluster_id", "Memoria", "%"),
    MetricSpec("SYS.RDS", "disk_util", "rds_cluster_id", "Disco", "%"),
    MetricSpec("SYS.RDS", "rds_connection_count", "rds_cluster_id", "Conexiones", "count"),
    MetricSpec("SYS.RDS", "rds_inband_traffic_in", "rds_cluster_id", "Tráfico in", "B/s"),
    MetricSpec("SYS.RDS", "rds_inband_traffic_out", "rds_cluster_id", "Tráfico out", "B/s"),
    MetricSpec("SYS.RDS", "rds_iops", "rds_cluster_id", "IOPS", "ops/s"),
)
_ELB_METRICS = (
    MetricSpec("SYS.ELB", "l7_http_2xx", "loadbalancer_id", "HTTP 2xx", "count"),
    MetricSpec("SYS.ELB", "l7_http_3xx", "loadbalancer_id", "HTTP 3xx", "count"),
    MetricSpec("SYS.ELB", "l7_http_4xx", "loadbalancer_id", "HTTP 4xx", "count"),
    MetricSpec("SYS.ELB", "l7_http_5xx", "loadbalancer_id", "HTTP 5xx", "count"),
    MetricSpec("SYS.ELB", "m1_cps", "loadbalancer_id", "CPS", "count/s"),
    MetricSpec("SYS.ELB", "m1_concurrent_connection", "loadbalancer_id", "Conexiones", "count"),
    MetricSpec("SYS.ELB", "m1_net_in", "loadbalancer_id", "Red entrada", "bit/s"),
    MetricSpec("SYS.ELB", "m1_net_out", "loadbalancer_id", "Red salida", "bit/s"),
)
_CCE_METRICS = (
    MetricSpec("SYS.CCE", "cpu_usage_rate", "cluster_id", "CPU", "%"),
    MetricSpec("SYS.CCE", "mem_usage_rate", "cluster_id", "Memoria", "%"),
)

_METRIC_SPECS: dict[str, tuple[MetricSpec, ...]] = {
    "ecs": _ECS_METRICS,
    "rds": _RDS_METRICS,
    "elb": _ELB_METRICS,
    "cce": _CCE_METRICS,
}

# Namespace + dim key por tipo de recurso (para discovery de métricas vía CES).
_TYPE_NAMESPACE: dict[str, str] = {
    "ecs": "SYS.ECS", "rds": "SYS.RDS", "elb": "SYS.ELB", "cce": "SYS.CCE",
}
_TYPE_DIM_KEY: dict[str, str] = {
    "ecs": "instance_id", "rds": "rds_cluster_id", "elb": "loadbalancer_id", "cce": "cluster_id",
}

# Mapa metric_name → (label, unit) para nombrar métricas descubiertas con etiqueta
# legible. Las que no estén acá usan el metric_name crudo como label.
_LABEL_MAP: dict[str, tuple[str, str]] = {
    s.metric_name: (s.label, s.unit)
    for specs in _METRIC_SPECS.values() for s in specs
}

# CES solo acepta estos períodos (segundos). 1 = granularidad original (raw).
_CES_PERIODS = (1, 300, 1200, 3600)


def _friendly_label(name: str) -> str:
    """Etiqueta legible para un metric_name no listado en los specs."""
    if not name:
        return name
    parts = name.replace(".", "_").split("_")
    return " ".join(w.capitalize() for w in parts if w)


def metric_specs(resource_type: str) -> tuple[MetricSpec, ...]:
    return _METRIC_SPECS.get(resource_type, ())


# Subcadenas de nombres de métrica que se descartan del discovery dinámico
# porque no aportan al dashboard (p. ej. créditos de CPU en ECS burstables).
_METRIC_IGNORE_SUBSTRINGS: tuple[str, ...] = ("credit",)


def _is_metric_ignored(metric_name: str) -> bool:
    name = (metric_name or "").lower()
    return any(sub in name for sub in _METRIC_IGNORE_SUBSTRINGS)


# --- Resumen de cuenta ------------------------------------------------------

def account_summary() -> dict[str, Any]:
    """Info de la cuenta + región logueada (sin llamadas pesadas)."""
    creds = require_creds()
    pid = None
    try:
        pid = obs_client.project_id(creds.region)
    except ObsError as e:
        logger.warning("No se pudo resolver project_id: %s", e)
    return {
        "region": creds.region,
        "project_id": pid,
        "configured": True,
    }


# --- Inventario de recursos -------------------------------------------------

def _safe(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ObsError:
        raise
    except Exception as e:  # noqa: BLE001 — un servicio no debe tirar todo el inventario
        logger.warning("Llamada SDK falló: %s", e)
        return None


def _list_ecs() -> list[dict]:
    from huaweicloudsdkecs.v2 import ListServersDetailsRequest
    resp = _safe(lambda: obs_client.client("ecs").list_servers_details(ListServersDetailsRequest()))
    creds_region = None
    try:
        creds_region = obs_client.require_creds().region
    except ObsError:
        pass
    out = []
    for s in getattr(resp, "servers", None) or []:
        try:
            az = getattr(s, "OS-EXT-AZ:placement_availability_zone", None)
            meta = getattr(s, "metadata", None) or {}
            # charging_mode en metadata: "0" = postpaid (pay-per-use), "1" = prepaid
            cm = meta.get("charging_mode") if isinstance(meta, dict) else None
            out.append({
                "type": "ecs",
                "metric_type": "ecs",
                "id": s.id,
                "name": s.name,
                "status": (s.status or "").upper(),
                "flavor": getattr(s.flavor, "id", None) if s.flavor else None,
                "ip": _first_ip(s.addresses),
                "image": getattr(s, "image", None) if isinstance(getattr(s, "image", None), str) else None,
                "az": az,
                "region": ecs_pricing.region_from_az(az, creds_region),
                "created": getattr(s, "created", None),
                "charging_mode": cm,
            })
        except Exception as e:  # noqa: BLE001
            logger.warning("ECS %s no se normalizó: %s", getattr(s, "id", "?"), e)
    return out


def _first_ip(addresses: dict) -> str | None:
    for _net, addrs in (addresses or {}).items():
        for a in addrs or []:
            version = a.get("version") if isinstance(a, dict) else getattr(a, "version", None)
            addr = a.get("addr") if isinstance(a, dict) else getattr(a, "addr", None)
            if version == 4 and addr:
                return addr
    return None


def _list_rds() -> list[dict]:
    from huaweicloudsdkrds.v3 import ListInstancesRequest
    resp = _safe(lambda: obs_client.client("rds").list_instances(ListInstancesRequest()))
    out = []
    for i in getattr(resp, "instances", None) or []:
        try:
            out.append({
                "type": "rds",
                "metric_type": "rds",
                "id": i.id,
                "name": i.name,
                "status": (i.status or "").upper(),
                "engine": getattr(i.datastore, "type", None) if i.datastore else None,
                "flavor": getattr(i, "flavor_ref", None),
            })
        except Exception as e:  # noqa: BLE001
            logger.warning("RDS %s no se normalizó: %s", getattr(i, "id", "?"), e)
    return out


def _list_elb() -> list[dict]:
    from huaweicloudsdkelb.v3 import ListLoadBalancersRequest
    resp = _safe(lambda: obs_client.client("elb").list_load_balancers(ListLoadBalancersRequest()))
    out = []
    for lb in getattr(resp, "loadbalancers", None) or []:
        try:
            out.append({
                "type": "elb",
                "metric_type": "elb",
                "id": lb.id,
                "name": lb.name,
                "status": (getattr(lb, "provisioning_status", "") or "").upper(),
                "operating_status": (getattr(lb, "operating_status", "") or "").upper(),
                "ip": getattr(lb, "vip_address", None),
            })
        except Exception as e:  # noqa: BLE001
            logger.warning("ELB %s no se normalizó: %s", getattr(lb, "id", "?"), e)
    return out


def _list_vpc() -> list[dict]:
    from huaweicloudsdkvpc.v2 import ListVpcsRequest
    resp = _safe(lambda: obs_client.client("vpc").list_vpcs(ListVpcsRequest()))
    out = []
    for v in getattr(resp, "vpcs", None) or []:
        try:
            out.append({
                "type": "vpc",
                "metric_type": None,
                "id": v.id,
                "name": v.name,
                "status": (getattr(v, "status", "") or "").upper(),
                "cidr": getattr(v, "cidr", None),
            })
        except Exception as e:  # noqa: BLE001
            logger.warning("VPC %s no se normalizó: %s", getattr(v, "id", "?"), e)
    return out


def _list_cce() -> list[dict]:
    from huaweicloudsdkcce.v3 import ListClustersRequest
    resp = _safe(lambda: obs_client.client("cce").list_clusters(ListClustersRequest()))
    out = []
    for c in getattr(resp, "items", None) or []:
        try:
            out.append({
                "type": "cce",
                "metric_type": "cce",
                "id": c.metadata.uid if c.metadata else getattr(c, "metadata", None),
                "name": getattr(c.metadata, "name", None) if c.metadata else None,
                "status": (getattr(c.status, "phase", "") or "").upper() if c.status else "UNKNOWN",
                "flavor": getattr(getattr(c, "spec", None), "flavor", None),
                "version": getattr(getattr(c, "spec", None), "version", None),
            })
        except Exception as e:  # noqa: BLE001
            logger.warning("CCE no se normalizó: %s", e)
    return out


def _list_evs() -> list[dict]:
    from huaweicloudsdkevs.v2 import ListVolumesRequest
    resp = _safe(lambda: obs_client.client("evs").list_volumes(ListVolumesRequest(limit=1000)))
    out = []
    for v in getattr(resp, "volumes", None) or []:
        try:
            out.append({
                "type": "evs",
                "metric_type": None,
                "id": v.id,
                "name": getattr(v, "name", None) or v.id,
                "status": (getattr(v, "status", "") or "").upper(),
                "size": getattr(v, "size", None),
                "flavor": getattr(v, "volume_type", None),
            })
        except Exception as e:  # noqa: BLE001
            logger.warning("EVS %s no se normalizó: %s", getattr(v, "id", "?"), e)
    return out


def _list_dcs() -> list[dict]:
    from huaweicloudsdkdcs.v2 import ListInstancesRequest
    resp = _safe(lambda: obs_client.client("dcs").list_instances(ListInstancesRequest()))
    out = []
    for i in getattr(resp, "instances", None) or []:
        try:
            out.append({
                "type": "dcs",
                "metric_type": None,
                "id": i.instance_id,
                "name": getattr(i, "name", None),
                "status": (getattr(i, "status", "") or "").upper(),
                "engine": getattr(i, "engine", None),
                "flavor": getattr(i, "capacity", None),
            })
        except Exception as e:  # noqa: BLE001
            logger.warning("DCS no se normalizó: %s", e)
    return out


def _list_nat() -> list[dict]:
    from huaweicloudsdknat.v2 import ListNatGatewaysRequest
    resp = _safe(lambda: obs_client.client("nat").list_nat_gateways(ListNatGatewaysRequest()))
    out = []
    for n in getattr(resp, "nat_gateways", None) or []:
        try:
            out.append({
                "type": "nat",
                "metric_type": None,
                "id": n.id,
                "name": getattr(n, "name", None),
                "status": (getattr(n, "status", "") or "").upper(),
                "flavor": getattr(n, "spec", None),
            })
        except Exception as e:  # noqa: BLE001
            logger.warning("NAT %s no se normalizó: %s", getattr(n, "id", "?"), e)
    return out


_LISTERS = {
    "ecs": _list_ecs, "rds": _list_rds, "elb": _list_elb, "vpc": _list_vpc,
    "cce": _list_cce, "evs": _list_evs, "dcs": _list_dcs, "nat": _list_nat,
}


def list_resources(types: list[str] | None = None) -> list[dict]:
    """Inventario normalizado de recursos. `types` filtra; None = todos."""
    creds = require_creds()
    wanted = types or list(_LISTERS)
    out: list[dict] = []
    for t in wanted:
        if t not in _LISTERS:
            continue
        try:
            items = _LISTERS[t]()
        except ObsError:
            raise
        for r in items:
            r["region"] = creds.region
        out.extend(items)
    return out


# --- Inventario de TODA la cuenta vía RMS -----------------------------------
# RMS (Resource Management Service) lista todos los recursos de la región con
# tags, provider, type y region_id — es el "ver toda la cuenta" con filtros
# nativos por servicio/type, tag, región y nombre.

def list_all_resources(
    region_id: str | None = None,
    type: str | None = None,
    tags: list[str] | None = None,
    name: str | None = None,
    limit: int = 1000,
) -> list[dict]:
    """Inventario completo vía RMS. Pagina con marker hasta `limit`."""
    from huaweicloudsdkrms.v1 import ListAllResourcesRequest
    creds = require_creds()
    region_id = region_id or creds.region
    out: list[dict] = []
    marker = None
    while len(out) < limit:
        req = ListAllResourcesRequest(
            region_id=region_id,
            type=type,
            tags=tags or None,
            name=name or None,
            limit=min(200, limit - len(out)),
            marker=marker,
        )
        resp = _safe(lambda: obs_client.client("rms").list_all_resources(req))
        if resp is None:
            break
        for r in getattr(resp, "resources", None) or []:
            try:
                provider = getattr(r, "provider", None) or ""
                metric_type = provider if provider in _TYPE_NAMESPACE else None
                out.append({
                    "id": r.id,
                    "name": r.name,
                    "type": provider or r.type,  # clave friendly (ecs/rds/elb/cce/…)
                    "kind": r.type,  # tipo crudo de RMS (instances/buckets/…)
                    "provider": provider,
                    "metric_type": metric_type,
                    "region": r.region_id or region_id,
                    "tags": dict(getattr(r, "tags", None) or {}),
                    "status": (getattr(r, "provisioning_state", "") or "").upper() or None,
                    "source": "rms",
                })
            except Exception as e:  # noqa: BLE001
                logger.warning("RMS recurso no normalizado: %s", e)
        page_info = getattr(resp, "page_info", None)
        marker = getattr(page_info, "next_marker", None) if page_info else None
        if not marker:
            break
    return out


def list_all_tags() -> list[dict]:
    """Todas las tags de la cuenta (para el dropdown de filtro). Vía RMS."""
    from huaweicloudsdkrms.v1 import ListAllTagsRequest
    require_creds()
    out: list[dict] = []
    marker = None
    for _ in range(50):  # tope de seguridad
        req = ListAllTagsRequest(marker=marker, limit=200)
        resp = _safe(lambda: obs_client.client("rms").list_all_tags(req))
        if resp is None:
            break
        for t in getattr(resp, "tags", None) or []:
            try:
                out.append({
                    "key": getattr(t, "key", None),
                    "values": list(getattr(t, "values", None) or []),
                })
            except Exception as e:  # noqa: BLE001
                logger.warning("RMS tag no normalizada: %s", e)
        page_info = getattr(resp, "page_info", None)
        marker = getattr(page_info, "next_marker", None) if page_info else None
        if not marker:
            break
    return out


# --- Métricas (CloudEye / CES) ---------------------------------------------

def get_metric(
    namespace: str,
    metric_name: str,
    dim_key: str,
    dim_value: str,
    *,
    period: int = DEFAULT_PERIOD_SEC,
    window_min: int = DEFAULT_WINDOW_MIN,
    _from_ms: int | None = None,
    _to_ms: int | None = None,
    _filter: str = "average",
) -> dict:
    """Trae una serie de métricas de CES. Devuelve points + meta."""
    from huaweicloudsdkces.v1 import ShowMetricDataRequest
    to = _to_ms or int(time.time() * 1000)
    frm = _from_ms or (to - window_min * 60 * 1000)
    req = ShowMetricDataRequest(
        namespace=namespace,
        metric_name=metric_name,
        dim_0=f"{dim_key},{dim_value}",
        filter=_filter,
        period=str(period),
        _from=str(frm),
        to=str(to),
    )
    resp = _safe(lambda: obs_client.client("ces").show_metric_data(req))
    datapoints = getattr(resp, "datapoints", None) or []
    return {
        "namespace": namespace,
        "metric_name": metric_name,
        "dim": f"{dim_key},{dim_value}",
        "unit": (getattr(datapoints[0], "unit", "") if datapoints else ""),
        "points": [
            {
                "t": int(getattr(d, "timestamp", 0)),
                "avg": getattr(d, "average", None),
                "max": getattr(d, "max", None),
                "min": getattr(d, "min", None),
            }
            for d in datapoints
        ],
    }


def _discover_metrics(namespace: str, dim_key: str, dim_value: str) -> list[str]:
    """Lista los nombres de métricas CES realmente disponibles para un recurso.
    Usa list_metrics con dim_0 filtrado al recurso. Pagina con start."""
    from huaweicloudsdkces.v1 import ListMetricsRequest
    names: list[str] = []
    start = None
    for _ in range(20):  # tope de seguridad
        req = ListMetricsRequest(
            namespace=namespace,
            dim_0=f"{dim_key},{dim_value}",
            start=start,
            limit=100,
        )
        resp = _safe(lambda: obs_client.client("ces").list_metrics(req))
        if resp is None:
            break
        for mi in getattr(resp, "metrics", None) or []:
            name = getattr(mi, "metric_name", None)
            if name and name not in names:
                names.append(name)
        meta = getattr(resp, "meta_data", None)
        start = getattr(meta, "next_marker", None) if meta else None
        if not start:
            break
    return names


def resource_metrics(
    resource_type: str,
    resource_id: str,
    *,
    window_min: int = DEFAULT_WINDOW_MIN,
    period: int = DEFAULT_PERIOD_SEC,
) -> list[dict]:
    """Todas las métricas live de un recurso.

    Descubre dinámicamente las métricas CES disponibles para el recurso (vía
    list_metrics) en lugar de depender de nombres hardcodeados — así aparecen
    memoria, red, disco, etc. con los nombres reales de la cuenta/región. Si la
    discovery falla, cae a los specs conocidos. Ordena las conocidas primero.
    """
    namespace = _TYPE_NAMESPACE.get(resource_type)
    dim_key = _TYPE_DIM_KEY.get(resource_type)
    if not namespace or not dim_key:
        return []

    discovered = _discover_metrics(namespace, dim_key, resource_id)
    # Filtrar métricas que no aportan al dashboard. Las ECS burstables
    # (t3/t2/s6…) exponen métricas de crédito (cpu_credit, cpu_surplus_credit,
    # cpu_surplus_credit_usage…) que no sirven para monitoreo y rompen la
    # paridad de métricas entre instancias.
    discovered = [n for n in discovered if not _is_metric_ignored(n)]
    if not discovered:
        # fallback a specs conocidos si discovery no devuelve nada.
        discovered = [s.metric_name for s in metric_specs(resource_type)]

    # Ordenar: métricas conocidas (en el orden de los specs) primero, luego el resto.
    known_order = [s.metric_name for s in metric_specs(resource_type)]
    ordered = [n for n in known_order if n in discovered]
    ordered += [n for n in discovered if n not in known_order]

    # Período efectivo: si el pedido no es válido para CES, caer al más fino
    # válido que no supere el pedido (raw=1 para vista live).
    eff_period = period if period in _CES_PERIODS else 1

    now_ms = int(time.time() * 1000)
    out = []
    for name in ordered:
        label, unit = _LABEL_MAP.get(name, (_friendly_label(name), ""))
        m = get_metric(
            namespace, name, dim_key, resource_id,
            period=eff_period, window_min=window_min,
        )
        # Si el período fino no da puntos, reintentar con 300s (agregado 5 min).
        if not m["points"] and eff_period != 300:
            m = get_metric(
                namespace, name, dim_key, resource_id,
                period=300, window_min=window_min,
            )
        # Si sigue sin puntos, reintentar con filter=max (algunas métricas solo
        # exponen max).
        if not m["points"]:
            m_max = get_metric(
                namespace, name, dim_key, resource_id,
                period=300, window_min=window_min, _filter="max",
            )
            if m_max["points"]:
                m = m_max
        out.append({"label": label, "unit": unit or m["unit"], "fetched_at": now_ms, **m})
    return out


# --- Overview agregado para el dashboard ------------------------------------

def overview(window_min: int = DEFAULT_WINDOW_MIN) -> dict:
    """Snapshot de la cuenta para el dashboard: counts + estado + top métricas."""
    creds = require_creds()
    resources = list_resources()
    by_type: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for r in resources:
        by_type[r["type"]] = by_type.get(r["type"], 0) + 1
        st = r.get("status") or "UNKNOWN"
        by_status[st] = by_status.get(st, 0) + 1

    # Métricas agregadas de los primeros ECS (CPU avg de los últimos N min).
    ecs = [r for r in resources if r["type"] == "ecs"][:5]
    top_cpu = []
    for s in ecs:
        try:
            m = get_metric("SYS.ECS", "cpu_util", "instance_id", s["id"], window_min=window_min)
        except Exception:  # noqa: BLE001
            continue
        avg = _series_avg(m["points"])
        top_cpu.append({"id": s["id"], "name": s["name"], "cpu_avg": avg})

    return {
        "region": creds.region,
        "total": len(resources),
        "by_type": by_type,
        "by_status": by_status,
        "tagged_count": sum(1 for r in resources if r.get("tags")),
        "top_cpu": top_cpu,
        "window_min": window_min,
        "fetched_at": int(time.time() * 1000),
    }


def _series_avg(points: list[dict]) -> float | None:
    vals = [p["avg"] for p in points if p.get("avg") is not None]
    if not vals:
        return None
    return round(sum(vals) / len(vals), 2)


# --- Billing ECS (FinOps por instancia, desde catálogo de precios) -----------

import datetime as _dt  # noqa: E402


def _month_bounds_ms() -> tuple[int, int]:
    """(inicio de mes UTC → ahora) en ms."""
    now = _dt.datetime.now(_dt.timezone.utc)
    start = _dt.datetime(now.year, now.month, 1, tzinfo=_dt.timezone.utc)
    return int(start.timestamp() * 1000), int(now.timestamp() * 1000)


def _hours_in_month(now: _dt.datetime) -> float:
    import calendar as _cal
    return _cal.monthrange(now.year, now.month)[1] * 24.0


def _hours_on_range(instance_id: str, from_ms: int, to_ms: int, period: int = 300) -> float:
    """Horas encendida en [from,to] vía CES cpu_util (solo reporta si running)."""
    try:
        m = get_metric("SYS.ECS", "cpu_util", "instance_id", instance_id,
                       period=period, _from_ms=from_ms, _to_ms=to_ms, _filter="average")
    except Exception:  # noqa: BLE001
        return 0.0
    pts = [p for p in m["points"] if p.get("avg") is not None]
    return round(len(pts) * period / 3600.0, 2)


def _normalize_mode(cm: str | None) -> tuple[str, bool]:
    """metadata.charging_mode: '0' = postpaid (pay-per-use), '1' = prepaid (yearly/monthly)."""
    if cm == "0":
        return "pay_per_use", False
    if cm == "1":
        return "yearly_monthly", False
    return "pay_per_use", True


def _parse_created(created: str | None) -> _dt.datetime | None:
    if not created:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            d = _dt.datetime.strptime(created, fmt)
            if d.tzinfo is None:
                d = d.replace(tzinfo=_dt.timezone.utc)
            return d
        except ValueError:
            continue
    return None


def ecs_billing(instance: dict) -> dict:
    """Costo de una ECS desde el catálogo + CES (horas encendida este mes).

    `instance`: dict con id, flavor, region, created, charging_mode, status.
    """
    iid = instance.get("id")
    flavor = instance.get("flavor")
    region = instance.get("region")
    mode, inferred = _normalize_mode(instance.get("charging_mode"))
    prices = ecs_pricing.lookup_price(region, flavor)

    now = _dt.datetime.now(_dt.timezone.utc)
    frm_ms, to_ms = _month_bounds_ms()
    hours_elapsed = round((to_ms - frm_ms) / 3600000.0, 2)
    hours_total = _hours_in_month(now)
    hours_remaining = round(hours_total - hours_elapsed, 2)

    hours_on_month: float | None = None
    consumed_month: float | None = None
    projected_month: float | None = None
    total_since_creation: float | None = None
    unit_price: float | None = None
    unit_label = ""
    source = "none"

    if prices:
        if mode == "pay_per_use":
            unit_price = prices["ondemand_hourly"]
            unit_label = "hora"
        elif mode == "ri":
            unit_price = prices["ri_hourly"] or prices["ondemand_hourly"]
            unit_label = "hora RI"

    # --- BSS: horas y costo EXACTOS del mes (billing real) ---
    bss = bss_ecs_usage()
    bss_row = bss.get(iid) if bss else None
    if bss_row is not None and mode in ("pay_per_use", "ri"):
        hours_on_month = round(bss_row["usage_sec"] / 3600.0, 2)
        consumed_month = round(bss_row["amount"], 2)
        if bss_row["unit_price"]:
            unit_price = bss_row["unit_price"]
        if unit_price:
            projected_month = round(consumed_month + max(0, hours_remaining) * unit_price, 2)
        source = "bss"
    elif prices and mode in ("pay_per_use", "ri") and unit_price is not None:
        # Fallback CES 5-min (±5 min por ciclo)
        hours_on_month = _hours_on_range(iid, frm_ms, to_ms, period=300)
        consumed_month = round(hours_on_month * unit_price, 2)
        projected_month = round(consumed_month + max(0, hours_remaining) * unit_price, 2)
        total_since_creation = _lifetime_cost(iid, instance.get("created"), unit_price)
        source = "ces_estimate"
    elif prices and mode == "yearly_monthly":
        monthly_fee = prices["monthly"]
        unit_price = monthly_fee
        unit_label = "mes"
        consumed_month = monthly_fee
        projected_month = monthly_fee
        created_dt = _parse_created(instance.get("created"))
        if created_dt and monthly_fee:
            months = max(
                1,
                (now.year - created_dt.year) * 12 + (now.month - created_dt.month),
            )
            total_since_creation = round(months * monthly_fee, 2)
        source = "catalog"

    return {
        "id": iid,
        "name": instance.get("name"),
        "flavor": flavor,
        "region": region,
        "mode": mode,
        "mode_inferred": inferred,
        "status": instance.get("status"),
        "created": instance.get("created"),
        "prices_found": prices is not None,
        "resource_spec": prices.get("resource_spec") if prices else None,
        "unit_price": unit_price,
        "unit_label": unit_label,
        "hours_on_month": hours_on_month,
        "hours_elapsed_month": hours_elapsed,
        "hours_total_month": hours_total,
        "consumed_month": consumed_month,
        "projected_month": projected_month,
        "total_since_creation": total_since_creation,
        "source": source,
        "fetched_at": int(time.time() * 1000),
    }


def _lifetime_cost(iid: str | None, created: str | None, unit_price: float) -> float | None:
    """Costo desde creación = horas encendida desde created × unit. CES acota a
    ~30 días; si la ECS es más vieja, devolvemos None (no inventamos)."""
    created_dt = _parse_created(created)
    if not created_dt or not iid or not unit_price:
        return None
    now = _dt.datetime.now(_dt.timezone.utc)
    from_ms = int(created_dt.timestamp() * 1000)
    to_ms = int(now.timestamp() * 1000)
    if (to_ms - from_ms) > 30 * 24 * 3600 * 1000:
        return None  # fuera del rango práctico de CES
    hours = _hours_on_range(iid, from_ms, to_ms, period=3600)
    return round(hours * unit_price, 2)


# --- BSS Intl: horas y costo EXACTOS por recurso (billing real) -------------
_bss_cache: dict[str, Any] = {"key": None, "ts": 0.0, "data": None}
_BSS_CACHE_TTL = 300.0  # 5 min


def bss_ecs_usage(cycle: str | None = None) -> dict[str, dict] | None:
    """Mapa {resource_id: {usage_sec, amount, unit_price, name}} desde BSS Intl
    para el ciclo (mes YYYY-MM). None si BSS no disponible (sin SDK/permiso).
    Cacheado 5 min por ciclo. usage_measure_id=6 → segundos."""
    now = _dt.datetime.now(_dt.timezone.utc)
    cycle = cycle or now.strftime("%Y-%m")
    if _bss_cache["key"] == cycle and _bss_cache["data"] is not None \
            and time.time() - _bss_cache["ts"] < _BSS_CACHE_TTL:
        return _bss_cache["data"]
    try:
        from huaweicloudsdkbssintl.v2 import ListCustomerselfResourceRecordsRequest
        c = obs_client.bss_client()
        by_id: dict[str, dict] = {}
        off = 0
        for _ in range(50):  # tope 5000 records
            req = ListCustomerselfResourceRecordsRequest(
                cycle=cycle, cloud_service_type="hws.service.type.ec2",
                limit=100, offset=off,
            )
            resp = c.list_customerself_resource_records(req)
            page = getattr(resp, "fee_records", None) or []
            for r in page:
                rid = getattr(r, "resource_id", None)
                if not rid:
                    continue
                d = by_id.setdefault(rid, {"usage_sec": 0.0, "amount": 0.0, "unit_price": None, "name": None})
                d["usage_sec"] += float(getattr(r, "usage", 0) or 0)
                d["amount"] += float(getattr(r, "amount", 0) or 0)
                if d["unit_price"] is None and getattr(r, "unit_price", None):
                    d["unit_price"] = float(r.unit_price)
                if d["name"] is None and getattr(r, "resource_name", None):
                    d["name"] = r.resource_name
            if len(page) < 100:
                break
            off += 100
        _bss_cache.update(key=cycle, ts=time.time(), data=by_id)
        return by_id
    except ObsError:
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning("BSS ecs usage falló: %s", e)
        return None


_billing_cache: dict[str, Any] = {"ts": 0.0, "data": None}
_BILLING_CACHE_TTL = 45.0


def _row_billing(r: dict, frm_ms: int, to_ms: int, hours_elapsed: float,
                 hours_remaining: float, bss: dict | None) -> dict:
    """Costo de una ECS para la overview. BSS (exacto) primero; fallback CES."""
    mode, _ = _normalize_mode(r.get("charging_mode"))
    prices = ecs_pricing.lookup_price(r.get("region"), r.get("flavor"))
    spend = 0.0
    proj = 0.0
    hours_on: float | None = None
    estimated = False
    source = "none"

    bss_row = bss.get(r.get("id")) if bss else None
    if bss_row is not None and mode in ("pay_per_use", "ri"):
        hours_on = round(bss_row["usage_sec"] / 3600.0, 2)
        spend = bss_row["amount"]
        u = bss_row["unit_price"] or (prices["ondemand_hourly"] if prices else None)
        if u:
            proj = spend + max(0.0, hours_remaining) * u
        source = "bss"
    elif prices and mode in ("pay_per_use", "ri"):
        u = prices["ri_hourly"] or prices["ondemand_hourly"] if mode == "ri" else prices["ondemand_hourly"]
        if u:
            hours_on = _hours_on_range(r.get("id"), frm_ms, to_ms, period=300)
            if hours_on == 0.0 and (r.get("status") or "").upper() in ("ACTIVE", "RUNNING"):
                hours_on = hours_elapsed
                estimated = True
            spend = hours_on * u
            proj = spend + max(0.0, hours_remaining) * u
            source = "ces_estimate"
    elif prices and mode == "yearly_monthly" and prices["monthly"]:
        spend = prices["monthly"]
        proj = prices["monthly"]
        source = "catalog"

    return {
        "id": r.get("id"), "name": r.get("name"), "flavor": r.get("flavor"),
        "mode": mode, "spend_month": round(spend, 2), "projected_month": round(proj, 2),
        "hours_on_month": hours_on, "prices_found": prices is not None, "estimated": estimated,
        "source": source,
    }


def ecs_billing_overview() -> dict[str, Any]:
    """KPIs de flota ECS. BSS (exacto) si disponible; fallback CES (paralelo, cacheado)."""
    now_mono = time.time()
    if _billing_cache["data"] and now_mono - _billing_cache["ts"] < _BILLING_CACHE_TTL:
        return _billing_cache["data"]

    resources = list_resources()
    ecs = [r for r in resources if r.get("type") == "ecs"]
    now = _dt.datetime.now(_dt.timezone.utc)
    frm_ms, to_ms = _month_bounds_ms()
    hours_elapsed = round((to_ms - frm_ms) / 3600000.0, 2)
    hours_total = _hours_in_month(now)
    hours_remaining = round(hours_total - hours_elapsed, 2)

    bss = bss_ecs_usage()  # una sola llamada BSS para toda la flota (cacheada 5 min)

    from concurrent.futures import ThreadPoolExecutor
    rows: list[dict] = []
    if ecs:
        with ThreadPoolExecutor(max_workers=min(8, len(ecs))) as ex:
            futs = [ex.submit(_row_billing, r, frm_ms, to_ms, hours_elapsed, hours_remaining, bss) for r in ecs]
            rows = [f.result() for f in futs]

    by_mode: dict[str, dict[str, float]] = {}
    total_month = 0.0
    projected_month = 0.0
    priced = 0
    any_estimated = False
    source = "bss" if bss is not None else "ces_estimate"
    for row in rows:
        if row["prices_found"]:
            priced += 1
        if row["estimated"] or row["source"] == "ces_estimate":
            any_estimated = True
        total_month += row["spend_month"]
        projected_month += row["projected_month"]
        bm = by_mode.setdefault(row["mode"], {"count": 0, "spend": 0.0})
        bm["count"] += 1
        bm["spend"] = round(bm["spend"] + row["spend_month"], 2)

    rows.sort(key=lambda x: x["spend_month"], reverse=True)
    for v in by_mode.values():
        v["spend"] = round(v["spend"], 2)
    by_id = {r["id"]: r["spend_month"] for r in rows if r.get("id")}
    result = {
        "ecs_count": len(ecs),
        "priced_count": priced,
        "total_month": round(total_month, 2),
        "projected_month": round(projected_month, 2),
        "by_mode": by_mode,
        "by_id": by_id,
        "top_n": rows[:10],
        "hours_elapsed_month": hours_elapsed,
        "hours_total_month": hours_total,
        "estimated": any_estimated,
        "source": source,
        "fetched_at": int(time.time() * 1000),
    }
    _billing_cache["ts"] = now_mono
    _billing_cache["data"] = result
    return result
