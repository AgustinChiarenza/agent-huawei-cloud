"""Cotiza una infraestructura entera: N servidores distintos, un solo total.

`quote_service` cotiza **un** paquete —una máquina, o N iguales—. Cuando llega
el inventario de un cliente ("un web de 4 vCPU, dos apps de 8, una base de 16
con 500 GB de disco") eso son varios paquetes distintos que hay que sumar.

Tres decisiones del módulo:

- **Se ratea una sola vez.** Las líneas de todos los servidores se juntan y van
  en un solo `price_package`. Cotizar servidor por servidor serían N llamadas a
  BSS, que es lo que hace lento al cotizador —y BSS ya ratea en lote.
- **Cada línea sabe de qué servidor es** (`QuoteLine.group`). Sin eso el Excel
  es una lista de 30 renglones donde no se puede ver cuánto sale el de base de
  datos, que es justo lo que se pregunta al recibir una cotización de infra.
- **Un servidor que no se puede cotizar no cancela la cotización.** Queda con su
  motivo en `errores` y los demás se cotizan igual. Un inventario real trae
  siempre alguna fila rara; abortar entero por una obliga a limpiar el archivo a
  mano antes de saber cuánto sale el resto.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from . import flavor_resolver
from .flavor_resolver import FlavorError
from .quote_pricing import (
    QuoteLine,
    QuoteResult,
    compute_totals,
    compute_totals_by_status,
    price_package,
)
from .quote_service import (
    DEFAULT_SYSTEM_DISK_GB,
    Disk,
    EcsQuoteRequest,
    QuoteError,
    build_lines,
)

logger = logging.getLogger(__name__)

MAX_ITEMS = 60


@dataclass
class FleetItem:
    """Un servidor (o un grupo de servidores iguales) del inventario."""
    name: str
    req: EcsQuoteRequest
    flavor_choice: dict | None = None
    totals: dict[str, float] = field(default_factory=dict)


@dataclass
class FleetResult:
    result: QuoteResult
    items: list[FleetItem] = field(default_factory=list)
    # Servidores que no se pudieron cotizar: (nombre, motivo).
    errores: list[tuple[str, str]] = field(default_factory=list)


def _nombre(raw: dict, i: int) -> str:
    n = str(raw.get("name") or "").strip()
    return n or f"Server {i}"


def a_request(raw: dict, region_default: str = "", billing_mode: str = "on_demand",
              period_type: int | None = None, period_num: int = 1) -> EcsQuoteRequest:
    """Un renglón del inventario -> pedido de cotización.

    El modo de facturación puede venir por renglón o por cotización entera: un
    inventario real puede tener servidores prepago (reservados) y por demanda
    mezclados. Si el renglón no lo especifica, hereda el de la cotización.
    """
    sd = raw.get("system_disk") or {}
    # El modo del renglón, o el de la cotización entera.
    bm = str(raw.get("billing_mode") or billing_mode)
    pt = raw.get("period_type", period_type)
    pn = int(raw.get("period_num")) if raw.get("period_num") is not None else period_num
    return EcsQuoteRequest(
        region=str(raw.get("region") or region_default or ""),
        flavor=str(raw.get("flavor") or ""),
        system_disk=Disk(sd.get("type") or "",
                         int(sd.get("size_gb") or DEFAULT_SYSTEM_DISK_GB)),
        qty=int(raw.get("qty")) if raw.get("qty") is not None else 1,
        os_type=str(raw.get("os_type") or "linux"),
        data_disks=[Disk(d.get("type") or "", int(d.get("size_gb", 0)))
                    for d in (raw.get("data_disks") or []) if d.get("size_gb")],
        eip_mbps=raw.get("eip_mbps"),
        eip_type=str(raw.get("eip_type") or "5_bgp"),
        billing_mode=bm,
        period_type=pt,
        period_num=pn,
        # Sin esto, el AZ del renglón se pierde y la cotización no lo pasa
        # a build_lines — el ECS se crea sin AZ preferido.
        availability_zone=raw.get("availability_zone"),
    )


def _resolver(raw: dict, req: EcsQuoteRequest) -> dict | None:
    """Elige el flavor si el renglón vino por vCPU/RAM. Devuelve cómo lo eligió."""
    if req.flavor:
        return None
    vcpus, ram = raw.get("vcpus"), raw.get("ram_gb")
    if not vcpus or not ram:
        raise FlavorError("falta el flavor, o vcpus y ram_gb para elegir uno")
    r = flavor_resolver.resolve(region=req.region, vcpus=int(vcpus),
                                ram_gb=float(ram), os_type=req.os_type)
    if r.elegido is None or r.elegido.flavor is None:
        raise FlavorError("; ".join(r.notas) or "no hay flavor que cumpla esos specs")
    req.flavor = r.elegido.flavor.name

    def breve(c) -> dict:
        d = {"flavor": c.flavor.name, "vcpus": c.flavor.vcpus,
             "ram_gb": round(c.flavor.ram_gb, 2), "hourly": c.hourly}
        if c.flavor.salvedad:
            d["salvedad"] = c.flavor.salvedad
        return d

    return {
        "elegido": breve(r.elegido),
        "alternativas": [breve(c) for c in r.alternativas],
        "descartados_por_familia": [breve(c) for c in r.descartados],
        "coincidencia_exacta": r.exacto,
        "notas": r.notas,
    }


def preparar(items: list[dict], region: str = "", billing_mode: str = "on_demand",
             period_type: int | None = None, period_num: int = 1
             ) -> tuple[list[FleetItem], list[tuple[str, str]]]:
    """Valida y resuelve cada renglón. Devuelve (los que se pueden cotizar, los que no)."""
    if not items:
        raise QuoteError("the inventory is empty: there is nothing to quote")
    if len(items) > MAX_ITEMS:
        raise QuoteError(
            f"the inventory has {len(items)} rows and the limit is {MAX_ITEMS}. "
            "Split it, or group identical servers with qty."
        )
    listos: list[FleetItem] = []
    errores: list[tuple[str, str]] = []
    for i, raw in enumerate(items, 1):
        nombre = _nombre(raw, i)
        try:
            req = a_request(raw, region, billing_mode, period_type, period_num)
            eleccion = _resolver(raw, req)
            req.validate()
        except (QuoteError, FlavorError, TypeError, ValueError, KeyError) as e:
            # Una fila rara no tumba el inventario entero: se anota el motivo.
            errores.append((nombre, str(e)))
            continue
        listos.append(FleetItem(name=nombre, req=req, flavor_choice=eleccion))
    if not listos:
        detalle = "; ".join(f"{n}: {m}" for n, m in errores)
        raise QuoteError(f"no row could be quoted. {detalle}")
    return listos, errores


def quote_fleet(items: list[dict], region: str = "", billing_mode: str = "on_demand",
                period_type: int | None = None, period_num: int = 1,
                client=None, allow_bss: bool = True) -> FleetResult:
    """Cotiza el inventario completo y devuelve un resultado con todo junto."""
    listos, errores = preparar(items, region, billing_mode, period_type, period_num)

    lineas_por_item: list[list[QuoteLine]] = []
    for it in listos:
        lns = build_lines(it.req)
        for ln in lns:
            ln.group = it.name
        lineas_por_item.append(lns)

    # El rating es por región Y modo de facturación: BSS cotiza contra una región
    # y un modo (on-demand o prepago). Si el inventario mezcla modos —algunos
    # servidores prepago, otros por demanda— hay que ratearlos por separado.
    por_grupo: dict[tuple, list[QuoteLine]] = {}
    for it, lns in zip(listos, lineas_por_item, strict=True):
        for ln in lns:
            key = (ln.region, it.req.billing_mode, it.req.period_type, it.req.period_num)
            por_grupo.setdefault(key, []).append(ln)

    # Si hay modos mezclados, el Excel lo dice: "Mixed (on-demand + prepaid)".
    modos = {it.req.billing_mode for it in listos}
    total = QuoteResult(lines=[], billing_mode=billing_mode, period_type=period_type,
                        period_num=period_num)
    if len(modos) > 1:
        total.billing_mode = "mixed"

    fuentes: set[str] = set()
    for (reg, bm, pt, pn), lns in por_grupo.items():
        parcial = price_package(lns, region=reg, billing_mode=bm,
                                period_type=pt, period_num=pn,
                                client=client, allow_bss=allow_bss)
        fuentes.add(parcial.source)
        total.warnings.extend(parcial.warnings)

    # Si el inventario se reparte en varias regiones, el tráfico inter-región
    # tiene latencia y costo de egress que esta cotización no incluye. No es un
    # error —puede ser deliberado— pero el que cotiza tiene que saberlo.
    regiones = {k[0] for k in por_grupo}
    if len(regiones) > 1:
        total.warnings.append(
            f"Inventory spans {len(regiones)} regions "
            f"({', '.join(sorted(regiones))}): cross-region traffic may add "
            "latency and egress costs not included in this quote."
        )

    # Las líneas van en el orden del inventario, no en el del rateo: el que lee
    # el Excel busca su servidor, no la región.
    total.lines = [ln for lns in lineas_por_item for ln in lns]
    total.totals = compute_totals(total.lines)
    # Sin esto el Excel de fleet quotes no muestra totales (las tres hojas
    # usan quoted_totals/passthrough_totals/not_covered_totals, no totals).
    total.quoted_totals, total.passthrough_totals, total.not_covered_totals = (
        compute_totals_by_status(total.lines)
    )
    # Si una región coteó con BSS y otra cayó al catálogo, la cotización entera
    # es mixta y decir "bss" a secas sería mentir sobre la mitad.
    total.source = fuentes.pop() if len(fuentes) == 1 else "mixed"

    for it, lns in zip(listos, lineas_por_item, strict=True):
        it.totals = compute_totals(lns)
        # Las salvedades del resolver llegan al Excel: como nota de la fila del
        # ECS (para que se vea al lado del flavor) y como warning del bloque
        # Notes de abajo. Sin esto el Excel sale mudo: cotizó 32 vCPU cuando se
        # pidió 16 y no lo dice.
        eleccion = it.flavor_choice or {}
        notas = eleccion.get("notas") or []
        for nota in notas:
            total.warnings.append(f"{it.name}: {nota}")
        breve_elegido = eleccion.get("elegido") or {}
        partes: list[str] = []
        if breve_elegido.get("salvedad"):
            partes.append(breve_elegido["salvedad"])
        partes.extend(n for n in notas if n.startswith("asked "))
        if partes:
            ecs = next((ln for ln in lns if ln.kind == "ecs"), None)
            if ecs is not None:
                ecs.note = " · ".join(partes)

    for nombre, motivo in errores:
        total.warnings.append(f"{nombre}: not quoted — {motivo}")

    return FleetResult(result=total, items=listos, errores=errores)
