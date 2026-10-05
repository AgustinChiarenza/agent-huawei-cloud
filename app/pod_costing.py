"""Costo por pod: reparte el precio del nodo entre los pods que corren encima.

El problema: Huawei factura el **nodo** (una ECS), no el pod. Para sacar el
costo de un pod hay que repartir el precio del nodo entre lo que cada pod
ocupa. Dos piezas:

1. **Partir el precio del nodo en $/vCPU-h y $/GB-h.** Dentro de una familia de
   flavors el precio es casi siempre lineal en (vCPU, GB): `x0` reproduce sus 80
   flavors al 0.00% con $0.020/vCPU-h + $0.0015/GB-h. Pero NO siempre —
   medido en la-south-2 contra el catálogo real:
     - 9 familias ajustan <1% (x0, c6, c7n, s7n, ac8, t6, m3, e3, e7)
     - `s6`/`s3` son lineales salvo el SKU más chico: `s6.small.1` cuesta
       $0.014 contra los $0.0255 que predice la recta — es un escalón de
       entrada barato, no una pendiente distinta. Por eso el ajuste se hace
       robusto: se tiran los outliers y se reajusta.
     - `t7` (burstable) es genuinamente no lineal: `t7.large.025` cuesta MÁS
       que `t7.large.05`. No se cotizan T igual.
     - `g6` (GPU) tiene el precio dominado por la placa, no por CPU/RAM.
     - varias familias tienen un solo ratio GB/vCPU y el sistema queda
       indeterminado: mínimos cuadrados devuelve un punto cualquiera de la
       recta de soluciones, y ahí salen cosas como $/vCPU-h NEGATIVO (e3) o
       $/GB-h = 0 (e7). Esos ajustes se rechazan.

   Clave del diseño: el ajuste sólo decide **cómo se reparte** entre CPU y RAM,
   nunca el total. Las tarifas se normalizan para que
   `cpu_hora × vcpus + ram_hora × ram_gb == precio_hora` exacto, así un ajuste
   malo mueve plata entre las dos columnas pero no infla ni licúa la factura.
   Cuando no hay ajuste usable se cae a `_CPU_SHARE_DEFAULT`.

2. **Repartir.** `costo = horas × (cpu_facturable × cpu_hora + ram_facturable ×
   ram_hora)`, con `facturable = max(request, uso)`: lo reservado se paga aunque
   no se use (es capacidad que nadie más puede tomar), y si un pod sin request
   se pasa de lo reservado, se paga lo que realmente consumió. Es la convención
   de OpenCost y es la que hace que la suma cierre contra el nodo.

Lo que queda sin asignar en un nodo es **idle**: capacidad paga que ningún pod
reservó ni usó. No se reparte entre los pods a propósito — que se vea, porque es
justamente el ahorro que se puede ir a buscar.

Módulo hoja: no importa nada de `app` salvo `ecs_pricing`.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field, replace

logger = logging.getLogger(__name__)

# Fracción del precio del nodo que se le imputa a la CPU cuando no hay un
# ajuste usable. Medido sobre las familias que SÍ ajustan, para un nodo de
# ratio 1:2 (el típico): x0 → 0.869, c6 → 0.868, s6 → 0.889, c7n → 0.809.
_CPU_SHARE_DEFAULT = 0.85

# Un ajuste se acepta si ningún flavor de la familia se desvía más que esto.
_ERROR_ACEPTABLE_PCT = 1.0
# Primera pasada: lo que se desvíe más que esto se considera outlier (un SKU con
# precio promocional) y se saca para reajustar.
_OUTLIER_PCT = 2.0
# Con menos de esto no hay familia que valga: el sistema queda indeterminado.
_MIN_PUNTOS = 3


def cpu_share_default() -> float:
    """Reparto CPU/RAM de fallback. Tocable con POD_COST_CPU_SHARE (0 < x < 1)."""
    crudo = os.getenv("POD_COST_CPU_SHARE", "")
    try:
        v = float(crudo)
        if 0.0 < v < 1.0:
            return v
    except ValueError:
        pass
    if crudo:
        logger.warning("POD_COST_CPU_SHARE=%r inválido, uso %s", crudo, _CPU_SHARE_DEFAULT)
    return _CPU_SHARE_DEFAULT


@dataclass(frozen=True)
class Ajuste:
    """Precio de una familia partido en $/vCPU-h y $/GB-h."""

    familia: str
    cpu_hora: float
    ram_hora: float
    error_max_pct: float
    n: int
    descartados: tuple[str, ...] = ()


@dataclass(frozen=True)
class TarifaNodo:
    """Tarifas de UN flavor, normalizadas para reconciliar con su precio.

    Invariante: `cpu_hora * vcpus + ram_hora * ram_gb == precio_hora`.
    """

    flavor: str
    vcpus: int
    ram_gb: float
    precio_hora: float
    cpu_hora: float
    ram_hora: float
    origen: str  # "fit" | "default"
    cpu_share: float
    error_max_pct: float | None = None


@dataclass(frozen=True)
class MuestraPod:
    """Lo que ocupó un pod en una ventana de tiempo.

    `cpu_*` en cores, `ram_*` en GB, `horas` es el tiempo que el pod existió en
    la ventana (no la duración de la ventana: un pod que vivió 3 h de un día no
    paga 24).
    """

    namespace: str
    pod: str
    node: str
    horas: float
    cpu_request: float = 0.0
    cpu_usage: float = 0.0
    ram_request_gb: float = 0.0
    ram_usage_gb: float = 0.0

    @property
    def cpu_facturable(self) -> float:
        return max(self.cpu_request, self.cpu_usage)

    @property
    def ram_facturable_gb(self) -> float:
        return max(self.ram_request_gb, self.ram_usage_gb)


@dataclass
class Nodo:
    """Un nodo del cluster: su flavor y cuántas horas estuvo prendido."""

    name: str
    flavor: str
    horas: float
    vcpus: int = 0
    ram_gb: float = 0.0
    resource_id: str | None = None  # id de la ECS, para cruzar contra BSS
    tarifa: TarifaNodo | None = field(default=None, repr=False)
    # Qué dijo BSS de este nodo: {amount, billed_hours, effective_hourly,
    # catalog_hourly, factor} o {reason} si no se pudo reconciliar. Lo llena
    # `pod_cost_service`; `repartir` sólo lo pasa a la respuesta.
    facturacion: dict | None = field(default=None, repr=False)


def _minimos_cuadrados(puntos: list[tuple[float, float, float]]) -> tuple[float, float] | None:
    """Resuelve `min ||A x - p||` con A = [[vcpu, ram], ...] vía ecuaciones
    normales 2×2. None si es singular (una sola dirección en los datos)."""
    saa = sab = sbb = sap = sbp = 0.0
    for v, r, p in puntos:
        saa += v * v
        sab += v * r
        sbb += r * r
        sap += v * p
        sbp += r * p
    det = saa * sbb - sab * sab
    # El umbral es relativo a la escala de los datos: `det` crece con la cuarta
    # potencia de los vCPU, así que un epsilon absoluto rechaza familias chicas
    # válidas y acepta familias grandes degeneradas.
    if abs(det) <= 1e-9 * max(saa * sbb, 1e-12):
        return None
    return ((sbb * sap - sab * sbp) / det, (saa * sbp - sab * sap) / det)


def _error_max(puntos: list[tuple[float, float, float, str]], a: float, b: float
               ) -> tuple[float, str]:
    peor_pct, peor_nombre = 0.0, ""
    for v, r, p, nombre in puntos:
        if p <= 0:
            continue
        pct = abs(a * v + b * r - p) / p * 100.0
        if pct > peor_pct:
            peor_pct, peor_nombre = pct, nombre
    return peor_pct, peor_nombre


def ajustar_familia(familia: str, puntos: list[tuple[float, float, float, str]]
                    ) -> Ajuste | None:
    """Parte el precio de una familia en $/vCPU-h y $/GB-h, o None si no se puede.

    `puntos`: [(vcpus, ram_gb, precio_hora, nombre_flavor), ...]

    Robusto a un SKU promocional: ajusta, tira lo que se desvíe más de
    `_OUTLIER_PCT` y reajusta una vez. Así `s6` ajusta al 0.00% sacando
    `s6.small.1`, que está al 55% de la recta.
    """
    puntos = [(v, r, p, n) for v, r, p, n in puntos if v > 0 and r > 0 and p > 0]
    if len(puntos) < _MIN_PUNTOS:
        return None
    # Hacen falta dos direcciones GB/vCPU distintas o el sistema está
    # indeterminado: cualquier punto de la recta de soluciones ajusta igual de
    # bien, y mínimos cuadrados devuelve uno arbitrario (de ahí los $/vCPU-h
    # negativos de `e3`).
    if len({round(r / v, 6) for v, r, _, _ in puntos}) < 2:
        return None

    sol = _minimos_cuadrados([(v, r, p) for v, r, p, _ in puntos])
    if sol is None:
        return None
    a, b = sol

    descartados: tuple[str, ...] = ()
    err, _ = _error_max(puntos, a, b)
    if err > _OUTLIER_PCT:
        limpios = [pt for pt in puntos
                   if abs(a * pt[0] + b * pt[1] - pt[2]) / pt[2] * 100.0 <= _OUTLIER_PCT]
        descartados = tuple(pt[3] for pt in puntos if pt not in limpios)
        if len(limpios) < _MIN_PUNTOS or len({round(r / v, 6) for v, r, _, _ in limpios}) < 2:
            return None
        sol = _minimos_cuadrados([(v, r, p) for v, r, p, _ in limpios])
        if sol is None:
            return None
        a, b = sol
        err, _ = _error_max(limpios, a, b)
        puntos = limpios

    # Un coeficiente ≤ 0 no es un precio: es el síntoma de que la familia no se
    # describe con este modelo (GPU, burstable, un solo ratio).
    if a <= 0 or b <= 0 or err > _ERROR_ACEPTABLE_PCT:
        logger.debug("familia %s sin ajuste usable (a=%.6f b=%.6f err=%.2f%%)",
                     familia, a, b, err)
        return None
    return Ajuste(familia=familia, cpu_hora=a, ram_hora=b, error_max_pct=err,
                  n=len(puntos), descartados=descartados)


def familia_de(flavor: str) -> str:
    """s6.large.2 → s6; x0.4u.8g → x0."""
    return (flavor or "").split(".", 1)[0]


def tarifa_de_nodo(flavor: str, vcpus: int, ram_gb: float, precio_hora: float,
                   ajuste: Ajuste | None) -> TarifaNodo:
    """Tarifas $/vCPU-h y $/GB-h de un flavor, normalizadas contra su precio.

    El ajuste de la familia se usa SÓLO para sacar qué fracción del precio va a
    CPU; el total siempre sale del precio real del flavor. Así
    `cpu_hora*vcpus + ram_hora*ram_gb == precio_hora` por construcción, y un
    ajuste flojo no puede distorsionar la factura.
    """
    if vcpus <= 0 or ram_gb <= 0 or precio_hora <= 0:
        return TarifaNodo(flavor=flavor, vcpus=vcpus, ram_gb=ram_gb,
                          precio_hora=precio_hora, cpu_hora=0.0, ram_hora=0.0,
                          origen="default", cpu_share=cpu_share_default())

    if ajuste is not None:
        cpu_parte = ajuste.cpu_hora * vcpus
        ram_parte = ajuste.ram_hora * ram_gb
        total = cpu_parte + ram_parte
        if total > 0:
            share = cpu_parte / total
            return TarifaNodo(
                flavor=flavor, vcpus=vcpus, ram_gb=ram_gb, precio_hora=precio_hora,
                cpu_hora=precio_hora * share / vcpus,
                ram_hora=precio_hora * (1.0 - share) / ram_gb,
                origen="fit", cpu_share=share, error_max_pct=ajuste.error_max_pct)

    share = cpu_share_default()
    return TarifaNodo(
        flavor=flavor, vcpus=vcpus, ram_gb=ram_gb, precio_hora=precio_hora,
        cpu_hora=precio_hora * share / vcpus,
        ram_hora=precio_hora * (1.0 - share) / ram_gb,
        origen="default", cpu_share=share)


def aplicar_factor(t: TarifaNodo, factor: float) -> TarifaNodo:
    """Reescala una tarifa por `factor`, manteniendo el invariante.

    Se usa para pasar del precio de lista al efectivamente facturado: el factor
    sale de dividir el $/h real de BSS por el del catálogo. Reescala las tres
    columnas por igual, así el reparto CPU/RAM no se mueve (eso lo decide el
    ajuste de la familia) y `cpu_hora*vCPU + ram_hora*GB == precio_hora` sigue
    valiendo.
    """
    if factor <= 0:
        return t
    return replace(t, precio_hora=t.precio_hora * factor,
                   cpu_hora=t.cpu_hora * factor, ram_hora=t.ram_hora * factor)


def costo_pod(m: MuestraPod, t: TarifaNodo) -> float:
    return m.horas * (m.cpu_facturable * t.cpu_hora + m.ram_facturable_gb * t.ram_hora)


def repartir(muestras: list[MuestraPod], nodos: dict[str, Nodo]) -> dict:
    """Reparte el costo de los nodos entre los pods. Devuelve claves en inglés
    (es respuesta de API).

    Un pod cuyo nodo no está en `nodos` queda en `orphans`: sin precio de nodo no
    hay costo que repartir, y asumir uno sería inventar plata.
    """
    pods: list[dict] = []
    huerfanos: list[dict] = []
    asignado_por_nodo: dict[str, float] = {}

    for m in muestras:
        nodo = nodos.get(m.node)
        if nodo is None or nodo.tarifa is None:
            huerfanos.append({"namespace": m.namespace, "pod": m.pod, "node": m.node,
                              "reason": "node not priced"})
            continue
        c = costo_pod(m, nodo.tarifa)
        asignado_por_nodo[m.node] = asignado_por_nodo.get(m.node, 0.0) + c
        pods.append({
            "namespace": m.namespace, "pod": m.pod, "node": m.node,
            "hours": round(m.horas, 4),
            "cpu_billable_cores": round(m.cpu_facturable, 4),
            "ram_billable_gb": round(m.ram_facturable_gb, 4),
            "cpu_cost": round(m.horas * m.cpu_facturable * nodo.tarifa.cpu_hora, 6),
            "ram_cost": round(m.horas * m.ram_facturable_gb * nodo.tarifa.ram_hora, 6),
            "cost": round(c, 6),
            # Si el request está muy por encima del uso, el pod paga por aire.
            "waste_cost": round(
                m.horas * (max(0.0, m.cpu_request - m.cpu_usage) * nodo.tarifa.cpu_hora
                           + max(0.0, m.ram_request_gb - m.ram_usage_gb) * nodo.tarifa.ram_hora),
                6),
        })

    nodos_out: list[dict] = []
    total_nodos = total_asignado = total_idle = 0.0
    for nombre, nodo in sorted(nodos.items()):
        if nodo.tarifa is None:
            continue
        costo_nodo = nodo.horas * nodo.tarifa.precio_hora
        asignado = asignado_por_nodo.get(nombre, 0.0)
        # Puede pasarse si la suma de requests excede la capacidad facturable
        # (overcommit de requests, o métricas de ventanas distintas). No se
        # clampea en silencio: `overallocated` lo dice.
        idle = costo_nodo - asignado
        total_nodos += costo_nodo
        total_asignado += asignado
        total_idle += idle
        nodos_out.append({
            "node": nombre, "flavor": nodo.flavor, "resource_id": nodo.resource_id,
            "hours": round(nodo.horas, 4), "vcpus": nodo.vcpus,
            "ram_gb": round(nodo.ram_gb, 3),
            "hourly": round(nodo.tarifa.precio_hora, 6),
            "cost": round(costo_nodo, 6),
            "allocated_cost": round(asignado, 6),
            "idle_cost": round(idle, 6),
            "overallocated": idle < 0,
            "cpu_hourly": round(nodo.tarifa.cpu_hora, 8),
            "ram_hourly": round(nodo.tarifa.ram_hora, 8),
            "split_source": nodo.tarifa.origen,
            "cpu_share": round(nodo.tarifa.cpu_share, 4),
            "fit_error_pct": (round(nodo.tarifa.error_max_pct, 3)
                              if nodo.tarifa.error_max_pct is not None else None),
            "billing": nodo.facturacion,
        })

    pods.sort(key=lambda p: p["cost"], reverse=True)
    return {
        "pods": pods,
        "nodes": nodos_out,
        "orphans": huerfanos,
        "totals": {
            "node_cost": round(total_nodos, 6),
            "allocated_cost": round(total_asignado, 6),
            "idle_cost": round(total_idle, 6),
            "idle_pct": round(total_idle / total_nodos * 100.0, 2) if total_nodos else 0.0,
            "pods": len(pods),
            "nodes": len(nodos_out),
        },
    }
