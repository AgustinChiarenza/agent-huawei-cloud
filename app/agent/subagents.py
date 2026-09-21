"""Sub-agentes: delegar una parte del trabajo a un especialista.

El agente principal veía las 23 tools juntas y decidía sobre todas. Funciona,
pero tiene dos costos que crecen con el catálogo: el modelo elige peor cuando
las opciones se parecen (el caso de bss_total_cost vs bss_cycle_breakdown lo
mostró), y el resultado crudo de cada tool —que puede ser una lista de 500
recursos— le queda en el contexto al agente principal aunque ya no lo necesite.

Un sub-agente es un loop propio con:
  - un conjunto ACOTADO de tools (las de su dominio y ninguna más),
  - su propio prompt y su propio presupuesto,
  - un resultado en texto, corto, que es lo único que vuelve al principal.

Esa última parte es el punto: el ruido se queda adentro del sub-agente. El
principal recibe "gastaste 412 USD, el 60% en ECS", no los 300 fee records.

Se delega con una tool: el principal ve `consultar_finops(pregunta)` en vez de
las tres tools de BSS. Es el mismo mecanismo de function calling, un nivel más
arriba — no hace falta maquinaria nueva.

Los permisos NO se relajan al delegar: el sub-agente ejecuta por el mismo
`call_tool`, que vuelve a validar contra la allowlist. Un sub-agente no puede
hacer nada que el principal no pudiera.
"""
from __future__ import annotations

import datetime as _dt
import logging
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)

PREFIJO = "consultar_"


def es_de_finops(nombre: str) -> bool:
    # `bss_*` son las del MCP; `finops_*` las locales (finops_historial,
    # finops_diario, finops_comparar, finops_top_recursos).
    return nombre.startswith(("bss_", "finops_"))


def _es_inventario(nombre: str) -> bool:
    # `cotizar_*` no entra en ningún especialista: es lógica de esta app y sus
    # parámetros (vCPU, discos, cantidades) los tiene que llenar el agente
    # principal con lo que dijo el usuario. Un sub-agente sólo recibe una
    # pregunta en texto, así que perdería el detalle del pedido.
    return not nombre.startswith(("bss_", "finops_", "cotizar_"))


ESPECIALISTAS: dict[str, dict[str, Any]] = {
    "finops": {
        "descripcion": (
            "Especialista en costos y facturación de la cuenta: cuánto se gastó en un "
            "ciclo, en qué servicios, qué recurso cuesta más, comparar meses. "
            "Pasale la pregunta del usuario tal cual."
        ),
        "filtro": es_de_finops,
        "prompt": (
            "Sos un analista FinOps de Huawei Cloud. Respondé la pregunta usando las "
            "herramientas de facturación. Sé concreto con los montos y el período. "
            "Para comparar meses o ver la tendencia usá `finops_historial` (una "
            "llamada trae todos los ciclos con su desglose). Para 'ayer', 'esta "
            "semana', 'los últimos N días' o ubicar el día en que se disparó el "
            "gasto usá `finops_diario`. Para explicar POR QUÉ un mes salió más "
            "caro o más barato que otro usá `finops_comparar` (trae el delta por "
            "servicio y qué recursos aparecieron, desaparecieron o cambiaron). "
            "Para 'qué recurso me cuesta más' o un ranking usá "
            "`finops_top_recursos`. "
            "Las tools `bss_*` aceptan `cycle` (YYYY-MM): si el usuario nombra un mes "
            "o un ciclo, pasalo; los meses cerrados están disponibles, no sólo el "
            "corriente. Si no nombra ninguno, es el mes en curso. "
            "Si la pregunta es sobre un recurso puntual, buscá el detalle por recurso. "
            "Devolvé una respuesta corta en español, con los números que importan — "
            "no vuelques listados completos. Si la tool falla o no trae datos, "
            "decilo; nunca completes con cifras propias."
        ),
        "max_pasos": 8,
    },
    "inventario": {
        "descripcion": (
            "Especialista en el inventario de la cuenta: qué recursos existen (ECS, VPC, "
            "subnets, EIP, discos, buckets, balanceadores, DNS, backups), su estado y su "
            "configuración. Pasale la pregunta del usuario tal cual."
        ),
        "filtro": _es_inventario,
        "prompt": (
            "Sos un especialista en infraestructura de Huawei Cloud. Respondé la pregunta "
            "consultando el inventario real de la cuenta. Encadená herramientas si hace "
            "falta (por ejemplo: listar VPCs y después sus subnets). Devolvé una respuesta "
            "corta en español con los recursos y datos relevantes — no vuelques el JSON crudo."
        ),
        "max_pasos": 10,
    },
}


def tools_de_delegacion(catalogo: list[dict]) -> list[dict]:
    """Las tools que ve el agente principal: una por especialista.

    Sólo se ofrece un especialista si el catálogo real tiene tools para él: sin
    el MCP de billing arriba, `consultar_finops` sería una promesa vacía.
    """
    nombres = {d["function"]["name"] for d in catalogo}
    salida = []
    for nombre, spec in ESPECIALISTAS.items():
        if not any(spec["filtro"](n) for n in nombres):
            continue
        salida.append({
            "type": "function",
            "function": {
                "name": f"{PREFIJO}{nombre}",
                "description": spec["descripcion"],
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pregunta": {
                            "type": "string",
                            "description": "La pregunta del usuario, en sus propias palabras.",
                        }
                    },
                    "required": ["pregunta"],
                },
            },
        })
    return salida


def es_delegacion(nombre: str) -> bool:
    return nombre.startswith(PREFIJO) and nombre[len(PREFIJO):] in ESPECIALISTAS


async def delegar(
    nombre_tool: str,
    args: dict,
    catalogo: list[dict],
    ejecutar_tool: Callable[[str, dict], Awaitable[dict]],
) -> dict:
    """Corre el sub-agente y devuelve su respuesta como resultado de la tool.

    El principal no ve nada de lo que pasó adentro salvo el texto final y qué
    tools se usaron — que es justamente lo que lo mantiene enfocado.
    """
    from . import loop as agent_loop

    especialista = nombre_tool[len(PREFIJO):]
    spec = ESPECIALISTAS.get(especialista)
    if spec is None:
        return {"status": "error", "result": f"especialista desconocido: {especialista}"}

    pregunta = (args or {}).get("pregunta") or ""
    if not pregunta:
        return {"status": "error", "result": "falta la pregunta para el especialista"}

    suyas = [d for d in catalogo if spec["filtro"](d["function"]["name"])]
    if not suyas:
        return {"status": "error", "result": f"el especialista {especialista} no tiene herramientas disponibles"}

    # La fecha va en el prompt: "cuánto gasté en diciembre" no dice el año, y
    # un modelo sin fecha lo resuelve con el año de su entrenamiento.
    hoy = _dt.datetime.now(_dt.UTC)
    prompt = f"{spec['prompt']} Hoy es {hoy:%Y-%m-%d}; el ciclo corriente es {hoy:%Y-%m}."
    res = await agent_loop.correr(
        [{"role": "system", "content": prompt},
         {"role": "user", "content": pregunta}],
        suyas, ejecutar_tool, max_pasos=spec["max_pasos"],
    )
    logger.info(
        "subagente %s: %d paso(s) %s, %d tokens",
        especialista, len(res.pasos), res.tools_usadas, res.tokens,
    )
    return {
        "status": "success",
        "result": res.texto or "(el especialista no devolvió respuesta)",
        "subagente": especialista,
        "tools": res.tools_usadas,
        "tokens": res.tokens,
    }
