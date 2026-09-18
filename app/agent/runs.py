"""Corridas del agente en background.

El loop vive dentro de un request: arranca, encadena y devuelve. Para un pedido
largo —"revisá toda la cuenta y armame un informe de costos"— eso significa
dejar el HTTP colgado minutos, con el usuario mirando un spinner y sin poder
cerrar la pestaña.

Un run arranca, devuelve un id, y sigue solo. El estado y los pasos quedan en la
base, así que se puede consultar desde otra pestaña o más tarde. Cada paso se
persiste apenas ocurre: si el proceso se cae, queda registrado hasta dónde llegó.

Las credenciales se capturan al arrancar y se republican dentro de la task: los
ContextVars no se heredan, y sin eso el run correría sin cuenta (el mismo
problema que ya apareció en el prewarm de BSS y en los pools de threads).
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime

from .. import credentials, user_ctx
from ..database import SessionLocal
from ..models import AgentRun

logger = logging.getLogger(__name__)

# Un run largo no puede quedarse para siempre: es tiempo de cómputo y de tokens.
MAX_PASOS = 12
MAX_SEGUNDOS = 900.0

_tasks: dict[int, asyncio.Task] = {}


def registrar_turno(
    user_id: int | None,
    conversation_id: int | None,
    goal: str,
    pasos: list,
    tokens: int,
    resultado: str = "",
    model: str = "",
) -> int | None:
    """Deja la traza de un turno de chat como una corrida más.

    El turno y la corrida en background hacían lo mismo —el agente encadena
    herramientas y responde— pero se registraban distinto: uno escribía ToolLog
    y el otro AgentRun. Con dos registros no se puede responder "qué hizo el
    agente en esta conversación" sin cruzar tablas a mano.

    Un turno sin herramientas no deja corrida: no hubo nada que trazar.
    """
    if not pasos:
        return None
    ahora = datetime.now(UTC).replace(tzinfo=None)
    try:
        with SessionLocal() as db:
            run = AgentRun(
                user_id=user_id,
                conversation_id=conversation_id,
                goal=goal[:2000],
                status="done",
                steps_json=json.dumps(
                    [{"tool": p.tool, "ok": p.ok, "ms": p.ms,
                      "resultado": (p.resultado or "")[:300]} for p in pasos],
                    ensure_ascii=False,
                ),
                result=(resultado or "")[:20000] or None,
                tokens=tokens,
                created_at=ahora,
                finished_at=ahora,
            )
            db.add(run)
            db.commit()
            db.refresh(run)
            _metricas_de_run(run.status, pasos, tokens, model)
            return run.id
    except Exception as e:  # noqa: BLE001 — la traza no puede tumbar el turno
        logger.warning("no se pudo registrar la traza del turno: %s", e)
        return None


def _metricas_de_run(status: str, pasos: list, tokens: int, model: str = "") -> None:
    """Series de Prometheus. Silencioso si las métricas no están disponibles."""
    try:
        from .. import metrics

        metrics.AGENT_RUNS.labels(status=status).inc()
        metrics.AGENT_TOKENS.labels(model=model or "unknown").inc(tokens)
        for p in pasos:
            metrics.AGENT_STEPS.labels(tool=p.tool, ok=str(bool(p.ok)).lower()).inc()
            metrics.AGENT_STEP_LATENCY.labels(tool=p.tool).observe(p.ms / 1000.0)
    except Exception as e:  # noqa: BLE001
        logger.debug("métricas del agente no registradas: %s", e)


def crear(user_id: int | None, conversation_id: int | None, goal: str) -> int:
    with SessionLocal() as db:
        run = AgentRun(user_id=user_id, conversation_id=conversation_id, goal=goal, status="running")
        db.add(run)
        db.commit()
        db.refresh(run)
        return run.id


def _guardar_paso(run_id: int, paso) -> None:
    """Persiste un paso apenas ocurre, para poder seguir el run en vivo."""
    with SessionLocal() as db:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        if run is None:
            return
        pasos = json.loads(run.steps_json) if run.steps_json else []
        pasos.append({"tool": paso.tool, "ok": paso.ok, "ms": paso.ms,
                      "resultado": (paso.resultado or "")[:300]})
        run.steps_json = json.dumps(pasos, ensure_ascii=False)
        db.commit()


def _terminar(run_id: int, status: str, result: str = "", error: str = "", tokens: int = 0) -> None:
    with SessionLocal() as db:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        if run is None:
            return
        run.status = status
        run.result = result[:20000] or None
        run.error = error[:2000] or None
        run.tokens = tokens
        run.finished_at = datetime.now(UTC).replace(tzinfo=None)
        db.commit()


async def _correr(run_id: int, goal: str, creds, user_id: int | None = None) -> None:
    from .. import mcp_client
    from . import local_tools, subagents
    from . import loop as agent_loop
    from . import snapshot as agent_snapshot
    from . import tools as agent_tools

    # Los ContextVars no cruzan a la task: sin esto el run corre sin cuenta.
    credentials.set_request_creds(creds)
    # Y sin el usuario, una cotización hecha adentro del run se guardaría huérfana
    # y su Excel no lo podría bajar nadie.
    user_ctx.set_user_id(user_id)
    try:
        # El guard sigue mirando el catálogo del MCP, no el total: las tools
        # locales nunca están vacías, así que sumarlas antes de chequear haría
        # que un MCP caído pase desapercibido y el agente conteste cualquier
        # cosa sobre una cuenta que no puede leer. Las locales son aditivas.
        catalogo_mcp = await agent_tools.tools_disponibles()
        if not catalogo_mcp:
            return _terminar(run_id, "failed", error="no hay herramientas disponibles (¿el MCP está arriba?)")
        catalogo = catalogo_mcp + local_tools.definiciones()

        async def ejecutar_tool(nombre: str, args: dict) -> dict:
            if local_tools.es_local(nombre):
                return await local_tools.ejecutar(nombre, args)
            return await mcp_client.call_tool(mcp_client.MCP_HUAWEI_URL, nombre, args)

        herramientas, ejecutar = catalogo, ejecutar_tool
        if mcp_client.AGENT_SUBAGENTS:
            delegables = subagents.tools_de_delegacion(catalogo)
            if delegables:
                # Las locales van al principal, no a un especialista: ver el
                # comentario en `subagents._es_inventario`.
                herramientas = delegables + local_tools.definiciones()

                async def ejecutar(nombre: str, args: dict) -> dict:
                    if subagents.es_delegacion(nombre):
                        return await subagents.delegar(nombre, args, catalogo, ejecutar_tool)
                    return await ejecutar_tool(nombre, args)

        contexto = ""
        try:
            contexto = agent_snapshot.como_texto(await asyncio.to_thread(agent_snapshot.obtener))
        except Exception:  # noqa: BLE001
            pass

        mensajes = [{"role": "system", "content": mcp_client._PROMPT_AGENTE}]
        if contexto:
            mensajes.append({"role": "system", "content": contexto})
        mensajes.append({"role": "user", "content": goal})

        res = await agent_loop.correr(
            mensajes, herramientas, ejecutar,
            max_pasos=MAX_PASOS, max_segundos=MAX_SEGUNDOS,
            on_paso=lambda paso: _guardar_paso(run_id, paso),
        )
        _terminar(run_id, "done", result=res.texto, tokens=res.tokens)
        _metricas_de_run("done", res.pasos, res.tokens, res.model)
        logger.info("run %d: listo en %d paso(s), %d tokens", run_id, len(res.pasos), res.tokens)
    except asyncio.CancelledError:
        _terminar(run_id, "cancelled")
        raise
    except Exception as e:  # noqa: BLE001 — el run falla, el server sigue
        logger.exception("run %d falló: %s", run_id, e)
        _terminar(run_id, "failed", error=f"{type(e).__name__}: {e}")
        _metricas_de_run("failed", [], 0)
    finally:
        credentials.set_request_creds(None)
        user_ctx.set_user_id(None)
        _tasks.pop(run_id, None)


def lanzar(user_id: int | None, conversation_id: int | None, goal: str) -> int:
    """Crea el run y lo larga en background. Devuelve el id para seguirlo."""
    run_id = crear(user_id, conversation_id, goal)
    creds = credentials.resolve_creds()
    _tasks[run_id] = asyncio.create_task(_correr(run_id, goal, creds, user_id))
    return run_id


def cancelar(run_id: int) -> bool:
    task = _tasks.get(run_id)
    if task is None or task.done():
        return False
    task.cancel()
    return True


def herramientas_por_mensaje(db, conversation_id: int, mensajes: list) -> dict[int, list[str]]:
    """Qué tools corrieron antes de cada respuesta del asistente, por id de mensaje.

    Al recargar una conversación el chat tiene que poder decir "esto salió de
    BSS" o "esto lo contestó el modelo solo", igual que en vivo. La traza está
    en AgentRun (`registrar_turno` guarda una corrida por turno con tools) y
    se cruza por el `goal`, que es el mensaje del usuario tal cual: no por
    timestamp, que entre aware/naive y SQLite/Postgres es una trampa. Si el
    mismo mensaje se mandó varias veces, cada respuesta consume una corrida en
    orden.
    """
    pendientes = (
        db.query(AgentRun)
        .filter(AgentRun.conversation_id == conversation_id, AgentRun.steps_json.isnot(None))
        .order_by(AgentRun.id)
        .all()
    )
    salida: dict[int, list[str]] = {}
    ultimo_pedido: str | None = None
    for m in sorted(mensajes, key=lambda x: x.id):
        if m.role == "user":
            ultimo_pedido = (m.content or "")[:2000]
            continue
        if m.role != "assistant":
            continue
        tools: list[str] = []
        for r in pendientes:
            if r.goal == ultimo_pedido:
                try:
                    tools = [p["tool"] for p in json.loads(r.steps_json or "[]") if p.get("tool")]
                except (ValueError, TypeError, AttributeError):
                    tools = []
                pendientes.remove(r)
                break
        salida[m.id] = tools
    return salida


def como_dict(run: AgentRun) -> dict:
    return {
        "id": run.id,
        "conversation_id": run.conversation_id,
        "goal": run.goal,
        "status": run.status,
        "steps": json.loads(run.steps_json) if run.steps_json else [],
        "result": run.result,
        "error": run.error,
        "tokens": run.tokens,
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }
