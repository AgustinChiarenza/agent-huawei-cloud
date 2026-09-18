"""Guardar y releer una cotización. Una sola implementación para los dos caminos.

La cotización se puede pedir desde el formulario o desde el chat, y las dos
tienen que terminar en la misma fila de `quotes`: si el chat guardara distinto,
el Excel del chat saldría distinto al del formulario y la lista de cotizaciones
mostraría dos cosas que se ven como una.
"""
from __future__ import annotations

import json
from dataclasses import asdict

from sqlalchemy.orm import Session

from .models import Quote
from .quote_pricing import QuoteLine, QuoteResult

_UNIT_LABEL = {"evs": "GB", "eip_bw": "Mbps"}


def line_dict(ln: QuoteLine) -> dict:
    """Línea serializada. `unit_label` lo agrega la capa de salida —el dataclass
    no lo tiene— porque la UI necesita saber si el `size` son GB o Mbps."""
    d = asdict(ln)
    d["unit_label"] = _UNIT_LABEL.get(ln.kind)
    return d


def line_from_dict(d: dict) -> QuoteLine:
    """Rehidrata una línea guardada. Se ignoran las claves que no son del
    dataclass (`unit_label`) para que un snapshot viejo no rompa el export
    cuando el modelo suma campos."""
    campos = QuoteLine.__dataclass_fields__
    return QuoteLine(**{k: v for k, v in d.items() if k in campos})


def guardar(db: Session, user_id: int | None, name: str, region: str,
            request_payload: dict, result: QuoteResult,
            conversation_id: int | None = None) -> int:
    """Persiste el snapshot y devuelve el id. Ver `models.Quote`: se guardan el
    pedido (para recotizar) y el resultado (para exportar lo que se coteó).
    `conversation_id` viene cuando cotiza el agente desde el chat."""
    monedas = list(result.totals)
    q = Quote(
        user_id=user_id,
        conversation_id=conversation_id,
        name=name,
        region=region,
        billing_mode=result.billing_mode,
        period_type=result.period_type,
        period_num=result.period_num,
        request_json=json.dumps(request_payload, ensure_ascii=False, default=str),
        lines_json=json.dumps([line_dict(ln) for ln in result.lines], default=str),
        totals_json=json.dumps(result.totals),
        currency=monedas[0] if len(monedas) == 1 else None,
        source=result.source,
    )
    db.add(q)
    db.commit()
    db.refresh(q)
    return q.id


def export_url(quote_id: int) -> str:
    """La URL del Excel. Está acá para que el chat no la arme a mano: si la ruta
    cambia, cambia en un solo lugar."""
    return f"/api/quote/{quote_id}/export.xlsx"


def vincular_al_mensaje(db: Session, conversation_id: int, message_id: int) -> int:
    """Cuelga de la respuesta recién guardada las cotizaciones del turno.

    Cuando la tool cotiza, el mensaje del asistente todavía no existe: se
    guarda al final del turno con la respuesta completa. Las cotizaciones de
    la conversación que quedaron sin mensaje son las de este turno (los turnos
    de una conversación son secuenciales). Devuelve cuántas vinculó.
    """
    n = (
        db.query(Quote)
        .filter(Quote.conversation_id == conversation_id, Quote.message_id.is_(None))
        .update({Quote.message_id: message_id}, synchronize_session=False)
    )
    db.commit()
    return n


def tarjeta(q: Quote) -> dict:
    """Lo que el chat necesita para dibujar la tarjeta de descarga: la misma
    forma que el evento `quote_ready` del stream, así el front la pinta igual
    en vivo y al recargar."""
    return {
        "quote_id": q.id,
        "url": export_url(q.id),
        "name": q.name,
        "totals": json.loads(q.totals_json or "{}"),
        "source": q.source,
    }


def tarjetas_por_mensaje(db: Session, conversation_id: int) -> dict[int, list[dict]]:
    """Cotizaciones de la conversación agrupadas por el mensaje al que
    pertenecen, en orden de creación."""
    out: dict[int, list[dict]] = {}
    filas = (
        db.query(Quote)
        .filter(Quote.conversation_id == conversation_id, Quote.message_id.isnot(None))
        .order_by(Quote.id)
        .all()
    )
    for q in filas:
        out.setdefault(q.message_id, []).append(tarjeta(q))
    return out
