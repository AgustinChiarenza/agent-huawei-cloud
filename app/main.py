"""FastAPI application entry point."""

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()  # Load .env for local development (Docker injects vars directly)

from fastapi import FastAPI, Depends, UploadFile, File, Request
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from .database import engine, Base, get_db, SessionLocal
from .models import Agent, Conversation, Message, ToolLog
from .schemas import (
    ChatRequest, ChatResponse, AgentOut,
    ConversationOut, ConversationDetail, MCPHealthResponse,
    TTSRequest, LoginRequest, LoginResponse,
    UserCreate, UserOut, LoginAppRequest, TokenOut,
    TFWriteRequest, TFCommandRequest, TFCommandResult, TFSelfHealResult,
    TFImportRequest, TFModuleInstantiateRequest, TFDriftRequest,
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
from . import credential_store
from . import observability_service
from . import obs_client
from . import insights_service
from . import metrics
from . import auth as auth_module
from . import rate_limit as rate_limit_module
from . import security_headers as security_headers_module
from .auth import current_user, hash_password, verify_password, create_access_token
from .models import User
from .obs_client import ObsError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


def _ensure_schema():
    """Migración ligera: DBs viejas no tienen columnas nuevas (is_multi, user_id).
    Las agrega con ALTER TABLE si faltan. create_all no toca tablas existentes."""
    from sqlalchemy import text, inspect
    insp = inspect(engine)
    # Postgres rechaza `BOOLEAN DEFAULT 0/1` (no castea int→bool en un DEFAULT):
    # el ALTER TABLE tiraba y la migración ligera moría. Literales por dialecto.
    _TRUE, _FALSE = ("1", "0") if engine.dialect.name == "sqlite" else ("true", "false")
    if not insp.has_table("agents"):
        return
    cols = {c["name"] for c in insp.get_columns("agents")}
    if "is_multi" not in cols:
        with engine.begin() as conn:
            conn.execute(text(f"ALTER TABLE agents ADD COLUMN is_multi BOOLEAN DEFAULT {_FALSE}"))
        logger.info("Migración: agregada columna agents.is_multi")

    # Multi-tenant: agregar user_id a tablas de datos existentes.
    for table in ("conversations", "insights", "daily_reports", "app_settings"):
        if not insp.has_table(table):
            continue
        tcols = {c["name"] for c in insp.get_columns(table)}
        if "user_id" not in tcols:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN user_id INTEGER"))
            logger.info("Migración: agregada columna %s.user_id", table)

    # Multi-cuenta: agregar alias + is_active a huawei_credentials (dev legacy DBs).
    if insp.has_table("huawei_credentials"):
        hcols = {c["name"] for c in insp.get_columns("huawei_credentials")}
        if "alias" not in hcols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE huawei_credentials ADD COLUMN alias VARCHAR(64)"))
            logger.info("Migración: agregada columna huawei_credentials.alias")
        if "is_active" not in hcols:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE huawei_credentials ADD COLUMN is_active BOOLEAN DEFAULT {_TRUE}"))
            logger.info("Migración: agregada columna huawei_credentials.is_active")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: migrate schema (alembic en prod / create_all en dev) and seed agents.
    from . import migrate
    if migrate.is_enabled():
        try:
            rev = migrate.upgrade_head()
            logger.info("Alembic upgrade head → revision=%s", rev)
        except Exception as e:  # noqa: BLE001
            logger.exception("Alembic upgrade falló: %s", e)
            raise
    else:
        Base.metadata.create_all(bind=engine)
        _ensure_schema()
    db = next(get_db())
    try:
        seed.seed_agents(db)
        logger.info("Database initialized and agents seeded")
    finally:
        db.close()
    # Arranca el loop proactivo del agente IA (detectores + daily report).
    metrics.init_sentry()
    await insights_service.start_proactive_loop()
    # State backend OBS. El bucket NO se asegura acá: al arrancar no hay
    # credenciales (cada usuario trae las suyas), así que se crea de forma
    # perezosa en el primer `terraform init` — ver terraform_executor.run_terraform.
    try:
        from . import tf_backend
        if tf_backend.is_enabled():
            logger.info("tf_backend: backend OBS habilitado, bucket=%s", tf_backend.TF_STATE_BUCKET)
        else:
            logger.warning(
                "tf_backend: TF_STATE_BUCKET no configurado — el state de Terraform vive "
                "sólo en TF_WORK_DIR (%s) y se pierde si ese path no es un volumen persistente.",
                terraform_executor.TF_WORK_DIR,
            )
    except Exception as e:  # noqa: BLE001
        logger.warning("tf_backend: check de backend skip: %s", e)
    yield
    await insights_service.stop_proactive_loop()


app = FastAPI(title="Huawei Cloud Copilot", lifespan=lifespan)

# OTel tracing: instrumenta requests HTTP (spans por request). No-op si disabled.
from . import tracing as _tracing
_tracing.instrument_app(app)

# --- Logging estructurado + request ID -------------------------------------
import uuid as _uuid
import time as _time
from contextvars import ContextVar

request_id_ctx: ContextVar[str] = ContextVar("request_id", default="")


class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_ctx.get("")
        return True


_LOG_FORMAT = os.getenv("LOG_FORMAT", "text").lower()  # "json" | "text"
if _LOG_FORMAT == "json":
    import json as _json

    class _JsonFormatter(logging.Formatter):
        def format(self, record: logging.LogRecord) -> str:
            return _json.dumps({
                "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
                "level": record.levelname,
                "logger": record.name,
                "msg": record.getMessage(),
                "request_id": getattr(record, "request_id", ""),
            }, ensure_ascii=False)

    _handler = logging.StreamHandler()
    _handler.setFormatter(_JsonFormatter())
    _handler.addFilter(_RequestIdFilter())
    logging.root.handlers = [_handler]
    logging.basicConfig(level=logging.INFO, handlers=[_handler])
else:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s [%(request_id)s] %(message)s",
    )
    logging.root.handlers[0].addFilter(_RequestIdFilter())


# --- Middlewares HTTP ---
# FastAPI ejecuta los http middlewares en orden INVERSO al de registro (el último
# registrado corre primero / es el más externo). Orden de ejecución deseado:
#   security_headers → request_id → auth → rate_limit → cloud_creds → route
# → orden de registro (inverso): cloud_creds, rate_limit, auth, request_id, security_headers.

@app.middleware("http")
async def _cloud_creds_mw(request, call_next):
    # Auto-carga las creds Huawei del usuario (cifradas en DB) en el ContextVar del
    # request, así obs_client/terraform_executor las ven sin per-route wiring.
    # Header opcional X-Credential-Id selecciona una cred específica (multi-cuenta).
    uid = getattr(request.state, "user_id", None)
    cred_id_raw = request.headers.get("x-credential-id")
    if cred_id_raw is not None and not cred_id_raw.isdigit():
        # Antes un header basura se ignoraba y la request seguía contra la cuenta
        # activa: pedías datos de la cuenta X y recibías los de la Y sin enterarte.
        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=400,
            content={"detail": "X-Credential-Id inválido: se espera un entero."},
        )
    cred_id = int(cred_id_raw) if cred_id_raw else None
    credentials.set_request_credential_id(cred_id)
    if uid is not None:
        try:
            with SessionLocal() as db:
                if cred_id is not None:
                    creds = credential_store.load_credential_by_id(db, uid, cred_id)
                else:
                    creds = credential_store.load_credentials(db, uid)
        except Exception as e:  # noqa: BLE001
            logger.warning("_cloud_creds_mw: falló carga de creds user_id=%s: %s", uid, e)
            creds = None
        if creds is not None:
            credentials.set_request_creds(creds)
    try:
        return await call_next(request)
    finally:
        credentials.set_request_creds(None)
        credentials.set_request_credential_id(None)


@app.middleware("http")
async def _rate_limit_mw(request, call_next):
    return await rate_limit_module.rate_limit_middleware(request, call_next)


@app.middleware("http")
async def _auth_mw(request, call_next):
    return await auth_module.auth_middleware(request, call_next)


@app.middleware("http")
async def request_id_middleware(request, call_next):
    rid = request.headers.get("x-request-id") or _uuid.uuid4().hex[:12]
    token = request_id_ctx.set(rid)
    t0 = _time.monotonic()
    try:
        resp = await call_next(request)
    except Exception:
        logger.exception("request error %s %s", request.method, request.url.path)
        raise
    finally:
        request_id_ctx.reset(token)
    dt_ms = int((_time.monotonic() - t0) * 1000)
    resp.headers["x-request-id"] = rid
    logger.info("req %s %s -> %s %dms", request.method, request.url.path, resp.status_code, dt_ms)
    # Métricas Prometheus: normalizamos el path para evitar cardinalidad explosiva
    # (ids numéricos → :id).
    _path = request.url.path
    import re as _re
    _path = _re.sub(r"/\d+", "/:id", _path)
    metrics.HTTP_REQUESTS.labels(request.method, _path, str(resp.status_code)).inc()
    metrics.HTTP_DURATION.labels(request.method, _path).observe((_time.monotonic() - t0))
    return resp


# Security headers + CSP nonce (registrado último → ejecuta primero, más externo).
@app.middleware("http")
async def _security_headers_mw(request, call_next):
    return await security_headers_module.security_headers_middleware(request, call_next)


# Serve frontend static files
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


# --- Endpoints ---


@app.get("/")
def serve_index(request: Request):
    """Sirve index.html con el nonce CSP inyectado en el script inline anti-FOUC."""
    from fastapi.responses import HTMLResponse
    nonce = getattr(request.state, "csp_nonce", "")
    html = (FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(html.replace("{{CSP_NONCE}}", nonce))


@app.get("/api/health")
def health():
    """Healthcheck real: valida DB + creds + loop. No llama a APIs cloud."""
    deps = {}
    # DB
    try:
        from sqlalchemy import text
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        deps["db"] = "ok"
    except Exception as e:  # noqa: BLE001
        deps["db"] = f"fail: {e}" if logger.isEnabledFor(logging.DEBUG) else "fail"
    # Creds: son per-usuario (cifradas en DB), no hay creds "del proceso". El
    # health reporta si hay AL MENOS un usuario con Huawei conectado; el estado
    # de cada usuario se consulta en /api/auth/status.
    try:
        from .models import HuaweiCredential
        with SessionLocal() as db:
            n = db.query(HuaweiCredential).count()
        deps["creds"] = f"{n} conectada(s)" if n else "ninguna"
    except Exception:  # noqa: BLE001
        deps["creds"] = "unknown"
    # Loop proactivo
    try:
        st = insights_service.loop_status()
        deps["loop"] = "running" if st.get("running") else "stopped"
    except Exception:  # noqa: BLE001
        deps["loop"] = "unknown"
    ok = deps["db"] == "ok"
    return {"status": "ok" if ok else "degraded", "service": "huawei-iac-studio", "deps": deps}


@app.get("/api/metrics")
def prometheus_metrics():
    """Endpoint de métricas Prometheus (formato texto plano)."""
    from fastapi.responses import Response
    return Response(content=metrics.render_metrics(), media_type="text/plain; version=0.0.4; charset=utf-8")


# --- Auth (login AK/SK Huawei Cloud, por usuario) ---


def require_cloud_creds(user: User = Depends(current_user), db: Session = Depends(get_db)) -> credentials.Credentials:
    """Carga las creds Huawei del usuario (cifradas en DB), las publica en el
    ContextVar del request y las devuelve. 424 si el usuario no conectó Huawei.
    Respeta el header `X-Credential-Id` (multi-cuenta) seteado por el middleware."""
    from fastapi import HTTPException
    cred_id = credentials.get_request_credential_id()
    if cred_id is not None:
        creds = credential_store.load_credential_by_id(db, user.id, cred_id)
    else:
        creds = credential_store.load_credentials(db, user.id)
    if creds is None:
        raise HTTPException(status_code=424, detail="No hay credenciales de Huawei Cloud conectadas. Conectá tu AK/SK primero.")
    credentials.set_request_creds(creds)
    return creds


def _require_owned_conversation(db: Session, conversation_id: int, user_id: int) -> Conversation:
    """Verifica que `conversation_id` pertenezca a `user_id`. 404 si no existe o es
    ajena (defensa IDOR: los endpoints de TF operan sobre el work dir del conv_id,
    así que sin este check un usuario podría correr terraform sobre conversaciones
    ajenas)."""
    from fastapi import HTTPException
    conv = (
        db.query(Conversation)
        .filter(Conversation.id == conversation_id, Conversation.user_id == user_id)
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversación no encontrada")
    return conv


@app.get("/api/auth/status")
def auth_status(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Devuelve si el usuario tiene creds de Huawei cargadas (mascaradas)."""
    return credential_store.status(db, user.id)


@app.post("/api/auth/login", response_model=LoginResponse)
def auth_login(req: LoginRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Recibe AK/SK + región (+alias opcional), los cifra y guarda en DB para el
    usuario logueado. Marca la nueva cred como activa (multi-cuenta)."""
    from fastapi import HTTPException
    try:
        creds = credential_store.save_credentials(
            db, user.id, req.access_key, req.secret_key, req.region,
            alias=req.alias, make_active=True,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # Publica en el ContextVar para que /api/auth/verify (si se llama a continuación
    # en otra request) pueda resolverlas — aunque verify las carga de DB por su cuenta.
    credentials.set_request_creds(creds)
    obs_client.reset_cache()
    # Pre-calienta el cache BSS en background. El thread arranca con un contexto
    # limpio (los ContextVars NO se heredan), así que le publicamos las creds
    # adentro: sin esto el prewarm corre sin cuenta y no cachea nada.
    import threading

    def _prewarm(_creds=creds):
        credentials.set_request_creds(_creds)
        try:
            observability_service.prewarm_bss_cache(12)
        finally:
            credentials.set_request_creds(None)

    threading.Thread(target=_prewarm, daemon=True, name="bss-prewarm").start()
    active = next((c for c in credential_store.list_credentials(db, user.id) if c["is_active"]), None)
    return LoginResponse(**creds.masked(), credential_id=active["id"] if active else None)


@app.get("/api/auth/credentials")
def auth_list_credentials(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Lista las creds Huawei del usuario (mascaradas) para el selector de cuenta."""
    return {"credentials": credential_store.list_credentials(db, user.id)}


@app.post("/api/auth/credentials/{cred_id}/activate")
def auth_activate_credential(cred_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Marca una cred como la activa (selector de cuenta del topbar)."""
    from fastapi import HTTPException
    if not credential_store.set_active_credential(db, user.id, cred_id):
        raise HTTPException(status_code=404, detail="Credencial no encontrada.")
    obs_client.reset_cache()
    return {"status": "ok", "active_credential_id": cred_id}


@app.delete("/api/auth/credentials/{cred_id}")
def auth_delete_credential(cred_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Borra una cred específica del usuario."""
    from fastapi import HTTPException
    if not credential_store.delete_credential_by_id(db, user.id, cred_id):
        raise HTTPException(status_code=404, detail="Credencial no encontrada.")
    obs_client.reset_cache()
    return {"status": "ok"}


@app.post("/api/auth/logout")
def auth_logout(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """DESCONECTA Huawei: borra TODAS las creds del usuario. Es destructivo.

    Ojo: no es el logout de la app. Cerrar sesión sólo tira el JWT del browser;
    las cuentas Huawei guardadas (con sus alias) tienen que sobrevivir.
    """
    credential_store.delete_credentials(db, user.id)
    # reset_cache ANTES de limpiar el ContextVar: así invalida sólo las entradas
    # de esta cuenta en vez de tirar el cache de todos los tenants.
    obs_client.reset_cache()
    credentials.set_request_creds(None)
    return {"status": "ok"}


@app.get("/api/auth/verify")
async def auth_verify(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Valida las creds del usuario contra Huawei Cloud: resuelve project_id vía IAM.
    Respeta header X-Credential-Id (multi-cuenta)."""
    cred_id = credentials.get_request_credential_id()
    if cred_id is not None:
        creds = credential_store.load_credential_by_id(db, user.id, cred_id)
    else:
        creds = credential_store.load_credentials(db, user.id)
    if creds is None:
        return {"ok": False, "error": "No hay credenciales cargadas."}
    credentials.set_request_creds(creds)
    try:
        summary = await _run_sync(observability_service.account_summary)
        pid = summary.get("project_id")
        if not pid:
            return {"ok": False, "error": f"No se encontró project_id para la región {summary.get('region')}.", "region": summary.get("region")}
        return {"ok": True, "region": summary["region"], "project_id": pid}
    except ObsError as e:
        return {"ok": False, "error": str(e)}


# --- Usuarios de la app (multi-tenant) ---


# Registro público: el bootstrap (primer usuario) siempre está permitido; los
# registros posteriores se gatean con ALLOW_PUBLIC_REGISTRATION. Default 1 para no
# romper instalaciones existentes; en prod poner 0 y crear usuarios como admin.
ALLOW_PUBLIC_REGISTRATION = os.getenv("ALLOW_PUBLIC_REGISTRATION", "1") == "1"


@app.post("/api/users/register", response_model=TokenOut)
def users_register(req: UserCreate, db: Session = Depends(get_db)):
    """Registra un usuario y devuelve un JWT. Sólo el PRIMER usuario es admin
    (bootstrap); el rol nunca se toma del body — ver UserCreate."""
    from fastapi import HTTPException
    email = (req.email or "").strip().lower()
    if not email or not req.password or len(req.password) < 8:
        raise HTTPException(status_code=400, detail="Email válido y password ≥ 8 chars son obligatorios.")
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=409, detail="Ya existe un usuario con ese email.")
    is_first = db.query(User).count() == 0
    if not is_first and not ALLOW_PUBLIC_REGISTRATION:
        raise HTTPException(status_code=403, detail="El registro público está deshabilitado. Pedile una cuenta a un admin.")
    user = User(
        email=email,
        password_hash=hash_password(req.password),
        is_admin=is_first,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_access_token(user.id)
    logger.info("Usuario registrado (id=%d, email=%s, admin=%s)", user.id, email, user.is_admin)
    return TokenOut(access_token=token, user=UserOut.model_validate(user))


@app.post("/api/users/login", response_model=TokenOut)
def users_login(req: LoginAppRequest, db: Session = Depends(get_db)):
    """Login email + password → JWT."""
    from fastapi import HTTPException
    email = (req.email or "").strip().lower()
    user = db.query(User).filter(User.email == email).first()
    if not user or not verify_password(req.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Email o password incorrectos.")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="Usuario inactivo.")
    token = create_access_token(user.id)
    return TokenOut(access_token=token, user=UserOut.model_validate(user))


@app.get("/api/users/me", response_model=UserOut)
def users_me(user: User = Depends(current_user)):
    return UserOut.model_validate(user)


@app.get("/api/agents", response_model=list[AgentOut])
def list_agents(db: Session = Depends(get_db)):
    return agent_service.get_agents(db)


@app.post("/api/chat", response_model=ChatResponse)
async def chat(req: ChatRequest, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Chat endpoint. Uses enhanced Terraform handler for Terraform agents."""
    agent = db.query(Agent).filter(Agent.id == req.agent_id).first()
    if agent and seed.is_copilot_agent(agent.name):
        return await chat_service.handle_chat_with_terraform(db, req, user_id=user.id)
    return await chat_service.handle_chat(db, req, user_id=user.id)


@app.post("/api/chat/stream")
async def chat_stream(req: ChatRequest, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """SSE streaming endpoint for the Terraform agent (live generation)."""
    import json as _json
    from fastapi.responses import StreamingResponse

    async def event_gen():
        try:
            async for ev in chat_service.handle_terraform_stream(db, req, user_id=user.id):
                yield f"data: {_json.dumps(ev, ensure_ascii=False)}\n\n"
        except Exception as e:  # noqa: BLE001
            logger.exception("chat/stream error: %s", e)
            yield f"data: {_json.dumps({'type': 'error', 'error': 'Error interno en el stream.'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@app.get("/api/conversations", response_model=list[ConversationOut])
def list_conversations(db: Session = Depends(get_db), user: User = Depends(current_user)):
    convs = (
        db.query(Conversation)
        .filter(Conversation.user_id == user.id)
        .order_by(Conversation.updated_at.desc())
        .all()
    )
    return convs


@app.get("/api/conversations/{conv_id}", response_model=ConversationDetail)
def get_conversation(conv_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    conv = db.query(Conversation).filter(Conversation.id == conv_id, Conversation.user_id == user.id).first()
    if not conv:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Conversación no encontrada")
    return conv


@app.get("/api/mcp/health")
async def mcp_health():
    result = await mcp_client.check_all()
    return result


# --- Uploads ---

# Topes de subida. `UploadFile.read()` sin argumento se trae el archivo ENTERO a
# memoria: con un worker único, un POST de unos cientos de MB tumbaba el proceso.
MAX_UPLOAD_DOC_MB = int(os.getenv("MAX_UPLOAD_DOC_MB", "10"))
MAX_UPLOAD_AUDIO_MB = int(os.getenv("MAX_UPLOAD_AUDIO_MB", "25"))
# El TTS se factura por caracter: sin tope, un request podía mandar megas de texto.
MAX_TTS_CHARS = int(os.getenv("MAX_TTS_CHARS", "5000"))
_UPLOAD_CHUNK = 1024 * 1024


async def _read_capped(upload: UploadFile, max_mb: int) -> bytes:
    """Lee un upload en chunks y corta con 413 si se pasa del tope."""
    from fastapi import HTTPException
    limit = max_mb * 1024 * 1024
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(_UPLOAD_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(
                status_code=413,
                detail=f"El archivo supera el límite de {max_mb} MB.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


# --- STT / TTS (Deepgram) ---

@app.post("/api/stt")
async def speech_to_text(audio: UploadFile = File(...)):
    """Accept audio file, return transcript via Deepgram STT."""
    from fastapi import HTTPException
    audio_bytes = await _read_capped(audio, MAX_UPLOAD_AUDIO_MB)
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
    if len(req.text) > MAX_TTS_CHARS:
        raise HTTPException(
            status_code=413,
            detail=f"El texto supera los {MAX_TTS_CHARS} caracteres.",
        )
    try:
        audio_bytes = await deepgram_client.synthesize(req.text)
    except ValueError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.error("Deepgram TTS failed: %s", e)
        raise HTTPException(status_code=502, detail=f"TTS error: {e}")
    return Response(content=audio_bytes, media_type="audio/mpeg")


@app.post("/api/chat-voice")
async def chat_with_voice(req: ChatRequest, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Chat + TTS in one shot. Returns audio with answer text in X-Answer header (base64)."""
    import base64
    from fastapi import HTTPException
    from fastapi.responses import Response

    # 1. Get chat response
    chat_result = await chat_service.handle_chat(db, req, user_id=user.id)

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

    content = await _read_capped(file, MAX_UPLOAD_DOC_MB)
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
async def tf_write_files(req: TFWriteRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Write Terraform files to the conversation's working directory."""
    _require_owned_conversation(db, req.conversation_id, user.id)
    files_dict = {f.filename: f.content for f in req.files}
    work_dir = terraform_executor.write_files(req.conversation_id, files_dict)
    return {"status": "ok", "working_dir": str(work_dir), "files": list(files_dict.keys())}


@app.post("/api/tf/run", response_model=TFCommandResult)
async def tf_run_command(req: TFCommandRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Run a terraform command (init, validate, plan, apply, destroy)."""
    from fastapi import HTTPException

    _require_owned_conversation(db, req.conversation_id, user.id)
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

    # Guardrails pre-apply: si command=apply, evaluar políticas antes de ejecutar.
    # Si hay violaciones block → rechazar el apply (no tocar la infra).
    if req.command == "apply":
        try:
            from . import tf_guardrails
            if tf_guardrails.is_enabled():
                gr = await tf_guardrails.evaluate_conversation(req.conversation_id)
                if gr.get("enabled") and not gr.get("allowed"):
                    from fastapi import HTTPException
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "error": "apply_blocked_by_guardrails",
                            "violations": gr.get("violations"),
                            "message": tf_guardrails.format_violations(gr),
                        },
                    )
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            # Guardrails falló. Por defecto fail-open (sólo logueamos, el apply sigue).
            # Si HWC_GUARDRAILS_STRICT=1 → fail-closed: bloqueamos el apply ante un
            # error de evaluación (prefiere no mutar infra que mutarla sin validación).
            if os.getenv("HWC_GUARDRAILS_STRICT", "0") == "1":
                logger.error("guardrails pre-apply falló (fail-closed): %s", e)
                from fastapi import HTTPException
                raise HTTPException(
                    status_code=500,
                    detail="Guardrails falló al evaluar el plan y HWC_GUARDRAILS_STRICT=1 (fail-closed). Revisá el log del servidor.",
                )
            logger.warning("guardrails pre-apply falló (fail-open): %s", e)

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
async def tf_pipeline(req: TFCommandRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Run the full init → validate → plan pipeline with self-healing.

    If validate or plan fails, the system asks the model to fix the files
    and retries automatically. Only returns after both pass or max attempts reached.
    """
    from fastapi import HTTPException

    if req.command != "pipeline":
        raise HTTPException(status_code=400, detail="Use /api/tf/run for individual commands. This endpoint runs the full pipeline.")

    _require_owned_conversation(db, req.conversation_id, user.id)
    result = await chat_service.run_terraform_pipeline(
        db=db,
        conversation_id=req.conversation_id,
    )
    return result


@app.post("/api/tf/import")
async def tf_import(req: TFImportRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Trae un recurso existente al state de Terraform y genera su HCL.

    Flow: resource block vacío → terraform import → plan -generate-config-out.
    Requiere TF >= 1.5. Devuelve el HCL completo del recurso.
    """
    require_cloud_creds(user, db)
    from . import tf_import as tf_import_mod
    creds = credentials.resolve_creds()
    region = req.region or (creds.region if creds else "la-south-2")
    return await tf_import_mod.import_resource(req.resource_type, req.resource_id, req.name, region or "la-south-2")


@app.get("/api/tf/importable-types")
async def tf_importable_types():
    """Tipos de recurso importables (para el front)."""
    from . import tf_import as tf_import_mod
    return {"types": tf_import_mod.importable_types()}


@app.get("/api/tf/modules")
async def tf_modules_list():
    """Lista los módulos disponibles en el registry local."""
    from . import tf_modules
    return {"modules": tf_modules.list_modules()}


@app.post("/api/tf/modules/{name}/instantiate")
async def tf_modules_instantiate(name: str, req: TFModuleInstantiateRequest,
                                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Instancia un módulo: escribe root main.tf con el module block + corre init→validate→plan."""
    require_cloud_creds(user, db)
    from . import tf_modules
    # Sin este check, un usuario podía instanciar un módulo (y correr terraform)
    # sobre el work dir de una conversación ajena — mismo IDOR que ya cubren el
    # resto de los endpoints de TF.
    if req.conversation_id:
        _require_owned_conversation(db, req.conversation_id, user.id)
    conv_id = req.conversation_id or -(40_000_000 + abs(hash(name)) % 1_000_000)
    return await _run_sync(tf_modules.instantiate, name, req.params, conv_id)


# --- Drift detection (Bloque 3) ---------------------------------------------

@app.post("/api/tf/drift")
async def tf_drift_detect(req: TFDriftRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Detecta drift: compara state de TF vs live (SDK) por recurso.
    Requiere creds (para el inventario live). El state se lee del work dir del conv."""
    require_cloud_creds(user, db)
    _require_owned_conversation(db, req.conversation_id, user.id)
    from . import tf_drift
    return await tf_drift.detect_drift(req.conversation_id)


@app.post("/api/tf/drift/plan")
async def tf_drift_plan(req: TFDriftRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Señal rápida de drift vía `terraform plan -detailed-exitcode` (exit 2 = drift)."""
    require_cloud_creds(user, db)
    _require_owned_conversation(db, req.conversation_id, user.id)
    from . import tf_drift
    return await tf_drift.plan_drift(req.conversation_id)


@app.post("/api/tf/reconcile")
async def tf_reconcile(req: TFDriftRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Drift + recomendación de reconciliación (apply / import / state rm)."""
    require_cloud_creds(user, db)
    _require_owned_conversation(db, req.conversation_id, user.id)
    from . import tf_drift
    return await tf_drift.reconcile(req.conversation_id)


# --- Guardrails pre-apply (Bloque 4) ----------------------------------------

@app.get("/api/tf/guardrails")
async def tf_guardrails_list():
    """Lista las políticas de guardrails disponibles + si están habilitadas."""
    from . import tf_guardrails
    return {"enabled": tf_guardrails.is_enabled(), "policies": tf_guardrails.list_policies()}


@app.post("/api/tf/guardrails/evaluate")
async def tf_guardrails_evaluate(req: TFDriftRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Evalúa guardrails contra el plan actual de la conversación."""
    require_cloud_creds(user, db)
    _require_owned_conversation(db, req.conversation_id, user.id)
    from . import tf_guardrails
    return await tf_guardrails.evaluate_conversation(req.conversation_id)


# --- Observabilidad (Huawei Cloud en tiempo real) ---
# Las llamadas SDK son síncronas; las despachamos al executor para no bloquear
# el event loop. Toda la capa vive en `observability_service`.


async def _run_sync(fn, *args, **kwargs):
    import asyncio
    return await asyncio.to_thread(fn, *args, **kwargs)


@app.get("/api/obs/status")
async def obs_status(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """¿Hay creds y se puede resolver project_id? Sin lanzar si falta login.
    Único endpoint /obs/* que NO exige creds: su respuesta es justamente si las hay."""
    # Respeta X-Credential-Id como el resto de /obs/*: si no, el selector de
    # cuenta del topbar mostraba el estado de la cuenta activa, no de la elegida.
    cred_id = credentials.get_request_credential_id()
    if cred_id is not None:
        creds = credential_store.load_credential_by_id(db, user.id, cred_id)
    else:
        creds = credential_store.load_credentials(db, user.id)
    if creds is not None:
        credentials.set_request_creds(creds)
    if not credentials.is_configured():
        return {"configured": False, "region": credentials.DEFAULT_REGION}
    try:
        return await _run_sync(observability_service.account_summary)
    except ObsError as e:
        return {"configured": True, "error": str(e)}


@app.get("/api/obs/account")
async def obs_account(_creds: credentials.Credentials = Depends(require_cloud_creds)):
    try:
        return await _run_sync(observability_service.account_summary)
    except ObsError as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/obs/resources")
async def obs_resources(types: str | None = None, tag: str | None = None, _creds: credentials.Credentials = Depends(require_cloud_creds)):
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
    _creds: credentials.Credentials = Depends(require_cloud_creds),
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
async def obs_tags(_creds: credentials.Credentials = Depends(require_cloud_creds)):
    """Todas las tags de la cuenta (dropdown de filtro). Vía RMS."""
    from fastapi import HTTPException
    try:
        return {"tags": await _run_sync(observability_service.list_all_tags)}
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/obs/metrics")
async def obs_metrics(req: ObsMetricRequest, _creds: credentials.Credentials = Depends(require_cloud_creds)):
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
async def obs_resource_metrics(req: ObsResourceMetricsRequest, _creds: credentials.Credentials = Depends(require_cloud_creds)):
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
async def obs_overview(window_min: int = 15, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    from fastapi import HTTPException
    try:
        return await _run_sync(observability_service.overview, window_min)
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/obs/ecs/billing/overview")
async def obs_ecs_billing_overview(cycle: str | None = None, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    """KPIs de facturación ECS de la flota para el ciclo YYYY-MM (default: mes corriente)."""
    from fastapi import HTTPException
    try:
        return await _run_sync(observability_service.ecs_billing_overview, cycle)
    except (ObsError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/obs/ecs/billing")
async def obs_ecs_billing(req: dict, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    """Costo de una ECS puntual (preciso, usa CES para horas encendida).
    Body: {id,...} + optional `cycle` (YYYY-MM)."""
    from fastapi import HTTPException
    try:
        cycle = req.get("cycle") if isinstance(req, dict) else None
        return await _run_sync(observability_service.ecs_billing, req, cycle)
    except (ObsError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/obs/ecs/billing/history")
async def obs_ecs_billing_history(months: int = 6, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    """Serie mensual de costo de la flota ECS (BSS exacto por ciclo). ?months=1..24."""
    from fastapi import HTTPException
    try:
        return await _run_sync(observability_service.ecs_billing_history, months)
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/obs/billing/breakdown")
async def obs_billing_breakdown(cycle: str | None = None, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    """Breakdown de consumo de un ciclo por servicio y por recurso (BSS exacto).
    Incluye recursos dados de baja y ModelArts/MaaS. ?cycle=YYYY-MM (default: corriente)."""
    from fastapi import HTTPException
    try:
        return await _run_sync(observability_service.bss_cycle_breakdown, cycle)
    except (ObsError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/obs/ecs/billing/resource/history")
async def obs_ecs_resource_history(req: dict, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    """Serie mensual de costo de UNA ECS (BSS exacto por ciclo).
    Body: {id, name?, flavor?, region?} + optional `months` (1..24)."""
    from fastapi import HTTPException
    try:
        months = req.get("months", 6) if isinstance(req, dict) else 6
        return await _run_sync(observability_service.ecs_resource_history, req, months)
    except ObsError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/finops/rightsizing")
async def finops_rightsizing(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Recomendaciones de rightsizing: ECS RUNNING con CPU < umbral (7d) → flavor más chico + ahorro $."""
    require_cloud_creds(user, db)
    from . import rightsizing
    return {"recommendations": await _run_sync(rightsizing.rightsizing_recommendations),
            "cpu_threshold": rightsizing.RIGHTSIZING_CPU_PCT,
            "window_days": rightsizing.RIGHTSIZING_WINDOW_DAYS}


@app.get("/api/obs/stream")
async def obs_stream(window_min: int = 15, interval_sec: int = 10, _creds: credentials.Credentials = Depends(require_cloud_creds)):
    """SSE: emite un overview cada `interval_sec` para el dashboard en vivo."""
    import json as _json
    import asyncio
    import time as _time
    from fastapi.responses import StreamingResponse

    # Cap de duración: evita conexiones SSE colgadas indefinidamente. Default 1h.
    max_sec = int(os.getenv("SSE_MAX_SEC", "3600"))

    async def event_gen(creds=_creds):
        t0 = _time.monotonic()
        while _time.monotonic() - t0 < max_sec:
            # El generador se consume fuera del scope del request: republicamos
            # las creds del usuario en cada vuelta (antes esto funcionaba sólo
            # por el fallback global a la cuenta del operador).
            credentials.set_request_creds(creds)
            try:
                data = await _run_sync(observability_service.overview, window_min)
                yield f"data: {_json.dumps(data, ensure_ascii=False)}\n\n"
            except ObsError as e:
                yield f"data: {_json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"
            await asyncio.sleep(max(2, interval_sec))
        yield f"data: {_json.dumps({'type': 'close', 'reason': 'max_duration'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_gen(), media_type="text/event-stream")


# --- Insights (agente IA FinOps/SRE proactivo) -----------------------------

@app.get("/api/insights/feed")
async def insights_feed(
    since: float = 0,
    unread: bool = False,
    severity: str | None = None,
    kind: str | None = None,
    acknowledged: bool | None = None,
    user: User = Depends(current_user),
):
    """Lista de insights (alertas proactivas) con filtros opcionales."""
    items = await _run_sync(
        insights_service.list_insights, since, unread, severity, kind, acknowledged, user.id
    )
    return {"items": items}


@app.get("/api/insights/kinds")
async def insights_kinds(user: User = Depends(current_user)):
    """Kinds presentes en el feed — para poblar el filtro del front."""
    return {"kinds": await _run_sync(insights_service.distinct_kinds, user.id)}


@app.get("/api/insights/unread")
async def insights_unread(user: User = Depends(current_user)):
    return {"count": await _run_sync(insights_service.unread_count, user.id)}


@app.post("/api/insights/{insight_id}/ack")
async def insights_ack(insight_id: int, user: User = Depends(current_user)):
    ok = await _run_sync(insights_service.ack_insight, insight_id, user.id)
    if not ok:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="insight no encontrado")
    return {"ok": True}


@app.post("/api/insights/ack-all")
async def insights_ack_all(severity: str | None = None, kind: str | None = None, user: User = Depends(current_user)):
    """Marca todas las no leídas (opcionalmente filtradas) como leídas."""
    n = await _run_sync(insights_service.ack_all, severity, kind, user.id)
    return {"ok": True, "acked": n}


# --- Budget (UI de setting) ---
@app.get("/api/insights/budget")
async def insights_budget_get(user: User = Depends(current_user)):
    return await _run_sync(insights_service.get_budget, user.id)


@app.post("/api/insights/budget")
async def insights_budget_set(payload: dict, user: User = Depends(current_user)):
    from fastapi import HTTPException
    amount = payload.get("amount")
    try:
        amt = float(amount) if amount not in (None, "") else None
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="amount debe ser numérico o null")
    return await _run_sync(insights_service.set_budget, amt, user.id)


@app.get("/api/insights/stream")
async def insights_stream(user: User = Depends(current_user)):
    """SSE: emite {count, items} cada 15s para la campana + feed live."""
    import json as _json
    import asyncio
    from fastapi.responses import StreamingResponse
    uid = user.id

    # Cap de duración: evita conexiones SSE colgadas indefinidamente. Default 1h.
    max_sec = int(os.getenv("SSE_MAX_SEC", "3600"))

    async def event_gen():
        import time as _time
        t0 = _time.monotonic()
        while _time.monotonic() - t0 < max_sec:
            try:
                count = await _run_sync(insights_service.unread_count, uid)
                items = await _run_sync(insights_service.list_insights, 0, False, None, None, None, uid)
                yield f"data: {_json.dumps({'count': count, 'items': items[:20]}, ensure_ascii=False)}\n\n"
            except Exception as e:  # noqa: BLE001
                logger.warning("insights/stream error: %s", e)
                yield f"data: {_json.dumps({'error': 'Error interno en insights stream.'}, ensure_ascii=False)}\n\n"
            await asyncio.sleep(15)
        yield f"data: {_json.dumps({'type': 'close', 'reason': 'max_duration'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@app.get("/api/insights/report")
async def insights_report(date: str | None = None, generate: bool = False, user: User = Depends(current_user)):
    """Daily report. ?generate=1 lo crea si no existe."""
    from fastapi import HTTPException
    if generate:
        try:
            return await insights_service.generate_daily_report(user.id)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"generación falló: {e}")
    r = await _run_sync(insights_service.get_report, date, user.id)
    if not r:
        raise HTTPException(status_code=404, detail="no hay reporte para esa fecha")
    return r


@app.post("/api/insights/report/generate")
async def insights_report_generate(user: User = Depends(current_user)):
    """Fuerza la generación del daily report de hoy y lo devuelve."""
    from fastapi import HTTPException
    try:
        return await insights_service.generate_daily_report(user.id)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"generación falló: {e}")


@app.post("/api/insights/ask")
async def insights_ask(req: dict, user: User = Depends(current_user)):
    """Preguntá al agente sobre tu infra (con datos live de contexto)."""
    from fastapi import HTTPException
    question = (req or {}).get("question", "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="question requerida")
    history = (req or {}).get("history") or []
    try:
        answer = await insights_service.ask(question, history)
    except Exception as e:  # noqa: BLE001
        logger.exception("insights/ask falló user_id=%s", user.id)
        raise HTTPException(status_code=500, detail="El agente falló al procesar la consulta.")
    return {"answer": answer}


@app.get("/api/insights/ask/stream")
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


@app.get("/api/insights/status")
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


@app.get("/api/actions")
async def actions_list(status: str | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Lista acciones del usuario. ?status=pending|approved|applied|failed|rejected."""
    from . import actions as actions_mod
    if status == "pending":
        rows = actions_mod.list_pending(db, user.id)
    else:
        rows = actions_mod.list_all(db, user.id)
    return {"actions": [_action_to_dict(a) for a in rows]}


@app.post("/api/actions/{action_id}/approve")
async def actions_approve(action_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    from . import actions as actions_mod
    from fastapi import HTTPException
    a = actions_mod.approve(db, action_id, user.id)
    if not a:
        raise HTTPException(status_code=404, detail="acción no encontrada o no está pending")
    return _action_to_dict(a)


@app.post("/api/actions/{action_id}/reject")
async def actions_reject(action_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    from . import actions as actions_mod
    from fastapi import HTTPException
    a = actions_mod.reject(db, action_id, user.id)
    if not a:
        raise HTTPException(status_code=404, detail="acción no encontrada")
    return _action_to_dict(a)


@app.post("/api/actions/{action_id}/apply")
async def actions_apply(action_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Ejecuta una acción approved (segundo paso del gate). Carga creds del user."""
    from . import actions as actions_mod
    from fastapi import HTTPException
    require_cloud_creds(user, db)
    a = await actions_mod.execute(db, action_id, user.id)
    if not a:
        raise HTTPException(status_code=404, detail="acción no encontrada o no está approved")
    return _action_to_dict(a)
