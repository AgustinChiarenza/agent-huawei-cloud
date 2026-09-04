"""
Catálogo de precios ECS desde el export JSON de Huawei (price list).

El export es { "<region>": [ {resourceSpecCode, region, ONDEMAND, MONTHLY_1,
YEARLY_1[, YEARLY_2, YEARLY_3, RI-...-price, ...]}, ... ] }.

Lookup robusto por (region, flavor): el flavor del ECS (ej. s6.large.2) no
matchea exacto el resourceSpecCode del export (siempre tiene sufijo .linux /
.windows / .byol). Se prueba: exacto → flavor+".linux" → cualquier flavor+".*"
(preferido .linux). Región exacta primero, fallback cualquier región.

Cargado una sola vez (lazy) y cacheado. Path por env ECS_PRICES_PATH.
"""

from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "ecsExport.json"
)


@lru_cache(maxsize=1)
def _catalog() -> dict[str, dict[str, dict[str, Any]]]:
    """Devuelve {region: {resourceSpecCode: entry}}. Cacheado."""
    path = os.environ.get("ECS_PRICES_PATH", DEFAULT_PATH)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        logger.warning("Catálogo ECS no encontrado en %s — billing sin precios.", path)
        return {}
    except Exception as e:  # noqa: BLE001
        logger.warning("No se pudo leer catálogo ECS %s: %s", path, e)
        return {}

    by_region: dict[str, dict[str, dict[str, Any]]] = {}
    for region, items in raw.items():
        if not isinstance(items, list):
            continue
        bucket = by_region.setdefault(region, {})
        for it in items:
            spec = it.get("resourceSpecCode")
            if not spec:
                continue
            # Si hay duplicado (ej. .linux y .byol), quedarse con el primero
            bucket.setdefault(spec, it)
    logger.info("Catálogo ECS cargado: %d regiones desde %s", len(by_region), path)
    return by_region


def _entry_for_region(region: str | None, flavor: str | None) -> dict[str, Any] | None:
    """Match robusto dentro de una región. Devuelve la entry cruda o None."""
    if not flavor:
        return None
    cat = _catalog()
    bucket = cat.get(region or "") if region else None
    candidates = [bucket] if bucket else []
    # Si la región no existe, probar todas (fallback).
    if not bucket:
        candidates = list(cat.values())

    suffixes = ["", ".linux", ".windows", ".byol"]
    for b in candidates:
        if not b:
            continue
        # 1) exacto y variantes con sufijo conocido
        for suf in suffixes:
            e = b.get(flavor + suf)
            if e:
                return e
        # 2) cualquier spec que empiece con flavor + "." (prefiere .linux)
        prefix = flavor + "."
        matches = [s for s in b if s.startswith(prefix)]
        if matches:
            for s in matches:
                if s.endswith(".linux"):
                    return b[s]
            return b[matches[0]]
    return None


def lookup_price(region: str | None, flavor: str | None) -> dict[str, Any] | None:
    """Devuelve {ondemand_hourly, monthly, yearly, ri_hourly, currency?} o None.

    ONDEMAND = precio hora pay-per-use. MONTHLY_1 = mes prepaid. YEARLY_1 = año
    prepaid. RI-1_3-NO_UPFRONT-price = precio hora efectivo RI 1y no-upfront.
    """
    e = _entry_for_region(region, flavor)
    if not e:
        return None

    def num(*keys: str) -> float | None:
        for k in keys:
            v = e.get(k)
            if isinstance(v, (int, float)) and v > 0:
                return float(v)
        return None

    return {
        "ondemand_hourly": num("ONDEMAND"),
        "monthly": num("MONTHLY_1"),
        "yearly": num("YEARLY_1", "YEARLY_2", "YEARLY_3"),
        "ri_hourly": num("RI-1_3-NO_UPFRONT-price", "RI-3_3-NO_UPFRONT-price"),
        "resource_spec": e.get("resourceSpecCode"),
        "region": e.get("region") or region,
    }


def region_from_az(az: str | None, fallback: str | None = None) -> str | None:
    """cn-southwest-2a → cn-southwest-2. Strip trailing letters."""
    if not az:
        return fallback
    r = az
    while r and r[-1].isalpha() and len(r) > 1:
        # solo strip si lo que queda sigue pareciendo región (contiene un dígito)
        candidate = r[:-1]
        if any(ch.isdigit() for ch in candidate):
            r = candidate
        else:
            break
    return r or fallback
