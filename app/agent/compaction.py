"""Contexto de la conversación: compactar en vez de truncar.

El turno armaba el contexto con `history[-50:]`: un corte duro. En una sesión
larga eso significa que lo primero que pediste —que suele ser el objetivo— se
cae del contexto justo cuando el agente más lo necesita, y el modelo empieza a
preguntar cosas que ya le dijiste.

Acá los turnos viejos se resumen y el resumen se guarda en la conversación. Dos
consecuencias: el objetivo sobrevive, y el resumen se calcula UNA vez (no en
cada turno). Se recalcula sólo cuando quedaron demasiados mensajes nuevos afuera.

El resumen persistido es además el "resumen de sesión": al retomar una
conversación vieja, es lo que dice qué se hizo y qué quedó pendiente.

El resumen es ESTRUCTURADO: un JSON con objetivo, restricciones, entidades,
costos, hecho, pendiente y decisiones. En prosa libre el modelo "redondeaba":
se perdía el id de la VPC o el monto exacto de la cotización, y dos turnos
después el copiloto lo volvía a preguntar. Con campos con nombre, lo que
importa tiene un lugar donde ir. Se guarda el JSON y se renderiza a texto al
armar el contexto.

Si el modelo falla al resumir, se cae al truncado de siempre. Perder contexto es
malo; no poder chatear es peor.
"""
from __future__ import annotations

import json
import logging

from sqlalchemy.orm import Session

from ..models import Conversation, Message

logger = logging.getLogger(__name__)

# Mensajes recientes que van SIEMPRE textuales. Por debajo de esto no se resume
# nada: una conversación corta no gana nada con un resumen y sí pierde matices.
MENSAJES_TEXTUALES = 20

# Cuántos mensajes nuevos tienen que quedar fuera del resumen para rehacerlo.
# Sin este margen, cada turno dispararía una llamada al modelo.
MARGEN_PARA_REHACER = 10

_PROMPT_RESUMEN = (
    "Resumí esta parte de una conversación entre un usuario y un copiloto de "
    "Huawei Cloud, para que el copiloto no pierda el hilo cuando estos mensajes "
    "salgan de su contexto.\n"
    "Respondé SOLO con un JSON válido (sin markdown, sin texto alrededor) con "
    "exactamente estas claves:\n"
    "{\n"
    '  "objetivo": "qué quiere lograr el usuario, en una frase",\n'
    '  "restricciones": ["región, tamaños, nombres, presupuesto: lo que el usuario fijó"],\n'
    '  "entidades": [{"tipo": "ecs|vpc|rds|quote|archivo|…", "nombre": "…", '
    '"id": "identificador si lo hay", "detalle": "specs u otro dato clave"}],\n'
    '  "costos": [{"que": "…", "monto": 0.0, "moneda": "USD", "fuente": "bss|catálogo|origen"}],\n'
    '  "hecho": ["qué se generó, consultó o cotizó"],\n'
    '  "pendiente": ["qué quedó sin resolver o el usuario pidió y no se hizo"],\n'
    '  "decisiones": [{"que": "…", "por_que": "…"}]\n'
    "}\n"
    "Las listas pueden ir vacías. Conservá TODOS los identificadores, specs, "
    "regiones y montos que aparezcan: son lo que el copiloto necesita para no "
    "volver a preguntar. Escribí en español. No inventes nada que no esté."
)

# Claves del resumen estructurado, en el orden en que se renderizan.
_CLAVES = ("objetivo", "restricciones", "entidades", "costos", "hecho", "pendiente", "decisiones")


def _parsear_resumen(texto: str) -> dict | None:
    """El JSON del modelo, o None si no lo es. Tolera un bloque ```json``` y
    texto alrededor: se queda con el primer `{…}` balanceado."""
    t = (texto or "").strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t.lower().startswith("json"):
            t = t[4:]
    ini, fin = t.find("{"), t.rfind("}")
    if ini < 0 or fin <= ini:
        return None
    try:
        data = json.loads(t[ini:fin + 1])
    except ValueError:
        return None
    if not isinstance(data, dict) or "objetivo" not in data:
        return None
    return {k: data.get(k) for k in _CLAVES}


def _fmt_item(x: object) -> str:
    """Un elemento de lista, sea string o dict, como una línea legible."""
    if isinstance(x, dict):
        partes = []
        for k in ("tipo", "nombre", "id", "que", "monto", "moneda", "fuente", "detalle", "por_que"):
            v = x.get(k)
            if v in (None, "", []):
                continue
            partes.append(f"{v}" if k in ("tipo", "nombre", "que") else f"{k}={v}")
        return " · ".join(partes) if partes else json.dumps(x, ensure_ascii=False)
    return str(x)


def renderizar(resumen: str) -> str:
    """El resumen como prosa para el contexto del modelo (y para el humano).

    Si lo guardado es el JSON estructurado, se arma sección por sección; si es
    texto libre (resúmenes viejos, o el modelo no devolvió JSON) va tal cual.
    """
    data = _parsear_resumen(resumen)
    if data is None:
        return resumen
    titulos = {
        "objetivo": "Objetivo", "restricciones": "Restricciones", "entidades": "Entidades",
        "costos": "Costos", "hecho": "Hecho", "pendiente": "Pendiente", "decisiones": "Decisiones",
    }
    lineas: list[str] = []
    for k in _CLAVES:
        v = data.get(k)
        if v in (None, "", []):
            continue
        if isinstance(v, list):
            lineas.append(f"{titulos[k]}:")
            lineas.extend(f"- {_fmt_item(x)}" for x in v)
        else:
            lineas.append(f"{titulos[k]}: {v}")
    return "\n".join(lineas) or resumen


async def _resumir(textos: list[str]) -> str:
    """Devuelve el resumen a guardar: el JSON compacto si el modelo lo dio bien
    formado, o su texto crudo si no (mejor un resumen en prosa que ninguno)."""
    from .. import maas_client

    cuerpo = "\n\n".join(textos)[:24000]
    crudo = await maas_client.chat_completion(
        [{"role": "system", "content": _PROMPT_RESUMEN},
         {"role": "user", "content": cuerpo}],
        temperature=0.2,
    )
    data = _parsear_resumen(crudo)
    if data is None:
        logger.warning("compaction: el modelo no devolvió JSON; se guarda el texto crudo")
        return crudo
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


async def contexto_para(
    db: Session,
    conv: Conversation,
    system_prompt: str,
    textuales: int = MENSAJES_TEXTUALES,
) -> list[dict]:
    """Mensajes para mandarle al modelo: system + resumen (si hace falta) + recientes."""
    # Cargar sólo los últimos N mensajes para no traer todo el historial
    # a memoria en conversaciones largas. N = textuales + margen de resumen.
    mensajes = (
        db.query(Message)
        .filter(Message.conversation_id == conv.id)
        .order_by(Message.created_at)
        .limit(textuales + 80)
        .all()
    )

    if len(mensajes) <= textuales:
        return [{"role": "system", "content": system_prompt}] + [
            {"role": m.role, "content": m.content} for m in mensajes
        ]

    viejos, recientes = mensajes[:-textuales], mensajes[-textuales:]
    corte = viejos[-1].id

    resumen = conv.summary or ""
    cubierto = conv.summary_upto_id or 0
    sin_cubrir = [m for m in viejos if m.id > cubierto]

    if not resumen or len(sin_cubrir) >= MARGEN_PARA_REHACER:
        try:
            piezas = ([f"[resumen previo] {resumen}"] if resumen else []) + [
                f"{m.role}: {m.content}" for m in (sin_cubrir if resumen else viejos)
            ]
            resumen = (await _resumir(piezas)).strip() or resumen
            conv.summary = resumen
            conv.summary_upto_id = corte
            db.commit()
            logger.info(
                "compaction: conversación %d resumida hasta el mensaje %d (%d textuales)",
                conv.id, corte, len(recientes),
            )
        except Exception as e:  # noqa: BLE001 — sin resumen, se trunca como antes
            logger.warning("compaction: no se pudo resumir la conversación %d: %s", conv.id, e)
            if not resumen:
                return [{"role": "system", "content": system_prompt}] + [
                    {"role": m.role, "content": m.content} for m in recientes
                ]

    contexto = [{"role": "system", "content": system_prompt}]
    if resumen:
        contexto.append({
            "role": "system",
            "content": (
                "Resumen de lo anterior en esta conversación (los mensajes ya no "
                f"están en el contexto):\n{renderizar(resumen)}"
            ),
        })
    contexto += [{"role": m.role, "content": m.content} for m in recientes]
    return contexto


def resumen_de_sesion(conv: Conversation) -> str | None:
    """Qué se hizo en esta conversación, legible. None si nunca se compactó."""
    return renderizar(conv.summary) if conv.summary else None
