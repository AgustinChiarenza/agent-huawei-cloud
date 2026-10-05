"""Orquesta el costo por pod: métricas del cluster + precios de Huawei.

Junta las tres piezas:
  - `pod_metrics`: qué pidió y qué usó cada pod, y cuántas horas vivió.
  - `flavor_resolver` + `ecs_pricing`: vCPU, RAM y $/h de cada flavor de nodo.
  - `pod_costing`: parte el precio del nodo y reparte.

El flavor del nodo sale de la label `node.kubernetes.io/instance-type` que CCE
publica vía kube-state-metrics. Si falta, se busca por CCE (`list_nodes`), que
además da el `serverId` de la ECS — el id con el que después se puede cruzar
contra la factura real de BSS.

Lo que NO hace todavía: reconciliar contra BSS. El costo del nodo acá es el
precio de lista del catálogo (`ONDEMAND`), no lo efectivamente facturado. En
esta cuenta hay descuentos reales (EVS facturó 7.05 contra 32.42 de lista), así
que el total de acá es una referencia, no el número de la consola. El
`resource_id` de cada nodo queda expuesto justamente para poder cruzarlo.
"""
from __future__ import annotations

import logging
from collections import defaultdict

from . import ecs_pricing, flavor_resolver, obs_client, pod_costing, pod_metrics
from .pod_costing import Nodo

logger = logging.getLogger(__name__)


def _tarifas_de_region(region: str, flavores: set[str]) -> dict[str, pod_costing.TarifaNodo]:
    """Tarifa $/vCPU-h y $/GB-h de cada flavor pedido, ajustando por familia.

    Lista TODOS los flavors de la región (no sólo los pedidos) porque el ajuste
    de la familia necesita a sus hermanos: con un solo flavor el sistema queda
    indeterminado.
    """
    especificaciones = {f.name: f for f in flavor_resolver.list_flavors(region)}

    por_familia: dict[str, list[tuple[float, float, float, str]]] = defaultdict(list)
    for nombre, f in especificaciones.items():
        precio = (ecs_pricing.lookup_price(region, nombre) or {}).get("ondemand_hourly")
        if precio:
            por_familia[pod_costing.familia_de(nombre)].append(
                (f.vcpus, f.ram_gb, precio, nombre))

    ajustes: dict[str, pod_costing.Ajuste | None] = {}
    out: dict[str, pod_costing.TarifaNodo] = {}
    for flavor in sorted(flavores):
        f = especificaciones.get(flavor)
        precio = (ecs_pricing.lookup_price(region, flavor) or {}).get("ondemand_hourly")
        if f is None or not precio:
            logger.warning("flavor %s de %s sin specs o sin precio: su nodo queda sin costo",
                           flavor, region)
            continue
        familia = pod_costing.familia_de(flavor)
        if familia not in ajustes:
            ajustes[familia] = pod_costing.ajustar_familia(familia, por_familia.get(familia, []))
        out[flavor] = pod_costing.tarifa_de_nodo(flavor, f.vcpus, f.ram_gb, precio,
                                                 ajustes[familia])
    return out


def _flavores_por_cce(region: str) -> dict[str, tuple[str, str | None]]:
    """{nombre de nodo: (flavor, serverId)} preguntándole a CCE.

    Fallback para cuando el cluster no publica la label de instance-type.
    """
    from huaweicloudsdkcce.v3 import ListClustersRequest, ListNodesRequest

    cli = obs_client.client("cce")
    out: dict[str, tuple[str, str | None]] = {}
    clusters = getattr(cli.list_clusters(ListClustersRequest()), "items", None) or []
    for c in clusters:
        cid = getattr(getattr(c, "metadata", None), "uid", None)
        if not cid:
            continue
        nodos = getattr(cli.list_nodes(ListNodesRequest(cluster_id=cid)), "items", None) or []
        for n in nodos:
            md, spec, st = (getattr(n, "metadata", None), getattr(n, "spec", None),
                            getattr(n, "status", None))
            nombre = getattr(md, "name", None)
            flavor = getattr(spec, "flavor", None)
            if nombre and flavor:
                out[nombre] = (flavor, getattr(st, "server_id", None))
    return out


def costo_por_pod(ventana_horas: float = 24.0, region: str | None = None) -> dict:
    """Costo de cada pod en la ventana, más el idle de cada nodo.

    `region`: dónde están los nodos (para precios). Default: la del login.
    """
    region = region or obs_client.require_creds().region
    muestras, nodos_crudos = pod_metrics.muestras(ventana_horas)

    # Si a algún nodo le falta el flavor, se le pregunta a CCE una sola vez.
    faltan = [n for n, d in nodos_crudos.items() if not d.get("flavor")]
    por_cce: dict[str, tuple[str, str | None]] = {}
    if faltan:
        try:
            por_cce = _flavores_por_cce(region)
        except Exception as e:  # noqa: BLE001 — sin esto igual se puede responder
            logger.warning("no se pudo resolver flavors por CCE: %s", e)
        for nombre in faltan:
            if nombre in por_cce:
                nodos_crudos[nombre]["flavor"] = por_cce[nombre][0]

    flavores = {d["flavor"] for d in nodos_crudos.values() if d.get("flavor")}
    tarifas = _tarifas_de_region(region, flavores) if flavores else {}

    nodos: dict[str, Nodo] = {}
    for nombre, d in nodos_crudos.items():
        tarifa = tarifas.get(d.get("flavor") or "")
        nodos[nombre] = Nodo(
            name=nombre, flavor=d.get("flavor") or "", horas=d.get("hours") or 0.0,
            # vCPU y RAM del flavor, no la capacity de Kubernetes: la tarifa se
            # normaliza contra el precio del flavor y tiene que cerrar con él.
            # Lo que el kubelet se reserva aparece como idle, que es lo correcto.
            vcpus=tarifa.vcpus if tarifa else int(d.get("vcpus") or 0),
            ram_gb=tarifa.ram_gb if tarifa else float(d.get("ram_gb") or 0.0),
            resource_id=(por_cce.get(nombre) or (None, None))[1],
            tarifa=tarifa,
        )

    res = pod_costing.repartir(muestras, nodos)
    res["window_hours"] = ventana_horas
    res["region"] = region
    res["unpriced_nodes"] = sorted(n for n, nd in nodos.items() if nd.tarifa is None)
    # El total es precio de lista, no lo facturado. Que lo diga la respuesta.
    res["cost_basis"] = "catalog_ondemand"
    return res
