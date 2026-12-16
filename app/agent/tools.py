"""Puente entre las tools del MCP y el formato de function calling del modelo.

Hasta ahora el modelo no sabía que las 41 tools del MCP existían: una regex
elegía por él (`mcp_client.decide_tool`). Esto le pasa el catálogo real —el que
devuelve `tools/list`, con su JSON Schema— para que decida él.

Dos cosas que NO cambian al hacerlo:

- La allowlist read-only sigue siendo la barrera. Acá se usa para filtrar lo que
  el modelo llega a ver, y `mcp_client.call_tool` la vuelve a chequear antes de
  ejecutar. Que el modelo no vea una tool de escritura no alcanza: podría
  pedirla igual, inventando el nombre.
- Las de escritura se piden aparte (`tools_de_escritura`) y sólo las listadas
  en `api_tools.MCP_ESCRITURA`: el modelo las ve, pero ejecutarlas pasa por el
  arnés de permisos (`api_tools.ejecutar`), no por `call_tool` directo.
"""
from __future__ import annotations

import logging
import time

from .. import mcp_client

logger = logging.getLogger(__name__)

# El catálogo del MCP no cambia entre requests; pedirlo en cada turno agrega una
# vuelta de red al camino caliente del chat.
_CACHE_TTL_SEC = 300.0
_cache: dict[str, tuple[float, list[dict]]] = {}


def _a_formato_openai(tool: dict) -> dict | None:
    """Convierte una tool del MCP a una definición de function calling.

    El MCP ya publica JSON Schema en `inputSchema`, que es exactamente lo que
    espera el campo `parameters`: no hay que traducir tipos.
    """
    nombre = tool.get("name")
    if not nombre:
        return None
    schema = tool.get("inputSchema") or {"type": "object", "properties": {}}
    return {
        "type": "function",
        "function": {
            "name": nombre,
            "description": (tool.get("description") or "").strip()[:1024],
            "parameters": schema,
        },
    }


async def tools_disponibles(url: str | None = None, refrescar: bool = False) -> list[dict]:
    """Catálogo de tools que el modelo puede pedir, en formato OpenAI.

    Sólo las read-only: la lista completa incluye create/delete/update, que el
    agente no invoca nunca.
    """
    url = url or mcp_client.MCP_HUAWEI_URL
    if not url:
        return []

    ahora = time.monotonic()
    hit = _cache.get(url)
    if hit and not refrescar and ahora - hit[0] < _CACHE_TTL_SEC:
        return hit[1]

    try:
        crudas = await mcp_client.list_tools(url)
    except Exception as e:  # noqa: BLE001 — sin catálogo el agente sigue andando
        logger.warning("agent.tools: no se pudo listar tools de %s: %s", url, e)
        return hit[1] if hit else []

    permitidas = [t for t in crudas if t.get("name") in mcp_client._HWC_READONLY_TOOLS]
    definiciones = [d for d in (_a_formato_openai(t) for t in permitidas) if d]
    bloqueadas = len(crudas) - len(permitidas)
    logger.info(
        "agent.tools: %d tools expuestas al modelo (%d de escritura filtradas)",
        len(definiciones), bloqueadas,
    )
    _cache[url] = (ahora, definiciones)
    return definiciones


_cache_escritura: dict[str, tuple[float, list[dict]]] = {}


async def tools_de_escritura(url: str | None = None) -> list[dict]:
    """Las tools de escritura del MCP que se exponen, en formato OpenAI.

    Separadas de `tools_disponibles` a propósito: ese catálogo es el que reciben
    los sub-agentes de consulta, y una tool que borra no tiene nada que hacer
    adentro de "consultar el inventario".
    """
    from . import api_tools

    url = url or mcp_client.MCP_HUAWEI_URL
    if not url:
        return []
    ahora = time.monotonic()
    hit = _cache_escritura.get(url)
    if hit and ahora - hit[0] < _CACHE_TTL_SEC:
        return hit[1]
    try:
        crudas = await mcp_client.list_tools(url)
    except Exception as e:  # noqa: BLE001 — sin catálogo el agente sigue andando
        logger.warning("agent.tools: no se pudo listar tools de escritura: %s", e)
        return hit[1] if hit else []
    definiciones = [d for d in (_a_formato_openai(t) for t in crudas
                                if t.get("name") in api_tools.MCP_ESCRITURA) if d]
    _cache_escritura[url] = (ahora, definiciones)
    return definiciones


def limpiar_cache() -> None:
    """Para tests y para cuando cambia la URL del MCP."""
    _cache.clear()
    _cache_escritura.clear()
