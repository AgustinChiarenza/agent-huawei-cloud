"""
Credenciales de Huawei Cloud (AK/SK + región).

Una sola fuente: el **ContextVar per-request** `request_creds_ctx`.

Cada ruta protegida carga las creds del usuario desde `credential_store`
(cifradas en DB) y las publica ahí; los consumidores (`obs_client`,
`terraform_executor`) leen de ahí y de ningún otro lado. Vive sólo durante el
request. El loop proactivo (`insights_loop`) hace lo mismo por usuario antes de
cada tick, y los threads/tasks que salen del request (prewarm, SSE) tienen que
re-publicarlas explícitamente porque los ContextVars no se heredan.

**No hay singleton global ni auto-login desde `.env`**: existía uno y era un
fallback silencioso a la cuenta del operador — cualquier request sin creds de
usuario terminaba consultando (y facturando contra) la cuenta de quien deployó.

**Importante**: nunca se vuelcan AK/SK a `os.environ` del proceso. El subprocess
de Terraform recibe un `env` explícito por request (ver `terraform_executor`).
"""

import logging
import os
from contextvars import ContextVar
from dataclasses import dataclass

logger = logging.getLogger(__name__)

DEFAULT_REGION = os.getenv("HUAWEI_DEFAULT_REGION", "la-south-2")


@dataclass(frozen=True)
class Credentials:
    access_key: str
    secret_key: str
    region: str

    def masked(self) -> dict:
        """Vista segura para devolver al front (máscara tipo HPUA****GHYS)."""
        return {
            "configured": True,
            "access_key": _mask(self.access_key),
            "secret_key": _mask(self.secret_key),
            "region": self.region,
        }


def _mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}{'*' * (len(value) - 8)}{value[-4:]}"


# --- Creds por request (multi-usuario) ---
request_creds_ctx: ContextVar["Credentials | None"] = ContextVar("request_creds", default=None)
# Credential id seleccionado por request (header X-Credential-Id). None → usar la activa.
request_credential_id_ctx: ContextVar[int | None] = ContextVar("request_credential_id", default=None)


def set_request_creds(creds: Credentials | None) -> None:
    request_creds_ctx.set(creds)


def set_request_credential_id(cred_id: int | None) -> None:
    request_credential_id_ctx.set(cred_id)


def get_request_credential_id() -> int | None:
    return request_credential_id_ctx.get()


def get_request_creds() -> Credentials | None:
    return request_creds_ctx.get()


def bind_creds(fn):
    """Envuelve `fn` para que corra con las creds del contexto ACTUAL.

    `ThreadPoolExecutor.submit/map` no propaga ContextVars (a diferencia de
    `asyncio.to_thread`): sin esto, todo worker de un pool pierde las creds del
    usuario. Antes eso quedaba tapado por el fallback global a la cuenta del
    operador; ahora fallaría con "No hay credenciales", así que las re-publicamos
    explícitamente al entrar a cada worker.
    """
    creds = request_creds_ctx.get()
    cred_id = request_credential_id_ctx.get()

    def _run(*args, **kwargs):
        request_creds_ctx.set(creds)
        request_credential_id_ctx.set(cred_id)
        return fn(*args, **kwargs)

    return _run


def resolve_creds() -> Credentials | None:
    """Creds activas de ESTE contexto, o None. Sin fallbacks: si no hay creds del
    usuario, la operación debe fallar (424), nunca caer a otra cuenta."""
    return request_creds_ctx.get()


def set_credentials(access_key: str, secret_key: str, region: str | None = None) -> Credentials:
    """Publica creds en el contexto actual (usado por tests y por los workers que
    salen de un request). No toca os.environ ni ningún estado global."""
    access_key = (access_key or "").strip()
    secret_key = (secret_key or "").strip()
    region = (region or "").strip() or DEFAULT_REGION
    if not access_key or not secret_key:
        raise ValueError("Access Key y Secret Key son obligatorios")
    creds = Credentials(access_key=access_key, secret_key=secret_key, region=region)
    request_creds_ctx.set(creds)
    logger.info("Creds seteadas en contexto (region=%s, ak=%s)", region, _mask(access_key))
    return creds


def get_credentials() -> Credentials | None:
    return request_creds_ctx.get()


def is_configured() -> bool:
    return resolve_creds() is not None


def clear() -> None:
    """Logout: limpia las creds del contexto actual."""
    request_creds_ctx.set(None)
    logger.info("Creds limpiadas (logout)")


def status() -> dict:
    c = resolve_creds()
    if c is None:
        return {"configured": False, "region": DEFAULT_REGION}
    return c.masked()
