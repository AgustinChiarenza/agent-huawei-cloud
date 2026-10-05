"""Orquesta el costo por pod: métricas del cluster + precios de Huawei.

Junta las tres piezas:
  - `pod_metrics`: qué pidió y qué usó cada pod, y cuántas horas vivió.
  - `flavor_resolver` + `ecs_pricing`: vCPU, RAM y $/h de cada flavor de nodo.
  - `pod_costing`: parte el precio del nodo y reparte.

El flavor del nodo sale de la label `node.kubernetes.io/instance-type` que CCE
publica vía kube-state-metrics. Si falta, se busca por CCE (`list_nodes`), que
además da el `serverId` de la ECS — el id con el que después se puede cruzar
contra la factura real de BSS.

Reconciliación contra BSS: el precio de lista del catálogo NO es lo que se
factura — en esta cuenta hay descuentos reales (EVS facturó 7.05 contra 32.42 de
lista). Así que cada nodo se corrige con su tarifa efectiva real, sacada de
`obs_billing.bss_ecs_usage`: `amount / (usage_sec/3600)`.

La corrección es por TARIFA, no por total, y eso es a propósito. La ventana del
costo por pod se mide en horas; BSS factura por ciclo mensual. Escalar el total
compararía 6 h de métricas contra un mes de factura. Un $/h efectivo, en cambio,
no depende de la ventana: se divide la plata del ciclo por las horas facturadas
del ciclo y sale la tarifa real del nodo, que es lo que hay que repartir.

Un nodo sin `resource_id`, sin records en BSS o con `usage_sec` en 0 se queda en
precio de lista y lo dice en `billing.reason`. `cost_basis` de la respuesta sale
"bss_effective", "catalog_ondemand" o "mixed" según cuántos nodos se pudieron
corregir — nunca se presenta como real un número que no lo es.
"""
from __future__ import annotations

import logging
from collections import defaultdict

from . import ecs_pricing, flavor_resolver, obs_billing, obs_client, pod_costing, pod_metrics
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


def _factores_bss(resource_ids: dict[str, str], tarifas: dict[str, pod_costing.TarifaNodo],
                  flavores: dict[str, str], cycle: str | None) -> dict[str, dict]:
    """{nombre de nodo: info de facturación} con el factor de corrección.

    `resource_ids`: {nodo: id de la ECS}. Los nodos sin id ni hace falta pasarlos.

    El factor es `$/h efectivo de BSS / $/h de catálogo`. Si BSS no contesta, o
    el nodo no tiene records, o facturó 0 horas, se devuelve el motivo y el nodo
    se queda en lista.
    """
    uso = obs_billing.bss_ecs_usage(cycle)
    if uso is None:
        # Sin SDK de BSS o sin permiso: no es un error del pedido.
        return {n: {"reason": "bss unavailable"} for n in resource_ids}

    out: dict[str, dict] = {}
    for nodo, rid in resource_ids.items():
        tarifa = tarifas.get(flavores.get(nodo, ""))
        d = uso.get(rid)
        if d is None:
            out[nodo] = {"resource_id": rid, "reason": "no bss records"}
            continue
        horas = float(d.get("usage_sec") or 0.0) / 3600.0
        plata = float(d.get("amount") or 0.0)
        if horas <= 0:
            # Pasa con un nodo recién creado: ya tiene record pero 0 de uso.
            out[nodo] = {"resource_id": rid, "amount": round(plata, 6),
                         "billed_hours": 0.0, "reason": "no billed hours"}
            continue
        efectivo = plata / horas
        info = {"resource_id": rid, "amount": round(plata, 6),
                "billed_hours": round(horas, 4),
                "effective_hourly": round(efectivo, 8)}
        if tarifa is None or tarifa.precio_hora <= 0:
            info["reason"] = "no catalog price"
        elif efectivo <= 0:
            # Un nodo prepago no gasta on-demand en el ciclo: la plata se pagó
            # antes. Corregir a 0 dejaría todos sus pods en 0, que es peor
            # mentira que el precio de lista.
            info["catalog_hourly"] = round(tarifa.precio_hora, 8)
            info["reason"] = "zero billed amount"
        else:
            info["catalog_hourly"] = round(tarifa.precio_hora, 8)
            info["factor"] = round(efectivo / tarifa.precio_hora, 6)
        out[nodo] = info
    return out


def costo_por_pod(ventana_horas: float = 24.0, region: str | None = None,
                  reconcile: bool = True, cycle: str | None = None) -> dict:
    """Costo de cada pod en la ventana, más el idle de cada nodo.

    `region`: dónde están los nodos (para precios). Default: la del login.
    `reconcile`: corregir el precio de lista por la tarifa efectiva de BSS.
    `cycle`: ciclo YYYY-MM del que sacar la tarifa efectiva. Default: el actual.
    """
    region = region or obs_client.require_creds().region
    muestras, nodos_crudos = pod_metrics.muestras(ventana_horas)

    # A CCE se le pregunta si falta algún flavor, y también para reconciliar:
    # el `serverId` del nodo es el id con el que BSS lo factura, y sin él no hay
    # con qué cruzar. Una sola llamada cubre las dos cosas.
    faltan = [n for n, d in nodos_crudos.items() if not d.get("flavor")]
    por_cce: dict[str, tuple[str, str | None]] = {}
    if nodos_crudos and (faltan or reconcile):
        try:
            por_cce = _flavores_por_cce(region)
        except Exception as e:  # noqa: BLE001 — sin esto igual se puede responder
            logger.warning("no se pudo resolver flavors/serverId por CCE: %s", e)
        for nombre in faltan:
            if nombre in por_cce:
                nodos_crudos[nombre]["flavor"] = por_cce[nombre][0]

    flavores_por_nodo = {n: d["flavor"] for n, d in nodos_crudos.items() if d.get("flavor")}
    tarifas = (_tarifas_de_region(region, set(flavores_por_nodo.values()))
               if flavores_por_nodo else {})

    facturacion: dict[str, dict] = {}
    if reconcile and nodos_crudos:
        ids = {n: por_cce[n][1] for n in nodos_crudos if (por_cce.get(n) or (None, None))[1]}
        sin_id = [n for n in nodos_crudos if n not in ids]
        if ids:
            facturacion = _factores_bss(ids, tarifas, flavores_por_nodo, cycle)
        for nombre in sin_id:
            facturacion[nombre] = {"reason": "no resource id"}

    nodos: dict[str, Nodo] = {}
    for nombre, d in nodos_crudos.items():
        tarifa = tarifas.get(d.get("flavor") or "")
        info = facturacion.get(nombre)
        factor = (info or {}).get("factor")
        if tarifa is not None and factor:
            tarifa = pod_costing.aplicar_factor(tarifa, factor)
        nodos[nombre] = Nodo(
            name=nombre, flavor=d.get("flavor") or "", horas=d.get("hours") or 0.0,
            # vCPU y RAM del flavor, no la capacity de Kubernetes: la tarifa se
            # normaliza contra el precio del flavor y tiene que cerrar con él.
            # Lo que el kubelet se reserva aparece como idle, que es lo correcto.
            vcpus=tarifa.vcpus if tarifa else int(d.get("vcpus") or 0),
            ram_gb=tarifa.ram_gb if tarifa else float(d.get("ram_gb") or 0.0),
            resource_id=(por_cce.get(nombre) or (None, None))[1],
            tarifa=tarifa, facturacion=info,
        )

    res = pod_costing.repartir(muestras, nodos)
    res["window_hours"] = ventana_horas
    res["region"] = region
    res["unpriced_nodes"] = sorted(n for n, nd in nodos.items() if nd.tarifa is None)

    # Con precio de nodo hay dos bases posibles, y la respuesta no puede
    # presentar como real un número que salió del catálogo.
    con_precio = [n for n, nd in nodos.items() if nd.tarifa is not None]
    corregidos = [n for n in con_precio if (facturacion.get(n) or {}).get("factor")]
    if not reconcile or not con_precio or not corregidos:
        res["cost_basis"] = "catalog_ondemand"
    elif len(corregidos) == len(con_precio):
        res["cost_basis"] = "bss_effective"
    else:
        res["cost_basis"] = "mixed"
    motivos: dict[str, int] = {}
    for n in con_precio:
        motivo = (facturacion.get(n) or {}).get("reason")
        if motivo:
            motivos[motivo] = motivos.get(motivo, 0) + 1
    res["reconciliation"] = {
        "requested": reconcile,
        "cycle": cycle,
        "nodes_reconciled": len(corregidos),
        "nodes_priced": len(con_precio),
        "reasons": motivos,
    }
    return res
