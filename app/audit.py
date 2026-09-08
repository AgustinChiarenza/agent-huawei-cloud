"""Línea de tiempo de auditoría: quién hizo qué, cuándo y con qué resultado.

Los datos ya estaban, repartidos en tres tablas: `ProposedAction` sabe quién
aprobó o rechazó un cambio de infra y cuándo, `AgentRun` sabe qué consultó el
agente, y `Conversation` sabe en qué modo de permisos estaba operando. Faltaba
poder leerlos juntos y en orden.

Es la respuesta a la pregunta que hace cualquier revisión de compliance: "quién
autorizó este cambio en producción, y qué se ejecutó exactamente".

Sólo lee: no hay forma de editar la línea de tiempo desde la app.
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from .models import AgentRun, Conversation, ProposedAction, User

logger = logging.getLogger(__name__)

# Qué significa cada estado de una acción, en la línea de tiempo.
_VERBO = {
    "pending": "propuso",
    "approved": "aprobó",
    "rejected": "rechazó",
    "applied": "aplicó",
    "failed": "intentó aplicar (falló)",
}


def _cuando(a: ProposedAction) -> datetime | None:
    return a.resolved_at or a.created_at


def _entrada_accion(a: ProposedAction, quien: str | None) -> dict[str, Any]:
    params = json.loads(a.params_json) if a.params_json else {}
    resultado = json.loads(a.result_json) if a.result_json else None
    cambios = params.get("cambios") or {}
    costo = (params.get("costo") or {}).get("monthly_delta")

    return {
        "tipo": "accion",
        "ts": (_cuando(a) or datetime.now(UTC).replace(tzinfo=None)).isoformat(),
        "quien": quien,
        "verbo": _VERBO.get(a.status, a.status),
        "que": a.kind,
        "objetivo": a.target_name or a.target_id,
        "target_type": a.target_type,
        "estado": a.status,
        "motivo": a.reason,
        # Lo que necesita una auditoría: qué se iba a tocar y cuánto costaba.
        "crea": cambios.get("crea"),
        "destruye": cambios.get("destruye"),
        "costo_mensual": costo,
        "guardrails": params.get("guardrails"),
        "resultado_ok": (resultado or {}).get("ok") if isinstance(resultado, dict) else None,
    }


def _entrada_run(r: AgentRun, quien: str | None, modo: str | None) -> dict[str, Any]:
    pasos = json.loads(r.steps_json) if r.steps_json else []
    return {
        "tipo": "consulta",
        "ts": (r.created_at or datetime.now(UTC).replace(tzinfo=None)).isoformat(),
        "quien": quien,
        "verbo": "consultó",
        "que": (r.goal or "")[:200],
        "conversation_id": r.conversation_id,
        "modo": modo,
        "estado": r.status,
        "herramientas": [p.get("tool") for p in pasos],
        "pasos": len(pasos),
        "tokens": r.tokens,
    }


def timeline(
    db: Session,
    user_id: int,
    dias: int = 30,
    limite: int = 200,
    solo_cambios: bool = False,
) -> list[dict[str, Any]]:
    """Eventos del usuario, del más reciente al más viejo.

    `solo_cambios` deja únicamente lo que tocó (o iba a tocar) infraestructura,
    que es lo que interesa en una auditoría; las consultas son ruido ahí.
    """
    desde = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=max(1, dias))

    usuario = db.query(User).filter(User.id == user_id).first()
    quien = usuario.email if usuario else None

    acciones = (
        db.query(ProposedAction)
        .filter(ProposedAction.user_id == user_id, ProposedAction.created_at >= desde)
        .order_by(ProposedAction.id.desc())
        .limit(limite)
        .all()
    )
    eventos = [_entrada_accion(a, quien) for a in acciones]

    if not solo_cambios:
        runs = (
            db.query(AgentRun)
            .filter(AgentRun.user_id == user_id, AgentRun.created_at >= desde)
            .order_by(AgentRun.id.desc())
            .limit(limite)
            .all()
        )
        modos = {
            c.id: c.permission_mode
            for c in db.query(Conversation).filter(Conversation.user_id == user_id).all()
        }
        eventos += [_entrada_run(r, quien, modos.get(r.conversation_id)) for r in runs]

    eventos.sort(key=lambda e: e["ts"], reverse=True)
    return eventos[:limite]


def resumen(eventos: list[dict[str, Any]]) -> dict[str, Any]:
    """Cifras de cabecera. Lo que se mira primero en una auditoría."""
    acciones = [e for e in eventos if e["tipo"] == "accion"]
    return {
        "eventos": len(eventos),
        "cambios_aplicados": sum(1 for e in acciones if e["estado"] == "applied"),
        "cambios_rechazados": sum(1 for e in acciones if e["estado"] == "rejected"),
        "pendientes_de_aprobacion": sum(1 for e in acciones if e["estado"] == "pending"),
        "fallidos": sum(1 for e in acciones if e["estado"] == "failed"),
        "consultas": sum(1 for e in eventos if e["tipo"] == "consulta"),
    }
