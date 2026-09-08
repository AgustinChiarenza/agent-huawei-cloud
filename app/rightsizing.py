"""Rightsizing de ECS: recomendar flavor downgrade para instancias con CPU baja.

Heurística de flavors: parsea `family.size.gen` (ej. s6.large.2 → s6, large, 2),
baja un rank en size (large → medium), valida que el candidate exista en el
catálogo de precios (`ecs_pricing.lookup_price`). Si el candidate no está o ya
es el más chico, no recomienda.

On-demand (endpoint `/api/finops/rightsizing`), NO es detector del loop —
golpearía CES 7d por ECS cada tick.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any

from . import credentials, ecs_pricing, observability_service

logger = logging.getLogger(__name__)

RIGHTSIZING_CPU_PCT = float(os.getenv("RIGHTSIZING_CPU_PCT", "20"))
RIGHTSIZING_WINDOW_DAYS = int(os.getenv("RIGHTSIZING_WINDOW_DAYS", "7"))
RIGHTSIZING_MAX_ECS = int(os.getenv("RIGHTSIZING_MAX_ECS", "20"))

# s6.large.2 → family=s6, size=large, gen=2
_FLAVOR_RE = re.compile(
    r"^(?P<family>[a-z]\d+)\.(?P<size>small|medium|large|xlarge|2xlarge|4xlarge)\.(?P<gen>\d+)$"
)
_SIZE_RANK = {"small": 1, "medium": 2, "large": 3, "xlarge": 4, "2xlarge": 5, "4xlarge": 6}
_RANK_SIZE = {v: k for k, v in _SIZE_RANK.items()}


def suggest_smaller_flavor(flavor: str | None, region: str | None) -> str | None:
    """Recomienda un flavor un rank más chico en la misma familia+gen.

    Valida que el candidate tenga precio en el catálogo. Devuelve None si:
    - el flavor no matchea el patrón esperado
    - ya es el más chico (small)
    - el candidate no está en el catálogo
    """
    if not flavor:
        return None
    m = _FLAVOR_RE.match(flavor)
    if not m:
        return None
    family, size, gen = m.group("family"), m.group("size"), m.group("gen")
    rank = _SIZE_RANK[size]
    if rank <= 1:
        return None  # ya es small
    candidate = f"{family}.{_RANK_SIZE[rank - 1]}.{gen}"
    if ecs_pricing.lookup_price(region, candidate) is None:
        return None
    return candidate


def _ecs_cpu_avg_7d(instance_id: str, region: str | None = None) -> float | None:
    """CPU avg de los últimos 7d para un ECS. None si no hay métricas.

    `region` es la del recurso, que con inventario multi-región no tiene por qué
    ser la del login: CloudEye es regional y desde la región equivocada esto
    devuelve vacío (o sea: "CPU baja" que en realidad es "no miré")."""
    window_min = RIGHTSIZING_WINDOW_DAYS * 24 * 60
    _get = credentials.en_region(observability_service.get_metric, region)
    try:
        m = _get("SYS.ECS", "cpu_util", "instance_id", instance_id, window_min=window_min)
        return observability_service._series_avg(m["points"])
    except Exception as e:  # noqa: BLE001
        logger.debug("rightsizing: CPU metric falló para %s: %s", instance_id, e)
        return None


def _monthly(region: str | None, flavor: str | None) -> float | None:
    p = ecs_pricing.lookup_price(region, flavor)
    if not p:
        return None
    monthly = p.get("monthly")
    if isinstance(monthly, (int, float)) and monthly > 0:
        return float(monthly)
    hourly = p.get("ondemand_hourly")
    if isinstance(hourly, (int, float)) and hourly > 0:
        return round(hourly * 730, 2)
    return None


def rightsizing_recommendations() -> list[dict[str, Any]]:
    """Lista ECS RUNNING con CPU avg < umbral y sugiere flavor más chico.

    Cada item: {id, name, flavor, region, cpu_avg, current_monthly,
    suggested_flavor, suggested_monthly, savings_monthly}.
    Defensivo: sin creds/sin métricas → skip silencioso.
    """
    try:
        resources = observability_service.list_resources(["ecs"])
    except Exception as e:  # noqa: BLE001
        logger.warning("rightsizing: list_resources falló: %s", e)
        return []

    out: list[dict[str, Any]] = []
    for r in resources:
        if (r.get("status") or "").upper() not in ("ACTIVE", "RUNNING"):
            continue
        flavor = r.get("flavor")
        region = r.get("region")
        cpu_avg = _ecs_cpu_avg_7d(r["id"], region)
        if cpu_avg is None or cpu_avg >= RIGHTSIZING_CPU_PCT:
            continue
        candidate = suggest_smaller_flavor(flavor, region)
        if not candidate:
            continue
        current_m = _monthly(region, flavor)
        candidate_m = _monthly(region, candidate)
        if current_m is None or candidate_m is None:
            continue
        savings = round(current_m - candidate_m, 2)
        if savings <= 0:
            continue  # el candidate es más caro o igual — no recomendar
        out.append({
            "id": r["id"],
            "name": r.get("name"),
            "flavor": flavor,
            "region": region,
            "cpu_avg": cpu_avg,
            "current_monthly": current_m,
            "suggested_flavor": candidate,
            "suggested_monthly": candidate_m,
            "savings_monthly": savings,
        })
        if len(out) >= RIGHTSIZING_MAX_ECS:
            break
    return out
