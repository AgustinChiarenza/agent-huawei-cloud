"""FastAPI application entry point."""

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # Load .env for local development (Docker injects vars directly)

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session

from . import (
    agent_service,
    chat_service,
    credential_store,
    credentials,
    deepgram_client,
    file_extractor,
    insights_service,
    mcp_client,
    metrics,
    obs_client,
    obs_prometheus,
    observability_service,
    seed,
    terraform_executor,
    user_ctx,
)
from . import auth as auth_module
from . import rate_limit as rate_limit_module
from . import security_headers as security_headers_module
from .auth import create_access_token, current_user, hash_password, verify_password
from .database import Base, SessionLocal, engine, get_db
from .deps import require_cloud_creds  # noqa: F401 — se usa como Depends en las rutas
from .deps import run_sync as _run_sync
from .grafana_proxy import router as grafana_router
from .models import Agent, Conversation, User
from .obs_client import ObsError
from .routes import architecture as architecture_routes
from .routes import insights as insights_routes
from .routes import landing_zone as landing_zone_routes
from .routes import obs as obs_routes
from .routes import quote as quote_routes
from .routes import terraform as terraform_routes
from .schemas import (
    AgentOut,
    ChatRequest,
    ChatResponse,
    ConversationDetail,
    ConversationOut,
    LoginAppRequest,
    LoginRequest,
    LoginResponse,
    PasswordChange,
    QuoteCard,
    TokenOut,
    TTSRequest,
    UserCreate,
    UserOut,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


def _ensure_schema():
    """Migración ligera: DBs viejas no tienen columnas nuevas (is_multi, user_id).
    Las agrega con ALTER TABLE si faltan. create_all no toca tablas existentes."""
    from sqlalchemy import inspect, text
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
    # Lo PRIMERO: los secretos. Arrancar con la JWT_SECRET de ejemplo significa
    # firmar tokens con una clave que está publicada en el repo.
    from . import config_check
    config_check.validar_al_arrancar()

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
    # Janitor de work dirs de Terraform: cada `terraform init` deja el provider
    # descargado en el work dir de su conversación y nadie los borraba. En /tmp
    # el restart los limpiaba de casualidad; sobre un volumen persistente
    # (necesario para no perder el state) se acumulan hasta llenar el disco.
    async def _janitor_work_dirs():
        import asyncio as _a
        while True:
            try:
                await _a.to_thread(terraform_executor.prune_work_dirs)
            except Exception as e:  # noqa: BLE001
                logger.warning("janitor de work dirs falló: %s", e)
            await _a.sleep(24 * 3600)

    import asyncio as _asyncio
    _janitor_task = _asyncio.create_task(_janitor_work_dirs())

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
    _janitor_task.cancel()
    await insights_service.stop_proactive_loop()
    # Las sesiones MCP del pool quedan abiertas contra los contenedores: se
    # cierran acá para que el shutdown no deje conexiones colgadas.
    await mcp_client.cerrar_pool()


app = FastAPI(title="Huawei Cloud Copilot", lifespan=lifespan)

# OTel tracing: instrumenta requests HTTP (spans por request). No-op si disabled.
from . import tracing as _tracing

_tracing.instrument_app(app)

# --- Logging estructurado + request ID -------------------------------------
import re as _re
import time as _time
import uuid as _uuid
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
    # force=True para que pise el handler de la basicConfig de línea 62.
    # Sin force, basicConfig es no-op cuando ya hay handlers — el request_id
    # nunca aparecía en logs text-mode.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s [%(request_id)s] %(message)s",
        force=True,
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
    # Quién pidió: las tools locales del agente (cotizar) guardan a nombre del
    # usuario y no reciben el `User` por parámetro. Ver `user_ctx`.
    user_ctx.set_user_id(uid)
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
        user_ctx.set_user_id(None)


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
        dt_ms = int((_time.monotonic() - t0) * 1000)
        resp.headers["x-request-id"] = rid
        logger.info("req %s %s -> %s %dms", request.method, request.url.path, resp.status_code, dt_ms)
        # Métricas Prometheus: normalizamos el path para evitar cardinalidad explosiva
        # (ids numéricos → :id).
        _path = request.url.path
        _path = _re.sub(r"/\d+", "/:id", _path)
        metrics.HTTP_REQUESTS.labels(request.method, _path, str(resp.status_code)).inc()
        metrics.HTTP_DURATION.labels(request.method, _path).observe(_time.monotonic() - t0)
        return resp
    except Exception:
        # Log y métricas ANTES de resetear el request_id — si no, el filter
        # del log no tiene rid y las métricas pierden los errores (el raise
        # del except saltaba el código de abajo del try/finally).
        logger.exception("request error %s %s", request.method, request.url.path)
        _path = request.url.path
        _path = _re.sub(r"/\d+", "/:id", _path)
        metrics.HTTP_REQUESTS.labels(request.method, _path, "500").inc()
        metrics.HTTP_DURATION.labels(request.method, _path).observe(_time.monotonic() - t0)
        raise
    finally:
        request_id_ctx.reset(token)


# Security headers + CSP nonce (registrado último → ejecuta primero, más externo).
@app.middleware("http")
async def _security_headers_mw(request, call_next):
    return await security_headers_module.security_headers_middleware(request, call_next)


# Serve frontend static files
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


# --- Routers (grupos de rutas extraídos por tamaño; ver app/routes/) ---
app.include_router(obs_routes.router)
app.include_router(insights_routes.router)
app.include_router(terraform_routes.router)
app.include_router(quote_routes.router)
app.include_router(landing_zone_routes.router)
app.include_router(architecture_routes.router)

# Reverse proxy de Grafana (/grafana/* → container interno). Mismo origen HTTPS
# para que el frontend pueda embeberlo en un iframe sin mixed-content.
app.include_router(grafana_router)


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


@app.get("/api/obs/prometheus")
def obs_prometheus_export(request: Request):
    """Exporter CES→Prometheus: métricas de recursos Huawei en formato exposition.

    **Requiere autenticación.** Devuelve el inventario de la cuenta (ids, nombres,
    regiones, métricas CES) usando las credenciales Huawei de un usuario real, así
    que no puede ser público: con el 443 publicado, cualquiera se lo bajaba sin
    autenticarse. Se acepta el JWT normal (para el frontend) o el token de scrape
    en `Authorization: Bearer` (para Prometheus, que no tiene sesión). Cacheado 30s.
    """
    from fastapi import HTTPException
    from fastapi.responses import Response

    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else None
    uid = getattr(request.state, "user_id", None)
    if uid is None and not auth_module.is_valid_scrape_token(token):
        raise HTTPException(
            status_code=401,
            detail="Requiere JWT o el token de scrape (PROM_SCRAPE_TOKEN).",
        )

    # Sin usuario en el contexto (scrape de Prometheus), usar la cred del operador.
    # Si hay un usuario autenticado (uid no None), NO cargar las creds del operador
    # — eso pisaría las creds del usuario y exportaría métricas con la cuenta
    # equivocada.
    if uid is None:
        try:
            with SessionLocal() as db:
                op_creds = credential_store.load_operator_creds(db)
            if op_creds is not None:
                credentials.set_request_creds(op_creds)
        except Exception as e:  # noqa: BLE001
            logger.warning("exporter: no se pudo cargar cred operador: %s", e)
    text, _ = obs_prometheus.export()
    return Response(content=text, media_type="text/plain; version=0.0.4; charset=utf-8")


@app.get("/api/obs/prometheus/status")
def obs_prometheus_status(user: User = Depends(current_user)):
    """Metadata del exporter para el frontend (JWT requerido)."""
    return obs_prometheus.status()


# --- Auth (login AK/SK Huawei Cloud, por usuario) ---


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


@app.post("/api/users/session")
def users_session(request: Request, user: User = Depends(current_user)):
    """Emite la cookie de sesión a partir del JWT del header.

    Existe sólo para el iframe de Grafana: es un documento, no un fetch, así que
    el browser no puede adjuntarle el bearer. El front la pide después del login
    y al rehidratar. La cookie es httpOnly + SameSite=Lax y no se acepta en
    /api/*, así que no abre superficie de CSRF sobre la API.
    """
    from fastapi.responses import JSONResponse

    resp = JSONResponse({"status": "ok"})
    auth_module.set_session_cookie(
        resp, create_access_token(user.id), secure=request.url.scheme == "https"
    )
    return resp


@app.post("/api/users/logout")
def users_logout():
    """Cierra la sesión del browser: borra la cookie de /grafana."""
    from fastapi.responses import JSONResponse

    resp = JSONResponse({"status": "ok"})
    auth_module.clear_session_cookie(resp)
    return resp


@app.get("/api/users/me", response_model=UserOut)
def users_me(user: User = Depends(current_user)):
    return UserOut.model_validate(user)


@app.post("/api/users/password", status_code=204)
def users_change_password(
    req: PasswordChange,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    """Cambia la password del usuario logueado.

    Hasta ahora no había forma de rotarla desde la app: el alta la fijaba y el
    único camino para cambiarla era escribir el hash en la base a mano.

    **Lo que esto NO hace: cerrar las otras sesiones.** El JWT no lleva versión,
    así que un token emitido antes del cambio sigue siendo válido hasta que
    expira solo (`JWT_EXPIRES_MIN`, 24h por defecto). Si la razón del cambio es
    que la password se filtró, eso deja una ventana. Cerrarla pide una columna
    de versión en `users` que se compare al validar el token.
    """
    from fastapi import HTTPException, Response

    if not verify_password(req.current_password, user.password_hash):
        # Mismo texto y mismo código que el login: distinguir "la actual está
        # mal" de otra cosa le confirma a un token robado cuál es la password.
        raise HTTPException(status_code=401, detail="La password actual es incorrecta.")
    if req.current_password == req.new_password:
        raise HTTPException(status_code=400, detail="La password nueva es igual a la actual.")

    user.password_hash = hash_password(req.new_password)
    db.commit()
    logger.info("Password cambiada (user_id=%d)", user.id)
    return Response(status_code=204)


@app.get("/api/agents", response_model=list[AgentOut])
def list_agents(db: Session = Depends(get_db)):
    return agent_service.get_agents(db)


@app.post("/api/chat", response_model=ChatResponse)
async def chat(req: ChatRequest, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Chat endpoint. Uses enhanced Terraform handler for Terraform agents."""
    agent = db.query(Agent).filter(Agent.id == req.agent_id).first()
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent {req.agent_id} not found.")
    if seed.is_copilot_agent(agent.name):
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
    # Sin limit, un usuario con muchas conversaciones las carga todas en memoria.
    convs = (
        db.query(Conversation)
        .filter(Conversation.user_id == user.id)
        .order_by(Conversation.updated_at.desc())
        .limit(100)
        .all()
    )
    return convs


@app.get("/api/conversations/{conv_id}", response_model=ConversationDetail)
def get_conversation(conv_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    conv = db.query(Conversation).filter(Conversation.id == conv_id, Conversation.user_id == user.id).first()
    if not conv:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Conversación no encontrada")
    from . import quote_store
    from .agent import runs as agent_runs

    tools = agent_runs.herramientas_por_mensaje(db, conv.id, conv.messages)
    cotizaciones = quote_store.tarjetas_por_mensaje(db, conv.id)
    from .agent import api_tools
    aprobaciones = api_tools.tarjetas_por_mensaje(db, conv.id, user.id)
    detalle = ConversationDetail.model_validate(conv)
    for m in detalle.messages:
        m.tools = tools.get(m.id, [])
        m.quotes = [QuoteCard.model_validate(t) for t in cotizaciones.get(m.id, [])]
        m.approvals = aprobaciones.get(m.id, [])
    return detalle


@app.get("/api/conversations/{conv_id}/mode")
def get_conversation_mode(conv_id: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """Modo de permisos de la conversación y qué habilita cada opción."""
    from fastapi import HTTPException

    from .agent import permissions

    conv = db.query(Conversation).filter(
        Conversation.id == conv_id, Conversation.user_id == user.id
    ).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversación no encontrada")
    return {
        "mode": permissions.modo_de(conv.permission_mode).value,
        "default": permissions.MODO_DEFAULT.value,
        "options": [
            {"value": permissions.Modo.SOLO_LECTURA.value,
             "label": "Sólo lectura",
             "description": "Consultar la cuenta. No genera ni aplica Terraform."},
            {"value": permissions.Modo.PLAN.value,
             "label": "Plan",
             "description": "Consulta y planifica. Aplicar requiere que lo apruebes."},
            {"value": permissions.Modo.APPLY_AUTO.value,
             "label": "Aplicar sin aprobar",
             "description": "Aplica sin pedir confirmación. Guardrails y costo se siguen evaluando."},
        ],
    }


@app.put("/api/conversations/{conv_id}/mode")
def set_conversation_mode(conv_id: int, req: dict, db: Session = Depends(get_db),
                          user: User = Depends(current_user)):
    """Cambia el modo de permisos de la conversación."""
    from fastapi import HTTPException

    from .agent import permissions

    conv = db.query(Conversation).filter(
        Conversation.id == conv_id, Conversation.user_id == user.id
    ).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversación no encontrada")
    pedido = (req or {}).get("mode")
    try:
        modo = permissions.Modo(pedido)
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=400,
            detail=f"Modo inválido: {pedido!r}. Opciones: {[m.value for m in permissions.Modo]}",
        )
    conv.permission_mode = modo.value
    db.commit()
    logger.info("conversación %d → modo %s (user %d)", conv_id, modo.value, user.id)
    return {"mode": modo.value}


# --- Corridas del agente en background --------------------------------------

@app.post("/api/agent/runs")
async def agent_run_start(req: dict, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Larga una corrida del agente que sobrevive a este request.

    Para pedidos largos: devuelve un id y sigue sola. El estado se consulta en
    GET /api/agent/runs/{id}.
    """
    from fastapi import HTTPException

    from .agent import runs

    goal = ((req or {}).get("goal") or "").strip()
    if not goal:
        raise HTTPException(status_code=400, detail="Falta 'goal': qué querés que haga el agente.")
    require_cloud_creds(user, db)

    conv_id = (req or {}).get("conversation_id")
    if conv_id is not None:
        # Validar que conv_id sea un entero antes de pasarlo a int() —
        # un string como "abc" o un float crashea con ValueError/TypeError
        # y devuelve 500 en vez de 400.
        if not isinstance(conv_id, (int, str)) or (
            isinstance(conv_id, str) and not conv_id.strip().lstrip("-").isdigit()
        ):
            raise HTTPException(status_code=400, detail="conversation_id debe ser un entero.")
        from .deps import require_owned_conversation
        require_owned_conversation(db, int(conv_id), user.id)

    run_id = runs.lanzar(user.id, int(conv_id) if conv_id is not None else None, goal)
    return {"id": run_id, "status": "running"}


@app.get("/api/agent/runs")
def agent_runs_list(limit: int = 20, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Últimas corridas del usuario."""
    from .agent import runs
    from .models import AgentRun

    filas = (
        db.query(AgentRun)
        .filter(AgentRun.user_id == user.id)
        .order_by(AgentRun.id.desc())
        .limit(min(limit, 100))
        .all()
    )
    return {"runs": [runs.como_dict(r) for r in filas]}


@app.get("/api/agent/runs/{run_id}")
def agent_run_get(run_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Estado y pasos de una corrida. Los pasos se persisten a medida que ocurren."""
    from fastapi import HTTPException

    from .agent import runs
    from .models import AgentRun

    run = db.query(AgentRun).filter(AgentRun.id == run_id, AgentRun.user_id == user.id).first()
    if run is None:
        raise HTTPException(status_code=404, detail="Corrida no encontrada")
    return runs.como_dict(run)


@app.post("/api/agent/runs/{run_id}/cancel")
def agent_run_cancel(run_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Cancela una corrida en curso."""
    from fastapi import HTTPException

    from .agent import runs
    from .models import AgentRun

    run = db.query(AgentRun).filter(AgentRun.id == run_id, AgentRun.user_id == user.id).first()
    if run is None:
        raise HTTPException(status_code=404, detail="Corrida no encontrada")
    return {"cancelled": runs.cancelar(run_id), "status": run.status}


@app.get("/api/audit/timeline")
def audit_timeline(dias: int = 30, limite: int = 200, solo_cambios: bool = False,
                   user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Quién hizo qué, cuándo y con qué resultado.

    Es la respuesta a lo que pregunta una revisión de compliance: quién autorizó
    un cambio en producción y qué se ejecutó. Sólo lectura, y sólo lo del propio
    usuario.
    """
    from . import audit

    eventos = audit.timeline(db, user.id, dias=dias, limite=min(limite, 500),
                             solo_cambios=solo_cambios)
    return {"eventos": eventos, "resumen": audit.resumen(eventos),
            "dias": dias, "solo_cambios": solo_cambios}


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
        text = file_extractor.extract_text(content, mimetype, filename)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("File extraction failed: %s", e)
        raise HTTPException(status_code=502, detail=f"Error al extraer texto: {e}")

    if not text.strip():
        raise HTTPException(status_code=400, detail="No se pudo extraer texto del archivo")

    # --- Normalización de análisis de infra ---
    # Si el archivo es un análisis de infra (ej: AWS), se parsea y se mapea
    # a items estructurados con los kinds de Huawei. El agente recibe el texto
    # original + el resumen normalizado, así no se equivoca con flavors ni specs.
    from . import infra_normalizer

    normalized = infra_normalizer.normalize(text)
    if normalized:
        text = text + "\n\n" + normalized
        logger.info("Infra normalizer: texto normalizado appendado (%d chars extra)", len(normalized))

    return {"text": text, "filename": filename, "chars": len(text)}
