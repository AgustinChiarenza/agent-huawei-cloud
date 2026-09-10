"""Loop de ejecución de tools con presupuesto.

El modelo pide una tool, el código la ejecuta y le devuelve el resultado, y así
hasta que el modelo responde sin pedir nada más. Es lo que permite encadenar
—listar VPCs, después las subnets de cada una, después cruzar con costos— que
con el ruteo por regex era imposible: elegía una tool y listo.

Tres cosas que el loop garantiza, y que son la diferencia entre "el modelo llama
tools" y "podés dejarlo suelto contra la cuenta de alguien":

  presupuesto  tope de pasos y de tiempo. Un modelo que se enrosca pidiendo la
               misma tool no puede quemar la sesión ni la factura.
  validación   lo que el modelo pide se valida antes de ejecutarse. El nombre lo
               eligió él y puede estar inventado.
  traza        cada paso queda registrado, para poder ver qué hizo y cuánto costó.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .. import maas_client

logger = logging.getLogger(__name__)

# El tope existe para que un modelo enroscado no siga para siempre, no para
# ahorrar: un pedido que necesita 10 consultas tiene que poder hacerlas. Como
# las tools de cada vuelta corren en paralelo, más pasos no significa
# proporcionalmente más tiempo.
MAX_PASOS = int(os.getenv("AGENT_MAX_PASOS", "12"))
MAX_SEGUNDOS = float(os.getenv("AGENT_MAX_SEGUNDOS", "300"))


@dataclass
class Paso:
    tool: str
    args: dict
    ok: bool
    resultado: str
    ms: int


@dataclass
class Resultado:
    texto: str
    pasos: list[Paso] = field(default_factory=list)
    tokens: int = 0
    model: str = ""
    corto_por: str = ""      # "" | "presupuesto" | "tiempo"

    @property
    def tools_usadas(self) -> list[str]:
        return [p.tool for p in self.pasos]


def _args_de(tool_call: dict) -> dict:
    """Los argumentos vienen como string JSON; el modelo a veces manda basura."""
    crudo = (tool_call.get("function") or {}).get("arguments") or "{}"
    if isinstance(crudo, dict):
        return crudo
    try:
        args = json.loads(crudo)
        return args if isinstance(args, dict) else {}
    except json.JSONDecodeError:
        logger.warning("agent.loop: argumentos no parseables: %s", str(crudo)[:200])
        return {}


# El agente a veces escribe "Descargar: /api/quote/final/export" sin haber
# llamado ninguna tool. Eso es una URL inventada — no existe. Las URLs reales
# son /api/quote/123/export.xlsx (con ID numérico). Si la URL no matchea ese
# patrón, es inventada — haya o no llamado una tool antes.
_RE_URL_QUOTE = re.compile(r"/api/quote/\S+", re.IGNORECASE)
_RE_URL_REAL = re.compile(r"/api/quote/\d+/export\.xlsx", re.IGNORECASE)


def _url_inventada(texto: str, pasos: list[Paso]) -> bool:
    """True si el texto contiene una URL de quote que no es real."""
    urls = _RE_URL_QUOTE.findall(texto)
    return any(not _RE_URL_REAL.match(u) for u in urls)


async def correr(
    messages: list[dict],
    tools: list[dict],
    ejecutar: Callable[[str, dict], Awaitable[dict]],
    model: str | None = None,
    temperature: float = 0.3,
    max_pasos: int = MAX_PASOS,
    max_segundos: float = MAX_SEGUNDOS,
    on_paso: Callable[[Paso], None] | None = None,
) -> Resultado:
    """Corre el ciclo pedir → ejecutar → devolver hasta que el modelo termine.

    `ejecutar(nombre, args)` es lo que realmente llama a la tool: recibe lo que
    pidió el modelo y devuelve el dict de `mcp_client.call_tool`. Es el punto
    donde se valida — el loop no confía en el nombre que eligió el modelo.

    `on_paso` se llama al terminar cada paso, antes de seguir. Sirve para
    persistir la traza a medida que ocurre: sin esto, una corrida larga se ve
    como "running, 0 pasos" hasta que termina, que es justo cuando ya no sirve
    mirarla.
    """
    historial = list(messages)
    res = Resultado(texto="", model=model or maas_client.MAAS_DEFAULT_MODEL)
    t0 = time.monotonic()
    re_prompted = False

    for paso_n in range(max_pasos):
        if time.monotonic() - t0 > max_segundos:
            res.corto_por = "tiempo"
            logger.warning("agent.loop: cortado por tiempo tras %d pasos", paso_n)
            break

        msg, uso = await maas_client.chat_completion_message(
            historial, model=model, temperature=temperature,
            tools=tools or None, tool_choice="auto" if tools else None,
        )
        res.tokens += int(uso.get("total_tokens") or 0)

        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            res.texto = msg.get("content") or msg.get("reasoning_content") or ""
            # Guard: si el agente escribe una URL de Excel sin haber llamado
            # una tool de cotización, la URL es inventada. Le damos una
            # oportunidad para llamar la tool; si no, devolvemos un mensaje
            # claro en vez de un link falso.
            if _url_inventada(res.texto, res.pasos) and not re_prompted:
                logger.warning("agent.loop: URL inventada — re-prompting (única vez)")
                re_prompted = True
                historial.append({"role": "assistant", "content": res.texto})
                historial.append({"role": "user", "content": (
                    "Esa URL no existe — no llamaste ninguna tool de cotización "
                    "en este turno. Para generar un Excel tenés que llamar "
                    "`cotizar_factura` con los items. Si ya tenés los items "
                    "del turno anterior, pasalos corregidos. Si no los tenés, "
                    "pediselos al usuario. NUNCA escribas URLs de memoria."
                )})
                continue
            if _url_inventada(res.texto, res.pasos):
                # Ya re-prompteamos y sigue inventando URLs. No devolver
                # un link falso — decirle al usuario qué pasó.
                logger.warning("agent.loop: URL inventada persistente — devolviendo mensaje")
                res.texto = (
                    "No pude generar el Excel automáticamente. "
                    "Para cotizar, pasame los items de la infraestructura "
                    "(servidores con vCPU/RAM, discos, bases de datos, etc.) "
                    "y te genero el Excel con `cotizar_factura`."
                )
            return res

        # El mensaje del asistente con los tool_calls tiene que quedar en el
        # historial: sin él, los mensajes `role: tool` que siguen no tienen a qué
        # responder y el modelo se pierde.
        historial.append({
            "role": "assistant",
            "content": msg.get("content") or "",
            "tool_calls": tool_calls,
        })

        # Las tools de una misma vuelta se ejecutan EN PARALELO. El modelo las
        # pidió juntas porque son independientes: en serie, "cuánto gasté y qué
        # ECS tengo" tardaba la suma de las dos (17s + 22s medidos contra el MCP
        # real); en paralelo, lo que tarde la más lenta. Con sub-agentes la
        # diferencia es mayor todavía, porque cada uno corre su propio loop.
        async def _una(tc: dict) -> tuple[dict, Paso, str]:
            nombre = (tc.get("function") or {}).get("name") or ""
            args = _args_de(tc)
            t_paso = time.monotonic()
            try:
                salida = await ejecutar(nombre, args)
            except Exception as e:  # noqa: BLE001 — un fallo de tool no corta el turno
                salida = {"status": "error", "result": f"{type(e).__name__}: {e}"}
            ms = int((time.monotonic() - t_paso) * 1000)
            texto = str(salida.get("result", ""))[:8000]
            ok = salida.get("status") in ("ok", "success")
            paso = Paso(nombre, args, ok, texto[:500], ms)
            # El aviso sale acá, apenas ESTA tool termina. Si esperáramos al
            # gather, con dos tools en paralelo (17s y 42s) los dos avisos
            # aparecerían juntos a los 42s: progreso que llega cuando ya no
            # sirve. El registro ordenado se arma después.
            if on_paso is not None:
                try:
                    on_paso(paso)
                except Exception as e:  # noqa: BLE001 — un observador roto no corta el turno
                    logger.warning("agent.loop: on_paso falló: %s", e)
            return tc, paso, texto

        salidas = (
            [await _una(tool_calls[0])] if len(tool_calls) == 1
            else list(await asyncio.gather(*(_una(tc) for tc in tool_calls)))
        )

        # El orden de los resultados sigue al de los tool_calls, no al de
        # finalización: el modelo espera una respuesta por cada uno, en su orden.
        for tc, paso, texto in salidas:
            res.pasos.append(paso)
            logger.info("agent.loop: paso %d tool=%s ok=%s %dms",
                        paso_n + 1, paso.tool, paso.ok, paso.ms)
            historial.append({
                "role": "tool",
                "tool_call_id": tc.get("id") or paso.tool,
                "name": paso.tool,
                "content": texto or "(sin resultado)",
            })
    else:
        res.corto_por = "presupuesto"
        logger.warning("agent.loop: agotó los %d pasos", max_pasos)

    # Se acabó el presupuesto con tools pendientes: pedimos el cierre sin tools,
    # así el usuario recibe una respuesta con lo que se llegó a averiguar en vez
    # de un turno vacío.
    if not res.texto:
        historial.append({
            "role": "user",
            "content": "Respondé ahora con lo que averiguaste, sin pedir más herramientas.",
        })
        msg, uso = await maas_client.chat_completion_message(
            historial, model=model, temperature=temperature,
        )
        res.tokens += int(uso.get("total_tokens") or 0)
        res.texto = msg.get("content") or msg.get("reasoning_content") or ""
        # Mismo guard: si el cierre contiene una URL inventada, sacarla.
        if _url_inventada(res.texto, res.pasos):
            res.texto = (
                "No pude generar el Excel automáticamente. "
                "Para cotizar, pasame los items de la infraestructura "
                "(servidores con vCPU/RAM, discos, bases de datos, etc.) "
                "y te genero el Excel con `cotizar_factura`."
            )
    return res
