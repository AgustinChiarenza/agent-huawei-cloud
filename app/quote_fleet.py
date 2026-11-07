"""Cotiza una infraestructura entera: N servidores distintos, un solo total.

`quote_service` cotiza **un** paquete —una máquina, o N iguales—. Cuando llega
el inventario de un cliente ("un web de 4 vCPU, dos apps de 8, una base de 16
con 500 GB de disco") eso son varios paquetes distintos que hay que sumar.

Tres decisiones del módulo:

- **Se ratea en lote, no servidor por servidor.** Las líneas se juntan y van a
  `price_package` de a tandas de `MAX_ITEMS`, en paralelo. Cotizar servidor por
  servidor serían N llamadas a BSS, que es lo que hace lento al cotizador —y
  BSS ya ratea en lote—. Partir en tandas no cambia ningún precio porque el
  rateo es por línea; lo que evita es que un inventario de 200 máquinas sea un
  solo request gigante, o que el llamador tenga que partirlo él.
- **Cada línea sabe de qué servidor es** (`QuoteLine.group`). Sin eso el Excel
  es una lista de 30 renglones donde no se puede ver cuánto sale el de base de
  datos, que es justo lo que se pregunta al recibir una cotización de infra.
- **Un servidor que no se puede cotizar no cancela la cotización.** Queda con su
  motivo en `errores` y los demás se cotizan igual. Un inventario real trae
  siempre alguna fila rara; abortar entero por una obliga a limpiar el archivo a
  mano antes de saber cuánto sale el resto.
"""
from __future__ import annotations

import contextvars
import logging
import os
from concurrent.futures import ThreadPoolExecutor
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
    anotar_flavor,
    build_lines,
)

logger = logging.getLogger(__name__)

# Tamaño de tanda para ratear. No es un tope del inventario: un inventario más
# grande se parte en tandas de este tamaño y se junta (ver `quote_fleet`).
MAX_ITEMS = 60

# Tope duro del inventario entero. Existe para que un pedido absurdo —o un
# modelo que repite el mismo renglón mil veces— no se traduzca en cientos de
# requests a BSS, no para obligar a partirlo a mano.
MAX_INVENTARIO = 600

# Tandas rateadas a la vez. El rateo es HTTP contra BSS, así que el límite es
# cuánta concurrencia tolera BSS, no CPU. En serie, 220 servidores tardaban
# 3,5 minutos.
RATE_CONCURRENCY = int(os.getenv("QUOTE_RATE_CONCURRENCY", "4"))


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
                                ram_gb=float(ram), os_type=req.os_type,
                                gpu=bool(raw.get("gpu", False)))
    if r.elegido is None or r.elegido.flavor is None:
        raise FlavorError("; ".join(r.notas) or "no hay flavor que cumpla esos specs")
    req.flavor = r.elegido.flavor.name
    return flavor_resolver.resumen(r)


def preparar(items: list[dict], region: str = "", billing_mode: str = "on_demand",
             period_type: int | None = None, period_num: int = 1
             ) -> tuple[list[FleetItem], list[tuple[str, str]]]:
    """Valida y resuelve cada renglón. Devuelve (los que se pueden cotizar, los que no)."""
    if not items:
        raise QuoteError("the inventory is empty: there is nothing to quote")
    if len(items) > MAX_INVENTARIO:
        raise QuoteError(
            f"the inventory has {len(items)} rows and the limit is "
            f"{MAX_INVENTARIO}. Group identical servers with qty."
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


def _ratear_tandas(tandas: list[tuple[tuple, list[QuoteLine]]], client,
                   allow_bss: bool) -> list[QuoteResult]:
    """Ratea las tandas y devuelve el resultado de cada una.

    Van en paralelo porque cada una es un request HTTP a BSS: en serie, 220
    servidores eran 12 tandas de ~25 s. Dos cosas que hay que hacer bien o esto
    rompe en silencio:

    - **El contexto se copia por tarea.** Las credenciales del request viven en
      un ContextVar (`credentials.request_creds_ctx`) y un thread del pool NO
      lo hereda: sin copiarlo, el rateo no encuentra credenciales y se cae al
      catálogo offline devolviendo precio de lista como si fuera el de la
      cuenta. Es una copia por tarea y no una compartida porque un Context no
      se puede correr en dos threads a la vez.
    - **Las líneas no se comparten entre tandas**, así que cada `price_package`
      escribe sobre las suyas. El catálogo abre una conexión SQLite por
      llamada, de modo que tampoco hay conexión compartida.
    """
    def _una(tanda: tuple[tuple, list[QuoteLine]]) -> QuoteResult:
        (reg, bm, pt, pn), lns = tanda
        return price_package(lns, region=reg, billing_mode=bm, period_type=pt,
                             period_num=pn, client=client, allow_bss=allow_bss)

    if len(tandas) <= 1:
        return [_una(t) for t in tandas]

    # El contexto se copia ACÁ, en el thread que llama, para que cada tarea se
    # lleve las credenciales que estaban vigentes al pedir la cotización.
    tareas = [(contextvars.copy_context(), t) for t in tandas]
    workers = min(RATE_CONCURRENCY, len(tareas))
    logger.info("quote_fleet: %d tandas, %d en paralelo", len(tareas), workers)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda ct: ct[0].run(_una, ct[1]), tareas))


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

    # Un inventario grande se ratea POR TANDAS de MAX_ITEMS y se junta. El
    # rateo es por línea, así que partirlo no cambia ningún precio —se verificó
    # contra la cuenta real: 158 servidores en 8 tandas dieron exactamente el
    # mismo total que el grupo entero—. Antes el inventario que pasaba de 60
    # era un error que le pedía al llamador partirlo, y por el chat eso
    # significaba una vuelta del modelo por tanda con el inventario completo en
    # contexto: justo lo que agota el TPM/RPM del MaaS.
    #
    # El rating es además por región Y modo de facturación: BSS cotiza contra
    # una región y un modo. Si el inventario mezcla modos —algunos prepago,
    # otros por demanda— hay que ratearlos por separado, así que cada tanda se
    # subdivide por esa clave.
    tandas: list[tuple[tuple, list[QuoteLine]]] = []
    for desde in range(0, len(listos), MAX_ITEMS):
        bloque = listos[desde:desde + MAX_ITEMS]
        lineas_bloque = lineas_por_item[desde:desde + MAX_ITEMS]
        por_grupo: dict[tuple, list[QuoteLine]] = {}
        for it, lns in zip(bloque, lineas_bloque, strict=True):
            for ln in lns:
                key = (ln.region, it.req.billing_mode, it.req.period_type,
                       it.req.period_num)
                por_grupo.setdefault(key, []).append(ln)
        tandas.extend(por_grupo.items())

    # Si hay modos mezclados, el Excel lo dice: "Mixed (on-demand + prepaid)".
    modos = {it.req.billing_mode for it in listos}
    total = QuoteResult(lines=[], billing_mode=billing_mode, period_type=period_type,
                        period_num=period_num)
    if len(modos) > 1:
        total.billing_mode = "mixed"

    fuentes: set[str] = set()
    for parcial in _ratear_tandas(tandas, client, allow_bss):
        fuentes.add(parcial.source)
        # Deduplicado: los avisos globales —el fallback al catálogo, la
        # estimación de spot— los devuelve CADA tanda, y repetidos 12 veces
        # tapan los que son de un servidor puntual.
        for aviso in parcial.warnings:
            if aviso not in total.warnings:
                total.warnings.append(aviso)

    # Si el inventario se reparte en varias regiones, el tráfico inter-región
    # tiene latencia y costo de egress que esta cotización no incluye. No es un
    # error —puede ser deliberado— pero el que cotiza tiene que saberlo.
    regiones = {k[0] for k, _ in tandas}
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
        if not it.flavor_choice:
            continue
        # Mismo criterio que un paquete suelto (`anotar_flavor`), sobre las
        # líneas de ESTE servidor y con su nombre delante en los warnings.
        parcial = QuoteResult(lines=lns)
        anotar_flavor(parcial, it.flavor_choice)
        total.warnings.extend(f"{it.name}: {nota}" for nota in parcial.warnings)

    for nombre, motivo in errores:
        total.warnings.append(f"{nombre}: not quoted — {motivo}")

    return FleetResult(result=total, items=listos, errores=errores)
