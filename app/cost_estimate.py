"""Estimación de Δ costo pre-apply a partir de `terraform plan -json`.

Parsea el JSON de un plan binario (`terraform show -json plan.tfplan`), mapea los
`resource_changes` de tipo `huaweicloud_compute_instance` al catálogo de precios
(`ecs_pricing.lookup_price`) y estima el delta mensual que el apply introduciría.

Solo ECS en v1 (es el catálogo que tenemos). Defensivo: recursos sin precio →
`monthly: None`, no rompe el aggregate. Otros resource types se ignoran (no catálogo).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from . import ecs_pricing, terraform_executor

logger = logging.getLogger(__name__)

# Horas/mes estándar de cloud (730 = 365*24/12). Importado de quote_pricing para
# que no haya dos constantes con el mismo valor que pueden divergir si alguien
# cambia una y no la otra.
from .quote_pricing import HOURS_PER_MONTH as _HOURS_PER_MONTH

# Resource types que sabemos mapear a precio. v1: solo ECS compute instance.
_PRICED_TYPES = {
    "huaweicloud_compute_instance": "ecs",
}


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
        price = ecs_pricing.lookup_price(region, flavor)
        monthly = _monthly_from_price(price)

        # Para delete, el delta es negativo. Para update, restar before.
        if action == "delete":
            delta = -(monthly or 0.0)
        elif action == "update":
            before_monthly = _monthly_from_price(
                ecs_pricing.lookup_price(
                    _region_from_values(change.get("before") or {}),
                    _flavor_from_values(change.get("before") or {}),
                )
            )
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
        detail.append(f"{created} ECS creado{'s' if created != 1 else ''}")
    if deleted:
        detail.append(f"{deleted} eliminado{'s' if deleted != 1 else ''}")
    if detail:
        parts.append("(" + ", ".join(detail) + ")")

    unpriced = delta.get("unpriced_count", 0)
    if unpriced:
        parts.append(f"[{unpriced} sin precio en catálogo]")

    return " ".join(parts)
