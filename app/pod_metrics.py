"""Fuente de métricas de pods: Prometheus del cluster (kube-state-metrics + cAdvisor).

Por qué Prometheus y no CES: CES expone CCE a nivel **cluster**
(`SYS.CCE/cpu_usage_rate` con dimensión `cluster_id`) — no hay granularidad de
pod, así que no sirve para repartir. Los datos por pod viven en el Prometheus
del cluster, o en el endpoint compatible-Prometheus de AOM. Este módulo habla
PromQL contra una URL configurable, así sirve para las dos.

Qué se pide (6 consultas, no una por pod):
  - nivel de CPU/RAM pedido y usado: `avg_over_time(...[ventana])` instantánea
  - horas de vida del pod y del nodo: un `query_range` con step propio, contando
    puntos. Hace falta porque un pod que vivió 3 h de un día no paga 24, y el
    promedio solo no dice cuánto tiempo existió.

El step se elige para que ninguna serie pase de `_MAX_PUNTOS` muestras: con
ventanas largas Prometheus rechaza el rango si el step es muy chico.

Módulo hoja: sólo httpx. No sabe nada de precios ni de Huawei.
"""
from __future__ import annotations

import logging
import os
from typing import Any

import httpx

from .pod_costing import MuestraPod

logger = logging.getLogger(__name__)

_TIMEOUT = float(os.getenv("POD_METRICS_TIMEOUT", "30"))
_MAX_PUNTOS = 1000
_BYTES_EN_GB = 1024.0 ** 3


class PodMetricsError(RuntimeError):
    """No se pudo hablar con Prometheus, o contestó algo que no se entiende."""


def prometheus_url() -> str:
    """URL base del Prometheus del cluster (sin /api/v1).

    `POD_METRICS_PROM_URL` primero; `PROMETHEUS_URL` como alias porque es el
    nombre que la gente ya tiene en el entorno.
    """
    url = (os.getenv("POD_METRICS_PROM_URL") or os.getenv("PROMETHEUS_URL") or "").strip()
    if not url:
        raise PodMetricsError(
            "Falta POD_METRICS_PROM_URL: el costo por pod necesita el Prometheus "
            "del cluster (kube-state-metrics + cAdvisor) o el endpoint "
            "compatible-Prometheus de AOM.")
    return url.rstrip("/")


def _headers() -> dict[str, str]:
    """Auth opcional. AOM y los Prometheus detrás de un proxy piden un token."""
    token = os.getenv("POD_METRICS_PROM_TOKEN", "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _pedir(path: str, params: dict[str, Any]) -> list[dict]:
    url = f"{prometheus_url()}/api/v1/{path}"
    try:
        r = httpx.get(url, params=params, headers=_headers(), timeout=_TIMEOUT)
    except httpx.HTTPError as e:
        raise PodMetricsError(f"Prometheus no responde ({path}): {e}") from e
    if r.status_code != 200:
        # El cuerpo de Prometheus trae el PromQL que falló; sirve y no es secreto.
        raise PodMetricsError(f"Prometheus devolvió {r.status_code} en {path}: {r.text[:200]}")
    try:
        cuerpo = r.json()
    except ValueError as e:
        raise PodMetricsError(f"Prometheus devolvió algo que no es JSON en {path}") from e
    if cuerpo.get("status") != "success":
        raise PodMetricsError(f"Prometheus: {cuerpo.get('error') or 'consulta rechazada'}")
    return cuerpo.get("data", {}).get("result", []) or []


def _instantanea(promql: str) -> dict[tuple, float]:
    """Consulta instantánea → {tupla de labels ordenada: valor}."""
    out: dict[tuple, float] = {}
    for serie in _pedir("query", {"query": promql}):
        etiquetas = tuple(sorted((serie.get("metric") or {}).items()))
        valor = (serie.get("value") or [None, None])[1]
        try:
            out[etiquetas] = float(valor)
        except (TypeError, ValueError):
            continue
    return out


def _paso(ventana_horas: float) -> int:
    """Step en segundos para que una serie no pase de `_MAX_PUNTOS` puntos."""
    return max(60, int(ventana_horas * 3600 / _MAX_PUNTOS) + 1)


def _horas_presente(promql: str, ventana_horas: float, clave: str) -> dict[str, float]:
    """Horas que cada serie estuvo presente en la ventana, contando puntos.

    No usa `avg_over_time`: un gauge ausente no vale 0, simplemente no tiene
    muestra, así que el promedio no dice nada del tiempo de vida.
    """
    import time as _t

    paso = _paso(ventana_horas)
    fin = _t.time()
    datos = _pedir("query_range", {
        "query": promql, "start": fin - ventana_horas * 3600, "end": fin, "step": paso,
    })
    out: dict[str, float] = {}
    for serie in datos:
        nombre = (serie.get("metric") or {}).get(clave)
        if not nombre:
            continue
        puntos = len(serie.get("values") or [])
        horas = min(puntos * paso / 3600.0, ventana_horas)
        out[nombre] = max(out.get(nombre, 0.0), horas)
    return out


def _por_pod(datos: dict[tuple, float], escala: float = 1.0) -> dict[tuple[str, str], float]:
    """{(namespace, pod): valor}. Suma los contenedores del mismo pod."""
    out: dict[tuple[str, str], float] = {}
    for etiquetas, valor in datos.items():
        d = dict(etiquetas)
        ns, pod = d.get("namespace"), d.get("pod")
        if not ns or not pod:
            continue
        out[(ns, pod)] = out.get((ns, pod), 0.0) + valor * escala
    return out


# PromQL. `container!=""` saca el contenedor `POD` de la infra y los roll-ups del
# cgroup padre, que si no cuentan doble el uso del pod.
_Q_CPU_REQ = ('sum by (namespace, pod) (avg_over_time('
              'kube_pod_container_resource_requests{{resource="cpu"}}[{v}]))')
_Q_RAM_REQ = ('sum by (namespace, pod) (avg_over_time('
              'kube_pod_container_resource_requests{{resource="memory"}}[{v}]))')
_Q_CPU_USO = ('sum by (namespace, pod) (avg_over_time('
              'rate(container_cpu_usage_seconds_total{{container!=""}}[5m])[{v}:]))')
_Q_RAM_USO = ('sum by (namespace, pod) (avg_over_time('
              'container_memory_working_set_bytes{{container!=""}}[{v}]))')
_Q_POD_NODO = 'max by (namespace, pod, node) (kube_pod_info)'
_Q_POD_VIVO = 'max by (pod) (kube_pod_info)'
_Q_NODO_VIVO = 'max by (node) (kube_node_info)'
_Q_NODO_CAP = ('max by (node) (kube_node_status_capacity{{resource="{rec}"}})')
_Q_NODO_FLAVOR = ('max by (node, label_node_kubernetes_io_instance_type) '
                  '(kube_node_labels)')


def _ventana(horas: float) -> str:
    """Duración en el formato de Prometheus. Minutos para ventanas cortas."""
    if horas < 1:
        return f"{max(1, int(horas * 60))}m"
    return f"{int(horas)}h" if float(horas).is_integer() else f"{int(horas * 60)}m"


def muestras(ventana_horas: float = 24.0) -> tuple[list[MuestraPod], dict[str, dict]]:
    """Lee Prometheus y devuelve (muestras de pods, info cruda de nodos).

    La info de nodos trae `vcpus`, `ram_gb`, `hours` y `flavor` si el cluster
    publica la label `node.kubernetes.io/instance-type`. El flavor puede venir
    vacío: quien orqueste lo resuelve por CCE.
    """
    if ventana_horas <= 0:
        raise ValueError("ventana_horas tiene que ser > 0")
    v = _ventana(ventana_horas)

    pod_nodo = {}
    for etiquetas in _instantanea(_Q_POD_NODO):
        d = dict(etiquetas)
        if d.get("namespace") and d.get("pod") and d.get("node"):
            pod_nodo[(d["namespace"], d["pod"])] = d["node"]

    cpu_req = _por_pod(_instantanea(_Q_CPU_REQ.format(v=v)))
    ram_req = _por_pod(_instantanea(_Q_RAM_REQ.format(v=v)), 1.0 / _BYTES_EN_GB)
    cpu_uso = _por_pod(_instantanea(_Q_CPU_USO.format(v=v)))
    ram_uso = _por_pod(_instantanea(_Q_RAM_USO.format(v=v)), 1.0 / _BYTES_EN_GB)
    horas_pod = _horas_presente(_Q_POD_VIVO, ventana_horas, "pod")

    out: list[MuestraPod] = []
    for (ns, pod), nodo in sorted(pod_nodo.items()):
        out.append(MuestraPod(
            namespace=ns, pod=pod, node=nodo,
            horas=horas_pod.get(pod, ventana_horas),
            cpu_request=cpu_req.get((ns, pod), 0.0),
            cpu_usage=cpu_uso.get((ns, pod), 0.0),
            ram_request_gb=ram_req.get((ns, pod), 0.0),
            ram_usage_gb=ram_uso.get((ns, pod), 0.0),
        ))

    cap_cpu = {dict(k).get("node"): val
               for k, val in _instantanea(_Q_NODO_CAP.format(rec="cpu")).items()}
    cap_ram = {dict(k).get("node"): val
               for k, val in _instantanea(_Q_NODO_CAP.format(rec="memory")).items()}
    horas_nodo = _horas_presente(_Q_NODO_VIVO, ventana_horas, "node")
    flavores = {}
    for etiquetas in _instantanea(_Q_NODO_FLAVOR):
        d = dict(etiquetas)
        flavor = d.get("label_node_kubernetes_io_instance_type")
        if d.get("node") and flavor:
            flavores[d["node"]] = flavor

    nodos: dict[str, dict] = {}
    for nombre in set(cap_cpu) | set(horas_nodo) | set(flavores):
        if not nombre:
            continue
        nodos[nombre] = {
            "vcpus": int(cap_cpu.get(nombre) or 0),
            "ram_gb": (cap_ram.get(nombre) or 0.0) / _BYTES_EN_GB,
            "hours": horas_nodo.get(nombre, ventana_horas),
            "flavor": flavores.get(nombre),
        }
    logger.info("pod_metrics: %d pods, %d nodos en una ventana de %s",
                len(out), len(nodos), v)
    return out, nodos
