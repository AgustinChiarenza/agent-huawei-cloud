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
            request_payload: dict, result: QuoteResult) -> int:
    """Persiste el snapshot y devuelve el id. Ver `models.Quote`: se guardan el
    pedido (para recotizar) y el resultado (para exportar lo que se coteó)."""
    monedas = list(result.totals)
    q = Quote(
        user_id=user_id,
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
