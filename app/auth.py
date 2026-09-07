"""Auth de la app: usuarios + JWT (HS256) + bcrypt.

Flujo:
  1. El usuario se registra (/api/users/register) o un admin lo crea.
  2. Login (/api/users/login) con email + password → devuelve un JWT.
  3. El front manda el JWT como `Authorization: Bearer <token>` en cada llamada.
  4. `get_current_user` decodifica el JWT, carga el User de DB y lo inyecta en la ruta.

El secreto viene de `JWT_SECRET` (env). Si no está, la app falla al arrancar
(no hay default inseguro). Expiración configurable vía `JWT_EXPIRES_MIN`.
"""

import logging
import os
import secrets
from datetime import UTC, datetime, timedelta

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from .database import SessionLocal, get_db
from .models import User

logger = logging.getLogger(__name__)

JWT_SECRET = os.getenv("JWT_SECRET", "")
JWT_ALGORITHM = "HS256"
JWT_EXPIRES_MIN = int(os.getenv("JWT_EXPIRES_MIN", "1440"))

# Authorization: Bearer <token>. tokenUrl es solo documentación (no usamos el
# form de OAuth2 estándar; login es JSON). auto_error=False para poder dar 401
# con un mensaje claro en get_current_user en vez del default 403.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/users/login", auto_error=False)

# Rutas /api/* que NO requieren JWT (públicas). Todo lo demás bajo /api/* está
# protegido por el middleware secure-by-default.
PUBLIC_API_PATHS = {
    "/api/health",
    "/api/users/login",
    "/api/users/register",
    "/api/metrics",  # Prometheus suele ir detrás de proxy/ingress con su propio auth
    "/api/users/logout",  # borrar la cookie no requiere sesión válida
}

# Token de scrape para el exporter CES→Prometheus. El endpoint NO puede ser
# público: usa las credenciales Huawei de un usuario real y devuelve el
# inventario de la cuenta (ids, nombres, regiones, métricas). Con el puerto 443
# publicado, cualquiera en internet se lo bajaba sin autenticarse.
# Prometheus lo manda como `Authorization: Bearer` (ver prometheus/prometheus.yml).
PROM_SCRAPE_TOKEN = os.getenv("PROM_SCRAPE_TOKEN", "").strip()


def is_valid_scrape_token(token: str | None) -> bool:
    """Compara en tiempo constante contra PROM_SCRAPE_TOKEN. False si no hay token
    configurado: sin secreto no se abre el endpoint."""
    if not PROM_SCRAPE_TOKEN or not token:
        return False
    return secrets.compare_digest(token, PROM_SCRAPE_TOKEN)


def _ensure_secret() -> None:
    if not JWT_SECRET:
        raise RuntimeError(
            "JWT_SECRET no está seteado. Generarlo con: "
            "python -c \"import secrets; print(secrets.token_urlsafe(48))\""
        )


# --- Password hashing (bcrypt) ---


def hash_password(password: str) -> str:
    """Hashea con bcrypt. Devuelve str (utf-8) para persistir en User.password_hash."""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    """Verifica un password contra el hash bcrypt. Constant-time internamente."""
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False


# --- JWT ---


def create_access_token(user_id: int, expires_min: int | None = None) -> str:
    """Firma un JWT con sub=user_id y exp. HS256 con JWT_SECRET."""
    _ensure_secret()
    exp_delta = timedelta(minutes=expires_min or JWT_EXPIRES_MIN)
    now = datetime.now(UTC)
    payload = {
        "sub": str(user_id),
        "iat": int(now.timestamp()),
        "exp": int((now + exp_delta).timestamp()),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_token(token: str) -> dict:
    """Decodifica y valida exp. Lanza jwt.PyJWTError si inválido/expirado."""
    _ensure_secret()
    return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])


# --- FastAPI dependency ---


def get_current_user(
    token: str | None = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> User:
    """Dependency que resuelve el User desde el JWT. 401 si falta/inválido/inactivo."""
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No autenticado: falta el token Bearer.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        payload = decode_token(token)
        user_id = int(payload.get("sub", ""))
    except (jwt.PyJWTError, ValueError) as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Token inválido o expirado: {e}",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user = db.query(User).filter(User.id == user_id).first()
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario no existe o está inactivo.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    """Dependency que exige is_admin=True."""
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Requiere admin.")
    return user


# --- Middleware secure-by-default + dependency desde request.state ---


async def auth_middleware(request: Request, call_next):
    """Protege todo /api/* excepto PUBLIC_API_PATHS. Decodifica el JWT y deja el
    user_id en request.state.user_id (int o None). La dependency `current_user`
    carga el User fresco desde la DB de la ruta (evita DetachedInstanceError)."""
    path = request.url.path
    request.state.user_id = None

    is_api = path.startswith("/api/")
    is_public = path in PUBLIC_API_PATHS

    token = _extract_bearer(request)
    uid = _decode_uid(token) if token else None

    if not is_api or is_public:
        request.state.user_id = uid  # puede ser None; las rutas públicas no lo exigen
        return await call_next(request)

    # Excepción acotada: el exporter acepta además el token de scrape, porque
    # Prometheus no tiene sesión de usuario. No abre ninguna otra ruta y sin
    # PROM_SCRAPE_TOKEN configurado no habilita nada.
    if uid is None and path == "/api/obs/prometheus" and is_valid_scrape_token(token):
        return await call_next(request)

    # Ruta protegida: exigimos token válido + usuario activo.
    if uid is None:
        return _unauthorized("No autenticado: falta o es inválido el token Bearer.")
    with SessionLocal() as db:
        user = db.query(User).filter(User.id == uid).first()
    if not user or not user.is_active:
        return _unauthorized("Usuario no existe o está inactivo.")
    request.state.user_id = uid
    return await call_next(request)


def _decode_uid(token: str) -> int | None:
    try:
        payload = decode_token(token)
        return int(payload.get("sub", ""))
    except (jwt.PyJWTError, ValueError):
        return None


# Cookie de sesión: sólo para /grafana. El iframe del dashboard es un documento,
# no un fetch: el browser no puede adjuntarle un header Authorization, así que el
# bearer no sirve ahí. Es httpOnly + SameSite=Lax (bloquea envíos cross-site) y
# NO se acepta en /api/*, para no abrir superficie de CSRF en la API.
SESSION_COOKIE = "hwc_session"


def set_session_cookie(response, token: str, secure: bool) -> None:
    response.set_cookie(
        SESSION_COOKIE, token,
        max_age=JWT_EXPIRES_MIN * 60,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/")


def uid_from_request(request: Request) -> int | None:
    """user_id del bearer o, si no hay, de la cookie de sesión. Para /grafana."""
    token = _extract_bearer(request) or request.cookies.get(SESSION_COOKIE)
    return _decode_uid(token) if token else None


def _extract_bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return None
    return header[7:].strip()


def _unauthorized(detail: str):
    from fastapi.responses import JSONResponse
    return JSONResponse(
        status_code=status.HTTP_401_UNAUTHORIZED,
        content={"detail": detail},
        headers={"WWW-Authenticate": "Bearer"},
    )


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    """Dependency que devuelve el User resuelto por auth_middleware (vía user_id).
    Carga fresco desde la DB de la ruta. 401 si no está seteado (ruta no protegida
    sin token)."""
    uid = getattr(request.state, "user_id", None)
    if uid is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No autenticado.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user = db.query(User).filter(User.id == uid).first()
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario no existe o está inactivo.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user
