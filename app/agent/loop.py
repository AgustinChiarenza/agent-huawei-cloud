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


# El modelo también inventa links que no son de esta app: en producción
# escribió "https://cloud-copilot/cotizacion/waf.xlsx". Cualquier URL a un
# .xlsx/.csv que no sea /api/quote/N/export.xlsx es inventada por construcción:
# el único Excel que existe es el que guarda el cotizador.
_RE_URL_ARCHIVO = re.compile(r"\S*https?://\S+\.(?:xlsx|csv)\)?", re.IGNORECASE)
_AVISO_URL_INVENTADA = "⚠️ Excel no generado — para generarlo, pedí cotizar_factura con los items."


def limpiar_urls_inventadas(texto: str) -> str:
    """Reemplaza links de Excel que no existen por un aviso claro.

    Se aplica a la respuesta final del chat, no sólo dentro del loop: cuando el
    turno no pasó por el loop (o su texto se descartó), el modelo sin tools es
    el que escribe la respuesta, y no tiene ningún guard.
    """
    if not texto:
        return texto

    def _salvo_real(m: re.Match) -> str:
        # Un link absoluto al export real (https://host/api/quote/7/export.xlsx)
        # se deja: es el mismo archivo que ofrece el botón.
        return m.group(0) if _RE_URL_REAL.search(m.group(0)) else _AVISO_URL_INVENTADA

    texto = _RE_URL_ARCHIVO.sub(_salvo_real, texto)
    if _url_inventada(texto, []):
        texto = _RE_URL_QUOTE.sub(
            lambda m: m.group(0) if _RE_URL_REAL.match(m.group(0)) else _AVISO_URL_INVENTADA,
            texto,
        )
    return texto


# Frases con las que el modelo afirma haber hecho algo que sólo una tool puede
# hacer. Medido en producción: ante "tenés las credenciales, probá" contestó
# "Acabo de usar tus credenciales para consultar en tiempo real la tarifa de
# BSS… 0,797 USD/h" sin ninguna tool en el turno, y después "el Excel ya está
# generado" tres veces seguidas, también sin tools. Si no hubo pasos, esas
# afirmaciones son falsas por construcción. Lo mismo un gasto de la cuenta con
# número ("tu gasto total en diciembre fue de 2.847,23 USD"): sólo BSS lo sabe.
_RE_AFIRMA_ACCION = re.compile(
    r"(acabo de (usar|consultar|generar|regenerar)|"
    r"(consult[ée]|us[ée]) (tus|las) credenciales|"
    r"(consultad[oa]|obtenid[oa]|precio[s]?) (v[ií]a|de|con) BSS|"
    r"consult(ar|é|e) en tiempo real|"
    r"(archivo|excel|csv) .{0,40}(ya est[áa] (generado|regenerado|listo)|"
    r"listo para descargar)|"
    r"(tu gasto|el gasto total|gastaste|tu factura(ci[óo]n)?|"
    r"you spent|your (total )?(spend|bill)).{0,80}\d)",
    re.IGNORECASE,
)
_AVISO_SIN_TOOL = (
    "\n\n⚠️ En este turno no se ejecutó ninguna herramienta: los precios, "
    "gastos y archivos de arriba no salieron de BSS ni del cotizador. Para un "
    "dato real, pedí que se consulte la facturación o que se cotice "
    "(cotizar_factura / cotizar_ecs)."
)


def _afirma_sin_tool(texto: str, pasos: list[Paso]) -> bool:
    """True si el texto dice que consultó/generó algo y no corrió ninguna tool."""
    return not pasos and bool(_RE_AFIRMA_ACCION.search(texto or ""))


def avisar_si_afirma_sin_tool(texto: str, pasos: list[Paso]) -> str:
    """El texto tal cual, con el aviso pegado si afirma algo que sólo una tool
    puede saber y no corrió ninguna. Lo usa el loop y también el chat sin
    tools: ahí `pasos` es vacío siempre, así que cualquier gasto con número
    es inventado por construcción."""
    if _afirma_sin_tool(texto, pasos):
        logger.warning("agent.loop: afirma haber consultado/generado sin tools")
        return texto + _AVISO_SIN_TOOL
    return texto


# Campos que tiene que traer el `result` de cada tool local cuando salió bien.
# Un resultado sin ellos es una respuesta rota (un refactor que cambió la
# forma, una excepción tragada) y el modelo no tiene que "completarla".
_CAMPOS_ESPERADOS: dict[str, tuple[str, ...]] = {
    "cotizar_ecs": ("lines", "totales_por_moneda"),
    "cotizar_infra": ("servidores", "totales_por_moneda"),
    "cotizar_factura": ("lines", "totales_por_moneda", "coverage_pct"),
    "estimar_costo_plan": ("items", "monthly_delta_usd", "resumen"),
}


def _normalizar_salida(nombre: str, salida: object) -> dict:
    """Lleva cualquier resultado de tool a `{"status", "result"}`.

    Conviven dos formas: las tools del MCP devuelven `status`/`result` y las
    locales `ok`/`result`|`error`. El loop sólo leía la primera, así que un
    error de una tool local ("falta el flavor", región inválida) llegaba al
    modelo como "(sin resultado)": no sabía qué corregir y reintentaba a
    ciegas o inventaba. Acá se unifica y se valida la forma; lo que no
    coincide se loguea como warning para verlo en los logs, no en el chat.
    """
    if not isinstance(salida, dict):
        logger.warning("agent.loop: %s devolvió %s en vez de dict", nombre, type(salida).__name__)
        return {"status": "error", "result": f"resultado malformado de {nombre}: {str(salida)[:200]}"}

    if "status" in salida:
        status = str(salida.get("status") or "error")
        if status == "ok":
            status = "success"
        resultado = salida.get("result", "")
    elif "ok" in salida:
        if salida.get("ok"):
            status, resultado = "success", salida.get("result", "")
        else:
            status = "error"
            resultado = salida.get("error") or salida.get("result") or "la tool falló sin motivo"
            # Lo que la tool sugiere (p. ej. `regiones_sugeridas`) viaja con el
            # error: es la información con la que el modelo puede reintentar.
            extras = {k: v for k, v in salida.items() if k not in ("ok", "error", "result")}
            if extras:
                resultado = {"error": resultado, **extras}
    else:
        logger.warning("agent.loop: %s devolvió un dict sin status ni ok: %s",
                       nombre, sorted(salida)[:10])
        return {"status": "error", "result": f"resultado malformado de {nombre}: sin status"}

    if status == "success":
        esperados = _CAMPOS_ESPERADOS.get(nombre)
        if esperados:
            faltan = [c for c in esperados
                      if not isinstance(resultado, dict) or c not in resultado]
            if faltan:
                logger.warning("agent.loop: %s devolvió éxito sin los campos %s", nombre, faltan)
    if status not in ("success", "error", "skipped"):
        logger.warning("agent.loop: %s devolvió status desconocido %r", nombre, status)
        status = "error"
    return {"status": status, "result": resultado}


def _texto_de(resultado: object) -> str:
    """El resultado como texto para el mensaje `tool`. Los dicts/listas van en
    JSON, no en repr de Python: `{'a': None}` no es algo que el modelo parsee."""
    if isinstance(resultado, (dict, list)):
        return json.dumps(resultado, ensure_ascii=False, default=str)
    return str(resultado)


def _truncar_resultado(texto: str, limite: int = 8000) -> str:
    """Trunca el resultado de una tool sin cortar a mitad de un JSON.

    Si el texto pasa del límite, busca el último boundary limpio (salto de
    línea + cierre de llave/array) antes del corte. Si no encuentra, trunca
    igual pero le appenda un marker para que el modelo sepa que está incompleto.
    """
    if len(texto) <= limite:
        return texto
    # Buscar el último `}` o `]` seguido de salto de línea antes del límite.
    corte = texto.rfind("\n}", 0, limite)
    corte2 = texto.rfind("\n]", 0, limite)
    boundary = max(corte, corte2)
    if boundary > limite * 0.5:  # si el boundary deja más de la mitad, usarlo
        return texto[:boundary + 2] + "\n…[truncated]"
    return texto[:limite] + "\n…[truncated]"


async def correr(
    messages: list[dict],
    tools: list[dict],
    ejecutar: Callable[[str, dict], Awaitable[dict]],
    model: str | None = None,
    temperature: float = 0.3,
    max_pasos: int = MAX_PASOS,
    max_segundos: float = MAX_SEGUNDOS,
    on_paso: Callable[[Paso], None] | None = None,
    tool_choice_inicial: str | dict | None = None,
) -> Resultado:
    """Corre el ciclo pedir → ejecutar → devolver hasta que el modelo termine.

    `ejecutar(nombre, args)` es lo que realmente llama a la tool: recibe lo que
    pidió el modelo y devuelve el dict de `mcp_client.call_tool`. Es el punto
    donde se valida — el loop no confía en el nombre que eligió el modelo.

    `on_paso` se llama al terminar cada paso, antes de seguir. Sirve para
    persistir la traza a medida que ocurre: sin esto, una corrida larga se ve
    como "running, 0 pasos" hasta que termina, que es justo cuando ya no sirve
    mirarla.

    `tool_choice_inicial` fuerza una tool concreta SÓLO en la primera vuelta
    (después vuelve a "auto"): si se forzara en todas, el modelo nunca podría
    cerrar con texto y el turno se agotaría por pasos. Se usa cuando el pedido
    exige una tool —cotizar— y el modelo, dejado a su criterio, no la llamó.
    """
    historial = list(messages)
    res = Resultado(texto="", model=model or maas_client.MAAS_DEFAULT_MODEL)
    t0 = time.monotonic()
    # Deduplicación: si el modelo pide la misma tool con los mismos args otra
    # vez en el turno, no se vuelve a ejecutar — se le contesta con el resultado
    # guardado. Ahorra la llamada a la API de Huawei sin romper el protocolo:
    # cada tool_call TIENE que recibir su mensaje `role: tool`. La versión
    # anterior filtraba el tool_call directamente y, cuando el modelo pedía
    # sólo repetidas, el turno terminaba vacío (texto "" y sin cierre).
    _memo: dict[str, dict] = {}

    for paso_n in range(max_pasos):
        if time.monotonic() - t0 > max_segundos:
            res.corto_por = "tiempo"
            logger.warning("agent.loop: cortado por tiempo tras %d pasos", paso_n)
            break

        if not tools:
            tool_choice = None
        elif paso_n == 0 and tool_choice_inicial is not None:
            tool_choice = tool_choice_inicial
        else:
            tool_choice = "auto"
        msg, uso = await maas_client.chat_completion_message(
            historial, model=model, temperature=temperature,
            tools=tools or None, tool_choice=tool_choice,
        )
        res.tokens += int(uso.get("total_tokens") or 0)

        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            res.texto = msg.get("content") or msg.get("reasoning_content") or ""
            # Guard: si el agente escribió una URL de quote inventada (que
            # no matchea /api/quote/123/export.xlsx), la sacamos y ponemos
            # un aviso claro. No re-prompteamos: eso suma latencia y causa
            # timeout en el frontend.
            if _url_inventada(res.texto, res.pasos):
                logger.warning("agent.loop: URL inventada detectada — limpiando")
                res.texto = _RE_URL_QUOTE.sub(
                    "⚠️ Excel no generado — para generarlo, pedí cotizar_factura con los items.",
                    res.texto,
                )
            res.texto = avisar_si_afirma_sin_tool(res.texto, res.pasos)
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
            huella = f"{nombre}:{json.dumps(args, sort_keys=True, default=str)}"
            t_paso = time.monotonic()
            if huella in _memo:
                logger.info("agent.loop: tool repetida %s — se responde del memo", nombre)
                salida = _memo[huella]
            else:
                try:
                    salida = _normalizar_salida(nombre, await ejecutar(nombre, args))
                except Exception as e:  # noqa: BLE001 — un fallo de tool no corta el turno
                    salida = {"status": "error", "result": f"{type(e).__name__}: {e}"}
                # Sólo se memoiza lo que salió bien: un error transitorio
                # (timeout, 429) merece que el reintento vaya de verdad.
                if salida["status"] == "success":
                    _memo[huella] = salida
            ms = int((time.monotonic() - t_paso) * 1000)
            texto = _truncar_resultado(_texto_de(salida.get("result", "")), 8000)
            ok = salida["status"] == "success"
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
        if _url_inventada(res.texto, res.pasos):
            res.texto = _RE_URL_QUOTE.sub(
                "⚠️ Excel no generado — para generarlo, pedí cotizar_factura con los items.",
                res.texto,
            )
    return res
