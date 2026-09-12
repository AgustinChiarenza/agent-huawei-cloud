"""Snapshot del inventario de la cuenta, cacheado por cuenta.

Cada consulta que necesita saber qué hay en la cuenta vuelve a listarla. Con
function calling eso empeoró: el agente encadena, así que un turno puede listar
recursos dos o tres veces — cada una es una llamada al SDK de Huawei, y el
usuario mira el spinner.

Este snapshot se toma una vez y vive `SNAPSHOT_TTL_SEC` — menos si hubo un
apply/destroy hace poco (ver `marcar_mutacion`). La key lleva huella de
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

# TTL adaptivo. Después de un `terraform apply`/`destroy` el inventario cambió
# y va a seguir cambiando un rato: las ECS tardan en pasar de BUILD a ACTIVE,
# y un apply suele venir seguido de otro. En esa ventana el snapshot de 120 s
# le mostraba al agente la cuenta de ANTES del apply ("no veo la VPC que
# acabás de crear"). Durante `VENTANA_MUTACION_SEC` desde la última mutación
# el TTL baja a `TTL_TRAS_MUTACION_SEC`; al mutar, además, se invalida lo
# cacheado para que la próxima consulta vaya a la cuenta sí o sí.
TTL_TRAS_MUTACION_SEC = 20.0
VENTANA_MUTACION_SEC = 600.0

_cache: dict[str, tuple[float, dict[str, Any]]] = {}
# Cuenta → monotonic de la última mutación de infra conocida.
_mutado: dict[str, float] = {}


def marcar_mutacion(cuenta: str | None = None) -> None:
    """Avisar que la infra de la cuenta cambió (apply/destroy exitoso).

    Sin `cuenta` se usa la del request. Sin credenciales no hay nada que
    marcar: el snapshot tampoco existe para esa situación.
    """
    if cuenta is None:
        from .. import obs_client

        try:
            cuenta = obs_client.account_fingerprint()
        except Exception:  # noqa: BLE001 — sin creds no hay snapshot que invalidar
            return
    _mutado[cuenta] = time.monotonic()
    _cache.pop(cuenta, None)
    logger.info("snapshot: infra mutada; se invalida y se acorta el TTL por %ds",
                int(VENTANA_MUTACION_SEC))


def ttl_para(cuenta: str, ahora: float | None = None) -> float:
    """TTL vigente para la cuenta: corto tras una mutación reciente, normal si no."""
    ahora = time.monotonic() if ahora is None else ahora
    ultima = _mutado.get(cuenta)
    if ultima is not None and ahora - ultima < VENTANA_MUTACION_SEC:
        return TTL_TRAS_MUTACION_SEC
    return SNAPSHOT_TTL_SEC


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
    if hit and not refrescar and ahora - hit[0] < ttl_para(cuenta, ahora):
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
    _mutado.clear()
