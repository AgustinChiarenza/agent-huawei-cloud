"""Estimación de Δ costo pre-apply a partir de `terraform plan -json`.

Parsea el JSON de un plan binario (`terraform show -json plan.tfplan`), mapea los
`resource_changes` de tipo `huaweicloud_compute_instance` al catálogo de precios
(`ecs_pricing.lookup_price`) y estima el delta mensual que el apply introduciría.

ECS se cotiza por `ecs_pricing.lookup_price` (catálogo estático) y, si ahí no
está, por el cotizador (`quote_pricing`: catálogo local con precios reales de
la región y BSS si hay credenciales). Los discos (`huaweicloud_evs_volume` y
el disco de sistema de la ECS) y las EIP (`huaweicloud_vpc_eip`, IP + ancho de
banda) van también por el cotizador. Defensivo: recursos sin precio →
`monthly: None`, no rompe el aggregate. Otros resource types se ignoran.

Presupuesto: con `TF_BUDGET_MONTHLY_USD` seteado, el resumen avisa cuando el
Δ del plan lo excede. Avisa, no bloquea: bloquear es de los guardrails.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from . import ecs_pricing, terraform_executor
from .quote_pricing import QuoteLine

logger = logging.getLogger(__name__)

# Horas/mes estándar de cloud (730 = 365*24/12). Importado de quote_pricing para
# que no haya dos constantes con el mismo valor que pueden divergir si alguien
# cambia una y no la otra.
from .quote_pricing import HOURS_PER_MONTH as _HOURS_PER_MONTH

# Resource types que sabemos mapear a precio.
_PRICED_TYPES = {
    "huaweicloud_compute_instance": "ecs",
    "huaweicloud_evs_volume": "evs",
    "huaweicloud_vpc_eip": "eip",
}

# Tope mensual en USD para avisar. 0 o vacío = sin presupuesto.
def presupuesto_mensual() -> float:
    try:
        return float(os.getenv("TF_BUDGET_MONTHLY_USD", "0") or 0)
    except ValueError:
        return 0.0


def _lineas_de(rtype: str, values: dict[str, Any], region: str | None) -> list[QuoteLine]:
    """Las QuoteLine que representan un resource del plan, para el cotizador.

    Un compute_instance es la ECS más su disco de sistema (y sus data_disks
    inline, si los declaró así); un evs_volume es un disco; una vpc_eip son
    dos productos (IP + ancho de banda), igual que en el cotizador.
    """
    region = region or ""
    out: list[QuoteLine] = []
    if rtype == "huaweicloud_compute_instance":
        sd_size = values.get("system_disk_size")
        sd_type = values.get("system_disk_type") or "GPSSD"
        if isinstance(sd_size, (int, float)) and sd_size > 0:
            out.append(QuoteLine(kind="evs", spec=str(sd_type), region=region, size=int(sd_size),
                                 label=f"system disk {sd_type} {int(sd_size)} GB"))
        for i, d in enumerate(values.get("data_disks") or [], 1):
            if not isinstance(d, dict):
                continue
            size, vtype = d.get("size"), d.get("type") or "GPSSD"
            if isinstance(size, (int, float)) and size > 0:
                out.append(QuoteLine(kind="evs", spec=str(vtype), region=region, size=int(size),
                                     label=f"data disk {i} {vtype} {int(size)} GB"))
    elif rtype == "huaweicloud_evs_volume":
        size, vtype = values.get("size"), values.get("volume_type") or "GPSSD"
        if isinstance(size, (int, float)) and size > 0:
            out.append(QuoteLine(kind="evs", spec=str(vtype), region=region, size=int(size),
                                 label=f"EVS {vtype} {int(size)} GB"))
    elif rtype == "huaweicloud_vpc_eip":
        pub = (values.get("publicip") or [{}])
        pub = pub[0] if isinstance(pub, list) and pub else (pub if isinstance(pub, dict) else {})
        ip_type = pub.get("type") or "5_bgp"
        bw = (values.get("bandwidth") or [{}])
        bw = bw[0] if isinstance(bw, list) and bw else (bw if isinstance(bw, dict) else {})
        out.append(QuoteLine(kind="eip", spec=str(ip_type), region=region, label=f"EIP {ip_type}"))
        mbps = bw.get("size")
        if isinstance(mbps, (int, float)) and mbps > 0:
            bw_spec = "19_sbgp" if str(ip_type).endswith("sbgp") else "19_bgp"
            out.append(QuoteLine(kind="eip_bw", spec=bw_spec, region=region, size=int(mbps),
                                 label=f"bandwidth {int(mbps)} Mbps"))
    return out


def _ratear(lines: list[QuoteLine], region: str | None) -> None:
    """Llena `amount` de las líneas con el cotizador: catálogo local primero,
    BSS si hay credenciales, catálogo estático como último recurso. Nunca
    levanta: un plan sin precio sigue siendo un plan."""
    if not lines or not region:
        return
    from . import quote_pricing

    try:
        quote_pricing.rate_on_demand(lines, region)
    except Exception as e:  # noqa: BLE001 — sin BSS ni DB, se sigue con el estático
        logger.debug("cost_estimate: rate_on_demand falló: %s", e)
    faltan = [ln for ln in lines if ln.amount is None]
    if faltan:
        try:
            quote_pricing.rate_from_catalog(faltan)
        except Exception as e:  # noqa: BLE001
            logger.debug("cost_estimate: rate_from_catalog falló: %s", e)


def _mensual_por_cotizador(rtype: str, values: dict[str, Any], region: str | None) -> float | None:
    """Mensual del resource (sin el compute de la ECS, que va por ecs_pricing).
    None si ninguna línea obtuvo precio."""
    lines = _lineas_de(rtype, values, region)
    _ratear(lines, region)
    con_precio = [ln.amount for ln in lines if ln.amount is not None]
    if not con_precio:
        return None
    return round(sum(con_precio), 2)


def _mensual_de(rtype: str, values: dict[str, Any], region: str | None) -> float | None:
    """Mensual de un resource del plan. ECS = compute (ecs_pricing, y si no
    está ahí el cotizador) + disco de sistema; el resto, por el cotizador."""
    total: float | None = None
    if rtype == "huaweicloud_compute_instance":
        flavor = _flavor_from_values(values)
        total = _monthly_from_price(ecs_pricing.lookup_price(region, flavor))
        if total is None and flavor and region:
            ln = QuoteLine(kind="ecs", spec=f"{flavor}.linux", region=region, label=f"ECS {flavor}")
            _ratear([ln], region)
            total = ln.amount
    extra = _mensual_por_cotizador(rtype, values, region)
    if extra is not None:
        total = round((total or 0.0) + extra, 2)
    return total


def _monthly_from_price(price: dict[str, Any] | None) -> float | None:
    """Monthly $ a partir de una entry de lookup_price. Prefiere `monthly` prepaid
    si existe; si no, ondemand_hourly × 730. None si no hay datos."""
    if not price:
        return None
    monthly = price.get("monthly")
    if isinstance(monthly, (int, float)) and monthly > 0:
        return float(monthly)
    hourly = price.get("ondemand_hourly")
    if isinstance(hourly, (int, float)) and hourly > 0:
        return round(hourly * _HOURS_PER_MONTH, 2)
    return None


def _flavor_from_values(values: dict[str, Any] | None) -> str | None:
    """Extrae el flavor de los valores de un resource del plan. Terraform usa
    `flavor_id` o `flavor_name` según el provider."""
    if not values:
        return None
    return values.get("flavor_id") or values.get("flavor_name")


def _region_from_values(values: dict[str, Any] | None) -> str | None:
    """Extrae la región. Puede venir como `region` (resource-level) o inferirse
    del AZ (`availability_zone`)."""
    if not values:
        return None
    region = values.get("region")
    if region:
        return region
    az = values.get("availability_zone") or values.get("OS-EXT-AZ:placement_availability_zone")
    if az:
        return ecs_pricing.region_from_az(az)
    return None


async def parse_plan_json(work_dir: Path) -> dict | None:
    """Corre `terraform show -json plan.tfplan` y devuelve el JSON parseado.

    Requiere que exista `plan.tfplan` en work_dir (generado por `tf_plan_out`).
    Devuelve None si el comando falla o el stdout no es JSON válido.
    """
    result = await terraform_executor.run_terraform(
        "show", work_dir, extra_args=["-json", "plan.tfplan"]
    )
    if not result.success:
        logger.debug("cost_estimate: terraform show -json falló: %s", result.stderr[:200])
        return None
    try:
        return json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError) as e:
        logger.warning("cost_estimate: no se pudo parsear plan JSON: %s", e)
        return None


def estimate_plan_delta(plan_json: dict | None) -> dict[str, Any]:
    """Estima el Δ costo mensual de un plan.

    Recorre `resource_changes[]`, para cada create/delete de un resource type con
    precio conocido, lookup del flavor + región → monthly. `monthly_delta` = suma de
    creates - suma de deletes.

    Retorna::
        {
          "items": [{address, type, action, flavor, region, monthly}],
          "created_count": int, "deleted_count": int,
          "monthly_delta": float | None,  # None si ningún item tuvo precio
          "priced_count": int, "unpriced_count": int,
        }
    """
    empty = {
        "items": [], "created_count": 0, "deleted_count": 0,
        "monthly_delta": 0.0, "priced_count": 0, "unpriced_count": 0,
    }
    if not plan_json:
        return empty

    changes = plan_json.get("resource_changes") or []
    items: list[dict[str, Any]] = []
    priced_total = 0.0
    priced_count = 0
    unpriced_count = 0
    created_count = 0
    deleted_count = 0

    for ch in changes:
        rtype = ch.get("type")
        if rtype not in _PRICED_TYPES:
            continue
        change = ch.get("change") or {}
        actions = change.get("actions") or []
        # "create" → after; "delete" → before. "update" → after (precio nuevo, sin delta de qty).
        if "create" in actions:
            action = "create"
            values = change.get("after") or {}
            created_count += 1
        elif "delete" in actions:
            action = "delete"
            values = change.get("before") or {}
            deleted_count += 1
        elif "update" in actions:
            # update de flavor: delta = after - before.
            action = "update"
            values = change.get("after") or {}
        else:
            continue

        flavor = _flavor_from_values(values)
        region = _region_from_values(values)
        monthly = _mensual_de(rtype, values, region)

        # Para delete, el delta es negativo. Para update, restar before.
        if action == "delete":
            delta = -(monthly or 0.0)
        elif action == "update":
            before = change.get("before") or {}
            before_monthly = _mensual_de(rtype, before, _region_from_values(before))
            delta = (monthly or 0.0) - (before_monthly or 0.0)
        else:
            delta = monthly or 0.0

        if monthly is not None:
            priced_count += 1
            priced_total += delta
        else:
            unpriced_count += 1
            # Si es un update y el flavor nuevo no se pudo pricear, el viejo
            # igual se va — restar before_monthly del total para que no
            # quede como si el flavor anterior siguiera cotizado.
            if action == "update" and before_monthly is not None:
                priced_total -= before_monthly

        items.append({
            "address": ch.get("address"),
            "type": rtype,
            "action": action,
            "flavor": flavor,
            "region": region,
            "monthly": monthly,
            "delta": round(delta, 2) if monthly is not None else None,
        })

    return {
        "items": items,
        "created_count": created_count,
        "deleted_count": deleted_count,
        "monthly_delta": round(priced_total, 2),
        "priced_count": priced_count,
        "unpriced_count": unpriced_count,
    }


def format_estimate(delta: dict[str, Any]) -> str:
    """Human-readable: '💰 Este plan suma ~$12.40/mes (2 ECS creados, 1 eliminado)'.
    String vacío si no hay items o delta == 0 y no hay creates/deletes."""
    if not delta or not delta.get("items"):
        return ""
    created = delta.get("created_count", 0)
    deleted = delta.get("deleted_count", 0)
    monthly_delta = delta.get("monthly_delta", 0.0)
    if abs(monthly_delta) < 0.01 and not created and not deleted:
        return ""

    parts: list[str] = []
    if monthly_delta > 0:
        parts.append(f"💰 Este plan **suma ~${monthly_delta:.2f}/mes**")
    elif monthly_delta < 0:
        parts.append(f"💰 Este plan **ahorra ~${abs(monthly_delta):.2f}/mes**")
    else:
        parts.append("💰 Este plan **no cambia el costo mensual**")

    detail: list[str] = []
    if created:
        detail.append(f"{created} recurso{'s' if created != 1 else ''} creado{'s' if created != 1 else ''}")
    if deleted:
        detail.append(f"{deleted} eliminado{'s' if deleted != 1 else ''}")
    if detail:
        parts.append("(" + ", ".join(detail) + ")")

    unpriced = delta.get("unpriced_count", 0)
    if unpriced:
        parts.append(f"[{unpriced} sin precio en catálogo]")

    texto = " ".join(parts)
    presupuesto = presupuesto_mensual()
    if presupuesto > 0 and monthly_delta > presupuesto:
        texto += (
            f"\n⚠️ **Excede el presupuesto** de ${presupuesto:.2f}/mes "
            f"por ${monthly_delta - presupuesto:.2f}. Revisá flavors y discos antes del apply."
        )
    return texto


def excede_presupuesto(delta: dict[str, Any] | None) -> bool:
    presupuesto = presupuesto_mensual()
    return bool(presupuesto > 0 and delta and (delta.get("monthly_delta") or 0.0) > presupuesto)


async def estimar_conversacion(conversation_id: int) -> dict[str, Any]:
    """Plan + estimación para la tool del agente. Corre `terraform init` si el
    work dir no fue inicializado, `plan -out`, `show -json` y estima.

    Devuelve un dict listo para el modelo: items, Δ mensual, presupuesto y el
    mismo texto que ve el usuario en el pipeline. `error` si no hay Terraform.
    """
    files = terraform_executor.read_files(conversation_id)
    if not files:
        return {"ok": False, "error": "No hay archivos Terraform en esta conversación: "
                                      "primero pedí que se genere la infra."}
    work_dir = terraform_executor.get_work_dir(conversation_id)
    if not (work_dir / ".terraform").is_dir():
        init = await terraform_executor.tf_init(conversation_id)
        if not init.success:
            return {"ok": False, "error": f"terraform init falló: {init.stderr[:400]}"}
    plan = await terraform_executor.tf_plan_out(conversation_id)
    if not plan.success:
        return {"ok": False, "error": f"terraform plan falló: {terraform_executor.extract_error_summary(plan)[:600]}"}
    delta = estimate_plan_delta(await parse_plan_json(work_dir))
    presupuesto = presupuesto_mensual()
    return {
        "ok": True,
        "result": {
            "items": delta["items"],
            "monthly_delta_usd": delta["monthly_delta"],
            "recursos_creados": delta["created_count"],
            "recursos_eliminados": delta["deleted_count"],
            "sin_precio": delta["unpriced_count"],
            "presupuesto_mensual_usd": presupuesto or None,
            "excede_presupuesto": excede_presupuesto(delta),
            "resumen": format_estimate(delta) or "El plan no crea ni elimina recursos con precio.",
        },
    }
