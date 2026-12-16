"""Rutas del agente proactivo: feed de insights, daily report, budget y las
acciones correctivas que propone.

Extraído de `main` (convención del proyecto: archivos < 800 líneas). Todo acá es
por usuario: los servicios reciben `user.id` y filtran por él.
"""
from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import insights_service
from ..auth import current_user
from ..database import get_db
from ..deps import require_cloud_creds, run_sync
from ..models import User

logger = logging.getLogger(__name__)

router = APIRouter()

# --- Insights (agente IA FinOps/SRE proactivo) -----------------------------

@router.get("/api/insights/feed")
async def insights_feed(
    since: float = 0,
    unread: bool = False,
    severity: str | None = None,
    kind: str | None = None,
    acknowledged: bool | None = None,
    user: User = Depends(current_user),
):
    """Lista de insights (alertas proactivas) con filtros opcionales."""
    items = await run_sync(
        insights_service.list_insights, since, unread, severity, kind, acknowledged, user.id
    )
    return {"items": items}


@router.get("/api/insights/kinds")
async def insights_kinds(user: User = Depends(current_user)):
    """Kinds presentes en el feed — para poblar el filtro del front."""
    return {"kinds": await run_sync(insights_service.distinct_kinds, user.id)}


@router.get("/api/insights/unread")
async def insights_unread(user: User = Depends(current_user)):
    return {"count": await run_sync(insights_service.unread_count, user.id)}


@router.post("/api/insights/{insight_id}/ack")
async def insights_ack(insight_id: int, user: User = Depends(current_user)):
    ok = await run_sync(insights_service.ack_insight, insight_id, user.id)
    if not ok:
            raise HTTPException(status_code=404, detail="insight no encontrado")
    return {"ok": True}


@router.post("/api/insights/ack-all")
async def insights_ack_all(severity: str | None = None, kind: str | None = None, user: User = Depends(current_user)):
    """Marca todas las no leídas (opcionalmente filtradas) como leídas."""
    n = await run_sync(insights_service.ack_all, severity, kind, user.id)
    return {"ok": True, "acked": n}


# --- Budget (UI de setting) ---
@router.get("/api/insights/budget")
async def insights_budget_get(user: User = Depends(current_user)):
    return await run_sync(insights_service.get_budget, user.id)


@router.post("/api/insights/budget")
async def insights_budget_set(payload: dict, user: User = Depends(current_user)):
    amount = payload.get("amount")
    try:
        amt = float(amount) if amount not in (None, "") else None
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="amount debe ser numérico o null")
    return await run_sync(insights_service.set_budget, amt, user.id)


@router.get("/api/insights/stream")
async def insights_stream(user: User = Depends(current_user)):
    """SSE: emite {count, items} cada 15s para la campana + feed live."""
    import asyncio
    import json as _json

    from fastapi.responses import StreamingResponse
    uid = user.id

    # Cap de duración: evita conexiones SSE colgadas indefinidamente. Default 1h.
    max_sec = int(os.getenv("SSE_MAX_SEC", "3600"))

    async def event_gen():
        import time as _time
        t0 = _time.monotonic()
        while _time.monotonic() - t0 < max_sec:
            try:
                count = await run_sync(insights_service.unread_count, uid)
                items = await run_sync(insights_service.list_insights, 0, False, None, None, None, uid)
                yield f"data: {_json.dumps({'count': count, 'items': items[:20]}, ensure_ascii=False)}\n\n"
            except Exception as e:  # noqa: BLE001
                logger.warning("insights/stream error: %s", e)
                yield f"data: {_json.dumps({'error': 'Error interno en insights stream.'}, ensure_ascii=False)}\n\n"
            await asyncio.sleep(15)
        yield f"data: {_json.dumps({'type': 'close', 'reason': 'max_duration'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@router.get("/api/insights/report")
async def insights_report(date: str | None = None, generate: bool = False, user: User = Depends(current_user)):
    """Daily report. ?generate=1 lo crea si no existe."""
    if generate:
        try:
            return await insights_service.generate_daily_report(user.id)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"generación falló: {e}")
    r = await run_sync(insights_service.get_report, date, user.id)
    if not r:
        raise HTTPException(status_code=404, detail="no hay reporte para esa fecha")
    return r


@router.post("/api/insights/report/generate")
async def insights_report_generate(user: User = Depends(current_user)):
    """Fuerza la generación del daily report de hoy y lo devuelve."""
    try:
        return await insights_service.generate_daily_report(user.id)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"generación falló: {e}")


@router.post("/api/insights/ask")
async def insights_ask(req: dict, user: User = Depends(current_user)):
    """Preguntá al agente sobre tu infra (con datos live de contexto)."""
    question = (req or {}).get("question", "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="question requerida")
    history = (req or {}).get("history") or []
    try:
        answer = await insights_service.ask(question, history)
    except Exception:  # noqa: BLE001
        logger.exception("insights/ask falló user_id=%s", user.id)
        raise HTTPException(status_code=500, detail="El agente falló al procesar la consulta.")
    return {"answer": answer}


@router.get("/api/insights/ask/stream")
async def insights_ask_stream(question: str, user: User = Depends(current_user)):
    """Streaming del ask. ?question=..."""
    from fastapi.responses import StreamingResponse

    async def gen():
        try:
            async for tok in insights_service.ask_stream(question):
                yield f"data: {tok}\n\n"
            yield "data: [DONE]\n\n"
        except Exception as e:  # noqa: BLE001
            logger.exception("insights/ask/stream error: %s", e)
            yield "data: [ERROR] Error interno en el stream.\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


@router.get("/api/insights/status")
async def insights_status():
    return insights_service.loop_status()


# --- Acciones correctivas (FinOps accionable) ---


def _action_to_dict(a) -> dict:
    import json as _json
    return {
        "id": a.id,
        "kind": a.kind,
        "target_type": a.target_type,
        "target_id": a.target_id,
        "target_name": a.target_name,
        "reason": a.reason,
        "params": _json.loads(a.params_json) if a.params_json else {},
        "status": a.status,
        "result": _json.loads(a.result_json) if a.result_json else None,
        "created_at": a.created_at.isoformat() if a.created_at else None,
        "resolved_at": a.resolved_at.isoformat() if a.resolved_at else None,
    }


@router.get("/api/actions")
async def actions_list(status: str | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Lista acciones del usuario. ?status=pending|approved|applied|failed|rejected."""
    from .. import actions as actions_mod
    if status == "pending":
        rows = actions_mod.list_pending(db, user.id)
    else:
        rows = actions_mod.list_all(db, user.id)
    return {"actions": [_action_to_dict(a) for a in rows]}


@router.post("/api/actions/{action_id}/approve")
async def actions_approve(action_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):

    from .. import actions as actions_mod
    a = actions_mod.approve(db, action_id, user.id)
    if not a:
        raise HTTPException(status_code=404, detail="acción no encontrada o no está pending")
    return _action_to_dict(a)


@router.post("/api/actions/{action_id}/reject")
async def actions_reject(action_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):

    from .. import actions as actions_mod
    a = actions_mod.reject(db, action_id, user.id)
    if not a:
        raise HTTPException(status_code=404, detail="acción no encontrada")
    return _action_to_dict(a)


@router.post("/api/actions/{action_id}/apply")
async def actions_apply(action_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Ejecuta una acción approved (segundo paso del gate). Carga creds del user."""

    from .. import actions as actions_mod
    require_cloud_creds(user, db)
    a = await actions_mod.execute(db, action_id, user.id)
    if not a:
        raise HTTPException(status_code=404, detail="acción no encontrada o no está approved")
    return _action_to_dict(a)


@router.post("/api/actions/{action_id}/followup")
async def actions_followup(action_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Después del apply de una operación por API: espera a que Huawei termine y
    devuelve (y guarda en la conversación) la respuesta del modelo."""

    from ..agent import api_tools
    from ..models import ProposedAction
    require_cloud_creds(user, db)
    a = db.get(ProposedAction, action_id)
    if a is None or a.user_id != user.id or not a.kind.startswith("api_") \
            or a.status not in ("applied", "failed"):
        raise HTTPException(status_code=404, detail="acción no encontrada o todavía no se ejecutó")
    return {"answer": await api_tools.seguimiento(db, a)}
