"""
Servicio de observabilidad en tiempo real de Huawei Cloud.

Capa de alto nivel sobre `obs_client`: inventario de recursos (no solo listar,
también traer métricas live de CloudEye/CES), resumen de cuenta y overview
agregado para el dashboard.

Todas las funciones son síncronas (el SDK es síncrono); los endpoints de FastAPI
las envuelven en `run_in_executor` para no bloquear el event loop.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import ecs_pricing, obs_client
from .obs_client import ObsError, RegionCaida, require_creds
from .obs_regions import regiones_a_mirar

logger = logging.getLogger(__name__)

# --- Cache en disco para BSS Intl (meses cerrados son inmutables) -----------
_BSS_DISK_DIR = Path(__file__).resolve().parent.parent / "data" / "bss_cache"


def _bss_disk_get(key: str) -> Any | None:
    try:
        p = _BSS_DISK_DIR / f"{key}.json"
        if p.exists():
            with p.open("r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:  # noqa: BLE001
        logger.debug("bss disk get falló (%s): %s", key, e)
    return None


def _bss_disk_set(key: str, data: Any) -> None:
    try:
        _BSS_DISK_DIR.mkdir(parents=True, exist_ok=True)
        p = _BSS_DISK_DIR / f"{key}.json"
        with p.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        logger.debug("bss disk set falló (%s): %s", key, e)


def _is_closed_cycle(cycle: str) -> bool:
    """True si el ciclo YYYY-MM ya cerró (mes pasado o anterior)."""
    now = time.gmtime()
    try:
        y, m = int(cycle[:4]), int(cycle[5:7])
    except (ValueError, IndexError):
        return False
    return (y, m) < (now.tm_year, now.tm_mon)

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

# Namespace + dim key por tipo de recurso: viven en un módulo hoja para que
# obs_signals pueda usarlos sin importar este módulo (ver obs_metric_maps).
from .obs_metric_maps import _TYPE_DIM_KEY, _TYPE_NAMESPACE  # noqa: E402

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
        # Reintento sólo por DNS: el resolver de Docker descarta consultas bajo
        # el fan-out y eso no es un fallo del servicio ni de la región.
        return obs_client.con_reintento_dns(lambda: fn(*args, **kwargs))
    except RegionCaida as e:
        # El breaker de la región está abierto: mismo resultado que un timeout
        # (None), pero sin esperar los 30 s.
        logger.debug("Llamada SDK salteada: %s", e)
        return None
    except ObsError:
        raise
    except Exception as e:  # noqa: BLE001 — un servicio no debe tirar todo el inventario
        logger.warning("Llamada SDK falló: %s", e)
        if obs_client.es_error_de_red(e):
            # Un timeout no es "esta API no": es "esta región no contesta". Se
            # abre el breaker para que el resto de las llamadas a la región
            # corten en seco en vez de comerse su propio timeout.
            try:
                obs_client.marcar_region_caida(require_creds().region, e)
            except ObsError:
                pass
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


# Cache corto de list_resources, por (cuenta, regiones, tipos). TTL chico para
# que no quede stale entre navegaciones pero saque el trabajo duplicado.
#
# Y un lock por key, que es lo que evita la estampida: al abrir Ops el front
# dispara overview + billing + breakdown + resources a la vez, y los cuatro
# terminan acá. Con una sola región eran 8 llamadas al SDK por invocación y
# duplicarlas no se notaba; con el fan-out multi-región son 8 por región, así
# que cuatro invocaciones en paralelo eran ~200 llamadas simultáneas y el
# breakdown pasaba de 44s a colgarse. Ahora la primera hace el trabajo y las
# otras esperan y leen el cache.
_list_resources_cache: dict = {}
_LIST_RESOURCES_TTL = 20.0
_list_resources_locks: dict = {}
_list_resources_locks_guard = threading.Lock()


def _lock_de(cache_key) -> threading.Lock:
    with _list_resources_locks_guard:
        return _list_resources_locks.setdefault(cache_key, threading.Lock())


def _cache_de(cache_key) -> list[dict] | None:
    hit = _list_resources_cache.get(cache_key)
    if hit and time.time() - hit[0] < _LIST_RESOURCES_TTL:
        return hit[1]
    return None


def _podar_cache(ahora: float) -> None:
    """Saca las entradas vencidas. Sin esto el dict guarda para siempre una
    lista de recursos por cada (cuenta, regiones, tipos) que se haya pedido
    alguna vez — inútil, porque vencida no se sirve, pero ocupando memoria.

    A `_list_resources_locks` NO lo tocamos a propósito: un lock son ~48 bytes
    y su set de keys es el mismo que el del cache, pero sacarlo mientras otro
    thread está entre `_lock_de()` y `acquire()` le daría un objeto distinto
    para la misma key y romperíamos el single-flight. Cambiar una garantía de
    correctitud por unos kilobytes no vale.
    """
    for k, (ts, _) in list(_list_resources_cache.items()):
        if ahora - ts >= _LIST_RESOURCES_TTL:
            _list_resources_cache.pop(k, None)

# --- Multi-región -----------------------------------------------------------
# El inventario miraba SÓLO la región del login. Un cliente con recursos en tres
# regiones veía un tercio de su infra, y sus costos y detectores trabajaban sobre
# esa parte. No es una limitación: es una vista incompleta que parece completa.
#
def list_resources(types: list[str] | None = None,
                   regiones: list[str] | None = None) -> list[dict]:
    """Inventario normalizado de recursos. `types` filtra; None = todos.

    Los 8 listers (ecs/rds/elb/vpc/cce/evs/dcs/nat) corren en paralelo con
    ThreadPoolExecutor, y desde que hay multi-región el fan-out es por (región,
    lister). Cacheado 20s por (cuenta, regiones, tipos) para no refetchar cuando
    gather_snapshot lo llama dos veces en el mismo snapshot.

    `regiones` fuerza cuáles mirar; si no, se resuelve con `obs_regions.regiones_a_mirar`.
    """
    from . import credentials

    # `require_creds` valida (sin creds del usuario esto no lista nada) y
    # `resolve_creds` da el objeto del contexto, que es el que se re-publica en
    # cada worker con la región cambiada.
    require_creds()
    creds = credentials.resolve_creds()
    wanted = types or list(_LISTERS)
    wanted = [t for t in wanted if t in _LISTERS]
    a_mirar = regiones_a_mirar(regiones)
    # La huella de cuenta va en la key. Sin ella, dos usuarios en la misma región
    # comparten inventario durante el TTL: el primero que lista le sirve SUS
    # recursos al siguiente. Mismo bug que ya apareció en el cache de project_id
    # y en los de billing.
    cache_key = (obs_client.account_fingerprint(), tuple(a_mirar), tuple(sorted(wanted)))
    hit = _cache_de(cache_key)
    if hit is not None:
        return hit
    _podar_cache(time.time())

    with _lock_de(cache_key):
        # Otro thread pudo haber hecho el fan-out mientras esperábamos el lock.
        hit = _cache_de(cache_key)
        if hit is not None:
            return hit
        return _fan_out(creds, a_mirar, wanted, cache_key)


def _fan_out(creds, a_mirar: list[str], wanted: list[str], cache_key) -> list[dict]:
    """El fan-out propiamente dicho. Se llama con el lock de `cache_key` tomado."""
    from concurrent.futures import ThreadPoolExecutor

    from . import credentials

    # Un job por (región, lister), todos en paralelo. Los listers no saben nada
    # de esto: cada worker corre con las credenciales apuntando a SU región y
    # obs_client construye el cliente regional solo.
    jobs = [
        (region, tipo, credentials.bind_creds(_LISTERS[tipo],
                                              credentials.con_region(creds, region)))
        for region in a_mirar
        for tipo in wanted
    ]
    out: list[dict] = []
    fallos_por_region: dict[str, int] = {}
    cuenta = cache_key[0]

    def _correr(region, fn):
        # Los listers pasan por `_safe`, que ante un timeout devuelve [] y abre
        # el breaker de la región. Acá se distingue "no hay nada" de "no
        # contestó": si la región quedó marcada como caída y el lister volvió
        # vacío, es un fallo. Y si ya estaba caída antes de arrancar, ni se lo
        # llama: era esperar otro timeout para llegar al mismo [].
        if obs_client.region_caida(region, cuenta):
            raise RegionCaida(region)
        items = fn()
        if not items and obs_client.region_caida(region, cuenta):
            raise RegionCaida(region)
        return items

    with ThreadPoolExecutor(max_workers=min(16, len(jobs) or 1)) as ex:
        futs = {ex.submit(_correr, region, fn): (region, tipo) for region, tipo, fn in jobs}
        for fut in futs:
            region, tipo = futs[fut]
            try:
                items = fut.result()
            except Exception as e:  # noqa: BLE001
                # Un lister que falla no tira el inventario entero. Con varias
                # regiones esto importa más: una región sin habilitar hace fallar
                # sus 8 listers y no puede llevarse puestas a las demás.
                fallos_por_region[region] = fallos_por_region.get(region, 0) + 1
                logger.debug("list_resources: %s en %s falló: %s", tipo, region, e)
                continue
            for r in items:
                r["region"] = region
            out.extend(items)

    if fallos_por_region:
        logger.info("list_resources: listers fallados por región: %s", fallos_por_region)
    if not out and len(fallos_por_region) == len(a_mirar) and a_mirar:
        # Todas las regiones fallaron: eso no es "no hay recursos", es un
        # problema de credenciales o de red, y el usuario tiene que saberlo.
        raise ObsError(
            "No se pudo listar ninguna región de la cuenta. Revisá las credenciales "
            f"y los permisos (regiones intentadas: {', '.join(a_mirar)})."
        )

    _list_resources_cache[cache_key] = (time.time(), out)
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
        try:
            resp = obs_client.client("rms").list_all_resources(req)
        except ObsError:
            raise
        except Exception as e:  # noqa: BLE001
            # Una tabla vacía y "RMS no contestó" se veían igual: el modo "Toda
            # la cuenta" mostraba cero recursos sin decir por qué. Si falla la
            # primera página no hay nada que mostrar → que se vea el motivo. Si
            # ya trajimos algo, devolvemos lo parcial y lo dejamos en el log.
            logger.warning("RMS list_all_resources falló (traídos %d): %s", len(out), e)
            if not out:
                raise ObsError(
                    "RMS no respondió el inventario de la cuenta. Puede ser permisos "
                    f"(rms:resources:list) o que el servicio no esté habilitado. Detalle: {e}"
                ) from e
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
        resp = _safe(lambda req=req: obs_client.client("rms").list_all_tags(req))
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
        resp = _safe(lambda req=req: obs_client.client("ces").list_metrics(req))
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
    from concurrent.futures import ThreadPoolExecutor

    from . import credentials

    creds = require_creds()
    a_mirar = regiones_a_mirar(None)
    resources = list_resources(regiones=a_mirar)
    by_type: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for r in resources:
        by_type[r["type"]] = by_type.get(r["type"], 0) + 1
        st = r.get("status") or "UNKNOWN"
        by_status[st] = by_status.get(st, 0) + 1

    # Métricas agregadas de los primeros ECS (CPU avg de los últimos N min).
    # En paralelo: antes 5 llamadas secuenciales a CloudEye.
    ecs = [r for r in resources if r["type"] == "ecs"][:5]
    top_cpu = []

    def _cpu(s):
        try:
            m = get_metric("SYS.ECS", "cpu_util", "instance_id", s["id"], window_min=window_min)
            return {"id": s["id"], "name": s["name"], "cpu_avg": _series_avg(m["points"])}
        except Exception:  # noqa: BLE001
            return None

    if ecs:
        with ThreadPoolExecutor(max_workers=min(5, len(ecs))) as ex:
            # Cada uno en SU región: CloudEye es regional.
            futs = [ex.submit(credentials.en_region(_cpu, s.get("region")), s) for s in ecs]
            for f in futs:
                r = f.result()
                if r is not None:
                    top_cpu.append(r)

    return {
        # `region` (la del login) queda por compatibilidad; `regiones` es lo que
        # realmente se miró — el header dice "3 regiones" o el nombre si es una.
        "region": creds.region,
        "regiones": a_mirar,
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



# --- Re-exports del split (facade perezoso) --------------------------------
# Billing y signals se extrajeron a obs_billing.py / obs_signals.py por tamaño y
# se re-exportan acá para preservar la API pública (observability_service.X).
#
# La resolución es PEREZOSA a propósito. Con `from .obs_billing import (...)` acá
# abajo el import era circular: obs_billing importa este módulo, así que la
# cadena sólo resolvía si arrancaba por observability_service. Importar
# obs_billing primero (o un test que lo hiciera) tiraba "partially initialized
# module". Con __getattr__ (PEP 562) este módulo ya no importa a los otros en
# tiempo de import: sólo cuando alguien pide el atributo, y el resultado queda
# cacheado en globals().
_FACADE: dict[str, str] = {
    "bss_cycle_breakdown": "obs_billing",
    "bss_daily_breakdown": "obs_billing",
    "bss_ecs_usage": "obs_billing",
    "billing_history": "obs_billing",
    "billing_overview": "obs_billing",
    "ecs_billing": "obs_billing",
    "ecs_billing_history": "obs_billing",
    "ecs_billing_overview": "obs_billing",
    "ecs_resource_history": "obs_billing",
    "prewarm_bss_cache": "obs_billing",
    "cts_recent_events": "obs_signals",
    "cts_tracker_status": "obs_signals",
    "elb_traffic_signals": "obs_signals",
    "elb_without_backends": "obs_signals",
    "evs_unused_volumes": "obs_signals",
    "health_signals": "obs_signals",
    "iam_disabled_users": "obs_signals",
    "list_security_groups": "obs_signals",
}


def __getattr__(name: str):
    module_name = _FACADE.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(f".{module_name}", __package__), name)
    globals()[name] = value  # cachea: la próxima vez no pasa por __getattr__
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_FACADE))
