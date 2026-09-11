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

Si el modelo falla al resumir, se cae al truncado de siempre. Perder contexto es
malo; no poder chatear es peor.
"""
from __future__ import annotations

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
    "Conservá, en este orden de prioridad:\n"
    "1. Qué pidió el usuario y con qué restricciones (región, tamaños, nombres).\n"
    "2. Qué se hizo: recursos generados o consultados, con sus identificadores.\n"
    "3. Qué quedó pendiente o sin resolver.\n"
    "4. Decisiones tomadas y por qué.\n"
    "Escribí en español, en prosa corta. No inventes nada que no esté."
)


async def _resumir(textos: list[str]) -> str:
    from .. import maas_client

    cuerpo = "\n\n".join(textos)[:24000]
    return await maas_client.chat_completion(
        [{"role": "system", "content": _PROMPT_RESUMEN},
         {"role": "user", "content": cuerpo}],
        temperature=0.2,
    )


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
                f"están en el contexto):\n{resumen}"
            ),
        })
    contexto += [{"role": m.role, "content": m.content} for m in recientes]
    return contexto


def resumen_de_sesion(conv: Conversation) -> str | None:
    """Qué se hizo en esta conversación. None si nunca se compactó."""
    return conv.summary or None
