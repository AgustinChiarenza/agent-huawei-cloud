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
    compute_totals_by_status,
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
    kind: str            # ecs, evs, nat, nat_data, eip, eip_bw, vpn, cce, obs_storage, obs_bw, rds, rds_storage, cbr, elb, elb_data, vpcep, vpcep_data, er, er_data, functiongraph, dataarts, passthrough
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
    # Reconciliación: referencia al renglón del bill y arquitectura de origen.
    source_ref: str = ""
    arch: str = ""
    # Bug 4: si la instancia tiene volúmenes EBS asociados en el bill, no hay
    # que agregar un system disk asumido — se estaría pagando el disco dos veces.
    has_system_disk: bool = True


# --- Conversión a QuoteLines ------------------------------------------------

def build_quote_lines(items: list[BillItem], region: str,
                      resolve_flavor=None) -> tuple[list[QuoteLine], list[QuoteLine], list[QuoteLine]]:
    """Convierte BillItems a QuoteLines.

    Devuelve (cotizables, passthrough, not_covered). Las cotizables van a BSS;
    las passthrough ya tienen el monto de origen puesto y no se ratean; las
    not_covered no tienen mapeo definido y llevan el costo de origen con status
    NOT_COVERED para que la reconciliación las cuente.

    `resolve_flavor` es opcional: la función del flavor_resolver. Si no se
    pasa o falla, el ECS cae a passthrough con el costo de origen.
    """
    cotizables: list[QuoteLine] = []
    passthrough: list[QuoteLine] = []
    not_covered: list[QuoteLine] = []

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
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "nat":
            cotizables.append(QuoteLine(
                kind="nat", spec="nat", region=region,
                qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "nat_data":
            cotizables.append(QuoteLine(
                kind="nat_data", spec="nat", region=region,
                size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "eip":
            cotizables.append(QuoteLine(
                kind="eip", spec="5_bgp", region=region,
                qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "eip_bw":
            cotizables.append(QuoteLine(
                kind="eip_bw", spec="19_bgp", region=region,
                size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "vpn":
            # VPN no tiene equivalente directo en Huawei Cloud que se ratee en
            # BSS — va como passthrough con el costo de origen. Antes se agregaba
            # una línea a `cotizables` con kind="passthrough", lo que la mandaba
            # a BSS (que no sabe ratearla) y quedaba como línea sin precio.
            passthrough.append(QuoteLine(
                kind="passthrough", spec="vpn", region=region,
                qty=item.qty, label=item.label, note=item.note or
                "VPN → Huawei Cloud VPN Gateway",
                amount=item.source_cost, currency="USD", source="cloud_bill",
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "cce":
            cotizables.append(QuoteLine(
                kind="cce", spec="cce", region=region,
                qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "obs_storage":
            cotizables.append(QuoteLine(
                kind="obs_storage", spec="STANDARD", region=region,
                size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "obs_bw":
            # Egress de OBS (tráfico saliente a internet) — se cotiza por GB
            # transferido, NO por Mbps de ancho de banda. Es distinto de eip_bw
            # (que es la IP elástica con banda asignada). S3 egress → obs_bw.
            cotizables.append(QuoteLine(
                kind="obs_bw", spec="internet", region=region,
                size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "rds":
            cotizables.append(QuoteLine(
                kind="rds", spec=item.spec or "rds", region=region,
                qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "rds_storage":
            # El spec defaultea a rds.storage.ssd (lo que hay en la DB). Antes
            # era "rds.storage" que no matcheaba ninguna key del catálogo y RDS
            # storage nunca se cotizaba.
            cotizables.append(QuoteLine(
                kind="rds_storage", spec=item.spec or "rds.storage.ssd", region=region,
                size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "cbr":
            # CBR (Cloud Backup and Recovery) — passthrough con nota.
            _add_passthrough(passthrough, item, region)
        elif item.kind == "vpcep":
            # VPC Endpoint — BSS lo ratea (vpcep.basic = $0.014/h, verificado
            # 2026-09-14). El spec aparece con charge_mode=3 pero el rating
            # on-demand funciona.
            cotizables.append(QuoteLine(
                kind="vpcep", spec=item.spec or "vpcep.basic", region=region,
                qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "elb":
            # ELB v2 shared load balancer — precio de la calculadora pública
            # (elbv2.basic.default = $0.053/h, 2026-09-14). BSS no lo ratea,
            # el cotizador hace fallback al catálogo local.
            cotizables.append(QuoteLine(
                kind="elb", spec=item.spec or "elbv2.basic.default", region=region,
                qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "elb_data":
            # Tráfico/LCU del ELB — va como cotizable con tamaño (GB procesados).
            cotizables.append(QuoteLine(
                kind="elb_data", spec=item.spec or "elbv2.basic.default", region=region,
                size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "er":
            # Enterprise Router attachment — precio de la calculadora pública
            # (er.vpc.attachment = $0.06/h, 2026-09-14).
            cotizables.append(QuoteLine(
                kind="er", spec=item.spec or "er.vpc.attachment", region=region,
                qty=item.qty, label=item.label, note=item.note,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "er_data":
            # Tráfico del ER — va como cotizable con tamaño (GB transferidos).
            cotizables.append(QuoteLine(
                kind="er_data", spec=item.spec or "er.vpc.attachment.traffic", region=region,
                size=int(item.size or 0), label=item.label,
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "functiongraph":
            # FunctionGraph — pricing por uso (per-invocation). El catálogo
            # local tiene hourly_price=0 porque el costo real depende de
            # invocaciones × tiempo de ejecución, no de horas de instancia.
            cotizables.append(QuoteLine(
                kind="functiongraph", spec=item.spec or "functionstage", region=region,
                qty=item.qty, label=item.label, note=item.note or
                "pricing por uso (per-invocation)",
                source_cost=item.source_cost, source_ref=item.source_ref,
            ))
        elif item.kind == "dataarts":
            # DataArts Studio es un paquete gestionado con precio mensual fijo,
            # no un servicio on-demand horario. Paquetes de la calculadora
            # pública (2026-09-14): starter $428/mes, professional $786/mes,
            # enterprise $3144/mes + add-ons (scheduler, catalog, etc.).
            # Va como passthrough con nota del paquete starter.
            nota_pkg = "DataArts Studio: paquete gestionado — starter $428/mes, professional $786/mes (calculadora pública Huawei)"
            if item.note:
                item.note = f"{item.note} · {nota_pkg}"
            else:
                item.note = nota_pkg
            _add_passthrough(passthrough, item, region)
        elif item.kind == "vpcep_data":
            # VPCEP data (tráfico) — no se puede ratear, va como passthrough.
            _add_passthrough(passthrough, item, region)
        else:
            # Sin mapeo definido: NOT_COVERED, no passthrough. Es distinto:
            # passthrough es "se copia el costo porque no hay equivalente
            # directo"; not_covered es "no se definió qué hacer con esto".
            _add_not_covered(not_covered, item, region)

    return cotizables, passthrough, not_covered


def _add_passthrough(out: list[QuoteLine], item: BillItem, region: str) -> None:
    """Una línea que no se puede ratear en BSS: lleva el costo de origen directo."""
    out.append(QuoteLine(
        kind="passthrough", spec=item.spec or "n/a", region=region,
        qty=item.qty, size=int(item.size) if item.size is not None else None,
        label=item.label,
        amount=item.source_cost, currency="USD", source="cloud_bill",
        note=item.note,
        source_cost=item.source_cost, source_ref=item.source_ref,
    ))


def _add_not_covered(out: list[QuoteLine], item: BillItem, region: str) -> None:
    """Una línea sin mapeo definido: NOT_COVERED, no passthrough.

    Sin mapeo es distinto de passthrough: passthrough es "hay equivalente pero
    no se cotiza" (VPN, CBR); not_covered es "no se definió qué hacer con esto".
    Lleva el costo de origen para que la reconciliación lo cuente.
    """
    out.append(QuoteLine(
        kind="passthrough", spec=item.spec or "n/a", region=region,
        qty=item.qty, size=int(item.size) if item.size is not None else None,
        label=item.label,
        amount=item.source_cost, currency="USD", source="cloud_bill",
        note=item.note or "no mapping defined — review manually",
        source_cost=item.source_cost, source_ref=item.source_ref,
    ))


def _es_burstable(spec: str) -> bool:
    """Clasifica si una instancia origen es burstable/flex por su family.

    t2, t3, t4g, *-flex → no dedicada. Reemplazar un t3 por vCPU dedicada no
    es equivalencia, es un upgrade encubierto que infla la cotización.
    """
    family = spec.split(".")[0].lower() if spec else ""
    if family in ("t2", "t3", "t4g", "t4", "t3a"):
        return True
    return "flex" in spec.lower()


def _build_ecs(cotizables: list, passthrough: list, item: BillItem,
               region: str, resolve_flavor) -> None:
    """Resuelve el flavor de Huawei para un ECS y arma las líneas."""
    if resolve_flavor is None or item.vcpus is None or item.ram_gb is None:
        _add_passthrough(passthrough, item, region)
        return
    source_burstable = _es_burstable(item.spec)
    try:
        r = resolve_flavor(region=region, vcpus=item.vcpus,
                           ram_gb=item.ram_gb, os_type=item.os_type,
                           source_burstable=source_burstable)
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
    # Bug 4: si la instancia tiene volúmenes EBS asociados en el bill, no
    # agregamos un system disk asumido — se estaría pagando el disco dos veces.
    if not item.has_system_disk:
        lns = [ln for ln in lns if ln.kind != "evs"
               or not ln.label.startswith("System disk")]
    for ln in lns:
        ln.group = item.label
        # Solo la línea de compute lleva el source_cost del item original.
        # Las líneas auto-generadas (system disk, windows_license) no existen
        # en la factura de origen — ponerles el mismo source_cost infla
        # coverage_pct (200% en vez de 100%) y duplica la reconciliación.
        ln.source_cost = item.source_cost if ln.kind == "ecs" else 0.0
        ln.source_ref = item.source_ref
        ln.arch = getattr(r.elegido.flavor, "arch", "") or ""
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

    Las líneas cotizables (ECS, EVS, NAT, CCE, OBS, EIP, EIP bw, RDS) van a BSS.
    Las passthrough llevan el monto de origen directo y no se ratean.
    Las not_covered no tienen mapeo definido y se cuentan en la reconciliación.
    """
    if not items:
        raise QuoteError(
            "no se recibieron items para cotizar. "
            "El agente debe identificar los items del bill y pasarlos como lista."
        )

    cotizables, passthrough, not_covered = build_quote_lines(items, region, resolve_flavor)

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
    result.lines.extend(not_covered)

    # Windows license: si BSS no la rateó (amount=None), la licencia va
    # incluida en el precio del ECS en Huawei Cloud — sacar la línea suelta
    # para que no aparezca como passthrough sin precio en el Excel.
    win_unpriced = [
        ln for ln in result.lines
        if ln.kind == "windows_license" and ln.amount is None
    ]
    if win_unpriced:
        result.lines = [ln for ln in result.lines if ln not in win_unpriced]
        for ln in win_unpriced:
            ecs = next(
                (e for e in result.lines
                 if e.kind == "ecs" and e.group == ln.group),
                None,
            )
            if ecs is not None:
                ecs.note = (ecs.note + " · " if ecs.note else "") + (
                    "Windows license included in instance price"
                )

    # --- Fallback a source_cost para cotizables sin precio -------------------
    # Si una línea cotizable (ELB, VPCEP, ER, etc.) no consiguió precio en
    # BSS ni en el catálogo, pero tiene source_cost de origen, usar ese costo
    # como monto de passthrough. Sin esto, la línea queda "pendiente" sin
    # precio y el usuario no ve cuánto era en la nube de origen.
    for ln in result.lines:
        if ln.amount is None and ln.source_cost and ln.source_cost > 0:
            ln.amount = ln.source_cost
            ln.currency = "USD"
            ln.source = "cloud_bill"
            ln.note = (ln.note + " · " if ln.note else "") + (
                "sin precio en catálogo — se usa el costo de origen"
            )

    # --- Reconciliación: clasificar cada línea con status -------------------
    # Las cotizables que obtuvieron precio → QUOTED; las que no → PASSTHROUGH
    # (BSS no respondió, cae al catálogo o queda sin precio).
    for ln in result.lines:
        if ln.status:
            continue  # ya clasificada (passthrough/not_covered la traen)
        if ln.amount is not None and ln.source != "cloud_bill":
            ln.status = "QUOTED"
        elif ln.amount is not None and ln.source == "cloud_bill":
            ln.status = "PASSTHROUGH"
        else:
            ln.status = "PASSTHROUGH"

    # Las líneas de passthrough y not_covered ya tienen status seteado abajo.
    for ln in passthrough:
        ln.status = "PASSTHROUGH"
    for ln in not_covered:
        ln.status = "NOT_COVERED"

    # Totales separados por status.
    result.quoted_totals, result.passthrough_totals, result.not_covered_totals = (
        compute_totals_by_status(result.lines)
    )
    result.totals = compute_totals(result.lines)

    # Coverage: % de la factura efectivamente cotizado contra Huawei.
    total_source = sum(i.source_cost for i in items)
    quoted_source = sum(
        ln.source_cost for ln in result.lines if ln.status == "QUOTED"
    )
    if total_source > 0:
        result.coverage_pct = round(quoted_source / total_source * 100, 1)

    # Assert de reconciliación: la suma de los source_cost de todos los items
    # tiene que aparecer en alguna de las tres categorías. Si no cierra, warning.
    pt_total = sum(ln.amount for ln in passthrough if ln.amount is not None)
    nc_total = sum(ln.amount for ln in not_covered if ln.amount is not None)
    if pt_total > 0:
        result.warnings.append(
            f"Items marked as passthrough ({pt_total:.2f} USD) are priced at "
            "the source cloud cost — no direct Huawei Cloud equivalent was found. "
            "See the note on each line for the recommended Huawei service."
        )
    if nc_total > 0:
        result.warnings.append(
            f"Items not covered ({nc_total:.2f} USD) have no mapping defined — "
            "they are included for reconciliation but not quoted."
        )

    # Reconciliación: si el total de origen no aparece en ninguna categoría,
    # faltan items — avisarle al agente para que los pase.
    # Sumar solo USD — total_source siempre está en USD. Mezclar USD+CNY
    # da un número sin sentido y dispara warnings espurios.
    priced_total = result.totals.get("USD", 0.0)
    if total_source > 0 and priced_total > 0:
        ratio = priced_total / total_source
        if ratio < 0.5:
            result.warnings.append(
                f"ATENCIÓN: el total cotizado ({priced_total:.2f}) es "
                f"{int((1 - ratio) * 100)}% menor que el total de origen "
                f"({total_source:.2f}). Faltan items — pasá TODOS los "
                f"items, incluyendo passthrough con source_cost."
            )

    for ln in result.lines:
        if ln.amount is None and ln.error:
            result.warnings.append(f"{ln.label or ln.spec}: {ln.error}")

    # Deduplicar warnings — el mismo motivo puede aparecer varias veces
    # (una por línea sin precio) y satura el bloque Notes del Excel.
    if result.warnings:
        seen: set[str] = set()
        deduped: list[str] = []
        for w in result.warnings:
            if w not in seen:
                seen.add(w)
                deduped.append(w)
        result.warnings = deduped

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
