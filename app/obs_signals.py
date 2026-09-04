"""Señales de salud y seguridad de Huawei Cloud.

Extraído de observability_service.py (split por tamaño). Funciones:
security groups abiertos, tráfico ELB (5xx/CPS), eventos CTS recientes y
health_signals agregadas por recurso.

Síncrono (el SDK lo es); los endpoints de FastAPI lo envuelven en executor.
"""
from __future__ import annotations

import logging
import time

from . import credentials
from . import obs_client
from .obs_client import ObsError, require_creds
from .observability_service import (
    _safe,
    list_resources,
    get_metric,
    _is_closed_cycle,
    # `health_signals._pull` las usaba sin importarlas: cada worker moría con
    # NameError, el error se tragaba en el `except` a nivel debug y la función
    # devolvía [] siempre. Los detectores de disco lleno / CPU alta nunca vieron
    # una sola señal.
    _TYPE_NAMESPACE,
    _TYPE_DIM_KEY,
)

logger = logging.getLogger(__name__)

def list_security_groups(limit: int = 500) -> list[dict]:
    """Inventario de security groups + reglas (VPC). Normalizado para detectores.
    Cada regla: {id, direction, protocol, port_min, port_max, remote_ip_prefix,
    remote_group_id}. Pagina con marker hasta `limit`."""
    from huaweicloudsdkvpc.v2 import ListSecurityGroupsRequest
    require_creds()
    out: list[dict] = []
    marker = None
    for _ in range(50):  # tope de seguridad
        req = ListSecurityGroupsRequest(limit=min(100, limit - len(out)), marker=marker)
        resp = _safe(lambda: obs_client.client("vpc").list_security_groups(req))
        if resp is None:
            break
        for sg in getattr(resp, "security_groups", None) or []:
            try:
                rules = []
                for r in getattr(sg, "security_group_rules", None) or []:
                    rules.append({
                        "id": getattr(r, "id", None),
                        "direction": getattr(r, "direction", None),  # ingress | egress
                        "protocol": getattr(r, "protocol", None),
                        "port_min": getattr(r, "port_range_min", None),
                        "port_max": getattr(r, "port_range_max", None),
                        "remote_ip_prefix": getattr(r, "remote_ip_prefix", None),
                        "remote_group_id": getattr(r, "remote_group_id", None),
                    })
                out.append({
                    "id": sg.id, "name": sg.name, "vpc_id": getattr(sg, "vpc_id", None),
                    "rules": rules,
                })
            except Exception as e:  # noqa: BLE001
                logger.warning("SG %s no normalizado: %s", getattr(sg, "id", "?"), e)
        page_info = getattr(resp, "page_info", None)
        marker = getattr(page_info, "next_marker", None) if page_info else None
        if not marker or len(out) >= limit:
            break
    return out


def elb_traffic_signals(window_min: int = 15, max_elbs: int = 10) -> list[dict]:
    """Señales de tráfico de los primeros `max_elbs` ELB (CES, última ventana):
    http_2xx, http_5xx (sumados), cps_max y concurrent_max. Para detectores de
    spike de 5xx / CPS (posible ataque o app caída)."""
    try:
        elbs = list_resources(["elb"])[:max_elbs]
    except ObsError:
        return []
    now_ms = int(time.time() * 1000)
    frm = now_ms - window_min * 60 * 1000
    out = []
    for lb in elbs:
        lid = lb.get("id")
        if not lid:
            continue
        sig = {"id": lid, "name": lb.get("name"), "http_2xx": 0, "http_5xx": 0,
               "cps_max": None, "conn_max": None}
        for metric_name, key, agg in (
            ("l7_http_2xx", "http_2xx", "sum"),
            ("l7_http_5xx", "http_5xx", "sum"),
            ("m1_cps", "cps_max", "max"),
            ("m1_concurrent_connection", "conn_max", "max"),
        ):
            try:
                m = get_metric("SYS.ELB", metric_name, "loadbalancer_id", lid,
                               period=300, _from_ms=frm, _to_ms=now_ms,
                               _filter="max" if agg == "max" else "average")
            except Exception:  # noqa: BLE001
                continue
            pts = [p for p in m["points"] if p.get("avg") is not None or p.get("max") is not None]
            if not pts:
                continue
            if agg == "sum":
                sig[key] = round(sum((p.get("avg") or 0) for p in pts), 2)
            else:
                sig[key] = round(max((p.get("max") or p.get("avg") or 0) for p in pts), 2)
        out.append(sig)
    return out


def cts_recent_events(window_min: int = 60, limit: int = 200) -> dict:
    """Eventos de auditoría CTS de la última ventana. Devuelve {events, ips} con
    source_ip, user, trace_name, code, trace_rating (normal/warning/incident),
    service_type, time. Para detectores de IP rara + incidentes. None si CTS no
    disponible."""
    from huaweicloudsdkcts.v3 import ListTracesRequest
    require_creds()
    now_ms = int(time.time() * 1000)
    frm = now_ms - window_min * 60 * 1000
    events: list[dict] = []
    ips: list[str] = []
    next_marker = None
    for _ in range(10):  # pagina hasta `limit`
        req = ListTracesRequest(
            trace_type="system", _from=frm, to=now_ms,
            limit=min(200, limit - len(events)), next=next_marker,
        )
        resp = _safe(lambda: obs_client.client("cts").list_traces(req))
        if resp is None:
            break
        for t in getattr(resp, "traces", None) or []:
            try:
                ip = getattr(t, "source_ip", None)
                ev = {
                    "trace_name": getattr(t, "trace_name", None),
                    "source_ip": ip,
                    "user": getattr(t, "user", None),
                    "code": getattr(t, "code", None),
                    "trace_rating": getattr(t, "trace_rating", None),  # normal|warning|incident
                    "service_type": getattr(t, "service_type", None),
                    "time": getattr(t, "time", None),
                }
                events.append(ev)
                if ip and ip not in ips:
                    ips.append(ip)
            except Exception as e:  # noqa: BLE001
                logger.debug("CTS trace no normalizada: %s", e)
        meta = getattr(resp, "meta_data", None)
        next_marker = getattr(meta, "next_marker", None) if meta else None
        if not next_marker or len(events) >= limit:
            break
    return {"events": events, "ips": ips, "window_min": window_min,
            "fetched_at": now_ms}


def health_signals(window_min: int = 15, max_per_type: int = 20) -> list[dict]:
    """Señales de utilización de recursos (CES, última ventana) para detectores
    de disk-full / CPU alto. Cubre ECS (disk_util_inband, cpu_util), RDS
    (disk_util, cpu_util) y CCE (cpu_usage_rate). Cap por tipo para acotar
    llamadas CES. Paralelo por recurso."""
    from concurrent.futures import ThreadPoolExecutor
    try:
        resources = list_resources()
    except ObsError:
        return []
    now_ms = int(time.time() * 1000)

    def _pull(rtype: str, r: dict, metrics: list[tuple[str, str]]) -> dict | None:
        namespace = _TYPE_NAMESPACE.get(rtype)
        dim_key = _TYPE_DIM_KEY.get(rtype)
        rid = r.get("id")
        if not namespace or not dim_key or not rid:
            return None
        sig = {"type": rtype, "id": rid, "name": r.get("name")}
        for metric_name, key in metrics:
            try:
                m = get_metric(namespace, metric_name, dim_key, rid,
                               period=300, window_min=window_min)
            except Exception:  # noqa: BLE001
                continue
            pts = [p for p in m["points"] if p.get("avg") is not None]
            if pts:
                sig[key] = round(sum(p["avg"] for p in pts) / len(pts), 2)
        return sig if len(sig) > 3 else None

    jobs: list[tuple[str, dict, list]] = []
    for rtype, metrics in (
        ("ecs", [("disk_util_inband", "disk_pct"), ("cpu_util", "cpu_pct")]),
        ("rds", [("disk_util", "disk_pct"), ("cpu_util", "cpu_pct")]),
        ("cce", [("cpu_usage_rate", "cpu_pct")]),
    ):
        items = [r for r in resources if r.get("type") == rtype][:max_per_type]
        for r in items:
            jobs.append((rtype, r, metrics))

    out: list[dict] = []
    if jobs:
        with ThreadPoolExecutor(max_workers=min(10, len(jobs))) as ex:
            _pull_ctx = credentials.bind_creds(_pull)
            futs = [ex.submit(_pull_ctx, rt, r, ms) for (rt, r, ms) in jobs]
            for f in futs:
                try:
                    res = f.result()
                    if res:
                        out.append(res)
                except Exception as e:  # noqa: BLE001
                    logger.debug("health signal falló: %s", e)
    return out




# --- Detectores adicionales: EVS/ELB/CTS/IAM (2026-09-04) -------------------
def evs_unused_volumes() -> list[dict]:
    """EVS volumes available sin attachments (creados y nunca usados, o
    olvidados tras borrar la instancia). Costo ocioso + hygiene."""
    from huaweicloudsdkevs.v2 import ListVolumesRequest
    try:
        resp = _safe(lambda: obs_client.client("evs").list_volumes(ListVolumesRequest(limit=1000)))
    except ObsError:
        return []
    out: list[dict] = []
    for v in getattr(resp, "volumes", None) or []:
        attachments = getattr(v, "attachments", None) or []
        status = (getattr(v, "status", "") or "").upper()
        if status == "AVAILABLE" and not attachments:
            out.append({
                "id": v.id,
                "name": getattr(v, "name", None) or v.id,
                "size_gb": getattr(v, "size", None),
                "volume_type": getattr(v, "volume_type", None),
            })
    return out


def elb_without_backends() -> list[dict]:
    """Load balancers sin pools/members (IP pública asignada pero sin backends
    → tráfico cae al vacío, costo ocioso, posible misconfig)."""
    from huaweicloudsdkelb.v3 import ListPoolsRequest, ListLoadBalancersRequest
    cli = obs_client.client("elb")
    try:
        pools_resp = _safe(lambda: cli.list_pools(ListPoolsRequest()))
    except ObsError:
        return []
    # LBs que tienen al menos un pool con ≥1 member.
    lb_with_backends: set[str] = set()
    for p in getattr(pools_resp, "pools", None) or []:
        members = getattr(p, "members", None) or []
        if not members:
            continue
        for lbref in getattr(p, "loadbalancers", None) or []:
            lid = getattr(lbref, "id", None)
            if lid:
                lb_with_backends.add(lid)
    try:
        lbs_resp = _safe(lambda: cli.list_load_balancers(ListLoadBalancersRequest()))
    except ObsError:
        return []
    out: list[dict] = []
    for lb in getattr(lbs_resp, "loadbalancers", None) or []:
        if lb.id in lb_with_backends:
            continue
        out.append({
            "id": lb.id,
            "name": getattr(lb, "name", None) or lb.id,
            "ip": getattr(lb, "vip_address", None),
            "status": (getattr(lb, "provisioning_status", "") or "").upper(),
        })
    return out


def cts_tracker_status() -> dict:
    """Estado del tracker de CTS. Si no hay tracker o está deshabilitado →
    auditoría de la cuenta ciega (no se registran eventos de management)."""
    try:
        from huaweicloudsdkcts.v3 import ListTrackersRequest
    except ImportError:
        logger.debug("CTS SDK no instalado — cts_tracker_status no disponible")
        return {"available": False, "trackers": [], "error": "sdk_missing"}
    try:
        resp = _safe(lambda: obs_client.client("cts").list_trackers(ListTrackersRequest()))
    except ObsError:
        return {"available": False, "trackers": [], "error": "api_error"}
    trackers = []
    for t in getattr(resp, "trackers", None) or []:
        trackers.append({
            "id": getattr(t, "id", None),
            "name": getattr(t, "tracker_name", None) or getattr(t, "id", None),
            "status": (getattr(t, "status", "") or "").lower(),
            "bucket": getattr(getattr(t, "obs_info", None), "bucket_name", None),
        })
    return {"available": bool(trackers), "trackers": trackers}


def iam_disabled_users() -> list[dict]:
    """IAM users con enabled=False (dados de baja lógica pero no eliminados).
    Proxy de inactividad: IAM no expone last_login vía ListUsers."""
    from huaweicloudsdkiam.v3 import KeystoneListUsersRequest
    try:
        resp = _safe(lambda: obs_client.client("iam").keystone_list_users(KeystoneListUsersRequest()))
    except ObsError:
        return []
    out: list[dict] = []
    for u in getattr(resp, "users", None) or []:
        if not getattr(u, "enabled", True):
            out.append({
                "id": getattr(u, "id", None),
                "name": getattr(u, "name", None),
                "pwd_status": getattr(u, "pwd_status", None),
                "password_expires_at": getattr(u, "password_expires_at", None),
            })
    return out
