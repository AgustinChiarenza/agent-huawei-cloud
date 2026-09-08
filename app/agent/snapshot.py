"""Snapshot del inventario de la cuenta, cacheado por cuenta.

Cada consulta que necesita saber qué hay en la cuenta vuelve a listarla. Con
function calling eso empeoró: el agente encadena, así que un turno puede listar
recursos dos o tres veces — cada una es una llamada al SDK de Huawei, y el
usuario mira el spinner.

Este snapshot se toma una vez y vive `SNAPSHOT_TTL_SEC`. La key lleva huella de
cuenta, igual que el resto de los caches: sin esa dimensión, el inventario de un
tenant se le sirve al siguiente.

No reemplaza a las tools: cuando el usuario pregunta algo puntual, el agente
consulta. Esto es para que arranque sabiendo qué hay, en vez de descubrirlo.
"""
from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

SNAPSHOT_TTL_SEC = 120.0

_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def _resumir(recursos: list[dict]) -> dict[str, Any]:
    """Conteo por tipo y por región. Lo que sirve para orientarse, no el detalle."""
    por_tipo: dict[str, int] = {}
    por_region: dict[str, int] = {}
    for r in recursos:
        por_tipo[r.get("type") or "?"] = por_tipo.get(r.get("type") or "?", 0) + 1
        if r.get("region"):
            por_region[r["region"]] = por_region.get(r["region"], 0) + 1
    return {
        "total": len(recursos),
        "por_tipo": dict(sorted(por_tipo.items(), key=lambda kv: -kv[1])),
        "por_region": por_region,
    }


def obtener(refrescar: bool = False) -> dict[str, Any] | None:
    """Snapshot de la cuenta del request. None si no hay credenciales.

    Síncrono: el SDK de Huawei lo es. Llamar desde un thread.
    """
    from .. import obs_client, observability_service

    try:
        cuenta = obs_client.account_fingerprint()
    except Exception:  # noqa: BLE001 — sin creds no hay nada que fotografiar
        return None

    ahora = time.monotonic()
    hit = _cache.get(cuenta)
    if hit and not refrescar and ahora - hit[0] < SNAPSHOT_TTL_SEC:
        return hit[1]

    try:
        recursos = observability_service.list_resources()
    except Exception as e:  # noqa: BLE001 — el agente sigue sin snapshot
        logger.warning("snapshot: no se pudo listar la cuenta: %s", e)
        return hit[1] if hit else None

    snap = _resumir(recursos)
    snap["tomado_en"] = int(time.time())
    _cache[cuenta] = (ahora, snap)
    logger.info("snapshot: %d recursos, %d tipos", snap["total"], len(snap["por_tipo"]))
    return snap


def como_texto(snap: dict[str, Any] | None) -> str:
    """El snapshot en una línea, para el contexto del modelo."""
    if not snap or not snap.get("total"):
        return ""
    tipos = ", ".join(f"{n} {t}" for t, n in list(snap["por_tipo"].items())[:8])
    regiones = ", ".join(snap.get("por_region", {})) or "sin región"
    return (
        f"Inventario actual de la cuenta: {snap['total']} recursos ({tipos}) "
        f"en {regiones}. Si necesitás el detalle, consultalo con las herramientas."
    )


def limpiar_cache() -> None:
    _cache.clear()
