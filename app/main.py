"""FastAPI application entry point."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()  # Load .env for local development (Docker injects vars directly)

from fastapi import FastAPI, Depends, UploadFile, File
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from .database import engine, Base, get_db
from .models import Agent, Conversation, Message, ToolLog
from .schemas import (
    ChatRequest, ChatResponse, AgentOut,
    ConversationOut, ConversationDetail, MCPHealthResponse,
    TTSRequest, LoginRequest, LoginResponse,
    TFWriteRequest, TFCommandRequest, TFCommandResult, TFSelfHealResult,
    ObsMetricRequest, ObsResourceMetricsRequest,
)
from . import agent_service
from . import chat_service
from . import mcp_client
from . import deepgram_client
from . import file_extractor
from . import seed
from . import terraform_executor
from . import credentials
from . import observability_service
from . import obs_client
from . import insights_service
from .obs_client import ObsError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


def _ensure_schema():
    """Migración ligera: DBs viejas (multi-agent) no tienen la columna is_multi.
    La agrega con ALTER TABLE si falta. create_all no toca tablas existentes."""
    from sqlalchemy import text, inspect
    insp = inspect(engine)
    if not insp.has_table("agents"):
        return
    cols = {c["name"] for c in insp.get_columns("agents")}
    if "is_multi" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE agents ADD COLUMN is_multi BOOLEAN DEFAULT 0"))
        logger.info("Migración: agregada columna agents.is_multi")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: create tables, migrate schema and seed agents
    Base.metadata.create_all(bind=engine)
    _ensure_schema()
    db = next(get_db())
    try:
        seed.seed_agents(db)
        logger.info("Database initialized and agents seeded")
    finally:
        db.close()
    # Arranca el loop proactivo del agente IA (detectores + daily report).
    await insights_service.start_proactive_loop()
    yield
    await insights_service.stop_proactive_loop()


app = FastAPI(title="Huawei IaC Studio", lifespan=lifespan)

# Serve frontend static files
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


# --- Endpoints ---


@app.get("/")
def serve_index():
    from fastapi.responses import FileResponse
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/api/health")
def health():
    return {"status": "ok", "service": "huawei-iac-studio"}


# --- Auth (login AK/SK Huawei Cloud) ---


@app.get("/api/auth/status")
def auth_status():
    """Devuelve si hay credenciales cargadas (mascaradas)."""
    return credentials.status()


@app.post("/api/auth/login", response_model=LoginResponse)
def auth_login(req: LoginRequest):
    """Recibe AK/SK + región desde el login del front y los carga en el backend."""
    from fastapi import HTTPException
    try:
        creds = credentials.set_credentials(req.access_key, req.secret_key, req.region)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # Invalidar el cache de project_id: si el usuario se loguea de nuevo con
    # otras AK/SK (sin logout previo), el lru_cache de obs_client.project_id
    # conservaría el project_id de la cuenta anterior → los clientes SDK se
    # construirían con AK/SK nuevos + project_id viejo → 0 recursos.
    obs_client.reset_cache()
    masked = creds.masked()
    return LoginResponse(**masked)


@app.post("/api/auth/logout")
def auth_logout():
    credentials.clear()
    obs_client.reset_cache()
    return {"status": "ok"}


@app.get("/api/auth/verify")
async def auth_verify():
    """Valida las credenciales contra Huawei Cloud: resuelve project_id vía IAM.

    Devuelve {ok: true, region, project_id} si las creds son válidas y la región
    tiene project, o {ok: false, error} si no. Es lo que el login llama para
    confirmar "AK/SK y listo" antes de entrar a la app.
    """
    if not credentials.is_configured():
        return {"ok": False, "error": "No hay credenciales cargadas."}
    try:
        summary = await _run_sync(observability_service.account_summary)
        pid = summary.get("project_id")
        if not pid:
            return {"ok": False, "error": f"No se encontró project_id para la región {summary.get('region')}.", "region": summary.get("region")}
        return {"ok": True, "region": summary["region"], "project_id": pid}
    except ObsError as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/agents", response_model=list[AgentOut])
def list_agents(db: Session = Depends(get_db)):
    return agent_service.get_agents(db)


@app.post("/api/chat", response_model=ChatResponse)
async def chat(req: ChatRequest, db: Session = Depends(get_db)):
    """Chat endpoint. Uses enhanced Terraform handler for Terraform agents."""
    agent = db.query(Agent).filter(Agent.id == req.agent_id).first()
    if agent and "terraform" in agent.name.lower():
        return await chat_service.handle_chat_with_terraform(db, req)
    return await chat_service.handle_chat(db, req)


@app.post("/api/chat/stream")
async def chat_stream(req: ChatRequest, db: Session = Depends(get_db)):
    """SSE streaming endpoint for the Terraform agent (live generation)."""
    import json as _json
    from fastapi.responses import StreamingResponse

    async def event_gen():
        try:
            async for ev in chat_service.handle_terraform_stream(db, req):
                yield f"data: {_json.dumps(ev, ensure_ascii=False)}\n\n"
        except Exception as e:  # noqa: BLE001
            yield f"data: {_json.dumps({'type': 'error', 'error': str(e)}, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@app.get("/api/conversations", response_model=list[ConversationOut])
def list_conversations(db: Session = Depends(get_db)):
    convs = db.query(Conversation).order_by(Conversation.updated_at.desc()).all()
    return convs


@app.get("/api/conversations/{conv_id}", response_model=ConversationDetail)
def get_conversation(conv_id: int, db: Session = Depends(get_db)):
    conv = db.query(Conversation).filter(Conversation.id == conv_id).first()
    if not conv:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Conversación no encontrada")
    return conv


@app.get("/api/mcp/health")
async def mcp_health():
    result = await mcp_client.check_all()
    return result


# --- STT / TTS (Deepgram) ---

@app.post("/api/stt")
async def speech_to_text(audio: UploadFile = File(...)):
    """Accept audio file, return transcript via Deepgram STT."""
    from fastapi import HTTPException
    audio_bytes = await audio.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="No audio data received")
    mimetype = audio.content_type or "audio/webm"
    try:
        transcript = await deepgram_client.transcribe(audio_bytes, mimetype)
    except ValueError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error("Deepgram STT failed: %s", e)
        raise HTTPException(status_code=502, detail=f"STT error: {e}")
    return {"transcript": transcript}


@app.post("/api/tts")
async def text_to_speech(req: TTSRequest):
    """Accept text, return audio via Deepgram TTS."""
    from fastapi import HTTPException
    from fastapi.responses import Response
    if not req.text:
        raise HTTPException(status_code=400, detail="No text provided")
    try:
        audio_bytes = await deepgram_client.synthesize(req.text)
    except ValueError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error("Deepgram TTS failed: %s", e)
        raise HTTPException(status_code=502, detail=f"TTS error: {e}")
    return Response(content=audio_bytes, media_type="audio/mpeg")


@app.post("/api/chat-voice")
async def chat_with_voice(req: ChatRequest, db: Session = Depends(get_db)):
    """Chat + TTS in one shot. Returns audio with answer text in X-Answer header (base64)."""
    import base64
    from fastapi import HTTPException
    from fastapi.responses import Response

    # 1. Get chat response
    chat_result = await chat_service.handle_chat(db, req)

    if chat_result.error:
        raise HTTPException(status_code=502, detail=chat_result.error)

    # 2. TTS on the answer
    try:
        audio_bytes = await deepgram_client.synthesize(chat_result.answer)
    except Exception as e:
        logger.warning("TTS failed in chat-voice, returning text-only: %s", e)
        raise HTTPException(status_code=502, detail=f"TTS error: {e}")

    # 3. Return audio with metadata in headers (base64-encode answer for unicode safety)
    answer_b64 = base64.b64encode(chat_result.answer[:2000].encode("utf-8")).decode("ascii")
    tool_result_b64 = base64.b64encode((chat_result.tool_result or "")[:500].encode("utf-8")).decode("ascii")

    return Response(
        content=audio_bytes,
        media_type="audio/mpeg",
        headers={
            "X-Answer": answer_b64,
            "X-Conversation-Id": str(chat_result.conversation_id),
            "X-Agent": chat_result.agent,
            "X-Tool-Used": str(chat_result.tool_used),
            "X-Tool-Result": tool_result_b64,
        },
    )


# --- File upload ---

@app.post("/api/extract")
async def extract_file(file: UploadFile = File(...)):
    """Upload a PDF or Word file and return extracted text."""
    from fastapi import HTTPException

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Archivo vacio")

    mimetype = file.content_type or ""
    filename = file.filename or "unknown"

    logger.info("File upload: %s (%s, %d bytes)", filename, mimetype, len(content))

    try:
        text = file_extractor.extract_text(content, mimetype)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("File extraction failed: %s", e)
        raise HTTPException(status_code=502, detail=f"Error al extraer texto: {e}")

    if not text.strip():
        raise HTTPException(status_code=400, detail="No se pudo extraer texto del archivo")

    return {"text": text, "filename": filename, "chars": len(text)}


# --- Terraform Execution ---


@app.post("/api/tf/write")
async def tf_write_files(req: TFWriteRequest):
    """Write Terraform files to the conversation's working directory."""
    files_dict = {f.filename: f.content for f in req.files}
    work_dir = terraform_executor.write_files(req.conversation_id, files_dict)
    return {"status": "ok", "working_dir": str(work_dir), "files": list(files_dict.keys())}


@app.post("/api/tf/run", response_model=TFCommandResult)
async def tf_run_command(req: TFCommandRequest):
    """Run a terraform command (init, validate, plan, apply, destroy)."""
    from fastapi import HTTPException

    valid_commands = {"init", "validate", "plan", "apply", "destroy"}
    if req.command not in valid_commands:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid command. Must be one of: {', '.join(sorted(valid_commands))}",
        )

    cmd_map = {
        "init": terraform_executor.tf_init,
        "validate": terraform_executor.tf_validate,
        "plan": terraform_executor.tf_plan,
        "apply": terraform_executor.tf_apply_with_healing,
        "destroy": terraform_executor.tf_destroy,
    }

    result = await cmd_map[req.command](req.conversation_id)
    return TFCommandResult(
        command=result.command,
        success=result.success,
        stdout=result.stdout,
        stderr=result.stderr,
        returncode=result.returncode,
        working_dir=result.working_dir,
    )


@app.post("/api/tf/pipeline", response_model=TFSelfHealResult)
async def tf_pipeline(req: TFCommandRequest):
    """Run the full init → validate → plan pipeline with self-healing.

    If validate or plan fails, the system asks the model to fix the files
    and retries automatically. Only returns after both pass or max attempts reached.
    """
    from fastapi import HTTPException

    if req.command != "pipeline":
        raise HTTPException(status_code=400, detail="Use /api/tf/run for individual commands. This endpoint runs the full pipeline.")

    result = await chat_service.run_terraform_pipeline(
        db=next(get_db()),
        conversation_id=req.conversation_id,
    )
    return result


# --- Observabilidad (Huawei Cloud en tiempo real) ---
# Las llamadas SDK son síncronas; las despachamos al executor para no bloquear
# el event loop. Toda la capa vive en `observability_service`.


async def _run_sync(fn, *args, **kwargs):
    import asyncio
    return await asyncio.to_thread(fn, *args, **kwargs)


@app.get("/api/obs/status")
async def obs_status():
    """¿Hay creds y se puede resolver project_id? Sin lanzar si falta login."""
    if not credentials.is_configured():
        return {"configured": False, "region": credentials.DEFAULT_REGION}
    try:
        return await _run_sync(observability_service.account_summary)
    except ObsError as e:
        return {"configured": True, "error": str(e)}


@app.get("/api/obs/account")
async def obs_account():
    try:
        return await _run_sync(observability_service.account_summary)
    except ObsError as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/obs/resources")
async def obs_resources(types: str | None = None, tag: str | None = None):
    """Inventario de recursos (listers ricos). ?types=ecs,rds,cce filtra por servicio;
    ?tag=k=v filtra por tag client-side."""
    from fastapi import HTTPException
    type_list = [t.strip() for t in types.split(",") if t.strip()] if types else None
    try:
        items = await _run_sync(observability_service.list_resources, type_list)
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if tag and "=" in tag:
        k, v = tag.split("=", 1)
        items = [r for r in items if (r.get("tags") or {}).get(k) == v]
    return {"items": items}


@app.get("/api/obs/resources/all")
async def obs_resources_all(
    region: str | None = None,
    type: str | None = None,
    tags: str | None = None,
    name: str | None = None,
    limit: int = 1000,
):
    """Inventario de TODA la cuenta vía RMS. ?tags=k=v,k2=v2 filtra por tags."""
    from fastapi import HTTPException
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else None
    try:
        items = await _run_sync(
            observability_service.list_all_resources,
            region, type, tag_list, name, limit,
        )
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"items": items}


@app.get("/api/obs/tags")
async def obs_tags():
    """Todas las tags de la cuenta (dropdown de filtro). Vía RMS."""
    from fastapi import HTTPException
    try:
        return {"tags": await _run_sync(observability_service.list_all_tags)}
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/obs/metrics")
async def obs_metrics(req: ObsMetricRequest):
    from fastapi import HTTPException
    try:
        return await _run_sync(
            observability_service.get_metric,
            req.namespace, req.metric_name, req.dim_key, req.dim_value,
            period=req.period, window_min=req.window_min,
        )
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/obs/resources/metrics")
async def obs_resource_metrics(req: ObsResourceMetricsRequest):
    """Todas las métricas clave de un recurso (live)."""
    from fastapi import HTTPException
    try:
        return {"metrics": await _run_sync(
            observability_service.resource_metrics,
            req.resource_type, req.resource_id,
            window_min=req.window_min, period=req.period,
        )}
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/obs/overview")
async def obs_overview(window_min: int = 15):
    from fastapi import HTTPException
    try:
        return await _run_sync(observability_service.overview, window_min)
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/obs/ecs/billing/overview")
async def obs_ecs_billing_overview():
    """KPIs de facturación ECS de la flota (estimado, asume siempre encendida)."""
    from fastapi import HTTPException
    try:
        return await _run_sync(observability_service.ecs_billing_overview)
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/obs/ecs/billing")
async def obs_ecs_billing(req: dict):
    """Costo de una ECS puntual (preciso, usa CES para horas encendida)."""
    from fastapi import HTTPException
    try:
        return await _run_sync(observability_service.ecs_billing, req)
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/obs/stream")
async def obs_stream(window_min: int = 15, interval_sec: int = 10):
    """SSE: emite un overview cada `interval_sec` para el dashboard en vivo."""
    import json as _json
    import asyncio
    from fastapi.responses import StreamingResponse

    async def event_gen():
        while True:
            try:
                data = await _run_sync(observability_service.overview, window_min)
                yield f"data: {_json.dumps(data, ensure_ascii=False)}\n\n"
            except ObsError as e:
                yield f"data: {_json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"
            await asyncio.sleep(max(2, interval_sec))

    return StreamingResponse(event_gen(), media_type="text/event-stream")


# --- Insights (agente IA FinOps/SRE proactivo) -----------------------------

@app.get("/api/insights/feed")
async def insights_feed(since: float = 0, unread: bool = False):
    """Lista de insights (alertas proactivas). ?since=ts filtra por created_at."""
    return {"items": await _run_sync(insights_service.list_insights, since, unread)}


@app.get("/api/insights/unread")
async def insights_unread():
    return {"count": await _run_sync(insights_service.unread_count)}


@app.post("/api/insights/{insight_id}/ack")
async def insights_ack(insight_id: int):
    ok = await _run_sync(insights_service.ack_insight, insight_id)
    if not ok:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="insight no encontrado")
    return {"ok": True}


@app.get("/api/insights/stream")
async def insights_stream():
    """SSE: emite {count, items} cada 15s para la campana + feed live."""
    import json as _json
    import asyncio
    from fastapi.responses import StreamingResponse

    async def event_gen():
        while True:
            try:
                count = await _run_sync(insights_service.unread_count)
                items = await _run_sync(insights_service.list_insights, 0, False)
                yield f"data: {_json.dumps({'count': count, 'items': items[:20]}, ensure_ascii=False)}\n\n"
            except Exception as e:  # noqa: BLE001
                yield f"data: {_json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"
            await asyncio.sleep(15)

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@app.get("/api/insights/report")
async def insights_report(date: str | None = None, generate: bool = False):
    """Daily report. ?generate=1 lo crea si no existe."""
    from fastapi import HTTPException
    if generate:
        try:
            return await insights_service.generate_daily_report()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"generación falló: {e}")
    r = await _run_sync(insights_service.get_report, date)
    if not r:
        raise HTTPException(status_code=404, detail="no hay reporte para esa fecha")
    return r


@app.post("/api/insights/report/generate")
async def insights_report_generate():
    """Fuerza la generación del daily report de hoy y lo devuelve."""
    from fastapi import HTTPException
    try:
        return await insights_service.generate_daily_report()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"generación falló: {e}")


@app.post("/api/insights/ask")
async def insights_ask(req: dict):
    """Preguntá al agente sobre tu infra (con datos live de contexto)."""
    from fastapi import HTTPException
    question = (req or {}).get("question", "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="question requerida")
    history = (req or {}).get("history") or []
    try:
        answer = await insights_service.ask(question, history)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"agente falló: {e}")
    return {"answer": answer}


@app.get("/api/insights/ask/stream")
async def insights_ask_stream(question: str):
    """Streaming del ask. ?question=..."""
    from fastapi.responses import StreamingResponse

    async def gen():
        try:
            async for tok in insights_service.ask_stream(question):
                yield f"data: {tok}\n\n"
            yield "data: [DONE]\n\n"
        except Exception as e:  # noqa: BLE001
            yield f"data: [ERROR] {e}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/api/insights/status")
async def insights_status():
    return insights_service.loop_status()
