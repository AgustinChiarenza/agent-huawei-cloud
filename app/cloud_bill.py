"""Cotizador genérico de facturas de nube → Huawei Cloud.

El agente lee el bill de cualquier nube (AWS, Azure, GCP, Oracle, etc.),
identifica cada item, lo mapea a un producto de Huawei y lo pasa como
`BillItem` estructurado. Acá se cotiza: se resuelve el flavor de ECS, se
ratea en BSS, se arma el Excel.

El agente hace la interpretación —no regex hardcoded a un formato de nube—.
Si no sabe qué es algo, lo busca en internet. Lo que no tiene equivalente
directo en Huawei va como passthrough con el costo original y una nota.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from .quote_pricing import (
    QuoteLine,
    QuoteResult,
    compute_totals,
    price_package,
)
from .quote_service import (
    DEFAULT_DISK_TYPE,
    DEFAULT_SYSTEM_DISK_GB,
    Disk,
    QuoteError,
    build_lines,
)

logger = logging.getLogger(__name__)


@dataclass
class BillItem:
    """Un item del bill identificado por el agente, listo para cotizar."""
    kind: str            # ecs, evs, nat, nat_data, eip, eip_bw, vpn, cce, obs_storage, passthrough
    label: str
    spec: str = ""
    qty: int = 1
    size: float | None = None
    source_cost: float = 0.0
    os_type: str = "linux"
    note: str = ""
    # Para ECS: vCPU y RAM para el resolver de flavors.
    vcpus: int | None = None
    ram_gb: float | None = None
    # Marca si el item ya tiene precio de origen y no hay que ratearlo en BSS.
    is_passthrough: bool = False


# --- Conversión a QuoteLines ------------------------------------------------

def build_quote_lines(items: list[BillItem], region: str,
                      resolve_flavor=None) -> tuple[list[QuoteLine], list[QuoteLine]]:
    """Convierte BillItems a QuoteLines.

    Devuelve (cotizables, passthrough). Las cotizables van a BSS; las
    passthrough ya tienen el monto de origen puesto y no se ratean.

    `resolve_flavor` es opcional: la función del flavor_resolver. Si no se
    pasa o falla, el ECS cae a passthrough con el costo de origen.
    """
    cotizables: list[QuoteLine] = []
    passthrough: list[QuoteLine] = []

    for item in items:
        if item.is_passthrough:
            _add_passthrough(passthrough, item, region)
            continue

        if item.kind == "ecs":
            _build_ecs(cotizables, passthrough, item, region, resolve_flavor)
        elif item.kind == "evs":
            cotizables.append(QuoteLine(
                kind="evs", spec=item.spec or DEFAULT_DISK_TYPE, region=region,
                qty=item.qty, size=int(item.size or 0),
                label=item.label, note=item.note,
            ))
        elif item.kind == "nat":
            cotizables.append(QuoteLine(
                kind="nat", spec="nat", region=region,
                qty=item.qty, label=item.label, note=item.note,
            ))
        elif item.kind == "nat_data":
            cotizables.append(QuoteLine(
                kind="nat_data", spec="nat", region=region,
                size=int(item.size or 0), label=item.label,
            ))
        elif item.kind == "eip":
            cotizables.append(QuoteLine(
                kind="eip", spec="5_bgp", region=region,
                qty=item.qty, label=item.label, note=item.note,
            ))
        elif item.kind == "eip_bw":
            cotizables.append(QuoteLine(
                kind="eip_bw", spec="19_bgp", region=region,
                size=int(item.size or 0), label=item.label,
            ))
        elif item.kind == "vpn":
            cotizables.append(QuoteLine(
                kind="passthrough", spec="vpn", region=region,
                qty=item.qty, label=item.label, note=item.note or
                "VPN → Huawei Cloud VPN Gateway",
            ))
            passthrough.append(QuoteLine(
                kind="passthrough", spec="vpn_ref", region=region,
                qty=item.qty, label=f"{item.label} — source cost reference",
                amount=item.source_cost, currency="USD", source="cloud_bill",
            ))
        elif item.kind == "cce":
            cotizables.append(QuoteLine(
                kind="cce", spec="cce", region=region,
                qty=item.qty, label=item.label, note=item.note,
            ))
        elif item.kind == "obs_storage":
            cotizables.append(QuoteLine(
                kind="obs_storage", spec="STANDARD", region=region,
                size=int(item.size or 0), label=item.label,
            ))
        else:
            _add_passthrough(passthrough, item, region)

    return cotizables, passthrough


def _add_passthrough(out: list[QuoteLine], item: BillItem, region: str) -> None:
    """Una línea que no se puede ratear en BSS: lleva el costo de origen directo."""
    out.append(QuoteLine(
        kind="passthrough", spec=item.spec or "n/a", region=region,
        qty=item.qty, size=int(item.size) if item.size else None,
        label=item.label,
        amount=item.source_cost, currency="USD", source="cloud_bill",
        note=item.note,
    ))


def _build_ecs(cotizables: list, passthrough: list, item: BillItem,
               region: str, resolve_flavor) -> None:
    """Resuelve el flavor de Huawei para un ECS y arma las líneas."""
    if resolve_flavor is None or item.vcpus is None or item.ram_gb is None:
        _add_passthrough(passthrough, item, region)
        return
    try:
        r = resolve_flavor(region=region, vcpus=item.vcpus,
                           ram_gb=item.ram_gb, os_type=item.os_type)
    except Exception as e:  # noqa: BLE001 — si el resolver falla, no tumbar todo.
        logger.warning("flavor resolver falló para %s: %s", item.spec, e)
        _add_passthrough(passthrough, item, region)
        return
    if r is None or r.elegido is None or r.elegido.flavor is None:
        _add_passthrough(passthrough, item, region)
        return

    flavor = r.elegido.flavor.name
    from .quote_service import EcsQuoteRequest
    req = EcsQuoteRequest(
        region=region, flavor=flavor,
        system_disk=Disk("", DEFAULT_SYSTEM_DISK_GB),
        qty=item.qty, os_type=item.os_type,
    )
    lns = build_lines(req)
    for ln in lns:
        ln.group = item.label
    notas = []
    if r.notas:
        notas.extend(r.notas)
    if item.note:
        notas.append(item.note)
    if r.elegido.flavor.salvedad:
        notas.append(r.elegido.flavor.salvedad)
    if notas:
        ecs_ln = next((ln for ln in lns if ln.kind == "ecs"), None)
        if ecs_ln is not None:
            ecs_ln.note = " · ".join(notas)
    cotizables.extend(lns)


# --- Pipeline completo ------------------------------------------------------

def quote_items(items: list[BillItem], region: str, client=None,
                allow_bss: bool = True, resolve_flavor=None) -> QuoteResult:
    """Cotiza una lista de BillItems en Huawei Cloud.

    Las líneas cotizables (ECS, EVS, NAT, CCE, OBS, EIP, EIP bw) van a BSS.
    Las passthrough llevan el monto de origen directo y no se ratean.
    """
    if not items:
        raise QuoteError(
            "no se recibieron items para cotizar. "
            "El agente debe identificar los items del bill y pasarlos como lista."
        )

    cotizables, passthrough = build_quote_lines(items, region, resolve_flavor)

    result = QuoteResult(lines=[], billing_mode="on_demand")
    if cotizables:
        parcial = price_package(
            cotizables, region=region, billing_mode="on_demand",
            client=client, allow_bss=allow_bss,
        )
        result.lines.extend(parcial.lines)
        result.warnings.extend(parcial.warnings)
        result.source = parcial.source
    else:
        result.source = "cloud_bill"

    result.lines.extend(passthrough)
    result.totals = compute_totals(result.lines)

    pt_total = sum(ln.amount for ln in passthrough if ln.amount is not None)
    if pt_total > 0:
        result.warnings.append(
            f"Items marked as passthrough ({pt_total:.2f} USD) are priced at "
            "the source cloud cost — no direct Huawei Cloud equivalent was found. "
            "See the note on each line for the recommended Huawei service."
        )

    for ln in result.lines:
        if ln.amount is None and ln.error:
            result.warnings.append(f"{ln.label or ln.spec}: {ln.error}")

    return result


def bill_summary(items: list[BillItem]) -> dict:
    """Resumen para el modelo: cuántos items de cada kind, total origen."""
    by_kind: dict[str, list[BillItem]] = {}
    for item in items:
        by_kind.setdefault(item.kind, []).append(item)
    return {
        "kinds": {k: len(v) for k, v in sorted(by_kind.items())},
        "total_source_usd": round(sum(i.source_cost for i in items), 2),
        "total_items": len(items),
    }
